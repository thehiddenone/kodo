"""Where catalogs live: the user cache, else the shipped snapshot (doc/CLOUD_CATALOG.md §5).

``~/.kodo/etc/cloud-models/<vendor>.json`` holds what the vendor's API last
reported — API facts only. Reading it (or, before the first successful fetch,
the snapshot shipped in this package's ``snapshots/`` directory) runs every
model through the vendor's ``enrich``, so a Kōdo table update takes effect on
upgrade without a re-fetch and a stale table never overwrites a fresher API
value.

Reads are memoised per file identity (inode, mtime, size), so the
per-dispatch lookups cost one ``stat``. Writes go through a temp file and
``os.replace``, so a reader never sees half a file.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import ClassVar, cast

from ._sources import catalog_source
from ._types import CloudModelInfo

__all__ = ["CATALOG_SCHEMA", "CloudCatalog", "CloudCatalogStore"]

_log = logging.getLogger(__name__)

#: Version of the cache/snapshot document shape. A file with any other value is
#: ignored (the snapshot is used instead) until the next refresh rewrites it.
CATALOG_SCHEMA = 1

_CACHE_DIR = ("etc", "cloud-models")
_SNAPSHOT_PACKAGE = "kodo.llms.cloud_catalog"
_SNAPSHOT_DIR = "snapshots"

#: (inode, mtime_ns, size) — changes on every rewrite.
_FileStamp = tuple[int, int, int]


@dataclass(frozen=True)
class CloudCatalog:
    """One vendor's catalog as read from the store.

    Attributes:
        vendor: Vendor key.
        fetched_at: Unix time of the fetch that wrote the user cache;
            ``None`` when the shipped snapshot (or nothing) was read.
        models: Enriched models in display order, deprecated ones included.
    """

    vendor: str
    fetched_at: float | None
    models: tuple[CloudModelInfo, ...]

    @property
    def visible(self) -> tuple[CloudModelInfo, ...]:
        """The models pickers show: every non-deprecated one."""
        return tuple(m for m in self.models if not m.deprecated)

    def get(self, model_id: str) -> CloudModelInfo | None:
        """One model by id, deprecated included.

        Args:
            model_id (str): The model id.

        Returns:
            CloudModelInfo | None: The model, or ``None`` if absent.
        """
        for model in self.models:
            if model.model_id == model_id:
                return model
        return None


class CloudCatalogStore:
    """The per-vendor catalog files under one ``~/.kodo`` directory."""

    __kodo_dir: Path
    __cache_memo: ClassVar[dict[Path, tuple[_FileStamp, CloudCatalog | None]]] = {}
    __snapshot_memo: ClassVar[dict[str, CloudCatalog]] = {}

    def __init__(self, kodo_dir: Path) -> None:
        """Bind the store to a ``~/.kodo`` directory.

        Args:
            kodo_dir (Path): The user-level ``~/.kodo`` directory.
        """
        self.__kodo_dir = kodo_dir

    def path(self, vendor: str) -> Path:
        """The user-cache file of *vendor*.

        Args:
            vendor (str): Vendor key.

        Returns:
            Path: ``<kodo_dir>/etc/cloud-models/<vendor>.json`` (may not exist).
        """
        return self.__kodo_dir.joinpath(*_CACHE_DIR, f"{vendor}.json")

    def read(self, vendor: str) -> CloudCatalog:
        """*vendor*'s enriched catalog: the user cache, else the shipped snapshot.

        Args:
            vendor (str): Vendor key.

        Returns:
            CloudCatalog: The catalog; empty (and ``fetched_at=None``) for an
            unknown vendor or one with neither file.
        """
        path = self.path(vendor)
        stamp = self.__stamp(path)
        if stamp is not None:
            memo = self.__cache_memo.get(path)
            if memo is not None and memo[0] == stamp:
                cached = memo[1]
            else:
                # An unusable file is remembered too, so it is reported once
                # per rewrite rather than on every lookup.
                cached = self.__parse_file(path, vendor)
                self.__cache_memo[path] = (stamp, cached)
            if cached is not None:
                return cached
        return self.__snapshot(vendor)

    def write(self, vendor: str, models: Sequence[CloudModelInfo], fetched_at: float) -> None:
        """Replace *vendor*'s user cache with a fresh fetch result.

        Args:
            vendor (str): Vendor key.
            models (Sequence[CloudModelInfo]): API facts, as ``fetch`` returned them.
            fetched_at (float): Unix time of the fetch.

        Raises:
            OSError: The file could not be written.
        """
        self.write_document(self.path(vendor), self.document(vendor, models, fetched_at))

    @staticmethod
    def document(
        vendor: str,
        models: Sequence[CloudModelInfo],
        fetched_at: float | None,
        generated_at: float | None = None,
    ) -> dict[str, object]:
        """The JSON document a cache file (or, with *generated_at*, a snapshot) holds.

        Args:
            vendor (str): Vendor key.
            models (Sequence[CloudModelInfo]): API facts.
            fetched_at (float | None): Unix time of the fetch; ``None`` in a
                snapshot.
            generated_at (float | None): Snapshot generation time; omitted
                from the document when ``None``.

        Returns:
            dict[str, object]: JSON-serialisable.
        """
        doc: dict[str, object] = {"schema": CATALOG_SCHEMA, "vendor": vendor}
        if generated_at is not None:
            doc["generated_at"] = generated_at
        doc["fetched_at"] = fetched_at
        doc["models"] = [m.to_json() for m in models]
        return doc

    @staticmethod
    def write_document(path: Path, document: dict[str, object]) -> None:
        """Write *document* to *path* atomically (temp file + ``os.replace``).

        Args:
            path (Path): Target file; its directory is created if missing.
            document (dict[str, object]): JSON-serialisable content.

        Raises:
            OSError: The file could not be written.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=2)
                handle.write("\n")
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def __stamp(path: Path) -> _FileStamp | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    @classmethod
    def __parse_file(cls, path: Path, vendor: str) -> CloudCatalog | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _log.warning("Ignoring unreadable cloud catalog %s: %s", path, exc)
            return None
        catalog = cls.__parse_document(raw, vendor)
        if catalog is None:
            _log.warning(
                "Ignoring cloud catalog %s: not a schema-%d catalog of %s",
                path,
                CATALOG_SCHEMA,
                vendor,
            )
        return catalog

    @classmethod
    def __snapshot(cls, vendor: str) -> CloudCatalog:
        memo = cls.__snapshot_memo.get(vendor)
        if memo is not None:
            return memo
        catalog: CloudCatalog | None = None
        resource = resources.files(_SNAPSHOT_PACKAGE).joinpath(_SNAPSHOT_DIR, f"{vendor}.json")
        try:
            raw = json.loads(resource.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raw = None
        if raw is not None:
            parsed = cls.__parse_document(raw, vendor)
            if parsed is not None:
                catalog = CloudCatalog(vendor=vendor, fetched_at=None, models=parsed.models)
        if catalog is None:
            catalog = CloudCatalog(vendor=vendor, fetched_at=None, models=())
        cls.__snapshot_memo[vendor] = catalog
        return catalog

    @staticmethod
    def __parse_document(raw: object, vendor: str) -> CloudCatalog | None:
        if not isinstance(raw, dict):
            return None
        doc = cast(dict[str, object], raw)
        if doc.get("schema") != CATALOG_SCHEMA or doc.get("vendor") != vendor:
            return None
        raw_models = doc.get("models")
        if not isinstance(raw_models, list):
            return None
        source = catalog_source(vendor)
        models: list[CloudModelInfo] = []
        seen: set[str] = set()
        for entry in raw_models:
            if not isinstance(entry, dict):
                continue
            model = CloudModelInfo.from_json(cast(dict[str, object], entry))
            if model is None or model.vendor != vendor or model.model_id in seen:
                continue
            seen.add(model.model_id)
            models.append(source.enrich(model) if source is not None else model)
        raw_fetched = doc.get("fetched_at")
        fetched_at = (
            float(raw_fetched)
            if isinstance(raw_fetched, int | float) and not isinstance(raw_fetched, bool)
            else None
        )
        return CloudCatalog(vendor=vendor, fetched_at=fetched_at, models=tuple(models))
