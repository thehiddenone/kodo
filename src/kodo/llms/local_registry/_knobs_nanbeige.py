"""Nanbeige's private context-window knobs (caps, not extensions).

Both Nanbeige 4.3 sizes record a native context of 524288 in their GGUF
(``nanbeige.context_length`` for the looped 3B, ``llama.context_length`` for
the 33B), and Nanbeige4.2-3B records 262144. kodo's base ``--ctx-size 0``
means "allocate the full trained length". Since llama.cpp #19070 an explicit
``--ctx-size 0`` also stops ``--fit`` from shrinking the context, so without
these knobs every launch would reserve a 512K (4.2: 256K) KV cache. All three
models keep a full GQA cache (8 KV heads x 128 + 128 dims) on every layer:

- the 3Bs (4.2 and 4.3 share the architecture and dimensions) run their 22
  physical layers twice (``nanbeige.num_loops = 2``), and llama.cpp gives each
  loop its own KV slot (``src/models/nanbeige.cpp``), so they cache 44 layers:
  about 12.5GB at 128K with the default q8_0 cache;
- the 33B is a plain 52-layer ``llama``: about 15GB at 128K at q8_0.

So each family has its own knob, defaulting to 128K (maintainer's choice,
2026-12-13), the length the catalog's memory totals and tips are quoted at.
The 4.3 knobs offer 64K, 256K and the native 512K besides; the 4.2 knob offers
64K and its native 256K. The two 4.3 knobs are separate only because their
descriptions quote different cache sizes, and the 4.2 knob because its native
length (and so its option list) differs. No option needs rope-scaling or an
``--override-kv``: every size is within the trained length, which is also why
none of these knobs appears in
:func:`~._knobs_table.context_knob_architectures`. Writing no
``--override-kv`` also matters for Nanbeige4.2-3B, whose catalog entries put
a tokenizer ``--override-kv`` in their ``base_llama_args``: a knob writing
that flag would replace it. An explicit non-zero ``--ctx-size`` is honored
exactly by ``--fit``.

Catalog entries list them by id (``"context-nanbeige43-3b"``,
``"context-nanbeige43-33b"``, ``"context-nanbeige42-3b"``) in their ``knobs``
array — see :mod:`._knobs_table`.
"""

from __future__ import annotations

from ._knobs import KnobKind, KnobOption, LlamaKnob

__all__ = [
    "NANBEIGE42_3B_CONTEXT_KNOB",
    "NANBEIGE43_3B_CONTEXT_KNOB",
    "NANBEIGE43_33B_CONTEXT_KNOB",
]


#: Why 64K is offered on the 4.3 cards: their llama.cpp examples run ``-c 65536``.
_REASON_64K_43 = "the size Nanbeige's own llama.cpp examples use"

#: Why 64K is offered on the 4.2 card: its llama.cpp example sets no ``-c``, but
#: 65,536 is the max new tokens it recommends for agentic and tool-use tasks.
_REASON_64K_42 = "the max new tokens the card recommends for agentic and tool-use tasks"


def _option_64k(kv_64k: str, reason: str) -> KnobOption:
    return KnobOption(
        id="64k",
        name="64K",
        description=(
            f"Half the default, and {reason}. Halves "
            f"the KV cache to about {kv_64k}GB at q8_0, for machines where "
            "128K doesn't fit."
        ),
        llama_args={"--ctx-size": "65536"},
    )


_OPTION_128K = KnobOption(
    id="128k",
    name="128K (default)",
    description=(
        "Enough for a long agent session, and the size the memory estimates on the "
        "model card are quoted at. The right choice unless you genuinely need to hold "
        "more than this at once."
    ),
    llama_args={"--ctx-size": "131072"},
)


def _context_knob(knob_id: str, description: str, kv_gb: tuple[str, str, str]) -> LlamaKnob:
    """Build a 4.3 family's knob; *kv_gb* is its q8_0 KV size at 64K, 256K and 512K."""
    kv_64k, kv_256k, kv_512k = kv_gb
    return LlamaKnob(
        id=knob_id,
        name="Context window",
        description=description,
        kind=KnobKind.DROPDOWN,
        options=(
            _option_64k(kv_64k, _REASON_64K_43),
            _OPTION_128K,
            KnobOption(
                id="256k",
                name="256K",
                description=(
                    "Twice the default, within the model's trained length, so no accuracy "
                    f"trade-off. The KV cache doubles to about {kv_256k}GB at q8_0."
                ),
                llama_args={"--ctx-size": "262144"},
            ),
            KnobOption(
                id="512k",
                name="Native (512K)",
                description=(
                    "The full length the model was trained at. The KV cache alone is about "
                    f"{kv_512k}GB at q8_0 (twice that at f16), so this is only "
                    "practical on a machine with a very large memory pool."
                ),
            ),
        ),
        default_option="128k",
    )


#: Nanbeige4.3-3B's context window: 128K by default, from 64K up to its native 512K.
NANBEIGE43_3B_CONTEXT_KNOB = _context_knob(
    "context-nanbeige43-3b",
    (
        "How many tokens the model can hold at once. Nanbeige 4.3 3B is trained for 512K, but it "
        "runs its 22 layers twice and each pass keeps its own full-attention KV cache, so the "
        "context size dominates memory use: about 12.5GB at 128K with the default q8_0 cache, "
        "25GB at 256K and 50GB at 512K, several times the weights. No size here needs rope-scaling."
    ),
    ("6", "25", "50"),
)

#: Nanbeige4.3-33B's context window: 128K by default, from 64K up to its native 512K.
NANBEIGE43_33B_CONTEXT_KNOB = _context_knob(
    "context-nanbeige43-33b",
    (
        "How many tokens the model can hold at once. Nanbeige 4.3 33B is trained for 512K, but "
        "every one of its 52 layers keeps a full-attention KV cache, so the context size weighs "
        "heavily on memory: about 15GB at 128K with the default q8_0 cache, 30GB at 256K and 59GB "
        "at 512K, on top of the weights. No size here needs rope-scaling."
    ),
    ("7", "30", "59"),
)

#: Nanbeige4.2-3B's context window: 128K by default, or 64K, or its native 256K.
NANBEIGE42_3B_CONTEXT_KNOB = LlamaKnob(
    id="context-nanbeige42-3b",
    name="Context window",
    description=(
        "How many tokens the model can hold at once. Nanbeige 4.2 3B is trained for 256K, but it "
        "runs its 22 layers twice and each pass keeps its own full-attention KV cache, so the "
        "context size dominates memory use: about 12.5GB at 128K with the default q8_0 cache and "
        "25GB at 256K, several times the weights. No size here needs rope-scaling."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        _option_64k("6", _REASON_64K_42),
        _OPTION_128K,
        KnobOption(
            id="256k",
            name="Native (256K)",
            description=(
                "The full length the model was trained at, twice the default. The KV cache alone "
                "is about 25GB at q8_0 (twice that at f16), so this needs a large memory pool."
            ),
        ),
    ),
    default_option="128k",
)
