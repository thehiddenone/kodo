"""Dynamic AWS Bedrock model catalog — fetched, then completed from Kōdo's Bedrock table.

The Bedrock counterpart of :mod:`kodo.llms._openrouter_catalog`, and built to
the same decisions (doc/LLM_REGISTRY.md §3b): Bedrock is an aggregator with
100+ text models across ~18 providers whose availability differs per region
and changes on AWS's schedule, so it keeps this catalog of its own instead
of being one of the cloud model catalog's vendors (:mod:`kodo.llms.cloud_catalog`,
doc/CLOUD_CATALOG.md).

**What comes from where.** ``ListFoundationModels`` and
``ListInferenceProfiles`` give each invocable id, its name, provider and
lifecycle, and which model a profile routes to. Nothing else: no context
window, output ceiling, tool support, prompt-cache limits, reasoning control
or price. Those come from Kōdo's Bedrock table (:mod:`kodo.llms.bedrock`):
facts generated from AWS's model cards, reasoning rows written by hand, and
per-region prices from AWS's public Price List — fetched live on every
refresh, with a generated snapshot as the fallback before the first fetch.

**What is stored.** The model cache (``~/.kodo/etc/bedrock-models.json``)
keeps the listing APIs' facts only, and the price cache
(``~/.kodo/etc/bedrock-prices.json``) the Price List's. Every read merges the
table in, so a table update takes effect on upgrade without a re-fetch, the
same rule as the cloud catalog's store.

Three things differ from OpenRouter's catalog, all forced by AWS:

* **The listing needs credentials.** ``ListFoundationModels`` is a signed
  control-plane call and the server holds no credentials, so the refresh is
  client-driven (``bedrock.models.refresh``, §7.6i) and carries a token. The
  Price List needs none, so prices refresh even when the listing fails.
* **Both caches are region-scoped.** Which models exist, which profiles serve
  them and what they cost all depend on the region, so each cache records the
  region it was fetched for and :func:`get_bedrock_catalog` returns ``[]`` for
  any other one — which is what makes a region change re-trigger the
  client's refresh.
* **Two calls, merged.** Many models cannot be invoked by their bare id at all,
  so ``ListInferenceProfiles`` is fetched alongside and its cross-region
  profile ids (``global.``/``us.``/``eu.``/…) are offered as catalog entries,
  first.

A listed model the table marks as not drivable — no Converse support on
``bedrock-runtime``, or client tool calling documented as unsupported — is
hidden from the picker (:func:`get_bedrock_catalog`) but still resolves by id
(:func:`get_bedrock_model`), like a deprecated model of a catalog vendor.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from botocore.config import Config

from .bedrock import (
    BEDROCK_TIER_PREFERENCES,
    BedrockModelFacts,
    BedrockModelPrices,
    bearer_client,
    bedrock_base_model_id,
    bedrock_long_context_thresholds,
    bedrock_model_facts,
    bedrock_price_list_names,
    bedrock_snapshot_prices,
    fetch_region_prices,
    require_bedrock_token,
)
from .cloud_catalog import CloudPricing

__all__ = [
    "BEDROCK_REGIONS",
    "DEFAULT_BEDROCK_REGION",
    "BedrockModelInfo",
    "get_bedrock_catalog",
    "get_bedrock_listed_ids",
    "get_bedrock_model",
    "get_bedrock_tier_default",
    "refresh_bedrock_catalog",
]

_log = logging.getLogger(__name__)

_CONTROL_PLANE_SERVICE = "bedrock"
_CACHE_RELATIVE_PATH = ("etc", "bedrock-models.json")
_PRICES_RELATIVE_PATH = ("etc", "bedrock-prices.json")

#: Bedrock's default region when the user hasn't chosen one — the region with
#: the broadest model availability, and the one AWS's own examples use.
DEFAULT_BEDROCK_REGION = "us-east-1"

#: Regions offered in the Cloud AI Settings region picker. Not exhaustive and
#: not authoritative (AWS adds Bedrock regions on its own schedule); the list
#: exists so the common case is one click rather than a typed string, and the
#: settings key itself accepts any region string.
BEDROCK_REGIONS: tuple[str, ...] = (
    "us-east-1",
    "us-east-2",
    "us-west-2",
    "ca-central-1",
    "eu-central-1",
    "eu-west-1",
    "eu-west-2",
    "eu-west-3",
    "eu-north-1",
    "ap-northeast-1",
    "ap-northeast-2",
    "ap-northeast-3",
    "ap-south-1",
    "ap-southeast-1",
    "ap-southeast-2",
    "sa-east-1",
)

_UNKNOWN = "unknown"


@dataclass(frozen=True)
class BedrockModelInfo:
    """One invocable Bedrock target — a foundation model or an inference profile.

    The first six fields are what Bedrock's listing APIs report; the rest are
    merged in from Kōdo's Bedrock table on every read.

    Attributes:
        id: What goes on the wire as Converse's ``modelId``: a bare
            foundation-model id (``"anthropic.claude-opus-5"``) or a
            cross-region inference-profile id
            (``"global.anthropic.claude-opus-5"``).
        name: Human-readable display name.
        provider: Provider name from Bedrock (``"Anthropic"``, ``"Meta"``,
            ...), or ``""`` for a profile whose provider couldn't be resolved.
        inference_profile: ``True`` when :attr:`id` is a cross-region
            inference profile. Many models are on-demand-invocable *only*
            this way, so the picker surfaces these first.
        supports_streaming: Whether Bedrock reports response streaming for
            this model; always ``True`` in the cache (Kōdo only streams).
        base_model_id: The foundation model behind :attr:`id` (itself for a
            bare model id).
        context_length: Input budget in tokens from the model's card; ``0``
            when unknown (kodo's default applies downstream).
        max_output_tokens: Output ceiling from the model's card; ``0`` when unknown.
        pricing: This id's price in the catalog's region — global rates for a
            ``global.`` profile, regional rates otherwise; ``None`` when AWS
            lists no price.
        thinking_tiers: The ``bedrock_effort`` tiers this model takes through
            Converse; ``()`` when Kōdo sends it no reasoning control.
        thinking_default: The model's own default tier, ``""`` when unknown.
        tool_use: ``"supported"``, ``"unsupported"`` or ``"unknown"`` (the
            card says nothing).
        prompt_caching: Whether Kōdo places Converse cache checkpoints for it.
        drivable: ``False`` for a model the table says Converse cannot drive
            or that documents no tool use; hidden from the picker.
    """

    id: str
    name: str
    provider: str
    inference_profile: bool
    supports_streaming: bool
    base_model_id: str
    context_length: int = 0
    max_output_tokens: int = 0
    pricing: CloudPricing | None = None
    thinking_tiers: tuple[str, ...] = ()
    thinking_default: str = ""
    tool_use: str = _UNKNOWN
    prompt_caching: bool = False
    drivable: bool = True


def _cache_file(kodo_dir: Path) -> Path:
    return kodo_dir.joinpath(*_CACHE_RELATIVE_PATH)


def _prices_file(kodo_dir: Path) -> Path:
    return kodo_dir.joinpath(*_PRICES_RELATIVE_PATH)


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    temp.replace(path)


def _model_to_cache_json(model: BedrockModelInfo) -> dict[str, object]:
    return {
        "id": model.id,
        "name": model.name,
        "provider": model.provider,
        "inference_profile": model.inference_profile,
        "supports_streaming": model.supports_streaming,
        "base_model_id": model.base_model_id,
    }


def _model_from_cache_json(raw: dict[str, object]) -> BedrockModelInfo | None:
    try:
        model_id = str(raw["id"])
    except KeyError:
        return None
    base = raw.get("base_model_id")
    return BedrockModelInfo(
        id=model_id,
        name=str(raw.get("name") or model_id),
        provider=str(raw.get("provider", "")),
        inference_profile=bool(raw.get("inference_profile", False)),
        supports_streaming=bool(raw.get("supports_streaming", True)),
        # A cache written before the table existed has no base id.
        base_model_id=str(base)
        if isinstance(base, str) and base
        else bedrock_base_model_id(model_id),
    )


# ----------------------------------------------------------------------
# Enrichment from Kōdo's Bedrock table
# ----------------------------------------------------------------------


def _enrich(model: BedrockModelInfo, prices: dict[str, BedrockModelPrices]) -> BedrockModelInfo:
    """*model* with the table's facts and the region's price filled in."""
    facts = bedrock_model_facts(model.base_model_id) or bedrock_model_facts(model.id)
    base_id = facts.base_model_id if facts is not None else model.base_model_id
    model_prices = prices.get(base_id)
    pricing = model_prices.for_model_id(model.id) if model_prices is not None else None
    if facts is None:
        return BedrockModelInfo(
            id=model.id,
            name=model.name,
            provider=model.provider,
            inference_profile=model.inference_profile,
            supports_streaming=model.supports_streaming,
            base_model_id=base_id,
            pricing=pricing,
        )
    reasoning = facts.reasoning
    return BedrockModelInfo(
        id=model.id,
        name=model.name,
        provider=model.provider or facts.provider,
        inference_profile=model.inference_profile,
        supports_streaming=model.supports_streaming,
        base_model_id=base_id,
        context_length=facts.context_window,
        max_output_tokens=facts.max_output_tokens,
        pricing=pricing,
        thinking_tiers=reasoning.tiers if reasoning is not None else (),
        thinking_default=reasoning.default if reasoning is not None else "",
        tool_use=facts.tool_use,
        prompt_caching=facts.prompt_cache is not None,
        drivable=facts.drivable,
    )


def _synthesised(model_id: str, facts: BedrockModelFacts) -> BedrockModelInfo:
    """A catalog entry for an id the listing never returned but the table knows."""
    return BedrockModelInfo(
        id=model_id,
        name=facts.name,
        provider=facts.provider,
        inference_profile=model_id != facts.base_model_id,
        supports_streaming=True,
        base_model_id=facts.base_model_id,
    )


# ----------------------------------------------------------------------
# Fetch
# ----------------------------------------------------------------------


def _foundation_models(client: Any) -> list[BedrockModelInfo]:
    """Text-generation foundation models available for on-demand invocation."""
    response = client.list_foundation_models(
        byOutputModality="TEXT",
        byInferenceType="ON_DEMAND",
    )
    summaries = response.get("modelSummaries", [])
    models: list[BedrockModelInfo] = []
    for summary in summaries if isinstance(summaries, list) else []:
        if not isinstance(summary, dict):
            continue
        model_id = str(summary.get("modelId", "")).strip()
        if not model_id:
            continue
        # kodo only ever streams, and only ever sends text.
        if not summary.get("responseStreamingSupported", False):
            continue
        inputs = summary.get("inputModalities")
        if isinstance(inputs, list) and "TEXT" not in inputs:
            continue
        # Skip models AWS has already marked end-of-life; they still list but
        # reject invocation.
        lifecycle = summary.get("modelLifecycle")
        if isinstance(lifecycle, dict) and str(lifecycle.get("status", "ACTIVE")) != "ACTIVE":
            continue
        models.append(
            BedrockModelInfo(
                id=model_id,
                name=str(summary.get("modelName") or model_id),
                provider=str(summary.get("providerName", "")),
                inference_profile=False,
                supports_streaming=True,
                base_model_id=model_id,
            )
        )
    return models


def _inference_profiles(client: Any, known: dict[str, BedrockModelInfo]) -> list[BedrockModelInfo]:
    """Amazon-defined cross-region profiles, paginated to the end.

    Each profile names the foundation models it routes to by ARN; the
    provider and the base model are taken from the first of those that
    appears in *known* (the foundation-model pass), else from the ARN itself.
    """
    profiles: list[BedrockModelInfo] = []
    next_token: str | None = None
    while True:
        kwargs: dict[str, object] = {"typeEquals": "SYSTEM_DEFINED", "maxResults": 100}
        if next_token:
            kwargs["nextToken"] = next_token
        response = client.list_inference_profiles(**kwargs)
        summaries = response.get("inferenceProfileSummaries", [])
        for summary in summaries if isinstance(summaries, list) else []:
            if not isinstance(summary, dict):
                continue
            profile_id = str(summary.get("inferenceProfileId", "")).strip()
            if not profile_id or str(summary.get("status", "ACTIVE")) != "ACTIVE":
                continue
            backing_id = _backing_model_id(summary)
            backing = known.get(backing_id) if backing_id else None
            profiles.append(
                BedrockModelInfo(
                    id=profile_id,
                    name=str(summary.get("inferenceProfileName") or profile_id),
                    provider=backing.provider if backing is not None else "",
                    inference_profile=True,
                    supports_streaming=True,
                    base_model_id=backing_id or bedrock_base_model_id(profile_id),
                )
            )
        raw_token = response.get("nextToken")
        next_token = str(raw_token) if raw_token else None
        if not next_token:
            break
    return profiles


def _backing_model_id(summary: dict[str, object]) -> str:
    """The foundation-model id an inference profile routes to, ``""`` if unnamed."""
    models = summary.get("models")
    for entry in models if isinstance(models, list) else []:
        if isinstance(entry, dict):
            # "arn:aws:bedrock:<region>::foundation-model/<modelId>"
            model_id = str(entry.get("modelArn", "")).rsplit("/", 1)[-1]
            if model_id:
                return model_id
    return ""


def _fetch_catalog(token: str, region: str) -> list[BedrockModelInfo]:
    """Blocking control-plane fetch — run off the event loop by the caller."""
    client = bearer_client(
        _CONTROL_PLANE_SERVICE,
        token,
        region,
        # Same no-SDK-retries rule as the runtime client (doc/LLM_GATEWAY.md);
        # a failed catalog fetch is non-fatal and simply keeps the old cache.
        Config(retries={"max_attempts": 1, "mode": "standard"}),
    )
    models = _foundation_models(client)
    known = {m.id: m for m in models}
    try:
        profiles = _inference_profiles(client, known)
    except Exception as exc:  # noqa: BLE001 — profiles are an enhancement, not a requirement
        # ListInferenceProfiles is a separate IAM action from
        # ListFoundationModels, so a narrowly scoped policy can grant one and
        # not the other. Losing profiles degrades the picker; losing the whole
        # catalog would break it.
        _log.warning("Could not list Bedrock inference profiles: %s", exc)
        profiles = []
    # Profiles first: for many models they are the only on-demand-invocable
    # form, so they should be what a search surfaces first.
    return profiles + models


def _fetch_prices(region: str) -> dict[str, BedrockModelPrices]:
    """Blocking Price List fetch — run off the event loop by the caller."""
    return fetch_region_prices(
        region, bedrock_price_list_names(), bedrock_long_context_thresholds()
    )


async def _refresh_prices(kodo_dir: Path, region: str) -> None:
    """Re-read *region*'s prices; a failure keeps the previous price cache."""
    try:
        prices = await asyncio.to_thread(_fetch_prices, region)
    except Exception as exc:  # noqa: BLE001 — any network/parse failure is non-fatal
        _log.warning("Failed to fetch Bedrock prices for %s: %s", region, exc)
        return
    if not prices:
        # A changed Price List layout must not replace good prices with none.
        _log.warning(
            "Bedrock Price List for %s priced no model; keeping the previous prices", region
        )
        return
    try:
        _write_json(
            _prices_file(kodo_dir),
            {
                "schema": 1,
                "fetched_at": time.time(),
                "region": region,
                "models": {base: p.to_json() for base, p in prices.items()},
            },
        )
    except OSError as exc:
        _log.warning("Failed to write Bedrock price cache: %s", exc)


async def refresh_bedrock_catalog(
    kodo_dir: Path, api_key: str, region: str
) -> list[BedrockModelInfo]:
    """Fetch Bedrock's model list and prices for *region* and cache both.

    The two fetches fail independently: the listing needs the token, the
    Price List does not.

    Args:
        kodo_dir: User-level ``~/.kodo`` directory.
        api_key: The Bedrock bearer token, minted for *region*.
        region: AWS region to enumerate.

    Returns:
        list[BedrockModelInfo]: The visible catalog for *region* after the
        refresh — the previous one when the listing failed, so a transient
        outage or a missing IAM grant never wipes out the last-known-good
        catalog the UI is showing.
    """
    await _refresh_prices(kodo_dir, region)
    try:
        models = await asyncio.to_thread(_fetch_catalog, require_bedrock_token(api_key), region)
    except Exception as exc:  # noqa: BLE001 — any credential/network/API failure is non-fatal
        _log.warning("Failed to fetch Bedrock model catalog for %s: %s", region, exc)
        return get_bedrock_catalog(kodo_dir, region)

    try:
        _write_json(
            _cache_file(kodo_dir),
            {
                "fetched_at": time.time(),
                "region": region,
                "models": [_model_to_cache_json(m) for m in models],
            },
        )
    except OSError as exc:
        _log.warning("Failed to write Bedrock model catalog cache: %s", exc)

    _log.info("Fetched %d Bedrock models for %s", len(models), region)
    return get_bedrock_catalog(kodo_dir, region)


# ----------------------------------------------------------------------
# Read
# ----------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, object]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def _read_cache(kodo_dir: Path) -> tuple[str, list[BedrockModelInfo]]:
    """The cache file's ``(region, models)``, or ``("", [])`` if unusable."""
    raw = _read_json(_cache_file(kodo_dir))
    raw_models = raw.get("models")
    if not isinstance(raw_models, list):
        return "", []
    return str(raw.get("region", "")), [
        model
        for entry in raw_models
        if isinstance(entry, dict)
        for model in [_model_from_cache_json(cast(dict[str, object], entry))]
        if model is not None
    ]


def _region_prices(kodo_dir: Path, region: str) -> dict[str, BedrockModelPrices]:
    """*region*'s fetched prices, else the shipped snapshot's."""
    raw = _read_json(_prices_file(kodo_dir))
    models = raw.get("models")
    if raw.get("region") == region and isinstance(models, dict):
        fetched = {
            base: prices
            for base, entry in cast(dict[str, object], models).items()
            if (prices := BedrockModelPrices.from_json(entry)) is not None
        }
        if fetched:
            return fetched
    return bedrock_snapshot_prices(region)


def get_bedrock_catalog(kodo_dir: Path, region: str) -> list[BedrockModelInfo]:
    """The cached, table-completed catalog for *region*; ``[]`` if never fetched.

    Synchronous — reads the on-disk caches :func:`refresh_bedrock_catalog`
    wrote, never makes a network call itself. Returns ``[]`` when the cache
    holds a *different* region's catalog, which is how a region change
    invalidates the picker without a separate protocol (see the module
    docstring). Models the table marks as not drivable are left out.
    """
    cached_region, models = _read_cache(kodo_dir)
    if cached_region != region:
        return []
    prices = _region_prices(kodo_dir, region)
    return [m for m in (_enrich(model, prices) for model in models) if m.drivable]


def get_bedrock_listed_ids(kodo_dir: Path, region: str) -> frozenset[str]:
    """Every id the cached catalog of *region* lists, hidden models included.

    Args:
        kodo_dir: User-level ``~/.kodo`` directory.
        region: The AWS region.

    Returns:
        frozenset[str]: The ids; empty before the first fetch for *region*.
    """
    cached_region, models = _read_cache(kodo_dir)
    return frozenset(m.id for m in models) if cached_region == region else frozenset()


def get_bedrock_model(kodo_dir: Path, model_id: str) -> BedrockModelInfo | None:
    """Look up one model by id — cached or table-known — completed from the table.

    Region-agnostic on purpose, unlike :func:`get_bedrock_catalog`: its
    callers (:func:`kodo.llms.get_context_window`,
    :func:`kodo.llms.compute_cost`) are handed a ``model_id`` with no region in
    scope, deep inside the compaction and cost paths. Prices are those of the
    cached catalog's region (the active one in practice), or of
    :data:`DEFAULT_BEDROCK_REGION` before any fetch. A model hidden from the
    picker still resolves.

    Returns:
        BedrockModelInfo | None: The model, or ``None`` when neither the cache
        nor Kōdo's table knows the id.
    """
    cached_region, models = _read_cache(kodo_dir)
    found = next((m for m in models if m.id == model_id), None)
    if found is None:
        facts = bedrock_model_facts(model_id)
        if facts is None:
            return None
        found = _synthesised(model_id, facts)
    return _enrich(found, _region_prices(kodo_dir, cached_region or DEFAULT_BEDROCK_REGION))


def get_bedrock_tier_default(kodo_dir: Path, region: str, tier: str) -> str:
    """The model an effort tier runs when the user picked none (doc/CLOUD_CATALOG.md D2).

    The first base model of the tier's preference list
    (:data:`kodo.llms.bedrock.BEDROCK_TIER_PREFERENCES`) that *region* can
    call, through its best id there: its ``global.`` profile, else a
    geographic profile, else the bare id. With a fetched catalog for *region*
    "can call" means the catalog lists that id; before the first fetch it
    means the model card's regional availability table says so. If no
    preferred model qualifies, the catalog's first model.

    Args:
        kodo_dir: User-level ``~/.kodo`` directory.
        region: The AWS region calls are made in.
        tier: ``"low"``, ``"medium"``, ``"high"`` or ``"max"``.

    Returns:
        str: The model id, ``""`` when nothing qualifies.
    """
    catalog = get_bedrock_catalog(kodo_dir, region)
    listed = {m.id for m in catalog}
    for base_id in BEDROCK_TIER_PREFERENCES.get(tier, ()):
        facts = bedrock_model_facts(base_id)
        if facts is None:
            continue
        if catalog:
            candidates = [facts.global_profile, *facts.geo_profiles, facts.base_model_id]
            chosen = next((c for c in candidates if c and c in listed), "")
        else:
            chosen = facts.invocation_id(region)
        if chosen:
            return chosen
    return catalog[0].id if catalog else ""
