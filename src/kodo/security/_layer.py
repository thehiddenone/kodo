"""The security layer: judge every tool call — allow it, or ask the user.

A self-sufficient judgement engine over the :mod:`kodo.toolspecs` catalog and
the :mod:`kodo.shellparser` structural parse. It receives one tool call's name
and input plus the session's security facts, and returns a
:class:`SecurityDecision` — ``allow`` (dispatch proceeds) or ``ask`` (the
caller must surface a permission prompt and obey the user's answer). The
layer is fully deterministic and performs no I/O: judgement is heuristic
rules over structure (doc/SECURITY_RULES_PLAN.md), never an LLM.

Three postures, driven by the session's ``command_control`` setting:

- ``permissive`` — threshold only: everything below CRITICAL passes, *except*
  a small curated set of ``run_command`` shapes (today: specific ``git``
  subcommands, doc/SECURITY.md §2a) flagged ``always_enforce`` in the rule
  table — those still ask unless the caller already holds a matching Phase 2
  rule (:func:`._rules.find_enforced_asks`). Autonomous mode's synthetic
  permissive (below) is exempt from this check.
- ``defensive``  — threshold only: everything at or above MODERATE asks.
- ``smart``      — the default. Calls below HIGH pass (their effects are
  workspace-confined by construction). HIGH calls are judged individually by
  a per-tool static policy: ``run_command`` goes through the heuristic rule
  engine (:mod:`._rules` over the :mod:`._defaults` table), ``filesystem`` /
  ``rollback`` / ``toolchain_deps`` have direct structural policies, and a
  HIGH tool without a policy asks (fail closed). CRITICAL always asks.

While Autonomous mode is in effect the layer operates as ``permissive`` —
the server-side twin of the client forcing the Command toggle to Permissive
(there is no user to ask). The one exception is ``evaluate(screening=True)``:
``run_command`` is then judged by the ``smart`` rules, whatever posture is set,
because the caller settles an ``ask`` without the user
(doc/COMMAND_SCREENING.md §8).

``disable_autonomous_mode`` is always allowed regardless of posture: its only
effect is returning control to the user — gating it would be self-defeating.

Likewise, any of the six native file tools called with ``temporary: true`` is
always allowed regardless of posture: the call is confined to the session's
private scratch directory (outside every project root, never mirrored into
the checkpoint/rollback system) rather than the workspace, so there is
nothing for the user to review.
"""

from __future__ import annotations

import logging
import os.path
import re
from dataclasses import dataclass

from kodo.common import ScreeningClass
from kodo.toolspecs import ALL_TOOLS, SecurityImpact, ToolSpec

from ._rules import AskPart, RuleDecision, evaluate_command, find_enforced_asks
from ._store import global_path_rules, global_rules

__all__ = [
    "MODE_DEFENSIVE",
    "MODE_PERMISSIVE",
    "MODE_SMART",
    "SecurityDecision",
    "SecurityLayer",
]

_log = logging.getLogger(__name__)

MODE_PERMISSIVE = "permissive"
MODE_DEFENSIVE = "defensive"
MODE_SMART = "smart"

_SPECS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in ALL_TOOLS}

# Always allowed: its only effect is handing control back to the user.
_ALWAYS_ALLOWED = frozenset({"disable_autonomous_mode"})

# File tools whose `temporary: true` input confines the call to the session's
# private scratch directory (~/.kodo/sessions/<id>/tmp, kodo.project.session_temp_dir)
# instead of the project — never mirrored into the checkpoint/rollback system
# (kodo.runtime._engine._checkpointing skips it outright) and, to match, always
# allowed here regardless of Command Control posture. kodo.tools.Tool.resolve_path
# enforces the actual containment; this layer only reads the flag.
_TEMP_ALLOWED_TOOLS = frozenset(
    {
        "create_file",
        "create_directory",
        "edit_file",
        "filesystem",
        "find_files",
        "find_text_in_files",
    }
)

# A `toolchain_deps` dependency name/version that smells like anything other
# than a plain registry package: URLs, VCS refs, local paths, or option
# injection. Those are the supply-chain-risk shapes worth a user's eyes.
_SUSPICIOUS_DEP_RE = re.compile(r"://|^git\+|^file:|[/\\]|^[.\-]|\s")


@dataclass(frozen=True)
class SecurityDecision:
    """The layer's verdict on one tool call.

    Attributes:
        action: ``"allow"`` (dispatch proceeds) or ``"ask"`` (surface a
            permission prompt; dispatch only on the user's approval).
        reason: One human-readable sentence explaining the verdict — shown in
            the permission prompt when ``action == "ask"``.
        source: What produced the verdict: ``"policy"`` (always-allow /
            unknown tool / per-tool static policy), ``"threshold"``
            (permissive/defensive/smart levels), ``"workspace"`` (static
            outside-workspace finding), ``"static"`` (provably read-only
            fast path), ``"rules"`` (the heuristic rule engine), or
            ``"enforced"`` (a ``permissive``-posture-only match against the
            curated always-ask command set, doc/SECURITY.md §2a).
        rule_offer: For a ``run_command`` ask only, the ``(executable,
            subcommand)`` shape the permission prompt should offer to
            permanently allow (session or global) for the *first* asking
            part, or ``None`` when it isn't offer-eligible
            (doc/SECURITY_RULES_PLAN.md §2.2). Mirrors ``parts[0].rule_offer``.
        parts: For a ``run_command`` ask, every elementary command in the
            pipeline that still needs the user's attention, in command
            order, deduplicated by shape — empty for every other tool and
            for any ``"allow"`` (doc/SECURITY_RULES_PLAN.md §2.6). The
            source of truth for the permission prompt's checkboxes.
        categories: For a ``run_command`` ask from the rules, every danger
            category in the command (``RuleDecision.categories``); empty
            otherwise.
        screening: Which path a ``run_command`` ask takes when commands are
            screened. ``NONE`` for every verdict that did not come from the
            Smart rules: an allow, a Defensive ask, an ``"enforced"`` ask,
            and every other tool.
        named_paths: For a ``run_command`` ask from the Smart rules, the paths
            outside the workspace that are written in the command
            (``RuleDecision.named_paths``).
    """

    action: str
    reason: str
    source: str
    rule_offer: tuple[str, str] | None = None
    parts: tuple[AskPart, ...] = ()
    categories: frozenset[str] = frozenset()
    screening: ScreeningClass = ScreeningClass.NONE
    named_paths: tuple[str, ...] = ()


def _allow(reason: str, source: str) -> SecurityDecision:
    return SecurityDecision(action="allow", reason=reason, source=source)


def _ask(reason: str, source: str) -> SecurityDecision:
    return SecurityDecision(action="ask", reason=reason, source=source)


class SecurityLayer:
    """Judges tool calls per the session's Command Control posture.

    One instance serves a whole engine/session; it is stateless and fully
    synchronous in effect (the async surface is kept for the dispatcher's
    calling convention and Phase 2 rule stores).
    """

    async def evaluate(
        self,
        *,
        tool_name: str,
        tool_input: dict[str, object],
        command_control: str,
        autonomous: bool,
        default_cwd: str,
        roots: tuple[str, ...],
        session_rules: frozenset[tuple[str, str]] = frozenset(),
        session_path_rules: frozenset[tuple[str, str]] = frozenset(),
        screening: bool = False,
    ) -> SecurityDecision:
        """Judge one tool call.

        Args:
            tool_name: The tool being called.
            tool_input: The call's parsed input parameters.
            command_control: The session's posture (``permissive`` /
                ``defensive`` / ``smart``; unknown values fall back to smart).
            autonomous: The prompt's frozen ``effective_autonomous`` — when
                ``True`` the layer operates as permissive (no user to ask).
            default_cwd: The run's default working directory (absolute,
                workspace-confined) — the base for ``run_command`` analysis.
            roots: Absolute workspace root paths.
            session_rules: This session's Phase 2 "always allow" rules
                (``(executable, subcommand)`` shapes) — merged with the
                process-wide global store for ``run_command``'s rule engine.
                Ignored by every other tool.
            session_path_rules: This session's workspace-escape path rules
                (``(executable, resolved_absolute_path)`` shapes,
                doc/SECURITY_RULES_PLAN.md §2.7) — same merge-with-global
                treatment as ``session_rules``. Ignored by every other tool.
            screening: Whether the caller screens commands. With it set,
                *autonomous* leads to the ``smart`` rules for ``run_command``
                instead of ``permissive``. It changes nothing else.

        Returns:
            SecurityDecision: allow or ask, with reason.
        """
        spec = _SPECS_BY_NAME.get(tool_name)
        if spec is None:
            # Unknown to the catalog — the dispatcher rejects it anyway.
            return _allow("Unknown tool; dispatcher will reject it.", "policy")
        if tool_name in _ALWAYS_ALLOWED:
            return _allow("Returns control to the user; never gated.", "policy")
        if tool_name in _TEMP_ALLOWED_TOOLS and bool(tool_input.get("temporary")):
            return _allow(
                "Session-scoped temporary location; never mirrored, always allowed.",
                "policy",
            )

        impact = spec.security_impact
        mode = (
            command_control
            if command_control in (MODE_PERMISSIVE, MODE_DEFENSIVE, MODE_SMART)
            else MODE_SMART
        )
        if autonomous:
            screened = screening and tool_name == "run_command"
            mode = MODE_SMART if screened else MODE_PERMISSIVE

        decision = self.__evaluate_mode(
            mode,
            spec,
            impact,
            tool_input,
            default_cwd,
            roots,
            session_rules,
            session_path_rules,
            autonomous,
        )
        _log.info(
            "security: %s %s (%s, mode=%s, source=%s): %s",
            decision.action.upper(),
            tool_name,
            impact.label,
            mode,
            decision.source,
            decision.reason,
        )
        return decision

    def __evaluate_mode(
        self,
        mode: str,
        spec: ToolSpec,
        impact: SecurityImpact,
        tool_input: dict[str, object],
        default_cwd: str,
        roots: tuple[str, ...],
        session_rules: frozenset[tuple[str, str]],
        session_path_rules: frozenset[tuple[str, str]],
        autonomous: bool,
    ) -> SecurityDecision:
        if mode == MODE_PERMISSIVE:
            if impact >= SecurityImpact.CRITICAL:
                return _ask(f"{spec.external_name} is {impact.label}-impact.", "threshold")
            # Autonomous mode's synthetic permissive is exempt: it exists
            # specifically to guarantee no ask can ever block a run with no
            # user present to answer it (see module docstring). Only a
            # genuine, user-selected permissive posture is checked against
            # the always-enforce set below.
            if not autonomous and spec.name == "run_command":
                enforced = self.__evaluate_always_enforce(
                    tool_input, default_cwd, roots, session_rules
                )
                if enforced is not None:
                    return enforced
            return _allow(f"Permissive: {impact.label} impact passes.", "threshold")

        if mode == MODE_DEFENSIVE:
            if impact >= SecurityImpact.MODERATE:
                return _ask(
                    f"Defensive: {spec.external_name} is {impact.label}-impact "
                    f"(Moderate or above always asks).",
                    "threshold",
                )
            return _allow(f"Defensive: {impact.label} impact passes.", "threshold")

        # SMART.
        if impact >= SecurityImpact.CRITICAL:
            return _ask(f"{spec.external_name} is {impact.label}-impact.", "threshold")
        if impact < SecurityImpact.HIGH:
            return _allow(
                f"Smart: {impact.label} impact, workspace-confined by construction.",
                "threshold",
            )
        if spec.name == "run_command":
            return self.__evaluate_run_command(
                tool_input, default_cwd, roots, session_rules, session_path_rules
            )
        if spec.name == "filesystem":
            return self.__evaluate_filesystem(tool_input)
        if spec.name == "rollback":
            return _allow(
                "Workspace-confined checkpoint rollback; the Guide confirms it "
                "with the user via ask_user first.",
                "policy",
            )
        if spec.name == "toolchain_deps":
            return self.__evaluate_toolchain_deps(tool_input)
        # A HIGH tool without a static policy: fail closed to the user.
        return _ask(
            f"{spec.external_name} is High-impact and has no static security policy.",
            "policy",
        )

    def __evaluate_run_command(
        self,
        tool_input: dict[str, object],
        default_cwd: str,
        roots: tuple[str, ...],
        session_rules: frozenset[tuple[str, str]],
        session_path_rules: frozenset[tuple[str, str]],
    ) -> SecurityDecision:
        """The heuristic rule engine's verdict (doc/SECURITY_RULES_PLAN.md §1),
        including any Phase 2 "always allow" rule the user already granted
        (session-scoped, merged with the process-wide global store — both
        the command-shape and workspace-escape path-shape stores, §2.7)."""
        command = str(tool_input.get("command", ""))
        cwd = self.__effective_cwd(tool_input, default_cwd)
        known_rules = session_rules | global_rules()
        known_path_rules = session_path_rules | global_path_rules()
        verdict: RuleDecision = evaluate_command(
            command,
            cwd=cwd,
            roots=roots,
            known_rules=known_rules,
            known_path_rules=known_path_rules,
        )
        if verdict.action == "allow":
            return _allow(verdict.reason, verdict.source)
        return SecurityDecision(
            action="ask",
            reason=verdict.reason,
            source=verdict.source,
            rule_offer=verdict.rule_offer,
            parts=verdict.parts,
            categories=verdict.categories,
            screening=verdict.screening,
            named_paths=verdict.named_paths,
        )

    def __evaluate_always_enforce(
        self,
        tool_input: dict[str, object],
        default_cwd: str,
        roots: tuple[str, ...],
        session_rules: frozenset[tuple[str, str]],
    ) -> SecurityDecision | None:
        """A ``permissive``-posture-only check (doc/SECURITY.md §2a): does
        *tool_input*'s command match one of the small curated set of
        commands that ask regardless of Command Control? Returns ``None`` to
        mean "no override, apply the ordinary permissive threshold" — never
        an ``allow`` itself, since that is the caller's own fallback."""
        command = str(tool_input.get("command", ""))
        cwd = self.__effective_cwd(tool_input, default_cwd)
        known_rules = session_rules | global_rules()
        parts = find_enforced_asks(command, cwd=cwd, roots=roots, known_rules=known_rules)
        if not parts:
            return None
        reason = parts[0].reason if len(parts) == 1 else "; ".join(p.reason for p in parts)
        return SecurityDecision(
            action="ask",
            reason=reason,
            source="enforced",
            rule_offer=parts[0].rule_offer,
            parts=parts,
            categories=frozenset(p.category for p in parts),
        )

    @staticmethod
    def __evaluate_filesystem(tool_input: dict[str, object]) -> SecurityDecision:
        """Every path is resolver-confined to the workspace at dispatch and
        workspace changes are checkpointed — only the recursive directory
        delete is costly enough to warrant a user's eyes."""
        operation = str(tool_input.get("operation", ""))
        if operation == "delete_dir":
            path = str(tool_input.get("path", ""))
            return _ask(
                f"Recursively deletes the directory '{path}' and everything in it.",
                "policy",
            )
        if operation in ("delete_file", "copy_file", "copy_dir", "move_file", "move_dir"):
            return _allow(
                f"Workspace-confined {operation.replace('_', ' ')}; checkpointed.",
                "policy",
            )
        return _ask(f"Unrecognized filesystem operation '{operation}'.", "policy")

    @staticmethod
    def __evaluate_toolchain_deps(tool_input: dict[str, object]) -> SecurityDecision:
        """A plain registry name+constraint is ordinary dependency work; URL /
        VCS / path / flag-shaped names are the supply-chain shapes that ask."""
        name = str(tool_input.get("name", ""))
        version = str(tool_input.get("version", "") or "")
        if not name or _SUSPICIOUS_DEP_RE.search(name):
            return _ask(
                f"The dependency name '{name}' is not a plain registry package name.",
                "policy",
            )
        if "://" in version or version.startswith("git+"):
            return _ask(
                f"The version constraint '{version}' points at an external source.",
                "policy",
            )
        return _allow(
            "Ordinary registry dependency change; the sub-agent's own commands "
            "are gated individually.",
            "policy",
        )

    @staticmethod
    def __effective_cwd(tool_input: dict[str, object], default_cwd: str) -> str:
        """Lexically resolve ``working_dir`` against the default cwd.

        Best-effort mirror of the run_command handler's resolution — the
        resolver rejects escapes at dispatch time, so a lexical join is enough
        for analysis purposes.
        """
        raw = tool_input.get("working_dir")
        if not isinstance(raw, str) or not raw.strip():
            return default_cwd
        if os.path.isabs(raw):
            return os.path.normpath(raw)
        return os.path.normpath(os.path.join(default_cwd, raw))
