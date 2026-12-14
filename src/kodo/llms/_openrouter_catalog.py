"""Dynamic OpenRouter model catalog — fetched, not compiled in.

The seven direct vendors' models live in the cloud model catalog
(:mod:`kodo.llms.cloud_catalog`, doc/CLOUD_CATALOG.md). OpenRouter is an
aggregator with 400+ models (as of 2026-12-13) across many upstream
providers, with per-model pricing/context-length/reasoning metadata that
changes over time, and keeps this catalog of its own instead. This module owns
fetching OpenRouter's own public catalog (``GET
https://openrouter.ai/api/v1/models``, no API key required, following
``links.next`` while the API pages) and caching it to
``~/.kodo/etc/openrouter-models.json`` — the same directory
:mod:`kodo.llms.local_registry` uses for its own JSON-backed registry file —
serving it back synchronously for the Cloud AI Settings webview's searchable
model picker, for the OpenRouter plugin's per-model reasoning request shape,
and for context-window lookups elsewhere in this package.

Every fact here comes from that API (doc/CLOUD_CATALOG.md D3: OpenRouter's
catalog is a data source for OpenRouter itself only); Kōdo keeps no table for
OpenRouter models. The fetch keeps only the models Kōdo can drive
(:func:`is_drivable_openrouter_model`) and records each one's ``expiration_date``; a model with
one is hidden from the picker (:attr:`OpenRouterModelInfo.deprecated`, the D1
rule) but still resolvable by id.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import aiohttp

__all__ = [
    "OPENROUTER_CATALOG_SCHEMA",
    "OPENROUTER_REASONING_EFFORTS",
    "OpenRouterModelInfo",
    "get_openrouter_catalog",
    "get_openrouter_model",
    "is_drivable_openrouter_model",
    "parse_openrouter_model",
    "refresh_openrouter_catalog",
    "run_openrouter_catalog_refresh_loop",
]

_log = logging.getLogger(__name__)

_MODELS_URL = "https://openrouter.ai/api/v1/models"
_CACHE_RELATIVE_PATH = ("etc", "openrouter-models.json")

#: How long a cached catalog is trusted before the background refresh loop
#: re-fetches it — a kodo-server process can run for days, and OpenRouter
#: adds/retires models and updates pricing on its own schedule.
_CATALOG_TTL_SECONDS = 12 * 60 * 60

#: Upper bound on ``links.next`` hops in one refresh, so a server that keeps
#: answering with a next link cannot hold the refresh forever; reaching it
#: fails the refresh rather than caching a partial list. One page held all
#: 466 models on 2026-12-13.
_MAX_PAGES = 50

#: Version of the cache file layout. ``2`` added the drivable filter and the
#: reasoning/output/expiry/router fields. A file without ``schema`` (written before
#: ``2``) is still read, with those fields at their "unknown" values, until
#: the next refresh rewrites it; a file with any other schema is ignored.
OPENROUTER_CATALOG_SCHEMA = 2

#: OpenRouter's unified ``reasoning.effort`` vocabulary, lowest first
#: (https://openrouter.ai/docs/guides/best-practices/reasoning-tokens:
#: ``"effort": "high", // Can be "max", "xhigh", "high", "medium", "low",
#: "minimal" or "none"``). A model's ``supported_efforts`` is a subset.
OPENROUTER_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

#: The chat endpoint the plugin streams from; a model must list it.
_CHAT_ENDPOINT = "/api/v1/chat/completions"


@dataclass(frozen=True)
class OpenRouterModelInfo:
    """One model from OpenRouter's own catalog.

    Attributes:
        id: OpenRouter model id — also the value sent as the request
            ``model`` — e.g. ``"anthropic/claude-sonnet-5"``, or the special
            router pseudo-model ``"openrouter/auto"``.
        name: Human-readable display name.
        context_length: Maximum input context in tokens, the API's
            ``context_length``; ``0`` if unknown. For a :attr:`router` it is
            the largest window of any model the router may pick, an upper
            bound rather than the window of the model that answers.
        price_prompt / price_completion / price_cache_read / price_cache_write:
            USD per token, the base rates (``pricing.overrides`` above a
            prompt size are not kept: cost is billed from ``usage.cost``).
            ``openrouter/auto``'s own catalog entry reports ``-1`` for
            ``price_prompt``/``price_completion`` — its real per-token cost
            depends on whichever model it routes a given request to, so it
            must never be priced from this table (see
            ``Usage.provider_reported_cost``).
        supports_reasoning: Whether this model's own ``supported_parameters``
            lists ``"reasoning"``.
        max_completion_tokens: ``top_provider.max_completion_tokens``, the
            longest response the top provider allows; ``0`` if unknown.
        reasoning_efforts: The ``reasoning.effort`` values the model accepts,
            lowest first (:data:`OPENROUTER_REASONING_EFFORTS` order,
            ``"none"`` included when the model lets reasoning be disabled).
            ``None`` when it accepts every value: the API sent
            ``supported_efforts: null``, or a reasoning model has no
            ``reasoning`` object (the routers). ``()`` when the model takes no
            effort: no reasoning support, or a reasoning model whose
            ``reasoning`` object omits ``supported_efforts`` (reasoning can
            only be switched on).
        reasoning_default: ``reasoning.default_effort``; ``""`` if none.
        reasoning_mandatory: ``reasoning.mandatory`` — the model always
            reasons and rejects ``effort: "none"``.
        expiration_date: ``expiration_date``, the ISO date OpenRouter retires
            the model; ``""`` when not deprecated.
        alias_target: ``alias_target.slug`` for an alias id such as
            ``"~anthropic/claude-sonnet-latest"``; ``""`` otherwise.
        router: Whether the entry is a router pseudo-model that picks a
            different model per request (``architecture.tokenizer ==
            "Router"`` and no ``alias_target``, e.g. ``openrouter/auto``,
            ``openrouter/free``). An alias also reports tokenizer
            ``"Router"`` but always resolves to its one ``alias_target``, so
            it is not a router.
    """

    id: str
    name: str
    context_length: int
    price_prompt: float
    price_completion: float
    price_cache_read: float
    price_cache_write: float
    supports_reasoning: bool
    max_completion_tokens: int = 0
    reasoning_efforts: tuple[str, ...] | None = ()
    reasoning_default: str = ""
    reasoning_mandatory: bool = False
    expiration_date: str = ""
    alias_target: str = ""
    router: bool = False

    @property
    def deprecated(self) -> bool:
        """Whether OpenRouter has set a retirement date: hidden from pickers, still resolvable."""
        return bool(self.expiration_date)


def is_drivable_openrouter_model(raw: dict[str, object]) -> bool:
    """Whether one ``/models`` entry is a model Kōdo's agent loop can drive.

    The rule, on API fields only: the model is served on
    ``/api/v1/chat/completions`` (``:batch`` ids list only
    ``/api/v1/batches``); its ``supported_parameters`` lists ``"tools"``; it
    takes text input; and it outputs text only — or it is a router
    (:attr:`OpenRouterModelInfo.router`, e.g. ``openrouter/auto``, which
    reports ``["text", "image"]`` because it may route to an image model). An
    entry with no ``endpoints`` field at all is not rejected for it (the
    field is newer than the others); every other missing field rejects.

    Args:
        raw (dict[str, object]): One element of the response's ``data``.

    Returns:
        bool: ``True`` to keep the model.
    """
    endpoints = raw.get("endpoints")
    if endpoints is not None and (
        not isinstance(endpoints, list) or _CHAT_ENDPOINT not in endpoints
    ):
        return False
    supported = raw.get("supported_parameters")
    if not isinstance(supported, list) or "tools" not in supported:
        return False
    architecture = raw.get("architecture")
    if not isinstance(architecture, dict):
        return False
    inputs = architecture.get("input_modalities")
    if not isinstance(inputs, list) or "text" not in inputs:
        return False
    return architecture.get("output_modalities") == ["text"] or _is_router(raw)


def parse_openrouter_model(raw: dict[str, object]) -> OpenRouterModelInfo | None:
    """Parse one entry of OpenRouter's own ``/models`` response ``data`` array.

    Applies no filter (see :func:`is_drivable_openrouter_model`).

    Args:
        raw (dict[str, object]): One element of the response's ``data``.

    Returns:
        OpenRouterModelInfo | None: The model, or ``None`` without an ``id``.
    """
    model_id = str(raw.get("id", "")).strip()
    if not model_id:
        return None
    pricing = _as_dict(raw.get("pricing"))
    supported = raw.get("supported_parameters")
    supports_reasoning = isinstance(supported, list) and "reasoning" in supported
    top_provider = _as_dict(raw.get("top_provider"))
    reasoning = raw.get("reasoning")
    reasoning_dict = reasoning if supports_reasoning and isinstance(reasoning, dict) else None
    alias = _as_dict(raw.get("alias_target"))
    expiration = raw.get("expiration_date")
    return OpenRouterModelInfo(
        id=model_id,
        name=str(raw.get("name") or model_id),
        context_length=_as_int(raw.get("context_length")),
        price_prompt=_parse_price(pricing, "prompt"),
        price_completion=_parse_price(pricing, "completion"),
        price_cache_read=_parse_price(pricing, "input_cache_read"),
        price_cache_write=_parse_price(pricing, "input_cache_write"),
        supports_reasoning=supports_reasoning,
        max_completion_tokens=_as_int(top_provider.get("max_completion_tokens")),
        reasoning_efforts=_api_efforts(supports_reasoning, reasoning_dict),
        reasoning_default=(
            str(reasoning_dict.get("default_effort") or "") if reasoning_dict is not None else ""
        ),
        reasoning_mandatory=reasoning_dict is not None and reasoning_dict.get("mandatory") is True,
        expiration_date=expiration if isinstance(expiration, str) else "",
        alias_target=str(alias.get("slug") or ""),
        router=_is_router(raw),
    )


async def refresh_openrouter_catalog(kodo_dir: Path) -> list[OpenRouterModelInfo]:
    """Fetch OpenRouter's model catalog, keep the drivable models, and cache them.

    Unauthenticated ``GET`` requests (OpenRouter's model list needs no API
    key), following ``links.next`` until it is null. A network or parse
    failure, a ``links.next`` chain that repeats a URL or runs past
    :data:`_MAX_PAGES`, or a listing with no drivable model logs a warning and
    leaves any existing cache file untouched, so a transient outage or an API
    change never wipes out (or truncates) the last-known-good catalog the UI
    is showing — same tolerance as the llama.cpp update-checker.

    Args:
        kodo_dir: User-level ``~/.kodo`` directory.

    Returns:
        list[OpenRouterModelInfo]: The freshly fetched catalog (deprecated
        models included), or whatever was already cached on disk if the fetch
        failed.
    """
    try:
        raw_models = await _fetch_all_pages()
    except Exception as exc:  # noqa: BLE001 — any network/parse failure is non-fatal here
        _log.warning("Failed to fetch OpenRouter model catalog: %s", exc)
        return get_openrouter_catalog(kodo_dir, include_deprecated=True)

    models = [
        model
        for raw in raw_models
        if is_drivable_openrouter_model(raw)
        for model in [parse_openrouter_model(raw)]
        if model is not None
    ]
    if not models:
        _log.warning(
            "OpenRouter listed %d models and none is drivable; keeping the cached catalog",
            len(raw_models),
        )
        return get_openrouter_catalog(kodo_dir, include_deprecated=True)

    cache_path = _cache_file(kodo_dir)
    payload = {
        "schema": OPENROUTER_CATALOG_SCHEMA,
        "fetched_at": time.time(),
        "models": [_model_to_cache_json(m) for m in models],
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_name(cache_path.name + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, cache_path)
    except OSError as exc:
        _log.warning("Failed to write OpenRouter model catalog cache: %s", exc)

    _log.info("Fetched %d drivable OpenRouter models (of %d listed)", len(models), len(raw_models))
    return models


def get_openrouter_catalog(
    kodo_dir: Path, *, include_deprecated: bool = False
) -> list[OpenRouterModelInfo]:
    """The cached OpenRouter catalog, ``[]`` if never fetched or unreadable.

    Synchronous — reads the on-disk cache :func:`refresh_openrouter_catalog`
    wrote (memoised by the file's stamp), never makes a network call itself.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        include_deprecated (bool): Also return the models OpenRouter has set
            an ``expiration_date`` on (hidden from pickers by default, D1).

    Returns:
        list[OpenRouterModelInfo]: The models, in the API's order.
    """
    models = _read_cache(_cache_file(kodo_dir))
    if include_deprecated:
        return list(models)
    return [m for m in models if not m.deprecated]


def get_openrouter_model(kodo_dir: Path, model_id: str) -> OpenRouterModelInfo | None:
    """Look up one cached model by id, deprecated included.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        model_id (str): The OpenRouter model id.

    Returns:
        OpenRouterModelInfo | None: The model, or ``None`` if unknown or not
        yet fetched.
    """
    for model in _read_cache(_cache_file(kodo_dir)):
        if model.id == model_id:
            return model
    return None


async def run_openrouter_catalog_refresh_loop(kodo_dir: Path) -> None:
    """Fetch immediately, then keep the catalog fresh on a 12-hour TTL.

    Meant to run forever as a background task started once at server startup
    (see ``kodo.server._app._start_background``). A kodo-server process can
    stay up for days with clients reconnecting to an already-open control
    channel rather than sending a fresh ``hello``, so refreshing only in
    response to incoming connections would let the catalog go stale
    indefinitely.
    """
    while True:
        await refresh_openrouter_catalog(kodo_dir)
        await asyncio.sleep(_CATALOG_TTL_SECONDS)


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

#: Parsed cache files keyed by path, with the (inode, mtime_ns, size) stamp
#: they were parsed at — the plugin looks a model up on every request.
_memo: dict[Path, tuple[tuple[int, int, int], tuple[OpenRouterModelInfo, ...]]] = {}


async def _fetch_all_pages() -> list[dict[str, object]]:
    """Every ``data`` entry across the ``links.next`` chain."""
    entries: list[dict[str, object]] = []
    url: str | None = _MODELS_URL
    seen: set[str] = set()
    async with aiohttp.ClientSession() as session:
        while url is not None and url not in seen and len(seen) < _MAX_PAGES:
            seen.add(url)
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                resp.raise_for_status()
                body = await resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, list):
                raise ValueError("OpenRouter /models response has no data array")
            entries.extend(e for e in data if isinstance(e, dict))
            links = body.get("links")
            next_link = links.get("next") if isinstance(links, dict) else None
            url = (
                urljoin(_MODELS_URL, next_link)
                if isinstance(next_link, str) and next_link
                else None
            )
    if url is not None:
        # A partial list would replace the last-known-good cache.
        raise ValueError(
            f"OpenRouter /models pagination did not end after {len(seen)} pages"
            " (repeated or too many next links)"
        )
    return entries


def _is_router(raw: dict[str, object]) -> bool:
    """See :attr:`OpenRouterModelInfo.router`."""
    alias = raw.get("alias_target")
    return _as_dict(raw.get("architecture")).get("tokenizer") == "Router" and not (
        isinstance(alias, dict) and alias.get("slug")
    )


def _as_dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(int(value), 0)


def _parse_price(pricing: dict[str, object], key: str) -> float:
    raw = pricing.get(key)
    if raw is None:
        return 0.0
    try:
        return float(str(raw))
    except ValueError:
        return 0.0


def _ordered_efforts(values: object) -> tuple[str, ...]:
    """Known effort strings from *values*, lowest first, unknown ones dropped."""
    if not isinstance(values, list):
        return ()
    present = {v for v in values if isinstance(v, str)}
    return tuple(e for e in OPENROUTER_REASONING_EFFORTS if e in present)


def _api_efforts(
    supports_reasoning: bool, reasoning: dict[str, object] | None
) -> tuple[str, ...] | None:
    """``reasoning_efforts`` from the API's ``reasoning`` object (see the attribute)."""
    if not supports_reasoning:
        return ()
    if reasoning is None:
        return None
    if "supported_efforts" not in reasoning:
        return ()
    efforts = reasoning["supported_efforts"]
    if efforts is None:
        return None
    return _ordered_efforts(efforts)


def _cache_file(kodo_dir: Path) -> Path:
    return kodo_dir.joinpath(*_CACHE_RELATIVE_PATH)


def _model_to_cache_json(model: OpenRouterModelInfo) -> dict[str, object]:
    return {
        "id": model.id,
        "name": model.name,
        "context_length": model.context_length,
        "price_prompt": model.price_prompt,
        "price_completion": model.price_completion,
        "price_cache_read": model.price_cache_read,
        "price_cache_write": model.price_cache_write,
        "supports_reasoning": model.supports_reasoning,
        "max_completion_tokens": model.max_completion_tokens,
        "reasoning_efforts": (
            list(model.reasoning_efforts) if model.reasoning_efforts is not None else None
        ),
        "reasoning_default": model.reasoning_default,
        "reasoning_mandatory": model.reasoning_mandatory,
        "expiration_date": model.expiration_date,
        "alias_target": model.alias_target,
        "router": model.router,
    }


def _cache_float(raw: dict[str, object], key: str) -> float:
    value = raw.get(key)
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(key)
    return float(value)


def _model_from_cache_json(raw: dict[str, object], legacy: bool) -> OpenRouterModelInfo | None:
    """One cached model; *legacy* is a file written before schema 2.

    A legacy entry has no reasoning fields: a reasoning model's efforts are
    then unknown (``None``, every effort sent unclamped, as before schema 2).
    """
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id:
        return None
    supports_reasoning = raw.get("supports_reasoning") is True
    raw_efforts = raw.get("reasoning_efforts", None if legacy else [])
    efforts: tuple[str, ...] | None
    if not supports_reasoning:
        efforts = ()
    elif raw_efforts is None:
        efforts = None
    else:
        efforts = _ordered_efforts(raw_efforts)
    try:
        return OpenRouterModelInfo(
            id=model_id,
            name=str(raw.get("name") or model_id),
            context_length=_as_int(raw.get("context_length")),
            price_prompt=_cache_float(raw, "price_prompt"),
            price_completion=_cache_float(raw, "price_completion"),
            price_cache_read=_cache_float(raw, "price_cache_read"),
            price_cache_write=_cache_float(raw, "price_cache_write"),
            supports_reasoning=supports_reasoning,
            max_completion_tokens=_as_int(raw.get("max_completion_tokens")),
            reasoning_efforts=efforts,
            reasoning_default=str(raw.get("reasoning_default") or ""),
            reasoning_mandatory=raw.get("reasoning_mandatory") is True,
            expiration_date=str(raw.get("expiration_date") or ""),
            alias_target=str(raw.get("alias_target") or ""),
            router=raw.get("router") is True,
        )
    except TypeError:
        return None


def _read_cache(cache_path: Path) -> tuple[OpenRouterModelInfo, ...]:
    try:
        stat = cache_path.stat()
    except OSError:
        return ()
    stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    memo = _memo.get(cache_path)
    if memo is not None and memo[0] == stamp:
        return memo[1]
    models = _parse_cache(cache_path)
    _memo[cache_path] = (stamp, models)
    return models


def _parse_cache(cache_path: Path) -> tuple[OpenRouterModelInfo, ...]:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(raw, dict):
        return ()
    schema = raw.get("schema")
    legacy = schema is None
    if not legacy and schema != OPENROUTER_CATALOG_SCHEMA:
        _log.warning(
            "Ignoring OpenRouter model cache %s with unknown schema %r", cache_path, schema
        )
        return ()
    raw_models = raw.get("models")
    if not isinstance(raw_models, list):
        return ()
    return tuple(
        model
        for entry in raw_models
        if isinstance(entry, dict)
        for model in [_model_from_cache_json(entry, legacy)]
        if model is not None
    )
