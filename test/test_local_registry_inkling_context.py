"""Behavioral tests for Inkling 2 Mini's context-window cap.

Inkling 2 Mini is trained at 1M tokens, and kodo's base ``--ctx-size 0`` would
allocate all of it, so ``context-inkling2`` caps the default launch at 256K
and offers 64K, 128K, 512K and the native 1M, all without rope-scaling.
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

_KNOB_ID = "context-inkling2"
_NATIVE = 1_048_576
_DEFAULT = 262_144


def _inkling_entries(kodo_dir: Path) -> list[LocalLLMEntry]:
    knob = KNOBS_BY_ID[_KNOB_ID]
    entries = [e for e in get_local_registry(kodo_dir).values() if knob in e.knobs]
    assert entries, f"no shipped entry lists {_KNOB_ID!r}"
    return entries


def test_entries_with_the_knob_are_trained_at_1m(tmp_path: Path) -> None:
    for entry in _inkling_entries(tmp_path):
        assert entry.context_window == _NATIVE, entry.name


def test_entries_default_to_256k(tmp_path: Path) -> None:
    for entry in _inkling_entries(tmp_path):
        args = resolve_default_profile_args(tmp_path, entry)
        assert resolve_context_window(entry, args) == _DEFAULT, entry.name


@pytest.mark.parametrize(
    ("option", "expected"),
    [("64k", 65_536), ("128k", 131_072), ("256k", _DEFAULT), ("512k", 524_288), ("1m", _NATIVE)],
)
def test_every_option_picks_a_size_within_the_trained_length(
    tmp_path: Path, option: str, expected: int
) -> None:
    for entry in _inkling_entries(tmp_path):
        args = dict(entry.base_llama_args)
        args.update(knob_selection_args(entry.knobs, {_KNOB_ID: option}, entry.knob_defaults))
        assert resolve_context_window(entry, args) == expected, entry.name
        assert "--rope-scaling" not in args, entry.name
        assert "--override-kv" not in args, entry.name


def test_the_knob_is_not_a_yarn_extension() -> None:
    """Every size is within the trained length, so no architecture override is involved."""
    assert _KNOB_ID not in context_knob_architectures()
