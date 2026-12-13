"""Behavioral tests for the Nanbeige 4.3 context-window caps.

Both Nanbeige 4.3 sizes are trained at 512K, and kodo's base ``--ctx-size 0``
would allocate all of it, so each family's private knob caps the default
launch at 128K and offers 64K, 256K and the native 512K, all without
rope-scaling.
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

_KNOB_IDS = ("context-nanbeige43-3b", "context-nanbeige43-33b")
_NATIVE = 524_288


def _entries(kodo_dir: Path, knob_id: str) -> list[LocalLLMEntry]:
    knob = KNOBS_BY_ID[knob_id]
    entries = [e for e in get_local_registry(kodo_dir).values() if knob in e.knobs]
    assert entries, f"no shipped entry lists {knob_id!r}"
    return entries


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_entries_with_the_knob_are_trained_at_512k(tmp_path: Path, knob_id: str) -> None:
    for entry in _entries(tmp_path, knob_id):
        assert entry.context_window == _NATIVE, entry.name


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_entries_default_to_128k(tmp_path: Path, knob_id: str) -> None:
    for entry in _entries(tmp_path, knob_id):
        args = resolve_default_profile_args(tmp_path, entry)
        assert resolve_context_window(entry, args) == 131_072, entry.name


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
@pytest.mark.parametrize(
    ("option", "expected"), [("64k", 65_536), ("256k", 262_144), ("512k", _NATIVE)]
)
def test_other_options_pick_a_size_within_the_trained_length(
    tmp_path: Path, knob_id: str, option: str, expected: int
) -> None:
    for entry in _entries(tmp_path, knob_id):
        args = dict(entry.base_llama_args)
        args.update(knob_selection_args(entry.knobs, {knob_id: option}, entry.knob_defaults))
        assert resolve_context_window(entry, args) == expected, entry.name
        assert "--rope-scaling" not in args, entry.name
        assert "--override-kv" not in args, entry.name


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_the_knob_is_not_a_yarn_extension(knob_id: str) -> None:
    """Every size is within the trained length, so no architecture override is involved."""
    assert knob_id not in context_knob_architectures()
