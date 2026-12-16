"""Per-model Bedrock facts: the generated model table plus the hand-written reasoning rows.

Read-only access to ``model_table.json`` and ``price_snapshot.json`` (both
written by :mod:`._generate_table` from AWS's model cards and Price List) and
to :mod:`._catalog_table`. Each file is parsed once per process.

A Bedrock call names a model either by its bare id
(``anthropic.claude-opus-5-5``) or by an inference profile
(``global.anthropic.claude-opus-5-5``, ``us.anthropic.claude-opus-5-5``);
:func:`bedrock_model_facts` accepts both and resolves a profile to the model
behind it — through the profile ids the model cards list, else by dropping a
known geography prefix.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from typing import cast

from ._catalog_table import REASONING, BedrockReasoning
from ._price_list import BedrockModelPrices

__all__ = [
    "TOOL_USE_UNSUPPORTED",
    "BedrockModelFacts",
    "BedrockPromptCache",
    "bedrock_base_model_id",
    "bedrock_long_context_thresholds",
    "bedrock_model_facts",
    "bedrock_price_list_names",
    "bedrock_snapshot_prices",
]

_MODEL_TABLE = "model_table.json"
_PRICE_SNAPSHOT = "price_snapshot.json"
#: Geography prefixes of inference-profile ids (``us.``, ``eu.``, …) and ``global.``.
_PROFILE_PREFIXES: frozenset[str] = frozenset(
    {"global", "us", "us-gov", "eu", "apac", "au", "jp", "in", "ca"}
)

#: :attr:`BedrockModelFacts.tool_use` of a model AWS documents as lacking
#: client-side tool calling.
TOOL_USE_UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class BedrockPromptCache:
    """A model's explicit prompt-cache limits through Converse.

    Attributes:
        min_tokens: The smallest prefix a checkpoint caches.
        max_checkpoints: Checkpoints allowed per request.
        fields: Which of ``system``, ``messages``, ``tools`` accept a
            ``cachePoint``.
    """

    min_tokens: int
    max_checkpoints: int
    fields: tuple[str, ...]


@dataclass(frozen=True)
class BedrockModelFacts:
    """What AWS documents about one model, merged with Kōdo's reasoning row.

    Attributes:
        base_model_id: The foundation-model id the facts belong to.
        name: The model card's title.
        provider: The model's provider, as its card names it.
        source: The model card's URL.
        context_window: Input budget in tokens; for a window AWS describes as
            "shared between input and output", the window minus the output
            ceiling. ``0`` when the card states none.
        max_output_tokens: Output ceiling in tokens; ``0`` when unknown.
        converse: Whether Converse can drive the model on ``bedrock-runtime``.
        tool_use: ``"supported"``, ``"unsupported"`` or ``"unknown"`` (the
            card says nothing).
        prompt_cache: Explicit-cache limits, ``None`` when Converse cannot
            place cache checkpoints for this model.
        reasoning: The Converse reasoning control, ``None`` when AWS names none.
        global_profile: The ``global.`` inference-profile id, ``""`` if none.
        geo_profiles: Geographic profile id → the source regions it may be
            called from.
        global_regions: Regions the global profile may be called from.
        in_region_regions: Regions where the bare id is invocable on demand.
        long_context_above: Prompt size above which long-context prices
            apply; ``0`` when the model has none.
    """

    base_model_id: str
    name: str
    provider: str
    source: str
    context_window: int
    max_output_tokens: int
    converse: bool
    tool_use: str
    prompt_cache: BedrockPromptCache | None
    reasoning: BedrockReasoning | None
    global_profile: str
    geo_profiles: Mapping[str, tuple[str, ...]]
    global_regions: tuple[str, ...]
    in_region_regions: tuple[str, ...]
    long_context_above: int

    @property
    def drivable(self) -> bool:
        """Whether Kōdo can run agents on it: Converse, and tool use not documented as missing."""
        return self.converse and self.tool_use != TOOL_USE_UNSUPPORTED

    @property
    def profile_ids(self) -> tuple[str, ...]:
        """Every inference-profile id the model card lists."""
        return (*self.geo_profiles, *([self.global_profile] if self.global_profile else []))

    def invocation_id(self, region: str) -> str:
        """The id to call this model by from *region*, by AWS's availability table.

        Args:
            region (str): The AWS region calls are made in.

        Returns:
            str: The global profile when *region* may use it, else a
            geographic profile *region* may call, else the bare id when it is
            invocable in *region*; ``""`` when the card lists none of these.
        """
        if self.global_profile and region in self.global_regions:
            return self.global_profile
        for profile, sources in self.geo_profiles.items():
            if region in sources:
                return profile
        if region in self.in_region_regions:
            return self.base_model_id
        return ""


def _load(name: str) -> dict[str, object]:
    raw = resources.files(__package__).joinpath(name).read_text(encoding="utf-8")
    decoded = json.loads(raw)
    return cast(dict[str, object], decoded) if isinstance(decoded, dict) else {}


def _int(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def _strs(raw: object) -> tuple[str, ...]:
    return (
        tuple(x for x in cast(list[object], raw) if isinstance(x, str))
        if isinstance(raw, list)
        else ()
    )


def _prompt_cache(raw: object) -> BedrockPromptCache | None:
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, object], raw)
    fields = _strs(data.get("fields"))
    if not fields:
        return None
    return BedrockPromptCache(
        min_tokens=_int(data.get("min_tokens")),
        max_checkpoints=_int(data.get("max_checkpoints")),
        fields=fields,
    )


def _facts(base_id: str, raw: Mapping[str, object]) -> BedrockModelFacts:
    window = _int(raw.get("context_window"))
    max_output = _int(raw.get("max_output_tokens"))
    if raw.get("context_shared_with_output") is True and 0 < max_output < window:
        window -= max_output
    availability = raw.get("availability")
    regions = cast(dict[str, object], availability) if isinstance(availability, dict) else {}
    geo_raw = raw.get("geo_profile_sources")
    geo = cast(dict[str, object], geo_raw) if isinstance(geo_raw, dict) else {}
    profiles = _strs(raw.get("profile_ids"))
    return BedrockModelFacts(
        base_model_id=base_id,
        name=str(raw.get("name") or base_id),
        provider=str(raw.get("provider") or ""),
        source=str(raw.get("source") or ""),
        context_window=window,
        max_output_tokens=max_output,
        converse=raw.get("converse") is True,
        tool_use=str(raw.get("tool_use") or "unknown"),
        prompt_cache=_prompt_cache(raw.get("prompt_cache")),
        reasoning=REASONING.get(base_id),
        global_profile=next((p for p in profiles if p.startswith("global.")), ""),
        geo_profiles={profile: _strs(sources) for profile, sources in geo.items()},
        global_regions=_strs(regions.get("global")),
        in_region_regions=_strs(regions.get("in_region"))
        if raw.get("bare_id_invocable") is True
        else (),
        long_context_above=_int(raw.get("long_context_above")),
    )


@functools.cache
def _table() -> dict[str, BedrockModelFacts]:
    models = _load(_MODEL_TABLE).get("models")
    if not isinstance(models, dict):
        return {}
    return {
        base_id: _facts(base_id, cast(dict[str, object], raw))
        for base_id, raw in cast(dict[str, object], models).items()
        if isinstance(raw, dict)
    }


@functools.cache
def _profile_index() -> dict[str, str]:
    return {
        profile: facts.base_model_id for facts in _table().values() for profile in facts.profile_ids
    }


@functools.cache
def _raw_price_names() -> dict[str, str]:
    models = _load(_MODEL_TABLE).get("models")
    out: dict[str, str] = {}
    for base_id, raw in cast(dict[str, object], models).items() if isinstance(models, dict) else []:
        if isinstance(raw, dict):
            for name in _strs(cast(dict[str, object], raw).get("price_list_names")):
                out[name] = base_id
    return out


def bedrock_base_model_id(model_id: str) -> str:
    """The foundation model a Bedrock model or inference-profile id calls.

    Args:
        model_id (str): A bare model id or an inference-profile id.

    Returns:
        str: The base model id — *model_id* itself when it is not a known
        profile and carries no geography prefix.
    """
    if model_id in _table():
        return model_id
    known = _profile_index().get(model_id)
    if known is not None:
        return known
    head, _, rest = model_id.partition(".")
    return rest if head in _PROFILE_PREFIXES and rest else model_id


def bedrock_model_facts(model_id: str) -> BedrockModelFacts | None:
    """What the table knows about *model_id* (a bare id or a profile id).

    Args:
        model_id (str): The id sent as Converse's ``modelId``.

    Returns:
        BedrockModelFacts | None: The facts, or ``None`` for a model no card
        describes.
    """
    return _table().get(bedrock_base_model_id(model_id))


def bedrock_price_list_names() -> dict[str, str]:
    """Price List model name → base model id, for :func:`kodo.llms.bedrock.fetch_region_prices`.

    Returns:
        dict[str, str]: A copy; callers may keep it.
    """
    return dict(_raw_price_names())


def bedrock_long_context_thresholds() -> dict[str, int]:
    """Base model id → the prompt size above which its long-context prices apply.

    Returns:
        dict[str, int]: Only models with a long-context tier.
    """
    return {base: f.long_context_above for base, f in _table().items() if f.long_context_above}


@functools.cache
def _snapshot_regions() -> dict[str, dict[str, BedrockModelPrices]]:
    regions = _load(_PRICE_SNAPSHOT).get("regions")
    out: dict[str, dict[str, BedrockModelPrices]] = {}
    for region, models in (
        cast(dict[str, object], regions).items() if isinstance(regions, dict) else []
    ):
        if not isinstance(models, dict):
            continue
        parsed = {
            base: prices
            for base, raw in cast(dict[str, object], models).items()
            if (prices := BedrockModelPrices.from_json(raw)) is not None
        }
        out[region] = parsed
    return out


def bedrock_snapshot_prices(region: str) -> dict[str, BedrockModelPrices]:
    """The shipped (generated) prices of *region* — the fallback before a live fetch.

    Args:
        region (str): An AWS region code.

    Returns:
        dict[str, BedrockModelPrices]: Base model id → prices; ``{}`` for a
        region the snapshot does not cover.
    """
    return dict(_snapshot_regions().get(region, {}))
