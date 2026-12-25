"""How a ``run_command`` call that would ask is handled (doc/COMMAND_SCREENING.md §3.1).

Shared by :mod:`kodo.security`, which sets the class on a verdict, and
:mod:`kodo.tools`, which acts on it and may not import ``kodo.security``.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = ["ScreeningClass"]


class ScreeningClass(StrEnum):
    """Which path of the screening flow a verdict takes.

    Attributes:
        NONE: Not screened: an allowed call, another tool, or an ask from a
            posture other than Smart.
        CONFINE: Run confined first; a review follows only when something was
            blocked.
        REVIEW_FIRST: The security expert reviews the command before it runs,
            then it runs confined.
        REVIEW_FIRST_USER_ONLY: Reviewed before it runs. The expert may allow
            it only on the user's advance permission, and it then runs
            unconfined, because a sandbox does not contain what it does
            (``sudo``, ``kill``, ``launchctl``).
    """

    NONE = "none"
    CONFINE = "confine"
    REVIEW_FIRST = "review_first"
    REVIEW_FIRST_USER_ONLY = "review_first_user_only"

    @staticmethod
    def strictest(*classes: ScreeningClass) -> ScreeningClass:
        """The class that applies to a command made of several parts.

        Args:
            *classes (ScreeningClass): The class of each part.

        Returns:
            ScreeningClass: The strictest of them; :attr:`NONE` for no parts.
        """
        order = list(ScreeningClass)
        return max(classes, key=order.index, default=ScreeningClass.NONE)
