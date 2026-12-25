"""``python -m kodo.confine``: test the sandbox of this machine."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import os
import platform
import sys
from pathlib import Path

from . import create_confinement, run_self_check, run_windows_experiments


async def _check(online: bool, lines: list[str]) -> int:
    def show(text: str) -> None:
        print(text, flush=True)
        lines.append(text)

    show(f"{platform.platform()}, Python {platform.python_version()}")
    different = 0
    if sys.platform == "win32":
        show("This report names folders on this machine, and with them your user name.")
        different = await run_windows_experiments(Path.home(), show, online=online)
        show(f"\n{different} results of the experiments were not as expected.\n")
        # The check below works in a made-up home folder without a wxc-exec.exe.
        own = Path.home() / ".kodo" / "bin"
        os.environ["PATH"] = f"{own}{os.pathsep}{os.environ.get('PATH', '')}"
    code = await run_self_check(create_confinement, online=online, show=show)
    return code or min(different, 1)


def _main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m kodo.confine",
        description="Run a few harmless commands in Kōdo's sandbox and compare what each of them "
        "could do with what it should be able to do. On Windows this also runs the experiments "
        "of doc/COMMAND_SCREENING_WINDOWS.md. Exit code: 0 when everything is as expected, "
        "1 when something is not, 2 when this machine has no usable sandbox.",
    )
    parser.add_argument(
        "--offline", action="store_true", help="leave out the checks that use the internet"
    )
    parser.add_argument(
        "--report", metavar="FILE", type=Path, help="also write the whole output to this file"
    )
    # A Windows console with an old code page has no letter for the name Kōdo.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    args = parser.parse_args()
    lines: list[str] = []
    try:
        return asyncio.run(_check(not args.offline, lines))
    finally:
        # Also after a crash: what was found until then is what matters.
        if args.report is not None:
            with contextlib.suppress(UnicodeError):
                args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
                print(f"The report is in {args.report}")


if __name__ == "__main__":
    sys.exit(_main())
