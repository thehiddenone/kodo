"""Interrupted-turn handling: user Stop folding and cold-restart resume.

Every tool-calling main turn flushes its assistant ``tool_use`` to disk
before dispatch (see :mod:`._turns`), so an interrupted turn always leaves a
dangling assistant message. Cold-restart resume only safely *re-dispatches*
a dangling call from :data:`_RESUME_REDISPATCH_TOOLS` — or the single
dangling call, of any tool, that ``TransientStore.pending_security_alert``
or ``TransientStore.pending_edit_review`` proves was still waiting at the
security or edit-review gate and therefore never actually dispatched
(doc/SECURITY.md §7, WS_PROTOCOL.md §6.9). The call that
``TransientStore.screening_record`` names is never dispatched again, not even
when it waited at the security gate: the model is told whether the command ran
(doc/COMMAND_SCREENING.md §11). Any other dangling tool call is
reported back to the model as interrupted rather than re-executed, since
re-running an arbitrary tool (a shell command, a file write, ...) could
duplicate its side effects.
"""

from __future__ import annotations

import json
import logging
import uuid

from kodo.common import Envelope
from kodo.llms import Message, ToolCallLogger
from kodo.state import ScreeningRecord
from kodo.tools import canonical_tool_call
from kodo.toolspecs import ALL_TOOLS, RUN_SUBAGENT

from .._agenttools import agent_tool_specs
from ._proto import EngineHost

_log = logging.getLogger(__name__)

# Canonical form only: a persisted spawn is recorded under the per-sub-agent
# name the model used (``run_subagent_<name>``), and membership is tested after
# ``canonical_tool_call`` folds it back — see ``_resume_main_turn``.
_SUBAGENT_SPAWNING_TOOLS = frozenset({RUN_SUBAGENT.name})

# Dangling tool calls that cold-restart resume re-dispatches for real. The
# spawner is safe because its sub-agent replay ledger guarantees a
# completed subsession is never re-run. ``ask_user`` is safe because its only
# "side effect" is asking the present user: the whole question batch is
# re-driven from scratch (partial answers are never stored anywhere), which is
# the required crash behaviour for it.
_RESUME_REDISPATCH_TOOLS = _SUBAGENT_SPAWNING_TOOLS | {"ask_user"}

# Appended to session.jsonl (as a real, LLM-visible ``assistant`` message)
# whenever the user clicks Stop mid-turn — see ``stop``/``_persist_interrupted_turn``.
# This is the context-visible counterpart to the client-only, display-only
# ``<kodo_crit>`` callout the WebView renders for the human (SessionEntryView's
# ``interrupted`` case, tagged ``exclude_from_context`` and never sent here):
# that one tells the *user* what happened, this one tells the *model*.
_STOPPED_TURN_NOTICE = (
    "The ongoing session was interrupted by the user before this turn finished "
    "responding — anything above from this turn may be incomplete. I will not "
    "silently resume or retry it; I'll wait for the user's next message."
)


# Why a turn ended with open tool calls, by the ``reason`` of
# ``_interrupted_tool_result``; reads after "did not complete before".
_INTERRUPTION_CAUSES = {
    "restart": "the session was interrupted (server restart or window reload)",
    "stopped": "the user clicked Stop",
    "llm_error": "the model provider rejected a request, which ended the turn",
}


class ResumeMixin:
    """Folds Stops into the record and resumes interrupted turns on restart."""

    # Declared so the writes in _resume_main_turn don't let mypy infer a
    # narrower class attribute conflicting with the EngineHost/_core one.
    _replay_subsessions: list[dict[str, object]] | None
    _turn_halt_notice: str | None

    def _has_dangling_tool_use(self: EngineHost) -> bool:
        """True when the last persisted main message awaits tool results.

        Every tool-calling turn now flushes the assistant ``tool_use`` to disk
        before dispatch (not just sub-agent spawns), so an interrupted turn
        leaves that assistant message as the final persisted main message with
        no following ``tool_result``. That is the marker of a resumable turn:
        :meth:`_resume_main_turn` re-dispatches sub-agent spawns via the
        replay ledger, re-drives ``ask_user`` batches from scratch, and
        reports any other pending call back to the model as interrupted
        (never re-executing it — its side effects may already have landed).
        """
        if not self._main_messages:
            return False
        last = self._main_messages[-1]
        if last.role != "assistant" or not isinstance(last.content, list):
            return False
        return any(isinstance(b, dict) and b.get("type") == "tool_use" for b in last.content)

    def _persist_interrupted_turn(self: EngineHost, top_agent: str) -> None:
        """Fold a user-initiated Stop into ``session.jsonl`` instead of losing it.

        Called from :meth:`~._core.WorkflowEngine.stop` right after the worker
        task is cancelled. Cancellation can land in one of two places, and both
        are already durable by the time we get here:

        * mid tool-dispatch — the main turn always flushes the assistant's
          ``tool_use`` message to disk *before* dispatching any tool (see
          ``flush_before_dispatch`` on ``_run_agent_turn``), so
          :meth:`_has_dangling_tool_use` finds it and this synthesizes the
          missing ``tool_result`` for each pending call, exactly like
          :meth:`_resume_main_turn` does for a cold restart.
        * mid LLM stream — ``_run_agent_turn``'s own ``CancelledError``
          handler already turned whatever text/thinking/tool_use had arrived
          into a persisted (possibly partial) assistant message before
          re-raising, so there is nothing further to flush here.

        Either way this appends one more, LLM-visible ``assistant`` message
        telling the agent the previous turn was cut short — see
        :data:`_STOPPED_TURN_NOTICE`.

        Unlike cold-restart resume, a live Stop never re-dispatches anything
        — not even a call ``pending_security_alert``/``pending_edit_review``
        names — the same "I will not silently resume or retry it" rule
        applies to a call still sitting at the permission or edit-review
        gate, or a screened call that has not run yet. Any such marker is still
        cleared here so it cannot outlive the dangling call it pointed at
        (which this method is folding into an ordinary interrupted result) and
        linger, unmatched, into a future resume.
        """
        self._answer_open_tool_calls(top_agent, reason="stopped")

        notice = Message(role="assistant", content=_STOPPED_TURN_NOTICE)
        self._main_messages = self._main_messages + [notice]
        # kind="stopped_notice" keeps this out of the LLM wire format (only
        # role/content round-trip into _main_messages) but lets the history
        # projector replay it as the same red "interrupted" callout the live
        # client shows, instead of a fake user-typed chat bubble.
        self._transient.append_message(
            notice.role, notice.content, top_agent=top_agent, kind="stopped_notice"
        )

    def _answer_open_tool_calls(self: EngineHost, top_agent: str, reason: str) -> None:
        """Give every tool call the ended turn left open its interrupted result.

        A provider rejects a history in which a ``tool_use`` has no
        ``tool_result``, so without this the next prompt could not run. Does
        nothing when no call is open. The markers of a call that waited at a
        gate or was being screened are cleared with it.

        Args:
            top_agent: The top-level agent the turn belonged to.
            reason: Why the turn ended, as for :meth:`_interrupted_tool_result`.
        """
        if self._transient.pending_security_alert is not None:
            self._transient.update(pending_security_alert=None)
        if self._transient.pending_edit_review is not None:
            self._transient.update(pending_edit_review=None)
        screening = self._transient.screening_record
        if screening is not None:
            self._transient.update(screening_record=None)
        if self._has_dangling_tool_use():
            last = self._main_messages[-1]
            assert isinstance(last.content, list)
            tool_uses = [
                b for b in last.content if isinstance(b, dict) and b.get("type") == "tool_use"
            ]
            tool_results = [
                self._interrupted_tool_result(
                    str(b["id"]), str(b["name"]), reason=reason, screening=screening
                )
                for b in tool_uses
            ]
            results_msg = Message(role="user", content=tool_results)
            self._main_messages = self._main_messages + [results_msg]
            self._transient.append_message(
                results_msg.role, results_msg.content, top_agent=top_agent
            )

    def _last_top_agent(self: EngineHost) -> str:
        """Top-level agent that produced the last persisted main message.

        Read from the ``top_agent`` tag on the most recent message line in
        ``session.jsonl`` — *any* top-level agent may have been holding the
        floor when the run was interrupted, so resume must not assume one.
        Falls back to the registry's declared default only for legacy or
        untagged sessions.

        ``entry_agent`` is the pre-rename key, accepted as a fallback so a
        session written by an older build still resumes onto the right agent.
        """
        for line in reversed(self._transient.read_session_lines()):
            if "role" in line:
                ea = line.get("top_agent", line.get("entry_agent"))
                if isinstance(ea, str) and ea:
                    return self._registry.resolve_top_agent(ea)
                break
        return self._registry.default_top_agent()

    async def _resume_main_turn(self: EngineHost) -> None:
        """Resume a main turn interrupted mid tool-dispatch after a restart.

        Every tool-calling turn flushes its assistant ``tool_use`` to disk
        before dispatch, so any interrupted turn leaves a dangling assistant
        message. These cases are handled per pending call:

        * **Sub-agent spawns** (:data:`_SUBAGENT_SPAWNING_TOOLS`) are
          re-dispatched through the subsession replay ledger — a completed
          sub-session returns its stored result, the active one is rehydrated
          and driven to completion. Safe because the ledger never re-runs a
          finished sub-session.
        * **``ask_user``** is re-dispatched for real: the question batch is
          re-fired to the client from scratch. Anything the user had entered
          before the crash is deliberately not stored anywhere, so there is
          nothing to restore — they answer the whole batch again.
        * **The one call ``TransientStore.pending_security_alert`` names**, if
          any, is also re-dispatched for real: that marker proves the call
          was still waiting at the security gate — never handed to the tool —
          when the interruption happened, so re-dispatching it re-runs
          judgement fresh (picking up e.g. an "always allow" rule granted
          since) and, if still "ask", re-fires the exact same
          ``prompt.permission`` instead of a stub. See doc/SECURITY.md §7.
        * **The one call ``TransientStore.pending_edit_review`` names**, if
          any, is re-dispatched for real too, for the identical reason: the
          marker proves it was still waiting at the Edit Control review gate
          — never handed to the tool — so re-dispatching it recomputes the
          proposed content fresh off the current on-disk state and, if the
          gate would still fire, re-asks the same ``prompt.edit_review``
          instead of a stub. See WS_PROTOCOL.md §6.9.
        * **The one call ``TransientStore.screening_record`` names**, if any,
          is never re-dispatched, not even when ``pending_security_alert``
          names it too. The resume starts before the window has pushed its
          folders, so the command would be judged, and would run, without its
          workspace. The model is told whether the command ran, from the count
          in the record. See doc/COMMAND_SCREENING.md §11.
        * **Every other tool** (a shell command, a file write, ...) is *not*
          re-executed: its side effects may already have landed before the
          interruption, and there is no result ledger to dedupe against.
          Instead the model gets a synthesized ``interrupted`` result so the
          transcript stays well-formed and it can decide whether to retry.

        The top-level agent is recovered from the persisted ``top_agent`` tag, not
        assumed to be the Guide: any top-level agent can be holding the floor at
        crash time.
        """
        last = self._main_messages[-1]
        if not isinstance(last.content, list):
            return
        tool_uses = [b for b in last.content if isinstance(b, dict) and b.get("type") == "tool_use"]
        if not tool_uses:
            return

        # New top-level agent turn — see the matching note in _run_top_agent
        # (doc/STUCK_DETECTION.md).
        self._top_agent_turn_seq += 1
        self._turn_halt_notice = None

        # Claim all markers now, unconditionally: whether or not their id
        # turns up among tool_uses below (it always should), this resume pass
        # is the one deciding that call's fate, so no marker must
        # outlive it.
        alert_tool_call_id = self._transient.pending_security_alert
        if alert_tool_call_id is not None:
            self._transient.update(pending_security_alert=None)
        edit_review_tool_call_id = self._transient.pending_edit_review
        if edit_review_tool_call_id is not None:
            self._transient.update(pending_edit_review=None)
        screening = self._transient.screening_record
        if screening is not None:
            self._transient.update(screening_record=None)
        not_run_yet = {alert_tool_call_id, edit_review_tool_call_id}
        if screening is not None:
            not_run_yet.discard(screening.tool_call_id)

        top_agent = self._last_top_agent()
        ledger = self._build_replay_ledger()
        self._replay_subsessions = ledger
        _log.info(
            "Resuming interrupted main turn for %r: %d pending tool call(s), "
            "%d subsession(s) to replay",
            top_agent,
            len(tool_uses),
            len(ledger),
        )

        await self._prompt_context.prepare(top_agent)
        agent = self._registry.get(
            top_agent,
            self._session.effective_autonomous,
            context_blocks=self._prompt_context.blocks_for(top_agent),
        )
        plugin, model_id, routing = await self._resolve_plugin(agent.capability)
        self._compactor.note_active_model(self._resolve_model_key(agent.capability))
        dispatcher = self._make_dispatcher(top_agent, self._orch_session_id)
        tool_desc = {t.name: t.user_description for t in ALL_TOOLS}
        tool_logger = ToolCallLogger(self._llm_logs_dir())

        self._session.phase = "running"
        self._session.agent = top_agent
        await self._emitters.emit_state()
        await self._emitters.emit_agent_started(top_agent)

        # Preserve the model's original tool_use order: spawning calls and
        # ask_user are re-dispatched for real, all others get an interrupted
        # stand-in.
        tool_results: list[dict[str, object]] = []
        for b in tool_uses:
            tool_use_id = str(b["id"])
            tool_name = str(b["name"])
            raw_input = b.get("input")
            tool_input = raw_input if isinstance(raw_input, dict) else {}
            # A persisted spawn is recorded under the name the model used
            # (``run_subagent_<name>``), so test membership against its canonical
            # form — ``_dispatch_tool_calls`` canonicalizes again on the way in.
            canonical_name, _ = canonical_tool_call(tool_name, tool_input)
            if canonical_name in _RESUME_REDISPATCH_TOOLS or tool_use_id in not_run_yet:
                spawned = await self._dispatch_tool_calls(
                    [(tool_use_id, tool_name, tool_input)],
                    dispatcher.dispatch,
                    tool_desc,
                    tool_logger,
                    top_agent,
                )
                tool_results.extend(spawned)
            else:
                tool_results.append(
                    self._interrupted_tool_result(tool_use_id, tool_name, screening=screening)
                )
        self._replay_subsessions = None
        results_msg = Message(role="user", content=tool_results)
        self._main_messages = self._main_messages + [results_msg]
        self._transient.append_message(results_msg.role, results_msg.content, top_agent=top_agent)
        await self._prompt_context.emit_warnings()

        stream_id = uuid.uuid4().hex
        # A re-dispatched call (e.g. a replayed spawn whose sub-agent lost the
        # window in ``scaffold_new_project``) may already have halted the turn.
        # ``stop_after_tools`` is only consulted *after* a tool round, so the
        # loop below would still make one more LLM call — and run whatever
        # tools it asked for — with nobody watching. Skip it outright instead.
        if self._turn_halt_notice is None:
            self._main_messages, _ = await self._run_agent_turn(
                llm=plugin,
                routing=routing,
                model=model_id,
                system_prompt=agent.system_prompt,
                messages=self._main_messages,
                tools=agent_tool_specs(self._registry, agent),
                tool_dispatch=dispatcher.dispatch,
                stream_id=stream_id,
                agent_name=top_agent,
                stop_after_tools=lambda: (
                    dispatcher.stop_requested or self._turn_halt_notice is not None
                ),
                persist=self._persist_main_messages(top_agent),
                flush_before_dispatch=True,
                track_context=True,
                on_stall=self._make_stall_handler(
                    agent_name=top_agent, routing=routing, is_top_agent_turn=True
                ),
                on_tool_calls=self._make_progress_handler(is_top_agent_turn=True),
                on_cyclic_thinking=self._make_cyclic_thinking_handler(
                    agent_name=top_agent, routing=routing, is_top_agent_turn=True
                ),
                on_think_in_tool_call=self._make_think_in_tool_call_handler(
                    agent_name=top_agent, is_top_agent_turn=True
                ),
                on_tool_call_cyclic=self._make_tool_call_cyclic_handler(
                    agent_name=top_agent, routing=routing, is_top_agent_turn=True
                ),
                on_repeated_tool_calls=self._make_repeated_tool_call_handler(
                    agent_name=top_agent, routing=routing, is_top_agent_turn=True
                ),
            )
        # Safety net for a final round with zero deltas — see the matching
        # comment in ``_turns.py``'s entry-turn caller.
        self._session.awaiting_first_chunk = False
        await self._sink.send(Envelope.make_stream_end(stream_id))
        await self._emitters.emit_agent_finished(top_agent)
        await self._report_turn_halt()
        if self._session.phase != "done":
            self._session.phase = "awaiting_user"
        self._session.agent = None
        await self._emitters.emit_state()
        # The question start() held back while this turn was left to resume.
        self._agent_review.turn_ended()
        await self._compactor.maybe_auto_compact()

    @staticmethod
    def _interrupted_tool_result(
        tool_use_id: str,
        tool_name: str,
        reason: str = "restart",
        screening: ScreeningRecord | None = None,
    ) -> dict[str, object]:
        """Stand-in ``tool_result`` for a non-spawn tool cut off mid-dispatch.

        Its side effects (a shell command, a file write, ...) may already have
        landed before the interruption and there is no result ledger to dedupe
        against, so it is never re-executed. The model instead sees an
        ``error`` envelope (rendered with a failure badge, and read back by
        :func:`tool_result_succeeded` as a failure) telling it the call did not
        complete and was not retried, so it can decide whether to re-issue it.

        Args:
            reason: ``"restart"`` for a cold crash-resume (see
                :meth:`_resume_main_turn`), ``"stopped"`` for a live
                user-initiated Stop (see :meth:`_persist_interrupted_turn`),
                ``"llm_error"`` for a turn the model provider's final refusal
                ended (see ``WorkerMixin._run_worker``), or
                ``"halted"`` for a call never dispatched because an earlier one
                halted the turn (see ``_turn_halt_notice``) — selects the
                wording of the cause only.
            screening: The claimed record of the screened call. When it names
                this call, the model is told whether the command ran
                (doc/COMMAND_SCREENING.md §11).
        """
        if reason == "halted":
            message = (
                f"The '{tool_name}' call was NOT run: the turn was stopped early (see "
                "the earlier tool result) before it was reached. Re-issue it once the "
                "user continues, if you still need it."
            )
        else:
            cause = _INTERRUPTION_CAUSES[reason]
            if screening is not None and screening.tool_call_id != tool_use_id:
                screening = None
            if screening is not None and screening.runs == 0:
                message = (
                    f"The '{tool_name}' call did NOT run: {cause} before the command was "
                    "started. Send it again if you still need it."
                )
            else:
                message = (
                    f"The '{tool_name}' call did not complete before {cause} and was "
                    "NOT re-executed to avoid duplicating side effects. Any changes it "
                    "may have started are reflected in the workspace; re-issue the "
                    "call if you still need it."
                )
            if screening is not None and screening.runs:
                times = "" if screening.runs == 1 else f" {screening.runs} times"
                last = "the last time " if screening.runs > 1 else ""
                message += (
                    f" The command had been started{times} before the interruption, {last}"
                    "without the sandbox."
                    if screening.unconfined
                    else f" The command ran{times} in the sandbox before the interruption."
                )
        payload = {"error": message}
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": json.dumps(payload),
        }

    def _build_replay_ledger(self: EngineHost) -> list[dict[str, object]]:
        """Build the ordered subsession replay ledger from ``session.jsonl`` markers.

        Considers only the markers after the last persisted assistant message
        (the in-flight spawning turn). Each ``subsession_start`` becomes a ledger
        entry; one paired with a ``subsession_end`` is ``completed`` (its stored
        result is reused), an unpaired start is the single active subsession.
        """
        lines = self._transient.read_session_lines()
        last_assistant = -1
        for i, ln in enumerate(lines):
            if ln.get("role") == "assistant":
                last_assistant = i
        markers = [
            ln
            for ln in lines[last_assistant + 1 :]
            if ln.get("type") in ("subsession_start", "subsession_end")
        ]
        ends = {str(m["subsession_id"]): m for m in markers if m.get("type") == "subsession_end"}
        ledger: list[dict[str, object]] = []
        for m in markers:
            if m.get("type") != "subsession_start":
                continue
            sid = str(m["subsession_id"])
            end = ends.get(sid)
            end_result = end.get("result") if end else None
            # Preserve the stored result faithfully — the standard
            # return_result dict shape is reused verbatim by
            # _replay_next_subsession; a bare list is an older marker shape
            # some callers still tolerate. An active, un-closed subsession
            # carries no reusable result.
            result: object
            if isinstance(end_result, dict):
                result = dict(end_result)
            elif isinstance(end_result, list):
                result = list(end_result)
            else:
                result = {}
            ledger.append(
                {
                    "subsession_id": sid,
                    "agent": m.get("agent"),
                    "completed": end is not None,
                    "result": result,
                }
            )
        return ledger
