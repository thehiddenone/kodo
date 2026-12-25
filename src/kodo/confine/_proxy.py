"""The filtering HTTP proxy of one confined run (doc/COMMAND_SCREENING.md §5.4).

Neither sandbox can permit one host and block the rest, so a confined command
may reach exactly one address: this proxy, which runs in the server, outside
the sandbox. It handles ``CONNECT`` and plain HTTP in absolute form, refuses
everything by default, and records what it refused. That record is the only
place a host name comes from.

A refused name is never resolved. A lookup would already carry data out: the
command chooses the name, and the owner of its domain sees the query.

``network`` grant: it removes the sandbox's own network block, so a program can
connect directly. The confiner may still set the proxy variables. For that case
the proxy then permits every public host. A local address still needs a
``local_host`` grant here.

What bounds a command that tries to exhaust the server: the number of open
connections, the size of a request head, the time to send one, the time to
resolve and connect, and the number of recorded refusals. A body may be of any
length, because a download is a normal thing to grant; it is passed on in
pieces and never collected. A tunnel has no time limit of its own. It ends with
the run, which has one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import socket
import sys
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from ._address import (
    format_host_port,
    is_public_address,
    is_this_machine,
    normalize_host_port,
    split_host_port,
)
from ._confiner import ProxyAddress
from ._lists import clip_target
from ._model import BlockedAction, BlockedOperation, BlockSource, Grant, GrantKind

__all__ = [
    "DETAIL_KODO_PORT",
    "DETAIL_LOCAL_ADDRESS",
    "DETAIL_UNSUPPORTED",
    "Connector",
    "ProxyLimits",
    "Resolver",
    "RunProxy",
]

_log = logging.getLogger(__name__)

type Resolver = Callable[[str, int], Awaitable[tuple[str, ...]]]
type Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

#: ``detail`` of a refused request whose granted name led to a local address.
DETAIL_LOCAL_ADDRESS = "the name leads to a loopback, link-local or private address"
#: ``detail`` of a refused request for a port that is never opened.
DETAIL_KODO_PORT = "a port that belongs to Kōdo itself"
#: ``detail`` of a request in a protocol that the proxy cannot carry.
DETAIL_UNSUPPORTED = "the proxy carries only http and https"

# ``detail`` of an ordinary refusal: how the program asked.
_PROTOCOLS = ("CONNECT", "HTTP")

_PIECE = 64 * 1024
_MAX_CHUNK_LINE = 1024
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_TARGET = re.compile(r"[\x21-\x7e]+")
_LENGTH = re.compile(r"[0-9]{1,18}")
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,15})[ \t]*(?:;[^\r\n]*)?\r\n")
_STATUS_LINE = re.compile(r"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?")
_DEFAULT_PORTS = {"http": 80, "https": 443, "ftp": 21, "ws": 80, "wss": 443}

# Headers that concern one connection only. This proxy closes every
# connection after one plain HTTP exchange, so none of them is passed on.
_PER_CONNECTION = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "upgrade",
    }
)
_FRAMING = frozenset({"content-length", "transfer-encoding"})

type _Headers = list[tuple[str, str]]


@dataclass(frozen=True)
class ProxyLimits:
    """What one confined run may use of the server.

    Attributes:
        connections (int): Open client connections at a time.
        head_bytes (int): Size of a request head or a response head.
        head_seconds (float): Time a client has to send its request head.
        resolve_seconds (float): Time for one name lookup.
        connect_seconds (float): Time to connect to one address.
        half_closed_seconds (float): Time the other direction of a tunnel may
            stay open after one side has finished sending.
        refusals (int): Distinct refused targets that are recorded.
    """

    connections: int = 128
    head_bytes: int = 64 * 1024
    head_seconds: float = 30.0
    resolve_seconds: float = 15.0
    connect_seconds: float = 15.0
    half_closed_seconds: float = 120.0
    refusals: int = 100


class _HttpError(Exception):
    """A request that gets an error answer instead of a connection."""

    def __init__(self, status: str, text: str) -> None:
        super().__init__(text)
        self.status = status
        self.text = text


class _SystemResolver:
    """Name lookups on a few threads of their own.

    ``getaddrinfo`` cannot be cancelled. On the event loop's shared threads a
    command that asks for many slow names could block every other user of them.
    """

    __pool: ThreadPoolExecutor

    def __init__(self) -> None:
        self.__pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kodo-confine-dns")

    async def __call__(self, host: str, port: int) -> tuple[str, ...]:
        def look_up() -> tuple[str, ...]:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            return tuple(dict.fromkeys(str(entry[4][0]) for entry in found))

        return await asyncio.get_running_loop().run_in_executor(self.__pool, look_up)

    def close(self) -> None:
        self.__pool.shutdown(wait=False, cancel_futures=True)


async def _connect(address: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(address, port, limit=_PIECE)


def _is_own_address(address: str) -> bool:
    # Only an address of this machine can be bound. No packet is sent.
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind((address, 0))
        except OSError:
            return False
    return True


class RunProxy:
    """The proxy of one confined run, with a listening address of its own."""

    __hosts: frozenset[str]
    __local_hosts: frozenset[str]
    __any_public: bool
    __forbidden_ports: Callable[[], frozenset[int]]
    __limits: ProxyLimits
    __resolver: Resolver
    __own_resolver: _SystemResolver | None
    __connector: Connector
    __server: asyncio.Server | None
    __socket_path: str
    __tasks: set[asyncio.Task[None]]
    __refused: dict[str, BlockedAction]

    def __init__(
        self,
        grants: Iterable[Grant] = (),
        *,
        forbidden_ports: Callable[[], frozenset[int]],
        limits: ProxyLimits | None = None,
        resolver: Resolver | None = None,
        connector: Connector | None = None,
    ) -> None:
        """Create the proxy without starting it.

        Args:
            grants (Iterable[Grant]): What the run was granted. Only ``host``,
                ``local_host`` and ``network`` matter here.
            forbidden_ports (Callable[[], frozenset[int]]): Ports of this
                machine that are never opened, whatever the grants say. Asked
                again for every request, because a llama-server can start later.
            limits (ProxyLimits | None): Replaces the default limits.
            resolver (Resolver | None): Replaces the system's name lookup.
            connector (Connector | None): Replaces the outgoing connection.
        """
        held = tuple(grants)
        self.__hosts = frozenset(
            normalize_host_port(grant.target) for grant in held if grant.kind is GrantKind.HOST
        ) - {""}
        self.__local_hosts = frozenset(
            normalize_host_port(grant.target)
            for grant in held
            if grant.kind is GrantKind.LOCAL_HOST
        ) - {""}
        self.__any_public = any(grant.kind is GrantKind.NETWORK for grant in held)
        self.__forbidden_ports = forbidden_ports
        self.__limits = limits or ProxyLimits()
        self.__own_resolver = _SystemResolver() if resolver is None else None
        self.__resolver = resolver or self.__own_resolver or _SystemResolver()
        self.__connector = connector or _connect
        self.__server = None
        self.__socket_path = ""
        self.__tasks = set()
        self.__refused = {}

    @property
    def refused(self) -> tuple[BlockedAction, ...]:
        """Every refused target once, in the order it was first refused."""
        return tuple(self.__refused.values())

    async def start(self, socket_path: str = "") -> ProxyAddress:
        """Start listening.

        Args:
            socket_path (str): Where to create a Unix socket. Empty for a free
                port on ``127.0.0.1``.

        Returns:
            ProxyAddress: The address of this run's proxy.
        """
        if socket_path:
            if sys.platform == "win32":
                raise OSError("Windows has no Unix sockets for the proxy")
            self.__server = await asyncio.start_unix_server(
                self.__accept, socket_path, limit=self.__limits.head_bytes
            )
            self.__socket_path = socket_path
            os.chmod(socket_path, 0o600)
            return ProxyAddress(socket_path=socket_path)
        self.__server = await asyncio.start_server(
            self.__accept, "127.0.0.1", 0, limit=self.__limits.head_bytes
        )
        return ProxyAddress(port=int(self.__server.sockets[0].getsockname()[1]))

    async def close(self) -> None:
        """Stop listening, end every open connection, and wait for both."""
        server, self.__server = self.__server, None
        if server is not None:
            server.close()
        # A connection that was accepted just before the close still gets a
        # task on the next turn of the loop, hence the loop here.
        await asyncio.sleep(0)
        while self.__tasks:
            tasks = tuple(self.__tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.__own_resolver is not None:
            self.__own_resolver.close()
        if self.__socket_path:
            Path(self.__socket_path).unlink(missing_ok=True)
            self.__socket_path = ""

    # -- one connection -----------------------------------------------------

    def __accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.__server is None or len(self.__tasks) >= self.__limits.connections:
            writer.transport.abort()
            return
        task = asyncio.get_running_loop().create_task(self.__serve(reader, writer))
        self.__tasks.add(task)
        task.add_done_callback(self.__tasks.discard)

    async def __serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                await self.__handle(reader, writer)
            except _HttpError as exc:
                await _answer(writer, exc)
            await _finish(reader, writer)
        except (OSError, EOFError, asyncio.LimitOverrunError):
            _log.debug("confined run: a proxy connection broke off", exc_info=True)
        except Exception:
            _log.exception("confined run: the proxy failed on a request")
        finally:
            # Does nothing after a clean finish. After a cancellation, or when
            # the client does not read its answer, nothing may stay open.
            writer.transport.abort()

    async def __handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(self.__limits.head_seconds):
                raw = await reader.readuntil(b"\r\n\r\n")
        except TimeoutError:
            raise _HttpError("408 Request Timeout", "The request head took too long.") from None
        except asyncio.LimitOverrunError:
            raise _HttpError(
                "431 Request Header Fields Too Large", "The request head is too long."
            ) from None
        request_line, headers = _parse_head(raw)
        method, target, version = _parse_request_line(request_line)
        if method == "CONNECT":
            endpoint = split_host_port(target)
            if endpoint is None:
                raise _HttpError("400 Bad Request", "CONNECT needs a valid host:port.")
            up_reader, up_writer = await self.__open(*endpoint, protocol="CONNECT")
            try:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await self.__tunnel(reader, writer, up_reader, up_writer)
            finally:
                up_writer.transport.abort()
            return
        host, port, path = self.__parse_absolute(target)
        length = _request_body(version, headers)
        up_reader, up_writer = await self.__open(host, port, protocol="HTTP")
        try:
            authority = format_host_port(host, port)
            passed = [("Host", authority.removesuffix(":80")), *_forwarded(headers, {"host"})]
            up_writer.write(_build_head(f"{method} {path} {version}", passed))
            await up_writer.drain()
            await _exchange(method, length, reader, writer, up_reader, up_writer)
        finally:
            up_writer.transport.abort()

    def __parse_absolute(self, target: str) -> tuple[str, int, str]:
        scheme, separator, rest = target.partition("://")
        scheme = scheme.lower()
        if not separator or not re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme):
            raise _HttpError(
                "400 Bad Request", "This is a proxy: send CONNECT or an absolute http:// URL."
            )
        cut = re.search(r"[/?#]", rest)
        authority, path = (rest[: cut.start()], rest[cut.start() :]) if cut else (rest, "")
        endpoint = split_host_port(authority.rpartition("@")[2], _DEFAULT_PORTS.get(scheme, 0))
        if endpoint is None:
            raise _HttpError("400 Bad Request", "The URL names no valid host and port.")
        if scheme != "http":
            self.__refuse(format_host_port(*endpoint), DETAIL_UNSUPPORTED)
        path = path.partition("#")[0]
        return *endpoint, path if path.startswith("/") else f"/{path}"

    # -- what may be reached ------------------------------------------------

    def __refuse(self, target: str, detail: str) -> NoReturn:
        if target not in self.__refused and len(self.__refused) < self.__limits.refusals:
            self.__refused[target] = BlockedAction(
                source=BlockSource.PROXY,
                operation=BlockedOperation.NETWORK,
                target=clip_target(target),
                detail=detail,
            )
        why = f" Reason: {detail}." if detail not in _PROTOCOLS else ""
        raise _HttpError(
            "403 Forbidden", f"Kōdo's sandbox blocked the connection to {target}.{why}"
        )

    async def __open(
        self, host: str, port: int, protocol: str
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to a permitted target, or raise the answer for a refused one."""
        target = format_host_port(host, port)
        if is_this_machine(host) and port in self.__forbidden_ports():
            self.__refuse(target, DETAIL_KODO_PORT)
        public_ok = self.__any_public or target in self.__hosts
        local_ok = target in self.__local_hosts
        if not public_ok and not local_ok:
            self.__refuse(target, protocol)
        try:
            async with asyncio.timeout(self.__limits.resolve_seconds):
                found = await self.__resolver(host, port)
        except (OSError, UnicodeError):  # TimeoutError is an OSError
            raise _HttpError("502 Bad Gateway", f"The name {host} was not found.") from None
        usable: list[str] = []
        reason = ""
        for address in found:
            is_public = is_public_address(address)
            if port in self.__forbidden_ports() and (not is_public or _is_own_address(address)):
                reason = DETAIL_KODO_PORT
            elif is_public and public_ok or not is_public and local_ok:
                usable.append(address)
            elif not is_public:
                reason = reason or DETAIL_LOCAL_ADDRESS
            else:
                reason = reason or protocol
        if not usable:
            if reason:
                self.__refuse(target, reason)
            raise _HttpError("502 Bad Gateway", f"The name {host} has no address.")
        for address in usable:
            try:
                async with asyncio.timeout(self.__limits.connect_seconds):
                    return await self.__connector(address, port)
            except OSError:
                continue
        raise _HttpError("502 Bad Gateway", f"No connection to {target}.")

    async def __tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> None:
        async with _Group() as group:
            both = {
                group.add(_pump(reader, up_writer)),
                group.add(_pump(up_reader, writer)),
            }
            done, waiting = await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
            if waiting and all(task.exception() is None for task in done):
                await asyncio.wait(waiting, timeout=self.__limits.half_closed_seconds)


class _Group:
    """Tasks that never outlive the block that started them.

    ``asyncio.TaskGroup`` waits for every task; here the rest is cancelled as
    soon as the block is left.
    """

    def __init__(self) -> None:
        self.__tasks: list[asyncio.Task[None]] = []

    def add(self, work: Coroutine[object, object, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(work)
        self.__tasks.append(task)
        return task

    async def __aenter__(self) -> _Group:
        return self

    async def __aexit__(self, *_: object) -> None:
        for task in self.__tasks:
            task.cancel()
        await asyncio.gather(*self.__tasks, return_exceptions=True)


# -- HTTP/1.x, as much of it as a proxy needs --------------------------------


def _parse_head(raw: bytes) -> tuple[str, _Headers]:
    first, *lines = raw[:-4].decode("latin-1").split("\r\n")
    headers: _Headers = []
    for line in lines:
        name, colon, value = line.partition(":")
        # A bare CR or LF, or a folded line, is read differently by different
        # servers, and such a difference is how requests get smuggled.
        if not colon or not _TOKEN.fullmatch(name) or re.search(r"[\r\n\0]", value):
            raise _HttpError("400 Bad Request", "The request has a malformed header.")
        headers.append((name, value.strip(" \t")))
    return first, headers


def _parse_request_line(line: str) -> tuple[str, str, str]:
    parts = line.split(" ")
    if (
        len(parts) != 3
        or not _TOKEN.fullmatch(parts[0])
        or not _TARGET.fullmatch(parts[1])
        or parts[2] not in ("HTTP/1.0", "HTTP/1.1")
    ):
        raise _HttpError("400 Bad Request", "The request line is malformed.")
    return parts[0], parts[1], parts[2]


def _values(headers: _Headers, name: str) -> list[str]:
    """Every comma-separated element of the header *name*, lower case."""
    return [
        part.strip().lower()
        for key, value in headers
        if key.lower() == name
        for part in value.split(",")
        if part.strip()
    ]


def _content_length(headers: _Headers) -> int | None:
    lengths = set(_values(headers, "content-length"))
    if not lengths:
        return None
    text = lengths.pop()
    if lengths or not _LENGTH.fullmatch(text):
        raise _HttpError("400 Bad Request", "The Content-Length is not valid.")
    return int(text)


def _request_body(version: str, headers: _Headers) -> int | None:
    """The length of the request body, or ``None`` when it is chunked."""
    codings = _values(headers, "transfer-encoding")
    length = _content_length(headers)
    if not codings:
        return length or 0
    if codings != ["chunked"] or length is not None or version == "HTTP/1.0":
        raise _HttpError("400 Bad Request", "The request body has no clear length.")
    return None


def _forwarded(headers: _Headers, without: set[str]) -> _Headers:
    named = set(_values(headers, "connection")) - _FRAMING
    dropped = _PER_CONNECTION | named | without
    return [(name, value) for name, value in headers if name.lower() not in dropped]


def _build_head(first: str, headers: _Headers) -> bytes:
    lines = [first, *(f"{name}: {value}" for name, value in headers), "Connection: close"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def _answer(writer: asyncio.StreamWriter, error: _HttpError) -> None:
    body = f"{error.text}\n".encode()
    head = [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(body)))]
    writer.write(_build_head(f"HTTP/1.1 {error.status}", head) + body)
    await writer.drain()


async def _finish(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    # Closing while the client still sends makes the system throw away the
    # answer it has not read yet, so read a little of what is left first.
    with contextlib.suppress(OSError):  # TimeoutError is one
        if writer.can_write_eof():
            writer.write_eof()
        async with asyncio.timeout(1.0):
            for _ in range(16):
                if not await reader.read(_PIECE):
                    break
    writer.close()
    with contextlib.suppress(OSError):
        async with asyncio.timeout(1.0):
            await writer.wait_closed()


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while piece := await reader.read(_PIECE):
        writer.write(piece)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, length: int) -> None:
    left = length
    while left:
        piece = await reader.read(min(left, _PIECE))
        if not piece:
            raise EOFError("the body ended early")
        writer.write(piece)
        await writer.drain()
        left -= len(piece)


async def _copy_chunked(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while True:
        line = await reader.readuntil(b"\r\n")
        match = _CHUNK_SIZE.fullmatch(line) if len(line) <= _MAX_CHUNK_LINE else None
        if match is None:
            raise EOFError("a malformed chunk")
        size = int(match[1], 16)
        writer.write(b"%x\r\n" % size)
        if size == 0:
            break
        await _copy(reader, writer, size)
        if await reader.readexactly(2) != b"\r\n":
            raise EOFError("a malformed chunk")
        writer.write(b"\r\n")
    # Trailers say nothing that a client needs, so they are read and dropped.
    left = _PIECE
    while (line := await reader.readuntil(b"\r\n")) != b"\r\n":
        left -= len(line)
        if left < 0:
            raise EOFError("the trailers are too long")
    writer.write(b"\r\n")
    await writer.drain()


async def _send_body(
    length: int | None, reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter
) -> None:
    if length is None:
        await _copy_chunked(reader, up_writer)
    else:
        await _copy(reader, up_writer, length)


async def _exchange(
    method: str,
    length: int | None,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    up_reader: asyncio.StreamReader,
    up_writer: asyncio.StreamWriter,
) -> None:
    """Pass one request body and one response on, both at the same time."""
    async with _Group() as group:
        sending = group.add(_send_body(length, reader, up_writer))
        receiving = group.add(_relay_response(method, up_reader, writer))
        await asyncio.wait({sending, receiving}, return_when=asyncio.FIRST_COMPLETED)
        # A server may answer and close before it has read the whole body, so
        # a failed write to it does not end the exchange. A body that breaks
        # off on the client's side does: the server would wait for the rest.
        if sending.done() and isinstance(sending.exception(), EOFError):
            return
        await receiving


async def _relay_response(
    method: str, up_reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    while True:
        try:
            raw = await up_reader.readuntil(b"\r\n\r\n")
            status_line, headers = _parse_head(raw)
        except (OSError, EOFError, asyncio.LimitOverrunError, _HttpError):
            raise _HttpError("502 Bad Gateway", "The server sent no valid answer.") from None
        match = _STATUS_LINE.fullmatch(status_line)
        if match is None:
            raise _HttpError("502 Bad Gateway", "The server sent no valid answer.")
        status = int(match[1])
        if status >= 200 or status == 101:
            break
        writer.write(raw)  # "100 Continue" and the like: the real answer follows
        await writer.drain()
    codings = _values(headers, "transfer-encoding")
    length = None if codings else _response_length(headers)
    writer.write(
        _build_head(status_line, _forwarded(headers, {"content-length"} if codings else set()))
    )
    await writer.drain()
    if method == "HEAD" or status in (101, 204, 304):
        return
    if codings and codings[-1] == "chunked":
        await _copy_chunked(up_reader, writer)
    elif length is not None:
        await _copy(up_reader, writer, length)
    else:
        while piece := await up_reader.read(_PIECE):
            writer.write(piece)
            await writer.drain()


def _response_length(headers: _Headers) -> int | None:
    try:
        return _content_length(headers)
    except _HttpError:
        raise _HttpError("502 Bad Gateway", "The server sent no valid answer.") from None
