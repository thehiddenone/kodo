"""Thinking-tier families: base_llm -> which reasoning-tiering mechanism (if
any) that model's GGUF supports. See doc/LLM_REGISTRY.md and
doc/LOCAL_INFERENCE.md for the llama.cpp mechanism each one rides on.

The DwarfStar (``ds4``) families all ride one mechanism, the request's
top-level ``reasoning_effort``, but each model renders the levels differently,
so each has its own tiers. They are rows of :data:`DS4_THINKING_FAMILIES`
(:class:`Ds4ThinkingFamily`) rather than code branches: adding a DwarfStar
model's family is one row (doc/DS4_BACKEND.md §6).
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "DS4_ERGO_REASONING_FAMILY",
    "DS4_GLM_REASONING_EFFORT_FAMILY",
    "DS4_MISTRAL5_REASONING_EFFORT_FAMILY",
    "DS4_QWEN38_REASONING_EFFORT_FAMILY",
    "DS4_REASONING_EFFORT_FAMILY",
    "DS4_THINKING_FAMILIES",
    "DS4_THINKING_OFF_TIER",
    "Ds4ThinkingFamily",
    "GPT_OSS_REASONING_EFFORT_FAMILY",
    "INKLING_REASONING_EFFORT_FAMILY",
    "MUSE_GLIMMER_REASONING_STRENGTH_FAMILY",
    "QWEN4EXP_REASONING_EFFORT_FAMILY",
    "QWEN4_REASONING_EFFORT_FAMILY",
    "QWEN4_THINKING_OFF_TIER",
    "QWEN_REASONING_BUDGET_FAMILY",
    "QWEN_TIER_TOKEN_BUDGETS",
    "REASONING_BUDGET_MESSAGE",
    "UNLIMITED_THINKING_TIER",
    "RESERVED_REASONING_CAP_ARGS",
    "ds4_thinking_family",
    "local_thinking_default_tier",
    "local_thinking_family",
    "local_thinking_tiers",
]

#: base_llm values launched with an explicit ``--reasoning-budget -1`` CLI
#: flag (see :func:`kodo.llms.llamacpp.ensure_llama_running`), which makes the
#: per-request ``thinking_budget_tokens`` override effective. All support a
#: shared 6-tier scale (Minimal..Unlimited); Qwen35-9B additionally needs
#: ``chat_template_kwargs.enable_thinking=true`` per request since its chat
#: template has thinking off by default (the other members think by default).
QWEN_REASONING_BUDGET_FAMILY: frozenset[str] = frozenset(
    {
        "Qwen38-27B",
        "Qwen36-27B",
        "Qwen36-35B-A3B",
        "Qwen35-9B",
        "Gemma4-26B-A4B",
        "Gemma4-31B",
        "Ornith15-122B",
        "Ornith15-35B-A3B",
        "Ornith15-9B",
        "Ornith10-35B-A3B",
        "Ornith10-9B",
        "Laguna-S-2.1",
        "Laguna-XS-2.1",
        "Nanbeige4.2-3B",
        "Nanbeige4.3-3B",
        "Nanbeige4.3-33B",
        "Nemotron35-30B-A3B",
        "Ling-3.0-Flash",
        "Granite-4.2-30B",
        "Granite-4.2-8B",
        "Qwen38-9B-Distill",
        "Qwen38-35B-A3B-Distill",
    }
)

#: base_llm values that take a per-request nested
#: ``chat_template_kwargs.reasoning_effort`` ("low"|"medium"|"high"); no
#: launch-time CLI flags needed — the model's own default is "medium".
GPT_OSS_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"GPT-OSS-120B", "GPT-OSS-20B"})

#: base_llm values that take a per-request nested
#: ``chat_template_kwargs.reasoning_effort`` of ``"low"|"medium"|"xhigh"`` —
#: the same *mechanism* as :data:`GPT_OSS_REASONING_EFFORT_FAMILY` but a
#: different *vocabulary*, which is why it is a family of its own rather than
#: a second member of that one. Qwen3.8-Flash-Next's chat template raises a
#: Jinja exception on any value outside those three (there is no ``"high"``),
#: so the two tier lists can never be merged; its own default is ``xhigh``.
#: No launch-time CLI flags: like GPT-OSS, the tiering is purely a per-request
#: template argument, so ``--reasoning-budget`` plays no part.
QWEN4EXP_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"Qwen38-Flash-Next"})

#: base_llm values that take a per-request nested
#: ``chat_template_kwargs.reasoning_effort`` of ``"low"|"high"|"xhigh"``, plus
#: an ``"off"`` tier. The same ``qwen4exp`` architecture as
#: :data:`QWEN4EXP_REASONING_EFFORT_FAMILY` but a different chat template and
#: vocabulary: Qwen4-35B-A3B's template accepts ``xhigh``/``high``/``low``/
#: ``off`` and raises on anything else, including Qwen3.8-Flash-Next's
#: ``medium``, so the two can never share a tier list. Its own default is
#: ``high``. ``"off"`` is not sent as ``reasoning_effort`` alone: llama-server
#: always passes ``enable_thinking=true`` to the template, which then rejects
#: ``off`` as a conflict (HTTP 500, ggml-org/llama.cpp#33743), so
#: ``_build_thinking_extra_body`` adds ``enable_thinking: false`` for that
#: tier. No launch-time CLI flags.
QWEN4_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"Qwen4-35B-A3B"})

#: base_llm values that take a per-request nested
#: ``chat_template_kwargs.reasoning_effort`` of ``"low"|"medium"|"high"|"max"``.
#: The same field name as the other reasoning-*effort* families but its own
#: vocabulary and default: Inkling 2 Mini's template maps ``none``/``minimal``/
#: ``low``/``medium``/``high``/``xhigh``/``max`` onto a number (0.0 .. 0.99,
#: rendered as a "Thinking effort level" system line) and raises on any other
#: string. kodo offers four of them: ``none``/``minimal`` are left out because
#: the card says the minimum doesn't fully disable reasoning, and ``xhigh`` is
#: left out because it renders the same 0.99 as ``max``, which llama.cpp's
#: capability probe keeps as the canonical name. GPT-OSS's ladder lacks the
#: 0.99 level and defaults to ``medium``; this template's own default is
#: ``high`` (0.9). The template never reads ``enable_thinking``, so there is no
#: ``off`` special case. Not the budget family: ``--reasoning-budget`` re-arms
#: on each of the several thinking blocks this model emits
#: (ggml-org/llama.cpp#32836). No launch-time CLI flags.
INKLING_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"Inkling-2-Mini"})

#: base_llm values that take a per-request nested
#: ``chat_template_kwargs.reasoning_strength`` of
#: ``"low"|"medium"|"high"|"xhigh"``. The same per-request template-argument
#: mechanism as the two reasoning-*effort* families, but under a different
#: field *name*: Muse Glimmer's embedded chat template reads
#: ``reasoning_strength`` (and renders it as the ``Reasoning strength: <value>.``
#: system-prompt line its model card documents), and llama.cpp does not map the
#: OpenAI-style ``reasoning_effort`` onto it. The four-tier vocabulary also
#: matches neither effort family. No launch-time CLI flags; the template's own
#: default is ``high``.
MUSE_GLIMMER_REASONING_STRENGTH_FAMILY: frozenset[str] = frozenset({"MuseGlimmer-30B"})

#: base_llm values of DeepSeek V4.1 served by DwarfStar's ``ds4-server``
#: (doc/DS4_BACKEND.md), which take the reasoning level as the request's own top-level
#: ``reasoning_effort`` field — not ``chat_template_kwargs``: ds4 renders its
#: prompts itself, with no Jinja template. DeepSeek V4.1 thinks with a
#: "Reasoning Effort: N (range 1-100)" system line; ds4-server maps ``low`` to
#: 50, ``high`` to 75 (the model's default) and ``max`` to 100, and runs
#: ``max`` as ``high`` unless the server's context is at least 393,216 tokens
#: (the context knob's 384K option). ``"off"`` is sent as ``"none"``, which
#: ds4 treats as thinking disabled. ``medium`` is left out: ds4's V4.1 prompt
#: renders no effort line for it, so it would differ from ``high`` only by
#: omission. Sends no ``max_tokens``: DeepSeek asks for at least 256K of output
#: room, and ds4-server bounds a request by its context anyway.
DS4_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"DeepSeek-V4.1-Flash-1214"})

#: base_llm values of Qwen3.8-Flash-Next served by DwarfStar. The same wire as
#: :data:`DS4_REASONING_EFFORT_FAMILY` (top-level ``reasoning_effort``, no
#: ``max_tokens``), but Qwen3.8's own three-level ladder: ds4 renders ``low``
#: as "Reasoning effort is set to low…", ``medium`` as no effort line (the
#: model's medium), ``high``/``xhigh``/``max`` all as "…set to xhigh…", and
#: ``none`` as an empty think block. So kodo offers ``off``, ``low``,
#: ``medium`` and ``xhigh`` (the model's default) and nothing that would only
#: repeat another tier. Not :data:`QWEN4EXP_REASONING_EFFORT_FAMILY` (the
#: llama.cpp Qwen3.8 family): that one rides ``chat_template_kwargs``, caps
#: ``max_tokens`` and has no ``off``. Not ``qwen4_reasoning_effort``: its
#: ``off`` is a value ds4-server rejects with HTTP 400.
DS4_QWEN38_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"Qwen38-Flash-Next-DwarfStar"})

#: base_llm values of GLM-5.3-Flash served by DwarfStar. The same wire as
#: :data:`DS4_REASONING_EFFORT_FAMILY`, but ds4 renders GLM's effort line with
#: only two levels (``ds4_glm_reasoning_effort_text``): ``low``, ``medium`` and
#: ``high`` all as "Reasoning Effort: High", ``max`` as "Reasoning Effort:
#: Max", and ``none`` as an empty think block. So kodo offers ``off``,
#: ``high`` (ds4-server's own default) and ``max``; a ``low`` tier would be
#: ``high`` under another name. ds4 runs ``max`` as ``high`` when ``--ctx`` is
#: below 393,216 on GLM (``ds4_think_mode_for_context``), so the family's
#: context knob offers 384K. The model's card defaults to ``max``; kodo starts
#: at ``high`` because its default context is 128K, where ``max`` would only
#: be ``high`` anyway. Never sent as a number: ``"1"``-``"100"`` render as Max
#: and skip that context check.
DS4_GLM_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"GLM-5.3-Flash"})

#: base_llm values of Mistral 5 Flash Preview served by DwarfStar. The same
#: wire as :data:`DS4_REASONING_EFFORT_FAMILY`, and the same four tiers, but
#: its own row so kodo-vsix can describe what the model does: ds4 writes
#: Mistral's Tekken ``[MODEL_SETTINGS]`` block itself
#: (``ds4_mistral5_settings``), ``{"reasoning_effort": "low"}`` for ``low``,
#: ``"max"`` for ``max`` and ``"high"`` for every other enabled level
#: (``medium`` too, so it isn't offered), then ends the prompt with
#: ``[THINK]``. ``none`` writes neither, which only omits the request: the
#: model can still decide to reason (DwarfStar's docs/MODELS.md). Default
#: ``high``, the card's ("Low / High / Max (default: High)") and ds4-server's.
#: ``max`` has no context threshold on Mistral 5 (``ds4_think_mode_for_context``
#: exempts it). Never sent as a number.
DS4_MISTRAL5_REASONING_EFFORT_FAMILY: frozenset[str] = frozenset({"Mistral-5-Flash-Preview"})

#: base_llm values of Amazon Ergo served by DwarfStar's ``ergo`` build. The
#: same wire as :data:`DS4_REASONING_EFFORT_FAMILY`, but Ergo has no effort
#: levels: ds4 writes no effort text for it (``render_ergo_chat``) and only
#: ends the prompt with ``<ctrl1>`` (reasoning) or ``<ctrl1><ctrl2>`` (an
#: empty reasoning block), so every enabled level renders the same prompt.
#: kodo offers ``off`` (sent as ``"none"``) and ``on`` (sent as ``"high"``,
#: ds4-server's own default), default ``on``: Amazon's card says Ergo "always
#: reasons" at a fixed effort. Never sent as a number.
DS4_ERGO_REASONING_FAMILY: frozenset[str] = frozenset({"Ergo"})

#: The Qwen family's top tier, and the only one with no budget at all: it sends
#: ``thinking_budget_tokens: -1`` and no ``max_tokens``, so llama-server
#: generates until the model ends its thinking itself or the slot's context is
#: full (doc/LOCAL_INFERENCE.md §2a). Every other tier is a finite cap.
UNLIMITED_THINKING_TIER = "unlimited"

_QWEN_TIERS: tuple[str, ...] = (
    "minimal",
    "low",
    "medium",
    "high",
    "huge",
    UNLIMITED_THINKING_TIER,
)
_GPT_OSS_TIERS: tuple[str, ...] = ("low", "medium", "high")
_QWEN4EXP_TIERS: tuple[str, ...] = ("low", "medium", "xhigh")

#: The :data:`QWEN4_REASONING_EFFORT_FAMILY` tier that disables thinking — the
#: only tier in any local family that does.
QWEN4_THINKING_OFF_TIER = "off"
_QWEN4_TIERS: tuple[str, ...] = (QWEN4_THINKING_OFF_TIER, "low", "high", "xhigh")
_MUSE_GLIMMER_TIERS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
_INKLING_TIERS: tuple[str, ...] = ("low", "medium", "high", "max")

#: The tier that disables thinking in every DwarfStar family; it goes on the
#: wire as ``"none"``.
DS4_THINKING_OFF_TIER = "off"


@dataclass(frozen=True)
class Ds4ThinkingFamily:
    """One DwarfStar thinking family: its members, tiers, default and wire values.

    ds4-server renders its prompts itself (no Jinja template) and reads the
    level from the request's top-level ``reasoning_effort``. Its parser
    accepts ``none``, ``minimal``, ``low``, ``medium``, ``high``, ``xhigh`` and
    ``max``, plus the integer strings ``"0"`` to ``"100"``
    (``ds4_think_mode_parse_level``), for every model, and answers anything
    else with HTTP 400. Each model renders the names its own way, so a
    family's tiers are the levels that render differently for its model.

    Attributes:
        name: The family id served in ``thinking_families`` (kodo-vsix keys
            its tier names and descriptions by it).
        members: The catalog ``base_llm`` slugs in the family.
        tiers: Tier slugs, lowest intensity first.
        default_tier: The tier a session starts at: the model's own default.
        wire_values: The ``reasoning_effort`` value each tier sends, in the
            order of *tiers*.

    Raises:
        ValueError: If the tiers repeat, *wire_values* doesn't match them one
            to one, or *default_tier* isn't one of them.
    """

    name: str
    members: frozenset[str]
    tiers: tuple[str, ...]
    default_tier: str
    wire_values: tuple[str, ...]

    def __post_init__(self) -> None:
        """Refuse a row whose tiers, wire values and default don't fit together."""
        if len(set(self.tiers)) != len(self.tiers):
            raise ValueError(f"{self.name}: repeated tiers {self.tiers}")
        if len(self.wire_values) != len(self.tiers):
            raise ValueError(f"{self.name}: one wire value per tier, got {self.wire_values}")
        if self.default_tier not in self.tiers:
            raise ValueError(f"{self.name}: default {self.default_tier!r} is not a tier")

    def wire_value(self, tier: str) -> str:
        """The ``reasoning_effort`` value *tier* sends.

        Args:
            tier (str): One of :attr:`tiers`.

        Returns:
            str: What ds4-server receives.

        Raises:
            ValueError: If *tier* is not one of :attr:`tiers`.
        """
        return self.wire_values[self.tiers.index(tier)]


#: Every DwarfStar thinking family. A family is one row; a base_llm belongs to
#: at most one row (and to no other thinking family).
DS4_THINKING_FAMILIES: tuple[Ds4ThinkingFamily, ...] = (
    # DeepSeek V4.1: low 50, high 75 (default), max 100 (needs --ctx >= 393216).
    Ds4ThinkingFamily(
        name="ds4_reasoning_effort",
        members=DS4_REASONING_EFFORT_FAMILY,
        tiers=(DS4_THINKING_OFF_TIER, "low", "high", "max"),
        default_tier="high",
        wire_values=("none", "low", "high", "max"),
    ),
    # Qwen3.8-Flash-Next: low, medium, xhigh (the model's default).
    Ds4ThinkingFamily(
        name="ds4_qwen38_reasoning_effort",
        members=DS4_QWEN38_REASONING_EFFORT_FAMILY,
        tiers=(DS4_THINKING_OFF_TIER, "low", "medium", "xhigh"),
        default_tier="xhigh",
        wire_values=("none", "low", "medium", "xhigh"),
    ),
    # GLM-5.3-Flash: high (ds4's default) and max (needs --ctx >= 393216).
    Ds4ThinkingFamily(
        name="ds4_glm_reasoning_effort",
        members=DS4_GLM_REASONING_EFFORT_FAMILY,
        tiers=(DS4_THINKING_OFF_TIER, "high", "max"),
        default_tier="high",
        wire_values=("none", "high", "max"),
    ),
    # Mistral 5 Flash Preview: low, high (default), max; no context threshold.
    Ds4ThinkingFamily(
        name="ds4_mistral5_reasoning_effort",
        members=DS4_MISTRAL5_REASONING_EFFORT_FAMILY,
        tiers=(DS4_THINKING_OFF_TIER, "low", "high", "max"),
        default_tier="high",
        wire_values=("none", "low", "high", "max"),
    ),
    # Amazon Ergo: reasoning on (default) or off; no effort levels.
    Ds4ThinkingFamily(
        name="ds4_ergo_reasoning",
        members=DS4_ERGO_REASONING_FAMILY,
        tiers=(DS4_THINKING_OFF_TIER, "on"),
        default_tier="on",
        wire_values=("none", "high"),
    ),
)

_DS4_FAMILIES_BY_NAME: dict[str, Ds4ThinkingFamily] = {f.name: f for f in DS4_THINKING_FAMILIES}

#: Per-base_llm token budget for each finite Qwen-family tier — every tier but
#: :data:`UNLIMITED_THINKING_TIER`, which has no budget and is deliberately
#: absent here. ``_llama.py`` sizes each request's ``max_tokens`` as the
#: budget plus headroom, so a capped tier always leaves room for
#: ``--reasoning-budget-message`` and the answer after it (see doc/
#: LOCAL_INFERENCE.md §2a). Best-effort starting point, not sourced from an
#: official per-model spec — see doc/LLM_REGISTRY.md for the rationale behind
#: each family's scale (e.g. the Ornith 35B-A3B builds' RL-trained thinking efficiency vs.
#: Qwen35-9B's smaller/weaker-model verbosity). Expect these to be retuned
#: after real usage.
QWEN_TIER_TOKEN_BUDGETS: dict[str, dict[str, int]] = {
    "Qwen38-27B": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Qwen36-27B": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Qwen36-35B-A3B": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Qwen35-9B": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Gemma4-26B-A4B": {
        "minimal": 1024,
        "low": 2048,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Gemma4-31B": {
        "minimal": 1024,
        "low": 2048,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Ornith15-122B": {
        "minimal": 256,
        "low": 768,
        "medium": 1536,
        "high": 3072,
        "huge": 6144,
    },
    "Ornith15-35B-A3B": {
        "minimal": 256,
        "low": 768,
        "medium": 1536,
        "high": 3072,
        "huge": 6144,
    },
    "Ornith15-9B": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Ornith10-35B-A3B": {
        "minimal": 256,
        "low": 768,
        "medium": 1536,
        "high": 3072,
        "huge": 6144,
    },
    "Ornith10-9B": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Laguna-S-2.1": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Laguna-XS-2.1": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Nanbeige4.2-3B": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Nanbeige4.3-3B": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Nanbeige4.3-33B": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Nemotron35-30B-A3B": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Ling-3.0-Flash": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Granite-4.2-30B": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
    "Granite-4.2-8B": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Qwen38-9B-Distill": {
        "minimal": 2048,
        "low": 4096,
        "medium": 8192,
        "high": 16384,
        "huge": 32768,
    },
    "Qwen38-35B-A3B-Distill": {
        "minimal": 512,
        "low": 1536,
        "medium": 4096,
        "high": 8192,
        "huge": 16384,
    },
}

_QWEN_DEFAULT_TIER = "high"
_GPT_OSS_DEFAULT_TIER = "medium"
#: Qwen3.8-Flash-Next's chat template defaults ``reasoning_effort`` to
#: ``xhigh`` when the field is absent, so kodo starts where the model does.
_QWEN4EXP_DEFAULT_TIER = "xhigh"
#: Qwen4-35B-A3B's chat template defaults ``reasoning_effort`` to ``high``
#: when the field is absent, so kodo starts where the model does.
_QWEN4_DEFAULT_TIER = "high"
#: Muse Glimmer's chat template defaults ``reasoning_strength`` to ``high``
#: when the field is absent, so kodo starts where the model does.
_MUSE_GLIMMER_DEFAULT_TIER = "high"
#: Inkling 2 Mini's chat template defaults ``reasoning_effort`` to 0.9 (its
#: ``high``) when the field is absent, so kodo starts where the model does.
_INKLING_DEFAULT_TIER = "high"

#: Injected before the end-of-thinking tag whenever a finite Qwen-family
#: budget is exhausted (``--reasoning-budget-message``).
REASONING_BUDGET_MESSAGE = (
    "I've reached the limit of my thinking budget, so I'll stop reasoning here "
    "and give the best answer I can based on what I've worked out so far."
)

#: CLI flags kodo manages automatically per session for the Qwen
#: reasoning-budget family (``ensure_llama_running``,
#: ``kodo/llms/llamacpp/_manager.py``) — no profile may set these itself.
#: They are part of :data:`~kodo.llms.local_registry.RESERVED_LLAMA_ARGS`, so
#: any occurrence in profile-supplied ``llama_args`` is dropped before the
#: profile is persisted (:func:`~kodo.llms.local_registry.strip_reserved_llama_args`),
#: and the correct values are force-assigned again at launch time regardless,
#: in case a profile saved before this existed still carries them.
RESERVED_REASONING_CAP_ARGS: tuple[str, ...] = (
    "--reasoning-budget",
    "--reasoning-budget-message",
)


def ds4_thinking_family(family: str | None) -> Ds4ThinkingFamily | None:
    """The DwarfStar family row named *family*, if it is one.

    Args:
        family (str | None): A family id, as :func:`local_thinking_family`
            returns it.

    Returns:
        Ds4ThinkingFamily | None: The row, or ``None`` for any other family.
    """
    return _DS4_FAMILIES_BY_NAME.get(family) if family is not None else None


def local_thinking_family(base_llm: str) -> str | None:
    """Which reasoning-tiering mechanism *base_llm* uses, if any.

    Args:
        base_llm (str): The ``LocalLLMEntry.base_llm`` slug to look up.

    Returns:
        str | None: ``"qwen_reasoning_budget"``,
        ``"gpt_oss_reasoning_effort"``, ``"qwen4exp_reasoning_effort"``,
        ``"qwen4_reasoning_effort"``, ``"inkling_reasoning_effort"``,
        ``"muse_glimmer_reasoning_strength"``, the name of a
        :data:`DS4_THINKING_FAMILIES` row (``"ds4_reasoning_effort"``,
        ``"ds4_qwen38_reasoning_effort"``, ``"ds4_glm_reasoning_effort"``,
        ``"ds4_mistral5_reasoning_effort"``, ``"ds4_ergo_reasoning"``…),
        or ``None`` (includes every ``custom_*`` entry, whose ``base_llm`` is
        always ``""``).
    """
    if base_llm in QWEN_REASONING_BUDGET_FAMILY:
        return "qwen_reasoning_budget"
    if base_llm in GPT_OSS_REASONING_EFFORT_FAMILY:
        return "gpt_oss_reasoning_effort"
    if base_llm in QWEN4EXP_REASONING_EFFORT_FAMILY:
        return "qwen4exp_reasoning_effort"
    if base_llm in QWEN4_REASONING_EFFORT_FAMILY:
        return "qwen4_reasoning_effort"
    if base_llm in INKLING_REASONING_EFFORT_FAMILY:
        return "inkling_reasoning_effort"
    if base_llm in MUSE_GLIMMER_REASONING_STRENGTH_FAMILY:
        return "muse_glimmer_reasoning_strength"
    for ds4_family in DS4_THINKING_FAMILIES:
        if base_llm in ds4_family.members:
            return ds4_family.name
    return None


def local_thinking_tiers(base_llm: str) -> tuple[str, ...]:
    """The ordered tier slugs *base_llm* supports, or ``()`` if none.

    Args:
        base_llm (str): The ``LocalLLMEntry.base_llm`` slug to look up.

    Returns:
        tuple[str, ...]: Ordered tier slugs, lowest intensity first.
    """
    family = local_thinking_family(base_llm)
    if family == "qwen_reasoning_budget":
        return _QWEN_TIERS
    if family == "gpt_oss_reasoning_effort":
        return _GPT_OSS_TIERS
    if family == "qwen4exp_reasoning_effort":
        return _QWEN4EXP_TIERS
    if family == "qwen4_reasoning_effort":
        return _QWEN4_TIERS
    if family == "inkling_reasoning_effort":
        return _INKLING_TIERS
    if family == "muse_glimmer_reasoning_strength":
        return _MUSE_GLIMMER_TIERS
    ds4_family = ds4_thinking_family(family)
    if ds4_family is not None:
        return ds4_family.tiers
    return ()


def local_thinking_default_tier(base_llm: str) -> str:
    """The default tier slug for *base_llm*'s thinking family.

    Args:
        base_llm (str): The ``LocalLLMEntry.base_llm`` slug to look up.

    Returns:
        str: ``"high"`` for the Qwen reasoning-budget family, ``"medium"``
        for GPT-OSS, ``"xhigh"`` for Qwen3.8-Flash-Next, ``"high"`` for
        Qwen4-35B-A3B, Inkling 2 Mini and Muse Glimmer, a DwarfStar family's
        own :attr:`Ds4ThinkingFamily.default_tier`, or ``""`` if *base_llm*
        has no thinking family.
    """
    family = local_thinking_family(base_llm)
    if family == "gpt_oss_reasoning_effort":
        return _GPT_OSS_DEFAULT_TIER
    if family == "qwen4exp_reasoning_effort":
        return _QWEN4EXP_DEFAULT_TIER
    if family == "qwen4_reasoning_effort":
        return _QWEN4_DEFAULT_TIER
    if family == "inkling_reasoning_effort":
        return _INKLING_DEFAULT_TIER
    if family == "muse_glimmer_reasoning_strength":
        return _MUSE_GLIMMER_DEFAULT_TIER
    ds4_family = ds4_thinking_family(family)
    if ds4_family is not None:
        return ds4_family.default_tier
    if family == "qwen_reasoning_budget":
        return _QWEN_DEFAULT_TIER
    return ""
