"""Meta LLM plugin — Muse Spark 1.2 via Meta's OpenAI-Responses-API-compatible Model API."""

from ._catalog import CATALOG_SOURCE
from ._muse import MusePlugin
from ._retry import RetryExhaustedError, UnrecoverableError

__all__ = [
    "CATALOG_SOURCE",
    "MusePlugin",
    "UnrecoverableError",
    "RetryExhaustedError",
]
