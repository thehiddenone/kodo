"""Filesystem path conventions for Kodo.

Three concepts (see the ``project-kodo`` memory):

* :class:`WorkspaceLayout` — the **global home** tier.  Rooted at ``~/.kodo``
  and shared by the singleton server across every VS Code window.  Owns the
  global ``sessions/``, ``logs/``, ``etc/settings.json`` and the
  ``kodo-server`` discovery file.  It is window-agnostic — there is exactly
  one per machine.

* :class:`SessionWorkspace` — the **per-session window view**.  Holds the
  physical root (the parent directory of the window's first folder) plus the
  **logical root**: a mutable map of VS Code workspace-folder *names* to their
  real physical paths.  Pushed over the WS protocol per session and consumed by
  :func:`kodo.tools.resolve_logical` for Problem Solver path resolution.

* :class:`ProjectLayout` — the *single project* tier.  Rooted at a project
  folder with ``specs/``, ``src/`` and ``test/``, whose ``.kodo/`` directory
  holds the git mirror checkpoints and ``kodo.md`` (the user's standing
  instructions for this project, :mod:`kodo.project._kodo_md`).
"""

from __future__ import annotations

import hashlib
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from ._kodo_md import replace_old_manifest, write_starter_kodo_md

_KEY_NAME_MAX_CHARS = 50


def kodo_user_dir() -> Path:
    """``~/.kodo/`` — the global Kodo home (config, cache, sessions, logs)."""
    return Path.home() / ".kodo"


def kodo_skills_dir() -> Path:
    """``~/.kodo/skills/`` — the user-level Agent Skills store (doc/SKILLS.md).

    One directory per installed skill, each holding a ``SKILL.md`` (open Agent
    Skill format: YAML frontmatter with ``name``/``description``, then the
    instruction body) plus whatever bundled files that body references. Skills
    are installed by dropping a directory here by hand — there is no installer
    — so this path is the whole contract between the user and the feature, and
    :class:`kodo.skills.SkillStore` treats every entry as untrusted input.

    Exposed here, next to ``session_temp_dir``, so both the ``use_skill`` tool
    (T2.5) and the singleton server's ``skills.list``/``skills.delete``
    handlers resolve the same root without either importing the other.
    """
    return kodo_user_dir() / "skills"


def kodo_notes_dir() -> Path:
    """``~/.kodo/notes/`` — the notes agents keep for every project (doc/NOTES.md §4).

    The notes of one project are in :attr:`ProjectLayout.notes_dir`.
    """
    return kodo_user_dir() / "notes"


def kodo_security_notes_dir(path: Path, *, platform: str = sys.platform) -> Path:
    """``~/.kodo/security_notes/<key>/`` — what the security expert noted about one project.

    The notes are kept outside the project, so that they cannot arrive with a
    cloned repository (doc/COMMAND_SCREENING.md §7). The key is the last part of
    the project's path and 16 hex digits of the SHA-256 of the whole path.

    Args:
        path (Path): The project folder. Symlinks are followed.
        platform (str): ``sys.platform`` of the host. On macOS and Windows two
            spellings that differ in case name one folder, so there they get
            the same key.

    Returns:
        Path: The folder. It is not created here.
    """
    spelling = str(path.resolve())
    if platform in ("darwin", "win32"):
        spelling = unicodedata.normalize("NFC", spelling).casefold()
    digest = hashlib.sha256(spelling.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    # Cut, because a folder name can be as long as the file system allows. The
    # root of a drive has no name.
    name = Path(spelling).name[:_KEY_NAME_MAX_CHARS] or "root"
    return kodo_user_dir() / "security_notes" / f"{name}-{digest}"


def kodo_agents_dir() -> Path:
    """``~/.kodo/agents/`` — the user-installed agent store (doc/USER_AGENTS.md).

    Two kinds of entry live directly under this root, and the layout is what
    tells them apart:

    - **one directory per user top-level agent**, named after the agent and
      holding exactly two files — ``<agent_name>.json`` (how it is selected) and
      ``agent_<agent_name>.md`` (its prompt);
    - **one shared ``subagents/`` directory**, holding every user sub-agent as a
      ``subagent_<name>.md`` prompt beside its ``<name>.json`` contract. They are
      shared: any user top-level agent may list any of them.

    ``subagents`` is therefore a **reserved** directory name — a user agent
    called ``subagents`` would be indistinguishable from that shared directory
    — as is any name beginning with ``kodo_``, which every built-in agent
    carries so that a user file can never collide with one.

    Exposed here, beside ``kodo_skills_dir``, so the registry, the installer and
    the server's ``agents.*`` handlers all resolve the same root without
    importing one another.
    """
    return kodo_user_dir() / "agents"


def kodo_user_subagents_dir() -> Path:
    """``~/.kodo/agents/subagents/`` — the shared user sub-agent directory.

    Named rather than spelled out at each call site because it is the one path
    under :func:`kodo_agents_dir` that is *not* a top-level agent's bundle, and
    the difference matters to every caller that iterates the root.
    """
    return kodo_agents_dir() / "subagents"


def session_attachments_dir(session_id: str) -> Path:
    """``~/.kodo/sessions/<session_id>/attachments`` — one session's stored prompt attachments.

    Mirrors the layout `kodo.state.TransientStore` builds internally (session
    root `kodo_dir/sessions/<id>`) but is exposed here as a T0 helper so
    `kodo.tools`'s `read_attachment` tool can resolve an attachment by ID
    straight from `ToolContext.session_id`, without importing `kodo.state`
    (same precedent as `session_temp_dir` for `Tool.resolve_path`).
    """
    return kodo_user_dir() / "sessions" / session_id / "attachments"


def session_temp_dir(session_id: str) -> Path:
    """``~/.kodo/sessions/<session_id>/tmp`` — one session's private scratch space.

    Lives outside every project root and workspace folder, so it is never
    reachable through the ordinary project-confined/logical path resolvers.
    The native file tools (`create_file`, `create_directory`, `edit_file`,
    `filesystem`, `find_files`, `find_text_in_files`) resolve here instead of
    the project root when called with `temporary: true` (see
    `kodo.tools.Tool.resolve_path`, doc/SECURITY.md). Changes made there never
    enter a project's checkpoint mirror — `kodo.runtime._checkpoints`'s
    `mutation_paths` is only ever asked to resolve *those same relative
    paths* against the project resolver, and the coordinator skips the call
    outright when `temporary` is set — and the security layer always allows
    them, regardless of Command Control posture.
    """
    return kodo_user_dir() / "sessions" / session_id / "tmp"


class ProjectLayoutError(Exception):
    """Raised when the project directory does not conform to the expected layout."""


class WorkspaceLayout:
    """Global home-tier path conventions for the singleton server.

    Rooted at ``~/.kodo`` (``kodo_user_dir()``).  There is one instance per
    machine, shared by every VS Code window's session.  It owns the global
    ``sessions/``/``logs/``/``etc/settings.json`` plus the ``kodo-server``
    discovery file.  Per-window state (physical root, the logical folder map,
    the bound project) lives in :class:`SessionWorkspace`, not here.

    Args:
        root: Home directory; defaults to ``~/.kodo``.
    """

    __root: Path

    def __init__(self, root: Path | None = None) -> None:
        self.__root = (root or kodo_user_dir()).resolve()

    @property
    def kodo_dir(self) -> Path:
        """``~/.kodo/`` — the global home directory."""
        return self.__root

    @property
    def sessions_dir(self) -> Path:
        """``~/.kodo/sessions/`` — per-session stores (mode-agnostic)."""
        return self.__root / "sessions"

    @property
    def logs_dir(self) -> Path:
        """``~/.kodo/logs/`` — server log directory."""
        return self.__root / "logs"

    @property
    def etc_dir(self) -> Path:
        """``~/.kodo/etc/`` — small owned-config files (global settings, the
        local LLM registry and download index, cloud API key settings; see
        :mod:`kodo.llms.local_registry`, :mod:`kodo.llms.llamacpp._manager`
        and kodo-vsix's ``cloud-credentials.ts``)."""
        return self.__root / "etc"

    @property
    def server_log(self) -> Path:
        """``~/.kodo/logs/server.log``."""
        return self.logs_dir / "server.log"

    @property
    def llm_requests_dir(self) -> Path:
        """``~/.kodo/logs/llm_requests/`` — per-call LLM logs."""
        return self.logs_dir / "llm_requests"

    @property
    def settings_json(self) -> Path:
        """``~/.kodo/etc/settings.json`` — the single global settings file."""
        return self.etc_dir / "settings.json"

    @property
    def kodo_md(self) -> Path:
        """``~/.kodo/kodo.md`` — the user's standing instructions for every project."""
        return self.__root / "kodo.md"

    @property
    def server_discovery(self) -> Path:
        """``~/.kodo/kodo-server`` — discovery file holding ``{pid, port}``."""
        return self.__root / "kodo-server"

    def init(self) -> None:
        """Create the global ``~/.kodo/`` skeleton (sessions + logs + etc)."""
        self.kodo_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.etc_dir.mkdir(parents=True, exist_ok=True)


class SessionWorkspace:
    """Per-session view of one VS Code window: physical root + logical folders.

    Each session is driven from exactly one window; this object mirrors that
    window's workspace shape.  The **physical root** is the parent directory of
    the window's first folder (the default cwd for unscoped Problem Solver
    work).  The **logical root** is the set of open workspace folders keyed by
    their (VS-Code-disambiguated) display names — a logical path begins with one
    of those names, anchoring the remainder to that folder's real physical path
    (see :func:`kodo.tools.resolve_logical`).

    Args:
        physical_root: Parent of the window's first folder; ``None`` until
            the client pushes ``workspace.folders`` or a project-bootstrap
            flow resolves one explicitly. Never silently defaulted to ``~``
            or any other directory — a homeless session genuinely has no
            anchor yet, and every consumer of :attr:`physical_root` must
            treat ``None`` as "nothing to work with" rather than guess.
        folders: Logical name → physical path of every open workspace folder.
    """

    __physical_root: Path | None
    __folders: dict[str, Path]
    __code_workspace_file: Path | None

    def __init__(
        self, physical_root: Path | None = None, folders: dict[str, Path] | None = None
    ) -> None:
        self.__physical_root = physical_root.resolve() if physical_root is not None else None
        self.__folders = {name: Path(p).resolve() for name, p in (folders or {}).items()}
        self.__code_workspace_file = None

    @property
    def physical_root(self) -> Path | None:
        """Parent directory of the window's first folder; ``None`` if unknown."""
        return self.__physical_root

    @property
    def folders(self) -> dict[str, Path]:
        """Copy of the logical-root map (name → physical path)."""
        return dict(self.__folders)

    @property
    def code_workspace_file(self) -> Path | None:
        """The ``.code-workspace`` file the window was opened from, if any.

        ``None`` for a plain folder/multi-root-by-hand workspace, or when
        kodo-vsix hasn't pushed one yet. Mirrors what
        ``kodo.state.TransientStore.workspace_code_file`` persists — kept
        here too so this object's own "mirrors this window's workspace
        shape" invariant stays true for in-process consumers that only ever
        see the live ``SessionWorkspace``, not the persisted store.
        """
        return self.__code_workspace_file

    def set_physical_root(self, root: Path) -> None:
        """Replace the physical root (pushed over the WS protocol, or resolved
        explicitly by a project-bootstrap flow)."""
        self.__physical_root = root.resolve()

    def set_folders(self, folders: dict[str, Path]) -> None:
        """Replace the logical-root folder map (pushed over the WS protocol)."""
        self.__folders = {name: Path(p).resolve() for name, p in folders.items()}

    def set_code_workspace_file(self, path: Path | None) -> None:
        """Replace the remembered ``.code-workspace`` file (pushed over the
        WS protocol), or clear it with ``None``."""
        self.__code_workspace_file = path.resolve() if path is not None else None


@dataclass(frozen=True)
class ProjectLayout:
    """Canonical path conventions for a single Kodo project.

    All paths are derived from ``root``; this dataclass is a thin helper
    that avoids string concatenation scattered throughout the codebase.

    Attributes:
        root: Absolute path to the Kodo project root.
    """

    root: Path

    # ------------------------------------------------------------------
    # Computed paths
    # ------------------------------------------------------------------

    @property
    def kodo_md(self) -> Path:
        """``<root>/.kodo/kodo.md`` — the user's standing instructions for this project."""
        return self.kodo_dir / "kodo.md"

    @property
    def specs_dir(self) -> Path:
        """``<root>/specs/`` — specification and documentation files."""
        return self.root / "specs"

    @property
    def src_dir(self) -> Path:
        """``<root>/src/`` — source code, excluding tests."""
        return self.root / "src"

    @property
    def test_dir(self) -> Path:
        """``<root>/test/`` — TDD and end-to-end test code."""
        return self.root / "test"

    @property
    def kodo_dir(self) -> Path:
        """``<root>/.kodo/`` — per-project Guided state (evolution logs, mirror)."""
        return self.root / ".kodo"

    @property
    def security_json(self) -> Path:
        """``<root>/.kodo/security.json`` — project-scoped security rules."""
        return self.kodo_dir / "security.json"

    @property
    def notes_dir(self) -> Path:
        """``<root>/.kodo/notes/`` — the notes agents keep for this project."""
        return self.kodo_dir / "notes"

    @property
    def checkpoints_dir(self) -> Path:
        """``<root>/.kodo/checkpoints/`` — git mirror repository."""
        return self.kodo_dir / "checkpoints"

    @property
    def is_scaffolded(self) -> bool:
        """Whether Kōdo has already set this folder up as a project.

        The checkpoint mirror is the sign, because only Kōdo creates it. A
        ``.kodo/`` holding nothing but a ``kodo.md`` the user wrote, or notes
        an agent stored, is not a scaffolded project.
        """
        return self.checkpoints_dir.is_dir()

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def init(self, *, force: bool = False) -> None:
        """Create the standard Kodo project layout under ``root``.

        Creates ``specs/``, ``src/``, ``test/``, ``.kodo/`` and
        ``.kodo/kodo.md`` if absent. Refuses a folder that is already a
        project unless ``force=True``. Text the user wrote into ``kodo.md`` is
        never overwritten, with or without ``force``.

        Args:
            force (bool): Lay out a folder that is already a Kōdo project
                again, adding whatever is missing.

        Raises:
            ProjectLayoutError: The folder is already a project
                (:attr:`is_scaffolded`) and ``force`` is ``False``.
        """
        if self.is_scaffolded and not force:
            raise ProjectLayoutError(
                f"{self.root} is already a Kōdo project: {self.checkpoints_dir} exists. "
                "Pass force=True to lay it out again."
            )

        self.root.mkdir(parents=True, exist_ok=True)
        self.specs_dir.mkdir(exist_ok=True)
        self.src_dir.mkdir(exist_ok=True)
        self.test_dir.mkdir(exist_ok=True)
        self.kodo_dir.mkdir(exist_ok=True)

        self.__ensure_kodo_md()

    def init_existing(self) -> tuple[bool, bool]:
        """Augment an already-existing directory with the Kodo project layout.

        Unlike :meth:`init`, ``root`` is expected to already exist and may
        hold unrelated content: ``specs/``, ``src/`` and ``test/`` are only
        created when the directory is otherwise empty — no entries, or only
        entries whose name starts with a dot (e.g. ``.git/``,
        ``.gitignore``) — so pre-existing content is never touched. When
        ``root`` is already a Kodo project (:attr:`is_scaffolded`), this
        is a no-op success (nothing on disk is touched) rather than an
        error, so callers like ``scaffold_new_project`` can point at an
        already-scaffolded directory and simply succeed. Otherwise
        ``.kodo/`` and a starter ``kodo.md`` are created if absent; the caller
        (via ``RootMirrorManager.prepare``) follows up with the checkpoint git
        mirror and its mandatory baseline commit.

        Returns:
            tuple[bool, bool]: ``(scaffolded, already_scaffolded)``.
                ``scaffolded`` is ``True`` if the directory was judged empty
                and the standard ``specs/``/``src/``/``test/`` layout was
                created. ``already_scaffolded`` is ``True`` if ``root`` was
                already a project and nothing was done; in that case
                ``scaffolded`` is always ``False``.

        Raises:
            ProjectLayoutError: ``root`` does not exist or is not a
                directory.
        """
        if not self.root.is_dir():
            raise ProjectLayoutError(
                f"{self.root} does not exist or is not a directory — scaffold_new_project "
                "augments an existing project directory, it does not create one."
            )
        if self.is_scaffolded:
            return False, True

        is_empty = all(entry.name.startswith(".") for entry in self.root.iterdir())
        if is_empty:
            self.specs_dir.mkdir(exist_ok=True)
            self.src_dir.mkdir(exist_ok=True)
            self.test_dir.mkdir(exist_ok=True)

        self.kodo_dir.mkdir(exist_ok=True)
        self.__ensure_kodo_md()

        return is_empty, False

    def scaffold_kodo_dir(self) -> None:
        """Create ``.kodo/`` and a starter ``kodo.md`` if absent.

        The lightweight counterpart of :meth:`init` used when Kōdo first touches
        an arbitrary directory (e.g. a Problem Solver workspace folder getting
        its checkpoint mirror): it creates only ``.kodo/`` and ``kodo.md`` —
        never ``specs/``, ``src/``, or ``test/`` — and never overwrites text
        the user wrote. An old project manifest is replaced by the starter.
        """
        self.kodo_dir.mkdir(parents=True, exist_ok=True)
        self.__ensure_kodo_md()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def __ensure_kodo_md(self) -> None:
        """Write the starter where ``kodo.md`` is absent or nothing but an old manifest."""
        if not write_starter_kodo_md(self.kodo_md, within=self.root):
            replace_old_manifest(self.kodo_md, within=self.root)
