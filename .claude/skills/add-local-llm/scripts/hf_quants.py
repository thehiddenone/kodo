#!/usr/bin/env python3
"""List the quants of a GGUF repo on Hugging Face, with shard-summed sizes.

Stdlib only. Usage:
    hf_quants.py <gguf_repo_id>

Prints the repo's card metadata (license, base_model, quantized_by, gated),
the base model's (license, tags, gated), then one row per quant:
decimal-GB size as the HF file listing shows it (the catalog's ``size_hint``
convention), shard count, and the filename to put in a catalog entry (the
first shard for a split GGUF). ``mmproj-*`` projectors and imatrix files
are listed separately, and so are standalone MTP heads (any file under an
``MTP/`` folder, or named ``mtp-*``/``mtp_*``, wherever it sits) — none of
them are quants. Heads whose name says ``shared`` are flagged: they borrow
the target model's tensors and can't be used (confirm with
``gguf_header.py --tensors``; the name is only a hint). Separate speculative
drafters (DSpark/DFlash block drafters, under a ``dspark/``/``dflash/``
folder or named ``dspark-*``/``dflash-*``) are listed apart too: they are
neither quants nor MTP heads. Set HF_TOKEN for gated repos.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from collections import defaultdict

_SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")


def _is_mtp_head(path: str) -> bool:
    parts = path.lower().split("/")
    return "mtp" in parts[:-1] or parts[-1].startswith(("mtp-", "mtp_"))


def _is_drafter(path: str) -> bool:
    parts = path.lower().split("/")
    prefixes = ("dspark", "dflash")
    return any(p in prefixes for p in parts[:-1]) or parts[-1].startswith(prefixes)


def _get(url: str) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": "kodo-skill"})
    token = os.environ.get("HF_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _card(repo: str) -> dict[str, object]:
    info = _get(f"https://huggingface.co/api/models/{repo}")
    assert isinstance(info, dict)
    card = info.get("cardData") or {}
    return {
        "id": info.get("id"),
        "gated": info.get("gated"),
        "license": card.get("license") if isinstance(card, dict) else None,
        "base_model": card.get("base_model") if isinstance(card, dict) else None,
        "quantized_by": card.get("quantized_by") if isinstance(card, dict) else None,
        "tags": info.get("tags"),
        "createdAt": info.get("createdAt"),
    }


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    repo = sys.argv[1]
    card = _card(repo)
    print("GGUF repo:", json.dumps(card, indent=1))
    base = card.get("base_model")
    for b in base if isinstance(base, list) else [base] if base else []:
        try:
            print("base model:", json.dumps(_card(str(b)), indent=1))
        except Exception as exc:  # noqa: BLE001 — informational only
            print(f"base model {b}: {exc}")

    tree = _get(f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true")
    assert isinstance(tree, list)
    sizes: dict[str, int] = defaultdict(int)
    shards: dict[str, list[str]] = defaultdict(list)
    other: list[str] = []
    heads: list[str] = []
    drafters: list[str] = []
    for item in tree:
        path = item.get("path", "")
        if item.get("type") != "file" or not path.endswith(".gguf"):
            continue
        base_name = path.rsplit("/", 1)[-1].lower()
        if _is_mtp_head(path):
            flag = "  [shared: unusable]" if "shared" in base_name else ""
            heads.append(f"{path}  {item.get('size', 0) / 1e9:.2f} GB{flag}")
            continue
        if _is_drafter(path):
            drafters.append(f"{path}  {item.get('size', 0) / 1e9:.2f} GB")
            continue
        if base_name.startswith("mmproj") or "imatrix" in base_name:
            other.append(f"{path}  {item.get('size', 0) / 1e9:.2f} GB")
            continue
        key = _SHARD.sub("", path)
        sizes[key] += int(item.get("size", 0))
        shards[key].append(path)

    print(f"\n{'quant key':70} {'GB':>8} shards  filename")
    for key in sorted(sizes, key=lambda k: -sizes[k]):
        files = sorted(shards[key])
        print(f"{key:70} {sizes[key] / 1e9:8.2f} {len(files):6}  {files[0]}")
    if heads:
        print("\nstandalone MTP heads (never quants; candidates for mtp_sidecars.json):")
        for line in heads:
            print("  " + line)
    if drafters:
        print("\nseparate drafters (never quants, not MTP heads; read their headers):")
        for line in drafters:
            print("  " + line)
    if other:
        print("\nnot quants (projectors / imatrix):")
        for line in other:
            print("  " + line)


if __name__ == "__main__":
    main()
