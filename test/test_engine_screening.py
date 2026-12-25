"""The engine's half of command screening (doc/COMMAND_SCREENING.md §9 to §11)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest

from kodo.agents import PACKAGED_AGENTS_DIR, AgentRegistry
from kodo.common import Envelope, ScreeningClass
from kodo.confine import (
    Availability,
    CommandConfinement,
    ConfinedRequest,
    ConfinedResult,
    ConfinePolicy,
    KernelRecord,
    PreparedRun,
    ProxyAddress,
)
from kodo.llms import (
    LLMGateway,
    LLMPlugin,
    LLMRouting,
    Message,
    StreamEvent,
    TokenDelta,
    ToolCallEvent,
    TurnEnd,
    UnrecoverableError,
    Usage,
)
from kodo.project import SessionWorkspace, WorkspaceLayout
from kodo.runtime import PermissionResponse, SessionState, WorkflowEngine
from kodo.runtime._engine._events import EngineEmitters
from kodo.runtime._engine._screening import CommandScreening, ConfinementLike
from kodo.state import ScreeningRecord, TransientStore
from kodo.tools import (
    ReviewOutcome,
    ReviewRequest,
    ReviewStage,
    ReviewVerdict,
    ScreeningAnswer,
)

_DONE = ConfinedResult(0, "", "", kernel_source=True)
_REQUEST = ConfinedRequest("true", "/", 5, ConfinePolicy(workspace_roots=()))
_REVIEW = ReviewRequest(
    tool_call_id="tu_1",
    agent_name="kodo_developer",
    command="true",
    cwd="/",
    intent="",
    stage=ReviewStage.BEFORE_RUN,
    screening=ScreeningClass.REVIEW_FIRST,
    parts=(),
    workspace_roots=(),
    scratch_dirs=(),
)


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    async def send(self, envelope: Envelope) -> None:
        self.events.append(envelope.payload)

    def short(self) -> list[str]:
        """The events as ``"<type>[ <stage>]"``."""
        return [f"{e['type']} {e.get('stage', '')}".strip() for e in self.events]


class _Confinement:
    """Records what the store said at the moment of each spawn."""

    def __init__(self, store: TransientStore) -> None:
        self.store = store
        self.at_spawn: list[ScreeningRecord | None] = []
        self.fail = False

    def reason_for(self, roots: Iterable[str]) -> str:
        return "no sandbox" if "/home" in roots else ""

    async def run(
        self,
        request: ConfinedRequest,
        on_start: Callable[[], Awaitable[None]] | None = None,
    ) -> ConfinedResult:
        if self.fail:
            raise OSError("not prepared")
        assert on_start is not None
        await on_start()
        self.at_spawn.append(self.store.screening_record)
        return _DONE


class _Reviewer:
    def __init__(self) -> None:
        self.reviewed: list[ReviewRequest] = []
        self.answers: list[ScreeningAnswer] = []
        self.fail = False

    async def review(self, request: ReviewRequest) -> ReviewOutcome:
        self.reviewed.append(request)
        return ReviewOutcome(ReviewVerdict.ALLOW)

    async def record_answer(self, request: ReviewRequest, answer: ScreeningAnswer) -> None:
        if self.fail:
            raise OSError("disk full")
        self.answers.append(answer)


class _Setup:
    def __init__(self, tmp_path: Path, confinement: ConfinementLike | None = None) -> None:
        self.kodo_dir = tmp_path / ".kodo"
        self.store = TransientStore(self.kodo_dir)
        self.store.attach_session("s1", resumed=False)
        self.session = SessionState()
        self.sink = _Sink()
        self.fake = _Confinement(self.store)
        self.reviewer = _Reviewer()
        self.passed = 0
        self.screening = CommandScreening(
            confinement=confinement or self.fake,
            reviewer=self.reviewer,
            emitters=EngineEmitters(self.sink, self.session, lambda: {}, self.store),
            transient=self.store,
            on_passed=self.__count,
        )

    def __count(self) -> None:
        self.passed += 1

    def on_disk(self) -> ScreeningRecord | None:
        """What a server started now would read."""
        store = TransientStore(self.kodo_dir)
        store.attach_session("s1", resumed=True)
        return store.screening_record


@pytest.fixture
def setup(tmp_path: Path) -> _Setup:
    return _Setup(tmp_path)


async def test_the_record_counts_each_run_before_its_spawn(setup: _Setup) -> None:
    await setup.screening.begin("tu_1")
    assert setup.on_disk() == ScreeningRecord("tu_1", runs=0)

    await setup.screening.review(_REVIEW)
    assert setup.on_disk() == ScreeningRecord("tu_1", runs=0)

    await setup.screening.run("tu_1", _REQUEST)
    await setup.screening.run("tu_1", _REQUEST)
    assert setup.fake.at_spawn == [ScreeningRecord("tu_1", 1), ScreeningRecord("tu_1", 2)]
    assert setup.on_disk() == ScreeningRecord("tu_1", runs=2)

    await setup.screening.before_unconfined_run("tu_1")
    assert setup.on_disk() == ScreeningRecord("tu_1", runs=3, unconfined=True)

    await setup.screening.finish("tu_1", denied=False)
    assert setup.on_disk() is None


async def test_a_run_that_was_never_spawned_is_not_counted(setup: _Setup) -> None:
    await setup.screening.begin("tu_1")
    setup.fake.fail = True

    with pytest.raises(OSError, match="not prepared"):
        await setup.screening.run("tu_1", _REQUEST)

    assert setup.on_disk() == ScreeningRecord("tu_1", runs=0)


async def test_the_client_sees_every_stage(setup: _Setup) -> None:
    screening = setup.screening
    await screening.begin("tu_1")
    await screening.run("tu_1", _REQUEST)
    assert setup.session.to_dict()["screening_active"] == {
        "tool_call_id": "tu_1",
        "stage": "confined_run",
    }
    await screening.review(_REVIEW)
    await screening.run("tu_1", _REQUEST)
    await screening.finish("tu_1", denied=True)

    assert setup.sink.short() == [
        "security.screening confined_run",
        "agent.tool_call_in_progress",
        "security.screening review",
        "security.screening rerun",
        "agent.tool_call_in_progress",
        "security.screening done",
    ]
    assert {event["tool_call_id"] for event in setup.sink.events} == {"tu_1"}
    assert setup.session.to_dict()["screening_active"] is None


async def test_an_unconfined_run_clears_the_stage_before_the_clock_starts(setup: _Setup) -> None:
    await setup.screening.begin("tu_1")
    await setup.screening.review(_REVIEW)
    await setup.screening.before_unconfined_run("tu_1")

    assert setup.sink.short()[-2:] == [
        "security.screening done",
        "agent.tool_call_in_progress",
    ]


async def test_reviews_and_answers_go_to_the_expert(setup: _Setup) -> None:
    assert (await setup.screening.review(_REVIEW)).verdict is ReviewVerdict.ALLOW
    await setup.screening.record_answer(_REVIEW, ScreeningAnswer.DENY)
    assert setup.reviewer.reviewed == [_REVIEW]
    assert setup.reviewer.answers == [ScreeningAnswer.DENY]

    setup.reviewer.fail = True
    await setup.screening.record_answer(_REVIEW, ScreeningAnswer.ALLOW)  # logged, not raised


async def test_only_a_call_that_was_not_denied_resets_the_denials(setup: _Setup) -> None:
    await setup.screening.begin("tu_1")
    await setup.screening.finish("tu_1", denied=True)
    assert setup.passed == 0
    await setup.screening.begin("tu_2")
    await setup.screening.finish("tu_2", denied=False)
    assert setup.passed == 1


def test_the_reason_comes_from_the_confinement(setup: _Setup) -> None:
    assert setup.screening.reason_for(["/work"]) == ""
    assert setup.screening.reason_for(["/home"]) == "no sandbox"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ({"tool_call_id": "tu_1", "runs": "many"}, ScreeningRecord("tu_1", runs=1)),
        ({"tool_call_id": "", "runs": 0}, None),
        ("nonsense", None),
        (None, None),
    ],
)
def test_a_damaged_record_never_claims_that_the_command_did_not_run(
    setup: _Setup, stored: object, expected: ScreeningRecord | None
) -> None:
    path = next(setup.kodo_dir.rglob("transient.json"))
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, "screening_record": stored}), encoding="utf-8")

    assert setup.on_disk() == expected


# ---------------------------------------------------------------------------
# Stop during a confined run
# ---------------------------------------------------------------------------


class _NoSandbox:
    """A confiner that spawns the command as it is."""

    async def probe(self) -> Availability:
        return Availability(True, "none")

    def proxy_kind(self) -> str:
        return "tcp"

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        return PreparedRun(argv=(sys.executable, "-c", request.command))

    async def collect(self, prepared: PreparedRun) -> KernelRecord:
        return KernelRecord(read=True)

    async def close(self) -> None:
        pass


async def test_stop_kills_a_confined_run_and_leaves_the_record_for_the_engine(
    tmp_path: Path,
) -> None:
    """A cancellation is also what the server does when it goes down, so the
    record stays until the engine has folded the Stop into the session."""
    confinement = CommandConfinement(
        _NoSandbox(), home=tmp_path / "home", forbidden_ports=frozenset
    )
    await confinement.start()
    setup = _Setup(tmp_path, confinement)
    pid_file = tmp_path / "pid"
    program = (
        "import subprocess, sys, time, pathlib\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"path = pathlib.Path({str(pid_file)!r})\n"
        "path.with_suffix('.tmp').write_text(str(child.pid))\n"
        "path.with_suffix('.tmp').replace(path)\n"
        "time.sleep(60)\n"
    )
    request = ConfinedRequest(program, str(tmp_path), 60, ConfinePolicy(workspace_roots=()))

    async def call() -> None:
        await setup.screening.begin("tu_1")
        try:
            await setup.screening.run("tu_1", request)
        finally:
            await setup.screening.finish("tu_1", denied=False)

    task = asyncio.create_task(call())
    async with asyncio.timeout(20):
        while not pid_file.exists():
            await asyncio.sleep(0.02)
        child = psutil.Process(int(pid_file.read_text()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        while child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
            await asyncio.sleep(0.02)

    assert setup.on_disk() == ScreeningRecord("tu_1", runs=1)
    assert setup.sink.short()[-1] == "security.screening done"
    assert setup.session.screening_active is None
    assert setup.passed == 0
    await confinement.close()


# ---------------------------------------------------------------------------
# A command that comes before the sandbox is tested
# ---------------------------------------------------------------------------


class _SlowTest(_NoSandbox):
    """Its test ends when it is told to; it counts the confined runs."""

    def __init__(self, answer: Availability) -> None:
        self.answer = answer
        self.may_answer = asyncio.Event()
        self.runs = 0

    async def probe(self) -> Availability:
        await self.may_answer.wait()
        return self.answer

    async def prepare(self, request: ConfinedRequest, proxy: ProxyAddress) -> PreparedRun:
        self.runs += 1
        return PreparedRun(argv=(sys.executable, "-c", "print('confined')"))


class _Prompts:
    def __init__(self) -> None:
        self.asked = 0

    async def fire_permission(self, **_kwargs: object) -> PermissionResponse:
        self.asked += 1
        return PermissionResponse(action="deny", feedback="")


class _Session:
    """A real engine whose sandbox is still being tested."""

    def __init__(self, tmp_path: Path, answer: Availability, settings: dict[str, object]) -> None:
        self.project = tmp_path / "proj"
        self.project.mkdir()
        self.confiner = _SlowTest(answer)
        self.confinement = CommandConfinement(
            self.confiner, home=Path.home(), forbidden_ports=frozenset
        )
        self.prompts = _Prompts()
        store = TransientStore(Path.home() / ".kodo")
        store.attach_session("s1", resumed=False)
        self.engine = WorkflowEngine(
            sink=_Sink(),
            gate=self.prompts,  # type: ignore[arg-type]
            key_provider=None,  # type: ignore[arg-type]
            get_settings=lambda: settings,
            transient=store,
            workspace_layout=WorkspaceLayout(root=Path.home() / ".kodo"),
            registry=AgentRegistry(PACKAGED_AGENTS_DIR),
            gateway=LLMGateway(cloud_concurrency=lambda: 1),
            session_workspace=SessionWorkspace(physical_root=tmp_path),
            confinement=self.confinement,
        )

    async def start_command(
        self, *, autonomous: bool = True, command_control: str = "permissive"
    ) -> asyncio.Task[dict[str, object]]:
        """Dispatch a command that Kōdo asks about, and let it go as far as it can."""
        await self.engine.handle_workspace_folders(
            str(self.project.parent), {"proj": str(self.project)}
        )
        self.engine.session.effective_autonomous = autonomous
        self.engine.session.command_control = command_control
        dispatcher = self.engine._make_dispatcher("kodo_problem_solver", "s1")
        marker = self.project / "ran"
        call = {
            "intent": "a test",
            "command": f"\"{sys.executable}\" -c \"open(r'{marker}', 'w')\"",
            "timeout": 30,
        }

        async def run() -> dict[str, object]:
            result = json.loads(await dispatcher.dispatch("run_command", call, "tu_1"))
            assert isinstance(result, dict)
            return result

        task = asyncio.create_task(run())
        await asyncio.wait({task}, timeout=0.3)
        return task

    @property
    def ran_unconfined(self) -> bool:
        return (self.project / "ran").exists()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


@pytest.mark.parametrize(
    ("autonomous", "command_control"), [(True, "permissive"), (True, "smart"), (False, "smart")]
)
async def test_a_command_waits_for_the_test_of_the_sandbox(
    tmp_path: Path, home: Path, autonomous: bool, command_control: str
) -> None:
    session = _Session(tmp_path, Availability(True, "slow"), {})
    task = await session.start_command(autonomous=autonomous, command_control=command_control)
    assert not task.done()
    assert not session.ran_unconfined
    assert session.prompts.asked == 0

    session.confiner.may_answer.set()
    result = await asyncio.wait_for(task, 20)

    assert result["confined"] is True
    assert session.confiner.runs == 1
    assert not session.ran_unconfined
    await session.confinement.close()


@pytest.mark.parametrize("autonomous", [True, False])
async def test_a_failed_test_of_the_sandbox_leads_to_the_old_behaviour(
    tmp_path: Path, home: Path, autonomous: bool
) -> None:
    session = _Session(tmp_path, Availability(False, reason="No bwrap here."), {})
    task = await session.start_command(autonomous=autonomous, command_control="smart")
    assert not task.done()

    session.confiner.may_answer.set()
    result = await asyncio.wait_for(task, 20)

    assert "confined" not in result
    assert session.ran_unconfined is autonomous
    assert session.prompts.asked == (0 if autonomous else 1)
    await session.confinement.close()


@pytest.mark.parametrize(
    ("settings", "command_control", "asked"),
    [({"command_screening": "off"}, "smart", 1), ({}, "defensive", 1), ({}, "permissive", 0)],
)
async def test_a_command_that_is_never_screened_does_not_wait(
    tmp_path: Path, home: Path, settings: dict[str, object], command_control: str, asked: int
) -> None:
    session = _Session(tmp_path, Availability(True, "slow"), settings)
    task = await session.start_command(autonomous=False, command_control=command_control)
    await asyncio.wait_for(task, 20)
    assert session.prompts.asked == asked
    assert not session.confinement.tested
    await session.confinement.close()


async def test_a_server_that_stops_during_the_test_runs_nothing(tmp_path: Path, home: Path) -> None:
    session = _Session(tmp_path, Availability(True, "slow"), {})
    task = await session.start_command()

    await session.confinement.close()

    with pytest.raises(RuntimeError, match="is stopping"):
        await asyncio.wait_for(task, 20)
    assert not session.ran_unconfined


# ---------------------------------------------------------------------------
# A review that ends the turn
# ---------------------------------------------------------------------------


class _RejectsTheExpert(LLMPlugin):
    """The agent sends one command; the provider rejects the review of it."""

    def __init__(self, session: _Session) -> None:
        self.session = session
        self.main_requests: list[list[Message]] = []

    @property
    def name(self) -> str:
        return "scripted"

    @property
    def supported_models(self) -> list[str]:
        return []

    async def stream_query(self, **kwargs: object) -> AsyncIterator[StreamEvent]:  # type: ignore[override]
        tools = kwargs["tools"]
        assert isinstance(tools, list)
        if "run_command" not in {tool.name for tool in tools}:
            raise UnrecoverableError("the API key was rejected", 401)
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        self.main_requests.append(messages)
        if len(self.main_requests) == 1:
            command = {"intent": "a test", "command": "git reset --hard", "timeout": 30}
            yield ToolCallEvent(tool_use_id="tu_1", tool_name="run_command", tool_input=command)
        else:
            yield TokenDelta(text="Going on.")
        yield TurnEnd(
            usage=Usage(
                input_tokens=1,
                output_tokens=1,
                cache_write_tokens=0,
                cache_read_tokens=0,
                model="m",
            ),
            stop_reason="end_turn",
        )

    async def cancel(self, stream_id: str) -> None:
        return None


async def test_the_session_goes_on_after_a_review_that_the_provider_rejected(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path, Availability(True, "none"), {})
    session.confiner.may_answer.set()
    engine = session.engine
    plugin = _RejectsTheExpert(session)

    async def _resolve(
        capability: str, force_model_key: str | None = None
    ) -> tuple[LLMPlugin, str, LLMRouting]:
        return plugin, "m", LLMRouting(residence="cloud", vendor="anthropic")

    async def _bound() -> bool:
        return True

    monkeypatch.setattr(engine, "_resolve_plugin", _resolve)
    monkeypatch.setattr(engine, "_bind_for_prompt", _bound)
    engine.session.top_agent = "kodo_problem_solver"
    await engine.handle_workspace_folders(
        str(session.project.parent), {"proj": str(session.project)}
    )
    worker = asyncio.create_task(engine._run_worker())
    async with asyncio.timeout(20):
        for expected, text in ((1, "Reset it"), (2, "Go on")):
            await engine.handle_prompt_submit(text, "r")
            await engine._queue.join()
            assert len(plugin.main_requests) == expected
    worker.cancel()
    await asyncio.wait({worker})

    blocks = [
        block
        for message in plugin.main_requests[1]
        if isinstance(message.content, list)
        for block in message.content
    ]
    opened = [b["id"] for b in blocks if b.get("type") == "tool_use"]
    answers = {b["tool_use_id"]: b["content"] for b in blocks if b.get("type") == "tool_result"}
    assert opened == ["tu_1"] == list(answers)
    assert "the model provider rejected a request" in str(answers["tu_1"])
    assert session.confiner.runs == 0
    await session.confinement.close()
