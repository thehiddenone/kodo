"""What happens to a screened ``run_command`` call (doc/COMMAND_SCREENING.md §3, §9).

Every test goes through the real dispatcher and the real security rules; the
sandbox, the security expert and the user are scripted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from kodo.common import ScreeningClass
from kodo.confine import (
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedRequest,
    ConfinedResult,
    Grant,
    GrantKind,
)
from kodo.project import SessionWorkspace, session_temp_dir
from kodo.runtime import SessionState
from kodo.security import SecurityLayer
from kodo.tools import (
    LogicalPathResolver,
    ReviewOutcome,
    ReviewRequest,
    ReviewStage,
    ReviewVerdict,
    RootPath,
    ScreeningAnswer,
    ToolDispatcher,
)
from kodo.toolspecs import RUN_COMMAND, normalize_output

# An unknown program: confined at once. It really prints when it runs unconfined.
_CONFINE = f'"{sys.executable}" -c "print(6*7)"'
_REVIEW_FIRST = "git reset --hard"
_USER_ONLY = "pkill kodo-no-such-process"

_HOST = Grant(GrantKind.HOST, "files.example.org:443")
_OTHER_HOST = Grant(GrantKind.HOST, "cdn.example.org:443")
_SOCKET = Grant(GrantKind.SOCKET, "/var/run/docker.sock")
_UNCONFINED = Grant(GrantKind.UNCONFINED)


def _blocked(host: Grant = _HOST) -> BlockedAction:
    return BlockedAction(BlockSource.PROXY, BlockedOperation.NETWORK, host.target, "curl")


_CLEAN = ConfinedResult(0, "fine\n", "", kernel_source=True)
_BLOCKED = ConfinedResult(1, "", "no network\n", blocked=(_blocked(),), kernel_source=True)


class _Screening:
    """The engine's half, scripted. ``log`` holds the calls in order."""

    def __init__(
        self,
        results: Iterable[ConfinedResult] = (),
        outcomes: Iterable[ReviewOutcome] = (),
        *,
        reason: str = "",
    ) -> None:
        self.results = list(results)
        self.outcomes = list(outcomes)
        self.reason = reason
        self.log: list[str] = []
        self.requests: list[ConfinedRequest] = []
        self.reviews: list[ReviewRequest] = []
        self.answers: list[tuple[ReviewRequest, ScreeningAnswer]] = []

    def reason_for(self, roots: Iterable[str]) -> str:
        return self.reason

    async def begin(self, tool_call_id: str) -> None:
        self.log.append(f"begin {tool_call_id}")

    async def review(self, request: ReviewRequest) -> ReviewOutcome:
        self.log.append(f"review {request.stage}")
        self.reviews.append(request)
        return self.outcomes.pop(0)

    async def run(self, tool_call_id: str, request: ConfinedRequest) -> ConfinedResult:
        self.log.append("run")
        self.requests.append(request)
        return self.results.pop(0)

    async def before_unconfined_run(self, tool_call_id: str) -> None:
        self.log.append("unconfined")

    async def record_answer(self, request: ReviewRequest, answer: ScreeningAnswer) -> None:
        self.log.append(f"answer {answer}")
        self.answers.append((request, answer))

    async def finish(self, tool_call_id: str, *, denied: bool) -> None:
        self.log.append(f"finish denied={denied}")


class _Gate:
    """The user: answers each prompt with the next scripted action."""

    def __init__(self, *actions: str, feedback: str = "", remember: str | None = None) -> None:
        self.actions = list(actions)
        self.feedback = feedback
        self.remember = remember
        self.fired: list[dict[str, object]] = []

    async def fire_permission(self, **kwargs: object):  # noqa: ANN201
        self.fired.append(kwargs)
        parts = kwargs["parts"]
        assert isinstance(parts, tuple)
        answer = self

        class _Response:
            action = self.actions.pop(0)
            feedback = answer.feedback
            remember = tuple(answer.remember for _ in parts)

        return _Response()

    def screening(self, index: int = 0) -> dict[str, object]:
        payload = self.fired[index]["screening"]
        assert isinstance(payload, dict)
        return payload


class _Services:
    def __init__(self, root: Path, screening: _Screening | None) -> None:
        self.__root = root
        self.__screening = screening
        self.in_progress: list[str] = []
        self.rules: list[tuple[str, str, str]] = []

    def has_workspace(self) -> bool:
        return True

    def root_paths(self) -> tuple[RootPath, ...]:
        return (RootPath(name="proj", path=str(self.__root)),)

    async def command_screening(self) -> _Screening | None:
        return self.__screening

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        self.in_progress.append(tool_call_id)

    async def add_security_rule(self, scope: str, executable: str, subcommand: str) -> None:
        self.rules.append((scope, executable, subcommand))

    async def add_security_path_rule(self, scope: str, executable: str, path: str) -> None:
        self.rules.append((scope, executable, path))


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    path = tmp_path / "proj"
    path.mkdir()
    return path


class _Call:
    """One dispatched ``run_command`` call and everything around it."""

    def __init__(
        self,
        root: Path,
        screening: _Screening | None,
        gate: _Gate | None = None,
        *,
        autonomous: bool = False,
        command_control: str = "smart",
    ) -> None:
        self.gate = gate or _Gate()
        self.services = _Services(root, screening)
        session = SessionState()
        session.command_control = command_control
        session.effective_autonomous = autonomous
        self.dispatcher = ToolDispatcher(
            resolver=LogicalPathResolver(SessionWorkspace(root.parent, {"proj": root})),
            gate=self.gate,  # type: ignore[arg-type]
            security=SecurityLayer(),
            session=session,
            services=self.services,  # type: ignore[arg-type]
            agent_name="tester",
            session_id="s1",
        )

    async def __call__(
        self, command: str, *, recovered: bool = False, **more: object
    ) -> dict[str, object]:
        raw = await self.dispatcher.dispatch(
            RUN_COMMAND.name,
            {
                "intent": "a test",
                "command": command,
                "timeout": 30,
                "working_dir": "proj",
                **more,
            },
            "tu_1",
            recovered,
        )
        result = json.loads(raw)
        assert isinstance(result, dict)
        _, compliant = normalize_output(RUN_COMMAND.output_schema, result)
        assert compliant, result
        return result


def _allow(*grants: Grant, explanation: str = "") -> ReviewOutcome:
    return ReviewOutcome(ReviewVerdict.ALLOW, explanation, grants=grants)


def _ask(*grants: Grant, explanation: str = "The user has to decide.") -> ReviewOutcome:
    return ReviewOutcome(ReviewVerdict.ASK, explanation, grants=grants)


def _deny(safer_way: str = "Use pip.", *, stop_trying: bool = False) -> ReviewOutcome:
    return ReviewOutcome(
        ReviewVerdict.DENY, "It fetches a script.", safer_way, stop_trying=stop_trying
    )


# ---------------------------------------------------------------------------
# The confined run
# ---------------------------------------------------------------------------


async def test_a_run_that_was_not_blocked_ends_without_review_or_prompt(root: Path) -> None:
    screening = _Screening([_CLEAN])
    call = _Call(root, screening)

    result = await call(_CONFINE)

    assert result == {
        "exit_code": 0,
        "stdout": "fine\n",
        "stderr": "",
        "confined": True,
        "runs": 1,
    }
    assert screening.log == ["begin tu_1", "run", "finish denied=False"]
    assert call.gate.fired == []
    assert call.services.in_progress == [], "the engine sends this event for each run"


async def test_the_confined_run_gets_the_policy_of_the_session(root: Path) -> None:
    screening = _Screening([_CLEAN])
    outside = Path(root.anchor) / "kodo-no-such-place" / "x.txt"

    await _Call(root, screening)(f"cat {outside}", timeout=12)

    request = screening.requests[0]
    assert request.command == f"cat {outside}"
    assert request.cwd == str(root)
    assert request.timeout == 12
    assert request.policy.workspace_roots == (str(root),)
    assert str(session_temp_dir("s1")) in request.policy.scratch_dirs
    assert request.policy.grants == ()
    assert request.named_paths == (str(outside),)


async def test_a_failed_run_with_nothing_blocked_is_an_ordinary_failure(root: Path) -> None:
    failed = ConfinedResult(3, "", "bad flag", kernel_source=True)
    screening = _Screening([failed])

    result = await _Call(root, screening)(_CONFINE)

    assert (result["exit_code"], result["runs"]) == (3, 1)
    assert "blocked" not in result


async def test_a_timed_out_run_reports_it_like_an_unconfined_one(root: Path) -> None:
    timed_out = ConfinedResult(None, "half", "err", timed_out=True, kernel_source=True)

    result = await _Call(root, _Screening([timed_out]))(_CONFINE, timeout=5)

    assert result["exit_code"] is None
    assert result["stderr"] == "Command timed out after 5s and was killed.\nerr"


async def test_an_allow_with_grants_runs_again_and_grants_add_up(root: Path) -> None:
    second = ConfinedResult(1, "", "", blocked=(_blocked(_OTHER_HOST),), kernel_source=True)
    screening = _Screening([_BLOCKED, second, _CLEAN], [_allow(_HOST), _allow(_OTHER_HOST)])
    call = _Call(root, screening)

    result = await call(_CONFINE)

    assert [r.policy.grants for r in screening.requests] == [
        (),
        (_HOST,),
        (_HOST, _OTHER_HOST),
    ]
    assert result["stdout"] == "fine\n"
    assert result["runs"] == 3
    assert result["granted"] == [
        "connect to files.example.org:443",
        "connect to cdn.example.org:443",
    ]
    assert result["earlier_runs"] == [
        {"exit_code": 1, "output_tail": "no network"},
        {"exit_code": 1, "output_tail": ""},
    ]
    first, last = screening.reviews
    assert (first.stage, first.runs, first.result, first.grants) == (
        ReviewStage.AFTER_RUN,
        1,
        _BLOCKED,
        (),
    )
    assert (last.runs, last.grants) == (2, (_HOST,))
    assert call.gate.fired == []


async def test_an_allow_without_grants_leaves_the_result_as_it_is(root: Path) -> None:
    done = ConfinedResult(0, "built", "", blocked=(_blocked(),), kernel_source=True)
    screening = _Screening([done], [_allow()])

    result = await _Call(root, screening)(_CONFINE)

    assert (result["exit_code"], result["stdout"], result["runs"]) == (0, "built", 1)
    assert result["blocked"] == ["connect to files.example.org:443, by curl"]


async def test_a_failure_without_a_kernel_record_is_reviewed(root: Path) -> None:
    unknown = ConfinedResult(1, "", "it broke", hidden_paths=("/h/.netrc",))
    screening = _Screening([unknown], [_allow()])

    result = await _Call(root, screening)(_CONFINE)

    assert screening.log.count("review after_run") == 1
    assert result["stderr"] == "it broke"
    assert result["hidden_paths"] == ["/h/.netrc"]


async def test_an_unconfined_grant_after_a_run_runs_without_the_sandbox(root: Path) -> None:
    screening = _Screening([_BLOCKED], [_allow(_UNCONFINED)])

    result = await _Call(root, screening)(_CONFINE)

    assert str(result["stdout"]).strip() == "42"
    assert result["confined"] is False
    assert result["granted"] == ["run without the sandbox"]
    assert result["runs"] == 2
    assert result["earlier_runs"] == [{"exit_code": 1, "output_tail": "no network"}]
    assert screening.log[-2:] == ["unconfined", "finish denied=False"]


async def test_a_denial_after_a_run_says_what_happened(root: Path) -> None:
    screening = _Screening([_BLOCKED], [_deny()])

    result = await _Call(root, screening)(_CONFINE)

    assert result["error"] == (
        "The security review DENIED this run_command call.\n"
        "The command ran 1 time in the sandbox, and these actions were blocked:\n"
        "connect to files.example.org:443, by curl. Files it wrote inside the workspace are "
        "still there.\n"
        "Reason: It fetches a script.\n"
        "Safer way: Use pip.\n"
        "Send a command that follows the safer way. Do not repeat the steps that already "
        "succeeded."
    )
    assert screening.log[-1] == "finish denied=True"


async def test_a_repeated_denial_reads_the_same_whatever_was_blocked(root: Path) -> None:
    repeated = ReviewOutcome(
        ReviewVerdict.DENY, "It was already denied.", stop_trying=True, repeated=True
    )
    other = dataclasses.replace(_BLOCKED, blocked=(_blocked(_OTHER_HOST),), stderr="else")
    texts = [
        (await _Call(root, _Screening([run], [repeated]))(_CONFINE))["error"]
        for run in (_BLOCKED, other)
    ]
    assert texts[0] == texts[1]
    assert "It was already denied." in str(texts[0])
    assert "The command ran in the sandbox" in str(texts[0])

    before = (await _Call(root, _Screening([], [repeated]))(_REVIEW_FIRST))["error"]
    assert "The command did not run." in str(before)


# ---------------------------------------------------------------------------
# Review before the run
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX command")
async def test_rm_rf_is_reviewed_before_it_runs(root: Path) -> None:
    (root / "src").mkdir()
    screening = _Screening([_CLEAN], [_allow()])
    call = _Call(root, screening)

    result = await call("rm -rf src")

    assert screening.log == ["begin tu_1", "review before_run", "run", "finish denied=False"]
    request = screening.reviews[0]
    assert (request.screening, request.runs, request.result) == (
        ScreeningClass.REVIEW_FIRST,
        0,
        None,
    )
    assert [part.category for part in request.parts] == ["destructive"]
    assert result["confined"] is True
    assert (root / "src").is_dir(), "only the scripted sandbox ran it"
    assert call.gate.fired == []


async def test_a_grant_given_before_the_run_is_there_in_the_first_run(root: Path) -> None:
    config = Grant(GrantKind.WRITE_PATH, str(root / ".git" / "config"))
    screening = _Screening([_CLEAN], [_allow(config)])

    result = await _Call(root, screening)(_REVIEW_FIRST)

    assert screening.requests[0].policy.grants == (config,)
    assert result["granted"] == [f"write to {config.target}"]


async def test_a_denial_before_the_run(root: Path) -> None:
    screening = _Screening([], [_deny("Commit first.", stop_trying=True)])

    result = await _Call(root, screening, autonomous=True)(_REVIEW_FIRST)

    assert result["error"] == (
        "The security review DENIED this run_command call.\n"
        "The command did not run.\n"
        "Reason: It fetches a script.\n"
        "Safer way: Commit first.\n"
        "Send a command that follows the safer way. Do not send the same command again.\n"
        "This was the third denial in a row. Stop trying variants of this command. Go on "
        "without it, or tell the user what you could not do."
    )
    assert screening.log == ["begin tu_1", "review before_run", "finish denied=True"]


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX command")
async def test_prompt_a_allow_runs_exactly_as_before_screening(root: Path) -> None:
    (root / "src").mkdir()
    screening = _Screening([], [_ask()])
    call = _Call(root, screening, _Gate("allow", remember="session"))

    result = await call("rm -rf src")

    assert result == {"exit_code": 0, "stdout": "", "stderr": ""}
    assert not (root / "src").exists()
    assert call.gate.screening() == {
        "stage": "before_run",
        "explanation": "The user has to decide.",
        "blocked": [],
        "grants": [],
        "incomplete": False,
        "runs": 0,
    }
    assert screening.answers == [(screening.reviews[0], ScreeningAnswer.ALLOW)]
    assert screening.log[-2:] == ["unconfined", "finish denied=False"]


async def test_prompt_a_deny_gives_todays_error(root: Path) -> None:
    screening = _Screening([], [_ask()])
    call = _Call(root, screening, _Gate("deny", feedback="Not now."))

    result = await call(_REVIEW_FIRST)

    assert result == {
        "error": "The user DENIED permission for this run_command call. "
        "The user's feedback: Not now."
    }
    assert screening.answers[0][1] is ScreeningAnswer.DENY
    assert screening.log[-1] == "finish denied=False"


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX command")
async def test_a_user_only_command_runs_unconfined_on_an_advance_permission(root: Path) -> None:
    screening = _Screening([], [_allow(_UNCONFINED)])
    call = _Call(root, screening)

    result = await call(_USER_ONLY)

    assert screening.reviews[0].screening is ScreeningClass.REVIEW_FIRST_USER_ONLY
    assert (result["confined"], result["runs"]) == (False, 1)
    assert call.gate.fired == []


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX command")
@pytest.mark.parametrize("autonomous", [False, True])
async def test_a_plain_allow_does_not_let_a_user_only_command_run(
    root: Path, autonomous: bool
) -> None:
    screening = _Screening([], [_allow()])
    call = _Call(root, screening, _Gate("deny"), autonomous=autonomous)

    result = await call(_USER_ONLY)

    assert "DENIED" in str(result["error"])
    assert "run" not in screening.log
    assert "unconfined" not in screening.log
    assert len(call.gate.fired) == (0 if autonomous else 1)
    if autonomous:
        assert "Only the user can allow this command." in str(result["error"])
        assert "Safer way" not in str(result["error"])


# ---------------------------------------------------------------------------
# Prompt B
# ---------------------------------------------------------------------------


async def test_prompt_b_allow_gives_what_the_prompt_lists(root: Path) -> None:
    second = ConfinedResult(1, "", "", blocked=(_blocked(_OTHER_HOST),), kernel_source=False)
    screening = _Screening([_BLOCKED, second, _CLEAN], [_allow(_HOST), _ask(_SOCKET)])
    call = _Call(root, screening, _Gate("allow"))

    result = await call(_CONFINE)

    assert result["exit_code"] == 0
    # The rerun starts from the beginning and needs the first grant again, so
    # the prompt lists it too.
    assert screening.requests[2].policy.grants == (_HOST, _SOCKET)
    assert call.gate.screening() == {
        "stage": "after_run",
        "explanation": "The user has to decide.",
        "blocked": [
            {
                "source": "proxy",
                "operation": "network",
                "target": "cdn.example.org:443",
                "program": "curl",
            }
        ],
        "grants": [
            {"kind": "host", "target": "files.example.org:443"},
            {"kind": "socket", "target": "/var/run/docker.sock"},
        ],
        "incomplete": True,
        "runs": 2,
    }
    asked, answer = screening.answers[0]
    assert (asked.stage, asked.grants, answer) == (
        ReviewStage.AFTER_RUN,
        (_HOST, _SOCKET),
        ScreeningAnswer.ALLOW,
    )


async def test_prompt_b_without_the_sandbox(root: Path) -> None:
    screening = _Screening([_BLOCKED], [_ask(_HOST)])
    call = _Call(root, screening, _Gate("allow_unconfined"))

    result = await call(_CONFINE)

    assert str(result["stdout"]).strip() == "42"
    assert (result["confined"], result["runs"]) == (False, 2)
    assert screening.answers[0][1] is ScreeningAnswer.ALLOW_UNCONFINED


async def test_prompt_b_deny_returns_the_last_result(root: Path) -> None:
    screening = _Screening([_BLOCKED], [_ask(_HOST)])
    call = _Call(root, screening, _Gate("deny", feedback="Use the mirror."))

    result = await call(_CONFINE)

    assert result == {
        "exit_code": 1,
        "stdout": "",
        "stderr": "The user declined the extra access. The user's feedback: Use the mirror.\n"
        "no network\n",
        "confined": True,
        "runs": 1,
        "blocked": ["connect to files.example.org:443, by curl"],
    }
    assert screening.answers[0][1] is ScreeningAnswer.DENY
    assert screening.log[-1] == "finish denied=False"


@pytest.mark.parametrize("grants", [(), (_UNCONFINED,)])
async def test_prompt_b_offers_no_confined_rerun_that_cannot_help(
    root: Path, grants: tuple[Grant, ...]
) -> None:
    """An "allow" that the prompt did not offer runs nothing."""
    screening = _Screening([_BLOCKED], [_ask(*grants)])
    call = _Call(root, screening, _Gate("allow"))

    result = await call(_CONFINE)

    assert call.gate.screening()["grants"] == []
    assert "declined" in str(result["stderr"])
    assert screening.log.count("run") == 1


@pytest.mark.parametrize("action", ["allow", "allow_unconfined"])
async def test_rules_are_stored_with_both_allow_answers(root: Path, action: str) -> None:
    screening = _Screening([_BLOCKED, _CLEAN], [_ask(_HOST)])
    call = _Call(root, screening, _Gate(action, remember="session"))

    await call("kodo-unknown-tool sync")

    parts = call.gate.fired[0]["parts"]
    assert isinstance(parts, tuple)
    assert call.services.rules == [("session", *parts[0].rule_offer)]


async def test_the_third_blocked_run_goes_to_the_user_without_a_review(root: Path) -> None:
    screening = _Screening([_BLOCKED] * 3, [_allow(_HOST), _allow(_OTHER_HOST)])
    call = _Call(root, screening, _Gate("allow_unconfined"))

    result = await call(_CONFINE)

    assert screening.log.count("run") == 3
    assert screening.log.count("review after_run") == 2
    payload = call.gate.screening()
    assert (payload["stage"], payload["grants"], payload["runs"]) == ("run_limit", [], 3)
    assert (result["confined"], result["runs"]) == (False, 4)


@pytest.mark.parametrize("autonomous", [False, True])
async def test_a_third_run_that_succeeds_stands_although_something_was_blocked(
    root: Path, autonomous: bool
) -> None:
    worked = dataclasses.replace(_BLOCKED, exit_code=0, stdout="done")
    screening = _Screening([_BLOCKED, _BLOCKED, worked], [_allow(_HOST), _allow(_OTHER_HOST)])
    call = _Call(root, screening, autonomous=autonomous)

    result = await call(_CONFINE)

    assert (result["exit_code"], result["stdout"], result["runs"]) == (0, "done", 3)
    assert result["blocked"]
    assert call.gate.fired == []


async def test_a_command_the_sandbox_cannot_run_goes_to_the_user_at_once(root: Path) -> None:
    broken = ConfinedResult(1, "", "", kernel_source=True, incompatible="It needs its own sandbox.")
    screening = _Screening([broken])
    call = _Call(root, screening, _Gate("deny"))

    await call(_CONFINE)

    assert screening.log.count("review after_run") == 0
    assert call.gate.screening()["grants"] == []
    assert "It needs its own sandbox." in str(call.gate.fired[0]["reason"])


# ---------------------------------------------------------------------------
# Autonomous mode
# ---------------------------------------------------------------------------


async def test_autonomous_screens_whatever_the_posture_says(root: Path) -> None:
    screening = _Screening([_CLEAN])
    call = _Call(root, screening, autonomous=True, command_control="permissive")

    assert (await call(_CONFINE))["confined"] is True


async def test_autonomous_screens_a_recovered_call(root: Path) -> None:
    screening = _Screening([_CLEAN])

    result = await _Call(root, screening, autonomous=True)(_CONFINE, recovered=True)

    assert result["confined"] is True


@pytest.mark.parametrize(
    ("results", "outcomes", "words"),
    [
        ([_BLOCKED] * 3, [_allow(_HOST), _allow(_OTHER_HOST)], "still blocked after 3 runs"),
        (
            [ConfinedResult(1, "", "", incompatible="It needs its own sandbox.")],
            [],
            "It needs its own sandbox.",
        ),
    ],
)
async def test_autonomous_denies_where_only_the_user_could_go_on(
    root: Path,
    results: list[ConfinedResult],
    outcomes: list[ReviewOutcome],
    words: str,
) -> None:
    screening = _Screening(results, outcomes)
    call = _Call(root, screening, autonomous=True)

    error = str((await call(_CONFINE))["error"])

    assert words in error
    assert "Only the user can allow it to run without the sandbox." in error
    assert "Safer way" not in error and "safer way" not in error
    assert call.gate.fired == []
    assert screening.log[-1] == "finish denied=True"


async def test_autonomous_denial_names_a_run_without_a_record(root: Path) -> None:
    screening = _Screening([ConfinedResult(1, "", "it broke")], [_deny("")])

    error = str((await _Call(root, screening, autonomous=True)(_CONFINE))["error"])

    assert "no record of it was found. Files it wrote" in error


# ---------------------------------------------------------------------------
# Calls that are not screened
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("screening", [None, _Screening(reason="No sandbox here.")])
async def test_without_a_sandbox_the_user_is_asked_as_before(
    root: Path, screening: _Screening | None
) -> None:
    call = _Call(root, screening, _Gate("allow"))

    result = await call(_CONFINE)

    assert set(result) == {"exit_code", "stdout", "stderr"}
    assert str(result["stdout"]).strip() == "42"
    assert call.gate.fired[0]["screening"] is None
    assert call.services.in_progress == ["tu_1"]
    assert screening is None or screening.log == []


async def test_without_a_sandbox_autonomous_runs_without_a_check(root: Path) -> None:
    call = _Call(root, _Screening(reason="No sandbox here."), autonomous=True)

    assert set(await call(_CONFINE)) == {"exit_code", "stdout", "stderr"}
    assert call.gate.fired == []


async def test_a_command_that_passes_the_rules_is_not_screened(root: Path) -> None:
    screening = _Screening()

    assert "confined" not in await _Call(root, screening)("git status")
    assert screening.log == []


async def test_the_defensive_posture_asks_as_before(root: Path) -> None:
    screening = _Screening()
    call = _Call(root, screening, _Gate("deny"), command_control="defensive")

    assert "The user DENIED" in str((await call(_CONFINE))["error"])
    assert screening.log == []


async def test_a_recovered_call_keeps_its_one_prompt(root: Path) -> None:
    screening = _Screening()
    call = _Call(root, screening, _Gate("allow"))

    result = await call(_CONFINE, recovered=True)

    assert str(result["stdout"]).strip() == "42"
    assert "confined" not in result
    assert [fired["recovered"] for fired in call.gate.fired] == [True]
    assert screening.log == []


async def test_a_call_with_a_bad_timeout_is_refused_before_any_review(root: Path) -> None:
    screening = _Screening()

    result = await _Call(root, screening)(_REVIEW_FIRST, timeout=0)

    assert "timeout" in str(result["error"])
    assert screening.log == []


# ---------------------------------------------------------------------------
# Clean-up
# ---------------------------------------------------------------------------


class _FailingScreening(_Screening):
    async def run(self, tool_call_id: str, request: ConfinedRequest) -> ConfinedResult:
        self.log.append("run")
        raise OSError("cannot start")


async def test_a_failed_start_ends_the_screening_and_runs_nothing_else(root: Path) -> None:
    screening = _FailingScreening()

    with pytest.raises(OSError, match="cannot start"):
        await _Call(root, screening)(_CONFINE)

    assert screening.log == ["begin tu_1", "run", "finish denied=False"]


class _HangingScreening(_Screening):
    async def run(self, tool_call_id: str, request: ConfinedRequest) -> ConfinedResult:
        self.log.append("run")
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_a_stop_during_a_run_ends_the_screening(root: Path) -> None:
    screening = _HangingScreening()
    task = asyncio.create_task(_Call(root, screening)(_CONFINE))
    while "run" not in screening.log:
        await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert screening.log[-1] == "finish denied=False"


async def test_a_plan_does_not_reach_the_next_call(root: Path) -> None:
    screening = _Screening([_CLEAN])
    call = _Call(root, screening)
    await call(_CONFINE)

    assert "confined" not in await call("git status")


async def test_many_blocked_actions_are_cut(root: Path) -> None:
    blocked = tuple(
        BlockedAction(BlockSource.KERNEL, BlockedOperation.FILE_WRITE, f"/x/{n}")
        for n in range(100)
    )
    done = ConfinedResult(0, "", "", blocked=blocked, kernel_source=True)

    result = await _Call(root, _Screening([done], [_allow()]))(_CONFINE)

    lines = result["blocked"]
    assert isinstance(lines, list)
    assert lines[0] == "write to /x/0"
    assert lines[-1] == "and 70 more"
