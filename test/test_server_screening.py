"""Command screening in the server (doc/COMMAND_SCREENING.md §5.7, §8, §15 A14).

The setting, the background test of the sandbox and its end with the server,
the ``state.screening`` a client sees, and ``security.add_rule``. Driven over a
real socket; a fake confiner stands in for the machine's sandbox, so no command
runs and no log is read.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from kodo.common import Envelope
from kodo.confine import (
    Availability,
    CommandConfinement,
    ConfinedRequest,
    KernelRecord,
    PreparedRun,
    ProxyAddress,
)
from kodo.llms.llamacpp import LlamaServer
from kodo.security import global_path_rules, global_rules
from kodo.server import Config, create_app

_TIMEOUT = 5.0
_APP = "kodo.server._app"
_SCREENING = "kodo.server._screening"

_AVAILABLE = {"available": True, "reason": ""}
_SWITCHED_OFF = {
    "available": False,
    "reason": "Command screening is switched off in Kōdo Settings.",
}


class _Machine:
    """A :class:`kodo.confine.Confiner` with a scripted test, and what the server did with it."""

    def __init__(self) -> None:
        self.answer = Availability(True, "fake")
        self.may_answer = asyncio.Event()
        self.may_answer.set()
        self.asked = asyncio.Event()
        self.interrupted = False
        self.closed = 0
        self.created = 0
        self.forbidden_ports: Callable[[], frozenset[int]] = frozenset

    def create(
        self, home: Path, forbidden_ports: Callable[[], frozenset[int]]
    ) -> CommandConfinement:
        """Stand-in for :func:`kodo.confine.create_confinement`."""
        self.created += 1
        self.forbidden_ports = forbidden_ports
        return CommandConfinement(self, home=home, forbidden_ports=forbidden_ports)

    async def probe(self) -> Availability:
        self.asked.set()
        try:
            await self.may_answer.wait()
        except asyncio.CancelledError:
            self.interrupted = True
            raise
        return self.answer

    def proxy_kind(self) -> str:
        return "tcp"

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        raise AssertionError("no command runs in these tests")

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        raise AssertionError("no command runs in these tests")

    async def close(self) -> None:
        self.closed += 1


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture(autouse=True)
def machine(home: Path, monkeypatch: pytest.MonkeyPatch) -> _Machine:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    async def _no_op(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(f"{_APP}.start_titling", _no_op)
    monkeypatch.setattr(f"{_APP}.stop_titling", _no_op)
    monkeypatch.setattr(f"{_APP}.ensure_all_utils", lambda _kodo_dir: {})
    monkeypatch.setattr(f"{_APP}.find_running_server", lambda _kodo_dir: None)
    monkeypatch.setattr(f"{_APP}.find_installed", lambda _kodo_dir: None)
    monkeypatch.setattr(LlamaServer, "get_active_llama_server", classmethod(lambda cls: None))
    created = _Machine()
    monkeypatch.setattr(f"{_SCREENING}.create_confinement", created.create)
    return created


class _Client:
    """One window's socket that keeps the ``state`` events it received."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.__ws = ws
        self.screening: list[dict[str, object]] = []
        self.rules_added: list[dict[str, object]] = []

    async def __next(self) -> Envelope:
        msg = await asyncio.wait_for(self.__ws.receive(), _TIMEOUT)
        assert msg.type == aiohttp.WSMsgType.TEXT, msg.type
        env = Envelope.from_json(str(msg.data))
        if env.payload.get("type") == "state":
            screening = env.payload["screening"]
            assert isinstance(screening, dict)
            self.screening.append(screening)
        elif env.payload.get("type") == "security.rule_added":
            self.rules_added.append(env.payload)
        return env

    async def request(self, msg_type: str, **payload: object) -> dict[str, object]:
        """Send one request and return the payload of its response."""
        req = Envelope(kind="request", payload={"type": msg_type, **payload})
        await self.__ws.send_str(req.to_json())
        while True:
            env = await self.__next()
            if env.kind == "response" and env.correlation_id == req.id:
                return env.payload

    async def hello(self, session_id: str = "") -> str:
        """Open a session, or resume *session_id*."""
        ack = await self.request(
            "hello", client="test", window_id="w1", session_id=session_id, greet=False
        )
        state = ack["state"]
        assert isinstance(state, dict)
        self.screening.append(state["screening"])
        return str(ack["session_id"])

    async def wait_for(self, screening: dict[str, object]) -> None:
        """Read until the last ``state`` event carries *screening*."""
        async with asyncio.timeout(_TIMEOUT):
            while not self.screening or self.screening[-1] != screening:
                await self.__next()


@asynccontextmanager
async def _server(config: Config | None = None) -> AsyncIterator[_Client]:
    server = TestServer(create_app(config or Config()))
    await server.start_server()
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(f"http://127.0.0.1:{server.port}/ws") as ws,
        ):
            yield _Client(ws)
    finally:
        await server.close()


def _settings(home: Path) -> dict[str, object]:
    text = (home / ".kodo" / "etc" / "settings.json").read_text(encoding="utf-8")
    loaded = json.loads(text)
    assert isinstance(loaded, dict)
    return loaded


def _write_settings(home: Path, settings: dict[str, object]) -> None:
    path = home / ".kodo" / "etc" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")


# ---------------------------------------------------------------------------
# The sandbox of the server process
# ---------------------------------------------------------------------------


async def test_the_sandbox_is_tested_without_delaying_the_server(machine: _Machine) -> None:
    machine.may_answer.clear()
    async with _server() as client:
        await asyncio.wait_for(machine.asked.wait(), _TIMEOUT)
        await client.hello()
        before = client.screening[-1]
        assert before["available"] is False
        assert str(before["reason"]).endswith(".")

        machine.may_answer.set()
        await client.wait_for(_AVAILABLE)


async def test_a_session_learns_why_the_machine_has_no_sandbox(machine: _Machine) -> None:
    machine.may_answer.clear()
    machine.answer = Availability(False, reason="bubblewrap is not installed.")
    async with _server() as client:
        await client.hello()
        machine.may_answer.set()
        await client.wait_for({"available": False, "reason": "bubblewrap is not installed."})


async def test_the_sandbox_closes_with_the_server(machine: _Machine) -> None:
    async with _server():
        assert (machine.created, machine.closed) == (1, 0)
    assert (machine.created, machine.closed) == (1, 1)


async def test_a_shutdown_interrupts_a_test_that_still_runs(machine: _Machine) -> None:
    machine.may_answer.clear()
    async with _server():
        await asyncio.wait_for(machine.asked.wait(), _TIMEOUT)
    assert machine.interrupted
    assert machine.closed == 1


async def test_the_sandbox_closes_although_another_shutdown_step_fails(
    machine: _Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken() -> None:
        raise OSError("the titler does not stop")

    monkeypatch.setattr(f"{_APP}.stop_titling", _broken)
    with pytest.raises(OSError, match="titler"):
        async with _server():
            pass
    assert machine.closed == 1


async def test_the_headless_server_has_no_sandbox(machine: _Machine, tmp_path: Path) -> None:
    async with _server(Config(headless_sandbox=tmp_path)) as client:
        await client.hello()
        assert client.screening[-1]["available"] is False
        reply = await client.request("command_screening.get")
        assert (reply["enabled"], reply["available"]) == (True, False)
        assert str(reply["reason"]).endswith(".")
    assert machine.created == 0


async def test_forbidden_ports_are_kodos_own_servers_at_the_moment_of_the_question(
    machine: _Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_app(Config(port=9999))
    assert machine.forbidden_ports() == {9999}

    chat = SimpleNamespace(is_running=True, port=8042)
    monkeypatch.setattr(LlamaServer, "get_active_llama_server", classmethod(lambda cls: chat))
    monkeypatch.setattr(f"{_SCREENING}.titler_port", lambda: 8043)
    assert machine.forbidden_ports() == {9999, 8042, 8043}

    chat.is_running = False
    assert machine.forbidden_ports() == {9999, 8043}


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


async def test_screening_is_on_by_default(home: Path) -> None:
    async with _server() as client:
        await client.hello()
        await client.wait_for(_AVAILABLE)
        reply = await client.request("command_screening.get")
    assert reply == {"type": "command_screening.get.ack", "enabled": True, **_AVAILABLE}


@pytest.mark.parametrize("message", ["command_screening.get", "command_screening.set"])
async def test_the_answer_about_the_machine_waits_for_the_test(
    machine: _Machine, message: str
) -> None:
    machine.may_answer.clear()
    async with _server() as client:
        await asyncio.wait_for(machine.asked.wait(), _TIMEOUT)
        asyncio.get_running_loop().call_later(0.2, machine.may_answer.set)
        reply = await client.request(message)
    assert reply == {"type": f"{message}.ack", "enabled": True, **_AVAILABLE}


async def test_the_answer_about_the_machine_does_not_wait_for_ever(
    machine: _Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{_SCREENING}._TEST_WAIT_SECONDS", 0.05)
    machine.may_answer.clear()
    async with _server() as client:
        await client.hello()
        reply = await client.request("command_screening.get")
        assert reply["available"] is False
        assert str(reply["reason"]).endswith(".")

        # Giving up on the answer did not stop the test.
        machine.may_answer.set()
        await client.wait_for(_AVAILABLE)


async def test_switching_off_reaches_the_file_and_a_live_session(home: Path) -> None:
    _write_settings(home, {"mine": 1})
    async with _server() as client:
        await client.hello()
        await client.wait_for(_AVAILABLE)

        # The answer is about the machine, so it stays available.
        reply = await client.request("command_screening.set", enabled=False)
        assert reply == {"type": "command_screening.set.ack", "enabled": False, **_AVAILABLE}
        assert _settings(home) == {"mine": 1, "command_screening": "off"}
        await client.wait_for(_SWITCHED_OFF)
        read_back = await client.request("command_screening.get")
        assert read_back["enabled"] is False

        await client.request("command_screening.set", enabled=True)
        assert _settings(home)["command_screening"] == "on"
        await client.wait_for(_AVAILABLE)


async def test_a_session_opened_while_screening_is_off_says_so(home: Path) -> None:
    _write_settings(home, {"command_screening": "off"})
    async with _server() as client:
        await client.hello()
        assert client.screening[-1] == _SWITCHED_OFF


@pytest.mark.parametrize("value", ["maybe", "", None, 0, ["off"]])
async def test_an_unknown_value_in_the_file_counts_as_on(home: Path, value: object) -> None:
    _write_settings(home, {"command_screening": value})
    async with _server() as client:
        assert (await client.request("command_screening.get"))["enabled"] is True


async def test_a_change_by_hand_reaches_the_session_with_config_reload(home: Path) -> None:
    async with _server() as client:
        await client.hello()
        await client.wait_for(_AVAILABLE)
        _write_settings(home, {"command_screening": "off"})
        await client.request("config.reload")
        await client.wait_for(_SWITCHED_OFF)


# ---------------------------------------------------------------------------
# The workspace
# ---------------------------------------------------------------------------


async def test_a_workspace_that_holds_the_home_folder_is_not_screened(home: Path) -> None:
    project = home / "project"
    project.mkdir()
    async with _server() as client:
        sid = await client.hello()
        await client.wait_for(_AVAILABLE)

        await client.request(
            "workspace.folders", session_id=sid, physical_root=str(home), folders={"h": str(home)}
        )
        await client.request("command_screening.get")
        refused = client.screening[-1]
        assert refused["available"] is False
        assert "home folder" in str(refused["reason"])

        # The machine can still do it, so the panel says so.
        assert (await client.request("command_screening.get"))["available"] is True

        await client.request(
            "workspace.folders",
            session_id=sid,
            physical_root=str(project),
            folders={"p": str(project)},
        )
        await client.wait_for(_AVAILABLE)


# ---------------------------------------------------------------------------
# security.add_rule
# ---------------------------------------------------------------------------

_GIT_ADD = {
    "reason": "git add changes the index.",
    "rule_offer": {"executable": "git", "subcommand": "add"},
}
_NO_RULE = {"reason": "sudo runs as root.", "rule_offer": None}
_OUTSIDE = {
    "reason": "It reads a file outside the workspace.",
    "kind": "path",
    "rule_offer": {"executable": "cat", "subcommand": "/etc/hosts"},
}


def _review(
    tool_call_id: str, *parts: dict[str, object], verdict: str = "allow"
) -> dict[str, object]:
    return {
        "type": "security_review",
        "tool_call_id": tool_call_id,
        "command": "git add .",
        "stage": "after_run",
        "verdict": verdict,
        "explanation": "The command only changes the index.",
        "blocked": [],
        "grants": [],
        "permission": None,
        "note": None,
        "parts": list(parts),
        "ts": "2026-12-24T00:00:00+00:00",
    }


def _log(home: Path, session_id: str, *lines: dict[str, object], subsession: str = "") -> None:
    folder = home / ".kodo" / "sessions" / session_id
    path = folder / "session.jsonl"
    if subsession:
        path = folder / "subsessions" / f"{subsession}.jsonl"
        path.parent.mkdir(exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(line) + "\n" for line in lines)


async def _session_rules(client: _Client, session_id: str) -> list[dict[str, str]]:
    reply = await client.request("session.security_rules.list", session_id=session_id)
    rules = reply["rules"]
    assert isinstance(rules, list)
    return rules


async def test_add_rule_grants_what_the_stored_review_offers_for_the_session(home: Path) -> None:
    async with _server() as client:
        sid = await client.hello()
        _log(home, sid, _review("c1", _NO_RULE, _GIT_ADD))

        reply = await client.request(
            "security.add_rule",
            session_id=sid,
            tool_call_id="c1",
            part=1,
            scope="session",
            # Client data that names a rule is ignored.
            rule_offer={"executable": "rm", "subcommand": "-rf"},
        )

        assert reply == {"type": "security.add_rule.ack", "ok": True}
        assert await _session_rules(client, sid) == [
            {"kind": "command", "executable": "git", "value": "add"}
        ]
        assert client.rules_added == [
            {
                "type": "security.rule_added",
                "scope": "session",
                "executable": "git",
                "subcommand": "add",
            }
        ]
    assert global_rules() == frozenset()


async def test_add_rule_works_after_a_restart_of_the_server(home: Path) -> None:
    async with _server() as client:
        sid = await client.hello()
        _log(home, sid, _review("c1", _GIT_ADD))
    async with _server() as client:
        assert await client.hello(sid) == sid
        reply = await client.request(
            "security.add_rule", session_id=sid, tool_call_id="c1", part=0, scope="global"
        )
        assert reply["ok"] is True
        assert await _session_rules(client, sid) == []
    assert global_rules() == {("git", "add")}


async def test_add_rule_stores_a_path_rule_as_a_path_rule(home: Path) -> None:
    async with _server() as client:
        sid = await client.hello()
        _log(home, sid, _review("c1", _OUTSIDE))
        for scope in ("session", "global"):
            reply = await client.request(
                "security.add_rule", session_id=sid, tool_call_id="c1", part=0, scope=scope
            )
            assert reply["ok"] is True
        assert await _session_rules(client, sid) == [
            {"kind": "path", "executable": "cat", "value": "/etc/hosts"}
        ]
    assert global_path_rules() == {("cat", "/etc/hosts")}
    assert global_rules() == frozenset()


async def test_add_rule_finds_the_review_of_a_sub_agents_command(home: Path) -> None:
    async with _server() as client:
        sid = await client.hello()
        _log(home, sid, {"type": "subsession_start", "subsession_id": "sub1", "agent": "x"})
        _log(home, sid, _review("c1", _GIT_ADD), subsession="sub1")
        reply = await client.request(
            "security.add_rule", session_id=sid, tool_call_id="c1", part=0, scope="session"
        )
        assert reply["ok"] is True


async def test_a_later_denial_does_not_take_back_the_offer_of_an_allowed_review(home: Path) -> None:
    async with _server() as client:
        sid = await client.hello()
        _log(home, sid, _review("c1", _GIT_ADD), _review("c1", verdict="deny"))
        reply = await client.request(
            "security.add_rule", session_id=sid, tool_call_id="c1", part=0, scope="session"
        )
        assert reply["ok"] is True


@pytest.mark.parametrize(
    "request_fields",
    [
        pytest.param({"tool_call_id": "unknown"}, id="unknown call"),
        pytest.param({"tool_call_id": ""}, id="no call"),
        pytest.param({"tool_call_id": "denied"}, id="denied"),
        pytest.param({"tool_call_id": "asked"}, id="asked"),
        pytest.param({"part": 2}, id="part too high"),
        pytest.param({"part": -1}, id="negative part"),
        pytest.param({"part": True}, id="part is no number"),
        pytest.param({"part": "0"}, id="part is text"),
        pytest.param({"part": None}, id="no part"),
        pytest.param({"part": 1}, id="part without a rule"),
        pytest.param({"scope": "machine"}, id="unknown scope"),
        pytest.param({"scope": ["session"]}, id="scope is a list"),
        pytest.param({"tool_call_id": "odd"}, id="unknown kind of rule"),
    ],
)
async def test_add_rule_refuses_and_stores_nothing(
    home: Path, request_fields: dict[str, object]
) -> None:
    async with _server() as client:
        sid = await client.hello()
        _log(
            home,
            sid,
            _review("c1", _GIT_ADD, _NO_RULE),
            _review("denied", _GIT_ADD, verdict="deny"),
            _review("asked", _GIT_ADD, verdict="ask"),
            _review("odd", {**_GIT_ADD, "kind": "tool"}),
        )
        fields: dict[str, object] = {"tool_call_id": "c1", "part": 0, "scope": "session"}
        reply = await client.request(
            "security.add_rule", session_id=sid, **(fields | request_fields)
        )
        assert reply["type"] == "security.add_rule.ack"
        assert reply["ok"] is False
        assert str(reply["error"]).endswith(".")
        assert await _session_rules(client, sid) == []
        assert client.rules_added == []
    assert global_rules() == frozenset()
