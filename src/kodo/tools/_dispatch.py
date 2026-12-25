"""Unified tool dispatch — one surface for every agent.

There is no guide-vs-leaf split: every agent (the guide
included) is granted exactly the tools its frontmatter declares, and every
tool call — whoever makes it — is routed through a single
:class:`ToolDispatcher` to the matching :class:`~kodo.tools.Tool` subclass.

:func:`tools_for_agent` resolves an agent's declared tool *names* to the
``ToolSpec`` objects passed to the LLM, skipping any name that has no tool
class here (forward-compatibility with spec-only placeholders). Two names are
resolved *dynamically* instead — ``run_subagent`` expands into one
``run_subagent_<name>`` tool per invocable sub-agent, and ``return_result`` is
bound to the running agent's own output schema — so callers pass those in
through the ``replacements`` map; :func:`kodo.runtime.agent_tool_specs` is the
one place that builds it.

:func:`canonical_tool_call` is the inverse: it maps a ``run_subagent_<name>``
call back to the canonical ``run_subagent`` shape before anything else in the
engine sees it, so gating, checkpointing, logging, tool-call cards, and
crash-resume all keep working against one stable tool name.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path

from kodo.common import ScreeningClass
from kodo.project import session_temp_dir
from kodo.toolspecs import (
    ADD_LOCAL_LLM_QUANT,
    ASK_USER,
    CHECK_NOTES,
    CHECK_SECURITY_NOTES,
    COPY_BUILTIN_AGENT,
    CREATE_DIRECTORY,
    CREATE_FILE,
    CREATE_NOTE,
    CREATE_SECURITY_NOTE,
    DISABLE_AUTONOMOUS_MODE,
    EDIT_AGENT,
    EDIT_FILE,
    FILESYSTEM,
    FINALIZE_PROJECT,
    FIND_FILES,
    FIND_TEXT_IN_FILES,
    GET_FINDINGS,
    GET_PLAN,
    GET_ROOT_PATHS,
    GET_WEB_SEARCH_STATE,
    GUIDED_DEV_STATUS,
    INTENT_KEY,
    LINT_AGENT,
    LIST_AGENTS,
    LIST_LOCAL_LLMS,
    LIST_TOOLS,
    MAX_ROUNDS_KEY,
    NO_PROJECT_ERROR,
    PLAN_STEP_FORWARD,
    QUERY_SEARCH_ENGINE,
    READ_AGENT,
    READ_ATTACHMENT,
    READ_FILE,
    READ_GGUF_HEADER,
    READ_HF_MODEL,
    READ_WEBPAGE,
    REMAINING_TIME,
    REPORT_AGENT_REVIEW,
    RETURN_RESULT,
    ROLLBACK,
    RUN_COMMAND,
    RUN_SUBAGENT,
    SCAFFOLD_NEW_PROJECT,
    SET_MTP_HEADS,
    TOOLCHAIN_BUILD,
    TOOLCHAIN_DEPS,
    UPDATE_WEB_SEARCH_STATE,
    USE_SKILL,
    VALIDATE_AGENT,
    WAIT,
    WEB_SEARCH,
    WRITE_AGENT,
    ToolSpec,
    requires_intent,
    subagent_from_tool_name,
)

from ._add_local_llm_quant import AddLocalLlmQuantTool
from ._ask_user import AskUserTool
from ._check_notes import CheckNotesTool
from ._check_security_notes import CheckSecurityNotesTool
from ._context import (
    EngineServices,
    GateLike,
    PermissionPartLike,
    SecurityDecisionLike,
    SecurityLike,
    SessionLike,
    ToolContext,
)
from ._copy_builtin_agent import CopyBuiltinAgentTool
from ._create_directory import CreateDirectoryTool
from ._create_file import CreateFileTool
from ._create_note import CreateNoteTool
from ._create_security_note import CreateSecurityNoteTool
from ._disable_autonomous_mode import DisableAutonomousModeTool
from ._edit_agent import EditAgentTool
from ._edit_file import EditFileTool, compute_new_content
from ._edit_review import should_review_edit
from ._expert_api import ReadPolicy, SecurityReviewLike
from ._filesystem import FilesystemTool
from ._finalize_project import FinalizeProjectTool
from ._find_files import FindFilesTool
from ._find_text_in_files import FindTextInFilesTool
from ._get_findings import GetFindingsTool
from ._get_plan import GetPlanTool
from ._get_root_paths import GetRootPathsTool
from ._get_web_search_state import GetWebSearchStateTool
from ._guided_dev_status import GuidedDevStatusTool
from ._lint_agent import LintAgentTool
from ._list_agents import ListAgentsTool
from ._list_local_llms import ListLocalLlmsTool
from ._list_tools import ListToolsTool
from ._paths import PathResolver, resolve_within
from ._permission import ask_permission, denied_by_user
from ._plan_step_forward import PlanStepForwardTool
from ._protected import is_writing_file_tool, protected_paths, protected_target
from ._query_search_engine import QuerySearchEngineTool
from ._read_agent import ReadAgentTool
from ._read_attachment import ReadAttachmentTool
from ._read_file import ReadFileTool
from ._read_gguf_header import ReadGgufHeaderTool
from ._read_hf_model import ReadHfModelTool
from ._read_webpage import ReadWebpageTool
from ._remaining_time import RemainingTimeTool
from ._report_agent_review import ReportAgentReviewTool
from ._return_result import ReturnResultTool
from ._rollback import RollbackTool
from ._run_command import RunCommandTool, resolve_command_run
from ._run_subagent import RunSubagentTool
from ._scaffold_new_project import ScaffoldNewProjectTool
from ._screening import ScreeningFlow, plan_screening
from ._screening_api import CommandScreeningLike
from ._set_mtp_heads import SetMtpHeadsTool
from ._tool import Tool
from ._toolchain_build import ToolchainBuildTool
from ._toolchain_deps import ToolchainDepsTool
from ._update_web_search_state import UpdateWebSearchStateTool
from ._use_skill import UseSkillTool
from ._validate_agent import ValidateAgentTool
from ._wait import WaitTool
from ._web_search import WebSearchTool
from ._write_agent import WriteAgentTool

__all__ = [
    "DISPATCHABLE_TOOLS_BY_NAME",
    "ToolDispatcher",
    "canonical_tool_call",
    "tools_for_agent",
]

_log = logging.getLogger(__name__)

# Single source of truth pairing each dispatchable ToolSpec with its Tool class.
# Adding a tool means adding one (spec, Tool-subclass) row here.
_TOOL_CLASSES: tuple[tuple[ToolSpec, type[Tool]], ...] = (
    (READ_FILE, ReadFileTool),
    (READ_ATTACHMENT, ReadAttachmentTool),
    (READ_WEBPAGE, ReadWebpageTool),
    (LIST_LOCAL_LLMS, ListLocalLlmsTool),
    (READ_HF_MODEL, ReadHfModelTool),
    (READ_GGUF_HEADER, ReadGgufHeaderTool),
    (ADD_LOCAL_LLM_QUANT, AddLocalLlmQuantTool),
    (SET_MTP_HEADS, SetMtpHeadsTool),
    (QUERY_SEARCH_ENGINE, QuerySearchEngineTool),
    (ASK_USER, AskUserTool),
    (FILESYSTEM, FilesystemTool),
    (EDIT_FILE, EditFileTool),
    (CREATE_FILE, CreateFileTool),
    (CREATE_DIRECTORY, CreateDirectoryTool),
    (RUN_COMMAND, RunCommandTool),
    (GET_ROOT_PATHS, GetRootPathsTool),
    (FIND_FILES, FindFilesTool),
    (FIND_TEXT_IN_FILES, FindTextInFilesTool),
    (GUIDED_DEV_STATUS, GuidedDevStatusTool),
    (GET_FINDINGS, GetFindingsTool),
    (GET_PLAN, GetPlanTool),
    (PLAN_STEP_FORWARD, PlanStepForwardTool),
    (RUN_SUBAGENT, RunSubagentTool),
    (RETURN_RESULT, ReturnResultTool),
    (ROLLBACK, RollbackTool),
    (FINALIZE_PROJECT, FinalizeProjectTool),
    (DISABLE_AUTONOMOUS_MODE, DisableAutonomousModeTool),
    (SCAFFOLD_NEW_PROJECT, ScaffoldNewProjectTool),
    (TOOLCHAIN_BUILD, ToolchainBuildTool),
    (TOOLCHAIN_DEPS, ToolchainDepsTool),
    (WEB_SEARCH, WebSearchTool),
    (GET_WEB_SEARCH_STATE, GetWebSearchStateTool),
    (UPDATE_WEB_SEARCH_STATE, UpdateWebSearchStateTool),
    (WAIT, WaitTool),
    (REMAINING_TIME, RemainingTimeTool),
    (USE_SKILL, UseSkillTool),
    (CREATE_NOTE, CreateNoteTool),
    (CHECK_NOTES, CheckNotesTool),
    (CREATE_SECURITY_NOTE, CreateSecurityNoteTool),
    (CHECK_SECURITY_NOTES, CheckSecurityNotesTool),
    (LIST_AGENTS, ListAgentsTool),
    (READ_AGENT, ReadAgentTool),
    (LIST_TOOLS, ListToolsTool),
    (COPY_BUILTIN_AGENT, CopyBuiltinAgentTool),
    (WRITE_AGENT, WriteAgentTool),
    (EDIT_AGENT, EditAgentTool),
    (VALIDATE_AGENT, ValidateAgentTool),
    (LINT_AGENT, LintAgentTool),
    (REPORT_AGENT_REVIEW, ReportAgentReviewTool),
)

_CLASSES_BY_NAME: dict[str, type[Tool]] = {spec.name: cls for spec, cls in _TOOL_CLASSES}

# Every tool with an implementation, keyed by name. Consumed by tools_for_agent
# to build each agent's LLM-facing tool list.
DISPATCHABLE_TOOLS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec, _ in _TOOL_CLASSES}


def tools_for_agent(
    tool_names: frozenset[str],
    replacements: Mapping[str, Sequence[ToolSpec]] | None = None,
) -> list[ToolSpec]:
    """Resolve an agent's declared tool names to the ``ToolSpec``s the LLM sees.

    Names with no tool class (spec-only placeholders) are silently skipped,
    matching the prompt/surface contract.

    Args:
        tool_names: The agent's frontmatter ``tools:`` set (e.g. ``agent.tools``).
        replacements: Declared name → the specs that stand in for it, for the
            two tools whose real schema is only knowable per-agent:
            ``run_subagent`` (one ``run_subagent_<name>`` variant per invocable
            sub-agent) and ``return_result`` (bound to this agent's output
            schema). A name mapped to an empty sequence is dropped entirely —
            that is how an agent granted ``run_subagent`` with an empty
            allow-list ends up with no spawning tool at all, rather than one it
            could never use. Names absent from the map resolve normally.
            :func:`kodo.runtime.agent_tool_specs` builds it.

    Returns:
        list[ToolSpec]: Specs to pass to the LLM, in catalog order.
    """
    replacements = replacements or {}
    specs: list[ToolSpec] = []
    for name in tool_names:
        if name in replacements:
            specs.extend(replacements[name])
        elif name in DISPATCHABLE_TOOLS_BY_NAME:
            specs.append(DISPATCHABLE_TOOLS_BY_NAME[name])
    return specs


def canonical_tool_call(
    tool_name: str, tool_input: dict[str, object]
) -> tuple[str, dict[str, object]]:
    """Map a per-sub-agent spawn call back to the canonical ``run_subagent`` shape.

    An agent invokes ``run_subagent_<name>(<the sub-agent's own fields>)``. The
    rest of the engine — the security gate, checkpointing, the tool-call logger,
    the tool-call card and its detail rows, and crash-resume's re-dispatch
    ledger — is keyed on one stable name, so the variant is folded back here,
    once, before any of that runs::

        ("run_subagent_coder", {"instructions": "...", "max_rounds": 3})
          → ("run_subagent", {"name": "coder",
                              "task_input": {"instructions": "..."},
                              "max_rounds": 3})

    ``max_rounds`` is lifted out of the flattened input rather than passed
    through: it is the engine's loop budget, not part of the sub-agent's task.

    Any other call is returned unchanged, so this is safe to apply to every
    dispatch unconditionally.

    Args:
        tool_name: Tool name as the model emitted it.
        tool_input: Parsed JSON input from the LLM tool-use block.

    Returns:
        tuple[str, dict[str, object]]: The canonical ``(name, input)`` pair.
    """
    target = subagent_from_tool_name(tool_name)
    if not target:
        return tool_name, tool_input
    task_input = {k: v for k, v in tool_input.items() if k != MAX_ROUNDS_KEY}
    canonical: dict[str, object] = {"name": target, "task_input": task_input}
    if MAX_ROUNDS_KEY in tool_input:
        canonical[MAX_ROUNDS_KEY] = tool_input[MAX_ROUNDS_KEY]
    return RUN_SUBAGENT.name, canonical


class ToolDispatcher:
    """Routes one agent run's tool calls to their :class:`Tool` instances.

    One instance is created per agent run (guide or leaf). It owns a
    :class:`~kodo.tools.ToolContext` carrying the injected collaborators plus
    the run's mutable state, and exposes that state (``stop_requested``,
    ``returned_output``) back to the engine after the run.

    The autonomous mode is not passed in: tools read it from
    ``session.effective_autonomous``, which the engine freezes per prompt, so
    one dispatcher serves a prompt regardless of any mode toggle queued mid-run.

    Args:
        resolver: Path resolver for the native file/shell tools (project-confined
            in Guided mode, logical/workspace-folder-keyed in Problem Solver).
        gate: Approval/question gate.
        security: The security layer judging every call before dispatch
            (allow, or ask the user via ``gate.fire_permission``); ``None``
            disables gating.
        session: Session state (carries the frozen ``effective_autonomous``
            and the live ``command_control`` posture the security layer reads).
        services: Engine-side operations (sub-agent launch, author/critic
            iteration, rollback, mode disable, project creation).
        agent_name: Name of the running agent.
        session_id: Session ID for this run.
        output_schema: The running sub-agent's ``output_schema`` (from its
            ``SubAgentSpec``), so ``return_result`` can validate its result.
            ``None`` for top-level agents that never call ``return_result``.
        plan_dir: This session's ``plan/`` directory, so the plan tools can
            read and advance the one plan this session holds
            (:attr:`ToolContext.plan_dir`).
        deadline: Unix timestamp this run must wrap up by, or ``None`` if
            untimed. Populated only for the ``web_search`` agent's dispatcher;
            see :attr:`ToolContext.deadline`.
        allowed_tools: The only tool names this run may call; any other name
            gets the unknown-tool error. ``None`` (the default) accepts every
            tool in the catalog. For an agent the engine drives itself on
            hostile text, whose model must not reach a tool it was not given.
        read_policy: Limits on ``read_file`` for this run
            (:attr:`ToolContext.read_policy`).
        security_review: The review this run belongs to, for the security
            expert's own tools (:attr:`ToolContext.security_review`).
    """

    __ctx: ToolContext
    __allowed_tools: frozenset[str] | None

    def __init__(
        self,
        *,
        resolver: PathResolver,
        gate: GateLike,
        session: SessionLike,
        services: EngineServices,
        agent_name: str,
        session_id: str,
        security: SecurityLike | None = None,
        util_paths: dict[str, Path] | None = None,
        output_schema: dict[str, object] | None = None,
        findings_dir: Path | None = None,
        findings_key: str = "",
        plan_dir: Path | None = None,
        deadline: float | None = None,
        allowed_tools: frozenset[str] | None = None,
        read_policy: ReadPolicy | None = None,
        security_review: SecurityReviewLike | None = None,
    ) -> None:
        self.__allowed_tools = allowed_tools
        self.__ctx = ToolContext(
            resolver=resolver,
            gate=gate,
            security=security,
            session=session,
            services=services,
            agent_name=agent_name,
            session_id=session_id,
            util_paths=dict(util_paths or {}),
            output_schema=output_schema,
            findings_dir=findings_dir,
            findings_key=findings_key,
            plan_dir=plan_dir,
            deadline=deadline,
            read_policy=read_policy,
            security_review=security_review,
        )

    @property
    def stop_requested(self) -> bool:
        """``True`` once the agent made a terminal call (e.g. ``return_result``)."""
        return self.__ctx.stop_requested

    @property
    def returned_output(self) -> dict[str, object] | None:
        """The normalized result the agent passed to ``return_result``, if any."""
        return self.__ctx.returned_output

    async def dispatch(
        self,
        tool_name: str,
        tool_input: dict[str, object],
        tool_use_id: str = "",
        recovered: bool = False,
    ) -> str:
        """Route one tool call to its handler and return a JSON-encoded result.

        Refuses a tool this run may not call (outside ``allowed_tools``, or
        restricted to other agents), enforces the mutating-tool ``intent``
        contract — a spec that requires ``intent`` is rejected without a
        non-blank one — then asks
        the security layer to judge the call (an ``ask`` verdict surfaces a
        ``prompt.permission`` gate; a user denial returns an error result
        without dispatching), and finally instantiates the matching
        :class:`Tool` subclass bound to this run's context and invokes its
        :meth:`Tool.handle`.

        Args:
            tool_name: Tool name from :data:`DISPATCHABLE_TOOLS_BY_NAME`.
            tool_input: Parsed JSON input from the LLM tool-use block.
            tool_use_id: The calling ``tool_use`` block's id, exposed to the
                handler via ``ToolContext.current_tool_use_id`` (empty when the
                caller has none).
            recovered: ``True`` when this call was *salvaged* from a model that
                emitted it as plain text (the tool was inferred from the
                argument shape). Outside autonomous mode it forces a permission
                prompt so the user can reject a wrong guess — see
                :meth:`__security_gate` and doc/SECURITY.md §7.

        Returns:
            str: JSON-encoded result returned to the LLM as a tool result.
        """
        ctx = self.__ctx
        ctx.current_tool_use_id = tool_use_id
        ctx.screening_plan = None
        try:
            return await self.__dispatch(tool_name, tool_input, tool_use_id, recovered)
        finally:
            plan = ctx.screening_plan
            ctx.screening_plan = None
            if plan is not None:
                await plan.screening.finish(tool_use_id, denied=plan.denied)

    async def __dispatch(
        self,
        tool_name: str,
        tool_input: dict[str, object],
        tool_use_id: str,
        recovered: bool,
    ) -> str:
        """The steps of :meth:`dispatch`, which cleans up after them."""
        tool_cls = _CLASSES_BY_NAME.get(tool_name)
        allowed = self.__allowed_tools is None or tool_name in self.__allowed_tools
        if tool_cls is None or not allowed:
            _log.warning(
                "ToolDispatcher: unknown tool %r from %s", tool_name, self.__ctx.agent_name
            )
            return json.dumps({"error": f"Unknown tool: {tool_name!r}"})
        spec = DISPATCHABLE_TOOLS_BY_NAME[tool_name]
        # The model can emit any name, offered or not, so a restricted tool is
        # refused here as well as when the agent is loaded.
        if spec.restricted_to and self.__ctx.agent_name not in spec.restricted_to:
            _log.warning(
                "ToolDispatcher: %s called %s, which is restricted to %s",
                self.__ctx.agent_name,
                tool_name,
                sorted(spec.restricted_to),
            )
            return json.dumps(
                {"error": f"{tool_name!r} is reserved for another agent; you cannot call it."}
            )
        # Generic gate for tools that need a bound project/workspace: reject
        # before dispatch rather than let each tool discover this itself,
        # unless the call is scoped to the private scratch directory
        # (`temporary: true`), which never needs a project.
        if (
            spec.requires_project
            and not self.__ctx.has_workspace
            and not tool_input.get("temporary")
        ):
            return json.dumps({"error": NO_PROJECT_ERROR})
        # Generic gate for content-mutating tools: a spec that requires `intent`
        # never dispatches without a non-blank one (the security layer judges
        # calls by it), regardless of what the LLM API let through.
        if requires_intent(spec):
            intent = tool_input.get(INTENT_KEY)
            if not isinstance(intent, str) or not intent.strip():
                return json.dumps(
                    {
                        "error": (
                            f"'{INTENT_KEY}' is required: state in one sentence what this "
                            f"{tool_name} call changes and why, then retry."
                        )
                    }
                )
        # scaffold_new_project's bootstrap fork (no `path`, no workspace yet)
        # has no agent-chosen location to judge — the engine or the user
        # (via the folder-picker dialog) picks it, never the model — so
        # there is nothing meaningful for the security layer to gate; skip
        # it rather than make it reason about a call it was never designed
        # to see. A `path`-driven call (existing-directory branch) DOES have
        # an agent-chosen location and goes through the gate normally, even
        # with no workspace bound.
        bypass_security = (
            tool_name == SCAFFOLD_NEW_PROJECT.name
            and not tool_input.get("path")
            and not self.__ctx.has_workspace
        )
        if not bypass_security:
            denial = await self.__security_gate(tool_name, tool_input, tool_use_id, recovered)
            if denial is not None:
                return denial
        if tool_name in (CREATE_FILE.name, EDIT_FILE.name):
            # Independent of and always evaluated after the security gate —
            # Command Control and Edit Control are orthogonal settings, so
            # the same call may ask twice (security first, then review).
            review_denial = await self.__edit_review_gate(tool_name, tool_input, tool_use_id)
            if review_denial is not None:
                return review_denial
        # run_command and web_search are the only calls the client animates a
        # timeout bar for; tell it execution is genuinely starting now, past
        # whatever judging round or permission wait the gate above may have
        # taken (the "Waiting for tool output" / "Web Search" elapsed clock
        # must start here, not when the card first appeared — see
        # doc/SECURITY.md §6, doc/WEB_SEARCH.md §6). ``services`` is None only
        # in tests that don't wire it (never in production, where the engine
        # always injects a real EngineServices). A screened command can run
        # several times, and the engine sends this event for each run.
        if (
            tool_name in (RUN_COMMAND.name, WEB_SEARCH.name)
            and self.__ctx.services is not None
            and self.__ctx.screening_plan is None
        ):
            await self.__ctx.services.notify_tool_call_in_progress(tool_use_id)
        return await tool_cls(self.__ctx).handle(tool_input)

    async def __security_gate(
        self,
        tool_name: str,
        tool_input: dict[str, object],
        tool_use_id: str,
        recovered: bool = False,
    ) -> str | None:
        """Judge the call via the security layer; prompt the user on ``ask``.

        Returns ``None`` when dispatch may proceed (allowed outright, or the
        user granted permission), or a JSON-encoded error result when the user
        denied the call or the layer denied it outright (``deny``).

        A file tool that would write to one of Kōdo's own control files
        (:func:`~kodo.tools.protected_paths`) prompts in every posture, and is
        refused in Autonomous mode, whatever the security layer says. The
        check is made here because the layer does no I/O: it cannot follow a
        relative path or a symlink to where the write lands. Only the headless
        posture's own answer comes before it.

        A *recovered* call (salvaged from a model that emitted it as plain
        text — see :meth:`dispatch`) forces the prompt whenever the run is not
        autonomous, regardless of the security verdict: the tool name was
        inferred from the argument shape, so the user gets to reject a wrong
        guess before it runs. In autonomous mode it just runs, exactly like any
        other call the security layer would allow.

        A ``run_command`` call that would ask is screened instead, where that is
        possible (doc/COMMAND_SCREENING.md §3): it is reviewed here when it has
        to be reviewed before it runs, and the handler runs it as
        :attr:`ToolContext.screening_plan` says. A recovered call keeps its
        single prompt and is not screened.
        """
        ctx = self.__ctx
        spec = DISPATCHABLE_TOOLS_BY_NAME[tool_name]
        force_ask = recovered and not ctx.session.effective_autonomous

        protected = self.__protected_target(spec, tool_input)

        decision_action = "allow"
        decision_reason = ""
        parts: tuple[PermissionPartLike, ...] = ()
        decision: SecurityDecisionLike | None = None
        screening: CommandScreeningLike | None = None
        if ctx.security is not None:
            # `default_cwd` is only ever consulted for `run_command` (see
            # SecurityLayer.__evaluate_run_command), so it is read for that
            # tool alone: any other tool can reach this point with no
            # workspace at all — a `requires_project=True` spec is already
            # refused by the dispatch gate above, but `scaffold_new_project`'s
            # own additional-project path and `ask_user` on a homeless session
            # get here too — and reading the resolver unconditionally used to
            # crash every such call (`default_cwd read before a
            # workspace/project exists`).
            # For `run_command` this is deliberately the *same* value the
            # handler will spawn the subprocess in (`ToolContext.command_cwd`,
            # the scratch-directory fallback when nothing is bound), so the
            # permission prompt names the directory the command genuinely
            # runs in. It does not soften any verdict: the scratch directory
            # is outside `system_temp_roots()`, so with `roots` empty every
            # path resolved against it is still "outside" and still asks
            # (doc/SECURITY.md §3.1a).
            default_cwd = str(ctx.command_cwd) if tool_name == RUN_COMMAND.name else ""
            roots = tuple(rp.path for rp in ctx.root_paths)
            if tool_name == RUN_COMMAND.name and not force_ask and ctx.services is not None:
                screening = await ctx.services.command_screening()
                if screening is not None and screening.reason_for(roots) != "":
                    screening = None
            decision = await ctx.security.evaluate(
                tool_name=tool_name,
                tool_input=tool_input,
                command_control=ctx.session.command_control,
                autonomous=ctx.session.effective_autonomous,
                default_cwd=default_cwd,
                roots=roots,
                session_rules=ctx.session.security_rules,
                session_path_rules=ctx.session.security_path_rules,
                screening=screening is not None,
            )
            decision_action = decision.action
            decision_reason = decision.reason
            parts = decision.parts
            if protected is not None and decision.source == _HEADLESS_SOURCE:
                protected = None  # Nobody to ask; the headless verdict stands.

        if decision_action == "deny":
            # A final verdict with no one to ask (the headless sandbox,
            # doc/HEADLESS.md): never prompt, never run the handler — and it
            # wins over a recovered call's forced prompt too.
            _log.info("security: DENIED %s (%s): %s", tool_name, ctx.agent_name, decision_reason)
            return json.dumps({"error": f"Blocked by the headless sandbox: {decision_reason}"})

        if protected is not None and ctx.session.effective_autonomous:
            _log.info("security: REFUSED %s (%s): %s", tool_name, ctx.agent_name, protected)
            return json.dumps(
                {
                    "error": (
                        "Kōdo's own files cannot be changed in Autonomous mode, and this "
                        f"{tool_name} call would touch {protected}. Leave that change to the "
                        "user. For a scratch file, pass `temporary: true`."
                    )
                }
            )

        if not force_ask and protected is None and decision_action != "ask":
            return None

        if (
            screening is not None
            and decision is not None
            and decision.screening is not ScreeningClass.NONE
        ):
            return await self.__begin_screening(screening, decision, tool_input)

        reason = decision_reason if decision_action == "ask" else ""
        if protected is not None:
            reason = (
                f"This call touches one of Kōdo's own files: {protected}. Kōdo's settings, "
                "stored permissions, sessions, security notes and kodo.md files decide what "
                f"agents may do, so Kōdo always asks before they change. {reason}"
            ).rstrip()
        if force_ask:
            flagged = f" Security also flagged it: {reason}" if reason else ""
            reason = (
                "Kōdo recovered a malformed tool call: the model emitted it as plain text "
                "instead of a proper tool call, so the tool was inferred from the arguments "
                f"below. Review them before allowing it to run.{flagged}"
            )

        response = await ask_permission(
            ctx, spec, tool_input, reason=reason, parts=parts, recovered=force_ask
        )
        return None if response.action == "allow" else denied_by_user(tool_name, response)

    async def __begin_screening(
        self,
        screening: CommandScreeningLike,
        decision: SecurityDecisionLike,
        tool_input: dict[str, object],
    ) -> str | None:
        """Plan a screened ``run_command`` call, and have it reviewed if that comes first.

        Returns ``None`` when the handler may run, else the error result. The
        plan is stored before the engine is told, so that :meth:`dispatch`
        tells it of the end in every case.
        """
        ctx = self.__ctx
        try:
            cwd, timeout = resolve_command_run(ctx, tool_input)
        except (PermissionError, ValueError) as exc:
            return json.dumps({"error": str(exc)})
        plan = plan_screening(ctx, screening, decision, tool_input, cwd=cwd, timeout=timeout)
        ctx.screening_plan = plan
        await screening.begin(plan.request.tool_call_id)
        return await ScreeningFlow(ctx, plan).review_first()

    def __protected_target(self, spec: ToolSpec, tool_input: dict[str, object]) -> Path | None:
        """The protected path a file-tool call would change, or ``None``.

        A ``temporary`` call is resolved as the tool resolves it. It may reach
        the OS temp folder too, where a workspace can be, so only the scratch
        folder itself is exempt.
        """
        ctx = self.__ctx
        if not is_writing_file_tool(spec):
            return None
        scratch = session_temp_dir(ctx.session_id) if tool_input.get("temporary") else None
        return protected_target(
            spec,
            tool_input,
            resolve=(
                ctx.resolver.resolve
                if scratch is None
                else functools.partial(resolve_within, scratch)
            ),
            protected=protected_paths(Path.home(), (Path(rp.path) for rp in ctx.root_paths)),
            scratch=scratch,
        )

    async def __edit_review_gate(
        self, tool_name: str, tool_input: dict[str, object], tool_use_id: str
    ) -> str | None:
        """Judge a ``create_file``/``edit_file`` call against Edit Control;
        surface a review prompt when it applies.

        Returns ``None`` when dispatch may proceed — Edit Control skips this
        call (``allow_all``, a ``temporary`` call, a ``smart`` call outside
        every heuristic-matched path, or a call that's going to fail
        regardless — file-already-exists, no-op edit, ambiguous/missing
        ``old_string``, unresolvable path — in which case ``handle()`` is
        left to raise its own, identical error rather than showing a review
        for a doomed call) — or a JSON-encoded ``rejected``/
        ``rejected_with_feedback`` result when the user declines it,
        short-circuiting dispatch so ``handle()`` never runs and nothing is
        written.

        Always evaluated *after* :meth:`__security_gate`: Command Control and
        Edit Control are independent settings, so the same call can ask
        twice (security first, then review).
        """
        ctx = self.__ctx
        edit_control = ctx.session.edit_control
        path = str(tool_input.get("path", ""))

        if edit_control == "allow_all" or bool(tool_input.get("temporary")):
            return None

        old_string = ""
        new_string = ""
        if tool_name == EDIT_FILE.name:
            old_string = str(tool_input.get("old_string", ""))
            new_string = str(tool_input.get("new_string", ""))
            if old_string == "" or old_string == new_string:
                return None  # let handle() produce its usual validation error

        try:
            resolved = ctx.resolver.resolve(path)
        except PermissionError:
            return None  # out-of-workspace: let handle() raise its own, identical error

        if tool_name == CREATE_FILE.name:
            if resolved.exists():
                return None  # let handle() raise its own FileExistsError
            mode, old_content, new_content = "new_file", "", str(tool_input.get("content", ""))
        else:
            if not resolved.exists():
                return None  # let handle() raise its own FileNotFoundError
            try:
                old_content = resolved.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None  # let handle() produce its own, identical error
            try:
                new_content = compute_new_content(path, old_content, old_string, new_string)
            except ValueError:
                return None  # let handle() produce its usual validation error
            mode = "modification"

        if edit_control == "smart" and not should_review_edit(resolved, ctx.root_paths):
            return None

        response = await ctx.gate.fire_edit_review(
            tool_call_id=tool_use_id,
            tool_name=tool_name,
            path=path,
            mode=mode,
            old_content=old_content,
            new_content=new_content,
        )
        if response.action == "approve":
            _log.info("edit_review: user APPROVED %s (%s)", tool_name, ctx.agent_name)
            return None

        _log.info("edit_review: user REJECTED %s (%s)", tool_name, ctx.agent_name)
        result: dict[str, object] = {
            "status": "rejected_with_feedback" if response.feedback else "rejected",
            "path": path,
        }
        if response.feedback:
            result["feedback"] = [
                (
                    {"general_feedback": True, "feedback": entry.feedback}
                    if entry.general_feedback
                    else {
                        "general_feedback": False,
                        "line_from": entry.line_from,
                        "line_to": entry.line_to,
                        "targeted_code": entry.targeted_code,
                        "feedback": entry.feedback,
                    }
                )
                for entry in response.feedback
            ]
        return json.dumps(result)


# ``SecurityDecisionLike.source`` of every verdict of the headless posture.
_HEADLESS_SOURCE = "sandbox"
