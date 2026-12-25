"""Tests for ``kodo.md``, the user's standing instructions, and for project scaffolding.

Covers reading (doc/NOTES.md §3.1), the starter file (§3.3), old project
manifests (§3.4) and that scaffolding never overwrites the user's text (§3.5).
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from kodo.project import (
    KODO_MD_MAX_CHARS,
    KODO_MD_STARTER,
    InstructionsFile,
    ProjectLayout,
    ProjectLayoutError,
    StandingInstructions,
    read_standing_instructions,
    render_standing_instructions,
    replace_old_manifest,
    write_starter_kodo_md,
)

_OLD_MANIFEST = (
    "# Kodo Project\n\n> Project marker. Required.\n\n## Toolchain\n\n- python\n\n"
    "## Components\n\n- market-data\n\n## Settings overrides\n\n"
    "(optional inline overrides; structured-but-prose)\n"
)
# Exactly what Kōdo wrote until 2026-12-24.
_OLD_TEMPLATE = _OLD_MANIFEST.replace(
    "- market-data", "(empty until Architect runs; agents append entries)"
)


@pytest.fixture
def kodo_md(tmp_path: Path) -> Path:
    """A path for a ``kodo.md`` in an existing ``.kodo`` folder."""
    path = tmp_path / "proj" / ".kodo" / "kodo.md"
    path.parent.mkdir(parents=True)
    return path


def _read(path: Path) -> InstructionsFile:
    return read_standing_instructions(path).global_file


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


# ------------------------------------------------------------------
# Reading
# ------------------------------------------------------------------


def test_a_missing_file_is_empty_without_a_warning(kodo_md: Path, tmp_path: Path) -> None:
    assert _read(kodo_md) == InstructionsFile(kodo_md)
    # Neither folder exists.
    nowhere = tmp_path / "no" / "kodo.md"
    assert _read(nowhere) == InstructionsFile(nowhere)


def test_the_users_text_is_returned_without_comments(kodo_md: Path) -> None:
    kodo_md.write_text(
        f"{KODO_MD_STARTER}\n- Never commit.\n<!-- maybe\nlater -->\n- Use {{braces}}.\n",
        encoding="utf-8",
    )
    assert _read(kodo_md) == InstructionsFile(kodo_md, text="- Never commit.\n\n- Use {braces}.")


@pytest.mark.parametrize("prefix", [b"", b"\xef\xbb\xbf"])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_an_untouched_starter_adds_nothing(kodo_md: Path, prefix: bytes, newline: bytes) -> None:
    kodo_md.write_bytes(prefix + KODO_MD_STARTER.encode().replace(b"\n", newline))
    instructions = read_standing_instructions(kodo_md)
    assert instructions.global_file == InstructionsFile(kodo_md)
    assert render_standing_instructions(instructions) == ""


def test_bytes_that_are_no_utf8_are_replaced(kodo_md: Path) -> None:
    kodo_md.write_bytes(b"\xef\xbb\xbfcaf\xe9\r\nnext")
    assert _read(kodo_md) == InstructionsFile(kodo_md, text="caf�\nnext")


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_a_utf_16_file_with_its_mark_is_read(kodo_md: Path, encoding: str) -> None:
    """Windows PowerShell 5.1 writes one with `>`."""
    kodo_md.write_bytes("\ufeffAntworte auf Köln.\r\nSofort.".encode(encoding))
    assert _read(kodo_md) == InstructionsFile(kodo_md, text="Antworte auf Köln.\nSofort.")


@pytest.mark.parametrize("data", ["No mark.".encode("utf-16-le"), b"Some\x00binary"])
def test_a_file_that_is_no_text_is_empty_with_a_warning(kodo_md: Path, data: bytes) -> None:
    kodo_md.write_bytes(data)
    file = _read(kodo_md)
    assert file.text == ""
    assert str(kodo_md) in file.warning


def test_a_long_file_is_cut_with_a_warning(kodo_md: Path) -> None:
    kodo_md.write_text("x" * KODO_MD_MAX_CHARS, encoding="utf-8")
    assert _read(kodo_md).warning == ""

    kodo_md.write_text("x" * (KODO_MD_MAX_CHARS + 1), encoding="utf-8")
    file = _read(kodo_md)
    assert file.text == "x" * KODO_MD_MAX_CHARS
    assert str(kodo_md) in file.warning


def test_comments_do_not_count_towards_the_limit(kodo_md: Path) -> None:
    kodo_md.write_text(f"<!--{'c' * KODO_MD_MAX_CHARS}-->\nShort.", encoding="utf-8")
    assert _read(kodo_md) == InstructionsFile(kodo_md, text="Short.")


def test_a_huge_file_is_cut_with_a_warning(kodo_md: Path) -> None:
    kodo_md.write_text(f"Start.\n<!--{'c' * 2_000_000}-->\nEnd.", encoding="utf-8")
    file = _read(kodo_md)
    assert file.text == "Start."
    assert str(kodo_md) in file.warning


def test_text_after_an_unclosed_comment_is_ignored_with_a_warning(kodo_md: Path) -> None:
    kodo_md.write_text("Before.\n<!-- open\nAfter.", encoding="utf-8")
    file = _read(kodo_md)
    assert file.text == "Before."
    assert str(kodo_md) in file.warning


def test_a_path_that_is_no_regular_file_is_empty_with_a_warning(kodo_md: Path) -> None:
    kodo_md.mkdir()
    file = _read(kodo_md)
    assert file.text == ""
    assert str(kodo_md) in file.warning


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_an_unreadable_file_is_empty_with_a_warning(kodo_md: Path) -> None:
    kodo_md.write_text("Secret.", encoding="utf-8")
    kodo_md.chmod(0)
    if os.access(kodo_md, os.R_OK):
        pytest.skip("running as a user who can read everything")
    try:
        file = _read(kodo_md)
    finally:
        kodo_md.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert file.text == ""
    assert str(kodo_md) in file.warning


def test_a_linked_file_is_empty_with_a_warning(kodo_md: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("From elsewhere.", encoding="utf-8")
    _symlink(kodo_md, outside)
    file = _read(kodo_md)
    assert file.text == ""
    assert str(kodo_md) in file.warning


def test_a_linked_kodo_folder_in_a_project_is_refused(tmp_path: Path) -> None:
    """A cloned repository can hold the link, so nothing is read or written through it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kodo.md").write_text("From elsewhere.", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    _symlink(project / ".kodo", outside)
    layout = ProjectLayout(project)

    file = read_standing_instructions(tmp_path / "home" / "kodo.md", layout.kodo_md).project_file
    assert file is not None
    assert file.text == ""
    assert str(layout.kodo_md) in file.warning

    (outside / "kodo.md").write_text(_OLD_TEMPLATE, encoding="utf-8")
    layout.scaffold_kodo_dir()
    assert (outside / "kodo.md").read_text(encoding="utf-8") == _OLD_TEMPLATE
    (outside / "kodo.md").unlink()
    layout.scaffold_kodo_dir()
    layout.init(force=True)
    assert not (outside / "kodo.md").exists()


def test_the_users_own_link_to_the_global_folder_is_allowed(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles"
    real.mkdir()
    link = tmp_path / ".kodo"
    _symlink(link, real)
    kodo_md = link / "kodo.md"
    assert write_starter_kodo_md(kodo_md, within=link) is True
    (real / "kodo.md").write_text("Answer in German.", encoding="utf-8")
    assert _read(kodo_md) == InstructionsFile(kodo_md, text="Answer in German.")


def test_both_files_are_read(tmp_path: Path, kodo_md: Path) -> None:
    global_md = tmp_path / "home" / ".kodo" / "kodo.md"
    global_md.parent.mkdir(parents=True)
    global_md.write_text("Everywhere.", encoding="utf-8")
    kodo_md.write_text("Here.", encoding="utf-8")
    instructions = read_standing_instructions(global_md, kodo_md)
    assert [(f.path, f.text) for f in instructions.files] == [
        (global_md, "Everywhere."),
        (kodo_md, "Here."),
    ]


def test_the_home_folder_as_working_directory_has_no_project_file(kodo_md: Path) -> None:
    kodo_md.write_text("Everywhere.", encoding="utf-8")
    spelled_differently = kodo_md.parent / ".." / ".kodo" / "kodo.md"
    instructions = read_standing_instructions(kodo_md, spelled_differently)
    assert instructions.project_file is None
    assert [f.text for f in instructions.files] == ["Everywhere."]


# ------------------------------------------------------------------
# The prompt block
# ------------------------------------------------------------------


_INTRO = """\
## Standing instructions

The user wrote the text below for every session. Follow it unless it conflicts
with the rules of this prompt. Your sub-agents do not see this text. When you
hand work to a sub-agent, copy the instructions that apply to that work into
the task you give it.
"""


@pytest.mark.parametrize(
    ("global_text", "project_text", "expected"),
    [
        ("", "", ""),
        ("", None, ""),
        ("G", None, f"{_INTRO}\n### For all projects\nG"),
        ("", "P", f"{_INTRO}\n### For this project\nP"),
        ("G", "P", f"{_INTRO}\n### For all projects\nG\n\n### For this project\nP"),
    ],
)
def test_the_block_leaves_out_files_without_text(
    global_text: str, project_text: str | None, expected: str
) -> None:
    project = InstructionsFile(Path("p"), text=project_text) if project_text is not None else None
    instructions = StandingInstructions(InstructionsFile(Path("g"), text=global_text), project)
    assert render_standing_instructions(instructions) == expected


# ------------------------------------------------------------------
# Old manifests and the starter
# ------------------------------------------------------------------


def test_reading_an_old_manifest_finds_no_text_and_leaves_the_file(kodo_md: Path) -> None:
    kodo_md.write_text(_OLD_MANIFEST, encoding="utf-8")
    assert _read(kodo_md) == InstructionsFile(kodo_md, old_manifest=True)
    assert kodo_md.read_text(encoding="utf-8") == _OLD_MANIFEST


def test_an_old_manifest_is_replaced_by_the_starter(kodo_md: Path) -> None:
    kodo_md.write_text(_OLD_MANIFEST, encoding="utf-8")
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is True
    assert kodo_md.read_text(encoding="utf-8") == KODO_MD_STARTER
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is False


@pytest.mark.parametrize("dropped", ["# Kodo Project", "## Toolchain", "## Components"])
def test_a_file_without_all_four_headings_is_the_users_own(kodo_md: Path, dropped: str) -> None:
    text = _OLD_MANIFEST.replace(f"{dropped}\n", "\n")
    kodo_md.write_text(text, encoding="utf-8")
    assert _read(kodo_md).text == text.strip()
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is False
    assert kodo_md.read_text(encoding="utf-8") == text


@pytest.mark.parametrize(
    "heading",
    ["# Kodo Project", "## Toolchain", "## Components", "## Settings overrides"],
)
@pytest.mark.parametrize("where", ["before", "after"])
def test_what_the_user_added_to_an_old_manifest_is_kept(
    kodo_md: Path, heading: str, where: str
) -> None:
    """The file is left alone, and only the user's own text is used."""
    added = f"Never commit.\n{heading}\n" if where == "before" else f"{heading}\n\nNever commit.\n"
    text = _OLD_TEMPLATE.replace(f"{heading}\n", added)
    kodo_md.write_text(text, encoding="utf-8")

    assert _read(kodo_md) == InstructionsFile(kodo_md, text="Never commit.")
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is False
    ProjectLayout(kodo_md.parent.parent).scaffold_kodo_dir()
    ProjectLayout(kodo_md.parent.parent).init(force=True)
    assert kodo_md.read_text(encoding="utf-8") == text


@pytest.mark.parametrize(
    ("added", "expected"),
    [
        ("Run the tests.", "Run the tests."),
        ("## My rules\n\n- python\n- Never commit.", "## My rules\n\n- python\n- Never commit."),
        ("- foo", "- foo"),
        ("<!-- A thought. -->", ""),
    ],
)
def test_text_after_the_last_section_of_an_old_manifest_is_kept(
    kodo_md: Path, added: str, expected: str
) -> None:
    text = f"{_OLD_MANIFEST}\n{added}\n"
    kodo_md.write_text(text, encoding="utf-8")
    assert _read(kodo_md) == InstructionsFile(kodo_md, text=expected)
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is False
    assert kodo_md.read_text(encoding="utf-8") == text


def test_bullets_that_belong_to_the_users_text_stay_with_it(kodo_md: Path) -> None:
    kodo_md.write_text(
        _OLD_MANIFEST.replace("- market-data", "Ask before you change these:\n\n- market-data"),
        encoding="utf-8",
    )
    assert _read(kodo_md).text == "Ask before you change these:\n\n- market-data"


def test_the_manifest_as_kodo_wrote_it_is_replaced(kodo_md: Path) -> None:
    kodo_md.write_text(_OLD_TEMPLATE, encoding="utf-8")
    assert _read(kodo_md) == InstructionsFile(kodo_md, old_manifest=True)
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is True


def test_an_old_manifest_behind_a_link_is_not_replaced(kodo_md: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(_OLD_MANIFEST, encoding="utf-8")
    _symlink(kodo_md, outside)
    assert replace_old_manifest(kodo_md, within=kodo_md.parent) is False
    assert outside.read_text(encoding="utf-8") == _OLD_MANIFEST


def test_the_starter_is_written_only_where_nothing_is(kodo_md: Path, tmp_path: Path) -> None:
    assert write_starter_kodo_md(kodo_md, within=kodo_md.parent) is True
    assert kodo_md.read_text(encoding="utf-8") == KODO_MD_STARTER
    kodo_md.write_text("Mine.", encoding="utf-8")
    assert write_starter_kodo_md(kodo_md, within=kodo_md.parent) is False
    assert kodo_md.read_text(encoding="utf-8") == "Mine."

    # A dangling link: writing would create the file it points at.
    kodo_md.unlink()
    outside = tmp_path / "outside.md"
    _symlink(kodo_md, outside)
    assert write_starter_kodo_md(kodo_md, within=kodo_md.parent) is False
    assert not outside.exists()


# ------------------------------------------------------------------
# Scaffolding
# ------------------------------------------------------------------


def test_init_creates_expected_structure(tmp_path: Path) -> None:
    layout = ProjectLayout(tmp_path)
    layout.init()
    assert layout.specs_dir.is_dir()
    assert layout.src_dir.is_dir()
    assert layout.test_dir.is_dir()
    assert layout.kodo_md.read_text(encoding="utf-8") == KODO_MD_STARTER


def test_init_refuses_an_existing_project_without_force(tmp_path: Path) -> None:
    layout = ProjectLayout(tmp_path)
    layout.checkpoints_dir.mkdir(parents=True)
    with pytest.raises(ProjectLayoutError, match="already a Kōdo project"):
        layout.init()
    layout.init(force=True)
    assert layout.specs_dir.is_dir()


@pytest.mark.parametrize("force", [False, True])
def test_init_keeps_what_the_user_wrote(tmp_path: Path, force: bool) -> None:
    layout = ProjectLayout(tmp_path)
    layout.kodo_dir.mkdir()
    layout.kodo_md.write_text("Never commit.", encoding="utf-8")
    layout.init(force=force)
    assert layout.specs_dir.is_dir()
    assert layout.kodo_md.read_text(encoding="utf-8") == "Never commit."


@pytest.mark.parametrize("scaffold", ["init", "init_existing", "scaffold_kodo_dir"])
def test_every_scaffold_replaces_an_old_manifest(tmp_path: Path, scaffold: str) -> None:
    layout = ProjectLayout(tmp_path)
    layout.kodo_dir.mkdir()
    layout.kodo_md.write_text(_OLD_MANIFEST, encoding="utf-8")
    getattr(layout, scaffold)()
    assert layout.kodo_md.read_text(encoding="utf-8") == KODO_MD_STARTER


def test_init_existing_lays_out_a_folder_that_only_has_notes_and_a_kodo_md(tmp_path: Path) -> None:
    layout = ProjectLayout(tmp_path)
    (layout.kodo_dir / "notes").mkdir(parents=True)
    layout.kodo_md.write_text("Never commit.", encoding="utf-8")
    assert layout.init_existing() == (True, False)
    assert layout.specs_dir.is_dir()
    assert layout.kodo_md.read_text(encoding="utf-8") == "Never commit."


def test_init_existing_does_nothing_on_a_scaffolded_project(tmp_path: Path) -> None:
    layout = ProjectLayout(tmp_path)
    layout.checkpoints_dir.mkdir(parents=True)
    assert layout.init_existing() == (False, True)
    assert [p.name for p in tmp_path.iterdir()] == [".kodo"]


def test_scaffold_kodo_dir_creates_the_starter_and_nothing_else(tmp_path: Path) -> None:
    layout = ProjectLayout(tmp_path)
    layout.scaffold_kodo_dir()
    assert [p.name for p in tmp_path.iterdir()] == [".kodo"]
    assert layout.kodo_md.read_text(encoding="utf-8") == KODO_MD_STARTER
