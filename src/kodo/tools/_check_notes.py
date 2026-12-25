"""``check_notes`` tool — find the notes of earlier sessions by keyword."""

from __future__ import annotations

import asyncio
import json

from kodo.notes import NOTE_KEYWORDS_MAX, normalize_keywords, scan_notes, search_notes
from kodo.toolspecs import CHECK_NOTES_MAX_RESULTS

from ._note_stores import global_note_store, project_note_store
from ._tool import Tool

__all__ = ["CheckNotesTool"]


class CheckNotesTool(Tool):
    """Search the global notes and the notes of the session's project."""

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
        if not info.notes_enabled:
            return json.dumps({"notes": [], "total": 0, "locations": []})

        project = project_note_store(info.working_dir)
        stores = [global_note_store(), *([project] if project is not None else [])]
        # A folder that a link leads out of holds no notes, and naming it would
        # invite the agent to edit files there.
        stores = [store for store in stores if store.contained]
        scan = await asyncio.to_thread(scan_notes, stores)
        matches = search_notes(scan.notes, keywords)
        return json.dumps(
            {
                "notes": [
                    {**match.note.header(), "matched": list(match.matched)}
                    for match in matches[:CHECK_NOTES_MAX_RESULTS]
                ],
                "total": len(matches),
                "locations": [str(store.root) for store in stores],
            }
        )
