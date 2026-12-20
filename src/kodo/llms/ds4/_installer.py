"""Install DwarfStar (``ds4``) from source, one build per pinned commit.

DwarfStar publishes no binaries: its README's install is ``git clone`` and
``make``. kodo does the same without needing git — it downloads a pinned
commit's source tarball from GitHub, checks it against a pinned SHA-256,
unpacks it under ``~/.kodo/ds4/<commit[:12]>/`` and runs ``make ds4-server``
there. The build needs a C compiler and ``make`` (on macOS, the Xcode Command
Line Tools; Metal shaders are compiled by ``ds4-server`` itself at startup from
``metal/*.metal``, which is why the server is always launched with ``--chdir``
pointing at the source tree).

The commits are pinned (:mod:`._build`) because DwarfStar changes fast and its
GGUF layout checks are strict: the model files kodo ships were checked against
their build's loader (doc/DS4_BACKEND.md §3). Most models run on the ``main``
build; a model only another DwarfStar branch loads (Amazon Ergo) names its own
build in its spec, and the builds live side by side (D33). Installing DwarfStar
— from the settings panel or because a model needs it — always installs every
pinned build (:func:`install_ds4_builds`, D43), so "DwarfStar" is one thing to
the user: installed means every pinned commit is built.

On disk, each build directory holds its own record (``kodo-ds4-build.json``:
branch and commit) once ``make`` has succeeded, so a half-built directory is
never mistaken for an install. Before D33 there was one build and one record,
``~/.kodo/ds4/ds4-meta.json``; it is still read (as the ``main`` build), so an
existing install is not rebuilt, and the main build keeps writing it, so an
older kodo still finds that build. A build deletes only directories whose
commit kodo no longer pins, never another pinned build.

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

from ._build import DS4_BUILDS, DS4_MAIN_BUILD, Ds4Build

__all__ = [
    "Ds4Install",
    "ds4_install_problem",
    "ensure_ds4_installed",
    "find_ds4_install",
    "find_ds4_installs",
    "install_ds4",
    "install_ds4_builds",
    "uninstall_ds4",
]

_log = logging.getLogger(__name__)

_TARBALL_URL = "https://github.com/antirez/ds4/archive/{commit}.tar.gz"
#: The one record before D33, at ``~/.kodo/ds4/``: always the main build.
_LEGACY_META_NAME = "ds4-meta.json"
#: Each build's own record, inside its directory.
_BUILD_META_NAME = "kodo-ds4-build.json"
_SERVER_BINARY = "ds4-server"

#: ``progress(percent, message)``: 0-99 while working, 100 once done.
ProgressFn = Callable[[int, str], None]


@dataclass(frozen=True)
class Ds4Install:
    """A built DwarfStar.

    Attributes:
        commit: The source commit it was built from.
        source_dir: The unpacked source tree (``ds4-server --chdir`` target).
        executable: The ``ds4-server`` binary.
        branch: The DwarfStar branch it was built for (``"main"`` for every
            build recorded before D33).
    """

    commit: str
    source_dir: Path
    executable: Path
    branch: str = DS4_MAIN_BUILD.branch


def _root(kodo_dir: Path) -> Path:
    return kodo_dir / "ds4"


def _read_build_record(source_dir: Path) -> Ds4Install | None:
    """The build recorded inside *source_dir*, if its binary is still there."""
    try:
        data = json.loads((source_dir / _BUILD_META_NAME).read_text(encoding="utf-8"))
        install = Ds4Install(
            commit=str(data["commit"]),
            source_dir=source_dir,
            executable=source_dir / _SERVER_BINARY,
            branch=str(data["branch"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return install if install.executable.is_file() else None


def _read_legacy_record(root: Path) -> Ds4Install | None:
    """The pre-D33 ``ds4-meta.json`` build (always ``main``), if its binary is still there."""
    try:
        data = json.loads((root / _LEGACY_META_NAME).read_text(encoding="utf-8"))
        install = Ds4Install(
            commit=str(data["commit"]),
            source_dir=Path(str(data["source_dir"])),
            executable=Path(str(data["executable"])),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return install if install.executable.is_file() else None


def find_ds4_installs(kodo_dir: Path) -> tuple[Ds4Install, ...]:
    """Every DwarfStar build recorded under ``~/.kodo/ds4`` whose binary still exists.

    Pinned or not: a build of a commit kodo no longer pins is listed too (the
    next build deletes it). The pre-D33 ``ds4-meta.json`` record counts as a
    ``main`` build.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        tuple[Ds4Install, ...]: The builds, ``main`` first, then by branch.
    """
    root = _root(kodo_dir)
    found: dict[Path, Ds4Install] = {}
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        children = []
    for child in children:
        install = _read_build_record(child)
        if install is not None:
            found[child.resolve()] = install
    legacy = _read_legacy_record(root)
    if legacy is not None:
        found.setdefault(legacy.source_dir.resolve(), legacy)
    return tuple(
        sorted(
            found.values(), key=lambda i: (i.branch != DS4_MAIN_BUILD.branch, i.branch, i.commit)
        )
    )


def find_ds4_install(kodo_dir: Path, build: Ds4Build = DS4_MAIN_BUILD) -> Ds4Install | None:
    """The installed DwarfStar build for *build*'s branch, if any.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        build (Ds4Build): Which build (default: the main one).

    Returns:
        Ds4Install | None: The build of *build*'s commit if it is installed,
        else a build of the same branch at another commit (out of date;
        :func:`install_ds4` replaces it), else ``None``.
    """
    same_branch = [i for i in find_ds4_installs(kodo_dir) if i.branch == build.branch]
    for install in same_branch:
        if install.commit == build.commit:
            return install
    return same_branch[0] if same_branch else None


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


def _download(build: Ds4Build, target: Path, progress: ProgressFn) -> None:
    """Fetch *build*'s tarball into *target*, refusing it unless its SHA-256 is the pinned one."""
    digest = hashlib.sha256()
    done = 0
    size = build.tarball_size
    url = _TARBALL_URL.format(commit=build.commit)
    request = urllib.request.Request(url, headers={"User-Agent": "kodo-ds4-installer"})
    with urllib.request.urlopen(request, timeout=300) as response, target.open("wb") as out:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            pct = 2 + 48 * min(done, size) // size
            progress(
                pct,
                f"Downloading {build.label} source: {done / 1e6:.1f} / {size / 1e6:.1f} MB",
            )
    progress(52, "Verifying the source tarball's SHA-256")
    actual = digest.hexdigest()
    if actual != build.tarball_sha256:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            f"the {build.label} source tarball failed its checksum (expected "
            f"{build.tarball_sha256}, got {actual}); nothing was installed"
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


def _write_records(root: Path, install: Ds4Install) -> None:
    """Record *install* in its directory, and the main build also in ``ds4-meta.json``.

    The legacy file is what kodo before D33 reads; keeping it for the main
    build means a downgraded kodo finds its build instead of rebuilding.
    """
    (install.source_dir / _BUILD_META_NAME).write_text(
        json.dumps({"branch": install.branch, "commit": install.commit}, indent=2),
        encoding="utf-8",
    )
    if install.branch == DS4_MAIN_BUILD.branch:
        (root / _LEGACY_META_NAME).write_text(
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


def _prune(root: Path, keep: frozenset[Ds4Build]) -> None:
    """Delete every build directory whose commit kodo no longer pins.

    Pinned builds (:data:`DS4_BUILDS`) and those in *keep* survive. A pre-D33
    ``ds4-meta.json`` that records a deleted build is deleted with it.
    Called with the build lock held, so no other build's temporary
    directory is in use.
    """
    pinned = {b.short_commit for b in DS4_BUILDS} | {b.short_commit for b in keep}
    for child in root.iterdir():
        if child.is_dir() and child.name not in pinned:
            shutil.rmtree(child, ignore_errors=True)
    legacy = _read_legacy_record(root)
    legacy_file = root / _LEGACY_META_NAME
    if legacy_file.exists() and (legacy is None or legacy.commit[:12] not in pinned):
        legacy_file.unlink(missing_ok=True)


def _build_sync(
    kodo_dir: Path, build: Ds4Build, progress: ProgressFn, keep: frozenset[Ds4Build]
) -> Ds4Install:
    problem = ds4_install_problem()
    if problem:
        raise RuntimeError(problem)
    root = _root(kodo_dir)
    root.mkdir(parents=True, exist_ok=True)
    source_dir = root / build.short_commit
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        tarball = Path(tmp) / "ds4.tar.gz"
        progress(0, f"Downloading {build.label}")
        _download(build, tarball, progress)
        progress(55, f"Unpacking the {build.label} source")
        unpack = Path(tmp) / "src"
        with tarfile.open(tarball) as archive:
            archive.extractall(unpack, filter="data")
        tops = [p for p in unpack.iterdir() if p.is_dir()]
        if len(tops) != 1:
            raise RuntimeError("unexpected DwarfStar source archive layout")
        shutil.rmtree(source_dir, ignore_errors=True)
        tops[0].replace(source_dir)
    progress(60, f"Building {build.label} (make ds4-server); this takes about a minute")
    _make(source_dir, _SERVER_BINARY)
    executable = source_dir / _SERVER_BINARY
    if not executable.is_file():
        raise RuntimeError("the DwarfStar build produced no ds4-server")
    install = Ds4Install(
        commit=build.commit, source_dir=source_dir, executable=executable, branch=build.branch
    )
    progress(98, "Recording the install")
    _write_records(root, install)
    _prune(root, keep | {build})
    return install


#: One lock for every build and uninstall in this process, whatever the
#: commit: builds share ``~/.kodo/ds4`` (the temporary download directory, the
#: legacy record and the prune), so two builds never run at once.
_build_lock = threading.Lock()


def install_ds4(
    kodo_dir: Path, progress: ProgressFn | None = None, build: Ds4Build = DS4_MAIN_BUILD
) -> Ds4Install:
    """Build *build* unless it is already installed.

    Blocking; serialized with every other install or uninstall in this
    process, so the settings panel's install and a model install that needs
    DwarfStar never build at the same time. A build of the same branch at an
    older pin is replaced; other pinned builds are never touched.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        progress (ProgressFn | None): ``(percent, message)`` reports; the
            last one is ``100``.
        build (Ds4Build): Which build (default: the main one).

    Returns:
        Ds4Install: The pinned build.

    Raises:
        RuntimeError: If this machine can't build DwarfStar, the tarball fails
            its checksum, or the download or build failed.
        OSError: If the files can't be written.
    """
    report = progress if progress is not None else (lambda _pct, msg: _log.info("%s", msg))
    return _install_one(kodo_dir, build, report, frozenset({build}))


def _install_one(
    kodo_dir: Path, build: Ds4Build, report: ProgressFn, keep: frozenset[Ds4Build]
) -> Ds4Install:
    """:func:`install_ds4`, also keeping the builds in *keep* when pruning."""
    with _build_lock:
        install = find_ds4_install(kodo_dir, build)
        if install is None or install.commit != build.commit:
            install = _build_sync(kodo_dir, build, report, keep)
        report(100, f"{build.label} is installed")
        return install


def install_ds4_builds(
    kodo_dir: Path,
    progress: ProgressFn | None = None,
    builds: tuple[Ds4Build, ...] = DS4_BUILDS,
) -> tuple[Ds4Install, ...]:
    """Bring every pinned DwarfStar build up to its pin (D43): what "install DwarfStar" means.

    Builds each of *builds* that isn't installed at its pinned commit, in
    order, as :func:`install_ds4` does (each tarball checked against its
    pinned SHA-256); none of *builds* is pruned by another's install. The
    reports form one run whose percentages span every build that needs
    work, so only the last one's ``100`` ends it; with nothing to do there
    is a single ``100``.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        progress (ProgressFn | None): ``(percent, message)`` reports; the
            last one is ``100``.
        builds (tuple[Ds4Build, ...]): The builds (default: every pinned one,
            :data:`DS4_BUILDS`).

    Returns:
        tuple[Ds4Install, ...]: One install per build, in *builds*' order.

    Raises:
        RuntimeError: If this machine can't build DwarfStar, a tarball fails
            its checksum, or a download or build failed. Builds finished
            before the failure stay installed.
        OSError: If the files can't be written.
    """
    report = progress if progress is not None else (lambda _pct, msg: _log.info("%s", msg))
    todo = [b for b in builds if not _is_current(kodo_dir, b)]
    count = len(todo)
    for index, build in enumerate(todo):

        def scaled(pct: int, msg: str, index: int = index) -> None:
            if pct >= 100 and index < count - 1:
                pct = 99  # only the last build's 100 ends the run
            report((index * 100 + max(0, min(pct, 100))) // count, msg)

        _install_one(kodo_dir, build, scaled, frozenset(builds))
    installs: list[Ds4Install] = []
    for build in builds:
        install = find_ds4_install(kodo_dir, build)
        if install is None or install.commit != build.commit:
            raise RuntimeError(f"{build.label} is not installed")  # removed meanwhile
        installs.append(install)
    if not todo:
        names = " and ".join(b.label for b in builds)
        report(100, f"{names} {'is' if len(builds) == 1 else 'are'} installed")
    return tuple(installs)


def _is_current(kodo_dir: Path, build: Ds4Build) -> bool:
    install = find_ds4_install(kodo_dir, build)
    return install is not None and install.commit == build.commit


async def ensure_ds4_installed(
    kodo_dir: Path, progress: ProgressFn | None = None
) -> tuple[Ds4Install, ...]:
    """:func:`install_ds4_builds` off the event loop: every pinned build, up to date.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        progress (ProgressFn | None): ``(percent, message)`` reports.

    Returns:
        tuple[Ds4Install, ...]: One install per pinned build, main first.
    """
    return await asyncio.to_thread(install_ds4_builds, kodo_dir, progress)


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
