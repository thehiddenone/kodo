"""The ``EngineHost`` protocol — the typed seam between the engine's mixins.

:class:`~._core.WorkflowEngine` is assembled from behaviour mixins (worker
loop, LLM plumbing, turn loop, sub-agent dispatch, crash resume) that share
one instance's state. Every mixin method annotates ``self: EngineHost`` (the
mypy-documented mixin pattern), so this protocol is the single, explicit map
of the state and cross-module methods the mixins may touch. If a mixin needs
something not listed here, add it here first — that keeps the coupling
visible instead of implicit.

The narrow, per-collaborator host protocols (:class:`~._compaction.CompactorHost`,
:class:`~._titling.TitlerHost`, :class:`~._checkpointing.CheckpointHost`) live
next to their collaborators; this one is only for the mixins.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from kodo.agents import PHASE_INITIAL, AgentRegistry, SubAgent
from kodo.common import ApiKeyProvider, MessageSink
from kodo.findings import RoundSummary
from kodo.llms import (
    LaunchChoice,
    LLMGateway,
    LLMPlugin,
    LLMRouting,
    Message,
    ToolCallEvent,
    ToolCallLogger,
    ToolSpec,
    UnrecoverableError,
)
from kodo.project import WorkspaceLayout
from kodo.security import SecurityLayer
from kodo.state import ScreeningRecord, TransientStore
from kodo.tools import PathResolver, RootPath, ToolDispatcher
from kodo.workproducts import WorkProduct

from .._checkpoints import CheckpointRef
from .._gates import GateOrchestrator
from .._llm_selection import LlmSelection
from .._session import SessionState
from .._session_params import ParamsSnapshot
from ._agent_review import AgentReviewHandoff
from ._checkpointing import CheckpointCoordinator
from ._compaction import ContextCompactor
from ._events import EngineEmitters
from ._expert import SecurityExpert
from ._prompt_context import PromptContext
from ._services import _EngineServices
from ._session_notes import SessionNotes
from ._shared import (
    _FALLBACK_AGENT_NAME,
    DEFAULT_SILENT_LOOP_TEXTS,
    Nudge,
    RedFlag,
    SilentLoopTexts,
    StallDecision,
    TurnSignal,
)
from ._titling import SessionTitler


class EngineHost(Protocol):
    """Shared state + cross-module methods available to every engine mixin."""

    # -- injected collaborators / infrastructure ------------------------------
    _sink: MessageSink
    _gate: GateOrchestrator
    _key_provider: ApiKeyProvider
    _get_settings: Callable[[], dict[str, object]]
    _get_default_settings: Callable[[], dict[str, object]]
    _transient: TransientStore
    _workspace_layout: WorkspaceLayout
    _gateway: LLMGateway
    _registry: AgentRegistry
    _security: SecurityLayer
    _services: _EngineServices
    _emitters: EngineEmitters
    _compactor: ContextCompactor
    _titler: SessionTitler
    _checkpoints: CheckpointCoordinator
    _agent_review: AgentReviewHandoff
    _prompt_context: PromptContext
    _session_notes: SessionNotes
    _security_expert: SecurityExpert

    # -- mutable session state -------------------------------------------------
    _queue: asyncio.Queue[dict[str, object]]
    _session: SessionState
    _main_messages: list[Message]
    _current_prompt_text: str
    _orch_session_id: str
    _current_vendor: str | None
    _replay_subsessions: list[dict[str, object]] | None
    _resume_subsession_pending: bool
    _last_thinking_base_llm: str | None
    _top_agent_turn_seq: int
    _stuck_watchdog_task: asyncio.Task[None] | None
    _stuck_streak: bool
    _cycle_streak: bool
    _think_tag_streak: bool
    _tool_call_cycle_streak: bool
    _repeat_streak: bool
    _subsession_crash_recovered: bool
    _turn_halt_notice: str | None

    # -- core helpers (defined in _core) ---------------------------------------
    def _agent_available(self, name: str) -> bool: ...

    def _freeze_effective_modes(self) -> None: ...

    async def _finalize_work_product(self, work_product: WorkProduct) -> None: ...

    def _make_resolver(self, session_id: str) -> PathResolver: ...

    def _root_paths(self) -> tuple[RootPath, ...]: ...

    def _has_workspace(self) -> bool: ...

    @staticmethod
    def _util_paths() -> dict[str, Path]: ...

    # -- LLM binding (defined in _binding) ---------------------------------------
    def _bound_selection(self) -> LlmSelection | None: ...

    def _pending_selection(self) -> LlmSelection | None: ...

    def _effective_settings(self) -> dict[str, object]: ...

    def _selection_settings(self) -> dict[str, object]: ...

    def _launch_choice_for(self, model_key: str) -> LaunchChoice | None: ...

    def _lease_holder(self) -> str: ...

    def _llama_command_for(self, model_key: str) -> tuple[str, ...] | None: ...

    def _release_llama_lease(self) -> None: ...

    async def _bind_for_prompt(self) -> bool: ...

    async def handle_llm_selection_capture(self) -> bool: ...

    def _refresh_llm_state(self) -> None: ...

    def _params_snapshot(self) -> ParamsSnapshot: ...

    # -- LLM plumbing (defined in _llm) -----------------------------------------
    def _resolve_model_key(self, capability: str) -> str: ...

    async def _resolve_plugin(
        self, capability: str, force_model_key: str | None = None
    ) -> tuple[LLMPlugin, str, LLMRouting]: ...

    def _llm_logs_dir(self) -> Path: ...

    def _current_base_llm(self) -> str: ...

    def _thinking_kwargs(self, routing: LLMRouting) -> dict[str, object]: ...

    def _thinking_level_for_model(self, base_llm: str, prefer: str | None) -> str: ...

    async def _sync_thinking_level_to_model(self) -> None: ...

    async def handle_thinking_level_set(self, value: str) -> bool: ...

    def _sampling_kwargs(self, routing: LLMRouting) -> dict[str, object]: ...

    async def handle_sampling_set(
        self, model: str, values: dict[str, object]
    ) -> tuple[bool, dict[str, float | int | list[str]]]: ...

    async def _run_silent_return_turn(
        self,
        routing: LLMRouting,
        plugin: LLMPlugin,
        model_id: str,
        agent: SubAgent,
        messages: list[Message],
    ) -> tuple[dict[str, object] | None, str]: ...

    async def _run_silent_tool_loop_turn(
        self,
        routing: LLMRouting,
        plugin: LLMPlugin,
        model_id: str,
        agent: SubAgent,
        messages: list[Message],
        dispatcher: ToolDispatcher,
        deadline: float | None = None,
        max_rounds: int = 60,
        on_round_text: Callable[[str], Awaitable[None]] | None = None,
        texts: SilentLoopTexts = DEFAULT_SILENT_LOOP_TEXTS,
        llm_seconds: float | None = None,
    ) -> dict[str, object] | None: ...

    def _top_agent_name(self) -> str: ...

    def _top_agent_capability(self) -> str: ...

    # -- worker (defined in _worker) --------------------------------------------
    async def _handle_input_no_agent(self, name: str, text: str) -> None: ...

    async def _end_rejected_turn(self, exc: UnrecoverableError) -> None: ...

    async def _recover_crashed_subsession(self, exc: BaseException) -> dict[str, object] | None: ...

    def _enqueue_subsession_crash_report(
        self, active: dict[str, object], exc: BaseException
    ) -> None: ...

    # -- turn loop (defined in _turns) -------------------------------------------
    async def _run_top_agent(
        self,
        agent_name: str,
        text: str,
        attachments: list[str] | None = None,
        nudge_detail: dict[str, object] | None = None,
    ) -> None: ...

    async def _report_turn_halt(self) -> None: ...

    async def _store_attachments(
        self, paths: list[str]
    ) -> tuple[list[dict[str, str]], list[str]]: ...

    def _persist_main_messages(self, top_agent: str) -> Callable[[list[Message]], None]: ...

    async def _run_agent_turn(
        self,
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
    ) -> tuple[list[Message], list[Path]]: ...

    @staticmethod
    def _thinking_block(thinking: str, signature: str | None) -> dict[str, object]: ...

    @staticmethod
    def _tool_use_block(tc: ToolCallEvent) -> dict[str, object]: ...

    def _partial_assistant_message(
        self,
        text_parts: list[str],
        thinking_parts: list[str],
        thinking_signature: str | None,
        tool_calls: list[ToolCallEvent],
    ) -> Message | None: ...

    async def _dispatch_tool_calls(
        self,
        calls: list[tuple[str, str, dict[str, object]]],
        tool_dispatch: Callable[[str, dict[str, object], str, bool], Awaitable[str]],
        tool_desc: dict[str, str],
        tool_logger: ToolCallLogger,
        agent_name: str,
        recovered_ids: set[str] | None = None,
    ) -> list[dict[str, object]]: ...

    async def _dispatch_one_tool_call(
        self,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, object],
        *,
        tool_dispatch: Callable[[str, dict[str, object], str, bool], Awaitable[str]],
        tool_desc: dict[str, str],
        tool_logger: ToolCallLogger,
        agent_name: str,
        recovered: bool,
    ) -> str: ...

    async def _finalize_tool_result(
        self,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, object],
        result_text: str,
        checkpoint: CheckpointRef | None = None,
        agent_name: str = _FALLBACK_AGENT_NAME,
    ) -> str: ...

    def _make_dispatcher(
        self,
        agent_name: str,
        session_id: str,
        deadline: float | None = None,
        findings_key: str = "",
    ) -> ToolDispatcher: ...

    # -- sub-agent dispatch (defined in _subagents) --------------------------------
    def _assert_can_spawn(self, caller: str, *names: str) -> None: ...

    def _critic_for(self, name: str) -> str: ...

    def _user_reviews(self, name: str) -> bool: ...

    def _scoped_task_input(self, name: str, task_input: dict[str, object]) -> dict[str, object]: ...

    def _takes_responsibility(self, name: str) -> bool: ...

    def _responsibility_code(self, name: str, task_input: dict[str, object]) -> str: ...

    async def _spawn_subagent(
        self,
        name: str,
        task_input: dict[str, object],
        findings_key: str = "",
        phase: str = PHASE_INITIAL,
    ) -> dict[str, object]: ...

    async def _run_review_loop(
        self,
        author_name: str,
        critic_name: str,
        task_input: dict[str, object],
        max_rounds: int | None,
    ) -> dict[str, object]: ...

    async def _run_review_round(
        self,
        critic_name: str,
        work_product: WorkProduct,
        iteration: int = 1,
        max_rounds: int = 5,
    ) -> tuple[str, RoundSummary]: ...

    async def _run_user_review_round(
        self, work_product: WorkProduct, iteration: int, max_rounds: int
    ) -> tuple[str, RoundSummary]: ...

    async def _emit_review_findings(
        self,
        work_product: WorkProduct,
        *,
        reviewer: str,
        iteration: int,
        max_rounds: int,
    ) -> None: ...

    async def _run_unreviewed_author(
        self, name: str, task_input: dict[str, object]
    ) -> dict[str, object]: ...

    async def _existing_work_product(
        self, author_name: str, responsibility_code: str
    ) -> WorkProduct | None: ...

    async def _record_work_product(
        self,
        author_name: str,
        responsibility_code: str,
        paths: list[str],
        output: dict[str, object] | None = None,
    ) -> WorkProduct | None: ...

    def _role_map(
        self, agent_name: str, paths: list[str], output: dict[str, object]
    ) -> dict[str, list[str]]: ...

    async def _resolve_input_paths(
        self,
        agent_name: str,
        *,
        responsibility_code: str = "",
        under_review: WorkProduct | None = None,
        caller_paths: object = None,
    ) -> tuple[dict[str, str], tuple[str, ...]]: ...

    def _resolution_project(self, under_review: WorkProduct | None) -> str: ...

    def _project_root(self, project: str) -> Path | None: ...

    def _component_map(
        self, agent_name: str, paths: list[str], output: dict[str, object]
    ) -> dict[str, str]: ...

    async def _record_components(
        self, agent_name: str, project: str, output: dict[str, object]
    ) -> None: ...

    @staticmethod
    def _missing_inputs_result(agent_name: str, missing: tuple[str, ...]) -> dict[str, object]: ...

    @staticmethod
    def _crashed_subsession_result(agent_name: str, exc: BaseException) -> dict[str, object]: ...

    def _findings_dir(self) -> Path | None: ...

    def _plan_dir(self) -> Path | None: ...

    def _is_planner(self, name: str) -> bool: ...

    async def _initialize_plan(self, name: str, output: dict[str, object]) -> None: ...

    async def _findings_snapshot(self, key: str) -> dict[str, str]: ...

    async def _work_product_status(self, work_product: WorkProduct) -> str: ...

    async def _member_status(self, path: str, key: str) -> str: ...

    async def _record_findings(
        self, reviewer: str, output: dict[str, object], key: str
    ) -> None: ...

    async def _drive_subsession(
        self,
        name: str,
        subsession_id: str,
        messages: list[Message],
        findings_key: str = "",
        phase: str = PHASE_INITIAL,
    ) -> dict[str, object]: ...

    async def _open_subsession(
        self, name: str, subsession_id: str, task_content: str = ""
    ) -> None: ...

    async def _close_subsession(
        self, name: str, subsession_id: str, output: dict[str, object]
    ) -> None: ...

    async def _abort_active_subsession(self) -> None: ...

    async def _replay_next_subsession(
        self, name: str, findings_key: str = "", phase: str = PHASE_INITIAL
    ) -> dict[str, object]: ...

    def _display_name(self, agent_name: str) -> str: ...

    @staticmethod
    def _render_task_input(
        task_input: dict[str, object], input_schema: dict[str, object] | None = None
    ) -> str: ...

    # -- crash resume (defined in _resume) ------------------------------------------
    def _has_dangling_tool_use(self) -> bool: ...

    def _persist_interrupted_turn(self, top_agent: str) -> None: ...

    def _answer_open_tool_calls(self, top_agent: str, reason: str) -> None: ...

    def _last_top_agent(self) -> str: ...

    async def _resume_main_turn(self) -> None: ...

    @staticmethod
    def _interrupted_tool_result(
        tool_use_id: str,
        tool_name: str,
        reason: str = "restart",
        screening: ScreeningRecord | None = None,
    ) -> dict[str, object]: ...

    def _build_replay_ledger(self) -> list[dict[str, object]]: ...

    # -- stuck-agent watchdog (defined in _watchdog) ---------------------------------
    def _make_stall_handler(
        self,
        *,
        agent_name: str,
        routing: LLMRouting,
        is_top_agent_turn: bool,
        subsession_id: str | None = None,
        dispatcher: ToolDispatcher | None = None,
    ) -> Callable[[TurnSignal], Awaitable[StallDecision]]: ...

    def _make_progress_handler(self, *, is_top_agent_turn: bool) -> Callable[[], None] | None: ...

    async def _persist_nudge(
        self,
        *,
        agent_name: str,
        subsession_id: str | None,
        nudge: Nudge,
        role: str,
    ) -> Message: ...

    async def _persist_stuck_critical(
        self, *, agent_name: str, flags: list[RedFlag], display_name: str
    ) -> None: ...

    def _schedule_top_agent_turn_alarm(
        self, agent_name: str, display_name: str, flags: list[RedFlag]
    ) -> None: ...

    # -- mid-stream cyclic-thinking detector (defined in _watchdog) ------------------
    def _make_cyclic_thinking_handler(
        self,
        *,
        agent_name: str,
        routing: LLMRouting,
        is_top_agent_turn: bool,
        subsession_id: str | None = None,
    ) -> Callable[[str], Awaitable[StallDecision]] | None: ...

    async def _persist_cyclic_thinking_critical(
        self, *, agent_name: str, display_name: str, preview: str
    ) -> None: ...

    # -- mid-stream think-in-tool-call detector (defined in _watchdog) ---------------
    def _make_think_in_tool_call_handler(
        self,
        *,
        agent_name: str,
        is_top_agent_turn: bool,
        subsession_id: str | None = None,
    ) -> Callable[[str], Awaitable[StallDecision]]: ...

    async def _persist_think_in_tool_call_critical(
        self, *, agent_name: str, display_name: str, tool_name: str
    ) -> None: ...

    # -- mid-stream tool-call-argument cyclic detector (defined in _watchdog) --------
    def _make_tool_call_cyclic_handler(
        self,
        *,
        agent_name: str,
        routing: LLMRouting,
        is_top_agent_turn: bool,
        subsession_id: str | None = None,
    ) -> Callable[[str], Awaitable[StallDecision]] | None: ...

    def _make_repeated_tool_call_handler(
        self,
        *,
        agent_name: str,
        routing: LLMRouting,
        is_top_agent_turn: bool,
        subsession_id: str | None = None,
    ) -> Callable[[str], Awaitable[StallDecision]] | None: ...

    async def _persist_tool_call_cyclic_critical(
        self, *, agent_name: str, display_name: str, preview: str
    ) -> None: ...

    async def _persist_repeated_tool_call_critical(
        self, *, agent_name: str, preview: str
    ) -> None: ...
