"""Subagent registry — ``name -> SubAgent`` lookup.

Loads all ``.md`` files from the subagents package directory at construction time.

Shared prompt text
==================

There is **one** way to reuse prompt text across agents, and it is textual
inclusion: a ``{SHARED:<name>}`` token anywhere in an agent's body is replaced
with the contents of ``shared_<name>.md`` from this package. That is the whole
rule. It replaced three separate mechanisms that all did the same thing by
different means — ``bases:`` frontmatter (prepended), *preambles* (appended,
two of them gated on a tool grant and a frontmatter flag), and a Python
constant substituted into a bespoke placeholder — none of which an agent author
could see the effect of without reading the registry.

Consequences worth knowing:

- **Placement is the agent's**, so an author decides where each block reads
  best rather than accepting a fixed prepend/append slot. The convention the
  agents follow is: shared *contracts* (``escalation``, ``dependencies``) sit
  where the body refers to them, ``task_input`` sits right after the opening
  identity paragraph, and the rule blocks close the file in the order
  ``editing`` (if any) → ``callouts`` (if any) → ``working_rules`` →
  ``security``.
- **Inclusion is the declaration.** ``SubAgent.bases`` and a ``callouts:``
  frontmatter flag both disappeared: an agent that wants the callout rules
  writes ``{SHARED:callouts}``, and that *is* the opt-in. No registry-side gate
  decides for it.
- **Nothing is auto-appended**, so an agent that forgets ``{SHARED:security}``
  would ship without injection resistance. Three checks make that impossible:
  :meth:`AgentRegistry.__validate_shared` raises at construction if a prompt is
  missing a block in :data:`_REQUIRED_SHARED` or (when it holds a
  ``modifies_files`` tool) ``editing``; ``test_agents.py`` scans every
  ``agent_*.md`` / ``subagent_*.md`` for the same thing so it fails at build
  time rather than at runtime; and an unknown ``{SHARED:name}`` is itself a
  load error, so a typo cannot silently render nothing.
- **One exception: text that depends on the session.** A caller may pass
  finished ``context_blocks`` to :meth:`AgentRegistry.get`, and they go into
  the prompt although the agent's file does not ask for them. The engine uses
  this for the user's standing instructions (``kodo.md``, doc/NOTES.md §3.2)
  and the list of notes (§6.3), which have to reach a user-installed agent too,
  and that one need not carry any token. The registry only places the text,
  before the ``security`` block when that closes the prompt; it does not know
  what the text is.
- Substitution is a **single pass**. Shared files may not contain tokens of
  their own (checked at load), which makes one pass provably sufficient and
  rules out include cycles.

The rule blocks close a prompt rather than opening it, so every prompt starts
on the agent's identity and role and ends with the rules that bind them —
``security`` last, being both highest-precedence and the block a long prompt
can least afford to have skimmed. Because the system prompt is rebuilt fresh on
every turn, all of it is present regardless of context compaction (compaction
only rewrites the conversation history, never the system prompt).

Two shared blocks are deliberately *not* included by every agent, because
sending them everywhere was counterproductive rather than merely wasteful:
``editing`` names ``edit_file``/``create_file`` and reaches only agents granted
such a tool (roughly half of them never write a file, and telling a critic how
to keep a diff minimal contradicts the "use only your granted tools" rule in
``security``); ``callouts`` reaches only the two top-level agents, since a
sub-agent's text is buried in a collapsed subsession block whose open/close
callouts the *client* draws.

An agent's granted tools are **not** described in its prompt. They reach the
model through the LLM tool-definition ``tools`` argument, whose description is
built from the spec by :func:`kodo.toolspecs.tool_description`. The registry's
only concern with ``tools:`` frontmatter is therefore validation (every declared
name must resolve to a :class:`~kodo.toolspecs.ToolSpec`, checked at load time)
and the autonomous filter: tools whose spec marks ``autonomous_mode`` as
``unavailable`` are dropped from the :attr:`SubAgent.tools` set returned by
:meth:`AgentRegistry.get` when ``autonomous=True``, so they are never offered.

Two tools are **generated per agent** rather than taken from the static catalog,
so their schemas are the sub-agents' real ones instead of an opaque ``object``:

- :meth:`AgentRegistry.run_subagent_specs` mints one ``run_subagent_<name>``
  tool per invocable sub-agent in a caller's allow-list, each declaring that
  sub-agent's ``input_schema`` inline and carrying that sub-agent's own
  ``## Purpose`` body as its description. A sub-agent that declares a
  ``critic:`` gets the loop contract (an optional ``max_rounds``; a ``review``
  block in its output), because one such call runs the entire author→critic
  loop.
- :meth:`AgentRegistry.return_result_specs` mints the ``return_result`` an agent
  sees, with ``result`` bound to that agent's own ``output_schema``.

Both are fed to :func:`kodo.tools.tools_for_agent` as replacements for the
catalog's canonical ``run_subagent`` / ``return_result`` entries; see
:func:`kodo.runtime.agent_tool_specs`, which is the single place that assembles
them.

**There is no sub-agent roster.** A caller used to embed a
``{PLACEHOLDER:SUBAGENTS}`` token that expanded into an intro, a
tool/agent/review/kind table, and every listed sub-agent's ``## Purpose``
paragraph. That was a prompt-side description of tools — precisely what
doc/TOOLS.md §7 forbids everywhere else — and it duplicated a second, terser
description each sub-agent also carried on its ``SubAgentSpec``. Both collapsed
into the generated tool: ``## Purpose`` *is* the ``run_subagent_<name>``
description now, joined by the sentence saying whether the sub-agent is a
pipeline stage or an on-demand specialist (from ``standalone:``) and, for an
author, the review-loop contract (from ``critic:``). ``SubAgentSpec`` no longer
has a ``description`` field at all. A **critic** is not invocable and gets no
tool of its own; what a caller needs to know about it lives in its author's
description, and its own ``## Purpose`` stays in its own prompt.

A schema-bearing agent's own system prompt never contains its input or output
schema either — no ``## Your Task Contract`` block, no JSON dump. It only gets
``{SHARED:task_input}``, a short fixed pointer to where its real task lands: the
first user turn, rendered per call (with real values, per-field descriptions,
and the `return_result` reminder) by
:func:`kodo.runtime._engine._subagents._render_task_input`, never here.
Including that block is what *opts an agent into* the note, which fixed a
standing inaccuracy: it used to be injected into every schema-bearing agent,
including ``compactor``, which the engine seeds with a bare transcript message
rather than a rendered task turn. An agent with no ``SubAgentSpec`` including
it is a load-time error.

Installed skills
================

One further substitution shares the same philosophy: ``{SKILLS}`` expands to
the catalog of skills installed under ``~/.kodo/skills`` (doc/SKILLS.md). It
differs from ``{SHARED:…}`` in exactly one way — its content comes from the
live filesystem instead of a file in this package, so it is expanded per
:meth:`AgentRegistry.get` rather than once at construction, and a skill the
user drops in mid-session is advertised on the next turn.

The **tool grant is the opt-in**: an agent gets skills by declaring
``use_skill`` in its ``tools:`` frontmatter, and :meth:`AgentRegistry.
__validate_skills` then *requires* the ``{SKILLS}`` token in its body (and
rejects the token without the grant). So there is still no engine-side "which
agents get skills" rule to keep in sync — an agent declares it, the same way it
declares everything else it can do.

Raises :class:`~._loader.AgentLoadError` on duplicate names, missing entries, a
tool with no matching :class:`~kodo.toolspecs.ToolSpec`, a ``critic:`` that does
not resolve to an agent declaring ``role: critic``, an unknown/missing/nested
``{SHARED:…}``, a sub-agent with no ``## Purpose``, or ``{SHARED:task_input}``
in an agent with no spec, or a ``use_skill``/``{SKILLS}`` half-declaration.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from kodo import __version__
from kodo.plan import (
    PLAN_CONTEXT_FIELD,
    PLAN_OUTPUT_FIELDS,
    PLAN_TASK_TITLE_FIELD,
    PLAN_TASKS_FIELD,
)
from kodo.project import kodo_skills_dir
from kodo.skills import SkillStore, render_catalog
from kodo.toolspecs import (
    ALL_TOOLS,
    GET_FINDINGS,
    RETURN_RESULT,
    RUN_SUBAGENT,
    USE_SKILL,
    ToolSpec,
    build_return_result_spec,
    build_run_subagent_spec,
)

from ._loader import AgentLoadError, SubAgent, load_agent
from ._topagent import TopAgent, TopAgentLoadError, load_top_agents
from ._userstore import BrokenAgent, UserAgents, UserAgentStore
from .subagents import (
    ALL_ROLES,
    ALL_SCOPES,
    ALL_SUBAGENTS,
    PRODUCES_REMAINDER,
    SCOPE_UNDER_REVIEW,
    SubAgentSpec,
)

# ``shared_<name>.md`` in this package ⇄ ``{SHARED:<name>}`` in an agent body.
# The lowercase-only name pattern is deliberate: it matches the filenames, so a
# stray ``{SHARED:Security}`` fails the unknown-name check loudly instead of
# being silently normalized into something that happens to work.
SHARED_FILE_PREFIX = "shared_"
_SHARED_TOKEN_RE = re.compile(r"\{SHARED:([a-z0-9_]+)\}")

# ---------------------------------------------------------------------------
# Phase blocks — round-aware prompt text
# ---------------------------------------------------------------------------
#
# A ``{PHASE:<name>} … {/PHASE}`` block in an agent body is kept only when the
# engine spawns that agent in phase ``<name>``, and removed otherwise. It exists
# because an author's two jobs are genuinely different work: writing a document
# from nothing, and surgically resolving a backlog of findings against one that
# already exists. Before this, both got the same prompt — every authoring
# standard restated on a round whose whole task was "fix these three things and
# change nothing else".
#
# The alternative considered and rejected was a separate ``corrector`` sub-agent
# per author. The reviewable unit is keyed by *agent name*
# (``<project>/<agent>[/<responsibility>]``, doc/FINDINGS.md §2), so a second
# name would fork the work-product ledger and the findings backlog with it; the
# corrector would also need its author's entire domain standards (you cannot fix
# a "compound requirement" finding without knowing the requirement rules) and a
# twin ``SubAgentSpec``. A conditional section buys the same behavioural shaping
# with none of that.
#
# Opting in is the *inclusion*, exactly like ``{SHARED:…}``: an agent that writes
# no phase block renders identically in every phase. There is deliberately no
# ``phases:`` frontmatter key — that would be the ``callouts:`` flag this module
# already retired once.
PHASE_INITIAL = "initial"
PHASE_REVISION = "revision"

#: Every phase the engine can render an agent in.
#:
#: ``initial`` — no work product exists yet for this author (and responsibility):
#: it is writing from its inputs. ``revision`` — one does, so the agent is
#: resolving the findings backlog against files it already wrote.
#:
#: Two, not three: a user's rejection at the approval gate is minted as a
#: finding in the *same* backlog as every critic finding, distinguished by
#: ``reported_by`` (doc/FINDINGS.md §6). Splitting ``revision`` into critic and
#: user variants would re-divide what that design deliberately unified, and the
#: agent has to read the merged backlog either way.
ALL_PHASES: frozenset[str] = frozenset({PHASE_INITIAL, PHASE_REVISION})

_PHASE_OPEN_RE = re.compile(r"\{PHASE:([a-z0-9_]+)\}")
_PHASE_CLOSE = "{/PHASE}"
_PHASE_BLOCK_RE = re.compile(r"\{PHASE:([a-z0-9_]+)\}(.*?)\{/PHASE\}", re.DOTALL)
# A closing token that mistakenly names its phase. Caught explicitly because the
# silent failure is nasty: ``{/PHASE:revision}`` matches no close, so the block
# stays open and swallows the rest of the prompt into one phase.
_PHASE_NAMED_CLOSE_RE = re.compile(r"\{/PHASE:[^}]*\}")
_BLANK_RUN_RE = re.compile(r"\n{3,}")


def phase_token(phase: str) -> str:
    """Return the token that opens a *phase* block — ``{PHASE:<phase>}``.

    One place builds this string, so tests and error messages cannot drift from
    what :data:`_PHASE_OPEN_RE` actually matches.
    """
    return f"{{PHASE:{phase}}}"


def render_phase(text: str, phase: str) -> str:
    """Return *text* with only the *phase* blocks kept, unwrapped.

    Every ``{PHASE:<name>} … {/PHASE}`` block whose name is *phase* is replaced
    by its own contents; every other block is removed entirely. The blank lines
    a removed block leaves behind are collapsed so a stripped prompt does not
    read as though something is missing.

    Text with no phase block at all is returned **unchanged** — not merely
    equal, but untouched — so the ~30 agents that use none pay nothing and
    cannot be affected by the whitespace normalization.
    """
    if "{PHASE:" not in text:
        return text

    def _keep(match: re.Match[str]) -> str:
        return match.group(2).strip() if match.group(1) == phase else ""

    return _BLANK_RUN_RE.sub("\n\n", _PHASE_BLOCK_RE.sub(_keep, text)).strip()


def _validate_phase_tokens(text: str, source: Path) -> None:
    """Check every phase token in *text* is known, closed, and not nested.

    All three failures are silent at run time and expensive to trace — an
    unknown name renders nothing, an unbalanced block swallows the remainder of
    the prompt, and a nested one is matched non-greedily into something nobody
    wrote — so each is a load-time error, like every other check in this module.

    Args:
        text: The raw body (an agent's, or a ``shared_*.md`` file's).
        source: Path named in the error, so the author knows which file to open.

    Raises:
        AgentLoadError: An unknown phase name, a named closing token, a
            close with no open (or vice versa), or a nested block.
    """
    named_close = _PHASE_NAMED_CLOSE_RE.search(text)
    if named_close:
        raise AgentLoadError(
            f"{source}: closing phase token {named_close.group(0)!r} must not name a "
            f"phase — write {_PHASE_CLOSE!r}"
        )

    unknown = sorted({m.group(1) for m in _PHASE_OPEN_RE.finditer(text)} - ALL_PHASES)
    if unknown:
        raise AgentLoadError(
            f"{source}: unknown phase(s) {unknown} — known phases: {sorted(ALL_PHASES)}"
        )

    # Walk opens and closes in document order: a well-formed body alternates
    # open, close, open, close. Anything else is a nesting error or a stray.
    tokens = sorted(
        [(m.start(), "open") for m in _PHASE_OPEN_RE.finditer(text)]
        + [(m.start(), "close") for m in re.finditer(re.escape(_PHASE_CLOSE), text)]
    )
    depth = 0
    for _position, kind in tokens:
        if kind == "open":
            depth += 1
            if depth > 1:
                raise AgentLoadError(
                    f"{source}: phase blocks must not nest — a "
                    f"{phase_token('<name>')} was opened before the previous "
                    f"{_PHASE_CLOSE}"
                )
        else:
            depth -= 1
            if depth < 0:
                raise AgentLoadError(f"{source}: a {_PHASE_CLOSE} appears with no phase block open")
    if depth:
        raise AgentLoadError(f"{source}: a phase block is never closed with {_PHASE_CLOSE}")


def shared_token(name: str) -> str:
    """Return the token that includes ``shared_<name>.md`` — ``{SHARED:<name>}``.

    One place builds this string, so the tests and the error messages cannot
    drift from what :data:`_SHARED_TOKEN_RE` actually matches.
    """
    return f"{{SHARED:{name}}}"


# Shared blocks every agent's prompt must include, checked at construction.
# Nothing is auto-appended any more (inclusion is the agent's own declaration),
# so without this an agent could ship with no injection resistance and no
# working rules, and the only symptom would be bad model behavior. Kept minimal
# on purpose: a block belongs here only if *no* agent could correctly omit it.
_SECURITY_SHARED = "security"
_REQUIRED_SHARED: tuple[str, ...] = ("working_rules", _SECURITY_SHARED)

# The shared block an agent must include when it can change files on disk, and
# the tools that make it so — read off the live specs rather than named here.
# The pairing is what keeps ``ToolSpec.modifies_files`` honest: grant a
# file-touching tool without the discipline and construction fails.
_EDITING_SHARED = "editing"
_FILE_MODIFYING_TOOLS: frozenset[str] = frozenset(t.name for t in ALL_TOOLS if t.modifies_files)

# The shared block that tells a sub-agent where its real task lands. Valid only
# in an agent the engine seeds from a structured ``task_input`` (i.e. one with a
# ``SubAgentSpec``); see the module docstring.
_TASK_INPUT_SHARED = "task_input"

# The findings protocol (doc/FINDINGS.md §7), split in two because the halves
# have opposite obligations: an author reads the backlog and fixes it, a critic
# reads it and is the only one that may close anything. ``get_findings`` is the
# grant that *is* the opt-in, and the pairing is validated in both directions —
# a grant with neither block leaves an agent holding a tool it was never told to
# use, and a block without the grant tells it to call a tool it does not have.
_FINDINGS_SHARED: tuple[str, ...] = ("findings_author", "findings_critic")
_GET_FINDINGS_TOOL = GET_FINDINGS.name

# The terminal tool every schema-bearing sub-agent is auto-granted (so it can
# return its result against its declared output schema). Granted in the registry
# rather than per-frontmatter so it can never drift from a spec's existence.
# Replaced per-agent by ``return_result_specs`` before it reaches the LLM.
_RETURN_RESULT_TOOL = RETURN_RESULT.name

# ``{SKILLS}`` ⇄ the installed-skills catalog (doc/SKILLS.md §3). A second
# substitution alongside ``{SHARED:<name>}``, deliberately shaped like it —
# placement is the agent author's, and nothing is auto-appended — but expanded
# from the *live* ``~/.kodo/skills`` directory rather than a file in this
# package, so a skill installed mid-session shows up on the next turn. It takes
# no name, since there is only ever one catalog.
SKILLS_TOKEN = "{SKILLS}"

# The tool grant that *is* the opt-in: an agent gets skills by declaring
# ``use_skill``. ``__validate_skills`` binds the two together in both
# directions, so the grant and the catalog can never appear without each other
# (a tool with nothing to name, or a catalog the agent cannot act on).
_USE_SKILL_TOOL = USE_SKILL.name

# The catalog name an agent declares in its ``tools:`` frontmatter to opt into
# spawning sub-agents. It is never offered as-is: ``run_subagent_specs`` expands
# it into one variant per sub-agent the agent may invoke.
_RUN_SUBAGENT_TOOL = RUN_SUBAGENT.name

#: Directory, relative to ``agents_dir``, holding the sub-agent prompts and
#: their specs. Top-level agents sit in ``agents_dir`` itself, beside the
#: ``shared_*.md`` blocks both kinds include.
SUBAGENTS_SUBDIR = "subagents"

#: Attribution key for a problem that belongs to the top-level agent *set*
#: rather than to any one of them (two defaults, an unreadable config file).
#: Bracketed so it cannot collide with a real agent name.
_TOP_AGENT_SET_KEY = "(top-level agents)"


class _Problems:
    """Validation failures collected per agent, so all of them are reported.

    The registry used to raise on the first problem it found, which made a
    broken agent set a sequence of one-line fixes: correct the tool typo, run
    again, learn about the missing shared block, run again. Every check now
    *records* instead, and construction raises once at the end with the whole
    picture grouped by agent.

    Attribution is the point, not just the batching. A check that knows which
    agent is at fault can say so — and a later tier of agents the registry must
    not fail hard on (doc/TOP_AGENT_PROPOSAL.md §4.3's user-installed agents)
    needs exactly that to demote one entry instead of refusing the whole set.
    That tier does not exist yet; this is the shape it will need.
    """

    __entries: dict[str, list[str]]
    __paths: dict[str, Path]

    def __init__(self) -> None:
        self.__entries = {}
        self.__paths = {}

    def add(self, name: str, message: str, path: Path | None = None) -> None:
        """Record one failure against *name*.

        Args:
            name: The agent (or file stem) at fault.
            message: What is wrong, with no path prefix — :meth:`report` prints
                the path once per agent instead.
            path: Source file, when the caller knows it.
        """
        self.__entries.setdefault(name, []).append(message)
        if path is not None:
            self.__paths[name] = path

    def extend(self, name: str, messages: list[str], path: Path | None = None) -> None:
        """Record several failures against *name*."""
        for message in messages:
            self.add(name, message, path)

    @property
    def any(self) -> bool:
        """Whether anything was recorded."""
        return bool(self.__entries)

    def take(self, names: frozenset[str]) -> list[tuple[str, list[str], Path | None]]:
        """Remove and return every entry recorded against one of *names*.

        The mechanism behind "packaged agents fail fast, user agents fail
        visibly": the registry drains the user-attributed half of the
        accumulator into broken rows, and whatever remains is by definition a
        problem with a packaged file and is raised.

        Args:
            names: The agent names to drain — the user-installed set.

        Returns:
            list[tuple[str, list[str], Path | None]]: ``(name, messages, path)``
            per drained agent, in name order.
        """
        taken: list[tuple[str, list[str], Path | None]] = []
        for name in sorted(self.__entries.keys() & names):
            taken.append((name, self.__entries.pop(name), self.__paths.pop(name, None)))
        return taken

    def report(self) -> str:
        """The aggregated message, grouped by agent in name order."""
        count = len(self.__entries)
        noun = "agent" if count == 1 else "agents"
        lines = [f"{count} {noun} failed validation:"]
        for name in sorted(self.__entries):
            where = self.__paths.get(name)
            lines.append(f"\n{name}" + (f" ({where})" if where is not None else ""))
            lines.extend(f"  - {m}" for m in self.__entries[name])
        return "\n".join(lines)


# Every tool spec, keyed by tool name (names are unique in the catalog).
_SPECS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in ALL_TOOLS}


def _output_fields(spec: SubAgentSpec) -> frozenset[str]:
    """Every property name *spec*'s output schema declares.

    Handles the top-level ``oneOf`` a dual-role agent uses by unioning across
    the branches — a role may legitimately be carried by a field that only one
    branch declares.
    """
    schemas: list[object] = [spec.output_schema]
    one_of = spec.output_schema.get("oneOf")
    if isinstance(one_of, list):
        schemas.extend(one_of)
    fields: set[str] = set()
    for schema in schemas:
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if isinstance(properties, dict):
            fields.update(str(k) for k in properties)
    return frozenset(fields)


# Every sub-agent's typed interface, keyed by agent name. An agent that has an
# entry here is "schema-bearing": it is auto-granted ``return_result`` and may
# include ``{SHARED:task_input}``. Its schemas reach a *caller* as real JSON
# Schema on the generated ``run_subagent_<name>`` tool, and reach the agent
# *itself* as the real values under ``## Input Parameters`` at the bottom of its
# first message (see ``kodo.runtime._engine._subagents._render_task_input``) —
# no schema is ever shown in a system prompt. Top-level agents (guide,
# problem_solver) have no spec and are left untouched.
#: Every **built-in** sub-agent spec, keyed by name. A registry consults its own
#: union of this and whatever the user root declared (``AgentRegistry.spec``);
#: this constant stays the packaged catalog, which is what the tests that sweep
#: the shipped set exhaustively actually want.
SUBAGENT_SPECS_BY_NAME: dict[str, SubAgentSpec] = {s.name: s for s in ALL_SUBAGENTS}


def _review_output_schema(output_schema: dict[str, object], critic: str) -> dict[str, object]:
    """Return *output_schema* with the review loop's ``review`` block added.

    What a ``run_subagent_<author>`` call returns when the engine ran a review
    loop: everything the author itself declared, plus how the loop ended. The
    caller needs both — the author's ``paths``/``summary`` to schedule the next
    stage, and ``review`` to know whether this work product is settled or needs
    its attention.

    Args:
        output_schema: The author sub-agent's own declared ``output_schema``.
        critic: Name of the critic that reviewed it (named in the prose so the
            caller can attribute the findings), or ``""`` for an author whose
            only reviewer is the **user** at the approval gate
            (``user_review: true`` with no ``critic:``). The block itself is
            identical either way — the loop shape differs, what it reports does
            not — so only the one-line description changes.

    Returns:
        dict[str, object]: A new schema; the input is not mutated.
    """
    props_raw = output_schema.get("properties")
    properties: dict[str, object] = dict(props_raw) if isinstance(props_raw, dict) else {}
    required_raw = output_schema.get("required")
    required = [str(r) for r in required_raw] if isinstance(required_raw, list) else []

    properties["review"] = {
        "type": "object",
        "description": (
            f"How the `{critic}` review loop ended."
            if critic
            else "How the user review loop ended."
        ),
        "properties": {
            "status": {
                "type": "string",
                "description": (
                    "The file's status after the last round: 'accepted', "
                    "'pending_acceptance', 'needs_revision', or 'pending_review'."
                ),
            },
            "outcome": {
                "type": "string",
                "description": (
                    "Why the loop stopped: 'accepted' ("
                    + (
                        "the critic accepted and any user sign-off landed"
                        if critic
                        else "the user signed off on the work product"
                    )
                    + "), 'escalated' (the author returned a "
                    "blocker in `reason` it cannot resolve, so no review ran and "
                    "no further round was spent — resolve it and re-run), "
                    "'max_rounds' (the budget ran out with findings still "
                    "outstanding), 'not_converging' (a round closed nothing and "
                    "found nothing, so further rounds were judged wasteful), or "
                    "'not_reviewed' (the author reported no file to review). "
                    "Anything but 'accepted' needs your decision."
                ),
            },
            "rounds": {
                "type": "integer",
                "description": "How many review rounds ran.",
            },
            "outstanding": {
                "type": "integer",
                "description": (
                    "How many findings are still outstanding against the file; 0 when "
                    "accepted. The findings themselves live in the author/critic "
                    "backlog, which is theirs, not yours — you act on the count and "
                    "the outcome."
                ),
            },
        },
        "required": ["status", "outcome", "rounds", "outstanding"],
    }
    return {
        **output_schema,
        "properties": properties,
        "required": [*required, "review"],
    }


# Tools withheld entirely in autonomous mode.
_AUTONOMOUS_DISABLED: frozenset[str] = frozenset(
    t.name for t in ALL_TOOLS if t.autonomous_mode and "unavailable" in t.autonomous_mode.lower()
)


class AgentRegistry:
    """Index of all loaded subagents, looked up by name.

    Every agent returned by :meth:`get` has every ``{SHARED:<name>}`` token in
    its body replaced with ``shared_<name>.md``'s contents, and its tool set
    filtered for the requested mode.

    Args:
        agents_dir: Directory containing the ``shared_*.md`` blocks, the
            ``subagent_*.md`` files, and the ``agent_*.md`` top-level agent files
            (``guide``, ``problem_solver``).

    Raises:
        AgentLoadError: a shared file is empty or itself contains a
            ``{SHARED:…}`` token, an agent references a tool with no matching
            :class:`~kodo.toolspecs.ToolSpec`, an agent includes an unknown
            shared block, omits a required one, holds a file-modifying tool
            without ``{SHARED:editing}``, or includes ``{SHARED:task_input}``
            without being schema-bearing.
    """

    __slots__ = (
        "__agents",
        "__agents_dir",
        "__broken",
        "__declared_default",
        "__preferred_default",
        "__shared",
        "__skills",
        "__skills_dir",
        "__specs",
        "__top_agent_by_value",
        "__top_agents",
        "__user_dir",
        "__user_names",
    )

    def __init__(
        self,
        agents_dir: Path,
        skills_dir: Path | None = None,
        preferred_default: Callable[[], str] | None = None,
        user_dir: Path | None = None,
    ) -> None:
        # The skills root is injectable purely so tests can point at a temp
        # directory; every production caller
        # leaves it None and gets ``~/.kodo/skills``. The store itself holds no
        # cache — it re-scans on each read — so binding it once here still sees
        # skills installed after the server started.
        self.__skills_dir = skills_dir
        self.__agents_dir = agents_dir
        # ``None`` means "this registry has no user root at all" — every test
        # fixture over a temp directory of synthetic agents. It is *not* the
        # same as an empty root: a registry with
        # no user root reports no broken rows and refuses a reload.
        self.__user_dir = user_dir
        self.__skills = SkillStore(skills_dir if skills_dir is not None else kodo_skills_dir())
        # The user's preferred starting agent, read *live* on every
        # ``default_top_agent()`` so a settings change applies without a
        # restart — the same treatment ``housekeeper_llm`` and the skills store
        # get. Injected as a callable rather than a value because this package
        # knows nothing about settings files and should not learn.
        self.__preferred_default = preferred_default
        # Shared blocks (``shared_<name>.md``), keyed by ``<name>``. Never
        # globbed as agents (those globs are ``subagent_*.md`` / ``agent_*.md``),
        # so a shared file can never register as a spawnable agent.
        self.__shared: dict[str, str] = {}
        for path in sorted(agents_dir.glob(f"{SHARED_FILE_PREFIX}*.md")):
            name = path.stem[len(SHARED_FILE_PREFIX) :]
            text = path.read_text(encoding="utf-8").strip()
            if not text:
                raise AgentLoadError(f"{path}: shared file is empty")
            # Substitution is a single pass, which is only provably sufficient
            # while shared files carry no tokens themselves. Rejecting them here
            # is also what rules out include cycles, without a visited-set walk.
            nested = _SHARED_TOKEN_RE.search(text)
            if nested:
                raise AgentLoadError(
                    f"{path}: shared files must not include other shared files "
                    f"(found {nested.group(0)}); inclusion is a single pass"
                )
            # Phase blocks *are* allowed here, unlike nested shared tokens:
            # substitution happens once at construction and phase stripping per
            # `get()`, so the order is well defined and a shared block can carry
            # revision-only text. Only its well-formedness is checked — whether
            # the including agent is ever spawned with a phase is checked on the
            # agent itself.
            _validate_phase_tokens(text, path)
            self.__shared[name] = text
        self.__agents: dict[str, SubAgent] = {}
        # Every failure is collected rather than raised, so construction reports
        # the whole broken set at once instead of one problem per run.
        problems = _Problems()
        # One registry holds both kinds, looked up by name regardless of which
        # it is — but they are read from different places, because they are
        # different things: top-level agents sit in ``agents_dir`` itself
        # (beside the ``shared_*.md`` blocks both kinds include), sub-agents in
        # ``agents_dir/subagents`` alongside the specs that are theirs alone.
        # The ``agent_``/``subagent_`` prefixes are kept even though the
        # directory now says the same thing: a prompt file names its own kind,
        # wherever you meet it.
        agent_paths = sorted((agents_dir / SUBAGENTS_SUBDIR).glob("subagent_*.md")) + sorted(
            agents_dir.glob("agent_*.md")
        )
        # Every built-in agent's version *is* Kōdo's — a packaged agent ships
        # with the product and has nothing of its own to declare — so the
        # frontmatter never carries one and the stamp is applied here, at the
        # one place that knows a prompt came from the packaged root.
        builtin = [
            replace(agent, version=__version__)
            for agent in self.__load_prompts(agent_paths, problems)
        ]
        # The user root, scanned fail-soft: a malformed third-party file becomes
        # a row the user can see and delete, never an exception past this point.
        scan = UserAgentStore(user_dir).scan() if user_dir is not None else UserAgents()
        broken: list[BrokenAgent] = list(scan.broken)
        self.__user_names = frozenset(a.name for a in scan.agents)
        # One flat namespace over both roots, safe because every built-in name
        # carries the reserved ``kodo_`` prefix and ``UserAgentStore`` refuses it
        # on a user file. A collision can therefore only be user-vs-user, which
        # is impossible too (a name is a directory or a filename stem), so this
        # is a belt-and-braces check rather than a live hazard.
        self.__specs = dict(SUBAGENT_SPECS_BY_NAME)
        for spec in scan.specs:
            self.__specs[spec.name] = spec
        for agent in (*builtin, *scan.agents):
            path = agent.source_path
            user = agent.name in self.__user_names
            # A *user* prompt is not required to include the shared blocks — it
            # may include them and inherit Kōdo's prose, or ship its own. An
            # unknown block name is still an error either way, because it would
            # silently render nothing.
            problems.extend(agent.name, self.__validate_tools(agent), path)
            problems.extend(agent.name, self.__validate_shared(agent, required=not user), path)
            problems.extend(agent.name, self.__validate_skills(agent), path)
            problems.extend(agent.name, self.__validate_phases(agent), path)
            problems.extend(agent.name, self.__validate_user_review(agent), path)
            problems.extend(agent.name, self.__validate_planner(agent), path)
            self.__agents[agent.name] = agent
        # Cross-agent validation runs in a loop, because demoting a user agent
        # can invalidate another that named it. Each round re-checks whatever
        # survived the last; with a finite agent set it settles, and in the
        # overwhelmingly common case (nothing broken) it runs exactly once.
        while True:
            self.__validate_cross_agent(problems)
            self.__validate_artifact_roles(problems)
            demoted = self.__demote_user_agents(problems)
            if not demoted:
                break
            broken.extend(demoted)
        # The top-agent pass runs after the loop has settled, so a user agent
        # that failed above is already gone when its config is matched against
        # the loaded set — the alternative is a "config with no prompt" error
        # blaming the config for the prompt's fault.
        # Only the configs whose prompt survived the loop above. A bundle that
        # was demoted for its *prompt* must not then be blamed a second time for
        # a config that now points at nothing — one fault, one row.
        surviving = tuple(cfg for cfg in scan.configs if cfg.name in self.__agents)
        self.__build_top_agents(agents_dir, surviving, problems)
        broken.extend(self.__demote_user_agents(problems))
        self.__drop_demoted_top_agents()
        self.__broken = tuple(sorted(broken, key=lambda b: (not b.is_top_level, b.name)))
        if problems.any:
            # Whatever is left is attributed to a **built-in** agent: a bug in
            # the repo, which must stop the server exactly as it always has.
            # Every user-attributed problem became a row above.
            raise AgentLoadError(problems.report())

    def __validate_cross_agent(self, problems: _Problems) -> None:
        """Validate every reference one loaded agent makes to another.

        Runs only once every agent is loaded, because each rule here is a
        question about the *set*: does this ``critic:`` resolve to something
        that really declares ``role: critic``, does every ``subagents:`` entry
        exist, does every sub-agent somebody can spawn carry the ``## Purpose``
        that becomes its tool description.

        Idempotent, so the demotion loop can re-run it over the survivors: it
        only reads the loaded set and records into *problems*.

        Args:
            problems: Accumulator; every failure is attributed to the agent that
                made the bad reference, not to the one it pointed at.
        """
        # Every sub-agent some caller may spawn — the union of all
        # ``subagents:`` allow-lists. Exactly these get a generated
        # ``run_subagent_<name>`` tool, so exactly these need the ``## Purpose``
        # that becomes its description. Derived rather than assumed: the
        # engine-driven agents (``compactor``, ``web_search``,
        # ``toolchain_depsmgr``) sit in no allow-list and correctly have none.
        invocable = {name for agent in self.__agents.values() for name in agent.subagent_order}
        # Second pass — every agent is loaded now, so cross-agent references can
        # be validated: a declared ``critic:`` must resolve to a real agent that
        # actually declares ``role: critic`` (otherwise the engine would spawn
        # something that never records a verdict).
        for agent in self.__agents.values():
            # ``subagents:`` and the ``run_subagent`` grant are two halves of one
            # decision: the allow-list says *which* sub-agents, the tool grant is
            # what expands into the per-sub-agent tools. Either alone is silently
            # inert, so reject the mismatch here rather than let an agent ship
            # with an allow-list it has no way to act on.
            if bool(agent.subagents) != (_RUN_SUBAGENT_TOOL in agent.tools):
                problems.add(
                    agent.name,
                    f"a 'subagents:' allow-list and the '{_RUN_SUBAGENT_TOOL}' tool grant "
                    f"must be declared together (has allow-list: {bool(agent.subagents)}, "
                    f"has tool: {_RUN_SUBAGENT_TOOL in agent.tools})",
                    agent.source_path,
                )
            if agent.critic:
                paired = self.__agents.get(agent.critic)
                if paired is None:
                    problems.add(
                        agent.name,
                        f"critic {agent.critic!r} is not loaded — no agent by that "
                        f"name exists, or it failed to load (see its own entry)",
                        agent.source_path,
                    )
                elif not paired.is_critic:
                    problems.add(
                        agent.name,
                        f"critic {agent.critic!r} does not declare 'role: critic' in its "
                        f"own frontmatter",
                        agent.source_path,
                    )
            # An invocable sub-agent's ``## Purpose`` is its generated tool's
            # description, so a missing one would ship a tool the caller cannot
            # route to. Critics are exempt (the engine spawns them inside their
            # author's loop, so they get no tool), as is any agent no caller
            # lists — the engine-driven ones describe themselves to nobody.
            if agent.name in invocable and not agent.is_critic and not agent.purpose:
                problems.add(
                    agent.name,
                    f"no '## Purpose' section — it is the description of this "
                    f"sub-agent's run_subagent_{agent.name} tool",
                    agent.source_path,
                )
            for sub in agent.subagent_order:
                if sub not in self.__agents:
                    problems.add(
                        agent.name,
                        f"subagents entry {sub!r} is not loaded — no agent by that name "
                        f"exists, or it failed to load (see its own entry)",
                        agent.source_path,
                    )

    def __load_prompts(self, paths: list[Path], problems: _Problems) -> list[SubAgent]:
        """Parse each packaged prompt, recording rather than raising on failure.

        Args:
            paths: The ``agent_*.md`` / ``subagent_*.md`` files to parse.
            problems: Accumulator for files too malformed to become a
                :class:`SubAgent` at all. Recorded and skipped rather than
                raised, so the agents that *are* readable still get checked and
                reported in the same run.

        Returns:
            list[SubAgent]: Every prompt that parsed, in the given order.
        """
        loaded: list[SubAgent] = []
        for path in paths:
            try:
                loaded.append(load_agent(path))
            except AgentLoadError as exc:
                problems.add(path.stem, str(exc).replace(f"{path}: ", ""), path)
        return loaded

    def __demote_user_agents(self, problems: _Problems) -> list[BrokenAgent]:
        """Turn every user-attributed problem into a row and drop that agent.

        This is the whole of "packaged agents fail fast, user agents fail
        visibly". A problem recorded against a user agent removes it from the
        registry and becomes a :class:`BrokenAgent`; a problem recorded against
        a built-in one is left in *problems* for the caller to raise.

        Demotion **cascades**, because dropping one agent can invalidate
        another that named it (a user top-level agent listing a user sub-agent
        that just failed). The caller therefore runs this after each validation
        pass rather than once at the end, and each pass re-checks the survivors.

        Args:
            problems: The accumulator, drained of every user-attributed entry.

        Returns:
            list[BrokenAgent]: One row per demoted agent.
        """
        rows: list[BrokenAgent] = []
        for name, messages, path in problems.take(self.__user_names):
            agent = self.__agents.pop(name, None)
            self.__specs.pop(name, None)
            rows.append(
                BrokenAgent(
                    name=name,
                    path=path if path is not None else (agent.source_path if agent else Path(name)),
                    error="; ".join(messages),
                    is_top_level=agent.is_top_level if agent is not None else True,
                )
            )
        return rows

    def __build_top_agents(
        self, config_dir: Path, user_configs: tuple[TopAgent, ...], problems: _Problems
    ) -> None:
        """Load the ``<name>.json`` configs and index the selectable agents.

        Runs last in construction, once every agent is loaded, so it can check
        **both** directions of the pairing: a top-level agent with no config
        could not be selected by anything, and a config naming no agent would
        silently never apply. Both halves come from *this registry's own*
        directory, which is what makes the symmetric check a true statement
        rather than a guess about what happens to be packaged — a registry over
        a directory of sub-agents has neither half and passes.

        Args:
            config_dir: The agents directory — each config sits beside the
                ``agent_<name>.md`` prompt it describes.
            problems: Accumulator; every failure is recorded against the agent
                (or config stem) at fault rather than raised here.
        """
        try:
            configs = {cfg.name: cfg for cfg in load_top_agents(config_dir)}
            # User configs arrive already parsed, from the fail-soft scan — one
            # per bundle rather than one directory-glob, because each lives
            # beside its own prompt. They join the same dict, so every check
            # below (both directions of the pairing, the one-default rule, the
            # namespace collision) sees the union and needs no second copy.
            configs.update({cfg.name: cfg for cfg in user_configs})
        except TopAgentLoadError as exc:
            # One unreadable config file. Nothing downstream can be trusted to
            # describe the set, so record it and leave the table empty.
            problems.add(_TOP_AGENT_SET_KEY, str(exc))
            self.__top_agents: tuple[TopAgent, ...] = ()
            self.__top_agent_by_value = {}
            self.__declared_default = ""
            return

        loaded = {name for name, agent in self.__agents.items() if agent.is_top_level}
        for name in sorted(loaded - configs.keys()):
            problems.add(
                name,
                f"no {name}.json — a top-level agent declares how it is selected "
                f"(label, description, rank) in a config beside its prompt",
                self.__agents[name].source_path,
            )
        for name in sorted(configs.keys() - loaded):
            problems.add(
                name,
                f"{name}.json has no agent_{name}.md in the registry",
            )
        # A top-level agent talks to a human in prose and is never called with
        # arguments, so a typed I/O contract on one is a category error rather
        # than surplus: something declared an interface nothing will ever use.
        for name in sorted(loaded & self.__specs.keys()):
            problems.add(
                name,
                f"is a top-level agent but also has specs/{name}.json — a top-level "
                f"agent has no typed input/output contract; it talks to a human in prose",
                self.__agents[name].source_path,
            )

        agents: list[TopAgent] = []
        by_value: dict[str, str] = {}
        for name in sorted(loaded & configs.keys()):
            cfg = configs[name]
            # ``label`` names the *choice* in a picker; ``display_name`` names
            # the agent as it works. They are allowed to differ, so the config
            # wins where it speaks and falls back where it does not.
            agents.append(replace(cfg, label=cfg.label or self.__agents[name].display_name))
        for top in agents:
            # One namespace, one kind of value: an agent's name *is* the value
            # that selects it. The legacy workflow-mode aliases are gone with
            # the ``kodo_`` rename, so a collision here can only mean two roots
            # claiming one name — which the reserved-prefix rule already
            # prevents, and which is recorded rather than raised so the user
            # root can be demoted instead of the packaged one.
            if top.name in by_value:
                problems.add(
                    top.name,
                    f"selection value {top.name!r} is already claimed by {by_value[top.name]!r}",
                )
                continue
            by_value[top.name] = top.name
        for top in agents:
            if not top.interactive and top.name in self.__user_names:
                problems.add(
                    top.name,
                    'declares "interactive": false — only a built-in agent can be started '
                    "through agent.run",
                )
            if top.default and top.name in self.__user_names:
                problems.add(
                    top.name,
                    'declares "default": true — which agent a new session starts on is '
                    "Kōdo's to declare and the user's to override in settings "
                    "(default_agent), not an installed agent's to claim",
                )
        defaults = [top.name for top in agents if top.default and top.name not in self.__user_names]
        # A registry with no top-level agents at all (a fixture of sub-agents
        # only) is legitimate and simply has no default to declare.
        if agents and len(defaults) != 1:
            problems.add(
                _TOP_AGENT_SET_KEY,
                f'exactly one top-level agent must declare "default": true; found {defaults}',
            )

        self.__top_agents = tuple(sorted(agents, key=lambda a: (a.rank, a.name)))
        self.__top_agent_by_value = by_value
        self.__declared_default = defaults[0] if defaults else ""

    def __drop_demoted_top_agents(self) -> None:
        """Remove top-level agents the last demotion took out of the agent table.

        A user agent demoted by the top-agent pass itself (a claimed default, a
        non-interactive config) is already gone from the agent table, but
        :meth:`__build_top_agents` indexed it first — left there, ``agent.set``
        would still select an agent that no longer loads.
        """
        self.__top_agents = tuple(top for top in self.__top_agents if top.name in self.__agents)
        self.__top_agent_by_value = {
            value: name
            for value, name in self.__top_agent_by_value.items()
            if name in self.__agents
        }

    @property
    def broken_agents(self) -> tuple[BrokenAgent, ...]:
        """Every user-installed agent that failed to load, and why.

        Top-level agents first, then sub-agents, each group name-sorted. Always
        empty for a registry built with no user root, and for one whose user
        agents all loaded.
        """
        return self.__broken

    @property
    def user_dir(self) -> Path | None:
        """The user agents root this registry scans, or ``None`` when it has none.

        ``None`` only for a registry built over synthetic agents with no user
        root (every test fixture that passes none); production registries scan
        ``~/.kodo/agents``. What :class:`~kodo.agents.AgentWorkshop` writes into.
        """
        return self.__user_dir

    @property
    def user_agent_names(self) -> frozenset[str]:
        """The names of the user-installed agents that loaded successfully.

        What separates the two regimes for every caller that needs to know
        which root an agent came from — the installer deciding what it may
        overwrite, a UI deciding whether to offer a Delete button.
        """
        return frozenset(self.__user_names & self.__agents.keys())

    def user_agents(self) -> tuple[SubAgent, ...]:
        """Every user-installed agent that loaded, as parsed (not rendered).

        The healthy half of what is installed under the user root —
        :attr:`broken_agents` is the other half. Together they are what a
        listing shows: an entry the store parsed but this registry demoted for a
        cross-agent reason is a broken row here, never a healthy one.

        Returns:
            tuple[SubAgent, ...]: Top-level agents first, then sub-agents, each
            group name-sorted.
        """
        return tuple(
            sorted(
                (self.__agents[name] for name in self.user_agent_names),
                key=lambda a: (not a.is_top_level, a.name),
            )
        )

    def reload(self) -> tuple[BrokenAgent, ...]:
        """Rebuild the registry from disk, swapping only if the rebuild succeeds.

        The registry is a process singleton shared by every session on the
        machine, and its validation is cross-agent — so unlike
        :class:`kodo.skills.SkillStore` it cannot simply re-scan per lookup.
        This is the explicit alternative: build a **whole second registry** over
        the same roots, and adopt its state only once it has validated. A
        rebuild that raises leaves the working set exactly as it was.

        No locking is needed. :meth:`get` returns frozen dataclasses, so a
        session mid-turn finishes on the definition it already holds and picks
        up the new one on its next turn — which is the correct semantics, not a
        compromise.

        Returns:
            tuple[BrokenAgent, ...]: The broken rows of the *new* state.

        Raises:
            AgentLoadError: The rebuild failed on a **packaged** agent. The
                registry is unchanged and still usable.
        """
        fresh = AgentRegistry(
            self.__agents_dir,
            skills_dir=self.__skills_dir,
            preferred_default=self.__preferred_default,
            user_dir=self.__user_dir,
        )
        # Field-by-field rather than ``__dict__`` because ``__slots__`` means
        # there is no ``__dict__`` to copy, and naming them keeps the swap
        # auditable: everything derived from disk moves, the injected
        # collaborators (the skills store, the preference callable, the roots)
        # are already identical by construction.
        self.__agents = fresh.__agents
        self.__specs = fresh.__specs
        self.__shared = fresh.__shared
        self.__broken = fresh.__broken
        self.__user_names = fresh.__user_names
        self.__top_agents = fresh.__top_agents
        self.__top_agent_by_value = fresh.__top_agent_by_value
        self.__declared_default = fresh.__declared_default
        return self.__broken

    def top_agents(self) -> tuple[TopAgent, ...]:
        """Every top-level agent, in picker order (``rank``, then name).

        Includes agents with ``selectable=False`` — this is the whole registered
        set, and filtering for a particular audience is the caller's business.

        Returns:
            tuple[TopAgent, ...]: The registered top-level agents.
        """
        return self.__top_agents

    def resolve_top_agent(self, value: str) -> str:
        """Resolve a selection *value* to a top-level agent name.

        An unrecognized value resolves to :meth:`default_top_agent` rather
        than raising, for the paths where a fallback is the right answer: a new
        session, a stale ``default_agent`` setting, a client that sent a name
        this build does not have. **Resuming** an existing session is not one of
        those paths — a session whose stored agent has been uninstalled must say
        so rather than silently continue as a different agent — so that path
        asks :meth:`knows_top_agent` first.

        Args:
            value: An agent name, or anything else.

        Returns:
            str: The resolved agent name — always one that exists.
        """
        return self.__top_agent_by_value.get(value, self.default_top_agent())

    def is_interactive(self, name: str) -> bool:
        """Whether a session on top-level agent *name* takes the user's input.

        Args:
            name: A top-level agent name.

        Returns:
            bool: The agent's :attr:`~kodo.agents.TopAgent.interactive`;
            ``True`` for a name no registered agent has, so an unknown or
            uninstalled agent never locks a session.
        """
        return next((top.interactive for top in self.__top_agents if top.name == name), True)

    def knows_top_agent(self, value: str) -> bool:
        """Whether *value* names a registered top-level agent.

        The question :meth:`resolve_top_agent` deliberately cannot answer,
        because it always returns a usable name. A caller that must distinguish
        "the user picked something we do not have" from "the user picked the
        default" — resume, above all — asks this first.

        Args:
            value: An agent name, or anything else.

        Returns:
            bool: ``True`` when the value selects a registered agent.
        """
        return value in self.__top_agent_by_value

    def default_top_agent(self) -> str:
        """The agent to use when nobody has validly said which.

        One answer for three questions that have no reason to differ: which
        agent a brand-new session starts on, what ``hello.ack`` publishes as
        ``default_agent`` for the client to adopt, and where an unrecognized
        selection lands.

        Resolved highest-priority first:

        1. The **user's** preference, if the injected ``preferred_default``
           names a registered *selectable* agent (a non-selectable one is
           not — a session must not start on an agent with no interactive
           prompt).
        2. The **shipped** default — the one config declaring ``default: true``.

        A preference naming an agent that is unknown, non-selectable or since
        deleted falls through to (2) rather than erroring: a stale settings file
        must not stop a session from starting.

        Empty only for a registry that loaded no top-level agents at all, which
        in practice means a test fixture of sub-agents.
        """
        preferred = self.__preferred_default() if self.__preferred_default is not None else ""
        name = self.__top_agent_by_value.get(preferred, "") if preferred else ""
        if name and any(top.name == name and top.selectable for top in self.__top_agents):
            return name
        return self.__declared_default

    def __validate_artifact_roles(self, problems: _Problems) -> None:
        """Check every spec's ``produces``/``consumes`` once the set is known.

        Attributed per sub-agent (``problems``), like every other check here,
        so a spec catalog with several bad declarations reports all of them.

        Fail-fast at construction, like every other cross-agent check here: a
        role that no agent produces resolves to nothing at run time, and an
        agent handed nothing is an agent left to guess — which is the exact
        failure this declaration exists to remove (doc/FINDINGS.md). A typo
        should stop the server, not one sub-agent, four stages later.

        ``SCOPE_UNDER_REVIEW`` is exempt from the "somebody produces it" rule
        for a reason worth stating: it names the work product the round is
        already reviewing, which the engine supplies from the round itself and
        never looks up.

        The **role vocabulary** is closed for a built-in spec and open for a
        user one. A built-in naming a role outside :data:`ALL_ROLES` is a typo
        in the repo, and the closed check is what catches it; a user pipeline
        legitimately has documents Kōdo has no word for, so a user spec may
        coin ``threat_model`` and be judged only by the rule that actually
        matters — that something produces what something else consumes, which
        is checked over the union of both roots.
        """
        produced: set[str] = set()
        for spec in self.__specs.values():
            for role, field_name in spec.produces.items():
                if role not in ALL_ROLES and spec.name not in self.__user_names:
                    problems.add(
                        spec.name,
                        f"produces unknown artifact role {role!r}; "
                        f"known roles: {sorted(ALL_ROLES)}",
                    )
                if field_name != PRODUCES_REMAINDER and field_name not in _output_fields(spec):
                    problems.add(
                        spec.name,
                        f"maps role {role!r} to output field {field_name!r}, "
                        f"which its output_schema does not declare",
                    )
                produced.add(role)

        for spec in self.__specs.values():
            for need in spec.consumes:
                if need.role not in ALL_ROLES and spec.name not in self.__user_names:
                    problems.add(
                        spec.name,
                        f"consumes unknown artifact role {need.role!r}; "
                        f"known roles: {sorted(ALL_ROLES)}",
                    )
                if need.scope not in ALL_SCOPES:
                    problems.add(
                        spec.name,
                        f"consumes role {need.role!r} with unknown scope "
                        f"{need.scope!r}; known scopes: {sorted(ALL_SCOPES)}",
                    )
                if need.scope != SCOPE_UNDER_REVIEW and need.role not in produced:
                    problems.add(
                        spec.name,
                        f"consumes artifact role {need.role!r}, "
                        "which no sub-agent declares that it produces",
                    )

    @staticmethod
    def __validate_tools(agent: SubAgent) -> list[str]:
        """Fail fast when an agent's frontmatter names an unknown or reserved tool.

        Run at load time (not first render) so a typo in ``tools:`` surfaces when
        the registry is built rather than mid-session.
        """
        problems: list[str] = []
        for name in sorted(agent.tools):
            spec = _SPECS_BY_NAME.get(name)
            if spec is None:
                problems.append(f"tool {name!r} has no ToolSpec in kodo.toolspecs")
            elif spec.restricted_to and agent.name not in spec.restricted_to:
                problems.append(
                    f"tool {name!r} is reserved for {', '.join(sorted(spec.restricted_to))} — "
                    f"remove it from tools:"
                )
        return problems

    def __validate_shared(self, agent: SubAgent, *, required: bool = True) -> list[str]:
        """Check *agent*'s ``{SHARED:…}`` inclusions at construction time.

        Args:
            agent: The loaded prompt to check.
            required: Whether :data:`_REQUIRED_SHARED` is enforced. ``True`` for
                a **built-in** agent, where a forgotten token would ship a Kōdo
                agent with no injection resistance. ``False`` for a
                **user-installed** one, which may include the blocks and inherit
                Kōdo's prose or write its own — the author's call, not the
                registry's. Every other rule here applies to both: an unknown
                block name, a file-modifying tool without the editing
                discipline, and the findings pairing are mistakes in either
                root.

        Nothing is auto-appended to a prompt any more — inclusion is the agent's
        own declaration — so these checks are the only thing standing
        between a forgotten token and an agent running with no injection
        resistance. ``test_agents.py`` re-runs the same rules over every agent
        file so the failure normally lands at build time; this is the last-resort
        copy for anything that reaches a running server.

        Raises:
            AgentLoadError: an unknown block name, a missing required block, a
                file-modifying tool without the editing discipline, a
                ``get_findings`` grant without exactly one half of the findings
                protocol (or either half without the grant), or a task-input note
                in an agent that is never seeded with one.
        """
        problems: list[str] = []
        included = {m.group(1) for m in _SHARED_TOKEN_RE.finditer(agent.system_prompt)}

        unknown = sorted(included - self.__shared.keys())
        if unknown:
            problems.append(
                f"unknown shared block(s) {unknown} — expected a "
                f"{SHARED_FILE_PREFIX}<name>.md for each; known: {sorted(self.__shared)}"
            )

        missing = [name for name in _REQUIRED_SHARED if name not in included] if required else []
        if missing:
            problems.append(
                f"every agent prompt must include {', '.join(shared_token(n) for n in missing)}"
            )

        # The invariant that keeps ``ToolSpec.modifies_files`` honest: an agent
        # that can change files on disk states the discipline for doing so.
        if agent.tools & _FILE_MODIFYING_TOOLS and _EDITING_SHARED not in included:
            granted = sorted(agent.tools & _FILE_MODIFYING_TOOLS)
            problems.append(
                f"grants file-modifying tool(s) {granted}, so its "
                f"prompt must include {shared_token(_EDITING_SHARED)}"
            )

        # The same pairing rule for the findings protocol: exactly one half of
        # it, iff the agent can actually read the backlog.
        findings_blocks = sorted(included.intersection(_FINDINGS_SHARED))
        if _GET_FINDINGS_TOOL in agent.tools and len(findings_blocks) != 1:
            problems.append(
                f"grants {_GET_FINDINGS_TOOL}, so its prompt must "
                f"include exactly one of "
                f"{', '.join(shared_token(n) for n in _FINDINGS_SHARED)} — found "
                f"{findings_blocks or 'none'}"
            )
        if findings_blocks and _GET_FINDINGS_TOOL not in agent.tools:
            problems.append(
                f"includes {shared_token(findings_blocks[0])} but does "
                f"not grant {_GET_FINDINGS_TOOL}, which that block tells it to call"
            )

        # Guard the direction that is always a bug: an agent with no
        # SubAgentSpec is never seeded from a structured ``task_input``, so the
        # note would promise it a first message that never arrives.
        #
        # The other direction is a legitimate choice, not an omission, which is
        # why ``task_input`` is not in ``_REQUIRED_SHARED``. A schema-bearing
        # agent the engine seeds some *other* way must not carry it either —
        # ``compactor`` is handed a bare "Conversation transcript to compact: …"
        # user message by ``_generate_compaction_summary``, never a rendered
        # ``# Task`` + ``## Input Parameters`` turn — and it documents its real
        # input itself. Requiring it everywhere would force that agent to state
        # something false about its own input.
        if _TASK_INPUT_SHARED in included and agent.name not in self.__specs:
            problems.append(
                f"{shared_token(_TASK_INPUT_SHARED)} is only valid "
                f"in an agent that declares a SubAgentSpec — this one has none, so it "
                f"is never seeded from a structured task_input"
            )
        return problems

    @staticmethod
    def __validate_skills(agent: SubAgent) -> list[str]:
        """Bind the ``use_skill`` grant and the ``{SKILLS}`` catalog together.

        Skills reach an agent through two halves that are useless apart: the
        catalog tells the model which skills exist, the tool loads one. Either
        half alone is a silent misconfiguration — a grant with no catalog gives
        the model a tool it can only call with a guessed name, and a catalog
        with no grant advertises skills the agent has no way to open — and
        neither would fail visibly at runtime, so both are load-time errors
        here. Checking it in the registry (rather than only in
        ``test_agents.py``) is what makes the tool grant a *sufficient*
        declaration for an agent author: declare it, and forgetting the token
        is caught for you.

        Raises:
            AgentLoadError: the agent declares one half without the other.
        """
        problems: list[str] = []
        has_token = SKILLS_TOKEN in agent.system_prompt
        has_tool = _USE_SKILL_TOOL in agent.tools
        if has_tool and not has_token:
            problems.append(
                f"grants {_USE_SKILL_TOOL!r}, so its prompt must "
                f"include {SKILLS_TOKEN} where the installed-skills catalog should go"
            )
        if has_token and not has_tool:
            problems.append(
                f"includes {SKILLS_TOKEN} without granting "
                f"{_USE_SKILL_TOOL!r} — the agent would be shown skills it cannot load"
            )
        return problems

    def __validate_phases(self, agent: SubAgent) -> list[str]:
        """Check *agent*'s ``{PHASE:…}`` blocks at construction time.

        Two rules. The tokens must be well formed
        (:func:`_validate_phase_tokens`), and they are only meaningful in an
        agent the engine spawns *with* a phase — i.e. a schema-bearing one. An
        top-level agent or an inline agent carrying a ``{PHASE:revision}`` block
        would render it never, and nothing at run time would say so; that is the
        same class of dead-prose bug the ``{SHARED:task_input}`` guard catches,
        and it gets the same treatment.

        A phase block reaching an agent through a ``shared_*.md`` file is not
        covered here (this runs on the raw body, before substitution). No shared
        block uses one today; one that does should be included only by phased
        agents.

        Raises:
            AgentLoadError: A malformed token, or a phase block in an agent with
                no :class:`SubAgentSpec`.
        """
        problems: list[str] = []
        try:
            _validate_phase_tokens(agent.system_prompt, agent.source_path)
        except AgentLoadError as exc:
            problems.append(str(exc).replace(f"{agent.source_path}: ", ""))
        if _PHASE_OPEN_RE.search(agent.system_prompt) and agent.name not in self.__specs:
            problems.append(
                "phase blocks are only valid in an agent that "
                "declares a SubAgentSpec — this one has none, so the engine never "
                "spawns it in a phase and the block would render nowhere"
            )
        return problems

    def __validate_user_review(self, agent: SubAgent) -> list[str]:
        """Check a ``user_review: true`` agent has something to gate.

        The gate signs off a **work product** — every file one review loop wrote
        — so it only means anything for an agent that produces artifacts, which
        in this codebase is exactly an agent whose :class:`SubAgentSpec`
        declares a non-empty ``produces``. Declared on anything else the flag
        would simply never fire, silently.

        Raises:
            AgentLoadError: The agent declares ``user_review`` but produces no
                artifact role.
        """
        problems: list[str] = []
        if not agent.user_review:
            return problems
        spec = self.__specs.get(agent.name)
        if spec is None or not spec.produces:
            problems.append(
                "declares 'user_review: true' but produces no "
                "artifact role, so there would be no work product for the user to "
                "sign off on"
            )
        return problems

    def __validate_planner(self, agent: SubAgent) -> list[str]:
        """Check a ``planner: true`` agent returns something the engine can read.

        The plan contract (doc/PLANNING.md §2): a planner's ``output_schema``
        must declare both fields the engine initializes a plan from — ``tasks``
        (the ordered list) and ``codebase_context`` (the development context
        carried alongside it) — **and declare them with the right types**.

        Both halves matter, and the second is not pedantry. ``normalize_output``
        checks that a result's required fields are *present*, never that they
        hold the declared type, so a planner whose schema says ``tasks`` is a
        string (or an array of strings) passes compliance, reaches
        ``normalize_tasks``, has every element dropped, and creates **no plan** —
        while the agent holds a result that looks like it worked. Catching the
        bad declaration at load time is the only place that failure is cheap.

        Checked here rather than trusted because the two halves live in different
        files: the flag is frontmatter, the schema is a
        :class:`SubAgentSpec`, and nothing otherwise keeps them in step.

        Raises:
            AgentLoadError: The agent declares ``planner`` but has no spec, omits
                either required field, or declares one with a type the engine
                cannot read a plan out of.
        """
        problems: list[str] = []
        if not agent.planner:
            return problems
        spec = self.__specs.get(agent.name)
        if spec is None:
            problems.append(
                "declares 'planner: true' but has no SubAgentSpec, "
                "so it has no output schema for the engine to read a plan out of"
            )
            # Nothing below can be checked without a schema to check it against.
            return problems
        properties = spec.output_schema.get("properties")
        props: dict[str, object] = properties if isinstance(properties, dict) else {}
        missing = sorted(PLAN_OUTPUT_FIELDS - set(props))
        if missing:
            problems.append(
                f"declares 'planner: true' but its output_schema "
                f"does not declare {missing} — a planner's result must carry "
                f"{sorted(PLAN_OUTPUT_FIELDS)} for the engine to initialize a plan from "
                f"(doc/PLANNING.md)"
            )
            # The per-field type checks below index these fields directly, so
            # there is nothing left to say once one of them is absent.
            return problems

        def _fail(detail: str) -> None:
            problems.append(
                f"declares 'planner: true' but {detail}. The engine "
                f"reads a plan out of these fields, and a mis-typed declaration fails "
                f"silently at run time — no plan is created (doc/PLANNING.md §2)"
            )

        context = props[PLAN_CONTEXT_FIELD]
        if not isinstance(context, dict) or context.get("type") != "string":
            _fail(f"its {PLAN_CONTEXT_FIELD!r} is not declared as a string")

        tasks = props[PLAN_TASKS_FIELD]
        if not isinstance(tasks, dict) or tasks.get("type") != "array":
            _fail(f"its {PLAN_TASKS_FIELD!r} is not declared as an array")
            return problems  # keeps the type narrowing below honest
        items = tasks.get("items")
        if not isinstance(items, dict) or items.get("type") != "object":
            _fail(f"its {PLAN_TASKS_FIELD!r} items are not declared as objects")
            return problems
        item_props = items.get("properties")
        if not isinstance(item_props, dict) or PLAN_TASK_TITLE_FIELD not in item_props:
            _fail(
                f"its {PLAN_TASKS_FIELD!r} items do not declare a "
                f"{PLAN_TASK_TITLE_FIELD!r} property — a task with no title is not a task "
                f"the user could read, so the engine drops it"
            )
        return problems

    def __finalize(self, agent: SubAgent, autonomous: bool, phase: str = PHASE_INITIAL) -> SubAgent:
        """Render *agent* for the requested mode and round phase.

        Filters autonomous-disabled tools out of the effective tool set and
        expands every ``{SHARED:<name>}`` token in the body. One pass suffices:
        shared files are rejected at construction if they contain tokens of
        their own, and every name is known to resolve (also checked there), so
        the substitution here cannot fail.

        Phase blocks are resolved **last**, after both substitutions, so a
        ``{PHASE:…}`` block that arrived through a shared file or the skills
        catalog is stripped on the same rules as one written inline.
        """
        spec = self.__specs.get(agent.name)
        effective_tools = agent.tools
        # Schema-bearing sub-agents are auto-granted the terminal return tool so
        # they can return their result against their declared output schema.
        if spec is not None:
            effective_tools = effective_tools | {_RETURN_RESULT_TOOL}
        if autonomous and _AUTONOMOUS_DISABLED:
            effective_tools = frozenset(t for t in effective_tools if t not in _AUTONOMOUS_DISABLED)
        system_prompt = _SHARED_TOKEN_RE.sub(
            lambda m: self.__shared[m.group(1)], agent.system_prompt
        )
        # Guarded on the token so the ~30 agents without skills never pay for a
        # directory scan. The ones that do pay it once per turn, which is the
        # point: the catalog reflects what is installed *now*, not what was
        # installed when the server booted.
        if SKILLS_TOKEN in system_prompt:
            system_prompt = system_prompt.replace(
                SKILLS_TOKEN, render_catalog(self.__skills.usable())
            )
        return replace(
            agent, tools=effective_tools, system_prompt=render_phase(system_prompt, phase)
        )

    def __insert_context(self, prompt: str, blocks: tuple[str, ...], phase: str) -> str:
        """Put *blocks* into a finished prompt, before the closing security block.

        The security block stays last, so it keeps the highest precedence over
        text the user or a repository wrote. A prompt that does not end with it
        (a user-installed agent need not include it) gets the blocks at the end.

        This runs after every substitution, so braces in the blocks are plain
        text.
        """
        security = render_phase(self.__shared.get(_SECURITY_SHARED, ""), phase)
        body = prompt.rstrip()
        if not security or not body.endswith(security):
            return "\n\n".join([body, *blocks])
        return "\n\n".join([body[: -len(security)].rstrip(), *blocks, security])

    def get(
        self,
        name: str,
        autonomous: bool = False,
        phase: str = PHASE_INITIAL,
        *,
        context_blocks: tuple[str, ...] = (),
    ) -> SubAgent:
        """Return the subagent for ``name``, rendered for the requested mode.

        Args:
            name: Subagent name (e.g. ``'narrative_author'``).
            autonomous: When ``True``, tools whose ``ToolSpec.autonomous_mode``
                is ``unavailable`` are excluded from the agent's tool set.
            phase: Which ``{PHASE:…}`` blocks to keep — :data:`PHASE_INITIAL`
                (writing from its inputs) or :data:`PHASE_REVISION` (resolving
                findings against files it already wrote). Defaults to
                ``initial`` because that is the *fuller* instruction set: a
                caller that forgets to pass a phase degrades to "say
                everything", never to "say nothing". An agent with no phase
                blocks renders identically either way.
            context_blocks: Finished Markdown to add to the prompt, in order:
                immediately before the shared security block when the prompt
                ends with it, else at the end. Empty strings are skipped, and
                with nothing to add the prompt is unchanged.

        Returns:
            SubAgent: The matching subagent definition.

        Raises:
            AgentLoadError: No agent file found for this name.
        """
        if name not in self.__agents:
            raise AgentLoadError(
                f"No agent file for {name!r}. Expected: subagents/subagent_{name}.md "
                f"or subagents/agent_{name}.md"
            )
        agent = self.__finalize(self.__agents[name], autonomous, phase)
        blocks = tuple(block for block in context_blocks if block)
        if not blocks:
            return agent
        return replace(
            agent, system_prompt=self.__insert_context(agent.system_prompt, blocks, phase)
        )

    def allowed_subagents(self, name: str) -> frozenset[str]:
        """Return the set of sub-agent names *name* is permitted to spawn.

        Read straight from the agent's frontmatter ``subagents:`` allow-list (no
        prompt rendering). Empty when the agent declares none — the default, so
        no agent can spawn sub-agents unless it explicitly opts in. The engine
        consults this to gate every ``run_subagent`` /
        ``run_author_critic_iteration`` call, for *whichever* agent makes it.

        Raises:
            AgentLoadError: No agent file found for this name.
        """
        if name not in self.__agents:
            raise AgentLoadError(
                f"No agent file for {name!r}. Expected: subagents/subagent_{name}.md "
                f"or subagents/agent_{name}.md"
            )
        return self.__agents[name].subagents

    def declared_tools(self, name: str) -> frozenset[str]:
        """Return the tools the file of agent *name* grants, without rendering its prompt.

        Raises:
            AgentLoadError: No agent file found for this name.
        """
        if name not in self.__agents:
            raise AgentLoadError(f"No agent file for {name!r}.")
        return self.__agents[name].tools

    def run_subagent_specs(self, caller: str) -> list[ToolSpec]:
        """Build the ``run_subagent_<name>`` tools *caller* may invoke.

        One tool per entry in *caller*'s ``subagents:`` allow-list that is both
        **invocable** (not a ``role: critic`` — those are spawned by the engine
        inside their author's loop) and **schema-bearing** (has a
        :class:`SubAgentSpec`). Each declares that sub-agent's own
        ``input_schema`` inline, so the caller sees a concrete, typed task shape
        per sub-agent instead of one opaque ``task_input`` object it has to
        reconstruct from prose.

        The **description is the callee's own ``## Purpose`` body**, which is
        why that section is caller-agnostic and third-person: it is written for
        whoever is deciding whether to delegate. It is the only description
        there is — the roster that used to carry a second copy is gone, and
        :class:`SubAgentSpec` no longer has a ``description`` field.
        :func:`~kodo.toolspecs.build_run_subagent_spec` appends the two facts
        the roster's table columns used to carry: whether the sub-agent is a
        pipeline stage or an on-demand specialist (``standalone:``) and, for an
        author, the review-loop contract (``critic:``).

        A sub-agent that declares a ``critic:`` **or** ``user_review: true``
        gets the *loop* contract: its tool takes an optional ``max_rounds`` and
        its declared output is the agent's own output schema plus a ``review``
        block (see :func:`_review_output_schema`), because one call runs the
        whole loop — author→critic rounds, author→user-gate rounds, or both.

        Returns them in allow-list order; an empty list when *caller* declares
        no sub-agents (the default for every agent that isn't a top-level agent).

        Raises:
            AgentLoadError: No agent file for *caller*, or an allow-list entry
                has no agent file of its own.
        """
        if caller not in self.__agents:
            raise AgentLoadError(
                f"No agent file for {caller!r}. Expected: subagents/subagent_{caller}.md "
                f"or subagents/agent_{caller}.md"
            )
        specs: list[ToolSpec] = []
        for name in self.__agents[caller].subagent_order:
            agent = self.__agents.get(name)
            if agent is None:
                raise AgentLoadError(
                    f"{self.__agents[caller].source_path}: subagents entry {name!r} has "
                    f"no subagent_{name}.md in the registry"
                )
            spec = self.__specs.get(name)
            if spec is None or agent.is_critic:
                continue
            specs.append(
                build_run_subagent_spec(
                    subagent_name=name,
                    display_name=agent.display_name,
                    description=agent.purpose,
                    input_schema=spec.input_schema,
                    # Both reviewed shapes report through the same `review`
                    # block: an author gated only by the user still runs a
                    # bounded loop (produce → gate → revise), so its caller
                    # needs the same outcome/rounds/outstanding answer.
                    output_schema=(
                        _review_output_schema(spec.output_schema, agent.critic)
                        if agent.critic or agent.user_review
                        else spec.output_schema
                    ),
                    critic_name=agent.critic,
                    user_review=agent.user_review,
                    standalone=agent.standalone,
                    # Only an agent with declared needs has resolution behind
                    # it; one without keeps its caller-supplied `input_paths`,
                    # which is exactly what `_resolve_input_paths` leaves
                    # untouched for it.
                    engine_resolves_inputs=bool(spec.consumes),
                )
            )
        return specs

    def return_result_specs(self, name: str) -> list[ToolSpec]:
        """Build the ``return_result`` tool *name* sees, bound to its output schema.

        A one-element list (so it drops straight into
        :func:`~kodo.tools.tools_for_agent`'s replacement map), or empty for an
        agent with no :class:`SubAgentSpec` — the top-level agents, which never
        return a result to anyone.
        """
        spec = self.__specs.get(name)
        if spec is None:
            return []
        return [build_return_result_spec(spec.output_schema)]

    def spec_for(self, name: str) -> SubAgentSpec | None:
        """Return the :class:`SubAgentSpec` for *name*, or ``None`` if it has none.

        Top-level agents (guide/problem_solver) have no spec; everything else does.
        The engine uses the spec's ``output_schema`` to validate the agent's
        ``return_result`` payload.
        """
        return self.__specs.get(name)

    def agent_names(self) -> frozenset[str]:
        """The names of every loaded agent, built-in and user, without rendering any.

        Returns:
            frozenset[str]: Every name :meth:`get` answers for.
        """
        return frozenset(self.__agents)

    def authors_of(self, critic: str) -> frozenset[str]:
        """The authors whose ``critic:`` names *critic* — the agents it reviews for.

        Args:
            critic: A critic's name.

        Returns:
            frozenset[str]: Every loaded agent paired with it; empty for an
            agent no author names.
        """
        return frozenset(agent.name for agent in self.__agents.values() if agent.critic == critic)

    def all_agents(self) -> list[SubAgent]:
        """Return all loaded subagents (interactive-mode render) in name order."""
        return [
            self.__finalize(agent, False)
            for agent in sorted(self.__agents.values(), key=lambda a: a.name)
        ]
