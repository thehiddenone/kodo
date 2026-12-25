"""What happens to a ``run_command`` call that Kōdo would have asked about.

The loop of doc/COMMAND_SCREENING.md §3. The dispatcher's security gate calls
:meth:`ScreeningFlow.review_first` before the command runs, and
:class:`~kodo.tools.RunCommandTool` calls :meth:`ScreeningFlow.run`, which runs
the command confined, has a blocked run reviewed, and runs it again with what
was granted. The engine's half (the sandbox, the security expert, the events)
is reached through :class:`~kodo.tools.CommandScreeningLike`.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from kodo.common import ScreeningClass, system_temp_roots
from kodo.confine import ConfinedRequest, ConfinedResult, ConfinePolicy, Grant, GrantKind
from kodo.project import session_temp_dir
from kodo.toolspecs import INTENT_KEY, RUN_COMMAND

from ._context import PermissionLike, ScreeningPlan, SecurityDecisionLike, ToolContext
from ._permission import ask_permission, denied_by_user, feedback_sentence
from ._screening_api import (
    CommandScreeningLike,
    ReviewOutcome,
    ReviewPart,
    ReviewRequest,
    ReviewStage,
    ReviewVerdict,
    ScreeningAnswer,
)
from ._screening_text import (
    blocked_lines,
    denial_text,
    earlier_run,
    grant_lines,
    prompt_payload,
    repeated_denial_text,
    with_note,
)

__all__ = ["ScreeningFlow", "plan_screening"]

_log = logging.getLogger(__name__)

#: The first confined run and two reruns (§5.6).
_MAX_RUNS = 3

_UNCONFINED = Grant(GrantKind.UNCONFINED)

_NEEDS_THE_USER = (
    "Only the user can allow this command. The user has not allowed it in the prompt, in a "
    "kodo.md file or in a security note."
)
_NEEDS_NO_SANDBOX = "Only the user can allow it to run without the sandbox."


def plan_screening(
    ctx: ToolContext,
    screening: CommandScreeningLike,
    decision: SecurityDecisionLike,
    tool_input: dict[str, object],
    *,
    cwd: Path,
    timeout: float,
) -> ScreeningPlan:
    """Collect everything the flow needs for one call.

    Args:
        ctx (ToolContext): The run's context.
        screening (CommandScreeningLike): The engine's half.
        decision (SecurityDecisionLike): The ``ask`` that led here.
        tool_input (dict[str, object]): The call's parsed input.
        cwd (Path): The directory the command will run in.
        timeout (float): Seconds that each run may take.

    Returns:
        ScreeningPlan: The plan for :attr:`ToolContext.screening_plan`.
    """
    scratch = session_temp_dir(ctx.session_id)
    scratch.mkdir(parents=True, exist_ok=True)
    intent = tool_input.get(INTENT_KEY)
    request = ReviewRequest(
        tool_call_id=ctx.current_tool_use_id,
        agent_name=ctx.agent_name,
        command=str(tool_input.get("command", "")),
        cwd=str(cwd),
        intent=intent if isinstance(intent, str) else "",
        stage=ReviewStage.BEFORE_RUN,
        screening=decision.screening,
        parts=tuple(
            ReviewPart(
                reason=part.reason,
                category=part.category,
                rule_offer=part.rule_offer,
                kind=part.kind,
            )
            for part in decision.parts
        ),
        workspace_roots=tuple(root.path for root in ctx.root_paths),
        scratch_dirs=(*(str(path) for path in system_temp_roots()), str(scratch)),
    )
    return ScreeningPlan(
        screening=screening,
        request=request,
        decision=decision,
        tool_input=tool_input,
        timeout=timeout,
    )


class ScreeningFlow:
    """Takes one screened call from the gate to its result."""

    __ctx: ToolContext
    __plan: ScreeningPlan
    __earlier: list[dict[str, object]]

    def __init__(self, ctx: ToolContext, plan: ScreeningPlan) -> None:
        """Bind the flow to one call.

        Args:
            ctx (ToolContext): The run's context.
            plan (ScreeningPlan): The plan of the call. The gate and the handler
                each create a flow on the same plan.
        """
        self.__ctx = ctx
        self.__plan = plan
        self.__earlier = []

    async def review_first(self) -> str | None:
        """Have a review-first command reviewed before it runs (§3.1).

        Returns:
            str | None: ``None`` when the command may run, as the plan now says;
            else the JSON-encoded error result.
        """
        plan = self.__plan
        kind = plan.request.screening
        if kind not in (ScreeningClass.REVIEW_FIRST, ScreeningClass.REVIEW_FIRST_USER_ONLY):
            return None
        outcome = await plan.screening.review(plan.request)
        if outcome.verdict is ReviewVerdict.DENY:
            return self.__denied(outcome.explanation, outcome=outcome)
        if outcome.verdict is ReviewVerdict.ALLOW:
            if _UNCONFINED.kind in _kinds(outcome.grants):
                plan.confined = False
                plan.grants = (_UNCONFINED,)
                return None
            # A sandbox does not contain what a user-only command does, so an
            # allow without the `unconfined` grant is not one.
            if kind is ScreeningClass.REVIEW_FIRST:
                plan.grants = outcome.grants
                return None
        return await self.__ask_before_run(outcome)

    async def run(self, run_unconfined: Callable[[], Awaitable[dict[str, object]]]) -> str:
        """Run the command as the plan says, with its reviews and reruns.

        Args:
            run_unconfined (Callable[[], Awaitable[dict[str, object]]]): Runs
                the command once without the sandbox and returns its output
                fields.

        Returns:
            str: The JSON-encoded result of the call.
        """
        plan = self.__plan
        if not plan.confined:
            return await self.__without_sandbox(run_unconfined, plan.grants)
        held = plan.grants
        while True:
            runs = len(self.__earlier) + 1
            result = await plan.screening.run(
                plan.request.tool_call_id, self.__confined_request(held)
            )
            _log.info(
                "screening: run %d of %r: exit=%s, %d blocked",
                runs,
                plan.request.command[:120],
                result.exit_code,
                len(result.blocked),
            )
            if not result.needs_review:
                return self.__result(result, held)
            wider = await self.__widen(result, runs, held)
            if isinstance(wider, str):
                return wider
            self.__earlier.append(earlier_run(result))
            if _UNCONFINED.kind in _kinds(wider):
                return await self.__without_sandbox(run_unconfined, (_UNCONFINED,))
            held = wider

    # -- decisions ----------------------------------------------------------

    async def __widen(
        self, result: ConfinedResult, runs: int, held: tuple[Grant, ...]
    ) -> tuple[Grant, ...] | str:
        """What the next run gets, or the final result when there is none."""
        request = dataclasses.replace(
            self.__plan.request,
            stage=ReviewStage.AFTER_RUN,
            result=result,
            runs=runs,
            grants=held,
        )
        if result.incompatible:
            return await self.__ask_after_run(
                request,
                result,
                reason=f"This command cannot run in the sandbox. {result.incompatible}",
                denial=f"{result.incompatible} {_NEEDS_NO_SANDBOX}",
            )
        if runs >= _MAX_RUNS and not result.failed:
            # The command did its work. Something it did not need was blocked,
            # and the result says so.
            return self.__result(result, held)
        if runs >= _MAX_RUNS:
            return await self.__ask_after_run(
                request,
                result,
                stage="run_limit",
                denial=(
                    f"The command was still blocked after {runs} runs, and Kōdo does not try "
                    f"more often in one call. {_NEEDS_NO_SANDBOX}"
                ),
            )
        outcome = await self.__plan.screening.review(request)
        if outcome.verdict is ReviewVerdict.DENY:
            return self.__denied(outcome.explanation, outcome=outcome, result=result, runs=runs)
        if outcome.verdict is ReviewVerdict.ALLOW:
            if not outcome.grants:
                return self.__result(result, held)
            return _union(held, outcome.grants)
        return await self.__ask_after_run(
            request,
            result,
            explanation=outcome.explanation,
            offered=outcome.grants,
            denial=outcome.explanation or _NEEDS_THE_USER,
        )

    async def __ask_before_run(self, outcome: ReviewOutcome) -> str | None:
        """Prompt A (§3): Allow runs the command as an Allow always did."""
        plan = self.__plan
        if self.__ctx.session.effective_autonomous:
            return self.__denied(
                f"{outcome.explanation} {_NEEDS_THE_USER}".strip()
                if outcome.verdict is ReviewVerdict.ALLOW
                else outcome.explanation or _NEEDS_THE_USER
            )
        response = await self.__prompt(
            plan.decision.reason, prompt_payload("before_run", outcome.explanation, None, 0, ())
        )
        allowed = response.action in ("allow", "allow_unconfined")
        await plan.screening.record_answer(
            plan.request, ScreeningAnswer.ALLOW if allowed else ScreeningAnswer.DENY
        )
        if not allowed:
            return denied_by_user(RUN_COMMAND.name, response)
        plan.confined = False
        return None

    async def __ask_after_run(
        self,
        request: ReviewRequest,
        result: ConfinedResult,
        *,
        denial: str,
        stage: str = "after_run",
        reason: str = "",
        explanation: str = "",
        offered: tuple[Grant, ...] = (),
    ) -> tuple[Grant, ...] | str:
        """Prompt B (§3): what the next run gets, or the final result.

        *denial* is the reason to give where nobody can be asked.
        """
        if self.__ctx.session.effective_autonomous:
            return self.__denied(denial, result=result, runs=request.runs)
        # The rerun starts from the beginning, so it needs what the last run
        # had as well, and the prompt has to show all that Allow gives. With
        # nothing new to give, only a run without the sandbox can help.
        wider = _union(request.grants, offered)
        if _UNCONFINED.kind in _kinds(offered) or len(wider) == len(request.grants):
            wider = ()
        response = await self.__prompt(
            f"{self.__plan.decision.reason} {reason}".strip(),
            prompt_payload(stage, explanation, result, request.runs, wider),
        )
        asked = dataclasses.replace(request, grants=wider)
        screening = self.__plan.screening
        if response.action == "allow_unconfined":
            await screening.record_answer(asked, ScreeningAnswer.ALLOW_UNCONFINED)
            return (_UNCONFINED,)
        if response.action == "allow" and wider:
            await screening.record_answer(asked, ScreeningAnswer.ALLOW)
            return wider
        await screening.record_answer(asked, ScreeningAnswer.DENY)
        note = f"The user declined the extra access. {feedback_sentence(response)}".strip()
        return self.__result(result, request.grants, note)

    async def __prompt(self, reason: str, payload: dict[str, object]) -> PermissionLike:
        plan = self.__plan
        return await ask_permission(
            self.__ctx,
            RUN_COMMAND,
            plan.tool_input,
            reason=reason,
            parts=plan.decision.parts,
            screening=payload,
        )

    # -- runs and results ---------------------------------------------------

    def __confined_request(self, grants: tuple[Grant, ...]) -> ConfinedRequest:
        plan, request = self.__plan, self.__plan.request
        return ConfinedRequest(
            command=request.command,
            cwd=request.cwd,
            timeout=plan.timeout,
            policy=ConfinePolicy(
                workspace_roots=request.workspace_roots,
                scratch_dirs=request.scratch_dirs,
                grants=grants,
            ),
            named_paths=plan.decision.named_paths,
        )

    async def __without_sandbox(
        self,
        run_unconfined: Callable[[], Awaitable[dict[str, object]]],
        granted: tuple[Grant, ...],
    ) -> str:
        await self.__plan.screening.before_unconfined_run(self.__plan.request.tool_call_id)
        output = await run_unconfined()
        # A command the user allowed at a prompt before it ran looks exactly as
        # it did before there was screening.
        if granted:
            output |= {
                "confined": False,
                "granted": grant_lines(granted),
                "runs": len(self.__earlier) + 1,
            }
        if self.__earlier:
            output["earlier_runs"] = self.__earlier
        return json.dumps(output)

    def __result(self, result: ConfinedResult, held: tuple[Grant, ...], note: str = "") -> str:
        stderr = result.stderr
        if result.timed_out:
            stderr = with_note(
                f"Command timed out after {self.__plan.timeout:g}s and was killed.", stderr
            )
        if note:
            stderr = with_note(note, stderr)
        output: dict[str, object] = {
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": stderr,
            "confined": True,
            "runs": len(self.__earlier) + 1,
        }
        if result.blocked:
            output["blocked"] = blocked_lines(result.blocked)
        if held:
            output["granted"] = grant_lines(held)
        if self.__earlier:
            output["earlier_runs"] = self.__earlier
        if result.failed and result.hidden_paths:
            output["hidden_paths"] = list(result.hidden_paths)
        return json.dumps(output)

    def __denied(
        self,
        reason: str,
        *,
        outcome: ReviewOutcome | None = None,
        result: ConfinedResult | None = None,
        runs: int = 0,
    ) -> str:
        self.__plan.denied = True
        _log.info("screening: DENIED %r: %s", self.__plan.request.command[:120], reason)
        if outcome is not None and outcome.repeated:
            text = repeated_denial_text(reason, ran=result is not None)
        else:
            text = denial_text(
                reason,
                safer_way=outcome.safer_way if outcome is not None else "",
                stop_trying=outcome is not None and outcome.stop_trying,
                result=result,
                runs=runs,
            )
        return json.dumps({"error": text})


def _kinds(grants: tuple[Grant, ...]) -> frozenset[GrantKind]:
    return frozenset(grant.kind for grant in grants)


def _union(one: tuple[Grant, ...], other: tuple[Grant, ...]) -> tuple[Grant, ...]:
    return tuple(dict.fromkeys((*one, *other)))
