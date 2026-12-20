"""The knobs of a DwarfStar (``ds4``) entry, and its base launch args.

A ds4 entry launches ``ds4-server``, not llama-server, so none of the shared
llama.cpp knobs (:mod:`._knobs_shared`) applies: their flags (``--cache-type-k``,
``--temp``, ``--n-gpu-layers``…) don't exist there. A ds4 entry lists these
instead (doc/DS4_BACKEND.md §5). Sampling is not a launch knob for ds4 at all:
``ds4-server`` has no sampling flags; its defaults (temperature 1, top-p 1,
min-p 0.05) are DeepSeek's recommendation, and a session's sampling overrides
still reach it per request.

- :data:`DS4_CONTEXT_KNOB` — ``--ctx``. DwarfStar allocates the whole context
  up front, and DeepSeek V4.1's compressed KV cache keeps that small, but the
  SSD-streaming expert cache is sized from what is left, so a smaller context
  means more experts held in memory and fewer SSD reads.
- :data:`DS4_SSD_STREAMING_KNOB` — ``--ssd-streaming``. On: the dense weights
  stay resident and routed experts are read from the GGUF through an
  in-memory cache. Off: everything resident (a 512GB Mac for the Q4 build).
- :data:`DS4_EXPERT_CACHE_KNOB` — ``--ssd-streaming-cache-experts``. Automatic
  by default: DwarfStar sizes the cache from the model, the context and live
  memory.

``DS4_BASE_ARGS`` are the flags every ds4 Default profile carries. kodo itself
adds ``--model``, ``--host``, ``--port`` and ``--chdir`` at launch (the last
because ``ds4-server`` compiles its Metal kernels from the source tree).
"""

from __future__ import annotations

from ._knobs import KnobKind, KnobOption, LlamaKnob

__all__ = [
    "DS4_BASE_ARGS",
    "DS4_CONTEXT_KNOB",
    "DS4_EXPERT_CACHE_KNOB",
    "DS4_KNOBS",
    "DS4_SSD_STREAMING_KNOB",
]

#: Flags every ds4 Default profile starts from. The context knob always sets
#: ``--ctx``; it is here too so a profile without the knob still has a floor.
DS4_BASE_ARGS: dict[str, str] = {"--ctx": "131072"}

DS4_CONTEXT_KNOB = LlamaKnob(
    id="ds4-context",
    name="Context window",
    description=(
        "How many tokens DwarfStar allocates for the conversation. DeepSeek V4.1's compressed "
        "KV cache keeps even long contexts small: on a 128GB Mac the full 1M costs about 11GB "
        "of expert cache compared with 128K. With SSD streaming the expert cache gets whatever "
        "memory is left, so a smaller context leaves more experts in memory. Reasoning effort "
        "Max needs at least 384K; below that DwarfStar runs Max requests at High."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="32k",
            name="32K",
            description=(
                "The size DwarfStar's own guide starts a 128GB Mac at. Leaves about 1GB more for "
                "the expert cache than 128K; short for an agent session that reads many files."
            ),
            llama_args={"--ctx": "32768"},
        ),
        KnobOption(
            id="64k",
            name="64K",
            description=(
                "Half the default. On a 128GB Mac it leaves the expert cache exactly as large as "
                "128K does, so it only helps on smaller machines."
            ),
            llama_args={"--ctx": "65536"},
        ),
        KnobOption(
            id="128k",
            name="128K (default)",
            description=(
                "A long agent session. Measured on a 128GB Mac: 0.8GB of KV cache and the same "
                "62GB expert cache as 64K."
            ),
            llama_args={"--ctx": "131072"},
        ),
        KnobOption(
            id="256k",
            name="256K",
            description=(
                "A very long session: 1.6GB of KV cache, and about 2GB less expert cache than "
                "128K on a 128GB Mac."
            ),
            llama_args={"--ctx": "262144"},
        ),
        KnobOption(
            id="384k",
            name="384K (enables Max effort)",
            description=(
                "The smallest context at which DwarfStar honours reasoning effort Max (it needs "
                "393,216 tokens). About 3GB less expert cache than 128K on a 128GB Mac."
            ),
            llama_args={"--ctx": "393216"},
        ),
        KnobOption(
            id="1m",
            name="Native (1M)",
            description=(
                "The full length DeepSeek V4.1 was trained at: 6.3GB of KV cache and larger "
                "buffers, about 11GB less expert cache than 128K on a 128GB Mac."
            ),
            llama_args={"--ctx": "1048576"},
        ),
    ),
    default_option="128k",
)

DS4_SSD_STREAMING_KNOB = LlamaKnob(
    id="ds4-ssd-streaming",
    name="SSD streaming",
    description=(
        "Whether DwarfStar keeps every weight in memory or streams the routed experts from the "
        "model file on the SSD. Streaming is what lets a model far larger than the machine's "
        "memory run at all: only the experts a token needs are read, through an in-memory "
        "cache of the most used ones. Keep the model on a fast internal SSD."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="on",
            name="On (default)",
            description=(
                "Dense weights resident, routed experts streamed from the SSD through a cache. "
                "Required unless the whole model fits in memory."
            ),
            llama_args={"--ssd-streaming": ""},
        ),
        KnobOption(
            id="off",
            name="Off (fully resident)",
            description=(
                "Load every weight into memory. Fastest, but only possible when the machine's "
                "memory holds the whole model plus its context; the start fails otherwise."
            ),
        ),
    ),
    default_option="on",
)

DS4_EXPERT_CACHE_KNOB = LlamaKnob(
    id="ds4-expert-cache",
    name="Expert cache",
    description=(
        "How much memory SSD streaming keeps for routed experts. Automatic lets DwarfStar size "
        "it from the model, the context and the memory that is free when it starts; a fixed "
        "size helps when other programs need a predictable share. DwarfStar lowers a size that "
        "does not fit. Ignored when SSD streaming is off."
    ),
    kind=KnobKind.DROPDOWN,
    advanced=True,
    options=(
        KnobOption(
            id="auto",
            name="Automatic (default)",
            description="DwarfStar picks the size when it starts.",
        ),
        KnobOption(
            id="32gb",
            name="32GB",
            description="A small cache: more SSD reads, more memory left for everything else.",
            llama_args={"--ssd-streaming-cache-experts": "32GB"},
        ),
        KnobOption(
            id="48gb",
            name="48GB",
            description="A medium cache.",
            llama_args={"--ssd-streaming-cache-experts": "48GB"},
        ),
        KnobOption(
            id="64gb",
            name="64GB",
            description="A large cache for a 128GB Mac with little else running.",
            llama_args={"--ssd-streaming-cache-experts": "64GB"},
        ),
        KnobOption(
            id="80gb",
            name="80GB",
            description="The largest cache worth trying on a 128GB Mac.",
            llama_args={"--ssd-streaming-cache-experts": "80GB"},
        ),
    ),
    default_option="auto",
)

#: Every ds4 knob, in display order. A ds4 entry may list only these.
DS4_KNOBS: tuple[LlamaKnob, ...] = (
    DS4_CONTEXT_KNOB,
    DS4_SSD_STREAMING_KNOB,
    DS4_EXPERT_CACHE_KNOB,
)
