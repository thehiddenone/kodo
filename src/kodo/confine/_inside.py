"""The program that runs first inside the Linux sandbox (doc/COMMAND_SCREENING.md §5.3).

:class:`~kodo.confine.LinuxConfiner` starts it by its path, with ``-I -S``, as
process 1 of the sandbox's process namespace::

    python -I -S _inside.py <filter, hex> <proxy socket or ""> <program> [args…]

It starts *program* under the seccomp filter, passes connections on
``127.0.0.1:3128`` to the proxy socket, and exits with the program's exit code
(128+N for signal N). The kernel then kills whatever is left in the sandbox.

It imports nothing from ``kodo`` and only what it needs from the standard
library, because its start-up time is added to every confined command.

Being process 1 matters twice. The kernel drops every signal that a process
of the namespace sends to it, so the command cannot kill the relay. And no
``bwrap`` process is left inside, which would run without the filter and whose
memory the command could write to.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import socket
import sys
import threading
import time

# Tells a type checker on another platform to skip the rest.
assert sys.platform == "linux"

_RELAY_PORT = 3128
_CHUNK = 65536
_CANNOT_START = 125

_PR_SET_DUMPABLE = 4
_PR_SET_SECCOMP = 22
_PR_SET_NO_NEW_PRIVS = 38
_SECCOMP_MODE_FILTER = 2


class _Program(ctypes.Structure):
    """``struct sock_fprog``: the length of a filter and where it is."""

    _fields_ = [("length", ctypes.c_ushort), ("instructions", ctypes.c_char_p)]


def _fail(message: str) -> None:
    os.write(2, f"kodo-confine: {message}\n".encode(errors="replace"))
    os._exit(_CANNOT_START)


def _run_command(libc: ctypes.CDLL, instructions: bytes, argv: list[str]) -> None:
    """In the child process: install the filter and become the command."""
    # Python ignores these two, and an ignored signal stays ignored after exec.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    program = _Program(len(instructions) // 8, instructions)
    zero = ctypes.c_ulong(0)
    one = ctypes.c_ulong(1)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, one, zero, zero, zero) != 0:
        _fail("could not set no_new_privs")
    mode = ctypes.c_ulong(_SECCOMP_MODE_FILTER)
    if libc.prctl(_PR_SET_SECCOMP, mode, ctypes.byref(program), zero, zero) != 0:
        _fail(f"could not load the seccomp filter: {os.strerror(ctypes.get_errno())}")
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        _fail(f"could not start {argv[0]}: {exc.strerror}")


def _pump(source: socket.socket, target: socket.socket) -> None:
    """Copy one direction of a connection until its end."""
    try:
        while data := source.recv(_CHUNK):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        # One side is gone. Closing both directions ends the other pump too.
        for end in (source, target):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)


def _serve_connection(client: socket.socket, proxy_path: str) -> None:
    with client, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as proxy:
        try:
            proxy.connect(proxy_path)
        except OSError:
            return
        back = threading.Thread(target=_pump, args=(proxy, client), daemon=True)
        back.start()
        _pump(client, proxy)
        back.join()


def _relay(listener: socket.socket, proxy_path: str) -> None:
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            # Out of file descriptors, most likely: wait for some to close.
            time.sleep(0.05)
            continue
        threading.Thread(target=_serve_connection, args=(client, proxy_path), daemon=True).start()


def _wait_for(command_pid: int) -> int:
    """Reap every process that ends here; return the command's exit code."""
    while True:
        pid, status = os.wait()
        if pid == command_pid:
            code = os.waitstatus_to_exitcode(status)
            return code if code >= 0 else 128 - code


def main(args: list[str]) -> None:
    """Run the command and exit with its code.

    Args:
        args (list[str]): The filter as hexadecimal text, the proxy socket or
            an empty string, and the command with its arguments.
    """
    instructions = bytes.fromhex(args[0])
    proxy_path = args[1]
    argv = args[2:]
    if not instructions:
        _fail("no seccomp filter for this processor")
    # Loaded before the fork, so that the child does as little as possible.
    libc = ctypes.CDLL(None, use_errno=True)
    # Without this the command could write to this process through
    # /proc/1/mem, and this process has no filter.
    if libc.prctl(_PR_SET_DUMPABLE, *(ctypes.c_ulong(0) for _ in range(4))) != 0:
        _fail("could not protect the relay")
    # The kernel protects process 1 only from signals without a handler, and
    # Python installs one for SIGINT.
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    listener: socket.socket | None = None
    if proxy_path:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", _RELAY_PORT))
        except OSError as exc:
            _fail(f"could not listen on port {_RELAY_PORT}: {exc.strerror}")
        listener.listen(128)

    pid = os.fork()
    if pid == 0:
        _run_command(libc, instructions, argv)
    if listener is not None:
        threading.Thread(target=_relay, args=(listener, proxy_path), daemon=True).start()
    os._exit(_wait_for(pid))


if __name__ == "__main__":
    main(sys.argv[1:])
