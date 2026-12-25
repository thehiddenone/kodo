"""Shared constants and helpers for the engine subpackage.

Only what more than one engine module (or an external test) needs lives
here: the well-known agent names, the tool-spec index, the project-directory
helpers, and the two small stuck-detection data shapes that both
:mod:`._turns` and :mod:`._watchdog` need — they live here rather than in
:mod:`._watchdog` itself because :mod:`._proto` (imported by every mixin,
including :mod:`._watchdog`) must also reference them in ``EngineHost``'s
protocol signatures, and :mod:`._proto` cannot import a mixin module without
risking a cycle. Constants owned by a single concern live in that concern's
module (e.g. titling limits in :mod:`._titling`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from kodo.agents import (
    COMPACTOR_AGENT,
    DEPSMGR_AGENT,
    SECURITY_EXPERT_AGENT,
    WEB_SEARCH_AGENT,
)
from kodo.llms import Message, ToolSpec
from kodo.toolspecs import ALL_TOOLS

# Last-resort agent name, for the two places that cannot ask the registry: the
# ``agent_name`` default on the generic turn/tool-result helpers (a default
# argument is evaluated at import time, and every real call site passes the name
# explicitly anyway), and nothing else. Which top-level agent is *actually* the
# fallback is the registry's answer — ``AgentRegistry.default_top_agent()`` —
# and every runtime path asks it rather than this constant.
#
# The per-mode constants that used to sit here (``_PROBLEM_SOLVER_AGENT_NAME``,
# ``_JUDGE_AGENT_NAME``) are gone: which agent backs which selection is data in
# the registry now, not a name the engine knows (doc/TOP_AGENT_PLAN.md §4.1).
_FALLBACK_AGENT_NAME = "kodo_guide"
# The four engine-driven sub-agents are named in ``kodo.agents`` (which also
# needs the set: they cannot be copied, and are exempt from a lint rule).
_COMPACTOR_AGENT_NAME = COMPACTOR_AGENT
# Dependency-management sub-agent behind the ``toolchain_deps`` tool. Spawned only
# through the tool's dedicated ungated service (``_run_dependency_manager``), so
# it is intentionally *not* in ``_DIRECT_ONLY_AGENTS`` (which would make
# ``_spawn_subagent`` short-circuit it) nor in any agent's ``subagents:`` list.
_DEPSMGR_AGENT_NAME = DEPSMGR_AGENT
# The agent behind the ``web_search`` tool (doc/WEB_SEARCH.md): drives its own
# discovery/read/synthesis loop via query_search_engine/read_webpage plus the
# pacing tools. Driven only through the tool's dedicated ungated service
# (``_run_web_search_agent``) as a *silent, multi-round tool-calling* turn —
# never as a subsession, since ``web_search`` is typically called from a
# sub-agent (the investigator) and subsessions do not nest.
_WEB_SEARCH_AGENT_NAME = WEB_SEARCH_AGENT

# Reviews a command that Kōdo would otherwise ask the user about
# (doc/COMMAND_SCREENING.md §6). Driven like the web-search agent, as a silent
# turn inside the ``run_command`` call that is under review (:mod:`._expert`).
_SECURITY_EXPERT_AGENT_NAME = SECURITY_EXPERT_AGENT

# Sub-agents that the engine drives directly and that must never be reachable
# through the ``run_subagent`` tool (the Guide/Problem Solver cannot
# invoke them).
_DIRECT_ONLY_AGENTS = frozenset(
    {_COMPACTOR_AGENT_NAME, _WEB_SEARCH_AGENT_NAME, _SECURITY_EXPERT_AGENT_NAME}
)

# Every tool spec keyed by name — used to normalize each tool's output against
# its declared schema and to project the customer-visible detail rows.
_SPECS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in ALL_TOOLS}


@dataclass(frozen=True)
class SilentLoopTexts:
    """What a silent tool loop tells its agent (``_run_silent_tool_loop_turn``).

    Attributes:
        keep_going: After a round in which the agent called no tool.
        last_round: Before the final round, in which only ``return_result``
            counts.
    """

    keep_going: str
    last_round: str


DEFAULT_SILENT_LOOP_TEXTS = SilentLoopTexts(
    keep_going="Go on with your task, or call return_result if you have what you need.",
    last_round="Time is up. Call return_result immediately. Do not call any other tool.",
)


@dataclass(frozen=True)
class TurnSignal:
    """What one no-tool-call turn produced — input to every red-flag detector
    (doc/STUCK_DETECTION.md, :mod:`._watchdog`).

    Attributes:
        text: The turn's visible text (``""`` when the model produced none —
            the same emptiness the ``"(no text)"`` sentinel in
            :meth:`~._turns.TurnLoopMixin._run_agent_turn` papers over).
        thinking_text: The turn's thinking block, if any (context only; no
            detector currently inspects it, but a future one may).
        stop_reason: The provider's stop reason for this call (``"end_turn"``,
            ``"max_tokens"``, …).
    """

    text: str
    thinking_text: str
    stop_reason: str


@dataclass(frozen=True)
class StallDecision:
    """What :meth:`~._watchdog.WatchdogMixin._make_stall_handler`'s closure
    decided for one stalled round.

    Attributes:
        retry: When ``True``, :meth:`~._turns.TurnLoopMixin._run_agent_turn`
            appends ``message`` and loops again instead of ending the turn.
        message: The nudge to append when ``retry`` is ``True``; ``None``
            otherwise.
    """

    retry: bool
    message: Message | None = None


@dataclass(frozen=True)
class RedFlag:
    """One matched stuck-agent red flag (:mod:`._watchdog`).

    Attributes:
        code: Short machine-readable id (persisted in the nudge's ``detail``).
        hint: One-sentence, user-facing description of what was observed —
            joined into the nudge's user-facing note, never sent to the LLM.
    """

    code: str
    hint: str


@dataclass(frozen=True)
class Nudge:
    """A course-correction sent mid-session: one message, two audiences
    (doc/STUCK_DETECTION.md §2.5).

    Every "keep going, but do X differently" moment the watchdog produces —
    an ordinary stall, a missing ``return_result``, a mid-stream thinking
    loop, or a mid-stream tool-call anomaly — is one of these. ``llm_text``
    is what actually gets persisted as the message content and fed back to
    the model (on this turn's retry and on any later resume); ``ui_text`` is
    client-only, never sent to the LLM, and is what the transcript/UI shows.
    Both are written to ``session.jsonl`` (:meth:`~._watchdog.WatchdogMixin._persist_nudge`)
    so a reload replays the same thing a live session showed.

    Attributes:
        llm_text: The message content the model reads back.
        ui_text: The user-facing sentence rendered in the transcript.
        reasons: Machine-readable codes explaining why this nudge fired
            (``RedFlag.code`` values, or a single source-specific code for
            the mid-stream detectors) — carried for observability/detail,
            not used for UI branching (see ``source``).
        mode: ``"auto"`` or ``"manual"`` — how remediation was triggered.
        source: Closed set identifying which detector produced this nudge:
            ``"stall"``, ``"missing_return_result"``, ``"cyclic_thinking"``,
            ``"think_in_tool_call"``, or ``"tool_call_cyclic"``. Unlike
            ``reasons`` (open-ended — new red-flag codes can appear), this is
            what kodo-vsix's reducer switches on to decide whether replaying
            this nudge also needs to flush a live mid-stream buffer.

            One value on that wire is *not* a watchdog detector and so never
            reaches this dataclass: ``"subsession_crash"``, queued as a raw
            ``nudge_detail`` dict by
            ``WorkerMixin._enqueue_subsession_crash_report`` when a sub-agent
            crash escaped every guard and the calling agent has to be told.
            It needs no mid-stream flush, which is exactly why it can join
            the set without a kodo-vsix change.
    """

    llm_text: str
    ui_text: str
    reasons: list[str]
    mode: str
    source: str


def _slugify_project_name(name: str) -> str:
    """Derive a filesystem-safe directory slug from a human project name.

    Lowercases, turns every run of non-alphanumeric characters into a single
    dash, and trims leading/trailing dashes. Falls back to ``"project"`` when
    nothing usable remains (e.g. a name made entirely of punctuation).
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "project"


def _sanitize_short_name(raw: str) -> str | None:
    """Reduce the titler's raw project-name output to 1-3 clean, Title Case words.

    Mirrors ``runtime._engine._titling.SessionTitler._sanitize_title``'s
    approach (strip every non-alphanumeric run, Title Case each word) but for
    the shorter 1-3 word band ``generate_project_name`` targets, rather than
    session titles' 2-8 word band. Returns ``None`` if nothing usable
    survives (e.g. the model's output was empty or pure punctuation) or the
    result has more than 3 words — the caller should fall back to a generic
    name rather than use a degenerate one.
    """
    line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    if not line:
        return None
    words = [w for w in re.sub(r"[^0-9A-Za-z]+", " ", line).split() if w]
    if not words or len(words) > 3:
        return None
    return " ".join(w[:1].upper() + w[1:] for w in words)


def _unique_child_dir(parent: Path, slug: str) -> Path:
    """Return a not-yet-existing child of *parent* based on *slug*.

    Tries ``parent/slug`` first, then ``slug-2``, ``slug-3``… so an existing
    project directory is never reused or overwritten.
    """
    candidate = parent / slug
    suffix = 2
    while candidate.exists():
        candidate = parent / f"{slug}-{suffix}"
        suffix += 1
    return candidate
