"""Kodo runtime engine — decomposed into mixins + collaborators.

The public surface is unchanged: :class:`WorkflowEngine`. Internally the
former 4000-line module is split along its concern seams:

Mixins (share the engine instance's state via :class:`~._proto.EngineHost`):

- :mod:`._llm` — plugin/model resolution, silent LLM turns, security judge
- :mod:`._worker` — the single queue-driven worker coroutine
- :mod:`._turns` — top-level agent runs + the generic LLM turn/tool loop
- :mod:`._subagents` — gated spawns, subsessions, Author/Critic rounds
- :mod:`._resume` — Stop folding + cold-restart resume of dangling turns

Collaborators (own their state; reach back via narrow host protocols):

- :mod:`._events` — every client event emitter + cumulative cost
- :mod:`._compaction` — context gauge + in-place compaction
- :mod:`._titling` — silent session titling
- :mod:`._checkpointing` — shadow-git mirrors + undo/redo/rollback
- :mod:`._history` — session.jsonl read-back (feed rebuild, context rehydration)
- :mod:`._agent_review` — Agent Review's findings and its Agent Builder handoff
- :mod:`._review_rules` — the "always allow" rule a stored security review offers

:mod:`._core` wires it all together; :mod:`._shared` holds the shared
constants; :mod:`._services` adapts the engine to the tools' EngineServices
protocol.
"""

from ._agent_review import (
    AGENT_BUILDER_AGENT,
    HANDOFF_PROMPT_HEADING,
    AgentReviewHandoff,
    handoff_prompt,
)
from ._core import WorkflowEngine
from ._events import EngineEmitters
from ._review_rules import ReviewRuleError
from ._shared import _sanitize_short_name, _slugify_project_name, _unique_child_dir

__all__ = [
    "AGENT_BUILDER_AGENT",
    "HANDOFF_PROMPT_HEADING",
    "AgentReviewHandoff",
    "EngineEmitters",
    "ReviewRuleError",
    "WorkflowEngine",
    "handoff_prompt",
    "_sanitize_short_name",
    "_slugify_project_name",
    "_unique_child_dir",
]
