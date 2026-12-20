"""llama.cpp and local-model handlers of the WebSocket server app, plus its
startup/shutdown hooks, driven over a real socket.

Nothing here downloads, installs or launches anything: every llama.cpp
installer call, the llama-server process manager and the model manager's
transfer methods are replaced with in-memory fakes, and ``HOME`` points at a
temp dir. What is under test is the server's side of each exchange — which
frames it sends, in what order, and what it tells the other components to do.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import cast

import aiohttp
import httpx
import pytest
from aiohttp.test_utils import TestServer
from huggingface_hub.errors import GatedRepoError

from kodo.common import Envelope
from kodo.llms import (
    CATALOG_VENDORS,
    DEFAULT_BEDROCK_REGION,
    OPENROUTER_CATALOG_SCHEMA,
    CloudModelInfo,
    LocalLLMEntry,
    catalog_source,
    get_cloud_registry,
    get_cloud_tier_default,
    get_cloud_vendor_display_name,
)
from kodo.llms.bedrock import BedrockToken, BedrockTokenError
from kodo.llms.cloud_catalog import CloudCatalogStore
from kodo.llms.ds4 import DS4_BUILDS, DS4_COMMIT, DS4_MAIN_BUILD, Ds4Build, ds4_build_for
from kodo.llms.llamacpp import LlamaInstall, LlamaServer, LlamaServerConfig, RunningServer
from kodo.llms.local import LocalModelError, LocalModelManager, ModelRecord
from kodo.llms.local_registry import (
    BUILTIN_CATALOG_DIR,
    MTP_SIDECARS_FILENAME,
    SUPERSEDED_FAMILIES,
    add_local_entry,
    is_historical_family,
    user_catalog_dir,
)
from kodo.project import kodo_user_dir
from kodo.server import Config, create_app
from kodo.titling import DEFAULT_HOUSEKEEPER_LLM_ID, HOUSEKEEPER_LLM_OPTIONS

_RECV_TIMEOUT = 5.0
_APP = "kodo.server._app"


class _FakeLlamaServer:
    """Stands in for a managed llama-server: records stops, never touches a process."""

    def __init__(
        self,
        model_name: str = "",
        *,
        running: bool = True,
        port: int = 8042,
        engine: str = "llamacpp",
    ) -> None:
        self.model_name = model_name
        self.engine = engine
        self.port = port
        self.is_running = running
        self.stops = 0

    async def stop(self) -> None:
        self.stops += 1
        self.is_running = False


class _Recorder:
    """Every ``start_titling`` call, and whatever fake is the active llama-server."""

    def __init__(self) -> None:
        self.titler_starts: list[str] = []
        self.active: _FakeLlamaServer | None = None


@pytest.fixture
def rec() -> _Recorder:
    return _Recorder()


@pytest.fixture(autouse=True)
def _temp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rec: _Recorder) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    async def _record_start_titling(_kodo_dir: Path, model_id: str = "") -> None:
        rec.titler_starts.append(model_id)

    async def _no_op() -> None:
        return None

    monkeypatch.setattr(f"{_APP}.start_titling", _record_start_titling)
    monkeypatch.setattr(f"{_APP}.stop_titling", _no_op)
    monkeypatch.setattr(f"{_APP}.ensure_all_utils", lambda _kodo_dir: {})
    monkeypatch.setattr(f"{_APP}.find_running_server", lambda _kodo_dir: None)
    monkeypatch.setattr(f"{_APP}.find_installed", lambda _kodo_dir: None)
    monkeypatch.setattr(LlamaServer, "get_active_llama_server", classmethod(lambda cls: rec.active))
    return home


@pytest.fixture
async def server() -> AsyncGenerator[TestServer, None]:
    srv = TestServer(create_app(Config()))
    await srv.start_server()
    yield srv
    await srv.close()


@pytest.fixture
async def ws(server: TestServer) -> AsyncGenerator[aiohttp.ClientWebSocketResponse, None]:
    session = aiohttp.ClientSession()
    conn = await session.ws_connect(f"http://127.0.0.1:{server.port}/ws")
    yield conn
    await conn.close()
    await session.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _recv(ws: aiohttp.ClientWebSocketResponse, timeout: float = _RECV_TIMEOUT) -> Envelope:
    msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
    assert msg.type == aiohttp.WSMsgType.TEXT, f"Expected TEXT frame, got {msg.type}"
    return Envelope.from_json(str(msg.data))


async def _send(ws: aiohttp.ClientWebSocketResponse, msg_type: str, **payload: object) -> str:
    req = Envelope(kind="request", payload={"type": msg_type, **payload})
    await ws.send_str(req.to_json())
    return req.id


async def _request(
    ws: aiohttp.ClientWebSocketResponse, msg_type: str, **payload: object
) -> dict[str, object]:
    """Send a request and return the payload of its correlated response."""
    req_id = await _send(ws, msg_type, **payload)
    while True:
        env = await _recv(ws)
        if env.kind == "response" and env.correlation_id == req_id:
            return env.payload


async def _event(
    ws: aiohttp.ClientWebSocketResponse, *, hf_token: str | None = "", hf_error: str = ""
) -> dict[str, object]:
    """Return the next event, answering any ``hf_token.request`` on the way."""
    while True:
        env = await _recv(ws)
        if env.kind == "request" and env.payload.get("type") == "hf_token.request":
            body: dict[str, object] = {"error": hf_error} if hf_error else {"hf_token": hf_token}
            await ws.send_str(
                Envelope(kind="response", correlation_id=env.id, payload=body).to_json()
            )
            continue
        assert env.kind == "event", env
        return env.payload


async def _assert_silent(ws: aiohttp.ClientWebSocketResponse) -> None:
    """Nothing was sent for the previous request: the next frame answers this one."""
    assert (await _request(ws, "session.release")) == {"type": "session.release.ack"}


def _settings_path(home: Path) -> Path:
    return home / ".kodo" / "etc" / "settings.json"


def _select_local_model(home: Path, name: str) -> None:
    _settings_path(home).write_text(json.dumps({"models": {"local": name}}), encoding="utf-8")


def _entry(payload: dict[str, object], name: str) -> dict[str, object]:
    registry = cast("list[dict[str, object]]", payload["local_registry"])
    return next(e for e in registry if e["name"] == name)


def _names(payload: dict[str, object]) -> set[str]:
    return {str(e["name"]) for e in cast("list[dict[str, object]]", payload["local_registry"])}


async def _add_hf(ws: aiohttp.ClientWebSocketResponse, name: str = "hf-model") -> None:
    """Seed a ``custom_hf`` entry and re-read the registry.

    No message creates one any more (``local_llm.add_huggingface`` was removed
    for the Model Importer agent), but entries added before then still load,
    download and remove — which is what the tests using this exercise.
    """
    add_local_entry(
        kodo_user_dir(),
        LocalLLMEntry(
            name=name,
            kind="custom_hf",
            description="",
            repo_id=f"acme/{name}",
            filename="model.gguf",
        ),
    )
    await _send(ws, "local_llm.registry_get")
    assert (await _event(ws))["type"] == "local_llm.registry_state"


async def _add_file(
    ws: aiohttp.ClientWebSocketResponse, path: Path, name: str = "file-model"
) -> dict[str, object]:
    path.write_bytes(b"GGUF")
    await _send(ws, "local_llm.add_file", name=name, path=str(path))
    state = await _event(ws)
    assert state["type"] == "local_llm.registry_state"
    return state


def _install(build: int) -> LlamaInstall:
    return LlamaInstall(
        build=build, install_dir=Path(f"/fake/b{build}"), executable=Path("/fake/llama-server")
    )


# ---------------------------------------------------------------------------
# ds4.status / install / uninstall (DwarfStar)
# ---------------------------------------------------------------------------


def _record_ds4_build(home: Path, branch: str = "main", commit: str = DS4_COMMIT) -> None:
    """A DwarfStar build on disk under the temp home, as the installer records it.

    The on-disk layout (one ``<commit[:12]>/`` directory per build with its own
    ``kodo-ds4-build.json``) is a compatibility contract: a build an earlier
    run recorded must be found without rebuilding.
    """
    source = home / ".kodo" / "ds4" / commit[:12]
    source.mkdir(parents=True, exist_ok=True)
    (source / "ds4-server").write_text("#!/bin/sh\n")
    (source / "kodo-ds4-build.json").write_text(json.dumps({"branch": branch, "commit": commit}))


def _record_every_pinned_ds4_build(home: Path) -> None:
    for build in DS4_BUILDS:
        _record_ds4_build(home, build.branch, build.commit)


def _an_entry_on_another_ds4_build() -> tuple[str, Ds4Build]:
    """A shipped ds4 entry whose model needs a DwarfStar build other than the main one."""
    from kodo.llms import ENGINE_DS4, get_local_registry

    for entry in get_local_registry(kodo_user_dir()).values():
        build = ds4_build_for(entry.repo_id, entry.filename)
        if entry.engine == ENGINE_DS4 and build != DS4_MAIN_BUILD:
            return entry.name, build
    raise AssertionError("this test needs a shipped ds4 entry on a non-main DwarfStar build")


def _pretend_installed(monkeypatch: pytest.MonkeyPatch, home: Path, *names: str) -> None:
    """The model manager reports these models (and no others) as downloaded."""

    def _path(_self: LocalModelManager, model_id: str) -> Path | None:
        return home / "models" / model_id / "model.gguf" if model_id in names else None

    monkeypatch.setattr(LocalModelManager, "get_model_path", _path)


def _ds4_row(reply: dict[str, object], branch: str) -> dict[str, object]:
    rows = cast(list[dict[str, object]], reply["builds"])
    return next(row for row in rows if row["branch"] == branch)


class _RecordedDs4Installs:
    """Stands in for ``install_ds4_builds``: records which builds each run installs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fail: str = "") -> None:
        self.runs: list[tuple[Ds4Build, ...]] = []

        def _install(
            _dir: Path,
            progress: Callable[[int, str], None] | None = None,
            builds: tuple[Ds4Build, ...] = DS4_BUILDS,
        ) -> tuple[object, ...]:
            assert progress is not None, "ds4.install streams the build's progress"
            self.runs.append(builds)
            progress(26, f"Verifying {builds[0].label}")
            if fail:
                raise RuntimeError(fail)
            progress(100, "DwarfStar is installed")
            return ()

        monkeypatch.setattr(f"{_APP}.install_ds4_builds", _install)


async def test_ds4_status_reports_the_pinned_and_installed_commits(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, _temp_home: Path
) -> None:
    """The pre-D33 fields still describe the main build, which a shipped kodo-vsix reads."""
    old = "0" * 40
    _record_ds4_build(_temp_home, "main", old)
    monkeypatch.setattr(f"{_APP}.ds4_install_problem", lambda: "")
    reply = await _request(ws, "ds4.status")
    assert {k: reply[k] for k in ("type", "installed_commit", "pinned_commit", "up_to_date")} == {
        "type": "ds4.status.ack",
        "installed_commit": old,
        "pinned_commit": DS4_COMMIT,
        "up_to_date": False,
    }
    assert reply["problem"] == ""
    assert reply["all_up_to_date"] is False
    assert [row["branch"] for row in cast(list[dict[str, object]], reply["builds"])] == [
        b.branch for b in DS4_BUILDS
    ]
    assert _ds4_row(reply, "main") == {
        "branch": "main",
        "pinned_commit": DS4_COMMIT,
        "installed_commit": old,
        "up_to_date": False,
        "needed_by": [],
    }


async def test_ds4_status_finds_a_build_recorded_before_per_build_records(
    ws: aiohttp.ClientWebSocketResponse, _temp_home: Path
) -> None:
    """An install from before D33 (one ``ds4-meta.json``) is the main build, up to date."""
    source = _temp_home / ".kodo" / "ds4" / DS4_COMMIT[:12]
    source.mkdir(parents=True)
    (source / "ds4-server").write_text("#!/bin/sh\n")
    (_temp_home / ".kodo" / "ds4" / "ds4-meta.json").write_text(
        json.dumps(
            {
                "commit": DS4_COMMIT,
                "source_dir": str(source),
                "executable": str(source / "ds4-server"),
            }
        )
    )
    reply = await _request(ws, "ds4.status")
    assert reply["installed_commit"] == DS4_COMMIT and reply["up_to_date"] is True
    assert _ds4_row(reply, "main")["up_to_date"] is True


async def test_ds4_status_is_up_to_date_only_with_every_pinned_build(
    ws: aiohttp.ClientWebSocketResponse, _temp_home: Path
) -> None:
    """DwarfStar is every pinned build (D43): the main one alone is not up to date,
    even when no installed model runs on another build."""
    assert len(DS4_BUILDS) > 1, "this test needs a pinned build besides the main one"
    _record_ds4_build(_temp_home)  # the main build only
    reply = await _request(ws, "ds4.status")
    assert reply["up_to_date"] is True, "the main build's own fields don't change"
    assert reply["all_up_to_date"] is False
    for build in DS4_BUILDS[1:]:
        assert _ds4_row(reply, build.branch)["installed_commit"] is None
    _record_every_pinned_ds4_build(_temp_home)
    assert (await _request(ws, "ds4.status"))["all_up_to_date"] is True


async def test_ds4_status_without_a_build(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{_APP}.ds4_install_problem", lambda: "not a Mac")
    reply = await _request(ws, "ds4.status")
    assert reply["installed_commit"] is None
    assert reply["up_to_date"] is False
    assert reply["all_up_to_date"] is False
    assert reply["problem"] == "not a Mac"
    for row in cast(list[dict[str, object]], reply["builds"]):
        assert row["installed_commit"] is None and row["needed_by"] == [], row


async def test_ds4_status_names_the_installed_models_an_extra_build_serves(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, _temp_home: Path
) -> None:
    name, build = _an_entry_on_another_ds4_build()
    _record_ds4_build(_temp_home)  # the main build only
    _pretend_installed(monkeypatch, _temp_home, name)
    reply = await _request(ws, "ds4.status")
    assert _ds4_row(reply, build.branch) == {
        "branch": build.branch,
        "pinned_commit": build.commit,
        "installed_commit": None,
        "up_to_date": False,
        "needed_by": [name],
    }
    assert reply["all_up_to_date"] is False


async def test_ds4_install_when_up_to_date_is_a_single_frame(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, _temp_home: Path
) -> None:
    _record_every_pinned_ds4_build(_temp_home)
    installs = _RecordedDs4Installs(monkeypatch)
    await _send(ws, "ds4.install")
    frame = await _event(ws)
    assert frame["type"] == "ds4.install.progress"
    assert frame["percent"] == 100 and frame["up_to_date"] is True
    for build in DS4_BUILDS:
        assert build.label in str(frame["message"]), frame
    await _assert_silent(ws)
    assert installs.runs == []


@pytest.mark.parametrize("on_disk", ["nothing", "main"])
async def test_ds4_install_installs_every_pinned_build_even_with_no_model_needing_one(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    _temp_home: Path,
    on_disk: str,
) -> None:
    """Installing DwarfStar always means every pinned build (D43), whatever is installed."""
    if on_disk == "main":
        _record_ds4_build(_temp_home)
    installs = _RecordedDs4Installs(monkeypatch)
    await _send(ws, "ds4.install")
    assert (await _event(ws))["percent"] == 26
    last = await _event(ws)
    assert last["percent"] == 100 and "up_to_date" not in last
    await _assert_silent(ws)
    assert installs.runs == [DS4_BUILDS]


async def test_ds4_install_stops_a_running_server_before_replacing_an_unpinned_build(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    rec: _Recorder,
    _temp_home: Path,
) -> None:
    """Building deletes the build kodo no longer pins, which a running ds4-server may use."""
    _record_ds4_build(_temp_home, "main", "0" * 40)
    rec.active = _FakeLlamaServer("deepseek", engine="ds4")
    installs = _RecordedDs4Installs(monkeypatch)
    await _send(ws, "ds4.install")
    assert (await _event(ws)) == {"type": "llama.state", "running": False, "model": None}
    percents = []
    while not percents or percents[-1] < 100:
        frame = await _event(ws)
        assert frame["type"] == "ds4.install.progress"
        percents.append(frame["percent"])
    await _assert_silent(ws)
    assert installs.runs == [DS4_BUILDS]
    assert rec.active.stops == 1


async def test_ds4_install_leaves_a_running_server_alone_when_only_adding_a_missing_build(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    rec: _Recorder,
    _temp_home: Path,
) -> None:
    """Every build on disk is pinned, so nothing a running ds4-server uses is pruned."""
    _record_ds4_build(_temp_home)  # the main build at its pin, no extra build
    rec.active = _FakeLlamaServer("deepseek", engine="ds4")
    installs = _RecordedDs4Installs(monkeypatch)
    await _send(ws, "ds4.install")
    percents = []
    while not percents or percents[-1] < 100:
        frame = await _event(ws)
        assert frame["type"] == "ds4.install.progress", frame
        percents.append(frame["percent"])
    await _assert_silent(ws)
    assert installs.runs == [DS4_BUILDS]
    assert rec.active.stops == 0


async def test_ds4_install_failure_ends_in_one_failure_frame(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    _RecordedDs4Installs(monkeypatch, fail="checksum mismatch")
    await _send(ws, "ds4.install")
    assert (await _event(ws))["percent"] == 26
    failed = await _event(ws)
    assert failed["percent"] == -1
    assert failed["message"] == "DwarfStar operation failed: checksum mismatch"
    await _assert_silent(ws)


@pytest.mark.parametrize(("engine", "stops"), [("ds4", 1), ("llamacpp", 0)])
async def test_ds4_uninstall_stops_only_a_dwarfstar_server(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    rec: _Recorder,
    engine: str,
    stops: int,
) -> None:
    removed: list[Path] = []
    rec.active = _FakeLlamaServer("m", engine=engine)
    monkeypatch.setattr(f"{_APP}.uninstall_ds4", removed.append)
    reply = await _request(ws, "ds4.uninstall")
    assert reply["type"] == "ds4.uninstall.ack"
    assert reply["installed_commit"] is None
    assert rec.active.stops == stops
    assert len(removed) == 1


async def test_ds4_uninstall_removes_every_build(
    ws: aiohttp.ClientWebSocketResponse, _temp_home: Path
) -> None:
    _record_every_pinned_ds4_build(_temp_home)
    reply = await _request(ws, "ds4.uninstall")
    assert reply["installed_commit"] is None
    for row in cast(list[dict[str, object]], reply["builds"]):
        assert row["installed_commit"] is None, row
    assert not (_temp_home / ".kodo" / "ds4").exists()


async def test_ds4_uninstall_failure_reports_what_is_still_on_disk(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, _temp_home: Path
) -> None:
    def _locked(_dir: Path) -> None:
        raise PermissionError("busy")

    _record_every_pinned_ds4_build(_temp_home)
    monkeypatch.setattr(f"{_APP}.uninstall_ds4", _locked)
    req_id = await _send(ws, "ds4.uninstall")
    error = await _recv(ws)
    assert error.payload["code"] == "ds4_uninstall_failed"
    ack = await _recv(ws)
    assert ack.correlation_id == req_id
    assert ack.payload["installed_commit"] == DS4_COMMIT
    for build in DS4_BUILDS:
        assert _ds4_row(ack.payload, build.branch)["installed_commit"] == build.commit


# ---------------------------------------------------------------------------
# llamacpp.install / update / uninstall / version_info
# ---------------------------------------------------------------------------


async def test_llamacpp_install_streams_progress_then_starts_the_titler(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    rec: _Recorder,
    _temp_home: Path,
) -> None:
    choice = next(i for i in HOUSEKEEPER_LLM_OPTIONS if i != DEFAULT_HOUSEKEEPER_LLM_ID)
    _settings_path(_temp_home).write_text(json.dumps({"housekeeper_llm": choice}), "utf-8")

    def _install_llamacpp(_dir: Path, *, progress_cb: Callable[[int, str], None]) -> LlamaInstall:
        progress_cb(40, "downloading")
        progress_cb(100, "done")
        return _install(1)

    monkeypatch.setattr(f"{_APP}.install_llamacpp", _install_llamacpp)
    await _send(ws, "llamacpp.install")
    assert (await _event(ws))["percent"] == 40
    assert (await _event(ws))["percent"] == 100
    await _assert_silent(ws)
    assert rec.titler_starts == [choice]


@pytest.mark.parametrize("settings_text", ["{broken", json.dumps({"housekeeper_llm": "gone"})])
async def test_llamacpp_install_falls_back_to_the_default_titler_model(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    rec: _Recorder,
    _temp_home: Path,
    settings_text: str,
) -> None:
    _settings_path(_temp_home).write_text(settings_text, encoding="utf-8")

    def _install_llamacpp(_dir: Path, *, progress_cb: Callable[[int, str], None]) -> LlamaInstall:
        progress_cb(100, "done")
        return _install(1)

    monkeypatch.setattr(f"{_APP}.install_llamacpp", _install_llamacpp)
    await _send(ws, "llamacpp.install")
    assert (await _event(ws))["percent"] == 100
    await _assert_silent(ws)
    assert rec.titler_starts == [DEFAULT_HOUSEKEEPER_LLM_ID]


async def test_llamacpp_update_rejects_a_malformed_version(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    await _send(ws, "llamacpp.update", version="latest-please")
    evt = await _event(ws)
    assert evt["type"] == "llamacpp.install.progress"
    assert evt["percent"] == -1
    assert "latest-please" in str(evt["message"])


async def test_llamacpp_update_reports_a_failed_latest_version_check(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _offline() -> int:
        raise ConnectionError("github unreachable")

    monkeypatch.setattr(f"{_APP}.fetch_latest_build_number", _offline)
    await _send(ws, "llamacpp.update")
    evt = await _event(ws)
    assert evt["percent"] == -1
    assert "github unreachable" in str(evt["message"])


async def test_llamacpp_update_when_already_latest_is_a_no_op(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, rec: _Recorder
) -> None:
    def _must_not_run(*_a: object, **_k: object) -> object:
        raise AssertionError("an up-to-date install must be left alone")

    monkeypatch.setattr(f"{_APP}.find_installed", lambda _dir: _install(500))
    monkeypatch.setattr(f"{_APP}.fetch_latest_build_number", lambda: 400)
    monkeypatch.setattr(f"{_APP}.update_llamacpp", _must_not_run)
    await _send(ws, "llamacpp.update")
    evt = await _event(ws)
    assert evt["percent"] == 100
    assert evt["up_to_date"] is True
    assert "b500" in str(evt["message"])


async def test_llamacpp_update_to_a_build_github_does_not_have_fails_early(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{_APP}.build_exists", lambda _build: False)
    await _send(ws, "llamacpp.update", version=12345)
    evt = await _event(ws)
    assert evt["percent"] == -1
    assert "b12345" in str(evt["message"])


async def test_llamacpp_update_to_a_pinned_build_installs_it(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, rec: _Recorder
) -> None:
    versions: list[int | None] = []

    def _update(
        _dir: Path, *, version: int | None, progress_cb: Callable[[int, str], None]
    ) -> LlamaInstall:
        versions.append(version)
        progress_cb(100, "installed")
        return _install(version or 0)

    monkeypatch.setattr(f"{_APP}.find_installed", lambda _dir: _install(500))
    monkeypatch.setattr(f"{_APP}.build_exists", lambda _build: True)
    monkeypatch.setattr(f"{_APP}.update_llamacpp", _update)
    await _send(ws, "llamacpp.update", version="b400")
    assert (await _event(ws))["percent"] == 100
    await _assert_silent(ws)
    assert versions == [400]
    assert rec.titler_starts == [DEFAULT_HOUSEKEEPER_LLM_ID]


async def test_llamacpp_uninstall_stops_the_chat_server_and_acks(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch, rec: _Recorder
) -> None:
    removed: list[Path] = []
    rec.active = _FakeLlamaServer("m")
    monkeypatch.setattr(f"{_APP}.uninstall_llamacpp", removed.append)

    req_id = await _send(ws, "llamacpp.uninstall")
    state = await _recv(ws)
    assert state.payload == {"type": "llama.state", "running": False, "model": None}
    ack = await _recv(ws)
    assert ack.correlation_id == req_id
    assert ack.payload == {
        "type": "llamacpp.uninstall.ack",
        "llama_installed": False,
        "llama_version": None,
    }
    assert rec.active.stops == 1
    assert len(removed) == 1


async def test_llamacpp_uninstall_failure_reports_what_is_still_on_disk(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _locked(_dir: Path) -> None:
        raise PermissionError("file in use")

    monkeypatch.setattr(f"{_APP}.uninstall_llamacpp", _locked)
    monkeypatch.setattr(f"{_APP}.find_installed", lambda _dir: _install(777))

    req_id = await _send(ws, "llamacpp.uninstall")
    error = await _recv(ws)
    assert error.payload["type"] == "error"
    assert error.payload["code"] == "llamacpp_uninstall_failed"
    assert "file in use" in str(error.payload["message"])
    assert (await _recv(ws)).payload["type"] == "llama.state"
    ack = await _recv(ws)
    assert ack.correlation_id == req_id
    assert ack.payload["llama_installed"] is True
    assert ack.payload["llama_version"] == "b777"


async def test_llamacpp_version_info_reports_installed_and_latest(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{_APP}.find_installed", lambda _dir: _install(100))
    monkeypatch.setattr(f"{_APP}.fetch_latest_build_number", lambda: 200)
    reply = await _request(ws, "llamacpp.version_info")
    assert reply == {
        "type": "llamacpp.version_info.ack",
        "installed_version": "b100",
        "latest_version": "b200",
        "error": None,
    }


async def test_llamacpp_version_info_reports_a_lookup_failure(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _offline() -> int:
        raise ConnectionError("offline")

    monkeypatch.setattr(f"{_APP}.fetch_latest_build_number", _offline)
    reply = await _request(ws, "llamacpp.version_info")
    assert reply["installed_version"] is None
    assert reply["latest_version"] is None
    assert reply["error"] == "offline"


# ---------------------------------------------------------------------------
# HF token round trip for background downloads
# ---------------------------------------------------------------------------


class _TokenRecordingDownloads:
    """Records the token every ``download_model`` call received."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tokens: list[str | None] = []
        self.done = asyncio.Event()

        async def _download(
            _self: LocalModelManager,
            model_id: str,
            *a: object,
            token: str | None = None,
            **k: object,
        ) -> None:
            self.tokens.append(token)
            self.done.set()

        monkeypatch.setattr(LocalModelManager, "download_model", _download)


async def test_download_uses_the_token_the_extension_supplies(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = _TokenRecordingDownloads(monkeypatch)
    await _add_hf(ws)
    await _send(ws, "local_llm.install", name="hf-model")
    assert (await _event(ws, hf_token="hf_secret"))["type"] == "local_llm.registry_state"
    assert (await _event(ws, hf_token="hf_secret"))["type"] == "local_llm.registry_state"
    assert downloads.tokens == ["hf_secret"]


async def test_download_proceeds_without_a_token_when_the_extension_declines(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = _TokenRecordingDownloads(monkeypatch)
    await _add_hf(ws)
    await _send(ws, "local_llm.install", name="hf-model")
    await _event(ws, hf_error="cancelled")
    await _event(ws, hf_error="cancelled")
    assert downloads.tokens == [None]


async def test_download_on_a_session_connection_never_asks_for_a_token(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = _TokenRecordingDownloads(monkeypatch)
    await _add_hf(ws)
    ack = await _request(ws, "hello", client="test", window_id="w1")
    sid = str(ack["session_id"])

    await _send(ws, "local_llm.install", name="hf-model", session_id=sid)
    await asyncio.wait_for(downloads.done.wait(), timeout=_RECV_TIMEOUT)
    downloads.done.clear()
    # Same again without the explicit session_id: the connection itself is bound.
    await _send(ws, "local_llm.install", name="hf-model")
    await asyncio.wait_for(downloads.done.wait(), timeout=_RECV_TIMEOUT)
    assert downloads.tokens == [None, None]


async def test_download_survives_the_requesting_window_closing_mid_token_request(
    server: TestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = _TokenRecordingDownloads(monkeypatch)
    client = aiohttp.ClientSession()
    conn = await client.ws_connect(f"http://127.0.0.1:{server.port}/ws")
    try:
        await _add_hf(conn)
        await _send(conn, "local_llm.install", name="hf-model")
        while True:
            env = await _recv(conn)
            if env.kind == "request" and env.payload.get("type") == "hf_token.request":
                break
        await conn.close()
        await asyncio.wait_for(downloads.done.wait(), timeout=_RECV_TIMEOUT)
    finally:
        await client.close()
    assert downloads.tokens == [None]


class _ImpatientAsyncio:
    """The real :mod:`asyncio`, except every ``wait_for`` gives up after 50 ms."""

    def __getattr__(self, name: str) -> object:
        return getattr(asyncio, name)

    @staticmethod
    async def wait_for(awaitable: Awaitable[object], timeout: float | None) -> object:
        return await asyncio.wait_for(awaitable, timeout=0.05)


async def test_download_proceeds_without_a_token_when_the_extension_never_answers(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = _TokenRecordingDownloads(monkeypatch)
    await _add_hf(ws)
    monkeypatch.setattr(f"{_APP}.asyncio", _ImpatientAsyncio())
    await _send(ws, "local_llm.install", name="hf-model")
    # The token request goes unanswered; the download starts anyway.
    await asyncio.wait_for(downloads.done.wait(), timeout=_RECV_TIMEOUT)
    assert downloads.tokens == [None]


async def test_a_gated_repo_rejection_revokes_the_token_and_reports_the_error(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _gated(_self: LocalModelManager, *a: object, **k: object) -> None:
        response = httpx.Response(403, request=httpx.Request("GET", "https://hf.invalid/x"))
        try:
            raise GatedRepoError("gated", response=response)
        except GatedRepoError as exc:
            raise LocalModelError("access denied") from exc

    monkeypatch.setattr(LocalModelManager, "download_model", _gated)
    await _add_hf(ws)
    await _send(ws, "local_llm.install", name="hf-model")
    assert (await _event(ws))["type"] == "local_llm.registry_state"  # kickoff
    assert (await _event(ws))["type"] == "hf_token.revoke"
    error = await _event(ws)
    assert error["code"] == "local_llm_error"
    assert "access denied" in str(error["message"])
    assert (await _event(ws))["type"] == "local_llm.registry_state"


# ---------------------------------------------------------------------------
# DwarfStar entries: install builds instead of downloading (doc/DS4_BACKEND.md §4)
# ---------------------------------------------------------------------------


def _shipped_ds4_entry_name() -> str:
    from kodo.llms import ENGINE_DS4, get_local_registry

    names = [e.name for e in get_local_registry(kodo_user_dir()).values() if e.engine == ENGINE_DS4]
    assert names, "this test needs at least one shipped ds4 entry"
    return names[0]


class _RecordingDs4Builds:
    """Records every ``install_ds4_model`` call; a plain download would be a bug."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.done = asyncio.Event()

        async def _build(
            manager: LocalModelManager,
            model_id: str,
            spec: object,
            kodo_dir: Path,
            *,
            token: str | None = None,
            log: object = None,
        ) -> None:
            self.calls.append((model_id, str(getattr(spec, "output_filename", "")), token))
            self.done.set()

        async def _no_download(*a: object, **k: object) -> None:
            raise AssertionError("a ds4 entry must not be downloaded verbatim")

        monkeypatch.setattr(f"{_APP}.install_ds4_model", _build)
        monkeypatch.setattr(LocalModelManager, "download_model", _no_download)
        monkeypatch.setattr(LocalModelManager, "resume_download", _no_download)


async def test_installing_a_ds4_entry_builds_it(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kodo.llms import get_local_registry
    from kodo.llms.ds4 import ds4_model_for

    builds = _RecordingDs4Builds(monkeypatch)
    name = _shipped_ds4_entry_name()
    entry = get_local_registry(kodo_user_dir())[name]
    spec = ds4_model_for(entry.repo_id, entry.filename)
    assert spec is not None

    await _send(ws, "local_llm.install", name=name)
    assert (await _event(ws, hf_token="hf_t"))["type"] == "local_llm.registry_state"  # kickoff
    assert (await _event(ws, hf_token="hf_t"))["type"] == "local_llm.registry_state"  # done
    assert builds.calls == [(name, spec.output_filename, "hf_t")]


async def test_resuming_a_ds4_entry_rebuilds_it(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds = _RecordingDs4Builds(monkeypatch)
    name = _shipped_ds4_entry_name()
    monkeypatch.setattr(
        LocalModelManager,
        "get_record",
        lambda _self, model_id: ModelRecord(
            model_id=model_id, repo_id="r", revision="main", commit_hash=None
        ),
    )

    await _send(ws, "local_llm.resume", name=name)
    await _event(ws)
    await _event(ws)
    assert [c[0] for c in builds.calls] == [name]


# ---------------------------------------------------------------------------
# local_llm.install / resume / pause / update / check_updates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("msg_type", ["local_llm.install", "local_llm.resume", "local_llm.update"])
async def test_download_commands_without_a_name_do_nothing(
    ws: aiohttp.ClientWebSocketResponse, msg_type: str
) -> None:
    await _send(ws, msg_type, name="  ")
    await _assert_silent(ws)


async def test_check_updates_without_names_does_nothing(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    await _send(ws, "local_llm.check_updates", names="not-a-list")
    await _assert_silent(ws)


async def test_install_of_an_unknown_model_is_an_error(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    await _send(ws, "local_llm.install", name="ghost")
    error = await _event(ws)
    assert error["type"] == "error"
    assert "ghost" in str(error["message"])


async def test_resume_without_a_download_record_is_an_error(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    await _send(ws, "local_llm.resume", name="ghost")
    error = await _event(ws)
    assert error["code"] == "local_llm_error"
    assert "nothing to resume" in str(error["message"])


async def test_resume_continues_a_recorded_download(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    resumed: list[str] = []
    record = ModelRecord(
        model_id="hf-model", repo_id="acme/hf-model", revision="main", commit_hash=None
    )

    async def _resume(_self: LocalModelManager, name: str, *, token: str | None = None) -> None:
        resumed.append(name)

    monkeypatch.setattr(LocalModelManager, "get_record", lambda _self, name: record)
    monkeypatch.setattr(LocalModelManager, "resume_download", _resume)
    monkeypatch.setattr(
        LocalModelManager,
        "get_model_path",
        lambda _self, name: Path("/fake/hf.gguf") if resumed else None,
    )
    await _add_hf(ws)
    await _send(ws, "local_llm.resume", name="hf-model")
    assert _entry(await _event(ws), "hf-model")["installed"] is False
    assert _entry(await _event(ws), "hf-model")["installed"] is True
    assert resumed == ["hf-model"]


async def test_pause_signals_the_manager_and_pushes_registry_state(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    paused: list[str] = []
    monkeypatch.setattr(LocalModelManager, "pause_download", lambda _self, n: paused.append(n))
    await _send(ws, "local_llm.pause", name="hf-model")
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    await _send(ws, "local_llm.pause", name="")
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    assert paused == ["hf-model"]


# ---------------------------------------------------------------------------
# Catalog refreshes
# ---------------------------------------------------------------------------


async def test_openrouter_refresh_replies_with_the_cached_catalog(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    refreshed: list[Path] = []

    async def _refresh(kodo_dir: Path) -> None:
        refreshed.append(kodo_dir)

    monkeypatch.setattr(f"{_APP}.refresh_openrouter_catalog", _refresh)
    reply = await _request(ws, "openrouter.models.refresh")
    assert reply == {"type": "openrouter.models.refresh.ack", "models": []}
    assert len(refreshed) == 1


async def test_openrouter_catalog_wire_carries_visible_models_and_reasoning_facts(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _refresh(kodo_dir: Path) -> None:
        cache = kodo_dir / "etc" / "openrouter-models.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        model = {
            "id": "a/thinker",
            "name": "A: Thinker",
            "context_length": 1000,
            "price_prompt": 0.000001,
            "price_completion": 0.000002,
            "price_cache_read": 0.0,
            "price_cache_write": 0.0,
            "supports_reasoning": True,
            "max_completion_tokens": 500,
            "reasoning_efforts": ["low", "high", "xhigh"],
            "reasoning_default": "high",
            "reasoning_mandatory": True,
            "expiration_date": "",
            "alias_target": "",
        }
        router = {"id": "openrouter/auto", "supports_reasoning": True, "reasoning_efforts": None}
        expiring = {"id": "old/model", "expiration_date": "2026-12-31"}
        cache.write_text(
            json.dumps(
                {
                    "schema": OPENROUTER_CATALOG_SCHEMA,
                    "models": [model, router, expiring],
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(f"{_APP}.refresh_openrouter_catalog", _refresh)
    reply = await _request(ws, "openrouter.models.refresh")
    models = cast(list[dict[str, object]], reply["models"])

    assert [m["id"] for m in models] == ["a/thinker", "openrouter/auto"]
    assert models[0] == {
        "id": "a/thinker",
        "name": "A: Thinker",
        "context_length": 1000,
        "price_prompt": 0.000001,
        "price_completion": 0.000002,
        "price_cache_read": 0.0,
        "price_cache_write": 0.0,
        "supports_reasoning": True,
        "max_completion_tokens": 500,
        "reasoning_efforts": ["low", "high", "xhigh"],
        "reasoning_default": "high",
        "reasoning_mandatory": True,
        "alias_target": "",
    }
    assert models[1]["reasoning_efforts"] is None


async def test_bedrock_refresh_uses_the_request_credentials_and_default_region(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    async def _refresh(_kodo_dir: Path, api_key: str, region: str) -> None:
        calls.append((api_key, region))

    monkeypatch.setattr(f"{_APP}.refresh_bedrock_catalog", _refresh)
    reply = await _request(ws, "bedrock.models.refresh", api_key="k", region="")
    assert reply == {
        "type": "bedrock.models.refresh.ack",
        "models": [],
        "region": DEFAULT_BEDROCK_REGION,
        "tier_defaults": reply["tier_defaults"],
    }
    assert set(reply["tier_defaults"]) == {"low", "medium", "high", "max"}
    assert calls == [("k", DEFAULT_BEDROCK_REGION)]


_CLOUD_VENDOR_KEYS = {
    "display_name",
    "fetched_at",
    "refresh_error",
    "tier_defaults",
    "models",
    "deprecated_model_ids",
}
_CLOUD_MODEL_KEYS = {
    "model_id",
    "name",
    "description",
    "recommendation",
    "context_window",
    "max_output_tokens",
    "pricing",
    "thinking_tiers",
    "thinking_default",
}


def _expected_vendor_payload(vendor: str) -> dict[str, object]:
    kodo_dir = kodo_user_dir()
    models = get_cloud_registry(kodo_dir)[vendor]
    return {
        "display_name": get_cloud_vendor_display_name(vendor),
        "tier_defaults": {
            t: get_cloud_tier_default(vendor, t, kodo_dir) for t in ("low", "medium", "high", "max")
        },
        "model_ids": [m.model_id for m in models],
        "pricing": [
            None
            if m.pricing is None
            else {
                "input": m.pricing.base.input,
                "output": m.pricing.base.output,
                "cache_write": m.pricing.base.cache_write,
                "cache_read": m.pricing.base.cache_read,
            }
            for m in models
        ],
        "thinking_tiers": [list(m.thinking_tiers) for m in models],
        "deprecated_model_ids": [
            m.model_id for m in CloudCatalogStore(kodo_dir).read(vendor).models if m.deprecated
        ],
    }


def _check_vendor_payload(vendor: str, payload: object) -> None:
    assert isinstance(payload, dict)
    assert set(payload) == _CLOUD_VENDOR_KEYS
    expected = _expected_vendor_payload(vendor)
    assert payload["display_name"] == expected["display_name"]
    assert payload["tier_defaults"] == expected["tier_defaults"]
    models = payload["models"]
    assert isinstance(models, list)
    assert all(set(m) == _CLOUD_MODEL_KEYS for m in models)
    assert [m["model_id"] for m in models] == expected["model_ids"]
    assert [m["pricing"] for m in models] == expected["pricing"]
    assert [m["thinking_tiers"] for m in models] == expected["thinking_tiers"]
    assert payload["deprecated_model_ids"] == expected["deprecated_model_ids"]


async def test_hello_ack_carries_every_catalog_vendor(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    ack = await _request(ws, "hello", client="test", window_id="w1")
    registry = ack["cloud_registry"]
    assert isinstance(registry, dict)
    assert list(registry) == list(CATALOG_VENDORS)
    for vendor in CATALOG_VENDORS:
        _check_vendor_payload(vendor, registry[vendor])
        assert registry[vendor]["fetched_at"] is None  # the shipped snapshot
        assert registry[vendor]["refresh_error"] is None


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_cloud_models_refresh_writes_the_catalog_and_replies_with_it(
    vendor: str, ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = catalog_source(vendor)
    assert source is not None
    if source.live:  # replay the shipped snapshot instead of calling the vendor's API
        shipped = CloudCatalogStore(Path("/nonexistent-kodo-dir")).read(vendor).models

        async def replay(api_key: str, session: object) -> list[CloudModelInfo]:
            return list(shipped)

        monkeypatch.setattr(source, "fetch", replay)
    reply = await _request(ws, "cloud.models.refresh", vendor=vendor, api_key="sk-x")
    assert reply["type"] == "cloud.models.refresh.ack"
    assert reply["vendor"] == vendor
    assert reply["ok"] is True and reply["error"] is None
    _check_vendor_payload(vendor, reply["registry"])
    registry = reply["registry"]
    assert isinstance(registry, dict) and registry["fetched_at"] is not None


async def test_tier_defaults_follow_the_settings_that_move_them(
    _temp_home: Path, ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hello.ack's and cloud.models.refresh.ack's tier defaults are the ones a dispatch runs."""
    vendor, settings = "meta", {"meta_contributor_tier": True}
    kodo_dir = kodo_user_dir()
    tiers = ("low", "medium", "high", "max")
    moved = {t: get_cloud_tier_default(vendor, t, kodo_dir, settings) for t in tiers}
    assert moved != {t: get_cloud_tier_default(vendor, t, kodo_dir) for t in tiers}, (
        "premise: meta_contributor_tier moves at least one Meta tier default"
    )
    settings_path = _temp_home / ".kodo" / "etc" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings), encoding="utf-8")

    ack = await _request(ws, "hello", client="test", window_id="w1")
    registry = ack["cloud_registry"]
    assert isinstance(registry, dict)
    assert registry[vendor]["tier_defaults"] == moved

    source = catalog_source(vendor)
    assert source is not None
    shipped = CloudCatalogStore(Path("/nonexistent-kodo-dir")).read(vendor).models

    async def replay(api_key: str, session: object) -> list[CloudModelInfo]:
        return list(shipped)

    monkeypatch.setattr(source, "fetch", replay)
    reply = await _request(ws, "cloud.models.refresh", vendor=vendor, api_key="sk-x")
    refreshed = reply["registry"]
    assert isinstance(refreshed, dict)
    assert refreshed["tier_defaults"] == moved


async def test_a_deprecated_model_is_named_apart_from_a_removed_one(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client tells a still-working deprecated pick from an id the catalog dropped."""
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    shipped = CloudCatalogStore(Path("/nonexistent-kodo-dir")).read(vendor).models
    current = [m for m in shipped if not m.deprecated]
    assert current, "premise: the shipped catalog holds a current model"
    hidden = CloudModelInfo(
        vendor=vendor, model_id="kodo-test-deprecated", name="d", deprecated=True
    )

    async def replay(api_key: str, session: object) -> list[CloudModelInfo]:
        return [*current, hidden]

    monkeypatch.setattr(source, "fetch", replay)
    reply = await _request(ws, "cloud.models.refresh", vendor=vendor, api_key="sk-x")
    registry = reply["registry"]
    assert isinstance(registry, dict)
    assert "kodo-test-deprecated" in registry["deprecated_model_ids"]
    assert "kodo-test-deprecated" not in [m["model_id"] for m in registry["models"]]
    assert not set(registry["deprecated_model_ids"]) & {m.model_id for m in current}


async def test_config_reload_ack_carries_the_tier_defaults_a_setting_moved(
    _temp_home: Path, ws: aiohttp.ClientWebSocketResponse
) -> None:
    """Turning meta_contributor_tier on is a settings write + config.reload; the ack shows it."""
    vendor, settings = "meta", {"meta_contributor_tier": True}
    kodo_dir = kodo_user_dir()
    before = await _request(ws, "config.reload")
    registry = before["cloud_registry"]
    assert isinstance(registry, dict)
    moved = {
        t: get_cloud_tier_default(vendor, t, kodo_dir, settings)
        for t in ("low", "medium", "high", "max")
    }
    assert registry[vendor]["tier_defaults"] != moved, (
        "premise: meta_contributor_tier moves at least one Meta tier default"
    )
    settings_path = _temp_home / ".kodo" / "etc" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings), encoding="utf-8")

    after = await _request(ws, "config.reload")
    assert after["type"] == "config.reload.ack"
    reloaded = after["cloud_registry"]
    assert isinstance(reloaded, dict)
    assert set(reloaded) == set(CATALOG_VENDORS)
    assert reloaded[vendor]["tier_defaults"] == moved


async def test_cloud_models_refresh_failure_reports_the_error_without_the_key(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None

    async def failing_fetch(api_key: str, session: object) -> list[object]:
        raise RuntimeError(f"bad key {api_key}")

    monkeypatch.setattr(source, "fetch", failing_fetch)
    reply = await _request(ws, "cloud.models.refresh", vendor=vendor, api_key="sk-secret-123")
    assert reply["ok"] is False
    error = reply["error"]
    assert isinstance(error, str) and "bad key" in error and "sk-secret-123" not in error
    registry = reply["registry"]
    assert isinstance(registry, dict)
    assert registry["refresh_error"] == error
    assert registry["fetched_at"] is None


async def test_a_slow_cloud_models_refresh_does_not_hold_up_other_control_messages(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    async with aiohttp.ClientSession() as session:
        models = await source.fetch("", session)
    release = asyncio.Event()

    async def gated_fetch(api_key: str, session: object) -> list[object]:
        await release.wait()
        return list(models)

    monkeypatch.setattr(source, "fetch", gated_fetch)
    monkeypatch.setattr(f"{_APP}.list_bedrock_profiles", lambda: ["default"])
    refresh_id = await _send(ws, "cloud.models.refresh", vendor=vendor, api_key="sk-x")
    other = await _request(ws, "bedrock.profiles.list")
    assert other["type"] == "bedrock.profiles.list.ack"
    release.set()
    while True:
        env = await _recv(ws)
        if env.kind == "response" and env.correlation_id == refresh_id:
            break
    assert env.payload["type"] == "cloud.models.refresh.ack"
    assert env.payload["ok"] is True


async def test_cloud_models_refresh_of_an_unknown_vendor_is_not_ok(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    reply = await _request(ws, "cloud.models.refresh", vendor="openrouter", api_key="k")
    assert reply == {
        "type": "cloud.models.refresh.ack",
        "vendor": "openrouter",
        "ok": False,
        "error": reply["error"],
        "registry": None,
    }
    assert isinstance(reply["error"], str) and reply["error"]


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_cloud_models_refresh_with_an_empty_key_is_not_ok(
    vendor: str, ws: aiohttp.ClientWebSocketResponse
) -> None:
    reply = await _request(ws, "cloud.models.refresh", vendor=vendor, api_key="")
    assert reply["ok"] is False and reply["error"]
    _check_vendor_payload(vendor, reply["registry"])
    assert not CloudCatalogStore(kodo_user_dir()).path(vendor).exists()


async def test_bedrock_profiles_are_listed(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{_APP}.list_bedrock_profiles", lambda: ["default", "work"])
    assert await _request(ws, "bedrock.profiles.list") == {
        "type": "bedrock.profiles.list.ack",
        "profiles": ["default", "work"],
    }


async def test_bedrock_token_generate_passes_profile_and_region(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    async def _mint(profile: str, region: str) -> BedrockToken:
        calls.append((profile, region))
        return BedrockToken("bedrock-api-key-t", 100.0, 3700.0)

    monkeypatch.setattr(f"{_APP}.mint_bedrock_token", _mint)
    reply = await _request(ws, "bedrock.token.generate", profile="work", region="eu-west-1")
    assert reply == {
        "type": "bedrock.token.generate.ack",
        "token": "bedrock-api-key-t",
        "issued_at": 100.0,
        "expires_at": 3700.0,
    }
    assert calls == [("work", "eu-west-1")]


async def test_bedrock_token_generate_reports_a_failure_to_the_client(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _mint(_profile: str, _region: str) -> BedrockToken:
        raise BedrockTokenError("The SSO session has expired")

    monkeypatch.setattr(f"{_APP}.mint_bedrock_token", _mint)
    reply = await _request(ws, "bedrock.token.generate", profile="", region="")
    assert reply == {
        "type": "bedrock.token.generate.ack",
        "error": "The SSO session has expired",
    }


# ---------------------------------------------------------------------------
# Adding and removing custom entries
# ---------------------------------------------------------------------------


async def test_registry_get_replies_with_the_current_registry(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    add_local_entry(
        kodo_user_dir(),
        LocalLLMEntry(name="seeded", kind="custom_hf", repo_id="acme/a", filename="a.gguf"),
    )
    await _send(ws, "local_llm.registry_get")
    assert "seeded" in _names(await _event(ws))


async def test_add_file_treats_an_unparseable_context_window_as_unset(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    model = tmp_path / "a.gguf"
    model.write_bytes(b"GGUF")
    await _send(ws, "local_llm.add_file", name="file-model", path=str(model), context_window="lots")
    assert _entry(await _event(ws), "file-model")["context_window"] == 0


async def test_add_file_lists_an_installed_entry_at_its_path(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    model = tmp_path / "local.gguf"
    entry = _entry(await _add_file(ws, model), "file-model")
    assert entry["kind"] == "custom_file"
    assert entry["installed"] is True
    assert entry["installed_path"] == str(model)


async def test_add_file_whose_file_is_gone_is_not_installed(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    await _send(ws, "local_llm.add_file", name="file-model", path=str(tmp_path / "missing.gguf"))
    entry = _entry(await _event(ws), "file-model")
    assert entry["installed"] is False
    assert entry["installed_path"] is None


async def test_add_file_requires_name_and_path(ws: aiohttp.ClientWebSocketResponse) -> None:
    await _send(ws, "local_llm.add_file", name="file-model", path="")
    assert "required" in str((await _event(ws))["message"])


async def test_add_file_rejects_a_duplicate_name(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    await _add_file(ws, tmp_path / "a.gguf")
    await _send(ws, "local_llm.add_file", name="file-model", path=str(tmp_path / "a.gguf"))
    assert "already exists" in str((await _event(ws))["message"])


async def test_add_server_url_is_always_installed_and_has_no_local_path(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    await _send(ws, "local_llm.add_server_url", name="remote", url="http://10.0.0.2:8080")
    entry = _entry(await _event(ws), "remote")
    assert entry["kind"] == "custom_server_url"
    assert entry["installed"] is True
    assert entry["installed_path"] is None
    assert entry["default_profile_args"] == {}


async def test_add_server_url_requires_name_and_url(ws: aiohttp.ClientWebSocketResponse) -> None:
    await _send(ws, "local_llm.add_server_url", name="remote", url="")
    assert "required" in str((await _event(ws))["message"])


async def test_add_server_url_rejects_a_duplicate_name(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    for _ in range(2):
        await _send(ws, "local_llm.add_server_url", name="remote", url="http://h:1")
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    assert "already exists" in str((await _event(ws))["message"])


async def test_remove_drops_a_custom_entry(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    await _add_file(ws, tmp_path / "a.gguf")
    await _send(ws, "local_llm.remove", name="file-model")
    assert "file-model" not in _names(await _event(ws))


async def test_remove_of_a_downloadable_entry_also_deletes_its_download(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    uninstalled: list[str] = []
    record = ModelRecord(
        model_id="hf-model", repo_id="acme/hf-model", revision="main", commit_hash=None
    )
    monkeypatch.setattr(LocalModelManager, "get_record", lambda _self, name: record)
    monkeypatch.setattr(LocalModelManager, "uninstall", lambda _self, n: uninstalled.append(n))
    await _add_hf(ws)
    await _send(ws, "local_llm.remove", name="hf-model")
    assert "hf-model" not in _names(await _event(ws))
    assert uninstalled == ["hf-model"]


async def test_remove_of_an_unknown_entry_is_an_error(
    ws: aiohttp.ClientWebSocketResponse,
) -> None:
    await _send(ws, "local_llm.remove", name="ghost")
    error = await _event(ws)
    assert error["type"] == "error"
    assert "ghost" in str(error["message"])


#: Two shipped catalog files: one to override, one to leave alone.
_SHIPPED_FILE, _OTHER_SHIPPED_FILE = sorted(
    p for p in BUILTIN_CATALOG_DIR.glob("*/*.json") if p.name != MTP_SIDECARS_FILENAME
)[:2]


def _write_user_catalog_file(base_llm: str, name: str, body: dict[str, object]) -> Path:
    path = user_catalog_dir(kodo_user_dir()) / base_llm / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _shipped_body() -> dict[str, object]:
    return cast("dict[str, object]", json.loads(_SHIPPED_FILE.read_text(encoding="utf-8")))


async def test_registry_marks_exactly_the_entries_user_catalog_files_define(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    _write_user_catalog_file("My-Family", "my-model", _shipped_body())
    _write_user_catalog_file(
        _SHIPPED_FILE.parent.name, _SHIPPED_FILE.stem, {**_shipped_body(), "description": "mine"}
    )
    payload = await _add_file(ws, tmp_path / "a.gguf")

    assert _entry(payload, "my-model")["user_catalog"] is True
    assert _entry(payload, _SHIPPED_FILE.stem)["user_catalog"] is True  # an override
    assert _entry(payload, _OTHER_SHIPPED_FILE.stem)["user_catalog"] is False
    assert _entry(payload, "file-model")["user_catalog"] is False  # custom_*, not a file


async def test_registry_marks_every_entry_of_a_historical_family_historical(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    superseded = sorted(SUPERSEDED_FAMILIES)[0]
    assert (BUILTIN_CATALOG_DIR / superseded).is_dir(), (
        f"this test assumes the superseded family {superseded} ships in the catalog"
    )
    _write_user_catalog_file("My-Family", "my-model", _shipped_body())
    _write_user_catalog_file(superseded, "my-superseded-model", _shipped_body())
    payload = await _add_file(ws, tmp_path / "a.gguf")
    registry = cast("list[dict[str, object]]", payload["local_registry"])

    for entry in registry:
        assert entry["historical"] is is_historical_family(str(entry["base_llm"])), entry["name"]
    assert {entry["historical"] for entry in registry} == {True, False}
    assert _entry(payload, "my-superseded-model")["historical"] is True  # follows the family
    assert _entry(payload, "my-model")["historical"] is False  # a family kodo does not ship
    assert _entry(payload, "file-model")["historical"] is False  # custom_*, no family


async def test_remove_of_a_user_catalog_entry_deletes_its_file_and_its_download(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    uninstalled: list[str] = []
    record = ModelRecord(model_id="my-model", repo_id="acme/x", revision="main", commit_hash=None)
    monkeypatch.setattr(LocalModelManager, "get_record", lambda _self, name: record)
    monkeypatch.setattr(LocalModelManager, "uninstall", lambda _self, n: uninstalled.append(n))
    path = _write_user_catalog_file("My-Family", "my-model", _shipped_body())

    await _send(ws, "local_llm.remove", name="my-model")

    assert "my-model" not in _names(await _event(ws))
    assert not path.exists()
    assert uninstalled == ["my-model"]


async def test_remove_of_a_user_override_reverts_to_the_shipped_entry_not_installed(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    uninstalled: list[str] = []
    name = _SHIPPED_FILE.stem
    record = ModelRecord(model_id=name, repo_id="acme/x", revision="main", commit_hash=None)
    monkeypatch.setattr(LocalModelManager, "get_record", lambda _self, n: record)
    monkeypatch.setattr(LocalModelManager, "uninstall", lambda _self, n: uninstalled.append(n))
    _write_user_catalog_file(
        _SHIPPED_FILE.parent.name, name, {**_shipped_body(), "description": "mine"}
    )

    await _send(ws, "local_llm.remove", name=name)

    entry = _entry(await _event(ws), name)
    assert entry["user_catalog"] is False
    assert entry["description"] == _shipped_body()["description"]
    assert uninstalled == [name]


async def test_remove_of_a_shipped_entry_is_an_error_and_keeps_its_download(
    ws: aiohttp.ClientWebSocketResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    uninstalled: list[str] = []
    name = _SHIPPED_FILE.stem
    record = ModelRecord(model_id=name, repo_id="acme/x", revision="main", commit_hash=None)
    monkeypatch.setattr(LocalModelManager, "get_record", lambda _self, n: record)
    monkeypatch.setattr(LocalModelManager, "uninstall", lambda _self, n: uninstalled.append(n))

    await _send(ws, "local_llm.remove", name=name)

    error = await _event(ws)
    assert error["type"] == "error"
    assert "built-in" in str(error["message"])
    assert uninstalled == []


# ---------------------------------------------------------------------------
# llama-server override binary
# ---------------------------------------------------------------------------


async def test_llama_server_override_set_and_remove(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    binary = tmp_path / "llama-server"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    await _send(ws, "llama_server_override.set", path=str(binary))
    assert (await _event(ws))["llama_server_override_path"] == str(binary)

    await _send(ws, "llama_server_override.remove")
    assert (await _event(ws))["llama_server_override_path"] is None


async def test_llama_server_override_set_rejects_a_missing_file(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path
) -> None:
    await _send(ws, "llama_server_override.set", path=str(tmp_path / "nope"))
    error = await _event(ws)
    assert error["type"] == "error"
    assert "nope" in str(error["message"])


# ---------------------------------------------------------------------------
# Restarting a running llama-server after a profile change
# ---------------------------------------------------------------------------


async def _file_model_with_profile(
    ws: aiohttp.ClientWebSocketResponse, tmp_path: Path, home: Path
) -> str:
    """Select a custom_file model, give it an active profile, return the profile id."""
    await _add_file(ws, tmp_path / "a.gguf")
    _select_local_model(home, "file-model")
    await _send(ws, "local_llm.add_profile", name="file-model", profile_name="Tight")
    profiles = cast("list[dict[str, object]]", _entry(await _event(ws), "file-model")["profiles"])
    profile_id = str(profiles[0]["id"])
    await _send(ws, "local_llm.set_active_profile", name="file-model", profile_id=profile_id)
    assert _entry(await _event(ws), "file-model")["active_profile"] == profile_id
    return profile_id


async def test_editing_the_active_profile_leaves_the_running_server_alone(
    ws: aiohttp.ClientWebSocketResponse,
    rec: _Recorder,
    tmp_path: Path,
    _temp_home: Path,
) -> None:
    # llama-server changes only when a prompt needs another command line
    # (doc/SESSION_LLM_BINDING.md D1), never on a profile edit.
    profile_id = await _file_model_with_profile(ws, tmp_path, _temp_home)
    rec.active = _FakeLlamaServer("file-model")
    await _send(
        ws,
        "local_llm.update_profile",
        name="file-model",
        profile_id=profile_id,
        profile_name="Tighter",
    )
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    assert rec.active.stops == 0


async def test_removing_the_active_profile_leaves_the_running_server_alone(
    ws: aiohttp.ClientWebSocketResponse,
    rec: _Recorder,
    tmp_path: Path,
    _temp_home: Path,
) -> None:
    profile_id = await _file_model_with_profile(ws, tmp_path, _temp_home)
    rec.active = _FakeLlamaServer("file-model")
    await _send(ws, "local_llm.remove_profile", name="file-model", profile_id=profile_id)
    entry = _entry(await _event(ws), "file-model")
    assert entry["active_profile"] == ""
    assert rec.active.stops == 0


async def test_a_server_running_another_model_is_not_restarted(
    ws: aiohttp.ClientWebSocketResponse,
    rec: _Recorder,
    tmp_path: Path,
    _temp_home: Path,
) -> None:
    profile_id = await _file_model_with_profile(ws, tmp_path, _temp_home)
    rec.active = _FakeLlamaServer("some-other-model")
    await _send(ws, "local_llm.remove_profile", name="file-model", profile_id=profile_id)
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    assert rec.active.stops == 0


async def test_an_unreadable_settings_file_means_no_model_is_selected(
    ws: aiohttp.ClientWebSocketResponse,
    rec: _Recorder,
    tmp_path: Path,
    _temp_home: Path,
) -> None:
    profile_id = await _file_model_with_profile(ws, tmp_path, _temp_home)
    rec.active = _FakeLlamaServer("file-model")
    _settings_path(_temp_home).write_text("{broken", encoding="utf-8")
    await _send(ws, "local_llm.set_active_profile", name="file-model", profile_id="")
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    await _send(ws, "local_llm.set_active_profile", name="file-model", profile_id=profile_id)
    assert (await _event(ws))["type"] == "local_llm.registry_state"
    assert rec.active.stops == 0


# ---------------------------------------------------------------------------
# llama.start / llama.stop
# ---------------------------------------------------------------------------


async def test_llama_start_without_a_selected_model_reports_an_error(
    ws: aiohttp.ClientWebSocketResponse, _temp_home: Path
) -> None:
    _settings_path(_temp_home).write_text(json.dumps({"models": {"local": ""}}), "utf-8")
    await _send(ws, "llama.start")
    state = await _event(ws)
    assert state == {
        "type": "llama.state",
        "running": False,
        "model": None,
        "error": "No local model selected",
    }


async def test_llama_start_with_an_unknown_model_reports_an_error(
    ws: aiohttp.ClientWebSocketResponse, _temp_home: Path
) -> None:
    _select_local_model(_temp_home, "ghost")
    await _send(ws, "llama.start")
    state = await _event(ws)
    assert state["running"] is False
    assert "ghost" in str(state["error"])


async def test_llama_start_on_a_server_url_entry_stops_an_idle_managed_server(
    ws: aiohttp.ClientWebSocketResponse, rec: _Recorder, _temp_home: Path
) -> None:
    await _send(ws, "local_llm.add_server_url", name="remote", url="http://h:1")
    await _event(ws)
    _select_local_model(_temp_home, "remote")
    rec.active = _FakeLlamaServer("file-model")
    await _send(ws, "llama.start")
    assert (await _event(ws)) == {"type": "llama.state", "running": False, "model": None}
    assert rec.active.stops == 1


def _plan_without_llamacpp(monkeypatch: pytest.MonkeyPatch) -> None:
    """``llama.start`` plans the command line before it launches; no llama.cpp here."""
    monkeypatch.setattr(
        f"{_APP}.plan_llama_command",
        lambda entry, _kodo_dir: ("llama-server", "--model", entry.name),
    )


async def test_llama_start_launches_the_selected_model(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _temp_home: Path,
) -> None:
    launched: list[str] = []
    _plan_without_llamacpp(monkeypatch)

    async def _ensure(entry: LocalLLMEntry, _kodo_dir: Path) -> _FakeLlamaServer:
        launched.append(entry.name)
        return _FakeLlamaServer(entry.name, port=8123)

    monkeypatch.setattr(f"{_APP}.ensure_llama_running", _ensure)
    await _add_file(ws, tmp_path / "a.gguf")
    _select_local_model(_temp_home, "file-model")
    await _send(ws, "llama.start")
    assert (await _event(ws)) == {
        "type": "llama.state",
        "running": True,
        "model": "file-model",
        "port": 8123,
    }
    assert launched == ["file-model"]


async def test_llama_start_failure_is_reported(
    ws: aiohttp.ClientWebSocketResponse,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _temp_home: Path,
) -> None:
    _plan_without_llamacpp(monkeypatch)

    async def _ensure(_entry: object, _kodo_dir: Path) -> _FakeLlamaServer:
        raise RuntimeError("no llama.cpp installed")

    monkeypatch.setattr(f"{_APP}.ensure_llama_running", _ensure)
    await _add_file(ws, tmp_path / "a.gguf")
    _select_local_model(_temp_home, "file-model")
    await _send(ws, "llama.start")
    state = await _event(ws)
    assert state["running"] is False
    assert state["error"] == "no llama.cpp installed"


async def test_llama_stop_stops_the_active_server(
    ws: aiohttp.ClientWebSocketResponse, rec: _Recorder
) -> None:
    rec.active = _FakeLlamaServer("m")
    await _send(ws, "llama.stop")
    assert (await _event(ws)) == {"type": "llama.state", "running": False, "model": None}
    assert rec.active.stops == 1


# ---------------------------------------------------------------------------
# Startup / shutdown hooks
# ---------------------------------------------------------------------------


class _AdoptingLlamaServer:
    """Replaces the LlamaServer class at startup: records what it is asked to adopt."""

    adopted: list[tuple[str, int, int]] = []
    active: _FakeLlamaServer | None = None

    def __init__(self, config: LlamaServerConfig) -> None:
        self.__model = config.model_name

    def adopt(self, running: RunningServer) -> None:
        type(self).adopted.append((self.__model, running.pid, running.port))

    @classmethod
    def get_active_llama_server(cls) -> _FakeLlamaServer | None:
        return cls.active


async def test_startup_adopts_a_running_server_and_spares_its_model(
    monkeypatch: pytest.MonkeyPatch, rec: _Recorder, _temp_home: Path
) -> None:
    purged_keep: list[tuple[str, ...]] = []
    running = RunningServer(pid=424242, host="127.0.0.1", port=8042, model="kept-model")
    _AdoptingLlamaServer.adopted = []

    def _purge(_kodo_dir: Path, *, keep: tuple[str, ...]) -> None:
        purged_keep.append(keep)

    monkeypatch.setattr(f"{_APP}.LlamaServer", _AdoptingLlamaServer)
    monkeypatch.setattr(f"{_APP}.find_installed", lambda _dir: _install(1))
    monkeypatch.setattr(f"{_APP}.find_running_server", lambda _dir: running)
    monkeypatch.setattr(f"{_APP}.purge_unknown_local_models", _purge)
    monkeypatch.setattr(
        LocalModelManager, "get_model_path", lambda _self, name: Path(f"/fake/{name}.gguf")
    )

    srv = TestServer(create_app(Config()))
    await srv.start_server()
    await srv.close()

    assert _AdoptingLlamaServer.adopted == [("kept-model", 424242, 8042)]
    assert purged_keep == [("kept-model",)]
    assert rec.titler_starts == [DEFAULT_HOUSEKEEPER_LLM_ID]


async def test_startup_does_not_adopt_a_server_whose_model_is_not_downloaded(
    monkeypatch: pytest.MonkeyPatch, _temp_home: Path
) -> None:
    running = RunningServer(pid=424242, host="127.0.0.1", port=8042, model="")
    _AdoptingLlamaServer.adopted = []
    purged_keep: list[tuple[str, ...]] = []

    def _purge(_kodo_dir: Path, *, keep: tuple[str, ...]) -> None:
        purged_keep.append(keep)

    monkeypatch.setattr(f"{_APP}.LlamaServer", _AdoptingLlamaServer)
    monkeypatch.setattr(f"{_APP}.find_running_server", lambda _dir: running)
    monkeypatch.setattr(f"{_APP}.purge_unknown_local_models", _purge)

    srv = TestServer(create_app(Config()))
    await srv.start_server()
    await srv.close()

    assert _AdoptingLlamaServer.adopted == []
    assert purged_keep == [()]


class _AdoptingByExecutable(_AdoptingLlamaServer):
    """Records the binary each adopted server's config names."""

    executables: list[Path] = []

    def __init__(self, config: LlamaServerConfig) -> None:
        super().__init__(config)
        type(self).executables.append(config.executable)


async def test_startup_adopts_a_ds4_server_with_its_models_own_build(
    monkeypatch: pytest.MonkeyPatch, _temp_home: Path
) -> None:
    """A surviving ds4-server of a model on an extra build is that build's binary."""
    name, build = _an_entry_on_another_ds4_build()
    _record_every_pinned_ds4_build(_temp_home)
    running = RunningServer(pid=424242, host="127.0.0.1", port=8042, model=name, engine="ds4")
    _AdoptingByExecutable.adopted = []
    _AdoptingByExecutable.executables = []
    monkeypatch.setattr(f"{_APP}.LlamaServer", _AdoptingByExecutable)
    monkeypatch.setattr(f"{_APP}.find_running_server", lambda _dir: running)
    monkeypatch.setattr(f"{_APP}.purge_unknown_local_models", lambda _d, *, keep: None)
    _pretend_installed(monkeypatch, _temp_home, name)

    srv = TestServer(create_app(Config()))
    await srv.start_server()
    await srv.close()

    assert _AdoptingByExecutable.executables == [
        _temp_home / ".kodo" / "ds4" / build.short_commit / "ds4-server"
    ]


async def test_shutdown_stops_a_running_llama_server(rec: _Recorder) -> None:
    srv = TestServer(create_app(Config()))
    await srv.start_server()
    rec.active = _FakeLlamaServer("m")
    await srv.close()
    assert rec.active.stops == 1


async def test_last_window_closing_releases_the_gpu(server: TestServer, rec: _Recorder) -> None:
    rec.active = _FakeLlamaServer("m")
    client = aiohttp.ClientSession()
    conn = await client.ws_connect(f"http://127.0.0.1:{server.port}/ws")
    assert (await _request(conn, "session.release"))["type"] == "session.release.ack"
    await conn.close()
    await client.close()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _RECV_TIMEOUT
    while rec.active.stops == 0 and loop.time() < deadline:
        await asyncio.sleep(0.01)
    assert rec.active.stops == 1
    assert rec.active.is_running is False
