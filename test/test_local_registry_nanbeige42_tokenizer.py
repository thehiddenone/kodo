"""Behavioral tests for Nanbeige4.2-3B's tokenizer metadata override.

bartowski's Nanbeige4.2-3B GGUFs predate llama.cpp writing
``tokenizer.ggml.metaspace.prepend_scheme``, so without it every chat prompt
gets a stray space after each special token. Every entry of the family supplies
the key through its ``base_llama_args``, and no knob the entries offer may
replace that ``--override-kv``: launch args are a flag-to-value map, and a knob
writing the same flag would win.
"""

from __future__ import annotations

from pathlib import Path

from kodo.llms.local_registry import (
    LaunchChoice,
    LocalLLMEntry,
    get_local_registry,
    resolve_default_profile_args,
)

_FAMILY = "Nanbeige4.2-3B"
_OVERRIDE_FLAG = "--override-kv"
_OVERRIDE_VALUE = "tokenizer.ggml.metaspace.prepend_scheme=str:first"


def _entries(kodo_dir: Path) -> list[LocalLLMEntry]:
    entries = [e for e in get_local_registry(kodo_dir).values() if e.base_llm == _FAMILY]
    assert entries, (
        f"no shipped entry belongs to {_FAMILY!r}; this test assumes the family ships "
        "and needs the prepend_scheme override — update or delete it if that changed"
    )
    return entries


def test_every_entry_launches_with_the_prepend_scheme_override(tmp_path: Path) -> None:
    for entry in _entries(tmp_path):
        args = resolve_default_profile_args(tmp_path, entry)
        assert args.get(_OVERRIDE_FLAG) == _OVERRIDE_VALUE, entry.name


def test_no_knob_option_replaces_the_override(tmp_path: Path) -> None:
    for entry in _entries(tmp_path):
        for knob in entry.knobs:
            for option in knob.options:
                choice = LaunchChoice(knobs={knob.id: option.id})
                args = resolve_default_profile_args(tmp_path, entry, choice)
                assert args.get(_OVERRIDE_FLAG) == _OVERRIDE_VALUE, (entry.name, knob.id, option.id)
