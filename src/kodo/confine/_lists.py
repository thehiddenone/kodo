"""The path lists of the confinement policy (doc/COMMAND_SCREENING.md §5.1, §5.6).

Three lists under the home folder: places a confined command may not read
(sensitive), places it may never write because their content runs later
outside any sandbox (start-up), and places the security expert may open for
writing by its own judgement (cache). Plus the protected places inside each
workspace root. All functions take the home folder as an argument, so tests
need no real one.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

__all__ = [
    "cache_folder",
    "cache_paths",
    "clip_target",
    "covers_home",
    "is_under",
    "protected_places",
    "resolve_path",
    "sensitive_paths",
    "startup_paths",
]

_MAX_TARGET_CHARS = 300

_SENSITIVE = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".config/gcloud",
    ".config/gh",
    ".azure",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".password-store",
    ".kodo/etc",
    ".kodo/dev",
    ".kodo/sessions",
    ".kodo/security_notes",
)
_SENSITIVE_DARWIN = (
    "Library/Keychains",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Firefox",
    "Library/Safari",
    "Library/Cookies",
)
_SENSITIVE_LINUX = (
    ".local/share/keyrings",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".config/microsoft-edge",
)
_SENSITIVE_WINDOWS = (
    "AppData/Roaming/Microsoft/Credentials",
    "AppData/Local/Microsoft/Credentials",
    "AppData/Roaming/Microsoft/Protect",
    "AppData/Local/Google/Chrome/User Data",
    "AppData/Local/Microsoft/Edge/User Data",
    "AppData/Local/BraveSoftware",
    "AppData/Roaming/Mozilla",
    "AppData/Roaming/gcloud",
    "AppData/Roaming/GitHub CLI",
)

_STARTUP = (
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".zlogin",
    ".zlogout",
    ".bashrc",
    ".bash_profile",
    ".bash_login",
    ".bash_logout",
    ".profile",
    ".inputrc",
    ".config/fish",
    ".gitconfig",
    ".config/git",
    "Library/LaunchAgents",
    ".config/systemd",
    ".config/autostart",
    "Documents/PowerShell",
    "Documents/WindowsPowerShell",
    "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup",
    ".kodo",
)

_CACHE = (
    ".cache",
    "Library/Caches",
    ".npm",
    ".cargo/registry",
    ".cargo/git",
    "go/pkg",
    ".gradle/caches",
    ".m2/repository",
)
# Many tools share these; each has a folder of its own inside.
_SHARED_CACHES = (".cache", "Library/Caches")
_CACHE_WINDOWS = (
    "AppData/Local/npm-cache",
    "AppData/Local/pip/Cache",
    "AppData/Local/uv",
    "AppData/Local/go-build",
)


def clip_target(text: str) -> str:
    """Cut *text* to the length a blocked-list entry may have.

    Control characters are replaced by spaces, so a path that holds a line
    break cannot forge a second line in the expert's task message.

    Args:
        text (str): Untrusted text taken from the command, its output or a log.

    Returns:
        str: At most 300 characters, one line.
    """
    clean = "".join(ch if ch.isprintable() else " " for ch in text).strip()
    return clean if len(clean) <= _MAX_TARGET_CHARS else clean[: _MAX_TARGET_CHARS - 1] + "…"


def resolve_path(path: str) -> str:
    """The real spelling of *path*, with symlinks followed.

    Args:
        path (str): An absolute path; it need not exist.

    Returns:
        str: The resolved path.
    """
    return os.path.realpath(path)


def _fold(path: str) -> str:
    # The default file systems of macOS and Windows ignore case.
    folded = os.path.normcase(path)
    return folded.casefold() if sys.platform in ("darwin", "win32") else folded


def is_under(path: str, parent: str) -> bool:
    """Whether *path* is *parent* or lies inside it. Purely lexical.

    Args:
        path (str): An absolute path.
        parent (str): An absolute path.

    Returns:
        bool: ``True`` when *path* equals or is below *parent*.
    """
    child = _fold(os.path.normpath(path))
    top = _fold(os.path.normpath(parent))
    return child == top or child.startswith(top.rstrip(os.sep) + os.sep)


def _under_home(home: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(str(home / name) for name in names)


def sensitive_paths(home: Path) -> tuple[str, ...]:
    """Paths a confined command may not read, whether or not they exist.

    Args:
        home (Path): The user's home folder.

    Returns:
        tuple[str, ...]: Absolute paths, unresolved.
    """
    extra = {
        "darwin": _SENSITIVE_DARWIN,
        "win32": _SENSITIVE_WINDOWS,
    }.get(sys.platform, _SENSITIVE_LINUX)
    return _under_home(home, _SENSITIVE + extra)


def startup_paths(home: Path, path_env: str = "") -> tuple[str, ...]:
    """Paths whose content runs later outside any sandbox: never writable.

    Args:
        home (Path): The user's home folder.
        path_env (str): The value of ``PATH``; its folders under *home* join
            the list.

    Returns:
        tuple[str, ...]: Absolute paths, unresolved.
    """
    on_path = tuple(
        entry
        for entry in path_env.split(os.pathsep)
        if entry and os.path.isabs(entry) and is_under(entry, str(home))
    )
    listed = _under_home(home, _STARTUP)
    return listed + tuple(dict.fromkeys(entry for entry in on_path if entry not in listed))


def cache_paths(home: Path) -> tuple[str, ...]:
    """Where build tools keep downloads: the expert may open these for writing.

    Args:
        home (Path): The user's home folder.

    Returns:
        tuple[str, ...]: Absolute paths, unresolved.
    """
    names = _CACHE + (_CACHE_WINDOWS if sys.platform == "win32" else ())
    return _under_home(home, names)


def cache_folder(path: str, home: Path) -> str:
    """The cache of one build tool that *path* lies in.

    ``~/.npm`` as a whole, but only ``~/.cache/uv`` of the shared ``~/.cache``.

    Args:
        path (str): An absolute path.
        home (Path): The user's home folder.

    Returns:
        str: The resolved folder, or ``""`` when *path* is in no cache or is a
        shared cache folder itself.
    """
    target = resolve_path(path)
    for listed in cache_paths(home):
        cache = resolve_path(listed)
        if not is_under(target, cache):
            continue
        if listed not in _under_home(home, _SHARED_CACHES):
            return cache
        inside = os.path.relpath(target, cache)
        return "" if inside == os.curdir else os.path.join(cache, inside.split(os.sep)[0])
    return ""


def protected_places(root: str) -> tuple[str, ...]:
    """Places inside a workspace root that a confined command may not write.

    Args:
        root (str): Absolute path of the workspace root.

    Returns:
        tuple[str, ...]: ``.kodo``, ``.git/hooks``, ``.git/config``, and two
        files that decide where git reads its settings from: ``commondir`` can
        name another folder, whose ``config`` git then uses.
    """
    git = os.path.join(root, ".git")
    return (
        os.path.join(root, ".kodo"),
        os.path.join(git, "hooks"),
        os.path.join(git, "config"),
        os.path.join(git, "commondir"),
        os.path.join(git, "config.worktree"),
    )


def covers_home(root: str, home: Path) -> bool:
    """Whether *root* is the home folder or a folder above it.

    A session with such a root gets no confinement: the root would cover the
    very places the policy protects.

    Args:
        root (str): Absolute path of a workspace root.
        home (Path): The user's home folder.

    Returns:
        bool: ``True`` when the home folder lies in *root*.
    """
    return is_under(resolve_path(str(home)), resolve_path(root))
