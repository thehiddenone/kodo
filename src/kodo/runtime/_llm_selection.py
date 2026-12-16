"""Which LLM a session runs on (doc/SESSION_LLM_BINDING.md §2).

An :class:`LlmSelection` is one LLM card as the sidebar shows it: a local
registry entry with the profile and knob values it launches with, or a cloud
vendor with a snapshot of its tier models. A session keeps two —
``llm_binding`` (what its last prompt ran with) and ``llm_selection`` (what
its next prompt binds to) — in ``transient.json``; an unbound session keeps
neither and follows the sidebar.

The engine never branches on a selection: it overlays it onto the
machine-wide settings (:meth:`LlmSelection.overlay`) and lets the existing
settings lookup (:func:`resolve_model_key`) do the rest.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from kodo.llms import (
    CATALOG_VENDORS,
    DEFAULT_BEDROCK_REGION,
    LaunchChoice,
    get_bedrock_listed_ids,
    get_bedrock_tier_default,
    get_cloud_entry,
    get_cloud_tier_default,
    get_cloud_vendor_display_name,
    get_launch_choice,
    get_local_registry,
)

__all__ = [
    "CLOUD_TIERS",
    "DEFAULT_LOCAL_MODEL",
    "LlmSelection",
    "resolve_bedrock_tier_model",
    "resolve_cloud_tier_model",
    "resolve_model_key",
]

_log = logging.getLogger(__name__)

#: (vendor, tier, model id) of every missing stored pick already warned about.
_warned_missing_picks: set[tuple[str, str, str]] = set()

#: The four cloud effort tiers, in display order.
CLOUD_TIERS: tuple[str, ...] = ("low", "medium", "high", "max")

#: What ``models.local`` means when ``settings.json`` has no such key.
DEFAULT_LOCAL_MODEL = "unsloth-qwen38-27b-ud-q4-k-xl"


def _dict(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _str_map(value: object) -> dict[str, str]:
    return {str(k): str(v) for k, v in _dict(value).items() if v is not None}


def resolve_cloud_tier_model(
    vendor: str,
    tiers: Mapping[str, object],
    tier: str,
    kodo_dir: Path,
    settings: Mapping[str, object] | None = None,
) -> str:
    """The model one effort tier of a cloud-catalog vendor runs on (doc/CLOUD_CATALOG.md §10).

    The stored pick for *tier* when the vendor's catalog holds it (a merely
    deprecated model keeps working); otherwise the tier's default
    (:func:`kodo.llms.get_cloud_tier_default`). A stored pick the catalog no
    longer holds is logged once per process as a ``WARNING`` naming the
    vendor, tier and missing id. With no default either (an empty catalog)
    the stored pick is returned as-is.

    Args:
        vendor: A cloud-catalog vendor key (:data:`kodo.llms.CATALOG_VENDORS`).
        tiers: ``models.cloud.<vendor>`` — ``{tier: model_id}``, possibly
            partial or empty.
        tier: ``'max'``, ``'high'``, ``'medium'``, or ``'low'``.
        kodo_dir: User-level ``~/.kodo`` (for the cloud catalogs).
        settings: The effective settings, for a vendor whose tier defaults
            depend on one (Meta's ``meta_contributor_tier``); ``None`` means
            a fresh install's.

    Returns:
        str: The model id; ``""`` only when nothing is stored and the
        catalog is empty.
    """
    raw = tiers.get(tier)
    stored = str(raw) if raw else ""
    if stored and get_cloud_entry(vendor, stored, kodo_dir) is not None:
        return stored
    default = get_cloud_tier_default(vendor, tier, kodo_dir, settings)
    if stored and (vendor, tier, stored) not in _warned_missing_picks:
        _warned_missing_picks.add((vendor, tier, stored))
        _log.warning(
            "The %s %s-effort model %r is not in the %s catalog; using %r instead",
            vendor,
            tier,
            stored,
            vendor,
            default or stored,
        )
    return default or stored


def _bedrock_region(settings: Mapping[str, object] | None) -> str:
    raw = (settings or {}).get("bedrock_region")
    return str(raw) if raw else DEFAULT_BEDROCK_REGION


def resolve_bedrock_tier_model(
    tiers: Mapping[str, object],
    tier: str,
    kodo_dir: Path,
    settings: Mapping[str, object] | None = None,
) -> str:
    """The model one effort tier of AWS Bedrock runs on (doc/LLM_REGISTRY.md §3b).

    The catalog rule (doc/CLOUD_CATALOG.md D2), applied to the region's
    catalog: the stored pick when the region's fetched catalog lists it
    (hidden models included) or nothing has been fetched for the region yet;
    otherwise the tier's default for the region
    (:func:`kodo.llms.get_bedrock_tier_default`), with a once-per-process
    ``WARNING`` — so a ``us.`` profile left from a US region does not follow
    the user to an EU one.

    Args:
        tiers: ``models.cloud.bedrock`` — ``{tier: model_id}``, possibly partial.
        tier: ``'max'``, ``'high'``, ``'medium'``, or ``'low'``.
        kodo_dir: User-level ``~/.kodo`` (for the Bedrock catalog).
        settings: The effective settings (``bedrock_region``); ``None`` means
            a fresh install's.

    Returns:
        str: The model id; ``""`` when nothing is stored and no default
        qualifies.
    """
    region = _bedrock_region(settings)
    raw = tiers.get(tier)
    stored = str(raw) if raw else ""
    listed = get_bedrock_listed_ids(kodo_dir, region)
    if stored and (not listed or stored in listed):
        return stored
    default = get_bedrock_tier_default(kodo_dir, region, tier)
    if stored and ("bedrock", tier, stored) not in _warned_missing_picks:
        _warned_missing_picks.add(("bedrock", tier, stored))
        _log.warning(
            "The bedrock %s-effort model %r is not in the %s catalog; using %r instead",
            tier,
            stored,
            region,
            default or stored,
        )
    return default or stored


def _uniform_pick_usable(
    vendor: str, model_id: str, kodo_dir: Path, settings: Mapping[str, object]
) -> bool:
    """Whether the "one model for all" pick may run (doc/CLOUD_CATALOG.md §10, D2).

    For a catalog vendor only when its catalog holds the id (deprecated
    included), or the catalog is empty; for Bedrock only when its region's
    catalog lists the id, or nothing has been fetched for the region; always
    for OpenRouter. Otherwise the miss is logged once per process as a
    ``WARNING`` and the caller resolves the tier as if the shortcut were off.
    """
    if vendor == "bedrock":
        listed = get_bedrock_listed_ids(kodo_dir, _bedrock_region(settings))
        if not listed or model_id in listed:
            return True
    elif (
        vendor not in CATALOG_VENDORS
        or get_cloud_entry(vendor, model_id, kodo_dir) is not None
        or not get_cloud_tier_default(vendor, "medium", kodo_dir)
    ):
        return True
    if (vendor, "all", model_id) not in _warned_missing_picks:
        _warned_missing_picks.add((vendor, "all", model_id))
        _log.warning(
            "The %s one-model-for-all pick %r is not in the %s catalog; "
            "using each effort tier's model instead",
            vendor,
            model_id,
            vendor,
        )
    return False


def resolve_model_key(settings: Mapping[str, object], capability: str, kodo_dir: Path) -> str:
    """The registry model key *settings* select for *capability*.

    In ``local`` mode every capability maps to the single selected local
    model. Otherwise OpenRouter's Auto mode wins, then the vendor's "use one
    model for all effort levels" shortcut — for a cloud-catalog vendor only
    while its catalog holds that model (else a once-per-process ``WARNING``
    and the tier resolution below). A cloud-catalog vendor then runs
    the stored pick for the capability when its catalog holds it, else the
    tier's default (:func:`resolve_cloud_tier_model`); Bedrock does the same
    against its region's catalog (:func:`resolve_bedrock_tier_model`).
    OpenRouter falls back through the other tiers (``medium`` first). A bare capability
    name is returned only for a vendor kodo does not know.

    Args:
        settings: A settings dict — the machine-wide one, or a session's
            overlay (:meth:`LlmSelection.overlay`).
        capability: ``'max'``, ``'high'``, ``'medium'``, or ``'low'``.
        kodo_dir: User-level ``~/.kodo`` (for the cloud catalogs).

    Returns:
        str: A local registry name (local mode) or a cloud ``model_id``.
    """
    mode = str(settings.get("mode", "cloud"))
    models_map = _dict(settings.get("models", {}))
    if mode == "local":
        return str(models_map.get("local", DEFAULT_LOCAL_MODEL))

    vendor = str(settings.get("active_cloud_vendor", "anthropic"))
    # Auto mode overrides every tier to the router pseudo-model, regardless of
    # what models.cloud.openrouter holds -- that map is deliberately left
    # untouched so toggling Auto back off restores the Manual picks.
    if vendor == "openrouter" and bool(settings.get("openrouter_auto_mode", False)):
        return "openrouter/auto"
    uniform_vendor = _dict(_dict(models_map.get("cloud_uniform", {})).get(vendor, {}))
    if uniform_vendor.get("enabled"):
        uniform_model_id = uniform_vendor.get("model_id")
        if uniform_model_id and _uniform_pick_usable(
            vendor, str(uniform_model_id), kodo_dir, settings
        ):
            return str(uniform_model_id)
    vendor_map = _dict(_dict(models_map.get("cloud", {})).get(vendor, {}))
    if vendor == "bedrock":
        return resolve_bedrock_tier_model(vendor_map, capability, kodo_dir, settings) or capability
    if vendor in CATALOG_VENDORS:
        return (
            resolve_cloud_tier_model(vendor, vendor_map, capability, kodo_dir, settings)
            or capability
        )
    for key in (capability, "medium", "high", "max", "low"):
        model_id = vendor_map.get(key)
        if model_id:
            return str(model_id)
    return capability


@dataclass(frozen=True)
class LlmSelection:
    """One LLM card: a local entry with its launch choice, or a cloud vendor snapshot.

    Attributes:
        kind: ``"local"`` (kodo-managed GGUF or self-hosted
            ``custom_server_url`` entry) or ``"cloud"``.
        entry: Local registry entry name (``kind == "local"``); ``""`` means
            nothing is selected.
        profile_id: Local user-defined profile id, ``""`` for the Default profile.
        knobs: Local Default-profile knob values.
        vendor: Cloud vendor key (``kind == "cloud"``).
        tiers: Cloud ``{tier: model_id}`` for :data:`CLOUD_TIERS`.
        uniform_enabled: Whether the vendor's "one model for all" is on.
        uniform_model: That one model's id (``""`` when unset).
        openrouter_auto: OpenRouter's Auto mode (meaningful for ``openrouter`` only).
    """

    kind: str
    entry: str = ""
    profile_id: str = ""
    knobs: Mapping[str, str] = field(default_factory=dict)
    vendor: str = ""
    tiers: Mapping[str, str] = field(default_factory=dict)
    uniform_enabled: bool = False
    uniform_model: str = ""
    openrouter_auto: bool = False

    @property
    def is_local(self) -> bool:
        """Whether this is a local card (managed or self-hosted)."""
        return self.kind == "local"

    @property
    def launch_choice(self) -> LaunchChoice:
        """The profile and knobs a local card launches with (empty for cloud)."""
        return LaunchChoice(profile_id=self.profile_id, knobs=dict(self.knobs))

    @classmethod
    def from_json(cls, raw: object) -> LlmSelection | None:
        """Parse a stored or wire selection; ``None`` when *raw* is not one.

        Args:
            raw: A dict as written by :meth:`to_json` (extra keys, e.g. a
                binding's ``command``, are ignored).

        Returns:
            LlmSelection | None: The selection.
        """
        data = _dict(raw)
        kind = data.get("kind")
        if kind == "local":
            return cls(
                kind="local",
                entry=str(data.get("entry", "")),
                profile_id=str(data.get("profile_id", "")),
                knobs=_str_map(data.get("knobs")),
            )
        if kind == "cloud":
            uniform = _dict(data.get("uniform"))
            return cls(
                kind="cloud",
                vendor=str(data.get("vendor", "")),
                tiers={t: m for t, m in _str_map(data.get("tiers")).items() if t in CLOUD_TIERS},
                uniform_enabled=bool(uniform.get("enabled", False)),
                uniform_model=str(uniform.get("model_id") or ""),
                openrouter_auto=bool(data.get("openrouter_auto", False)),
            )
        return None

    def to_json(self) -> dict[str, object]:
        """The stored / wire form (doc/SESSION_LLM_BINDING.md §2).

        Returns:
            dict[str, object]: JSON-serialisable.
        """
        if self.is_local:
            return {
                "kind": "local",
                "entry": self.entry,
                "profile_id": self.profile_id,
                "knobs": dict(self.knobs),
            }
        return {
            "kind": "cloud",
            "vendor": self.vendor,
            "tiers": dict(self.tiers),
            "uniform": {"enabled": self.uniform_enabled, "model_id": self.uniform_model or None},
            "openrouter_auto": self.openrouter_auto,
        }

    @classmethod
    def from_settings(cls, settings: Mapping[str, object], kodo_dir: Path) -> LlmSelection:
        """The card the sidebar shows: *settings*' selection plus the entry's stored launch choice.

        Args:
            settings: The machine-wide settings.
            kodo_dir: User-level ``~/.kodo`` (for the local registry).

        Returns:
            LlmSelection: A snapshot — later sidebar edits do not change it.
        """
        models_map = _dict(settings.get("models", {}))
        if str(settings.get("mode", "cloud")) == "local":
            name = str(models_map.get("local", DEFAULT_LOCAL_MODEL))
            entry = get_local_registry(kodo_dir).get(name)
            choice = get_launch_choice(kodo_dir, entry) if entry is not None else LaunchChoice()
            return cls(
                kind="local",
                entry=name,
                profile_id=choice.profile_id,
                knobs=dict(choice.knobs),
            )
        vendor = str(settings.get("active_cloud_vendor", "anthropic"))
        uniform = _dict(_dict(models_map.get("cloud_uniform", {})).get(vendor, {}))
        return cls(
            kind="cloud",
            vendor=vendor,
            tiers={
                t: m
                for t, m in _str_map(_dict(models_map.get("cloud", {})).get(vendor)).items()
                if t in CLOUD_TIERS
            },
            uniform_enabled=bool(uniform.get("enabled", False)),
            uniform_model=str(uniform.get("model_id") or ""),
            openrouter_auto=vendor == "openrouter"
            and bool(settings.get("openrouter_auto_mode", False)),
        )

    def overlay(self, settings: Mapping[str, object]) -> dict[str, object]:
        """*settings* with this card selected in them, for every settings-driven lookup.

        Only the keys a card owns change: ``mode`` and ``models.local``, or
        ``mode``, ``active_cloud_vendor``, ``models.cloud.<vendor>``,
        ``models.cloud_uniform.<vendor>`` and ``openrouter_auto_mode``.

        Args:
            settings: The machine-wide settings (not mutated).

        Returns:
            dict[str, object]: A new settings dict.
        """
        result = copy.deepcopy(dict(settings))
        models_map = _dict(result.get("models", {}))
        result["models"] = models_map
        if self.is_local:
            result["mode"] = "local"
            models_map["local"] = self.entry
            return result
        result["mode"] = "cloud"
        result["active_cloud_vendor"] = self.vendor
        cloud = _dict(models_map.get("cloud", {}))
        cloud[self.vendor] = dict(self.tiers)
        models_map["cloud"] = cloud
        uniform = _dict(models_map.get("cloud_uniform", {}))
        uniform[self.vendor] = {
            "enabled": self.uniform_enabled,
            "model_id": self.uniform_model or None,
        }
        models_map["cloud_uniform"] = uniform
        if self.vendor == "openrouter":
            result["openrouter_auto_mode"] = self.openrouter_auto
        return result

    def label(self, settings: Mapping[str, object], capability: str, kodo_dir: Path) -> str:
        """The card's display name, as the header line and the change element show it.

        Args:
            settings: The machine-wide settings (the overlay base).
            capability: The top-level agent's capability tier — which of a
                cloud card's models the label names.
            kodo_dir: User-level ``~/.kodo``.

        Returns:
            str: A local entry's description (else its name), or
            ``"<Vendor> · <model>"`` for a cloud card.
        """
        if self.is_local:
            entry = get_local_registry(kodo_dir).get(self.entry)
            return (entry.description or entry.name) if entry is not None else self.entry
        model_id = resolve_model_key(self.overlay(settings), capability, kodo_dir)
        cloud_entry = get_cloud_entry(self.vendor, model_id, kodo_dir)
        model = cloud_entry.name if cloud_entry is not None else model_id
        return f"{get_cloud_vendor_display_name(self.vendor)} · {model}"
