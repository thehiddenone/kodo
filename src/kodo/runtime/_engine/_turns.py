"""Entry-agent runs and the generic agent turn (single LLM call + tool loop).

The two top-level top-level agents share one agent-agnostic main message history
(``_main_messages``); switching workflow mode only swaps the system prompt
and tool set, so the conversation continues seamlessly across a mode change.

``_run_agent_turn`` flushes the turn's message prefix (including the
spawning assistant message) to ``session.jsonl`` BEFORE dispatching *any*
tool call — see the flush note on that method. That means a crash (or a
client-visible side effect a tool triggers mid-dispatch, e.g. a
workspace-folder reload) always leaves a dangling ``tool_use`` on disk.
Cold-restart resume (:mod:`._resume`) only safely *re-dispatches* a dangling
call from its redispatch allow-list; any other dangling tool call is
reported back to the model as interrupted rather than re-executed, since
re-running an arbitrary tool (a shell command, a file write, ...) could
duplicate its side effects.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from kodo.agents import AgentLoadError
from kodo.common import Envelope
from kodo.llms import (
    LLMPlugin,
    LLMRouting,
    Message,
    ThinkingDelta,
    ThinkingSignature,
    TokenDelta,
    ToolCallArgDelta,
    ToolCallEvent,
    ToolCallLogger,
    ToolSpec,
    TurnEnd,
    UnrecoverableError,
    default_cache_breakpoints,
)
from kodo.plan import PlanConflictError
from kodo.state import render_tool_call_markdown
from kodo.tools import ToolDispatcher, canonical_tool_call
from kodo.toolspecs import (
    ALL_TOOLS,
    READ_FILE,
    RUN_SUBAGENT,
    build_detail_rows,
    normalize_output,
    run_subagent_tool_name,
    tool_result_succeeded,
)
from kodo.transport import (
    EVT_AGENT_TOOL_CALL_DETAIL,
    EVT_AGENT_TOOL_CALL_PREP,
    EVT_LLM_TURN_START,
    EVT_TOOL_INCOMPLIANT,
    EVT_USER_ATTACHMENTS,
    EVT_USER_NOTES,
)

from .._agenttools import agent_tool_specs
from .._attachments import (
    MAX_ATTACHMENTS,
    AttachmentError,
    inject_attachments,
    inject_notes,
    load_attachment,
)
from .._checkpoints import CheckpointRef
from .._cyclic_thinking import CyclicThinkingDetector
from .._repeated_tool_calls import (
    _MIN_TOOL_CALL_REPEATS,
    RepeatedToolCallDetector,
    call_preview,
    round_signature,
)
from .._think_tag_guard import ThinkTagDetector
from ._checkpointing import _GUIDED_STATE_TOOLS
from ._proto import EngineHost
from ._shared import (
    _FALLBACK_AGENT_NAME,
    _SPECS_BY_NAME,
    StallDecision,
    TurnSignal,
)
from ._subagents import _DEFAULT_WEB_SEARCH_TIMEOUT_S

_log = logging.getLogger(__name__)


def _tool_failure_envelope(tool_name: str, exc: BaseException) -> str:
    """The ``tool_result`` content for a call that raised instead of returning.

    An ``{"error": …}`` object is the sanctioned failure envelope every tool
    handler already uses for an anticipated failure
    (``normalize_output`` treats it as compliant), so an *unanticipated* one
    reaches the agent through the exact same shape — nothing downstream, and
    nothing in any agent's prompt, needs a second notion of "the call failed".
    The wording names the three things the agent can actually do about it.
    """
    return json.dumps(
        {
            "error": (
                f"{tool_name} failed unexpectedly: {exc}. The call did not complete. "
                "Either retry with different arguments, work around it, or report "
                "the blocker."
            )
        }
    )


class TurnLoopMixin:
    """Drives top-level agent prompts and the shared LLM turn/tool loop."""

    # Declared so the `= None` writes below don't let mypy infer a bare-None
    # class attribute that conflicts with the EngineHost/_core declaration.
    _turn_halt_notice: str | None

    # ------------------------------------------------------------------
    # Top-level agent LLM loop
    # ------------------------------------------------------------------

    async def _run_top_agent(
        self: EngineHost,
        agent_name: str,
        text: str,
        attachments: list[str] | None = None,
        nudge_detail: dict[str, object] | None = None,
    ) -> None:
        """Drive one top-level agent for one user prompt.

        The single entry point for every top-level agent — which one is a
        registry lookup on the session's selection (``_top_agent_name``), never a
        branch here, so adding one needs no change to this method or its caller.

        Every top-level agent shares one agent-agnostic main message history
        (``_main_messages``) persisted to ``session.jsonl``; the only per-agent
        difference is the system prompt and tool set, so switching agents
        continues the same conversation. The seed user prompt is
        persisted immediately; the agent's own turns persist incrementally
        through :meth:`_run_agent_turn` (the spawning-tool prefix is flushed
        before any sub-agent dispatch so an interrupted sub-agent can resume).

        Prompt attachments are resolved here: each source file is read and
        copied into the session, then *manifested* as an ``<ATTACHMENT>`` tag
        appended after the user's prompt in the in-memory user message (the LLM
        fetches content on demand via the ``read_attachment`` tool), while
        ``session.jsonl`` persists only the clean prompt plus links to the
        stored copies — see :meth:`_store_attachments`. The headers of notes
        that fit the prompt follow the same split when the user chose that
        setting (``notes.delivery: match_prompt``, doc/NOTES.md §6.2): the block
        goes after the attachment tags for the model, and beside the clean
        prompt in the log.

        ``nudge_detail`` is set only when this call is the deferred half of a
        stuck-agent nudge (doc/STUCK_DETECTION.md,
        :meth:`~._watchdog.WatchdogMixin._schedule_top_agent_turn_alarm`): *text*
        is then the fixed continuation instruction, not something the user
        typed, so it persists with ``kind="nudge"`` instead of as an ordinary
        prompt bubble.
        """
        # Marks the *current* top-level agent turn so a stale background watcher
        # from an earlier turn (doc/STUCK_DETECTION.md) can tell it has been
        # superseded and no-op instead of alarming about a turn the user
        # already moved past.
        self._top_agent_turn_seq += 1
        # A halt belongs to the turn that raised it; never let one leak into the
        # next (``_report_turn_halt`` normally clears it, this is the backstop).
        self._turn_halt_notice = None

        await self._prompt_context.prepare(agent_name, continues_prompt=nudge_detail is not None)
        agent = self._registry.get(
            agent_name,
            self._session.effective_autonomous,
            context_blocks=self._prompt_context.blocks_for(agent_name),
        )
        plugin, model_id, routing = await self._resolve_plugin(agent.capability)
        # Remember the model that owns this main context, so a later model switch
        # can detect a shrink and compact with this model first.
        self._compactor.note_active_model(self._resolve_model_key(agent.capability))

        stored, errors = await self._store_attachments(attachments or [])
        for message in errors:
            await self._emitters.emit_error(message, recoverable=True)

        if text or stored:
            # Only the user's own words are matched, and only for an agent that
            # can open what it is pointed at.
            notes = (
                await self._session_notes.attach(text)
                if nudge_detail is None and READ_FILE.name in agent.tools
                else None
            )
            llm_text = inject_attachments(text, [(s["id"], s["name"]) for s in stored])
            if notes is not None:
                llm_text = inject_notes(llm_text, notes.block)
            self._main_messages = self._main_messages + [Message(role="user", content=llm_text)]
            self._transient.append_message(
                "user",
                text,
                top_agent=agent_name,
                attachments=[
                    {"id": s["id"], "name": s["name"], "stored": s["stored"]} for s in stored
                ],
                kind="nudge" if nudge_detail is not None else None,
                detail=nudge_detail,
                notes=notes.to_record() if notes is not None else None,
            )
            if nudge_detail is not None:
                reasons = nudge_detail.get("reasons")
                await self._emitters.emit_nudge(
                    str(nudge_detail.get("ui_text", "")),
                    [str(r) for r in reasons] if isinstance(reasons, list) else [],
                    str(nudge_detail.get("mode", "")),
                    str(nudge_detail.get("source", "stall")),
                )
                # This is the deferred half of a stuck-agent nudge landing
                # (doc/STUCK_DETECTION.md) — mark the streak now that the
                # nudge has actually been sent, so if *this* turn stalls too,
                # WatchdogMixin._on_stall ends it with a critical notice
                # instead of scheduling another alarm.
                self._stuck_streak = True
            # Always echo the authoritative stored set when the user staged
            # anything — even an empty set (every file failed validation) — so
            # the client retargets the optimistically-rendered chips to the
            # stored copies, or clears them.
            if attachments:
                await self._sink.send(
                    Envelope.make_event(
                        EVT_USER_ATTACHMENTS,
                        {
                            "attachments": [
                                {
                                    "name": s["name"],
                                    "path": self._transient.attachment_abs_path(s["stored"]),
                                }
                                for s in stored
                            ]
                        },
                    )
                )
            if notes is not None:
                await self._sink.send(Envelope.make_event(EVT_USER_NOTES, {"notes": notes.refs}))
        # After the prompt is in the log, so a reload shows them in this order.
        await self._prompt_context.emit_warnings()

        self._session.phase = "running"
        self._session.agent = agent_name
        await self._emitters.emit_state()
        await self._emitters.emit_agent_started(agent_name)

        dispatcher = self._make_dispatcher(agent_name, self._orch_session_id)
        stream_id = uuid.uuid4().hex
        self._main_messages, _ = await self._run_agent_turn(
            llm=plugin,
            routing=routing,
            model=model_id,
            system_prompt=agent.system_prompt,
            messages=self._main_messages,
            tools=agent_tool_specs(self._registry, agent),
            tool_dispatch=dispatcher.dispatch,
            stream_id=stream_id,
            agent_name=agent_name,
            stop_after_tools=lambda: (
                dispatcher.stop_requested or self._turn_halt_notice is not None
            ),
            persist=self._persist_main_messages(agent_name),
            flush_before_dispatch=True,
            track_context=True,
            on_stall=self._make_stall_handler(
                agent_name=agent_name, routing=routing, is_top_agent_turn=True
            ),
            on_tool_calls=self._make_progress_handler(is_top_agent_turn=True),
            on_cyclic_thinking=self._make_cyclic_thinking_handler(
                agent_name=agent_name, routing=routing, is_top_agent_turn=True
            ),
            on_think_in_tool_call=self._make_think_in_tool_call_handler(
                agent_name=agent_name, is_top_agent_turn=True
            ),
            on_tool_call_cyclic=self._make_tool_call_cyclic_handler(
                agent_name=agent_name, routing=routing, is_top_agent_turn=True
            ),
            on_repeated_tool_calls=self._make_repeated_tool_call_handler(
                agent_name=agent_name, routing=routing, is_top_agent_turn=True
            ),
        )
        # Safety net for a final round that produced zero deltas of any kind
        # (e.g. an immediately empty response) — mirrors kodo-vsix's own
        # `stream_end` handler, which forcibly clears its "awaiting response"
        # spinner for the identical reason.
        self._session.awaiting_first_chunk = False
        await self._sink.send(Envelope.make_stream_end(stream_id))
        await self._emitters.emit_agent_finished(agent_name)
        await self._report_turn_halt()

        if self._session.phase != "done":
            self._session.phase = "awaiting_user"
        self._session.agent = None
        # This turn reached its end, so any subsession-crash recovery that led
        # into it did its job: re-arm the worker's one-shot backstop
        # (``WorkerMixin._enqueue_subsession_crash_report``) for the next,
        # unrelated failure. Cleared here rather than when the report is
        # queued, so a crash *while recovering from a crash* is not re-entered.
        self._subsession_crash_recovered = False
        await self._emitters.emit_state()
        # Agent Review's "open Agent Builder?" question, once its turn is over
        # (doc/AGENT_BUILDER.md §5.3); a no-op in every other session.
        self._agent_review.turn_ended()
        await self._compactor.maybe_auto_compact()

    async def _report_turn_halt(self: EngineHost) -> None:
        """Tell the user why a top-level turn ended early, if it did.

        Called once the agent loop has returned. When an engine-side operation
        set :attr:`_turn_halt_notice` mid-turn (no operation does today; the
        scaffold's wait for a lost window was the last), every loop's ``stop_after_tools``
        has already ended the turn after that tool round, with the agent's
        history well-formed — the tool returned a real result. What is left is
        the human: emit the notice as a persisted error card, so it is waiting
        in the outbox for the reconnecting window and replays after a reload,
        and clear the flag so the next turn starts clean. The session ends up
        ``awaiting_user`` like any finished turn; the user continues by simply
        writing again.
        """
        notice = self._turn_halt_notice
        if notice is None:
            return
        self._turn_halt_notice = None
        _log.warning("Top-level turn stopped early: %s", notice)
        await self._emitters.emit_error(notice, recoverable=True)

    async def _store_attachments(
        self: EngineHost, paths: list[str]
    ) -> tuple[list[dict[str, str]], list[str]]:
        """Validate, copy into the session, and link the prompt's attachments.

        Each source path is read + validated (text-only, per-file and combined
        size caps, at most :data:`MAX_ATTACHMENTS`) and, on success, copied into
        the session's ``attachments/`` directory. The original may have changed
        or vanished since the user staged it, so this server-side read is the
        authoritative gate; a rejected file is skipped and its reason returned
        as a user-facing error (the rest of the prompt still proceeds).

        Returns:
            tuple: ``(stored, errors)`` where each ``stored`` item is
            ``{"id", "name", "stored"}`` (``id`` is the freshly minted
            attachment ID, ``stored`` the session-relative link) and ``errors``
            is a list of human-readable rejection messages.
        """
        stored: list[dict[str, str]] = []
        errors: list[str] = []
        running_total = 0
        for path in paths:
            if len(stored) >= MAX_ATTACHMENTS:
                errors.append(
                    f"At most {MAX_ATTACHMENTS} files can be attached; the rest were skipped."
                )
                break
            try:
                loaded = load_attachment(path, running_total=running_total)
            except AttachmentError as exc:
                errors.append(str(exc))
                continue
            result = self._transient.store_attachment(loaded.name, loaded.content)
            if result is None:
                errors.append(f'Attached file "{loaded.name}" could not be saved and was skipped.')
                continue
            attachment_id, rel = result
            running_total += loaded.size
            stored.append({"id": attachment_id, "name": loaded.name, "stored": rel})
        return stored, errors

    def _persist_main_messages(self: EngineHost, top_agent: str) -> Callable[[list[Message]], None]:
        """Return a persist hook that appends main messages to ``session.jsonl``."""

        def _persist(batch: list[Message]) -> None:
            for msg in batch:
                self._transient.append_message(msg.role, msg.content, top_agent=top_agent)

        return _persist

    # ------------------------------------------------------------------
    # Generic agent turn (single LLM call + tool loop)
    # ------------------------------------------------------------------

    async def _run_agent_turn(
        self: EngineHost,
        llm: LLMPlugin,
        routing: LLMRouting,
        model: str,
        system_prompt: str,
        messages: list[Message],
        tools: list[ToolSpec],
        tool_dispatch: Callable[[str, dict[str, object], str, bool], Awaitable[str]],
        stream_id: str,
        agent_name: str = _FALLBACK_AGENT_NAME,
        stop_after_tools: Callable[[], bool] | None = None,
        persist: Callable[[list[Message]], None] | None = None,
        flush_before_dispatch: bool = False,
        track_context: bool = False,
        subsession_model_key: str | None = None,
        on_stall: Callable[[TurnSignal], Awaitable[StallDecision]] | None = None,
        on_tool_calls: Callable[[], None] | None = None,
        on_cyclic_thinking: Callable[[str], Awaitable[StallDecision]] | None = None,
        on_think_in_tool_call: Callable[[str], Awaitable[StallDecision]] | None = None,
        on_tool_call_cyclic: Callable[[str], Awaitable[StallDecision]] | None = None,
        on_repeated_tool_calls: Callable[[str], Awaitable[StallDecision]] | None = None,
    ) -> tuple[list[Message], list[Path]]:
        """Run one LLM turn with tool-use loop until the model stops calling tools.

        Args:
            llm: LLM plugin to use for this turn.
            model: Model identifier string passed to the plugin.
            system_prompt: The agent's system prompt.
            messages: Current message history.
            tools: Tool specs exposed to the model.
            tool_dispatch: Async function dispatching tool calls to handlers.
            stream_id: Stream identifier for token events.
            agent_name: Agent name used in usage records.
            stop_after_tools: When provided and returns ``True`` after a tool
                batch, the loop exits without calling the LLM again.
            persist: When provided, called with each batch of newly appended
                messages so they can be durably logged (main ``session.jsonl``
                or a subsession file). Messages already present on entry are
                assumed already persisted and never re-emitted. The turn always
                flushes after every tool-result batch, so a completed tool call
                is durable at each turn boundary.
            flush_before_dispatch: When ``True`` (the main top-level agent turn),
                also flush the not-yet-persisted prefix — including the assistant
                message carrying the ``tool_use`` — *before* dispatching any
                tool, so the persisted transcript is never behind an in-flight
                tool call. This makes the main turn resilient to a crash or a
                client-visible side effect (e.g. ``scaffold_new_project`` firing
                a workspace-folder reload) a tool triggers mid-dispatch; resume
                (:meth:`~._resume.ResumeMixin._resume_main_turn`) then
                re-dispatches a dangling spawn via the replay ledger and stubs
                any other dangling call as interrupted. Left ``False`` for
                sub-agent subsessions: their resume re-decides an interrupted
                leaf tool via the LLM, which requires the log to end at a clean
                turn boundary (a user ``tool_result``), so they must *not*
                flush a bare ``tool_use``. The added latency is negligible next
                to the LLM round-trip.
            track_context: When ``True`` (the shared main top-level agent turn), the
                measured prompt+output token total of each LLM call updates the
                live context gauge (the compactor's ``context_tokens``) and is
                pushed to the client. Sub-agent/titler turns leave it ``False``
                — only the main context counts toward the compaction threshold.
            subsession_model_key: When set (a sub-agent subsession turn — see
                ``_drive_subsession``), the same measured token total instead
                updates the compactor's *subsession* gauge
                (``note_subsession_context``), using this model's context
                window as the limit. Mutually exclusive with ``track_context``
                in practice: a turn is either the main context or a
                subsession's, never both.
            on_stall: Called whenever a round ends with no tool calls, right
                before the turn would otherwise end (doc/STUCK_DETECTION.md).
                Returning ``StallDecision(retry=True, message=...)`` appends
                that message and loops again instead of ending the turn;
                ``retry=False`` (or ``on_stall=None``) ends it exactly as
                before. This is the *only* seam stuck-detection has into the
                turn loop — everything else (settings, red-flag detection,
                the alarm gate, the worker queue) lives in the closure the
                caller builds (:meth:`~._watchdog.WatchdogMixin._make_stall_handler`),
                keeping this method itself agnostic of all of it.
            on_tool_calls: Called whenever a round ends *with* tool calls,
                right before they are dispatched — the counterpart to
                ``on_stall``'s no-tool-calls case. A real tool call is
                evidence the agent is progressing, regardless of whether the
                tool itself later succeeds or fails
                (:meth:`~._watchdog.WatchdogMixin._make_progress_handler`
                uses this to clear the top-level agent stuck streak).
            on_cyclic_thinking: When provided, every streamed ``ThinkingDelta``
                is fed to a fresh :class:`~.._cyclic_thinking.CyclicThinkingDetector`
                for this round; the instant it flags a repetition loop, the
                stream is cancelled early (:meth:`~kodo.llms.LLMPlugin.cancel`)
                and this callback is awaited with the thinking text
                accumulated so far, in place of ``on_stall`` (never both —
                see doc/STUCK_DETECTION.md §2.7). Its
                ``StallDecision`` is honored exactly like ``on_stall``'s.
            on_think_in_tool_call: Every streamed ``ToolCallArgDelta`` is fed
                to a fresh :class:`~.._think_tag_guard.ThinkTagDetector` for
                this round; the instant a literal ``<think>`` tag appears
                inside the accumulated tool-call-argument text, the stream is
                cancelled early and this callback is awaited with the tool
                name, in place of ``on_stall``/``on_cyclic_thinking``
                (doc/STUCK_DETECTION.md §2.9). Checked *before*
                ``on_tool_call_cyclic`` on every fragment — a stray thinking
                tag takes priority over ordinary repetition.
            on_tool_call_cyclic: Every streamed ``ToolCallArgDelta`` is also
                fed to a second, independent
                :class:`~.._cyclic_thinking.CyclicThinkingDetector` instance
                for this round — built via
                :meth:`~.._cyclic_thinking.CyclicThinkingDetector.for_tool_call_arguments`,
                so it carries that stream's own calibration rather than the
                thinking-block one; the instant it flags a repetition loop
                inside the tool-call-argument text, the stream is cancelled
                early and this callback is awaited with the accumulated
                argument text, in place of ``on_stall``
                (doc/STUCK_DETECTION.md §2.10).

        Returns:
            tuple[list[Message], list[Path]]: Updated messages and (unused) files.
        """
        files_written: list[Path] = []
        # Keyed on the whole catalog, not just this agent's list: a
        # ``run_subagent_<name>`` call is canonicalized to ``run_subagent``
        # before the card is emitted, and that name is not in ``tools``.
        tool_desc = {t.name: t.user_description for t in ALL_TOOLS}
        tool_logger = ToolCallLogger(self._llm_logs_dir())
        persisted_upto = len(messages)

        def _flush() -> None:
            nonlocal persisted_upto
            if persist is not None and len(messages) > persisted_upto:
                persist(messages[persisted_upto:])
                persisted_upto = len(messages)

        def _mark_already_persisted() -> None:
            """Advance ``persisted_upto`` without calling ``persist()``.

            For a message a closure (e.g. ``WatchdogMixin._persist_nudge``)
            already wrote directly via its own kind-tagged
            ``TransientStore.append_message`` call — so the generic
            ``_flush()`` never re-persists it a second time, untagged.
            """
            nonlocal persisted_upto
            persisted_upto = len(messages)

        # Spans the whole turn, unlike the three per-round mid-stream detectors
        # built inside the loop below: a repeated tool call is by definition a
        # cross-round pattern (doc/STUCK_DETECTION.md §2.11). Left None when the
        # handler is None, which is what keeps on_tool_calls firing on every
        # tool round exactly as before whenever the feature is gated off.
        repeat_detector = RepeatedToolCallDetector() if on_repeated_tool_calls is not None else None

        while True:
            call_start_dt = datetime.now(tz=UTC)
            text_parts: list[str] = []
            thinking_parts: list[str] = []
            thinking_signature: str | None = None
            tool_calls: list[ToolCallEvent] = []
            turn_end: TurnEnd | None = None
            # Fresh per round -- a repetition loop is scoped to one thinking
            # block, never carried across rounds (doc/STUCK_DETECTION.md §2.7).
            cyclic_detector = CyclicThinkingDetector() if on_cyclic_thinking is not None else None
            cyclic_abort = False
            # Fresh per round, same reasoning -- a stray thinking tag or a
            # repetition loop inside tool-call arguments is scoped to the
            # calls this one round makes (doc/STUCK_DETECTION.md §2.9/§2.10).
            think_tag_detector = ThinkTagDetector() if on_think_in_tool_call is not None else None
            # The §2.10 profile, not the thinking-block one: same algorithm,
            # its own floors, because JSON tool arguments repeat for formatting
            # reasons a thinking block never does (_cyclic_thinking docstring).
            tool_call_cyclic_detector = (
                CyclicThinkingDetector.for_tool_call_arguments()
                if on_tool_call_cyclic is not None
                else None
            )
            think_tag_abort = False
            tool_call_cyclic_abort = False
            think_tag_tool_name = ""
            tool_call_arg_parts: list[str] = []

            # Set before the send (not after) so a reconnect racing this exact
            # instant already sees the true state if it reads `self._session`
            # via `to_dict()` — cleared by `EngineEmitters.handle_stream_event`
            # on the first real chunk, or by the `stream_end` sites below if
            # none ever arrives.
            self._session.awaiting_first_chunk = True
            await self._sink.send(
                Envelope.make_event(EVT_LLM_TURN_START, {"agent": agent_name, "model": model})
            )

            try:
                async for event in self._gateway.stream_query(
                    routing=routing,
                    plugin=llm,
                    sink=self._sink,
                    stream_id=stream_id,
                    model=model,
                    system=system_prompt,
                    messages=messages,
                    tools=tools,
                    cache_breakpoints=default_cache_breakpoints(messages),
                    **self._thinking_kwargs(routing),
                    **self._sampling_kwargs(routing),
                ):
                    await self._emitters.handle_stream_event(event, stream_id)
                    if isinstance(event, TokenDelta):
                        text_parts.append(event.text)
                    elif isinstance(event, ThinkingDelta):
                        thinking_parts.append(event.text)
                        if cyclic_detector is not None and cyclic_detector.feed(event.text):
                            # Abort right here rather than waiting out the
                            # provider's "within 1 second" cancel() grace
                            # period -- breaking this async-for triggers its
                            # implicit aclose(), which both providers' own
                            # try/finally cleanup already handles correctly.
                            cyclic_abort = True
                            await llm.cancel(stream_id)
                            break
                    elif isinstance(event, ThinkingSignature):
                        thinking_signature = event.signature
                    elif isinstance(event, ToolCallArgDelta):
                        think_tag_tool_name = event.tool_name or think_tag_tool_name
                        if think_tag_detector is not None and think_tag_detector.feed(event.text):
                            # A stray thinking tag takes priority over
                            # ordinary repetition -- checked, and aborted,
                            # before ever feeding the cyclic detector.
                            think_tag_abort = True
                            await llm.cancel(stream_id)
                            break
                        tool_call_arg_parts.append(event.text)
                        if tool_call_cyclic_detector is not None and tool_call_cyclic_detector.feed(
                            event.text
                        ):
                            tool_call_cyclic_abort = True
                            await llm.cancel(stream_id)
                            break
                    elif isinstance(event, ToolCallEvent):
                        tool_calls.append(event)
                    elif isinstance(event, TurnEnd):
                        turn_end = event
            except asyncio.CancelledError:
                # The user clicked Stop mid-stream (see ``stop``). Whatever
                # text/thinking/tool_use had arrived so far lives only in the
                # local accumulators above and would vanish silently when this
                # coroutine unwinds, so fold it into a real (possibly partial)
                # assistant message and persist it now — same durability a
                # normal turn boundary gets — before letting the cancellation
                # continue propagating. Only for the shared main-turn call
                # (``track_context``): a subsession must leave its log ending
                # on a clean tool_result boundary (see ``flush_before_dispatch``
                # note above), so it does not get a dangling partial reply.
                self._session.awaiting_first_chunk = False
                await self._sink.send(Envelope.make_stream_end(stream_id))
                if track_context:
                    partial = self._partial_assistant_message(
                        text_parts, thinking_parts, thinking_signature, tool_calls
                    )
                    if partial is not None:
                        messages = messages + [partial]
                        _flush()
                    self._main_messages = messages
                raise
            except Exception:
                self._session.awaiting_first_chunk = False
                await self._sink.send(Envelope.make_stream_end(stream_id))
                raise

            if turn_end is not None:
                self._emitters.add_cost(turn_end.usage.usd_cost)
                self._emitters.add_tokens_from_usage(turn_end.usage)
                call_end_dt = datetime.now(tz=UTC)
                duration_seconds = (call_end_dt - call_start_dt).total_seconds()
                await self._emitters.emit_usage(turn_end, model, duration_seconds, agent_name)
                if track_context:
                    usage = turn_end.usage
                    # The whole prompt that was sent (uncached input + both cache
                    # tiers) plus the output the model just appended ≈ what the
                    # next call will carry as context.
                    self._compactor.context_tokens = (
                        usage.input_tokens
                        + usage.cache_read_tokens
                        + usage.cache_write_tokens
                        + usage.output_tokens
                    )
                    await self._emitters.emit_context_stats()
                elif subsession_model_key is not None:
                    usage = turn_end.usage
                    self._compactor.note_subsession_context(
                        usage.input_tokens
                        + usage.cache_read_tokens
                        + usage.cache_write_tokens
                        + usage.output_tokens,
                        subsession_model_key,
                    )
                    await self._emitters.emit_context_stats()

            thinking_text = "".join(thinking_parts)

            if not tool_calls:
                turn_text = "".join(text_parts)
                if thinking_text:
                    messages = messages + [
                        Message(
                            role="assistant",
                            content=[
                                self._thinking_block(thinking_text, thinking_signature),
                                {"type": "text", "text": turn_text or "(no text)"},
                            ],
                        )
                    ]
                else:
                    messages = messages + [
                        Message(role="assistant", content=turn_text or "(no text)")
                    ]

                # Flush the round's own message now, before any on_stall
                # closure runs. A closure that returns a retry message (e.g.
                # WatchdogMixin._persist_nudge) already persists that message
                # itself, directly and kind-tagged, so it must be marked
                # already-durable below (_mark_already_persisted) rather than
                # flushed a second time, untagged, by this generic _flush().
                _flush()
                if track_context:
                    self._main_messages = messages

                # A cyclic-thinking abort routes to its own escalation
                # closure instead of on_stall/detect_red_flags -- the round
                # was deliberately cut short because a loop was already
                # found, so there is nothing useful left to (re-)detect from
                # the truncated, repeated text.
                decision: StallDecision | None
                if think_tag_abort and on_think_in_tool_call is not None:
                    decision = await on_think_in_tool_call(think_tag_tool_name or "unknown tool")
                elif tool_call_cyclic_abort and on_tool_call_cyclic is not None:
                    decision = await on_tool_call_cyclic("".join(tool_call_arg_parts))
                elif cyclic_abort and on_cyclic_thinking is not None:
                    decision = await on_cyclic_thinking(thinking_text)
                elif on_stall is not None:
                    signal = TurnSignal(
                        text=turn_text,
                        thinking_text=thinking_text,
                        stop_reason=turn_end.stop_reason if turn_end is not None else "end_turn",
                    )
                    decision = await on_stall(signal)
                else:
                    decision = None

                if decision is not None and decision.retry and decision.message is not None:
                    messages = messages + [decision.message]
                    _mark_already_persisted()
                    if track_context:
                        self._main_messages = messages
                    continue

                break

            assistant_content: list[dict[str, object]] = []
            if thinking_text:
                assistant_content.append(self._thinking_block(thinking_text, thinking_signature))
            if text_parts:
                assistant_content.append({"type": "text", "text": "".join(text_parts)})
            for tc in tool_calls:
                assistant_content.append(self._tool_use_block(tc))
            messages = messages + [Message(role="assistant", content=assistant_content)]

            # Main turn only: persist the assistant message BEFORE dispatching
            # ANY tool, not just a sub-agent spawn. A tool's side effects (a
            # shell command, a workspace-folder change that reloads the client,
            # ...) can land before its result comes back, so the durable record
            # must not lag behind dispatch. Subsessions skip this — see the
            # flush_before_dispatch note above.
            if flush_before_dispatch:
                _flush()
                # Keep the in-memory main history exactly in sync with what is
                # now durable, so a cancellation during dispatch below (the
                # user clicking Stop while a tool is running) leaves
                # ``_main_messages`` — not just session.jsonl — ending on
                # this tool_use, which is what ``_has_dangling_tool_use``
                # (called from ``stop`` right after) reads.
                if track_context:
                    self._main_messages = messages

            calls = [(tc.tool_use_id, tc.tool_name, tc.tool_input) for tc in tool_calls]
            # A salvaged (recovered) tool call forces a user confirmation in the
            # security gate outside autonomous mode — carry the flag through to
            # dispatch keyed by tool_use_id (see ToolDispatcher.__security_gate).
            recovered_ids = {tc.tool_use_id for tc in tool_calls if tc.recovered}
            tool_results = await self._dispatch_tool_calls(
                calls, tool_dispatch, tool_desc, tool_logger, agent_name, recovered_ids
            )
            messages = messages + [Message(role="user", content=tool_results)]

            # Persist the results too, so a durable transcript never trails a
            # completed tool call either.
            _flush()
            if track_context:
                self._main_messages = messages

            # Progress and loop detection both live *after* dispatch, because
            # both hinge on what the tools actually returned (§2.11). A round
            # whose calls AND results are byte-identical to the round before it
            # taught the model nothing, so it is not progress and must not clear
            # anyone's streak -- that reset is precisely what let a 1133-round
            # loop keep looking healthy to every other detector.
            repeats = (
                repeat_detector.feed(
                    round_signature(
                        [(n, i) for _id, n, i in calls], [r.get("content") for r in tool_results]
                    )
                )
                if repeat_detector is not None
                else 1
            )
            if on_tool_calls is not None and repeats == 1:
                on_tool_calls()

            if repeats >= _MIN_TOOL_CALL_REPEATS and on_repeated_tool_calls is not None:
                decision = await on_repeated_tool_calls(
                    call_preview([(tc.tool_name, tc.tool_input) for tc in tool_calls])
                )
                if decision.retry and decision.message is not None:
                    messages = messages + [decision.message]
                    _mark_already_persisted()
                    if track_context:
                        self._main_messages = messages
                    continue
                break

            if stop_after_tools is not None and stop_after_tools():
                break

        return messages, files_written

    @staticmethod
    def _thinking_block(thinking: str, signature: str | None) -> dict[str, object]:
        """Build a persisted ``thinking`` content block for an assistant message.

        ``signature`` is Anthropic's per-block signature, required for Claude to
        accept the block back in a later request; llama.cpp never supplies one,
        so the field is simply omitted (see ``_drop_unsigned_thinking`` in
        ``kodo.llms.anthropic._cache``, which strips signature-less thinking
        blocks before they reach a Claude call).
        """
        block: dict[str, object] = {"type": "thinking", "thinking": thinking}
        if signature is not None:
            block["signature"] = signature
        return block

    @staticmethod
    def _tool_use_block(tc: ToolCallEvent) -> dict[str, object]:
        """Build a persisted ``tool_use`` content block for an assistant message.

        ``thought_signature`` is Gemini's per-call signature, required for a
        later request to replay this call back verbatim (see
        :class:`~kodo.llms._interface.ToolCallEvent`'s docstring and
        ``kodo.llms.google._convert``, which reads it back off this same key).
        Every other plugin leaves it ``None``, so the field is simply omitted
        for them, same pattern as ``_thinking_block``'s ``signature``.
        """
        block: dict[str, object] = {
            "type": "tool_use",
            "id": tc.tool_use_id,
            "name": tc.tool_name,
            "input": tc.tool_input,
        }
        if tc.thought_signature is not None:
            block["thought_signature"] = tc.thought_signature
        return block

    def _partial_assistant_message(
        self: EngineHost,
        text_parts: list[str],
        thinking_parts: list[str],
        thinking_signature: str | None,
        tool_calls: list[ToolCallEvent],
    ) -> Message | None:
        """Build an assistant message from a stream cut short by Stop.

        Mirrors the normal end-of-turn construction (same method, just reached
        via ``CancelledError`` instead of a clean ``async for`` exit), so a
        turn interrupted mid-stream persists exactly what the client already
        rendered — no more, no less. Returns ``None`` if nothing had arrived
        yet (Stop raced the very start of the call), so the caller adds
        nothing rather than persisting an empty placeholder.
        """
        thinking_text = "".join(thinking_parts)
        text = "".join(text_parts)
        if not thinking_text and not text and not tool_calls:
            return None
        content: list[dict[str, object]] = []
        if thinking_text:
            content.append(self._thinking_block(thinking_text, thinking_signature))
        if text:
            content.append({"type": "text", "text": text})
        for tc in tool_calls:
            content.append(self._tool_use_block(tc))
        return Message(role="assistant", content=content)

    async def _dispatch_tool_calls(
        self: EngineHost,
        calls: list[tuple[str, str, dict[str, object]]],
        tool_dispatch: Callable[[str, dict[str, object], str, bool], Awaitable[str]],
        tool_desc: dict[str, str],
        tool_logger: ToolCallLogger,
        agent_name: str,
        recovered_ids: set[str] | None = None,
    ) -> list[dict[str, object]]:
        """Dispatch a batch of ``(tool_use_id, name, input)`` calls in order.

        Shared by the live turn loop and the crash-resume path (which replays
        the tool calls recorded in a persisted assistant message).

        ``recovered_ids`` names the tool_use ids that were *salvaged* from a
        malformed (plain-text) tool call; each is dispatched with
        ``recovered=True`` so the security gate forces a confirmation outside
        autonomous mode. The resume path never passes it (a persisted call is
        replayed as an ordinary call).

        This is also the **single** point where a per-sub-agent spawn call is
        folded back to its canonical form (:func:`~kodo.tools.canonical_tool_call`):
        a model calls ``run_subagent_<name>``, but everything downstream of this
        line — the tool-call card, the call logger, checkpoint prepare/commit,
        the security gate, result normalization, and the persisted detail rows —
        is keyed on the catalog's one ``run_subagent`` entry. Doing it here
        covers the live turn loop and crash-resume alike, since both funnel
        through this method.

        Every call is dispatched inside its own failure boundary: an unexpected
        exception out of *any* stage of one call (the pre-dispatch checkpoint
        baseline, the handler itself, the post-dispatch commit, the result
        normalization) becomes an ``{"error": …}`` ``tool_result`` for that one
        call, and the batch continues. The agent then gets to *deal* with the
        failure — retry differently, work around it, or escalate — which is the
        whole point: before this boundary existed, a single unhandled
        ``FileNotFoundError`` from the checkpoint commit tore down the entire
        turn, and inside a sub-agent that killed the subsession with no
        handback to its caller at all. Three exceptions deliberately still
        propagate: ``asyncio.CancelledError`` (a user Stop — it must unwind, and
        ``WorkflowEngine.stop`` closes out any open subsession itself),
        :class:`~kodo.llms.UnrecoverableError` (an LLM 401/4xx raised by a
        nested sub-agent turn, which the worker handles specially — revoking the
        vendor's API key — and must not see laundered into a tool result), and
        :class:`~kodo.plan.PlanConflictError` (a ``run_subagent`` call whose
        planner re-planned over an unfinished plan — doc/PLANNING.md §4: the
        session is ending, so turning it into a tool result the agent could
        "deal with" would defeat the whole rule).

        Returns:
            list[dict[str, object]]: ``tool_result`` content blocks, in order.
        """
        recovered_ids = recovered_ids or set()
        tool_results: list[dict[str, object]] = []
        for tool_use_id, raw_name, raw_input in calls:
            tool_name, tool_input = canonical_tool_call(raw_name, raw_input)
            if self._turn_halt_notice is not None:
                # An earlier call — in this batch, or in a sub-agent it spawned —
                # halted the turn (see ``_turn_halt_notice``): the editor window
                # is gone. ``stop_after_tools`` only fires once the batch is
                # done, so without this a ``run_command`` batched after a lost
                # ``scaffold_new_project`` would still run and park its
                # permission prompt where nobody can see it. Never dispatched,
                # so a stand-in result keeps the transcript well-formed.
                tool_results.append(
                    self._interrupted_tool_result(tool_use_id, tool_name, reason="halted")
                )
                continue
            try:
                content = await self._dispatch_one_tool_call(
                    tool_use_id,
                    tool_name,
                    tool_input,
                    tool_dispatch=tool_dispatch,
                    tool_desc=tool_desc,
                    tool_logger=tool_logger,
                    agent_name=agent_name,
                    recovered=tool_use_id in recovered_ids,
                )
            except (asyncio.CancelledError, UnrecoverableError, PlanConflictError):
                raise
            except Exception as exc:
                _log.exception(
                    "Tool call %s (%s) failed outside its handler for %s: %s",
                    tool_name,
                    tool_use_id,
                    agent_name,
                    exc,
                )
                content = _tool_failure_envelope(tool_name, exc)
                await self._emitters.emit_error(f"{tool_name} failed: {exc}", recoverable=True)
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": content,
                }
            )
        return tool_results

    async def _dispatch_one_tool_call(
        self: EngineHost,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, object],
        *,
        tool_dispatch: Callable[[str, dict[str, object], str, bool], Awaitable[str]],
        tool_desc: dict[str, str],
        tool_logger: ToolCallLogger,
        agent_name: str,
        recovered: bool,
    ) -> str:
        """Run one already-canonicalized tool call end to end; return its result text.

        Split out of :meth:`_dispatch_tool_calls` purely so that method can wrap
        a single call in one ``try`` without the loop body being the ``try``
        body — the failure boundary is per call, not per batch, so a later call
        in the same batch still runs after an earlier one blows up.

        The inner boundary here is the one that normally fires: it covers the
        pre-dispatch checkpoint baseline and the handler itself, and turns a
        failure into an error envelope *before* ``log_result`` and
        ``_finalize_tool_result`` run — so a crashed call still gets its entry
        in the per-call log and its detail card in the feed (an ``{"error": …}``
        object is a sanctioned, compliant result envelope, so this raises no
        spurious incompliance warning). ``_dispatch_tool_calls``'s own ``try``
        remains the last net, for a failure in the prep event, the commit, or
        the finalization itself.
        """
        # ask_user never gets the generic tool-call card: its handler fires
        # a prompt.question request (carrying this tool_use_id) that the
        # client renders as the interactive question panel instead.
        if tool_name != "ask_user":
            payload: dict[str, object] = {
                "tool_name": tool_name,
                "description": tool_desc.get(tool_name, ""),
                "tool_call_id": tool_use_id,
            }
            # run_command carries a mandatory timeout; web_search's is
            # optional (defaults to _DEFAULT_WEB_SEARCH_TIMEOUT_S when the
            # caller omits it — mirroring the clamp WebSearchTool applies
            # at dispatch time). Either way, surface it so the client can
            # render a progress bar that fills over the timeout window
            # while the call runs.
            if tool_name == "run_command":
                payload["timeout_seconds"] = tool_input.get("timeout")
            elif tool_name == "web_search":
                payload["timeout_seconds"] = (
                    tool_input.get("timeout") or _DEFAULT_WEB_SEARCH_TIMEOUT_S
                )
            await self._sink.send(Envelope.make_event(EVT_AGENT_TOOL_CALL_PREP, payload))
        tc_n = tool_logger.log_invocation(tool_name, tool_input)
        checkpoint: CheckpointRef | None = None
        try:
            # Snapshot the pre-mutation baseline of any root this tool is about
            # to write to, so the post-dispatch commit records the change as its
            # own checkpoint (see CheckpointCoordinator.prepare / .commit).
            ck_paths = await self._checkpoints.prepare(tool_name, tool_input)
            result_text = await tool_dispatch(tool_name, tool_input, tool_use_id, recovered)
        except (asyncio.CancelledError, UnrecoverableError, PlanConflictError):
            raise
        except Exception as exc:
            _log.exception(
                "Tool call %s (%s) failed for %s: %s", tool_name, tool_use_id, agent_name, exc
            )
            await self._emitters.emit_error(f"{tool_name} failed: {exc}", recoverable=True)
            result_text = _tool_failure_envelope(tool_name, exc)
        else:
            # Only a call that actually ran can have produced a checkpoint.
            checkpoint = await self._checkpoints.commit(tool_name, tool_input, ck_paths)
        tool_logger.log_result(tool_name, tc_n, result_text)
        return await self._finalize_tool_result(
            tool_use_id, tool_name, tool_input, result_text, checkpoint, agent_name
        )

    async def _finalize_tool_result(
        self: EngineHost,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, object],
        result_text: str,
        checkpoint: CheckpointRef | None = None,
        agent_name: str = _FALLBACK_AGENT_NAME,
    ) -> str:
        """Normalize a tool result to its schema; persist and surface its detail.

        Returns the JSON string handed back to the LLM as the ``tool_result``
        content. The engine owns the injected ``schema_compliance`` flag (added
        by :func:`~kodo.toolspecs.normalize_output`). The full input + output is
        persisted as a Markdown doc keyed by ``tool_use_id``, and the
        customer-visible projection is pushed to the client via
        :data:`EVT_AGENT_TOOL_CALL_DETAIL`; non-compliant output additionally
        emits :data:`EVT_TOOL_INCOMPLIANT` so the VSIX can warn the user.

        ``checkpoint`` (when a file-mutating tool produced a mirror commit) is
        surfaced two ways: its ``sha`` is injected into the LLM-visible result
        (declared as ``checkpoint_sha`` in each mutating tool's output schema),
        and the full ``{root, sha, parent}`` rides the detail event out-of-band
        so the WebView can render the undo / rollback controls. The same
        ``checkpoint`` also drives the coordinator's ``record_guided_revision``
        (a tracked document's ``new_revision`` jsonl entry), below, after the
        client has already seen this call's own detail event.

        ``tool_name`` is always the *canonical* name — a ``run_subagent_<name>``
        call was folded back to ``run_subagent`` by
        :meth:`_dispatch_tool_calls` before it got here — so the spec lookup and
        every projection built from it (name, external name, security label,
        detail rows) stay keyed on the catalog. The one exception is the
        schema used for compliance: ``RUN_SUBAGENT.output_schema`` is a bare,
        propertyless placeholder (the real shape varies per sub-agent), and
        :func:`~kodo.toolspecs.normalize_output` reports ``compliant=True``
        unconditionally against a schema with no declared properties or
        required fields — so validating a sub-agent's raw result against it
        would silently launder a genuine ``{schema_compliance: False}``
        (a sub-agent that never called ``return_result``, see
        ``_subagents.py``'s ``_drive_subsession`` fallback) into a compliant-
        looking, content-free result by the time it reaches the calling LLM,
        even though the same subsession's ``subsession_end`` marker correctly
        recorded it as ``failed``. The target sub-agent's own declared output
        schema — the exact one its ``run_subagent_<name>`` variant advertised
        to the caller (:meth:`~kodo.agents.AgentRegistry.run_subagent_specs`,
        review-block-merged when it has a critic) — is looked up and used for
        this one call instead, so the caller's compliance signal matches what
        actually happened.

        A tool with no matching spec (none today) passes through unchanged.
        """
        spec = _SPECS_BY_NAME.get(tool_name)
        if spec is None:
            return result_text
        try:
            raw: object = json.loads(result_text)
        except json.JSONDecodeError:
            raw = {"result": result_text}

        # A tool may smuggle a before/after diff out-of-band via an
        # undeclared "diff" key (see EditFileTool). Pop it BEFORE
        # normalize_output: it's never part of any output_schema, and leaving
        # it in would make every such call look non-compliant (extra
        # undeclared field) and leak file content into the LLM-visible result.
        diff_raw = raw.pop("diff", None) if isinstance(raw, dict) else None

        # Inject the checkpoint SHA into the result so the agent sees which
        # commit captured its change. checkpoint_sha is a declared (optional)
        # output_schema field, so normalize_output keeps it and compliance holds.
        if checkpoint is not None and isinstance(raw, dict):
            raw["checkpoint_sha"] = checkpoint.sha
            raw["checkpoint_root"] = checkpoint.root

        output_schema = spec.output_schema
        if tool_name == RUN_SUBAGENT.name:
            target = tool_input.get("name")
            if isinstance(target, str):
                variant_name = run_subagent_tool_name(target)
                try:
                    variants = self._registry.run_subagent_specs(agent_name)
                except AgentLoadError:
                    variants = []
                variant = next((s for s in variants if s.name == variant_name), None)
                if variant is not None:
                    output_schema = variant.output_schema

        output, compliant = normalize_output(output_schema, raw)
        content = json.dumps(output)

        markdown = render_tool_call_markdown(
            name=spec.name,
            external_name=spec.external_name,
            user_description=spec.user_description,
            security_label=spec.security_impact.label,
            compliant=compliant,
            tool_input=tool_input,
            output=output,
        )
        doc_path = self._transient.write_tool_call(tool_use_id, markdown)

        diff_detail: dict[str, object] | None = None
        if isinstance(diff_raw, dict):
            diff_detail = self._transient.write_diff_files(
                tool_use_id,
                label=str(diff_raw.get("label", "")),
                filename=str(diff_raw.get("filename", "")),
                old_content=str(diff_raw.get("old_content", "")),
                new_content=str(diff_raw.get("new_content", "")),
            )

        checkpoint_detail: dict[str, object] | None = None
        if checkpoint is not None:
            state = await self._checkpoints.mirrors.state_for(checkpoint.root)
            index = state.index_of(checkpoint.sha)
            checkpoint_detail = {
                "root": checkpoint.root,
                "sha": checkpoint.sha,
                "parent": checkpoint.parent,
                "index": index if index is not None else state.current_index,
                "undone": state.entries[index].undone if index is not None else False,
                "current_index": state.current_index,
            }

        # ask_user has no tool-call card to attach detail to — the client's
        # question panel freezes itself with the confirmed answers, and history
        # rebuild re-derives the frozen panel from the persisted call + result.
        if tool_name != "ask_user":
            await self._sink.send(
                Envelope.make_event(
                    EVT_AGENT_TOOL_CALL_DETAIL,
                    {
                        "tool_call_id": tool_use_id,
                        "file": str(doc_path) if doc_path is not None else None,
                        "rows": build_detail_rows(spec, tool_input, output),
                        "schema_compliance": compliant,
                        "success": tool_result_succeeded(output),
                        "diff": diff_detail,
                        "checkpoint": checkpoint_detail,
                    },
                )
            )
        # A new tool-call commit becomes the tip (its own index == current_index,
        # so its own RollbackBox stays hidden), but it advances current_index past
        # every *earlier* entry. Those earlier tool-call cards carry a now-stale
        # current_index from when they were the tip, so without this push their
        # "Rollback to this state" link would never appear. Broadcasting the full
        # state lets the webview refresh current_index on every card for the root.
        if checkpoint is not None:
            await self._checkpoints.push_state(
                checkpoint.root, await self._checkpoints.mirrors.state_for(checkpoint.root)
            )

        if not compliant:
            await self._sink.send(
                Envelope.make_event(
                    EVT_TOOL_INCOMPLIANT,
                    {
                        "tool_name": spec.name,
                        "external_name": spec.external_name,
                        "user_description": spec.user_description,
                    },
                )
            )

        if checkpoint is not None and tool_name in _GUIDED_STATE_TOOLS:
            await self._checkpoints.record_guided_revision(
                tool_name, tool_input, checkpoint, agent_name
            )

        return content

    # ------------------------------------------------------------------
    # ToolDispatcher factory
    # ------------------------------------------------------------------

    def _make_dispatcher(
        self: EngineHost,
        agent_name: str,
        session_id: str,
        deadline: float | None = None,
        findings_key: str = "",
    ) -> ToolDispatcher:
        """Build a per-run tool dispatcher for *agent_name*.

        ``mode`` is frozen for the whole prompt, mirroring
        ``session.effective_workflow_mode``. ``has_workspace``/``root_paths``
        are **not** snapshotted here — ``ToolContext`` reads them live from
        ``self._services`` (``_EngineServices.has_workspace``/``.root_paths``,
        backed by this same ``_has_workspace``/``_root_paths``) on every
        access, so a root bound mid-turn — by ``scaffold_new_project``,
        or a genuine ``workspace.folders`` push from the
        user editing the VS Code workspace directly — is visible to the very
        next tool call in the same turn, not just the next one.

        ``deadline`` is only ever passed for the ``web_search`` agent's
        silent tool-loop turn (see ``_run_silent_tool_loop_turn``); every
        other caller leaves it ``None`` (untimed).

        ``findings_key`` binds ``get_findings``' auto-scope for this run — the
        **work product** the enclosing author/critic round targets
        (doc/FINDINGS.md §3). Only ``_run_review_loop``'s spawns pass one;
        everything else leaves it empty, and the tool then answers with an
        empty list. The findings directory is injected alongside it because
        ``session_id`` here is the *subsession* id inside a sub-agent run, so no
        tool could derive the session's own store path for itself.
        """
        spec = self._registry.spec_for(agent_name)
        return ToolDispatcher(
            resolver=self._make_resolver(session_id),
            gate=self._gate,
            security=self._security,
            session=self._session,
            services=self._services,
            agent_name=agent_name,
            session_id=session_id,
            util_paths=self._util_paths(),
            output_schema=spec.output_schema if spec is not None else None,
            findings_dir=self._findings_dir(),
            findings_key=findings_key,
            plan_dir=self._plan_dir(),
            deadline=deadline,
        )
