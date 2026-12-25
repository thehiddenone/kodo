"""What a session adds to its prompts: standing instructions (``kodo.md``) and notes.

Runs a real ``WorkflowEngine`` over the packaged agents, with the home tier in a
temp dir. Only the model is replaced: the turn loop is a stub that records the
system prompt it was given (doc/NOTES.md §3.1, §3.2 and §6).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from kodo.agents import PACKAGED_AGENTS_DIR, SHARED_FILE_PREFIX, AgentRegistry
from kodo.llms import Message
from kodo.notes import Note, render_attached_notes, render_note_list
from kodo.project import KODO_MD_STARTER, SessionWorkspace, WorkspaceLayout
from kodo.runtime import WorkflowEngine
from kodo.state import TransientStore
from kodo.tools import global_note_store, project_note_store
from kodo.toolspecs import CHECK_NOTES, READ_FILE

_REGISTRY = AgentRegistry(PACKAGED_AGENTS_DIR)
_AGENT = "kodo_problem_solver"
_SUBAGENT = "kodo_investigator"
_HEADING = "## Standing instructions"
_NUDGE: dict[str, object] = {"ui_text": "go on", "reasons": [], "mode": "auto", "source": "stall"}
_OLD_MANIFEST = "# Kodo Project\n## Toolchain\n- python\n## Components\n## Settings overrides\n"


class _Sink:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, env: object) -> None:
        self.sent.append(env)


class _Session:
    """One session: its files, its engine, and the prompts the model was given."""

    def __init__(
        self, tmp_path: Path, *, sandbox_root: Path | None = None, delivery: str = "on_demand"
    ) -> None:
        self.home = tmp_path / "home"
        self.global_md = self.home / ".kodo" / "kodo.md"
        self.project = tmp_path / "proj"
        self.project_md = self.project / ".kodo" / "kodo.md"
        self.global_md.parent.mkdir(parents=True, exist_ok=True)
        self.project_md.parent.mkdir(parents=True, exist_ok=True)
        self.settings: dict[str, object] = {"notes": {"delivery": delivery}}
        #: ``(agent name, system prompt)`` of every turn, in order.
        self.turns: list[tuple[str, str]] = []
        #: Runs inside each turn, as a tool call would.
        self.during_turn: Callable[[str], Awaitable[None]] | None = None
        self.sink = _Sink()
        self.transient = TransientStore(self.global_md.parent)
        self.transient.attach_session("s1", False)
        self.engine = WorkflowEngine(
            sink=self.sink,
            gate=SimpleNamespace(),
            key_provider=SimpleNamespace(),
            get_settings=lambda: self.settings,
            transient=self.transient,
            workspace_layout=WorkspaceLayout(self.global_md.parent),
            registry=_REGISTRY,
            gateway=SimpleNamespace(release_local=lambda holder: None),
            session_workspace=SessionWorkspace(tmp_path, {"proj": self.project}),
            sandbox_root=sandbox_root,
        )
        self.engine._resolve_plugin = self._resolve_plugin
        self.engine._run_agent_turn = self._run_agent_turn
        # As a restarted server does for a session that has a log.
        self.engine._main_messages = self.engine._history.load_main_messages()

    @staticmethod
    async def _resolve_plugin(capability: str, force_model_key: str | None = None) -> object:
        return SimpleNamespace(name="fake"), "model-x", SimpleNamespace(residence="cloud")

    async def _run_agent_turn(self, **kwargs: object) -> tuple[object, list[Path]]:
        name = str(kwargs["agent_name"])
        self.turns.append((name, str(kwargs["system_prompt"])))
        if self.during_turn is not None:
            await self.during_turn(name)
        return kwargs["messages"], []

    async def prompt(
        self,
        agent: str = _AGENT,
        *,
        text: str = "hi",
        attachments: list[str] | None = None,
        nudge: bool = False,
    ) -> str:
        """Run one top-level turn and return the system prompt it was given."""
        first = len(self.turns)
        await self.engine._run_top_agent(
            agent, text, attachments, nudge_detail=_NUDGE if nudge else None
        )
        return self.turns[first][1]

    def note(
        self, name: str, *keywords: str, project: bool = False, session_id: str = "earlier"
    ) -> Note:
        """Store a note, as an earlier session would have."""
        store = project_note_store(str(self.project)) if project else global_note_store()
        assert store is not None
        return store.create(
            name=name,
            category="testing",
            keywords=keywords or ("upload",),
            text="Body.",
            session_id=session_id,
            session_name="Earlier session",
        )

    @property
    def messages(self) -> list[object]:
        """What the model has been sent, without the system prompt."""
        return [message.content for message in self.engine._main_messages]

    def events(self, kind: str) -> list[dict[str, object]]:
        return [env.payload for env in self.sink.sent if env.payload.get("type") == kind]

    @property
    def warnings(self) -> list[str]:
        return [str(event["message"]) for event in self.events("error")]


@pytest.fixture(autouse=True)
def _temp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))


@pytest.fixture
def session(tmp_path: Path) -> _Session:
    return _Session(tmp_path)


def _top_agents(*, interactive: bool) -> list[str]:
    return [top.name for top in _REGISTRY.top_agents() if top.interactive is interactive]


def test_the_agents_used_here_are_what_the_tests_assume() -> None:
    assert _AGENT in _top_agents(interactive=True)
    assert _SUBAGENT in _REGISTRY.allowed_subagents(_AGENT)
    assert _top_agents(interactive=False)


async def test_both_files_reach_the_prompt_before_the_security_block(session: _Session) -> None:
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    session.project_md.write_text("Keep {SKILLS} and {braces}.", encoding="utf-8")

    prompt = await session.prompt()

    security = PACKAGED_AGENTS_DIR / f"{SHARED_FILE_PREFIX}security.md"
    assert prompt.endswith(
        "### For all projects\nAnswer in German.\n\n"
        "### For this project\nKeep {SKILLS} and {braces}.\n\n"
        + security.read_text(encoding="utf-8").strip()
    )
    assert _HEADING in prompt
    assert session.warnings == []


async def test_without_text_the_prompt_is_the_agents_own(session: _Session) -> None:
    own = _REGISTRY.get(_AGENT).system_prompt
    assert await session.prompt() == own
    session.global_md.write_text(KODO_MD_STARTER, encoding="utf-8")
    session.project_md.write_text(KODO_MD_STARTER, encoding="utf-8")
    assert await session.prompt() == own


@pytest.mark.parametrize("agent", _top_agents(interactive=True))
async def test_every_interactive_agent_gets_the_text(session: _Session, agent: str) -> None:
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    assert "Answer in German." in await session.prompt(agent)


@pytest.mark.parametrize("agent", _top_agents(interactive=False))
async def test_an_agent_without_a_user_gets_nothing(session: _Session, agent: str) -> None:
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    assert await session.prompt(agent) == _REGISTRY.get(agent).system_prompt


async def test_a_sub_agent_gets_no_standing_instructions(session: _Session) -> None:
    session.global_md.write_text("Answer in German.", encoding="utf-8")

    async def _spawn(running: str) -> None:
        if running == _AGENT:
            await session.engine._run_subagent(_AGENT, _SUBAGENT, {"instructions": "look"})

    session.during_turn = _spawn
    assert "Answer in German." in await session.prompt()
    prompts = dict(session.turns)
    assert _SUBAGENT in prompts
    assert "Answer in German." not in prompts[_SUBAGENT]
    assert _HEADING not in prompts[_SUBAGENT]


async def test_an_edit_takes_effect_at_the_next_prompt_not_at_a_nudge(session: _Session) -> None:
    session.global_md.write_text("First.", encoding="utf-8")
    before = await session.prompt()
    session.global_md.write_text("Second.", encoding="utf-8")

    assert await session.prompt(nudge=True) == before
    after = await session.prompt()
    assert "Second." in after
    assert "First." not in after


async def test_the_project_file_follows_the_working_directory(session: _Session) -> None:
    session.project_md.write_text("Old place.", encoding="utf-8")
    assert "Old place." in await session.prompt()

    target = session.project.parent / "new"
    kodo_md = target / ".kodo" / "kodo.md"
    kodo_md.parent.mkdir(parents=True)
    kodo_md.write_text("New place.", encoding="utf-8")
    await session.engine.handle_project_create(name="new", path=str(target))

    prompt = await session.prompt()
    assert "New place." in prompt
    assert "Old place." not in prompt


async def test_the_home_folder_as_working_directory_uses_the_file_once(session: _Session) -> None:
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    await session.engine.handle_workspace_folders("", {"home": str(session.home)})
    prompt = await session.prompt()
    assert prompt.count("Answer in German.") == 1
    assert "### For this project" not in prompt


async def test_old_manifests_are_replaced_and_add_nothing(session: _Session) -> None:
    session.global_md.write_text(_OLD_MANIFEST, encoding="utf-8")
    session.project_md.write_text(_OLD_MANIFEST, encoding="utf-8")
    assert await session.prompt() == _REGISTRY.get(_AGENT).system_prompt
    assert session.global_md.read_text(encoding="utf-8") == KODO_MD_STARTER
    assert session.project_md.read_text(encoding="utf-8") == KODO_MD_STARTER


async def test_the_users_text_in_an_old_manifest_is_used_and_kept(session: _Session) -> None:
    text = f"{_OLD_MANIFEST}\nNever commit.\n"
    session.global_md.write_text(text, encoding="utf-8")
    prompt = await session.prompt()
    assert "### For all projects\nNever commit.\n\n" in prompt
    assert session.global_md.read_text(encoding="utf-8") == text


async def test_a_file_used_in_part_is_reported_as_such(session: _Session) -> None:
    session.global_md.write_text("Answer in German.\n<!-- open", encoding="utf-8")
    assert "Answer in German." in await session.prompt()
    [warning] = session.warnings
    assert warning.endswith("Your prompt continues.")


async def test_a_file_that_cannot_be_used_is_reported_once(session: _Session) -> None:
    session.global_md.mkdir()
    session.project_md.write_text("Still used.", encoding="utf-8")
    assert "Still used." in await session.prompt()
    await session.prompt()
    assert len(session.warnings) == 1
    assert str(session.global_md) in session.warnings[0]
    # The client shows an "error" card for it, so the text says that the work goes on.
    assert session.warnings[0].endswith("Your prompt continues without it.")
    # The warning follows the prompt it belongs to, also after a reload.
    lines = session.transient.read_session_lines()
    prompt_line = next(i for i, line in enumerate(lines) if line.get("role") == "user")
    warning_line = next(i for i, line in enumerate(lines) if line.get("type") == "error")
    assert prompt_line < warning_line


async def test_a_headless_run_reads_no_file(tmp_path: Path) -> None:
    session = _Session(tmp_path, sandbox_root=tmp_path / "proj")
    session.global_md.mkdir()
    session.project_md.write_text(_OLD_MANIFEST, encoding="utf-8")
    assert await session.prompt() == _REGISTRY.get(_AGENT).system_prompt
    assert session.warnings == []
    assert session.project_md.read_text(encoding="utf-8") == _OLD_MANIFEST


async def test_a_resumed_turn_gets_the_text_and_its_nudge_keeps_it(session: _Session) -> None:
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    call = {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}
    session.transient.append_message("user", "hi", top_agent=_AGENT)
    session.transient.append_message("assistant", [call], top_agent=_AGENT)
    session.engine._main_messages = [
        Message(role="user", content="hi"),
        Message(role="assistant", content=[call]),
    ]

    await session.engine._resume_main_turn()

    [(name, prompt)] = session.turns
    assert name == _AGENT
    assert "Answer in German." in prompt
    session.global_md.write_text("Changed.", encoding="utf-8")
    assert await session.prompt(nudge=True) == prompt


# ---------------------------------------------------------------------------
# notes.delivery = match_prompt
# ---------------------------------------------------------------------------


def _ref(note: Note) -> dict[str, str]:
    return {
        "name": note.name,
        "category": note.category,
        "scope": note.scope,
        "path": str(note.path),
    }


async def test_matching_notes_are_attached_to_the_message(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    here = session.note("Upload test", "upload", "s3", project=True)
    everywhere = session.note("Uploads", "upload")
    session.note("Something else", "release")

    system_prompt = await session.prompt(text="Fix the S3 upload")

    block = render_attached_notes([here, everywhere])
    assert session.messages == [f"Fix the S3 upload\n\n{block}"]
    assert "Upload test" not in system_prompt
    assert session.events("user.notes") == [
        {"type": "user.notes", "notes": [_ref(here), _ref(everywhere)]}
    ]
    [line] = [ln for ln in session.transient.read_session_lines() if ln.get("role") == "user"]
    assert line["content"] == "Fix the S3 upload"


async def test_the_block_follows_the_attachment_tags(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    note = session.note("Uploads", "upload")
    file = tmp_path / "log.txt"
    file.write_text("log", encoding="utf-8")

    await session.prompt(text="Fix the upload", attachments=[str(file)])

    [message] = session.messages
    assert str(message).startswith("Fix the upload\n\n<ATTACHMENT ")
    assert str(message).endswith(f"/>\n\n{render_attached_notes([note])}")


@pytest.mark.parametrize("delivery", ["on_demand", "list_all"])
async def test_nothing_is_attached_under_the_other_settings(tmp_path: Path, delivery: str) -> None:
    session = _Session(tmp_path, delivery=delivery)
    session.note("Uploads", "upload")
    await session.prompt(text="Fix the upload")
    assert session.messages == ["Fix the upload"]
    assert session.events("user.notes") == []


async def test_a_prompt_that_matches_nothing_is_sent_as_typed(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    session.note("Uploads", "upload")
    await session.prompt(text="Hello")
    assert session.messages == ["Hello"]
    assert session.events("user.notes") == []


async def test_a_note_is_attached_once_per_session_also_after_a_restart(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    first = session.note("Uploads", "upload")
    await session.prompt(text="Fix the upload")
    await session.prompt(text="The upload again")
    assert session.messages[1] == "The upload again"

    second = session.note("More uploads", "upload")
    await session.prompt(text="And the upload again")
    assert session.messages[2] == f"And the upload again\n\n{render_attached_notes([second])}"

    restarted = _Session(tmp_path, delivery="match_prompt")
    await restarted.prompt(text="Still the upload")
    assert restarted.messages[-1] == "Still the upload"
    assert [e["notes"] for e in session.events("user.notes")] == [[_ref(first)], [_ref(second)]]


async def test_a_restart_rebuilds_the_same_message_without_the_notes(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    note = session.note("Uploads", "upload")
    file = tmp_path / "log.txt"
    file.write_text("log", encoding="utf-8")
    await session.prompt(text="Fix the upload", attachments=[str(file)])
    note.path.unlink()

    # The setting makes no difference either: what was sent was sent.
    restarted = _Session(tmp_path, delivery="on_demand")

    assert restarted.messages == session.messages
    assert "<kodo_notes>" in str(restarted.messages[0])


async def test_the_history_shows_the_clean_prompt_and_its_notes(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    note = session.note("Uploads", "upload")
    await session.prompt(text="Fix the upload")
    await session.prompt(text="Hello")

    history = await _Session(tmp_path).engine.full_history()

    entries = history["entries"]
    assert isinstance(entries, list)
    with_notes, without = (e for e in entries if e["type"] == "user_message")
    assert with_notes["content"] == "Fix the upload"
    assert with_notes["notes"] == [_ref(note)]
    assert "notes" not in without


async def test_a_note_of_this_session_is_not_attached_to_it(tmp_path: Path) -> None:
    """The agent wrote it here; it is no note from an earlier session."""
    session = _Session(tmp_path, delivery="match_prompt")
    await session.engine.start("s1", resumed=False, greet=False)
    session.note("Own note", "upload", session_id=session.engine.session_id)
    await session.prompt(text="Fix the upload")
    assert session.messages == ["Fix the upload"]

    other = session.note("Other note", "upload")
    await session.prompt(text="Fix the upload")
    assert session.messages[-1] == f"Fix the upload\n\n{render_attached_notes([other])}"
    await session.engine.stop()


async def test_a_nudge_is_not_matched(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    session.note("Uploads", "upload")
    await session.prompt(text="Continue with the upload", nudge=True)
    assert session.messages == ["Continue with the upload"]


def _top_agents_without_read_file() -> list[str]:
    return [
        top.name
        for top in _REGISTRY.top_agents()
        if READ_FILE.name not in _REGISTRY.declared_tools(top.name)
    ]


@pytest.mark.parametrize("agent", _top_agents_without_read_file())
async def test_an_agent_that_cannot_read_a_note_gets_none(tmp_path: Path, agent: str) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    session.note("Uploads", "upload")
    await session.prompt(agent, text="Fix the upload")
    assert session.messages == ["Fix the upload"]


async def test_a_new_setting_applies_at_the_next_prompt(tmp_path: Path) -> None:
    session = _Session(tmp_path)
    note = session.note("Uploads", "upload")
    await session.prompt(text="Fix the upload")
    session.settings = {"notes": {"delivery": "match_prompt"}}
    await session.prompt(text="Fix the upload")
    assert session.messages == [
        "Fix the upload",
        f"Fix the upload\n\n{render_attached_notes([note])}",
    ]


async def test_compaction_reads_the_message_with_its_block(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="match_prompt")
    note = session.note("Uploads", "upload")
    await session.prompt(text="Fix the upload")
    transcripts: list[str] = []

    async def _summarize(routing, plugin, model_id, agent, messages) -> object:
        transcripts.extend(str(message.content) for message in messages)
        return {"summary": "All condensed."}, ""

    session.engine._run_silent_return_turn = _summarize
    # The stub turn reports no usage, and without any there is nothing to compact.
    session.engine._compactor.context_tokens = 1000
    await session.engine._compactor.run_manual_compaction()

    [transcript] = transcripts
    assert f"## USER\nFix the upload\n\n{render_attached_notes([note])}" in transcript
    # The compactor keeps user messages word for word, so once is enough here too.
    await session.prompt(text="The upload again")
    assert session.messages[-1] == "The upload again"


@pytest.mark.parametrize("delivery", ["match_prompt", "list_all"])
async def test_a_failure_while_reading_notes_does_not_fail_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    def _broken(*args: object) -> object:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("kodo.runtime._engine._session_notes.scan_notes", _broken)
    session = _Session(tmp_path, delivery=delivery)
    assert await session.prompt(text="Fix the upload") == _REGISTRY.get(_AGENT).system_prompt
    assert session.messages == ["Fix the upload"]


@pytest.mark.parametrize("delivery", ["match_prompt", "list_all"])
async def test_a_headless_run_uses_no_notes(tmp_path: Path, delivery: str) -> None:
    session = _Session(tmp_path, sandbox_root=tmp_path / "proj", delivery=delivery)
    session.note("Uploads", "upload", project=True)
    assert await session.prompt(text="Fix the upload") == _REGISTRY.get(_AGENT).system_prompt
    assert session.messages == ["Fix the upload"]


@pytest.mark.parametrize("notes", [3, {}, {"block": "", "refs": "x"}, {"refs": [1, {}]}])
async def test_a_damaged_notes_field_does_not_stop_a_session(tmp_path: Path, notes: object) -> None:
    store = TransientStore(tmp_path / "home" / ".kodo")
    store.attach_session("s1", False)
    store.append_message("user", "Fix the upload", top_agent=_AGENT, notes=notes)
    session = _Session(tmp_path, delivery="match_prompt")
    note = session.note("Uploads", "upload")
    assert session.messages == ["Fix the upload"]
    await session.prompt(text="The upload again")
    assert session.messages[-1] == f"The upload again\n\n{render_attached_notes([note])}"


# ---------------------------------------------------------------------------
# notes.delivery = list_all
# ---------------------------------------------------------------------------


async def test_the_list_follows_the_standing_instructions(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="list_all")
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    notes = [session.note("Global note"), session.note("Project note", project=True)]

    prompt = await session.prompt()

    security = (PACKAGED_AGENTS_DIR / f"{SHARED_FILE_PREFIX}security.md").read_text("utf-8")
    assert prompt.endswith(
        f"\nAnswer in German.\n\n{render_note_list(notes)}\n\n{security.strip()}"
    )


async def test_without_notes_the_list_adds_nothing(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="list_all")
    assert await session.prompt() == _REGISTRY.get(_AGENT).system_prompt


async def _prompts_of(session: _Session, top_agent: str, subagents: list[str]) -> dict[str, str]:
    """The system prompts of one prompt on *top_agent* during which *subagents* run."""

    async def _spawn(running: str) -> None:
        if running == top_agent:
            for name in subagents:
                await session.engine._drive_subsession(name, f"sub-{name}", [])

    session.during_turn = _spawn
    await session.prompt(top_agent)
    session.during_turn = None
    return dict(session.turns)


async def test_every_agent_that_holds_check_notes_gets_the_list(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="list_all")
    block = render_note_list([session.note("Uploads")])
    names = sorted(_REGISTRY.allowed_subagents("kodo_guide") | {_SUBAGENT, "kodo_agent_critic"})
    prompts = await _prompts_of(session, "kodo_guide", names)
    holders = {n for n in prompts if CHECK_NOTES.name in _REGISTRY.declared_tools(n)}
    assert holders
    assert holders != set(prompts)
    assert {name for name, prompt in prompts.items() if block in prompt} == holders


@pytest.mark.parametrize("agent", _top_agents(interactive=False))
async def test_a_sub_agent_of_an_agent_without_a_user_gets_the_list(
    tmp_path: Path, agent: str
) -> None:
    session = _Session(tmp_path, delivery="list_all")
    session.global_md.write_text("Answer in German.", encoding="utf-8")
    block = render_note_list([session.note("Uploads")])
    prompts = await _prompts_of(session, agent, [_SUBAGENT])
    assert block in prompts[_SUBAGENT]
    assert "Answer in German." not in prompts[_SUBAGENT]
    assert block not in prompts[agent]


async def test_a_note_stored_during_a_turn_is_listed_at_the_next_prompt(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="list_all")
    session.note("First")
    before = await session.prompt()

    async def _store_and_spawn(running: str) -> None:
        if running == _AGENT:
            session.note("Second")
            await session.engine._drive_subsession(_SUBAGENT, "sub1", [])

    session.during_turn = _store_and_spawn
    assert await session.prompt() == before
    assert "Second" not in dict(session.turns)[_SUBAGENT]
    session.during_turn = None
    assert await session.prompt(nudge=True) == before
    assert "- Second [testing]" in await session.prompt()


async def test_a_resumed_turn_gets_the_list(tmp_path: Path) -> None:
    session = _Session(tmp_path, delivery="list_all")
    block = render_note_list([session.note("Uploads")])
    call = {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}
    session.engine._main_messages = [
        Message(role="user", content="hi"),
        Message(role="assistant", content=[call]),
    ]
    await session.engine._resume_main_turn()
    [(_, prompt)] = session.turns
    assert block in prompt
