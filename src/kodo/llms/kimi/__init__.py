"""Kimi (Moonshot AI) LLM plugin — K3/K2.7 Code via Kimi's OpenAI-compatible endpoint."""

from ._catalog import CATALOG_SOURCE
from ._kimi import KimiPlugin
from ._retry import RetryExhaustedError, UnrecoverableError

__all__ = [
    "CATALOG_SOURCE",
    "KimiPlugin",
    "UnrecoverableError",
    "RetryExhaustedError",
]
