"""Which catalog entries DwarfStar builds, and how one gets installed.

A DwarfStar catalog entry names its *source* quant the usual way — ``repo_id``
plus the first shard's ``filename`` — because that is what the user picks and
what the card shows. The file ds4 actually runs is rebuilt from it
(:mod:`._convert`); this module maps a source to its conversion recipe and runs
the install: build DwarfStar if needed, then produce the model file through
the model manager (``LocalModelManager.produce_model``) so its progress, pause,
resume and uninstall work like any download.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from kodo.llms.local import DownloadError, LocalModelManager, ModelRecord, ProduceReport

from ._convert import (
    UNSLOTH_DS41_1214_Q2_SPEC,
    UNSLOTH_DS41_1214_Q4_SPEC,
    UNSLOTH_DS41_1214_Q8_SPEC,
    ConversionProgress,
    Ds41ConversionSpec,
    Ds41UnslothConverter,
)
from ._installer import ensure_ds4_installed
from ._quants import Ds4Quants

__all__ = [
    "ds4_conversion_for",
    "install_ds4_model",
]

_CONVERSIONS: dict[tuple[str, str], Ds41ConversionSpec] = {
    (spec.repo_id, spec.shard_files[0]): spec
    for spec in (
        UNSLOTH_DS41_1214_Q2_SPEC,
        UNSLOTH_DS41_1214_Q4_SPEC,
        UNSLOTH_DS41_1214_Q8_SPEC,
    )
}

#: Parallel range requests per conversion. One Hugging Face stream gives about
#: 100 MB/s; 16 saturated a 1 Gbit/s link in testing (2026-12-19).
_WORKERS = 16


def ds4_conversion_for(repo_id: str, filename: str) -> Ds41ConversionSpec | None:
    """The recipe that turns the quant at *repo_id*/*filename* into a ds4 GGUF.

    Args:
        repo_id (str): The catalog entry's ``repo_id``.
        filename (str): Its ``filename`` (the source quant's first shard).

    Returns:
        Ds41ConversionSpec | None: The recipe, or ``None`` if kodo has none.
    """
    return _CONVERSIONS.get((repo_id, filename))


async def install_ds4_model(
    manager: LocalModelManager,
    model_id: str,
    spec: Ds41ConversionSpec,
    kodo_dir: Path,
    *,
    token: str | None = None,
    log: Callable[[str], None] | None = None,
) -> ModelRecord:
    """Build DwarfStar if needed, then build *spec*'s model file as *model_id*'s download.

    Installing a DwarfStar model therefore installs DwarfStar too, exactly
    like the settings panel's "Install DwarfStar" would. Resumes an
    interrupted build: the converter's journal sits next to the partial
    output in the model directory.

    Args:
        manager (LocalModelManager): The models directory's manager.
        model_id (str): The catalog entry's name.
        spec (Ds41ConversionSpec): The conversion recipe.
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        token (str | None): Hugging Face token, for gated repos.
        log (Callable[[str], None] | None): Progress lines for the user.

    Returns:
        ModelRecord: The model's record, installed or paused.

    Raises:
        kodo.llms.local.DownloadError: If DwarfStar can't be built here, the
            sources can't be read, or the conversion failed.
    """
    say = log if log is not None else (lambda _msg: None)
    try:
        install = await ensure_ds4_installed(kodo_dir, lambda _pct, msg: say(msg))
        quantizer = Ds4Quants(install.quants_library)
        planner = Ds41UnslothConverter(spec, Path(spec.output_filename), token=token)
        size = await asyncio.to_thread(planner.plan)
    except (RuntimeError, OSError, ValueError) as exc:
        raise DownloadError(str(exc)) from exc

    def produce(target: Path, report: ProduceReport, cancelled: Callable[[], bool]) -> None:
        converter = Ds41UnslothConverter(
            spec, target, token=token, workers=_WORKERS, quantizer=quantizer
        )

        def progress(p: ConversionProgress) -> None:
            report(p.done_bytes, p.bytes_per_second or None)

        converter.run(progress, cancelled)

    return await manager.produce_model(
        model_id, spec.repo_id, spec.output_filename, size, produce, revision=spec.revision
    )
