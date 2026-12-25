"""What the engine adds to an agent's system prompt for one user prompt.

An agent file says everything about its own prompt except what depends on the
session: the user's standing instructions (``kodo.md``, doc/NOTES.md §3) and,
when the user chose so, the list of all notes (§6.3). :class:`PromptContext`
reads both once per user prompt and hands them out as finished blocks, which
the callers pass to :meth:`kodo.agents.AgentRegistry.get` as
``context_blocks``.

A nudge or a crash report continues the prompt it belongs to and reuses its
blocks, so the system prompt does not change in the middle of a turn, not even
when the user saves ``kodo.md`` or an agent stores a note meanwhile.

To add another block, build its text in :meth:`PromptContext.prepare` and
decide in :meth:`PromptContext.blocks_for` which agents get it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from kodo.agents import AgentRegistry
from kodo.project import (
    ProjectLayout,
    StandingInstructions,
    read_standing_instructions,
    render_standing_instructions,
    replace_old_manifest,
)
from kodo.tools import SessionInfo
from kodo.toolspecs import CHECK_NOTES

from ._events import EngineEmitters
from ._session_notes import SessionNotes

__all__ = ["PromptContext"]


class PromptContext:
    """Builds the session-dependent blocks of the system prompts of one session.

    One per engine. :meth:`prepare` comes first for every top-level turn, then
    :meth:`blocks_for` for each agent that is rendered during it.
    """

    __registry: AgentRegistry
    __emitters: EngineEmitters
    __global_kodo_md: Path
    __session_info: Callable[[], SessionInfo]
    __notes: SessionNotes
    __prepared: bool
    __instructions: StandingInstructions | None
    __note_list: str
    __warned: set[Path]

    def __init__(
        self,
        *,
        registry: AgentRegistry,
        emitters: EngineEmitters,
        global_kodo_md: Path,
        session_info: Callable[[], SessionInfo],
        notes: SessionNotes,
    ) -> None:
        """Bind the builder to the engine's collaborators. Reads nothing yet.

        Args:
            registry (AgentRegistry): Tells which agents take the user's input
                and which hold ``check_notes``.
            emitters (EngineEmitters): Shows warnings in the session.
            global_kodo_md (Path): ``~/.kodo/kodo.md``.
            session_info (Callable[[], SessionInfo]): The session's working
                directory right now, and whether notes are switched on. In a
                run without notes no ``kodo.md`` is read either (doc/NOTES.md
                §9).
            notes (SessionNotes): Builds the list of notes.
        """
        self.__registry = registry
        self.__emitters = emitters
        self.__global_kodo_md = global_kodo_md
        self.__session_info = session_info
        self.__notes = notes
        self.__prepared = False
        self.__instructions = None
        self.__note_list = ""
        self.__warned = set()

    async def prepare(self, agent_name: str, *, continues_prompt: bool = False) -> None:
        """Read what a new user prompt needs.

        Args:
            agent_name (str): The top-level agent the prompt runs on.
            continues_prompt (bool): The turn is a nudge or a crash report, so
                it keeps the blocks of the prompt before it.
        """
        if continues_prompt and self.__prepared:
            return
        self.__prepared = True
        # Whatever the top-level agent is: it may spawn one that holds check_notes.
        self.__note_list = await self.__notes.list_block()
        self.__instructions = None
        info = self.__session_info()
        if not info.notes_enabled or not self.__takes_instructions(agent_name):
            return
        working_dir = info.working_dir
        self.__instructions = await asyncio.to_thread(
            _load_instructions,
            self.__global_kodo_md,
            ProjectLayout(Path(working_dir)).kodo_md if working_dir else None,
        )

    def blocks_for(self, agent_name: str) -> tuple[str, ...]:
        """Return the blocks *agent_name* gets, in prompt order.

        Args:
            agent_name (str): Any agent, top-level or sub-agent.

        Returns:
            tuple[str, ...]: Finished text for ``AgentRegistry.get``.
        """
        blocks: list[str] = []
        if self.__instructions is not None and self.__takes_instructions(agent_name):
            blocks.append(render_standing_instructions(self.__instructions))
        if self.__note_list and CHECK_NOTES.name in self.__registry.declared_tools(agent_name):
            blocks.append(self.__note_list)
        return tuple(block for block in blocks if block)

    async def emit_warnings(self) -> None:
        """Show the user, once per file, that a ``kodo.md`` is not used as written."""
        if self.__instructions is None:
            return
        for file in self.__instructions.files:
            if file.warning and file.path not in self.__warned:
                self.__warned.add(file.path)
                # There is no notice event, and the client shows a recoverable
                # error as if the turn had failed, so the text says it has not.
                rest = "continues" if file.text else "continues without it"
                await self.__emitters.emit_error(
                    f"{file.warning} Your prompt {rest}.", recoverable=True
                )

    def __takes_instructions(self, agent_name: str) -> bool:
        """Whether *agent_name* is a top-level agent that works with the user.

        ``is_interactive`` alone is not enough: it is ``True`` for any name
        that is no top-level agent, so for every sub-agent too.
        """
        return self.__registry.knows_top_agent(agent_name) and self.__registry.is_interactive(
            agent_name
        )


def _load_instructions(global_path: Path, project_path: Path | None) -> StandingInstructions:
    """Read the files, replacing an old project manifest by the starter (blocking)."""
    instructions = read_standing_instructions(global_path, project_path)
    if instructions.global_file.old_manifest:
        replace_old_manifest(global_path, within=global_path.parent)
    project = instructions.project_file
    if project is not None and project.old_manifest:
        replace_old_manifest(project.path, within=project.path.parent.parent)
    return instructions
