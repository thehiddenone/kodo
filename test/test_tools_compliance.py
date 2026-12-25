"""Output-schema compliance tests for every dispatchable tool.

These tests are a guard rail: they exercise a range of realistic scenarios per
tool (success paths, error paths, and edge inputs) and assert that each tool's
raw output is *compliant* with its declared
:attr:`~kodo.toolspecs.ToolSpec.output_schema` — i.e. the engine's
:func:`~kodo.toolspecs.normalize_output` would not have to drop undeclared
fields or backfill missing required ones. A future change that breaks a tool's
output shape (or a schema that drifts from its handler) fails here instead of
silently surfacing ``schema_compliance: false`` to agents at runtime.

The ``{"error": ...}`` envelope is universal and intentionally always compliant,
so error-path scenarios assert the envelope shape rather than success keys.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from kodo.agents import PACKAGED_AGENTS_DIR, AgentRegistry, AgentWorkshop
from kodo.binutils import find_util
from kodo.findings import apply_findings, read_findings
from kodo.plan import create_plan, step_plan
from kodo.project import kodo_user_dir
from kodo.runtime import ApprovalResponse, SessionState
from kodo.tools import (
    DISPATCHABLE_TOOLS_BY_NAME,
    AgentReview,
    AgentWorkshopLike,
    RootPath,
    SecurityReviewLike,
    SessionInfo,
    ToolDispatcher,
)
from kodo.toolspecs import (
    ALL_TOOLS,
    SCHEMA_COMPLIANCE_KEY,
    VISIBILITY_VALUES,
    SecurityImpact,
    augment_output_schema,
    normalize_output,
    requires_intent,
    tool_result_succeeded,
)
from kodo.websearch import BrowserUnavailableError as WebsearchBrowserUnavailableError

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeResolver:
    """Resolves paths under one fixed root, like the old ``ProjectPathResolver``."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def resolve(self, path: str) -> Path:
        candidate = Path(path)
        return candidate.resolve() if candidate.is_absolute() else (self._root / path).resolve()

    @property
    def default_cwd(self) -> Path:
        return self._root


class _FakeGate:
    """Structural ``GateLike`` whose prompts resolve instantly."""

    def __init__(self, *, answer: str = "ok", choice: str = "yes", action: str = "agree") -> None:
        self._answer = answer
        self._choice = choice
        self._action = action

    async def fire_questions(
        self, questions: list[dict[str, object]], tool_call_id: str = ""
    ) -> list[dict[str, object]]:
        return [{"selected": [self._choice], "free_text": self._answer} for _ in questions]

    async def fire_approval(
        self, gate_type: str, *, artifact_id: str | None = None, summary: str = ""
    ) -> ApprovalResponse:
        return ApprovalResponse(action=self._action, feedback="")


class _FakeCatalog:
    """Structural ``LocalCatalogLike``: canned results; any id starting ``bad`` is refused."""

    def __init__(self) -> None:
        self.added: list[dict[str, object]] = []

    async def list_catalog(self) -> dict[str, object]:
        return {"families": [], "context_knobs": [], "user_catalog_dir": "/home/u/.kodo/local_llms"}

    async def model_info(self, repo_id: str) -> dict[str, object]:
        if repo_id.startswith("bad"):
            raise ValueError(f"Hugging Face repository not found: {repo_id}")
        return {"repo_id": repo_id, "gguf_quants": [], "mtp_head_files": [], "readme": ""}

    async def gguf_header(self, repo_id: str, filename: str) -> dict[str, object]:
        if repo_id.startswith("bad"):
            raise ValueError("not a GGUF file")
        return {"architecture": "qwen35", "context_length": 262144, "nextn_predict_layers": 1}

    async def add_quant(self, fields: Mapping[str, object]) -> dict[str, object]:
        if str(fields.get("repo_id", "")).startswith("bad"):
            raise ValueError("builtin_mtp is false but the header has nextn_predict_layers = 1")
        self.added.append(dict(fields))
        return {
            "path": "/home/u/.kodo/local_llms/F/q.json",
            "name": str(fields["name"]),
            "base_llm": "F",
            "mtp_supported": True,
            "knobs": ["kv-cache"],
        }

    async def set_mtp_heads(self, base_llm: str, heads: Sequence[object]) -> dict[str, object]:
        if base_llm.startswith("bad"):
            raise ValueError(f"no catalog entry has base_llm {base_llm!r}")
        return {
            "path": "/home/u/.kodo/local_llms/F/mtp_sidecars.json",
            "heads": [],
            "added": ["q8_0"],
        }


class _FakeServices:
    """Structural ``EngineServices`` returning canned values."""

    def __init__(
        self,
        *,
        has_workspace: bool = True,
        root_paths: tuple[RootPath, ...] = (),
    ) -> None:
        self._has_workspace = has_workspace
        self._root_paths = root_paths
        self.info = SessionInfo(
            session_id="sess-main", session_name="Main", working_dir="", notes_enabled=True
        )
        self.catalog = _FakeCatalog()
        # The real Agent Builder service, over a temp user root, for the tests
        # that dispatch builder tools; left unset everywhere else.
        self.workshop: AgentWorkshopLike | None = None
        # Every plan widget this dispatcher pushed, so a plan test can assert the
        # user was shown the same state the model was told.
        self.plan_states: list[tuple[dict[str, object], str]] = []
        # Every review report_agent_review handed over; the engine reports one
        # per session, so a second is refused like the real one refuses it.
        self.reviews: list[AgentReview] = []

    def has_workspace(self) -> bool:
        return self._has_workspace

    def local_catalog(self) -> _FakeCatalog:
        return self.catalog

    def agent_workshop(self) -> AgentWorkshopLike:
        assert self.workshop is not None, "set services.workshop before dispatching builder tools"
        return self.workshop

    def root_paths(self) -> tuple[RootPath, ...]:
        return self._root_paths

    async def command_screening(self) -> None:
        return None

    def session_info(self) -> SessionInfo:
        return self.info

    async def run_subagent(
        self,
        caller: str,
        name: str,
        task_input: dict[str, object],
        max_rounds: int | None = None,
    ) -> dict[str, object]:
        return {"primary_path": "specs/sub.md", "paths": ["specs/sub.md"], "summary": "done"}

    async def run_dependency_manager(self, task_input: dict[str, object]) -> dict[str, object]:
        return {
            "status": "completed",
            "summary": "added foo",
            "commands_run": ["uv add foo"],
            "files_changed": ["pyproject.toml", "uv.lock"],
        }

    async def run_web_search_agent(
        self, task_input: dict[str, object], tool_call_id: str
    ) -> dict[str, object]:
        return {"themes": [], "note": "stub"}

    async def rollback(self, root: str, target_sha: str) -> None:
        return None

    async def disable_autonomous_mode(self) -> None:
        return None

    async def create_project(
        self, name: str = "", path: str | None = None, force: bool = False
    ) -> dict[str, object]:
        return {"path": path or "/tmp/new-project", "name": name}

    async def init_project(self, path: str) -> dict[str, object]:
        return {
            "path": path,
            "name": Path(path).name,
            "scaffolded": True,
            "already_scaffolded": False,
        }

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        return None

    async def emit_plan_state(self, plan: dict[str, object], reason: str, issue: str = "") -> None:
        self.plan_states.append((plan, reason))

    async def report_agent_review(self, review: AgentReview) -> str | None:
        if self.reviews:
            return "This session already reported its review; end your turn."
        self.reviews.append(review)
        return None


def _make_dispatcher(
    tmp_path: Path,
    *,
    agent_name: str = "test_agent",
    autonomous: bool = False,
    has_workspace: bool = True,
    root_paths: tuple[RootPath, ...] = (),
    util_paths: dict[str, Path] | None = None,
    output_schema: dict[str, object] | None = None,
    findings_dir: Path | None = None,
    findings_key: str = "",
    plan_dir: Path | None = None,
    services: _FakeServices | None = None,
    security_review: SecurityReviewLike | None = None,
) -> ToolDispatcher:
    session = SessionState()
    session.autonomous = autonomous
    session.effective_autonomous = autonomous
    return ToolDispatcher(
        resolver=_FakeResolver(tmp_path),
        gate=_FakeGate(),
        session=session,
        services=services
        or _FakeServices(
            has_workspace=has_workspace,
            root_paths=root_paths,
        ),
        agent_name=agent_name,
        session_id="sess-test",
        util_paths=util_paths,
        output_schema=output_schema,
        findings_dir=findings_dir,
        findings_key=findings_key,
        plan_dir=plan_dir,
        security_review=security_review,
    )


async def _dispatch(dispatcher: ToolDispatcher, name: str, payload: dict[str, object]) -> object:
    # Mutating tools require a non-blank `intent`; inject a default so each
    # case stays focused on its own compliance behavior (enforcement itself is
    # covered in test_tools_leaf.py).
    spec = DISPATCHABLE_TOOLS_BY_NAME.get(name)
    if spec is not None and requires_intent(spec) and "intent" not in payload:
        payload = {"intent": "exercise this tool in a compliance test", **payload}
    return json.loads(await dispatcher.dispatch(name, payload))


def _assert_compliant(name: str, parsed: object) -> dict[str, object]:
    """Assert *parsed* matches the tool's declared output schema.

    Returns the parsed dict for further assertions. Error envelopes are
    accepted as compliant by design. A top-level ``"diff"`` key is the one
    other sanctioned undeclared field (an engine-only side channel for the
    before/after diff link — see ``kodo.state.write_diff_files``); the engine
    pops it before normalizing, so this test mirrors that by stripping it too.
    """
    spec = DISPATCHABLE_TOOLS_BY_NAME[name]
    assert isinstance(parsed, dict), f"{name} returned a non-object: {parsed!r}"
    checked = {k: v for k, v in parsed.items() if k != "diff"}
    normalized, compliant = normalize_output(spec.output_schema, checked)
    if "error" in checked:
        assert compliant, f"{name} error envelope unexpectedly non-compliant"
        return parsed
    assert compliant, (
        f"{name} output {checked!r} is NOT compliant with its schema (normalized -> {normalized!r})"
    )
    # schema_compliance is engine-owned; tools must not emit it themselves.
    assert SCHEMA_COMPLIANCE_KEY not in checked, f"{name} must not declare schema_compliance itself"
    return parsed


async def _write_file(dispatcher: ToolDispatcher, path: str, content: str = "body") -> None:
    parsed = await _dispatch(dispatcher, "create_file", {"path": path, "content": content})
    assert isinstance(parsed, dict) and parsed.get("status") == "created", parsed


# ---------------------------------------------------------------------------
# Static spec invariants
# ---------------------------------------------------------------------------


def test_every_spec_has_well_formed_new_fields() -> None:
    for spec in ALL_TOOLS:
        assert isinstance(spec.security_impact, SecurityImpact), spec.name
        assert isinstance(spec.output_schema, dict) and spec.output_schema, spec.name
        # schema_compliance is engine-owned and must never be pre-declared.
        props = spec.output_schema.get("properties", {})
        assert SCHEMA_COMPLIANCE_KEY not in props, spec.name
        for vis_map in (spec.input_visibility, spec.output_visibility):
            for value in vis_map.values():
                assert value in VISIBILITY_VALUES, (spec.name, value)


def test_tool_result_succeeded_classification() -> None:
    """The success/✓ vs failure/✗ classifier driving the VSIX tool-name badge."""
    # Not-yet-known: no result has arrived.
    assert tool_result_succeeded(None) is None
    # Error envelope is always a failure, regardless of other keys.
    assert tool_result_succeeded({"error": "boom"}) is False
    assert tool_result_succeeded({"error": "boom", "exit_code": 0}) is False
    # run_command: only exit_code 0 succeeds; non-zero and null (timeout) fail.
    assert tool_result_succeeded({"exit_code": 0, "stdout": "", "stderr": ""}) is True
    assert tool_result_succeeded({"exit_code": 1, "stdout": "", "stderr": ""}) is False
    assert tool_result_succeeded({"exit_code": None, "stdout": "", "stderr": ""}) is False
    # Boolean success field (toolchain_*).
    assert tool_result_succeeded({"success": True, "log": ""}) is True
    assert tool_result_succeeded({"success": False, "log": ""}) is False
    # Plain compliant status envelope → success.
    assert tool_result_succeeded({"status": "created", "path": "a.txt"}) is True
    # schema_compliance is ignored: a repaired-but-successful result still passes.
    assert tool_result_succeeded({"status": "edited", SCHEMA_COMPLIANCE_KEY: False}) is True
    # Edit Control review gate: a rejected create_file/edit_file carries no
    # `error`/`exit_code`/`success` key, but is not a success either.
    assert tool_result_succeeded({"status": "rejected", "path": "a.txt"}) is False
    assert (
        tool_result_succeeded({"status": "rejected_with_feedback", "path": "a.txt", "feedback": []})
        is False
    )


_OBJ_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "count": {"type": "integer"}},
    "required": ["path"],
}


def test_augment_output_schema_adds_engine_field_without_mutating_input() -> None:
    original = json.loads(json.dumps(_OBJ_SCHEMA))
    augmented = augment_output_schema(_OBJ_SCHEMA)
    assert original == _OBJ_SCHEMA
    props = augmented["properties"]
    assert isinstance(props, dict)
    assert props[SCHEMA_COMPLIANCE_KEY]["type"] == "boolean"
    assert set(props) == {"path", "count", SCHEMA_COMPLIANCE_KEY}
    assert augmented["required"] == ["path", SCHEMA_COMPLIANCE_KEY]


def test_augment_output_schema_replaces_a_predeclared_engine_field() -> None:
    schema: dict[str, object] = {
        "type": "object",
        "properties": {SCHEMA_COMPLIANCE_KEY: {"type": "string", "description": "spoofed"}},
        "required": [SCHEMA_COMPLIANCE_KEY],
    }
    augmented = augment_output_schema(schema)
    props = augmented["properties"]
    assert isinstance(props, dict)
    assert props[SCHEMA_COMPLIANCE_KEY]["type"] == "boolean"
    assert augmented["required"] == [SCHEMA_COMPLIANCE_KEY]


def test_augment_output_schema_fills_in_missing_properties_and_required() -> None:
    augmented = augment_output_schema({"type": "object"})
    assert list(augmented["properties"]) == [SCHEMA_COMPLIANCE_KEY]  # type: ignore[call-overload]
    assert augmented["required"] == [SCHEMA_COMPLIANCE_KEY]


def test_augment_output_schema_augments_each_one_of_branch() -> None:
    schema: dict[str, object] = {"oneOf": [_OBJ_SCHEMA, {"type": "object"}, "not-a-schema"]}
    augmented = augment_output_schema(schema)
    branches = augmented["oneOf"]
    assert isinstance(branches, list)
    first, second, third = branches
    assert SCHEMA_COMPLIANCE_KEY in first["required"]
    assert SCHEMA_COMPLIANCE_KEY in second["required"]
    assert third == "not-a-schema"


@pytest.mark.parametrize(("raw", "text"), [(None, ""), (42, "42"), ("plain", "plain")])
def test_normalize_output_wraps_non_object_results(raw: object, text: str) -> None:
    normalized, compliant = normalize_output(_OBJ_SCHEMA, raw)
    assert compliant is False
    assert normalized == {"result": text, SCHEMA_COMPLIANCE_KEY: False}


def test_normalize_output_ignores_a_producer_supplied_compliance_flag() -> None:
    normalized, compliant = normalize_output(
        _OBJ_SCHEMA, {"path": "a.txt", SCHEMA_COMPLIANCE_KEY: False}
    )
    assert compliant is True
    assert normalized == {"path": "a.txt", SCHEMA_COMPLIANCE_KEY: True}


def test_normalize_output_drops_undeclared_and_backfills_required() -> None:
    normalized, compliant = normalize_output(_OBJ_SCHEMA, {"count": 2, "extra": True})
    assert compliant is False
    assert normalized == {"count": 2, "path": "", SCHEMA_COMPLIANCE_KEY: False}


def test_normalize_output_without_declared_properties_keeps_every_field() -> None:
    normalized, compliant = normalize_output({"type": "object"}, {"anything": 1})
    assert compliant is True
    assert normalized == {"anything": 1, SCHEMA_COMPLIANCE_KEY: True}


def test_normalize_output_one_of_picks_the_first_compliant_branch() -> None:
    other: dict[str, object] = {
        "type": "object",
        "properties": {"status": {"type": "string"}},
        "required": ["status"],
    }
    schema: dict[str, object] = {"oneOf": ["skip-me", _OBJ_SCHEMA, other]}
    normalized, compliant = normalize_output(schema, {"status": "done"})
    assert compliant is True
    assert normalized == {"status": "done", SCHEMA_COMPLIANCE_KEY: True}


def test_normalize_output_one_of_falls_back_to_first_branch_repair() -> None:
    other: dict[str, object] = {
        "type": "object",
        "properties": {"status": {"type": "string"}},
        "required": ["status"],
    }
    normalized, compliant = normalize_output({"oneOf": [_OBJ_SCHEMA, other]}, {"bogus": 1})
    assert compliant is False
    assert normalized == {"path": "", SCHEMA_COMPLIANCE_KEY: False}


def test_normalize_output_one_of_without_object_branches_wraps_the_result() -> None:
    normalized, compliant = normalize_output({"oneOf": ["x", 3]}, {"a": 1})
    assert compliant is False
    assert normalized == {"result": str({"a": 1}), SCHEMA_COMPLIANCE_KEY: False}


def test_visibility_keys_reference_declared_properties() -> None:
    for spec in ALL_TOOLS:
        in_props = set(spec.input_schema.get("properties", {}))
        out_props = set(spec.output_schema.get("properties", {}))
        assert set(spec.input_visibility) <= in_props, (spec.name, spec.input_visibility)
        assert set(spec.output_visibility) <= out_props, (spec.name, spec.output_visibility)


# ---------------------------------------------------------------------------
# File I/O tools
# ---------------------------------------------------------------------------


async def _assert_fs(d: ToolDispatcher, payload: dict[str, object]) -> None:
    """Dispatch one ``filesystem`` operation and assert the result is compliant."""
    _assert_compliant("filesystem", await _dispatch(d, "filesystem", payload))


@pytest.mark.asyncio
async def test_filesystem_file_ops_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    await _write_file(d, "a.txt", "x")
    # copy_file / move_file: success + missing-source error.
    await _assert_fs(d, {"operation": "copy_file", "source": "a.txt", "destination": "b.txt"})
    await _assert_fs(d, {"operation": "copy_file", "source": "no.txt", "destination": "c.txt"})
    await _assert_fs(d, {"operation": "move_file", "source": "b.txt", "destination": "d.txt"})
    await _assert_fs(d, {"operation": "move_file", "source": "no.txt", "destination": "e.txt"})
    # delete_file: success + already-gone error.
    await _assert_fs(d, {"operation": "delete_file", "path": "a.txt"})
    await _assert_fs(d, {"operation": "delete_file", "path": "a.txt"})
    # Unknown operation → error envelope.
    await _assert_fs(d, {"operation": "nope"})


@pytest.mark.asyncio
async def test_filesystem_dir_ops_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    (tmp_path / "src").mkdir()
    await _assert_fs(d, {"operation": "copy_dir", "source": "src", "destination": "dst"})
    # copy_dir onto an existing destination → error.
    await _assert_fs(d, {"operation": "copy_dir", "source": "src", "destination": "dst"})
    await _assert_fs(d, {"operation": "move_dir", "source": "dst", "destination": "moved"})
    await _assert_fs(d, {"operation": "delete_dir", "path": "src"})
    await _assert_fs(d, {"operation": "delete_dir", "path": "src"})


@pytest.mark.asyncio
async def test_create_file_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    _assert_compliant(
        "create_file", await _dispatch(d, "create_file", {"path": "a.txt", "content": "x"})
    )
    err = await _dispatch(d, "create_file", {"path": "a.txt", "content": "y"})
    assert isinstance(err, dict) and "error" in err
    _assert_compliant("create_file", err)


@pytest.mark.asyncio
async def test_create_directory_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    _assert_compliant("create_directory", await _dispatch(d, "create_directory", {"path": "src"}))
    # Succeeds again if the directory already exists.
    _assert_compliant("create_directory", await _dispatch(d, "create_directory", {"path": "src"}))


@pytest.mark.asyncio
async def test_edit_file_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    await _write_file(d, "a.txt", "x")
    _assert_compliant(
        "edit_file",
        await _dispatch(d, "edit_file", {"path": "a.txt", "old_string": "x", "new_string": "z"}),
    )
    _assert_compliant(
        "edit_file",
        await _dispatch(
            d, "edit_file", {"path": "missing.txt", "old_string": "x", "new_string": "z"}
        ),
    )


@pytest.mark.asyncio
async def test_run_command_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    ok = _assert_compliant(
        "run_command", await _dispatch(d, "run_command", {"command": "echo hi", "timeout": 10})
    )
    assert ok["exit_code"] == 0
    fail = _assert_compliant(
        "run_command", await _dispatch(d, "run_command", {"command": "exit 3", "timeout": 10})
    )
    assert fail["exit_code"] == 3


@pytest.mark.asyncio
async def test_read_file_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    await _write_file(d, "a.txt", "line1\nline2\nline3\n")
    _assert_compliant("read_file", await _dispatch(d, "read_file", {"path": "a.txt"}))
    _assert_compliant(
        "read_file",
        await _dispatch(
            d, "read_file", {"path": "a.txt", "ranges": [{"start_line": 1, "end_line": 2}]}
        ),
    )
    _assert_compliant("read_file", await _dispatch(d, "read_file", {"path": "missing.txt"}))
    _assert_compliant(
        "read_file",
        await _dispatch(
            d,
            "read_file",
            {"path": "a.txt", "ranges": [{"start_line": 1, "end_line": 1}], "pattern": "x"},
        ),
    )

    rg = find_util(kodo_user_dir(), "ripgrep")
    if rg is None:
        pytest.skip("ripgrep util not installed; pattern success path not exercised")
    d2 = _make_dispatcher(tmp_path, util_paths={"ripgrep": rg.path})
    await _write_file(d2, "b.txt", "needle here\nother\n")
    ok = _assert_compliant(
        "read_file", await _dispatch(d2, "read_file", {"path": "b.txt", "pattern": "needle"})
    )
    assert ok["matches"][0]["line"] == "needle here"


@pytest.mark.asyncio
async def test_read_attachment_compliance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Redirect the session attachments dir away from the real ~/.kodo home,
    # same reasoning as monkeypatching kodo_user_dir for the web_search state
    # tools above.
    attachments_dir = tmp_path / "attachments"
    monkeypatch.setattr(
        "kodo.tools._read_attachment.session_attachments_dir", lambda session_id: attachments_dir
    )
    attachments_dir.mkdir()
    attachment_id = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
    (attachments_dir / f"{attachment_id}__notes.txt").write_text("hello attachment")

    d = _make_dispatcher(tmp_path)
    ok = _assert_compliant(
        "read_attachment", await _dispatch(d, "read_attachment", {"attachment_id": attachment_id})
    )
    assert ok["filename"] == "notes.txt"
    assert ok["content"] == "hello attachment"

    _assert_compliant(
        "read_attachment",
        await _dispatch(d, "read_attachment", {"attachment_id": "not-a-uuid"}),
    )
    _assert_compliant(
        "read_attachment",
        await _dispatch(
            d, "read_attachment", {"attachment_id": "00000000-0000-0000-0000-000000000000"}
        ),
    )


@pytest.mark.asyncio
async def test_use_skill_compliance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Same reasoning as read_attachment above: redirect the skills root away
    # from the developer's real ~/.kodo so the run does not depend on (or see)
    # whatever they happen to have installed.
    skills_root = tmp_path / "skills"
    (skills_root / "pdf").mkdir(parents=True)
    (skills_root / "pdf" / "SKILL.md").write_text(
        "---\nname: pdf\ndescription: Work with PDF files.\n---\n\nUse pypdf.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("kodo.tools._use_skill.kodo_skills_dir", lambda: skills_root)

    d = _make_dispatcher(tmp_path)
    ok = _assert_compliant("use_skill", await _dispatch(d, "use_skill", {"name": "pdf"}))
    assert ok["name"] == "pdf"
    assert ok["instructions"] == "Use pypdf."
    assert ok["path"] == str(skills_root / "pdf")

    # Error paths: unknown name, traversal attempt, missing argument.
    _assert_compliant("use_skill", await _dispatch(d, "use_skill", {"name": "ghost"}))
    _assert_compliant("use_skill", await _dispatch(d, "use_skill", {"name": "../etc"}))
    _assert_compliant("use_skill", await _dispatch(d, "use_skill", {}))


@pytest.mark.asyncio
async def test_note_tools_compliance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    services = _FakeServices()
    d = _make_dispatcher(tmp_path, services=services)
    note: dict[str, object] = {
        "name": "Tests need a server",
        "category": "testing",
        "keywords": ["Server"],
        "text": "Start it first.",
        "scope": "global",
    }

    created = _assert_compliant("create_note", await _dispatch(d, "create_note", note))
    assert created["keywords"] == ["server"]
    found = _assert_compliant(
        "check_notes", await _dispatch(d, "check_notes", {"keywords": ["server"]})
    )
    assert found["total"] == 1

    # No match, no working directory, bad input, and notes switched off.
    _assert_compliant("check_notes", await _dispatch(d, "check_notes", {"keywords": ["x"]}))
    _assert_compliant("check_notes", await _dispatch(d, "check_notes", {}))
    _assert_compliant(
        "create_note", await _dispatch(d, "create_note", {**note, "scope": "project"})
    )
    _assert_compliant("create_note", await _dispatch(d, "create_note", {}))
    services.info = SessionInfo(
        session_id="s", session_name="n", working_dir="", notes_enabled=False
    )
    _assert_compliant("create_note", await _dispatch(d, "create_note", note))
    _assert_compliant("check_notes", await _dispatch(d, "check_notes", {"keywords": ["x"]}))


class _FakeReview:
    """A review in which every quote is found and no note was written yet."""

    note_written = False

    def find_sentence(self, source: str, quote: str) -> tuple[str, str]:
        return quote, ""

    def note_created(self, name: str, text: str) -> None:
        self.note_written = True


@pytest.mark.asyncio
async def test_security_note_tools_compliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    services = _FakeServices()
    services.info = SessionInfo(
        session_id="s", session_name="n", working_dir=str(tmp_path), notes_enabled=True
    )
    (holder,) = DISPATCHABLE_TOOLS_BY_NAME["create_security_note"].restricted_to
    d = _make_dispatcher(
        tmp_path, agent_name=holder, services=services, security_review=_FakeReview()
    )
    note: dict[str, object] = {
        "name": "Docs need fonts",
        "keywords": ["Docs"],
        "text": "The build downloads fonts.",
        "permission": {"source": "prompt", "quote": "Docker is fine here."},
    }

    created = _assert_compliant(
        "create_security_note", await _dispatch(d, "create_security_note", note)
    )
    assert created["permission"] == "verified"
    found = _assert_compliant(
        "check_security_notes", await _dispatch(d, "check_security_notes", {"keywords": ["docs"]})
    )
    assert found["total"] == 1

    # A second note, bad input, and no working directory.
    _assert_compliant("create_security_note", await _dispatch(d, "create_security_note", note))
    _assert_compliant("check_security_notes", await _dispatch(d, "check_security_notes", {}))
    services.info = SessionInfo(
        session_id="s", session_name="n", working_dir="", notes_enabled=True
    )
    _assert_compliant(
        "check_security_notes", await _dispatch(d, "check_security_notes", {"keywords": ["docs"]})
    )


# ---------------------------------------------------------------------------
# Workspace search tools (get_root_paths / find_files / find_text_in_files)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_root_paths_compliance(tmp_path: Path) -> None:
    roots = (RootPath(name="proj", path=str(tmp_path)),)
    d = _make_dispatcher(tmp_path, root_paths=roots)
    parsed = _assert_compliant("get_root_paths", await _dispatch(d, "get_root_paths", {}))
    assert parsed["roots"] == [{"name": "proj", "path": str(tmp_path)}]
    # Degenerate (no roots synced) is still a compliant, empty result.
    empty = _make_dispatcher(tmp_path)
    _assert_compliant("get_root_paths", await _dispatch(empty, "get_root_paths", {}))


@pytest.mark.asyncio
async def test_get_root_paths_works_with_no_workspace_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``get_root_paths`` deliberately has no ``requires_project`` gate: with no
    project/workspace bound yet it returns an empty ``roots`` list — itself the
    signal to call ``scaffold_new_project`` first — rather than the generic
    ``NO_PROJECT_ERROR`` every other native tool returns in that state."""
    scratch_root = tmp_path / "scratch"
    monkeypatch.setattr(
        "kodo.tools._get_root_paths.session_temp_dir", lambda session_id: scratch_root
    )
    d = _make_dispatcher(tmp_path, has_workspace=False)
    parsed = _assert_compliant("get_root_paths", await _dispatch(d, "get_root_paths", {}))
    assert parsed["roots"] == []
    # `temporary: true` never needed a project either, before or after.
    temp = _assert_compliant(
        "get_root_paths", await _dispatch(d, "get_root_paths", {"temporary": True})
    )
    assert temp["roots"] == [{"name": "scratch", "path": str(scratch_root)}]


@pytest.mark.asyncio
async def test_find_files_compliance(tmp_path: Path) -> None:
    # Util-missing and bad-input paths return compliant error envelopes.
    d = _make_dispatcher(tmp_path)
    _assert_compliant("find_files", await _dispatch(d, "find_files", {}))
    _assert_compliant("find_files", await _dispatch(d, "find_files", {"root": str(tmp_path)}))

    fd = find_util(kodo_user_dir(), "fd")
    if fd is None:
        pytest.skip("fd util not installed; success path not exercised")
    (tmp_path / "alpha.py").write_text("x", encoding="utf-8")
    (tmp_path / "beta.txt").write_text("y", encoding="utf-8")
    d = _make_dispatcher(tmp_path, util_paths={"fd": fd.path})
    ok = _assert_compliant(
        "find_files",
        await _dispatch(d, "find_files", {"root": str(tmp_path), "extension": "py"}),
    )
    assert ok["files"] == ["alpha.py"]
    assert ok["count"] == 1 and ok["truncated"] is False


@pytest.mark.asyncio
async def test_find_text_in_files_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    _assert_compliant("find_text_in_files", await _dispatch(d, "find_text_in_files", {}))
    _assert_compliant(
        "find_text_in_files",
        await _dispatch(d, "find_text_in_files", {"query": "x", "root": str(tmp_path)}),
    )

    rg = find_util(kodo_user_dir(), "ripgrep")
    if rg is None:
        pytest.skip("ripgrep util not installed; success path not exercised")
    (tmp_path / "a.py").write_text("needle here\nother\n", encoding="utf-8")
    d = _make_dispatcher(tmp_path, util_paths={"ripgrep": rg.path})
    ok = _assert_compliant(
        "find_text_in_files",
        await _dispatch(d, "find_text_in_files", {"query": "needle", "root": str(tmp_path)}),
    )
    assert ok["matches"] == [{"path": "a.py", "line": 1, "text": "needle here"}]
    assert ok["count"] == 1 and ok["truncated"] is False


# ---------------------------------------------------------------------------
# Guided-dev tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guided_dev_status_compliance(tmp_path: Path) -> None:
    roots = (RootPath(name="proj", path=str(tmp_path)),)
    d = _make_dispatcher(tmp_path, root_paths=roots)
    _assert_compliant("guided_dev_status", await _dispatch(d, "guided_dev_status", {}))
    (tmp_path / "specs").mkdir()
    await _write_file(d, "specs/a.md", "x")
    _assert_compliant("guided_dev_status", await _dispatch(d, "guided_dev_status", {}))


@pytest.mark.asyncio
async def test_get_findings_compliance(tmp_path: Path) -> None:
    roots = (RootPath(name="proj", path=str(tmp_path)),)
    findings_dir = tmp_path / "findings"
    # No scope bound (outside a review round, or a first pass) → an empty list,
    # which is a normal answer rather than an error (doc/FINDINGS.md §3).
    d = _make_dispatcher(tmp_path, root_paths=roots)
    empty = _assert_compliant("get_findings", await _dispatch(d, "get_findings", {}))
    assert empty["findings"] == []
    # Scoped, with a real backlog behind it, in both list modes. The key is a
    # work product id, and ids are minted from each finding's own first location
    # rather than a per-log counter — so they are read back, never hardcoded.
    work_product = "proj/kodo_architect"
    apply_findings(
        findings_dir,
        work_product,
        reviewer="kodo_architect_critic",
        updates=[
            {
                "kind": "gap",
                "description": "missing",
                "locations": [{"path": "proj/specs/a.md", "first_line": 4, "last_line": 4}],
            },
            {
                "kind": "gap",
                "description": "two",
                "locations": [{"path": "proj/specs/a.md", "first_line": 9, "last_line": 9}],
            },
        ],
        project="proj",
        agent="kodo_architect",
    )
    first_id, second_id = [f["id"] for f in read_findings(findings_dir, work_product)]
    apply_findings(
        findings_dir,
        work_product,
        reviewer="kodo_architect_critic",
        updates=[{"id": first_id, "state": "fixed"}],
    )
    scoped = _make_dispatcher(
        tmp_path,
        root_paths=roots,
        findings_dir=findings_dir,
        findings_key=work_product,
    )
    outstanding = _assert_compliant("get_findings", await _dispatch(scoped, "get_findings", {}))
    assert [f["id"] for f in outstanding["findings"]] == [second_id]  # type: ignore[index,union-attr]
    everything = _assert_compliant(
        "get_findings", await _dispatch(scoped, "get_findings", {"show_all": True})
    )
    assert [f["id"] for f in everything["findings"]] == [  # type: ignore[index,union-attr]
        first_id,
        second_id,
    ]


@pytest.mark.asyncio
async def test_get_plan_compliance(tmp_path: Path) -> None:
    roots = (RootPath(name="proj", path=str(tmp_path)),)
    plan_dir = tmp_path / "plan"
    # No plan in the session → `plan: null`, a normal answer rather than an error
    # (doc/PLANNING.md §3), and no widget pushed — there is nothing to show.
    services = _FakeServices(root_paths=roots)
    d = _make_dispatcher(tmp_path, root_paths=roots, plan_dir=plan_dir, services=services)
    empty = _assert_compliant("get_plan", await _dispatch(d, "get_plan", {}))
    assert empty["plan"] is None
    assert services.plan_states == []
    # With a plan behind it, the tool reports it and refreshes the user's widget.
    # The two are projections of one state (kodo.plan._views), and they differ in
    # exactly one way: the model is handed the current task in full, the widget a
    # bare id. Neither is ever given a list of task bodies.
    create_plan(
        plan_dir,
        created_by="kodo_planner",
        context="the parser lives in src/parse.py",
        tasks=[
            {"title": "Extract the parser", "instructions": "move it", "acceptance": "tests pass"},
            {"title": "Rewire the CLI"},
        ],
    )
    step_plan(plan_dir)
    read = _assert_compliant("get_plan", await _dispatch(d, "get_plan", {}))
    plan = read["plan"]
    assert [t["status"] for t in plan["tasks"]] == ["in_progress", "not_started"]  # type: ignore[index,union-attr]
    assert plan["current_task"]["instructions"] == "move it"  # type: ignore[index,call-overload]
    assert set(plan["tasks"][0]) == {"id", "title", "status"}  # type: ignore[index,call-overload]
    shown, reason = services.plan_states[0]
    assert reason == "read"
    assert shown["current_task"] == 1
    assert shown["tasks"] == plan["tasks"]  # type: ignore[index,call-overload]
    assert all("instructions" not in t for t in shown["tasks"])  # type: ignore[union-attr]
    # No plan directory bound at all (a run with no session store) → same empty
    # answer, still not an exception.
    unbound = _make_dispatcher(tmp_path, root_paths=roots)
    assert _assert_compliant("get_plan", await _dispatch(unbound, "get_plan", {}))["plan"] is None


@pytest.mark.asyncio
async def test_plan_step_forward_compliance(tmp_path: Path) -> None:
    roots = (RootPath(name="proj", path=str(tmp_path)),)
    plan_dir = tmp_path / "plan"
    services = _FakeServices(root_paths=roots)
    d = _make_dispatcher(tmp_path, root_paths=roots, plan_dir=plan_dir, services=services)
    # Stepping with no plan is a *soft* failure: a compliant error envelope the
    # agent can act on, never an exception (doc/PLANNING.md §4).
    no_plan = _assert_compliant("plan_step_forward", await _dispatch(d, "plan_step_forward", {}))
    assert "error" in no_plan  # type: ignore[operator]
    create_plan(
        plan_dir,
        created_by="kodo_planner",
        context="ctx",
        tasks=[{"title": "Only task", "instructions": "do the thing", "acceptance": "it is done"}],
    )
    # One task takes two steps: the first starts it, the second completes it.
    started = _assert_compliant("plan_step_forward", await _dispatch(d, "plan_step_forward", {}))
    # The step hands back the whole task it started — the planner's own brief for
    # the work about to happen — while `tasks` stays a titles-and-statuses ledger.
    current = started["plan"]["current_task"]  # type: ignore[index,call-overload]
    assert current["id"] == 1
    assert current["instructions"] == "do the thing"
    assert current["acceptance"] == "it is done"
    assert set(started["plan"]["tasks"][0]) == {"id", "title", "status"}  # type: ignore[index,call-overload]
    assert started["plan"]["complete"] is False  # type: ignore[index,call-overload]
    finished = _assert_compliant("plan_step_forward", await _dispatch(d, "plan_step_forward", {}))
    assert finished["plan"]["complete"] is True  # type: ignore[index,call-overload]
    assert finished["plan"]["current_task"] is None  # type: ignore[index,call-overload]
    # Past the end is the other soft failure, not a step and not a crash.
    past_end = _assert_compliant("plan_step_forward", await _dispatch(d, "plan_step_forward", {}))
    assert "error" in past_end  # type: ignore[operator]
    # Every successful step showed the user the state it returned; the refused
    # ones showed nothing.
    assert [reason for _, reason in services.plan_states] == ["step", "step"]


@pytest.mark.asyncio
async def test_plan_step_forward_abandon_compliance(tmp_path: Path) -> None:
    """``abandon_plan: true`` is the legal escape from an unfinished plan — the
    same tool, because advancing and closing are one decision's two sides."""
    roots = (RootPath(name="proj", path=str(tmp_path)),)
    plan_dir = tmp_path / "plan"
    services = _FakeServices(root_paths=roots)
    d = _make_dispatcher(tmp_path, root_paths=roots, plan_dir=plan_dir, services=services)
    # Abandoning with no plan is a soft failure, like stepping with no plan.
    empty = _assert_compliant(
        "plan_step_forward", await _dispatch(d, "plan_step_forward", {"abandon_plan": True})
    )
    assert "error" in empty  # type: ignore[operator]
    create_plan(
        plan_dir,
        created_by="kodo_planner",
        context="ctx",
        tasks=[{"title": "first"}, {"title": "second"}],
    )
    await _dispatch(d, "plan_step_forward", {})  # task 1 underway
    closed_out = _assert_compliant(
        "plan_step_forward",
        await _dispatch(
            d, "plan_step_forward", {"abandon_plan": True, "reason": "user redirected"}
        ),
    )
    plan = closed_out["plan"]
    assert plan["abandoned"] is True  # type: ignore[index,call-overload]
    assert plan["complete"] is False  # type: ignore[index,call-overload]
    assert plan["abandon_reason"] == "user redirected"  # type: ignore[index,call-overload]
    # The statuses are untouched: abandoning closes a plan, it never backfills it.
    assert [t["status"] for t in plan["tasks"]] == [  # type: ignore[index,union-attr]
        "in_progress",
        "not_started",
    ]
    # Stepping an abandoned plan is refused, softly.
    stepped = _assert_compliant("plan_step_forward", await _dispatch(d, "plan_step_forward", {}))
    assert "error" in stepped  # type: ignore[operator]
    assert [reason for _, reason in services.plan_states] == ["step", "abandoned"]


@pytest.mark.asyncio
async def test_toolchain_build_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    steps = {"build": True, "static_analysis": False, "test": False}
    # project_path is mandatory → compliant error envelope without it.
    missing = _assert_compliant("toolchain_build", await _dispatch(d, "toolchain_build", steps))
    assert isinstance(missing, dict) and "project_path" in str(missing["error"])
    # No scripts yet → compliant failure envelope with a helpful step log.
    payload: dict[str, object] = {"project_path": str(tmp_path), **steps}
    no_scripts = _assert_compliant(
        "toolchain_build", await _dispatch(d, "toolchain_build", payload)
    )
    assert isinstance(no_scripts, dict) and no_scripts["success"] is False
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    if os.name == "posix":
        build_script = scripts / "build.sh"
        build_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        build_script.chmod(0o755)
    else:
        build_script = scripts / "build.ps1"
        build_script.write_text("exit 0\n", encoding="utf-8")
    # Absolute project_path runs the script; a relative one resolves through
    # the run's resolver ("." = the project root in Guided mode).
    built = _assert_compliant("toolchain_build", await _dispatch(d, "toolchain_build", payload))
    assert isinstance(built, dict) and built["success"] is True
    relative = _assert_compliant(
        "toolchain_build", await _dispatch(d, "toolchain_build", {"project_path": ".", **steps})
    )
    assert isinstance(relative, dict) and relative["success"] is True


@pytest.mark.asyncio
async def test_toolchain_deps_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    # project_root_path is mandatory → compliant error envelope without it.
    missing = _assert_compliant(
        "toolchain_deps", await _dispatch(d, "toolchain_deps", {"action": "add", "name": "foo"})
    )
    assert isinstance(missing, dict) and missing["success"] is False
    assert "project_root_path" in missing["message"]
    parsed = _assert_compliant(
        "toolchain_deps",
        await _dispatch(
            d,
            "toolchain_deps",
            {"project_root_path": str(tmp_path), "action": "add", "name": "foo"},
        ),
    )
    # The sub-agent's structured result is mapped onto the tool envelope.
    assert parsed["success"] is True
    assert parsed["status"] == "completed"
    assert parsed["commands_run"] == ["uv add foo"]


class _NoDepsMdServices(_FakeServices):
    """Dependency manager reporting no DEPENDENCIES.md, as on an unset-up project."""

    async def run_dependency_manager(self, task_input: dict[str, object]) -> dict[str, object]:
        return {"status": "dependencies_md_missing", "summary": "no DEPENDENCIES.md at root"}


@pytest.mark.asyncio
async def test_toolchain_deps_missing_dependencies_md_returns_remediation(tmp_path: Path) -> None:
    session = SessionState()
    d = ToolDispatcher(
        resolver=_FakeResolver(tmp_path),
        gate=_FakeGate(),
        session=session,
        services=_NoDepsMdServices(),
        agent_name="kodo_coder",
        session_id="sess-test",
    )
    parsed = _assert_compliant(
        "toolchain_deps",
        await _dispatch(
            d,
            "toolchain_deps",
            {"project_root_path": str(tmp_path), "action": "add", "name": "foo"},
        ),
    )
    assert parsed["success"] is False
    assert parsed["status"] == "dependencies_md_missing"
    # The caller gets an actionable sub-prompt naming the toolchain-setup route.
    assert "kodo_toolchain_builder" in parsed["message"]
    assert "run_subagent" in parsed["message"]


# ---------------------------------------------------------------------------
# Control tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ask_user_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    res = _assert_compliant(
        "ask_user",
        await _dispatch(
            d,
            "ask_user",
            {
                "questions": [
                    {"question": "Which DB?", "kind": "single_choice", "options": ["PostgreSQL"]},
                    {
                        "question": "Which features?",
                        "kind": "multi_choice",
                        "options": ["Auth", "Billing"],
                    },
                ]
            },
        ),
    )
    answers = res["answers"]
    assert isinstance(answers, list) and len(answers) == 2
    assert all("selected" in a and "free_text" in a for a in answers)


@pytest.mark.asyncio
async def test_ask_user_rejects_malformed_batches(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path)
    # No questions at all.
    res = await _dispatch(d, "ask_user", {})
    assert "error" in res
    # A question without candidate options.
    res = await _dispatch(
        d,
        "ask_user",
        {"questions": [{"question": "q?", "kind": "single_choice", "options": []}]},
    )
    assert "error" in res
    # An invalid kind.
    res = await _dispatch(
        d,
        "ask_user",
        {"questions": [{"question": "q?", "kind": "free_text", "options": ["a"]}]},
    )
    assert "error" in res


# ---------------------------------------------------------------------------
# Guide tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_subagent_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_guide")
    _assert_compliant(
        "run_subagent",
        await _dispatch(
            d,
            "run_subagent",
            {"name": "kodo_narrative_author", "task_input": {"instructions": "go"}},
        ),
    )


@pytest.mark.asyncio
async def test_return_result_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_coder")
    _assert_compliant(
        "return_result",
        await _dispatch(
            d,
            "return_result",
            {"result": {"primary_path": "src/a.py", "paths": ["src/a.py"], "summary": "s"}},
        ),
    )


@pytest.mark.asyncio
async def test_return_result_captures_normalized_output_and_stops(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "properties": {"verdict": {"type": "string"}, "concerns": {"type": "array"}},
        "required": ["verdict", "concerns"],
    }
    d = _make_dispatcher(tmp_path, agent_name="kodo_architect_critic", output_schema=schema)
    await _dispatch(
        d,
        "return_result",
        {"result": {"verdict": "rejected", "concerns": [{"kind": "gap"}], "stray": 1}},
    )
    # The run ends after return_result, and the engine reads the normalized result.
    assert d.stop_requested
    out = d.returned_output
    assert out is not None
    assert out["verdict"] == "rejected"
    assert "stray" not in out  # undeclared field dropped by normalize_output
    assert out["schema_compliance"] is False  # because a field was dropped


@pytest.mark.asyncio
async def test_rollback_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_guide")
    _assert_compliant(
        "rollback", await _dispatch(d, "rollback", {"root": "proj", "target_sha": "abc123"})
    )
    _assert_compliant(
        "rollback", await _dispatch(d, "rollback", {"root": "proj", "target_sha": ""})
    )
    # Error: missing root.
    _assert_compliant("rollback", await _dispatch(d, "rollback", {"target_sha": "abc123"}))


@pytest.mark.asyncio
async def test_finalize_project_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_guide")
    _assert_compliant("finalize_project", await _dispatch(d, "finalize_project", {}))


@pytest.mark.asyncio
async def test_disable_autonomous_mode_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_guide")
    _assert_compliant(
        "disable_autonomous_mode",
        await _dispatch(d, "disable_autonomous_mode", {"reason": "loop"}),
    )


@pytest.mark.asyncio
async def test_scaffold_new_project_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_guide")
    # No `path`: the create-new-project (name-based) branch.
    _assert_compliant(
        "scaffold_new_project",
        await _dispatch(d, "scaffold_new_project", {"name": "My Todo App"}),
    )
    # Empty name and no path is rejected with the universal error envelope.
    _assert_compliant(
        "scaffold_new_project",
        await _dispatch(d, "scaffold_new_project", {"name": "   "}),
    )
    # `path` given: the existing-directory (init) branch.
    target = tmp_path / "existing-project"
    _assert_compliant(
        "scaffold_new_project",
        await _dispatch(d, "scaffold_new_project", {"path": str(target)}),
    )
    # Blank path falls through to the no-path branch, which then requires name.
    _assert_compliant(
        "scaffold_new_project",
        await _dispatch(d, "scaffold_new_project", {"path": "   "}),
    )


class _WebSearchAgentFailsServices(_FakeServices):
    """``run_web_search_agent`` blows up, as if the agent turn itself failed."""

    async def run_web_search_agent(
        self, task_input: dict[str, object], tool_call_id: str
    ) -> dict[str, object]:
        raise RuntimeError("agent turn exploded")


@pytest.mark.asyncio
async def test_web_search_compliance(tmp_path: Path) -> None:
    # WebSearchTool is a thin wrapper: it validates/clamps input and returns
    # whatever the web_search agent (via EngineServices.run_web_search_agent)
    # produced, verbatim.
    d = _make_dispatcher(tmp_path, agent_name="kodo_investigator")
    parsed = _assert_compliant(
        "web_search",
        await _dispatch(d, "web_search", {"query": "how to parse RFC 3339 in python"}),
    )
    assert parsed["themes"] == []
    assert parsed["note"] == "stub"
    # Missing query is rejected with the universal error envelope.
    _assert_compliant("web_search", await _dispatch(d, "web_search", {}))

    # A service-level failure (the agent turn itself blowing up) degrades to a
    # compliant themes:[]/note result rather than raising.
    session = SessionState()
    failing = ToolDispatcher(
        resolver=_FakeResolver(tmp_path),
        gate=_FakeGate(),
        session=session,
        services=_WebSearchAgentFailsServices(),
        agent_name="kodo_investigator",
        session_id="sess-test",
    )
    failed = _assert_compliant(
        "web_search", await _dispatch(failing, "web_search", {"query": "anything"})
    )
    assert failed["themes"] == []
    assert "failed" in failed["note"].lower()


@pytest.mark.asyncio
async def test_read_webpage_compliance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the pipeline off the real network: an unopenable browser makes the
    # handler degrade to the universal error envelope.
    class _NoBrowserSession:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> object:
            raise WebsearchBrowserUnavailableError("no browser in tests")

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr("kodo.tools._read_webpage.BrowserSession", _NoBrowserSession)
    d = _make_dispatcher(tmp_path, agent_name="kodo_investigator")
    _assert_compliant(
        "read_webpage",
        await _dispatch(d, "read_webpage", {"url": "https://example.com/docs"}),
    )
    # Missing url is rejected with the universal error envelope.
    _assert_compliant("read_webpage", await _dispatch(d, "read_webpage", {}))
    # A private-network URL is rejected by the SSRF guard, also as an error.
    _assert_compliant(
        "read_webpage",
        await _dispatch(d, "read_webpage", {"url": "http://127.0.0.1:8080/admin"}),
    )
    # An unsupported browser/content_filter value is also a universal error.
    _assert_compliant(
        "read_webpage",
        await _dispatch(d, "read_webpage", {"url": "https://example.com/docs", "browser": "nope"}),
    )


@pytest.mark.asyncio
async def test_query_search_engine_compliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeSession:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        @property
        def browser(self) -> object:
            return object()

    monkeypatch.setattr("kodo.tools._query_search_engine.BrowserSession", _FakeSession)

    async def _fake_hits(browser: object, engine: object, query: str) -> list[dict[str, str]]:
        return [{"url": "https://example.com/a", "title": "A", "snippet": "..."}]

    monkeypatch.setattr("kodo.tools._query_search_engine.query_via_browser", _fake_hits)
    d = _make_dispatcher(tmp_path, agent_name="web_search")
    parsed = _assert_compliant(
        "query_search_engine",
        await _dispatch(d, "query_search_engine", {"engine": "duckduckgo", "query": "asyncio"}),
    )
    assert parsed["hits"][0]["url"] == "https://example.com/a"

    # An engine wall (the query function returns None) is a compliant error,
    # distinct from a legitimate empty hits list.
    async def _fake_blocked(browser: object, engine: object, query: str) -> None:
        return None

    monkeypatch.setattr("kodo.tools._query_search_engine.query_via_browser", _fake_blocked)
    blocked = _assert_compliant(
        "query_search_engine",
        await _dispatch(d, "query_search_engine", {"engine": "google", "query": "x"}),
    )
    assert "error" in blocked

    # Unknown engine / query missing / bad browser -> universal error envelope.
    _assert_compliant(
        "query_search_engine",
        await _dispatch(d, "query_search_engine", {"engine": "altavista", "query": "x"}),
    )
    _assert_compliant(
        "query_search_engine", await _dispatch(d, "query_search_engine", {"engine": "google"})
    )


@pytest.mark.asyncio
async def test_get_and_update_web_search_state_compliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Redirect the state file away from the real ~/.kodo home, same reasoning
    # as monkeypatching BrowserSession for the browser-backed tools above.
    monkeypatch.setattr("kodo.tools._get_web_search_state.kodo_user_dir", lambda: tmp_path)
    monkeypatch.setattr("kodo.tools._update_web_search_state.kodo_user_dir", lambda: tmp_path)
    d = _make_dispatcher(tmp_path, agent_name="web_search")

    empty = _assert_compliant(
        "get_web_search_state", await _dispatch(d, "get_web_search_state", {})
    )
    assert empty["state"] == {}

    _assert_compliant(
        "update_web_search_state",
        await _dispatch(d, "update_web_search_state", {"key": "google_status", "value": "blocked"}),
    )
    after_write = _assert_compliant(
        "get_web_search_state", await _dispatch(d, "get_web_search_state", {})
    )
    assert after_write["state"] == {"google_status": "blocked"}

    # Deleting via an empty-string value.
    _assert_compliant(
        "update_web_search_state",
        await _dispatch(d, "update_web_search_state", {"key": "google_status", "value": ""}),
    )
    after_delete = _assert_compliant(
        "get_web_search_state", await _dispatch(d, "get_web_search_state", {})
    )
    assert after_delete["state"] == {}

    # Missing key/value -> universal error envelope.
    _assert_compliant(
        "update_web_search_state", await _dispatch(d, "update_web_search_state", {"key": "x"})
    )


@pytest.mark.asyncio
async def test_wait_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="web_search")
    _assert_compliant("wait", await _dispatch(d, "wait", {"seconds": 0.01}))
    # Omitted seconds still compliant (falls back to the tool's own default);
    # not exercised at full length here to keep the test fast.


@pytest.mark.asyncio
async def test_remaining_time_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="web_search")
    # No deadline set on this context -> fails closed at 0, still compliant.
    parsed = _assert_compliant("remaining_time", await _dispatch(d, "remaining_time", {}))
    assert parsed["remaining_seconds"] == 0.0


@pytest.mark.asyncio
async def test_model_importer_read_tools_compliance(tmp_path: Path) -> None:
    d = _make_dispatcher(tmp_path, agent_name="kodo_model_importer")
    _assert_compliant("list_local_llms", await _dispatch(d, "list_local_llms", {}))
    info = _assert_compliant(
        "read_hf_model", await _dispatch(d, "read_hf_model", {"repo_id": "unsloth/X-GGUF"})
    )
    assert info["repo_id"] == "unsloth/X-GGUF"
    header = _assert_compliant(
        "read_gguf_header",
        await _dispatch(d, "read_gguf_header", {"repo_id": "unsloth/X-GGUF", "filename": "x.gguf"}),
    )
    assert header["nextn_predict_layers"] == 1
    # The service's refusals and missing arguments come back as error envelopes.
    for name, payload in (
        ("read_hf_model", {"repo_id": "bad/repo"}),
        ("read_hf_model", {}),
        ("read_gguf_header", {"repo_id": "bad/repo", "filename": "x.gguf"}),
        ("read_gguf_header", {"repo_id": "unsloth/X-GGUF"}),
    ):
        parsed = _assert_compliant(name, await _dispatch(d, name, payload))
        assert "error" in parsed, (name, payload)

    class _UnreadableCatalog(_FakeCatalog):
        async def list_catalog(self) -> dict[str, object]:
            raise ValueError("the user catalog directory cannot be listed")

    services = _FakeServices()
    services.catalog = _UnreadableCatalog()
    broken = _make_dispatcher(tmp_path, agent_name="kodo_model_importer", services=services)
    parsed = _assert_compliant("list_local_llms", await _dispatch(broken, "list_local_llms", {}))
    assert "cannot be listed" in str(parsed["error"])


@pytest.mark.asyncio
async def test_model_importer_write_tools_compliance(tmp_path: Path) -> None:
    services = _FakeServices()
    d = _make_dispatcher(tmp_path, agent_name="kodo_model_importer", services=services)
    fields: dict[str, object] = {"name": "q", "repo_id": "unsloth/X-GGUF", "filename": "x.gguf"}
    added = _assert_compliant(
        "add_local_llm_quant", await _dispatch(d, "add_local_llm_quant", fields)
    )
    assert added["name"] == "q"
    # The call's own fields reach the service untouched — it does the validating.
    assert services.catalog.added == [fields]
    refused = _assert_compliant(
        "add_local_llm_quant",
        await _dispatch(d, "add_local_llm_quant", {**fields, "repo_id": "bad/repo"}),
    )
    assert "nextn_predict_layers" in str(refused["error"])

    head = {
        "id": "q8_0",
        "repo_id": "unsloth/X-GGUF",
        "filename": "MTP/h.gguf",
        "quant_type": "Q8_0",
    }
    heads = _assert_compliant(
        "set_mtp_heads", await _dispatch(d, "set_mtp_heads", {"base_llm": "F", "heads": [head]})
    )
    assert heads["added"] == ["q8_0"]
    for payload in ({"base_llm": "bad", "heads": [head]}, {"base_llm": "F", "heads": []}, {}):
        parsed = _assert_compliant("set_mtp_heads", await _dispatch(d, "set_mtp_heads", payload))
        assert "error" in parsed, payload


def _builder_dispatcher(tmp_path: Path) -> ToolDispatcher:
    """A dispatcher whose builder tools reach a real workshop over a temp user root."""
    services = _FakeServices()
    registry = AgentRegistry(
        PACKAGED_AGENTS_DIR, skills_dir=tmp_path / "skills", user_dir=tmp_path / "agents"
    )
    services.workshop = AgentWorkshop(registry)
    return _make_dispatcher(tmp_path, agent_name="kodo_agent_builder", services=services)


_DRAFT_SUBAGENT = """---
name: acme_note_taker
tools:
  - read_file
---
# Note Taker

You are **Note Taker**: you summarize one file into three bullet points.

## Purpose

Note Taker summarizes one file into three bullet points.

## Inputs

- **`instructions`** — the file to summarize.

## Workflow

1. Read the file with `read_file`.

## Reporting

Call `return_result` once, last.

## What to Avoid

- Free-form output in place of `return_result`.

{SHARED:working_rules}

{SHARED:security}
"""

_DRAFT_SPEC: dict[str, object] = {
    "input_schema": {"shape": "raw", "schema": {"type": "object", "properties": {}}},
    "output_schema": {"shape": "raw", "schema": {"type": "object", "properties": {}}},
}


@pytest.mark.asyncio
async def test_agent_builder_read_tools_compliance(tmp_path: Path) -> None:
    d = _builder_dispatcher(tmp_path)
    listed = _assert_compliant("list_agents", await _dispatch(d, "list_agents", {}))
    assert any(row["name"] == "kodo_guide" for row in listed["agents"])  # type: ignore[union-attr]
    tools = _assert_compliant("list_tools", await _dispatch(d, "list_tools", {}))
    assert "return_result" not in {row["name"] for row in tools["tools"]}  # type: ignore[union-attr]
    read = _assert_compliant("read_agent", await _dispatch(d, "read_agent", {"name": "kodo_guide"}))
    assert read["source"] == "builtin"
    assert "error" not in read
    report = _assert_compliant(
        "validate_agent", await _dispatch(d, "validate_agent", {"name": "kodo_guide"})
    )
    assert report["load"] == "ok"
    assert "error" not in report
    lint = _assert_compliant(
        "lint_agent",
        await _dispatch(
            d,
            "lint_agent",
            {"kind": "subagent", "name": "acme_note_taker", "prompt": _DRAFT_SUBAGENT},
        ),
    )
    assert lint["findings"] == []
    for name, payload in (
        ("read_agent", {"name": "acme_missing"}),
        ("read_agent", {}),
        ("validate_agent", {"name": "acme_missing"}),
        ("validate_agent", {}),
        ("lint_agent", {"kind": "subagent", "name": "acme_x", "prompt": "no frontmatter"}),
        ("lint_agent", {"kind": "subagent", "name": "acme_x"}),
    ):
        parsed = _assert_compliant(name, await _dispatch(d, name, payload))
        assert "error" in parsed, (name, payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["read_agent", "validate_agent"])
async def test_agent_builder_read_tools_keep_a_broken_agents_error(
    tool_name: str, tmp_path: Path
) -> None:
    (tmp_path / "agents" / "acme_broken").mkdir(parents=True)
    d = _builder_dispatcher(tmp_path)
    parsed = await _dispatch(d, tool_name, {"name": "acme_broken"})
    assert isinstance(parsed, dict) and parsed["error"], parsed


@pytest.mark.asyncio
async def test_agent_builder_write_tools_compliance(tmp_path: Path) -> None:
    d = _builder_dispatcher(tmp_path)
    written = _assert_compliant(
        "write_agent",
        await _dispatch(
            d,
            "write_agent",
            {
                "kind": "subagent",
                "name": "acme_note_taker",
                "prompt": _DRAFT_SUBAGENT,
                "config": _DRAFT_SPEC,
            },
        ),
    )
    assert written["report"]["load"] == "ok"  # type: ignore[index]
    edited = _assert_compliant(
        "edit_agent",
        await _dispatch(
            d,
            "edit_agent",
            {
                "name": "acme_note_taker",
                "file": "prompt",
                "old_string": "three bullet points.\n\n## Inputs",
                "new_string": "five bullet points.\n\n## Inputs",
            },
        ),
    )
    assert edited["files"]
    copied = _assert_compliant(
        "copy_builtin_agent",
        await _dispatch(
            d, "copy_builtin_agent", {"name": "kodo_problem_solver", "prefix": "acme_"}
        ),
    )
    assert copied["done"] is True
    again = _assert_compliant(
        "copy_builtin_agent",
        await _dispatch(
            d, "copy_builtin_agent", {"name": "kodo_problem_solver", "prefix": "acme_"}
        ),
    )
    assert again["done"] is False
    assert again["conflicts"]
    for name, payload in (
        ("write_agent", {"kind": "subagent", "name": "kodo_x", "prompt": "x", "config": {}}),
        ("write_agent", {"kind": "subagent", "name": "acme_x", "prompt": "x"}),
        ("edit_agent", {"name": "acme_note_taker", "file": "prompt", "old_string": "absent"}),
        (
            "edit_agent",
            {"name": "acme_note_taker", "file": "prompt", "old_string": "absent", "new_string": ""},
        ),
        ("copy_builtin_agent", {"name": "kodo_compactor", "prefix": "acme_"}),
        ("copy_builtin_agent", {"name": "kodo_guide", "prefix": "acme_", "replace": "yes"}),
        ("copy_builtin_agent", {"name": "kodo_guide"}),
    ):
        parsed = _assert_compliant(name, await _dispatch(d, name, payload))
        assert "error" in parsed, (name, payload)


@pytest.mark.asyncio
async def test_report_agent_review_compliance(tmp_path: Path) -> None:
    services = _FakeServices()
    d = _make_dispatcher(tmp_path, agent_name="kodo_agent_review", services=services)
    concern = {
        "rule": "L4 purpose",
        "quote": "You help.",
        "location": "agent_acme_x.md:3",
        "fix": "Name one purpose.",
    }
    for name, payload in (
        (
            "report_agent_review",
            {"name": "acme_x", "accept": True, "concerns": [concern], "summary": "s"},
        ),
        ("report_agent_review", {"name": "acme_x", "accept": False, "concerns": []}),
        (
            "report_agent_review",
            {"name": "acme_x", "accept": False, "concerns": [{"rule": "L4"}], "summary": "s"},
        ),
        ("report_agent_review", {"accept": False, "concerns": [concern], "summary": "s"}),
    ):
        parsed = _assert_compliant(name, await _dispatch(d, name, payload))
        assert "error" in parsed, payload
    assert services.reviews == []

    reported = _assert_compliant(
        "report_agent_review",
        await _dispatch(
            d,
            "report_agent_review",
            {"name": "acme_x", "accept": False, "concerns": [concern], "summary": "1 concern."},
        ),
    )
    assert reported["reported"] is True and reported["concerns"] == 1
    (review,) = services.reviews
    assert review.name == "acme_x" and review.accept is False
    assert review.concerns[0].quote == "You help."
    again = await _dispatch(
        d,
        "report_agent_review",
        {"name": "acme_x", "accept": True, "concerns": [], "summary": "Accepted."},
    )
    assert isinstance(again, dict) and "error" in again


def test_all_dispatchable_tools_are_covered() -> None:
    """Fail if a new dispatchable tool is added without a compliance scenario."""
    covered = {
        "filesystem",
        "edit_file",
        "create_file",
        "create_directory",
        "run_command",
        "read_file",
        "read_attachment",
        "get_root_paths",
        "find_files",
        "find_text_in_files",
        "guided_dev_status",
        "get_findings",
        "get_plan",
        "plan_step_forward",
        "toolchain_build",
        "toolchain_deps",
        "ask_user",
        "run_subagent",
        "return_result",
        "rollback",
        "finalize_project",
        "disable_autonomous_mode",
        "scaffold_new_project",
        "web_search",
        "read_webpage",
        "query_search_engine",
        "get_web_search_state",
        "update_web_search_state",
        "wait",
        "remaining_time",
        "use_skill",
        "create_note",
        "check_notes",
        "create_security_note",
        "check_security_notes",
        "list_local_llms",
        "read_hf_model",
        "read_gguf_header",
        "add_local_llm_quant",
        "set_mtp_heads",
        "list_agents",
        "read_agent",
        "list_tools",
        "copy_builtin_agent",
        "write_agent",
        "edit_agent",
        "validate_agent",
        "lint_agent",
        "report_agent_review",
    }
    assert set(DISPATCHABLE_TOOLS_BY_NAME) == covered, (
        "Dispatchable tools changed; add a compliance scenario for: "
        f"{set(DISPATCHABLE_TOOLS_BY_NAME) ^ covered}"
    )
