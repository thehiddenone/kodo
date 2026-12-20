"""Model eras: which local LLM families are *modern* and which *historical*.

kodo-vsix lists the quants of historical families in their own "Historical LLM
quants" section of Kōdo Settings › Local Inference, below the modern ones.
A family (``base_llm``) is **historical** when either holds:

- it is **superseded** — a newer model of the same lab line covers the same
  size segment (:data:`SUPERSEDED_FAMILIES`, a judgement call kept by hand), or
- its base model was **released before** :data:`HISTORICAL_CUTOFF`
  (:data:`FAMILY_RELEASE_DATES`).

The release date is the creation date of the *base model's* Hugging Face repo
(``createdAt`` from ``https://huggingface.co/api/models/<repo>``), not the date
of the GGUF repo a quant comes from: a quantizer may publish weeks later. The
base repo is the quant repo's ``cardData.base_model``, or the one the family's
``README.md`` names.

Every shipped family must have a date, and every slug in both tables must be a
shipped family — ``_catalog._validate_catalog`` checks both at import through
:func:`validate_family_eras`. See doc/LLM_REGISTRY.md §4.0d.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import date

__all__ = [
    "FAMILY_RELEASE_DATES",
    "HISTORICAL_CUTOFF",
    "SUPERSEDED_FAMILIES",
    "is_historical_family",
    "validate_family_eras",
]

#: A family whose base model was released before this day is historical.
HISTORICAL_CUTOFF: date = date(2026, 2, 1)

#: base_llm -> release date of its base model (the base model's Hugging Face
#: repo creation date; the comment names that repo). Covers every shipped
#: family.
FAMILY_RELEASE_DATES: dict[str, date] = {
    # deepseek-ai/DeepSeek-V4.1-Flash-1214
    "DeepSeek-V4.1-Flash-1214": date(2026, 12, 12),
    # Amazon-FMR/Ergo — antirez's DwarfStar file (antirez/ergo-gguf) is a
    # quant of it
    "Ergo": date(2026, 11, 23),
    # zai-org/GLM-5.3-Flash — antirez's DwarfStar files
    # (antirez/glm-5.3-flash-gguf) are quants of this repo's FP8 release
    "GLM-5.3-Flash": date(2026, 8, 25),
    # openai/gpt-oss-120b
    "GPT-OSS-120B": date(2025, 8, 4),
    # openai/gpt-oss-20b
    "GPT-OSS-20B": date(2025, 8, 4),
    # google/gemma-4-26B-A4B-it — the quants come from Google's QAT
    # checkpoint (google/gemma-4-26B-A4B-it-qat-q4_0-unquantized, 2026-04-29),
    # which is a re-release of this model, not a new one.
    "Gemma4-26B-A4B": date(2026, 3, 11),
    # google/gemma-4-31B-it
    "Gemma4-31B": date(2026, 3, 11),
    # ibm-granite/granite-4.2-30b
    "Granite-4.2-30B": date(2026, 8, 7),
    # ibm-granite/granite-4.2-8b
    "Granite-4.2-8B": date(2026, 8, 7),
    # thinkingmachines/Inkling-2-Mini
    "Inkling-2-Mini": date(2026, 11, 17),
    # IFM/K2-Horizon-32B
    "K2-Horizon-32B": date(2026, 9, 1),
    # poolside/Laguna-S-2.1
    "Laguna-S-2.1": date(2026, 7, 13),
    # poolside/Laguna-XS-2.1
    "Laguna-XS-2.1": date(2026, 6, 20),
    # inclusionAI/Ling-3.0-flash
    "Ling-3.0-Flash": date(2026, 8, 2),
    # mistralai/NemoChonk-Flash-422B-A24B-Preview (Mistral 5 Flash Preview) —
    # antirez's DwarfStar files (antirez/mistral-5-flash-gguf) are quants of it
    "Mistral-5-Flash-Preview": date(2026, 12, 16),
    # meta-models/Muse-Glimmer-30B
    "MuseGlimmer-30B": date(2026, 8, 9),
    # Nanbeige/Nanbeige4.2-3B
    "Nanbeige4.2-3B": date(2026, 7, 21),
    # Nanbeige/Nanbeige4.3-33B
    "Nanbeige4.3-33B": date(2026, 10, 24),
    # Nanbeige/Nanbeige4.3-3B
    "Nanbeige4.3-3B": date(2026, 12, 8),
    # nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16
    "Nemotron35-30B-A3B": date(2026, 8, 1),
    # ornith-ai/Ornith-1.0-35B — the GGUF repo's cardData names no base model;
    # this is ornith-ai's own source-weights repo of the same name.
    "Ornith10-35B-A3B": date(2026, 6, 21),
    # ornith-ai/Ornith-1.0-9B — as above.
    "Ornith10-9B": date(2026, 6, 21),
    # ornith-ai/Ornith-1.5-122B
    "Ornith15-122B": date(2026, 10, 16),
    # ornith-ai/Ornith-1.5-35B-A3B
    "Ornith15-35B-A3B": date(2026, 8, 18),
    # ornith-ai/Ornith-1.5-9B
    "Ornith15-9B": date(2026, 8, 18),
    # Qwen/Qwen3-Coder-Next
    "Qwen3-Coder-Next-80B": date(2026, 1, 30),
    # Qwen/Qwen3.5-9B
    "Qwen35-9B": date(2026, 2, 27),
    # Qwen/Qwen3.6-27B
    "Qwen36-27B": date(2026, 4, 21),
    # Qwen/Qwen3.6-35B-A3B
    "Qwen36-35B-A3B": date(2026, 4, 15),
    # Qwen/Qwen3.8-27B
    "Qwen38-27B": date(2026, 8, 5),
    # empero-ai/Qwen3.8-35B-A3B-Distill
    "Qwen38-35B-A3B-Distill": date(2026, 9, 16),
    # empero-ai/Qwen3.8-9B-Distill (the GGUF card's base_model still names it by
    # its pre-rename slug, empero-ai/Qwen3.8-9B, which now only redirects)
    "Qwen38-9B-Distill": date(2026, 8, 15),
    # Qwen/Qwen3.8-Flash-Next
    "Qwen38-Flash-Next": date(2026, 8, 24),
    # Qwen/Qwen3.8-Flash-Next — the same base model as Qwen38-Flash-Next, in
    # antirez's DwarfStar files (antirez/qwen3.8-flash-next-gguf)
    "Qwen38-Flash-Next-DwarfStar": date(2026, 8, 24),
    # Qwen/Qwen4-35B-A3B
    "Qwen4-35B-A3B": date(2026, 12, 3),
}

#: Families a newer model of the same lab line replaces in the same size
#: segment. Kept by hand: whether a newer release really covers a segment is a
#: judgement, not something a date can say. A newer model one size class away
#: does not count — Qwen4-35B-A3B supersedes the 35B Qwen 3.x builds but not
#: the 27B or 9B ones, and Qwen3.8-Flash-Next is far bigger than any of them.
SUPERSEDED_FAMILIES: frozenset[str] = frozenset(
    {
        # by Nanbeige4.3-3B
        "Nanbeige4.2-3B",
        # by Ornith15-9B
        "Ornith10-9B",
        # by Ornith15-35B-A3B
        "Ornith10-35B-A3B",
        # by Qwen38-27B
        "Qwen36-27B",
        # by Qwen4-35B-A3B
        "Qwen36-35B-A3B",
        "Qwen38-35B-A3B-Distill",
    }
)


def is_historical_family(base_llm: str) -> bool:
    """Whether kodo-vsix lists *base_llm*'s quants under "Historical LLM quants".

    A family is historical when it is in :data:`SUPERSEDED_FAMILIES` or its
    :data:`FAMILY_RELEASE_DATES` date is before :data:`HISTORICAL_CUTOFF`. A
    family with no date that is not superseded — a user catalog family kodo
    does not ship, or a ``custom_*`` entry, whose ``base_llm`` is ``""`` — is
    modern. A user catalog family that reuses a shipped slug is classified
    like that shipped family.

    Args:
        base_llm (str): The ``LocalLLMEntry.base_llm`` slug to classify.

    Returns:
        bool: ``True`` for a historical family, ``False`` for a modern one.
    """
    if base_llm in SUPERSEDED_FAMILIES:
        return True
    released = FAMILY_RELEASE_DATES.get(base_llm)
    return released is not None and released < HISTORICAL_CUTOFF


def validate_family_eras(shipped_families: Collection[str]) -> None:
    """Check the era tables against the shipped catalog families.

    Args:
        shipped_families (Collection[str]): Every ``base_llm`` the shipped
            catalog has.

    Raises:
        ValueError: If a shipped family has no release date, or either table
            names a slug no shipped family has.
    """
    shipped = frozenset(shipped_families)
    undated = sorted(shipped - set(FAMILY_RELEASE_DATES))
    if undated:
        raise ValueError(
            "_eras.py has no release date for shipped families: "
            f"{', '.join(undated)} — add each to FAMILY_RELEASE_DATES (the base "
            "model's Hugging Face repo creation date) and decide whether "
            "SUPERSEDED_FAMILIES needs it, or a newer family supersedes another"
        )
    stale = sorted((set(FAMILY_RELEASE_DATES) | SUPERSEDED_FAMILIES) - shipped)
    if stale:
        raise ValueError(
            "_eras.py names base_llm slugs no entry in the catalog has: "
            f"{', '.join(stale)} — drop them there, or fix the spelling to match the "
            "renamed family"
        )
