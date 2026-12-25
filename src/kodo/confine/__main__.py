"""``python -m kodo.confine``: test the sandbox of this machine."""

from __future__ import annotations

import argparse
import asyncio
import sys

from . import create_confinement, run_self_check


def _main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m kodo.confine",
        description="Run a few harmless commands in Kōdo's sandbox and compare what each of them "
        "could do with what it should be able to do. Exit code: 0 when everything is as expected, "
        "1 when something is not, 2 when this machine has no usable sandbox.",
    )
    parser.add_argument(
        "--offline", action="store_true", help="leave out the two checks that contact example.com"
    )
    args = parser.parse_args()
    return asyncio.run(run_self_check(create_confinement, online=not args.offline, show=print))


if __name__ == "__main__":
    sys.exit(_main())
