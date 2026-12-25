"""The persisted record of a ``run_command`` call that is being screened."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["ScreeningRecord"]


@dataclass(frozen=True)
class ScreeningRecord:
    """How far a screened call got (doc/COMMAND_SCREENING.md §11).

    Attributes:
        tool_call_id (str): The call.
        runs (int): How often the command was started. Raised before each
            start, so ``0`` proves that it never ran.
        unconfined (bool): Whether the last start was without the sandbox.
    """

    tool_call_id: str
    runs: int = 0
    unconfined: bool = False

    @classmethod
    def from_json(cls, raw: object) -> ScreeningRecord | None:
        """Read a record back from ``transient.json``.

        Args:
            raw (object): The stored value.

        Returns:
            ScreeningRecord | None: ``None`` when nothing was stored. A record
            whose count cannot be read counts as started, because a command
            that may have run is not run again.
        """
        if not isinstance(raw, dict):
            return None
        tool_call_id = raw.get("tool_call_id")
        if not isinstance(tool_call_id, str) or not tool_call_id:
            return None
        runs = raw.get("runs")
        return cls(
            tool_call_id=tool_call_id,
            runs=runs if isinstance(runs, int) and runs >= 0 else 1,
            unconfined=raw.get("unconfined") is True,
        )
