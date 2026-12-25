"""The "always allow" rule offered by a stored review of the security expert.

The client names a review and a part of it, never a rule (doc/WS_PROTOCOL.md
§7.7). The rule comes from the ``security_review`` marker that the engine wrote
into the session's log when the expert decided, so it also works after a
restart.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from kodo.state import TransientStore

__all__ = ["ReviewRule", "ReviewRuleError", "rule_from_review"]

_MARKER_TYPE = "security_review"
_KINDS = ("command", "path")


class ReviewRuleError(Exception):
    """No rule can be taken from the review; the message is for the user."""


@dataclass(frozen=True)
class ReviewRule:
    """A rule the server offered in a review.

    Attributes:
        kind (str): ``"command"`` or ``"path"``, as on a permission part.
        executable (str): The program the rule is for.
        subcommand (str): The subcommand (``""`` for a command without one), or
            the absolute path of a path rule.
    """

    kind: str
    executable: str
    subcommand: str


def rule_from_review(transient: TransientStore, tool_call_id: str, part: object) -> ReviewRule:
    """Find the rule that one part of a stored review offers.

    When a call has several reviews that allowed it, the last one counts. All
    of them carry the same parts in the same order.

    Args:
        transient (TransientStore): The session's store.
        tool_call_id (str): The reviewed ``run_command`` call.
        part (object): The index of the part, as the client sent it.

    Returns:
        ReviewRule: The rule, exactly as the server offered it.

    Raises:
        ReviewRuleError: There is no such review, the expert did not allow the
            command, or the part offers no rule.
    """
    reviews = [m for m in _reviews(transient) if m.get("tool_call_id") == tool_call_id]
    if not tool_call_id or not reviews:
        raise ReviewRuleError("This session has no security review of that command.")
    allowed = [m for m in reviews if m.get("verdict") == "allow"]
    if not allowed:
        raise ReviewRuleError(
            "The security expert did not allow that command, so no rule can be added from the "
            "review."
        )
    parts = allowed[-1].get("parts")
    count = len(parts) if isinstance(parts, list) else 0
    # `bool` is an `int`, and a negative index would count from the end.
    if not isinstance(part, int) or isinstance(part, bool) or not 0 <= part < count:
        raise ReviewRuleError("The security review has no such part.")
    assert isinstance(parts, list)
    entry = parts[part]
    offer = entry.get("rule_offer") if isinstance(entry, dict) else None
    if not isinstance(offer, dict):
        raise ReviewRuleError("No stored rule can allow that part of the command.")
    kind = entry.get("kind", "command")
    executable, subcommand = offer.get("executable"), offer.get("subcommand")
    if (
        kind not in _KINDS
        or not (isinstance(executable, str) and executable)
        or not isinstance(subcommand, str)
        # A command without a subcommand has the shape `("make", "")`.
        or (kind == "path" and not subcommand)
    ):
        raise ReviewRuleError("The rule in the security review cannot be read.")
    return ReviewRule(kind=kind, executable=executable, subcommand=subcommand)


def _reviews(transient: TransientStore) -> Iterator[dict[str, object]]:
    """Every review of the session; a sub-agent's are in its own log."""
    for line in transient.read_session_lines():
        kind = line.get("type")
        if kind == _MARKER_TYPE:
            yield line
        elif kind == "subsession_start":
            for inner in transient.read_subsession_lines(str(line.get("subsession_id", ""))):
                if inner.get("type") == _MARKER_TYPE:
                    yield inner
