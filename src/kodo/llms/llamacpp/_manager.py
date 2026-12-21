"""On-demand llama-server lifecycle manager, plus the shared LocalModelManager accessor.

Also the one layer that sees both the model registry and the registry-free
:class:`~kodo.llms.local.LocalModelManager`, so it owns everything that needs
both: the startup purge of models kodo no longer knows, and a family's
standalone MTP heads — downloaded beside a quant (:func:`download_mtp_sidecars`),
deleted once no quant of the family is left (:func:`prune_mtp_sidecars`), and
handed to llama-server at launch (:func:`resolve_llama_launch`).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from kodo.llms import (
    ENGINE_DS4,
    MTP_DRAFT_MODEL_FLAG,
    REASONING_BUDGET_MESSAGE,
    LaunchChoice,
    LocalLLMEntry,
    get_llama_server_override_path,
    get_mtp_sidecars,
    get_selected_mtp_sidecar,
    local_thinking_family,
    mtp_sidecar_model_id,
    prune_unknown_model_state,
    resolve_effective_llama_config,
    resolve_effective_llama_env,
    resolve_profile_id,
    stale_mtp_sidecar_model_ids,
)
from kodo.llms.ds4 import DS4_MAIN_BUILD, ds4_build_for, find_ds4_install
from kodo.llms.local import LocalModelError, LocalModelManager

from ._installer import LlamaInstall, find_installed
from ._llama_server import LlamaServer, LlamaServerConfig, build_llama_command

__all__ = [
    "LlamaLaunch",
    "download_mtp_sidecars",
    "ensure_llama_running",
    "find_installed_model_path",
    "get_local_model_manager",
    "missing_mtp_sidecars",
    "plan_llama_command",
    "prune_mtp_sidecars",
    "purge_unknown_local_models",
    "resolve_llama_launch",
]

_log = logging.getLogger(__name__)

_manager_cache: dict[Path, LocalModelManager] = {}
_manager_cache_lock = threading.Lock()


def _models_dir(kodo_dir: Path) -> Path:
    """Return the directory where GGUF model files are stored.

    Reads ``llm_models_dir`` from ``kodo_dir/etc/settings.json``; falls back
    to ``kodo_dir/llama.cpp/models``.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        Path: Directory for model files.
    """
    settings_file = kodo_dir / "etc" / "settings.json"
    if settings_file.is_file():
        try:
            parsed = json.loads(settings_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and "llm_models_dir" in parsed:
                return Path(str(parsed["llm_models_dir"]))
        except Exception:
            pass
    return kodo_dir / "llama.cpp" / "models"


def get_local_model_manager(kodo_dir: Path) -> LocalModelManager:
    """Return the process-wide :class:`LocalModelManager` for *kodo_dir*'s model directory.

    :class:`LocalModelManager` itself is a plain, freely-instantiable class
    (not a singleton) — this cache exists purely so that a
    :meth:`LocalModelManager.pause_download` call (a future WS handler) can
    reach the same in-memory cancellation event as the
    :meth:`LocalModelManager.download_model` call it's meant to interrupt,
    which requires reusing the same instance across separate WS request
    handlers within this one server process.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        LocalModelManager: The shared manager instance for this directory.
    """
    root = _models_dir(kodo_dir)
    with _manager_cache_lock:
        manager = _manager_cache.get(root)
        if manager is None:
            manager = LocalModelManager(root)
            _manager_cache[root] = manager
        return manager


def purge_unknown_local_models(kodo_dir: Path, *, keep: Iterable[str] = ()) -> tuple[str, ...]:
    """Delete every downloaded model, and every stored setting, kodo no longer knows.

    The glue between the two halves of the problem a renamed or retired
    catalog entry leaves behind: its stored knob selections and profiles (the
    registry's side, :func:`kodo.llms.prune_unknown_model_state`) and its
    downloaded GGUF plus ``manager-state.json`` record (this manager's side,
    which has no notion of a registry at all and would otherwise keep those
    files forever, unreachable from any UI — tens of GB per model).

    Meant to be called exactly once per server start, off the event loop: a
    purge deletes whole model directories, so it blocks for as long as the
    filesystem takes. Blocks nothing else — everything it deletes is by
    definition unreachable from the current catalog.

    Then drops every MTP head download nothing needs any more
    (:func:`prune_mtp_sidecars`) — including the heads of a family whose last
    quant this purge just deleted. Head ids are part of the return value.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        keep (Iterable[str]): Model ids to leave alone even when unknown —
            the model of an already-running llama-server, whose file is open
            (deleting it mid-flight fails outright on Windows). A kept model
            is simply purged by the next start that finds it idle.

    Returns:
        tuple[str, ...]: The model ids purged, then the MTP head ids, each
        sorted. Empty when there was nothing stale to remove.
    """
    manager = get_local_model_manager(kodo_dir)
    installed = {record.model_id for record in manager.list_models()}
    spared = set(keep)
    unknown = [
        name for name in prune_unknown_model_state(kodo_dir, installed) if name not in spared
    ]
    for name in unknown:
        if name in installed:
            manager.uninstall(name)
    if unknown:
        _log.info("Purged local models kodo no longer knows: %s", ", ".join(unknown))
    return tuple(unknown) + prune_mtp_sidecars(kodo_dir)


def prune_mtp_sidecars(kodo_dir: Path) -> tuple[str, ...]:
    """Delete every downloaded MTP head that no quant of its family needs any more.

    A family's heads are shared by all of its quants, so uninstalling one quant
    keeps them as long as another quant of the family still has a download
    record (finished or not); uninstalling the last one deletes them. A head
    the family's ``mtp_sidecars.json`` no longer lists goes too. The judgment
    is :func:`kodo.llms.stale_mtp_sidecar_model_ids` — which stands down while
    a user catalog file is broken, like the startup purge.

    Blocking (``rmtree``); call it off the event loop.

    Args:
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        tuple[str, ...]: The head download-record ids deleted, sorted.
    """
    manager = get_local_model_manager(kodo_dir)
    stale = stale_mtp_sidecar_model_ids(kodo_dir, [r.model_id for r in manager.list_models()])
    for model_id in stale:
        manager.uninstall(model_id)
    if stale:
        _log.info("Deleted MTP heads no installed model needs: %s", ", ".join(stale))
    return stale


def missing_mtp_sidecars(entry: LocalLLMEntry, kodo_dir: Path) -> tuple[str, ...]:
    """The ids of *entry*'s family heads that are not fully downloaded yet.

    Args:
        entry (LocalLLMEntry): Any entry of the family.
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        tuple[str, ...]: Head ids (``mtp_sidecars.json`` keys), most precise
        first. Empty when the family has no heads or all are downloaded, and
        for a DwarfStar entry, which never drafts with a head.
    """
    if entry.engine == ENGINE_DS4:
        return ()
    manager = get_local_model_manager(kodo_dir)
    return tuple(
        sidecar.id
        for sidecar in get_mtp_sidecars(kodo_dir, entry.base_llm)
        if manager.get_model_path(mtp_sidecar_model_id(entry.base_llm, sidecar.id)) is None
    )


async def download_mtp_sidecars(
    entry: LocalLLMEntry, kodo_dir: Path, *, token: str | None = None
) -> None:
    """Download every MTP head *entry*'s family offers that is not already downloaded.

    Called after a quant of the family finishes downloading: the heads are
    shared by every quant, so they are fetched once, into records of their
    own (:func:`kodo.llms.mtp_sidecar_model_id`), and a quant's own download
    never waits for them. Continues an interrupted head download where it
    stopped. Every head is attempted even when an earlier one fails.

    Args:
        entry (LocalLLMEntry): A downloaded entry. A family without heads is
            a no-op.
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        token (str | None): HF access token, for gated/private repos.

    Raises:
        LocalModelError: Naming every head that failed, after all were tried.
    """
    if entry.engine == ENGINE_DS4:
        return
    manager = get_local_model_manager(kodo_dir)
    failures: list[str] = []
    for sidecar in get_mtp_sidecars(kodo_dir, entry.base_llm):
        model_id = mtp_sidecar_model_id(entry.base_llm, sidecar.id)
        if manager.get_model_path(model_id) is not None:
            continue
        try:
            await manager.download_model(model_id, sidecar.repo_id, sidecar.filename, token=token)
        except LocalModelError as exc:
            _log.warning("Download of MTP head %r failed: %s", model_id, exc)
            failures.append(f"{entry.base_llm} {sidecar.quant_type} MTP head: {exc}")
    if failures:
        raise LocalModelError("; ".join(failures))


def _launch_config(
    entry: LocalLLMEntry, kodo_dir: Path, choice: LaunchChoice | None
) -> tuple[LlamaServerConfig, LlamaLaunch]:
    """The server config and resolved launch for *entry* under *choice*.

    Raises:
        RuntimeError: *entry* is a ``custom_server_url``, llama.cpp is not
            installed, or the model is not present.
    """
    if entry.kind == "custom_server_url":
        raise RuntimeError(
            "custom_server_url entries are not managed by kodo — connect to entry.url directly"
        )
    launch = resolve_llama_launch(entry, kodo_dir, choice)
    if entry.kind == "custom_file":
        model_path: Path | None = Path(entry.path)
        if model_path is None or not model_path.is_file():
            raise RuntimeError(f"Model file not found: {entry.path!r}")
    else:
        model_path = get_local_model_manager(kodo_dir).get_model_path(entry.name)
        if model_path is None:
            raise RuntimeError(f"Model {entry.name!r} is not installed")
    cfg = LlamaServerConfig(
        executable=launch.executable,
        model_path=model_path,
        kodo_dir=kodo_dir,
        model_name=entry.name,
        engine=entry.engine,
    )
    return cfg, launch


def plan_llama_command(
    entry: LocalLLMEntry, kodo_dir: Path, choice: LaunchChoice | None = None
) -> tuple[str, ...]:
    """The exact llama-server argv kodo would launch for *entry* under *choice*.

    What a session binds to (doc/SESSION_LLM_BINDING.md D2) and what the
    gateway's :class:`~kodo.llms.LlamaLease` compares between sessions. Built
    by the same :func:`~._llama_server.build_llama_command` that
    :meth:`LlamaServer.start` uses, so a planned command equals the running
    server's :attr:`LlamaServer.command` exactly when reusing it is correct.

    Args:
        entry (LocalLLMEntry): A kodo-launched local entry.
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        choice (LaunchChoice | None): The session's own profile and knobs;
            ``None`` uses the registry's stored choice.

    Returns:
        tuple[str, ...]: The argv, executable first.

    Raises:
        RuntimeError: *entry* is a ``custom_server_url``, llama.cpp is not
            installed, or the model is not present.
    """
    cfg, launch = _launch_config(entry, kodo_dir, choice)
    return tuple(build_llama_command(cfg, launch.llama_args, launch.env))


async def ensure_llama_running(
    entry: LocalLLMEntry, kodo_dir: Path, choice: LaunchChoice | None = None
) -> LlamaServer:
    """Make the managed llama-server run *entry* under *choice*, reusing it when it already does.

    The running server is reused only when its recorded command line
    (:attr:`LlamaServer.command`) equals the one planned for *entry* and
    *choice* (:func:`plan_llama_command`); any difference — another model,
    another profile, another knob value, a llama.cpp update, a new MTP head —
    stops it and starts a fresh one (doc/SESSION_LLM_BINDING.md D2). An
    adopted server whose runtime file predates the recorded command line
    never matches, so it is restarted once.

    Callers coordinate *when* this may swap the model: every session request
    reaches it under the gateway's :class:`~kodo.llms.LlamaLease`, which keeps
    a different command line out while another session's turn is running.

    Resolves *entry*'s effective ``llama_args`` fresh on every call via
    :func:`kodo.llms.resolve_effective_llama_config` (the chosen user-defined
    profile's args, or the Default profile's base args plus the chosen knob
    selection — see doc/LLM_REGISTRY.md §4.6). If a llama-server binary
    override is configured (see :func:`kodo.llms.set_llama_server_override_path`),
    it is used as the executable in place of the bundled llama.cpp build.

    Passes the effective profile id to :class:`LlamaServer` purely for crash
    messaging: if the process exits before becoming ready while a user-defined
    profile is selected, :class:`LlamaServer` suggests switching back to the
    Default profile, since hand-written launch args are the most likely cause.

    Args:
        entry (LocalLLMEntry): The local registry entry to serve — either a
            ``hardcoded_hf``/``custom_hf`` entry (resolved via the download
            index) or a ``custom_file`` entry (its own ``path``, not indexed).
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        choice (LaunchChoice | None): The profile and knobs to launch with — a
            bound session's own; ``None`` (default) uses the registry's
            stored choice (the sidebar's).

    Returns:
        LlamaServer: The running server instance.

    Raises:
        RuntimeError: If *entry* is a ``custom_server_url``, llama.cpp is not
            installed, the model is not downloaded/present, or the server
            fails to start.
    """
    cfg, launch = _launch_config(entry, kodo_dir, choice)
    planned = tuple(build_llama_command(cfg, launch.llama_args, launch.env))

    server = LlamaServer.get_active_llama_server()
    if server is not None and server.is_running:
        if server.command == planned:
            return server
        _log.info(
            "llama-server runs %r with another command line than %r needs — restarting",
            server.model_name,
            entry.name,
        )
        await server.stop()

    server = LlamaServer(cfg, launch.llama_args, profile_id=launch.profile_id, env=launch.env)
    await server.start()
    return server


@dataclass(frozen=True)
class LlamaLaunch:
    """Everything needed to launch llama-server for one entry, except the GGUF path.

    Attributes:
        executable: The llama-server binary — the user's override when one
            is set (:func:`kodo.llms.get_llama_server_override_path`), else
            the installed llama.cpp build's.
        llama_args: The complete resolved launch flags for the entry's active
            profile, including any flag the engine forces regardless of it.
        profile_id: The active user-defined profile's id, ``""`` for Default.
        env: Environment variables the selected knob options set for the
            server process (:func:`kodo.llms.resolve_effective_llama_env`);
            empty for almost every launch.
    """

    executable: Path
    llama_args: dict[str, str]
    profile_id: str
    env: dict[str, str] = field(default_factory=dict)


def resolve_llama_launch(
    entry: LocalLLMEntry, kodo_dir: Path, choice: LaunchChoice | None = None
) -> LlamaLaunch:
    """Resolve how llama-server must be launched for *entry*.

    The single source of launch configuration for both the kodo server's own
    managed llama-server (:func:`ensure_llama_running`) and the standalone
    ``kodo-llama-server`` — so a model launched by either gets identical flags.
    The GGUF path is deliberately not resolved here: the two callers look it
    up differently (the standalone one must not construct a
    :class:`~kodo.llms.local.LocalModelManager`, see
    :func:`find_installed_model_path`).

    Args:
        entry (LocalLLMEntry): The local registry entry to launch.
        kodo_dir (Path): User-level ``~/.kodo`` directory.
        choice (LaunchChoice | None): The profile and knobs to launch with;
            ``None`` (default) uses the registry's stored choice.

    Returns:
        LlamaLaunch: Executable, resolved flags and effective profile id.

    Raises:
        RuntimeError: If llama.cpp (or, for a DwarfStar entry, DwarfStar) is
            not installed.
    """
    if entry.engine == ENGINE_DS4:
        return _resolve_ds4_launch(entry, kodo_dir, choice)
    install = find_installed(kodo_dir)
    if install is None:
        raise RuntimeError("llama.cpp is not installed")

    override = get_llama_server_override_path(kodo_dir)
    executable = Path(override) if override else install.executable

    # The active profile — user-defined, or the knob-driven Default one —
    # supplies the complete llama_args; see resolve_effective_llama_config.
    llama_args, _ = resolve_effective_llama_config(kodo_dir, entry, choice)
    profile_id = resolve_profile_id(kodo_dir, entry, choice)
    _resolve_mtp_head(entry, kodo_dir, llama_args, choice, install=None if override else install)
    if local_thinking_family(entry.base_llm) == "qwen_reasoning_budget":
        # Forced (plain assignment), not defaulted: -1 is mandatory here, not
        # just the default — it's what makes the per-request
        # `thinking_budget_tokens` override in _llama.py take effect at all,
        # and any other explicit CLI value would lock it out. A profile must
        # never be able to override or lock this out — add_profile/
        # update_profile already strip RESERVED_LLAMA_ARGS before a profile is
        # even saved; this is the second, load-bearing line of defense for
        # anything saved before that existed, and for the Default profile,
        # whose knobs never write these flags in the first place.
        llama_args["--reasoning-budget"] = "-1"
        llama_args["--reasoning-budget-message"] = REASONING_BUDGET_MESSAGE
    return LlamaLaunch(
        executable=executable,
        llama_args=llama_args,
        profile_id=profile_id,
        env=resolve_effective_llama_env(kodo_dir, entry, choice),
    )


def _resolve_ds4_launch(
    entry: LocalLLMEntry, kodo_dir: Path, choice: LaunchChoice | None
) -> LlamaLaunch:
    """:func:`resolve_llama_launch` for a DwarfStar entry (doc/DS4_BACKEND.md §6).

    ``ds4-server`` from the DwarfStar build the entry's model needs (the main
    build unless its spec names another, D33) with the entry's resolved ds4
    flags plus ``--chdir`` at that build's source tree, where it compiles its
    Metal kernels. No llama.cpp binary override, MTP head or reasoning budget
    applies; built-in MTP is the ``ds4-mtp`` knob's own flags.

    Raises:
        RuntimeError: If the entry's DwarfStar build is not installed, or is
            installed at another commit than kodo's pin for it (the model's
            layout was verified against the pin). The message names the fix.
    """
    build = ds4_build_for(entry.repo_id, entry.filename)
    install = find_ds4_install(kodo_dir, build)
    where = "Kōdo Settings → Local Inference → DwarfStar"
    if build == DS4_MAIN_BUILD:
        if install is None:
            raise RuntimeError(f"DwarfStar is not installed — install it in {where}")
        if install.commit != build.commit:
            raise RuntimeError(
                f"DwarfStar {install.commit[:12]} is installed but kodo needs "
                f"{build.short_commit} — update it in {where}"
            )
    else:
        if install is None:
            raise RuntimeError(
                f"{entry.name} needs DwarfStar's {build.branch} build ({build.short_commit}), "
                f"which is not installed — install it in {where}"
            )
        if install.commit != build.commit:
            raise RuntimeError(
                f"DwarfStar's {build.branch} build {install.commit[:12]} is installed but "
                f"{entry.name} needs {build.short_commit} — update it in {where}"
            )
    llama_args, _ = resolve_effective_llama_config(kodo_dir, entry, choice)
    llama_args["--chdir"] = str(install.source_dir)
    return LlamaLaunch(
        executable=install.executable,
        llama_args=llama_args,
        profile_id=resolve_profile_id(kodo_dir, entry, choice),
        env=resolve_effective_llama_env(kodo_dir, entry, choice),
    )


def _resolve_mtp_head(
    entry: LocalLLMEntry,
    kodo_dir: Path,
    llama_args: dict[str, str],
    choice: LaunchChoice | None,
    *,
    install: LlamaInstall | None,
) -> None:
    """Point *llama_args*' MTP head flag at the downloaded head, or drop MTP.

    The head picker's options carry the head's bare file name (where it was
    downloaded is not the catalog's business); this swaps in the absolute
    path. When the selected head is not downloaded, or the llama.cpp build is
    older than the head needs, the model launches without speculative
    decoding instead of failing to start — loudly in the log. Read-only (the
    path comes from :meth:`~kodo.llms.local.LocalModelManager.peek_model_path`),
    so it is safe from ``kodo-llama-server`` next to a running kodo server.

    Args:
        entry: The entry being launched.
        kodo_dir: User-level ``~/.kodo`` directory.
        llama_args: The resolved launch args, edited in place.
        choice: The profile and knobs being launched; ``None`` = the registry's.
        install: The llama.cpp build about to run, or ``None`` when that is
            unknown (a user's binary override) — then no version check.
    """
    sidecar = get_selected_mtp_sidecar(kodo_dir, entry, choice)
    if sidecar is None:
        return
    model_id = mtp_sidecar_model_id(entry.base_llm, sidecar.id)
    path = LocalModelManager.peek_model_path(_models_dir(kodo_dir), model_id)
    if path is None:
        problem = "is not downloaded (yet)"
    elif install is not None and install.build < sidecar.llamacpp_version:
        problem = f"needs llama.cpp b{sidecar.llamacpp_version}, but b{install.build} is installed"
    else:
        llama_args[MTP_DRAFT_MODEL_FLAG] = str(path)
        return
    _log.warning(
        "MTP head %r for %r %s — launching without speculative decoding",
        sidecar.id,
        entry.name,
        problem,
    )
    llama_args.pop(MTP_DRAFT_MODEL_FLAG, None)
    llama_args.pop("--spec-type", None)


def find_installed_model_path(entry: LocalLLMEntry, kodo_dir: Path) -> Path | None:
    """The GGUF to launch for *entry*, looked up without writing any state.

    ``custom_file`` entries point at their own file; downloaded entries are
    read from the models directory's ``manager-state.json`` via
    :meth:`kodo.llms.local.LocalModelManager.peek_model_path`, which — unlike
    :func:`get_local_model_manager` — never rewrites an in-flight download's
    status, so it is safe to call from a process that does not own the
    downloads (``kodo-llama-server`` running next to a kodo server).

    Args:
        entry (LocalLLMEntry): The local registry entry.
        kodo_dir (Path): User-level ``~/.kodo`` directory.

    Returns:
        Path | None: The model file, or ``None`` if it is not present.
    """
    if entry.kind == "custom_file":
        path = Path(entry.path)
        return path if path.is_file() else None
    return LocalModelManager.peek_model_path(_models_dir(kodo_dir), entry.name)
