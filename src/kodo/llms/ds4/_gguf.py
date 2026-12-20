"""Just enough GGUF to re-lay out a split DwarfStar file: a full header reader and a record encoder.

:mod:`kodo.llms.local`'s reader summarizes a header for the catalog (it cuts long
strings and skips the tensor directory). The shard merger needs the opposite:
every metadata record's raw bytes, so it can copy them verbatim, and every
tensor's name, shape, type and offset, so it can plan a byte-exact layout.
Reads go through a plain ``(start, end) -> bytes`` callable, so the same parser
serves an HTTP range reader, a local file and a test buffer.

Spec: https://github.com/ggml-org/ggml/blob/master/docs/gguf.md (version 3,
little-endian only).
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass

__all__ = [
    "GGML_TYPE_F16",
    "GGML_TYPE_F32",
    "GGML_TYPE_I8",
    "GGML_TYPE_IQ2_XXS",
    "GGML_TYPE_MXFP4",
    "GGML_TYPE_Q2_K",
    "GGML_TYPE_Q8_0",
    "GGUF_STRING",
    "GGUF_UINT32",
    "GGUF_UINT64",
    "ByteFetcher",
    "GgufHeader",
    "GgufRecord",
    "GgufTensor",
    "encode_kv",
    "read_gguf_header",
    "tensor_nbytes",
]

#: ``(start, end_exclusive) -> bytes``: read one byte range of a GGUF file.
ByteFetcher = Callable[[int, int], bytes]

GGUF_UINT32 = 4
GGUF_INT32 = 5
GGUF_FLOAT32 = 6
GGUF_BOOL = 7
GGUF_STRING = 8
GGUF_ARRAY = 9
GGUF_UINT64 = 10

GGML_TYPE_F32 = 0
GGML_TYPE_F16 = 1
GGML_TYPE_Q8_0 = 8
GGML_TYPE_Q2_K = 10
GGML_TYPE_IQ2_XXS = 16
GGML_TYPE_I8 = 24
GGML_TYPE_MXFP4 = 39

#: ggml type -> (values per block, bytes per block) for the types DwarfStar's
#: DeepSeek V4.1 files use (the Engram table is raw bytes, stored as I8).
_BLOCKS: dict[int, tuple[int, int]] = {
    GGML_TYPE_F32: (1, 4),
    GGML_TYPE_F16: (1, 2),
    GGML_TYPE_Q8_0: (32, 34),
    GGML_TYPE_Q2_K: (256, 84),
    GGML_TYPE_IQ2_XXS: (256, 66),
    GGML_TYPE_I8: (1, 1),
    GGML_TYPE_MXFP4: (32, 17),
}

_SCALARS: dict[int, str] = {
    0: "B",
    1: "b",
    2: "H",
    3: "h",
    GGUF_UINT32: "I",
    GGUF_INT32: "i",
    GGUF_FLOAT32: "f",
    GGUF_BOOL: "?",
    GGUF_UINT64: "Q",
    11: "q",
    12: "d",
}

_INITIAL_WINDOW = 1 << 20
_MAX_HEADER = 256 << 20


def tensor_nbytes(ggml_type: int, dims: tuple[int, ...]) -> int:
    """The size of a tensor's data.

    Args:
        ggml_type (int): Its ggml type id.
        dims (tuple[int, ...]): Its dimensions, fastest-varying first.

    Returns:
        int: Its size in bytes, without alignment padding.

    Raises:
        ValueError: If the type is not one this module knows, or the first
            dimension is not a whole number of blocks.
    """
    if ggml_type not in _BLOCKS:
        raise ValueError(f"unsupported ggml type {ggml_type}")
    block, size = _BLOCKS[ggml_type]
    if dims[0] % block:
        raise ValueError(f"dimension {dims[0]} is not a multiple of the block size {block}")
    count = 1
    for d in dims:
        count *= d
    return count // block * size


@dataclass(frozen=True)
class GgufTensor:
    """One entry of a GGUF tensor directory.

    Attributes:
        name: The tensor name.
        dims: Its dimensions, fastest-varying first.
        ggml_type: The ggml type id.
        offset: Its offset from the start of the file's data section.
    """

    name: str
    dims: tuple[int, ...]
    ggml_type: int
    offset: int

    @property
    def nbytes(self) -> int:
        """int: The tensor's size in bytes."""
        return tensor_nbytes(self.ggml_type, self.dims)


@dataclass(frozen=True)
class GgufRecord:
    """One metadata key/value record exactly as stored.

    Attributes:
        key: The metadata key.
        kind: Its GGUF value type.
        raw: The whole encoded record (key, type and value).
    """

    key: str
    kind: int
    raw: bytes


@dataclass(frozen=True)
class GgufHeader:
    """A parsed GGUF header.

    Attributes:
        metadata: Every key/value pair, values decoded (arrays as lists).
        records: Every metadata record's raw bytes, in file order.
        tensors: The tensor directory, in file order.
        data_start: Absolute offset of the data section.
    """

    metadata: dict[str, object]
    records: tuple[GgufRecord, ...]
    tensors: tuple[GgufTensor, ...]
    data_start: int


class _NeedMore(Exception):
    pass


class _Cursor:
    __buf: bytes
    __pos: int

    def __init__(self, buf: bytes) -> None:
        self.__buf = buf
        self.__pos = 0

    @property
    def pos(self) -> int:
        return self.__pos

    def take(self, n: int) -> bytes:
        if self.__pos + n > len(self.__buf):
            raise _NeedMore
        out = self.__buf[self.__pos : self.__pos + n]
        self.__pos += n
        return out

    def scalar(self, kind: int) -> object:
        fmt = "<" + _SCALARS[kind]
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def u32(self) -> int:
        return int(struct.unpack("<I", self.take(4))[0])

    def u64(self) -> int:
        return int(struct.unpack("<Q", self.take(8))[0])

    def string(self) -> str:
        return self.take(self.u64()).decode("utf-8")

    def value(self, kind: int) -> object:
        if kind == GGUF_STRING:
            return self.string()
        if kind == GGUF_ARRAY:
            element, count = self.u32(), self.u64()
            if element in _SCALARS:
                fmt = "<" + _SCALARS[element]
                width = struct.calcsize(fmt)
                raw = self.take(width * count)
                return list(struct.unpack(f"<{count}{_SCALARS[element]}", raw))
            return [self.value(element) for _ in range(count)]
        if kind not in _SCALARS:
            raise ValueError(f"unsupported GGUF value type {kind}")
        return self.scalar(kind)


def _parse(buf: bytes) -> GgufHeader:
    cur = _Cursor(buf)
    if cur.take(4) != b"GGUF":
        raise ValueError("not a GGUF file")
    if cur.u32() != 3:
        raise ValueError("only GGUF version 3 is supported")
    n_tensors, n_kv = cur.u64(), cur.u64()
    metadata: dict[str, object] = {}
    records: list[GgufRecord] = []
    for _ in range(n_kv):
        start = cur.pos
        key = cur.string()
        kind = cur.u32()
        metadata[key] = cur.value(kind)
        records.append(GgufRecord(key, kind, buf[start : cur.pos]))
    tensors: list[GgufTensor] = []
    for _ in range(n_tensors):
        name = cur.string()
        rank = cur.u32()
        dims = tuple(cur.u64() for _ in range(rank))
        ggml_type = cur.u32()
        tensors.append(GgufTensor(name, dims, ggml_type, cur.u64()))
    alignment = metadata.get("general.alignment", 32)
    if not isinstance(alignment, int) or alignment <= 0:
        raise ValueError("invalid general.alignment")
    data_start = (cur.pos + alignment - 1) // alignment * alignment
    return GgufHeader(
        metadata=metadata, records=tuple(records), tensors=tuple(tensors), data_start=data_start
    )


def read_gguf_header(fetch: ByteFetcher) -> GgufHeader:
    """Parse a GGUF header, fetching growing windows until it is complete.

    Args:
        fetch (ByteFetcher): Reads ``[start, end)`` of the file.

    Returns:
        GgufHeader: The parsed header.

    Raises:
        ValueError: If the bytes are not a GGUF v3 header or it exceeds
            256 MiB.
    """
    buf = b""
    window = _INITIAL_WINDOW
    while True:
        if len(buf) < window:
            buf += fetch(len(buf), window)
        try:
            return _parse(buf)
        except _NeedMore:
            if window >= _MAX_HEADER:
                raise ValueError("GGUF header larger than 256 MiB") from None
            window *= 2


def _encode_string(value: str) -> bytes:
    data = value.encode("utf-8")
    return struct.pack("<Q", len(data)) + data


def encode_kv(key: str, kind: int, value: object) -> bytes:
    """Encode one scalar or string key/value record.

    Args:
        key (str): The metadata key.
        kind (int): Its GGUF value type (not ``GGUF_ARRAY``).
        value (object): The value, matching *kind*.

    Returns:
        bytes: The encoded record.
    """
    head = _encode_string(key) + struct.pack("<I", kind)
    if kind == GGUF_STRING:
        return head + _encode_string(str(value))
    return head + struct.pack("<" + _SCALARS[kind], value)
