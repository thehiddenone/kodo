"""Ds4ShardMerger on a tiny synthetic DwarfStar model, split like ``gguf-split``.

The original file is built in DwarfStar's layout (16 KiB alignment), then cut
into three standard GGUF split files (32-byte alignment, ``split.*`` keys,
metadata only in the first). That is how antirez's MXFP4 shards relate to the
file DwarfStar loads, so the merge is right exactly when it reproduces the
original byte for byte, and its SHA-256 check is what proves it.
"""

from __future__ import annotations

import hashlib
import json
import random
import struct
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import huggingface_hub
import pytest
from huggingface_hub.file_download import HfFileMetadata

from kodo.llms.ds4 import (
    DS4_ALIGNMENT,
    DS4_BUILDS,
    ByteSource,
    Ds4ModelSpec,
    Ds4ShardMerger,
    MergeProgress,
    SourceOpener,
    install_ds4_model,
)
from kodo.llms.local import LocalModelManager

_F32, _F16, _Q8_0, _I8, _MXFP4 = 0, 1, 8, 24, 39
_UINT16, _UINT32, _INT32, _STRING, _ARRAY = 2, 4, 5, 8, 9


def _string(value: str) -> bytes:
    data = value.encode("utf-8")
    return struct.pack("<Q", len(data)) + data


def _kv(key: str, kind: int, fmt: str, value: object) -> bytes:
    return _string(key) + struct.pack("<I", kind) + struct.pack("<" + fmt, value)


def _kv_str(key: str, value: str) -> bytes:
    return _string(key) + struct.pack("<I", _STRING) + _string(value)


def _kv_i32s(key: str, values: list[int]) -> bytes:
    head = _string(key) + struct.pack("<IIQ", _ARRAY, _INT32, len(values))
    return head + struct.pack(f"<{len(values)}i", *values)


def _align(n: int, alignment: int) -> int:
    return (n + alignment - 1) // alignment * alignment


_Tensor = tuple[str, tuple[int, ...], int, bytes]


def _gguf(records: list[bytes], tensors: list[_Tensor], alignment: int) -> bytes:
    header = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(records)) + b"".join(records)
    data = b""
    for name, dims, ggml_type, payload in tensors:
        header += _string(name) + struct.pack("<I", len(dims))
        header += struct.pack(f"<{len(dims)}Q", *dims) + struct.pack("<IQ", ggml_type, len(data))
        data += payload + bytes(_align(len(payload), alignment) - len(payload))
    return header + bytes(_align(len(header), alignment) - len(header)) + data


def _tensors() -> list[_Tensor]:
    rng = random.Random(7)
    return [
        ("token_embd.weight", (64, 4), _F16, rng.randbytes(64 * 4 * 2)),
        ("blk.0.ffn_gate_exps.weight", (64, 2, 3), _MXFP4, rng.randbytes(64 * 2 * 3 // 32 * 17)),
        ("blk.0.attn_q_a.weight", (32, 8), _Q8_0, rng.randbytes(8 * 34)),
        ("blk.1.engram_embd.weight", (264, 10), _I8, rng.randbytes(2640)),
        ("output_norm.weight", (16,), _F32, rng.randbytes(64)),
    ]


def _records(alignment: int) -> list[bytes]:
    return [
        _kv_str("general.architecture", "deepseek41"),
        _kv("general.alignment", _UINT32, "I", alignment),
        _kv_i32s("deepseek41.engram.layer_ids", [1, 14]),
        _kv_str("deepseek41.quantization", "native MXFP4 gate/up/down"),
    ]


_SPLITS = ((0, 2), (2, 4), (4, 5))
_FILES = tuple(f"m-{n:05d}-of-{len(_SPLITS):05d}.gguf" for n in range(1, len(_SPLITS) + 1))


def _original() -> bytes:
    return _gguf(_records(DS4_ALIGNMENT), _tensors(), DS4_ALIGNMENT)


def _shards() -> dict[str, bytes]:
    tensors = _tensors()
    out: dict[str, bytes] = {}
    for number, (lo, hi) in enumerate(_SPLITS):
        split = [
            _kv("split.no", _UINT16, "H", number),
            _kv("split.count", _UINT16, "H", len(_SPLITS)),
            _kv("split.tensors.count", _INT32, "i", len(tensors)),
        ]
        records = (_records(32) + split) if number == 0 else split
        out[_FILES[number]] = _gguf(records, tensors[lo:hi], 32)
    return out


def _spec(**overrides: object) -> Ds4ModelSpec:
    original = _original()
    spec = Ds4ModelSpec(
        repo_id="test/repo",
        revision="c" * 40,
        files=_FILES,
        output_filename="m.gguf",
        size=len(original),
        sha256=hashlib.sha256(original).hexdigest(),
    )
    return replace(spec, **overrides)


class _Memory:
    """A shard served from memory, counting the bytes read from it."""

    def __init__(self, data: bytes, reads: list[int]) -> None:
        self.__data = data
        self.__reads = reads

    @property
    def size(self) -> int:
        return len(self.__data)

    def fetch(self, start: int, end: int) -> bytes:
        chunk = self.__data[start:end]
        self.__reads.append(len(chunk))
        return chunk


def _opener(files: dict[str, bytes], reads: list[int] | None = None) -> SourceOpener:
    log = reads if reads is not None else []

    def open_file(repo: str, filename: str, revision: str) -> ByteSource:
        assert (repo, revision) == ("test/repo", "c" * 40)
        return _Memory(files[filename], log)

    return open_file


def _leftovers(out: Path) -> list[Path]:
    return [p for p in out.parent.iterdir() if p != out]


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


def test_the_shards_merge_back_into_the_original_file(tmp_path: Path) -> None:
    out = tmp_path / "models" / "m.gguf"
    merger = Ds4ShardMerger(_spec(), out, opener=_opener(_shards()))
    assert merger.plan() == len(_original())
    assert merger.run() == out
    assert out.read_bytes() == _original()
    assert _leftovers(out) == []


def test_progress_ends_at_the_file_size(tmp_path: Path) -> None:
    seen: list[MergeProgress] = []
    Ds4ShardMerger(_spec(), tmp_path / "m.gguf", opener=_opener(_shards())).run(seen.append)
    assert seen[-1].done_bytes == seen[-1].total_bytes == len(_original())
    assert [p.done_bytes for p in seen] == sorted(p.done_bytes for p in seen)


def test_a_paused_merge_resumes_without_refetching_what_it_wrote(tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    files = _shards()
    seen: list[MergeProgress] = []
    with pytest.raises(InterruptedError):
        Ds4ShardMerger(_spec(), out, opener=_opener(files), workers=1).run(
            seen.append, cancelled=lambda: len(seen) > 4
        )
    assert not out.exists()

    reads: list[int] = []
    merger = Ds4ShardMerger(_spec(), out, opener=_opener(files, reads), workers=1)
    merger.plan()
    headers_only = sum(reads)
    merger.run()
    assert out.read_bytes() == _original()
    tensor_bytes = sum(len(t[3]) for t in _tensors())
    assert sum(reads) - headers_only < tensor_bytes


def test_a_journal_from_another_plan_is_ignored(tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    Path(f"{out}.partial").write_bytes(b"\xff" * 50_000)
    Path(f"{out}.journal").write_text(json.dumps({"signature": "other", "done": 40_000}))
    Ds4ShardMerger(_spec(), out, opener=_opener(_shards())).run()
    assert out.read_bytes() == _original()
    assert _leftovers(out) == []


def test_a_finished_merge_is_not_redone(tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    Ds4ShardMerger(_spec(), out, opener=_opener(_shards())).run()
    reads: list[int] = []
    merger = Ds4ShardMerger(_spec(), out, opener=_opener(_shards(), reads))
    merger.plan()
    headers_only = sum(reads)
    merger.run()
    assert sum(reads) == headers_only


def test_a_checksum_mismatch_deletes_the_merge(tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    merger = Ds4ShardMerger(_spec(sha256="0" * 64), out, opener=_opener(_shards()))
    with pytest.raises(ValueError, match="SHA-256"):
        merger.run()
    assert list(tmp_path.iterdir()) == []


def test_a_corrupted_resumed_prefix_fails_the_checksum(tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    files = _shards()
    seen: list[MergeProgress] = []
    with pytest.raises(InterruptedError):
        Ds4ShardMerger(_spec(), out, opener=_opener(files), workers=1).run(
            seen.append, cancelled=lambda: len(seen) > 4
        )
    partial = Path(f"{out}.partial")
    data = bytearray(partial.read_bytes())
    data[-1] ^= 0xFF
    partial.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="SHA-256"):
        Ds4ShardMerger(_spec(), out, opener=_opener(files)).run()
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Planning refuses what isn't one complete split file
# ---------------------------------------------------------------------------


def test_a_missing_shard_is_refused(tmp_path: Path) -> None:
    merger = Ds4ShardMerger(_spec(files=_FILES[:-1]), tmp_path / "m", opener=_opener(_shards()))
    with pytest.raises(ValueError, match="shard"):
        merger.plan()


def test_shards_out_of_order_are_refused(tmp_path: Path) -> None:
    files = (_FILES[1], _FILES[0], _FILES[2])
    merger = Ds4ShardMerger(_spec(files=files), tmp_path / "m", opener=_opener(_shards()))
    with pytest.raises(ValueError, match="is not shard 1 of 3"):
        merger.plan()


def test_a_truncated_shard_is_refused(tmp_path: Path) -> None:
    files = _shards()
    files[_FILES[1]] = files[_FILES[1]][:-1]
    merger = Ds4ShardMerger(_spec(), tmp_path / "m", opener=_opener(files))
    with pytest.raises(ValueError, match="not the size its header describes"):
        merger.plan()


def test_a_layout_of_another_size_than_published_is_refused(tmp_path: Path) -> None:
    spec = _spec(size=len(_original()) + DS4_ALIGNMENT)
    merger = Ds4ShardMerger(spec, tmp_path / "m", opener=_opener(_shards()))
    with pytest.raises(ValueError, match="published"):
        merger.plan()


def test_a_single_file_model_is_not_split() -> None:
    assert _spec().is_split
    assert not _spec(files=("m.gguf",)).is_split


# ---------------------------------------------------------------------------
# Over HTTP: the default opener range-reads each shard from "the Hub"
# ---------------------------------------------------------------------------


@dataclass
class _Cdn:
    """A local stand-in for Hugging Face's file CDN, answering range requests."""

    files: dict[str, bytes]
    base_url: str = ""
    refuse_next: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


@pytest.fixture
def cdn(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Cdn]:
    state = _Cdn(files=_shards())

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            with state.lock:
                refuse = state.refuse_next > 0
                state.refuse_next -= int(refuse)
            data = state.files.get(self.path.lstrip("/"))
            if refuse or data is None:
                self.send_response(403 if refuse else 404)
                self.end_headers()
                return
            start, end = self.headers["Range"].removeprefix("bytes=").split("-")
            chunk = data[int(start) : int(end) + 1]
            self.send_response(206)
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

        def log_message(self, *_a: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def metadata(url: str, token: str | None = None) -> HfFileMetadata:
        name = url.rsplit("/", 1)[-1]
        return HfFileMetadata(
            commit_hash="c" * 40,
            etag=f"etag-{name}",
            location=f"{state.base_url}/{name}",
            size=len(state.files[name]),
            xet_file_data=None,
        )

    monkeypatch.setattr(huggingface_hub, "get_hf_file_metadata", metadata)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    yield state
    server.shutdown()
    server.server_close()


def test_the_merge_range_reads_the_shards_from_the_hub(cdn: _Cdn, tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    Ds4ShardMerger(_spec(), out).run()
    assert out.read_bytes() == _original()


def test_a_refused_read_is_retried_with_a_fresh_link(cdn: _Cdn, tmp_path: Path) -> None:
    out = tmp_path / "m.gguf"
    cdn.refuse_next = 3
    Ds4ShardMerger(_spec(), out, workers=1).run()
    assert out.read_bytes() == _original()


def test_a_shard_that_stays_unreadable_fails_the_plan(cdn: _Cdn, tmp_path: Path) -> None:
    cdn.refuse_next = 1_000
    with pytest.raises(OSError, match="could not read"):
        Ds4ShardMerger(_spec(), tmp_path / "m.gguf").plan()


def _install_fake_ds4(kodo_dir: Path) -> None:
    """DwarfStar installed: every pinned build recorded at its pin (D43)."""
    for build in DS4_BUILDS:
        source = kodo_dir / "ds4" / build.short_commit
        source.mkdir(parents=True)
        (source / "ds4-server").write_text("#!/bin/sh\n")
        (source / "kodo-ds4-build.json").write_text(
            json.dumps({"branch": build.branch, "commit": build.commit})
        )


async def test_installing_a_split_model_records_one_merged_file(cdn: _Cdn, tmp_path: Path) -> None:
    _install_fake_ds4(tmp_path)  # DwarfStar already built: nothing to build
    manager = LocalModelManager(tmp_path / "models")
    record = await install_ds4_model(manager, "m", _spec(), tmp_path)
    assert record.is_installed
    path = manager.get_model_path("m")
    assert path is not None and path.name == "m.gguf"
    assert path.read_bytes() == _original()
