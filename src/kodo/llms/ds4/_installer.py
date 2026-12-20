"""Install DwarfStar (``ds4``) from source at a pinned commit.

DwarfStar publishes no binaries: its README's install is ``git clone`` and
``make``. kodo does the same without needing git — it downloads the pinned
commit's source tarball from GitHub, checks it against a pinned SHA-256,
unpacks it under ``~/.kodo/ds4/<commit>/`` and runs ``make ds4-server`` there,
plus ``make libds4quants.dylib`` in ``gguf-tools/`` (DwarfStar's own C
quantizers, which the model conversion drives through ctypes; see
:mod:`._quants`). The build needs a
C compiler and ``make`` (on macOS, the Xcode Command Line Tools; Metal shaders
are compiled by ``ds4-server`` itself at startup from ``metal/*.metal``, which
is why the server is always launched with ``--chdir`` pointing at the source
tree).

The commit is pinned (:data:`DS4_COMMIT`) because DwarfStar changes fast and
its GGUF layout checks are strict: a ds4 model file kodo builds was verified
against this commit's loader (doc/DS4_BACKEND.md §3). DwarfStar has no
releases, so the commit *is* the version the settings panel shows. Moving the
pin is a code change, like a ``llamacpp_version`` bump, and comes with the new
tarball's :data:`DS4_TARBALL_SHA256` and :data:`DS4_TARBALL_SIZE` (GitHub's
generated archives have been byte-stable since 2023; a mismatch fails the
install rather than building unverified source).

Only macOS on Apple Silicon (Metal) is supported for now; DwarfStar's CUDA and
ROCm builds need their own make targets and toolkits (doc/DS4_BACKEND.md §8).
"""

from __future__ import annotations

import asyncio
import hashlib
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
    "DS4_TARBALL_SHA256",
    "DS4_TARBALL_SIZE",
    "Ds4Install",
    "ds4_install_problem",
    "ensure_ds4_installed",
    "find_ds4_install",
    "install_ds4",
    "uninstall_ds4",
]

_log = logging.getLogger(__name__)

#: The DwarfStar commit kodo builds (antirez/ds4, 2026-12-19).
DS4_COMMIT = "dd23541a2df726dae82fbba1cbb4fb233a6e5f02"
#: SHA-256 of GitHub's ``archive/<DS4_COMMIT>.tar.gz`` (two downloads agreed, 2026-12-19).
DS4_TARBALL_SHA256 = "b16525aa9f6f7385ead55d4bb43c46d236d46313727ed7b36dedd60f4d031889"
#: Its size in bytes: GitHub streams archives without a Content-Length, so the
#: download's progress is measured against this.
DS4_TARBALL_SIZE = 16721471

_TARBALL_URL = "https://github.com/antirez/ds4/archive/{commit}.tar.gz"
_META_NAME = "ds4-meta.json"
_SERVER_BINARY = "ds4-server"
_QUANTS_LIBRARY = "libds4quants.dylib"

#: ``progress(percent, message)``: 0-99 while working, 100 once done.
ProgressFn = Callable[[int, str], None]


@dataclass(frozen=True)
class Ds4Install:
    """A built DwarfStar.

    Attributes:
        commit: The source commit it was built from.
        source_dir: The unpacked source tree (``ds4-server --chdir`` target).
        executable: The ``ds4-server`` binary.
        quants_library: ``gguf-tools/libds4quants.dylib``; builds made before
            it was part of the install lack it until the next
            :func:`install_ds4`.
    """

    commit: str
    source_dir: Path
    executable: Path
    quants_library: Path


def _root(kodo_dir: Path) -> Path:
    return kodo_dir / "ds4"


def find_ds4_install(kodo_dir: Path) -> Ds4Install | None:
    """The DwarfStar build recorded in ``~/.kodo/ds4/ds4-meta.json``, if it still exists.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        Ds4Install | None: The build, or ``None`` if none is recorded or its
        binary is gone. A build of another commit than :data:`DS4_COMMIT` is
        still returned; :func:`install_ds4` replaces it.
    """
    meta = _root(kodo_dir) / _META_NAME
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        source_dir = Path(str(data["source_dir"]))
        install = Ds4Install(
            commit=str(data["commit"]),
            source_dir=source_dir,
            executable=Path(str(data["executable"])),
            quants_library=Path(
                str(data.get("quants_library", source_dir / "gguf-tools" / _QUANTS_LIBRARY))
            ),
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


def _download(url: str, target: Path, progress: ProgressFn) -> None:
    """Fetch *url* into *target*, refusing it unless its SHA-256 is the pinned one."""
    digest = hashlib.sha256()
    done = 0
    request = urllib.request.Request(url, headers={"User-Agent": "kodo-ds4-installer"})
    with urllib.request.urlopen(request, timeout=300) as response, target.open("wb") as out:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            pct = 2 + 48 * min(done, DS4_TARBALL_SIZE) // DS4_TARBALL_SIZE
            progress(
                pct,
                f"Downloading DwarfStar source: {done / 1e6:.1f} / {DS4_TARBALL_SIZE / 1e6:.1f} MB",
            )
    progress(52, "Verifying the source tarball's SHA-256")
    actual = digest.hexdigest()
    if actual != DS4_TARBALL_SHA256:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            f"the DwarfStar source tarball failed its checksum (expected {DS4_TARBALL_SHA256}, "
            f"got {actual}); nothing was installed"
        )


def _make(cwd: Path, target: str) -> None:
    jobs = str(os.cpu_count() or 4)
    result = subprocess.run(
        ["make", "-j", jobs, target],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        tail = (result.stdout + result.stderr)[-4000:]
        raise RuntimeError(f"building DwarfStar ({target}) failed:\n{tail}")


def _write_meta(root: Path, install: Ds4Install) -> None:
    (root / _META_NAME).write_text(
        json.dumps(
            {
                "commit": install.commit,
                "source_dir": str(install.source_dir),
                "executable": str(install.executable),
                "quants_library": str(install.quants_library),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _build_quants(install: Ds4Install, progress: ProgressFn) -> None:
    progress(90, "Building DwarfStar's quantizer library (gguf-tools)")
    _make(install.source_dir / "gguf-tools", _QUANTS_LIBRARY)
    if not install.quants_library.is_file():
        raise RuntimeError(f"the DwarfStar build produced no {_QUANTS_LIBRARY}")


def _build_sync(kodo_dir: Path, progress: ProgressFn) -> Ds4Install:
    problem = ds4_install_problem()
    if problem:
        raise RuntimeError(problem)
    root = _root(kodo_dir)
    root.mkdir(parents=True, exist_ok=True)
    source_dir = root / DS4_COMMIT[:12]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        tarball = Path(tmp) / "ds4.tar.gz"
        progress(0, f"Downloading DwarfStar {DS4_COMMIT[:12]}")
        _download(_TARBALL_URL.format(commit=DS4_COMMIT), tarball, progress)
        progress(55, "Unpacking the DwarfStar source")
        unpack = Path(tmp) / "src"
        with tarfile.open(tarball) as archive:
            archive.extractall(unpack, filter="data")
        tops = [p for p in unpack.iterdir() if p.is_dir()]
        if len(tops) != 1:
            raise RuntimeError("unexpected DwarfStar source archive layout")
        shutil.rmtree(source_dir, ignore_errors=True)
        tops[0].replace(source_dir)
    progress(60, "Building DwarfStar (make ds4-server); this takes about a minute")
    _make(source_dir, _SERVER_BINARY)
    executable = source_dir / _SERVER_BINARY
    if not executable.is_file():
        raise RuntimeError("the DwarfStar build produced no ds4-server")
    install = Ds4Install(
        commit=DS4_COMMIT,
        source_dir=source_dir,
        executable=executable,
        quants_library=source_dir / "gguf-tools" / _QUANTS_LIBRARY,
    )
    _build_quants(install, progress)
    progress(98, "Recording the install")
    _write_meta(root, install)
    for other in root.iterdir():
        if other.is_dir() and other != source_dir:
            shutil.rmtree(other, ignore_errors=True)
    return install


_build_lock = threading.Lock()


def install_ds4(kodo_dir: Path, progress: ProgressFn | None = None) -> Ds4Install:
    """Build DwarfStar at :data:`DS4_COMMIT` unless that build is already installed.

    Blocking; serialized with every other install or uninstall in this
    process, so the settings panel's install and a model install that needs
    DwarfStar never build at the same time. A build of an older pin is
    replaced. A pinned build from before the quantizer library was part of
    the install gets just the library built.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        progress (ProgressFn | None): ``(percent, message)`` reports; the
            last one is ``100``.

    Returns:
        Ds4Install: The pinned build.

    Raises:
        RuntimeError: If this machine can't build DwarfStar, the tarball fails
            its checksum, or the download or build failed.
        OSError: If the files can't be written.
    """
    report = progress if progress is not None else (lambda _pct, msg: _log.info("%s", msg))
    with _build_lock:
        install = find_ds4_install(kodo_dir)
        if install is None or install.commit != DS4_COMMIT:
            install = _build_sync(kodo_dir, report)
        elif not install.quants_library.is_file():
            _build_quants(install, report)
            _write_meta(_root(kodo_dir), install)
        report(100, f"DwarfStar {DS4_COMMIT[:12]} is installed")
        return install


async def ensure_ds4_installed(kodo_dir: Path, progress: ProgressFn | None = None) -> Ds4Install:
    """:func:`install_ds4` off the event loop.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        progress (ProgressFn | None): ``(percent, message)`` reports.

    Returns:
        Ds4Install: The pinned build.
    """
    return await asyncio.to_thread(install_ds4, kodo_dir, progress)


def uninstall_ds4(kodo_dir: Path) -> None:
    """Delete every DwarfStar build (``~/.kodo/ds4``). Models built for it stay.

    Waits for an install in progress to finish first. The caller stops a
    running ``ds4-server`` beforehand.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Raises:
        OSError: If the directory can't be removed.
    """
    with _build_lock:
        root = _root(kodo_dir)
        if root.exists():
            shutil.rmtree(root)
