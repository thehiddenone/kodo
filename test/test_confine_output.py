"""The output patterns and the noise list of :mod:`kodo.confine`."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from kodo.confine import (
    MAX_OUTPUT_ENTRIES,
    NOISE,
    BlockedAction,
    BlockedOperation,
    BlockSource,
    NoiseEntry,
    drop_noise,
    scan_output,
)

_WRITE = BlockedOperation.FILE_WRITE
_READ = BlockedOperation.FILE_READ
_NET = BlockedOperation.NETWORK
_NAME = BlockedOperation.NAME_LOOKUP
_SIGNAL = BlockedOperation.SIGNAL


@pytest.mark.parametrize(
    "line, operation, target, program",
    [
        ("touch: /usr/x y: Operation not permitted", _WRITE, "/usr/x y", "touch"),
        ("touch: cannot touch '/opt/a': Permission denied", _WRITE, "/opt/a", "touch"),
        ("mkdir: ../out: Operation not permitted", _WRITE, "/w/out", "mkdir"),
        ("/bin/sh: /home/u/x: Operation not permitted", _WRITE, "/home/u/x", "sh"),
        ("sh: 1: cannot create /etc/x: Permission denied", _WRITE, "/etc/x", "sh"),
        ("bash: line 3: /etc/x: Read-only file system", _WRITE, "/etc/x", "bash"),
        ("zsh: operation not permitted: ../x", _WRITE, "/w/x", "zsh"),
        ("\x1b[31mrm: /usr/x: Operation not permitted\x1b[0m", _WRITE, "/usr/x", "rm"),
        ("mv: cannot move 'a' to '/usr/b': Permission denied", _WRITE, "/usr/b", "mv"),
        (
            "error: could not lock config file .git/config: Operation not permitted",
            _WRITE,
            "/w/p/.git/config",
            "",
        ),
        ("PermissionError: [Errno 13] Permission denied: '/opt/x'", _WRITE, "/opt/x", ""),
        ("OSError: [Errno 30] Read-only file system: 'out.txt'", _WRITE, "/w/p/out.txt", ""),
        ("Error: EACCES: permission denied, mkdir '/opt/x'", _WRITE, "/opt/x", ""),
        (
            "npm error Error: EROFS: read-only file system, open '/h/.npm/a'",
            _WRITE,
            "/h/.npm/a",
            "",
        ),
        ("open /h/go/pkg/a.lock: permission denied", _WRITE, "/h/go/pkg/a.lock", ""),
        ("cat: /etc/shadow: Permission denied", _READ, "/etc/shadow", "cat"),
        ("Load key: /h/.ssh/id: Operation not permitted", _READ, "/h/.ssh/id", ""),
        ("sh: line 0: kill: (4711) - Operation not permitted", _SIGNAL, "", "sh"),
        ("connect: Operation not permitted", _NET, "", "connect"),
        (
            "Error: connect EPERM 93.184.216.34:443 - Local (0.0.0.0:0)",
            _NET,
            "93.184.216.34:443",
            "",
        ),
        (
            "curl: (7) Failed to connect to a.example port 443: Permission denied",
            _NET,
            "a.example:443",
            "curl",
        ),
        (
            "dial unix /var/run/docker.sock: connect: operation not permitted",
            _NET,
            "/var/run/docker.sock",
            "",
        ),
        (
            "permission denied while trying to connect at unix:///run/d.sock: Get x",
            _NET,
            "/run/d.sock",
            "",
        ),
        ("curl: (6) Could not resolve host: Example.com", _NAME, "example.com", "curl"),
        ("dial tcp: lookup proxy.golang.org: no such host", _NAME, "proxy.golang.org", ""),
        ("Error: getaddrinfo ENOTFOUND registry.npmjs.org", _NAME, "registry.npmjs.org", ""),
        ("getaddrinfo EAI_AGAIN registry.npmjs.org", _NAME, "registry.npmjs.org", ""),
        (
            "ssh: Could not resolve hostname h.example: nodename nor servname provided",
            _NAME,
            "h.example",
            "ssh",
        ),
        ("socket.gaierror: [Errno -3] Temporary failure in name resolution", _NAME, "", ""),
        ("[Errno -2] Name or service not known", _NAME, "", ""),
        ("OSError: [Errno 101] Network is unreachable", _NET, "", ""),
        ("Permission denied", _WRITE, "", ""),
    ],
)
def test_recognises_posix_messages(
    line: str, operation: BlockedOperation, target: str, program: str
) -> None:
    (entry,) = scan_output(
        "", f"building\n{line}\n", "/w/p", unreadable=("/h/.ssh",), windows=False
    )
    assert (entry.operation, entry.target, entry.program) == (operation, target, program)
    assert entry.source is BlockSource.OUTPUT
    assert entry.detail


@pytest.mark.parametrize(
    "line, operation, target",
    [
        (
            "PermissionError: [WinError 5] Access is denied: 'C:\\Users\\u\\x'",
            _WRITE,
            "C:\\Users\\u\\x",
        ),
        (
            "Access to the path 'C:\\Program Files\\a b' is denied.",
            _WRITE,
            "C:\\Program Files\\a b",
        ),
        ("Access is denied.", _WRITE, ""),
        ("mkdir : failed with 0x80070005", _WRITE, ""),
        ("OSError: [Errno 13] Permission denied: 'sub\\a.txt'", _WRITE, "C:\\w\\sub\\a.txt"),
        ("OSError: [WinError 10013] An attempt was made to access a socket", _NET, ""),
        ("socket.gaierror: [WinError 11001] getaddrinfo failed", _NAME, ""),
    ],
)
def test_recognises_windows_messages(line: str, operation: BlockedOperation, target: str) -> None:
    (entry,) = scan_output(line, "", "C:\\w", windows=True)
    assert (entry.operation, entry.target) == (operation, target)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "All 12 tests passed",
        "git@github.com: Permission denied (publickey).",
        "Permission denied, please try again.",
        "connect ECONNREFUSED 127.0.0.1:3000",
        "Access is denied.",  # a Windows message, on POSIX
    ],
)
def test_other_output_gives_no_entry(text: str) -> None:
    assert scan_output(text, text, "/w", windows=False) == ()


def test_path_on_an_earlier_line_is_found() -> None:
    text = (
        "error: failed to create directory `/h/.cargo/a`\n\n"
        "Caused by:\n  Permission denied (os error 13)"
    )
    (entry,) = scan_output("", text, "/w", windows=False)
    assert entry.target == "/h/.cargo/a"


def test_entries_are_unique_clipped_and_limited() -> None:
    same = "touch: /usr/x: Permission denied\n" * 50
    assert len(scan_output(same, same, "/w", windows=False)) == 1
    many = "".join(f"touch: /usr/x{n}: Permission denied\n" for n in range(100))
    assert len(scan_output(many, "", "/w", windows=False)) == MAX_OUTPUT_ENTRIES
    (long,) = scan_output("touch: /" + "x" * 900 + ": Permission denied", "", "/w", windows=False)
    assert len(long.target) <= 300 and len(long.detail) <= 300


def test_hostile_output_is_scanned_quickly() -> None:
    lines = [
        "' " * 50_000 + "Permission denied",
        "a: " * 50_000 + "Permission denied",
        "to " * 50_000 + "Permission denied",
        "access to the path " * 20_000,
    ]
    started = time.monotonic()
    scan_output("\n".join(lines * 20), "", "/w", windows=True)
    assert time.monotonic() - started < 5


def test_noise_is_dropped_by_operation_target_and_program() -> None:
    def entry(operation: BlockedOperation, target: str, program: str = "x") -> BlockedAction:
        return BlockedAction(BlockSource.KERNEL, operation, target, program)

    table = (
        NoiseEntry(_WRITE, "/dev/*", "ruby"),
        NoiseEntry(_NET, "*"),
        NoiseEntry(_NAME, "*"),
    )
    kept = (
        entry(_WRITE, "/dev/a"),
        entry(_READ, "/dev/a", "ruby"),
        entry(_NET, "port 443"),
        entry(_NAME, ""),
    )
    assert drop_noise((entry(_WRITE, "/dev/a/b", "ruby"), *kept), Path("/h"), table) == kept


@pytest.mark.parametrize(
    ("target", "dropped"),
    [
        ("/usr/lib/python3/json/__pycache__", True),
        ("/usr/lib/python3/json/__pycache__/a.pyc", True),
        ("/h[1]/.npm/_logs/debug-0.log", True),
        ("/h[1]/.cargo/.package-cache-mutate", True),
        ("/h[1]/.npm/_cacache/tmp/a", False),
        ("/h[1]/.cargo/registry/a", False),
        ("/other/.npm/_logs/debug-0.log", False),
    ],
)
def test_the_shipped_noise_list(target: str, dropped: bool) -> None:
    entry = BlockedAction(BlockSource.KERNEL, _WRITE, target, "x")
    assert drop_noise((entry,), Path("/h[1]")) == (() if dropped else (entry,))


def test_npm_names_the_path_on_another_line() -> None:
    # Recorded from npm 11.16.0, which hides the id at the end of the path.
    stderr = (
        "npm error code EPERM\nnpm error syscall open\n"
        "npm error path /h/.npm/_cacache/tmp/***\nnpm error errno EPERM\n"
        'npm error   sudo chown -R 501:20 "/h/.npm"\n'
    )
    entries = scan_output("", stderr, "/w")
    assert [(entry.operation, entry.target) for entry in entries] == [
        (_WRITE, "/h/.npm/_cacache/tmp")
    ]


def test_the_shipped_noise_list_never_names_the_network() -> None:
    assert not {noise.operation for noise in NOISE} & {_NET, _NAME}


def test_a_protected_git_config_on_linux_is_recognised() -> None:
    line = "error: could not write config file .git/config: Device or resource busy"
    (entry,) = scan_output("", line, "/w")
    assert (entry.operation, entry.target) == (BlockedOperation.FILE_WRITE, "/w/.git/config")
