"""DwarfStar (``ds4``): a second local inference engine beside llama.cpp.

DwarfStar is antirez's native inference engine for a few large models
(https://github.com/antirez/ds4). kodo builds it from source
(:func:`ensure_ds4_installed`), rebuilds an unsloth quant into the one GGUF
layout it loads (:class:`Ds41UnslothConverter`), and launches ``ds4-server``
through the same managed-server path as llama-server. Full design:
doc/DS4_BACKEND.md.
"""

from ._convert import (
    UNSLOTH_DS41_1214_Q2_SPEC,
    UNSLOTH_DS41_1214_Q4_SPEC,
    UNSLOTH_DS41_1214_Q8_SPEC,
    ByteSource,
    ConversionProgress,
    Ds41ConversionSpec,
    Ds41UnslothConverter,
    SourceOpener,
)
from ._gguf import GgufHeader, GgufTensor, read_gguf_header
from ._installer import (
    DS4_COMMIT,
    DS4_TARBALL_SHA256,
    DS4_TARBALL_SIZE,
    Ds4Install,
    ds4_install_problem,
    ensure_ds4_installed,
    find_ds4_install,
    install_ds4,
    uninstall_ds4,
)
from ._models import ds4_conversion_for, install_ds4_model
from ._quants import Ds4Quantizer, Ds4Quants

__all__ = [
    "DS4_COMMIT",
    "DS4_TARBALL_SHA256",
    "DS4_TARBALL_SIZE",
    "UNSLOTH_DS41_1214_Q2_SPEC",
    "UNSLOTH_DS41_1214_Q4_SPEC",
    "UNSLOTH_DS41_1214_Q8_SPEC",
    "ByteSource",
    "SourceOpener",
    "ConversionProgress",
    "Ds41ConversionSpec",
    "Ds41UnslothConverter",
    "Ds4Install",
    "Ds4Quantizer",
    "Ds4Quants",
    "GgufHeader",
    "GgufTensor",
    "ds4_conversion_for",
    "ds4_install_problem",
    "ensure_ds4_installed",
    "find_ds4_install",
    "install_ds4",
    "install_ds4_model",
    "read_gguf_header",
    "uninstall_ds4",
]
