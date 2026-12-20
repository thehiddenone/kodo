"""DwarfStar's own C quantizers (``gguf-tools/libds4quants``), driven through ctypes.

kodo is stdlib-only, and pure Python is far too slow to quantize hundreds of
billions of values. DwarfStar ships the quantizers it uses for its own GGUF
releases as one C file (``gguf-tools/quants.c``), and the installer builds it
into a shared library next to ``ds4-server`` (doc/DS4_BACKEND.md §4). Using
DwarfStar's code, not a reimplementation, keeps the converted tensors equal to
what DwarfStar's own converter would write: Q8_0 made here from unsloth's BF16
is byte-identical to the Q8_0 in unsloth's own quants (checked 2026-12-19).

ctypes releases the GIL for the length of each foreign call, so the
converter's worker threads quantize in parallel.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

__all__ = [
    "Ds4Quantizer",
    "Ds4Quants",
]

#: ``src_fmt`` of ``ds4q_quantize_raw_mt``: 0 = F32, 1 = F16, 2 = BF16.
_SRC_BF16 = 2
_TYPE_F32 = 0
#: Threads per foreign call. The converter already runs several calls at once
#: (one per worker thread), so each call needs few threads of its own.
_THREADS_PER_CALL = 2


class Ds4Quantizer(Protocol):
    """Turns raw tensor rows into a ggml type (DwarfStar's quantizers by default)."""

    def from_bf16(self, ggml_type: int, src: bytes, rows: int, cols: int) -> bytes:
        """Convert *rows* x *cols* BF16 values (row-major) to *ggml_type*.

        Args:
            ggml_type (int): The target ggml type (F16, Q8_0, ...).
            src (bytes): ``rows * cols`` little-endian BF16 values.
            rows (int): Number of rows.
            cols (int): Values per row.

        Returns:
            bytes: The converted rows.
        """
        ...

    def from_mxfp4(
        self,
        ggml_type: int,
        codes: bytes,
        scales: bytes,
        rows: int,
        cols: int,
        imatrix: bytes | None = None,
    ) -> bytes:
        """Convert an OCP MXFP4 matrix (safetensors layout) to *ggml_type*.

        Args:
            ggml_type (int): The target ggml type (Q2_K, ...).
            codes (bytes): ``rows * cols / 2`` bytes, two E2M1 codes per byte,
                adjacent values in the low then the high nibble.
            scales (bytes): ``rows * cols / 32`` E8M0 block scales.
            rows (int): Number of rows.
            cols (int): Values per row.
            imatrix (bytes | None): ``cols`` F32 importance weights (an
                imatrix's ``in_sum2`` row), or ``None`` for unweighted.

        Returns:
            bytes: The converted rows.
        """
        ...


class Ds4Quants:
    """:class:`Ds4Quantizer` backed by a built ``libds4quants`` shared library."""

    __lib: ctypes.CDLL

    def __init__(self, library: Path) -> None:
        """Load the library.

        Args:
            library (Path): ``gguf-tools/libds4quants.dylib`` of a DwarfStar build.

        Raises:
            OSError: If the library can't be loaded.
        """
        lib = ctypes.CDLL(str(library))
        lib.ds4q_row_size.restype = ctypes.c_size_t
        lib.ds4q_row_size.argtypes = [ctypes.c_int, ctypes.c_int64]
        lib.ds4q_quantize_init.restype = None
        lib.ds4q_quantize_init.argtypes = [ctypes.c_int]
        lib.ds4q_quantize_raw_mt.restype = ctypes.c_size_t
        lib.ds4q_quantize_raw_mt.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.c_int,
        ]
        lib.ds4q_quantize_chunk.restype = ctypes.c_size_t
        lib.ds4q_quantize_chunk.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.c_void_p,
        ]
        lib.ds4q_repack_mxfp4_raw_mt.restype = ctypes.c_size_t
        lib.ds4q_repack_mxfp4_raw_mt.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.c_int,
        ]
        self.__lib = lib

    def from_bf16(self, ggml_type: int, src: bytes, rows: int, cols: int) -> bytes:
        """Convert BF16 rows with ``ds4q_quantize_raw_mt``.

        Args:
            ggml_type (int): The target ggml type.
            src (bytes): ``rows * cols`` BF16 values.
            rows (int): Number of rows.
            cols (int): Values per row.

        Returns:
            bytes: The converted rows.

        Raises:
            ValueError: If the sizes don't match or the library refused.
        """
        if len(src) != rows * cols * 2:
            raise ValueError(f"BF16 source is {len(src)} bytes, expected {rows * cols * 2}")
        return self.__run(
            ggml_type,
            rows,
            cols,
            lambda out, size: self.__lib.ds4q_quantize_raw_mt(
                ggml_type, _SRC_BF16, src, out, rows, cols, _THREADS_PER_CALL
            ),
        )

    def from_mxfp4(
        self,
        ggml_type: int,
        codes: bytes,
        scales: bytes,
        rows: int,
        cols: int,
        imatrix: bytes | None = None,
    ) -> bytes:
        """Convert OCP MXFP4 rows with ``ds4q_repack_mxfp4_raw_mt``.

        With an *imatrix*, the rows are first expanded to F32 (exact: every
        MXFP4 value is an F32) and then quantized by ``ds4q_quantize_chunk``,
        which weights each block's error by the imatrix; the repack call
        itself takes none.

        Args:
            ggml_type (int): The target ggml type.
            codes (bytes): ``rows * cols / 2`` packed E2M1 codes.
            scales (bytes): ``rows * cols / 32`` E8M0 scales.
            rows (int): Number of rows.
            cols (int): Values per row.
            imatrix (bytes | None): ``cols`` F32 weights, or ``None``.

        Returns:
            bytes: The converted rows.

        Raises:
            ValueError: If the sizes don't match or the library refused.
        """
        if len(codes) != rows * cols // 2 or len(scales) != rows * cols // 32:
            raise ValueError("MXFP4 codes or scales do not match the matrix shape")
        if imatrix is not None:
            if len(imatrix) != cols * 4:
                raise ValueError(f"imatrix row is {len(imatrix)} bytes, expected {cols * 4}")
            values = ctypes.create_string_buffer(rows * cols * 4)
            expanded = self.__lib.ds4q_repack_mxfp4_raw_mt(
                _TYPE_F32, codes, scales, values, rows, cols, _THREADS_PER_CALL
            )
            if expanded != rows * cols * 4:
                raise ValueError("libds4quants could not expand the MXFP4 rows")
            weights = ctypes.create_string_buffer(imatrix, len(imatrix))
            return self.__run(
                ggml_type,
                rows,
                cols,
                lambda out, size: self.__lib.ds4q_quantize_chunk(
                    ggml_type, values, out, 0, rows, cols, weights
                ),
            )
        return self.__run(
            ggml_type,
            rows,
            cols,
            lambda out, size: self.__lib.ds4q_repack_mxfp4_raw_mt(
                ggml_type, codes, scales, out, rows, cols, _THREADS_PER_CALL
            ),
        )

    def __run(
        self,
        ggml_type: int,
        rows: int,
        cols: int,
        call: Callable[[ctypes.Array[ctypes.c_char], int], int],
    ) -> bytes:
        row_bytes = int(self.__lib.ds4q_row_size(ggml_type, cols))
        if row_bytes == 0:
            raise ValueError(f"libds4quants has no row size for ggml type {ggml_type}")
        self.__lib.ds4q_quantize_init(ggml_type)
        size = row_bytes * rows
        out = ctypes.create_string_buffer(size)
        written = int(call(out, size))
        if written != size:
            raise ValueError(
                f"libds4quants wrote {written} bytes for ggml type {ggml_type}, expected {size}"
            )
        return out.raw
