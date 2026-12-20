# DeepSeek-V4.1-Flash-1214 — catalog notes

Added 2026-12-19. Base model `deepseek-ai/DeepSeek-V4.1-Flash-1214` (MIT,
DeepSeek, repo created 2026-12-12). Since 2026-12-20 the shipped files are
antirez's ready-made DwarfStar GGUFs in `antirez/deepseek-v4.1-flash-gguf`
(repo commit `430c6440ef58ddb561e43d8e7b13ecc0e4a8cc2a`, 2026-12-16). The first
version shipped unsloth's quants from `unsloth/DeepSeek-V4.1-Flash-1214-GGUF`
(repo commit `d84dcdef7b153330554f89c54070152486b12b8f`), rebuilt at install. It
is the first catalog family that runs on **DwarfStar** (`"engine": "ds4"`)
instead of llama.cpp. The engine, the conversion and every design decision are in
[doc/DS4_BACKEND.md](../../../../../../doc/DS4_BACKEND.md). This file records
the model-specific facts and choices.

## What the maintainer asked for

"Add deepseek 4.1 1214 … investigate how to run it on 128GB or 64GB setups and
make it happen", then, during the work: "your goal is to run 4 bit quant from
unsloth on 128 GB mac, use DwarfStar (ds4) with Metal SSD Streaming, add this
as a new back end." The work was to proceed without questions, so the choices
below are recorded with their reasons.

On 2026-12-20, reviewing it: "conversion after download is not super user
friendly, we need a ready-to-use model somewhere". After the comparison of
antirez's and unsloth's files (doc/DS4_BACKEND.md §3a), the maintainer chose
to ship only antirez's files, with the MXFP4 shards merged while they
download (D18, D19).

## Architecture, read off the GGUF headers

Read by HTTP range fetch from unsloth's UD-IQ1_S and UD-Q4_K_XL shards
(identical metadata apart from file type and imatrix keys), and matching
antirez's files:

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
  quants. unsloth's `dspark-*.gguf` files are DSpark block drafters
  (`general.architecture = dflash`), not MTP heads. They are not wired (see
  doc/DS4_BACKEND.md §8).
- Vision: unsloth's `mmproj-{BF16,F16}.gguf` and antirez's
  `DeepSeek-V4.1-Flash-1214-Vision.gguf` (DwarfStar's `--vision` encoder)
  exist. Neither is wired.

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

Two of antirez's files ship, both downloaded ready to run. Specs, pins and
checksums: `ANTIREZ_DS41_1214_Q2` and `ANTIREZ_DS41_1214_MXFP4` in
`kodo.llms.ds4._models`. The checksums are the ones the pinned DwarfStar's
`download_model.sh` checks.

| entry | download | what runs |
|---|---|---|
| `antirez-deepseek-v41-flash-1214-q2` | one 365.7 GB file | IQ2_XXS gate/up, Q2_K down experts; Q8_0 dense |
| `antirez-deepseek-v41-flash-1214-mxfp4` | nine shards, merged on the fly into one 501.6 GB file | native MXFP4 experts; Q8_0 dense |

Both keep the Engram tables as the checkpoint's own FP8 values and the small
matrices as F16, which is what DwarfStar requires.

- **MXFP4** is DwarfStar's reference build: the checkpoint's routed experts
  unchanged. It is byte-identical to what kodo's former UD-Q8_K_XL conversion
  produced, and differs from the former UD-Q4_K_XL conversion only in 30 small
  tensors that the Q4 build had rounded through unsloth's Q8_0.
- **Q2** is DwarfStar's 2-bit recipe, calibrated with antirez's own imatrix
  (`1214-control.imatrix`). Each expert is 9.49 MiB instead of 18.8 MiB, so
  the same expert cache holds about twice as many. kodo's former UD-Q2_K_XL
  conversion followed the same recipe with unsloth's imatrix.
- **Not shipped**: the repo's original-release Q4 (`DeepSeek-V4.1-Flash-Q4.gguf`,
  Q4_K experts) and its 1017 files are other checkpoints (D22).

### Former entries (2026-12-19 to 2026-12-20)

`unsloth-deepseek-v41-flash-1214-ud-q{2,4,8}-k-xl` streamed unsloth's
quants and rebuilt them in DwarfStar's layout, requantizing what DwarfStar
can't load (the 2-bit and 3-bit expert types, BF16, Q6_K). They were removed
with the converter (doc/DS4_BACKEND.md D18), and the startup purge deletes
their files. How unsloth's quants differ from antirez's is in
doc/DS4_BACKEND.md §3a.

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

`min_memory` is **64** and `memory` is **128** (GB) for both. Q2 would
plausibly run below 64 GB (9.4 GB dense weights plus a smaller cache), but
that wasn't measured, so it carries the same floor. DwarfStar needs SSD
streaming for the 4-bit build on anything smaller than a 512 GB Mac. 128 GB is
where it was built and run. 64 GB ran in emulation at about half the speed.
`gpu_tip` says plainly that there is no PC path: the entry runs on DwarfStar's
Metal backend only (doc/DS4_BACKEND.md D6). Disk: 366 GB for Q2 and 502 GB
for MXFP4. The MXFP4 shards are streamed into the merged file, never stored
side by side.

## Measured

Measured 2026-12-19 on an Apple M5 Max with 128 GB RAM (40-core GPU, internal
SSD), DwarfStar `dd23541a2df7`, SSD streaming, automatic expert cache, with
kodo's former UD-Q4_K_XL conversion. That file had the MXFP4 entry's layout,
size and experts (30 small tensors differed), so these figures stand for the
MXFP4 entry. The Q2 entry hasn't been measured. Memory is DwarfStar's own startup plan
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

## Not verified

- A real 64 GB Mac (only emulated, see above).
- Long agent sessions: everything above is short requests on a freshly
  started server. Sustained speed with a warm expert cache, and prefill of
  long prompts, weren't measured.
- Either antirez download end to end through kodo (366 GB and 502 GB), and
  the kodo-vsix UI flow (install button, progress bar, pause and resume). The
  merge's planned header was checked byte for byte against DwarfStar's
  `merge_deepseek41_shards.py` on the real shard headers, and tests merge a
  synthetic split model back byte for byte. A real install also checks the
  published SHA-256.
- The Q2 entry: memory plan, speed, quality.
- `max` effort at 384K context in a real session.
