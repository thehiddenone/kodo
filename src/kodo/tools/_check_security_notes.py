"""``check_security_notes`` tool — the security expert searches its own notes."""

from __future__ import annotations

import asyncio
import json

from kodo.notes import NOTE_KEYWORDS_MAX, normalize_keywords
from kodo.toolspecs import CHECK_SECURITY_NOTES_MAX_RESULTS

from ._security_notes import note_permits, security_note_store
from ._tool import Tool

__all__ = ["CheckSecurityNotesTool"]


class CheckSecurityNotesTool(Tool):
    """Search the security notes of the session's project."""

    async def handle(self, tool_input: dict[str, object]) -> str:
        raw = tool_input.get("keywords")
        if not isinstance(raw, list) or not all(isinstance(kw, str) for kw in raw):
            return json.dumps({"error": "`keywords` must be a list of strings."})
        keywords = normalize_keywords(raw)
        if not 1 <= len(keywords) <= NOTE_KEYWORDS_MAX:
            return json.dumps(
                {
                    "error": (
                        f"`keywords` has {len(keywords)} different entries. "
                        f"Give 1 to {NOTE_KEYWORDS_MAX}."
                    )
                }
            )

        info = self.context.services.session_info()
        store = security_note_store(info.working_dir) if info.notes_enabled else None
        matches = await asyncio.to_thread(store.search, keywords) if store is not None else []
        return json.dumps(
            {
                "notes": [
                    {
                        "path": str(match.note.path),
                        "name": match.note.name,
                        "keywords": list(match.note.keywords),
                        "created": match.note.created.isoformat(),
                        "permits": note_permits(match.note),
                    }
                    for match in matches[:CHECK_SECURITY_NOTES_MAX_RESULTS]
                ],
                "total": len(matches),
            }
        )
