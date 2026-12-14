"""Re-fetching a vendor's catalog, and knowing when it is due (doc/CLOUD_CATALOG.md §8).

:func:`refresh_cloud_catalog` runs one ``fetch`` and writes the user cache. A
failure never touches the cache — the last-known-good catalog (or the shipped
snapshot) stays in effect, and a fetch that keeps no model at all counts as a
failure (a renamed vendor field must not blank every tier default) — and is
remembered in-process so the wire payload can show it
(:func:`get_cloud_catalog_status`). The API key is never logged and is
scrubbed from any error text before it is logged or returned.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from ._sources import catalog_source
from ._store import CloudCatalogStore
from ._types import CloudModelInfo

__all__ = [
    "CATALOG_RETRY_COOLDOWN_SECONDS",
    "CATALOG_TTL_SECONDS",
    "CloudCatalogRefresh",
    "CloudCatalogStatus",
    "get_cloud_catalog_status",
    "is_cloud_catalog_stale",
    "refresh_cloud_catalog",
    "refresh_cloud_catalog_in_background",
]

_log = logging.getLogger(__name__)

#: How long a fetched catalog is trusted before a refresh is due.
CATALOG_TTL_SECONDS = 12 * 3600

#: How long after a failed refresh no background refresh of the same vendor
#: starts — a key that may chat but not list models, or a network outage,
#: must not turn every LLM dispatch into a vendor request and a warning.
CATALOG_RETRY_COOLDOWN_SECONDS = 15 * 60

_FETCH_TIMEOUT_SECONDS = 30.0
_REDACTED = "***"

#: (kodo_dir, vendor) → the last refresh failure's text; cleared on success.
_last_errors: dict[tuple[Path, str], str] = {}
#: (kodo_dir, vendor) → ``time.monotonic()`` of the last failure; cleared on success.
_last_failed_at: dict[tuple[Path, str], float] = {}
#: (kodo_dir, vendor) → the start number of the newest refresh that finished,
#: so a slower, older one (a background refresh overtaken by an explicit one)
#: never overwrites its cache or status.
_last_reported: dict[tuple[Path, str], int] = {}
_attempt_numbers = itertools.count()
#: (kodo_dir, vendor) → the background refresh in flight.
_in_flight: dict[tuple[Path, str], asyncio.Task[CloudCatalogRefresh]] = {}


@dataclass(frozen=True)
class CloudCatalogRefresh:
    """The outcome of one refresh.

    Attributes:
        models: The vendor's visible enriched models after the refresh — the
            fresh fetch on success, the last-known-good catalog on failure.
        error: The failure text (API key scrubbed), ``None`` on success.
    """

    models: tuple[CloudModelInfo, ...]
    error: str | None


@dataclass(frozen=True)
class CloudCatalogStatus:
    """How current one vendor's catalog is.

    Attributes:
        fetched_at: Unix time of the fetch behind the user cache; ``None``
            while the shipped snapshot is in use.
        refresh_error: The last refresh failure in this process, if any.
    """

    fetched_at: float | None
    refresh_error: str | None


def _scrub(text: str, api_key: str) -> str:
    return text.replace(api_key, _REDACTED) if api_key else text


def get_cloud_catalog_status(vendor: str, kodo_dir: Path) -> CloudCatalogStatus:
    """How current *vendor*'s catalog is.

    Args:
        vendor (str): Vendor key.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.

    Returns:
        CloudCatalogStatus: Fetch time and last refresh error.
    """
    return CloudCatalogStatus(
        fetched_at=CloudCatalogStore(kodo_dir).read(vendor).fetched_at,
        refresh_error=_last_errors.get((kodo_dir, vendor)),
    )


def is_cloud_catalog_stale(vendor: str, kodo_dir: Path, now: float | None = None) -> bool:
    """Whether *vendor*'s catalog is due for a refresh.

    Args:
        vendor (str): Vendor key.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.
        now (float | None): The current Unix time; ``None`` reads the clock.

    Returns:
        bool: ``True`` while the snapshot is in use or the last fetch is
        older than :data:`CATALOG_TTL_SECONDS`.
    """
    fetched_at = CloudCatalogStore(kodo_dir).read(vendor).fetched_at
    if fetched_at is None:
        return True
    current = time.time() if now is None else now
    return current - fetched_at > CATALOG_TTL_SECONDS


async def refresh_cloud_catalog(
    vendor: str, api_key: str, kodo_dir: Path, timeout: float = _FETCH_TIMEOUT_SECONDS
) -> CloudCatalogRefresh:
    """Fetch *vendor*'s catalog and write it to the user cache.

    Never raises: any failure (unknown vendor, missing key, HTTP, parse,
    timeout, write, or a fetch that keeps no model at all) is logged as a
    warning — without the key — and returned as
    :attr:`CloudCatalogRefresh.error`, with the cache left untouched.

    Args:
        vendor (str): Vendor key.
        api_key (str): The vendor API key (may be empty for a source that
            is not :attr:`~kodo.llms.cloud_catalog.CloudCatalogSource.live`).
        kodo_dir (Path): The user-level ``~/.kodo`` directory.
        timeout (float): Total seconds the fetch may take.

    Returns:
        CloudCatalogRefresh: The catalog after the attempt, and the error.
    """
    store = CloudCatalogStore(kodo_dir)
    source = catalog_source(vendor)
    if source is None:
        return CloudCatalogRefresh(models=(), error=f"Unknown cloud catalog vendor {vendor!r}")
    if source.live and not api_key:
        return CloudCatalogRefresh(models=store.read(vendor).visible, error="No API key")
    key = (kodo_dir, vendor)
    attempt = next(_attempt_numbers)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            models = await asyncio.wait_for(source.fetch(api_key, session), timeout)
        if not models:
            raise ValueError(f"The {vendor} model list holds no drivable model")
        if _overtaken(key, attempt):
            return CloudCatalogRefresh(models=store.read(vendor).visible, error=None)
        store.write(vendor, models, time.time())
    except Exception as exc:  # noqa: BLE001 — every failure keeps the last-known-good catalog
        error = _scrub(f"{type(exc).__name__}: {exc}", api_key)
        _log.warning("Refreshing the %s model catalog failed: %s", vendor, error)
        if not _overtaken(key, attempt):
            _last_errors[key] = error
            _last_failed_at[key] = time.monotonic()
        return CloudCatalogRefresh(models=store.read(vendor).visible, error=error)
    _last_errors.pop(key, None)
    _last_failed_at.pop(key, None)
    catalog = store.read(vendor)
    _log.info("Refreshed the %s model catalog: %d models", vendor, len(catalog.models))
    return CloudCatalogRefresh(models=catalog.visible, error=None)


def _overtaken(key: tuple[Path, str], attempt: int) -> bool:
    """Record *attempt* as finished unless a later-started refresh already did."""
    if _last_reported.get(key, -1) > attempt:
        return True
    _last_reported[key] = attempt
    return False


def refresh_cloud_catalog_in_background(vendor: str, api_key: str, kodo_dir: Path) -> bool:
    """Start a background :func:`refresh_cloud_catalog` unless one is in flight.

    Must be called from a running event loop. The caller never awaits the
    refresh; its failure is logged by :func:`refresh_cloud_catalog` itself.
    Within :data:`CATALOG_RETRY_COOLDOWN_SECONDS` of the vendor's last failed
    refresh none is started; an explicit :func:`refresh_cloud_catalog` still
    runs, and its success lifts the cooldown.

    Args:
        vendor (str): Vendor key.
        api_key (str): The vendor API key.
        kodo_dir (Path): The user-level ``~/.kodo`` directory.

    Returns:
        bool: ``True`` when a refresh was started, ``False`` when one for the
        same vendor and directory was already running or failed too recently.
    """
    key = (kodo_dir, vendor)
    running = _in_flight.get(key)
    if running is not None and not running.done():
        return False
    failed_at = _last_failed_at.get(key)
    if failed_at is not None and time.monotonic() - failed_at < CATALOG_RETRY_COOLDOWN_SECONDS:
        return False
    task = asyncio.get_running_loop().create_task(
        refresh_cloud_catalog(vendor, api_key, kodo_dir), name=f"cloud-catalog-refresh-{vendor}"
    )
    _in_flight[key] = task
    task.add_done_callback(lambda done: _forget(key, done))
    return True


def _forget(key: tuple[Path, str], task: asyncio.Task[CloudCatalogRefresh]) -> None:
    if _in_flight.get(key) is task:
        del _in_flight[key]
