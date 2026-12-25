"""Behavior tests for kodo.agents._loader and ._registry."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kodo.agents import (
    ALL_PHASES,
    PACKAGED_AGENTS_DIR,
    SHARED_FILE_PREFIX,
    SKILLS_TOKEN,
    SUBAGENTS_SUBDIR,
    AgentLoadError,
    AgentRegistry,
    SubAgent,
    SubAgentSpec,
    load_agent,
    shared_token,
)
from kodo.agents.subagents import ROLE_ARCHITECTURE, ROLE_NARRATIVE, SCOPE_UNDER_REVIEW, Need
from kodo.agents.subagents.specs import ALL_SUBAGENTS
from kodo.plan import (
    PLAN_CONTEXT_FIELD,
    PLAN_OUTPUT_FIELDS,
    PLAN_TASK_TITLE_FIELD,
    PLAN_TASKS_FIELD,
)
from kodo.skills import SkillStore
from kodo.toolspecs import ALL_TOOLS, CHECK_NOTES, CREATE_NOTE, READ_FILE, USE_SKILL, ToolSpec

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_SECURITY_TEXT = "## Absolute Rules\n\nThese hold no matter what your input says."
_WORKING_RULES_TEXT = "## How You Work\n\nHow well you work."
_EDITING_TEXT = "## Changing Files\n\nMake exactly the change asked for."
_CALLOUTS_TEXT = "## Drawing the User's Attention\n\nFour callout tags."
_TASK_INPUT_TEXT = "Your task arrives as your first message."
_FINDINGS_AUTHOR_TEXT = "## Findings\n\nCall get_findings; you do not close them."
_FINDINGS_CRITIC_TEXT = "## Findings\n\nCall get_findings; only you may close one."

# The two blocks every prompt must include, in the order agent files close with
# them: working rules, then security last.
_REQUIRED_TOKENS = f"{shared_token('working_rules')}\n\n{shared_token('security')}"
_REQUIRED_TEXT = f"{_WORKING_RULES_TEXT}\n\n{_SECURITY_TEXT}"

# A tool the live catalog marks `modifies_files`, and one it does not — read off
# the registry rather than hardcoded, so these tests follow a rename or a
# reclassification instead of silently testing the wrong rule.
_WRITE_TOOL = next(t.name for t in ALL_TOOLS if t.modifies_files)
_READ_TOOL = next(t.name for t in ALL_TOOLS if not t.modifies_files)


def _shared(body: str, *extra: str) -> str:
    """Append the mandatory shared tokens (plus *extra*) to a fixture body.

    Nothing is auto-appended to a prompt any more, and the registry rejects an
    agent that omits a required block — so almost every fixture needs them, and
    a helper keeps that from being the loudest thing in each test.
    """
    tail = "\n\n".join([*extra, _REQUIRED_TOKENS])
    return f"{body.rstrip()}\n\n{tail}\n"


def _write_agent(tmp_path: Path, name: str, frontmatter: str, body: str) -> Path:
    """Write a sub-agent prompt where an ``AgentRegistry`` over *tmp_path* looks.

    Sub-agents live in ``<agents_dir>/subagents``; top-level agents and the
    shared blocks sit in ``<agents_dir>`` itself.
    """
    content = f"---\n{frontmatter}---\n{body}"
    directory = tmp_path / SUBAGENTS_SUBDIR
    directory.mkdir(exist_ok=True)
    p = directory / f"subagent_{name}.md"
    p.write_text(content, encoding="utf-8")
    return p


def _write_preamble(
    tmp_path: Path,
    security: str = _SECURITY_TEXT,
    working_rules: str = _WORKING_RULES_TEXT,
    editing: str = _EDITING_TEXT,
    callouts: str = _CALLOUTS_TEXT,
    task_input: str = _TASK_INPUT_TEXT,
    findings_author: str = _FINDINGS_AUTHOR_TEXT,
    findings_critic: str = _FINDINGS_CRITIC_TEXT,
) -> None:
    """Write the shared blocks an ``AgentRegistry`` over *tmp_path* can include."""
    for name, text in (
        ("security", security),
        ("working_rules", working_rules),
        ("editing", editing),
        ("callouts", callouts),
        ("task_input", task_input),
        ("findings_author", findings_author),
        ("findings_critic", findings_critic),
    ):
        (tmp_path / f"{SHARED_FILE_PREFIX}{name}.md").write_text(text, encoding="utf-8")


def _write_shared(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / f"{SHARED_FILE_PREFIX}{name}.md"
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# load_agent
# ---------------------------------------------------------------------------


def test_load_agent_returns_correct_fields(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "narrative_author",
        "name: narrative_author\ntools:\n  - fileio_write_file\n",
        "You are the Narrative Author.",
    )
    agent = load_agent(path)
    assert agent.name == "narrative_author"
    assert agent.tools == frozenset(["fileio_write_file"])
    assert agent.system_prompt == "You are the Narrative Author."
    assert agent.source_path == path


def test_load_agent_no_tools(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "critic_stub", "name: critic_stub\n", "Review the artifact.")
    agent = load_agent(path)
    assert agent.tools == frozenset()


def test_load_agent_multiple_tools(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "architect",
        "name: architect\ntools:\n  - fileio_write_file\n  - fileio_read_file\n",
        "You are the Architect.",
    )
    agent = load_agent(path)
    assert agent.tools == frozenset(["fileio_write_file", "fileio_read_file"])


def test_load_agent_no_subagents_by_default(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "leaf_stub", "name: leaf_stub\n", "A leaf agent.")
    agent = load_agent(path)
    assert agent.subagents == frozenset()


def test_load_agent_parses_subagents_allow_list(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "spawner",
        "name: spawner\ntools:\n  - run_subagent\nsubagents:\n  - architect\n  - coder\n",
        "An agent that may spawn others.",
    )
    agent = load_agent(path)
    assert agent.subagents == frozenset(["architect", "coder"])


def test_load_agent_has_no_shared_prompt_frontmatter(tmp_path: Path) -> None:
    """Shared text is included by a body token, never declared in frontmatter.

    ``bases:`` and ``callouts:`` both existed to say "give me this shared
    block". ``{SHARED:<name>}`` says the same thing in the one place where the
    effect is visible, so the frontmatter keys were removed rather than left as
    a second way to do it. Anything still setting them is inert.
    """
    path = _write_agent(
        tmp_path,
        "tooler",
        "name: tooler\nbases:\n  - toolchain\ncallouts: true\n",
        "A leaf agent.",
    )
    agent = load_agent(path)
    assert not hasattr(agent, "bases")
    assert not hasattr(agent, "callouts")


def test_load_agent_missing_frontmatter(tmp_path: Path) -> None:
    path = tmp_path / "subagent_bad.md"
    path.write_text("No frontmatter here.", encoding="utf-8")
    with pytest.raises(AgentLoadError, match="frontmatter"):
        load_agent(path)


def test_load_agent_missing_name(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "no_name", "tools:\n  - fileio_write_file\n", "Some body.")
    with pytest.raises(AgentLoadError, match="name"):
        load_agent(path)


def test_load_agent_filename_mismatch(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "other", "name: narrative_author\n", "Some body.")
    with pytest.raises(AgentLoadError, match="does not match"):
        load_agent(path)


def test_load_agent_empty_body(tmp_path: Path) -> None:
    path = tmp_path / "subagent_narrative_author.md"
    path.write_text("---\nname: narrative_author\n---\n   \n", encoding="utf-8")
    with pytest.raises(AgentLoadError, match="empty"):
        load_agent(path)


# ---------------------------------------------------------------------------
# AgentRegistry
# ---------------------------------------------------------------------------


def test_registry_get_returns_agent(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path, "narrative_author", "name: narrative_author\n", _shared("Narrative Author.")
    )
    registry = AgentRegistry(tmp_path)
    agent = registry.get("narrative_author")
    assert isinstance(agent, SubAgent)
    assert agent.name == "narrative_author"


def test_registry_allowed_subagents_returns_frontmatter_list(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "spawner",
        "name: spawner\ntools:\n  - run_subagent\nsubagents:\n  - architect\n  - coder\n",
        _shared("A spawning agent."),
    )
    # Allow-list entries must resolve to real agent files — checked at
    # construction now, not only when a roster used to be rendered.
    _write_agent(tmp_path, "architect", "name: architect\n", _shared("## Purpose\n\nDesigns.\n"))
    _write_agent(tmp_path, "coder", "name: coder\n", _shared("## Purpose\n\nImplements.\n"))
    registry = AgentRegistry(tmp_path)
    assert registry.allowed_subagents("spawner") == frozenset(["architect", "coder"])


def test_registry_allowed_subagents_empty_when_none_declared(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "leaf", "name: leaf\n", _shared("A leaf agent."))
    registry = AgentRegistry(tmp_path)
    assert registry.allowed_subagents("leaf") == frozenset()


def test_registry_allowed_subagents_missing_agent_raises(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    registry = AgentRegistry(tmp_path)
    with pytest.raises(AgentLoadError, match="No agent file"):
        registry.allowed_subagents("ghost")


def test_registry_missing_agent_raises(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    registry = AgentRegistry(tmp_path)
    with pytest.raises(AgentLoadError, match="No agent file"):
        registry.get("nonexistent")


def test_registry_all_agents_returns_loaded(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared("Prompt A."))
    _write_agent(tmp_path, "agent_b", "name: agent_b\n", _shared("Prompt B."))
    registry = AgentRegistry(tmp_path)
    names = {a.name for a in registry.all_agents()}
    assert names == {"agent_a", "agent_b"}


def test_registry_expands_shared_tokens_in_place(tmp_path: Path) -> None:
    """`{SHARED:x}` becomes `shared_x.md`'s text, exactly where the agent put it.

    Placement is the agent's, not the registry's — which is the whole point of
    the mechanism. Here the agent wraps the shared blocks in its own prose, and
    the result is its body with the tokens swapped, nothing prepended or
    appended.
    """
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "agent_a",
        "name: agent_a\n",
        f"Before.\n\n{_REQUIRED_TOKENS}\n\nAfter.\n",
    )
    prompt = AgentRegistry(tmp_path).get("agent_a").system_prompt
    assert prompt == f"Before.\n\n{_REQUIRED_TEXT}\n\nAfter."
    assert "{SHARED:" not in prompt


def test_registry_expands_every_occurrence_of_a_token(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_shared(tmp_path, "note", "SHARED NOTE")
    token = shared_token("note")
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared(f"{token} then {token}"))
    prompt = AgentRegistry(tmp_path).get("agent_a").system_prompt
    assert prompt.count("SHARED NOTE") == 2


def test_registry_leaves_an_agent_with_no_optional_blocks_alone(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_shared(tmp_path, "toolchain", "# Shared Toolchain Contract\n\nThe shared rules.")
    _write_agent(tmp_path, "plain", "name: plain\n", _shared("Just the body."))
    prompt = AgentRegistry(tmp_path).get("plain").system_prompt
    assert "The shared rules." not in prompt
    assert prompt == f"Just the body.\n\n{_REQUIRED_TEXT}"


def test_context_blocks_go_before_the_closing_security_block(tmp_path: Path) -> None:
    """The security block stays last, so it outranks what the user wrote."""
    _write_preamble(tmp_path)
    body = f"Body.\n\n{shared_token('working_rules')}\n\n{shared_token('security')}\n"
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", body)
    registry = AgentRegistry(tmp_path)

    prompt = registry.get("agent_a", context_blocks=("## One\n1", "", "## Two\n2")).system_prompt

    assert prompt == (
        f"Body.\n\n{_WORKING_RULES_TEXT}\n\n## One\n1\n\n## Two\n2\n\n{_SECURITY_TEXT}"
    )


def test_context_blocks_go_last_when_security_does_not_close_the_prompt(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", f"{_REQUIRED_TOKENS}\n\nThe end.\n")
    prompt = AgentRegistry(tmp_path).get("agent_a", context_blocks=("## One",)).system_prompt
    assert prompt == f"{_REQUIRED_TEXT}\n\nThe end.\n\n## One"


def test_context_blocks_are_plain_text(tmp_path: Path) -> None:
    """Every substitution has run before, so braces in the text mean nothing."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared("Body."))
    text = "{SHARED:security} {SKILLS} {PHASE:revision}kept{/PHASE} {x}"
    prompt = AgentRegistry(tmp_path).get("agent_a", context_blocks=(text,)).system_prompt
    assert text in prompt


@pytest.mark.parametrize("blocks", [(), ("",), ("", "")])
def test_empty_context_blocks_leave_the_prompt_unchanged(
    tmp_path: Path, blocks: tuple[str, ...]
) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared("Body."))
    registry = AgentRegistry(tmp_path)
    assert registry.get("agent_a", context_blocks=blocks) == registry.get("agent_a")


def test_every_builtin_agent_keeps_security_after_a_context_block() -> None:
    """Every shipped prompt closes with the security block, so none falls back to the end."""
    registry = AgentRegistry(PACKAGED_AGENTS_DIR)
    security = (PACKAGED_AGENTS_DIR / f"{SHARED_FILE_PREFIX}security.md").read_text("utf-8").strip()
    for agent in registry.all_agents():
        for phase in ALL_PHASES:
            prompt = registry.get(agent.name, phase=phase, context_blocks=("## Ctx",)).system_prompt
            assert prompt.endswith(f"\n\n## Ctx\n\n{security}"), agent.name


def test_a_shipped_tool_restriction_names_every_tool_the_agent_holds() -> None:
    """ "Call no tool other than …" must not forbid a tool the same file grants."""
    checked = 0
    for path in sorted(PACKAGED_AGENTS_DIR.glob("**/*agent_*.md")):
        agent = load_agent(path)
        for sentence in re.findall(r"no tool other than [^.]*\.", agent.system_prompt):
            checked += 1
            missing = sorted(tool for tool in agent.tools if f"`{tool}`" not in sentence)
            assert not missing, f"{agent.name}: {sentence}"
    assert checked


def test_registry_shared_file_not_loaded_as_agent(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_shared(tmp_path, "toolchain", "# Shared\n\nRules.")
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared("Body A."))
    registry = AgentRegistry(tmp_path)
    assert {a.name for a in registry.all_agents()} == {"agent_a"}


# ---------------------------------------------------------------------------
# Shared-block validation
#
# Nothing is auto-appended, so these checks are all that stand between a
# forgotten token and an agent shipping with no injection resistance. The same
# rules are re-run over every shipped agent file further down, so the failure
# normally lands at build time rather than at runtime.
# ---------------------------------------------------------------------------


def test_registry_unknown_shared_block_raises(tmp_path: Path) -> None:
    """A typo must not silently render nothing."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "tooler", "name: tooler\n", _shared(shared_token("ghost")))
    with pytest.raises(AgentLoadError, match="ghost"):
        AgentRegistry(tmp_path)


def test_registry_missing_required_block_raises(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "agent_a",
        "name: agent_a\n",
        f"Body with working rules but no security.\n\n{shared_token('working_rules')}\n",
    )
    with pytest.raises(AgentLoadError, match="security"):
        AgentRegistry(tmp_path)


def test_registry_file_modifying_tool_without_the_editing_block_raises(tmp_path: Path) -> None:
    """The invariant that keeps ``ToolSpec.modifies_files`` earning its keep."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "writer", f"name: writer\ntools:\n  - {_WRITE_TOOL}\n", _shared("B."))
    with pytest.raises(AgentLoadError, match="editing"):
        AgentRegistry(tmp_path)


def test_registry_get_findings_grant_without_a_findings_block_raises(tmp_path: Path) -> None:
    """The findings protocol's pairing rule (doc/FINDINGS.md §7): an agent that
    can read the backlog must be told which half of the protocol it owns."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "reviewer", "name: reviewer\ntools:\n  - get_findings\n", _shared("B."))
    with pytest.raises(AgentLoadError, match="findings"):
        AgentRegistry(tmp_path)


def test_registry_both_findings_blocks_at_once_raises(tmp_path: Path) -> None:
    """The halves have opposite obligations — an author never closes a finding,
    a critic is the only one that may — so carrying both is a contradiction."""
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "confused",
        "name: confused\ntools:\n  - get_findings\n",
        _shared("B.", shared_token("findings_author"), shared_token("findings_critic")),
    )
    with pytest.raises(AgentLoadError, match="exactly one"):
        AgentRegistry(tmp_path)


def test_registry_findings_block_without_the_grant_raises(tmp_path: Path) -> None:
    """The other direction: a block that tells an agent to call a tool it was
    never granted."""
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path, "talker", "name: talker\n", _shared("B.", shared_token("findings_author"))
    )
    with pytest.raises(AgentLoadError, match="get_findings"):
        AgentRegistry(tmp_path)


def test_registry_findings_block_included_when_paired_with_the_grant(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "critic_agent",
        "name: critic_agent\nrole: critic\ntools:\n  - get_findings\n",
        _shared("B.", shared_token("findings_critic")),
    )
    prompt = AgentRegistry(tmp_path).get("critic_agent").system_prompt
    assert _FINDINGS_CRITIC_TEXT in prompt
    assert _FINDINGS_AUTHOR_TEXT not in prompt


def test_registry_read_only_agent_needs_no_editing_block(tmp_path: Path) -> None:
    """The other half: an agent that cannot write a file must not be told how.

    Sending the editing discipline everywhere was worse than wasteful — it
    names `edit_file`/`create_file` a critic was never granted, contradicting
    the "use only your granted tools" rule in the security block.
    """
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "reader", f"name: reader\ntools:\n  - {_READ_TOOL}\n", _shared("B."))
    _write_agent(tmp_path, "toolless", "name: toolless\n", _shared("B."))
    registry = AgentRegistry(tmp_path)
    assert _EDITING_TEXT not in registry.get("reader").system_prompt
    assert _EDITING_TEXT not in registry.get("toolless").system_prompt


def test_registry_editing_block_included_when_declared(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "writer",
        f"name: writer\ntools:\n  - {_WRITE_TOOL}\n",
        _shared("B.", shared_token("editing")),
    )
    assert _EDITING_TEXT in AgentRegistry(tmp_path).get("writer").system_prompt


def test_registry_callouts_block_is_pure_opt_in(tmp_path: Path) -> None:
    """Including the block *is* the opt-in; there is no frontmatter flag."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "talker", "name: talker\n", _shared("B.", shared_token("callouts")))
    _write_agent(tmp_path, "quiet", "name: quiet\n", _shared("B."))
    registry = AgentRegistry(tmp_path)
    assert _CALLOUTS_TEXT in registry.get("talker").system_prompt
    assert _CALLOUTS_TEXT not in registry.get("quiet").system_prompt


def test_task_input_block_rejected_in_an_agent_without_a_spec(tmp_path: Path) -> None:
    """A schema-less agent is never seeded from a structured ``task_input``.

    Letting it carry the note would promise it a first message that never
    arrives. The reverse — a schema-bearing agent omitting it — is a legitimate
    choice, not an error: ``compactor`` is handed a bare transcript rather than
    a rendered task turn, and documents that itself.
    """
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "nospec", "name: nospec\n", _shared("B.", shared_token("task_input")))
    with pytest.raises(AgentLoadError, match="task_input"):
        AgentRegistry(tmp_path)


def test_registry_nested_shared_token_raises(tmp_path: Path) -> None:
    """Substitution is one pass; a token inside a shared file would survive it.

    Rejecting these is also what makes include cycles impossible without a
    visited-set walk.
    """
    _write_preamble(tmp_path)
    _write_shared(tmp_path, "outer", f"Outer wraps {shared_token('security')}.")
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared("B.", shared_token("outer")))
    with pytest.raises(AgentLoadError, match="single pass"):
        AgentRegistry(tmp_path)


def test_registry_empty_shared_file_raises(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_shared(tmp_path, "toolchain", "   \n")
    _write_agent(tmp_path, "tooler", "name: tooler\n", _shared("B.", shared_token("toolchain")))
    with pytest.raises(AgentLoadError, match="empty"):
        AgentRegistry(tmp_path)


def test_registry_missing_shared_file_raises(tmp_path: Path) -> None:
    """A block an agent asks for but that does not exist is a hard error.

    There is no "missing block" default, silent or otherwise — a shared file
    that failed to ship is a packaging bug, and it must not degrade into a
    prompt quietly missing its rules.
    """
    _write_preamble(tmp_path)
    (tmp_path / f"{SHARED_FILE_PREFIX}security.md").unlink()
    _write_agent(tmp_path, "agent_a", "name: agent_a\n", _shared("Prompt A."))
    with pytest.raises(AgentLoadError, match="security"):
        AgentRegistry(tmp_path)


# ---------------------------------------------------------------------------
# Granted tools: validation and the autonomous filter
#
# Tools are NOT described in an agent's prompt — they reach the model through
# the LLM tool-definition `tools` argument (see kodo.toolspecs.tool_description).
# The registry only validates the names and applies the autonomous filter.
# ---------------------------------------------------------------------------


def test_registry_never_describes_tools_in_the_prompt(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "agent_a",
        "name: agent_a\ntools:\n  - filesystem\n  - read_file\n",
        _shared("Prompt A.\n\n## What to Avoid\n", shared_token("editing")),
    )
    registry = AgentRegistry(tmp_path)
    agent = registry.get("agent_a")
    # The grant is on the tool set...
    assert agent.tools == frozenset(["filesystem", "read_file"])
    # ...but nothing about the tools is rendered into the system prompt.
    for leaked in ("### Filesystem", "### Read File", "**When to use:**", "**Security impact:**"):
        assert leaked not in agent.system_prompt


def test_registry_leaves_a_tools_placeholder_untouched(tmp_path: Path) -> None:
    """The TOOLS placeholder is gone: a stray one is inert, not substituted."""
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "agent_a",
        "name: agent_a\ntools:\n  - read_file\n",
        _shared("Prompt A.\n\n{PLACEHOLDER:TOOLS}\n"),
    )
    registry = AgentRegistry(tmp_path)
    assert "{PLACEHOLDER:TOOLS}" in registry.get("agent_a").system_prompt


def test_registry_unknown_tool_raises(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "agent_a",
        "name: agent_a\ntools:\n  - nonexistent_tool\n",
        _shared("Prompt A.\n\n## What to Avoid\n"),
    )
    with pytest.raises(AgentLoadError, match="nonexistent_tool"):
        AgentRegistry(tmp_path)


def test_registry_autonomous_filter_matches_live_spec_and_spares_ask_user(
    tmp_path: Path,
) -> None:
    """The autonomous-mode filter drops exactly the tools the live ToolSpec
    catalog marks 'unavailable' — read from the registry, not hardcoded — and
    ``ask_user`` is not among them: it stays granted in both modes and
    synthesizes its own answer when no user is present (see
    ``kodo.tools.AskUserTool``), so agent prompts never need to branch on
    mode to use it."""
    from kodo.agents._registry import _AUTONOMOUS_DISABLED

    assert "ask_user" not in _AUTONOMOUS_DISABLED

    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "agent_a",
        "name: agent_a\ntools:\n  - ask_user\n  - read_file\n",
        _shared("Prompt A.\n\n## What to Avoid\n"),
    )
    registry = AgentRegistry(tmp_path)
    interactive_tools = registry.get("agent_a").tools
    autonomous_tools = registry.get("agent_a", autonomous=True).tools
    assert interactive_tools == frozenset(["ask_user", "read_file"])
    assert autonomous_tools == interactive_tools - _AUTONOMOUS_DISABLED


# ---------------------------------------------------------------------------
# ## Purpose parsing (loader)
# ---------------------------------------------------------------------------


def test_load_agent_extracts_purpose_section(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "narrative_author",
        "name: narrative_author\n",
        "# Narrative Author\n\nIntro line.\n\n"
        "## Purpose\n\nWrites the narrative. Entry point.\n\n"
        "## Inputs\n\nThe engine delivers...\n",
    )
    agent = load_agent(path)
    assert agent.purpose == "Writes the narrative. Entry point."
    # No `role:` → an ordinary, invocable sub-agent; no `standalone:` → workflow.
    assert agent.role == ""
    assert agent.is_critic is False
    assert agent.standalone is False


def test_load_agent_parses_author_critic(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "architect",
        "name: architect\ncritic: architect_critic\n",
        "## Purpose\n\nDecomposes the narrative.\n",
    )
    agent = load_agent(path)
    assert agent.critic == "architect_critic"
    assert agent.is_critic is False
    assert agent.standalone is False
    assert agent.purpose == "Decomposes the narrative."


def test_load_agent_parses_standalone_flag(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "toolchain_builder",
        "name: toolchain_builder\nstandalone: true\n",
        "## Purpose\n\nSets up the toolchain on demand.\n",
    )
    agent = load_agent(path)
    assert agent.standalone is True
    assert agent.is_critic is False


def test_load_agent_parses_role_critic(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "architect_critic",
        "name: architect_critic\nrole: critic\n",
        "## Purpose\n\nReviews the decomposition.\n",
    )
    agent = load_agent(path)
    assert agent.role == "critic"
    assert agent.is_critic is True


def test_load_agent_rejects_unknown_role(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path, "odd", "name: odd\nrole: referee\n", "## Purpose\n\nAdjudicates.\n"
    )
    with pytest.raises(AgentLoadError, match="unknown role"):
        load_agent(path)


def test_load_agent_rejects_critic_that_declares_its_own_critic(tmp_path: Path) -> None:
    """A critic reviews; it is never itself reviewed. Allowing both would let
    the engine build an unbounded review-of-a-review chain."""
    path = _write_agent(
        tmp_path,
        "odd",
        "name: odd\nrole: critic\ncritic: someone\n",
        "## Purpose\n\nReviews.\n",
    )
    with pytest.raises(AgentLoadError, match="cannot itself declare"):
        load_agent(path)


def test_load_agent_no_purpose_yields_empty_string(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "leaf", "name: leaf\n", "# Leaf\n\nNo purpose section here.\n")
    agent = load_agent(path)
    assert agent.purpose == ""


def test_load_agent_preserves_subagent_order(tmp_path: Path) -> None:
    path = _write_agent(
        tmp_path,
        "caller",
        "name: caller\nsubagents:\n  - zeta\n  - alpha\n  - mid\n",
        "## Purpose\n\nA caller.\n",
    )
    agent = load_agent(path)
    # Order-preserving tuple keeps declaration order; the frozenset is unordered.
    assert agent.subagent_order == ("zeta", "alpha", "mid")
    assert agent.subagents == frozenset(["zeta", "alpha", "mid"])


# Sub-agent descriptions reach a caller on the generated tool, never in prose
#
# The `{PLACEHOLDER:SUBAGENTS}` roster (an intro, a tool/agent/review/kind
# table, and every callee's `## Purpose`) is gone. It was a prompt-side
# description of tools — what doc/TOOLS.md §7 forbids everywhere else — and it
# duplicated a second, terser `SubAgentSpec.description`. Both collapsed into
# the `run_subagent_<name>` tool the caller actually holds.
# ---------------------------------------------------------------------------

_REAL_AGENTS_DIR = Path(__file__).resolve().parents[1] / "src" / "kodo" / "agents"


def _tool_by_name(specs: list[ToolSpec], name: str) -> ToolSpec:
    match = next((s for s in specs if s.name == name), None)
    assert match is not None, f"no {name} in {[s.name for s in specs]}"
    return match


# ``run_subagent_specs`` only mints a tool for a *schema-bearing* sub-agent, and
# the specs are a real global registry — so these fixtures reuse real agent
# names (with controlled bodies) rather than invented ones.
_REAL_WORKFLOW_AGENT = "kodo_architect"  # workflow stage, reviewed by a critic
_REAL_CRITIC_AGENT = "kodo_architect_critic"  # its critic — never invocable
_REAL_STANDALONE_AGENT = "kodo_investigator"  # standalone specialist, no critic


def _write_callee_fixture(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        _REAL_WORKFLOW_AGENT,
        f"name: {_REAL_WORKFLOW_AGENT}\ncritic: {_REAL_CRITIC_AGENT}\n",
        _shared("## Purpose\n\nDecomposes the product. A pipeline stage.\n"),
    )
    _write_agent(
        tmp_path,
        _REAL_CRITIC_AGENT,
        f"name: {_REAL_CRITIC_AGENT}\nrole: critic\n",
        _shared("# Critic\n\nNo purpose section at all.\n"),
    )
    _write_agent(
        tmp_path,
        _REAL_STANDALONE_AGENT,
        f"name: {_REAL_STANDALONE_AGENT}\nstandalone: true\n",
        _shared("## Purpose\n\nOn-demand specialist; no pipeline dependency.\n"),
    )
    _write_agent(
        tmp_path,
        "caller",
        "name: caller\ntools:\n  - run_subagent\nsubagents:\n"
        f"  - {_REAL_WORKFLOW_AGENT}\n  - {_REAL_CRITIC_AGENT}\n  - {_REAL_STANDALONE_AGENT}\n",
        _shared("Caller body."),
    )


def test_purpose_becomes_the_run_subagent_tool_description(tmp_path: Path) -> None:
    _write_callee_fixture(tmp_path)
    registry = AgentRegistry(tmp_path)
    specs = registry.run_subagent_specs("caller")
    description = _tool_by_name(specs, f"run_subagent_{_REAL_STANDALONE_AGENT}").description
    assert "On-demand specialist; no pipeline dependency." in description
    # And it is not *also* restated in the caller's prompt.
    assert "On-demand specialist" not in registry.get("caller").system_prompt


def test_tool_description_states_workflow_vs_standalone(tmp_path: Path) -> None:
    """The roster's `Kind` column, relocated to the description it belongs on."""
    _write_callee_fixture(tmp_path)
    specs = AgentRegistry(tmp_path).run_subagent_specs("caller")
    assert (
        "workflow stage" in _tool_by_name(specs, f"run_subagent_{_REAL_WORKFLOW_AGENT}").description
    )
    assert (
        "standalone specialist"
        in _tool_by_name(specs, f"run_subagent_{_REAL_STANDALONE_AGENT}").description
    )


def test_a_critic_is_never_invocable_and_needs_no_purpose(tmp_path: Path) -> None:
    """A critic has no tool, so nothing needs its purpose in a caller's view.

    The engine spawns it inside its author's loop; what the caller must know —
    that a review runs, and which critic runs it — is on the author's tool.
    """
    _write_callee_fixture(tmp_path)  # the critic fixture has no ## Purpose at all
    specs = AgentRegistry(tmp_path).run_subagent_specs("caller")
    assert f"run_subagent_{_REAL_CRITIC_AGENT}" not in {s.name for s in specs}
    author = _tool_by_name(specs, f"run_subagent_{_REAL_WORKFLOW_AGENT}")
    assert f"`{_REAL_CRITIC_AGENT}`" in author.description


def test_missing_purpose_on_an_invocable_subagent_raises(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "leaf", "name: leaf\n", _shared("# Leaf\n\nNo purpose.\n"))
    _write_agent(
        tmp_path,
        "caller",
        "name: caller\ntools:\n  - run_subagent\nsubagents:\n  - leaf\n",
        _shared("Caller body."),
    )
    with pytest.raises(AgentLoadError, match="Purpose"):
        AgentRegistry(tmp_path)


def test_unknown_subagent_reference_raises_at_construction(tmp_path: Path) -> None:
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "caller",
        "name: caller\ntools:\n  - run_subagent\nsubagents:\n  - ghost\n",
        _shared("Caller body."),
    )
    with pytest.raises(AgentLoadError, match="ghost"):
        AgentRegistry(tmp_path)


# ---------------------------------------------------------------------------
# The shipped agent files
# ---------------------------------------------------------------------------


def test_no_shipped_prompt_describes_its_subagents() -> None:
    """No roster, no leftovers, in any real prompt."""
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    for agent in registry.all_agents():
        assert "PLACEHOLDER" not in agent.system_prompt, agent.name
        assert "| Sub-agent |" not in agent.system_prompt, agent.name


def test_shipped_guide_tools_carry_every_pipeline_pairing() -> None:
    """What left the guide's roster is on the guide's tools.

    Pairings are read off the live registry rather than restated, so this
    tracks the frontmatter instead of duplicating it.
    """
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    specs = {s.name: s for s in registry.run_subagent_specs("kodo_guide")}
    # narrative_author is the one pipeline stage with no critic.
    assert "workflow stage" in specs["run_subagent_kodo_narrative_author"].description
    for author in (
        "kodo_architect",
        "kodo_requirements_author",
        "kodo_functional_designer",
        "kodo_test_designer",
        "kodo_test_coder",
        "kodo_coder",
        "kodo_e2e_test_designer",
        "kodo_e2e_test_coder",
    ):
        critic = registry.get(author).critic
        assert critic, f"{author} is expected to be a reviewed stage"
        description = specs[f"run_subagent_{author}"].description
        assert f"`{critic}`" in description
        assert "workflow stage" in description
    # No critic is ever invocable in its own right.
    for critic_name in ("kodo_architect_critic", "kodo_code_critic", "kodo_test_design_critic"):
        assert f"run_subagent_{critic_name}" not in specs
    # The toolchain agent and the shared investigator are the adjunct entries.
    for name in ("kodo_toolchain_builder", "kodo_investigator"):
        assert "standalone specialist" in specs[f"run_subagent_{name}"].description


def test_shipped_problem_solver_delegates_to_four_standalone_specialists() -> None:
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    specs = {s.name: s for s in registry.run_subagent_specs("kodo_problem_solver")}
    assert set(specs) == {
        f"run_subagent_{n}"
        for n in ("kodo_investigator", "kodo_planner", "kodo_developer", "kodo_toolchain_builder")
    }
    for spec in specs.values():
        assert "standalone specialist" in spec.description


# ---------------------------------------------------------------------------
# Build-time scan of every shipped agent file
#
# The registry re-checks all of this at construction, but that is the
# last-resort copy: a forgotten `{SHARED:security}` should fail here, in CI,
# not on a running server. Everything below reads the raw `.md` (before token
# expansion) so it tests what an author actually wrote.
# ---------------------------------------------------------------------------


def _shipped_agent_files() -> list[Path]:
    files = sorted((_REAL_AGENTS_DIR / SUBAGENTS_SUBDIR).glob("subagent_*.md")) + sorted(
        _REAL_AGENTS_DIR.glob("agent_*.md")
    )
    assert files, "no agent files found; the fixture path is wrong"
    return files


# ---------------------------------------------------------------------------
# {SKILLS} — the installed-skills catalog (doc/SKILLS.md §3)
# ---------------------------------------------------------------------------


def test_registry_expands_the_skills_token_from_the_live_store(tmp_path: Path) -> None:
    """The catalog comes off disk, so a skill installed later still shows up."""
    agents = tmp_path / "agents"
    agents.mkdir()
    skills = tmp_path / "skills"
    (skills / "pdf").mkdir(parents=True)
    (skills / "pdf" / "SKILL.md").write_text(
        "---\nname: pdf\ndescription: Work with PDF files.\n---\n\nInstructions.\n",
        encoding="utf-8",
    )
    _write_preamble(agents)
    _write_agent(
        agents,
        "skilled",
        f"name: skilled\ntools:\n  - {USE_SKILL.name}\n",
        _shared(f"Body.\n\n{SKILLS_TOKEN}"),
    )

    prompt = AgentRegistry(agents, skills).get("skilled").system_prompt

    assert SKILLS_TOKEN not in prompt
    assert "## Available skills" in prompt
    assert "**pdf** — Work with PDF files." in prompt


def test_registry_lists_the_shipped_skills_when_the_user_has_none(tmp_path: Path) -> None:
    """Kōdo's own skills reach every agent that holds use_skill, with no user skill installed."""
    agents = tmp_path / "agents"
    agents.mkdir()
    _write_preamble(agents)
    _write_agent(
        agents,
        "skilled",
        f"name: skilled\ntools:\n  - {USE_SKILL.name}\n",
        _shared(f"Body.\n\n{SKILLS_TOKEN}"),
    )

    prompt = AgentRegistry(agents, tmp_path / "nonexistent").get("skilled").system_prompt

    shipped = SkillStore(tmp_path / "nonexistent").usable()
    assert shipped
    for skill in shipped:
        assert f"**{skill.name}**" in prompt


def test_registry_skills_tool_without_the_token_raises(tmp_path: Path) -> None:
    """A grant with no catalog leaves the model guessing skill names."""
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path, "skilled", f"name: skilled\ntools:\n  - {USE_SKILL.name}\n", _shared("B.")
    )
    with pytest.raises(AgentLoadError, match=re.escape(SKILLS_TOKEN)):
        AgentRegistry(tmp_path, tmp_path / "skills")


def test_registry_skills_token_without_the_tool_raises(tmp_path: Path) -> None:
    """A catalog with no grant advertises skills the agent cannot open."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "unskilled", "name: unskilled\n", _shared(f"B.\n\n{SKILLS_TOKEN}"))
    with pytest.raises(AgentLoadError, match=USE_SKILL.name):
        AgentRegistry(tmp_path, tmp_path / "skills")


def test_registry_leaves_a_skill_free_agent_untouched(tmp_path: Path) -> None:
    """No token, no grant, no directory scan, no catalog."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "plain", f"name: plain\ntools:\n  - {_READ_TOOL}\n", _shared("B."))
    prompt = AgentRegistry(tmp_path, tmp_path / "skills").get("plain").system_prompt
    assert "Available skills" not in prompt


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_includes_the_required_shared_blocks(path: Path) -> None:
    body = path.read_text(encoding="utf-8")
    for name in ("working_rules", "security"):
        assert shared_token(name) in body, f"{path.name} is missing {shared_token(name)}"


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_closes_with_the_security_block(path: Path) -> None:
    """Security is last in every prompt — highest precedence, least skimmable."""
    body = path.read_text(encoding="utf-8").rstrip()
    assert body.endswith(shared_token("security")), path.name


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_references_only_existing_shared_blocks(path: Path) -> None:
    body = path.read_text(encoding="utf-8")
    for name in set(re.findall(r"\{SHARED:([a-z0-9_]+)\}", body)):
        assert (_REAL_AGENTS_DIR / f"{SHARED_FILE_PREFIX}{name}.md").is_file(), (
            f"{path.name} includes {shared_token(name)} but no such shared file exists"
        )


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_with_write_tools_includes_the_editing_block(path: Path) -> None:
    agent = load_agent(path)
    granted = agent.tools & {t.name for t in ALL_TOOLS if t.modifies_files}
    body = path.read_text(encoding="utf-8")
    assert (shared_token("editing") in body) == bool(granted), (
        f"{path.name} grants {sorted(granted)} — the editing block must be present "
        f"exactly when it can change files"
    )


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_that_creates_notes_includes_the_notes_block(path: Path) -> None:
    """An agent that finds notes also needs ``read_file`` to open them."""
    tools = load_agent(path).tools
    body = path.read_text(encoding="utf-8")
    assert (shared_token("notes") in body) == (CREATE_NOTE.name in tools), path.name
    if CREATE_NOTE.name in tools:
        assert CHECK_NOTES.name in tools, path.name
    if CHECK_NOTES.name in tools:
        assert READ_FILE.name in tools, path.name


def test_the_note_tools_are_granted_as_designed() -> None:
    """doc/NOTES.md §5.3: writers hold both, readers only ``check_notes``."""
    agents = {path: load_agent(path) for path in _shipped_agent_files()}
    writers = {agent.name for agent in agents.values() if CREATE_NOTE.name in agent.tools}
    readers = {agent.name for agent in agents.values() if CHECK_NOTES.name in agent.tools}
    assert writers == {
        "kodo_problem_solver",
        "kodo_guide",
        "kodo_developer",
        "kodo_coder",
        "kodo_test_coder",
        "kodo_e2e_test_coder",
        "kodo_architect",
        "kodo_requirements_author",
        "kodo_functional_designer",
        "kodo_test_designer",
        "kodo_e2e_test_designer",
        "kodo_narrative_author",
    }
    critics = {agent.name for agent in agents.values() if agent.is_critic}
    assert readers - writers == critics | {"kodo_planner", "kodo_investigator"}


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_declares_skills_in_both_halves_or_neither(path: Path) -> None:
    """The ``use_skill`` grant and ``{SKILLS}`` are one declaration in two places.

    Same shape as the editing-block invariant above: the tool name is read off
    the live spec rather than spelled out, so a rename moves this test with it.
    """
    granted = USE_SKILL.name in load_agent(path).tools
    body = path.read_text(encoding="utf-8")
    assert (SKILLS_TOKEN in body) == granted, (
        f"{path.name}: {SKILLS_TOKEN} must be present exactly when {USE_SKILL.name!r} is granted"
    )


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_uses_no_retired_prompt_mechanism(path: Path) -> None:
    """`bases:`, `callouts:` and `{PLACEHOLDER:…}` are all gone; keep them gone.

    Each was a second way to do what `{SHARED:<name>}` does, and each was
    invisible in the file whose prompt it changed.
    """
    text = path.read_text(encoding="utf-8")
    assert "PLACEHOLDER" not in text, path.name
    assert not re.search(r"(?m)^bases:", text), path.name
    assert not re.search(r"(?m)^callouts:", text), path.name


def test_no_shared_file_includes_another() -> None:
    """One substitution pass is only sufficient while this holds."""
    for path in sorted(_REAL_AGENTS_DIR.glob(f"{SHARED_FILE_PREFIX}*.md")):
        assert "{SHARED:" not in path.read_text(encoding="utf-8"), path.name


def test_every_shared_file_is_used_by_some_agent() -> None:
    """An unreferenced shared file is dead prompt text — nothing renders it."""
    bodies = "\n".join(p.read_text(encoding="utf-8") for p in _shipped_agent_files())
    for path in sorted(_REAL_AGENTS_DIR.glob(f"{SHARED_FILE_PREFIX}*.md")):
        name = path.stem[len(SHARED_FILE_PREFIX) :]
        assert shared_token(name) in bodies, f"{path.name} is never included by any agent"


# ---------------------------------------------------------------------------
# planner: true — the frontmatter flag whose contract lives in another file
# ---------------------------------------------------------------------------
#
# Every other frontmatter check above can be settled inside the file it scans.
# This one cannot: the flag is written in the agent's `.md`, while the schema
# the engine reads a plan out of is declared in a `SubAgentSpec` under
# `kodo/agents/subagents/specs/` (doc/PLANNING.md §2). Nothing in either file mentions
# the other, so the scan below reads the raw frontmatter of every shipped agent
# — what the author actually wrote — and holds each one that claims the flag to
# the whole output contract.
#
# `AgentRegistry.__validate_planner` re-checks the properties and their types at
# construction, but that is the last-resort copy and it runs on a starting
# server. This copy runs in CI, off the files, and goes one step further: it
# also checks the `required` lists, which the registry does not. `required` is
# what makes `normalize_output` mark a result that omitted `tasks` entirely as
# non-compliant; declare the field but leave it optional and a planner that
# returns no plan at all looks like a clean success.


# The frontmatter block, verbatim: everything between the opening `---` line and
# the first closing one.
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(?P<fm>.*?)\r?\n---\r?\n", re.DOTALL)
_PLANNER_LINE_RE = re.compile(r"(?m)^planner:(?P<value>.*)$")
# How `_loader.py` spells a true boolean flag. Restated rather than imported —
# this scan exists to read the file the way an author wrote it, independently of
# the loader — and `test_shipped_agent_planner_flag_survives_the_loader` below
# proves the two readings agree on every shipped file.
_TRUE_VALUES = frozenset({"true", "yes", "1"})

_SPECS_BY_NAME: dict[str, SubAgentSpec] = {s.name: s for s in ALL_SUBAGENTS}


def _frontmatter(path: Path) -> str:
    match = _FRONTMATTER_RE.match(path.read_text(encoding="utf-8"))
    assert match is not None, f"{path.name}: no --- frontmatter block"
    return match.group("fm")


def _declares_planner(path: Path) -> bool:
    """Whether *path*'s raw frontmatter says ``planner: true``."""
    match = _PLANNER_LINE_RE.search(_frontmatter(path))
    return match is not None and match.group("value").strip().lower() in _TRUE_VALUES


def _assert_plan_output_contract(path: Path) -> None:
    """Check the spec behind a ``planner: true`` agent can carry a plan.

    Each assertion names the run-time failure it prevents, because every one of
    them fails *silently* otherwise: a planner whose schema is off by a type or
    a `required` entry still returns a result the agent reads as a success,
    while the engine creates no plan and `get_plan` answers that there is none.
    """
    agent = load_agent(path)
    spec = _SPECS_BY_NAME.get(agent.name)
    assert spec is not None, (
        f"{path.name} declares 'planner: true' but no SubAgentSpec is named "
        f"{agent.name!r}, so the engine has no output schema to read a plan out of"
    )

    properties = spec.output_schema.get("properties")
    assert isinstance(properties, dict), f"{path.name}: output_schema declares no properties"
    missing = sorted(PLAN_OUTPUT_FIELDS - set(properties))
    assert not missing, (
        f"{path.name} declares 'planner: true' but its output_schema omits {missing} — "
        f"a planner's result must carry {sorted(PLAN_OUTPUT_FIELDS)}"
    )

    context = properties[PLAN_CONTEXT_FIELD]
    assert isinstance(context, dict) and context.get("type") == "string", (
        f"{path.name}: {PLAN_CONTEXT_FIELD!r} must be declared as a string — the engine "
        f"carries it alongside the plan as prose"
    )

    tasks = properties[PLAN_TASKS_FIELD]
    assert isinstance(tasks, dict) and tasks.get("type") == "array", (
        f"{path.name}: {PLAN_TASKS_FIELD!r} must be declared as an array; a prose plan "
        f"normalizes to no tasks at all"
    )
    items = tasks.get("items")
    assert isinstance(items, dict) and items.get("type") == "object", (
        f"{path.name}: {PLAN_TASKS_FIELD!r} items must be declared as objects"
    )
    item_properties = items.get("properties")
    assert isinstance(item_properties, dict) and PLAN_TASK_TITLE_FIELD in item_properties, (
        f"{path.name}: each task must declare {PLAN_TASK_TITLE_FIELD!r} — it is the one "
        f"field the engine reads off a task, and `normalize_tasks` drops the rest"
    )

    # The `required` halves. Presence in `properties` only describes a field;
    # `required` is what makes its absence from a result visible.
    required = spec.output_schema.get("required")
    assert isinstance(required, list), f"{path.name}: output_schema declares no required list"
    not_required = sorted(PLAN_OUTPUT_FIELDS - set(required))
    assert not not_required, (
        f"{path.name} declares 'planner: true' but {not_required} are optional in its "
        f"output_schema — a result that simply omits them is then fully compliant, and "
        f"the missing plan surfaces nowhere"
    )
    item_required = items.get("required")
    assert isinstance(item_required, list) and PLAN_TASK_TITLE_FIELD in item_required, (
        f"{path.name}: {PLAN_TASK_TITLE_FIELD!r} must be required of every task — a "
        f"title-less task is dropped, so an optional title silently shortens the plan"
    )


@pytest.mark.parametrize("path", _shipped_agent_files(), ids=lambda p: p.stem)
def test_shipped_agent_planner_flag_survives_the_loader(path: Path) -> None:
    """What the frontmatter says and what the loader reports are the same thing.

    The scan below decides which agents to hold to the plan contract by reading
    the raw `planner:` line; the engine decides the same thing from
    `SubAgent.planner`. A misspelled value (`planner: True.`) or a key the loader
    stopped reading would quietly split the two, and the contract would go
    unchecked for exactly the agent that needed it.
    """
    assert load_agent(path).planner is _declares_planner(path), path.name


def test_every_planner_frontmatter_is_backed_by_the_plan_output_contract() -> None:
    """Any agent claiming `planner: true` declares a plan the engine can read.

    Not written against the one planner in the tree: a second one — a planner
    tuned for a different caller, say — is a supported thing to add, and it must
    meet the same contract without anybody remembering to extend a test.
    """
    planners = [path for path in _shipped_agent_files() if _declares_planner(path)]
    assert planners, "no shipped agent declares 'planner: true' — this scan checks nothing"
    for path in planners:
        _assert_plan_output_contract(path)


# ---------------------------------------------------------------------------
# Artifact-role validation at registry load
# ---------------------------------------------------------------------------
#
# Resolution is silent when it fails: an unknown role simply matches nothing,
# and the agent is spawned under-supplied — which is exactly the failure the
# declaration exists to remove. So the checks run at construction, where a typo
# stops the server rather than one sub-agent four stages later.


def _registry_with_specs(monkeypatch, specs: dict[str, object]) -> None:
    """Point the registry's spec table at *specs* for one test."""
    from kodo.agents import _registry

    monkeypatch.setattr(_registry, "SUBAGENT_SPECS_BY_NAME", specs)


def _spec(name: str, *, produces=None, consumes=(), output_properties=None) -> SubAgentSpec:
    return SubAgentSpec(
        name=name,
        input_schema={"type": "object", "properties": {}, "required": []},
        output_schema={
            "type": "object",
            "properties": output_properties or {"paths": {"type": "array"}},
            "required": [],
        },
        produces=produces or {},
        consumes=consumes,
    )


def test_registry_rejects_an_unknown_produced_role(tmp_path: Path, monkeypatch) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\n", _shared("Architect."))
    _registry_with_specs(
        monkeypatch, {"architect": _spec("architect", produces={"nonsense": "paths"})}
    )

    with pytest.raises(AgentLoadError, match="unknown artifact role"):
        AgentRegistry(tmp_path)


def test_registry_rejects_an_unknown_consumed_role(tmp_path: Path, monkeypatch) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\n", _shared("Architect."))
    _registry_with_specs(
        monkeypatch, {"architect": _spec("architect", consumes=(Need("nonsense"),))}
    )

    with pytest.raises(AgentLoadError, match="unknown artifact role"):
        AgentRegistry(tmp_path)


def test_registry_rejects_an_unknown_scope(tmp_path: Path, monkeypatch) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\n", _shared("Architect."))
    _registry_with_specs(
        monkeypatch,
        {
            "narrative_author": _spec("narrative_author", produces={ROLE_NARRATIVE: "paths"}),
            "architect": _spec("architect", consumes=(Need(ROLE_NARRATIVE, "sideways"),)),
        },
    )

    with pytest.raises(AgentLoadError, match="unknown scope"):
        AgentRegistry(tmp_path)


def test_registry_rejects_a_role_nobody_produces(tmp_path: Path, monkeypatch) -> None:
    """The traced failure's shape: an agent promised an input that never
    arrives. It must be impossible to ship, not discovered at run time."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\n", _shared("Architect."))
    _registry_with_specs(
        monkeypatch, {"architect": _spec("architect", consumes=(Need(ROLE_NARRATIVE),))}
    )

    with pytest.raises(AgentLoadError, match="no sub-agent declares that it produces"):
        AgentRegistry(tmp_path)


def test_registry_rejects_produces_naming_a_field_the_schema_lacks(
    tmp_path: Path, monkeypatch
) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\n", _shared("Architect."))
    _registry_with_specs(
        monkeypatch,
        {"architect": _spec("architect", produces={ROLE_NARRATIVE: "no_such_field"})},
    )

    with pytest.raises(AgentLoadError, match="output_schema does not declare"):
        AgentRegistry(tmp_path)


def test_registry_accepts_under_review_without_a_producer(tmp_path: Path, monkeypatch) -> None:
    """`under_review` names the work product the round is already reviewing —
    the engine supplies it from the round and never looks it up, so it is
    deliberately exempt from the "somebody produces it" rule."""
    _write_preamble(tmp_path)
    _write_agent(
        tmp_path,
        "architect_critic",
        "name: architect_critic\nrole: critic\n",
        _shared("Architect Critic."),
    )
    _registry_with_specs(
        monkeypatch,
        {
            "architect_critic": _spec(
                "architect_critic", consumes=(Need(ROLE_ARCHITECTURE, SCOPE_UNDER_REVIEW),)
            )
        },
    )

    AgentRegistry(tmp_path)  # must not raise


# ---------------------------------------------------------------------------
# user_review — the frontmatter flag that decides whether a human signs off
# ---------------------------------------------------------------------------


def test_user_review_defaults_to_off(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "leaf", "name: leaf\n", "A leaf agent.")
    assert load_agent(path).user_review is False


def test_user_review_is_parsed_from_frontmatter(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "leaf", "name: leaf\nuser_review: true\n", "A leaf agent.")
    assert load_agent(path).user_review is True


def test_a_critic_cannot_declare_user_review(tmp_path: Path) -> None:
    """A critic writes findings, not a work product — there is nothing for the
    user to sign off on, so the flag belongs on the author it reviews."""
    path = _write_agent(
        tmp_path, "arch_critic", "name: arch_critic\nrole: critic\nuser_review: true\n", "Reviews."
    )
    with pytest.raises(AgentLoadError, match="cannot declare 'user_review:'"):
        load_agent(path)


def test_registry_rejects_user_review_on_an_agent_that_produces_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    """The gate signs off a work product. Without a produced artifact role there
    is none, and the flag would simply never fire — silently."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\nuser_review: true\n", _shared("Arch."))
    _registry_with_specs(monkeypatch, {"architect": _spec("architect")})

    with pytest.raises(AgentLoadError, match="produces no"):
        AgentRegistry(tmp_path)


def test_registry_accepts_user_review_on_a_producing_agent(tmp_path: Path, monkeypatch) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\nuser_review: true\n", _shared("Arch."))
    _registry_with_specs(
        monkeypatch, {"architect": _spec("architect", produces={ROLE_ARCHITECTURE: "paths"})}
    )

    assert AgentRegistry(tmp_path).get("architect").user_review is True


# ---------------------------------------------------------------------------
# planner — the frontmatter flag that makes an agent's result a plan
# ---------------------------------------------------------------------------

# A planner's output contract, read off the plan package rather than spelled out
# here: the registry validates against exactly this set, so a test that hardcoded
# the names could pass while the two sides disagreed.
_PLANNER_OUTPUT: dict[str, object] = {
    "tasks": {"type": "array", "items": {"type": "object", "properties": {"title": {}}}},
    "codebase_context": {"type": "string"},
}
# Pinned to the live contract so a renamed field fails here rather than silently
# testing a shape the engine no longer reads.
assert set(_PLANNER_OUTPUT) == set(PLAN_OUTPUT_FIELDS), _PLANNER_OUTPUT


def test_planner_defaults_to_off(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "leaf", "name: leaf\n", "A leaf agent.")
    assert load_agent(path).planner is False


def test_planner_is_parsed_from_frontmatter(tmp_path: Path) -> None:
    path = _write_agent(tmp_path, "leaf", "name: leaf\nplanner: true\n", "A leaf agent.")
    assert load_agent(path).planner is True


def test_a_critic_cannot_declare_planner(tmp_path: Path) -> None:
    """A critic returns a review verdict, not a plan — the engine would have no
    tasks to initialize one from."""
    path = _write_agent(
        tmp_path, "arch_critic", "name: arch_critic\nrole: critic\nplanner: true\n", "Reviews."
    )
    with pytest.raises(AgentLoadError, match="cannot declare 'planner:'"):
        load_agent(path)


def test_registry_rejects_a_planner_whose_schema_omits_the_plan_fields(
    tmp_path: Path, monkeypatch
) -> None:
    """The flag is frontmatter and the schema is a SubAgentSpec — nothing else
    keeps them in step, so a planner the engine could not read must fail at load
    rather than silently create no plan at first spawn."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\nplanner: true\n", _shared("Arch."))
    _registry_with_specs(monkeypatch, {"architect": _spec("architect")})

    with pytest.raises(AgentLoadError, match="does not declare"):
        AgentRegistry(tmp_path)


def test_registry_rejects_a_planner_with_no_spec_at_all(tmp_path: Path, monkeypatch) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\nplanner: true\n", _shared("Arch."))
    _registry_with_specs(monkeypatch, {})

    with pytest.raises(AgentLoadError, match="no SubAgentSpec"):
        AgentRegistry(tmp_path)


def test_registry_accepts_a_planner_declaring_both_plan_fields(tmp_path: Path, monkeypatch) -> None:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\nplanner: true\n", _shared("Arch."))
    _registry_with_specs(
        monkeypatch, {"architect": _spec("architect", output_properties=_PLANNER_OUTPUT)}
    )

    assert AgentRegistry(tmp_path).get("architect").planner is True


@pytest.mark.parametrize(
    ("label", "override"),
    [
        ("tasks as a string", {"tasks": {"type": "string"}}),
        ("tasks items as strings", {"tasks": {"type": "array", "items": {"type": "string"}}}),
        (
            "task items with no title",
            {"tasks": {"type": "array", "items": {"type": "object", "properties": {"x": {}}}}},
        ),
        ("context as an array", {"codebase_context": {"type": "array"}}),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_registry_rejects_a_planner_whose_plan_fields_are_mis_typed(
    tmp_path: Path, monkeypatch, label: str, override: dict[str, object]
) -> None:
    """Declaring the names is not enough. `normalize_output` checks that a
    result's fields are *present*, never that they hold the declared type — so a
    planner whose schema says `tasks` is a string passes compliance, yields no
    usable tasks, and creates no plan while the agent holds a result that looks
    fine. Load time is the only place that failure is cheap."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\nplanner: true\n", _shared("Arch."))
    _registry_with_specs(
        monkeypatch,
        {"architect": _spec("architect", output_properties={**_PLANNER_OUTPUT, **override})},
    )

    with pytest.raises(AgentLoadError, match="planner: true"):
        AgentRegistry(tmp_path)


def test_the_shipped_planner_satisfies_its_own_contract() -> None:
    """The one planner in the tree, checked against the live registry rather than
    against a copy of its frontmatter — so renaming its output fields fails here."""
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    planners = [a.name for a in registry.all_agents() if a.planner]
    assert planners == ["kodo_planner"], planners
    spec = registry.spec_for("kodo_planner")
    assert spec is not None
    properties = spec.output_schema["properties"]
    assert isinstance(properties, dict)
    assert set(properties) >= PLAN_OUTPUT_FIELDS


# ---------------------------------------------------------------------------
# Phase blocks — round-aware prompt text
# ---------------------------------------------------------------------------


_PHASED_BODY = (
    "Always true.\n\n"
    "{PHASE:initial}\nWriting it for the first time.\n{/PHASE}\n\n"
    "{PHASE:revision}\nFixing what the reviewer found.\n{/PHASE}\n\n"
    "Also always true."
)


def _phased_registry(tmp_path: Path, monkeypatch, body: str = _PHASED_BODY) -> AgentRegistry:
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "architect", "name: architect\n", _shared(body))
    _registry_with_specs(monkeypatch, {"architect": _spec("architect")})
    return AgentRegistry(tmp_path)


def test_initial_phase_keeps_only_the_initial_block(tmp_path: Path, monkeypatch) -> None:
    prompt = _phased_registry(tmp_path, monkeypatch).get("architect", phase="initial").system_prompt

    assert "Writing it for the first time." in prompt
    assert "Fixing what the reviewer found." not in prompt
    # Unphased text is untouched, and no token survives into the prompt.
    assert "Always true." in prompt and "Also always true." in prompt
    assert "{PHASE:" not in prompt and "{/PHASE}" not in prompt


def test_revision_phase_keeps_only_the_revision_block(tmp_path: Path, monkeypatch) -> None:
    registry = _phased_registry(tmp_path, monkeypatch)
    prompt = registry.get("architect", phase="revision").system_prompt

    assert "Fixing what the reviewer found." in prompt
    assert "Writing it for the first time." not in prompt


def test_phase_defaults_to_initial(tmp_path: Path, monkeypatch) -> None:
    """The fuller instruction set is the safe default: a spawn path that forgets
    to pass a phase must degrade to "say everything", never to "say nothing"."""
    registry = _phased_registry(tmp_path, monkeypatch)
    assert registry.get("architect").system_prompt == (
        registry.get("architect", phase="initial").system_prompt
    )


def test_an_agent_with_no_phase_blocks_renders_identically_in_every_phase(
    tmp_path: Path, monkeypatch
) -> None:
    registry = _phased_registry(tmp_path, monkeypatch, body="No phases here at all.")
    assert (
        registry.get("architect", phase="initial").system_prompt
        == registry.get("architect", phase="revision").system_prompt
    )


def test_registry_rejects_an_unknown_phase(tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(AgentLoadError, match="unknown phase"):
        _phased_registry(tmp_path, monkeypatch, body="{PHASE:polishing}\nsomething\n{/PHASE}")


def test_registry_rejects_an_unclosed_phase_block(tmp_path: Path, monkeypatch) -> None:
    """An unbalanced block swallows the rest of the prompt into one phase, which
    nothing at run time would report."""
    with pytest.raises(AgentLoadError, match="never closed"):
        _phased_registry(tmp_path, monkeypatch, body="{PHASE:initial}\nsomething")


def test_registry_rejects_a_stray_closing_token(tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(AgentLoadError, match="no phase block open"):
        _phased_registry(tmp_path, monkeypatch, body="something\n{/PHASE}")


def test_registry_rejects_nested_phase_blocks(tmp_path: Path, monkeypatch) -> None:
    with pytest.raises(AgentLoadError, match="must not nest"):
        _phased_registry(
            tmp_path,
            monkeypatch,
            body="{PHASE:initial}\n{PHASE:revision}\nx\n{/PHASE}\n{/PHASE}",
        )


def test_registry_rejects_a_closing_token_that_names_its_phase(tmp_path: Path, monkeypatch) -> None:
    """`{/PHASE:revision}` matches no close, so the block would stay open — the
    nastiest of these failures, and the one most likely to be typed."""
    with pytest.raises(AgentLoadError, match="must not name a phase"):
        _phased_registry(tmp_path, monkeypatch, body="{PHASE:revision}\nx\n{/PHASE:revision}")


def test_registry_rejects_a_phase_block_in_an_agent_with_no_spec(tmp_path: Path) -> None:
    """Only a schema-bearing agent is ever spawned *with* a phase, so a block
    anywhere else renders nowhere and nothing would say so."""
    _write_preamble(tmp_path)
    _write_agent(tmp_path, "guide", "name: guide\n", _shared("{PHASE:initial}\nx\n{/PHASE}"))
    (tmp_path / SUBAGENTS_SUBDIR / "subagent_guide.md").rename(tmp_path / "agent_guide.md")

    with pytest.raises(AgentLoadError, match="phase blocks are only valid"):
        AgentRegistry(tmp_path)


def test_shipped_authors_declare_both_phases() -> None:
    """Every agent the shipped registry renders per phase must actually say
    something different in each — a phased spawn path with no phased prompt is
    the failure mode this whole mechanism exists to avoid."""
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    phased = [
        agent.name
        for agent in registry.all_agents()
        if "{PHASE:" in agent.source_path.read_text(encoding="utf-8")
    ]
    assert phased, "expected the pipeline authors to declare phase blocks"
    for name in phased:
        initial = registry.get(name, phase="initial").system_prompt
        revision = registry.get(name, phase="revision").system_prompt
        assert initial != revision, name
        for prompt in (initial, revision):
            assert "{PHASE:" not in prompt and "{/PHASE}" not in prompt, name


def test_every_reviewable_author_can_read_its_backlog() -> None:
    """An author that can receive findings — from a critic, from the user's own
    rejection, or both — needs `get_findings` and the author half of the
    protocol, or the objection reaches it nowhere."""
    registry = AgentRegistry(_REAL_AGENTS_DIR)
    reviewable = [a for a in registry.all_agents() if a.critic or a.user_review]
    assert reviewable, "expected the pipeline to contain reviewable authors"
    for agent in reviewable:
        assert "get_findings" in agent.tools, agent.name
        source = agent.source_path.read_text(encoding="utf-8")
        assert shared_token("findings_author") in source, agent.name
