"""Behavior tests for :mod:`kodo.__main__` — the ``python -m kodo`` CLI.

Nothing is stubbed out except ``kodo_user_dir``: the CLI is driven through its
real ``main(argv)`` against the **packaged** agent files and the **live** local
and cloud registries, so these tests fail if a shipped agent stops rendering, a
registry lookup regresses, or the OpenAI tools payload drifts from what
:class:`~kodo.llms.llamacpp.LlamaPlugin` actually sends. Redirecting
``kodo_user_dir`` at a ``tmp_path`` keeps the local-registry half hermetic —
the developer's own ``~/.kodo/etc/local-llm-registry.json`` must not decide
which ``LLM_ID``\\ s resolve here.

Model ids and agent names are read off the live registries rather than
hardcoded (see the repo's spec-driven-tests rule); the few structural
assumptions that cannot be derived are pinned by a loud ``assert`` in
:func:`_pin_assumptions`.
"""

from __future__ import annotations

import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

import kodo.__main__ as main_mod
import kodo.agents as subagents_pkg
from kodo.agents import (
    KIND_AGENT,
    KIND_SUBAGENT,
    PACKAGED_AGENTS_DIR,
    RULE_VAGUE_QUALIFIER,
    SHARED_SUBAGENTS_DIRNAME,
    AgentLoadError,
    AgentRegistry,
    copy_sources,
)
from kodo.llms import LocalLLMEntry, add_local_entry, get_cloud_registry, get_local_registry
from kodo.llms.llamacpp import build_openai_tools
from kodo.project import kodo_user_dir
from kodo.runtime import agent_tool_specs

_REAL_AGENTS_DIR = Path(subagents_pkg.__file__).parent

# The agent used wherever one concrete name is clearer than a parametrized sweep.
_PINNED_AGENT = "kodo_guide"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def kodo_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI's ``kodo_user_dir()`` at an empty ``tmp_path``."""
    home = tmp_path / "kodo-home"
    home.mkdir()
    monkeypatch.setattr(main_mod, "kodo_user_dir", lambda: home)
    return home


def _local_id(kodo_home: Path) -> str:
    """A real local-registry name, read off the live registry."""
    return sorted(get_local_registry(kodo_home))[0]


def _cloud_id() -> str:
    """A real cloud ``model_id``, read off the live registry."""
    return sorted(
        e.model_id for models in get_cloud_registry(kodo_user_dir()).values() for e in models
    )[0]


def _agent_names() -> list[str]:
    """Every packaged agent's frontmatter name, in sorted order."""
    return sorted(a.name for a in AgentRegistry(_REAL_AGENTS_DIR).all_agents())


def _rendered(agent_name: str) -> str:
    """The prompt the CLI must reproduce, straight from the real registry."""
    return AgentRegistry(_REAL_AGENTS_DIR).get(agent_name, autonomous=False).system_prompt


def _oai_tools(agent_name: str) -> list[dict[str, object]]:
    """The tools payload the CLI must reproduce, straight from production plumbing.

    Goes through ``agent_tool_specs`` — the same join the engine uses — so the
    per-agent expansions (one ``run_subagent_<name>`` per invocable sub-agent, a
    ``return_result`` bound to this agent's output schema) are covered too, not
    just the static catalog lookups.
    """
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    agent = registry.get(agent_name, autonomous=False)
    return build_openai_tools(agent_tool_specs(registry, agent))


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Invoke ``main(argv)`` and return ``(exit_code, stdout, stderr)``."""
    code = main_mod.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _pin_assumptions() -> None:
    """Fail loudly if this module's structural assumptions stop holding."""
    assert get_cloud_registry(kodo_user_dir()), (
        "cloud registry is empty — _cloud_id() has nothing to return"
    )
    assert _PINNED_AGENT in _agent_names(), (
        f"agent {_PINNED_AGENT!r} no longer ships; pick another pinned agent"
    )


def test_module_targets_the_packaged_agents() -> None:
    """The CLI must read the installed agent files, not a copy or a fixture."""
    _pin_assumptions()
    assert PACKAGED_AGENTS_DIR == _REAL_AGENTS_DIR


# ---------------------------------------------------------------------------
# --system-prompt: the happy path
# ---------------------------------------------------------------------------


def test_prints_the_rendered_prompt_for_a_local_id(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", _local_id(kodo_home))
    assert code == 0
    assert err == ""
    assert out == f"{_rendered(_PINNED_AGENT)}\n"


def test_prints_the_rendered_prompt_for_a_cloud_model_id(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "-p", _PINNED_AGENT, "-m", _cloud_id())
    assert code == 0
    assert err == ""
    assert out == f"{_rendered(_PINNED_AGENT)}\n"


@pytest.mark.parametrize("agent_name", _agent_names())
def test_every_packaged_agent_renders(
    agent_name: str, kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A newly added agent whose prompt fails to render must fail here."""
    code, out, _ = _run(capsys, "--system-prompt", agent_name, "--model", _cloud_id())
    assert code == 0
    assert out == f"{_rendered(agent_name)}\n"


def test_local_and_cloud_ids_render_the_same_prompt(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Today's invariant: no plugin appends anything model-specific.

    ``--model`` is validated but does not change a byte of the output. Per-LLM
    prompt variation is planned (see the module docstring) — when it lands, this
    test is the one that must be *replaced* with per-model expectations, not
    quietly deleted.
    """
    local_id = _local_id(kodo_home)
    _, local_out, _ = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", local_id)
    _, cloud_out, _ = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", _cloud_id())
    assert local_out == cloud_out


def test_output_is_the_fully_rendered_prompt_not_a_raw_file(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every ``{SHARED:…}`` block expanded, no token of any kind left behind."""
    _, out, _ = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", _cloud_id())
    for name in ("security", "working_rules"):
        block = (_REAL_AGENTS_DIR / f"shared_{name}.md").read_text(encoding="utf-8").strip()
        assert block in out, name
    assert "{SHARED:" not in out
    assert "{PLACEHOLDER" not in out


@pytest.mark.parametrize("agent_name", _agent_names())
def test_prompt_never_describes_the_agents_tools(
    agent_name: str, kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tools are described only via the LLM ``tools`` argument, never the prompt.

    Guards the ``## Tools`` prompt section from being reintroduced — the CLI is
    the cheapest place to notice if it comes back (see doc/TOOLS.md §7).
    """
    _, out, _ = _run(capsys, "--system-prompt", agent_name, "--model", _cloud_id())
    assert "## Tools" not in out


@pytest.mark.parametrize("agent_name", _agent_names())
def test_only_interactive_top_level_agents_show_the_standing_instructions(
    agent_name: str, kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (kodo_home / "kodo.md").write_text("Answer in German.\n", encoding="utf-8")
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    agent = registry.get(agent_name)
    code, out, err = _run(capsys, "--system-prompt", agent_name, "--model", _cloud_id())
    assert (code, err) == (0, "")
    if agent.is_top_level and registry.is_interactive(agent_name):
        assert "\n\n### For all projects\nAnswer in German.\n\n" in out
    else:
        assert out == f"{_rendered(agent_name)}\n"


def test_an_old_manifest_is_neither_printed_nor_replaced(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kodo_md = kodo_home / "kodo.md"
    manifest = "# Kodo Project\n## Toolchain\n- python\n## Components\n## Settings overrides\n"
    kodo_md.write_text(manifest, encoding="utf-8")
    _, out, _ = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", _cloud_id())
    assert out == f"{_rendered(_PINNED_AGENT)}\n"
    assert kodo_md.read_text(encoding="utf-8") == manifest


def test_text_the_user_added_to_an_old_manifest_is_printed(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kodo_md = kodo_home / "kodo.md"
    text = "# Kodo Project\n## Toolchain\n- python\nUse uv.\n## Components\n## Settings overrides\n"
    kodo_md.write_text(text, encoding="utf-8")
    _, out, _ = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", _cloud_id())
    assert "### For all projects\nUse uv.\n\n" in out
    assert kodo_md.read_text(encoding="utf-8") == text


def test_an_unusable_kodo_md_is_reported_on_stderr(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (kodo_home / "kodo.md").mkdir()
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", _cloud_id())
    assert code == 0
    assert out == f"{_rendered(_PINNED_AGENT)}\n"
    assert str(kodo_home / "kodo.md") in err


def test_a_user_added_custom_entry_resolves(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--model`` goes through the live registry, not a hardcoded name list."""
    add_local_entry(
        kodo_home,
        LocalLLMEntry(
            name="my-own-box",
            kind="custom_server_url",
            description="An externally managed llama-server.",
            url="http://192.168.1.50:8042",
        ),
    )
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", "my-own-box")
    assert code == 0
    assert err == ""
    assert out == f"{_rendered(_PINNED_AGENT)}\n"


def test_a_user_added_custom_server_url_entry_is_the_default_model(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--model`` omitted falls back to the first installed local entry.

    A freshly created ``kodo_home`` has no hardcoded GGUF installed (nothing
    was ever downloaded into it), so a ``custom_server_url`` entry — always
    considered installed — is the only thing that can satisfy the default
    here without a real download.
    """
    add_local_entry(
        kodo_home,
        LocalLLMEntry(
            name="my-own-box",
            kind="custom_server_url",
            description="An externally managed llama-server.",
            url="http://192.168.1.50:8042",
        ),
    )
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT)
    assert code == 0
    assert err == ""
    assert out == f"{_rendered(_PINNED_AGENT)}\n"


def test_no_model_given_and_none_installed_exits_2(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pristine local registry (nothing downloaded, no custom entries) has no default."""
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT)
    assert code == 2
    assert out == ""
    assert "--model" in err


# ---------------------------------------------------------------------------
# --system-prompt: resolution errors
# ---------------------------------------------------------------------------


def test_unknown_llm_id_exits_2(kodo_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT, "--model", "no-such-model")
    assert code == 2
    assert out == ""
    assert "no-such-model" in err


def test_unknown_agent_exits_2(kodo_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "--system-prompt", "no-such-agent", "--model", _cloud_id())
    assert code == 2
    assert out == ""
    assert "no-such-agent" in err


def test_the_agent_is_resolved_before_the_llm_id(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both wrong reports the agent — the check order the CLI documents."""
    code, _, err = _run(capsys, "--system-prompt", "no-such-agent", "--model", "no-such-model")
    assert code == 2
    assert "no-such-agent" in err
    assert "no-such-model" not in err


def test_the_agent_is_resolved_before_the_missing_default_model(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unknown agent plus no ``--model`` (and nothing installed) still reports the agent."""
    code, _, err = _run(capsys, "--system-prompt", "no-such-agent")
    assert code == 2
    assert "no-such-agent" in err


# ---------------------------------------------------------------------------
# --tools: the happy path
# ---------------------------------------------------------------------------


def test_tools_prints_the_openai_payload_for_a_local_id(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "--tools", _PINNED_AGENT, "--model", _local_id(kodo_home))
    assert code == 0
    assert err == ""
    assert json.loads(out) == _oai_tools(_PINNED_AGENT)


def test_tools_prints_the_openai_payload_for_a_cloud_model_id(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "--tools", _PINNED_AGENT, "--model", _cloud_id())
    assert code == 0
    assert err == ""
    assert json.loads(out) == _oai_tools(_PINNED_AGENT)


@pytest.mark.parametrize("agent_name", _agent_names())
def test_tools_every_packaged_agent_renders(
    agent_name: str, kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A newly added agent whose tools fail to resolve must fail here."""
    code, out, _ = _run(capsys, "--tools", agent_name, "--model", _cloud_id())
    assert code == 0
    assert json.loads(out) == _oai_tools(agent_name)


def test_tools_payload_uses_the_openai_function_wrapper() -> None:
    """Every entry must carry the wire shape the OpenAI client expects."""
    for entry in _oai_tools(_PINNED_AGENT):
        assert entry["type"] == "function"
        function = entry["function"]
        assert isinstance(function, dict)
        assert set(function) == {"name", "description", "parameters"}


def test_tools_local_and_cloud_ids_render_the_same_payload(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Today's invariant: the OpenAI tools shape doesn't vary by ``--model``.

    ``--model`` is validated but does not change a byte of the output — see
    the module docstring for why the argument is kept anyway.
    """
    _, local_out, _ = _run(capsys, "--tools", _PINNED_AGENT, "--model", _local_id(kodo_home))
    _, cloud_out, _ = _run(capsys, "--tools", _PINNED_AGENT, "--model", _cloud_id())
    assert local_out == cloud_out


# ---------------------------------------------------------------------------
# --tools: resolution errors
# ---------------------------------------------------------------------------


def test_tools_unknown_llm_id_exits_2(kodo_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "--tools", _PINNED_AGENT, "--model", "no-such-model")
    assert code == 2
    assert out == ""
    assert "no-such-model" in err


def test_tools_unknown_agent_exits_2(kodo_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "--tools", "no-such-agent", "--model", _cloud_id())
    assert code == 2
    assert out == ""
    assert "no-such-agent" in err


def test_tools_the_agent_is_resolved_before_the_llm_id(
    kodo_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both wrong reports the agent — the check order the CLI documents."""
    code, _, err = _run(capsys, "--tools", "no-such-agent", "--model", "no-such-model")
    assert code == 2
    assert "no-such-agent" in err
    assert "no-such-model" not in err


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param([], id="no-flag"),
        pytest.param(["--system-prompt"], id="no-value"),
        pytest.param(["-p"], id="no-value-short"),
        pytest.param(["--tools"], id="tools-no-value"),
        pytest.param(
            ["--system-prompt", "kodo_guide", "--tools", "kodo_guide"],
            id="both-flags",
        ),
        pytest.param(["--bogus", "a", "b"], id="unknown-flag"),
        pytest.param(["--model", "claude-opus-5"], id="model-without-a-command"),
        pytest.param(["--system-prompt", "kodo_guide", "--model"], id="model-no-value"),
    ],
)
def test_bad_invocation_exits_via_argparse(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main_mod.main(argv)
    assert excinfo.value.code == 2


def test_parse_args_captures_the_agent_and_model() -> None:
    parsed = main_mod._parse_args(["--system-prompt", "some-agent", "--model", "some-model"])
    assert parsed.agent == "some-agent"
    assert parsed.model == "some-model"


def test_parse_args_accepts_the_short_flags() -> None:
    parsed = main_mod._parse_args(["-p", "some-agent", "-m", "some-model"])
    assert parsed.agent == "some-agent"
    assert parsed.model == "some-model"


def test_parse_args_tools_captures_the_agent_and_model() -> None:
    parsed = main_mod._parse_args(["--tools", "some-agent", "--model", "some-model"])
    assert parsed.agent == "some-agent"
    assert parsed.model == "some-model"


def test_parse_args_model_defaults_to_none() -> None:
    parsed = main_mod._parse_args(["--system-prompt", "some-agent"])
    assert parsed.model is None


# ---------------------------------------------------------------------------
# Piping
# ---------------------------------------------------------------------------


def test_piping_into_head_does_not_print_a_traceback(tmp_path: Path) -> None:
    """A closed pipe is normal usage for a ~100 KB dump, not a crash.

    Run as a real subprocess: the failure this guards against (the interpreter's
    shutdown flush raising ``BrokenPipeError`` after ``main`` returns) only
    happens in a genuine process teardown, so in-process mocking cannot see it.
    """
    src_root = Path(subagents_pkg.__file__).parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": str(src_root),
        # Hermetic: the local registry must not read the developer's own ~/.kodo.
        "HOME": str(tmp_path),
    }
    head = subprocess.run(
        f"{shlex.quote(sys.executable)} -m kodo --system-prompt {shlex.quote(_PINNED_AGENT)} "
        f"--model {shlex.quote(_cloud_id())} | head -1",
        shell=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert "Traceback" not in head.stderr
    assert "BrokenPipeError" not in head.stderr
    assert head.stderr == ""
    assert head.stdout.strip() != ""


# ---------------------------------------------------------------------------
# --install-skill TARGET (local-path dispatch, doc/SKILLS.md §2)
# ---------------------------------------------------------------------------


def _write_skill(directory: Path, description: str) -> Path:
    """Write ``directory/SKILL.md``. No frontmatter ``name`` — the skill's
    identity is *directory*'s own basename (doc/SKILLS.md §1), so the caller
    picks the name by picking the directory, same as installing by hand."""
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\ndescription: {description}\n---\n\nDo the thing.\n",
        encoding="utf-8",
    )
    return directory


@pytest.fixture
def skills_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI's ``kodo_skills_dir()`` at an empty ``tmp_path`` — a separate
    function object from ``kodo_user_dir()`` (both independently compute
    ``Path.home() / ".kodo"``), so it needs its own patch target."""
    home = tmp_path / "skills-home"
    monkeypatch.setattr(main_mod, "kodo_skills_dir", lambda: home)
    return home


def test_install_skill_installs_from_a_local_directory(
    tmp_path: Path, skills_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write_skill(tmp_path / "source" / "pdf", "Work with PDF files.")

    code, out, err = _run(capsys, "--install-skill", str(source))

    assert code == 0
    assert err == ""
    assert "Installed: pdf" in out
    assert (skills_home / "pdf" / "SKILL.md").is_file()


def test_install_skill_installs_from_a_direct_skill_md_path(
    tmp_path: Path, skills_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write_skill(tmp_path / "source" / "pdf", "Work with PDF files.")

    code, out, _ = _run(capsys, "--install-skill", str(source / "SKILL.md"))

    assert code == 0
    assert "Installed: pdf" in out
    assert (skills_home / "pdf" / "SKILL.md").is_file()


def test_install_skill_resolves_a_relative_local_path(
    tmp_path: Path,
    skills_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_skill(tmp_path / "source" / "pdf", "Work with PDF files.")
    monkeypatch.chdir(tmp_path)

    code, out, _ = _run(capsys, "--install-skill", "source/pdf")

    assert code == 0
    assert "Installed: pdf" in out
    assert (skills_home / "pdf" / "SKILL.md").is_file()


def test_install_skill_local_conflict_is_declined_without_yes(
    tmp_path: Path,
    skills_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _write_skill(tmp_path / "source" / "pdf", "New version.")
    _write_skill(skills_home / "pdf", "Old version.")
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    code, out, _ = _run(capsys, "--install-skill", str(source))

    assert code == 0
    assert "cancelled" in out.lower()
    assert (skills_home / "pdf" / "SKILL.md").read_text(encoding="utf-8").count("Old version.") == 1


def test_install_skill_local_conflict_overwrites_when_confirmed(
    tmp_path: Path,
    skills_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _write_skill(tmp_path / "source" / "pdf", "New version.")
    _write_skill(skills_home / "pdf", "Old version.")
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")

    code, out, _ = _run(capsys, "--install-skill", str(source))

    assert code == 0
    assert "Installed: pdf" in out
    assert "New version." in (skills_home / "pdf" / "SKILL.md").read_text(encoding="utf-8")


def test_install_skill_local_conflict_overwrites_with_yes_flag_and_no_prompt(
    tmp_path: Path, skills_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write_skill(tmp_path / "source" / "pdf", "New version.")
    _write_skill(skills_home / "pdf", "Old version.")

    code, out, _ = _run(capsys, "--install-skill", str(source), "--yes")

    assert code == 0
    assert "Installed: pdf" in out
    assert "New version." in (skills_home / "pdf" / "SKILL.md").read_text(encoding="utf-8")


def test_install_skill_local_path_that_does_not_exist_but_looks_local_is_an_error(
    tmp_path: Path, skills_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A nonexistent ``TARGET`` falls through to the git-repo branch, and a bad
    local-looking path (no scheme, no host) fails the clone with a clear error
    rather than something more confusing."""
    code, out, err = _run(capsys, "--install-skill", str(tmp_path / "does-not-exist"))

    assert code == 2
    assert "Error:" in err


def test_install_skill_unknown_url_target_is_not_treated_as_local(
    tmp_path: Path, skills_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A URL never resolves as an existing local path, so it still reaches the
    git-clone branch (and fails there, since it is unreachable)."""
    code, out, err = _run(capsys, "--install-skill", "https://example.invalid/whatever.git")

    assert code == 2
    assert "Error:" in err


# ---------------------------------------------------------------------------
# Hermetic home for the store-backed commands
# ---------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``Path.home()`` — and so ``~/.kodo`` and every store under it — at ``tmp_path``.

    ``kodo_user_dir``/``kodo_skills_dir``/``kodo_agents_dir`` each compute
    ``Path.home() / ".kodo"`` at call time, so redirecting ``HOME`` covers all
    three without patching any of them, and the developer's real ``~/.kodo``
    is never read or written.
    """
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home


def _skills_root(home: Path) -> Path:
    return home / ".kodo" / "skills"


def _agents_root(home: Path) -> Path:
    return home / ".kodo" / "agents"


def _answers(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Feed *answers* to ``input()`` in order; returns the prompts it was shown.

    Running out of answers raises ``EOFError``, exactly like a closed stdin.
    """
    queue = list(answers)
    prompts: list[str] = []

    def _input(prompt: str = "") -> str:
        prompts.append(prompt)
        if not queue:
            raise EOFError
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", _input)
    return prompts


def _no_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the command prompts at all."""

    def _input(prompt: str = "") -> str:
        raise AssertionError(f"unexpected prompt: {prompt!r}")

    monkeypatch.setattr("builtins.input", _input)


# ---------------------------------------------------------------------------
# --list-skills
# ---------------------------------------------------------------------------


def test_list_skills_with_no_user_skills_lists_only_the_shipped_ones(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "--list-skills")
    assert code == 0
    assert err == ""
    lines = out.splitlines()
    assert lines
    assert all(": [built-in] " in line for line in lines)


def test_list_skills_prints_usable_and_broken_skills(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_skill(_skills_root(home) / "pdf", "Work with PDF files.")
    broken = _skills_root(home) / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("junk, no frontmatter\n", encoding="utf-8")

    code, out, _ = _run(capsys, "--list-skills")

    assert code == 0
    lines = out.splitlines()
    assert "pdf: Work with PDF files." in lines
    assert any(line.startswith("broken: [broken] ") for line in lines)


# ---------------------------------------------------------------------------
# A closed pipe and ``python -m kodo``
# ---------------------------------------------------------------------------


class _ClosedPipe:
    """A stdout whose reader has gone away: every write raises ``BrokenPipeError``."""

    def __init__(self, fd: int) -> None:
        self.__fd = fd

    def write(self, text: str) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        raise BrokenPipeError

    def fileno(self) -> int:
        return self.__fd


def test_a_closed_stdout_exits_0_and_silences_further_output(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``| head`` closing early is normal usage: exit 0 and point stdout at devnull."""
    sink = tmp_path / "stdout.txt"
    fd = os.open(sink, os.O_WRONLY | os.O_CREAT)
    try:
        monkeypatch.setattr(sys, "stdout", _ClosedPipe(fd))
        assert main_mod.main(["--list-skills"]) == 0
        # The stdout descriptor now leads to devnull: nothing written to it lands.
        os.write(fd, b"after the pipe closed")
    finally:
        os.close(fd)
    assert sink.read_bytes() == b""


def test_running_the_package_as_a_script_exits_with_mains_code(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["kodo", "--list-skills"])
    with warnings.catch_warnings():
        # ``kodo.__main__`` is already imported by this module; runpy says so.
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_module("kodo", run_name="__main__")
    assert excinfo.value.code == 0
    assert ": [built-in] " in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Default model: the "installed" definition per entry kind
# ---------------------------------------------------------------------------


def test_an_existing_custom_file_entry_is_the_default_model(
    kodo_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"GGUF")
    add_local_entry(
        kodo_home,
        LocalLLMEntry(name="my-file", kind="custom_file", description="A GGUF.", path=str(gguf)),
    )
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT)
    assert code == 0
    assert err == ""
    assert out == f"{_rendered(_PINNED_AGENT)}\n"


def test_a_custom_file_entry_whose_file_is_gone_is_not_installed(
    kodo_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_local_entry(
        kodo_home,
        LocalLLMEntry(
            name="my-file",
            kind="custom_file",
            description="A GGUF.",
            path=str(tmp_path / "deleted.gguf"),
        ),
    )
    code, out, err = _run(capsys, "--system-prompt", _PINNED_AGENT)
    assert code == 2
    assert out == ""
    assert "--model" in err


class _ManagerWithOneDownload:
    """A local model manager reporting exactly one registry entry as downloaded."""

    def __init__(self, installed: str, path: Path) -> None:
        self.__installed = installed
        self.__path = path

    def get_model_path(self, model_id: str) -> Path | None:
        return self.__path if model_id == self.__installed else None


def test_a_downloaded_catalog_entry_is_the_default_model(
    kodo_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    downloaded = sorted(get_local_registry(kodo_home))[-1]
    manager = _ManagerWithOneDownload(downloaded, tmp_path / "model.gguf")
    monkeypatch.setattr(main_mod, "get_local_model_manager", lambda _kodo_dir: manager)

    code, out, err = _run(capsys, "--tools", _PINNED_AGENT)

    assert code == 0
    assert err == ""
    assert json.loads(out) == _oai_tools(_PINNED_AGENT)


# ---------------------------------------------------------------------------
# --install-skill TARGET: local-path failures
# ---------------------------------------------------------------------------


def test_install_skill_local_path_that_is_not_a_skill_exits_2(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    not_a_skill = tmp_path / "notes.txt"
    not_a_skill.write_text("hello\n", encoding="utf-8")

    code, out, err = _run(capsys, "--install-skill", str(not_a_skill))

    assert code == 2
    assert out == ""
    assert err.startswith("Error: ")
    assert not _skills_root(home).exists()


def test_install_skill_local_conflict_without_a_terminal_exits_2(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _write_skill(tmp_path / "source" / "pdf", "New version.")
    _write_skill(_skills_root(home) / "pdf", "Old version.")
    _answers(monkeypatch)  # stdin already at EOF

    code, out, err = _run(capsys, "--install-skill", str(source))

    assert code == 2
    assert "--yes" in err
    assert "Old version." in (_skills_root(home) / "pdf" / "SKILL.md").read_text(encoding="utf-8")


def test_install_skill_local_source_broken_while_confirming_exits_2(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The source is re-read for the overwrite, so a change during the prompt is caught."""
    source = _write_skill(tmp_path / "source" / "pdf", "New version.")
    _write_skill(_skills_root(home) / "pdf", "Old version.")

    def _break_source_then_confirm(_prompt: str = "") -> str:
        (source / "SKILL.md").write_text("junk, no frontmatter\n", encoding="utf-8")
        return "y"

    monkeypatch.setattr("builtins.input", _break_source_then_confirm)

    code, out, err = _run(capsys, "--install-skill", str(source))

    assert code == 2
    assert "Installed:" not in out
    assert err.startswith("Error: ")
    assert "Old version." in (_skills_root(home) / "pdf" / "SKILL.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# --install-skill URL: the repository flow (local ``file://`` repos, no network)
# ---------------------------------------------------------------------------

_requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not on PATH")


def _skill_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """A one-commit git repository holding *files* (relative path -> content)."""
    repo = tmp_path / "skillpack"
    repo.mkdir()
    for relpath, content in files.items():
        path = repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _commit_all(repo)
    return repo


def _commit_all(repo: Path) -> None:
    identity = ["-c", "user.email=test@example.com", "-c", "user.name=Test"]
    if not (repo / ".git").exists():
        subprocess.run(["git", *identity, "init", "--quiet"], cwd=repo, check=True)
    subprocess.run(["git", *identity, "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", *identity, "commit", "--quiet", "-m", "change"], cwd=repo, check=True)


def _skill_md(description: str) -> str:
    return f"---\ndescription: {description}\n---\n\nDo the thing.\n"


@pytest.fixture
def two_skill_repo(tmp_path: Path) -> Path:
    return _skill_repo(
        tmp_path,
        {
            "docx/SKILL.md": _skill_md("Work with Word files."),
            "pdf/SKILL.md": _skill_md("Work with PDF files."),
        },
    )


def _url(repo: Path) -> str:
    """A ``file://`` URL: never an existing local path, so it takes the repo branch."""
    return f"file://{repo}"


def _installed_skills(home: Path) -> set[str]:
    root = _skills_root(home)
    return {p.name for p in root.iterdir()} if root.is_dir() else set()


@_requires_git
def test_install_skill_repo_with_no_valid_skills_is_not_an_error(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _skill_repo(tmp_path, {"README.md": "not a skill\n"})

    code, out, err = _run(capsys, "--install-skill", _url(repo))

    assert code == 0
    assert err == ""
    assert out == f"No valid skills found in {_url(repo)}.\n"


@_requires_git
def test_install_skill_repo_with_yes_installs_everything_without_prompting(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _no_input(monkeypatch)

    code, out, err = _run(capsys, "--install-skill", _url(two_skill_repo), "-y")

    assert code == 0
    assert err == ""
    assert {"Installed: pdf", "Installed: docx"} <= set(out.splitlines())
    assert _installed_skills(home) == {"pdf", "docx"}


@_requires_git
def test_install_skill_repo_asks_per_skill_and_reprompts_on_a_bad_answer(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_skill(_skills_root(home) / "pdf", "Old version.")
    prompts = _answers(monkeypatch, "maybe", "n", "yes")

    code, out, _ = _run(capsys, "--install-skill", _url(two_skill_repo))

    assert code == 0
    assert "Please answer y, n, a (yes to all remaining), or q (quit)." in out
    assert "Installed: pdf" in out
    assert "Installed: docx" not in out
    assert _installed_skills(home) == {"pdf"}
    pdf_prompt = next(p for p in prompts if p.startswith("Install pdf:"))
    assert "already installed locally" in pdf_prompt
    docx_prompt = next(p for p in prompts if p.startswith("Install docx:"))
    assert "already installed locally" not in docx_prompt
    assert "Work with PDF files." in (_skills_root(home) / "pdf" / "SKILL.md").read_text(
        encoding="utf-8"
    )


@_requires_git
def test_install_skill_repo_all_answer_takes_every_remaining_skill(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prompts = _answers(monkeypatch, "a")

    code, _, _ = _run(capsys, "--install-skill", _url(two_skill_repo))

    assert code == 0
    assert len(prompts) == 1
    assert _installed_skills(home) == {"pdf", "docx"}


@_requires_git
def test_install_skill_repo_quit_installs_nothing(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _answers(monkeypatch, "y", "q")

    code, out, _ = _run(capsys, "--install-skill", _url(two_skill_repo))

    assert code == 0
    assert "Installation cancelled." in out
    assert _installed_skills(home) == set()


@_requires_git
def test_install_skill_repo_declining_everything_installs_nothing(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _answers(monkeypatch, "", "no")

    code, out, _ = _run(capsys, "--install-skill", _url(two_skill_repo))

    assert code == 0
    assert out.endswith("Nothing selected to install.\n")
    assert _installed_skills(home) == set()


@_requires_git
def test_install_skill_repo_without_a_terminal_exits_2(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _answers(monkeypatch)  # stdin already at EOF

    code, _, err = _run(capsys, "--install-skill", _url(two_skill_repo))

    assert code == 2
    assert "--yes" in err
    assert _installed_skills(home) == set()


@_requires_git
def test_install_skill_repo_reports_a_skill_removed_while_choosing(
    home: Path,
    two_skill_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The repo is cloned again to install, so a skill gone by then is reported, not faked."""

    def _remove_pdf_then_take_all(_prompt: str = "") -> str:
        shutil.rmtree(two_skill_repo / "pdf")
        _commit_all(two_skill_repo)
        return "a"

    monkeypatch.setattr("builtins.input", _remove_pdf_then_take_all)

    code, out, err = _run(capsys, "--install-skill", _url(two_skill_repo))

    assert code == 0
    assert "Installed: docx" in out
    assert f"Skipped (no longer found in {_url(two_skill_repo)}): pdf" in err
    assert _installed_skills(home) == {"docx"}


# ---------------------------------------------------------------------------
# --list-agents / --install-agent (doc/USER_AGENTS.md)
# ---------------------------------------------------------------------------


def _write_user_agent(root: Path, name: str, *, version: str = "2.0.0", body: str = "") -> None:
    """Write a top-level agent's two source files directly under *root*."""
    root.mkdir(parents=True, exist_ok=True)
    (root / f"agent_{name}.md").write_text(
        f"---\nname: {name}\nversion: {version}\ntools:\n  - read_file\n---\n"
        f"You are {name}.\n{body}\n",
        encoding="utf-8",
    )
    (root / f"{name}.json").write_text(
        json.dumps({"name": name, "description": f"The {name} agent."}), encoding="utf-8"
    )


def _write_user_subagent(root: Path, name: str, *, version: str = "1.5.0") -> None:
    """Write one sub-agent (prompt + contract) under *root*'s shared sub-agents directory."""
    directory = root / SHARED_SUBAGENTS_DIRNAME / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"subagent_{name}.md").write_text(
        f"---\nname: {name}\nversion: {version}\ntools:\n  - read_file\n  - return_result\n"
        f"---\nYou are {name}.\n\n## Purpose\n\nDoes the {name} job.\n",
        encoding="utf-8",
    )
    contract = {
        "name": name,
        "input_schema": {
            "shape": "raw",
            "schema": {
                "type": "object",
                "properties": {"instructions": {"type": "string", "description": "d"}},
                "required": ["instructions"],
            },
        },
        "output_schema": {
            "shape": "raw",
            "schema": {
                "type": "object",
                "properties": {"summary": {"type": "string", "description": "d"}},
                "required": ["summary"],
            },
        },
    }
    (directory / f"{name}.json").write_text(json.dumps(contract), encoding="utf-8")


@pytest.fixture
def agent_source(tmp_path: Path) -> Path:
    """A source directory offering one agent (``reviewer``) and one sub-agent (``auditor``)."""
    source = tmp_path / "agent-source"
    _write_user_agent(source, "reviewer")
    _write_user_subagent(source, "auditor")
    return source


def _raise_agent_load_error(*_args: object, **_kwargs: object) -> AgentRegistry:
    raise AgentLoadError("packaged agent kodo_guide is corrupt")


def test_list_agents_reports_an_empty_store(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "--list-agents")
    assert code == 0
    assert err == ""
    assert out == f"No user agents installed under {_agents_root(home)}.\n"


def test_list_agents_prints_healthy_and_broken_entries(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _agents_root(home)
    _write_user_agent(root / "reviewer", "reviewer")
    _write_user_subagent(root, "auditor")
    _write_user_agent(root / "sloppy", "sloppy", body="{SHARED:no_such_block}")

    code, out, _ = _run(capsys, "--list-agents")

    assert code == 0
    lines = [line.split() for line in out.splitlines()]
    assert [KIND_AGENT, "reviewer", "2.0.0"] in lines
    assert [KIND_SUBAGENT, "auditor", "1.5.0"] in lines
    sloppy = next(line for line in lines if line[1] == "sloppy")
    assert sloppy[:3] == [KIND_AGENT, "sloppy", "BROKEN:"]


def test_list_agents_exits_2_when_a_packaged_agent_fails_to_load(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(main_mod, "AgentRegistry", _raise_agent_load_error)

    code, out, err = _run(capsys, "--list-agents")

    assert code == 2
    assert out == ""
    assert "kodo_guide is corrupt" in err


def test_install_agent_installs_a_local_source_and_lists_it(
    home: Path,
    agent_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _no_input(monkeypatch)

    code, out, _ = _run(capsys, "--install-agent", str(agent_source))

    assert code == 0
    assert {"installed reviewer", "installed auditor"} <= set(out.splitlines())
    _, listed, _ = _run(capsys, "--list-agents")
    assert [KIND_AGENT, "reviewer", "2.0.0"] in [line.split() for line in listed.splitlines()]


def test_install_agent_from_a_missing_directory_exits_1(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, "--install-agent", str(tmp_path / "nowhere"))
    assert code == 1
    assert out.startswith("error: ")
    assert not _agents_root(home).exists() or not any(_agents_root(home).iterdir())


def test_install_agent_from_a_source_holding_no_agents_exits_1(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    code, out, _ = _run(capsys, "--install-agent", str(empty))
    assert code == 1
    assert "holds no agents" in out


def test_install_agent_with_nothing_installable_exits_1(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "reserved"
    _write_user_agent(source, "kodo_evil")

    code, out, _ = _run(capsys, "--install-agent", str(source))

    assert code == 1
    assert "kodo_evil" in out
    assert "SKIPPED:" in out
    assert not (_agents_root(home) / "kodo_evil").exists()


def test_install_agent_installs_the_good_entries_and_reports_the_skipped_one(
    home: Path, agent_source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_user_agent(agent_source, "kodo_evil")

    code, out, _ = _run(capsys, "--install-agent", str(agent_source))

    assert code == 0
    lines = out.splitlines()
    assert "installed reviewer" in lines
    assert any(line.startswith("skipped ") and "kodo_evil" in line for line in lines)


def _bump_reviewer(source: Path) -> None:
    _write_user_agent(source, "reviewer", version="3.0.0")


def _installed_reviewer_prompt(home: Path) -> str:
    return (_agents_root(home) / "reviewer" / "agent_reviewer.md").read_text(encoding="utf-8")


def test_install_agent_conflict_kept_on_request(
    home: Path,
    agent_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run(capsys, "--install-agent", str(agent_source))
    _bump_reviewer(agent_source)
    prompts = _answers(monkeypatch, "keep")

    code, out, _ = _run(capsys, "--install-agent", str(agent_source))

    assert code == 0
    assert len(prompts) == 1
    assert "Already installed:" in out
    assert "kept the installed reviewer" in out.splitlines()
    assert "version: 2.0.0" in _installed_reviewer_prompt(home)


def test_install_agent_conflict_replaced_on_request(
    home: Path,
    agent_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run(capsys, "--install-agent", str(agent_source))
    _bump_reviewer(agent_source)
    _answers(monkeypatch, "Replace")

    code, out, _ = _run(capsys, "--install-agent", str(agent_source))

    assert code == 0
    assert "installed reviewer" in out.splitlines()
    assert "version: 3.0.0" in _installed_reviewer_prompt(home)


def test_install_agent_conflict_replaced_without_asking_under_yes(
    home: Path,
    agent_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run(capsys, "--install-agent", str(agent_source))
    _bump_reviewer(agent_source)
    _no_input(monkeypatch)

    code, _, _ = _run(capsys, "--install-agent", str(agent_source), "--yes")

    assert code == 0
    assert "version: 3.0.0" in _installed_reviewer_prompt(home)


def test_install_agent_source_vanishing_mid_install_exits_1(
    home: Path,
    agent_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run(capsys, "--install-agent", str(agent_source))
    _bump_reviewer(agent_source)

    def _delete_source_then_replace(_prompt: str = "") -> str:
        shutil.rmtree(agent_source)
        return "replace"

    monkeypatch.setattr("builtins.input", _delete_source_then_replace)

    code, out, _ = _run(capsys, "--install-agent", str(agent_source))

    assert code == 1
    assert out.splitlines()[-1].startswith("error: ")
    assert "version: 2.0.0" in _installed_reviewer_prompt(home)


def test_install_agent_that_installs_but_cannot_load_exits_1(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each file parses on its own, but the registry refuses the bundle as a whole."""
    source = tmp_path / "sloppy-source"
    _write_user_agent(source, "sloppy", body="{SHARED:no_such_block}")

    code, out, _ = _run(capsys, "--install-agent", str(source))

    assert code == 1
    assert "installed sloppy" in out
    assert "Installed, but Kōdo cannot load:" in out
    assert "  sloppy: " in out


def test_install_agent_exits_1_when_the_registry_cannot_load_afterwards(
    home: Path,
    agent_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(main_mod, "AgentRegistry", _raise_agent_load_error)

    code, out, _ = _run(capsys, "--install-agent", str(agent_source))

    assert code == 1
    assert "installed reviewer" in out
    assert out.splitlines()[-1] == "error: packaged agent kodo_guide is corrupt"


# ---------------------------------------------------------------------------
# --copy-agent (doc/AGENT_BUILDER.md §3)
# ---------------------------------------------------------------------------


def _copyable_subagent() -> str:
    """A copyable built-in sub-agent with a critic, so a copy has two members."""
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    for source in copy_sources():
        if source.kind == KIND_SUBAGENT and registry.get(source.name).critic:
            return source.name
    raise AssertionError("this test assumes a copyable built-in sub-agent with a critic ships")


def _copy_names(source: str) -> tuple[str, str]:
    critic = AgentRegistry(_REAL_AGENTS_DIR).get(source).critic
    return "acme_" + source.removeprefix("kodo_"), "acme_" + critic.removeprefix("kodo_")


def test_copy_agent_requires_a_prefix(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main_mod.main(["--copy-agent", _copyable_subagent()])
    assert exc.value.code == 2
    assert "--copy-agent requires --prefix" in capsys.readouterr().err


def test_copy_agent_copies_the_closure_and_it_loads(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _copyable_subagent()
    copy, critic = _copy_names(source)
    _no_input(monkeypatch)

    code, out, _ = _run(capsys, "--copy-agent", source, "--prefix", "acme_")

    assert code == 0
    lines = out.splitlines()
    assert f"subagent  {source} -> {copy}" in lines
    assert f"copied {copy}" in lines
    assert f"copied {critic}" in lines
    assert (_agents_root(home) / "subagents" / copy / f"subagent_{copy}.md").is_file()


def test_copy_agent_refusal_exits_1(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(capsys, "--copy-agent", _copyable_subagent(), "--prefix", "kodo_")
    assert code == 1
    assert out.startswith("error: ")
    assert not _agents_root(home).exists()


def test_copy_agent_conflict_kept_on_request(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _copyable_subagent()
    copy, critic = _copy_names(source)
    _run(capsys, "--copy-agent", source, "--prefix", "acme_")
    prompt = _agents_root(home) / "subagents" / copy / f"subagent_{copy}.md"
    prompt.write_text(prompt.read_text(encoding="utf-8") + "\nMine.\n", encoding="utf-8")
    prompts = _answers(monkeypatch, "keep")

    code, out, _ = _run(capsys, "--copy-agent", source, "--prefix", "acme_")

    assert code == 0
    assert len(prompts) == 1
    assert "Already installed:" in out
    assert f"kept the installed {copy}" in out.splitlines()
    assert f"kept the installed {critic}" in out.splitlines()
    assert "Mine." in prompt.read_text(encoding="utf-8")


def test_copy_agent_conflict_replaced_without_asking_under_yes(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _copyable_subagent()
    copy, _ = _copy_names(source)
    _run(capsys, "--copy-agent", source, "--prefix", "acme_")
    prompt = _agents_root(home) / "subagents" / copy / f"subagent_{copy}.md"
    prompt.write_text(prompt.read_text(encoding="utf-8") + "\nMine.\n", encoding="utf-8")
    _no_input(monkeypatch)

    code, out, _ = _run(capsys, "--copy-agent", source, "--prefix", "acme_", "--yes")

    assert code == 0
    assert f"copied {copy}" in out.splitlines()
    assert "Mine." not in prompt.read_text(encoding="utf-8")


def test_copy_agent_that_copies_but_cannot_load_exits_1(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A kept member that no longer fits the fresh copy makes the set fail to load."""
    source = _copyable_subagent()
    copy, critic = _copy_names(source)
    critic_dir = _agents_root(home) / "subagents" / critic
    _write_user_subagent(_agents_root(home), critic)
    _answers(monkeypatch, "keep")

    code, out, _ = _run(capsys, "--copy-agent", source, "--prefix", "acme_")

    assert critic_dir.is_dir()
    assert code == 1
    assert "Copied, but Kōdo cannot load:" in out
    assert f"  {copy}: " in out


def test_copy_agent_exits_1_when_the_registry_cannot_load_afterwards(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(main_mod, "AgentRegistry", _raise_agent_load_error)

    code, out, _ = _run(capsys, "--copy-agent", _copyable_subagent(), "--prefix", "acme_")

    assert code == 1
    assert out.splitlines()[-1] == "error: packaged agent kodo_guide is corrupt"


# ---------------------------------------------------------------------------
# --validate-agent (doc/AGENT_BUILDER.md §5.5)
# ---------------------------------------------------------------------------


def test_validate_agent_reports_a_loading_agent_and_exits_0(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _agents_root(home)
    _write_user_agent(root / "helper", "helper", body="You may help. Twice.")

    code, out, _ = _run(capsys, "--validate-agent", "helper")

    assert code == 0
    lines = out.splitlines()
    assert lines[0] == f"{KIND_AGENT} helper"
    assert "load: ok" in lines
    assert any(RULE_VAGUE_QUALIFIER in line for line in lines)
    assert lines[-1].endswith("warnings")


def test_validate_agent_exits_1_for_an_agent_that_does_not_load(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _agents_root(home)
    _write_user_agent(root / "sloppy", "sloppy", body="{SHARED:no_such_block}")

    code, out, _ = _run(capsys, "--validate-agent", "sloppy", "--json")

    assert code == 1
    report = json.loads(out)
    assert report["name"] == "sloppy"
    assert report["load"] == "error"
    assert "no_such_block" in report["error"]


def test_validate_agent_json_is_the_report_payload(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    builtin = copy_sources()[0].name

    code, out, _ = _run(capsys, "--validate-agent", builtin, "--json")

    assert code == 0
    report = json.loads(out)
    assert report["name"] == builtin
    assert report["load"] == "ok"
    assert set(report) == {"name", "kind", "load", "error", "path", "findings"}


def test_validate_agent_of_an_unknown_name_exits_2(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "--validate-agent", "nobody")
    assert code == 2
    assert "nobody" in err


def test_validate_agent_exits_2_when_a_packaged_agent_fails_to_load(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(main_mod, "AgentRegistry", _raise_agent_load_error)
    code, _, err = _run(capsys, "--validate-agent", "nobody")
    assert code == 2
    assert "corrupt" in err
