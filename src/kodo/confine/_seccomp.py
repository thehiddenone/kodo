"""The seccomp filter of a confined run on Linux (doc/COMMAND_SCREENING.md §5.3).

The mounts and namespaces that ``bwrap`` sets up do the confining. This filter
refuses the system calls a command could use to undo them, and the one road
they leave open: a Unix socket. A read-only mount does not stop a program from
connecting to a socket it can see, and the Docker socket gives root.

The program is built here as bytes, so its content can be tested on any
platform. ``_inside.py`` loads it.
"""

from __future__ import annotations

import errno
import struct
from dataclasses import dataclass

__all__ = ["seccomp_filter"]

# Classic BPF instruction codes (linux/bpf_common.h).
_LOAD = 0x20  # BPF_LD | BPF_W | BPF_ABS
_AND = 0x54  # BPF_ALU | BPF_AND | BPF_K
_JUMP_EQUAL = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_JUMP_AT_LEAST = 0x35  # BPF_JMP | BPF_JGE | BPF_K
_JUMP_ANY_BIT = 0x45  # BPF_JMP | BPF_JSET | BPF_K
_RETURN = 0x06  # BPF_RET | BPF_K

# Offsets in struct seccomp_data. Both machines are little-endian, so the low
# half of an argument comes first.
_NUMBER = 0
_ARCH = 4
_ARG0 = 16
_ARG1 = 24

_ALLOW = 0x7FFF0000
_KILL_PROCESS = 0x80000000
_REFUSE = 0x00050000 | errno.EPERM
# Spelled out because the value differs between Linux and the platforms the
# tests also run on.
_NOT_IMPLEMENTED = 0x00050000 | 38

_X32_BIT = 0x40000000
#: CLONE_NEWNS, NEWCGROUP, NEWUTS, NEWIPC, NEWUSER, NEWPID and NEWNET.
_NAMESPACE_FLAGS = 0x7E020000

_AF_UNIX = 1
_AF_VSOCK = 40
_SOCKET_TYPE_MASK = 0xF
_SOCK_DGRAM = 2
_SOCK_RAW = 3

#: Numbers that are the same on every architecture (they are newer than the
#: unified table): the three io_uring calls and the newer mount calls.
_REFUSED_EVERYWHERE = (
    425,  # io_uring_setup
    426,  # io_uring_enter
    427,  # io_uring_register
    428,  # open_tree
    429,  # move_mount
    430,  # fsopen
    431,  # fsconfig
    432,  # fsmount
    433,  # fspick
    442,  # mount_setattr
    467,  # open_tree_attr
)
_CLONE3 = 435


@dataclass(frozen=True)
class _Machine:
    """The numbers of one architecture."""

    audit_arch: int
    clone: int
    socket: int
    socketpair: int
    refused: tuple[int, ...]
    has_x32: bool


_MACHINES = {
    "x86_64": _Machine(
        audit_arch=0xC000003E,
        clone=56,
        socket=41,
        socketpair=53,
        # unshare, setns, mount, umount2, pivot_root, ptrace, process_vm_writev
        refused=(272, 308, 165, 166, 155, 101, 311),
        has_x32=True,
    ),
    "aarch64": _Machine(
        audit_arch=0xC00000B7,
        clone=220,
        socket=198,
        socketpair=199,
        refused=(97, 268, 40, 39, 41, 117, 271),
        has_x32=False,
    ),
}


def _op(code: int, value: int, if_true: int = 0, if_false: int = 0) -> bytes:
    return struct.pack("=HBBI", code, if_true, if_false, value)


def seccomp_filter(machine: str) -> bytes:
    """Build the filter for one architecture.

    Args:
        machine (str): ``platform.machine()``: ``"x86_64"`` or ``"aarch64"``.

    Returns:
        bytes: The program, eight bytes per instruction, or ``b""`` for an
        architecture whose system call numbers are not known here. A caller
        must then not run the command.
    """
    table = _MACHINES.get(machine)
    if table is None:
        return b""
    program = [
        # A 32-bit program has other numbers, so none of the tests below would
        # match its calls.
        _op(_LOAD, _ARCH),
        _op(_JUMP_EQUAL, table.audit_arch, if_true=1),
        _op(_RETURN, _KILL_PROCESS),
        _op(_LOAD, _NUMBER),
    ]
    if table.has_x32:
        # The same architecture value, a second set of numbers.
        program += [
            _op(_JUMP_AT_LEAST, _X32_BIT, if_false=1),
            _op(_RETURN, _NOT_IMPLEMENTED),
        ]
    for number in table.refused + _REFUSED_EVERYWHERE:
        program += [_op(_JUMP_EQUAL, number, if_false=1), _op(_RETURN, _REFUSE)]
    program += [
        # clone3 passes its flags behind a pointer, which a filter cannot
        # follow. "Not implemented" sends every caller back to clone.
        _op(_JUMP_EQUAL, _CLONE3, if_false=1),
        _op(_RETURN, _NOT_IMPLEMENTED),
        _op(_JUMP_EQUAL, table.clone, if_false=4),
        _op(_LOAD, _ARG0),
        _op(_JUMP_ANY_BIT, _NAMESPACE_FLAGS, if_false=1),
        _op(_RETURN, _REFUSE),
        _op(_RETURN, _ALLOW),
        # AF_VSOCK does not belong to a network namespace, and on WSL2 it
        # reaches the service that starts Windows programs.
        _op(_JUMP_EQUAL, table.socket, if_false=5),
        _op(_LOAD, _ARG0),
        _op(_JUMP_EQUAL, _AF_UNIX, if_true=1),
        _op(_JUMP_EQUAL, _AF_VSOCK, if_false=1),
        _op(_RETURN, _REFUSE),
        _op(_RETURN, _ALLOW),
        # One end of a datagram pair can send to any socket path. A stream
        # pair cannot be connected a second time, and many tools need it.
        _op(_JUMP_EQUAL, table.socketpair, if_false=7),
        _op(_LOAD, _ARG0),
        _op(_JUMP_EQUAL, _AF_UNIX, if_false=5),
        _op(_LOAD, _ARG1),
        _op(_AND, _SOCKET_TYPE_MASK),
        _op(_JUMP_EQUAL, _SOCK_DGRAM, if_true=1),
        _op(_JUMP_EQUAL, _SOCK_RAW, if_false=1),
        _op(_RETURN, _REFUSE),
        _op(_RETURN, _ALLOW),
    ]
    return b"".join(program)
