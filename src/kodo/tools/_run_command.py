"""``run_command`` tool — runs a shell command inside the project root."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from pathlib import Path

import psutil  # type: ignore[import-untyped]

from ._context import ToolContext
from ._screening import ScreeningFlow
from ._screening_text import with_note
from ._tool import Tool

__all__ = ["RunCommandTool", "resolve_command_run"]

_log = logging.getLogger(__name__)

_POSIX = os.name == "posix"
# After killing a timed-out command we still drain its pipes, but a wedged
# grandchild could keep them open forever. Bound the drain so the engine
# worker is always released even in the pathological case.
_DRAIN_TIMEOUT = 5.0


def resolve_command_run(ctx: ToolContext, tool_input: dict[str, object]) -> tuple[Path, float]:
    """Where a ``run_command`` call runs, and for how long at most.

    Args:
        ctx (ToolContext): The run's context.
        tool_input (dict[str, object]): The call's parsed input.

    Returns:
        tuple[Path, float]: The working directory and the timeout in seconds.

    Raises:
        ValueError: ``timeout`` is missing or not a positive number.
        PermissionError: ``working_dir`` is a place the run may not use.
    """
    timeout = _resolve_timeout(tool_input.get("timeout"))
    working_dir = tool_input.get("working_dir")
    # `command_cwd`, not `resolver.default_cwd`: with no workspace
    # bound the latter raises and would kill the runtime worker
    # outright, even though `run_command` is `requires_project=False`
    # and the security layer has already judged (and the user
    # allowed) the call. The fallback is the session's private
    # scratch directory — see `ToolContext.command_cwd`.
    cwd = ctx.resolver.resolve(str(working_dir)) if working_dir else ctx.command_cwd
    return cwd, timeout


def _resolve_timeout(raw: object) -> float:
    """Validate the mandatory ``timeout`` (seconds) parameter."""
    if raw is None:
        raise ValueError("run_command requires a 'timeout' (seconds).")
    try:
        timeout = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(
            f"run_command 'timeout' must be a number of seconds, got {raw!r}."
        ) from None
    if timeout <= 0:
        raise ValueError("run_command 'timeout' must be greater than 0 seconds.")
    return timeout


class RunCommandTool(Tool):
    """Run a shell command and return its exit code, stdout, and stderr.

    The dispatcher's gate has judged the command. When it left a
    :attr:`~kodo.tools.ToolContext.screening_plan`, the command runs as the plan
    says, usually in the sandbox (doc/COMMAND_SCREENING.md §3).
    """

    async def handle(self, tool_input: dict[str, object]) -> str:
        ctx = self.context
        command = str(tool_input.get("command", ""))
        try:
            cwd, timeout = resolve_command_run(ctx, tool_input)
        except (PermissionError, ValueError) as exc:
            return json.dumps({"error": str(exc)})

        _log.info(
            "run_command from %s: %s (cwd=%s, timeout=%ss)",
            ctx.agent_name,
            command[:120],
            cwd,
            timeout,
        )
        plan = ctx.screening_plan
        if plan is not None:
            return await ScreeningFlow(ctx, plan).run(lambda: self.__run(command, cwd, timeout))
        return json.dumps(await self.__run(command, cwd, timeout))

    async def __run(self, command: str, cwd: Path, timeout: float) -> dict[str, object]:
        """Run the command once, without a sandbox, and return its output fields."""
        # stdin is closed (DEVNULL) so a command that reads interactive input
        # gets immediate EOF instead of blocking forever on the server's stdin.
        # On POSIX the command runs in its OWN process group/session
        # (start_new_session) so a timeout can kill the whole tree — not just
        # the wrapping shell — which is what prevents a backgrounded grandchild
        # from holding the output pipes open and wedging the drain forever.
        process = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=_POSIX,
        )
        try:
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            except TimeoutError:
                stdout, stderr = await self.__kill(process)
                note = f"Command timed out after {timeout:g}s and was killed."
                return {
                    "exit_code": None,
                    "stdout": stdout.decode("utf-8", errors="replace"),
                    "stderr": with_note(note, stderr.decode("utf-8", errors="replace")),
                }
            except asyncio.CancelledError:
                # The user stopped the session: nothing the command started
                # may go on.
                self.__kill_tree(process)
                raise
            return {
                "exit_code": process.returncode,
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"),
            }
        finally:
            self.__close_transport(process)

    @classmethod
    async def __kill(cls, process: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
        """Kill a timed-out process tree and drain whatever output it produced.

        The drain is bounded by ``_DRAIN_TIMEOUT``: if a surviving child keeps
        the pipes open, we give up draining and return empty output rather than
        blocking the single engine worker forever (the bug this guards against).
        """
        cls.__terminate(process)
        try:
            return await asyncio.wait_for(process.communicate(), timeout=_DRAIN_TIMEOUT)
        except (TimeoutError, Exception):  # noqa: BLE001 — best-effort drain
            return b"", b""

    @staticmethod
    def __close_transport(process: asyncio.subprocess.Process) -> None:
        """Explicitly close the process's transport once fully drained.

        ``asyncio.subprocess.Process`` otherwise only closes its transport
        from a ``__del__`` finalizer. On Windows' ProactorEventLoop, that
        finalizer can run after a short-lived event loop (e.g. a test's) has
        already closed, turning a harmless cleanup into an unraisable
        "Event loop is closed" exception. Closing here, while the loop is
        still open, makes cleanup deterministic instead.
        """
        transport = process._transport  # type: ignore[attr-defined]
        transport.close()

    @staticmethod
    def __terminate(process: asyncio.subprocess.Process) -> None:
        """Hard-kill the command. On POSIX this kills the whole process group
        (set up via ``start_new_session``) so grandchildren die too; elsewhere
        it kills the spawned process directly."""
        try:
            if sys.platform != "win32":
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            else:
                process.kill()
        except (ProcessLookupError, PermissionError):
            pass

    @classmethod
    def __kill_tree(cls, process: asyncio.subprocess.Process) -> None:
        """Kill the command and every process it started, also one that left the
        process group."""
        children: list[psutil.Process] = []
        with contextlib.suppress(psutil.Error):
            # Looked up first: once the shell is gone, its children have
            # another parent.
            children = psutil.Process(process.pid).children(recursive=True)
        cls.__terminate(process)
        for child in children:
            with contextlib.suppress(psutil.Error):
                child.kill()
