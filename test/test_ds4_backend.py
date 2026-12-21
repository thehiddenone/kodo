"""DwarfStar (ds4) as a second local engine: registry rules, launch, install bookkeeping.

The shard merger has its own file (test_ds4_merge.py). These cover what the
``engine`` field changes elsewhere: which knobs and base args an entry gets,
which pinned model an entry installs, the command kodo launches, how a
produced model is recorded by the model manager, and how a DwarfStar build is
found.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import json
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import kodo.llms.ds4
from kodo.common import Envelope
from kodo.llms import (
    DS4_ERGO_REASONING_FAMILY,
    DS4_GLM_REASONING_EFFORT_FAMILY,
    DS4_MISTRAL5_REASONING_EFFORT_FAMILY,
    DS4_REASONING_EFFORT_FAMILY,
    DS4_THINKING_FAMILIES,
    ENGINE_DS4,
    ENGINE_LLAMACPP,
    LaunchChoice,
    LlmProfile,
    Message,
    get_local_registry,
    local_thinking_family,
    local_thinking_tiers,
    resolve_default_profile_args,
    resolve_effective_llama_config,
)
from kodo.llms.ds4 import (
    DS4_BUILDS,
    DS4_COMMIT,
    DS4_MAIN_BUILD,
    DS4_TARBALL_SHA256,
    Ds4Build,
    Ds4ModelSpec,
    ds4_build_for,
    ds4_install_problem,
    ds4_model_for,
    find_ds4_install,
    find_ds4_installs,
    install_ds4,
    install_ds4_builds,
    install_ds4_model,
    uninstall_ds4,
)
from kodo.llms.llamacpp import (
    LlamaPlugin,
    LlamaServerConfig,
    RemoteLlamaEndpoint,
    build_llama_command,
    missing_mtp_sidecars,
    resolve_llama_launch,
)
from kodo.llms.local import DownloadError, FileStatus, LocalModelManager
from kodo.llms.local_registry import (
    DS4_KNOBS,
    DS4_MTP_KNOB,
    KNOBS_BY_ID,
    MTP_DRAFT_MODEL_FLAG,
    MTP_SIDECARS_FILENAME,
    SHARED_KNOBS,
    LlamaKnob,
    knob_owned_flags,
    parse_catalog_entry,
    user_catalog_dir,
)


def _ds4_entries(kodo_dir: Path) -> list[object]:
    return [e for e in get_local_registry(kodo_dir).values() if e.engine == ENGINE_DS4]


def _a_ds4_entry(kodo_dir: Path):  # noqa: ANN202 - LocalLLMEntry
    entries = [e for e in get_local_registry(kodo_dir).values() if e.engine == ENGINE_DS4]
    assert entries, "this test needs at least one shipped ds4 entry"
    return entries[0]


def _legal_ds4_knobs() -> list[LlamaKnob]:
    """As many ds4 knobs as one entry may list: the first owner of each flag.

    Several families' context knobs all own ``--ctx``, and an entry may list
    only one of them, so "every ds4 knob" is not a legal entry.
    """
    chosen: list[LlamaKnob] = []
    owned: set[str] = set()
    for knob in DS4_KNOBS:
        flags = knob_owned_flags(knob)
        if not flags & owned:
            chosen.append(knob)
            owned |= flags
    return chosen


def _ds4_body(**overrides: object) -> dict[str, object]:
    knobs = _legal_ds4_knobs()
    body: dict[str, object] = {
        "repo_id": "test/src",
        "filename": "model-00001-of-00002.gguf",
        "engine": ENGINE_DS4,
        "knobs": [k.id for k in knobs],
        "mtp_supported": DS4_MTP_KNOB in knobs,
    }
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# Catalog files
# ---------------------------------------------------------------------------


def test_every_shipped_ds4_entry_names_a_pinned_model(tmp_path: Path) -> None:
    for entry in _ds4_entries(tmp_path):
        spec = ds4_model_for(entry.repo_id, entry.filename)
        assert spec is not None, entry.name
        assert spec.files[0] == entry.filename
        assert len(spec.revision) == 40, "a model is pinned to a commit, not a branch"
        assert len(spec.sha256) == len(hashlib.sha256().hexdigest())


def test_an_unknown_file_names_no_ds4_model(tmp_path: Path) -> None:
    entry = _a_ds4_entry(tmp_path)
    assert ds4_model_for(entry.repo_id, "other.gguf") is None


def test_a_split_ds4_model_lists_every_shard_in_order(tmp_path: Path) -> None:
    specs = [ds4_model_for(e.repo_id, e.filename) for e in _ds4_entries(tmp_path)]
    split = [s for s in specs if s is not None and s.is_split]
    assert split, "this test needs a shipped split ds4 model"
    for spec in split:
        count = len(spec.files)
        for n, name in enumerate(spec.files, start=1):
            assert name.endswith(f"-{n:05d}-of-{count:05d}.gguf"), name


def test_every_shipped_ds4_entry_offers_only_ds4_knobs(tmp_path: Path) -> None:
    ds4_ids = {k.id for k in DS4_KNOBS}
    for entry in _ds4_entries(tmp_path):
        assert {k.id for k in entry.knobs} <= ds4_ids, entry.name
        assert entry.llamacpp_version == 0
        assert entry.mtp_supported == (DS4_MTP_KNOB in entry.knobs), entry.name


def test_every_shipped_ds4_entry_sizes_itself_from_its_pinned_model(tmp_path: Path) -> None:
    """The card's size and the disk it asks for are the spec's file size, in GB."""
    for entry in _ds4_entries(tmp_path):
        spec = ds4_model_for(entry.repo_id, entry.filename)
        assert spec is not None, entry.name
        gb = round(spec.size / 1e9)
        assert entry.size_hint == f"{gb} GB", entry.name
        assert f"{gb}GB of free disk" in entry.gpu_tip, entry.name


def test_every_shipped_ds4_entry_has_one_context_knob(tmp_path: Path) -> None:
    for entry in _ds4_entries(tmp_path):
        owners = [k for k in entry.knobs if "--ctx" in knob_owned_flags(k)]
        assert len(owners) == 1, entry.name
        assert any("--ctx" in o.llama_args for o in owners[0].options), entry.name


def test_a_ds4_context_past_the_native_window_always_turns_on_rope_scaling(
    tmp_path: Path,
) -> None:
    """DwarfStar would allocate a longer context without it, but the model would not reach it.

    Within the native window no option sets any environment; past it, every
    option does (DwarfStar's rope scaling is an environment variable).
    """
    for entry in _ds4_entries(tmp_path):
        owner = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        for option in owner.options:
            past_native = int(option.llama_args["--ctx"]) > entry.context_window
            assert bool(option.env) == past_native, (entry.name, option.id)


def _qwen38_entries(kodo_dir: Path) -> list[object]:
    entries = [e for e in _ds4_entries(kodo_dir) if e.base_llm == "Qwen38-Flash-Next-DwarfStar"]
    assert entries, "this test needs the shipped Qwen3.8-Flash-Next DwarfStar entries"
    return entries


def test_qwen38_offers_512k_and_1m_with_the_model_cards_yarn_factor(tmp_path: Path) -> None:
    """Factor = context ÷ native 262,144: 2 for 512K, 4 for 1M (the card's recipe)."""
    for entry in _qwen38_entries(tmp_path):
        owner = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        extended = {
            o.id: o.env for o in owner.options if int(o.llama_args["--ctx"]) > entry.context_window
        }
        assert extended == {
            "512k": {"DS4_QWEN4_YARN_FACTOR": "2"},
            "1m": {"DS4_QWEN4_YARN_FACTOR": "4"},
        }, entry.name
        assert owner.resolved_default() == "128k", "a YaRN context must never be the default"


def test_qwen38_launches_with_yarn_only_when_a_context_past_256k_is_chosen(
    tmp_path: Path,
) -> None:
    _install_fake_ds4(tmp_path)
    for entry in _qwen38_entries(tmp_path):
        owner = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        assert resolve_llama_launch(entry, tmp_path).env == {}, entry.name
        long = resolve_llama_launch(entry, tmp_path, LaunchChoice(knobs={owner.id: "1m"}))
        assert long.llama_args["--ctx"] == "1048576", entry.name
        assert long.env == {"DS4_QWEN4_YARN_FACTOR": "4"}, entry.name


def test_ds4_context_knobs_are_per_family(tmp_path: Path) -> None:
    """A context knob's texts quote one model, so two families never share one."""
    family_by_knob: dict[str, str] = {}
    for entry in _ds4_entries(tmp_path):
        for knob in entry.knobs:
            if "--ctx" in knob_owned_flags(knob):
                assert family_by_knob.setdefault(knob.id, entry.base_llm) == entry.base_llm


def test_every_ds4_context_knob_is_used_by_a_shipped_entry(tmp_path: Path) -> None:
    used = {k.id for e in _ds4_entries(tmp_path) for k in e.knobs}
    for knob in DS4_KNOBS:
        assert knob.id in used, knob.id


def test_the_ds4_mtp_knob_drafts_with_exact_sampling_and_is_on_by_default() -> None:
    on = DS4_MTP_KNOB.option("on")
    off = DS4_MTP_KNOB.option("off")
    assert on is not None and off is not None
    assert on.llama_args == {"--mtp": "", "--mtp-exact-sampling": ""}
    assert off.llama_args == {}
    assert DS4_MTP_KNOB.default_option == "on"


def test_a_ds4_entry_with_built_in_mtp_launches_with_it(tmp_path: Path) -> None:
    entries = [e for e in _ds4_entries(tmp_path) if e.mtp_supported]
    assert entries, "this test needs a shipped ds4 entry with built-in MTP"
    for entry in entries:
        args = resolve_default_profile_args(tmp_path, entry)
        assert "--mtp" in args and "--mtp-exact-sampling" in args, entry.name
        assert "--spec-type" not in args, "llama.cpp's MTP flag does not exist on ds4-server"


def test_a_ds4_entry_without_mtp_layers_never_drafts(tmp_path: Path) -> None:
    entries = [e for e in _ds4_entries(tmp_path) if not e.mtp_supported]
    assert entries, "this test needs a shipped ds4 entry without MTP layers"
    for entry in entries:
        assert "--mtp" not in resolve_default_profile_args(tmp_path, entry), entry.name


def test_a_ds4_entry_claiming_mtp_without_the_ds4_knob_is_refused() -> None:
    knobs = [k.id for k in _legal_ds4_knobs() if k is not DS4_MTP_KNOB]
    with pytest.raises(ValueError, match="'ds4-mtp' knob"):
        parse_catalog_entry(_ds4_body(knobs=knobs, mtp_supported=True), base_llm="Fam", name="e")


def test_a_ds4_entry_with_the_mtp_knob_must_say_mtp_supported() -> None:
    with pytest.raises(ValueError, match="'ds4-mtp' knob"):
        parse_catalog_entry(_ds4_body(mtp_supported=False), base_llm="Fam", name="e")


def test_a_ds4_family_never_gets_a_llama_cpp_mtp_head(tmp_path: Path) -> None:
    """A head list written for a DwarfStar family (it can't load heads) changes nothing."""
    entry = next((e for e in _ds4_entries(tmp_path) if e.mtp_supported), None)
    assert entry is not None, "this test needs a shipped ds4 entry with built-in MTP"
    heads = user_catalog_dir(tmp_path) / entry.base_llm / MTP_SIDECARS_FILENAME
    heads.parent.mkdir(parents=True)
    heads.write_text(
        json.dumps(
            {"q8_0": {"repo_id": "acme/heads", "filename": "mtp.gguf", "quant_type": "Q8_0"}}
        )
    )
    served = get_local_registry(tmp_path)[entry.name]
    assert [k.id for k in served.knobs] == [k.id for k in entry.knobs]
    assert MTP_DRAFT_MODEL_FLAG not in resolve_default_profile_args(tmp_path, served)
    assert missing_mtp_sidecars(served, tmp_path) == ()


def test_every_pinned_ds4_model_is_offered_by_a_shipped_entry(tmp_path: Path) -> None:
    """A spec no catalog file names is a model kodo pins but nobody can install."""
    specs = [v for v in vars(kodo.llms.ds4).values() if isinstance(v, Ds4ModelSpec)]
    assert specs, "kodo.llms.ds4 exports no pinned model"
    offered = [ds4_model_for(e.repo_id, e.filename) for e in _ds4_entries(tmp_path)]
    for spec in specs:
        assert any(o is spec for o in offered), spec.files[0]


def test_a_ds4_option_named_default_is_the_default_of_every_entry_listing_it(
    tmp_path: Path,
) -> None:
    """An entry can override a knob's default, so "(default)" must not lie to it."""
    for entry in _ds4_entries(tmp_path):
        for knob in entry.knobs:
            chosen = entry.knob_defaults.get(knob.id, knob.resolved_default())
            for option in knob.options:
                if "(default)" in option.name:
                    assert option.id == chosen, (entry.name, knob.id, option.id)


def test_a_ds4_entry_runs_resident_or_streams_as_its_defaults_say(tmp_path: Path) -> None:
    resident = [
        e for e in _ds4_entries(tmp_path) if e.knob_defaults.get("ds4-ssd-streaming") == "off"
    ]
    assert resident, "this test needs a shipped ds4 entry that runs fully resident by default"
    for entry in _ds4_entries(tmp_path):
        args = resolve_default_profile_args(tmp_path, entry)
        streams = entry not in resident
        assert ("--ssd-streaming" in args) == streams, entry.name
        assert ("with SSD streaming" in entry.gpu_tip) == streams, entry.name


def _glm_entries(kodo_dir: Path) -> list[object]:
    entries = [e for e in _ds4_entries(kodo_dir) if e.base_llm in DS4_GLM_REASONING_EFFORT_FAMILY]
    assert entries, "these tests need the shipped GLM-5.3-Flash DwarfStar entries"
    return entries


def test_glm_offers_a_context_at_which_ds4_honours_max_effort(tmp_path: Path) -> None:
    """ds4 runs GLM's ``max`` as ``high`` below 393,216 tokens (ds4_think_mode_for_context)."""
    assert "max" in local_thinking_tiers(next(iter(DS4_GLM_REASONING_EFFORT_FAMILY))), (
        "this test assumes the GLM DwarfStar family offers max; update it if that changes"
    )
    for entry in _glm_entries(tmp_path):
        context = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        sizes = {int(o.llama_args["--ctx"]) for o in context.options}
        assert any(size >= 393_216 for size in sizes), entry.name


def test_glm_never_launches_with_flags_ds4_refuses_for_it(tmp_path: Path) -> None:
    """On GLM DwarfStar refuses ``--prefill-chunk``, ``--mtp-model`` and ``--power`` below 100."""
    refused = {"--prefill-chunk", "--mtp-model", "--power"}
    for entry in _glm_entries(tmp_path):
        assert not refused & set(resolve_default_profile_args(tmp_path, entry)), entry.name
        for knob in entry.knobs:
            assert not refused & knob_owned_flags(knob), (entry.name, knob.id)


def test_every_ds4_context_option_sets_the_size_its_id_names() -> None:
    """``"32k"`` is 32,768 tokens and ``"1m"`` 1,048,576: a typo in a size is caught."""
    units = {"k": 1024, "m": 1024 * 1024}
    owners = [k for k in DS4_KNOBS if "--ctx" in knob_owned_flags(k)]
    assert owners, "this test needs the ds4 context knobs"
    for knob in owners:
        for option in knob.options:
            expected = int(option.id[:-1]) * units[option.id[-1]]
            assert option.llama_args == {"--ctx": str(expected)}, (knob.id, option.id)


def test_deepseek_context_knob_promises_no_context_for_max_effort(tmp_path: Path) -> None:
    """ds4 exempts DeepSeek V4.1 from the 393,216-token Max threshold, so no text claims it."""
    assert "max" in local_thinking_tiers(next(iter(DS4_REASONING_EFFORT_FAMILY))), (
        "this test assumes the DeepSeek DwarfStar family offers max; update it if that changes"
    )
    entries = [e for e in _ds4_entries(tmp_path) if e.base_llm in DS4_REASONING_EFFORT_FAMILY]
    assert entries, "this test needs the shipped DeepSeek V4.1 DwarfStar entries"
    for entry in entries:
        context = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        assert "Max" not in context.description, entry.name
        for option in context.options:
            assert "Max" not in option.name, (entry.name, option.id)
            assert "Max" not in option.description, (entry.name, option.id)


def _mistral5_entries(kodo_dir: Path) -> list[object]:
    entries = [
        e for e in _ds4_entries(kodo_dir) if e.base_llm in DS4_MISTRAL5_REASONING_EFFORT_FAMILY
    ]
    assert entries, "these tests need the shipped Mistral 5 Flash Preview DwarfStar entries"
    return entries


def test_mistral5_context_knob_promises_no_context_for_max_effort(tmp_path: Path) -> None:
    """ds4 exempts Mistral 5 from the 393,216-token Max threshold, so no option claims it."""
    assert "max" in local_thinking_tiers(next(iter(DS4_MISTRAL5_REASONING_EFFORT_FAMILY))), (
        "this test assumes the Mistral 5 DwarfStar family offers max; update it if that changes"
    )
    for entry in _mistral5_entries(tmp_path):
        context = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        assert "Max" not in context.description, entry.name
        for option in context.options:
            assert "Max" not in option.name, (entry.name, option.id)
            assert "Max" not in option.description, (entry.name, option.id)
            assert option.llama_args.get("--ctx") != "393216", (entry.name, option.id)


def test_mistral5_launches_streaming_with_its_built_in_mtp_and_no_refused_flag(
    tmp_path: Path,
) -> None:
    """DwarfStar refuses ``--mtp-model``, ``--dspark`` and CPU streaming for Mistral 5.

    Every shipped file is larger than a 128GB Mac's memory, so each one streams
    by default, and its MTP comes from the file itself. The image encoder
    inside the file loads with no flag; ``--vision`` would only replace it.
    """
    unwanted = {"--mtp-model", "--dspark", "--cpu", "--vision"}
    for entry in _mistral5_entries(tmp_path):
        args = resolve_default_profile_args(tmp_path, entry)
        assert "--ssd-streaming" in args and "--mtp" in args, entry.name
        assert not unwanted & set(args), entry.name
        for knob in entry.knobs:
            assert not unwanted & knob_owned_flags(knob), (entry.name, knob.id)


def test_a_ds4_file_starts_from_ds4_base_args_not_llama_ones() -> None:
    entry = parse_catalog_entry(_ds4_body(), base_llm="Fam", name="e")
    assert entry.engine == ENGINE_DS4
    assert "--jinja" not in entry.base_llama_args
    assert "--ctx" in entry.base_llama_args


def test_an_entry_without_engine_is_llama_cpp() -> None:
    body = {"repo_id": "r", "filename": "f.gguf", "knobs": [k.id for k in SHARED_KNOBS]}
    assert parse_catalog_entry(body, base_llm="Fam", name="e").engine == ENGINE_LLAMACPP


def test_an_unknown_engine_is_refused() -> None:
    with pytest.raises(ValueError, match="engine"):
        parse_catalog_entry(_ds4_body(engine="vllm"), base_llm="Fam", name="e")


def test_llama_cpp_knobs_are_refused_on_a_ds4_entry() -> None:
    with pytest.raises(ValueError, match="do not exist on the 'ds4' engine"):
        parse_catalog_entry(_ds4_body(knobs=[SHARED_KNOBS[0].id]), base_llm="Fam", name="e")


def test_ds4_knobs_are_refused_on_a_llama_cpp_entry() -> None:
    body = {"repo_id": "r", "filename": "f.gguf", "knobs": [DS4_KNOBS[0].id]}
    with pytest.raises(ValueError, match="do not exist on the 'llamacpp' engine"):
        parse_catalog_entry(body, base_llm="Fam", name="e")


def test_a_ds4_entry_cannot_require_a_llama_cpp_build() -> None:
    with pytest.raises(ValueError, match="llamacpp_version"):
        parse_catalog_entry(_ds4_body(llamacpp_version=13000), base_llm="Fam", name="e")


def test_ds4_knobs_are_in_the_knob_table() -> None:
    for knob in DS4_KNOBS:
        assert KNOBS_BY_ID[knob.id] is knob


# ---------------------------------------------------------------------------
# Launch args
# ---------------------------------------------------------------------------


def test_a_ds4_default_profile_gets_no_parallel_flag(tmp_path: Path) -> None:
    args = resolve_default_profile_args(tmp_path, _a_ds4_entry(tmp_path))
    assert "--parallel" not in args and "-np" not in args


def test_a_ds4_context_window_is_read_off_its_ctx_flag(tmp_path: Path) -> None:
    args, context = resolve_effective_llama_config(tmp_path, _a_ds4_entry(tmp_path))
    assert context == int(args["--ctx"])


def test_a_profile_context_can_be_spelled_ctx() -> None:
    assert LlmProfile(id="p", name="P", llama_args={"--ctx": "32768"}).get_context_size() == 32768


def _install_fake_ds4(kodo_dir: Path, commit: str = DS4_COMMIT) -> Path:
    source = kodo_dir / "ds4" / commit[:12]
    source.mkdir(parents=True)
    exe = source / "ds4-server"
    exe.write_text("#!/bin/sh\n")
    (kodo_dir / "ds4" / "ds4-meta.json").write_text(
        json.dumps({"commit": commit, "source_dir": str(source), "executable": str(exe)})
    )
    return exe


def test_a_ds4_entry_launches_ds4_server_from_its_source_tree(tmp_path: Path) -> None:
    exe = _install_fake_ds4(tmp_path)
    launch = resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)
    assert launch.executable == exe
    assert launch.llama_args["--chdir"] == str(exe.parent)
    assert "--reasoning-budget" not in launch.llama_args


def test_a_ds4_entry_without_dwarfstar_does_not_launch(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="DwarfStar is not installed"):
        resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)


def test_a_ds4_build_of_another_commit_does_not_launch(tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path, commit="0" * 40)
    with pytest.raises(RuntimeError, match="kodo needs"):
        resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)


def _record_every_pinned_build(kodo_dir: Path) -> None:
    """DwarfStar installed: every pinned build at its pin (D43)."""
    for build in DS4_BUILDS:
        _record_build(kodo_dir, build.branch, build.commit)


def _record_build(kodo_dir: Path, branch: str, commit: str) -> Path:
    """A build recorded the way the installer records one since D33; returns its binary."""
    source = kodo_dir / "ds4" / commit[:12]
    source.mkdir(parents=True, exist_ok=True)
    exe = source / "ds4-server"
    exe.write_text("#!/bin/sh\n")
    (source / "kodo-ds4-build.json").write_text(json.dumps({"branch": branch, "commit": commit}))
    return exe


def _entries_on_another_build(kodo_dir: Path) -> list[object]:
    entries = [
        e for e in _ds4_entries(kodo_dir) if ds4_build_for(e.repo_id, e.filename) != DS4_MAIN_BUILD
    ]
    assert entries, "this test needs a shipped ds4 entry on a non-main DwarfStar build"
    return entries


def test_every_ds4_entry_launches_from_its_own_build_side_by_side(tmp_path: Path) -> None:
    """With every pinned build installed, each entry's ``ds4-server`` is its build's."""
    exes = {b: _record_build(tmp_path, b.branch, b.commit) for b in DS4_BUILDS}
    for entry in _ds4_entries(tmp_path):
        build = ds4_build_for(entry.repo_id, entry.filename)
        launch = resolve_llama_launch(entry, tmp_path)
        assert launch.executable == exes[build], entry.name
        assert launch.llama_args["--chdir"] == str(exes[build].parent), entry.name


def test_a_ds4_entry_on_another_build_does_not_launch_from_the_main_build(
    tmp_path: Path,
) -> None:
    _install_fake_ds4(tmp_path)  # the main build only
    for entry in _entries_on_another_build(tmp_path):
        build = ds4_build_for(entry.repo_id, entry.filename)
        with pytest.raises(RuntimeError) as info:
            resolve_llama_launch(entry, tmp_path)
        message = str(info.value)
        assert entry.name in message and build.short_commit in message
        assert "not installed" in message and "Kōdo Settings" in message


def test_a_ds4_entry_on_an_outdated_extra_build_does_not_launch(tmp_path: Path) -> None:
    for entry in _entries_on_another_build(tmp_path):
        build = ds4_build_for(entry.repo_id, entry.filename)
        _record_build(tmp_path, build.branch, "1" * 40)
        with pytest.raises(RuntimeError) as info:
            resolve_llama_launch(entry, tmp_path)
        message = str(info.value)
        assert "111111111111" in message and build.short_commit in message
        assert "update it" in message


def test_main_build_entries_never_launch_from_an_extra_build(tmp_path: Path) -> None:
    for build in DS4_BUILDS:
        if build != DS4_MAIN_BUILD:
            _record_build(tmp_path, build.branch, build.commit)
    with pytest.raises(RuntimeError, match="DwarfStar is not installed"):
        resolve_llama_launch(_a_ds4_entry(tmp_path), tmp_path)


def test_a_launch_env_leads_the_planned_command_the_way_a_shell_spells_it(
    tmp_path: Path,
) -> None:
    """The env is part of what a running server is compared by, so it is in the command."""
    cfg = LlamaServerConfig(
        executable=Path("/x/ds4-server"),
        model_path=Path("/m/model.gguf"),
        kodo_dir=tmp_path,
        engine=ENGINE_DS4,
    )
    plain = build_llama_command(cfg, {"--ctx": "1048576"})
    stretched = build_llama_command(cfg, {"--ctx": "1048576"}, {"DS4_QWEN4_YARN_FACTOR": "4"})
    assert stretched == ["DS4_QWEN4_YARN_FACTOR=4", *plain]
    assert build_llama_command(cfg, {"--ctx": "1048576"}, {}) == plain


def test_a_ds4_command_has_no_llama_server_only_flags(tmp_path: Path) -> None:
    cfg = LlamaServerConfig(
        executable=Path("/x/ds4-server"),
        model_path=Path("/m/model.gguf"),
        kodo_dir=tmp_path,
        alias="ignored",
        engine=ENGINE_DS4,
    )
    cmd = build_llama_command(cfg, {"--ctx": "65536", "--ssd-streaming": ""})
    assert cmd == [
        "/x/ds4-server",
        "--model",
        "/m/model.gguf",
        "--host",
        "127.0.0.1",
        "--port",
        "8042",
        "--ctx",
        "65536",
        "--ssd-streaming",
    ]


# ---------------------------------------------------------------------------
# Thinking
# ---------------------------------------------------------------------------


def test_every_ds4_thinking_family_names_shipped_ds4_families(tmp_path: Path) -> None:
    ds4_families = {e.base_llm for e in _ds4_entries(tmp_path)}
    for family in DS4_THINKING_FAMILIES:
        assert family.members, family.name
        assert family.members <= ds4_families, family.name
        for base_llm in family.members:
            assert local_thinking_family(base_llm) == family.name


def test_every_shipped_ds4_family_has_a_ds4_thinking_family(tmp_path: Path) -> None:
    """A ds4 model in a llama.cpp family would be sent chat_template_kwargs, which ds4 ignores."""
    ds4_names = {family.name for family in DS4_THINKING_FAMILIES}
    for entry in _ds4_entries(tmp_path):
        assert local_thinking_family(entry.base_llm) in ds4_names, entry.name


class _NullSink:
    async def send(self, env: Envelope) -> None:
        return None


@pytest.fixture
async def ds4_server(tmp_path: Path) -> AsyncIterator[list[dict[str, object]]]:
    """An attached endpoint serving every shipped ds4 entry; yields each request body.

    The plugin attaches to it as a headless kodo attaches to a server running
    elsewhere (``RemoteLlamaEndpoint``), so what is checked is the request the
    plugin really sends.
    """
    bodies: list[dict[str, object]] = []
    names = [e.name for e in _ds4_entries(tmp_path)]

    async def models(_request: web.Request) -> web.Response:
        return web.json_response({"data": [{"id": name} for name in names]})

    async def props(_request: web.Request) -> web.Response:
        return web.json_response({})

    async def completions(request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        chunk = {"choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]}
        await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_get("/props", props)
    app.router.add_post("/v1/chat/completions", completions)
    server = TestServer(app)
    await server.start_server()
    RemoteLlamaEndpoint.configure(f"http://127.0.0.1:{server.port}")
    try:
        yield bodies
    finally:
        RemoteLlamaEndpoint.configure(None)
        await server.close()


async def _sent_body(kodo_dir: Path, model: str, tier: str, bodies: list[dict[str, object]]):  # noqa: ANN202
    plugin = LlamaPlugin(sink=_NullSink(), kodo_dir=kodo_dir)
    async for _ in plugin.stream_query(
        stream_id="s1",
        model=model,
        system="",
        messages=[Message(role="user", content="hello")],
        tools=[],
        cache_breakpoints=[],
        thinking_level=tier,
    ):
        pass
    return bodies[-1]


def _one_entry_per_ds4_thinking_member(kodo_dir: Path) -> Iterator[tuple[object, str]]:
    assert DS4_THINKING_FAMILIES
    for family in DS4_THINKING_FAMILIES:
        assert family.members, family.name
        for base_llm in sorted(family.members):
            entry = next(e for e in _ds4_entries(kodo_dir) if e.base_llm == base_llm)
            yield family, entry.name


async def test_every_ds4_tier_is_sent_as_top_level_reasoning_effort(
    tmp_path: Path, ds4_server: list[dict[str, object]]
) -> None:
    """DwarfStar renders its own prompts: the tier is the request's reasoning_effort.

    Every DwarfStar family, through its table row: the row's wire value at the
    top level, never ``chat_template_kwargs``, and no ``max_tokens``.
    """
    for family, model in _one_entry_per_ds4_thinking_member(tmp_path):
        for tier in family.tiers:
            body = await _sent_body(tmp_path, model, tier, ds4_server)
            assert body["reasoning_effort"] == family.wire_value(tier), (model, tier)
            assert "chat_template_kwargs" not in body, (model, tier)
            assert "max_tokens" not in body, (model, tier)


async def test_a_tier_from_another_family_sends_the_ds4_familys_default(
    tmp_path: Path, ds4_server: list[dict[str, object]]
) -> None:
    """A stale session value (another family's tier) sends the model's default."""
    stale = "unlimited"
    for family, model in _one_entry_per_ds4_thinking_member(tmp_path):
        assert stale not in family.tiers, family.name
        body = await _sent_body(tmp_path, model, stale, ds4_server)
        assert body["reasoning_effort"] == family.wire_value(family.default_tier), model


# ---------------------------------------------------------------------------
# DwarfStar install lookup
# ---------------------------------------------------------------------------


def test_no_meta_file_means_no_install(tmp_path: Path) -> None:
    assert find_ds4_install(tmp_path) is None


def test_a_recorded_build_is_found(tmp_path: Path) -> None:
    exe = _install_fake_ds4(tmp_path)
    install = find_ds4_install(tmp_path)
    assert install is not None and install.executable == exe and install.commit == DS4_COMMIT


def test_a_recorded_build_whose_binary_is_gone_is_not_installed(tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path).unlink()
    assert find_ds4_install(tmp_path) is None


def test_a_build_recorded_before_per_build_records_is_the_main_build(tmp_path: Path) -> None:
    """The pre-D33 ``ds4-meta.json`` keeps working: no rebuild after an upgrade."""
    exe = _install_fake_ds4(tmp_path)
    assert [i.executable for i in find_ds4_installs(tmp_path)] == [exe]
    install = find_ds4_install(tmp_path, DS4_MAIN_BUILD)
    assert install is not None and install.branch == DS4_MAIN_BUILD.branch


def test_a_build_of_one_branch_is_not_another_branchs(tmp_path: Path) -> None:
    other = next(b for b in DS4_BUILDS if b != DS4_MAIN_BUILD)
    _record_build(tmp_path, other.branch, other.commit)
    assert find_ds4_install(tmp_path, DS4_MAIN_BUILD) is None
    found = find_ds4_install(tmp_path, other)
    assert found is not None and found.commit == other.commit


def test_an_outdated_build_of_the_branch_is_found_for_replacement(tmp_path: Path) -> None:
    _record_build(tmp_path, "main", "2" * 40)
    install = find_ds4_install(tmp_path, DS4_MAIN_BUILD)
    assert install is not None and install.commit == "2" * 40


def test_a_build_directory_without_its_record_is_not_installed(tmp_path: Path) -> None:
    """``make`` failed or was interrupted: the directory holds no record yet."""
    exe = _record_build(tmp_path, "main", DS4_COMMIT)
    (exe.parent / "kodo-ds4-build.json").unlink()
    assert find_ds4_installs(tmp_path) == ()


def test_every_model_build_is_pinned_and_every_extra_pin_serves_a_model() -> None:
    specs = [v for v in vars(kodo.llms.ds4).values() if isinstance(v, Ds4ModelSpec)]
    assert specs, "kodo.llms.ds4 exports no pinned model"
    used = {spec.build for spec in specs}
    assert used <= set(DS4_BUILDS)
    assert set(DS4_BUILDS) - used <= {DS4_MAIN_BUILD}
    assert DS4_BUILDS[0] == DS4_MAIN_BUILD
    assert len({b.branch for b in DS4_BUILDS}) == len(DS4_BUILDS), "one pin per branch"
    assert len({b.short_commit for b in DS4_BUILDS}) == len(DS4_BUILDS)


def test_the_main_build_keeps_its_pre_d33_names() -> None:
    assert DS4_MAIN_BUILD.commit == DS4_COMMIT
    assert DS4_MAIN_BUILD.tarball_sha256 == DS4_TARBALL_SHA256


@pytest.mark.parametrize(
    ("commit", "sha"),
    [("abc", "0" * 64), ("0" * 40, "xyz"), ("A" * 40, "0" * 64)],
)
def test_a_build_pin_must_be_a_full_commit_and_checksum(commit: str, sha: str) -> None:
    with pytest.raises(ValueError):
        Ds4Build(branch="main", commit=commit, tarball_sha256=sha, tarball_size=1)


def test_dwarfstar_is_refused_off_apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert "Apple Silicon" in ds4_install_problem()


# ---------------------------------------------------------------------------
# DwarfStar install (tarball checksum, uninstall)
# ---------------------------------------------------------------------------


@pytest.fixture
def _buildable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend to be an Apple Silicon Mac with the Command Line Tools, on any CI host."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


def _serve_tarball(monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(payload))


def _fake_make(monkeypatch: pytest.MonkeyPatch, made: list[str]) -> None:
    """``make <target>`` creates the target file in its working directory."""

    def run(cmd: list[str], *, cwd: Path, **_k: object) -> subprocess.CompletedProcess[str]:
        made.append(cmd[-1])
        (Path(cwd) / cmd[-1]).write_text("built")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.usefixtures("_buildable")
def test_a_tarball_failing_its_checksum_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_tarball(monkeypatch, b"not the pinned tarball")
    made: list[str] = []
    _fake_make(monkeypatch, made)
    with pytest.raises(RuntimeError, match="checksum"):
        install_ds4(tmp_path)
    assert made == []
    assert find_ds4_install(tmp_path) is None


def test_the_pinned_checksum_is_a_sha256() -> None:
    assert len(DS4_TARBALL_SHA256) == len(hashlib.sha256().hexdigest())
    int(DS4_TARBALL_SHA256, 16)


@pytest.mark.usefixtures("_buildable")
def test_an_up_to_date_build_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Recorded before D33 (``ds4-meta.json`` only), the main build is not rebuilt."""
    _install_fake_ds4(tmp_path)
    made: list[str] = []
    _fake_make(monkeypatch, made)
    reports: list[tuple[int, str]] = []
    install_ds4(tmp_path, lambda pct, msg: reports.append((pct, msg)))
    assert made == []
    assert reports[-1][0] == 100


def _source_tarball(commit: str) -> bytes:
    """A GitHub-style source archive: one ``ds4-<commit>/`` directory."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        data = b"ds4-server: ; touch ds4-server\n"
        info = tarfile.TarInfo(f"ds4-{commit}/Makefile")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _a_test_build(branch: str, commit: str) -> tuple[Ds4Build, bytes]:
    """A build kodo doesn't pin, with a tarball that passes its checksum."""
    payload = _source_tarball(commit)
    build = Ds4Build(
        branch=branch,
        commit=commit,
        tarball_sha256=hashlib.sha256(payload).hexdigest(),
        tarball_size=len(payload),
    )
    return build, payload


@pytest.mark.usefixtures("_buildable")
def test_a_new_build_sits_beside_every_pinned_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building one commit never deletes another pinned build, recorded either way."""
    _install_fake_ds4(tmp_path)  # the main build, recorded before D33
    others = [b for b in DS4_BUILDS if b != DS4_MAIN_BUILD]
    for other in others:
        _record_build(tmp_path, other.branch, other.commit)
    build, payload = _a_test_build("test", "ab" * 20)
    _serve_tarball(monkeypatch, payload)
    made: list[str] = []
    _fake_make(monkeypatch, made)
    install = install_ds4(tmp_path, build=build)
    assert made == ["ds4-server"]
    assert install.commit == build.commit and install.executable.is_file()
    assert {i.commit for i in find_ds4_installs(tmp_path)} == {
        DS4_COMMIT,
        build.commit,
        *(o.commit for o in others),
    }
    found = find_ds4_install(tmp_path, DS4_MAIN_BUILD)
    assert found is not None and found.commit == DS4_COMMIT


@pytest.mark.usefixtures("_buildable")
def test_a_build_deletes_builds_kodo_no_longer_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = _install_fake_ds4(tmp_path, commit="3" * 40)  # an older main pin, pre-D33 record
    old_extra = _record_build(tmp_path, "ergo", "4" * 40)
    build, payload = _a_test_build("test", "cd" * 20)
    _serve_tarball(monkeypatch, payload)
    _fake_make(monkeypatch, [])
    install_ds4(tmp_path, build=build)
    assert not stale.exists() and not old_extra.exists()
    assert not (tmp_path / "ds4" / "ds4-meta.json").exists()
    assert [i.commit for i in find_ds4_installs(tmp_path)] == [build.commit]


@pytest.mark.usefixtures("_buildable")
def test_a_main_build_is_still_recorded_where_an_older_kodo_looks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kodo before D33 reads only ``ds4-meta.json``; a downgrade must not rebuild."""
    build, payload = _a_test_build("main", "ef" * 20)
    _serve_tarball(monkeypatch, payload)
    _fake_make(monkeypatch, [])
    install = install_ds4(tmp_path, build=build)
    legacy = json.loads((tmp_path / "ds4" / "ds4-meta.json").read_text())
    assert legacy == {
        "commit": build.commit,
        "source_dir": str(install.source_dir),
        "executable": str(install.executable),
    }


@pytest.mark.usefixtures("_buildable")
def test_an_extra_build_leaves_the_main_builds_record_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _install_fake_ds4(tmp_path)
    before = (tmp_path / "ds4" / "ds4-meta.json").read_text()
    build, payload = _a_test_build("ergo", "12" * 20)
    _serve_tarball(monkeypatch, payload)
    _fake_make(monkeypatch, [])
    install_ds4(tmp_path, build=build)
    assert (tmp_path / "ds4" / "ds4-meta.json").read_text() == before
    assert exe.is_file()


def _serve_tarballs(monkeypatch: pytest.MonkeyPatch, payloads: dict[str, bytes]) -> list[str]:
    """Serve each commit's tarball by URL; returns the commits fetched, in order."""
    fetched: list[str] = []

    def urlopen(request: urllib.request.Request, *_a: object, **_k: object) -> io.BytesIO:
        commit = request.full_url.rsplit("/", 1)[-1].removesuffix(".tar.gz")
        fetched.append(commit)
        return io.BytesIO(payloads[commit])

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return fetched


def _two_test_builds() -> tuple[tuple[Ds4Build, ...], dict[str, bytes]]:
    main, main_payload = _a_test_build("main", "a1" * 20)
    ergo, ergo_payload = _a_test_build("ergo", "b2" * 20)
    return (main, ergo), {main.commit: main_payload, ergo.commit: ergo_payload}


@pytest.mark.usefixtures("_buildable")
def test_installing_dwarfstar_builds_every_build_in_one_progress_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both builds are downloaded, checked and built; only the last one's 100 ends the run."""
    builds, payloads = _two_test_builds()
    fetched = _serve_tarballs(monkeypatch, payloads)
    made: list[str] = []
    _fake_make(monkeypatch, made)
    reports: list[tuple[int, str]] = []
    installs = install_ds4_builds(tmp_path, lambda p, m: reports.append((p, m)), builds)
    assert fetched == [b.commit for b in builds]
    assert made == ["ds4-server", "ds4-server"]
    assert [(i.branch, i.commit) for i in installs] == [(b.branch, b.commit) for b in builds]
    percents = [p for p, _m in reports]
    assert percents == sorted(percents) and percents.count(100) == 1 and percents[-1] == 100
    for build in builds:
        assert any(build.label in m for _p, m in reports), build.label


@pytest.mark.usefixtures("_buildable")
def test_installing_dwarfstar_adds_a_missing_build_beside_a_current_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds, payloads = _two_test_builds()
    main, ergo = builds
    kept = _record_build(tmp_path, main.branch, main.commit)
    fetched = _serve_tarballs(monkeypatch, payloads)
    _fake_make(monkeypatch, [])
    reports: list[tuple[int, str]] = []
    install_ds4_builds(tmp_path, lambda p, m: reports.append((p, m)), builds)
    assert fetched == [ergo.commit]
    assert kept.is_file()
    assert reports[-1][0] == 100 and [p for p, _m in reports].count(100) == 1


@pytest.mark.usefixtures("_buildable")
def test_installing_an_installed_dwarfstar_builds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds, payloads = _two_test_builds()
    for build in builds:
        _record_build(tmp_path, build.branch, build.commit)
    fetched = _serve_tarballs(monkeypatch, payloads)
    reports: list[tuple[int, str]] = []
    install_ds4_builds(tmp_path, lambda p, m: reports.append((p, m)), builds)
    assert fetched == []
    assert [p for p, _m in reports] == [100]


@pytest.mark.usefixtures("_buildable")
def test_a_build_failing_its_checksum_stops_installing_dwarfstar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first build is kept; the tampered second one is refused and never built."""
    builds, payloads = _two_test_builds()
    main, ergo = builds
    payloads[ergo.commit] = b"tampered"
    _serve_tarballs(monkeypatch, payloads)
    made: list[str] = []
    _fake_make(monkeypatch, made)
    with pytest.raises(RuntimeError, match="checksum"):
        install_ds4_builds(tmp_path, None, builds)
    assert made == ["ds4-server"]
    assert [i.commit for i in find_ds4_installs(tmp_path)] == [main.commit]


def test_dwarfstar_installs_by_default_every_pinned_build_including_a_second_branch() -> None:
    """The default set is the pinned main build plus every other pinned branch (D43)."""
    defaults = inspect.signature(install_ds4_builds).parameters["builds"].default
    assert defaults == DS4_BUILDS
    assert {b.branch for b in DS4_BUILDS} >= {"main", "ergo"}


def test_uninstalling_dwarfstar_removes_every_build(tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path)
    for build in DS4_BUILDS:
        _record_build(tmp_path, build.branch, build.commit)
    uninstall_ds4(tmp_path)
    assert not (tmp_path / "ds4").exists()
    assert find_ds4_installs(tmp_path) == ()
    uninstall_ds4(tmp_path)  # nothing left: still fine


# ---------------------------------------------------------------------------
# LocalModelManager.produce_model — a built file recorded like a download
# ---------------------------------------------------------------------------


async def test_a_produced_model_is_installed_at_its_path(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * 10)
        report(10, 1.0)

    record = await manager.produce_model("m", "r/repo", "built.gguf", 10, produce)
    assert record.is_installed
    path = manager.get_model_path("m")
    assert path is not None and path.name == "built.gguf" and path.read_bytes() == b"x" * 10


async def test_pausing_a_produced_model_leaves_it_paused(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        loop.call_soon_threadsafe(started.set)
        while not cancelled():
            pass
        raise InterruptedError

    task = asyncio.create_task(manager.produce_model("m", "r", "built.gguf", 10, produce))
    await started.wait()
    manager.pause_download("m")
    record = await task
    assert record.primary_file is not None
    assert record.primary_file.status == FileStatus.PAUSED
    assert manager.get_model_path("m") is None
    assert "m" in manager.list_resumable()


async def test_a_failed_production_is_recorded_and_raised(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        raise OSError("disk full")

    with pytest.raises(DownloadError, match="disk full"):
        await manager.produce_model("m", "r", "built.gguf", 10, produce)
    record = manager.get_record("m")
    assert record is not None and record.primary_file is not None
    assert record.primary_file.status == FileStatus.FAILED


async def test_uninstalling_a_produced_model_removes_its_directory(tmp_path: Path) -> None:
    manager = LocalModelManager(tmp_path)

    def produce(target: Path, report, cancelled) -> None:  # noqa: ANN001
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")

    await manager.produce_model("m", "r", "built.gguf", 1, produce)
    path = manager.get_model_path("m")
    assert path is not None
    manager.uninstall("m")
    assert not path.parent.exists()
    assert manager.get_record("m") is None


# ---------------------------------------------------------------------------
# install_ds4_model — a single-file model is an ordinary pinned download
# ---------------------------------------------------------------------------


async def test_a_single_file_ds4_model_downloads_at_its_pinned_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = [
        s
        for s in (ds4_model_for(e.repo_id, e.filename) for e in _ds4_entries(tmp_path))
        if s is not None and not s.is_split
    ]
    assert single, "this test needs a shipped single-file ds4 model"
    spec: Ds4ModelSpec = single[0]
    _record_every_pinned_build(tmp_path)  # DwarfStar already built: nothing to build
    calls: list[tuple[str, str, str, str, str | None]] = []

    async def download(
        _self: LocalModelManager,
        model_id: str,
        repo_id: str,
        filename: str,
        *,
        revision: str = "main",
        token: str | None = None,
        **_k: object,
    ) -> str:
        calls.append((model_id, repo_id, filename, revision, token))
        return "record"

    monkeypatch.setattr(LocalModelManager, "download_model", download)
    manager = LocalModelManager(tmp_path / "models")
    result = await install_ds4_model(manager, "m", spec, tmp_path, token="hf_t")
    assert result == "record"
    assert calls == [("m", spec.repo_id, spec.files[0], spec.revision, "hf_t")]


async def test_a_ds4_model_is_not_downloaded_where_dwarfstar_cannot_be_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _a_ds4_entry(tmp_path)
    spec = ds4_model_for(entry.repo_id, entry.filename)
    assert spec is not None
    monkeypatch.setattr(sys, "platform", "linux")

    async def download(*_a: object, **_k: object) -> None:
        raise AssertionError("nothing may be downloaded without DwarfStar")

    monkeypatch.setattr(LocalModelManager, "download_model", download)
    monkeypatch.setattr(LocalModelManager, "produce_model", download)
    with pytest.raises(DownloadError, match="Apple Silicon"):
        await install_ds4_model(LocalModelManager(tmp_path / "models"), "m", spec, tmp_path)


@pytest.mark.parametrize("on_main_build", [True, False])
async def test_a_ds4_model_downloads_without_building_once_every_build_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_main_build: bool
) -> None:
    entries = _ds4_entries(tmp_path)
    if not on_main_build:
        entries = _entries_on_another_build(tmp_path)
    specs = [ds4_model_for(e.repo_id, e.filename) for e in entries]
    singles = [(e, s) for e, s in zip(entries, specs, strict=True) if s and not s.is_split]
    assert singles, "this test needs a single-file model on the wanted build"
    entry, spec = singles[0]
    assert (spec.build == DS4_MAIN_BUILD) is on_main_build
    _record_every_pinned_build(tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")  # any build attempt would fail

    async def download(_self: LocalModelManager, model_id: str, *_a: object, **_k: object) -> str:
        return model_id

    monkeypatch.setattr(LocalModelManager, "download_model", download)
    manager = LocalModelManager(tmp_path / "models")
    assert await install_ds4_model(manager, entry.name, spec, tmp_path) == entry.name


@pytest.mark.parametrize("on_main_build", [True, False])
async def test_installing_a_ds4_model_installs_every_dwarfstar_build_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_main_build: bool
) -> None:
    """A model on the main build still needs the ergo build installed, and vice versa (D43)."""
    entries = _ds4_entries(tmp_path)
    if not on_main_build:
        entries = _entries_on_another_build(tmp_path)
    entry = next(
        e
        for e in entries
        if (ds4_build_for(e.repo_id, e.filename) == DS4_MAIN_BUILD) is on_main_build
    )
    spec = ds4_model_for(entry.repo_id, entry.filename)
    assert spec is not None
    own = _record_build(tmp_path, spec.build.branch, spec.build.commit)  # only the model's own
    monkeypatch.setattr(sys, "platform", "linux")

    async def download(*_a: object, **_k: object) -> None:
        raise AssertionError("nothing may be downloaded before every DwarfStar build is installed")

    monkeypatch.setattr(LocalModelManager, "download_model", download)
    monkeypatch.setattr(LocalModelManager, "produce_model", download)
    with pytest.raises(DownloadError, match="Apple Silicon"):
        await install_ds4_model(LocalModelManager(tmp_path / "models"), "m", spec, tmp_path)
    assert own.is_file()


# ---------------------------------------------------------------------------
# Amazon Ergo (its own DwarfStar build, no MTP, on/off reasoning)
# ---------------------------------------------------------------------------


def _ergo_entries(kodo_dir: Path) -> list[object]:
    entries = [e for e in _ds4_entries(kodo_dir) if e.base_llm in DS4_ERGO_REASONING_FAMILY]
    assert entries, "these tests need the shipped Amazon Ergo DwarfStar entry"
    return entries


def test_ergo_runs_on_a_dwarfstar_build_other_than_main(tmp_path: Path) -> None:
    """Only DwarfStar's ergo branch loads Ergo; main falls back to DeepSeek's validator."""
    for entry in _ergo_entries(tmp_path):
        assert ds4_build_for(entry.repo_id, entry.filename) != DS4_MAIN_BUILD, entry.name


def test_ergo_streams_and_never_launches_with_flags_its_loader_refuses(tmp_path: Path) -> None:
    """Ergo's open refuses ``--mtp-model`` and ``--dspark``; it has no MTP layer for ``--mtp``.

    Resident needs about 340 GiB of GPU budget, so every entry streams.
    """
    unwanted = {"--mtp", "--mtp-model", "--dspark", "--mtp-exact-sampling", "--vision"}
    for entry in _ergo_entries(tmp_path):
        assert not entry.mtp_supported and DS4_MTP_KNOB not in entry.knobs, entry.name
        args = resolve_default_profile_args(tmp_path, entry)
        assert "--ssd-streaming" in args, entry.name
        assert not unwanted & set(args), entry.name
        for knob in entry.knobs:
            assert not unwanted & knob_owned_flags(knob), (entry.name, knob.id)


def test_ergo_context_stops_where_a_128gb_mac_keeps_a_working_expert_cache(
    tmp_path: Path,
) -> None:
    """Measured: 256K leaves 347 cached expert pairs, 512K 9, and 1M doesn't start."""
    for entry in _ergo_entries(tmp_path):
        context = next(k for k in entry.knobs if "--ctx" in knob_owned_flags(k))
        sizes = [int(o.llama_args["--ctx"]) for o in context.options]
        assert max(sizes) == 262_144, entry.name
        default = context.option(entry.knob_defaults.get(context.id, context.resolved_default()))
        assert default is not None and default.llama_args == {"--ctx": "65536"}, entry.name
