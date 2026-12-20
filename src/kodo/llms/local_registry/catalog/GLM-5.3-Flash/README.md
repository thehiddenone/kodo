# GLM-5.3-Flash — catalog notes

Added 2026-12-20. Base model `zai-org/GLM-5.3-Flash` (MIT, Z.ai, repo created
2026-08-25). The shipped files are antirez's ready-made DwarfStar GGUFs in
`antirez/glm-5.3-flash-gguf` (repo commit
`b2fa29d7a6b410db11221c904973967b80b760f5`, 2026-08-28). It is the third
catalog family that runs on **DwarfStar** (`"engine": "ds4"`), and the first
with an entry that kodo runs fully resident by default instead of streaming
it from the SSD (the Q2 file, on a 128 GB Mac). The engine and the shared decisions are in
[doc/DS4_BACKEND.md](../../../../../../doc/DS4_BACKEND.md) (D23–D32 for this
round, D34–D35 for this family). This file records the model-specific facts
and choices.

## What the maintainer asked for

"add additional models for ds4 backend: antirez/qwen3.8-flash-next-gguf,
antirez/glm-5.3-flash-gguf, antirez/mistral-5-flash-gguf, antirez/ergo-gguf",
then "add each model in its own branch, commit each one separately", then,
while away: "work on your own, use your best judgement, document decisions."
The maintainer chose one shared `ds4-mtp` knob, on by default, offered only by
entries whose file carries MTP weights. This family is the second of the four
and reuses the groundwork the Qwen3.8 change laid (per-family context knob,
`ds4-mtp`, a thinking-family row; D23–D28).

## Architecture, read off the GGUF headers

Read 2026-12-20 by HTTP range from both files at `b2fa29d7` (the whole header,
9,515,200 bytes, up to the data start; identical metadata in both):

- `general.architecture = glm5-next`, `block_count = 46` (45 trunk blocks
  plus one MTP block), `context_length = 1048576`, `embedding_length = 4096`,
  vocabulary 154,880. The card: "320B total parameters and just 18B active
  parameters".
- MoE: 288 routed experts, 8 used per token, 1 shared, expert width 2048,
  3 leading dense blocks; routed experts in blocks 3–45 (43 layers, 12,384
  experts). Hybrid attention: KDA (linear attention, 64 heads of 128) in 34
  blocks and DSA (absorbed MLA, `kv_lora_rank` 512, a pool-4 indexer choosing
  2,048 tokens) in 12, the MTP block included; 4-way hyper-connections.
- **MTP**: `glm5-next.nextn_predict_layers = 1`; `blk.45` is a full attention
  and routed-expert block plus `nextn.{eh_proj,enorm,hnorm,shared_head_norm}`
  (2.12 GiB in Q2, 4.02 GiB in Q4_K).
- No vision tensors. The repo's `GLM-5.3-Flash-Vision-Encoder.gguf` is
  DwarfStar's `--vision` helper; kodo doesn't wire it.
- The GGUF carries a chat template (byte-identical to the base repo's at
  `84c6a6aa`, the source revision the files name), but ds4-server doesn't use
  it: it renders GLM prompts in C, including GLM's
  `<tool_call>name<arg_key>…</arg_key><arg_value>…</arg_value></tool_call>`
  tool format, and parses tool calls back into OpenAI form.
- No `general.license`, `quantized_by` or imatrix keys; the repo has no README
  or LICENSE file. Licence and author come from the base repo.

## Why DwarfStar

DwarfStar's author published these files for DwarfStar, in its layout: the
architecture is `glm5-next`, which the pinned DwarfStar (`dd23541a2df7`) loads
natively (`config_validate_glm53_model`). kodo ships no llama.cpp GLM-5.3
entry, and whether mainline llama.cpp runs `glm5-next` was not checked. What
DwarfStar adds for the Q4_K file is SSD streaming: 14.5 GiB of dense weights
stay resident and the routed experts are read from the file through a cache,
so the 178 GiB file runs on a 128 GB Mac.

## Shipped entries

Both DwarfStar-runnable files ship, each one file downloaded ready to run with
the ordinary model download at the pinned revision. Specs:
`ANTIREZ_GLM_53_FLASH_Q2` and `ANTIREZ_GLM_53_FLASH_Q4_K` in
`kodo.llms.ds4._models`. The sizes and SHA-256s are Hugging Face's LFS values
at `b2fa29d7`. **The pinned DwarfStar's `download_model.sh` checks no GLM 5.3
checksum** (its `artifact_identity` lists none, and `verify_download` then
returns success), so unlike the DeepSeek and Qwen3.8 entries these SHA-256s
are not confirmed by DwarfStar; the download gets the usual size check.

| entry | file | size | SHA-256 (HF LFS) | routed experts |
|---|---|---|---|---|
| `antirez-glm-53-flash-q2` | `GLM-5.3-Flash-Q2.gguf` | 96,505,816,384 B | `e81fd624…5b32` | IQ2_XXS gate/up, Q2_K down (81.63 GiB, 6.75 MiB each), imatrix-calibrated |
| `antirez-glm-53-flash-q4-k` | `GLM-5.3-Flash-Q4_K.gguf` | 190,875,526,464 B | `c7a0d950…5221` | Q4_K gate, up and down (163.27 GiB, 13.5 MiB each) |

Q2's non-expert weights (8.24 GiB) are Q8_0 for attention, dense FFN, shared
experts, embeddings, output and most KDA projections, Q4_K for `kda_q` and
`kda_k`, BF16 for the mixers, indexer and `nextn.eh_proj`. Q4_K's (14.49 GiB)
are BF16 for every KDA projection, `token_embd` and `output`, and Q8_0 for
attention, dense FFN and shared experts. `quant_author` is antirez (the repo
owner, kodo's rule); `llm_author` is "Z.ai" (the LICENSE: "Copyright (c) 2026
Z.AI Co., Ltd"; no catalog entry named Z.ai before).

Not shipped: `GLM-5.3-Flash-FP8.gguf` (327 GB), which the pinned DwarfStar
can't load ("DwarfStar inference support for this paired FP8-code/scale
format is pending"; its `output_norm` is BF16 where DwarfStar requires F32),
and the vision encoder, which is a helper file, not a model.

## Thinking: `ds4_glm_reasoning_effort`

ds4-server reads the request's top-level `reasoning_effort` and renders GLM's
effort line itself (`ds4_glm_reasoning_effort_text`):

| ds4 value | rendered |
|---|---|
| `low`, `medium`, `high` (also `minimal`, `xhigh`) | "Reasoning Effort: High" |
| `max` | "Reasoning Effort: Max", but run as High when `--ctx` < 393,216 |
| `none` | thinking off: the prompt ends with an empty `<think></think>` |

kodo's tiers are therefore `off` (sent as `none`), `high` and `max`, with no
`max_tokens` (D26). A `low` tier would be `high` under another name. The
official template does render "Reasoning Effort: Low", so GLM itself has a
low level; DwarfStar just doesn't render it. The default is `high`,
ds4-server's own default for a request without an effort, not the card's
`max`: kodo's default context is 128K, where ds4 runs `max` as `high` anyway
(D35). `max` applies at 384K or more; the context knob offers 384K for it, and
kodo-vsix's `max` description says so. kodo never sends a number: ds4 renders
`"1"`–`"100"` as Max and skips the context check for them. ds4-server's model
aliases that force thinking on or off (`glm-5.3-flash-chat`, `-reasoner`…)
don't apply: the `model` kodo sends is its own registry name, never one of
those aliases.

## MTP: `ds4-mtp`, on by default

Both files carry the MTP block, so both entries list `ds4-mtp` and set
`"mtp_supported": true`. On, it passes `--mtp --mtp-exact-sampling` (D25);
GLM's draft cycle commits up to two tokens whatever `--mtp-draft` says, and
DwarfStar refuses an external `--mtp-model` for GLM. GLM MTP needs a GPU
backend (Metal here). With SSD streaming (Q4_K's default) nothing refuses MTP
and the draft step routes the MTP layer's experts through the streaming
path, but no DwarfStar doc or QA item exercises GLM MTP with streaming (see
Not verified). The resident Q2 is the configuration DwarfStar's QA runs its
GLM MTP gates on. The draft state is allocated on the first draft, outside
the startup plan: an F16 cache of about 1 KiB per context token (0.13 GiB at
128K, 1 GiB at 1M) plus a KDA and indexer state backup kodo did not size.

## Context

`context_window` is the native 1,048,576, the most DwarfStar accepts for GLM.
The knob is `ds4-context-glm53` (D24): 32K, 64K, **128K** (default), 256K,
384K (enables Max effort) and Native (1M). GLM 5.3 allocates its compact F16
DSA cache for the whole context up front, about 1.1 GiB per 100K tokens
(measured: 0.37 GiB at 32K, 1.46 at 128K, 4.38 at 384K, 11.69 at 1M), plus
about 3.1 GiB of fixed graph buffers. That is cheap enough that 128K, the long
agent session the other DwarfStar families default to, costs nothing in expert
cache on 128 GB (see Measured). DwarfStar prefills GLM in 2,048-token chunks
and refuses `--prefill-chunk`; kodo passes none.

## Sampling

The base model's `generation_config.json` has temperature 1.0 and top-p 0.95
(the card's per-benchmark settings use 0.95–1.0 and top-p 0.95–1.0). DwarfStar's
CLI and agent apply temperature 1.0, top-p 0.95, min-p 0 to GLM, but
ds4-server has no GLM override: through the server the defaults are
temperature 1, top-p 1, top-k 0 (off) and min-p 0.05, and it has no sampling
flags. The entries have no sampling knobs (D7, D28). A session's sampling
overrides reach ds4 per request (temperature, top-p, min-p, top-k, presence
penalty).

## Memory and tips

`min_memory` is **128** for both (the smallest Mac DwarfStar documents for
either file; nothing is published or measured for 64 GB). `memory` is **128**
for Q2 (DwarfStar: "One 128 GB Mac", "Intended for resident inference on
128 GB Macs") and **256** for Q4_K (DwarfStar's table: "256 GB | … GLM 5.3
Flash Q4"; on 128 GB it streams, see below).

**Q2 runs fully resident by default** (`knob_defaults`
`{"ds4-ssd-streaming": "off"}`, D34), the way DwarfStar's docs and QA run it
on 128 GB Macs. Resident at the default 128K it needs about 94.5 GiB (89.87
GiB of weights, 1.46 KV, 3.16 buffers; DwarfStar's QA gate is 94.09 GiB at
100K on an M5 Max) out of the 107.5 GiB Metal working set of a 128 GB Mac. With
SSD streaming on, the measured plan caches only 11,223 of the 12,384 experts
(91%) on the same Mac, so streaming would read the rest from the SSD on every
pass through them, a prefill above all, while resident reads nothing. The
`mac_tip` tells the user to quit memory-heavy apps first (DwarfStar: "Stop
other memory-heavy workloads before loading it resident") and to turn
streaming on if the start fails. At 1M, resident needs about 104.7 GiB
(estimated: weights plus the measured KV and buffers), too close to the
working set; the knob's 1M text says so.

**Q4_K streams** (the knob's default, on). On 128 GB DwarfStar plans 90.64
GiB at 128K: 14.49 GiB of dense weights resident and 63.93 GiB of expert cache,
4,849 of 12,384 experts (39%). DwarfStar measured this file on a 128 GB M5 Max
with automatic cache and no speculative decoding at 121 t/s initial prefill
and 11.9 / 14.9 t/s generation (2K prompt, 1K append, three-run median) and
says to "run Q4 only with a bounded SSD-streaming cache; never try to make it
fully resident" on 128 GB. On 256 GB it would fit resident (about 182 GiB at
128K, estimated); streaming stays the default there too, since it is the only
mode that starts on 128 GB.

`gpu_tip` says plainly there is no PC path (D6); Q2's doesn't claim SSD
streaming, since it runs resident. Disk: 97 GB (Q2) and 191 GB (Q4_K). Keep
the file on the internal SSD.

Licence: MIT, no commercial restrictions.

## Measured

Measured 2026-12-20 on an Apple M5 Max with 128 GB RAM, DwarfStar
`dd23541a2df7` (kodo's pin), with **sparse stand-in files**: each file
truncated to its full size with its real header (the first 9,515,200 bytes,
fetched by HTTP range at `b2fa29d7`) and zeros after it. ds4-server ran with
`--ctx N --ssd-streaming --mtp --mtp-exact-sampling --chdir <source>` (Q4_K's
default argv; Q2's default is resident, which was not run, because it would
load the whole 90 GiB file into memory), loaded each file, printed its startup
memory plan, and answered `GET /v1/models` within 1 s. The weights are zeros,
so these are **memory plans only, no speed and no quality**.

| file | context | KV | buffers | resident | expert cache | prefill reserve | planned |
|---|---|---|---|---|---|---|---|
| Q2 | 32K | 0.37 GiB | 2.98 | 8.24 | 73.98 (11,223 experts) | 3.80 | 89.36 GiB |
| Q2 | 64K | 0.73 | 3.04 | 8.24 | 73.98 | 3.80 | 89.78 |
| Q2 | **128K (default)** | 1.46 | 3.16 | 8.24 | 73.98 | 3.80 | 90.64 |
| Q2 | 256K | 2.92 | 3.16 | 8.24 | 73.98 | 3.80 | 92.10 |
| Q2 | 384K | 4.38 | 3.16 | 8.24 | 73.97 (11,221) | 3.80 | 93.55 |
| Q2 | 1M | 11.69 | 3.17 | 8.24 | 66.97 (10,159) | 3.80 | 93.85 |
| Q4_K | 32K | 0.37 | 2.98 | 14.49 | 63.93 (4,849 experts) | 7.59 | 89.36 |
| Q4_K | **128K (default)** | 1.46 | 3.16 | 14.49 | 63.93 | 7.59 | 90.64 |
| Q4_K | 384K | 4.38 | 3.16 | 14.49 | 63.90 (4,847) | 7.59 | 93.53 |
| Q4_K | 1M | 11.69 | 3.17 | 14.49 | 56.91 (4,317) | 7.59 | 93.85 |

DwarfStar's automatic budget takes 80% of the 107.52 GiB Metal working set
(86.02 GiB) for the resident weights plus cached experts, so up to 384K the
context costs no expert cache; at 1M it costs 7 GiB. The KV cache is the
compact DSA cache only (`raw 0.00`), allocated for the whole context and only
for the 11 DSA/indexer trunk layers (the log's `kv_layers=45` prints the total
layer count; DwarfStar sizes the GLM 5.3 cache by the 11 indexer layers).
GLM's streaming picked no fully resident layers (`--ssd-streaming-full-layers` auto chose 0). The Q2 128K plan was
identical without `--mtp`: the MTP draft state is allocated later, on the
first draft.

## Not verified

- Speed, quality and load time of either real file, through kodo or
  standalone. Nothing here was run on real weights.
- The resident Q2 start through kodo, and its real footprint (the 94.5 GiB
  figure is DwarfStar's QA gate plus the measured KV and buffers, not a kodo
  run). How much other load a 128 GB Mac tolerates before it fails.
- Either download end to end through kodo (97 GB and 191 GB), the SHA-256s
  against the downloaded bytes (DwarfStar publishes none for these files), and
  the kodo-vsix install flow for these entries.
- Whether MTP pays off on Q4_K under SSD streaming, or works there at all: no
  DwarfStar doc or QA item covers GLM MTP with streaming. If it is slower, the
  Q4_K entry's `knob_defaults` should turn `ds4-mtp` off.
- A 64 GB or a 256 GB Mac.
- Tool calls and thinking through kodo's `LlamaPlugin` on this model
  (ds4-server's own tests cover the GLM tool format and effort rendering).
