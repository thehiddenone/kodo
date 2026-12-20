"""Random access to one Hugging Face file over HTTP range requests.

The shard merger (:mod:`._merge`) never downloads a shard whole. It reads each
tensor's byte range and writes it straight to its place in the output. This
module provides those reads (:func:`open_hf_file`) behind a small protocol
(:class:`ByteSource`), so tests can serve the same bytes from memory.
"""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Protocol

from kodo.llms.local import ResolvedFile, resolve_file

__all__ = [
    "ByteSource",
    "SourceOpener",
    "open_hf_file",
]

_RETRIES = 8


class ByteSource(Protocol):
    """Random access to one source file (a Hugging Face file, by default)."""

    @property
    def size(self) -> int:
        """int: The file's size in bytes."""
        ...

    def fetch(self, start: int, end: int) -> bytes:
        """Read ``[start, end)``, clamped to the file's size.

        Args:
            start (int): First byte.
            end (int): One past the last byte.

        Returns:
            bytes: The bytes read.
        """
        ...


#: ``opener(repo_id, filename, revision) -> ByteSource``.
SourceOpener = Callable[[str, str, str], ByteSource]


class _RemoteFile:
    """Range reads of one Hugging Face file, re-resolving the signed URL when it expires."""

    __repo: str
    __filename: str
    __revision: str
    __token: str | None
    __lock: threading.Lock
    __resolved: ResolvedFile | None

    def __init__(self, repo: str, filename: str, revision: str, token: str | None) -> None:
        self.__repo = repo
        self.__filename = filename
        self.__revision = revision
        self.__token = token
        self.__lock = threading.Lock()
        self.__resolved = None

    def __resolve(self, *, fresh: bool) -> ResolvedFile:
        with self.__lock:
            if fresh or self.__resolved is None:
                self.__resolved = resolve_file(
                    self.__repo, self.__filename, revision=self.__revision, token=self.__token
                )
            return self.__resolved

    @property
    def size(self) -> int:
        size = self.__resolve(fresh=False).size
        if size is None:
            raise OSError(f"{self.__filename}: the Hub reported no size")
        return size

    def fetch(self, start: int, end: int) -> bytes:
        end = min(end, self.size)
        if end <= start:
            return b""
        fresh = False
        last: Exception | None = None
        for attempt in range(_RETRIES):
            resolved = self.__resolve(fresh=fresh)
            headers = dict(resolved.headers)
            headers["Range"] = f"bytes={start}-{end - 1}"
            headers["Accept-Encoding"] = "identity"
            request = urllib.request.Request(resolved.url, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    data = bytes(response.read())
                if len(data) == end - start:
                    return data
                last = OSError(f"short read: {len(data)} of {end - start} bytes")
            except urllib.error.HTTPError as exc:
                last = exc
                fresh = exc.code in (401, 403, 404, 410)
            except OSError as exc:
                last = exc
            time.sleep(min(30.0, 1.5 * 2**attempt))
        raise OSError(f"could not read {self.__filename} [{start}, {end}): {last}")


def open_hf_file(repo: str, filename: str, revision: str, token: str | None) -> ByteSource:
    """Open one Hugging Face file for range reads.

    Nothing is fetched until the first :attr:`ByteSource.size` or
    :meth:`ByteSource.fetch`. Each read retries up to 8 times with backoff,
    and re-resolves the file's signed URL after a 401/403/404/410.

    Args:
        repo (str): The repo id.
        filename (str): The file's path in the repo.
        revision (str): The commit to read.
        token (str | None): Hugging Face token, for gated repos.

    Returns:
        ByteSource: The file.
    """
    return _RemoteFile(repo, filename, revision, token)
