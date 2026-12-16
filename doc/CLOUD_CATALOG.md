# Cloud model catalog

How Kōdo learns which cloud LLMs exist and what it needs to know about each one.
This replaces the compiled-in `CloudLLMEntry` tuples in
`src/kodo/llms/_cloud_registry.py`, the per-vendor price tables in
`src/kodo/llms/<vendor>/_usage.py`, the per-model sets inside the plugins, and
the per-tier model ids in `src/kodo/server/_config.py` and kodo-vsix
`src/extension/settings-io.ts`.

Scope: the seven direct vendors `anthropic`, `openai`, `meta`, `google`,
`alibaba`, `deepseek`, `kimi`. OpenRouter keeps its own fetched catalog
(`kodo.llms._openrouter_catalog`, §9). AWS Bedrock keeps its own fetched,
region-scoped catalog (`kodo.llms._bedrock_catalog`), completed from Kōdo's
Bedrock table and AWS's Price List (doc/LLM_REGISTRY.md §3b); D1–D4 apply to
it in that form.

## 1. Decisions

The user decided these on 2026-12-13; they are not open.

| # | Decision |
|---|---|
| D1 | Pickers show **every drivable model the vendor's API lists, hiding models the vendor marks deprecated or shutdown-dated**. A model whose price is unknown is still shown, as "price unknown". |
| D2 | The default model of each effort tier (`low`/`medium`/`high`/`max`) comes from a **hardcoded ordered preference list per vendor per tier**. The first id present in the live catalog wins; if none is present, the first visible catalog model wins. A user's stored pick that is absent from the catalog falls back to the tier default, with a warning. |
| D3 | Facts the vendor's own API does not provide come from **Kōdo tables only** — never from OpenRouter's catalog or any other third party. |
| D4 | Before a vendor's catalog has been fetched, Kōdo uses a **generated, checked-in snapshot** per vendor (§6). |
| D5 | `Usage.input_tokens` means *uncached* input, as its docstring already says. The OpenAI-shaped plugins (openai, meta, google, alibaba, deepseek, kimi) currently store the vendor's total prompt count, which already contains cached tokens, so cached tokens are billed twice. Each of those plugins subtracts its cached-token count. |

A fact is taken from a Kōdo table only when the vendor's API does not provide
it, or does not provide all the data Kōdo needs. Those are the only two
acceptable reasons.

## 2. Package layout

New package `kodo.llms.cloud_catalog` (files prefixed `_`, `__init__.py` +
`py.typed`, `__all__`). It imports nothing from the vendor packages, so every
vendor package can import it.

| Module | Contents |
|---|---|
| `_types.py` | `CloudPriceTier`, `CloudPricing`, `CloudModelInfo`, `CloudThinkingFamily` (moved from `kodo.llms._cloud_thinking`) |
| `_source.py` | `CloudCatalogSource` ABC (§3) |
| `_store.py` | `CloudCatalogStore`: user cache + shipped snapshot, read path merges tables (§5) |
| `_view.py` | `CloudCatalogView`: what a plugin is handed (§7) |
| `_refresh.py` | `refresh_cloud_catalog`, staleness (§8) |
| `__main__.py` | snapshot generator CLI (§6) |
| `snapshots/<vendor>.json` | shipped snapshots (package data; `pyproject.toml` already includes `src/kodo/**/*.json`) |

Each vendor package `kodo.llms.<vendor>` adds:

| Module | Contents |
|---|---|
| `_catalog.py` | `<Vendor>CatalogSource(CloudCatalogSource)` — the API fetch, filter, and `enrich` |
| `_catalog_table.py` | the Kōdo tables for facts the API lacks (prices, blurbs, thinking tiers, …), each row with a `# source: <URL>, <YYYY-MM-DD>` comment |

and exports one instance as `CATALOG_SOURCE` from its `__init__.py`.
`kodo.llms._cloud_registry` maps vendor key → `CATALOG_SOURCE` by importing the
vendor module lazily (same `importlib` pattern `kodo.llms._pricing` uses today),
so `kodo.llms` never imports a vendor SDK at import time.

## 3. Types

```python
@dataclass(frozen=True)
class CloudPriceTier:
    above_input_tokens: int   # 0 for the base tier; this tier applies when the
                              # call's total prompt (input + cache_read + cache_write)
                              # exceeds this many tokens
    input: float              # USD per 1M tokens, uncached input
    output: float             # USD per 1M tokens (reasoning tokens included)
    cache_write: float        # USD per 1M tokens; 0.0 if the vendor bills none
    cache_read: float         # USD per 1M tokens

@dataclass(frozen=True)
class CloudPricing:
    tiers: tuple[CloudPriceTier, ...]   # ascending above_input_tokens, first is 0
    source: str                         # "api" | "table"
    def cost(self, usage: Usage) -> float: ...   # picks the highest tier whose threshold the prompt exceeds

@dataclass(frozen=True)
class CloudModelInfo:
    vendor: str
    model_id: str                 # the string sent to the API; also the lookup key
    name: str                     # display name; table, else the model_id
    description: str = ""
    recommendation: str = ""      # "when to pick this" blurb; table only
    context_window: int = 0       # max input tokens; 0 = unknown
    max_output_tokens: int = 0    # 0 = unknown
    pricing: CloudPricing | None = None   # None = price unknown (D1)
    thinking_tiers: tuple[str, ...] = ()  # tiers THIS model accepts, in the vendor's
                                          # vocabulary; () = no tier control on this model
    thinking_default: str = ""            # this model's own default tier, "" = unknown
    hints: dict[str, str | int | float | bool] = field(default_factory=dict)
                                  # vendor-private request-shape facts the vendor's
                                  # plugin reads (e.g. anthropic "thinking_mode":
                                  # "adaptive"|"enabled"|"none"); JSON-serialisable
    created: int = 0              # unix seconds; 0 = unknown
    deprecated: bool = False      # hidden from pickers (D1), still resolvable by id
    def to_json(self) -> dict[str, object]: ...
    @classmethod
    def from_json(cls, raw: dict[str, object]) -> CloudModelInfo | None: ...

@dataclass(frozen=True)
class CloudThinkingFamily:      # moved here unchanged in meaning
    family: str                 # client-facing slug, e.g. "anthropic_effort"
    tiers: tuple[str, ...]      # the vendor's full ordered vocabulary, lowest first
    default: str                # session default tier
```

The vendor's session-wide tier list stays **vendor-scoped** (one session uses
several of a vendor's models in one turn). `CloudModelInfo.thinking_tiers` is
the per-model subset; each plugin clamps the session tier to it (§7).

### `CloudCatalogSource`

```python
class CloudCatalogSource(ABC):
    vendor: str                                   # abstract property
    display_name: str                             # "Anthropic", ...
    model_prefix: str                             # pricing dispatch for ids absent
                                                  # from every catalog (old session logs)
    thinking_family: CloudThinkingFamily | None
    tier_preferences: Mapping[str, tuple[str, ...]]   # D2; keys low/medium/high/max

    @abstractmethod
    async def fetch(self, api_key: str, session: aiohttp.ClientSession) -> list[CloudModelInfo]:
        """Call the vendor API; return API facts ONLY, already filtered to
        drivable models (D1), deprecated ones included with deprecated=True,
        in display order (flagship first). Raises on HTTP/parse failure."""

    @abstractmethod
    def enrich(self, model: CloudModelInfo) -> CloudModelInfo:
        """Fill fields the API left empty from _catalog_table.py. API values win
        unless the vendor package documents why a table value must override."""

    @abstractmethod
    def table_pricing(self, model_id: str) -> CloudPricing | None:
        """Price for an id that is in no catalog (e.g. a retired model in an old
        session log), by the table's own prefix rules; None if unknown."""
```

The store keeps **API facts only** (what `fetch` returned) and calls `enrich` on
every read. Updating a Kōdo table therefore takes effect on upgrade without a
re-fetch, and a stale table can never overwrite a fresher API value.

## 4. Public API in `kodo.llms`

Every function that reads a catalog takes `kodo_dir: Path` (the `~/.kodo`
directory, as the local registry and the OpenRouter catalog already do).
Callers pass `kodo.project.kodo_user_dir()`.

| Function | Returns |
|---|---|
| `get_cloud_registry(kodo_dir)` | `dict[vendor, tuple[CloudModelInfo, ...]]` — visible (non-deprecated) enriched models of the seven catalog vendors |
| `get_cloud_entry(vendor, model_id, kodo_dir)` | one enriched model, deprecated included; `None` if absent |
| `find_cloud_vendor(model_id, kodo_dir)` | vendor key whose catalog holds the id, else `None` |
| `get_cloud_tier_default(vendor, tier, kodo_dir)` | D2 resolution; `""` if the vendor has no models at all |
| `get_cloud_catalog_status(vendor, kodo_dir)` | `fetched_at: float \| None` (None = snapshot) and the last refresh error, if any |
| `get_cloud_vendor_display_name`, `get_cloud_vendor_module` | unchanged |
| `refresh_cloud_catalog(vendor, api_key, kodo_dir)` | §8 |

`CloudLLMEntry` is removed; every caller moves to `CloudModelInfo`.
`kodo.llms._cloud_thinking` keeps `cloud_thinking_family/tiers/default_tier`
and `CLOUD_THINKING_FAMILIES`, now built from each source's `thinking_family`
(plus the OpenRouter and Bedrock entries, which stay in that module).

### Pricing

`compute_cost(usage)` (`kodo.llms._pricing`): find `usage.model` in the
catalogs (default `kodo_user_dir()`, since `Usage.usd_cost` is a property with
no directory) → `info.pricing.cost(usage)` (a `source: "table"` price is looked
up again with `table_pricing` at call time, since the catalog memoises the price
enriched at its first read and a table price can change by date — Google's);
else the source whose
`model_prefix` matches → `table_pricing`; else `0.0`. `provider_reported_cost`
still wins, unchanged. The per-vendor `compute_cost` functions and `_PRICING`
lists go away.

## 5. Store

`~/.kodo/etc/cloud-models/<vendor>.json`:

```json
{"schema": 1, "vendor": "anthropic", "fetched_at": 1765650000.0, "models": [<CloudModelInfo.to_json()>, ...]}
```

Read order per vendor: that file if it parses and `schema` matches, else the
shipped snapshot. Parsed results are memoised by file path + mtime, so the
per-dispatch lookups stay cheap. A write goes through a temp file + `os.replace`.
A refresh failure never touches the file (last-known-good wins, as the
OpenRouter catalog already does).

## 6. Snapshots (D4)

`src/kodo/llms/cloud_catalog/snapshots/<vendor>.json`, same shape as the user
cache plus `"generated_at"`, `fetched_at: null`. Generated, never hand-edited:

```
python -m kodo.llms.cloud_catalog --keys-file ~/.kodo/dev/cloud-keys.json [--vendor anthropic ...]
```

The keys file is `{vendor: secret}` (written by kodo-vsix's development-host
command "Kōdo (dev): Export Cloud API Keys"); without `--keys-file` the CLI
reads each vendor's key from the same environment variables kodo-headless
uses (`kodo.headless` credential names). It never prints a key. It writes only
the vendors it fetched successfully and reports the rest.

## 7. Plugins

Each cloud plugin factory in `kodo/runtime/_engine/_llm.py` passes the plugin a
`CloudCatalogView(vendor, kodo_dir)`:

```python
class CloudCatalogView:
    def models(self) -> tuple[CloudModelInfo, ...]   # visible, enriched
    def get(self, model_id: str) -> CloudModelInfo | None   # deprecated included
```

* `supported_models` returns `[m.model_id for m in view.models()]`.
* Per-model request shape (adaptive vs budget thinking, `enable_thinking`,
  whether an effort parameter is sent, `max_tokens` ceilings) is read from
  `view.get(model)` — its `thinking_tiers`, `max_output_tokens` and `hints` —
  never from a hardcoded model-id set.
* Tier clamping: if the session tier is not in `info.thinking_tiers`, use the
  highest supported tier below it, else the lowest supported tier above it; if
  `thinking_tiers` is empty, send no tier parameter. A model absent from the
  catalog gets the vendor's request shape with the session tier unclamped.
* D5: `input_tokens` = vendor prompt count − cached tokens (never below 0).

## 8. Refresh

`refresh_cloud_catalog(vendor, api_key, kodo_dir) -> CloudCatalogRefresh`
(`models`, `error: str | None`): one `aiohttp` session, 30 s total timeout,
`fetch` → write the store. On any exception: log a warning without the key,
keep the store, return the error text. A fetch that keeps no model at all is
a failure too (a renamed vendor field that empties the filter must not blank
every tier default); the snapshot CLI likewise writes no empty snapshot.
`CATALOG_TTL_SECONDS = 12 * 3600`.

Triggers:

1. **kodo-vsix, on every `hello.ack`**: for each catalog vendor with an active
   key whose status is `fetched_at: null` or older than the TTL, send
   `cloud.models.refresh` (one at a time, silent on failure).
2. **kodo-vsix, when a key is added or made active**: refresh that vendor.
3. **kodo-vsix, the vendor tab's "Refresh model list" button**.
4. **kodo-vsix, an hourly sweep** while the window is open (repeats trigger 1:
   only catalogs older than the TTL are refreshed, so one is at most ~13 h old).
5. **Server, opportunistic**: when a session's plugin factory resolves a key for
   a vendor whose catalog is stale, start a background refresh (one in flight
   per vendor; never awaited by the turn).
6. **kodo-headless / kodo-harbor**: at startup, refresh the selected vendor
   with its environment key (awaited, 20 s cap, non-fatal), before validating
   the model id.

The server never stores a key. Triggers 1–4 carry the key in the request
exactly like `bedrock.models.refresh` does today, because a control-channel
handler has no session to pull a key over.

## 9. Wire protocol

`hello.ack`'s `cloud_registry` (and the `cloud.models.refresh.ack` below) carry,
per vendor:

```json
"anthropic": {
  "display_name": "Anthropic",
  "fetched_at": 1765650000.0,            // null = shipped snapshot
  "refresh_error": null,                 // last refresh failure text, or null
  "tier_defaults": {"low": "...", "medium": "...", "high": "...", "max": "..."},
  "models": [{
    "model_id": "claude-opus-5-5", "name": "Claude Opus 5.5",
    "description": "...", "recommendation": "...",
    "context_window": 1000000, "max_output_tokens": 128000,
    "pricing": {"input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.2} | null,
    "thinking_tiers": ["low", "medium", "high", "xhigh", "max"], "thinking_default": "medium"
  }],
  "deprecated_model_ids": ["claude-opus-4-5-20251101"]
}
```

`pricing` on the wire is the base tier only (USD per 1M tokens); `null` means
"price unknown".

`deprecated_model_ids` lists the vendor's deprecated catalog models (hidden
from `models`, in catalog order), so a client can tell a stored pick that
still works (deprecated: the server runs it as-is, §10) from one the catalog
no longer lists (the server falls back to the tier default).

`config.reload.ack` carries the whole `cloud_registry` again, computed under
the reloaded settings: a setting can move `tier_defaults` (Meta's
`meta_contributor_tier`), and the client replaces its copy as it does with a
`cloud.models.refresh.ack` registry.

New control message `cloud.models.refresh` — request `{vendor, api_key}`, reply
`{"type": "cloud.models.refresh.ack", "vendor": ..., "ok": bool, "error": str | null, "registry": <that vendor's object above>}`.
An unknown vendor or an empty key is a reply with `ok: false`, not an error frame.

OpenRouter keeps `openrouter_catalog` / `openrouter.models.refresh`; Bedrock
keeps `bedrock_catalog` / `bedrock.models.refresh`.

## 10. Settings

* A fresh `settings.json` no longer contains tier model ids for the seven
  catalog vendors (`models.cloud.<vendor>` absent or `{}`); OpenRouter keeps
  `openrouter/auto`, Bedrock keeps its current defaults.
* Model resolution (`kodo.runtime._llm_selection`): stored pick for the tier →
  if present in the catalog (deprecated included) use it; else the tier default
  (D2) and a `WARNING` log naming the vendor, tier and missing id. A stored id
  that is merely deprecated keeps working.
* `Config.default_settings()` and the session change element
  (`runtime/_engine/_binding.py`) compare against the resolved tier defaults,
  not compiled-in ids.
* kodo-vsix drops `DEFAULT_CLOUD_MODELS` and reads `tier_defaults` from
  `cloud_registry`.

## 11. Who changes what

| Branch | Repo | Owns |
|---|---|---|
| `dev/cloud-catalog-core` | kodo | §2–§10 except the vendor fetches: `cloud_catalog` package, registry/pricing/context/thinking rewiring, engine view injection + opportunistic refresh, server payload + `cloud.models.refresh`, settings/selection, headless/harbor startup refresh, one *table-backed* `CATALOG_SOURCE` per vendor that reproduces today's tuple, prices and thinking families with no network call, snapshots generated from those, tests, docs |
| `dev/cloud-catalog-vsix` | kodo-vsix | the client side of §8–§10 |
| `dev/cloud-catalog-<vendor>` | kodo | that vendor's real `fetch`, `_catalog_table.py` with current facts, plugin per-model logic from `CloudCatalogView`, D5, tier preferences, thinking vocabulary, live snapshot, tests, that vendor's doc sections |
| `dev/cloud-catalog-openrouter` | kodo | OpenRouter catalog: pagination, drivable-model filter, max output, per-model reasoning tiers/default, expiry |

## 12. Implementation notes (`dev/cloud-catalog-core`)

Choices the sections above left open, as implemented. Each keeps today's
behavior unless the design said otherwise.

**Package and lookup**

* `kodo.llms.cloud_catalog` has three modules beyond §2: `_sources.py`
  (`CATALOG_VENDORS` — the seven keys in picker order, also the order of
  `cloud_registry` — and `catalog_source(vendor)`, the lazy
  `importlib.import_module("kodo.llms.<vendor>").CATALOG_SOURCE` lookup),
  `_table.py` (`table_price`, `price_by_prefix`, `fill_from_table` — the
  "API value wins, table fills the gap" merge every vendor's `enrich` uses)
  and `_cli.py` (`run_snapshot_cli`, run by `__main__.py`). The lookup lives
  in the package, not in `_cloud_registry`, because the view and the refresh
  need it and the package must not import its parent's modules;
  `_cloud_registry` uses it.
* `CloudCatalogSource.live` (default `True`): the table-backed sources of this
  branch return `False`. A non-live source needs no key (the CLI and
  `refresh_cloud_catalog` accept an empty one), and the **automatic**
  triggers — the server's opportunistic refresh and kodo-harbor's host-side
  startup refresh — skip it, since a refresh could only rewrite the same list.
  Explicit triggers (`cloud.models.refresh`, the CLI) still run it. A vendor
  branch deletes its override when its live `fetch` lands.
* The environment-variable table (`resolve_vendor_api_key`,
  `vendor_credential_env_names`) moved from `kodo.headless` to `kodo.common`,
  which both `kodo.headless` (still re-exporting it) and `kodo.llms` may
  import.
* `CLOUD_THINKING_FAMILIES` is a lazy `Mapping`, built from the sources on
  first access, so importing `kodo.llms` imports no vendor package.
* `# source:` comments in the table-backed `_catalog_table.py` files are one
  per table, covering every row of it (a row from another source carries
  its own), since every row of a table came from the same place. Where no
  vendor page exists — Kōdo's own blurbs and tier preferences, prices
  hand-picked from aggregators, or Anthropic's model list and prices, whose
  page was never recorded — the comment names that origin instead of a URL.
  Each vendor branch replaces its table with per-row vendor citations (§11).
* The CLI writes to the package's `snapshots/` by default; `--out-dir`
  overrides it. Exit status `1` when any selected vendor was not written,
  `2` for an unreadable keys file.

**Store and refresh**

* The memo key is the file's (inode, mtime_ns, size); the snapshot is read
  once per process.
* A cache write also records `"snapshot_generated_at"`: the `generated_at`
  of the snapshot shipped at that moment. A cache whose recorded value is
  older than the shipped snapshot's (an upgrade superseded it) loses to the
  snapshot until the next refresh rewrites it, so a model list a release
  adds or retires takes effect on upgrade without a re-fetch, like a table
  update. A cache without the key keeps winning. The comparison uses only
  the two snapshot stamps, never the local clock, so a wrong clock cannot
  hide a fresh cache. A cache file whose `vendor` differs from its name is
  ignored like a schema mismatch.
* `refresh_error` is kept **in process only** (per `~/.kodo` directory and
  vendor) and cleared by the next successful refresh; it is not persisted.
* The key is replaced by `***` in any error text before it is logged or
  returned (an exception message may echo a URL or header).
* `refresh_cloud_catalog` also returns an error, without touching the store,
  for an unknown vendor and for a live source given an empty key.
* `refresh_cloud_catalog_in_background(vendor, api_key, kodo_dir)` holds one
  task per (directory, vendor); it is public so the engine's trigger stays a
  one-line call. It starts nothing within `CATALOG_RETRY_COOLDOWN_SECONDS`
  (15 min) of that vendor's last failed refresh, so a key that can chat but
  not list models, or a network outage, does not turn every dispatch into a
  vendor request and a warning. Explicit refreshes ignore the cooldown; a
  successful one lifts it.
* Refreshes are numbered as they start. One that finishes after a
  later-started one already finished (a slow background refresh overtaken
  by an explicit one) writes neither the cache nor `refresh_error`.

**Resolution and settings**

* `get_cloud_tier_default` considers visible models only: a deprecated
  preferred id is skipped like an absent one.
* For a catalog vendor a tier no longer borrows another tier's pick (the old
  `medium`/`high`/`max`/`low` fallback); an unpicked tier runs its default.
  With an empty catalog the stored pick is used as-is, and with neither the
  capability name (today's last resort). OpenRouter and Bedrock keep the old
  fallback.
* The missing-pick `WARNING` is logged once per (vendor, tier, id) per
  process; resolution runs on every dispatch.
* The "one model for all" pick (`models.cloud_uniform.<vendor>.model_id`)
  follows D2 too: for a catalog vendor it runs only while the catalog holds
  it (deprecated included, or the catalog is empty). Otherwise a `WARNING`
  is logged once per (vendor, id) and each tier resolves as if the shortcut
  were off — its stored pick, else its default — so the per-tier picks the
  user kept are honoured before the defaults.
* `CloudCatalogSource.tier_preferences_for(settings)` (added by
  `dev/cloud-catalog-meta`) returns the preferences that apply under the
  effective settings; the default ignores them and returns
  `tier_preferences`. `get_cloud_tier_default` and `resolve_cloud_tier_model`
  take an optional `settings` (`None` = a fresh install's), and every caller
  that has settings passes them: `resolve_model_key`, the change element
  (which compares the tier it resolves this way with
  `Config.default_settings()`'s fresh-install defaults, so a setting that
  moves a default lists the tier), and the `tier_defaults` of `hello.ack` and
  `cloud.models.refresh.ack` (built from the settings read for that frame).
  Meta's override puts the contributor-capable models first while
  `meta_contributor_tier` is on.
* `resolve_model_key(settings, capability, kodo_dir)` gained the directory; the
  catalog-vendor half is public as `resolve_cloud_tier_model`, which the
  change element also uses: a cloud card's tier row shows the model the tier
  actually runs, compared with `Config.default_settings()`'s resolved
  defaults, so neither an unpicked tier nor a missing pick (which runs the
  default) is listed.

**Pricing**

* A catalogued model whose `pricing` is `None` falls back to its vendor's
  `table_pricing` by prefix, then `0.0`.
* `compute_cost(usage, kodo_dir=None)` reads `kodo_user_dir()` when no
  directory is given, so `kodo.llms` now imports `kodo.project`.

**Plugins**

* The engine's plugin factories take `(api_key, settings, key_source,
  kodo_dir)`; each catalog plugin's constructor takes the view as its second
  argument.
* A tier of `""` (model takes none) omits the field: OpenAI/Meta send
  `reasoning` with `summary` only; Google/DeepSeek omit `reasoning_effort`;
  Alibaba omits `extra_body.reasoning_effort` (`enable_thinking` comes from the
  catalog hint, `True` when absent); Kimi sends the `extra_body` thinking
  switch instead.
* Anthropic: `thinking_mode` `"adaptive"` | `"enabled"` | `"none"`; a model
  absent from the catalog gets `"enabled"` (budget thinking), as today;
  `"none"` sends no `thinking`. `max_tokens` is capped at `max_output_tokens`
  when that is known (`0` for the table-backed sources, so no cap; the live
  Anthropic catalog fills it from the Models API's `max_tokens`).
* Kimi: a model absent from the catalog gets `reasoning_effort` with the tier
  unclamped (§7); before, every model other than `kimi-k3` got the
  `extra_body` switch.
* Table-backed `thinking_default` is the family default for a model with
  tiers and `""` for one without.

**Wire and clients**

* `cloud.models.refresh` replies from a background task (as
  `bedrock.token.generate` does), because the connection registry runs a
  connection's control handlers one at a time and a fetch may take 30 s.
* `cloud.models.refresh` with an unknown vendor (including `openrouter` and
  `bedrock`) replies `registry: null`; with an empty key it replies `ok:
  false`, `error: "No API key"` and the vendor's current object, for live and
  table-backed sources alike.
* kodo-headless stays a pure client: its startup refresh is a
  `cloud.models.refresh` it sends right after `hello`, only when `hello.ack`'s
  `cloud_registry` lists the run's vendor; it validates no model id (as
  before). kodo-harbor refreshes inside `BenchModel.resolve` on the host's
  `~/.kodo` before checking the id; `list-models` does not refresh, and the
  server's benchmark sessions (`harbor.run`) pass `refresh_catalog=False`,
  since their environment may hold a placeholder instead of the key (the key
  is still in VS Code) and the server keeps its catalogs fresh itself.
* An unusable cache file (corrupt, wrong schema or vendor) is logged once per
  rewrite, not on every lookup.
