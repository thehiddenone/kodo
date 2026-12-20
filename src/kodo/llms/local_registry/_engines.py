"""The local inference engines a catalog entry can run on.

Every entry used to be a llama-server launch. Since 2026-12-19 an entry may
instead name DwarfStar (``ds4``, doc/DS4_BACKEND.md), a separate engine with its
own server binary, flags, model layout and knobs. The engine decides:

- the base launch args an entry starts from (:func:`engine_base_args`);
- which knobs it may list (:func:`engine_allows_knob`);
- whether kodo adds ``--parallel 1`` (llama.cpp only);
- which binary is launched and how readiness is probed
  (``kodo.llms.llamacpp``).
"""

from __future__ import annotations

from ._knobs import LlamaKnob
from ._knobs_ds4 import DS4_BASE_ARGS, DS4_KNOBS
from ._knobs_shared import BASE_LLAMA_ARGS

__all__ = [
    "ENGINE_DS4",
    "ENGINE_LLAMACPP",
    "LOCAL_ENGINES",
    "engine_allows_knob",
    "engine_base_args",
]

#: llama.cpp's llama-server — the default, and every entry before ds4.
ENGINE_LLAMACPP = "llamacpp"
#: DwarfStar's ds4-server.
ENGINE_DS4 = "ds4"
LOCAL_ENGINES: frozenset[str] = frozenset({ENGINE_LLAMACPP, ENGINE_DS4})

_DS4_KNOB_IDS = frozenset(knob.id for knob in DS4_KNOBS)


def engine_base_args(engine: str) -> dict[str, str]:
    """The launch args every Default profile of an *engine* entry starts from.

    Args:
        engine (str): One of :data:`LOCAL_ENGINES`.

    Returns:
        dict[str, str]: A fresh copy.

    Raises:
        ValueError: For an unknown engine.
    """
    if engine == ENGINE_LLAMACPP:
        return dict(BASE_LLAMA_ARGS)
    if engine == ENGINE_DS4:
        return dict(DS4_BASE_ARGS)
    raise ValueError(f"unknown local engine {engine!r}")


def engine_allows_knob(engine: str, knob: LlamaKnob) -> bool:
    """Whether an *engine* entry may offer *knob*: ds4 knobs on ds4 entries only.

    Args:
        engine (str): One of :data:`LOCAL_ENGINES`.
        knob (LlamaKnob): The knob.

    Returns:
        bool: ``True`` when the knob's flags exist on that engine's server.
    """
    return (knob.id in _DS4_KNOB_IDS) == (engine == ENGINE_DS4)
