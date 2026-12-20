# Adding a Built-in Local LLM

> What a catalog entry *is* — the file format, the knobs, MTP heads, thinking
> families, the startup purge: [LLM_REGISTRY.md](LLM_REGISTRY.md) §4. How its
> GGUF gets downloaded: [LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md). How
> llama-server is launched for it: [LOCAL_INFERENCE.md](LOCAL_INFERENCE.md).
>
> **This document is about models that ship *in the repo*** — files under
> `src/kodo/llms/local_registry/catalog/`. A user adding a model to their own
> `~/.kodo/local_llms/` does that through the Model Importer agent
> ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.0b), not by following this guide.

> **Update 2026-12-19:** a catalog entry can also run on DwarfStar
> (`"engine": "ds4"`) instead of llama.cpp. Such an entry follows
> [DS4_BACKEND.md](DS4_BACKEND.md) §5 instead of this guide's knob,
> `llamacpp_version` and thinking rules: it lists only ds4 knobs, has
> `llamacpp_version` 0, and needs a pinned `Ds4ModelSpec` in
> `kodo.llms.ds4._models` (repo commit, file or shards, size, SHA-256). The
> first family is `catalog/DeepSeek-V4.1-Flash-1214/`. **Since 2026-12-20 kodo
> ships only ready-made DwarfStar-layout GGUFs** (antirez's, the ones the
> pinned DwarfStar's `download_model.sh` fetches, which also lists their
> sizes and SHA-256s where it knows the file). A split one is merged while it downloads
> (DS4_BACKEND.md §3b). unsloth's llama.cpp-layout quants don't run on
> DwarfStar as published (§3a), and the converter that rebuilt them was
> removed (D18).
>
> **Update 2026-12-20:** the second DwarfStar family is
> `catalog/Qwen38-Flash-Next-DwarfStar/`. A DwarfStar family gets its own
> directory, never shared with llama.cpp entries of the same model (the
> directory decides the thinking family and the MTP heads), its own
> `ds4-context-<family>` knob in `_knobs_ds4.py` (every context knob owns
> `--ctx`, so an entry lists one), its own row in `DS4_THINKING_FAMILIES`
> (`_thinking.py`) plus its kodo-vsix tier labels, and an `_eras.py` date.
> When its GGUF has an MTP layer (`nextn_predict_layers` > 0) the entry lists
> `ds4-mtp` and sets `"mtp_supported": true` (DS4_BACKEND.md D23–D26).
> The third is `catalog/GLM-5.3-Flash/`: when DwarfStar intends a file to run
> fully resident on a 128 GB Mac and the measured streaming plan caches only
> part of its experts there, the entry sets
> `"knob_defaults": {"ds4-ssd-streaming": "off"}` (D34); a file resident only
> on a bigger Mac keeps streaming on. When `download_model.sh` lists no
> checksum for a file (GLM-5.3-Flash), the spec carries Hugging Face's LFS
> size and SHA-256, and the family README says DwarfStar does not confirm
> them (D29).
> The fourth is `catalog/Mistral-5-Flash-Preview/`: a family slug comes from
> the base model card's title when the repo uses a codename
> (`NemoChonk-Flash-422B-A24B-Preview` → `Mistral-5-Flash-Preview`, D36), and
> a model whose KV cache is large gets context options sized from its
> measured plans, since with SSD streaming every GiB of KV comes out of the
> expert cache (D37).
> The fifth is `catalog/Ergo/`: a model that only another DwarfStar branch
> loads gets that branch's commit as a `Ds4Build` in `kodo.llms.ds4._build`
> (added to `DS4_BUILDS`, with the tarball's SHA-256 and size) and names it in
> its spec's `build`; installing the model builds it beside the main build,
> and only that entry launches from it (D33). A model with no effort levels
> gets an on/off thinking row (D41), and a slow one a default context sized
> by how long it takes to fill (D40).

A working guide to adding a new local model family to kodo's shipped catalog,
or more quants to an existing family. It holds the rules and traps that came
out of the families added so far; the reference doc above explains the
mechanisms they protect. The repo's `add-local-llm` Claude Code skill
(`.claude/skills/add-local-llm/`) walks this procedure step by step and
bundles scripts for the GGUF and Hub reads.

## Contents

1. [What a change consists of](#1-what-a-change-consists-of)
2. [Facts come from the GGUF, not the card](#2-facts-come-from-the-gguf-not-the-card)
3. [Decisions that belong to the maintainer](#3-decisions-that-belong-to-the-maintainer)
4. [Deriving each field](#4-deriving-each-field)
   - [4a. Standalone MTP heads](#4a-standalone-mtp-heads-mtp_sidecarsjson)
5. [Thinking tiers](#5-thinking-tiers)
   - [5a. Release date and superseded families](#5a-release-date-and-superseded-families-_eraspy)
6. [The family README and the docs](#6-the-family-readme-and-the-docs)
7. [Verifying](#7-verifying)
8. [Traps](#8-traps)

## 1. What a change consists of

- One JSON file per quant at `catalog/<base_llm>/<name>.json`
  ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.0). The directory is the family slug
  and the file stem is the entry's `name`.
- For a new family, `catalog/<base_llm>/README.md`: everything the JSON can't
  say (§6).
- Optionally `catalog/<base_llm>/mtp_sidecars.json`, when the quant repo ships
  standalone MTP heads ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.0a; how to write
  it: §4a below).
- Thinking-tier wiring in `_thinking.py` (and possibly `_llama.py` and
  kodo-vsix), if the model has a usable thinking control (§5 below).
- For a new family, its release date and a superseded decision in
  `_eras.py` (§5a below). Required: kodo refuses to start without the date.
- A new private knob only if the model needs one: its own
  `_knobs_<family>.py`, registered in `_knobs_table._ALL_KNOBS`.
- Doc updates wherever families are enumerated (§6).

The most recently added families are the best working examples of the
current conventions:

```bash
git log --diff-filter=A --name-only --format='%h %ad' -- src/kodo/llms/local_registry/catalog | head -60
```

## 2. Facts come from the GGUF, not the card

Model cards and repo names leave things out. Ornith 1.5 35B-A3B's card never
mentions MTP, yet its GGUFs carry the layers. An `-MTP-GGUF` repo can lack
them, and two sizes of one family can be different architectures. The one
dependable source is the GGUF header itself, which you can read with an HTTP
range fetch of the file's first few MB, without downloading the model. A
248K-token vocabulary alone makes the header about 11 MB, so fetch in growing
windows. `kodo.llms.local.read_gguf_metadata` does exactly that, but it cuts
string values at 2000 characters (`_MAX_STRING_CHARS`), so it can't return a
full chat template. The skill's `gguf_header.py` can.

Record these for **every quant that will ship**, not just one per family:

| Header key / source | Drives |
|---|---|
| `general.architecture`, `<arch>.context_length` | `context_window`, which context knob applies (§4) |
| `<arch>.nextn_predict_layers`, `<arch>.nextn_shared_target_tensors` | `mtp_supported` / `spec-decoding-mtp`, and whether a head is usable (§4a) |
| `expert_count`, `expert_used_count` | dense vs MoE: the `gpu_tip` offload wording |
| `attention.head_count_kv` (often a per-layer array), key/value lengths, `kv_lora_rank`, sliding-window keys | the KV-cache estimate behind the memory fields |
| `tokenizer.chat_template` (full text) | thinking on/off and its default, thinking tags, tool-call format (§5) |
| the base model's page | license, original author |
| the quant repo's README | quantizer, the llama.cpp build the quants were made with, MTP/vision notes |
| `mmproj-*` files in the repo | vision companions, which the catalog can't declare (§8) |
| files under an `MTP/` folder or named `mtp-*` | standalone MTP heads (§4a); read each head's header **and tensor list** too |

For a Hugging Face safetensors repo (no GGUF), MTP shows up as `mtp.*` keys in
`model.safetensors.index.json`. `transformers`' `config.json` omits MTP
entirely, so don't look for it there.

## 3. Decisions that belong to the maintainer

Settle these with the person making the change. Don't pick them silently:

- **The quant ladder**, i.e. which rungs ship. The established precedent for a
  bartowski family is five rungs, BF16/Q8_0/Q6_K/Q5_K_M/Q4_K_M, plus a
  three-rung low-RAM tail. The tail is Q3_K_XL/IQ3_M/Q2_K_L on large models
  and Q3_K_L/IQ3_M/Q2_K on small ones, for the size reason in §8. Ornith 1.5
  and Ling-3.0-Flash follow it. Offer the closest existing family's ladder by
  the same quantizer, and quote sizes. **Update 2026-11-07:** bartowski's
  newer repos (per-tensor layouts, from about b11716) have no `_XL` builds
  and no embedding-at-Q8_0 `_L` builds, so the large-model tail doesn't
  exist there. Ornith15-122B briefly shipped IQ3_M/Q3_K_M/Q2_K instead,
  before its bartowski entries were dropped for a stale chat template (§8;
  `catalog/Ornith15-122B/README.md`). Pick the tail from the repo's actual
  sizes, not its names (§8).
- **The family slug (`base_llm`).** It's the group header kodo-vsix shows,
  and it keys the thinking tables. Offer the naming styles already in the
  catalog: `Qwen38-27B`, `Ornith15-9B`, or dotted names like
  `Laguna-S-2.1` and `Ling-3.0-Flash`.
- **Which standalone MTP heads ship**, when the repo has usable ones (§4a).
  Every listed head downloads automatically alongside the family's first
  installed quant, so each one costs every user of the family disk and
  bandwidth (Qwen38-Flash-Next's three heads total 14.7 GB). Quote sizes.
- **Whether to ship the card's sampling recommendation** as
  `knob_defaults`, when the card gives one (§4, `knob_defaults`). Quote the
  card's exact wording and whether the GGUF header's `general.sampling.*`
  keys agree.
- **Whether the new family supersedes an older one** (§5a), which moves the
  older family under "Historical LLM quants" in kodo-vsix. Name the older
  families in the same lab line and size class, if any.
- **Anything the facts leave open**: a model with no clear thinking
  mechanism, or a choice between quant repos.

Record each decision and its reason in the family README.

## 4. Deriving each field

Explain any non-obvious choice in the family README, not only in a commit
message.

- **`name` (the file stem)**: `<quantizer>-<slug-ish>-<quant>`, following the
  closest family's casing and separators (`bartowski-ling-3-0-flash-q4-k-m`).
  Treat it as permanent. It keys the download directory and every stored
  profile, active profile and knob selection, so renaming it later orphans all
  of them, and the next start's purge deletes the download
  ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.1b). There is no rename migration, by
  design.
- **`filename`**: the first shard of a split GGUF. **`size_hint`**: the sum
  of all shards in decimal GB, to three significant figures: one decimal
  from 10 GB up (`"77.8 GB"`), two below (`"5.54 GB"`).
- **`context_window`**: the header's `<arch>.context_length`. That is also
  the length the model **launches at**: the base args' `--ctx-size 0` means
  "the full trained length", and since llama.cpp #19070 an explicit 0 stops
  `--fit` from shrinking it. A native context above 256K therefore needs a
  private knob whose default caps `--ctx-size` (K2-Horizon-32B's
  `context-k2-horizon`, 128K default), or the default launch reserves the
  whole KV cache. `test_no_shipped_entry_launches_above_256k_by_default`
  enforces this. **Update 2026-12-07:** a maintainer can choose a longer
  default when the KV cache is small. Qwen4-35B-A3B launches at its native
  1M (~15.7 GB of q8_0 KV) through `context-qwen4`, which the test exempts
  by name in `_KNOBS_ALLOWED_ABOVE_CEILING`, with the reason. Quote that
  family's `min_memory`/`memory` and tips at the default context, not at
  128K.
- **`knobs`**: every id in `SHARED_KNOBS`, in that order (this includes
  `cpu-moe` even on dense models). Then add:
  - a context knob only if `context_knob_architectures()` maps one to
    **exactly** this `general.architecture` (§8);
  - `spec-decoding-mtp` plus `"mtp_supported": true` only when the quant's
    own header has `nextn_predict_layers > 0` and the layers aren't
    shared-target, checked per quant. These are the **built-in** MTP layers.
    Keep listing `spec-decoding-mtp` even when the family also has standalone
    heads: an entry file describes its own GGUF, and the head picker is
    attached only when the registry is served (§4a). Never write a
    `spec-decoding-mtp-head:…` id into an entry file.
- **`knob_defaults`**: `{"kv-cache": "f16"}` for F16/BF16 weights, `{}`
  otherwise ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.6a), plus sampling
  defaults only when the maintainer chose to ship the card's (§3). Most
  families keep the shared defaults. The Granite 4.2 cards insist on
  temperature 1.0 / top_p 0.95 for every task, and both sizes ship
  `{"tail-culling": "none", "temperature": "t10", "nucleus-sampling":
  "p095"}`. Ling-3.0-Flash's
  card asks for temperature 0.6 / top_p 0.95 / top_k 20, and it ships
  `{"temperature": "t06", "nucleus-sampling": "k20-p095", "tail-culling":
  "none"}`. Map the card's values onto existing knob options. If a value has
  no matching option, say so instead of adding one silently. Mind min-p:
  cards usually assume vLLM/SGLang, where min_p defaults to 0, but
  llama.cpp's own default is 0.05. Leaving `tail-culling` on `off` keeps the
  0.05, and only `none` turns it off. Record the choice and the card's
  wording in the README either way.
- **`llamacpp_version`**: the oldest llama.cpp build that runs the model
  **correctly for an agent**. This is often newer than the build the quants
  were made with. Check all four:
  1. when the architecture landed (`src/models/<arch>.cpp` history);
  2. whether llama.cpp's chat parser handles this template's thinking tags
     and tool calls (`common/chat.cpp` detection, `common/parsers/<family>.cpp`,
     and later fixes to both);
  3. whether MTP drafting works for the architecture (any `-md` standalone
     head needs at least b11330, [LLM_REGISTRY.md](LLM_REGISTRY.md) §4.0a);
  4. open upstream issues about the model.

  If a fix PR was closed unmerged, the PR's comments usually name what
  superseded it. Worked example: bartowski made the Ling-3.0-Flash quants at
  b10472, which loads the model. But until b11057 (llama.cpp #28682) a tool
  call emitted before `</think>` came back as reasoning text, so the agent
  loop saw no tool calls at all, and an invalid-UTF-8 byte piece 500'd the
  parse until b11063 (#29161, which replaced the closed #28724). The pin is
  11063 (`catalog/Ling-3.0-Flash/README.md`).
- **`min_memory` / `memory`** (GB, combined VRAM+RAM): total ≈ weights + KV
  cache at 128K + 1-2 GB compute. Compute the KV from the header: for each
  layer that has KV, `n_head_kv × (key_len + value_len) × bytes_per_element ×
  context`. Use the MLA latent (`kv_lora_rank + rope dim`) where present, and
  count recurrent/linear-attention layers (`head_count_kv = 0`) as about 0.
  Multiply by `<arch>.num_loops` for a looped model (§8), or, for a model
  that loops only a core (`loop.start`/`loop.end`/`loop.count`, Inkling 2
  Mini), count `block_count + (loop.count - 1) × (loop.end - loop.start)`
  slots and size each by its own attention type (§8). Large vocabularies
  also grow the compute buffer: Nanbeige's 166K vocabulary takes ~3 GB at 128K.
  **Update 2026-12-13:** that ~3 GB was measured with llama-server's automatic
  4 slots, because `kodo-memcheck` didn't add the `--parallel 1` every real
  kodo launch has. At one slot it is ~0.9 GB with a q8_0 cache (0.4 GB with
  f16), so budget about 1 GB of compute for such a vocabulary at 128K.
  Sparse-attention layers can carry a second, indexer cache as well: for
  `qwen4exp`'s QSA, llama.cpp stores a raw and a pooled
  `attention.indexer.key_length` key per cell per layer
  (`llama_memory_hybrid_idx`), which adds about 25% on Qwen4-35B-A3B. Read
  the architecture's `src/models/<arch>.cpp` memory setup when the header
  has `attention.indexer.*` keys.
  The element size follows the `kv-cache` knob's default (`q8_0`, or `f16`
  where `knob_defaults` says so). For example, Ling-3.0-Flash has KV on only
  8 of 43 layers, so its totals are file size + ~3-4 GB. `min_memory` is the
  smallest sensible total and `memory` the comfortable one. kodo-vsix compares
  both against detected VRAM+RAM ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.4).
  When the quant is installed on a unified-memory Mac, measure instead of
  estimating: `kodo-memcheck <entry> --ctx-size 131072` prints the total in
  the same GB unit ([MEMCHECK.md](MEMCHECK.md)). Pass `--cache-type-k/-v` when
  the entry's `kv-cache` default isn't the one you're sizing for. Since
  2026-12-13 memcheck adds `--parallel 1` when the args set no slot count,
  as kodo's own launch does. Totals measured before then include a 4-slot
  compute buffer and read high.
- **`gpu_tip` / `mac_tip`**: copy the voice of the existing entries
  ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4). `gpu_tip` pairs a modest 8-16 GB
  GPU with DDR5 system RAM and names the offload style: expert offload for
  MoE, layer offload for dense. `mac_tip` maps the same total onto MacBook Pro
  tiers, or says plainly when only a Mac Studio fits. Keep both consistent
  with `min_memory`/`memory`.
- **`description`**: `"<Display Name> <QUANT> by <quantizer>"`. It's the only
  label users see; `name` never appears in the UI.
- **`license_name` / `license_url` / `llm_author`**: from the **base**
  model's page, since quant repos rarely restate licensing.
  **`quant_author`**: the quant repo's owner as written.

### 4a. Standalone MTP heads (`mtp_sidecars.json`)

Some quant repos ship the MTP head as its own small GGUF, instead of or as
well as baking the layers into every quant. unsloth puts them in an `MTP/`
folder, sometimes with a duplicate at the repo's top level. Any quant of a
model works with any of that model's heads, so a family lists its heads once,
in `catalog/<base_llm>/mtp_sidecars.json`. The mechanism (picker, launch,
downloads, pruning) is [LLM_REGISTRY.md](LLM_REGISTRY.md) §4.0a. This section
covers writing the file.

**Check every candidate head's own header and tensors.** List a head only
when all of these hold:

1. `<arch>.nextn_predict_layers > 0`: it really carries MTP layers.
2. Its `general.architecture` equals the family's quants' architecture.
   llama.cpp rejects a head built for another model outright.
3. It is **self-contained**: its tensor list includes `token_embd.weight` and
   `output.weight`, and its header has no `<arch>.nextn_shared_target_tensors`.
   unsloth's `shared-*` heads lack both tensors and borrow them from the
   running model, which mainline llama.cpp can't do (they load only on
   unsloth's fork). The `shared` in the file name is only a hint; the header
   and tensor list decide. The skill's `gguf_header.py --tensors` prints the
   tensors and a verdict.
4. The llama.cpp build that loads it exists: at least b11330 for any `-md`
   head (llama.cpp #29761 fixed the draft loader opening the target model's
   path instead of the head file), and later if the architecture's MTP graph
   landed later.

**The file:**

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

- **The head id** (the key) is the head's quant type as a lowercase slug
  (`bf16`, `q8_0`, `q4_k_m`), never `off` or `builtin`. Treat it as
  permanent, like an entry `name`: it is stored as the user's knob selection
  and inside the head's download-record id, so renaming it orphans both.
- `repo_id`, `filename` (the path inside the repo, folder included) and
  `quant_type` are required. `quant_type` needs a readable bit width, because
  the picker orders heads most precise first by it, not by speed.
- `size_hint`: the decimal-GB file size to two decimals, as the shipped
  heads use (`"1.37 GB"`).
- `llamacpp_version`: the head's own floor (`MTP_HEAD_MIN_LLAMACPP_VERSION`,
  11330, or later per check 4). It goes on the head, **not** on the entries:
  a build older than the head's floor just launches without speculative
  decoding, and nobody is told to upgrade for a feature they haven't
  switched on.
- When the repo has the same head twice (in `MTP/` and at the top level),
  list one copy. The shipped families use the `MTP/` path.
- Every listed head is downloaded with the family's first installed quant
  (§3 covers choosing which to ship).

**What users get.** Every entry of a family with heads is served a head
picker (`spec-decoding-mtp-head:<base_llm>`, plus `:builtin` when that
entry's own GGUF has built-in layers) in place of the `spec-decoding-mtp`
checkbox. The two shipped shapes:

| family | entry files | served picker options |
|---|---|---|
| `Qwen38-27B` (built-in layers **and** heads) | `mtp_supported: true`, list `spec-decoding-mtp` | `off`, `builtin`, `q4_0` |
| `Qwen38-Flash-Next` (heads only) | `mtp_supported: false`, no MTP knob | `off`, `bf16`, `q8_0`, `q4_k_m` |

In the family README, record which heads you checked, which you rejected and
why (shared, wrong architecture, no layers), and the build floor.

Generate the near-identical files with a short throwaway script rather than
by hand, so they can't drift apart. Write them as
`json.dumps(body, indent=2, ensure_ascii=False)` plus a trailing newline,
which is the shipped files' canonical form (`entry_to_catalog_json`).

## 5. Thinking tiers

Decide from the **chat template and llama.cpp's parser**, not the card. The
families and their mechanics are in [LLM_REGISTRY.md](LLM_REGISTRY.md) §4.5.

- **The template thinks with `<think>`-style tags that llama.cpp's parser
  declares**, so `--reasoning-budget` can see them: join
  `QWEN_REASONING_BUDGET_FAMILY` and add a row to `QWEN_TIER_TOKEN_BUDGETS`,
  copying the scale of the closest family (for example 512..16384 for
  mid-size MoE families). A template that doesn't think by default also needs
  the `enable_thinking` request kwarg, the way `Qwen35-9B` is handled in
  `_llama.py`.
- **The template takes a graded effort/strength kwarg**: join the family
  with the **same kwarg name and the same tier vocabulary**, or add a new
  family. A new family needs all of the following, and missing any one breaks
  it:
  1. a frozenset, its tiers and its default in `_thinking.py`, plus the
     `local_thinking_*` branches;
  2. a `_TIER_TEMPLATE_KWARG` row in `kodo/llms/llamacpp/_llama.py` (a missing
     row raises on every request);
  3. the family in `_catalog._validate_catalog`'s union;
  4. the test family tables
     (`test_build_thinking_extra_body_handles_every_tier_of_every_family` in
     `test/test_llama_pure.py` walks every shipped tiered model);
  5. kodo-vsix: `THINKING_FAMILIES` in `src/llm-registry-types.ts` and the
     tier description table in `src/webview/ModeControls.tsx`. An older VSIX
     coerces the unknown family to "no thinking mode". **Update 2026-12-13:**
     the tables now live in `src/webview/sessionParamLabels.ts`: a
     `_<FAMILY>_THINKING_DESC` table plus its row in `_THINKING_DESC`, which
     `tsc` checks for completeness (`ModeControls.tsx` only imports them).
     Each description's head ("Thinking: Max.") is the tier's display name,
     and that name must have a glyph in `THINKING_GLYPH`.
- **An `off` level in the effort vocabulary.** llama-server always passes
  `enable_thinking=true` to the template unless the request sets it, so a
  template that cross-checks the two (Qwen4's raises "Conflicting thinking
  settings") rejects `reasoning_effort: "off"` on its own with HTTP 500
  (ggml-org/llama.cpp#33743). The `off` tier must also send
  `enable_thinking: false`; see `QWEN4_THINKING_OFF_TIER` in
  `_build_thinking_extra_body`.
- **Aliased effort levels.** A template can map two names to one level
  (Inkling 2 Mini's `xhigh` and `max` both render 0.99). llama.cpp's
  capability probe (`common/jinja/caps.cpp`) treats levels that render the
  same as aliases and keeps the highest name, so offer the canonical one.
  Both still reach the template through `chat_template_kwargs`.
- **Multiple thinking blocks defeat the budget family.** `--reasoning-budget`
  re-arms on each new thinking block (ggml-org/llama.cpp#32836), so a model
  that emits several per turn (Inkling 2 Mini) never stops thinking under a
  budget. Use its effort kwarg instead.
- **No usable mechanism**: no family. Say so in the README.

A thinking-table slug must match a shipped `base_llm`, or kodo refuses to
start. That means renaming a family directory requires editing
`_thinking.py` in the same commit, and `_eras.py` too (§5a), which holds
the same check.

## 5a. Release date and superseded families (`_eras.py`)

kodo-vsix splits the catalog into "Modern LLM quants" and "Historical LLM
quants" ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.0d). A new family needs two
entries in `src/kodo/llms/local_registry/_eras.py`:

- **A release date** in `FAMILY_RELEASE_DATES`: the creation date of the
  *base model's* Hugging Face repo, not the GGUF repo's. Find the base repo
  in the quant repo's `cardData.base_model` (or the family README) and read
  `createdAt` from `curl -s https://huggingface.co/api/models/<base repo>`.
  Put the base repo in a comment above the date. When the card names no base
  model, use the lab's own source-weights repo and say so in the comment
  (the `Ornith10-*` rows). A shipped family without a date stops kodo from
  starting.
- **A superseded decision.** If the new family covers the same size segment
  as an older family of the same lab line, add the *older* slug to
  `SUPERSEDED_FAMILIES` (§3: ask the maintainer). A newer model one size
  class away does not supersede: Qwen4-35B-A3B replaced the 35B Qwen 3.x
  families but not the 27B or 9B ones (Qwen38-27B supersedes Qwen36-27B).

Then update the pinned list in
`test_the_catalog_has_exactly_the_expected_historical_families_today`
(`test/test_local_registry_eras.py`) when the set of historical families
changed. The cutoff is a fixed date, so no family turns historical on its
own as time passes: only an edit to `_eras.py` (the cutoff, a date, or
the superseded set) moves one.

## 6. The family README and the docs

- **`catalog/<base_llm>/README.md`** records the architecture facts and how
  each was verified, the context, MTP, thinking and version-pin reasoning,
  the ladder and why, the maintainer's decisions (§3), anything deliberately
  left unwired (vision, separate draft models), and sampling notes.
  `catalog/Ling-3.0-Flash/README.md` and `catalog/Ornith15-9B/README.md` are
  good examples.
- **Keep history.** Later corrections go in as a dated
  `**Update YYYY-MM-DD:**` paragraph that says what was believed, what showed
  it wrong, and what holds now. Don't rewrite the earlier text. The same rule
  applies to the reference docs (see the Muse Glimmer note in
  [LLM_REGISTRY.md](LLM_REGISTRY.md) §4.5).
- **Enumerations in the docs**: `grep -rn '<an existing slug>' doc README.md`
  finds every place families are listed, such as the §4.5 family lists, the
  §4.6 `mtp_supported` list and the §4.0a heads table. Add the new slug to
  each, and fix any staleness you notice.

## 7. Verifying

```bash
hatch run python .claude/skills/add-local-llm/scripts/verify_family.py <base_llm>
# for each entry and each head; expect 200:
curl -s -o /dev/null -w '%{http_code}' -I -L https://huggingface.co/<repo_id>/resolve/main/<filename>
hatch run check     # fmt, lint, typecheck, tests
```

- Run Python through `hatch run`. A bare `pytest` may resolve to a global
  install that lacks the project's dependencies, and the uv `.venv` has no
  pytest at all.
- `hatch run python -c '…'` treats `{…}` as hatch placeholders and mangles
  them, so put probe code in a file.
- Shipped files are validated at import, and an invalid one stops kodo from
  starting at all, so a clean import is the first check. That covers
  `mtp_sidecars.json` too, including one placed in a directory with no
  shipped entry.
- `verify_family.py` prints each entry's **served MTP control**. Check it
  against the §4a table: the built-in checkbox when only built-in layers
  exist, a picker with `builtin` when there are both, a picker without it
  for heads only, and `none` otherwise. It also lists the heads as served.
- If a test fails because it enumerates families or counts entries, first ask
  whether it should read the registry instead (CLAUDE.md, "Don't hardcode
  which tool/spec has a property"). Only then edit its expectations.
- Not verified by any of the above: actually running the model. Say so when
  handing the change over.

## 8. Traps

Each of these has cost a real change before:

- **`--ctx-size 0` is the full native length, and `--fit` won't shrink it.**
  K2-Horizon-32B's 512K would have reserved a ~73GB q8_0 KV cache on every
  default launch. Cap long native contexts with a knob (§4,
  `context_window`); an explicit non-zero `--ctx-size` is honored exactly.
- **A thinking control can exist and still be broken upstream.**
  K2-Horizon-32B's template takes `reasoning_effort`, but llama.cpp's parser
  loses the answer at `medium`/`low` (#30246). Search open issues for the
  model before wiring tiers, and leave the family out (or pin past the fix)
  when only the default works.
- **The context knob must match the exact architecture, and a mismatch fails
  silently.** Dense and MoE sizes of one family differ (`qwen35` vs
  `qwen35moe`). A knob whose `--override-kv` names a key the GGUF lacks is
  ignored by llama.cpp, so the 512K/1M options look like they work while the
  cache stays at the trained length ([LLM_REGISTRY.md](LLM_REGISTRY.md) §4.6,
  the Ornith paragraph).
- **MTP support varies within one family across quant repos.**
  `AlexAtomic/qwen36-27b-GGUF` has no `nextn_predict_layers` key, while its
  Unsloth siblings in `Qwen36-27B` do. Check every repo you use, and never
  infer support from `-MTP-GGUF` branding (§4.6).
- **`shared-*` MTP heads are unusable.** They carry
  `nextn_shared_target_tensors` and lack `token_embd`/`output`, and mainline
  llama.cpp can't borrow tensors across models (§4a). Some families have
  heads but no built-in layers (Qwen38-Flash-Next), so heads are their only
  MTP route.
- **Heads hide outside `MTP/`.** unsloth also put a head at the top level of
  `unsloth/Qwen3.8-Flash-Next-GGUF` (`mtp-Qwen3.8-Flash-Next-Q8_0.gguf`).
  Anything named `mtp-*` is a head, not a quant.
- **Entry files never name the head picker.** It is attached when the
  registry is served; an entry with built-in layers keeps
  `spec-decoding-mtp` in its file (§4).
- **`_L`/`_XL` quants are not smaller at small parameter counts.** They keep
  embedding/output tensors at Q8_0, which dominate a small model: Ornith 1.5
  9B's Q3_K_XL is 6.00 GB, larger than its own 5.91 GB Q4_K_M. Never copy a
  quant name across sizes without checking bytes. **Update 2026-11-07:** in
  bartowski's per-tensor-layout repos (e.g. `bartowski/Ornith-1.5-122B-GGUF`,
  made with b11716) the suffix means something else. `_S`/`_M`/`_L` are the
  small/medium/large sizes of the base type (about 90/70/50 % of the body
  kept at the base precision), `_XL` is gone, and an i-quant can be larger
  than a K-quant of the same bit width: there, IQ3_M is 67.6 GB and Q3_K_L
  64.2 GB. Read the repo's card and sizes before reusing a ladder.
- **Vision models ship text-only.** `LocalLLMEntry` has no projector field,
  so `mmproj-*` companions can't be declared. Say so in the README. Wiring it
  would need a `_types.py` field, download wiring and a `--mmproj` launch arg.
- **`mmproj-*`, imatrix files and standalone MTP heads are never quants.** Only
  the first shard of a split file is a `filename`.
- **Template kwarg names differ between families** (`reasoning_effort` for
  GPT-OSS and Qwen4exp, `reasoning_strength` for Muse Glimmer), and llama.cpp
  silently ignores an unknown name, leaving the model at its default.
- **The quantizer's build is not the pin.** See `llamacpp_version` in §4.
- **Renaming a shipped `name` deletes users' downloads** at their next start
  (§4 above, [LLM_REGISTRY.md](LLM_REGISTRY.md) §4.1b). Renaming a family
  directory also breaks startup until `_thinking.py` and `_eras.py` follow
  (§5, §5a).
- **Quant repos of one model can embed different chat templates.** The
  converter takes `tokenizer_config.json`'s `chat_template`, and a lab can
  fix `chat_template.jinja` without updating it. bartowski's Ornith 1.5 122B
  GGUFs carry the pre-fix template, which drops past reasoning; unsloth's
  carry ornith-ai's revised one (`catalog/Ornith15-122B/README.md`). Diff each
  repo's template against the base repo's current `chat_template.jinja` and
  its history, and record which quants have which. kodo can't override an
  entry's template, so Ornith15-122B dropped its bartowski entries and
  ships unsloth's only.
- **A template that differs in bytes can still render the same text.**
  Qwen4-35B-A3B's base repo revised its template after unsloth quantized,
  but only moved the `{% generation %}` training mask, so every
  conversation renders identically. Compare rendered output, not just
  bytes, before dropping a repo for a stale template. llama.cpp's
  `models/templates/<Model>.jinja` fixture shows which revision its parser
  was tested against.
- **Quant repos can rewrite files after release.** unsloth re-grafted
  Qwen4-35B-A3B's updated MTP layer into each quant's first shard three days
  after upload. Read the headers from the files as they are now (the
  per-file `lastCommit` in the Hub tree API shows the date), and say in the
  README that older downloads differ. **Update 2026-12-13:** a rewrite can
  also change the **architecture**. unsloth replaced every root quant of
  `unsloth/Inkling-2-Mini-GGUF` on 2026-11-23, moving from its fork's
  `inkling2` layout to mainline's `inkling2_loop`, and left a sub-folder
  README saying the root files are the fork layout. Trust the header of the
  file at the path you ship, not a README.
- **Metal can push attention onto the CPU.** Metal's `supports_op` rejects a
  `FLASH_ATTN_EXT` with an attention bias, and a quantized V cache (kodo's
  q8_0 default) forces flash attention on, so such a model's attention runs
  on the CPU on a Mac. Inkling 2 Mini generates ~3x slower at 8K and ~7x at
  32K until ggml-org/llama.cpp#32808 lands, and an f16 cache doesn't help.
  Search the model's issues for Metal reports, and say so in the `mac_tip`.
- **Drafter GGUFs are not quants or MTP heads.** DSpark/DFlash block
  drafters (`general.architecture = dflash`) need `--spec-type draft-dspark`,
  which kodo has no knob for. `hf_quants.py` lists them apart since
  2026-12-13; before that they showed up among the quants.
- **An empty string tool argument can break the parser.** Before b13044
  (ggml-org/llama.cpp#33772), the `qwen3-coder` parser let an empty string
  parameter (`<parameter=x>\n</parameter>`) swallow the next one. kodo's
  `edit_file` with an empty `new_string` does exactly that, so it is a
  pin-setting fix for every template routed to that parser.
- **Early conversions can lack tokenizer keys that later fixes rely on.**
  Nanbeige 4.3's tokenizer prepends its metaspace only at the start of the
  input. llama.cpp honors that from b12751 (#31986), but only when the GGUF
  has `tokenizer.ggml.metaspace.prepend_scheme = first`.
  `mradermacher/Nanbeige4.3-33B-GGUF` lacks the key. With it missing, every
  chat prompt is mis-tokenized (wrong role tokens, a stray space after each
  special token) on any build. bartowski's and Nanbeige's own files have it,
  so the 33B ships bartowski's (`catalog/Nanbeige4.3-33B/README.md`). When
  the base `tokenizer.json` uses a Metaspace pre-tokenizer, compare this key
  across candidate repos.
  **Update 2026-12-13:** converters write the key only since b11819
  (#23343, 2026-10-22), so every GGUF converted earlier lacks it, such as all
  of bartowski's Nanbeige4.2-3B quants. When switching repos isn't wanted
  (it purges every user's download), the remedy is an `--override-kv` in
  the entry files' `base_llama_args`:
  `{"--override-kv": "tokenizer.ggml.metaspace.prepend_scheme=str:first"}`.
  llama.cpp applies a `str` override even when the key is missing. Check the
  result with llama-server's `/tokenize` endpoint (`with_pieces`), since
  `llama-tokenize` ignores `--override-kv`. A user-defined profile replaces
  the Default profile's args, so profiles created before the change don't
  get the override (`catalog/Nanbeige4.2-3B/README.md`).
- **Looped architectures multiply the KV cache.** A header with
  `<arch>.num_loops > 1` (Nanbeige 4.x's `nanbeige`) runs its physical layers
  that many times, and llama.cpp keeps a separate KV slot per loop. The cache
  is `block_count × num_loops` layers' worth: Nanbeige4.3-3B's 4.4 GB Q8_0
  needs 20 GB at 128K. Measure with `kodo-memcheck` when you can.
  **Update 2026-12-13:** 17.9 GB, not 20. The 20 GB came from memcheck's
  4-slot launch (§4, `min_memory`); the KV share (12.5 GB) was right.
  **Update 2026-12-13:** that formula holds only when every layer loops. A
  model that loops a core (`<arch>.loop.start`/`loop.end`/`loop.count`,
  Inkling 2 Mini's `inkling2_loop`) keeps `block_count + (loop.count - 1) ×
  (loop.end - loop.start)` slots (24 + 2 × 12 = 48 there,
  `src/models/inkling2-loop.cpp`), and each extra pass copies its layer's
  attention type. Only 8 of Inkling's 48 are full-attention; the rest are
  fixed-size sliding-window slots.
- **Truncated templates.** kodo's own header reader cuts strings at 2000
  characters, so read the full `tokenizer.chat_template` with a tool that
  doesn't (§2).
