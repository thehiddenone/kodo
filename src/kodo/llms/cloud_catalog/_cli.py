"""The snapshot generator behind ``python -m kodo.llms.cloud_catalog`` (doc/CLOUD_CATALOG.md §6).

Fetches each selected vendor's catalog and writes it as that vendor's shipped
snapshot (``snapshots/<vendor>.json``): API facts only, ``fetched_at: null``
plus ``generated_at``. Keys come from ``--keys-file`` (``{vendor: secret}``)
or, without it, from the environment variables kodo-headless reads
(:func:`kodo.common.resolve_vendor_api_key`). A key is never printed. A vendor
whose source is not :attr:`~kodo.llms.cloud_catalog.CloudCatalogSource.live`
needs no key. Only vendors fetched successfully are written; the rest are
reported, and the exit status is ``1`` if any was not written.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO, cast

import aiohttp

from kodo.common import resolve_vendor_api_key

from ._sources import CATALOG_VENDORS, catalog_source
from ._store import CloudCatalogStore

__all__ = ["run_snapshot_cli"]

_FETCH_TIMEOUT_SECONDS = 30.0
_DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "snapshots"


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m kodo.llms.cloud_catalog",
        description="Regenerate the shipped cloud model catalog snapshots.",
    )
    parser.add_argument(
        "--keys-file",
        type=Path,
        default=None,
        help="JSON file {vendor: api_key}; without it keys come from the environment.",
    )
    parser.add_argument(
        "--vendor",
        action="append",
        choices=CATALOG_VENDORS,
        default=None,
        help="Vendor to regenerate (repeatable; default: all).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_DEFAULT_OUT_DIR,
        help="Directory to write <vendor>.json into (default: the package's snapshots/).",
    )
    return parser.parse_args(argv)


def _read_keys_file(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("the keys file must hold a JSON object {vendor: api_key}")
    return {
        str(vendor): value
        for vendor, value in cast(dict[str, object], raw).items()
        if isinstance(value, str)
    }


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "***") if key else text


async def _generate(
    vendors: Sequence[str], keys: Mapping[str, str], out_dir: Path, out: TextIO
) -> bool:
    all_written = True
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=_FETCH_TIMEOUT_SECONDS)
    ) as session:
        for vendor in vendors:
            source = catalog_source(vendor)
            if source is None:
                print(f"{vendor}: skipped (no catalog source)", file=out)
                all_written = False
                continue
            key = keys.get(vendor, "")
            if source.live and not key:
                print(f"{vendor}: skipped (no API key)", file=out)
                all_written = False
                continue
            try:
                models = await asyncio.wait_for(source.fetch(key, session), _FETCH_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001 — reported, the other vendors still run
                message = _scrub(f"{type(exc).__name__}: {exc}", key)
                print(f"{vendor}: failed ({message})", file=out)
                all_written = False
                continue
            if not models:
                print(f"{vendor}: failed (the model list holds no drivable model)", file=out)
                all_written = False
                continue
            path = out_dir / f"{vendor}.json"
            try:
                CloudCatalogStore.write_document(
                    path, CloudCatalogStore.document(vendor, models, None, generated_at=time.time())
                )
            except OSError as exc:  # reported, the other vendors still run
                print(f"{vendor}: not written ({type(exc).__name__}: {exc})", file=out)
                all_written = False
                continue
            print(f"{vendor}: wrote {len(models)} models to {path}", file=out)
    return all_written


def run_snapshot_cli(argv: Sequence[str] | None = None) -> int:
    """Run the snapshot generator.

    Args:
        argv (Sequence[str] | None): Arguments without the program name;
            ``None`` reads ``sys.argv``.

    Returns:
        int: ``0`` when every selected vendor was written, else ``1``
        (``2`` for an unreadable keys file).
    """
    args = _parse_args(argv)
    vendors: Sequence[str] = args.vendor or CATALOG_VENDORS
    if args.keys_file is not None:
        try:
            keys = _read_keys_file(args.keys_file)
        except (OSError, ValueError) as exc:
            print(f"Cannot read the keys file {args.keys_file}: {exc}", file=sys.stderr)
            return 2
    else:
        keys = {v: k for v in vendors if (k := resolve_vendor_api_key(v, os.environ))}
    ok = asyncio.run(_generate(vendors, keys, args.out_dir, sys.stdout))
    return 0 if ok else 1
