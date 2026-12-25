"""LLM plumbing shared by every engine concern.

Plugin/model resolution (fresh settings each dispatch), the per-session LLM
request logs, and the silent (never-streamed-to-feed) ``return_result`` turn
used by the titler / compactor / web summarizer.
"""

from __future__ import annotations

import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path

from kodo.agents import SubAgent
from kodo.common import ApiKey
from kodo.llms import (
    CLOUD_THINKING_FAMILIES,
    DEFAULT_BEDROCK_REGION,
    CloudCatalogView,
    LLMPlugin,
    LLMRouting,
    LoggingLLMPlugin,
    Message,
    SamplingParams,
    StreamEvent,
    ThinkingDelta,
    ThinkingSignature,
    TokenDelta,
    ToolCallEvent,
    TurnEnd,
    catalog_source,
    cloud_thinking_default_tier,
    cloud_thinking_tiers,
    default_cache_breakpoints,
    find_cloud_vendor,
    get_cloud_vendor_module,
    get_local_registry,
    is_cloud_catalog_stale,
    local_thinking_default_tier,
    local_thinking_tiers,
    refresh_cloud_catalog_in_background,
)
from kodo.llms.alibaba import QwenPlugin
from kodo.llms.anthropic import ClaudePlugin
from kodo.llms.bedrock import BedrockPlugin
from kodo.llms.deepseek import DeepSeekPlugin
from kodo.llms.google import GeminiPlugin
from kodo.llms.kimi import KimiPlugin
from kodo.llms.llamacpp import LlamaPlugin
from kodo.llms.meta import MusePlugin
from kodo.llms.openai import GPTPlugin
from kodo.llms.openrouter import OpenRouterPlugin
from kodo.project import kodo_user_dir
from kodo.tools import ToolDispatcher

from .._agenttools import agent_tool_specs
from .._llm_selection import resolve_model_key
from ._llm_time import LLMTimeLimit
from ._proto import EngineHost
from ._shared import DEFAULT_SILENT_LOOP_TEXTS, SilentLoopTexts

# Dotted plugin module (kodo.llms.get_cloud_vendor_module's value) -> a
# (api_key, settings, key_source, kodo_dir) constructor for that vendor's
# LLMPlugin. key_source re-reads the vendor's key: Bedrock's expires, and one
# plugin serves a whole turn of LLM calls, so it needs the current one.
# The full settings dict is passed (not just api_key) so a vendor whose
# plugin needs more than the key -- Meta, for its meta_contributor_tier
# account-level toggle, and Bedrock, whose AWS region is a non-secret
# per-vendor setting rather than part of the credential (doc/SETTINGS.md
# §2.2c) -- can read it without a vendor-specific branch in _resolve_plugin
# below. kodo_dir hands every cloud-catalog vendor's plugin its catalog
# (kodo.llms.CloudCatalogView, doc/CLOUD_CATALOG.md §7): supported_models
# and every per-model request-shape decision read it. Adding a vendor here is
# the last step after adding it to kodo.llms.cloud_catalog's CATALOG_VENDORS
# (or giving it a catalog of its own) and implementing its plugin package.
_PluginFactory = Callable[[str, dict[str, object], Callable[[], Awaitable[str]], Path], LLMPlugin]
_VENDOR_PLUGIN_FACTORIES: dict[str, _PluginFactory] = {
    "kodo.llms.anthropic": lambda api_key, _settings, _key_source, kodo_dir: ClaudePlugin(
        api_key, CloudCatalogView("anthropic", kodo_dir)
    ),
    "kodo.llms.openai": lambda api_key, _settings, _key_source, kodo_dir: GPTPlugin(
        api_key, CloudCatalogView("openai", kodo_dir)
    ),
    "kodo.llms.meta": lambda api_key, settings, _key_source, kodo_dir: MusePlugin(
        api_key,
        CloudCatalogView("meta", kodo_dir),
        contributor=bool(settings.get("meta_contributor_tier", False)),
    ),
    "kodo.llms.google": lambda api_key, _settings, _key_source, kodo_dir: GeminiPlugin(
        api_key, CloudCatalogView("google", kodo_dir)
    ),
    "kodo.llms.alibaba": lambda api_key, _settings, _key_source, kodo_dir: QwenPlugin(
        api_key, CloudCatalogView("alibaba", kodo_dir)
    ),
    "kodo.llms.deepseek": lambda api_key, _settings, _key_source, kodo_dir: DeepSeekPlugin(
        api_key, CloudCatalogView("deepseek", kodo_dir)
    ),
    "kodo.llms.kimi": lambda api_key, _settings, _key_source, kodo_dir: KimiPlugin(
        api_key, CloudCatalogView("kimi", kodo_dir)
    ),
    "kodo.llms.openrouter": lambda api_key, _settings, _key_source, kodo_dir: OpenRouterPlugin(
        api_key, kodo_dir
    ),
    "kodo.llms.bedrock": lambda api_key, settings, key_source, _kodo_dir: BedrockPlugin(
        api_key, str(settings.get("bedrock_region", DEFAULT_BEDROCK_REGION)), key_source
    ),
}

# Cloud vendors reuse the exact same base_llm-keyed thinking-tier machinery
# every local model already goes through (_current_base_llm/
# _thinking_level_for_model/handle_thinking_level_set below, and the server's
# thinking_families payload), keyed by a synthetic "base_llm" that is just the
# vendor key -- not a real local registry entry. That is how each cloud vendor
# gets a real, independently-adjustable "how hard should it think" control
# instead of one setting hardcoded per model inside its plugin. The per-vendor
# tier tables live in kodo/llms/_cloud_thinking.py (one source of truth, read
# by both this module and the server payload); local_thinking_tiers/
# local_thinking_family/local_thinking_default_tier
# (kodo/llms/local_registry/_thinking.py) stay local-only and untouched, and
# _thinking_tiers_for/_thinking_default_for below are the one branch point
# that consults both. OpenRouter was the first vendor wired this way
# (doc/LLM_REGISTRY.md §3a); every other vendor followed the same path.


def _refresh_stale_catalog(vendor: str, api_key: str, kodo_dir: Path) -> None:
    """Start a background refresh of *vendor*'s catalog when it is stale (doc/CLOUD_CATALOG.md §8).

    The server's opportunistic trigger: a session that has just resolved a key
    for a catalog vendor whose catalog is the shipped snapshot or older than
    the TTL kicks off one refresh — at most one in flight per vendor, never
    awaited by the turn, a failure only logged (by the refresh itself). A
    table-backed source (not ``live``) has nothing to fetch and is skipped.
    """
    source = catalog_source(vendor)
    if source is None or not source.live or not api_key:
        return
    if is_cloud_catalog_stale(vendor, kodo_dir):
        refresh_cloud_catalog_in_background(vendor, api_key, kodo_dir)


def _thinking_tiers_for(base_llm: str) -> tuple[str, ...]:
    """``local_thinking_tiers``, plus the synthetic per-vendor cloud identities."""
    cloud_tiers = cloud_thinking_tiers(base_llm)
    return cloud_tiers or local_thinking_tiers(base_llm)


def _thinking_default_for(base_llm: str) -> str:
    """``local_thinking_default_tier``, plus the synthetic cloud identities."""
    if base_llm in CLOUD_THINKING_FAMILIES:
        return cloud_thinking_default_tier(base_llm)
    return local_thinking_default_tier(base_llm)


class LLMPlumbingMixin:
    """Plugin resolution — per-dispatch, reads fresh settings each time."""

    # Declared so the `= None` writes below don't let mypy infer a bare-None
    # class attribute that conflicts with the EngineHost/_core declaration.
    _current_vendor: str | None
    # Same reason: _sync_thinking_level_to_model/handle_thinking_level_set's
    # `str` writes would otherwise make mypy infer a bare `str` here,
    # conflicting with the `str | None` declared on EngineHost/_core.
    _last_thinking_base_llm: str | None

    def _resolve_model_key(self: EngineHost, capability: str) -> str:
        """Resolve the registry model key for *capability* from this session's settings.

        Pure settings lookup (no plugin construction, no key request), so it is
        safe to call synchronously from the context-limit/auto-compaction paths.
        Reads :meth:`~._binding.BindingMixin._effective_settings` — the
        machine-wide settings, with a bound session's own LLM overlaid
        (doc/SESSION_LLM_BINDING.md §2.1) — through
        :func:`~kodo.runtime._llm_selection.resolve_model_key`.

        Args:
            capability: ``'max'``, ``'high'``, ``'medium'``, or ``'low'``.

        Returns:
            str: A local registry name (local mode) or a cloud ``model_id``
                (cloud mode).
        """
        return resolve_model_key(self._effective_settings(), capability, kodo_user_dir())

    async def _resolve_plugin(
        self: EngineHost, capability: str, force_model_key: str | None = None
    ) -> tuple[LLMPlugin, str, LLMRouting]:
        """Resolve an LLM plugin + gateway routing for *capability*.

        Reads fresh settings each call. The returned :class:`LLMRouting` tells
        the shared :class:`LLMGateway` which feed to schedule the request on
        (local serial gate, or a per-vendor cloud feed). The API key (cloud) is
        resolved here, per session — the gateway never touches keys.

        Residence (local vs. cloud) is determined by registry membership of
        the resolved key, not by the *current* ``mode`` setting — this matters
        for ``force_model_key``, used so a model-switch compaction runs on the
        *previous* model even if ``mode`` itself changed since that model was
        selected (see ``ContextCompactor.handle_config_changed``).

        Args:
            capability: ``'max'``, ``'high'``, ``'medium'``, or ``'low'``.
            force_model_key: When set, use this exact key instead of resolving
                from settings.

        Returns:
            tuple[LLMPlugin, str, LLMRouting]: ``(plugin, model_id, routing)``.

        Raises:
            RuntimeError: If the client rejects or cancels the key request, or
                the resolved cloud vendor has no registered plugin.
        """
        settings = self._effective_settings()
        model_key = force_model_key or self._resolve_model_key(capability)

        kodo_dir = kodo_user_dir()
        if model_key in get_local_registry(kodo_dir):
            self._current_vendor = None
            plugin: LLMPlugin = LlamaPlugin(
                sink=self._sink, kodo_dir=kodo_dir, choice=self._launch_choice_for(model_key)
            )
            # The command line + holder make the gateway hold this session on
            # the managed llama-server for the rest of its turn
            # (doc/SESSION_LLM_BINDING.md §3).
            routing = LLMRouting(
                residence="local",
                launch=self._llama_command_for(model_key),
                holder=self._lease_holder(),
            )
            return LoggingLLMPlugin(plugin, self._llm_logs_dir()), model_key, routing

        vendor = find_cloud_vendor(model_key, kodo_dir) or str(
            settings.get("active_cloud_vendor", "anthropic")
        )
        self._current_vendor = vendor

        module = get_cloud_vendor_module(vendor)
        factory = _VENDOR_PLUGIN_FACTORIES.get(module or "")
        if factory is None:
            raise RuntimeError(f"Unsupported cloud vendor: {vendor!r}")

        async def current_key() -> str:
            key_result: ApiKey = await self._key_provider.get_key(vendor)
            if key_result.error:
                raise RuntimeError(f"API key request rejected: {key_result.error}")
            return key_result.api_key

        api_key = await current_key()
        _refresh_stale_catalog(vendor, api_key, kodo_dir)
        plugin = factory(api_key, settings, current_key, kodo_dir)
        routing = LLMRouting(residence="cloud", vendor=vendor)
        return LoggingLLMPlugin(plugin, self._llm_logs_dir()), model_key, routing

    def _current_base_llm(self: EngineHost) -> str:
        """``base_llm`` of the model the session's *next* prompt runs on.

        Reads :meth:`~._binding.BindingMixin._selection_settings` fresh each
        call: the machine-wide settings for an unbound session, its pending
        selection for a bound one (doc/SESSION_LLM_BINDING.md §2.1) — the
        thinking tiers describe what the next prompt will run.
        In cloud mode this is the synthetic per-vendor identity -- the vendor
        key itself (``"anthropic"``, ``"openai"``, ...), whose tier table
        lives in :data:`~kodo.llms._cloud_thinking.CLOUD_THINKING_FAMILIES`
        -- since the thinking tier is vendor-scoped, not model-scoped (one
        session talks to several of a vendor's models in a single turn, one
        per agent capability tier). ``""`` for a cloud vendor with no
        thinking family at all (none today). In local mode it is the local
        registry entry's own ``base_llm`` (``""`` for one with none, e.g.
        ``custom_hf``/``custom_file``/``custom_server_url``). Used to keep
        ``_session.thinking_level`` in sync with whatever model is actually
        selected (doc/SESSIONS.md).
        """
        settings = self._selection_settings()
        if str(settings.get("mode", "cloud")) == "cloud":
            vendor = str(settings.get("active_cloud_vendor", "anthropic"))
            return vendor if vendor in CLOUD_THINKING_FAMILIES else ""
        model_key = resolve_model_key(settings, self._top_agent_capability(), kodo_user_dir())
        entry = get_local_registry(kodo_user_dir()).get(model_key)
        return entry.base_llm if entry is not None else ""

    def _thinking_kwargs(self: EngineHost, routing: LLMRouting) -> dict[str, object]:
        """``{"thinking_level": ...}`` to splice into a ``stream_query`` call.

        Applies the session's ``thinking_level`` to every LLM call this
        session makes on its active model — not just the main turn, but every
        silent call too (compaction, ``web_search``'s tool loop) — since it is
        a session-wide setting, not a per-call one (doc/SESSIONS.md). Every
        cloud vendor now has a thinking-tier mechanism of its own
        (:data:`~kodo.llms._cloud_thinking.CLOUD_THINKING_FAMILIES`; each
        plugin translates the tier into that vendor's own request shape), so
        the only cases left that add no field at all are a vendor with no
        family and a local model with none — both of which already leave
        ``_session.thinking_level`` at ``""``.
        """
        if routing.residence == "cloud" and (routing.vendor or "") not in CLOUD_THINKING_FAMILIES:
            return {}
        if not self._session.thinking_level:
            return {}
        return {"thinking_level": self._session.thinking_level}

    def _sampling_kwargs(self: EngineHost, routing: LLMRouting) -> dict[str, object]:
        """``{"sampling": SamplingParams}`` to splice into a local ``stream_query`` call.

        This session's own per-quant sampling overrides for the currently
        active local model (doc/SAMPLING.md §9) — read fresh each call, so
        moving a slider in the chat footer's sampling modal takes effect on
        the next request with no llama-server restart. A profile's own
        sampling knobs are not a separate layer any more: they are baked
        into ``llama_args`` and take effect at launch, same as any other CLI
        flag — see :func:`kodo.llms.resolve_effective_llama_config`.

        Applies to *every* local call this session makes — the main turn, the
        compactor, ``web_search``'s tool loop — for the same reason
        :meth:`_thinking_kwargs` does: it is session-wide state, not a
        per-call argument.

        Returns:
            dict[str, object]: ``{}`` for a cloud call (``ClaudePlugin.
            stream_query`` has no such parameter) or when this session has no
            override set for the active quant, so an untouched install adds
            no request fields at all.
        """
        if routing.residence != "local":
            return {}
        model_key = self._resolve_model_key(self._top_agent_capability())
        entry = get_local_registry(kodo_user_dir()).get(model_key)
        if entry is None:
            return {}
        overrides = SamplingParams.from_json(self._session.sampling.get(entry.name))
        return {} if overrides.is_empty else {"sampling": overrides}

    async def handle_sampling_set(
        self: EngineHost, model: str, values: dict[str, object]
    ) -> tuple[bool, dict[str, float | int | list[str]]]:
        """Replace this session's sampling overrides for one local entry.

        A full replace rather than a merge — the modal always sends the
        complete set it is showing, so a parameter the user cleared has to
        disappear (an omitted parameter is not "the default", it is "don't
        send this field"; doc/SAMPLING.md §1).

        Unlike :meth:`handle_thinking_level_set`, individual bad parameters do
        **not** fail the request: ``SamplingParams.from_json`` drops unknown,
        reserved and wrong-typed entries and clamps out-of-range numbers, and
        the accepted set is echoed back so the client can adopt whatever
        actually stuck. Only an unknown *model* is rejected outright.

        Args:
            model: Local registry entry name the overrides apply to.
            values: The complete override set for *model*, straight off the
                wire (validated here, not by the caller).

        Returns:
            tuple[bool, dict[str, float | int | list[str]]]: ``(ok, stored)`` —
            *stored* is the validated set now in effect, ``{}`` when the user
            cleared everything.
        """
        if not model or model not in get_local_registry(kodo_user_dir()):
            return False, {}
        stored = SamplingParams.from_json(values).to_json()
        # Clearing every parameter drops the entry outright rather than leaving
        # an empty dict behind, so "never tuned" and "tuned, then reset" are
        # the same state on the wire and on disk.
        if stored:
            self._session.sampling[model] = dict(stored)
        else:
            self._session.sampling.pop(model, None)
        self._transient.set_sampling(model, dict(stored))
        await self._emitters.emit_state()
        return True, stored

    def _thinking_level_for_model(self: EngineHost, base_llm: str, prefer: str | None) -> str:
        """*prefer* if it is a valid thinking-tier value for *base_llm*, else the family default.

        Shared reconciliation used whenever ``_session.thinking_level`` needs
        a value for a (possibly new) *base_llm*: a resumed session prefers its
        persisted value, a brand-new one has none (``None``), and both fall back to
        *base_llm*'s family default when *prefer* is ``None`` or no longer
        valid for it (e.g. the active model changed underneath a resumed
        session while it was closed).
        """
        tiers = _thinking_tiers_for(base_llm)
        if prefer is not None and (prefer in tiers if tiers else prefer == ""):
            return prefer
        return _thinking_default_for(base_llm)

    async def _sync_thinking_level_to_model(self: EngineHost) -> None:
        """Re-derive ``thinking_level`` when the active model's identity changed.

        Fired alongside :meth:`ContextCompactor.handle_config_changed` for
        every live session on ``config.reload`` (i.e. whenever *any* window
        switches the shared local/cloud model selection — there is one
        active model, not one per session). Detects a switch the same way
        the compactor does, but reacts to thinking-family identity rather
        than context window: since the tier set is model-dependent, a switch
        to a different base model always resets to the new model's family
        default (``""`` for a non-thinking/cloud model) rather than trying to
        carry over a value that may not even be a valid tier for it.
        """
        base_llm = self._current_base_llm()
        if base_llm == self._last_thinking_base_llm:
            return
        self._last_thinking_base_llm = base_llm
        self._session.thinking_level = self._thinking_level_for_model(base_llm, prefer=None)
        self._transient.update(thinking_level=self._session.thinking_level)
        await self._emitters.emit_state()

    async def handle_thinking_level_set(self: EngineHost, value: str) -> bool:
        """Set the session's thinking-tier level, client-requested.

        Unlike ``edit_control``/``command_control`` (a fixed 3-way enum the
        engine always mirrors, coercing anything unrecognised to a safe
        default) the valid value set here depends on the session's currently
        active local model, so an invalid request is rejected outright rather
        than silently coerced — the client already knows the valid tier set
        (the server's ``thinking_families`` payload, doc/LLM_REGISTRY.md
        §4.5) and only ever sends a value from it, so rejection here is a
        safety net against a stale/racing client, not the normal path.

        Args:
            value: A tier slug valid for the active model's thinking family,
                or ``""`` if it has none.

        Returns:
            bool: ``True`` if applied, ``False`` if rejected.
        """
        base_llm = self._current_base_llm()
        tiers = _thinking_tiers_for(base_llm)
        if tiers:
            if value not in tiers:
                return False
        elif value != "":
            return False
        self._session.thinking_level = value
        self._last_thinking_base_llm = base_llm
        self._transient.update(thinking_level=value)
        await self._emitters.emit_state()
        return True

    def _llm_logs_dir(self: EngineHost) -> Path:
        """Per-session LLM request/response log dir (sessions never share one).

        ``~/.kodo/logs/llm_requests/<session_id>/`` — keeps concurrent sessions'
        logs isolated and makes the on-start clear scoped to this session only.
        """
        return self._workspace_layout.llm_requests_dir / (self._orch_session_id or "unbound")

    def _clear_llm_request_logs(self: EngineHost) -> None:
        """Remove this session's previously logged LLM requests/responses."""
        logs_dir = self._llm_logs_dir()
        if not logs_dir.is_dir():
            return
        for entry in logs_dir.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()

    def _top_agent_name(self: EngineHost) -> str:
        """Name of the top-level agent this session's selection resolves to.

        The selection is data, not a branch: the registry maps the stored value
        onto a real agent, falling back to its declared default for anything it
        does not recognize. Adding a top-level agent therefore changes nothing
        here.

        A session that stored a value naming **no** registered agent is the one
        case that does *not* take the fallback: it returns the stored value
        unchanged, so the worker sees an unavailable agent and tells the user
        which one is missing (:meth:`_handle_input_no_agent`) instead of quietly
        continuing the session as a different agent. That matters now that a
        user can uninstall the agent their session is running — and it is why
        this asks :meth:`~kodo.agents.AgentRegistry.knows_top_agent` first
        rather than reading the fallback's answer as consent.

        An **empty** selection is not a stale one — it is a session that never
        chose — so it still resolves to the default.
        """
        stored = self._session.top_agent
        if stored and not self._registry.knows_top_agent(stored):
            return stored
        return self._registry.resolve_top_agent(stored)

    def _top_agent_capability(self: EngineHost) -> str:
        """Capability tier of the current top-level agent (defaults to medium)."""
        try:
            return self._registry.get(self._top_agent_name()).capability
        except Exception:  # noqa: BLE001 — unregistered agent → safe default
            return "medium"

    async def _run_silent_return_turn(
        self: EngineHost,
        routing: LLMRouting,
        plugin: LLMPlugin,
        model_id: str,
        agent: SubAgent,
        messages: list[Message],
    ) -> tuple[dict[str, object] | None, str]:
        """One silent (un-streamed-to-feed) LLM turn for an engine-driven agent.

        Grants the agent its tools (for ``compactor`` that is just
        ``return_result``) and captures the ``return_result`` payload, plus
        the concatenated text as a fallback for a model that ignores the tool.
        Returns ``(result_or_None, text)``. The call's USD cost is folded into the
        running total; no stream/thinking events reach the feed.
        """
        text_parts: list[str] = []
        turn_end: TurnEnd | None = None
        result: dict[str, object] | None = None
        async for event in self._gateway.stream_query(
            routing=routing,
            plugin=plugin,
            sink=self._sink,
            stream_id=uuid.uuid4().hex,
            model=model_id,
            system=agent.system_prompt,
            messages=messages,
            tools=agent_tool_specs(self._registry, agent),
            cache_breakpoints=default_cache_breakpoints(messages),
            **self._thinking_kwargs(routing),
            **self._sampling_kwargs(routing),
        ):
            if isinstance(event, TokenDelta):
                text_parts.append(event.text)
            elif isinstance(event, ToolCallEvent):
                if event.tool_name == "return_result" and isinstance(event.tool_input, dict):
                    payload = event.tool_input.get("result")
                    if isinstance(payload, dict):
                        result = payload
            elif isinstance(event, TurnEnd):
                turn_end = event

        if turn_end is not None:
            self._emitters.add_cost(turn_end.usage.usd_cost)
            self._emitters.add_tokens_from_usage(turn_end.usage)
            await self._emitters.emit_usage_totals()

        return result, "".join(text_parts)

    async def _run_silent_tool_loop_turn(
        self: EngineHost,
        routing: LLMRouting,
        plugin: LLMPlugin,
        model_id: str,
        agent: SubAgent,
        messages: list[Message],
        dispatcher: ToolDispatcher,
        deadline: float | None = None,
        max_rounds: int = 60,
        on_round_text: Callable[[str], Awaitable[None]] | None = None,
        texts: SilentLoopTexts = DEFAULT_SILENT_LOOP_TEXTS,
        llm_seconds: float | None = None,
    ) -> dict[str, object] | None:
        """Drive a silent, multi-round tool-calling turn for an engine-driven agent.

        Unlike :meth:`_run_silent_return_turn` (one call, no dispatch — used by
        ``compactor``), this actually dispatches the agent's
        tool calls and loops until it returns a result. Unlike
        :meth:`_drive_subsession` (a real subsession: feed events, markers, a
        genuine subsession slot), nothing here reaches the feed and no
        subsession is opened. ``web_search`` and the security expert need the
        former's tool loop and the latter's invisibility: both run inside a
        tool call that a sub-agent can make, and subsessions cannot nest.

        Three limits, independent of each other. *deadline* and *max_rounds*
        are looked at between rounds: once one is reached, the agent gets one
        final forced turn to call ``return_result`` with whatever it has.
        *llm_seconds* also holds inside a round: it cancels a request that is
        too slow, and nothing follows. It counts only while the provider is
        working on a request (:class:`~._llm_time.LLMTimeLimit`), not while the
        request waits in the gateway.

        Cost is folded into the session total exactly like
        :meth:`_run_silent_return_turn`; no stream/thinking/tool-call events
        reach the feed, and tool dispatch skips the checkpoint/tool-call-card
        machinery :meth:`_dispatch_tool_calls` uses for a visible turn — the
        caller's *dispatcher* still runs every call through its own checks and
        the :class:`~kodo.tools.Tool` handler, just without the UI side
        effects.

        Args:
            dispatcher: Pre-built for the agent.
            deadline: Unix timestamp this run must wrap up by, or ``None``.
            max_rounds: Hard cap on LLM round-trips before the forced turn.
            on_round_text: Called with a round's assistant text, whenever the
                round produced any (whether or not it also made tool calls),
                right before that round's tool calls (if any) are dispatched.
                Lets a caller surface the agent's own narration of its
                actions/decisions (doc/WEB_SEARCH.md §6) without this method
                knowing anything about feed events or persistence — the
                caller (``_run_web_search_agent``) owns both. ``None`` skips
                narration entirely.
            texts: What the agent is told after a round without a tool call,
                and before the forced turn.
            llm_seconds: LLM time for the whole run, or ``None`` for no limit.

        Returns:
            dict[str, object] | None: The sub-agent's ``return_result``
            payload (already validated/normalized against its output schema
            by the ``return_result`` tool), or ``None`` if it never produced
            one even after the final forced turn.

        Raises:
            TimeoutError: *llm_seconds* ran out.
        """
        limit = LLMTimeLimit(llm_seconds) if llm_seconds is not None else None
        if limit is not None:
            plugin = limit.wrap(plugin)

        async def _stream(
            conversation: list[Message], cache_breakpoints: list[int]
        ) -> _SilentRound:
            reply = _SilentRound()
            async with limit.round() if limit is not None else nullcontext():
                async for event in self._gateway.stream_query(
                    routing=routing,
                    plugin=plugin,
                    sink=self._sink,
                    stream_id=uuid.uuid4().hex,
                    model=model_id,
                    system=agent.system_prompt,
                    messages=conversation,
                    tools=tools,
                    cache_breakpoints=cache_breakpoints,
                    **self._thinking_kwargs(routing),
                    **self._sampling_kwargs(routing),
                ):
                    reply.add(event)
            if reply.turn_end is not None:
                self._emitters.add_cost(reply.turn_end.usage.usd_cost)
                self._emitters.add_tokens_from_usage(reply.turn_end.usage)
                await self._emitters.emit_usage_totals()
            return reply

        tools = agent_tool_specs(self._registry, agent)

        for _round in range(max_rounds):
            reply = await _stream(messages, default_cache_breakpoints(messages))
            assistant_content: list[dict[str, object]] = []
            if reply.thinking:
                assistant_content.append(
                    self._thinking_block(reply.thinking, reply.thinking_signature)
                )

            if not reply.tool_calls:
                # No tool call this round — nudge the model rather than
                # silently ending the loop on a stray text-only reply.
                if on_round_text is not None and reply.text:
                    await on_round_text(reply.text)
                assistant_content.append({"type": "text", "text": reply.text or "(no text)"})
                messages = messages + [Message(role="assistant", content=assistant_content)]
                messages = messages + [Message(role="user", content=texts.keep_going)]
                if deadline is not None and time.time() >= deadline:
                    break
                continue

            if reply.text:
                if on_round_text is not None:
                    await on_round_text(reply.text)
                assistant_content.append({"type": "text", "text": reply.text})
            for tc in reply.tool_calls:
                assistant_content.append(
                    {
                        "type": "tool_use",
                        "id": tc.tool_use_id,
                        "name": tc.tool_name,
                        "input": tc.tool_input,
                    }
                )
            messages = messages + [Message(role="assistant", content=assistant_content)]

            tool_results: list[dict[str, object]] = []
            for tc in reply.tool_calls:
                result_text = await dispatcher.dispatch(tc.tool_name, tc.tool_input, tc.tool_use_id)
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": tc.tool_use_id, "content": result_text}
                )
            messages = messages + [Message(role="user", content=tool_results)]

            if dispatcher.stop_requested:
                return dispatcher.returned_output
            if deadline is not None and time.time() >= deadline:
                break

        if dispatcher.stop_requested:
            return dispatcher.returned_output

        # Time or rounds ran out without a result — one last forced turn:
        # tell the model plainly, and dispatch only a return_result call if
        # it makes one (this is the final word either way).
        messages = messages + [Message(role="user", content=texts.last_round)]
        reply = await _stream(messages, [0])
        for tc in reply.tool_calls:
            if tc.tool_name == "return_result":
                await dispatcher.dispatch(tc.tool_name, tc.tool_input, tc.tool_use_id)
                break
        return dispatcher.returned_output


class _SilentRound:
    """What one silent LLM round produced."""

    def __init__(self) -> None:
        self.__text: list[str] = []
        self.__thinking: list[str] = []
        self.__signature: str | None = None
        self.__tool_calls: list[ToolCallEvent] = []
        self.__turn_end: TurnEnd | None = None

    def add(self, event: StreamEvent) -> None:
        if isinstance(event, TokenDelta):
            self.__text.append(event.text)
        elif isinstance(event, ThinkingDelta):
            self.__thinking.append(event.text)
        elif isinstance(event, ThinkingSignature):
            self.__signature = event.signature
        elif isinstance(event, ToolCallEvent):
            self.__tool_calls.append(event)
        elif isinstance(event, TurnEnd):
            self.__turn_end = event

    @property
    def text(self) -> str:
        return "".join(self.__text)

    @property
    def thinking(self) -> str:
        return "".join(self.__thinking)

    @property
    def thinking_signature(self) -> str | None:
        return self.__signature

    @property
    def tool_calls(self) -> list[ToolCallEvent]:
        return self.__tool_calls

    @property
    def turn_end(self) -> TurnEnd | None:
        return self.__turn_end
