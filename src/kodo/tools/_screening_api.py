"""What the screening flow and the engine say to each other (doc/COMMAND_SCREENING.md §3, §6).

The flow lives in this package; running a command confined, asking the security
expert, and telling the client about it are the engine's. The engine hands all
of that over as one object, :class:`CommandScreeningLike`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from kodo.common import ScreeningClass
from kodo.confine import ConfinedRequest, ConfinedResult, Grant

__all__ = [
    "CommandScreeningLike",
    "ReviewOutcome",
    "ReviewPart",
    "ReviewRequest",
    "ReviewStage",
    "ReviewVerdict",
    "ScreeningAnswer",
    "ScreeningStage",
]


class ReviewStage(StrEnum):
    """When the expert is asked."""

    BEFORE_RUN = "before_run"
    AFTER_RUN = "after_run"


class ReviewVerdict(StrEnum):
    """What the flow does next."""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class ScreeningStage(StrEnum):
    """What the client shows on the card while a call is screened."""

    REVIEW = "review"
    CONFINED_RUN = "confined_run"
    RERUN = "rerun"
    DONE = "done"


class ScreeningAnswer(StrEnum):
    """What the user answered at a screening prompt."""

    ALLOW = "allow"
    ALLOW_UNCONFINED = "allow_unconfined"
    DENY = "deny"


@dataclass(frozen=True)
class ReviewPart:
    """One elementary command that Kōdo would have asked about.

    Attributes:
        reason (str): Why Kōdo would have asked, in one sentence.
        category (str): Its danger category.
        rule_offer (tuple[str, str] | None): The "always allow" shape, if any.
        kind (str): ``"command"`` or ``"path"``, as on a permission part.
    """

    reason: str
    category: str
    rule_offer: tuple[str, str] | None = None
    kind: str = "command"


@dataclass(frozen=True)
class ReviewRequest:
    """Everything the flow knows when it asks for a review.

    Attributes:
        tool_call_id (str): The ``run_command`` call.
        agent_name (str): The agent that made it.
        command (str): The command line.
        cwd (str): Absolute working directory.
        intent (str): What the calling agent said the call is for.
        stage (ReviewStage): Before the first run, or after a confined run.
        screening (ScreeningClass): The class of the command (§3.1).
        parts (tuple[ReviewPart, ...]): Why Kōdo would have asked.
        workspace_roots (tuple[str, ...]): The session's roots.
        scratch_dirs (tuple[str, ...]): Temp folders and the scratch folder.
        result (ConfinedResult | None): The last confined run; ``None`` before
            the first.
        runs (int): How often the command already ran.
        grants (tuple[Grant, ...]): What the last run had on top of the policy.
    """

    tool_call_id: str
    agent_name: str
    command: str
    cwd: str
    intent: str
    stage: ReviewStage
    screening: ScreeningClass
    parts: tuple[ReviewPart, ...]
    workspace_roots: tuple[str, ...]
    scratch_dirs: tuple[str, ...]
    result: ConfinedResult | None = None
    runs: int = 0
    grants: tuple[Grant, ...] = ()


@dataclass(frozen=True)
class ReviewOutcome:
    """The answer to a :class:`ReviewRequest`, after every check in code.

    The engine has already turned ``ask`` into ``deny`` in Autonomous mode and
    counted denials, so the flow acts on the verdict as it is.

    Attributes:
        verdict (ReviewVerdict): What to do.
        explanation (str): One or two sentences, in the third person.
        safer_way (str): For ``deny``: what the agent should do differently;
            ``""`` when the engine denied the call by itself.
        grants (tuple[Grant, ...]): For ``allow`` after a run: what the rerun
            gets on top; empty means the result stands as it is. For ``ask``:
            what the user is asked for. An ``unconfined`` grant means the
            command runs without the sandbox.
        stop_trying (bool): The third denial in a row in Autonomous mode.
        repeated (bool): The same command was denied before, and nobody
            reviewed it again. The agent gets the same text each time.
    """

    verdict: ReviewVerdict
    explanation: str = ""
    safer_way: str = ""
    grants: tuple[Grant, ...] = ()
    stop_trying: bool = False
    repeated: bool = False


class CommandScreeningLike(Protocol):
    """The engine's half of command screening, for one session.

    The calls for one ``run_command`` come in this order: :meth:`begin`, any
    number of :meth:`review`, :meth:`run`, :meth:`before_unconfined_run` and
    :meth:`record_answer`, then :meth:`finish`, also when the call fails or is
    cancelled.
    """

    def reason_for(self, roots: Iterable[str]) -> str:
        """Why commands in a session with these roots cannot run confined.

        Args:
            roots (Iterable[str]): The workspace roots.

        Returns:
            str: ``""`` when they can.
        """
        ...

    async def begin(self, tool_call_id: str) -> None:
        """Note in the session's persisted state that this call is being screened."""
        ...

    async def review(self, request: ReviewRequest) -> ReviewOutcome:
        """Ask the security expert, and check the answer.

        A failed, late or malformed answer is an ``ask`` (or a ``deny`` in
        Autonomous mode), never an exception. A rejected API key and a
        cancellation do pass through.

        Args:
            request (ReviewRequest): What is known about the call.

        Returns:
            ReviewOutcome: What the flow does next.
        """
        ...

    async def run(self, tool_call_id: str, request: ConfinedRequest) -> ConfinedResult:
        """Run the command confined, once.

        Raises the persisted count of runs before the spawn, and tells the
        client that the command is running.

        Args:
            tool_call_id (str): The call.
            request (ConfinedRequest): What to run, with the grants so far.

        Returns:
            ConfinedResult: What came out.
        """
        ...

    async def before_unconfined_run(self, tool_call_id: str) -> None:
        """Count a run that the flow starts itself, without the sandbox."""
        ...

    async def record_answer(self, request: ReviewRequest, answer: ScreeningAnswer) -> None:
        """Keep what the user answered at a screening prompt, for later reviews (§7).

        Args:
            request (ReviewRequest): What the prompt was about, with the grants
                the prompt listed.
            answer (ScreeningAnswer): The user's answer.
        """
        ...

    async def finish(self, tool_call_id: str, *, denied: bool) -> None:
        """Clear the persisted record and the stage the client shows.

        Args:
            tool_call_id (str): The call.
            denied (bool): Whether a review denied it. A call that was not
                denied resets the count of denials in a row (§6.5).
        """
        ...
