"""Command screening, the part that belongs to the server (doc/COMMAND_SCREENING.md §5.7, §10).

One sandbox per server process: created with the app, tested in the background
while the server already accepts connections, and closed at shutdown. Also the
handlers of ``command_screening.get`` / ``.set`` and ``security.add_rule``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from kodo.confine import Availability, CommandConfinement, create_confinement
from kodo.llms.llamacpp import LlamaServer
from kodo.runtime import (
    COMMAND_SCREENING_KEY,
    COMMAND_SCREENING_OFF,
    COMMAND_SCREENING_ON,
    ReviewRuleError,
    command_screening_enabled,
)
from kodo.titling import titler_port

from ._config import Config, persist_user_setting
from ._connection_registry import HandlerFn, Request

__all__ = [
    "ConfinementLifetime",
    "handle_security_add_rule",
    "make_command_screening_get_handler",
    "make_command_screening_set_handler",
    "make_confinement",
]

_log = logging.getLogger(__name__)


# A request blocks the ones behind it on the same connection, and kodo-vsix gives
# up on an answer after five seconds.
_TEST_WAIT_SECONDS = 3.0


def make_confinement(config: Config) -> CommandConfinement | None:
    """Create the sandbox of this server process, not tested yet.

    Args:
        config (Config): The server's configuration.

    Returns:
        CommandConfinement | None: ``None`` for the headless server, which has
        its own posture and never screens a command (doc/HEADLESS.md §3).
    """
    if config.headless_sandbox is not None:
        return None

    def forbidden_ports() -> frozenset[int]:
        return _own_ports(config.port)

    return create_confinement(Path.home(), forbidden_ports)


def _own_ports(server_port: int) -> frozenset[int]:
    """The ports of Kōdo's own servers right now.

    A confined command never reaches them, whatever it was granted: anything
    that can open Kōdo's WebSocket could answer its own permission prompt
    (doc/COMMAND_SCREENING.md §5.4).
    """
    ports = {server_port}
    # One slot for both engines: llama-server and DwarfStar's ds4-server.
    chat = LlamaServer.get_active_llama_server()
    if chat is not None and chat.is_running:
        ports.add(chat.port)
    titler = titler_port()
    if titler is not None:
        ports.add(titler)
    return frozenset(ports)


class ConfinementLifetime:
    """Tests the sandbox once in the background, and closes it with the server."""

    __confinement: CommandConfinement
    __on_tested: Callable[[], Awaitable[None]]
    __test: asyncio.Task[None] | None

    def __init__(
        self, confinement: CommandConfinement, on_tested: Callable[[], Awaitable[None]]
    ) -> None:
        """Bind the lifetime. Tests nothing yet.

        Args:
            confinement (CommandConfinement): The sandbox of this process.
            on_tested (Callable[[], Awaitable[None]]): Awaited once the answer
                of the test is there.
        """
        self.__confinement = confinement
        self.__on_tested = on_tested
        self.__test = None

    def start(self) -> None:
        """Start the test and return at once. Must run inside the event loop."""
        self.__test = asyncio.get_running_loop().create_task(self.__run(), name="kodo-confine-test")

    async def close(self) -> None:
        """Stop a test that still runs, every confined command and the helpers."""
        if self.__test is not None:
            self.__test.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.__test
        await self.__confinement.close()

    async def __run(self) -> None:
        try:
            answer = await self.__confinement.start()
            if answer.available:
                _log.info("Commands can run in a sandbox (%s)", answer.mechanism)
            else:
                _log.info("Commands cannot run in a sandbox: %s", answer.reason)
            await self.__on_tested()
        except Exception:
            _log.exception("The test of the sandbox could not be completed")


async def _screening_payload(
    confinement: CommandConfinement | None, settings: dict[str, object]
) -> dict[str, object]:
    # `available` and `reason` describe this machine, never the setting.
    if confinement is None:
        machine = Availability(False, reason="This Kōdo server runs no commands in a sandbox.")
    else:
        # While the test runs there is no answer about the machine yet.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_TEST_WAIT_SECONDS):
                await confinement.start()
        machine = confinement.availability
    return {
        "enabled": command_screening_enabled(settings),
        "available": machine.available,
        "reason": machine.reason,
    }


def make_command_screening_get_handler(
    config: Config, confinement: CommandConfinement | None
) -> HandlerFn:
    """Build the ``command_screening.get`` handler (doc/WS_PROTOCOL.md §7.6r).

    Args:
        config (Config): Gives the current settings.
        confinement (CommandConfinement | None): The sandbox of this process.

    Returns:
        HandlerFn: The handler.
    """

    async def _handle(req: Request) -> None:
        payload = await _screening_payload(confinement, config.reload_settings())
        await req.reply({"type": "command_screening.get.ack", **payload})

    return _handle


def make_command_screening_set_handler(
    config: Config, confinement: CommandConfinement | None
) -> HandlerFn:
    """Build the ``command_screening.set`` handler (doc/WS_PROTOCOL.md §7.6r).

    Args:
        config (Config): Gives the settings back after the change.
        confinement (CommandConfinement | None): The sandbox of this process.

    Returns:
        HandlerFn: The handler.
    """

    async def _handle(req: Request) -> None:
        # Anything but an explicit `false` is the default, as on read.
        enabled = req.env.payload.get("enabled") is not False
        persist_user_setting(
            COMMAND_SCREENING_KEY, COMMAND_SCREENING_ON if enabled else COMMAND_SCREENING_OFF
        )
        payload = await _screening_payload(confinement, config.reload_settings())
        await req.reply({"type": "command_screening.set.ack", **payload})
        await req.manager.refresh_screening()

    return _handle


async def handle_security_add_rule(req: Request) -> None:
    """``security.add_rule {tool_call_id, part, scope}`` (doc/WS_PROTOCOL.md §7.7).

    Args:
        req (Request): The request; its session is resolved already.
    """
    assert req.session is not None
    payload = req.env.payload
    try:
        await req.session.engine.add_rule_from_review(
            str(payload.get("tool_call_id") or ""), payload.get("part"), payload.get("scope")
        )
    except ReviewRuleError as exc:
        await req.reply({"type": "security.add_rule.ack", "ok": False, "error": str(exc)})
        return
    await req.reply({"type": "security.add_rule.ack", "ok": True})
