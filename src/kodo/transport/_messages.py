"""Typed message-type constants for the Kōdo wire protocol.

The constants in this module are the stable ``payload["type"]`` strings used
by both sides of the WebSocket. They are grouped by frame role so the dispatch
layer can pre-filter by direction. The authoritative catalogue is documented
in [doc/WS_PROTOCOL.md](../../doc/WS_PROTOCOL.md).

Three role-based prefixes:

- ``MSG_*`` — client→server request payload types (§7 of WS_PROTOCOL.md).
- ``SREQ_*`` — server→client request payload types, i.e. user prompts (§6).
- ``EVT_*`` — server→client event payload types (§5).

Response payload type strings are not exported here; they are tied 1:1 to the
originating request via ``correlation_id`` and never participate in dispatch.

A trailing ``DEPRECATED — legacy`` section retains constants used by code that
has not yet migrated to the WS_PROTOCOL.md catalogue. Removal will happen as
the handler wiring is updated.

Every constant below is commented with: what role it plays in the workflow,
when it fires, and its side effects on both client (kodo-vsix) and server
(kodo). Comments were verified against the actual handler/emitter code, not
just the docs — where the two disagreed, the doc has been corrected.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Client → Server request payload types  (WS_PROTOCOL.md §7)
# ---------------------------------------------------------------------------

# Client → Server. First frame on every connection, both connection roles.
# Session role (default, no payload.role): binds a new session (empty
# session_id) or resumes an existing one. Server side effects: binds the
# connection, replies hello.ack (session_id, current_project, a full `state`
# snapshot, llama/model status, detected_vram_gb, detected_ram_gb), then
# pushes EVT_STATE, EVT_SESSION_NAME, session.history (if the resumed
# session has prior turns), and finally replays any backlog buffered while
# this session was disconnected — strictly after session.history, so a
# reconnect can't see a live frame before scrollback.
# Control role (payload.role == "control", the sidebar's session-less
# connection): no session is created; the ack carries only the llama/model
# snapshot (incl. detected_vram_gb, detected_ram_gb), and the client uses it
# to reconcile this window's remembered-open sessions once it lands.
MSG_HELLO = "hello"

# Client → Server. The user's submitted prompt text (payload: {text}), with any
# attachment control line still attached. Server strips the attachment marker,
# persists the clean prompt, enqueues it on the session's worker, and replies
# prompt.accepted immediately; the worker later dequeues it, freezes the two
# frozen mode toggles for this turn, runs the session titler on the session's
# first prompt, and routes it to whichever top-level agent ``top_agent`` names.
# An empty prompt is rejected with an EVT_ERROR (code "empty_prompt"). Client
# renders the text as an optimistic user_message bubble immediately and clears
# the input box and any staged attachment chips.
MSG_PROMPT_SUBMIT = "prompt.submit"

# Client → Server. Cancels the in-flight turn (FR-LLM-07). Server cancels the
# worker task — aborting any in-flight LLM stream — folds whatever text/
# thinking/tool_use had streamed so far into a persisted (possibly partial)
# assistant message, and transitions state.phase to "stopped", the one
# unambiguous signal (unlike a normal turn ending on awaiting_user/done/error)
# that a Stop, specifically, happened. Client reacts to the following EVT_STATE
# phase=="stopped" by silencing every "waiting" indicator (thinking/toolgen/
# awaiting-LLM/run_command progress) and dropping an "Interrupted by user"
# callout into the feed.
MSG_STOP = "stop"

# Client → Server. List all persisted sessions for the picker. Server replies
# with ``{sessions: [{id, name, project_root, taken, workspace}]}``.
# ``workspace`` is ``{physical_root, folders: {name: path}, code_workspace_file}``
# (mirroring ``workspace.folders``'s own payload shape) or ``null`` if the
# session never had a workspace pushed to it (e.g. a Problem-Solving session
# that was never connected to a VS Code window with folders open). VSIX uses
# ``taken`` to gate cross-window opens, and ``workspace`` to reopen the
# session's remembered workspace into the current window (replacing its
# folder set) before resuming a session picked via `pickSession()` — see
# WS_PROTOCOL.md's session-resume section; ``project_root`` alone no longer
# gates openability now that ``workspace`` covers the general case. Also used
# to reconcile a window's remembered-open sessions after a reload the panel
# serializer couldn't restore (see kodo-vsix extension.ts).
MSG_SESSION_LIST = "session.list"

# Client → Server. Release the session named by ``payload.session_id`` from
# this window's ownership immediately (graceful window close), so another
# window can open it. Sent from a session tab's dispose handler, but skipped on
# window reload/deactivate (the disconnect grace lets this window reclaim it)
# and skipped when the session is mid-delete (already gone).
MSG_SESSION_RELEASE = "session.release"

# Client → Server. Permanently delete the session named by ``payload.session_id``:
# stop its engine and physically remove its directory under ``sessions/`` (the
# project it worked on is untouched). On success the server closes the socket
# (the client reads the closure as confirmation and disposes the tab); on
# failure it replies ``{type: "session.delete.error", message}`` and leaves the
# socket open (client hides its "Deleting…" progress notification and shows the
# error). Client clears the webview feed (``session_cleared``) right after
# sending this, ahead of the server's reply.  Requires that this *connection*
# is the one bound to that session's live engine (``req.session`` resolves it)
# — sent only from a session tab's own socket. For deleting an arbitrary
# session by id from a session-management UI (e.g. the Kōdo Settings panel's
# "Sessions" list, which isn't bound to any one session), use
# ``MSG_SESSION_DELETE_BY_ID`` instead.
MSG_SESSION_DELETE = "session.delete"

# Client → Server. Permanently delete the session named by ``payload.session_id``,
# same effect as ``MSG_SESSION_DELETE`` (stop its engine, remove its directory),
# but ack-based over *any* connection (typically the control connection) rather
# than requiring that connection to own the session's live engine, and without
# closing the socket on success — mirrors ``MSG_SESSION_RELEASE``'s "any
# connection, ack, no session ownership required" shape. Replies
# ``{type: "session.delete_by_id.ack", session_id}`` on success or
# ``{type: "session.delete_by_id.error", message}`` on failure. Sent from
# kodo-vsix's Kōdo Settings panel "Sessions" list (doc/SECURITY_RULES_PLAN.md
# §Phase 3 item 2's session-scope follow-up) so a session can be deleted from
# the list without first opening its tab.
MSG_SESSION_DELETE_BY_ID = "session.delete_by_id"

# Client → Server. Fetch the persisted CheckpointState ({current_index,
# entries: [...]}) for ``payload.root`` — the same per-root shadow-mirror state
# the client already gets pushed via EVT_CHECKPOINT_STATE after every mutation,
# and embedded per-call in each tool_call's ``checkpoint`` field. Implemented
# server-side (``WorkflowEngine.handle_checkpoint_list``, replies
# ``checkpoint.list.done``), but the current VSIX client never sends it — there
# is no dedicated checkpoint-browsing UI yet, so this is effectively unused
# today (WS_PROTOCOL.md previously — incorrectly — listed it as unimplemented;
# see the doc fix alongside this comment).
MSG_CHECKPOINT_LIST = "checkpoint.list"

# Client → Server. Stateful checkpoint actions on one mirror commit, triggered
# from a tool-call card. All four carry ``{root, sha}`` plus an optional
# ``resolution`` (``"stash"|"discard"``, supplied only on retry after a
# ``*.needs_confirmation`` reply caused by a dirty work tree — see below).
# ``undo``/``redo`` are a per-entry toggle: surgically revert/reapply only the
# files that commit changed, each as a new forward commit, flipping that
# entry's persisted ``undone`` flag. ``rollback``/``roll_forward`` are the same
# underlying operation in both directions: move the mirror's branch ref
# directly to ``sha``, preserving whatever tip it orphans under a
# ``rollback_<ts>`` branch (never a detached HEAD) — see
# ``kodo.mirror.ShadowMirror.rollback``. The server replies either
# ``checkpoint.<verb>.done`` with the updated CheckpointState, or
# ``checkpoint.<verb>.needs_confirmation`` (no ``resolution`` given and the
# tree is dirty — i.e. has edits Kodo didn't make); the client resubmits with a
# chosen ``resolution`` to proceed (a native "Stash & Continue"/"Discard &
# Continue" modal). The server also pushes ``EVT_CHECKPOINT_STATE`` after any
# successful mutation so every checkpoint button in the transcript can refresh,
# not just the one acted on.
MSG_CHECKPOINT_ROLLBACK = "checkpoint.rollback"
MSG_CHECKPOINT_ROLL_FORWARD = "checkpoint.roll_forward"
MSG_CHECKPOINT_UNDO = "checkpoint.undo"
MSG_CHECKPOINT_REDO = "checkpoint.redo"

# Client → Server. Toggles Autonomous/Interactive mode (``{autonomous: bool}``).
# One of the two *frozen* toggles (paired with ``agent.set``): applies to
# the *next* prompt only — an in-flight turn keeps the ``effective_autonomous``
# it was frozen with at dequeue. Server updates session state, replies
# ``mode.accepted``, and follows with an updated EVT_STATE.
MSG_MODE_SET = "mode.set"

# Client → Server. Selects the top-level agent for the next prompt. Payload:
# ``{name: "guide"}`` — a name from ``top_agents.list.ack``'s ``agents``
# catalog, ``""`` to let the server resolve its own default (a brand-new
# session's first call, since the catalog is no longer pushed unsolicited —
# see ``MSG_TOP_AGENTS_LIST``), or a legacy workflow-mode value
# (``"guided"``/``"problem_solving"``) left in a session persisted before the
# rename; anything else unrecognized falls back the same way. The other frozen
# toggle — same next-prompt-only semantics as ``mode.set``. Server replies
# ``agent.accepted`` and follows with an updated EVT_STATE, whose ``top_agent``
# echoes the resolved name (so a client that sent an alias, or nothing, sees
# what it actually got).
#
# Replaced ``workflow.set {mode}``, which named a fixed set of three modes; the
# accepted values are now whatever top-level agents the registry has loaded.
MSG_AGENT_SET = "agent.set"

# Client → Server. Session connection. Start a **brand-new** session on a
# non-interactive top-level agent (``interactive: false`` in its config — e.g.
# ``kodo_model_importer``) with its one prompt, in one step: the server selects
# the agent, switches autonomous mode on and queues the prompt as
# ``prompt.submit`` would. Payload ``{name, prompt}``. Replies
# ``agent.run.accepted`` after an EVT_STATE whose ``interactive`` is ``false``;
# refused with an ``error`` of code ``agent_run_refused`` (and nothing changed)
# when the agent is unknown or interactive, or the session already has a
# conversation or a queued prompt. From then on the session is locked:
# ``prompt.submit``, ``agent.set`` and ``mode.set`` reply ``error`` code
# ``session_locked`` — including after a reload or resume, since ``interactive``
# is derived from the stored ``top_agent``. ``agent.set`` naming a
# non-interactive agent is refused with code ``agent_run_only``: ``agent.run``
# is the only way onto one. doc/WS_PROTOCOL.md §7.4h.
MSG_AGENT_RUN = "agent.run"

# Client → Server. Session connection. Start a **brand-new** session as a
# benchmark session: the server runs ``kodo-harbor run`` for one agent, model
# and suite, shows its progress in this session and locks it to input
# (doc/BENCHMARK_SESSIONS.md §4). Payload ``{agent, model, suite, attempts,
# control, thinking_level}``. Replies ``harbor.run.accepted`` after an
# EVT_STATE whose ``interactive`` is ``false`` and whose ``job`` is set;
# refused with an ``error`` of code ``harbor_run_refused`` (nothing changed)
# when the session already has a conversation, a queued prompt or a job,
# another benchmark is running server-wide, or the model, suite, attempts or
# thinking level fails ``kodo-harbor``'s own checks. Progress arrives as
# EVT_HARBOR_TRIAL, the end as EVT_HARBOR_FINISHED; ``stop`` interrupts the
# run. doc/WS_PROTOCOL.md §7.4j.
MSG_HARBOR_RUN = "harbor.run"

# Client → Server. Session connection. Request the current top-level agent
# catalog on demand — the ``{agents, default_agent}`` shape ``hello.ack`` used
# to carry unconditionally before the catalog moved out of it (kodo-vsix's
# Agent picker now fetches it lazily, each time its popup opens, rather than
# once at connect: see doc/WS_PROTOCOL.md §7.4g). No payload. Replies
# ``top_agents.list.ack`` ``{agents: [{name, label, description, rank}, ...],
# default_agent}`` — built by the same ``_top_agents_payload`` hello.ack used
# to spread inline. ``agents`` lists only the **selectable** ones, in picker
# order; a non-selectable agent (``selectable: false`` in its config) is absent
# but still accepted by ``agent.set``. The client is expected to replace its cached catalog with
# this response wholesale, not merge into it, so a since-deleted user agent
# disappears from the picker on the next open.
MSG_TOP_AGENTS_LIST = "top_agents.list"

# Client → Server. Set the Edit Control posture.
# Payload: ``{edit_control: "review_all"|"allow_all"|"smart"}``. Unlike
# mode.set/agent.set this is NEVER frozen: the client owns the value (forcing
# "allow_all" while Autonomous is in effect) and the server mirrors whatever it
# last sent, so the stored value is always exactly what the UI shows. (State
# tracking only — no edit gate is enforced yet; not part of the security layer.)
MSG_EDIT_CONTROL_SET = "edit_control.set"

# Client → Server. Set the Command Control posture — the security layer's mode
# (doc/SECURITY.md). Payload: ``{command_control: "defensive"|"permissive"|"smart"}``.
# Mirrored exactly like edit_control.set (client forces "permissive" under
# Autonomous); the tool dispatcher reads the stored value live per tool call
# and an "ask" verdict fires SREQ_PROMPT_PERMISSION.
MSG_COMMAND_CONTROL_SET = "command_control.set"

# Client → Server. Set the session's thinking-tier level (doc/SESSIONS.md).
# Payload: ``{thinking_level: str}`` — a tier slug valid for the session's
# currently active *local* model's thinking family (the server's
# `thinking_families` payload, doc/LLM_REGISTRY.md §4.5 — kodo-vsix computes
# the next tier client-side and sends it), or ``""`` if the active model has
# none. Unlike edit_control.set/command_control.set the value set is
# model-dependent, so an invalid request is rejected outright (replies
# `{type: "thinking_level.accepted", ok: false}`) rather than coerced to a
# safe default — the client already knows the valid set, so rejection here is
# a safety net, not the normal path. Replies `{type: "thinking_level.
# accepted", ok: true}` and follows with an updated EVT_STATE on success.
MSG_THINKING_LEVEL_SET = "thinking_level.set"

# Client → Server. Replace the session's request-level sampling overrides for
# ONE local registry entry (doc/SAMPLING.md §9). Payload:
# ``{model: str, sampling: {param: value}}`` — *model* is the local entry
# ("quant") name the overrides belong to, and *sampling* is the COMPLETE set
# the modal is showing, not a patch: a parameter the user cleared must be
# absent so it stops being sent to llama-server at all (an omitted field falls
# back to whatever the flavor's CLI args launched the server with, which is
# not the same as sending llama.cpp's built-in default — doc/SAMPLING.md §1).
# An empty ``sampling`` therefore means "back to flavor defaults only".
#
# Keyed by entry rather than held as one flat per-session set so switching
# models and back restores what was configured for each. Unknown, reserved and
# wrong-typed parameters are dropped server-side (``SamplingParams.from_json``)
# rather than rejecting the request, so a client built against a different
# llama.cpp still gets the parameters both sides do understand. Replies
# ``{type: "sampling.accepted", ok: true, sampling: {...}}`` carrying the set
# actually stored — the client should adopt that echo, since it may be a
# subset of what was sent — and follows with an updated EVT_STATE. ``ok:
# false`` only when *model* is blank or not a known local entry.
MSG_SAMPLING_SET = "sampling.set"

# Client → Server. Snapshot the sidebar's current LLM card into this session's
# pending selection — the LLM its next prompt binds to
# (doc/SESSION_LLM_BINDING.md D7). kodo-vsix sends it on the active session's
# connection after every sidebar edit (card, cloud vendor, tier models,
# profile, knobs) while that session is bound. No payload: the server reads
# the same ``settings.json`` + registry the sidebar wrote. An unbound session
# ignores it (it follows the sidebar anyway). Replies ``{type:
# "llm_selection.capture.ack", ok: true, bound: bool}`` and follows with an
# updated EVT_STATE carrying ``llm``.
MSG_LLM_SELECTION_CAPTURE = "llm_selection.capture"

# Client → Server. Push the VS Code workspace folder map (logical name →
# physical path) plus the physical root. Sent on connect and on every
# workspace-folders change; the server rebuilds its WorkspaceLayout
# logical-root map. Payload: ``{physical_root, folders: {name: path},
# code_workspace_file?: str}`` — ``code_workspace_file`` is the absolute path
# of the ``.code-workspace`` file the window was opened from, omitted/``null``
# for a plain folder workspace (kodo-vsix never sends it for VS Code's own
# in-memory ``untitled:`` multi-root workspace either — there is no file on
# disk a future session could reopen). The server persists this whole shape
# to the session's ``transient.json`` (doc/SESSIONS.md), not just the live
# in-memory ``SessionWorkspace`` — see the session-resume section of
# WS_PROTOCOL.md for how kodo-vsix uses it to reopen a session's remembered
# workspace before resuming a *different* session picked via `session.list`.
MSG_WORKSPACE_FOLDERS = "workspace.folders"

# Client → Server. Scaffold a new project directly (no LLM round-trip) — backs
# the VS Code "Create Project" command. Payload: ``{path?, name?, force?,
# parent?}`` (at least one of ``path``/``name`` required). ``path``: a concrete
# folder that becomes the project root as-is. ``name`` alone (the window has a
# workspace): the server reserves a fresh sibling directory under the session's
# ``physical_root``, identical to ``ScaffoldNewProjectTool``'s has-workspace,
# no-``path`` placement. ``name`` + ``parent`` (the window has no workspace):
# ``parent``, an absolute folder the user picked, becomes the session's
# physical root first and the slug-named directory is reserved under it — the
# tool's interactive bootstrap placement. Shares
# ``WorkflowEngine._create_project`` with the ``scaffold_new_project`` tool:
# the project becomes the session's working directory (``state.working_dir``)
# and is never added to the editor window. Replies ``project.create.done``
# ``{path, name, open_in_editor}`` on success or ``project.create.error``
# ``{message}`` if ``path`` is already a Kōdo project and ``force`` wasn't
# set, ``parent`` is relative, or there is no folder to create the project in.
MSG_PROJECT_CREATE = "project.create"

# Client → Server. Add the "always allow" rule that a decision of the security
# expert offers in the feed (doc/COMMAND_SCREENING.md §9, doc/WS_PROTOCOL.md
# §7.7). Payload: ``{session_id, tool_call_id, part, scope: "session"|"global"}``
# with ``part`` an index into the ``parts`` of the ``security_review`` entry. The
# server takes the rule from its own stored entry, never from the message.
# Replies ``security.add_rule.ack`` ``{ok, error?}``; ``security.rule_added``
# goes out as well when the rule was added.
MSG_SECURITY_ADD_RULE = "security.add_rule"

# Client → Server. Control connection only. List every globally-granted
# "always allow" Phase 2 rule (doc/SECURITY_RULES_PLAN.md §2, Phase 3 item 2)
# — both the command-shape store (``~/.kodo/etc/security_rules.json``) and
# the workspace-escape path-shape store (``~/.kodo/etc/security_path_rules.json``),
# merged into one list. No payload. Replies ``security.rules.list.ack``
# ``{rules: [{kind: "command"|"path", executable, value}, ...]}`` — session
# rules are not included (they live in per-session runtime state, not this
# machine-wide store — see ``MSG_SESSION_SECURITY_RULES_LIST`` for those).
MSG_SECURITY_RULES_LIST = "security.rules.list"

# Client → Server. Control connection only. Revoke a batch of previously
# granted global rules — backs the Kōdo Settings panel's "Delete Selected"
# button (kodo-vsix ``kodo-settings-panel.ts``). Payload: ``{rules: [{kind,
# executable, value}, ...]}``, the same shape ``security.rules.list.ack``
# returns. Unknown/already-removed entries are silently no-ops. Replies
# ``security.rules.delete.ack`` with the same ``rules`` shape as
# ``security.rules.list.ack``, reflecting the post-deletion state, so the
# panel can refresh from the response alone.
MSG_SECURITY_RULES_DELETE = "security.rules.delete"

# Client → Server. Control connection only. List every "always allow" rule
# granted for one session (doc/SECURITY_RULES_PLAN.md §2, §2.7's per-session
# grants, layered separately from the global store above) — the session-scope
# half of Phase 3 item 2's rules-management UI, deferred when the global half
# shipped and now backing the Kōdo Settings panel's "Sessions" → "Session
# Settings" modal (kodo-vsix ``kodo-settings-panel.ts``). Payload:
# ``{session_id}``. Replies ``session.security_rules.list.ack`` ``{rules:
# [{kind: "command"|"path", executable, value}, ...]}`` — same shape as
# ``security.rules.list.ack``. Works whether or not the session is currently
# live: reads the live ``TransientStore`` if loaded in memory, else
# ``transient.json`` directly (``SessionManager.list_session_security_rules``).
MSG_SESSION_SECURITY_RULES_LIST = "session.security_rules.list"

# Client → Server. Control connection only. Revoke a batch of previously
# granted rules for one session — the session-scope sibling of
# ``MSG_SECURITY_RULES_DELETE``, backing the same "Delete Selected" button
# inside the "Session Settings" modal's rules list. Payload: ``{session_id,
# rules: [{kind, executable, value}, ...]}``. Unknown/already-removed entries
# are silently no-ops. If the session is currently live, mutates its live
# ``TransientStore`` (which flushes itself) rather than patching
# ``transient.json`` directly, so a live session's own autosave can't clobber
# the deletion with its stale in-memory copy. Replies
# ``session.security_rules.delete.ack`` with the same ``rules`` shape as
# ``session.security_rules.list.ack``, reflecting the post-deletion state.
MSG_SESSION_SECURITY_RULES_DELETE = "session.security_rules.delete"

# Client → Server. Control connection only. Read the ``stuck_detection``
# settings block (doc/STUCK_DETECTION.md §2.2, doc/SETTINGS.md §2.6) — backs
# the Kōdo Settings panel's "General" section (kodo-vsix
# ``kodo-settings-panel.ts``). No payload. Replies ``stuck_detection.get.ack``
# ``{active: "off"|"local_only"|"local_and_cloud", scope: "top_level"|
# "top_level_and_subagents", auto_unstuck_interactive: bool}`` — always all
# three fields, defensively defaulted the same way the watchdog itself
# resolves a missing/malformed settings.json value.
MSG_STUCK_DETECTION_GET = "stuck_detection.get"

# Client → Server. Control connection only. Write the ``stuck_detection``
# settings block. Payload: the same three fields ``stuck_detection.get.ack``
# returns; a missing/unrecognised field is defaulted the same way before
# being persisted. Settings are read fresh from disk on every stall check
# (kodo.runtime._engine._watchdog), so no
# ``config.reload`` follow-up is needed for a live session to pick up the new
# values. Replies ``stuck_detection.set.ack`` echoing the persisted values,
# so the panel can refresh from the response alone.
MSG_STUCK_DETECTION_SET = "stuck_detection.set"

# Client → Server. Control connection only. Read how notes reach an agent
# (``notes.delivery``, doc/NOTES.md §6, doc/SETTINGS.md §2.9) — backs the
# "Notes" section of the Kōdo Settings panel. No payload. Replies
# ``notes_settings.get.ack`` ``{delivery: "on_demand"|"match_prompt"|
# "list_all"}``; a missing or unknown value reads as ``"on_demand"``.
MSG_NOTES_SETTINGS_GET = "notes_settings.get"

# Client → Server. Control connection only. Write ``notes.delivery``. Payload:
# ``{delivery}``; an unknown value is stored as ``"on_demand"``. The engine
# reads the setting at each prompt, so no ``config.reload`` follow-up is
# needed. Replies ``notes_settings.set.ack`` echoing the stored value.
MSG_NOTES_SETTINGS_SET = "notes_settings.set"

# Client → Server. Control connection only. Read whether command screening is
# switched on (``command_screening``, doc/SETTINGS.md §2.10) and whether this
# machine can do it. No payload. Replies ``command_screening.get.ack``
# ``{enabled, available, reason}``; ``available`` and ``reason`` describe the
# machine alone, never the setting.
MSG_COMMAND_SCREENING_GET = "command_screening.get"

# Client → Server. Control connection only. Write ``command_screening``.
# Payload: ``{enabled: bool}``. Takes effect at the next command, and every live
# session sends a new ``state``. Replies ``command_screening.set.ack`` with the
# same three fields.
MSG_COMMAND_SCREENING_SET = "command_screening.set"

# Client → Server. Control connection only. Read the housekeeper-LLM catalog
# and the currently selected option (doc/SETTINGS.md §2.7,
# kodo.titling.HOUSEKEEPER_LLM_OPTIONS) — backs the Kōdo Settings panel's
# "General" section's "Housekeeper LLM" subsection. No payload. Replies
# ``housekeeper_llm.get.ack`` ``{selected: "minicpm5-2b-titler", options:
# [{id, name, description}, ...]}`` — ``options`` mirrors
# ``HOUSEKEEPER_LLM_OPTIONS`` verbatim (in dict order) so the panel renders
# one radio button per catalog entry with no id hardcoded client-side; adding
# a new entry to that dict is the only change needed for a new radio button
# to appear.
MSG_HOUSEKEEPER_LLM_GET = "housekeeper_llm.get"

# Client → Server. Control connection only. Select which catalog entry backs
# session titling/greeting. Payload: ``{id: "qwen25-3b-titler"}``. Persists
# ``housekeeper_llm`` into settings.json, then silently (no progress event)
# stops the titler's own llama-server if running and restarts it on the
# newly selected model in the background (``kodo.titling.start_titling``) —
# the reply does not wait for that swap to finish, since a first pick of a
# not-yet-downloaded model can take a while and titling is a "nice to have"
# that must never block the settings panel. Replies
# ``housekeeper_llm.set.ack`` ``{ok: true, selected}`` once persisted, or
# ``{ok: false, error}`` if ``id`` isn't a known catalog entry (nothing is
# persisted or restarted in that case).
MSG_HOUSEKEEPER_LLM_SET = "housekeeper_llm.set"

# Client → Server. Control connection only. List every skill installed under
# ``~/.kodo/skills`` (doc/SKILLS.md) — backs the Kōdo Settings panel's
# "Skills" section. No payload. Replies ``skills.list.ack`` ``{root: "/abs/
# path/to/.kodo/skills", skills: [{name, description, path, error}, ...]}``,
# name-sorted. ``root`` is sent so the panel can name and open the directory
# without rebuilding the path client-side. Directories that failed to load are
# included with a non-empty ``error`` and an empty ``description`` — the panel
# shows them so a broken skill can be seen and deleted rather than silently
# vanishing; an agent never sees them.
# Client → Server. Control connection only. Read the top-level agent catalog
# and the currently preferred starting agent (doc/SETTINGS.md §2.8) — backs the
# Kōdo Settings panel's "General" section's "Default agent" subsection. No
# payload. Replies ``default_agent.get.ack`` ``{selected: "problem_solver",
# effective: "problem_solver", agents: [{name, label, description, rank}, ...]}``.
#
# ``selected`` is the user's own setting, empty when they have expressed no
# preference; ``effective`` is what a new session will actually start on, which
# is the shipped default whenever ``selected`` is empty or names an agent that
# is unknown or not selectable. The panel needs both to render "Use the default
# (Problem Solver)" alongside the explicit choices.
MSG_DEFAULT_AGENT_GET = "default_agent.get"

# Client → Server. Control connection only. Set the preferred starting agent.
# Payload: ``{name: "guide"}`` — a name from the catalog above, or ``""`` to
# clear the preference and fall back to the shipped default. Persists
# ``default_agent`` into settings.json. Replies ``default_agent.set.ack``
# ``{ok: true, selected, effective}`` once persisted, or ``{ok: false, error}``
# if ``name`` is neither empty nor a selectable agent (nothing is persisted in
# that case). Live sessions pick the change up without a reload: the setting is
# read fresh every time the default is resolved.
MSG_DEFAULT_AGENT_SET = "default_agent.set"

# Client → Server. Control connection only. List every user-installed agent and
# sub-agent under ``~/.kodo/agents`` (doc/USER_AGENTS.md §6), for the Kōdo
# Settings panel's Agents section. No payload. Replies ``agents.list.ack``
# ``{ok: true, agents: [{name, kind, version, label, description, path, error,
# warnings}, ...], builtins: [{name, kind, label}, ...], root}``. ``warnings`` is
# the number of lint findings on the entry's prompt (``agents.validate`` has
# them); ``builtins`` is every built-in agent ``agents.copy`` accepts as a
# source. ``kind`` is ``"agent"`` or ``"subagent"``; a non-empty ``error`` is a
# bundle that failed to load, listed deliberately so a broken one is visible and
# deletable rather than silently missing — the same contract ``skills.list``
# has. Built-in agents are **not** rows: they are not the user's to delete, and
# the picker already publishes them through ``top_agents.list``.
MSG_AGENTS_LIST = "agents.list"

# Client → Server. Control connection only. Delete one user-installed agent —
# a top-level agent's whole bundle directory, or a sub-agent's prompt and
# contract from the shared directory. Payload: ``{name: "reviewer", kind:
# "agent"}``. ``kodo.agents.UserAgentStore`` re-validates that the name is a
# single path component resolving inside the agents root, so a crafted ``name``
# cannot reach outside it. Replies ``agents.delete.ack`` ``{ok, error?, agents,
# root}`` with the post-deletion listing. The registry is reloaded before the
# reply, so the picker a client rebuilds from ``agents.reload``'s broadcast
# already reflects the deletion.
MSG_AGENTS_DELETE = "agents.delete"

# Client → Server. Control connection only. Read a source — a local directory or
# a git repository URL — and report what installing it *would* do, without
# writing anything (doc/USER_AGENTS.md §4). Payload: ``{source: "..."}``.
# Replies ``agents.install_scan.ack`` ``{ok: true, candidates: [{name, kind,
# version, installed_version, error}, ...], conflicts: "<multi-line report>"}``,
# or ``{ok: false, error}`` when the source is unreadable, the ``git`` CLI is
# missing, or the clone failed. A non-empty ``installed_version`` on a candidate
# is the existing-vs-incoming decision the panel puts to the user; ``conflicts``
# is that same set pre-rendered as the list it shows. A cloned source goes to a
# throwaway temp directory deleted before this replies — nothing here installs.
MSG_AGENTS_INSTALL_SCAN = "agents.install_scan"

# Client → Server. Control connection only. Read the same source again
# (independently of any prior ``agents.install_scan`` — nothing is cached
# between the two) and install it into ``~/.kodo/agents``. Payload:
# ``{source: "...", replace: false, names?: ["reviewer", ...]}`` — ``replace``
# is the user's answer to the keep-or-replace question, applying to every
# conflicting entry, and ``names`` narrows the install to a subset (omit it to
# install everything the source offers). Replies ``agents.install.ack``
# ``{ok: true, installed, kept, skipped, missing, agents, root}`` with the
# post-install listing, or ``{ok: false, error}``. The registry is reloaded
# before the reply, so a newly installed agent is selectable immediately with no
# server restart.
MSG_AGENTS_INSTALL = "agents.install"

# Client → Server. Control connection only. Rebuild the agent registry from both
# roots — for the user who edited a bundle by hand rather than installing it.
# No payload. Replies ``agents.reload.ack`` ``{ok, error?, agents, root}``.
# ``ok: false`` means the rebuild failed on a *packaged* agent, which leaves the
# previous working set live (``AgentRegistry.reload`` swaps only on success), so
# the session the user is in keeps working.
MSG_AGENTS_RELOAD = "agents.reload"

# Client → Server. Control connection only. Report what copying one built-in
# agent, with its whole sub-agent pipeline, under a new prefix *would* write —
# without writing anything (doc/AGENT_BUILDER.md §3). Payload: ``{name:
# "kodo_guide", prefix: "acme_"}``. Replies ``agents.copy_scan.ack`` ``{ok:
# true, name, prefix, members: [{source, name, kind, installed_version}, ...],
# conflicts: "<multi-line report>"}``, the source first and then every
# sub-agent and critic it reaches, or ``{ok: false, name, prefix, error}`` when
# ``name`` is not a built-in that can be copied or ``prefix`` does not make a
# valid user agent name for every member. A non-empty ``installed_version`` is
# a member whose new name is already taken; ``conflicts`` is that set rendered
# exactly as ``agents.install_scan`` renders it. The built-ins that can be
# copied are listed in every ``agents.*`` ack's ``builtins``.
MSG_AGENTS_COPY_SCAN = "agents.copy_scan"

# Client → Server. Control connection only. Copy a built-in agent into
# ``~/.kodo/agents`` (independently of any prior ``agents.copy_scan``).
# Payload: ``{name, prefix, replace: false}`` — ``replace`` is the user's
# answer to the keep-or-replace question, applying to every member whose new
# name is taken. Writes are all-or-nothing. Replies ``agents.copy.ack`` ``{ok,
# error?, name, prefix, copied, kept, failed: ["<name>: <why>", ...], agents,
# builtins, root}`` with the post-copy listing; ``failed`` names every copied
# member the reloaded registry could not load. ``{ok: false, error}`` when the
# copy was refused or could not be written (nothing changed on disk).
MSG_AGENTS_COPY = "agents.copy"

# Client → Server. Control connection only. Validate one agent — built-in or
# user, loaded or broken (doc/AGENT_BUILDER.md §5.1, §5.2). Payload: ``{name}``.
# Replies ``agents.validate.ack`` ``{ok: true, report: {name, kind, load: "ok" |
# "error", error, path, findings: [{rule, severity, line, message}, ...]}}``,
# where ``error`` is why the agent does not load (``""`` when it does), every
# finding is a ``"warning"`` from the deterministic lint, and ``line`` is the
# 1-based line in the prompt file at ``path`` (``null`` for a missing
# section). ``{ok: false, name, error}`` when no agent by that name exists.
MSG_AGENTS_VALIDATE = "agents.validate"

# Client → Server. Control connection only. What the Settings panel's Benchmark
# and Basics test modal can offer (doc/AGENT_BUILDER.md §8). Payload: ``{}``.
# Replies ``harbor.options.ack`` ``{ok: true, models: [{model, kind, description,
# credential, vendor, credential_env, thinking_tiers, default_thinking_tier,
# control}, ...], suites: [{name, description}, ...], basics_suite, controls,
# jobs_dir, llama_running, llama_model}``. ``models`` are ``kodo-harbor
# list-models --json`` rows; ``credential`` is judged by the *server's*
# environment, and the client adds what it holds itself. ``llama_running`` /
# ``llama_model`` describe the server's own llama-server, for the GPU warning
# (D20). ``{ok: false, error}`` when a suite file does not load.
MSG_HARBOR_OPTIONS = "harbor.options"

MSG_SKILLS_LIST = "skills.list"

# Client → Server. Control connection only. Delete one installed skill's whole
# directory, recursively and irreversibly (the panel confirms first). Payload:
# ``{name: "pdf"}`` — the skill's *directory* name, which is its identity.
# ``kodo.skills.SkillStore`` re-validates that the name is a single path
# component resolving to a direct child of the skills root, so a crafted
# ``name`` cannot reach outside the store. Replies ``skills.delete.ack``
# ``{ok: true, skills: [...], root}`` with the post-deletion listing (same
# refresh-from-response contract as ``security.rules.delete.ack``), or
# ``{ok: false, error, skills, root}`` if the deletion failed. Agents pick up
# the change with no reload: the prompt catalog is re-rendered from disk on
# every turn.
MSG_SKILLS_DELETE = "skills.delete"

# Client → Server. Control connection only. Clone a git repository and report
# the valid Agent Skills it contains, for the Kōdo Settings panel's "Install
# from a repository" modal (doc/SKILLS.md §2) — the picker step, before
# anything is installed. Payload: ``{repo_url: "https://github.com/owner/repo"}``.
# Replies ``skills.install_scan.ack`` ``{ok: true, skills: [{name, description}, ...]}``
# (only skills that loaded cleanly — the same filter ``skills.install`` applies),
# or ``{ok: false, error: "..."}`` if the ``git`` CLI is missing or the clone
# failed. The clone is a throwaway temp directory, deleted before the reply is
# sent — nothing here can be used to actually install a skill.
MSG_SKILLS_INSTALL_SCAN = "skills.install_scan"

# Client → Server. Control connection only. Clone the same repository again
# (independently of any prior ``skills.install_scan`` — nothing is cached
# between the two) and copy the caller's selected skills into
# ``~/.kodo/skills``. Payload: ``{repo_url: "...", install: [{name: "pdf",
# overwrite: false}, ...]}`` — ``overwrite`` says whether a same-named skill
# already installed may be replaced; the server re-validates this against the
# current skills root rather than trusting it, since the target can have
# changed between the scan and this call. Replies ``skills.install.ack``
# ``{ok: true, installed: [...], conflicts: [...], missing: [...], root, skills: [...]}``
# — ``conflicts`` lists requested names that exist and were not overwritten
# (``overwrite`` was false), ``missing`` lists requested names no longer found
# in the repo; ``root``/``skills`` are the same post-install listing shape as
# ``skills.list.ack``, so the panel refreshes its table from this response
# alone. On a clone failure: ``{ok: false, error: "...", root, skills: [...]}``.
MSG_SKILLS_INSTALL = "skills.install"

# Client → Server. Control connection only. Install exactly one skill from a
# local ``SKILL.md`` file or the directory containing one — no ``git`` clone,
# for the Kōdo Settings panel's "Install from a local file" picker
# (doc/SKILLS.md §2). Payload: ``{path: "/abs/path/to/SKILL.md", overwrite:
# false}`` — ``path`` is an absolute filesystem path (the client already
# resolved it via a native file picker) to either a ``SKILL.md`` file or its
# containing directory. Unlike ``skills.install_scan``/``skills.install``,
# there is no separate scan step: the skill's name comes straight from its
# directory, so the first call already knows whether it would install or
# conflict. Replies ``skills.install_local.ack`` with the *same* shape as
# ``skills.install.ack`` (``{ok: true, installed: [...], conflicts: [...],
# missing: [], root, skills: [...]}``, at most one name in each list, or
# ``{ok: false, error: "...", root, skills: [...]}``) so the panel can reuse
# its existing result handling. ``ok: false`` covers an argument-level problem
# (the path does not exist, or is not a ``SKILL.md`` file) or a malformed
# ``SKILL.md`` — unlike the repo scan, a broken candidate here cannot be
# silently skipped, since it is the only one. A name in ``conflicts`` means a
# same-named skill already exists and ``overwrite`` was false; the panel
# confirms with the user and resends with ``overwrite: true``.
MSG_SKILLS_INSTALL_LOCAL = "skills.install_local"

# Client → Server. Manually trigger context compaction for this session. Honoured
# only when the top-level agent is idle (``state.phase == "awaiting_user"``) and
# there is context to compact; otherwise ignored. Drives the same path as the
# automatic 90%-threshold trigger — the engine runs the ``compactor`` sub-agent,
# writes a ``compaction`` marker to ``session.jsonl``, and resets the live LLM
# context. Client only enables the button when the latest EVT_CONTEXT_STATS had
# ``can_compact: true``.
MSG_COMPACT_NOW = "compact.now"

# Client → Server. Tells the server to re-read ``settings.json`` (user +
# project layers). The primary use is model switching: the VSIX writes the
# ``models`` map (or ``mode``) to ``~/.kodo/etc/settings.json`` and sends this so
# every *live* session's engine notices before its next LLM dispatch (settings
# are read fresh per call) and, via ``handle_config_changed``, compacts right
# away if the newly selected model's context window is smaller than what's
# already in use.
MSG_CONFIG_RELOAD = "config.reload"

# Client → Server. Window-global local-model management, sent over the
# session-less control connection (extension.ts sidebar), never a session
# connection. ``llamacpp.install``/``llamacpp.update`` still stream
# EVT_LLAMACPP_INSTALL_PROGRESS on the requesting connection until done (both
# are one-shot binary fetches with no pause/resume). Either way the stream
# always ends in a terminal frame — ``percent`` 100 or -1, never neither and
# never both — since that frame is the client's only completion signal (see
# doc/WS_PROTOCOL.md §5.12). ``llamacpp.update`` additionally stops *both*
# llama-servers running off the install being replaced: the titler's
# (kodo.titling.stop_titling), restarted once the new build is installed
# (mirroring what ``llamacpp.install`` does on success), and kodo's own chat
# server, left stopped for the next engine run to auto-start — see
# doc/INTERNALS.md §10c. This only happens once ``llamacpp.update`` has
# confirmed there is actually something to do: with no ``version`` it first
# resolves the latest build number and, if already installed, replies with a
# single ``percent: 100, up_to_date: true`` progress event instead (both
# servers untouched); a pinned ``version`` naming the *installed* build gets
# that same single event, because ``llamacpp.update`` never reinstalls a
# build in place — reinstalling is the client's own ``llamacpp.uninstall`` +
# ``llamacpp.install`` pair; otherwise it confirms the build exists on GitHub
# Releases (``build_exists``) and fails fast (``percent: -1``, servers and
# current install all untouched) if not, rather than disturbing a working
# install before discovering the requested build can't be installed. A pinned
# *older* build is a deliberate downgrade and proceeds. ``llamacpp.update``
# also accepts an
# optional ``version`` field (a build number, e.g. ``"b12345"`` or
# ``"12345"``) to pin an explicit release instead of installing latest — this
# is the "Kōdo Settings" panel's "Install specific version" action (kodo-vsix
# `kodo-settings-panel.ts`); a malformed value streams an
# ``EVT_LLAMACPP_INSTALL_PROGRESS`` failure (``percent: -1``) rather than
# installing anything. ``llamacpp.uninstall`` and
# ``llamacpp.version_info`` are plain request/response (no progress stream):
# the former removes the current install (stopping the running llama-server
# and titler first if needed), the latter reports the installed build and the
# latest one available on GitHub Releases. The ``local_llm.*`` download
# commands below are fire-and-forget instead: the handler kicks off the
# transfer in the background and replies immediately with
# ``local_llm.registry_state``. Progress itself is **not** pushed over the
# wire at all — kodo-vsix polls ``manager-state.json`` directly off disk
# (doc/LOCAL_MODEL_MANAGER.md §11), which is what lets a download keep
# running (and stay watchable) across the requesting connection/window
# closing entirely.
#   local_llm.install {name} — start (or continue) a fresh download
#   local_llm.resume  {name} — resume a paused/failed download by id alone
#   local_llm.pause   {name} — signal an in-flight download to stop between chunks
#   local_llm.update  {name} — re-fetch an installed model whose remote GGUF has
#                               changed (LocalModelManager.check_for_update caught
#                               an ETag mismatch). Implemented as a synchronous
#                               ``uninstall`` (reusing the exact same manager call
#                               ``local_llm.uninstall`` makes) immediately followed
#                               by the same fire-and-forget download path
#                               ``local_llm.install`` uses — i.e. a server-side
#                               "click Uninstall, wait for it, click Install"
#                               rather than a new atomic code path. Replies with
#                               ``local_llm.registry_state`` reflecting the
#                               now-uninstalled entry (the same shape an ordinary
#                               ``local_llm.uninstall`` would send), then a second
#                               time once the fresh download settles, exactly like
#                               ``local_llm.install``. See doc/LOCAL_MODEL_MANAGER.md
#                               §12.
MSG_LLAMACPP_INSTALL = "llamacpp.install"
MSG_LLAMACPP_UPDATE = "llamacpp.update"
MSG_LLAMACPP_UNINSTALL = "llamacpp.uninstall"
MSG_LLAMACPP_VERSION_INFO = "llamacpp.version_info"
MSG_LOCAL_LLM_INSTALL = "local_llm.install"
MSG_LOCAL_LLM_RESUME = "local_llm.resume"
MSG_LOCAL_LLM_PAUSE = "local_llm.pause"
MSG_LOCAL_LLM_UPDATE = "local_llm.update"
MSG_LLAMA_START = "llama.start"
MSG_LLAMA_STOP = "llama.stop"

# Client → Server. DwarfStar (doc/DS4_BACKEND.md §4), the second local engine,
# from the "Kōdo Settings" panel's DwarfStar section. DwarfStar has no
# releases: kodo builds pinned commits, one per DwarfStar branch a shipped
# model needs (``kodo.llms.ds4.DS4_BUILDS``: the main build, and the ergo
# build only Amazon Ergo runs on, D33), from tarballs whose SHA-256s are
# pinned too, so a commit is the version. Installing DwarfStar always installs
# every pinned build (D43).
#   ds4.status    {} → ds4.status.ack {installed_commit, pinned_commit,
#                  up_to_date, problem, builds, all_up_to_date} — the first
#                  three are the main build's (``installed_commit`` null when
#                  not built); ``problem`` is "" or why this machine can't
#                  build it (not an Apple Silicon Mac, no Command Line Tools);
#                  ``builds`` is one {branch, pinned_commit, installed_commit,
#                  up_to_date, needed_by} row per pinned build, main first
#                  (``needed_by``, the installed models that run on it, is
#                  informational); ``all_up_to_date`` is true when every
#                  pinned build is installed at its pin.
#   ds4.install   {} — bring every pinned build up to its pin, main first, and
#                  stream EVT_DS4_INSTALL_PROGRESS on the requesting
#                  connection across all of them, ending in exactly one
#                  terminal frame (``percent`` 100 or -1) like
#                  ``llamacpp.install``. Nothing to do → a single
#                  ``percent: 100, up_to_date: true``. Stops a running
#                  ds4-server first when a build kodo no longer pins (which
#                  the build deletes) is on disk.
#   ds4.uninstall {} → ds4.uninstall.ack {installed_commit, builds} — deletes
#                  ``~/.kodo/ds4`` (every build; stopping a running ds4-server
#                  first); models built for DwarfStar stay installed. A
#                  failure is an EVT_ERROR ``ds4_uninstall_failed`` before
#                  the ack.
# ``local_llm.install`` of a DwarfStar model installs DwarfStar (every pinned
# build) too when it isn't up to date, so the panel section is optional.
MSG_DS4_STATUS = "ds4.status"
MSG_DS4_INSTALL = "ds4.install"
MSG_DS4_UNINSTALL = "ds4.uninstall"

# Client → Server. Shut the singleton server process down NOW, taking every
# llama-server it owns (the chat model's and the titler's) with it —
# ``{reason?: str}``, ``reason`` being free text logged server-side.  Replies
# ``server.shutdown.ack {ok, pid}`` and *then* triggers the same graceful stop
# path a SIGTERM or the idle self-reap takes, so ``on_shutdown``
# (``kodo.server._app._stop_background``) still stops both llama-servers and
# the SessionManager before the process exits.  The ack therefore means
# "shutdown accepted", not "everything is down" — the client's real completion
# signal is the process disappearing (WS_PROTOCOL.md §7.6g).
#
# Unconditional by design: it does not refuse while other windows are
# connected or a turn is streaming.  Its one caller is kodo-vsix's startup
# path, which must get the server off the shared ``~/.kodo/venv`` before
# upgrading ``py-kodo`` in place; a deferred shutdown there means an extension
# that never manages to update its own backend.  Other windows reconnect to
# the freshly-launched server on their own.
MSG_SERVER_SHUTDOWN = "server.shutdown"

# Client → Server. Fire-and-forget, sent by kodo-vsix's Local Inference
# Settings panel every time it's opened, carrying every currently-installed
# ``hardcoded_hf``/``custom_hf`` model name: ``{names: [str, ...]}``. No reply
# is sent synchronously — the client doesn't wait for one (WS_PROTOCOL.md
# §7.6e) — the handler instead resolves each name's installed GGUF(s) against
# their HuggingFace ETag in a background task (metadata-only HEAD-equivalent
# calls, no bytes downloaded — LocalModelManager.check_for_update) and, once
# every name has been checked, pushes a single EVT_LOCAL_LLM_UPDATES_AVAILABLE
# on the same connection. A name that isn't a known/installed/HF-backed entry
# (stale client-side list, or a ``custom_file``/``custom_server_url`` entry
# that isn't from HF at all) is silently skipped rather than erroring — this
# is a best-effort scan, not a validated mutation.
MSG_LOCAL_LLM_CHECK_UPDATES = "local_llm.check_updates"

# Client → Server. Control connection only. Re-fetch OpenRouter's model
# catalog (kodo.llms._openrouter_catalog) instead of waiting for the
# 12-hour background TTL refresh — backs the OpenRouter Cloud AI Settings
# tab's "Refresh model list" button. No payload. Fire-and-forget from the
# client's perspective in the sense that it can take a few seconds (one
# network round trip to OpenRouter), but unlike MSG_LOCAL_LLM_CHECK_UPDATES
# it *does* reply synchronously once the fetch completes:
# ``openrouter.models.refresh.ack`` ``{models: [{id, name, context_length,
# price_prompt, price_completion, price_cache_read, price_cache_write,
# supports_reasoning, max_completion_tokens, reasoning_efforts,
# reasoning_default, reasoning_mandatory, alias_target}, ...]}`` — the
# refreshed catalog (drivable, non-deprecated models), same shape as
# ``hello.ack``'s ``openrouter_catalog`` field. A fetch failure still replies
# with whatever was already cached (kodo.llms.refresh_openrouter_catalog's
# own fallback), never an error — there's nothing actionable for the client
# to do differently.
MSG_OPENROUTER_MODELS_REFRESH = "openrouter.models.refresh"

# Client → Server. Control connection only. Re-fetch AWS Bedrock's model
# catalog for one region (kodo.llms._bedrock_catalog) — backs the Bedrock
# Cloud AI Settings tab's model picker.
#
# Unlike MSG_OPENROUTER_MODELS_REFRESH above, this is the *only* way the
# Bedrock catalog is ever fetched: ListFoundationModels is a signed AWS call
# and the server holds no credentials of its own, so there is no background
# TTL loop to fall back on. The payload therefore carries the credentials with
# it — ``{api_key: "<bearer token>", region: "us-east-1"}``, the same token the
# client would answer an ``api_key.request`` with (§6.3) — rather than the
# server pulling them, since a control-connection handler has no session
# response channel to pull over.
#
# The same refresh also re-reads the region's prices from AWS's public Price
# List, which needs no credentials and fails independently.
#
# Replies ``bedrock.models.refresh.ack`` ``{models: [{id, name, provider,
# context_length, inference_profile, supports_streaming, base_model_id,
# max_output_tokens, pricing, thinking_tiers, thinking_default, tool_use,
# prompt_caching}], region, tier_defaults}``, the same per-model shape
# hello.ack's ``bedrock_catalog`` field carries (doc/WS_PROTOCOL.md §7.6i). A
# fetch failure still replies with whatever was already cached for that
# region (kodo.llms.refresh_bedrock_catalog's own fallback) rather than an
# error.
MSG_BEDROCK_MODELS_REFRESH = "bedrock.models.refresh"

# Client → Server. Control connection only. Re-fetch one direct cloud vendor's
# model catalog (kodo.llms.cloud_catalog, doc/CLOUD_CATALOG.md §8) — sent by
# kodo-vsix when a vendor's catalog is stale (fetched_at null or older than
# 12 h) on hello.ack and on a 12 h timer, when a key is added or made active,
# and from the vendor tab's "Refresh model list" button.
#
# Like MSG_BEDROCK_MODELS_REFRESH, the payload carries the key —
# ``{vendor: "anthropic", api_key: "<key>"}`` — because a control-connection
# handler has no session to pull one over; the server never stores it.
#
# Replies ``cloud.models.refresh.ack`` ``{vendor, ok, error, registry}``:
# ``registry`` is that vendor's object exactly as hello.ack's
# ``cloud_registry[vendor]`` carries it (after the refresh), ``error`` the
# failure text (never containing the key) or null. An unknown vendor or an
# empty key is an ``ok: false`` reply (``registry`` null for an unknown
# vendor), never an error frame; a failed fetch keeps the last-known-good
# catalog.
MSG_CLOUD_MODELS_REFRESH = "cloud.models.refresh"

# Client → Server. Control connection only. List the AWS profiles on this
# machine for the Bedrock tab's profile dropdown. Replies
# ``bedrock.profiles.list.ack`` ``{profiles: ["default", ...]}``.
MSG_BEDROCK_PROFILES_LIST = "bedrock.profiles.list"

# Client → Server. Control connection only. Mint a short-term Bedrock bearer
# token (kodo.llms.bedrock.mint_bedrock_token) from ``{profile, region}``; an
# empty profile means botocore's default credential chain. The server keeps
# nothing: kodo-vsix stores the token in SecretStorage and owns its refresh.
#
# Replies ``bedrock.token.generate.ack`` ``{token, issued_at, expires_at}``
# (epoch seconds), or ``{error}`` with a message for the user. Replies from a
# background task, because minting can wait on credential_process or SSO.
MSG_BEDROCK_TOKEN_GENERATE = "bedrock.token.generate"

# Client → Server. Local Inference Settings webview actions (doc/LLM_REGISTRY.md),
# sent over the control connection like the block above. All mutate the
# server-owned ``~/.kodo/etc/local-llm-registry.json`` and reply with
# ``local_llm.registry_state`` (the merged registry + override path) on the
# same connection — there is no separate ack payload.
#   local_llm.add_file        {name, description, path, llama_args?, context_window?}
#   local_llm.add_server_url  {name, description, url}
#   local_llm.uninstall       {name} — frees the downloaded GGUF, keeps the entry
#                                       (also the "cancel a download" action)
#   local_llm.remove          {name} — removes a custom entry, or deletes the
#                                       user catalog file (~/.kodo/local_llms/)
#                                       of a ``user_catalog`` entry — an
#                                       override reverts to the shipped entry;
#                                       uninstalls too if needed (a shipped
#                                       entry is rejected, its download kept)
MSG_LOCAL_LLM_ADD_FILE = "local_llm.add_file"
MSG_LOCAL_LLM_ADD_SERVER_URL = "local_llm.add_server_url"
MSG_LOCAL_LLM_UNINSTALL = "local_llm.uninstall"
MSG_LOCAL_LLM_REMOVE = "local_llm.remove"

# (``local_llm.add_huggingface``, the hand-filled "add a GGUF from Hugging Face"
# form, was removed 2026-10-05: kodo-vsix starts the Model Importer agent with
# ``agent.run`` instead, which writes user catalog files — doc/LLM_REGISTRY.md
# §4.0b. Existing ``custom_hf`` entries still load, install and remove.)

# Client → Server. Control connection. Re-read the local registry: no payload,
# replies ``local_llm.registry_state`` like every ``local_llm.*`` mutation. For
# changes made outside a ``local_llm.*`` message — the user catalog files the
# Model Importer agent writes from a *session* — which push nothing on their
# own; kodo-vsix sends it when such a session's turn ends.
MSG_LOCAL_LLM_REGISTRY_GET = "local_llm.registry_get"

# Client → Server. Control connection. Search Hugging Face for GGUF repos —
# backs the search-as-you-type box of kodo-vsix's "Add local LLM (GGUF) from
# huggingface.com" dialog, whose chosen repo id goes to the Model Importer
# (doc/LLM_REGISTRY.md §4.0c). Payload ``{query}``. Unlike the ``local_llm.*``
# mutations above it replies to the request itself, never with
# ``local_llm.registry_state``: ``local_llm.hf_search.ack`` ``{query, results,
# error}``. ``query`` is echoed as sent, so a client can drop a reply to a
# query the user has typed past. ``results`` is at most 20 repos ranked top
# publishers → known publishers → others, each tier by downloads
# (kodo.llms.model_import.rank_search_hits), each ``{repo_id, author,
# publisher_tier, downloads, likes, gated, last_modified, base_model, license,
# in_catalog}``. A query under 2 characters (trimmed) replies ``results: []``
# without reaching the Hub. A Hub failure replies ``results: []`` and a
# non-empty ``error``. Answered from a background task, so a slow Hub never
# holds up the other messages on the control connection.
MSG_LOCAL_LLM_HF_SEARCH = "local_llm.hf_search"

# Client → Server. Launch-configuration management (doc/LLM_REGISTRY.md §4.6).
# A local registry entry runs under one of two things: its **Default profile**
# — computed from the entry's base args plus its *knobs*, the hardcoded
# checkbox/dropdown/number controls kodo ships — or one of zero or more
# **user-defined profiles**, which are raw ``{flag: value}`` arg sets. Selecting
# a profile fully replaces the Default profile's args; the two are never merged.
# All five messages reply with ``local_llm.registry_state`` like every other
# ``local_llm.*`` mutation.
#   local_llm.add_profile        {name, profile_name, description?,
#                                  llama_args_text?} — always creates a *new*
#                                  profile (auto-generated id slugged from
#                                  profile_name); llama_args_text is the raw
#                                  multi-line "--flag value" text box content,
#                                  parsed server-side (parse_llama_args_text).
#                                  Reserved flags kodo sets per launch
#                                  (RESERVED_LLAMA_ARGS) are dropped.
#   local_llm.update_profile     {name, profile_id, profile_name, description?,
#                                  llama_args_text?} — overwrites an existing
#                                  profile's definition in place, keeping its
#                                  id. Every profile is user-defined and
#                                  therefore editable; there is no read-only
#                                  variant any more (what used to be a
#                                  predefined flavor is a knob now).
#   local_llm.remove_profile     {name, profile_id} — if profile_id was active
#                                  for ``name``, the selection resets to the
#                                  Default profile ("").
#   local_llm.set_active_profile {name, profile_id} — profile_id "" selects the
#                                  Default profile.
#   local_llm.set_knobs          {name, knobs: {knob_id: selection}} — applies a
#                                  whole knob selection for ``name``'s Default
#                                  profile (the Configure modal's Apply button).
#                                  Bulk, not per-knob: a knob missing from the
#                                  map is reset to its default, so a modal
#                                  opened before another window changed
#                                  something cannot resurrect half the old
#                                  state. ``selection`` is an option id for a
#                                  checkbox/dropdown knob, or the value as text
#                                  ("" = unset) for a number knob. Stored
#                                  sparsely — anything equal to the knob's
#                                  current default is not written at all, so a
#                                  later kodo release can change a default and
#                                  have it reach everyone who never moved that
#                                  knob.
#
# The last two restart llama-server immediately *only* if ``name`` is the
# currently selected local model (``models.local``) — reconfiguring an inactive
# entry just persists the choice for next time it's selected, since llama-server
# is one machine-wide singleton process shared by every open session/window
# (doc/LLM_REGISTRY.md §4.6), and restarting it unprompted would interrupt
# whichever window is mid-generation.
MSG_LOCAL_LLM_ADD_PROFILE = "local_llm.add_profile"
MSG_LOCAL_LLM_UPDATE_PROFILE = "local_llm.update_profile"
MSG_LOCAL_LLM_REMOVE_PROFILE = "local_llm.remove_profile"
MSG_LOCAL_LLM_SET_ACTIVE_PROFILE = "local_llm.set_active_profile"
MSG_LOCAL_LLM_SET_KNOBS = "local_llm.set_knobs"

# Client → Server. Global llama-server binary override (doc/LLM_REGISTRY.md) —
# not a model, a replacement for the executable kodo launches for every local
# model (hardcoded and custom alike), e.g. a CUDA-enabled custom build on
# Linux. ``llama_server_override.set`` payload is ``{path}``; ``.remove``
# carries no payload. Both reply with ``local_llm.registry_state``.
MSG_LLAMA_SERVER_OVERRIDE_SET = "llama_server_override.set"
MSG_LLAMA_SERVER_OVERRIDE_REMOVE = "llama_server_override.remove"

# ---------------------------------------------------------------------------
# Server → Client — API key management  (WS_PROTOCOL.md §6.3/§6.4)
# ---------------------------------------------------------------------------

# Server → Client request. Sent when the engine resolves a cloud LLM plugin and
# holds no key in memory for that vendor. Client answers from VS Code
# SecretStorage, or prompts the user and stores what they enter; concurrent
# requests for the same vendor are serialized client-side (only one "enter key"
# dialog at a time). A cancelled prompt replies ``{error: "cancelled"}``.
SREQ_API_KEY_REQUEST = "api_key.request"

# Server → Client event (no reply). Sent when a cloud LLM call fails with HTTP
# 401 — alongside a non-recoverable EVT_ERROR — telling the client to delete
# the now-invalid stored key (VS Code SecretStorage) for that vendor so the
# next call re-prompts instead of retrying the same rejected key.
EVT_API_KEY_REVOKE = "api_key.revoke"

# Server → Client request. Sent when the download handler needs an HF access token
# for a gated/private repo. Client resolves from its active HF token (or empty
# string if none configured) and responds with {hf_token: "..."}.
SREQ_HF_TOKEN_REQUEST = "hf_token.request"

# Server → Client event (no reply). Sent when an HF download fails because the
# active token was rejected (401 on a gated repo). Tells the extension to
# deactivate the token so the next download re-prompts.
EVT_HF_TOKEN_REVOKE = "hf_token.revoke"

# ---------------------------------------------------------------------------
# Server → Client request payload types — user prompts  (WS_PROTOCOL.md §6)
#
# These are ``kind=request`` frames the server initiates. The client's reply
# is a ``kind=response`` whose ``correlation_id`` equals the request's ``id``.
# ---------------------------------------------------------------------------

# Server → Client request. Surfaced when any agent calls ``ask_user`` (e.g. the
# Narrative Author or Problem Solver eliciting input, the Guide's own
# judgment-call questions, or the Guide putting a sub-agent's escalation to the
# user) — carries the agent's whole question batch in one request.
# Withheld entirely in autonomous mode (the tool is not offered to the agent).
# The originating ``tool_use`` is flushed to ``session.jsonl`` before dispatch
# (so a reconnect mid-question already sees the panel via session.history), and
# no ``pending_prompt`` is persisted: a server restart re-drives the whole batch
# from scratch through the dangling-tool-use resume path, never partial
# answers. Client renders an in-feed panel of question boxes and replies once,
# on "Confirm and Send".
SREQ_PROMPT_QUESTION = "prompt.question"

# Server → Client request. Fired by the engine itself — never a sub-agent tool
# call — right after a critic calls ``document_feedback(path, accept=True)``:
# the Guide pipeline's document-review sign-off gate. Auto-accepted with no
# prompt in autonomous mode (the engine writes the ``accepted`` jsonl entry
# directly). Unlike questions, the pending prompt IS persisted, so a server
# restart re-surfaces the same gate on resume. Client shows an approve/feedback
# panel; on "agree" the engine appends ``review_result``+``accepted`` jsonl
# entries (no sub-agent call), on feedback it appends
# ``review_result(decision: "reject")`` and the next author/critic round on
# that path reads it as ``needs_revision``.
SREQ_PROMPT_APPROVAL = "prompt.approval"

# Server → Client request. Fired when the security layer's verdict on a gated
# tool call is "ask" (doc/SECURITY.md) — the dispatcher blocks the call until
# the user allows or denies. ``pending_security_alert`` names the call while the
# prompt waits, so a restart judges it again and asks again. A prompt about a
# screened command (doc/COMMAND_SCREENING.md §3) carries ``screening`` and can
# come after the command already ran in the sandbox; a restart then does not
# run it again. Client shows a transient permission
# panel — not a session entry, the gated tool call's own card records the
# outcome. On allow the call dispatches normally; on deny the tool is *not*
# executed and the agent receives a "user DENIED permission" error result.
SREQ_PROMPT_PERMISSION = "prompt.permission"

# Server → Client request. Fired by the stuck-agent watchdog
# (doc/STUCK_DETECTION.md, ``kodo.runtime._engine._watchdog``) when a turn
# ended without finishing its task (e.g. an empty final response, or one cut
# off by the output-length cap) and interactive mode is not configured to
# nudge automatically (``stuck_detection.auto_unstuck_interactive``, always
# effectively True in autonomous mode instead — no prompt fires there). For
# the top-level agent scope this fires ~5s after the turn already ended normally
# (the session looks idle, chat input already usable) — a fully decoupled
# follow-up, not something blocking the turn. For the sub-agent scope it
# fires inline, blocking that sub-agent's turn exactly like
# ``prompt.permission`` — there the caller (its parent) is already blocked on
# it either way. No ``pending_prompt`` is persisted: unlike a gated tool call,
# nothing is left mid-dispatch if the wait is cut short, so a crash before an
# answer simply drops the alarm (the next matching stall schedules a fresh
# one). Client shows a permission-style panel (no rule checkboxes — there is
# nothing to "always allow" here) with distinct Unstick/Dismiss actions; on
# "unstick" the engine appends the same fixed continuation nudge either
# immediately-nudge path uses, persisted with ``kind: "nudge"`` so it renders
# as a distinct feed entry, not a fake user-typed message.
SREQ_PROMPT_STUCK_ALERT = "prompt.stuck_alert"

# Server → Client request. Fired by ``ToolDispatcher.__edit_review_gate``
# (WS_PROTOCOL.md §6.9) for a ``create_file``/``edit_file`` call the
# session's Edit Control setting wants reviewed before it writes anything —
# always for ``review_all``, never for ``allow_all``, heuristically (by path)
# for ``smart``. Independent of and always evaluated *after*
# ``SREQ_PROMPT_PERMISSION``: Command Control and Edit Control are orthogonal
# settings, so the same call can ask twice (security first, then review).
# The pending wait IS persisted (``pending_edit_review``, mirroring
# ``pending_security_alert``), so a cold-restart resume re-judges and
# re-fires it rather than falling back to a generic interrupted stand-in; a
# live disconnect/reconnect needs no special handling at all — every
# outstanding request is resent generically. Client opens a read-only tab
# (the full content for a new file, a diff for a modification) alongside an
# approve/reject panel that also collects optional line-anchored feedback;
# on approve the call dispatches normally, on reject the tool is *not*
# executed and the agent receives a ``rejected``/``rejected_with_feedback``
# result instead of the usual success shape.
SREQ_PROMPT_EDIT_REVIEW = "prompt.edit_review"

# Server → Client request. Fired by ``GateOrchestrator.fire_choose_project_folder``
# when `scaffold_new_project` bootstraps a project interactively (no project/
# workspace bound yet, and the session is not autonomous — see
# ``EngineCore._bootstrap_project_interactive``, WS_PROTOCOL.md §6.10). No
# extra request fields. Client shows a native folder-picker dialog (with the
# OS's own "New Folder" affordance). The project becomes a new folder inside
# the picked one, so nothing can be overwritten. No ``pending_prompt`` is
# persisted — same reasoning as ``SREQ_PROMPT_STUCK_ALERT``: losing this wait
# to a crash just fails the tool call, and the agent can retry. Response is
# either ``{"path": <absolute picked folder>}`` or ``{"error": "cancelled"}``
# if the user dismissed the dialog.
SREQ_PROMPT_CHOOSE_PROJECT_FOLDER = "prompt.choose_project_folder"

# ---------------------------------------------------------------------------
# Server → Client event payload types — visibility  (WS_PROTOCOL.md §5)
# ---------------------------------------------------------------------------

# Server → Client event. The complete session snapshot — phase, the two frozen
# toggles (autonomous/top_agent) with their effective twins, the three
# never-frozen toggles (edit_control/command_control/thinking_level), and
# current_agent — never a delta. Pushed on every phase transition, mode-toggle
# change, and turn freeze/unfreeze, and embedded again as ``state`` inside
# ``hello.ack`` so first-connect and reconnect share one client code path.
# ``phase`` is the client's authoritative "is a turn running" signal, and
# ``phase=="stopped"`` is the one unambiguous marker of an explicit user Stop.
# ``thinking_level`` (doc/SESSIONS.md) is also pushed whenever the engine
# re-derives it on its own — a brand-new session's seed, or a mid-session
# model switch (``config.reload``) — not only in response to
# ``thinking_level.set``. Note: the current VSIX client does not read
# ``current_agent`` off this event — the live "who has the floor" name comes
# from EVT_AGENT_STARTED/EVT_AGENT_FINISHED instead (its own ``stage``/
# ``agent`` reads here are vestigial and always default).
EVT_STATE = "state"

# Server → Client events. Bracket one agent turn holding the floor — fired for
# every top-level agent turn (Guide/Problem Solver) and every sub-agent turn alike
# (``EngineEmitters.emit_agent_started``/``emit_agent_finished``, also used by
# the crash-resume path). ``component`` is the Guide's current responsibility
# code, or ``null`` outside Guided mode. Client uses these — not
# ``state.current_agent`` — to drive the visible "<agent> is working" label.
EVT_AGENT_STARTED = "agent.started"
EVT_AGENT_FINISHED = "agent.finished"

# Server → Client event. Emitted before every dispatched tool call except
# ``ask_user`` (which fires SREQ_PROMPT_QUESTION instead of a tool-call card),
# so the client can render a one-line activity entry keyed by ``tool_call_id``
# (the ``tool_use`` block id). Sent *before* the security gate, so the card can
# appear well before it's known whether the call will be judged, prompt for
# permission, or run immediately (see doc/SECURITY.md). ``run_command`` and
# ``web_search`` additionally carry ``timeout_seconds``, driving each one's
# "elapsed vs. timeout" progress bar.
EVT_AGENT_TOOL_CALL_PREP = "agent.tool_call_prep"

# Emitted once the security gate has cleared (allowed outright, or the user
# granted permission) and the tool is about to actually run — the moment a
# run_command/web_search timeout genuinely starts. Sent between
# EVT_AGENT_TOOL_CALL_PREP and EVT_AGENT_TOOL_CALL_DETAIL so the client can
# defer the "waiting for tool output" timeout animation past any judging
# round / permission wait (see doc/SECURITY.md §6).
EVT_AGENT_TOOL_CALL_IN_PROGRESS = "agent.tool_call_in_progress"

# Server → Client event. Where a screened ``run_command`` call is
# (doc/COMMAND_SCREENING.md §9): ``{tool_call_id, stage}`` with the stages
# ``review``, ``confined_run``, ``rerun`` and ``done``. ``done`` always comes last,
# also when the call was denied or failed. Mirrored in ``state.screening_active``.
EVT_SECURITY_SCREENING = "security.screening"

# Post-dispatch follow-up to EVT_AGENT_TOOL_CALL_PREP: carries the customer-visible
# input/output projection, the persisted Markdown doc path, and the
# schema-compliance flag, correlated by tool_call_id (= the tool_use block id).
EVT_AGENT_TOOL_CALL_DETAIL = "agent.tool_call_detail"

# Emitted when a tool's raw output did not match its declared output schema
# (the engine repaired it). Drives a VSIX error message box.
EVT_TOOL_INCOMPLIANT = "tool.incompliant"

# Server → Client event. Live narration from the `web_search` agent's silent
# tool loop (`WorkflowEngine._run_web_search_agent`, doc/WEB_SEARCH.md §6):
# one event per round in which the agent produced free text, carrying
# `tool_call_id` (correlates with the `web_search` call's `agent.tool_call_prep`)
# and `text` (the agent's own account of what it just decided/did). Drives the
# "Web Search is in progress" collapsible block. Live-only on the wire — the
# durable copy is a best-effort sidecar file (`TransientStore.write_web_search_notes`)
# written once the run ends, replayed via `session.history`'s `tool_call.webSearchNotes`
# rather than by replaying this event; a crash mid-run loses whatever wasn't
# flushed yet, which is acceptable (see doc/WEB_SEARCH.md §6).
EVT_WEB_SEARCH_NOTE = "web_search.note"

# Server → Client event. Bracket the Guide pipeline's author→critic document
# review step (``_run_review_round``): ``review.started`` fires right
# before the critic sub-agent is spawned, ``review.verdict`` right after,
# carrying the ``document_status``-derived status (``accepted`` /
# ``needs_revision`` / ``pending_acceptance``) and the round's finding counters
# — never file content, diffs, or finding text (low-fidelity by design). NOTE:
# emitted by the server, but the VSIX client has no handler for either — they
# are silently dropped on arrival. ``review.findings`` below is what the UI
# actually renders.
EVT_REVIEW_STARTED = "review.started"
EVT_REVIEW_VERDICT = "review.verdict"

# Server → Client event. The **user-only** findings table: the full backlog of
# one work product after a round that could have changed it — every critic
# round, and every rejection at the user approval gate. Carries each finding's
# id/kind/description/state/reporter and all of its `locations`, plus the
# round counter (`iteration` of `max_rounds`) so the user can see whether the
# loop is converging.
#
# "User-only" is structural, not a convention: this is persisted as a *marker*
# (``type: "review_findings"``), and markers carry no ``role``, so they are
# never rebuilt into the LLM-facing message history (``_resume.py`` filters on
# ``"role" in line``). No agent — author, critic or Guide — ever sees this
# event. The author reads the same backlog through its own `get_findings` tool,
# which is deliberately a separate path with its own scoping.
#
# Findings arrive **pre-sorted** for display (``kodo.findings.sort_for_display``):
# outstanding first, then fixed; within each group by the first location's path,
# then line. Sorting server-side keeps one implementation of the order rather
# than one per client. Replayed on reload via ``session.history``.
EVT_REVIEW_FINDINGS = "review.findings"

# Server → Client event. The user's **plan widget**: the whole current state of
# this session's work plan (doc/PLANNING.md §6). Emitted three times over a
# plan's life — when a ``planner: true`` sub-agent's result creates it, on every
# ``get_plan`` call, and on every ``plan_step_forward`` call — carrying
# ``created_by``, ``context``, the ordered ``tasks`` with their
# ``not_started``/``in_progress``/``done`` statuses, ``current_task`` and
# ``complete``, plus a ``reason`` of ``created``/``read``/``step`` so the widget
# can title itself.
#
# Unlike ``review.findings`` this is NOT user-only information — it is a user-only
# *rendering*. The model is told the same thing by the plan tool's own JSON
# result, which is where its copy comes from; this event exists so the human
# reads a widget instead of a tool payload. The marker (``type: "plan_state"``)
# still carries no ``role``, so the widget itself never enters any agent's
# message history and the two paths cannot feed each other.
#
# Statuses arrive **derived** server-side from the plan log — the client renders
# what it is given and never computes a status from a step count of its own.
# Replayed on reload via ``session.history``.
EVT_PLAN_STATE = "plan.state"

# Server → Client event. A planner returned a new plan while the live one still
# had unfinished tasks — the one hard failure in the planning feature
# (doc/PLANNING.md §4). Carries a single ``message``; the client renders it as a
# red ``<kodo_crit>`` callout, exactly like the stuck-agent criticals, and the
# session phase goes to ``stopped`` in the same breath. Persisted as a
# ``plan_conflict_critical`` marker so a reload still shows why the session ended.
EVT_PLAN_CONFLICT_CRITICAL = "plan.conflict_critical"

# Context-compaction events (in-place compaction of a top-level agent's main
# context; see runtime/_engine/_compaction.py + doc/STATE_AND_LIFECYCLE.md §4.5).
# Server → Client events.
# - context.stats   {current_tokens, limit_tokens, percent, can_compact,
#   subsession}: pushed on every state change and after each measured turn so
#   the WebView header can show the live context gauge and enable/disable its
#   "Compact now" button. ``subsession`` is {current_tokens, limit_tokens,
#   percent} for whichever sub-agent subsession is currently running (measured
#   against *its own* model's context window), or ``null`` while none is —
#   subsessions are never compacted, so it carries no ``can_compact``.
# - context.compacting {active}: brackets a compaction run so the WebView shows a
#   "Compacting context, please hold on" indicator with running dots.
# - context.compacted {summary_excerpt, tokens_before, tokens_after}: emitted once
#   a compaction completes, to drop a "Context compacted" divider into the feed.
EVT_CONTEXT_STATS = "context.stats"
EVT_CONTEXT_COMPACTING = "context.compacting"
EVT_CONTEXT_COMPACTED = "context.compacted"

# Server → Client event. Broadcasts one root's full CheckpointState
# (``{root, current_index, entries: [{sha, undone}]}``) so every tool-call card
# sharing that root can recompute its undo/redo + rollback/roll-forward
# eligibility in one pass. Pushed after any successful checkpoint.undo/redo/
# rollback/roll_forward (a single action can change every other entry's
# eligible action — see MSG_CHECKPOINT_ROLLBACK above), and *also* after a
# fresh mutating tool call's own commit (it advances current_index past every
# earlier entry on that root, so their "Rollback to this state" links would
# otherwise go stale).
EVT_CHECKPOINT_STATE = "checkpoint.state"

# Server → Client event. Fired just before every LLM request inside a turn's
# tool-use loop (i.e. once per round-trip, not once per turn) so the client can
# clear any leftover toolgen indicator and show an "awaiting" state before the
# first token arrives.
EVT_LLM_TURN_START = "llm.turn_start"

# Emitted by the LLM gateway while a session's LLM request is queued behind the
# serial local gate / a saturated cloud feed (``reason:"queued"``) or is being
# held back by 429 throttling (``reason:"throttled"`` with ``retry_in_seconds``).
# ``{waiting:false}`` clears the indicator. Owned entirely by the gateway.
EVT_LLM_WAITING = "llm.waiting"

# Server → Client event. Pushed after every LLM call: ``{cumulative_usd,
# cumulative_input_tokens, cumulative_input_tokens_uncached,
# cumulative_output_tokens, duration_seconds, last_call_tokens, model,
# breakdown}``. The four ``cumulative_*`` fields are combined across the main
# session and every subsession; the token trio (unlike ``cumulative_usd``)
# survives a session resume — see ``kodo.state.TransientStore.add_tokens``.
# ``last_call_tokens: null`` (via ``EngineEmitters.emit_usage_totals``) folds
# a *silent* call's cost/tokens — e.g. compaction's summarization turn, the
# web-search agent's tool loop — into the running total without appending a
# status row to the feed; the same method also pushes the current totals once
# on every ``hello`` (new session, resume, or reconnect) so a (re)connecting
# client isn't stuck showing stale/zeroed totals until the next real call.
EVT_USAGE_UPDATE = "usage.update"

# Server → Client event. Unsolicited runtime error not tied to a specific
# request (request-scoped failures reply with ``payload.error`` on the response
# instead). ``recoverable: false`` means the engine has halted for this
# session; the client surfaces only non-recoverable errors as a modal
# notification. A cloud 401 sends this (recoverable=false) right after
# EVT_API_KEY_REVOKE for the rejected vendor.
EVT_ERROR = "error"

# Server → Client event. Fired right after a Phase 2 "always allow" security
# rule is granted (doc/SECURITY_RULES_PLAN.md §2.4/§2.7) — the user's own
# record of what they just chose, distinct from the gated tool call's own
# card. ``{scope: "session" | "global", executable, subcommand}`` — the exact
# shape the permission prompt offered (``subcommand`` holds a resolved
# absolute path for a workspace-escape/path rule, same as ``rule_offer`` on
# ``prompt.permission``, §6.7). Also persisted as a ``security_rule_added``
# marker so it replays on reload (see ``EngineEmitters.emit_security_rule_added``).
EVT_SECURITY_RULE_ADDED = "security.rule_added"

# Server → Client event. One decision of the security expert about a
# ``run_command`` call (doc/COMMAND_SCREENING.md §9), sent for every verdict:
# ``{tool_call_id, command, stage, verdict, explanation, blocked, grants,
# permission, note, parts, ts}``. ``parts`` holds the "always allow" choices and
# is non-empty only for ``allow``. Also persisted as a ``security_review``
# marker, which replays on reload with the same fields and from which the server
# takes the rule of a later ``security.add_rule``.
EVT_SECURITY_REVIEW = "security.review"

# Server → Client event. Fired right after any watchdog detector
# (doc/STUCK_DETECTION.md) injects a course-correction — an ordinary stall
# nudge, the missing-``return_result`` reminder, or either mid-stream
# detector below (§2.7/§2.9/§2.10) — immediately in most cases, or once the
# user answers "unstick" on a ``prompt.stuck_alert`` for the deferred
# top-level agent stall path. The nudge itself is a real ``user``- or
# ``assistant``-role turn the agent responds to/reads back (so the live token
# stream that follows makes sense), but the client never typed it and has no
# local echo, so this event carries what to show instead of the raw
# instruction text: ``{ui_text, reasons: [str, ...], mode: "auto" | "manual",
# source: "stall" | "missing_return_result" | "cyclic_thinking" |
# "think_in_tool_call" | "tool_call_cyclic"}``. ``source`` is what the client
# uses to decide whether replaying this also needs to flush a live
# mid-stream buffer (thinking/toolgen) — see ``kodo-vsix``'s reducer. Also
# persisted as a ``nudge``-kind message (not a bare marker — it must
# round-trip into the live LLM context too) so it replays on reload the same
# way (see ``HistoryProjector._message_to_entries``). Replaces the former
# ``agent.unstuck_nudge``/``agent.cyclic_thinking_notice`` pair — unified
# 2026-08-03 since both carried the exact same ``{llm_text via content,
# ui_text via detail}`` shape under different names; old ``session.jsonl``
# files with the legacy ``kind``s still replay (see ``_history.py``).
EVT_NUDGE = "agent.nudge"

# Server → Client event. Fired when a top-level agent turn stalls for the
# *second* consecutive time since its last real response — the first stall
# already got one nudge (``EVT_NUDGE``), and stalling again right after
# means nudging is not working. Unlike the nudge, this ends the turn instead
# of retrying or asking again: ``{message}`` is a single user-facing sentence
# explaining what happened, client-only (never fed back to the LLM). Also
# persisted as an ``agent_stuck_critical`` marker so it replays on reload,
# mirroring ``EVT_ERROR``/``EngineEmitters.emit_error``.
EVT_AGENT_STUCK_CRITICAL = "agent.stuck_critical"

# Server → Client event. Fired when the mid-stream cyclic-thinking detector
# (kodo.runtime._cyclic_thinking, doc/STUCK_DETECTION.md §2.7) catches a
# thinking block degenerating into a repetition loop and aborts the stream
# (the first such hit since the top-level agent's last real response, or a
# sub-agent's Nth inline retry). Ends the turn instead of retrying again:
# ``{message}`` is a single user-facing sentence, client-only (never fed back
# to the LLM). Also persisted as an ``agent_cyclic_thinking_critical`` marker
# so it replays on reload, mirroring ``EVT_AGENT_STUCK_CRITICAL`` — kept as a
# distinct event (not reusing that one) since the root cause and message are
# different.
EVT_AGENT_CYCLIC_THINKING_CRITICAL = "agent.cyclic_thinking_critical"

# Server → Client event. Fired when the mid-stream think-in-tool-call
# detector (kodo.runtime._think_tag_guard, doc/STUCK_DETECTION.md §2.9)
# catches a literal ``<think>`` tag inside tool-call arguments for the
# *second* consecutive time since the top-level agent's last real response.
# Same client-only, turn-ending shape as ``EVT_AGENT_STUCK_CRITICAL``.
# Persisted as an ``agent_think_in_tool_call_critical`` marker.
EVT_AGENT_THINK_IN_TOOL_CALL_CRITICAL = "agent.think_in_tool_call_critical"

# Server → Client event. Fired when the mid-stream tool-call-argument
# cyclic detector (doc/STUCK_DETECTION.md §2.10) catches a repetition loop
# inside tool-call arguments for the *second* consecutive time since the
# top-level agent's last real response. Same client-only, turn-ending shape as
# ``EVT_AGENT_STUCK_CRITICAL``. Persisted as an
# ``agent_tool_call_cyclic_critical`` marker.
EVT_AGENT_TOOL_CALL_CYCLIC_CRITICAL = "agent.tool_call_cyclic_critical"

# Server → Client events. Drive the sidebar's llama.cpp/model controls only —
# no workflow meaning. ``llamacpp.install.progress`` streams ``{percent,
# message}`` for the llama.cpp binary install; ``percent == -1`` signals
# failure (``message`` carries why). There is no ``local_llm.*`` download
# progress event any more — kodo-vsix polls ``manager-state.json`` off disk
# instead (see the comment above ``MSG_LOCAL_LLM_INSTALL``).  ``llama.state``
# reports ``{running, model, port?}`` or ``{running: false, error}`` whenever
# the local server starts, stops, or fails — including an auto-start
# triggered mid-prompt by a local-model dispatch, which is why it can arrive
# on a *session* connection instead of the control connection (see
# ``onLlamaState`` in kodo-vsix), not only after explicit
# ``llama.start``/``llama.stop``.
EVT_LLAMACPP_INSTALL_PROGRESS = "llamacpp.install.progress"
# Same ``{percent, message, up_to_date?}`` shape, for ``ds4.install``.
EVT_DS4_INSTALL_PROGRESS = "ds4.install.progress"
EVT_LLAMA_STATE = "llama.state"

# Server → Client event. Sent once after every ``local_llm.*``/
# ``llama_server_override.*`` mutation (add/install/uninstall/remove/
# override), on the same connection that issued the request — mirrors
# ``llama.state``'s single-connection-reply shape rather than a broadcast.
# ``install``/``resume`` send it *twice*: an immediate kickoff reply, then one
# more from ``_run_background_download`` once the transfer thread actually
# finishes (success or failure) — see doc/LOCAL_MODEL_MANAGER.md §11. The
# kickoff reply is sent before the background task is even created so the two
# can't race each other onto the wire out of order.
# Payload: ``{local_registry: [...], llama_server_override_path}`` — the full
# merged registry (hardcoded + custom, each with ``installed``) so the webview
# can just replace its whole card list rather than patching it. Each entry in
# ``local_registry`` also carries its launch configuration (doc/LLM_REGISTRY.md
# §4.6): ``knobs: [knob_id, ...]`` (ids into the payload-level ``knob_defs``
# table, which carries each definition exactly once rather than repeating it on
# all 82 entries), ``knob_selections: {knob_id: selection}`` (resolved, never
# sparse — every knob the entry offers has an entry), ``default_profile_args``
# (what those selections currently resolve to, so the client can show the
# effective context size without a round trip), ``profiles: [...]`` (the
# user-defined ones, each ``{id, name, description, llama_args}``) and
# ``active_profile`` (a profile id, or ``""`` for the Default profile).
EVT_LOCAL_LLM_REGISTRY_STATE = "local_llm.registry_state"

# Server → Client event. Reply to MSG_LOCAL_LLM_CHECK_UPDATES, sent once the
# background ETag scan of every requested name finishes. Payload:
# ``{updatable: [name, ...]}`` — just the subset with a remote GGUF that no
# longer matches the locally-recorded ETag, not a full registry snapshot (the
# webview already has one; this only adds the "which of these are stale"
# fact). An empty list is still sent (not omitted) so a webview that showed a
# stale "updates available" banner from a previous scan clears it once a
# fresh scan comes back clean.
EVT_LOCAL_LLM_UPDATES_AVAILABLE = "local_llm.updates_available"

# Server → Client event. Pushed when the engine itself disables Autonomous mode
# (the Guide's ``disable_autonomous_mode`` tool) — as opposed to a user toggle
# via ``mode.set``. Clears both the selected and per-turn-frozen effective
# values immediately (an in-session engine decision takes effect right away,
# unlike a user flip which waits for the next prompt) and accompanies a fresh
# EVT_STATE carrying the same. Client also shows an informational toast and
# unlocks Edit/Command Control back to the user's selection.
EVT_AUTONOMOUS_CHANGED = "autonomous.changed"

# Server → Client events. The session's display name, generated once from the
# first prompt by the local CPU summarizer in kodo.titling (fired in the
# background by SessionTitler, never blocking the main turn) and persisted to
# ``meta.json``. ``session.naming`` brackets that background call
# (``active: true/false``) so the client can show a "Naming session …"
# indicator instead of an unexplained pause; ``session.name`` carries the
# result, and is replayed on every ``hello.ack`` with the current name
# (default ``"Unnamed Session"``) then pushed again once titling completes.
# Client renames the editor tab and the session header.
EVT_SESSION_NAME = "session.name"
EVT_SESSION_NAMING = "session.naming"

# Server → Client event. Fired once per brand-new session (never for a
# resumed one), shortly after ``hello.ack`` — a short, varied opening
# greeting written by the local titler llama-server
# (``kodo.titling.generate_greeting``, background call fired from
# ``runtime._engine._greeting.SessionGreeter``, never blocking the handshake
# itself), or a fixed default line if the titler isn't up. Replaces the
# WebView's own previously-hardcoded empty-state placeholder. ``{text}``.
# Also persisted as a ``greeting`` marker (see
# ``EngineEmitters.emit_greeting``) so it replays via ``session.history`` on
# reload — the client always sees it again after a restart — but, being a
# marker (no ``role`` key), it is never read back by
# ``HistoryProjector.load_main_messages`` into the live LLM context: the
# coding agent itself never sees its own greeting.
EVT_SESSION_GREETING = "session.greeting"

# Server → Client event. What changed in the session's parameters since its
# previous prompt — the LLM, the top-level agent, Mode, Edit/Tool Control,
# Thinking, the local profile, llama-server flags, sampling overrides and the
# cloud tier snapshot — pushed right before the prompt's turn starts
# (doc/SESSION_LLM_BINDING.md §4). ``{first: bool, changes: [{param, label,
# from, to, [from_<k>, to_<k>]}]}``; ``first`` marks a session's first prompt
# ("Started on …", listing every non-default parameter). Persisted as a
# ``session_params`` marker so it replays via ``session.history``; never part
# of the LLM context.
EVT_SESSION_PARAMS = "session.params"

# Server → Client event. One agent review, posted by the engine when Agent
# Review (``kodo_agent_review``) calls ``report_agent_review``
# (doc/AGENT_BUILDER.md §5.3): ``{text}``, Markdown holding one
# ``<kodo_warn>`` per concern and a closing ``<kodo>`` (passed) or
# ``<kodo_info>`` (concerns) summary. Persisted as an ``agent_review`` marker
# so it replays via ``session.history``; never part of the LLM context. When
# the review holds concerns, the engine then fires a ``prompt.question`` with
# ``tool_call_id`` ``agent-handoff-<id>`` asking whether to open Agent Builder.
EVT_AGENT_REVIEW = "agent_review.report"

# Server → Client event. The user said yes to that question: open a new,
# interactive session on agent ``name`` and submit ``prompt`` as its first
# prompt (doc/AGENT_BUILDER.md §5.3). ``{name, prompt}``. Live only, never
# persisted or replayed — the answer itself is persisted, as an
# ``agent_handoff`` marker, so the question is never asked twice.
EVT_AGENT_HANDOFF = "agent.handoff"

# Server → Client event. One finished trial of a benchmark session's run
# (doc/BENCHMARK_SESSIONS.md §4.3): ``{trial, task, arm, reward, seconds,
# exceptions, finished, total}`` — ``total`` is ``null`` until Harbor has
# written the job's trial count. Persisted as a ``harbor_trial`` marker so it
# replays via ``session.history``.
EVT_HARBOR_TRIAL = "harbor.trial"

# Server → Client event. A benchmark session's run ended:
# ``{outcome, exit_code, summary_markdown, detail, job_dir, log_path}`` with
# ``outcome`` one of ``completed`` · ``failed`` · ``stopped`` ·
# ``interrupted``. ``detail`` holds the end of the run's log when it failed.
# Persisted as a ``harbor_finished`` marker.
EVT_HARBOR_FINISHED = "harbor.finished"

# Server → Client event. What the Kodo agent did in a benchmark session's
# trials (doc/BENCHMARK_SESSIONS.md §4.8): the events ``kodo-headless`` writes
# to each trial's ``kodo.jsonl`` (doc/HEADLESS.md §2.1), one log at a time:
# ``{trial, log, step, started, first, events, prompt}``. ``first`` is the
# position of ``events[0]`` in the log, so the client places events by
# position, and a repeat is harmless. ``prompt`` is the step's instruction,
# once per log, else ``None``. Pushed while the run is going and a window is attached,
# and in full for every log after ``session.history`` on each ``hello``. Never
# persisted: the job directory is the record.
EVT_HARBOR_ACTIVITY = "harbor.activity"

# Subsession (sub-agent takeover) boundaries — drive the WebView feed dividers
# ("Narrative Author subagent took over from Kōdo" / "Kōdo resumed").
EVT_SUBSESSION_STARTED = "subsession.started"
EVT_SUBSESSION_ENDED = "subsession.ended"

# A submitted prompt carried file attachments that the server has now stored in
# the session. Emitted right after the user message is persisted so the live
# WebView can render clickable chips on the just-sent bubble pointing at the
# stored copies. Payload: ``{attachments: [{name, path}]}`` (``path`` absolute).
EVT_USER_ATTACHMENTS = "user.attachments"

# The engine attached the headers of agent notes to a submitted prompt
# (``notes.delivery: match_prompt``, doc/NOTES.md §6.2). Emitted after the user
# message is persisted, and only when there is at least one note. Payload:
# ``{notes: [{name, category, scope: "global"|"project", path}]}`` (``path``
# absolute). The client shows them as chips on the just-sent bubble.
EVT_USER_NOTES = "user.notes"
