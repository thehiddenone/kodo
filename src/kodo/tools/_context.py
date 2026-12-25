"""Injected context and structural protocols for tool handlers.

Every tool handler receives a single :class:`ToolContext` carrying the
collaborators it may need plus the per-run mutable state (``stop_requested``,
``returned_output``).  The collaborators that live *above* this package in the
import graph — the approval/question gate, the session state, and every
engine-side operation a tool can trigger — are expressed here as **structural
Protocols** so that ``kodo.tools`` never imports ``runtime`` (or any T3+
package).  The runtime's concrete ``GateOrchestrator`` / ``SessionState`` and a
single :class:`EngineServices` adapter satisfy these protocols by shape and are
injected by the engine.

See [[feedback-tools-layer]]: ``kodo.tools`` may import only T0/T1/T2.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from kodo.common import ScreeningClass
from kodo.confine import Grant
from kodo.project import session_temp_dir

from ._expert_api import ReadPolicy, SecurityReviewLike
from ._paths import NoWorkspaceError, PathResolver
from ._screening_api import CommandScreeningLike, ReviewRequest

__all__ = [
    "AgentReview",
    "AgentReviewConcern",
    "AgentWorkshopLike",
    "ApprovalLike",
    "EditReviewFeedbackLike",
    "EditReviewLike",
    "EngineServices",
    "GateLike",
    "LocalCatalogLike",
    "PermissionLike",
    "PermissionPartLike",
    "RootPath",
    "ScreeningPlan",
    "SecurityDecisionLike",
    "SecurityLike",
    "SessionInfo",
    "SessionLike",
    "ToolContext",
]


@dataclass(frozen=True)
class RootPath:
    """One filesystem root the running agent may operate within.

    One per bound root — a VS Code workspace folder, or a project created via
    ``scaffold_new_project`` — shared uniformly by Guided and
    Problem Solver mode. ``get_root_paths`` returns every bound root;
    ``find_files`` / ``find_text_in_files`` take a ``root`` matching one of
    the ``path`` values.

    Attributes:
        name: Human/logical label (the workspace-folder's display name, or
            the project name for one created via ``scaffold_new_project``).
        path: Absolute path to the root directory.
    """

    name: str
    path: str


@dataclass(frozen=True)
class SessionInfo:
    """What a tool can learn about the main session, as it is at the moment of the call.

    :attr:`ToolContext.session_id` is a different id inside a sub-agent: there it
    names the sub-agent's own run.

    Attributes:
        session_id: The main session's id, also inside a sub-agent.
        session_name: The main session's name. ``"Unnamed Session"`` until the
            session has a title.
        working_dir: Absolute path of the working directory shown in the session
            header; empty when the session has none.
        notes_enabled: ``False`` in a headless or benchmark run, where agents
            neither read nor create notes (doc/NOTES.md §9).
    """

    session_id: str
    session_name: str
    working_dir: str
    notes_enabled: bool


@dataclass(frozen=True)
class AgentReviewConcern:
    """One concern of an agent review, as Agent Critic wrote it (doc/AGENT_BUILDER.md §5.3).

    Attributes:
        rule: The rule it cites — a lint rule ID, ``load``, ``intent``, or
            ``<skill name>: <section heading>``.
        quote: The exact text objected to; empty for something missing.
        location: ``<file>:<line>``, ``<file>: <key>`` or ``## <section>``.
        fix: The change that resolves it.
    """

    rule: str
    quote: str
    location: str
    fix: str


@dataclass(frozen=True)
class AgentReview:
    """One agent review's verdict, handed to the engine by ``report_agent_review``.

    Attributes:
        name: The reviewed agent.
        accept: Whether it passed; true exactly when ``concerns`` is empty.
        concerns: Every concern, in the critic's order.
        summary: The critic's one-line summary.
    """

    name: str
    accept: bool
    concerns: tuple[AgentReviewConcern, ...]
    summary: str


class ApprovalLike(Protocol):
    """Structural shape of a user's response to an approval gate.

    Read-only (``@property``) so it works as a covariant method return type:
    runtime's concrete ``ApprovalResponse`` satisfies it.
    """

    @property
    def action(self) -> str: ...

    @property
    def feedback(self) -> str: ...


class PermissionLike(Protocol):
    """Structural shape of a user's response to a permission prompt.

    Read-only (``@property``) so it works as a covariant method return type:
    runtime's concrete ``PermissionResponse`` satisfies it.
    """

    @property
    def action(self) -> str:
        """``'allow'``, ``'allow_unconfined'`` or ``'deny'``. The second one
        only answers a prompt that carried a ``screening`` payload."""
        ...

    @property
    def feedback(self) -> str:
        """Optional free-text the user attached to the decision."""
        ...

    @property
    def remember(self) -> tuple[str | None, ...]:
        """One entry per part the server offered (``GateLike.fire_permission``'s
        ``parts``, same order/length): ``'session'`` / ``'global'`` where the
        user chose to permanently allow that part's offered rule shape, else
        ``None`` (doc/SECURITY_RULES_PLAN.md §2.6). ``ToolDispatcher`` only
        acts on an entry when the corresponding part actually carried a
        ``rule_offer`` — a stray value here for a non-offered part is
        ignored, never trusted blindly from the wire."""
        ...


class PermissionPartLike(Protocol):
    """Structural shape of one elementary command within a compound
    ``run_command`` ask that still needs the user's attention.

    Satisfied by :class:`kodo.security.AskPart` (by shape, no inheritance —
    mirrors how :class:`SecurityDecisionLike` decouples ``kodo.tools`` from
    ``kodo.security``).
    """

    @property
    def reason(self) -> str:
        """One user-facing sentence explaining why this part asks."""
        ...

    @property
    def rule_offer(self) -> tuple[str, str] | None:
        """The ``(executable, subcommand)`` shape this part may be
        permanently allowed as, or ``None`` when not offer-eligible
        (doc/SECURITY_RULES_PLAN.md §2.2/§2.6). For a ``kind="path"`` part,
        ``subcommand`` actually holds a resolved absolute path (§2.7)."""
        ...

    @property
    def kind(self) -> str:
        """``"command"`` or ``"path"`` — routes a granted ``remember`` to
        ``EngineServices.add_security_rule`` or ``.add_security_path_rule``
        respectively (doc/SECURITY_RULES_PLAN.md §2.7). Never sent over the
        wire; purely a server-internal routing tag."""
        ...

    @property
    def category(self) -> str:
        """The danger category of this part (``"workspace"`` for a path part)."""
        ...

    @property
    def path(self) -> str:
        """For a ``kind="path"`` part, the resolved path; ``""`` otherwise."""
        ...


class SecurityDecisionLike(Protocol):
    """Structural shape of the security layer's verdict on one tool call.

    Satisfied by :class:`kodo.security.SecurityDecision` (by shape).
    """

    @property
    def action(self) -> str:
        """``'allow'`` (dispatch proceeds), ``'ask'`` (prompt the user), or
        ``'deny'`` (refuse outright, no prompt — only the headless sandbox
        posture, :class:`kodo.security.SandboxSecurityLayer`, ever says this)."""
        ...

    @property
    def reason(self) -> str:
        """One sentence explaining the verdict (shown in the prompt)."""
        ...

    @property
    def parts(self) -> tuple[PermissionPartLike, ...]:
        """For a ``run_command`` ask, every elementary command that still
        needs the user's attention, in command order, deduplicated by shape —
        empty for every other tool and for any ``"allow"``
        (doc/SECURITY_RULES_PLAN.md §2.6). The source of truth the dispatcher
        forwards to ``GateLike.fire_permission``."""
        ...

    @property
    def source(self) -> str:
        """What produced the verdict (``"rules"``, ``"threshold"``, …);
        ``"sandbox"`` for every verdict of the headless posture."""
        ...

    @property
    def categories(self) -> frozenset[str]:
        """For a ``run_command`` ask, every danger category in the command,
        also of commands that ``parts`` leaves out."""
        ...

    @property
    def screening(self) -> ScreeningClass:
        """Which path a ``run_command`` ask takes when commands are screened
        (doc/COMMAND_SCREENING.md §3.1). ``NONE`` for every verdict that did
        not come from the Smart rules."""
        ...

    @property
    def named_paths(self) -> tuple[str, ...]:
        """Resolved paths outside the workspace that are written in the
        command."""
        ...


class SecurityLike(Protocol):
    """Structural shape of the security layer.

    Satisfied by :class:`kodo.security.SecurityLayer` (by shape, no
    inheritance — ``kodo.tools`` never imports ``kodo.security``, mirroring
    how ``GateLike`` decouples it from ``runtime``).
    """

    async def evaluate(
        self,
        *,
        tool_name: str,
        tool_input: dict[str, object],
        command_control: str,
        autonomous: bool,
        default_cwd: str,
        roots: tuple[str, ...],
        session_rules: frozenset[tuple[str, str]] = frozenset(),
        session_path_rules: frozenset[tuple[str, str]] = frozenset(),
        screening: bool = False,
    ) -> SecurityDecisionLike:
        """Judge one tool call: allow it, or ask the user for permission.

        ``session_rules`` is this session's Phase 2 "always allow" grants
        (``SessionLike.security_rules``); ``session_path_rules`` is its
        workspace-escape sibling (``SessionLike.security_path_rules``,
        doc/SECURITY_RULES_PLAN.md §2.7). The layer merges in the
        process-wide global stores itself. ``screening`` says that the caller
        screens commands: ``run_command`` is then judged by the Smart rules in
        Autonomous mode too, and an ``ask`` can come back there.
        """
        ...


class GateLike(Protocol):
    """Structural shape of the approval/question gate.

    Satisfied by :class:`kodo.runtime.GateOrchestrator` (by shape, no
    inheritance).
    """

    async def fire_questions(
        self,
        questions: list[dict[str, object]],
        tool_call_id: str = "",
    ) -> list[dict[str, object]]:
        """Surface a batch of questions to the user; block until they confirm.

        ``questions`` is the normalized ``ask_user`` batch
        (``{"question", "kind", "options"}`` per entry); ``tool_call_id`` is
        the calling ``tool_use`` block's id, forwarded on the wire so the
        client can correlate the interactive panel with the persisted feed
        entry. Returns one ``{"selected": [str, ...], "free_text": str | None}``
        per question, in order.
        """
        ...

    async def fire_approval(
        self,
        gate_type: str,
        *,
        artifact_id: str | None = None,
        summary: str = "",
    ) -> ApprovalLike:
        """Surface an approval gate to the user and block until they respond.

        ``artifact_id`` is a historical name on the wire protocol — its value
        is now a Guided-mode document path, not a workspace artifact ID.
        """
        ...

    async def fire_permission(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        external_name: str,
        risk: str,
        intent: str,
        reason: str,
        params: list[dict[str, str]],
        recovered: bool = False,
        parts: tuple[PermissionPartLike, ...] = (),
        screening: dict[str, object] | None = None,
    ) -> PermissionLike:
        """Surface a security permission prompt and block until the user decides.

        Emitted when the security layer's verdict on a tool call is ``ask``
        (``prompt.permission``, WS_PROTOCOL.md §6.7). ``params`` is the
        customer-visible parameter preview (``{"name", "value"}`` rows);
        ``risk`` is the tool's :class:`~kodo.toolspecs.SecurityImpact` label.
        ``recovered`` is ``True`` when the prompt is for a salvaged
        malformed tool call (the client renders a distinct banner).
        ``parts`` is every elementary command within the call that still
        needs the user's attention (one for an ordinary single-command ask,
        several for a compound pipeline/`&&`/`;` chain — doc/SECURITY_RULES_PLAN.md
        §2.6); the client shows one "always allow — this session / all
        sessions" checkbox pair per part whose ``rule_offer`` is set.
        ``screening`` is what the client shows about a screened command
        (doc/COMMAND_SCREENING.md §9), and permits the third answer
        ``allow_unconfined``. Returns the user's decision plus optional
        feedback and a ``remember`` tuple parallel to ``parts``.
        """
        ...

    async def fire_edit_review(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        path: str,
        mode: str,
        old_content: str,
        new_content: str,
    ) -> EditReviewLike:
        """Surface the Edit Control review gate and block until the user
        approves or rejects the proposed ``create_file``/``edit_file`` call.

        Emitted by :class:`~kodo.tools.ToolDispatcher`'s edit-review gate
        (``prompt.edit_review``, WS_PROTOCOL.md §6.9) — independent of, and
        always evaluated after, :meth:`fire_permission`. ``mode`` is
        ``'new_file'`` (``old_content`` always ``""``) or ``'modification'``
        (a genuine diff).
        """
        ...


class EditReviewFeedbackLike(Protocol):
    """Structural shape of one note attached to a rejected
    ``create_file``/``edit_file`` review — line-anchored, or general
    (``general_feedback=True``, no line reference) when added with nothing
    selected.

    Satisfied by :class:`kodo.runtime.EditReviewFeedbackEntry` (by shape).
    """

    @property
    def feedback(self) -> str:
        """The user's free-text note."""
        ...

    @property
    def general_feedback(self) -> bool:
        """True when this note isn't anchored to any particular line."""
        ...

    @property
    def line_from(self) -> int | None:
        """1-based start line in the proposed (new) content, or None for a
        general note."""
        ...

    @property
    def line_to(self) -> int | None:
        """1-based end line in the proposed (new) content, or None for a
        general note."""
        ...

    @property
    def targeted_code(self) -> str | None:
        """The exact selected text the note targets, or None for a general
        note."""
        ...


class EditReviewLike(Protocol):
    """Structural shape of a user's response to the edit-review gate.

    Satisfied by :class:`kodo.runtime.EditReviewResponse` (by shape).
    """

    @property
    def action(self) -> str:
        """``'approve'`` or ``'reject'``."""
        ...

    @property
    def feedback(self) -> tuple[EditReviewFeedbackLike, ...]:
        """Line-anchored notes attached to a rejection, in the order the
        user added them; empty on approval or a plain reject."""
        ...


class SessionLike(Protocol):
    """Structural shape of the session state a tool may read or write.

    Satisfied by :class:`kodo.runtime.SessionState`.

    ``effective_autonomous`` is the mode the *current prompt* runs under. It is
    frozen by the engine at the start of each prompt and never changes mid-run,
    so every tool in a prompt sees one consistent value (unlike the user-facing
    ``SessionState.autonomous``, which may already reflect a toggle queued for
    the *next* prompt).

    ``command_control`` is the never-frozen Command Control posture
    (``"permissive"`` / ``"defensive"`` / ``"smart"``) — read live per tool
    call by the security gate in :class:`~kodo.tools.ToolDispatcher`, so a
    mid-turn toggle takes effect on the very next call.

    ``security_rules`` is this session's Phase 2 "always allow" grants —
    ``(executable, subcommand)`` shapes, read live per ``run_command`` call
    the same way ``command_control`` is (a rule granted mid-session applies
    to the very next matching call). The layer merges the process-wide
    global store in on top of this set itself.

    ``security_path_rules`` is the workspace-escape sibling of
    ``security_rules`` (doc/SECURITY_RULES_PLAN.md §2.7) —
    ``(executable, resolved_absolute_path)`` shapes, same live-read/merge
    semantics.

    ``edit_control`` is the never-frozen Edit Control setting (``"review_all"``
    / ``"allow_all"`` / ``"smart"``) — read live per ``create_file``/
    ``edit_file`` call by :class:`~kodo.tools.ToolDispatcher`'s edit-review
    gate, independent of and always evaluated after ``command_control``'s
    security gate.
    """

    phase: str
    effective_autonomous: bool
    command_control: str
    security_rules: frozenset[tuple[str, str]]
    security_path_rules: frozenset[tuple[str, str]]
    edit_control: str


class LocalCatalogLike(Protocol):
    """Structural shape of the Model Importer's catalog service.

    Backs the five importer tools (``list_local_llms``, ``read_hf_model``,
    ``read_gguf_header``, ``add_local_llm_quant``, ``set_mtp_heads``). The
    concrete service (``kodo.llms.model_import.LocalCatalogService``) sits above
    ``kodo.tools`` in the import graph, so the engine hands it over through
    :meth:`EngineServices.local_catalog`. Every method returns a
    JSON-serialisable dict and raises :class:`ValueError` — with a message
    written for the calling agent — for any request it refuses or cannot
    complete; the tools turn that into ``{"error": ...}``.
    """

    async def list_catalog(self) -> dict[str, object]:
        """Every served catalog family, and the context knobs a quant may name."""
        ...

    async def model_info(self, repo_id: str) -> dict[str, object]:
        """One Hugging Face repo's card, license and GGUF files."""
        ...

    async def gguf_header(self, repo_id: str, filename: str) -> dict[str, object]:
        """One GGUF file's header metadata."""
        ...

    async def add_quant(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Write one quant into the user catalog, verified against its GGUF header."""
        ...

    async def set_mtp_heads(self, base_llm: str, heads: Sequence[object]) -> dict[str, object]:
        """Add standalone MTP heads to a family's ``mtp_sidecars.json``."""
        ...


class AgentWorkshopLike(Protocol):
    """Structural shape of Agent Builder's agent service (doc/AGENT_BUILDER.md §6.2).

    Backs the builder tools (``list_agents``, ``read_agent``,
    ``copy_builtin_agent``, ``write_agent``, ``edit_agent``, ``validate_agent``,
    ``lint_agent``; ``list_tools`` reads the spec catalog directly). The concrete
    service (``kodo.agents.AgentWorkshop``) sits above ``kodo.tools`` in the
    import graph, so the engine hands it over through
    :meth:`EngineServices.agent_workshop`. Every method returns a
    JSON-serialisable dict and raises :class:`ValueError` — with a message
    written for the calling agent — for any request it refuses or cannot
    complete; the tools turn that into ``{"error": ...}``. The service builds
    every path itself, so no call can name a file outside the user agents root.
    """

    async def list_agents(self) -> dict[str, object]:
        """Every built-in and user agent, loaded or broken."""
        ...

    async def read_agent(self, name: str) -> dict[str, object]:
        """One agent's prompt and config or spec as written, and its frontmatter."""
        ...

    async def copy_builtin(self, name: str, prefix: str, replace: bool | None) -> dict[str, object]:
        """Copy a built-in with its pipeline; ``replace=None`` asks before overwriting."""
        ...

    async def write_agent(
        self, kind: str, name: str, prompt: str, config: Mapping[str, object]
    ) -> dict[str, object]:
        """Create or overwrite one user agent, then report on it."""
        ...

    async def edit_agent(
        self, name: str, file: str, old_string: str, new_string: str
    ) -> dict[str, object]:
        """Replace one exact string in one user agent file, then report on it."""
        ...

    async def validate_agent(self, name: str) -> dict[str, object]:
        """The load check and lint for one agent."""
        ...

    async def lint_agent(self, kind: str, name: str, prompt: str) -> dict[str, object]:
        """Lint a draft prompt that has not been written."""
        ...


class EngineServices(Protocol):
    """Structural shape of every engine-side operation a tool can trigger.

    The tools live below ``runtime`` in the import graph, so the operations
    they delegate upward — spawning sub-agents, rolling back, promoting a
    completed artifact, and pushing client notifications — are inverted through
    this single protocol.  The engine provides one concrete adapter
    (``_EngineServices``) that satisfies it by shape, keeping agent loading and
    the LLM loop in ``runtime`` while the dispatch logic stays in ``kodo.tools``.
    """

    async def run_subagent(
        self,
        caller: str,
        name: str,
        task_input: dict[str, object],
        max_rounds: int | None = None,
    ) -> dict[str, object]:
        """Run a sub-agent and return its structured result.

        ``task_input`` is the structured task validated against the sub-agent's
        ``input_schema``; the return is the structured output the sub-agent
        produced via ``return_result`` (its ``output_schema``).

        When the named sub-agent declares a ``critic:``, this runs the **whole**
        author→critic loop rather than a single pass — the engine spawns the
        author, hands its primary file to the critic, and re-runs the author on
        the same brief until the critic's findings backlog for that file is empty
        or the budget is spent (the two exchange findings through their own
        ``get_findings``/``return_result``, not through the task) —
        and the result carries an extra ``review`` block reporting how the loop
        ended. ``max_rounds`` caps that budget (the engine applies its own
        default when ``None``); it is ignored for a sub-agent with no critic.

        ``caller`` is the name of the agent making the call (the running agent —
        not necessarily the guide). The engine gates the spawn against
        that caller's declared sub-agent allow-list and raises ``PermissionError``
        when ``name`` is not permitted.
        """
        ...

    async def run_dependency_manager(self, task_input: dict[str, object]) -> dict[str, object]:
        """Run the ``toolchain_depsmgr`` sub-agent and return its structured result.

        The ungated sibling of :meth:`run_subagent`, dedicated to the
        ``toolchain_deps`` tool: holding that tool is the authorization, so the
        dependency-management sub-agent is spawned directly (a fixed engine-side
        name) without consulting any caller's ``subagents:`` allow-list and never
        appears in the caller's ``subagents:`` allow-list. ``task_input`` conforms to the
        sub-agent's ``input_schema``; the return is its ``output_schema`` result
        (carrying the ``status`` the tool translates, including
        ``dependencies_md_missing``).
        """
        ...

    async def run_web_search_agent(
        self, task_input: dict[str, object], tool_call_id: str
    ) -> dict[str, object]:
        """Run the ``web_search`` agent and return ``{"themes": [...], "note": "..."}``.

        Backs the ``web_search`` tool (doc/WEB_SEARCH.md). Like
        :meth:`run_dependency_manager` it is ungated — holding ``web_search``
        is the authorization, so the fixed engine-side agent never sits in any
        caller's ``subagents:`` allow-list. Unlike a ``run_subagent`` spawn it
        opens **no subsession** (``web_search`` is typically called from a
        sub-agent, and subsessions do not nest): the engine drives a silent,
        multi-round tool-calling turn (the agent plans its own discovery/read/
        synthesis loop via ``query_search_engine``/``read_webpage``) bounded by
        ``task_input["timeout"]``, and only the structured result comes back.
        ``task_input`` conforms to the sub-agent's ``input_schema`` (``query``,
        ``max_themes``, ``timeout``).

        ``tool_call_id`` (the ``web_search`` call's own ``tool_use`` block id)
        correlates the agent's live narration (``web_search.note``) and its
        persisted notes sidecar file with that call's card — see
        doc/WEB_SEARCH.md §6.
        """
        ...

    async def rollback(self, root: str, target_sha: str) -> None:
        """Roll one bound root's checkpoint mirror back to ``target_sha``.

        ``root`` is a logical path (a bound root's name, resolved the same
        way every other agent-supplied path is — see ``LogicalPathResolver``)
        identifying which of the session's N bound roots to roll back; a
        session with exactly one bound root still requires it, for the same
        reason ``find_files``'s ``root`` isn't optional.
        """
        ...

    async def disable_autonomous_mode(self) -> None:
        """Turn off autonomous mode and notify the client."""
        ...

    async def create_project(
        self, name: str, path: str | None = None, force: bool = False
    ) -> dict[str, object]:
        """Scaffold a new project directory and bind it to the session.

        When ``path`` is given it supersedes ``name``: the project is laid out
        in that exact directory. Otherwise the engine derives a filesystem-safe
        directory name from ``name`` and creates that directory under the
        session workspace root (auto-suffixing on collision). Either way it
        lays out ``specs/``, ``src/``, ``test/`` and the ``.kodo/`` marker +
        checkpoint mirror, then binds the directory to the session as a root
        and as its working directory. It never adds the directory to the
        editor window: the user does that from the session header.

        ``force`` (only meaningful with ``path``) lays out a directory that is
        already a Kōdo project again instead of raising, adding whatever is
        missing. The user's text in ``kodo.md`` is never overwritten.

        Returns ``{"path": <absolute project dir>, "name": <root label>,
        "open_in_editor": <bool>}`` — ``open_in_editor`` says whether the
        directory is already one of the editor window's workspace folders.

        Raises:
            ProjectLayoutError: ``path`` is already a Kōdo project and
                ``force`` is not set.
        """
        ...

    async def bootstrap_project(self, name: str = "") -> dict[str, object]:
        """Create a project when no workspace exists yet, mode-appropriately.

        Backs ``scaffold_new_project`` when the agent calls it with no ``path``
        and :meth:`has_workspace` is ``False`` — regardless of whether
        ``name`` was given, since a homeless session has nowhere to place
        *any* name yet (see :mod:`kodo.toolspecs._workspace`). Autonomous
        sessions never prompt anyone: they use *name* if given, else
        synthesize one (via the titler, falling back to a generic one), and
        create it as a named subdirectory under ``~/kodo-projects/``.
        Interactive sessions ask the client to show a native "open directory"
        folder-picker dialog (``prompt.choose_project_folder``) and create the
        project as a named subdirectory under the picked folder.

        Returns the same shape as :meth:`create_project`, or ``{"error":
        ...}`` if the interactive dialog was cancelled.
        """
        ...

    def has_workspace(self) -> bool:
        """Whether this session has any usable project/workspace *right now*.

        Read live on every dispatch (never snapshotted) so a root bound
        mid-turn — by ``scaffold_new_project``, or by the user
        adding a folder to the VS Code window directly — is picked up by the
        very next tool call in the same turn, not just the next turn.
        Mode-agnostic: at least one bound root exists (mirrors
        :meth:`~kodo.runtime.EngineCore._has_workspace`).
        """
        ...

    def root_paths(self) -> tuple[RootPath, ...]:
        """The filesystem roots this session's run may operate within, live.

        Read fresh on every access (mirrors :meth:`~kodo.runtime.EngineCore
        ._root_paths`) so ``get_root_paths`` and the security layer's root
        list always reflect the session's current workspace, including a
        folder added mid-turn — whether by a tool call or by a genuine VS
        Code ``workspace.folders`` push from the user manually editing the
        workspace.
        """
        ...

    async def command_screening(self) -> CommandScreeningLike | None:
        """The engine's half of command screening (doc/COMMAND_SCREENING.md §3).

        Read at the moment of the call. ``None`` when commands are not screened:
        a headless server, no sandbox on this host, the setting switched off, or
        a posture without screening. Waits for the test of the sandbox while it
        still runs, and raises when the server stops before there is an answer.
        """
        ...

    def session_info(self) -> SessionInfo:
        """The main session's id, name and working directory, read live.

        The working directory changes when a project is scaffolded, and the name
        when the session gets its title, so a tool asks each time it needs them.
        """
        ...

    async def init_project(self, path: str) -> dict[str, object]:
        """Augment an existing directory with Kodo's project layout and git mirror.

        Unlike :meth:`create_project`, ``path`` must already exist. The
        engine judges the directory empty when it holds no entries besides
        dotfiles/dot-directories (``.git/``, ``.gitignore``, ...); only then
        are ``specs/``, ``src/``, ``test/`` created. If ``path`` is already
        a Kodo project (it has a ``.kodo/checkpoints/``), this is a no-op success —
        nothing on disk is touched. Otherwise ``.kodo/`` (with a starter
        ``kodo.md`` for the user's standing instructions, if it has none)
        and the checkpoint git mirror — with its mandatory baseline commit —
        are created. Either way the directory is bound to the session (an
        already-registered root keeps its label) and becomes its working
        directory; it is never added to the editor window.

        Returns ``{"path": ..., "name": <root label>, "scaffolded":
        <bool>, "already_scaffolded": <bool>, "open_in_editor": <bool>}``.

        Raises:
            ProjectLayoutError: ``path`` does not exist or is not a
                directory.
        """
        ...

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        """Tell the client this call has cleared the security gate and its
        tool handler is about to run.

        Fired by :class:`ToolDispatcher` right after the gate resolves
        (allowed outright, or the user granted permission) — the moment a
        run_command timeout genuinely starts. Lets the client defer its
        "waiting for tool output" timeout animation past whatever judging
        round or permission wait preceded this point (doc/SECURITY.md §6).
        """
        ...

    async def add_security_rule(self, scope: str, executable: str, subcommand: str) -> None:
        """Persist a Phase 2 "always allow" rule at the given scope.

        Fired by :class:`ToolDispatcher` when a permission response carries
        a ``remember`` choice for a call whose decision offered a
        ``rule_offer`` (doc/SECURITY_RULES_PLAN.md §2.3/§2.4). ``scope`` is
        ``"session"`` (this session only, survives crash-resume) or
        ``"global"`` (every session, this machine); any other value is a
        no-op. ``executable``/``subcommand`` are exactly the offered shape —
        never re-derived from the live tool call, so a stale or manipulated
        client response can at most grant the *specific* shape the server
        already decided was safe to generalize.
        """
        ...

    async def emit_plan_state(self, plan: dict[str, object], reason: str, issue: str = "") -> None:
        """Show the user the session's plan as it stands right now.

        Fired by ``get_plan`` and ``plan_step_forward`` after each call, and by
        the engine itself when a planner's result creates a plan. The *same*
        state the tool returns to the model reaches the user as a rendered
        widget, so the two can never disagree about where the work stands
        (doc/PLANNING.md §6).

        This is the only half of the plan the user sees; they never read the
        tool's JSON. And it is only a *view* — the widget is persisted as a
        marker, which carries no ``role`` and so is never rebuilt into any
        agent's message history. The model's copy comes from the tool result,
        the user's from here, and neither path feeds the other.

        ``plan`` is a :class:`kodo.plan.PlanState` as a plain dict. ``reason``
        says which call produced it (``"created"`` / ``"read"`` / ``"step"`` /
        ``"abandoned"``) so the widget can title itself; it is never shown to a
        model. ``issue`` is an optional warning for the card, set only by the
        engine when a planner's result carried tasks it could not use.
        """
        ...

    async def add_security_path_rule(self, scope: str, executable: str, path: str) -> None:
        """Persist a workspace-escape path rule at the given scope
        (doc/SECURITY_RULES_PLAN.md §2.7) — the sibling of
        :meth:`add_security_rule` for a ``kind="path"`` part's ``rule_offer``.
        Same scope/no-op semantics; ``executable``/``path`` are exactly the
        server's own offered shape, never re-derived from the wire.
        """
        ...

    def local_catalog(self) -> LocalCatalogLike:
        """The session's Model Importer catalog service (:class:`LocalCatalogLike`).

        One instance per engine, created on first use, so the headers and repo
        snapshots it caches are shared by every importer tool call in the session.
        """
        ...

    def agent_workshop(self) -> AgentWorkshopLike:
        """The Agent Builder's agent service (:class:`AgentWorkshopLike`).

        Bound to the process-wide agent registry, so an agent the builder writes
        reaches every session and the picker as soon as the call returns.
        """
        ...

    async def report_agent_review(self, review: AgentReview) -> str | None:
        """Show one agent review in the session, and offer Agent Builder on its concerns.

        Backs ``report_agent_review`` (doc/AGENT_BUILDER.md §5.3). The engine
        posts the review as one persisted entry; when it holds concerns, it
        asks the user, once the turn ends, whether to open Agent Builder on
        them. Returns ``None`` when shown, else why it was refused: a session
        reports one review.
        """
        ...


@dataclass
class ScreeningPlan:
    """What the security gate tells ``run_command`` about one screened call.

    Written by the gate, read by the handler, and dropped by the dispatcher when
    the call ends (doc/COMMAND_SCREENING.md §4). The handler does not judge the
    command again.

    Attributes:
        screening: The engine's half, taken once for the whole call.
        request: The review request before the first run; the later ones are
            copies of it with the last run filled in.
        decision: The security layer's verdict that led here.
        tool_input: The call's parsed input.
        timeout: Seconds that each run may take.
        confined: ``False`` once the user, or a review with an ``unconfined``
            grant, let the command run without the sandbox before it ran.
        grants: What a review before the run already granted.
        denied: Set when the call ends in a denial of the security review.
    """

    screening: CommandScreeningLike
    request: ReviewRequest
    decision: SecurityDecisionLike
    tool_input: dict[str, object]
    timeout: float
    confined: bool = True
    grants: tuple[Grant, ...] = ()
    denied: bool = False


@dataclass
class ToolContext:
    """Everything a tool handler may touch, plus per-run mutable state.

    One instance is created per agent run (guide or leaf) by the engine
    and shared across every tool call in that run.  Handlers mutate
    ``stop_requested`` and ``returned_output``; the owning
    :class:`~kodo.tools.ToolDispatcher` exposes them back to the engine.

    The autonomous mode a handler should honour is read from
    ``session.effective_autonomous`` (frozen for the whole prompt), not stored
    on the context, so no per-run snapshot can drift from the session.

    Attributes:
        resolver: Path resolver for the native file/shell tools — a logical
            (bound-root-name keyed) resolver, shared by both workflow modes.
        gate: Approval/question gate (protocol).
        security: The security layer (protocol), consulted by the dispatcher
            before every dispatch; ``None`` disables gating (tests/legacy
            callers).
        session: Session state (protocol); ``effective_autonomous`` is the
            frozen mode for this prompt.
        services: Engine-side operations (protocol): sub-agent launch,
            author/critic iteration, rollback, mode disable, project creation,
            and the live ``has_workspace``/``root_paths`` queries
            ``has_workspace``/``root_paths`` below delegate to.
        agent_name: Name of the running agent (used as the jsonl ``author``/
            ``reviewer`` field).
        session_id: Session ID for this run.
        util_paths: Absolute paths to the bundled third-party CLI utils keyed by
            manifest name (``"fd"``, ``"ripgrep"``), or absent when a util is not
            yet installed.  Injected by the engine from ``kodo.binutils`` so the
            search tools never import that package directly (tier rule).
        output_schema: The running sub-agent's declared ``output_schema`` (from
            its :class:`~kodo.agents.SubAgentSpec`), injected by the engine so
            ``return_result`` can validate/normalize the agent's result against
            it. ``None`` for the top-level agents (guide/problem_solver), which have
            no spec and never call ``return_result``.
        current_tool_use_id: The ``tool_use`` block id of the call currently
            being handled, set by :class:`~kodo.tools.ToolDispatcher` before
            each dispatch. Lets a handler correlate out-of-band client frames
            with its own persisted tool call (``ask_user`` forwards it on the
            ``prompt.question`` request). Empty for legacy callers that
            dispatch without an id.
        screening_plan: How the current ``run_command`` call is screened, or
            ``None`` for every other call. Set by the dispatcher's security
            gate, cleared by the dispatcher when the call ends.
        stop_requested: Set ``True`` by the terminal ``return_result`` tool
            to end the run.
        returned_output: The normalized result the sub-agent passed to
            ``return_result`` (with the engine-owned ``schema_compliance`` field),
            or ``None`` until it calls it. Read back by the engine after the run.
        findings_dir: This session's ``findings/`` directory (doc/FINDINGS.md),
            or ``None`` when no session store is attached. Injected by the
            engine so ``get_findings`` never has to derive a session path for
            itself — ``session_id`` is the *subsession* id inside a sub-agent
            run, so it could not.
        findings_key: The id of the **work product** this run's author/critic
            round targets, or ``""`` when the run is not a review round (or is
            an author's first pass, before anything is written). This is what
            makes ``get_findings`` auto-scoped: the agent never names a scope,
            and an empty one answers with an empty list rather than an error.
            Was a single document's path until 2026-09-04; a reviewable unit is
            now every file one review loop produced.
        plan_dir: This session's ``plan/`` directory (doc/PLANNING.md), or
            ``None`` when no session store is attached. Injected for the same
            reason :attr:`findings_dir` is — inside a sub-agent run
            ``session_id`` is the *subsession* id, so no tool could derive the
            session's own store path. Unlike findings there is no key to go with
            it: a session has exactly one plan, which is what lets ``get_plan``
            and ``plan_step_forward`` take no arguments at all.
        deadline: Unix timestamp this run must wrap up by, or ``None`` if the
            run is not time-boxed. Populated only for the ``web_search``
            agent's dispatcher (from its caller-supplied, 600s-capped
            ``timeout``); read by ``remaining_time`` and ``wait`` (which
            clamps its own sleep so it never sleeps past the deadline).
        read_policy: Paths ``read_file`` refuses and how much it returns, or
            ``None`` for no limits. Set only for the security expert, which
            reads scripts on the word of the text it is reviewing.
        security_review: The review the run belongs to, or ``None`` outside
            one. Set only for the security expert.
    """

    resolver: PathResolver
    gate: GateLike
    session: SessionLike
    services: EngineServices
    agent_name: str
    session_id: str
    security: SecurityLike | None = None
    util_paths: dict[str, Path] = field(default_factory=dict)
    output_schema: dict[str, object] | None = None
    current_tool_use_id: str = ""
    screening_plan: ScreeningPlan | None = None
    stop_requested: bool = False
    returned_output: dict[str, object] | None = None
    findings_dir: Path | None = None
    findings_key: str = ""
    plan_dir: Path | None = None
    deadline: float | None = None
    read_policy: ReadPolicy | None = None
    security_review: SecurityReviewLike | None = None

    @property
    def has_workspace(self) -> bool:
        """Whether this run has *any* usable project/workspace *right now* —
        read live via :meth:`EngineServices.has_workspace` on every access.
        This deliberately does *not* fall back to the session's physical
        root — it is what :class:`~kodo.tools.ToolDispatcher` checks before
        dispatching a call to a tool whose spec sets
        ``requires_project=True``."""
        return self.services.has_workspace()

    @property
    def root_paths(self) -> tuple[RootPath, ...]:
        """Filesystem roots the agent may operate within, read live via
        :meth:`EngineServices.root_paths` on every access (one entry per
        bound root, in either workflow mode). Surfaced by
        ``get_root_paths``."""
        return self.services.root_paths()

    @property
    def command_cwd(self) -> Path:
        """The directory a ``run_command`` with no ``working_dir`` runs in.

        The resolver's :attr:`~kodo.tools.LogicalPathResolver.default_cwd`
        whenever a workspace/project is bound. With **no** workspace at all
        that property has nothing to report and raises
        :class:`~kodo.tools.NoWorkspaceError`, so this falls back to the
        session's private scratch directory
        (``~/.kodo/sessions/<id>/tmp``, :func:`kodo.project.session_temp_dir`),
        creating it on demand — ``run_command`` is ``requires_project=False``
        and must still be able to run (``cd /somewhere && git status`` is a
        perfectly ordinary homeless-session command), so it needs *some* real
        directory to spawn the subprocess in rather than crashing the runtime
        worker (doc/SECURITY.md §3.1a).

        The scratch directory is deliberately **not** under
        ``kodo.common.system_temp_roots()``, so choosing it as the fallback
        does not quietly widen the security layer's OS-temp carve-out: with
        ``roots`` empty every path resolved against it is still "outside" and
        still asks. That is exactly why :class:`~kodo.tools.ToolDispatcher`
        feeds this same value to the security layer as ``default_cwd`` — the
        permission prompt names the directory the command will genuinely run
        in, and the verdict is unchanged either way.

        The fallback is keyed on :attr:`has_workspace` *first*, not merely on
        ``default_cwd`` happening to raise: ``SessionWorkspace.physical_root``
        (the parent of the window's first folder) can be set on a session
        with **no** bound folders at all, and running there would be exactly
        the "silently operating against ``$HOME``" behaviour
        ``EngineCore._has_workspace`` exists to prevent — while the security
        layer, judging on the same empty ``roots``, would be describing a
        different directory entirely. The ``NoWorkspaceError`` catch stays as
        the complementary guard for the mirror-image state (a locked,
        disconnected session whose bound roots make ``has_workspace`` true
        while ``physical_root`` is still ``None``).
        """
        if self.has_workspace:
            try:
                return self.resolver.default_cwd
            except NoWorkspaceError:
                pass
        scratch = session_temp_dir(self.session_id)
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch
