"""Cloud thinking-tier families: vendor -> which reasoning-tiering mechanism
that vendor's API exposes, the tier slugs it accepts, and its default tier.

The cloud counterpart of :mod:`kodo.llms.local_registry._thinking` (which is
keyed by a local model's ``base_llm``). Every registered cloud vendor has an
entry here, so the session's ``thinking_level`` (doc/SESSIONS.md) is a real,
user-adjustable control on **every** vendor rather than a fixed per-model
constant baked into each plugin.

The seven catalog vendors' families come from each vendor's catalog source
(``kodo.llms.<vendor>.CATALOG_SOURCE.thinking_family``, defined in that
vendor's ``_catalog_table.py``); OpenRouter's and Bedrock's live here. The
map is built on first access, so importing :mod:`kodo.llms` imports no vendor
package.

Two consumers read this table and nothing else:

* :mod:`kodo.runtime._engine._llm` — validates ``thinking_level.set``,
  re-derives the session tier when the active vendor changes, and decides
  whether to splice ``thinking_level`` into a ``stream_query`` call.
* :func:`kodo.server._app._thinking_families_payload` — the client-facing
  ``thinking_families`` catalog (doc/WS_PROTOCOL.md §5.12a), merged with the
  local-registry entries.

Keeping both on one table is deliberate: OpenRouter (the first vendor to get
this control) had its tier list written out twice — once in the engine, once
in the server payload — with a comment on each begging the next editor to
keep them in sync. Eight vendors of that would be a guaranteed drift bug.

**The tier slugs here are the vendor's own API vocabulary, not a normalised
kōdo scale.** They differ per vendor on purpose (Google has no ``max``,
DeepSeek/Kimi have no ``medium``, Alibaba has no ``minimal`` or ``max``), so
the tier the user sees is always exactly the value the plugin sends. Each
plugin owns the translation from tier to its own request shape, including
per-model clamping where one of a vendor's models accepts a narrower set than
the vendor as a whole — each catalogued model's own ``thinking_tiers``,
clamped by :meth:`kodo.llms.cloud_catalog.CloudCatalogView.request_tier`.

A tier set is deliberately **vendor-scoped, never model-scoped**: one session
talks to several of a vendor's models in a single turn (each agent capability
tier resolves its own ``model_id`` — see
``LLMPlumbingMixin._resolve_model_key``), so a per-model tier list could not
describe "this session's thinking level" at all.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

from .cloud_catalog import CATALOG_VENDORS, CloudThinkingFamily, catalog_source

__all__ = [
    "CLOUD_THINKING_FAMILIES",
    "CloudThinkingFamily",
    "cloud_thinking_default_tier",
    "cloud_thinking_family",
    "cloud_thinking_tiers",
]

#: The families of the vendors that have no catalog source.
_RUNTIME_CATALOG_FAMILIES: dict[str, CloudThinkingFamily] = {
    # OpenRouter's unified `reasoning.effort`
    # (https://openrouter.ai/docs/guides/best-practices/reasoning-tokens) — the
    # first vendor to get this control (doc/LLM_REGISTRY.md §3a). The API also
    # takes "none"/"minimal"/"xhigh"; the plugin clamps a session tier to the
    # target model's own supported efforts, so it may send "minimal" or
    # "xhigh", never "none".
    "openrouter": CloudThinkingFamily(
        family="openrouter_reasoning_effort",
        tiers=("low", "medium", "high", "max"),
        default="medium",
    ),
    # Converse does have a top-level `outputConfig.effort` taking exactly
    # these five tiers (botocore's service model, though not the published
    # API reference), but it can't carry adaptive thinking on its own -- that
    # needs `thinking: {"type": "adaptive"}` via `additionalModelRequestFields`,
    # which Bedrock validates against the target model. So these tiers are
    # Claude-on-Bedrock's `output_config.effort` scale (https://docs.aws.amazon.com/bedrock/latest/userguide/
    # claude-messages-adaptive-thinking.html), matching the "anthropic" family,
    # and `kodo.llms.bedrock._reasoning` sends *nothing* for the families kodo
    # hasn't verified rather than risking a ValidationException -- so the
    # control is a documented no-op on non-Claude Bedrock models, which the
    # client's tier tooltips say out loud. Default `high` is Claude's own
    # documented default there.
    "bedrock": CloudThinkingFamily(
        family="bedrock_effort",
        tiers=("low", "medium", "high", "xhigh", "max"),
        default="high",
    ),
}


class _CloudThinkingFamilies(Mapping[str, CloudThinkingFamily]):
    """Vendor key → thinking family, built from the catalog sources on first access."""

    __built: dict[str, CloudThinkingFamily] | None

    def __init__(self) -> None:
        """Create the mapping empty; the sources are read on first access."""
        self.__built = None

    def __getitem__(self, vendor: str) -> CloudThinkingFamily:
        return self.__families()[vendor]

    def __iter__(self) -> Iterator[str]:
        return iter(self.__families())

    def __len__(self) -> int:
        return len(self.__families())

    def __families(self) -> dict[str, CloudThinkingFamily]:
        if self.__built is None:
            built: dict[str, CloudThinkingFamily] = {}
            for vendor in CATALOG_VENDORS:
                source = catalog_source(vendor)
                if source is not None and source.thinking_family is not None:
                    built[vendor] = source.thinking_family
            built.update(_RUNTIME_CATALOG_FAMILIES)
            self.__built = built
        return self.__built


#: vendor key -> that vendor's thinking-tier family. Every registered vendor
#: appears here; a vendor missing from this map has no thinking control at all
#: (the client renders "Thinking: N/A" and ``thinking_level`` stays ``""``).
CLOUD_THINKING_FAMILIES: Mapping[str, CloudThinkingFamily] = _CloudThinkingFamilies()


def cloud_thinking_family(vendor: str) -> str | None:
    """Which reasoning-tiering mechanism *vendor* uses, if any.

    Args:
        vendor (str): Cloud vendor key (``"anthropic"``, ``"openai"``, ...).

    Returns:
        str | None: The family slug, or ``None`` for an unknown vendor (or one
        with no thinking mechanism — none today).
    """
    entry = CLOUD_THINKING_FAMILIES.get(vendor)
    return entry.family if entry is not None else None


def cloud_thinking_tiers(vendor: str) -> tuple[str, ...]:
    """The ordered tier slugs *vendor* supports, or ``()`` if none.

    Args:
        vendor (str): Cloud vendor key.

    Returns:
        tuple[str, ...]: Ordered tier slugs, lowest intensity first.
    """
    entry = CLOUD_THINKING_FAMILIES.get(vendor)
    return entry.tiers if entry is not None else ()


def cloud_thinking_default_tier(vendor: str) -> str:
    """The default tier slug for *vendor*'s thinking family.

    Args:
        vendor (str): Cloud vendor key.

    Returns:
        str: The vendor's default tier, or ``""`` if it has no family.
    """
    entry = CLOUD_THINKING_FAMILIES.get(vendor)
    return entry.default if entry is not None else ""
