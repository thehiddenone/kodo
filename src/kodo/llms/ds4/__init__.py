"""DwarfStar (``ds4``): a second local inference engine beside llama.cpp.

DwarfStar is antirez's native inference engine for a few large models
(https://github.com/antirez/ds4). kodo builds it from source at pinned
commits, one per DwarfStar branch a shipped model needs, and always installs
every pinned build together (:class:`Ds4Build`, :func:`install_ds4_builds`).
It installs the ready-made DwarfStar GGUFs their author publishes
(:func:`install_ds4_model`; a split one is merged back into one file while
it downloads, :class:`Ds4ShardMerger`) and launches ``ds4-server`` through
the same managed-server path as llama-server. Full design:
doc/DS4_BACKEND.md.
"""

from ._build import (
    DS4_BUILDS,
    DS4_COMMIT,
    DS4_ERGO_BUILD,
    DS4_MAIN_BUILD,
    DS4_TARBALL_SHA256,
    DS4_TARBALL_SIZE,
    Ds4Build,
)
from ._gguf import GgufHeader, GgufRecord, GgufTensor, read_gguf_header
from ._installer import (
    Ds4Install,
    ds4_install_problem,
    ensure_ds4_installed,
    find_ds4_install,
    find_ds4_installs,
    install_ds4,
    install_ds4_builds,
    uninstall_ds4,
)
from ._merge import DS4_ALIGNMENT, Ds4ShardMerger, MergeProgress
from ._models import (
    ANTIREZ_DS41_1214_MXFP4,
    ANTIREZ_DS41_1214_Q2,
    ANTIREZ_ERGO_IQ2_XXS_Q2_K,
    ANTIREZ_GLM_53_FLASH_Q2,
    ANTIREZ_GLM_53_FLASH_Q4_K,
    ANTIREZ_MISTRAL_5_FLASH_IQ2_XXS_Q2_K,
    ANTIREZ_MISTRAL_5_FLASH_MXFP4,
    ANTIREZ_MISTRAL_5_FLASH_Q2_K,
    ANTIREZ_QWEN38_FLASH_NEXT_Q2,
    ANTIREZ_QWEN38_FLASH_NEXT_Q4,
    ds4_build_for,
    ds4_model_for,
    install_ds4_model,
)
from ._remote import ByteSource, SourceOpener, open_hf_file
from ._spec import Ds4ModelSpec

__all__ = [
    "ANTIREZ_DS41_1214_MXFP4",
    "ANTIREZ_DS41_1214_Q2",
    "ANTIREZ_ERGO_IQ2_XXS_Q2_K",
    "ANTIREZ_GLM_53_FLASH_Q2",
    "ANTIREZ_GLM_53_FLASH_Q4_K",
    "ANTIREZ_MISTRAL_5_FLASH_IQ2_XXS_Q2_K",
    "ANTIREZ_MISTRAL_5_FLASH_MXFP4",
    "ANTIREZ_MISTRAL_5_FLASH_Q2_K",
    "ANTIREZ_QWEN38_FLASH_NEXT_Q2",
    "ANTIREZ_QWEN38_FLASH_NEXT_Q4",
    "DS4_ALIGNMENT",
    "DS4_BUILDS",
    "DS4_COMMIT",
    "DS4_ERGO_BUILD",
    "DS4_MAIN_BUILD",
    "DS4_TARBALL_SHA256",
    "DS4_TARBALL_SIZE",
    "ByteSource",
    "Ds4Build",
    "Ds4Install",
    "Ds4ModelSpec",
    "Ds4ShardMerger",
    "GgufHeader",
    "GgufRecord",
    "GgufTensor",
    "MergeProgress",
    "SourceOpener",
    "ds4_build_for",
    "ds4_install_problem",
    "ds4_model_for",
    "ensure_ds4_installed",
    "find_ds4_install",
    "find_ds4_installs",
    "install_ds4",
    "install_ds4_builds",
    "install_ds4_model",
    "open_hf_file",
    "read_gguf_header",
    "uninstall_ds4",
]
