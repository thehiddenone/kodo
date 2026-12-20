"""Just enough safetensors to range-read one tensor of a Hugging Face checkpoint.

A safetensors file is an 8-byte little-endian header length, a JSON header
mapping each tensor name to its dtype, shape and ``data_offsets`` (relative to
the end of the header), then the raw data. The DwarfStar converter reads the
base checkpoint's MXFP4 experts this way when a quant's own expert type is one
DwarfStar can't load (doc/DS4_BACKEND.md §3).
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass

from ._gguf import ByteFetcher

__all__ = [
    "SafetensorsTensor",
    "read_safetensors_header",
]

_MAX_HEADER = 128 << 20


@dataclass(frozen=True)
class SafetensorsTensor:
    """One tensor of a safetensors file.

    Attributes:
        dtype: The safetensors dtype (``I8``, ``F8_E8M0``, ...).
        shape: Its shape, slowest-varying first.
        start: Absolute offset of its first byte in the file.
        end: One past its last byte.
    """

    dtype: str
    shape: tuple[int, ...]
    start: int
    end: int


def read_safetensors_header(fetch: ByteFetcher) -> dict[str, SafetensorsTensor]:
    """Parse a safetensors header.

    Args:
        fetch (ByteFetcher): Reads ``[start, end)`` of the file.

    Returns:
        dict[str, SafetensorsTensor]: Every tensor, with absolute offsets.

    Raises:
        ValueError: If the bytes are not a safetensors header.
    """
    raw = fetch(0, 8)
    if len(raw) != 8:
        raise ValueError("not a safetensors file")
    (length,) = struct.unpack("<Q", raw)
    if length <= 0 or length > _MAX_HEADER:
        raise ValueError(f"implausible safetensors header length {length}")
    loaded = json.loads(fetch(8, 8 + length))
    if not isinstance(loaded, dict):
        raise ValueError("safetensors header is not a JSON object")
    base = 8 + length
    out: dict[str, SafetensorsTensor] = {}
    for name, info in loaded.items():
        if name == "__metadata__" or not isinstance(info, dict):
            continue
        dtype = info.get("dtype")
        shape = info.get("shape")
        offsets = info.get("data_offsets")
        if (
            not isinstance(dtype, str)
            or not isinstance(shape, list)
            or not isinstance(offsets, list)
            or len(offsets) != 2
        ):
            raise ValueError(f"safetensors entry {name!r} is malformed")
        out[str(name)] = SafetensorsTensor(
            dtype=dtype,
            shape=tuple(int(d) for d in shape),
            start=base + int(offsets[0]),
            end=base + int(offsets[1]),
        )
    return out
