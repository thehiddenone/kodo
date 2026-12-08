"""Qwen4-35B-A3B's private context-window knob (a choice of size, not an extension).

Qwen4-35B-A3B's GGUF records a native ``qwen4exp.context_length`` of
1048576, and kodo's base ``--ctx-size 0`` means "allocate the full trained
length" (since llama.cpp #19070 an explicit 0 also stops ``--fit`` from
shrinking it). Unlike K2-Horizon-32B (:mod:`._knobs_k2_horizon`), whose 512K
would reserve ~73GB of KV cache, the full 1M is affordable here: only the 10
Qwen Sparse Attention layers and the MTP layer keep a KV cache (2 KV heads x
256 dims each, plus the QSA indexer's 128-dim raw and pooled keys), and the 30
Gated DeltaNet layers hold a constant-size recurrent state instead. That is
about 15GB at 1M with the default q8_0 cache. So the maintainer chose the
native 1M as the default (2026-12-07), and this knob offers 512K and 256K for
machines that need the memory back.

It is a *private* knob rather than an option on
:data:`~._knobs_qwen.QWEN4EXP_CONTEXT_KNOB` because that one extends
Qwen3.8-Flash-Next's 262144-token native context with YaRN: its
``--yarn-orig-ctx 262144`` and ``--rope-scale`` would be wrong for a model
trained at 1M. No option here needs rope-scaling or an ``--override-kv``:
every size is within the trained length, which is also why the knob does not
appear in :func:`~._knobs_table.context_knob_architectures`. An explicit
non-zero ``--ctx-size`` is honored exactly by ``--fit``.

Catalog entries list it by id (``"context-qwen4"``) in their ``knobs`` array —
see :mod:`._knobs_table`.
"""

from __future__ import annotations

from ._knobs import KnobKind, KnobOption, LlamaKnob

__all__ = ["QWEN4_CONTEXT_KNOB"]

#: Qwen4-35B-A3B's context window: the native 1M by default, or 512K / 256K.
QWEN4_CONTEXT_KNOB = LlamaKnob(
    id="context-qwen4",
    name="Context window",
    description=(
        "How many tokens the model can hold at once. Qwen4 is trained for 1M, and only 11 of "
        "its 41 layers keep a KV cache, so even the full length is affordable: about 15GB of "
        "cache at 1M with the default q8_0 cache, 8GB at 512K and 4GB at 256K, on top of the "
        "weights. No size here needs rope-scaling."
    ),
    kind=KnobKind.DROPDOWN,
    options=(
        KnobOption(
            id="1m",
            name="Native (1M, default)",
            description=(
                "The full length the model was trained at, and the size the memory estimates on "
                "the model card are quoted at. No accuracy trade-off."
            ),
        ),
        KnobOption(
            id="512k",
            name="512K",
            description=(
                "Half the native length, within the trained range, so no accuracy trade-off. "
                "Saves about 8GB of KV cache at q8_0."
            ),
            llama_args={"--ctx-size": "524288"},
        ),
        KnobOption(
            id="256k",
            name="256K",
            description=(
                "A quarter of the native length — still a long agent session. Saves about 12GB "
                "of KV cache at q8_0, which is what lets the smaller quants fit a 32GB machine."
            ),
            llama_args={"--ctx-size": "262144"},
        ),
    ),
    default_option="1m",
)
