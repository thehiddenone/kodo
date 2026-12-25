"""Suite-wide fixtures.

No test may reach a cloud vendor's API. A catalog vendor whose source fetches
live (``CloudCatalogSource.live``) gets its ``fetch`` replaced, for every
test, by a replay of the vendor's shipped snapshot — the same API facts a
fetch returned when the snapshot was generated. A test that needs another
fetch outcome patches ``fetch`` itself on top of this; a test of a vendor's
real fetch builds its own source instance pointed at a local server.
``live_catalog_vendors`` names the vendors whose source is live. OpenRouter's
catalog is not one of them: the server's background refresh loop never runs,
and its on-demand refresh only re-reads the cache (a test of the real fetch
uses ``openrouter_api``). Bedrock's live Price List download is replaced by
one that fails, so a refresh keeps the shipped price snapshot; a test of the
prices patches ``kodo.llms._bedrock_catalog.fetch_region_prices`` on top.

OpenRouter: ``test/fixtures/openrouter/models_page{1,2}.json`` are 13 entries
cut from OpenRouter's own unauthenticated ``GET /api/v1/models`` response,
recorded 2026-12-13 (descriptions shortened, ``benchmarks`` dropped; the
listing carries no account data). They were split over two pages, with a
``links.next`` on the first, so the fetch's pagination is exercised; the real
response held all 466 models on one page with ``links.next: null``. The
entries cover a router, models with and without effort selection, a
mandatory-reasoning model, a model without reasoning, an alias (tokenizer
``"Router"``, but not a router), an expiring model, a kept model with a
``reasoning`` object but no ``"reasoning"`` in ``supported_parameters`` (a
parsing case), and one of each kind the drivable filter drops
(``:batch``-only, no tools, image output).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from importlib import resources
from pathlib import Path

import aiohttp
import pytest

from kodo.confine import CommandConfinement
from kodo.llms import OpenRouterModelInfo, get_openrouter_catalog, refresh_openrouter_catalog
from kodo.llms.bedrock import BedrockModelPrices
from kodo.llms.cloud_catalog import CATALOG_VENDORS, CloudModelInfo, catalog_source

_OPENROUTER_FIXTURES = Path(__file__).parent / "fixtures" / "openrouter"


def _snapshot_models(vendor: str) -> list[CloudModelInfo]:
    """The API facts in *vendor*'s shipped snapshot, in its order."""
    text = (
        resources.files("kodo.llms.cloud_catalog")
        .joinpath("snapshots", f"{vendor}.json")
        .read_text(encoding="utf-8")
    )
    raw = json.loads(text)
    return [m for m in (CloudModelInfo.from_json(r) for r in raw["models"]) if m is not None]


def _replay(vendor: str) -> object:
    async def fetch(api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        del api_key, session
        return _snapshot_models(vendor)

    return fetch


def _live_vendors() -> frozenset[str]:
    """The catalog vendors whose source calls its vendor's API."""
    live: set[str] = set()
    for vendor in CATALOG_VENDORS:
        source = catalog_source(vendor)
        if source is not None and source.live:
            live.add(vendor)
    return frozenset(live)


#: Read once at collection, before any test can patch a source.
_LIVE_VENDORS = _live_vendors()


@pytest.fixture
def live_catalog_vendors() -> frozenset[str]:
    """The catalog vendors whose source calls its vendor's API in production.

    Returns:
        frozenset[str]: Vendor keys whose ``CloudCatalogSource.live`` is true.
    """
    return _LIVE_VENDORS


@pytest.fixture(autouse=True)
def _no_live_vendor_fetch() -> Iterator[None]:
    """Replace every live catalog source's fetch with a snapshot replay.

    Uses its own ``MonkeyPatch`` so a test's ``monkeypatch.undo()`` falls back
    to the replay, never to the network.
    """
    with pytest.MonkeyPatch.context() as patch:
        for vendor in sorted(_LIVE_VENDORS):
            source = catalog_source(vendor)
            if source is not None:
                patch.setattr(source, "fetch", _replay(vendor))
        yield


#: Where the server binds the OpenRouter refresh functions it calls.
_SERVER_APP = "kodo.server._app"


async def _no_openrouter_refresh_loop(kodo_dir: Path) -> None:
    del kodo_dir


async def _cached_openrouter_catalog(kodo_dir: Path) -> list[OpenRouterModelInfo]:
    return get_openrouter_catalog(kodo_dir)


@pytest.fixture(autouse=True)
def _no_live_openrouter_fetch() -> Iterator[None]:
    """Keep a booted server from fetching OpenRouter's live model list.

    Uses its own ``MonkeyPatch``, like :func:`_no_live_vendor_fetch`; a test
    that needs another refresh outcome patches it on top.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            f"{_SERVER_APP}.run_openrouter_catalog_refresh_loop", _no_openrouter_refresh_loop
        )
        patch.setattr(f"{_SERVER_APP}.refresh_openrouter_catalog", _cached_openrouter_catalog)
        yield


def _no_price_list_download(
    region: str, names: Mapping[str, str], long_context_above: Mapping[str, int]
) -> dict[str, BedrockModelPrices]:
    del names, long_context_above
    raise OSError(f"tests never download the AWS Price List ({region})")


@pytest.fixture(autouse=True)
def _no_live_bedrock_price_fetch() -> Iterator[None]:
    """Keep a Bedrock refresh from downloading AWS's Price List files."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("kodo.llms._bedrock_catalog.fetch_region_prices", _no_price_list_download)
        yield


def _no_sandbox(home: Path, forbidden_ports: Callable[[], frozenset[int]]) -> CommandConfinement:
    return CommandConfinement(
        None, home=home, forbidden_ports=forbidden_ports, missing="Tests run without a sandbox."
    )


@pytest.fixture(autouse=True)
def _no_real_sandbox_test() -> Iterator[None]:
    """Keep a booted server from testing this machine's sandbox.

    The test runs real commands and, on macOS, reads the system log. A test
    that needs a sandbox patches ``create_confinement`` on top of this.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("kodo.server._screening.create_confinement", _no_sandbox)
        yield


class _OpenRouterPageResponse:
    """One recorded ``/models`` page, as an ``aiohttp`` response context manager."""

    __payload: object

    def __init__(self, payload: object) -> None:
        """Answer *payload* as the JSON body.

        Args:
            payload (object): The ``/models`` response body.
        """
        self.__payload = payload

    def raise_for_status(self) -> None:
        """Never raise: every recorded page is a 200."""
        return None

    async def json(self) -> object:
        """The recorded body."""
        return self.__payload

    async def __aenter__(self) -> _OpenRouterPageResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class OpenRouterFakeApi:
    """Serves the recorded pages in order and records the URLs requested."""

    __pages: list[dict[str, object]]
    __requested: list[str]

    def __init__(self, pages: list[dict[str, object]]) -> None:
        """Serve *pages*, one per request, in order.

        Args:
            pages (list[dict[str, object]]): The ``/models`` response bodies.
        """
        self.__pages = list(pages)
        self.__requested = []

    @property
    def requested(self) -> tuple[str, ...]:
        """The URLs requested so far, in order."""
        return tuple(self.__requested)

    def session(self) -> OpenRouterFakeApi:
        """Stand-in for ``aiohttp.ClientSession()``."""
        return self

    def get(self, url: str, timeout: object = None) -> _OpenRouterPageResponse:
        """Answer the next request with the next page."""
        del timeout
        self.__requested.append(url)
        return _OpenRouterPageResponse(self.__pages[len(self.__requested) - 1])

    async def __aenter__(self) -> OpenRouterFakeApi:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.fixture
def openrouter_pages() -> list[dict[str, object]]:
    """The two recorded ``/models`` pages, parsed."""
    return [
        json.loads((_OPENROUTER_FIXTURES / name).read_text(encoding="utf-8"))
        for name in ("models_page1.json", "models_page2.json")
    ]


@pytest.fixture
def openrouter_raw_models(openrouter_pages: list[dict[str, object]]) -> list[dict[str, object]]:
    """Every recorded ``/models`` entry, both pages, in order."""
    entries: list[dict[str, object]] = []
    for page in openrouter_pages:
        data = page["data"]
        assert isinstance(data, list)
        entries.extend(data)
    return entries


@pytest.fixture
def openrouter_api(
    openrouter_pages: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> OpenRouterFakeApi:
    """``aiohttp.ClientSession`` replaced by the recorded OpenRouter pages."""
    api = OpenRouterFakeApi(openrouter_pages)
    monkeypatch.setattr(aiohttp, "ClientSession", api.session)
    return api


@pytest.fixture
async def openrouter_kodo_dir(
    tmp_path: Path, openrouter_api: OpenRouterFakeApi
) -> AsyncIterator[Path]:
    """A ``~/.kodo`` directory whose OpenRouter catalog was refreshed from the recordings."""
    await refresh_openrouter_catalog(tmp_path)
    yield tmp_path
