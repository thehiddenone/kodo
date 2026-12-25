"""``run_command`` tool spec — native shell tool.

Dispatch lives in :mod:`kodo.tools` (one handler module per tool), which
resolves ``working_dir`` through the run's active resolver — a bound root's
name, resolved via ``LogicalPathResolver`` (any absolute path is also
accepted unrestricted, including the session's private scratch directory,
``kodo.project.session_temp_dir``) — then runs the command via
:func:`asyncio.create_subprocess_shell`. Neither this spec nor the dispatcher
impose any other restriction on the command itself — that is the security
layer's job.
"""

from __future__ import annotations

from ._intent import INTENT_PROPERTY
from ._spec import SecurityImpact, ToolSpec

__all__ = ["RUN_COMMAND"]


RUN_COMMAND: ToolSpec = ToolSpec(
    name="run_command",
    external_name="Run Command",
    user_description="Run shell command",
    description=(
        "Execute a shell command and return its exit code, stdout, and "
        "stderr. Runs via the system shell with stdin closed (commands that "
        "read interactive input get immediate EOF — they never block). "
        "working_dir defaults to the project root and, if given, must resolve "
        "inside it — or be the absolute path of your private scratch directory "
        "(from `get_root_paths` with `temporary: true`), which is also always "
        "accepted. You MUST supply a timeout (seconds): the command is killed "
        "if it has not finished by then, and the result reports a null exit "
        "code with a 'timed out' note on stderr. Choose a value that comfortably "
        "covers the expected runtime — e.g. ~10s for a quick CLI check, ~120s "
        "for a build, more for a long test suite — but small enough that a hung "
        "command fails fast instead of stalling the agent.\n\n"
        "Kōdo can run a command it would otherwise ask the user about in a "
        "sandbox, and the result then lists what the sandbox blocked. When a "
        "call comes back with 'The security review DENIED this run_command "
        "call', read the reason and send a command that follows the safer way; "
        "never send the same command again. Such a command can run more than "
        "once in one call, so put a step that must not repeat (it appends, "
        "sends or publishes something) in a call of its own.\n\n"
        "When to use: running a command the toolchain tools "
        "(`toolchain_build` / `toolchain_deps`) don't cover — e.g. a one-off CLI "
        "invocation needed to scaffold or inspect the project."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "intent": INTENT_PROPERTY,
            "command": {
                "type": "string",
                "description": "Shell command to execute.",
            },
            "timeout": {
                "type": "number",
                "description": (
                    "Maximum seconds to wait for the command to finish before "
                    "it is killed. Required. Pick a value that fits the expected "
                    "runtime with headroom (e.g. 10 for a quick check, 120 for a "
                    "build); a hung command then fails fast rather than stalling "
                    "the agent."
                ),
                "exclusiveMinimum": 0,
            },
            "working_dir": {
                "type": "string",
                "description": (
                    "Directory to run the command in, relative to the project "
                    "root (or an absolute path inside it) — or the absolute path "
                    "of your private scratch directory (from `get_root_paths` "
                    "with `temporary: true`), which is always accepted too. "
                    "Defaults to the project root — or, when no project is "
                    "bound yet, to your private scratch directory."
                ),
            },
        },
        "required": ["intent", "command", "timeout"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "exit_code": {
                "type": ["integer", "null"],
                "description": "Process exit code (null if it could not be determined).",
            },
            "stdout": {"type": "string", "description": "Captured standard output."},
            "stderr": {"type": "string", "description": "Captured standard error."},
            "checkpoint_sha": {
                "type": "string",
                "description": (
                    "Mirror checkpoint commit recording the filesystem changes this "
                    "command made (present only when it mutated files; absent otherwise)."
                ),
            },
            "checkpoint_root": {
                "type": "string",
                "description": (
                    "Root of the .kodo/checkpoints mirror checkpoint_sha belongs to "
                    "(present alongside checkpoint_sha)."
                ),
            },
            "confined": {
                "type": "boolean",
                "description": (
                    "True when the command ran in the sandbox, false when it was allowed to "
                    "run without it. Absent, like every field below, for a command that was "
                    "not screened."
                ),
            },
            "blocked": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "What the sandbox blocked in the last run. The list may be incomplete."
                ),
            },
            "granted": {
                "type": "array",
                "items": {"type": "string"},
                "description": "What the last run was allowed on top of the sandbox's limits.",
            },
            "runs": {
                "type": "integer",
                "description": (
                    "How often the command ran in this call. Every run started from the beginning."
                ),
            },
            "earlier_runs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "exit_code": {"type": ["integer", "null"]},
                        "output_tail": {"type": "string"},
                    },
                    "required": ["exit_code", "output_tail"],
                },
                "description": (
                    "The exit code and the last lines of output of each run before the last one."
                ),
            },
            "hidden_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "For a failed command: files with credentials that exist and that the "
                    "sandbox hid from it. The command may have failed because of one of them."
                ),
            },
        },
        "required": ["exit_code", "stdout", "stderr"],
    },
    security_impact=SecurityImpact.HIGH,
    input_visibility={
        "intent": "always",
        "command": "always",
        "timeout": "always",
        "working_dir": "visible",
    },
    output_visibility={
        "exit_code": "always",
        "stdout": "visible",
        "stderr": "visible",
        "confined": "visible",
        "blocked": "visible",
        "granted": "visible",
        "runs": "visible",
        "earlier_runs": "visible",
        "hidden_paths": "visible",
    },
    requires_project=False,
    modifies_files=True,
)
