"""Cloud credentials read from the process environment.

Used wherever no user is there to type a key: a headless run answers
``api_key.request`` from environment variables, and the cloud-catalog snapshot
generator (``python -m kodo.llms.cloud_catalog``) reads the same names. Kept in
``kodo.common`` so both the pure-client ``kodo.headless`` and ``kodo.llms`` can
use one table. Each vendor accepts the name kodo itself would use
(``<VENDOR>_API_KEY``) plus the names other tools use for the same key —
Harbor's provider table among them — so an ``--agent-env`` value lands where
kodo looks without renaming.

Bedrock takes a pre-generated bearer token, from ``BEDROCK_API_KEY`` or AWS's
own ``AWS_BEARER_TOKEN_BEDROCK``. Nothing refreshes it during a run, so it has
to outlast the run. The region is not a secret and travels in settings instead
(:func:`bedrock_region`).
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = [
    "bedrock_region",
    "resolve_vendor_api_key",
    "vendor_credential_env_names",
]

_ALIASES: dict[str, tuple[str, ...]] = {
    "google": ("GEMINI_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"),
    "alibaba": ("DASHSCOPE_API_KEY",),
    "kimi": ("MOONSHOT_API_KEY",),
    "meta": ("LLAMA_API_KEY",),
    "bedrock": ("AWS_BEARER_TOKEN_BEDROCK",),
}
_AWS_REGION = ("AWS_REGION", "AWS_DEFAULT_REGION")


def _key_names(vendor: str) -> tuple[str, ...]:
    own = f"{vendor.upper().replace('-', '_')}_API_KEY"
    return (own, *_ALIASES.get(vendor, ()))


def vendor_credential_env_names(vendor: str) -> tuple[str, ...]:
    """Every environment variable that can carry *vendor*'s credential.

    The first name is the one kodo prefers. ``kodo-harbor`` forwards exactly
    these into a task container, so nothing else from the host environment
    reaches it.

    Args:
        vendor (str): The cloud vendor key (``anthropic``, ``bedrock``, …).

    Returns:
        tuple[str, ...]: The variable names, preferred first.
    """
    names = _key_names(vendor)
    if vendor == "bedrock":
        names = (*names, *_AWS_REGION)
    return names


def resolve_vendor_api_key(vendor: str, env: Mapping[str, str]) -> str | None:
    """The credential string kodo's ``api_key.request`` expects for *vendor*.

    Args:
        vendor (str): The cloud vendor key.
        env (Mapping[str, str]): The environment to read (``os.environ``).

    Returns:
        str | None: The key, or ``None`` when no variable carries one.
    """
    for name in _key_names(vendor):
        value = env.get(name, "").strip()
        if value:
            return value
    return None


def bedrock_region(env: Mapping[str, str]) -> str | None:
    """The AWS region named by the environment, if any.

    Args:
        env (Mapping[str, str]): The environment to read.

    Returns:
        str | None: ``AWS_REGION`` or ``AWS_DEFAULT_REGION``, else ``None``.
    """
    for name in _AWS_REGION:
        value = env.get(name, "").strip()
        if value:
            return value
    return None
