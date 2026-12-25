"""``create_note`` tool spec — store something learned for later sessions."""

from __future__ import annotations

from kodo.notes import (
    NOTE_CATEGORIES,
    NOTE_CATEGORY_MEANINGS,
    NOTE_KEYWORD_MAX_CHARS,
    NOTE_KEYWORDS_MAX,
    NOTE_NAME_MAX_CHARS,
    NOTE_NAME_MAX_WORDS,
    NOTE_TEXT_MAX_CHARS,
    SCOPE_GLOBAL,
    SCOPE_PROJECT,
)

from ._spec import SecurityImpact, ToolSpec

__all__ = ["CREATE_NOTE"]

_CATEGORY_LIST = "\n".join(
    f"- `{name}`: {meaning}" for name, meaning in NOTE_CATEGORY_MEANINGS.items()
)


CREATE_NOTE: ToolSpec = ToolSpec(
    name="create_note",
    external_name="Create Note",
    user_description="Keep something for later sessions",
    description=(
        "Store a short note that agents in later sessions can find with "
        "`check_notes`. Every session starts without knowing anything about the "
        "earlier ones; a note is how something learned now is still known then. "
        "Kōdo adds the date and the session to the note. A note cannot be "
        "overwritten: each call creates a new file.\n\n"
        "One note holds one fact, preference or lesson. Write it so that an agent "
        "that knows nothing about this session understands it, and name the exact "
        "files, commands and values.\n\n"
        "Never put into a note: secrets, passwords or tokens; things the "
        "repository already records, such as what a file contains or what a commit "
        "changed; the state of the task you are working on now.\n\n"
        "When to use: the user stated a preference that will still hold later, or "
        "corrected how you work; or you found out something about the project that "
        "its files do not make obvious and that a later session will need, such as "
        "why a test fails without a certain service. Call `check_notes` first, so "
        "that you do not store the same thing twice."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": (
                    f"What the note says, in 1 to {NOTE_NAME_MAX_WORDS} words and at most "
                    f"{NOTE_NAME_MAX_CHARS} characters, on one line. For example: Upload tests "
                    f"need the fake S3 server."
                ),
            },
            "category": {
                "type": "string",
                "enum": list(NOTE_CATEGORIES),
                "description": f"What the note is about:\n{_CATEGORY_LIST}",
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": NOTE_KEYWORDS_MAX,
                "description": (
                    f"1 to {NOTE_KEYWORDS_MAX} words or short phrases of at most "
                    f"{NOTE_KEYWORD_MAX_CHARS} characters each. They are the only way to find "
                    f"the note, and a search compares whole keywords, so give the words a "
                    f"later task would use and several forms of each: test, tests, testing, "
                    f"pytest."
                ),
            },
            "text": {
                "type": "string",
                "description": (
                    f"The note itself, in Markdown, at most {NOTE_TEXT_MAX_CHARS} characters."
                ),
            },
            "scope": {
                "type": "string",
                "enum": [SCOPE_GLOBAL, SCOPE_PROJECT],
                "description": (
                    f"`{SCOPE_PROJECT}` for something that is true for the project in this "
                    f"session's working directory only. `{SCOPE_GLOBAL}` for something that "
                    f"is true in every project, such as how the user wants to be addressed."
                ),
            },
        },
        "required": ["name", "category", "keywords", "text", "scope"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path of the new note file."},
            "scope": {"type": "string", "description": "The scope it was stored in."},
            "name": {"type": "string", "description": "The name as stored."},
            "category": {"type": "string", "description": "The category as stored."},
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The keywords as stored: lower-case, without duplicates.",
            },
            "created": {"type": "string", "description": "When the note was created (ISO 8601)."},
            "session_id": {
                "type": "string",
                "description": "Id of the main session the note came from.",
            },
            "session_name": {"type": "string", "description": "That session's name."},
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
        ],
    },
    # A small file in a folder Kōdo owns: below every posture's asking threshold.
    # `modifies_files` stays off for the same reason it is off for `write_agent`:
    # the shared block it requires is about changing the project's own files.
    security_impact=SecurityImpact.LOW,
    input_visibility={
        "name": "always",
        "scope": "always",
        "category": "visible",
        "keywords": "visible",
        "text": "visible",
    },
    output_visibility={
        "path": "always",
        "created": "visible",
        "session_name": "hidden",
        "session_id": "hidden",
    },
    # The project scope needs a working directory, the global one does not. The
    # gate cannot depend on an argument, so the handler checks it.
    requires_project=False,
)
