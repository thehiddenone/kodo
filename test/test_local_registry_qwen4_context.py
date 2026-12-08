"""Behavioral tests for Qwen4-35B-A3B's context-window knob.

Qwen4-35B-A3B is trained at 1M tokens, so ``context-qwen4`` chooses a size
within that range rather than extending past it with YaRN the way the other
Qwen context knobs do: the native 1M is the default, and 512K / 256K give
memory back.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kodo.llms.local_registry import (
    KNOBS_BY_ID,
    LocalLLMEntry,
    context_knob_architectures,
    get_local_registry,
    knob_selection_args,
    resolve_context_window,
    resolve_default_profile_args,
)

_KNOB_ID = "context-qwen4"
_NATIVE = 1_048_576


def _qwen4_entries(kodo_dir: Path) -> list[LocalLLMEntry]:
    knob = KNOBS_BY_ID[_KNOB_ID]
    entries = [e for e in get_local_registry(kodo_dir).values() if knob in e.knobs]
    assert entries, f"no shipped entry lists {_KNOB_ID!r}"
    return entries


def test_entries_with_the_knob_are_trained_at_1m(tmp_path: Path) -> None:
    for entry in _qwen4_entries(tmp_path):
        assert entry.context_window == _NATIVE, entry.name


def test_entries_launch_at_the_native_1m_by_default(tmp_path: Path) -> None:
    for entry in _qwen4_entries(tmp_path):
        args = resolve_default_profile_args(tmp_path, entry)
        assert resolve_context_window(entry, args) == _NATIVE, entry.name


@pytest.mark.parametrize(("option", "expected"), [("512k", 524_288), ("256k", 262_144)])
def test_smaller_options_shrink_the_context_without_rope_scaling(
    tmp_path: Path, option: str, expected: int
) -> None:
    for entry in _qwen4_entries(tmp_path):
        args = dict(entry.base_llama_args)
        args.update(knob_selection_args(entry.knobs, {_KNOB_ID: option}, entry.knob_defaults))
        assert resolve_context_window(entry, args) == expected, entry.name
        assert "--rope-scaling" not in args, entry.name
        assert "--override-kv" not in args, entry.name


def test_the_knob_is_not_a_yarn_extension() -> None:
    """Every size is within the trained length, so no architecture override is involved."""
    assert _KNOB_ID not in context_knob_architectures()
