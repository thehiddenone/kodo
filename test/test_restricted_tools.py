"""Tools that only named agents may hold (``ToolSpec.restricted_to``), and the
fixed tool set of one dispatcher (doc/TOOLS.md §7a).

Each test restricts a tool that ships unrestricted for its
duration. The change is made on the spec object itself, which the registry, the
dispatcher and ``list_tools`` all share.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from kodo.agents import (
    PACKAGED_AGENTS_DIR,
    AgentCopyError,
    AgentLoadError,
    AgentRegistry,
    AgentValidator,
    copy_sources,
    plan_copy,
)
from kodo.runtime import SessionState
from kodo.tools import DISPATCHABLE_TOOLS_BY_NAME, ToolDispatcher
from kodo.toolspecs import ALL_TOOLS, ToolSpec, requires_intent

Restrict = Callable[[str, frozenset[str]], ToolSpec]


@pytest.fixture
def restrict() -> Iterator[Restrict]:
    changed: list[ToolSpec] = []

    def _restrict(name: str, agents: frozenset[str]) -> ToolSpec:
        spec = DISPATCHABLE_TOOLS_BY_NAME[name]
        assert not spec.restricted_to, "this test needs a tool that is not restricted yet"
        object.__setattr__(spec, "restricted_to", agents)
        changed.append(spec)
        return spec

    yield _restrict
    for spec in changed:
        object.__setattr__(spec, "restricted_to", frozenset())


def _held_tool() -> tuple[str, frozenset[str]]:
    """A tool that some built-ins hold, at least one of them copyable, and who they are."""
    agents = AgentRegistry(PACKAGED_AGENTS_DIR).all_agents()
    copyable = {source.name for source in copy_sources()}
    for name in sorted(DISPATCHABLE_TOOLS_BY_NAME):
        spec = DISPATCHABLE_TOOLS_BY_NAME[name]
        holders = frozenset(agent.name for agent in agents if name in agent.tools)
        if holders & copyable and not spec.modifies_files and name.startswith("read_"):
            return name, holders
    raise AssertionError("no built-in holds a suitable tool")


def _user_agent(root: Path, tool: str, body: str = "# Reviewer\n\nReviews.") -> AgentRegistry:
    directory = root / "acme_reviewer"
    directory.mkdir(parents=True)
    tools = f"tools:\n  - {tool}\n" if tool else ""
    (directory / "agent_acme_reviewer.md").write_text(
        f"---\nname: acme_reviewer\n{tools}---\n{body}\n", encoding="utf-8"
    )
    (directory / "acme_reviewer.json").write_text(
        json.dumps({"name": "acme_reviewer", "description": "x"}), encoding="utf-8"
    )
    return AgentRegistry(PACKAGED_AGENTS_DIR, user_dir=root)


# ----------------------------------------------------------------------
# The registry, the lint, the copy
# ----------------------------------------------------------------------


def test_a_builtin_that_is_not_named_does_not_load(restrict: Restrict) -> None:
    tool, holders = _held_tool()
    left_out = sorted(holders)[0]
    restrict(tool, holders - {left_out} or frozenset({"kodo_nobody"}))
    with pytest.raises(AgentLoadError, match=f"{tool}.*is reserved for") as raised:
        AgentRegistry(PACKAGED_AGENTS_DIR)
    assert left_out in str(raised.value)


def test_a_user_agent_that_lists_the_tool_is_broken(tmp_path: Path, restrict: Restrict) -> None:
    tool, holders = _held_tool()
    restrict(tool, holders)
    registry = _user_agent(tmp_path / "agents", tool)
    assert "acme_reviewer" not in registry.user_agent_names
    errors = {broken.name: broken.error for broken in registry.broken_agents}
    assert f"{tool!r} is reserved for" in errors["acme_reviewer"]
    report = AgentValidator(registry).validate("acme_reviewer")
    assert report is not None and not report.loads


def test_the_lint_does_not_advise_granting_a_restricted_tool(
    tmp_path: Path, restrict: Restrict
) -> None:
    tool, holders = _held_tool()
    restrict(tool, holders)
    registry = _user_agent(tmp_path / "agents", "", f"# Reviewer\n\nCalls `{tool}`.")
    report = AgentValidator(registry).validate("acme_reviewer")
    assert report is not None and report.loads
    messages = [finding.message for finding in report.findings if f"`{tool}`" in finding.message]
    assert messages and all("reserved" in message for message in messages)


def test_an_agent_that_holds_the_tool_cannot_be_copied(tmp_path: Path, restrict: Restrict) -> None:
    tool, holders = _held_tool()
    source = next(s.name for s in copy_sources() if s.name in holders)
    restrict(tool, holders)
    assert source not in {s.name for s in copy_sources()}
    with pytest.raises(AgentCopyError, match=tool):
        plan_copy(source, "acme_", tmp_path / "agents")


# ----------------------------------------------------------------------
# The dispatcher and list_tools
# ----------------------------------------------------------------------


class _Services:
    def has_workspace(self) -> bool:
        return True

    def root_paths(self) -> tuple[object, ...]:
        return ()


def _dispatcher(agent_name: str, allowed_tools: frozenset[str] | None = None) -> ToolDispatcher:
    return ToolDispatcher(
        resolver=None,  # type: ignore[arg-type]
        gate=None,  # type: ignore[arg-type]
        session=SessionState(),
        services=_Services(),  # type: ignore[arg-type]
        agent_name=agent_name,
        session_id="s1",
        allowed_tools=allowed_tools,
    )


async def _call(dispatcher: ToolDispatcher, name: str) -> dict[str, object]:
    spec = DISPATCHABLE_TOOLS_BY_NAME.get(name)
    payload: dict[str, object] = {"intent": "test"} if spec and requires_intent(spec) else {}
    result = json.loads(await dispatcher.dispatch(name, payload))
    assert isinstance(result, dict)
    return result


async def test_the_dispatcher_refuses_every_other_agent(restrict: Restrict) -> None:
    restrict("list_tools", frozenset({"kodo_keeper"}))
    refused = await _call(_dispatcher("kodo_guide"), "list_tools")
    assert "reserved" in str(refused["error"])
    allowed = await _call(_dispatcher("kodo_keeper"), "list_tools")
    assert "error" not in allowed


async def test_list_tools_leaves_a_restricted_tool_out(restrict: Restrict) -> None:
    async def _names() -> set[str]:
        rows = (await _call(_dispatcher("kodo_agent_builder"), "list_tools"))["tools"]
        assert isinstance(rows, list)
        return {row["name"] for row in rows}

    before = await _names()
    restrict("read_file", frozenset({"kodo_keeper"}))
    assert await _names() == before - {"read_file"}


async def test_a_fixed_tool_set_answers_any_other_name_as_unknown() -> None:
    dispatcher = _dispatcher("kodo_guide", frozenset({"list_tools"}))
    assert "error" not in await _call(dispatcher, "list_tools")
    for spec in ALL_TOOLS:
        if spec.name != "list_tools":
            assert await _call(dispatcher, spec.name) == {"error": f"Unknown tool: {spec.name!r}"}


async def test_a_name_outside_the_catalog_stays_unknown_when_it_is_allowed() -> None:
    dispatcher = _dispatcher("kodo_guide", frozenset({"no_such_tool"}))
    assert await _call(dispatcher, "no_such_tool") == {"error": "Unknown tool: 'no_such_tool'"}
