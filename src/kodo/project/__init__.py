"""Kodo project layout conventions and the user's standing instructions (``kodo.md``)."""

from ._kodo_md import (
    KODO_MD_MAX_CHARS,
    KODO_MD_STARTER,
    InstructionsFile,
    StandingInstructions,
    read_standing_instructions,
    render_standing_instructions,
    replace_old_manifest,
    write_starter_kodo_md,
)
from ._layout import (
    ProjectLayout,
    ProjectLayoutError,
    SessionWorkspace,
    WorkspaceLayout,
    kodo_agents_dir,
    kodo_notes_dir,
    kodo_security_notes_dir,
    kodo_skills_dir,
    kodo_user_dir,
    kodo_user_subagents_dir,
    session_attachments_dir,
    session_temp_dir,
)

__all__ = [
    "KODO_MD_MAX_CHARS",
    "KODO_MD_STARTER",
    "InstructionsFile",
    "ProjectLayout",
    "ProjectLayoutError",
    "SessionWorkspace",
    "StandingInstructions",
    "WorkspaceLayout",
    "kodo_agents_dir",
    "kodo_notes_dir",
    "kodo_security_notes_dir",
    "kodo_skills_dir",
    "kodo_user_subagents_dir",
    "kodo_user_dir",
    "session_attachments_dir",
    "session_temp_dir",
    "read_standing_instructions",
    "render_standing_instructions",
    "replace_old_manifest",
    "write_starter_kodo_md",
]
