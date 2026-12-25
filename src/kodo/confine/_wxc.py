"""The formats of Microsoft's ``wxc-exec.exe`` (doc/COMMAND_SCREENING_WINDOWS.md).

The request it reads, the JSON it prints for ``--probe``, the file it writes
for ``captureDenials``, and the lines it adds to the standard error of the
command. Nothing here touches the operating system.

All of it was read from the MXC sources (github.com/microsoft/mxc at 947f4f5f)
and none of it was seen on a Windows machine. Anything that does not look as
expected therefore counts as "no": no confinement, or no record.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from ._address import split_host_port
from ._confiner import KernelRecord
from ._lists import clip_target
from ._model import BlockedAction, BlockedOperation, BlockSource

__all__ = [
    "ProbeAnswer",
    "WxcRequest",
    "WxcStderr",
    "parse_capture",
    "parse_probe",
    "split_stderr",
]

_VERSION = "1.0.0"
_TIER = "base-container"

# What an agent can be shown is far less than the 10,000 entries of the file.
_MAX_ENTRIES = 200

_NETWORK_CAPABILITIES = frozenset(
    {"internetclient", "internetclientserver", "privatenetworkclientserver"}
)
_ENDPOINT = re.compile(r"(?:tcp|udp|icmp|icmpv6)://(.+)")

# Every object the launcher prints starts with one of these keys.
_LAUNCHER_LINE = re.compile(r'\{\s*"(?:type"\s*:\s*"captureDenials"|(?:error|warning)"\s*:\s*\{)')


@dataclass(frozen=True)
class WxcRequest:
    """One request, in the terms of the MXC schema 1.0.0.

    Attributes:
        command_line (str): Handed to ``CreateProcessW`` as it is.
        cwd (str): Working directory of the command.
        env (Mapping[str, str]): The whole environment of the command.
        readwrite (tuple[str, ...]): ``filesystem.readwritePaths``.
        readonly (tuple[str, ...]): ``filesystem.readonlyPaths``.
        denied (tuple[str, ...]): ``filesystem.deniedPaths``.
        proxy_port (int): Port of the proxy that is the only way out, or 0.
        open_network (bool): Whether the network is open.
        egress_rule (bool): Whether to write "deny" out where the network is
            blocked. Leaving it out blocks the same, but the record of blocked
            actions then has no addresses.
        capture_path (str): Where to write the record, or ``""`` for none.
        disable_ui (bool): ``ui.disable``. Nearly every program needs it off.
    """

    command_line: str
    cwd: str
    env: Mapping[str, str] = field(default_factory=dict)
    readwrite: tuple[str, ...] = ()
    readonly: tuple[str, ...] = ()
    denied: tuple[str, ...] = ()
    proxy_port: int = 0
    open_network: bool = False
    egress_rule: bool = False
    capture_path: str = ""
    disable_ui: bool = False

    def to_json(self) -> str:
        """The request file.

        Returns:
            str: The JSON text.
        """
        request: dict[str, object] = {
            "version": _VERSION,
            "containment": "processcontainer",
            "process": {
                "commandLine": self.command_line,
                "cwd": self.cwd,
                "env": [f"{name}={value}" for name, value in self.env.items()],
                # The user's own environment can hold secrets.
                "inheritDefaultEnv": False,
                # Kōdo's run loop ends the command.
                "timeout": 0,
            },
            "filesystem": {
                "readwritePaths": list(self.readwrite),
                "readonlyPaths": list(self.readonly),
                "deniedPaths": list(self.denied),
            },
            "ui": {"disable": self.disable_ui, "clipboard": "none", "injection": False},
        }
        if self.open_network:
            # Private addresses need "ingress". Loopback stays closed: Kōdo's
            # own server listens there.
            request["network"] = {
                "egress": {"default": "allow"},
                "ingress": {"default": "allow", "hostLoopback": "deny"},
            }
        elif self.proxy_port:
            request["network"] = {
                "egress": {"default": "deny"},
                "ingress": {"default": "allow", "hostLoopback": "allow"},
            }
            request["runtimeConfig"] = {"networkProxy": f"http://127.0.0.1:{self.proxy_port}"}
        elif self.egress_rule:
            request["network"] = {"egress": {"default": "deny"}}
        if self.capture_path:
            request["processContainer"] = {
                "captureDenials": {"mode": "block", "outputPath": self.capture_path}
            }
        return json.dumps(request, ensure_ascii=False, indent=2)


# -- the probe ---------------------------------------------------------------


@dataclass(frozen=True)
class ProbeAnswer:
    """What ``wxc-exec.exe --probe`` said.

    Attributes:
        refusal (str): Why the answer does not allow confined runs, as the end
            of a sentence, or ``""``.
        capture (bool): Whether the record of blocked actions exists.
        proxy (bool): Whether a command can be limited to one local proxy.
    """

    refusal: str
    capture: bool = False
    proxy: bool = False


def parse_probe(text: str) -> ProbeAnswer:
    """Read the JSON of ``--probe``.

    Args:
        text (str): Standard output of the program.

    Returns:
        ProbeAnswer: The answer. Everything unexpected is a refusal.
    """
    unexpected = ProbeAnswer("its answer to --probe does not look as Kōdo expects")
    answer = _load_object(text)
    if answer is None:
        return unexpected
    facts = answer.get("probes")
    if not isinstance(facts, dict):
        return unexpected
    present = facts.get("baseContainerApiPresent")
    deny = facts.get("baseContainerSupportsDenyPaths")
    if not isinstance(present, bool) or not isinstance(deny, bool):
        return unexpected
    if not present:
        return ProbeAnswer("the process container is not switched on in this Windows")
    error = answer.get("error")
    if error is not None:
        return ProbeAnswer(f"it reported: {clip_target(str(error))}")
    if answer.get("tier") != _TIER or answer.get("needsDaclAugmentation") is not False:
        return unexpected
    if not deny:
        return ProbeAnswer("this Windows build cannot hide single folders from a command")
    return ProbeAnswer(
        "",
        capture=facts.get("nativeCaptureAvailable") is True,
        proxy=facts.get("baseContainerSupportsIdentitylessLoopbackProxy") is True,
    )


# -- the record of blocked actions --------------------------------------------


def parse_capture(text: str) -> KernelRecord:
    """Read the file that ``captureDenials`` wrote.

    Registry, window and system-service entries are kept only for a command
    that failed. No grant opens any of them, and programs that work well can
    cause them.

    Args:
        text (str): The content of the file.

    Returns:
        KernelRecord: ``read=False`` when the list is incomplete or the file
        is not what Kōdo expects.
    """
    document = _load_object(text)
    if document is None:
        return KernelRecord()
    denials, summary = document.get("denials"), document.get("summary")
    if not isinstance(denials, list) or not isinstance(summary, dict):
        return KernelRecord()
    complete = summary.get("deniedResourcesTruncated") is False
    failed = summary.get("exitCode") != 0
    found: dict[BlockedAction, None] = {}
    for item in denials:
        entry = _blocked_action(item)
        if entry is None:
            complete = False
        elif failed or entry.operation is not BlockedOperation.OTHER:
            found[entry] = None
    entries = tuple(found)
    return KernelRecord(
        read=complete and len(entries) <= _MAX_ENTRIES, blocked=entries[:_MAX_ENTRIES]
    )


def _blocked_action(item: object) -> BlockedAction | None:
    if not isinstance(item, dict):
        return None
    resource, kind, access = (item.get(k) for k in ("resource", "resourceType", "accessType"))
    if not (isinstance(resource, str) and isinstance(kind, str) and isinstance(access, str)):
        return None
    operation, target, detail = BlockedOperation.OTHER, resource, f"{kind} {access}"
    if kind == "file":
        operation = {
            "write": BlockedOperation.FILE_WRITE,
            "read": BlockedOperation.FILE_READ,
            "execute": BlockedOperation.FILE_READ,
        }.get(access, BlockedOperation.OTHER)
    elif kind == "capability" and resource.lower() in _NETWORK_CAPABILITIES:
        # The record names no address in this case.
        operation, target = BlockedOperation.NETWORK, ""
        detail = f"network attempted ({resource})"
    elif kind == "network":
        operation, detail = BlockedOperation.NETWORK, resource
        endpoint = _ENDPOINT.fullmatch(resource)
        if endpoint is not None and split_host_port(endpoint[1]) is not None:
            target = endpoint[1]
    return BlockedAction(
        source=BlockSource.KERNEL,
        operation=operation,
        target=clip_target(target),
        detail=clip_target(detail),
    )


# -- standard error ----------------------------------------------------------


@dataclass(frozen=True)
class WxcStderr:
    """Standard error of a run, taken apart.

    The command writes to the same stream, so it can forge both error fields.

    Attributes:
        command (str): What the command wrote.
        error_code (str): The code of the launcher's own error, or ``""``.
        error_message (str): Its text.
    """

    command: str
    error_code: str = ""
    error_message: str = ""


def split_stderr(text: str) -> WxcStderr:
    """Separate what the launcher added at the end from what the command wrote.

    Args:
        text (str): Standard error of ``wxc-exec.exe``.

    Returns:
        WxcStderr: The parts.
    """
    code = message = ""
    rest = text
    while True:
        # The launcher ends each of its lines with a line break. The first one
        # can stand right behind the last words of the command.
        body = rest.rstrip("\r\n")
        line_start = body.rfind("\n") + 1
        match = _LAUNCHER_LINE.search(body, line_start)
        if match is None:
            break
        added = _load_object(body[match.start() :])
        if added is None:
            break
        rest = body[: match.start()]
        error = added.get("error")
        if isinstance(error, dict):
            code = code or str(error.get("code") or "")
            message = message or str(error.get("message") or "")
        if "type" not in added:
            # Errors and warnings are printed behind an extra line break.
            rest = rest.removesuffix("\n")
    # For some errors the launcher also prints the bare message.
    if message:
        rest = rest.removesuffix(message)
    return WxcStderr(rest, code, message)


def _load_object(text: str) -> dict[str, object] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None
