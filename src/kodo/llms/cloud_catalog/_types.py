"""Value types of the cloud model catalog (doc/CLOUD_CATALOG.md §3).

Every type round-trips through JSON (``to_json``/``from_json``), since the
same shape lives in the user cache, the shipped snapshots and — reduced — on
the wire. ``from_json`` never raises: a malformed record yields ``None`` (or a
default) so one bad row cannot take down a whole vendor's catalog.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, cast

__all__ = [
    "CloudModelInfo",
    "CloudPriceTier",
    "CloudPricing",
    "CloudThinkingFamily",
    "HintValue",
    "UsageLike",
]

_PER_MILLION = 1_000_000

#: The value types :attr:`CloudModelInfo.hints` may hold.
HintValue = str | int | float | bool


class UsageLike(Protocol):
    """The token counts :meth:`CloudPricing.cost` prices.

    Structural, so this package needs nothing from :mod:`kodo.llms`'s
    interface module; :class:`kodo.llms.Usage` satisfies it.
    """

    @property
    def input_tokens(self) -> int:
        """Uncached input tokens."""
        ...

    @property
    def output_tokens(self) -> int:
        """Generated output tokens, reasoning included."""
        ...

    @property
    def cache_write_tokens(self) -> int:
        """Tokens written to the prompt cache."""
        ...

    @property
    def cache_read_tokens(self) -> int:
        """Tokens read from the prompt cache."""
        ...


def _num(raw: object, default: float = 0.0) -> float:
    """*raw* as a float when it is a JSON number (not a bool), else *default*."""
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return default
    return float(raw)


def _int(raw: object) -> int:
    """*raw* as a non-negative int when it is a JSON number, else ``0``."""
    return max(0, int(_num(raw)))


def _str(raw: object) -> str:
    return raw if isinstance(raw, str) else ""


@dataclass(frozen=True)
class CloudPriceTier:
    """One price band of a model, in USD per million tokens.

    Attributes:
        above_input_tokens: ``0`` for the base tier; otherwise this tier
            applies when the call's whole prompt (``input + cache_read +
            cache_write``) exceeds this many tokens.
        input: Uncached input.
        output: Output, reasoning tokens included.
        cache_write: Prompt-cache writes; ``0.0`` if the vendor bills none.
        cache_read: Prompt-cache reads.
    """

    above_input_tokens: int
    input: float
    output: float
    cache_write: float
    cache_read: float

    def to_json(self) -> dict[str, object]:
        """The JSON form.

        Returns:
            dict[str, object]: JSON-serialisable.
        """
        return {
            "above_input_tokens": self.above_input_tokens,
            "input": self.input,
            "output": self.output,
            "cache_write": self.cache_write,
            "cache_read": self.cache_read,
        }

    @classmethod
    def from_json(cls, raw: object) -> CloudPriceTier | None:
        """Parse :meth:`to_json`'s output.

        Args:
            raw (object): A decoded JSON value.

        Returns:
            CloudPriceTier | None: The tier, or ``None`` when *raw* is not an
            object or lacks an ``input``/``output`` price.
        """
        if not isinstance(raw, dict):
            return None
        data = cast(dict[str, object], raw)
        if _num(data.get("input"), -1.0) < 0 or _num(data.get("output"), -1.0) < 0:
            return None
        return cls(
            above_input_tokens=_int(data.get("above_input_tokens")),
            input=_num(data.get("input")),
            output=_num(data.get("output")),
            cache_write=_num(data.get("cache_write")),
            cache_read=_num(data.get("cache_read")),
        )


@dataclass(frozen=True)
class CloudPricing:
    """A model's price list: one or more tiers keyed by prompt size.

    Attributes:
        tiers: Ascending ``above_input_tokens``; the first is the base tier
            (threshold ``0``).
        source: ``"api"`` when the vendor's API reported the prices,
            ``"table"`` when they come from a Kōdo table.
    """

    tiers: tuple[CloudPriceTier, ...]
    source: str

    @property
    def base(self) -> CloudPriceTier:
        """The base (first) tier."""
        return self.tiers[0]

    def tier_for(self, prompt_tokens: int) -> CloudPriceTier:
        """The highest tier whose threshold *prompt_tokens* exceeds.

        Args:
            prompt_tokens (int): The call's whole prompt — uncached input plus
                cache reads plus cache writes.

        Returns:
            CloudPriceTier: The tier that prices the call.
        """
        chosen = self.tiers[0]
        for tier in self.tiers[1:]:
            if prompt_tokens > tier.above_input_tokens:
                chosen = tier
        return chosen

    def cost(self, usage: UsageLike) -> float:
        """USD cost of one call.

        Args:
            usage (UsageLike): The call's token counts.

        Returns:
            float: The cost (non-negative).
        """
        prompt = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
        tier = self.tier_for(prompt)
        return (
            usage.input_tokens * tier.input
            + usage.output_tokens * tier.output
            + usage.cache_write_tokens * tier.cache_write
            + usage.cache_read_tokens * tier.cache_read
        ) / _PER_MILLION

    def to_json(self) -> dict[str, object]:
        """The JSON form.

        Returns:
            dict[str, object]: JSON-serialisable.
        """
        return {"tiers": [t.to_json() for t in self.tiers], "source": self.source}

    @classmethod
    def from_json(cls, raw: object) -> CloudPricing | None:
        """Parse :meth:`to_json`'s output.

        Args:
            raw (object): A decoded JSON value.

        Returns:
            CloudPricing | None: The pricing, or ``None`` when *raw* holds no
            valid tier.
        """
        if not isinstance(raw, dict):
            return None
        data = cast(dict[str, object], raw)
        raw_tiers = data.get("tiers")
        if not isinstance(raw_tiers, list):
            return None
        tiers = sorted(
            (t for t in (CloudPriceTier.from_json(r) for r in raw_tiers) if t is not None),
            key=lambda t: t.above_input_tokens,
        )
        if not tiers:
            return None
        return cls(tiers=tuple(tiers), source=_str(data.get("source")) or "api")


@dataclass(frozen=True)
class CloudModelInfo:
    """Everything Kōdo knows about one cloud model.

    The store keeps only what the vendor's API reported; the vendor's
    :meth:`~kodo.llms.cloud_catalog.CloudCatalogSource.enrich` fills the rest
    from Kōdo tables on every read.

    Attributes:
        vendor: Vendor key (``"anthropic"``, ...).
        model_id: The string sent to the API; also the lookup key.
        name: Display name; the table's, else the model id.
        description: One line about the model.
        recommendation: "When to pick this" blurb (table only).
        context_window: Maximum input tokens; ``0`` = unknown.
        max_output_tokens: Maximum output tokens; ``0`` = unknown.
        pricing: ``None`` = price unknown (still shown, doc D1).
        thinking_tiers: The thinking tiers this model accepts, in the vendor's
            vocabulary; ``()`` = no tier control on this model.
        thinking_default: This model's own default tier, ``""`` = unknown.
        hints: Vendor-private request-shape facts the vendor's plugin reads
            (e.g. anthropic ``"thinking_mode"``). JSON-serialisable.
        created: Unix seconds; ``0`` = unknown.
        deprecated: Hidden from pickers, still resolvable by id.
    """

    vendor: str
    model_id: str
    name: str
    description: str = ""
    recommendation: str = ""
    context_window: int = 0
    max_output_tokens: int = 0
    pricing: CloudPricing | None = None
    thinking_tiers: tuple[str, ...] = ()
    thinking_default: str = ""
    hints: Mapping[str, HintValue] = field(default_factory=dict)
    created: int = 0
    deprecated: bool = False

    def to_json(self) -> dict[str, object]:
        """The JSON form stored in the cache and the snapshots.

        Returns:
            dict[str, object]: JSON-serialisable.
        """
        return {
            "vendor": self.vendor,
            "model_id": self.model_id,
            "name": self.name,
            "description": self.description,
            "recommendation": self.recommendation,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "pricing": self.pricing.to_json() if self.pricing is not None else None,
            "thinking_tiers": list(self.thinking_tiers),
            "thinking_default": self.thinking_default,
            "hints": dict(self.hints),
            "created": self.created,
            "deprecated": self.deprecated,
        }

    @classmethod
    def from_json(cls, raw: dict[str, object]) -> CloudModelInfo | None:
        """Parse :meth:`to_json`'s output.

        Args:
            raw (dict[str, object]): One decoded model record.

        Returns:
            CloudModelInfo | None: The model, or ``None`` when *raw* has no
            vendor or model id.
        """
        vendor = _str(raw.get("vendor")).strip()
        model_id = _str(raw.get("model_id")).strip()
        if not vendor or not model_id:
            return None
        raw_tiers = raw.get("thinking_tiers")
        tiers = (
            tuple(t for t in raw_tiers if isinstance(t, str)) if isinstance(raw_tiers, list) else ()
        )
        raw_hints = raw.get("hints")
        hints: dict[str, HintValue] = (
            {
                str(k): v
                for k, v in cast(dict[str, object], raw_hints).items()
                if isinstance(v, str | int | float | bool)
            }
            if isinstance(raw_hints, dict)
            else {}
        )
        return cls(
            vendor=vendor,
            model_id=model_id,
            name=_str(raw.get("name")) or model_id,
            description=_str(raw.get("description")),
            recommendation=_str(raw.get("recommendation")),
            context_window=_int(raw.get("context_window")),
            max_output_tokens=_int(raw.get("max_output_tokens")),
            pricing=CloudPricing.from_json(raw.get("pricing")),
            thinking_tiers=tiers,
            thinking_default=_str(raw.get("thinking_default")),
            hints=hints,
            created=_int(raw.get("created")),
            deprecated=raw.get("deprecated") is True,
        )


@dataclass(frozen=True)
class CloudThinkingFamily:
    """One cloud vendor's reasoning-tier mechanism.

    Attributes:
        family: Family slug sent to clients (``thinking_families[vendor].
            family``). One per vendor rather than one shared cloud family:
            the same slug carries a different tier set and a different
            underlying request parameter per vendor, and the client picks its
            per-tier help text off it (kodo-vsix's ``ModeControls.tsx``).
        tiers: The vendor's full ordered vocabulary, lowest intensity first.
            Exactly the values the vendor's API accepts for that parameter.
        default: Tier used when the session has no explicit choice — the
            vendor's own documented API default wherever one exists.
    """

    family: str
    tiers: tuple[str, ...]
    default: str
