# Kodo — State, Persistence, and Lifecycle

> Status: draft for review. Reference: [DESIGN.md](DESIGN.md), [REQUIREMENTS.md](REQUIREMENTS.md).

> **Singleton lifecycle update (2026-06-21).** The server is a machine-wide
> **singleton** rooted at the global `~/.kodo` (the per-workspace `.kodo-workspace`
> is gone; sessions/logs/settings live under `~/.kodo`). It advertises itself via
> the `~/.kodo/kodo-server` **discovery file** (`{pid, port}`; since 2026-10-07
> also `state` — see the attach-race update below). On start it
> `sys.exit(1)` if an existing file's **PID is alive OR its port is busy**,
> otherwise it deletes the stale file and claims it. The VS Code launcher mirrors
> this: it reuses a live server (port busy / pid alive) and only spawns when the
> file is absent or stale; a lost launch race (server exit 1) is expected and the
> client just connects to the winner. The singleton **self-reaps** ~5 s
> (`_IDLE_SHUTDOWN_SECONDS` in `kodo.server.__main__`) after the last window
> disconnects (and removes the discovery file) — unless a turn is still
> mid-flight (any engine in phase `running`), in which case the reap is
> deferred another grace period so a reloading window can reconnect and resume
> the live turn. **GPU release is decoupled from that grace period**: the
> moment the last window disconnects, `ConnectionRegistry` also fires an
> immediate (no-grace) hook — wired in `kodo.server._app.create_app` via
> `set_gpu_release_hook` — that stops the active `LlamaServer` right away (same
> "unless a turn is mid-flight" guard), so the model's GPU memory is freed
> without waiting on the lightweight process-teardown grace window. Per-window
> ownership and the disconnect grace window are covered in
> [SESSIONS.md](SESSIONS.md); cross-session LLM scheduling in
> [LLM_GATEWAY.md](LLM_GATEWAY.md).
>
> **Client-requested shutdown (2026-08-10).** Self-reaping is no longer the
> only way the singleton stops: the `server.shutdown` command
> ([WS_PROTOCOL.md §7.6g](WS_PROTOCOL.md)) triggers the same graceful stop
> path on demand, and takes both llama-servers with it through the ordinary
> `on_shutdown` teardown. It exists for one caller — kodo-vsix upgrading
> `py-kodo` in `~/.kodo/venv` after an extension auto-update, which cannot
> proceed while a server is running Python out of that venv (on Windows it
> holds OS-level locks on the files uv must replace). It is unconditional: it
> does not wait for other windows or for in-flight turns, since deferring
> means an extension that never manages to update its backend. Windows whose
> server vanished under them reconnect to the freshly launched one via the
> normal reconnect path.
>
> **Attach-race hardening (2026-10-07).** Closing VS Code and reopening it
> within the ~5 s idle grace used to end in a needless `~/.kodo/venv` rebuild:
> the launcher's TCP probe found the old server alive, decided to reuse it,
> and the server self-reaped before the control WebSocket connected. Nothing
> then relaunched it, so the client burned its 10 × 2 s reconnect budget and
> the only remedy left was the rebuild, which "worked" because it relaunched.
> The fix spans both repos:
>
> - **Discovery `state`** — `"starting"` (claimed with an exclusive create,
>   port not bound yet) → `"serving"` (after bind) → `"stopping"` (written at
>   the shutdown commit, *before* teardown). `kodo.server.__main__._serve`
>   routes every stop path (idle reap, `server.shutdown`, SIGTERM/SIGINT)
>   through one callback that calls `ConnectionRegistry.begin_shutdown()`,
>   then `Lifecycle.mark_stopping()`, then sets the stop event.
> - **Server start-up handoff** — `Lifecycle.check_and_write` waits up to
>   `handoff_timeout` (30 s) for a `"stopping"` predecessor to exit instead of
>   `sys.exit(1)`. `"serving"` with a free port means the PID was recycled, so
>   the file is stale. A file with no `state` (an older server) is judged by
>   PID/port as before.
> - **Refuse during stop** — after `begin_shutdown()`, `run_ws` answers new
>   upgrades with HTTP 503 and `X-Kodo-Server-State: stopping`. A connection
>   is counted *before* `ws.prepare()`, so the reap cannot fire between a
>   client seeing "open" and the server counting it.
> - **Close sockets on shutdown** — `ConnectionRegistry.close_connections`
>   (first `on_shutdown` hook) closes every socket with 1001 (going away).
>   Without it, aiohttp's `runner.cleanup()` waited about a minute (its
>   shutdown timeout) on each open WebSocket handler, holding the port and
>   PID. That was long enough to defeat the vsix upgrade path's 20 s + 5 s
>   exit wait.
> - **Client (kodo-vsix `server-attach-policy.ts`)** — `decideAttach` mirrors
>   the rules above: reuse, `await-exit` for `"stopping"`, or spawn. A reused
>   server is connected to immediately (the 1.5 s delay only applies after a
>   spawn). If the control connection fails because a server the window *had*
>   (connected to, or decided to reuse) is gone, the window relaunches it for
>   free. A genuine start failure escalates: retry after 3 s, then rebuild the
>   venv, then show the error dialog. Once a `WsClient` has connected it never
>   gives up (backoff capped at 10 s), and session tabs are kicked to
>   reconnect whenever the control connection opens.
>
> **Missing-prerequisite preflight (2026-11-03).** The server `sys.exit(1)`s at
> start-up when `git` is not on PATH (`_check_git_on_path`), and Amazon Linux
> 2/2023 ships without git. On a fresh Remote-SSH host that exit looked like
> any other start failure: the reconnect budget ran out, the venv was rebuilt,
> and the final modal blamed the Python environment. The only line naming the
> cause was in `server.out.log`. kodo-vsix now checks first
> (`prerequisites.ts`, called by `ServerLauncher.launch` on the spawn path,
> before any uv/venv work). The lookup mirrors `shutil.which`: a PATH scan,
> never running `git`, because the macOS `/usr/bin/git` stub opens the
> Command Line Tools installer when run. A miss throws
> `MissingPrerequisiteError`. `launchKodoServer` routes it *around*
> `handleServerStartFailure`, so it does not count as a failure and does not
> retry or rebuild. It shows a non-modal error naming the host and the
> OS-specific install command, with a **Retry** button that relaunches.

This document covers how Kodo represents, persists, and recovers state across cold starts, interruptions, and normal operation. It assumes the file-native model from [CLAUDE.md](../CLAUDE.md) — sub-agents read and write the project's **real files** directly via `filesystem`/`edit_file`/`create_file`/`create_directory`/`read_file`; a per-file, append-only `.jsonl` evolution log (`kodo.guided_state`) tracks each document's revision/review history, with status always derived from the last line.

> **Formerly two checkpoint mechanisms existed; now there is one.** Guided mode
> used to run its own artifact-promotion mirror, separate from the generic
> mechanism that commits the real project tree after every file-mutating tool
> call. That bespoke Guided mirror is gone — Guided mode now drives the same
> generic shadow-git mirror (`kodo/mirror/ShadowMirror` +
> `runtime/_checkpoints.RootMirrorManager`) Problem Solver always has, in both
> workflow modes. See [INTERNALS.md §7/§10b/§12.1](INTERNALS.md) for the
> mechanism.

---

## 1. Directory layout

Kodo owns one directory per project:

```
<project>/
├── specs/                    ← user files (user's VCS); agents choose their own paths/names
├── src/                      ← user files (user's VCS)
├── test/                     ← user files (user's VCS)
└── .kodo/                    ← Kodo-owned, gitignored from user's VCS
    ├── checkpoints/          ← the shadow-git mirror (real GIT_DIR/GIT_WORK_TREE split
    │   └── .git/                over the real project tree; both workflow modes)
    ├── guided_dev_state/     ← per-document .jsonl evolution logs (mirrors specs/src/test)
    │   ├── specs/<...>.jsonl
    │   ├── src/<...>.jsonl
    │   └── test/<...>.jsonl
    ├── sessions/             ← session state and LLM audit logs
    │   ├── <posix-timestamp>/         ← one directory per Guide session
    │   │   ├── meta.json              ← session_name, created_at
    │   │   ├── transient.json         ← mutable: stage, last_prompt, autonomous
    │   │   ├── session.jsonl          ← append-only Guide LLM context
    │   │   ├── agents/                ← per-sub-agent invocation JSONL call logs
    │   │   ├── findings/              ← the author/critic findings backlog, one
    │   │   │                            .jsonl per reviewed document, keyed by its
    │   │   │                            logical path (doc/FINDINGS.md)
    │   │   └── subsessions/           ← one JSONL per sub-agent invocation (UUID)
    └── guide.session  ← marker file: current Guide session_id
```

`specs/`, `src/`, and `test/` belong to the user. The user's VCS (git, perforce, whatever) tracks them. Agents write to them directly, with no fixed naming convention — they choose paths that match the project's existing structure.

`.kodo/` belongs entirely to Kodo. Kodo SHOULD write `.kodo/` into `.gitignore` on first run; if the user uses a non-git VCS the same exclusion pattern applies in their tool. The shadow-git mirror's own `info/exclude` already excludes `.kodo/` unconditionally — this is *why* `guided_dev_state/*.jsonl` is never committed by the same mirror that commits the real document changes: "only the author's changes are tracked by git" falls out of an existing exclusion rule, not new logic.

One project per VS Code workspace. Bootstrap looks for a single `.kodo/` at the workspace root.

### 1.1 Document tracking — no fixed placement, no in-memory index

There is no artifact type → directory mapping anymore, and no toolchain-driven file naming. An author chooses any path under `specs/`, `src/`, or `test/` — the only constraint is the existing project-root traversal guard every native file tool already enforces. A path outside those three roots is simply untracked: no `.jsonl` log applies to it.

**Path mapping (`kodo.guided_state.shadow_path`):** `<root>/specs/foo/bar.md` → `<root>/.kodo/guided_dev_state/specs/foo/bar.md.jsonl` (`src/`, `test/` analogously) — a pure, deterministic function of the real path, computed on demand. There is no registry, no component-display-name mapping, nothing to parse out of a document's content to determine where another document should live.

**The four jsonl entry types** (one append-only line each; full schemas in `kodo.guided_state._records`):

1. **`new_revision`** — engine-written, immediately after a `filesystem`/`edit_file`/`create_file`/`create_directory` call's checkpoint commit lands under a tracked root. Carries `commit_hash`, `author` (the agent name), `tool`, and `workflow: "guided"|"problem_solving"`. Fired in **both** workflow modes whenever the touched path is tracked under the *bound* project — a Problem-Solver edit of a tracked file is recorded too, so the Guide can reconcile state once Guided mode resumes. This is the only entry type Problem Solver ever produces.
2. **`review_result`** — engine-written only, never via a dispatched tool: the user's `decision: "approve"|"reject"` from the interactive document-review gate, plus `comment`.
3. **`accepted`** — engine-written only: the final marker. `commit_hash` is **copied from the immediately preceding `new_revision`** — acceptance never produces a new commit.

**There is no `feedback` entry any more.** A critic's verdict used to land here as `{accept, concerns}`; concerns became **findings** — identified, stateful, and stored per *session* (§1.2, doc/FINDINGS.md) — so this project-scoped log carries no review content at all. A legacy `feedback` line written by an older build is ignored rather than interpreted.

### 1.2 Findings — the session-scoped review backlog

A **finding** is one defect a critic raised against one document, with a stable `id` and a state of `outstanding` or `fixed`. Findings live under the **session**, not the project: `~/.kodo/sessions/<id>/findings/<logical document path>.jsonl`. Two sessions may review the same tree under different models and settings, so a backlog is a fact about a session's review rather than about the project — the explicit consequence being that a document reviewed in session A shows **no outstanding findings** in session B. What crosses sessions is the document's own evolution log above.

Two append-only entry types, replayed in order (`kodo.findings`, doc/FINDINGS.md §2): a **`finding`** line (first one for an id creates it, later ones patch it — omitted fields are unchanged, and a finding no round mentions is untouched) and a **`review_round`** line closing each critic round with its `outstanding`/`opened`/`closed` counters.

**Status derivation** is therefore a merge of both stores, implemented once in `kodo.tools.document_status()`:

| Document log's last entry | Findings backlog | Status |
|---|---|---|
| `accepted` | — | `accepted` |
| `review_result`, `decision: approve` | — | `pending_acceptance` (transient — the engine writes `accepted` in the same flow) |
| `review_result`, `decision: reject` | — | `needs_revision` |
| `new_revision` / nothing | anything outstanding | `needs_revision` |
| `new_revision` / nothing | nothing outstanding, and a `review_round` newer than the last `new_revision` | `pending_acceptance` |
| `new_revision` / nothing | nothing outstanding, no review since the last revision | `pending_review` |

The last two rows are what distinguishes *not yet reviewed* from *reviewed clean* — the one question the retired `feedback` entry used to answer. Both logs timestamp every line in ISO-8601 UTC from the same process, so the comparison is a plain string compare.

No file outside those entry types ever has a status query answered — `read_document_state`/`scan_tracked_files` simply find nothing for an untracked path.

---

## 2. No project index — status is read on demand

There is **no `ProjectIndex`, no in-memory catalog, and nothing reconstructed at
bootstrap.** Every query about a document's state — `guided_dev_status` (the
Guide's tool), the author/critic loop's status read, the interactive
review gate — reads that one document's logs fresh, every time. This
replaced the artifact system's `Workspace`/`ProjectIndex` entirely; there is no
successor class hierarchy to learn, just the plain functions in
`kodo.guided_state` (§1.1).

**`guided_dev_status`** (`kodo.guided_state.scan_tracked_files` +
`kodo.tools.document_status`) is the closest analogue to the old per-component
"frontier" query: it walks `.kodo/guided_dev_state/`, merges each document's log
with this session's findings backlog for it (§1.2), and returns
`{path, status, last_event}` for every tracked document, derived fresh every
call. It is the **only** read view the Guide consults to decide what to schedule
next, and it is Guided-mode only — the tool errors if called from Problem Solver.

The author/critic pair's own read view is a *different* tool, `get_findings`,
which is auto-scoped to the one document under review and never reaches the
Guide (doc/FINDINGS.md §3).

There is no separate "requirements coverage" or "artifact lineage" view
anymore. Traceability (which requirement a document satisfies, which revision
superseded which) was an explicit scope cut when the artifact index was
removed — paths and jsonl history are the only record kept; nothing is
reimplemented to replace the old `requirement_ids`/`supersedes` bookkeeping.

---

## 3. Cold start — nothing to rebuild

There is no bootstrap phase for project state. There is no longer a
project-binding step at all (WS_PROTOCOL.md §7.1c) — a bound root's
`.kodo/` with a starter `kodo.md` is scaffolded lazily on first checkpoint
commit, or the whole layout by `scaffold_new_project`, same as Problem Solver
always worked. `kodo.md` is not project state: it holds the user's standing
instructions, which the engine reads at each user prompt (NOTES.md §3). The shadow-git mirror
(`RootMirrorManager`) lazily scaffolds itself the first time a mutating tool
touches a given root — not upfront, not for every root, and identically in
both workflow modes.

The **workspace-tier** session location (which Guide session to resume) is
unrelated to any of this and still runs: `locate_guide_session` reads the
`.kodo/guide.session` marker and either resumes the named session directory or
mints a fresh one. See §4 for what that session itself persists.

The only thing a project's documents "recover" on a cold start is implicit:
their `.jsonl` logs are still sitting on disk, so the very first
`guided_dev_status` call after restart reports exactly the state they were
last left in — there is nothing to rebuild because nothing was ever held only
in memory.

---

## 4. Session persistence

Every sub-agent invocation runs inside a *session*. A session is a sequence of messages exchanged with one LLM, identified by a UUID assigned at invocation time. The Guide's session uses the same shape and the same on-disk format as any leaf sub-agent's session — the only differences are its scope (project-lifetime) and its tool list (the larger Guide surface).

### 4.1 What is persisted

**Guide session** — persisted as a directory at `<project>/.kodo/sessions/<posix-timestamp>/` containing:

- `meta.json` — `session_name` and `created_at` (written once at session creation).
- `transient.json` — mutable runtime state (`stage`, `last_prompt`, `autonomous`, `workspace_folders`/`workspace_locked_paths`); overwritten in place on each state change.
- `session.jsonl` — append-only LLM context: every message (`role`, `content`) exchanged with the top-level agent, interleaved with subsession start/end markers. A user line holds the prompt as typed; what was added to it for the model sits beside it, in `attachments` and in `notes` (`{block, refs}`, NOTES.md §6.2), and `load_main_messages` puts the message together again from those, without reading the notes.
- `agents/` — one JSONL call log per sub-agent invocation.
- `subsessions/` — one isolated JSONL transcript per sub-agent invocation (UUID-keyed); the sub-agent's own message history, separate from the main session log.

A session log is the complete record of one agent's conversation: system prompt, task message, every model response, every tool call, every tool result. Replaying the log in order reconstructs the exact message array the engine would send on the next API call.

### 4.2 Append-before-respond invariant

The engine appends to the session log *before* it acts on the message it just received from the model. Concretely:

1. Model returns a response containing tool calls.
2. Engine writes the model's response to the session log.
3. Engine executes the tool(s) and collects results.
4. Engine writes each tool result to the session log.
5. Engine sends the next API call (with the appended messages).

Step 2 is flushed to disk **before every tool dispatch** (not only sub-agent spawns): `_run_agent_turn`'s `_flush()` runs once before the tool batch and again after the results land. So the persisted transcript never trails an in-flight tool call, and even a tool whose *own* side effect interrupts the process — e.g. `scaffold_new_project` firing the now-retired `workspace.add_folder`, which reloaded the VS Code window into a multi-root workspace — has its `tool_use` already on disk when the client reconnects (previously the reload could race ahead of the flush and the whole in-flight turn was lost from the replayed history). The added latency is negligible next to the LLM round-trip the flush is nested inside.

A crash at any point between steps 1 and 5 therefore leaves the session log either at step 2 (model response logged, tool result missing) or at step 4 (both logged, next call not yet issued). Both states are recoverable: resume reads the log, and either resolves the partial-tool-call state (§4.4) or sends the next API call directly.

### 4.3 Resume on cold start

For an interrupted main turn — the last persisted message is an assistant message with a `tool_use` block and no matching `tool_result` — the engine rebuilds a replay ledger from the markers recorded after that point (`_build_replay_ledger`): a subsession paired with a `subsession_end` marker is `completed` and its stored structured result is reused verbatim; the one unpaired (active) subsession is rehydrated from its own log and driven to completion live. Once every pending tool call is resolved (§4.4), the engine appends the tool results and continues the interrupted turn.

The model receives the same context it had before the crash. From its perspective the session continues uninterrupted. There is no artifact-index reconciliation step in this path anymore — a sub-agent's output is whatever it returned via `return_result`, or a bare `{schema_compliance: False}` fallback if it never called it.

### 4.4 Tool-call resolution on resume

Because every tool now flushes its `tool_use` before dispatch, a dangling call on resume may be *any* tool, not just a sub-agent spawn. The engine resolves each pending call by kind (`_resume_main_turn`):

- **Sub-agent spawns** (`run_subagent`, in any `run_subagent_<name>` form) are re-dispatched through the replay ledger (§4.3). This is safe because the ledger returns a completed subsession's stored result rather than re-running it, and only the single active subsession is driven live.
- **`ask_user`** is re-dispatched for real: its only "side effect" is asking the present user, so the question batch is re-fired and answered from scratch. Nothing the user had entered before the crash is stored anywhere, so there is nothing to restore — this is the designed behaviour, not a gap.
- **Every other tool** (`filesystem`, `edit_file`, `create_file`, `create_directory`, `run_command`, read-only tools, …) is **not** re-executed. Its side effects may already have landed before the interruption and there is no per-tool dedup ledger to reconcile against, so re-running could duplicate a shell command or a file write. Instead the engine synthesizes a stand-in `tool_result` — an `error` envelope keyed to the original `tool_use_id` (`_interrupted_tool_result`) — telling the model the call did not complete and was not retried, so the transcript stays well-formed and the model can decide whether to re-issue it. The failure envelope reads back as a failure via `tool_result_succeeded` and renders with a failure badge.

Resume fires whenever a dangling `tool_use` is present, independent of whether a project is bound (the project bind still happens first when one was persisted, since sub-agent-spawn replay and checkpointing need its layout).

### 4.5 Context compaction

A top-level agent (the Guide, or the Problem Solver — they share one agent-agnostic main message history, `_main_messages`) may run for arbitrarily long. After **every** top-level agent turn the engine measures the live context in tokens (the just-finished call's `input + cache_read + cache_write + output` ≈ what the next call will carry) and pushes it to the client as `context.stats` (WS_PROTOCOL.md §5). The limit is the **current model's context window** — the per-model `context_window` in the cloud model catalog (CLOUD_CATALOG.md) or `kodo/llms/local_registry/` (see LLM_REGISTRY.md), resolved via `kodo.llms.get_context_window` for the top-level agent model selected in settings (`ContextCompactor.context_limit`; *not* a global setting — see SETTINGS.md §2.3). Once that measure reaches **90%** of the window the engine compacts **in place** — it does **not** rotate to a new session:

1. **Trigger.** Auto-compaction runs at the end of the turn (after the LLM has responded and the session is `awaiting_user`). The user may also trigger it manually at any idle moment via the header's **Compact now** button, which sends `compact.now`; both paths funnel through the single-consumer worker queue, so compaction never races a live turn or a tool call.
2. **Condense.** The engine runs the **`kodo_compactor`** sub-agent (tool-less, single-shot; `subagents/subagent_kodo_compactor.md`) directly, never via `run_subagent` (session titling used to work the same way; it is now `kodo.titling`, a local model with no sub-agent spec at all — see SESSIONS.md). The current `_main_messages` are flattened to a plain-text transcript by `render_transcript` and handed to it as one user message. The call streams nothing to the feed; only its USD cost is folded into the running total. What comes back is **not a briefing** — it is the same transcript, shorter (see "The compaction contract" below).
3. **Mark + reset.** A `compaction` marker — `{type, summary, reason, tokens_before, tokens_after, ts}` — is appended to `session.jsonl`. The live `_main_messages` is then reset to a **single** synthetic user message wrapping that summary, and the gauge is reseeded from a char-based estimate until the next real turn supplies a measured count.
4. **Surface.** The engine emits `context.compacting {active}` to bracket the run (the WebView shows a "Compacting context, please hold on" indicator with running dots) and, on completion, `context.compacted {summary_excerpt, summary, tokens_before, tokens_after}` so a clickable "✦ Context compacted" divider drops into the feed; expanding it reveals the full `summary` (the exact post-compaction context), styled like a thinking block.

**The compaction contract.** The compactor produces a **condensed transcript**, not a briefing — the same conversation, same turns, same order, fewer words. The rules it works to (`subagent_kodo_compactor.md`) are:

- **No fact is ever removed.** Every data point in the input survives into the output — paths, identifiers, line numbers, versions, error text, test names and outcomes, values read from files, answers the user gave. Compaction shortens *how much text it takes to say something*, never *how much is said*. When a passage cannot be shortened without losing a fact, it is copied through unchanged. Notably, this is what now guarantees the old prompt's mandatory "Files changed" section: every file created/edited/moved/deleted stays in the output by exact path, so the resumed agent never re-edits, re-creates, or undoes its own work — it is just carried inline in the turn that did it rather than hoisted into a section.
- **Only four things may go:** duplicates (a file read three times keeps its current content once), superseded state (a pre-edit read collapses into the current state plus what changed), mechanical clutter (call/argument boilerplate, banners, progress lines, decoration, narration), and empty failures (a typo'd path, a transient error that a retry fixed). A failure that *taught* something — a missing dependency, a real assertion failure, a denied permission — is a fact and stays.
- **Turn structure is preserved.** `## USER` blocks are copied **verbatim** and are the only turn boundaries; tool calls are not. Everything between two user prompts collapses into a single `## ASSISTANT` block with the tool results folded in.
- **Thinking is distilled, not dropped.** `[thinking]` blocks are the one place the compactor genuinely rewrites: it keeps every insight, decision, **rejected alternative with its reason**, change of course, and mistake-plus-correction, and discards the wandering and re-derivation. Losing a rejection makes the agent re-propose an idea it already ruled out; losing a correction makes it look like the agent was never wrong, and it repeats the mistake.

**Why the output is self-similar.** A compaction's output becomes the input to the *next* compaction, so the output is deliberately shaped like its input. `render_transcript` labels the leading block `## PRIOR COMPACTED CONTEXT` (matched by `_COMPACTION_PREAMBLE`, which `compaction_context_message` wrote) rather than `## USER`, and the compactor splices it onto the front of the new output and re-condenses it. If it were labelled `## USER`, the verbatim rule would pin the whole prior context word-for-word into every future compaction and the floor would grow without bound.

**Why the headers exist.** `render_transcript` sends three different things as `role="user"`: real user prompts, tool-result envelopes (`_turns.py`/`_resume.py` append these as user messages), and the prior-compaction block. The raw role conflates all three, and the compactor's rules turn on the distinction — so the renderer emits `## USER` / `## TOOL RESULTS` / `## PRIOR COMPACTED CONTEXT` accordingly, and `## USER` means *only* a real user prompt. Anything else wearing that header would be frozen verbatim into every future context.

**Compression ratio is not guaranteed.** Because user prompts are preserved verbatim forever, a session's post-compaction floor is at minimum the sum of all its user prompts. That is normally negligible, but it means the "one pass drops far below the threshold" assumption in `maybe_auto_compact` is an expectation, not an invariant — a read-heavy session compresses hard (bulk payloads keep their facts and lose their formatting), a prompt-heavy one less so.

**Subsession gauge (no compaction).** Whichever sub-agent subsession is currently running gets its own read-only gauge, `context.stats`'s `subsession` field (WS_PROTOCOL.md §5.7a) — measured the same way (last subsession turn's `input + cache_read + cache_write + output`) but against *that subsession's own model's* context window, which can differ from the main top-level agent's (`ContextCompactor.note_subsession_context`, called from `_run_agent_turn` whenever `subsession_model_key` is set instead of `track_context`). It is `null` while no subsession is active, and is cleared the instant one ends — whether it finishes on its own (`_close_subsession` → `ContextCompactor.clear_subsession_context`) or the user clicks Stop mid-run (`WorkflowEngine.stop()` → `_abort_active_subsession`, SESSIONS.md's "The active-subsession pointer": cancellation unwinds through `_drive_subsession` before `_close_subsession` ever runs, so `stop()` has to close the subsession out itself). Subsessions are never compacted — there is no subsession analogue of the 90% auto-trigger or `compact.now`, only the readout.

**Model-switch compaction.** The context limit follows the model, so a model switch can cross the threshold instantly. `config.reload` (sent window-globally when the user changes the model) calls `WorkflowEngine.handle_config_changed()` on **every** live session; it compares the new top-level agent model key to the one that last drove the main context (`ContextCompactor._active_model_key`). If the new model's window is **smaller than the live context size**, the engine compacts **first, using the outgoing model** (`ContextCompactor._run_compaction(reason="model_switch", force_model_key=<old>)`) — so the switch only takes effect on a context that fits the new window — then records the new model and re-emits `context.stats`. Funnelled through the worker queue, so it never races a turn.

**Audit & replay.** The full `session.jsonl` is never rewritten: lines before the marker stay as immutable audit history (§5.1) and are still replayed into the client feed by `history_entries` (the WebView shows the whole conversation — before and after every compaction, of which there may be many). What changes is only the *LLM message history*: `HistoryProjector.load_main_messages` rebuilds it from the **latest** `compaction` marker onward (the summary block + every message appended after it), so the pre-compaction transcript is never resent to the model. The **system prompt is untouched** — it is rebuilt fresh on every turn from `AgentRegistry.get()`, so every shared rule block the agent qualifies for (INTERNALS.md) is always present after a compaction; compaction can never strip them.

**Crash safety.** The marker is a single appended line. A crash before it lands → the next resume rebuilds the full (un-compacted) context and re-checks the threshold on the next turn; a crash after it lands → resume rebuilds from the summary. Both states are valid; the engine needs no separate persisted "compacting" flag (the in-memory `ContextCompactor._compacting` bool only gates the live UI and the manual trigger).

---

## 5. Audit trail

Session logs serve a second purpose beyond recovery: they are the immutable audit trail of every interaction Kodo had with any LLM.

### 5.1 Invariants

- **No deletion.** Session logs are append-only and never deleted by Kodo. Documents and their evolution logs come and go on disk like any project file; session logs do not.
- **No mutation.** Existing lines are never rewritten. Corrections happen by appending a new line.
- **One session per sub-agent invocation.** A new invocation gets a new `subsession_id`, even if it concerns the same document. Re-runs after escalation and revision loops all produce distinct subsession files.

The audit trail is the only place that records *why* a document looks the way it does. A document's own jsonl log records *what* happened to it and *when* (a revision landed, a critic reviewed it, the user decided); session logs record the reasoning that produced each of those events.

### 5.2 Linkage to documents

A `new_revision` jsonl entry carries the `author` agent name; a findings-log `finding`/`review_round` entry carries the `reported_by`/`reviewer`. Neither carries a `session_id` (the findings log is *inside* a session directory, so it needs none) — tracing a specific revision back to the full conversation that produced it means correlating the entry's timestamp/author against that agent's subsession logs under `sessions/<main-id>/subsessions/`, not a direct foreign key. This is a deliberate simplification versus the old artifact system, which stamped every artifact with its producing `session_id`.

### 5.3 Storage

Sub-agent subsession logs live at `<project's session dir>/subsessions/<subsession_id>.jsonl`. Guide session logs live at `<project>/.kodo/sessions/<posix-timestamp>/session.jsonl`. Neither is exported, rotated, or compressed by Kodo. A future enhancement may add an external sink (S3, a database) for long-lived projects, but MVP keeps them local.

---

## 6. Conventional start — VS Code opens the project

This is the happy path: user opens a project in VS Code with a previously initialised Kodo project.

1. VS Code activates the Kodo extension.
2. Extension launches the Kodo server on a loopback port and opens the WebSocket connection.
3. Server attaches the session: `locate_guide_session` resumes or creates the Guide session marker; bound roots need no re-validation step — they come from the next `workspace.folders` push and the persisted locked-directories fallback (WS_PROTOCOL.md §7.1b/§7.1c). There is no index to construct — nothing else runs at this point.
4. Extension sends `hello`; server responds with `hello.ack` embedding the current state snapshot (WS_PROTOCOL.md §4.1).
5. Extension renders the Kodo panel from the state snapshot.
6. The engine drives whatever was found:
   - **Session existed and was resumed** — the engine loads `transient.json` and replays `session.jsonl` to restore the message history (§4.1), then resumes the next turn, resolving any pending tool call per §4.4 (a spawn is replayed; an `ask_user` question batch is re-asked from scratch; any other in-flight tool is stubbed as interrupted). The Guide's next turn happens automatically; the user sees its `agent.tokens` stream and whichever side effect it produces (a sub-agent spawning, a prompt appearing, a file landing).
   - **Session was freshly created** — the engine issues its first turn with a "cold start" event. The Guide decides what to do: most commonly, no Narrative document present → drive intake by sending a `prompt.question` asking the user to describe what to build (WS_PROTOCOL.md §6.1, §7.1).

No engine-level branch table selects "what to do next" — that table lives in the Guide's prompt. The engine's job at startup is just to put the Guide in a position to decide (now backed by `guided_dev_status` instead of an index summary).

User-visible result: opening the project shows the work as it was when VS Code was last closed, including any in-progress sub-agent runs, pending prompts, or the Guide's next decision arriving as cards in the panel.

---

## 7. Resume after interruption

Interruption covers everything from a clean VS Code reload through a hard power loss. Kodo's recovery strategy is the same for all of them, because the on-disk state is the same.

### 7.1 Procedure

On any cold start, regardless of the reason for the previous shutdown:

1. The session is located/resumed (§3, §6).
2. The Guide session is rehydrated (engine loads `transient.json` + replays `session.jsonl` per §4.1).
3. Any dangling tool call (a main turn interrupted mid tool-dispatch — a sub-agent spawn or any other tool) is resolved per §4.4.
4. Sub-agent subsessions finish their pending tool calls and any other pending call gets its stand-in result; the results flow back into the resumed main turn; the top-level agent's next turn resumes.

There is no "are we recovering?" branch. The procedure that handles clean restarts handles crashes; the only difference is whether the last persisted message has a dangling `tool_use`. The Guide does not need to know it was interrupted — its message array is identical to what it was before the crash.

### 7.2 What is recovered, what is not

| Recovered | Not recovered |
|---|---|
| Guide session (full message history) | In-memory engine state outside session logs |
| Sub-agent conversation context (full message history) | A non-spawn tool call in flight at the moment of crash — its result is stubbed as interrupted, not re-run, since its side effects may already have landed (§4.4) |
| Every document on disk, exactly as last written, with its full `.jsonl` evolution history | Anything the engine held only in RAM (e.g., partial parsing of a streaming response) |
| The Guide's pending user prompts (rebuilt from session log + outbox) | — |

### 7.3 The unrecoverable case

There is no orphan-artifact case anymore — a document is just a file, and a file surviving a crash needs no special reconciliation. The closest analogue is a `new_revision` jsonl entry appended without the matching real-file write having fully landed; this cannot happen by construction, since the engine only appends `new_revision` *after* the mirror commit (§1.1) confirms the write succeeded.

---

## 8. Document acceptance — no promotion step

Acceptance fires per document, once a critic round leaves **nothing outstanding** in that document's findings backlog. There is no `accept` field for a critic to set: the verdict is derived, so a critic cannot report a pass while leaving problems open (doc/FINDINGS.md §3). There is also **no promotion** — the document was already a real file the moment its author wrote it; there is nothing to materialize, no toolchain to consult for a target path, no sidecar to write.

### 8.1 Mechanism

`_record_findings` — which `_drive_subsession` calls for every agent declaring `role: critic`, right after its `return_result` payload is normalized — applies the round's findings to the session backlog, closes the round with a `review_round` entry, and then, when nothing is left outstanding, calls `_finalize_document(path)`:

1. **Autonomous mode, or Edit Control set to *Allow All*** — immediately append an `accepted` entry to the document's `.jsonl` log, reusing the most recent `new_revision`'s `commit_hash`. No `review_result` is written: that entry means "the user decided at the gate", and in these two postures no gate fired.
2. **Otherwise** — fire the same approval gate the old `request_user_review_artifact` tool used to, now driven by the engine directly (no tool indirection). On agreement: append `review_result` (`decision: "approve"`) then `accepted`. On feedback: append `review_result` (`decision: "reject"`, the user's comment) **and mint that comment as an outstanding finding** — no `accepted` entry; the enclosing author/critic loop re-reads both stores, sees `needs_revision`, and spends another round on it, with the user's objection reachable through the same `get_findings` call as every critic finding.

A critic never decides what happens once its backlog is clear — it has no further obligation after it returns. It holds no tool that writes to either store; the engine owns that side of the contract entirely.

### 8.2 The unified checkpoint mirror

There is one shadow-git mirror per root, shared by both workflow modes (`RootMirrorManager`/`ShadowMirror`). A `filesystem`/`edit_file`/`create_file`/`create_directory` call's checkpoint commit, when its path is tracked, also drives a `new_revision` jsonl append in the same post-dispatch step — see §1.1. There is no separate "promotion mirror" anymore, and nothing analogous to the old `MirrorRepo`/sidecar-file refactor: the real project tree *is* the mirror's work tree (a true `GIT_DIR`/`GIT_WORK_TREE` split, not a copy).

### 8.3 Rollback

Rollback restores a project's checkpoint mirror to a prior commit. It is triggered by the Guide calling its `rollback(target_sha)` tool, which the engine carries out by delegating directly to `RootMirrorManager.rollback` — the same primitive that backs Problem Solver's "Rollback to this state" checkpoint-card control. Procedure:

1. The engine moves the project root's mirror branch to `target_sha` (a real branch-ref move; any orphaned tip is preserved on a `rollback_<ts>` branch, never a detached HEAD — it remains reachable as "Roll forward to this state").
2. The real working tree (which *is* the mirror's work tree) now reflects the target snapshot directly — no separate copy/delete/restore dance across `specs/`/`src/`/`test/` is needed, because there was never a second copy of the files to reconcile.
3. The engine resets the in-memory conversation (`_main_messages = []`) — the Guide was reasoning about a state that no longer exists.

There is no index to rebuild and no fresh-session ceremony beyond the conversation reset — the next turn simply starts from whatever `guided_dev_status` reports for the restored tree, which is correct automatically because every document's `.jsonl` log is itself just a file under `.kodo/`, restored along with everything else the rollback touched (or, if the log lived outside the rolled-back commit's history because `.kodo/` is excluded from the mirror entirely — see §1.1 — it is simply left as-is, reflecting the project's tracked-document history independent of the rollback. This is intentional: rolling back code/specs should not erase the *record* that a now-reverted revision was once reviewed.).

The user's VCS sees a large file-change set and decides how to record it. Kodo does not touch the user's repository configuration.

---

## 9. Component responsibilities

| Concern | Owner | Notes |
|---|---|---|
| Deciding what runs next | Guide sub-agent | Drives every sub-agent invocation via its tool surface. |
| Hosting the Guide's tool surface | `kodo.tools` (dispatch) + `kodo.runtime._engine` (services) | `guided_dev_status`, one `run_subagent_<name>` per invocable sub-agent, `ask_user`, `rollback`, `finalize_project`. `ask_user` is dropped from the surface in autonomous mode. |
| Author/Critic iteration cap and bail logic | Guide's system prompt | Cap (5) and judgment rules live in the prompt, not the engine. |
| Per-document evolution log | `kodo.guided_state` | Pure functions: append/read each document's `.jsonl` log; status always derived from the last line. No in-memory index. |
| Checkpoint mirror (both workflow modes) | `kodo.mirror.ShadowMirror` + `runtime._checkpoints.RootMirrorManager` | Real `GIT_DIR`/`GIT_WORK_TREE` split over the actual project tree; commits after every mutating tool call. |
| Document acceptance / review gate | Engine (`_finalize_document`, `runtime._engine`) | Triggered by `_record_findings` when a critic round leaves the findings backlog empty; no tool fires this — autonomous mode and Edit Control *Allow All* auto-accept, everything else drives the approval gate directly. |
| Findings backlog | Engine (`_record_findings`) writes, `get_findings` reads | Session-scoped (`kodo.findings`, §1.2). The critic alone changes a finding's state, through its own `return_result`; authors read only. |
| Session log append (Guide and sub-agents) | Engine (LLM call wrapper) | Append-before-respond invariant (§4.2). |
| Session rehydration | Engine | Reads session log, computes resume point, resolves pending tool call (spawn replayed, `ask_user` re-asked from scratch, other tools stubbed). |
| Context compaction | Runtime (`runtime/_engine/`, `kodo_compactor` sub-agent) | Auto-triggers at 90% of the current model's context window (or manual `compact.now`, or a switch to a smaller-window model); summarises in place via a `compaction` marker; surfaces `context.stats` / `context.compacting` / `context.compacted` (§4.5). |
| Session location at startup | `runtime._bootstrap.locate_guide_session` | Workspace-tier marker + `sessions/` lookup only — no project-tier index to populate. |
| Review-gate and user-prompt blocking | Runtime (`runtime/_gates.py`) | Resolves `ask_user` / document-review Futures; in autonomous mode auto-accepts review gates and withholds `ask_user`. |
| Rollback UI trigger | Extension / Kodo panel | User triggers via the panel; the engine accepts the request and reports completion. |
| Rollback execution | Guide + engine | Guide calls `rollback(target_sha)` (after `ask_user` confirmation in interactive mode; directly in autonomous mode); engine delegates to `RootMirrorManager.rollback`; conversation resets. |
| Stuck-agent detection & remediation | `runtime/_engine/_watchdog.py` | Detects a turn ending with no tool call and no finished task (empty final response, or output cut short by the token cap) and nudges the agent to continue — immediately in autonomous mode, gated behind a `prompt.stuck_alert` otherwise. See doc/STUCK_DETECTION.md. |

---

## 10. A crashing tool call, and a crashing subsession (added 2026-09-09)

Three nested failure boundaries, innermost first. Each exists because the next
one out is too coarse: by the time a failure reaches the worker, the turn is
over and nothing can be told anything.

### 10.1 Per tool call — the failure becomes a `tool_result`

An unexpected exception from *any* stage of one call — the pre-dispatch
checkpoint baseline, the handler, the post-dispatch commit, result
normalization — becomes an

```json
{"error": "<tool> failed unexpectedly: <exc>. The call did not complete. …"}
```

`tool_result` for that one call, and the batch continues (a later call in the
same batch still runs). The agent then gets to *deal* with it — retry
differently, work around it, escalate. The human gets the same thing as a
recoverable error notice. `{"error": …}` is deliberately the *same* envelope a
handler already returns for an anticipated failure (`_tool_failure_envelope`),
which `normalize_output` treats as compliant — so nothing downstream, and
nothing in any agent's prompt, needed a second notion of "the call failed".

Two tiers, because where the boundary sits decides how much of the call's
bookkeeping still happens:

- **Inner** (`_dispatch_one_tool_call`, around `prepare` + the handler) is the
  one that normally fires. It converts the failure *before* `log_result` and
  `_finalize_tool_result` run, so a crashed call still gets its entry in the
  per-call log and a completed detail card in the feed instead of a card stuck
  in its "prep" state. `checkpoint` stays `None` — only a call that actually
  ran can have produced one.
- **Outer** (`_dispatch_tool_calls`, around the whole per-call body) is the
  last net: the prep event, the commit, or the finalization itself failing.
  That path yields a bare error result with no detail card, which is the
  correct trade when the machinery that *builds* detail cards is what broke.

Two exceptions deliberately still propagate, in this and every boundary below:

- `asyncio.CancelledError` — a user Stop. It must unwind, and
  `WorkflowEngine.stop` closes out any open subsession itself
  (`_abort_active_subsession`).
- `kodo.llms.UnrecoverableError` — an LLM 401/4xx raised by a nested
  sub-agent turn. The worker handles it specially (revoking the vendor's API
  key, `EVT_API_KEY_REVOKE`); laundering it into a tool result would lose
  that.

### 10.2 Per subsession — the crash becomes an escalation

`SubagentMixin._drive_subsession` wraps its `_run_agent_turn` call. A crash is
recorded, the stream teardown below it still runs (`stream_end` +
`emit_agent_finished`, so no client spinner is left hanging), the human gets
the exception as an error notice, and the caller gets
`_crashed_subsession_result(name, exc)`:

```python
{"summary": "<agent> crashed and produced nothing: <Type>: <exc>",
 "reason": "subsession_crashed",
 "options": [...],
 "schema_compliance": False}
```

That is the **ordinary escalation shape** (a non-empty `reason`, see
`_escalation_reason`), chosen so nothing downstream needed a new branch: the
review loop already stops on an escalation without spending a round,
`_run_unreviewed_author` already records no work product for one, and
`schema_compliance: False` already makes `_close_subsession` mark the handback
`failed` (the red `<kodo_crit>` callout in the WebView). A crashed **critic**
records no findings — there is no verdict, and a partial one would silently
close real objections that were never judged.

`_spawn_subagent` has a second, thinner guard around the same call, covering a
failure *before* the turn loop (registry/plugin resolution) reached with a
subsession already open — that subsession still has to be closed rather than
abandoned.

### 10.3 The worker backstop — end the subsession, tell the calling agent

If something escapes both, `WorkerMixin._run_worker`'s generic handler now:

1. `_recover_crashed_subsession(exc)` — when `transient.active_subsession` is
   set, calls `_abort_active_subsession()` (writes the `subsession_end`
   marker, clears `active_subsession`, resets the compactor's subsession
   gauge, pushes `EVT_SUBSESSION_ENDED`) and returns what it was. Wrapped in
   its own `try`: the recovery path must never wedge the worker.
2. `emit_error(str(exc))` — the red `<kodo_crit>` card + toast, ordered after
   the abort so the client's subsession block closes first.
3. `_enqueue_subsession_crash_report(active, exc)` — queues a continuation
   turn for the calling agent naming the sub-agent and citing the exception,
   with `nudge_detail` `source: "subsession_crash"`. It goes through the queue
   rather than being persisted directly, so it cannot race the turn that just
   died; `_run_entry_agent`'s `nudge_detail` branch persists it as
   `kind="nudge"`. No kodo-vsix change was needed — its reducer branches on
   `source` only to decide whether to flush a live mid-stream buffer, and this
   one needs no flush.

**One-shot per chain.** `_subsession_crash_recovered` is set when a report is
queued and cleared by `_run_entry_agent` only when a turn *completes*. A crash
while recovering from a crash therefore goes idle with the error notice — a
human decides what to do about a broken environment, rather than the engine
spinning on it.

### 10.4 The invariant this protects

`transient.active_subsession` is non-null **only while a subsession is
genuinely running.** A stale pointer is not cosmetic: on the next cold start
§7.1 treats it as an interrupted subsession to resume, the client's
collapsible transcript block never closes, and the compactor's subsession
context gauge stays stale. It is now cleared on all four exits — normal
handback, Stop, sub-agent crash, and worker-level crash.

See doc/CHECKPOINTS.md §10 for the incident that motivated all of this (a
sub-agent deleted its own project root; the checkpoint commit for that very
call then could not spawn git in a directory that no longer existed).
