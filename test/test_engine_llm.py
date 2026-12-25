"""Tests for ``kodo.runtime._engine._llm.LLMPlumbingMixin``.

Plugin/model resolution, the LLM request log dir, entry-agent capability
lookup, and the two silent (never-streamed) call shapes: the return_result
turn and the multi-round silent tool loop — driven against a fake
``LLMGateway``/key provider rather than the real Anthropic/llama.cpp plugins.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kodo.agents import AgentRegistry
from kodo.common import ApiKey
from kodo.llms import (
    CATALOG_VENDORS,
    CLOUD_THINKING_FAMILIES,
    CloudCatalogView,
    CloudModelInfo,
    LLMRouting,
    Message,
    ThinkingDelta,
    ThinkingSignature,
    TokenDelta,
    ToolCallEvent,
    TurnEnd,
    Usage,
    catalog_source,
    get_cloud_catalog_status,
    get_cloud_tier_default,
    is_cloud_catalog_stale,
)
from kodo.llms.cloud_catalog import CloudCatalogStore
from kodo.runtime import WorkflowEngine
from kodo.runtime._engine import _llm
from kodo.runtime._engine._shared import SilentLoopTexts
from kodo.runtime._session import SessionState

_AGENTS_DIR = Path(__file__).resolve().parents[1] / "src" / "kodo" / "agents"

_FAR_FUTURE_DEADLINE = time.time() + 10_000
# Cloud routing for call sites that don't exercise thinking_level: makes
# LLMPlumbingMixin._thinking_kwargs() short-circuit to {} exactly like the
# bare SimpleNamespace() these calls used to pass (which _thinking_kwargs now
# reads .residence off).
_ROUTING = LLMRouting(residence="cloud")


class _FakeGateway:
    def __init__(self, batches: list[list[object]]) -> None:
        self._batches = list(batches)
        self.calls: list[dict[str, object]] = []

    async def stream_query(self, **kwargs: object):
        self.calls.append(kwargs)
        batch = self._batches.pop(0) if self._batches else []
        for event in batch:
            yield event


class _FakeEmitters:
    def __init__(self) -> None:
        self.cost_total = 0.0
        self.usage_totals_calls = 0
        self.token_usages: list[object] = []

    def add_cost(self, usd: float) -> None:
        self.cost_total += usd

    def add_tokens_from_usage(self, usage: object) -> None:
        self.token_usages.append(usage)

    async def emit_usage_totals(self) -> None:
        self.usage_totals_calls += 1


class _FakeKeyProvider:
    def __init__(self, *, api_key: str = "sk-test", error: str | None = None) -> None:
        self.api_key = api_key
        self.error = error
        self.requested: list[str] = []

    async def get_key(self, vendor: str) -> ApiKey:
        self.requested.append(vendor)
        return ApiKey(vendor=vendor, api_key=self.api_key, error=self.error)


def _make_engine(
    *,
    settings: dict[str, object] | None = None,
    gateway: _FakeGateway | None = None,
    key_provider: _FakeKeyProvider | None = None,
) -> WorkflowEngine:
    engine = object.__new__(WorkflowEngine)
    engine._get_settings = lambda: settings if settings is not None else {}
    # An unbound session: every lookup reads the settings above as-is.
    engine._transient = SimpleNamespace(llm_binding=None, llm_selection=None)
    engine._sink = SimpleNamespace()
    engine._orch_session_id = "sess-1"
    engine._workspace_layout = SimpleNamespace(llm_requests_dir=Path("/tmp/llm_requests"))
    engine._key_provider = key_provider or _FakeKeyProvider()
    engine._gateway = gateway or _FakeGateway([])
    engine._emitters = _FakeEmitters()
    engine._session = SessionState(session_id="s1")
    # Enough registry surface for ``agent_tool_specs`` (the only thing these
    # turns need it for); tests that exercise the registry itself override it.
    engine._registry = SimpleNamespace(
        run_subagent_specs=lambda name: [],
        return_result_specs=lambda name: [],
    )
    return engine


def _usage(**overrides: object) -> Usage:
    fields = dict(
        input_tokens=10, output_tokens=5, cache_write_tokens=0, cache_read_tokens=0, model="m"
    )
    fields.update(overrides)
    return Usage(**fields)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _isolated_kodo_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point kodo_user_dir() at an empty tmp dir so local-registry lookups
    don't depend on the real developer machine's ~/.kodo custom entries."""
    monkeypatch.setattr(_llm, "kodo_user_dir", lambda: tmp_path)


# ---------------------------------------------------------------------------
# _resolve_model_key
# ---------------------------------------------------------------------------


def test_resolve_model_key_local_mode_uses_configured_local_model() -> None:
    engine = _make_engine(settings={"mode": "local", "models": {"local": "my-local-model"}})
    assert engine._resolve_model_key("high") == "my-local-model"


def test_resolve_model_key_local_mode_default_when_unset() -> None:
    engine = _make_engine(settings={"mode": "local"})
    assert engine._resolve_model_key("high") == "unsloth-qwen38-27b-ud-q4-k-xl"


def test_resolve_model_key_cloud_mode_exact_capability_hit() -> None:
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {"cloud": {"anthropic": {"high": "claude-opus-4-8"}}},
        }
    )
    assert engine._resolve_model_key("high") == "claude-opus-4-8"


def test_resolve_model_key_cloud_mode_does_not_borrow_another_tiers_pick() -> None:
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {"cloud": {"anthropic": {"low": "claude-fable-5"}}},
        }
    )
    # "high" has no stored pick: it runs the tier's catalog default, not another tier's pick.
    assert engine._resolve_model_key("high") == get_cloud_tier_default(
        "anthropic", "high", _llm.kodo_user_dir()
    )


def test_resolve_model_key_cloud_mode_without_picks_uses_the_tier_default() -> None:
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": "anthropic"})
    for tier in ("low", "medium", "high", "max"):
        assert engine._resolve_model_key(tier) == get_cloud_tier_default(
            "anthropic", tier, _llm.kodo_user_dir()
        )


def test_resolve_model_key_unknown_vendor_falls_back_to_capability_name() -> None:
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": "no-such-vendor"})
    assert engine._resolve_model_key("high") == "high"


def test_resolve_model_key_malformed_vendor_map_is_tolerated() -> None:
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {"cloud": {"anthropic": "not-a-dict"}},
        }
    )
    assert engine._resolve_model_key("high") == get_cloud_tier_default(
        "anthropic", "high", _llm.kodo_user_dir()
    )


def test_resolve_model_key_malformed_models_map_is_tolerated() -> None:
    engine = _make_engine(
        settings={"mode": "cloud", "active_cloud_vendor": "anthropic", "models": "not-a-dict"}
    )
    assert engine._resolve_model_key("high") == get_cloud_tier_default(
        "anthropic", "high", _llm.kodo_user_dir()
    )


def test_resolve_model_key_openrouter_manual_mode_uses_per_tier_pick() -> None:
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openrouter",
            "models": {"cloud": {"openrouter": {"high": "anthropic/claude-sonnet-4"}}},
        }
    )
    assert engine._resolve_model_key("high") == "anthropic/claude-sonnet-4"


def test_resolve_model_key_openrouter_auto_mode_overrides_every_tier() -> None:
    # Even though "high" has an explicit manual pick, openrouter_auto_mode
    # forces every tier to the router pseudo-model regardless.
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openrouter",
            "openrouter_auto_mode": True,
            "models": {"cloud": {"openrouter": {"high": "anthropic/claude-sonnet-4"}}},
        }
    )
    assert engine._resolve_model_key("high") == "openrouter/auto"
    assert engine._resolve_model_key("low") == "openrouter/auto"


def test_resolve_model_key_openrouter_auto_mode_does_not_mutate_settings() -> None:
    """Toggling Auto off must restore the untouched manual per-tier picks."""
    models_map = {"cloud": {"openrouter": {"high": "anthropic/claude-sonnet-4"}}}
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openrouter",
            "openrouter_auto_mode": True,
            "models": models_map,
        }
    )
    engine._resolve_model_key("high")
    assert models_map["cloud"]["openrouter"] == {"high": "anthropic/claude-sonnet-4"}


def test_resolve_model_key_openrouter_auto_mode_false_uses_manual_map() -> None:
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openrouter",
            "openrouter_auto_mode": False,
            "models": {"cloud": {"openrouter": {"high": "anthropic/claude-sonnet-4"}}},
        }
    )
    assert engine._resolve_model_key("high") == "anthropic/claude-sonnet-4"


def test_resolve_model_key_cloud_uniform_overrides_every_tier() -> None:
    # Even though "high" has an explicit per-tier pick, the enabled uniform
    # shortcut forces every tier to its model regardless.
    uniform_entry = {"enabled": True, "model_id": "claude-haiku-4-5-20251001"}
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {
                "cloud": {"anthropic": {"high": "claude-opus-5"}},
                "cloud_uniform": {"anthropic": uniform_entry},
            },
        }
    )
    assert engine._resolve_model_key("high") == "claude-haiku-4-5-20251001"
    assert engine._resolve_model_key("low") == "claude-haiku-4-5-20251001"


def test_resolve_model_key_cloud_uniform_does_not_mutate_settings() -> None:
    """Toggling the shortcut off must restore the untouched per-tier picks."""
    uniform_entry = {"enabled": True, "model_id": "claude-haiku-4-5-20251001"}
    models_map = {
        "cloud": {"anthropic": {"high": "claude-opus-5"}},
        "cloud_uniform": {"anthropic": uniform_entry},
    }
    engine = _make_engine(
        settings={"mode": "cloud", "active_cloud_vendor": "anthropic", "models": models_map}
    )
    engine._resolve_model_key("high")
    assert models_map["cloud"]["anthropic"] == {"high": "claude-opus-5"}


def test_resolve_model_key_cloud_uniform_disabled_uses_per_tier_map() -> None:
    uniform_entry = {"enabled": False, "model_id": "claude-haiku-4-5-20251001"}
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {
                "cloud": {"anthropic": {"high": "claude-opus-5"}},
                "cloud_uniform": {"anthropic": uniform_entry},
            },
        }
    )
    assert engine._resolve_model_key("high") == "claude-opus-5"


def test_resolve_model_key_cloud_uniform_enabled_but_no_model_id_uses_per_tier_map() -> None:
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {
                "cloud": {"anthropic": {"high": "claude-opus-5"}},
                "cloud_uniform": {"anthropic": {"enabled": True, "model_id": None}},
            },
        }
    )
    assert engine._resolve_model_key("high") == "claude-opus-5"


def test_resolve_model_key_openrouter_auto_mode_wins_over_cloud_uniform() -> None:
    # A hand-edited settings.json could set both; auto_mode is checked first.
    uniform_entry = {"enabled": True, "model_id": "anthropic/claude-sonnet-4"}
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openrouter",
            "openrouter_auto_mode": True,
            "models": {"cloud_uniform": {"openrouter": uniform_entry}},
        }
    )
    assert engine._resolve_model_key("high") == "openrouter/auto"


# ---------------------------------------------------------------------------
# _resolve_plugin
# ---------------------------------------------------------------------------


async def test_resolve_plugin_local_residence() -> None:
    engine = _make_engine(
        settings={"mode": "local", "models": {"local": "atomicchat-qwen36-27b-q8"}}
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "atomicchat-qwen36-27b-q8"
    assert routing.residence == "local"
    assert engine._current_vendor is None
    assert plugin.name == "llamacpp"


async def test_resolve_plugin_cloud_residence_success() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-abc")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "anthropic",
            "models": {"cloud": {"anthropic": {"medium": "claude-opus-4-8"}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "claude-opus-4-8"
    assert routing.residence == "cloud"
    assert routing.vendor == "anthropic"
    assert engine._current_vendor == "anthropic"
    assert plugin.name == "anthropic"
    assert key_provider.requested == ["anthropic"]


async def test_resolve_plugin_cloud_residence_success_openai() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-oai")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openai",
            "models": {"cloud": {"openai": {"medium": "gpt-5.6-terra"}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "gpt-5.6-terra"
    assert routing.residence == "cloud"
    assert routing.vendor == "openai"
    assert engine._current_vendor == "openai"
    assert plugin.name == "openai"
    assert key_provider.requested == ["openai"]


async def test_resolve_plugin_cloud_residence_success_meta() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-meta")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "meta",
            "models": {"cloud": {"meta": {"medium": "muse-spark-1.2"}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "muse-spark-1.2"
    assert routing.residence == "cloud"
    assert routing.vendor == "meta"
    assert engine._current_vendor == "meta"
    assert plugin.name == "meta"
    assert key_provider.requested == ["meta"]


async def test_resolve_plugin_meta_contributor_tier_threaded_into_plugin() -> None:
    """settings.json's meta_contributor_tier reaches MusePlugin's constructor."""
    key_provider = _FakeKeyProvider(api_key="sk-meta")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "meta",
            "models": {"cloud": {"meta": {"medium": "muse-spark-1.2"}}},
            "meta_contributor_tier": True,
        },
        key_provider=key_provider,
    )

    plugin, _model_id, _routing = await engine._resolve_plugin("medium")

    # _resolve_plugin wraps the vendor plugin in LoggingLLMPlugin -- reach
    # through ._inner for the raw MusePlugin instance the factory built.
    assert plugin._inner._MusePlugin__contributor is True


async def test_resolve_plugin_force_model_key_overrides_settings() -> None:
    engine = _make_engine(
        settings={"mode": "local", "models": {"local": "atomicchat-qwen36-27b-q8"}}
    )

    _plugin, model_id, _routing = await engine._resolve_plugin(
        "medium", force_model_key="atomicchat-qwen36-27b-q8"
    )

    assert model_id == "atomicchat-qwen36-27b-q8"


async def test_resolve_plugin_cloud_residence_success_google() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-google")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "google",
            "models": {"cloud": {"google": {"medium": "gemini-3.6-flash"}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "gemini-3.6-flash"
    assert routing.residence == "cloud"
    assert routing.vendor == "google"
    assert engine._current_vendor == "google"
    assert plugin.name == "google"
    assert key_provider.requested == ["google"]


async def test_resolve_plugin_cloud_residence_success_alibaba() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-alibaba")
    default = get_cloud_tier_default("alibaba", "medium", _llm.kodo_user_dir())
    picked = next(
        m.model_id
        for m in CloudCatalogView("alibaba", _llm.kodo_user_dir()).models()
        if m.model_id != default
    )
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "alibaba",
            "models": {"cloud": {"alibaba": {"medium": picked}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == picked
    assert routing.residence == "cloud"
    assert routing.vendor == "alibaba"
    assert engine._current_vendor == "alibaba"
    assert plugin.name == "alibaba"
    assert key_provider.requested == ["alibaba"]


async def test_resolve_plugin_cloud_residence_success_deepseek(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_source("deepseek", monkeypatch)  # the opportunistic refresh must not reach DeepSeek
    picked = CloudCatalogStore(tmp_path).read("deepseek").visible[-1].model_id
    key_provider = _FakeKeyProvider(api_key="sk-deepseek")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "deepseek",
            "models": {"cloud": {"deepseek": {"medium": picked}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == picked
    assert routing.residence == "cloud"
    assert routing.vendor == "deepseek"
    assert engine._current_vendor == "deepseek"
    assert plugin.name == "deepseek"
    assert key_provider.requested == ["deepseek"]


async def test_resolve_plugin_cloud_residence_success_kimi() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-kimi")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "kimi",
            "models": {"cloud": {"kimi": {"medium": "kimi-k2.7-code"}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "kimi-k2.7-code"
    assert routing.residence == "cloud"
    assert routing.vendor == "kimi"
    assert engine._current_vendor == "kimi"
    assert plugin.name == "kimi"
    assert key_provider.requested == ["kimi"]


async def test_resolve_plugin_cloud_residence_success_openrouter() -> None:
    key_provider = _FakeKeyProvider(api_key="sk-or")
    engine = _make_engine(
        settings={
            "mode": "cloud",
            "active_cloud_vendor": "openrouter",
            "models": {"cloud": {"openrouter": {"medium": "anthropic/claude-sonnet-4"}}},
        },
        key_provider=key_provider,
    )

    plugin, model_id, routing = await engine._resolve_plugin("medium")

    assert model_id == "anthropic/claude-sonnet-4"
    assert routing.residence == "cloud"
    assert routing.vendor == "openrouter"
    assert engine._current_vendor == "openrouter"
    assert plugin.name == "openrouter"
    assert key_provider.requested == ["openrouter"]


async def test_resolve_plugin_rejects_unsupported_vendor_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every vendor _cloud_registry.py currently knows about (including
    # OpenRouter, 2026-08-17) is now registered in _VENDOR_PLUGIN_FACTORIES,
    # so this test can no longer point at a *real* vendor name -- it
    # monkeypatches get_cloud_vendor_module to return a dotted module string
    # that deliberately has no _VENDOR_PLUGIN_FACTORIES entry, simulating a
    # vendor registered in _cloud_registry.py but not yet wired into
    # _resolve_plugin's factory map (a genuine mid-rollout state, same one
    # this test caught for kimi and then openrouter before they each went
    # live). If a future vendor addition needs this stand-in module path,
    # just keep it a name nothing else will ever register.
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": "not-yet-wired"})
    monkeypatch.setattr(_llm, "get_cloud_vendor_module", lambda vendor: "kodo.llms.not_yet_wired")

    with pytest.raises(RuntimeError, match="Unsupported cloud vendor"):
        await engine._resolve_plugin("medium")


async def test_resolve_plugin_raises_when_key_rejected() -> None:
    key_provider = _FakeKeyProvider(error="user cancelled")
    engine = _make_engine(
        settings={"mode": "cloud", "active_cloud_vendor": "anthropic"}, key_provider=key_provider
    )

    with pytest.raises(RuntimeError, match="API key request rejected"):
        await engine._resolve_plugin("medium")


async def test_resolve_plugin_falls_back_to_settings_vendor_when_model_unknown() -> None:
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": "anthropic"})

    _plugin, model_id, routing = await engine._resolve_plugin(
        "medium", force_model_key="totally-unknown-model-id"
    )

    assert model_id == "totally-unknown-model-id"
    assert routing.vendor == "anthropic"


# ---------------------------------------------------------------------------
# Opportunistic catalog refresh (doc/CLOUD_CATALOG.md §8 trigger 5)
# ---------------------------------------------------------------------------


def _live_source(vendor: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make *vendor*'s source live with a recording fetch; returns the keys it was called with."""
    source = catalog_source(vendor)
    assert source is not None
    keys: list[str] = []
    models = [CloudModelInfo(vendor=vendor, model_id="fetched-model", name="f")]

    async def fetch(api_key: str, session: object) -> list[CloudModelInfo]:
        keys.append(api_key)
        return models

    monkeypatch.setattr(type(source), "live", property(lambda self: True))
    monkeypatch.setattr(source, "fetch", fetch)
    return keys


async def _settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_resolving_a_stale_vendor_starts_a_background_refresh(
    vendor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = _live_source(vendor, monkeypatch)
    engine = _make_engine(
        settings={"mode": "cloud", "active_cloud_vendor": vendor},
        key_provider=_FakeKeyProvider(api_key="sk-live"),
    )
    await engine._resolve_plugin("medium")
    await _settle()
    assert keys == ["sk-live"]
    assert get_cloud_catalog_status(vendor, tmp_path).fetched_at is not None
    assert not is_cloud_catalog_stale(vendor, tmp_path)


async def test_a_fresh_catalog_is_not_refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    keys = _live_source(vendor, monkeypatch)
    CloudCatalogStore(tmp_path).write(
        vendor, [CloudModelInfo(vendor=vendor, model_id="m", name="m")], time.time()
    )
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": vendor})
    await engine._resolve_plugin("medium")
    await _settle()
    assert keys == []


async def test_a_table_backed_vendor_is_not_refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    monkeypatch.setattr(type(source), "live", property(lambda self: False))
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": vendor})
    await engine._resolve_plugin("medium")
    await _settle()
    assert get_cloud_catalog_status(vendor, tmp_path).fetched_at is None


async def test_the_turn_never_waits_for_the_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    release = asyncio.Event()

    async def hanging_fetch(api_key: str, session: object) -> list[CloudModelInfo]:
        await release.wait()
        raise RuntimeError("vendor down")

    monkeypatch.setattr(type(source), "live", property(lambda self: True))
    monkeypatch.setattr(source, "fetch", hanging_fetch)
    engine = _make_engine(settings={"mode": "cloud", "active_cloud_vendor": vendor})
    plugin, _model_id, routing = await asyncio.wait_for(engine._resolve_plugin("medium"), 1.0)
    assert routing.vendor == vendor and plugin.name == vendor
    release.set()
    await _settle()
    status = get_cloud_catalog_status(vendor, tmp_path)
    assert status.fetched_at is None
    assert status.refresh_error is not None and "vendor down" in status.refresh_error


# ---------------------------------------------------------------------------
# _thinking_kwargs -- every cloud vendor alongside local (doc/LLM_REGISTRY.md §4.5a)
# ---------------------------------------------------------------------------


def test_thinking_kwargs_includes_level_for_every_cloud_vendor_with_a_family() -> None:
    """Read off the family catalog, not a hardcoded vendor list: a vendor that
    advertises a thinking family but never receives the tier would show a live
    control that does nothing."""
    engine = _make_engine()
    engine._session.thinking_level = "high"
    for vendor in CLOUD_THINKING_FAMILIES:
        assert engine._thinking_kwargs(LLMRouting(residence="cloud", vendor=vendor)) == {
            "thinking_level": "high"
        }


def test_thinking_kwargs_empty_for_cloud_vendor_without_a_family() -> None:
    engine = _make_engine()
    engine._session.thinking_level = "high"
    assert engine._thinking_kwargs(LLMRouting(residence="cloud", vendor="not-a-vendor")) == {}


def test_thinking_kwargs_includes_level_for_openrouter_routing() -> None:
    engine = _make_engine()
    engine._session.thinking_level = "high"
    assert engine._thinking_kwargs(LLMRouting(residence="cloud", vendor="openrouter")) == {
        "thinking_level": "high"
    }


def test_thinking_kwargs_still_includes_level_for_local_routing() -> None:
    engine = _make_engine()
    engine._session.thinking_level = "unlimited"
    assert engine._thinking_kwargs(LLMRouting(residence="local")) == {"thinking_level": "unlimited"}


def test_thinking_kwargs_empty_for_openrouter_routing_when_level_unset() -> None:
    engine = _make_engine()
    engine._session.thinking_level = ""
    assert engine._thinking_kwargs(LLMRouting(residence="cloud", vendor="openrouter")) == {}


# ---------------------------------------------------------------------------
# _llm_logs_dir / _clear_llm_request_logs
# ---------------------------------------------------------------------------


def test_llm_logs_dir_uses_session_id() -> None:
    engine = _make_engine()
    assert engine._llm_logs_dir() == Path("/tmp/llm_requests/sess-1")


def test_llm_logs_dir_falls_back_to_unbound() -> None:
    engine = _make_engine()
    engine._orch_session_id = ""
    assert engine._llm_logs_dir() == Path("/tmp/llm_requests/unbound")


def test_clear_llm_request_logs_noop_when_dir_missing(tmp_path: Path) -> None:
    engine = _make_engine()
    engine._workspace_layout = SimpleNamespace(llm_requests_dir=tmp_path / "nope")
    engine._clear_llm_request_logs()  # must not raise


def test_clear_llm_request_logs_removes_files_and_dirs(tmp_path: Path) -> None:
    engine = _make_engine()
    logs_dir = tmp_path / "llm_requests" / "sess-1"
    logs_dir.mkdir(parents=True)
    (logs_dir / "req1.json").write_text("{}")
    (logs_dir / "subdir").mkdir()
    (logs_dir / "subdir" / "nested.json").write_text("{}")
    engine._workspace_layout = SimpleNamespace(llm_requests_dir=tmp_path / "llm_requests")

    engine._clear_llm_request_logs()

    assert list(logs_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# _top_agent_name / _top_agent_capability
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        # Agent names, the vocabulary the selection is moving to...
        ("kodo_problem_solver", "kodo_problem_solver"),
        ("kodo_guide", "kodo_guide"),
        # ...while a selection naming no registered agent comes back *unchanged*,
        # so the worker can name the missing agent to the user rather than
        # silently running the session as the default. Covers the pre-``kodo_``
        # vocabulary, whose aliases went with the rename, and an agent the user
        # has uninstalled.
        ("problem_solving", "problem_solving"),
        ("guided", "guided"),
        ("anything_else", "anything_else"),
        # An *empty* selection is a session that never chose, not a stale one,
        # so it still resolves to the registry's declared default.
        ("", "kodo_problem_solver"),
    ],
)
def test_top_agent_name(selection: str, expected: str) -> None:
    engine = _make_engine()
    engine._registry = AgentRegistry(_AGENTS_DIR)
    engine._session.top_agent = selection
    assert engine._top_agent_name() == expected


def test_top_agent_capability_reads_registry() -> None:
    engine = _make_engine()
    engine._session.top_agent = "kodo_guide"
    engine._registry = SimpleNamespace(
        get=lambda name: SimpleNamespace(capability="high"),
        resolve_top_agent=lambda value: value,
        knows_top_agent=lambda value: True,
    )
    assert engine._top_agent_capability() == "high"


def test_top_agent_capability_defaults_to_medium_on_error() -> None:
    engine = _make_engine()
    engine._session.top_agent = "kodo_guide"

    def _raise(name: str):
        raise RuntimeError("not registered")

    engine._registry = SimpleNamespace(get=_raise, resolve_top_agent=lambda value: value)
    assert engine._top_agent_capability() == "medium"


# ---------------------------------------------------------------------------
# _run_silent_return_turn
# ---------------------------------------------------------------------------


async def test_run_silent_return_turn_captures_text_and_result() -> None:
    events = [
        TokenDelta(text="hello "),
        TokenDelta(text="world"),
        ToolCallEvent(
            tool_use_id="tu_1", tool_name="return_result", tool_input={"result": {"summary": "x"}}
        ),
        TurnEnd(usage=_usage(), stop_reason="tool_use"),
    ]
    gateway = _FakeGateway([events])
    engine = _make_engine(gateway=gateway)
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())

    result, text = await engine._run_silent_return_turn(
        _ROUTING, SimpleNamespace(), "model-x", agent, [Message(role="user", content="hi")]
    )

    assert result == {"summary": "x"}
    assert text == "hello world"
    assert engine._emitters.usage_totals_calls == 1
    assert len(engine._emitters.token_usages) == 1


async def test_run_silent_return_turn_ignores_non_return_result_tool_calls() -> None:
    events = [
        ToolCallEvent(tool_use_id="tu_1", tool_name="other_tool", tool_input={"result": {"x": 1}}),
        TurnEnd(usage=_usage(), stop_reason="tool_use"),
    ]
    engine = _make_engine(gateway=_FakeGateway([events]))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())

    result, text = await engine._run_silent_return_turn(
        _ROUTING, SimpleNamespace(), "model-x", agent, []
    )

    assert result is None
    assert text == ""


async def test_run_silent_return_turn_ignores_non_dict_result_payload() -> None:
    events = [
        ToolCallEvent(
            tool_use_id="tu_1", tool_name="return_result", tool_input={"result": "not-a-dict"}
        ),
    ]
    engine = _make_engine(gateway=_FakeGateway([events]))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())

    result, _text = await engine._run_silent_return_turn(
        _ROUTING, SimpleNamespace(), "model-x", agent, []
    )
    assert result is None


async def test_run_silent_return_turn_no_turn_end_skips_cost() -> None:
    engine = _make_engine(gateway=_FakeGateway([[TokenDelta(text="hi")]]))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())

    await engine._run_silent_return_turn(_ROUTING, SimpleNamespace(), "model-x", agent, [])

    assert engine._emitters.usage_totals_calls == 0
    assert engine._emitters.cost_total == 0.0
    assert engine._emitters.token_usages == []


# ---------------------------------------------------------------------------
# _run_silent_tool_loop_turn
# ---------------------------------------------------------------------------


class _FakeToolDispatcher:
    def __init__(
        self, *, stop_after: int | None = None, returned_output: dict[str, object] | None = None
    ) -> None:
        self.calls: list[tuple[str, dict[str, object], str]] = []
        self._stop_after = stop_after
        self.returned_output = returned_output
        self.stop_requested = False

    async def dispatch(
        self, name: str, tool_input: dict[str, object], tool_use_id: str, recovered: bool = False
    ) -> str:
        self.calls.append((name, tool_input, tool_use_id))
        if self._stop_after is not None and len(self.calls) >= self._stop_after:
            self.stop_requested = True
        if name == "return_result":
            self.returned_output = dict(tool_input.get("result", {}))
        return "ok"


async def test_silent_tool_loop_turn_stops_when_dispatcher_flags_stop() -> None:
    events = [
        ToolCallEvent(tool_use_id="tu_1", tool_name="query_search_engine", tool_input={"q": "x"}),
        TurnEnd(usage=_usage(), stop_reason="tool_use"),
    ]
    gateway = _FakeGateway([events])
    engine = _make_engine(gateway=gateway)
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(stop_after=1, returned_output={"themes": ["a"]})

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=_FAR_FUTURE_DEADLINE,
    )

    assert result == {"themes": ["a"]}
    assert dispatcher.calls == [("query_search_engine", {"q": "x"}, "tu_1")]


async def test_silent_tool_loop_turn_no_tool_calls_nudges_and_calls_on_round_text() -> None:
    events = [
        [TokenDelta(text="thinking out loud"), TurnEnd(usage=_usage(), stop_reason="end_turn")],
        [
            ToolCallEvent(
                tool_use_id="tu_1", tool_name="return_result", tool_input={"result": {"done": True}}
            ),
            TurnEnd(usage=_usage(), stop_reason="tool_use"),
        ],
    ]
    gateway = _FakeGateway(events)
    engine = _make_engine(gateway=gateway)
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(stop_after=1)

    narrated: list[str] = []

    async def _on_round_text(text: str) -> None:
        narrated.append(text)

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=_FAR_FUTURE_DEADLINE,
        on_round_text=_on_round_text,
    )

    assert narrated == ["thinking out loud"]
    assert result == {"done": True}


async def test_silent_tool_loop_turn_breaks_on_deadline_when_no_tool_calls() -> None:
    events = [[TokenDelta(text="stalling")]]
    engine = _make_engine(gateway=_FakeGateway(events))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(returned_output=None)

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=0.0,
        max_rounds=5,
    )

    # Deadline already passed -> breaks after round 1, then forced final turn
    # (which produced no events here) leaves the output as whatever the
    # dispatcher already had.
    assert result is None
    # Two stream_query calls: the one nudge round + the final forced turn.
    assert len(engine._gateway.calls) == 2


async def test_silent_tool_loop_turn_exhausts_max_rounds() -> None:
    # Every round makes a tool call but never stops and never crosses the
    # deadline, so the loop must fall through after max_rounds and force a
    # final turn.
    def _round_events(i: int) -> list[object]:
        return [
            ToolCallEvent(tool_use_id=f"tu_{i}", tool_name="noop_tool", tool_input={}),
            TurnEnd(usage=_usage(), stop_reason="tool_use"),
        ]

    events = [_round_events(i) for i in range(3)] + [[]]  # 3 rounds + final forced turn
    engine = _make_engine(gateway=_FakeGateway(events))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(returned_output=None)

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=_FAR_FUTURE_DEADLINE,
        max_rounds=3,
    )

    assert result is None
    assert len(dispatcher.calls) == 3
    assert len(engine._gateway.calls) == 4  # 3 rounds + 1 final forced turn


async def test_silent_tool_loop_turn_final_forced_turn_dispatches_return_result_only() -> None:
    final_events = [
        ToolCallEvent(tool_use_id="tu_x", tool_name="other_tool", tool_input={}),
        ToolCallEvent(
            tool_use_id="tu_y", tool_name="return_result", tool_input={"result": {"ok": True}}
        ),
        TurnEnd(usage=_usage(), stop_reason="tool_use"),
    ]
    gateway = _FakeGateway([[TokenDelta(text="x")], final_events])
    engine = _make_engine(gateway=gateway)
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(returned_output=None)

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING, SimpleNamespace(), "model-x", agent, [], dispatcher, deadline=0.0
    )

    # Only return_result was dispatched in the final round, not other_tool.
    assert dispatcher.calls == [("return_result", {"result": {"ok": True}}, "tu_y")]
    assert result == {"ok": True}


async def test_silent_tool_loop_turn_max_rounds_zero_returns_immediately_if_already_stopped() -> (
    None
):
    engine = _make_engine(gateway=_FakeGateway([]))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(returned_output={"already": "done"})
    dispatcher.stop_requested = True

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=_FAR_FUTURE_DEADLINE,
        max_rounds=0,
    )

    assert result == {"already": "done"}
    assert engine._gateway.calls == []  # no round ever ran


async def test_silent_tool_loop_turn_breaks_on_deadline_after_tool_dispatch_without_stop() -> None:
    events = [
        [
            ToolCallEvent(tool_use_id="tu_1", tool_name="query_search_engine", tool_input={}),
            TurnEnd(usage=_usage(), stop_reason="tool_use"),
        ],
        [],  # final forced turn
    ]
    engine = _make_engine(gateway=_FakeGateway(events))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(returned_output=None)  # never sets stop_requested

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING, SimpleNamespace(), "model-x", agent, [], dispatcher, deadline=0.0
    )

    assert result is None
    assert len(dispatcher.calls) == 1  # one round's dispatch, then broke on deadline
    assert len(engine._gateway.calls) == 2  # the round + the final forced turn


async def test_silent_tool_loop_turn_round_with_text_and_tool_calls_appends_text_block() -> None:
    events = [
        [
            TokenDelta(text="checking that for you"),
            ToolCallEvent(tool_use_id="tu_1", tool_name="query_search_engine", tool_input={}),
            TurnEnd(usage=_usage(), stop_reason="tool_use"),
        ]
    ]
    engine = _make_engine(gateway=_FakeGateway(events))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(stop_after=1, returned_output={"ok": True})

    narrated: list[str] = []

    async def _on_round_text(text: str) -> None:
        narrated.append(text)

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=_FAR_FUTURE_DEADLINE,
        on_round_text=_on_round_text,
    )

    assert narrated == ["checking that for you"]
    assert result == {"ok": True}


# ---------------------------------------------------------------------------
# ThinkingSignature / ThinkingDelta flow through the tool loop's assistant block
# ---------------------------------------------------------------------------


async def test_silent_tool_loop_turn_carries_thinking_signature_into_assistant_block() -> None:
    events = [
        [
            ThinkingDelta(text="pondering "),
            ThinkingDelta(text="deeply"),
            ThinkingSignature(signature="sig-123"),
            ToolCallEvent(
                tool_use_id="tu_1", tool_name="return_result", tool_input={"result": {"ok": True}}
            ),
            TurnEnd(usage=_usage(), stop_reason="tool_use"),
        ]
    ]
    engine = _make_engine(gateway=_FakeGateway(events))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())
    dispatcher = _FakeToolDispatcher(stop_after=1)

    result = await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        dispatcher,
        deadline=_FAR_FUTURE_DEADLINE,
    )

    assert result == {"ok": True}


async def test_silent_tool_loop_turn_tells_the_agent_the_callers_words() -> None:
    engine = _make_engine(gateway=_FakeGateway([[TokenDelta(text="hm")]]))
    agent = SimpleNamespace(name="stub", system_prompt="sys", tools=frozenset())

    await engine._run_silent_tool_loop_turn(
        _ROUTING,
        SimpleNamespace(),
        "model-x",
        agent,
        [],
        _FakeToolDispatcher(),
        max_rounds=1,
        texts=SilentLoopTexts(keep_going="Go on reviewing.", last_round="Decide now."),
    )

    conversation = engine._gateway.calls[-1]["messages"]
    assert [m.content for m in conversation if m.role == "user"] == [
        "Go on reviewing.",
        "Decide now.",
    ]
