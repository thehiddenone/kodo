"""``check_security_notes`` tool spec — the security expert searches its own notes."""

from __future__ import annotations

from kodo.notes import NOTE_KEYWORDS_MAX

from ._create_security_note import SECURITY_EXPERT_AGENT
from ._spec import SecurityImpact, ToolSpec

__all__ = ["CHECK_SECURITY_NOTES", "CHECK_SECURITY_NOTES_MAX_RESULTS"]

#: The most notes one call returns.
CHECK_SECURITY_NOTES_MAX_RESULTS = 20


CHECK_SECURITY_NOTES: ToolSpec = ToolSpec(
    name="check_security_notes",
    external_name="Check Security Notes",
    user_description="Look for earlier findings",
    description=(
        "Find the security notes of the project whose command you are reviewing. "
        "Returns each match's name, keywords and file path, not its text. Read the "
        "text with `read_file`.\n\n"
        "When to use: the review request lists only the names of the notes because "
        "there are too many of them. When it shows their full text, you already "
        "have all of them. A note matches when one of its keywords equals one of "
        "yours, ignoring case."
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
                    f"1 to {NOTE_KEYWORDS_MAX} words: the program, the script, the host, the "
                    f"kind of command."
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
                    f"The best {CHECK_SECURITY_NOTES_MAX_RESULTS} matches at most: most matching "
                    f"keywords first, then newest first."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Absolute path of the note file, for `read_file`.",
                        },
                        "name": {"type": "string", "description": "What the note says, in short."},
                        "keywords": {"type": "array", "items": {"type": "string"}},
                        "created": {
                            "type": "string",
                            "description": "When the note was created (ISO 8601).",
                        },
                        "permits": {
                            "type": "boolean",
                            "description": (
                                "True when the note records a permission of the user, so that it "
                                "can be quoted as one."
                            ),
                        },
                    },
                    "required": ["path", "name", "keywords", "created", "permits"],
                },
            },
            "total": {
                "type": "integer",
                "description": "How many notes matched, including the ones not returned.",
            },
        },
        "required": ["notes", "total"],
    },
    security_impact=SecurityImpact.MINIMAL,
    input_visibility={"keywords": "always"},
    output_visibility={"total": "always", "notes": "visible"},
    requires_project=False,
    restricted_to=frozenset({SECURITY_EXPERT_AGENT}),
)
