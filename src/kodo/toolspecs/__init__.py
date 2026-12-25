"""Tool specifications for every tool Kōdo's LLM-driven agents may call.

This package contains **only** :class:`ToolSpec` (the dataclass) and
``ToolSpec`` catalog entries — one module per tool, named ``_<tool_name>.py``,
each exporting a single module-level ``ToolSpec`` constant (e.g.
``_filesystem.py`` exports ``FILESYSTEM``). When adding a new tool, add a
new ``_<tool_name>.py`` module here rather than extending an existing one.

No dispatch or implementation logic lives here. Every tool's dispatch lives in
:mod:`kodo.tools` (one ``_<tool_name>.py`` handler module per tool), routed
through a single :class:`kodo.tools.ToolDispatcher`.
"""

from __future__ import annotations

from ._add_local_llm_quant import ADD_LOCAL_LLM_QUANT
from ._ask_user import ASK_USER
from ._check_notes import CHECK_NOTES, CHECK_NOTES_MAX_RESULTS
from ._check_security_notes import CHECK_SECURITY_NOTES, CHECK_SECURITY_NOTES_MAX_RESULTS
from ._compliance import (
    SCHEMA_COMPLIANCE_KEY,
    augment_output_schema,
    normalize_output,
    tool_result_succeeded,
)
from ._copy_builtin_agent import COPY_BUILTIN_AGENT
from ._create_directory import CREATE_DIRECTORY
from ._create_file import CREATE_FILE
from ._create_note import CREATE_NOTE
from ._create_security_note import CREATE_SECURITY_NOTE, SECURITY_EXPERT_AGENT
from ._describe import dense_output_schema, optional_output_paths, tool_description
from ._disable_autonomous_mode import DISABLE_AUTONOMOUS_MODE
from ._edit_agent import EDIT_AGENT
from ._edit_file import EDIT_FILE
from ._filesystem import FILESYSTEM
from ._finalize_project import FINALIZE_PROJECT
from ._find_files import FIND_FILES
from ._find_text_in_files import FIND_TEXT_IN_FILES
from ._get_findings import GET_FINDINGS
from ._get_plan import GET_PLAN
from ._get_root_paths import GET_ROOT_PATHS
from ._get_web_search_state import GET_WEB_SEARCH_STATE
from ._guided_dev_status import GUIDED_DEV_STATUS
from ._intent import INTENT_KEY, INTENT_PROPERTY, requires_intent
from ._lint_agent import LINT_AGENT
from ._list_agents import LIST_AGENTS
from ._list_local_llms import LIST_LOCAL_LLMS
from ._list_tools import LIST_TOOLS
from ._plan_step_forward import PLAN_STEP_FORWARD
from ._query_search_engine import QUERY_SEARCH_ENGINE
from ._read_agent import READ_AGENT
from ._read_attachment import READ_ATTACHMENT
from ._read_file import READ_FILE
from ._read_gguf_header import READ_GGUF_HEADER
from ._read_hf_model import READ_HF_MODEL
from ._read_webpage import READ_WEBPAGE
from ._remaining_time import REMAINING_TIME
from ._report_agent_review import REPORT_AGENT_REVIEW
from ._return_result import RETURN_RESULT, build_return_result_spec
from ._rollback import ROLLBACK
from ._run_command import RUN_COMMAND
from ._run_subagent import (
    ENGINE_OWNED_TASK_FIELDS,
    MAX_ROUNDS_DEFAULT,
    MAX_ROUNDS_KEY,
    RUN_SUBAGENT,
    RUN_SUBAGENT_PREFIX,
    build_run_subagent_spec,
    run_subagent_tool_name,
    subagent_from_tool_name,
)
from ._scaffold_new_project import SCAFFOLD_NEW_PROJECT
from ._set_mtp_heads import SET_MTP_HEADS
from ._spec import (
    OUTPUT_VISIBILITY_DEFAULT,
    VISIBILITY_ALWAYS,
    VISIBILITY_HIDDEN,
    VISIBILITY_VALUES,
    VISIBILITY_VISIBLE,
    SecurityImpact,
    ToolSpec,
)
from ._toolchain_build import TOOLCHAIN_BUILD
from ._toolchain_deps import TOOLCHAIN_DEPS
from ._update_web_search_state import UPDATE_WEB_SEARCH_STATE
from ._use_skill import USE_SKILL
from ._validate_agent import VALIDATE_AGENT
from ._visibility import build_detail_rows, stringify_value
from ._wait import WAIT
from ._web_search import WEB_SEARCH
from ._write_agent import WRITE_AGENT

"""The shared "no project bound" error every ``requires_project`` tool returns.

Mirrors :mod:`kodo.toolspecs._intent`'s shape: the message is defined once
here so it can never drift between call sites. :class:`~kodo.tools.ToolDispatcher`
returns it verbatim (wrapped as ``{"error": NO_PROJECT_ERROR}``) instead of
dispatching, for any tool whose spec sets ``requires_project=True`` when no
project is bound and the call isn't scoped to the private scratch directory
(``temporary: true``).
"""
NO_PROJECT_ERROR = (
    "No project is open in this session. Call `scaffold_new_project` to create "
    "one before making this tool call."
)

__all__ = [
    "ALL_TOOLS",
    "ADD_LOCAL_LLM_QUANT",
    "ASK_USER",
    "CHECK_NOTES",
    "CHECK_NOTES_MAX_RESULTS",
    "CHECK_SECURITY_NOTES",
    "CHECK_SECURITY_NOTES_MAX_RESULTS",
    "COPY_BUILTIN_AGENT",
    "CREATE_DIRECTORY",
    "CREATE_FILE",
    "CREATE_NOTE",
    "CREATE_SECURITY_NOTE",
    "SECURITY_EXPERT_AGENT",
    "DISABLE_AUTONOMOUS_MODE",
    "EDIT_AGENT",
    "EDIT_FILE",
    "FILESYSTEM",
    "FINALIZE_PROJECT",
    "FIND_FILES",
    "FIND_TEXT_IN_FILES",
    "GET_FINDINGS",
    "GET_PLAN",
    "GET_ROOT_PATHS",
    "GET_WEB_SEARCH_STATE",
    "GUIDED_DEV_STATUS",
    "LINT_AGENT",
    "LIST_AGENTS",
    "LIST_TOOLS",
    "PLAN_STEP_FORWARD",
    "INTENT_KEY",
    "INTENT_PROPERTY",
    "ENGINE_OWNED_TASK_FIELDS",
    "LIST_LOCAL_LLMS",
    "MAX_ROUNDS_DEFAULT",
    "MAX_ROUNDS_KEY",
    "NO_PROJECT_ERROR",
    "OUTPUT_VISIBILITY_DEFAULT",
    "QUERY_SEARCH_ENGINE",
    "READ_AGENT",
    "READ_ATTACHMENT",
    "READ_FILE",
    "READ_GGUF_HEADER",
    "READ_HF_MODEL",
    "READ_WEBPAGE",
    "REMAINING_TIME",
    "REPORT_AGENT_REVIEW",
    "RETURN_RESULT",
    "ROLLBACK",
    "RUN_COMMAND",
    "RUN_SUBAGENT",
    "RUN_SUBAGENT_PREFIX",
    "SCAFFOLD_NEW_PROJECT",
    "SET_MTP_HEADS",
    "SCHEMA_COMPLIANCE_KEY",
    "TOOLCHAIN_BUILD",
    "TOOLCHAIN_DEPS",
    "UPDATE_WEB_SEARCH_STATE",
    "USE_SKILL",
    "VALIDATE_AGENT",
    "VISIBILITY_ALWAYS",
    "VISIBILITY_HIDDEN",
    "VISIBILITY_VALUES",
    "VISIBILITY_VISIBLE",
    "WAIT",
    "WEB_SEARCH",
    "SecurityImpact",
    "ToolSpec",
    "augment_output_schema",
    "build_detail_rows",
    "build_return_result_spec",
    "build_run_subagent_spec",
    "dense_output_schema",
    "normalize_output",
    "optional_output_paths",
    "requires_intent",
    "run_subagent_tool_name",
    "subagent_from_tool_name",
    "stringify_value",
    "tool_description",
    "tool_result_succeeded",
    "WRITE_AGENT",
]

# Every tool spec in the catalog. Agents' granted tools are validated against it
# at load time by kodo.agents._registry.
ALL_TOOLS: tuple[ToolSpec, ...] = (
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
    GET_FINDINGS,
    GET_PLAN,
    GET_ROOT_PATHS,
    FIND_FILES,
    FIND_TEXT_IN_FILES,
    GET_WEB_SEARCH_STATE,
    GUIDED_DEV_STATUS,
    LINT_AGENT,
    LIST_AGENTS,
    LIST_LOCAL_LLMS,
    LIST_TOOLS,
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
)
