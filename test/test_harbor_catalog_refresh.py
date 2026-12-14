"""kodo-harbor refreshes the chosen cloud-catalog vendor before validating ``--model``.

doc/CLOUD_CATALOG.md §8 trigger 6: awaited, 20 s cap, non-fatal. A
table-backed source is made live for the test with a recording fetch, so no
network call is made.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from kodo.common import vendor_credential_env_names
from kodo.harbor import BenchModel, HarborRunError
from kodo.llms import CATALOG_VENDORS, CloudModelInfo, catalog_source
from kodo.llms.cloud_catalog import CloudCatalogStore

_KEY = "sk-harbor-secret"


def _env(vendor: str) -> dict[str, str]:
    return {vendor_credential_env_names(vendor)[0]: _KEY}


def _live(vendor: str, monkeypatch: pytest.MonkeyPatch, *, fails: bool = False) -> list[str]:
    source = catalog_source(vendor)
    assert source is not None
    keys: list[str] = []

    async def fetch(api_key: str, session: object) -> list[CloudModelInfo]:
        keys.append(api_key)
        if fails:
            raise RuntimeError(f"401 for {api_key}")
        return [CloudModelInfo(vendor=vendor, model_id="just-released", name="n")]

    monkeypatch.setattr(type(source), "live", property(lambda self: True))
    monkeypatch.setattr(source, "fetch", fetch)
    return keys


@pytest.mark.parametrize("vendor", CATALOG_VENDORS)
def test_a_freshly_listed_model_validates_after_the_refresh(
    vendor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = _live(vendor, monkeypatch)
    model = BenchModel.resolve(f"{vendor}/just-released", _env(vendor), tmp_path)
    assert model.spec.name == "just-released"
    assert keys == [_KEY]
    assert CloudCatalogStore(tmp_path).read(vendor).fetched_at is not None


def test_a_failed_refresh_validates_against_the_cached_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    vendor = CATALOG_VENDORS[0]
    _live(vendor, monkeypatch, fails=True)
    known = CloudCatalogStore(tmp_path).read(vendor).visible[0].model_id
    with caplog.at_level(logging.WARNING):
        model = BenchModel.resolve(f"{vendor}/{known}", _env(vendor), tmp_path)
        with pytest.raises(HarborRunError):
            BenchModel.resolve(f"{vendor}/just-released", _env(vendor), tmp_path)
    assert model.spec.name == known
    assert "401" in caplog.text and _KEY not in caplog.text


def test_a_table_backed_vendor_is_not_refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor = CATALOG_VENDORS[0]
    source = catalog_source(vendor)
    assert source is not None
    monkeypatch.setattr(type(source), "live", property(lambda self: False))
    known = CloudCatalogStore(tmp_path).read(vendor).visible[0].model_id
    BenchModel.resolve(f"{vendor}/{known}", _env(vendor), tmp_path)
    assert CloudCatalogStore(tmp_path).read(vendor).fetched_at is None


def test_resolve_can_skip_the_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's benchmark check passes a placeholder key and must not fetch with it."""
    vendor = CATALOG_VENDORS[0]
    keys = _live(vendor, monkeypatch)
    known = CloudCatalogStore(tmp_path).read(vendor).visible[0].model_id
    BenchModel.resolve(f"{vendor}/{known}", _env(vendor), tmp_path, refresh_catalog=False)
    assert keys == []
