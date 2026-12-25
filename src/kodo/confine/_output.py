"""What a command's own output says about a blocked action (§5.5, §12).

The weakest of the four sources: a guess from text that the command wrote. It
counts only for a run that failed. An entry holds the output line in
``detail``, so a reader can check the guess.
"""

from __future__ import annotations

import ntpath
import posixpath
import re
import sys
from collections.abc import Iterator, Sequence

from ._address import format_host_port, split_host_port
from ._lists import clip_target, is_under
from ._model import BlockedAction, BlockedOperation, BlockSource

__all__ = ["MAX_OUTPUT_ENTRIES", "scan_output"]

#: How many entries one run gets from its output.
MAX_OUTPUT_ENTRIES = 20

_MAX_LINE = 2000
_LOOK_BACK = 3
_LOOK_AHEAD = 2

_LOOKUP = (
    r"could not resolve (?:host(?:name)?|proxy)|couldn't resolve host|temporary failure in name "
    r"resolution|name or service not known|nodename nor servname provided|\bENOTFOUND\b|"
    r"\bEAI_AGAIN\b|no such host|name does not resolve|failure in name resolution"
)
_LOOKUP_WINDOWS = r"\[WinError 1100[1-4]\]|the remote name could not be resolved"
_UNREACHABLE = r"network is unreachable|\bENETUNREACH\b"
_UNREACHABLE_WINDOWS = r"\[WinError 100(?:13|51)\]|forbidden by its access permissions"
_REFUSED = (
    # "Busy" is what replacing a protected file says on Linux, where it is a mount.
    r"operation not permitted|permission denied|read-only file system|device or resource busy|"
    r"\bE(?:PERM|ACCES|ROFS|BUSY)\b"
)
_REFUSED_WINDOWS = (
    r"access is denied|access to the path .{1,1000}? is denied|0x80070005|\[WinError 5\]"
)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# ssh prints this when the server refused a key. No sandbox was involved.
_NOT_OURS = re.compile(r"permission denied(?:, please try again|\s*\([a-z,\-]+\))", re.IGNORECASE)
_CONNECTING = re.compile(
    r"\b(?:connect(?:ion)?|connecting|socket|dial (?:tcp|udp)|bind|listen|sendto)\b", re.IGNORECASE
)
_KILLING = re.compile(r"(?:^|[\s:])(?:kill|pkill|killall)\b", re.IGNORECASE)
_READING = re.compile(
    r"^(?:\S*/)?(?:cat|head|tail|less|more|grep|ls|find|du|source)\b"
    r"|\b(?:cannot open directory|for reading|scandir|opendir|cannot access"
    r"|cannot read|unable to read)\b",
    re.IGNORECASE,
)
# An opening quote follows a gap and a closing one is followed by a gap, so
# the apostrophe of "can't" does not start a path.
_QUOTED = re.compile(
    r"""(?:^|(?<=[\s:(=,\[]))(?:'([^'\n]{1,1024})'|"([^"\n]{1,1024})"|`([^`'\n]{1,1024})[`']"""
    r"""|‘([^’\n]{1,1024})’|“([^”\n]{1,1024})”)(?=$|[\s:;,.)\]>])"""
)
_WINDOWS_ABSOLUTE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^:*?\"<>|\r\n]*")
_BEFORE_PATH = re.compile(
    r"(?:^|\s)(?:create|open|opening|write|writing|to|remove|unlink|rename|mkdir|touch|file|directory"
    r"|folder|access|stat|chdir|exec|link|symlink|chmod|utime|copyfile|rmdir|for)\s+(\S+)$",
    re.IGNORECASE,
)
# npm puts the code, the system call and the path on lines of their own, and
# repeats the code as "errno" after the path. It replaces ids by asterisks.
_NPM_PATH = re.compile(r"npm (?:error|ERR!) path (.+)")
_MASKED_END = re.compile(r"/[^/]*\*\*\*.*$")
_NOT_A_PATH = re.compile(r"(?:line )?[0-9]+|\[.*\]", re.IGNORECASE)
_PROGRAM = re.compile(r"-?([\w.+/\\-]{1,200}?)(?:\[[0-9]+\])?: ")
_NOT_A_PROGRAM = re.compile(
    r"(?:error|fatal|warning|caused by|npm|info|note|[\w.]*(?:error|exception))", re.I
)
_HOST_AFTER = re.compile(
    r"(?:resolve (?:host(?:name)?|proxy)|resolving|lookup|ENOTFOUND|EAI_AGAIN)[:\s]+[\"'`(]?"
    r"([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])",
    re.IGNORECASE,
)
_ENDPOINT = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][A-Za-z0-9._-]*):([0-9]{1,5})\b")
_SOCKET = re.compile(r"\bunix(?::/*(?=/)| )(/[^\s:'\"]+)")
_SOURCE_FILE = re.compile(r".*\.(?:py|js|ts|go|rs|c|cc|cpp|h|java|rb|sh)")
_HOST_AND_PORT = re.compile(r"\bto (\S+?)(?: \([^)]*\))? port ([0-9]{1,5})\b")


def _table(windows: bool) -> tuple[tuple[re.Pattern[str], BlockedOperation], ...]:
    def pattern(posix: str, extra: str) -> re.Pattern[str]:
        return re.compile(f"{posix}|{extra}" if windows else posix, re.IGNORECASE)

    return (
        (pattern(_LOOKUP, _LOOKUP_WINDOWS), BlockedOperation.NAME_LOOKUP),
        (pattern(_UNREACHABLE, _UNREACHABLE_WINDOWS), BlockedOperation.NETWORK),
        (pattern(_REFUSED, _REFUSED_WINDOWS), BlockedOperation.FILE_WRITE),
    )


_POSIX_TABLE = _table(windows=False)
_WINDOWS_TABLE = _table(windows=True)


def scan_output(
    stdout: str,
    stderr: str,
    cwd: str,
    *,
    unreadable: Sequence[str] = (),
    windows: bool = sys.platform == "win32",
) -> tuple[BlockedAction, ...]:
    """Find the messages that a blocked action leaves in a command's output.

    Args:
        stdout (str): Decoded standard output.
        stderr (str): Decoded standard error. Looked at first.
        cwd (str): Working directory of the run; a relative path in a message
            is taken from here.
        unreadable (Sequence[str]): Paths the command could not read. A
            message about one of them is a refused read, not a refused write.
        windows (bool): Whether to look for Windows messages and paths too.

    Returns:
        tuple[BlockedAction, ...]: At most :data:`MAX_OUTPUT_ENTRIES` entries,
        each operation and target once.
    """
    found: dict[tuple[BlockedOperation, str], BlockedAction] = {}
    for text in (stderr, stdout):
        for entry in _scan(text, cwd, unreadable, windows):
            found.setdefault((entry.operation, entry.target), entry)
            if len(found) >= MAX_OUTPUT_ENTRIES:
                return tuple(found.values())
    return tuple(found.values())


def _scan(text: str, cwd: str, unreadable: Sequence[str], windows: bool) -> Iterator[BlockedAction]:
    table = _WINDOWS_TABLE if windows else _POSIX_TABLE
    lines = text.splitlines()
    for number, raw in enumerate(lines):
        line = _ANSI.sub("", raw[:_MAX_LINE]).strip()
        for pattern, operation in table:
            match = pattern.search(line)
            if match is None:
                continue
            if operation is BlockedOperation.FILE_WRITE:
                if _NOT_OURS.search(line):
                    break
                earlier = lines[max(0, number - _LOOK_BACK) : number]
                later = lines[number + 1 : number + 1 + _LOOK_AHEAD]
                operation, target = _refused(line, match, earlier, later, cwd, unreadable, windows)
            else:
                target = _host(line)
            yield BlockedAction(
                source=BlockSource.OUTPUT,
                operation=operation,
                target=clip_target(target),
                program=_program(line),
                detail=clip_target(line),
            )
            break


def _refused(
    line: str,
    match: re.Match[str],
    earlier: Sequence[str],
    later: Sequence[str],
    cwd: str,
    unreadable: Sequence[str],
    windows: bool,
) -> tuple[BlockedOperation, str]:
    """Which action a "permission denied" line is about, and its target."""
    unix_socket = _SOCKET.search(line)
    if unix_socket is not None:
        return BlockedOperation.NETWORK, unix_socket[1]
    if _KILLING.search(line):
        return BlockedOperation.SIGNAL, ""
    path = _path_in_line(line, match, cwd, windows) or _npm_path(line, (*earlier, *later))
    # A relative "path" in a line about a connection is some other word.
    if (not path or path not in line) and _CONNECTING.search(line):
        return BlockedOperation.NETWORK, _host(line)
    if not path:
        # cargo and others name the path a line or two before the reason.
        for previous in reversed(earlier):
            quoted = _quoted_paths(_ANSI.sub("", previous[:_MAX_LINE]), windows)
            if quoted and _is_absolute(quoted[-1], windows):
                path = quoted[-1]
                break
    if path and any(is_under(path, hidden) for hidden in unreadable):
        return BlockedOperation.FILE_READ, path
    if _READING.search(line):
        return BlockedOperation.FILE_READ, path
    return BlockedOperation.FILE_WRITE, path


def _is_absolute(path: str, windows: bool) -> bool:
    return path.startswith("/") or (windows and _WINDOWS_ABSOLUTE.match(path) is not None)


def _quoted_paths(line: str, windows: bool) -> list[str]:
    texts = [next(group for group in m.groups() if group) for m in _QUOTED.finditer(line)]
    return [
        text
        for text in texts
        if _is_absolute(text, windows) or not re.search(r"\s|://|[<>|*]", text)
    ]


def _path_in_line(line: str, match: re.Match[str], cwd: str, windows: bool) -> str:
    quoted = _quoted_paths(line, windows)
    if quoted:
        return _absolute(quoted[-1], cwd, windows)
    if windows:
        drive = _WINDOWS_ABSOLUTE.search(line)
        if drive is not None:
            return _absolute(re.split(r" is denied", drive[0], flags=re.I)[0], cwd, windows)
    # "touch: /usr/x: Operation not permitted": the piece before the message.
    pieces = line[: match.start()].rstrip().rstrip(":-(").split(": ")
    for position, piece in reversed(list(enumerate(pieces))):
        text = piece.strip()
        if not text or _NOT_A_PATH.fullmatch(text):
            continue
        if _is_absolute(text, windows):
            return _absolute(text, cwd, windows)
        after_verb = _BEFORE_PATH.search(text)
        if after_verb is not None:
            return _absolute(after_verb[1], cwd, windows)
        # A single word in the first place is the program, not a path.
        if position > 0 and not re.search(r"\s", text) and not _NOT_A_PROGRAM.fullmatch(text):
            return _absolute(text, cwd, windows)
        break
    # "zsh: permission denied: ./tool": the piece after the message.
    rest = line[match.end() :]
    if rest.startswith(": ") and not re.search(r"\s", rest[2:].strip()):
        return _absolute(rest[2:].strip(), cwd, windows)
    return ""


def _npm_path(line: str, around: Sequence[str]) -> str:
    if not line.startswith("npm "):
        return ""
    for other in around:
        match = _NPM_PATH.match(_ANSI.sub("", other[:_MAX_LINE]).strip())
        if match is not None:
            return _MASKED_END.sub("", match[1])
    return ""


def _absolute(path: str, cwd: str, windows: bool) -> str:
    text = path.removeprefix("file://").strip()
    if text.startswith("~"):
        return ""
    if windows:
        return ntpath.normpath(ntpath.join(cwd, text))
    return posixpath.normpath(posixpath.join(cwd, text))


def _host(line: str) -> str:
    """The host of a network message: with its port when the line names one."""
    named = _HOST_AFTER.search(line)
    if named is not None:
        return named[1].lower()
    for candidate in (_HOST_AND_PORT.search(line), *_ENDPOINT.finditer(line)):
        if candidate is None or not re.search(r"[A-Za-z.:]", candidate[1]):
            continue
        parts = split_host_port(f"{candidate[1]}:{candidate[2]}")
        # "main.py:12:" and "curl:7" are positions, not hosts.
        if (
            parts is not None
            and (parts[0] == "localhost" or re.search(r"[.:]", parts[0]))
            and not _SOURCE_FILE.fullmatch(parts[0])
        ):
            return format_host_port(*parts)
    return ""


def _program(line: str) -> str:
    match = _PROGRAM.match(line)
    if match is None or _NOT_A_PROGRAM.fullmatch(match[1]):
        return ""
    return clip_target(re.split(r"[/\\]", match[1])[-1])
