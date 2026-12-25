"""``create_security_note`` tool spec — the security expert keeps what it learned."""

from __future__ import annotations

from kodo.notes import (
    NOTE_KEYWORD_MAX_CHARS,
    NOTE_KEYWORDS_MAX,
    NOTE_NAME_MAX_CHARS,
    NOTE_NAME_MAX_WORDS,
    NOTE_TEXT_MAX_CHARS,
)

from ._spec import SecurityImpact, ToolSpec

__all__ = ["CREATE_SECURITY_NOTE", "SECURITY_EXPERT_AGENT"]

#: The only agent that may write or search security notes
#: (doc/COMMAND_SCREENING.md §7).
SECURITY_EXPERT_AGENT = "kodo_security_expert"


CREATE_SECURITY_NOTE: ToolSpec = ToolSpec(
    name="create_security_note",
    external_name="Create Security Note",
    user_description="Keep a finding about this project",
    description=(
        "Store one short note about the project whose command you are reviewing. "
        "Later reviews in the same project see it. A note cannot be overwritten: "
        "each call creates a new file. Kōdo adds the date and the session. One "
        "note per review.\n\n"
        "When to use: this review taught something that will hold for later "
        "commands in this project, such as which host its documentation build "
        "downloads from, or what one of its scripts really does. Leave it out for "
        "a single command that will not come back."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": (
                    f"What the note says, in 1 to {NOTE_NAME_MAX_WORDS} words and at most "
                    f"{NOTE_NAME_MAX_CHARS} characters, on one line."
                ),
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": NOTE_KEYWORDS_MAX,
                "description": (
                    f"1 to {NOTE_KEYWORDS_MAX} words of at most {NOTE_KEYWORD_MAX_CHARS} "
                    f"characters each: the program, the script, the host, the kind of command."
                ),
            },
            "text": {
                "type": "string",
                "description": (
                    f"The note itself, at most {NOTE_TEXT_MAX_CHARS} characters. One to three "
                    f"sentences are enough. Name the exact command, host or path. Never "
                    f"include a password, a token or a key."
                ),
            },
            "permission": {
                "type": "object",
                "description": (
                    "Only for a note that records what the user permits. Kōdo looks for the "
                    "quote in the source, and stores no note when it is not there."
                ),
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["prompt", "kodo_md_global", "kodo_md_project"],
                        "description": (
                            "Where the user wrote it: the latest prompt, the user's own "
                            "kodo.md, or the project's kodo.md."
                        ),
                    },
                    "quote": {
                        "type": "string",
                        "description": "The user's sentence, copied word for word.",
                    },
                },
                "required": ["source", "quote"],
            },
        },
        "required": ["name", "keywords", "text"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path of the new note file."},
            "name": {"type": "string", "description": "The name as stored."},
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The keywords as stored: lower-case, without duplicates.",
            },
            "created": {"type": "string", "description": "When the note was created (ISO 8601)."},
            "permission": {
                "type": "string",
                "description": (
                    "`verified` when Kōdo found the quoted permission in its source; empty for "
                    "a note without one."
                ),
            },
        },
        "required": ["path", "name", "keywords", "created", "permission"],
    },
    # A small file in a folder Kōdo owns, written by an agent that the engine
    # drives; see `create_note` for why `modifies_files` is off.
    security_impact=SecurityImpact.LOW,
    input_visibility={
        "name": "always",
        "keywords": "visible",
        "text": "visible",
        "permission": "visible",
    },
    output_visibility={"path": "always", "created": "visible", "permission": "visible"},
    requires_project=False,
    restricted_to=frozenset({SECURITY_EXPERT_AGENT}),
)
