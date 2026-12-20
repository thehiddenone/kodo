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
> Related:
> [LLM_REGISTRY.md](LLM_REGISTRY.md) §4 (catalog entries, knobs),
> [LOCAL_INFERENCE.md](LOCAL_INFERENCE.md) (the managed local server),
> [LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) (downloads),
> `catalog/DeepSeek-V4.1-Flash-1214/README.md` (the model).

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
  one process-wide lock, so the two never build at once.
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

## 3. The model files: antirez's ready-made GGUFs

Both entries read `antirez/deepseek-v4.1-flash-gguf` at commit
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

1. `ensure_ds4_installed` (`install_ds4` off the event loop, the same call
   the settings panel's `ds4.install` makes): if `~/.kodo/ds4/ds4-meta.json`
   doesn't record the pinned commit, download
   `https://github.com/antirez/ds4/archive/<commit>.tar.gz`, refuse it unless
   its SHA-256 is `DS4_TARBALL_SHA256` (D12), unpack it to
   `~/.kodo/ds4/<commit[:12]>/` and run `make -j<cpus> ds4-server`. Older
   builds are deleted. About 30 s on an M5 Max. Needs the Xcode Command Line
   Tools. Progress goes out as `(percent, message)`: download 2–50, checksum
   52, unpack 55, `make` 60, record 98, done 100. `uninstall_ds4` removes
   `~/.kodo/ds4` under the same lock; downloaded models stay. (Builds made
   before D18 also built `libds4quants.dylib`; it is simply unused now.)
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
`llamacpp_version` must be 0 and `mtp_supported` false. kodo adds no
`--parallel` (ds4-server serves one session unless `--batched-session`).

| knob id | flag | options (default bold) |
|---|---|---|
| `ds4-context` | `--ctx` | 32K, 64K, **128K**, 256K, 384K (lets `max` effort apply), 1M |
| `ds4-ssd-streaming` | `--ssd-streaming` | **on**, off (fully resident) |
| `ds4-expert-cache` | `--ssd-streaming-cache-experts` | **automatic**, 32/48/64/80 GB |

User-defined profiles still open the llama.cpp flag catalog in the profile
editor. A profile for a ds4 entry must be written with ds4 flags by hand.

Shipped entries (all `catalog/DeepSeek-V4.1-Flash-1214/`):

| entry | download | on disk | spec |
|---|---|---|---|
| `antirez-deepseek-v41-flash-1214-q2` | 365.7 GB, one file | 365.7 GB | `ANTIREZ_DS41_1214_Q2` |
| `antirez-deepseek-v41-flash-1214-mxfp4` | 501.6 GB, 9 shards merged on the fly | 501.6 GB | `ANTIREZ_DS41_1214_MXFP4` |

## 6. Launch and requests

`resolve_llama_launch` routes a ds4 entry to `_resolve_ds4_launch`. It uses
the DwarfStar build's `ds4-server`, the resolved knob args plus `--chdir
<source tree>` (ds4-server compiles its Metal kernels from `metal/*.metal`),
and no MTP head or reasoning budget. `LlamaServerConfig.engine` makes
`build_llama_command` emit `ds4-server --model P --host H --port N <args>`
(there are no `--log-file`/`--alias` flags; its output goes to
`logs/llama-server-startup.log`). The readiness probe polls `GET /v1/models`
(ds4-server has no `/health`) for up to 30 minutes, because it opens its port
only after loading and seeding the expert cache.

Requests use the same OpenAI client. `_build_thinking_extra_body` sends
`{"reasoning_effort": "none" | "low" | "high" | "max"}` and **no** `max_tokens`
for the ds4 family. ds4-server bounds a request by its context, and DeepSeek
asks for at least 256K of output room. ds4-server ignores request keys it
doesn't know and honours temperature, top-p, min-p, top-k and presence
penalty. It streams reasoning as `reasoning_content` and tool calls in OpenAI
form (it parses DeepSeek's DSML tool blocks itself).

ds4's V4.1 effort mapping (`ds4_deepseek41_reasoning_effort_text`): `low` = 50,
`high` = 75 (the model's default), `max` = 100. `max` applies only when
`--ctx` ≥ 393216, and below that ds4 runs it as `high`. `medium` exists in
ds4's parser but renders no effort line for V4.1, so kodo doesn't offer it.

Adoption across a kodo restart reads `engine` from the runtime file and
rebuilds the config with DwarfStar's binary. `kodo-llama-server` passes the
entry's engine through. `kodo-memcheck` refuses ds4 entries.

## 7. Measured on a 128 GB Mac

Measured 2026-12-19 on an Apple M5 Max with 128 GB RAM (40-core GPU, internal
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
| 384K (Max effort) | 2.35 | 9.68 | 9.37 | 59.18 | 13.45 | 94.03 |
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
  download, but a stray `~/.kodo/ds4/` build stays until the next install
  replaces it.
- **Neither antirez download has been run end to end through kodo yet**
  (366 GB and 502 GB). The merge is verified by the header identity check
  in §3b, by tests that split a synthetic model like `gguf-split` and merge
  it back byte for byte (in memory and over HTTP range requests), and, on a
  real install, by the published SHA-256.
- **The Q2 entry is unmeasured**: memory plan, speed and quality on a 128 GB
  or 64 GB Mac.
- **unsloth's quants can't run on DwarfStar as published** (§3a). A future
  unsloth-only quant would need a converter again; git history before D18
  has one.
- **The sidebar doesn't know whether DwarfStar is installed.** With a
  DwarfStar model selected and DwarfStar uninstalled, "▶ Start DwarfStar"
  fails with the launch error pointing to Kōdo Settings → Local Inference →
  DwarfStar.
