"""Inkling 2 Mini's private context-window knob (a cap, not an extension).

Inkling 2 Mini's GGUF records a native ``inkling2_loop.context_length`` of
1048576, and kodo's base ``--ctx-size 0`` means "allocate the full trained
length". Since llama.cpp #19070 an explicit ``--ctx-size 0`` also stops
``--fit`` from shrinking the context, so without this knob every launch would
reserve the 1M-token cache and the ~9GB compute buffer llama.cpp sizes for it.

The model is a looped MoE: of its 24 physical layers, the middle 12 (6..17)
run three times, and llama.cpp gives each pass its own KV slot
(``src/models/inkling2-loop.cpp``), so it caches 24 + 2 x 12 = 48 slots. Only
8 of those are full-attention (physical layers 5, 11, 17 and 23, plus 11 and
17 again on each extra pass); the other 40 are 1024-token sliding-window slots
whose cache doesn't grow with the context. Each full-attention slot holds
8 KV heads x (128 + 128) dims, so the cache is about 2.4GB at 128K with the
default q8_0 cache and 4.7GB at 256K.

The maintainer chose 256K as the default (2026-12-13), the length the
catalog's memory totals and tips for this family are quoted at, with 64K,
128K, 512K and the native 1M on offer. 256K stays within
``test_no_shipped_entry_launches_above_256k_by_default``'s ceiling, so no
exemption is needed. No option needs rope-scaling or an ``--override-kv``:
every size is within the trained length, which is also why the knob does not
appear in :func:`~._knobs_table.context_knob_architectures`. An explicit
non-zero ``--ctx-size`` is honored exactly by ``--fit``.

Catalog entries list it by id (``"context-inkling2"``) in their ``knobs``
array — see :mod:`._knobs_table`.
"""

from __future__ import annotations

from ._knobs import KnobKind, KnobOption, LlamaKnob

__all__ = ["INKLING2_CONTEXT_KNOB"]

#: Inkling 2 Mini's context window: 256K by default, from 64K up to its native 1M.
INKLING2_CONTEXT_KNOB = LlamaKnob(
    id="context-inkling2",
    name="Context window",
    description=(
        "How many tokens the model can hold at once. Inkling 2 Mini is trained for 1M, and only "
        "8 of the 48 KV slots its looped layers keep are full-attention (the rest are a fixed "
        "1024-token sliding window), so the cache stays small: about 2.4GB at 128K with the "
        "default q8_0 cache, 4.7GB at 256K, 9.3GB at 512K and 18GB at 1M, on top of the weights. "
        "llama.cpp's compute buffer grows with the context too. No size here needs rope-scaling."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="64k",
            name="64K",
            description=(
                "A quarter of the default. Shrinks the KV cache to about 1.3GB at q8_0, for "
                "machines where even 128K doesn't fit."
            ),
            llama_args={"--ctx-size": "65536"},
        ),
        KnobOption(
            id="128k",
            name="128K",
            description=(
                "Half the default — still a long agent session. Saves about 2.3GB of KV cache "
                "and about 1GB of compute buffer, which is what lets the smallest quants fit a "
                "16GB machine."
            ),
            llama_args={"--ctx-size": "131072"},
        ),
        KnobOption(
            id="256k",
            name="256K (default)",
            description=(
                "Enough for a very long agent session, and the size the memory estimates on the "
                "model card are quoted at. The right choice unless you genuinely need to hold "
                "more than this at once."
            ),
            llama_args={"--ctx-size": "262144"},
        ),
        KnobOption(
            id="512k",
            name="512K",
            description=(
                "Twice the default, within the model's trained length, so no accuracy "
                "trade-off. The KV cache doubles to about 9.3GB at q8_0, and the compute buffer "
                "grows by about 2GB."
            ),
            llama_args={"--ctx-size": "524288"},
        ),
        KnobOption(
            id="1m",
            name="Native (1M)",
            description=(
                "The full length the model was trained at. About 18GB of KV cache at q8_0 plus a "
                "~9GB compute buffer, so this needs roughly 20GB more memory than the default."
            ),
        ),
    ),
    default_option="256k",
)
