# Kodo — Settings Reference

> Reference: [WS_PROTOCOL.md](WS_PROTOCOL.md) §7.5, §6.3–6.4; [LLM_REGISTRY.md](LLM_REGISTRY.md) for the full model-registry/effort-level design.

This document describes every key recognised in Kodo's settings file, where it lives, and how to change it at runtime.

---

## 1. File location

Kodo is a machine-wide singleton server rooted at `~/.kodo`. Settings live in a **single** `~/.kodo/etc/settings.json` — there is no per-workspace/per-project layering; any key absent from the file falls back to its compiled-in default (`kodo/server/_config.py`'s `_DEFAULT_USER_SETTINGS`).

`~/.kodo/etc/settings.json` is created automatically on first run with the defaults in §3. It is re-read fresh on every `config.reload` request (WS_PROTOCOL.md §7.5) and, for most keys, fresh on every LLM dispatch (no caching).

**API keys are not settings.** They are delivered at runtime over the WebSocket via the `api_key.request`/`api_key.revoke` pull protocol (WS_PROTOCOL.md §6.3–6.4) and held in memory only by the server — the kodo-vsix extension owns all persistent key storage (VS Code SecretStorage) and never writes a key to this file. See LLM_REGISTRY.md §6 for the extension-side multi-key management this now supports.

The local-model registry's user-added entries and the llama-server binary override live in a **separate** file, `~/.kodo/etc/local-llm-registry.json`, owned by `kodo/llms/_local_registry.py` — see LLM_REGISTRY.md §4. That file is not part of `settings.json` and is not affected by `config.reload`.

The VS Code extension's own display preferences (where sessions open, timestamps, sidebar pins, …) live in a third file, `~/.kodo/etc/ui-settings.json`, which the server never reads — see §4.

---

## 2. Keys

### 2.1 `log_level`

Python logging level for the server process.

| Value | Meaning |
|---|---|
| `"DEBUG"` | Verbose — every internal decision logged |
| `"INFO"` | Normal operation (default) |
| `"WARNING"` | Warnings and errors only |
| `"ERROR"` | Errors only |

```json
{ "log_level": "DEBUG" }
```

### 2.2 `mode`, `active_cloud_vendor`, `models`

Together these three keys are the **sidebar's** LLM selection. Full design
(registries, effort levels, resolution order) is in
[LLM_REGISTRY.md](LLM_REGISTRY.md) §2/§5 — this is the settings-file summary.

Since 2026-10-17 they no longer select the model of every session
([SESSION_LLM_BINDING.md](SESSION_LLM_BINDING.md)): an **unbound** session
(one that has not sent a prompt) follows them and copies them at its first
prompt; a **bound** session keeps its own copy — the local entry with its
profile and knobs, or the cloud vendor with a snapshot of its tier models — in
its `transient.json`. kodo-vsix writes a bound session's card back into these
keys when that session's tab comes to the front, so the sidebar always shows
the front session's LLM.

| Key | Type | Meaning |
|---|---|---|
| `mode` | `"local"` \| `"cloud"` | Which registry supplies the active model |
| `active_cloud_vendor` | string | Vendor key into `models.cloud` when `mode == "cloud"` (e.g. `"anthropic"`) |
| `models.local` | string | Local registry entry name used for every capability when `mode == "local"` |
| `models.cloud.<vendor>.<effort>` | string | Cloud `model_id` picked for that vendor + effort level (`low`/`medium`/`high`/`max`) when `mode == "cloud"`. Absent for a cloud-catalog vendor's tier the user never picked: that tier runs the catalog's tier default (below) |

```json
{
  "mode": "cloud",
  "active_cloud_vendor": "anthropic",
  "models": {
    "local": "unsloth-qwen38-27b-ud-q4-k-xl",
    "cloud": {
      "anthropic": { "high": "claude-opus-4-8" },
      "openrouter": { "low": "openrouter/auto", "medium": "openrouter/auto",
                       "high": "openrouter/auto", "max": "openrouter/auto" },
      "bedrock": { "high": "eu.anthropic.claude-opus-5-5" }
    }
  },
  "openrouter_auto_mode": false,
  "bedrock_region": "us-east-1"
}
```

Above, the user picked `claude-opus-4-8` for Anthropic's `high` tier; every
other Anthropic tier, and every tier of the other cloud-catalog vendors
(`anthropic`, `openai`, `meta`, `google`, `alibaba`, `deepseek`, `kimi`), has no
stored pick. **Tier resolution for a cloud-catalog vendor**
(doc/CLOUD_CATALOG.md §10, `resolve_model_key` in
`kodo/runtime/_llm_selection.py`): the stored pick for the tier when the
vendor's catalog holds it (a model the vendor merely deprecated keeps
working); otherwise the tier's default — the first id of the vendor's
`TIER_PREFERENCES` list (`kodo/llms/<vendor>/_catalog_table.py`) present in
the catalog, else the catalog's first visible model. A stored pick the catalog
no longer holds falls back to the default and logs a `WARNING` naming the
vendor, tier and missing id (once per server process). A fresh
`settings.json` therefore never pins a catalog vendor's model id; hello.ack's
`cloud_registry[vendor].tier_defaults` tells clients what each unpicked tier
runs (WS_PROTOCOL.md §4). For Anthropic, whose catalog is fetched from its
Models API, the unpicked tiers run `claude-haiku-5-5` (low),
`claude-sonnet-5-5` (medium), `claude-opus-5-5` (high) and `claude-fable-5-2`
(max) while the catalog lists them, each falling back to older models of the
same line (doc/LLM_REGISTRY.md §3).

Every vendor also has a `models.cloud_uniform.<vendor>` entry (a sibling of
`models.cloud`, not shown in the trimmed example above) — the "use one model
for all effort levels" shortcut. See §2.2d.

**Model switching**: change the relevant key(s), save the file, send `config.reload` — that moves every unbound session; a bound one moves at its next prompt after kodo-vsix sends `llm_selection.capture` on its connection (WS_PROTOCOL.md §7.4i). In local mode there is one active model regardless of a sub-agent's declared `capability`; in cloud mode, `capability` selects which of the active vendor's four effort-level assignments is used. There is no `default_model`/flat-`models`-dict scheme any more (an older revision of this document described one; it never matched the shipped code — see `resolve_model_key` in `kodo/runtime/_llm_selection.py` for the actual resolution logic).

**Registering a new model**: a cloud-catalog vendor's models come from its cloud model catalog (doc/CLOUD_CATALOG.md) — a model appears once the vendor's catalog lists it, not through a settings change. The two aggregators, OpenRouter and AWS Bedrock (doc/LLM_REGISTRY.md §3a/§3b), keep catalogs of their own, fetched at runtime and cached, so `models.cloud.openrouter.<effort>` can be set to any of OpenRouter's 400+ model ids, and `models.cloud.bedrock.<effort>` to any model id or cross-region inference-profile id available in the configured `bedrock_region`, without a kodo code change. Local models can be added live from the Local Inference Settings webview — from Hugging Face by the Model Importer agent (user catalog files, doc/LLM_REGISTRY.md §4.0b; the hand-filled `local_llm.add_huggingface` form was removed 2026-10-05), or with `local_llm.add_file`/`add_server_url` (WS_PROTOCOL.md §7.6) — without touching `settings.json` at all; only *which* installed local model is active goes through `models.local` here.

OpenRouter has no fixed lineup at all (doc/LLM_REGISTRY.md
§3a) — `models.cloud.openrouter` defaults every tier to the special router
pseudo-model `"openrouter/auto"`, overridable per tier in Manual mode; see
`openrouter_auto_mode` below for the separate all-tiers-locked-to-auto
toggle. AWS Bedrock has no fixed lineup either (doc/LLM_REGISTRY.md §3b) and,
unlike OpenRouter, no router pseudo-model to fall back on — every Converse
call names a concrete model or inference profile. A fresh `settings.json` holds
no `models.cloud.bedrock` ids: an unpicked tier runs its default for
`bedrock_region` (`kodo.llms.get_bedrock_tier_default`: the first model of the
tier's preference list the region offers, through its global profile when
there is one), and a stored pick the region's fetched catalog does not list
falls back to that default with a warning. Installs from before 2026-12-15 keep
the old shipped `us.anthropic.claude-sonnet-4-6` on every tier as stored
picks. There is no Auto-mode toggle for Bedrock.

### 2.2a `meta_contributor_tier`

Whether Meta's account-wide "contributor" pricing tier is active — trades
heavily discounted Muse Spark 1.3/1.2 token pricing for permission to train
future Meta models on the account's prompts/completions (doc/LLM_REGISTRY.md
§3). `false` by default. Real-world eligibility is country-restricted; the
Cloud AI Settings webview's Meta tab shows a warning and a pointer to Meta's
own documentation once this is turned on, rather than trying to enumerate
eligible countries client-side.

Same pattern as `active_cloud_vendor`/`models.cloud.<vendor>.<effort>` above —
a plain settings.json write (`extension/cloud-ai-settings.ts`'s
`setMetaContributorTier`) followed by `config.reload`, no dedicated WS
command. Read fresh, per LLM dispatch, by `kodo/runtime/_engine/_llm.py`'s
Meta vendor factory and passed into `MusePlugin`'s constructor — when `true`,
a call to a model whose contributor-mode variant Meta's model list includes
(Muse Spark 1.3 and 1.2 today) goes to that `<id>-contributor` id, both in the
literal API request and in the `Usage.model` reported back for pricing
(`kodo/llms/meta/_muse.py`, `_catalog_table.py`'s `PRICES`); its reasoning
effort is capped at the variant's own highest tier (`xhigh` on
`muse-spark-1.3-contributor`). Muse Wonder, Muse Ember and Muse Spark 1.1 have
no contributor mode and keep running at standard rates when picked.

It also moves Meta's tier defaults: while it is `true`, an effort tier with
no usable stored pick defaults to Muse Spark 1.3 (then 1.2) on every tier —
`_catalog_table.py`'s `CONTRIBUTOR_TIER_PREFERENCES`, through
`MetaCatalogSource.tier_preferences_for` — instead of Muse Ember (low) and
Muse Wonder (max), so turning it on never leaves an unpicked tier at standard
rates. `hello.ack`'s and `cloud.models.refresh.ack`'s `tier_defaults`
reflect the setting as it stood when the frame was built.

```json
{ "meta_contributor_tier": false }
```

### 2.2b `openrouter_auto_mode`

Whether OpenRouter's Cloud AI Settings tab is in Auto mode (doc/LLM_REGISTRY.md
§3a). `false` by default (Manual mode). When `true`,
`kodo/runtime/_llm_selection.py`'s `resolve_model_key` returns the router
pseudo-model `"openrouter/auto"` for every effort tier, **regardless** of
`models.cloud.openrouter` above — that map is deliberately left untouched
while Auto is on, so turning it back off restores whatever was picked
per-tier in Manual mode. The per-tier pickers are disabled client-side while
this is `true`.

Same pattern as `meta_contributor_tier` above — a plain settings.json write
(`extension/cloud-ai-settings.ts`'s `setOpenRouterAutoMode`) followed by
`config.reload`, no dedicated WS command, since there's no server-side
validation to run beyond a boolean. Read fresh, per LLM dispatch, by
`_resolve_model_key`.

```json
{ "openrouter_auto_mode": false }
```

### 2.2c `bedrock_region` and `bedrock_profile`

Which AWS region Bedrock is called in (doc/LLM_REGISTRY.md §3b).
`"us-east-1"` by default. Bedrock is regional: which models exist, which
cross-region inference profiles can serve them, and what they cost all depend
on this.

**Deliberately a plain setting rather than part of the credential.** A region
is not a secret, and `_resolve_plugin` already hands each vendor's plugin
factory the whole settings dict. So the region rides here, gets a plain dropdown
in the Bedrock tab, and reaches `BedrockPlugin`'s constructor exactly the way
`meta_contributor_tier` reaches `MusePlugin`'s.

Same write pattern as `meta_contributor_tier`/`openrouter_auto_mode` above —
a plain settings.json write (`extension/cloud-ai-settings.ts`'s
`setBedrockRegion`) followed by `config.reload` — with one extra client-side
step: the fetched model catalog is region-scoped server-side, so changing this
makes `hello.ack`'s `bedrock_catalog` field read empty and the extension
immediately re-fetches it for the new region (WS_PROTOCOL.md §7.6i). Read
fresh per LLM dispatch, so a region change takes effect on the next call with
no restart. A bearer token works only in the region it was minted for, so a
region change also mints a new one.

`bedrock_profile` is the AWS profile that token is minted from, also read by
kodo-vsix, set through `setBedrockProfile`, and passed to the helper process as
`AWS_PROFILE` (doc/LLM_REGISTRY.md §3b). `""`, the default, means no profile:
botocore's default credential chain decides, which is what an instance role or
environment credentials need. It is the one Bedrock setting the server only
stores, since each `bedrock.token.generate` request names the profile.

```json
{ "bedrock_region": "us-east-1", "bedrock_profile": "" }
```

### 2.2d `models.cloud_uniform.<vendor>`

Per-vendor "use one model for all effort levels" shortcut (doc/LLM_REGISTRY.md
§3c) — an alternative to picking a model per effort tier in
`models.cloud.<vendor>` above, for a user who just wants one specific cloud
model handling every call to that vendor.

| Key | Type | Meaning |
|---|---|---|
| `models.cloud_uniform.<vendor>.enabled` | boolean | Whether the shortcut is active for that vendor. `false` by default for every vendor. |
| `models.cloud_uniform.<vendor>.model_id` | string \| `null` | The model every effort tier resolves to while `enabled` is `true`. `null` until the user first picks one — a `null`/missing `model_id` with `enabled: true` is treated as "not actually configured yet" and falls through to `models.cloud.<vendor>` exactly as if `enabled` were `false`. |

When `enabled` is `true`, `kodo/runtime/_llm_selection.py`'s `resolve_model_key`
returns `model_id` for **every** capability, regardless of
`models.cloud.<vendor>` — that per-tier map is deliberately left untouched
while this is on (same non-destructive-override shape as
`openrouter_auto_mode` above), so turning `enabled` back off restores whatever
was picked per-tier, with no data loss. The four per-tier pickers are disabled
client-side while this is on.

Both this key and `models.cloud.<vendor>` are editable from **two** kodo-vsix
surfaces as of 2026-09-10: the Kōdo Settings → Cloud AI tab, and cloud mode's
sidebar band (doc/LLM_REGISTRY.md §7.2). They are two views onto one setting
— the same host-side setters, refreshed together — not independent copies.

**OpenRouter is a special case**: this shortcut and `openrouter_auto_mode`
are mutually exclusive at the UI layer — the Cloud AI Settings webview
disables each checkbox while the other is checked (the sidebar band locks
outright, with a note, while Auto mode is on), so a user can never have
both active from the UI. If a hand-edited `settings.json` somehow sets both,
`_resolve_model_key` checks `openrouter_auto_mode` first, so Auto mode wins.

Same write pattern as `meta_contributor_tier`/`openrouter_auto_mode` above —
a plain settings.json write (`extension/cloud-ai-settings.ts`'s
`setCloudUniformEnabled`/`setCloudUniformModel`) followed by `config.reload`,
no dedicated WS command. Read fresh, per LLM dispatch, by
`_resolve_model_key`.

```json
{
  "models": {
    "cloud_uniform": {
      "anthropic": { "enabled": true, "model_id": "claude-sonnet-5" },
      "openai": { "enabled": false, "model_id": null }
    }
  }
}
```

### 2.3 Context limit (per-model — not a setting)

The token budget for a top-level agent's **main context** (the shared Guide / Problem Solver conversation) is **not** a global setting. It is the **current model's context window**, defined per model as `context_window` in the cloud model catalog (doc/CLOUD_CATALOG.md) or `kodo/llms/local_registry/` (for the two fetched-catalog vendors, from the catalog entry instead — OpenRouter reports a real `context_length`, while Bedrock reports none at all and takes it from Kōdo's Bedrock table, generated from AWS's model cards, doc/LLM_REGISTRY.md §3b) (e.g. Claude Opus/Sonnet/Fable = 1,000,000; Haiku 4.5 = 200,000; local Qwen3 = 262,144; local Gemma = 131,072), resolved via `kodo.llms.get_context_window`. After every top-level agent turn the engine measures the context (last call's input + cache + output tokens); once it reaches **90%** of the current model's window it automatically runs the `kodo_compactor` sub-agent, which condenses the conversation into a shorter transcript — same turns, user prompts verbatim, no facts dropped — and resets the live context in place (a `compaction` marker is written to `session.jsonl`; the full log is kept as audit). The user can also trigger this at any idle moment via the header's **Compact now** button (`compact.now`).

Because the limit follows the model, **switching the model changes it immediately** (`config.reload` notifies every live session). Switching to a model whose window is **smaller than the live context** triggers an auto-compaction *using the outgoing model* before the switch takes effect (see STATE_AND_LIFECYCLE.md §4.5). The legacy `context_limit` setting was **removed**; to change the budget, change the model or edit its `context_window` in the registry.

### 2.4 `cloud_concurrency`

Maximum number of concurrent in-flight requests per cloud vendor feed (`kodo/llms/_gateway.py`). Local inference always uses a serial feed (`max_slots == 1`) regardless of this setting, since one `llama-server` process serves one request at a time.

```json
{ "cloud_concurrency": 2 }
```

### 2.5 `llm_models_dir`

Overrides the directory where downloaded GGUF files are cached (default `~/.kodo/llama.cpp/models`). Read directly by `kodo/llms/llamacpp/_manager.py`'s `get_local_model_manager`.

### 2.6 `stuck_detection`

Governs the stuck-agent watchdog (doc/STUCK_DETECTION.md) — detects a turn that ended without finishing its task (e.g. an empty final response, or one truncated by the output-length cap) and nudges the agent to continue. This same block also gates the mid-stream cyclic-thinking detector (doc/STUCK_DETECTION.md §2.7), which catches a thinking block degenerating into a repetition loop *while it streams*, rather than after the fact, and the mid-stream tool-call-argument repetition detector (§2.10), the same check applied to a tool call's streamed arguments instead — both reused unchanged rather than exposing a second settings surface. The mid-stream think-in-tool-call detector (§2.9) is the one exception: it is *never* gated by this block at all, since a stray `<think>` tag inside tool-call arguments is a hard protocol violation, not a stall heuristic. Exposed in the Kōdo Settings webview panel's "General" section via the `stuck_detection.get`/`.set` WS commands (WS_PROTOCOL.md §7.6d); this file is still the on-disk ground truth, and hand-editing it + sending `config.reload` still works.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `stuck_detection.active` | `"off"` \| `"local_only"` \| `"local_and_cloud"` | `"local_only"` | Which model residence the watchdog (and the cyclic-thinking detector) runs for. Local LLMs are the primary target — both are small/quantized-model failure modes cloud models rarely exhibit. |
| `stuck_detection.scope` | `"top_level"` \| `"top_level_and_subagents"` | `"top_level_and_subagents"` | Whether only the main top-level agent (Guide/Problem Solver) is watched, or sub-agents (spawned through a `run_subagent_<name>` tool) too — applies to both detectors identically. Defaults to covering sub-agents: their tool calls (e.g. `return_result`) stream through the same mid-stream cyclic-argument detector, and excluding them by default left a real gap (doc/STUCK_DETECTION.md §2.10). |
| `stuck_detection.auto_unstuck_interactive` | `bool` | `false` | Outside autonomous mode, whether a detected stall is nudged automatically (`true`) or surfaced as a `prompt.stuck_alert` the user must confirm (`false`). Autonomous mode always nudges immediately, regardless of this flag. **Ordinary stall remediation only** — the cyclic-thinking detector never consults this flag, since by the time it fires the stream is already dead and the repeated content already generated, so remediation there is always immediate. |

```json
{ "stuck_detection": { "active": "local_only", "scope": "top_level_and_subagents", "auto_unstuck_interactive": false } }
```

### 2.7 `housekeeper_llm`

Which small local model backs session titling and the opening greeting
(`kodo.titling`, doc/INTERNALS.md §10c) — the dedicated `llama-server`
instance that turns a first prompt into a short session title, invents a
short project name, and writes a brand-new session's opening greeting. A key
into the fixed catalog `kodo.titling.HOUSEKEEPER_LLM_OPTIONS`, each entry
carrying a HuggingFace `repo_id`/`filename` to download, a customer-facing
`display_name`/`description`, and its own per-task sampling temperatures
(`title_temp`/`project_name_temp`/`greeting_temp` — see doc/INTERNALS.md §10c;
not user-configurable, a code-level property of the model). Exposed in the Kōdo Settings webview panel's
"General" section as a "Housekeeper LLM" radio group via the
`housekeeper_llm.get`/`.set` WS commands (WS_PROTOCOL.md §7.6f); picking a
different option persists the change here and silently restarts the titler's
own `llama-server` on the newly selected model.

| Value | Meaning |
|---|---|
| `"minicpm5-1b-titler"` | MiniCPM5 1B (OpenBMB) — the smallest and fastest option; tiny download and memory footprint, at some cost to variety. |
| `"minicpm5-2b-titler"` | MiniCPM5 2B (OpenBMB) — **the default**; the same on-device family one size up, a little more nuance and variety. |
| `"qwen25-3b-titler"` | Qwen2.5 3B (Alibaba) — lighter/faster than the 4B, smaller download and memory footprint. |
| `"qwen35-4b-titler"` | Qwen3.5 4B (Alibaba) — the largest option; best title/greeting nuance, biggest download. |
| `"phi4-mini-titler"` | Phi-4 mini 3.8B (Microsoft) — a compact, cost-effective reasoner. |
| `"nanbeige43-3b-titler"` | Nanbeige4.3 3B (Nanbeige) — another compact option, a different model family. Nanbeige's own Q4_K_M GGUF; tokenizes correctly on llama.cpp b12751 or newer. Replaced `"nanbeige42-3b-titler"` (Nanbeige4.2 3B) on 2026-12-13. |

```json
{ "housekeeper_llm": "minicpm5-2b-titler" }
```

A missing or unrecognised value (e.g. hand-edited to an id no longer in the
catalog) falls back to the compiled-in default,
`kodo.titling.DEFAULT_HOUSEKEEPER_LLM_ID`. A retired id is not migrated to
its replacement: a user who had picked `"nanbeige42-3b-titler"` gets the
default until they pick again. The retired model's download is deleted at the
next titler start (doc/INTERNALS.md §10c, "Retired models"). Adding a new option is a code
change to `kodo.titling.HOUSEKEEPER_LLM_OPTIONS` (`kodo/titling/_server.py`)
— unlike the local chat-model registry (§2.2), there is no live "add a
housekeeper LLM" webview action.

---

### 2.8 `default_agent`

Which top-level agent a brand-new session starts on, overriding the one the
shipped configs declare. An agent **name** (`"kodo_guide"`,
`"kodo_problem_solver"`, a user-installed agent's name — see
[USER_AGENTS.md](USER_AGENTS.md)) or `""` for "no preference — use Kōdo's
default".

```json
{ "default_agent": "kodo_guide" }
```

Resolved by `AgentRegistry.default_top_agent()`, highest priority first:

1. this key, if it names a registered **selectable** agent;
2. the agent whose config declares `"default": true` — always a built-in one,
   since a user-installed agent claiming the default is refused.

A value that is unknown, non-selectable, or names an agent that has since been
uninstalled falls through to (2) rather than erroring — a stale settings file
must never stop a session from starting. (Resuming an *existing* session whose
stored agent is gone behaves differently, and deliberately: it reports the
missing agent rather than quietly starting on another — USER_AGENTS.md §7.)
There are no aliases: the pre-rename vocabulary (`"guided"`,
`"problem_solving"`) names no agent and simply falls through. A non-selectable
agent (`selectable: false` — the rule was built for the now-removed
validator's `kodo_judge`) is rejected for the same reason it is absent from the
picker: it has no interactive prompt, so a session must not begin there.

Read **fresh** each time the default is resolved, so a change applies to the
next session with no server restart. Exposed in the Kōdo Settings panel's
"General" section via the `default_agent.get`/`.set` WS commands
([WS_PROTOCOL.md](WS_PROTOCOL.md) §7.6k).

This only decides where a session *begins*; the agent can still be switched per
session from the composer's agent button.

### 2.9 `notes`

How the notes that agents store in `~/.kodo/notes` and in a project's
`.kodo/notes` reach an agent ([NOTES.md](NOTES.md) §6).

| Value of `notes.delivery` | Meaning |
|---|---|
| `"on_demand"` | **The default.** Nothing is added to any prompt. An agent looks notes up with `check_notes` when it starts on something. |
| `"match_prompt"` | Kōdo compares the user's prompt with the keywords of the notes and attaches the headers of the matches to the message. |
| `"list_all"` | A list of all notes is part of the system prompt of every agent that holds `check_notes`. |

```json
{ "notes": { "delivery": "on_demand" } }
```

A missing or unknown value counts as `"on_demand"`
(`kodo.runtime.notes_delivery`). The setting is read at each prompt, so a
change takes effect at the next prompt with no restart and no
`config.reload`. A headless run ignores it (HEADLESS.md §3). It is shown in the "Notes" section of the Kōdo Settings panel
through the `notes_settings.get`/`.set` WS commands
([WS_PROTOCOL.md](WS_PROTOCOL.md) §7.6q).

The user's standing instructions are not a setting. They are the text of
`~/.kodo/kodo.md` and of a project's `.kodo/kodo.md` (NOTES.md §3).

### 2.10 `command_screening`

Whether a shell command that Kōdo would ask about runs in an operating-system
sandbox first, with Kōdo's security expert, an AI agent, deciding about what
the sandbox blocked ([COMMAND_SCREENING.md](COMMAND_SCREENING.md)).

| Value | Meaning |
|---|---|
| `"on"` | **The default.** In Smart and in Autonomous mode, Kōdo screens such commands, on a machine that has a sandbox. |
| `"off"` | Nothing is screened. Smart asks the user, and Autonomous runs commands as Permissive does. |

```json
{ "command_screening": "on" }
```

Only `"off"` switches screening off. A missing or unknown value counts as
`"on"` (`kodo.runtime.command_screening_enabled`). The engine reads the setting
at each command, so a change takes effect at the next command with no restart.
The Kōdo Settings panel changes it through the `command_screening.get`/`.set`
WS commands ([WS_PROTOCOL.md](WS_PROTOCOL.md) §7.6r), and every live session
then sends a new `state` event. After an edit by hand, `config.reload` sends
that event.

The value `"on"` does not mean that commands are screened. The machine needs a
working sandbox, and no workspace folder of the session may contain the user's
home folder. `state.screening` (WS_PROTOCOL.md §5.1) says for each session
whether commands are screened, and why not. A headless run ignores the setting
([HEADLESS.md](HEADLESS.md) §3).

## 3. Default user settings

`~/.kodo/etc/settings.json` is written automatically on first server startup if it does not exist:

```json
{
  "log_level": "INFO",
  "mode": "local",
  "default_agent": "",
  "cloud_concurrency": 2,
  "active_cloud_vendor": "anthropic",
  "models": {
    "local": "unsloth-qwen38-27b-ud-q4-k-xl",
    "cloud": {
      "openrouter": {
        "low": "openrouter/auto",
        "medium": "openrouter/auto",
        "high": "openrouter/auto",
        "max": "openrouter/auto"
      }
    }
  },
  "meta_contributor_tier": false,
  "stuck_detection": {
    "active": "local_only",
    "scope": "top_level_and_subagents",
    "auto_unstuck_interactive": false
  },
  "notes": { "delivery": "on_demand" },
  "command_screening": "on"
}
```

An incompatible or missing file falls back to these compiled-in defaults key by key — there is no migration path from the older 3-tier/flat-`models`-dict schema.

## 4. kodo-vsix UI settings (`ui-settings.json`)

The VS Code extension keeps its own display preferences in a **separate** file,
`~/.kodo/etc/ui-settings.json`. The server never reads or writes it, and it is
not part of `settings.json` or `config.reload`: kodo-vsix reads it directly
(`readUiSettings`, `src/extension/settings-io.ts`) and writes it from the Kōdo
Settings panel (the panel-only `set_ui_settings` message, which carries only
the keys the user changed), from the sidebar pins, from the attach-file dialog
and from the local LLM pre-launch warning — always as a whole-file rewrite
merged onto the file's current contents. There is no WS message for any of
these keys. A missing file, or a missing or malformed
key, reads as that key's default, so a key added in a later release takes its
default for existing users too.

| Key | Default | Meaning |
|---|---|---|
| `sessionsInTabs` | `true` | Where sessions open (Kōdo Settings › General › "Where sessions open", §4.1). |
| `enterSubmits` | `true` | Enter sends the prompt and Shift+Enter adds a line (`false`: the reverse). |
| `showTimestamps`, `timezone`, `clockFormat` | `false`, `"system"`, `"ymd_24h"` | The opt-in "Show Timestamps" line above each conversation entry ([WS_PROTOCOL.md](WS_PROTOCOL.md)'s `ts` field). |
| `autoScroll` | `"auto"` | `"off"`, `"auto"` or `"always"` for the conversation feed. |
| `showAllLocalLlmQuants` | `false` | Local Inference lists quants this machine cannot run too ([LLM_REGISTRY.md](LLM_REGISTRY.md)). |
| `pinnedLocalModels`, `pinnedCloudVendors` | `[]` | Sidebar pins, in pin order. |
| `dismissedLocalLaunchWarnings` | `[]` | Local LLMs whose pre-launch warning the user chose never to see again. |
| `lastAttachDir` | `""` | The folder the attach-file dialog opens in. |

### 4.1 `sessionsInTabs`

Since 2026-12-13 every session opens as an ordinary editor tab by default, as
it did before kodo-vsix added the docked session view in VS Code's Secondary
Side Bar (2026-10-31). While the key is `true` the extension does not use the
docked view at all: the view and its three `kodo.dock.*` commands are hidden
(the positive context key `kodo.dockEnabled`, unset until the extension has
activated), and every path that used to open a session in the dock — New
Session, "Kōdo: Open Panel", the history picker, a workspace resume or reload,
Create Project — opens a tab instead.

Clearing the checkbox (`false`) brings back the docked behavior without a
reload, on VS Code 1.106 or later: the view shows again and user-started
sessions open in it. Setting it again hands the docked session off into an
editor tab without releasing it (the same no-release hand-off as the dock's
"Move to Editor Tab", so a turn in flight carries on — see
[SESSIONS.md](SESSIONS.md)), and a docked session remembered from before (for
example from a release that had no such option) opens in a tab once the
extension reconnects to the server. The file is machine-wide, so another open
window applies a change the next time it takes focus. A read of the file that
fails (another window half-way through rewriting it, an I/O error, malformed
JSON) changes nothing: the window keeps its current placement until a later
read succeeds. A missing file reads as the defaults, so sessions open in tabs.
