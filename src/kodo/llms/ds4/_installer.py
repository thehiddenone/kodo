"""Install DwarfStar (``ds4``) from source at a pinned commit.

DwarfStar publishes no binaries: its README's install is ``git clone`` and
``make``. kodo does the same without needing git — it downloads the pinned
commit's source tarball from GitHub, unpacks it under
``~/.kodo/ds4/<commit>/`` and runs ``make ds4-server`` there. The build needs a
C compiler and ``make`` (on macOS, the Xcode Command Line Tools; Metal shaders
are compiled by ``ds4-server`` itself at startup from ``metal/*.metal``, which
is why the server is always launched with ``--chdir`` pointing at the source
tree).

The commit is pinned (:data:`DS4_COMMIT`) because DwarfStar changes fast and
its GGUF layout checks are strict: a ds4 model file kodo builds was verified
against this commit's loader (doc/DS4_BACKEND.md §3). Moving the pin is a code
change, like a ``llamacpp_version`` bump.

Only macOS on Apple Silicon (Metal) is supported for now; DwarfStar's CUDA and
ROCm builds need their own make targets and toolkits (doc/DS4_BACKEND.md §8).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "DS4_COMMIT",
    "Ds4Install",
    "ds4_install_problem",
    "ensure_ds4_installed",
    "find_ds4_install",
]

_log = logging.getLogger(__name__)

#: The DwarfStar commit kodo builds (antirez/ds4, 2026-12-19).
DS4_COMMIT = "dd23541a2df726dae82fbba1cbb4fb233a6e5f02"

_TARBALL_URL = "https://github.com/antirez/ds4/archive/{commit}.tar.gz"
_META_NAME = "ds4-meta.json"
_SERVER_BINARY = "ds4-server"


@dataclass(frozen=True)
class Ds4Install:
    """A built DwarfStar.

    Attributes:
        commit: The source commit it was built from.
        source_dir: The unpacked source tree (``ds4-server --chdir`` target).
        executable: The ``ds4-server`` binary.
    """

    commit: str
    source_dir: Path
    executable: Path


def _root(kodo_dir: Path) -> Path:
    return kodo_dir / "ds4"


def find_ds4_install(kodo_dir: Path) -> Ds4Install | None:
    """The DwarfStar build recorded in ``~/.kodo/ds4/ds4-meta.json``, if it still exists.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        Ds4Install | None: The build, or ``None`` if none is recorded or its
        binary is gone. A build of another commit than :data:`DS4_COMMIT` is
        still returned; :func:`ensure_ds4_installed` replaces it.
    """
    meta = _root(kodo_dir) / _META_NAME
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        install = Ds4Install(
            commit=str(data["commit"]),
            source_dir=Path(str(data["source_dir"])),
            executable=Path(str(data["executable"])),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return install if install.executable.is_file() else None


def ds4_install_problem() -> str:
    """Why DwarfStar can't be built on this machine, or ``""`` if it can.

    Returns:
        str: A user-facing reason, or ``""``.
    """
    if sys.platform != "darwin" or platform.machine() != "arm64":
        return "DwarfStar is only supported on Apple Silicon Macs in kodo for now"
    if shutil.which("make") is None or shutil.which("cc") is None:
        return (
            "building DwarfStar needs the Xcode Command Line Tools (run `xcode-select --install`)"
        )
    return ""


def _download(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "kodo-ds4-installer"})
    with urllib.request.urlopen(request, timeout=300) as response, target.open("wb") as out:
        shutil.copyfileobj(response, out, 1 << 20)


def _build_sync(kodo_dir: Path, log: Callable[[str], None]) -> Ds4Install:
    problem = ds4_install_problem()
    if problem:
        raise RuntimeError(problem)
    root = _root(kodo_dir)
    root.mkdir(parents=True, exist_ok=True)
    source_dir = root / DS4_COMMIT[:12]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        tarball = Path(tmp) / "ds4.tar.gz"
        log(f"Downloading DwarfStar {DS4_COMMIT[:12]}")
        _download(_TARBALL_URL.format(commit=DS4_COMMIT), tarball)
        unpack = Path(tmp) / "src"
        with tarfile.open(tarball) as archive:
            archive.extractall(unpack, filter="data")
        tops = [p for p in unpack.iterdir() if p.is_dir()]
        if len(tops) != 1:
            raise RuntimeError("unexpected DwarfStar source archive layout")
        shutil.rmtree(source_dir, ignore_errors=True)
        tops[0].replace(source_dir)
    log("Building DwarfStar (make ds4-server)")
    jobs = str(os.cpu_count() or 4)
    result = subprocess.run(
        ["make", "-j", jobs, _SERVER_BINARY],
        cwd=source_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        tail = (result.stdout + result.stderr)[-4000:]
        raise RuntimeError(f"building DwarfStar failed:\n{tail}")
    executable = source_dir / _SERVER_BINARY
    if not executable.is_file():
        raise RuntimeError("the DwarfStar build produced no ds4-server")
    install = Ds4Install(commit=DS4_COMMIT, source_dir=source_dir, executable=executable)
    meta = root / _META_NAME
    meta.write_text(
        json.dumps(
            {
                "commit": install.commit,
                "source_dir": str(install.source_dir),
                "executable": str(install.executable),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    for other in root.iterdir():
        if other.is_dir() and other != source_dir:
            shutil.rmtree(other, ignore_errors=True)
    log(f"DwarfStar {DS4_COMMIT[:12]} is installed")
    return install


_build_lock = threading.Lock()


def _ensure_sync(kodo_dir: Path, log: Callable[[str], None]) -> Ds4Install:
    with _build_lock:
        install = find_ds4_install(kodo_dir)
        if install is not None and install.commit == DS4_COMMIT:
            return install
        return _build_sync(kodo_dir, log)


async def ensure_ds4_installed(
    kodo_dir: Path, log: Callable[[str], None] | None = None
) -> Ds4Install:
    """Build DwarfStar at :data:`DS4_COMMIT` unless that build is already installed.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        log (Callable[[str], None] | None): Progress lines for the user.

    Returns:
        Ds4Install: The pinned build.

    Raises:
        RuntimeError: If this machine can't build DwarfStar, or the download
            or build failed.
    """
    return await asyncio.to_thread(_ensure_sync, kodo_dir, log if log is not None else _log.info)
