"""The filtering proxy of :mod:`kodo.confine`.

Every upstream is a server on 127.0.0.1 that the test starts. Names are
resolved by a table in the test and connections to other addresses are led to
that server, so nothing here touches the internet.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from kodo.confine import (
    DETAIL_KODO_PORT,
    DETAIL_LOCAL_ADDRESS,
    DETAIL_UNSUPPORTED,
    BlockedOperation,
    BlockSource,
    Grant,
    GrantKind,
    ProxyLimits,
    RunProxy,
)

_PUBLIC = "93.184.216.34"

type _Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def _host(target: str) -> Grant:
    return Grant(GrantKind.HOST, target)


def _local(target: str) -> Grant:
    return Grant(GrantKind.LOCAL_HOST, target)


class _Net:
    """A small fake internet: names, and one real server behind every address."""

    def __init__(self, names: dict[str, tuple[str, ...]], port: int) -> None:
        self.names = names
        self.port = port
        self.looked_up: list[str] = []
        self.connected: list[tuple[str, int]] = []

    async def resolve(self, host: str, port: int) -> tuple[str, ...]:
        self.looked_up.append(host)
        if host not in self.names:
            raise OSError("unknown name")
        return self.names[host]

    async def connect(
        self, address: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.connected.append((address, port))
        return await asyncio.open_connection("127.0.0.1", self.port)


@asynccontextmanager
async def _upstream(handler: _Handler) -> AsyncIterator[int]:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, EOFError, asyncio.CancelledError):
            await handler(reader, writer)
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


@asynccontextmanager
async def _proxy(
    net: _Net,
    *grants: Grant,
    forbidden: frozenset[int] = frozenset(),
    limits: ProxyLimits | None = None,
) -> AsyncIterator[tuple[RunProxy, int]]:
    proxy = RunProxy(
        grants,
        forbidden_ports=lambda: forbidden,
        limits=limits,
        resolver=net.resolve,
        connector=net.connect,
    )
    address = await proxy.start()
    try:
        yield proxy, address.port
    finally:
        await proxy.close()


async def _ask(port: int, request: bytes) -> bytes:
    """Send *request* and read the answer until the proxy closes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(request)
        await writer.drain()
        return await asyncio.wait_for(reader.read(), 10)
    finally:
        writer.close()


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while piece := await reader.read(65536):
        writer.write(piece)
        await writer.drain()


def _answering(answer: bytes, seen: list[bytes]) -> _Handler:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(answer)
        await writer.drain()

    return handler


_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"


async def test_refuses_and_records_everything_without_a_grant() -> None:
    net = _Net({}, 0)
    async with _proxy(net) as (proxy, port):
        connect = await _ask(port, b"CONNECT Example.com:443 HTTP/1.1\r\n\r\n")
        plain = await _ask(port, b"GET http://files.example.com/a?b HTTP/1.1\r\nHost: x\r\n\r\n")
        again = await _ask(port, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
        refused = proxy.refused

    assert all(answer.startswith(b"HTTP/1.1 403 ") for answer in (connect, plain, again))
    assert "example.com:443" in connect.decode()
    assert [(e.target, e.detail) for e in refused] == [
        ("example.com:443", "CONNECT"),
        ("files.example.com:80", "HTTP"),
    ]
    assert {(e.source, e.operation) for e in refused} == {
        (BlockSource.PROXY, BlockedOperation.NETWORK)
    }
    # The command chose the name; a lookup would already carry data out.
    assert net.looked_up == []


async def test_connect_tunnel_carries_both_directions() -> None:
    payload = bytes(range(256)) * 4096
    async with _upstream(_echo) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:443")) as (proxy, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
            head = await reader.readuntil(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 200 ")

            async def send() -> None:
                writer.write(payload)
                await writer.drain()
                writer.write_eof()

            _, echoed = await asyncio.wait_for(asyncio.gather(send(), reader.read()), 20)
            writer.close()
            assert proxy.refused == ()
    assert echoed == payload
    assert net.connected == [(_PUBLIC, 443)]


async def test_grant_covers_one_port_only() -> None:
    async with _upstream(_echo) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:443")) as (proxy, port):
            answer = await _ask(port, b"CONNECT example.com:22 HTTP/1.1\r\n\r\n")
            assert answer.startswith(b"HTTP/1.1 403 ")
            assert [e.target for e in proxy.refused] == ["example.com:22"]


async def test_plain_http_is_rewritten_for_the_server() -> None:
    seen: list[bytes] = []
    async with _upstream(_answering(_OK, seen)) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:80")) as (_, port):
            answer = await _ask(
                port,
                b"GET http://user:pw@example.com/a/b?c=d#frag HTTP/1.1\r\n"
                b"Host: other.example\r\nProxy-Authorization: Basic eA==\r\n"
                b"Connection: keep-alive, X-Hop\r\nX-Hop: 1\r\nX-Kept: 2\r\n\r\n",
            )
    assert answer.startswith(b"HTTP/1.1 200 OK\r\n") and answer.endswith(b"\r\n\r\nhi")
    head = seen[0].decode()
    assert head.startswith("GET /a/b?c=d HTTP/1.1\r\nHost: example.com\r\n")
    assert "X-Kept: 2" in head and "Connection: close" in head
    assert not any(word in head for word in ("X-Hop", "Proxy-", "other.example", "pw"))


@pytest.mark.parametrize("chunked", [False, True])
async def test_bodies_are_streamed_both_ways(chunked: bool) -> None:
    body = b"0123456789abcdef" * 20_000
    pieces = [body[i : i + 30_000] for i in range(0, len(body), 30_000)]
    framed = b"".join(b"%X;x=y\r\n%s\r\n" % (len(p), p) for p in pieces) + b"0\r\nT: 1\r\n\r\n"
    field = b"Transfer-Encoding: chunked" if chunked else b"Content-Length: %d" % len(body)
    sent = framed if chunked else body
    received: list[bytes] = []

    async def read_body(reader: asyncio.StreamReader) -> bytes:
        if not chunked:
            return await reader.readexactly(len(body))
        whole = b""
        while size := int(await reader.readuntil(b"\r\n"), 16):
            whole += (await reader.readexactly(size + 2))[:-2]
        await reader.readuntil(b"\r\n")
        return whole

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        received.append(await read_body(reader))
        writer.write(b"HTTP/1.1 200 OK\r\n" + field + b"\r\n\r\n" + sent)
        await writer.drain()
        # A server that keeps the connection open must not hold the client.
        await asyncio.sleep(30)

    async with _upstream(handler) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:80")) as (_, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)

            async def send() -> None:
                writer.write(b"POST http://example.com/ HTTP/1.1\r\n" + field + b"\r\n\r\n" + sent)
                await writer.drain()

            async def receive() -> bytes:
                head = await reader.readuntil(b"\r\n\r\n")
                assert field.split(b":")[0] in head
                return await read_body(reader)

            _, answered = await asyncio.wait_for(asyncio.gather(send(), receive()), 20)
            writer.close()
    assert received == [body]
    assert answered == body


async def test_expect_100_continue_reaches_the_client() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        await writer.drain()
        body = await reader.readexactly(4)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n" + body)

    async with _upstream(handler) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:80")) as (_, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"PUT http://example.com/ HTTP/1.1\r\nExpect: 100-continue\r\n"
                b"Content-Length: 4\r\n\r\n"
            )
            assert b" 100 " in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            writer.write(b"data")
            rest = await asyncio.wait_for(reader.read(), 10)
            writer.close()
    assert rest.endswith(b"\r\n\r\ndata")


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.1.2.3",
        "172.16.0.9",
        "192.168.1.1",
        "100.64.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "224.0.0.1",
        "::1",
        "::",
        "::ffff:127.0.0.1",
        "::ffff:93.184.216.34%eth0",
        "64:ff9b::7f00:1",
        "::7f00:1",
        "fe80::1%en0",
        "fd00:ec2::254",
        "ff02::1",
    ],
)
async def test_host_grant_never_reaches_a_local_address(address: str) -> None:
    async with _upstream(_echo) as up:
        net = _Net({"example.com": (address,)}, up)
        async with _proxy(net, _host("example.com:443"), Grant(GrantKind.NETWORK)) as (proxy, port):
            answer = await _ask(port, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            refused = proxy.refused
    assert answer.startswith(b"HTTP/1.1 403 ")
    assert net.connected == []
    assert [(e.target, e.detail) for e in refused] == [("example.com:443", DETAIL_LOCAL_ADDRESS)]


async def test_only_the_checked_public_address_of_a_mixed_name_is_used() -> None:
    async with _upstream(_answering(_OK, [])) as up:
        net = _Net({"example.com": ("127.0.0.1", "2606:2800:220:1::1", _PUBLIC)}, up)
        async with _proxy(net, _host("example.com:80")) as (_, port):
            answer = await _ask(port, b"GET http://example.com HTTP/1.1\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert net.connected == [("2606:2800:220:1::1", 80)]


async def test_local_host_grant_opens_exactly_that_port() -> None:
    async with _upstream(_answering(_OK, [])) as up:
        net = _Net({"localhost": ("127.0.0.1",)}, up)
        async with _proxy(net, _local(f"localhost:{up}")) as (proxy, port):
            granted = await _ask(port, b"GET http://localhost:%d/ HTTP/1.1\r\n\r\n" % up)
            other = await _ask(port, b"GET http://localhost:%d/ HTTP/1.1\r\n\r\n" % (up ^ 1))
            assert [e.target for e in proxy.refused] == [f"localhost:{up ^ 1}"]
    assert granted.startswith(b"HTTP/1.1 200 ")
    assert other.startswith(b"HTTP/1.1 403 ")


async def test_local_host_grant_does_not_open_a_public_address() -> None:
    net = _Net({"box.local": (_PUBLIC,)}, 0)
    async with _proxy(net, _local("box.local:80")) as (_, port):
        answer = await _ask(port, b"GET http://box.local/ HTTP/1.1\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 403 ")
    assert net.connected == []


@pytest.mark.parametrize(
    "host, address",
    [
        ("localhost", "127.0.0.1"),
        ("127.0.0.1", "127.0.0.1"),
        ("127.1", "127.0.0.1"),
        ("[::1]", "::1"),
        ("rebound.example.com", "127.0.0.1"),
        ("lan-box.example.com", "192.168.1.5"),
    ],
)
async def test_forbidden_port_stays_closed_whatever_is_granted(host: str, address: str) -> None:
    net = _Net({host.strip("[]"): (address,)}, 0)
    target = f"{host}:8042"
    grants = (_local(target), _host(target), Grant(GrantKind.NETWORK))
    async with _proxy(net, *grants, forbidden=frozenset({8042})) as (proxy, port):
        answer = await _ask(port, f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        assert [e.detail for e in proxy.refused] == [DETAIL_KODO_PORT]
    assert answer.startswith(b"HTTP/1.1 403 ")
    assert net.connected == []


async def test_forbidden_port_number_on_a_public_host_is_an_ordinary_port() -> None:
    async with _upstream(_answering(_OK, [])) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        grants = (_host("example.com:8042"),)
        async with _proxy(net, *grants, forbidden=frozenset({8042})) as (_, port):
            answer = await _ask(port, b"GET http://example.com:8042/ HTTP/1.1\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 200 ")


async def test_network_grant_opens_every_public_host() -> None:
    async with _upstream(_answering(_OK, [])) as up:
        net = _Net({"anything.example": (_PUBLIC,)}, up)
        async with _proxy(net, Grant(GrantKind.NETWORK)) as (_, port):
            answer = await _ask(port, b"GET http://anything.example/ HTTP/1.1\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 200 ")


async def test_other_schemes_are_recorded_as_unsupported() -> None:
    net = _Net({"example.com": (_PUBLIC,)}, 0)
    async with _proxy(net, _host("example.com:21")) as (proxy, port):
        answer = await _ask(port, b"GET ftp://example.com/x HTTP/1.1\r\n\r\n")
        assert [(e.target, e.detail) for e in proxy.refused] == [
            ("example.com:21", DETAIL_UNSUPPORTED)
        ]
    assert answer.startswith(b"HTTP/1.1 403 ")


@pytest.mark.parametrize(
    "request_bytes",
    [
        b"GET /origin-form HTTP/1.1\r\nHost: example.com\r\n\r\n",
        b"nonsense\r\n\r\n",
        b"GET http://example.com/ HTTP/2.0\r\n\r\n",
        b"CONNECT example.com HTTP/1.1\r\n\r\n",
        b"CONNECT example.com:99999 HTTP/1.1\r\n\r\n",
        b"CONNECT a b:443 HTTP/1.1\r\n\r\n",
        b"CONNECT ex_\xc3\xa9.com:443 HTTP/1.1\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nBad Header: x\r\n\r\n",
        b"GET http://example.com/ HTTP/1.1\r\nA: x\r\n folded\r\n\r\n",
        b"POST http://example.com/ HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
        b"POST http://example.com/ HTTP/1.1\r\nContent-Length: +1\r\n\r\n",
        b"POST http://example.com/ HTTP/1.1\r\nContent-Length: 1\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n",
        b"POST http://example.com/ HTTP/1.1\r\nTransfer-Encoding: gzip\r\n\r\n",
    ],
)
async def test_malformed_requests_get_400(request_bytes: bytes) -> None:
    net = _Net({"example.com": (_PUBLIC,)}, 0)
    async with _proxy(net, _host("example.com:80"), _host("example.com:443")) as (_, port):
        answer = await _ask(port, request_bytes)
    assert answer.startswith(b"HTTP/1.1 400 ")
    assert net.connected == []


async def test_unreachable_and_silent_servers_give_502() -> None:
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")

    async with _upstream(hang_up) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:80"), _host("gone.example:80")) as (proxy, port):
            silent = await _ask(port, b"GET http://example.com/ HTTP/1.1\r\n\r\n")
            unknown = await _ask(port, b"GET http://gone.example/ HTTP/1.1\r\n\r\n")
            assert proxy.refused == ()
    assert silent.startswith(b"HTTP/1.1 502 ")
    assert unknown.startswith(b"HTTP/1.1 502 ")


async def test_head_size_and_time_are_limited() -> None:
    limits = ProxyLimits(head_bytes=2048, head_seconds=0.2)
    async with _proxy(_Net({}, 0), limits=limits) as (_, port):
        long = await _ask(port, b"GET http://a.example/ HTTP/1.1\r\nX: " + b"a" * 9000)
        slow = await _ask(port, b"GET http://a.example/ HTT")
    assert long.startswith(b"HTTP/1.1 431 ")
    assert slow.startswith(b"HTTP/1.1 408 ")


async def test_connections_and_recorded_refusals_are_limited() -> None:
    limits = ProxyLimits(connections=2, refusals=3)
    async with _proxy(_Net({}, 0), limits=limits) as (proxy, port):
        idle = [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
        await asyncio.sleep(0.1)
        with contextlib.suppress(OSError):
            assert await _ask(port, b"CONNECT a.example:443 HTTP/1.1\r\n\r\n") == b""
        assert proxy.refused == ()
        for _, writer in idle:
            writer.close()
        await asyncio.sleep(0.1)
        for number in range(6):
            await _ask(port, b"CONNECT h%d.example:443 HTTP/1.1\r\n\r\n" % number)
        assert len(proxy.refused) == 3


async def test_close_ends_open_tunnels_and_leaves_no_task() -> None:
    before = asyncio.all_tasks()
    proxy: RunProxy
    async with _upstream(_echo) as up:
        net = _Net({"example.com": (_PUBLIC,)}, up)
        async with _proxy(net, _host("example.com:443")) as (proxy, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            await reader.readuntil(b"\r\n\r\n")
        with contextlib.suppress(OSError):
            assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        await proxy.close()  # a second close is harmless
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.05)
    assert asyncio.all_tasks() - before == set()


@pytest.mark.skipif(sys.platform == "win32", reason="no Unix sockets in asyncio on Windows")
async def test_listens_on_a_unix_socket() -> None:
    # A socket path must be short, which pytest's tmp_path is not.
    folder = Path(tempfile.mkdtemp(prefix="kp-"))
    try:
        proxy = RunProxy(forbidden_ports=frozenset)
        address = await proxy.start(str(folder / "p.sock"))
        assert (address.port, address.socket_path) == (0, str(folder / "p.sock"))
        assert (folder / "p.sock").stat().st_mode & 0o077 == 0
        reader, writer = await asyncio.open_unix_connection(address.socket_path)
        writer.write(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
        assert (await asyncio.wait_for(reader.read(), 5)).startswith(b"HTTP/1.1 403 ")
        writer.close()
        await proxy.close()
        assert list(folder.iterdir()) == []
        assert [e.target for e in proxy.refused] == ["example.com:443"]
    finally:
        shutil.rmtree(folder)


async def test_system_resolver_and_connector_reach_a_granted_local_port() -> None:
    """The defaults work: only the name "localhost" is looked up."""
    async with _upstream(_answering(_OK, [])) as up:
        proxy = RunProxy([_local(f"localhost:{up}")], forbidden_ports=frozenset)
        address = await proxy.start()
        answer = await _ask(address.port, b"GET http://localhost:%d/ HTTP/1.1\r\n\r\n" % up)
        await proxy.close()
    assert answer.startswith(b"HTTP/1.1 200 ")
