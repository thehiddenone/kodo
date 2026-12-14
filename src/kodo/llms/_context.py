"""Cross-registry context-window lookup.

A *model key* means different things depending on residence: for cloud it's
the ``model_id`` (also the cloud catalog's lookup key); for local it's the
``LocalLLMEntry.name``. This module accepts either without the caller having
to know which — the compaction/context-limit code only ever has the key that
was already resolved via ``_resolve_model_key`` (kodo/runtime/_engine/_llm.py).
"""

from __future__ import annotations

from pathlib import Path

from ._bedrock_catalog import get_bedrock_model
from ._cloud_registry import find_cloud_vendor, get_cloud_entry
from ._openrouter_catalog import get_openrouter_model
from .local_registry import LaunchChoice, get_local_registry, resolve_effective_llama_config

__all__ = ["get_context_window"]

# Fallback context window for an unknown key or one whose ``context_window``
# is unset/non-positive — keeps auto-compaction working with a sane budget.
_DEFAULT_CONTEXT_WINDOW = 262_144


def get_context_window(model_key: str, kodo_dir: Path, choice: LaunchChoice | None = None) -> int:
    """Return the maximum context window (in tokens) for *model_key*.

    Checks the cloud model catalog (by ``model_id``, deprecated models
    included) first, then the two aggregator vendors' own fetched/cached
    catalogs (:mod:`kodo.llms._openrouter_catalog`,
    :mod:`kodo.llms._bedrock_catalog`), then the local registry (by name) —
    for a local entry, its *active configuration*'s ``context_window`` takes
    precedence over the entry's own (see
    :func:`kodo.llms.resolve_effective_llama_config`), since that is the
    context size actually launched. Falls back to
    :data:`_DEFAULT_CONTEXT_WINDOW` for an unknown key or one whose
    ``context_window``/``context_length`` is unset/non-positive. An
    OpenRouter router (``openrouter/auto``, ``openrouter/free``, …; see
    :attr:`kodo.llms.OpenRouterModelInfo.router`) gets the smaller of its
    listed window and that default: the listed window is the largest of any
    model it may route to, a hard upper bound, while the model that answers
    may have a smaller one.

    Args:
        model_key: A cloud ``model_id``, an OpenRouter/Bedrock catalog id, or
            a local registry name.
        kodo_dir: User-level ``~/.kodo`` directory (needed to load the cloud
            catalogs, the local registry's external/custom entries and both
            aggregator catalog caches).
        choice: For a local key, the profile and knobs it launches with — a
            bound session's own (doc/SESSION_LLM_BINDING.md D6); ``None``
            (default) uses the registry's stored choice. Ignored for cloud keys.

    Returns:
        int: The model's context window in tokens (always > 0).
    """
    vendor = find_cloud_vendor(model_key, kodo_dir)
    cloud_entry = get_cloud_entry(vendor, model_key, kodo_dir) if vendor is not None else None
    if cloud_entry is not None:
        return (
            cloud_entry.context_window
            if cloud_entry.context_window > 0
            else _DEFAULT_CONTEXT_WINDOW
        )

    openrouter_model = get_openrouter_model(kodo_dir, model_key)
    if openrouter_model is not None and openrouter_model.context_length > 0:
        if openrouter_model.router:
            return min(openrouter_model.context_length, _DEFAULT_CONTEXT_WINDOW)
        return openrouter_model.context_length

    # Bedrock's own APIs report no context window at all, so this is the
    # best-effort per-family figure kodo.llms._bedrock_catalog attaches, and
    # 0 (unknown) for an unrecognised family — which lands on the default
    # below, same as any other unknown key.
    bedrock_model = get_bedrock_model(kodo_dir, model_key)
    if bedrock_model is not None and bedrock_model.context_length > 0:
        return bedrock_model.context_length

    local_entry = get_local_registry(kodo_dir).get(model_key)
    if local_entry is not None:
        _, context_window = resolve_effective_llama_config(kodo_dir, local_entry, choice)
        if context_window > 0:
            return context_window

    return _DEFAULT_CONTEXT_WINDOW
