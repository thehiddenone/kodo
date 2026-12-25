"""``create_security_note`` tool — the security expert keeps what it learned."""

from __future__ import annotations

import asyncio
import json
import logging

from kodo.notes import NoteError

from ._security_notes import (
    security_note_store,
    verified_permission_marks,
    write_security_note,
)
from ._tool import Tool

__all__ = ["CreateSecurityNoteTool"]

_log = logging.getLogger(__name__)


class CreateSecurityNoteTool(Tool):
    """Write one note into the security notes of the session's project."""

    async def handle(self, tool_input: dict[str, object]) -> str:
        review = self.context.security_review
        if review is None:
            return _error("Security notes are written only during a review of a command.")
        if review.note_written:
            return _error("This review already has a note. Write one note per review.")
        info = self.context.services.session_info()
        store = security_note_store(info.working_dir) if info.notes_enabled else None
        if store is None:
            return _error(
                "This session has no working directory, so there is no project to keep a "
                "security note for. Go on without it."
            )

        name, text = tool_input.get("name"), tool_input.get("text")
        if not isinstance(name, str) or not isinstance(text, str):
            return _error("`name` and `text` must be strings.")
        keywords = tool_input.get("keywords")
        if not isinstance(keywords, list) or not all(isinstance(kw, str) for kw in keywords):
            return _error("`keywords` must be a list of strings.")

        marks: dict[str, str] = {}
        permission = tool_input.get("permission")
        # A model that has no permission to record often sends an empty one.
        if permission and permission != {"source": "", "quote": ""}:
            if not isinstance(permission, dict):
                return _error("`permission` must be an object with `source` and `quote`.")
            source = str(permission.get("source") or "")
            quote = str(permission.get("quote") or "")
            sentence, problem = review.find_sentence(source, quote)
            if problem:
                return _error(
                    f"{problem} The note was not stored. Quote a sentence that permits the "
                    "action, word for word, or leave `permission` out."
                )
            marks = verified_permission_marks(source, sentence)

        try:
            note = await asyncio.to_thread(
                write_security_note,
                store,
                info,
                name=name,
                keywords=keywords,
                text=text,
                marks=marks,
            )
        except NoteError as exc:
            return _error(str(exc))
        review.note_created(note.name, text.strip())
        _log.info("create_security_note: wrote %s", note.path)
        return json.dumps(
            {
                "path": str(note.path),
                "name": note.name,
                "keywords": list(note.keywords),
                "created": note.created.isoformat(),
                "permission": note.extra.get("permission", ""),
            }
        )


def _error(message: str) -> str:
    return json.dumps({"error": message})
