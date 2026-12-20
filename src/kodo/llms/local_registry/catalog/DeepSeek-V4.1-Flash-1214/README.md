# DeepSeek-V4.1-Flash-1214 — catalog notes

Added 2026-12-19. Base model `deepseek-ai/DeepSeek-V4.1-Flash-1214` (MIT,
DeepSeek, repo created 2026-12-12), quantized by unsloth in
`unsloth/DeepSeek-V4.1-Flash-1214-GGUF` (created 2026-12-14, files as of repo
commit `d84dcdef7b153330554f89c54070152486b12b8f`, 2026-12-15). It is the
first catalog family that runs on **DwarfStar** (`"engine": "ds4"`) instead of
llama.cpp. The engine, the conversion and every design decision are in
[doc/DS4_BACKEND.md](../../../../../../doc/DS4_BACKEND.md). This file records
the model-specific facts and choices.

## What the maintainer asked for

"Add deepseek 4.1 1214 … investigate how to run it on 128GB or 64GB setups and
make it happen", then, during the work: "your goal is to run 4 bit quant from
unsloth on 128 GB mac, use DwarfStar (ds4) with Metal SSD Streaming, add this
as a new back end." The work was to proceed without questions, so the choices
below are recorded with their reasons.

## Architecture, read off the GGUF headers

Read by HTTP range fetch from unsloth's UD-IQ1_S and UD-Q4_K_XL shards
(identical metadata apart from file type and imatrix keys):

- `general.architecture = deepseek41`, `size_label = 748B-A16B`,
  `block_count = 40`, `context_length = 1048576` (YaRN factor 16 over 64K).
- MoE: 384 routed experts, 6 used per token, 1 shared. MLA-style attention
  with one KV head of 512 dims, a 128-token sliding window, per-layer KV
  compression (`compress_ratios`), KV sharing from layers 2/8/14/20, a
  sparse-attention indexer, and 4-way hyper-connections.
- **Engram** (DeepSeek's n-gram memory) on layers 1 and 14: 768,022,850 rows
  of 256 values (196.6B values). That table is most of every file (110.6 GB at
  IQ4_NL up to 393 GB at BF16), and both llama.cpp and DwarfStar read it row by
  row from disk instead of loading it.
- No `nextn_predict_layers` key: the checkpoint's 3 MTP layers are not in the
  quants. The repo's `dspark-*.gguf` files are DSpark block drafters
  (`general.architecture = dflash`), not MTP heads. They are not wired (see
  doc/DS4_BACKEND.md §8).
- Vision: `mmproj-{BF16,F16}.gguf` exist. They are not wired, because DwarfStar
  needs its own `--vision` encoder build.

## Why DwarfStar and not llama.cpp

Mainline llama.cpp runs this model too: `deepseek41` landed in b11870, and
`--lazy-mode` keeps the Engram table on disk. It even has a GPU LRU cache for
host-resident experts (`--moe-cache-mib`, `--moe-cache-fit` since b13435).
That route was investigated first. The maintainer then directed the work to
DwarfStar's Metal SSD streaming. No llama.cpp entry ships for this family. If
one is added later, it needs its own family slug or an engine-aware thinking
table, because `DS4_REASONING_EFFORT_FAMILY` keys this slug to ds4's request
format.

## Shipped entries

Three of unsloth's quants ship, all rebuilt into DwarfStar's layout at install
(doc/DS4_BACKEND.md §3 and §3a). UD-Q2_K_XL and UD-Q8_K_XL were added the same
day, on the maintainer's request "add UD-Q2_K_XL, UD-Q8_K_XL … expand
conversion procedure if needed".

| entry | built file | what runs |
|---|---|---|
| UD-Q2_K_XL | 365.7 GB | DwarfStar's Q2 layout: IQ2_XXS gate/up, Q2_K down, Q8_0 dense |
| UD-Q4_K_XL | 501.6 GB | native MXFP4 experts, unsloth's Q8_0 dense |
| UD-Q8_K_XL | 501.6 GB | DwarfStar's reference build: MXFP4 experts, Q8_0 and F16 from BF16 |

### UD-Q4_K_XL

- **Why this quant.** "4 bit quant from unsloth." UD-Q4_K_XL is unsloth's
  only 4-bit rung that mainline tools can read (UD-Q8_K_XL's MXFP8 Engram
  needs unsloth's fork). Despite the name, its routed experts are the
  checkpoint's native **MXFP4** (GGML type 39), and every dense matrix is Q8_0.
- **What actually runs** is a 501.6 GB DwarfStar GGUF built from it at install
  (doc/DS4_BACKEND.md §3): the same MXFP4 experts and Q8_0 matrices byte for
  byte, 70 small tensors as F16, and the Engram tables taken losslessly from
  unsloth's `engram/DeepSeek-V4.1-Flash-1214-engram-MXFP8.gguf_file` instead
  of the quant's own Q8_0 table. `size_hint` is that built file's size.

### UD-Q8_K_XL

unsloth's UD-Q8_K_XL keeps the checkpoint's MXFP4 experts and stores every
other matrix as BF16. DwarfStar loads no BF16 matrix, so at install the dense
matrices become Q8_0 and the small ones F16, made by DwarfStar's own quantizer
(`libds4quants`). The result is DwarfStar's own reference conversion: sampled
tensors were byte-identical to antirez's `DeepSeek-V4.1-Flash-1214-MXFP4-experts`
release. Its Q8_0 is also byte-identical to the UD-Q4_K_XL's, so the two
builds differ only in 70 small F16 tensors, exact here and rounded through
Q8_0 in Q4. Same size, memory and speed as Q4. It exists because it was asked
for, and because it is the reference build.

### UD-Q2_K_XL

The smaller rung. DwarfStar can't run it as unsloth made it, for three
reasons:

- most of its expert types (IQ2_XS, IQ2_S, IQ3_XXS, IQ3_S) have no DwarfStar
  kernels;
- its 13 Q6_K dense layers aren't a dense type DwarfStar loads;
- DwarfStar's SSD-streaming expert cache holds one expert size. A sparse-file
  test of a mixed build showed half the layers bypassing the cache, and its
  V4.1 path serves 2-bit experts only as IQ2_XXS gate/up with Q2_K down.

So the experts follow DwarfStar's own Q2 recipe. unsloth's IQ2_XXS gate/up
(layers 2–14) are kept. Every other expert is quantized from the checkpoint's
native MXFP4 at install, weighted by unsloth's published imatrix
(`imatrix_unsloth.gguf_file`). The dense layers are unsloth's, with the Q6_K
ones taken as Q8_0 from the UD-Q4_K_XL shards. Each expert is 9.49 MiB
instead of 18.8 MiB, so the same expert cache holds about twice as many
experts. Building it reads about 470 GB and quantizes for about 50 minutes on
16 cores. The details and rejected variants are in doc/DS4_BACKEND.md §3a.

- **Not shipped**: UD-IQ1_*, UD-IQ2_XXS, UD-IQ3_*, UD-Q3_K_XL. Like Q2, all
  use expert types DwarfStar can't load, so each would become the same
  DwarfStar recipe applied to the native weights.

## Thinking: `ds4_reasoning_effort`

DeepSeek V4.1 renders `Reasoning Effort: N (range 1-100…)` in its system
turn. ds4-server takes the request's top-level `reasoning_effort` and maps
`low` to 50, `high` to 75 (the default) and `max` to 100. `max` needs a context
of at least 393,216 tokens (otherwise ds4 uses `high`). `none` disables
thinking. kodo's tiers: `off` (sent as `none`), `low`, `high` (default),
`max`. unsloth's guide also names `medium` = 62, but that is an integer level.
ds4's V4.1 prompt writes no effort line for the named `medium`, so it isn't
offered.

## Context

`context_window` is the native 1048576 (`max_position_embeddings`). The
launch default is **128K** (`ds4-context`). With SSD streaming, the context
competes with the expert cache for memory, but V4.1's compressed KV cache
makes that competition small (see Measured). 384K is offered because it is
the threshold at which `max` effort applies.

**Update 2026-12-19:** the first version of this entry defaulted to 64K,
following DwarfStar's guide (which starts a 128 GB Mac at 32K for Q2). The
measured plans below show that 128K leaves exactly the same expert cache as
64K on 128 GB, so the default moved to 128K before the change landed.

## Sampling

The base card recommends temperature 1.0 and top-p 1.0, and unsloth adds
top-k off and min-p 0. ds4-server's defaults are temperature 1, top-p 1 and
min-p 0.05, and it has no sampling flags, so the entry has no sampling knobs.
A session's sampling overrides reach ds4 per request.

## Memory and tips

`min_memory` is **64** and `memory` is **128** (GB) for all three. Q2 would
plausibly run below 64 GB (9.4 GB dense weights plus a smaller cache), but
that wasn't measured, so it carries the same floor. DwarfStar needs SSD
streaming for the 4-bit build on anything smaller than a 512 GB Mac. 128 GB is
where it was built and run. 64 GB ran in emulation at about half the speed.
`gpu_tip` says plainly that there is no PC path: the entry runs on DwarfStar's
Metal backend only (doc/DS4_BACKEND.md D6). Disk: the built file is 502 GB.
The source shards are streamed, never stored.

## Measured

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

## Not verified

- A real 64 GB Mac (only emulated, see above).
- Long agent sessions: everything above is short requests on a freshly
  started server. Sustained speed with a warm expert cache, and prefill of
  long prompts, weren't measured.
- The kodo-vsix UI flow (install button, progress bar, pause and resume) for
  this entry. The server handlers are covered by tests, and the conversion
  and launch ran through the same functions from a script, not from the
  extension.
- `max` effort at 384K context in a real session.
