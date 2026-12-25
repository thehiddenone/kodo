"""Behavior tests for the ``create_note`` and ``check_notes`` tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from kodo.notes import NOTE_CATEGORY_MEANINGS, SCOPE_GLOBAL, NoteStore
from kodo.tools import SessionInfo, ToolDispatcher
from kodo.toolspecs import (
    CHECK_NOTES,
    CHECK_NOTES_MAX_RESULTS,
    CREATE_NOTE,
    SecurityImpact,
    requires_intent,
)


class _Services:
    """The part of ``EngineServices`` the note tools use."""

    def __init__(self, working_dir: str = "", notes_enabled: bool = True) -> None:
        self.info = SessionInfo(
            session_id="main-session",
            session_name="Fix flaky upload test",
            working_dir=working_dir,
            notes_enabled=notes_enabled,
        )

    def has_workspace(self) -> bool:
        return bool(self.info.working_dir)

    async def command_screening(self) -> None:
        return None

    def session_info(self) -> SessionInfo:
        return self.info

    async def notify_tool_call_in_progress(self, tool_call_id: str) -> None:
        return None


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


async def _call(services: _Services, tool: str, payload: dict[str, object]) -> dict[str, object]:
    dispatcher = ToolDispatcher(
        resolver=None,  # type: ignore[arg-type]
        gate=None,  # type: ignore[arg-type]
        session=None,  # type: ignore[arg-type]
        services=services,  # type: ignore[arg-type]
        agent_name="kodo_developer",
        # What a sub-agent run passes: its own id, not the main session's.
        session_id="subsession-1",
    )
    result = json.loads(await dispatcher.dispatch(tool, payload))
    assert isinstance(result, dict)
    return result


def _payload(**changes: object) -> dict[str, object]:
    return {
        "name": "Upload tests need S3",
        "category": "testing",
        "keywords": ["Upload", "s3"],
        "text": "Start the server first.",
        "scope": "global",
        **changes,
    }


def test_the_specs_never_ask_and_need_no_project() -> None:
    assert CREATE_NOTE.security_impact <= SecurityImpact.LOW
    assert CHECK_NOTES.security_impact <= SecurityImpact.LOW
    for spec in (CREATE_NOTE, CHECK_NOTES):
        assert not spec.requires_project
        assert not spec.modifies_files
        assert not requires_intent(spec)


def test_create_note_lists_every_category_with_its_meaning() -> None:
    properties = CREATE_NOTE.input_schema["properties"]
    assert isinstance(properties, dict)
    category = properties["category"]
    assert category["enum"] == list(NOTE_CATEGORY_MEANINGS)
    for name, meaning in NOTE_CATEGORY_MEANINGS.items():
        assert f"- `{name}`: {meaning}" in category["description"]


async def test_a_global_note_goes_to_the_home_folder(home: Path, project: Path) -> None:
    result = await _call(_Services(str(project)), "create_note", _payload())
    path = Path(str(result["path"]))
    assert path.parent == home / ".kodo" / "notes"
    assert path.is_file()
    assert result["scope"] == "global"
    assert result["keywords"] == ["upload", "s3"]
    assert not (project / ".kodo").exists()


async def test_a_project_note_goes_to_the_working_directory(home: Path, project: Path) -> None:
    result = await _call(_Services(str(project)), "create_note", _payload(scope="project"))
    assert Path(str(result["path"])).parent == project / ".kodo" / "notes"
    assert not (home / ".kodo" / "notes").exists()


async def test_a_note_from_a_sub_agent_names_the_main_session(home: Path) -> None:
    result = await _call(_Services(), "create_note", _payload())
    assert result["session_id"] == "main-session"
    assert result["session_name"] == "Fix flaky upload test"
    assert "subsession-1" not in Path(str(result["path"])).read_text(encoding="utf-8")


async def test_a_project_note_without_a_working_directory_is_refused(home: Path) -> None:
    result = await _call(_Services(), "create_note", _payload(scope="project"))
    assert result == {
        "error": "This session has no working directory, so a project note cannot be stored. "
        'Use scope "global", or open a project first.'
    }


async def test_the_home_folder_as_working_directory_has_no_project_notes(home: Path) -> None:
    services = _Services(str(home))
    refused = await _call(services, "create_note", _payload(scope="project"))
    assert "no working directory" in str(refused["error"])

    await _call(services, "create_note", _payload())
    found = await _call(services, "check_notes", {"keywords": ["s3"]})
    assert found["total"] == 1
    assert found["locations"] == [str(home / ".kodo" / "notes")]


async def test_a_working_directory_that_is_gone_is_not_created_again(
    home: Path, tmp_path: Path
) -> None:
    gone = tmp_path / "gone"
    result = await _call(_Services(str(gone)), "create_note", _payload(scope="project"))
    assert "error" in result
    assert not gone.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"scope": "everywhere"},
        {"scope": None},
        {"keywords": "s3"},
        {"keywords": [1]},
        {"keywords": []},
        {"name": 3},
        {"name": "a b c d e f g h i j k"},
        {"category": "gossip"},
        {"text": ""},
    ],
)
async def test_invalid_input_is_an_error_and_writes_nothing(
    home: Path, changes: dict[str, object]
) -> None:
    result = await _call(_Services(), "create_note", _payload(**changes))
    assert set(result) == {"error"}
    assert not (home / ".kodo").exists()


async def test_check_notes_searches_both_folders(home: Path, project: Path) -> None:
    services = _Services(str(project))
    await _call(services, "create_note", _payload(name="global one"))
    await _call(services, "create_note", _payload(name="project one", scope="project"))
    await _call(services, "create_note", _payload(name="unrelated", keywords=["docs"]))

    found = await _call(services, "check_notes", {"keywords": [" S3 ", "UPLOAD", "nothing"]})

    notes = found["notes"]
    assert isinstance(notes, list)
    assert {(note["name"], note["scope"]) for note in notes} == {
        ("global one", "global"),
        ("project one", "project"),
    }
    assert all(note["matched"] == ["upload", "s3"] for note in notes)
    assert all("text" not in note and Path(note["path"]).is_file() for note in notes)
    assert found["locations"] == [
        str(home / ".kodo" / "notes"),
        str(project / ".kodo" / "notes"),
    ]


async def test_check_notes_names_the_folders_when_nothing_matches(
    home: Path, project: Path
) -> None:
    found = await _call(_Services(str(project)), "check_notes", {"keywords": ["s3"]})
    assert (found["notes"], found["total"]) == ([], 0)
    assert len(found["locations"]) == 2  # type: ignore[arg-type]


async def test_check_notes_cuts_the_list_and_counts_all_matches(home: Path) -> None:
    store = NoteStore(home / ".kodo" / "notes", within=home, scope=SCOPE_GLOBAL)
    store.ensure_root()
    count = CHECK_NOTES_MAX_RESULTS + 3
    for i in range(count):
        (store.root / f"{i}.md").write_text(
            f"---\nname: n{i}\nkeywords: [k]\n---\n", encoding="utf-8"
        )
    found = await _call(_Services(), "check_notes", {"keywords": ["k"]})
    assert found["total"] == count
    assert len(found["notes"]) == CHECK_NOTES_MAX_RESULTS  # type: ignore[arg-type]


@pytest.mark.parametrize("keywords", [None, "s3", [], [" "], [3], [f"k{i}" for i in range(33)]])
async def test_check_notes_refuses_unusable_keywords(home: Path, keywords: object) -> None:
    result = await _call(_Services(), "check_notes", {"keywords": keywords})
    assert set(result) == {"error"}


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need a privilege on Windows")
async def test_a_linked_project_folder_is_neither_written_nor_named(
    home: Path, project: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / ".kodo").symlink_to(outside)
    services = _Services(str(project))
    refused = await _call(services, "create_note", _payload(scope="project"))
    assert "symbolic link" in str(refused["error"])
    found = await _call(services, "check_notes", {"keywords": ["s3"]})
    assert found["locations"] == [str(home / ".kodo" / "notes")]
    assert list(outside.iterdir()) == []


async def test_notes_that_are_switched_off_are_neither_read_nor_written(
    home: Path, project: Path
) -> None:
    await _call(_Services(str(project)), "create_note", _payload(scope="project"))
    off = _Services(str(project), notes_enabled=False)

    assert await _call(off, "check_notes", {"keywords": ["s3"]}) == {
        "notes": [],
        "total": 0,
        "locations": [],
    }
    for scope in ("global", "project"):
        assert await _call(off, "create_note", _payload(scope=scope)) == {
            "error": "Notes are switched off in this run."
        }
    assert not (home / ".kodo" / "notes").exists()
    assert len(list((project / ".kodo" / "notes").iterdir())) == 1
