# DwarfStar (ds4) Backend

> Status: landed 2026-12-19 with one model, DeepSeek-V4.1-Flash-1214 UD-Q4_K_XL
> from unsloth, run with SSD streaming on Apple Silicon. Related:
> [LLM_REGISTRY.md](LLM_REGISTRY.md) §4 (catalog entries, knobs),
> [LOCAL_INFERENCE.md](LOCAL_INFERENCE.md) (the managed local server),
> [LOCAL_MODEL_MANAGER.md](LOCAL_MODEL_MANAGER.md) (downloads),
> `catalog/DeepSeek-V4.1-Flash-1214/README.md` (the model).

## Contents

1. [What and why](#1-what-and-why)
2. [Decisions](#2-decisions)
3. [The model file: why kodo rebuilds it](#3-the-model-file-why-kodo-rebuilds-it)
4. [Install: DwarfStar build plus model build](#4-install-dwarfstar-build-plus-model-build)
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
- **D2: run unsloth's own UD-Q4_K_XL, rebuilt into DwarfStar's layout.** The
  maintainer asked for "4 bit quant from unsloth". DwarfStar refuses unsloth's
  llama.cpp-layout GGUF, so kodo converts it (§3). DwarfStar's own
  `ds41f-mxfp4` release turned out to be the same weights. The MXFP4 experts
  and every Q8_0 matrix are byte-identical between the two files, so the
  converted file differs only in 70 small F16 tensors (rebuilt from unsloth's
  Q8_0, which DwarfStar would have made from BF16) and two informational
  metadata strings. Recorded so a later change can switch to DwarfStar's file
  if wanted: that is a different `repo_id`/`filename` and no conversion.
- **D3: stream the conversion; never hold the source on disk.** Downloading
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

## 3. The model file: why kodo rebuilds it

Both headers were read and diffed tensor by tensor (2026-12-19), unsloth's
`UD-Q4_K_XL` at repo commit `d84dcdef` against DwarfStar's
`DeepSeek-V4.1-Flash-1214-MXFP4-experts` shards:

| | unsloth UD-Q4_K_XL | DwarfStar layout | conversion |
|---|---|---|---|
| metadata keys | llama.cpp's (`deepseek41.block_count`, `ple.*`) | `config.json`'s (`deepseek41.num_hidden_layers`, `engram.*`) | rebuilt from the base repo's `config.json` + `tokenizer.json` and unsloth's Engram arrays (token map, primes, multipliers are byte-identical) |
| routed experts | MXFP4 | MXFP4 | copied; bytes identical |
| attention, shared experts, output | Q8_0 | Q8_0 | copied; bytes identical |
| token embedding, hyper-connection mixers, KV compressors, indexer projections, Engram KV | Q8_0 / F32 | F16 (required by `weights_validate_layout`) | Q8_0 dequantized exactly, rounded once to F16; F32 narrowed (exact here) |
| Engram gate | one F32 `engram_gate` = `q_weight * k_weight` (folded by llama.cpp's converter) | `engram_q_norm` and `engram_k_norm`, multiplied in `kernel_dsv41_engram_add` | `q_norm` = the gate, `k_norm` = ones |
| Engram tables | the Q4 quant ships them as a 209 GB Q8_0 table (lossy) | `[264, rows]` int8 per layer, `e4m3_e8m0_32_row264` | taken from unsloth's `engram/…-MXFP8.gguf_file` (the checkpoint's exact FP8; unsloth stores 33-byte blocks: one E8M0 scale, then 32 E4M3) and reshuffled per row into 256 values + 8 scales. Lossless, and byte-identical to DwarfStar's rows |
| alignment | 32, split in 9 shards | 16 KiB (Apple Silicon page), one file | one file, every tensor on a 16 KiB page |

With `general.name` and `deepseek41.quantization` normalized, the planned
5.8 MB header is **byte-identical** to the header DwarfStar's own
`merge_deepseek41_shards.py` produces, including the tensor order and every
offset. Spot checks of the data matched as described in the last column.
unsloth's quant-specific Q8_0 Engram shard (`-00008-of-00009`) is never
downloaded.

Code: `kodo.llms.ds4._convert` (`Ds41UnslothConverter`, `UNSLOTH_DS41_1214_Q4_SPEC`),
stdlib only (no numpy). The output is `<models dir>/<entry name>/DeepSeek-V4.1-Flash-1214-UD-Q4_K_XL-ds4.gguf`.
While it is being written, `.partial` and `.journal` files sit beside it.

## 4. Install: DwarfStar build plus model build

`local_llm.install` (and `local_llm.resume`) on a ds4 entry calls
`kodo.llms.ds4.install_ds4_model`:

1. `ensure_ds4_installed`: if `~/.kodo/ds4/ds4-meta.json` doesn't record the
   pinned commit, download `https://github.com/antirez/ds4/archive/<commit>.tar.gz`,
   unpack it to `~/.kodo/ds4/<commit[:12]>/`, and run `make -j<cpus> ds4-server`.
   Older builds are deleted. About 30 s on an M5 Max. Needs the Xcode
   Command Line Tools.
2. Plan the conversion (headers plus two JSON files, about 3 s) for its size.
3. `LocalModelManager.produce_model(entry.name, …, producer)`: the record gets
   one MAIN file of that size. The producer runs the converter on a worker
   thread with 16 parallel range streams, reporting progress into the record
   once a second. `local_llm.pause` sets the manager's cancel flag, so the
   converter stops after its in-flight chunks and the record turns PAUSED.
   Resume reruns this step, and the journal skips finished chunks.

A failure anywhere surfaces as a `DownloadError`, so the extension gets the
usual `local_llm_error` notification. Throughput was the network's: about
115 MB/s on a 1 Gbit/s link, or about 75 minutes for the 501.6 GB file. The
converter is stdlib-only, so the Engram row shuffle (strided `bytearray` slice
assignment, 264 slices per chunk) holds the GIL. It ran at about 140 MB/s on an
M5 Max (0.45 s per 64 MB chunk), so on a link faster than about 1.2 Gbit/s the
CPU, not the network, sets the pace of the last ~203 GB. numpy would lift that,
but kodo doesn't depend on it.

## 5. Catalog entries and knobs

A ds4 catalog file adds `"engine": "ds4"`. `repo_id`/`filename` name the
**source** quant (its first shard), and `ds4_conversion_for(repo_id, filename)`
must know a recipe for it (a test enforces this for every shipped ds4 entry).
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
SSD), DwarfStar `dd23541a2df7`, the converted 501.6 GB file, SSD streaming,
automatic expert cache. Memory is DwarfStar's own startup plan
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
- **Conversion**: 85 minutes for 501.6 GB, about 115 MB/s while copying, then
  about 85 MB/s through the Engram tail (the GIL-bound shuffle, §4). 120 random
  4 KiB samples of experts, Q8_0 matrices and Engram rows were byte-identical
  to DwarfStar's own release. The 4 that differed were F16 tensors, as
  designed.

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
