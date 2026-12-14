"""Google LLM plugin — Gemini via Google's OpenAI-Chat-Completions-compatible endpoint."""

from ._catalog import CATALOG_SOURCE
from ._gemini import GeminiPlugin
from ._retry import RetryExhaustedError, UnrecoverableError

__all__ = [
    "CATALOG_SOURCE",
    "GeminiPlugin",
    "UnrecoverableError",
    "RetryExhaustedError",
]
