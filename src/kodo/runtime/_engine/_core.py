"""Kodo runtime engine — single async worker hosting the Guide session.

The engine is a thin substrate.  It does not contain a stage machine, a
scheduler, or a workflow DAG.  Every decision about what runs when is the
Guide's, encoded in its system prompt and carried out via the unified
tool surface in :mod:`kodo.tools`.

Architecture (DESIGN.md §5):
- One ``asyncio.Queue`` + one worker coroutine (FR-WF-02).
- The worker drives the Guide LLM: builds the turn, dispatches tool
  calls through a per-run :class:`kodo.tools.ToolDispatcher`, appends results,
  repeats until the model emits no more tool calls.  Leaf sub-agents run the
  same loop with their own dispatcher — the only difference is the tool set.
- User prompts (via ``prompt.submit``) are fed to the Guide as new user
  messages between turns.
- Approval/question blocking happens inside the gate-backed tool handlers
  which ``await`` a :class:`asyncio.Future` resolved by the WS dispatcher.

:class:`WorkflowEngine` itself is assembled from two kinds of parts (see
this package's ``__init__`` for the map):

- **mixins** (:mod:`._llm`, :mod:`._worker`, :mod:`._turns`,
  :mod:`._subagents`, :mod:`._resume`) share this instance's state through
  the :class:`~._proto.EngineHost` protocol;
- **collaborators** (:mod:`._events`, :mod:`._compaction`, :mod:`._titling`,
  :mod:`._checkpointing`, :mod:`._history`) own their state slice and reach
  back only through their narrow host protocols.

This module keeps what is left: construction/wiring, the session lifecycle
(start/stop/bind), the client-facing ``handle_*`` entry points, and the small
environment helpers (path resolvers, root set) everything else shares.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from pathlib import Path

from kodo.agents import AgentLoadError, AgentRegistry, AgentWorkshop, SubAgent
from kodo.binutils import find_util
from kodo.common import ApiKeyProvider, Envelope, MessageSink
from kodo.confine import Availability, CommandConfinement
from kodo.findings import (
    STATE_FIXED,
    USER_FEEDBACK_REPORTER,
    apply_findings,
    outstanding_findings,
    read_findings,
    record_user_feedback,
    sort_for_display,
)
from kodo.guided_state import append_accepted, append_review_result
from kodo.llms import LLMGateway, Message
from kodo.llms.model_import import LocalCatalogService
from kodo.project import (
    ProjectLayout,
    ProjectLayoutError,
    SessionWorkspace,
    WorkspaceLayout,
    kodo_user_dir,
)
from kodo.security import (
    MODE_DEFENSIVE,
    MODE_PERMISSIVE,
    SandboxSecurityLayer,
    SecurityLayer,
    add_global_path_rule,
    add_global_rule,
)
from kodo.state import TransientStore
from kodo.titling import generate_project_name
from kodo.tools import (
    CommandScreeningLike,
    LogicalPathResolver,
    PathResolver,
    RootPath,
    SessionInfo,
    root_for,
)
from kodo.transport import (
    EVT_AUTONOMOUS_CHANGED,
    EVT_SESSION_NAME,
)
from kodo.workproducts import WorkProduct

from .._attachments import parse_attachment_marker
from .._checkpoints import CheckpointState
from .._gates import GateOrchestrator
from .._screening_setting import command_screening_enabled
from .._session import SessionState
from ._agent_review import AgentReviewHandoff
from ._binding import BindingMixin
from ._checkpointing import CheckpointCoordinator
from ._compaction import ContextCompactor, estimate_tokens
from ._events import EngineEmitters
from ._expert import SecurityExpert
from ._greeting import SessionGreeter
from ._history import HistoryProjector
from ._llm import LLMPlumbingMixin
from ._prompt_context import PromptContext
from ._resume import ResumeMixin
from ._review_rules import ReviewRuleError, rule_from_review
from ._screening import CommandScreening
from ._services import _EngineServices
from ._session_notes import SessionNotes
from ._shared import _sanitize_short_name, _slugify_project_name, _unique_child_dir
from ._subagents import SubagentMixin
from ._titling import SessionTitler
from ._turns import TurnLoopMixin
from ._watchdog import WatchdogMixin
from ._worker import WorkerMixin

_log = logging.getLogger(__name__)


def _reconcile_workspace_folders(
    pushed: dict[str, str], remembered: dict[str, str], locked_paths: frozenset[str]
) -> dict[str, str]:
    """Merge a live ``workspace.folders`` push with what's already remembered.

    Implements the per-folder lock rule: a *pushed* folder is always kept
    (additions, and any folder still open, always win). A *remembered* folder
    absent from *pushed* is dropped — unless its resolved path is in
    *locked_paths* (it has earned a checkpoint commit at some point), in which
    case it's kept under its remembered name (or a disambiguated variant, if
    that name now collides with a pushed folder). Never mutates its inputs.
    """
    merged = dict(pushed)
    pushed_paths = set(pushed.values())
    for name, path in remembered.items():
        if path in pushed_paths:
            continue
        resolved = str(Path(path).resolve())
        if resolved not in locked_paths:
            continue
        key = name
        suffix = 1
        while key in merged:
            suffix += 1
            key = f"{name} ({suffix})"
        merged[key] = path
    return merged


def _public_job(job: dict[str, object]) -> dict[str, object]:
    """A job record as ``state.job`` shows it: without the server's ``process`` entry."""
    return {key: value for key, value in job.items() if key != "process"}


def _review_summary(paths: tuple[str, ...]) -> str:
    """The one-line summary the acceptance gate shows for a work product."""
    if not paths:
        return "Review this work product"
    if len(paths) == 1:
        return f"Review {paths[0]}"
    return f"Review {len(paths)} files written together, starting with {paths[0]}"


class WorkflowEngine(
    LLMPlumbingMixin,
    BindingMixin,
    WorkerMixin,
    TurnLoopMixin,
    SubagentMixin,
    ResumeMixin,
    WatchdogMixin,
):
    """Single-worker runtime engine hosting the Guide session.

    Args:
        sink: Message sink for sending events to the connected client.
        gate: Gate orchestrator for approval and question prompts.
        key_provider: Provider for cloud API keys.
        get_settings: Callable returning the current merged settings dict.
        transient: Append-only JSONL session store.
        layout: Project filesystem layout.
        registry: Loaded subagent file registry.
    """

    _sink: MessageSink
    _gate: GateOrchestrator
    _key_provider: ApiKeyProvider
    _get_settings: Callable[[], dict[str, object]]
    _transient: TransientStore
    _workspace_layout: WorkspaceLayout
    _session_workspace: SessionWorkspace
    _gateway: LLMGateway
    _registry: AgentRegistry
    _security: SecurityLayer
    _services: _EngineServices
    _emitters: EngineEmitters
    _compactor: ContextCompactor
    _titler: SessionTitler
    _greeter: SessionGreeter
    _agent_review: AgentReviewHandoff
    _prompt_context: PromptContext
    _session_notes: SessionNotes
    _security_expert: SecurityExpert
    _checkpoints: CheckpointCoordinator
    _history: HistoryProjector
    _queue: asyncio.Queue[dict[str, object]]
    _session: SessionState
    _worker: asyncio.Task[None] | None
    _main_messages: list[Message]
    _prompt_queued: bool
    _orch_session_id: str
    _current_vendor: str | None
    _last_thinking_base_llm: str | None
    _replay_subsessions: list[dict[str, object]] | None
    _resume_subsession_pending: bool
    _top_agent_turn_seq: int
    _stuck_watchdog_task: asyncio.Task[None] | None
    _stuck_streak: bool
    _cycle_streak: bool
    _think_tag_streak: bool
    _tool_call_cycle_streak: bool
    _repeat_streak: bool
    _turn_halt_notice: str | None
    _unopened_folders: dict[str, Path]
    _notes_enabled: bool
    _confinement: CommandConfinement | None

    def __init__(
        self,
        sink: MessageSink,
        gate: GateOrchestrator,
        key_provider: ApiKeyProvider,
        get_settings: Callable[[], dict[str, object]],
        transient: TransientStore,
        workspace_layout: WorkspaceLayout,
        registry: AgentRegistry,
        gateway: LLMGateway,
        session_workspace: SessionWorkspace | None = None,
        sandbox_root: Path | None = None,
        default_settings: Callable[[], dict[str, object]] | None = None,
        confinement: CommandConfinement | None = None,
    ) -> None:
        """Initialise the runtime engine.

        The engine is workspace-scoped: both Guided and Problem Solver mode
        address the same logical-root folder map (:class:`SessionWorkspace`),
        populated by ``workspace.folders`` pushes and by
        ``scaffold_new_project``. Guided-only tools
        (``guided_dev_status``, ``rollback``) are
        unreachable until at least one root is bound, exactly like every
        ``requires_project`` tool in Problem Solver mode.

        Args:
            sink (MessageSink): Sends outbound envelopes to the client.
            gate (GateOrchestrator): Handles approval / question gates.
            key_provider (ApiKeyProvider): Retrieves cloud API keys on demand.
            get_settings (Callable): Returns fresh merged settings on each call.
            transient (TransientStore): Append-only JSONL session store
                (workspace-tier ``.kodo-workspace/sessions/``).
            workspace_layout (WorkspaceLayout): Workspace-tier filesystem layout
                + logical-root folder map.
            registry (AgentRegistry): Loaded subagent file registry.
            sandbox_root (Path | None): Headless runs only (doc/HEADLESS.md):
                judge every tool call with a
                :class:`~kodo.security.SandboxSecurityLayer` confining mutation
                to this directory — allow or deny, never ask — and read no
                ``kodo.md`` (doc/NOTES.md §9). ``None`` (the default) is the
                interactive :class:`~kodo.security.SecurityLayer`.
            default_settings (Callable | None): Returns ``settings.json``'s
                shipped defaults — what the change element measures a cloud
                card's tier models against (doc/SESSION_LLM_BINDING.md §4).
                ``None`` means no defaults (every tier model counts as set).
            confinement (CommandConfinement | None): The server's sandbox for
                commands (doc/COMMAND_SCREENING.md §5), shared by all
                sessions. Ignored with *sandbox_root*: a headless run has its
                own posture. ``None`` means no command is screened.
        """
        self._sink = sink
        self._gate = gate
        self._key_provider = key_provider
        self._get_settings = get_settings
        self._get_default_settings = default_settings or dict
        self._transient = transient
        self._workspace_layout = workspace_layout
        self._session_workspace = session_workspace or SessionWorkspace()
        self._gateway = gateway
        self._registry = registry
        self._queue = asyncio.Queue()
        self._session = SessionState()
        self._worker = None
        self._main_messages = []
        # Whether any prompt was ever queued on this engine — with an empty
        # history, what tells agent.run a session is brand new.
        self._prompt_queued = False
        self._current_prompt_text = ""
        self._orch_session_id = ""
        self._current_vendor = None
        # Sentinel distinct from every real base_llm (including "") so the
        # first _sync_thinking_level_to_model()/start() call always seeds
        # thinking_level rather than treating "no change" as a no-op.
        self._last_thinking_base_llm = None
        self._replay_subsessions = None
        self._resume_subsession_pending = False
        # Stuck-agent watchdog (doc/STUCK_DETECTION.md): bumped once per
        # top-level agent turn so a background alarm watcher can tell it has been
        # superseded; the watcher task itself is held here so asyncio never
        # garbage-collects it mid-sleep. _stuck_streak tracks whether the
        # top-level agent's last nudge (since its last real response) has not yet
        # gotten it unstuck — in-memory only, lost on restart by design (a
        # crash just costs one extra nudge before the next stall goes
        # critical, never a correctness issue).
        self._top_agent_turn_seq = 0
        self._stuck_watchdog_task = None
        self._stuck_streak = False
        # Dedicated streak for the mid-stream cyclic-thinking detector
        # (doc/STUCK_DETECTION.md) -- deliberately separate from
        # _stuck_streak so an ordinary stall and a detected thinking loop
        # don't combine to trip either escalation's two-strike cap.
        self._cycle_streak = False
        # Dedicated streaks for the two mid-stream tool-call-argument
        # detectors (doc/STUCK_DETECTION.md §2.9/§2.10) -- same reasoning as
        # _cycle_streak: kept independent of it and of each other so no two
        # failure modes combine to trip a streak that isn't theirs.
        self._think_tag_streak = False
        self._tool_call_cycle_streak = False
        # Dedicated streak for the round-boundary repeated-tool-call detector
        # (doc/STUCK_DETECTION.md §2.11) -- independent of the four above for
        # the same reason they are independent of each other.
        self._repeat_streak = False
        # One-shot guard for the worker's subsession-crash backstop
        # (``WorkerMixin._enqueue_subsession_crash_report``): set when a crash
        # report has been queued back to the calling agent, cleared by
        # ``_run_top_agent`` on any turn that completes, so a repeating
        # environmental failure goes idle for the human instead of looping.
        self._subsession_crash_recovered = False
        # Set mid-turn by an engine-side operation that has decided the turn
        # must end after the current tool round. No engine operation sets it
        # today (its one caller, the scaffold's wait for a window that never
        # came back, went with automatic workspace attaching). Read by every
        # agent loop's ``stop_after_tools`` (top-level, sub-agent and resume),
        # so a sub-agent that trips it unwinds its caller too; consumed — the
        # user-facing notice emitted and the flag cleared — by
        # ``TurnLoopMixin._report_turn_halt`` once the top-level turn is over.
        self._turn_halt_notice = None
        # Directories this session scaffolded that the editor window has not
        # opened (label → path). Scaffolding never adds a folder to the
        # window — the user does that from the session header — so until they
        # do, every `workspace.folders` push would otherwise drop the new
        # project from the live roots. `handle_workspace_folders` merges these
        # back in and forgets each one the moment a push includes it. In
        # memory only: after a server restart the project is still a locked
        # root, reached through the disconnected fallback (_bound_root_paths).
        self._unopened_folders = {}
        # The security layer judging every tool call (doc/SECURITY.md) —
        # deterministic heuristic rules, no LLM involved.
        self._security = (
            SandboxSecurityLayer(sandbox_root) if sandbox_root is not None else SecurityLayer()
        )
        # A headless run must not read the notes of the user, or of the folder it
        # works in, and must not leave notes behind (doc/NOTES.md §9).
        self._notes_enabled = sandbox_root is None
        self._confinement = confinement if sandbox_root is None else None
        # Collaborators. The emitters' context gauge and the compactor's cost
        # folding cross-reference each other, so both sides are late-bound:
        # the emitters get a lambda that reads the compactor built right after.
        self._emitters = EngineEmitters(
            sink,
            self._session,
            context_stats=lambda: self._compactor.context_stats_payload(),
            transient=transient,
        )
        self._compactor = ContextCompactor(
            self,
            registry=registry,
            transient=transient,
            sink=sink,
            session=self._session,
            emitters=self._emitters,
        )
        self._titler = SessionTitler(
            self,
            transient=transient,
            sink=sink,
            emitters=self._emitters,
        )
        self._greeter = SessionGreeter(emitters=self._emitters)
        self._agent_review = AgentReviewHandoff(
            emitters=self._emitters, gate=gate, transient=transient
        )
        self._session_notes = SessionNotes(
            session_info=self._session_info, get_settings=get_settings, transient=transient
        )
        self._prompt_context = PromptContext(
            registry=registry,
            emitters=self._emitters,
            global_kodo_md=workspace_layout.kodo_md,
            session_info=self._session_info,
            notes=self._session_notes,
        )
        self._security_expert = SecurityExpert(
            self,
            registry=registry,
            emitters=self._emitters,
            transient=transient,
            global_kodo_md=workspace_layout.kodo_md,
        )
        self._checkpoints = CheckpointCoordinator(self, sink=sink)
        self._history = HistoryProjector(transient, self._checkpoints)
        self._services = _EngineServices(
            run_subagent=self._run_subagent,
            run_dependency_manager=self._run_dependency_manager,
            run_web_search_agent=self._run_web_search_agent,
            rollback=self._run_rollback,
            disable_autonomous=self._disable_autonomous,
            create_project=self._create_project,
            init_project=self._init_project,
            bootstrap_project=self._bootstrap_project,
            notify_tool_call_in_progress=self._emitters.notify_tool_call_in_progress,
            emit_plan_state=self._emitters.emit_plan_state,
            add_security_rule=self.add_security_rule,
            add_security_path_rule=self.add_security_path_rule,
            has_workspace=self._has_workspace,
            root_paths=self._root_paths,
            session_info=self._session_info,
            command_screening=self._command_screening,
            local_catalog=self._local_catalog_service,
            agent_workshop=self._agent_workshop_service,
            report_agent_review=self._agent_review.report,
        )
        # Created on first use: only the Model Importer's tools reach it.
        self._local_catalog: LocalCatalogService | None = None
        # Likewise, only Agent Builder's tools reach this one.
        self._agent_workshop: AgentWorkshop | None = None

    @property
    def session(self) -> SessionState:
        """Current session state snapshot."""
        return self._session

    def _local_catalog_service(self) -> LocalCatalogService:
        """The session's Model Importer catalog service, created on first use.

        One per engine so the GGUF headers and repo snapshots it caches carry
        across every importer tool call of the session.
        """
        if self._local_catalog is None:
            self._local_catalog = LocalCatalogService(kodo_user_dir())
        return self._local_catalog

    def _agent_workshop_service(self) -> AgentWorkshop:
        """The Agent Builder service over the process registry, created on first use.

        It holds no state of its own beyond the registry, so one per engine is
        only about not rebuilding it per call.
        """
        if self._agent_workshop is None:
            self._agent_workshop = AgentWorkshop(self._registry)
        return self._agent_workshop

    @property
    def gate(self) -> GateOrchestrator:
        """Gate orchestrator (needed by the approval handler in _app.py)."""
        return self._gate

    @property
    def session_id(self) -> str:
        """Identifier of the active Guide session."""
        return self._orch_session_id

    @property
    def session_name(self) -> str:
        """Human-readable name of the active session (from ``meta.json``)."""
        return self._transient.session_name

    def _agent_available(self, name: str) -> bool:
        try:
            self._registry.get(name)
            return True
        except AgentLoadError:
            return False

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    async def start(self, session_id: str, resumed: bool, *, greet: bool = True) -> None:
        """Attach the given session and start the worker.

        The session id + resumed flag are supplied by the ``SessionManager``
        (client-driven: ``hello`` creates a new id or resumes an existing one).
        Bound roots are not attached here — they come from
        ``handle_workspace_folders`` (the ``workspace.folders`` push) and
        ``scaffold_new_project``, exactly like Problem Solver. A brand-new
        session also kicks off ``_greeter.start()`` (fire-and-forget, never
        awaited) to write and push the session's opening greeting, unless
        *greet* is ``False``.

        Args:
            session_id (str): Session identifier to attach.
            resumed (bool): ``True`` if an existing session dir was found.
            greet (bool): ``False`` skips a brand-new session's opening
                greeting — ``hello``'s ``greet: false``, sent for a session
                the client is about to start with ``agent.run``. Ignored for
                a resumed session, which is never greeted.
        """
        self._orch_session_id = session_id
        self._clear_llm_request_logs()
        self._transient.attach_session(session_id, resumed)

        if resumed:
            self._main_messages = self._history.load_main_messages()
            # Seed the gauge from an estimate until the first resumed turn yields
            # a measured token count.
            self._compactor.context_tokens = estimate_tokens(self._main_messages)
            # Restore per-session prefs so a resumed tab keeps its own mode
            # (the window no longer re-syncs a single global value on connect).
            self._session.autonomous = self._transient.autonomous
            # Coerced here rather than in TransientStore: the store imports
            # nothing from ``kodo`` and so cannot consult the registry, which
            # is exactly why the accepted set is no longer validated in two
            # places. A stale or legacy value resolves to a real agent.
            self._session.top_agent = self._registry.resolve_top_agent(self._transient.top_agent)
            self._session.interactive = self._registry.is_interactive(self._session.top_agent)
            # A benchmark session stays locked; its job record is the lock
            # (doc/BENCHMARK_SESSIONS.md §4.3), not its top-level agent.
            job = self._transient.harbor_job
            if job is not None:
                self._session.job = _public_job(job)
                self._session.interactive = False
            self._session.edit_control = self._transient.edit_control
            self._session.command_control = self._transient.command_control
            self._session.security_rules = self._transient.security_rules
            self._session.security_path_rules = self._transient.security_path_rules
            # Adopted verbatim, unlike thinking_level below: each override set
            # is already keyed by the entry it belongs to, so a model switch
            # while this session was closed cannot make one apply to the wrong
            # quant — it just goes dormant until that quant is selected again
            # (doc/SAMPLING.md §9). Individual parameters are re-validated per
            # request instead, in `_sampling_kwargs`.
            self._session.sampling = self._transient.sampling
            # Re-validate against the *current* model rather than trusting the
            # persisted tier blindly — the shared local/cloud selection may
            # have changed while this session was closed (doc/SESSIONS.md).
            base_llm = self._current_base_llm()
            self._last_thinking_base_llm = base_llm
            self._session.thinking_level = self._thinking_level_for_model(
                base_llm, prefer=self._transient.thinking_level
            )
            self._transient.update(thinking_level=self._session.thinking_level)
            # A turn interrupted mid tool-dispatch leaves a dangling assistant
            # ``tool_use`` with no following ``tool_result``. It must always be
            # resolved — otherwise the next LLM call sees a malformed sequence —
            # so resume is gated only on the dangling marker.
            if self._has_dangling_tool_use():
                self._resume_subsession_pending = True
            # An Agent Review session whose "open Agent Builder?" question was
            # never answered asks it again — now, or once the turn being
            # resumed ends (doc/AGENT_BUILDER.md §5.3).
            self._agent_review.resume()
            if not self._resume_subsession_pending:
                self._agent_review.turn_ended()
            if not self._resume_subsession_pending:
                pending = self._transient.pending_prompt
                if pending is not None:
                    asyncio.create_task(
                        self._resume_pending_prompt(pending), name="kodo-resume-prompt"
                    )
        else:
            # Brand-new session: start on the registry's declared default, so
            # ``hello.ack``'s state already names a real agent rather than the
            # empty placeholder ``SessionState`` carries. The client publishes
            # the same value as ``default_agent`` and does not pick one itself.
            self._session.top_agent = self._registry.default_top_agent()
            self._session.interactive = self._registry.is_interactive(self._session.top_agent)
            self._transient.update(top_agent=self._session.top_agent)
            # Seed thinking_level from the active model's family default —
            # same reconciliation as the resumed path, with no persisted
            # value to prefer (doc/SESSIONS.md).
            base_llm = self._current_base_llm()
            self._last_thinking_base_llm = base_llm
            self._session.thinking_level = self._thinking_level_for_model(base_llm, prefer=None)
            self._transient.update(thinking_level=self._session.thinking_level)
            # Opening greeting (doc/WS_PROTOCOL.md `session.greeting`) — only
            # for a genuinely brand-new session, never a resumed one, and not
            # for one the client will start with `agent.run` (`greet=False`).
            # Fire-and-forget: never awaited, must not delay `hello.ack`.
            if greet:
                self._greeter.start()

        # Best-effort initial snapshot for the very first `hello.ack` — no
        # `workspace.folders` push has landed yet this connection, so a
        # locked session briefly reads as disconnected until the client's
        # post-hello.ack push arrives and `handle_workspace_folders`
        # recomputes + emits the corrected `state`. Always accurate for an
        # unlocked session (vacuously connected).
        self._refresh_workspace_state()
        self._refresh_llm_state()

        self._worker = asyncio.create_task(self._run_worker(), name="kodo-worker")
        _log.info(
            "Runtime worker started (guide_session=%s resumed=%s messages=%d resume_subsession=%s)",
            self._orch_session_id,
            resumed,
            len(self._main_messages),
            self._resume_subsession_pending,
        )

    async def handle_workspace_folders(
        self, physical_root: str, folders: dict[str, str], code_workspace_file: str | None = None
    ) -> None:
        """Update the logical-root folder map (pushed over the WS protocol).

        Also persists the window's whole workspace shape to ``transient.json``
        (``TransientStore.workspace_physical_root``/``workspace_folders``/
        ``workspace_code_file``) so a future resume of this session — possibly
        from a different window — can reopen the same workspace before
        reconnecting (doc/WS_PROTOCOL.md's session-resume section).

        The *persisted* folder map is reconciled against
        ``TransientStore.workspace_locked_paths`` before it's written (see
        :func:`_reconcile_workspace_folders`): a folder that has earned a
        checkpoint commit can never be dropped from it again, even if this
        push omits it. The *live* in-engine workspace (``self._session_workspace``,
        below) is unaffected by this — it always reflects exactly what was
        just pushed, since it drives what the running session can actually
        operate on right now.

        Also recomputes :meth:`_is_workspace_connected` and the working
        directory (:meth:`_working_dir`) and pushes them as the ``state``
        event's ``workspace_connected``/``working_dir`` fields — every push is
        a potential connect/disconnect transition (doc/SESSIONS.md).

        Directories this session scaffolded that the window has not opened yet
        (:attr:`_unopened_folders`) are merged back into the live map, so a
        push from a window without them never drops them from the agent's
        roots; one the push does include is forgotten from that set.

        Args:
            physical_root (str): The physical workspace root (informational —
                the server is already launched against it).
            folders (dict[str, str]): Logical name → physical path for every
                open VS Code workspace folder.
            code_workspace_file (str | None): Absolute path of the
                ``.code-workspace`` file the window was opened from, or
                ``None`` for a plain folder workspace.
        """
        if physical_root:
            self._session_workspace.set_physical_root(Path(physical_root))
        live = {k: Path(v) for k, v in folders.items()}
        self._merge_unopened_folders(live)
        self._session_workspace.set_folders(live)
        self._session_workspace.set_code_workspace_file(
            Path(code_workspace_file) if code_workspace_file else None
        )
        reconciled = _reconcile_workspace_folders(
            folders, self._transient.workspace_folders, self._transient.workspace_locked_paths
        )
        self._transient.update(
            workspace_physical_root=physical_root or None,
            workspace_folders=reconciled,
            workspace_code_file=code_workspace_file,
        )
        _log.info(
            "Workspace folder map updated (physical_root=%s): %s",
            physical_root,
            sorted(folders),
        )
        self._refresh_workspace_state()
        await self._emitters.emit_state()

    def _merge_unopened_folders(self, live: dict[str, Path]) -> None:
        """Merge :attr:`_unopened_folders` into a pushed folder map, in place.

        A scaffolded directory the push already includes has been opened in
        the window: it is forgotten from :attr:`_unopened_folders` and left
        under the window's own label. Any other is added under its scaffold
        label, disambiguated like :func:`_reconcile_workspace_folders` if the
        window now uses that label for a different directory.

        Args:
            live: Label → path map just pushed by the window.
        """
        opened = {path.resolve() for path in live.values()}
        for label, path in list(self._unopened_folders.items()):
            if path.resolve() in opened:
                del self._unopened_folders[label]
                continue
            key = label
            suffix = 1
            while key in live:
                suffix += 1
                key = f"{label} ({suffix})"
            live[key] = path

    def _working_dir(self) -> tuple[str, str]:
        """The session's working directory as ``(label, path)``.

        The directory most recently set up by ``scaffold_new_project`` or the
        ``project.create`` message (persisted:
        :attr:`~kodo.state.TransientStore.working_dir`); before any scaffold,
        the first root (:meth:`_root_paths`); ``("", "")`` when there is
        neither. Shown in the client's session header, with a button to add
        it to the editor window when it is not one of its folders.
        """
        path = self._transient.working_dir
        if path:
            return self._transient.working_dir_name, path
        roots = self._root_paths()
        if roots:
            return roots[0].name, roots[0].path
        return "", ""

    async def _command_screening(self) -> CommandScreeningLike | None:
        """The engine's half of command screening, or ``None`` when it is not in effect.

        Built per call and stateless: what has to outlive a call is in the
        transient store and in the security expert.

        The sandbox is tested in the background while the server starts, and a
        resumed turn can reach its first command before the test ends. That
        command waits here: judged as "no sandbox" it would run without any
        check in Autonomous mode.

        Raises:
            RuntimeError: The server is stopping and the test has no answer.
        """
        if self._confinement is None or not command_screening_enabled(self._get_settings()):
            return None
        posture = self._session.command_control
        if not self._session.effective_autonomous and posture in (MODE_PERMISSIVE, MODE_DEFENSIVE):
            return None
        await self._confinement.start()
        if not self._confinement.tested:
            raise RuntimeError("The command was not run: the Kōdo server is stopping.")
        if not self._screening_availability().available:
            return None
        return CommandScreening(
            confinement=self._confinement,
            reviewer=self._security_expert,
            emitters=self._emitters,
            transient=self._transient,
            on_passed=self._security_expert.note_passed,
        )

    def _screening_availability(self) -> Availability:
        """Whether commands of this session are screened right now, and if not, why.

        The one place that decides it, for the next command and for the
        ``state`` event alike. Reads the setting and the workspace roots at
        the moment of the call.

        Returns:
            Availability: ``reason`` is ``""`` when screening is in effect,
            else whole sentences for the user.
        """
        if self._confinement is None:
            return Availability(False, reason="This Kōdo server runs no commands in a sandbox.")
        if not command_screening_enabled(self._get_settings()):
            return Availability(False, reason="Command screening is switched off in Kōdo Settings.")
        reason = self._confinement.reason_for(root.path for root in self._root_paths())
        if reason:
            return Availability(False, reason=reason)
        return self._confinement.availability

    async def refresh_screening(self) -> None:
        """Tell the client when it changed whether commands are screened.

        Called when the server has tested the sandbox, after a change of the
        ``command_screening`` setting, and on ``config.reload``. Only the
        ``state`` event depends on it: each command reads the answer anew.
        """
        before = self._session.screening
        self._refresh_screening_state()
        if self._session.screening != before:
            await self._emitters.emit_state()

    def _refresh_screening_state(self) -> None:
        """Recompute ``state.screening`` (not emitted here)."""
        now = self._screening_availability()
        self._session.screening = {"available": now.available, "reason": now.reason}

    def _session_info(self) -> SessionInfo:
        """What the tools can learn about this session, read at the moment of the call."""
        return SessionInfo(
            session_id=self.session_id,
            session_name=self.session_name,
            working_dir=self._working_dir()[1],
            notes_enabled=self._notes_enabled,
        )

    def _refresh_workspace_state(self) -> None:
        """Recompute the ``state`` event's workspace fields (not emitted here)."""
        self._session.workspace_connected = self._is_workspace_connected()
        name, path = self._working_dir()
        self._session.working_dir = path
        self._session.working_dir_name = name
        self._refresh_screening_state()

    async def _resume_pending_prompt(self, pending: dict[str, object]) -> None:
        """Re-surface a ``prompt.approval`` lost to a server restart.

        Approvals are engine-fired (document review), not tool calls, so an
        interrupted one has no dangling ``tool_use`` to resume through —
        re-fire the same prompt and feed the user's decision back to the Guide
        as a new input describing what was asked and how it was answered.
        ``ask_user`` questions no longer persist a pending prompt at all:
        their ``tool_use`` is flushed before dispatch, so the dangling-tool-use
        resume path (:meth:`_resume_main_turn`) re-drives the whole batch
        from scratch instead (a legacy persisted ``kind == "question"`` record
        is simply ignored here).
        """
        self._session.phase = "awaiting_user"
        await self._emitters.emit_state()

        kind = pending.get("kind")
        try:
            if kind == "approval":
                gate_type = str(pending.get("gate_type", ""))
                artifact_id = pending.get("artifact_id")
                summary = str(pending.get("summary", ""))
                approval = await self._gate.fire_approval(
                    gate_type,
                    artifact_id=artifact_id if isinstance(artifact_id, str) else None,
                    summary=summary,
                )
                text = f'(Resuming after restart) You previously requested approval: "{summary}". '
                text += f"The user responded: {approval.action}"
                if approval.feedback:
                    text += f" — feedback: {approval.feedback}"
            else:
                # Legacy/unknown pending kind (e.g. an old-format question
                # record): drop it so it does not linger across restarts.
                self._transient.update(pending_prompt=None)
                return
        except Exception:
            _log.exception("Failed to resume pending prompt")
            return

        await self._queue.put({"text": text, "request_id": ""})

    async def stop(self) -> None:
        """Cancel the in-flight turn and return the session to awaiting_user.

        Cancelling the worker task abandons whatever it had in flight, so
        before anything else this folds that into ``session.jsonl`` exactly
        like a normal turn boundary would (see
        :meth:`~._resume.ResumeMixin._persist_interrupted_turn`) — nothing
        streamed to the client is silently dropped from the record. The worker
        is then restarted: the one it replaces was the sole consumer of
        ``_queue``, so without this the engine would report "not running"
        (accepting input) while actually never processing another queued
        prompt.

        ``self._session.agent`` is not a reliable ``top_agent`` here: while
        a subsession is active it holds the *sub-agent's* own name (set by
        ``_drive_subsession`` and never restored), not the top-level entry
        agent that actually owns the dangling ``run_subagent`` tool_use in
        ``_main_messages`` — using it directly would mistag the interrupted-
        turn record and could point a future cold-restart resume
        (:meth:`~._resume.ResumeMixin._resume_main_turn`) at the wrong agent.
        ``_last_top_agent()`` recovers the correct one from the already-
        persisted ``top_agent`` tag in that case.
        """
        was_running = self._session.phase == "running"
        in_subsession = self._transient.active_subsession is not None
        top_agent = self._last_top_agent() if in_subsession else self._session.agent
        if self._worker is not None:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None
        if was_running and top_agent is not None:
            self._persist_interrupted_turn(top_agent)
        # The cancelled turn is over: let a session waiting to swap llama-server
        # in (doc/SESSION_LLM_BINDING.md §3).
        self._release_llama_lease()
        if in_subsession:
            # Sent before the "stopped" state event below so the client closes
            # the collapsible subsession block before it renders the generic
            # "Interrupted by user" callout after it (see
            # ``_abort_active_subsession``).
            await self._abort_active_subsession()
        self._session.phase = "stopped"
        self._session.agent = None
        await self._emitters.emit_state()
        self._agent_review.turn_ended()
        self._worker = asyncio.create_task(self._run_worker(), name="kodo-worker")
        _log.info("Runtime worker stopped by user (top_agent=%s); session ready", top_agent)

    # ------------------------------------------------------------------
    # Client-facing handlers
    # ------------------------------------------------------------------

    async def handle_prompt_submit(self, text: str, request_id: str) -> None:
        """Enqueue a user prompt for the Guide to process.

        Any attachment control line the extension prepended (see
        :mod:`kodo.runtime._attachments`) is parsed off here so the queued/
        persisted prompt is the user's *clean* text and the attachment source
        paths travel alongside it. The files themselves are read, copied into
        the session, and injected into the LLM context later, when the prompt
        actually reaches its top-level agent.

        Args:
            text: The user's prompt text (possibly with a leading control line).
            request_id: Envelope ID of the originating request.
        """
        clean_text, attachment_paths = parse_attachment_marker(text)
        self._prompt_queued = True
        self._transient.update(prompt=clean_text)
        await self._queue.put(
            {"text": clean_text, "attachments": attachment_paths, "request_id": request_id}
        )

    async def handle_mode_set(self, autonomous: bool) -> None:
        """Toggle autonomous mode.

        Args:
            autonomous: New autonomous mode value.
        """
        self._session.autonomous = autonomous
        self._transient.update(autonomous=autonomous)
        await self._emitters.emit_state()

    async def handle_agent_set(self, name: str) -> None:
        """Select the top-level agent that drives user prompts.

        The accepted set is whatever the registry has loaded, not a tuple
        maintained here, so registering a top-level agent is all it takes to
        make it selectable. The *resolved* name is what gets stored and echoed
        in the next state event, so a client that sent a legacy alias sees the
        agent it actually got rather than the value it typed.

        Args:
            name: A top-level agent name (``"guide"``, ``"problem_solver"``)
                or a legacy workflow-mode alias (``"guided"``,
                ``"problem_solving"``) from a session persisted before the
                rename. Unknown values fall back to the registry's default.
        """
        self._session.top_agent = self._registry.resolve_top_agent(name)
        self._session.interactive = self._registry.is_interactive(self._session.top_agent)
        self._transient.update(top_agent=self._session.top_agent)
        # A cloud card's label names the model of the agent's capability tier.
        self._refresh_llm_state()
        await self._emitters.emit_state()

    async def handle_agent_run(self, name: str, text: str, request_id: str) -> str | None:
        """Start this brand-new session on a non-interactive agent with one prompt.

        The whole of ``agent.run`` (doc/WS_PROTOCOL.md §7.4h), in one step so
        no other message can land between its parts: select *name*, switch
        autonomous mode on (there is no one to answer a question or approve a
        call), and queue *text* exactly as ``prompt.submit`` would. From then
        on :attr:`SessionState.interactive` is ``False`` and the server refuses
        any further prompt, agent switch or mode change for the session.

        Args:
            name: A top-level agent declaring ``interactive: false``.
            text: The one prompt the agent runs.
            request_id: Envelope ID of the originating request.

        Returns:
            str | None: ``None`` when the run was queued, else why it was
            refused — the agent is unknown or interactive, or the session
            already has a conversation or a queued prompt. Nothing changes on
            a refusal.
        """
        if not self._registry.knows_top_agent(name) or self._registry.is_interactive(name):
            return f"{name!r} is not an agent that agent.run can start"
        if self._main_messages or self._prompt_queued or self._session.job is not None:
            return "agent.run can only start a brand-new session"
        # Nobody chats with a non-interactive agent, so its session has no
        # opening greeting; `hello`'s `greet: false` normally prevents one,
        # this drops one still being written for a client that didn't send it.
        self._greeter.cancel()
        self._session.top_agent = name
        self._session.interactive = False
        self._session.autonomous = True
        self._transient.update(top_agent=name, autonomous=True)
        await self._emitters.emit_state()
        await self.handle_prompt_submit(text, request_id)
        return None

    async def handle_job_start(self, job: dict[str, object], title: str) -> str | None:
        """Make this brand-new session a benchmark session (doc/BENCHMARK_SESSIONS.md §4.1).

        The server's job drives the run; the engine only holds its record,
        names the session and locks it: from now on
        :attr:`SessionState.interactive` is ``False`` and the server refuses
        any prompt, agent switch or mode change, including after a reload or
        resume.

        Args:
            job: The job record (:meth:`update_job` describes it).
            title: The session's name — set at once, no titler involved.

        Returns:
            str | None: ``None`` when the session became a benchmark session,
            else why not: it already has a conversation, a queued prompt or a
            job. Nothing changes on a refusal.
        """
        if self._main_messages or self._prompt_queued or self._session.job is not None:
            return "a benchmark can only start in a brand-new session"
        self._greeter.cancel()
        self._session.interactive = False
        self._session.job = _public_job(job)
        self._transient.update(harbor_job=job)
        self._transient.set_session_name(title)
        await self._sink.send(
            Envelope.make_event(
                EVT_SESSION_NAME,
                {"session_id": self._orch_session_id, "name": self._transient.session_name},
            )
        )
        await self._emitters.emit_state()
        return None

    async def update_job(self, job: dict[str, object]) -> None:
        """Replace the benchmark job's record, persist it and push ``state``.

        Args:
            job: ``{status, kind, agent, model, suite, attempts, control,
                thinking_level, job_dir, log_path, started_at}``, plus
                ``stopped_by`` (``user`` · ``server``) once a Stop was
                requested, and a ``process`` entry the server keeps for a restart
                (doc/BENCHMARK_SESSIONS.md §4.5) and ``state.job`` leaves out.
        """
        self._session.job = _public_job(job)
        self._transient.update(harbor_job=job)
        await self._emitters.emit_state()

    async def record_job_event(
        self, event_type: str, marker_type: str, payload: dict[str, object]
    ) -> None:
        """Persist one benchmark-job event as a marker and push it live.

        The marker is ``{"type": marker_type, **payload}``, and
        ``session.history`` replays it with the same payload, so a reopened
        session shows what the live events showed.

        Args:
            event_type: The live event (``harbor.trial``, ``harbor.finished``).
            marker_type: The ``session.jsonl`` marker (``harbor_job``,
                ``harbor_trial``, ``harbor_finished``).
            payload: Their shared payload.
        """
        self._transient.append_marker({"type": marker_type, **payload})
        if event_type:
            await self._sink.send(Envelope.make_event(event_type, payload))

    async def handle_edit_control_set(self, value: str) -> None:
        """Set the Edit Control posture.

        Unlike the frozen toggles this is **never** frozen: the client owns the
        value (forcing ``"allow_all"`` while Autonomous is in effect, restoring
        the user's pick otherwise) and the engine simply mirrors whatever it last
        sent, so the stored value is always exactly what the UI shows. Enforced
        for ``create_file``/``edit_file`` by
        :class:`~kodo.tools.ToolDispatcher`'s edit-review gate
        (WS_PROTOCOL.md §6.9), read live per call — not part of the security
        layer.

        Args:
            value: ``"review_all"`` | ``"allow_all"`` | ``"smart"``. Unknown
                values fall back to ``"smart"``.
        """
        self._session.edit_control = (
            value if value in ("review_all", "allow_all", "smart") else "smart"
        )
        self._transient.update(edit_control=self._session.edit_control)
        await self._emitters.emit_state()

    async def handle_command_control_set(self, value: str) -> None:
        """Set the Command Control posture.

        Mirrors the client exactly, same as :meth:`handle_edit_control_set`
        (the client forces ``"permissive"`` while Autonomous is in effect).
        State tracking only — enforcement deferred to M4.

        Args:
            value: ``"defensive"`` | ``"permissive"`` | ``"smart"``. Unknown
                values fall back to ``"smart"``.
        """
        self._session.command_control = (
            value if value in ("defensive", "permissive", "smart") else "smart"
        )
        self._transient.update(command_control=self._session.command_control)
        await self._emitters.emit_state()

    async def add_security_rule(self, scope: str, executable: str, subcommand: str) -> None:
        """Persist a Phase 2 "always allow" rule at the given scope
        (doc/SECURITY_RULES_PLAN.md §2.4).

        ``"session"`` mirrors ``command_control``'s session/transient
        relationship: the session-facing rule set and the crash-resume copy
        in ``transient.json`` are updated together. ``"global"`` reaches
        straight into :mod:`kodo.security`'s process-wide store — every
        other open session's very next matching call sees it too, with no
        session-state mirroring needed. Any other value is a no-op (the
        dispatcher never sends one; this is the fail-closed default for an
        unrecognized scope) — and, unlike the two real scopes, does not push
        ``emit_security_rule_added``.
        """
        if scope == "session":
            self._session.security_rules = self._transient.add_security_rule(executable, subcommand)
        elif scope == "global":
            add_global_rule(executable, subcommand)
        else:
            return
        await self._emitters.emit_security_rule_added(scope, executable, subcommand)

    async def add_security_path_rule(self, scope: str, executable: str, path: str) -> None:
        """Persist a workspace-escape path rule at the given scope
        (doc/SECURITY_RULES_PLAN.md §2.7) — the sibling of
        :meth:`add_security_rule` for an eligible read-only/``cd`` command
        whose only issue was targeting a resolved absolute path outside the
        workspace. Same session/global semantics as :meth:`add_security_rule`
        (including the ``emit_security_rule_added`` notification); kept as a
        separate method (rather than a ``kind`` param) so a caller can't
        misroute a grant by passing the wrong string.
        """
        if scope == "session":
            self._session.security_path_rules = self._transient.add_security_path_rule(
                executable, path
            )
        elif scope == "global":
            add_global_path_rule(executable, path)
        else:
            return
        await self._emitters.emit_security_rule_added(scope, executable, path)

    async def add_rule_from_review(self, tool_call_id: str, part: object, scope: object) -> None:
        """Add the "always allow" rule that a stored security review offers.

        The arguments come from the client and only point at the review; the
        rule itself is the one the server stored with it (doc/WS_PROTOCOL.md
        §7.7).

        Args:
            tool_call_id (str): The reviewed ``run_command`` call.
            part (object): Index into the parts of the review.
            scope (object): ``"session"`` or ``"global"``.

        Raises:
            ReviewRuleError: Nothing was added; the message says why.
        """
        if not isinstance(scope, str) or scope not in ("session", "global"):
            raise ReviewRuleError("A rule is added for this session or for all sessions.")
        rule = rule_from_review(self._transient, tool_call_id, part)
        if rule.kind == "path":
            await self.add_security_path_rule(scope, rule.executable, rule.subcommand)
        else:
            await self.add_security_rule(scope, rule.executable, rule.subcommand)

    def _freeze_effective_modes(self) -> None:
        """Snapshot the two frozen toggles into their ``effective_*`` twins.

        Called once per prompt at dequeue (and on sub-session resume) so the
        guide and every sub-agent it spawns see one consistent value for the
        whole turn even if the user flips a toggle mid-run. Only ``autonomous``
        and ``top_agent`` are frozen — ``edit_control``/``command_control``
        are deliberately never frozen (the client owns them and may change them
        any time it is not locked by Autonomous mode).
        """
        self._session.effective_autonomous = self._session.autonomous
        self._session.effective_top_agent = self._session.top_agent

    async def handle_compact_now(self) -> None:
        """Enqueue a manual context-compaction request.

        Compaction mutates ``_main_messages``, so it is funnelled through the
        same single-consumer worker queue as prompts rather than run inline on
        the connection handler. The worker honours it only when the top-level agent
        is idle and there is context to compact (see
        :meth:`~._compaction.ContextCompactor.run_manual_compaction`); a
        request that arrives mid-run simply waits its turn and is re-checked.
        """
        await self._queue.put({"kind": "compact"})

    async def handle_config_changed(self) -> None:
        """React to a window-global settings change (e.g. a model switch).

        The model selection lives in the singleton's ``~/.kodo/etc/settings.json`` and
        is read fresh per turn, so a switch normally takes effect lazily. This
        hook (fired by the ``config.reload`` handler for every live session) lets
        the engine act *immediately*: if the new model's context window is smaller
        than the live context, it compacts using the *current* model before the
        switch takes effect. It is funnelled through the worker queue so it never
        races an in-flight turn or another compaction.
        """
        await self._queue.put({"kind": "config_changed"})

    # ------------------------------------------------------------------
    # Checkpoint handlers (forwarded to the coordinator)
    # ------------------------------------------------------------------

    async def handle_checkpoint_undo(
        self, root: str, sha: str, resolution: str | None = None
    ) -> CheckpointState:
        """Undo checkpoint *sha* in *root*'s mirror; return the updated state.

        See :meth:`~._checkpointing.CheckpointCoordinator.undo`.
        """
        return await self._checkpoints.undo(root, sha, resolution)

    async def handle_checkpoint_redo(
        self, root: str, sha: str, resolution: str | None = None
    ) -> CheckpointState:
        """Redo checkpoint *sha* in *root*'s mirror; return the updated state.

        See :meth:`~._checkpointing.CheckpointCoordinator.redo`.
        """
        return await self._checkpoints.redo(root, sha, resolution)

    async def handle_checkpoint_rollback(
        self, root: str, sha: str, resolution: str | None = None
    ) -> CheckpointState:
        """Move *root*'s current branch to checkpoint *sha*.

        See :meth:`~._checkpointing.CheckpointCoordinator.rollback`.
        """
        return await self._checkpoints.rollback(root, sha, resolution)

    async def handle_checkpoint_roll_forward(
        self, root: str, sha: str, resolution: str | None = None
    ) -> CheckpointState:
        """Move *root*'s current branch forward to checkpoint *sha*.

        See :meth:`~._checkpointing.CheckpointCoordinator.roll_forward`.
        """
        return await self._checkpoints.roll_forward(root, sha, resolution)

    async def handle_checkpoint_list(self, root: str) -> CheckpointState:
        """The persisted :class:`CheckpointState` for *root* (UI hydration)."""
        return await self._checkpoints.state_for(root)

    # ------------------------------------------------------------------
    # Environment helpers (shared by dispatch, checkpointing, projects)
    # ------------------------------------------------------------------

    def _has_workspace(self) -> bool:
        """Whether this run has any usable project/workspace right now.

        Mode-agnostic (Guided and Problem Solver share this since the
        2026-07 multi-project rework — doc/WS_PROTOCOL.md §7.1b): at least
        one workspace folder is open, OR the session is locked
        (:attr:`~kodo.state.TransientStore.workspace_locked_paths`
        non-empty) and disconnected from the live push (see
        :meth:`_is_workspace_connected`), in which case its bound directories
        stand in for the live folders (:meth:`_bound_root_paths`): a locked
        session is never homeless, even disconnected. Unlike :meth:`_root_paths`,
        this deliberately does *not* fall back to the physical root — it is the
        signal :class:`~kodo.tools.ToolDispatcher` uses to reject a call to a
        ``requires_project`` tool before dispatch, telling the agent to call
        ``scaffold_new_project`` first instead of silently operating against
        ``$HOME``.
        """
        if not self._is_workspace_connected():
            return bool(self._bound_root_paths())
        return bool(self._session_workspace.folders)

    def _is_workspace_connected(self) -> bool:
        """Whether this session's bound directories (if any) are hosted by the
        live pushed workspace right now.

        Mode-agnostic — unlike the Problem-Solver-only root-resolution
        fallback it feeds (:meth:`_root_paths`/:meth:`_has_workspace`/
        :meth:`_make_resolver`), this also drives the ``state`` event's
        ``workspace_connected`` field (surfaced to both Guided and
        Problem-Solver session tabs, e.g. for kodo-vsix's reconnect-workspace
        button) and the ``scaffold_new_project`` push-guard
        below. Always ``True`` for an unlocked session — see
        :func:`~kodo.state.workspace_shape_compatible`'s vacuous-truth case.
        """
        root = self._session_workspace.physical_root
        return self._transient.is_compatible_with(
            str(root) if root is not None else None,
            {name: str(p) for name, p in self._session_workspace.folders.items()},
        )

    def _bound_root_paths(self) -> tuple[RootPath, ...]:
        """This session's locked/bound directories, as roots.

        Name-filtered from the remembered
        :attr:`~kodo.state.TransientStore.workspace_folders` (preserving its
        insertion order — the same order the live VS Code workspace had them
        in at the last push that included them), keeping only entries whose
        resolved path is in :attr:`~kodo.state.TransientStore.workspace_locked_paths`
        — every locked path is guaranteed an entry there by
        :func:`_reconcile_workspace_folders`. Empty iff the session has never
        locked a directory.
        """
        locked = self._transient.workspace_locked_paths
        if not locked:
            return ()
        return tuple(
            RootPath(name=name, path=path)
            for name, path in self._transient.workspace_folders.items()
            if str(Path(path).resolve()) in locked
        )

    def _root_paths(self) -> tuple[RootPath, ...]:
        """The filesystem roots the run may operate within.

        Mode-agnostic: one entry per open VS Code workspace folder (the map
        the extension keeps synced via ``workspace.folders``) — unless the
        session is locked and disconnected from that live push
        (:meth:`_is_workspace_connected`), in which case it falls back to the
        bound directories (:meth:`_bound_root_paths`) instead, so the agent
        keeps working against real, on-disk history even with no matching
        VS Code window open (doc/SESSIONS.md). When no folders have been
        pushed yet and nothing is locked — no workspace open, nothing
        bootstrapped — this returns an **empty tuple**. It deliberately does
        not fall back to the physical root (which may itself be unset): a
        homeless session has no roots, full stop, matching
        :meth:`_has_workspace`. This is what keeps
        :class:`~kodo.runtime._checkpoints.RootMirrorManager` from ever being
        handed a root to mirror before one genuinely exists.
        """
        if not self._is_workspace_connected():
            return self._bound_root_paths()
        folders = self._session_workspace.folders
        if folders:
            return tuple(RootPath(name=name, path=str(p)) for name, p in folders.items())
        return ()

    @staticmethod
    def _util_paths() -> dict[str, Path]:
        """Absolute paths to the bundled search utils (``fd`` / ``ripgrep``).

        Read from the ``~/.kodo/bin/`` manifests written by
        :mod:`kodo.binutils`. A util absent here (not yet installed) is simply
        omitted; the search tool then returns a clear "not available" error
        rather than crashing.
        """
        paths: dict[str, Path] = {}
        kodo_dir = kodo_user_dir()
        for name in ("fd", "ripgrep"):
            install = find_util(kodo_dir, name)
            if install is not None:
                paths[name] = install.path
        return paths

    def _make_resolver(self, session_id: str) -> PathResolver:
        """Build this run's path resolver — mode-agnostic.

        Every relative path is *logical*: its first segment is a bound
        root's name (a VS Code workspace-folder name, or a project created
        via ``scaffold_new_project``), anchoring the remainder
        to that root's real physical path (which may live anywhere on disk).
        Absolute paths are taken as-is. ``session_id`` is unused today
        (``LogicalPathResolver`` already allows any absolute path, so a
        session's private scratch directory needs no special extra-root
        admission the way the old project-confined resolver required) but is
        kept in the signature — the id of the run this resolver serves: the
        orchestrator's for the guide, a subsession id for a leaf sub-agent —
        for parity with every other per-run construction site.

        When locked and disconnected from the live push
        (:meth:`_is_workspace_connected`), the resolver is built over a
        synthetic :class:`~kodo.project.SessionWorkspace` snapshotting the
        bound directories (:meth:`_bound_root_paths`) instead of the live
        ``self._session_workspace`` — this is what makes every path-resolving
        consumer (file/shell tool dispatch, ``run_command``'s default cwd,
        the security layer's escape analysis, all of which read through this
        resolver) confine itself to the bound directories too, not just
        ``get_root_paths``. The synthetic workspace's physical root is the
        *first* bound directory (insertion order) — it deliberately never
        reads ``self._session_workspace.physical_root``, which can be stale
        (``handle_workspace_folders`` only overwrites it on a non-empty push).
        """
        if not self._is_workspace_connected():
            bound = self._bound_root_paths()
            assert bound, "_is_workspace_connected() False but no bound directories are locked"
            disconnected_workspace = SessionWorkspace(
                physical_root=Path(bound[0].path),
                folders={rp.name: Path(rp.path) for rp in bound},
            )
            return LogicalPathResolver(disconnected_workspace)
        return LogicalPathResolver(self._session_workspace)

    # ------------------------------------------------------------------
    # Rollback callback
    # ------------------------------------------------------------------

    async def _run_rollback(self, root: str, target_sha: str) -> None:
        """Roll one bound root's checkpoint mirror back and reset the session.

        Delegates to the same :meth:`RootMirrorManager.rollback` primitive
        the checkpoint-UI-driven :meth:`handle_checkpoint_rollback` uses —
        there is no separate index to rebuild; every document's state is read
        on demand from whichever revision the mirror's working tree now
        reflects. *root* is already a resolved absolute path (the ``rollback``
        tool resolves the agent's logical ``root`` input before calling here).

        Args:
            root: Absolute path of the bound root to roll back.
            target_sha: Mirror commit SHA to roll back to.
        """
        _log.info("Rollback initiated: root=%s target_sha=%s", root, target_sha[:12])
        self._checkpoints.sync_roots()
        await self._checkpoints.mirrors.rollback(root, target_sha)
        # Session identity is owned by the driving window and is unchanged; the
        # rollback only invalidates the in-memory conversation, so reset it.
        self._main_messages = []
        self._replay_subsessions = None
        _log.info("Post-rollback: project %s restored to %s", root, target_sha[:12])

    # ------------------------------------------------------------------
    # Document finalization (accept/review flow)
    # ------------------------------------------------------------------

    async def _finalize_work_product(self, work_product: WorkProduct) -> None:
        """Drive the post-accept flow for a work product whose backlog is empty.

        Called from two places: a critic round that left nothing outstanding
        (``_record_findings``) — there is no ``accept`` field, the verdict is
        derived from the backlog (doc/FINDINGS.md §5) — and, for an author whose
        only reviewer is the user, straight from the loop
        (``_run_user_review_round``).

        **Whether the gate fires at all is the author's own declaration.** Its
        frontmatter ``user_review: true`` says this artifact is worth a human's
        attention; without it the work product is accepted the moment nothing is
        outstanding. That used to be engine policy — every reviewed work product
        was gated and every unreviewed one was not — which meant "does a human
        sign this off?" was answered by whether somebody had paired a critic
        with the author, a question with nothing to do with the artifact.

        **One decision settles the whole set.** Until 2026-09-04 this accepted
        a single document; a work product is several files that were written to
        land together, and accepting them one at a time would permit exactly
        the half-accepted, unbuildable state the unit exists to prevent. The
        user still sees every member — the gate carries the full list — and a
        rejection can name the file that caused it.

        The user's sign-off is skipped in three cases, all of which mean "do not
        stop me for this": the author does not declare ``user_review``,
        autonomous mode (nobody is there to answer), and Edit Control set to
        *Allow All* (the user has already said file changes need no review).
        Either way every member goes straight to ``accepted`` with **no**
        ``review_result`` entry: that entry means "the user decided at the
        gate", and in these cases no gate fired, so writing one would fabricate
        a decision nobody made.

        Otherwise the ``document_review`` approval gate fires once for the set.
        Agreement writes ``review_result`` (approve) then ``accepted`` to every
        member's own project log — that log stays per file, since it is a
        commit history and is correctly per file. Feedback writes
        ``review_result`` (reject) to every member **and mints that feedback as
        one outstanding finding** against the work product, anchored to the
        file the user was looking at when they objected, so the author reaches
        it through the same ``get_findings`` call as every critic finding.

        When the author has **no critic**, approval also closes whatever is left
        outstanding (:meth:`_close_findings_on_approval`) — see there for why
        that does not contradict "only a critic closes a finding".

        The gate also carries the work product's outstanding findings, and the
        user may tick individual ones off as done
        (:meth:`_close_resolved_findings`). That matters on a **rejection**:
        without it, an author whose only reviewer is the user accumulates every
        objection ever raised in the loop, since nothing closes a finding until
        the whole product is finally approved — so round three's author would
        re-read a complaint it fixed in round one.
        """
        members = await self._resolve_members(work_product)
        if not members:
            _log.warning("finalize: work product %s has no resolvable members", work_product.id)
            return

        author = self._author_of(work_product)
        gated = author is not None and author.user_review
        if (
            not gated
            or self._session.effective_autonomous
            or self._session.edit_control == "allow_all"
        ):
            for resolved, project_root in members:
                await asyncio.to_thread(append_accepted, resolved, project_root)
            return

        # What is still outstanding at the moment the gate fires. Non-empty only
        # for a critic-less author: with a critic, this gate is reached only
        # once the backlog is empty. Offering it lets a rejection settle the
        # earlier objections the user now considers done, instead of leaving
        # every one of them outstanding until the whole product is approved.
        open_findings = await self._outstanding_for_gate(work_product)
        approval = await self._gate.fire_approval(
            "document_review",
            artifact_id=work_product.id,
            summary=_review_summary(work_product.paths),
            paths=list(work_product.paths),
            findings=open_findings,
        )
        # Applied before either branch: the user ticked these off while looking
        # at this exact set, and that judgement stands whether they went on to
        # approve the whole thing or reject it over something else.
        await self._close_resolved_findings(work_product, approval.resolved_finding_ids)
        if approval.action == "agree":
            for resolved, project_root in members:
                await asyncio.to_thread(
                    append_review_result, resolved, project_root, decision="approve", comment=""
                )
                await asyncio.to_thread(append_accepted, resolved, project_root)
            if author is not None and not author.critic:
                await self._close_findings_on_approval(work_product)
            return

        for resolved, project_root in members:
            await asyncio.to_thread(
                append_review_result,
                resolved,
                project_root,
                decision="reject",
                comment=approval.feedback,
            )
        findings_dir = self._findings_dir()
        if findings_dir is not None:
            # `artifact_path` is whichever member the user had selected when
            # they rejected; empty means the objection is about the set.
            anchor = approval.artifact_path if approval.artifact_path in work_product.paths else ""
            await asyncio.to_thread(
                record_user_feedback,
                findings_dir,
                work_product.id,
                approval.feedback,
                path=anchor,
                project=work_product.project,
                agent=work_product.agent,
                responsibility_code=work_product.responsibility_code,
            )

    def _author_of(self, work_product: WorkProduct) -> SubAgent | None:
        """The agent that wrote *work_product*, or ``None`` if it is unknown.

        A work product's id carries its author's name, so the frontmatter that
        declares whether this artifact needs a human sign-off is always one
        registry lookup away — no flag has to be threaded through the review
        loop and no engine state has to remember it.

        ``None`` (an agent that has since been renamed or removed) is treated as
        "not gated" by the caller, which fails *open*: the work is accepted
        rather than left waiting at a gate for an author nobody can re-run.
        """
        try:
            return self._registry.get(work_product.agent)
        except AgentLoadError:
            _log.warning(
                "finalize: work product %s names unknown agent %r",
                work_product.id,
                work_product.agent,
            )
            return None

    async def _outstanding_for_gate(self, work_product: WorkProduct) -> list[dict[str, object]]:
        """The still-outstanding findings to show at the approval gate.

        The user cannot act on what they cannot see: a gate that simply says
        "approve or reject" while three of their own earlier objections sit
        unresolved gives them no way to say which are done. Ordered the same way
        as their findings table (:func:`kodo.findings.sort_for_display`), so the
        two read alike.
        """
        findings_dir = self._findings_dir()
        if findings_dir is None:
            return []
        findings = await asyncio.to_thread(read_findings, findings_dir, work_product.id)
        return [dict(f) for f in sort_for_display(outstanding_findings(findings))]

    async def _close_resolved_findings(
        self, work_product: WorkProduct, finding_ids: tuple[str, ...]
    ) -> None:
        """Close the findings the user ticked off at the gate.

        The narrow, explicit counterpart to :meth:`_close_findings_on_approval`:
        that one closes everything on a wholesale approval, this one closes
        exactly what the user named while rejecting over something else.

        **Ids are validated, never trusted.** Only an id that is genuinely
        outstanding on *this* work product is closed, so a stale or malformed
        response cannot reach into another work product's backlog or resurrect
        a finding that is already fixed.
        """
        if not finding_ids:
            return
        findings_dir = self._findings_dir()
        if findings_dir is None:
            return
        current = await asyncio.to_thread(read_findings, findings_dir, work_product.id)
        open_ids = {f["id"] for f in outstanding_findings(current)}
        updates: list[dict[str, object]] = [
            {"id": finding_id, "state": STATE_FIXED}
            for finding_id in finding_ids
            if finding_id in open_ids
        ]
        ignored = [f for f in finding_ids if f not in open_ids]
        if ignored:
            _log.warning(
                "gate response named %d finding(s) not outstanding on %s; ignored: %s",
                len(ignored),
                work_product.id,
                ignored,
            )
        if not updates:
            return
        await asyncio.to_thread(
            apply_findings,
            findings_dir,
            work_product.id,
            reviewer=USER_FEEDBACK_REPORTER,
            updates=updates,
            project=work_product.project,
            agent=work_product.agent,
            responsibility_code=work_product.responsibility_code,
        )
        _log.info("user resolved %d finding(s) at the gate on %s", len(updates), work_product.id)

    async def _close_findings_on_approval(self, work_product: WorkProduct) -> None:
        """Close every outstanding finding when the user approves un-critiqued work.

        The rule everywhere else is that **only a critic closes a finding** — an
        author saying it fixed something is not the same as the fix being
        verified, which is why verification is a separate agent's job
        (doc/FINDINGS.md §3).

        An author with no ``critic:`` has no such agent. Its findings can only
        have come from the user's own rejections at this gate, and the user has
        now looked at the revised work and approved it. That approval *is* the
        verification; there is nobody else to do it. Without this the very first
        rejection would leave a finding outstanding forever — the backlog would
        never empty, and the user's findings table would keep showing a defect
        they had already accepted a fix for.

        Recorded as a review round by ``user``, so the log says who closed them.
        """
        findings_dir = self._findings_dir()
        if findings_dir is None:
            return
        findings = await asyncio.to_thread(read_findings, findings_dir, work_product.id)
        updates: list[dict[str, object]] = [
            {"id": finding["id"], "state": STATE_FIXED}
            for finding in outstanding_findings(findings)
        ]
        if not updates:
            return
        await asyncio.to_thread(
            apply_findings,
            findings_dir,
            work_product.id,
            reviewer=USER_FEEDBACK_REPORTER,
            updates=updates,
            project=work_product.project,
            agent=work_product.agent,
            responsibility_code=work_product.responsibility_code,
        )
        _log.info(
            "user approval closed %d outstanding finding(s) on %s (author has no critic)",
            len(updates),
            work_product.id,
        )

    async def _resolve_members(self, work_product: WorkProduct) -> list[tuple[Path, Path]]:
        """Resolve each member to ``(absolute path, owning project root)``.

        A member that cannot be resolved or sits under no bound root is skipped
        with a warning rather than failing the whole acceptance: the rest of the
        set is still real work the user should be able to sign off on.
        """
        resolver = self._make_resolver(self._orch_session_id)
        members: list[tuple[Path, Path]] = []
        for path in work_product.paths:
            try:
                resolved = resolver.resolve(path)
            except PermissionError:
                _log.warning("finalize: cannot resolve member %r", path)
                continue
            project_root_entry = root_for(self._root_paths(), resolved)
            if project_root_entry is None:
                _log.warning("finalize: member %r is not under any bound root", path)
                continue
            members.append((resolved, Path(project_root_entry.path)))
        return members

    # ------------------------------------------------------------------
    # History rebuild (forwarded to the projector)
    # ------------------------------------------------------------------

    async def full_history(self) -> dict[str, object]:
        """Rebuild the full client-facing feed for a resumed session.

        See :meth:`~._history.HistoryProjector.full_history`.
        """
        return await self._history.full_history()

    async def push_usage_totals(self) -> None:
        """Push this session's current running usage totals to a freshly
        (re)connected client.

        Called once from ``_handle_session_hello`` for every ``hello`` — new
        session, resume, or plain reconnect alike. The running totals
        (``cumulative_input_tokens``/``cumulative_output_tokens``, persisted
        across resume via :class:`~kodo.state.TransientStore`) are not part
        of the ``state`` snapshot (WS_PROTOCOL.md §5.1), so without this the
        client's status line would show stale or zeroed totals until the
        next real LLM call. See :meth:`~._events.EngineEmitters.emit_usage_totals`.
        """
        await self._emitters.emit_usage_totals()

    # ------------------------------------------------------------------
    # Autonomous-mode kill switch + project creation
    # ------------------------------------------------------------------

    async def _disable_autonomous(self) -> None:
        """Disable autonomous mode and notify the client.

        Unlike a user toggle, this is an Guide decision that must take
        effect immediately, so it clears the frozen ``effective_autonomous`` as
        well — any sub-agent spawned later in this same prompt runs interactive.
        """
        self._session.autonomous = False
        self._session.effective_autonomous = False
        self._transient.update(autonomous=False)
        await self._emitters.emit_state()
        await self._sink.send(Envelope.make_event(EVT_AUTONOMOUS_CHANGED, {"autonomous": False}))

    async def handle_project_create(
        self,
        name: str = "",
        path: str | None = None,
        force: bool = False,
        parent: str | None = None,
    ) -> dict[str, object]:
        """Direct (non-tool) entry point backing the ``project.create`` message.

        Used by the VS Code "Create Project" command; shares
        :meth:`_create_project` with the LLM-facing ``scaffold_new_project``
        tool's no-``path`` (creation) branch. In a window with a workspace the
        command sends only *name* (a sibling of the open folders, under the
        physical root). In a window with none it sends *parent* too — the
        folder the user picked to hold the project — which becomes the
        session's physical root first, exactly as the tool's interactive
        bootstrap does with the folder its dialog returns
        (:meth:`_bootstrap_project_interactive`). Neither touches the editor
        window: the user opens the project from the session header. May raise
        :class:`ProjectLayoutError` if *path* is already a Kōdo project and
        *force* is not set — the caller should ask the user to confirm
        and retry with ``force=True``.

        Raises:
            ProjectLayoutError: *parent* is not absolute, or there is neither
                *path*, *parent* nor a physical root to create the project
                under; or *path* is already a project and *force* is not set.
        """
        if not path:
            if parent:
                if not Path(parent).is_absolute():
                    raise ProjectLayoutError(f"'parent' must be an absolute path, got {parent!r}.")
                self._session_workspace.set_physical_root(Path(parent))
            elif self._session_workspace.physical_root is None:
                raise ProjectLayoutError(
                    "There is no folder to create the project in: open a workspace or pick one."
                )
        return await self._create_project(name, path, force)

    async def _create_project(
        self,
        name: str,
        path: str | None = None,
        force: bool = False,
    ) -> dict[str, object]:
        """Scaffold a new project directory and bind it to the session.

        Backs the ``scaffold_new_project`` tool's no-``path`` (creation) branch
        and the ``project.create`` message (the VS Code "Create Project"
        command). When *path* is given it supersedes *name*: the project is
        laid out in that exact directory instead of a slug derived from
        *name*. Otherwise a slug-named directory is created under the session
        workspace root (auto-suffixed on collision). Either way, ``specs/``,
        ``src/``, ``test/`` and ``.kodo/``/``kodo.md`` are laid out via
        :meth:`ProjectLayout.init`, the checkpoint mirror is initialised (done
        by :meth:`RootMirrorManager.prepare`), and the new folder is bound to
        the session by :meth:`_bind_scaffolded_dir`: added to the live root map
        so ``get_root_paths`` sees it immediately, locked, remembered, and made
        the session's working directory.

        The directory is **not** added to the editor window — no
        ``updateWorkspaceFolders``, so no window reload. The client shows it
        as the session's working directory, with a button the user clicks to
        open it in the workspace.

        Args:
            name: Human-readable project name. Used as the root label and,
                when *path* is omitted, as the basis for the on-disk directory
                name. May be empty when *path* is given.
            path: Absolute directory to lay the project out in, superseding
                the slug-derived directory. The directory need not exist yet.
            force: When *path* is given and it is already a Kōdo project,
                lay it out again instead of raising. The user's text in
                ``kodo.md`` is kept. Ignored when *path* is omitted (a freshly
                reserved directory never is one).

        Returns:
            ``{"path": <absolute project dir>, "name": <root label>,
            "open_in_editor": <bool>}`` — ``open_in_editor`` says whether the
            directory is already one of the editor window's workspace folders.

        Raises:
            ValueError: Neither *name* nor *path* was given.
            ProjectLayoutError: *path* is already a Kōdo project and
                *force* is not set.
        """
        name = name.strip()
        if path:
            project_dir = Path(path)
            await asyncio.to_thread(ProjectLayout(project_dir).init, force=force)
        else:
            if not name:
                raise ValueError("create_project requires a non-empty 'name' or 'path'.")
            parent = self._session_workspace.physical_root
            # Every caller of this branch has already established a workspace
            # root (an existing workspace, or a bootstrap flow that just set
            # one) — see _has_workspace()/_bootstrap_project*. Asserting here
            # turns a violation of that invariant into a loud failure instead
            # of a silent, wrong directory.
            assert parent is not None, "create_project's no-path branch reached with no root"
            slug = _slugify_project_name(name)
            project_dir = await asyncio.to_thread(self._reserve_project_dir, parent, slug)
            await asyncio.to_thread(ProjectLayout(project_dir).init)

        folders = self._session_workspace.folders
        label = name if name and name not in folders else project_dir.name
        label, open_in_editor = await self._bind_scaffolded_dir(project_dir, label)
        _log.info(
            "scaffold_new_project: created %s (label=%r, open_in_editor=%s)",
            project_dir,
            label,
            open_in_editor,
        )
        return {"path": str(project_dir), "name": label, "open_in_editor": open_in_editor}

    async def _bind_scaffolded_dir(self, project_dir: Path, label: str) -> tuple[str, bool]:
        """Bind a freshly scaffolded directory to this session.

        The single place both :meth:`_create_project` and :meth:`_init_project`
        finish: it makes the directory one of the session's roots without
        touching the editor window.

        * **Live roots.** Unless the directory is already one of them, it is
          added to the live folder map under *label* (before the mirror is
          prepared, so the mirror's known-roots set includes it) and recorded
          in :attr:`_unopened_folders`, so later ``workspace.folders`` pushes
          from a window that does not show it keep it.
        * **Lock.** Locked immediately and unconditionally
          (:meth:`~kodo.state.TransientStore.lock_workspace_path`) — not gated
          on its first real mutating-tool commit, unlike every other root.
        * **Remembered shape.** The directory joins the remembered folder map,
          and the live physical root is remembered too. No window push will
          ever carry this directory until the user opens it, and the
          disconnected fallback (:meth:`_bound_root_paths`) reads the
          remembered map — without this a scaffold into a folder-less window
          (whose remembered root is still empty) would read as locked,
          disconnected and rootless at once.
        * **Working directory.** Persisted
          (:meth:`~kodo.state.TransientStore.set_working_dir`) and pushed with
          the ``state`` event.

        Args:
            project_dir: The scaffolded directory.
            label: Root label to register it under when it is not yet a root.

        Returns:
            ``(label, open_in_editor)`` — the label the directory is bound
            under (an existing root keeps its own), and whether it is already
            one of the editor window's own workspace folders (a live root not
            merely held by :attr:`_unopened_folders`).
        """
        resolved = project_dir.resolve()
        folders = self._session_workspace.folders
        existing = next(
            (name for name, path in folders.items() if path.resolve() == resolved), None
        )
        open_in_editor = existing is not None and existing not in self._unopened_folders
        if existing is None:
            folders[label] = project_dir
            self._session_workspace.set_folders(folders)
            self._unopened_folders[label] = project_dir
        else:
            label = existing

        self._checkpoints.sync_roots()
        await self._checkpoints.mirrors.prepare(project_dir)
        self._transient.lock_workspace_path(str(resolved))

        remembered = dict(self._transient.workspace_folders)
        if all(Path(path).resolve() != resolved for path in remembered.values()):
            key = label
            suffix = 1
            while key in remembered:
                suffix += 1
                key = f"{label} ({suffix})"
            remembered[key] = str(project_dir)
        root = self._session_workspace.physical_root
        self._transient.update(
            workspace_physical_root=str(root) if root is not None else None,
            workspace_folders=remembered,
        )
        self._transient.set_working_dir(str(project_dir), label)
        self._refresh_workspace_state()
        await self._emitters.emit_state()
        return label, open_in_editor

    @staticmethod
    def _reserve_project_dir(parent: Path, slug: str) -> Path:
        """Pick a free child directory of *parent* and create it (blocking)."""
        project_dir = _unique_child_dir(parent, slug)
        project_dir.mkdir(parents=True)
        return project_dir

    async def _init_project(self, path: str) -> dict[str, object]:
        """Augment an existing directory with Kodo's project layout and git mirror.

        Backs the ``scaffold_new_project`` tool's "existing directory" branch
        (called with a ``path``). Unlike :meth:`_create_project`, *path* must
        already exist: :meth:`ProjectLayout.init_existing` judges it empty
        when it holds no entries besides dotfiles/dot-directories (``.git/``,
        ``.gitignore``, ...), and only then lays out ``specs/``, ``src/`` and
        ``test/`` — a non-empty directory keeps its existing content
        untouched. When *path* is already a Kodo project (it has a
        ``.kodo/checkpoints/``), this is a no-op success: nothing on disk is touched, and
        the returned ``already_scaffolded`` flag tells the caller to report
        that scaffolding was already in place rather than treat it as an
        error. Otherwise ``.kodo/``/``kodo.md`` and the checkpoint git mirror
        (with its mandatory baseline commit, via
        ``RootMirrorManager.prepare``) are created. Either way — including
        the already-scaffolded no-op case, since both are idempotent — the
        directory is bound by :meth:`_bind_scaffolded_dir`, exactly as a
        created one is, and becomes the session's working directory. An
        already-registered root keeps its label; nothing is added to the
        editor window.

        Args:
            path: Absolute path of the existing directory to augment.

        Returns:
            ``{"path": <absolute project dir>, "name": <root label>,
            "scaffolded": <bool, whether specs/src/test were created>,
            "already_scaffolded": <bool, whether path was already a project
            and nothing was done>, "open_in_editor": <bool>}``.

        Raises:
            ProjectLayoutError: *path* does not exist or is not a directory.
        """
        project_dir = Path(path)
        scaffolded, already_scaffolded = await asyncio.to_thread(
            ProjectLayout(project_dir).init_existing
        )
        label, open_in_editor = await self._bind_scaffolded_dir(project_dir, project_dir.name)
        _log.info(
            "scaffold_new_project: augmented %s (scaffolded=%s, already_scaffolded=%s, "
            "open_in_editor=%s, label=%r)",
            project_dir,
            scaffolded,
            already_scaffolded,
            open_in_editor,
            label,
        )
        return {
            "path": str(project_dir),
            "name": label,
            "scaffolded": scaffolded,
            "already_scaffolded": already_scaffolded,
            "open_in_editor": open_in_editor,
        }

    async def _bootstrap_project(self, name: str = "") -> dict[str, object]:
        """Create a project when no workspace exists yet, mode-appropriately.

        Backs ``EngineServices.bootstrap_project`` (called by the
        ``scaffold_new_project`` tool when the agent supplies no ``path`` and
        :meth:`_has_workspace` is ``False`` — regardless of whether ``name``
        was given). Autonomous sessions never prompt anyone; interactive
        sessions ask the user to pick a workspace-home folder.
        """
        if self._session.effective_autonomous:
            return await self._bootstrap_project_autonomous(name)
        return await self._bootstrap_project_interactive(name)

    async def _bootstrap_project_autonomous(self, name: str) -> dict[str, object]:
        """Resolve a project name and create it under ``~/kodo-projects/``.

        Uses the agent-supplied *name* if given; otherwise tries the titler
        (:func:`kodo.titling.generate_project_name`, fed the current prompt's
        text), falling back to the literal name ``"project"`` if that's
        unavailable, fails, or produces something degenerate — an autonomous
        run must never block on this. Sets the session's physical root to
        ``~/kodo-projects/`` (creating it if needed) and delegates to
        :meth:`_create_project`, which reserves a slug-named child directory
        under it — identical placement logic to every other project-creation
        path once a workspace root is known.
        """
        resolved = name.strip()
        if not resolved and self._current_prompt_text:
            try:
                raw = await generate_project_name(self._current_prompt_text)
                resolved = (_sanitize_short_name(raw) if raw else None) or ""
            except Exception:
                _log.exception("Autonomous project-name generation failed")
        resolved = resolved or "project"
        parent = Path.home() / "kodo-projects"
        await asyncio.to_thread(parent.mkdir, parents=True, exist_ok=True)
        self._session_workspace.set_physical_root(parent)
        _log.info("Bootstrapping autonomous project %r under %s", resolved, parent)
        return await self._create_project(resolved)

    async def _bootstrap_project_interactive(self, name: str) -> dict[str, object]:
        """Ask the user for a workspace-home folder, then create the project
        as a named subdirectory inside it.

        Fires :meth:`~kodo.runtime._gates.GateOrchestrator.fire_choose_project_folder`
        (an "open directory" native dialog — no separate confirmation step,
        since a freshly reserved child directory can never collide with
        anything already there) and, on success, sets the picked folder as
        the session's physical root and delegates to :meth:`_create_project`
        — identical placement logic to every other project-creation path
        once a workspace root is known: a slug-named child directory
        reserved under it, never the picked folder itself.
        """
        response = await self._gate.fire_choose_project_folder()
        if response.error:
            return {"error": response.error}
        self._session_workspace.set_physical_root(Path(response.path))
        return await self._create_project(name.strip() or "project")
