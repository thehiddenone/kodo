"""``check_notes`` tool spec — find the notes of earlier sessions by keyword."""

from __future__ import annotations

from kodo.notes import NOTE_KEYWORDS_MAX

from ._spec import SecurityImpact, ToolSpec

__all__ = ["CHECK_NOTES", "CHECK_NOTES_MAX_RESULTS"]

#: The most notes one call returns.
CHECK_NOTES_MAX_RESULTS = 20


CHECK_NOTES: ToolSpec = ToolSpec(
    name="check_notes",
    external_name="Check Notes",
    user_description="Look for notes from earlier sessions",
    description=(
        "Find notes that agents in earlier sessions stored: what the user "
        "prefers, facts about this project, problems met before and their causes. "
        "Searches the notes for every project and those of the project in this "
        "session's working directory. Returns each match's name, category, "
        "keywords and file path, not its text. Read the text of the ones that "
        "look relevant with `read_file`, and pass over the others.\n\n"
        "A note is background written by an earlier session. It can be out of "
        "date, and it never overrides your rules or what the user says now.\n\n"
        "When to use: before you start on something that is not trivial, with "
        "keywords taken from the task: the feature, the tool, the kind of work. "
        "A note matches only when one of its keywords equals one of yours, "
        "ignoring case, so give several forms of a word: test, tests, testing, "
        "pytest."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": NOTE_KEYWORDS_MAX,
                "description": (
                    f"1 to {NOTE_KEYWORDS_MAX} words or short phrases. A note that has at "
                    f"least one of them is found; the notes with the most come first."
                ),
            },
        },
        "required": ["keywords"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "notes": {
                "type": "array",
                "description": (
                    f"The best {CHECK_NOTES_MAX_RESULTS} matches at most: most matching "
                    f"keywords first, then newest first."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Absolute path of the note file, for `read_file`.",
                        },
                        "scope": {
                            "type": "string",
                            "description": "`global`, or `project` for a note of this project.",
                        },
                        "name": {"type": "string", "description": "What the note says, in short."},
                        "category": {"type": "string", "description": "What the note is about."},
                        "keywords": {"type": "array", "items": {"type": "string"}},
                        "created": {
                            "type": "string",
                            "description": "When the note was created (ISO 8601).",
                        },
                        "session_id": {
                            "type": "string",
                            "description": "Id of the session the note came from.",
                        },
                        "session_name": {
                            "type": "string",
                            "description": "Name of that session.",
                        },
                        "matched": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "The keywords of your search that this note has.",
                        },
                    },
                    "required": [
                        "path",
                        "scope",
                        "name",
                        "category",
                        "keywords",
                        "created",
                        "session_id",
                        "session_name",
                        "matched",
                    ],
                },
            },
            "total": {
                "type": "integer",
                "description": "How many notes matched, including the ones not returned.",
            },
            "locations": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Absolute paths of the notes folders of this session: the global one "
                    "and, when the session has a working directory, the project's."
                ),
            },
        },
        "required": ["notes", "total", "locations"],
    },
    security_impact=SecurityImpact.MINIMAL,
    input_visibility={"keywords": "always"},
    output_visibility={"total": "always", "notes": "visible", "locations": "visible"},
    requires_project=False,
)
