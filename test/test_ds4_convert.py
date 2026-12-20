"""Ds41UnslothConverter on a tiny synthetic DeepSeek V4.1 model served from memory.

The real sources are ~500 GB on Hugging Face; the layout rules are the same at
any size, so these tests build a two-layer model with every kind of tensor the
converter treats differently (copied, Q8_0->F16, F32->F16, the folded Engram
gate, the MXFP8 Engram table) and check the ds4 file it writes byte by byte.
"""

from __future__ import annotations

import dataclasses
import json
import struct
from pathlib import Path

import pytest

from kodo.llms.ds4 import (
    ByteSource,
    Ds41ConversionSpec,
    Ds41UnslothConverter,
    GgufHeader,
    read_gguf_header,
)

_GGUF_STRING, _GGUF_ARRAY, _GGUF_UINT32, _GGUF_INT32, _GGUF_UINT64 = 8, 9, 4, 5, 10
_F32, _F16, _Q8_0, _I8, _MXFP4, _MXFP8 = 0, 1, 8, 24, 39, 43

_SPEC = Ds41ConversionSpec(
    repo_id="test/src-GGUF",
    revision="r1",
    shard_files=("Q/model-00001-of-00003.gguf", "Q/model-00003-of-00003.gguf"),
    engram_file="engram/table.gguf_file",
    base_repo="test/base",
    base_revision="b1",
    model_name="Test",
    quantization="test quant",
    output_filename="out.gguf",
)

_ENGRAM_ROWS = 3
_CONFIG: dict[str, object] = {
    "model_type": "deepseek_v41",
    "bos_token_id": 0,
    "eos_token_id": 1,
    "text_config": {
        "vocab_size": 4,
        "hidden_size": 32,
        "moe_intermediate_size": 32,
        "num_hidden_layers": 2,
        "num_attention_heads": 1,
        "num_key_value_heads": 1,
        "head_dim": 32,
        "qk_rope_head_dim": 8,
        "q_lora_rank": 2,
        "o_lora_rank": 2,
        "o_groups": 1,
        "n_routed_experts": 2,
        "n_shared_experts": 1,
        "num_experts_per_tok": 1,
        "max_position_embeddings": 1024,
        "sliding_window": 8,
        "index_n_heads": 1,
        "index_head_dim": 8,
        "index_topk": 4,
        "candidate_source_layer_id": 1,
        "candidate_topk_blocks": 4,
        "candidate_block_size": 2,
        "hc_mult": 4,
        "hc_sinkhorn_iters": 2,
        "rope_theta": 10000,
        "compress_rope_theta": 160000,
        "rms_norm_eps": 1e-20,
        "hc_eps": 1e-6,
        "swiglu_limit": 10.0,
        "routed_scaling_factor": 1.5,
        "scoring_func": "sqrtsoftplus",
        "hidden_act": "silu",
        "topk_method": "noaux_tc",
        "norm_topk_prob": True,
        "compress_ratios": [0, 1, 0],
        "kv_source_layer_ids": [1],
        "index_source_layer_ids": [1],
        "rope_scaling": {
            "factor": 16,
            "beta_fast": 32,
            "beta_slow": 1,
            "original_max_position_embeddings": 64,
        },
        "engram_layer_ids": [1],
        "engram_num_embeddings": [_ENGRAM_ROWS],
        "engram_compressed_vocab_size": 3,
        "engram_pad_token_id": 2,
    },
}
_TOKENIZER: dict[str, object] = {
    "added_tokens": [
        {"id": 0, "special": True},
        {"id": 3, "special": False},
    ]
}


def _string(value: str) -> bytes:
    data = value.encode()
    return struct.pack("<Q", len(data)) + data


def _kv(key: str, kind: int, value: object) -> bytes:
    head = _string(key) + struct.pack("<I", kind)
    if kind == _GGUF_STRING:
        return head + _string(str(value))
    return head + struct.pack({_GGUF_UINT32: "<I"}[kind], value)


def _arr(key: str, element: int, values: list[object]) -> bytes:
    head = _string(key) + struct.pack("<IIQ", _GGUF_ARRAY, element, len(values))
    if element == _GGUF_STRING:
        return head + b"".join(_string(str(v)) for v in values)
    fmt = {_GGUF_INT32: "i", _GGUF_UINT64: "Q", _GGUF_UINT32: "I"}[element]
    return head + struct.pack(f"<{len(values)}{fmt}", *values)


def _gguf(records: list[bytes], tensors: list[tuple[str, tuple[int, ...], int, bytes]]) -> bytes:
    """A GGUF v3 file with 32-byte alignment (llama.cpp's default)."""
    header = bytearray(b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(records)))
    header += b"".join(records)
    offset = 0
    data = bytearray()
    for name, dims, kind, payload in tensors:
        header += _string(name) + struct.pack("<I", len(dims))
        header += struct.pack(f"<{len(dims)}Q", *dims) + struct.pack("<IQ", kind, offset)
        data += payload + bytes(-len(payload) % 32)
        offset += len(payload) + (-len(payload) % 32)
    header += bytes(-len(header) % 32)
    return bytes(header + data)


def _q8_0(d: float, quants: list[int]) -> bytes:
    return struct.pack("<e32b", d, *quants)


def _f32(values: list[float]) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


class _MemSource:
    __data: bytes

    def __init__(self, data: bytes) -> None:
        self.__data = data

    @property
    def size(self) -> int:
        return len(self.__data)

    def fetch(self, start: int, end: int) -> bytes:
        return self.__data[start : min(end, len(self.__data))]


#: Distinct payloads, so a misplaced tensor can't pass by accident.
_TOKEN_EMBD = b"".join(_q8_0(0.5, [i - 16 + r for i in range(32)]) for r in range(4))
_HC_FN = _f32([0.25 * i for i in range(32 * 4)])
_ATTN_Q_A = b"".join(_q8_0(2.0, [(i * 3 + r) % 100 for i in range(32)]) for r in range(2))
_EXPERTS = bytes((i * 7) % 251 for i in range(17 * 4))
_ENGRAM_GATE = _f32([1.0 + i for i in range(32 * 4)])
_ENGRAM_KV = b"".join(_q8_0(0.125, [(-i) % 50 for i in range(32)]) for _ in range(3))


def _engram_row(row: int) -> tuple[bytes, bytes]:
    """One row as (256 E4M3 bytes, 8 E8M0 scales)."""
    values = bytes((row * 31 + i) % 126 for i in range(256))
    scales = bytes(120 + row + b for b in range(8))
    return values, scales


def _unsloth_engram_table() -> bytes:
    out = bytearray()
    for row in range(_ENGRAM_ROWS):
        values, scales = _engram_row(row)
        for b in range(8):
            out += bytes([scales[b]]) + values[b * 32 : (b + 1) * 32]
    return bytes(out)


def _sources() -> dict[str, bytes]:
    first = _gguf(
        [
            _kv("general.architecture", _GGUF_STRING, "deepseek41"),
            _arr("tokenizer.ggml.tokens", _GGUF_STRING, ["a", "b", "c", "d"]),
            _arr("tokenizer.ggml.merges", _GGUF_STRING, ["a b"]),
            _arr("deepseek41.engram.token_map", _GGUF_INT32, [0, 1, 2, 2]),
            _arr("deepseek41.ple.head_vocab_sizes", _GGUF_UINT64, [3]),
            _arr("deepseek41.ple.layer_multipliers", _GGUF_UINT64, [12345]),
        ],
        [
            ("token_embd.weight", (32, 4), _Q8_0, _TOKEN_EMBD),
            ("output_norm.weight", (32,), _F32, _f32([3.0] * 32)),
            ("output.weight", (32, 2), _Q8_0, _ATTN_Q_A),
            ("blk.0.hc_attn_fn.weight", (32, 4), _F32, _HC_FN),
            ("blk.0.attn_q_a.weight", (32, 2), _Q8_0, _ATTN_Q_A),
        ],
    )
    last = _gguf(
        [],
        [
            ("blk.0.ffn_gate_exps.weight", (32, 2, 2), _MXFP4, _EXPERTS),
            ("blk.1.engram_gate.weight", (32, 4), _F32, _ENGRAM_GATE),
            ("blk.1.engram_kv.weight", (32, 3), _Q8_0, _ENGRAM_KV),
            # The quant's own re-quantized table: never copied.
            ("per_layer_token_embd.weight", (32, 1), _Q8_0, _q8_0(1.0, [1] * 32)),
        ],
    )
    engram = _gguf(
        [], [("per_layer_token_embd.weight", (256, _ENGRAM_ROWS), _MXFP8, _unsloth_engram_table())]
    )
    return {
        f"{_SPEC.repo_id}/{_SPEC.shard_files[0]}": first,
        f"{_SPEC.repo_id}/{_SPEC.shard_files[1]}": last,
        f"{_SPEC.repo_id}/{_SPEC.engram_file}": engram,
        f"{_SPEC.base_repo}/config.json": json.dumps(_CONFIG).encode(),
        f"{_SPEC.base_repo}/tokenizer.json": json.dumps(_TOKENIZER).encode(),
    }


def _opener(files: dict[str, bytes]):  # noqa: ANN202 - a SourceOpener
    def open_source(repo: str, filename: str, revision: str) -> ByteSource:
        return _MemSource(files[f"{repo}/{filename}"])

    return open_source


def _convert(tmp_path: Path) -> tuple[GgufHeader, bytes]:
    out = tmp_path / "out.gguf"
    Ds41UnslothConverter(_SPEC, out, opener=_opener(_sources())).run()
    data = out.read_bytes()
    return read_gguf_header(lambda s, e: data[s:e]), data


def _tensor(header: GgufHeader, data: bytes, name: str) -> tuple[int, bytes]:
    t = next(t for t in header.tensors if t.name == name)
    start = header.data_start + t.offset
    return t.ggml_type, data[start : start + t.nbytes]


def test_writes_ds4s_tensor_set_in_ds4s_order(tmp_path: Path) -> None:
    header, _ = _convert(tmp_path)
    assert [t.name for t in header.tensors] == [
        "token_embd.weight",
        "output_norm.weight",
        "output.weight",
        "blk.0.hc_attn_fn.weight",
        "blk.0.attn_q_a.weight",
        "blk.0.ffn_gate_exps.weight",
        "blk.1.engram_q_norm.weight",
        "blk.1.engram_k_norm.weight",
        "blk.1.engram_kv.weight",
        "blk.1.engram_embd.weight",
    ]


def test_every_tensor_starts_on_a_16_kib_page(tmp_path: Path) -> None:
    header, data = _convert(tmp_path)
    assert header.metadata["general.alignment"] == 16384
    assert header.data_start % 16384 == 0
    assert all(t.offset % 16384 == 0 for t in header.tensors)
    last = header.tensors[-1]
    assert len(data) == header.data_start + last.offset + -(-last.nbytes // 16384) * 16384


def test_quantized_matrices_and_experts_are_copied_byte_for_byte(tmp_path: Path) -> None:
    header, data = _convert(tmp_path)
    assert _tensor(header, data, "blk.0.attn_q_a.weight") == (_Q8_0, _ATTN_Q_A)
    assert _tensor(header, data, "blk.0.ffn_gate_exps.weight") == (_MXFP4, _EXPERTS)
    assert _tensor(header, data, "output.weight") == (_Q8_0, _ATTN_Q_A)


def test_ds4s_f16_tensors_are_dequantized_from_q8_0(tmp_path: Path) -> None:
    header, data = _convert(tmp_path)
    kind, raw = _tensor(header, data, "token_embd.weight")
    assert kind == _F16
    expected = [0.5 * (i - 16 + r) for r in range(4) for i in range(32)]
    assert list(struct.unpack(f"<{len(expected)}e", raw)) == expected


def test_ds4s_f16_tensors_are_narrowed_from_f32(tmp_path: Path) -> None:
    header, data = _convert(tmp_path)
    kind, raw = _tensor(header, data, "blk.0.hc_attn_fn.weight")
    assert kind == _F16
    assert list(struct.unpack("<128e", raw)) == [0.25 * i for i in range(128)]


def test_the_folded_engram_gate_becomes_q_norm_with_an_all_ones_k_norm(tmp_path: Path) -> None:
    """ds4 multiplies q_norm * k_norm in its kernel, so gate * 1 is the same product."""
    header, data = _convert(tmp_path)
    assert _tensor(header, data, "blk.1.engram_q_norm.weight") == (_F32, _ENGRAM_GATE)
    assert _tensor(header, data, "blk.1.engram_k_norm.weight") == (_F32, _f32([1.0] * 128))


def test_engram_rows_are_repacked_as_values_then_scales(tmp_path: Path) -> None:
    header, data = _convert(tmp_path)
    kind, raw = _tensor(header, data, "blk.1.engram_embd.weight")
    assert kind == _I8
    assert raw == b"".join(b"".join(_engram_row(r)) for r in range(_ENGRAM_ROWS))
    t = next(t for t in header.tensors if t.name == "blk.1.engram_embd.weight")
    assert t.dims == (264, _ENGRAM_ROWS)


def test_metadata_uses_ds4s_config_derived_keys(tmp_path: Path) -> None:
    header, _ = _convert(tmp_path)
    md = header.metadata
    assert md["general.architecture"] == "deepseek41"
    assert md["general.source.revision"] == _SPEC.base_revision
    assert md["deepseek41.num_hidden_layers"] == 2
    assert md["deepseek41.compress_ratios"] == [0, 1]
    assert md["deepseek41.engram.encoding"] == "e4m3_e8m0_32_row264"
    assert md["deepseek41.engram.rows"] == [_ENGRAM_ROWS]
    assert md["deepseek41.engram.primes"] == [3]
    assert md["deepseek41.engram.multipliers"] == [12345]
    assert md["deepseek41.engram.token_map"] == [0, 1, 2, 2]
    assert md["deepseek41.quantization"] == "test quant"
    assert json.loads(str(md["deepseek41.config"])) == _CONFIG


def test_token_types_mark_only_the_tokenizers_special_tokens(tmp_path: Path) -> None:
    header, _ = _convert(tmp_path)
    assert header.metadata["tokenizer.ggml.token_type"] == [3, 1, 1, 1]
    assert header.metadata["tokenizer.ggml.tokens"] == ["a", "b", "c", "d"]


def test_a_cancelled_run_resumes_to_the_same_file(tmp_path: Path) -> None:
    files = _sources()
    reference = tmp_path / "ref.gguf"
    Ds41UnslothConverter(_SPEC, reference, opener=_opener(files)).run()

    out = tmp_path / "out.gguf"
    calls = [0]

    def cancel_after_three() -> bool:
        calls[0] += 1
        return calls[0] > 3

    with pytest.raises(InterruptedError):
        Ds41UnslothConverter(_SPEC, out, opener=_opener(files), workers=1).run(
            cancelled=cancel_after_three
        )
    assert not out.exists()
    assert Path(f"{out}.partial").exists()
    assert Path(f"{out}.journal").exists()

    Ds41UnslothConverter(_SPEC, out, opener=_opener(files)).run()
    assert out.read_bytes() == reference.read_bytes()
    assert not Path(f"{out}.journal").exists()


def test_progress_reaches_the_planned_total(tmp_path: Path) -> None:
    converter = Ds41UnslothConverter(_SPEC, tmp_path / "out.gguf", opener=_opener(_sources()))
    total = converter.plan()
    seen: list[int] = []
    converter.run(progress=lambda p: seen.append(p.done_bytes))
    assert seen and max(seen) == total == (tmp_path / "out.gguf").stat().st_size


def test_a_source_tensor_with_no_place_in_the_layout_is_refused(tmp_path: Path) -> None:
    files = _sources()
    files[f"{_SPEC.repo_id}/{_SPEC.shard_files[1]}"] = _gguf(
        [], [("blk.0.mystery.weight", (32,), _F32, _f32([0.0] * 32))]
    )
    converter = Ds41UnslothConverter(_SPEC, tmp_path / "out.gguf", opener=_opener(files))
    with pytest.raises(ValueError, match="source has no tensor|unplanned source tensors"):
        converter.plan()


# ---------------------------------------------------------------------------
# Quants ds4 can't load as they are: BF16, Q6_K dense, other expert types
# ---------------------------------------------------------------------------

_BF16, _Q6_K, _IQ2_XXS, _IQ3_XXS, _Q2_K = 30, 14, 16, 18, 10


def _bf16(values: list[float]) -> bytes:
    """BF16 is the top half of an F32."""
    raw = _f32(values)
    return b"".join(raw[i + 2 : i + 4] for i in range(0, len(raw), 4))


class _FakeQuantizer:
    """Stands in for libds4quants: records each call, returns recognizable bytes."""

    def __init__(self) -> None:
        self.mxfp4_calls: list[tuple[int, bytes, bytes, int, int, bytes | None]] = []

    def from_bf16(self, ggml_type: int, src: bytes, rows: int, cols: int) -> bytes:
        if ggml_type == _F16:
            n = rows * cols
            values = struct.unpack(
                f"<{n}f", b"".join(b"\0\0" + src[i : i + 2] for i in range(0, len(src), 2))
            )
            return struct.pack(f"<{n}e", *values)
        assert ggml_type == _Q8_0
        return bytes([0x51]) * (rows * cols // 32 * 34)

    def from_mxfp4(
        self,
        ggml_type: int,
        codes: bytes,
        scales: bytes,
        rows: int,
        cols: int,
        imatrix: bytes | None = None,
    ) -> bytes:
        self.mxfp4_calls.append((ggml_type, codes, scales, rows, cols, imatrix))
        block = {_Q2_K: 84, _IQ2_XXS: 66}[ggml_type]
        return codes[:1] * (rows * cols // 256 * block)


def _safetensors(tensors: dict[str, tuple[str, list[int], bytes]]) -> bytes:
    header: dict[str, object] = {}
    data = bytearray()
    for name, (dtype, shape, payload) in tensors.items():
        header[name] = {
            "dtype": dtype,
            "shape": shape,
            "data_offsets": [len(data), len(data) + len(payload)],
        }
        data += payload
    raw = json.dumps(header).encode()
    return struct.pack("<Q", len(raw)) + raw + bytes(data)


_ROWS, _COLS = 2, 256
_UNSLOTH_UP = bytes((i * 5) % 199 for i in range(_ROWS * 2 * 66))


def _expert_codes(expert: int) -> tuple[bytes, bytes]:
    codes = bytes([0x10 + expert]) * (_ROWS * _COLS // 2)
    scales = bytes([120 + expert]) * (_ROWS * _COLS // 32)
    return codes, scales


def _quant_sources() -> tuple[Ds41ConversionSpec, dict[str, bytes]]:
    """A source quant with BF16 and Q6_K dense tensors and an IQ3_XXS gate."""
    spec = dataclasses.replace(
        _SPEC,
        fallback_files=("Q8/model-00001-of-00001.gguf",),
        expert_types=(
            ("ffn_gate_exps.weight", "iq2_xxs"),
            ("ffn_up_exps.weight", "iq2_xxs"),
            ("ffn_down_exps.weight", "q2_k"),
        ),
        imatrix_file="imatrix.gguf_file",
    )
    files = _sources()
    files[f"{_SPEC.repo_id}/{_SPEC.shard_files[0]}"] = _gguf(
        [
            _kv("general.architecture", _GGUF_STRING, "deepseek41"),
            _arr("tokenizer.ggml.tokens", _GGUF_STRING, ["a", "b", "c", "d"]),
            _arr("tokenizer.ggml.merges", _GGUF_STRING, ["a b"]),
            _arr("deepseek41.engram.token_map", _GGUF_INT32, [0, 1, 2, 2]),
            _arr("deepseek41.ple.head_vocab_sizes", _GGUF_UINT64, [3]),
            _arr("deepseek41.ple.layer_multipliers", _GGUF_UINT64, [12345]),
        ],
        [
            ("token_embd.weight", (32, 4), _Q8_0, _TOKEN_EMBD),
            ("output_norm.weight", (32,), _F32, _f32([3.0] * 32)),
            ("output.weight", (32, 2), _BF16, _bf16([0.5] * 64)),
            ("blk.0.hc_attn_fn.weight", (32, 4), _BF16, _bf16([0.25 * i for i in range(128)])),
            ("blk.0.attn_q_a.weight", (256, 2), _Q6_K, bytes(2 * 210)),
        ],
    )
    files[f"{_SPEC.repo_id}/{_SPEC.shard_files[1]}"] = _gguf(
        [],
        [
            ("blk.0.ffn_gate_exps.weight", (_COLS, _ROWS, 2), _IQ3_XXS, bytes(_ROWS * 2 * 98)),
            ("blk.0.ffn_up_exps.weight", (_COLS, _ROWS, 2), _IQ2_XXS, _UNSLOTH_UP),
            ("blk.1.engram_gate.weight", (32, 4), _F32, _ENGRAM_GATE),
            ("blk.1.engram_kv.weight", (32, 3), _Q8_0, _ENGRAM_KV),
        ],
    )
    files[f"{_SPEC.repo_id}/Q8/model-00001-of-00001.gguf"] = _gguf(
        [], [("blk.0.attn_q_a.weight", (256, 2), _Q8_0, _ATTN_Q_A * 8)]
    )
    checkpoint: dict[str, tuple[str, list[int], bytes]] = {}
    for e in range(2):
        codes, scales = _expert_codes(e)
        checkpoint[f"layers.0.ffn.experts.{e}.w1.weight"] = ("I8", [_ROWS, _COLS // 2], codes)
        checkpoint[f"layers.0.ffn.experts.{e}.w1.scale"] = ("F8_E8M0", [_ROWS, _COLS // 32], scales)
    files[f"{_SPEC.base_repo}/model.safetensors.index.json"] = json.dumps(
        {"weight_map": dict.fromkeys(checkpoint, "model-00001-of-00001.safetensors")}
    ).encode()
    files[f"{_SPEC.base_repo}/model-00001-of-00001.safetensors"] = _safetensors(checkpoint)
    # Expert 0 was routed during calibration; expert 1 never was.
    files[f"{_SPEC.repo_id}/imatrix.gguf_file"] = _gguf(
        [],
        [
            (
                "blk.0.ffn_gate_exps.weight.in_sum2",
                (_COLS, 2),
                _F32,
                _f32([float(i + 1) for i in range(_COLS)] + [0.0] * _COLS),
            )
        ],
    )
    return spec, files


def _convert_quant(tmp_path: Path) -> tuple[GgufHeader, bytes, _FakeQuantizer]:
    spec, files = _quant_sources()
    quantizer = _FakeQuantizer()
    out = tmp_path / "out.gguf"
    Ds41UnslothConverter(spec, out, opener=_opener(files), quantizer=quantizer).run()
    data = out.read_bytes()
    return read_gguf_header(lambda s, e: data[s:e]), data, quantizer


def test_bf16_small_matrices_become_f16_through_the_quantizer(tmp_path: Path) -> None:
    header, data, _ = _convert_quant(tmp_path)
    kind, raw = _tensor(header, data, "blk.0.hc_attn_fn.weight")
    assert kind == _F16
    assert list(struct.unpack("<128e", raw)) == [0.25 * i for i in range(128)]


def test_bf16_dense_matrices_become_q8_0_through_the_quantizer(tmp_path: Path) -> None:
    header, data, _ = _convert_quant(tmp_path)
    assert _tensor(header, data, "output.weight") == (_Q8_0, bytes([0x51]) * 68)


def test_a_dense_type_ds4_cant_load_comes_from_the_fallback_quant(tmp_path: Path) -> None:
    header, data, _ = _convert_quant(tmp_path)
    assert _tensor(header, data, "blk.0.attn_q_a.weight") == (_Q8_0, _ATTN_Q_A * 8)


def test_an_expert_already_of_the_wanted_type_is_copied(tmp_path: Path) -> None:
    header, data, _ = _convert_quant(tmp_path)
    assert _tensor(header, data, "blk.0.ffn_up_exps.weight") == (_IQ2_XXS, _UNSLOTH_UP)


def test_other_experts_are_quantized_from_the_checkpoints_mxfp4_one_by_one(
    tmp_path: Path,
) -> None:
    header, data, quantizer = _convert_quant(tmp_path)
    kind, raw = _tensor(header, data, "blk.0.ffn_gate_exps.weight")
    assert kind == _IQ2_XXS
    per_expert = _ROWS * _COLS // 256 * 66
    assert raw == bytes([0x10]) * per_expert + bytes([0x11]) * per_expert
    calls = sorted(quantizer.mxfp4_calls, key=lambda c: c[1])
    assert [(c[0], c[1], c[2], c[3], c[4]) for c in calls] == [
        (_IQ2_XXS, *_expert_codes(0), _ROWS, _COLS),
        (_IQ2_XXS, *_expert_codes(1), _ROWS, _COLS),
    ]


def test_requantized_experts_are_weighted_by_the_imatrix(tmp_path: Path) -> None:
    _, _, quantizer = _convert_quant(tmp_path)
    weights = {c[1][0]: c[5] for c in quantizer.mxfp4_calls}
    assert weights[0x10] == _f32([float(i + 1) for i in range(_COLS)])
    # Never routed during calibration: weighted evenly instead of by zeros.
    assert weights[0x11] == _f32([1.0] * _COLS)


def test_a_conversion_that_quantizes_needs_a_quantizer(tmp_path: Path) -> None:
    spec, files = _quant_sources()
    converter = Ds41UnslothConverter(spec, tmp_path / "out.gguf", opener=_opener(files))
    converter.plan()
    assert converter.needs_quantizer
    with pytest.raises(ValueError, match="libds4quants"):
        converter.run()


def test_a_plain_copy_conversion_needs_no_quantizer() -> None:
    converter = Ds41UnslothConverter(_SPEC, Path("unused.gguf"), opener=_opener(_sources()))
    converter.plan()
    assert not converter.needs_quantizer


def test_an_expert_type_ds4_cant_load_is_refused_without_expert_types(tmp_path: Path) -> None:
    spec, files = _quant_sources()
    spec = dataclasses.replace(spec, expert_types=())
    converter = Ds41UnslothConverter(spec, tmp_path / "out.gguf", opener=_opener(files))
    with pytest.raises(ValueError, match="DwarfStar can't load ggml type 18"):
        converter.plan()
