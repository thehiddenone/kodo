"""Merge a split DwarfStar GGUF back into the one file DwarfStar loads, streamed from Hugging Face.

Hugging Face caps a file at 50 GB, so antirez publishes DwarfStar's 502 GB
DeepSeek V4.1 Flash MXFP4 build as nine standard GGUF split files. DwarfStar
loads no split DeepSeek file, and its V4.1 loader wants the original
page-aligned layout (16 KiB, so the Engram extent can be unmapped without
touching its neighbor). DwarfStar's own downloader restores it after
downloading every shard (``gguf-tools/merge_deepseek41_shards.py``), which needs
the shards and the output on disk at once, about 935 GiB.

This module does the same merge while downloading: the first shard's metadata
records are copied verbatim (minus the three ``split.*`` keys, with
``general.alignment`` set to 16384), the tensor directory is re-laid out at
16 KiB alignment, and each tensor is range-read from its shard and appended
to the output. The disk only ever holds the output. The output is written in
order, so its SHA-256 is computed as it grows and checked against the
publisher's at the end, with no second pass over 502 GB. A journal records the
verified prefix; after an interruption, the prefix is re-hashed from disk and
the merge continues from there.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ._gguf import GGUF_UINT32, GgufHeader, encode_kv, read_gguf_header, tensor_nbytes
from ._remote import ByteSource, SourceOpener, open_hf_file
from ._spec import Ds4ModelSpec

__all__ = [
    "DS4_ALIGNMENT",
    "Ds4ShardMerger",
    "MergeProgress",
]

#: DwarfStar's V4.1 alignment (``ALIGNMENT`` in its
#: ``gguf-tools/merge_deepseek41_shards.py``): 16 KiB, the Apple Silicon VM page.
DS4_ALIGNMENT = 16384

_CHUNK = 32 << 20
_JOURNAL_EVERY_SECONDS = 5.0
_SPLIT_KEYS = frozenset({"split.no", "split.count", "split.tensors.count"})
_HEADER = -1
_ZEROS = -2


@dataclass(frozen=True)
class MergeProgress:
    """A merge progress report.

    Attributes:
        done_bytes: Output bytes written so far, including resumed ones.
        total_bytes: The output's final size.
        bytes_per_second: Recent write speed, ``0.0`` until measurable.
    """

    done_bytes: int
    total_bytes: int
    bytes_per_second: float


@dataclass(frozen=True)
class _Piece:
    """``nbytes`` of output: from shard ``source`` at ``start``, or the header, or zeros."""

    source: int
    start: int
    nbytes: int


def _align(n: int) -> int:
    return (n + DS4_ALIGNMENT - 1) // DS4_ALIGNMENT * DS4_ALIGNMENT


def _align_to(n: int, alignment: int) -> int:
    return (n + alignment - 1) // alignment * alignment


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        view = view[written:]
        offset += written


class Ds4ShardMerger:
    """Streams a split DwarfStar GGUF from Hugging Face into one file.

    Plan once (:meth:`plan`, which reads only the shard headers), then
    :meth:`run`, which may be called again after an interruption to resume.
    The output appears at *output* only once every byte is written and its
    SHA-256 matched; until then it lives at ``<output>.partial`` beside a
    ``.journal`` file.
    """

    __spec: Ds4ModelSpec
    __output: Path
    __token: str | None
    __workers: int
    __opener: SourceOpener
    __sources: list[ByteSource]
    __header: bytes
    __pieces: tuple[_Piece, ...]
    __total: int

    def __init__(
        self,
        spec: Ds4ModelSpec,
        output: Path,
        *,
        token: str | None = None,
        workers: int = 8,
        opener: SourceOpener | None = None,
    ) -> None:
        """Prepare a merge; nothing is fetched until :meth:`plan`.

        Args:
            spec (Ds4ModelSpec): The split model; its ``files`` are the
                shards in order.
            output (Path): Where the merged GGUF goes.
            token (str | None): Hugging Face token, for gated repos.
            workers (int): Parallel range requests.
            opener (SourceOpener | None): Opens each shard; ``None`` reads
                Hugging Face over HTTP range requests.
        """
        self.__spec = spec
        self.__output = output
        self.__token = token
        self.__workers = max(1, workers)
        self.__opener = opener if opener is not None else self.__open_remote
        self.__sources = []
        self.__header = b""
        self.__pieces = ()
        self.__total = 0

    @property
    def total_bytes(self) -> int:
        """int: The merged file's size once planned, else ``0``."""
        return self.__total

    def __open_remote(self, repo: str, filename: str, revision: str) -> ByteSource:
        return open_hf_file(repo, filename, revision, self.__token)

    def plan(self) -> int:
        """Read every shard's header and lay out the merged file.

        Returns:
            int: The merged file's size in bytes.

        Raises:
            ValueError: If the shards are not one complete, ordered split
                GGUF, or the merged layout is not the size the spec names.
            OSError: If a shard can't be read.
        """
        spec = self.__spec
        self.__sources = [self.__opener(spec.repo_id, f, spec.revision) for f in spec.files]
        headers = [read_gguf_header(source.fetch) for source in self.__sources]
        count = len(headers)
        names: set[str] = set()
        directory: list[tuple[int, str, tuple[int, ...], int, int, int]] = []
        for index, (filename, source, header) in enumerate(
            zip(spec.files, self.__sources, headers, strict=True)
        ):
            meta = header.metadata
            if meta.get("split.no") != index or meta.get("split.count") != count:
                raise ValueError(f"{filename} is not shard {index + 1} of {count}")
            if index and any(r.key not in _SPLIT_KEYS for r in header.records):
                raise ValueError(f"{filename} carries metadata outside the first shard")
            for t in self.__shard_tensors(filename, source, header):
                if t[0] in names:
                    raise ValueError(f"tensor {t[0]} appears in two shards")
                names.add(t[0])
                directory.append((index, *t))
        if any(h.metadata.get("split.tensors.count") != len(directory) for h in headers):
            raise ValueError("the shards don't hold every tensor of the model")
        self.__header, self.__pieces = self.__layout(headers[0], directory)
        self.__total = sum(p.nbytes for p in self.__pieces)
        if self.__total != spec.size:
            raise ValueError(
                f"the merged layout is {self.__total} bytes, not the {spec.size} published"
            )
        return self.__total

    @staticmethod
    def __shard_tensors(
        filename: str, source: ByteSource, header: GgufHeader
    ) -> list[tuple[str, tuple[int, ...], int, int, int]]:
        """``(name, dims, type, absolute offset, nbytes)`` per tensor, checked against its size."""
        alignment = header.metadata.get("general.alignment", 32)
        assert isinstance(alignment, int)  # _parse refused anything else
        out: list[tuple[str, tuple[int, ...], int, int, int]] = []
        offset = 0
        for t in header.tensors:
            nbytes = tensor_nbytes(t.ggml_type, t.dims)
            if t.offset != offset:
                raise ValueError(f"{filename}: tensor {t.name} is not where its layout puts it")
            out.append((t.name, t.dims, t.ggml_type, header.data_start + t.offset, nbytes))
            offset += _align_to(nbytes, alignment)
        if header.data_start + offset != source.size:
            raise ValueError(f"{filename} is not the size its header describes")
        return out

    @staticmethod
    def __layout(
        first: GgufHeader, directory: list[tuple[int, str, tuple[int, ...], int, int, int]]
    ) -> tuple[bytes, tuple[_Piece, ...]]:
        records: list[bytes] = []
        aligned = False
        for record in first.records:
            if record.key in _SPLIT_KEYS:
                continue
            if record.key.startswith("split."):
                raise ValueError(f"unexpected split metadata {record.key}")
            if record.key == "general.alignment":
                if record.kind != GGUF_UINT32:
                    raise ValueError("general.alignment is not a uint32")
                records.append(encode_kv(record.key, GGUF_UINT32, DS4_ALIGNMENT))
                aligned = True
            else:
                records.append(record.raw)
        if not aligned:
            raise ValueError("the first shard has no general.alignment")
        header = bytearray(b"GGUF" + struct.pack("<IQQ", 3, len(directory), len(records)))
        header += b"".join(records)
        offset = 0
        for _, name, dims, ggml_type, _, nbytes in directory:
            encoded = name.encode("utf-8")
            header += struct.pack("<Q", len(encoded)) + encoded + struct.pack("<I", len(dims))
            header += struct.pack(f"<{len(dims)}Q", *dims)
            header += struct.pack("<IQ", ggml_type, offset)
            offset += _align(nbytes)
        header += bytes(_align(len(header)) - len(header))
        pieces = [_Piece(_HEADER, 0, len(header))]
        for source, _, _, _, start, nbytes in directory:
            for at in range(0, nbytes, _CHUNK):
                pieces.append(_Piece(source, start + at, min(_CHUNK, nbytes - at)))
            pad = _align(nbytes) - nbytes
            if pad:
                pieces.append(_Piece(_ZEROS, 0, pad))
        return bytes(header), tuple(pieces)

    def __produce(self, piece: _Piece) -> bytes:
        if piece.source == _HEADER:
            return self.__header
        if piece.source == _ZEROS:
            return bytes(piece.nbytes)
        data = self.__sources[piece.source].fetch(piece.start, piece.start + piece.nbytes)
        if len(data) != piece.nbytes:
            raise OSError(f"short read: {len(data)} of {piece.nbytes} bytes")
        return data

    def __signature(self) -> str:
        return hashlib.sha256(self.__header + repr(self.__pieces).encode()).hexdigest()

    def run(
        self,
        progress: Callable[[MergeProgress], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Path:
        """Merge, resuming an earlier partial run of the same plan.

        Args:
            progress (Callable[[MergeProgress], None] | None): Called after
                each piece is written.
            cancelled (Callable[[], bool] | None): Polled before each piece;
                once it returns ``True`` the run stops and the journal keeps
                what was written.

        Returns:
            Path: The merged file.

        Raises:
            InterruptedError: If *cancelled* returned ``True`` before the end.
            OSError: If a shard can't be read or the output written.
            ValueError: If the merged file's SHA-256 is not the published one.
                The partial file is deleted, so the next run starts over.
        """
        if not self.__pieces:
            self.plan()
        if self.__output.exists():
            return self.__output
        partial = Path(str(self.__output) + ".partial")
        journal = Path(str(self.__output) + ".journal")
        signature = self.__signature()
        done = self.__resume_point(partial, journal, signature)
        self.__output.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        fd = os.open(partial, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            os.ftruncate(fd, done)
            if progress is not None:
                progress(MergeProgress(done, self.__total, 0.0))
            self.__rehash(fd, done, digest.update, cancelled)
            done = self.__stream(fd, done, digest.update, journal, signature, progress, cancelled)
            os.fsync(fd)
        finally:
            os.close(fd)
        actual = digest.hexdigest()
        if done != self.__total or actual != self.__spec.sha256:
            partial.unlink(missing_ok=True)
            journal.unlink(missing_ok=True)
            raise ValueError(
                f"{self.__output.name} failed its SHA-256 check (expected "
                f"{self.__spec.sha256}, got {actual}); the merged file was deleted, so "
                "installing again starts over"
            )
        os.replace(partial, self.__output)
        journal.unlink(missing_ok=True)
        return self.__output

    def __resume_point(self, partial: Path, journal: Path, signature: str) -> int:
        """The journaled prefix, if it belongs to this plan and ends on a piece boundary."""
        if not (journal.exists() and partial.exists()):
            return 0
        try:
            state = json.loads(journal.read_text())
            done = int(state.get("done", 0))
        except (OSError, ValueError, TypeError):
            return 0
        if state.get("signature") != signature or done > partial.stat().st_size:
            return 0
        boundary = 0
        for piece in self.__pieces:
            if boundary >= done:
                break
            boundary += piece.nbytes
        return done if boundary == done else 0

    @staticmethod
    def __rehash(
        fd: int, done: int, update: Callable[[bytes], None], cancelled: Callable[[], bool] | None
    ) -> None:
        at = 0
        while at < done:
            if cancelled is not None and cancelled():
                raise InterruptedError("merge cancelled")
            block = os.pread(fd, min(_CHUNK, done - at), at)
            if not block:
                raise OSError("the partial file is shorter than its journal")
            update(block)
            at += len(block)

    def __stream(
        self,
        fd: int,
        done: int,
        update: Callable[[bytes], None],
        journal: Path,
        signature: str,
        progress: Callable[[MergeProgress], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> int:
        """Fetch pieces in parallel, write them in order; returns the bytes written."""
        start = 0
        index = 0
        while index < len(self.__pieces) and start < done:
            start += self.__pieces[index].nbytes
            index += 1
        window: list[tuple[float, int]] = [(time.monotonic(), done)]
        last_save = time.monotonic()

        def save(written: int) -> None:
            tmp = journal.with_suffix(".tmp")
            tmp.write_text(json.dumps({"signature": signature, "done": written}))
            os.replace(tmp, journal)

        pending: deque[Future[bytes]] = deque()
        upcoming = iter(self.__pieces[index:])
        with ThreadPoolExecutor(max_workers=self.__workers) as pool:

            def submit_next() -> None:
                piece = next(upcoming, None)
                if piece is not None:
                    pending.append(pool.submit(self.__produce, piece))

            for _ in range(self.__workers + 4):
                submit_next()
            try:
                while pending:
                    if cancelled is not None and cancelled():
                        raise InterruptedError("merge cancelled")
                    data = pending.popleft().result()
                    submit_next()
                    _pwrite_all(fd, data, done)
                    update(data)
                    done += len(data)
                    now = time.monotonic()
                    window.append((now, done))
                    while len(window) > 2 and now - window[0][0] > 30.0:
                        window.pop(0)
                    span = now - window[0][0]
                    rate = (done - window[0][1]) / span if span > 1.0 else 0.0
                    if now - last_save > _JOURNAL_EVERY_SECONDS:
                        os.fsync(fd)
                        save(done)
                        last_save = now
                    if progress is not None:
                        progress(MergeProgress(done, self.__total, rate))
            finally:
                for future in pending:
                    future.cancel()
                os.fsync(fd)
                save(done)
        return done
