"""Generate Bedrock's model table and fallback price snapshot from AWS's own pages.

Bedrock's model-list APIs give ids, names, providers, modalities and
lifecycle, but no context window, output ceiling, prompt-cache limits, tool
support or price (doc/LLM_REGISTRY.md §3b). AWS documents all of those, so
this tool reads them and writes two checked-in package-data files:

* ``model_table.json`` — one row per text-output model, from its model card
  (``https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-<slug>.md``,
  each row naming its card as ``source``), the API-compatibility page (which
  models Converse can drive) and the prompt-caching page (each model's
  explicit-cache limits).
* ``price_snapshot.json`` — every region's prices from the public Price List
  bulk files (:mod:`._price_list`), the fallback a region uses until its first
  live price fetch.

Run it when AWS adds or changes models::

    python -m kodo.llms.bedrock._generate_table [--out-dir DIR]

It prints the card models it found no Price List name for, and the Price List
names it matched to no card, so ``_catalog_table.PRICE_LIST_NAMES`` can be
extended. Request shapes the cards do not spell out (how a model's reasoning
is controlled through Converse) are not generated: they live in
``_catalog_table.py``.

Never edit the generated files by hand; change this parser or the
hand-written table and re-run it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from ._catalog_table import PRICE_LIST_NAMES
from ._price_list import PRICE_LIST_OFFERS, parse_price_list

__all__ = ["GenerationReport", "generate_bedrock_tables", "main"]

_DOCS = "https://docs.aws.amazon.com/bedrock/latest/userguide/"
MODEL_CARDS_INDEX_URL = _DOCS + "model-cards.md"
API_COMPATIBILITY_URL = _DOCS + "models-api-compatibility.md"
PROMPT_CACHING_URL = _DOCS + "prompt-caching.md"
_PRICE_LIST_ALL_REGIONS = (
    "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{offer}/current/index.json"
)

MODEL_TABLE_FILE = "model_table.json"
PRICE_SNAPSHOT_FILE = "price_snapshot.json"
TABLE_SCHEMA = 1

_FETCH_TIMEOUT_SECONDS = 300

#: Inference-profile id prefixes: the geographies AWS names profiles after,
#: plus ``global``.
PROFILE_PREFIXES: tuple[str, ...] = (
    "global",
    "us",
    "us-gov",
    "eu",
    "apac",
    "au",
    "jp",
    "in",
    "ca",
)

_YES = "icon-yes"
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_CARD_LINK = re.compile(r"[(\"](?:\./)?(model-card-[a-z0-9-]+)\.(?:md|html)[)\"]")
_MODEL_ID = re.compile(r"[a-z][a-z0-9-]*\.[a-z0-9][a-z0-9.:_-]*")
_REGION = re.compile(r"^([a-z]{2}(?:-gov)?-[a-z]+-\d)")
_NUMBER = re.compile(r"([\d][\d,.]*)\s*([KkMm])?")
_LONG_CONTEXT = re.compile(
    r"(?:exceeds?|more than|over)\s+([\d][\d,]*)(K)?\s+(?:input\s+)?tokens", re.IGNORECASE
)


@dataclass(frozen=True)
class GenerationReport:
    """What one run wrote and what it could not match.

    Attributes:
        models: Number of model rows written.
        regions: Number of regions with prices.
        unpriced_models: Converse models no Price List name maps to.
        unmatched_price_names: Price List model names matched to no card.
        written: The files written.
    """

    models: int
    regions: int
    unpriced_models: tuple[str, ...]
    unmatched_price_names: tuple[str, ...]
    written: tuple[Path, ...]


# ----------------------------------------------------------------------
# Markdown helpers
# ----------------------------------------------------------------------


def _plain(cell: str) -> str:
    """A table cell or line without images, link targets or markdown escapes."""
    text = _LINK.sub(r"\1", _IMAGE.sub("", cell))
    return text.replace("\\", "").replace("`", "").replace("*", "").strip()


def _tables(text: str) -> list[tuple[int, list[list[str]]]]:
    """Every markdown table: (offset of its header line, rows without the separator)."""
    tables: list[tuple[int, list[list[str]]]] = []
    lines = text.split("\n")
    offset = 0
    index = 0
    offsets = []
    for line in lines:
        offsets.append(offset)
        offset += len(line) + 1
    while index < len(lines):
        if lines[index].lstrip().startswith("|"):
            start = index
            rows: list[list[str]] = []
            while index < len(lines) and lines[index].lstrip().startswith("|"):
                row = lines[index].strip()
                if not re.match(r"^\|\s*-{3}", row):
                    rows.append([c.strip() for c in row.strip("|").split("|")])
                index += 1
            tables.append((offsets[start], rows))
        else:
            index += 1
    return tables


def _table_after(text: str, marker: str) -> list[list[str]]:
    """The first table after *marker*'s first occurrence, ``[]`` if none."""
    position = text.find(marker)
    if position < 0:
        return []
    for offset, rows in _tables(text):
        if offset >= position:
            return rows
    return []


def _header_index(header: Sequence[str], name: str) -> int:
    lowered = [_plain(h).lower() for h in header]
    return lowered.index(name) if name in lowered else -1


def _bullets(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for match in re.finditer(r"^\+ \*\*([^*]+):\*\*\s*(.*)$", text, re.MULTILINE):
        out.setdefault(match.group(1).strip(), match.group(2).strip())
    return out


def _tokens(text: str) -> int:
    """``"1M tokens"`` → 1000000, ``"128K"`` → 128000, ``"128K (131,072)"`` → 131072."""
    explicit = re.search(r"\(([\d,]{4,})\)", text)
    if explicit:
        return int(explicit.group(1).replace(",", ""))
    match = _NUMBER.search(text)
    if not match:
        return 0
    value = float(match.group(1).replace(",", ""))
    unit = (match.group(2) or "").upper()
    scale = 1_000_000 if unit == "M" else 1_000 if unit == "K" else 1
    return int(value * scale)


def _section(text: str, heading: str) -> str:
    """The body of the ``## <heading>`` section, ``""`` if absent."""
    match = re.search(
        rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL
    )
    return match.group(1) if match else ""


def _ids_in(cell: str) -> list[str]:
    return [m for m in _MODEL_ID.findall(_plain(cell).replace("<br />", " ")) if "." in m]


# ----------------------------------------------------------------------
# One model card
# ----------------------------------------------------------------------


def _listed(cell: str, column: Sequence[str], name: str) -> bool:
    """Whether *cell* marks *name* as supported.

    Most cards mark each entry with a yes/no icon; a few list only the
    supported entries as plain text, with no icon anywhere in the column.
    """
    if any(_YES in c or "icon-no" in c for c in column):
        return _YES in cell and _plain(cell) == name
    return re.search(rf"\b{re.escape(name)}\b", _plain(cell)) is not None


def _is_text_model(text: str) -> bool:
    for _, rows in _tables(text):
        if not rows:
            continue
        column = _header_index(rows[0], "output modalities")
        if column < 0:
            continue
        cells = [row[column] for row in rows[1:] if len(row) > column]
        return any(_listed(cell, cells, "Text") for cell in cells)
    return False


def _runtime_converse(text: str, compat: Mapping[str, bool], slug: str) -> bool:
    """Whether Converse drives the model on ``bedrock-runtime``."""
    rows = _table_after(text, "**APIs supported on `bedrock-runtime` endpoint**")
    if len(rows) >= 2:
        column = _header_index(rows[0], "converse")
        if column >= 0 and len(rows[1]) > column:
            return _YES in rows[1][column]
    for _, table in _tables(text):
        if table and _header_index(table[0], "apis supported") >= 0:
            column = _header_index(table[0], "apis supported")
            cells = [row[column] for row in table[1:] if len(row) > column]
            return any(_listed(cell, cells, "Converse") for cell in cells)
    return compat.get(slug, False)


def _tool_use(text: str) -> str:
    """``"supported"`` / ``"unsupported"`` / ``"unknown"`` from the runtime features table."""
    for marker in (
        "**Features supported using `bedrock-runtime` endpoint**",
        "**Features supported on the `bedrock-runtime` endpoint**",
        "**Features supported using `bedrock-runtime`**",
    ):
        rows = _table_after(text, marker)
        if len(rows) >= 2:
            supported = rows[1][0] if rows[1] else ""
            unsupported = rows[1][1] if len(rows[1]) > 1 else ""
            for cell, verdict in ((supported, "supported"), (unsupported, "unsupported")):
                if "[Client-side tool calling]" in cell or "[Tool use]" in cell:
                    return verdict
            return "unknown"
    return "unknown"


def _programmatic_ids(text: str) -> tuple[str, list[str], str]:
    """(bare runtime model id or ``""``, geo profile ids, global profile id or ``""``)."""
    for _, rows in _tables(text):
        if not rows or _header_index(rows[0], "model id") < 0:
            continue
        header = rows[0]
        endpoint = _header_index(header, "endpoint")
        model_col = _header_index(header, "model id")
        geo_col = _header_index(header, "geo inference id")
        global_col = _header_index(header, "global inference id")
        for row in rows[1:]:
            if endpoint >= 0 and (
                len(row) <= endpoint or _plain(row[endpoint]) != "bedrock-runtime"
            ):
                continue
            bare = _ids_in(row[model_col]) if len(row) > model_col else []
            geo = _ids_in(row[geo_col]) if 0 <= geo_col < len(row) else []
            glob = _ids_in(row[global_col]) if 0 <= global_col < len(row) else []
            return (bare[0] if bare else "", geo, glob[0] if glob else "")
    return "", [], ""


def _strip_profile(model_id: str) -> str:
    head, _, rest = model_id.partition(".")
    return rest if head in PROFILE_PREFIXES and rest else model_id


def _availability(text: str) -> dict[str, list[str]]:
    """``{"in_region": [...], "geo": [...], "global": [...]}`` regions on ``bedrock-runtime``."""
    out: dict[str, list[str]] = {"in_region": [], "geo": [], "global": []}
    rows = _table_after(text, "**Availability using the `bedrock-runtime` endpoint**")
    if not rows:
        # Cards with one endpoint put the table straight under the heading.
        rows = _table_after(text, "## Regional Availability")
    if not rows or _header_index(rows[0], "region") < 0 or _header_index(rows[0], "geo") < 0:
        return out
    for row in rows[1:]:
        match = _REGION.match(_plain(row[0]))
        if not match or len(row) < 4:
            continue
        for column, key in ((1, "in_region"), (2, "geo"), (3, "global")):
            if _YES in row[column]:
                out[key].append(match.group(1))
    return out


def _geo_sources(text: str) -> dict[str, list[str]]:
    """Geo profile id → the source regions it may be called from."""
    out: dict[str, list[str]] = {}
    for match in re.finditer(r"Geo inference ID:\s*`([^`]+)`", text):
        rows = _table_after(text[match.end() :], "|")
        regions = [m.group(1) for row in rows[1:] if (m := _REGION.match(_plain(row[0])))]
        out[match.group(1)] = regions
    return out


#: Which source regions a geographic profile prefix serves, for cards that
#: list a geo profile id without its "Geo: <XX>" source-region table. The
#: more specific Asia-Pacific prefixes come before ``apac``.
_GEO_PREFIX_REGIONS: tuple[tuple[str, Callable[[str], bool]], ...] = (
    ("us-gov", lambda r: r.startswith("us-gov-")),
    ("us", lambda r: r.startswith("us-") and not r.startswith("us-gov-")),
    ("ca", lambda r: r.startswith("ca-")),
    ("eu", lambda r: r.startswith("eu-")),
    ("jp", lambda r: r in ("ap-northeast-1", "ap-northeast-3")),
    ("au", lambda r: r in ("ap-southeast-2", "ap-southeast-4")),
    ("in", lambda r: r in ("ap-south-1", "ap-south-2")),
    ("apac", lambda r: r.startswith("ap-")),
)


def _fill_geo_sources(
    geo_ids: Sequence[str], listed: Mapping[str, list[str]], geo_regions: Sequence[str]
) -> dict[str, list[str]]:
    """Every geo profile → its source regions: as the card lists them, else by prefix.

    A region the availability table marks "Geo" goes to the most specific
    unlisted profile whose geography covers it, and only when no listed
    profile already serves it.
    """
    out = {profile: list(listed.get(profile, [])) for profile in geo_ids}
    served = {region for regions in out.values() for region in regions}
    for region in geo_regions:
        if region in served:
            continue
        for prefix, covers in _GEO_PREFIX_REGIONS:
            profile = next(
                (p for p in geo_ids if p.partition(".")[0] == prefix and not listed.get(p)), None
            )
            if profile is not None and covers(region):
                out[profile].append(region)
                break
    return out


def _long_context_above(text: str) -> int:
    match = _LONG_CONTEXT.search(_section(text, "Pricing"))
    if not match:
        return 0
    value = int(match.group(1).replace(",", ""))
    return value * 1_000 if match.group(2) else value


def _card_cache_limits(text: str, slug: str) -> dict[str, object] | None:
    """A card's own explicit-cache table, for a model the prompt-caching page omits."""
    if "Converse doesn't support explicit caching" in text:
        return None
    for _, rows in _tables(text):
        if len(rows) < 2 or _header_index(rows[0], "explicit prompt caching supported") < 0:
            continue
        header = [_plain(h).lower() for h in rows[0]]
        fields_col = next(
            (i for i, h in enumerate(header) if h.startswith("fields that accept")), -1
        )
        min_col = next((i for i, h in enumerate(header) if h.startswith("min tokens")), -1)
        max_col = next((i for i, h in enumerate(header) if h.startswith("max cache")), -1)
        ttl_col = next((i for i, h in enumerate(header) if "ttl" in h), -1)
        row = rows[1]
        if min(fields_col, min_col, max_col, ttl_col) < 0 or len(row) <= max(
            fields_col, min_col, max_col, ttl_col
        ):
            return None
        if not _plain(row[0]).lower().startswith("yes"):
            return None
        fields = [
            f
            for f in ("system", "messages", "tools")
            if re.search(rf"\b{f}\b", _plain(row[fields_col]))
        ]
        if not fields:
            return None
        return {
            "min_tokens": _tokens(_plain(row[min_col])),
            "max_checkpoints": _tokens(_plain(row[max_col])),
            "fields": fields,
            "ttl_1h": "1 hour" in _plain(row[ttl_col]).lower(),
            "source": f"{_DOCS}{slug}.md",
        }
    return None


def _provider(text: str, title: str) -> str:
    match = re.search(r"^## !\[[^\]]*\]\([^)]*\)\s*(.+?)\s+—\s+", text, re.MULTILINE)
    return match.group(1).strip() if match else title.split(" ")[0]


@dataclass(frozen=True)
class _Card:
    """One parsed text-model card."""

    slug: str
    base_id: str
    row: dict[str, object]


def _parse_card(slug: str, text: str, compat: Mapping[str, bool]) -> _Card | None:
    """A text model's table row, or ``None`` for a non-text model or an id-less card."""
    if not _is_text_model(text):
        return None
    title_match = re.search(r"^# (.+)$", text, re.MULTILINE)
    title = _plain(title_match.group(1)) if title_match else slug
    bare, geo, glob = _programmatic_ids(text)
    base_id = bare or next((_strip_profile(i) for i in [*geo, glob] if i), "")
    if not base_id:
        return None
    bullets = _bullets(text)
    context_text = bullets.get("Context window", "")
    output_text = bullets.get("Max output tokens", "")
    profile_ids = [*geo, *([glob] if glob else [])]
    availability = _availability(text)
    row: dict[str, object] = {
        "name": title,
        "provider": _provider(text, title),
        "source": f"{_DOCS}{slug}.md",
        "lifecycle": _plain(bullets.get("Model lifecycle", "")),
        "context_window": _tokens(context_text),
        "context_shared_with_output": "shared between input and output" in context_text,
        "max_output_tokens": 0 if "minus input" in output_text else _tokens(output_text),
        "converse": _runtime_converse(text, compat, slug),
        "bare_id_invocable": bool(bare),
        "tool_use": _tool_use(text),
        "reasoning": _plain(bullets.get("Reasoning", "")),
        "profile_ids": profile_ids,
        "geo_profile_sources": _fill_geo_sources(geo, _geo_sources(text), availability["geo"]),
        "availability": availability,
        "long_context_above": _long_context_above(text),
        "card_prompt_cache": _card_cache_limits(text, slug),
    }
    return _Card(slug=slug, base_id=base_id, row=row)


# ----------------------------------------------------------------------
# Index pages
# ----------------------------------------------------------------------


def _card_slugs(index: str) -> list[str]:
    return sorted(set(_CARD_LINK.findall(index)))


def _api_compatibility(text: str) -> dict[str, bool]:
    """Card slug → its Converse column on the API-compatibility page."""
    out: dict[str, bool] = {}
    for _, rows in _tables(text):
        if not rows or _header_index(rows[0], "converse") < 0:
            continue
        column = _header_index(rows[0], "converse")
        for row in rows[1:]:
            match = _CARD_LINK.search(row[0])
            if match and len(row) > column:
                out[match.group(1)] = _YES in row[column]
    return out


def _prompt_cache_limits(text: str) -> dict[str, dict[str, object]]:
    """Model id → its explicit-cache limits from the prompt-caching page, Converse only."""
    out: dict[str, dict[str, object]] = {}
    for _, rows in _tables(text):
        if not rows or _header_index(rows[0], "model id") < 0:
            continue
        header = [_plain(h).lower() for h in rows[0]]
        if not any(h.startswith("fields that accept") for h in header):
            continue
        fields_col = next(i for i, h in enumerate(header) if h.startswith("fields that accept"))
        min_col = next(i for i, h in enumerate(header) if h.startswith("minimum"))
        max_col = next(i for i, h in enumerate(header) if h.startswith("maximum"))
        ttl_col = next(i for i, h in enumerate(header) if "ttl" in h)
        id_col = header.index("model id")
        for row in rows[1:]:
            if len(row) <= max(fields_col, min_col, max_col, ttl_col, id_col):
                continue
            fields_text = _plain(row[fields_col])
            if "Converse doesn't support" in fields_text:
                continue
            fields = [
                f for f in ("system", "messages", "tools") if re.search(rf"\b{f}\b", fields_text)
            ]
            if not fields:
                continue
            ttl_text = _plain(row[ttl_col]).lower()
            out[_plain(row[id_col])] = {
                "min_tokens": _tokens(_plain(row[min_col])),
                "max_checkpoints": _tokens(_plain(row[max_col])),
                "fields": fields,
                "ttl_1h": "1 hour" in ttl_text,
                "source": PROMPT_CACHING_URL,
            }
    return out


# ----------------------------------------------------------------------
# Price List names
# ----------------------------------------------------------------------


def _normalise_name(name: str) -> str:
    text = name.lower().replace("(amazon bedrock edition)", "")
    text = re.sub(r"^openai\s+", "", text)
    text = re.sub(r"[-:_/]", " ", text)
    text = re.sub(r"\binstruct\b", " ", text)
    text = re.sub(r"\b(\d+)\.0\b", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _price_list_model_names(documents: Sequence[Mapping[str, object]]) -> set[str]:
    names: set[str] = set()
    for document in documents:
        products = document.get("products")
        if not isinstance(products, dict):
            continue
        for product in cast(dict[str, object], products).values():
            attributes = (
                cast(dict[str, object], product).get("attributes")
                if isinstance(product, dict)
                else None
            )
            model = (
                cast(dict[str, object], attributes).get("model")
                if isinstance(attributes, dict)
                else None
            )
            if isinstance(model, str) and model.strip():
                names.add(model.strip())
    return names


def _match_price_names(
    cards: Sequence[_Card], available: set[str], overrides: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    """Base model id → the Price List names that price it."""
    by_normalised: dict[str, list[str]] = {}
    for name in available:
        by_normalised.setdefault(_normalise_name(name), []).append(name)
    out: dict[str, list[str]] = {}
    for card in cards:
        explicit = [n for n in overrides.get(card.base_id, ()) if n in available]
        matched = sorted(by_normalised.get(_normalise_name(str(card.row["name"])), []))
        # A few Price List rows are named by the model id itself.
        ids = [card.base_id, *cast(list[str], card.row["profile_ids"])]
        by_id = sorted(name for name in available if name in ids)
        out[card.base_id] = sorted({*(explicit or matched), *by_id})
    return out


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------


def _decode(raw: bytes) -> Mapping[str, object]:
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("Price List file is not a JSON object")
    return cast(dict[str, object], decoded)


def _regions(documents: Sequence[Mapping[str, object]]) -> list[str]:
    regions: set[str] = set()
    for document in documents:
        products = document.get("products")
        for product in (
            cast(dict[str, object], products).values() if isinstance(products, dict) else []
        ):
            attributes = (
                cast(dict[str, object], product).get("attributes")
                if isinstance(product, dict)
                else None
            )
            code = (
                cast(dict[str, object], attributes).get("regionCode")
                if isinstance(attributes, dict)
                else None
            )
            if isinstance(code, str) and code:
                regions.add(code)
    return sorted(regions)


def _write_json(path: Path, payload: Mapping[str, object], *, compact: bool = False) -> None:
    text = (
        json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if compact
        else json.dumps(payload, indent=1, sort_keys=True)
    )
    path.write_text(text + "\n", encoding="utf-8")


def generate_bedrock_tables(fetch: Callable[[str], bytes], out_dir: Path) -> GenerationReport:
    """Read AWS's pages and Price List and write the two table files.

    Args:
        fetch (Callable[[str], bytes]): Downloads one URL (tests pass a fake).
        out_dir (Path): Where ``model_table.json`` and ``price_snapshot.json``
            are written.

    Returns:
        GenerationReport: What was written and what stayed unmatched.

    Raises:
        RuntimeError: The model-card index lists no card, or no card parses
            as a text model (a changed page layout must not blank the table).
    """
    index = fetch(MODEL_CARDS_INDEX_URL).decode("utf-8")
    slugs = _card_slugs(index)
    if not slugs:
        raise RuntimeError("The model-card index lists no model card")
    compat = _api_compatibility(fetch(API_COMPATIBILITY_URL).decode("utf-8"))
    caching = _prompt_cache_limits(fetch(PROMPT_CACHING_URL).decode("utf-8"))
    cards: list[_Card] = []
    for slug in slugs:
        card = _parse_card(slug, fetch(f"{_DOCS}{slug}.md").decode("utf-8"), compat)
        if card is not None:
            cards.append(card)
    if not cards:
        raise RuntimeError("No model card parsed as a text model")

    documents = [
        _decode(fetch(_PRICE_LIST_ALL_REGIONS.format(offer=offer))) for offer in PRICE_LIST_OFFERS
    ]
    available = _price_list_model_names(documents)
    price_names = _match_price_names(cards, available, PRICE_LIST_NAMES)

    models: dict[str, dict[str, object]] = {}
    for card in sorted(cards, key=lambda c: c.base_id):
        row = dict(card.row)
        card_cache = row.pop("card_prompt_cache")
        row["prompt_cache"] = caching.get(card.base_id) or card_cache
        row["price_list_names"] = price_names.get(card.base_id, [])
        models[card.base_id] = row

    names = {name: base for base, listed in price_names.items() for name in listed}
    long_context = {base: int(cast(int, row["long_context_above"])) for base, row in models.items()}
    regions: dict[str, dict[str, object]] = {}
    for region in _regions(documents):
        prices = parse_price_list(documents, region, names, long_context)
        if prices:
            regions[region] = {base: p.to_json() for base, p in prices.items()}

    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    out_dir.mkdir(parents=True, exist_ok=True)
    table_path = out_dir / MODEL_TABLE_FILE
    _write_json(
        table_path,
        {
            "schema": TABLE_SCHEMA,
            "generated_at": stamp,
            "sources": [MODEL_CARDS_INDEX_URL, API_COMPATIBILITY_URL, PROMPT_CACHING_URL],
            "models": models,
        },
    )
    snapshot_path = out_dir / PRICE_SNAPSHOT_FILE
    _write_json(
        snapshot_path,
        {
            "schema": TABLE_SCHEMA,
            "generated_at": stamp,
            "publication_dates": {
                offer: str(doc.get("publicationDate", ""))
                for offer, doc in zip(PRICE_LIST_OFFERS, documents, strict=True)
            },
            "regions": regions,
        },
        compact=True,
    )
    matched = set(names)
    return GenerationReport(
        models=len(models),
        regions=len(regions),
        unpriced_models=tuple(
            sorted(
                base
                for base, row in models.items()
                if row["converse"] and not row["price_list_names"]
            )
        ),
        unmatched_price_names=tuple(sorted(available - matched)),
        written=(table_path, snapshot_path),
    )


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "kodo-bedrock-table-generator"})
    with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310 — fixed https URLs
        return cast(bytes, response.read())


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point.

    Args:
        argv (Sequence[str] | None): Arguments; ``None`` reads ``sys.argv``.

    Returns:
        int: ``0`` on success.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).parent,
        help="where to write the two files (default: this package)",
    )
    args = parser.parse_args(argv)
    report = generate_bedrock_tables(_download, args.out_dir)
    print(f"{report.models} models, prices for {report.regions} regions")
    for path in report.written:
        print(f"wrote {path}")
    if report.unpriced_models:
        print("Converse models with no Price List name:")
        for base in report.unpriced_models:
            print(f"  {base}")
    if report.unmatched_price_names:
        print("Price List names matched to no model card:")
        for name in report.unmatched_price_names:
            print(f"  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
