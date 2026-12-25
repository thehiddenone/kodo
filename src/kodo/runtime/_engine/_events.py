"""Client event emitters — every engine-originated envelope in one place.

:class:`EngineEmitters` is a plain collaborator: it owns the outbound
``MessageSink`` traffic *and* the running cumulative USD cost (every LLM
call's cost is folded in through :meth:`add_cost`, visible and silent alike).
Cumulative input/output *token* totals are folded in the same way, through
:meth:`add_tokens_from_usage` — but unlike the USD figure, they are not kept
here: they live in :class:`~kodo.state.TransientStore` (``add_tokens``/
``cumulative_input_tokens``/``cumulative_output_tokens``) so they survive a
session resume instead of resetting to zero with every new engine instance.
The context-gauge payload is engine state owned by the
:class:`~._compaction.ContextCompactor`, so it is injected as a callable
rather than duplicated here.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from kodo.common import Envelope, MessageSink
from kodo.llms import (
    StreamEvent,
    ThinkingDelta,
    TokenDelta,
    ToolCallArgDelta,
    TurnEnd,
    Usage,
)
from kodo.state import TransientStore
from kodo.transport import (
    EVT_AGENT_CYCLIC_THINKING_CRITICAL,
    EVT_AGENT_FINISHED,
    EVT_AGENT_HANDOFF,
    EVT_AGENT_REVIEW,
    EVT_AGENT_STARTED,
    EVT_AGENT_STUCK_CRITICAL,
    EVT_AGENT_THINK_IN_TOOL_CALL_CRITICAL,
    EVT_AGENT_TOOL_CALL_CYCLIC_CRITICAL,
    EVT_AGENT_TOOL_CALL_IN_PROGRESS,
    EVT_CONTEXT_COMPACTING,
    EVT_CONTEXT_STATS,
    EVT_ERROR,
    EVT_NUDGE,
    EVT_PLAN_CONFLICT_CRITICAL,
    EVT_PLAN_STATE,
    EVT_REVIEW_FINDINGS,
    EVT_SECURITY_REVIEW,
    EVT_SECURITY_RULE_ADDED,
    EVT_SECURITY_SCREENING,
    EVT_SESSION_GREETING,
    EVT_SESSION_NAMING,
    EVT_SESSION_PARAMS,
    EVT_STATE,
    EVT_USAGE_UPDATE,
    EVT_WEB_SEARCH_NOTE,
)

from .._session import SessionState

_log = logging.getLogger(__name__)


class EngineEmitters:
    """Sends the engine's client-facing events and tracks cumulative cost.

    Args:
        sink: Sends outbound envelopes to the client.
        session: Live session state (read for ``session.state`` payloads and
            the agent-started/finished ``component`` field).
        context_stats: Returns the current ``context.stats`` payload — owned
            by the compactor, late-bound via this callable so the two
            collaborators need no mutual reference.
        transient: Append-only JSONL session store, used by every marker-
            persisting emitter (:meth:`_append_marker`) to durably record the
            event alongside the live push.
    """

    def __init__(
        self,
        sink: MessageSink,
        session: SessionState,
        context_stats: Callable[[], dict[str, object]],
        transient: TransientStore,
    ) -> None:
        self._sink = sink
        self._session = session
        self._context_stats = context_stats
        self._transient = transient
        self._cumulative_usd = 0.0

    def _append_marker(self, marker: dict[str, object]) -> None:
        """Persist *marker* to whichever container is currently active.

        The active subsession's own log if one is running, else the main
        session log — every marker-persisting emitter goes through this so a
        subsession's own events (its usage stats, an error mid-run, its
        agent stalling) land in its own log, never bleeding into the
        parent's. Mirrors :attr:`~kodo.state.TransientStore.active_subsession`
        as the single source of truth for "what's running right now" (set by
        ``SubagentMixin._open_subsession``/``_close_subsession``).
        """
        active = self._transient.active_subsession
        if active is not None:
            self._transient.append_subsession_marker(str(active["subsession_id"]), marker)
        else:
            self._transient.append_marker(marker)

    @property
    def cumulative_usd(self) -> float:
        """Running total of every LLM call's USD cost this session."""
        return self._cumulative_usd

    def add_cost(self, usd: float) -> None:
        """Fold one LLM call's cost into the running session total."""
        self._cumulative_usd += usd

    def add_tokens_from_usage(self, usage: Usage) -> None:
        """Fold one LLM call's token usage into the session's persisted
        running totals (:meth:`kodo.state.TransientStore.add_tokens`) —
        called alongside :meth:`add_cost` at every one of its call sites, so
        the two stay in lockstep. Unlike ``cumulative_usd``, these totals
        survive a resume: they live in ``transient.json``, not in this
        object's own memory.
        """
        self._transient.add_tokens(
            usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens,
            usage.input_tokens,
            usage.output_tokens,
        )

    async def handle_stream_event(self, event: StreamEvent, stream_id: str) -> None:
        """Forward a streaming LLM event to the client feed."""
        if isinstance(event, ThinkingDelta):
            self._session.awaiting_first_chunk = False
            await self._sink.send(Envelope.make_thinking_chunk(stream_id, event.text))
        elif isinstance(event, TokenDelta):
            self._session.awaiting_first_chunk = False
            await self._sink.send(Envelope.make_stream_chunk(stream_id, event.text))
        elif isinstance(event, ToolCallArgDelta):
            self._session.awaiting_first_chunk = False
            await self._sink.send(
                Envelope.make_toolgen_chunk(stream_id, event.tool_name, event.text)
            )

    async def emit_state(self) -> None:
        """Push the session state snapshot (plus the dependent context gauge)."""
        await self._sink.send(Envelope.make_event(EVT_STATE, self._session.to_dict()))
        # The header context gauge and its "Compact now" enablement both depend
        # on phase, so refresh them whenever state is pushed.
        await self.emit_context_stats()

    async def emit_context_stats(self) -> None:
        """Push the live context gauge (current/limit/percent + compactability)."""
        await self._sink.send(Envelope.make_event(EVT_CONTEXT_STATS, self._context_stats()))

    async def emit_context_compacting(self, active: bool) -> None:
        """Bracket a compaction run so the client shows a "Compacting…" banner."""
        await self._sink.send(Envelope.make_event(EVT_CONTEXT_COMPACTING, {"active": active}))

    async def emit_usage(
        self, turn_end: TurnEnd, model: str, duration_seconds: float, agent_name: str
    ) -> None:
        """Push a per-call usage record (tokens, model, running cost), and
        persist it as a ``usage`` marker.

        The marker lets :class:`~._history.HistoryProjector` replay the same
        "Kodo responded in..." row on reload, in its correct chronological
        position — previously this was a live-only event with no persisted
        equivalent, so the WebView had to reconstruct it by keeping whatever
        had accumulated in memory and splicing it in after a fresh history
        load, which is what let entries drift out of order across a reload.

        Also carries this one call's own ``usd_cost`` (as opposed to the
        running ``cumulative_usd``), ``stop_reason``, and the ``agent_name``
        that made the call — this used to be written to a separate,
        never-read-back ``agents/<agent>.jsonl`` audit log
        (:meth:`~kodo.state.TransientStore.write_agent_record`, now removed);
        folding it into this marker keeps everything visible in the feed in
        the one file (session or subsession) it actually belongs to.

        Args:
            turn_end (TurnEnd): The completed call's usage/stop-reason event.
            model (str): Model identifier used for this call.
            duration_seconds (float): Wall-clock duration of this call.
            agent_name (str): The agent that made this call (main top-level agent
                or sub-agent) — audit/display only.
        """
        payload = {
            "cumulative_usd": round(self._cumulative_usd, 6),
            "cumulative_input_tokens": self._transient.cumulative_input_tokens,
            "cumulative_input_tokens_uncached": self._transient.cumulative_input_tokens_uncached,
            "cumulative_output_tokens": self._transient.cumulative_output_tokens,
            "duration_seconds": round(duration_seconds, 3),
            "last_call_tokens": {
                "input": turn_end.usage.input_tokens,
                "output": turn_end.usage.output_tokens,
                "cache_write": turn_end.usage.cache_write_tokens,
                "cache_read": turn_end.usage.cache_read_tokens,
            },
            "model": model,
            "breakdown": {},
            "usd_cost": round(turn_end.usage.usd_cost, 6),
            "stop_reason": turn_end.stop_reason,
            "agent": agent_name,
        }
        self._append_marker({"type": "usage", **payload})
        await self._sink.send(Envelope.make_event(EVT_USAGE_UPDATE, payload))

    async def emit_session_naming(self, active: bool) -> None:
        """Tell the client whether the silent session-titler call is running.

        Drives a transient "Naming session …" indicator in the WebView so the
        titling round-trip (which streams nothing) does not look like a stall.
        """
        await self._sink.send(Envelope.make_event(EVT_SESSION_NAMING, {"active": active}))

    async def emit_web_search_note(self, tool_call_id: str, text: str) -> None:
        """Push one live narration note from the ``web_search`` agent's tool loop.

        Appended to the "Web Search is in progress" collapsible block
        (doc/WEB_SEARCH.md §6) as it runs; ``tool_call_id`` correlates it with
        the ``web_search`` call's ``agent.tool_call_prep`` card. Live-only —
        the durable copy is the sidecar file ``_run_web_search_agent`` writes
        via ``TransientStore.write_web_search_notes`` once the run ends.
        """
        await self._sink.send(
            Envelope.make_event(EVT_WEB_SEARCH_NOTE, {"tool_call_id": tool_call_id, "text": text})
        )

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        """Tell the client a tool call has cleared the security gate and is now
        actually running (doc/SECURITY.md §6). Sent from
        ``ToolDispatcher.dispatch`` right after ``__security_gate`` returns —
        allowed outright, or the user granted permission — and right before
        the tool handler runs, so the client's run_command timeout animation
        starts on real execution time instead of ticking through any judging
        round or permission wait that preceded it.
        """
        await self._sink.send(
            Envelope.make_event(EVT_AGENT_TOOL_CALL_IN_PROGRESS, {"tool_call_id": tool_call_id})
        )

    async def emit_security_screening(self, tool_call_id: str, stage: str) -> None:
        """Tell the client where a screened call is, and keep it in the state.

        Args:
            tool_call_id: The ``run_command`` call.
            stage: ``review``, ``confined_run``, ``rerun`` or ``done``.
        """
        payload: dict[str, object] = {"tool_call_id": tool_call_id, "stage": stage}
        self._session.screening_active = None if stage == "done" else payload
        await self._sink.send(Envelope.make_event(EVT_SECURITY_SCREENING, payload))

    async def emit_usage_totals(self) -> None:
        """Push the session's current running totals (cost + tokens) with no
        per-call token entry.

        With ``last_call_tokens`` set to ``None`` the client updates its
        running totals without appending a status entry to the feed. Two
        callers:

        - Every engine-driven *silent* call (compaction's summarization turn,
          the web-search agent's tool loop) — folds that invisible call's
          cost/tokens into the total right after :meth:`add_cost` /
          :meth:`add_tokens_from_usage` update it.
        - Once from ``_handle_session_hello`` (via
          ``WorkflowEngine.push_usage_totals``) on every ``hello``, new
          session or reconnect alike — the running totals are not part of the
          ``state`` snapshot (WS_PROTOCOL.md §5.1), so without this push a
          (re)connecting client would show stale or zeroed totals until the
          next real LLM call.
        """
        await self._sink.send(
            Envelope.make_event(
                EVT_USAGE_UPDATE,
                {
                    "cumulative_usd": round(self._cumulative_usd, 6),
                    "cumulative_input_tokens": self._transient.cumulative_input_tokens,
                    "cumulative_input_tokens_uncached": (
                        self._transient.cumulative_input_tokens_uncached
                    ),
                    "cumulative_output_tokens": self._transient.cumulative_output_tokens,
                    "duration_seconds": 0.0,
                    "last_call_tokens": None,
                    "model": "",
                    "breakdown": {},
                },
            )
        )

    async def emit_greeting(self, text: str) -> None:
        """Push a brand-new session's opening greeting, and persist it as a marker.

        The marker (``type: "greeting"``) lets :class:`~._history.HistoryProjector`
        replay the same greeting on reload, mirroring :meth:`emit_error`. It
        fires once, from a background task (:class:`~._greeting.SessionGreeter`)
        kicked off when a brand-new session is created — the titler's chat
        completion is almost never done by the time ``_handle_session_hello``
        reads back ``session.history`` moments later for that same request, so
        this live push (not the history replay) is how a freshly-connected
        client actually sees it the first time; the persisted marker only
        matters from the next reload onward. Because it is a bare marker (no
        ``role`` key), :meth:`~._history.HistoryProjector.load_main_messages`
        never reads it back into the live LLM context — the coding agent
        itself never sees its own greeting, only the user does.
        """
        self._append_marker({"type": "greeting", "text": text})
        await self._sink.send(Envelope.make_event(EVT_SESSION_GREETING, {"text": text}))

    async def emit_agent_review(self, text: str, record: dict[str, object]) -> None:
        """Push one agent review's Markdown, and persist it as an ``agent_review`` marker.

        Posted by :class:`~._agent_review.AgentReviewHandoff` when Agent Review
        calls ``report_agent_review`` (doc/AGENT_BUILDER.md §5.3). The marker
        also carries *record* — the review itself and the id of the Agent
        Builder question it leads to — so a resumed engine can ask that
        question again when the answer was never recorded. Like every marker it
        carries no ``role``, so the review never re-enters an LLM context.

        Args:
            text: The rendered review, callouts included.
            record: ``{agent, accept, concerns, summary, question_id}``.
        """
        self._append_marker({"type": "agent_review", "text": text, **record})
        await self._sink.send(Envelope.make_event(EVT_AGENT_REVIEW, {"text": text}))

    def record_agent_handoff(self, record: dict[str, object]) -> None:
        """Persist the user's answer to the Agent Builder question as an ``agent_handoff`` marker.

        Replays as the answered question panel, and tells a resumed engine the
        question was already asked.

        Args:
            record: ``{question_id, questions, answers, open}``.
        """
        self._append_marker({"type": "agent_handoff", **record})

    async def emit_agent_handoff(self, name: str, prompt: str) -> None:
        """Tell the client to open a new interactive session on *name* with *prompt*.

        Live only: the persisted ``agent_handoff`` marker is the record, and a
        replayed handoff would open the session a second time.
        """
        await self._sink.send(
            Envelope.make_event(EVT_AGENT_HANDOFF, {"name": name, "prompt": prompt})
        )

    async def emit_session_params(self, first: bool, changes: list[dict[str, object]]) -> None:
        """Push what changed in the session's parameters since the last prompt, and persist it.

        The change element shown right before a prompt
        (doc/SESSION_LLM_BINDING.md §4). Persisted as a ``session_params``
        marker so it replays in place on reload; a marker never reaches the
        LLM context.

        Args:
            first: Whether this is the session's first prompt ("Started on …").
            changes: The rows :func:`~kodo.runtime._session_params.diff_params` built.
        """
        payload: dict[str, object] = {"first": first, "changes": changes}
        self._append_marker({"type": "session_params", **payload})
        await self._sink.send(Envelope.make_event(EVT_SESSION_PARAMS, payload))

    async def emit_error(self, message: str, *, recoverable: bool) -> None:
        """Push a user-facing runtime error, and persist it as a marker.

        The marker (``type: "error"``) lets :class:`~._history.HistoryProjector`
        replay the same error card on reload — previously this was a live-only
        event, so an error surfaced right before the user reloaded the WebView
        vanished for good even though it aborted the turn.
        """
        self._append_marker(
            {
                "type": "error",
                "message": message,
                "recoverable": recoverable,
            }
        )
        await self._sink.send(
            Envelope.make_event(
                EVT_ERROR,
                {
                    "code": "runtime_error",
                    "message": message,
                    "recoverable": recoverable,
                },
            )
        )

    async def emit_security_rule_added(self, scope: str, executable: str, subcommand: str) -> None:
        """Push the user's own record of a just-granted "always allow" rule,
        and persist it as a marker.

        Fired by :meth:`WorkflowEngine.add_security_rule` /
        :meth:`~WorkflowEngine.add_security_path_rule` right after the rule is
        actually persisted (doc/SECURITY_RULES_PLAN.md §2.4/§2.7) — ``scope``
        is always ``"session"`` or ``"global"`` here (the caller already
        filtered out the unknown-scope no-op). The marker (``type:
        "security_rule_added"``) lets :class:`~._history.HistoryProjector`
        replay the same notice on reload, mirroring :meth:`emit_error`.
        """
        self._append_marker(
            {
                "type": "security_rule_added",
                "scope": scope,
                "executable": executable,
                "subcommand": subcommand,
            }
        )
        await self._sink.send(
            Envelope.make_event(
                EVT_SECURITY_RULE_ADDED,
                {"scope": scope, "executable": executable, "subcommand": subcommand},
            )
        )

    async def emit_security_review(self, payload: dict[str, object]) -> None:
        """Push one decision of the security expert, and persist it as a marker.

        The marker (``type: "security_review"``) replays as the same feed entry
        on reload, and holds the rules that ``security.add_rule`` can add
        later (doc/COMMAND_SCREENING.md §9).

        Args:
            payload: The fields of ``security.review`` without ``ts``.
        """
        entry = {**payload, "ts": datetime.now(tz=UTC).isoformat()}
        self._append_marker({"type": "security_review", **entry})
        await self._sink.send(Envelope.make_event(EVT_SECURITY_REVIEW, entry))

    async def emit_nudge(self, ui_text: str, reasons: list[str], mode: str, source: str) -> None:
        """Push the client-only rendering for a just-persisted :class:`~._shared.Nudge`.

        Fired right after any watchdog detector persists a nudge
        (doc/STUCK_DETECTION.md, ``WatchdogMixin._persist_nudge`` and
        ``_run_top_agent``'s deferred path) — the nudge's actual
        ``llm_text`` is a real LLM-facing turn the agent's next streamed
        response follows on from (or reads back, for the mid-stream
        sources), but the client never typed it and has no local echo, so
        this event (not the message content) is what the feed renders in its
        place. ``source`` lets the client distinguish an ordinary
        post-round nudge from a mid-stream one (cyclic-thinking,
        think-in-tool-call, tool-call-cyclic) that needs to also flush a live
        streaming buffer. No marker append here — persistence is via the
        ``kind="nudge"``-tagged message itself.
        """
        await self._sink.send(
            Envelope.make_event(
                EVT_NUDGE,
                {"ui_text": ui_text, "reasons": reasons, "mode": mode, "source": source},
            )
        )

    async def emit_agent_stuck_critical(self, message: str) -> None:
        """Push a client-only notice that the stuck-agent watchdog gave up, and persist it.

        Fired when a top-level agent turn stalls for the *second* consecutive
        time since its last real response (doc/STUCK_DETECTION.md,
        ``WatchdogMixin._persist_stuck_critical``) — the first stall already
        got one nudge, and stalling again right after means nudging is not
        working. Unlike the nudge (a real LLM-facing continuation turn), this
        ends the turn: persisted as a marker (``type: "agent_stuck_critical"``)
        so :class:`~._history.HistoryProjector` replays the same notice on
        reload, mirroring :meth:`emit_error`.
        """
        self._append_marker(
            {
                "type": "agent_stuck_critical",
                "message": message,
            }
        )
        await self._sink.send(Envelope.make_event(EVT_AGENT_STUCK_CRITICAL, {"message": message}))

    async def emit_cyclic_thinking_critical(self, message: str) -> None:
        """Push+persist a client-only notice that a second cyclic-thinking loop ended the turn.

        Fired when the top-level agent's thinking hits a *second* detected
        repetition loop since its last real response
        (doc/STUCK_DETECTION.md §2.7,
        ``WatchdogMixin._persist_cyclic_thinking_critical``) — mirrors
        :meth:`emit_agent_stuck_critical`'s shape (a marker so
        :class:`~._history.HistoryProjector` replays it on reload) but is a
        distinct event/marker type, since the root cause and message differ
        from the ordinary stuck-agent critical notice.
        """
        self._append_marker(
            {
                "type": "agent_cyclic_thinking_critical",
                "message": message,
            }
        )
        await self._sink.send(
            Envelope.make_event(EVT_AGENT_CYCLIC_THINKING_CRITICAL, {"message": message})
        )

    async def emit_think_in_tool_call_critical(self, message: str) -> None:
        """Push+persist a client-only notice that a second think-in-tool-call hit ended the turn.

        Fired when the top-level agent hits a *second* ``<think>``-in-tool-call
        detection since its last real response (doc/STUCK_DETECTION.md §2.9,
        ``WatchdogMixin._persist_think_in_tool_call_critical``) — same shape
        as :meth:`emit_agent_stuck_critical`/:meth:`emit_cyclic_thinking_critical`,
        its own distinct event/marker type since the root cause differs.
        """
        self._append_marker(
            {
                "type": "agent_think_in_tool_call_critical",
                "message": message,
            }
        )
        await self._sink.send(
            Envelope.make_event(EVT_AGENT_THINK_IN_TOOL_CALL_CRITICAL, {"message": message})
        )

    async def emit_tool_call_cyclic_critical(self, message: str) -> None:
        """Push+persist a client-only notice that a second tool-call-repetition hit ended the turn.

        Fired when the top-level agent hits a *second* tool-call-argument
        repetition loop since its last real response (doc/STUCK_DETECTION.md
        §2.10, ``WatchdogMixin._persist_tool_call_cyclic_critical``) — same
        shape as the other critical emitters above, its own distinct
        event/marker type since the root cause differs.
        """
        self._append_marker(
            {
                "type": "agent_tool_call_cyclic_critical",
                "message": message,
            }
        )
        await self._sink.send(
            Envelope.make_event(EVT_AGENT_TOOL_CALL_CYCLIC_CRITICAL, {"message": message})
        )

    async def emit_review_findings(
        self,
        *,
        work_product_id: str,
        agent: str,
        reviewer_name: str,
        iteration: int,
        max_rounds: int,
        paths: list[str],
        findings: list[dict[str, object]],
    ) -> None:
        """Push+persist the user's findings table for one review round.

        Fired after every round that could have changed a work product's
        backlog — each critic round, and each rejection at the user approval
        gate — so the user can read what is actually outstanding and watch it
        shrink, which no other event in the protocol tells them.

        **No LLM ever sees this.** That is structural, not a convention: the
        marker carries no ``role``, and the LLM-facing history is rebuilt only
        from lines that have one (``_resume.py``). The author reaches the same
        backlog through its own ``get_findings`` tool, a separate path with its
        own auto-scoping — deliberately, so what the user is shown and what the
        model is told can never be entangled.

        *findings* must already be ordered by
        :func:`kodo.findings.sort_for_display`; the client renders the list as
        given.

        Args:
            work_product_id: The reviewed set's id (``<project>/<agent>[/<resp>]``).
            agent: The **author** that owns the work product, not the reviewer.
            reviewer_name: The critic that just ran, or ``"user"`` when this
                round was a rejection at the approval gate.
            iteration: 1-based round number within the current loop.
            max_rounds: The loop's budget, so the counter reads "2 of 5".
            paths: The work product's member files.
            findings: The whole backlog — outstanding *and* fixed. Fixed ones
                are the record of what the loop has closed, which is what makes
                the table readable as progress rather than a snapshot.
        """
        payload: dict[str, object] = {
            "work_product_id": work_product_id,
            "agent": agent,
            "reviewer_name": reviewer_name,
            "iteration": iteration,
            "max_rounds": max_rounds,
            "paths": paths,
            "findings": findings,
        }
        self._append_marker({"type": "review_findings", **payload})
        await self._sink.send(Envelope.make_event(EVT_REVIEW_FINDINGS, payload))

    async def emit_plan_state(self, plan: dict[str, object], reason: str, issue: str = "") -> None:
        """Push+persist the user's plan widget for the session's current plan.

        Fired three times over a plan's life (doc/PLANNING.md §6): once when a
        ``planner: true`` sub-agent's result creates it, and then on every
        ``get_plan``/``plan_step_forward`` call. So the feed carries a running
        record of the plan as it advanced, not just its latest state — the same
        reason each review round leaves its own findings table behind.

        Unlike :meth:`emit_review_findings` the *information* here is not
        user-only; the **rendering** is. The model was handed the identical state
        as that tool call's JSON result, so the widget adds nothing to its
        context and the two can never disagree. The marker still carries no
        ``role``, so the widget itself is never rebuilt into any message history.

        Statuses are already derived server-side from the plan log
        (:func:`kodo.plan.derive_state`); the client renders the list as given and
        never recomputes one.

        Args:
            plan: A :class:`kodo.plan.PlanState` as a plain dict.
            reason: ``"created"`` / ``"read"`` / ``"step"`` / ``"abandoned"`` — what
                produced this view, so the widget can title itself. Never shown to
                a model.
            issue: A warning to render on the card, or ``""``. Set only on a
                creation whose planner reported tasks the engine could not use, so
                the shortfall appears on the very widget that is missing them
                rather than only in the agent's own result. Deliberately *not*
                part of :class:`kodo.plan.PlanState`: it describes the one event
                that created the plan, not the plan, and carrying it on the state
                would repeat it on every later read.
        """
        payload: dict[str, object] = {"reason": reason, "issue": issue, **plan}
        self._append_marker({"type": "plan_state", **payload})
        await self._sink.send(Envelope.make_event(EVT_PLAN_STATE, payload))

    async def emit_plan_conflict_critical(self, message: str) -> None:
        """Push+persist the notice that a re-plan against an unfinished plan ended the session.

        The one hard failure in the planning feature (doc/PLANNING.md §4): a
        ``planner: true`` sub-agent returned a plan while the live one still had
        tasks outstanding. Same marker-plus-event shape as the stuck-agent
        criticals, and rendered the same way — a red ``<kodo_crit>`` callout —
        but its own type, since the cause and the remedy are entirely different.

        Client-only, like every critical: the agent is never told, because by the
        time this fires the session is being stopped and there is no next round
        for it to read anything in.
        """
        self._append_marker({"type": "plan_conflict_critical", "message": message})
        await self._sink.send(Envelope.make_event(EVT_PLAN_CONFLICT_CRITICAL, {"message": message}))

    async def emit_agent_started(self, agent_name: str) -> None:
        """Announce that *agent_name* took the floor."""
        await self._sink.send(
            Envelope.make_event(
                EVT_AGENT_STARTED,
                {"agent": agent_name, "component": self._session.component},
            )
        )

    async def emit_agent_finished(self, agent_name: str) -> None:
        """Announce that *agent_name* handed the floor back."""
        await self._sink.send(
            Envelope.make_event(
                EVT_AGENT_FINISHED,
                {
                    "agent": agent_name,
                    "component": self._session.component,
                    "status": "ok",
                },
            )
        )
