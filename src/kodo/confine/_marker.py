"""Finding the processes of one run by their sandbox (macOS).

A process that started a new session and whose parent is gone belongs to no
process tree any more. Most such processes are recognised by a variable in
their environment. macOS does not show the environment of its own programs,
``/bin/sh`` and ``/bin/sleep`` among them, but it answers what the sandbox of
a process permits. So each run may write to a small folder that no other run
may write to, and a process that has this permission belongs to the run.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import psutil  # type: ignore[import-untyped]

__all__ = ["SandboxMarker", "end_stale_runs"]

_log = logging.getLogger(__name__)

_USER_DIR = 65536  # _CS_DARWIN_USER_DIR in <unistd.h>
_PATH_FILTER = 1 | 0x40000000  # SANDBOX_FILTER_PATH | SANDBOX_CHECK_NO_REPORT


_PREFIX = "kodo-run-"
_OWNER = "owner"
_CLOCK_MARGIN = 2.0
# A folder without an owner may be one that a server is creating right now.
_NO_OWNER_SECONDS = 24 * 3600
_KILL_ROUNDS = 40
_KILL_PAUSE = 0.05


class SandboxMarker:
    """Two private folders: the run may write to the first, not to the second.

    The second one is the control. Where it is writable too, the first proves
    nothing, and no process counts as a member.
    """

    __folder: str

    def __init__(self, folder: str = "") -> None:
        """Create the folders. Where that fails, :attr:`path` is empty.

        Args:
            folder (str): The marker folder of an earlier run, to take over
                instead of creating one.
        """
        self.__folder = folder
        if folder or sys.platform != "darwin":
            return
        try:
            self.__folder = tempfile.mkdtemp(prefix=_PREFIX, dir=_parent())
            owner = f"{os.getpid()} {psutil.Process().create_time()}"
            Path(self.__folder, _OWNER).write_text(owner, encoding="ascii")
            os.mkdir(self.path)
            os.mkdir(self.__control)
        except (OSError, ValueError):
            _log.warning("confined run: no marker folder could be created", exc_info=True)

    @property
    def path(self) -> str:
        """The folder to add to the run's writable folders, or ``""``."""
        return os.path.join(self.__folder, "run") if self.__folder else ""

    @property
    def __control(self) -> str:
        return os.path.join(self.__folder, "control")

    def holds(self, pid: int) -> bool:
        """Whether the process *pid* runs in the sandbox of this run.

        Args:
            pid (int): A process of the same user.

        Returns:
            bool: ``False`` also when the system does not answer.
        """
        if not self.__folder:
            return False
        try:
            check = ctypes.CDLL(None).sandbox_check
        except (OSError, AttributeError):
            return False
        check.restype = ctypes.c_int
        # The path is a variadic argument, which Apple silicon passes in
        # another way than a fixed one. ctypes needs the fixed ones named.
        check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]

        def may_write(path: str) -> bool:
            name = ctypes.c_char_p(os.fsencode(path))
            return bool(check(pid, b"file-write-data", _PATH_FILTER, name) == 0)

        confined = check(pid, None, 0) == 1
        return confined and may_write(self.path) and not may_write(self.__control)

    def remove(self) -> None:
        """Delete the folders."""
        if self.__folder:
            with contextlib.suppress(OSError):
                shutil.rmtree(self.__folder)
            self.__folder = ""


def end_stale_runs() -> None:
    """Kill the commands, and remove the folders, of servers that died.

    A server that is killed cannot end its confined commands. Folders of a
    server that still runs are left alone.
    """
    if sys.platform != "darwin":
        return
    for folder in Path(_parent()).glob(f"{_PREFIX}*"):
        with contextlib.suppress(OSError):
            if _is_stale(folder):
                marker = SandboxMarker(str(folder))
                _kill_members(marker)
                marker.remove()


def _parent() -> str:
    # The user's temp and cache folders lie next to this one, but any confined
    # command may write there.
    if sys.platform != "darwin":
        return ""
    return os.path.realpath(os.confstr(_USER_DIR) or "")


def _is_stale(folder: Path) -> bool:
    try:
        pid, started = (folder / _OWNER).read_text(encoding="ascii").split()
        owner = psutil.Process(int(pid))
        # Another process can have the number of the dead one by now.
        return bool(abs(owner.create_time() - float(started)) > _CLOCK_MARGIN)
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False
    except (OSError, ValueError):
        return time.time() - folder.stat().st_mtime > _NO_OWNER_SECONDS


def _kill_members(marker: SandboxMarker) -> None:
    for _ in range(_KILL_ROUNDS):
        members = [process for process in psutil.process_iter() if marker.holds(process.pid)]
        if not members:
            return
        for member in members:
            with contextlib.suppress(psutil.Error):
                member.kill()
        time.sleep(_KILL_PAUSE)
    _log.warning("confined run: a command of a server that died could not be killed")
