"""A limit on LLM time that does not count the time a request waits its turn.

A request can wait in the gateway: for another session's request on the same
local model, for the llama-server to change models, or for a rate limit to
pass. The gateway calls the plugin only once the request is admitted, so
:class:`LLMTimeLimit` wraps the plugin and lets the clock run while the
plugin's stream is open, and at no other time.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from kodo.llms import LLMPlugin, StreamEvent

__all__ = ["LLMTimeLimit"]


class LLMTimeLimit:
    """Cancels a round when the LLM time of a whole run is used up."""

    __left: float
    __scope: asyncio.Timeout | None
    __started: float | None

    def __init__(self, seconds: float) -> None:
        """Create the limit. The clock does not run yet.

        Args:
            seconds (float): LLM time for all rounds together.
        """
        self.__left = seconds
        self.__scope = None
        self.__started = None

    @asynccontextmanager
    async def round(self) -> AsyncIterator[None]:
        """Bracket one LLM round.

        Raises:
            TimeoutError: The time ran out during the round. The request was
                cancelled.
        """
        async with asyncio.timeout(None) as scope:
            self.__scope = scope
            try:
                yield
            finally:
                self.__scope = None

    def wrap(self, plugin: LLMPlugin) -> LLMPlugin:
        """*plugin*, with its streams counted against this limit.

        Args:
            plugin (LLMPlugin): The plugin to call.

        Returns:
            LLMPlugin: What to hand to the gateway.
        """
        return _TimedPlugin(plugin, self)

    def start(self) -> None:
        """Let the clock run."""
        loop = asyncio.get_running_loop()
        self.__started = loop.time()
        if self.__scope is not None:
            self.__scope.reschedule(loop.time() + max(self.__left, 0.0))

    def stop(self) -> None:
        """Stop the clock."""
        if self.__started is not None:
            self.__left -= asyncio.get_running_loop().time() - self.__started
            self.__started = None
        # An expired timeout is already cancelling the round.
        if self.__scope is not None and not self.__scope.expired():
            self.__scope.reschedule(None)


class _TimedPlugin(LLMPlugin):
    def __init__(self, inner: LLMPlugin, limit: LLMTimeLimit) -> None:
        self.__inner = inner
        self.__limit = limit

    @property
    def name(self) -> str:
        return self.__inner.name

    @property
    def supported_models(self) -> list[str]:
        return self.__inner.supported_models

    async def stream_query(self, **kwargs: Any) -> AsyncIterator[StreamEvent]:
        self.__limit.start()
        try:
            async for event in self.__inner.stream_query(**kwargs):
                yield event
        finally:
            self.__limit.stop()

    async def cancel(self, stream_id: str) -> None:
        await self.__inner.cancel(stream_id)
