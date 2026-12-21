"""The knobs of a DwarfStar (``ds4``) entry, and its base launch args.

A ds4 entry launches ``ds4-server``, not llama-server, so none of the shared
llama.cpp knobs (:mod:`._knobs_shared`) applies: their flags (``--cache-type-k``,
``--temp``, ``--n-gpu-layers``…) don't exist there. A ds4 entry lists these
instead (doc/DS4_BACKEND.md §5). Sampling is not a launch knob for ds4 at all:
``ds4-server`` has no sampling flags; its defaults are temperature 1, top-p 1
and min-p 0.05, and a session's sampling overrides still reach it per request.

- Context (``--ctx``): one knob **per model family**, because the options and
  their costs depend on the model's KV cache and native length. DwarfStar
  allocates the whole context up front, and with SSD streaming the expert
  cache is sized from what is left.

  - :data:`DS4_CONTEXT_KNOB` — DeepSeek V4.1 (``ds4-context``; its id predates
    the per-family rule and is kept so stored selections survive).
  - :data:`DS4_CONTEXT_QWEN38_KNOB` — Qwen3.8-Flash-Next (``ds4-context-qwen38``).
  - :data:`DS4_CONTEXT_GLM53_KNOB` — GLM-5.3-Flash (``ds4-context-glm53``).
  - :data:`DS4_CONTEXT_MISTRAL5_KNOB` — Mistral 5 Flash Preview
    (``ds4-context-mistral5``).
  - :data:`DS4_CONTEXT_ERGO_KNOB` — Amazon Ergo (``ds4-context-ergo``).

- :data:`DS4_SSD_STREAMING_KNOB` — ``--ssd-streaming``. On: the dense weights
  stay resident and routed experts are read from the GGUF through an
  in-memory cache. Off: everything resident.
- :data:`DS4_EXPERT_CACHE_KNOB` — ``--ssd-streaming-cache-experts``. Automatic
  by default: DwarfStar sizes the cache from the model, the context and the
  machine's memory.
- :data:`DS4_MTP_KNOB` — ``--mtp --mtp-exact-sampling``: speculative decoding
  with the MTP layer built into the GGUF. Offered only by entries whose file
  has one, which is what their ``mtp_supported`` says.

The shared knobs (streaming, expert cache, MTP) are worded for every DwarfStar
model; model specifics go in each entry's ``mac_tip`` and its family README.

``DS4_BASE_ARGS`` are the flags every ds4 Default profile carries. kodo itself
adds ``--model``, ``--host``, ``--port`` and ``--chdir`` at launch (the last
because ``ds4-server`` compiles its Metal kernels from the source tree).
"""

from __future__ import annotations

from ._knobs import KnobKind, KnobOption, LlamaKnob

__all__ = [
    "DS4_BASE_ARGS",
    "DS4_CONTEXT_ERGO_KNOB",
    "DS4_CONTEXT_GLM53_KNOB",
    "DS4_CONTEXT_KNOB",
    "DS4_CONTEXT_MISTRAL5_KNOB",
    "DS4_CONTEXT_QWEN38_KNOB",
    "DS4_EXPERT_CACHE_KNOB",
    "DS4_KNOBS",
    "DS4_MTP_KNOB",
    "DS4_SSD_STREAMING_KNOB",
]

#: Flags every ds4 Default profile starts from. The context knob always sets
#: ``--ctx``; it is here too so a profile without the knob still has a floor.
DS4_BASE_ARGS: dict[str, str] = {"--ctx": "131072"}

#: DeepSeek V4.1's context knob. Its id has no family suffix because it was the
#: only ds4 context knob when it shipped; stored selections are keyed by it.
DS4_CONTEXT_KNOB = LlamaKnob(
    id="ds4-context",
    name="Context window",
    description=(
        "How many tokens DwarfStar allocates for the conversation. DeepSeek V4.1's compressed "
        "KV cache keeps even long contexts small: on a 128GB Mac the full 1M costs about 11GB "
        "of expert cache compared with 128K. With SSD streaming the expert cache gets whatever "
        "memory is left, so a smaller context leaves more experts in memory."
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
            name="384K",
            description=(
                "A very long session: 2.4GB of KV cache, and about 3GB less expert cache than "
                "128K on a 128GB Mac."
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

#: Qwen3.8-Flash-Next's context knob. Its native length is 262,144 tokens.
#: DwarfStar runs longer contexts only with static YaRN, which it reads from
#: the ``DS4_QWEN4_YARN_FACTOR`` environment variable (no flag), so the 512K
#: and 1M options set it through their ``env``: factor 2 and 4, the model
#: card's recipe, as the llama.cpp family's ``context-qwen4exp`` does with
#: ``--rope-scale``. Without the variable DwarfStar would allocate a longer
#: context but only warn that prompts past 256K need it.
#: The costs are DwarfStar's own startup plans on a 128GB Mac (2026-12-20 and
#: 2026-12-21, sparse stand-in files,
#: catalog/Qwen38-Flash-Next-DwarfStar/README.md): the graph reserve (KV cache
#: plus buffers at DwarfStar's default 8192-token prefill chunk) is 9.2GB at
#: 32K, 10.8GB at 64K, 13.9GB at 128K, 20.0GB at 256K, 32.4GB at 512K and
#: 57.0GB at 1M. The expert cache held every expert at every size but one: Q4
#: at 1M caches 15,668 of its 25,088 experts.
DS4_CONTEXT_QWEN38_KNOB = LlamaKnob(
    id="ds4-context-qwen38",
    name="Context window",
    description=(
        "How many tokens DwarfStar allocates for the conversation. Qwen3.8-Flash-Next keeps "
        "a real KV cache in only 13 of its 49 layers, but DwarfStar reserves the whole "
        "context and its buffers up front: about 9GB at 32K, 14GB at 128K, 20GB at 256K, "
        "32GB at 512K and 57GB at 1M. Past its native 256K the model needs YaRN, which "
        "costs some quality. On a 128GB Mac every option up to 512K still leaves room to "
        "cache every expert; on a smaller Mac a smaller context leaves more memory for the "
        "expert cache."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="32k",
            name="32K",
            description=(
                "About 9GB reserved, 4.6GB less than 128K. Short for an agent session that "
                "reads many files; worth it on a 64GB Mac where every GB goes to the expert cache."
            ),
            llama_args={"--ctx": "32768"},
        ),
        KnobOption(
            id="64k",
            name="64K",
            description="About 11GB reserved, 3GB less than 128K.",
            llama_args={"--ctx": "65536"},
        ),
        KnobOption(
            id="128k",
            name="128K (default)",
            description=(
                "A long agent session: about 14GB reserved (4.2GB of it KV cache). Measured to "
                "leave every expert cached on a 128GB Mac."
            ),
            llama_args={"--ctx": "131072"},
        ),
        KnobOption(
            id="256k",
            name="Native (256K)",
            description=(
                "The full length Qwen3.8-Flash-Next was trained at: about 20GB reserved "
                "(8.3GB of it KV cache), 6GB more than 128K."
            ),
            llama_args={"--ctx": "262144"},
        ),
        KnobOption(
            id="512k",
            name="512K (YaRN-extended)",
            description=(
                "Stretches the 256K training context to 512K tokens with YaRN (factor 2), the "
                "model card's recipe. YaRN applies to the whole session and costs some quality "
                "even on short prompts. About 32GB reserved (16.7GB of it KV cache); measured to "
                "leave every expert cached on a 128GB Mac, for Q2 and Q4."
            ),
            llama_args={"--ctx": "524288"},
            env={"DS4_QWEN4_YARN_FACTOR": "2"},
        ),
        KnobOption(
            id="1m",
            name="1M (YaRN-extended)",
            description=(
                "Stretches the 256K training context to 1M tokens with YaRN (factor 4), the "
                "model card's recipe. YaRN applies to the whole session and costs some quality "
                "even on short prompts, more than at 512K. About 57GB reserved (33.3GB of it KV "
                "cache). On a 128GB Mac Q2 still caches every expert, but Q4 caches only about "
                "62% of them, so Q4 reads experts from the SSD."
            ),
            llama_args={"--ctx": "1048576"},
            env={"DS4_QWEN4_YARN_FACTOR": "4"},
        ),
    ),
    default_option="128k",
)

#: GLM-5.3-Flash's context knob. Its native length is 1,048,576 tokens, the
#: most DwarfStar accepts for GLM. GLM 5.3 allocates a compact F16 DSA cache
#: for the whole context up front (the 11 DSA/indexer trunk layers, each 512
#: latent plus RoPE key values per token, plus the indexer pools), next to
#: about 3 GiB of fixed graph buffers; the KV figures are DwarfStar's own
#: startup plans on a 128GB Mac (2026-12-20, sparse stand-in files,
#: catalog/GLM-5.3-Flash/README.md). ds4 runs reasoning effort ``max`` as
#: ``high`` below 393,216 tokens on GLM, hence the 384K option.
DS4_CONTEXT_GLM53_KNOB = LlamaKnob(
    id="ds4-context-glm53",
    name="Context window",
    description=(
        "How many tokens DwarfStar allocates for the conversation. GLM-5.3-Flash's compact KV "
        "cache costs about 1.1GB per 100K tokens, on top of about 3GB of buffers, and "
        "DwarfStar reserves it all up front. With SSD streaming on a 128GB Mac the expert "
        "cache is the same at every size up to 384K. Reasoning effort Max needs at least "
        "384K; below that DwarfStar runs Max requests at High."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="32k",
            name="32K",
            description=(
                "0.4GB of KV cache. The size DwarfStar's own guide starts the Q2 file at; short "
                "for an agent session that reads many files."
            ),
            llama_args={"--ctx": "32768"},
        ),
        KnobOption(
            id="64k",
            name="64K",
            description="0.7GB of KV cache.",
            llama_args={"--ctx": "65536"},
        ),
        KnobOption(
            id="128k",
            name="128K (default)",
            description="A long agent session: 1.5GB of KV cache.",
            llama_args={"--ctx": "131072"},
        ),
        KnobOption(
            id="256k",
            name="256K",
            description="A very long session: 2.9GB of KV cache.",
            llama_args={"--ctx": "262144"},
        ),
        KnobOption(
            id="384k",
            name="384K (enables Max effort)",
            description=(
                "The smallest context at which DwarfStar honours reasoning effort Max on GLM "
                "(it needs 393,216 tokens): 4.4GB of KV cache."
            ),
            llama_args={"--ctx": "393216"},
        ),
        KnobOption(
            id="1m",
            name="Native (1M)",
            description=(
                "The full length GLM-5.3-Flash was trained at, and the most DwarfStar accepts: "
                "11.7GB of KV cache. With SSD streaming on a 128GB Mac that is 7GB less expert "
                "cache than 128K; fully resident, the Q2 file then needs about 105GB, too close "
                "to a 128GB Mac's limit."
            ),
            llama_args={"--ctx": "1048576"},
        ),
    ),
    default_option="128k",
)

#: Mistral 5 Flash Preview's context knob. Its native length is 1,048,576
#: tokens. Unlike the other DwarfStar models it keeps a plain f32 KV cache:
#: K and V for its 12 attention blocks plus the MTP layer, and the DSA indexer
#: keys, 33,280 bytes per token, all allocated up front. The figures are
#: DwarfStar's own startup plans on a 128GB Mac (2026-12-20, sparse stand-in
#: files, catalog/Mistral-5-Flash-Preview/README.md): the plan stays near
#: 93.7 GiB, so every GB of KV comes out of the expert cache. There is no
#: Max-effort threshold to offer: ds4 exempts Mistral 5 from it.
DS4_CONTEXT_MISTRAL5_KNOB = LlamaKnob(
    id="ds4-context-mistral5",
    name="Context window",
    description=(
        "How many tokens DwarfStar allocates for the conversation. Mistral 5 Flash keeps a "
        "full KV cache, about 3.1GB per 100K tokens, and DwarfStar reserves it all up front. "
        "With SSD streaming every GB of it comes out of the expert cache, so a longer context "
        "means more experts read from the SSD."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="32k",
            name="32K",
            description=(
                "1.1GB of KV cache, which leaves 3GB more for the expert cache than 128K on a "
                "128GB Mac. Short for an agent session that reads many files."
            ),
            llama_args={"--ctx": "32768"},
        ),
        KnobOption(
            id="64k",
            name="64K",
            description="2.1GB of KV cache, 2GB more expert cache than 128K.",
            llama_args={"--ctx": "65536"},
        ),
        KnobOption(
            id="128k",
            name="128K (default)",
            description=(
                "A long agent session: 4.1GB of KV cache. Measured on a 128GB Mac with the Q2_K "
                "file: 63GB of expert cache, about half of the experts."
            ),
            llama_args={"--ctx": "131072"},
        ),
        KnobOption(
            id="256k",
            name="256K",
            description=(
                "A very long session: 8.2GB of KV cache, 4GB less expert cache than 128K on a "
                "128GB Mac."
            ),
            llama_args={"--ctx": "262144"},
        ),
        KnobOption(
            id="512k",
            name="512K",
            description="16.3GB of KV cache, 12GB less expert cache than 128K on a 128GB Mac.",
            llama_args={"--ctx": "524288"},
        ),
        KnobOption(
            id="1m",
            name="Native (1M)",
            description=(
                "The model's full native length: 32.6GB of KV cache. On a 128GB Mac that cuts "
                "the expert cache from 63GB at 128K to 34GB, so far more experts come from the "
                "SSD."
            ),
            llama_args={"--ctx": "1048576"},
        ),
    ),
    default_option="128k",
)

#: Amazon Ergo's context knob. Its native length is 1,048,576 tokens, but
#: Ergo keeps a plain f32 KV cache: K and V of 8 heads of 128 for its 16
#: global-attention layers at every position (128 KiB per token), plus its 48
#: sliding-window layers at 2,560 positions (0.94 GiB), all allocated up front,
#: plus about 1.3 GiB of prefill scratch. The figures are DwarfStar's own
#: startup plans on a 128GB Mac (2026-12-20, ergo build ``c980180a044d``, a
#: sparse stand-in file, catalog/Ergo/README.md): the automatic expert cache
#: is a fifth of what is left after the 39.5 GiB of resident weights and the
#: context, so it shrinks as the context grows; 512K starts with 9 cached
#: expert pairs and 1M doesn't start, so neither is offered. The default is
#: 64K, not 128K: DwarfStar measured Ergo's prefill at 57-69 tokens a second
#: on an M5 Max, so 64K already takes about 20 minutes to fill
#: (doc/DS4_BACKEND.md D40).
DS4_CONTEXT_ERGO_KNOB = LlamaKnob(
    id="ds4-context-ergo",
    name="Context window",
    description=(
        "How many tokens DwarfStar allocates for the conversation. Amazon Ergo keeps a full KV "
        "cache, about 13GB per 100K tokens, and DwarfStar reserves it all up front and sizes "
        "its expert cache from what is left. Ergo reads a prompt at about 60 tokens a second "
        "on an M5 Max, so filling 64K tokens already takes about 20 minutes."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="32k",
            name="32K",
            description=(
                "4.9GB of KV cache and 12.0GB of expert cache on a 128GB Mac. Tight for an agent "
                "session that reads files."
            ),
            llama_args={"--ctx": "32768"},
        ),
        KnobOption(
            id="64k",
            name="64K (default)",
            description=(
                "8.9GB of KV cache. Measured on a 128GB Mac: 11.2GB of expert cache, within 7% of "
                "32K's."
            ),
            llama_args={"--ctx": "65536"},
        ),
        KnobOption(
            id="128k",
            name="128K",
            description=(
                "16.9GB of KV cache, and the expert cache falls to 9.6GB on a 128GB Mac. "
                "Filling it takes over half an hour."
            ),
            llama_args={"--ctx": "131072"},
        ),
        KnobOption(
            id="256k",
            name="256K",
            description=(
                "32.9GB of KV cache, which leaves 6.4GB of expert cache on a 128GB Mac, so many "
                "more experts come from the SSD. The longest context that keeps a working cache "
                "there."
            ),
            llama_args={"--ctx": "262144"},
        ),
    ),
    default_option="64k",
)

#: On by default. An entry whose file DwarfStar intends to run fully resident
#: on a 128GB Mac, where the measured streaming plan caches only part of its
#: experts, turns it off in its ``knob_defaults`` (the GLM-5.3-Flash Q2 file,
#: doc/DS4_BACKEND.md D34), so no option name says "(default)". A file that
#: needs a bigger Mac to run resident keeps streaming on, since that is the
#: only mode that starts on 128GB.
DS4_SSD_STREAMING_KNOB = LlamaKnob(
    id="ds4-ssd-streaming",
    name="SSD streaming",
    description=(
        "Whether DwarfStar keeps every weight in memory or streams the routed experts from the "
        "model file on the SSD. Streaming is what lets a model far larger than the machine's "
        "memory run at all: only the experts a token needs are read, through an in-memory "
        "cache of the most used ones. Keep the model on a fast internal SSD. On by default, "
        "except for a model file DwarfStar intends to run fully resident on a 128GB Mac."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="on",
            name="On",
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
                "Load every weight into memory. Fastest from the first token, but only possible "
                "when the machine's memory holds the whole model plus its context; the start "
                "fails otherwise."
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
        "it from the model, the context and the machine's memory, and caches every expert when "
        "they all fit; a fixed size helps when other programs need a predictable share. "
        "DwarfStar lowers a size that does not fit. Ignored when SSD streaming is off."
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
            description="A large cache, for a Mac with 128GB or more and little else running.",
            llama_args={"--ssd-streaming-cache-experts": "64GB"},
        ),
        KnobOption(
            id="80gb",
            name="80GB",
            description="The largest fixed size offered, for a Mac with 128GB or more.",
            llama_args={"--ssd-streaming-cache-experts": "80GB"},
        ),
    ),
    default_option="auto",
)

#: Speculative decoding with the MTP layer built into a DwarfStar GGUF. Only
#: entries whose file has one list it (``nextn_predict_layers`` > 0 in its
#: header), and their ``mtp_supported`` is true. ``--mtp-exact-sampling`` keeps
#: the sampled distribution exactly the model's: without it, DwarfStar accepts
#: a draft at non-zero temperature whenever it matches the greedy token
#: ("opportunistic"), which changes what is sampled; DwarfStar recommends the
#: flag for non-zero temperature (docs/SPECULATIVE_DECODING.md). On by default,
#: the maintainer's choice (doc/DS4_BACKEND.md D25).
DS4_MTP_KNOB = LlamaKnob(
    id="ds4-mtp",
    name="Speculative decoding (MTP)",
    description=(
        "Uses the Multi-Token Prediction layer built into this model's file to guess the next "
        "token ahead and verify it in the same pass. Generation gets faster on accepted "
        "guesses, and every guess is checked against the full model, so the output follows "
        "the same distribution either way. Nothing extra to download."
    ),
    kind=KnobKind.CHECKBOX,
    options=(
        KnobOption(
            id="off",
            name="Off",
            description=(
                "Plain one-token-at-a-time decoding. Pick this if generation is slower with MTP "
                "on, which can happen when few guesses are accepted and the MTP layer's experts "
                "come from the SSD."
            ),
        ),
        KnobOption(
            id="on",
            name="On (default)",
            description=(
                "Draft with the built-in MTP layer, with exact sampling. Fastest on predictable "
                "text such as code and tool-call arguments."
            ),
            llama_args={"--mtp": "", "--mtp-exact-sampling": ""},
        ),
    ),
    default_option="on",
)

#: Every ds4 knob, in display order. A ds4 entry may list only these.
DS4_KNOBS: tuple[LlamaKnob, ...] = (
    DS4_CONTEXT_KNOB,
    DS4_CONTEXT_QWEN38_KNOB,
    DS4_CONTEXT_GLM53_KNOB,
    DS4_CONTEXT_MISTRAL5_KNOB,
    DS4_CONTEXT_ERGO_KNOB,
    DS4_SSD_STREAMING_KNOB,
    DS4_EXPERT_CACHE_KNOB,
    DS4_MTP_KNOB,
)
