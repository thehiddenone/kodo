"""What a screened command's result, denial and prompt say (doc/COMMAND_SCREENING.md §9)."""

from __future__ import annotations

from kodo.confine import (
    BlockedAction,
    BlockedOperation,
    BlockSource,
    ConfinedResult,
    Grant,
    GrantKind,
    clip_target,
)

__all__ = [
    "blocked_lines",
    "denial_text",
    "earlier_run",
    "grant_lines",
    "prompt_payload",
    "repeated_denial_text",
    "with_note",
]

# A command that touches many files can be blocked hundreds of times. The first
# entries say what it needs; the rest would only fill the context.
_MAX_ENTRIES = 30
_TAIL_LINES = 10
_TAIL_CHARS = 1000


def blocked_lines(blocked: tuple[BlockedAction, ...]) -> list[str]:
    """One readable line for each blocked action, without repeats.

    Args:
        blocked (tuple[BlockedAction, ...]): The blocked list of one run.

    Returns:
        list[str]: At most 30 lines, and one that counts the rest.
    """
    return _capped([_blocked_line(entry) for entry in blocked])


def grant_lines(grants: tuple[Grant, ...]) -> list[str]:
    """One readable line for each grant, without repeats.

    Args:
        grants (tuple[Grant, ...]): What a run got on top of the policy.

    Returns:
        list[str]: At most 30 lines, and one that counts the rest.
    """
    return _capped([_grant_line(grant) for grant in grants])


def earlier_run(result: ConfinedResult) -> dict[str, object]:
    """The entry of ``earlier_runs`` for a run that was followed by another one.

    Args:
        result (ConfinedResult): What that run produced.

    Returns:
        dict[str, object]: Its exit code and the last lines of its output.
    """
    output = "\n".join(text.rstrip("\n") for text in (result.stdout, result.stderr) if text)
    tail = "\n".join(output.splitlines()[-_TAIL_LINES:])[-_TAIL_CHARS:]
    return {"exit_code": result.exit_code, "output_tail": tail}


def with_note(note: str, stderr: str) -> str:
    """*stderr* with a sentence of Kōdo's own on top.

    Args:
        note (str): The sentence.
        stderr (str): What the command wrote.

    Returns:
        str: Both, or only the sentence when the command wrote nothing.
    """
    return f"{note}\n{stderr}" if stderr else note


def prompt_payload(
    stage: str,
    explanation: str,
    result: ConfinedResult | None,
    runs: int,
    offered: tuple[Grant, ...],
) -> dict[str, object]:
    """The ``screening`` field of ``prompt.permission``.

    Args:
        stage (str): ``"before_run"``, ``"after_run"`` or ``"run_limit"``.
        explanation (str): The expert's text, or ``""``.
        result (ConfinedResult | None): The last confined run, if there was one.
        runs (int): How often the command already ran.
        offered (tuple[Grant, ...]): What Allow gives.

    Returns:
        dict[str, object]: The payload.
    """
    blocked = result.blocked if result is not None else ()
    return {
        "stage": stage,
        "explanation": explanation,
        "blocked": [
            {
                "source": entry.source.value,
                "operation": entry.operation.value,
                "target": entry.target,
                "program": entry.program,
            }
            for entry in blocked[:_MAX_ENTRIES]
        ],
        "grants": [{"kind": grant.kind.value, "target": grant.target} for grant in offered],
        "incomplete": result is not None
        and (not result.kernel_source or len(blocked) > _MAX_ENTRIES),
        "runs": runs,
    }


def denial_text(
    reason: str,
    *,
    safer_way: str = "",
    result: ConfinedResult | None = None,
    runs: int = 0,
    stop_trying: bool = False,
) -> str:
    """The error text of a call that the security review denied.

    Args:
        reason (str): Why, in the words of the expert or of the engine.
        safer_way (str): What to do instead; ``""`` when the engine denied the
            call by itself.
        result (ConfinedResult | None): The last confined run, if there was one.
        runs (int): How often the command ran.
        stop_trying (bool): Whether this was the third denial in a row.

    Returns:
        str: The text for the calling agent.
    """
    lines = ["The security review DENIED this run_command call."]
    if result is None:
        lines.append("The command did not run.")
    else:
        ran = f"The command ran {runs} time{'' if runs == 1 else 's'} in the sandbox"
        blocked = "; ".join(blocked_lines(result.blocked))
        lines.append(
            f"{ran}, and these actions were blocked:\n{blocked}."
            if blocked
            else f"{ran}. The sandbox may have blocked something, but no record of it was found."
        )
        lines[-1] += " Files it wrote inside the workspace are still there."
    lines.append(f"Reason: {reason or 'The security review gave no reason.'}")
    closing = []
    if safer_way:
        lines.append(f"Safer way: {safer_way}")
        closing.append("Send a command that follows the safer way.")
    closing.append(
        "Do not send the same command again."
        if result is None
        else "Do not repeat the steps that already succeeded."
    )
    lines.append(" ".join(closing))
    if stop_trying:
        lines.append(
            "This was the third denial in a row. Stop trying variants of this command. Go on "
            "without it, or tell the user what you could not do."
        )
    return "\n".join(lines)


def repeated_denial_text(reason: str, *, ran: bool) -> str:
    """The error text of a call that was denied without another review.

    It holds nothing that can differ between two calls, not even what the
    sandbox blocked: a loop is recognised by identical results
    (doc/STUCK_DETECTION.md §2.11).

    Args:
        reason (str): The engine's fixed reason.
        ran (bool): Whether the command ran in the sandbox before the denial.

    Returns:
        str: The text for the calling agent.
    """
    return "\n".join(
        [
            "The security review DENIED this run_command call.",
            "The command ran in the sandbox and was blocked. Files it wrote inside the workspace "
            "are still there."
            if ran
            else "The command did not run.",
            f"Reason: {reason}",
            "Do not send it again. Go on without it, or tell the user what you could not do.",
        ]
    )


def _capped(lines: list[str]) -> list[str]:
    unique = list(dict.fromkeys(lines))
    if len(unique) <= _MAX_ENTRIES:
        return unique
    return [*unique[:_MAX_ENTRIES], f"and {len(unique) - _MAX_ENTRIES} more"]


def _blocked_line(entry: BlockedAction) -> str:
    target = clip_target(entry.target)
    match entry.operation:
        case BlockedOperation.FILE_WRITE:
            text = f"write to {target or 'a file'}"
        case BlockedOperation.FILE_READ:
            text = f"read {target or 'a file'}"
        case BlockedOperation.NETWORK if target.startswith("/"):
            text = f"use the socket {target}"
        case BlockedOperation.NETWORK:
            text = f"connect to {target}" if target else "use the network"
        case BlockedOperation.NAME_LOOKUP:
            text = f"look up the host name {target}" if target else "look up a host name"
        case BlockedOperation.SIGNAL:
            text = "send a signal to another process" + (f" ({target})" if target else "")
        case _:
            what = target or clip_target(entry.detail)
            text = "do something else the sandbox blocks" + (f": {what}" if what else "")
    if entry.program:
        text += f", by {clip_target(entry.program)}"
    if entry.source is BlockSource.OUTPUT:
        text += " (a guess from the command's output)"
    return text


def _grant_line(grant: Grant) -> str:
    target = clip_target(grant.target)
    match grant.kind:
        case GrantKind.WRITE_PATH:
            return f"write to {target}"
        case GrantKind.READ_PATH:
            return f"read {target}"
        case GrantKind.HOST:
            return f"connect to {target}"
        case GrantKind.LOCAL_HOST:
            return f"connect to {target}, on this machine or the local network"
        case GrantKind.SOCKET:
            return f"use the socket {target}"
        case GrantKind.NETWORK:
            return "use the whole network"
        case GrantKind.UNCONFINED:
            return "run without the sandbox"
