"""Hand-written Bedrock tables: facts neither AWS's APIs nor its model cards give mechanically.

The generated ``model_table.json`` (:mod:`._generate_table`) holds every fact
AWS documents in a parseable form: context window, output ceiling, Converse
and tool support, prompt-cache limits, inference-profile ids, regional
availability and Price List names. What stays here needs a human reading of
AWS's prose:

* :data:`REASONING` — how each model's reasoning is controlled *through
  Converse*. AWS describes it per model in free text and often only for the
  Responses / Chat Completions APIs; a model is listed here only when AWS
  names the Converse field. Every other model gets no reasoning field at all,
  because Bedrock rejects ``additionalModelRequestFields`` a model does not
  define (a ``ValidationException``, not a no-op).
* :data:`PRICE_LIST_NAMES` — Price List display names the generator's name
  matching cannot pair with a model card on its own.
* :data:`TIER_PREFERENCES` — the default model of each effort tier (Kōdo
  policy, doc/CLOUD_CATALOG.md D2 applied to Bedrock).

Every table carries a ``# source:`` comment naming where its rows come from.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "ADAPTIVE",
    "BUDGET",
    "EFFORT_FIELD",
    "NOVA_REASONING_CONFIG",
    "PRICE_LIST_NAMES",
    "REASONING",
    "TIER_PREFERENCES",
    "THINKING_TIERS",
    "BedrockReasoning",
]

#: Converse shape ``thinking: {"type": "adaptive"}`` + ``output_config.effort``
#: in ``additionalModelRequestFields``.
ADAPTIVE = "adaptive"
#: Converse shape ``thinking: {"type": "enabled", "budget_tokens": N}`` in
#: ``additionalModelRequestFields`` (Kōdo maps each tier to a budget).
BUDGET = "budget"
#: Converse shape ``reasoningConfig: {"type": "enabled", "maxReasoningEffort": tier}``
#: in ``additionalModelRequestFields`` (Amazon Nova 2).
NOVA_REASONING_CONFIG = "nova_reasoning_config"
#: Converse shape ``reasoning_effort: tier`` in ``additionalModelRequestFields``.
EFFORT_FIELD = "reasoning_effort"

#: The ``bedrock_effort`` session vocabulary, lowest first — every model's
#: accepted tiers below are a subset of it.
THINKING_TIERS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class BedrockReasoning:
    """How one model's reasoning is set through Converse.

    Attributes:
        mechanism: :data:`ADAPTIVE`, :data:`BUDGET`,
            :data:`NOVA_REASONING_CONFIG` or :data:`EFFORT_FIELD`.
        tiers: The effort values the model accepts, in :data:`THINKING_TIERS`
            order; a budget model accepts the whole vocabulary (Kōdo maps
            each to a budget).
        default: The model's own default effort, ``""`` when AWS states none.
        replays_signed_reasoning: Whether a signed reasoning block from an
            earlier turn is sent back. AWS requires it for Claude ("You must
            include the signature and all previous messages in subsequent
            Converse requests"); for other models AWS says nothing or says
            the opposite (Kimi K3), so nothing is replayed to them.
    """

    mechanism: str
    tiers: tuple[str, ...]
    default: str
    replays_signed_reasoning: bool = False


def _claude_adaptive(default: str, tiers: tuple[str, ...] = THINKING_TIERS) -> BedrockReasoning:
    return BedrockReasoning(ADAPTIVE, tiers, default, replays_signed_reasoning=True)


_CLAUDE_BUDGET = BedrockReasoning(BUDGET, THINKING_TIERS, "", replays_signed_reasoning=True)

#: Base model id → its Converse reasoning control. Claude rows: the card's
#: Reasoning bullet ("adaptive thinking is always on …; effort level
#: configurable — low, medium, high, xhigh, max; default: medium") and the
#: adaptive-thinking page's per-model table, where Opus 4.6 and Sonnet 4.6 are
#: missing from the ``xhigh`` list. The 4.5-and-earlier Claude rows use budget
#: thinking ("manual extended thinking with ``budget_tokens``"). Nova 2 Lite:
#: "enable with ``reasoningConfig``; effort configurable: low, medium, high".
#: GLM 5.3/5.4: "Converse API — ``reasoning_effort`` in
#: ``additionalModelRequestFields``". Models AWS describes a control for only
#: on other APIs (OpenAI GPT-5.6/6.x and gpt-oss, xAI Grok, NVIDIA Nemotron,
#: Moonshot Kimi K3 — "Converse accepts ``reasoning_effort`` … but doesn't
#: validate it") or for none (DeepSeek-R1, Qwen3, Magistral, Kimi K2 Thinking,
#: Ergo) are absent on purpose.
# source: each model's card, https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-<slug>.md,
#   https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-adaptive-thinking.md,
#   https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-extended-thinking.md,
#   https://docs.aws.amazon.com/nova/latest/nova2-userguide/ (Nova 2 extended thinking), 2026-12-15
REASONING: dict[str, BedrockReasoning] = {
    "anthropic.claude-fable-5-2": _claude_adaptive("high"),
    "anthropic.claude-mythos-5-2": _claude_adaptive("high"),
    "anthropic.claude-fable-5-1": _claude_adaptive("high"),
    "anthropic.claude-mythos-5-1": _claude_adaptive("high"),
    "anthropic.claude-fable-5": _claude_adaptive("high"),
    "anthropic.claude-opus-5-5": _claude_adaptive("medium"),
    "anthropic.claude-sonnet-5-5": _claude_adaptive("high"),
    "anthropic.claude-haiku-5-5": _claude_adaptive("medium"),
    "anthropic.claude-opus-5": _claude_adaptive("high"),
    "anthropic.claude-sonnet-5": _claude_adaptive("high"),
    "anthropic.claude-opus-4-8": _claude_adaptive("high"),
    "anthropic.claude-opus-4-7": _claude_adaptive("high"),
    "anthropic.claude-opus-4-6-v1": _claude_adaptive("high", ("low", "medium", "high", "max")),
    "anthropic.claude-sonnet-4-6": _claude_adaptive("high", ("low", "medium", "high", "max")),
    "anthropic.claude-opus-4-5-20251101-v1:0": _CLAUDE_BUDGET,
    "anthropic.claude-sonnet-4-5-20250929-v1:0": _CLAUDE_BUDGET,
    "anthropic.claude-sonnet-4-20250514-v1:0": _CLAUDE_BUDGET,
    "anthropic.claude-haiku-4-5-20251001-v1:0": _CLAUDE_BUDGET,
    "anthropic.claude-opus-4-1-20250805-v1:0": _CLAUDE_BUDGET,
    "amazon.nova-2-lite-v1:0": BedrockReasoning(
        NOVA_REASONING_CONFIG, ("low", "medium", "high"), ""
    ),
    "zai.glm-5.3": BedrockReasoning(EFFORT_FIELD, THINKING_TIERS, "max"),
    "zai.glm-5.4": BedrockReasoning(EFFORT_FIELD, ("low", "high", "max"), "max"),
}

#: Base model id → extra Price List ``model`` names that price it, for the
#: names the generator's normalised matching (``_generate_table``) does not
#: pair with the model card's title by itself.
# source: the Price List bulk files' ``model`` attribute
#   (https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/current/index.json,
#   .../AmazonBedrockFoundationModels/current/index.json) against each model
#   card's title, 2026-12-15
PRICE_LIST_NAMES: dict[str, tuple[str, ...]] = {
    "deepseek.r1-v1:0": ("R1",),
    "google.gemma-3-12b-it": ("Gemma 3 12B",),
    "google.gemma-3-27b-it": ("Gemma 3 27B",),
    "google.gemma-3-4b-it": ("Gemma 3 4B",),
    "mistral.devstral-2-123b": ("Devstral",),
    "mistral.magistral-small-2509": ("Magistral Small 1.2",),
    "mistral.ministral-3-3b-instruct": ("Ministral 3B 3.0",),
    "mistral.ministral-3-8b-instruct": ("Ministral 8B 3.0",),
    "mistral.pixtral-large-2502-v1:0": ("Pixtral Large 25.02",),
    "mistral.voxtral-mini-3b-2507": ("Voxtral Mini 1.0",),
    "mistral.voxtral-small-24b-2507": ("Voxtral Small 1.0",),
    "nvidia.nemotron-nano-12b-v2": ("NVIDIA Nemotron Nano 2 VL",),
    "nvidia.nemotron-nano-9b-v2": ("NVIDIA Nemotron Nano 2",),
    "nvidia.nemotron-super-3-120b": ("NVIDIA Nemotron 3 Super 120B A12B",),
    # The Price List's servicename for these two reads "OpenAI Daybreak Red:
    # GPT-5.6 Cyber (Amazon Bedrock Edition)" and "OpenAI Daybreak Blue:
    # GPT-5.6 Sol (Amazon Bedrock Edition)".
    "openai.gpt-5.6-cyber": ("OpenAI GPT-Daybreak-Red-5.6-Sol",),
    "openai.gpt-daybreak-blue-5.6-sol": ("OpenAI GPT-Daybreak-5.6-Sol",),
    "writer.palmyra-vision-7b": ("Writer Palmyra Vision 7B",),
}

#: Default model of each effort tier, most preferred first (doc/CLOUD_CATALOG.md
#: D2): the first base model the region's catalog lists wins, called through
#: its global profile when the region has one, else its geographic profile,
#: else its bare id. The tier-to-line mapping mirrors the direct Anthropic
#: vendor's (Haiku for low, Sonnet for medium, Opus for high, Fable for max).
# source: Kōdo policy (kodo.llms.anthropic._catalog_table.TIER_PREFERENCES), 2026-12-15
TIER_PREFERENCES: dict[str, tuple[str, ...]] = {
    "low": (
        "anthropic.claude-haiku-5-5",
        "anthropic.claude-haiku-4-5-20251001-v1:0",
        "amazon.nova-2-lite-v1:0",
    ),
    "medium": (
        "anthropic.claude-sonnet-5-5",
        "anthropic.claude-sonnet-5",
        "anthropic.claude-sonnet-4-6",
    ),
    "high": (
        "anthropic.claude-opus-5-5",
        "anthropic.claude-opus-5",
        "anthropic.claude-opus-4-8",
        "anthropic.claude-opus-4-7",
        "anthropic.claude-sonnet-5-5",
    ),
    "max": (
        "anthropic.claude-fable-5-2",
        "anthropic.claude-fable-5-1",
        "anthropic.claude-fable-5",
        "anthropic.claude-opus-5-5",
        "anthropic.claude-opus-5",
    ),
}
