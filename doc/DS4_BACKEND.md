# DwarfStar (ds4) Backend

> Status: landed 2026-12-19 with DeepSeek-V4.1-Flash-1214 UD-Q4_K_XL from
> unsloth, rebuilt into DwarfStar's layout at install and run with SSD
> streaming on Apple Silicon. Extended the same day with UD-Q2_K_XL and
> UD-Q8_K_XL, a DwarfStar section in Kōdo Settings with a checksum-pinned
> source download (§4), and engine-named sidebar buttons (D15).
> **Since 2026-12-20 kodo ships antirez's ready-made DwarfStar GGUFs instead**
> (D18–D22, §3): a Q2 file that downloads as is, and the MXFP4 reference
> build, whose nine shards are merged into one file while they download. The
> unsloth entries, the converter and the quantizer library were removed.
> **Since 2026-12-20 (fourth round) a second DwarfStar family ships:**
> Qwen3.8-Flash-Next (`Qwen38-Flash-Next-DwarfStar`, antirez's Q2 and Q4), with
> the groundwork further DwarfStar families reuse: per-family context knobs, a
> `ds4-mtp` knob for built-in MTP, and table-driven ds4 thinking families
> (D23–D32).
> **Since 2026-12-20 a third:** GLM-5.3-Flash (`GLM-5.3-Flash`, antirez's Q2
> and Q4_K), the first DwarfStar entry kodo runs fully resident by default
> (its Q2 file on a 128 GB Mac, D34–D35).
> **Since 2026-12-20 a fourth:** Mistral 5 Flash Preview
> (`Mistral-5-Flash-Preview`, antirez's Q2_K, IQ2_XXS-Q2_K and MXFP4), the
> first DwarfStar files with an embedded image encoder, which DwarfStar loads
> by itself and kodo ignores (D36–D38).
> **Since 2026-12-20 a fifth:** Amazon Ergo (`Ergo`, antirez's IQ2_XXS-Q2_K),
> which only DwarfStar's `ergo` branch loads. kodo now builds **one pinned
> DwarfStar commit per branch a shipped model needs**, side by side under
> `~/.kodo/ds4/<commit[:12]>/` (D33, §4); every other family stays on the
> main build (D39–D41). Since D43, installing DwarfStar always installs both
> builds.
> Related:
> [LLM_REGISTRY.md](LLM_REGISTRY.md) §4 (catalog entries, knobs),
> [LOCAL_INFERENCE.md](LOCAL_INFERENCE.md) (the managed local server),
> [LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) (downloads),
> `catalog/DeepSeek-V4.1-Flash-1214/README.md`,
> `catalog/Qwen38-Flash-Next-DwarfStar/README.md`,
> `catalog/GLM-5.3-Flash/README.md`,
> `catalog/Mistral-5-Flash-Preview/README.md` and `catalog/Ergo/README.md`
> (the models).

## Contents

1. [What and why](#1-what-and-why)
2. [Decisions](#2-decisions)
3. [The model files: antirez's ready-made GGUFs](#3-the-model-files-antirezs-ready-made-ggufs)
   - [3a. How they differ from unsloth's quants](#3a-how-they-differ-from-unsloths-quants)
   - [3b. Merging the MXFP4 shards while downloading](#3b-merging-the-mxfp4-shards-while-downloading)
4. [Install: DwarfStar build plus model download](#4-install-dwarfstar-build-plus-model-download)
5. [Catalog entries and knobs](#5-catalog-entries-and-knobs)
6. [Launch and requests](#6-launch-and-requests)
7. [Measured on a 128 GB Mac](#7-measured-on-a-128-gb-mac)
8. [Limits and follow-ups](#8-limits-and-follow-ups)

## 1. What and why

[DwarfStar](https://github.com/antirez/ds4) (`ds4`) is antirez's native
inference engine for a handful of large open models, Metal first. It is not a
general GGUF runner: it loads only GGUFs in its own layout, with kernels
written for each supported model. What it adds over llama.cpp for this task is
**SSD streaming**. The dense weights stay resident, and the routed MoE experts
are read from the model file on demand through an in-memory expert cache.
DeepSeek's Engram n-gram tables are always read row by row from disk. That
lets a 4-bit DeepSeek-V4.1-Flash-1214 (748B total, 16B active, a 501.6 GB
file) run on a 128 GB Mac.

kodo had exactly one local engine, llama-server, assumed end to end. This
change makes the engine a property of a catalog entry (`"engine": "ds4"`) and
teaches the install, launch and request paths the second one, while keeping
everything around them (the managed-server singleton, the session lease, the
download records, the vsix model cards) shared.

The DwarfStar families kodo ships:

| family | model | entries | since |
|---|---|---|---|
| `DeepSeek-V4.1-Flash-1214` | DeepSeek V4.1 Flash 1214 (748B-A16B) | Q2, MXFP4 | 2026-12-19 |
| `Qwen38-Flash-Next-DwarfStar` | Qwen3.8-Flash-Next (125B-A6B plus a 51B n-gram table, built-in MTP) | Q2, Q4 | 2026-12-20 |
| `GLM-5.3-Flash` | GLM-5.3-Flash (320B-A18B, KDA plus DSA attention, built-in MTP) | Q2, Q4_K | 2026-12-20 |
| `Mistral-5-Flash-Preview` | Mistral 5 Flash Preview (422B-A24B, GDP linear attention plus DSA, built-in MTP, embedded image encoder) | Q2_K, IQ2_XXS-Q2_K, MXFP4 | 2026-12-20 |
| `Ergo` | Amazon Ergo (1.1T-A55B, sliding-window plus global attention, on DwarfStar's `ergo` build) | IQ2_XXS-Q2_K | 2026-12-20 |

## 2. Decisions

The maintainer asked for this work to proceed autonomously (no questions), so
every decision below was made in the change and is recorded here.

- **D1: an entry-level `engine` field, not a separate catalog.** `LocalLLMEntry.engine`
  is `"llamacpp"` (the default; existing files don't change) or `"ds4"`.
  It decides the base args, the allowed knobs, the server binary, the command
  shape and the readiness probe. Rejected: a parallel `ds4` registry, which
  would duplicate the cards, profiles, purge and session binding.
- *(Superseded 2026-12-20 by D18.)* **D2: run unsloth's own UD-Q4_K_XL, rebuilt into DwarfStar's layout.** The
  maintainer asked for "4 bit quant from unsloth". DwarfStar refuses unsloth's
  llama.cpp-layout GGUF, so kodo converts it (§3). DwarfStar's own
  `ds41f-mxfp4` release turned out to be the same weights. The MXFP4 experts
  and every Q8_0 matrix are byte-identical between the two files, so the
  converted file differs only in 70 small F16 tensors (rebuilt from unsloth's
  Q8_0, which DwarfStar would have made from BF16) and two informational
  metadata strings. Recorded so a later change can switch to DwarfStar's file
  if wanted: that is a different `repo_id`/`filename` and no conversion.
- *(Superseded 2026-12-20 by D18.)* **D3: stream the conversion; never hold the source on disk.** Downloading
  the 500.7 GB of sources and then writing a 501.6 GB output needs about 1 TB
  free. The converter range-reads each tensor from Hugging Face and writes it
  straight to its place in the output, so the peak is the output alone.
  It is resumable from a per-chunk journal.
- **D4: the conversion is a model-manager record.** A new
  `LocalModelManager.produce_model` records the built file as the entry's
  one MAIN file. kodo-vsix polls `manager-state.json` for download progress
  (LOCAL_MODEL_MANAGER.md §11), so progress, pause, resume, uninstall and the
  startup purge work without new wire messages or UI.
- **D5: build DwarfStar from source at a pinned commit.** DwarfStar has no
  binary releases. kodo downloads the pinned commit's tarball (no git needed)
  and runs `make ds4-server`. The pin (`DS4_COMMIT`) is a code change, like a
  `llamacpp_version` bump, because the converted layout was verified against
  that commit's loader. A different installed commit refuses to launch with a
  "reinstall" message, and reinstalling rebuilds it.
- **D6: macOS on Apple Silicon only, for now.** DwarfStar's Metal path is the
  one that runs V4.1 with SSD streaming on a single machine (its CUDA path
  needs a DGX Spark-class setup and a different make target).
  `ds4_install_problem` refuses other platforms with a message.
- **D7: ds4's own knobs, no sampling knobs.** `ds4-server` has no sampling
  flags. Its defaults (temperature 1, top-p 1, min-p 0.05) match DeepSeek's
  recommendation, and a session's sampling overrides still go per request.
  The knobs are context (`--ctx`), SSD streaming (`--ssd-streaming`) and
  expert-cache size (`--ssd-streaming-cache-experts`) (§5).
- **D8: thinking is a new family, `ds4_reasoning_effort`.** Tiers are `off`,
  `low`, `high` (default) and `max`, sent as the request's top-level
  `reasoning_effort`. Rejected: reusing the llama.cpp template-kwarg families.
  ds4 has no Jinja template, and DeepSeek's levels (50/75/100) fit none of
  their vocabularies (§6).
- **D9: one server at a time, shared with llama.cpp.** A ds4-server takes
  llama-server's place (same port 8042, same runtime file with an `engine`
  key, same argv-keyed lease). Switching a session between a llama.cpp model
  and the ds4 model is an ordinary restart.
- **D10: llama.cpp stays required.** The sidebar's Start button and the
  title generator assume llama.cpp is installed. A ds4-only setup was not a
  goal, and kodo's local mode needs llama.cpp for titles anyway.

The second round (same day) was also requested with "do not ask questions,
make your own decisions, document them":

- **D11: DwarfStar gets its own Kōdo Settings section, versioned by commit.**
  Local Inference → DwarfStar, below Llama.cpp, shows the installed commit and
  the commit this kodo pins, with Install/Update and Uninstall
  (`ds4.status`/`ds4.install`/`ds4.uninstall`, WS_PROTOCOL.md §7.6p).
  DwarfStar has no releases, so the commit hash is the version, and the pin
  stays hard-coded. There is no "install specific version": only the pinned
  commit's loader was checked against kodo's converted files.
- **D12: the source tarball is checked against a pinned SHA-256.**
  `DS4_TARBALL_SHA256` (and `DS4_TARBALL_SIZE`, for progress, since GitHub
  streams archives without a Content-Length) sit next to `DS4_COMMIT`. Two
  downloads on 2026-12-19 hashed the same (`b16525aa…1889`), and GitHub has
  kept generated archives byte-stable since 2023. A mismatch fails the install
  and builds nothing. Moving the pin means moving all three.
- *(Superseded 2026-12-20 by D18.)* **D13: kodo drives DwarfStar's own C quantizers.** Converting BF16, and
  requantizing hundreds of billions of expert values, is impossible in
  stdlib Python. The install also builds `gguf-tools/libds4quants.dylib` (one
  C file, the code DwarfStar makes its own releases with), and
  `kodo.llms.ds4.Ds4Quants` calls it through ctypes, which releases the GIL,
  so the 16 converter threads quantize in parallel. Using DwarfStar's code
  rather than a reimplementation is what makes the outputs below
  byte-identical to DwarfStar's and unsloth's. A pinned build from before this
  change gets only the library added by the next install.
- *(Superseded 2026-12-20 by D18.)* **D14: UD-Q8_K_XL is DwarfStar's reference build; UD-Q2_K_XL follows
  DwarfStar's Q2 recipe.** The evidence was in §3a, removed with the converter (git history has it). In short, DwarfStar loads no
  BF16 matrix and none of unsloth's 3-bit and most of its 2-bit expert types,
  its V4.1 SSD-streaming path serves 2-bit experts only as IQ2_XXS gate/up
  with Q2_K down, and its expert cache holds a single expert size. So Q8
  becomes Q8_0 and F16 exactly as DwarfStar's converter makes them. Q2 keeps
  unsloth's tensors where they already fit and requantizes the rest from the
  checkpoint's native MXFP4, weighted by unsloth's imatrix. Rejected for Q2:
  keeping unsloth's mixed expert types, which DwarfStar can't run; a mix of
  kept MXFP4 and new Q2_K experts, where half the layers bypass the cache;
  and Q2_K gate/up, which the SSD-streaming path can't serve.
- **D15: the sidebar names the engine.** With a DwarfStar model selected,
  the Start button reads "▶ Start DwarfStar". With llama.cpp running and a
  DwarfStar model selected, it reads "▶ Start DwarfStar", not "↺ Restart
  llama.cpp", and the same applies the other way round. "↺ Restart" is kept
  for another model on the same engine, and Stop names the running engine.
  The start and running notifications follow. Source: the registry entry's
  `engine` field, now typed in kodo-vsix.
- **D16: installing a DwarfStar model still installs DwarfStar.** Kept as it
  was. `install_ds4_model` calls the same `install_ds4` as the panel, under
  one process-wide lock, so the two never build at once. (Since D43 both
  call `install_ds4_builds`: every pinned build.)
- *(Superseded 2026-12-20 by D18.)* **D17: the existing UD-Q4_K_XL build was deleted to test UD-Q2_K_XL end to
  end.** The machine had 348 GB free and Q2 needs 366 GB. The maintainer
  allowed deleting existing DeepSeek quants if needed.

The third round (2026-12-20) followed the maintainer's review: "conversion
after download is not super user friendly, we need a ready-to-use model
somewhere". The maintainer made D18 and D19 after the comparison in §3a.

- **D18: ship antirez's ready-made files, not converted unsloth quants.**
  DwarfStar's author publishes DwarfStar-layout GGUFs of this exact
  checkpoint (`antirez/deepseek-v4.1-flash-gguf`, the files the pinned
  DwarfStar's `download_model.sh` fetches). On DwarfStar they are the same
  thing kodo built. The MXFP4 file is byte-identical to kodo's UD-Q8_K_XL
  build (same 501,609,136,128 bytes, sampled tensors equal). It differs from
  the UD-Q4_K_XL build only in 30 small tensors, which the Q4 build rounds
  through unsloth's Q8_0. The Q2 file follows the recipe kodo's UD-Q2_K_XL
  build copied, calibrated with antirez's own imatrix. So the three unsloth
  entries, `Ds41UnslothConverter`, the `libds4quants` build and its ctypes
  wrapper, and the safetensors reader were deleted. The maintainer chose
  "antirez only" over keeping the unsloth entries beside them.
- **D19: merge the MXFP4 shards while they download** (§3b). This was the
  maintainer's choice over downloading the shards and then running
  DwarfStar's `merge_deepseek41_shards.py`, which keeps the shards and so
  needs about 935 GiB free. Peak disk is the 502 GB output. No CPU work
  beyond a SHA-256.
- **D20: both files are pinned to repo commit `430c6440`.** Their sizes and
  SHA-256s are the ones the pinned DwarfStar's `download_model.sh` checks.
  The merged file is checked against its published SHA-256 before it can be
  used. The single Q2 file is an ordinary manager download at the pinned
  revision. It is a verbatim LFS object over HTTPS, like every llama.cpp
  download, so it gets the size check and no extra hashing pass.
- **D21: retired entries go through the ordinary startup purge.** The three
  unsloth entries disappear from the catalog, so their records and files
  (including a paused `.partial` conversion and its `.journal`) are deleted on
  the next server start, like any retired entry.
- **D22: only the 1214 files ship.** The same repo also holds the original
  V4.1 release's Q4 (`DeepSeek-V4.1-Flash-Q4.gguf`, Q4_K experts, 518.6 GB in
  two raw parts) and the older 1017 checkpoint's files. They are different
  checkpoints from the one this family names, so they are not wired.

The fourth round (2026-12-20) added more DwarfStar models. The maintainer's
request: "add additional models for ds4 backend:
antirez/qwen3.8-flash-next-gguf, antirez/glm-5.3-flash-gguf,
antirez/mistral-5-flash-gguf, antirez/ergo-gguf", one commit per model, then
"work on your own, use your best judgement, document decisions". The
maintainer decided the MTP question ("ds4-mtp knob, default on"). Qwen3.8 came
first, so its change carries the shared groundwork (D23–D28).

- **D23: one family directory per model, never mixed with llama.cpp
  entries.** The directory (`base_llm`) decides the thinking family and gets
  the directory's `mtp_sidecars.json`, so DwarfStar files of a model kodo
  already ships on llama.cpp get their own slug: `Qwen38-Flash-Next-DwarfStar`
  beside the unsloth `Qwen38-Flash-Next`. Each new slug has an `_eras.py`
  date, its base model's repo creation date (2026-08-24 here, the same as the
  llama.cpp family). As a second guard, `attach_mtp_sidecars` and the MTP head
  download skip ds4 entries entirely: heads are llama.cpp draft models that
  `ds4-server` can't load, so a user `mtp_sidecars.json` in a ds4 family
  changes nothing instead of breaking the catalog. The Model Importer's
  `set_mtp_heads` refuses a ds4 family, so it never writes such a file or
  reports a head picker that no entry offers.
- **D24: one context knob per family.** `ds4-context` stays DeepSeek's (its
  texts quote V4.1, and stored selections are keyed by its id). Each further
  family gets `ds4-context-<family>` (`ds4-context-qwen38`), with options
  sized from that model's KV cost and native length and texts about that
  model. All of them own `--ctx`, so an entry lists exactly one, and a test
  checks every option fits the entries' `context_window`. Qwen3.8's knob
  stopped at its native 256K, because DwarfStar runs longer contexts only with
  the `DS4_QWEN4_YARN_FACTOR` environment variable, which a knob couldn't set.
  *Superseded by D44: knob options can set environment variables, Qwen3.8
  offers 512K and 1M, and the test now requires an option past
  `context_window` to set one.*
  No option below 32K: at DwarfStar's default 8192-token prefill chunk the
  buffers dominate (9.2 GiB at 32K against 8.1 GiB estimated at 8K), so a
  smaller context buys almost nothing. A prefill-chunk knob was not added
  (§8). The default is 128K, as for DeepSeek: the measured plans (§7) cache
  every expert on 128 GB at all four options (for Q2, every trunk expert),
  so the longest session that still keeps them all cached on the
  recommended machine wins.
- **D25: a `ds4-mtp` knob, on by default** (the maintainer's decision).
  A CHECKBOX whose `on` passes `--mtp --mtp-exact-sampling`. DwarfStar's
  default acceptance at non-zero temperature is "opportunistic" (it accepts a
  draft that matches the greedy token, which changes what is sampled);
  `--mtp-exact-sampling` keeps the target distribution, which DwarfStar
  recommends for non-zero temperature (docs/SPECULATIVE_DECODING.md). Only
  entries whose GGUF has `nextn_predict_layers > 0` list it (Qwen3.8 yes,
  DeepSeek V4.1 no). `offers_builtin_mtp` counts it, so those entries carry
  `"mtp_supported": true` and the invariant stays "`mtp_supported` == offers
  built-in MTP"; the mismatch error names `ds4-mtp` for a ds4 entry. No other
  reader of `mtp_supported` reaches a ds4 entry: head pickers and head
  downloads skip it (D23), `--spec-type` is a llama.cpp knob a ds4 entry
  can't list, `kodo-memcheck` refuses ds4 entries, and kodo-vsix doesn't read
  the field (it renders the checkbox generically).
- **D26: ds4 thinking families are table rows.** Each DwarfStar model renders
  reasoning effort its own way, so each gets its own family with honest
  tiers, all on the same wire: the top-level `reasoning_effort`, never
  `chat_template_kwargs`, never `max_tokens`. `DS4_THINKING_FAMILIES` holds
  one `Ds4ThinkingFamily` row per family (name, members, tiers, default,
  the value each tier sends; a row whose parts don't fit is refused), and
  `local_thinking_family`/`_tiers`/`_default_tier`, `_build_thinking_extra_body`
  and the import-time slug check read the table instead of naming
  `ds4_reasoning_effort`. DeepSeek's row is unchanged (`off`/`low`/`high`/`max`
  → `none`/`low`/`high`/`max`, default `high`); a test pins that. Qwen3.8's
  row is `ds4_qwen38_reasoning_effort`: `off`/`low`/`medium`/`xhigh` →
  `none`/`low`/`medium`/`xhigh`, default `xhigh` (§6). The ds4 families also
  joined the generic thinking-lookup tests, which had omitted them.
- **D27: the shared knobs' texts are model-neutral.** `ds4-ssd-streaming` and
  `ds4-expert-cache` serve every DwarfStar family, so their descriptions no
  longer assume DeepSeek or a 128 GB Mac (the expert cache's automatic mode
  now says it caches every expert when they fit). Ids, options and defaults
  are unchanged. Model specifics go in each entry's `mac_tip` and its family
  README.
- **D28: sampling stays per request (D7 holds).** ds4-server has no sampling
  flags. Each family README records the card's sampling against ds4-server's
  defaults for that architecture (for Qwen3.8: card top-p 0.95, top-k 20,
  min-p 0; ds4 top-p 1, top-k off, min-p 0.05). A session's sampling
  overrides reach ds4 per request.
- **D29: every DwarfStar-runnable main-model file of the repo ships.** For
  Qwen3.8 that is Q2 and Q4, each one file, installed by the ordinary
  `download_model` at the pinned revision with Hugging Face's LFS size. The
  SHA-256s are the LFS values, equal to the ones the pinned DwarfStar's
  `download_model.sh` checks. The pinned DwarfStar (`dd23541a2df7`) already
  supports both, so the pin doesn't move.
- **D30: entry conventions.** File names `antirez-<model>-<quant>.json`;
  `quant_author` "antirez" (the repo owner; the Qwen3.8 `mac_tip` and README
  credit Ivan Fioravanti's main and MTP quantization); `llm_author` reuses the
  catalog's string for the vendor ("Alibaba Cloud"); `gpu_tip` starts "Apple
  Silicon only…"; `size_hint` is the file size in decimal GB, and a test
  checks it and the `gpu_tip` disk figure against the spec. Spec constants
  live in `kodo.llms.ds4._models` (`ANTIREZ_QWEN38_FLASH_NEXT_Q2`, `_Q4`).
- **D31: memory and streaming defaults from DwarfStar's guidance plus a
  measured startup plan.** The memory plans were read with sparse stand-in
  files (the real header, zeros after it, §7), which gives memory, never
  speed. On 128 GB both Qwen3.8 packs cache every expert with SSD streaming
  on, so `ds4-ssd-streaming` keeps its default, on: after warm-up it serves
  from memory like a resident run, and the same default runs on 64 GB.
  `min_memory` is 64 for both, not the 32 GiB DwarfStar also ran them on:
  those runs used `--prefill-chunk 128`/`1024`, which kodo doesn't set, and
  at the default chunk the 32K buffers alone are 9.2 GiB. `memory` is 64 for
  Q2 (DwarfStar's "starting option for 64 GB Macs") and 128 for Q4
  (DwarfStar: "Fits 128 GB Macs"). The 64 GB cache figures are estimates:
  DwarfStar's automatic budget reads physical memory, so
  `--simulate-used-memory 64` didn't change the plan.
- **D32: licences and credits from the base repo.** `license_name` and
  `license_url` are the base model's ("Qwen Community License 1.0",
  `Qwen/Qwen3.8-Flash-Next` LICENSE, as the unsloth entries). Each README
  notes notable commercial terms in a line (Qwen: a separate license for a
  model-as-a-service or "AI Work Assistant" business).

GLM-5.3-Flash came second in this round (the per-entry DwarfStar builds of the
Ergo round are D33). It reuses D23–D32 as they stand: its own family directory
and `_eras.py` date (`zai-org/GLM-5.3-Flash`, 2026-08-25), the
`ds4-context-glm53` knob, `ds4-mtp` on both entries (both files have
`nextn_predict_layers = 1`), and the `ds4_glm_reasoning_effort` row (`off`/
`high`/`max` → `none`/`high`/`max`, default `high`, §6). Both DwarfStar-runnable
files ship (Q2, Q4_K); the FP8 file doesn't load on the pinned DwarfStar and the
vision encoder is a `--vision` helper (D29). The pinned DwarfStar's
`download_model.sh` lists no GLM 5.3 checksum, so the SHA-256s are Hugging
Face's LFS values alone (D29's "where it lists one" case). Two further calls:

- **D34: GLM-5.3-Flash Q2 runs fully resident by default.** D31 defaults
  `ds4-ssd-streaming` to on unless the measured plan shows streaming is worse
  on a 128 GB Mac. For this file it does: there the automatic streaming
  budget caches 11,223 of the 12,384 routed experts (91%,
  §7), so every pass over the rest, each prefill above all, reads them from
  the SSD, while the whole file plus context fits in memory (about 94.5 GiB at
  128K of the 107.5 GiB Metal working set; DwarfStar's QA gate is 94.09 GiB at
  100K). DwarfStar's docs and QA run this file resident on 128 GB Macs
  ("Intended for resident inference on 128 GB Macs"), MTP included. So the Q2
  entry sets `knob_defaults` `{"ds4-ssd-streaming": "off"}`, its `gpu_tip`
  doesn't claim streaming, and its `mac_tip` says to quit memory-heavy apps
  first and to turn streaming on if the start fails. The Q4_K entry keeps
  streaming on (178 GiB can't be resident on 128 GB; DwarfStar: "never try to
  make it fully resident"). Because an entry can now override the knob's
  default, its "On (default)" option became "On" (ids and the knob's own
  default unchanged), and a test checks that no ds4 option named "(default)"
  is anything but the default of every entry that lists it. Rejected: keeping
  streaming on for robustness on a busy Mac; the user can switch it on, and
  the default should be the fast path on the 128 GB Mac DwarfStar intends the
  file for. Q4_K's `memory` of 256 doesn't make it resident: its defaults
  have to start on its 128 GB `min_memory` Mac, where only streaming fits, and
  its README notes that a 256 GB Mac could run it resident with streaming off.
- **D35: GLM-5.3-Flash memory figures, context and thinking defaults.**
  `min_memory` is 128 for both files (the smallest Mac DwarfStar documents;
  nothing is known for 64 GB), `memory` is 128 for Q2 and **256** for Q4_K,
  DwarfStar's own table row for that file: on 128 GB it streams with 39% of
  its experts cached (DwarfStar measured about 12–15 t/s generation there), on
  256 GB it fits resident. The context knob defaults to 128K like the other
  families; GLM's compact DSA cache is about 1.1 GiB per 100K tokens and the
  automatic streaming budget gives the expert cache the same size at every
  context up to 384K. It offers 384K because ds4 runs GLM's `max` as `high`
  below 393,216 tokens (`ds4_think_mode_for_context`, which doesn't exempt
  GLM), and 1M, the native length and DwarfStar's limit. The thinking default
  is `high`, ds4-server's own default, not the card's `max`: at the default
  128K `max` would run as `high` anyway, and defaulting the context to 384K to
  make `max` real would cost the resident Q2 about 3 GiB of its little
  headroom for every session.

Mistral 5 Flash Preview came third in this round. It reuses D23–D32 as they
stand: its own family directory and `_eras.py` date
(`mistralai/NemoChonk-Flash-422B-A24B-Preview`, 2026-12-16), the
`ds4-context-mistral5` knob, `ds4-mtp` on every entry (every file has
`nextn_predict_layers = 1`), and the `ds4_mistral5_reasoning_effort` row
(`off`/`low`/`high`/`max` → `none`/`low`/`high`/`max`, default `high`, §6).
All three files ship, and their SHA-256s are both Hugging Face's LFS values
and the ones the pinned DwarfStar's `download_model.sh` checks (D29). The
pinned DwarfStar already supports `mistral5`, so the pin doesn't move. Three
further calls:

- **D36: Mistral 5 Flash Preview names, files and memory figures.** The slug
  is `Mistral-5-Flash-Preview`, the base card's title, not the repo's codename
  (`NemoChonk-Flash-422B-A24B-Preview`) nor the GGUF's `Mistral 5 Flash`: the
  "Preview" is what Mistral calls this release, and a later final release
  would get its own family. `llm_author` is "Mistral AI" (no catalog string
  existed). Every file ships, each embedding a BF16 image encoder (3.16 GiB)
  that DwarfStar always loads from the file and maps outside its memory plan;
  kodo sends no images and passes no `--vision` (which would only replace
  it), so the encoder costs disk, not a flag. Every entry keeps
  `ds4-ssd-streaming` on: none fits in a 128 GB Mac's memory (the smallest is
  133.75 GiB). `min_memory` is 128 for all three, the only size DwarfStar
  documents for Flash. `memory` is 128 for Q2_K (DwarfStar: "Start here for
  SSD streaming with 128 GB of RAM") and IQ2_XXS-Q2_K, and **256** for MXFP4:
  on 128 GB its 11.16 MiB experts leave room to cache only 29% of them at
  128K (§7), against about half for Q2_K, so the card should warn that a
  128 GB Mac runs it with many more SSD reads; DwarfStar offers it "if you
  can afford the disk space and extra SSD reads". Rejected: 128 for MXFP4 too
  (it starts and runs there, but the recommended machine should be one where
  it isn't the slowest pack by far).
- **D37: Mistral 5's context knob trades KV for expert cache one to one.**
  Mistral 5 keeps a plain f32 KV cache (K and V for 12 attention blocks plus
  the MTP layer, and the DSA indexer keys: 33,280 bytes per token, 4.12 GiB at
  128K, 32.56 GiB at 1M, about five times DeepSeek's), and DwarfStar's
  automatic streaming budget holds the plan near 93.7 GiB on 128 GB by
  shrinking its share for weights plus experts as the context grows (84% of
  the working set at 32K, 54% at 1M). `ds4-context-mistral5` offers 32K, 64K,
  **128K**, 256K, 512K and Native (1M), with each option's KV and expert-cache
  cost in its text. 128K stays the default like every family's: it costs
  3 GiB of expert cache against 32K (446 fewer cached Q2_K experts, 4.5%),
  and agent sessions need the room. 512K is the step between 256K and the
  native 1M, which halves the expert cache. No 384K step: ds4 exempts
  Mistral 5 from the Max-effort context threshold
  (`ds4_think_mode_for_context`), and a test checks that the knob promises no
  context for Max.
- **D38: Mistral 5's thinking row repeats DeepSeek's tiers, MTP stays on, and
  sampling stays DwarfStar's.** ds4 writes Mistral's settings block as `low`,
  `high` or `max` (`medium` and the numbers `"1"`–`"100"` render as `high`)
  and `none` omits it, so the tiers are DeepSeek's four, but the row is its
  own so kodo-vsix describes Mistral's levels (Max has no context threshold,
  unlike GLM's 384K; Off only omits the request, "the model can still decide to reason"). Default `high`, the
  card's and ds4-server's. `ds4-mtp` stays on by default (D25, the
  maintainer's call), although DwarfStar measured MTP only on Nano run
  resident, leaves `--mtp` out of its Flash examples, and skips its fused MTP
  graph under streaming; for Mistral 5 the draft cycle keeps the model's
  distribution on its own, so `--mtp-exact-sampling` only adds a resample at
  tool-syntax boundaries. Sampling: ds4-server gives Flash min-p 0.05, not
  the card's 0.005, on purpose ("cuts down on stray words in other
  languages"); kodo sends no `min_p` of its own (D7, D28), so DwarfStar's
  choice applies unless a session's sampling overrides set one.

Amazon Ergo came fourth. It reuses D23–D32 where they apply: its own family
directory and `_eras.py` date (`Amazon-FMR/Ergo`, 2026-11-23), its own context
knob (`ds4-context-ergo`) and thinking row (`ds4_ergo_reasoning`). It has no
MTP layer, so it doesn't list `ds4-mtp` (D25). Its one file ships, with Hugging
Face's LFS size and SHA-256, which the ergo branch's README also quotes (D29).
Ergo needed one engine change, the maintainer's call, and three further
calls:

- **D33: per-entry DwarfStar builds** (the maintainer's decision). Ergo loads
  only on DwarfStar's `ergo` branch (`c980180a044d`, 2026-12-02), 46 commits
  ahead of and 117 behind `main`. Moving the one pin there would have cost the
  other families DwarfStar's December work, so a model may now need its own
  DwarfStar commit:
  - **Pins.** `kodo.llms.ds4.Ds4Build(branch, commit, tarball_sha256,
    tarball_size)`; `DS4_BUILDS = (DS4_MAIN_BUILD, DS4_ERGO_BUILD)`, one pin per
    DwarfStar branch. The **branch is a build's identity** across pin moves: a
    `main` build at an older commit is the main build, out of date, while an
    `ergo` build is never mistaken for it. `DS4_COMMIT`, `DS4_TARBALL_SHA256`
    and `DS4_TARBALL_SIZE` keep naming the main build. `Ds4ModelSpec.build`
    defaults to `DS4_MAIN_BUILD`; only `ANTIREZ_ERGO_IQ2_XXS_Q2_K` names
    `DS4_ERGO_BUILD`. The catalog JSON doesn't change: the build follows from
    `ds4_model_for(repo_id, filename)` (`ds4_build_for`). A test checks that
    every spec's build is pinned and every extra pin serves a model.
  - **On disk.** Each build is `~/.kodo/ds4/<commit[:12]>/` with its own record,
    `kodo-ds4-build.json` (`{branch, commit}`), written only after `make`
    succeeded, so a half-built directory is never an install. The pre-D33
    record `~/.kodo/ds4/ds4-meta.json` is **still read** (as the main build):
    an existing install is found and not rebuilt after the upgrade, with no
    migration step. The main build **keeps writing** it too, so a kodo
    downgraded to before D33 still finds its build. A build deletes only the
    directories whose commit kodo no longer pins (and a `ds4-meta.json` that
    points at one), never another pinned build. Verified for real: building the
    ergo branch through `install_ds4` left the main build byte-identical (§7).
  - **Concurrency.** One process-wide lock still serializes every build and
    uninstall, whatever the commit: the builds share `~/.kodo/ds4` (the
    temporary download directory, the legacy record, the prune), and a build
    takes about 15 s, so per-commit locks would buy nothing.
  - **Install and launch.** `install_ds4(kodo_dir, progress, build)` and
    `ensure_ds4_installed` take the build (default main);
    `install_ds4_model` builds the spec's build, and only that one (an Ergo
    user doesn't need the main build). *Superseded by D43: every install
    builds every pinned build.* `_resolve_ds4_launch` launches the
    entry's build (`ds4-server` and `--chdir` from its directory) and refuses
    a missing or out-of-date one with a message naming the entry, the build and
    Kōdo Settings → Local Inference → DwarfStar. The main build's two messages
    are unchanged.
  - **Wire and panel** (WS_PROTOCOL §7.6p). `ds4.status`'s top-level
    `installed_commit`, `pinned_commit` and `up_to_date` keep meaning the main
    build, so the shipped kodo-vsix keeps working; a `builds` list adds one row
    per pinned build (`branch`, `pinned_commit`, `installed_commit`,
    `up_to_date`, `needed_by`: the installed entries that launch on it), and
    `all_up_to_date` covers every *wanted* build: the main one, and any other
    an installed model needs or that is on disk. Settings → DwarfStar
    **Install/Update** brings every wanted build up to its pin in one progress
    run (main first); **Uninstall** removes every build. The panel lists each
    extra build that is wanted, with the models that need it. *Superseded by
    D43: every pinned build is wanted, and the panel lists every build as
    `DwarfStar-<branch>: <commit>`.*
  - Rejected: one pin moved to `ergo` (the other families lose DwarfStar's
    newer work); a `ds4_commit` field in the catalog JSON (the spec already
    pins the file, and a user catalog can't add a DwarfStar commit kodo hasn't
    verified); keeping only the newest build per directory name (two branches
    must coexist); deleting `ds4-meta.json` on upgrade (a downgrade would
    rebuild).
- **D39: Ergo's name, file and memory figures.** The slug is `Ergo`, the
  base repo's name (`general.name` is "Amazon Ergo"; the card's tables say
  "Amazon Ergo", and the vendor goes in `llm_author`, "Amazon"). The one file
  ships: IQ2_XXS up and Q2_K down routed experts, the rest as released.
  `min_memory` and `memory` are 128, the only size DwarfStar ran it on.
  `ds4-ssd-streaming` stays on and is required: resident needs more than
  340 GiB of GPU budget, and a 128 GB start with it off fails (§7).
  `ds4-expert-cache` stays listed (a fixed size is honoured up to what is
  free). The entry ships although DwarfStar measured only **1.66 tokens a
  second** of generation on an M5 Max (DwarfStar's README), because the
  maintainer asked for it; its `mac_tip` and README say plainly that it suits
  a patient question more than an agent session.
- **D40: Ergo's context knob defaults to 64K and stops at 256K.** Ergo's f32
  KV cache costs 128 KiB per token plus 0.94 GiB for the sliding-window
  layers and about 1.33 GiB of prefill scratch, and with the model larger
  than the Metal budget DwarfStar caches only a fifth of the free budget in
  Metal buffers (the rest is left to macOS's file cache). Measured on 128 GB
  (§7), the automatic cache is 11.96 / 11.15 / 9.56 / 6.35 GiB at 32K / 64K /
  128K / 256K. `ds4-context-ergo` offers 32K, **64K**, 128K and 256K. 64K, not
  the 128K every other family defaults to, because DwarfStar measured Ergo's
  prompt reading at 57–69 tokens a second on an M5 Max: 64K tokens already
  take about 20 minutes to fill, 128K over half an hour, and 64K costs only
  7% of 32K's expert cache while leaving room for an agent's system prompt,
  tools and files. 512K is left out because on 128 GB it starts with 9 cached
  expert pairs and 1M because it doesn't start there. Rejected: offering them
  for 256 GB Macs (nothing measured, and at these prompt speeds a 512K context
  would take hours to fill).
- **D41: Ergo thinks on or off, and sampling stays DwarfStar's.** ds4 writes
  no effort text for Ergo, so every enabled level renders the same prompt;
  the row is `ds4_ergo_reasoning` with `off` → `none` and `on` → `high`
  (ds4-server's own default), default `on` (the card: Ergo "always
  reasons"). The ergo branch has no `amazon-ergo` thinking alias, and the
  `model` kodo sends is the entry name. ds4-server injects a default system
  prompt ("You are Ergo, a model built by Amazon…") only when a request has no
  system message; kodo always sends one (`_build_oai_messages`, even an empty
  one), verified on the ergo build: 12 prompt tokens with kodo's empty system
  message, 49 without one. Sampling: the card's `generation_config` is
  temperature 1.0 and top-p 0.99; ds4-server uses temperature 1, top-p 1 and
  min-p 0.05 with reasoning on. kodo sends no sampling of its own (D7, D28).
- **D42: DeepSeek V4.1's `max` effort needs no particular context**
  (correction, 2026-12-20). Since D8 kodo's texts said V4.1 honours `max` only
  at a context of 393,216 tokens or more and runs it as `high` below that, and
  `ds4-context` labelled its 384K option "enables Max effort". That was wrong
  for the pinned DwarfStar: `ds4_think_mode_for_context` (ds4.c:64774-64780)
  exempts `DS4_MODEL_FAMILY_DEEPSEEK41`, like Mistral 5, so `max` is sent and
  rendered as effort 100 at any context. The claim is gone from the knob, the
  thinking-family comment, kodo-vsix's Max description and the docs. The 384K
  option stays as an ordinary size, so a stored selection of it still
  resolves. GLM-5.3-Flash keeps its threshold note: the same function does
  not exempt GLM, so there `max` really runs as `high` below 393,216 tokens
  (D35).

- **D43: installing DwarfStar installs every pinned build** (the
  maintainer's decision, 2026-12-20). Until now a build was *wanted* only
  when it was the main one, an installed model ran on it, or it was already
  on disk, so the ergo build appeared and disappeared with Amazon Ergo and a
  model install built only its own build. Now DwarfStar is one thing to the
  user: the main and ergo commits are both hardcoded (`DS4_BUILDS`, each with
  its tarball SHA-256 and size, re-downloaded and re-checked 2026-12-20:
  `b16525aa…1889` / 16,721,471 bytes and `fd56d16f…4b46` / 18,710,033
  bytes), and every install brings **both** up to their pins.
  - `kodo.llms.ds4.install_ds4_builds(kodo_dir, progress, builds=DS4_BUILDS)`
    is "install DwarfStar": each build not at its pin is downloaded,
    refused unless its SHA-256 is the pinned one, unpacked and built, in
    order, as one progress run (only the last build's 100 ends it; nothing
    to do → a single 100). The builds of the set are never pruned by one
    another's install (`_prune` keeps the whole set, which only matters for
    tests' unpinned builds). A checksum failure stops the run; builds already
    finished stay. `ensure_ds4_installed(kodo_dir, progress)` runs it off the
    event loop and lost its `build` argument; `install_ds4_model` calls it, so
    installing any DwarfStar model installs both builds first.
  - Server: `ds4.install` calls `install_ds4_builds`; `all_up_to_date` is
    every pinned build at its pin. `needed_by` stays on the wire, only
    informational (a kodo-vsix from before D43 still shows it). An install
    from before D43 with only the main build reports `all_up_to_date: false`,
    so the panel offers Update, which adds the ergo build.
  - Build labels in progress messages follow the panel's notation,
    `DwarfStar-main dd23541a2df7`, `DwarfStar-ergo c980180a044d`.
  - Panel (kodo-vsix `DwarfStarSection.tsx`): one line per build,
    `DwarfStar-main: <commit>` then `DwarfStar-ergo: <commit>` (12 characters,
    linked to the commit; "not installed yet" when missing), then
    "DwarfStar is up to date." when every build is at its pin, or "Please
    update DwarfStar to the recommended revision." when a build is missing
    or at another commit.
  - Cost: an ergo build (~19 MB download, ~15 s `make`) for users who never
    run Ergo. Rejected: keeping "wanted" builds (the user's call).

- **D44: Qwen3.8-Flash-Next offers 512K and 1M through YaRN, set by a knob
  option's environment** (the maintainer's decision, 2026-12-21: "Env on knob
  options"). DwarfStar's pinned main build applies the model card's static
  YaRN (HF `_compute_yarn_parameters`, beta_fast 32 / beta_slow 1) whenever
  `DS4_QWEN4_YARN_FACTOR` is above 1 (ds4.c:7775-7808); there is no flag. A
  longer `--ctx` without it is allocated but only warned about (ds4.c:62160).
  The llama.cpp family already offered both sizes (`context-qwen4exp`,
  `--rope-scale` 2 and 4).
  - `KnobOption.env: dict[str, str]` (default empty), beside `llama_args`.
    `validate_knobs` refuses two knobs on one entry setting the same variable
    (`knob_owned_env`, the flag invariant's twin) and names that aren't
    `[A-Z_][A-Z0-9_]*`. `knob_selection_env` composes like
    `knob_selection_args`; `resolve_effective_llama_env(kodo_dir, entry,
    choice)` is the Default profile's env, empty for a user-defined profile
    (launch args only) and for a `custom_server_url`.
  - `LlamaLaunch.env` carries it, for both engines. `LlamaServer(…, env=)`
    spawns with `os.environ` plus it. Base args have no env counterpart.
  - **The env is part of the server's identity.** `build_llama_command(cfg,
    args, env)` puts `NAME=VALUE` elements, in name order, before the argv,
    the way a shell spells it. That one list is what `plan_llama_command`
    returns, what `LlamaServer.command` and `llama-server.json` record, and
    what the lease compares, so a server is never reused for a launch whose
    environment it lacks. Without env the list is unchanged, so no runtime
    file or binding written before this restarts anything.
  - `ds4-context-qwen38` gains `512k` (`--ctx 524288`, factor 2) and `1m`
    (`--ctx 1048576`, factor 4), named "512K (YaRN-extended)" and "1M
    (YaRN-extended)" like the llama.cpp knob. The default stays 128K: static
    YaRN applies to the whole session and costs some quality even on short
    prompts (DwarfStar's own comment).
  - Measured plans (2026-12-21, sparse stand-ins, same machine and argv as
    §7, YaRN line printed: "factor 2 … mscale 1.0693", "factor 4 … mscale
    1.1386"): graph reserve 32.35 GiB at 512K and 57.01 GiB at 1M. Q2 plans
    74.19 and 98.86 GiB with every expert cached; Q4 plans 104.66 GiB with
    every expert at 512K, and 105.52 GiB at 1M with only 15,668 of 25,088
    experts cached (39.60 GiB).
  - Wire and UI: each knob option on `knob_defs` gains `env`; kodo-vsix's
    Configure modal shows it first in the option's launch line
    (`DS4_QWEN4_YARN_FACTOR=4, --ctx 1048576`). A session's parameters list
    an `env:<NAME>` row beside the `flag:` rows.
  - Not done: a user-defined profile can't set an environment variable, so a
    hand-written ds4 profile with `--ctx 1048576` runs without YaRN.

## 3. The model files: antirez's ready-made GGUFs

**Update 2026-12-20 (Amazon Ergo):** one single GGUF from `antirez/ergo-gguf`
at commit `6d4d3445d2d0a91250a5c898e1a4fbe05584ef16` (2026-12-02), spec
`ANTIREZ_ERGO_IQ2_XXS_Q2_K`, built for `DS4_ERGO_BUILD` (D33):

| entry | file | bytes | SHA-256 (HF LFS = the ergo branch's README) |
|---|---|---|---|
| `antirez-ergo-iq2-xxs-q2-k` | `Ergo-IQ2_XXS-Q2_K.gguf` | 368,112,467,968 | `5458f08f…4e72` |

Calibrated IQ2_XXS up and Q2_K down routed experts (18.75 MiB per pair,
295.31 GiB), BF16 attention, shared experts, router, dense FFN and output, F32
norms and embeddings (39.50 GiB resident besides the embeddings). No MTP, no
vision. The ergo branch's `download_model.sh` checks only the size. Details:
the family README.

**Update 2026-12-20 (Mistral 5 Flash Preview):** three single GGUFs from
`antirez/mistral-5-flash-gguf` at commit
`d02b239a38304650b5715ed3ec2246b874b60889` (2026-12-18), specs
`ANTIREZ_MISTRAL_5_FLASH_Q2_K`, `ANTIREZ_MISTRAL_5_FLASH_IQ2_XXS_Q2_K` and
`ANTIREZ_MISTRAL_5_FLASH_MXFP4`:

| entry | file | bytes | SHA-256 (HF LFS = `download_model.sh`) |
|---|---|---|---|
| `antirez-mistral-5-flash-q2-k` | `NemoChonk-Flash-422B-A24B-Preview-Q8_0-Q2_K.gguf` | 158,274,979,200 | `83381daf…a470` |
| `antirez-mistral-5-flash-iq2-xxs-q2-k` | `NemoChonk-Flash-422B-A24B-Preview-Q8_0-IQ2_XXS-Q2_K.gguf` | 143,609,595,264 | `82751e3a…e5f6` |
| `antirez-mistral-5-flash-mxfp4` | `NemoChonk-Flash-422B-A24B-Preview-Q8_0-MXFP4.gguf` | 243,008,308,608 | `20147904…b519` |

Each holds the language model (Q8_0 dense weights, 16.76 GiB of non-expert
tensors), the MTP layer and, on the next 64 KiB boundary after the last
language tensor, a complete BF16 image-encoder GGUF (3.16 GiB). They differ in
the routed experts: Q2_K up (calibrated) and Q2_K down, calibrated IQ2_XXS up
and Q2_K down, or the checkpoint's MXFP4. Details: the family README.

**Update 2026-12-20 (GLM-5.3-Flash):** two single GGUFs from
`antirez/glm-5.3-flash-gguf` at commit
`b2fa29d7a6b410db11221c904973967b80b760f5` (2026-08-28), specs
`ANTIREZ_GLM_53_FLASH_Q2` and `ANTIREZ_GLM_53_FLASH_Q4_K`:

| entry | file | bytes | SHA-256 (HF LFS; `download_model.sh` lists none) |
|---|---|---|---|
| `antirez-glm-53-flash-q2` | `GLM-5.3-Flash-Q2.gguf` | 96,505,816,384 | `e81fd624…5b32` |
| `antirez-glm-53-flash-q4-k` | `GLM-5.3-Flash-Q4_K.gguf` | 190,875,526,464 | `c7a0d950…5221` |

Both hold the 45 trunk blocks and the MTP block (`blk.45`). Q2 has IQ2_XXS
gate/up and Q2_K down experts with Q8_0 dense weights (89.87 GiB of tensors),
Q4_K has Q4_K experts with BF16 KDA projections (177.77 GiB). The repo's FP8
file (327 GB) is not shipped: the pinned DwarfStar can't load it. Details:
the family README.

**Update 2026-12-20:** Qwen3.8-Flash-Next's files are two single GGUFs from
`antirez/qwen3.8-flash-next-gguf` at commit
`d600fe1a43d2e1cdcadb85144ce3142f66f9eefe` (2026-09-14), specs
`ANTIREZ_QWEN38_FLASH_NEXT_Q2` and `ANTIREZ_QWEN38_FLASH_NEXT_Q4`:

| entry | file | bytes | SHA-256 (HF LFS = `download_model.sh`) |
|---|---|---|---|
| `antirez-qwen38-flash-next-q2` | `Qwen3.8-Flash-Next-Q2.gguf` | 147,207,127,040 | `b1b93fa6…cac9` |
| `antirez-qwen38-flash-next-q4` | `Qwen3.8-Flash-Next-Q4.gguf` | 177,280,286,720 | `68094446…5a8a` |

Both hold the trunk, the MTP layer and Qwen's original BF16 n-gram table
(95.37 GiB, read row by row from disk). Q2 has IQ2_XXS gate/up and padded
Q2_K down experts (MTP layer Q4_K/MXFP4), Q4 has Q4_K gate/up and MXFP4 down
in all 49 layers. Details: the family README.

The DeepSeek entries below read `antirez/deepseek-v4.1-flash-gguf` at commit
`430c6440ef58ddb561e43d8e7b13ecc0e4a8cc2a` (2026-12-16). Their specs are
`ANTIREZ_DS41_1214_Q2` and `ANTIREZ_DS41_1214_MXFP4` in
`kodo.llms.ds4._models`.

| entry | file(s) | runnable file | SHA-256 (from `download_model.sh`) |
|---|---|---|---|
| `antirez-deepseek-v41-flash-1214-q2` | `DeepSeek-V4.1-Flash-1214-IQ2_XXS-Q2_K-imatrix.gguf` | the same file, 365,713,686,528 bytes | `72090daa…74c9` |
| `antirez-deepseek-v41-flash-1214-mxfp4` | `DeepSeek-V4.1-Flash-1214-MXFP4-experts-0000{1..9}-of-00009.gguf` | `DeepSeek-V4.1-Flash-1214-MXFP4-experts.gguf`, 501,609,136,128 bytes | `07a977bd…0a0e` |

Both are DeepSeek's 1214 checkpoint (source revision `8108c1f4` in their
metadata), with Q8_0 attention, shared experts and output, F16 small matrices,
and the Engram tables as the checkpoint's own FP8 values, stored as raw I8
rows (202.76 GB, `e4m3_e8m0_32_row264`). They differ in the routed experts:

- **Q2**: IQ2_XXS gate/up and Q2_K down in all 40 layers (153 GB),
  calibrated with antirez's `1214-control.imatrix` (recipe "IQ2_XXS legacy,
  native 8192"). 9.49 MiB per expert.
- **MXFP4**: the checkpoint's native MXFP4 experts, unchanged (289 GB).
  18.8 MiB per expert. DwarfStar calls it its reference build.

### 3a. How they differ from unsloth's quants

Read off every shard header of both repos and compared tensor by tensor
(2026-12-20; unsloth at `d84dcdef`):

| | unsloth (llama.cpp layout) | antirez (DwarfStar layout) |
|---|---|---|
| Engram table | one combined `per_layer_token_embd` | per layer (`blk.1.engram_embd`, `blk.14.engram_embd`) |
| Engram values | re-quantized: Q8_0 in UD-Q4_K_XL, Q5_K in UD-Q2_K_XL, unsloth-only MXFP8 (type 43) in UD-Q8_K_XL | the checkpoint's FP8, unchanged |
| Engram gate | folded into one F32 `engram_gate` | `engram_q_norm` and `engram_k_norm` |
| metadata | llama.cpp's keys | DwarfStar's (`engram.primes`, `multipliers`, `encoding`, `layer_ids`) |
| alignment | 32 | 16 KiB (the MXFP4 shards are 32 until merged) |

Per quant:

- **UD-Q8_K_XL vs MXFP4.** The same MXFP4 experts. unsloth keeps every
  dense matrix BF16 (361 Q8_0 matrices in antirez's file, plus the small
  ones, which are F16 in antirez's). As a file it is the more precise
  one, but DwarfStar loads no BF16 matrix. Converted with DwarfStar's
  quantizer, it became antirez's file exactly.
- **UD-Q4_K_XL vs MXFP4.** The same experts and the same 361 Q8_0 matrices.
  30 small tensors (`token_embd`, `engram_kv`, the indexer and compressor
  projections) are Q8_0 in unsloth and F16 in antirez, and the 80 `hc_*_fn`
  mixers are F32 in unsloth and F16 in both DwarfStar files.
- **UD-Q2_K_XL vs Q2.** Different quants. unsloth mixes expert types by layer
  (gate/up IQ2_XXS ×13, IQ2_XS ×2, IQ2_S ×10, IQ3_XXS ×15; down IQ3_XXS ×20,
  IQ3_S ×10, MXFP4 ×7, IQ2_XXS ×3; 191 GB) with Q6_K dense matrices in 13
  layers. DwarfStar has no kernels for most of those types, which is why
  kodo's conversion followed antirez's uniform recipe in the first place.

### 3b. Merging the MXFP4 shards while downloading

DwarfStar loads no split DeepSeek file (it loads split GGUFs only for one Qwen
layout), and its V4.1 loader wants the original 16 KiB-aligned file.
`Ds4ShardMerger` (`kodo.llms.ds4._merge`) rebuilds it the way
`gguf-tools/merge_deepseek41_shards.py` does:

1. **Plan** (9 header reads, a few seconds): every shard must be shard *i*
   of 9 (`split.no`/`split.count`), only the first may carry metadata beyond
   the three `split.*` keys, the shards together must hold
   `split.tensors.count` tensors, each shard's tensors must sit where its
   32-byte layout puts them, and the file must be the size its header
   describes. The output header copies the first shard's metadata records
   byte for byte, drops `split.*`, rewrites `general.alignment` to 16384, and
   re-lays out the tensor directory at 16 KiB. The planned size must equal the
   published one. Checked 2026-12-20 against the real shards: the planned
   5,832,704-byte header is **byte-identical** to the one
   `merge_deepseek41_shards.py` builds from the same headers (sparse
   stand-in shards), and the size is 501,609,136,128.
2. **Stream**: tensors are cut into 32 MiB range reads, 16 in parallel
   (plus a few queued), and written **in order**, with zero padding to each
   16 KiB boundary. That order lets the SHA-256 grow with the file, so there
   is no second pass over 502 GB. The `.journal` beside `<file>.partial`
   records the written prefix and a signature of the plan every 5 s.
3. **Check**: at the end, the digest must equal the published SHA-256. On
   a mismatch the partial file and journal are deleted and the install fails
   (`DownloadError`). The next install starts over, because the bytes can't
   be trusted. Otherwise the file is renamed into place.

Pause stops after the queued reads. Resume truncates the partial file to the
journaled prefix, re-hashes that prefix from disk (several GB/s, so a few
minutes at worst for a nearly finished file; the progress bar shows the
prefix meanwhile), then continues. A journal from a different plan is
ignored and the merge restarts.

## 4. Install: DwarfStar build plus model download

`local_llm.install` (and `local_llm.resume`) on a ds4 entry calls
`kodo.llms.ds4.install_ds4_model` with the entry's `Ds4ModelSpec`
(`ds4_model_for(repo_id, filename)`):

1. `ensure_ds4_installed(kodo_dir, progress)` (`install_ds4_builds` off
   the event loop, the same call the settings panel's `ds4.install` makes):
   for every pinned build (D43: `DS4_MAIN_BUILD`, which every model but Ergo
   runs on, and `DS4_ERGO_BUILD`, which Ergo runs on, D33) that isn't
   recorded at its pinned commit, download
   `https://github.com/antirez/ds4/archive/<commit>.tar.gz`, refuse it unless
   its SHA-256 is the build's pinned one (D12), unpack it to
   `~/.kodo/ds4/<commit[:12]>/`, run `make -j<cpus> ds4-server` and write the
   build's record (`kodo-ds4-build.json`; the main build also
   `~/.kodo/ds4/ds4-meta.json`, the pre-D33 record, which is still read).
   Build directories of commits kodo no longer pins are deleted; other
   pinned builds are not. About 15–30 s on an M5 Max. Needs the Xcode Command
   Line Tools. Progress goes out as `(percent, message)`: download 2–50,
   checksum 52, unpack 55, `make` 60, record 98, done 100. `uninstall_ds4`
   removes `~/.kodo/ds4` (every build) under the same lock; downloaded models
   stay. (Builds made before D18 also built `libds4quants.dylib`; it is
   simply unused now.)
2. A single-file model (Q2) is `LocalModelManager.download_model(entry.name,
   repo, file, revision=<pinned>)`, the ordinary download path, resumable
   from its `.part` file.
3. A split model (MXFP4) is planned (§3b), then
   `LocalModelManager.produce_model(entry.name, …, producer)` records one
   MAIN file of the merged size. The producer runs the merger on a worker
   thread and reports progress into the record once a second.
   `local_llm.pause` sets the manager's cancel flag and the record turns
   PAUSED. Resume reruns this step from the journal.

A failure anywhere surfaces as a `DownloadError`, so the extension gets the
usual `local_llm_error` notification. Expected throughput is the network's.
The old converter streamed from the same CDN at about 115 MB/s on a 1 Gbit/s
link, which would be about 73 minutes for the merge and 53 for Q2.

## 5. Catalog entries and knobs

A ds4 catalog file adds `"engine": "ds4"`. `repo_id`/`filename` name the
model's file (its first shard if split), and `ds4_model_for(repo_id,
filename)` must know it (a test enforces this for every shipped ds4 entry,
and that the spec is pinned to a commit).
Its `base_llama_args` are layered over `DS4_BASE_ARGS` (`--ctx 131072`), not
llama.cpp's. Its knobs may only be DwarfStar's, and a llama.cpp entry may not
list them (`engine_allows_knob`, checked in `validate_catalog_entry`).
`llamacpp_version` must be 0. `mtp_supported` is true exactly when the entry
lists `ds4-mtp` (D25; before 2026-12-20 it had to be false). An entry lists
exactly one context knob, its family's. kodo adds no
`--parallel` (ds4-server serves one session unless `--batched-session`).

| knob id | flag | options (default bold) | used by |
|---|---|---|---|
| `ds4-context` | `--ctx` | 32K, 64K, **128K**, 256K, 384K, 1M | DeepSeek V4.1 |
| `ds4-context-qwen38` | `--ctx` (+ `DS4_QWEN4_YARN_FACTOR` past 256K, D44) | 32K, 64K, **128K**, Native (256K), 512K and 1M (YaRN-extended) | Qwen3.8-Flash-Next |
| `ds4-context-glm53` | `--ctx` | 32K, 64K, **128K**, 256K, 384K (lets `max` effort apply), Native (1M) | GLM-5.3-Flash |
| `ds4-context-mistral5` | `--ctx` | 32K, 64K, **128K**, 256K, 512K, Native (1M) | Mistral 5 Flash Preview |
| `ds4-context-ergo` | `--ctx` | 32K, **64K**, 128K, 256K | Amazon Ergo (D40) |
| `ds4-ssd-streaming` | `--ssd-streaming` | **on**, off (fully resident) | all; GLM-5.3-Flash Q2 defaults to off (D34) |
| `ds4-expert-cache` | `--ssd-streaming-cache-experts` | **automatic**, 32/48/64/80 GB | all |
| `ds4-mtp` | `--mtp --mtp-exact-sampling` | off, **on** | entries whose GGUF has an MTP layer (Qwen3.8, GLM-5.3-Flash, Mistral 5 Flash Preview) |

User-defined profiles still open the llama.cpp flag catalog in the profile
editor. A profile for a ds4 entry must be written with ds4 flags by hand.

Shipped entries:

| family | entry | download | on disk | spec | memory (min / recommended) |
|---|---|---|---|---|---|
| `DeepSeek-V4.1-Flash-1214` | `antirez-deepseek-v41-flash-1214-q2` | 365.7 GB, one file | 365.7 GB | `ANTIREZ_DS41_1214_Q2` | 64 / 128 GB |
| `DeepSeek-V4.1-Flash-1214` | `antirez-deepseek-v41-flash-1214-mxfp4` | 501.6 GB, 9 shards merged on the fly | 501.6 GB | `ANTIREZ_DS41_1214_MXFP4` | 64 / 128 GB |
| `Qwen38-Flash-Next-DwarfStar` | `antirez-qwen38-flash-next-q2` | 147.2 GB, one file | 147.2 GB | `ANTIREZ_QWEN38_FLASH_NEXT_Q2` | 64 / 64 GB |
| `Qwen38-Flash-Next-DwarfStar` | `antirez-qwen38-flash-next-q4` | 177.3 GB, one file | 177.3 GB | `ANTIREZ_QWEN38_FLASH_NEXT_Q4` | 64 / 128 GB |
| `GLM-5.3-Flash` | `antirez-glm-53-flash-q2` | 96.5 GB, one file | 96.5 GB | `ANTIREZ_GLM_53_FLASH_Q2` | 128 / 128 GB (resident by default) |
| `GLM-5.3-Flash` | `antirez-glm-53-flash-q4-k` | 190.9 GB, one file | 190.9 GB | `ANTIREZ_GLM_53_FLASH_Q4_K` | 128 / 256 GB |
| `Mistral-5-Flash-Preview` | `antirez-mistral-5-flash-q2-k` | 158.3 GB, one file | 158.3 GB | `ANTIREZ_MISTRAL_5_FLASH_Q2_K` | 128 / 128 GB |
| `Mistral-5-Flash-Preview` | `antirez-mistral-5-flash-iq2-xxs-q2-k` | 143.6 GB, one file | 143.6 GB | `ANTIREZ_MISTRAL_5_FLASH_IQ2_XXS_Q2_K` | 128 / 128 GB |
| `Mistral-5-Flash-Preview` | `antirez-mistral-5-flash-mxfp4` | 243.0 GB, one file | 243.0 GB | `ANTIREZ_MISTRAL_5_FLASH_MXFP4` | 128 / 256 GB |
| `Ergo` | `antirez-ergo-iq2-xxs-q2-k` | 368.1 GB, one file | 368.1 GB | `ANTIREZ_ERGO_IQ2_XXS_Q2_K` (ergo build) | 128 / 128 GB |

## 6. Launch and requests

`resolve_llama_launch` routes a ds4 entry to `_resolve_ds4_launch`. It uses
the `ds4-server` of the DwarfStar build the entry's model needs (D33; it
refuses a missing or out-of-date build with a message naming it), the
resolved knob args plus `--chdir <that build's source tree>` (ds4-server compiles its Metal kernels from `metal/*.metal`),
and no MTP head or reasoning budget. `LlamaServerConfig.engine` makes
`build_llama_command` emit `ds4-server --model P --host H --port N <args>`
(there are no `--log-file`/`--alias` flags; its output goes to
`logs/llama-server-startup.log`). The readiness probe polls `GET /v1/models`
(ds4-server has no `/health`) for up to 30 minutes, because it opens its port
only after loading and seeding the expert cache.

Requests use the same OpenAI client. `_build_thinking_extra_body` sends
`{"reasoning_effort": <the tier's value>}` and **no** `max_tokens` for every
ds4 family (D26); the value comes from the family's row in
`DS4_THINKING_FAMILIES`, `off` always going out as `"none"`. ds4-server bounds
a request by its context, and the models want long outputs (DeepSeek asks for
at least 256K of output room). ds4-server ignores request keys it
doesn't know and honours temperature, top-p, min-p, top-k and presence
penalty. It streams reasoning as `reasoning_content` and tool calls in OpenAI
form (it parses DeepSeek's DSML tool blocks itself).

ds4-server's parser accepts `none`, `minimal`, `low`, `medium`, `high`,
`xhigh` and `max` for every model, plus the integer strings `"0"` to `"100"`
(`ds4_think_mode_parse_level`), which kodo never sends; anything else is HTTP
400. Each model renders the names its own way:

| family (row) | tiers → sent | how ds4 renders them | default |
|---|---|---|---|
| `ds4_reasoning_effort` (DeepSeek V4.1) | `off`→`none`, `low`, `high`, `max` | "Reasoning Effort: N": `low` 50, `high` 75, `max` 100; `medium` renders no line, so it isn't offered | `high` |
| `ds4_qwen38_reasoning_effort` (Qwen3.8-Flash-Next) | `off`→`none`, `low`, `medium`, `xhigh` | `low` → "set to low"; `medium` → no line (the model's medium); `high`/`xhigh`/`max` → "set to xhigh"; `none` → empty think block | `xhigh` (shown as High) |
| `ds4_glm_reasoning_effort` (GLM-5.3-Flash) | `off`→`none`, `high`, `max` | `low`/`medium`/`high` → "Reasoning Effort: High"; `max` → "Reasoning Effort: Max", run as High below `--ctx` 393216; `none` → empty think block | `high` |
| `ds4_mistral5_reasoning_effort` (Mistral 5 Flash Preview) | `off`→`none`, `low`, `high`, `max` | a `[MODEL_SETTINGS]` block `{"reasoning_effort": "low"\|"high"\|"max"}` plus a `[THINK]` prefill; `medium` → `high`; no context threshold; `none` → neither, but the model may still reason | `high` |
| `ds4_ergo_reasoning` (Amazon Ergo) | `off`→`none`, `on`→`high` | no effort text: every enabled level ends the prompt `Assistant<ctrl0><ctrl1>`; `none` adds `<ctrl2>` (an empty reasoning block) | `on` |

ds4's V4.1 effort mapping (`ds4_deepseek41_reasoning_effort_text`): `low` = 50,
`high` = 75 (the model's default), `max` = 100, at any context size
(`ds4_think_mode_for_context` exempts V4.1, D42). `medium` exists in
ds4's parser but renders no effort line for V4.1, so kodo doesn't offer it.
Qwen3.8's rendering is `ds4_qwen4_reasoning_effort_text`; the `max` context
threshold changes nothing there, since `high` and `max` render alike.
GLM's is `ds4_glm_reasoning_effort_text`, and there the threshold is real
(`ds4_think_mode_for_context` doesn't exempt GLM), which is why
`ds4-context-glm53` offers 384K. The integer strings
`"1"`–`"100"` would render as Max on GLM and skip that check; kodo never sends
them. Mistral 5's is `ds4_mistral5_settings`: the effort goes into Tekken's
`[MODEL_SETTINGS]` block and the prompt ends with `[THINK]`; `none` writes
neither, which omits the request rather than forbidding reasoning.
`ds4_think_mode_for_context` exempts Mistral 5, so its `max` applies at any
context. Ergo's is `render_ergo_chat` on the ergo build: it writes no effort
text, so kodo offers only on and off (D41).

Adoption across a kodo restart reads `engine` from the runtime file and
rebuilds the config with the binary of the running model's DwarfStar build. `kodo-llama-server` passes the
entry's engine through. `kodo-memcheck` refuses ds4 entries.

## 7. Measured on a 128 GB Mac

**Amazon Ergo and the ergo build (2026-12-20).** Same machine. The ergo
build went through kodo's own installer (`install_ds4(~/.kodo,
build=DS4_ERGO_BUILD)`): tarball checksum, unpack to
`~/.kodo/ds4/c980180a044d/`, `make ds4-server`, record, about 13 s. The main
build `dd23541a2df7`, recorded before D33 in `ds4-meta.json`, stayed
byte-identical (binary and record) and is still found as the main build. Then
the ergo `ds4-server` ran on a sparse stand-in file (the file at its full
size, its real 15,122,432-byte header fetched by HTTP range at `6d4d3445`,
zeros after it) with kodo's default argv (`--ctx N --ssd-streaming`), loaded
it and answered `/v1/models` (`amazon-ergo`) in 4–7 s. Memory only:

| context | KV | context buffers | automatic expert cache |
|---|---|---|---|
| 32K | 4.94 GiB | 6.27 GiB | 11.96 GiB, 653 pairs |
| **64K (default)** | 8.94 | 10.27 | 11.15, 609 |
| 128K | 16.94 | 18.27 | 9.56, 522 |
| 256K | 32.94 | 34.27 | 6.35, 347 |
| 512K | 64.56 | 65.23 (66.27 at chunk 2,048, halved to 1,024) | 0.16, 9 |
| 1M | — | 130.27 | does not start |

Plus 39.50 GiB of resident weights (from the header; Ergo's loader prints no
`ds4: memory:` line). Streaming off failed at 64K; a fixed 32 GB cache gave
1,747 pairs and 80 GB was lowered to 3,044 (55.74 GiB, all that is free).
`reasoning_effort` `none` and `high` returned HTTP 200 (`high` with
`reasoning_content`), an unknown value HTTP 400; kodo's empty system message
kept the injected default system prompt out (12 prompt tokens against 49).
Speed can't be measured on zeros; DwarfStar's own M5 Max figure is 1.66
tokens a second of generation.

**Mistral 5 Flash Preview (2026-12-20), memory plans only.** Same machine,
DwarfStar `dd23541a2df7`, kodo's default argv (`--ssd-streaming --mtp
--mtp-exact-sampling`), on sparse stand-in files (each file at its full size
with its real first 16 MiB and the first 4 MiB of its embedded vision GGUF,
fetched by HTTP range at `d02b239a`, zeros elsewhere). ds4-server loaded each,
vision encoder included, printed its plan and answered `/v1/models` within
1 s.

| file | 32K | 64K | **128K** | 256K | 512K | 1M |
|---|---|---|---|---|---|---|
| KV (all files) | 1.08 GiB | 2.09 | 4.12 | 8.19 | 16.31 | 32.56 |
| Q2_K expert cache | 66.35 GiB, 9,860 experts | 65.35, 9,711 | 63.35, 9,414 | 59.34, 8,819 | 51.34, 7,630 | 34.35, 5,104 |
| IQ2_XXS-Q2_K expert cache | 67.09, 11,166 | — | 64.08, 10,666 | — | — | 35.09, 5,840 |
| MXFP4 expert cache | 62.08, 5,698 | — | 59.08, 5,423 | — | — | 30.08, 2,761 |

Every plan is 93.2–94.0 GiB: 16.76 GiB of resident dense weights, 2.65 GiB of
buffers, a prefill expert reserve (6.89/6.15/11.16 GiB), the KV, and the
expert cache, which pays for the KV GiB for GiB (the automatic budget's share
of the 107.52 GiB working set falls from 84% at 32K to 54% at 1M). Of the
18,944 routed experts (MTP layer included), Q2_K caches about half at 128K,
IQ2_XXS-Q2_K 56%, MXFP4 29%. The 3.16 GiB image encoder is mapped outside the
plan. The Q2_K 128K plan was identical without `--mtp`.

**GLM-5.3-Flash (2026-12-20), memory plans only.** Same machine, DwarfStar
`dd23541a2df7`, `--ssd-streaming --mtp --mtp-exact-sampling` (Q4_K's default
argv; Q2's default is resident, which would load the whole file and was not
run), on sparse stand-in files (the real 9,515,200-byte header fetched by HTTP
range at `b2fa29d7`, zeros after it). ds4-server loaded each, printed its plan
and answered `/v1/models` within 1 s.

| file | 32K | 64K | **128K** | 256K | 384K | 1M | expert cache (up to 384K / at 1M) |
|---|---|---|---|---|---|---|---|
| Q2, streaming | 89.36 GiB | 89.78 | 90.64 | 92.10 | 93.55 | 93.85 | 73.98 GiB, 11,223 of 12,384 experts / 66.97 GiB, 10,159 |
| Q4_K, streaming | 89.36 | — | 90.64 | — | 93.53 | 93.85 | 63.93 GiB, 4,849 / 56.91 GiB, 4,317 |

KV (compact DSA only) is 0.37/0.73/1.46/2.92/4.38/11.69 GiB, buffers
2.98–3.17 GiB, resident dense weights 8.24 (Q2) or 14.49 GiB (Q4_K), prefill
reserve 3.80 or 7.59 GiB. The MTP draft state isn't in the plan (allocated on
the first draft); the Q2 128K plan was identical without `--mtp`. Resident Q2
is estimated, not measured: 89.87 GiB of weights plus the same KV and buffers,
about 94.5 GiB at 128K and 104.7 GiB at 1M.

**Qwen3.8-Flash-Next (2026-12-20), memory plans only.** Same machine,
DwarfStar `dd23541a2df7`, kodo's default argv (`--ssd-streaming --mtp
--mtp-exact-sampling`), on sparse stand-in files (each file truncated to its
full size, its real header fetched by HTTP range at `d600fe1a`, zeros after
it). ds4-server loaded each, printed its plan and answered `/v1/models`
within 1 s; zero weights say nothing about speed.

| file | 32K | 64K | **128K** | 256K | expert cache (all four) |
|---|---|---|---|---|---|
| Q2 | 51.07 GiB | 52.61 | 55.69 | 61.86 | 34.10 GiB, all 24,576 trunk experts |
| Q4 | 81.54 | 83.08 | 86.16 | 92.33 | 63.40 GiB, all 25,088 experts |

Resident dense weights are 6.32 GiB, the graph reserve (KV plus buffers)
9.22/10.77/13.85/20.01 GiB, staging 1.42 (Q2) or 2.59 GiB (Q4). The plans
were identical without `--mtp`. Per-context breakdown: the family README.

**DeepSeek V4.1.** Measured 2026-12-19 on an Apple M5 Max with 128 GB RAM (40-core GPU, internal
SSD), DwarfStar `dd23541a2df7`, SSD streaming, automatic expert cache, with
kodo's converted UD-Q4_K_XL file (removed by D18). That file had the MXFP4
entry's layout, size and expert format, differing only in 30 small tensors
(§3a), so the memory and speed figures carry over to the MXFP4 entry. The Q2
entry was not measured. Memory is DwarfStar's own startup plan
(`ds4: memory: …`). Speeds are from short interactive requests (18–980 prompt
tokens, 8–300 output tokens) right after start, so the expert cache was still
warming. They show the order of magnitude, not a benchmark.

| context | KV | buffers | dense weights | expert cache | prefill reserve | planned |
|---|---|---|---|---|---|---|
| 32K | 0.21 GiB | 7.70 | 9.37 | 63.17 | 13.45 | 93.90 GiB |
| 64K | 0.40 | 7.88 | 9.37 | 62.18 | 13.45 | 93.27 |
| **128K (default)** | 0.79 | 8.24 | 9.37 | 62.18 | 13.45 | 94.02 |
| 256K | 1.57 | 8.96 | 9.37 | 60.18 | 13.45 | 93.53 |
| 384K | 2.35 | 9.68 | 9.37 | 59.18 | 13.45 | 94.03 |
| 1M | 6.26 | 13.29 | 9.37 | 51.18 | 13.45 | 93.54 |

DwarfStar sizes the automatic budget from Metal's recommended working set
(107.5 GiB on this machine) and takes 79% of it for weights plus experts, so
the plan stays near 94 GiB and the context only trades against the expert
cache. That is why the default became **128K**, not the 64K first written: on
128 GB it costs exactly the same expert cache as 64K.

- **Load**: `ds4-server` answered `/v1/models` 10 s after launch, both
  standalone and launched by kodo.
- **128 GB, 64K/128K**: generation 8–19 tok/s while warming (about 12 tok/s
  typical, through kodo's own `LlamaPlugin` path). Time to first token was
  13–18 s for prompts of 830–980 tokens with tools: a short prefill still
  sweeps all 40 layers' experts from the SSD.
- **64 GB, emulated**: `--simulate-used-memory 64` locks 64 GiB first, but the
  automatic budget still planned 93 GiB (it reads Metal's working-set size,
  not free memory). So the run also passed `--ssd-streaming-cache-experts 28GB`,
  which is what the automatic rule gives on a 64 GB Mac (about 48 GiB working
  set × 79% − 9.4 GiB dense weights). It planned 45.65 GiB (14.55 GiB dynamic
  cache, 831 experts) and generated about 6.5 tok/s. **Not run on real 64 GB
  hardware.**
- **Correctness through kodo**: the real `read_file` ToolSpec produced a
  `ToolCallEvent` (`{"path": "/etc/hosts"}`), the tool result round trip
  answered correctly, `off` answered with no reasoning, and `low`/`high`
  streamed `reasoning_content` (high reasoned longer).

## 8. Limits and follow-ups

- **Headless and Harbor** attach through `RemoteLlamaEndpoint`, which probes
  llama-server's `/props`. ds4 entries are not supported there.
- **DSpark speculative decoding** (DwarfStar's `--dspark` with a V4.1 support
  GGUF) is not wired. ds4 doesn't run it with SSD streaming anyway ("the main
  model must be resident for the drafter").
- **Vision**: the 1214 vision encoder (`--vision`) is not wired.
- **Disk KV cache** (`--kv-disk-dir`) is not exposed. A knob would need a
  path under `~/.kodo`, which static knob values can't express.
- **CUDA/ROCm DwarfStar builds** and Linux are not supported (D6).
- **The startup purge** deletes a retired ds4 entry's built file like any
  download, but a stray `~/.kodo/ds4/` build stays until the next build
  deletes every build kodo no longer pins (D33). Every pinned build stays
  installed whatever models are installed (D43); Uninstall DwarfStar removes
  them all.
- **Neither DeepSeek antirez download has been run end to end through kodo
  yet** (366 GB and 502 GB); nor have the two Qwen3.8 ones (147 GB and
  177 GB), the two GLM-5.3-Flash ones (97 GB and 191 GB) or the three
  Mistral 5 Flash Preview ones (158, 144 and 243 GB) or the Amazon Ergo one
  (368 GB), see their bullets below. The MXFP4 merge is verified by the
  header identity check in §3b, by tests that split a synthetic model like
  `gguf-split` and merge it back byte for byte (in memory and over HTTP
  range requests), and, on a real install, by the published SHA-256.
- **The DeepSeek Q2 entry (`antirez-deepseek-v41-flash-1214-q2`) is
  unmeasured**: memory plan, speed and quality on a 128 GB or 64 GB Mac.
- **Qwen3.8-Flash-Next is measured only as memory plans** (sparse files):
  no speed, quality, real download or kodo session yet, and its 64 GB
  figures are estimates. Whether `ds4-mtp` (default on) pays off under SSD
  streaming on Apple Silicon, for Q2 especially, whose MTP experts are
  restaged on every call, is not known; an entry's `knob_defaults` can turn
  it off if not.
- **No prefill-chunk knob.** DwarfStar's guide starts small Macs with
  `--prefill-chunk 1024` or less, which shrinks the context buffers several
  times over (Qwen3.8 at 128K: about 5.8 GiB instead of 13.85). kodo always
  runs DwarfStar's default (8192 for Qwen3.8), which is why the Qwen3.8
  entries' floor is 64 GB rather than the 32 GiB DwarfStar ran them on.
- **Qwen3.8 at 512K and 1M** (D44) is measured only as memory plans. Long
  prompts on real weights, with YaRN on, have not been run, so recall at
  those lengths and prefill time are unknown. A user-defined profile can't
  set the YaRN variable.
- **Vision** for Qwen3.8 (`--vision` with ggml-org's mmproj) is not wired.
- **GLM-5.3-Flash is measured only as memory plans** (sparse files, streaming
  only): no speed, quality, real download or kodo session, no resident Q2
  start (its default, D34), and nothing on 64 or 256 GB. DwarfStar publishes
  no checksum for these files, so their SHA-256s are Hugging Face's alone.
  GLM MTP under SSD streaming (the Q4_K default) is in no DwarfStar doc or QA
  item; if it is slower or broken, the Q4_K entry's `knob_defaults` should
  turn `ds4-mtp` off. GLM's FP8 file and its vision encoder (`--vision`) are
  not wired.
- **Mistral 5 Flash Preview is measured only as memory plans** (sparse
  files): no speed, quality, real download or kodo session, nothing on 64 or
  256 GB. Whether `ds4-mtp` (default on) pays off on Flash under SSD
  streaming is unknown: DwarfStar measured MTP only on Nano run resident and
  skips its fused MTP graph when streaming; if it is slower, the entries'
  `knob_defaults` should turn it off. The embedded image encoder loads with
  every start (kodo can't turn it off, `--vision` only replaces it) and is
  not used: kodo sends no images. The card's min-p 0.005 is not applied;
  ds4-server's 0.05 is (D38). Mistral 5 Nano is not shipped.
- **Amazon Ergo is measured only as memory plans** (a sparse file, plus
  request acceptance): no speed, quality, real download or kodo session,
  nothing on 64 or 256 GB. DwarfStar's own figure is 1.66 tokens a second of
  generation on an M5 Max, which makes it impractical for agent sessions.
  The ergo build lacks 117 `main` commits; only Ergo runs on it. No
  `--prefill-chunk` knob (DwarfStar's 8192 reads long prompts about 23%
  faster at about four times the scratch memory), and DwarfStar's
  `--ssd-streaming-preload-experts` (Ergo's GGUF ranks its experts) isn't
  wired. When Ergo reaches DwarfStar's `main`, the spec's build should move to
  `DS4_MAIN_BUILD` and `DS4_ERGO_BUILD` be dropped; the next build then
  deletes the ergo directory.
- **unsloth's quants can't run on DwarfStar as published** (§3a). A future
  unsloth-only quant would need a converter again; git history before D18
  has one.
- **The sidebar doesn't know whether DwarfStar is installed.** With a
  DwarfStar model selected and DwarfStar uninstalled, "▶ Start DwarfStar"
  fails with the launch error pointing to Kōdo Settings → Local Inference →
  DwarfStar.
