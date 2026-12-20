"""Rebuild an unsloth DeepSeek V4.1 Flash GGUF in DwarfStar's layout, streamed from Hugging Face.

DwarfStar (``ds4``) is deliberately not a general GGUF runner: its V4.1 loader
expects one file in its own layout and refuses anything else
(``config_validate_deepseek41_model`` and ``weights_validate_layout`` in
``ds4.c``). unsloth's ``UD-Q4_K_XL`` quant of DeepSeek-V4.1-Flash-1214 carries
the same weights in llama.cpp's layout. Read off both files' headers
(doc/DS4_BACKEND.md §3), the two differ in only four ways:

1. **Metadata.** ds4 names its keys after ``config.json``
   (``deepseek41.num_hidden_layers``…); llama.cpp uses its own
   (``deepseek41.block_count``…). The ds4 set is rebuilt here from the base
   repo's ``config.json`` and ``tokenizer.json`` plus the Engram arrays in
   unsloth's header, which are byte-identical to ds4's.
2. **Nine small tensor kinds are F16 in ds4** (token embedding, the
   hyper-connection mixers, the KV compressors and indexer projections, the
   Engram KV projection), where unsloth stores Q8_0 or F32. They are
   converted; Q8_0 values are dequantized exactly and rounded once to F16.
3. **The Engram gate.** llama.cpp folds ``q_weight * k_weight`` into one F32
   ``engram_gate``; ds4 keeps ``engram_q_norm`` and ``engram_k_norm`` and
   multiplies them in its kernel (``kernel_dsv41_engram_add``). The fold is
   written as ``engram_q_norm`` with an all-ones ``engram_k_norm``, which
   gives ds4 the same product.
4. **The Engram tables.** unsloth's Q4 quant ships them re-quantized to Q8_0;
   its ``engram/…-MXFP8.gguf_file`` holds the checkpoint's exact FP8 values in
   33-byte blocks (one E8M0 scale, then 32 E4M3 values). ds4 wants each
   256-value row as the 256 E4M3 bytes followed by the 8 scales
   (``e4m3_e8m0_32_row264``). That is a lossless byte shuffle, so the MXFP8
   table is used and the quant's own Q8_0 table is never downloaded.

Everything else (the MXFP4 routed experts, every Q8_0 attention, shared-expert
and output matrix, every F32 norm) is copied byte for byte; those bytes are
identical to ds4's own 1214 MXFP4 release.

Nothing is downloaded whole: each tensor is fetched with HTTP range requests
and written straight to its place in the output, so the disk only ever holds
the output (about 501 GB), never a second copy. Progress is journaled per
chunk, so an interrupted conversion resumes where it stopped.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from kodo.llms.local import ResolvedFile, resolve_file

from ._gguf import (
    GGML_TYPE_BF16,
    GGML_TYPE_F16,
    GGML_TYPE_F32,
    GGML_TYPE_I8,
    GGML_TYPE_IQ2_XXS,
    GGML_TYPE_MXFP4,
    GGML_TYPE_MXFP8_UNSLOTH,
    GGML_TYPE_Q2_K,
    GGML_TYPE_Q4_0,
    GGML_TYPE_Q4_K,
    GGML_TYPE_Q5_K,
    GGML_TYPE_Q6_K,
    GGML_TYPE_Q8_0,
    GGUF_BOOL,
    GGUF_FLOAT32,
    GGUF_INT32,
    GGUF_STRING,
    GGUF_UINT32,
    GGUF_UINT64,
    GgufHeader,
    GgufTensor,
    encode_array,
    encode_kv,
    read_gguf_header,
    tensor_nbytes,
)
from ._quants import Ds4Quantizer
from ._safetensors import SafetensorsTensor, read_safetensors_header

__all__ = [
    "ByteSource",
    "ConversionProgress",
    "Ds41ConversionSpec",
    "Ds41UnslothConverter",
    "SourceOpener",
    "UNSLOTH_DS41_1214_Q2_SPEC",
    "UNSLOTH_DS41_1214_Q4_SPEC",
    "UNSLOTH_DS41_1214_Q8_SPEC",
]

#: DwarfStar's V4.1 alignment (``GGUF_ALIGNMENT`` in its
#: ``gguf-tools/deepseek41_metadata.py``): 16 KiB, the Apple Silicon VM page,
#: so the Engram extent can be unmapped without touching the tensor before it.
DS4_ALIGNMENT = 16384

_CHUNK = 64 << 20
_ENGRAM_ROW_BYTES = 264
_ENGRAM_BLOCK = 33
_ENGRAM_BLOCKS_PER_ROW = 8
_RETRIES = 8
_JOURNAL_EVERY_SECONDS = 5.0

#: Tensor kinds (name after ``blk.N.``) ds4's V4.1 loader requires as F16.
_F16_KINDS = frozenset(
    {
        "hc_attn_fn.weight",
        "hc_ffn_fn.weight",
        "attn_compressor_kv.weight",
        "attn_compressor_gate.weight",
        "indexer.attn_k.weight",
        "indexer.attn_q_b.weight",
        "indexer.proj.weight",
        "engram_kv.weight",
    }
)

#: ds4's per-layer tensor order (its 1214 MXFP4 release), filtered by presence.
_LAYER_ORDER: tuple[str, ...] = (
    "hc_attn_fn.weight",
    "hc_attn_base.weight",
    "hc_attn_scale.weight",
    "attn_norm.weight",
    "hc_ffn_fn.weight",
    "hc_ffn_base.weight",
    "hc_ffn_scale.weight",
    "ffn_norm.weight",
    "attn_sinks.weight",
    "attn_q_a.weight",
    "attn_q_b.weight",
    "attn_q_a_norm.weight",
    "attn_kv.weight",
    "attn_kv_a_norm.weight",
    "attn_output_a.weight",
    "attn_output_b.weight",
    "attn_compressor_kv.weight",
    "attn_compressor_norm.weight",
    "indexer.attn_k.weight",
    "indexer.k_norm.weight",
    "attn_compressor_gate.weight",
    "indexer.attn_q_b.weight",
    "indexer.proj.weight",
    "ffn_gate_inp.weight",
    "exp_probs_b.bias",
    "exp_probs_b_vl.bias",
    "ffn_gate_shexp.weight",
    "ffn_gate_exps.weight",
    "ffn_up_shexp.weight",
    "ffn_up_exps.weight",
    "ffn_down_shexp.weight",
    "ffn_down_exps.weight",
    "engram_q_norm.weight",
    "engram_k_norm.weight",
    "engram_kv.weight",
)

#: Dense matrices ds4's V4.1 loader takes as they are (``tensor_type_is_dense_quant``).
_DENSE_TYPES = frozenset({GGML_TYPE_Q8_0, GGML_TYPE_Q4_K, GGML_TYPE_Q4_0})
#: Dense matrices the V4.1 grouped output kernels read only as Q8_0.
_Q8_ONLY_KINDS = frozenset({"attn_output_a.weight", "attn_output_b.weight"})
_DENSE_KINDS = frozenset(
    {
        "attn_q_a.weight",
        "attn_q_b.weight",
        "attn_kv.weight",
        "ffn_gate_shexp.weight",
        "ffn_up_shexp.weight",
        "ffn_down_shexp.weight",
    }
)
#: Routed-expert types ds4 loads (``tensor_is_routed_expert_type``).
_EXPERT_TYPES = frozenset(
    {
        GGML_TYPE_Q8_0,
        GGML_TYPE_IQ2_XXS,
        GGML_TYPE_Q2_K,
        GGML_TYPE_Q4_K,
        GGML_TYPE_Q5_K,
        GGML_TYPE_Q6_K,
        GGML_TYPE_MXFP4,
    }
)
#: GGUF expert kind -> the checkpoint's per-expert matrix (DeepSeek's naming).
_CHECKPOINT_EXPERT = {
    "ffn_gate_exps.weight": "w1",
    "ffn_up_exps.weight": "w3",
    "ffn_down_exps.weight": "w2",
}
#: ``Ds41ConversionSpec.expert_types`` values -> ggml type (what can be made
#: from the checkpoint's MXFP4 experts; IQ2_XXS needs the spec's imatrix).
_REQUANT_TARGETS = {"iq2_xxs": GGML_TYPE_IQ2_XXS, "q2_k": GGML_TYPE_Q2_K}
#: A source name prefix that reads the base checkpoint instead of the GGUF repo.
_BASE = "base:"

_COPY = "copy"
_Q8_TO_F16 = "q8_to_f16"
_F32_TO_F16 = "f32_to_f16"
_ENGRAM = "engram"
_ONES_F32 = "ones_f32"
#: Ops run by :class:`Ds4Quantizer` (DwarfStar's C quantizers).
_BF16_TO_F16 = "bf16_to_f16"
_BF16_TO_Q8_0 = "bf16_to_q8_0"
_MXFP4_TO = "mxfp4_to_"


@dataclass(frozen=True)
class Ds41ConversionSpec:
    """Which unsloth files to convert, pinned to exact revisions.

    Attributes:
        repo_id: The unsloth GGUF repo.
        revision: Its commit, pinned so the planned layout can't drift.
        shard_files: The quant's shards, first shard first, *without* its
            Engram table shard.
        engram_file: The lossless MXFP8 Engram table.
        base_repo: The base model repo, for ``config.json``/``tokenizer.json``.
        base_revision: The base commit ds4 knows (``general.source.revision``).
        model_name: ``general.name`` of the output.
        quantization: ``deepseek41.quantization`` of the output.
        output_filename: The built file's name in the model directory.
        fallback_files: Shards of another quant in the same repo and revision.
            A non-expert tensor whose type ds4 can't load from *shard_files*
            is taken from here instead, if ds4 can load it from here.
        expert_types: Empty copies the quant's routed experts (ds4 must load
            their type). Otherwise ``(kind, type)`` pairs, e.g.
            ``("ffn_down_exps.weight", "q2_k")``, give every routed expert of
            that kind one type: a source tensor already of that type is
            copied, any other is quantized to it from the base checkpoint's
            native MXFP4 experts with DwarfStar's own C code. One type per
            kind in every layer, because DwarfStar's SSD-streaming expert
            cache holds one expert size, and a layer of another size
            bypasses it (doc/DS4_BACKEND.md §3).
        imatrix_file: An imatrix GGUF in the repo that weights the experts
            quantized for *expert_types* (``blk.N.ffn_*_exps.weight.in_sum2``),
            or ``""``. IQ2_XXS needs one.
        calibration: ``deepseek41.calibration`` of the output.
    """

    repo_id: str
    revision: str
    shard_files: tuple[str, ...]
    engram_file: str
    base_repo: str
    base_revision: str
    model_name: str
    quantization: str
    output_filename: str
    fallback_files: tuple[str, ...] = ()
    expert_types: tuple[tuple[str, str], ...] = ()
    imatrix_file: str = ""
    calibration: str = "native MXFP4"


#: unsloth's UD-Q4_K_XL of DeepSeek-V4.1-Flash-1214 (the 2026-12-15 files).
UNSLOTH_DS41_1214_Q4_SPEC = Ds41ConversionSpec(
    repo_id="unsloth/DeepSeek-V4.1-Flash-1214-GGUF",
    revision="d84dcdef7b153330554f89c54070152486b12b8f",
    shard_files=tuple(
        f"UD-Q4_K_XL/DeepSeek-V4.1-Flash-1214-UD-Q4_K_XL-{i:05d}-of-00009.gguf"
        for i in (1, 2, 3, 4, 5, 6, 7, 9)
    ),
    engram_file="engram/DeepSeek-V4.1-Flash-1214-engram-MXFP8.gguf_file",
    base_repo="deepseek-ai/DeepSeek-V4.1-Flash-1214",
    base_revision="8108c1f477ea07125394e8be834696f6f9b13cfe",
    model_name="DeepSeek V4.1 Flash 1214",
    quantization="unsloth UD-Q4_K_XL: native MXFP4 gate/up/down; Q8_0 attention/shared/head",
    output_filename="DeepSeek-V4.1-Flash-1214-UD-Q4_K_XL-ds4.gguf",
)

#: unsloth's UD-Q8_K_XL: MXFP4 experts and BF16 everything else. ds4 loads no
#: BF16 matrix, so the dense ones become Q8_0 and the small ones F16, both made
#: by DwarfStar's quantizer: that is DwarfStar's own reference recipe, and the
#: Q8_0 bytes equal those in the UD-Q4_K_XL file (doc/DS4_BACKEND.md §3).
UNSLOTH_DS41_1214_Q8_SPEC = Ds41ConversionSpec(
    repo_id=UNSLOTH_DS41_1214_Q4_SPEC.repo_id,
    revision=UNSLOTH_DS41_1214_Q4_SPEC.revision,
    shard_files=tuple(
        f"UD-Q8_K_XL/DeepSeek-V4.1-Flash-1214-UD-Q8_K_XL-{i:05d}-of-00009.gguf"
        for i in (1, 2, 3, 4, 5, 6, 7, 9)
    ),
    engram_file=UNSLOTH_DS41_1214_Q4_SPEC.engram_file,
    base_repo=UNSLOTH_DS41_1214_Q4_SPEC.base_repo,
    base_revision=UNSLOTH_DS41_1214_Q4_SPEC.base_revision,
    model_name=UNSLOTH_DS41_1214_Q4_SPEC.model_name,
    quantization="unsloth UD-Q8_K_XL: native MXFP4 gate/up/down; Q8_0 attention/shared/head "
    "and F16 small matrices from BF16",
    output_filename="DeepSeek-V4.1-Flash-1214-UD-Q8_K_XL-ds4.gguf",
)

#: unsloth's UD-Q2_K_XL, adapted to what DwarfStar runs. ds4 has no kernels for
#: most of its expert types (IQ2_XS, IQ2_S, IQ3_XXS, IQ3_S), its SSD-streaming
#: V4.1 path serves 2-bit experts only as IQ2_XXS gate/up with Q2_K down, and
#: its expert cache holds one expert size. So the experts follow DwarfStar's own
#: Q2 recipe: unsloth's IQ2_XXS gate/up tensors are kept, every other expert is
#: quantized from the checkpoint's native MXFP4 with unsloth's own imatrix. Its
#: Q8_0 and BF16 dense tensors are kept; its few Q6_K ones come from the
#: UD-Q4_K_XL shards' Q8_0.
UNSLOTH_DS41_1214_Q2_SPEC = Ds41ConversionSpec(
    repo_id=UNSLOTH_DS41_1214_Q4_SPEC.repo_id,
    revision=UNSLOTH_DS41_1214_Q4_SPEC.revision,
    shard_files=tuple(
        f"UD-Q2_K_XL/DeepSeek-V4.1-Flash-1214-UD-Q2_K_XL-{i:05d}-of-00007.gguf"
        for i in (1, 2, 3, 4, 5, 6)
    ),
    engram_file=UNSLOTH_DS41_1214_Q4_SPEC.engram_file,
    base_repo=UNSLOTH_DS41_1214_Q4_SPEC.base_repo,
    base_revision=UNSLOTH_DS41_1214_Q4_SPEC.base_revision,
    model_name=UNSLOTH_DS41_1214_Q4_SPEC.model_name,
    quantization="unsloth UD-Q2_K_XL for ds4: IQ2_XXS gate/up; Q2_K down; "
    "Q8_0 attention/shared/head",
    output_filename="DeepSeek-V4.1-Flash-1214-UD-Q2_K_XL-ds4.gguf",
    fallback_files=UNSLOTH_DS41_1214_Q4_SPEC.shard_files,
    expert_types=(
        ("ffn_gate_exps.weight", "iq2_xxs"),
        ("ffn_up_exps.weight", "iq2_xxs"),
        ("ffn_down_exps.weight", "q2_k"),
    ),
    imatrix_file="imatrix_unsloth.gguf_file",
    calibration="unsloth imatrix",
)


@dataclass(frozen=True)
class ConversionProgress:
    """A conversion progress report.

    Attributes:
        done_bytes: Output bytes written so far, including resumed ones.
        total_bytes: The output's final size.
        bytes_per_second: Recent write speed, ``0.0`` until measurable.
    """

    done_bytes: int
    total_bytes: int
    bytes_per_second: float


@dataclass(frozen=True)
class _Item:
    out_offset: int
    out_bytes: int
    op: str
    source: str
    src_start: int
    src_end: int
    # Kept out of repr: the resume journal's signature hashes repr(items), and
    # the fields below are zero for every UD-Q4_K_XL item, so a Q4 conversion
    # started before they existed still resumes (see _signature).
    aux_start: int = field(default=0, repr=False)
    aux_end: int = field(default=0, repr=False)
    imatrix_start: int = field(default=0, repr=False)
    imatrix_end: int = field(default=0, repr=False)
    row_values: int = field(default=0, repr=False)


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


def _q8_0_to_f16(src: bytes) -> bytes:
    unpack = struct.Struct("<e32b").unpack_from
    pack = struct.Struct("<32e").pack
    out = bytearray()
    for off in range(0, len(src), 34):
        block = unpack(src, off)
        d = block[0]
        out += pack(*[d * q for q in block[1:]])
    return bytes(out)


def _f32_to_f16(src: bytes) -> bytes:
    n = len(src) // 4
    return struct.pack(f"<{n}e", *struct.unpack(f"<{n}f", src))


def _engram_rows(src: bytes) -> bytes:
    """unsloth rows (8 x [scale, 32 x e4m3]) -> ds4 rows (256 x e4m3, 8 x scale)."""
    rows = len(src) // _ENGRAM_ROW_BYTES
    out = bytearray(len(src))
    step = _ENGRAM_ROW_BYTES
    for b in range(_ENGRAM_BLOCKS_PER_ROW):
        base = b * _ENGRAM_BLOCK
        out[256 + b :: step] = src[base::step]
        for j in range(32):
            out[b * 32 + j :: step] = src[base + 1 + j :: step]
    if len(out) != rows * step:
        raise ValueError("partial Engram row")
    return bytes(out)


def _ones_f32(nbytes: int) -> bytes:
    return struct.pack("<f", 1.0) * (nbytes // 4)


def _align(n: int) -> int:
    return (n + DS4_ALIGNMENT - 1) // DS4_ALIGNMENT * DS4_ALIGNMENT


@dataclass(frozen=True)
class _Part:
    """One expert's matrix in the base checkpoint: its codes, scales and imatrix row."""

    source: str
    codes_start: int
    codes_end: int
    scales_start: int
    scales_end: int
    imatrix_start: int
    imatrix_end: int


@dataclass(frozen=True)
class _OutTensor:
    name: str
    dims: tuple[int, ...]
    ggml_type: int
    op: str
    source: str
    src_offset: int
    src_bytes: int
    row_values: int = 0
    parts: tuple[_Part, ...] = ()


def _signature(header: bytes, items: tuple[_Item, ...]) -> str:
    extra = b"".join(
        repr(
            (i, item.aux_start, item.aux_end, item.imatrix_start, item.imatrix_end, item.row_values)
        ).encode()
        for i, item in enumerate(items)
        if item.row_values
    )
    return hashlib.sha256(header + repr(items).encode() + extra).hexdigest()


class Ds41UnslothConverter:
    """Streams an unsloth DeepSeek V4.1 Flash quant from Hugging Face into one ds4 GGUF.

    Plan once (:meth:`plan`, which reads only headers and two small JSON
    files), then :meth:`run`, which may be called again after an interruption
    to resume. The output appears at *output* only once every byte is written;
    until then it lives at ``<output>.partial`` beside a ``.journal`` file.
    """

    __spec: Ds41ConversionSpec
    __output: Path
    __token: str | None
    __workers: int
    __opener: SourceOpener
    __quantizer: Ds4Quantizer | None
    __files: dict[str, ByteSource]
    __checkpoint: dict[str, str] | None
    __checkpoint_headers: dict[str, dict[str, SafetensorsTensor]]
    __imatrix: GgufHeader | None
    __header: bytes
    __items: tuple[_Item, ...]
    __total: int

    def __init__(
        self,
        spec: Ds41ConversionSpec,
        output: Path,
        *,
        token: str | None = None,
        workers: int = 8,
        opener: SourceOpener | None = None,
        quantizer: Ds4Quantizer | None = None,
    ) -> None:
        """Prepare a converter; nothing is fetched until :meth:`plan`.

        Args:
            spec (Ds41ConversionSpec): The files to convert.
            output (Path): Where the finished ds4 GGUF goes.
            token (str | None): Hugging Face token, for gated repos.
            workers (int): Parallel range requests.
            opener (SourceOpener | None): Opens each source file; ``None``
                reads Hugging Face over HTTP range requests.
            quantizer (Ds4Quantizer | None): DwarfStar's C quantizers, needed
                only when the plan converts BF16 or requantizes experts
                (:attr:`needs_quantizer`).
        """
        self.__spec = spec
        self.__output = output
        self.__token = token
        self.__workers = max(1, workers)
        self.__opener = opener if opener is not None else self.__open_remote
        self.__quantizer = quantizer
        self.__files = {}
        self.__checkpoint = None
        self.__checkpoint_headers = {}
        self.__imatrix = None
        self.__header = b""
        self.__items = ()
        self.__total = 0

    @property
    def total_bytes(self) -> int:
        """int: The output's size once planned, else ``0``."""
        return self.__total

    @property
    def header(self) -> bytes:
        """bytes: The output's GGUF header (padded) once planned, else empty."""
        return self.__header

    @property
    def needs_quantizer(self) -> bool:
        """bool: Whether the planned conversion runs DwarfStar's C quantizers."""
        return any(item.row_values for item in self.__items)

    def __open_remote(self, repo: str, filename: str, revision: str) -> ByteSource:
        return _RemoteFile(repo, filename, revision, self.__token)

    def __file(self, repo: str, filename: str, revision: str) -> ByteSource:
        key = f"{repo}/{filename}"
        if key not in self.__files:
            self.__files[key] = self.__opener(repo, filename, revision)
        return self.__files[key]

    def __source(self, source: str) -> ByteSource:
        spec = self.__spec
        if source.startswith(_BASE):
            return self.__file(spec.base_repo, source[len(_BASE) :], spec.base_revision)
        return self.__file(spec.repo_id, source, spec.revision)

    def __checkpoint_tensor(self, name: str) -> tuple[str, SafetensorsTensor]:
        """Locate *name* in the base checkpoint's safetensors files."""
        if self.__checkpoint is None:
            index = self.__json("model.safetensors.index.json").get("weight_map")
            if not isinstance(index, dict):
                raise ValueError("the base checkpoint has no safetensors weight_map")
            self.__checkpoint = {str(k): str(v) for k, v in index.items()}
        filename = self.__checkpoint.get(name)
        if filename is None:
            raise ValueError(f"the base checkpoint has no tensor {name}")
        if filename not in self.__checkpoint_headers:
            f = self.__source(_BASE + filename)
            self.__checkpoint_headers[filename] = read_safetensors_header(self.__fetch_upto(f))
        tensor = self.__checkpoint_headers[filename].get(name)
        if tensor is None:
            raise ValueError(f"{filename} has no tensor {name}")
        return filename, tensor

    def __json(self, filename: str) -> dict[str, object]:
        spec = self.__spec
        f = self.__file(spec.base_repo, filename, spec.base_revision)
        loaded = json.loads(f.fetch(0, f.size))
        if not isinstance(loaded, dict):
            raise ValueError(f"{filename} is not a JSON object")
        return loaded

    def __fetch_upto(self, f: ByteSource) -> Callable[[int, int], bytes]:
        def fetch(start: int, end: int) -> bytes:
            return f.fetch(start, end)

        return fetch

    def plan(self) -> int:
        """Read the source headers and lay out the output.

        Returns:
            int: The output's size in bytes.

        Raises:
            ValueError: If the sources don't have the expected layout.
        """
        spec = self.__spec
        headers: list[tuple[str, GgufHeader]] = []
        for name in spec.shard_files:
            f = self.__file(spec.repo_id, name, spec.revision)
            headers.append((name, read_gguf_header(self.__fetch_upto(f))))
        fallbacks: dict[str, tuple[str, GgufTensor, int]] = {}
        for name in spec.fallback_files:
            f = self.__file(spec.repo_id, name, spec.revision)
            header = read_gguf_header(self.__fetch_upto(f))
            for t in header.tensors:
                fallbacks[t.name] = (name, t, header.data_start)
        engram_f = self.__file(spec.repo_id, spec.engram_file, spec.revision)
        engram_header = read_gguf_header(self.__fetch_upto(engram_f))
        self.__imatrix = None
        if spec.imatrix_file:
            imatrix_f = self.__file(spec.repo_id, spec.imatrix_file, spec.revision)
            self.__imatrix = read_gguf_header(self.__fetch_upto(imatrix_f))
        config = self.__json("config.json")
        tokenizer = self.__json("tokenizer.json")

        first = headers[0][1].metadata
        if first.get("general.architecture") != "deepseek41":
            raise ValueError("not a DeepSeek V4.1 GGUF")
        sources: dict[str, tuple[str, GgufTensor, int]] = {}
        for name, header in headers:
            for t in header.tensors:
                sources[t.name] = (name, t, header.data_start)
        text = config.get("text_config")
        if not isinstance(text, dict):
            raise ValueError("config.json has no text_config")
        tensors = self.__plan_tensors(sources, fallbacks, engram_header, text)
        metadata = self.__metadata(first, config, text, tokenizer)
        self.__header, self.__items, self.__total = self.__layout(metadata, tensors)
        return self.__total

    def __plan_tensors(
        self,
        sources: dict[str, tuple[str, GgufTensor, int]],
        fallbacks: dict[str, tuple[str, GgufTensor, int]],
        engram_header: GgufHeader,
        text: dict[str, object],
    ) -> list[_OutTensor]:
        used: set[str] = set()
        out: list[_OutTensor] = []

        def take(name: str, *, as_name: str | None = None) -> None:
            if name not in sources:
                raise ValueError(f"source has no tensor {name}")
            used.add(name)
            kind = name.split(".", 2)[2] if name.startswith("blk.") else name
            slot = _slot(name, kind)
            wanted = dict(self.__spec.expert_types).get(kind) if slot == "expert" else None
            if wanted is not None:
                target = _REQUANT_TARGETS.get(wanted)
                if target is None:
                    raise ValueError(f"unknown expert type {wanted!r}")
                file, t, data_start = sources[name]
                if t.ggml_type == target:
                    out.append(
                        _OutTensor(
                            name, t.dims, target, _COPY, file, data_start + t.offset, t.nbytes
                        )
                    )
                else:
                    out.append(self.__requant_expert(name, kind, t, wanted))
                return
            candidates = [sources[name]]
            if name in fallbacks and slot != "expert":
                candidates.append(fallbacks[name])
            for file, t, data_start in candidates:
                planned = _op_for(slot, t.ggml_type)
                if planned is None:
                    continue
                op, out_type = planned
                row_values = t.dims[0] if op in (_BF16_TO_F16, _BF16_TO_Q8_0) else 0
                out.append(
                    _OutTensor(
                        as_name or name,
                        t.dims,
                        out_type,
                        op,
                        file,
                        data_start + t.offset,
                        t.nbytes,
                        row_values,
                    )
                )
                return
            t = sources[name][1]
            raise ValueError(
                f"{name}: DwarfStar can't load ggml type {t.ggml_type} here, and no source "
                "has it in a type it can"
            )

        for name in ("token_embd.weight", "output_norm.weight", "output.weight"):
            take(name)
        n_layers = _int(text, "num_hidden_layers")
        for il in range(n_layers):
            prefix = f"blk.{il}."
            for kind in _LAYER_ORDER:
                if kind == "engram_q_norm.weight":
                    gate = prefix + "engram_gate.weight"
                    if gate in sources:
                        take(gate, as_name=prefix + kind)
                        g = sources[gate][1]
                        if g.ggml_type != GGML_TYPE_F32:
                            raise ValueError(f"{gate} must be F32")
                        out.append(
                            _OutTensor(
                                prefix + "engram_k_norm.weight",
                                g.dims,
                                GGML_TYPE_F32,
                                _ONES_F32,
                                "",
                                0,
                                g.nbytes,
                            )
                        )
                    continue
                if kind == "engram_k_norm.weight":
                    continue
                if prefix + kind in sources:
                    take(prefix + kind)

        for il in range(n_layers):
            types = {
                t.name.rsplit(".", 2)[-2]: t.ggml_type
                for t in out
                if t.name in (f"blk.{il}.ffn_gate_exps.weight", f"blk.{il}.ffn_up_exps.weight")
            }
            if len(set(types.values())) > 1:
                raise ValueError(f"layer {il}: gate and up experts would differ in type")

        leftovers = set(sources) - used - {"per_layer_token_embd.weight"}
        if leftovers:
            raise ValueError(f"unplanned source tensors: {sorted(leftovers)[:8]}")

        table = [t for t in engram_header.tensors if t.name == "per_layer_token_embd.weight"]
        if len(table) != 1 or table[0].ggml_type != GGML_TYPE_MXFP8_UNSLOTH:
            raise ValueError("the Engram file has no MXFP8 per_layer_token_embd")
        layers = _int_list(text, "engram_layer_ids")
        rows = _int_list(text, "engram_num_embeddings")
        if table[0].dims != (256, sum(rows)):
            raise ValueError(f"Engram table shape {table[0].dims} != (256, {sum(rows)})")
        offset = engram_header.data_start + table[0].offset
        for layer, n in zip(layers, rows, strict=True):
            size = n * _ENGRAM_ROW_BYTES
            out.append(
                _OutTensor(
                    f"blk.{layer}.engram_embd.weight",
                    (_ENGRAM_ROW_BYTES, n),
                    GGML_TYPE_I8,
                    _ENGRAM,
                    self.__spec.engram_file,
                    offset,
                    size,
                )
            )
            offset += size
        return out

    def __requant_expert(self, name: str, kind: str, t: GgufTensor, wanted: str) -> _OutTensor:
        """Plan *name* as *wanted*, made from the checkpoint's MXFP4 experts."""
        target = _REQUANT_TARGETS[wanted]
        if target == GGML_TYPE_IQ2_XXS and not self.__spec.imatrix_file:
            raise ValueError(f"{name}: IQ2_XXS needs an imatrix (imatrix_file)")
        if len(t.dims) != 3:
            raise ValueError(f"{name}: expected a [cols, rows, experts] tensor")
        cols, rows, experts = t.dims
        layer = name.split(".")[1]
        matrix = _CHECKPOINT_EXPERT[kind]
        imatrix_base = 0
        if self.__imatrix is not None:
            sums = [x for x in self.__imatrix.tensors if x.name == name + ".in_sum2"]
            if (
                len(sums) != 1
                or sums[0].ggml_type != GGML_TYPE_F32
                or sums[0].dims
                != (
                    cols,
                    experts,
                )
            ):
                raise ValueError(f"the imatrix has no F32 [{cols}, {experts}] {name}.in_sum2")
            imatrix_base = self.__imatrix.data_start + sums[0].offset
        parts: list[_Part] = []
        for e in range(experts):
            stem = f"layers.{layer}.ffn.experts.{e}.{matrix}"
            codes_file, codes = self.__checkpoint_tensor(stem + ".weight")
            scales_file, scales = self.__checkpoint_tensor(stem + ".scale")
            if codes.dtype != "I8" or codes.shape != (rows, cols // 2):
                raise ValueError(f"{stem}.weight is {codes.dtype} {codes.shape}, not MXFP4 codes")
            if scales.dtype != "F8_E8M0" or scales.shape != (rows, cols // 32):
                raise ValueError(f"{stem}.scale is {scales.dtype} {scales.shape}, not E8M0")
            if codes_file != scales_file:
                raise ValueError(f"{stem}: codes and scales are in different files")
            imatrix = (imatrix_base + e * cols * 4, imatrix_base + (e + 1) * cols * 4)
            parts.append(
                _Part(
                    _BASE + codes_file,
                    codes.start,
                    codes.end,
                    scales.start,
                    scales.end,
                    *(imatrix if imatrix_base else (0, 0)),
                )
            )
        op = _MXFP4_TO + wanted
        return _OutTensor(name, t.dims, target, op, "", 0, 0, row_values=cols, parts=tuple(parts))

    def __metadata(
        self,
        first: dict[str, object],
        config: dict[str, object],
        text: dict[str, object],
        tokenizer: dict[str, object],
    ) -> list[bytes]:
        spec = self.__spec
        tokens = first.get("tokenizer.ggml.tokens")
        merges = first.get("tokenizer.ggml.merges")
        if not isinstance(tokens, list) or not isinstance(merges, list):
            raise ValueError("source GGUF has no tokenizer arrays")
        added = tokenizer.get("added_tokens")
        if not isinstance(added, list):
            raise ValueError("tokenizer.json has no added_tokens")
        special = {int(a["id"]) for a in added if isinstance(a, dict) and a.get("special") is True}
        token_type: list[object] = [3 if i in special else 1 for i in range(len(tokens))]
        token_map = [
            x & 0xFFFFFFFF
            for x in _obj_list(first, "deepseek41.engram.token_map")
            if isinstance(x, int)
        ]
        primes = list(_obj_list(first, "deepseek41.ple.head_vocab_sizes"))
        multipliers = list(_obj_list(first, "deepseek41.ple.layer_multipliers"))
        rope = text.get("rope_scaling")
        if not isinstance(rope, dict):
            raise ValueError("config.json has no rope_scaling")
        records = [
            encode_kv("general.architecture", GGUF_STRING, "deepseek41"),
            encode_kv("general.name", GGUF_STRING, spec.model_name),
            encode_kv(
                "general.source.url", GGUF_STRING, f"https://huggingface.co/{spec.base_repo}"
            ),
            encode_kv("general.source.revision", GGUF_STRING, spec.base_revision),
            encode_kv("general.alignment", GGUF_UINT32, DS4_ALIGNMENT),
            encode_kv(
                "deepseek41.config",
                GGUF_STRING,
                json.dumps(config, sort_keys=True, separators=(",", ":")),
            ),
            encode_kv("deepseek41.engram.encoding", GGUF_STRING, "e4m3_e8m0_32_row264"),
            encode_array(
                "deepseek41.engram.layer_ids",
                GGUF_UINT32,
                list(_int_list(text, "engram_layer_ids")),
            ),
            encode_array(
                "deepseek41.engram.rows",
                GGUF_UINT32,
                list(_int_list(text, "engram_num_embeddings")),
            ),
            encode_kv(
                "deepseek41.engram.compressed_vocab_size",
                GGUF_UINT32,
                _int(text, "engram_compressed_vocab_size"),
            ),
            encode_kv("deepseek41.engram.pad_id", GGUF_UINT32, _int(text, "engram_pad_token_id")),
            encode_array("deepseek41.engram.token_map", GGUF_UINT32, list(token_map)),
            encode_array("deepseek41.engram.primes", GGUF_UINT32, primes),
            encode_array("deepseek41.engram.multipliers", GGUF_UINT64, multipliers),
            encode_kv("tokenizer.ggml.model", GGUF_STRING, "gpt2"),
            encode_kv("tokenizer.ggml.pre", GGUF_STRING, "joyai-llm"),
            encode_array("tokenizer.ggml.tokens", GGUF_STRING, list(tokens)),
            encode_array("tokenizer.ggml.token_type", GGUF_INT32, token_type),
            encode_array("tokenizer.ggml.merges", GGUF_STRING, list(merges)),
            encode_kv("tokenizer.ggml.bos_token_id", GGUF_UINT32, _int(config, "bos_token_id")),
            encode_kv("tokenizer.ggml.eos_token_id", GGUF_UINT32, _int(config, "eos_token_id")),
            encode_kv("tokenizer.ggml.add_bos_token", GGUF_BOOL, True),
            encode_kv("tokenizer.ggml.add_eos_token", GGUF_BOOL, False),
        ]
        for key in (
            "vocab_size",
            "hidden_size",
            "moe_intermediate_size",
            "num_hidden_layers",
            "num_attention_heads",
            "num_key_value_heads",
            "head_dim",
            "qk_rope_head_dim",
            "q_lora_rank",
            "o_lora_rank",
            "o_groups",
            "n_routed_experts",
            "n_shared_experts",
            "num_experts_per_tok",
            "max_position_embeddings",
            "sliding_window",
            "index_n_heads",
            "index_head_dim",
            "index_topk",
            "candidate_source_layer_id",
            "candidate_topk_blocks",
            "candidate_block_size",
            "hc_mult",
            "hc_sinkhorn_iters",
            "rope_theta",
            "compress_rope_theta",
        ):
            records.append(encode_kv(f"deepseek41.{key}", GGUF_UINT32, _int(text, key)))
        for key in ("rms_norm_eps", "hc_eps", "swiglu_limit", "routed_scaling_factor"):
            records.append(encode_kv(f"deepseek41.{key}", GGUF_FLOAT32, _float(text, key)))
        for key in ("scoring_func", "hidden_act", "topk_method"):
            records.append(encode_kv(f"deepseek41.{key}", GGUF_STRING, str(text[key])))
        records.append(
            encode_kv("deepseek41.norm_topk_prob", GGUF_BOOL, bool(text["norm_topk_prob"]))
        )
        n_layers = _int(text, "num_hidden_layers")
        records.append(
            encode_array(
                "deepseek41.compress_ratios",
                GGUF_UINT32,
                list(_int_list(text, "compress_ratios")[:n_layers]),
            )
        )
        for key in ("kv_source_layer_ids", "index_source_layer_ids"):
            records.append(
                encode_array(f"deepseek41.{key}", GGUF_UINT32, list(_int_list(text, key)))
            )
        for key in ("factor", "beta_fast", "beta_slow", "original_max_position_embeddings"):
            records.append(
                encode_kv(f"deepseek41.rope_scaling.{key}", GGUF_FLOAT32, _float(rope, key))
            )
        records.append(encode_kv("deepseek41.quantization", GGUF_STRING, spec.quantization))
        records.append(encode_kv("deepseek41.calibration", GGUF_STRING, spec.calibration))
        return records

    def __layout(
        self, metadata: list[bytes], tensors: list[_OutTensor]
    ) -> tuple[bytes, tuple[_Item, ...], int]:
        header = bytearray(b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(metadata)))
        header += b"".join(metadata)
        offset = 0
        placed: list[tuple[_OutTensor, int, int]] = []
        for t in tensors:
            nbytes = tensor_nbytes(t.ggml_type, t.dims)
            name = t.name.encode("utf-8")
            header += struct.pack("<Q", len(name)) + name + struct.pack("<I", len(t.dims))
            header += struct.pack(f"<{len(t.dims)}Q", *t.dims)
            header += struct.pack("<IQ", t.ggml_type, offset)
            placed.append((t, offset, nbytes))
            offset += _align(nbytes)
        header += bytes(_align(len(header)) - len(header))
        data_start = len(header)
        items: list[_Item] = []
        for t, rel, nbytes in placed:
            items.extend(self.__chunks(t, data_start + rel, nbytes))
        return bytes(header), tuple(items), data_start + offset

    def __chunks(self, t: _OutTensor, out_offset: int, nbytes: int) -> list[_Item]:
        if t.op.startswith(_MXFP4_TO):
            per = nbytes // len(t.parts)
            return [
                _Item(
                    out_offset + e * per,
                    per,
                    t.op,
                    part.source,
                    part.codes_start,
                    part.codes_end,
                    part.scales_start,
                    part.scales_end,
                    part.imatrix_start,
                    part.imatrix_end,
                    t.row_values,
                )
                for e, part in enumerate(t.parts)
            ]
        if t.op in (_BF16_TO_F16, _BF16_TO_Q8_0):
            cols = t.row_values
            rows = t.src_bytes // (cols * 2)
            out_row = nbytes // rows
            per = max(1, _CHUNK // (cols * 2))
            return [
                _Item(
                    out_offset + r * out_row,
                    min(per, rows - r) * out_row,
                    t.op,
                    t.source,
                    t.src_offset + r * cols * 2,
                    t.src_offset + (r + min(per, rows - r)) * cols * 2,
                    row_values=cols,
                )
                for r in range(0, rows, per)
            ]
        if t.op == _COPY or t.op == _ENGRAM:
            unit = _ENGRAM_ROW_BYTES if t.op == _ENGRAM else 1
            step = _CHUNK // unit * unit
            return [
                _Item(
                    out_offset + i,
                    min(step, nbytes - i),
                    t.op,
                    t.source,
                    t.src_offset + i,
                    t.src_offset + i + min(step, nbytes - i),
                )
                for i in range(0, nbytes, step)
            ]
        if t.op == _ONES_F32:
            return [_Item(out_offset, nbytes, t.op, "", 0, 0)]
        if t.op == _Q8_TO_F16:
            # 32 values: 34 source bytes -> 64 output bytes.
            blocks = t.src_bytes // 34
            per = (_CHUNK // 64) // 32 * 32
            return [
                _Item(
                    out_offset + b * 64,
                    min(per, blocks - b) * 64,
                    t.op,
                    t.source,
                    t.src_offset + b * 34,
                    t.src_offset + (b + min(per, blocks - b)) * 34,
                )
                for b in range(0, blocks, per)
            ]
        if t.op == _F32_TO_F16:
            values = t.src_bytes // 4
            per = _CHUNK // 4
            return [
                _Item(
                    out_offset + v * 2,
                    min(per, values - v) * 2,
                    t.op,
                    t.source,
                    t.src_offset + v * 4,
                    t.src_offset + (v + min(per, values - v)) * 4,
                )
                for v in range(0, values, per)
            ]
        raise ValueError(f"unknown op {t.op}")

    def __produce(self, item: _Item) -> bytes:
        if item.op == _ONES_F32:
            return _ones_f32(item.out_bytes)
        source = self.__source(item.source)
        src = source.fetch(item.src_start, item.src_end)
        if item.row_values:
            data = self.__quantize(item, source, src)
        elif item.op == _COPY:
            data = src
        elif item.op == _ENGRAM:
            data = _engram_rows(src)
        elif item.op == _Q8_TO_F16:
            data = _q8_0_to_f16(src)
        else:
            data = _f32_to_f16(src)
        if len(data) != item.out_bytes:
            raise ValueError(f"{item.op} produced {len(data)} bytes, expected {item.out_bytes}")
        return data

    def __quantize(self, item: _Item, source: ByteSource, src: bytes) -> bytes:
        quantizer = self.__quantizer
        if quantizer is None:
            raise ValueError("this conversion needs DwarfStar's quantizers (libds4quants)")
        cols = item.row_values
        if item.op.startswith(_MXFP4_TO):
            scales = source.fetch(item.aux_start, item.aux_end)
            rows = len(scales) * 32 // cols
            target = _REQUANT_TARGETS[item.op[len(_MXFP4_TO) :]]
            imatrix: bytes | None = None
            if item.imatrix_end:
                spec = self.__spec
                imatrix = self.__file(spec.repo_id, spec.imatrix_file, spec.revision).fetch(
                    item.imatrix_start, item.imatrix_end
                )
                # An expert the calibration never routed to has an all-zero
                # row; weighting by it would zero every block's error term,
                # so it is quantized unweighted (all ones) instead.
                if not any(imatrix):
                    imatrix = struct.pack("<f", 1.0) * cols
            return quantizer.from_mxfp4(target, src, scales, rows, cols, imatrix)
        rows = len(src) // (cols * 2)
        target = GGML_TYPE_F16 if item.op == _BF16_TO_F16 else GGML_TYPE_Q8_0
        return quantizer.from_bf16(target, src, rows, cols)

    def run(
        self,
        progress: Callable[[ConversionProgress], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Path:
        """Convert, resuming an earlier partial run of the same plan.

        Args:
            progress (Callable[[ConversionProgress], None] | None): Called
                from a worker thread after each chunk.
            cancelled (Callable[[], bool] | None): Polled before each chunk;
                once it returns ``True`` the run stops and the journal keeps
                what was done.

        Returns:
            Path: The finished output.

        Raises:
            InterruptedError: If *cancelled* returned ``True`` before the end.
            OSError: If a source can't be read or the output written.
        """
        if not self.__items:
            self.plan()
        if self.__output.exists():
            return self.__output
        partial = Path(str(self.__output) + ".partial")
        journal = Path(str(self.__output) + ".journal")
        if self.needs_quantizer and self.__quantizer is None:
            raise ValueError("this conversion needs DwarfStar's quantizers (libds4quants)")
        signature = _signature(self.__header, self.__items)
        done: set[int] = set()
        if journal.exists() and partial.exists():
            state = json.loads(journal.read_text())
            if state.get("signature") == signature:
                done = {int(i) for i in state.get("done", [])}
        else:
            done = set()
        self.__output.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(partial, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if os.fstat(fd).st_size != self.__total:
                os.ftruncate(fd, self.__total)
            os.pwrite(fd, self.__header, 0)
            self.__run_items(fd, journal, signature, done, progress, cancelled)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(partial, self.__output)
        journal.unlink(missing_ok=True)
        return self.__output

    def __run_items(
        self,
        fd: int,
        journal: Path,
        signature: str,
        done: set[int],
        progress: Callable[[ConversionProgress], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> None:
        lock = threading.Lock()
        # The header and the alignment padding count as done from the start, so
        # the reported bytes end exactly at the file size.
        fixed = self.__total - sum(item.out_bytes for item in self.__items)
        done_bytes = fixed + sum(self.__items[i].out_bytes for i in done)
        window: list[tuple[float, int]] = [(time.monotonic(), done_bytes)]
        last_save = time.monotonic()

        def save() -> None:
            tmp = journal.with_suffix(".tmp")
            tmp.write_text(json.dumps({"signature": signature, "done": sorted(done)}))
            os.replace(tmp, journal)

        def work(index: int) -> None:
            nonlocal done_bytes, last_save
            if cancelled is not None and cancelled():
                raise InterruptedError("conversion cancelled")
            item = self.__items[index]
            os.pwrite(fd, self.__produce(item), item.out_offset)
            with lock:
                done.add(index)
                done_bytes += item.out_bytes
                now = time.monotonic()
                window.append((now, done_bytes))
                while len(window) > 2 and now - window[0][0] > 30.0:
                    window.pop(0)
                span = now - window[0][0]
                rate = (done_bytes - window[0][1]) / span if span > 1.0 else 0.0
                if now - last_save > _JOURNAL_EVERY_SECONDS:
                    os.fsync(fd)
                    save()
                    last_save = now
                snapshot = ConversionProgress(done_bytes, self.__total, rate)
            if progress is not None:
                progress(snapshot)

        todo = [i for i in range(len(self.__items)) if i not in done]
        try:
            with ThreadPoolExecutor(max_workers=self.__workers) as pool:
                futures: list[Future[None]] = [pool.submit(work, i) for i in todo]
                finished, _ = wait(futures, return_when=FIRST_EXCEPTION)
                for f in finished:
                    exc = f.exception()
                    if exc is not None:
                        for other in futures:
                            other.cancel()
                        raise exc
        finally:
            with lock:
                os.fsync(fd)
                save()


def _slot(name: str, kind: str) -> str:
    """Which of ds4's V4.1 layout rules (``weights_validate_layout``) *name* falls under."""
    if name == "token_embd.weight" or kind in _F16_KINDS:
        return "f16"
    if kind in _Q8_ONLY_KINDS:
        return "q8"
    if name == "output.weight" or kind in _DENSE_KINDS:
        return "dense"
    if kind in _CHECKPOINT_EXPERT:
        return "expert"
    return "plain"


def _op_for(slot: str, ggml_type: int) -> tuple[str, int] | None:
    """How a source of *ggml_type* becomes what *slot* needs, or ``None`` if it can't."""
    if slot == "f16":
        return {
            GGML_TYPE_F16: (_COPY, GGML_TYPE_F16),
            GGML_TYPE_Q8_0: (_Q8_TO_F16, GGML_TYPE_F16),
            GGML_TYPE_F32: (_F32_TO_F16, GGML_TYPE_F16),
            GGML_TYPE_BF16: (_BF16_TO_F16, GGML_TYPE_F16),
        }.get(ggml_type)
    if slot in ("q8", "dense"):
        if ggml_type == GGML_TYPE_Q8_0 or (slot == "dense" and ggml_type in _DENSE_TYPES):
            return _COPY, ggml_type
        if ggml_type == GGML_TYPE_BF16:
            return _BF16_TO_Q8_0, GGML_TYPE_Q8_0
        return None
    if slot == "expert":
        return (_COPY, ggml_type) if ggml_type in _EXPERT_TYPES else None
    return _COPY, ggml_type


def _int(d: dict[str, object], key: str) -> int:
    value = d.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"config value {key!r} is not a number")
    return int(value)


def _float(d: dict[str, object], key: str) -> float:
    value = d.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"config value {key!r} is not a number")
    return float(value)


def _int_list(d: dict[str, object], key: str) -> list[int]:
    value = d.get(key)
    if not isinstance(value, list) or not all(isinstance(v, int) for v in value):
        raise ValueError(f"config value {key!r} is not a list of integers")
    return [int(v) for v in value]


def _obj_list(d: dict[str, object], key: str) -> list[object]:
    value = d.get(key)
    if not isinstance(value, list):
        raise ValueError(f"GGUF value {key!r} is not an array")
    return list(value)
