"""The engine's half of command screening (doc/COMMAND_SCREENING.md §9 to §11).

:class:`CommandScreening` runs a command in the sandbox, passes the reviews on
to the security expert, tells the client where the call is, and keeps the record
that a restarted session needs. What happens in which order is decided in
:mod:`kodo.tools`, which reaches this class as ``CommandScreeningLike``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Protocol

from kodo.confine import ConfinedRequest, ConfinedResult
from kodo.state import ScreeningRecord, TransientStore
from kodo.tools import ReviewOutcome, ReviewRequest, ScreeningAnswer, ScreeningStage

from ._events import EngineEmitters

__all__ = ["CommandReviewer", "CommandScreening", "ConfinementLike"]

_log = logging.getLogger(__name__)


class CommandReviewer(Protocol):
    """Structural shape of the security expert."""

    async def review(self, request: ReviewRequest) -> ReviewOutcome:
        """Judge one call (``CommandScreeningLike.review``)."""
        ...

    async def record_answer(self, request: ReviewRequest, answer: ScreeningAnswer) -> None:
        """Keep the user's answer (``CommandScreeningLike.record_answer``)."""
        ...


class ConfinementLike(Protocol):
    """The part of :class:`kodo.confine.CommandConfinement` that is used here."""

    def reason_for(self, roots: Iterable[str]) -> str:
        """Why a session with these roots gets no confined runs, or ``""``."""
        ...

    async def run(
        self,
        request: ConfinedRequest,
        on_start: Callable[[], Awaitable[None]] | None = None,
    ) -> ConfinedResult:
        """Run one command confined; *on_start* is awaited just before the spawn."""
        ...


class CommandScreening:
    """Runs, reviews and reports the screened commands of one session.

    The session dispatches one tool call at a time, so there is at most one
    screened call, and the persisted record names it.
    """

    __confinement: ConfinementLike
    __reviewer: CommandReviewer
    __emitters: EngineEmitters
    __transient: TransientStore
    __on_passed: Callable[[], None]

    def __init__(
        self,
        *,
        confinement: ConfinementLike,
        reviewer: CommandReviewer,
        emitters: EngineEmitters,
        transient: TransientStore,
        on_passed: Callable[[], None] = lambda: None,
    ) -> None:
        """Bind the screening to one session's collaborators.

        Args:
            confinement (ConfinementLike): The sandbox; the server owns it.
            reviewer (CommandReviewer): The security expert of this session.
            emitters (EngineEmitters): Sends the events and keeps
                ``state.screening_active``.
            transient (TransientStore): Holds the record for a restart.
            on_passed (Callable[[], None]): Called when a screened call ended
                without a denial, which resets the count of denials in a row
                (§6.5).
        """
        self.__confinement = confinement
        self.__reviewer = reviewer
        self.__emitters = emitters
        self.__transient = transient
        self.__on_passed = on_passed

    def reason_for(self, roots: Iterable[str]) -> str:
        """Why commands in a session with these roots cannot run confined.

        Args:
            roots (Iterable[str]): The workspace roots.

        Returns:
            str: ``""`` when they can.
        """
        return self.__confinement.reason_for(roots)

    async def begin(self, tool_call_id: str) -> None:
        """Persist that this call is being screened and has not run.

        Args:
            tool_call_id (str): The call.
        """
        self.__transient.update(screening_record=ScreeningRecord(tool_call_id))

    async def review(self, request: ReviewRequest) -> ReviewOutcome:
        """Ask the security expert.

        Args:
            request (ReviewRequest): What is known about the call.

        Returns:
            ReviewOutcome: What the flow does next.
        """
        await self.__emitters.emit_security_screening(request.tool_call_id, ScreeningStage.REVIEW)
        return await self.__reviewer.review(request)

    async def run(self, tool_call_id: str, request: ConfinedRequest) -> ConfinedResult:
        """Run the command confined, once.

        Args:
            tool_call_id (str): The call.
            request (ConfinedRequest): What to run.

        Returns:
            ConfinedResult: What came out.
        """

        async def on_start() -> None:
            # Counted before the spawn: a crash during the run must not leave a
            # record that says the command never ran.
            runs = self.__count_run(tool_call_id, unconfined=False)
            stage = ScreeningStage.CONFINED_RUN if runs == 1 else ScreeningStage.RERUN
            await self.__emitters.emit_security_screening(tool_call_id, stage)
            await self.__emitters.notify_tool_call_in_progress(tool_call_id)

        return await self.__confinement.run(request, on_start)

    async def before_unconfined_run(self, tool_call_id: str) -> None:
        """Count a run that the flow starts itself, without the sandbox.

        Args:
            tool_call_id (str): The call.
        """
        self.__count_run(tool_call_id, unconfined=True)
        # There is no stage for this run, so the card must not go on saying
        # that the command is being checked. The order matters: the client
        # stops the clock on `done` and starts it on the second event.
        await self.__emitters.emit_security_screening(tool_call_id, ScreeningStage.DONE)
        await self.__emitters.notify_tool_call_in_progress(tool_call_id)

    async def record_answer(self, request: ReviewRequest, answer: ScreeningAnswer) -> None:
        """Have the user's answer kept for later reviews (§7).

        Args:
            request (ReviewRequest): What the prompt was about.
            answer (ScreeningAnswer): The user's answer.
        """
        try:
            await self.__reviewer.record_answer(request, answer)
        except Exception:
            # The user has answered; a note that cannot be written must not
            # turn that answer into a failed call.
            _log.exception("The user's answer about a screened command could not be kept")

    async def finish(self, tool_call_id: str, *, denied: bool) -> None:
        """Clear the record and the stage the client shows.

        Args:
            tool_call_id (str): The call.
            denied (bool): Whether the security review denied it.
        """
        task = asyncio.current_task()
        if task is None or not task.cancelling():
            self.__transient.update(screening_record=None)
            if not denied:
                self.__on_passed()
        # A cancelled call leaves its record: the server may be going down, and
        # the next one has to know whether the command ran. After a Stop the
        # engine clears it, as it does for a prompt that was open.
        await self.__emitters.emit_security_screening(tool_call_id, ScreeningStage.DONE)

    def __count_run(self, tool_call_id: str, *, unconfined: bool) -> int:
        record = self.__transient.screening_record
        if record is None or record.tool_call_id != tool_call_id:
            record = ScreeningRecord(tool_call_id)
        record = dataclasses.replace(record, runs=record.runs + 1, unconfined=unconfined)
        self.__transient.update(screening_record=record)
        return record.runs
