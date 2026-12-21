# Qwen38-Flash-Next-DwarfStar — catalog notes

Added 2026-12-20. Base model `Qwen/Qwen3.8-Flash-Next` (Qwen Community
License 1.0, Alibaba Cloud, repo created 2026-08-24). The shipped files are
antirez's ready-made DwarfStar GGUFs in `antirez/qwen3.8-flash-next-gguf`
(repo commit `d600fe1a43d2e1cdcadb85144ce3142f66f9eefe`, 2026-09-14). It is
the second catalog family that runs on **DwarfStar** (`"engine": "ds4"`), and
the first DwarfStar family of a model kodo also ships on llama.cpp: the
`Qwen38-Flash-Next` family (unsloth's quants) is the same base model. The
engine and the shared decisions are in
[doc/DS4_BACKEND.md](../../../../../../doc/DS4_BACKEND.md) (D23–D32 for this
round). This file records the model-specific facts and choices.

## What the maintainer asked for

"add additional models for ds4 backend: antirez/qwen3.8-flash-next-gguf,
antirez/glm-5.3-flash-gguf, antirez/mistral-5-flash-gguf, antirez/ergo-gguf",
then "add each model in its own branch, commit each one separately", then,
while away: "work on your own, use your best judgement, document decisions."
The maintainer chose one shared `ds4-mtp` knob, on by default, offered only by
entries whose file carries MTP weights. This family is the first of the four,
so its change also carries the groundwork the others reuse (DS4_BACKEND.md
D23–D28).

## Why a family of its own

The DwarfStar files can't join `catalog/Qwen38-Flash-Next/`:

- That directory has an `mtp_sidecars.json` (unsloth's standalone MTP heads),
  which attaches llama.cpp's head picker to every entry of the family. A ds4
  entry can't list a llama.cpp knob, so the catalog would fail at import.
- The directory name decides the thinking family. `Qwen38-Flash-Next` is
  `qwen4exp_reasoning_effort`, which sends `chat_template_kwargs` and an 8192
  `max_tokens` cap and has no `off` tier.

So the slug is `Qwen38-Flash-Next-DwarfStar` (D23). Its `_eras.py` date is
the base model's, 2026-08-24, the same as `Qwen38-Flash-Next`. It is modern,
superseded by nothing.

## Architecture, read off the GGUF headers

Read 2026-12-20 by HTTP range from both files at `d600fe1a` (the whole header,
11.0 MB, up to the data start):

- `general.architecture = qwen4exp`, `block_count = 49` (48 trunk layers plus
  one MTP layer), `context_length = 262144`, `embedding_length = 2560`,
  vocabulary 248,320. The card: "125B with 6B activated, plus 51B n-gram
  embedding and 4B MTP".
- MoE: 512 routed experts, 10 used per token, 1 shared, expert width 640.
  Hybrid attention: a gated-delta (SSM) mixer in most layers and full
  attention on every 4th (`full_attention_interval = 4`), with a sparse
  indexer (top-k 2048) and KV compression 4 on those layers; 4-way
  hyper-connections. 13 layers (the MTP one included) carry a KV cache.
- **MTP**: `qwen4exp.nextn_predict_layers = 1`; `blk.48` has the
  `nextn.{eh_proj,enorm,hnorm,hc_head_*}` tensors and its own experts
  (1.40 GiB in both files).
- **N-grams**: Qwen's per-layer token n-gram table
  (`per_layer_token_embd`, 320,001,536 rows of 160 BF16 values, 95.37 GiB) is
  the last tensor of both files, page-aligned, copied byte for byte from Qwen's
  checkpoint at `de4b8e4d` (`ds4.qwen4.ngram.source_revision`). DwarfStar
  reads its rows from disk and never maps or loads the table.
- No vision tensors. DwarfStar's `--vision` encoder for this model is a
  separate file in `ggml-org/Qwen3.8-Flash-Next-GGUF`; kodo doesn't wire it.
- The GGUF carries a chat template (reads `enable_thinking`,
  `reasoning_effort`), but ds4-server doesn't use it: it renders Qwen3.8
  prompts in C, including the native `<tool_call><function=…>` tool format.

## Why DwarfStar

The llama.cpp family `Qwen38-Flash-Next` already runs this model (unsloth's
quants, 111 GB at UD-Q4_K_XL). What DwarfStar adds is SSD streaming: the
dense weights (6.3 GiB) stay resident and the routed experts are read from
the file through a cache, so both packs start on a 64 GB Mac (estimated,
see Memory) and cache every expert on a 128 GB one (see Measured). Both families stay in the
catalog; they are different files and different engines.

## Shipped entries

Both of antirez's files ship, each one file downloaded ready to run with the
ordinary model download at the pinned revision. Specs:
`ANTIREZ_QWEN38_FLASH_NEXT_Q2` and `ANTIREZ_QWEN38_FLASH_NEXT_Q4` in
`kodo.llms.ds4._models`. The sizes and SHA-256s are Hugging Face's LFS
values and the ones the pinned DwarfStar's `download_model.sh` checks
(targets `qwen38-q2`, `qwen38-q4k`).

| entry | file | size | SHA-256 | routed experts |
|---|---|---|---|---|
| `antirez-qwen38-flash-next-q2` | `Qwen3.8-Flash-Next-Q2.gguf` | 147,207,127,040 B | `b1b93fa6…cac9` | IQ2_XXS gate/up, Q2_K down (rows padded 640→768), imatrix-calibrated; MTP layer Q4_K/MXFP4 |
| `antirez-qwen38-flash-next-q4` | `Qwen3.8-Flash-Next-Q4.gguf` | 177,280,286,720 B | `68094446…5a8a` | Q4_K gate/up, MXFP4 down, all 49 layers |

Both have Q8_0 dense matrices, F16 mixers, a BF16 `token_embd` and the BF16
n-gram table. `quant_author` is antirez (the repo owner, kodo's rule). antirez's
card credits the main and MTP quantization to Ivan Fioravanti
(`ivanfioravanti/Qwen3.8-Flash-Next-DS4-IQ2` and `-DS4-Q4`) and the native
n-gram packaging to DwarfStar; the entries' `mac_tip` says so. That the tensors
are byte-identical to Ivan Fioravanti's repos is the card's claim, not checked
here.

## Thinking: `ds4_qwen38_reasoning_effort`

ds4-server reads the request's top-level `reasoning_effort` and renders
Qwen3.8's effort line itself (`ds4_qwen4_reasoning_effort_text`):

| ds4 value | rendered |
|---|---|
| `low` (also `minimal`) | "Reasoning effort is set to low. Keep your thinking brief…" |
| `medium` | no effort line (the model's medium) |
| `high`, `xhigh`, `max` | "Reasoning effort is set to xhigh. Please think carefully…" |
| `none` | thinking off: the prompt ends with an empty `<think>` block |

kodo's tiers are therefore `off` (sent as `none`), `low`, `medium` and
`xhigh` (the model's default, shown as High in kodo-vsix), with no
`max_tokens` (D26). `high` and `max` would only repeat `xhigh`. The context
threshold ds4 applies to `max` (393,216 tokens) changes nothing here, since
both render `xhigh`. Rejected: the llama.cpp family `qwen4exp_reasoning_effort`
(no `off`, 8192-token cap), `qwen4_reasoning_effort` (its `off` is sent as a
value ds4 answers with HTTP 400) and DeepSeek's `ds4_reasoning_effort` (no
`medium`; `high` and `max` identical here).

## MTP: `ds4-mtp`, on by default

Both files carry the MTP layer, so both entries list `ds4-mtp` and set
`"mtp_supported": true`. On, it passes `--mtp --mtp-exact-sampling`: exact
sampling keeps the target distribution at non-zero temperature, which
DwarfStar recommends for this model (its default "opportunistic" acceptance
takes a draft whenever it matches the greedy token). DwarfStar forces exact
sampling only for Qwen4-35B, not for this model, hence the explicit flag
(D25). Default on is the maintainer's choice. DwarfStar measured MTP gains on
ROCm (Q2 21.5–21.8 → 23.9–24.9 tok/s, Q4 20.2–20.4 → 22.4–23.1) and warns that speculative decoding
"can lose time when too few proposals are accepted, especially when loading
the predictor's experts from SSD". In Q2 the MTP layer's experts are a
different size from the trunk's, so under SSD streaming they are staged again
on each call instead of cached (the measured plan below caches the 24,576
trunk experts, not the MTP layer's 512); in Q4 they are cached with the rest.

## Context

`context_window` is the native 262144. The knob is `ds4-context-qwen38`
(D24, D44): 32K, 64K, **128K** (default), Native (256K), and 512K and 1M
(YaRN-extended). The last two also set DwarfStar's `DS4_QWEN4_YARN_FACTOR`
environment variable to 2 and 4, the model card's recipe; DwarfStar has no
flag for it. That YaRN applies to the whole session and costs some quality
even on short prompts, so the default stays below the native length.
DwarfStar reserves the context up front, and at its default 8192-token
prefill chunk the buffers dominate: the graph reserve is 9.22 GiB at 32K,
13.85 GiB at 128K, 20.01 GiB at 256K, 32.35 GiB at 512K and 57.01 GiB at 1M
(measured plans below). On 128 GB every option up to 512K leaves every expert
cached, and so does Q2 at 1M; Q4 at 1M caches 62% of its experts. The
default is the long-session 128K, as for DeepSeek. kodo has no prefill-chunk
knob; DwarfStar's own 64 GB starting point is `--ctx 8192 --prefill-chunk
1024`, which kodo can't express (see Not verified).

## Sampling

The base card recommends temperature 1.0, top-p 0.95, top-k 20, min-p 0 and
presence penalty 0 for thinking (0.7, 0.80, 20, 0 and 1.5 without). ds4-server
applies the card's values only to Qwen4-35B; for this model its defaults are
temperature 1, top-p 1, top-k 0 (off) and min-p 0.05, and it has no sampling
flags. The entries have no sampling knobs (D7, D28). A session's sampling
overrides reach ds4 per request (it honours temperature, top-p, min-p, top-k
and presence penalty; not repetition penalty).

## Memory and tips

`min_memory` is **64** for both; `memory` is **64** for Q2 and **128** for Q4
(D31). DwarfStar documents Q2 as "the starting option for 64 GB Macs" and Q4
as fitting 128 GB Macs, both resident; it also ran both with SSD streaming on
a 32 GiB M1 Max, but at `--ctx 4096 --prefill-chunk 128` and `--ctx 32768
--prefill-chunk 1024`, flags kodo doesn't set. With kodo's flags the 32K
graph reserve alone is 9.22 GiB, which leaves almost no expert cache on 32 GB,
so the floor is 64.

`ds4-ssd-streaming` stays at its default, **on**, for both. On 128 GB the
measured plan caches every expert (Q2 34.10 GiB, Q4 63.40 GiB), so after
warm-up streaming serves from memory like a resident run, and the same
default also runs on 64 GB. Off (fully resident) needs the 41.7 GiB (Q2) or
69.7 GiB (Q4) of weights before the n-gram table plus the graph reserve, so it
fits 128 GB but not 64 GB at 128K. Per expert, Q2 is 1.42 MiB and Q4 2.59 MiB.

Estimated for a 64 GB Mac (not measured; DwarfStar's automatic budget reads
physical memory, so `--simulate-used-memory 64` didn't change the plan): if
Metal's working set there is about 48 GiB, the Qwen budget (the smaller of 7/8
of RAM and the working set, minus 2 GiB) leaves about 24 GiB of cache at 128K
after the static weights, buffers and staging: roughly 72% of Q2's experts
and 36% of Q4's.

`gpu_tip` says plainly there is no PC path (D6). Disk: 147 GB (Q2) and 177 GB
(Q4). Keep the file on the internal SSD.

Licence: the Qwen Community License requires a separate license from Qwen for
commercial use by a business that offers a model as a service or an "AI Work
Assistant" (a coding or office-productivity product); kodo's unsloth entries
carry the same licence.

## Measured

Measured 2026-12-20 on an Apple M5 Max with 128 GB RAM, DwarfStar
`dd23541a2df7` (kodo's pin), with **sparse stand-in files**: each file
truncated to its full size with its real header (fetched by HTTP range at
`d600fe1a`) and zeros after it. ds4-server ran with kodo's default argv for
these entries (`--ctx N --ssd-streaming --mtp --mtp-exact-sampling --chdir
<source>`), loaded each file, printed its startup memory plan, and answered
`GET /v1/models` within 1 s. The weights are zeros, so these are **memory
plans only, no speed and no quality**.

| file | context | KV | buffers | resident | expert cache | staging | planned |
|---|---|---|---|---|---|---|---|
| Q2 | 32K | 1.04 GiB | 8.18 | 6.32 | 34.10 (24,576 experts) | 1.42 | 51.07 GiB |
| Q2 | 64K | 2.08 | 8.68 | 6.32 | 34.10 | 1.42 | 52.61 |
| Q2 | **128K (default)** | 4.17 | 9.68 | 6.32 | 34.10 | 1.42 | 55.69 |
| Q2 | 256K | 8.33 | 11.68 | 6.32 | 34.10 | 1.42 | 61.86 |
| Q4 | 32K | 1.04 | 8.18 | 6.32 | 63.40 (25,088 experts) | 2.59 | 81.54 |
| Q4 | 64K | 2.08 | 8.68 | 6.32 | 63.40 | 2.59 | 83.08 |
| Q4 | **128K (default)** | 4.17 | 9.68 | 6.32 | 63.40 | 2.59 | 86.16 |
| Q4 | 256K | 8.33 | 11.68 | 6.32 | 63.40 | 2.59 | 92.33 |
| Q2 | 512K (YaRN ×2) | 16.66 | 15.68 | 6.32 | 34.10 | 1.42 | 74.19 |
| Q2 | 1M (YaRN ×4) | 33.33 | 23.68 | 6.32 | 34.10 | 1.42 | 98.86 |
| Q4 | 512K (YaRN ×2) | 16.66 | 15.68 | 6.32 | 63.40 | 2.59 | 104.66 |
| Q4 | 1M (YaRN ×4) | 33.33 | 23.68 | 6.32 | 39.60 (15,668 of 25,088 experts) | 2.59 | 105.52 |

The 512K and 1M rows were measured 2026-12-21 with `DS4_QWEN4_YARN_FACTOR`
set to 2 and 4, as kodo launches them; DwarfStar printed its YaRN line
("factor 4 over 262144 native tokens (pairs 14..22 blended, mscale
1.1386)").

KV is raw 3.25 + compressed 0.91 GiB at 128K. The expert cache is every
expert in all four contexts: 48 × 512 = 24,576 for Q2 (the MTP layer's
differently sized experts are staged, not cached), 49 × 512 = 25,088 for Q4.
The same plans came out without `--mtp` (identical numbers): the graph
estimator reserves the MTP state whenever the model has a predictor. The
128K figures match the research estimate from DwarfStar's
`qwen4_graph_memory_estimate` (13.85 GiB graph reserve).

## Not verified

- Speed, quality and load time of either real file, through kodo or
  standalone. Nothing here was run on real weights.
- Either download end to end through kodo (147 GB and 177 GB), and the
  kodo-vsix install flow for these entries.
- A real 64 GB Mac: the 64 GB figures above are estimates.
- Whether MTP is a net gain under SSD streaming on Apple Silicon, for Q2
  especially (MTP experts restaged per call). If it turns out slower, the
  knob's default should become off for the affected entry (`knob_defaults`).
- Tool calls and thinking through kodo's `LlamaPlugin` on this model
  (ds4-server's own tests cover the Qwen tool format and effort rendering).
- Whether the tensors are byte-identical to Ivan Fioravanti's repos (the
  card's claim).
- A prefill-chunk knob, which DwarfStar's guide uses on 64 GB and smaller
  Macs, doesn't exist in kodo.
- 512K and 1M on real weights: recall past 256K with YaRN, and how long such
  a prefill takes.
