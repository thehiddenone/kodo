# LLM Registry — Cloud/Local Split, Effort Levels, Local-Model Management

> Where models come from, how a sub-agent's `capability` turns into an actual
> model, the four local-registry entry kinds, the llama-server binary
> override, and named multi-key cloud credential management.

Companion to [LLM_GATEWAY.md](LLM_GATEWAY.md) (request scheduling/feeds, once
a plugin is resolved), [WS_PROTOCOL.md](WS_PROTOCOL.md) (the wire shapes
referenced throughout — §4.1, §5.12/§5.12a, §6.3/§6.4, §7.5/§7.6), and
[LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) (how a `hardcoded_hf`/
`custom_hf` entry's GGUF actually gets downloaded/paused/resumed/removed on
disk — this doc covers only *which* entries exist, not how their bytes are
fetched).

---

## 1. Overview

The registry used to be one flat `dict[str, LLMEntry]` (`kodo/llms/_registry.py`)
shared by cloud and local models, discriminated by a `residence` field. It is
now two independent registries:

- **Cloud registry** (`kodo/llms/_cloud_registry.py`) — a two-tier
  `vendor → CloudModelInfo` tree read from the **cloud model catalog**
  (`kodo.llms.cloud_catalog`, doc/CLOUD_CATALOG.md): each of the seven direct
  vendors' fetched catalog in `~/.kodo/etc/cloud-models/<vendor>.json`, else
  the snapshot shipped in the package, completed from that vendor's own Kōdo
  tables (`kodo/llms/<vendor>/_catalog_table.py`). OpenRouter and Bedrock keep
  catalogs of their own (§3a, §3b).
- **Local registry** (`kodo/llms/local_registry/`) — a JSON catalog of
  GGUFs, one file per entry (shipped inside the package, plus user-editable
  files under `~/.kodo/local_llms/` that add entries or replace shipped ones,
  §4.0), merged with a user-managed external collection persisted in
  `~/.kodo/etc/local-llm-registry.json`. Every entry here runs on llama.cpp;
  there is no `residence` field any more (it would always say `"local"`).
  `~/.kodo/etc/` itself is created eagerly by `WorkspaceLayout.init()` at every
  server startup (`kodo/project/_layout.py`, called from
  `server/_app.py:create_app`) — alongside `logs/`/`sessions/` — so it exists
  even before anything has been written into it.

A model *key* means different things depending on which registry it came
from: for cloud it is the `model_id` (the string sent to the provider API,
also the registry key — no separate synthetic key); for local it is the
entry's own `name`. `kodo.llms.get_context_window(model_key, kodo_dir)`
checks both registries so callers that only have a resolved key (e.g. the
compactor) don't need to know which one it came from.

---

## 2. Effort levels (`capability`)

Sub-agents declare a `capability` in their markdown frontmatter — unchanged
field name, now four values instead of three: `low`, `medium`, `high`, `max`
(default `medium` when absent/invalid; see `kodo/agents/_loader.py`).
Conceptually, for Anthropic: `low` ~ Haiku, `medium` ~ Sonnet, `high` ~ Opus,
`max` ~ Fable — but this is only the *default* mapping shown in the Cloud AI
Settings webview; each of the four effort panels lets the user assign **any**
model configured for that vendor, not just the suggested one.

`capability` is resolved to an actual model key by
`LLMPlumbingMixin._resolve_model_key` (`kodo/runtime/_engine/_llm.py`), reading
fresh settings on every dispatch:

- `mode == "local"` — every capability collapses to the single
  `settings["models"]["local"]` key (one local llama-server serves one model
  at a time; there's no per-capability local selection).
- `mode == "cloud"` — if the active vendor's "use one model for all effort
  levels" shortcut is enabled (`settings["models"]["cloud_uniform"]
  [active_cloud_vendor]`, §3c below), that one model wins regardless of
  *capability*. Otherwise, for a cloud-catalog vendor,
  `settings["models"]["cloud"][active_cloud_vendor][capability]` when the
  vendor's catalog holds it (a deprecated model keeps working), else the
  tier's default model (`get_cloud_tier_default`: the first id of the
  vendor's `TIER_PREFERENCES` list present in the catalog, else the first
  visible model). A stored pick the catalog no longer has logs one `WARNING`
  naming vendor, tier and id (doc/CLOUD_CATALOG.md §10). OpenRouter and
  Bedrock fall back through the vendor's `medium`/`high`/`max`/`low` entries,
  then the capability name itself.

`_resolve_plugin` then determines cloud-vs-local **by registry membership of
the resolved key**, not by re-checking `mode` — this matters for
`force_model_key` (used so a model-switch compaction runs on the *previous*
model even if `mode` itself changed since that model was selected; see
`ContextCompactor.handle_config_changed`, `kodo/runtime/_engine/_compaction.py`).

---

## 3. Cloud registry

Every catalog model is a `kodo.llms.CloudModelInfo` (doc/CLOUD_CATALOG.md §3):
`model_id` (the API id, also the registry key), `name`, `description`,
`recommendation` (the "when to pick this" blurb), `context_window`,
`max_output_tokens`, `pricing` (`CloudPricing`, one or more `CloudPriceTier`s;
`None` = price unknown), `thinking_tiers`/`thinking_default` (the tiers this
model accepts), `hints` (vendor-private request-shape facts its plugin reads)
and `deprecated` (hidden from pickers, still resolvable).

Each vendor package (`kodo.llms.<vendor>`) exports a `CATALOG_SOURCE`
(`kodo/llms/<vendor>/_catalog.py`) whose `fetch` lists the vendor's models
and whose `enrich` fills what the API lacks from `_catalog_table.py`. Every
vendor's model list comes from its own API (all seven sources are live), so
no table lists models; the tables are `RECOMMENDATIONS`, `PRICES` (first-prefix-wins rules, also
used for an id in no catalog), `THINKING_FAMILY`, per-model thinking tiers
and hints, `TIER_PREFERENCES` (each effort tier's default model, most
preferred first) and `MODEL_PREFIX`. `kodo/llms/_cloud_registry.py` reads the
catalogs (`get_cloud_registry(kodo_dir)` — visible models; `get_cloud_entry`/
`find_cloud_vendor` — deprecated included; `get_cloud_tier_default`) and keeps
`_CLOUD_VENDOR_MODULE`, the vendor slug → dotted plugin module map
(`"kodo.llms.anthropic"`, …, plus OpenRouter and Bedrock) — one plugin class
per vendor, handed a `CloudCatalogView` of its vendor's catalog by the
engine (`supported_models` and every per-model request-shape decision read
it, doc/CLOUD_CATALOG.md §7). Plugin resolution requires an exact catalog
match (`find_cloud_vendor`, `kodo/runtime/_engine/_llm.py`).

The vendor subsections below describe the lineup each vendor's
`_catalog_table.py` carries today; where they name a vendor's former
`_usage.py`, `_cloud_registry.py` tuple or `kodo/server/_config.py` tier
defaults, those tables now live in that vendor's `_catalog_table.py`
(`PRICES`, `TIER_PREFERENCES`; no vendor has a model-list table any more,
since every vendor's list comes from its API).

**Anthropic** (`kodo/llms/anthropic/`, plugin class `ClaudePlugin`) is a
**live** catalog: `AnthropicCatalogSource.fetch` (`_catalog.py`) calls
`GET https://api.anthropic.com/v1/models` (header `anthropic-version:
2023-06-01`, `limit=1000`, following `has_more`/`last_id` through every page)
and keeps every entry whose `type` is `"model"` and whose `lifecycle` is not
`"retired"` — the Models API lists only Messages-API Claude models, and the
plugin can drive each of them because it reads the request shape from the
same response. No id patterns are involved:

- **Deprecated / shutdown-dated**: `lifecycle == "deprecated"`, or a
  `deprecated_at`/`retires_at` date, gives `deprecated=True` (hidden from
  pickers, still resolvable; on 2026-12-13 that is `claude-opus-4-5-20251101`).
- **Snapshots vs aliases**: ids are kept exactly as listed — the API lists one
  id per model (dateless from the 4.6 generation on, dated before it, e.g.
  `claude-haiku-4-5-20251001`) and no convenience aliases.
- **Limited-availability models** (Mythos) appear only when the key's list
  holds them, and are then kept.

From the API: `display_name` → `name`, `max_input_tokens` →
`context_window`, `max_tokens` → `max_output_tokens`, `created_at` →
`created`, and the request shape as hint `thinking_mode` — `"enabled"`
(`budget_tokens`) when `capabilities.thinking.types.enabled` is supported,
else `"adaptive"`, else `"none"`. Opus/Sonnet 4.6 accept both shapes and get
budget thinking, although Anthropic deprecates it there: adaptive thinking on
those two turns on interleaved thinking with summarized (non-empty) thinking
text, so one response can hold several signed thinking blocks, and the engine
replays one block per assistant turn (joined text, last signature), which
Anthropic rejects. Budget thinking without the interleaved beta returns one
block, as Kōdo sent before the live catalog; once the API stops listing
`types.enabled` for them they move to adaptive by the same rule. An adaptive
model's `thinking_tiers` are the `capabilities.effort` levels it supports, in
the family's order and vocabulary (a level the family lacks is dropped).
Order is flagship first: by line (`LINE_ORDER`: fable, mythos, opus, sonnet,
haiku; unknown lines last), newest first within a line.

`_catalog_table.py` holds only what the API lacks, each table citing the
Anthropic page it came from (2026-12-13): `PRICES` (pricing page; exact ids,
a dated snapshot priced through its dateless id, the 5-minute cache-write
column Kōdo's `cache_control` uses, Haiku 5.5's second tier above 100K prompt
tokens, rows kept for the retired Opus 4/4.1 and Sonnet 4/4.5; no family
fallback, so an unlisted id is "price unknown"), `RECOMMENDATIONS` (the
models overview's one-line descriptions for Fable 5.2 / Opus 5.5 / Sonnet 5.5
/ Haiku 5.5, "prefer the latest model" for older ones), each model's default
effort (`medium` on Opus 5.5 and Haiku 5.5, `high` elsewhere — effort page),
`BUDGET_THINKING_TIERS` (an extended-thinking-only model such as Haiku 4.5
takes the whole vocabulary, mapped onto the plugin's `budget_tokens` sizes),
`LINE_ORDER` and `TIER_PREFERENCES`: low → `claude-haiku-5-5`, then
`claude-haiku-4-5-20251001`; medium → `claude-sonnet-5-5`, `claude-sonnet-5`,
`claude-sonnet-4-6`; high → `claude-opus-5-5`, `claude-opus-5`, `4-8`, `4-7`,
`4-6`; max → `claude-fable-5-2`, `claude-fable-5-1`, `claude-fable-5`, then
`claude-opus-5-5`, `claude-opus-5`. Every visible model is selectable in any
effort panel. `enrich` never overrides an API value; the description (no API
field) is "Anthropic " + the display name. `Usage.input_tokens` is Anthropic's
own `input_tokens`, which already excludes cache reads and writes (D5).

**OpenAI** (`kodo/llms/openai/`, plugin class `GPTPlugin`) — a **fetched**
catalog. `OpenAICatalogSource.fetch` (`_catalog.py`) lists
`GET https://api.openai.com/v1/models` with the user's key, following
`has_more`/`last_id` cursors should OpenAI ever page the list (today it
returns every model in one page and ignores `limit`). Each model object holds
only `id`, `object`, `created`, `owned_by` and `shutdown_date` — no
capability, modality or endpoint field, and `owned_by` is `"system"` for
nearly everything — so the drivable set is an id pattern plus one API field:

1. keep `gpt-<major>[.<minor>][-<variant>][-healthcare][-YYYY-MM-DD]` with
   `major >= 5` (GPT-5 is the first generation that accepts the `reasoning`
   field the plugin always sends) and `variant` one of `astra`, `sol`,
   `terra`, `luna`, `pro`, `codex`, `mini`, `nano` or none. The `-pro` models
   are Responses-only, the endpoint the plugin streams from (their docs warn a
   request "may take several minutes"; a live `gpt-5.5-pro` stream completed
   on 2026-12-13). The `-healthcare` ids are the pricing page's "Healthcare
   model configurations" (a live `gpt-6.2-sol-healthcare` call completed on
   2026-12-13). The pattern leaves out `-search-api`, every audio/realtime/
   live/transcribe/tts/image model, embeddings, moderation and the rolling
   `chat-latest` alias. A new variant name stays out until it is added to
   the pattern;
2. previews are excluded (a `-preview` suffix does not match);
3. dated snapshots are kept, listed right after their alias, and share its
   table facts (name `"GPT-5.5 (2026-04-23)"`);
4. a non-null `shutdown_date` marks the model `deprecated` (hidden from the
   pickers, still resolvable — D1).

On 2026-12-13 that keeps 37 of the 94 listed ids, 32 visible: `gpt-6.3-astra`,
`gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-astra`,
`gpt-6-sol`, `gpt-6-luna`, the seven `-healthcare` configurations of those
(all but `gpt-6-sol`), `gpt-5.6-sol`/`-terra`/`-luna`, `gpt-5.5`,
`gpt-5.5-pro`, `gpt-5.4`, `gpt-5.4-pro`, `gpt-5.4-mini`, `gpt-5.2`,
`gpt-5.2-pro` (plus the dated snapshots of the last seven); deprecated are
`gpt-5.4-nano` (and its snapshot), `gpt-5.3-codex` and `gpt-5.1` (and its
snapshot). Display order is flagship first: version descending, then variant
(astra, sol, terra, luna, base, pro, codex, mini, nano), a `-healthcare` id
after its plain counterpart, alias before snapshots.

The API reports no name, limit, effort set or price (there is no pricing
endpoint: `GET /v1/pricing` answers 404), so `_catalog_table.py` supplies
them per alias id, each row citing the OpenAI page it came from:
`MODEL_FACTS` (name; the model page's tagline as `description`; its
"Maximum input tokens" as `context_window` — 922,000 for GPT-6.x/5.6,
272,000 for GPT-5.4 mini/nano and GPT-5.3-Codex; GPT-5.5, 5.4, 5.2, 5.1 and
the three Pro models give only the total window, so theirs is that total
minus the 128,000 max output (922,000 and 272,000), the relation every page
stating both figures shows; 128,000 `max_output_tokens`; `thinking_tiers` —
the page's `reasoning.effort` values minus `none`/`minimal` (medium, high,
xhigh for the Pro models); `thinking_default` — the page's default, `""`
where none is stated or it is `none`), `RECOMMENDATIONS` (the current four),
`PRICES` and `TIER_PREFERENCES`. `enrich` fills only fields the API left
unknown; nothing it reported is overridden. GPT-6.2 Sol and GPT-6.2 Astra
document no effort list (only that `none` is rejected); `low` and `max` were
accepted live on 2026-12-13, so both carry low…max. The `-healthcare`
configurations have no model page (`/models/<id>` answers 404), so they have
no `MODEL_FACTS` row: they show under their id with no description or limits,
take no effort parameter, and are priced from the pricing page (D1).

`PRICES` (<https://developers.openai.com/api/docs/pricing>): Standard rates,
`(input, output, cache_write, cache_read)` per 1M tokens, with a second
`CloudPriceTier` above 272,000 prompt tokens where the page has long-context
columns. `cache_write` is the default 30-minute write rate (1.25× input on
GPT-5.6 and later; Kōdo never sets `prompt_cache_options.ttl`); models before
GPT-5.6 show no write rate, so a write is billed as ordinary input. The Pro
models show no cached-input rate either, so a cached token is billed as
ordinary input. Prices
are keyed by exact alias id (a dated snapshot uses its alias's row), so an id
the table does not know is "price unknown", never a neighbour's rate. The
GPT-5.6 rows keep pricing the ids older session logs reference.

`TIER_PREFERENCES` follows the models page ("If you're not sure where to
start, use GPT-6.3 Astra …"; "Choose GPT-6.2 Sol to balance intelligence and
cost, or GPT-6 Luna for cost-sensitive, high-volume workloads"): `low` →
`gpt-6-luna`, `gpt-5.6-luna`, `gpt-5.4-mini`; `medium` → `gpt-6.1-terra`,
`gpt-5.6-terra`, `gpt-5.4`; `high` → `gpt-6.2-sol`, `gpt-6.1-sol`,
`gpt-6-sol`, `gpt-5.6-terra`; `max` → `gpt-6.3-astra`, `gpt-6.2-astra`,
`gpt-6-astra`, `gpt-5.6-sol`, `gpt-5.5`.

Built against the Responses API (`client.responses.stream`, not Chat
Completions) via `_convert.py` (message/tool-shape conversion — Responses API
`input` is a flat item list, unlike Anthropic's nested content blocks) and
`_gpt.py` (streaming and reasoning-summary handling). Prompt caching is
automatic on OpenAI's side, so `cache_breakpoints` is accepted and ignored.
Per request the plugin sends `reasoning={"effort": <tier>, "summary":
"auto"}`, the session tier clamped to the model's catalog `thinking_tiers`
(`CloudCatalogView.request_tier`); a catalogued model with no tiers (a new id
the tables do not know yet) gets `{"summary": "auto"}` only. No hints are
needed, and `max_output_tokens` is not sent, so each model keeps its full
ceiling. Usage (D5): `input_tokens` is OpenAI's `input_tokens` minus
`input_tokens_details.cached_tokens` and `cache_write_tokens` (the three do
not overlap, per the prompt-caching guide), and both cache counts are
recorded, so a cached token is billed once at the cache rate. A stream that
stops at the output limit ends with `response.incomplete` (no
`response.completed`); the plugin finishes the turn from that event with
stop reason `max_tokens`.

**Meta** (`kodo/llms/meta/`, plugin class `MusePlugin`) — a fetched catalog.
`MetaCatalogSource.fetch` (`_catalog.py`) reads `GET https://api.meta.ai/v1/models`
with the account's key. Each model object carries only `id`, `object`,
`created` (`0` on every model) and `owned_by` (`"meta"` on every model), so
no API field separates chat models from the rest or marks one deprecated.
The **filter** is therefore an id rule: keep an id exactly when it matches
`^muse-(spark|wonder|ember)-\d+(\.\d+)*$` — a versioned Muse Wonder, Muse
Spark or Muse Ember id, the three lines Meta documents as its reasoning
models on the Responses API. It drops the `<id>-contributor` variants
(reached through `meta_contributor_tier`, below), `muse-image-*`,
`muse-voice-transcribe-*` and `sam-*`, and logs a warning naming any other
id it drops (a new line or suffixed variant stays hidden until the rule
learns it). Previews (Muse Wonder) are kept; Meta
has no aliases or dated snapshots, so every listed version is kept; the API
has no deprecation signal, so nothing is fetched as deprecated
(`_catalog_table.py`'s `DEPRECATED` set, empty today, would hide a model Meta
retires on paper). The list is not paginated today; an OpenAI-style
`has_more` + `after` cursor is followed if Meta adds one. On 2026-12-13 the
list held six drivable models, in Kōdo's display order (`DISPLAY_ORDER`,
flagship first, unknown ids last): `muse-spark-1.3`, `muse-wonder-1.0`,
`muse-ember-1.1`, `muse-spark-1.2`, `muse-spark-1.1`, `muse-ember-1.0`.

Everything else comes from `_catalog_table.py`, each row citing the Meta docs
page it came from (dev.meta.ai, as of 2026-12-13): display names (`muse-ember-1.0`
has none in Meta's docs and shows its id), descriptions, context windows
(1,048,576 on every model), max output (524,288 on Muse Ember; unknown on
Spark and Wonder), prices (`PRICES`, exact ids, contributor ids included;
Muse Ember 1.0 has a long-context tier above 200K prompt tokens, cached
tokens included; Muse Ember 1.1 is priced at the rates that apply after its
free period ends on 2026-12-15), per-model reasoning tiers and defaults,
Kōdo's recommendation blurbs, and the tier preferences (`TIER_PREFERENCES`:
low → `muse-ember-1.1`, medium/high → `muse-spark-1.3`, max →
`muse-wonder-1.0`, each followed by older fallbacks). The API reports none of
these facts, so no table value overrides an API value. A model the API lists
that the tables do not know still shows up, as its id, with "price unknown"
and no reasoning-effort control.

The Model API is drop-in compatible with the `openai` SDK, so `MusePlugin`
points `openai.AsyncOpenAI` at `https://api.meta.ai/v1` and streams the
Responses API (`store=False`, `reasoning.summary: "auto"`); its
`_convert.py`/`_retry.py` are near-identical copies of the OpenAI plugin's.
Every Muse reasoning model takes the same request body; per model, the
plugin reads from the catalog only `reasoning.effort` — the session tier
clamped to the model's `thinking_tiers` (`minimal`…`max` on Spark 1.3,
Wonder and Ember; `minimal`…`xhigh` on Spark 1.2/1.1; none on an unknown
model, which then reasons at its own default) — and the contributor hints
below. It sends no `max_output_tokens`. `Usage.input_tokens` is the Responses
API `input_tokens` minus `input_tokens_details.cached_tokens`, since Meta's
count includes the cached prefix (doc/CLOUD_CATALOG.md D5).

**Meta's "contributor" mode.** Meta discounts Muse Spark 1.3 and 1.2
(`PRICES`: $1.25/$4.25 per million input/output tokens in Standard mode vs.
$0.10/$0.20 in Contributor mode) in exchange for permission to train future
Meta models on the account's prompts/completions — real-world eligibility is
country-restricted (see the Cloud AI Settings webview's Meta tab, which shows
a warning and a pointer to Meta's own docs once enabled). It is **not** a
second catalog entry a user picks per effort tier — it is a single
account-wide `settings.json` boolean, `meta_contributor_tier` (default
`false`, doc/SETTINGS.md §2.2a), read by `kodo/runtime/_engine/_llm.py`'s
Meta vendor factory on every plugin resolution and passed into
`MusePlugin(api_key, catalog, contributor=...)`. Whether a model has a
contributor variant is an API fact: `fetch` records the listed
`<id>-contributor` as the model's `contributor_model_id` hint. When the
toggle is on, a call to such a model goes to that id — in the API request and
in the reported `Usage.model`, so pricing picks the discounted row — with
the effort clamped again to the `contributor_max_tier` hint where the
variant accepts fewer tiers (`muse-spark-1.3-contributor` has no `max`). A
model without a variant (Muse Wonder, Muse Ember, Muse Spark 1.1) is called
by its own id at standard rates, with one warning per process; a model absent
from the catalog gets `-contributor` appended, as before the catalog. The
toggle also swaps the tier preferences
(`MetaCatalogSource.tier_preferences_for`, `CONTRIBUTOR_TIER_PREFERENCES`):
every tier then defaults to Muse Spark 1.3, then 1.2, ahead of its usual
order, so a tier the user never picked runs the discounted variant instead
of Muse Wonder (max) or Muse Ember (low) at standard rates. An explicit pick
still runs as picked.

Google (`kodo/llms/google/`, plugin class `GeminiPlugin`). **The model list
is fetched from Google's own API** (doc/CLOUD_CATALOG.md):
`GoogleCatalogSource.fetch` (`google/_catalog.py`) pages through the native
`GET https://generativelanguage.googleapis.com/v1beta/models` (`pageSize=1000`,
then `pageToken` until no `nextPageToken`; key in the `x-goog-api-key` header).
The OpenAI-compatible list (`/v1beta/openai/models`) has the same ids but no
token limits, methods or thinking flag, so it is not used. A model is kept
exactly when its `supportedGenerationMethods` contain both `generateContent`
and `batchGenerateContent`, `thinking` is `true`, `inputTokenLimit` ≥
1,048,576, and its id does not end in `-latest`. The three API-field rules
drop every live, TTS, transcription, music, embedding, image, video,
robotics, agent and Gemma model without an id pattern. The `-latest` rule drops
the moving aliases (`gemini-flash-latest`, …), which Google repoints at a new
release after two weeks' notice, so their price and limits change under the
same id. Previews are kept. On 2026-12-13 the rule keeps 17 ids, 10 visible:
`gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-3.8-flash`,
`gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-pro-preview`,
`gemini-3.1-pro-preview-customtools`, `gemini-3-flash-preview` and
`gemini-2.5-flash-lite` (Google serves it only to accounts that used 2.5
before). Seven are hidden as deprecated: `gemini-4-argon`, `gemini-2.5-flash`,
`gemini-2.5-pro`, `gemini-3.1-flash-lite-preview`, `gemini-3.1-flash-lite`
(shutdown date 2027-05-07 on Google's deprecations page; D1 hides
shutdown-dated models even before the date) and `gemini-3.5-flash` /
`gemini-3.7-flash`, which the deprecations page lists as no longer available
in AI Studio, their endpoints rerouted to `gemini-3.6-flash` /
`gemini-3.8-flash`.

Rules 1 and 3 are proxies, not drivability properties: Kōdo never calls
`batchGenerateContent`, and 1,048,576 is simply the context size of every
chat model in the 2026-12-13 list. The API has no tool-use or output-modality
field, and without the two rules the generate-and-think models that remain are
image, omni, computer-use, Deep Research and robotics models. The price is that
`gemma-4-26b-a4b-it`, `gemma-4-31b-it` (262K, no batch; `gemma-4-31b-it`
accepted a streamed tool request live) and `gemini-robotics-er-2-preview`
(131K) are dropped, and a future chat model under 1M tokens or without batch
support would be dropped too. Re-check the kept set against the live list
whenever the snapshot is regenerated.

From the API: id, display name (`displayName`, so "Gemini 3.5 Flash Lite"
without Google's marketing hyphen), description, context window
(`inputTokenLimit`) and output limit (`outputTokenLimit`). The API has no
prices, no deprecation status, no thinking levels and no ranking, so those
come from Kōdo tables in `google/_catalog_table.py`, each citing the
aistudio.google.com page it came from (2026-12-13):

* `DEPRECATED_MODELS`: deprecated, rerouted, shut-down or shutdown-dated ids
  from Google's models and deprecations pages. They are flagged `deprecated`
  at fetch time and again by `enrich`, so a table update reaches an older
  cache. Pickers hide them; a stored pick still resolves.
* `REROUTED_MODELS`: deprecated id → the model Google now serves it with
  (`gemini-2.5-pro` → `gemini-3.8-flash`, `gemini-2.5-flash` →
  `gemini-3.5-flash-lite`, `gemini-3.5-flash` → `gemini-3.6-flash`,
  `gemini-3.7-flash` → `gemini-3.8-flash`). Such an id gets the replacement's
  price and thinking levels, since Google bills it "at Gemini 3.8 Flash rates"
  (etc.; the page names no rate for the 3.5/3.7 pair, so the replacement's is
  assumed). `gemini-4-argon` is not listed: until its 2026-12-15 reroute it is
  its own model with its own (Carbon-equal) row.
* `DISPLAY_ORDER`: picker order, flagship first (Carbon, Neon, Hydrogen, then
  previous-generation and preview models). Unlisted models follow in API order.
* `prices_on(day)`: Paid-tier Standard text prices by exact id, with
  `gemini-3.1-pro-preview`'s band above 200K prompt tokens ($4/$18/$0.40 vs
  $2/$12/$0.20) as a second `CloudPriceTier`. The table also holds the two
  dated changes Google announced: `gemini-3.6-flash`/`gemini-3.8-flash` go
  from $0.75/$3.75/$0.075 to $1.50/$7.50/$0.15 on 2027-01-01, and Gemini 4
  cache writes cost 1.25× input from 2027-01-12. `table_pricing` prices with
  today's date. A catalog read is memoised until the cache file or the process
  changes, so a new price applies after the next refresh or restart.
  `cache_write` is otherwise `0.0`, and per-hour cache storage is not modelled.
  Models with no row on the pricing page (and no reroute) are shown as "price
  unknown".
* `THINKING_TIERS`: each model's documented levels and its own default, from
  the thinking page. A rerouted id takes its replacement's row. A model the
  page does not list (`gemini-3.1-pro-preview-customtools`) gets no tiers, and
  the plugin sends it no `reasoning_effort`.
* `RECOMMENDATIONS`: Kōdo's blurbs.
* `TIER_PREFERENCES` (D2): `low` `gemini-3.5-flash-lite` → `gemini-3.6-flash`;
  `medium` `gemini-4-hydrogen` → `gemini-3.8-flash` → `gemini-3.6-flash`;
  `high` `gemini-4-neon` → `gemini-4-carbon` → `gemini-3.8-flash` →
  `gemini-3.6-flash`; `max` `gemini-4-carbon` → `gemini-4-neon` →
  `gemini-3.1-pro-preview` → `gemini-3.8-flash` → `gemini-3.6-flash`. On a
  free-tier key Google answers 429 for Carbon and Neon (their free quota is
  0), so the `high`/`max` defaults need a paid key.

`enrich` overrides no API value.

**Unlike every other cloud vendor here, Google is built against Chat
Completions** (`client.chat.completions.create`, not
`client.responses.stream`) via Gemini's OpenAI-compatible endpoint
(<https://aistudio.google.com/docs/openai>,
`https://generativelanguage.googleapis.com/v1beta/openai/`). The only other
Chat-Completions-shaped plugin in this codebase is the *local* `llamacpp`
one, so `kodo/llms/google/_convert.py`/`_gemini.py` are adapted from
`llamacpp/_llama.py`'s message/stream-parsing helpers rather than copied from
OpenAI's/Meta's Responses-API converters. They are stripped of every
local-only concern (no `<think>`-tag parsing, no malformed-tool-call salvage).
The request shape is read per model from the catalog view:

* The session's `google_thinking_level` is clamped to the model's
  `thinking_tiers` (`CloudCatalogView.request_tier`) and sent as the direct
  `reasoning_effort=` kwarg, which Google maps onto the model's thinking level.
* No `max_tokens` is sent, so Google applies its own default. That default is
  not the catalog's `max_output_tokens` everywhere: Gemini 4's default cap is
  65,536 tokens, and only non-streaming calls on `gemini-4-carbon`/`-argon`
  stop at 32,768, which is what the API reports as their `outputTokenLimit`.
  Kōdo streams, so capping `max_tokens` at `max_output_tokens` would halve
  Carbon's output.
* Google's catalog carries no `hints`.

Streamed reasoning text arrives on `delta.reasoning_content`.

Usage (doc/CLOUD_CATALOG.md D5):

* `Usage.input_tokens` is `prompt_tokens − prompt_tokens_details.cached_tokens
  − prompt_tokens_details.cache_write_tokens` (never below 0). Google's prompt
  count includes cached content (live: 9,701 prompt tokens with 6,123 cached),
  which is billed at the cache rate. `cache_write_tokens` (`null` so far)
  becomes `Usage.cache_write_tokens`, billed at the table's `cache_write` rate
  (Gemini 4: 1.25× input from 2027-01-12).
* `Usage.output_tokens` is `total_tokens − prompt_tokens`. The endpoint leaves
  thinking tokens out of `completion_tokens` (live: 87 + 8 + 21 thoughts =
  116 on `gemini-4-hydrogen`), and Google bills them as output.

Prompt caching is automatic on Gemini's side, so `cache_breakpoints` is
accepted and ignored. Since Google is reached through the `openai` Python SDK
pointed at a custom `base_url` (same pattern as Meta), `google/_retry.py`
wires the shared `_provider_retry` core with the identical `openai.*`
exception classes Meta's/OpenAI's `_retry.py` use.

**Gemini's `thought_signature` requirement for tool calls.** Gemini's
thinking models attach an opaque per-call `thought_signature` to a function
call (wire shape confirmed against real-world OpenAI-compat integrations:
`extra_content.google.thought_signature` on the tool-call object, both
incoming and outgoing — not part of the OpenAI Chat Completions spec, but the
`openai` SDK's response models allow arbitrary extra fields, so it survives
parsing and is reachable via plain attribute access). Gemini **rejects** any
later request that replays that tool call without the exact same signature
(`HTTP 400`, "Function call is missing a thought_signature"). This is
Gemini's analog of Anthropic's thinking-block signature
(`ThinkingSignature`), except scoped to the tool call itself rather than a
separate thinking block, so it is threaded through a new **optional**
`ToolCallEvent.thought_signature` field (`kodo/llms/_interface.py`, `None`
for every other plugin) rather than a new event type: `google/_gemini.py`
captures it off each tool-call delta's `extra_content` as the call streams
in; `runtime/_engine/_turns.py`'s `_tool_use_block` (mirrors `_thinking_block`
— both call sites that used to build a bare `tool_use` dict now go through
it) persists it onto the block as `"thought_signature"` when present, omitted
otherwise; `google/_convert.py`'s `_expand_assistant` reads it back off the
block and re-attaches it as `extra_content.google.thought_signature` on
replay. Every other vendor's converter only pulls `id`/`name`/`input` off a
`tool_use` block and never touches this key, so it round-trips through mixed
history harmlessly (there is no fix, and none is attempted here, for the
inverse case — a tool call made by a *different* vendor, with no signature at
all, replayed into a Gemini-thinking-model session after a vendor switch;
that would still 400, since no signature can be fabricated after the fact).

Today's Alibaba entry (`kodo/llms/alibaba/`, plugin class `QwenPlugin`) is
**fetched from Alibaba Cloud Model Studio's own API**
(`kodo/llms/alibaba/_catalog.py`, doc/CLOUD_CATALOG.md). A refresh calls
`https://dashscope-intl.aliyuncs.com` with the user's DashScope key as a
Bearer token: the OpenAI-compatible list the plugin's endpoint serves to that
key (`GET /compatible-mode/v1/models`, paged by its opaque `last_id` cursor
sent back as `after`), and Model Studio ListModels (`GET /api/v1/models`,
paged by `page_no` until `output.total` records are read;
<https://www.alibabacloud.com/help/en/model-studio/list-models>) once per
Singapore deployment scope, `service_site=international` and
`service_site=global`. A Singapore workspace runs in one of those two scopes,
and a model offered in both is priced differently in each (qwen4-max:
International 1.5/4.5, Global 1.413/4.24). ListModels without `service_site`
mixes them (the Global row where a model has one), so Kōdo uses one scope's
list whole: the Global list when every id the key's compatible-mode list
shares with the International list is also in the Global list, else the
International list. A key from an International workspace is served 93
International-only models, so it gets International prices throughout. A
ListModels record is kept when its
`provider` is `qwen`, `capabilities` has `TG`, `features` has
`function-calling`, `inference_metadata.response_modality` is exactly
`["Text"]`, and the compatible-mode list has its id. Third-party models Model
Studio hosts (DeepSeek, GLM, Kimi, …) are left out: they take other
`reasoning_effort` scales, and Kōdo drives DeepSeek and Kimi through their
own vendors. A kept record gets `deprecated: true`, so pickers hide it while
stored picks of it keep working and it stays priced, when its
`inference_offline_info` (the vendor's "estimated deprecation time") is
non-empty, or when its id has the form `<kept id>-<MMDD>`,
`<kept id>-<YYYY-MM-DD>` or `<kept id>-preview`: a snapshot or preview of a
listed alias, which a picker would otherwise show twice (no API field marks
snapshots, so this one rule reads the id; one whose alias is gone stays
visible). On 2026-12-13 that gives 13 visible
models (`qwen4-max`, `qwen3.7-plus`, `qwen3.8-flash`, `qwen3.8-max`,
`qwen3.8-2.4t-a95b`, `qwen4-35b-a3b`, `qwen3.8-27b`, `qwen3.7-max`,
`qwen3.7-flash`, `qwen3.6-plus`, `qwen3.6-flash`, `qwen3.6-35b-a3b`,
`qwen3.6-27b`) and 18 hidden ones: six Qwen3.5 models with a retirement
date and 12 dated snapshots or previews (e.g. `qwen3.8-max-0902`,
`qwen3.7-max-2026-06-08`, `qwen3.7-max-preview`). Kōdo's former
`qwen3.8-plus` no longer exists on Model Studio.

From the API come each model's name and description, its context window
(`model_info.reasoning_max_input_tokens`, since the plugin always enables
thinking) and output ceiling (`reasoning_max_output_tokens`), its creation
time (from the compatible-mode list) and its prices. ListModels returns
prices as strings per input-length range (`range_name` `Default`,
`Input<=256k`, `32k<Input<=256k`, `256k<Input<=1m`, …); each range becomes a
`CloudPriceTier` above its lower bound (`k` = 1,000 and `m` = 1,000,000: "In
billing ranges, K indicates 1,000 and M indicates 1,000,000",
<https://www.alibabacloud.com/help/en/model-studio/model-pricing>). Only flat `"Per 1M tokens"` entries count: `input_token`,
`output_token`, and `input_token_cache` (the implicit-cache hit) as
cache-read, falling back to the input price where a model lists no
implicit-cache price. Where a range also lists the `thinking_`-prefixed
entry of a kind (`thinking_output_token`, …; qwen-plus bills output 1.2 vs 4
thinking), that rate wins, since the plugin always sends `enable_thinking`.
`cache_write` is `0.0`, since Kōdo never creates
explicit caches. A price list Kōdo cannot read whole leaves the model
unpriced rather than half-priced.

`kodo/llms/alibaba/_catalog_table.py` holds only what the API lacks:
`DISPLAY_ORDER` (flagship first: the vendor models page's three-card lineup
qwen4-max, qwen3.7-plus, qwen3.8-flash, then by generation; ids missing from
it follow, newest first, and deprecated models come last), `RECOMMENDATIONS`,
the per-model `reasoning_effort` tiers and defaults (`MODEL_THINKING`, below),
`PRICES` for ids the API no longer lists (Kōdo's former `qwen3.8-max` and
`qwen3.8-flash`, which old session logs name, at their Singapore
International prices; the former `qwen3.8-plus` has no row, since no vendor
page or API lists it and its old row came from third-party aggregators, so
logs naming it cost 0), and `TIER_PREFERENCES`: `low` qwen3.8-flash → qwen3.7-flash →
qwen3.6-flash, `medium` and `high` qwen3.7-plus → qwen3.6-plus, `max`
qwen4-max → qwen3.8-max → qwen3.7-max. Every table cites the vendor page its
figures came from. No table value overrides an API value.

**Like Google (and unlike Anthropic/OpenAI/Meta), Alibaba is built against
Chat Completions** (`client.chat.completions.create`), via Model Studio's
OpenAI-compatible endpoint
(<https://www.alibabacloud.com/help/en/model-studio/compatibility-of-openai-with-dashscope>,
`https://dashscope-intl.aliyuncs.com/compatible-mode/v1`), so
`kodo/llms/alibaba/_convert.py`/`_qwen.py` are adapted from
`kodo/llms/google/_convert.py`/`_gemini.py`. The request shape per model comes
from the catalog: `extra_body.enable_thinking` is the catalog hint
`enable_thinking`, `True` when absent (no model carries the hint: every kept
model is a hybrid with thinking on by default, or the thinking-only
qwen3.8-2.4t-a95b), and `extra_body.reasoning_effort` is the session tier
clamped to the model's `thinking_tiers`, left out for a model without tiers.
`thinking_budget` is never sent (Qwen4 and Qwen3.8 reject it next to
`reasoning_effort`), and neither is `max_tokens`: the vendor's default is the
model's own output ceiling, and a `max_tokens` at or below the thinking
budget a tier maps to is rejected with HTTP 400. Streamed reasoning arrives on
`delta.reasoning_content`. Kōdo relies on the automatic implicit cache, so
`cache_breakpoints` is accepted and ignored. DashScope's `prompt_tokens`
already includes `prompt_tokens_details.cached_tokens`, so the plugin stores
the difference as `Usage.input_tokens` (doc/CLOUD_CATALOG.md D5). Since Alibaba
is reached through the `openai` Python SDK pointed at a custom `base_url`,
`alibaba/_retry.py` wires the shared `_provider_retry` core with the
`openai.*` exception classes the other OpenAI-SDK vendors use.

**Alibaba has no `thought_signature`-style tool-call replay requirement.**
Gemini's thinking models reject a replayed tool call missing its exact
per-call signature (HTTP 400, see above); no equivalent hard requirement was
found in Alibaba's docs for Qwen. Alibaba's docs do describe a
`preserve_thinking` request flag (on by default) that keeps a *DashScope-
managed* multi-turn exchange's own reasoning in context — not applicable
here, since kodo resends the full conversation history itself every turn
rather than using a DashScope-managed thread. `kodo/llms/alibaba/_convert.py`
therefore drops a persisted `thinking` block outright on replay, same as
OpenAI/Meta/Google all do for their own shapes, flagged in that module's
docstring as an assumption to revisit if a stricter requirement turns up
later.

DeepSeek (`kodo/llms/deepseek/`, plugin class `DeepSeekPlugin`) **lists its
models from DeepSeek's own API** (doc/CLOUD_CATALOG.md). The catalog source
(`kodo/llms/deepseek/_catalog.py`) calls `GET https://api.deepseek.com/models`
(<https://api-docs.deepseek.com/api/list-models>). The answer is one page: the
documented envelope is `{"object": "list", "data": [...]}` with no paging
fields, and a live `?limit=1` request still returned the whole list. An
answer that announces more pages (`has_more: true`) is rejected rather than
silently truncated.

*Filter.* An entry is kept when its `id` is a non-empty string and both its
`input_modalities` and its `output_modalities` contain `"text"` (a missing
list counts as text, since DeepSeek may omit a metadata field it has no value
for; its speech, OCR and search APIs are separate endpoints that never appear
in `/models`). Nothing is filtered by id: previews and experimental ids are
kept, and DeepSeek lists aliases (`deepseek-flash` is served by
DeepSeek-V4.1-Flash-1017), not dated snapshots. The API has no deprecation or
shutdown field; DeepSeek retires a model by dropping it from the list (a
retired id answers 404 on `GET /models/{id}`, while chat requests to the old
name are still routed to its successor). Should a listed id be one the change
log announces as retired (`RETIRED_MODELS`: `deepseek-v4-flash`,
`deepseek-v4-flash-vision-exp`, `deepseek-chat`, `deepseek-reasoner`), it is
marked deprecated: hidden from pickers, still resolvable.

*From the API:* the id, display name (`name`, e.g. `DeepSeek-V4.1-Flash`),
`context_window` (1,048,576, which DeepSeek counts as input plus output; kōdo
stores it as an input budget by setting aside the output DeepSeek generates
when no `max_tokens` is sent — 128K for a model that offers `max`, 64K for
any other thinking model, 8K without thinking (`DEFAULT_OUTPUT_TOKENS`, from
<https://api-docs.deepseek.com/api/create-chat-completion>) — so both models
get 917,504), `max_output_tokens` (393,216),
and the effort levels with their default (`effort.supported_levels` →
`thinking_tiers`, `effort.default_level` → `thinking_default`; both models
list `low`/`high`/`max`, default `high`). On 2026-12-13 the API lists
`deepseek-flash` and `deepseek-v4-pro`; neither is deprecated.

*From kōdo's table* (`kodo/llms/deepseek/_catalog_table.py`, every table
citing the vendor page it came from), only what the API lacks:

* **Prices** (`PRICES`, USD per million input / output / cache-hit tokens,
  from <https://api-docs.deepseek.com/quick_start/pricing>): `deepseek-v4-pro`
  $1.32 / $3.96 / $0.044, `deepseek-flash` $0.30 / $1.20 / $0.006, no
  cache-write charge. DeepSeek bills by time of day — off-peak is half the
  peak rate; peak is 01:00–04:00 and 06:00–10:00 UTC, Monday to Friday — which
  a catalog price cannot express, so kōdo prices every call at the **peak**
  rate and an estimate never undercounts. The retired `deepseek-v4-flash` and
  `deepseek-v4-flash-vision-exp` names, which DeepSeek still serves with
  V4.1 Flash "billed at the Flash price", keep the Flash row so old session
  logs stay priced; `deepseek-chat`/`deepseek-reasoner` were shut down on
  2026-07-24 and stay unpriced.
* **Display rank** (`DISPLAY_ORDER`): the API lists models alphabetically, so
  `deepseek-v4-pro` (the larger, dearer model) is placed first, then
  `deepseek-flash`; any other listed model follows in the API's order.
* **Blurbs** (`RECOMMENDATIONS`) and the **retired-id list** above.
* **Tier defaults** (`TIER_PREFERENCES`): `low`/`medium` run `deepseek-flash`
  (fallback `deepseek-v4-pro`), `high`/`max` run `deepseek-v4-pro` (fallback
  `deepseek-flash`).
* **Thinking vocabulary** (`THINKING_FAMILY`, `deepseek_reasoning_effort`):
  the ordered union of the listed models' effort levels, `low`/`high`/`max`,
  default `high` — the flagship's `effort.default_level` and DeepSeek's
  documented default. DeepSeek folds `minimal` into `low` and
  `medium`/`xhigh` into `high`, so those are never offered.

**DeepSeek is built against Chat Completions** (`client.chat.completions.create`)
on DeepSeek's OpenAI-compatible endpoint (`https://api.deepseek.com/v1`), so
`kodo/llms/deepseek/_convert.py`/`_deepseek.py` are adapted from
`kodo/llms/alibaba/_convert.py`/`_qwen.py`. The request shape is read from
the model's catalog entry: a model with effort levels gets
`extra_body={"thinking": {"type": "enabled"}}` plus the session tier, clamped
to its own levels (`CloudCatalogView.request_tier`), as a top-level
`reasoning_effort`; a catalogued model without levels gets neither field; a
model absent from the catalog gets the thinking shape with the tier
unclamped. `max_tokens` is not sent, so DeepSeek's documented defaults apply
(64K in thinking mode, 128K at `max`): the 384K ceiling would only let a turn
run far longer, and input plus output is capped by the context length.
Streamed reasoning arrives on `delta.reasoning_content`. Prompt caching is
automatic on DeepSeek's side, so `cache_breakpoints` is accepted and ignored.
**Usage** (doc/CLOUD_CATALOG.md D5): DeepSeek's `prompt_tokens` "equals
prompt_cache_hit_tokens + prompt_cache_miss_tokens", so `Usage.input_tokens`
is `prompt_tokens` minus the cache-hit count (`prompt_tokens_details.
cached_tokens`, else `prompt_cache_hit_tokens`; never below 0) and the hit
count is `cache_read_tokens` — cached tokens are billed once, at the cache
rate. Since DeepSeek is reached through the `openai` Python SDK pointed at a
custom `base_url`, `deepseek/_retry.py` wires the shared `_provider_retry`
core with the same `openai.*` exception classes as the other
OpenAI-SDK vendors.

**DeepSeek requires the reasoning back.** "For requests carrying the tools
parameter, the reasoning_content must be fully passed back to the API in all
subsequent requests — even for turns where the model did not perform a tool
call. If your code does not correctly pass back reasoning_content, the API
will return a 400 error" (<https://api-docs.deepseek.com/guides/thinking_mode>).
`kodo/llms/deepseek/_convert.py` therefore sends every replayed assistant
message with `reasoning_content`: the text of its persisted `thinking` blocks,
or `""` when it had none (without tools the field is ignored). Verified live
on 2026-12-13: a replayed tool-call turn without the field was rejected with
HTTP 400; with it (and `""` on a text-only turn) the request was accepted.

**Kimi** (`kodo/llms/kimi/`, plugin class `KimiPlugin`, catalog source
`KimiCatalogSource`) — Moonshot AI's models, reached through Moonshot's own
OpenAI-compatible endpoint `https://api.moonshot.ai/v1`
(`_catalog_table.BASE_URL`).

*The catalog is fetched.* `KimiCatalogSource.fetch` reads `GET /v1/models`
(doc/CLOUD_CATALOG.md §3). The endpoint returns every model in one page
today — it has no `has_more` and ignores `limit`/`after` — but the fetch
follows `has_more` with `after=<last id>` so paging cannot truncate it. The
filter is mechanical: a listed model is kept exactly when its
`modalities.output` contains `"text"` and `supports_reasoning` is `true`
(Kōdo always runs Kimi with thinking on). Kimi lists no previews, dated
snapshots or aliases, so no id pattern is involved. The API facts kept are
the id, `context_length` (else `limit.context`) as the context window — less
the 131,072-token completion Moonshot generates when no
`max_completion_tokens` is sent, for the models whose quickstart states that
default (`DEFAULT_OUTPUT_TOKENS`: `kimi-k3.1-pro`, `kimi-k3`), since prompt and
completion share that window and the stored figure is the input budget — and —
when `reasoning_efforts.support` is `true` — `reasoning_efforts.valid_efforts`
and `.default_effort` as the model's thinking tiers and default. `created`
is dropped: the endpoint stamps every model with the time of the call. On
2026-12-13 the list held five models, all passing the filter: `kimi-k3.1-pro`
and `kimi-k3` (tiers `low`/`high`/`max`, default `max`, 1,048,576-token
context) and `kimi-k2.7-code`, `kimi-k2.7-code-highspeed`, `kimi-k2.6` (no
effort tiers, 262,144-token context). `kimi-k3.1-pro-highspeed` is documented
and priced but was absent from that key's list; it appears when the list
returns it.

*Deprecation comes from a table.* The API has no deprecation field — a
deprecated model looks exactly like a current one until it disappears (a
retired id's `GET /v1/models/<id>` is a 404). `_catalog_table.DEPRECATED_MODELS`
copies the vendor's "Deprecated Models" table
(<https://platform.kimi.ai/docs/models>): the three K2 models ("No longer
available to newly registered users … Deprecation expected in late December
2026") and every already-retired id (`kimi-k2.5`, `moonshot-v1-*`,
`kimi-k2-*-preview`, `kimi-k2-thinking*`, `kimi-latest`,
`kimi-thinking-preview`). A listed model in it is returned with
`deprecated=True`, and `enrich` applies it to a cached model too, so a
retirement takes effect without a re-fetch. Pickers therefore show K3.1 Pro
and K3 (D1); a stored K2 pick keeps working.

*Kōdo tables hold only what the API lacks* (`_catalog_table.py`, each table
cited to the vendor page it came from, 2026-12-13): display names and
descriptions (`NAMES`, `DESCRIPTIONS`; `kimi-k2.7-code-highspeed` has no
documented name and keeps its id), Kōdo's blurbs (`RECOMMENDATIONS`), the
K3-series output ceiling of 1,048,576 (`MAX_OUTPUT_TOKENS`, from the
quickstarts; shown, never sent), display order (`DISPLAY_ORDER`, the price
list's order; unranked ids follow, deprecated ones last), and prices.
`enrich` fills only empty fields — no table value overrides an API value.

Prices (`PRICES`, <https://platform.kimi.ai/docs/pricing/chat>, USD per
million tokens, input / output / cache write / cache read): `kimi-k3.1-pro`
2.00 / 10.00 / 2.00 / 0.20; `kimi-k3.1-pro-highspeed` 4.00 / 20.00 / 4.00 /
0.20; `kimi-k3` 3.00 / 15.00 / 3.00 / 0.30; `kimi-k2.7-code` 0.95 / 4.00 / 0 /
0.19; `kimi-k2.7-code-highspeed` 1.90 / 8.00 / 0 / 0.38; `kimi-k2.6` 0.95 /
4.00 / 0 / 0.16. The cache-write price is the "5m writes" column — Kōdo sends
no `prompt_cache_options`, so every write gets the default 5-minute TTL; the
K2 models bill no writes. There are no long-context tiers. `table_pricing`
matches the **exact** id: Kimi's ids extend one another (`kimi-k3` →
`kimi-k3.1-pro` → `kimi-k3.1-pro-highspeed`), so a prefix rule would bill an
unknown successor at an older model's rate. The K2 rows also price those ids
in old session logs once they retire.

*Tier defaults* (`TIER_PREFERENCES`, D2): `kimi-k3.1-pro` first for every
tier — it is the most capable model and the cheapest current one — then
`kimi-k3` before `kimi-k3.1-pro-highspeed` on `low`/`medium` (cheaper) and the
other way round on `high`/`max` (more capable). The K2 models are not
listed: they are deprecated, and closed to keys registered after 2026-11-01.

*Request shape* comes from each model's catalog entry (doc/CLOUD_CATALOG.md
§7). A model with thinking tiers gets the session tier, clamped to them, as
the **top-level** `reasoning_effort` keyword on `chat.completions.create`
(<https://platform.kimi.ai/docs/api/models-overview>: "Configure its
reasoning effort with the top-level reasoning_effort request field"). A
model without tiers (the K2 models) takes no effort parameter; it gets
`extra_body={"thinking": {"type": "enabled"}}`. A model absent from the
catalog gets `reasoning_effort` with the tier unclamped. No
`max_completion_tokens` is sent (the documented default, 131072, applies),
nor temperature/top_p/n/penalties (fixed by the K3 series). Verified live on
2026-12-13 with 16-token streamed calls: `kimi-k3.1-pro` with
`reasoning_effort: "low"` and `kimi-k3` with `"high"` were accepted, as was
`kimi-k2.7-code` with the `thinking` switch.

*Usage* (D5): Chat Completions `usage.prompt_tokens` is the whole prompt;
`prompt_tokens_details.cached_tokens` and
`prompt_tokens_details.cache_write_tokens` are parts of it ("cache reads,
cache writes, and the uncached remainder are mutually exclusive and sum to
total input tokens" — <https://platform.kimi.ai/docs/guide/context-caching>).
`Usage.input_tokens` is the remainder (never below 0), `cache_write_tokens`
the written part. The live calls showed the K3 series reporting
`cache_write_tokens` (omitting `cached_tokens` when 0) and the K2 models
reporting `cached_tokens` both in the details and as a top-level
`usage.cached_tokens`, which the plugin reads when the details lack it.

Like Google/Alibaba/DeepSeek, Kimi is built against Chat Completions, so
`kimi/_convert.py`/`_kimi.py` are adapted from DeepSeek's; streamed
reasoning arrives on `delta.reasoning_content`, `cache_breakpoints` is
ignored (the context cache is automatic and prefix-based), and
`kimi/_retry.py` wires the shared `_provider_retry` core with the `openai.*`
exception classes.

*Reasoning replay.* `kodo/llms/kimi/_convert.py` replays a persisted
`thinking` block as the assistant message's `reasoning_content` (several
blocks joined with a blank line), as Moonshot requires for the K3 series,
which "always reasons with Preserved Thinking enabled"
(<https://platform.kimi.ai/docs/api/models-overview>): "Return the complete
assistant message unchanged in multi-turn conversations and tool calls"
(<https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart>). Verified
live on 2026-12-13: a replayed tool call carrying `reasoning_content` was
accepted by `kimi-k3.1-pro` and `kimi-k2.7-code`. A replay without it is
accepted too, so dropping it would fail silently, not with an error.

### 3a. OpenRouter — a fetched catalog, not a compiled-in tuple

Every vendor above has a cloud catalog of a small, hand-picked lineup
(doc/CLOUD_CATALOG.md). OpenRouter
(<https://openrouter.ai>) is an aggregator with 400+ models across many
upstream providers (466 listed, 320 drivable, as of 2026-12-13) and per-model pricing/context/
reasoning-support metadata that changes on OpenRouter's own schedule — a
hand-picked catalog isn't a fit, so OpenRouter is **absent** from the cloud
catalog vendors (`CATALOG_VENDORS`, doc/CLOUD_CATALOG.md); it still gets
`_RUNTIME_CATALOG_VENDOR_DISPLAY`/`_CLOUD_VENDOR_MODULE` entries in
`kodo/llms/_cloud_registry.py`, for display name + plugin dispatch.

**The catalog is fetched and cached, not compiled in.**
`kodo/llms/_openrouter_catalog.py` owns an unauthenticated `GET
https://openrouter.ai/api/v1/models` (no API key required to list models),
following `links.next` while the API pages (`_MAX_PAGES` hops at most; one
page held all 466 models on 2026-12-13; a chain that repeats a URL or
passes `_MAX_PAGES` fails the refresh, as does a listing with no drivable
model, so a truncated or emptied list never replaces the last-known-good
cache), and caches the parsed result
(`OpenRouterModelInfo`) to `~/.kodo/etc/openrouter-models.json` — same
directory `local-llm-registry.json` lives in, though this file has no
user-editable part; it's purely a fetched cache (`"schema": 2`, written
through a temp file + `os.replace`; a file from before schema 2 is still read,
its reasoning efforts unknown, until the next refresh rewrites it; any other
schema is ignored). Every fact comes from that API — Kōdo keeps **no table**
for OpenRouter models (doc/CLOUD_CATALOG.md D3):

| `OpenRouterModelInfo` field | API source (`data[]` of `/models`) |
|---|---|
| `id`, `name` | `id`, `name` |
| `context_length` | `context_length` (`0` = unknown). For a router it is the largest window of any model the router may pick, so `get_context_window` uses the smaller of it and its default (262144): `openrouter/auto` (2000000) gets 262144, `openrouter/free` (200000) gets 200000 |
| `router` | `architecture.tokenizer == "Router"` and no `alias_target` (`openrouter/auto`, `openrouter/free`, …). The `~vendor/*-latest` aliases also report tokenizer `"Router"`, but each resolves to its one `alias_target` and lists that model's window (`~anthropic/claude-opus-latest` 1000000), so they are not routers |
| `price_prompt`/`price_completion`/`price_cache_read`/`price_cache_write` | `pricing.prompt`/`completion`/`input_cache_read`/`input_cache_write` (USD per token, base rates; `pricing.overrides` are not kept — cost is billed from `usage.cost`) |
| `supports_reasoning` | `"reasoning"` in `supported_parameters` |
| `max_completion_tokens` | `top_provider.max_completion_tokens` (`0` = unknown) |
| `reasoning_efforts` | `reasoning.supported_efforts`, lowest first in OpenRouter's vocabulary `none, minimal, low, medium, high, xhigh, max`; `None` = every effort (`supported_efforts: null`, or no `reasoning` object on a reasoning model — the routers); `()` = no effort choice (no reasoning, or `supported_efforts` omitted: reasoning can only be switched on) |
| `reasoning_default`, `reasoning_mandatory` | `reasoning.default_effort`, `reasoning.mandatory` |
| `expiration_date` | `expiration_date` (`""` = not deprecated) |
| `alias_target` | `alias_target.slug` (`~vendor/*-latest` aliases) |

**Only drivable models are kept** (`is_drivable_openrouter_model`, API fields
only): the model is served on `/api/v1/chat/completions`, its
`supported_parameters` lists `"tools"`, `architecture.input_modalities`
contains `"text"`, and `architecture.output_modalities == ["text"]` — or it is
a router (`router` above; `openrouter/auto` reports `["text", "image"]`). An entry without an `endpoints` field is not rejected for it;
any other missing field rejects. On 2026-12-13 this kept 320 of 466: the 88
`:batch` ids (`endpoints == ["/api/v1/batches"]`), the tool-less models
(Perplexity Sonar, Llama Guard, apply/edit and translation models,
`openrouter/fusion`, …) and the image/audio generators drop out.
`openrouter/auto` passes on the router clause.

**Models with an `expiration_date` are hidden** (the doc/CLOUD_CATALOG.md D1
rule): `get_openrouter_catalog` and the wire leave them out,
`get_openrouter_catalog(include_deprecated=True)` and `get_openrouter_model`
still return them, so a stored pick keeps running until OpenRouter removes it
(a retired model disappears from `/models` entirely). Seven drivable models
were dated on 2026-12-13 (`z-ai/glm-4.5`, `z-ai/glm-4.5v`, `z-ai/glm-4.7`,
`mistralai/codestral-2508`, `inclusionai/ling-3.0-flash-vl`,
`inclusionai/lingsante-3.1-air-vl`, `openai/gpt-4o-2024-05-13`).

The listing is the **public** one: it includes models a given key may not be
allowed to use (on 2026-12-13, 8 drivable ids such as
`anthropic/claude-mythos-5` were missing from the authenticated
`/api/v1/models/user` list). The server holds no OpenRouter key to fetch the
per-account list with (the refresh loop runs without one, and
`openrouter.models.refresh` carries none), so such a pick fails at request
time with OpenRouter's own error. `kodo/server/_app.py`'s `_start_background`
kicks off `run_openrouter_catalog_refresh_loop` at server startup (fetch
immediately, then re-fetch every 12 hours for as long as the process runs —
not just on-connect, since a kodo-server process can stay up for days with
clients reconnecting to an already-open control channel rather than sending
a fresh `hello`). The full cached catalog is shipped in `hello.ack`'s
`openrouter_catalog` field, the same delivery pattern `cloud_registry`/
`local_registry`/`sampling_specs` already use — kodo-vsix's OpenRouter tab
filters it client-side for its searchable model picker rather than making a
server round trip per keystroke (WS_PROTOCOL.md §4.1). A user can also
force an immediate re-fetch via `openrouter.models.refresh`
(WS_PROTOCOL.md §7.6h), for a "Refresh model list" button.

**Two modes, one settings key each.** `models.cloud.openrouter.<effort>`
(`kodo/server/_config.py`) holds a real OpenRouter model id per tier, same
shape as every other vendor — defaulting all four tiers to the special
router pseudo-model `"openrouter/auto"` out of the box. A second, separate
boolean, `openrouter_auto_mode` (default `False`, doc/SETTINGS.md §2.2b),
is the account-wide "Auto mode" toggle the Cloud AI Settings tab's checkbox
drives: when `True`, `kodo/runtime/_llm_selection.py`'s `resolve_model_key`
returns `"openrouter/auto"` unconditionally for every tier, **without**
overwriting `models.cloud.openrouter` — so switching Auto back off restores
whatever the user had picked per-tier in Manual mode. This mirrors
`meta_contributor_tier`'s "plain settings write + `config.reload`, no
dedicated WS command" pattern, since there's no server-side validation to
run beyond a boolean.

**Reasoning effort rides the session's `thinking_level` — the mechanism
OpenRouter introduced to the cloud side, now shared by every vendor (§4.5a).**
Every other vendor here originally hardcoded one fixed reasoning setting per
known model, since each has only a handful of models — that never worked for
OpenRouter, where the model behind any given tier is arbitrary (and, in Auto
mode or the Manual-mode default, is the *same* `"openrouter/auto"` id for all
four tiers, so a model-keyed table couldn't even distinguish which tier is
calling). Rather than invent a second, parallel "how hard to think" concept,
OpenRouter reused the mechanism `LlamaPlugin` (local) already had:
session-level `thinking_level`, adjusted independently of which tier picked
the model, surfaced through the exact same `thinking_families`-keyed machinery
(§4.5) via a synthetic `base_llm` identity — the vendor key `"openrouter"`,
not a real local registry entry. That shape generalised cleanly, and is now
how *all eight* cloud vendors expose reasoning depth: `_current_base_llm()`
returns the active vendor key whenever `mode == "cloud"` (and that vendor has
a family), `_thinking_kwargs` sends the tier for local and every
family-carrying cloud vendor alike, and the per-vendor tier tables live in
`kodo/llms/_cloud_thinking.py`, consulted alongside `local_thinking_tiers`/
`local_thinking_default_tier` (which stay local-only and untouched) by two
thin wrapper functions, `_thinking_tiers_for`/`_thinking_default_for`. The
session tiers (`low`/`medium`/`high`/`max`) are members of OpenRouter's own
unified `reasoning.effort` vocabulary
(<https://openrouter.ai/docs/guides/best-practices/reasoning-tokens>: `none,
minimal, low, medium, high, xhigh, max`), and `OpenRouterPlugin` fits the tier
to each request's model from the cached catalog (`__reasoning`):

| Target model | `reasoning` request field |
|---|---|
| absent from the catalog, or `reasoning_efforts is None` (routers, `supported_efforts: null`) | `{"effort": <session tier>}`, unclamped |
| `supports_reasoning` false | omitted |
| lists efforts | `{"effort": e}` — the tier if listed, else the highest listed effort below it, else the lowest above it (`clamp_thinking_tier` over OpenRouter's whole vocabulary, `"none"` excluded), so a `max` session sends `xhigh` to a model whose top effort is `xhigh` |
| reasoning, but no effort choice | `{"enabled": true}`; omitted when `reasoning_mandatory` |
| session tier `None` or not one of the four | omitted (the model's own default) |

`"none"` is never sent, so a mandatory-reasoning model is never asked to turn
reasoning off. Verified live 2026-12-13: `{"effort": "xhigh"}` on
`qwen/qwen4-35b-a3b`, `{"enabled": true}` on `google/gemma-4-26b-a4b-it`
(`default_enabled: false`; it then reasoned) and `{"effort": "max"}` on
`openrouter/auto` were accepted. `OpenRouterPlugin.stream_query`
takes `thinking_level` as its parameter name, matching `LlamaPlugin`'s
exactly — as every cloud plugin now does — so `LoggingLLMPlugin`'s existing
conditional-forwarding (built for `LlamaPlugin`) needed no changes at all. Reasoning text streams back on
`delta.reasoning_details` (a list of typed objects; only
`type == "reasoning.text"` entries carry text), not the flat
`delta.reasoning_content` string Kimi/DeepSeek/Alibaba/Gemini use — a flat
`delta.reasoning` string is also checked as a defensive fallback.

Client-side this surfaces as the Thinking group of kodo-vsix's session menu
(`ModeControls.tsx` — the popup opened by the composer's left-hand **Session**
button), offering Low / Medium / High / Max as a single-choice list, enabled
whenever OpenRouter is the active cloud vendor — **not** gated on the selected
model's `supports_reasoning` catalog flag. The tier is a session-level setting
that is deliberately independent of which model an effort tier resolves to (and
under Auto mode the routed model isn't known until the request is made), so the
control is vendor-scoped; models that don't support reasoning are sent no
reasoning field and models with a narrower effort list get the nearest one
(table above), which the group's note says outright (one line under the Thinking
heading, rather than repeated on every tier as it was when each tier was a
tooltip).

**Cost is read off the response, not computed from a table.** A
hand-maintained per-token pricing table (every catalog vendor's `PRICES`)
doesn't scale to 400+ models, and can't price `"openrouter/auto"` at all —
its own catalog entry reports `-1` for `price_prompt`/`price_completion`,
since its real per-token rate depends on whichever model it routes a given
request to. OpenRouter's own Chat Completions response reports the exact
USD cost per call in the final chunk's `usage.cost` field
(<https://openrouter.ai/docs/use-cases/usage-accounting> — "credits" are
USD 1:1, no request flag needed, always included), so
`OpenRouterPlugin` reads it directly into a new `Usage.provider_reported_cost`
field (`kodo/llms/_interface.py`) instead. `Usage.usd_cost` returns it
verbatim when set, only falling through to `_pricing.py`'s per-token-table
dispatch otherwise — every other vendor leaves the field `None` and is
unaffected. `OpenRouterPlugin` also reads the *actual served model* off
each chunk's own `model` field (present on every OpenAI-compatible
response) into `Usage.model`, so `"openrouter/auto"` calls are priced and
logged against whichever real upstream model actually answered, not the
router pseudo-id. `Usage.input_tokens` is the uncached part of the prompt
(doc/CLOUD_CATALOG.md D5): `prompt_tokens` minus
`prompt_tokens_details.cached_tokens` and `.cache_write_tokens`, which
OpenRouter counts inside it (prompt-caching guide: "`cache_write_tokens`
counts prompt tokens written to the cache"); `cache_write_tokens` is recorded
too. The cost is unaffected — it is `usage.cost` either way. OpenRouter's own
model ids (`"<upstream provider>/<model>"`,
e.g. `"anthropic/claude-sonnet-5"`) also don't share one common prefix, so
OpenRouter has no `MODEL_PREFIX` — the prefix-based fallback `_pricing.py`
uses for model ids in no catalog never applies to OpenRouter, since every
OpenRouter `Usage` always carries `provider_reported_cost`.

Since OpenRouter is reached through the `openai` Python SDK pointed at a
custom `base_url` (`https://openrouter.ai/api/v1`, same pattern as
Meta/Google/Alibaba/DeepSeek/Kimi), `openrouter/_retry.py` wires the shared
`_provider_retry` core with the identical `openai.*` exception classes the
other six vendors' `_retry.py` use, and `openrouter/_convert.py` is adapted
from Kimi's (Chat-Completions-shaped; no cache-breakpoint logic, since
OpenRouter's upstream providers handle prompt caching on their own terms
with no single marker mechanism kodo could target across the whole
catalog).

### 3b. AWS Bedrock — the second aggregator, on your own AWS account

Bedrock (<https://aws.amazon.com/bedrock/>) is the second vendor built to
§3a's shape rather than §3's: **absent from the cloud catalog vendors**
(`CATALOG_VENDORS`; display name + plugin-module entries only), catalog fetched at runtime, model chosen from a
searchable picker, thinking tier session-level rather than per-model, and
prompt-cache breakpoints ignored. Where OpenRouter aggregates many providers
behind one vendor's API key and bills you itself, Bedrock serves them from
**your own AWS account** and bills through AWS. That difference is the source
of every way this vendor deviates from OpenRouter, and each deviation below is
forced by AWS, not chosen.

**Credentials are a short-term bearer token, minted from an AWS profile.**
Kōdo never stores AWS credentials. It generates a `bedrock-api-key-…` bearer
token with AWS's `aws-bedrock-token-generator` from whichever credentials
botocore's default chain resolves, and the token is all that leaves that step.
It replaced a long-term IAM key pair that kodo-vsix used to pack into one JSON
object, and because the token is a single opaque string, the
`api_key.request` pull protocol (WS_PROTOCOL.md §6.3) and the key broker carry
it unchanged. `kodo/llms/bedrock/_credentials.py` still rejects that old JSON
shape by name, so a `BEDROCK_API_KEY` left over in a headless environment says
what is wrong instead of failing as a bare 403.

The pieces, in the order a token moves through them:

* **Choosing credentials.** `bedrock_profile` (doc/SETTINGS.md §2.2c) names an
  AWS profile; empty means no profile, so `AWS_PROFILE` stays unset and the
  default chain applies, which is what an instance role or environment
  credentials need. The Bedrock tab's dropdown offers *Default credential
  chain*, botocore's `available_profiles` (`bedrock.profiles.list`,
  WS_PROTOCOL.md §7.6n), and *Custom*, which enables an edit box for a name.
* **Checking the AWS setup.** Above that dropdown the tab says whether the
  machine the server runs on has the AWS CLI and any AWS profile, and offers a
  fix for each. Kōdo never runs the CLI (botocore does all its AWS calls), but
  the CLI is how a user signs in (`aws sso login`) and writes profiles
  (`aws configure`). Neither check blocks anything, since the default chain
  also works from environment variables or an instance role. Both are
  kodo-vsix's, with no protocol of their own. The CLI is looked for in the
  extension host, which is the server's machine and environment (Remote-SSH
  included): PATH with `shutil.which` semantics, then where AWS's installers
  write, because a PATH fixed at VS Code's start misses a CLI installed since.
  "No profiles" is an empty `bedrock.profiles.list` reply, counted only once
  the reply has arrived. **Install AWS CLI** opens a terminal running AWS's
  own installer for the OS, so the user answers its administrator prompt:
  the universal `.pkg` with `installer` on macOS, the x86_64 or aarch64 zip
  with `aws/install --update` on Linux, the MSI through `msiexec /passive` on
  Windows. AWS's install guide opens in the browser where there is no
  installer. With the CLI there and no profile, **Set up with SSO** and
  **Set up with an access key** run `aws configure sso` and `aws configure`
  in a terminal. Closing either terminal, opening the tab and **Check again**
  all re-check (`aws-cli.ts`, `extension/aws-setup.ts`).
* **Minting.** `bedrock.token.generate` `{profile, region}` makes the server
  spawn `python -m kodo.llms.bedrock._token_child` with `AWS_PROFILE` and
  `AWS_REGION` in that child's environment. A child, because the generator
  reads its choice from the environment and the server is one process shared
  by every session: changing its own `os.environ` would race them. It also
  keeps a slow `credential_process` or SSO refresh off the event loop, and
  makes it killable (60 s limit).
* **Keeping.** The server forgets the token. kodo-vsix stores it in SecretStorage
  under `kodo.bedrock.token` as `{token, issuedAt, expiresAt, profile, region}`
  (`extension/bedrock-token.ts`).
* **Refreshing.** A per-window timer replaces the token at **75% of its
  lifetime**, and `api_key.request` checks the same rule, in case a laptop slept
  through the timer. The rule is `bedrock-token-policy.ts`. Replacing an aging
  token that fails falls back on that token, since it still works; the Bedrock
  tab shows the failure, one warning appears per streak of AWS failures, and the
  timer retries every minute until the token expires.
* **Using.** `BedrockPlugin` asks for the current token before **every LLM
  call**. A plugin is resolved once per turn and one turn is many calls, so the
  token it was built with can expire underneath it. The client is rebuilt only
  when the token actually changed.

Five invariants the code depends on, each found the hard way:

1. **A token is good only for its own profile and region.** AWS accepts a
   short-term key only in the region that generated it, so a stored token whose
   `profile` or `region` differs from the settings is treated as absent, never
   as a fallback. Changing either mints a new token and re-fetches the catalog.
2. **Lifetime is measured, not assumed.** A token lasts for the shorter of the
   requested hour and the AWS session behind it, so `_token_child.py` reports
   `expires_at` from the credentials' `_expiry_time`. botocore has no public
   accessor, so it is read defensively. A profile with 20 minutes of session
   left refreshes at 15 minutes, not 45.
3. **`AWS_PROFILE` alone does not select a profile.** botocore's `EnvProvider`
   runs first, and only a session-level profile disables it, so
   `AWS_ACCESS_KEY_ID` in the environment silently beats `AWS_PROFILE`; and
   `AWS_DEFAULT_PROFILE` outranks `AWS_PROFILE`. `_token_mint.py` strips those
   variables from the child's environment when a profile is chosen, and leaves
   them alone for the default chain.
4. **Clients authenticate per client, not per process.** AWS's documented
   `AWS_BEARER_TOKEN_BEDROCK` is process-wide, which can't work in a shared
   server. `kodo/llms/bedrock/_client.py` registers a token provider on a
   private botocore session instead. It also sets throwaway credentials so
   `create_client` doesn't walk the credential chain (a metadata-service probe on
   every rebuild), and blanks the profile variable so a stale `AWS_PROFILE`
   inherited from VS Code can't fail client creation with `ProfileNotFound`.
5. **`aws login` needs `botocore[crt]`.** `aws login` writes a `login_session`
   profile, and botocore's provider for it imports `awscrt`, refusing with
   "Missing Dependency" without it; hence the `[crt]` extra in
   `pyproject.toml`. Its STS credentials last about 15 minutes, so with
   invariant 2 a token minted from them lives minutes, not an hour, and the
   75% rule mints that often. The helper imports the generator and botocore
   under its own error handling, so a missing package comes back as `{error}`
   naming it, and `_token_mint.py` logs every failure with the helper's last
   stderr line (never stdout, which carries the token).

Nothing mints unattended for a window that isn't using Bedrock
(`isBedrockInUse`): the catalog auto-fetch runs on every `hello.ack`, and a user
of another vendor must not end up talking to AWS. Upgrading deletes any stored
Bedrock IAM keys from SecretStorage silently at activation
(`cloudCredentials.forgetAllKeys`); the AWS keys themselves stay active in IAM
until the user revokes them there.

The **region is deliberately not stored as a secret**. It is not one, and
`_resolve_plugin` already passes the whole settings dict to each vendor's plugin
factory, so `bedrock_region` (doc/SETTINGS.md §2.2c, default `us-east-1`) is a
plain setting with a plain dropdown, read fresh on every dispatch exactly like
`meta_contributor_tier`. The minimum IAM policy is
`bedrock:CallWithBearerToken` and `bedrock:InvokeModelWithResponseStream`, plus
`bedrock:ListFoundationModels` and `bedrock:ListInferenceProfiles` for the
catalog.

**The catalog fetch needs credentials, so there is no background loop.**
OpenRouter's `/models` endpoint is unauthenticated, which is what lets the
server refresh it on a 12-hour TTL loop from startup. `ListFoundationModels`
is an authenticated AWS call, and the server holds no credentials of its own —
they are pulled per LLM dispatch over a *session's* response channel, which a
control-connection handler doesn't have. A server-side loop would therefore
either fire a credential prompt at the user unprompted or silently do nothing.
So the Bedrock refresh is **client-driven and carries its credentials with
it**: `bedrock.models.refresh` `{api_key, region}` (WS_PROTOCOL.md §7.6i),
sent by kodo-vsix from the tab's "Refresh model list" button, after a profile
or region change, and unattended on every `hello.ack` when the catalog is empty
(`maybeRefreshBedrockCatalog`). That last path does nothing unless the window is
using Bedrock, so nobody else is ever nagged or sent to AWS.

**The cache is region-scoped, and that is the invalidation mechanism.**
`kodo/llms/_bedrock_catalog.py` caches to `~/.kodo/etc/bedrock-models.json`
alongside the OpenRouter cache, recording the region it fetched for;
`get_bedrock_catalog(kodo_dir, region)` returns `[]` for any other region. So
changing `bedrock_region` makes `hello.ack`'s `bedrock_catalog` field read
empty, which is already the client's cue to refresh — no separate
invalidation message exists or is needed. The price cache
(`~/.kodo/etc/bedrock-prices.json`) is region-scoped the same way.
(`get_bedrock_model` is deliberately region-*agnostic*: its callers,
`get_context_window` and `compute_cost`, are handed a model id deep inside the
compaction and cost paths with no region in scope; it prices with the cached
catalog's region.)

**Two calls, merged — inference profiles are first-class entries.** Many
Bedrock models cannot be invoked on demand by their bare model id at all;
they return a `ValidationException` telling the caller to use an inference
profile instead. So `ListInferenceProfiles` (`SYSTEM_DEFINED`, paginated) is
fetched alongside `ListFoundationModels` (`byOutputModality=TEXT`,
`byInferenceType=ON_DEMAND`) and its cross-region profile ids (`us.`, `eu.`,
`apac.`, …) are offered as catalog entries in their own right, sorted first
and labelled as profiles in the picker. Each profile inherits the display
metadata of the foundation model behind it. Models are additionally filtered
to `responseStreamingSupported` (kōdo only ever streams), TEXT input, and an
`ACTIVE` lifecycle. A profile-listing failure is caught and degraded to
models-only, since `ListInferenceProfiles` is a separate IAM action a narrow
policy may not grant.

**Kōdo's Bedrock table fills every gap the listing APIs leave.** Neither
`ListFoundationModels` nor `GetFoundationModel` reports a context window,
output ceiling, tool support, prompt-cache limits, reasoning control or price
(user decisions of 2026-12-14/15). The table has three parts, all in
`kodo/llms/bedrock/`:

* **`model_table.json`** — generated, never hand-edited, by
  `python -m kodo.llms.bedrock._generate_table` from AWS's own pages: each
  text-output model's card (`…/userguide/model-card-<slug>.md`, named in the
  row's `source`) for context window, max output, tool use, model id, geo and
  global profile ids with their source regions, regional availability and
  the long-context price threshold; `models-api-compatibility.md` for which
  models Converse drives; `prompt-caching.md` (else the card's own table) for
  each model's explicit-cache limits. A window AWS calls "shared between
  input and output" becomes window minus output ceiling. The generator
  reports Price List names it could not pair with a card.
* **`_catalog_table.py`** — hand-written, cited: `REASONING` (how each model's
  reasoning is set *through Converse*, only where AWS names the Converse
  field), `PRICE_LIST_NAMES` (Price List display names the generator cannot
  pair by itself), `TIER_PREFERENCES`.
* **Prices** — per region, from AWS's public Price List bulk files
  (`https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<offer>/current/<region>/index.json`,
  offers `AmazonBedrockFoundationModels` and `AmazonBedrock`). They need **no
  credentials** (only the Price List *query* API is SigV4-signed — an earlier
  version of this section wrongly said prices were out of reach), so every
  `bedrock.models.refresh` downloads the region's two files (~1–1.5 MB each)
  and caches the parsed prices; `price_snapshot.json`, generated with the
  model table, is the fallback before the first fetch and whenever a fetch
  fails. `kodo/llms/bedrock/_price_list.py` keeps the standard on-demand
  input, output, cache-read and 5-minute cache-write rates (30-minute where
  that is the only write rate), global (`global.` profiles) and regional
  (in-region and geographic profiles — 10% higher for Claude) separately, with
  a long-context tier where the card gives a threshold (Claude Haiku 5.5 above
  100,000 prompt tokens, OpenAI GPT-5.x/6.x above 272,000).

The listing cache keeps API facts only; `get_bedrock_catalog` and
`get_bedrock_model` merge the table in on every read (the cloud catalog
store's rule), so a table update takes effect on upgrade without a re-fetch.
`_pricing.compute_cost` prices a Bedrock id from `get_bedrock_model` *before*
the catalog vendors' prefix rules, since `qwen.qwen3-…` starts with Alibaba's
`qwen`. A model no card describes keeps `0` (the context default) and no price.

**Models Kōdo cannot drive are hidden.** A listed model whose card says
Converse does not drive it on `bedrock-runtime`, or that documents client
tool calling as unsupported (Llama 3.2 1B/3B, Mistral 7B, Mixtral 8x7B), is
left out of `bedrock_catalog` but still resolves by id. A card that says
nothing about tool use keeps the model visible (user decision: hide only what
AWS documents).

**botocore is synchronous, so the stream runs on a worker thread.** Every other
plugin here uses a natively async SDK; botocore has no async client (and
`aioboto3` has no Converse support at all), while botocore is already a declared
kodo dependency — so adding a second AWS SDK to avoid a thread would be the
worse trade. `kodo/llms/bedrock/_stream.py` runs the blocking
`converse_stream` call and its `EventStream` iteration on a
`run_in_executor` thread that feeds an `asyncio.Queue`. Cancellation
(`LLMPlugin.cancel`'s one-second contract) is handled at both ends: the
consumer races each `queue.get()` against the cancel event so the *caller*
stops immediately, and teardown closes the underlying `EventStream`, which is
what unblocks the worker's socket read so the thread actually exits. The
`contextlib.aclosing` around that generator in `_bedrock.py` is load-bearing
for the second half — without it the close would wait on garbage collection.

**Retry classification is hand-written, because botocore has no exception
classes to hand over.** `ProviderErrors` (§3's shared `_provider_retry` core)
classifies by exception *class*, but botocore raises one `ClientError` for
every service error with the discriminator in `response["Error"]["Code"]`, and
its per-service subclasses are generated at runtime off the service model, so
they aren't importable at module scope at all.
`kodo/llms/bedrock/_retry.py` therefore classifies by code itself and
re-raises into a small statically importable hierarchy the shared core can
then treat exactly like any SDK's. Codes in neither table fall back to the
HTTP status — 5xx retried, 4xx not — which is the safe direction, since an
unrecognised 4xx on Bedrock is a configuration problem (a model id needing an
inference profile, a missing model-access grant) that four identical retries
would only delay. `ValidationException` is classified unrecoverable for the
same reason. The botocore client is built with
`Config(retries={"max_attempts": 1, "mode": "standard"})` — standard mode
counts *total* attempts, so `1`, not `0`, is this SDK's spelling of the
`max_retries=0` invariant §3 requires of every vendor — plus a 900-second read
timeout, since botocore's 60-second default applies per socket read on the
event stream and would abort a deep-thinking turn mid-flight.

**Thinking dispatches per model, from the table.** `additionalModelRequestFields`
is passthrough: Bedrock validates it against the target model and returns a
`ValidationException` for a field the model doesn't define. So
`kodo/llms/bedrock/_reasoning.py` sends a reasoning field only for a model with
a `REASONING` row, clamped to the tiers that row lists (the catalog's one
clamping rule):

| Mechanism | Models | Converse fields |
|---|---|---|
| `adaptive` | Claude 4.6 and later | `thinking: {"type": "adaptive"}`, `output_config: {"effort": tier}`; `maxTokens` 64,000 at `xhigh`/`max` (capped at the card's max output) |
| `budget` | Claude 4.5 and earlier | `thinking: {"type": "enabled", "budget_tokens": N}` with the direct Anthropic plugin's per-tier budgets and `maxTokens` = budget + 4,096 (floor 8,192) |
| `nova_reasoning_config` | Nova 2 Lite | `reasoningConfig: {"type": "enabled", "maxReasoningEffort": tier}`; never `maxTokens` (AWS: unset at `high`) |
| `reasoning_effort` | GLM 5.3, 5.4 | `reasoning_effort: tier` |

Everything else gets nothing: models AWS describes a control for only on the
Responses or Chat Completions APIs (OpenAI GPT-5.x/6.x and gpt-oss, xAI Grok,
NVIDIA Nemotron; Kimi K3, where "Converse accepts `reasoning_effort` … but
doesn't validate it"), and models with no documented control at all. The
top-level `outputConfig.effort` stays unused: the Converse API reference
defines it, but no card or guide page says which models honour it. The
client's tier tooltips still say the control does nothing on those models.

**Signed reasoning is replayed to Claude.** AWS: "You must include the
signature and all previous messages in subsequent Converse requests." The
plugin emits `ThinkingSignature` from a `reasoningContent.signature` delta,
the engine stores it with the thinking block, and `_convert.py` sends a signed
block back as `reasoningContent.reasoningText` — only to a model whose row
sets `replays_signed_reasoning` (the Claude rows). Unsigned blocks, and every
block sent to another model, are dropped (AWS tells Kimi K3 callers to remove
them).

**Prompt caching follows each model's cache row.** A model with explicit-cache
limits gets `{"cachePoint": {"type": "default"}}` (5-minute TTL) in the fields
its row accepts, in AWS's processing order: after the tool list, after the
system prompt, and after the engine's message breakpoints (the last two
user-role messages), at most the row's checkpoint limit — the latest message
breakpoints win when it cuts. A model without a row (including those where
AWS says "Converse doesn't support explicit caching for this model") gets
none.

**Tier defaults come from a preference list per tier, resolved per region.**
A fresh `settings.json` holds no Bedrock tier ids (it used to pin
`us.anthropic.claude-sonnet-4-6` on all four, which existing installs keep as
stored picks). `get_bedrock_tier_default(kodo_dir, region, tier)` takes the
first base model of `TIER_PREFERENCES[tier]` (Haiku for low, Sonnet for
medium, Opus for high, Fable for max, newest first) that the region can call,
through its best id there: the `global.` profile, else a geographic profile,
else the bare id. With a fetched catalog for the region "can call" means the
catalog lists the id; before the first fetch it means the card's regional
availability table says so. No preferred model → the catalog's first model.
`resolve_bedrock_tier_model` (`kodo/runtime/_llm_selection.py`) applies
CLOUD_CATALOG.md's D2 to the region's catalog: a stored pick runs when the
region's catalog lists it (hidden models included) or nothing has been
fetched yet, else the tier default with a once-per-process warning — so a
`us.` profile does not follow the user to an EU region. A tier no longer
borrows another tier's pick. The "one model for all" pick follows the same
rule. `hello.ack` (`bedrock_tier_defaults`), `config.reload.ack` and
`bedrock.models.refresh.ack` (`tier_defaults`) carry the region's defaults.
There is no Auto-mode toggle for this vendor.


**All nine cloud plugins share one retry/backoff core**, `kodo/llms/
_provider_retry.py` — the `anthropic` and `openai` Python SDKs are both
Stainless-generated with matching exception shapes
(`AuthenticationError`/`RateLimitError`/`InternalServerError`/etc., all
deriving from an `APIStatusError`-like base), so each vendor's own
`_retry.py` is now a ~35-line shim supplying a `ProviderErrors` bundle (its
SDK's exception classes) to the shared `with_retry`/`with_retry_iter`.
`UnrecoverableError`/`RetryExhaustedError` live in `_provider_retry.py` as
their single canonical definition (also re-exported from `kodo.llms` and
from each vendor package) — `runtime/_engine/_worker.py`'s generic
`except UnrecoverableError` catch imports from the provider-neutral
`kodo.llms`, not one specific vendor package. Every vendor's SDK client is
constructed with **`max_retries=0`** (botocore spells it
`Config(retries={"max_attempts": 1, "mode": "standard"})` — see §3b) — the
SDK's own built-in retry must stay off so this shared core and the gateway (`kodo.llms._gateway`, see
LLM_GATEWAY.md's 429-throttling section) are the only place retry/backoff
decisions get made; leaving a vendor's default `max_retries` enabled causes
the SDK to silently retry a couple of times on its own short schedule before
either layer ever sees the error (this was a real bug for Kimi, fixed
2026-08-16).

**`Usage.usd_cost` prices from the catalog, unless the provider already told
us** — `kodo/llms/_pricing.py`'s `compute_cost(usage)` (only when
`usage.provider_reported_cost` is unset: every vendor except OpenRouter, §3a)
prices a catalogued `usage.model` by its own `CloudPricing` — the highest
tier whose threshold the call's whole prompt (input + cache reads + cache
writes) exceeds — and any other id by the `PRICES` prefix rules of the vendor
whose `MODEL_PREFIX` it starts with (a retired model in an old session log,
Meta's `-contributor` rewrite). Bedrock reports no cost either, and is priced
from AWS's Price List for the catalog's region; see §3b. (Before OpenAI existed as a real vendor, `Usage.usd_cost`
was hardcoded straight to Anthropic's pricing table for every plugin — a
latent bug that only ever mattered once a second paid vendor shipped, fixed
alongside this one.) A local model, or any model id matching no known cloud
vendor's prefix, costs `$0.0`.

**A new model of a catalog vendor needs no code change** once the vendor's
live fetch lists it (doc/CLOUD_CATALOG.md); facts the API lacks go into that
vendor's `_catalog_table.py`, and the snapshot is regenerated with
`python -m kodo.llms.cloud_catalog`. **A new vendor is a code change**: a
plugin implementing `LLMPlugin` that takes a `CloudCatalogView`, a
`_retry.py` wiring a `ProviderErrors` bundle into the shared core, a
`_catalog.py`/`_catalog_table.py` pair exporting `CATALOG_SOURCE`, the vendor
key in `kodo.llms.cloud_catalog`'s `CATALOG_VENDORS`, a generated snapshot,
and a `_VENDOR_PLUGIN_FACTORIES` entry in `kodo/runtime/_engine/_llm.py` (the
vendor-module → `(api_key, settings, key_source, kodo_dir) -> LLMPlugin`
constructor map `_resolve_plugin` dispatches through — the full settings
dict is passed, not just the key, so a vendor whose plugin needs more than
that, like Meta's `meta_contributor_tier` flag, reads it there instead of
`_resolve_plugin` growing a vendor-specific branch). The two aggregators,
OpenRouter (§3a) and AWS Bedrock (§3b), keep runtime-fetched catalogs of
their own and skip the catalog steps for the reasons given above.

---

### 3c. "Use one model for all effort levels" — the per-vendor uniform shortcut

Every cloud vendor (all nine — the seven cloud-catalog vendors above, plus
the two aggregators, §3a/§3b) has a second, alternative way to pick a model:
instead of assigning one of the four effort tiers (§2) individually, a user
can flip one checkbox and pick a single model that serves *every* capability
for that vendor. This is a shortcut layered on top of the per-tier map, not a
replacement for it — think of it as the cloud-vendor equivalent of local mode
(where there's only ever one active model, full stop), reachable without
re-configuring all four tiers to the same id by hand.

**Settings shape** — `models.cloud_uniform.<vendor>: {"enabled": bool,
"model_id": str | None}` (doc/SETTINGS.md §2.2d), a sibling of
`models.cloud.<vendor>` under the same `models` key. `enabled` defaults to
`false` and `model_id` to `None` for every vendor.

**Resolution** — `LLMPlumbingMixin._resolve_model_key`
(`kodo/runtime/_engine/_llm.py`) checks this *after* `openrouter_auto_mode`
(§3a) and *before* the per-tier `models.cloud.<vendor>` map: if
`cloud_uniform[vendor].enabled` is true and `model_id` is set, that model id
is returned unconditionally for every capability — `medium`, `low`, whatever
was asked for. If `enabled` is true but `model_id` is still `None` (the user
checked the box but hasn't picked a model yet), resolution falls through to
the per-tier map exactly as if the shortcut were off, rather than returning an
empty/invalid model id.

**Non-destructive, same shape as `openrouter_auto_mode`** — enabling the
shortcut does **not** touch `models.cloud.<vendor>`. The four per-tier
selections stay exactly as they were, just locked (`disabled`) in the Cloud AI
Settings webview's four `EffortSection`/`CatalogModelPicker` rows while the
shortcut is on. Unchecking it restores per-tier resolution instantly, with
whatever was configured there before untouched. This was a deliberate design
choice (not the alternative "overwrite all four tiers" shape) precisely so the
shortcut is a lossless, freely reversible toggle.

**OpenRouter's extra wrinkle** — OpenRouter already had `openrouter_auto_mode`
(§3a), which is conceptually adjacent (it also picks one thing regardless of
effort tier) but semantically different: Auto mode *delegates* model choice to
OpenRouter's own router (`"openrouter/auto"`, decided per-request on
OpenRouter's terms), while the uniform shortcut *pins* one specific model the
user chose from the catalog. The two are mutually exclusive at the UI layer —
`CloudVendorSection.tsx`'s `OpenRouterVendorPanel` disables each checkbox
while the other is checked — so a user can only ever have one active from the
webview. `_resolve_model_key` checks `openrouter_auto_mode` first, so if a
hand-edited `settings.json` somehow set both, Auto mode wins. AWS Bedrock has
no Auto mode to conflict with, so its uniform checkbox has no such
counterpart.

**Webview implementation** — `CloudVendorSection.tsx`'s `UniformModelSection`
is the one shared checkbox-plus-picker component every vendor panel renders
(`CloudVendorPanel`, `OpenRouterVendorPanel`, `BedrockVendorPanel`); which
*picker* it's handed differs by vendor shape exactly like the four per-tier
rows do — `UniformModelSelect` (a plain `<select>` over the vendor's
compiled-in `CloudRegistry` entry) for the seven static vendors, and the
shared `CatalogModelPicker` (§3a) for OpenRouter/Bedrock, reusing each
vendor's already-fetched catalog. Host-side: `extension/cloud-ai-settings.ts`'s
`setCloudUniformEnabled`/`setCloudUniformModel`, both a plain settings write +
`config.reload` + panel-state repush, no dedicated WS command (same pattern as
`setOpenRouterAutoMode`/`setBedrockRegion`); `extension/settings-io.ts`'s
`readCloudUniform()` fills in `{enabled: false, modelId: null}` for any vendor
missing from `settings.json`, same merge-over-defaults shape as
`readCloudModels()`.

**Also reachable from the sidebar** — as of 2026-09-10 the checkbox and its
picker are no longer exclusive to the Kōdo Settings panel: cloud mode's
sidebar renders the same shortcut, and the same four per-tier rows beneath it,
in a bottom-anchored "Select LLM model" band (§7). It is a second *view* onto
one setting, not a copy — it posts the very same `setCloudModel`/
`setCloudUniformEnabled`/`setCloudUniformModel` host-side setters, and
`pushCloudAiSettingsState()` now refreshes both surfaces, so a model picked in
either place shows up in the other immediately. The sidebar deliberately drops
the four tiers' "example workload" blurbs (`EFFORT_EXAMPLES`) — there is no
room for them at sidebar width — but keeps every other rule intact, including
OpenRouter's Auto-mode mutual exclusion (the whole band locks, with a note,
while Auto mode is on).

---

## 4. Local registry

```python
@dataclass(frozen=True)
class LocalLLMEntry:
    name: str
    kind: str  # "hardcoded_hf" | "custom_hf" | "custom_file" | "custom_server_url"
    description: str = ""
    repo_id: str = ""       # hardcoded_hf / custom_hf
    filename: str = ""      # hardcoded_hf / custom_hf
    context_window: int = 0  # any llama-server kind — the resolved args' own -c/--ctx-size overrides it, see §4.6
    base_llama_args: dict[str, str] = field(default_factory=lambda: dict(BASE_LLAMA_ARGS))  # the Default profile's floor — see §4.6
    knobs: tuple[LlamaKnob, ...] = SHARED_KNOBS  # the Default profile's controls — see §4.6
    knob_defaults: dict[str, str] = field(default_factory=dict)  # per-entry knob default overrides — see §4.6a
    path: str = ""          # custom_file
    url: str = ""           # custom_server_url
    base_llm: str = ""      # hardcoded_hf only — e.g. "qwen36-27b"
    llm_author: str = ""    # hardcoded_hf only — e.g. "Alibaba Cloud"
    license_name: str = ""  # hardcoded_hf only — e.g. "Apache License 2.0"
    license_url: str = ""   # hardcoded_hf only — e.g. "https://www.apache.org/licenses/LICENSE-2.0"
    quant_author: str = ""  # hardcoded_hf only — e.g. "Unsloth"
    quant_type: str = ""    # hardcoded_hf only — e.g. "UD_Q4_K_XL"
    size_hint: str = ""     # hardcoded_hf only — e.g. "28.6 GB"
    gpu_tip: str = ""       # hardcoded_hf only — e.g. "~43GB total at 128K
                             # context — no need to hunt for a giant
                             # workstation card. llama.cpp splits dense
                             # models layer-by-layer between GPU and CPU, so
                             # an 8GB GPU (e.g. RTX 4060) carries a solid
                             # share of the layers at full speed, with
                             # ~48GB of ordinary DDR5 system RAM covering
                             # the rest."
    mac_tip: str = ""       # hardcoded_hf only — e.g. "Needs ~43GB —
                             # comfortable on a 64GB MacBook Pro (M4 Pro/Max
                             # or M5 Pro/Max); a 48GB config is tight."
    min_memory: int = 0     # hardcoded_hf only — absolute minimum combined VRAM+RAM (GB); 0 = unknown
    memory: int = 0         # hardcoded_hf only — recommended combined VRAM+RAM (GB); 0 = unknown
    llamacpp_version: int = 0  # hardcoded_hf only in practice — minimum llama.cpp build number; 0 = any version works
    mtp_supported: bool = False  # hardcoded_hf only — this GGUF is verified to carry Multi-Token Prediction layers, see §4.6 (standalone heads: §4.0a)
```

`base_llm`/`llm_author`/`license_name`/`license_url`/`quant_author`/`quant_type`/`size_hint`/`gpu_tip`/`mac_tip`/
`min_memory`/`memory`/`llamacpp_version` are metadata-only (never read by `ensure_llama_running`
or the WS handlers) — they identify, respectively, the original unquantized
model, who produced that original model, that original model's license (name
and a link to its text — read off the *base* model's own HuggingFace page,
not the GGUF quant repo, since quant repos rarely restate licensing; every
quant sharing one `base_llm` shares the same license, since quantization
doesn't change licensing terms; falls back to the license's own canonical
text — e.g. the Apache Software Foundation's copy — when the base model's
page doesn't host a working link itself), who produced the quant, the quant spec, the GGUF file's on-disk size
(as displayed on the model's HuggingFace file listing, hand-copied — not
fetched at runtime), a hand-written discrete-GPU-plus-system-RAM
recommendation, a hand-written MacBook Pro (Apple Silicon unified-memory)
recommendation, two hand-picked combined-memory thresholds (GB) used for
the client-side hardware comparison below, and the minimum llama.cpp build
number the model needs (also compared client-side, §4.4), for every catalog
(`hardcoded_hf`) entry, shipped or user (§4.0). `gpu_tip` and `mac_tip`
are both rough estimates off the same underlying total-memory figure —
weight size (`size_hint`) plus an approximated KV-cache footprint at 128K
context (scaled from each model family's known/assumed architecture: layer
count, attention-head config, and the KV cache quantization each entry's
Default profile — see §4.6). `gpu_tip` deliberately does **not** round that figure
to "a single GPU big enough to hold it all" — almost nobody owns a
48GB+ workstation card. Instead it frames the figure as a modest 8-16GB
consumer GPU (what most people actually own, e.g. RTX 4060/RTX 3060
Ti/RX 7600 at 8GB, or RTX 4060 Ti 16GB/RTX 5070 Ti at 16GB) plus enough
ordinary DDR5 system RAM to cover the remainder, since llama.cpp can split a
model's weights across both: per-layer offloading (`-ngl`) for dense models,
or MoE-expert offloading (keeping shared/attention tensors on the GPU and
spilling inactive experts to RAM) for sparse models, which loses much less
speed than the dense case since only a handful of experts actually run per
token. `gpu_tip` calls out which offloading style applies. `mac_tip` maps
the same total-memory figure onto MacBook Pro unified-memory tiers (M4/M4
Pro/M4 Max and M5/M5 Pro/M5 Max configs) with extra headroom built in for
macOS's own memory overhead — Apple Silicon has no separate VRAM/RAM split
to offload across, so it stays framed as one pool. Neither `gpu_tip` nor
`mac_tip` is a precise sizing tool. `min_memory`/`memory` are the same
underlying total-memory estimate expressed as two plain integers instead of
prose — combined VRAM + system RAM together, not VRAM alone — see §4.4 for
how kodo-vsix compares them against `detected_vram_gb` + `detected_ram_gb`.
`llamacpp_version` is the same idea applied to the installed llama.cpp build
number instead of memory — see §4.4.
All twelve
fields are always `""`/`0` for `custom_hf`/`custom_file`/`custom_server_url`
— none of the `local_llm.add_*` WS commands accept them, so a user-added
entry can never populate them. All twelve of
these **are** included in
`_local_registry_payload()`'s wire shape (§4.4), alongside the raw
`context_window` field itself — added so kodo-vsix can render the sidebar's
per-card "Context:" line (§4.4) — though its *effective, config-resolved*
value is still never sent over the wire as its own field; that value is
computed twice independently instead, server-side via
`resolve_context_window` (§4.6, for auto-compaction budgeting) and
client-side in kodo-vsix (`llamaArgsContextSize`/`resolveContextSize` in
`llm-registry-types.ts`, mirroring `LlmProfile.get_context_size`/
`resolve_context_window` for display). The launch configuration **is** sent to
kodo-vsix too — predefined entries plus any custom ones merged in, see §4.6
— since it is the only source of llama-server launch args: there
is no `llama_args` field on `LocalLLMEntry` at all any more.

Four entry kinds:

| kind | added via | installed-state rule | install/uninstall? |
|---|---|---|---|
| `hardcoded_hf` | a catalog file — shipped, or in `~/.kodo/local_llms/` (§4.0), hand-written or by the Model Importer agent (§4.0b) | installed per `LocalModelManager` state | yes |
| `custom_hf` | nothing any more — see below | same as `hardcoded_hf` | yes |
| `custom_file` | "Add local LLM from file" | file exists at `entry.path` | no — see below |
| `custom_server_url` | "Add a link to local llama-server" | always installed | no |

**Update 2026-10-05:** `custom_hf` entries are no longer created. The
"Add local LLM (GGUF) from huggingface.com" button used to open a hand-filled
form (name, repo, filename, args) that sent `local_llm.add_huggingface`; it now
starts the Model Importer agent (§4.0b), which writes `hardcoded_hf` catalog
files instead, and the message was removed. Entries created before then still
load, install, update and remove exactly as before.

`kodo/llms/local_registry/` owns `get_local_registry(kodo_dir)`, which
merges the catalog (§4.0) with the external collection persisted at
`~/.kodo/etc/local-llm-registry.json`:

```json
{
  "entries": [
    { "name": "...", "kind": "custom_hf", "repo_id": "...", "filename": "...", "description": "...",
      "context_window": 262144 },
    { "name": "...", "kind": "custom_file", "path": "/abs/path/model.gguf", "description": "...",
      "context_window": 262144 },
    { "name": "...", "kind": "custom_server_url", "url": "http://host:port", "description": "..." }
  ],
  "llama_server_override_path": null,
  "profiles": {
    "unsloth-qwen36-27b-q4-k-xl": [
      { "id": "tight-vram", "name": "Tight VRAM", "description": "8GB card",
        "llama_args": { "--ctx-size": "131072", "--n-cpu-moe": "24",
                        "--cache-type-k": "q8_0", "--cache-type-v": "q8_0",
                        "--jinja": "" } }
    ]
  },
  "active_profiles": {
    "unsloth-qwen36-27b-q4-k-xl": "tight-vram"
  },
  "knob_selections": {
    "unsloth-qwen36-27b-q4-k-xl": { "tail-culling": "medium" }
  }
}
```

Note that no `entries[]` object carries `llama_args` any more — a custom
entry's "Add local LLM" form args are persisted as its `base_llama_args`
instead (§4.6), which the Default profile's knobs layer over.
`profiles`/`active_profiles`/`knob_selections` are three sibling top-level
keys in this same file, unrelated to the `entries` list — see §4.6.
`knob_selections` is deliberately **sparse** (only knobs moved off their
default appear, so `tail-culling` above is the one thing this user changed);
`active_profiles` omits an entry entirely when the Default profile is
selected. All three are keyed by `entry.name`, so all three are cleaned up
when that name goes away: by `remove_local_entry` for a custom entry the user
deletes, and by the startup purge (§4.1b) for a `hardcoded_hf` entry a kodo
release renamed or dropped.

The `flavors`/`active_flavors` keys a pre-knobs kodo wrote are **not
migrated** — matching a hand-edited arg dict back to a knob selection would
have to guess. They are left untouched on disk (`_load_raw`/`_save_raw` never
drop keys they don't know about) and simply ignored: an install that had
custom flavors starts fresh on the Default profile, with the old definitions
recoverable by hand from the file.

`add_local_entry` forces `entry.knobs` to `()` before persisting — knobs are
code, re-attached on every load (§4.6), which is what lets a kodo release
change the shared knob set with no file migration.

(The "Manage profiles" modal (§4.6) uses a different, multi-line input
for the same `llama_args` shape — one flag per line, parsed **server-side**
instead — since a profile typically carries more flags than a base entry's
initial one does.)

**`custom_file` installed-state is special**: per design, kodo does not copy
or own the file, and its presence is checked **once, by the kodo-vsix
extension, at its own activation** — not re-verified by the Python server on
every `hello.ack`/`registry_state` push, and not re-checked mid-session even
if the file is deleted. The extension caches that boolean for the rest of the
process lifetime (a stale/missing file simply can't be re-selected until the
next VS Code restart, since the UI never rendered it as installed after
detecting the deletion in the first place, and a freshly-added `custom_file`
entry — just picked via a native file dialog that can only return existing
files — is treated as installed for the remainder of that session without
waiting for the next restart). The Python server has no independent opinion
on this — `ensure_llama_running` (§4.1) trusts the path once a
`custom_file` entry is selected as active, since the UI only lets the user
select entries it has already flagged installed.

**`custom_server_url` is not managed by kodo at all** — no download, no
process, always installed. Selecting it as the active local model:

1. Stops kodo's own managed llama-server, if one is running.
2. Points `LlamaPlugin`'s OpenAI-compatible client straight at `entry.url`
   (assumed to already be a running llama-server-or-compatible endpoint).
3. Does **not** start a new managed process — one stays stopped until the
   user selects a `hardcoded_hf`/`custom_hf`/`custom_file` entry again.

This is implemented in `LlamaPlugin.__ensure_running` (`kodo/llms/llamacpp/_llama.py`)
and mirrored in `_app.py`'s `local_llm.start` handler for the explicit
`llama.start` command path.

### 4.0 The catalog — one JSON file per entry, shipped and user

**Update 2026-12-19 (engines):** an entry may set `"engine": "ds4"` to run on
DwarfStar's `ds4-server` instead of llama-server (doc/DS4_BACKEND.md). The
field defaults to `"llamacpp"`, so no existing file changed. A ds4 entry's
`base_llama_args` layer over `DS4_BASE_ARGS` rather than `BASE_LLAMA_ARGS`.
Its knobs must be ds4's own (`ds4-context`, `ds4-ssd-streaming`,
`ds4-expert-cache`), and a llama.cpp entry may not list those
(`engine_allows_knob`, enforced by `validate_catalog_entry`). Its
`llamacpp_version` must be 0, and its `repo_id`/`filename` name a
ready-made DwarfStar GGUF (its first shard if split) that `kodo.llms.ds4`
pins and installs (since 2026-12-20; before, an unsloth quant it rebuilt). kodo adds no `--parallel 1`
to a ds4 launch.

**Update 2026-12-20 (more DwarfStar families):** the ds4 knob set is now
`ds4-context` (DeepSeek V4.1's context; its id predates the per-family rule),
one `ds4-context-<family>` knob per further DwarfStar family
(`ds4-context-qwen38` for `Qwen38-Flash-Next-DwarfStar`, `ds4-context-glm53`
for `GLM-5.3-Flash`, `ds4-context-mistral5` for `Mistral-5-Flash-Preview`,
`ds4-context-ergo` for `Ergo`),
`ds4-ssd-streaming`,
`ds4-expert-cache` and `ds4-mtp`. An entry lists exactly one context knob,
because they all own `--ctx`. `ds4-mtp` (`--mtp --mtp-exact-sampling`, on by
default) is DwarfStar's built-in MTP, listed only by entries whose GGUF has an
MTP layer, and those set `"mtp_supported": true` (`offers_builtin_mtp`
counts it, §4.6). A family's MTP heads (`mtp_sidecars.json`) never attach to a
ds4 entry. DwarfStar files of a model kodo also ships on llama.cpp live in
their own family directory (`Qwen38-Flash-Next-DwarfStar` beside
`Qwen38-Flash-Next`), since the directory decides the thinking family and the
heads (doc/DS4_BACKEND.md D23–D25). `ds4-ssd-streaming` is on by default,
but an entry whose file DwarfStar intends to run fully resident on a 128 GB
Mac turns it off in `knob_defaults` (`antirez-glm-53-flash-q2`, D34; a file
that is resident only on a bigger Mac, such as `antirez-glm-53-flash-q4-k`,
keeps streaming on), so the knob's option names no longer say "(default)".

Every `hardcoded_hf` entry is a JSON file, laid out as
`<root>/<base_llm>/<name>.json` under one of two roots:

| root | where | loaded | an invalid file |
|---|---|---|---|
| shipped | `kodo/llms/local_registry/catalog/` (`BUILTIN_CATALOG_DIR`) | once, at import, into `_catalog._HARDCODED_LOCAL_MODELS` | fails the import — kodo does not start |
| user | `~/.kodo/local_llms/` (`user_catalog_dir(kodo_dir)`) | on **every** `get_local_registry` call, so an edit shows up on the next `registry_state` push with no restart | skipped with a warning (logged once per distinct problem); suspends the startup purge (§4.1b) |

```
~/.kodo/local_llms/
  Qwen38-27B/                              <- base_llm
    unsloth-qwen38-27b-ud-q4-k-xl.json     <- name (the file stem)
  My-Family/
    my-model.json                          <- a model kodo does not ship
```

**The path is the identity.** The directory name is the entry's `base_llm`
and the file stem is its `name`; neither may appear inside the file (a file
that carries `name` or `base_llm` is rejected — two sources of truth would
eventually disagree). `kind` is implied: every catalog file is a
`hardcoded_hf` entry, whichever root it came from, so the wire shape and
kodo-vsix's install/download handling do not depend on the root. The
`custom_*` kinds stay in `local-llm-registry.json` and have nothing to do with
this format.

**A user file replaces the shipped entry of the same name — whole.** There is
no field-level merge: copy the shipped file into the same relative path under
`~/.kodo/local_llms/` and edit it. Deleting the user file brings the shipped
entry back. A user file with a name kodo does not ship adds a model.

The file body (format owned by `_catalog_files.py`):

```json
{
  "description": "Qwen 3.8 27B UD-Q4_K_XL by Unsloth",
  "repo_id": "unsloth/Qwen3.8-27B-GGUF",
  "filename": "Qwen3.8-27B-UD-Q4_K_XL.gguf",
  "quant_author": "Unsloth",
  "quant_type": "UD-Q4_K_XL",
  "size_hint": "17.9 GB",
  "llm_author": "Alibaba Cloud",
  "license_name": "Apache License 2.0",
  "license_url": "https://huggingface.co/Qwen/Qwen3.8-27B/blob/main/LICENSE",
  "gpu_tip": "~27GB total at 128K context. ...",
  "mac_tip": "Needs ~27GB — fits a 32GB MacBook Pro (M4 or M5) comfortably.",
  "context_window": 262144,
  "llamacpp_version": 10433,
  "min_memory": 32,
  "memory": 32,
  "mtp_supported": true,
  "knobs": ["kv-cache", "tail-culling", "temperature", "gpu-layers", "cpu-moe",
            "nucleus-sampling", "context-qwen35", "spec-decoding-mtp"],
  "knob_defaults": {}
}
```

- `repo_id`, `filename` and `knobs` are required; every other key is optional
  and defaults to the `LocalLLMEntry` field's own default (§4). Unknown keys
  are an error, so a typo (`"descripton"`) is reported instead of silently
  leaving the field at its default. Integers must be non-negative.
- `knobs` lists knob **ids**, resolved through `_knobs_table.KNOBS_BY_ID`.
  Knobs stay code (§4.6): a file chooses which ones its entry offers but can
  neither define a knob nor change what one does, which is also what keeps
  the wire's id-deduplicated knob table (`knob_defs`) lossless.
- `base_llama_args` (optional, usually absent) is layered **over**
  `BASE_LLAMA_ARGS`, the same rule `custom_*` entries follow, so an entry
  cannot lose `--jinja` by forgetting to repeat it.
  **Update 2026-12-13:** the first shipped files to set it are the five
  `Nanbeige4.2-3B` entries, with `{"--override-kv":
  "tokenizer.ggml.metaspace.prepend_scheme=str:first"}`: their GGUFs predate
  llama.cpp writing that tokenizer key, and without it every chat prompt is
  mis-tokenized. A knob writing the same flag would replace the value (knob
  args win), so none of the knobs those entries offer writes `--override-kv`
  (`test/test_local_registry_nanbeige42_tokenizer.py`). See the family
  README.
- Each file must pass the same per-entry checks the shipped catalog always
  had (`validate_catalog_entry`): a legal knob set (§4.6), `mtp_supported`
  agreeing with the knobs that offer the built-in MTP layers (§4.6), and every
  `knob_defaults` key naming an offered knob with a real option (§4.6a).
- The stem `mtp_sidecars` is reserved: `<base_llm>/mtp_sidecars.json` is the
  family's list of standalone MTP heads, never an entry (§4.0a). An entry
  name may also not start with `mtp-head:` (the head downloads' id prefix).
- Two files with the same stem in different directories define one name
  twice; neither is loaded. A `.json` directly under the root (outside any
  `<base_llm>/`) is reported, not loaded. Hidden files and non-`.json` files
  are ignored, which is what lets a family keep a `README.md` beside its
  entries — the shipped families use one for everything the JSON cannot say
  (which GGUF header keys were verified, why a knob is or is not offered,
  upstream PRs being waited on).

**Display order is derived**, never stored: catalog entries are sorted by
`base_llm` (case-insensitive A-Z), then by `size_hint` descending (an
unparseable hint sorts last), then by name (`catalog_sort_key`); `custom_*`
entries follow in the order they were added. kodo-vsix renders — and groups
by `base_llm` — in exactly the order the server sends, so a user-only family
slots in alphabetically among the shipped ones.

**Where an entry came from is on the wire.** Each `registry_state` entry
carries `user_catalog` (WS_PROTOCOL.md §5.12a): `true` exactly when a valid
user file defines it (`user_catalog_entry_names`) — override or user-only
alike, since a user file always wins. kodo-vsix labels those cards
**user-installed** and every other `hardcoded_hf` card **built-in**; `custom_*`
cards get neither label.

**Removing a user entry** is `local_llm.remove` (§4.1), the same message that
removes a `custom_*` one; kodo-vsix's **Remove LLM** button sends it, after a
modal confirmation, on every `user_catalog` card, installed or not.
`remove_local_entry` deletes the file (`delete_user_catalog_entry`) and drops
the name's profiles, active profile and knob selections, so an override
reverts to the shipped entry *with its own defaults*. When the file was the
last entry of a family no shipped entry belongs to, the family's user
`mtp_sidecars.json` goes too, and so does the directory unless other files (a
`README.md`) are still in it; a family with a shipped entry keeps its user
`mtp_sidecars.json`, which is that family's head list now (§4.0a). A shipped
entry no user file overrides is refused. Deleting the file by hand still
works, but leaves the download for the startup purge (§4.1b) — or, for an
override, to the shipped entry, which then shows the user file's GGUF as
installed if repo and filename match.

**Adding a shipped model** is adding its file under `catalog/<base_llm>/` (and
the family's `README.md` for a new family). A new private knob is defined in
its own `_knobs_<family>.py` and registered in `_knobs_table._ALL_KNOBS`.
The procedure for deriving each field from the GGUF, choosing the llama.cpp
pin, and the traps earlier families hit, is
[ADDING_A_LOCAL_LLM.md](ADDING_A_LOCAL_LLM.md).

### 4.0a MTP sidecar heads — `mtp_sidecars.json`

Some quant repos ship a model's Multi-Token Prediction head as its **own
small GGUF** — unsloth puts them in an `MTP/` subfolder — instead of, or as
well as, baking the layers into every quant. llama.cpp drafts with one via
`--model-draft <head> --spec-type draft-mtp`. A head is quantized
independently of the model it drafts for, so **any quant of a model works
with any of that model's heads** (llama.cpp rejects a head built for another
model outright), and a head's precision need not match the running quant's.

A family offers its heads in one optional file beside its entries,
`<root>/<base_llm>/mtp_sidecars.json` (format owned by `_mtp_sidecars.py`),
mapping a stable head id to its download coordinates:

```json
{
  "q8_0": {
    "repo_id": "unsloth/Qwen3.8-Flash-Next-GGUF",
    "filename": "MTP/mtp-Qwen3.8-Flash-Next-Q8_0.gguf",
    "quant_type": "Q8_0",
    "size_hint": "4.14 GB",
    "llamacpp_version": 11330
  }
}
```

- `repo_id`, `filename`, `quant_type` are required; `size_hint` and
  `llamacpp_version` (the oldest build that loads this head, `0` = any) are
  optional; unknown keys are an error. The head id is a lowercase slug, never
  `off`/`builtin` (the knob's own option ids). It is persisted twice — as the
  user's knob selection and inside the head's download-record id — so treat
  it as an identifier: renaming one orphans both.
- `quant_type` must name a readable bit width (`BF16`, `F32`, `Q8_0`,
  `UD-Q4_K_XL`, `IQ2_XXS`, `MXFP4`, …): heads are listed **most precise
  first** by it, ties by quant type then id.
- Only **self-contained** heads belong here — ones carrying their own
  `token_embd`/`output` tensors. unsloth's `shared-*` heads
  (`<arch>.nextn_shared_target_tensors`) borrow those from the running model,
  which mainline llama.cpp cannot do; they only load on unsloth's fork.
- Same two roots and the same rules as entry files (§4.0): shipped files load
  at import into `_catalog._BUILTIN_MTP_SIDECARS` (invalid = kodo does not
  start; a shipped list in a directory with no shipped entry also fails the
  import); a user file **replaces** the shipped list for its family, is read
  on every registry call, and if invalid is skipped with a warning — leaving
  the shipped heads in effect — and suspends the startup purge (§4.1b). An
  **empty object** in the user catalog switches a family's shipped heads off.
  A user directory may hold *only* this file, to give a shipped family heads.

**The head picker.** Every entry of a family with heads gets one dropdown in
place of the built-in checkbox (§4.6 *Knobs*; `attach_mtp_sidecars`, applied
in `get_local_registry`, so no entry file names it):

| option | when offered | flags |
|---|---|---|
| `off` (default) | always | — |
| `builtin` | the entry's own GGUF has MTP layers (`mtp_supported`) | `--spec-type draft-mtp` |
| one per head, most precise first | always | `--spec-type draft-mtp --model-draft <head file name>` |

Its id is `spec-decoding-mtp-head:<base_llm>`, plus `:builtin` when it offers
that option: the options depend on the family's data, and the wire
deduplicates knob definitions by id, so one id must always mean one
definition. It takes the checkbox's position in `knobs` (appended when the
entry has none). A stored `spec-decoding-mtp: on` is read as `builtin` until
the next `local_llm.set_knobs` rewrites the selection, so a family gaining
heads does not silently switch off MTP a user had turned on.
`--model-draft` (not the newer `--spec-draft-model` spelling) because every
llama.cpp build accepts it.

**Launch** (`kodo.llms.llamacpp.resolve_llama_launch`). The option carries the
head's bare file name; `get_selected_mtp_sidecar` names the head the Default
profile selects (never under a user-defined profile, whose args are used
verbatim), and the launch swaps in the downloaded head's absolute path, read
with `LocalModelManager.peek_model_path` (so `kodo-llama-server` resolves it
too). When the head is **not downloaded**, or the installed llama.cpp build is
**older than its `llamacpp_version`**, the model launches **without**
`--spec-type`/`--model-draft` and a warning is logged — the entry's own
`llamacpp_version` is untouched, so nobody is told to upgrade llama.cpp for a
feature they have not switched on. A binary override (§4.2) has an unknown
build and is not version-checked.

**Downloads and their lifetime.** Each head is downloaded through the same
`LocalModelManager` as quants, as a record of its own keyed
`mtp-head:<base_llm>:<head id>` (`mtp_sidecar_model_id`) — once per family,
shared by every quant, never copied into a quant's directory:

- `local_llm.install`/`.resume`/`.update` — once the quant itself is
  installed, the server starts a **separate** background download of every
  head the family lists that is not downloaded yet
  (`download_mtp_sidecars`). The quant never waits for its heads, and a head
  that fails is reported as its own `local_llm_error`
  (`Download of 'MTP heads for <base_llm>' failed: …`) while the quant stays
  installed. A per-family in-flight guard keeps two quants finishing together
  from writing one head's `.part` file twice.
- `local_llm.set_knobs` — picking a head that is not on disk (a quant
  installed before its family had heads, or a failed head download) starts
  the same download for an installed entry.
- `local_llm.uninstall`/`.remove` — then `prune_mtp_sidecars`: heads are kept
  while **any** quant of their family has a download record, finished or not,
  and deleted with the last one. A head its family no longer lists is deleted
  too. `local_llm.update` deliberately does not prune between its uninstall
  and reinstall.
- The startup purge (§4.1b) never counts a head record as an unknown model;
  after purging unknown models it runs the same head pruning, so a family
  whose last quant was just purged loses its heads in the same pass.

The keep/delete judgment is `stale_mtp_sidecar_model_ids`
(`local_registry/_entries.py`); it stands down under the same two conditions
as the model purge (unparseable registry file, any broken user catalog file).
No state beyond the records themselves is stored: "a quant of this family
has a record" is derived on each call.

As of 2026-10-04 two shipped families have heads (verified by reading each
file's GGUF header, not the model card):

| family | heads | built-in layers too | needs |
|---|---|---|---|
| `Qwen38-27B` | `q4_0` (1.37 GB) | yes — picker offers `builtin` | b11330 |
| `Qwen38-Flash-Next` | `bf16` (7.77 GB), `q8_0` (4.14 GB), `q4_k_m` (2.79 GB) | no (48 blocks, no `nextn_predict_layers`) | b11330 |
| `Qwen4-35B-A3B` | `bf16` (3.76 GB), `q8_0` (2.01 GB), `q6_k` (1.80 GB), `q5_k` (1.69 GB), `q4_k` (1.58 GB) | yes — picker offers `builtin` | b13005 |

b11330 is the first llama.cpp release containing ggml-org/llama.cpp#29761
(merged 2026-10-01), which added `qwen4exp`'s MTP graph **and** fixed the
draft loader opening the *target* model's path instead of the `-md` file —
so it is the floor for both families' heads. unsloth measured the BF16
Flash-Next head as bigger *and slower* than Q8_0 with near-identical
acceptance (66.5% vs 66.1%); it is still listed first because the list is
ordered by precision, not by speed.

**Update 2026-12-07:** `Qwen4-35B-A3B` is a third family with heads. All five
of unsloth's `MTP/` heads are self-contained `qwen4exp` heads, and the
maintainer chose to ship all five (10.8 GB that downloads with the first
quant). Their floor is b13005 (ggml-org/llama.cpp#33778, the Qwen4 MTP
hidden-norm fix), below the entries' own b13044 pin. See
`catalog/Qwen4-35B-A3B/README.md`, which also records the open #33673 crash
at the default draft depth. The other MTP families (Ornith15-35B-A3B,
Ornith15-122B, Qwen35-9B, Qwen36-*, Ling-3.0-Flash, Qwen38-9B-Distill, Qwen38-35B-A3B-Distill) publish no standalone heads and keep the checkbox (`Qwen4-35B-A3B` is in the table above).

### 4.0b The Model Importer agent — catalog files from a Hugging Face repo

Since 2026-10-05, kodo-vsix's "Add local LLM (GGUF) from huggingface.com"
asks for one GGUF repository id (found with the dialog's search box since
2026-10-06, §4.0c) and opens a new session running the built-in
`kodo_model_importer` agent on it. The agent adds one quant per precision tier
to the **user** catalog (§4.0) — never the shipped one — plus the family's
standalone MTP heads (§4.0a). The session is read-only: the agent is
`selectable: false` + `interactive: false`, started by `agent.run` and locked
against further input (WS_PROTOCOL.md §7.4h). Nothing is downloaded; the new
quants appear under "Modern LLM quants" when the session's turn ends
(kodo-vsix sends `local_llm.registry_get`).

**Who decides what.** The agent picks the quants, the family (`base_llm`),
the minimum llama.cpp build and the prose fields; its prompt
(`agents/agent_kodo_model_importer.md`) fixes each choice with a stated rule —
tier order `UD-Q<n>_K_XL` > `Q<n>_K_M` > `Q<n>_0` > …, memory = size + 8 GB
rounded to a Mac tier, tip templates. Attribution is fixed the same way: the
prompt's repo owner is the **packager** — every entry's `quant_author`, its
`name` prefix and the `by …` of its `description` — never the GGUF header's
`general.quantized_by`, which names whose *recipe* was run (huihui-ai ships
Unsloth `UD-` quants whose headers say `Unsloth`). A derivative (abliterated,
fine-tuned) joins its original model's family but carries a `variant` token,
read off the repo name, in `name` and `description`
(`huihui-ai-qwen38-27b-abliterated-ud-q4-k-xl`), so it never reads like the
shipped entries beside it. Everything factual is the service's
(`kodo.llms.model_import.LocalCatalogService`), so a wrong claim cannot reach
a file:

| | how |
|---|---|
| **derived** (the agent cannot pass it) | `size_hint` — the quant's summed shard sizes from the Hub, decimal units like the shipped files; `context_window` — the GGUF header's `<arch>.context_length`; the six shared knobs; `knob_defaults: {"kv-cache": "f16"}` for a ≥16-bit quant (as every shipped F16/BF16 entry has) |
| **stated, then checked against the GGUF header** | `builtin_mtp` must equal `nextn_predict_layers > 0` (true adds `spec-decoding-mtp` and `mtp_supported`); `context_knob` must be the knob whose architecture equals `general.architecture` — required when one exists, empty when none does (`context_knob_architectures()` reads each knob's `--override-kv <arch>.context_length` target) |
| **refused** | a `name` any served entry already has (a user file named like a shipped entry would replace it, §4.0); a `repo_id`+`filename` another entry serves; a later shard, an MTP head or an `mmproj` file passed as a quant; a `quant_type` with no bit width; a malformed `name`/`base_llm` |

The header is read with `kodo.llms.local.read_gguf_metadata`: HTTP range
requests in growing windows (4 MB, doubling, capped at 64 MB — a 248K-token
vocabulary alone is ~11 MB), parsed by a ~150-line GGUF v2/v3 reader rather
than the `gguf` package (which would pull in numpy). The repo itself comes
through `huggingface_hub.model_info(files_metadata=True)` plus the raw
`README.md`, not `read_webpage`: exact sizes, structured license fields, no
50K-character cap and no anti-bot heuristics firing on a model card. Both use
whatever token `huggingface_hub` finds itself (`HF_TOKEN`); the extension's
stored tokens are reachable only on the control connection, so a gated repo
fails with a clear error.

**MTP heads.** `set_mtp_heads` refuses a DwarfStar family outright (its
entries never get the head picker, doc/DS4_BACKEND.md D23), then reads each
head's header and refuses a file with no MTP layers, a `shared_target_tensors` head (§4.0a, decision 3), and a
head of a different architecture from the family's quants. Each head gets
`llamacpp_version: 11330` (`MTP_HEAD_MIN_LLAMACPP_VERSION`, the b11330 floor).
Because a user `mtp_sidecars.json` replaces the family's shipped list, the
service writes the family's *current* heads (user file if any, else shipped)
plus the new ones — and writes nothing when every head is already listed, so
an unchanged copy never freezes the shipped list against later releases.

**Writing.** `local_registry.write_user_catalog_entry` /
`write_user_mtp_sidecars` validate the body with the loader's own parser
(`parse_catalog_entry`, `parse_mtp_sidecars`) before touching the disk, write
the shipped files' canonical form (`entry_to_catalog_json`: 18 keys in the
shipped order, 2-space indent, `ensure_ascii=False`, trailing newline) to a
hidden temp file the scan skips, and rename it into place.

**Known gaps** (each reported by the agent as a `<kodo_warn>`): a *new*
family gets no thinking tiers and no YaRN context dropdown — both are code
(§4.5, §4.6) — and `llamacpp_version` is `0` when two web searches do not find
the release that added the architecture. Reusing an existing family's
`base_llm` inherits its tiers and heads, which is why the agent reuses one
whenever the base model matches. Deleting an imported file later is the
purge trap of §4.1b: an installed GGUF whose entry is gone is deleted at the
next start.

### 4.0c Finding the repo — search-as-you-type in the import dialog

Since 2026-10-06 the importer dialog's repository field is also a search box,
so the user no longer has to know the exact `account/repo` id. A pause in
typing (250 ms, at least 2 characters) sends `local_llm.hf_search {query}` on
the control connection (WS_PROTOCOL.md §7.6m). The ranked matches are listed
under the field; picking one fills it, and an id typed or pasted in full
still works without searching. The agent is unchanged: it still receives one
repo id.

**Where the search runs.** On the server
(`LocalCatalogService.search_repos` → `HubClient.search`), not in the
extension: the settings webview's CSP forbids network access, and the server
already owns Hugging Face access, its test seam and the catalog cross-check.
`HuggingFaceHub.search` calls the Hub's `/api/models` listing directly with
aiohttp (`filter=gguf`, `sort=downloads`, `expand[]=downloads,likes,tags,gated,lastModified`)
under an 8-second timeout, rather than `huggingface_hub.list_models`, so a
network failure is one aiohttp error type. A search uses whatever token
`huggingface_hub` finds (`HF_TOKEN`) and never asks the extension for its
stored one: that would add a round trip to every pause in typing, and gated
repos are listed without a token anyway.

**Ranking.** The Hub matches the query as a substring of the repo id (no
fuzzy matching — a typo finds nothing) and sorts only by downloads, which
puts fine-tunes and merges next to the originals. The service asks for the
100 most-downloaded matches, splits them into three publisher tiers, and
returns at most 20, tier by tier, each tier by downloads
(`kodo.llms.model_import.rank_search_hits`). The cut is made after ranking,
so a top-tier repo outranks any number of more-downloaded others. Publishers
are matched on the repo owner, ignoring case, against two lists in code
(`HF_TOP_PUBLISHERS`, `HF_KNOWN_PUBLISHERS` in `model_import/_search.py`).
Changing a list is a code change:

| tier | who | publishers |
|---|---|---|
| `top` | labs that train the models and publish their own GGUFs, plus llama.cpp's own conversions | Qwen, ornith-ai, ggml-org, google, mistralai, microsoft, ibm-granite, LiquidAI, nvidia, allenai, HuggingFaceTB, tiiuae, zai-org, poolside, NousResearch, Nanbeige, thinkingmachines, openbmb, tencent, inclusionAI, arcee-ai, JetBrains, speakleash, IFM, LGAI-EXAONE, InternScience, internlm, XHToken, Zyphra, sarvamai, CohereLabs, stepfun-ai, Aleph-Alpha, RecursiveSI, baichuan-inc, meta-models, facebook, skt, ServiceNow-AI, ai21labs, EleutherAI, SupraLabs, deepseek-ai, moonshotai, MiniMaxAI, openai, baidu, XiaomiMiMo, meituan-longcat, Amazon-FMR, nex-agi, upstage, Kwaipilot, kakaocorp, naver-hyperclovax, swiss-ai, utter-project, trillionlabs, Motif-Technologies, RWKV, apple, amd, meta-llama |
| `known` | established quantizers that republish many labs' models | unsloth, bartowski, huihui-ai, lmstudio-community, mradermacher, MaziyarPanahi, QuantFactory, second-state, empero-ai, prism-ml, jinaai, aisingapore, 0xSero, Abiray, aimeri, alphaZimuth, antirez, AtomicChat, audio-cpp, Baekpica, Blackfrost-AI, bottlecapai, ciruai, cstr, cvgro, cyankiwi, DavidAU, ddh0, dealignai, DeepBeepMeep, DevQuasar, Felladrin, FINAL-Bench, gbuzhf, gguf-org, goldhub, handy-computer, Hikari07jp, hotdogs, iapp, ilintar, Jackrong, jakeatx, kaitchup, kingjones777, litert-community, llmfan46, lm-kit, Lucebox, ManniX-ITA, mlx-community, molbal, mudler, Myric, NANI-Nithin, nerkyor, OBLITERATUS, oracomputing, orcarouter, OS-Software, peculiar-ragdoll, philbert440, pottokao, prithivMLmods, ProCreations, PrunaAI, qvac, RadixArk, ReadyArt, realrebelai, RedHatAI, Rumiii, sahilchachra, saidutta69, sakamakismile, SC117, spiritfather, SZLHOLDINGS, t8star, TheDrummer, Thox-ai, vantagewithai, vultr, WaveCut, weareapexcreators, webbrain-one, WhiskyAKM, YTan2000 |
| `other` | everyone else | — |

The search returns GGUF repos only, so being on the `top` list matters only
for labs that publish GGUFs themselves. Some listed labs publish none (in the
2026-12-13 survey, deepseek-ai, moonshotai, MiniMaxAI, openai, baidu,
thinkingmachines and 15 others had 0 GGUF repos). They stay listed so that
any GGUF they publish later ranks with the labs' own; until then their
models reach the list only through repackagers. `empero-ai` sits in `known`
although it fine-tunes rather than repackages: its GGUFs back two shipped
catalog families (the Qwen38 distills). `prism-ml` (Ternary-Bonsai),
`jinaai` (mostly embedding and reranker GGUFs) and `aisingapore` (SEA-LION,
fine-tunes of other labs' models) are in `known` for the same reason: each
publishes GGUFs but isn't clearly a lab training its own models. The rest
of `known` came from a 2026-12-13 survey. It lists every account that
published new quants or fine-tunes (in any format, not only GGUF) in at least
five of the six 30-day windows before that date, and whose surveyed repos
total at least 10,000 downloads. Accounts whose recent uploads are mostly
MLX, AWQ, FP8 or LiteRT (mlx-community, cyankiwi, RedHatAI, litert-community,
…) are listed even though the GGUF-only search rarely returns their repos. A
lab that passes this rule still goes in `top`, not `known` (EleutherAI, SupraLabs).

**Rows.** Each result carries `publisher_tier`, downloads, likes, `gated`,
`last_modified`, and the `base_model:`/`license:` tag values. `in_catalog`
is true when an entry the registry serves (shipped or user) already uses the
repo. Such a repo stays selectable: the importer adds the quants that are
missing and refuses the duplicates (§4.0b). kodo-vsix shows the rows as one
flat list in this order, badged "Top publisher" / "Known publisher" /
"In catalog" / "Gated".

**Stale replies.** The server answers each search from its own background
task (the connection registry awaits handlers one frame at a time, and a slow
Hub must not hold up the control connection), so replies can arrive out of
order. The server echoes `query`. kodo-vsix's bridge drops a reply that
isn't for the newest query it sent, and the dialog adopts only a reply to a
query sent since it opened.

### 4.0d Modern and historical families

Kōdo Settings › Local Inference lists the catalog in two sections: **Modern
LLM quants** and, below it, **Historical LLM quants** (since 2026-12-13; the
single list before was "Available local LLM quants"). The split is per
family: `is_historical_family(base_llm)` (`local_registry/_eras.py`) decides,
and the server sends the answer as `historical` on every registry entry
(§4.4, WS_PROTOCOL.md §5.12a). The "Installed" group is not split.

**The rule.** A family is historical when either holds:

- it is **superseded**: a newer model of the same lab line covers the same
  size segment. `SUPERSEDED_FAMILIES` lists these by hand, because whether a
  newer release really covers a segment is a judgement. A newer model one
  size class away does not count. On 2026-12-13 the list was `Nanbeige4.2-3B`
  (by `Nanbeige4.3-3B`), `Ornith10-9B` (by `Ornith15-9B`), `Ornith10-35B-A3B`
  (by `Ornith15-35B-A3B`), and `Qwen36-27B`, `Qwen36-35B-A3B`, `Qwen38-27B`
  and `Qwen38-35B-A3B-Distill` (all by `Qwen4-35B-A3B`). `Qwen35-9B` and
  `Qwen38-9B-Distill` stay modern (the 9B segment, an order of magnitude
  smaller than Qwen4-35B-A3B), and so does `Qwen38-Flash-Next` (far bigger).
- its base model was **released before `HISTORICAL_CUTOFF`**
  (2026-02-01). On 2026-12-13 that caught `GPT-OSS-120B`, `GPT-OSS-20B`
  (2025-08-04) and `Qwen3-Coder-Next-80B` (2026-01-30).

That made 10 historical families of 30 on 2026-12-13 (Inkling-2-Mini,
released 2026-11-17, is modern). The cutoff is a fixed date, so nothing turns
historical on its own as time passes; only an edit to `_eras.py` (the cutoff,
a date, or the superseded set) moves a family.

**Update 2026-12-13 (Qwen38-27B is modern):** the maintainer moved
`Qwen38-27B` out of `SUPERSEDED_FAMILIES`. Qwen4-35B-A3B supersedes the 35B
Qwen 3.x families (`Qwen36-35B-A3B`, `Qwen38-35B-A3B-Distill`) but is a size
class away from the 27B dense ones; `Qwen36-27B` stays historical, now as
superseded by `Qwen38-27B`. That leaves 9 historical families of 30.

**The release date table.** `FAMILY_RELEASE_DATES` maps every shipped family
to the creation date of its *base model's* Hugging Face repo (`createdAt`
from `https://huggingface.co/api/models/<repo>`), not the GGUF repo's, since
a quantizer can publish weeks later. A comment above each row names the base
repo. Two rows needed a judgement: `Gemma4-26B-A4B` takes the date of
`google/gemma-4-26B-A4B-it` (2026-03-11), not of the QAT checkpoint its quants
were made from (2026-04-29), which re-released the same model; the
`Ornith10-*` GGUF repos name no base model, so they take ornith-ai's own
`Ornith-1.0-9B` / `Ornith-1.0-35B` repos (2026-06-21).

A DwarfStar family of a model kodo also ships on llama.cpp takes the same
base model's date: `Qwen38-Flash-Next-DwarfStar` is 2026-08-24, like
`Qwen38-Flash-Next` (both `Qwen/Qwen3.8-Flash-Next`), and is modern for the
same reason. `GLM-5.3-Flash` (DwarfStar only) takes `zai-org/GLM-5.3-Flash`'s
2026-08-25, the repo antirez's files were quantized from, and
`Mistral-5-Flash-Preview` (DwarfStar only) takes
`mistralai/NemoChonk-Flash-422B-A24B-Preview`'s 2026-12-16 for the same
reason, and `Ergo` (DwarfStar only) takes `Amazon-FMR/Ergo`'s 2026-11-23.

**Families the tables don't name.** A family with no date that is not
superseded is modern: a user catalog family kodo does not ship, and every
`custom_*` entry (`base_llm` is `""`). A user catalog file in a shipped
family's directory is classified like that family, since the lookup is by
`base_llm`.

**Kept in step with the catalog.** `_validate_catalog` (§4.0) calls
`validate_family_eras` at import: every shipped family must have a date, and
every slug in either table must still be a shipped family. A missing date or
a stale slug stops kodo from starting, with a message naming the slugs, the
same way a stale thinking slug does (§4.5). So renaming a family directory
means editing `_eras.py` in the same commit.

**Classifying a new family** ([ADDING_A_LOCAL_LLM.md](ADDING_A_LOCAL_LLM.md)
§5a): add its base model's date, and decide with the maintainer whether it
supersedes an older family of the same lab line and size class; if so, add
the older slug to `SUPERSEDED_FAMILIES`. Then update the pinned list in
`test/test_local_registry_eras.py`.

**In kodo-vsix** (`LocalLlmsSection.tsx`, `splitLlmCards` in
`localLlmUtils.ts`) both sections use the same family grouping, model cards
and collapsed/expanded state. One filter box and the RAM/VRAM "Show all"
checkbox, both under the "Modern LLM quants" heading, apply to both sections,
and each section has its own empty-state text. The historical section is
hidden while no entry is historical. An entry without the field (a server
older than it) is modern.

### 4.1 Install / pause / resume / uninstall

All four are fire-and-forget: the handler replies immediately with
`local_llm.registry_state`, *then* kicks off (or signals) the transfer — there
is no byte-level progress event on the wire. kodo-vsix follows progress by
polling `manager-state.json` directly off disk instead; see
[LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) §11 for the full design and
*why* (no connection-broadcast infra needed, survives the requesting window
closing, works the same after a real server restart). Install/resume push
**one further** `local_llm.registry_state` on the same connection once the
background transfer actually finishes (success or failure), so the
`installed`/`installed_path` flip is reflected without a reconnect — see §11.

- **Install** (`local_llm.install {name}`, `hardcoded_hf`/`custom_hf` only) —
  `server/_app.py`'s `_handle_local_llm_install` fires
  `kodo.llms.llamacpp.get_local_model_manager(kodo_dir).download_model(entry.name,
  entry.repo_id, entry.filename)` on a worker thread, keyed by `entry.name`.
  Full design, including *why* this no longer goes through
  `huggingface_hub.hf_hub_download` for the byte transfer, in
  [LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md). Once the quant is
  installed, its family's MTP heads follow as a separate background download
  (§4.0a); so do resume and update.
- **Resume** (`local_llm.resume {name}`) — fires `resume_download(name)` for
  a model that already has a download record (paused, failed, or left
  `DOWNLOADING` by a server restart — see the reconciliation note below).
  Replies with a `local_llm_error` if there's no record to resume.
- **Pause** (`local_llm.pause {name}`) — `LocalModelManager.pause_download`;
  a no-op if nothing is currently transferring for that id.
- **Uninstall** (`local_llm.uninstall {name}`) — `LocalModelManager.uninstall`
  simply deletes the model's own subdirectory — downloads no longer go
  through HF's shared dedup blob cache at all, so there's no cache-eviction
  step any more. A no-op if not installed. Also the "cancel a download"
  action — pauses first, then deletes the partial files. Then deletes the
  family's MTP heads if no other quant of the family has a download record
  (§4.0a).
- **Remove** (`local_llm.remove {name}`) — removes a user's entry: deregisters
  a custom entry from `local-llm-registry.json`, or deletes the user catalog
  file of a `user_catalog` entry (§4.0 — an override reverts to the shipped
  entry). Rejected — before anything is touched, download included — for a
  shipped entry no user file overrides. Then, if the name has *any* download
  record (finished or partial — checked via `get_record`, not just "fully
  installed"), uninstalls it to avoid an orphaned partial GGUF, and re-judges
  the MTP heads (`prune_mtp_sidecars`). The entry goes first because it is
  the check that can refuse, and because a deleted family `mtp_sidecars.json`
  is what makes that family's downloaded heads stale.

The manager also supports split-GGUF multi-file downloads, mmproj companion
files, and per-call HF tokens. Split-GGUF downloads and per-call HF tokens
are exercised from the install/resume/update WS commands — the server
requests the active HF token from the extension before each download
(`hf_token.request`, WS_PROTOCOL.md §6.5). mmproj companion files are not
yet reachable from the UI.

A file left `DOWNLOADING` by a killed/crashed kodo-server is forced to
`PAUSED` the next time `LocalModelManager` is constructed for that models
directory (i.e. effectively "at the next kodo-server startup") — see
LOCAL_MODEL_MANAGER.md §11. The Local Inference Settings webview surfaces
this as a resumable download, same as one the user paused deliberately.

`~/.kodo/etc/local-llm-index.json` (the old flat `{name: path}` index) is
retired — superseded by `LocalModelManager`'s own `manager-state.json`,
scoped under the models directory itself rather than `etc/`.

### 4.1a Update checking and re-fetch

Every time the Local Inference Settings panel opens, kodo-vsix fires
`local_llm.check_updates {names}` (fire-and-forget, every installed
`hardcoded_hf`/`custom_hf` name) so the server can compare each model's
on-disk GGUF ETag against HuggingFace's current one
(`LocalModelManager.check_for_update` — metadata-only, no bytes downloaded)
and reply with `local_llm.updates_available {updatable}`. A non-empty result
shows a yellow banner and adds an **Update** button to each stale, installed
card. Clicking it disables the button and sends `local_llm.update {name}`,
which the server implements as a plain `uninstall` immediately followed by
the same `download_model` path `install` uses — i.e. exactly "click
Uninstall, wait, click Install," reusing those two existing manager calls
rather than a new atomic re-fetch. Full design (why ETag, why fire-and-forget,
why uninstall+reinstall instead of an in-place overwrite) is in
[LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) §12. The family's MTP heads
are not pruned between the two steps (§4.0a) and are not ETag-checked.

### 4.1b Retiring a model — the startup purge

A shipped catalog entry ships with kodo, so a kodo release can rename or drop
one (e.g. the Ornith 1.0 builds moved from `deepreinforce-ornith10-*` to
`ornith-ai-ornith10-*` when the publisher changed). Renaming or deleting a
user catalog file (§4.0) does the same thing by hand: the old name becomes
unknown, and the next start purges its settings **and its downloaded GGUF**. Nothing about that reaches
the user's disk on its own, and everything keyed by the old `entry.name`
survives the upgrade with no UI left to reach it:

- its `profiles`, `active_profiles` and `knob_selections` keys in
  `local-llm-registry.json` (all three are name-keyed, §4.6), and
- its downloaded GGUF plus the `manager-state.json` record pointing at it —
  tens of GB per model, since `LocalModelManager` has no notion of a registry
  and never expires anything on its own ([LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md)).

`purge_unknown_local_models(kodo_dir, keep=())` (`kodo/llms/llamacpp/_manager.py`)
deletes both, and runs **once per server start**, from `_start_background` in
`_app.py`, off the event loop (it `rmtree`s whole multi-GB directories). It is
the one layer that sees both sides: it asks
`prune_unknown_model_state(kodo_dir, installed_model_ids)`
(`kodo/llms/local_registry/`) to drop the stored settings and to judge the
manager's model ids against `get_local_registry`, then uninstalls every id
that came back. "Known" is the **merged** registry — a `custom_*` entry the
user added is as safe as a shipped one. MTP head records (`mtp-head:…`) are
never judged as models; after the model purge, `prune_mtp_sidecars` drops
every head no quant of its family needs any more (§4.0a), and those ids are
appended to the purge's return value.

Three deliberate exemptions:

- **`keep`** — the model of an already-adopted, still-running llama-server.
  Its GGUF is open, and Windows refuses to delete an open file; the next
  start that finds it idle purges it. `_start_background` passes the running
  model's name, so the purge is sequenced *after* the adoption block.
- **An unparseable `local-llm-registry.json`** — `_load_raw` cannot tell "no
  file yet" from "garbage" (both are `{}`), and on garbage every `custom_*`
  entry would look unknown, taking the user's own models and downloads with
  it. `prune_unknown_model_state` checks this first and then does nothing at
  all, purging neither settings nor files.
- **A user catalog file that failed to load** (§4.0) — that file may be the
  only definition of a model the user has downloaded, so a typo would
  otherwise cost them the GGUF. While `~/.kodo/local_llms/` holds any file
  that does not load (invalid JSON or shape, a name defined twice, a `.json`
  outside a model directory, an invalid `mtp_sidecars.json`),
  `prune_unknown_model_state` — and the MTP head pruning — likewise do
  nothing at all.

The mirror image of this — code-vs-code rather than code-vs-disk — is the
import-time check in `_catalog._validate_catalog()`, which fails the process
outright when a rename leaves a stale `base_llm` slug behind in the thinking
tables (§4.5).

### 4.2 llama-server binary override

A **global** setting, not a model — addresses the lack of CUDA support in
vanilla llama.cpp on Linux by letting a user point kodo at their own
`llama-server`-compatible build/script instead of the bundled binary, for
**every** local model (hardcoded and custom alike). Stored as
`llama_server_override_path` in the same `local-llm-registry.json` file
(`null` = no override, use the bundled binary).

`ensure_llama_running` (`kodo/llms/llamacpp/_manager.py`) checks the override
before falling back to `LlamaInstall.executable`; the CLI-argument-generation
logic in `LlamaServerConfig`/`LlamaServer.__build_command` is completely
unchanged either way — only the executable path differs. Set/cleared via
`llama_server_override.set {path}` / `llama_server_override.remove` (§7.6),
validated server-side (path must exist).

The Local Inference Settings webview (§6) surfaces this as a standalone
control — a label showing the current override path or "No override" plus
"Set llama.cpp override" / "Remove llama.cpp override" buttons — separate
from the model card grid, since it isn't itself a model.

### 4.2a Standalone llama-server and attaching to one by URL

Two headless-only paths reuse a registry entry without the kodo server
managing its llama-server ([HEADLESS.md](HEADLESS.md)).

- **`kodo-llama-server start --model ENTRY --port N`** launches the entry with
  `resolve_llama_launch(entry, kodo_dir)`, the launch resolution extracted out
  of `ensure_llama_running`. It covers the override binary, the active
  profile's args and the forced `--reasoning-budget`, so both paths launch
  with identical flags.
  - The GGUF comes from `find_installed_model_path`, which reads
    `manager-state.json` through `LocalModelManager.peek_model_path` and never
    constructs a manager, so an in-flight download is never flipped to
    `PAUSED`.
  - `LlamaServerConfig.runtime_file` / `log_file` / `alias` redirect the
    runtime record to `llama.cpp/standalone/<port>.json` (never the adopted
    `llama-server.json`), give it its own log, and pass `--alias ENTRY`.
    All three default to `None`/`""`, which keeps the kodo server's behavior
    unchanged.
- **`kodo-server --headless-sandbox … --llama-url URL`** sets
  `RemoteLlamaEndpoint` for the process. `LlamaPlugin` then streams from that
  URL for every local entry and never launches a server.
  - Unlike a `custom_server_url` entry, the model keeps its full registry
    identity: `base_llm` thinking family, the active profile's context window,
    and sampling.
  - `RemoteLlamaEndpoint.verify` checks the endpoint once per `(url, entry)`:
    the alias or GGUF file name, and a per-slot `n_ctx` no smaller than the
    registry's window divided by `--parallel`.

### 4.3 Hardware detection (`detected_vram_gb`, `detected_ram_gb`)

`kodo/llms/_hardware.py`'s `detect_vram_gb()` and `detect_ram_gb()` are
best-effort local GPU VRAM / system RAM detection, computed fresh on every
`hello.ack` **and** every `local_llm.registry_state` event (both go through
`_local_registry_payload()` now) and sent as the top-level `detected_vram_gb`
/ `detected_ram_gb` fields — see WS_PROTOCOL.md §4.1 for the wire shape.
Together they express "total memory available for a GPU+CPU-offloaded
model" — see §4.4 for how kodo-vsix sums them for the hardware-warning
comparison.

Detection strategy, by platform:

- **macOS**: `detect_vram_gb()` reports total system RAM via
  `psutil.virtual_memory().total`, treated as VRAM-equivalent — Apple
  Silicon shares one unified memory pool between CPU and GPU, so there's no
  separate VRAM figure to query. `detect_ram_gb()` always returns `None` on
  macOS: a separate RAM figure would just double-count the same physical
  memory `detect_vram_gb()` already reports in full.
- **Windows/Linux**: `detect_vram_gb()` sums VRAM across every NVIDIA GPU
  visible to the driver, via `pynvml` (`nvmlDeviceGetMemoryInfo(handle).total`
  per device). **AMD GPUs are not detected** — out of scope for now; an
  AMD-only machine reports `null` for VRAM even with a discrete GPU present.
  `detect_ram_gb()` reports total system RAM via
  `psutil.virtual_memory().total`, independent of any GPU detection.

Both raw byte totals are normalized to the nearest tier in a fixed ascending
list (4, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48, 64, 80, 96, 128, 192, 256 GB)
— real hardware rarely reports an exact round number (e.g. a "24GB" card
shows ~23.99 GiB), so nearest-tier snapping gives a clean, stable figure.
Above the top tier (e.g. multi-GPU rigs, or a large-RAM workstation) each
rounds to the nearest 32 GB instead of clamping. Either returns `None` (→
wire `null`) if nothing could be detected: no supported GPU, no driver, or
the detection library isn't installed/importable — every failure mode is
caught and swallowed, since this must never block the `hello` handshake.

### 4.4 kodo-vsix wire shape and the download-progress polling design

`_local_registry_payload()` (`server/_app.py`) sends every `LocalLLMEntry`
field kodo-vsix needs — `name`, `kind`, `description`, `repo_id`, `filename`,
`path`, `url`, `installed`, `installed_path`, `base_llm`, `quant_author`,
`quant_type`, `size_hint`, `gpu_tip`, `mac_tip`, `min_memory`, `memory`,
`llm_author`, `license_name`, `license_url`, `llamacpp_version`,
`context_window` — plus the derived `user_catalog` (§4.0) and `historical`
(§4.0d: the entry's family is superseded or released before the cutoff, so
kodo-vsix lists it under "Historical LLM quants"), plus
top-level `llama_server_override_path`, `detected_vram_gb`,
`detected_ram_gb`, and `thinking_families` (§4.5). `installed_path` is new: the absolute path to the
installed file(s) (`LocalModelManager.get_model_path()` for
`hardcoded_hf`/`custom_hf`, `entry.path` for `custom_file`, `null` for
`custom_server_url` or anything not installed) — it's what "Show me local
files" in the Local Inference Settings webview reveals via VS Code's
`revealFileInOS` command, entirely client-side (no extra WS round trip).

kodo-vsix sums `detected_vram_gb` + `detected_ram_gb` (nulls treated as `0`
in the sum, but if *both* are `null` the comparison is skipped entirely —
"unknown — don't warn") and compares that total against each entry's
`min_memory`/`memory` (both GB, same combined-memory units, both `0` meaning
"unknown — don't warn"): below `min_memory` is a red "won't run" warning;
below `memory` (and not already red) is a yellow "may not perform well at
large contexts" warning. When `min_memory == memory` only the red case can
ever fire — meeting the minimum already means meeting the recommendation
too, so there is no separate yellow branch to special-case. On macOS,
`detected_ram_gb` is always `null` (see §4.3), so the sum degrades to
`detected_vram_gb` alone — the single unified-memory figure Apple Silicon
already reports in full.

kodo-vsix runs an analogous check against `llamacpp_version`: it parses the
numeric suffix off the installed llama.cpp build (`llamaCpp.installedVersion`
in webview state, a `"b<N>"` string sourced from `hello.ack`'s
`llama_version`/kept current via `llamacpp.version_info.ack`, §7.6 in
WS_PROTOCOL.md) and compares it against the entry's `llamacpp_version` (`0`
means "any version works — don't warn", same convention as `min_memory`/
`memory`). If the installed build is older, the card shows a red
"llama.cpp update required" warning — same visual treatment as the
`min_memory` red case, but a distinct check: a machine can have plenty of
RAM/VRAM for a model and still be unable to run it because the installed
llama.cpp predates support for that model's architecture/quantization.
`llm_author` carries no warning logic — it's display-only metadata (the org
that produced the base model, e.g. `"Alibaba Cloud"`).

**Available-quants visibility filter.** Independent of the pre-launch gate
below, the "Local Inference" tab's "Modern LLM quants" and "Historical LLM
quants" lists (`LocalLlmsSection.tsx`, §4.0d; one list called "Available
local LLM quants" before 2026-12-13) hide any entry with a red or yellow `ramWarning`
(the same rule as above — `llamacppVersionWarning` is *not* checked here,
this filter is scoped to RAM/VRAM only) unless the entry is already
`installed`; installed entries always show, regardless of warning status.
This is opt-out: a "Show all LLM quants including those that will not run on
this system due to insufficient RAM/VRAM" checkbox just above the list
defaults to unchecked (i.e. the filtered view, on cold start) and is backed
by a new `showAllLocalLlmQuants: boolean` field on `UiSettings`
(`src/settings-panel/types.ts`), persisted the same way
`pinnedLocalModels`/`dismissedLocalLaunchWarnings` are (below) — same
`~/.kodo/etc/ui-settings.json` file, same `set_ui_settings`
`KodoSettingsMessage` round trip, no new WS message. Toggling it re-filters
the `base_llm` grouping live; a group left with zero visible entries is
omitted entirely rather than shown with a "(0)" count.

**Text filter boxes.** The quant lists ("Modern LLM quants" and "Historical
LLM quants" share one box, under the modern heading) and the collapsible
"Installed" group above them each have their own filter box. Both
are UI-only: the query is Preact component state in `LocalLlmsSection.tsx`,
never sent to the host, never persisted in `UiSettings`, and reset whenever
the settings panel is reopened. A filter is inactive (everything shown)
until it holds at least 3 characters after trimming
(`LLM_FILTER_MIN_CHARS`); once active, `matchesLlmFilter` in
`localLlmUtils.ts` keeps an entry when the query is a case-insensitive
substring of its displayed quant name (`description`, falling back to
`name`, exactly as the card title does), its `repo_id`, **or** its
`base_llm` (the group title). A `base_llm` hit keeps every quant of that
family, so "Gemma4" keeps all quants of both `Gemma4-26B-A4B` and
`Gemma4-31B`. In the
two quant lists the text filter applies on top of the RAM/VRAM filter above
and groups with no match are omitted. Surviving groups keep their
collapsed/expanded state (collapsed by default) and stay togglable while
filtering; each group header reads "(matched of total)", e.g. "(3 of 7)",
where total is the group's size under the RAM/VRAM filter alone, or just
"(7)" when every entry matched. The "Installed" header's count follows the
same rule.

**Pre-launch confirmation gate.** Unlike this section's older text below
might suggest, these two entry-level warnings are no longer purely
inline/non-blocking: `localLaunchWarnings(entry, detectedVramGb,
detectedRamGb, installedLlamaCppVersion, isMac)` (`src/llm-registry-types.ts`)
is a second, extension-host-importable copy of the same two rules
(duplicated, not shared, since `ramWarning`/`llamacppVersionWarning` above
live in the webview-only `settings-webview/localLlmUtils.ts` — keep both in
sync by hand) *plus* a third, platform-compatibility rule (§4.6b) that has
no webview-inline equivalent above since it isn't hardware-detection-based,
consumed by `confirmLocalLlamaLaunch(openSettings)`
(`src/extension/local-llm-registry.ts`). That gate fires before llama-server
actually launches — from the sidebar's explicit ▶ Start/↺ Restart llama.cpp
button (`startLlamaCpp`, `src/extension/llamacpp.ts`), and again from
`SessionController._submitPrompt` (`src/session/controller.ts`, via the
injected `SessionDeps.confirmLocalLaunch`) right before a local-mode prompt
send that would trigger the engine's automatic launch (i.e. local mode and
the running server, if any, isn't already serving the active model).

If the active model had a `'platform'` warning (§4.6b — none of its flavors
are compatible with this host), the gate shows a plain OK-only error
(`vscode.window.showErrorMessage`, no "Start anyway") and unconditionally
cancels — checked first, *before* consulting `dismissedLocalLaunchWarnings`
below, since a platform mismatch isn't something "don't ask again" (meant
for memory/version risk the user is willing to take) can paper over. This
is also the one warning kind kodo's own `ensure_llama_running` independently
refuses on server-side (§4.6b) — defense in depth for a caller that reaches
`llama.start`/an auto-launch without going through this gate.

Otherwise, if the active model has any outstanding memory/version warning
(red *or* yellow), a native modal lists every one and offers "Start
anyway", "Start anyway, don't ask again for this model", an implicit Cancel
(Escape/dismiss), and — only when a `llamacpp_version` warning is present —
"Update llama.cpp…", which opens Kōdo Settings' Local Inference tab
(`vscode.commands.executeCommand('kodo.openSettings', 'local-inference')`
from the session path, to dodge a circular import; a direct `openKodoSettings`
call from the sidebar-button path) instead of starting. Like §4.6a's
per-flavor gate (removed, §4.6b), the memory/version half of this is a client-side UX
gate only — nothing server-side blocks a launch on those two fields either
(unlike the platform check, which kodo also enforces itself).

**"Don't ask again."** Choosing that button calls
`dismissLocalLaunchWarnings(entry.name)` (`src/extension/settings-io.ts`),
which appends the registry entry's `name` to a new
`dismissedLocalLaunchWarnings: string[]` field in `UiSettings`
(`src/settings-panel/types.ts`), persisted in the same kodo-vsix-only
`~/.kodo/etc/ui-settings.json` file `pinnedLocalModels` lives in (§4.4's wire
shape is unaffected — this never touches the server). `confirmLocalLlamaLaunch`
checks this list *before* computing any warnings, so once a quant is on it,
every future launch attempt for that exact `name` skips the dialog entirely,
regardless of which warnings apply at that later time (a newer, different
warning does not re-arm the dialog). This is deliberately **one-way**: there
is no button, setting, or command that removes a name from the list once
added — an advanced user can only do so by hand-editing the JSON file. VS
Code's native modal dialog (`showWarningMessage`) has no checkbox widget,
so "don't ask again" is expressed as an extra button choice, not a literal
checkbox next to "Start anyway" — consistent with every other confirmation
dialog in kodo-vsix, all of which are native modals.

**Download progress is not part of this payload** — see
[LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) §11. kodo-vsix polls
`manager-state.json` directly off disk once a second instead, independent of
the WS connection.

**Display convention: `name` is never shown to the user, `description` always is.** For a `hardcoded_hf` entry, `name` is an internal registry-key slug (e.g. `unsloth-qwen36-27b-q8-k-xl`); `description` is the human-readable label (e.g. "Qwen 3.6 27B UD-Q8_K_XL by Unsloth"). Every kodo-vsix surface that lists local models — the sidebar model-picker cards, the Local Inference Settings model cards, the "running: …" status line, the Configure and Manage-profiles modal titles, and download-progress rows — titles itself off `entry.description`, falling back to `entry.name` only where `description` can legitimately be empty (a `custom_*` kind entry, where `name` is whatever display text the user typed when adding it, per §4). `name` still flows through the wire/DOM as a plain identifier (dataset keys, radio values, postMessage payload fields) — that's fine; the rule is only about user-visible text.

The cards themselves live in the sidebar's one scrolling band; the layout around them — what stays pinned above and below, and why the flex rules are what they are — is §7.

Each sidebar model-picker card also shows two meta lines below its title: `Quant: <entry.quant_type>` (falling back to `"—"` for a `custom_*` entry, which never has one — see above) and `Context: <resolved size>`. The context figure is **not** `entry.context_window` verbatim — it's resolved the same way `resolve_context_window` resolves it server-side (§4.6), just computed client-side against the card's *currently selected* profile: `resolveContextSize(entry, args)` in `llm-registry-types.ts` calls `llamaArgsContextSize(args)` (mirroring `LlmProfile.get_context_size()` — scans for `--ctx-size`/`-c`) and falls back to `entry.context_window` when that's absent or `0` (including the base args' `--ctx-size: "0"` "use the GGUF's own trained length" sentinel). The args come from the *selected* profile: a user-defined profile's own `llama_args`, or the server-computed `default_profile_args` for the Default profile — which is why the picker recomputes the line on `change` without a server round trip. `sidebar-provider.ts`'s webview script can't import that TS module directly (it's a plain string-embedded `<script>`, not a bundled module — see §4.4's `_local_registry_payload` note), so it carries its own inline JS copy of the same functions; keep them in sync by hand if either side's resolution rule changes.

Each card also shows a ⚠ warning icon to the left of the pin/favorite star whenever `localLaunchWarnings` (this section, "Pre-launch confirmation gate" above) returns anything non-empty for that entry — red if any warning is `level: 'red'`, otherwise yellow; hovering it lists every outstanding warning's `text` (native `title` attribute, one line per warning). Unlike the Context-line functions above, this one is **not** duplicated as inline webview JS: `SidebarProvider._computeLocalWarnings` (`src/sidebar-provider.ts`) calls the real `localLaunchWarnings` on the extension-host side — it can, since it's plain TS, not a webview script — and ships the per-entry result as a new top-level `localWarnings: Record<name, LocalLaunchWarning[]>` field alongside every `update` postMessage (computed fresh from the post-merge state each time, not cached in `SidebarState`/`ui-settings.json`). The webview script just looks up `localWarnings[model.name]` and renders/skips the icon — no independent copy of the memory/version warning rules to keep in sync here, unlike the Context-line and confirm-dialog cases. There is no per-configuration compatibility filter any more (§4.6b).

### 4.5 Thinking-tier families

Some `base_llm` families support a controllable "thinking budget" — how much
of the model's reasoning/`<think>` output llama-server is allowed to produce
before it must answer. Six mechanisms exist (the count said four until
2026-12-13, already stale after `qwen4_reasoning_effort` landed), keyed off
`base_llm` (never `entry.name`, so every quant of a base model shares one
setting):

- **`qwen_reasoning_budget`** (6 tiers: `minimal`, `low`, `medium`, `high`,
  `huge`, `unlimited`) — `Qwen36-27B`, `Qwen36-35B-A3B`, `Qwen35-9B`,
  `Gemma4-26B-A4B`, `Gemma4-31B`, `Ornith15-122B`, `Ornith15-35B-A3B`, `Ornith15-9B`,
  `Ornith10-35B-A3B`, `Ornith10-9B`, `Qwen38-27B`,
  `Laguna-S-2.1`, `Laguna-XS-2.1`, `Nanbeige4.2-3B`, `Nanbeige4.3-3B`,
  `Nanbeige4.3-33B`, `Nemotron35-30B-A3B`,
  `Ling-3.0-Flash`, `Granite-4.2-30B`, `Granite-4.2-8B`, `Qwen38-9B-Distill`,
  `Qwen38-35B-A3B-Distill`
  (`QWEN_REASONING_BUDGET_FAMILY` in `kodo/llms/local_registry/`; notably
  **not** `Qwen3-Coder-Next-80B`, which despite the name shares no thinking
  mechanism with the rest of the Qwen lineup — it has no thinking family at
  all, same as any `custom_*` registry entry).
  `ensure_llama_running` (`kodo/llms/llamacpp/_manager.py`) launches these
  with `--reasoning-budget -1 --reasoning-budget-message "<REASONING_BUDGET_MESSAGE>"`.
  The CLI value must be exactly `-1` — llama.cpp only honors a per-request
  override when the launch-time budget is unrestricted; any other explicit
  CLI value locks the budget and per-request overrides are silently ignored.
  Both flags are **force-assigned**, never merely defaulted: no profile may
  set either one itself (`RESERVED_LLAMA_ARGS`, §4.6) — `add_profile`/
  `update_profile` strip them from user-supplied `llama_args` before
  a profile is ever persisted, and no knob writes them at all;
  `ensure_llama_running` re-asserts the
  correct values at launch regardless, as a second line of defense.
  Each chat request then sets the effective budget via a **top-level**
  `thinking_budget_tokens` field (`0` immediate end / `N>0` token budget —
  see `QWEN_TIER_TOKEN_BUDGETS` for the per-tier `N`; `-1` no limit for
  `unlimited`, which sends no `max_tokens` either — doc/LOCAL_INFERENCE.md
  §2a). Default tier is `high`.
  `Qwen35-9B` additionally needs
  `chat_template_kwargs: {"enable_thinking": true}` on every request, since
  its chat template has thinking off by default (the other family
  members think by default). Per-request `max_tokens` is no longer a flat
  constant either: `_build_thinking_extra_body` (`_llama.py`) sizes it as the
  resolved tier's budget plus a fixed 8192-token headroom
  (`_QWEN_MAX_TOKENS_HEADROOM`), so the model always has room left, even at
  the tier's full budget, for llama.cpp to print
  `--reasoning-budget-message` and still answer — a tier whose budget reached
  the old flat cap (as `high` already did) left no such room, and the
  exhaustion message could never print at all. `unlimited` gets neither a
  budget nor a `max_tokens`. See doc/LOCAL_INFERENCE.md §2a for the full
  mechanism.
- **`gpt_oss_reasoning_effort`** (3 tiers: `low`, `medium`, `high`) —
  `GPT-OSS-120B`, `GPT-OSS-20B` (`GPT_OSS_REASONING_EFFORT_FAMILY`). No
  launch-time flags. Each request sets a **nested**
  `chat_template_kwargs: {"reasoning_effort": "<tier>"}` — not a top-level
  field. Default tier is `medium` (the model's own native default).
- **`qwen4exp_reasoning_effort`** (3 tiers: `low`, `medium`, `xhigh`) —
  `Qwen38-Flash-Next` (`QWEN4EXP_REASONING_EFFORT_FAMILY`). Mechanically
  identical to `gpt_oss_reasoning_effort` — no launch-time flags, the same
  nested `chat_template_kwargs: {"reasoning_effort": "<tier>"}` per request,
  and `_build_thinking_extra_body` returns both from the same branch — but a
  **separate family**, because the two tier *vocabularies* are disjoint at
  the top: Qwen3.8-Flash-Next's chat template accepts only
  `low`/`medium`/`xhigh` and raises a Jinja exception on GPT-OSS's `high`, so
  one shared 3-tier list would send an invalid value to one model or the
  other. Default tier is `xhigh`, which is also what the template itself
  falls back to when the field is absent. The model thinks by default, so —
  unlike `Qwen35-9B` in the budget family — it needs no
  `chat_template_kwargs.enable_thinking` alongside it. It is deliberately
  **not** in `QWEN_REASONING_BUDGET_FAMILY`: a token budget and a graded
  effort are two different controls, and only one thinking control is
  exposed per model.

- **`qwen4_reasoning_effort`** (4 tiers: `off`, `low`, `high`, `xhigh`) —
  `Qwen4-35B-A3B` (`QWEN4_REASONING_EFFORT_FAMILY`, 2026-12-07). The same
  `reasoning_effort` kwarg and `qwen4exp` architecture as the family above,
  but Qwen4's chat template accepts exactly `xhigh`/`high`/`low`/`off` and
  raises on Flash-Next's `medium`, so the two can't share a list. Default
  `high`, the template's own fallback. It is the only local family with an
  **`off` tier** (`QWEN4_THINKING_OFF_TIER`), and `off` needs one extra
  field: llama-server always passes `enable_thinking=true` to the template,
  which rejects that next to `reasoning_effort="off"` (HTTP 500,
  ggml-org/llama.cpp#33743, fix PR #33760 open). So for `off`,
  `_build_thinking_extra_body` sends `{"reasoning_effort": "off",
  "enable_thinking": false}`, which works before and after the fix.

- **`inkling_reasoning_effort`** (4 tiers: `low`, `medium`, `high`, `max`) —
  `Inkling-2-Mini` (`INKLING_REASONING_EFFORT_FAMILY`, 2026-12-13). The same
  nested `chat_template_kwargs: {"reasoning_effort": "<tier>"}` per request,
  no launch-time flags, `_DEFAULT_MAX_TOKENS`. Inkling's template maps
  `none`/`minimal`/`low`/`medium`/`high`/`xhigh`/`max` onto a 0.0..0.99
  "Thinking effort level" and raises on any other string. kodo offers four:
  `none`/`minimal` are left out because the card says the minimum doesn't
  disable reasoning, and `xhigh` because it renders the same 0.99 as `max`,
  the name llama.cpp's capability probe keeps as canonical. Default `high`
  (0.9), the template's own fallback, which is why it can't join
  `gpt_oss_reasoning_effort` (default `medium`, no 0.99 level). The template
  never reads `enable_thinking`, so no tier needs an extra field. It is not in
  the budget family because `--reasoning-budget` re-arms on each of the
  several thinking blocks this model emits (ggml-org/llama.cpp#32836). See
  `catalog/Inkling-2-Mini/README.md`.

- **The DwarfStar families** (since 2026-12-20 one row each in
  `DS4_THINKING_FAMILIES`, a `Ds4ThinkingFamily` with members, tiers, default
  and the `reasoning_effort` value each tier sends). They share one request
  format, the top-level `reasoning_effort` with no `max_tokens`, and
  `_build_thinking_extra_body` has one branch for all of them; each model gets
  its own row because ds4 renders the levels differently per model
  (doc/DS4_BACKEND.md D26, §6). A new DwarfStar family is a new row plus its
  kodo-vsix labels.

- **`ds4_reasoning_effort`** (4 tiers: `off`, `low`, `high`, `max`) —
  `DeepSeek-V4.1-Flash-1214` (`DS4_REASONING_EFFORT_FAMILY`, 2026-12-19), the
  first family served by DwarfStar instead of llama-server
  (doc/DS4_BACKEND.md). There is no chat template: ds4-server renders the
  prompt itself and reads the request's **top-level** `reasoning_effort`, so
  `_build_thinking_extra_body` sends `{"reasoning_effort": "<tier>"}` (`off`
  as `"none"`) and no `max_tokens` at all (ds4 bounds a reply by its context,
  and DeepSeek asks for at least 256K of output room). ds4 maps `low` to 50,
  `high` (the default) to 75 and `max` to 100, at any context size. The family
  keys a request *format*, not just a vocabulary, so a llama.cpp entry of the
  same model would need its own slug. See
  `catalog/DeepSeek-V4.1-Flash-1214/README.md`.

- **`ds4_qwen38_reasoning_effort`** (4 tiers: `off`, `low`, `medium`,
  `xhigh`) — `Qwen38-Flash-Next-DwarfStar`
  (`DS4_QWEN38_REASONING_EFFORT_FAMILY`, 2026-12-20), Qwen3.8-Flash-Next on
  DwarfStar. Sent as `none`/`low`/`medium`/`xhigh`. ds4 renders `low` as
  "Reasoning effort is set to low", `medium` as no effort line (the model's
  medium), and `high`, `xhigh` and `max` all as "set to xhigh", so the tiers
  are the three levels of the model's own ladder plus `off`. Default `xhigh`,
  the model's default; kodo-vsix shows it as High, like
  `qwen4exp_reasoning_effort`. Not that family: the llama.cpp entries of the
  same model ride `chat_template_kwargs`, cap `max_tokens` at 8192 and have no
  `off`. See `catalog/Qwen38-Flash-Next-DwarfStar/README.md`.

- **`ds4_glm_reasoning_effort`** (3 tiers: `off`, `high`, `max`) —
  `GLM-5.3-Flash` (`DS4_GLM_REASONING_EFFORT_FAMILY`, 2026-12-20),
  GLM-5.3-Flash on DwarfStar. Sent as `none`/`high`/`max`. ds4 renders `low`,
  `medium` and `high` all as "Reasoning Effort: High" and `max` as
  "Reasoning Effort: Max", so a `low` tier would repeat `high`. Default
  `high`, ds4-server's own default (the card defaults to `max`). ds4 runs
  `max` as `high` below `--ctx` 393216 on GLM, so `ds4-context-glm53` offers
  384K and kodo-vsix's `max` description says so. See
  `catalog/GLM-5.3-Flash/README.md`.

- **`ds4_mistral5_reasoning_effort`** (4 tiers: `off`, `low`, `high`, `max`)
  — `Mistral-5-Flash-Preview` (`DS4_MISTRAL5_REASONING_EFFORT_FAMILY`,
  2026-12-20), Mistral 5 Flash Preview on DwarfStar. Sent as
  `none`/`low`/`high`/`max`. ds4 writes Mistral's Tekken `[MODEL_SETTINGS]`
  block as `low`, `high` or `max` (`medium` renders as `high`) and ends the
  prompt with `[THINK]`; `none` writes neither, which omits the request but
  doesn't stop the model reasoning. Default `high`, the card's and
  ds4-server's. No context threshold for `max` (ds4 exempts Mistral 5). The
  same tiers as `ds4_reasoning_effort`, kept a separate family so kodo-vsix
  can describe Mistral's levels. See
  `catalog/Mistral-5-Flash-Preview/README.md`.

- **`ds4_ergo_reasoning`** (2 tiers: `off`, `on`) — `Ergo`
  (`DS4_ERGO_REASONING_FAMILY`, 2026-12-20), Amazon Ergo on DwarfStar's
  `ergo` build. Sent as `none`/`high`. ds4 writes no effort text for Ergo:
  every enabled level ends the prompt with `<ctrl1>` (reasoning), and `none`
  adds `<ctrl2>` (an empty reasoning block), so there is nothing between on
  and off to offer. Default `on` (the card: Ergo "always reasons"; `high` is
  also ds4-server's default). See `catalog/Ergo/README.md`.

- **`muse_glimmer_reasoning_strength`** (4 tiers: `low`, `medium`, `high`,
  `xhigh`) — `MuseGlimmer-30B` (`MUSE_GLIMMER_REASONING_STRENGTH_FAMILY`).
  The same per-request template-argument mechanism as the two effort
  families — no launch-time flags, `_DEFAULT_MAX_TOKENS` — but under a
  different **field name**: each request sends
  `chat_template_kwargs: {"reasoning_strength": "<tier>"}`. The Jinja
  template embedded in the GGUF reads `reasoning_strength` and renders it as
  the `Reasoning strength: <value>.` system-prompt line the model card
  documents; llama.cpp does not map OpenAI's `reasoning_effort` onto it, so
  that spelling would be silently ignored and the model would stay at the
  template default. `_build_thinking_extra_body` picks the field name per
  family from `_TIER_TEMPLATE_KWARG` (`_llama.py`). Default tier is `high`,
  the template's own fallback. Needs llama.cpp ≥ b10353 (Meta's own llama.cpp
  guide), which the catalog's b10549 pin already exceeds.

  **Update 2026-10-05:** until this date `MuseGlimmer-30B` was deliberately in
  none of the families, on the premise that the model "ships no chat
  template" and so the system-prompt line would need a new
  system-prompt-injection mechanism, blocked further on the open llama.cpp PR
  #27475. Reading the GGUF header disproved the premise — Unsloth's GGUF
  embeds a template that renders the line itself from the
  `reasoning_strength` kwarg (default `high`) — and #27475 turned out to
  matter only for a per-request *token* cap (`reasoning_budget_tokens`), which
  this family does not use.

`K2-Horizon-32B` is in **no** family (2026-10-11), although its template
takes the same nested `reasoning_effort` with GPT-OSS's `low`/`medium`/`high`
vocabulary. Its card asks for `high` always, the template already defaults
to `high`, and on current llama.cpp `medium`/`low` leave the answer and tool
calls in `reasoning_content` (ggml-org/llama.cpp#30246, fix PR #30335 open).
Joining `gpt_oss_reasoning_effort` would also start it at that family's
`medium` default. See `catalog/K2-Horizon-32B/README.md`.

Further families exist that are *not* local and therefore not in
`local_registry/` at all — **one per cloud vendor**. See §4.5a.

`kodo.llms.local_thinking_family(base_llm)` /
`local_thinking_tiers(base_llm)` / `local_thinking_default_tier(base_llm)`
(all in `local_registry/`) are the single source of truth for both the
launch-time flag injection and the per-request field construction — adding a
model to a family is a one-line change to the relevant `frozenset`, never a
per-quant `llama_args` edit.

Because those `frozenset`s (and `QWEN_TIER_TOKEN_BUDGETS`) are keyed by
`base_llm` **strings**, a slug that no catalog entry carries any more matches
nothing and silently strips that family's thinking tiers — the model keeps
working, just with the thinking control gone. Nothing at runtime can tell
that apart from a model that legitimately has no family
(`Qwen3-Coder-Next-80B`, every `custom_*` entry), so
`_catalog._validate_catalog()` checks it at **import time** instead: every
slug named in `_thinking.py` must belong to some **shipped** catalog entry
(`_HARDCODED_LOCAL_MODELS`), or kodo fails to start with the stale slug named.
Renaming a model family (its `catalog/<base_llm>/` directory) therefore means
editing `_thinking.py` in the same commit. User catalog files are not held to
this check; a user-only family whose `base_llm` no table names simply has no
thinking tiers. (The disk-side counterpart — the user's stored settings and downloads
for that old name — is the startup purge, §4.1b.)

The **current selection** is **not** a settings.json key — unlike
`models.local`/`models.cloud`, thinking level is a **per-session** value
(`SessionState.thinking_level`, doc/SESSIONS.md), tracked by the engine and
set via `thinking_level.set` (WS_PROTOCOL.md §7.4e) or seeded automatically
per session (new-session family default, or an explicit `hello` seed —
WS_PROTOCOL.md §4.1). The **available families/tiers**, being registry data
the server already owns, are pushed to kodo-vsix via
`_local_registry_payload()`'s `thinking_families` key — `base_llm ->
{family, tiers, default}` — on every `hello.ack` and
`local_llm.registry_state` event, so kodo-vsix never needs a second
hardcoded copy of family membership, and can compute the next tier to
request when the user clicks the thinking-level control. `LlamaPlugin.
__raw_stream` (`kodo/llms/llamacpp/_llama.py`) resolves the active request's
`base_llm` from the registry and calls `_build_thinking_extra_body(base_llm,
override_tier=thinking_level)`, where `thinking_level` is the caller-supplied
tier for this call — the engine passes the session's `thinking_level` on
every turn — falling back to the family default when absent or
invalid for `base_llm`. Entries with no thinking family (`base_llm == ""`,
or a hardcoded model outside both families) get no `extra_body` at all — no
behavior change.

### 4.5a Thinking tiers — cloud vendors

Every cloud vendor has a thinking-tier family of its own, keyed by a synthetic
`base_llm` that is simply **the vendor key** (`"anthropic"`, `"openai"`,
`"meta"`, `"google"`, `"alibaba"`, `"deepseek"`, `"kimi"`, `"openrouter"`,
`"bedrock"` — none of them a real local registry entry). They ride every piece of machinery
described in §4.5 — the `thinking_families` payload, `thinking_level.set`, the
per-session `SessionState.thinking_level` — identically to the two local
families; the only structural differences are that their tier tables live in
**`kodo/llms/_cloud_thinking.py`** (`CLOUD_THINKING_FAMILIES`, built on first
access from each catalog vendor's `CATALOG_SOURCE.thinking_family` — defined
in `kodo/llms/<vendor>/_catalog_table.py` — plus OpenRouter's and Bedrock's
own entries) instead of `local_registry/`, and that they are added to the
payload unconditionally rather than derived from an installed-model registry.

| vendor | family | tiers | default | request shape |
| --- | --- | --- | --- | --- |
| `anthropic` | `anthropic_effort` | low, medium, high, xhigh, max | `high` | `output_config.effort` (adaptive models, tiers from the Models API's `capabilities.effort`) **or** `thinking.budget_tokens` (models that accept budget thinking, Opus/Sonnet 4.6 included) |
| `openai` | `openai_reasoning_effort` | low, medium, high, xhigh, max | `medium` | Responses API `reasoning.effort` |
| `meta` | `meta_reasoning_effort` | minimal, low, medium, high, xhigh, max | `high` | Responses API `reasoning.effort` (`max` only on the models that accept it) |
| `google` | `google_thinking_level` | minimal, low, medium, high, xhigh | `medium` | Chat Completions `reasoning_effort` (Google maps it onto Gemini's thinking levels; `xhigh` on Gemini 4 Neon/Hydrogen only, `minimal` not on Gemini 4 or 3.8 Flash) |
| `alibaba` | `alibaba_reasoning_effort` | low, medium, high, xhigh | `high` | `extra_body.reasoning_effort`, alongside the always-on `enable_thinking`; models without documented values get none |
| `deepseek` | `deepseek_reasoning_effort` | low, high, max | `high` | top-level `reasoning_effort`, alongside `extra_body.thinking.type`, clamped to each model's API-listed `effort.supported_levels`; omitted for a model that lists none |
| `kimi` | `kimi_reasoning_effort` | low, high, max | `max` | top-level `reasoning_effort` for models whose API entry reports `reasoning_efforts` (the K3 series); `extra_body.thinking.type: "enabled"` for the rest — see §3 |
| `openrouter` | `openrouter_reasoning_effort` | low, medium, high, max | `medium` | `reasoning.effort`, clamped per model to its `supported_efforts` — see §3a |
| `bedrock` | `bedrock_effort` | low, medium, high, xhigh, max | `high` | per model from Kōdo's Bedrock table: adaptive effort or a thinking budget (Claude), `reasoningConfig` (Nova 2), `reasoning_effort` (GLM 5.x); nothing for other models — see §3b |

Four rules explain every entry in that table:

1. **Tier slugs are the vendor's own API vocabulary, never a normalised kōdo
   scale.** That is why the lists differ: Google's ladder has no `max` and
   reasoning cannot be disabled on it at all; DeepSeek's and Kimi's have no
   `medium` (DeepSeek folds `medium`/`xhigh` into `high` server-side, so
   offering them would be a UI lie); Alibaba's has no `minimal` or `max`;
   Meta's starts at `minimal`. What the user picks is exactly what
   goes on the wire, so a tier can never mean one thing in the UI and another
   at the provider.
2. **Defaults are each vendor's own documented API default** for its
   flagship model, so a session that never touches the control sends what
   that model would do without the parameter (`anthropic`'s `high` is its
   flagship Fable 5.2's API default). Where a vendor's models default
   differently the session default still follows the flagship: Opus 5.5 and
   Haiku 5.5 default to `medium`, which their catalog `thinking_default`
   records for display only: the session tier starts at the family default
   `high` and is clamped per model, so a session that never touches the
   control sends `high` to Opus 5.5 and Haiku 5.5, one level above their API
   default. `meta`'s `high` is Muse Spark's documented default, while Muse
   Wonder and Muse Ember default to `max` but are sent `high` too. Meta's
   session default moved from `medium` (what its plugin used to send) to
   `high` with the fetched catalog, so an untouched Meta session now reasons
   more.
3. **Tier sets are vendor-scoped, never model-scoped.** One session talks to
   several of a vendor's models within a single turn — each agent capability
   tier resolves its own `model_id` (`_resolve_model_key`) — so a per-model
   tier list could not describe "this session's thinking level" at all. Where
   a vendor's models disagree, each catalog model's own `thinking_tiers`
   clamp the session tier (`CloudCatalogView.request_tier`: the highest
   supported tier below it, else the lowest above it, none for a model with
   no tiers — doc/CLOUD_CATALOG.md §7), and the **plugin** picks the request
   shape from the model's catalog `hints`: `ClaudePlugin` translates one tier
   into whichever of the two Claude request shapes the model's
   `thinking_mode` hint names (and sizes `max_tokens` to match, since
   `budget_tokens` must stay below it and a truncated turn trips the
   watchdog), `KimiPlugin` sends no tier to a model whose catalog
   `thinking_tiers` are empty (the deprecated K2 models), `MusePlugin` clamps
   `max` to `xhigh` on Muse Spark 1.2/1.1 and on `muse-spark-1.3-contributor`,
   `QwenPlugin` sends no tier to the Qwen models whose `reasoning_effort`
   values Alibaba does not document (and sends the rest every tier as is,
   leaving it to Alibaba's documented mapping: Qwen4 runs `medium` as `high`,
   Qwen3.8 runs `high` as `xhigh`), and `BedrockPlugin` sends the effort
   only to the Claude families documented to accept one (Bedrock's
   per-model parameters are passthrough-validated, so a guess is a 400 rather
   than an ignored field — §3b). Where the difference is user-visible, the
   client's tier tooltip carries the caveat (`_THINKING_CAVEAT` in
   `ModeControls.tsx` — today OpenRouter, Kimi, and Bedrock).
4. **There is no "off" tier**, even on the four vendors whose APIs can
   disable reasoning (`reasoning.effort: "none"`, `enable_thinking: false`,
   `thinking.type: "disabled"`). Kōdo is a coding agent; every tier reasons.
   Two vendors (Meta, Kimi K2.7 Code) reject a disable request with a 400
   anyway.

Every catalog vendor's plugin **validates the tier it receives** against the
vendor's family (through `CloudCatalogView.request_tier`) and falls back to the
family default rather than forwarding an unknown value,
so a stale or racing client can never turn a thinking-level change into a
provider 400.

**Any client-side handling of `family` must treat the set of families as
open** — a `thinking_families` consumer that pattern-matches a fixed list
silently drops the entries it doesn't know and disables the control (exactly
the kodo-vsix bug fixed on 2026-08-17: `App.tsx`'s `mode_state` message
validation had an inline two-family literal check, so the server's
`openrouter_reasoning_effort` arrived and was coerced to `null`; it now goes
through `coerceThinkingFamily`, driven by the single `THINKING_FAMILIES` array
in `llm-registry-types.ts` — which now lists eleven families).

Adding a vendor is therefore one `THINKING_FAMILY` in its `_catalog_table.py`
(or, for a vendor with a catalog of its own, one entry in
`_cloud_thinking.py`), one translation in that vendor's plugin, one slug in `THINKING_FAMILIES`, and one
tooltip table in `ModeControls.tsx` (plus a `_THINKING_CAVEAT` line if the
tier does not reach every model the vendor serves). `test/test_cloud_thinking.py` enforces
the invariants that make that safe: every registered vendor has an entry,
every default is one of its own tiers, family slugs are unique, and vendor
keys never collide with a local `base_llm` (both share one payload keyspace).

### 4.6 Launch configuration: knobs and profiles

A local registry entry is launched under one of exactly two things:

- Its **Default profile** — never stored as a profile at all. Its
  `llama_args` are *computed* from the entry's `base_llama_args` plus whatever
  its **knobs** currently resolve to. Every launchable entry has one, it
  cannot be deleted or renamed, and it is what an entry runs under until the
  user picks something else.
- One of zero or more **user-defined profiles** (`LlmProfile`) — raw
  `{flag: value}` arg sets the user builds in the "Manage profiles" editor.
  These have no knobs.

**Whose choice it is (2026-10-17).** The registry stores one choice per entry —
`active_profiles[entry]` plus the knob selections — and that is the
**sidebar's** state. A session that has bound to a local entry keeps its *own*
copy (a `LaunchChoice(profile_id, knobs)`, doc/SESSION_LLM_BINDING.md D6), and
every launch-config function takes it as an optional `choice` argument
(`resolve_effective_llama_config`, `resolve_default_profile_args`,
`get_selected_mtp_sidecar`, `resolve_llama_launch`, `plan_llama_command`,
`ensure_llama_running`, `get_context_window`); `None` means the registry's
stored choice. A `choice` naming a removed profile resolves to the Default
profile (`resolve_profile_id`). Profile *definitions* stay global: editing a
profile's flags reaches every session using it at its next prompt.

This replaced the older **flavor** model, where every useful combination had
to be enumerated as its own predefined `LlamaFlavor` literal in Python. The
Laguna-S-2.1 catalog is the clearest illustration of why: each of its 20
quants shipped eight flavors (`default`, five fixed sampling presets, and two
extended-context variants), 160 objects that between them still could not
express "strong tail culling *and* a low temperature", because nobody had
written that particular pair down. The same coverage is now four dropdowns.

Like the flavors it replaces — and unlike thinking level (§4.5, session-scoped
and applied per-request) — a launch configuration changes actual llama-server
**launch** arguments, so it is a **global** concept: one active configuration
per entry, shared by every open session/window, exactly like which local model
is active in the first place (`models.local`). llama-server is a machine-wide
singleton process (`kodo/server/_app.py` module docstring), so two sessions
can never run the same entry two different ways at once.

#### Knobs

A **knob** is a typed, declarative control on the Default profile that owns a
fixed set of CLI flags. Knobs are **hardcoded in `kodo.llms.local_registry`** —
there is no user-defined knob and no way to add one over the wire.

```python
class KnobKind(StrEnum):
    CHECKBOX = "checkbox"   # exactly two options, ids "off"/"on"
    DROPDOWN = "dropdown"   # two or more options
    NUMBER   = "number"     # one flag, a numeric value the user types

@dataclass(frozen=True)
class KnobOption:
    id: str                                                   # slug, unique within its knob
    name: str                                                 # display name
    description: str = ""                                     # what picking this state does
    llama_args: dict[str, str] = field(default_factory=dict)  # what it contributes
    env: dict[str, str] = field(default_factory=dict)         # env vars for the server process

@dataclass(frozen=True)
class LlamaKnob:
    id: str                                    # GLOBAL id — deduplicated on the wire
    name: str
    description: str = ""
    kind: KnobKind = KnobKind.DROPDOWN
    advanced: bool = False                     # behind the modal's "Advanced" section
    options: tuple[KnobOption, ...] = ()       # checkbox/dropdown only
    default_option: str = ""                   # "" = the first option
    flag: str = ""                             # NUMBER only — the single flag it writes
    minimum / maximum / step: float | None     # NUMBER only, advisory
    unset_label: str = ""                      # NUMBER only — placeholder for "not set"
    default_value: str = ""                    # NUMBER only, "" = flag not emitted
```

**The load-bearing invariant: two knobs on the same entry may never own the
same CLI flag.** `validate_knobs` enforces it and `_catalog._validate_catalog`
runs it over every entry at import time, so a bad declaration is a hard
startup failure rather than a mystery at launch. It is what lets knob args be
composed with a plain `dict.update` — no precedence rules, no merge strategy,
because a collision cannot exist. The comparison is over each knob's
*reachable* flags (`knob_owned_flags`, the union across all of its options),
not the flags its current selection happens to set: a collision only some
option pairs would produce is still a collision.

An option may also set **environment variables** for the launched server
(`KnobOption.env`), for an engine setting with no CLI flag; the one shipped
case is DwarfStar's Qwen3.8 YaRN factor (doc/DS4_BACKEND.md D44). The same
invariant covers them (`knob_owned_env`), and names must be
`[A-Z_][A-Z0-9_]*`. `resolve_effective_llama_env` gives the Default
profile's env (a user-defined profile sets none), `LlamaLaunch.env` carries
it, and `build_llama_command` puts it first as `NAME=VALUE` elements, so it
is part of the command a running server is compared by.

The shared knobs — offered by every launchable entry, `_knobs_shared.py`:

| id | kind | options / range | flags |
|----|------|-----------------|-------|
| `kv-cache` | dropdown | `q8_0` (default), `q4_0`, `f16` | `--cache-type-k`, `--cache-type-v` |
| `tail-culling` | dropdown | `off` (default), `none` (min-p 0), `minimal`, `light`, `light-medium`, `medium`, `medium-strong`, `strong` | `--min-p`, `--top-nsigma` |
| `temperature` | dropdown | 13 rungs, `very-high` (1.5) down to `near-greedy` (0.05); `default` (0.8) — full table in QUANT_SAMPLING.md §7 | `--temp` |
| `gpu-layers` | number, advanced | default `-1` | `--n-gpu-layers` |
| `cpu-moe` | number, advanced | unset by default | `--n-cpu-moe` |
| `nucleus-sampling` | dropdown, advanced | `off` (default), `top-p 1.00` .. `top-p 0.80` in steps of `0.05`, `k20-p095` (top-k 20 + top-p 0.95) | `--top-k`, `--top-p` |

`kv-cache` is what replaced the `make_default_kv_q8` / `make_default_kv_fp16`
pair of predefined flavors: an F16/BF16 GGUF's catalog file now just
declares `"knob_defaults": {"kv-cache": "f16"}` (§4.6a); `validate_catalog_entry`
rejects the file if that ever stops naming one of the knob's real options. `q4_0` is the more aggressive quantized option below `q8_0`, for
when context length is the binding constraint and `q8_0` alone doesn't leave
enough headroom.

`tail-culling`, `nucleus-sampling` and `temperature` are deliberately
**three** knobs rather than one "sampling preset" dropdown, and each holds
the others' territory fixed: culling only ever writes `--min-p`/`--top-nsigma`,
nucleus sampling only `--top-k`/`--top-p`, and temperature only `--temp`.
That is the same "one axis moves at a time" rule the five predecessor preset
flavors followed by convention (doc/QUANT_SAMPLING.md §4) — as knobs it is
enforced structurally by the invariant above. `nucleus-sampling` is `off` by
default, so unless a rung is picked, llama.cpp's own `top_k 40`/`top_p 0.95`
defaults apply alongside whatever `tail-culling` is doing; picking a top-p
rung also forces `--top-k 0` so `--top-p` is the only truncation that knob
applies, except `k20-p095`, which writes the `--top-k 20 --top-p 0.95` pair
several model cards recommend. `tail-culling`'s `off` likewise leaves
llama.cpp's own `min_p 0.05` in force, and `none` writes `--min-p 0.0` to
turn it off
(flash attention was previously a shared knob here too, but was removed —
modern llama.cpp always uses it when the build/hardware support it, so
forcing it on or off is no longer offered as a Default-profile control; it
remains reachable via `kodo.llms._arg_catalog` on a user-defined profile).

**No knob enables a repetition penalty** — not DRY, not `--repeat-penalty`,
not presence/frequency. One flavor once did, and it made `read_attachment`
fail: penalising verbatim reproduction from context is exactly what quoting
back an attachment's UUID requires. Loop handling belongs to the watchdog
(doc/STUCK_DETECTION.md §2.7/§2.10, doc/QUANT_SAMPLING.md §3f). The rule binds
what kodo *ships*, not what a user may do — a penalty is still reachable on a
user-defined profile and as a per-session override, since hiding it in one of
the two editors while offering it in the other would be arbitrary.

**Private per-model knobs.** Anything needing model knowledge is a private
knob, defined in its own `_knobs_<family>.py` module (`_knobs_qwen.py`,
`_knobs_laguna.py`, `_knobs_k2_horizon.py`, `_knobs_mtp.py`) and registered by id in
`_knobs_table.KNOBS_BY_ID`, which is the only way a catalog file can name it
(§4.0). The two Qwen ones are the YaRN
long-context knobs built by `_knobs_context.make_yarn_context_knob`, which
need the model's architecture key and native context length:

| knob id | arch key | native | options |
|---------|----------|--------|---------|
| `context-qwen35` | `qwen35` | 262144 | native (default), 512K, 1M |
| `context-qwen35moe` | `qwen35moe` | 262144 | native (default), 512K, 1M |

Each extended option writes `--ctx-size`, `--rope-scaling yarn`,
`--rope-scale` (target ÷ native), `--yarn-orig-ctx` and
`--override-kv <arch>.context_length=int:<size>`; the "native" option writes
nothing at all, letting the base `--ctx-size 0` stand. `arch_key` is model
knowledge — never derive it from the entry name.

**Laguna is the exception** and does *not* use `make_yarn_context_knob`.
Every Unsloth Laguna-S-2.1 GGUF ships with YaRN scaling already baked into its
own metadata, defaulting to 256K (rope-scale 32 over the model's real 8K
training context) with no launch args at all — unlike Qwen, this model never
runs at its unscaled native length, so there is no "native" option to offer.
`context-laguna` (hand-built in `_knobs_laguna.py`) instead offers
`256k` (default, no args — relies on the GGUF's own baked-in scaling) / `512k`
/ `1m`, where the latter two write the same explicit YaRN args as the Qwen
knobs, computed off the real native context of 8192.

**`context-k2-horizon` caps rather than extends** (`_knobs_k2_horizon.py`,
2026-10-11). K2-Horizon-32B's GGUF has a native 524288-token context, and
the base `--ctx-size 0` means "allocate the full trained length". Since
llama.cpp #19070 (2026-01) an explicit `--ctx-size 0` also disables
`--fit`'s context shrinking, so the default launch would reserve a ~73GB
q8_0 KV cache (all 64 layers are full attention). The knob offers `128k`
(default, `--ctx-size 131072`) / `256k` (`--ctx-size 262144`) / `512k`
(native, no args). No option needs YaRN, so it writes no `--override-kv`
and is absent from `context_knob_architectures()`. An explicit non-zero
`--ctx-size` is honored exactly (`--fit` offloads layers instead).
`test/test_local_registry_k2_horizon_context.py` asserts that no shipped
entry launches above 256K by default.

**`context-qwen4` picks a size within a 1M native context**
(`_knobs_qwen4.py`, 2026-12-07). Qwen4-35B-A3B's GGUF records
`qwen4exp.context_length = 1048576`. Unlike K2-Horizon, its KV cache is
small (only 11 of 41 layers keep one: about 15.7 GB at 1M, q8_0), so the
maintainer chose the **native 1M as the default** (`1m`, no args), with
`512k` and `256k` as explicit `--ctx-size` options. It can't reuse
`context-qwen4exp`, which YaRN-extends Flash-Next's 262144 native. The
256K-ceiling test exempts it by name (`_KNOBS_ALLOWED_ABOVE_CEILING`, with
the reason). The family's memory totals are therefore quoted at 1M.

**`context-nanbeige43-3b` and `context-nanbeige43-33b` cap like K2-Horizon**
(`_knobs_nanbeige.py`, 2026-12-13). Both Nanbeige 4.3 sizes record a native
524288 (`nanbeige.context_length` / `llama.context_length`), and both keep
a full GQA cache on every layer. The looped 3B caches 44 layers (22 physical
layers x `num_loops = 2`, each loop with its own KV slot): about 12.5 GB at
128K at q8_0, measured with `kodo-memcheck`. The 33B's 52 layers come to
about 15 GB. Each knob offers `64k` / `128k` (default) / `256k` (all
explicit `--ctx-size`) / `512k` (native, no args). There are two knobs only
because their descriptions quote different cache sizes.
`test/test_local_registry_nanbeige_context.py` pins them.

**Update 2026-12-13 (`context-nanbeige42-3b`):** Nanbeige4.2-3B, the same
looped architecture with a native 262144, had no context knob, so its
default launch reserved a 256K cache (about 47 GB, about 52 GB in total,
since its entries also defaulted to an f16 cache). It now has its own knob, defaulting to `128k`,
with `64k` and `256k` (native, named "Native (256K)", no args). It can't
reuse `context-nanbeige43-3b`, whose native option is 512K. It writes no
`--override-kv`, which matters doubly here: the family's entries carry a
tokenizer `--override-kv` in their `base_llama_args` that a knob writing the
flag would replace. The same test pins it.

**`context-inkling2` caps a 1M native context at 256K** (`_knobs_inkling.py`,
2026-12-13). Inkling 2 Mini's GGUF records `inkling2_loop.context_length =
1048576`. It is a looped MoE whose middle 12 layers run three times, and
llama.cpp keeps a KV slot per pass: 48 slots, but only 8 full-attention (the
other 40 are a fixed 1024-token sliding window). So the cache is small (about
4.7 GB at 256K, 18.4 GB at 1M, q8_0), but llama.cpp's compute buffer also grows
to ~9 GiB at 1M. The maintainer chose **256K as the default** (`256k`,
`--ctx-size 262144`), with `64k`, `128k` and `512k` as explicit `--ctx-size`
options and `1m` (native, no args). 256K is within the 256K-ceiling test, so no
exemption. No option needs YaRN, so the knob is absent from
`context_knob_architectures()`. The family's memory totals are quoted at 256K.
`test/test_local_registry_inkling_context.py` pins it.

**MTP (Multi-Token Prediction) speculative decoding** is one knob shared
across every family that has it, `spec-decoding-mtp`
(`MTP_SPEC_DECODE_KNOB`, defined once in `_knobs_mtp.py`) — unlike the YaRN
context knobs it needs no per-architecture `--override-kv` target, since
`--spec-type draft-mtp` is the same flag regardless of GGUF architecture, so
a single knob object is reused rather than one per family. A family that
ships **standalone MTP heads** (`mtp_sidecars.json`) gets a per-family head
picker dropdown *instead* on every entry — `off`, `builtin` (only where this
checkbox would have been offered) and one option per head; both write
`--spec-type`, so they can never sit on one entry together. See §4.0a.

| knob id | kind | options | flags |
|---------|------|---------|-------|
| `spec-decoding-mtp` | checkbox | `off` (default), `on` | `--spec-type` |

`on` writes `--spec-type draft-mtp`, which tells llama.cpp to run speculative
decoding against the Multi-Token Prediction layers baked into the GGUF (its
own `<arch>.nextn_predict_layers` metadata key) — a built-in draft model, so
unlike the usual speculative-decoding setup there is no second GGUF to
download or point at. Decoding stays verified, so the sampled distribution
is unchanged; only throughput moves. Default `off`: the speedup is opt-in.

Whether an entry offers this knob is controlled by its own
`mtp_supported: bool` field (`LocalLLMEntry`, §4), which `_validate_catalog()`
enforces can never disagree with whether the knob is actually in that
entry's `knobs` tuple — one drifting from the other fails at import, not at
launch. (With a head picker attached, the same check reads "offers the
`builtin` option" — `offers_builtin_mtp` — and runs on every shipped entry
both as its file declares it and as served.) `mtp_supported` is set **per verified GGUF, never inferred from a
repo's `-MTP-GGUF` name or the model family**: a repo can be branded MTP and
still have had the layers stripped by its own quantization pipeline (true of
`AlexAtomic/qwen36-27b-GGUF`, whose GGUF header has no
`nextn_predict_layers` key at all, even though its Unsloth-quantized
siblings in the same `Qwen36-27B` catalog family do), and a repo with no
such branding can still carry them (true of `unsloth/Qwen3.8-27B-GGUF`).
Verification means range-fetching an actual quant file's header and
confirming the metadata key directly, the same discipline the context-knob
code above already insists on for `arch_key`.

As of this writing, `mtp_supported=True` on: every Ornith15-35B-A3B entry,
every Ornith15-122B entry (`qwen35moe.nextn_predict_layers = 1`, checked on
all ten unsloth quants 2026-11-07),
every Qwen35-9B entry, every Qwen36-35B-A3B entry, every Qwen38-27B entry,
every Ling-3.0-Flash entry (`bailingmoe3.nextn_predict_layers = 1`, checked
on all eight quants 2026-10-09), every Qwen38-9B-Distill entry
(`qwen35.nextn_predict_layers = 1`, checked on all five quants 2026-10-11),
every Qwen38-35B-A3B-Distill entry (`qwen35moe.nextn_predict_layers = 1`,
checked on all ten quants 2026-10-11), every Qwen4-35B-A3B entry
(`qwen4exp.nextn_predict_layers = 1`, checked on all 23 unsloth quants
2026-12-07; it also ships standalone heads, §4.0a),
and the four `unsloth/Qwen3.6-27B-MTP-GGUF`-backed Qwen36-27B entries (not
its `atomicchat-qwen36-27b-q8` sibling). Everything else in the catalog
stays at the field's default `False`, including entries that look like
plausible candidates: Ornith15-9B and Ornith10-9B/-35B-A3B (no MTP tensors
in the underlying weights, or unverifiable), Granite-4.2-30B and
Granite-4.2-8B (no `granite.nextn_predict_layers` in any of their eight quants
each and no standalone heads, checked 2026-10-11), K2-Horizon-32B (no
`k2-horizon.nextn_predict_layers` in any of its eight quants and no
standalone heads, checked 2026-10-11), Nanbeige4.3-3B and Nanbeige4.3-33B (no
`nextn_predict_layers` in any of their four and eight quants, no standalone
heads, checked 2026-12-13), Inkling-2-Mini (no `inkling2_loop.nextn_predict_layers`
in any of its ten quants, checked 2026-12-13; the repo's DSpark drafters are
`dflash` block drafters that need `--spec-type draft-dspark`, not MTP heads),
and Qwen38-Flash-Next (its quant
GGUFs have no `nextn_predict_layers` — the head ships only as the repo's
`MTP/` standalone files, which since 2026-10-04 reach it through the head
picker, §4.0a).

**Update 2026-12-20 (DwarfStar):** a ds4 entry's built-in MTP is its own
`ds4-mtp` knob (`--mtp --mtp-exact-sampling`, default **on**, the maintainer's
choice), not `spec-decoding-mtp`, and `offers_builtin_mtp` counts either, so
the invariant is still "`mtp_supported` == offers built-in MTP". Both
`Qwen38-Flash-Next-DwarfStar` entries have it
(`qwen4exp.nextn_predict_layers = 1` and the `blk.48.nextn.*` tensors in both
antirez files, read 2026-12-20), and so do both `GLM-5.3-Flash` entries
(`glm5-next.nextn_predict_layers = 1`, the `blk.45.nextn.*` tensors) and all
three `Mistral-5-Flash-Preview` entries (`mistral5.nextn_predict_layers = 1`,
the `mtp.*` tensors). The
DeepSeek-V4.1-Flash-1214 entries don't (no `nextn_predict_layers` key), nor
does the `Ergo` entry (no `nextn` keys or tensors).

**Which context knob an Ornith entry takes is decided by the GGUF's
architecture key, not by the family name** — the 35B-A3B and 9B builds of
one generation are not the same architecture. `Ornith-1.0-35B-A3B` and
`Ornith-1.5-35B-A3B` (and, since 2026-11-07, `Ornith-1.5-122B`) record
`general.architecture = qwen35moe` and take
`context-qwen35moe`; `Ornith-1.0-9B` and `Ornith-1.5-9B` are *dense*, record
`qwen35`, and take `context-qwen35`. `Ornith-1.0-9B` listed the MoE knob
until 2026-09-18, and the symptom is worth remembering because nothing fails
loudly: the `--override-kv` named a metadata key the GGUF does not have,
llama.cpp dropped it silently, and the 512K/1M options appeared to work while
the KV cache stayed capped at the trained length. Read `arch_key` off the
GGUF header; never infer it from the entry name.

#### Composition

```
Default profile args  =  entry.base_llama_args  +  knob args (knob args win)
```

`base_llama_args` defaults to `BASE_LLAMA_ARGS` — `--ctx-size 0`,
`--reasoning-format auto`, `--jinja` — which is what nearly every hardcoded
entry wants. **Base args are the floor and knob args are layered on top**;
that direction is fixed and is the only precedence rule in the system. It is
what lets a context knob's `--ctx-size 524288` override the base `0`, which is
the one place a knob legitimately owns a flag the base args also set (the
"no two knobs share a flag" invariant is knob-vs-knob only).

A `custom_hf`/`custom_file` entry contributes the launch args typed into its
"Add local LLM" form as its `base_llama_args`, merged *over* `BASE_LLAMA_ARGS`
so it still gets `--jinja` (without which tool calling does not work at all)
unless the form deliberately overrode it. It gets `SHARED_KNOBS` and no
private ones, so its Configure modal works exactly like a built-in LLM's.
`custom_server_url` gets neither knobs nor base args — kodo does not launch
that process.

**Knobs are code, never stored data.** `add_local_entry` forces `knobs=()`
before persisting a custom entry and `_with_custom_entry_knobs` re-attaches
them on every load. That is what lets a kodo release add or change a shared
knob and have it reach every existing custom entry with no file migration.

#### Selections

What the user picked is a flat `{knob_id: selection}` map per entry
(`knob_selections` in `local-llm-registry.json`). The string means an option id
for a checkbox/dropdown knob, or the value as text for a NUMBER knob — where
`""` means "don't emit the flag at all", which is **not** a synonym for zero.

Stored **sparsely**: `set_knobs` drops any selection equal to the knob's
currently resolved default rather than writing it. That is what lets a later
kodo release change a knob's default (or an entry's `knob_defaults`) and have
it take effect for everyone who never deliberately moved that knob, while
still respecting the choice of everyone who did.

Read back **resolved**: `get_knob_selections` returns one entry per knob,
never sparse, with a stored selection naming an option the knob no longer has
replaced by the resolved default (and logged) — so the UI can bind a
`<select>` straight to it and can never render a control with no matching
option.

#### User-defined profiles

```python
@dataclass(frozen=True)
class LlmProfile:
    id: str                                    # slug, unique per entry; "" is reserved
    name: str                                   # display name
    description: str = ""
    llama_args: dict[str, str] = field(default_factory=dict)  # the complete CLI flag set
```

Every profile is user-defined — there is no `predefined` flag, no `platform`,
and no `min_ram`/`min_vram`, because everything that used to be a predefined
flavor is a knob now and per-configuration hardware/platform gating was
removed with the flavor model (see §4.6a/§4.6b below). `update_profile`
therefore has no read-only case to reject.

**Full replace, not merge**: selecting a profile **fully replaces** the
Default profile's args. The two are never combined, so a profile that wants
the Default profile's KV-cache flags must repeat them — which is why the
"Manage profiles" editor seeds a new profile from
`entry.default_profile_args` rather than from nothing.

`active_profiles[entry_name]` holds the selected profile's id, with `""` (or
an absent key) meaning the Default profile. A **stale** id — a profile removed
since it was selected — resolves back to `""`, not to some other profile:
falling through to an arbitrary neighbour is how the flavor model used to
surprise people, and there is now always a real, always-valid configuration to
fall back to.

#### Resolution

`resolve_effective_llama_config(kodo_dir, entry) -> (llama_args, context_window)`
is the single entry point:

- the active user-defined profile's args verbatim, if one is selected;
- otherwise `resolve_default_profile_args` (base + knobs);
- `({}, entry.context_window)` for `custom_server_url`.

**One slot by default (2026-10-17).** In the first two cases, `--parallel 1`
is added when the args set neither `--parallel` nor `-np`. A profile that sets
either keeps its own value. Without the flag, llama.cpp (b11552) defaults to
`-np -1` (auto): 4 slots sharing one unified KV cache, each reporting the whole
context in `/props`. So `RemoteLlamaEndpoint`'s per-slot check passed while
concurrent clients (`kodo-headless --llama-url` containers) could together run
the shared pool out. Kōdo's own gateway never sends more than one local request
at a time, so the extra slots served nothing. Because it's in the resolved args, the
flag is part of the planned command line (an already-running server restarts
once on the next prompt), `default_profile_args` shows it in the panel, and
`kodo-llama-server` gets it too.

`context_window` comes from `resolve_context_window`, which reads the resolved
args' own `--ctx-size`/`-c` when positive and falls back to the entry's
`context_window` otherwise (including the `--ctx-size 0` "use the GGUF's own
trained length" sentinel). `LlamaServerConfig` carries only server-management
fields (executable, model path, host, port, log paths);
`LlamaServer.__build_command` appends the resolved args verbatim with nothing
merged in.

**Reserved args.** `RESERVED_LLAMA_ARGS` (`local_registry/_reserved.py`) is the
set of flags no user-defined profile may carry: the server-managed ones
(`--model`/`-m`, `--host`, `--port`, `--alias`, `--log-file`,
`--log-timestamps`), which `LlamaServerConfig` sets per launch, and
`RESERVED_REASONING_CAP_ARGS` (`--reasoning-budget`,
`--reasoning-budget-message`), which the Thinking Level control sets per
session (§4.5). `add_profile`/`update_profile` strip them before persisting
(logging what went), they are excluded from the argument catalog (§4.7), and
`ensure_llama_running` force-assigns the reasoning-cap pair anyway for a
`qwen_reasoning_budget` model — defense in depth for anything saved before
that restriction existed. The Default profile never sets them at all, since
no knob writes them.

#### Wire shape and UI

Every `hello.ack`/`local_llm.registry_state` payload carries, per entry:

- `knobs: [knob_id, ...]` — the ids this entry offers, in display order;
- `knob_selections: {knob_id: selection}` — **resolved, never sparse**;
- `default_profile_args: {flag: value}` — what those selections resolve to
  right now, so the client can show the effective context size (and the exact
  flags a knob produced) without re-implementing knob composition or making a
  round trip;
- `profiles: [{id, name, description, llama_args}]` — user-defined only;
- `active_profile` — a profile id, or `""` for the Default profile;

plus, once per payload rather than per entry:

- `knob_defs: {knob_id: {...}}` — every knob definition any entry offers,
  **deduplicated by id** (`_knob_defs_payload`). All built-ins share the
  same six knobs and only the context knobs, the MTP checkbox and the
  per-family MTP head pickers (§4.0a) vary, so repeating
  each definition (five options, each with a paragraph of help text) on every
  entry would dominate the payload. `_validate_catalog` guarantees two entries
  never disagree about what one id means, so the flattening is lossless.
- `llama_arg_catalog: [...]` — see §4.7.

Five client→server messages manage all of this (doc/WS_PROTOCOL.md §7.6):
`local_llm.add_profile`, `.update_profile`, `.remove_profile`,
`.set_active_profile`, and `.set_knobs`. All five reply with
`local_llm.registry_state`. None of them restarts llama-server (since
2026-10-17, doc/SESSION_LLM_BINDING.md D1): they change the sidebar's stored
choice, kodo-vsix captures it into the active bound session as its next one,
and the next prompt that needs a different llama-server command line restarts
it (`ensure_llama_running` compares the running server's recorded argv with
the planned one).

**kodo-vsix UI.** Three surfaces, in two places:

- The **sidebar** LLM card carries a profile picker (`Default` + each
  user-defined profile + a trailing **Manage Profiles...** item) and, whenever
  `Default` is selected, a **⚙ Configure Default Profile** button. Changing the
  picker to a profile posts `set_active_profile` and updates the card's Context
  line immediately from the pending profile's own args — no round trip.
  "Manage Profiles..." is an action, never a selection: choosing it snaps the
  picker back to the profile that was selected and posts
  `manage_local_model_profiles`. Both the ⚙ button and that item deep-link into
  Kōdo Settings (`openKodoSettings('local-inference', {modal: 'configure' |
  'manage_profiles', name})` → `KodoSettingsPanel.openLocalModelModal`, which
  posts `configure_local_model` / `manage_local_model_profiles` to the
  webview), because a modal of knobs with descriptions and an Advanced section
  does not fit a 300px sidebar built as a plain-JS string-embedded script.
- The **Configure Default Profile modal** (`settings-webview/ConfigureModal.tsx`) renders one
  block per knob — control, the knob's description, the selected option's own
  description, and the exact flags that state produces — with the advanced
  knobs behind a collapsible section that is collapsed every time the modal
  opens. Edits are local until **Apply**, which sends the whole selection at
  once; **Cancel** discards them. Deliberately unlike the profile editor, where
  a field writes through immediately: one Apply is one new launch choice, so a
  session captures three knob changes as one.
- The **Manage profiles modal** (`settings-webview/ProfileModal.tsx`) is the
  user-defined-profile editor — see §4.7 for its argument picker. The settings
  panel's Local LLMs card offers both buttons (Configure Default Profile,
  Manage profiles).

### 4.6a Per-entry knob defaults (`knob_defaults`)

An entry may override a knob's own default state, in its catalog file
(`catalog/GPT-OSS-120B/unsloth-gpt-oss-120b-f16.json`):

```json
{
  "knob_defaults": {"kv-cache": "f16"},
  ...
}
```

This is how one entry starts from a different position than the shared knob's
own default, and it is what replaced the `make_default_kv_fp16` predefined
flavor. `validate_catalog_entry` checks — at import for a shipped file, on
load for a user one — that every `knob_defaults` key names a knob the entry
actually offers and that its value is a real option.

`{"kv-cache": "f16"}` is the one existing convention use of this mechanism:
every catalog entry whose `quant_type` is `"F16"`/`"BF16"` (unquantized
weights) sets it so the KV cache defaults to full
precision there instead of the knob's own `q8_0` default — a quantized-only
cache would otherwise be the least precise thing in an unquantized-weight
pipeline. As of 2026-10-11 every shipped F16/BF16 entry sets it (the
`gpt-oss-*` F16 entries and every family's BF16 entry), and any new F16/BF16
entry should set it too.

**Update 2026-10-11:** the kv-cache default above is no longer the only use.
Every `Granite-4.2-30B` entry also ships sampling defaults,
`{"temperature": "t10", "nucleus-sampling": "p095"}` (temperature 1.0, top-p
0.95 with top-k disabled). Until then no family shipped sampling defaults,
even where the model card recommended some (Ling-3.0-Flash still doesn't).
IBM's card states temperature 1.0 / top_p 0.95 for all tasks, including tool
calling, and the GGUF header carries the same values, so the maintainer chose
to follow it. Whether a family ships its card's sampling is decided per family
(doc/ADDING_A_LOCAL_LLM.md §3) and recorded in its README.

**Update 2026-10-11 (later the same day):** the parenthetical above, that
Ling-3.0-Flash "still doesn't" ship sampling defaults, no longer holds.
Every `Ling-3.0-Flash` entry now ships `{"temperature": "t06",
"nucleus-sampling": "k20-p095", "tail-culling": "none"}`: temperature 0.6,
top-k 20, top-p 0.95 and min-p 0, which is the card's recipe exactly. Two
shared options were added for it. Previously no top-p rung could keep a
non-zero top-k, and no tail-culling option could undo llama.cpp's own min-p
0.05 default, which the card's vLLM/SGLang setups do not apply. See the
family README.

**Update 2026-10-11 (Granite-4.2-8B):** the first update above described
Granite-4.2-30B's defaults as temperature and top-p only. That left
llama.cpp's own min-p 0.05 in force, which IBM's recipe (stated for vLLM and
transformers, where min-p is 0) does not apply, because `tail-culling: none`
did not exist yet. When `Granite-4.2-8B` was added with the same card
recipe, the maintainer chose to reproduce it exactly on both sizes. Every
`Granite-4.2-30B` and `Granite-4.2-8B` entry now ships `{"tail-culling":
"none", "temperature": "t10", "nucleus-sampling": "p095"}`, plus
`kv-cache: f16` on BF16.

**Update 2026-10-11 (Qwen38-9B-Distill):** a fourth family ships sampling
defaults. empero-ai's card recommends temperature 0.6 / top_p 0.95 / top_k
20, Qwen3.5's own settings, so every `Qwen38-9B-Distill` entry ships Ling's
recipe, `{"tail-culling": "none", "temperature": "t06",
"nucleus-sampling": "k20-p095"}`, plus `kv-cache: f16` on BF16. See the
family README.

**Update 2026-10-11 (Qwen38-35B-A3B-Distill):** a fifth family ships the
same recipe. empero-ai's 35B-A3B card repeats the 9B's temperature 0.6 /
top_p 0.95 / top_k 20, while the GGUF headers say `general.sampling.temp =
1.0`; the card won, so every `Qwen38-35B-A3B-Distill` entry ships
`{"tail-culling": "none", "temperature": "t06", "nucleus-sampling":
"k20-p095"}`, plus `kv-cache: f16` on BF16. See the family README.

**Update 2026-10-11 (K2-Horizon-32B):** a sixth family ships sampling
defaults. IFM's card says `temperature=1.0`, `top_p=0.95`, Granite 4.2's
recipe, so every `K2-Horizon-32B` entry ships `{"tail-culling": "none",
"temperature": "t10", "nucleus-sampling": "p095"}`, plus `kv-cache: f16` on
BF16. The GGUF header has no `general.sampling.*` keys. See the family
README.

**Update 2026-12-07 (Qwen4-35B-A3B):** a seventh family ships sampling
defaults. Qwen's thinking-mode recipe is temperature 1.0 / top_p 0.95 /
top_k 20 / min_p 0, and the GGUF's `general.sampling.*` keys agree, so every
`Qwen4-35B-A3B` entry ships `{"tail-culling": "none", "temperature": "t10",
"nucleus-sampling": "k20-p095"}`, plus `kv-cache: f16` on BF16. See the
family README.

**Update 2026-12-13 (Nanbeige4.3-3B, Nanbeige4.3-33B):** an eighth and ninth
family ship sampling defaults. Both Nanbeige cards give two rows: "Agentic
and tool-use tasks" (temperature 1.0, top_p 0.95, top_k 20 on the 3B card)
and "Reasoning and chat tasks" (temperature 0.6). The maintainer chose the
agentic row, so every entry ships `{"tail-culling": "none", "temperature":
"t10", "nucleus-sampling": "k20-p095"}`, plus `kv-cache: f16` on BF16. The
3B's GGUF header embeds the chat row (`general.sampling.temp = 0.6`); the
33B's has no sampling keys. See the family READMEs.

**Update 2026-12-13 (Nanbeige4.2-3B):** a tenth family ships the same
recipe. The 4.2 card's table gives temperatures only (1.0 agentic, 0.6
chat), and its snippet, `generation_config.json` and GGUF header carry
0.6 / 0.95 / 20. Like the 4.3 families, every entry ships `{"tail-culling":
"none", "temperature": "t10", "nucleus-sampling": "k20-p095"}`. The four
quantized entries also lose the `kv-cache: f16` default they had carried
against the convention above; only BF16 keeps it. See the family README.

**Update 2026-12-13 (Inkling-2-Mini):** an eleventh family ships sampling
defaults, and the first to use `p100`. unsloth's `Mainline_Support/README.md`
recommends "temperature 1.0 with no truncation (top-p 1.0, top-k off, min-p
0)", and the GGUF's `general.sampling.*` keys and the base
`generation_config.json` agree (the base card itself is silent). Every entry
ships `{"tail-culling": "none", "temperature": "t10", "nucleus-sampling":
"p100"}` (`--top-k 0 --top-p 1.00 --min-p 0.0`). See the family README.

Because selections are stored sparsely (§4.6), changing a `knob_defaults`
value in a later release reaches every user who never deliberately moved that
knob — the same property that makes changing a knob's own `default_option`
safe.

### 4.6b What happened to the per-flavor hardware and platform gates

Both are **gone**. A flavor used to be able to declare `platform`
(`mac`/`gpu`/`both`) and `min_ram`/`min_vram`, which drove a sidebar
compatibility filter, an unconditional ⛔ "not compatible with this platform"
launch block, and a "proceed anyway?" hardware-fit confirmation. A knob option
carries none of that, so:

- `LlamaFlavorPlatform`, `current_host_platform`, `_flavor_compatible_with_host`,
  `has_compatible_flavor`, `get_effective_flavor_id` (Python) and
  `flavorCompatibleWithHost`, `entryHasCompatibleFlavor`,
  `hardwareFitWarningForFlavor`, `platformWarning` (TypeScript) **no longer
  exist**;
- `LocalLaunchWarning.kind` is now `'memory' | 'version'` — the `'platform'`
  variant is gone, and `localLaunchWarnings` no longer takes an `isMac`
  argument;
- the entry-level `min_memory`/`memory` combined VRAM+RAM warning (§4.4) and
  the llama.cpp-version warning are the **only** hardware checks left, applied
  at launch time by `confirmLocalLlamaLaunch`.

The practical consequence: the 512K/1M context options on Laguna and Qwen are
offered on every host, including a Windows/Linux discrete-GPU box where the KV
cache at those sizes is impractical to split across VRAM and system RAM. Each
extended option's own `description` says so, which is now the only place that
guidance lives.

### 4.7 The llama-server argument catalog

`LLAMA_ARG_CATALOG` (`kodo/llms/_arg_catalog.py`) is a hand-maintained table
of the `llama-server` flags worth exposing, shipped once per registry payload
as `llama_arg_catalog` and rendered by the "Manage profiles" editor's "Add
argument" picker.

```python
@dataclass(frozen=True)
class LlamaArgSpec:
    flag: str                  # long form, e.g. "--ctx-size" — the key written into llama_args
    label: str
    kind: Literal["str", "int", "float", "bool", "enum", "str_list"]
    category: str              # picker grouping header, e.g. "Context & memory"
    help: str
    advanced: bool = False
    minimum / maximum / step: float | None = None
    choices: tuple[str, ...] = ()      # "enum" only
    placeholder: str = ""              # "str" only
    default: str = ""                  # what llama.cpp does without the flag, as display text
    sensible_minimum / sensible_maximum: float | None = None   # sampling flags only
    valid_values: tuple[str, ...] | None = None                # "--samplers" only
```

Deliberately **curated, not exhaustive** (~60 flags across four categories:
Context & memory, GPU & performance, Model behaviour, Sampling).
`llama-server --help` lists roughly two hundred, most irrelevant to running a
coding agent, and transcribing all of them would create a table that silently
rots against every llama.cpp release. Anything not in it is still reachable —
the editor keeps a raw "one flag per line" box beside the picker.

Two things it is **not**: it is not validation (nothing here is enforced
server-side; the bounds drive input widgets and an advisory ⚠), and it is not
the knob framework (knobs are curated *combinations* chosen by kodo; this is
individual flags chosen by the user).

The sampling half is **derived** from `SAMPLING_PARAM_SPECS`
(`_sampling_arg_specs`, using each spec's `cli_flags[0]`), so the recommended
bands, the `--samplers` whitelist and the help text stay single-sourced with
the session sampling modal (doc/SAMPLING.md §8d/§8e) rather than drifting as a
second copy. `min_keep` is skipped — it has no CLI flag and is session-override
only. Every `RESERVED_LLAMA_ARGS` flag is excluded, checked at import time.

**The editor.** `ProfileModal.tsx` offers two views of one string. The picker
renders a typed row per flag present in the profile's args that the catalog
knows about — label, an input matching the flag's kind, its help text and a
remove button — and "Add argument" (grouped by `category`, with an "advanced"
toggle) adds a row for a flag not yet present. Everything else lands in the raw
box below. Neither is separate state: both read and write the one
`llama_args_text`, so they can never disagree. Save is disabled while any row
is marked ⚠ — an unknown `--samplers` stage name, unparseable text, or a value
outside its recommended band — or while the name is blank or clashes.

## 5. Settings schema

`~/.kodo/etc/settings.json` (`kodo/server/_config.py`'s `_DEFAULT_USER_SETTINGS`):

```json
{
  "mode": "cloud",
  "active_cloud_vendor": "anthropic",
  "models": {
    "local": "unsloth-qwen38-27b-ud-q4-k-xl",
    "cloud": {
      "openrouter": { "low": "openrouter/auto", "medium": "openrouter/auto",
                       "high": "openrouter/auto", "max": "openrouter/auto" },
      "bedrock": { "low": "us.anthropic.claude-sonnet-4-6", "...": "..." }
    }
  }
}
```

A fresh file holds no tier ids for the seven cloud-catalog vendors: a tier
with no stored pick runs the tier's catalog default (§2,
doc/CLOUD_CATALOG.md §10). A pick the user makes is written as
`models.cloud.<vendor>.<tier>`.

`mode` and `active_cloud_vendor` are both client-authored settings.json
writes followed by `config.reload` (§7.5) — same pattern as the pre-existing
`set_mode`/`set_active_model` sidebar wiring, no dedicated WS message. Same
for each of the four effort-panel selections in Cloud AI Settings: the
extension writes `models.cloud.<vendor>.<effort>` directly and sends
`config.reload`. `models.cloud_uniform.<vendor>` (§3c) is a sibling of
`models.cloud.<vendor>` written the same way — the "use one model for all
effort levels" shortcut, not shown in the trimmed example above. Thinking
level (§4.5) is **not** in this file — it is a
per-session value tracked by the engine, not a global setting keyed by
`base_llm` (doc/SESSIONS.md). This file has no per-workspace layering (a
single global file) and no migration path from the old 3-tier/flat schema —
an incompatible or missing file simply falls back to
`_DEFAULT_USER_SETTINGS`.

---

## 6. Cloud API key management (kodo-vsix only)

Named, multi-key, per-vendor credential management, owned **entirely by the
extension** — the Python server's `api_key.request`/`api_key.revoke` pull
protocol (WS_PROTOCOL.md §6.3/§6.4) is unchanged; it never sees key names,
UUIDs, or how many keys exist, only the resolved secret.

- `~/.kodo/etc/cloud_settings.json` (kodo-vsix-owned): a per-vendor map of
  user-chosen friendly names to VS Code SecretStorage keys (UUIDs), plus
  which one is active:
  ```json
  { "anthropic": { "keys": { "work key": "3fa8...uuid", "personal": "9c21...uuid" },
                    "active": "3fa8...uuid" } }
  ```
- The actual secret lives in VS Code `SecretStorage`, keyed by the UUID (not
  by vendor, unlike the pre-overhaul single-secret-per-vendor scheme).
- **Adding a key** (proactively, via "Add new API access key" in Cloud AI
  Settings, or reactively the first time a vendor has no keys configured):
  prompt for a friendly name, generate a UUID, prompt for the secret, store
  the secret under the UUID in SecretStorage, record `{name: uuid}` in
  `cloud_settings.json`, mark it active.
- **Forgetting a key** ("Forget this key", gated by a yes/no confirm modal):
  delete the secret from SecretStorage and its entry from
  `cloud_settings.json`; if it was active, the vendor is left with no active
  key (next `api_key.request` re-triggers the reactive add flow).
- **Making a key active** ("Make active"): flips `active` in
  `cloud_settings.json`; no SecretStorage change.
- Answering `api_key.request {vendor}`: look up `active` for that vendor,
  `SecretStorage.get(uuid)`; if none configured, fall back to the reactive
  add flow above (preserves the original "ask when nothing is configured
  yet" behavior while adding proactive management on top).
- Answering `api_key.revoke {vendor}`: forget whichever key is currently
  active for that vendor.

#### The two halves can drift — pruning missing keys

A key is stored in two places with different lifetimes, and only one of them
is namespaced by the extension's identity:

| Half | Where | Survives an extension rename? |
| --- | --- | --- |
| name → UUID map, `active` | `~/.kodo/etc/cloud_settings.json` | **yes** — a plain file |
| the secret | VS Code SecretStorage, keyed by UUID | **no** — namespaced per `publisher.name` |

Renaming the VSIX (`stanislavmorozov.kodo` → `stanislavmorozov.vs-kodo`,
July 2026) therefore orphaned every secret stored before it, while
`cloud_settings.json` kept listing those keys as configured and active. Since
the Cloud AI tab renders its "Active" badge straight off that file and never
verified the secret behind the UUID, an unusable key looked perfectly healthy
and *every* cloud turn popped the reactive "enter your API key" prompt with no
explanation; cancelling it answers `api_key.request` with `error: cancelled`,
which the server surfaces as `RuntimeError: API key request rejected`. VS Code
grants no cross-extension SecretStorage access, so an orphaned secret cannot
be migrated — only detected.

**Pruning** (`cloudCredentials.pruneMissingKeys`) resolves every configured
UUID and deletes the entries whose secret is gone, clearing `active` when it
was one of them, then reports what it dropped so the extension can show a
single warning naming each removed key. It runs on `hello.ack`, when the Kōdo
Settings panel is opened (before the key lists are read), and for the
requested vendor at the top of `api_key.request` handling — so the prompt that
follows is the honest fallback for a vendor with nothing configured.

Guard rails: a SecretStorage read that *throws* (locked keychain, backend
hiccup) is never counted as a missing key — configuration is not deleted on a
read failure; and the removals are applied to a freshly re-read file, only
where the name still maps to the same dead UUID, so a key added while the
(awaited) secret reads were in flight is not clobbered.

### 6a. HuggingFace access token management (kodo-vsix only)

HuggingFace tokens follow the same pull-protocol pattern as cloud API keys
but are simpler: single-purpose (no vendor concept), single token active at a
time, and optional (public repos don't need one). Managed in the "HuggingFace"
tab of the Kōdo Settings panel.

- `~/.kodo/etc/hf_tokens.json` (kodo-vsix-owned): a map of token UUIDs to
  friendly names, plus which one is active:
  ```json
  { "tokens": { "3fa8...uuid": "work", "9c21...uuid": "personal" },
    "active": "3fa8...uuid" }
  ```
- The actual secret lives in VS Code `SecretStorage`, keyed by the UUID.
- **Adding a token** (via "Add new token" button in Kōdo Settings →
  HuggingFace): prompt for a friendly name and the token secret, generate a
  UUID, store the secret in SecretStorage, record `{uuid: name}` in
  `hf_tokens.json`, mark it active.
- **Removing a token** ("Remove this token"): delete the secret from
  SecretStorage and its entry from `hf_tokens.json`; if it was active, pick
  the first remaining token as the new active (or leave none if empty).
- **Activating a token** ("Make active"): flips `active` in `hf_tokens.json`.
- Answering `hf_token.request` (WS_PROTOCOL.md §6.5): look up `active` UUID,
  `SecretStorage.get(uuid)`; if none configured, respond with empty string —
  the download proceeds unauthenticated (works for public repos).
- Answering `hf_token.revoke` (WS_PROTOCOL.md §6.6): remove the currently
  active token entirely (same as the "Remove this token" action) and show a
  warning notification to the user.

The server sends `hf_token.request` on the **control connection** before
every download (install, resume, or update) — not on session connections,
because model downloads are window-global. The extension responds
immediately with the active token or empty string.

**Gated repos without a token:** if the user attempts to download a gated
model without configuring a token, the download fails with a clear error
message ("is a gated repository — provide an HF access token with access
to it"). The user can then add a token through the HuggingFace settings tab
and retry.

Only one key per vendor may be active at a time; only Anthropic is wired up
today (single-vendor cloud registry, §3), but the shape is per-vendor from
the start.

---

## 7. The kodo-vsix sidebar layout (kodo-vsix only)

`src/sidebar-provider.ts` is a single plain-JS webview — a string-embedded
`<script>`, not a bundled module, which is why it carries hand-maintained
copies of a few helpers rather than importing them (§4.4, §4.6).

### 7.1 Three bands, one scroll region

Until 2026-09-10 the sidebar was one long scrolling document. With enough
installed local LLMs (or cloud providers) the card list simply pushed the
connection status, the session buttons and the local/cloud radios off the top
of the view, where they could only be reached by scrolling back. The body is
now a **flex column of three bands**:

| Band | Element | Scrolls? | Holds |
|---|---|---|---|
| 1 | `#header` | no (see below) | status row, the three session/settings buttons, the local/cloud radios, then `#mode-fixed` |
| 2 | `#scroll-area` > `#cards-section` | **yes — the only one** | local LLM cards, or cloud provider cards |
| 3 | `#footer-section` | no | cloud mode's "Select LLM model" band; empty (`:empty { display: none }`) in local mode |

`#mode-fixed` is what each mode pins into band 1: in local mode the
llama.cpp install/start/stop button, "Local inference settings" and the
version line; in cloud mode the "heads up before you switch to cloud AI"
disclaimer and the "Cloud AI settings" button. Both close with an `<hr>`.

**The flex declarations are load-bearing, in a way that is easy to undo by
accident:**

- `#scroll-area { flex: 1 1 0 }` — the **`0` basis orders the degradation**.
  Flexbox shares a shortfall out in proportion to each item's flex-basis, so
  with `flex-basis: auto` this band and the header would be squeezed together
  on any sidebar too short for both — including comfortably sized ones, since
  the card list's natural height is large. With basis `0` this band absorbs
  none of the shortfall and merely takes the leftover space, so the header
  keeps its full height until there is none left.
- `#scroll-area { min-height: 0 }` — separately required. Without *some*
  non-`auto` min-height a flex item cannot shrink below its content, so the
  band would grow to fit every card and nothing would ever scroll. This was
  the original bug.
- `#header { flex: 0 1 auto; min-height: 0; overflow-y: auto }` — full height
  whenever it fits; shrinks and scrolls internally **only** after band 2 has
  given up everything. A sidebar sharing its column with several other views
  can genuinely be shorter than band 1 + band 3, and nothing may become
  unreachable.
- `#footer-section { flex: 0 0 auto }` and **no `overflow`** — it never
  shrinks (it is the band that is meant to stay anchored) and must never
  establish a scroll container, because the model picker's dropdown
  deliberately overflows *upward* out of this box (§7.2).

Degradation order is therefore: card list, then header, never the footer. At
every viewport the three bands sum exactly to the height — nothing is clipped.

`renderCards()` rebuilds all three bands on every state push, so it explicitly
carries across the two things a rebuild would otherwise destroy: the scroll
position of band 2, and which model search box had focus (its text lives in
`_pickerUi`, outside the DOM, for the same reason). Without that, an unrelated
update — a session's stage ticking over, a llama.cpp status change — would
yank the list back to the top mid-scroll or wipe a half-typed query.

### 7.2 Cloud mode's "Select LLM model" band

Band 3 renders the **active** cloud vendor's model selection: the
`models.cloud_uniform` checkbox ("Use the same LLM for all agents", §3c) and,
when it is unchecked, the four `models.cloud` per-tier rows (§2) as a compact
caption-over-picker stack. The four tiers' `EFFORT_EXAMPLES` blurbs are
deliberately omitted — there is no room at sidebar width.

Which picker each row gets follows the same vendor-shape split as the Kōdo
Settings panel:

- the seven compiled-in vendors get a plain `<select>` over their
  `cloudRegistry` entry (`makeModelSelect`), falling back to the first model
  when the stored id is not in the list, exactly as `EffortSection` does;
- OpenRouter and Bedrock get `makeCatalogPicker`, a search-as-you-type
  combobox — the sidebar twin of `CatalogModelPicker` (§3a) — because a
  several-hundred-option `<select>` is unusable at any width. Its dropdown
  opens **upward** (`bottom`, not `top`), since a bottom-anchored section has
  no room below it and `body { overflow: hidden }` would clip it.

A vendor in neither the registry nor the catalog vendors (a not-yet-supported
one) renders no band at all.

**Payload note.** The two fetched catalogs are hundreds of entries each and
would otherwise ride along on every unrelated sidebar update. `SidebarState`
holds them, but `SidebarProvider._post` narrows them to the *active* vendor's
rows, as `cloudCatalogOptions` — the same "derive it host-side" move
`_computeLocalWarnings` makes (§4.6). Host-side the band is wired through
`extension/cloud-ai-settings.ts`'s `cloudModelStateForSidebar()`, pushed from
`pushCloudAiSettingsState()` so both surfaces refresh together.

