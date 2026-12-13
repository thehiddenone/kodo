"""Behavioral tests for the Nanbeige context-window caps.

Both Nanbeige 4.3 sizes are trained at 512K and Nanbeige4.2-3B at 256K, and
kodo's base ``--ctx-size 0`` would allocate all of it, so each family's private
knob caps the default launch at 128K. The 4.3 knobs offer 64K, 256K and the
native 512K besides; the 4.2 knob offers 64K and the native 256K. None needs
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

#: ``{knob_id: native context}``.
_NATIVE_BY_KNOB = {
    "context-nanbeige43-3b": 524_288,
    "context-nanbeige43-33b": 524_288,
    "context-nanbeige42-3b": 262_144,
}
_KNOB_IDS = tuple(_NATIVE_BY_KNOB)
#: ``(knob_id, option, expected context)`` for every non-default option.
_OTHER_OPTIONS = (
    ("context-nanbeige43-3b", "64k", 65_536),
    ("context-nanbeige43-3b", "256k", 262_144),
    ("context-nanbeige43-3b", "512k", 524_288),
    ("context-nanbeige43-33b", "64k", 65_536),
    ("context-nanbeige43-33b", "256k", 262_144),
    ("context-nanbeige43-33b", "512k", 524_288),
    ("context-nanbeige42-3b", "64k", 65_536),
    ("context-nanbeige42-3b", "256k", 262_144),
)


def _entries(kodo_dir: Path, knob_id: str) -> list[LocalLLMEntry]:
    knob = KNOBS_BY_ID[knob_id]
    entries = [e for e in get_local_registry(kodo_dir).values() if knob in e.knobs]
    assert entries, f"no shipped entry lists {knob_id!r}"
    return entries


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_entries_with_the_knob_record_its_native_context(tmp_path: Path, knob_id: str) -> None:
    for entry in _entries(tmp_path, knob_id):
        assert entry.context_window == _NATIVE_BY_KNOB[knob_id], entry.name


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_entries_default_to_128k(tmp_path: Path, knob_id: str) -> None:
    for entry in _entries(tmp_path, knob_id):
        args = resolve_default_profile_args(tmp_path, entry)
        assert resolve_context_window(entry, args) == 131_072, entry.name


def test_every_option_is_covered() -> None:
    """The option table above lists every non-default option, and nothing else."""
    listed = {(knob_id, option) for knob_id, option, _ in _OTHER_OPTIONS}
    offered = {
        (knob_id, option.id)
        for knob_id in _KNOB_IDS
        for option in KNOBS_BY_ID[knob_id].options
        if option.id != KNOBS_BY_ID[knob_id].default_option
    }
    assert listed == offered


@pytest.mark.parametrize(("knob_id", "option", "expected"), _OTHER_OPTIONS)
def test_other_options_pick_a_size_within_the_trained_length(
    tmp_path: Path, knob_id: str, option: str, expected: int
) -> None:
    for entry in _entries(tmp_path, knob_id):
        args = dict(entry.base_llama_args)
        args.update(knob_selection_args(entry.knobs, {knob_id: option}, entry.knob_defaults))
        assert resolve_context_window(entry, args) == expected, entry.name
        assert "--rope-scaling" not in args, entry.name
        assert "--override-kv" not in knob_selection_args(
            entry.knobs, {knob_id: option}, entry.knob_defaults
        ), entry.name


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_the_native_option_writes_no_args(knob_id: str) -> None:
    """The native option relies on the base ``--ctx-size 0``, the GGUF's trained length."""
    native = KNOBS_BY_ID[knob_id].options[-1]
    assert native.name == f"Native ({_NATIVE_BY_KNOB[knob_id] // 1024}K)"
    assert dict(native.llama_args) == {}


@pytest.mark.parametrize("knob_id", _KNOB_IDS)
def test_the_knob_is_not_a_yarn_extension(knob_id: str) -> None:
    """Every size is within the trained length, so no architecture override is involved."""
    assert knob_id not in context_knob_architectures()
