"""The reader of the macOS system log (kodo.confine.KernelLog)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import psutil
import pytest
import pytest_asyncio

from kodo.confine import KernelEvent, KernelLog, parse_log_line

_KERNEL_SENDER = "/System/Library/Extensions/Sandbox.kext/Contents/MacOS/Sandbox"
_HEADER = 'Filtering the log data using "processIdentifier == 0"'


def _line(message: str, sender: str = _KERNEL_SENDER, pid: int = 0) -> str:
    # The fields of a line recorded on macOS 26.6.2 that say something here.
    return json.dumps(
        {
            "messageType": "Error",
            "eventType": "logEvent",
            "formatString": "%s",
            "subsystem": "",
            "processImagePath": "/kernel",
            "senderImagePath": sender,
            "timestamp": "2026-12-24 14:55:36.170673-0800",
            "eventMessage": message,
            "processID": pid,
        }
    )


# Messages recorded on macOS 26.6.2 on 2026-12-24, with neutral paths.
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "Sandbox: bash(12084) deny(1) file-write-create /Users/u/probe.txt\nTAG",
            KernelEvent("TAG", "bash", 12084, "file-write-create", "/Users/u/probe.txt"),
        ),
        (
            "1 duplicate report for Sandbox: ls(12085) deny(1) file-read-metadata "
            "/Users/u/.ssh\nTAG",
            KernelEvent("TAG", "ls", 12085, "file-read-metadata", "/Users/u/.ssh"),
        ),
        (
            "663 duplicate reports for Sandbox: python3.12(7) deny(1) file-write-data "
            "/Users/u/a b\nTAG",
            KernelEvent("TAG", "python3.12", 7, "file-write-data", "/Users/u/a b"),
        ),
        (
            "Sandbox: curl(9) deny(1) network-outbound remote:*:443\nTAG",
            KernelEvent("TAG", "curl", 9, "network-outbound", "remote:*:443"),
        ),
        (
            "Sandbox: node(9) deny(1) process-info-setcontrol self\nTAG",
            KernelEvent("TAG", "node", 9, "process-info-setcontrol", "self"),
        ),
        (
            "Sandbox: Code Helper (Renderer)(9) deny(1) network-outbound\nTAG",
            KernelEvent("TAG", "Code Helper (Renderer)", 9, "network-outbound", ""),
        ),
        (
            "Sandbox: touch(9) deny(1) file-write-create /Users/u/a\nOTHER\nTAG",
            KernelEvent("TAG", "touch", 9, "file-write-create", "/Users/u/a\nOTHER"),
        ),
    ],
)
def test_recorded_messages(message: str, expected: KernelEvent) -> None:
    assert parse_log_line(_line(message)) == expected


@pytest.mark.parametrize(
    "line",
    [
        "",
        _HEADER,
        "[1, 2]",
        '{"count":10,"finished":1}',
        _line("Sandbox: bash(1) deny(1) file-write-create /Users/u/x"),
        _line("Sandbox apply: sandbox-exec[60581] <bytes>\nTAG"),
        # A confined program can write to the log itself.
        _line("Sandbox: sh(1) deny(1) file-write-create /x\nTAG", sender="/usr/bin/logger"),
        _line("Sandbox: sh(1) deny(1) file-write-create /x\nTAG", pid=55),
    ],
)
def test_other_lines_are_ignored(line: str) -> None:
    assert parse_log_line(line) is None


_FAKE_LOG = """#!/bin/sh
if [ "$1" = show ]; then exec cat "$FAKE_LOG/show"; fi
echo $$ >> "$FAKE_LOG/starts"
if [ -e "$FAKE_LOG/refuse" ]; then echo "Must be admin to run" >&2; exit 77; fi
echo 'Filtering the log data using "processIdentifier == 0"'
exec tail -n +1 -f "$FAKE_LOG/stream"
"""


@pytest.fixture(scope="session")
def fake_program(tmp_path_factory: pytest.TempPathFactory) -> str:
    program = tmp_path_factory.mktemp("fake-log") / "log"
    program.write_text(_FAKE_LOG)
    program.chmod(0o755)
    # macOS checks a new program at its first start, which can take seconds.
    subprocess.run([program, "show"], check=False, capture_output=True)
    return str(program)


class _FakeLog:
    """What the fake ``log`` program prints, kept in files of one test."""

    def __init__(self, program: str, folder: Path) -> None:
        self.program = program
        self.__folder = folder
        self.stream()
        self.show()

    def stream(self, *lines: str) -> None:
        with (self.__folder / "stream").open("a") as file:
            file.writelines(f"{line}\n" for line in lines)

    def show(self, *lines: str) -> None:
        (self.__folder / "show").write_text("".join(f"{line}\n" for line in lines))

    def refuse(self) -> None:
        (self.__folder / "refuse").touch()

    @property
    def stream_process(self) -> psutil.Process:
        return psutil.Process(int((self.__folder / "starts").read_text()))


def _blocked(tag: str, target: str) -> str:
    return _line(f"Sandbox: touch(5) deny(1) file-write-create {target}\n{tag}")


def _targets(events: tuple[KernelEvent, ...] | None) -> list[str] | None:
    return None if events is None else [event.target for event in events]


_posix = pytest.mark.skipif(sys.platform == "win32", reason="needs /bin/sh")


@pytest.fixture
def fake(fake_program: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeLog:
    monkeypatch.setenv("FAKE_LOG", str(tmp_path))
    return _FakeLog(fake_program, tmp_path)


@pytest_asyncio.fixture
async def log(fake: _FakeLog) -> AsyncIterator[KernelLog]:
    reader = KernelLog(fake.program)
    yield reader
    await reader.close()


@_posix
async def test_events_are_sorted_by_tag_and_end_at_the_marker(
    fake: _FakeLog, log: KernelLog
) -> None:
    one, two = await log.open(), await log.open()
    fake.stream(
        _blocked(one, "/a"),
        _blocked(two, "/b"),
        _blocked(one, f"/tmp/{one}"),
        _blocked(one, "/late"),
        _blocked(two, f"/tmp/{two}"),
    )
    assert _targets(await log.read(one)) == ["/a"]
    assert _targets(await log.read(two)) == ["/b"]


@_posix
async def test_lost_messages_are_read_again(fake: _FakeLog, log: KernelLog) -> None:
    tag = await log.open()
    fake.show(_blocked(tag, "/a"), _blocked(tag, "/b"), _blocked(tag, f"/tmp/{tag}"))
    fake.stream(
        _blocked(tag, "/a"),
        "=== Messages dropped during live streaming (use `log show` to see what they were)",
        _blocked(tag, f"/tmp/{tag}"),
    )
    assert _targets(await log.read(tag)) == ["/a", "/b"]


@_posix
async def test_a_long_series_is_read_again(fake: _FakeLog, log: KernelLog) -> None:
    # ``log stream`` leaves out parts of a long series and does not say so.
    tag = await log.open()
    lines = [_blocked(tag, f"/f{number}") for number in range(100)]
    end = _blocked(tag, f"/tmp/{tag}")
    fake.show(*lines, end)
    fake.stream(*lines[:40], *lines[60:], end)
    assert _targets(await log.read(tag)) == [f"/f{number}" for number in range(100)]


@_posix
async def test_no_marker_anywhere_means_no_record(fake: _FakeLog, log: KernelLog) -> None:
    tag = await log.open()
    fake.stream(_blocked(tag, "/a"))
    fake.show(_blocked(tag, "/a"))
    assert await log.read(tag) is None


@_posix
async def test_an_account_that_cannot_read_the_log(fake: _FakeLog, log: KernelLog) -> None:
    fake.refuse()
    tag = await log.open()
    assert not log.streaming
    assert await log.read(tag) is None


async def test_a_missing_program(tmp_path: Path) -> None:
    log = KernelLog(str(tmp_path / "missing"))
    tag = await log.open()
    assert await log.read(tag) is None
    await log.close()


@_posix
async def test_a_dead_stream_is_started_again(fake: _FakeLog, log: KernelLog) -> None:
    first = await log.open()
    fake.stream_process.kill()
    async with asyncio.timeout(5):
        while log.streaming:
            await asyncio.sleep(0.01)
    # The run that was open when it died is read from the archive.
    fake.show(_blocked(first, "/a"), _blocked(first, f"/tmp/{first}"))
    assert _targets(await log.read(first)) == ["/a"]

    second = await log.open()
    assert log.streaming
    fake.stream(_blocked(second, f"/tmp/{second}"))
    assert await log.read(second) == ()


@_posix
async def test_close_ends_the_stream(fake: _FakeLog, log: KernelLog) -> None:
    await log.open()
    process = fake.stream_process
    await log.close()
    async with asyncio.timeout(5):
        while process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
            await asyncio.sleep(0.01)
