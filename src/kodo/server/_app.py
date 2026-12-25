"""aiohttp application factory and WebSocket endpoint for the Kōdo server.

The server is a machine-wide singleton: many VS Code windows connect to it, each
driving its own session.  Frames are routed by ``payload.session_id`` to the
owning :class:`~kodo.server.SessionManager` session; ``hello`` (the only frame
without a required ``session_id``) creates or resumes one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import re
import shutil
import sys
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from pathlib import Path
from typing import cast

from aiohttp import web
from huggingface_hub.errors import GatedRepoError

from kodo.agents import (
    KIND_AGENT,
    KIND_SUBAGENT,
    AgentCopyError,
    AgentInstallError,
    AgentLoadError,
    AgentRegistry,
    AgentValidator,
    UserAgentDeleteError,
    UserAgentStore,
    copy_agent,
    copy_sources,
    install_source,
    plan_copy,
    scan_source,
    write_agent_schemas,
)
from kodo.binutils import ensure_all_utils
from kodo.harbor import AGENT_BASICS_SUITE, TERMINUS_2, HarborRunError, ListedModel, SuiteCatalog
from kodo.llms import (
    CATALOG_VENDORS,
    CLOUD_THINKING_FAMILIES,
    DEFAULT_BEDROCK_REGION,
    ENGINE_DS4,
    CloudModelInfo,
    LLMGateway,
    LocalLLMEntry,
    add_local_entry,
    add_profile,
    clear_llama_server_override_path,
    detect_ram_gb,
    detect_vram_gb,
    get_active_profile,
    get_bedrock_catalog,
    get_bedrock_tier_default,
    get_cloud_catalog_status,
    get_cloud_deprecated_model_ids,
    get_cloud_registry,
    get_cloud_tier_default,
    get_cloud_vendor_display_name,
    get_knob_selections,
    get_llama_server_override_path,
    get_local_registry,
    get_openrouter_catalog,
    get_profiles,
    get_selected_mtp_sidecar,
    is_historical_family,
    llama_arg_catalog_to_json,
    local_thinking_default_tier,
    local_thinking_family,
    local_thinking_tiers,
    parse_llama_args,
    parse_llama_args_text,
    refresh_bedrock_catalog,
    refresh_cloud_catalog,
    refresh_openrouter_catalog,
    remove_local_entry,
    remove_profile,
    resolve_default_profile_args,
    run_openrouter_catalog_refresh_loop,
    sampling_specs_to_json,
    set_active_profile,
    set_knobs,
    set_llama_server_override_path,
    update_profile,
    user_catalog_entry_names,
)
from kodo.llms.bedrock import BedrockTokenError, list_bedrock_profiles, mint_bedrock_token
from kodo.llms.ds4 import (
    DS4_BUILDS,
    DS4_COMMIT,
    DS4_MAIN_BUILD,
    Ds4Build,
    ds4_build_for,
    ds4_install_problem,
    ds4_model_for,
    find_ds4_install,
    find_ds4_installs,
    install_ds4_builds,
    install_ds4_model,
    uninstall_ds4,
)
from kodo.llms.llamacpp import (
    LlamaInstall,
    LlamaServer,
    LlamaServerConfig,
    RemoteLlamaEndpoint,
    build_exists,
    download_mtp_sidecars,
    ensure_llama_running,
    fetch_latest_build_number,
    find_installed,
    find_running_server,
    get_local_model_manager,
    install_llamacpp,
    missing_mtp_sidecars,
    plan_llama_command,
    prune_mtp_sidecars,
    purge_unknown_local_models,
    uninstall_llamacpp,
    update_llamacpp,
)
from kodo.llms.local import LocalModelError
from kodo.llms.model_import import LocalCatalogService, ModelImportError
from kodo.notes import SCOPE_GLOBAL, NoteError, NoteStore
from kodo.project import (
    ProjectLayoutError,
    WorkspaceLayout,
    kodo_agents_dir,
    kodo_notes_dir,
    kodo_skills_dir,
    kodo_user_dir,
    write_starter_kodo_md,
)
from kodo.runtime import (
    CLOUD_TIERS,
    CheckpointState,
    MirrorDirtyError,
    delete_global_security_rules,
    list_global_security_rules,
    notes_delivery,
)
from kodo.skills import (
    GitNotAvailableError,
    Skill,
    SkillDeleteError,
    SkillInstallError,
    SkillStore,
    install_local_skill,
    install_skills,
    scan_repository,
)
from kodo.titling import (
    DEFAULT_HOUSEKEEPER_LLM_ID,
    HOUSEKEEPER_LLM_OPTIONS,
    start_titling,
    stop_titling,
)
from kodo.transport import (
    EVT_DS4_INSTALL_PROGRESS,
    EVT_ERROR,
    EVT_HF_TOKEN_REVOKE,
    EVT_LLAMA_STATE,
    EVT_LLAMACPP_INSTALL_PROGRESS,
    EVT_LOCAL_LLM_REGISTRY_STATE,
    EVT_LOCAL_LLM_UPDATES_AVAILABLE,
    MSG_AGENT_RUN,
    MSG_AGENT_SET,
    MSG_AGENTS_COPY,
    MSG_AGENTS_COPY_SCAN,
    MSG_AGENTS_DELETE,
    MSG_AGENTS_INSTALL,
    MSG_AGENTS_INSTALL_SCAN,
    MSG_AGENTS_LIST,
    MSG_AGENTS_RELOAD,
    MSG_AGENTS_VALIDATE,
    MSG_BEDROCK_MODELS_REFRESH,
    MSG_BEDROCK_PROFILES_LIST,
    MSG_BEDROCK_TOKEN_GENERATE,
    MSG_CHECKPOINT_LIST,
    MSG_CHECKPOINT_REDO,
    MSG_CHECKPOINT_ROLL_FORWARD,
    MSG_CHECKPOINT_ROLLBACK,
    MSG_CHECKPOINT_UNDO,
    MSG_CLOUD_MODELS_REFRESH,
    MSG_COMMAND_CONTROL_SET,
    MSG_COMMAND_SCREENING_GET,
    MSG_COMMAND_SCREENING_SET,
    MSG_COMPACT_NOW,
    MSG_CONFIG_RELOAD,
    MSG_DEFAULT_AGENT_GET,
    MSG_DEFAULT_AGENT_SET,
    MSG_DS4_INSTALL,
    MSG_DS4_STATUS,
    MSG_DS4_UNINSTALL,
    MSG_EDIT_CONTROL_SET,
    MSG_HARBOR_OPTIONS,
    MSG_HARBOR_RUN,
    MSG_HELLO,
    MSG_HOUSEKEEPER_LLM_GET,
    MSG_HOUSEKEEPER_LLM_SET,
    MSG_LLAMA_SERVER_OVERRIDE_REMOVE,
    MSG_LLAMA_SERVER_OVERRIDE_SET,
    MSG_LLAMA_START,
    MSG_LLAMA_STOP,
    MSG_LLAMACPP_INSTALL,
    MSG_LLAMACPP_UNINSTALL,
    MSG_LLAMACPP_UPDATE,
    MSG_LLAMACPP_VERSION_INFO,
    MSG_LLM_SELECTION_CAPTURE,
    MSG_LOCAL_LLM_ADD_FILE,
    MSG_LOCAL_LLM_ADD_PROFILE,
    MSG_LOCAL_LLM_ADD_SERVER_URL,
    MSG_LOCAL_LLM_CHECK_UPDATES,
    MSG_LOCAL_LLM_HF_SEARCH,
    MSG_LOCAL_LLM_INSTALL,
    MSG_LOCAL_LLM_PAUSE,
    MSG_LOCAL_LLM_REGISTRY_GET,
    MSG_LOCAL_LLM_REMOVE,
    MSG_LOCAL_LLM_REMOVE_PROFILE,
    MSG_LOCAL_LLM_RESUME,
    MSG_LOCAL_LLM_SET_ACTIVE_PROFILE,
    MSG_LOCAL_LLM_SET_KNOBS,
    MSG_LOCAL_LLM_UNINSTALL,
    MSG_LOCAL_LLM_UPDATE,
    MSG_LOCAL_LLM_UPDATE_PROFILE,
    MSG_MODE_SET,
    MSG_NOTES_SETTINGS_GET,
    MSG_NOTES_SETTINGS_SET,
    MSG_OPENROUTER_MODELS_REFRESH,
    MSG_PROJECT_CREATE,
    MSG_PROMPT_SUBMIT,
    MSG_SAMPLING_SET,
    MSG_SECURITY_ADD_RULE,
    MSG_SECURITY_RULES_DELETE,
    MSG_SECURITY_RULES_LIST,
    MSG_SERVER_SHUTDOWN,
    MSG_SESSION_DELETE,
    MSG_SESSION_DELETE_BY_ID,
    MSG_SESSION_LIST,
    MSG_SESSION_RELEASE,
    MSG_SESSION_SECURITY_RULES_DELETE,
    MSG_SESSION_SECURITY_RULES_LIST,
    MSG_SKILLS_DELETE,
    MSG_SKILLS_INSTALL,
    MSG_SKILLS_INSTALL_LOCAL,
    MSG_SKILLS_INSTALL_SCAN,
    MSG_SKILLS_LIST,
    MSG_STOP,
    MSG_STUCK_DETECTION_GET,
    MSG_STUCK_DETECTION_SET,
    MSG_THINKING_LEVEL_SET,
    MSG_TOP_AGENTS_LIST,
    MSG_WORKSPACE_FOLDERS,
    SREQ_HF_TOKEN_REQUEST,
    Connection,
    Envelope,
)

from ._config import Config
from ._connection_registry import (
    CONNECTION_REGISTRY_KEY,
    ConnectionRegistry,
    HandlerFn,
    Request,
)
from ._harbor_job import HarborJobs, push_trial_activity
from ._screening import (
    ConfinementLifetime,
    handle_security_add_rule,
    make_command_screening_get_handler,
    make_command_screening_set_handler,
    make_confinement,
)
from ._session import Session
from ._session_manager import SessionManager

_log = logging.getLogger(__name__)

_SERVER_VERSION: str = "0.2.0b1"
_MANAGER_KEY: web.AppKey[SessionManager] = web.AppKey("session_manager")
_HARBOR_JOBS_KEY: web.AppKey[HarborJobs] = web.AppKey("harbor_jobs")
_CONFINEMENT_KEY: web.AppKey[ConfinementLifetime | None] = web.AppKey("confinement")

# Agents directory: kodo/agents/ next to kodo/server/
_AGENTS_DIR = Path(__file__).parent.parent / "agents"


# ------------------------------------------------------------------
# Startup validation + logging
# ------------------------------------------------------------------


def _check_git_on_path() -> None:
    if shutil.which("git") is None:
        _log.error("'git' is not on PATH.  Kōdo requires git.")
        sys.exit(1)


def _setup_log_file(layout: WorkspaceLayout, log_level: str) -> None:
    layout.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        layout.server_log,
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.setLevel(log_level)
    logging.getLogger().addHandler(handler)
    _log.info("Log file: %s", layout.server_log)


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


async def _require_session(req: Request) -> Session | None:
    """Resolve the request's session, replying with an error if unknown."""
    if req.session is not None:
        return req.session
    await req.reply(
        {
            "type": "error",
            "code": "unknown_session",
            "message": f"No such session: {req.session_id!r}",
            "recoverable": True,
        }
    )
    return None


# ------------------------------------------------------------------
# hello — create or resume a session, bind the connection
# ------------------------------------------------------------------


def _make_hello_handler(config: Config) -> HandlerFn:
    async def _handle_hello(req: Request) -> None:
        payload = req.env.payload
        window_id = str(payload.get("window_id") or req.connection.id)
        role = str(payload.get("role") or "session")

        # A control connection (the window's sidebar) drives window-global,
        # session-less frames only (llama / model management, session.list).
        # It must NOT create or bind a session — it just needs the
        # model/llama snapshot.
        if role == "control":
            _log.info(
                "Hello (control) from client=%s window=%s",
                payload.get("client", "unknown"),
                window_id[:8],
            )
            await req.reply(
                {
                    "type": "hello.ack",
                    "role": "control",
                    "server_version": _SERVER_VERSION,
                    **_llama_payload(config.reload_settings()),
                }
            )
            return

        await _handle_session_hello(req, config, payload, window_id)

    return _handle_hello


async def _handle_session_hello(
    req: Request, config: Config, payload: dict[str, object], window_id: str
) -> None:

    requested = str(payload.get("session_id") or "")
    _log.info(
        "Hello from client=%s window=%s session=%s",
        payload.get("client", "unknown"),
        window_id[:8],
        requested or "<new>",
    )

    if requested:
        session = await req.manager.open(requested, window_id)
        if session is None:
            await req.reply({"type": "hello.ack", "error": "session_in_use"})
            return
    else:
        # `greet: false` — the client is about to `agent.run` this session
        # (doc/WS_PROTOCOL.md §4.1), so it gets no opening greeting.
        session = await req.manager.create(window_id, greet=payload.get("greet") is not False)

    await req.manager.bind_connection(session, req.connection)

    await req.reply(
        {
            "type": "hello.ack",
            "server_version": _SERVER_VERSION,
            "session_id": session.id,
            "state": session.engine.session.to_dict(),
            **_llama_payload(config.reload_settings()),
        }
    )

    await session.channel.send(Envelope.make_event("state", session.engine.session.to_dict()))
    await session.channel.send(
        Envelope.make_event(
            "session.name",
            {"session_id": session.id, "name": session.engine.session_name},
        )
    )
    history = await session.engine.full_history()
    if history["entries"]:
        await session.channel.send(Envelope.make_event("session.history", history))
    # A benchmark session's agent activity lives only in its job directory.
    await push_trial_activity(session)

    # Running usage totals (WS_PROTOCOL.md §5.7) aren't part of the `state`
    # snapshot above, so push them explicitly here — otherwise a (re)connecting
    # client's status line would show stale or zeroed totals until the next
    # real LLM call, even though the persisted totals already survived a
    # resume.
    await session.engine.push_usage_totals()

    # Only now replay anything buffered while this session was disconnected
    # (e.g. a mid-turn tool_call whose frame never reached the old socket),
    # plus any still-unanswered approval/question/permission/API-key prompt
    # (SessionManager.replay_backlog). These must land strictly after
    # session.history above, or the webview's reducer can see a live
    # tool_call before history and permanently drop the scrollback (its
    # "history already applied" guard trips on the wrong condition — see
    # kodo-vsix reducer.ts).
    await req.manager.replay_backlog(session)


def _local_entry_installed_path(entry: LocalLLMEntry, kodo_dir: Path) -> str | None:
    """Absolute path to *entry*'s files on disk, once installed — else ``None``.

    Backs both ``installed`` (non-``None`` means installed) and
    ``installed_path`` (what "Show me local files" reveals) in the wire
    payload below.
    """
    if entry.kind == "custom_server_url":
        return None  # not a local file at all
    if entry.kind == "custom_file":
        return entry.path if Path(entry.path).is_file() else None
    path = get_local_model_manager(kodo_dir).get_model_path(entry.name)
    return str(path) if path is not None else None


def _local_entry_installed(entry: LocalLLMEntry, kodo_dir: Path) -> bool:
    if entry.kind == "custom_server_url":
        return True
    return _local_entry_installed_path(entry, kodo_dir) is not None


def _thinking_families_payload(registry: dict[str, LocalLLMEntry]) -> dict[str, object]:
    """``base_llm -> {family, tiers, default}`` for every base model with a
    thinking-tier mechanism (see ``kodo.llms.local_thinking_family``), plus one
    synthetic entry per **cloud vendor** (``"anthropic"``, ``"openai"``, ... —
    the vendor key itself, not a real local registry entry), whose
    session-controlled reasoning tier rides the exact same machinery.

    Server-computed rather than a second table hardcoded in kodo-vsix, since
    family membership already lives in ``kodo.llms.local_registry._thinking``
    (local) and ``kodo.llms._cloud_thinking`` (cloud) as the single source of
    truth — the same two tables the engine validates ``thinking_level.set``
    against — so a duplicate client-side copy would risk drifting out of sync.
    """
    base_llms = {e.base_llm for e in registry.values() if e.base_llm}
    payload: dict[str, object] = {
        base_llm: {
            "family": local_thinking_family(base_llm),
            "tiers": list(local_thinking_tiers(base_llm)),
            "default": local_thinking_default_tier(base_llm),
        }
        for base_llm in base_llms
        if local_thinking_family(base_llm) is not None
    }
    for vendor, entry in CLOUD_THINKING_FAMILIES.items():
        payload[vendor] = {
            "family": entry.family,
            "tiers": list(entry.tiers),
            "default": entry.default,
        }
    return payload


def _knob_defs_payload(registry: dict[str, LocalLLMEntry]) -> dict[str, object]:
    """Every knob any entry offers, **deduplicated by id**.

    Knobs are overwhelmingly shared — every catalog entry offers the same
    six, and the only per-family ones are the YaRN context knobs and the MTP
    knob — so repeating each definition (five options, each with a paragraph
    of help text) on every entry would dominate the payload. Entries carry a
    list of knob ids instead and look them up here. Every catalog file (shipped
    or under ``~/.kodo/local_llms/``) resolves its knob ids through one table,
    ``KNOBS_BY_ID``, so two entries never disagree about what one id means and
    this flattening is lossless.
    """
    defs: dict[str, object] = {}
    for entry in registry.values():
        for knob in entry.knobs:
            if knob.id in defs:
                continue
            defs[knob.id] = {
                "id": knob.id,
                "name": knob.name,
                "description": knob.description,
                "kind": knob.kind.value,
                "advanced": knob.advanced,
                "default": knob.resolved_default(),
                "options": [
                    {
                        "id": option.id,
                        "name": option.name,
                        "description": option.description,
                        "llama_args": option.llama_args,
                        "env": option.env,
                    }
                    for option in knob.options
                ],
                "flag": knob.flag,
                "minimum": knob.minimum,
                "maximum": knob.maximum,
                "step": knob.step,
                "unset_label": knob.unset_label,
            }
    return defs


def _profiles_payload(entry: LocalLLMEntry, kodo_dir: Path) -> list[dict[str, object]]:
    """*entry*'s user-defined profiles. Never includes the Default profile —
    that one has no stored args (see ``default_profile_args`` instead)."""
    return [
        {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "llama_args": p.llama_args,
        }
        for p in get_profiles(kodo_dir, entry)
    ]


def _local_registry_payload() -> dict[str, object]:
    """The ``{local_registry, llama_server_override_path, detected_vram_gb,
    detected_ram_gb, thinking_families}`` shape shared by ``hello.ack`` and
    every ``local_llm.registry_state`` event.

    Download-in-progress state is deliberately **not** part of this payload —
    kodo-vsix reads ``manager-state.json`` directly off disk instead of
    waiting for a WS push (see doc/LOCAL_MODEL_MANAGER.md §11 and
    doc/LLM_REGISTRY.md §4.4); this keeps every open window in eventually-
    consistent agreement without the server needing to track or broadcast to
    more than the single connection that issued each request.
    """
    kodo_dir = kodo_user_dir()
    registry = get_local_registry(kodo_dir)
    user_catalog = user_catalog_entry_names(kodo_dir)
    local_payload = [
        {
            "name": e.name,
            "kind": e.kind,
            # Defined by a file in ~/.kodo/local_llms/ (a hardcoded_hf entry
            # either way) — kodo-vsix's user-installed vs built-in label, and
            # whether local_llm.remove accepts the name.
            "user_catalog": e.name in user_catalog,
            # Superseded, or released before the cutoff (kodo.llms.
            # is_historical_family) — kodo-vsix lists the entry under
            # "Historical LLM quants" instead of "Modern LLM quants".
            "historical": is_historical_family(e.base_llm),
            "description": e.description,
            "repo_id": e.repo_id,
            "filename": e.filename,
            "path": e.path,
            "url": e.url,
            "installed": _local_entry_installed(e, kodo_dir),
            "installed_path": _local_entry_installed_path(e, kodo_dir),
            "base_llm": e.base_llm,
            "quant_author": e.quant_author,
            "quant_type": e.quant_type,
            "size_hint": e.size_hint,
            "gpu_tip": e.gpu_tip,
            "mac_tip": e.mac_tip,
            "min_memory": e.min_memory,
            "memory": e.memory,
            "llm_author": e.llm_author,
            "license_name": e.license_name,
            "license_url": e.license_url,
            "llamacpp_version": e.llamacpp_version,
            # "llamacpp" or "ds4" (DwarfStar, doc/DS4_BACKEND.md) — a ds4
            # entry needs no llama.cpp build, so its llamacpp_version is 0.
            "engine": e.engine,
            "context_window": e.context_window,
            "knobs": [k.id for k in e.knobs],
            "knob_selections": get_knob_selections(kodo_dir, e),
            # What those selections currently resolve to. Sent so the client
            # can show the effective context size (and the exact flags a knob
            # change produced) without re-implementing knob composition or
            # making a round trip — see doc/LLM_REGISTRY.md §4.6.
            "default_profile_args": resolve_default_profile_args(kodo_dir, e)
            if e.kind != "custom_server_url"
            else {},
            "profiles": _profiles_payload(e, kodo_dir),
            "active_profile": get_active_profile(kodo_dir, e.name),
        }
        for e in registry.values()
    ]
    return {
        "local_registry": local_payload,
        "llama_server_override_path": get_llama_server_override_path(kodo_dir),
        "detected_vram_gb": detect_vram_gb(),
        "detected_ram_gb": detect_ram_gb(),
        "thinking_families": _thinking_families_payload(registry),
        # Knob definitions, deduplicated across every entry — see
        # _knob_defs_payload. Entries reference these by id.
        "knob_defs": _knob_defs_payload(registry),
        # Static table, shipped with the registry rather than with every
        # per-session `state` push (it is ~27 entries of help text and
        # never changes at runtime). kodo-vsix renders the sampling modal
        # from this instead of hardcoding a second copy — same reasoning as
        # `thinking_families` above. See doc/SAMPLING.md.
        "sampling_specs": sampling_specs_to_json(),
        # The curated llama-server flag table the user-defined profile editor's
        # "Add argument" picker renders from (doc/LLM_REGISTRY.md §4.7). Static,
        # shipped here for the same reason `sampling_specs` is.
        "llama_arg_catalog": llama_arg_catalog_to_json(),
    }


def _cloud_model_payload(model: CloudModelInfo) -> dict[str, object]:
    """One catalog model as ``cloud_registry[vendor].models[]`` carries it (doc/WS_PROTOCOL.md).

    ``pricing`` is the base tier only, USD per million tokens; ``None`` means
    "price unknown".
    """
    pricing = model.pricing
    return {
        "model_id": model.model_id,
        "name": model.name,
        "description": model.description,
        "recommendation": model.recommendation,
        "context_window": model.context_window,
        "max_output_tokens": model.max_output_tokens,
        "pricing": (
            {
                "input": pricing.base.input,
                "output": pricing.base.output,
                "cache_write": pricing.base.cache_write,
                "cache_read": pricing.base.cache_read,
            }
            if pricing is not None
            else None
        ),
        "thinking_tiers": list(model.thinking_tiers),
        "thinking_default": model.thinking_default,
    }


def _cloud_vendor_payload(
    vendor: str, kodo_dir: Path, settings: Mapping[str, object]
) -> dict[str, object]:
    """One catalog vendor's ``cloud_registry`` object (and ``cloud.models.refresh.ack`` registry).

    Visible models only; ``fetched_at`` is ``None`` while the shipped snapshot
    is in use, ``refresh_error`` the last refresh failure in this process, and
    ``tier_defaults`` each effort tier's default model (doc/CLOUD_CATALOG.md D2)
    under the current *settings* (Meta's ``meta_contributor_tier`` moves them),
    and ``deprecated_model_ids`` the hidden models a stored pick may still name
    (it keeps working, unlike an id the catalog no longer lists at all).
    """
    status = get_cloud_catalog_status(vendor, kodo_dir)
    return {
        "display_name": get_cloud_vendor_display_name(vendor),
        "fetched_at": status.fetched_at,
        "refresh_error": status.refresh_error,
        "tier_defaults": {
            tier: get_cloud_tier_default(vendor, tier, kodo_dir, settings) for tier in CLOUD_TIERS
        },
        "models": [_cloud_model_payload(m) for m in get_cloud_registry(kodo_dir).get(vendor, ())],
        "deprecated_model_ids": list(get_cloud_deprecated_model_ids(vendor, kodo_dir)),
    }


def _cloud_registry_payload(kodo_dir: Path, settings: Mapping[str, object]) -> dict[str, object]:
    """``hello.ack``'s ``cloud_registry``: every catalog vendor's object."""
    return {vendor: _cloud_vendor_payload(vendor, kodo_dir, settings) for vendor in CATALOG_VENDORS}


def _openrouter_catalog_payload(kodo_dir: Path) -> list[dict[str, object]]:
    """The cached OpenRouter catalog, wire-shaped for ``hello.ack``'s
    ``openrouter_catalog`` field and the ``openrouter.models.refresh.ack``
    reply — same fields either way (kodo-vsix's ``OpenRouterModelInfo``
    mirror expects one shape regardless of which message delivered it).

    Drivable, non-deprecated models only (doc/CLOUD_CATALOG.md D1): a model
    OpenRouter has set an ``expiration_date`` on is left out, though a
    session that already picked it keeps running it.
    """
    return [
        {
            "id": m.id,
            "name": m.name,
            "context_length": m.context_length,
            "price_prompt": m.price_prompt,
            "price_completion": m.price_completion,
            "price_cache_read": m.price_cache_read,
            "price_cache_write": m.price_cache_write,
            "supports_reasoning": m.supports_reasoning,
            "max_completion_tokens": m.max_completion_tokens,
            "reasoning_efforts": (
                list(m.reasoning_efforts) if m.reasoning_efforts is not None else None
            ),
            "reasoning_default": m.reasoning_default,
            "reasoning_mandatory": m.reasoning_mandatory,
            "alias_target": m.alias_target,
        }
        for m in get_openrouter_catalog(kodo_dir)
    ]


def _bedrock_catalog_payload(kodo_dir: Path, region: str) -> list[dict[str, object]]:
    """The cached Bedrock catalog for *region*, wire-shaped for ``hello.ack``'s
    ``bedrock_catalog`` field and the ``bedrock.models.refresh.ack`` reply —
    same fields either way (kodo-vsix's ``BedrockModelInfo`` mirror expects
    one shape regardless of which message delivered it).

    ``[]`` both before the first fetch *and* whenever the cache holds a
    different region's catalog — the client treats an empty list as "ask for a
    refresh", which is what makes a region change re-populate the picker with
    no extra invalidation message (see kodo.llms._bedrock_catalog). Models
    Kōdo cannot drive are left out. ``pricing`` is the base tier of this id's
    price in *region*, USD per million tokens; ``None`` means "price unknown".
    """
    out: list[dict[str, object]] = []
    for m in get_bedrock_catalog(kodo_dir, region):
        pricing = m.pricing
        out.append(
            {
                "id": m.id,
                "name": m.name,
                "provider": m.provider,
                "context_length": m.context_length,
                "inference_profile": m.inference_profile,
                "supports_streaming": m.supports_streaming,
                "base_model_id": m.base_model_id,
                "max_output_tokens": m.max_output_tokens,
                "pricing": (
                    {
                        "input": pricing.base.input,
                        "output": pricing.base.output,
                        "cache_write": pricing.base.cache_write,
                        "cache_read": pricing.base.cache_read,
                    }
                    if pricing is not None
                    else None
                ),
                "thinking_tiers": list(m.thinking_tiers),
                "thinking_default": m.thinking_default,
                "tool_use": m.tool_use,
                "prompt_caching": m.prompt_caching,
            }
        )
    return out


def _bedrock_region(settings: Mapping[str, object] | None) -> str:
    return str((settings or {}).get("bedrock_region", "") or DEFAULT_BEDROCK_REGION)


def _bedrock_tier_defaults_payload(kodo_dir: Path, region: str) -> dict[str, str]:
    """The model each Bedrock effort tier runs in *region* when the user picked none."""
    return {tier: get_bedrock_tier_default(kodo_dir, region, tier) for tier in CLOUD_TIERS}


def _llama_payload(settings: dict[str, object] | None = None) -> dict[str, object]:
    kodo_dir = kodo_user_dir()
    llama = find_installed(kodo_dir)
    active = LlamaServer.get_active_llama_server()
    llama_is_running = active is not None and active.is_running
    active_vendor = str((settings or {}).get("active_cloud_vendor", "anthropic"))
    return {
        "cloud_registry": _cloud_registry_payload(kodo_dir, settings or {}),
        "active_cloud_vendor": active_vendor,
        # OpenRouter's own fetched/cached catalog -- see
        # kodo.llms._openrouter_catalog's module docstring.
        "openrouter_catalog": _openrouter_catalog_payload(kodo_dir),
        # Same deal, per-region and credential-gated -- see
        # kodo.llms._bedrock_catalog's module docstring for why this one has
        # no background refresh loop behind it.
        "bedrock_catalog": _bedrock_catalog_payload(kodo_dir, _bedrock_region(settings)),
        "bedrock_tier_defaults": _bedrock_tier_defaults_payload(
            kodo_dir, _bedrock_region(settings)
        ),
        **_local_registry_payload(),
        "llama_installed": llama is not None,
        "llama_version": f"b{llama.build}" if llama is not None else None,
        "llama_running": llama_is_running,
        "llama_model": active.model_name if llama_is_running and active is not None else None,
    }


# ------------------------------------------------------------------
# Session list / release
# ------------------------------------------------------------------


async def _handle_session_list(req: Request) -> None:
    """``session.list`` (WS_PROTOCOL.md §7.1b). *physical_root*/*folders* are
    optional — the requesting window's own current workspace shape, used to
    compute each locked session's ``workspace.compatible`` flag
    (:func:`~kodo.state.workspace_shape_compatible`). Parsing mirrors
    ``_handle_workspace_folders``'s exact idiom below."""
    physical_root = str(req.env.payload.get("physical_root", ""))
    raw_folders = req.env.payload.get("folders", {})
    folders = (
        {str(k): str(v) for k, v in raw_folders.items()} if isinstance(raw_folders, dict) else {}
    )
    await req.reply(
        {
            "type": "session.list.ack",
            "sessions": req.manager.list_sessions(physical_root=physical_root, folders=folders),
        }
    )


async def _handle_session_release(req: Request) -> None:
    if req.session_id:
        req.manager.release(req.session_id)
    await req.reply({"type": "session.release.ack"})


def _make_session_delete_handler(jobs: HarborJobs) -> HandlerFn:
    """Build ``session.delete``, which also ends the session's benchmark run, if any."""

    async def _handle(req: Request) -> None:
        if req.session_id:
            await jobs.discard(req.session_id)
        await _handle_session_delete(req)

    return _handle


def _make_session_delete_by_id_handler(jobs: HarborJobs) -> HandlerFn:
    """Build ``session.delete_by_id``, which also ends the session's benchmark run, if any."""

    async def _handle(req: Request) -> None:
        if req.session_id:
            await jobs.discard(req.session_id)
        await _handle_session_delete_by_id(req)

    return _handle


async def _handle_session_delete(req: Request) -> None:
    """Delete the session's files; on success close the socket, else reply error.

    The client reads a clean socket closure as confirmation (and closes the tab);
    on error it keeps the socket open and surfaces ``message``.
    """
    session = await _require_session(req)
    if session is None:
        return
    try:
        await req.manager.delete(req.session_id)
    except Exception as exc:  # noqa: BLE001 — any failure is reported to the client
        _log.exception("Failed to delete session %s", req.session_id)
        await req.reply({"type": "session.delete.error", "message": str(exc)})
        return
    # The session is gone: close the socket so the client treats the closure as
    # success. (drop_connection is a no-op now — delete() already detached it.)
    await req.connection.ws.close()


async def _handle_session_delete_by_id(req: Request) -> None:
    """Delete an arbitrary session by id from a management UI (e.g. the Kōdo
    Settings panel's "Sessions" list), over any connection — typically the
    control connection, not that session's own tab. Unlike
    ``_handle_session_delete`` this replies with an ack/error and never
    closes the request's socket, since that socket isn't dedicated to this
    one session.
    """
    session_id = req.session_id
    if not session_id:
        await req.reply(
            {
                "type": "session.delete_by_id.error",
                "message": "No session_id given.",
            }
        )
        return
    try:
        await req.manager.delete(session_id)
    except Exception as exc:  # noqa: BLE001 — any failure is reported to the client
        _log.exception("Failed to delete session %s", session_id)
        await req.reply({"type": "session.delete_by_id.error", "message": str(exc)})
        return
    await req.reply({"type": "session.delete_by_id.ack", "session_id": session_id})


# ------------------------------------------------------------------
# Global security rules (machine-wide, control connection) — Kōdo Settings
# panel's "Global Allow-Rules" section (doc/SECURITY_RULES_PLAN.md §Phase 3
# item 2). Session-scoped rules are handled just below — they live in
# per-session runtime state rather than this machine-wide store.
# ------------------------------------------------------------------


async def _handle_security_add_rule(req: Request) -> None:
    session = await _require_session(req)
    if session is not None:
        await handle_security_add_rule(req)


async def _handle_security_rules_list(req: Request) -> None:
    await req.reply({"type": "security.rules.list.ack", "rules": list_global_security_rules()})


async def _handle_security_rules_delete(req: Request) -> None:
    raw = req.env.payload.get("rules", [])
    rules = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    updated = delete_global_security_rules(rules)
    await req.reply({"type": "security.rules.delete.ack", "rules": updated})


# ------------------------------------------------------------------
# Session-scoped security rules (control connection, arbitrary session_id) —
# Kōdo Settings panel's "Sessions" → "Session Settings" modal
# (doc/SECURITY_RULES_PLAN.md §Phase 3 item 2's session-scope follow-up).
# ------------------------------------------------------------------


async def _handle_session_security_rules_list(req: Request) -> None:
    session_id = req.session_id
    rules = req.manager.list_session_security_rules(session_id) if session_id else []
    await req.reply({"type": "session.security_rules.list.ack", "rules": rules})


async def _handle_session_security_rules_delete(req: Request) -> None:
    session_id = req.session_id
    raw = req.env.payload.get("rules", [])
    rules = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    updated = req.manager.delete_session_security_rules(session_id, rules) if session_id else []
    await req.reply({"type": "session.security_rules.delete.ack", "rules": updated})


# ------------------------------------------------------------------
# Stuck-agent watchdog settings (machine-wide, control connection) — Kōdo
# Settings panel's "General" section (doc/STUCK_DETECTION.md §2.2, doc/
# SETTINGS.md §2.6). settings.json's stuck_detection block is read fresh per
# stall check, so unlike model selection this never needs a config.reload
# notification for a live session to pick up a change.
# ------------------------------------------------------------------

_STUCK_DETECTION_ACTIVE_VALUES = ("off", "local_only", "local_and_cloud")
_STUCK_DETECTION_SCOPE_VALUES = ("top_level", "top_level_and_subagents")


def _stuck_detection_payload(raw: dict[str, object]) -> dict[str, object]:
    """Defensively parse/clamp a ``stuck_detection`` block to its three fields.

    Mirrors ``kodo.runtime._engine._watchdog``'s own defensive parsing (kept
    as a separate copy rather than an import — ``_watchdog`` is a private
    module of a different package) so an unrecognised/missing value here
    falls back to the same documented default the watchdog itself would use,
    both when reading the file back and when validating a client's `.set`.
    """
    active = raw.get("active")
    scope = raw.get("scope")
    return {
        "active": active if active in _STUCK_DETECTION_ACTIVE_VALUES else "local_only",
        "scope": scope if scope in _STUCK_DETECTION_SCOPE_VALUES else "top_level_and_subagents",
        "auto_unstuck_interactive": bool(raw.get("auto_unstuck_interactive", False)),
    }


def _persist_stuck_detection(block: dict[str, object]) -> None:
    """Write the ``stuck_detection`` block into settings.json.

    Patches the raw user file (not the merged defaults view), so unrelated
    keys the user never set stay absent.
    """
    path = WorkspaceLayout().settings_json
    data: dict[str, object] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (json.JSONDecodeError, OSError) as exc:
            _log.warning("Rewriting unreadable settings file %s: %s", path, exc)
    data["stuck_detection"] = block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_stuck_detection_get_handler(config: Config) -> HandlerFn:
    async def _handle_stuck_detection_get(req: Request) -> None:
        settings = config.reload_settings()
        raw = settings.get("stuck_detection")
        raw = raw if isinstance(raw, dict) else {}
        await req.reply({"type": "stuck_detection.get.ack", **_stuck_detection_payload(raw)})

    return _handle_stuck_detection_get


async def _handle_stuck_detection_set(req: Request) -> None:
    block = _stuck_detection_payload(req.env.payload)
    _persist_stuck_detection(block)
    await req.reply({"type": "stuck_detection.set.ack", **block})


# ------------------------------------------------------------------
# notes_settings.get / notes_settings.set (doc/WS_PROTOCOL.md §7.6q,
# doc/SETTINGS.md §2.9) — how notes reach an agent. Same raw-file
# read-modify-write persistence as stuck_detection above.
# ------------------------------------------------------------------


def _persist_notes_delivery(delivery: str) -> None:
    """Write ``notes.delivery`` into settings.json.

    Patches the raw user file (not the merged defaults view), so unrelated
    keys the user never set stay absent.
    """
    path = WorkspaceLayout().settings_json
    data: dict[str, object] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (json.JSONDecodeError, OSError) as exc:
            _log.warning("Rewriting unreadable settings file %s: %s", path, exc)
    data["notes"] = {"delivery": delivery}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_notes_settings_get_handler(config: Config) -> HandlerFn:
    async def _handle_notes_settings_get(req: Request) -> None:
        delivery = notes_delivery(config.reload_settings())
        await req.reply({"type": "notes_settings.get.ack", "delivery": delivery})

    return _handle_notes_settings_get


async def _handle_notes_settings_set(req: Request) -> None:
    delivery = notes_delivery({"notes": req.env.payload})
    _persist_notes_delivery(delivery)
    await req.reply({"type": "notes_settings.set.ack", "delivery": delivery})


# ------------------------------------------------------------------
# housekeeper_llm.get / housekeeper_llm.set (doc/WS_PROTOCOL.md §7.6f,
# doc/SETTINGS.md §2.7) — which small local model backs session
# titling/greeting (kodo.titling). Same "General" section as stuck_detection
# above, same raw-file read-modify-write persistence shape.
# ------------------------------------------------------------------


def _housekeeper_llm_options_payload() -> list[dict[str, object]]:
    """``HOUSEKEEPER_LLM_OPTIONS`` shaped for the wire, in catalog order.

    One radio button per entry — adding a new entry to the dict is the only
    change needed for a new radio button to appear in the Kōdo Settings panel.
    """
    return [
        {"id": option.model_id, "name": option.display_name, "description": option.description}
        for option in HOUSEKEEPER_LLM_OPTIONS.values()
    ]


def _valid_housekeeper_llm_id(raw: object) -> str:
    """Coerce a settings.json value to a known catalog id, or the default."""
    if isinstance(raw, str) and raw in HOUSEKEEPER_LLM_OPTIONS:
        return raw
    return DEFAULT_HOUSEKEEPER_LLM_ID


def _current_housekeeper_llm_id() -> str:
    """The persisted ``housekeeper_llm`` selection from settings.json.

    Falls back to :data:`DEFAULT_HOUSEKEEPER_LLM_ID` if unset, unreadable, or
    naming an id no longer in the catalog. Read directly off the raw file (not
    ``config.reload_settings()``) so the ``start_titling`` call sites below
    (startup, llamacpp install/update) don't need a ``Config`` in scope.
    """
    path = WorkspaceLayout().settings_json
    if not path.exists():
        return DEFAULT_HOUSEKEEPER_LLM_ID
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return DEFAULT_HOUSEKEEPER_LLM_ID
    selected = data.get("housekeeper_llm") if isinstance(data, dict) else None
    return _valid_housekeeper_llm_id(selected)


def _persist_housekeeper_llm(option_id: str) -> None:
    """Write the ``housekeeper_llm`` key into settings.json.

    Patches the raw user file (not the merged defaults view), so unrelated
    keys the user never set stay absent — same read-modify-write shape as
    ``_persist_stuck_detection``.
    """
    path = WorkspaceLayout().settings_json
    data: dict[str, object] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (json.JSONDecodeError, OSError) as exc:
            _log.warning("Rewriting unreadable settings file %s: %s", path, exc)
    data["housekeeper_llm"] = option_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_housekeeper_llm_get_handler(config: Config) -> HandlerFn:
    async def _handle_housekeeper_llm_get(req: Request) -> None:
        settings = config.reload_settings()
        selected = _valid_housekeeper_llm_id(settings.get("housekeeper_llm"))
        await req.reply(
            {
                "type": "housekeeper_llm.get.ack",
                "selected": selected,
                "options": _housekeeper_llm_options_payload(),
            }
        )

    return _handle_housekeeper_llm_get


async def _handle_housekeeper_llm_set(req: Request) -> None:
    option_id = str(req.env.payload.get("id", "")).strip()
    if option_id not in HOUSEKEEPER_LLM_OPTIONS:
        await req.reply(
            {
                "type": "housekeeper_llm.set.ack",
                "ok": False,
                "error": f"Unknown housekeeper LLM: {option_id!r}",
            }
        )
        return
    _persist_housekeeper_llm(option_id)
    # Fire-and-forget, same as the llamacpp-install/startup call sites below
    # — a first pick of a not-yet-downloaded model can take a while, and
    # titling is a "nice to have" that must never make the settings panel
    # wait on it. start_titling stops whatever's currently running (if a
    # different model) before starting the newly selected one.
    asyncio.create_task(start_titling(kodo_user_dir(), option_id))
    await req.reply({"type": "housekeeper_llm.set.ack", "ok": True, "selected": option_id})


def _persist_default_agent(name: str) -> None:
    """Write the ``default_agent`` key into settings.json.

    Patches the raw user file (not the merged defaults view), so unrelated keys
    the user never set stay absent — same read-modify-write shape as
    ``_persist_housekeeper_llm``.
    """
    path = WorkspaceLayout().settings_json
    data: dict[str, object] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (json.JSONDecodeError, OSError) as exc:
            _log.warning("Rewriting unreadable settings file %s: %s", path, exc)
    data["default_agent"] = name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _default_agent_payload(
    registry: AgentRegistry, settings: dict[str, object]
) -> dict[str, object]:
    """The catalog plus both halves of "which agent does a new session start on".

    ``selected`` is what the user set (empty for "no preference");
    ``effective`` is what will actually be used, which differs whenever the
    preference is empty, unknown, or names a non-selectable agent. The panel
    needs both to label its "use the default" choice with the right agent.
    """
    raw = settings.get("default_agent")
    return {
        "selected": raw if isinstance(raw, str) else "",
        "effective": registry.default_top_agent(),
        **_top_agents_payload(registry),
    }


def _make_default_agent_get_handler(config: Config, registry: AgentRegistry) -> HandlerFn:
    async def _handle_default_agent_get(req: Request) -> None:
        await req.reply(
            {
                "type": "default_agent.get.ack",
                **_default_agent_payload(registry, config.reload_settings()),
            }
        )

    return _handle_default_agent_get


def _make_default_agent_set_handler(config: Config, registry: AgentRegistry) -> HandlerFn:
    async def _handle_default_agent_set(req: Request) -> None:
        name = str(req.env.payload.get("name", "")).strip()
        # "" clears the preference; anything else must name an agent a session
        # could actually start on, which rules out the non-selectable ones.
        selectable = {a.name for a in registry.top_agents() if a.selectable}
        if name and name not in selectable:
            await req.reply(
                {
                    "type": "default_agent.set.ack",
                    "ok": False,
                    "error": f"Unknown or non-selectable agent: {name!r}",
                }
            )
            return
        _persist_default_agent(name)
        await req.reply(
            {
                "type": "default_agent.set.ack",
                "ok": True,
                **_default_agent_payload(registry, config.reload_settings()),
            }
        )

    return _handle_default_agent_set


# ------------------------------------------------------------------
# skills.list / skills.delete (doc/WS_PROTOCOL.md §7.6j, doc/SKILLS.md §5)
# — the user-installed Agent Skills under ~/.kodo/skills, backing the Kōdo
# Settings panel's "Skills" section. Read-and-delete only: skills are
# installed by dropping a directory in by hand, so there is no add/update
# command to pair with these.
# ------------------------------------------------------------------


def _skills_payload(store: SkillStore) -> dict[str, object]:
    """The listing both skills handlers reply with.

    Built once here so ``skills.delete.ack`` carries exactly the same shape as
    ``skills.list.ack`` and the panel can refresh from either response alone,
    with no follow-up round trip.
    """
    return {
        "root": str(store.root),
        "skills": [_skill_row(skill) for skill in store.entries()],
    }


def _skill_row(skill: Skill) -> dict[str, object]:
    """One skill as the panel's table row.

    ``error`` is empty for a healthy skill and carries the load failure for a
    directory that could not be parsed — those are listed deliberately, so a
    broken skill is visible and deletable instead of silently missing.
    ``builtin`` marks a skill shipped with Kōdo, which the panel offers to view
    but never to delete.
    """
    return {
        "name": skill.name,
        "description": skill.description,
        "path": str(skill.root),
        "error": skill.error,
        "builtin": skill.builtin,
    }


def _agents_payload(registry: AgentRegistry) -> dict[str, object]:
    """The user-installed agent listing every ``agents.*`` ack carries.

    Read from the **registry**, not the store: an entry the store parses but
    the registry demotes for a cross-agent reason (a ``subagents:`` entry that
    does not load, a sub-agent with no ``## Purpose``) is not usable, and a
    listing that called it healthy would tell the user an install worked while
    the agent never reached the picker. A demoted entry is still listed — as a
    broken row with the reason — so it stays visible and deletable. A bundle
    edited by hand shows up after ``agents.reload``, exactly as it reaches the
    picker.

    Each row carries ``warnings``, the number of lint findings on its prompt
    (doc/AGENT_BUILDER.md §5.2), so the table can flag an entry before the user
    asks for its report, and ``selectable``: whether it is a top-level agent
    the picker offers, which is what the panel's Benchmark and Basics test
    actions run (§8, D23). ``builtins`` lists every built-in ``agents.copy``
    accepts as a source, for the panel's copy picker; ``top_builtins`` lists
    every selectable built-in top-level agent, for the panel's read-only
    "Built-in agents" list.

    Args:
        registry: The live registry.

    Returns:
        dict[str, object]: ``{agents: [...], builtins: [...], top_builtins:
        [...], root}``.
    """
    root = kodo_agents_dir()
    configs = {top.name: top for top in registry.top_agents()}
    user_names = {agent.name for agent in registry.user_agents()}
    validator = AgentValidator(registry)
    rows: list[dict[str, object]] = []
    for agent in registry.user_agents():
        config = configs.get(agent.name)
        rows.append(
            {
                "name": agent.name,
                "kind": KIND_AGENT if agent.is_top_level else KIND_SUBAGENT,
                "version": agent.version,
                "label": config.label if config is not None else agent.display_name,
                "description": config.description if config is not None else "",
                "path": str(agent.source_path.parent),
                "error": "",
                "warnings": _warning_count(validator, agent.name),
                "selectable": config is not None and config.selectable,
            }
        )
    for entry in registry.broken_agents:
        rows.append(
            {
                "name": entry.name,
                "kind": KIND_AGENT if entry.is_top_level else KIND_SUBAGENT,
                "version": "",
                "label": entry.name,
                "description": "",
                "path": str(entry.path),
                "error": entry.error,
                "warnings": _warning_count(validator, entry.name),
                "selectable": False,
            }
        )
    top_builtins = [
        {"name": top.name, "label": top.label, "description": top.description}
        for top in registry.top_agents()
        if top.selectable and top.name not in user_names
    ]
    return {
        "agents": rows,
        "builtins": _copy_sources_payload(),
        "top_builtins": top_builtins,
        "root": str(root),
    }


def _warning_count(validator: AgentValidator, name: str) -> int:
    """How many lint findings *name*'s prompt has, ``0`` when it has no report."""
    report = validator.validate(name)
    return len(report.findings) if report is not None else 0


def _copy_sources_payload() -> list[dict[str, object]]:
    """The built-ins ``agents.copy`` accepts, as ``agents.*`` acks list them.

    Empty rather than raising if a packaged agent does not load: the registry
    would already have refused to start in that case, so this is a listing
    that must not take the Agents section down with it.
    """
    try:
        sources = copy_sources()
    except AgentCopyError as exc:
        _log.error("could not list the built-in agents that can be copied: %s", exc)
        return []
    return [{"name": s.name, "kind": s.kind, "label": s.label} for s in sources]


def _reload_agents(registry: AgentRegistry) -> str:
    """Rebuild the registry over both roots; return the error, or ``""``.

    A failed rebuild is reported rather than raised: ``AgentRegistry.reload``
    swaps only on success, so the previous working set is still live and the
    session the user is in keeps working. Only a **packaged** agent can fail
    this way — a bad user bundle demotes itself to a broken row instead.

    Args:
        registry: The process-wide registry every session shares.

    Returns:
        str: The aggregated load error, or ``""`` when the reload succeeded.
    """
    try:
        registry.reload()
    except AgentLoadError as exc:
        _log.error("agent registry reload failed, keeping the previous set: %s", exc)
        return str(exc)
    return ""


def _make_agents_list_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``agents.list`` handler bound to the process registry."""

    async def _handle_agents_list(req: Request) -> None:
        await req.reply({"type": "agents.list.ack", "ok": True, **_agents_payload(registry)})

    return _handle_agents_list


def _make_agents_delete_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``agents.delete`` handler bound to the process registry."""

    async def _handle_agents_delete(req: Request) -> None:
        name = str(req.env.payload.get("name", "")).strip()
        kind = str(req.env.payload.get("kind", KIND_AGENT)).strip()
        error = ""
        try:
            UserAgentStore(kodo_agents_dir()).delete(name, top_level=kind != KIND_SUBAGENT)
        except UserAgentDeleteError as exc:
            # Still send the listing: the likeliest cause is a panel showing
            # something already removed from disk, and a refreshed table is
            # what makes that obvious.
            error = str(exc)
        reload_error = _reload_agents(registry)
        await req.reply(
            {
                "type": "agents.delete.ack",
                "ok": not error,
                "error": error or reload_error,
                **_agents_payload(registry),
            }
        )

    return _handle_agents_delete


async def _handle_agents_install_scan(req: Request) -> None:
    source = str(req.env.payload.get("source", "")).strip()
    try:
        scan = await asyncio.to_thread(scan_source, source, kodo_agents_dir())
    except (AgentInstallError, GitNotAvailableError) as exc:
        await req.reply({"type": "agents.install_scan.ack", "ok": False, "error": str(exc)})
        return
    await req.reply(
        {
            "type": "agents.install_scan.ack",
            "ok": True,
            "candidates": [
                {
                    "name": c.name,
                    "kind": c.kind,
                    "version": c.version,
                    "installed_version": c.installed_version,
                    "error": c.error,
                }
                for c in scan.candidates
            ],
            "conflicts": scan.conflict_report(),
        }
    )


def _make_agents_install_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``agents.install`` handler bound to the process registry."""

    async def _handle_agents_install(req: Request) -> None:
        source = str(req.env.payload.get("source", "")).strip()
        replace = bool(req.env.payload.get("replace", False))
        raw_names = req.env.payload.get("names")
        names = (
            tuple(str(n) for n in raw_names) if isinstance(raw_names, list) and raw_names else None
        )
        try:
            result = await asyncio.to_thread(
                install_source, source, kodo_agents_dir(), replace=replace, names=names
            )
        except (AgentInstallError, GitNotAvailableError) as exc:
            await req.reply({"type": "agents.install.ack", "ok": False, "error": str(exc)})
            return
        reload_error = _reload_agents(registry)
        await req.reply(
            {
                "type": "agents.install.ack",
                "ok": not reload_error,
                "error": reload_error,
                "installed": list(result.installed),
                "kept": list(result.kept),
                "skipped": list(result.skipped),
                "missing": list(result.missing),
                **_agents_payload(registry),
            }
        )

    return _handle_agents_install


async def _handle_agents_copy_scan(req: Request) -> None:
    name = str(req.env.payload.get("name", "")).strip()
    prefix = str(req.env.payload.get("prefix", "")).strip()
    base: dict[str, object] = {"type": "agents.copy_scan.ack", "name": name, "prefix": prefix}
    try:
        plan = await asyncio.to_thread(plan_copy, name, prefix, kodo_agents_dir())
    except AgentCopyError as exc:
        await req.reply({**base, "ok": False, "error": str(exc)})
        return
    await req.reply(
        {
            **base,
            "ok": True,
            "members": [
                {
                    "source": m.source,
                    "name": m.name,
                    "kind": m.kind,
                    "installed_version": m.installed_version,
                }
                for m in plan.members
            ],
            "conflicts": plan.conflict_report(),
        }
    )


def _make_agents_copy_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``agents.copy`` handler bound to the process registry."""

    async def _handle_agents_copy(req: Request) -> None:
        name = str(req.env.payload.get("name", "")).strip()
        prefix = str(req.env.payload.get("prefix", "")).strip()
        replace = bool(req.env.payload.get("replace", False))
        base: dict[str, object] = {"type": "agents.copy.ack", "name": name, "prefix": prefix}
        try:
            result = await asyncio.to_thread(
                copy_agent, name, prefix, kodo_agents_dir(), replace=replace
            )
        except AgentCopyError as exc:
            await req.reply({**base, "ok": False, "error": str(exc)})
            return
        reload_error = _reload_agents(registry)
        copied = frozenset(result.copied)
        # Each copied file passed its strict loader before it was moved into
        # place; whether the set loads together is the reloaded registry's call.
        failed = [f"{b.name}: {b.error}" for b in registry.broken_agents if b.name in copied]
        await req.reply(
            {
                **base,
                "ok": not reload_error,
                "error": reload_error,
                "copied": list(result.copied),
                "kept": list(result.kept),
                "failed": failed,
                **_agents_payload(registry),
            }
        )

    return _handle_agents_copy


def _make_agents_validate_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``agents.validate`` handler bound to the process registry."""

    async def _handle_agents_validate(req: Request) -> None:
        name = str(req.env.payload.get("name", "")).strip()
        report = AgentValidator(registry).validate(name)
        if report is None:
            await req.reply(
                {
                    "type": "agents.validate.ack",
                    "ok": False,
                    "name": name,
                    "error": f"no agent named {name!r} is loaded or installed",
                }
            )
            return
        await req.reply({"type": "agents.validate.ack", "ok": True, "report": report.as_payload()})

    return _handle_agents_validate


def _harbor_options_payload() -> dict[str, object]:
    """What the panel's Benchmark / Basics test modal can offer (AGENT_BUILDER §8).

    Read through ``kodo.harbor`` itself, so the modal offers exactly what
    ``kodo-harbor run`` accepts: the ``list-models`` rows, the suite catalog
    (built-in plus ``~/.kodo/harbor/suites``), and the control agents. The
    credential flags reflect this server's environment; kodo-vsix adds the keys
    it keeps in VS Code's secret storage and passes the chosen one to the
    terminal it runs ``kodo-harbor`` in (D37).

    Returns:
        dict[str, object]: The ``harbor.options.ack`` payload.

    Raises:
        HarborRunError: A suite file does not load.
    """
    kodo_dir = kodo_user_dir()
    models = [*ListedModel.local(kodo_dir), *ListedModel.cloud(os.environ, kodo_dir)]
    active = LlamaServer.get_active_llama_server()
    running = active is not None and active.is_running
    return {
        "ok": True,
        "models": [model.to_dict() for model in models],
        "suites": [
            {"name": suite.name, "description": suite.description}
            for suite in SuiteCatalog.for_user().all()
        ],
        "basics_suite": AGENT_BASICS_SUITE,
        "controls": [TERMINUS_2],
        "jobs_dir": str(kodo_dir / "harbor" / "jobs"),
        "llama_running": running,
        "llama_model": active.model_name if running and active is not None else "",
    }


async def _handle_harbor_options(req: Request) -> None:
    # Off the event loop: it reads the local registry and every suite file.
    try:
        payload = await asyncio.to_thread(_harbor_options_payload)
    except HarborRunError as exc:
        await req.reply({"type": "harbor.options.ack", "ok": False, "error": str(exc)})
        return
    await req.reply({"type": "harbor.options.ack", **payload})


def _make_agents_reload_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``agents.reload`` handler bound to the process registry."""

    async def _handle_agents_reload(req: Request) -> None:
        error = _reload_agents(registry)
        await req.reply(
            {
                "type": "agents.reload.ack",
                "ok": not error,
                "error": error,
                **_agents_payload(registry),
            }
        )

    return _handle_agents_reload


async def _handle_skills_list(req: Request) -> None:
    store = SkillStore(kodo_skills_dir())
    await req.reply({"type": "skills.list.ack", **_skills_payload(store)})


async def _handle_skills_delete(req: Request) -> None:
    store = SkillStore(kodo_skills_dir())
    name = str(req.env.payload.get("name", "")).strip()
    try:
        store.delete(name)
    except SkillDeleteError as exc:
        # Still send the listing: the most likely cause is that the panel is
        # showing a skill someone already removed from disk, and a refreshed
        # table is exactly what makes that obvious.
        await req.reply(
            {
                "type": "skills.delete.ack",
                "ok": False,
                "error": str(exc),
                **_skills_payload(store),
            }
        )
        return
    _log.info("Deleted skill %r from %s", name, store.root)
    await req.reply({"type": "skills.delete.ack", "ok": True, **_skills_payload(store)})


async def _handle_skills_install_scan(req: Request) -> None:
    """Clone a repo and report the valid Agent Skills it contains (doc/SKILLS.md §2).

    The clone happens on a worker thread (`asyncio.to_thread`) — like the
    local-model download paths in this module, this is one blocking
    subprocess-plus-disk-scan call that must not stall the event loop, and a
    slow/unreachable git host must not stall any other connection either.
    """
    repo_url = str(req.env.payload.get("repo_url", "")).strip()
    try:
        skills = await asyncio.to_thread(scan_repository, repo_url)
    except (GitNotAvailableError, SkillInstallError) as exc:
        await req.reply({"type": "skills.install_scan.ack", "ok": False, "error": str(exc)})
        return
    await req.reply(
        {
            "type": "skills.install_scan.ack",
            "ok": True,
            "skills": [{"name": s.name, "description": s.description} for s in skills],
        }
    )


async def _handle_skills_install(req: Request) -> None:
    """Clone a repo again and install the caller's selected skills (doc/SKILLS.md §2).

    Payload: ``{"repo_url": "...", "install": [{"name": "...", "overwrite": bool}, ...]}``.
    Re-clones independently of any prior ``skills.install_scan`` — this module,
    like :class:`~kodo.skills.SkillStore`, keeps no state between requests, so
    there is no clone to have kept alive and nothing to leak if the panel is
    closed between scanning and installing. ``overwrite`` is re-validated
    against the *current* skills root by :func:`~kodo.skills.install_skills`
    rather than trusted outright, since the two calls are independent and the
    target directory can change between them.
    """
    repo_url = str(req.env.payload.get("repo_url", "")).strip()
    raw_install = req.env.payload.get("install", [])
    selections: dict[str, bool] = {}
    if isinstance(raw_install, list):
        for item in raw_install:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                selections[item["name"]] = bool(item.get("overwrite"))

    store = SkillStore(kodo_skills_dir())
    try:
        result = await asyncio.to_thread(install_skills, repo_url, selections, store.root)
    except (GitNotAvailableError, SkillInstallError) as exc:
        await req.reply(
            {
                "type": "skills.install.ack",
                "ok": False,
                "error": str(exc),
                **_skills_payload(store),
            }
        )
        return
    if result.installed:
        _log.info("Installed skill(s) %s into %s from %s", result.installed, store.root, repo_url)
    await req.reply(
        {
            "type": "skills.install.ack",
            "ok": True,
            "installed": result.installed,
            "conflicts": result.conflicts,
            "missing": result.missing,
            **_skills_payload(store),
        }
    )


async def _handle_skills_install_local(req: Request) -> None:
    """Install one skill from a local ``SKILL.md`` file/directory (doc/SKILLS.md §2).

    Payload: ``{"path": "/abs/path/to/SKILL.md-or-dir", "overwrite": bool}``.
    No ``git`` involved, so this runs on a worker thread only because it
    touches disk (``shutil.copytree``), same reasoning as the local-model
    install paths elsewhere in this module. Replies with the same
    ``installed``/``conflicts``/``missing``/``root``/``skills`` shape as
    ``skills.install.ack`` so the panel can reuse its result handling —
    ``missing`` is always empty here (there is no re-scan step to miss
    against). An argument-level problem (bad path, not a ``SKILL.md`` file,
    a malformed ``SKILL.md``, or installing a skill from its own installed
    copy) replies ``ok: false`` — unlike the repo scan, there is no second
    candidate to silently fall back to.
    """
    path = str(req.env.payload.get("path", "")).strip()
    overwrite = bool(req.env.payload.get("overwrite"))
    store = SkillStore(kodo_skills_dir())
    try:
        result = await asyncio.to_thread(install_local_skill, path, store.root, overwrite=overwrite)
    except SkillInstallError as exc:
        await req.reply(
            {
                "type": "skills.install_local.ack",
                "ok": False,
                "error": str(exc),
                **_skills_payload(store),
            }
        )
        return
    if result.installed:
        _log.info("Installed skill %s into %s from %s", result.installed, store.root, path)
    await req.reply(
        {
            "type": "skills.install_local.ack",
            "ok": True,
            "installed": result.installed,
            "conflicts": result.conflicts,
            "missing": result.missing,
            **_skills_payload(store),
        }
    )


# ------------------------------------------------------------------
# Session-scoped engine handlers
# ------------------------------------------------------------------


async def _refuse_if_locked(req: Request, session: Session) -> bool:
    """Reply ``session_locked`` when *session* runs a non-interactive agent.

    Such a session was started by ``agent.run`` and takes no further input
    (doc/WS_PROTOCOL.md §7.4h); its ``interactive`` flag is re-derived from the
    stored agent on resume, so the lock outlives a reload.

    Returns:
        bool: ``True`` when the request was refused (the caller stops there).
    """
    if session.engine.session.interactive:
        return False
    await req.reply(
        {
            "type": "error",
            "code": "session_locked",
            "message": "This session runs a non-interactive agent and takes no further input.",
            "recoverable": True,
        }
    )
    return True


async def _handle_prompt(req: Request) -> None:
    session = await _require_session(req)
    if session is None or await _refuse_if_locked(req, session):
        return
    text = str(req.env.payload.get("text", "")).strip()
    if not text:
        await req.reply(
            {
                "type": "error",
                "code": "empty_prompt",
                "message": "Prompt text is required.",
                "recoverable": True,
            }
        )
        return
    _log.info("Prompt submitted (session=%s): %r", session.id, text[:80])
    await req.reply({"type": "prompt.accepted"})
    await session.engine.handle_prompt_submit(text, req.env.id)


async def _handle_mode(req: Request) -> None:
    session = await _require_session(req)
    if session is None or await _refuse_if_locked(req, session):
        return
    await session.engine.handle_mode_set(bool(req.env.payload.get("autonomous", False)))
    await req.reply({"type": "mode.accepted"})


def _top_agents_payload(registry: AgentRegistry) -> dict[str, object]:
    """The top-level agent catalog ``top_agents.list.ack`` carries.

    ``agents`` lists only the **selectable** ones, in picker order, so a client
    renders one row per entry with no name hardcoded on its side — the same
    contract ``housekeeper_llm.get.ack``'s ``options`` array has, and the reason
    adding a top-level agent needs no client change. A non-selectable agent
    (``selectable: false`` in its config) is absent here but still accepted
    by ``agent.set``.

    ``default_agent`` is what a brand-new session starts on when it sends
    ``agent.set`` with an empty name — the client no longer needs to know this
    value itself to bootstrap correctly (``resolve_top_agent`` falls back to it
    server-side), but it is still useful to display.

    Also reused, independently, by ``_default_agent_payload`` for the Kōdo
    Settings panel's "General" section — that caller fetches its own fresh copy
    rather than sharing one across requests, since the two features have no
    connection to each other.
    """
    return {
        "agents": [
            {
                "name": agent.name,
                "label": agent.label,
                "description": agent.description,
                "rank": agent.rank,
            }
            for agent in registry.top_agents()
            if agent.selectable
        ],
        "default_agent": registry.default_top_agent(),
    }


def _make_top_agents_list_handler(registry: AgentRegistry) -> HandlerFn:
    """Build the ``top_agents.list`` handler bound to the process registry.

    Session-connection counterpart of ``hello.ack``'s former inline catalog
    (doc/WS_PROTOCOL.md §7.4g): kodo-vsix's Agent picker calls this on demand,
    each time its popup opens, instead of relying on a snapshot taken once at
    connect — so an agent installed mid-session (doc/USER_AGENTS.md) becomes
    visible in an already-open window without a reload.
    """

    async def _handle_top_agents_list(req: Request) -> None:
        await req.reply({"type": "top_agents.list.ack", **_top_agents_payload(registry)})

    return _handle_top_agents_list


async def _handle_agent_set(req: Request) -> None:
    session = await _require_session(req)
    if session is None or await _refuse_if_locked(req, session):
        return
    name = str(req.env.payload.get("name", ""))
    registry = req.manager.registry
    if not registry.is_interactive(registry.resolve_top_agent(name)):
        await req.reply(
            {
                "type": "error",
                "code": "agent_run_only",
                "message": f"{name!r} takes no input from a user; start it with agent.run.",
                "recoverable": True,
            }
        )
        return
    await session.engine.handle_agent_set(name)
    await req.reply({"type": "agent.accepted"})


async def _handle_agent_run(req: Request) -> None:
    """``agent.run`` — start a brand-new session on a non-interactive agent (§7.4h)."""
    session = await _require_session(req)
    if session is None:
        return
    name = str(req.env.payload.get("name", ""))
    text = str(req.env.payload.get("prompt", "")).strip()
    if not text:
        await req.reply(
            {
                "type": "error",
                "code": "empty_prompt",
                "message": "agent.run needs a prompt.",
                "recoverable": True,
            }
        )
        return
    refusal = await session.engine.handle_agent_run(name, text, req.env.id)
    if refusal is not None:
        await req.reply(
            {"type": "error", "code": "agent_run_refused", "message": refusal, "recoverable": True}
        )
        return
    _log.info("Agent run started (session=%s, agent=%s): %r", session.id, name, text[:80])
    await req.reply({"type": "agent.run.accepted"})


def _make_harbor_run_handler(jobs: HarborJobs) -> HandlerFn:
    """Build ``harbor.run``: make a brand-new session a benchmark session (§7.4j)."""

    async def _handle_harbor_run(req: Request) -> None:
        session = await _require_session(req)
        if session is None:
            return
        refusal = await jobs.start(session, req.env.payload)
        if refusal is not None:
            await req.reply(
                {
                    "type": "error",
                    "code": "harbor_run_refused",
                    "message": refusal,
                    "recoverable": True,
                }
            )
            return
        await req.reply({"type": "harbor.run.accepted"})

    return _handle_harbor_run


async def _handle_edit_control(req: Request) -> None:
    session = await _require_session(req)
    if session is None:
        return
    await session.engine.handle_edit_control_set(str(req.env.payload.get("edit_control", "smart")))
    await req.reply({"type": "edit_control.accepted"})


async def _handle_command_control(req: Request) -> None:
    session = await _require_session(req)
    if session is None:
        return
    await session.engine.handle_command_control_set(
        str(req.env.payload.get("command_control", "smart"))
    )
    await req.reply({"type": "command_control.accepted"})


async def _handle_thinking_level(req: Request) -> None:
    """``thinking_level.set {thinking_level}`` (WS_PROTOCOL.md §7.x).

    Unlike edit_control.set/command_control.set, the value can be rejected —
    the valid set depends on the session's active local model — so the reply
    carries ``ok`` for the client to act on (a stale/racing client is the only
    expected failure mode; the client that computed the request already knows
    the valid set).
    """
    session = await _require_session(req)
    if session is None:
        return
    ok = await session.engine.handle_thinking_level_set(
        str(req.env.payload.get("thinking_level", "")).strip()
    )
    await req.reply({"type": "thinking_level.accepted", "ok": ok})


async def _handle_sampling_set(req: Request) -> None:
    """``sampling.set {model, sampling}`` (WS_PROTOCOL.md §7.x, doc/SAMPLING.md).

    The reply echoes the set actually stored, which may be a strict subset
    of what was sent: unknown/reserved/wrong-typed parameters are dropped
    and out-of-range numbers clamped rather than failing the whole request,
    so a client built against a different llama.cpp still gets the
    parameters both sides understand. ``ok: false`` means only that
    *model* is blank or not a known local entry.
    """
    session = await _require_session(req)
    if session is None:
        return
    payload = req.env.payload
    raw = payload.get("sampling")
    ok, stored = await session.engine.handle_sampling_set(
        str(payload.get("model", "")).strip(),
        raw if isinstance(raw, dict) else {},
    )
    await req.reply({"type": "sampling.accepted", "ok": ok, "sampling": stored})


async def _handle_llm_selection_capture(req: Request) -> None:
    """``llm_selection.capture`` (WS_PROTOCOL.md §7.4i, doc/SESSION_LLM_BINDING.md D7).

    Takes the sidebar's current card as the session's pending selection when
    the session is bound; an unbound session follows the sidebar anyway and
    replies ``bound: false``.
    """
    session = await _require_session(req)
    if session is None:
        return
    bound = await session.engine.handle_llm_selection_capture()
    await req.reply({"type": "llm_selection.capture.ack", "ok": True, "bound": bound})


async def _handle_workspace_folders(req: Request) -> None:
    session = await _require_session(req)
    if session is None:
        return
    physical_root = str(req.env.payload.get("physical_root", ""))
    raw = req.env.payload.get("folders", {})
    folders = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    raw_code_file = req.env.payload.get("code_workspace_file")
    code_workspace_file = (
        raw_code_file if isinstance(raw_code_file, str) and raw_code_file else None
    )
    await session.engine.handle_workspace_folders(physical_root, folders, code_workspace_file)
    await req.reply({"type": "workspace.folders.ack"})


async def _handle_project_create(req: Request) -> None:
    session = await _require_session(req)
    if session is None:
        return
    path = str(req.env.payload.get("path", "")).strip()
    name = str(req.env.payload.get("name", "")).strip()
    force = bool(req.env.payload.get("force", False))
    parent = str(req.env.payload.get("parent", "")).strip()
    if not path and not name:
        await req.reply(
            {
                "type": "error",
                "code": "missing_project_name_or_path",
                "message": "project.create requires a 'path' or 'name'.",
                "recoverable": True,
            }
        )
        return
    try:
        result = await session.engine.handle_project_create(
            name, path or None, force, parent=parent or None
        )
    except ProjectLayoutError as exc:
        await req.reply({"type": "project.create.error", "message": str(exc)})
        return
    await req.reply({"type": "project.create.done", **result})


def _make_stop_handler(jobs: HarborJobs) -> HandlerFn:
    """Build ``stop``: stop the turn, or a benchmark session's run (§4.4)."""

    async def _handle_stop(req: Request) -> None:
        session = await _require_session(req)
        if session is None:
            return
        job = jobs.for_session(session.id)
        if job is not None and job.active:
            job.stop()
        else:
            await session.engine.stop()
        await req.reply({"type": "stop.accepted"})

    return _handle_stop


async def _handle_compact(req: Request) -> None:
    session = await _require_session(req)
    if session is None:
        return
    await session.engine.handle_compact_now()
    await req.reply({"type": "compact.accepted"})


def _checkpoint_state_payload(state: CheckpointState) -> dict[str, object]:
    """The wire shape for a CheckpointState, shared by every checkpoint reply."""
    return {
        "current_index": state.current_index,
        "entries": [{"sha": e.sha, "undone": e.undone} for e in state.entries],
    }


async def _checkpoint_request(req: Request) -> tuple[Session, str, str, str | None] | None:
    """Shared ``(session, root, sha, resolution)`` extraction for checkpoint ops.

    ``resolution`` (``"stash"|"discard"``) is only present on a retry after a
    ``*.needs_confirmation`` reply caused by a dirty work tree.
    """
    session = await _require_session(req)
    if session is None:
        return None
    root = str(req.env.payload.get("root", ""))
    sha = str(req.env.payload.get("sha", ""))
    resolution = req.env.payload.get("resolution")
    return session, root, sha, str(resolution) if isinstance(resolution, str) else None


async def _reply_checkpoint_done(
    req: Request, verb: str, root: str, sha: str, state: CheckpointState
) -> None:
    payload = {"type": f"checkpoint.{verb}.done", "root": root, "sha": sha}
    await req.reply({**payload, **_checkpoint_state_payload(state)})


async def _reply_needs_confirmation(req: Request, verb: str, root: str, sha: str) -> None:
    await req.reply({"type": f"checkpoint.{verb}.needs_confirmation", "root": root, "sha": sha})


async def _handle_checkpoint_rollback(req: Request) -> None:
    parsed = await _checkpoint_request(req)
    if parsed is None:
        return
    session, root, sha, resolution = parsed
    try:
        state = await session.engine.handle_checkpoint_rollback(root, sha, resolution)
    except MirrorDirtyError:
        await _reply_needs_confirmation(req, "rollback", root, sha)
        return
    await _reply_checkpoint_done(req, "rollback", root, sha, state)


async def _handle_checkpoint_roll_forward(req: Request) -> None:
    parsed = await _checkpoint_request(req)
    if parsed is None:
        return
    session, root, sha, resolution = parsed
    try:
        state = await session.engine.handle_checkpoint_roll_forward(root, sha, resolution)
    except MirrorDirtyError:
        await _reply_needs_confirmation(req, "roll_forward", root, sha)
        return
    await _reply_checkpoint_done(req, "roll_forward", root, sha, state)


async def _handle_checkpoint_undo(req: Request) -> None:
    parsed = await _checkpoint_request(req)
    if parsed is None:
        return
    session, root, sha, resolution = parsed
    try:
        state = await session.engine.handle_checkpoint_undo(root, sha, resolution)
    except MirrorDirtyError:
        await _reply_needs_confirmation(req, "undo", root, sha)
        return
    await _reply_checkpoint_done(req, "undo", root, sha, state)


async def _handle_checkpoint_redo(req: Request) -> None:
    parsed = await _checkpoint_request(req)
    if parsed is None:
        return
    session, root, sha, resolution = parsed
    try:
        state = await session.engine.handle_checkpoint_redo(root, sha, resolution)
    except MirrorDirtyError:
        await _reply_needs_confirmation(req, "redo", root, sha)
        return
    await _reply_checkpoint_done(req, "redo", root, sha, state)


async def _handle_checkpoint_list(req: Request) -> None:
    session = await _require_session(req)
    if session is None:
        return
    root = str(req.env.payload.get("root", ""))
    state = await session.engine.handle_checkpoint_list(root)
    payload = {"type": "checkpoint.list.done", "root": root}
    await req.reply({**payload, **_checkpoint_state_payload(state)})


def _make_config_reload_handler(config: Config) -> HandlerFn:
    async def _handle_config_reload(req: Request) -> None:
        try:
            settings = config.reload_settings()
            # The model selection is window-global; notify every live session so
            # a switch to a smaller-context model can compact right away.
            for session in req.manager.live_sessions():
                await session.engine.handle_config_changed()
            # `command_screening` may have been edited by hand.
            await req.manager.refresh_screening()
            # A setting can move a vendor's tier defaults (Meta's
            # meta_contributor_tier), so the ack carries the registry again.
            await req.reply(
                {
                    "type": "config.reload.ack",
                    "cloud_registry": _cloud_registry_payload(kodo_user_dir(), settings),
                    # bedrock_region moves Bedrock's tier defaults.
                    "bedrock_tier_defaults": _bedrock_tier_defaults_payload(
                        kodo_user_dir(), _bedrock_region(settings)
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001
            await req.reply(
                {
                    "type": "error",
                    "code": "config_reload_failed",
                    "message": str(exc),
                    "recoverable": True,
                }
            )

    return _handle_config_reload


# ------------------------------------------------------------------
# llama / model management (process-global; reply on the connection)
# ------------------------------------------------------------------


async def _stream_llamacpp_progress(
    req: Request,
    work: Callable[[Callable[[int, str], None]], object],
    *,
    event: str = EVT_LLAMACPP_INSTALL_PROGRESS,
    what: str = "llama.cpp",
) -> bool:
    """Run *work* (``install_llamacpp``/``update_llamacpp``) off-thread, streaming progress.

    Shared by :func:`_handle_llamacpp_install` and :func:`_handle_llamacpp_update`
    — both stream the same ``EVT_LLAMACPP_INSTALL_PROGRESS`` shape on the
    requesting connection until *work* finishes.

    **Always ends the stream with a terminal frame** (``percent`` 100 or -1).
    kodo-vsix's progress notification is only ever dismissed by one of those
    two (see ``onLlamaProgress`` in kodo-vsix ``src/extension/llamacpp.ts``),
    so a *work* failure that raised before emitting its own terminal frame
    used to leave the toast — and the client's "an install is in flight" busy
    flag, which gates every retry — stuck for the lifetime of the window. The
    synthesized frame below is what guarantees that can't happen; it is
    deliberately suppressed when *work* already sent one of its own
    (``install_llamacpp``'s ``_fail`` emits -1 and then raises), so a normal
    install failure still produces exactly one error toast.

    ``ds4.install`` streams through here too, with *event* and *what* naming
    DwarfStar's progress event and engine.

    Returns:
        bool: ``True`` if *work* completed without raising.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
    ok = True
    failure = ""
    terminal_sent = False

    def progress_cb(pct: int, msg: str) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (pct, msg))

    async def run() -> None:
        nonlocal ok, failure
        try:
            await asyncio.to_thread(work, progress_cb)
        except Exception as exc:  # noqa: BLE001 — surfaced to the client below
            ok = False
            failure = str(exc) or exc.__class__.__name__
            # Logged here rather than swallowed silently: before this, a
            # failure left no trace in the server log *and* no event on the
            # wire, which made the whole operation look like a hang.
            _log.exception("%s install/update failed", what)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    asyncio.create_task(run())
    while True:
        item = await queue.get()
        if item is None:
            break
        pct, msg = item
        if pct >= 100 or pct < 0:
            terminal_sent = True
        await req.connection.send(Envelope.make_event(event, {"percent": pct, "message": msg}))

    if not ok and not terminal_sent:
        await req.connection.send(
            Envelope.make_event(
                event,
                {"percent": -1, "message": f"{what} operation failed: {failure}"},
            )
        )
    return ok


async def _handle_llamacpp_install(req: Request) -> None:
    ok = await _stream_llamacpp_progress(
        req, lambda progress_cb: install_llamacpp(kodo_user_dir(), progress_cb=progress_cb)
    )
    if ok:
        # "installation procedure calls start titling" (doc/INTERNALS.md
        # §10c) — fire-and-forget so a first-run model download/subprocess
        # spin-up never delays this response. Resolves the user's persisted
        # housekeeper-LLM pick rather than always the compiled-in default, so
        # a previously-selected model survives a llama.cpp reinstall.
        asyncio.create_task(start_titling(kodo_user_dir(), _current_housekeeper_llm_id()))


def _parse_build_number(raw: object) -> int | None:
    """Parse a build-number field like ``"b12345"``/``"12345"``/``12345``.

    Returns ``None`` if *raw* doesn't match — callers distinguish "field
    absent" (also ``None``-producing) from "field present but malformed" by
    checking the raw value themselves.
    """
    match = re.match(r"^b?(\d+)$", str(raw).strip(), re.IGNORECASE)
    return int(match.group(1)) if match else None


async def _handle_llamacpp_update(req: Request) -> None:
    # Optional pinned version (Kōdo Settings panel's "Install specific
    # version" action, WS_PROTOCOL.md §7.6) — a malformed value fails fast
    # via the same progress-stream error shape a failed download would use,
    # rather than falling back to "latest" silently.
    raw_version = req.env.payload.get("version")
    version = _parse_build_number(raw_version) if raw_version is not None else None
    if raw_version is not None and version is None:
        msg = f'Invalid llama.cpp version {raw_version!r} — expected e.g. "b12345" or "12345".'
        await req.connection.send(
            Envelope.make_event(EVT_LLAMACPP_INSTALL_PROGRESS, {"percent": -1, "message": msg})
        )
        return

    kodo_dir = kodo_user_dir()
    installed = find_installed(kodo_dir)

    if version is None:
        # "Update llama.cpp" (to latest) — resolve and check *before* doing
        # anything else, so an already-current install neither triggers a
        # needless uninstall/reinstall cycle nor stops the titler.
        try:
            version = await asyncio.to_thread(fetch_latest_build_number)
        except Exception as exc:  # noqa: BLE001 — network/parse failure, reported not raised
            msg = f"Could not check the latest llama.cpp version: {exc}"
            await req.connection.send(
                Envelope.make_event(EVT_LLAMACPP_INSTALL_PROGRESS, {"percent": -1, "message": msg})
            )
            return
        if installed is not None and installed.build >= version:
            await req.connection.send(
                Envelope.make_event(
                    EVT_LLAMACPP_INSTALL_PROGRESS,
                    {
                        "percent": 100,
                        "message": f"llama.cpp b{installed.build} is already up to date.",
                        "up_to_date": True,
                    },
                )
            )
            return
    elif installed is not None and installed.build == version:
        # Pinned version that is *already* the installed one. Update never
        # reinstalls a build in place: the only path to a genuine reinstall is
        # the user explicitly clicking "Uninstall llama.cpp" and then
        # "Install llama.cpp" in the Kōdo Settings panel. Routing it through
        # here would tear down a working install — and both llama-servers —
        # only to reproduce byte-for-byte what is already on disk.
        #
        # Checked before build_exists: the build is on disk, so whether GitHub
        # still serves it is irrelevant and not worth a round trip.
        await req.connection.send(
            Envelope.make_event(
                EVT_LLAMACPP_INSTALL_PROGRESS,
                {
                    "percent": 100,
                    "message": f"llama.cpp b{version} is already installed.",
                    "up_to_date": True,
                },
            )
        )
        return
    else:
        # Pinned version ("Install specific version…") — confirm the release
        # actually exists on GitHub *before* touching the current build, so a
        # typo'd/nonexistent build number leaves the existing installation
        # intact and never touches either llama-server. A pinned *older* build
        # is a deliberate downgrade and proceeds normally.
        exists = await asyncio.to_thread(build_exists, version)
        if not exists:
            msg = f"llama.cpp b{version} was not found on GitHub Releases."
            await req.connection.send(
                Envelope.make_event(EVT_LLAMACPP_INSTALL_PROGRESS, {"percent": -1, "message": msg})
            )
            return

    # Stop *both* llama-server processes that run off the install
    # update_llamacpp is about to replace: the titler's (kodo.titling) and
    # kodo's own chat server. Stopping only the titler — as this handler did
    # until now — is fatal on Windows: update_llamacpp calls the same
    # uninstall_llamacpp the uninstall handler does, and Windows refuses to
    # delete an .exe/.dll that a live process has mapped as an image, so the
    # rmtree failed with a sharing violation before a single progress frame
    # was emitted. POSIX allows unlinking a running binary, which is exactly
    # why this only ever reproduced on Windows.
    #
    # Deliberately *not* restarted afterwards (unlike the titler): the chat
    # server is auto-started on demand by ensure_llama_running on the next
    # engine run, and restarting it here would race the user's own model
    # choice. EVT_LLAMA_STATE keeps the sidebar's running indicator honest in
    # the meantime, same as the uninstall handler.
    await stop_titling()
    chat_server = LlamaServer.get_active_llama_server()
    if chat_server is not None:
        await chat_server.stop()
        await req.connection.send(
            Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "model": None})
        )

    def _update(progress_cb: Callable[[int, str], None]) -> LlamaInstall:
        return update_llamacpp(kodo_dir, version=version, progress_cb=progress_cb)

    ok = await _stream_llamacpp_progress(req, _update)
    if ok:
        asyncio.create_task(start_titling(kodo_dir, _current_housekeeper_llm_id()))


def _make_llamacpp_update_handler(jobs: HarborJobs) -> HandlerFn:
    """Build ``llamacpp.update``, refused while a benchmark runs on llama.cpp."""

    async def _handle(req: Request) -> None:
        running = jobs.running
        if running is not None:
            msg = f"llama.cpp can't be updated while the benchmark {running.title!r} runs."
            await req.connection.send(
                Envelope.make_event(EVT_LLAMACPP_INSTALL_PROGRESS, {"percent": -1, "message": msg})
            )
            return
        await _handle_llamacpp_update(req)

    return _handle


def _make_llamacpp_uninstall_handler(jobs: HarborJobs) -> HandlerFn:
    """Build ``llamacpp.uninstall``, refused while a benchmark runs on llama.cpp."""

    async def _handle(req: Request) -> None:
        running = jobs.running
        if running is None:
            await _handle_llamacpp_uninstall(req)
            return
        installed = find_installed(kodo_user_dir())
        await req.connection.send(
            Envelope.make_event(
                EVT_ERROR,
                {
                    "code": "llamacpp_uninstall_failed",
                    "message": f"llama.cpp can't be removed while the benchmark "
                    f"{running.title!r} runs.",
                    "recoverable": True,
                },
            )
        )
        await req.reply(
            {
                "type": "llamacpp.uninstall.ack",
                "llama_installed": installed is not None,
                "llama_version": f"b{installed.build}" if installed is not None else None,
            }
        )

    return _handle


async def _handle_llamacpp_uninstall(req: Request) -> None:
    # Stop anything running off the install we're about to delete — the
    # titler's own llama-server (kodo.titling) and kodo's main chat
    # llama-server both run off the same binary files.
    await stop_titling()
    server = LlamaServer.get_active_llama_server()
    if server is not None:
        await server.stop()

    # Off-thread: uninstall_llamacpp retries a failed delete with backoff
    # (Windows releases a stopped process's image handles asynchronously), so
    # it can block for a few seconds and must not sit on the event loop —
    # ConnectionRegistry.run_ws awaits handlers one at a time, so stalling
    # here stalls every other request from this window too.
    try:
        await asyncio.to_thread(uninstall_llamacpp, kodo_user_dir())
    except OSError as exc:
        # Never raise out of a handler: __dispatch doesn't catch, so the
        # exception would propagate out of run_ws and drop the connection.
        # The failure goes out as an EVT_ERROR event (a toast) and the ack
        # still reports what is really on disk, so the panel doesn't claim an
        # uninstall that didn't happen. Exactly one reply, either way — the
        # client resolves on the first response it sees.
        _log.exception("llama.cpp uninstall failed")
        installed = find_installed(kodo_user_dir())
        await req.connection.send(
            Envelope.make_event(
                EVT_ERROR,
                {
                    "code": "llamacpp_uninstall_failed",
                    "message": f"Could not remove the llama.cpp installation: {exc}",
                    "recoverable": True,
                },
            )
        )
        await req.connection.send(
            Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "model": None})
        )
        await req.reply(
            {
                "type": "llamacpp.uninstall.ack",
                "llama_installed": installed is not None,
                "llama_version": f"b{installed.build}" if installed is not None else None,
            }
        )
        return

    await req.connection.send(
        Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "model": None})
    )
    await req.reply(
        {"type": "llamacpp.uninstall.ack", "llama_installed": False, "llama_version": None}
    )


async def _handle_llamacpp_version_info(req: Request) -> None:
    installed = find_installed(kodo_user_dir())
    installed_version = f"b{installed.build}" if installed is not None else None
    try:
        latest_build = await asyncio.to_thread(fetch_latest_build_number)
        latest_version: str | None = f"b{latest_build}"
        error: str | None = None
    except Exception as exc:  # noqa: BLE001 — network/parse failure, reported not raised
        latest_version = None
        error = str(exc)
    await req.reply(
        {
            "type": "llamacpp.version_info.ack",
            "installed_version": installed_version,
            "latest_version": latest_version,
            "error": error,
        }
    )


def _ds4_build_of(kodo_dir: Path, model_name: str) -> Ds4Build:
    """The DwarfStar build the catalog entry *model_name* launches on (main if unknown)."""
    entry = get_local_registry(kodo_dir).get(model_name) if model_name else None
    return ds4_build_for(entry.repo_id, entry.filename) if entry is not None else DS4_MAIN_BUILD


def _ds4_builds_payload(kodo_dir: Path) -> list[dict[str, object]]:
    """One row per pinned DwarfStar build (``DS4_BUILDS``, main first) for ``ds4.*`` replies.

    ``needed_by`` lists the installed catalog entries that launch on the build
    (doc/DS4_BACKEND.md D33). It is informational only since D43 (every
    pinned build is installed regardless); a kodo-vsix from before D43 shows it.
    """
    needed: dict[Ds4Build, list[str]] = {build: [] for build in DS4_BUILDS}
    for entry in get_local_registry(kodo_dir).values():
        if entry.engine != ENGINE_DS4 or not _local_entry_installed(entry, kodo_dir):
            continue
        needed.setdefault(ds4_build_for(entry.repo_id, entry.filename), []).append(entry.name)
    rows: list[dict[str, object]] = []
    for build in DS4_BUILDS:
        install = find_ds4_install(kodo_dir, build)
        rows.append(
            {
                "branch": build.branch,
                "pinned_commit": build.commit,
                "installed_commit": install.commit if install is not None else None,
                "up_to_date": install is not None and install.commit == build.commit,
                "needed_by": sorted(needed[build]),
            }
        )
    return rows


def _ds4_status_payload() -> dict[str, object]:
    """The ``ds4.status`` body. The top-level commit fields are the main build's (the
    pre-D33 wire, which a shipped kodo-vsix reads); ``builds`` adds every pinned build,
    and ``all_up_to_date`` is DwarfStar's state: every pinned build at its pin (D43)."""
    kodo_dir = kodo_user_dir()
    builds = _ds4_builds_payload(kodo_dir)
    main = builds[0]
    return {
        "installed_commit": main["installed_commit"],
        "pinned_commit": DS4_COMMIT,
        "up_to_date": main["up_to_date"],
        "problem": ds4_install_problem(),
        "builds": builds,
        "all_up_to_date": all(row["up_to_date"] for row in builds),
    }


async def _handle_ds4_status(req: Request) -> None:
    await req.reply({"type": "ds4.status.ack", **_ds4_status_payload()})


async def _stop_ds4_server(req: Request) -> None:
    """Stop the managed server if DwarfStar runs it (its build is about to change)."""
    server = LlamaServer.get_active_llama_server()
    if server is not None and server.engine == ENGINE_DS4 and server.is_running:
        await server.stop()
        await req.connection.send(
            Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "model": None})
        )


async def _handle_ds4_install(req: Request) -> None:
    """``ds4.install``: bring every pinned DwarfStar build up to its pin (D33, D43).

    The main build and the ergo build, always both, one after another,
    streaming one ``ds4.install.progress`` run whose percentages span all of
    them (:func:`kodo.llms.ds4.install_ds4_builds`).
    """
    kodo_dir = kodo_user_dir()
    if all(row["up_to_date"] for row in _ds4_builds_payload(kodo_dir)):
        names = " and ".join(b.label for b in DS4_BUILDS)
        await req.connection.send(
            Envelope.make_event(
                EVT_DS4_INSTALL_PROGRESS,
                {
                    "percent": 100,
                    "message": f"{names} {'is' if len(DS4_BUILDS) == 1 else 'are'} "
                    "already installed",
                    "up_to_date": True,
                },
            )
        )
        return
    pinned = {build.commit for build in DS4_BUILDS}
    if any(install.commit not in pinned for install in find_ds4_installs(kodo_dir)):
        # Building deletes every build kodo no longer pins, which a running
        # ds4-server (adopted from before an upgrade) may be using.
        await _stop_ds4_server(req)

    def work(progress_cb: Callable[[int, str], None]) -> None:
        install_ds4_builds(kodo_dir, progress_cb)

    await _stream_llamacpp_progress(req, work, event=EVT_DS4_INSTALL_PROGRESS, what="DwarfStar")


async def _handle_ds4_uninstall(req: Request) -> None:
    """``ds4.uninstall``: stop a running ds4-server, then delete ``~/.kodo/ds4`` (every build)."""
    await _stop_ds4_server(req)
    try:
        await asyncio.to_thread(uninstall_ds4, kodo_user_dir())
    except OSError as exc:
        _log.exception("DwarfStar uninstall failed")
        await req.connection.send(
            Envelope.make_event(
                EVT_ERROR,
                {
                    "code": "ds4_uninstall_failed",
                    "message": f"Could not remove DwarfStar: {exc}",
                    "recoverable": True,
                },
            )
        )
    builds = _ds4_builds_payload(kodo_user_dir())
    await req.reply(
        {
            "type": "ds4.uninstall.ack",
            "installed_commit": builds[0]["installed_commit"],
            "builds": builds,
        }
    )


async def _request_hf_token(req: Request) -> str:
    """Request the active HF access token from the connected extension.

    Returns the token string, or empty string if no token is configured or
    the connection is session-bound (responses can't be routed back on
    session connections). The token is optional — downloads proceed without
    it for public repos.
    """
    connection = req.connection
    # On a session-bound connection the response can't be routed back
    # (ConnectionRegistry dispatches responses to the session channel,
    # not the connection). Bail out immediately — no token from this path.
    # We check both the explicit session from the request payload AND whether
    # the connection itself is bound to a session (the test harness sends
    # control messages on a session connection without a session_id in the
    # payload, so req.session alone is insufficient).
    if req.session is not None:
        return ""
    bound_session = req.manager.session_for_connection(connection.id)
    if bound_session is not None:
        return ""

    req_id = uuid.uuid4().hex
    loop = asyncio.get_event_loop()
    future = loop.create_future()
    connection.register_response_future(req_id, future)

    try:
        await connection.send(
            Envelope(
                kind="request",
                id=req_id,
                payload={"type": SREQ_HF_TOKEN_REQUEST},
            )
        )

        # Wait with a timeout — extension should respond quickly
        try:
            payload = await asyncio.wait_for(future, timeout=10.0)
        except TimeoutError:
            future.cancel()
            return ""  # No token available — proceed without auth
        except asyncio.CancelledError:
            # Connection dropped mid-request (ConnectionRegistry.run_ws's
            # finally cancels every pending future on disconnect) — proceed
            # without a token rather than let this propagate out of the
            # fire-and-forget background download task.
            return ""

        error = payload.get("error")
        if error:
            return ""  # User cancelled or no token

        return str(payload.get("hf_token", ""))
    finally:
        # Clean up the future even if something went wrong (no-op if already
        # resolved — resolve_response never raises).
        connection.resolve_response(req_id, {})


def _run_background_download(
    model_id: str, work: Callable[[], Coroutine[object, object, object]], connection: Connection
) -> None:
    """Fire-and-forget an async download/resume call as a background task.

    ``work`` is native ``asyncio`` (:mod:`kodo.llms.local` runs its transfers
    as several concurrent ``aiohttp`` requests, not a blocking call), so this
    just schedules it as a task — no worker thread involved, and every other
    connection's requests are still serviced on the same event loop while it
    runs.

    Byte-level progress is **not** streamed back over this (or any) connection
    — kodo-vsix follows it by polling ``manager-state.json`` directly off disk
    instead (see doc/LOCAL_MODEL_MANAGER.md §11), which is what lets the
    transfer survive the requesting connection/window closing entirely.

    The *outcome* is different: once ``work`` finishes (successfully, with a
    ``LocalModelError``, or with any other exception), a fresh
    ``local_llm.registry_state`` is pushed back on *connection* — the same
    event every other ``local_llm.*`` mutation already replies with — so the
    requesting window's sidebar and Local Inference Settings panel pick up
    the new ``installed``/``installed_path`` state without needing to
    reconnect or reopen the panel. A ``LocalModelError`` also gets an ``error``
    event of its own (same ``local_llm_error`` code as the synchronous
    validation failures in this module) *before* that registry_state push, so
    kodo-vsix surfaces it as a notification instead of the failure only ever
    reaching the server log — see doc/LOCAL_MODEL_MANAGER.md §11. Best-effort:
    ``Connection.send`` silently no-ops if the socket already closed (e.g. the
    window closed mid-download).
    """

    async def run() -> None:
        try:
            await work()
        except LocalModelError as exc:
            _log.exception("Background download failed for %r", model_id)
            # A gated-repo rejection is a wrapped GatedRepoError (see
            # kodo.llms.local._hf.resolve_file/list_repo_files, both of which
            # `raise ShardResolutionError(...) from exc` to preserve it as
            # __cause__) — checked by type, not by sniffing the message text,
            # since substring-matching "gated" would also fire on unrelated
            # failures whose message happens to contain e.g. "aggregated".
            if isinstance(exc.__cause__, GatedRepoError):
                await connection.send(
                    Envelope.make_event(
                        EVT_HF_TOKEN_REVOKE,
                        {"message": "HF token was rejected for a gated repository"},
                    )
                )
            await connection.send(
                Envelope.make_event(
                    EVT_ERROR,
                    {
                        "code": "local_llm_error",
                        "message": f"Download of {model_id!r} failed: {exc}",
                        "recoverable": True,
                    },
                )
            )
        finally:
            await connection.send(
                Envelope.make_event(EVT_LOCAL_LLM_REGISTRY_STATE, _local_registry_payload())
            )

    asyncio.create_task(run())


#: Families whose MTP heads are downloading right now. Two quants of one family
#: finishing close together must not start two transfers into the same head's
#: ``.part`` file — LocalModelManager keys its pause signal by model id and does
#: not guard against a second concurrent download of one id.
_mtp_head_downloads_in_flight: set[str] = set()


def _start_mtp_head_download(req: Request, entry: LocalLLMEntry, hf_token: str | None) -> None:
    """Fetch *entry*'s family MTP heads in the background, unless done or underway.

    A family's standalone heads (``mtp_sidecars.json``) are shared by every
    quant, so they are fetched once a quant is downloaded — never before, so
    the model itself is usable as early as possible — as a separate background
    download with its own failure report: a head that fails leaves the quant
    installed and the MTP knob falling back to no speculative decoding at
    launch. Every head the family lists is fetched, not just a selected one.

    Args:
        req: The request that started it; its connection gets the outcome.
        entry: The entry whose family's heads to fetch.
        hf_token: The token the quant was downloaded with, or ``None`` to
            request one (inside the background task — see
            :func:`_handle_local_llm_install`).
    """
    kodo_dir = kodo_user_dir()
    base_llm = entry.base_llm
    if base_llm in _mtp_head_downloads_in_flight or not missing_mtp_sidecars(entry, kodo_dir):
        return
    _mtp_head_downloads_in_flight.add(base_llm)

    async def _download() -> None:
        try:
            token = hf_token if hf_token is not None else await _request_hf_token(req)
            await download_mtp_sidecars(entry, kodo_dir, token=token or None)
        finally:
            _mtp_head_downloads_in_flight.discard(base_llm)

    _run_background_download(f"MTP heads for {base_llm}", _download, req.connection)


async def _handle_local_llm_install(req: Request) -> None:
    name = str(req.env.payload.get("name", "")).strip()
    if not name:
        return
    kodo_dir = kodo_user_dir()
    entry = get_local_registry(kodo_dir).get(name)
    if entry is None or entry.kind not in ("hardcoded_hf", "custom_hf"):
        await _reply_local_llm_error(req, f"Unknown or non-downloadable model: {name!r}")
        return
    if entry.engine == ENGINE_DS4:
        await _start_ds4_build(req, entry)
        return
    manager = get_local_model_manager(kodo_dir)

    # Kickoff state must be *sent* (not just scheduled) before the background
    # task is created — otherwise the completion push racing the kickoff
    # send on independent await chains could land the two registry_state
    # events on the wire out of order (observed with a near-instant fake
    # download in tests; a real multi-second HF transfer masks it, but
    # nothing guarantees that).
    await _send_registry_state(req)

    async def _download() -> None:
        # The HF token is requested from *inside* the background task, not
        # before it: ConnectionRegistry.run_ws reads one frame at a time and
        # awaits each handler in turn, so a synchronous await here (i.e.
        # before _run_background_download hands this off as an independent
        # task) would deadlock — the extension's response is itself the next
        # frame on this same connection, which the read loop can't reach
        # until this handler returns. Same reasoning applies to every other
        # _download() below.
        hf_token = await _request_hf_token(req)
        await manager.download_model(
            entry.name, entry.repo_id, entry.filename, token=hf_token or None
        )
        if _local_entry_installed(entry, kodo_dir):
            _start_mtp_head_download(req, entry, hf_token)

    _run_background_download(name, _download, req.connection)


async def _start_ds4_build(req: Request, entry: LocalLLMEntry) -> None:
    """Install a DwarfStar entry: build DwarfStar if needed, then download its model.

    :func:`kodo.llms.ds4.install_ds4_model` downloads the pinned ready-made
    file, merging a split one into one file as it goes (doc/DS4_BACKEND.md
    §3), recorded as the entry's download so the extension's progress, pause,
    resume and uninstall work unchanged. Install and resume both land here;
    an interrupted download continues where it stopped.

    Args:
        req: The install or resume request.
        entry: A ``ds4`` entry.
    """
    spec = ds4_model_for(entry.repo_id, entry.filename)
    if spec is None:
        await _reply_local_llm_error(
            req, f"kodo ships no DwarfStar model at {entry.repo_id}/{entry.filename}"
        )
        return
    kodo_dir = kodo_user_dir()
    manager = get_local_model_manager(kodo_dir)
    await _send_registry_state(req)  # see the ordering note in _handle_local_llm_install

    async def _build() -> None:
        # See _handle_local_llm_install for why the token is requested here.
        hf_token = await _request_hf_token(req)
        await install_ds4_model(
            manager, entry.name, spec, kodo_dir, token=hf_token or None, log=_log.info
        )

    _run_background_download(entry.name, _build, req.connection)


async def _handle_local_llm_resume(req: Request) -> None:
    name = str(req.env.payload.get("name", "")).strip()
    if not name:
        return
    manager = get_local_model_manager(kodo_user_dir())
    if manager.get_record(name) is None:
        await _reply_local_llm_error(req, f"No download record for {name!r} — nothing to resume")
        return

    ds4_entry = get_local_registry(kodo_user_dir()).get(name)
    if ds4_entry is not None and ds4_entry.engine == ENGINE_DS4:
        await _start_ds4_build(req, ds4_entry)
        return

    await _send_registry_state(req)  # see the ordering note in _handle_local_llm_install

    async def _download() -> None:
        # See _handle_local_llm_install for why the token is requested here.
        hf_token = await _request_hf_token(req)
        await manager.resume_download(name, token=hf_token or None)
        kodo_dir = kodo_user_dir()
        entry = get_local_registry(kodo_dir).get(name)
        if entry is not None and _local_entry_installed(entry, kodo_dir):
            _start_mtp_head_download(req, entry, hf_token)

    _run_background_download(name, _download, req.connection)


async def _handle_local_llm_pause(req: Request) -> None:
    name = str(req.env.payload.get("name", "")).strip()
    if name:
        get_local_model_manager(kodo_user_dir()).pause_download(name)
        _log.info("Paused download %r", name)
    await _send_registry_state(req)


async def _handle_local_llm_uninstall(req: Request) -> None:
    name = str(req.env.payload.get("name", "")).strip()
    if name:
        kodo_dir = kodo_user_dir()
        await asyncio.to_thread(get_local_model_manager(kodo_dir).uninstall, name)
        _log.info("Uninstalled model %r", name)
        # The family's MTP heads go with its last quant, and not before.
        await asyncio.to_thread(prune_mtp_sidecars, kodo_dir)
    await _send_registry_state(req)


async def _handle_local_llm_update(req: Request) -> None:
    """Re-fetch an installed model whose remote GGUF has changed.

    Deliberately composed from the exact same two calls
    ``local_llm.uninstall``/``local_llm.install`` already make —
    ``LocalModelManager.uninstall`` then ``.download_model`` via
    ``_run_background_download`` — rather than a new "atomic update" code
    path, so an update goes through the same manager-state transitions
    (uninstalled -> kickoff -> downloading -> installed/failed) a user
    manually clicking Uninstall then Install would produce. See
    doc/LOCAL_MODEL_MANAGER.md §12. The one difference: the family's MTP
    heads are not pruned in between — the model is coming straight back, and
    re-fetching up to ~15 GB of heads for that would be pure waste.
    """
    name = str(req.env.payload.get("name", "")).strip()
    if not name:
        return
    kodo_dir = kodo_user_dir()
    entry = get_local_registry(kodo_dir).get(name)
    if entry is None or entry.kind not in ("hardcoded_hf", "custom_hf"):
        await _reply_local_llm_error(req, f"Unknown or non-downloadable model: {name!r}")
        return
    manager = get_local_model_manager(kodo_dir)
    await asyncio.to_thread(manager.uninstall, name)
    _log.info("Uninstalled model %r for update", name)

    # Reflects the now-uninstalled entry — the same state a plain
    # local_llm.uninstall would send, and (since the model is already not
    # installed at this point) also the correct "kickoff" state for the
    # install half below. Must be sent before the background task is created,
    # same ordering requirement as _handle_local_llm_install.
    await _send_registry_state(req)

    async def _download() -> None:
        # See _handle_local_llm_install for why the token is requested here.
        hf_token = await _request_hf_token(req)
        await manager.download_model(
            entry.name, entry.repo_id, entry.filename, token=hf_token or None
        )
        if _local_entry_installed(entry, kodo_dir):
            _start_mtp_head_download(req, entry, hf_token)

    _run_background_download(name, _download, req.connection)


async def _handle_local_llm_check_updates(req: Request) -> None:
    """Fire-and-forget background ETag scan — see MSG_LOCAL_LLM_CHECK_UPDATES.

    No synchronous reply: the client doesn't wait for one, and the scan
    itself (one metadata round trip per installed file, across however many
    names were sent) can take a while. ``EVT_LOCAL_LLM_UPDATES_AVAILABLE`` is
    pushed on this connection once every name has been checked.
    """
    raw_names = req.env.payload.get("names", [])
    names = (
        [str(n).strip() for n in raw_names if str(n).strip()] if isinstance(raw_names, list) else []
    )
    if not names:
        return
    kodo_dir = kodo_user_dir()
    registry = get_local_registry(kodo_dir)
    manager = get_local_model_manager(kodo_dir)
    connection = req.connection

    async def run() -> None:
        updatable: list[str] = []
        for name in names:
            entry = registry.get(name)
            if entry is None or entry.kind not in ("hardcoded_hf", "custom_hf"):
                continue  # not an HF-backed entry — no remote to compare against
            if await manager.check_for_update(name):
                updatable.append(name)
        await connection.send(
            Envelope.make_event(EVT_LOCAL_LLM_UPDATES_AVAILABLE, {"updatable": updatable})
        )

    asyncio.create_task(run())


async def _handle_openrouter_models_refresh(req: Request) -> None:
    """Re-fetch OpenRouter's model catalog on demand — see MSG_OPENROUTER_MODELS_REFRESH.

    Unlike ``_handle_local_llm_check_updates`` above, this awaits the fetch
    and replies synchronously — one OpenRouter round trip, not a per-file
    scan, so there's no need for a separate progress/event push. A fetch
    failure still replies with whatever was already cached
    (``refresh_openrouter_catalog``'s own fallback) rather than an error;
    there's nothing actionable for the client to do differently.
    """
    kodo_dir = kodo_user_dir()
    await refresh_openrouter_catalog(kodo_dir)
    await req.reply(
        {
            "type": "openrouter.models.refresh.ack",
            "models": _openrouter_catalog_payload(kodo_dir),
        }
    )


async def _handle_bedrock_models_refresh(req: Request) -> None:
    """Re-fetch Bedrock's model catalog for one region — see MSG_BEDROCK_MODELS_REFRESH.

    Shaped like ``_handle_openrouter_models_refresh`` above (await the fetch,
    reply synchronously with the result), with one structural difference: the
    credentials come *in the request*. ListFoundationModels is a signed AWS
    call and the server holds no Bedrock credentials of its own — they live in
    the client's SecretStorage and are normally pulled per LLM dispatch over a
    session's response channel, which a control-connection handler like this
    one doesn't have.

    A missing/invalid credential blob is not an error reply: the fetch simply
    fails, ``refresh_bedrock_catalog`` falls back to whatever was cached, and
    the client renders an empty (or stale) picker — the same non-actionable
    outcome as a network failure.
    """
    kodo_dir = kodo_user_dir()
    api_key = str(req.env.payload.get("api_key", ""))
    region = str(req.env.payload.get("region", "")) or DEFAULT_BEDROCK_REGION
    await refresh_bedrock_catalog(kodo_dir, api_key, region)
    await req.reply(
        {
            "type": "bedrock.models.refresh.ack",
            "models": _bedrock_catalog_payload(kodo_dir, region),
            "region": region,
            "tier_defaults": _bedrock_tier_defaults_payload(kodo_dir, region),
        }
    )


def _make_cloud_models_refresh_handler(config: Config) -> HandlerFn:
    """Bind :func:`_handle_cloud_models_refresh` to *config*, whose settings its reply reads."""

    async def _handle(req: Request) -> None:
        await _handle_cloud_models_refresh(req, config)

    return _handle


async def _handle_cloud_models_refresh(req: Request, config: Config) -> None:
    """Re-fetch one direct vendor's model catalog — see MSG_CLOUD_MODELS_REFRESH.

    Shaped like ``_handle_bedrock_models_refresh`` above: the key comes in
    the request (a control-connection handler has no session to pull one
    over), and the reply carries the vendor's catalog as it stands after the
    fetch. Unlike it, the reply comes from a background task, as
    ``_handle_bedrock_token_generate``'s does: the connection registry awaits
    handlers one frame at a time, and a vendor fetch may take up to 30 s, so
    a client refreshing several vendors must not queue the connection's
    other messages behind them. An unknown vendor or an empty key is an
    ``ok: false`` reply, not an error frame; a failed fetch keeps the
    last-known-good catalog (``refresh_cloud_catalog``'s own fallback) and
    reports why. The key is never stored or logged.
    """
    kodo_dir = kodo_user_dir()
    vendor = str(req.env.payload.get("vendor", ""))
    api_key = str(req.env.payload.get("api_key", ""))

    async def run() -> None:
        error: str | None
        if vendor not in CATALOG_VENDORS:
            error = f"Unknown cloud catalog vendor {vendor!r}"
        elif not api_key:
            error = "No API key"
        else:
            error = (await refresh_cloud_catalog(vendor, api_key, kodo_dir)).error
        await req.reply(
            {
                "type": "cloud.models.refresh.ack",
                "vendor": vendor,
                "ok": error is None,
                "error": error,
                "registry": (
                    _cloud_vendor_payload(vendor, kodo_dir, config.reload_settings())
                    if vendor in CATALOG_VENDORS
                    else None
                ),
            }
        )

    asyncio.create_task(run())


async def _handle_bedrock_profiles_list(req: Request) -> None:
    """``bedrock.profiles.list`` — the AWS profiles on this machine (MSG_BEDROCK_PROFILES_LIST)."""
    profiles = await asyncio.to_thread(list_bedrock_profiles)
    await req.reply({"type": "bedrock.profiles.list.ack", "profiles": profiles})


async def _handle_bedrock_token_generate(req: Request) -> None:
    """``bedrock.token.generate`` — mint a bearer token (MSG_BEDROCK_TOKEN_GENERATE).

    Replies from a background task: the connection registry awaits handlers
    one frame at a time, and minting can wait on ``credential_process`` or an
    SSO refresh for up to a minute.
    """
    profile = str(req.env.payload.get("profile", ""))
    region = str(req.env.payload.get("region", "")) or DEFAULT_BEDROCK_REGION

    async def run() -> None:
        try:
            token = await mint_bedrock_token(profile, region)
        except (BedrockTokenError, OSError) as exc:
            if isinstance(exc, OSError):  # BedrockTokenError is logged where it is raised
                _log.warning("Could not start the AWS token helper: %s", exc)
            await req.reply({"type": "bedrock.token.generate.ack", "error": str(exc)})
            return
        await req.reply(
            {
                "type": "bedrock.token.generate.ack",
                "token": token.token,
                "issued_at": token.issued_at,
                "expires_at": token.expires_at,
            }
        )

    asyncio.create_task(run())


async def _handle_local_llm_registry_get(req: Request) -> None:
    """``local_llm.registry_get`` — re-read the registry (the Model Importer writes files)."""
    await _send_registry_state(req)


async def _handle_local_llm_hf_search(req: Request) -> None:
    """``local_llm.hf_search`` — search Hugging Face for GGUF repos (MSG_LOCAL_LLM_HF_SEARCH).

    Replies from a background task: the connection registry awaits handlers
    one frame at a time, and a search fired on every pause in typing must not
    queue the control connection's other messages behind a slow Hub. Searches
    anonymously (or with the server's own ``HF_TOKEN``) — unlike a download it
    never asks the extension for its token, which would add a round trip to
    every keystroke for no gain: gated repos are listed without one.
    """
    raw_query = req.env.payload.get("query", "")
    query = raw_query if isinstance(raw_query, str) else ""

    async def run() -> None:
        try:
            found = await LocalCatalogService(kodo_user_dir()).search_repos(query)
            payload: dict[str, object] = {**found, "error": ""}
        except ModelImportError as exc:
            payload = {"query": query, "results": [], "error": str(exc)}
        await req.reply({"type": "local_llm.hf_search.ack", **payload})

    asyncio.create_task(run())


async def _send_registry_state(req: Request) -> None:
    await req.connection.send(
        Envelope.make_event(EVT_LOCAL_LLM_REGISTRY_STATE, _local_registry_payload())
    )


async def _reply_local_llm_error(req: Request, message: str) -> None:
    await req.connection.send(
        Envelope.make_event(
            EVT_ERROR, {"code": "local_llm_error", "message": message, "recoverable": True}
        )
    )


def _parse_non_negative_int(raw: object) -> int:
    """Best-effort int parse for a numeric webview field — used for
    ``context_window`` (add_file). Anything unparseable,
    missing, or falsy collapses to ``0`` ("unset"/"unknown")."""
    try:
        return int(cast(int, raw) or 0)
    except (TypeError, ValueError):
        return 0


def _entry_base_args(payload: dict[str, object]) -> dict[str, str]:
    """The ``base_llama_args`` for an entry being added from an "Add local LLM" modal.

    The launch args typed into that form are the one launch-arg input a
    user-added entry contributes. They become its ``base_llama_args`` — the
    floor its Default profile's knobs layer on top of — rather than a separate
    profile, so the entry gets the same knob-driven Configure modal every
    built-in LLM has. :func:`~kodo.llms.local_registry._entries._with_custom_entry_knobs`
    merges the shared base args (``--jinja`` and friends) under these on load,
    so an empty form still produces a working launch.
    """
    return parse_llama_args(payload.get("llama_args", {}))


async def _handle_local_llm_add_file(req: Request) -> None:
    payload = req.env.payload
    entry = LocalLLMEntry(
        name=str(payload.get("name", "")).strip(),
        kind="custom_file",
        description=str(payload.get("description", "")),
        path=str(payload.get("path", "")).strip(),
        context_window=_parse_non_negative_int(payload.get("context_window", 0)),
        base_llama_args=_entry_base_args(payload),
    )
    if not entry.name or not entry.path:
        await _reply_local_llm_error(req, "name and path are both required")
        return
    kodo_dir = kodo_user_dir()
    try:
        add_local_entry(kodo_dir, entry)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    await _send_registry_state(req)


async def _handle_local_llm_add_server_url(req: Request) -> None:
    payload = req.env.payload
    entry = LocalLLMEntry(
        name=str(payload.get("name", "")).strip(),
        kind="custom_server_url",
        description=str(payload.get("description", "")),
        url=str(payload.get("url", "")).strip(),
        # Not a process kodo launches: no base args, no knobs, no profiles.
        base_llama_args={},
        knobs=(),
    )
    if not entry.name or not entry.url:
        await _reply_local_llm_error(req, "name and url are both required")
        return
    try:
        add_local_entry(kodo_user_dir(), entry)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    await _send_registry_state(req)


async def _handle_local_llm_remove(req: Request) -> None:
    """Remove a user's entry (MSG_LOCAL_LLM_REMOVE), and its download if it has one.

    The entry goes first: ``remove_local_entry`` is what refuses a shipped
    entry, so a refused name never loses its download. Only then is the GGUF
    freed and the family's MTP heads re-judged — after the entry, because a
    deleted user catalog file can take its family's ``mtp_sidecars.json`` with
    it, which is what makes those heads stale. A user file that overrode a
    shipped entry reverts to that entry, not installed.
    """
    name = str(req.env.payload.get("name", "")).strip()
    kodo_dir = kodo_user_dir()
    try:
        entry = get_local_registry(kodo_dir).get(name)
        is_downloadable = entry is not None and entry.kind in ("hardcoded_hf", "custom_hf")
        remove_local_entry(kodo_dir, name)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    manager = get_local_model_manager(kodo_dir)
    # get_record (not get_model_path) so a *partial* download record isn't
    # orphaned in manager-state.json when its registry entry disappears —
    # get_model_path is None for anything not yet fully installed.
    if is_downloadable and manager.get_record(name) is not None:
        await asyncio.to_thread(manager.uninstall, name)
        _log.info("Uninstalled model %r", name)
    await asyncio.to_thread(prune_mtp_sidecars, kodo_dir)
    await _send_registry_state(req)


async def _handle_local_llm_add_profile(req: Request) -> None:
    payload = req.env.payload
    entry_name = str(payload.get("name", "")).strip()
    try:
        profile = add_profile(
            kodo_user_dir(),
            entry_name,
            str(payload.get("profile_name", "")).strip(),
            description=str(payload.get("description", "")),
            llama_args=parse_llama_args_text(payload.get("llama_args_text", "")),
        )
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    _log.info("Added profile %r (%r) to %r", profile.name, profile.id, entry_name)
    await _send_registry_state(req)


async def _handle_local_llm_update_profile(req: Request) -> None:
    payload = req.env.payload
    entry_name = str(payload.get("name", "")).strip()
    profile_id = str(payload.get("profile_id", "")).strip()
    kodo_dir = kodo_user_dir()
    try:
        profile = update_profile(
            kodo_dir,
            entry_name,
            profile_id,
            str(payload.get("profile_name", "")).strip(),
            description=str(payload.get("description", "")),
            llama_args=parse_llama_args_text(payload.get("llama_args_text", "")),
        )
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    _log.info("Updated profile %r (%r) on %r", profile.name, profile.id, entry_name)
    # No restart: the next prompt of a session using this profile sees a new
    # command line and restarts llama-server then (doc/SESSION_LLM_BINDING.md D1).
    await _send_registry_state(req)


async def _handle_local_llm_remove_profile(req: Request) -> None:
    entry_name = str(req.env.payload.get("name", "")).strip()
    profile_id = str(req.env.payload.get("profile_id", "")).strip()
    kodo_dir = kodo_user_dir()
    try:
        remove_profile(kodo_dir, entry_name, profile_id)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    await _send_registry_state(req)


async def _handle_local_llm_set_active_profile(req: Request) -> None:
    entry_name = str(req.env.payload.get("name", "")).strip()
    profile_id = str(req.env.payload.get("profile_id", "")).strip()
    kodo_dir = kodo_user_dir()
    try:
        set_active_profile(kodo_dir, entry_name, profile_id)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    await _send_registry_state(req)


async def _handle_local_llm_set_knobs(req: Request) -> None:
    """Apply the Configure modal's whole knob selection for one entry.

    Only the sidebar's stored choice changes: llama-server is not restarted.
    A session that binds to the new values sees a different command line at
    its next prompt and restarts it then (doc/SESSION_LLM_BINDING.md D1, D6).
    """
    entry_name = str(req.env.payload.get("name", "")).strip()
    raw = req.env.payload.get("knobs")
    selections = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    kodo_dir = kodo_user_dir()
    entry = get_local_registry(kodo_dir).get(entry_name)
    try:
        set_knobs(kodo_dir, entry_name, selections)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    _log.info("Set knobs on %r: %s", entry_name, selections)
    # Picking an MTP head that is not on disk — the model predates its family's
    # heads, or their download failed — fetches the family's heads now; until
    # they land, the model launches without speculative decoding.
    if entry is not None and _local_entry_installed(entry, kodo_dir):
        head = get_selected_mtp_sidecar(kodo_dir, entry)
        if head is not None and head.id in missing_mtp_sidecars(entry, kodo_dir):
            _start_mtp_head_download(req, entry, None)
    await _send_registry_state(req)


async def _handle_llama_server_override_set(req: Request) -> None:
    path = str(req.env.payload.get("path", "")).strip()
    try:
        set_llama_server_override_path(kodo_user_dir(), path)
    except ValueError as exc:
        await _reply_local_llm_error(req, str(exc))
        return
    await _send_registry_state(req)


async def _handle_llama_server_override_remove(req: Request) -> None:
    clear_llama_server_override_path(kodo_user_dir())
    await _send_registry_state(req)


def _make_llama_start_handler(config: Config, gateway: LLMGateway) -> HandlerFn:
    """Build ``llama.start``: launch the sidebar's local card, through the llama-server lease.

    The sidebar's Start waits like any session request would while another
    session's turn holds llama-server on a different command line
    (doc/SESSION_LLM_BINDING.md §3), so it can never swap the model out from
    under a running turn.
    """

    async def _handle_llama_start(req: Request) -> None:
        benchmark = gateway.exclusive_label
        if benchmark is not None:
            # Waiting would hold this connection's handler for the whole run.
            await req.connection.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE,
                    {
                        "running": False,
                        "model": None,
                        "error": f"llama.cpp is in use by the benchmark {benchmark!r}. "
                        "Start it after the benchmark ends.",
                    },
                )
            )
            return
        user_dir = kodo_user_dir()
        settings = config.reload_settings()
        models_map = settings.get("models", {})
        model_name = str(models_map.get("local", "") if isinstance(models_map, dict) else "")
        if not model_name:
            await req.connection.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE,
                    {"running": False, "model": None, "error": "No local model selected"},
                )
            )
            return
        registry = get_local_registry(user_dir)
        entry = registry.get(model_name)
        if entry is None:
            error = f"Unknown local model: {model_name!r}"
            await req.connection.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE, {"running": False, "model": None, "error": error}
                )
            )
            return

        if entry.kind == "custom_server_url":
            # Not managed by kodo — stop our own server unless a session's turn
            # is using it, and report it stopped; the plugin itself points its
            # client at entry.url on the next dispatch.
            managed = LlamaServer.get_active_llama_server()
            if managed is not None and managed.is_running and not gateway.local_holders:
                await managed.stop()
            await req.connection.send(
                Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "model": None})
            )
            return

        holder = f"llama.start:{uuid.uuid4().hex}"
        try:
            await gateway.acquire_local(
                holder, plan_llama_command(entry, user_dir), sink=req.connection
            )
            server = await ensure_llama_running(entry, user_dir)
        except Exception as exc:  # noqa: BLE001
            await req.connection.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE, {"running": False, "model": None, "error": str(exc)}
                )
            )
            return
        finally:
            gateway.release_local(holder)
        await req.connection.send(
            Envelope.make_event(
                EVT_LLAMA_STATE, {"running": True, "model": server.model_name, "port": server.port}
            )
        )

    return _handle_llama_start


def _make_llama_stop_handler(gateway: LLMGateway) -> HandlerFn:
    """Build ``llama.stop``: refused while a session's turn holds llama-server (§3)."""

    async def _handle_llama_stop(req: Request) -> None:
        server = LlamaServer.get_active_llama_server()
        if gateway.local_holders and server is not None and server.is_running:
            await req.connection.send(
                Envelope.make_event(
                    EVT_LLAMA_STATE,
                    {
                        "running": True,
                        "model": server.model_name,
                        "port": server.port,
                        "error": "llama.cpp is in use by a running session turn. "
                        "Stop it after the turn ends.",
                    },
                )
            )
            return
        if server is not None:
            await server.stop()
        await req.connection.send(
            Envelope.make_event(EVT_LLAMA_STATE, {"running": False, "model": None})
        )

    return _handle_llama_stop


def _make_server_shutdown_handler(conn_registry: ConnectionRegistry) -> HandlerFn:
    """Build the ``server.shutdown`` handler (doc/WS_PROTOCOL.md §7.6g).

    Acks first, then hands off to
    :meth:`ConnectionRegistry.request_shutdown`, which takes the ordinary
    graceful-stop path — so the llama-server teardown the caller cares about
    is :func:`_stop_background` (``on_shutdown``), not code duplicated here.
    Keeping it there means one teardown path for SIGTERM, the idle self-reap
    and this command alike; if you ever stop tearing llama-servers down in
    ``_stop_background``, this command stops covering them too.
    """

    async def _handle_server_shutdown(req: Request) -> None:
        reason = str(req.env.payload.get("reason") or "client request")
        _log.info("Client requested server shutdown: %s", reason)
        await req.reply({"type": "server.shutdown.ack", "ok": True, "pid": os.getpid()})
        conn_registry.request_shutdown(reason)

    return _handle_server_shutdown


# ------------------------------------------------------------------
# App factory
# ------------------------------------------------------------------


async def _start_background_headless(app: web.Application) -> None:
    """The headless server's startup: only what a sandboxed run needs.

    Skips every step of :func:`_start_background` that touches state shared
    with the user's own kodo — adopting a running llama-server, the startup
    model purge (the headless home links real directories, so a
    version-skewed purge could delete real downloads), the titler (a second
    llama-server competing for the GPU) and the OpenRouter catalog refresh.
    The bundled utilities (rg/fd/uv) are still ensured: the file tools need
    them.
    """
    await asyncio.to_thread(ensure_all_utils, kodo_user_dir())


async def _start_background(app: web.Application) -> None:
    user_dir = kodo_user_dir()

    # Fire-and-forget (doc/INTERNALS.md §10c), and deliberately kicked off
    # *before* the ensure_all_utils await below rather than after: the titler
    # backs the session-opening greeting (kodo.titling.generate_greeting,
    # runtime._engine._greeting.SessionGreeter) which fires the moment the
    # very first hello creates a session, so the earlier this starts loading,
    # the more likely a first-run model download or subprocess health-check
    # has finished by then. Still never delays kodo itself from accepting
    # connections — titling (and the greeter riding it) is simply unavailable
    # until this finishes, same as before.
    llama_install = find_installed(user_dir)
    if llama_install is not None:
        asyncio.create_task(start_titling(user_dir, _current_housekeeper_llm_id()))

    # Fire-and-forget, same tolerance-for-a-cold-cache posture as the titler
    # above: fetches immediately, then keeps re-fetching on a 12-hour TTL for
    # as long as the server runs (kodo.llms.run_openrouter_catalog_refresh_loop).
    # The OpenRouter Cloud AI Settings tab's model picker is simply empty
    # until the first fetch lands.
    asyncio.create_task(run_openrouter_catalog_refresh_loop(user_dir))

    # Ensure the bundled third-party utils (uv, ripgrep, fd) are present under
    # ~/.kodo/bin. Best-effort and idempotent: a no-op once already present,
    # so this only does real work on a first console-style launch. Off the
    # event loop (asyncio.to_thread) so a first-run download does not delay
    # server readiness.
    await asyncio.to_thread(ensure_all_utils, user_dir)

    running = find_running_server(user_dir)
    if running is not None:
        model_path = (
            get_local_model_manager(user_dir).get_model_path(running.model)
            if running.model
            else None
        )
        # A surviving ds4-server is adopted like a llama-server: the runtime
        # file records its engine, and its binary is DwarfStar's own build.
        ds4_install = (
            find_ds4_install(user_dir, _ds4_build_of(user_dir, running.model))
            if running.engine == ENGINE_DS4
            else None
        )
        executable = (
            ds4_install.executable
            if ds4_install is not None
            else llama_install.executable
            if llama_install is not None and running.engine != ENGINE_DS4
            else None
        )
        if executable is not None and model_path is not None:
            cfg = LlamaServerConfig(
                executable=executable,
                model_path=model_path,
                kodo_dir=user_dir,
                model_name=running.model,
                host=running.host,
                port=running.port,
                engine=running.engine,
            )
            LlamaServer(cfg).adopt(running)

    # Reconcile this release's catalog with what the last one left on disk:
    # a renamed or retired hardcoded entry's knob selections, profiles and
    # downloaded GGUF are unreachable from every UI, so they are deleted here
    # (kodo.llms.llamacpp.purge_unknown_local_models). Once per start, after
    # the adoption above so an already-running llama-server's own model is
    # spared — its file is open, and Windows refuses to delete an open file.
    # Off the event loop: it rmtree's whole multi-GB model directories.
    await asyncio.to_thread(
        purge_unknown_local_models,
        user_dir,
        keep=(running.model,) if running is not None and running.model else (),
    )


async def _close_connections(app: web.Application) -> None:
    await app[CONNECTION_REGISTRY_KEY].close_connections()


async def _recover_harbor_jobs(app: web.Application) -> None:
    # Before any window connects: a run the previous server process never saw
    # end is marked interrupted, and its process tree killed (§4.5).
    await asyncio.to_thread(app[_HARBOR_JOBS_KEY].recover, WorkspaceLayout().sessions_dir)


async def _start_confinement(app: web.Application) -> None:
    confinement = app[_CONFINEMENT_KEY]
    if confinement is not None:
        confinement.start()


async def _stop_background(app: web.Application) -> None:
    try:
        # A benchmark run is stopped as Stop does — its finished trials are kept —
        # before the llama-server it runs on goes (D5).
        await app[_HARBOR_JOBS_KEY].stop_all()
        server = LlamaServer.get_active_llama_server()
        if server is not None and server.is_running:
            await server.stop()
        await stop_titling()
        await app[_MANAGER_KEY].shutdown()
    finally:
        # After the sessions: a session that is stopped records its interrupted
        # call, while a closed sandbox would hand it a failed result. Always,
        # because a confined command must not outlive the server.
        confinement = app[_CONFINEMENT_KEY]
        if confinement is not None:
            await confinement.close()


def _make_gpu_release(gateway: LLMGateway) -> Callable[[], Awaitable[None]]:
    """Build the hook that unloads llama-server when the last window disconnects.

    Never while someone holds it: a benchmark run holds it for its whole run,
    with no window needed (doc/BENCHMARK_SESSIONS.md §4.5).
    """

    async def _release_llama_gpu() -> None:
        if gateway.local_holders:
            return
        server = LlamaServer.get_active_llama_server()
        if server is not None and server.is_running:
            await server.stop()

    return _release_llama_gpu


async def _ws_endpoint(request: web.Request) -> web.StreamResponse:
    return await request.app[CONNECTION_REGISTRY_KEY].run_ws(request)


def create_app(config: Config) -> web.Application:
    """Build and configure the singleton-server aiohttp application.

    Args:
        config: Resolved server configuration.

    Returns:
        web.Application: Ready-to-serve aiohttp application.
    """
    _check_git_on_path()

    layout = WorkspaceLayout()
    layout.init()
    # The store has no installer — the user drops directories in — so the
    # directory they are told about must exist before they look for it.
    SkillStore(kodo_skills_dir()).ensure_root()
    # The notes folder exists from the start too, so that a person can find it.
    # Kōdo runs without it: `create_note` creates it, or says why it cannot.
    try:
        NoteStore(kodo_notes_dir(), within=kodo_user_dir(), scope=SCOPE_GLOBAL).ensure_root()
    except NoteError as exc:
        _log.warning("%s", exc)
    # Same reasoning for user-installed agents: the folder a user is told to
    # drop a bundle into — and that the Settings panel offers to open — must
    # exist before they go looking for it. ``ensure_root`` also creates the
    # shared ``subagents/`` directory, so both halves of the layout are there.
    UserAgentStore(kodo_agents_dir()).ensure_root()
    _setup_log_file(layout, config.log_level)
    # The user's standing instructions for every project (doc/NOTES.md §3). The
    # starter explains the file to whoever opens it and adds nothing to a
    # prompt. A failure must not stop the server.
    try:
        write_starter_kodo_md(layout.kodo_md, within=layout.kodo_dir)
    except OSError as exc:
        _log.warning("could not create %s: %s", layout.kodo_md, exc)
    # JSON Schemas for the user agent JSON files (AGENT_BUILDER §4), which
    # kodo-vsix maps onto ~/.kodo/agents/**.json in `json.schemas`. Written on
    # every start, only where the content changed, so they always match this
    # server's loaders. Editing help only: a failure must not stop the server.
    try:
        write_agent_schemas(layout.etc_dir)
    except OSError as exc:
        _log.warning("could not write the agent JSON Schemas: %s", exc)

    # The registry resolves the default agent, and the user's preference is a
    # settings key — injected as a live read so a change applies to the next
    # session without a server restart.
    registry = AgentRegistry(
        _AGENTS_DIR,
        preferred_default=lambda: str(config.reload_settings().get("default_agent", "")),
        user_dir=kodo_agents_dir(),
    )
    for entry in registry.broken_agents:
        # Visible, not fatal. A third-party bundle that does not load must never
        # stop the server — but it must not vanish silently either, or the user
        # is left wondering why the agent they installed is not in the picker.
        _log.warning("user agent %r failed to load (%s): %s", entry.name, entry.path, entry.error)
    gateway = LLMGateway(
        cloud_concurrency=lambda: _cloud_concurrency(config),
    )
    sandbox_root = config.headless_sandbox
    # Headless runner's server (doc/HEADLESS.md): one fixed sandbox posture for
    # every session, and local inference only ever by URL. Both are
    # process-wide for this server, never set in the interactive one.
    RemoteLlamaEndpoint.configure(config.llama_url)
    confinement = make_confinement(config)
    manager = SessionManager(
        registry=registry,
        gateway=gateway,
        get_settings=config.reload_settings,
        layout=layout,
        sandbox_root=sandbox_root,
        default_settings=Config.default_settings,
        confinement=confinement,
    )
    conn_registry = ConnectionRegistry(manager)
    conn_registry.set_gpu_release_hook(_make_gpu_release(gateway))
    jobs = HarborJobs(
        gateway=gateway, kodo_dir=layout.kodo_dir, get_settings=config.reload_settings
    )

    conn_registry.register_handler(MSG_HELLO, _make_hello_handler(config))
    conn_registry.register_handler(MSG_SESSION_LIST, _handle_session_list)
    conn_registry.register_handler(MSG_SESSION_RELEASE, _handle_session_release)
    conn_registry.register_handler(MSG_SESSION_DELETE, _make_session_delete_handler(jobs))
    conn_registry.register_handler(
        MSG_SESSION_DELETE_BY_ID, _make_session_delete_by_id_handler(jobs)
    )
    conn_registry.register_handler(MSG_SECURITY_ADD_RULE, _handle_security_add_rule)
    conn_registry.register_handler(MSG_SECURITY_RULES_LIST, _handle_security_rules_list)
    conn_registry.register_handler(MSG_SECURITY_RULES_DELETE, _handle_security_rules_delete)
    conn_registry.register_handler(
        MSG_SESSION_SECURITY_RULES_LIST, _handle_session_security_rules_list
    )
    conn_registry.register_handler(
        MSG_SESSION_SECURITY_RULES_DELETE, _handle_session_security_rules_delete
    )
    conn_registry.register_handler(
        MSG_STUCK_DETECTION_GET, _make_stuck_detection_get_handler(config)
    )
    conn_registry.register_handler(MSG_STUCK_DETECTION_SET, _handle_stuck_detection_set)
    conn_registry.register_handler(MSG_NOTES_SETTINGS_GET, _make_notes_settings_get_handler(config))
    conn_registry.register_handler(MSG_NOTES_SETTINGS_SET, _handle_notes_settings_set)
    conn_registry.register_handler(
        MSG_COMMAND_SCREENING_GET, make_command_screening_get_handler(config, confinement)
    )
    conn_registry.register_handler(
        MSG_COMMAND_SCREENING_SET, make_command_screening_set_handler(config, confinement)
    )
    conn_registry.register_handler(
        MSG_HOUSEKEEPER_LLM_GET, _make_housekeeper_llm_get_handler(config)
    )
    conn_registry.register_handler(MSG_HOUSEKEEPER_LLM_SET, _handle_housekeeper_llm_set)
    conn_registry.register_handler(
        MSG_DEFAULT_AGENT_GET, _make_default_agent_get_handler(config, registry)
    )
    conn_registry.register_handler(
        MSG_DEFAULT_AGENT_SET, _make_default_agent_set_handler(config, registry)
    )
    conn_registry.register_handler(MSG_AGENTS_LIST, _make_agents_list_handler(registry))
    conn_registry.register_handler(MSG_AGENTS_DELETE, _make_agents_delete_handler(registry))
    conn_registry.register_handler(MSG_AGENTS_INSTALL_SCAN, _handle_agents_install_scan)
    conn_registry.register_handler(MSG_AGENTS_INSTALL, _make_agents_install_handler(registry))
    conn_registry.register_handler(MSG_AGENTS_RELOAD, _make_agents_reload_handler(registry))
    conn_registry.register_handler(MSG_AGENTS_COPY_SCAN, _handle_agents_copy_scan)
    conn_registry.register_handler(MSG_AGENTS_COPY, _make_agents_copy_handler(registry))
    conn_registry.register_handler(MSG_AGENTS_VALIDATE, _make_agents_validate_handler(registry))
    conn_registry.register_handler(MSG_HARBOR_OPTIONS, _handle_harbor_options)
    conn_registry.register_handler(MSG_SKILLS_LIST, _handle_skills_list)
    conn_registry.register_handler(MSG_SKILLS_DELETE, _handle_skills_delete)
    conn_registry.register_handler(MSG_SKILLS_INSTALL_SCAN, _handle_skills_install_scan)
    conn_registry.register_handler(MSG_SKILLS_INSTALL, _handle_skills_install)
    conn_registry.register_handler(MSG_SKILLS_INSTALL_LOCAL, _handle_skills_install_local)
    conn_registry.register_handler(MSG_PROMPT_SUBMIT, _handle_prompt)
    conn_registry.register_handler(MSG_MODE_SET, _handle_mode)
    conn_registry.register_handler(MSG_AGENT_SET, _handle_agent_set)
    conn_registry.register_handler(MSG_AGENT_RUN, _handle_agent_run)
    conn_registry.register_handler(MSG_HARBOR_RUN, _make_harbor_run_handler(jobs))
    conn_registry.register_handler(MSG_TOP_AGENTS_LIST, _make_top_agents_list_handler(registry))
    conn_registry.register_handler(MSG_EDIT_CONTROL_SET, _handle_edit_control)
    conn_registry.register_handler(MSG_COMMAND_CONTROL_SET, _handle_command_control)
    conn_registry.register_handler(MSG_THINKING_LEVEL_SET, _handle_thinking_level)
    conn_registry.register_handler(MSG_SAMPLING_SET, _handle_sampling_set)
    conn_registry.register_handler(MSG_LLM_SELECTION_CAPTURE, _handle_llm_selection_capture)
    conn_registry.register_handler(MSG_WORKSPACE_FOLDERS, _handle_workspace_folders)
    conn_registry.register_handler(MSG_PROJECT_CREATE, _handle_project_create)
    conn_registry.register_handler(MSG_STOP, _make_stop_handler(jobs))
    conn_registry.register_handler(MSG_COMPACT_NOW, _handle_compact)
    conn_registry.register_handler(MSG_CHECKPOINT_ROLLBACK, _handle_checkpoint_rollback)
    conn_registry.register_handler(MSG_CHECKPOINT_ROLL_FORWARD, _handle_checkpoint_roll_forward)
    conn_registry.register_handler(MSG_CHECKPOINT_UNDO, _handle_checkpoint_undo)
    conn_registry.register_handler(MSG_CHECKPOINT_REDO, _handle_checkpoint_redo)
    conn_registry.register_handler(MSG_CHECKPOINT_LIST, _handle_checkpoint_list)
    conn_registry.register_handler(MSG_CONFIG_RELOAD, _make_config_reload_handler(config))
    conn_registry.register_handler(MSG_LLAMACPP_INSTALL, _handle_llamacpp_install)
    conn_registry.register_handler(MSG_LLAMACPP_UPDATE, _make_llamacpp_update_handler(jobs))
    conn_registry.register_handler(MSG_LLAMACPP_UNINSTALL, _make_llamacpp_uninstall_handler(jobs))
    conn_registry.register_handler(MSG_LLAMACPP_VERSION_INFO, _handle_llamacpp_version_info)
    conn_registry.register_handler(MSG_DS4_STATUS, _handle_ds4_status)
    conn_registry.register_handler(MSG_DS4_INSTALL, _handle_ds4_install)
    conn_registry.register_handler(MSG_DS4_UNINSTALL, _handle_ds4_uninstall)
    conn_registry.register_handler(MSG_LOCAL_LLM_INSTALL, _handle_local_llm_install)
    conn_registry.register_handler(MSG_LOCAL_LLM_RESUME, _handle_local_llm_resume)
    conn_registry.register_handler(MSG_LOCAL_LLM_PAUSE, _handle_local_llm_pause)
    conn_registry.register_handler(MSG_LOCAL_LLM_UPDATE, _handle_local_llm_update)
    conn_registry.register_handler(MSG_LOCAL_LLM_CHECK_UPDATES, _handle_local_llm_check_updates)
    conn_registry.register_handler(MSG_LOCAL_LLM_REGISTRY_GET, _handle_local_llm_registry_get)
    conn_registry.register_handler(MSG_LOCAL_LLM_HF_SEARCH, _handle_local_llm_hf_search)
    conn_registry.register_handler(MSG_OPENROUTER_MODELS_REFRESH, _handle_openrouter_models_refresh)
    conn_registry.register_handler(MSG_BEDROCK_MODELS_REFRESH, _handle_bedrock_models_refresh)
    conn_registry.register_handler(
        MSG_CLOUD_MODELS_REFRESH, _make_cloud_models_refresh_handler(config)
    )
    conn_registry.register_handler(MSG_BEDROCK_PROFILES_LIST, _handle_bedrock_profiles_list)
    conn_registry.register_handler(MSG_BEDROCK_TOKEN_GENERATE, _handle_bedrock_token_generate)
    conn_registry.register_handler(MSG_LOCAL_LLM_UNINSTALL, _handle_local_llm_uninstall)
    conn_registry.register_handler(MSG_LOCAL_LLM_REMOVE, _handle_local_llm_remove)
    conn_registry.register_handler(MSG_LOCAL_LLM_ADD_FILE, _handle_local_llm_add_file)
    conn_registry.register_handler(MSG_LOCAL_LLM_ADD_SERVER_URL, _handle_local_llm_add_server_url)
    conn_registry.register_handler(MSG_LOCAL_LLM_ADD_PROFILE, _handle_local_llm_add_profile)
    conn_registry.register_handler(MSG_LOCAL_LLM_UPDATE_PROFILE, _handle_local_llm_update_profile)
    conn_registry.register_handler(MSG_LOCAL_LLM_REMOVE_PROFILE, _handle_local_llm_remove_profile)
    conn_registry.register_handler(
        MSG_LOCAL_LLM_SET_ACTIVE_PROFILE, _handle_local_llm_set_active_profile
    )
    conn_registry.register_handler(MSG_LOCAL_LLM_SET_KNOBS, _handle_local_llm_set_knobs)
    conn_registry.register_handler(MSG_LLAMA_SERVER_OVERRIDE_SET, _handle_llama_server_override_set)
    conn_registry.register_handler(
        MSG_LLAMA_SERVER_OVERRIDE_REMOVE, _handle_llama_server_override_remove
    )
    conn_registry.register_handler(MSG_LLAMA_START, _make_llama_start_handler(config, gateway))
    conn_registry.register_handler(MSG_LLAMA_STOP, _make_llama_stop_handler(gateway))
    conn_registry.register_handler(
        MSG_SERVER_SHUTDOWN, _make_server_shutdown_handler(conn_registry)
    )

    app = web.Application()
    app[CONNECTION_REGISTRY_KEY] = conn_registry
    app[_MANAGER_KEY] = manager
    app[_HARBOR_JOBS_KEY] = jobs
    app[_CONFINEMENT_KEY] = (
        ConfinementLifetime(confinement, manager.refresh_screening)
        if confinement is not None
        else None
    )
    app.router.add_get("/ws", _ws_endpoint)
    # Before the other start-up steps, some of which wait for a download.
    app.on_startup.append(_start_confinement)
    if sandbox_root is None:
        app.on_startup.append(_recover_harbor_jobs)
    app.on_startup.append(
        _start_background_headless if sandbox_root is not None else _start_background
    )
    # Sockets first: until every window's socket is closed, aiohttp's cleanup
    # waits on its handler (ConnectionRegistry.close_connections says why).
    app.on_shutdown.append(_close_connections)
    app.on_shutdown.append(_stop_background)

    _log.info("Kōdo server %s — home=%s port=%d", _SERVER_VERSION, layout.kodo_dir, config.port)
    return app


def _cloud_concurrency(config: Config) -> int:
    raw = config.reload_settings().get("cloud_concurrency", 2)
    try:
        return max(1, int(str(raw)))
    except (TypeError, ValueError):
        return 2
