"""The path lists of the confinement policy (doc/COMMAND_SCREENING.md §5.1, §5.6).

Three lists under the home folder: places a confined command may not read
(sensitive), places it may never write because their content runs later
outside any sandbox (start-up), and places the security expert may open for
writing by its own judgement (cache). Plus the protected places inside each
workspace root. All functions take the home folder as an argument, so tests
need no real one. Where Windows and the other systems differ, ``platform``
says whose rules apply, so the Windows policy can be tested on any host.
"""

from __future__ import annotations

import ntpath
import posixpath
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


def resolve_path(path: str, platform: str = sys.platform) -> str:
    """The real spelling of *path*, with symlinks followed.

    Args:
        path (str): An absolute path; it need not exist.
        platform (str): Whose path rules apply. With those of another system
            the path is only normalized.

    Returns:
        str: The resolved path.
    """
    return ntpath.realpath(path) if platform == "win32" else posixpath.realpath(path)


def _fold(path: str, platform: str) -> str:
    # The default file systems of macOS and Windows ignore case.
    folded = ntpath.normcase(path) if platform == "win32" else path
    return folded.casefold() if platform in ("darwin", "win32") else folded


def is_under(path: str, parent: str, platform: str = sys.platform) -> bool:
    """Whether *path* is *parent* or lies inside it. Purely lexical.

    Args:
        path (str): An absolute path.
        parent (str): An absolute path.
        platform (str): Whose path rules apply.

    Returns:
        bool: ``True`` when *path* equals or is below *parent*.
    """
    normalize = ntpath.normpath if platform == "win32" else posixpath.normpath
    separator = "\\" if platform == "win32" else "/"
    child = _fold(normalize(path), platform)
    top = _fold(normalize(parent), platform)
    return child == top or child.startswith(top.rstrip(separator) + separator)


def _join(platform: str, folder: str, name: str) -> str:
    if platform == "win32":
        return ntpath.join(folder, name.replace("/", "\\"))
    return posixpath.join(folder, name)


def _under_home(home: Path, names: tuple[str, ...], platform: str) -> tuple[str, ...]:
    return tuple(_join(platform, str(home), name) for name in names)


def sensitive_paths(home: Path, platform: str = sys.platform) -> tuple[str, ...]:
    """Paths a confined command may not read, whether or not they exist.

    Args:
        home (Path): The user's home folder.
        platform (str): The system whose list is wanted.

    Returns:
        tuple[str, ...]: Absolute paths, unresolved.
    """
    extra = {
        "darwin": _SENSITIVE_DARWIN,
        "win32": _SENSITIVE_WINDOWS,
    }.get(platform, _SENSITIVE_LINUX)
    return _under_home(home, _SENSITIVE + extra, platform)


def startup_paths(home: Path, path_env: str = "", platform: str = sys.platform) -> tuple[str, ...]:
    """Paths whose content runs later outside any sandbox: never writable.

    Args:
        home (Path): The user's home folder.
        path_env (str): The value of ``PATH``; its folders under *home* join
            the list.
        platform (str): Whose path rules apply.

    Returns:
        tuple[str, ...]: Absolute paths, unresolved.
    """
    rules, separator = (ntpath, ";") if platform == "win32" else (posixpath, ":")
    on_path = tuple(
        entry
        for entry in path_env.split(separator)
        if entry and rules.isabs(entry) and is_under(entry, str(home), platform)
    )
    listed = _under_home(home, _STARTUP, platform)
    return listed + tuple(dict.fromkeys(entry for entry in on_path if entry not in listed))


def cache_paths(home: Path, platform: str = sys.platform) -> tuple[str, ...]:
    """Where build tools keep downloads: the expert may open these for writing.

    Args:
        home (Path): The user's home folder.
        platform (str): The system whose list is wanted.

    Returns:
        tuple[str, ...]: Absolute paths, unresolved.
    """
    names = _CACHE + (_CACHE_WINDOWS if platform == "win32" else ())
    return _under_home(home, names, platform)


def cache_folder(path: str, home: Path, platform: str = sys.platform) -> str:
    """The cache of one build tool that *path* lies in.

    ``~/.npm`` as a whole, but only ``~/.cache/uv`` of the shared ``~/.cache``.

    Args:
        path (str): An absolute path.
        home (Path): The user's home folder.
        platform (str): Whose path rules apply.

    Returns:
        str: The resolved folder, or ``""`` when *path* is in no cache or is a
        shared cache folder itself.
    """
    target = resolve_path(path, platform)
    for listed in cache_paths(home, platform):
        cache = resolve_path(listed, platform)
        if not is_under(target, cache, platform):
            continue
        if listed not in _under_home(home, _SHARED_CACHES, platform):
            return cache
        if platform == "win32":
            first = ntpath.relpath(target, cache).split("\\")[0]
        else:
            first = posixpath.relpath(target, cache).split("/")[0]
        return "" if first == "." else _join(platform, cache, first)
    return ""


def protected_places(root: str, platform: str = sys.platform) -> tuple[str, ...]:
    """Places inside a workspace root that a confined command may not write.

    Args:
        root (str): Absolute path of the workspace root.
        platform (str): Whose path rules apply.

    Returns:
        tuple[str, ...]: ``.kodo``, ``.git/hooks``, ``.git/config``, and two
        files that decide where git reads its settings from: ``commondir`` can
        name another folder, whose ``config`` git then uses.
    """
    names = (".kodo", ".git/hooks", ".git/config", ".git/commondir", ".git/config.worktree")
    return tuple(_join(platform, root, name) for name in names)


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
