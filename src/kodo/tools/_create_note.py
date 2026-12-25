"""``create_note`` tool — store something learned as a note for later sessions."""

from __future__ import annotations

import asyncio
import json
import logging

from kodo.notes import SCOPE_GLOBAL, SCOPE_PROJECT, NoteError

from ._note_stores import global_note_store, project_note_store
from ._tool import Tool

__all__ = ["CreateNoteTool"]

_log = logging.getLogger(__name__)

_SWITCHED_OFF = "Notes are switched off in this run."
_NO_WORKING_DIR = (
    "This session has no working directory, so a project note cannot be stored. "
    f'Use scope "{SCOPE_GLOBAL}", or open a project first.'
)


class CreateNoteTool(Tool):
    """Write one note into the global or the project's notes folder."""

    async def handle(self, tool_input: dict[str, object]) -> str:
        info = self.context.services.session_info()
        if not info.notes_enabled:
            return _error(_SWITCHED_OFF)

        scope = tool_input.get("scope")
        if scope not in (SCOPE_GLOBAL, SCOPE_PROJECT):
            return _error(f'`scope` must be "{SCOPE_GLOBAL}" or "{SCOPE_PROJECT}".')
        keywords = tool_input.get("keywords")
        if not isinstance(keywords, list) or not all(isinstance(kw, str) for kw in keywords):
            return _error("`keywords` must be a list of strings.")
        texts = {key: tool_input.get(key) for key in ("name", "category", "text")}
        for key, value in texts.items():
            if not isinstance(value, str):
                return _error(f"`{key}` must be a string.")

        if scope == SCOPE_GLOBAL:
            store = global_note_store()
        elif (project := project_note_store(info.working_dir)) is not None:
            store = project
        else:
            return _error(_NO_WORKING_DIR)

        try:
            note = await asyncio.to_thread(
                store.create,
                name=str(texts["name"]),
                category=str(texts["category"]),
                keywords=keywords,
                text=str(texts["text"]),
                session_id=info.session_id,
                session_name=info.session_name,
            )
        except NoteError as exc:
            return _error(str(exc))
        _log.info("create_note: %s wrote %s", self.context.agent_name, note.path)
        return json.dumps(note.header())


def _error(message: str) -> str:
    return json.dumps({"error": message})
