# Kodo — WebSocket Protocol

> Status: reflects the **implemented** wire as of the unified-tool / two-workflow
> milestone. Reference: [INTERNALS.md](INTERNALS.md), [DESIGN.md](DESIGN.md),
> [REQUIREMENTS.md](REQUIREMENTS.md), [STATE_AND_LIFECYCLE.md](STATE_AND_LIFECYCLE.md).
> The authoritative constant list is
> [transport/_messages.py](../src/kodo/transport/_messages.py); the envelope is
> [common/_envelope.py](../src/kodo/common/_envelope.py).

This document specifies the WebSocket protocol between the VS Code extension
(client) and the Kodo Server (server). It is the sole contract the two processes
share; everything else is internal.

> **Multi-session update (2026-06-21).** The server is now a machine-wide
> **singleton** shared by every VS Code window; each window drives its own
> **session**. Protocol consequences:
> - **Every client→server frame except `hello` MUST carry `payload.session_id`.**
>   The server routes the frame to that session; an unknown id replies with an
>   `error` (`code:"unknown_session"`).
> - **`hello`** carries `{client, version, window_id, session_id?, greet?}`. With no
>   `session_id` the server mints a new session; with one it resumes that session
>   (load from disk + crash-resume). `greet: false` (new session only) skips the
>   opening greeting (§5.9i) — sent for a session the client is about to start
>   with `agent.run` (§7.4h). `hello.ack` returns the assigned
>   `session_id`. If the requested session is already held by another live
>   window, `hello.ack` carries `error:"session_in_use"` and the client opens a
>   fresh session. (`workspace_root` was removed from `hello.ack`.)
> - New client→server: **`session.list`** (→ `{sessions:[{id,name,agent,agent_label,
>   taken, workspace}]}` for the picker — the agent pair (added 2026-07-24,
>   replacing the removed `project_root`) is the session's last persisted mode,
>   display-only ("Guided"/"Problem solving" label); `workspace` is the session's
>   remembered VS Code workspace shape, `{physical_root, folders,
>   code_workspace_file, locked, compatible}` or `null`, added 2026-07-22 for
>   session-resume workspace linkage, see §7.1b; `locked` (added 2026-07-22,
>   same day) is true once any remembered folder has earned a checkpoint
>   commit and can never be dropped from `folders` again — **as of 2026-07-22
>   round 2, `workspace` is `null` for any session that isn't locked yet**,
>   even if `workspace.folders` was pushed to it: a session earns no binding
>   to a workspace until it actually commits something there, so `locked` is
>   always `true` whenever `workspace` is non-null; **as of 2026-07-23,
>   `session.list`'s request may optionally carry `{physical_root, folders}`**
>   — the requesting window's own current workspace shape — and each locked
>   session's `compatible` field reports whether that candidate can host its
>   bound directories (§7.1b's disconnected/isolated-operation extension))
>   and **`session.release`** (free this window's session immediately on
>   graceful close).
> - New server→client event: **`llm.waiting`** `{waiting, reason:"queued"|
>   "throttled", retry_in_seconds?}` — emitted by the LLM gateway while a request
>   is queued behind the serial local gate / a saturated cloud feed, or held back
>   by a 429 backoff. See [LLM_GATEWAY.md](LLM_GATEWAY.md).
> - Resume is **client-driven** (the window persists its `session_id`); the old
>   guide-session-marker auto-resume is gone.

> **Session ↔ LLM binding (2026-10-17).** Each session now runs on its own
> LLM, bound at its first prompt ([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md)):
> - `state` (§5.1) gained **`llm`** `{bound, binding, selection, label, next_label}`.
> - New client→server **`llm_selection.capture`** (§7.4i): take the sidebar's
>   current card as a bound session's next LLM.
> - New server→client **`session.params`** (§5.9j) `{first, changes}` — what
>   changed since the previous prompt, persisted as a `session_params` marker.
> - `llm.waiting` gained `reason: "model_swap"` — a local request waiting for
>   another session's turn to release llama-server on a different command line.
> - `config.reload` (§7.5) no longer moves a **bound** session; profile/knob
>   commands (§7.6) no longer restart llama-server; `llama.stop` is refused
>   while a session's turn holds llama-server.

> **Benchmark sessions (2026-10-18 — [BENCHMARK_SESSIONS.md](BENCHMARK_SESSIONS.md)).**
> Built on both sides: the Settings panel's Basics test and Benchmark open a
> session tab that sends `harbor.run` and renders the run.
> - New client→server **`harbor.run`** (§7.4j): make a brand-new session a
>   benchmark session that runs `kodo-harbor` and takes no input.
> - `state` (§5.1) gained **`job`**; new events **`harbor.trial`** (§5.9k) and
>   **`harbor.finished`** (§5.9l), persisted as `harbor_*` markers that
>   `session.history` (§5.11) replays.
> - `llm.waiting` gained `reason: "benchmark"` with **`title`** (the
>   benchmark session's): a local request waiting for the run's exclusive
>   hold on llama-server.
> - A local run pushes `llama.state` on its session connection as it loads
>   (or, on Linux, unloads) the model, as a chat turn's load does, so the
>   sidebar mirrors it.
> - **2026-10-19:** new event **`harbor.activity`** (§5.9m): each trial's
>   `kodo.jsonl` events, pushed live while a window is attached and in full
>   after `session.history` on every `hello`; never persisted. It also carries
>   each log's `prompt`, the step's instruction.
> - During a run `llama.start` is refused (a `llama.state` with `error`) rather
>   than waiting, and `llamacpp.update` / `llamacpp.uninstall` are refused
>   (§7.6); `stop` on a benchmark session stops the run.

Where a message is **specified but not yet emitted/handled** (a planned
extension or a stubbed feature), it is flagged **⟪planned⟫** inline. Everything
not so flagged is live in the current build.

---

## 1. Purpose

The protocol exists for exactly two reasons:

1. **Visibility** — show the user what Kodo is doing right now.
2. **Interaction** — let Kodo and the user exchange information when one needs something from the other.

Every message in the catalogue (§5–§7) serves one of these. Anything that does not — internal session bookkeeping, workspace mechanics, mirror operations, scheduler decisions — stays off the wire and lives in session logs, the workspace event log, or the mirror, as defined in [STATE_AND_LIFECYCLE.md](STATE_AND_LIFECYCLE.md).

A second filter applies: messages encode events at the user's level of abstraction, not the engine's. The user thinks in terms of "an agent is working", "Kodo is thinking", "Kodo asked me a question". They do not think in terms of session IDs, request_id dedup, or supersession chains.

---

## 2. Envelope

Every WebSocket frame is a single JSON object:

```json
{
  "kind": "request" | "response" | "event" | "stream_chunk" | "thinking_chunk" | "stream_end",
  "id": "<hex uuid>",
  "correlation_id": "<id of the request this frame answers or streams under>",
  "payload": { "type": "<message-type>", ... }
}
```

Fields:

- `kind` — frame discriminator. See §2.1.
- `id` — unique frame identifier, generated by the sender.
- `correlation_id` — present on `response`, `stream_chunk`, `thinking_chunk`, and `stream_end`. Absent on `request` and `event`.
- `payload` — message-specific body. For every kind except `stream_end`, `payload.type` is the sub-discriminator that identifies the concrete message. `stream_end` carries an empty payload (`{}`).

### 2.1 Frame kinds

| Kind | Direction | Carries `correlation_id` | Purpose |
|---|---|---|---|
| `request` | C→S **or** S→C | no | Initiates a request that expects a `response`. |
| `response` | The opposite of the originating `request` | yes (= request's `id`) | Terminates a request. Carries either result fields or `payload.error`. |
| `event` | S→C only | no | Unsolicited push the client renders. No reply expected. |
| `stream_chunk` | S→C only | yes (= stream's `id`) | One fragment of streamed **assistant text** (`payload.type = "agent.tokens"`). |
| `thinking_chunk` | S→C only | yes (= stream's `id`) | One fragment of streamed **extended-thinking text** (`payload.type = "agent.thinking"`). |
| `stream_end` | S→C only | yes (= stream's `id`) | Terminates a stream (covers both `agent.tokens` and `agent.thinking`). |

**`kind=request` is bidirectional.** Server-initiated requests are how Kodo asks the user something (§6) — and how it asks the extension for an API key. The reply is a `kind=response` with `correlation_id` set to the server request's `id`. There is no "prompt_id" field — `id` and `correlation_id` already carry the relationship.

### 2.2 Errors

An error in response to a request is a `response` frame whose payload carries `error`:

```json
{ "error": "<short_code>" }
```

(For example, the API-key flow replies `{ "error": "cancelled" }` when the user dismisses the key prompt.) Unsolicited server errors are `event` frames with `payload.type = "error"` (§5.10).

### 2.3 Streams

A stream is a series of `stream_chunk` (assistant text) or `thinking_chunk` (thinking text) frames sharing one `correlation_id`, terminated by exactly one `stream_end` with the same `correlation_id`. In practice the server mints **one `stream_id` per agent turn** (`_run_top_agent` / a sub-agent's turn), not per LLM call: every LLM round of that turn — thinking and text chunks interleaved, plus `toolgen_chunk` tool-argument deltas — shares it, and the single `stream_end` arrives when the turn ends. Clients buffer keyed on that id and segment it themselves where they need per-round text (on a chunk-kind change, `llm.turn_start`, `agent.tool_call_prep` — `kodo-headless` does exactly this, doc/HEADLESS.md §2.1).

---

## 3. Transport

- **Binding.** Loopback (`127.0.0.1`) only, on a port the extension picks at activation (FR-SRV-03/04) and passes to the spawned server.
- **Single connection.** The server accepts one client connection at a time; a new connection replaces the prior one. The extension is the sole client and keeps the connection for the lifetime of the VS Code window (panel-independent).
- **Keepalive.** WebSocket-level ping/pong is the responsibility of the WS library on both sides. (A legacy application-level `ping`/`pong` pair still exists — §7.9 — but is superseded.)
- **Encoding.** UTF-8 text frames. Binary frames are not used.
- **Reconnect.** §8.

---

## 4. Connection lifecycle

### 4.1 Hello

After establishing the WebSocket, the client sends a `hello` request:

```json
{ "kind": "request", "id": "<id>",
  "payload": { "type": "hello", "client": "vsix", "version": "0.1.0" } }
```

The server replies with the current world plus local-model status:

```json
{ "kind": "response", "id": "<id>", "correlation_id": "<hello id>",
  "payload": {
    "type": "hello.ack",
    "server_version": "0.1.0",
    "state": { ...state snapshot per §5.1... },
    "cloud_registry": {
      "anthropic": {
        "display_name": "Anthropic",
        "fetched_at": 1765650000.0 | null,
        "refresh_error": null,
        "tier_defaults": { "low": "claude-haiku-5-5", "medium": "claude-sonnet-5-5",
                           "high": "claude-opus-5-5", "max": "claude-fable-5-2" },
        "models": [
          { "model_id": "claude-fable-5-2", "name": "Claude Fable 5.2",
            "description": "...", "recommendation": "For demanding reasoning and ...",
            "context_window": 1000000, "max_output_tokens": 128000,
            "pricing": { "input": 8.0, "output": 40.0, "cache_write": 10.0,
                         "cache_read": 0.2 } | null,
            "thinking_tiers": ["low", "medium", "high", "xhigh", "max"],
            "thinking_default": "high" }, "..." ] },
      "openai": { "...": "same shape" },
      "meta": { "...": "same shape" },
      "google": { "...": "same shape" },
      "alibaba": { "...": "same shape" },
      "deepseek": { "...": "same shape" },
      "kimi": { "...": "same shape" }
    },
    "active_cloud_vendor": "anthropic",
    "openrouter_catalog": [
      { "id": "openrouter/auto", "name": "Auto Router", "context_length": 2000000,
        "price_prompt": -1.0, "price_completion": -1.0, "price_cache_read": 0.0,
        "price_cache_write": 0.0, "supports_reasoning": true,
        "max_completion_tokens": 128000, "reasoning_efforts": null,
        "reasoning_default": "", "reasoning_mandatory": false, "alias_target": "" },
      { "id": "anthropic/claude-sonnet-5", "name": "Anthropic: Claude Sonnet 5",
        "context_length": 1000000, "price_prompt": 0.000002, "price_completion": 0.00001,
        "price_cache_read": 0.0000002, "price_cache_write": 0.0000025,
        "supports_reasoning": true, "max_completion_tokens": 128000,
        "reasoning_efforts": ["none", "low", "medium", "high", "xhigh", "max"],
        "reasoning_default": "high", "reasoning_mandatory": false, "alias_target": "" },
      { "id": "~anthropic/claude-sonnet-latest", "...": "...",
        "alias_target": "anthropic/claude-sonnet-5.5" },
      "... ~310 more entries ..."
    ],
    "bedrock_catalog": [
      { "id": "global.anthropic.claude-opus-5-5", "name": "Global Claude Opus 5.5",
        "provider": "Anthropic", "context_length": 1000000,
        "inference_profile": true, "supports_streaming": true,
        "base_model_id": "anthropic.claude-opus-5-5", "max_output_tokens": 128000,
        "pricing": { "input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.2 },
        "thinking_tiers": ["low", "medium", "high", "xhigh", "max"],
        "thinking_default": "medium", "tool_use": "supported", "prompt_caching": true },
      "... the rest of the configured region's catalog ..."
    ],
    "bedrock_tier_defaults": { "low": "global.anthropic.claude-haiku-5-5",
      "medium": "global.anthropic.claude-sonnet-5-5",
      "high": "global.anthropic.claude-opus-5-5", "max": "global.anthropic.claude-fable-5-2" },
    "local_registry": [
      { "name": "llamacpp-qwen36-27b-q4-k-xl", "kind": "hardcoded_hf",
        "description": "...", "repo_id": "...", "filename": "...",
        "path": "", "url": "", "installed": true,
        "installed_path": "/abs/path/model.gguf" | null,
        "base_llm": "qwen36-27b", "quant_author": "Unsloth", "quant_type": "UD_Q4_K_XL",
        "size_hint": "17.9 GB", "gpu_tip": "...", "mac_tip": "...",
        "min_memory": 24, "memory": 32,
        "llm_author": "Alibaba Cloud", "llamacpp_version": 5092,
        "engine": "llamacpp",
        "knobs": [], "knob_selections": {}, "default_profile_args": {},
        "profiles": [], "active_profile": "" }
    ],
    "llama_server_override_path": null,
    "llama_installed": true,
    "llama_version": "b1234" | null,
    "llama_running": false,
    "llama_model": "qwen36-27b" | null,
    "detected_vram_gb": 24 | null,
    "detected_ram_gb": 64 | null
  } }
```

`hello.ack` no longer carries the top-level agent catalog (`agents`/
`default_agent`) — that moved to `top_agents.list` (§7.4g), which kodo-vsix's
Agent picker calls lazily, each time its popup opens, rather than once at
connect. A brand-new session's first `agent.set` (§4.1 below, §7.4) sends an
empty name and lets the server resolve its own default.

The LLM registry itself (both `cloud_registry` and the catalogue behind
`local_registry`) is documented in full in `doc/LLM_REGISTRY.md` — this
section only covers the wire shape. `cloud_registry` carries one object per
cloud-catalog vendor (doc/CLOUD_CATALOG.md §9), read from the vendor's fetched
catalog or, before the first fetch, the shipped snapshot: `fetched_at` is the
Unix time of the fetch behind it (`null` = the shipped snapshot),
`refresh_error` the last refresh failure in this server process (`null` when
none), `tier_defaults` each effort tier's default model (what a tier with no
stored pick runs), `models` the visible (non-deprecated) models, and
`deprecated_model_ids` the ids of the vendor's deprecated catalog models
(hidden from pickers, in catalog order). A stored pick named there still runs
as-is; a stored pick in neither `models` nor `deprecated_model_ids` is gone
from the catalog and the server runs the tier default instead
(doc/CLOUD_CATALOG.md §10). A
model's `pricing` is its base price tier in USD per million tokens (`null` =
price unknown); `max_output_tokens`/`context_window` `0` mean unknown;
`thinking_tiers` are the tiers that model accepts (the session tier is
clamped to them; `[]` = the model takes no tier). The object changes when
a refresh lands — `cloud.models.refresh` (§7.6o) returns the vendor's new
object — and when a setting that moves a vendor's `tier_defaults` changes
(Meta's `meta_contributor_tier`): `config.reload.ack` (§7.5) carries the whole
`cloud_registry` again under the reloaded settings; `local_registry` is the JSON catalog (shipped
entries, plus `~/.kodo/local_llms/` files that add or replace them — re-read on
every push, doc/LLM_REGISTRY.md §4.0) merged with the user's custom collection,
and can change mid-session (see §5.12a).

`openrouter_catalog` is a **third**, differently-shaped registry —
OpenRouter's own fetched/cached model list (doc/LLM_REGISTRY.md §3a), not
part of `cloud_registry` above (OpenRouter keeps a catalog of its own).
Each entry is `{id, name, context_length, price_prompt, price_completion,
price_cache_read, price_cache_write, supports_reasoning,
max_completion_tokens, reasoning_efforts, reasoning_default,
reasoning_mandatory, alias_target}`, every value taken from OpenRouter's own
`GET /api/v1/models`:

* `price_*` are USD per token, the base rates (`openrouter/auto`'s own entry
  reports `-1` for `price_prompt`/`price_completion`, a sentinel meaning
  "depends on whichever model this routes a request to", never `0`).
* `context_length` is OpenRouter's listed window; `0` means unknown. For a
  router (`openrouter/auto`, `openrouter/free` and the other `tokenizer:
  "Router"` entries without an `alias_target`) it is the largest window of
  any model the router may pick, an upper bound: the server budgets such a
  session at the smaller of it and its default context window (262144). An
  alias (`~vendor/*-latest`) also has tokenizer `"Router"` but always
  resolves to its `alias_target`, and its window is that model's.
* `max_completion_tokens` is the top provider's longest response; `0` =
  unknown.
* `reasoning_efforts` lists the `reasoning.effort` values the model accepts,
  lowest first, in OpenRouter's vocabulary (`none`, `minimal`, `low`,
  `medium`, `high`, `xhigh`, `max`; `none` present = reasoning can be turned
  off). `null` = every value is accepted (also the routers, whose efforts are
  not listed). `[]` = no effort choice: the model has no reasoning
  (`supports_reasoning: false`), or reasoning can only be switched on. The
  session's tier (`low`/`medium`/`high`/`max`) is clamped to this list when a
  request is sent — the highest listed effort below the tier, else the lowest
  above it — so the tier shown is not always the effort a given model gets.
* `reasoning_default` is the model's own default effort (`""` = none listed);
  `reasoning_mandatory` `true` = the model always reasons and cannot turn it
  off.
* `alias_target` is the id an alias such as `~anthropic/claude-sonnet-latest`
  currently resolves to; `""` for a regular model.

Only models Kōdo can drive are listed (served on `/api/v1/chat/completions`,
supporting `tools`, text in, text out or a router), and a model OpenRouter has
set an `expiration_date` on is left out (doc/CLOUD_CATALOG.md D1) — a session
that already picked it keeps running it. Unlike `cloud_registry`, this
list changes over time (OpenRouter's own catalog, refreshed on a 12-hour
TTL — kodo/llms/_openrouter_catalog.py) and can be empty (`[]`) briefly after
a cold server start, before the first background fetch completes; the client
should tolerate an empty list rather than treating it as an error. A manual
re-fetch is available via `openrouter.models.refresh` (§7.6h).

`bedrock_catalog` is a **fourth** registry shape — AWS Bedrock's own
fetched/cached model list for the *currently configured region*
(doc/LLM_REGISTRY.md §3b), also absent from `cloud_registry`. Each entry is
`{id, name, provider, context_length, inference_profile, supports_streaming,
base_model_id, max_output_tokens, pricing, thinking_tiers, thinking_default,
tool_use, prompt_caching}`. Everything after `supports_streaming` comes from
Kōdo's Bedrock table (AWS's model cards and Price List), not from Bedrock's
listing APIs:

* `base_model_id` — the foundation model behind a profile id.
* `context_length` / `max_output_tokens` — the model card's figures; `0` =
  unknown.
* `pricing` — this id's base-tier price in the region, USD per million
  tokens (global rates for a `global.` profile, regional rates otherwise);
  `null` = price unknown.
* `thinking_tiers` — the `bedrock_effort` tiers the model takes through
  Converse; `[]` = Kōdo sends it no reasoning control. `thinking_default` is
  the model's own default, `""` when AWS states none.
* `tool_use` — `"supported"` or `"unknown"` (the card says nothing); models
  documented as `"unsupported"`, and models Converse cannot drive, are left
  out of the list.
* `prompt_caching` — whether Kōdo places Converse cache checkpoints for it.

It is **region-scoped, and `[]` is the client's cue to refresh.** The server
returns `[]` both before the first fetch *and* whenever its cache holds a
different region's catalog, so changing `bedrock_region` (doc/SETTINGS.md
§2.2c) empties this field with no separate invalidation message. There is no
background refresh loop behind it either — the listing is a signed AWS call
and the server holds no credentials — so a client that sees `[]` and holds
Bedrock credentials should send `bedrock.models.refresh` (§7.6i).
`inference_profile` marks a cross-region profile id, which for many models is
the only form that can be invoked on demand.

`bedrock_tier_defaults` is the model each Bedrock effort tier runs in the
configured region when the user picked none (doc/LLM_REGISTRY.md §3b) — what
a picker shows for an unpicked tier. `config.reload.ack` (§7.5) carries it
again, since `bedrock_region` moves it.

`kind` is one of `hardcoded_hf` / `custom_hf` / `custom_file` /
`custom_server_url`; `installed` is always present and pre-computed
server-side per §LLM_REGISTRY.md's installed-state rules — the client never
needs to compute it itself except for `custom_file` entries, where the
extension's own startup-time filesystem check is authoritative for the rest
of the process lifetime (see doc/LLM_REGISTRY.md §4).

`detected_vram_gb`/`detected_ram_gb` are best-effort local hardware
detection — total GPU VRAM (NVIDIA only, via `pynvml`) and total system RAM
(via `psutil`), each snapped to the nearest canonical tier (see
doc/LLM_REGISTRY.md §4.3). On macOS, `detected_vram_gb` reports total
unified memory and `detected_ram_gb` is always `null` (Apple Silicon has no
separate VRAM pool to add without double-counting). Either is `null` if
nothing could be detected — no supported GPU, missing driver, or detection
failure — which is expected on plenty of machines. Both are computed fresh
on every `hello.ack` **and** every `local_llm.registry_state` event (§5.12a)
— not cached — matching how `llama_installed`/`llama_running` are already
computed live rather than cached. The Local Inference Settings webview sums
`detected_vram_gb` + `detected_ram_gb` and compares that total against each
local entry's `min_memory`/`memory` to show a red/yellow hardware-fit
warning (see doc/LLM_REGISTRY.md §4.4).

`llamacpp_version` is the minimum llama.cpp build number (matching the `b<N>`
scheme in `llama_version`) required to run that entry; `0` means "any version
works". The webview parses the numeric suffix off `llama_version` (state
`llamaCpp.installedVersion`, kept current via `llamacpp.version_info.ack`,
§7.6) and compares it against each entry's `llamacpp_version`, showing a red
"llama.cpp update required" warning on the card when the installed build is
older (see doc/LLM_REGISTRY.md §4.4). `llm_author` is display-only metadata
(the org that produced the base model, e.g. `"Alibaba Cloud"`) and carries no
warning logic.

`engine` (since 2026-12-19) is the inference engine that runs the entry:
`"llamacpp"` (llama-server) for every entry before it, or `"ds4"` for one served
by DwarfStar's `ds4-server` (doc/DS4_BACKEND.md). A `ds4` entry's
`llamacpp_version` is always `0`, its `knobs` are DwarfStar's own, and its
`default_profile_args` are `ds4-server` flags. Its `mtp_supported` is true
when it offers DwarfStar's own `ds4-mtp` knob (since 2026-12-20). `local_llm.install`
on it installs DwarfStar (every pinned build, D43) if it isn't up to date (§7.6p) and downloads the pinned ready-made DwarfStar
GGUF (a split one merged into one file while it downloads), recorded in
`manager-state.json` like a download (one file), so progress,
`local_llm.pause` and `local_llm.resume` look the same to the extension.
kodo-vsix's sidebar reads `engine` to name its button after the engine a click
starts or stops ("▶ Start DwarfStar", "■ Stop DwarfStar"); a selected model on
the *other* engine than the running one shows "Start", not "Restart".

Both of these are also re-checked, extension-host-side, immediately before an
actual `llama.start` — either the sidebar's explicit button or a local-mode
`prompt.submit` about to trigger the engine's automatic launch — via
`confirmLocalLlamaLaunch` (doc/LLM_REGISTRY.md §4.4, "Pre-launch confirmation
gate"). This remains a client-side-only gate: the server performs no hardware
or version check of its own before launching llama.cpp.

A brand-new session always starts on its active model's family-default `thinking_level` (§5.1); a client that wants another tier sends `thinking_level.set` (§7.4e) once the session exists. (`hello` used to accept an optional `thinking_level` seed, built for the now-removed `kodo.validator`'s judge session; it was removed with the validator and is ignored if sent.)

Immediately after the ack the server **also pushes** a `state` event (§5.1) and, if the resumed session has history, a `session.history` event (§5.11). The redundant `state` keeps first-connect and reconnect on identical client logic.

For a brand-new session only, `hello` also kicks off a background task that writes and pushes the session's opening greeting — see `session.greeting` (§5.9i). Fire-and-forget: it is not part of the ack and never delays it. A `hello` carrying `greet: false` skips it; kodo-vsix sends that for a session it is about to start with `agent.run` (§7.4h), since nobody chats with a non-interactive agent.

After `hello.ack` the client pushes the session's starting toggles to the server: a brand-new session sends `agent.set` (§7.4) with an empty name — letting the server resolve `resolve_top_agent`'s own default rather than the client tracking one — plus `edit_control.set`/`command_control.set`, while a resumed one adopts the persisted values carried in the ack's own `state` and re-sends only the Edit/Command pair (kodo-vsix `session/mode-toggle-controller.ts`, `applyNewSessionDefaults` / `applyResumedState`). There is no project-level `.kodo/settings.json` in this path — the workflow is per-session state in the session's own `transient.json`, not a project preference.

### 4.2 Shutdown

Either side may close the WebSocket. The server closes it on graceful shutdown (FR-SRV-07) with close code **1001 (going away)**: `ConnectionRegistry.close_connections` runs as the first `on_shutdown` hook (before that, aiohttp's cleanup waited about a minute on every open socket). The client closes it when the VS Code window closes. Neither side sends a protocol-level "goodbye" frame; closing the WS is sufficient.

Once a shutdown is committed (idle self-reap, `server.shutdown`, or SIGTERM/SIGINT), the server refuses new upgrades with **HTTP 503** and the header `X-Kodo-Server-State: stopping`, and rewrites the discovery file's `state` to `"stopping"` before teardown starts (doc/STATE_AND_LIFECYCLE.md, attach-race update 2026-10-07). A client must treat either signal as "this server is going away — relaunch it", not as a broken environment. kodo-vsix probes the discovery file after every failed or dropped control connection (`decideAttach` / `connectFailureResponse` in `src/server-attach-policy.ts`).

Closing the socket never stops the server — it is a singleton shared by every window and reaps itself on its own idle timeout. The one way a client can stop it on purpose is the `server.shutdown` command (§7.6g), which exists for a single job: getting the server off `~/.kodo/venv` so `py-kodo` can be upgraded in place.

---

## 5. Visibility events (server → client)

All visibility messages are `kind=event` frames (except the token/thinking streams, which use the stream kinds). The client renders them and never responds.

### 5.1 `state` — workflow snapshot

Pushed on connect (also embedded in `hello.ack`), and whenever a field below changes (phase transition, agent change, any mode toggle, or the per-turn freeze at prompt dequeue). Always the complete current snapshot — never a delta.

```json
{ "type": "state",
  "phase": "intake" | "running" | "awaiting_user" | "stopped" | "done" | "error",
  "current_agent": { "name": "functional_designer", "component": "TRADE" } | null,
  "autonomous": false,
  "effective_autonomous": false,
  "top_agent": "<agent name>",
  "effective_top_agent": "<agent name>",
  "edit_control": "review_all" | "allow_all" | "smart",
  "command_control": "defensive" | "permissive" | "smart",
  "thinking_level": "unlimited" | "medium" | "" | "...",
  "awaiting_first_chunk": false,
  "screening_active": { "tool_call_id": "toolu_01", "stage": "review" } | null,
  "workspace_connected": true,
  "working_dir": "/Users/me/projects/my-app",
  "working_dir_name": "My App",
  "screening": { "available": true, "reason": "" },
  "interactive": true,
  "llm": { "bound": true,
           "binding": { "kind": "local", "entry": "unsloth-qwen36-27b-q4-k-xl",
                        "profile_id": "", "knobs": {"context": "128k"},
                        "command": ["…/llama-server", "--model", "…"] },
           "selection": { "kind": "local", "entry": "unsloth-qwen36-27b-q4-k-xl",
                          "profile_id": "", "knobs": {"context": "128k"} },
           "label": "Qwen3.6 27B Q4_K_XL",
           "next_label": "" } }
```

`phase` semantics:

- `intake` — no narrative yet; user input via `prompt.submit` (§7.1) is being collected.
- `running` — an agent is active; tokens stream into the panel.
- `awaiting_user` — Kodo is blocked on a `prompt.*` request the user has not yet answered.
- `stopped` — STOP was issued; no work is in flight.
- `done` — the project is finalized.
- `error` — the engine hit an unrecoverable error.

`awaiting_first_chunk` is `true` from the moment an `llm.turn_start` (§5.4) is
sent until the first `agent.tokens`/`agent.thinking`/toolgen chunk of that
call arrives, or the stream ends having produced none at all — it's a
sub-state of `phase == "running"`, which by itself doesn't distinguish
"awaiting the first chunk" from "mid-stream" or "mid-tool-call". It exists so
a reconnecting client can correctly reconstruct kodo-vsix's "Awaiting
response" spinner from this snapshot alone: the live `llm.turn_start` event is
a one-shot push like any other and is not itself replayed by the outbox once
delivered (§8), so without this field a client that reconnects mid-turn (any
window reload while the engine has kept the turn running server-side, since a
turn is fully decoupled from the WS connection — §8) would have no way to
know whether to show it.

`screening_active` is the last `security.screening` event (§5.5f) while a
`run_command` call is being screened, and `null` otherwise. It is there for the
same reason: a reloaded window shows the stage from it. While a
`prompt.permission` for that call is open, the user decides and the client shows
the prompt instead of the stage.

The header toggles split into **two frozen** and **three never-frozen**:

**Frozen toggles** (`autonomous`, `top_agent`) are reported as a **pair**: the user-facing *selected* value and its per-turn frozen *effective* twin (`effective_*`). The selected value flips the instant the user clicks; the effective value is the one the **in-flight prompt** actually runs under — the engine freezes both from their selected values when it dequeues a prompt (`_freeze_effective_modes`), so a toggle flipped mid-run takes effect only on the *next* prompt. The client renders each as "in effect" (selected == effective, or idle) or "queued for the next prompt" (a turn is running and they differ).

- `autonomous` — Autonomous/Interactive mode. Toggled via `mode.set` (§7.5).
- `top_agent` — the name of the top-level agent driving prompts, always one the server has registered. Not a fixed set: it is whatever `top_agents.list.ack`'s `agents` catalog lists (§7.4g), plus any non-selectable agent (`selectable: false` in its config) reachable only by sending it explicitly. Toggled via `agent.set` (§7.4).

**Never-frozen toggles** (`edit_control`, `command_control`, `thinking_level`) carry a **single** value and **no `effective_*` twin** — a flip applies to the next LLM call, not the next prompt.

- `edit_control` — how file edits are handled: `review_all` (pause for sign-off) / `allow_all` / `smart` (default). Set via `edit_control.set` (§7.4a). **Enforced** for `create_file`/`edit_file` only — the dispatcher reads it live per call and a review-worthy call fires `prompt.edit_review` (§6.9); independent of and always evaluated after `command_control`'s security gate. **Client-owned**: the client keeps the user's selected posture and sends the **shown** value, which it forces to `allow_all` (and locks the toggle in the UI) while Autonomous mode is *in effect* — i.e. the frozen `effective_autonomous` during a turn, the live `autonomous` selection when idle — and restores the user's selection otherwise. The server simply mirrors whatever the client last sent, so its stored value is always exactly what the UI shows.
- `command_control` — how much risky commands are restricted: `defensive` / `permissive` / `smart` (default). Set via `command_control.set` (§7.4b). **Enforced**: this is the security layer's posture — the dispatcher reads it live per tool call and an `ask` verdict fires `prompt.permission` (§6.7). See doc/SECURITY.md. **Client-owned**, same mirroring rule as `edit_control` (forced `permissive` under Autonomous).
- `thinking_level` — the session's reasoning-tier slug for the currently active model's thinking family (`kodo.llms.local_thinking_family`/`local_thinking_tiers` for a local model; `kodo.llms._cloud_thinking`'s per-vendor family, keyed by the vendor key as a synthetic `base_llm`, for **every** cloud vendor — doc/LLM_REGISTRY.md §4.5/§4.5a/§3a) — `""` only for a local model with no thinking family (or a cloud vendor with none, of which there are none today). Set via `thinking_level.set` (§7.4e). **Server-owned**, unlike the two toggles above: the valid value set is model-dependent, so the engine validates every change against the active model rather than mirroring the client unconditionally, and re-derives it itself (no client request needed) whenever a brand-new session opens or the active model's thinking family changes mid-session (a `config.reload`-triggered model switch). doc/SESSIONS.md has the full session-lifecycle picture.
- `sampling` — this session's request-level llama-server sampling overrides, keyed by local registry entry ("quant") name: `{entry_name: {parameter: value}}`, holding only the parameters the user actually set for each. `{}` for a session that has never opened the sampling modal, which is the normal case and means no sampling fields are sent at all. Set via `sampling.set` (§7.4f). **Server-owned**, like `thinking_level` — but unlike it, never reset by a model switch: each override set is already scoped to the entry it applies to, so switching models just makes the others dormant until you switch back. Sparse by design — an absent parameter is *omitted* from the request body, letting llama-server keep whatever the launch args started it with, which is **not** the same as sending llama.cpp's built-in default. See doc/SAMPLING.md.

> **Not yet on the snapshot:** `cumulative_usd`, `pending_prompts`, and
> `last_checkpoint_sha` are **⟪planned⟫** additions; today cost arrives via
> `usage.update` (§5.7) and pending prompts are re-surfaced by replaying the
> original request frame on reconnect (§8). Cost and the cumulative token
> totals are, however, proactively *pushed* right after `hello.ack` on every
> `hello` — new session, resume, or plain reconnect — via a synthetic
> `usage.update` (`last_call_tokens: null`, `EngineEmitters.emit_usage_totals`
> / `WorkflowEngine.push_usage_totals`), so a client never has to wait for the
> next real LLM call to see them; they just aren't part of the `state`
> payload itself.

**Added 2026-07-23:** `workspace_connected` — whether this session's bound directories (if any) are hosted by the workspace currently open in this window, i.e. `WorkflowEngine._is_workspace_connected()` (§7.1b's disconnected/isolated-operation extension). Mode-agnostic (Guided and Problem Solver sessions both report it) and always `true` for a session that has never locked a directory. Recomputed — and this event re-pushed — on session start and on every `workspace.folders` push (§7.1b), so it tracks live connect/disconnect transitions within a turn, not just at session-open time. Drives kodo-vsix's reconnect-workspace button (webview footer, shown only while `false`).

**Added 2026-12-21:** `working_dir` / `working_dir_name` — the session's working directory and the root label it is bound under (`EngineCore._working_dir`): the directory the session last scaffolded (`scaffold_new_project` or `project.create`, persisted as `transient.json`'s `working_dir`/`working_dir_name`), else its first root, else `""`/`""`. Recomputed with `workspace_connected` and after every scaffold. kodo-vsix shows it on its own line under the session name; while it is not one of the window's workspace folders (decided client-side — only the window knows its folders, and a scaffold never adds one, §5.9c), a small button beside the path and the 📂 slot below Send add it to the workspace under `working_dir_name`, so the root keeps its label. When both apply, that slot opens the working directory rather than reconnecting.

**Added 2026-12-24:** `screening` — `{available, reason}`: whether Kōdo screens
the commands of this session right now
([COMMAND_SCREENING.md](COMMAND_SCREENING.md) §8). `reason` is `""` when it
does, else one or more whole sentences for the user, one of these:

- The setting is off: "Command screening is switched off in Kōdo Settings."
  This one comes first, whatever the machine can do.
- The machine has no working sandbox: the reason from the test of the sandbox.
  The server runs that test once at start, in the background. Until it ends,
  the reason says that the sandbox is not tested yet.
- A workspace folder of the session contains the user's home folder.
- A headless server, which screens nothing.

The server recomputes it with `workspace_connected`, when the test of the
sandbox ends, on `command_screening.set` (§7.6r) and on `config.reload` (§7.5),
and sends a `state` event when it changed. It does not depend on
`command_control` or `autonomous`: the client combines the three.

**Added 2026-10-17:** `llm` — the session's own LLM
([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md) §2). `bound` is `false`
until the session's first prompt binds it; an unbound session follows the
sidebar (`settings.json`) and `binding`/`selection` are `null`. `binding` is
what the last prompt ran with (a local card also carries `command`, the exact
llama-server argv, `[]` for a self-hosted entry); `selection` is what the next
prompt binds to — equal to `binding` until `llm_selection.capture` (§7.4i)
replaces it. A cloud card is `{kind: "cloud", vendor, tiers: {low, medium,
high, max}, uniform: {enabled, model_id}, openrouter_auto}`. `label` names the
bound LLM (a local entry's description, or `"<Vendor> · <model>"` naming the
top-level agent's tier model); `next_label` names the pending one when it
differs, else `""`. While bound, `thinking_level` describes `selection`'s
thinking family.

**Added 2026-10-05:** `interactive` — `false` while `top_agent` is an agent
declared `interactive: false` (a session started by `agent.run`, §7.4h, such as
the Model Importer's). Derived from the agent, not stored on its own, so a
resumed or reloaded session reports it again from its stored `top_agent`. While
it is `false` the server refuses `prompt.submit`, `agent.set` and `mode.set`
with `session_locked`, and kodo-vsix replaces the composer with a read-only
strip keeping only Stop and Delete.

**Added 2026-10-18:** `job` — `null`, or a benchmark session's run (§7.4j,
[BENCHMARK_SESSIONS.md](BENCHMARK_SESSIONS.md) §4.3):

```json
"job": { "status": "running", "kind": "basics", "agent": "kodo_problem_solver",
         "model": "unsloth-qwen38-27b-ud-q4-k-xl", "suite": "agent-basics",
         "attempts": 1, "control": false, "thinking_level": null,
         "job_dir": "/Users/me/.kodo/harbor/jobs/kodo_problem_solver-2026-10-18_14-02-11",
         "log_path": "/Users/me/.kodo/sessions/<id>/harbor-output.log",
         "started_at": "2026-10-18T21:02:11.204+00:00" }
```

`status` is `waiting` (for llama-server, a key or the model to load) ·
`running` · `stopping` · `completed` · `failed` · `stopped` · `interrupted`
(the server stopped mid-run; set at its next start). `stopped_by` appears
once a Stop was requested: `user` for the `stop` command (§7.4j), `server`
for a shutdown; the client shows a `<kodo_crit>` callout only for `user`.
`kind` is `basics` for the Basics test suite, else `benchmark`. While `job` is set, `interactive` is
`false` — the lock comes from the job record, so it survives a reload, a
resume and a server restart.

### 5.2 `agent.started` / `agent.finished` — invocation boundaries

```json
{ "type": "agent.started", "agent": "test_designer", "component": "AUTH" | null }
```

```json
{ "type": "agent.finished", "agent": "test_designer", "component": "AUTH" | null,
  "status": "ok" }
```

`agent` is the sub-agent's name; `component` is the responsibility code currently under work (or `null`).

### 5.3 `agent.tokens` / `agent.thinking` — streamed LLM output

Streamed via the stream kinds (§2.3). Assistant text:

```json
{ "kind": "stream_chunk", "correlation_id": "<stream id>",
  "payload": { "type": "agent.tokens", "text": "...delta..." } }
```

Extended-thinking text uses the same shape under a different kind:

```json
{ "kind": "thinking_chunk", "correlation_id": "<stream id>",
  "payload": { "type": "agent.thinking", "text": "...delta..." } }
```

Both are terminated by a single `stream_end` (empty payload) sharing the `correlation_id`. The panel renders thinking in a collapsible block, separate from the assistant response.

The streamed text is not just a UI artifact: the engine accumulates it into a `{"type": "thinking", "thinking": ...}` content block on the assistant `Message` it appends to context (see SESSIONS.md "Thinking blocks"), so it is replayed back to the model on the next call and persisted in `session.jsonl` across reloads, the same way `tool_use` blocks already were.

### 5.4 `llm.turn_start` — an LLM call is beginning

Emitted just before each `stream_query` so the panel can show an "awaiting" indicator before the first token arrives. This live event is the *only* thing driving that indicator during a connected session; `state.awaiting_first_chunk` (§5.1) is its reconnect-safe counterpart — the snapshot a client reads on a fresh `hello`/`state` to reconstruct the same indicator when it missed the live event (e.g. it fired before a reload).

```json
{ "type": "llm.turn_start", "agent": "guide", "model": "claude-sonnet-4-6" }
```

### 5.5 `agent.tool_call_prep` — visible tool invocations

Emitted before **every** dispatched tool call so the panel can show a one-line activity entry. Note this precedes the security gate (§6 in SECURITY.md): the card appears before it's known whether the call will be judged, ask the user for permission, or run immediately.

```json
{ "type": "agent.tool_call_prep",
  "tool_name": "run_command",
  "description": "Run a shell command",
  "tool_call_id": "<tool_use block id>" }
```

`description` is the tool's `user_description` (a short UI label from the `ToolSpec`), never the model-facing schema. The panel decides which tool calls are worth surfacing. `tool_call_id` is the LLM `tool_use` block id; it correlates this event with the follow-up `agent.tool_call_in_progress` (§5.5a), `agent.tool_call_detail` (§5.5b), and with the persisted tool-call document. `run_command` and `kodo_web_search` additionally carry `timeout_seconds` (for `kodo_web_search`, the caller's `timeout` input or `_DEFAULT_WEB_SEARCH_TIMEOUT_S` when omitted), driving each one's elapsed-vs-timeout progress bar.

### 5.5a `agent.tool_call_in_progress` — execution genuinely starting

Emitted for `run_command` and `kodo_web_search` only, right after the security gate clears (allowed outright, or the user granted permission via `prompt.permission`) and immediately before the tool handler actually runs.

```json
{ "type": "agent.tool_call_in_progress", "tool_call_id": "<tool_use block id>" }
```

Exists solely to fix each progress bar's clock: `agent.tool_call_prep` can arrive well before execution truly begins (a SMART-mode judge round, or a `prompt.permission` wait on the user, can both take much longer than the call's own timeout). The panel does not start the "Waiting for tool output" / "Web Search" progress bar's `startedAt` until this event arrives, so the bar's elapsed time reflects real run time, not gate-wait time (see SECURITY.md §6 for the full sequencing).

A screened `run_command` call (§5.5f) can run more than once. The event is then sent once per run, right before the command starts, and each one restarts the clock.

### 5.5b `agent.tool_call_detail` — customer-visible input/output + doc link

Emitted **after** a tool call is dispatched and its output normalized. Carries the customer-visible projection of the call (driven by the `ToolSpec`'s `input_visibility` / `output_visibility` maps), the absolute path of the persisted Markdown document (full input + output, for the user to open), and the engine-owned `schema_compliance` flag.

```json
{ "type": "agent.tool_call_detail",
  "tool_call_id": "<tool_use block id>",
  "file": "/abs/path/.kodo/sessions/<id>/toolcalls/<tool_use_id>.md",
  "rows": [
    { "name": "command", "value": "pytest -q", "source": "input", "visibility": "always" },
    { "name": "exit_code", "value": "0", "source": "output", "visibility": "always" },
    { "name": "stdout", "value": "...", "source": "output", "visibility": "visible" }
  ],
  "schema_compliance": true,
  "checkpoint": { "root": "/abs/path/to/root", "sha": "<commit sha>", "parent": "<parent sha>" } }
```

Each row is one property the customer may see: `always` rows are shown in full, `visible` rows are cropped client-side (3 lines / 200 chars); `hidden` properties (and any property absent from the visibility map) are omitted entirely. The panel renders these rows as a clickable table beneath the `agent.tool_call_prep` one-liner; clicking opens `file`. On reconnect the same fields ride along on `session.history` `tool_call` entries (`rows`, `detailFile`, `schemaCompliance`).

`file` is written by `kodo.state._toolcall_store` (`render_tool_call_markdown`), a generic JSON→Markdown renderer: keys become headings, scalars render inline, and a multi-line or long (>120 char) scalar becomes a fenced code block. kodo-vsix opens it with VS Code's `markdown.showPreview`, so the document must be **valid CommonMark**, and two rules protect that:

- **The fence is as long as the value needs, never a fixed ```` ``` ````.** Field values are routinely Markdown in their own right — a planner's `codebase_context`, a sub-agent's report, a file excerpt — and carry their own fences. CommonMark closes a fenced block at the first line whose backtick run is at least as long as the opener, so a fixed three-backtick fence is terminated by the value's *first inner fence*: the rest of that value escapes into the document (its headings become real headings, its indented lines reflow as prose) and its inner closing fence re-opens a block that swallows the following fields. The renderer therefore opens with one backtick more than the longest run anywhere in the value (`_fence_for`).
- **A multi-line element of an all-scalar list is indented into its bullet.** A fenced block only belongs to a list item if its continuation lines are indented past the `- ` marker; otherwise the opener sits alone in the bullet and the content escapes the list.

Both rules are regression-tested in `test/test_toolcall_store.py`, which scans the rendered document with the real CommonMark fence rule rather than matching substrings.

`diff` (omitted from the example above) is `null` unless the call kept a before/after copy of a file it changed (`TransientStore.write_diff_files`, under `toolcalls/<tool_use_id>_diff/`). When present it is `{"label", "prev_path", "new_path"}`, with absolute paths to the two copies on the server's machine; on reconnect it rides along on `session.history` `tool_call` entries as `diff: {label, prevPath, newPath}`. The panel renders a "Click here to open a diff view of <label>" link. kodo-vsix reads both files on the extension host and renders them in its own diff overlay (`DiffPanel`, the same view the Edit Control review uses, §6.9), not in a VS Code diff editor tab. Removed lines are red and added lines green. A line that keeps at least half of its old characters (character LCS ÷ old length, leading/trailing whitespace ignored) is shown on both sides as *modified*, with only its changed words highlighted.

`checkpoint` is `null` unless the call was a `filesystem`/`edit_file`/`create_file`/`create_directory`/`run_command` dispatch in the **problem-solving** workflow that produced a commit in that path's per-root shadow mirror (see §7.4c). When present, the panel renders an "↩ undo this change" link next to the `agent.tool_call_prep` line and a "⟲ Rollback to this state" control below the detail table; both are absent when `checkpoint` is `null` (e.g. every call in the Guided workflow, or a no-op in Problem Solver).

A successful (`success: true`, §5.5a) `create_file`/`edit_file` call's `path` output row, or `filesystem`'s `copy_file`/`move_file` `destination` row, also drives a "📂 open this file" link next to the checkpoint controls (`openablePath` in kodo-vsix's `webview/SessionEntryView.tsx`). That value is the agent's *logical* path (folder-name-prefixed, per each tool's own `path`/`destination` description) — kodo-vsix resolves it client-side against its own `workspace.folders` folder map (§7, `resolveLogicalPath` in `src/logical-path.ts`), the same map the server resolves the call's `path` against via `LogicalPathResolver`/`resolve_logical` (`kodo.tools._paths`), rather than against the single project root — resolving against the root instead double-counts that root's own folder name in a single-root workspace, and picks the wrong root once more than one folder is open. The link is suppressed (`resolveLogicalPath` returns `null`, or `openablePath` never calls it) when `success` is not `true` — a rejected Edit Control review still echoes `path` back, but nothing was written there — or when the call resolved under a `temporary: true` scratch directory, whose real on-disk location the client is never told.

### 5.5c `tool.incompliant` — output did not match its schema

Emitted when a tool's raw output did not conform to its declared `output_schema` and the engine had to repair it (drop undeclared fields and/or backfill missing required ones with empty strings, then set `schema_compliance: false` on the result the agent sees). Drives a VSIX error message box naming the tool.

```json
{ "type": "tool.incompliant",
  "tool_name": "run_command",
  "external_name": "Run Command",
  "user_description": "Run a shell command" }
```

`schema_compliance` is **engine-owned**: it is never declared in a `ToolSpec.output_schema`; the engine augments every output schema (the one shown to agents) and every result in-flight to carry it.

### 5.5d `checkpoint.state` — broadcast one root's checkpoint list

Pushed after any successful `checkpoint.undo`/`.redo`/`.rollback`/`.roll_forward` (§7.4c) — a single action can change every other entry's eligible undo/redo/rollback/roll-forward action for that root — and also after a fresh mutating tool call's own commit (it advances `current_index` past every earlier entry on that root, so their "Rollback to this state" links would otherwise go stale). Lets the panel recompute every tool-call card's checkpoint controls for that root in one pass, not just the one acted on.

```json
{ "type": "checkpoint.state",
  "root": "/abs/path/to/root",
  "current_index": 3,
  "entries": [ { "sha": "<commit sha>", "undone": false }, ... ] }
```

`entries` is the root's full, flat, chronological checkpoint list; `current_index` is the root's current position in it. Same shape as the `checkpoint.list.done` response (§7.4d) and the `checkpoint.<verb>.done` responses (§7.4c).

### 5.5e `web_search.note` — live narration from the web_search agent

Emitted by `_run_web_search_agent` (doc/WEB_SEARCH.md §6) once per tool-loop round in which the agent produced free text — its own account of what it just decided/did, required by its prompt ("Narrating Your Work"). Drives the "Web Search is in progress" collapsible block shown beneath the `kodo_web_search` call's card.

```json
{ "type": "web_search.note",
  "tool_call_id": "<tool_use block id>",
  "text": "Google looks the most promising for this query; trying it first." }
```

`tool_call_id` correlates this event with the `kodo_web_search` call's own `agent.tool_call_prep` (§5.5) and, like `run_command`, its `agent.tool_call_prep` also carries `timeout_seconds` and it receives `agent.tool_call_in_progress` (§5.5a) — so the panel can show the same elapsed-vs-timeout progress bar below the narration block.

Live-only on the wire: a crash mid-run loses whatever notes weren't flushed yet. The durable copy is a best-effort sidecar file the engine writes once the run ends (`TransientStore.write_web_search_notes`, keyed by `tool_call_id`, never `session.jsonl`/the subsession log — see doc/WEB_SEARCH.md §6 for why), replayed on reload as the `tool_call` entry's `webSearchNotes: string[]` field (§5.11) rather than by replaying this event.

### 5.5f `security.screening` — where a screened command is

Sent for a `run_command` call that Kōdo would have asked about and that runs in the sandbox instead (doc/COMMAND_SCREENING.md §9).

```json
{ "type": "security.screening", "tool_call_id": "<tool_use block id>",
  "stage": "review" | "confined_run" | "rerun" | "done" }
```

- `review` — the security expert is checking the command, before or after a run.
- `confined_run` — the first run in the sandbox. `rerun` — a later one, with wider access. An `agent.tool_call_in_progress` (§5.5a) follows each.
- `done` — the screening is over. It is always sent when the call ends, also after a denial, an error or a Stop. It is also sent before a run without the sandbox, which has no stage of its own, so a call can send it twice.

The client shows a line on the card for the first three. It stops the timeout clock on `review` and `done`, and when a `prompt.permission` for the same call opens. `state.screening_active` (§5.1) repeats the last stage. The event is not persisted.

### 5.6 `review.started` / `review.verdict` / `review.findings` — review activity

`review.started`/`review.verdict` are intentionally low-fidelity: the design is for the user to see that critic loops are happening and roughly how they go, but not file content or diffs. **Emitted by the server, but the VSIX client has no handler for either** — they arrive and are silently dropped. `review.findings` below is what the UI actually renders.

```json
{ "type": "review.started",
  "reviewer_name": "functional_design_critic",
  "target_filename": "specs/design/auth.md",
  "target_type": "document" }
```

```json
{ "type": "review.verdict",
  "reviewer_name": "functional_design_critic",
  "target_filename": "specs/design/auth.md",
  "verdict": "accepted" | "needs_revision" | "pending_acceptance",
  "concern_count": 3 }
```

`target_filename` is now the document's real, project-relative path (previously an 8-character artifact-id prefix the panel couldn't open) — content still stays off the wire, just the path. `verdict` is whatever `kodo.tools.document_status` derives from the file's evolution log *and* this session's findings backlog after the engine applies the critic's returned findings (STATE_AND_LIFECYCLE.md §1.2, doc/FINDINGS.md), not a value the critic invents — critics no longer return a verdict at all. The event also carries `outstanding`/`opened`/`closed` counters for the round (nothing in kodo-vsix consumes this event today).

#### `review.findings` — the user-only findings table

The one place the user is told *what* a reviewer objected to rather than just how many things it found. Emitted after every round that could have changed a work product's backlog: each critic round, and each trip through the user approval gate (`reviewer_name: "user"`). Silent when the backlog is empty.

```json
{ "type": "review.findings",
  "work_product_id": "billing-service/architect",
  "agent": "architect",
  "reviewer_name": "architect_critic",
  "iteration": 2,
  "max_rounds": 5,
  "paths": ["billing-service/specs/architecture.md"],
  "findings": [
    { "id": "billing_architect_architecture_md_12",
      "kind": "gap",
      "description": "no responsibility covers session expiry",
      "state": "outstanding",
      "reported_by": "architect_critic",
      "locations": [
        { "path": "billing-service/specs/architecture.md",
          "first_line": 12, "last_line": null, "excerpt": "## Auth" } ] } ] }
```

`agent` is the **author** that owns the work product, not the reviewer. `iteration`/`max_rounds` are the round counter, so the user can see the loop converging. `findings` is the whole backlog — `fixed` entries included, since they are the record of what the loop has closed.

**No LLM ever sees this**, and that is structural rather than a convention: the engine persists it as a *marker*, and markers carry no `role`, so they are never rebuilt into the model's message history. The author reaches the same backlog through its own `get_findings` tool, a separate path with its own auto-scoping.

Findings arrive **pre-sorted for display** (`kodo.findings.sort_for_display`): outstanding before fixed, then by the first location's path, then line, then id. Sorting server-side keeps one implementation of the order rather than one per client — a client renders the given order and does not re-sort. **One row is one finding**, placed by its first location; `locations` is a list precisely so a cross-file defect stays a single finding (doc/FINDINGS.md), and splitting it per location would undo that.

Persisted as a `review_findings` marker and replayed by `session.history` in the client's camelCase shape (`workProductId`, `reviewerName`, `maxRounds`, `reportedBy`, `firstLine`, `lastLine`), so a reloaded table is identical to the live one.

### 5.6a `plan.state` / `plan.conflict_critical` — the session's work plan

Spec: [PLANNING.md](PLANNING.md).

#### `plan.state` — the plan widget

The whole current state of this session's work plan. Emitted when a `planner: true` sub-agent's result creates it (`reason: "created"`), and on every `get_plan` (`"read"`), `plan_step_forward` (`"step"`) and `plan_step_forward {abandon_plan: true}` (`"abandoned"`) call.

```json
{ "type": "plan.state",
  "reason": "step",
  "created_by": "planner",
  "context": "the parser lives in src/parse.py; the CLI calls it from main()",
  "tasks": [
    { "id": 1, "title": "Extract the parser", "status": "done" },
    { "id": 2, "title": "Rewire the CLI", "status": "in_progress" },
    { "id": 3, "title": "Migrate the config loader", "status": "not_started" } ],
  "current_task": 2,
  "complete": false,
  "abandoned": false,
  "abandon_reason": "",
  "issue": "" }
```

`status` is one of `not_started` / `in_progress` / `done` — **there is no `failed`**; a plan only moves forward (PLANNING.md §3). `current_task` is `null` both *before* the first step and *after* the last, so `complete` is the only thing that distinguishes "not begun" from "finished".

`abandoned` marks a plan closed **without** being finished (PLANNING.md §4): its unfinished tasks deliberately keep their statuses, so render them as given — the record says how far the work got, and an abandoned plan is not a complete one. `abandon_reason` carries why, or is empty. `issue` is a warning for this card, set only on a `created` event whose planner reported tasks the engine could not use (PLANNING.md §8); it describes the event, not the plan, so it never repeats on later reads. `reason` is never shown to a model; it exists so the widget can title itself.

Unlike `review.findings` this is **not** user-only *information* — it is a user-only *rendering*. The model is handed the identical state as that tool call's own JSON result, so the widget adds nothing to its context and the two cannot disagree. The marker still carries no `role`, so the widget itself never enters any message history.

Statuses arrive **already derived** server-side from the plan log (`kodo.plan.derive_state`); a client renders them as given and never recomputes one from a step count. Persisted as a `plan_state` marker and replayed by `session.history` in the client's camelCase shape (`createdBy`, `currentTask`) — each snapshot keeping the statuses it was emitted with, deliberately **not** restamped with the plan's state today, so the feed reads as a record of the plan advancing.

#### `plan.conflict_critical` — a re-plan over an unfinished plan

```json
{ "type": "plan.conflict_critical",
  "message": "planner returned a new plan while the current plan still has 2 unfinished task(s): …" }
```

The one hard failure in the planning feature (PLANNING.md §4): a planner returned a plan while the live one was still **open** — neither finished nor abandoned. (The legal route is `plan_step_forward {abandon_plan: true}` first; the message says so.) The client renders it as a red `<kodo_crit>` callout, and the session phase goes to `stopped` in the same breath (a `state` event follows) — the turn ends, though the worker keeps serving later prompts. Client-only, like the stuck-agent criticals — the agent is never told, because the session is ending. Persisted as a `plan_conflict_critical` marker and replayed on reload.

### 5.7 `usage.update` — usage accounting

Pushed after each LLM call, plus once (with `last_call_tokens: null`) right after every `hello.ack` (§5.1) so a (re)connecting client sees the current running totals without waiting for the next call.

```json
{ "type": "usage.update",
  "cumulative_usd": 1.42,
  "cumulative_input_tokens": 128450,
  "cumulative_input_tokens_uncached": 94200,
  "cumulative_output_tokens": 8320,
  "duration_seconds": 3.218,
  "last_call_tokens": {
    "input": 8421, "output": 1203, "cache_write": 0, "cache_read": 12044
  },
  "model": "claude-sonnet-4-6",
  "breakdown": {},
  "usd_cost": 0.031,
  "stop_reason": "end_turn",
  "agent": "guide" }
```

`duration_seconds` is the server-measured wall time of that LLM call. The panel formats `last_call_tokens` into its status line. `usd_cost` is this one call's own cost (as opposed to the running `cumulative_usd`); `stop_reason` and `agent` (the agent — main top-level agent or sub-agent — that made the call) are audit-only, not rendered. All three are also persisted on the `usage` marker this event's twin (`EngineEmitters.emit_usage`) writes to whichever log is currently active — this is the single per-call audit record; there is no separate per-agent log.

The three `cumulative_*_tokens` fields are the session's running token totals — **combined across the main session and every subsession** (folded in through `EngineEmitters.add_tokens_from_usage` regardless of which is active), and, unlike `cumulative_usd`, **persisted** (`kodo.state.TransientStore.add_tokens` → `transient.json`'s `cumulative_input_tokens`/`cumulative_input_tokens_uncached`/`cumulative_output_tokens`) so they keep counting from where they left off across a resume instead of resetting to zero with a fresh engine process:

- `cumulative_input_tokens` — every input token processed so far, cached or not (`Usage.input_tokens + Usage.cache_read_tokens + Usage.cache_write_tokens`, summed per call).
- `cumulative_input_tokens_uncached` — the subset of the above that were **not** served from cache (`Usage.input_tokens` alone). Equal to `cumulative_input_tokens` for a session that has never made a caching cloud call — a local-only model always reports `cache_write`/`cache_read` as `0` (no caching concept), so the two figures only diverge once a cloud call's prompt cache actually kicks in. kodo-vsix's status line shows this figure only when it diverges from the total, per this rule.
- `cumulative_output_tokens` — every generated output token so far (`Usage.output_tokens`, summed per call).

Folded into the running totals from four call sites: the main/subsession turn loop (`_turns.py`) and the engine-driven *silent* calls — compaction's summarization turn, the web-search agent's tool loop and the security expert's reviews, all in `_llm.py` (`_run_silent_return_turn`/`_run_silent_tool_loop_turn`). Session titling does **not** go through this path — it runs against its own dedicated local titler server, tracked by neither `cumulative_usd` nor the token totals.

### 5.7a `context.stats` / `context.compacting` / `context.compacted` — context gauge & compaction

The engine measures the top-level agent's main context after every turn and pushes `context.stats` (also on every `state` change, so the gauge and the header **Compact now** button stay in sync with the phase):

```json
{ "type": "context.stats",
  "current_tokens": 184320, "limit_tokens": 1000000, "percent": 18.4,
  "can_compact": true,
  "subsession": { "current_tokens": 38912, "limit_tokens": 131072, "percent": 29.7 } }
```

`current_tokens` = the last turn's `input + cache_read + cache_write + output` (≈ the next call's context), or a char-based estimate right after a compaction. `limit_tokens` is the **current model's** context window (per-model `context_window` in the LLM registry — *not* a global setting), so it changes when the model changes. `can_compact` is `true` only while the top-level agent is idle (`phase == "awaiting_user"`), no compaction is running, there is context, and the `kodo_compactor` agent is registered — the client gates its **Compact now** button on it.

`subsession` mirrors the same three fields (never `can_compact` — compaction only ever applies to the main context) for whichever sub-agent subsession is currently running, measured against *that subsession's own model's* context window (a sub-agent can run on a different model than the main top-level agent). It is `null` whenever no subsession is active. The client shows a second "subsession context: …" readout next to the main gauge exactly while this is non-null, and hides it the instant the subsession ends (`subsession.ended`, §5.x) — see `ContextCompactor.note_subsession_context`/`clear_subsession_context` in `_compaction.py`.

When context reaches 90% of `limit_tokens` the engine compacts automatically (the user can also force it via `compact.now`, §7.2a; and switching to a smaller-window model auto-compacts with the outgoing model — STATE_AND_LIFECYCLE.md §4.5). A run is bracketed by `context.compacting` (drives a "Compacting context, please hold on" indicator):

```json
{ "type": "context.compacting", "active": true }
```

and concluded by `context.compacted`, which drops a clickable "✦ Context compacted" divider into the feed (expandable to reveal the full `summary` — the exact post-compaction context — styled like a thinking block):

```json
{ "type": "context.compacted",
  "summary_excerpt": "Goal: …", "summary": "Goal: … (full prior-context block)",
  "tokens_before": 230400, "tokens_after": 5120 }
```

`summary_excerpt` is a ≤280-char preview; `summary` is the full prior-context block. `session.history` replays the same shape (camelCase `summaryExcerpt`/`summary`) on reload.

The full conversation stays visible (a `compaction` marker is written to `session.jsonl`; the pre-compaction transcript is kept as audit and replayed by `session.history`, but is no longer sent to the LLM — only the summary plus later messages are). See STATE_AND_LIFECYCLE.md §4.5. The older `guide.compacted` (§5.13) is superseded by these events and is not emitted.

### 5.8 `autonomous.changed` — mode dropped by the engine

Pushed when the engine itself turns autonomous mode off (the Guide's `disable_autonomous_mode` tool), as opposed to a user toggle. The client persists the new value and notifies the user.

```json
{ "type": "autonomous.changed", "autonomous": false }
```

### 5.9 `user.attachments` — stored prompt attachments

Emitted right after a submitted prompt's file attachments (§7.1) are validated, copied into the session, and persisted. Carries each stored copy's absolute path so the client retargets the just-sent user bubble's clickable chips at the durable copies (not the originals). Emitted whenever the prompt carried any attachment paths — including an **empty** `attachments` array when every file was rejected — so the client always reconciles its optimistic chips with the authoritative stored set.

```json
{ "type": "user.attachments", "attachments": [ { "name": "config.py", "path": "/Users/me/.kodo/sessions/1748.../attachments/ab12cd34__config.py" } ] }
```

### 5.9a `session.name` — session title

The human-readable name of the session, derived from the first prompt and persisted to `meta.json`. `SessionTitler` (`runtime/_engine/_titling.py`) picks one of two paths by word count, both fire-and-forget from the queue worker (never awaited), so neither can delay the main agent's turn the way the old `session_titler` sub-agent (a full LLM call through the main chat model, 10-15s) used to:

- **≤8 words** (`_MAX_TITLE_WORDS`): the title is the prompt itself, sanitized — deterministic, instant, no LLM call.
- **>8 words**: the title is produced by `kodo.titling.generate_title` — two guardrailed chat-completion calls (a draft, then a refine pass that repairs a nonsensical or abruptly-ending draft and shortens one over 8 words) to a small, dedicated llama-server running `unsloth/Qwen3-0.6B-GGUF` (its own process, own port, doc/INTERNALS.md §10c; genuinely async I/O, awaited directly). If that call raises or returns a degenerate/unacceptable title (outside the 2-8 word band), the titler falls back to the prompt's own words instead (the same sanitize-and-clamp-to-8 path the ≤8-word case uses) — so a summarizer failure no longer leaves the session unnamed.

Both paths run through the same `_sanitize_title`, so every title — model-generated or taken verbatim from the prompt — ends up pure alphanumeric: any run of non-alphanumeric characters (punctuation, quotes, symbols) is collapsed to a single word separator and dropped, then each word is Title Cased with exactly one space between words, clamped to at most 8 words. No comma, period, apostrophe, or symbol ever survives into a title.

Replayed once after `hello.ack` with the current name (default `"Unnamed Session"`), then pushed again when a title is generated. The client renames the editor tab and the session header.

```json
{ "type": "session.name", "session_id": "...", "name": "Library Inventory API" }
```

### 5.9b `session.naming` — titler in flight

Brackets the summarizer call for a prompt over `_MAX_TITLE_WORDS` (which streams nothing) so the client can show a "Naming session …" indicator instead of an unexplained pause. Emitted `true` before the call and `false` when it finishes (success or failure). Not emitted for the short-prompt path (`_report_short_title`), since it's synchronous and has no wall-clock gap to signal.

```json
{ "type": "session.naming", "active": true }
```

### 5.9b.1 `security.judging` — RETIRED

Formerly bracketed the security layer's silent SMART-mode intent-judge LLM call. The LLM judge was replaced by the deterministic heuristic rule engine (SECURITY.md §3.2, SECURITY_RULES_PLAN.md), whose verdicts are effectively instant — there is no gap to indicate. The event is no longer emitted and the constant is removed; clients must not rely on it.

### 5.9c `workspace.add_folder` — RETIRED

Formerly asked the extension to add a freshly scaffolded project directory to the open workspace (`vscode.workspace.updateWorkspaceFolders`), fire-and-forget; from 2026-09-14 only the `project.create` message (§6.10a) still sent it, the `scaffold_new_project` tool having moved to the waited-on `workspace.confirm_folder` (§6.11, also retired). **Since 2026-12-21 Kōdo never adds a folder to the editor window by itself**: adding a window's first folder, or a second one, makes VS Code reload the window, and that reload is now the user's call. A scaffolded project becomes the session's working directory instead (`state.working_dir`, §5.1), shown under the session name with a button that adds it to the workspace — the extension's `addWorkspaceFolder`, which still arms window-id continuity (§7.1a) before a reload-inducing add. The event is no longer emitted and the constant is removed.

### 5.9d `security.rule_added` — a Phase 2 "always allow" rule was just granted

Pushed right after a `prompt.permission` response grants a rule (§6.7), or `security.add_rule` adds one (§7.7) — the user's own record of what they chose, distinct from the gated tool call's own card. Also persisted as a `security_rule_added` marker (`{type: "security_rule_added", scope, executable, subcommand, ts}`) so it replays via `session.history` on reload (§5.11). Rendered as a non-context, informational feed entry (`exclude_from_context: true`) — never sent to the LLM.

```json
{ "type": "security.rule_added", "scope": "session" | "global", "executable": "git", "subcommand": "push" }
```

`scope`/`executable`/`subcommand` are exactly the granted shape — same fields and same "resolved absolute path in `subcommand`" convention for a workspace-escape/path rule as `rule_offer` on `prompt.permission` (§6.7). One event per granted part: a compound command whose response grants more than one part's rule fires this once per grant, in the order `add_security_rule`/`add_security_path_rule` are called.

### 5.9e `agent.nudge` — a watchdog course-correction (doc/STUCK_DETECTION.md §2.5)

Fired right after any watchdog detector injects a course-correction into an agent's turn: an ordinary stall nudge, the missing-`return_result` reminder, or either mid-stream detector's notice (cyclic-thinking §2.7, think-in-tool-call §2.9, tool-call-cyclic §2.10) — either immediately (autonomous mode, interactive mode with `stuck_detection.auto_unstuck_interactive`, or a mid-stream detector, which is always immediate), or once the user answers "unstick" on a `prompt.stuck_alert` (§6.8). The nudge itself is a real `user`- or `assistant`-role turn the agent responds to/reads back (so the token stream that follows makes sense as a continuation), but the client never typed it and has no local echo, so this event — not the injected text — is what the feed renders in its place.

```json
{ "type": "agent.nudge", "ui_text": "Kōdo noticed the Problem Solver appeared to stop mid-task (its last turn ended with no tool call and no visible response) and continued it automatically.", "reasons": ["empty_final_turn"], "mode": "auto", "source": "stall" }
```

`ui_text` is a ready-to-render, one-sentence explanation; `reasons` are the matched red-flag/detector codes (`kodo.runtime._engine._watchdog.RedFlag.code`, or a single source-specific code for the mid-stream detectors — extensible, see doc/STUCK_DETECTION.md); `mode` is `"auto"` (autonomous mode, or interactive with `auto_unstuck_interactive`) or `"manual"` (the user clicked "Unstick it"); `source` identifies which detector fired — one of `"stall"`, `"missing_return_result"`, `"cyclic_thinking"`, `"think_in_tool_call"`, `"tool_call_cyclic"`, `"repeated_tool_call"` — and is what kodo-vsix's reducer switches on to decide whether replaying this also needs to flush a live mid-stream buffer (thinking or tool-call-argument display), since only the three mid-stream sources ever fire with one still populated (`"stall"`, `"missing_return_result"` and `"repeated_tool_call"` all fire at a round boundary with nothing buffered, so they need no reducer branch of their own). Also persisted as a `nudge`-*kind* message (`{role: "user" | "assistant", content: <the LLM-visible text>, kind: "nudge", detail: {ui_text, reasons, mode, source}}`) — not a bare marker, since it must round-trip into the live LLM context on resume too — so it replays via `session.history` (§5.11) the same way. Rendered as a non-context, informational feed entry (`exclude_from_context: true`) — the LLM-facing `content` never appears in the feed, only `ui_text`/`reasons`/`mode`/`source`. `role` is `"user"` for every source except `"repeated_tool_call"`, which alone is `"assistant"`. The role tracks user/assistant alternation, not the notice's voice: `"stall"`/`"missing_return_result"` land at a round boundary, and `"cyclic_thinking"`/`"think_in_tool_call"`/`"tool_call_cyclic"` all abort mid-stream with no tool calls parsed — so in every one of those cases the round's own **assistant** message has just been appended and the nudge must be a user turn, while `"repeated_tool_call"` lands directly after a `tool_result` **user** message and must be an assistant one. (`"cyclic_thinking"` and `"tool_call_cyclic"` were `"assistant"` until 2026-09-05; llama.cpp's chat templates rejected the resulting two-assistants-in-a-row with a 400, killing the very turn the nudge was meant to recover. Their `ui_text` is still the first-person sentence it always was — only the LLM-visible `content` became second-person to match the role, so nothing the client renders changed.)

Unifies what used to be two separate events (`agent.unstuck_nudge`, `agent.cyclic_thinking_notice`) carrying the identical shape under different names and — worse — rendered inconsistently on the client (2026-08-03). Old sessions persisted under either legacy `kind` still replay correctly: `HistoryProjector` (`_history.py`) reshapes both into this same `{type: "nudge", ...}` entry.

### 5.9f `agent.stuck_critical` — the stuck-agent watchdog gave up on a top-level agent turn

Fired when a top-level agent turn stalls a *second* consecutive time since its last real response (doc/STUCK_DETECTION.md §2.4a) — the one nudge already sent (§5.9e) did not get the model unstuck, so nudging (or asking via `prompt.stuck_alert`) a second time is skipped and the turn ends instead.

```json
{ "type": "agent.stuck_critical", "message": "Kōdo already nudged the Problem Solver once, but it stalled again right after (its last turn ended with no tool call and no visible response). Ending the turn instead of trying again — you may need to rephrase the prompt or step in." }
```

`message` is a single ready-to-render sentence. Unlike the nudge, there is no LLM-facing turn behind this event — it is entirely client-only, mirroring `error` (§5.10) rather than `agent.nudge`. Also persisted as a bare `agent_stuck_critical` marker (`{type: "agent_stuck_critical", message, ts}`, not a `kind`-tagged message) so it replays via `session.history` (§5.11).

Also fired — same event, same marker, same rendering — when the top-level agent repeats an identical tool call with an identical result for a second time after already being nudged about it (doc/STUCK_DETECTION.md §2.11). That detector deliberately reuses this event rather than adding a sixth critical type: it is the generic "this agent is stuck and I gave up" case, and unlike the three mid-stream criticals it has no live buffer for the client to flush.

### 5.9g `agent.cyclic_thinking_critical` — a second cyclic-thinking loop ended the turn

Fired when the top-level agent's thinking hits a *second* detected repetition loop since its last real response (doc/STUCK_DETECTION.md §2.7) — the notice already sent (§5.9e, `source: "cyclic_thinking"`) did not stop it from looping again, so the turn ends instead of retrying a second time. Entry-agent scope only — a sub-agent hitting its retry cap ends silently, with no critical event at all.

```json
{ "type": "agent.cyclic_thinking_critical", "message": "Kōdo detected the Problem Solver's reasoning fall into a repetitive, hallucinated thinking loop a second time and stopped it again. Ending the turn instead of trying again — you may need to rephrase the prompt or step in." }
```

`message` is a single ready-to-render sentence. Like `agent.stuck_critical`, entirely client-only — no LLM-facing turn behind this event. Also persisted as a bare `agent_cyclic_thinking_critical` marker (`{type: "agent_cyclic_thinking_critical", message}`, not a `kind`-tagged message) so it replays via `session.history` (§5.11). Kept as a distinct event/marker type from `agent.stuck_critical` (not a reuse) since the root cause and message differ.

### 5.9h `agent.think_in_tool_call_critical` / `agent.tool_call_cyclic_critical` — a second mid-stream tool-call-argument hit ended the turn

Same shape as §5.9g, one event per mid-stream tool-call-argument detector (doc/STUCK_DETECTION.md §2.9/§2.10): fired when the top-level agent hits a *second* stray `<think>` tag (`agent.think_in_tool_call_critical`) or repetition loop (`agent.tool_call_cyclic_critical`) inside tool-call arguments since its last real response — the notice already sent (§5.9e, `source: "think_in_tool_call"` / `"tool_call_cyclic"`) did not stop it from happening again.

```json
{ "type": "agent.think_in_tool_call_critical", "message": "Kōdo already told the Problem Solver once not to think inside a tool call, but it did it again in a `run_subagent` call. Ending the turn instead of trying again — you may need to rephrase the prompt or step in." }
```

`message` is a single ready-to-render sentence, entirely client-only. Also persisted as a bare `agent_think_in_tool_call_critical` / `agent_tool_call_cyclic_critical` marker (not a `kind`-tagged message) so it replays via `session.history` (§5.11) — distinct event/marker types from §5.9f/§5.9g since the root cause and message differ.

### 5.9i `session.greeting` — a brand-new session's opening greeting

Fired once per brand-new session (never for a resumed one, nor for one whose `hello` carried `greet: false` — a session about to be started by `agent.run`, §7.4h), from a background task (`runtime._engine._greeting.SessionGreeter`) kicked off the moment `hello` creates the session (§4.1) — never awaited, so it cannot delay `hello.ack` or anything else in the handshake. Replaces kodo-vsix's own previously-hardcoded empty-state placeholder ("Hello there. I'm Kodo. Ready to build something awesome.").

```json
{ "type": "session.greeting", "text": "<kodo>Hello! Ready to help you build something today — think of it like tuning an orchestra before the first note.</kodo>" }
```

`text` is a short, varied greeting written by `kodo.titling.generate_greeting` — a chat-completion call against the same dedicated titler llama-server §5.9a's summarizer uses (doc/INTERNALS.md §10c), with its own prompt: no input text, a `temperature` of `0.9` (unlike title/project-name's deterministic `0.0`) and a theme picked at random from `kodo.titling._greeting_themes.GREETING_THEMES` (72 entries — mood, industry, historical invention, an unsolved CS/math problem, a quantum-mechanics paradox, a corner of the cosmos, ...) on every call, so consecutive brand-new sessions don't open with the same line. If the titler isn't up (not installed, still starting, download in progress, ...) or the completion call fails, falls back to the same fixed default line kodo-vsix used to hardcode, rather than leaving the feed empty. Either way the text is sent (and persisted) wrapped in `<kodo>…</kodo>`, so the client's Markdown renderer shows it as Kodo's green callout.

The titler's own llama-server is started as early as possible in kodo's own startup (`server/_app._start_background`, before the `ensure_all_utils` await) precisely so it has the best chance of being warm by the time the very first `hello` arrives — but this is a best-effort head start, not a guarantee, which is exactly why the fallback above exists.

Also persisted as a `greeting` marker (`{type: "greeting", text}`) so it replays via `session.history` (§5.11) on every future reload — the user always sees their session's original greeting again. Rendered as a non-context, informational feed entry (`exclude_from_context: true`): because it is a bare marker (no `role` key), `HistoryProjector.load_main_messages` never reads it back into the live LLM context, so the coding agent itself never sees its own greeting — only the human does.

In the common case the titler's chat completion is not yet done by the time `_handle_session_hello` reads back `session.history` moments after `hello.ack`, so a freshly-connected client sees the greeting via this live event, not via the initial history replay; the persisted marker only matters from the next reload onward.

### 5.9j `session.params` — what changed since the previous prompt

Pushed when a prompt is dequeued, right before its turn starts, whenever the
session's parameters differ from the previous prompt's
([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md) §4).

```json
{ "type": "session.params", "first": false,
  "changes": [
    {"param": "llm", "label": "LLM", "from": "Qwen3.6 27B Q4_K_XL", "to": "Anthropic · Claude Opus 5"},
    {"param": "thinking", "label": "Thinking", "from": "unlimited", "to": "high",
     "from_base_llm": "Qwen36-27B", "to_base_llm": "anthropic"}] }
```

Params: `llm`, `agent`, `mode`, `edit_control`, `command_control`, `thinking`,
`profile`, `flag:<llama-server flag>`, `sampling:<parameter>`, `tier:<low…max>`,
`uniform`, `openrouter_auto`. `from`/`to` are raw values (`null` = not set);
`from_<k>`/`to_<k>` carry display context (`base_llm` for a thinking tier,
`display` for an agent's or profile's name). A row is listed when its value
changed, unless it went from the old LLM's default to the new LLM's default;
`llm` is listed whenever the LLM's identity changed. `first: true` marks a
session's first prompt: the `llm` row (with `from: null`) plus every parameter
not at its default. A session that already had a conversation before bindings
existed gets no element on its first bound prompt.

Persisted as a `session_params` marker (`{type, first, changes}`) and replayed
by `session.history` as a `{type: "session_params", first, changes}` entry; a
marker never reaches the LLM context. kodo-vsix renders it right before the
prompt it applies to.

### 5.9k `harbor.trial` — a benchmark run finished a trial

Pushed once per finished trial of a benchmark session's run (§7.4j), read from
the job directory every 2 s:

```json
{ "type": "harbor.trial", "trial": "instruction-following__SoWbobf",
  "task": "kodo/agent-basics-instruction-following",
  "arm": "kodo[kodo_problem_solver] @ local/unsloth-qwen38-27b-ud-q4-k-xl",
  "reward": 0.714, "seconds": 193.0, "exceptions": ["NonZeroAgentExitCodeError"],
  "finished": 1, "total": 1 }
```

`reward` and `seconds` are `null` when unknown; `total` is `null` until
Harbor has written the job's trial count. Persisted as a `harbor_trial` marker
with the same fields, which `session.history` replays as a
`{type: "harbor_trial", …}` entry.

### 5.9l `harbor.finished` — a benchmark run ended

```json
{ "type": "harbor.finished", "outcome": "completed", "exit_code": 0,
  "summary_markdown": "# Benchmark summary — …", "detail": "",
  "job_dir": "…", "log_path": "…" }
```

`outcome`: `completed` (the run wrote its `kodo-summary.md`), `failed` (it
didn't, it exited `2`, or something before it failed — `detail` then says
why, or holds the last 40 lines of the log), `stopped` (§7.4j Stop; the
summary covers the trials that finished) or `interrupted` (the server stopped
mid-run; written at the next start). A `state` with the final `job.status`
comes just before it. Persisted as a `harbor_finished` marker and replayed the
same way.

### 5.9m `harbor.activity` — what the agent did in a benchmark trial

**Added 2026-10-19.** The events `kodo-headless` writes to a trial's
`kodo.jsonl` ([HEADLESS.md](HEADLESS.md) §2.1), one log at a time, read from
the job directory on the host (Harbor bind-mounts the container's
`/logs/agent` there; [BENCHMARK_SESSIONS.md](BENCHMARK_SESSIONS.md) §4.8):

```json
{ "type": "harbor.activity", "trial": "instruction-following__xvzkfR3",
  "log": "3f0c9a51d2e4b786", "step": "s1-exact-output",
  "started": "2026-10-18T17:15:10.948+00:00", "first": 12,
  "events": [ { "ts": "…", "type": "tool.call", "agent": "kodo_problem_solver", … } ],
  "prompt": null }
```

`log` names the log within its trial: a multi-step trial has one per step,
and the name stays the same when Harbor moves the log under `steps/`.
`step` is that step's name once Harbor has, else `null` (the step still
running, or a single-step task). `started` is the `ts` of the log's first
event and orders a trial's logs. `first` is the position of `events[0]` among
the log's events: the client places events by position, so a chunk it already
has changes nothing, in any order. `prompt` (added 2026-10-19) is the
instruction the log's run was given (the `instruction.md` beside it), in the
first chunk that finds it, else `null`; a chunk whose only news is the prompt
has empty `events`. The client keeps the first one a log gets.

Sent two ways. While the run goes and a window is attached, every poll of the
job directory (2 s) pushes what each log gained; while no window is attached
nothing is sent or buffered. And on every `hello` (§4.1) of a benchmark
session, right after `session.history`, the server reads the job directory
again and sends every log in full, `first: 0`, live run or long finished.
Never persisted: the job directory is the record, so a deleted job directory
leaves the session with only its table and summary.

### 5.9n `agent_review.report` / `agent.handoff` — an agent review and its Agent Builder handoff

**Added 2026-10-20.** Agent Review (`kodo_agent_review`, started by
`agent.run`, §7.4h) ends with one `report_agent_review` tool call carrying
Agent Critic's verdict ([AGENT_BUILDER.md](AGENT_BUILDER.md) §5.3). The
engine, not the agent, shows it:

```json
{ "type": "agent_review.report",
  "text": "<kodo_warn>**L4 purpose**\n\n`agent_acme_x.md:12`\n\n```text\nYou help.\n```\n\nFix: Name one purpose.</kodo_warn>\n\n<kodo_info>`acme_x`: 1 concern. Rejected: 1 concern.</kodo_info>" }
```

`text` is Markdown: one `<kodo_warn>` per concern (the rule in bold, the
location as code, the quote as a fenced block, then `Fix:`), and a closing
`<kodo>` (passed) or `<kodo_info>` (concerns) with the summary. A callout tag
inside a concern can't open or close a callout: quotes are fenced, and a tag
in a rule, fix or summary is turned into inline code. Persisted as an
`agent_review` marker — `{type, text, agent, accept, concerns, summary,
question_id}`; the review record is for a resumed engine — and replayed by
`session.history` as `{type: "agent_review", text}`. Never part of an LLM
context.

When the review holds concerns, the engine fires a `prompt.question` (§6.1)
once the turn is over, with `tool_call_id` `agent-handoff-<hex>` and one
`single_choice` question whose options are `"Yes, open Agent Builder"` and
`"No"`. Any answer but `"No"` opens Agent Builder; free text counts as a yes,
and its text goes with the handoff as the user's directions. The answer is
persisted as an `agent_handoff` marker (`{type, question_id, questions,
answers, open}`), which `session.history` replays as an answered
`{type: "ask_user", toolCallId, questions, answers}` panel. A resumed engine
asks again only while no `agent_handoff` marker answers the question. On a
yes the server pushes:

```json
{ "type": "agent.handoff", "name": "kodo_agent_builder",
  "prompt": "# Agent Review: acme_x\n\nAgent Review found 1 concern in the user agent `acme_x`. …" }
```

The client opens a new tab on a brand-new session (`hello` `greet: false`),
sends `agent.set` `{name}`, and submits `prompt` with `prompt.submit` as if
the user had typed it, so the session is an ordinary interactive one.
`agent.handoff` is live only, never persisted or replayed, so a reload can't
open a second session.

### 5.9o `user.notes` — notes attached to a prompt

Sent right after a user prompt is persisted, and only when the engine attached
at least one note to it, which happens only under `notes.delivery:
"match_prompt"` (doc/NOTES.md §6.2). Modelled on `user.attachments` (§5.9),
except that there is no event for an empty set.

```json
{ "type": "user.notes",
  "notes": [ { "name": "Upload tests need the fake S3 server", "category": "testing",
               "scope": "project",
               "path": "/Users/me/proj/.kodo/notes/20261224-150211-upload-tests-need-the-fake-s3-server.md" } ] }
```

`scope` is `"global"` (`~/.kodo/notes`) or `"project"` (the working directory's
`.kodo/notes`). `path` is absolute. The client shows each note as a chip on the
user's bubble, labelled with `name`; clicking it opens the file, like an
attachment chip.

A note is attached at most once per session. The model gets the notes' headers
as part of the message; the client never sees that text, and the bubble shows
the prompt as typed.

### 5.9p `security.review` — a decision of the security expert

Sent for each review of a `run_command` call ([COMMAND_SCREENING.md](COMMAND_SCREENING.md) §9), whatever the verdict. A call that is reviewed before and after a run sends two. A command that Kōdo denies again without a review (COMMAND_SCREENING.md §6.5) sends none. The verdict is the one Kōdo acts on, after its own checks: an answer of the expert that failed a check is `ask`, and in Autonomous mode `deny`. Also persisted as a `security_review` marker, which `session.history` replays as an entry with `"type": "security_review"` and the same fields.

```json
{
  "type": "security.review",
  "tool_call_id": "toolu_…",
  "command": "make docs",
  "stage": "before_run" | "after_run",
  "verdict": "allow" | "ask" | "deny",
  "explanation": "The user asked to build the docs, and the build downloads its fonts from there.",
  "blocked": [
    { "source": "proxy", "operation": "network", "target": "fonts.example.org:443", "program": "curl" }
  ],
  "grants": [{ "kind": "host", "target": "fonts.example.org:443" }],
  "permission": { "source": "prompt" | "kodo_md_global" | "kodo_md_project" | "note", "quote": "…", "path": "…" } | null,
  "note": { "name": "…", "text": "…" } | null,
  "parts": [
    { "reason": "…", "kind": "command" | "path", "rule_offer": { "executable": "make", "subcommand": "docs" } | null }
  ],
  "ts": "2026-12-24T20:15:00+00:00"
}
```

- `source` is `kernel`, `proxy`, `rules` or `output`; `operation` is `file_write`, `file_read`, `network`, `name_lookup`, `signal` or `other`. At most 60 blocked actions are sent.
- `grants` is what an `allow` gives. For `ask` and `deny` it is what the command needs. `kind` is `write_path`, `host`, `local_host`, `socket`, `read_path`, `network` or `unconfined`; the last two have an empty `target`.
- `permission` is the sentence of the user that an `allow` rests on, whole, even when the expert quoted a part of it. `path` is the file, empty for the prompt.
- `note` is the security note the expert wrote during this review.
- `parts` are the "always allow" choices. It is empty unless the verdict is `allow`, and it is the same list for every review of one call, because `security.add_rule` names a choice by its index.
- `target`, `program` and `command` were chosen by the command. Show them as plain text.

### 5.10 `error` — unsolicited server error

For errors not tied to a specific request. Errors tied to a request are returned as `response` payloads with an `error` field (§2.2).

```json
{ "type": "error",
  "code": "runtime_error" | "empty_prompt" | "config_reload_failed" | ...,
  "message": "...",
  "recoverable": true | false }
```

`recoverable: false` indicates the engine has halted and Dev intervention is required. The client surfaces **every** `error` event both as an inline error card in the session feed and as a notification — a modal `showErrorMessage` when `recoverable: false`, a `showWarningMessage` when `recoverable: true`. (A recoverable error was previously dropped by the session-scoped handler, so an aborted turn could fail completely silently; see the 2026-07-06 silent-LLM-error fix.) For a turn-aborting `runtime_error` the worker also emits a `state` event resetting `phase` to `awaiting_user`, which clears the client's "Awaiting response" indicator and re-enables the input.

### 5.11 `session.history` — rehydrate a resumed session

Pushed once after `hello.ack` when the resumed session has prior turns, so a freshly-connected panel can replay the conversation.

```json
{ "type": "session.history",
  "entries": [ { ...session-entry... }, ... ],
  "subsessions": { "<subsession_id>": [ { ...session-entry... }, ... ], ... } }
```

**Hydration is one file at a time, never a server-side merge of several.** `entries` mirrors the main `session.jsonl` alone; `subsessions` maps every subsession referenced by an `entries` divider to that subsession's own entries, read from exactly its own `<id>.jsonl` (`HistoryProjector.full_history` — doc/SESSIONS.md). The client places each `subsessions[id]` array right after that subsession's `subsession_start` divider itself, in one deterministic pass — it never has to reconcile a flat, pre-merged array against whatever it already holds live by tool-call id (the source of several previous reconnect bugs — see doc/SESSIONS.md's "User experience (dividers)" section).

Entries mirror the WebView's session model. `user_message`, `assistant_response`, and `tool_call` entries additionally carry `ts` — the persisted line's ISO-8601 UTC timestamp (`TransientStore.__append_line` stamps every line with one on write; `HistoryProjector._message_to_entries` passes it straight through). It exists solely for kodo-vsix's opt-in "Show Timestamps" display (its own `~/.kodo/etc/ui-settings.json`, never sent to or read by the server) — no other entry kind carries it, and nothing server-side reads it back. Context-bearing entries (`user_message`, `assistant_response`, `tool_call`) and `thinking_block` are rehydrated (thinking is persisted in `session.jsonl` as part of the assistant message's content, so it survives reload and replays as a collapsible block, toggleable exactly like a live one — see SESSIONS.md "Thinking blocks"). Display-only entries `subsession_start` / `subsession_end` (the takeover dividers, now also carrying `subsessionId`) and `subagent_task` (`{content}` — the structured task brief a sub-agent was seeded with, reconstructed from its `kind="subagent_task"` seed message; rendered as a card, never as a user bubble) are also replayed, as is `nudge` (`{uiText, reasons, mode, source}` — reconstructed from its `kind="nudge"` message the same way, §5.9e; a legacy session persisted under either former `kind` — `agent_unstuck_nudge` or `cyclic_thinking_notice` — reshapes into this same entry, backward-compatibly), `agent_stuck_critical` (`{message}` — reconstructed from its bare `agent_stuck_critical` marker, §5.9f), `agent_cyclic_thinking_critical` (`{message}` — reconstructed from its bare `agent_cyclic_thinking_critical` marker, §5.9g), `agent_think_in_tool_call_critical` / `agent_tool_call_cyclic_critical` (`{message}` — reconstructed the same way, §5.9h), and a benchmark session's `harbor_job` / `harbor_trial` / `harbor_finished` markers (§5.9k, §5.9l — replayed verbatim, `{type, …}` with the live event's own snake_case fields; `harbor_job` carries the run's request, `job_dir`, `log_path` and `started_at`). Other display-only entries (status) are still ephemeral and dropped on rehydrate.

A `user_message` entry whose prompt had notes attached carries `notes: [{name, category, scope, path}]`, the same objects as in `user.notes` (§5.9o). The field is absent when there were none.

A `kodo_web_search` `tool_call` entry additionally carries `webSearchNotes: string[]` — its live narration (§5.5e), read back from the best-effort sidecar file rather than from `session.jsonl` (empty if the run was aborted before it flushed, or for every non-`kodo_web_search` tool call).

The one thing hydration never represents — by construction, not merge logic — is a **dangling tool call**: a `tool_call`/`ask_user` not yet resolved because it's still genuinely in flight (e.g. inside the currently active subsession, which only flushes at turn boundaries). The client keeps carrying that forward from its own live state, unchanged from before (kodo-vsix `reducer.ts`'s `session_history` case, the `liveOnly` carry-forward).

### 5.12 Local-model lifecycle events

These drive the sidebar's llama.cpp / model controls; they carry no workflow meaning.

```json
{ "type": "llama.state", "running": true, "model": "qwen36-27b", "port": 8080 }
{ "type": "llama.state", "running": false, "model": null, "error": "..." }
{ "type": "llamacpp.install.progress", "percent": 42, "message": "..." }
{ "type": "llamacpp.install.progress", "percent": 100, "message": "llama.cpp b9876 is already up to date.", "up_to_date": true }
{ "type": "ds4.install.progress", "percent": 52, "message": "Verifying the source tarball's SHA-256" }
```

`ds4.install.progress` (since 2026-12-19) is `ds4.install`'s stream (§7.6p), in the same shape and with the same terminal-frame guarantee as `llamacpp.install.progress`.

`percent: -1` signals failure (the `message` carries the reason). `llama.state` with `starting: true` ⟪planned⟫ may precede a running/error update; the client treats a missing `running` field as "still starting." Selecting a `custom_server_url` local entry (§7.6, doc/LLM_REGISTRY.md) reports `llama.state {running: false, model: null}` — that entry isn't a process kodo manages, so "running" here always describes kodo's *own* llama-server, which stays stopped until a kodo-managed local model is selected again.

**Every `llamacpp.install`/`llamacpp.update` stream is guaranteed to end in a terminal frame** — `percent` of exactly `100` or `-1` — including when the work fails before reporting any progress of its own (the server synthesizes the `-1` in that case, and never emits two terminal frames for one request). Clients may therefore treat the terminal frame as the sole completion signal and gate their busy state on it; kodo-vsix's `onLlamaProgress` does exactly that, and before this guarantee existed a silently-swallowed failure left its progress notification and its "install in flight" flag stuck for the lifetime of the window.

`llamacpp.update` (§7.6) streams the same `llamacpp.install.progress` shape — it is the same install flow, just entered from a different request. A single-shot `percent: 100` carrying `up_to_date: true` means the server short-circuited *before* touching the install or either llama-server: for an unpinned request, the installed build was already `>=` the latest on GitHub; the pinned-version case has no analogous short-circuit (see §7.6).

There is no `local_llm.install.progress` (or any other) byte-level download-progress event — `local_llm.install`/`local_llm.resume`/`local_llm.pause` (§7.6) are fire-and-forget, and kodo-vsix follows progress by polling `manager-state.json` directly off disk instead (doc/LOCAL_MODEL_MANAGER.md §11), independent of any WS connection.

### 5.12a `local_llm.registry_state` — local registry changed

Sent once after every `local_llm.*` / `llama_server_override.*` mutation (§7.6), on the connection that issued the request — same single-connection-reply shape as `llama.state` above, not a broadcast to other windows. `local_llm.install`/`local_llm.resume` send it **twice**: immediately (kickoff — `installed` still reflects the pre-download state) and again once the background transfer actually finishes, success or failure (doc/LOCAL_MODEL_MANAGER.md §11) — the second push is what flips `installed`/`installed_path` without the client needing to reconnect or poll for it.

```json
{ "type": "local_llm.registry_state",
  "local_registry": [ { "name": "...", "kind": "...", "user_catalog": false,
                         "historical": false,
                         "installed": true,
                         "installed_path": "/abs/path/model.gguf" | null,
                         "base_llm": "...", "quant_author": "...", "quant_type": "...",
                         "size_hint": "...", "gpu_tip": "...", "mac_tip": "...",
                         "min_memory": 32, "memory": 48,
                         "knobs": ["kv-cache", "tail-culling", "temperature",
                                   "gpu-layers", "cpu-moe", "nucleus-sampling",
                                   "context-qwen35"],
                         "knob_selections": { "kv-cache": "q8_0", "tail-culling": "medium",
                                              "temperature": "default", "gpu-layers": "-1",
                                              "cpu-moe": "", "nucleus-sampling": "off",
                                              "context-qwen35": "native" },
                         "default_profile_args": { "--ctx-size": "0", "--jinja": "",
                                                   "--reasoning-format": "auto",
                                                   "--cache-type-k": "q8_0",
                                                   "--cache-type-v": "q8_0",
                                                   "--min-p": "0.08", "--temp": "0.8",
                                                   "--n-gpu-layers": "-1" },
                         "profiles": [ { "id": "tight-vram", "name": "Tight VRAM",
                                         "description": "...",
                                         "llama_args": {"--ctx-size": "131072"} } ],
                         "active_profile": "",
                         "...": "..." } ],
  "llama_server_override_path": "/usr/local/bin/llama-server-cuda" | null,
  "detected_vram_gb": 24 | null,
  "detected_ram_gb": 64 | null,
  "thinking_families": {
    "Qwen36-27B": { "family": "qwen_reasoning_budget",
                     "tiers": ["minimal", "low", "medium", "high", "huge", "unlimited"],
                     "default": "high" },
    "GPT-OSS-20B": { "family": "gpt_oss_reasoning_effort",
                      "tiers": ["low", "medium", "high"], "default": "medium" },
    "Qwen38-Flash-Next": { "family": "qwen4exp_reasoning_effort",
                            "tiers": ["low", "medium", "xhigh"], "default": "xhigh" },
    "Qwen38-Flash-Next-DwarfStar": { "family": "ds4_qwen38_reasoning_effort",
                                      "tiers": ["off", "low", "medium", "xhigh"],
                                      "default": "xhigh" },
    "GLM-5.3-Flash": { "family": "ds4_glm_reasoning_effort",
                        "tiers": ["off", "high", "max"], "default": "high" },
    "Mistral-5-Flash-Preview": { "family": "ds4_mistral5_reasoning_effort",
                                  "tiers": ["off", "low", "high", "max"],
                                  "default": "high" },
    "Ergo": { "family": "ds4_ergo_reasoning", "tiers": ["off", "on"], "default": "on" },
    "MuseGlimmer-30B": { "family": "muse_glimmer_reasoning_strength",
                          "tiers": ["low", "medium", "high", "xhigh"], "default": "high" },
    "anthropic": { "family": "anthropic_effort",
                    "tiers": ["low", "medium", "high", "xhigh", "max"], "default": "high" },
    "google": { "family": "google_thinking_level",
                 "tiers": ["minimal", "low", "medium", "high", "xhigh"], "default": "medium" },
    "bedrock": { "family": "bedrock_effort",
                 "tiers": ["low", "medium", "high", "xhigh", "max"],
                 "default": "high" },
    "openrouter": { "family": "openrouter_reasoning_effort",
                     "tiers": ["low", "medium", "high", "max"], "default": "medium" },
    "...": "one entry per cloud vendor — see doc/LLM_REGISTRY.md §4.5a"
  },
  "knob_defs": { "tail-culling": { "id": "tail-culling", "name": "Tail culling",
                                   "description": "How aggressively unlikely tokens are …",
                                   "kind": "dropdown", "advanced": false, "default": "off",
                                   "options": [ { "id": "off", "name": "llama.cpp defaults",
                                                  "description": "…", "llama_args": {} },
                                                { "id": "medium", "name": "Medium (min-p 0.08)",
                                                  "description": "…",
                                                  "llama_args": {"--min-p": "0.08"} } ],
                                   "flag": "", "minimum": null, "maximum": null,
                                   "step": null, "unset_label": "" } },
  "llama_arg_catalog": [ { "flag": "--ctx-size", "label": "Context size", "kind": "int",
                           "category": "Context & memory", "help": "Context window in tokens. …",
                           "advanced": false, "minimum": 0, "maximum": null, "step": 1024,
                           "choices": [], "placeholder": "", "default": "0 (the GGUF's own …)",
                           "sensible_minimum": null, "sensible_maximum": null,
                           "neutral": "", "valid_values": null } ],
  "sampling_specs": [ { "name": "temperature", "kind": "float", "label": "Temperature",
                        "advanced": false, "minimum": 0.0, "maximum": 4.0,
                        "sensible_minimum": 0.0, "sensible_maximum": 2.0, "step": 0.05,
                        "neutral": "1.0", "cli_flags": ["--temp", "--temperature"],
                        "help": "Randomness. 0 is greedy/deterministic; …",
                        "valid_values": null } ] }
```

Carries the full merged registry (hardcoded + custom) so the webview can just replace its whole card list rather than patching it. `user_catalog` is `true` for an entry a file in `~/.kodo/local_llms/` defines (always `kind: "hardcoded_hf"`; an override of a shipped entry counts) and `false` for everything else — kodo-vsix labels the first *user-installed* and the remaining `hardcoded_hf` entries *built-in*, and only `user_catalog` entries can be passed to `local_llm.remove` besides `custom_*` ones (doc/LLM_REGISTRY.md §4.0). `historical` is `true` when the entry's family (`base_llm`) is superseded by a newer model of the same lab line in the same size class, or its base model was released before the server's cutoff (`kodo.llms.is_historical_family`, doc/LLM_REGISTRY.md §4.0d); kodo-vsix lists those entries under "Historical LLM quants" instead of "Modern LLM quants". `custom_*` entries and user catalog families kodo does not ship are always `false`. A client must treat a missing field (an older server) as `false`. Does **not** carry download progress (see above) — that's read off disk, not this event. `thinking_families` is keyed by `base_llm` (only entries that support a thinking-tier control appear) and is the single source the client uses to decide which control (if any) to render and what tiers/default to offer — see doc/LLM_REGISTRY.md §4.5/§4.5a. The *current* tier selection is **not** in this payload and is **not** read off settings.json any more — thinking is a per-session server-tracked value (`state.thinking_level`, §5.1, doc/SESSIONS.md), not a global one keyed by `base_llm`. The **cloud-vendor entries** (`"anthropic"`, `"openai"`, `"meta"`, `"google"`, `"alibaba"`, `"deepseek"`, `"kimi"`, `"openrouter"`, `"bedrock"`) are not derived from any local registry entry above — they are static, always-present keys, one per vendor, each carrying that vendor's own API effort vocabulary (the tier lists genuinely differ per vendor: Google has no `max`, DeepSeek/Kimi have no `medium`, Alibaba has no `minimal` or `max`). Clients must treat both the family set and the tier sets as **open** and read them from this payload rather than hardcoding either.

Each entry's launch configuration is, unlike thinking level, a **global**
per-entry selection — not session-scoped — since it changes actual
llama-server launch args and there is only one machine-wide llama-server
process to launch them on. It arrives as five fields (doc/LLM_REGISTRY.md
§4.6): `knobs` (the ids of the controls this entry's **Default profile**
offers, in display order), `knob_selections` (the current selection for each,
**resolved, never sparse** — an option id for a checkbox/dropdown knob, the
value as text for a number knob, `""` meaning "flag not emitted"),
`default_profile_args` (what those selections resolve to right now, so a
client can show the effective context size without re-implementing knob
composition), `profiles` (the entry's **user-defined** profiles — the Default
profile is not among them, it has no stored args), and `active_profile` (a
profile id, or `""` for the Default profile; a stale id is resolved back to
`""` server-side).

`knob_defs` is the payload-level table of every knob definition any entry
offers, keyed by id and **deduplicated** — all 82 built-in entries share the
same six knobs and only the three YaRN context knobs are per-family, so
repeating each definition (options, each with a paragraph of help text) on
every entry would dominate the payload. Two entries can never disagree about
what one knob id means; the server validates that at import time, so the
flattening is lossless. Clients look each id in `knobs` up here.

`llama_arg_catalog` is the curated `llama-server` flag table the user-defined
profile editor's "Add argument" picker renders from (doc/LLM_REGISTRY.md
§4.7) — one entry per `LLAMA_ARG_CATALOG` row in `kodo/llms/_arg_catalog.py`.
Static for the life of the server, like `sampling_specs`, and shipped here for
the same reason. Its sampling half is derived from `SAMPLING_PARAM_SPECS`, so
the recommended bands and the `--samplers` whitelist stay single-sourced.
Flags kodo sets per launch (`RESERVED_LLAMA_ARGS`) are never in it.

`sampling_specs` is the server's table of every tunable request-level sampling parameter, in display order — one entry per `SAMPLING_PARAM_SPECS` row in `kodo/llms/_sampling.py`. Pushed rather than hardcoded client-side for the same reason `thinking_families` is: the table already exists server-side as the single source of truth for validation, so a client copy would drift. It is static for the life of the server, which is why it rides this registry payload instead of the per-session `state` event. kodo-vsix renders the session sampling modal from it, and `llama_arg_catalog`'s sampling half is derived from it server-side — `cli_flags` doubles as validation input for `sampling.set` (§7.4f, session overrides — the only thing that is genuinely request-level and hot) and as the flag each catalog row carries.

Each entry carries **two** ranges, which do different jobs. `minimum`/`maximum` are the hard validation bounds `SamplingParams.from_json` clamps against. `sensible_minimum`/`sensible_maximum` are the much narrower *recommended* band (`null`/`null` where no accepted value is unreasonable, or the parameter isn't numeric); nothing on the **server** enforces them — an out-of-band value that reaches `SamplingParams.from_json` is still accepted and submitted verbatim, same as always. **kodo-vsix**, though, marks it with a yellow ⚠ and a tooltip naming the band in both editors, and both gate their submit action on it: the session sampling modal disables Apply and the profile editor disables Save while any field is flagged. See doc/SAMPLING.md §8d for every band and the reason for its endpoints, including why a parameter's `neutral` value is exempt from the mark. A client predating these two fields simply reads them as absent and renders no ⚠.

`valid_values` is the exact set of accepted strings for a `str_list` parameter, or `null` when any string is acceptable (every numeric parameter, and `dry_sequence_breakers`). Only `samplers` sets it, to `SAMPLER_NAMES`. Unlike the sensible range, this one **is** enforced server-side: `SamplingParams.from_json` drops an unknown entry rather than clamping it, because one bad stage name makes llama-server reject the whole request. kodo-vsix flags it with the *same* yellow ⚠ as an out-of-band value (`samplingFieldIssue` combines both checks, hard error first) rather than a distinct mark — nothing in the UI distinguishes "would be silently dropped" from "is a bad idea," only the tooltip text does — and both editors gate their submit action on it exactly like the sensible-range case, so a typo is caught before it silently vanishes instead of only being logged server-side (doc/SAMPLING.md §8d/§8e). A client predating this field simply reads it as absent and performs no such check, same fallback as the sensible-range fields.

### 5.12b `local_llm.updates_available` — reply to `local_llm.check_updates`

```json
{ "type": "local_llm.updates_available", "updatable": ["qwen36-27b-ud-q4"] }
```

Sent once the background ETag scan `local_llm.check_updates` (§7.6) kicked off finishes — not a synchronous reply, since the request itself doesn't wait for one. `updatable` is the subset of the requested names whose on-disk GGUF ETag no longer matches HuggingFace's (`LocalModelManager.check_for_update`, doc/LOCAL_MODEL_MANAGER.md §12); an empty array is still sent (not omitted) so a stale "updates available" banner from a previous scan clears on a clean rescan. Same single-connection-reply shape as `local_llm.registry_state` — not a broadcast.

### 5.13 ⟪removed⟫ — the former artifact events

`artifact.published` and `artifact.removed` were specified but never emitted, and are now meaningless: there is no artifact system to publish or remove anything from (STATE_AND_LIFECYCLE.md §1.1) — agents write real files directly, tracked by a per-document `.jsonl` evolution log instead. `guide.compacted` was superseded by the in-place `context.compacted` scheme (§5.7a) before it ever shipped. The legacy `file.change` event name is retained in the client for forward-compatibility but the engine does not emit it. A future event surfacing per-document jsonl status changes (mirroring `guided_dev_status`) would be purely additive if added.

---

## 6. Interaction prompts (server → client requests)

Every server-initiated prompt is a `kind=request` frame. The client's reply is a `kind=response` whose `correlation_id` equals the request's `id`.

### 6.1 `prompt.question` — a batched question set

Surfaced when any agent calls `ask_user` (e.g. the Narrative Author or the Problem Solver eliciting input, the Guide's own judgment-call questions, or the Guide putting a sub-agent's escalation to the user). One request carries the agent's **whole question batch**; the client renders it as an in-feed panel of question boxes and replies once, when the user clicks *Confirm and Send*. In autonomous mode `ask_user` is withheld from the agent entirely, so no `prompt.question` is emitted.

Request payload:

```json
{ "type": "prompt.question",
  "tool_call_id": "toolu_abc123",
  "questions": [
    { "question": "Which DB should the service use?",
      "kind": "single_choice",
      "options": ["PostgreSQL", "SQLite", "MySQL"] },
    { "question": "Which features are in scope?",
      "kind": "multi_choice",
      "options": ["Auth", "Billing", "Admin UI"] }
  ] }
```

- `tool_call_id` — the `ask_user` `tool_use` block id. The webview uses it to correlate this live request with the `ask_user` feed entry rebuilt from `session.history` (the `tool_use` is flushed to `session.jsonl` before dispatch, so a reconnect mid-question sees both).
- `options` are plain answer strings, the agent's top choice first. The client always appends its own free-text option, so `options` never contains an "Other". An **empty** `options` list means free-text-only.
- `kind` — `single_choice` (exactly one of: an option, or free text) or `multi_choice` (one or more; free text counts as a selection).

Response payload — one entry per question, in order:

```json
{ "type": "prompt.question.response",
  "answers": [
    { "selected": ["PostgreSQL"], "free_text": null },
    { "selected": ["Auth"], "free_text": "also CSV export" }
  ] }
```

`selected` echoes the chosen option texts verbatim (empty when the user answered only in free text); `free_text` is `null` when unused. The server normalizes malformed entries to empty answers rather than failing the tool call.

**Engine-fired questions.** Not every batch comes from `ask_user`. Once an
Agent Review turn has reported concerns, the engine itself asks whether to open
Agent Builder (§5.9n), even though that session is autonomous. Its
`tool_call_id` is `agent-handoff-<hex>`, which matches no `tool_use`; the
answered panel replays from an `agent_handoff` marker instead.

**Crash behaviour:** nothing the user has entered is persisted before *Confirm and Send*. If the server process restarts mid-question, resume re-dispatches the dangling `ask_user` call and the whole batch is re-asked from scratch (`SESSIONS.md`); no `pending_prompt` record is kept for questions (unlike approvals, §6.2). A live disconnect/reconnect that never restarts the process (a window reload) is a different, lighter case — see §8: the request is neither lost nor re-driven from scratch, it is simply re-sent verbatim once the window reconnects.

### 6.2 `prompt.approval` — document review gate

Surfaced by the engine itself — never by a sub-agent tool call — from two places: after a critic round leaves the findings backlog empty (`_record_findings`; STATE_AND_LIFECYCLE.md §8.1), and once per round of an author whose only reviewer is the user (`_run_user_review_round`; GUIDED_DEV_MODE.md §5a).

**Whether it fires at all is the author's frontmatter.** `user_review: true` opts an agent in; without it the work product is accepted with no gate. In autonomous mode, **and when Edit Control is set to `allow_all`**, the gate also auto-accepts and no `prompt.approval` is emitted (the engine writes the `accepted` jsonl entry directly). A rejection with feedback mints that comment as an outstanding finding, which is how the author sees it (doc/FINDINGS.md §3).

Request payload:

```json
{ "type": "prompt.approval",
  "gate_type": "document_review",
  "artifact_id": "billing-service/coder/AUTH" | null,
  "summary": "Review 3 files written together, starting with billing-service/src/auth.py",
  "paths": ["billing-service/src/auth.py", "billing-service/src/session.py", "..."],
  "findings": [
    { "id": "billing_narrative_author_narrative_md_4",
      "kind": "user_feedback",
      "description": "the North Star is too vague",
      "reported_by": "user",
      "locations": [{ "path": "billing-service/specs/narrative.md",
                      "first_line": 4, "last_line": null, "excerpt": "" }] }
  ] }
```

`gate_type` is always the single literal `"document_review"`. `artifact_id` is a historical field name kept for wire compatibility — since 2026-09-04 its value is the **work product id** (`<project>/<agent>[/<responsibility>]`, doc/FINDINGS.md §2), not a path and not a workspace artifact UUID.

**`paths` (added 2026-09-04) carries every file the decision covers.** A work product is accepted or rejected as one set — accepting members one at a time would permit exactly the half-accepted, unbuildable state the unit exists to prevent — so the client lists them all and offers a single Accept. One entry for a single-file set.

**`findings` carries what is still outstanding**, ordered as in the user's findings table (§5.6), so the client can offer each one for individual resolution. It is non-empty only for an author with **no critic**: with one in the loop this gate is reached only once the backlog is already empty. Its purpose is the rejection case — see the response below.

Response payload:

```json
{ "type": "prompt.approval.response",
  "action": "agree" | "feedback",
  "feedback_text": "..." | null,
  "artifact_path": "billing-service/src/session.py" | null,
  "resolved_finding_ids": ["billing_narrative_author_narrative_md_4"] }
```

`feedback_text` accompanies `action = "feedback"`. `artifact_path` (added 2026-09-04) names whichever member the user had selected when they rejected, so the engine can anchor the finding it mints from their feedback to that file; `null`/absent means the objection is about the set as a whole, and a value that is not actually a member is ignored rather than trusted.

`resolved_finding_ids` are findings the user ticked off as done. **It matters on a rejection**: an author whose only reviewer is the user would otherwise accumulate every objection ever raised in the loop, since nothing closes a finding until the whole product is finally approved — so round three's author would re-read a complaint it fixed in round one. Applied before the accept/reject branch, because the judgement stands either way. Ids are **validated, never trusted**: only one that is genuinely outstanding on this work product is closed, so a stale or malformed response cannot reach into another backlog or resurrect a fixed finding.

On `agree`, the engine appends a `review_result` (`decision: "approve"`) entry to **every member's** `.jsonl` log, then an `accepted` entry — no sub-agent call is involved; for an author with no critic it also closes whatever is left outstanding (doc/FINDINGS.md §5). On `feedback`, it appends `review_result` (`decision: "reject"`, carrying `feedback_text` as `comment`) to every member; the enclosing loop reads this as `needs_revision` and spends another round on it.

### 6.3 `api_key.request` — fetch a vendor API key

Sent (kind=request) when the engine resolves a cloud plugin and has no key in memory. The extension answers from VS Code SecretStorage, or prompts the user and stores the entered key.

Request payload:

```json
{ "type": "api_key.request", "vendor": "anthropic" }
```

Response payload (success):

```json
{ "api_key": "sk-ant-..." }
```

Response payload (user declined / no key):

```json
{ "error": "cancelled" }
```

Concurrent requests for the same vendor are serialized client-side: the second waits for the first to store the key, then returns it without a second prompt. The server may also push `api_key.revoke` (§6.4) to clear a rejected key.

This wire contract is unchanged by the named multi-key credential management
in the Cloud AI Settings webview (LLM_REGISTRY.md §6) — the extension answers
`api_key.request` with whichever key is currently marked *active* for that
vendor (falling back to the reactive add-a-key flow if none is configured
yet). The server is never aware of key names, UUIDs, or how many keys are
configured; it only ever sees the resolved secret.

**The client must always answer.** The broker's future is session-scoped, so
a disconnect does not cancel it (§8) and the engine's turn stays parked on
this request until a response arrives — an extension-side path that returns
without sending one (no extension context, an exception thrown while reading
SecretStorage) hangs the turn indefinitely rather than failing it. Every exit
from the handler therefore sends a response, `{"error": "cancelled"}` when it
has no key to give. For the same reason the client-side serialization queue
swallows failures instead of leaving a rejected promise in the chain, which
would silently skip every later request in that window.

**Vendor `bedrock` never prompts.** Its answer is a bearer token that the
extension keeps fresh on its own (§7.6n), and the server asks again before every
LLM call because the token expires during long turns. When no token can be
minted, `error` carries the reason, an expired SSO login for instance, because
that is the message the session has to show.

Before falling back to the prompt, the extension prunes any key whose
SecretStorage secret has gone missing and tells the user it did
(LLM_REGISTRY.md §6) — otherwise a key the settings UI still lists as active
produces an unexplained key prompt on every turn.

### 6.4 `api_key.revoke` — discard a stored key

A `kind=event` (no reply) telling the extension to delete a stored key, e.g. after a 401. The extension forgets whichever key was active for that vendor (LLM_REGISTRY.md §6) — the user re-adds or activates another from the Cloud AI Settings key list.

```json
{ "type": "api_key.revoke", "vendor": "anthropic" }
```

### 6.5 `hf_token.request` — fetch an active HuggingFace token

Sent (`kind=request`) on the **control connection** before every local model
download (install, resume, or update). The extension answers with the currently
active HuggingFace access token, or an empty string if none is configured. The
token is **optional** — public repos download without it; it is only required
for gated/private repositories.

Request payload:

```json
{ "type": "hf_token.request" }
```

Response payload (token configured):

```json
{ "hf_token": "hf_abc123..." }
```

Response payload (no token / cancelled):

```json
{ "hf_token": "" }
```

The server sends this on the control connection (not a session connection)
because model downloads are window-global, not session-scoped. The extension
resolves the active token from its storage (`~/.kodo/etc/hf_tokens.json` +
VS Code SecretStorage) and responds immediately. If no token is configured,
it responds with an empty string — the download proceeds unauthenticated,
which works for public repos but fails for gated ones (the server then sends
`hf_token.revoke` if the failure was due to a bad token).

The server may also push `hf_token.revoke` (§6.6) to clear a rejected token.

Token management (add, remove, activate) is handled by the "HuggingFace"
tab in the Kōdo Settings panel — see LOCAL_MODEL_MANAGER.md §8a and
LLM_REGISTRY.md §6a.

### 6.6 `hf_token.revoke` — discard a stored HF token

A `kind=event` (no reply) telling the extension that its active HuggingFace
access token was rejected during a download attempt (typically a 401 from
HuggingFace Hub on a gated repository). The extension forgets the active
token so the next download does not retry with the same rejected credential.

```json
{ "type": "hf_token.revoke" }
```

The extension shows a warning notification and updates the HuggingFace
settings tab to reflect the removal. The user can then add a valid token
through the same UI.

### 6.7 `prompt.permission` — security-layer permission prompt

Fired when the security layer's verdict on a tool call is `ask` (doc/SECURITY.md): the dispatcher blocks the gated call until the user decides. `tool_call_id` correlates the prompt with the gated call's feed entry; `risk` is the tool's `SecurityImpact` label; `reason` is the layer's one-sentence justification; `params` is the customer-visible parameter preview (input properties projected through the tool's `input_visibility` map — hidden properties never appear — values truncated at 400 chars). `recovered` (default `false`) is `true` only when the prompt is a **forced** confirmation of a *salvaged malformed tool call* (a local model that emitted a tool call as plain text — doc/SECURITY.md §9); the client then renders an extra warning banner. A recovered prompt is forced regardless of the security verdict, but only outside Autonomous mode.

`parts` (default `[]`) is every elementary command within the call that still needs the user's attention, in command order, deduplicated by shape (doc/SECURITY_RULES_PLAN.md §2.6) — one entry for an ordinary single-command ask, several for a compound pipeline/`&&`/`;`/`|` chain judged and offered independently. Each entry is `{reason, rule_offer}`: `reason` is that part's one-sentence justification; `rule_offer` is `{executable, subcommand} | null` (`subcommand` `""` when the executable alone is the shape) — set only when the heuristic rule engine judged that part generalizable to a permanent "always allow" rule (doc/SECURITY_RULES_PLAN.md §2.2). For each entry whose `rule_offer` is non-null, the client shows a grouped, mutually-exclusive pair of radio buttons ("this session" / "all sessions" — never both at once) offering to remember it; an entry with `rule_offer: null` (e.g. `sudo`, always excluded) still shows its `reason` with no control. `parts: []` never occurs on an `ask` in practice (every ask carries at least one part); a single part with `rule_offer: null` is an ordinary Allow/Deny-only prompt.

For a **workspace-escape** ask on an eligible read-only/`cd` command (doc/SECURITY_RULES_PLAN.md §2.7), `rule_offer.subcommand` holds a resolved absolute filesystem path instead of a command subcommand — e.g. `{"executable": "cat", "subcommand": "/etc/hosts"}` for `cat /etc/hosts`. This is **not a schema change**: the field shapes and client rendering are identical either way (the client never distinguishes the two — it renders `{executable} {subcommand}` as opaque text regardless of what `subcommand` actually holds); only the *server* tracks internally which kind of rule a given offer is, purely to grant it into the right store on `remember`.

```json
{ "type": "prompt.permission",
  "tool_call_id": "toolu_01",
  "tool_name": "run_command",
  "external_name": "Run Command",
  "risk": "High",
  "intent": "Deploy the two staging services",
  "reason": "'push' publishes commits to a remote.; 'deploy.sh' is not in the known-safe command set.",
  "params": [ { "name": "command", "value": "git push && ./deploy.sh staging" } ],
  "recovered": false,
  "parts": [
    { "reason": "'push' publishes commits to a remote.", "rule_offer": { "executable": "git", "subcommand": "push" } },
    { "reason": "'deploy.sh' is not in the known-safe command set.", "rule_offer": { "executable": "deploy.sh", "subcommand": "staging" } }
  ] }
```

Response payload:

```json
{ "type": "prompt.permission.response", "action": "allow", "feedback": null, "remember": ["session", null] }
```

`action` is `allow` or `deny` (anything else is treated as `deny`); `feedback` is optional free text — on a denial it is returned to the agent verbatim inside the tool's error result. On **allow** the call dispatches normally; on **deny** the tool is *not executed* and the agent receives `{"error": "The user DENIED permission …"}`. A prompt with a `screening` field has a third action, `allow_unconfined`, and its answers have other consequences after a run; see below.

`remember` is an array the same length as `parts`, one `"session"` / `"global"` / `null` (default) per entry, straight from that part's radio-button pair; a shorter or non-array `remember` is treated as all-`null` for the missing entries — the client just grants fewer rules, never more. Each entry is only acted on when the response is `allow` **and** the corresponding part actually carried a `rule_offer`: the server never trusts a client-declared shape, only the one it already offered, so a stale or manipulated response can at most grant exactly the shapes the security layer already decided were safe to generalize. `"session"` persists in this session's transient state (survives crash-resume, dropped when the session ends); `"global"` persists user-wide at `~/.kodo/etc/security_rules.json` and applies to every session on this machine from the very next matching call, no restart required. A granted rule silences the *same* `(executable, subcommand)` ask automatically from then on — no further `prompt.permission` for it, at that scope, ever (until the user deletes it — no delete UI exists yet, Phase 3) — and fires `security.rule_added` (§5.9d) so the user gets their own durable record of the grant. A workspace-escape path rule (§2.7 above) persists in a separate store (session state / `~/.kodo/etc/security_path_rules.json`) with the same two scopes, and silences a future call by *resolving that call's own path argument first*, not by literal string match — `cd ../kodo` and `cd /Users/dev/dev_root/kodo` (same cwd) hit the same granted rule.

**Screened commands** (doc/COMMAND_SCREENING.md §3, §9). When the prompt is about a `run_command` call that is being screened, it carries one more field:

```json
"screening": {
  "stage": "before_run" | "after_run" | "run_limit",
  "explanation": "The command wants to download a file from a host that ...",
  "blocked": [ { "source": "kernel" | "proxy" | "rules" | "output",
                 "operation": "file_write" | "file_read" | "network" | "name_lookup" | "signal" | "other",
                 "target": "files.example.org:443", "program": "curl" } ],
  "grants": [ { "kind": "write_path" | "host" | "local_host" | "socket" | "read_path" | "network",
                "target": "files.example.org:443" } ],
  "incomplete": false,
  "runs": 1 }
```

`explanation` is the text of the security expert, `""` when the expert was not asked. `blocked` holds at most 30 actions of the last run. `grants` is everything that `allow` gives the next run, including what earlier runs of this call already had. `incomplete` means that more may have been blocked than the list shows. `runs` says how often the command already ran in the sandbox. The answers mean:

| `stage` | `allow` | `allow_unconfined` | `deny` |
| --- | --- | --- | --- |
| `before_run` | The command runs without the sandbox, as after any Allow. | The same. | The usual "user DENIED" error. Nothing ran. |
| `after_run` | The command runs again in the sandbox, with exactly `grants`. With an empty `grants` this answer is not offered and counts as `deny`. | The command runs again without the sandbox. | The agent gets the result of the last run, with "The user declined the extra access." on top of `stderr`. |
| `run_limit` | Not offered; counts as `deny`. | As above. | As above. |

`allow_unconfined` counts as `deny` on a prompt without `screening`. `remember` works with both allow actions.

The panel is transient client-side (no session entry): the gated tool call's own card records the outcome. No `pending_prompt` is persisted — a server *process* crash mid-prompt resolves through the engine's dangling-tool-use resume path. Unlike the general case, though, this specific call is provably known to have never dispatched (`TransientStore.pending_security_alert`, doc/SECURITY.md §7a), so instead of the generic interrupted stand-in, resume re-judges it fresh and — if still `ask` — re-fires this exact prompt (new `id`, same `tool_call_id`) rather than giving up. A screened command is the exception: it is never dispatched again, so its prompt is lost with the crash and the agent gets a stand-in result, which says whether the command ran (doc/COMMAND_SCREENING.md §11). A live disconnect/reconnect that never restarts the *process* doesn't even reach that path — see §8.

### 6.8 `prompt.stuck_alert` — stuck-agent watchdog alarm

Fired by the stuck-agent watchdog (doc/STUCK_DETECTION.md) when a turn ended without finishing its task and interactive mode is not configured to nudge automatically (`stuck_detection.auto_unstuck_interactive` is `false` — always effectively `true` in autonomous mode instead, which never fires this prompt). Two different firing shapes depending on scope:

- **Entry-agent scope** (the shared Guide/Problem Solver turn): fires **~5s after the turn has already ended normally** — `phase` is already `"awaiting_user"`, the session already looks idle, and the client's prompt input is already usable again. This is a fully decoupled follow-up, not something blocking the turn.
- **Sub-agent scope**: fires **inline**, blocking that sub-agent's turn exactly like `prompt.permission` blocks a gated tool call — its parent turn is already blocked on it either way (a spinner is already showing), so there is no "looks idle" state to preserve.

```json
{ "type": "prompt.stuck_alert", "agent_name": "problem_solver", "display_name": "Problem Solver", "reasons": ["its last turn ended with no tool call and no visible response"] }
```

`agent_name` is the internal agent name (top-level agent or sub-agent); `display_name` its human-readable name for the panel text; `reasons` is one user-facing sentence per matched red flag (`kodo.runtime._engine._watchdog.RedFlag.hint` — the detector set is extensible, see doc/STUCK_DETECTION.md, so this list may grow independently of the wire shape).

Response payload:

```json
{ "type": "prompt.stuck_alert.response", "action": "unstick" }
```

`action` is `unstick` or `dismiss` (anything else is treated as `dismiss`). On **unstick** the engine injects the same fixed continuation nudge the immediate/auto path uses and fires `agent.nudge` (§5.9e); on **dismiss**, or if the wait is cut short, nothing further happens — the turn (or session) simply stays as it was.

The panel is transient client-side, modeled on `prompt.permission`'s but with no rule-offer checkboxes (there is nothing here to "always allow") and distinct Unstick/Dismiss actions. No `pending_prompt`-style state is persisted server-side: unlike a gated tool call, nothing is left mid-dispatch if this wait is cut short by a crash — the alarm is simply dropped, and the next matching stall (if any) schedules a fresh one.

### 6.9 `prompt.edit_review` — create_file/edit_file review gate

Fired by `ToolDispatcher.__edit_review_gate` for a `create_file`/`edit_file` call the session's Edit Control setting (§7.4a) wants reviewed before it writes anything: always for `"review_all"`, never for `"allow_all"`, heuristically (by path — `should_review_edit`, `kodo.tools._edit_review`) for `"smart"`. `allow_all`, `temporary: true`, and a call that's going to fail regardless (file already exists for `create_file`; empty/no-op/ambiguous/missing `old_string`, or an unresolvable out-of-workspace path, for either) all skip the gate entirely — no prompt, `handle()` raises its own ordinary error same as today.

Independent of, and always evaluated **after**, `prompt.permission` (§6.7): Command Control and Edit Control are orthogonal settings, so the same call may ask twice — security first, then review.

```json
{ "type": "prompt.edit_review",
  "tool_call_id": "toolu_01",
  "tool_name": "edit_file",
  "path": "src/foo.py",
  "mode": "modification",
  "old_content": "def foo():\n    pass\n",
  "new_content": "def foo():\n    return 1\n" }
```

`mode` is `"new_file"` (`create_file` — `old_content` is always `""`) or `"modification"` (`edit_file` — a genuine diff). `path` is the agent-supplied path verbatim, matching `params`'s convention elsewhere. Content is sent raw over the wire and rendered client-side; nothing touches disk until the user approves. kodo-vsix shows it in its own diff overlay (`DiffPanel`, `src/webview/DiffPanel.tsx`) over the session view: one all-green pane for a new file, a side-by-side diff for a modification. The overlay stops just above the review box so its buttons stay usable. Closing the overlay with its [X] only hides it, and the review box's "Show diff" brings it back. Closing is **never** a response: only Approve / Reject / Submit Feedback answer the request. (Until 2026-12-19 the client opened a read-only VS Code editor tab instead, and closing that tab counted as an implicit `reject`.)

Response payload:

```json
{ "type": "prompt.edit_review.response",
  "action": "reject",
  "feedback": [
    { "general_feedback": false, "line_from": 12, "line_to": 15, "targeted_code": "def foo():\n    pass", "feedback": "use a dataclass instead" },
    { "general_feedback": true, "feedback": "also add a docstring to the module" }
  ] }
```

`action` is `approve` or `reject` (anything else is treated as `reject`, the same fail-closed convention as `prompt.permission`). `feedback` (default `[]`) is only meaningful on a `reject` — each entry is one note the user attached to the review, in the order they were added, and always carries `general_feedback`+`feedback`. A line-anchored note (`general_feedback: false`) additionally carries `{line_from, line_to, targeted_code}`, targeting a selection in the proposed (new) content — the old/removed side of a diff is never selectable. In kodo-vsix the selection is made on the right (new) side of the diff overlay; `line_from`/`line_to` are the 1-based new-side lines the selection touches and `targeted_code` is the exact selected text. A general note (`general_feedback: true`, added via "+ Add feedback" with nothing selected) omits those three fields entirely — it isn't anchored to any particular line. There is deliberately no third wire-level action for "submit feedback" — it's `reject` with a non-empty `feedback` array.

On **approve** the call dispatches normally — the tool's usual `{"status": "created"/"edited", "path", ...}` result. On **reject** the tool is *not executed* and the agent receives `{"status": "rejected", "path": ...}`, or `{"status": "rejected_with_feedback", "path": ..., "feedback": [...]}` when feedback was attached — both toolspecs' `description` instruct the agent to address every entry and retry the same call.

The panel is transient client-side (no session entry): the gated tool call's own card records the outcome. Mirrors `prompt.permission`'s crash-resume story exactly: `TransientStore.pending_edit_review` names the one `tool_call_id` provably still waiting at this gate (dispatch is strictly sequential, so at most one), so a server *process* crash mid-prompt resumes by re-judging that call fresh — recomputing the proposed content off current on-disk state — and re-firing this exact prompt (new `id`, same `tool_call_id`) rather than falling back to the generic interrupted stand-in. A live disconnect/reconnect that never restarts the process doesn't even reach that path — see §8.

---

### 6.10 `prompt.choose_project_folder` — interactive project bootstrap

Fired by `GateOrchestrator.fire_choose_project_folder` (`EngineCore._bootstrap_project_interactive`) when the `scaffold_new_project` tool is called with no `path` and no project/workspace is bound yet in this session (`EngineCore._has_workspace()` is `False`) — regardless of whether the agent supplied a `name`, since a homeless session has nowhere to place *any* name until a workspace root is resolved — and the session is **not** autonomous. Autonomous sessions never reach this gate; they resolve a name (the agent's, else the titler's, else the generic fallback `"project"`) and create it under `~/kodo-projects/` instead, without asking anyone (`EngineCore._bootstrap_project_autonomous`).

> Earlier revision of this section gated the bootstrap on "neither `name` nor `path` given" — that condition is never actually satisfied by a normal agent call (an agent almost always supplies `name`), so the interactive/autonomous paths below were effectively unreachable in practice. Fixed to gate on homelessness instead. The tool's `path` input was later removed entirely (2026-07-21b) for the create-a-new-project case — the agent never chooses the on-disk location of a *new* project — only the engine (this bootstrap fork, or the autonomous `~/kodo-projects/<name>` fallback) or a genuine user action (the native "Create Project" folder-picker, §6.10a, which still feeds `path` straight into `EngineServices.create_project` — never through this tool) does. `path` was later reintroduced on the merged `scaffold_new_project` tool, but only to point at an *already-existing* directory (the former `init_project` behavior) — it still can never drive where a new project gets created, so this gate's condition is unaffected.

No VS Code folder needs to be open for a session to reach this point at all: `kodo-vsix` launches the local server and lets a session start regardless of `workspaceFolders`, and any tool whose `ToolSpec.requires_project` is set (`create_file`, `edit_file`, `rollback`, ...) rejects a call — before a project/workspace exists — with the fixed message `kodo.toolspecs._workspace.NO_PROJECT_ERROR`: "No project is open in this session. Call `scaffold_new_project` to create one before making this tool call." (an ordinary `{"error": ...}` tool result, not a wire message of its own — see `ToolDispatcher.dispatch`). This is the trigger that leads an agent to call `scaffold_new_project`, landing here. `get_root_paths` deliberately does **not** set `requires_project` (2026-07-21b) — with no workspace bound it just returns an empty `roots` list, itself a signal to the agent that it needs to call `scaffold_new_project` first, rather than erroring.

```json
{ "type": "prompt.choose_project_folder" }
```

No extra request fields. The client shows a native "open directory" dialog (`vscode.window.showOpenDialog`, `canSelectFiles: false, canSelectFolders: true` — the OS's own dialog already has a "New Folder" affordance, so no custom UI is needed; `extension.ts`'s `_pickWorkspaceHomeFolder`, shared with the manual "Create Project" command's own no-workspace path, §6.10a). No overwrite confirmation is needed here: the picked folder is a **workspace-home parent**, never the project directory itself, so the server always reserves a fresh, not-yet-existing, slug-named subdirectory under it — there is nothing at the picked path itself that could ever be overwritten.

Response payload:

```json
{ "type": "prompt.choose_project_folder.response", "path": "/Users/me/projects" }
```

or, if the user dismissed the dialog:

```json
{ "type": "prompt.choose_project_folder.response", "error": "cancelled" }
```

On success the server sets `path` as the session's physical root (`SessionWorkspace.set_physical_root`) and delegates to `EngineCore._create_project(name)` — the same no-`path` placement logic every other project-creation path uses: a slug-named child directory reserved under the root (`/Users/me/projects/my-app`, never `/Users/me/projects` itself). This is deliberate: a second homeless project created later in the same session lands as a **sibling** under the same parent, never nested inside the first one — the parent is remembered because the session's live `physical_root` stays the picked folder (no window push replaces it — the project is never added to the window, §5.9c), and the scaffold also persists it as the remembered root. On `error` the tool call returns `{"error": "cancelled"}` to the agent, which should relay this to the user rather than silently falling back to the autonomous path.

No `pending_prompt`-style state is persisted — same reasoning as `prompt.stuck_alert` (§6.8): nothing is left mid-dispatch if this wait is cut short by a crash, so the tool call simply errors and the agent can retry.

### 6.10a The manual "Kōdo: Create Project" command's no-workspace path

Not a wire message of its own — client-side-only UX built on `project.create` (§7, `MSG_PROJECT_CREATE`) — documented here because it deliberately mirrors §6.10's has-workspace placement and reuses one of its pickers.

A workspace already open (`hasWorkspace`): the command just asks for a project name (`vscode.window.showInputBox`) and sends `project.create` with **`{name}` alone, no `path`** — landing on the exact same `EngineCore._create_project(name)` sibling-under-`physical_root` placement §6.10 uses, so the new project always lands next to the existing workspace folder(s).

No workspace open (since 2026-12-21): the command shows `pickWorkspaceHomeFolder` — the same picker §6.10 uses — to choose the folder the project goes **in**, asks for the name, and sends `project.create` with **`{name, parent}`**. The server makes `parent` the session's physical root first (exactly what §6.10 does with the folder its dialog returns) and reserves the slug-named child under it. Nothing is added to the window and nothing reloads; the project becomes the session's working directory (`state.working_dir`, §5.1), which the user can open from the session header. (Until then this path offered "Select Folder for New Workspace…" / "Open .code-workspace File…", reloaded the window into the choice, and resumed the name prompt after the reload through a `kodo.pendingCreateProjectArmedAt` marker. That marker survives only for the disconnected-session variant, whose reconnect still reloads the window — §7.1b's manual-reconnect bullet.)

In every case the created project's `.kodo/kodo.md` is opened in an editor, and the information toast points at the session header's button. The file is a starter for the user's standing instructions (doc/NOTES.md §3): one HTML comment that explains what to write there. Creating a project never overwrites text the user already wrote into it, not even with `force`; `project.create.error` for a `path` without `force` now means that the folder is already a Kōdo project, that is, it has a `.kodo/checkpoints/`.

### 6.11 `workspace.confirm_folder` — RETIRED

From 2026-09-14 to 2026-12-21 the `scaffold_new_project` tool added its new directory to the editor window and **blocked** until the window confirmed it was open (`GateOrchestrator.fire_confirm_workspace_folder`, a `kind=request` answered `{attached, reloaded, error?}`), so the agent never worked against a workspace that was mid window-reload — `updateWorkspaceFolders` restarts the extension host when it adds a window's first folder or turns a single-folder window multi-root (`reloadWipesSerializerState`, §7.1a). The wait was capped (`WORKSPACE_ATTACH_TIMEOUT_S`, 15 s), discarded its pending future on expiry, and stopped the turn when no window came back at all.

Removed because scaffolding no longer touches the window (§5.9c): with no reload there is nothing to wait for. The project is bound to the session as a root and becomes its working directory (`state.working_dir`, §5.1); the user opens it from the session header when they choose to. The tool's result reports `open_in_editor` (whether the directory already is one of the window's folders) instead of `workspace_attached`/`warning`. Two pieces of its machinery outlived it: the engine's general turn-halt mechanism (`_turn_halt_notice`, ended a turn after the current tool round — no operation sets it today), and window-id continuity / dead-serializer arming, which `addWorkspaceFolder` still does when the user's click reloads the window. `SessionChannel.discard_response_future`, which only the timeout used, was removed with it.

---

## 7. Client commands (client → server requests)

The client initiates these. Each is a `kind=request`; the server replies `kind=response` with an acknowledgement or requested data.

### 7.1 `prompt.submit` — user-initiated input

The "user has something to say to Kodo" channel. The engine interprets it in light of current state and the selected `top_agent` (it enqueues the prompt for the worker, which routes it to that agent).

```json
{ "type": "prompt.submit", "text": "Build an algorithmic trading bot that ..." }
```

Response:

```json
{ "type": "prompt.accepted" }
```

An empty prompt is rejected with an `error` event (`code: "empty_prompt"`). A
session started by `agent.run` refuses every prompt with `code:
"session_locked"` (§7.4h).

**Attached files (server-side).** The VS Code extension lets the user stage up to 9 text files alongside a prompt (the "+" button in the input footer). The **server** owns the attachment lifecycle — the client never reads file content into the prompt. On submit the host prepends a single machine-generated control line listing the staged absolute **paths**:

```text
<!--KODO_ATTACHMENTS:["/abs/a.py","/abs/b.md"]-->
<the user's actual prompt>
```

The server (a localhost singleton co-located with the files) parses + strips this line (`kodo.runtime._attachments.parse_attachment_marker`) — a transport-layer detail the LLM never sees — then for each path:

1. **reads + validates** the file — UTF-8 with no NUL byte; each ≤ 128 KB; combined ≤ 128 KB; at most 9 (the authoritative gate; the original may have changed since the user staged it). A rejected file is **skipped** and its reason surfaced as a recoverable `error` event; the rest of the prompt proceeds.
2. **copies** it into the session at `sessions/<id>/attachments/<attachment_id>__<basename>` (an immutable snapshot; `attachment_id` is a freshly minted UUID4).
3. **manifests** it into the LLM context — the user's own prompt text comes first, followed by one self-closing tag per attachment:

```text
<the user's actual prompt>

<ATTACHMENT ID="3fa85f64-5717-4562-b3fc-2c963f66afa6" filename="a.py"/>
<ATTACHMENT ID="c1a5e0b2-9e3d-4f1a-8b2c-7d6e5f4a3b21" filename="b.md"/>
```

File content is **never inlined** into the prompt. The `kodo_problem_solver` and `kodo_guide` agents hold the `read_attachment` tool, which takes a tag's `attachment_id` and returns that file's `{filename, content}`; the tool's own description tells the model to look for these tags. This (attachments manifested *after* the prompt, plus an explicit fetch step) replaced an earlier scheme that inlined full content *before* the prompt under `## Attached file: <name>` headings — models routinely failed to notice or act on attachments injected that way.

Crucially, **file content is never written to `session.jsonl`.** The persisted user message stores the *clean* prompt plus opaque links (`attachments: [{id, name, stored}]`, `stored` relative to the session dir). On resume the links are re-expanded into the same `<ATTACHMENT>` tags (`HistoryProjector.load_main_messages`) — no file re-read needed, since the tags don't carry content — so the reconstructed LLM context is byte-identical. A link persisted before `id` existed gets a freshly minted one on resume so it still renders a tag, though `read_attachment` will report it unavailable (its on-disk copy predates the ID-keyed filename).

After persisting, the server emits `user.attachments` (§5) carrying the stored copies' absolute paths so the live webview retargets the just-sent bubble's clickable chips at the durable copies (clicking posts `open_file`). On reload, `session.history` user-message entries carry the same `attachments: [{name, path}]` links. The chip opens the session's **stored copy**, so the session stays intact even if the original file is moved or deleted.

### 7.1a Window-id continuity across the first-folder reload

**This used to be a WS message** (`window.rebind` / `window.rebind.ack`, sent and awaited over the control connection, with a server-side `SessionManager.rebind_window` re-keying handler). It no longer is — the mechanism now lives entirely client-side, needs no server cooperation, and the server has nothing named `rebind` anymore. This section is kept at the same anchor because §5.9c and §6.10a still point here.

**Why continuity is needed at all.** `_stableWindowId` (`extension.ts`) derives a window's id from `workspaceFolders[0]`'s path once any folder is open, falling back to a `workspaceState`-persisted random id only while the window is genuinely folder-less. That fallback lives in storage scoped to the *current* workspace identity — and VS Code restarts the extension host the moment a folder-less window gains its first folder (its `rootPath` fundamentally changes), which is exactly the workspace-identity change that abandons that storage. The post-restart id, freshly derived from the new folder's path, can never match the pre-restart random one: there is no folder path to anchor to *before* the first folder exists, so this specific transition cannot be made stable by improving the derivation formula alone. Without continuity, `SessionManager.open` refuses to reopen a session for an id that differs from its recorded owner while that owner is still live/in-grace (§8) — the reconnect that follows the reload is rejected outright, not merely delayed, and (independently) `_reconcileOpenSessions` looks its remembered-open-sessions list up under the new id's `globalState` key and finds nothing, since the list was written under the old one.

**How it's closed, locally.** The insight the old `window.rebind` message missed: the id string itself never needs to *change* across this transition — the server-side ownership map only goes stale if the client starts presenting a genuinely different value. So instead of migrating the server's records onto a freshly-derived id, the client now just recovers its *old* id post-reload instead of deriving a new one:

1. **Before** triggering the reload (`addWorkspaceFolder`, when `insertAt === 0`; and the "Open .code-workspace File…" choice in §6.10a, via `_resolveFutureWindowKeyForCodeWorkspace`), `_armWindowIdContinuity(context, futureKey)` computes the id `_stableWindowId` will independently derive post-reload (`_deriveWindowIdFromKey(futureKey)`) and stashes the window's *current* id in `context.globalState` under a key built from that future id (`kodo.windowIdContinuity.<futureId>`). `globalState` — not `workspaceState` — because it's extension-scoped and survives the workspace-identity flip.
2. **After** the reload, `_stableWindowId` computes the candidate id from the current folder/workspace-file path exactly as before, then calls `_recoverWindowIdContinuity(context, candidate)`: if a marker exists under that candidate's key, it returns the *preserved* (old) id instead of the freshly-derived candidate, and clears the marker (one-shot). No marker (e.g. a folder opened by means other than Kōdo's own bootstrap) → the candidate is used as-is, same as before this mechanism existed.

Because the write is a local `globalState.update` — no network round trip — it cannot race the extension-host teardown the way an awaited WS request could: by the time the write's promise resolves, the marker is durable, and the very next line of code is free to trigger the reload. And because the id's *value* never actually changes, the server's `owner_window` map is never stale in the first place — there is nothing to tell it, so no message exists to tell it with.

**`.code-workspace` files are covered too** (previously an accepted gap): `_resolveFutureWindowKeyForCodeWorkspace` parses the picked file's `folders[0].path` (resolved relative to the file's own directory, per the format) to predict the future derivation key before parsing was worth the trouble for a message-based hand-off. A malformed/unreadable file just skips arming continuity, falling back to the pre-existing (organic, no-prior-id) behavior.

Scoped to the transition the extension itself initiates (`scaffold_new_project`/the manual "Create Project" command adding a first folder or opening a `.code-workspace` file). A user manually dragging a folder into an empty window that happens to hold a live session still isn't covered — the extension gets no advance notice before VS Code tears down the old host for that case either, so there's no hook to arm continuity from.

### 7.1b Session ↔ workspace linkage — reopening a session's remembered workspace on resume

**Added 2026-07-22.** Every session now remembers the whole VS Code workspace shape it was last driven from. `workspace.folders` (§7, `MSG_WORKSPACE_FOLDERS`) gains an optional `code_workspace_file: str` field (absolute path of the `.code-workspace` file the window was opened from, omitted for a plain folder workspace — kodo-vsix's `_codeWorkspaceFile()` deliberately excludes VS Code's own in-memory `untitled:` scheme minted for a fresh multi-root workspace, since there is no file on disk a future session could reopen). The server persists the whole shape — `physical_root`, `folders`, `code_workspace_file` — to `transient.json` on every push (`WorkflowEngine.handle_workspace_folders` → `TransientStore.update(...)`; see doc/SESSIONS.md), not just the live in-memory `SessionWorkspace`, so it survives a server restart and outlives the connection that pushed it. **As of 2026-07-22 the persisted `folders` is reconciled, not written verbatim** — see the per-folder locking subsection below.

`session.list` (§ above) exposes this per session as `workspace: {physical_root, folders, code_workspace_file, locked} | null`. **As of 2026-07-22 round 2, `_read_workspace` (`kodo/server/_session_manager.py`) gates this on `workspace_locked_paths` being non-empty, not on whether anything was ever pushed:** `TransientStore.update(...)` still writes `physical_root`/`folders`/`code_workspace_file` into `transient.json` on *every* `workspace.folders` push regardless of lock state (see below — every session open in a window gets that push, not just the one that owns the workspace), but `session.list` reports `null` until at least one folder has actually earned a checkpoint commit. Without this, an empty/exploratory session merely co-resident in a window with a project-owning session would get that project's workspace persisted into its own `transient.json` and silently reopened after a VS Code restart, even though it never made a single change — see the `project_kodo_workspace_session_linkage` memory for the incident. Consequence: `locked` is now always `true` whenever `workspace` is non-null.

**Extended 2026-07-22: per-folder irreversible locking.** A session's link to a *specific folder* is now permanent once Kōdo has actually done work there — gated on real work, not a separate mode, so a session that never mutates anything (e.g. a purely read-only investigation) simply never locks. The mechanism:

- `CheckpointCoordinator.commit()` (`kodo/runtime/_engine/_checkpointing.py`) calls `TransientStore.lock_workspace_path(root)` for every root that earns a non-empty checkpoint commit — the primary path's root, plus (for `run_command`) every root the mirror sweep also commits. This is the *only* place a folder is ever locked; there is no unlock.
- `WorkflowEngine.handle_workspace_folders` no longer persists a `workspace.folders` push verbatim. It reconciles the newly-pushed `folders` against `TransientStore.workspace_locked_paths` (`_reconcile_workspace_folders` in `_core.py`): a pushed folder is always kept (additions, and anything still open, always win); a *remembered* folder absent from the push is dropped — unless its path is locked, in which case it's kept under its remembered name (or a disambiguated variant, if that name now collides with a pushed folder). `workspace_physical_root` and `workspace_code_file` are **not** locked — the former is purely informational (a scaffolding anchor, not itself a checkpointed root); the latter is handled entirely client-side (see below).
- The **live** in-engine workspace (`self._session_workspace`, what the running session actually operates against) is completely unaffected by locking — it always reflects exactly what was just pushed. Only the *persisted/resume* shape is irreversible.
- kodo-vsix's `resumeTarget` (`workspace-resume-policy.ts`) skips the `.code-workspace`-file branch entirely once `remembered.locked` is true, always resolving to the folder list instead — a locked folder edited out of the actual `.code-workspace` file on disk would otherwise be silently dropped by reopening via that file, defeating the lock. The folder map is the only structure the server's reconciliation actually guarantees to still contain it.
- **Resume confirmation:** picking a *locked* session (`pickSession()`) whose remembered workspace doesn't match the current one now shows a native three-way confirmation dialog (`_resumeSessionIntoWorkspace`, gated by the new pure helper `requiresWorkspaceSwitchConfirmation`) before reloading the window — see the 2026-07-24 update below for its exact choices. `requiresWorkspaceSwitchConfirmation`'s `locked` parameter and `resumeTarget`'s `!remembered.locked` branch stay in place defensively, but since `session.list` (above) never sends a `workspace` object with `locked: false` any more, the "unlocked" branch of both is now unreachable in practice — an unlocked session always resolves to "nothing remembered" (step 1 below) and never reaches the reload/confirmation logic at all.

**Resuming a session picked via `pickSession()`** (the command-palette "Kōdo: Open Session" flow — the *only* path this covers; passive reconnect/activation is unaffected and assumes it's already sitting in the right workspace) now reopens that remembered workspace into the *current* window — reused, never a second window — before loading the session, so a resumed agent has every root it expects immediately. Decision logic lives in kodo-vsix's `workspace-resume-policy.ts` (`resumeTarget`/`resumeTargetMatchesCurrent`, pure/unit-tested):

1. **Nothing remembered** (`workspace` is `null`, or an empty shape) → open the session directly, no reload — today's behavior, unchanged.
2. **Remembered `code_workspace_file` exists on disk** → target is opening that file. **Missing/moved** → silently falls back to the folder list instead (explicit product decision — never errors the user into picking a replacement).
3. **Otherwise** → target is the remembered folder set, **exact match**: reopening replaces the window's current folders with precisely that set (not additive — anything else open in that window is removed). This was a deliberate trade-off, not an oversight: the alternative (only ever adding folders) would let a window's folder set grow unboundedly across repeated session switches.
4. If the current window's workspace already matches the target (by content, not reference — same file, or the same set of folder paths in any order), the session opens immediately with **no reload**.
5. On a mismatch, `_resumeSessionIntoWorkspace` reuses the exact reload/continuity plumbing §7.1a and §6.10a already built rather than inventing a second mechanism: it arms `_armSerializerDead()` (unconditionally — a full folder-set replace is at least as disruptive as the `insertAt <= 1` cases `reloadWipesSerializerState` guards) and `_armWindowIdContinuity` (future key = the `.code-workspace` file via `_resolveFutureWindowKeyForCodeWorkspace`, or the first remembered folder's path for a plain folder-set target — folder-map insertion order is preserved end-to-end from the original push specifically so this "what will be `workspaceFolders[0]`" derivation is meaningful), then either calls `vscode.commands.executeCommand('vscode.openFolder', ..., {forceReuseWindow: true})` (file target) or `vscode.workspace.updateWorkspaceFolders(0, currentCount, ...targetEntries)` (folder-set target, a full splice, not an insert).
6. Either reload-triggering call restarts the extension host, so "open the session" can't continue synchronously. A new `globalState` marker (`kodo.pendingResumeSessionId`, armed by `_armPendingResumeSession`) — the same recency-bound-not-window-id-scoped pattern as `kodo.pendingCreateProjectArmedAt` (§6.10a) — records which session to open; the next activation's control `hello.ack` handler calls `_resumePendingResumeSession()` (alongside the existing `_resumePendingCreateProjectPrompt()`) to finish the job once `hasWorkspace` is true again.

A session already open as a live tab **in the current window** (`_findBySessionId` finds it) always short-circuits straight to `reveal()` regardless of what's remembered — there's a live connection to reuse, so no workspace comparison or reload is ever appropriate there. The picker itself no longer disables an item for a Guided-mode project not being loaded in the current workspace (the old `project_root`-keyed `disabledReason`) — that case is now subsumed by the general reopen flow (the project's folder is just one entry in the remembered folder set); only "opened in another live window" still disables an item outright. Instead, a mismatched item's `detail` gets a note so the user knows picking it triggers a reload: `will ask to reopen this window's workspace` (confirmation dialog first) — reachable only for locked sessions, per the above, since an unlocked session's `workspace` is always `null` and never reaches this mismatch check in the first place.

See the `project_kodo_workspace_session_linkage` memory for the full design-decision record (why reuse-the-window/exact-match/pickSession-only/silent-fallback were each chosen over the alternatives).

**Extended 2026-07-23: disconnected/isolated operation + reconnect.** A locked session no longer *requires* a live, matching workspace to keep working — the bound directories on disk are its real, durable state, and a Problem-Solver session now falls back to operating against them directly when the live push can't host them.

- **Compatibility rule**, one function used everywhere: `kodo.state.workspace_shape_compatible(locked_paths, remembered_physical_root, candidate_physical_root, candidate_folders)` — `True` iff the candidate's physical root resolves to the same path as the remembered one **and** every locked path is present among the candidate's folder values (both sides `Path.resolve()`d first, so a symlinked path doesn't spuriously disagree). Vacuously `True` when `locked_paths` is empty — an unlocked session is never "incompatible," it just has nothing pushed. `TransientStore.is_compatible_with(physical_root, folders)` wraps it against a store's own remembered shape; `WorkflowEngine._is_workspace_connected()` (§5.1) calls that against the *live* `SessionWorkspace` on every access — mode-agnostic, the same value feeds both the Problem-Solver-only fallback below and the `state` event.
- **`session.list`'s `compatible` field** (intro block, above) is the same rule computed **from disk alone** — `kodo/server/_session_manager.py`'s `_read_workspace` takes the request's optional `{physical_root, folders}` as the candidate and a session's persisted `workspace_physical_root`/`workspace_locked_paths` as the baseline, so it works even for a session with no live engine running yet (the picker's normal case). Omitting the request fields (or a session having no candidate to compare against) reports `compatible: false` for every locked session — never a crash, never a stale guess.
- **Root resolution, mode-agnostic since the 2026-07 multi-project rework** (`EngineCore._root_paths()`/`_has_workspace()`/`_make_resolver()`, `kodo/runtime/_engine/_core.py`): when locked and *not* connected (`_is_workspace_connected()` is `false`), these fall back to the bound directories — `workspace_folders` name-filtered to `workspace_locked_paths`, in `workspace_folders`' own insertion order — instead of the live `SessionWorkspace`. `_has_workspace()` is `true` in this state (a locked session is never homeless). `_make_resolver()` builds its `LogicalPathResolver` over a *synthetic* `SessionWorkspace` snapshotting the bound dirs, so every path-resolving consumer — file/shell tool dispatch, `run_command`'s default cwd, the security layer's escape analysis, all of which resolve through it — confines itself to the bound directories too, not just `get_root_paths`. The synthetic workspace's physical root is the *first* bound directory, never the live `SessionWorkspace.physical_root` (which an empty `workspace.folders` push leaves stale — `handle_workspace_folders` only overwrites it on a non-empty push, unchanged by this extension). When connected, behavior is unchanged: the full live folder set is reported, not just the locked subset. **Guided mode shares this mechanism exactly** — there is no longer a separate single-project `current_project` binding; a Guided session's bound roots are the same live/locked workspace-folder set Problem Solver has always used (§7.1c below), so it was already "disconnected-safe" the moment the merge landed, with no Guided-specific code.
- **`scaffold_new_project` and the window**: both of its dispatchable branches (`create_project`/`bootstrap_project`'s no-`path` fork and `init_project`'s `path`-given fork) perform every on-disk side effect (scaffold, initialize the git mirror) and **lock their target directory immediately and unconditionally** — not gated on its first real mutating-tool commit like every other root — so a disconnected session's own fallback above sees it right away, letting a background/autonomous agent keep making progress with no live window at all. Since 2026-12-21 neither hands the directory to the window, connected or not (§5.9c/§6.11 retired). Three things keep a project the window never opened usable (`EngineCore._bind_scaffolded_dir`): it joins the live root map *and* `EngineCore._unopened_folders`, which `handle_workspace_folders` merges back into every push that lacks it (and forgets the moment a push includes it — the window owns it from then on), so the session stays connected and keeps the window's own folders too; it joins the **remembered** folder map and the live physical root is remembered, because no push will ever carry it — without this a scaffold into a folder-less window (remembered root still `""`) would read as locked, disconnected and rootless at once; and it becomes the session's working directory (`state.working_dir`). `_unopened_folders` is in memory only: after a server restart the project is reached through the disconnected fallback above until the user opens it.
- **kodo-vsix's resume gate is now compatibility-based, not exact-match-based**: `requiresWorkspaceSwitchConfirmation(locked, compatible)` — a compatible-but-not-identical current workspace (e.g. it has extra folders beyond what's bound) is a **new third outcome** alongside "exact match" that skips the reload/confirmation entirely, per the rule above. *(2026-07-23's original two-choice dialog — "Open" vs. decline-meaning-"open disconnected" — was replaced 2026-07-24; see below.)*
- **Manual reconnect**: a locked-and-disconnected session's webview footer shows a reconnect-workspace button (left of send), visible only in that state (per its own `workspace_connected`, above) — clicking it confirms ("Do you want to load the workspace associated with the current Kōdo session?") and, on yes, reloads the window into that session's own remembered workspace using the same reload/continuity plumbing as §7.1b's mismatch path. The "Kōdo: Create Project" command gained the same check: if the active session is disconnected, it offers to reconnect first (a variant of the same confirmation) and, on yes, chains into the existing `_armPendingCreateProjectPrompt`/`_resumePendingCreateProjectPrompt` reload-and-resume flow (§6.10a) so the project-name prompt appears automatically once the window comes back.
- **Extended 2026-09-13: a remembered workspace that's gone from disk is refused, not opened.** Every window-reloading path — the picker's "Open session and workspace", the manual reconnect button, and Create Project's reconnect-first prompt — funnels through kodo-vsix's `reloadWindowIntoTarget` (`src/extension/session-resume.ts`), which now calls `ensureResumeTargetExists(target)` **before** arming any marker or issuing `vscode.openFolder`/`updateWorkspaceFolders`. A session's remembered folders are never revalidated server-side (the lock rule deliberately keeps a folder in `workspace_folders` forever, §7.1b above), so a bound folder that has since been deleted, renamed or moved is an ordinary state, not a corruption — previously it reloaded the window into a broken/empty workspace with no explanation and then resumed the session into it. The check is **all-or-nothing** across the target's paths (missing paths are reported together in target order; the surviving subset is *not* opened, since that workspace wouldn't match the locked shape anyway and the reconnect would silently come back still-disconnected) and it leaves the remembered shape untouched, so the same reconnect works later if the folder returns. Pure part: `missingResumeTargetPaths(target, exists)` in `workspace-resume-policy.ts`, caller-supplied `exists` (an `fs.statSync(...).isDirectory()` for folders, `fs.existsSync` for a `.code-workspace` file) keeping that module I/O-free like `resumeTarget`'s `codeWorkspaceFileExists`. Note this is a *different* case from §7.1b step 2's silent fallback: a missing `.code-workspace` file still falls back to the folder list at `resumeTarget` time, and only a folder set that is itself missing reaches this error.
- **Extended 2026-07-24: the mismatch dialog became three-way, not two.** The original single-"Open"-action dialog was ambiguous — declining (dismiss/Escape) silently opened the session anyway, just disconnected, which read as "Cancel" to a user but wasn't. `_resumeSessionIntoWorkspace` now offers three explicit outcomes: **"Open session and workspace"** reloads the window into the remembered target as before; **"Open session only"** opens the session disconnected/isolated against its bound directories, leaving this window's workspace untouched; **Cancel** (explicit button, dismiss, or Escape) opens nothing at all — the session stays unopened and the window untouched, same as before any dialog existed. `requiresWorkspaceSwitchConfirmation` itself (the gating predicate) is unchanged; only what the extension does with each of the dialog's three results changed.

### 7.1c Guided mode joins Problem Solver's multi-root binding — `project.set`/`project.bound` removed

**Added 2026-07-24.** Guided mode used to bind exactly one project per session via a dedicated `project.set` (client→server) / `project.bound` (server→event) exchange: `WorkflowEngine._current_project`/`_layout` (immutable once set — a second, different `project.set` was rejected with `EVT_ERROR`), validated against `ProjectLayout.validate()` (`.kodo/kodo.md`, then a project manifest, with a `# Kodo Project` heading), resolved through a dedicated `ProjectPathResolver` that confined every relative path to that one root. **All of this is gone.** Guided mode now shares Problem Solver's mechanism outright, top to bottom:

- **No binding step at all.** `MSG_PROJECT_SET`/`EVT_PROJECT_BOUND` no longer exist on the wire. A Guided session's bound roots are exactly its `workspace.folders` (§7.1, §7.1b) — the live VS Code workspace folders, or the locked/bound-directories fallback (§7.1b's "disconnected/isolated operation" extension) when disconnected — precisely the mechanism §7.1b already documents for Problem Solver. `_root_paths()`/`_has_workspace()`/`_make_resolver()` (`kodo/runtime/_engine/_core.py`) no longer branch on the selected top-level agent at all.
- **No project validation gate.** A bound root no longer needs a pre-existing `.kodo/kodo.md`, which is no manifest any more but the user's standing instructions (doc/NOTES.md §3); like Problem Solver, a starter `.kodo/kodo.md` is scaffolded lazily on first checkpoint commit (`RootMirrorManager.prepare`), or fully laid out (`specs/`/`src/`/`test/` + `kodo.md`) by `scaffold_new_project` — already granted to the Guide, and now actually reachable: previously calling it from Guided mid-session created an orphaned workspace folder Guided's single-root resolver couldn't see.
- **A session may have N bound projects.** `get_root_paths` returns one entry per bound project (`{name, path}`, same shape Problem Solver has always returned). The Guide picks which project a given piece of work belongs to and folder-prefixes every path it hands to a pipeline sub-agent accordingly (below) — *how* it should split or sequence work across several projects is a prompt-level policy question left for future work, not something this wire/mechanism change decides.
- **Pipeline document paths are now logical, folder-prefixed paths** — identical convention to every other `LogicalPathResolver`-resolved path in the system (`find_files`'s `root`, `run_command`'s `working_dir`, ...): `"billing-service/specs/requirements/auth.md"`, not the old bare `"specs/requirements/auth.md"`. This applies to every pipeline sub-agent's `input_paths`/`paths`/`for_revision_paths` (`kodo.agents.subagents.specs._shapes`), which are exactly the fields a `run_subagent_<name>` tool declares. `kodo.guided_state`'s evolution-log functions (`shadow_path`/`is_tracked`/...) are unaffected — they only ever see an already-resolved absolute path plus the specific bound root it belongs to (looked up via the new `kodo.tools.root_for(roots, resolved_path)` helper, a longest-matching-root lookup — see the callers in `guided_dev_status`, `record_guided_revision`, the engine's critic-verdict recording, and document finalization).
- **`rollback` (the LLM-facing tool, Guided-only) gained a required `root` input** — a `get_root_paths` name — since a target commit SHA alone no longer identifies which of N bound projects to roll back. The checkpoint-UI-driven `checkpoint.rollback` WS message (§8) is unaffected — it already took an explicit `root`.
- **kodo-vsix**: the single-select "Choose the project for this Guided Development session" QuickPick and its "will be locked... cannot be changed" confirmation modal are gone entirely. Guided sessions behave exactly like Problem Solver in the client too — no picker, no lock, no per-session project indicator; the session-picker's label now reads `session.list`'s `agent_label` field (resolved server-side from the session's last persisted selection, informational only) instead of the removed `project_root` field.

See the `project_kodo_problem_solver` memory for the full before/after and the file-by-file blast radius.

### 7.2 `stop` — global STOP

Cancels the worker and aborts in-flight LLM streams (FR-LLM-07); `state.phase` transitions to `stopped`. On a benchmark session with an active run it stops the run instead (§7.4j) and leaves `phase` alone.

```json
{ "type": "stop" }
```

Response:

```json
{ "type": "stop.accepted" }
```

### 7.2a `compact.now` — manually compact the context

Asks the engine to compact this session's main context now (the same work as the automatic 90% trigger; see §5.7a and STATE_AND_LIFECYCLE.md §4.5). The request is queued on the worker and honoured only when the top-level agent is idle and there is context to compact — otherwise it is silently ignored. The client only enables its **Compact now** button when the latest `context.stats` had `can_compact: true`.

```json
{ "type": "compact.now" }
```

Response:

```json
{ "type": "compact.accepted" }
```

### 7.3 `mode.set` — toggle autonomous mode

Sets the user-facing Autonomous/Interactive mode (FR-AUT-01). The new value applies to the **next** prompt; an in-flight prompt keeps the `effective_autonomous` it was frozen with.

```json
{ "type": "mode.set", "autonomous": true }
```

Response:

```json
{ "type": "mode.accepted" }
```

A `state` event with the updated `autonomous` field follows. A session started
by `agent.run` refuses it with `code: "session_locked"` (§7.4h) — its
autonomous mode was set by the run and stays.

### 7.4 `agent.set` — choose the top-level agent

Selects which top-level agent drives the next prompt. Like `mode.set`, it applies to the next prompt, not the one in flight.

```json
{ "type": "agent.set", "name": "problem_solver" }
```

`name` is an entry from `top_agents.list.ack`'s `agents` catalog (§7.4g), `""` to let the server pick its own default (what a brand-new session sends, since the catalog is no longer pushed unconditionally at connect), **or** a legacy workflow-mode value (`guided` / `problem_solving`) left in a session persisted before the rename — both resolve to the same agent. Anything else unrecognized falls back the same way, so a stale stored selection keeps working rather than failing the prompt.

The accepted set is whatever top-level agents the server has registered; there is no fixed list of modes any more. A non-selectable agent (`selectable: false` in its config) is absent from the catalog but still accepted here — the only way to reach one — **unless** it is also `interactive: false`: such an agent is refused with `code: "agent_run_only"`, since `agent.run` (§7.4h) is the only way onto it. A session already started by `agent.run` refuses every `agent.set` with `code: "session_locked"`.

Response:

```json
{ "type": "agent.accepted" }
```

A `state` event follows, whose `top_agent` carries the **resolved** name — so a client that sent an alias sees the agent it actually got, not the value it typed.

The flag was built for `kodo_judge`, the scoring agent of the now-removed `kodo.validator` (it opened a second, judge session over a finished run, and had no meaning in an interactive one); it was removed with the validator, and a stored `kodo_judge` selection is now treated like any other unknown agent. **Update 2026-10-05:** the one shipped non-selectable agent is `kodo_model_importer`, which is also non-interactive (§7.4h). **Update 2026-10-15:** `kodo_agent_review` is the second (doc/AGENT_BUILDER.md §5.3).

> Replaced `workflow.set {mode}` (removed, not deprecated — nothing accepts it). The old names live on only as read-time fallbacks for data already on disk: the `workflow_mode` key in a session's `transient.json` and the `entry_agent` tag on a `session.jsonl` line.

### 7.4a `edit_control.set` — set the Edit Control posture

Sets the Edit Control posture: `review_all` (pause for sign-off on every edit) / `allow_all` (apply without pausing) / `smart` (decide per edit; the default). Unknown values fall back to `smart`. Unlike `mode.set`/`agent.set` this is **never frozen**: the client owns the value (forcing `allow_all` while Autonomous mode is in effect, restoring the user's pick otherwise) and the server mirrors whatever it last sent, so the stored value is always exactly what the UI shows. **Enforced** for `create_file`/`edit_file` only — the tool dispatcher reads the value live per call; a review-worthy call fires `prompt.edit_review` (§6.9). Independent of and always evaluated after `command_control`'s security gate (§7.4b) — not part of the security layer.

```json
{ "type": "edit_control.set", "edit_control": "review_all" }
```

Response:

```json
{ "type": "edit_control.accepted" }
```

A `state` event with the updated `edit_control` field follows.

### 7.4b `command_control.set` — set the Command Control posture

Sets the Command Control posture: `defensive` (ask on every Moderate-or-above tool call) / `permissive` (allow everything below Critical) / `smart` (judge per call; the default). Unknown values fall back to `smart`. Mirrored exactly like `edit_control.set` (the client forces `permissive` while Autonomous is in effect; the server also operates as permissive while Autonomous is in effect, as its own guard). **Enforced by the security layer** — the tool dispatcher reads the value live per tool call; an `ask` verdict fires `prompt.permission` (§6.7). Full decision logic in doc/SECURITY.md.

```json
{ "type": "command_control.set", "command_control": "defensive" }
```

Response:

```json
{ "type": "command_control.accepted" }
```

A `state` event with the updated `command_control` field follows.

### 7.4c `checkpoint.undo` / `checkpoint.redo` / `checkpoint.rollback` / `checkpoint.roll_forward` — per-root file checkpoints

Acts on the per-root **shadow checkpoint mirror** that the engine commits to after every `filesystem`/`edit_file`/`create_file`/`create_directory`/`run_command` dispatch, in **both** workflow modes (INTERNALS.md §7/§10b/§12.1 — there is no longer a Guided-only special case). All four carry the `{root, sha}` pair the client received on the originating call's `checkpoint` field (§5.5b), plus an optional `resolution` (`"stash"|"discard"`) supplied only on retry after a `*.needs_confirmation` reply (see below). This is **distinct** from the Guide's `rollback` tool: both now delegate to the same underlying `RootMirrorManager` primitives, but only the Guide's tool additionally resets the conversation history (STATE_AND_LIFECYCLE.md §8.3) — these four only restore files.

```json
{ "type": "checkpoint.undo", "root": "/abs/path/to/root", "sha": "<commit sha>" }
{ "type": "checkpoint.redo", "root": "/abs/path/to/root", "sha": "<commit sha>" }
{ "type": "checkpoint.rollback", "root": "/abs/path/to/root", "sha": "<commit sha>" }
{ "type": "checkpoint.roll_forward", "root": "/abs/path/to/root", "sha": "<commit sha>" }
```

`undo`/`redo` are a per-entry toggle: `undo` restores only the files that commit `sha` touched, to their state immediately before it (discarding any later edits to those same files) and flips that entry's `undone` flag to `true`; `redo` reapplies them and flips it back. `rollback`/`roll_forward` move the entire root's tree to `sha`'s state (the mirror's branch ref), in either direction — whatever tip a `rollback` orphans is preserved under a `rollback_<ts>` branch (never a detached HEAD), so a later `roll_forward` can always reach it again. All four are recorded as **new** mirror commits — the mirror is append-only — so there is no destructive reset.

If the work tree has edits Kodo didn't make (e.g. typed directly into the editor), the server refuses to silently overwrite them: it replies `checkpoint.<verb>.needs_confirmation` instead of applying the change. The client asks the user to "Stash & Continue" (`resolution: "stash"`, edits are re-applied afterwards) or "Discard & Continue" (`resolution: "discard"`) and resubmits the same request with that `resolution` set.

```json
{ "type": "checkpoint.undo.needs_confirmation", "root": "/abs/path/to/root", "sha": "<commit sha>" }
```

Every successful mutation also pushes a `checkpoint.state` event (§5.5d) so every checkpoint control in the transcript — not just the one acted on — can refresh its eligible action.

Response:

```json
{ "type": "checkpoint.undo.done", "root": "/abs/path/to/root", "sha": "<new commit sha>", "current_index": 2, "entries": [...] }
{ "type": "checkpoint.redo.done", "root": "/abs/path/to/root", "sha": "<new commit sha>", "current_index": 3, "entries": [...] }
{ "type": "checkpoint.rollback.done", "root": "/abs/path/to/root", "sha": "<new commit sha>", "current_index": 1, "entries": [...] }
{ "type": "checkpoint.roll_forward.done", "root": "/abs/path/to/root", "sha": "<new commit sha>", "current_index": 3, "entries": [...] }
```

No `state` event follows — only the targeted root's files on disk change; the running conversation is untouched.

### 7.4d `checkpoint.list` — full checkpoint history for one root

Fetches the persisted `CheckpointState` for `payload.root` — the exact same shape as the `checkpoint.<verb>.done` responses above and the `checkpoint.state` event (§5.5d), just requested directly instead of received as a side effect. **Implemented server-side** (`WorkflowEngine.handle_checkpoint_list`), but the current VSIX client never sends it — there is no dedicated checkpoint-browsing UI yet, so this request is reachable but currently unused. (This corrects an earlier version of this document, which listed `checkpoint.list` under §7.7 as unimplemented; the server-side handler has existed since the checkpoint undo/redo/rollback/roll-forward work landed.)

```json
{ "type": "checkpoint.list", "root": "/abs/path/to/root" }
```

Response:

```json
{ "type": "checkpoint.list.done", "root": "/abs/path/to/root", "current_index": 3, "entries": [ { "sha": "<commit sha>", "undone": false }, ... ] }
```

### 7.4e `thinking_level.set` — set the session's thinking-tier level

```json
{ "type": "thinking_level.set", "thinking_level": "high" }
```

`thinking_level` must be a tier slug valid for the session's currently active model's thinking family — the active local model's, or the active **cloud vendor's** (every vendor has one; the `thinking_families` payload, §5.12a / doc/LLM_REGISTRY.md §4.5/§4.5a/§3a — the client computes the next tier itself and sends it, e.g. cycling a toggle button) — or `""` if the active model has none. Unlike `edit_control.set`/`command_control.set`, an invalid value is **rejected outright** rather than coerced to a safe default — the server validates against the active model because the valid set is model-dependent, not a fixed enum.

Response:

```json
{ "type": "thinking_level.accepted", "ok": true }
{ "type": "thinking_level.accepted", "ok": false }
```

A `state` event with the updated `thinking_level` field follows on success; on `ok: false` nothing changed. See doc/SESSIONS.md for the full session-lifecycle picture (new-session defaulting, resume reconciliation, model-switch reset).

### 7.4f `sampling.set` — replace the session's sampling overrides for one quant

```json
{ "type": "sampling.set", "model": "llamacpp-qwen36-27b-q4-k-xl", "sampling": { "temperature": 0.1, "min_p": 0.05 } }
```

`model` is the local registry entry ("quant") the overrides belong to. `sampling` is the **complete** set the client is showing, **not a patch**: a parameter the user cleared must be absent, so it stops being sent to llama-server entirely. An empty `sampling` therefore means "back to the launch args only". Sending the full set every time is what makes clearing a field expressible at all — see doc/SAMPLING.md §1 for why omitting a parameter is meaningful rather than equivalent to sending a default.

Keyed by entry rather than held as one flat per-session set so switching models and switching back restores each quant's own tuning.

Response:

```json
{ "type": "sampling.accepted", "ok": true, "sampling": { "temperature": 0.1, "min_p": 0.05 } }
{ "type": "sampling.accepted", "ok": false, "sampling": {} }
```

Unlike `thinking_level.set`, individual bad parameters do **not** fail the request: unknown, reserved (`max_tokens`, `json_schema`, `grammar`, `ignore_eos`, `logit_bias`, …) and wrong-typed entries are dropped and out-of-range numbers clamped, so a client built against a different llama.cpp still gets the parameters both sides understand. The reply therefore **echoes the set actually stored**, which may be a strict subset of what was sent — the client should adopt that echo rather than its own optimistic copy. `ok: false` means only that `model` was blank or is not a known local entry.

A `state` event with the updated `sampling` map follows on success.

### 7.4g `top_agents.list` — the top-level agent catalog, on demand

Session connection. Request the current top-level agent catalog — the same
`{agents, default_agent}` shape `hello.ack` carried unconditionally before
this moved out of it (§4.1). No payload:

```json
{ "type": "top_agents.list" }
```

→ `top_agents.list.ack`:

```json
{ "type": "top_agents.list.ack",
  "agents": [
    { "name": "problem_solver", "label": "Problem Solver",
      "description": "One generalist agent tackles your request end to end.", "rank": 10 },
    { "name": "guide", "label": "Guide",
      "description": "One coordinating agent drives specialists through design, tests and implementation.", "rank": 20 }
  ],
  "default_agent": "problem_solver" }
```

Built from the same `_top_agents_payload` helper `hello.ack` used to spread
inline, so the shape is unchanged — only the timing is. `agents` lists only
the **selectable** ones, in picker order; a non-selectable agent
(`selectable: false` in its config) is absent but still accepted by
`agent.set` (§7.4).

kodo-vsix's Agent picker (`session/mode-toggle-controller.ts`) calls this every
time its popup opens rather than once at connect, so an agent installed
mid-session (doc/USER_AGENTS.md) becomes selectable in an already-open window
without a reload. The client **replaces** its cached catalog with each
response wholesale rather than merging into it, so a since-deleted
user-installed agent also disappears from the picker on the next open.

`default_agent` is what a brand-new session's `agent.set` (§7.4) resolves to
when it sends an empty name — display-only for the client now, since the
server resolves it on its own either way.

### 7.4h `agent.run` — start a session on a non-interactive agent

Session connection, **brand-new session only**. Starts the session on a
top-level agent declared `interactive: false` (`selectable: false` too — the
picker never offers one) with its one prompt, in one step: the server selects
the agent, switches Autonomous mode on (nobody is there to answer a question or
approve a call) and queues the prompt exactly as `prompt.submit` would.

```json
{ "type": "agent.run", "name": "kodo_model_importer", "prompt": "unsloth/Qwen3.8-27B-GGUF" }
```

Two shipped agents are started this way, each by one kodo-vsix Settings
button: `kodo_model_importer` with a Hugging Face repo id (Local LLMs → "Add
local LLM (GGUF) from huggingface.com", doc/LLM_REGISTRY.md §4.0b), and
`kodo_agent_review` with a user agent's name (Agents → a row's Actions… → 🤖 "Review with AI",
doc/AGENT_BUILDER.md §5.3).

A `state` event with `top_agent: <name>`, `autonomous: true` and
`interactive: false` (§5.1) is pushed, then the response:

```json
{ "type": "agent.run.accepted" }
```

Refusals change nothing and answer an `error` response:

| code | when |
|---|---|
| `empty_prompt` | `prompt` is blank |
| `agent_run_refused` | `name` is unknown or names an interactive agent; or the session already has a conversation or a queued prompt — `agent.run` never converts a used session |

**No greeting.** The client opens the session with `hello` `greet: false`
(§4.1), so it gets no `session.greeting` (§5.9i). As a backstop for a client
that did not, an accepted `agent.run` also drops a greeting still being
written; one already emitted stays.

**The lock.** From then on the session takes no input: `prompt.submit`,
`agent.set` and `mode.set` answer `error` `session_locked`. Stop, delete and
everything read-only still work. `interactive` is derived from the stored
`top_agent` (`AgentRegistry.is_interactive`), so a reload, a resume from the
session list or a server restart keeps the lock; there is no separate
persisted flag to drift. The agent's turn runs and ends like any other —
kodo-vsix notices the `phase` leaving `running` and sends
`local_llm.registry_get` on the control connection (§7.6) so the Local LLMs
list shows what the Model Importer wrote (doc/LLM_REGISTRY.md §4.0b). An
Agent Review session writes nothing, so nothing is refreshed after it. The
lock does not cover the one question the engine asks after Agent Review's turn
(§5.9n): a `prompt.question.response` is a response, not input, and the
session stays locked once the user answers it.

Only built-in agents may declare `interactive: false`; a user-installed one
that does is demoted like any other broken agent (doc/USER_AGENTS.md).

### 7.4i `llm_selection.capture` — the sidebar's card becomes a bound session's next LLM

```json
{ "type": "llm_selection.capture", "session_id": "…" }
```

Reply: `{ "type": "llm_selection.capture.ack", "ok": true, "bound": true | false }`,
followed by a `state` (§5.1) whose `llm.selection` is the new card.

No payload: the server snapshots the same `settings.json` selection and
registry profile/knob state the sidebar just wrote
(`LlmSelection.from_settings`). kodo-vsix sends it on the active session's
connection after every sidebar edit — card, mode, cloud vendor, tier models,
"one model for all", OpenRouter Auto, profile, knobs (for the last two, after
the `local_llm.registry_state` reply, since the server makes that write). An
unbound session ignores it (`bound: false`): it follows the sidebar anyway and
binds at its first prompt. Nothing binds, starts or restarts here; the next
prompt does that ([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md) D1, D7).

### 7.4j `harbor.run` — make a brand-new session a benchmark session

**Added 2026-10-18** ([BENCHMARK_SESSIONS.md](BENCHMARK_SESSIONS.md) §4).
Session connection, **brand-new session only** (open it with `hello`
`greet: false`, §4.1). The server runs `kodo-harbor run` for one agent, model
and suite, shows its progress in this session, and locks the session to
input.

```json
{ "type": "harbor.run", "agent": "kodo_problem_solver",
  "model": "unsloth-qwen38-27b-ud-q4-k-xl", "suite": "agent-basics",
  "attempts": 1, "control": false, "thinking_level": null }
```

`model` is a local entry or `VENDOR/MODEL_ID`, as `harbor.options` (§7.6l1)
lists them; `control: true` adds a `terminus-2` arm; `thinking_level: null`
means the model's default. The session is named at once — `Basics test:
<agent> · <model>` for the Basics test suite, else `Benchmark: …` (a
`session.name`, §5.9a) — and a `state` with `interactive: false` and `job`
(§5.1) comes before the response:

```json
{ "type": "harbor.run.accepted" }
```

Refusals change nothing and answer an `error` response with code
`harbor_run_refused` and a `message`: the session already has a conversation,
a queued prompt or a job; **another benchmark is running** anywhere on this
server (one at a time; the message names its session); or the request fails
the checks `kodo-harbor` makes before creating a job — a malformed field, an
unknown or uninstalled model, a thinking level the model doesn't take, an
unknown suite.

**The run.** For a local model the server holds its llama-server
exclusively for the whole run (on the entry's stored profile and knobs): every
local chat in other sessions waits, told so by `llm.waiting {reason:
"benchmark", title}`. On macOS and Windows `kodo-harbor` attaches to that
server (`--llama-url`); on Linux the server unloads it and `kodo-harbor`
starts its own. For a cloud model with no key in the server's environment, the
server asks this session's window with `api_key.request` (§6.3) and passes the
key only in `kodo-harbor`'s environment. Progress arrives as `harbor.trial`
(§5.9k), the end as `harbor.finished` (§5.9l), and what the agent does in each
trial as `harbor.activity` (§5.9m). `kodo-harbor`'s output goes to
`job.log_path`, never to the wire.

**Stop and delete.** `stop` (§7.2) on a benchmark session stops the run as
Ctrl+C would: Harbor winds down the trials in progress, and the summary
covers the ones that finished; `job.status` is `stopping` until it exits, and
the whole process tree is killed if it hasn't after 120 s. A Stop while the
run still waits for llama-server or a key ends it before `kodo-harbor` starts.
`session.delete` / `session.delete_by_id` kill the run first. When the last
window has been gone for the idle grace period the server stops the run the
same way before it exits; a window reload doesn't.

**The lock** is the same as `agent.run`'s (§7.4h): `prompt.submit`,
`agent.set` and `mode.set` answer `session_locked`, including after a reload,
a resume or a server restart.

### 7.5 `config.reload` — apply settings.json changes

Tells the server to re-read `~/.kodo/etc/settings.json`. The primary use is model switching: the VSIX edits `mode`, `active_cloud_vendor`, and/or the `models` map and sends this message; the engine resolves the new active plugin on its next dispatch (settings are read fresh per call). Since 2026-10-17 that reaches **unbound** sessions only: a bound session resolves against its own binding overlaid on the settings, so a sidebar pick changes it only through `llm_selection.capture` (§7.4i) and its next prompt ([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md) §2.3).

```json
{ "type": "config.reload" }
```

Response:

```json
{ "type": "config.reload.ack", "cloud_registry": { "anthropic": { ... }, ... },
  "bedrock_tier_defaults": { "low": "...", "medium": "...", "high": "...", "max": "..." } }
```

`cloud_registry` is the same object `hello.ack` carries (§4), computed under
the settings just reloaded. A setting can move a vendor's `tier_defaults`
(Meta's `meta_contributor_tier` switches every Meta tier to its contributor
model), and a client that shows a tier's default must replace its copy with
this one, as it does with a `cloud.models.refresh.ack` registry.

The full `mode`/`active_cloud_vendor`/`models` schema is documented in [SETTINGS.md](SETTINGS.md) §2.2 and [LLM_REGISTRY.md](LLM_REGISTRY.md) §5. Cloud vendor/effort-tier selection (the Cloud AI Settings webview's vertically-stacked effort panels), the per-vendor "use one model for all effort levels" shortcut (`models.cloud_uniform.<vendor>` — SETTINGS.md §2.2d, LLM_REGISTRY.md §3c), and local-model selection are all plain settings.json writes followed by `config.reload` — there is no dedicated WS message for any of them. **A new cloud model** of a catalog vendor appears once the vendor's catalog lists it (`cloud.models.refresh`, §7.6o; doc/CLOUD_CATALOG.md); **adding a local model** is done live via the §7.6 `local_llm.add_*` commands.

### 7.6 Local-model management commands

These drive the Local Inference Settings webview and the sidebar's llama.cpp
controls. Full semantics (entry kinds, installed-state rules, the
llama-server override) are in [LLM_REGISTRY.md](LLM_REGISTRY.md).
`local_llm.install`/`.resume`/`.pause`/`.update`/`.uninstall`/`.remove`/
`add_*`, the five launch-config commands below, and the `llama_server_override.*`
pair all reply with §5.12a `local_llm.registry_state`; none of them stream
progress over the wire — a download's live byte progress is read by polling
`manager-state.json` off disk instead (doc/LOCAL_MODEL_MANAGER.md §11).
`llamacpp.install`/`llamacpp.update` are the exception, still streaming
`llamacpp.install.progress` (§5.12) on the requesting connection, since
both are one-shot binary fetches with no pause/resume.

While a benchmark run (§7.4j) is active, `llamacpp.update` is refused with
a single `llamacpp.install.progress {percent: -1, message}` and
`llamacpp.uninstall` with an `error` event plus its usual ack reporting the
install unchanged: both would replace the binaries the run's llama-server
uses.

`llamacpp.update` installs the requested build and then removes the
superseded one (`update_llamacpp`, doc/INTERNALS.md §10 — installing first
means a failed update leaves the previous build working). It stops **both**
llama-servers first, since both run off the binary files being replaced: the
session titler's, which it restarts once the new build is installed, same as
`llamacpp.install` does on success (doc/INTERNALS.md §10c); and kodo's own
chat llama-server, which it does *not* restart — that one is auto-started on
demand by the next engine run — pushing a `llama.state {running: false,
model: null}` (§5.12) as it goes. `llamacpp.update`
accepts an optional `version` field (a build number, `"b12345"` or `"12345"`)
to pin an explicit release instead of latest — this backs the **Kōdo
Settings** panel's "Llama.cpp" section "Install specific version" action
(kodo-vsix `kodo-settings-panel.ts`); `llamacpp.install` has no such field —
it always installs latest. An unparsable `version` streams a single
`llamacpp.install.progress` failure (`percent: -1`) instead of installing
anything.

Both cases are checked *before* anything is installed or replaced (and before
either llama-server is stopped — doc/INTERNALS.md §10c): with no `version`, the handler
resolves the latest build number first and, if the installed build is already
`>=` it, replies with a single `percent: 100, up_to_date: true` event and
does nothing else (the "Update llama.cpp" button's toast). With a pinned
`version` **naming the build that is already installed**, it replies with the
same single `percent: 100, up_to_date: true` event — `llamacpp.update` never
reinstalls a build in place, and this is checked ahead of `build_exists`
since the build is on disk and GitHub's copy is irrelevant. Reinstalling is
the client's own `llamacpp.uninstall` + `llamacpp.install` pair (in kodo-vsix,
the panel's "Uninstall llama.cpp" then "Install llama.cpp" buttons); a client
must not expect `llamacpp.update` to provide it. kodo-vsix additionally
*disables* its "Update llama.cpp" button whenever the installed build is
already `>=` the `latest_version` from `llamacpp.version_info`
(`llamaCppIsUpToDate`, `settings-webview/localLlmUtils.ts`), so the no-op
request is normally never sent at all — a UI courtesy layered on the
server-side short-circuit, not a replacement for it: the panel's version info
is a cached snapshot, and any client may still send the request. Otherwise the handler calls
`build_exists` (`_installer.py`, doc/INTERNALS.md §10) to confirm that build
was actually published on GitHub Releases; if not, it replies with a
`percent: -1` failure and leaves the current installation — and both
llama-servers — untouched, rather than disturbing a working install and then
failing to fetch a nonexistent one. A pinned *older* build is a deliberate
downgrade and proceeds normally.

`llamacpp.uninstall` removes the current install (`uninstall_llamacpp`) —
stopping the titler's llama-server and kodo's own chat llama-server first,
since both can be running off the binary being deleted — and is a plain
request/response, not a progress stream. If the delete fails anyway (on
Windows a file can stay locked briefly after the process holding it is
signalled, which the server retries with backoff before giving up), the
request still acks, but with `llama_installed`/`llama_version` describing
what is *actually* on disk, preceded by an `error` event (§5.12) with code
`llamacpp_uninstall_failed`. Clients must take the ack's fields as
authoritative rather than assuming the uninstall succeeded.
`llamacpp.version_info` reports the
installed build alongside the latest one available on GitHub Releases
(`fetch_latest_build_number`, doc/INTERNALS.md §10) — also plain
request/response; a GitHub-fetch failure (network, rate limit, unparsable
tag) is reported via the response's `error` field rather than raised, so the
panel can show "unknown" instead of failing the whole request.

Note for clients: this request is **slow** — resolving "latest" pages through
the GitHub Releases listing looking for the newest `bNNNN` that carries this
platform's assets, which takes seconds, and nothing caches the answer. It must
therefore never be awaited on a path that gates opening UI. kodo-vsix fires it
off *without* awaiting when the Kōdo Settings panel opens
(`refreshLlamaCppVersionInfo`, `extension/llamacpp.ts`), seeding the panel from
its cached `hello.ack` install state with a `latestChecking` flag set; the
"Llama.cpp" section renders "checking…" in place of the latest build and
disables its install/update button until the ack lands (the two versions can't
be compared before then), then a second push fills both in. Awaiting it before
creating the panel is what made every "Kōdo Settings" button lag by the length
of the GitHub scan.

`local_llm.check_updates` and `local_llm.update` are the model-*content*
analogue of the `llamacpp.*` binary-update commands above, but for an
individual GGUF rather than the llama.cpp binary — see doc/LOCAL_MODEL_MANAGER.md
§12 for the full design. `local_llm.check_updates {names: [...]}` is
fire-and-forget (unlike everything else in this section, it does **not**
reply with `local_llm.registry_state` — see §5.12b `local_llm.updates_available`
above) and is sent by kodo-vsix every time the Local Inference Settings panel
opens, carrying every installed `hardcoded_hf`/`custom_hf` model name; the
server checks each one's on-disk GGUF ETag against HuggingFace in the
background (`LocalModelManager.check_for_update`, metadata-only — no bytes
downloaded) and replies later with the stale subset. `local_llm.update {name}`
re-fetches one flagged model — implemented as a synchronous
`LocalModelManager.uninstall` immediately followed by the same
`download_model` background-download path `local_llm.install` uses, i.e. a
server-side "click Uninstall, wait, click Install" reusing those exact same
manager calls rather than a new atomic code path — and so replies with
`local_llm.registry_state` twice, same as `local_llm.install`: once
reflecting the now-uninstalled entry, once more when the fresh download
settles.

A family that ships standalone MTP heads (doc/LLM_REGISTRY.md §4.0a) adds
**one more** background download after a successful `local_llm.install`,
`.resume` or `.update`: every head the family lists that is not downloaded yet,
started once the quant itself is installed and settled with its own
`local_llm.registry_state` push (and, on failure, its own `error` with code
`local_llm_error`, message `Download of 'MTP heads for <base_llm>' failed: …`
— the quant stays installed). `local_llm.set_knobs` picking a head that is not
on disk, for an installed entry, starts the same download. `local_llm.uninstall`
and `.remove` delete the family's heads when no other quant of the family has a
download record; nothing on the wire names a head.

```json
{ "type": "llamacpp.install" }       // install the llama.cpp binary (always latest)
{ "type": "llamacpp.update" }        // uninstall + install the latest build
{ "type": "llamacpp.update", "version": "b12345" }  // uninstall + install a pinned build
{ "type": "llamacpp.uninstall" }     // remove the current install
{ "type": "llamacpp.version_info" }  // query installed vs. latest-on-GitHub build
{ "type": "local_llm.install", "name": "qwen36-27b" }   // start (or continue) a fresh download
{ "type": "local_llm.resume", "name": "qwen36-27b" }    // resume a paused/failed download by id alone
{ "type": "local_llm.pause", "name": "qwen36-27b" }     // signal an in-flight download to stop between chunks
{ "type": "local_llm.update", "name": "qwen36-27b" }    // re-fetch: uninstall, then the same install path
{ "type": "local_llm.check_updates", "names": ["qwen36-27b", "gpt-oss-20b"] } // fire-and-forget ETag scan
{ "type": "local_llm.uninstall", "name": "qwen36-27b" } // free the downloaded GGUF, keep the entry (also "cancel")
{ "type": "local_llm.remove", "name": "my-model" }      // remove a custom or user_catalog entry, and its download
{ "type": "local_llm.registry_get" }   // re-read the registry; replies local_llm.registry_state
{ "type": "local_llm.add_file", "name": "...", "description": "...", "path": "/abs/model.gguf",
  "llama_args": {"--cache-type-k": "q8_0"}, "context_window": 262144 }
{ "type": "local_llm.add_server_url", "name": "...", "description": "...", "url": "http://host:port" }
{ "type": "llama_server_override.set", "path": "/usr/local/bin/llama-server-cuda" }
{ "type": "llama_server_override.remove" }
{ "type": "llama.start" }            // start (or restart) llama-server for the sidebar's card
{ "type": "llama.stop" }             // stop llama-server (refused while a session's turn holds it)
```

→ `llamacpp.uninstall.ack` `{ "llama_installed": false, "llama_version": null }`
  (on a failed delete: the build that is still on disk, after an
  `llamacpp_uninstall_failed` error event)

→ `llamacpp.version_info.ack` `{ "installed_version": "b9876" | null,
  "latest_version": "b12345" | null, "error": null | "<fetch failure reason>" }`
— `installed_version`/`error` `null` mean "not installed"/"no fetch error"
respectively; `latest_version` is `null` only when the GitHub Releases fetch
failed, in which case `error` carries the reason.

`local_llm.registry_get` changes nothing: it answers with the
`local_llm.registry_state` every mutation here replies with. It exists for
changes made outside a `local_llm.*` message — the user catalog files the Model
Importer agent writes from inside a *session* (doc/LLM_REGISTRY.md §4.0b),
which push nothing to the control connection. kodo-vsix sends it when an
`agent.run` session's turn ends (§7.4h).

**Update 2026-10-05:** `local_llm.add_huggingface {name, description,
repo_id, filename, llama_args?, context_window?}` — the hand-filled "add a
GGUF from Hugging Face" form — was removed. kodo-vsix's button now starts the
Model Importer with `agent.run`; existing `custom_hf` entries keep working.

`add_file`'s `llama_args` is stored as the new entry's
`base_llama_args` — the floor its Default profile's knobs layer on top of
(doc/LLM_REGISTRY.md §4.6), merged over the shared base args so the entry
still gets `--jinja` unless the form deliberately overrode it. A user-added
entry gets the shared knobs and no user-defined profiles, so its Configure
modal works exactly like a built-in LLM's.

**Launch configuration** (doc/LLM_REGISTRY.md §4.6) — an entry runs under
either its knob-driven **Default profile** or one of zero or more
**user-defined profiles**, raw arg sets that fully replace it. `name` below is
the *local registry entry* name in all five, never a profile's own name/id.

```json
{ "type": "local_llm.add_profile", "name": "qwen36-27b", "profile_name": "Tight VRAM",
  "description": "Tuned for an 8GB card.",
  "llama_args_text": "--ctx-size 131072\n--n-cpu-moe 24\n--jinja" }
{ "type": "local_llm.update_profile", "name": "qwen36-27b", "profile_id": "tight-vram",
  "profile_name": "Tight VRAM (tuned)",
  "description": "Tuned for an 8GB card.",
  "llama_args_text": "--ctx-size 98304\n--n-cpu-moe 28\n--jinja" }
{ "type": "local_llm.remove_profile", "name": "qwen36-27b", "profile_id": "tight-vram" }
{ "type": "local_llm.set_active_profile", "name": "qwen36-27b", "profile_id": "tight-vram" }
{ "type": "local_llm.set_knobs", "name": "qwen36-27b",
  "knobs": { "kv-cache": "q8_0", "tail-culling": "medium", "temperature": "default",
             "gpu-layers": "-1", "cpu-moe": "", "nucleus-sampling": "off",
             "context-qwen35": "512k" } }
{ "type": "local_llm.set_knobs", "name": "unsloth-qwen38-flash-next-ud-q4-k-xl",
  "knobs": { "spec-decoding-mtp-head:Qwen38-Flash-Next": "q8_0" } }  // MTP head picker (LLM_REGISTRY.md §4.0a); a real client sends every knob
```

`add_profile`/`update_profile`'s `llama_args_text` is the **raw multi-line
textbox content** from the "Manage profiles" modal (one `--flag value` per
line) — parsed server-side by `parse_llama_args_text`, unlike
`add_file` above, whose single-line `llama_args` is already
a parsed dict by the time it reaches the wire (client-parsed). It carries the
editor's argument-picker rows too: the picker and the raw box are two views of
one string, not two fields. Flags kodo sets per launch
(`RESERVED_LLAMA_ARGS` — `--model`/`-m`, `--host`, `--port`, `--alias`,
`--log-file`, `--log-timestamps`, `--reasoning-budget`,
`--reasoning-budget-message`) are dropped before the profile is persisted.

`add_profile` always creates a **new** profile (id auto-generated by
slugifying `profile_name`, de-duplicated against the entry's existing ones);
`update_profile` overwrites an existing one in place, keeping `profile_id`
fixed. There is no read-only variant to reject — every profile is
user-defined, since everything that used to be a *predefined flavor* is a knob
now. `profile_id` in `set_active_profile` is `""` for the **Default profile**,
which is a real, always-present configuration rather than an args-free
fallback state.

`set_knobs` applies a whole knob selection to the entry's **Default profile**
— the Configure modal's Apply button. **Bulk, not per-knob**: it replaces the
entry's entire selection, so a knob absent from `knobs` is reset to its
default. That is what stops a modal opened before another window changed
something from resurrecting half the old state. Each value is an option id for
a checkbox/dropdown knob, or the value as text for a number knob (`""` =
"don't emit the flag"). A key naming a knob the entry doesn't offer is ignored
with a log line; an unknown *option*, or a non-numeric value for a number
knob, is an error. Selections are persisted **sparsely** — anything equal to
the knob's current default is not written at all, so a later kodo release can
change a default and have it reach everyone who never moved that knob.

`set_active_profile`/`remove_profile`/`update_profile`/`set_knobs` only
persist: since 2026-10-17 none of them restarts llama-server. They change the
sidebar's stored choice (and a profile's definition); a session that binds to
the result sees a different llama-server command line at its next prompt, and
llama-server restarts then ([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md)
D1, §3).

`llama.start` launches the sidebar's card under the llama-server lease: while
another session's turn holds llama-server on a different command line it waits
(the requesting connection gets `llm.waiting {reason: "model_swap"}`), so it
never swaps the model out from under a running turn. `llama.stop` while a
session's turn holds llama-server is refused: the reply is a `llama.state`
with `running: true` and an `error` saying so. While a benchmark run (§7.4j)
holds llama-server, `llama.start` is refused at once — a `llama.state` with
`running: false` and an `error` naming the benchmark — because waiting would
stall this connection's requests for the whole run.

`llama.start` on a `custom_server_url` active entry stops kodo's own
llama-server (if running and no session's turn holds it) and reports
`llama.state {running: false}` — it does not start a process for that entry
(see §5.12). A session's request on such an entry no longer stops kodo's own
server: another session may be bound to it.

### 7.6a `llm.select` — RETIRED

Formerly a synchronous local-model switch (persist the selection, restart
llama-server, reply only once it serves), built for the now-removed
`kodo.validator`'s swaps between the model under test and its validation
model. Removed with the validator; nothing else sent it. A client switches
models with a settings write + `config.reload` + `llama.start`.

### 7.6b `llm.complete` — RETIRED

Formerly a session-less, tool-less one-shot completion on the selected local
model (with an optional grammar-enforcing `json_schema` and a per-call
`thinking_level`), built for the now-removed `kodo.validator`'s simulated-user
answers. Removed with the validator, together with `LlamaPlugin`'s
`json_schema` parameter that only it used.

### 7.6c `security.rules.list` / `security.rules.delete` — global rule management

Control connection only (the sidebar/settings-panel connection, `hello`'s
`payload.role == "control"`, §4.1) — backs the **Kōdo Settings** webview
panel's "Global Allow-Rules" section (kodo-vsix `kodo-settings-panel.ts`),
opened from a gear icon on the Kōdo sidebar view's title bar. Only *global*
rules are exposed this way; session-scoped rules use the separate
`session.security_rules.*` pair instead (§7.6e).

```json
{ "type": "security.rules.list" }
```

→ `security.rules.list.ack` `{ "rules": [ {"kind": "command", "executable": "git", "value": "status"},
  {"kind": "path", "executable": "cat", "value": "/Users/me/scratch"} ] }`

```json
{ "type": "security.rules.delete", "rules": [
  {"kind": "command", "executable": "git", "value": "status"} ] }
```

→ `security.rules.delete.ack` with the same `rules` shape as `.list.ack`,
reflecting the post-deletion set — the panel refreshes from the response
alone rather than issuing a follow-up `list`.

`rules` combines both on-disk global stores (doc/SECURITY_RULES_PLAN.md §2.7):
`kind: "command"` entries are `(executable, subcommand)` pairs from
`~/.kodo/etc/security_rules.json`; `kind: "path"` entries are `(executable,
resolved_absolute_path)` workspace-escape pairs from
`~/.kodo/etc/security_path_rules.json`. `delete` entries not present in
either store are silently no-ops (a stale selection racing a second delete
just settles on the same result). Deleting a rule here does not retroactively
re-ask anything already granted mid-turn in an open session — it only stops
matching *future* calls, same as the store itself (`kodo.security` re-reads
both files fresh on every check, §2.4).

### 7.6d `stuck_detection.get` / `stuck_detection.set` — stuck-agent watchdog settings

Control connection only, same framing as §7.6c — backs the **Kōdo Settings**
webview panel's "General" section (kodo-vsix `kodo-settings-panel.ts`). Reads
and writes the `stuck_detection` settings block (doc/STUCK_DETECTION.md
§2.2, doc/SETTINGS.md §2.6) in `~/.kodo/etc/settings.json`.

```json
{ "type": "stuck_detection.get" }
```

→ `stuck_detection.get.ack` `{ "active": "local_only", "scope": "top_level",
  "auto_unstuck_interactive": false }` — always all three fields.

```json
{ "type": "stuck_detection.set", "active": "local_and_cloud",
  "scope": "top_level_and_subagents", "auto_unstuck_interactive": true }
```

→ `stuck_detection.set.ack` echoing the same three fields as persisted — the
panel refreshes from the response alone rather than issuing a follow-up
`get`.

Both directions defensively clamp `active`/`scope` to their documented enum
values and coerce `auto_unstuck_interactive` to a `bool`; a missing or
unrecognised field falls back to its documented default (`"local_only"` /
`"top_level"` / `false`) rather than erroring, mirroring how the watchdog
itself (`kodo.runtime._engine._watchdog._stuck_settings`) resolves a
stale/hand-edited settings.json. `.set` requires no
`config.reload` follow-up — `stuck_detection` is read fresh from disk on
every stall check, so a live session picks up the new values on its very
next check.

### 7.6e `session.security_rules.list` / `session.security_rules.delete` — session rule management, and `session.delete_by_id`

Control connection only, same framing as §7.6c — the session-scope sibling,
backing the **Kōdo Settings** panel's "Sessions" → "Session Settings" modal
(kodo-vsix `kodo-settings-panel.ts`).

```json
{ "type": "session.security_rules.list", "session_id": "1737..." }
```

→ `session.security_rules.list.ack` — same `rules` shape as
`security.rules.list.ack` (§7.6c).

```json
{ "type": "session.security_rules.delete", "session_id": "1737...",
  "rules": [ {"kind": "command", "executable": "git", "value": "status"} ] }
```

→ `session.security_rules.delete.ack` with the post-deletion `rules`, same
refresh-from-response contract as `security.rules.delete.ack`.

Works whether or not `session_id` is currently loaded in memory: if loaded,
reads/mutates the live `TransientStore` directly (a mutation flushes itself
immediately, so a live session's own autosave can't clobber the deletion
with a stale in-memory copy); otherwise reads/patches `transient.json`
on disk (`SessionManager.list_session_security_rules`/
`delete_session_security_rules`, `server/_session_manager.py`).

```json
{ "type": "session.delete_by_id", "session_id": "1737..." }
```

→ `session.delete_by_id.ack` `{ "session_id": "1737..." }`, or
`session.delete_by_id.error` `{ "message": "..." }`.

The Sessions-list sibling of `session.delete` (§ above): same effect (stop
the engine if loaded, remove the session's directory), but usable from *any*
connection for *any* session id — unlike `session.delete`, which requires
the request to arrive on that session's own live tab connection and signals
success by closing that connection's socket (a contract that only makes
sense when the socket is dedicated to that one session). `session.delete_by_id`
never closes the request's socket; kodo-vsix disables the Sessions list's
trash icon for a session that's currently `taken` (live in another window)
rather than sending this while it's live, to avoid orphaning that session's
open tab.

### 7.6f `housekeeper_llm.get` / `housekeeper_llm.set` — session titling/greeting model

Control connection only, same framing as §7.6c — backs the **Kōdo Settings**
webview panel's "General" section's "Housekeeper LLM" subsection (kodo-vsix
`GeneralSection.tsx`). Reads and writes the `housekeeper_llm` settings.json
key (doc/SETTINGS.md §2.7), which selects which small local model backs
session titling/greeting (`kodo.titling`, doc/INTERNALS.md §10c) out of the
fixed catalog `kodo.titling.HOUSEKEEPER_LLM_OPTIONS`.

```json
{ "type": "housekeeper_llm.get" }
```

→ `housekeeper_llm.get.ack` `{ "selected": "minicpm5-2b-titler", "options": [
  { "id": "minicpm5-1b-titler", "name": "MiniCPM5 1B", "description": "..." },
  { "id": "minicpm5-2b-titler", "name": "MiniCPM5 2B", "description": "..." },
  { "id": "qwen25-3b-titler", "name": "Qwen2.5 3B", "description": "..." },
  ...
] }` — `options` mirrors `HOUSEKEEPER_LLM_OPTIONS` verbatim, in catalog order;
the panel renders one radio button per entry, so adding a new dict entry is
the only server-side change needed for a new radio button to appear.
`selected` defensively falls back to the compiled-in default
(`DEFAULT_HOUSEKEEPER_LLM_ID`) if the persisted value is missing or no longer
a known catalog id.

```json
{ "type": "housekeeper_llm.set", "id": "qwen25-3b-titler" }
```

→ `housekeeper_llm.set.ack` `{ "ok": true, "selected": "qwen25-3b-titler" }`,
or `{ "ok": false, "error": "..." }` if `id` isn't a known catalog entry
(nothing is persisted or restarted in that case).

Unlike `stuck_detection.set`, a successful `.set` has a real side effect
beyond the settings write: it silently restarts the titler's own
llama-server on the newly selected model in the background
(`kodo.titling.start_titling`, stopping whatever is currently running first
if it's a different model) — the `.ack` fires as soon as the selection is
persisted and does **not** wait for that swap to finish, since a first pick
of a not-yet-downloaded model can take a while and titling is a "nice to
have" that must never make the settings panel wait on it. There is no
progress event for this swap (unlike `llamacpp.install`'s
`llamacpp.install.progress`) — titling silently becomes unavailable for the
handful of seconds/minutes the swap takes, same as any other titler
start/restart, and callers already tolerate `generate_title`/
`generate_greeting` returning `None`.

### 7.6k `default_agent.get` / `default_agent.set` — which agent a new session starts on

Control connection only. Backs the Kōdo Settings panel's "General" section's "Default agent" subsection ([SETTINGS.md](SETTINGS.md) §2.8).

`default_agent.get` takes no payload and replies:

```json
{ "type": "default_agent.get.ack",
  "selected": "",
  "effective": "problem_solver",
  "agents": [ { "name": "problem_solver", "label": "Problem Solver",
                "description": "…", "rank": 10 } ],
  "default_agent": "problem_solver" }
```

`selected` is the user's own preference and is empty when they have expressed none. `effective` is the agent a new session will actually start on — the shipped default whenever `selected` is empty or names an agent that is unknown or not selectable. The panel needs both so its "Use Kōdo's default" row can name the agent it resolves to. `agents` is the same catalog `top_agents.list.ack` carries (§7.4g), selectable entries only — this handler fetches its own independent copy rather than sharing one with the session-connection picker.

`default_agent.set` takes `{ "name": "guide" }`, or `{ "name": "" }` to clear the preference:

```json
{ "type": "default_agent.set.ack", "ok": true,
  "selected": "guide", "effective": "guide", "agents": [ … ] }
```

The ack carries the whole `.get` shape, so the panel refreshes from the response with no follow-up round trip. A `name` that is neither empty nor a **selectable** agent replies `{ "ok": false, "error": "…" }` and persists nothing — a session must not be able to start on an agent with no interactive prompt.

Persisted as `default_agent` in `~/.kodo/etc/settings.json` and read fresh each time the default is resolved, so live sessions see the change on their next new session without a reload.

### 7.6g `server.shutdown` — stop the singleton server (and its llama-servers)

Control connection only. Shuts the whole singleton server process down now,
taking every llama-server it owns with it.

```json
{ "type": "server.shutdown", "reason": "py-kodo upgrade to 0.1.11" }
```

→ `server.shutdown.ack` `{ "ok": true, "pid": 12345 }`

`reason` is optional free text, logged server-side (it is how the server log
explains an otherwise unexplained restart). `pid` is the server process's own
PID.

**The ack means "accepted", not "everything is down."** The handler replies
first, then triggers the same graceful stop path SIGTERM and the idle
self-reap take: `runner.cleanup()` → `on_shutdown` →
`kodo.server._app._stop_background`, which stops the chat llama-server, stops
the titler's llama-server (`kodo.titling.stop_titling`) and shuts the
`SessionManager` down, after which the discovery file is removed and the
process exits. The client's real completion signal is therefore the **process
disappearing** — which is exactly what its one caller needs to observe anyway
(see below). The stop fires ~100 ms after the ack so the frame leaves the
socket before the transport is torn down under it.

**It never refuses.** Not when other windows are connected, not when a turn is
streaming. That is deliberate, and it is a consequence of the only thing that
sends it: kodo-vsix's startup path, when the extension has auto-updated past
the `py-kodo` installed in `~/.kodo/venv`. The server *is* the obstacle there
— it runs Python out of that venv, and on Windows holds unbreakable OS-level
locks on the very native-extension files uv must overwrite — so a
"shut down only if idle" rule would mean an extension that can never update
its own backend on the machines that need it most. Losing an in-flight turn
once per extension update is the accepted cost. Every other window's
connection is closed with 1001 (§4.2), and its control client relaunches the
server; that relaunch queues behind the upgrading window's environment lock,
so it reuses the server the upgrading window spawned. Sessions rehydrate
through the ordinary reconnect path (§5.11).

Client-side sequencing, all inside `ServerLauncher.launch` (kodo-vsix
`src/server-launcher.ts`), under a cross-window lock so simultaneously
reloading windows do not all do this at once:

1. `planKodoUpgrade` compares `uv pip show py-kodo` against the extension's
   own version — **before** deciding whether to reuse the running server.
2. If an upgrade is due: send `server.shutdown` over a throwaway WS (not the
   window's control connection — that is opened later, and is the connection
   being killed), wait for the ack, then poll until the PID is gone and the
   port is free.
3. Escalate if it will not die: SIGTERM, then proceed anyway rather than
   leaving the window without a server.
4. Upgrade `py-kodo`, then spawn a fresh server on the new backend.

### 7.6h `openrouter.models.refresh` — re-fetch the OpenRouter catalog on demand

Control connection only. Backs the OpenRouter Cloud AI Settings tab's
"Refresh model list" button (doc/LLM_REGISTRY.md §3a) — an on-demand
alternative to the 12-hour background TTL refresh
(`kodo.llms.run_openrouter_catalog_refresh_loop`, started once at server
startup).

```json
{ "type": "openrouter.models.refresh" }
```

→ `openrouter.models.refresh.ack` `{ "models": [ {"id": "...", "name": "...",
"context_length": 0, "price_prompt": 0.0, "price_completion": 0.0,
"price_cache_read": 0.0, "price_cache_write": 0.0, "supports_reasoning":
false, "max_completion_tokens": 0, "reasoning_efforts": [],
"reasoning_default": "", "reasoning_mandatory": false, "alias_target": ""},
"..." ] }` — same per-entry shape and filtering as `hello.ack`'s
`openrouter_catalog` field. Unlike `local_llm.check_updates` (§7.6),
this **does** reply synchronously — one OpenRouter round trip, not a
per-file scan — so there is no separate progress/event push. A fetch
failure still replies with whatever was already cached rather than an
error field; there is nothing actionable for the client to do differently,
and the previous catalog is still better than an empty one.

### 7.6i `bedrock.models.refresh` — re-fetch the AWS Bedrock catalog

Control connection only. Backs the AWS Bedrock Cloud AI Settings tab's
"Refresh model list" button (doc/LLM_REGISTRY.md §3b), and is the **only** way
this catalog is ever fetched — unlike §7.6h there is no background TTL loop
behind it.

```json
{ "type": "bedrock.models.refresh",
  "api_key": "bedrock-api-key-…",
  "region": "us-east-1" }
```

→ `bedrock.models.refresh.ack` `{ "models": [ ... ], "region": "us-east-1",
"tier_defaults": {"low": "...", "medium": "...", "high": "...", "max": "..."} }`
— same per-entry shape as `hello.ack`'s `bedrock_catalog` field, and
`tier_defaults` as its `bedrock_tier_defaults`. The same refresh re-reads the
region's prices from AWS's public Price List; that download needs no
credentials and fails on its own (the previous or shipped prices stay).

**This is the one command that carries credentials in its payload.**
`ListFoundationModels` is an authenticated AWS call; the server holds no Bedrock
credentials of its own, and a control-connection handler has no session
response channel to pull them over the way `api_key.request` (§6.3) does. The
`api_key` value is byte-for-byte what the client would answer an
`api_key.request` for vendor `bedrock` with — a short-term bearer token
(doc/LLM_REGISTRY.md §3b), minted for this region — travelling the same local
WebSocket.

Replies synchronously, like §7.6h. A missing/invalid token is **not** an error
reply: the fetch fails, the server falls back to whatever was cached
for that region, and the client renders an empty or stale picker — the same
non-actionable outcome as a network failure.

### 7.6o `cloud.models.refresh` — re-fetch one direct vendor's model catalog

Control connection only. Re-fetches the cloud model catalog of one of the
seven cloud-catalog vendors (`anthropic`, `openai`, `meta`, `google`,
`alibaba`, `deepseek`, `kimi`; doc/CLOUD_CATALOG.md §8). kodo-vsix sends it
for each vendor with an active key whose `cloud_registry[vendor].fetched_at`
is `null` or older than 12 h — on every `hello.ack` and on an hourly sweep
(refreshing only catalogs older than 12 h) — when
a key is added or made active, and from the vendor tab's "Refresh model
list" button; `kodo-headless` sends it once after `hello` for the run's
vendor, with the environment's key.

```json
{ "type": "cloud.models.refresh",
  "vendor": "anthropic",
  "api_key": "sk-ant-…" }
```

→ `cloud.models.refresh.ack`

```json
{ "type": "cloud.models.refresh.ack",
  "vendor": "anthropic",
  "ok": true,
  "error": null,
  "registry": { "display_name": "Anthropic", "fetched_at": 1765650000.0,
                "refresh_error": null, "tier_defaults": { "...": "..." },
                "models": [ "..." ] } }
```

`registry` is that vendor's object exactly as `hello.ack`'s
`cloud_registry[vendor]` carries it, as it stands after the attempt. Like
§7.6i, the key travels in the request because a control-connection handler
has no session to pull one over; the server never stores or logs it, and
scrubs it from any `error` text. The reply comes from a background task
once the fetch ends (30 s cap), so the connection's other messages are
answered meanwhile and several refreshes may be in flight at once; match
each ack by its correlation id or `vendor`. Outcomes, none of them an error
frame:

| case | `ok` | `error` | `registry` |
|---|---|---|---|
| fetched and written | `true` | `null` | the new catalog, `fetched_at` set |
| fetch failed | `false` | the failure text | the last-known-good catalog (the user cache, else the snapshot), `refresh_error` set |
| empty `api_key` | `false` | `"No API key"` | the current catalog, untouched |
| unknown vendor (incl. `openrouter`/`bedrock`) | `false` | `"Unknown cloud catalog vendor '<vendor>'"` | `null` |

### 7.6j `skills.list` / `skills.delete` / `skills.install_scan` / `skills.install` / `skills.install_local` — installed Agent Skills

Control connection only, same framing as §7.6c — backs the **Kōdo Settings**
panel's "Skills" section (kodo-vsix `SkillsSection.tsx`). Reads and deletes the
skills the user has installed under `~/.kodo/skills` (doc/SKILLS.md), and lists
the read-only skills shipped with Kōdo beside them (doc/AGENT_BUILDER.md §7).

```json
{ "type": "skills.list" }
```

→ `skills.list.ack`:

```json
{ "root": "/home/u/.kodo/skills",
  "skills": [
    { "name": "halfbaked", "description": "",
      "path": "/home/u/.kodo/skills/halfbaked",
      "error": "SKILL.md has no `---` YAML frontmatter block.", "builtin": false },
    { "name": "kodo-agent-format", "description": "The file format of a Kōdo agent …",
      "path": "/…/site-packages/kodo/skills/builtin/kodo-agent-format",
      "error": "", "builtin": true },
    { "name": "pdf", "description": "Use this skill whenever …",
      "path": "/home/u/.kodo/skills/pdf", "error": "", "builtin": false }
  ] }
```

`name` is the skill's **directory name** — its identity, and the value
`skills.delete` takes. `root` is sent so the panel can name and open the skills
directory without rebuilding the path client-side. Entries are name-sorted
(case-insensitive).

A directory that failed to load is **included**, with an empty `description`
and a non-empty `error`: the panel shows it as an error row so a broken skill
can be seen and deleted rather than silently vanishing. An agent never sees
those — `use_skill` and the prompt catalog both read only the usable subset.
Non-directory entries in the skills root (a stray `README.md`) are not skills
and are omitted entirely.

`builtin: true` marks a skill **shipped with Kōdo**. Its `path` is inside the
installed package, and its name starts `kodo-`, a prefix reserved for shipped
skills: a user directory that takes it is listed as a broken row
(`builtin: false`, an `error` naming the rule). Shipped and user rows are sorted
together. `root` is always the user root.

```json
{ "type": "skills.delete", "name": "pdf" }
```

→ `skills.delete.ack` `{ "ok": true, "root": "...", "skills": [ ... ] }` with
the post-deletion listing — same refresh-from-response contract as
`security.rules.delete.ack` (§7.6c) — or
`{ "ok": false, "error": "...", "root": "...", "skills": [ ... ] }`, which also
carries the listing: the most likely failure is the panel showing a skill
someone already removed from disk, and a refreshed table is what makes that
obvious. kodo-vsix confirms with a native modal before sending; the server
performs no confirmation of its own. A shipped skill is refused with `ok: false`
(the panel offers no Delete for one); `skills.delete` only ever touches the user
root, so it does remove a user directory that took a shipped skill's name.

Deletion is recursive and irreversible (the whole skill directory, companion
files included). `name` is re-validated server-side regardless of what the
client sent — `kodo.skills.SkillStore` requires a single path component with no
separator and no `.`/`..`, then re-checks after `resolve()` that the parent is
still the resolved skills root, so a crafted or symlinked `name` cannot reach
outside the store (doc/SKILLS.md §6).

**Installing from a repository** is a separate two-step round trip — scan,
then install — rather than one `skills.add`, since the user needs to see and
pick from what a repo contains before anything is copied.

```json
{ "type": "skills.install_scan", "repo_url": "https://github.com/owner/repo" }
```

→ `skills.install_scan.ack`:

```json
{ "ok": true,
  "skills": [
    { "name": "pdf", "description": "Use this skill whenever …" },
    { "name": "commit-style", "description": "Use when writing a commit message …" }
  ] }
```

or `{ "ok": false, "error": "git is required to install skills from a repository, but was not found on PATH." }`.

`git clone --depth 1` runs into a throwaway temp directory, which is deleted
before this reply is sent — the reply carries only name/description, never a
path into the (already gone) clone. Only skills that load cleanly are listed,
the same filter `kodo.skills.load_skill` applies everywhere else; a
malformed `SKILL.md` in the repo is silently omitted rather than reported (it
would only confuse a user picking skills to install, not help them).

```json
{ "type": "skills.install",
  "repo_url": "https://github.com/owner/repo",
  "install": [ { "name": "pdf", "overwrite": false },
               { "name": "commit-style", "overwrite": true } ] }
```

→ `skills.install.ack`:

```json
{ "ok": true,
  "installed": ["commit-style"],
  "conflicts": ["pdf"],
  "missing": [],
  "root": "/home/u/.kodo/skills",
  "skills": [ ... ] }
```

The repo is **cloned again**, independently of any prior `skills.install_scan`
— nothing from that call is cached or kept alive server-side, matching
`kodo.skills.SkillStore`'s own stateless-between-calls convention. For each
requested name: absent from this fresh clone → `missing`; present, already
installed, and `overwrite` false → `conflicts` (nothing on disk touched);
otherwise the skill's whole directory (companion files included) is copied
into `~/.kodo/skills`, replacing any existing same-named skill, and the name
lands in `installed`. `overwrite` is **re-validated server-side** rather than
trusted, since the target can change between the scan and this call — the
one enforcement point for "prompt to confirm overwrite" (doc/SKILLS.md §2).
`root`/`skills` are the same post-install listing shape as `skills.list.ack`,
so the panel refreshes its table from this response alone, same
refresh-from-response contract as `skills.delete.ack`. A clone failure
replies `{ "ok": false, "error": "...", "root": "...", "skills": [...] }` —
the listing is still sent, unchanged, for the same reason `skills.delete.ack`
sends it on failure.

**Installing from a local file or directory** is a third install path,
alongside `skills.list`/`skills.delete` and the scan-then-install pair above —
backing the panel's "Install from a local file" native file picker
(doc/SKILLS.md §2, §5). Unlike the repo pair, there is no separate scan step:
`path` already names the one skill to install, so the first call already
knows whether it would install or conflict.

```json
{ "type": "skills.install_local", "path": "/home/u/some/dir/SKILL.md", "overwrite": false }
```

→ `skills.install_local.ack` — the **same shape** as `skills.install.ack`, so
the panel reuses its existing result handling, just with at most one name in
each list and `missing` always empty (there is no re-scan step to miss
against):

```json
{ "ok": true,
  "installed": ["pdf"],
  "conflicts": [],
  "missing": [],
  "root": "/home/u/.kodo/skills",
  "skills": [ ... ] }
```

`path` is a filesystem path to either a `SKILL.md` file or the directory
containing one — absolute in practice (the client already resolved it via a
native file picker), though the server also accepts one relative to its own
working directory. No `git` is involved and the directory is **not** scanned
recursively for further `SKILL.md` files the way the repo flow scans a whole
clone — installing several skills out of one local directory means calling
this once per skill's own subdirectory. A same-named skill already installed
lands in `conflicts` when `overwrite` is false (nothing on disk touched); the
panel then shows a native confirm dialog and resends with `overwrite: true`.
`{ "ok": false, "error": "...", "root": "...", "skills": [...] }` covers an
argument-level problem (`path` does not exist, or is not a `SKILL.md` file) or
a malformed `SKILL.md` — unlike the repo scan's silent skip of one broken
candidate among several, there is no fallback candidate when only one was
named, so this fails loudly instead.

Nor is there an invalidation event for any of the three install flows: the
prompt catalog is re-rendered from disk on every agent turn, so a skill added
or deleted here takes effect on the next turn with no `config.reload`
follow-up and no push to live sessions.

### 7.6l `agents.list` / `agents.delete` / `agents.install_scan` / `agents.install` / `agents.reload` / `agents.copy_scan` / `agents.copy` / `agents.validate` — user-installed agents

Control connection only, same framing as §7.6c — backs the **Kōdo Settings**
panel's "Agents" section (kodo-vsix `AgentsSection.tsx`, `InstallAgentsModal.tsx`,
`CopyAgentModal.tsx`, `AgentReportModal.tsx`). Reads, installs, copies,
validates and deletes the agents the user has installed under `~/.kodo/agents`
(doc/USER_AGENTS.md, doc/AGENT_BUILDER.md).

**Built-in agents are never rows in a listing here.** They are not the user's
to delete, and the picker already publishes them through `top_agents.list.ack`'s
`agents` catalog (§7.4g). The listing's separate `builtins` array names only the
built-ins `agents.copy` accepts as a source.

```json
{ "type": "agents.list" }
```

→ `agents.list.ack`:

```json
{ "ok": true,
  "root": "/home/u/.kodo/agents",
  "agents": [
    { "name": "reviewer", "kind": "agent", "version": "3.1.0",
      "label": "Reviewer", "description": "Audits an existing codebase…",
      "path": "/home/u/.kodo/agents/reviewer", "error": "", "warnings": 3,
      "selectable": true },
    { "name": "scanner", "kind": "subagent", "version": "1.6.0",
      "label": "Scanner", "description": "",
      "path": "/home/u/.kodo/agents/subagents/scanner", "error": "", "warnings": 0,
      "selectable": false }
  ],
  "builtins": [
    { "name": "kodo_problem_solver", "kind": "agent", "label": "Problem Solver" },
    { "name": "kodo_coder", "kind": "subagent", "label": "Coder" }
  ],
  "top_builtins": [
    { "name": "kodo_problem_solver", "label": "Problem Solver",
      "description": "One generalist agent tackles your request end to end." }
  ] }
```

`warnings` is the number of deterministic lint findings on the entry's prompt
(doc/AGENT_BUILDER.md §5.2) — `agents.validate` returns them. It is counted for
a broken row too whenever its prompt still parses. `builtins` lists every
built-in `agents.copy` accepts, top-level agents first: never an engine-driven
sub-agent and never an `interactive: false` agent. `selectable` is true for a
top-level agent the picker offers (false for a sub-agent and a broken row):
those are the rows the panel's Benchmark and Basics test run
(doc/AGENT_BUILDER.md §8). `top_builtins` lists every selectable built-in
top-level agent, for the panel's read-only "Built-in agents" list.

`kind` is `"agent"` (a top-level agent the user selects) or `"subagent"` (one
another agent delegates to). A non-empty `error` is a bundle that failed to
load, listed deliberately so a broken one is visible and deletable rather than
silently missing — the same contract `skills.list` has (§7.6j). The listing is
the **registry's** view, not the directory's: an entry that parses on its own
but is demoted for a cross-agent reason (a `subagents:` entry that does not
load, a sub-agent with no `## Purpose`) is a broken row, never a healthy one,
and a bundle copied in by hand appears after `agents.reload`. `path` is always
a directory — the bundle, or `subagents/<name>/` — the one Delete removes.
Top-level agents are listed before sub-agents, name-sorted within each kind.

```json
{ "type": "agents.install_scan", "source": "https://github.com/owner/repo" }
```

→ `agents.install_scan.ack`:

```json
{ "ok": true,
  "candidates": [
    { "name": "reviewer", "kind": "agent", "version": "3.1.0",
      "installed_version": "2.0.0", "error": "" },
    { "name": "scanner", "kind": "subagent", "version": "1.6.0",
      "installed_version": "", "error": "" }
  ],
  "conflicts": "  agent reviewer   installed: 2.0.0   incoming: 3.1.0" }
```

`source` is a local directory **or** a git URL — one message for both, because
the layout it must hold is the same either way. Nothing is written: a cloned
source goes to a throwaway temp directory deleted before this replies.

A non-empty `installed_version` is the existing-vs-incoming decision the client
puts to the user; `conflicts` is that same set pre-rendered as the multi-line
list to show (`SourceScan.conflict_report()`), so the panel and the CLI ask the
question with identical words. A non-empty `error` on a candidate is an entry
that cannot be installed at all — reported rather than dropped, so the user can
see why the bundle they downloaded is one agent short.

`{ "ok": false, "error": "…" }` when the source is unreadable, the `git` CLI is
missing, or the clone failed.

```json
{ "type": "agents.install", "source": "https://github.com/owner/repo",
  "replace": true, "names": ["reviewer"] }
```

→ `agents.install.ack` — `{ ok, error, installed, kept, skipped, missing }`
plus the same `agents`/`root` listing `agents.list` returns.

`replace` is the user's answer to the keep-or-replace question and applies to
**every** conflicting entry; `names` narrows the install to a subset (omit it to
install everything). The source is re-read rather than trusting the prior
`agents.install_scan` — nothing is cached between the two — which is what makes
`missing` meaningful: a source that changed in between is reported, not silently
half-installed.

```json
{ "type": "agents.delete", "name": "reviewer", "kind": "agent" }
```

→ `agents.delete.ack` — `{ ok, error }` plus the post-deletion listing.
`kind: "agent"` deletes the whole bundle directory; `"subagent"` deletes that
sub-agent's directory, `subagents/<name>/`. `UserAgentStore` re-validates that
`name` is a single path component resolving inside the directory it is deleted
from, so a crafted name cannot reach outside it. A failure still carries the
refreshed listing — the likeliest cause is a panel showing something already
removed from disk, and the refreshed table is what makes that obvious.

```json
{ "type": "agents.reload" }
```

→ `agents.reload.ack` — `{ ok, error }` plus the listing. For the user who
edited a bundle by hand rather than installing it.

```json
{ "type": "agents.copy_scan", "name": "kodo_guide", "prefix": "acme_" }
```

→ `agents.copy_scan.ack`:

```json
{ "ok": true, "name": "kodo_guide", "prefix": "acme_",
  "members": [
    { "source": "kodo_guide", "name": "acme_guide", "kind": "agent",
      "installed_version": "" },
    { "source": "kodo_coder", "name": "acme_coder", "kind": "subagent",
      "installed_version": "(unversioned)" }
  ],
  "conflicts": "  subagent acme_coder   installed: (unversioned)   incoming: (unversioned)" }
```

What copying built-in `name` under `prefix` would write, without writing it
(doc/AGENT_BUILDER.md §3): the source first, then every sub-agent and critic its
`subagents:` and `critic:` reach, each renamed by replacing `kodo_` with
`prefix`. A non-empty `installed_version` is a member whose new name is already
a directory under the user root (`(unversioned)` when what is there declares no
version or does not load); `conflicts` renders that set exactly as
`agents.install_scan` does. `{ "ok": false, "name", "prefix", "error" }` when
`name` is not a built-in that can be copied, or `prefix` does not make a valid
user agent name for every member (it must start with a lowercase letter, hold
only lowercase letters, digits and underscores, not start with `kodo_`, and
keep every `run_subagent_<name>` within 64 characters).

```json
{ "type": "agents.copy", "name": "kodo_guide", "prefix": "acme_", "replace": false }
```

→ `agents.copy.ack` — `{ ok, error, name, prefix, copied, kept, failed }` plus
the listing. `replace` answers keep-or-replace for every member whose name is
taken; a kept member is listed in `kept` and left untouched. Writes are
all-or-nothing: every file is rendered into a temporary directory and checked
with the strict loaders before any member is moved into place. `failed` is
`["<name>: <why>", …]` for every copied member the reloaded registry could not
load (e.g. a kept member that no longer fits the fresh copy). A refused copy, or
one that could not be written, replies `{ ok: false, error, name, prefix }`
with no listing — nothing changed on disk.

```json
{ "type": "agents.validate", "name": "acme_guide" }
```

→ `agents.validate.ack`:

```json
{ "ok": true,
  "report": { "name": "acme_guide", "kind": "agent", "load": "ok", "error": "",
              "path": "/home/u/.kodo/agents/acme_guide/agent_acme_guide.md",
              "findings": [
                { "rule": "L6 vague-qualifier", "severity": "warning", "line": 46,
                  "message": "vague qualifier 'may' — replace it with a definite rule or a measurable threshold" },
                { "rule": "L5 sections", "severity": "warning", "line": null,
                  "message": "no '## Workflow' section, which a top-level agent requires" }
              ] } }
```

Any agent, built-in or user, loaded or broken (doc/AGENT_BUILDER.md §5.1–§5.2).
`load: "error"` carries the reason the registry demoted the agent in `error`
(the broken row's text). Every finding is a `"warning"`; `line` is the 1-based
line in the file at `path`, frontmatter included, or `null` for something
absent. Read-only: nothing is reloaded. `{ ok: false, name, error }` when no
agent by that name is loaded or broken.

**Every mutating message above reloads the registry before replying**, so a
newly installed agent is selectable with no server restart and the ack's listing
is already current. `ok: false` from a reload means the rebuild failed on a
*packaged* agent; `AgentRegistry.reload()` swaps only on success, so the
previous working set is still live and the session the user is in keeps working.

---

### 7.6l1 `harbor.options` — what the Benchmark / Basics test modal can offer

Control connection only. Backs the Settings panel's Benchmark and Basics test
modal (kodo-vsix `BenchmarkModal.tsx`, doc/AGENT_BUILDER.md §8). The panel
never runs a benchmark through the server: kodo-vsix builds a `kodo-harbor run`
command from this reply and runs it in an integrated terminal.

```json
{ "type": "harbor.options" }
```

→ `harbor.options.ack`:

```json
{ "ok": true,
  "models": [
    { "model": "qwen38-9b-distill-q4", "kind": "local", "description": "…",
      "credential": null, "vendor": "", "credential_env": [],
      "thinking_tiers": ["low", "medium", "high", "unlimited"],
      "default_thinking_tier": "medium", "control": false },
    { "model": "anthropic/claude-sonnet-5", "kind": "cloud", "description": "Claude Sonnet 5",
      "credential": false, "vendor": "anthropic", "credential_env": ["ANTHROPIC_API_KEY"],
      "thinking_tiers": ["low", "medium", "high"], "default_thinking_tier": "medium",
      "control": true }
  ],
  "suites": [ { "name": "agent-basics", "description": "Seven small tasks…" } ],
  "basics_suite": "agent-basics",
  "controls": ["terminus-2"],
  "jobs_dir": "/home/u/.kodo/harbor/jobs",
  "llama_running": false,
  "llama_model": "" }
```

`models` are `kodo-harbor list-models --json` rows (doc/HARBOR.md §2.6), read
through `kodo.harbor`; `credential` reflects the **server's** environment, and
kodo-vsix widens it with the keys it keeps in VS Code's secret storage, which
it passes to the terminal (AGENT_BUILDER D37). `suites` is the suite catalog:
built-in plus `~/.kodo/harbor/suites/`. `llama_running`/`llama_model` describe
the server's own llama-server, for the modal's memory warning (D20). A suite
file that does not load gives `{ok: false, error}`.

### 7.6n `bedrock.profiles.list` / `bedrock.token.generate` — Bedrock's AWS credentials

Control connection only. Together they back the AWS Bedrock tab's profile
section and the extension's token refresh (doc/LLM_REGISTRY.md §3b).

```json
{ "type": "bedrock.profiles.list" }
```

→ `bedrock.profiles.list.ack` `{ "profiles": ["default", "work"] }`, botocore's
`available_profiles`, sorted. Empty when there are none or the AWS config can't
be parsed.

```json
{ "type": "bedrock.token.generate", "profile": "work", "region": "us-east-1" }
```

→ `bedrock.token.generate.ack`
`{ "token": "bedrock-api-key-…", "issued_at": 1730000000.0, "expires_at": 1730003600.0 }`
(epoch seconds), or `{ "error": "<message for the user>" }`. An empty `profile`
means botocore's default credential chain. `expires_at` can be under an hour
after `issued_at`, because a token ends with the AWS session behind it.

The server runs a short-lived child process with `AWS_PROFILE` and `AWS_REGION`
in its environment and keeps nothing. Storing and refreshing the token is the
client's job. The reply comes from a background task, like §7.6m, because
minting can wait up to 60 s on `credential_process` or SSO and the connection
registry handles frames one at a time.

### 7.6m `local_llm.hf_search` — search Hugging Face for GGUF repos

Control connection only. Backs the search-as-you-type field of kodo-vsix's
"Add local LLM (GGUF) from huggingface.com" dialog (doc/LLM_REGISTRY.md
§4.0c). The repo id the user picks goes to the Model Importer via `agent.run`
(§7.4h).

```json
{ "type": "local_llm.hf_search", "query": "qwen 27b" }
```

→ `local_llm.hf_search.ack`

```json
{ "query": "qwen 27b",
  "results": [ { "repo_id": "unsloth/Qwen3.8-27B-GGUF", "author": "unsloth",
                 "publisher_tier": "known", "downloads": 6566855, "likes": 4901,
                 "gated": false, "last_modified": "2026-08-20T10:11:12.000Z",
                 "base_model": "Qwen/Qwen3.8-27B", "license": "apache-2.0",
                 "in_catalog": true } ],
  "error": "" }
```

- Unlike the `local_llm.*` mutations of §7.6, it replies to the request
  itself and never with `local_llm.registry_state`.
- `query` is echoed exactly as sent, so a client can drop a reply to text the
  user has typed past. Each search is answered from its own server task, so
  replies can arrive out of order.
- `results` holds at most 20 repos carrying the `gguf` tag. They are ordered
  by `publisher_tier` (`"top"`, then `"known"`, then `"other"`), and by
  downloads within each tier. `base_model`/`license` are the repo's
  `base_model:`/`license:` tag values, `""` when it has none. `in_catalog`
  means an entry the local registry serves already uses the repo.
- A query shorter than 2 characters after trimming replies `results: []`
  without reaching the Hub.
- A Hub failure (unreachable, HTTP error, unreadable reply, 8-second timeout)
  replies `results: []` with a non-empty `error`. The client shows the error
  inline rather than as a toast.
- The server never sends `hf_token.request` for a search; it uses its own
  `HF_TOKEN`, if any.

### 7.6p `ds4.status` / `ds4.install` / `ds4.uninstall` — DwarfStar engine

Control connection only (since 2026-12-19). Backs the "DwarfStar" section of
kodo-vsix's Kōdo Settings → Local Inference, below "Llama.cpp"
(doc/DS4_BACKEND.md §4). DwarfStar has no releases: kodo builds pinned commits
from GitHub's source tarballs, whose SHA-256s are pinned too, so a commit hash
is the version the panel shows and moving one is a kodo release. Since
2026-12-20 (D33) there is one pinned build per DwarfStar *branch* a shipped
model needs (`kodo.llms.ds4.DS4_BUILDS`): the **main** build
(`DS4_MAIN_BUILD`, `DS4_COMMIT`), which every model runs on unless its spec
names another, and the **ergo** build (`DS4_ERGO_BUILD`, DwarfStar's `ergo`
branch), which only Amazon Ergo needs. They live side by side under
`~/.kodo/ds4/<commit[:12]>/`. Since D43 (2026-12-20) installing DwarfStar
always installs **every** pinned build, whatever models are installed:
DwarfStar is up to date only when all of them are at their pins.

```json
{ "type": "ds4.status" }
{ "type": "ds4.status.ack", "installed_commit": "dd23541a2df726dae82fbba1cbb4fb233a6e5f02",
  "pinned_commit": "dd23541a2df726dae82fbba1cbb4fb233a6e5f02", "up_to_date": true, "problem": "",
  "all_up_to_date": false,
  "builds": [
    { "branch": "main", "pinned_commit": "dd23541a2df726dae82fbba1cbb4fb233a6e5f02",
      "installed_commit": "dd23541a2df726dae82fbba1cbb4fb233a6e5f02", "up_to_date": true,
      "needed_by": ["antirez-deepseek-v41-flash-1214-q2"] },
    { "branch": "ergo", "pinned_commit": "c980180a044d720ca3188ed25d21c7306e40553d",
      "installed_commit": null, "up_to_date": false,
      "needed_by": ["antirez-ergo-iq2-xxs-q2-k"] } ] }
{ "type": "ds4.install" }
{ "type": "ds4.uninstall" }
{ "type": "ds4.uninstall.ack", "installed_commit": null, "builds": [ ... ] }
```

- `ds4.status`: the top-level `installed_commit`, `pinned_commit` and
  `up_to_date` are the **main** build's, unchanged since 2026-12-19, so a
  kodo-vsix that predates D33 keeps working. `installed_commit` is `null`
  when nothing is built, or the commit of an older main build (then
  `up_to_date` is false). `up_to_date` means the pinned commit is built.
  (Until 2026-12-20 it also required the quantizer library
  `gguf-tools/libds4quants.dylib`, which the removed model conversion needed.)
  `problem` is `""`, or why this machine can't build DwarfStar (not an Apple
  Silicon Mac, no Xcode Command Line Tools); the panel then disables Install.
  `builds` (since 2026-12-20) has one row per pinned build, main first, with
  the same three fields per build plus `branch` and `needed_by`: the
  installed catalog entries that launch on it (informational since D43).
  `all_up_to_date` is true when every pinned build is at its pin (since
  D43; before, only the main build, builds installed models needed, and
  builds on disk counted), which is what the panel's Install/Update button
  follows.
- `ds4.install`: brings every pinned build that isn't at its pin up to it,
  main first, in one `ds4.install.progress` (§5.12) stream on the requesting
  connection whose percentages span all of them (each build: download
  measured against its pinned tarball size, checksum check, unpack,
  `make ds4-server`); only the last build's 100 ends it. Nothing to do → one
  `percent: 100, up_to_date: true` frame and nothing else. A checksum
  mismatch fails with `percent: -1`, and the failing build installs nothing.
  A build deletes every build directory whose commit kodo no longer pins
  (never another pinned build), so when one exists a running ds4-server is
  stopped first (with a `llama.state {running: false}` on the connection).
- `ds4.uninstall`: stops a running ds4-server, deletes `~/.kodo/ds4` (every
  build), then acks what is still on disk: the main build's
  `installed_commit`, and `builds` as in `ds4.status`. A failed delete sends
  `EVT_ERROR` with code `ds4_uninstall_failed` first. Models built for
  DwarfStar stay installed; launching one says to install DwarfStar again.

`local_llm.install` of a DwarfStar model installs DwarfStar first when it
isn't up to date, exactly like `ds4.install`: every pinned build, not only
the one that model runs on (D43; the same lock serializes it with
`ds4.install`), so the section is optional. Launching a model whose build is missing or at an older commit
fails with a message naming the build and pointing here.

### 7.6q `notes_settings.get` / `notes_settings.set` — how notes reach an agent

Control connection only, same framing as §7.6d. Backs the "Notes" section of
the Kōdo Settings panel. Reads and writes `notes.delivery`
(doc/SETTINGS.md §2.9, doc/NOTES.md §6) in `~/.kodo/etc/settings.json`.

```json
{ "type": "notes_settings.get" }
```

→ `notes_settings.get.ack` `{ "delivery": "on_demand" }`

```json
{ "type": "notes_settings.set", "delivery": "match_prompt" }
```

→ `notes_settings.set.ack` `{ "delivery": "match_prompt" }`, the value as
stored, so the panel refreshes from the response alone.

`delivery` is `"on_demand"`, `"match_prompt"` or `"list_all"`. Both directions
replace a missing or unknown value by `"on_demand"` rather than erroring. The
engine reads the setting at each prompt, so `.set` needs no `config.reload`.

### 7.6r `command_screening.get` / `command_screening.set` — the switch for command screening

Control connection only, same framing as §7.6d. Reads and writes
`command_screening` (doc/SETTINGS.md §2.10, doc/COMMAND_SCREENING.md §15 A14)
in `~/.kodo/etc/settings.json`.

```json
{ "type": "command_screening.get" }
```

→ `command_screening.get.ack` `{ "enabled": true, "available": false,
"reason": "The program bwrap is not installed. ..." }`

```json
{ "type": "command_screening.set", "enabled": false }
```

→ `command_screening.set.ack` with the same three fields.

`enabled` is the setting. `available` and `reason` describe the **machine**
alone, never the setting: whether commands can run in a sandbox here, and if
not, why, in whole sentences. `reason` is `""` when they can. Both requests wait for
the test of the sandbox while it still runs, for at most three seconds; after
that the reason says that the sandbox is not tested yet. For one session,
use `state.screening` (§5.1), which also takes the setting and the workspace
folders into account.

Anything but `false` in a `.set` counts as `true`. The change takes effect at
the next command, with no restart and no `config.reload`. After the reply,
every live session whose `state.screening` changed sends a `state` event.

### 7.7 Rules from a security review, and what is ⟪planned⟫

#### `security.add_rule` — add the rule a decision of the security expert offers

Session-scoped, since 2026-12-24. When Kōdo's security expert allows a command,
its entry in the feed (`security_review`) offers the "always allow commands
like this" choices for each part that a stored rule may allow. The client sends
this message when the user picks one (doc/COMMAND_SCREENING.md §9).

```json
{ "type": "security.add_rule", "session_id": "...", "tool_call_id": "toolu_01…",
  "part": 0, "scope": "session" | "global" }
```

→ `{ "type": "security.add_rule.ack", "ok": true }`, or `{ "type":
"security.add_rule.ack", "ok": false, "error": "The security review has no
such part." }`. An unknown session gets the usual `unknown_session` error. On
success `security.rule_added` (§5.9d) goes out as well, before the reply.

The message only points at a part of a review. The server takes the rule from
the `security_review` marker it wrote into the session's log, or into the log
of the sub-agent that ran the command, and ignores any other field of the
message. So the choice also works after a restart of the server. If a call has
several reviews with the verdict `allow`, the last one counts; they all carry
the same `parts`. A part whose stored `kind` is `"path"` becomes a path rule, as
at a permission prompt (doc/SECURITY_RULES_PLAN.md §2.7).

Nothing is stored, and `ok` is `false`, when the session has no review of that
call, when no review of it has the verdict `allow`, when the part does not
exist or offers no rule, and when `scope` is neither of the two values.

#### ⟪planned⟫ — standalone rules management, credential push

Persistent user-defined allow rules (FR-SEC-07) — generalized `(executable,
subcommand)` shapes layered into the heuristic rule ladder — are
**implemented**, but only as the *implicit* effect of `remember` on
`prompt.permission.response` (§6.7): allowing a gated call with a checkbox
checked installs the rule. `security.add_rule` above does the same from an
entry in the feed.
Global-scope listing/revoking now exists (§7.6c). The following remain
reserved for a **future session-webview rules panel**
(doc/SECURITY.md §10, SECURITY_RULES_PLAN.md Phase 3):

- Session-scope `security.rules.list` / `.delete` equivalents — not handled
  today; §7.6c is global-only.
- `credentials.set` — superseded by the `api_key.request`/response flow (§6.3):
  the server pulls keys on demand rather than the client pushing them.

### 7.8 Legacy — superseded constants

`ping`/`pong`, `session.resume`, and `approval.respond` remain defined for
backward compatibility but are superseded (WebSocket-level keepalive; automatic
resume on bootstrap; the response side of `prompt.approval`, respectively). New
code should not use them.

---

## 8. Reconnect semantics

The server's outbox (`src/kodo/transport/_outbox.py`) buffers events while the client is disconnected. On reconnect (`_handle_session_hello`, `SessionManager.replay_backlog`):

1. The server sends `hello.ack`, then a fresh `state` event, `session.name`, and — if any — `session.history`, so the client rebuilds its feed before anything else arrives.
2. It then replays every envelope buffered in the outbox while offline, in arrival order.
3. It also re-sends every still-unanswered server-initiated request (§6) — regardless of whether it was ever buffered — with its **original `id`**, so the client re-renders the panel and the eventual answer still resolves the same waiting future.

Steps 2 and 3 serve different cases and are both necessary. The outbox only ever holds frames that were sent *while the socket was already down* (a mid-turn event queued during the gap). A `prompt.*`/`api_key.request` frame, by contrast, is normally delivered live, *before* any disconnect — nothing buffers it — so without step 3 a reconnecting client (especially a fresh webview with no in-memory record of the prompt, e.g. after the extension host itself restarted) would never see it again, even though the server is still correctly waiting for an answer. This is what makes a pending permission/approval/question/API-key prompt genuinely survive a disconnect: the future backing it lives on the session-scoped `SessionChannel` (`kodo/transport/_connection.py`), not the socket-scoped `Connection`, so an ordinary disconnect never cancels it in the first place (doc/SECURITY.md §7b) — reconnect (step 3) just re-shows what was never actually lost. Because reply correlation is by `correlation_id`, a duplicated render (e.g. the client also had a stale in-memory copy) is idempotent.

Only genuine session teardown — explicit deletion, or the whole server process shutting down — actually cancels one of these waits, never a mere disconnect.

---

## 9. Non-goals

The following are deliberately **not** on the wire. Future contributors should not add them without a design conversation.

- **Session log content.** The audit trail (STATE_AND_LIFECYCLE.md §5) lives on disk; the protocol carries no message that exposes session JSONL. (`session.history` replays the *conversation*, not the raw log.)
- **Document content or diffs.** Review activity is conveyed only by `review.*` (§5.6): paths, statuses, round counters, and — since `review.findings` — each finding's own text and locations. File *content* and diffs still never travel this way; a fuller per-document view (e.g. a document's whole `.jsonl` history) is the planned "verbose review mode" (§9.1).
- **Checkpoint mirror operation internals.** Its commits, trees, and refs are not exposed beyond the `{root, sha, parent}` already on `agent.tool_call_detail`/`session.history` (§5.5b) and the flat `{sha, undone}` list `checkpoint.list`/`checkpoint.state` return (§7.4d/§5.5d) — no tree/ref/log browsing exists beyond that flat list.
- **Stage-machine transitions.** Internal workflow stages are not pushed as events. The user-visible signal is the `agent.started`/`agent.finished` sequence plus `state.phase`.
- **A document's `.jsonl` evolution log** as a distinct event class — its existence and status are summarized only via `review.*` and the Guide's own `guided_dev_status` tool calls (visible as ordinary `agent.tool_call_prep`/`agent.tool_call_detail` events), never pushed as its own message type.
- **Historical event replay beyond the outbox.** The protocol is "now and forward"; the on-disk logs and mirror are the archives.
- **Keepalive / backpressure at the application layer.** WebSocket ping/pong handles liveness; the outbox cap is the only bound (FR-WS-04).

### 9.1 Planned additive extensions

These are anticipated and structured so adding them is purely additive — no existing message changes shape.

- **Richer `state` snapshot** (§5.1): `cumulative_usd`, `last_checkpoint_sha`. (A `pending_prompts` field was previously anticipated here to let a reconnecting client discover an outstanding prompt; §8's request-replay mechanism solves that need directly — the client just receives the original `prompt.*`/`api_key.request` frame again — so it is no longer planned.)
- **Checkpoint-browsing UI.** `checkpoint.list` (§7.4d) is already implemented server-side and returns the full per-root checkpoint list today; only a client-side UI that calls it is planned — the undo/redo/rollback/roll-forward commands (§7.4c) are already implemented and in use, in both workflow modes.
- **A rules panel in the session's own view** (§7.7). Granting a rule (§6.7, §7.7) and listing and revoking rules in Kōdo Settings (§7.6c, §7.6e) are implemented.
- **Verbose review mode.** New event type(s) gated by a settings flag, carrying richer per-document status detail (e.g. a document's full `.jsonl` history). `review.started`/`review.verdict` stay as the low-fi default; `review.findings` (§5.6) already delivers the finding-level half of what this was originally meant to cover.
- **Streamed tool output.** A streamed form of `agent.tool_call_prep` for long-running shell commands; the single-event form remains valid for short calls.

---

## 10. Mapping back to requirements

| Section | Covers |
|---|---|
| 2, 3 | FR-WS-01, FR-WS-02, FR-SRV-03, FR-SRV-04 |
| 4 | FR-VSIX-06, FR-VSIX-09 |
| 5.1, 5.2 | FR-WF-08 |
| 5.3, 5.4 | FR-WS-02 (streaming), NFR-02 |
| 5.7 | FR-LLM-05, FR-LLM-06, FR-COS-01 |
| 5.8 | FR-AUT-01, FR-AUT-02 |
| 6.1 | FR-AGT-06, FR-AGT-NA, FR-WS-03 |
| 6.2 | FR-WF-05, FR-WF-06 |
| 6.3, 6.4 | FR-LLM (key brokerage) |
| 7.1 | (extension of user-input model) |
| 7.2 | FR-VSIX-07, FR-WF-07 |
| 7.3 | FR-AUT-01 |
| 7.4 | two-workflow selection (guided / problem-solving) |
| 8 | FR-WS-04 |
| 6.5, 7.4b | FR-SEC-05 (security layer permission prompt — doc/SECURITY.md) |
| 6.5 | FR-SEC-07 (persistent user-defined allow rules, per-part `parts`/`remember` — implemented; only a standalone list/revoke UI is planned, §7.7) |
| 6.5b, 7.4a | Edit Control review gate — pause create_file/edit_file for user review (new file / diff) before writing, with optional line-anchored feedback |
| 7.4c, 7.4d, 5.5d | FR-MIR-03/04 (checkpoint undo/redo/rollback/roll-forward + listing — implemented; only the client browsing UI is planned) |
| 5.13, 7.7, 9.1 | ⟪planned⟫ — FR-WKS-10/11, FR-COS-03 |
