"""Every catalog vendor's plugin reads its models and request shape from the catalog.

doc/CLOUD_CATALOG.md §7: ``supported_models`` is the catalog's visible list,
and the thinking tier a request carries is the catalog view's clamped
``request_tier`` for that model — never a hardcoded model-id set. The vendor
SDK's request method is replaced by a recorder (the plugin is never touched),
so these tests see exactly the keyword arguments that would go on the wire.

Models and tiers are read off the catalogs; only *where* each vendor puts
the tier on the wire is vendor knowledge here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import openai
import pytest
from anthropic.resources.messages import AsyncMessages
from openai.resources.chat.completions import AsyncCompletions
from openai.resources.responses import AsyncResponses

from kodo.llms import CATALOG_VENDORS, CloudCatalogView, CloudModelInfo, LLMPlugin, Message
from kodo.llms.alibaba import QwenPlugin
from kodo.llms.anthropic import ClaudePlugin
from kodo.llms.cloud_catalog import CloudCatalogStore
from kodo.llms.deepseek import DeepSeekPlugin
from kodo.llms.google import GeminiPlugin
from kodo.llms.kimi import KimiPlugin
from kodo.llms.meta import MusePlugin
from kodo.llms.openai import GPTPlugin

_PLUGINS: dict[str, Callable[[str, CloudCatalogView], LLMPlugin]] = {
    "anthropic": ClaudePlugin,
    "openai": GPTPlugin,
    "meta": MusePlugin,
    "google": GeminiPlugin,
    "alibaba": QwenPlugin,
    "deepseek": DeepSeekPlugin,
    "kimi": KimiPlugin,
}

# Where each vendor's SDK call lives.
_SDK_CALL: dict[str, tuple[type, str]] = {
    "anthropic": (AsyncMessages, "stream"),
    "openai": (AsyncResponses, "stream"),
    "meta": (AsyncResponses, "stream"),
    "google": (AsyncCompletions, "create"),
    "alibaba": (AsyncCompletions, "create"),
    "deepseek": (AsyncCompletions, "create"),
    "kimi": (AsyncCompletions, "create"),
}


def _given(value: object) -> str:
    return "" if value is None or value is openai.NOT_GIVEN else str(value)


def _anthropic_tier(kw: Mapping[str, object]) -> str:
    config = kw.get("output_config")
    return _given(config.get("effort")) if isinstance(config, dict) else ""


def _responses_tier(kw: Mapping[str, object]) -> str:
    reasoning = kw.get("reasoning")
    return _given(reasoning.get("effort")) if isinstance(reasoning, dict) else ""


def _extra_body_tier(kw: Mapping[str, object]) -> str:
    body = kw.get("extra_body")
    return _given(body.get("reasoning_effort")) if isinstance(body, dict) else ""


def _top_level_tier(kw: Mapping[str, object]) -> str:
    return _given(kw.get("reasoning_effort"))


# Where each vendor puts the effort tier (an Anthropic manual-mode model has
# none: its tier becomes a budget, covered in test_claude.py).
_TIER_SENT: dict[str, Callable[[Mapping[str, object]], str]] = {
    "anthropic": _anthropic_tier,
    "openai": _responses_tier,
    "meta": _responses_tier,
    "google": _top_level_tier,
    "alibaba": _extra_body_tier,
    "deepseek": _top_level_tier,
    "kimi": _top_level_tier,
}


class _Captured(Exception):
    """Raised by the recorder in place of the SDK call, carrying its kwargs."""

    def __init__(self, kwargs: dict[str, object]) -> None:
        super().__init__("captured")
        self.kwargs = kwargs


def _recorder(*args: object, **kwargs: object) -> object:
    raise _Captured(dict(kwargs))


async def _request_kwargs(
    vendor: str,
    kodo_dir: Path,
    model: str,
    thinking_level: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, object]:
    cls, attr = _SDK_CALL[vendor]
    monkeypatch.setattr(cls, attr, _recorder)
    plugin = _PLUGINS[vendor]("test-key", CloudCatalogView(vendor, kodo_dir))
    stream = plugin.stream_query(
        stream_id="s",
        model=model,
        system="sys",
        messages=[Message(role="user", content="hi")],
        tools=[],
        cache_breakpoints=[],
        thinking_level=thinking_level,
    )
    with pytest.raises(_Captured) as captured:
        async for _ in stream:
            pass
    return captured.value.kwargs


def _cases() -> list[tuple[str, str, str | None]]:
    cases: list[tuple[str, str, str | None]] = []
    for vendor in CATALOG_VENDORS:
        view = CloudCatalogView(vendor, Path("/nonexistent-kodo-dir"))
        family = view.thinking_family
        assert family is not None
        for model in view.models():
            for level in (*family.tiers, None, "not-a-tier"):
                cases.append((vendor, model.model_id, level))
    return cases


def test_every_catalog_vendor_has_a_plugin_here() -> None:
    assert set(_PLUGINS) == set(CATALOG_VENDORS)


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_supported_models_are_the_catalogs_visible_models(vendor: str, tmp_path: Path) -> None:
    view = CloudCatalogView(vendor, tmp_path)
    plugin = _PLUGINS[vendor]("test-key", view)
    assert plugin.supported_models == [m.model_id for m in view.models()]


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_supported_models_follow_a_refreshed_catalog(vendor: str, tmp_path: Path) -> None:
    models = [
        CloudModelInfo(vendor=vendor, model_id="brand-new", name="n"),
        CloudModelInfo(vendor=vendor, model_id="retired", name="r", deprecated=True),
    ]
    CloudCatalogStore(tmp_path).write(vendor, models, 1.0)
    plugin = _PLUGINS[vendor]("test-key", CloudCatalogView(vendor, tmp_path))
    assert plugin.supported_models == ["brand-new"]


@pytest.mark.parametrize(("vendor", "model", "level"), _cases())
async def test_request_carries_the_catalogs_clamped_tier(
    vendor: str, model: str, level: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = CloudCatalogView(vendor, tmp_path)
    info = view.get(model)
    assert info is not None
    kwargs = await _request_kwargs(vendor, tmp_path, model, level, monkeypatch)
    expected = view.request_tier(model, level)
    if vendor == "anthropic" and info.hints.get("thinking_mode") != "adaptive":
        expected = ""
    assert _TIER_SENT[vendor](kwargs) == expected
    assert kwargs["model"] == model


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
async def test_a_model_absent_from_the_catalog_gets_the_tier_unclamped(
    vendor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    family = CloudCatalogView(vendor, tmp_path).thinking_family
    assert family is not None
    level = family.tiers[0]
    kwargs = await _request_kwargs(vendor, tmp_path, "not-in-the-catalog", level, monkeypatch)
    expected = "" if vendor == "anthropic" else level
    assert _TIER_SENT[vendor](kwargs) == expected


async def test_alibaba_enable_thinking_follows_the_catalog_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for model in CloudCatalogView("alibaba", tmp_path).models():
        kwargs = await _request_kwargs("alibaba", tmp_path, model.model_id, None, monkeypatch)
        body = kwargs["extra_body"]
        assert isinstance(body, dict)
        assert body["enable_thinking"] == model.hints.get("enable_thinking", True)


async def test_kimi_models_without_tiers_switch_thinking_on_in_extra_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for model in CloudCatalogView("kimi", tmp_path).models():
        kwargs = await _request_kwargs("kimi", tmp_path, model.model_id, "max", monkeypatch)
        if model.thinking_tiers:
            assert "extra_body" not in kwargs
        else:
            assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
            assert "reasoning_effort" not in kwargs
