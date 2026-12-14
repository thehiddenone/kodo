"""Tests for the fetched/cached OpenRouter model catalog (doc/LLM_REGISTRY.md §3a).

Runs the real fetch against OpenRouter's own ``/models`` response as recorded
on 2026-12-13 (``test/fixtures/openrouter/``, served by the ``openrouter_api``
fixture in conftest.py) — no network access. Covers the drivable-model
filter, the per-model facts kept from the API, pagination, expiry hiding,
and the cache file's old and new layouts.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

import aiohttp
import pytest

from kodo.llms import (
    OPENROUTER_CATALOG_SCHEMA,
    OPENROUTER_REASONING_EFFORTS,
    get_openrouter_catalog,
    get_openrouter_model,
    is_drivable_openrouter_model,
    parse_openrouter_model,
    refresh_openrouter_catalog,
)


class _RecordsRequests(Protocol):
    @property
    def requested(self) -> tuple[str, ...]: ...


#: The recorded entries the drivable filter must keep, in API order. The
#: other recorded entries are each one kind the filter drops (see conftest.py).
_DRIVABLE_IDS = [
    "openrouter/auto",
    "anthropic/claude-sonnet-5",
    "openai/gpt-6.3-astra",
    "qwen/qwen4-35b-a3b",
    "google/gemini-4-carbon",
    "google/gemma-4-26b-a4b-it",
    "qwen/qwen3-coder",
    "~anthropic/claude-sonnet-latest",
    "z-ai/glm-4.7",
    "rekaai/reka-edge",
]


def _cache_path(kodo_dir: Path) -> Path:
    return kodo_dir / "etc" / "openrouter-models.json"


def _write_cache(kodo_dir: Path, body: object) -> None:
    path = _cache_path(kodo_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


def _by_id(raw_models: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    return {str(raw["id"]): raw for raw in raw_models}


def _reasoning(raw: dict[str, object]) -> dict[str, object] | None:
    supported = raw.get("supported_parameters")
    reasoning = raw.get("reasoning")
    if not isinstance(supported, list) or "reasoning" not in supported:
        return None
    return reasoning if isinstance(reasoning, dict) else None


def _router_tokenizer(raw: dict[str, object]) -> bool:
    architecture = raw.get("architecture")
    return isinstance(architecture, dict) and architecture.get("tokenizer") == "Router"


# ---------------------------------------------------------------------------
# Drivable filter
# ---------------------------------------------------------------------------


async def test_refresh_follows_pagination_and_keeps_drivable_models(
    tmp_path: Path, openrouter_api: _RecordsRequests
) -> None:
    models = await refresh_openrouter_catalog(tmp_path)

    assert [m.id for m in models] == _DRIVABLE_IDS
    assert len(openrouter_api.requested) == 2
    assert openrouter_api.requested[1] == "https://openrouter.ai/api/v1/models?page=2"


def test_filter_drops_every_recorded_non_drivable_kind(
    openrouter_raw_models: list[dict[str, object]],
) -> None:
    dropped = [
        str(raw["id"]) for raw in openrouter_raw_models if not is_drivable_openrouter_model(raw)
    ]
    assert sorted(dropped) == [
        "google/gemini-nano-banana-3",  # image output
        "openai/gpt-5.5:batch",  # batches endpoint only
        "perplexity/sonar",  # no tools
    ]


def _entry(**overrides: object) -> dict[str, object]:
    raw: dict[str, object] = {
        "id": "x/y",
        "endpoints": ["/api/v1/chat/completions"],
        "supported_parameters": ["tools"],
        "architecture": {
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "tokenizer": "Other",
        },
    }
    raw.update(overrides)
    return raw


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"endpoints": ["/api/v1/batches"]}, False),
        ({"supported_parameters": ["temperature"]}, False),
        ({"supported_parameters": None}, False),
        ({"architecture": {"input_modalities": ["image"], "output_modalities": ["text"]}}, False),
        (
            {
                "architecture": {
                    "input_modalities": ["text"],
                    "output_modalities": ["text", "image"],
                    "tokenizer": "Other",
                }
            },
            False,
        ),
        (
            {
                "architecture": {
                    "input_modalities": ["text"],
                    "output_modalities": ["text", "image"],
                    "tokenizer": "Router",
                }
            },
            True,
        ),
        (
            {
                "architecture": {
                    "input_modalities": ["text"],
                    "output_modalities": ["text", "image"],
                    "tokenizer": "Router",
                },
                "alias_target": {"slug": "x/image-model"},
            },
            False,
        ),
        ({"architecture": None}, False),
    ],
)
def test_filter_rules(overrides: dict[str, object], expected: bool) -> None:
    assert is_drivable_openrouter_model(_entry(**overrides)) is expected


def test_filter_does_not_reject_an_entry_without_an_endpoints_field() -> None:
    raw = _entry()
    del raw["endpoints"]
    assert is_drivable_openrouter_model(raw) is True


# ---------------------------------------------------------------------------
# Facts kept from the API
# ---------------------------------------------------------------------------


async def test_reasoning_facts_come_from_the_reasoning_object(
    openrouter_kodo_dir: Path, openrouter_raw_models: list[dict[str, object]]
) -> None:
    raw_by_id = _by_id(openrouter_raw_models)
    models = get_openrouter_catalog(openrouter_kodo_dir, include_deprecated=True)
    assert models
    for model in models:
        reasoning = _reasoning(raw_by_id[model.id])
        if not model.supports_reasoning:
            assert model.reasoning_efforts == (), model.id
            assert not model.reasoning_mandatory, model.id
        elif reasoning is None:
            assert model.reasoning_efforts is None, model.id
        elif "supported_efforts" not in reasoning:
            assert model.reasoning_efforts == (), model.id
        else:
            listed = reasoning["supported_efforts"]
            assert isinstance(listed, list)
            assert model.reasoning_efforts == tuple(
                e for e in OPENROUTER_REASONING_EFFORTS if e in listed
            ), model.id
            assert len(model.reasoning_efforts) == len(listed), model.id
        if reasoning is not None:
            assert model.reasoning_default == str(reasoning.get("default_effort") or ""), model.id
            assert model.reasoning_mandatory is (reasoning.get("mandatory") is True), model.id


async def test_recordings_cover_every_reasoning_shape(openrouter_kodo_dir: Path) -> None:
    """The test above checks each shape only while the recordings hold one of each."""
    models = get_openrouter_catalog(openrouter_kodo_dir, include_deprecated=True)
    assert any(not m.supports_reasoning for m in models)
    assert any(m.supports_reasoning and m.reasoning_efforts is None for m in models)
    assert any(m.supports_reasoning and m.reasoning_efforts == () for m in models)
    assert any(m.reasoning_efforts and "max" not in m.reasoning_efforts for m in models)
    assert any(m.reasoning_mandatory for m in models)


def test_supported_efforts_null_means_every_effort() -> None:
    model = parse_openrouter_model(
        {
            "id": "x/y",
            "supported_parameters": ["reasoning", "tools"],
            "reasoning": {"mandatory": False, "supported_efforts": None},
        }
    )
    assert model is not None
    assert model.reasoning_efforts is None


def test_reasoning_object_without_reasoning_parameter_means_no_reasoning() -> None:
    model = parse_openrouter_model(
        {
            "id": "x/y",
            "supported_parameters": ["tools"],
            "reasoning": {"mandatory": True, "supported_efforts": ["high"]},
        }
    )
    assert model is not None
    assert model.supports_reasoning is False
    assert model.reasoning_efforts == ()
    assert model.reasoning_mandatory is False


async def test_output_ceiling_alias_and_prices_come_from_the_api(
    openrouter_kodo_dir: Path, openrouter_raw_models: list[dict[str, object]]
) -> None:
    raw_by_id = _by_id(openrouter_raw_models)
    for model in get_openrouter_catalog(openrouter_kodo_dir, include_deprecated=True):
        raw = raw_by_id[model.id]
        top = raw["top_provider"]
        assert isinstance(top, dict)
        assert model.max_completion_tokens == (top.get("max_completion_tokens") or 0), model.id
        alias = raw.get("alias_target")
        assert model.alias_target == (alias["slug"] if isinstance(alias, dict) else ""), model.id
        pricing = raw["pricing"]
        assert isinstance(pricing, dict)
        assert model.price_prompt == pytest.approx(float(str(pricing["prompt"]))), model.id
        assert model.price_completion == pytest.approx(float(str(pricing["completion"]))), model.id
    assert any(m.alias_target for m in get_openrouter_catalog(openrouter_kodo_dir))


async def test_context_length_is_the_listed_one_and_aliases_are_not_routers(
    openrouter_kodo_dir: Path, openrouter_raw_models: list[dict[str, object]]
) -> None:
    """A ``~vendor/*-latest`` alias reports tokenizer "Router" but has one target."""
    raw_by_id = _by_id(openrouter_raw_models)
    models = get_openrouter_catalog(openrouter_kodo_dir, include_deprecated=True)
    for model in models:
        raw = raw_by_id[model.id]
        assert model.context_length == raw["context_length"], model.id
        assert model.router is (_router_tokenizer(raw) and not raw.get("alias_target")), model.id
    assert any(m.router for m in models), "the recordings hold no router"
    assert any(m.alias_target and _router_tokenizer(raw_by_id[m.id]) for m in models), (
        "the recordings hold no alias with the Router tokenizer"
    )


def test_parse_without_id_returns_none() -> None:
    assert parse_openrouter_model({"name": "No id"}) is None


def test_parse_keeps_the_negative_router_price_sentinel() -> None:
    model = parse_openrouter_model({"id": "openrouter/auto", "pricing": {"prompt": "-1"}})
    assert model is not None
    assert model.price_prompt == -1.0


def test_parse_unreadable_price_is_zero_and_missing_name_is_the_id() -> None:
    model = parse_openrouter_model({"id": "x/y", "pricing": {"prompt": "n/a"}})
    assert model is not None
    assert model.price_prompt == 0.0
    assert model.name == "x/y"


# ---------------------------------------------------------------------------
# Expiry (D1)
# ---------------------------------------------------------------------------


async def test_models_with_an_expiration_date_are_hidden_but_resolvable(
    openrouter_kodo_dir: Path, openrouter_raw_models: list[dict[str, object]]
) -> None:
    expiring = {
        str(raw["id"])
        for raw in openrouter_raw_models
        if raw.get("expiration_date") and is_drivable_openrouter_model(raw)
    }
    assert expiring, "the recordings hold no expiring drivable model"

    visible = {m.id for m in get_openrouter_catalog(openrouter_kodo_dir)}
    everything = {
        m.id for m in get_openrouter_catalog(openrouter_kodo_dir, include_deprecated=True)
    }

    assert visible == everything - expiring
    for model_id in expiring:
        model = get_openrouter_model(openrouter_kodo_dir, model_id)
        assert model is not None and model.deprecated


# ---------------------------------------------------------------------------
# Cache file
# ---------------------------------------------------------------------------


async def test_refresh_writes_a_cache_that_reads_back_identically(
    tmp_path: Path, openrouter_api: _RecordsRequests
) -> None:
    fetched = await refresh_openrouter_catalog(tmp_path)

    assert get_openrouter_catalog(tmp_path, include_deprecated=True) == fetched
    body = json.loads(_cache_path(tmp_path).read_text(encoding="utf-8"))
    assert body["schema"] == OPENROUTER_CATALOG_SCHEMA


def test_catalog_is_empty_before_the_first_fetch(tmp_path: Path) -> None:
    assert get_openrouter_catalog(tmp_path) == []
    assert get_openrouter_model(tmp_path, "openrouter/auto") is None


def test_cache_written_before_schema_2_still_reads(tmp_path: Path) -> None:
    """A pre-schema cache keeps working until the next refresh, as before."""
    _write_cache(
        tmp_path,
        {
            "fetched_at": 0.0,
            "models": [
                {
                    "id": "a/reasoner",
                    "name": "A",
                    "context_length": 1000,
                    "price_prompt": 0.000001,
                    "price_completion": 0.000002,
                    "price_cache_read": 0.0,
                    "price_cache_write": 0.0,
                    "supports_reasoning": True,
                },
                {"id": "b/plain", "supports_reasoning": False},
                {"name": "no id"},
            ],
        },
    )
    reasoner = get_openrouter_model(tmp_path, "a/reasoner")
    plain = get_openrouter_model(tmp_path, "b/plain")

    assert [m.id for m in get_openrouter_catalog(tmp_path)] == ["a/reasoner", "b/plain"]
    assert reasoner is not None and reasoner.reasoning_efforts is None
    assert reasoner.context_length == 1000
    assert plain is not None and plain.reasoning_efforts == ()


def test_cache_with_an_unknown_schema_is_ignored(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"schema": OPENROUTER_CATALOG_SCHEMA + 1, "models": [{"id": "a/b"}]})
    assert get_openrouter_catalog(tmp_path) == []


@pytest.mark.parametrize("content", ["not valid json {", "[]", '{"models": 3}'])
def test_unreadable_cache_is_empty(tmp_path: Path, content: str) -> None:
    path = _cache_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    assert get_openrouter_catalog(tmp_path) == []


def test_cache_entry_with_a_wrong_typed_price_is_skipped(tmp_path: Path) -> None:
    _write_cache(
        tmp_path,
        {
            "schema": OPENROUTER_CATALOG_SCHEMA,
            "models": [{"id": "bad/price", "price_prompt": "free"}, {"id": "ok/model"}],
        },
    )
    assert [m.id for m in get_openrouter_catalog(tmp_path)] == ["ok/model"]


def test_rewritten_cache_is_read_again(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"schema": OPENROUTER_CATALOG_SCHEMA, "models": [{"id": "a/b"}]})
    assert [m.id for m in get_openrouter_catalog(tmp_path)] == ["a/b"]
    _write_cache(
        tmp_path,
        {"schema": OPENROUTER_CATALOG_SCHEMA, "models": [{"id": "c/d"}, {"id": "e/f"}]},
    )
    assert [m.id for m in get_openrouter_catalog(tmp_path)] == ["c/d", "e/f"]


# ---------------------------------------------------------------------------
# Refresh failures keep the last-known-good cache
# ---------------------------------------------------------------------------


class _BrokenApi:
    """An ``aiohttp.ClientSession`` stand-in answering every request with one bad response."""

    __error: Exception | None
    __body: object

    def __init__(self, error: Exception | None = None, body: object = None) -> None:
        """Fail with *error* on ``raise_for_status``, else answer *body*.

        Args:
            error (Exception | None): Raised by ``raise_for_status``.
            body (object): The JSON body otherwise.
        """
        self.__error = error
        self.__body = body

    def get(self, url: str, timeout: object = None) -> _BrokenApi:
        """Return this object as the response."""
        del url, timeout
        return self

    def raise_for_status(self) -> None:
        """Raise the configured error, if any."""
        if self.__error is not None:
            raise self.__error

    async def json(self) -> object:
        """The configured body."""
        return self.__body

    async def __aenter__(self) -> _BrokenApi:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.parametrize(
    "api",
    [
        _BrokenApi(error=ConnectionError("network unreachable")),
        _BrokenApi(error=RuntimeError("HTTP 500")),
        _BrokenApi(body={"error": {"message": "Not Found"}}),
        # A next link that repeats would cache a partial list.
        _BrokenApi(body={"data": [_entry(id="partial/page")], "links": {"next": "?page=2"}}),
        # Nothing drivable is an API change, not an empty catalog.
        _BrokenApi(body={"data": [_entry(supported_parameters=[])], "links": {"next": None}}),
        _BrokenApi(body={"data": []}),
    ],
)
async def test_failed_refresh_keeps_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api: _BrokenApi
) -> None:
    _write_cache(
        tmp_path,
        {
            "schema": OPENROUTER_CATALOG_SCHEMA,
            "models": [
                {"id": "already/cached"},
                {"id": "old/one", "expiration_date": "2026-12-31"},
            ],
        },
    )
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: api)

    models = await refresh_openrouter_catalog(tmp_path)

    assert [m.id for m in models] == ["already/cached", "old/one"]
    assert [m.id for m in get_openrouter_catalog(tmp_path)] == ["already/cached"]


async def test_failed_refresh_without_a_cache_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _BrokenApi(error=ConnectionError("network unreachable"))
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: api)
    assert await refresh_openrouter_catalog(tmp_path) == []
