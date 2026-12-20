"""DwarfStar (ds4) as a second local engine: registry rules, launch, install bookkeeping.

The shard merger has its own file (test_ds4_merge.py). These cover what the
``engine`` field changes elsewhere: which knobs and base args an entry gets,
which pinned model an entry installs, the command kodo launches, how a
produced model is recorded by the model manager, and how a DwarfStar build is
found.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import platform
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from kodo.llms import (
    DS4_REASONING_EFFORT_FAMILY,
    ENGINE_DS4,
    ENGINE_LLAMACPP,
    LlmProfile,
    get_local_registry,
    local_thinking_family,
    resolve_default_profile_args,
    resolve_effective_llama_config,
)
from kodo.llms.ds4 import (
    DS4_COMMIT,
    DS4_TARBALL_SHA256,
    Ds4ModelSpec,
    ds4_install_problem,
    ds4_model_for,
    find_ds4_install,
    install_ds4,
    install_ds4_model,
    uninstall_ds4,
)
from kodo.llms.llamacpp import (
    LlamaServerConfig,
    build_llama_command,
    resolve_llama_launch,
)
from kodo.llms.local import DownloadError, FileStatus, LocalModelManager
from kodo.llms.local_registry import (
    DS4_KNOBS,
    KNOBS_BY_ID,
    SHARED_KNOBS,
    parse_catalog_entry,
)


def _ds4_entries(kodo_dir: Path) -> list[object]:
    return [e for e in get_local_registry(kodo_dir).values() if e.engine == ENGINE_DS4]


def _a_ds4_entry(kodo_dir: Path):  # noqa: ANN202 - LocalLLMEntry
    entries = [e for e in get_local_registry(kodo_dir).values() if e.engine == ENGINE_DS4]
    assert entries, "this test needs at least one shipped ds4 entry"
    return entries[0]


def _ds4_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "repo_id": "test/src",
        "filename": "model-00001-of-00002.gguf",
        "engine": ENGINE_DS4,
        "knobs": [k.id for k in DS4_KNOBS],
    }
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# Catalog files
# ---------------------------------------------------------------------------


def test_every_shipped_ds4_entry_names_a_pinned_model(tmp_path: Path) -> None:
    for entry in _ds4_entries(tmp_path):
        spec = ds4_model_for(entry.repo_id, entry.filename)
        assert spec is not None, entry.name
        assert spec.files[0] == entry.filename
        assert len(spec.revision) == 40, "a model is pinned to a commit, not a branch"
        assert len(spec.sha256) == len(hashlib.sha256().hexdigest())


def test_an_unknown_file_names_no_ds4_model(tmp_path: Path) -> None:
    entry = _a_ds4_entry(tmp_path)
    assert ds4_model_for(entry.repo_id, "other.gguf") is None


def test_a_split_ds4_model_lists_every_shard_in_order(tmp_path: Path) -> None:
    specs = [ds4_model_for(e.repo_id, e.filename) for e in _ds4_entries(tmp_path)]
    split = [s for s in specs if s is not None and s.is_split]
    assert split, "this test needs a shipped split ds4 model"
    for spec in split:
        count = len(spec.files)
        for n, name in enumerate(spec.files, start=1):
            assert name.endswith(f"-{n:05d}-of-{count:05d}.gguf"), name


def test_every_shipped_ds4_entry_offers_only_ds4_knobs(tmp_path: Path) -> None:
    ds4_ids = {k.id for k in DS4_KNOBS}
    for entry in _ds4_entries(tmp_path):
        assert {k.id for k in entry.knobs} <= ds4_ids, entry.name
        assert entry.llamacpp_version == 0
        assert not entry.mtp_supported


def test_a_ds4_file_starts_from_ds4_base_args_not_llama_ones() -> None:
    entry = parse_catalog_entry(_ds4_body(), base_llm="Fam", name="e")
    assert entry.engine == ENGINE_DS4
    assert "--jinja" not in entry.base_llama_args
    assert "--ctx" in entry.base_llama_args


def test_an_entry_without_engine_is_llama_cpp() -> None:
    body = {"repo_id": "r", "filename": "f.gguf", "knobs": [k.id for k in SHARED_KNOBS]}
    assert parse_catalog_entry(body, base_llm="Fam", name="e").engine == ENGINE_LLAMACPP


def test_an_unknown_engine_is_refused() -> None:
    with pytest.raises(ValueError, match="engine"):
        parse_catalog_entry(_ds4_body(engine="vllm"), base_llm="Fam", name="e")


def test_llama_cpp_knobs_are_refused_on_a_ds4_entry() -> None:
    with pytest.raises(ValueError, match="do not exist on the 'ds4' engine"):
        parse_catalog_entry(_ds4_body(knobs=[SHARED_KNOBS[0].id]), base_llm="Fam", name="e")


def test_ds4_knobs_are_refused_on_a_llama_cpp_entry() -> None:
    body = {"repo_id": "r", "filename": "f.gguf", "knobs": [DS4_KNOBS[0].id]}
    with pytest.raises(ValueError, match="do not exist on the 'llamacpp' engine"):
        parse_catalog_entry(body, base_llm="Fam", name="e")


def test_a_ds4_entry_cannot_require_a_llama_cpp_build() -> None:
    with pytest.raises(ValueError, match="llamacpp_version"):
        parse_catalog_entry(_ds4_body(llamacpp_version=13000), base_llm="Fam", name="e")


def test_ds4_knobs_are_in_the_knob_table() -> None:
    for knob in DS4_KNOBS:
        assert KNOBS_BY_ID[knob.id] is knob


# ---------------------------------------------------------------------------
# Launch args
# ---------------------------------------------------------------------------


def test_a_ds4_default_profile_gets_no_parallel_flag(tmp_path: Path) -> None:
    args = resolve_default_profile_args(tmp_path, _a_ds4_entry(tmp_path))
    assert "--parallel" not in args and "-np" not in args


def test_a_ds4_context_window_is_read_off_its_ctx_flag(tmp_path: Path) -> None:
    args, context = resolve_effective_llama_config(tmp_path, _a_ds4_entry(tmp_path))
    assert context == int(args["--ctx"])


def test_a_profile_context_can_be_spelled_ctx() -> None:
    assert LlmProfile(id="p", name="P", llama_args={"--ctx": "32768"}).get_context_size() == 32768


def _install_fake_ds4(kodo_dir: Path, commit: str = DS4_COMMIT) -> Path:
    source = kodo_dir / "ds4" / commit[:12]
    source.mkdir(parents=True)
    exe = source / "ds4-server"
    exe.write_text("#!/bin/sh\n")
    (kodo_dir / "ds4" / "ds4-meta.json").write_text(
        json.dumps({"commit": commit, "source_dir": str(source), "executable": str(exe)})
    )
    return exe


def test_a_ds4_entry_launches_ds4_server_from_its_source_tree(tmp_path: Path) -> None:
    exe = _install_fake_ds4(tmp_path)
    launch = resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)
    assert launch.executable == exe
    assert launch.llama_args["--chdir"] == str(exe.parent)
    assert "--reasoning-budget" not in launch.llama_args


def test_a_ds4_entry_without_dwarfstar_does_not_launch(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="DwarfStar is not installed"):
        resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)


def test_a_ds4_build_of_another_commit_does_not_launch(tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path, commit="0" * 40)
    with pytest.raises(RuntimeError, match="kodo needs"):
        resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)


def test_a_ds4_command_has_no_llama_server_only_flags(tmp_path: Path) -> None:
    cfg = LlamaServerConfig(
        executable=Path("/x/ds4-server"),
        model_path=Path("/m/model.gguf"),
        kodo_dir=tmp_path,
        alias="ignored",
        engine=ENGINE_DS4,
    )
    cmd = build_llama_command(cfg, {"--ctx": "65536", "--ssd-streaming": ""})
    assert cmd == [
        "/x/ds4-server",
        "--model",
        "/m/model.gguf",
        "--host",
        "127.0.0.1",
        "--port",
        "8042",
        "--ctx",
        "65536",
        "--ssd-streaming",
    ]


# ---------------------------------------------------------------------------
# Thinking
# ---------------------------------------------------------------------------


def test_every_ds4_family_is_a_shipped_ds4_family(tmp_path: Path) -> None:
    ds4_families = {e.base_llm for e in _ds4_entries(tmp_path)}
    assert ds4_families >= DS4_REASONING_EFFORT_FAMILY
    for family in DS4_REASONING_EFFORT_FAMILY:
        assert local_thinking_family(family) == "ds4_reasoning_effort"


# ---------------------------------------------------------------------------
# DwarfStar install lookup
# ---------------------------------------------------------------------------


def test_no_meta_file_means_no_install(tmp_path: Path) -> None:
    assert find_ds4_install(tmp_path) is None


def test_a_recorded_build_is_found(tmp_path: Path) -> None:
    exe = _install_fake_ds4(tmp_path)
    install = find_ds4_install(tmp_path)
    assert install is not None and install.executable == exe and install.commit == DS4_COMMIT


def test_a_recorded_build_whose_binary_is_gone_is_not_installed(tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path).unlink()
    assert find_ds4_install(tmp_path) is None


def test_dwarfstar_is_refused_off_apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert "Apple Silicon" in ds4_install_problem()


# ---------------------------------------------------------------------------
# DwarfStar install (tarball checksum, uninstall)
# ---------------------------------------------------------------------------


@pytest.fixture
def _buildable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend to be an Apple Silicon Mac with the Command Line Tools, on any CI host."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


def _serve_tarball(monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(payload))


def _fake_make(monkeypatch: pytest.MonkeyPatch, made: list[str]) -> None:
    """``make <target>`` creates the target file in its working directory."""

    def run(cmd: list[str], *, cwd: Path, **_k: object) -> subprocess.CompletedProcess[str]:
        made.append(cmd[-1])
        (Path(cwd) / cmd[-1]).write_text("built")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.usefixtures("_buildable")
def test_a_tarball_failing_its_checksum_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_tarball(monkeypatch, b"not the pinned tarball")
    made: list[str] = []
    _fake_make(monkeypatch, made)
    with pytest.raises(RuntimeError, match="checksum"):
        install_ds4(tmp_path)
    assert made == []
    assert find_ds4_install(tmp_path) is None


def test_the_pinned_checksum_is_a_sha256() -> None:
    assert len(DS4_TARBALL_SHA256) == len(hashlib.sha256().hexdigest())
    int(DS4_TARBALL_SHA256, 16)


@pytest.mark.usefixtures("_buildable")
def test_an_up_to_date_build_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_ds4(tmp_path)
    made: list[str] = []
    _fake_make(monkeypatch, made)
    reports: list[tuple[int, str]] = []
    install_ds4(tmp_path, lambda pct, msg: reports.append((pct, msg)))
    assert made == []
    assert reports[-1][0] == 100


def test_uninstalling_dwarfstar_removes_every_build(tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path)
    uninstall_ds4(tmp_path)
    assert not (tmp_path / "ds4").exists()
    assert find_ds4_install(tmp_path) is None
    uninstall_ds4(tmp_path)  # nothing left: still fine


# ---------------------------------------------------------------------------
# LocalModelManager.produce_model — a built file recorded like a download
# ---------------------------------------------------------------------------


async def test_a_produced_model_is_installed_at_its_path(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 10)
        report(10, 1.0)

    record = await manager.produce_model("m", "r/repo", "built.gguf", 10, produce)
    assert record.is_installed
    path = manager.get_model_path("m")
    assert path is not None and path.name == "built.gguf" and path.read_bytes() == b"x" * 10


async def test_pausing_a_produced_model_leaves_it_paused(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        loop.call_soon_threadsafe(started.set)
        while not cancelled():
            pass
        raise InterruptedError

    task = asyncio.create_task(manager.produce_model("m", "r", "built.gguf", 10, produce))
    await started.wait()
    manager.pause_download("m")
    record = await task
    assert record.primary_file is not None
    assert record.primary_file.status == FileStatus.PAUSED
    assert manager.get_model_path("m") is None
    assert "m" in manager.list_resumable()


async def test_a_failed_production_is_recorded_and_raised(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        raise OSError("disk full")

    with pytest.raises(DownloadError, match="disk full"):
        await manager.produce_model("m", "r", "built.gguf", 10, produce)
    record = manager.get_record("m")
    assert record is not None and record.primary_file is not None
    assert record.primary_file.status == FileStatus.FAILED


async def test_uninstalling_a_produced_model_removes_its_directory(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")

    await manager.produce_model("m", "r", "built.gguf", 1, produce)
    path = manager.get_model_path("m")
    assert path is not None
    manager.uninstall("m")
    assert not path.parent.exists()
    assert manager.get_record("m") is None


# ---------------------------------------------------------------------------
# install_ds4_model — a single-file model is an ordinary pinned download
# ---------------------------------------------------------------------------


async def test_a_single_file_ds4_model_downloads_at_its_pinned_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = [
        s
        for s in (ds4_model_for(e.repo_id, e.filename) for e in _ds4_entries(tmp_path))
        if s is not None and not s.is_split
    ]
    assert single, "this test needs a shipped single-file ds4 model"
    spec: Ds4ModelSpec = single[0]
    _install_fake_ds4(tmp_path)  # DwarfStar already built: nothing to build
    calls: list[tuple[str, str, str, str, str | None]] = []

    async def download(
        _self: LocalModelManager,
        model_id: str,
        repo_id: str,
        filename: str,
        *,
        revision: str = "main",
        token: str | None = None,
        **_k: object,
    ) -> str:
        calls.append((model_id, repo_id, filename, revision, token))
        return "record"

    monkeypatch.setattr(LocalModelManager, "download_model", download)
    manager = LocalModelManager(tmp_path / "models")
    result = await install_ds4_model(manager, "m", spec, tmp_path, token="hf_t")
    assert result == "record"
    assert calls == [("m", spec.repo_id, spec.files[0], spec.revision, "hf_t")]


async def test_a_ds4_model_is_not_downloaded_where_dwarfstar_cannot_be_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _a_ds4_entry(tmp_path)
    spec = ds4_model_for(entry.repo_id, entry.filename)
    assert spec is not None
    monkeypatch.setattr(sys, "platform", "linux")

    async def download(*_a: object, **_k: object) -> None:
        raise AssertionError("nothing may be downloaded without DwarfStar")

    monkeypatch.setattr(LocalModelManager, "download_model", download)
    monkeypatch.setattr(LocalModelManager, "produce_model", download)
    with pytest.raises(DownloadError, match="Apple Silicon"):
        await install_ds4_model(LocalModelManager(tmp_path / "models"), "m", spec, tmp_path)
