"""The security expert: an LLM review of one command, and the checks on its answer.

The expert runs inside the ``run_command`` call it reviews, as a silent tool
loop on the session's own LLM. It is no subsession, because the call can come
from a sub-agent and subsessions do not nest. Its answer is a proposal: the
engine acts on it only after the checks of doc/COMMAND_SCREENING.md §6.3
(:mod:`._expert_checks`, :mod:`._expert_quotes`), and whatever goes wrong becomes a question to the
user, or a denial when nobody can be asked.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Protocol

from kodo.agents import AgentRegistry, SubAgent
from kodo.common import ScreeningClass
from kodo.confine import (
    BlockedAction,
    Grant,
    GrantCheck,
    GrantKind,
    clip_target,
    resolve_path,
    sensitive_paths,
)
from kodo.llms import LLMPlugin, LLMRouting, Message, UnrecoverableError
from kodo.notes import NoteError
from kodo.project import (
    ProjectLayout,
    StandingInstructions,
    kodo_security_notes_dir,
    read_standing_instructions,
)
from kodo.state import TransientStore
from kodo.tools import (
    PathResolver,
    ReadPolicy,
    ReviewOutcome,
    ReviewRequest,
    ReviewStage,
    ReviewVerdict,
    ScreeningAnswer,
    SessionInfo,
    ToolDispatcher,
    is_user_decision,
    note_permits,
    security_note_store,
    user_decision_marks,
    verified_quote,
    write_security_note,
)

from .._gates import GateOrchestrator
from .._session import SessionState
from ._events import EngineEmitters
from ._expert_checks import GrantRules, describe_grant, git_config_grants, join_words
from ._expert_quotes import (
    SOURCE_GLOBAL,
    SOURCE_PROJECT,
    SOURCE_PROMPT,
    Permission,
    Source,
    find_permission,
    find_sentence,
)
from ._expert_request import (
    COMMAND_MAX_CHARS,
    ReviewFacts,
    SecurityNote,
    clip,
    render_review_request,
)
from ._services import _EngineServices
from ._shared import _SECURITY_EXPERT_AGENT_NAME, SilentLoopTexts

__all__ = ["ExpertHost", "SecurityExpert"]

_log = logging.getLogger(__name__)

#: LLM rounds of one review, the last one included.
_MAX_ROUNDS = 6
#: LLM time of one review. Time a request waits in the gateway does not count.
_LLM_SECONDS = 120.0
#: From this many denials in a row on, a further variant is not worth a review.
_DENIALS_IN_A_ROW = 3

_TEXTS = SilentLoopTexts(
    keep_going=(
        "Text is not read by anyone. Call return_result with your verdict, or read_file if you "
        "need to see a script first."
    ),
    last_round=(
        "This is the last round. Call return_result now with your verdict. If you cannot decide, "
        "return the verdict ask."
    ),
)

#: The status with which a provider rejects an API key.
_HTTP_UNAUTHORIZED = 401

_REPEATED = "This command was already denied while working on this prompt."

_EXPLANATION_MAX_CHARS = 1_000
_FEED_COMMAND_MAX_CHARS = 4_000
_FEED_BLOCKED_MAX = 60
_NOTE_COMMAND_MAX_CHARS = 200

_HOW_TO_PERMIT = "The user can allow it in advance, in the prompt or in a kodo.md file."

# What engine-written prompts begin with (`WorkflowEngine._resume_pending_prompt`).
_ENGINE_PROMPT_PREFIX = "(Resuming after restart)"

# A command line can carry a secret, and a security note is kept for good.
_SECRET_RE = re.compile(
    r"((?:token|secret|password|passwd|api[-_]?key|bearer|basic)[\"']?(?:\s*[=:]\s*|\s+)"
    r"|://[^/\s:@]+:)[^\s\"'`@]+",
    re.IGNORECASE,
)


class ExpertHost(Protocol):
    """What the expert needs back from the engine."""

    _session: SessionState
    _gate: GateOrchestrator
    _services: _EngineServices
    _current_prompt_text: str

    def _top_agent_capability(self) -> str: ...

    async def _resolve_plugin(
        self, capability: str, force_model_key: str | None = None
    ) -> tuple[LLMPlugin, str, LLMRouting]: ...

    async def _run_silent_tool_loop_turn(
        self,
        routing: LLMRouting,
        plugin: LLMPlugin,
        model_id: str,
        agent: SubAgent,
        messages: list[Message],
        dispatcher: ToolDispatcher,
        *,
        max_rounds: int = 60,
        texts: SilentLoopTexts = _TEXTS,
        llm_seconds: float | None = None,
    ) -> dict[str, object] | None: ...

    def _make_resolver(self, session_id: str) -> PathResolver: ...

    def _session_info(self) -> SessionInfo: ...

    @staticmethod
    def _util_paths() -> dict[str, Path]: ...


class _Review:
    """One review while the expert works on it (:class:`~kodo.tools.SecurityReviewLike`)."""

    def __init__(self, texts: Mapping[str, Source]) -> None:
        self.__texts = dict(texts)
        self.__note: tuple[str, str] | None = None

    @property
    def texts(self) -> Mapping[str, Source]:
        """The user's own texts, by source name."""
        return self.__texts

    @property
    def note(self) -> tuple[str, str] | None:
        """Name and text of the note the expert wrote."""
        return self.__note

    @property
    def note_written(self) -> bool:
        return self.__note is not None

    def find_sentence(self, source: str, quote: str) -> tuple[str, str]:
        found = self.__texts.get(source)
        if found is None:
            return "", f"{source!r} is not a source in this session."
        return find_sentence(quote, found)

    def note_created(self, name: str, text: str) -> None:
        self.__note = (name, text)


@dataclass(frozen=True)
class _Decision:
    """A verdict on its way through the checks.

    Attributes:
        verdict: The verdict so far.
        explanation: The expert's, the engine's, or both.
        safer_way: The expert's advice on a denial.
        grants: For ``allow``: what is given. Otherwise: what the command needs.
        permission: The permission an ``allow`` rests on.
    """

    verdict: ReviewVerdict
    explanation: str
    safer_way: str = ""
    grants: tuple[Grant, ...] = ()
    permission: Permission | None = None


class SecurityExpert:
    """Reviews commands for one session, and counts the denials."""

    __host: ExpertHost
    __registry: AgentRegistry
    __emitters: EngineEmitters
    __transient: TransientStore
    __global_kodo_md: Path
    __denials: int
    __denied: set[tuple[str, str]]
    __handed_over: str
    __closed: bool

    def __init__(
        self,
        host: ExpertHost,
        *,
        registry: AgentRegistry,
        emitters: EngineEmitters,
        transient: TransientStore,
        global_kodo_md: Path,
    ) -> None:
        """Bind the expert to one session. Reads nothing yet.

        Args:
            host (ExpertHost): The engine.
            registry (AgentRegistry): Where the expert's prompt and contract
                are.
            emitters (EngineEmitters): Writes the feed entry.
            transient (TransientStore): The session log.
            global_kodo_md (Path): ``~/.kodo/kodo.md``.
        """
        self.__host = host
        self.__registry = registry
        self.__emitters = emitters
        self.__transient = transient
        self.__global_kodo_md = global_kodo_md
        self.__denials = 0
        # The commands denied since the user's latest prompt, by _command_key.
        self.__denied = set()
        # The call whose third denial in a row went to the user.
        self.__handed_over = ""
        # The user answered such a prompt with Deny.
        self.__closed = False

    # -- the count of denials (§6.5) -------------------------------------------

    def prompt_started(self) -> None:
        """Forget the denials, because the user sent a new prompt."""
        self.__denials = 0
        self.__denied.clear()
        self.__handed_over = ""
        self.__closed = False

    def note_passed(self) -> None:
        """Start counting anew, because a command passed screening.

        :meth:`review` counts the denials itself. A denial by the flow, at the
        run limit, is neither a denial by the expert nor a pass. Which commands
        were denied is still remembered.
        """
        self.__denials = 0

    def __is_repeated(self, request: ReviewRequest) -> bool:
        """Whether another review of the same command is a waste (§6.5)."""
        if _command_key(request) not in self.__denied:
            return False
        if self.__host._session.effective_autonomous:
            return self.__denials + 1 >= _DENIALS_IN_A_ROW
        return self.__closed

    # -- the review ------------------------------------------------------------

    async def review(self, request: ReviewRequest) -> ReviewOutcome:
        """Ask the expert about one command, check the answer, and show it.

        Args:
            request (ReviewRequest): What is known about the call.

        Returns:
            ReviewOutcome: What the flow does next. A failed, late or malformed
            answer is an ``ask``, or a ``deny`` in Autonomous mode. A command
            that was denied before is denied again without the expert, once
            there were too many denials.

        Raises:
            UnrecoverableError: The provider rejected the API key. The worker
                revokes the key and ends the turn.
        """
        if self.__is_repeated(request):
            # Always the same answer: the detector of repeated tool calls ends
            # a loop only when the results are identical. It is no decision of
            # the expert, so the feed does not show it.
            _log.info("security expert: %s was denied before", request.tool_call_id)
            return ReviewOutcome(ReviewVerdict.DENY, _REPEATED, stop_trying=True, repeated=True)
        rules = GrantRules(request)
        review = _Review({})
        needed: tuple[Grant, ...] = ()
        try:
            facts = await asyncio.to_thread(self.__gather, request, rules)
            needed = tuple(check.grant for check in facts.grants)
            review = _Review(_user_texts(facts))
            answer = await self.__ask(request, facts, review)
            decision = _judge(request, rules, facts, review.texts, answer)
        except UnrecoverableError as exc:
            # The only one the worker does something about (`_run_worker`). The
            # same class also stands for a refused request, such as one that is
            # too long, and that must not end the user's turn.
            if exc.status_code == _HTTP_UNAUTHORIZED:
                raise
            _log.warning("security expert: HTTP %d: %s", exc.status_code, exc)
            decision = _asked("The security expert could not review this command.", needed)
        except TimeoutError:
            _log.warning("security expert: no answer within %.0f s", _LLM_SECONDS)
            decision = _asked(
                f"The security expert did not answer within {_LLM_SECONDS:.0f} seconds.", needed
            )
        except Exception:
            _log.exception("security expert: the review failed")
            decision = _asked("The security expert could not review this command.", needed)

        stop_trying = False
        if self.__host._session.effective_autonomous:
            if decision.verdict is ReviewVerdict.ASK:
                decision = _denied_for_want_of_user(decision)
            stop_trying = (
                decision.verdict is ReviewVerdict.DENY and self.__denials + 1 >= _DENIALS_IN_A_ROW
            )
        elif decision.verdict is ReviewVerdict.DENY and self.__denials + 1 >= _DENIALS_IN_A_ROW:
            decision = _handed_to_user(decision, needed)
            self.__handed_over = request.tool_call_id

        _log.info(
            "security expert: %s %s for %s (%s)",
            decision.verdict,
            request.stage,
            request.tool_call_id,
            request.agent_name,
        )
        if decision.verdict is ReviewVerdict.DENY:
            self.__denials += 1
            self.__denied.add(_command_key(request))
        await self.__show(request, review, decision)
        return ReviewOutcome(
            verdict=decision.verdict,
            explanation=decision.explanation,
            safer_way=decision.safer_way,
            grants=_grants_for_flow(request, decision),
            stop_trying=stop_trying,
        )

    async def record_answer(self, request: ReviewRequest, answer: ScreeningAnswer) -> None:
        """Keep what the user answered at a screening prompt.

        The answer becomes a security note, and decides for the rest of the
        user's prompt whether the same command is reviewed again.

        Args:
            request (ReviewRequest): What the prompt was about, with the grants
                it listed.
            answer (ScreeningAnswer): The user's answer.
        """
        allowed = answer is not ScreeningAnswer.DENY
        if allowed:
            self.__denied.discard(_command_key(request))
        else:
            self.__denied.add(_command_key(request))
            self.__closed = self.__closed or request.tool_call_id == self.__handed_over
        info = self.__host._session_info()
        store = security_note_store(info.working_dir) if info.notes_enabled else None
        if store is None:
            return
        command = _command_for_note(request.command)
        try:
            await asyncio.to_thread(
                write_security_note,
                store,
                info,
                name=f"The user {'allowed' if allowed else 'declined'} a command",
                keywords=_command_keywords(command),
                text=_answer_text(request, answer, command),
                marks=user_decision_marks(allowed),
            )
        except NoteError as exc:
            # The answer itself stands; only later reviews miss it.
            _log.warning("security expert: the user's answer was not noted: %s", exc)

    # -- private ---------------------------------------------------------------

    def __gather(self, request: ReviewRequest, rules: GrantRules) -> ReviewFacts:
        """Read everything the request needs from disk (blocking)."""
        info = self.__host._session_info()
        store = security_note_store(info.working_dir) if info.notes_enabled else None
        notes = store.entries() if store is not None else []
        return ReviewFacts(
            prompt=self.__latest_prompt(),
            task=self.__sub_agent_task(request.agent_name),
            autonomous=self.__host._session.effective_autonomous,
            instructions=self.__instructions(info.working_dir),
            notes=tuple(
                SecurityNote(note, store.read_text(note)) for note in notes if store is not None
            ),
            grants=rules.needed(),
        )

    def __instructions(self, working_dir: str) -> StandingInstructions:
        project = ProjectLayout(Path(working_dir)).kodo_md if working_dir else None
        return read_standing_instructions(self.__global_kodo_md, project)

    def __latest_prompt(self) -> str:
        """The user's latest prompt; from the session log after a restart."""
        current = self.__host._current_prompt_text
        if current and not current.startswith(_ENGINE_PROMPT_PREFIX):
            return current
        for line in reversed(self.__transient.read_messages()):
            content = line.get("content")
            if (
                line.get("role") == "user"
                and line.get("kind") is None
                and isinstance(content, str)
                and not content.startswith(_ENGINE_PROMPT_PREFIX)
            ):
                return content
        return ""

    def __sub_agent_task(self, agent_name: str) -> str:
        """The task of the sub-agent that made the call, or ``""``."""
        active = self.__transient.active_subsession
        if active is None or active.get("agent") != agent_name:
            return ""
        for line in self.__transient.read_subsession_messages(str(active["subsession_id"])):
            if line.get("kind") == "subagent_task":
                return str(line.get("content", ""))
        return ""

    async def __ask(
        self, request: ReviewRequest, facts: ReviewFacts, review: _Review
    ) -> dict[str, object] | None:
        """Run the expert's rounds and return what it passed to ``return_result``."""
        host = self.__host
        agent = self.__registry.get(_SECURITY_EXPERT_AGENT_NAME)
        plugin, model_id, routing = await host._resolve_plugin(host._top_agent_capability())
        spec = self.__registry.spec_for(_SECURITY_EXPERT_AGENT_NAME)
        run_id = f"security-expert-{uuid.uuid4().hex}"
        dispatcher = ToolDispatcher(
            resolver=host._make_resolver(run_id),
            gate=host._gate,
            # None of the four tools needs a gate, and a prompt about one of
            # them must never open inside the review of another call.
            security=None,
            session=host._session,
            services=host._services,
            agent_name=agent.name,
            session_id=run_id,
            util_paths=host._util_paths(),
            output_schema=spec.output_schema if spec is not None else None,
            allowed_tools=agent.tools,
            read_policy=_read_policy(host._session_info().working_dir),
            security_review=review,
        )
        return await host._run_silent_tool_loop_turn(
            routing,
            plugin,
            model_id,
            agent,
            [Message(role="user", content=render_review_request(request, facts))],
            dispatcher,
            # The loop adds one forced round of its own.
            max_rounds=_MAX_ROUNDS - 1,
            texts=_TEXTS,
            llm_seconds=_LLM_SECONDS,
        )

    async def __show(self, request: ReviewRequest, review: _Review, decision: _Decision) -> None:
        """Put the decision into the feed and the session log."""
        blocked = request.result.blocked if request.result is not None else ()
        payload: dict[str, object] = {
            "tool_call_id": request.tool_call_id,
            "command": clip(request.command, _FEED_COMMAND_MAX_CHARS),
            "stage": str(request.stage),
            "verdict": str(decision.verdict),
            "explanation": decision.explanation,
            "blocked": [_blocked_payload(entry) for entry in blocked[:_FEED_BLOCKED_MAX]],
            "grants": [
                {"kind": str(grant.kind), "target": grant.target} for grant in decision.grants
            ],
            "permission": (
                decision.permission.to_payload() if decision.permission is not None else None
            ),
            "note": (
                {"name": review.note[0], "text": review.note[1]}
                if review.note is not None
                else None
            ),
            "parts": (
                [
                    {
                        "reason": part.reason,
                        "kind": part.kind,
                        "rule_offer": (
                            {"executable": part.rule_offer[0], "subcommand": part.rule_offer[1]}
                            if part.rule_offer is not None
                            else None
                        ),
                    }
                    for part in request.parts
                ]
                if decision.verdict is ReviewVerdict.ALLOW
                else []
            ),
        }
        try:
            await self.__emitters.emit_security_review(payload)
        except Exception:
            _log.exception("security expert: the decision could not be shown")


# ----------------------------------------------------------------------
# The checks of §6.3
# ----------------------------------------------------------------------


def _user_texts(facts: ReviewFacts) -> dict[str, Source]:
    files = facts.instructions
    texts = {
        SOURCE_PROMPT: Source(facts.prompt),
        SOURCE_GLOBAL: Source(files.global_file.text, str(files.global_file.path)),
    }
    if files.project_file is not None:
        texts[SOURCE_PROJECT] = Source(files.project_file.text, str(files.project_file.path))
    return texts


def _citable(notes: Sequence[SecurityNote]) -> list[Source]:
    """The notes that record a permission, reduced to the words that are one."""
    citable: list[Source] = []
    for entry in notes:
        if not note_permits(entry.note):
            continue
        path = str(entry.note.path)
        quote = verified_quote(entry.note)
        # The rest of a verified note is the expert's own text, which can
        # repeat something a command printed.
        citable.append(
            Source(quote, path)
            if quote
            else Source(entry.text, path, by_kodo=is_user_decision(entry.note))
        )
    return citable


def _judge(
    request: ReviewRequest,
    rules: GrantRules,
    facts: ReviewFacts,
    texts: Mapping[str, Source],
    answer: dict[str, object] | None,
) -> _Decision:
    """Check the expert's answer. A failed check turns it into ``ask``."""
    needed = tuple(check.grant for check in facts.grants)
    if answer is None or answer.get("verdict") not in list(ReviewVerdict):
        return _asked("The security expert gave no usable answer about this command.", needed)
    verdict = ReviewVerdict(str(answer["verdict"]))
    explanation = _text(answer.get("explanation")) or "The security expert gave no reason."

    if verdict is ReviewVerdict.DENY:
        return _Decision(verdict, explanation, safer_way=_text(answer.get("safer_way")))

    permission, problem = find_permission(answer.get("permission"), texts, _citable(facts.notes))
    if request.stage is ReviewStage.BEFORE_RUN:
        return _judge_before_run(request, verdict, explanation, permission, problem)

    checks, unusable = _check_grants(request, rules, answer.get("grants"))
    needed = tuple(check.grant for check in checks if check.possible) or needed
    if verdict is ReviewVerdict.ASK:
        return _Decision(verdict, explanation, grants=needed)

    refused = [check for check in checks if not check.possible]
    if unusable or refused:
        reason = refused[0].reason if refused else "One of its grants cannot be read."
        return _asked(
            f"The security expert proposed something Kōdo does not grant. {reason}", needed
        )
    wanted = [check.grant for check in checks if not check.expert_may]
    if wanted and permission is None:
        return _asked(
            _join(
                explanation,
                f"The command needs to {join_words(map(describe_grant, wanted))}, which only the "
                "user can allow.",
                problem,
            ),
            needed,
        )
    return _Decision(
        verdict,
        explanation,
        grants=tuple(check.grant for check in checks),
        permission=permission,
    )


def _judge_before_run(
    request: ReviewRequest,
    verdict: ReviewVerdict,
    explanation: str,
    permission: Permission | None,
    problem: str,
) -> _Decision:
    unconfined = request.screening is ScreeningClass.REVIEW_FIRST_USER_ONLY
    grants: tuple[Grant, ...] = (Grant(GrantKind.UNCONFINED),) if unconfined else ()
    if verdict is ReviewVerdict.ASK:
        return _Decision(verdict, explanation, grants=grants)
    if len(request.command) > COMMAND_MAX_CHARS:
        return _asked("The command is too long for the security expert to see all of it.", grants)
    if unconfined and permission is None:
        return _asked(
            _join(
                explanation,
                "A sandbox does not contain what this command does, so only the user can allow it.",
                problem,
            ),
            grants,
        )
    if not unconfined:
        grants = git_config_grants(request)
    return _Decision(verdict, explanation, grants=grants, permission=permission)


def _check_grants(
    request: ReviewRequest, rules: GrantRules, raw: object
) -> tuple[list[GrantCheck], bool]:
    """Check every returned grant; the flag says that one could not be read."""
    checks: dict[Grant, GrantCheck] = {}
    unusable = not isinstance(raw, list) and bool(raw)
    for item in raw if isinstance(raw, list) else []:
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind not in list(GrantKind):
            unusable = True
            continue
        checked = rules.check(Grant(GrantKind(kind), str(item.get("target") or "")))
        # The rerun keeps what the last run had.
        if checked.grant not in request.grants:
            checks[checked.grant] = checked
    return list(checks.values()), unusable


def _asked(reason: str, needed: tuple[Grant, ...]) -> _Decision:
    return _Decision(ReviewVerdict.ASK, reason, grants=needed)


def _denied_for_want_of_user(decision: _Decision) -> _Decision:
    """An ``ask`` in Autonomous mode, where nobody can be asked (§8)."""
    needs = (
        f"The command needs to {join_words(map(describe_grant, decision.grants))}."
        if decision.grants and "The command needs to" not in decision.explanation
        else ""
    )
    return replace(
        decision,
        verdict=ReviewVerdict.DENY,
        explanation=_join(
            decision.explanation,
            needs,
            "In Autonomous mode nobody can be asked for permission.",
            _HOW_TO_PERMIT,
        ),
    )


def _handed_to_user(decision: _Decision, needed: tuple[Grant, ...]) -> _Decision:
    """The third denial in a row in an interactive session (§6.5)."""
    advice = f"Its advice: {decision.safer_way}" if decision.safer_way else ""
    return _asked(
        _join(
            "The security expert denied this command, the third denial in a row.",
            decision.explanation,
            advice,
        ),
        needed,
    )


def _grants_for_flow(request: ReviewRequest, decision: _Decision) -> tuple[Grant, ...]:
    if decision.verdict is ReviewVerdict.ALLOW:
        return decision.grants
    if decision.verdict is ReviewVerdict.DENY or request.stage is ReviewStage.BEFORE_RUN:
        return ()
    # The prompt offers a run without the sandbox as a choice of its own.
    return tuple(grant for grant in decision.grants if grant.kind is not GrantKind.UNCONFINED)


# ----------------------------------------------------------------------
# Texts
# ----------------------------------------------------------------------


def _command_key(request: ReviewRequest) -> tuple[str, str]:
    return " ".join(request.command.split()), request.cwd


def _text(raw: object) -> str:
    return clip(" ".join(str(raw or "").split()), _EXPLANATION_MAX_CHARS)


def _join(*sentences: str) -> str:
    return " ".join(sentence.strip() for sentence in sentences if sentence.strip())


def _blocked_payload(entry: BlockedAction) -> dict[str, object]:
    return {
        "source": str(entry.source),
        "operation": str(entry.operation),
        "target": entry.target,
        "program": entry.program,
    }


def _read_policy(working_dir: str) -> ReadPolicy:
    """The expert reads scripts and its own notes, and nothing on the sensitive list."""
    listed = sensitive_paths(Path.home())
    own_notes = (
        (resolve_path(str(kodo_security_notes_dir(Path(working_dir)))),) if working_dir else ()
    )
    return ReadPolicy(
        refused=tuple(dict.fromkeys(resolve_path(path) for path in listed)), permitted=own_notes
    )


def _command_for_note(command: str) -> str:
    line = _SECRET_RE.sub(r"\1***", " ".join(command.split())).replace("`", "'")
    return clip_target(
        line if len(line) <= _NOTE_COMMAND_MAX_CHARS else line[:_NOTE_COMMAND_MAX_CHARS] + "…"
    )


def _command_keywords(command: str) -> list[str]:
    """The programs and scripts a later review can look for."""
    words = [Path(word.strip("'\"")).name for word in command.split()]
    names = [word for word in words if re.fullmatch(r"[A-Za-z][\w.+-]{0,39}", word)]
    return [*dict.fromkeys(names)][:8] or ["command"]


def _answer_text(request: ReviewRequest, answer: ScreeningAnswer, command: str) -> str:
    """The note about an answer, in fixed wording (§7)."""
    if answer is ScreeningAnswer.ALLOW_UNCONFINED:
        goal = describe_grant(Grant(GrantKind.UNCONFINED))
    elif request.stage is ReviewStage.BEFORE_RUN:
        goal = "run"
    else:
        grants = request.grants or (Grant(GrantKind.UNCONFINED),)
        goal = join_words(map(describe_grant, grants))
    day = f"{datetime.now():%Y-%m-%d}"
    if answer is ScreeningAnswer.DENY:
        return f"On {day} the user declined to let `{command}` {goal}."
    return f"On {day} the user allowed `{command}` to {goal}."
