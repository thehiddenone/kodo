"""Rank Hugging Face GGUF search hits for the "add a local LLM" search box.

A Hub search sorts purely by downloads, which puts fine-tunes and merges next
to the original repos. The settings dialog wants the opposite emphasis, so
hits are split into three publisher tiers and shown tier by tier, each tier
sorted by downloads:

- **top** — the labs that train the models and publish their own GGUFs, plus
  ``ggml-org`` (llama.cpp's own conversions);
- **known** — established quantizers that republish many labs' models;
- **other** — everyone else.

Publishers are matched on the repo id's owner, ignoring case.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ._hub import RepoSearchHit

__all__ = [
    "HF_KNOWN_PUBLISHERS",
    "HF_TOP_PUBLISHERS",
    "SEARCH_MIN_QUERY_LENGTH",
    "RankedSearchHit",
    "rank_search_hits",
]

#: Original authors and big contributors: ranked first.
HF_TOP_PUBLISHERS: frozenset[str] = frozenset(
    {
        "Qwen",
        "ornith-ai",
        "ggml-org",
        "google",
        "mistralai",
        "microsoft",
        "ibm-granite",
        "LiquidAI",
        "nvidia",
        "allenai",
        "HuggingFaceTB",
        "tiiuae",
        "zai-org",
        "poolside",
        "NousResearch",
        "Nanbeige",
        "thinkingmachines",
        # Labs that publish GGUFs of their own models (survey of 2026-12-13).
        "openbmb",
        "tencent",
        "inclusionAI",
        "arcee-ai",
        "JetBrains",
        "speakleash",
        "IFM",
        "LGAI-EXAONE",
        "InternScience",
        "internlm",
        "XHToken",
        "Zyphra",
        "sarvamai",
        "CohereLabs",
        "stepfun-ai",
        "Aleph-Alpha",
        "RecursiveSI",
        "baichuan-inc",
        "meta-models",
        "facebook",
        "skt",
        "ServiceNow-AI",
        "ai21labs",
        "EleutherAI",
        "SupraLabs",
        # Labs with no GGUF repos of their own at that survey: listed so that
        # any GGUF they publish later ranks with the labs' own.
        "deepseek-ai",
        "moonshotai",
        "MiniMaxAI",
        "openai",
        "baidu",
        "XiaomiMiMo",
        "meituan-longcat",
        "Amazon-FMR",
        "nex-agi",
        "upstage",
        "Kwaipilot",
        "kakaocorp",
        "naver-hyperclovax",
        "swiss-ai",
        "utter-project",
        "trillionlabs",
        "Motif-Technologies",
        "RWKV",
        "apple",
        "amd",
        "meta-llama",
    }
)

#: Established quantizers: ranked after the top publishers.
HF_KNOWN_PUBLISHERS: frozenset[str] = frozenset(
    {
        "unsloth",
        "bartowski",
        "huihui-ai",
        "lmstudio-community",
        "mradermacher",
        "MaziyarPanahi",
        "QuantFactory",
        "second-state",
        "empero-ai",
        "prism-ml",
        "jinaai",
        "aisingapore",
        # Accounts that published new quants or fine-tunes in each of the six
        # 30-day windows before the 2026-12-13 survey, or in five of them, and
        # whose surveyed repos total at least 10,000 downloads.
        "0xSero",
        "Abiray",
        "aimeri",
        "alphaZimuth",
        "antirez",
        "AtomicChat",
        "audio-cpp",
        "Baekpica",
        "Blackfrost-AI",
        "bottlecapai",
        "ciruai",
        "cstr",
        "cvgro",
        "cyankiwi",
        "DavidAU",
        "ddh0",
        "dealignai",
        "DeepBeepMeep",
        "DevQuasar",
        "Felladrin",
        "FINAL-Bench",
        "gbuzhf",
        "gguf-org",
        "goldhub",
        "handy-computer",
        "Hikari07jp",
        "hotdogs",
        "iapp",
        "ilintar",
        "Jackrong",
        "jakeatx",
        "kaitchup",
        "kingjones777",
        "litert-community",
        "llmfan46",
        "lm-kit",
        "Lucebox",
        "ManniX-ITA",
        "mlx-community",
        "molbal",
        "mudler",
        "Myric",
        "NANI-Nithin",
        "nerkyor",
        "OBLITERATUS",
        "oracomputing",
        "orcarouter",
        "OS-Software",
        "peculiar-ragdoll",
        "philbert440",
        "pottokao",
        "prithivMLmods",
        "ProCreations",
        "PrunaAI",
        "qvac",
        "RadixArk",
        "ReadyArt",
        "realrebelai",
        "RedHatAI",
        "Rumiii",
        "sahilchachra",
        "saidutta69",
        "sakamakismile",
        "SC117",
        "spiritfather",
        "SZLHOLDINGS",
        "t8star",
        "TheDrummer",
        "Thox-ai",
        "vantagewithai",
        "vultr",
        "WaveCut",
        "weareapexcreators",
        "webbrain-one",
        "WhiskyAKM",
        "YTan2000",
    }
)

#: Shorter queries match too much of the Hub to be useful and are not sent.
SEARCH_MIN_QUERY_LENGTH = 2

_TIERS = ("top", "known", "other")
_TOP = frozenset(name.lower() for name in HF_TOP_PUBLISHERS)
_KNOWN = frozenset(name.lower() for name in HF_KNOWN_PUBLISHERS)


@dataclass(frozen=True)
class RankedSearchHit:
    """A search hit with its publisher tier.

    Attributes:
        hit: The hit as the Hub returned it.
        author: The repo id's owner.
        tier: ``"top"``, ``"known"`` or ``"other"``.
    """

    hit: RepoSearchHit
    author: str
    tier: str


def _tier(author: str) -> str:
    folded = author.lower()
    if folded in _TOP:
        return "top"
    if folded in _KNOWN:
        return "known"
    return "other"


def rank_search_hits(hits: Iterable[RepoSearchHit], limit: int) -> tuple[RankedSearchHit, ...]:
    """Order hits top publishers first, then known publishers, then the rest.

    Within a tier, hits are sorted by downloads (descending), ties by repo id.

    Args:
        hits (Iterable[RepoSearchHit]): Hits in any order.
        limit (int): Most hits to return; the cut is made after ranking, so a
            top-tier hit outranks any number of more downloaded others.

    Returns:
        tuple[RankedSearchHit, ...]: At most *limit* ranked hits.
    """
    ranked = [
        RankedSearchHit(hit=hit, author=author, tier=_tier(author))
        for hit in hits
        for author in (hit.repo_id.split("/", 1)[0],)
    ]
    ranked.sort(key=lambda r: (_TIERS.index(r.tier), -r.hit.downloads, r.hit.repo_id.lower()))
    return tuple(ranked[:limit])
