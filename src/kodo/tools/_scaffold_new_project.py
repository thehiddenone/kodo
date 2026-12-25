"""``scaffold_new_project`` tool — set up a directory as a Kodo project.

Merges the former ``create_new_project`` and ``init_project`` handlers into
one: which underlying engine primitive runs is decided entirely by the
``path`` input.

* ``path`` given: delegates to ``EngineServices.init_project`` (the former
  ``init_project`` tool's behavior) — *path* must already exist; if it's
  already a Kodo project (``.kodo/checkpoints/`` present), the engine no-ops and reports
  ``already_scaffolded`` rather than erroring. *path* must be absolute: a
  relative one is rejected here, never resolved. There is no meaningful base
  to resolve it against — the server process's working directory is an
  accident of how it was launched — and a model that drops the leading ``/``
  (``Users/me/proj``) would otherwise get a directory it never named, sent on
  verbatim to the editor window.
* No ``path``, no workspace bound yet: delegates to
  ``EngineServices.bootstrap_project`` (the former ``create_new_project``
  bootstrap fork), regardless of whether ``name`` was given.
* No ``path``, workspace already bound: delegates to
  ``EngineServices.create_project`` and requires a non-empty ``name``.

The filesystem work and client round-trip for all three both live *above*
this package in the import graph (the engine's
:class:`~kodo.runtime.SessionWorkspace`, ``RootMirrorManager`` and the
message sink) — this handler is a thin shim that delegates and formats the
result. See :mod:`kodo.toolspecs._scaffold_new_project` for the full
behavior contract.

None of the three touches the editor window: the directory is bound to the
session as a root and becomes its working directory, which kodo-vsix shows
in the session header with a button the user clicks to add it to the
workspace. The result's ``open_in_editor`` says whether it already is one of
the window's folders.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from kodo.project import ProjectLayoutError

from ._tool import Tool

__all__ = ["ScaffoldNewProjectTool"]

_log = logging.getLogger(__name__)


class ScaffoldNewProjectTool(Tool):
    """Set up a directory — new or existing — as a Kodo project."""

    async def handle(self, tool_input: dict[str, object]) -> str:
        raw_path = tool_input.get("path")
        path = str(raw_path).strip() if isinstance(raw_path, str) else ""
        name = str(tool_input.get("name", "")).strip()
        if path and not Path(path).is_absolute():
            return json.dumps(
                {
                    "error": (
                        f"scaffold_new_project requires an absolute 'path', got {path!r}. "
                        "Pass the full path of the existing directory, starting from the "
                        "filesystem root."
                    )
                }
            )
        try:
            if path:
                result = await self.context.services.init_project(path)
            elif not self.context.has_workspace:
                result = await self.context.services.bootstrap_project(name)
            else:
                if not name:
                    return json.dumps(
                        {"error": "scaffold_new_project requires a non-empty 'name' or 'path'."}
                    )
                result = await self.context.services.create_project(name)
        except ProjectLayoutError as exc:
            return json.dumps({"error": str(exc)})
        if "error" in result:
            return json.dumps({"error": result["error"]})
        _log.info(
            "scaffold_new_project by %s: path=%r name=%r -> %s (open_in_editor=%s)",
            self.context.agent_name,
            path,
            name,
            result.get("path"),
            result.get("open_in_editor", False),
        )
        payload: dict[str, object] = {
            "path": result["path"],
            "name": result["name"],
            "scaffolded": result.get("scaffolded", True),
            "already_scaffolded": result.get("already_scaffolded", False),
            "open_in_editor": result.get("open_in_editor", False),
        }
        return json.dumps(payload)
