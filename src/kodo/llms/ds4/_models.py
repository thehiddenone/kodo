"""Which ready-made DwarfStar models kodo ships, and how one gets installed.

DwarfStar loads only GGUFs in its own layout. kodo ships the files DwarfStar's
author publishes for it (``antirez/deepseek-v4.1-flash-gguf``,
``antirez/qwen3.8-flash-next-gguf``, ``antirez/glm-5.3-flash-gguf``), each
repo pinned to one commit, so
nothing is converted or quantized on the user's machine (doc/DS4_BACKEND.md
§3). A single-file model is an ordinary download. A split one is merged back
into one file while it downloads (:mod:`._merge`), recorded through the model
manager (``LocalModelManager.produce_model``) so its progress, pause, resume
and uninstall work like any download.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from kodo.llms.local import DownloadError, LocalModelManager, ModelRecord, ProduceReport

from ._installer import ensure_ds4_installed
from ._merge import Ds4ShardMerger, MergeProgress
from ._spec import Ds4ModelSpec

__all__ = [
    "ANTIREZ_DS41_1214_MXFP4",
    "ANTIREZ_DS41_1214_Q2",
    "ANTIREZ_GLM_53_FLASH_Q2",
    "ANTIREZ_GLM_53_FLASH_Q4_K",
    "ANTIREZ_QWEN38_FLASH_NEXT_Q2",
    "ANTIREZ_QWEN38_FLASH_NEXT_Q4",
    "ds4_model_for",
    "install_ds4_model",
]

_ANTIREZ_DS41_REPO = "antirez/deepseek-v4.1-flash-gguf"
#: The repo commit the files are read at (2026-12-16). Its sizes and SHA-256s
#: are the ones the pinned DwarfStar's ``download_model.sh`` checks.
_ANTIREZ_DS41_REVISION = "430c6440ef58ddb561e43d8e7b13ecc0e4a8cc2a"

#: DeepSeek V4.1 Flash 1214 in DwarfStar's Q2: IQ2_XXS routed gate/up and Q2_K
#: down experts (antirez's own imatrix), Q8_0 attention/shared/output, native
#: FP8 Engram. One file.
ANTIREZ_DS41_1214_Q2 = Ds4ModelSpec(
    repo_id=_ANTIREZ_DS41_REPO,
    revision=_ANTIREZ_DS41_REVISION,
    files=("DeepSeek-V4.1-Flash-1214-IQ2_XXS-Q2_K-imatrix.gguf",),
    output_filename="DeepSeek-V4.1-Flash-1214-IQ2_XXS-Q2_K-imatrix.gguf",
    size=365_713_686_528,
    sha256="72090daaef7e4337a7a2800cb9cc5a4293feadac97215a7bae8746ee4bc474c9",
)

#: DeepSeek V4.1 Flash 1214 with the checkpoint's native MXFP4 routed experts,
#: Q8_0 attention/shared/output, native FP8 Engram: DwarfStar's reference
#: build. Nine shards, merged into one file.
ANTIREZ_DS41_1214_MXFP4 = Ds4ModelSpec(
    repo_id=_ANTIREZ_DS41_REPO,
    revision=_ANTIREZ_DS41_REVISION,
    files=tuple(
        f"DeepSeek-V4.1-Flash-1214-MXFP4-experts-{n:05d}-of-00009.gguf" for n in range(1, 10)
    ),
    output_filename="DeepSeek-V4.1-Flash-1214-MXFP4-experts.gguf",
    size=501_609_136_128,
    sha256="07a977bdf3306897096716567312682c7fa89a4592b65e292c78a4dce2b08a0e",
)

_ANTIREZ_QWEN38_REPO = "antirez/qwen3.8-flash-next-gguf"
#: The repo commit the files are read at (2026-09-14). Their sizes and SHA-256s
#: are the ones the pinned DwarfStar's ``download_model.sh`` checks.
_ANTIREZ_QWEN38_REVISION = "d600fe1a43d2e1cdcadb85144ce3142f66f9eefe"

#: Qwen3.8-Flash-Next in DwarfStar's Q2: IQ2_XXS routed gate/up and Q2_K down
#: experts (rows padded from 640 to 768, imatrix-calibrated), Q8_0 dense, a
#: Q4_K/MXFP4 MTP layer and Qwen's original BF16 n-gram table. Main and MTP
#: tensors by Ivan Fioravanti (ivanfioravanti/Qwen3.8-Flash-Next-DS4-IQ2).
#: One file.
ANTIREZ_QWEN38_FLASH_NEXT_Q2 = Ds4ModelSpec(
    repo_id=_ANTIREZ_QWEN38_REPO,
    revision=_ANTIREZ_QWEN38_REVISION,
    files=("Qwen3.8-Flash-Next-Q2.gguf",),
    output_filename="Qwen3.8-Flash-Next-Q2.gguf",
    size=147_207_127_040,
    sha256="b1b93fa69aca5f187b0fb813aca8f3ec1beb5cf8cf0bd38cf041b93e0b6ccac9",
)

#: Qwen3.8-Flash-Next in DwarfStar's Q4: Q4_K routed gate/up and MXFP4 down
#: experts in all 49 layers (MTP included), Q8_0 dense and the original BF16
#: n-gram table. Main and MTP tensors by Ivan Fioravanti
#: (ivanfioravanti/Qwen3.8-Flash-Next-DS4-Q4). One file.
ANTIREZ_QWEN38_FLASH_NEXT_Q4 = Ds4ModelSpec(
    repo_id=_ANTIREZ_QWEN38_REPO,
    revision=_ANTIREZ_QWEN38_REVISION,
    files=("Qwen3.8-Flash-Next-Q4.gguf",),
    output_filename="Qwen3.8-Flash-Next-Q4.gguf",
    size=177_280_286_720,
    sha256="680944460a8cbe93ba8b6d7b6107213ffb7e22320bd913000e563ca0a0f25a8a",
)

_ANTIREZ_GLM53_REPO = "antirez/glm-5.3-flash-gguf"
#: The repo commit the files are read at (2026-08-28). The pinned DwarfStar's
#: ``download_model.sh`` checks no GLM 5.3 file, so the sizes and SHA-256s are
#: Hugging Face's LFS values at this commit.
_ANTIREZ_GLM53_REVISION = "b2fa29d7a6b410db11221c904973967b80b760f5"

#: GLM-5.3-Flash in DwarfStar's Q2: IQ2_XXS routed gate/up and Q2_K down
#: experts (imatrix-calibrated), Q8_0 attention, dense FFN, shared experts and
#: most KDA projections, Q4_K for ``kda_q``/``kda_k``, and the built-in MTP
#: block (``blk.45``). One file.
ANTIREZ_GLM_53_FLASH_Q2 = Ds4ModelSpec(
    repo_id=_ANTIREZ_GLM53_REPO,
    revision=_ANTIREZ_GLM53_REVISION,
    files=("GLM-5.3-Flash-Q2.gguf",),
    output_filename="GLM-5.3-Flash-Q2.gguf",
    size=96_505_816_384,
    sha256="e81fd6241c6e55a64e1e14e47a3eab61a173fa8d7e4b5c1d1848827119705b32",
)

#: GLM-5.3-Flash in DwarfStar's Q4_K: Q4_K routed gate, up and down experts,
#: BF16 KDA projections, embeddings and output, Q8_0 attention, dense FFN and
#: shared experts, and the built-in MTP block. One file.
ANTIREZ_GLM_53_FLASH_Q4_K = Ds4ModelSpec(
    repo_id=_ANTIREZ_GLM53_REPO,
    revision=_ANTIREZ_GLM53_REVISION,
    files=("GLM-5.3-Flash-Q4_K.gguf",),
    output_filename="GLM-5.3-Flash-Q4_K.gguf",
    size=190_875_526_464,
    sha256="c7a0d950363238dd7804782c88340d737775aba53a15f8d4fdcc34e984f25221",
)

_MODELS: dict[tuple[str, str], Ds4ModelSpec] = {
    (spec.repo_id, spec.files[0]): spec
    for spec in (
        ANTIREZ_DS41_1214_Q2,
        ANTIREZ_DS41_1214_MXFP4,
        ANTIREZ_QWEN38_FLASH_NEXT_Q2,
        ANTIREZ_QWEN38_FLASH_NEXT_Q4,
        ANTIREZ_GLM_53_FLASH_Q2,
        ANTIREZ_GLM_53_FLASH_Q4_K,
    )
}

#: Parallel range requests per merge. One Hugging Face stream gives about
#: 100 MB/s; 16 saturated a 1 Gbit/s link in testing (2026-12-19).
_WORKERS = 16


def ds4_model_for(repo_id: str, filename: str) -> Ds4ModelSpec | None:
    """The pinned DwarfStar model a catalog entry names.

    Args:
        repo_id (str): The catalog entry's ``repo_id``.
        filename (str): Its ``filename`` (the model's file, or its first shard).

    Returns:
        Ds4ModelSpec | None: The model, or ``None`` if kodo ships none there.
    """
    return _MODELS.get((repo_id, filename))


async def install_ds4_model(
    manager: LocalModelManager,
    model_id: str,
    spec: Ds4ModelSpec,
    kodo_dir: Path,
    *,
    token: str | None = None,
    log: Callable[[str], None] | None = None,
) -> ModelRecord:
    """Build DwarfStar if needed, then download *spec* as *model_id*.

    Installing a DwarfStar model therefore installs DwarfStar too, exactly
    like the settings panel's "Install DwarfStar" would. Calling this again
    resumes an interrupted download: a single file continues from its
    ``.part`` file, a merge from the journal beside its partial output.

    Args:
        manager (LocalModelManager): The models directory's manager.
        model_id (str): The catalog entry's name.
        spec (Ds4ModelSpec): The model.
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        token (str | None): Hugging Face token, for gated repos.
        log (Callable[[str], None] | None): Progress lines for the user.

    Returns:
        ModelRecord: The model's record, installed or paused.

    Raises:
        kodo.llms.local.DownloadError: If DwarfStar can't be built here, the
            files can't be read, or a merged file failed its checksum.
    """
    say = log if log is not None else (lambda _msg: None)
    try:
        await ensure_ds4_installed(kodo_dir, lambda _pct, msg: say(msg))
    except (RuntimeError, OSError) as exc:
        raise DownloadError(str(exc)) from exc
    if not spec.is_split:
        return await manager.download_model(
            model_id, spec.repo_id, spec.files[0], revision=spec.revision, token=token
        )
    try:
        size = await asyncio.to_thread(
            Ds4ShardMerger(spec, Path(spec.output_filename), token=token).plan
        )
    except (OSError, ValueError) as exc:
        raise DownloadError(str(exc)) from exc

    def produce(target: Path, report: ProduceReport, cancelled: Callable[[], bool]) -> None:
        merger = Ds4ShardMerger(spec, target, token=token, workers=_WORKERS)

        def progress(p: MergeProgress) -> None:
            report(p.done_bytes, p.bytes_per_second or None)

        merger.run(progress, cancelled)

    return await manager.produce_model(
        model_id, spec.repo_id, spec.output_filename, size, produce, revision=spec.revision
    )
