"""Host names and addresses, as the proxy and the grant checks compare them.

Pure text and number work: nothing here asks a name server.
"""

from __future__ import annotations

import ipaddress
import re
import socket

__all__ = [
    "format_host_port",
    "is_local_name",
    "is_public_address",
    "is_this_machine",
    "normalize_host",
    "normalize_host_port",
    "split_host_port",
]

_MAX_HOST_CHARS = 253
_NAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_PORT = re.compile(r"[0-9]{1,5}")
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*")

# Suffixes that are reserved for this machine or for a private network.
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan", ".intranet")

# Azure answers host agents and metadata requests on this one address, which
# lies in public space but never leaves the virtual machine's own host.
_NOT_PUBLIC = frozenset({ipaddress.ip_address("168.63.129.16")})
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")

type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse_address(text: str) -> _Address | None:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and not address.scope_id:
        return address.ipv4_mapped or address
    return address


def _numeric_host(host: str) -> _Address | None:
    # The system's resolver reads "127.1", "2130706433" and "0x7f.1" as IPv4
    # addresses, so a check that looks only for dotted quads misses them.
    if not _NUMBER.fullmatch(host.rpartition(".")[2]):
        return None
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, UnicodeError):
        return None


def normalize_host(host: str) -> str:
    """One spelling for *host*: lower case, no brackets, no trailing dot.

    Args:
        host (str): A name or an address literal, as a client wrote it.

    Returns:
        str: The spelling used for every comparison, or ``""`` when *host* is
        not a valid host.
    """
    text = host.strip().lower()
    if text.startswith("[") and text.endswith("]"):
        address = _parse_address(text[1:-1])
        return str(address) if address is not None else ""
    address = _parse_address(text)
    if address is not None:
        return str(address)
    text = text.removesuffix(".")
    return text if len(text) <= _MAX_HOST_CHARS and _NAME.fullmatch(text) else ""


def split_host_port(authority: str, default_port: int = 0) -> tuple[str, int] | None:
    """Take ``host:port`` apart.

    Args:
        authority (str): ``"host:port"``, ``"[v6]:port"``, or a bare host when
            *default_port* is given.
        default_port (int): The port to use when *authority* names none.

    Returns:
        tuple[str, int] | None: The normalized host and the port, or ``None``
        when *authority* is not valid.
    """
    host, colon, port_text = authority.strip().rpartition(":")
    if not colon or port_text.endswith("]"):
        host, port_text = authority.strip(), ""
    elif ":" in host and not host.startswith("["):
        return None
    if port_text:
        if not _PORT.fullmatch(port_text):
            return None
        port = int(port_text)
    else:
        port = default_port
    name = normalize_host(host)
    return (name, port) if name and 0 < port < 65536 else None


def format_host_port(host: str, port: int) -> str:
    """The text form that a blocked entry and a grant use.

    Args:
        host (str): A normalized host.
        port (int): The port.

    Returns:
        str: ``"host:port"``, with brackets around an IPv6 address.
    """
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def normalize_host_port(text: str) -> str:
    """One spelling for ``"host:port"``, so that two of them can be compared.

    Args:
        text (str): A target from a grant or a blocked entry.

    Returns:
        str: The normalized text, or ``""`` when *text* is not ``host:port``.
    """
    parts = split_host_port(text)
    return format_host_port(*parts) if parts is not None else ""


def is_public_address(address: str) -> bool:
    """Whether *address* is an ordinary address on the public internet.

    Args:
        address (str): An IPv4 or IPv6 address literal.

    Returns:
        bool: ``False`` for loopback, link-local, private, shared, multicast,
        reserved and unspecified addresses, for an IPv6 address that carries
        such an IPv4 address, and for text that is not an address.
    """
    parsed = _parse_address(address)
    if parsed is None or parsed in _NOT_PUBLIC:
        return False
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed in _NAT64:
            return is_public_address(str(ipaddress.IPv4Address(int(parsed) & 0xFFFFFFFF)))
        if parsed in _V4_COMPATIBLE or parsed.is_site_local or parsed.scope_id:
            return False
    return parsed.is_global and not (
        parsed.is_multicast or parsed.is_reserved or parsed.is_unspecified or parsed.is_loopback
    )


def is_local_name(host: str) -> bool:
    """Whether the text of *host* alone shows that it is not a public host.

    ``False`` does not prove that the host is public. Only the proxy finds
    out, when it resolves the name.

    Args:
        host (str): A normalized host.

    Returns:
        bool: ``True`` for a non-public address literal in any spelling, for a
        name without a dot, and for the reserved local suffixes.
    """
    address = _parse_address(host) or _numeric_host(host)
    if address is not None:
        return not is_public_address(str(address))
    return "." not in host or host.endswith(_LOCAL_SUFFIXES)


def is_this_machine(host: str) -> bool:
    """Whether the text of *host* alone shows that it is this machine.

    Args:
        host (str): A normalized host.

    Returns:
        bool: ``True`` for ``localhost`` and for a loopback or unspecified
        address in any spelling.
    """
    address = _parse_address(host) or _numeric_host(host)
    if address is not None:
        return address.is_loopback or address.is_unspecified
    return host == "localhost" or host.endswith(".localhost")
