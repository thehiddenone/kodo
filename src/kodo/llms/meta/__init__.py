"""Meta LLM plugin — Muse Wonder, Spark and Ember via Meta's Responses-API-compatible Model API."""

from ._catalog import CATALOG_SOURCE, MetaCatalogSource
from ._muse import MusePlugin
from ._retry import RetryExhaustedError, UnrecoverableError

__all__ = [
    "CATALOG_SOURCE",
    "MetaCatalogSource",
    "MusePlugin",
    "UnrecoverableError",
    "RetryExhaustedError",
]
