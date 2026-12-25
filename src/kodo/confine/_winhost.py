"""Everything the Windows confiner asks the machine, in one replaceable class.

The confiner itself only builds text and compares answers, so with another
:class:`WindowsHost` it can be tested on any system.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hashlib
import ntpath
import os
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ._process import NO_WINDOW, decode_output

__all__ = ["WXC_EXEC", "HostRun", "WindowsHost"]

#: The launcher that Microsoft publishes with MXC.
WXC_EXEC = "wxc-exec.exe"

_API_LIBRARY = "processmodel.dll"
_SEARCH_SYSTEM32 = 0x800  # LOAD_LIBRARY_SEARCH_SYSTEM32
_FIXED_DRIVE = 3  # DRIVE_FIXED
_VERSION_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
_VERSION_VALUES = ("CurrentBuild", "UBR", "EditionID", "DisplayVersion")
_MAX_HASHED = 1024 * 1024
_STALE_SECONDS = 24 * 3600


@dataclass(frozen=True)
class HostRun:
    """One finished run of a program.

    Attributes:
        exit_code (int | None): ``None`` when the time ran out.
        stdout (str): Standard output.
        stderr (str): Standard error.
        seconds (float): How long it took.
    """

    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    seconds: float = 0.0


class WindowsHost:
    """The real machine. A test replaces the methods it needs."""

    def build(self) -> int:
        """The Windows build number, or 0 on another system.

        Returns:
            int: For example 26200.
        """
        if sys.platform != "win32":
            return 0
        return sys.getwindowsversion().build

    def version_details(self) -> dict[str, str]:
        """What the registry says about this Windows, for the report.

        Returns:
            dict[str, str]: Build, update number, edition and version name.
        """
        found: dict[str, str] = {}
        if sys.platform == "win32":
            import winreg

            with (
                contextlib.suppress(OSError),
                winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _VERSION_KEY) as key,
            ):
                for name in _VERSION_VALUES:
                    with contextlib.suppress(OSError):
                        found[name] = str(winreg.QueryValueEx(key, name)[0])
        return found

    def exports(self, names: tuple[str, ...]) -> dict[str, bool]:
        """Which functions this Windows has in ``processmodel.dll``.

        Args:
            names (tuple[str, ...]): Function names.

        Returns:
            dict[str, bool]: One answer per name.
        """
        found = dict.fromkeys(names, False)
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LoadLibraryExW.restype = ctypes.c_void_p
            kernel32.LoadLibraryExW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32]
            kernel32.GetProcAddress.restype = ctypes.c_void_p
            kernel32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            library = kernel32.LoadLibraryExW(_API_LIBRARY, None, _SEARCH_SYSTEM32)
            if library:
                for name in names:
                    found[name] = bool(kernel32.GetProcAddress(library, name.encode("ascii")))
        return found

    def find_launcher(self, folder: str) -> str:
        """Look for ``wxc-exec.exe``.

        ``shutil.which`` is not used: on Windows it looks in the current
        folder first, which can be a project somebody else wrote.

        Args:
            folder (str): Where to look before the folders on ``PATH``.

        Returns:
            str: Its absolute path, or ``""``.
        """
        for place in (folder, *os.environ.get("PATH", "").split(os.pathsep)):
            candidate = os.path.join(place.strip('"'), WXC_EXEC)
            if os.path.isabs(candidate) and os.path.isfile(candidate):
                return candidate
        return ""

    def which(self, program: str) -> str:
        """The file that a program name in a command line stands for.

        Args:
            program (str): A name or a path.

        Returns:
            str: Its path, or ``""``.
        """
        return shutil.which(program) or ""

    def drives(self) -> tuple[str, ...]:
        """The roots of the fixed drives.

        Returns:
            tuple[str, ...]: For example ``("C:\\\\", "D:\\\\")``.
        """
        if sys.platform != "win32":
            return ()
        kind = ctypes.WinDLL("kernel32").GetDriveTypeW
        kind.argtypes = [ctypes.c_wchar_p]
        return tuple(root for root in os.listdrives() if kind(root) == _FIXED_DRIVE)

    def environment(self) -> dict[str, str]:
        """The environment of the server.

        Returns:
            dict[str, str]: A copy.
        """
        return dict(os.environ)

    def resolve(self, path: str) -> str:
        """The real spelling of *path*, with links followed.

        Args:
            path (str): An absolute path; it need not exist.

        Returns:
            str: The resolved path.
        """
        return ntpath.realpath(path)

    def exists(self, path: str) -> bool:
        """Whether there is anything at *path*, a dangling link included.

        Args:
            path (str): An absolute path.

        Returns:
            bool: ``False`` also when it cannot be looked at.
        """
        return os.path.lexists(path)

    def is_file(self, path: str) -> bool:
        """Whether *path* is an ordinary file.

        Args:
            path (str): An absolute path.

        Returns:
            bool: ``False`` also when it cannot be looked at.
        """
        return os.path.isfile(path)

    def fingerprint(self, path: str, *, listing: bool) -> str:
        """A text that changes when *path* is replaced or changed.

        Times are left out, because a command can set them.

        Args:
            path (str): An absolute path.
            listing (bool): For a folder: whether to look at the files
                directly inside it too.

        Returns:
            str: The fingerprint, or ``""`` when there is nothing.
        """
        try:
            info = os.lstat(path)
        except OSError:
            return ""
        parts = [str(stat.S_IFMT(info.st_mode)), str(info.st_dev), str(info.st_ino)]
        if stat.S_ISREG(info.st_mode):
            parts.append(_digest(path))
        elif listing and stat.S_ISDIR(info.st_mode):
            with contextlib.suppress(OSError):
                for name in sorted(os.listdir(path)):
                    parts += [name, _digest(os.path.join(path, name))]
        return "\n".join(parts)

    def create(self, path: str, *, folder: bool) -> tuple[str, ...]:
        """Create an empty folder or file, with the folders above it.

        Args:
            path (str): An absolute path that does not exist.
            folder (bool): Whether to create a folder.

        Returns:
            tuple[str, ...]: Everything that was created, the topmost first.
        """
        created: list[str] = []
        missing = [
            str(place) for place in (Path(path), *Path(path).parents) if not os.path.lexists(place)
        ]
        with contextlib.suppress(OSError):
            for place in reversed(missing if folder else missing[1:]):
                os.mkdir(place)
                created.append(place)
            if not folder:
                with open(path, "xb"):
                    created.append(path)
        return tuple(created)

    def remove_unused(self, paths: tuple[str, ...]) -> None:
        """Remove what :meth:`create` made, as far as it is still empty.

        Args:
            paths (tuple[str, ...]): What :meth:`create` returned.
        """
        for path in reversed(paths):
            with contextlib.suppress(OSError):
                if os.path.isdir(path):
                    os.rmdir(path)
                elif os.path.getsize(path) == 0:
                    os.unlink(path)

    def make_folder(self, parent: str, prefix: str) -> Path:
        """Create a new folder that no other run uses.

        Args:
            parent (str): Where; created when missing.
            prefix (str): The beginning of its name.

        Returns:
            Path: The folder.
        """
        os.makedirs(parent, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))

    def sweep(self, parent: str) -> None:
        """Remove folders that a server which died left behind a day ago.

        Args:
            parent (str): The folder that holds them.
        """
        with contextlib.suppress(OSError):
            for entry in os.scandir(parent):
                with contextlib.suppress(OSError):
                    if time.time() - entry.stat().st_mtime > _STALE_SECONDS:
                        shutil.rmtree(entry.path, ignore_errors=True)

    async def run(self, argv: tuple[str, ...], *, timeout: float) -> HostRun:
        """Run a program without a window and wait for it.

        Args:
            argv (tuple[str, ...]): The program and its arguments.
            timeout (float): Seconds after which it is killed.

        Returns:
            HostRun: What came out of it.

        Raises:
            OSError: It could not be started.
        """
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=NO_WINDOW,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            return HostRun(None, seconds=time.monotonic() - started)
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            process._transport.close()  # type: ignore[attr-defined]
        return HostRun(
            process.returncode, decode_output(out), decode_output(err), time.monotonic() - started
        )


def _digest(path: str) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as file:
            return f"{size} {hashlib.sha256(file.read(_MAX_HASHED)).hexdigest()}"
    except OSError:
        return "?"
