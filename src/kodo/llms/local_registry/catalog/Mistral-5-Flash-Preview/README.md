# Mistral-5-Flash-Preview — catalog notes

Added 2026-12-20. Base model `mistralai/NemoChonk-Flash-422B-A24B-Preview`,
titled "Mistral 5 Flash Preview" on its card (Mistral 5 Ecosystem Open-Weight
License, Mistral AI, repo created 2026-12-16). The shipped files are antirez's
ready-made DwarfStar GGUFs in `antirez/mistral-5-flash-gguf` (repo commit
`d02b239a38304650b5715ed3ec2246b874b60889`, 2026-12-18). It is the fourth
catalog family that runs on **DwarfStar** (`"engine": "ds4"`), and the first
whose files carry an image encoder (DwarfStar loads it by itself; kodo sends
no images). The engine and the shared decisions are in
[doc/DS4_BACKEND.md](../../../../../../doc/DS4_BACKEND.md) (D23–D32 for this
round, D36–D38 for this family). This file records the model-specific facts
and choices.

## What the maintainer asked for

"add additional models for ds4 backend: antirez/qwen3.8-flash-next-gguf,
antirez/glm-5.3-flash-gguf, antirez/mistral-5-flash-gguf, antirez/ergo-gguf",
then "add each model in its own branch, commit each one separately", then,
while away: "work on your own, use your best judgement, document decisions."
The maintainer chose one shared `ds4-mtp` knob, on by default, offered only by
entries whose file carries MTP weights. This family is the third of the four
and reuses the groundwork the Qwen3.8 change laid (per-family context knob,
`ds4-mtp`, a thinking-family row; D23–D28).

## Architecture, read off the GGUF headers

Read 2026-12-20 by HTTP range from all three files at `d02b239a` (the first
16 MiB, which hold the whole language header up to its data start at 5,662,848
bytes, 5,662,784 for MXFP4, and 4 MiB at each file's embedded vision GGUF):

- `general.architecture = mistral5`, `general.name = Mistral 5 Flash`,
  `mistral5.variant = flash`, `block_count = 56`, `context_length = 1048576`,
  `embedding_length = 5632`, vocabulary 262,144 (Tekken; the
  `tokenizer.ggml.merges` array is empty). The card: 422.1B total and 24.1B
  active parameters.
- A hybrid: 40 GDP (linear attention) blocks, 12 DSA attention blocks (one KV
  head of 256, an 8-head indexer choosing 2,048 tokens) and 4 dense-FFN
  blocks, in the order `hybrid_layer_pattern` spells out. MoE in 36 layers:
  512 routed experts, 10 used per token, 1 shared, expert width 7,168 over a
  1,536 latent; the experts have no gate matrix (up and down only).
- **MTP**: `mistral5.nextn_predict_layers = 1`, 26 `mtp.*` tensors including a
  routed-expert pair in the file's expert format (3.72 GiB in Q2_K, 3.35 GiB
  in IQ2_XXS-Q2_K, 5.85 GiB in MXFP4).
- **Image encoder**: each file ends with a second, complete GGUF
  (`mistral5-vision`, "Mistral 5 Vision Encoder", 30 blocks, BF16, 3.16 GiB)
  on the next 64 KiB boundary after the last language tensor. DwarfStar
  always loads it ("ds4: Mistral 5 built-in vision encoder loaded (30 layers,
  dim=2048->5632, patch=14, merge=2)" in every startup kodo ran) and maps the
  language model only up to it. `--vision FILE` would replace it; nothing
  turns it off. kodo passes no image and no `--vision`; `/v1/models` reports
  an image input modality, which kodo ignores.
- No `tokenizer.chat_template`: ds4-server renders Mistral's Tekken prompt in
  C (`[SYSTEM_PROMPT]`, `[AVAILABLE_TOOLS]`, `[MODEL_SETTINGS]`, `[INST]`,
  `[TOOL_RESULTS]`, `[THINK]`) and parses `[TOOL_CALLS]name[ARGS]{json}` back
  into OpenAI tool calls.
- No `general.license`, `general.file_type` or `quantized_by` keys. Licence
  and author come from the base repo (the antirez repo's `LICENSE.md` is
  byte-identical to it).

## Why DwarfStar

DwarfStar's author published these files for DwarfStar, in its single-file
vision layout ("Support in other GGUF readers is untested"), and the pinned
DwarfStar (`dd23541a2df7`) supports `mistral5` on Metal, including SSD
streaming and the built-in MTP. Even the smallest file (134 GiB) is larger than
a 128 GB Mac's memory; DwarfStar keeps the 16.76 GiB of dense weights resident
and reads the routed experts from the file through a cache, which is what lets
the model run on one Mac at all. kodo ships no llama.cpp entry for this model.

## Shipped entries

All three DwarfStar files ship, each one file downloaded ready to run with the
ordinary model download at the pinned revision. Specs:
`ANTIREZ_MISTRAL_5_FLASH_Q2_K`, `ANTIREZ_MISTRAL_5_FLASH_IQ2_XXS_Q2_K` and
`ANTIREZ_MISTRAL_5_FLASH_MXFP4` in `kodo.llms.ds4._models`. The sizes and
SHA-256s are Hugging Face's LFS values at `d02b239a`, and equal the ones the
pinned DwarfStar's `download_model.sh` checks (`artifact_identity`); that
script pins no revision itself.

| entry | file | size | SHA-256 | routed experts | DwarfStar's tier |
|---|---|---|---|---|---|
| `antirez-mistral-5-flash-q2-k` | `NemoChonk-Flash-422B-A24B-Preview-Q8_0-Q2_K.gguf` | 158,274,979,200 B | `83381daf…a470` | Q2_K up (calibrated) and Q2_K down (6.89 MiB per expert) | `mistral5-flash-balanced`: "Start here for SSD streaming with 128 GB of RAM" |
| `antirez-mistral-5-flash-iq2-xxs-q2-k` | `NemoChonk-Flash-422B-A24B-Preview-Q8_0-IQ2_XXS-Q2_K.gguf` | 143,609,595,264 B | `82751e3a…e5f6` | calibrated IQ2_XXS up, Q2_K down (6.15 MiB) | `mistral5-flash-smallest`: "Fit more experts in the same RAM … a small further loss in quality" |
| `antirez-mistral-5-flash-mxfp4` | `NemoChonk-Flash-422B-A24B-Preview-Q8_0-MXFP4.gguf` | 243,008,308,608 B | `20147904…b519` | the checkpoint's MXFP4 up and down (11.16 MiB) | `mistral5-flash-best`: "the best Flash quality if you can afford the disk space and extra SSD reads" |

The dense weights are Q8_0 and the norms F32 in all three (16.76 GiB of
non-expert weights). DwarfStar's quality table (mean NLL, lower is better;
Redis / agent code / Mistral continuations / answers only): MXFP4 0.1935 /
0.7310 / 0.3246 / 0.0578, Q2_K 0.3179 / 0.7517 / 0.3691 / 0.0614, calibrated
IQ2_XXS-Q2_K 0.3480 / 0.7561 / 0.3751 / 0.0692. `quant_author` is antirez
(the repo owner, kodo's rule); `llm_author` is "Mistral AI" (no catalog entry
named Mistral before; the licence's attribution notice reads "2026 - Mistral").
The family slug is the card's title, not the repo's codename `NemoChonk`
(D36). Not shipped: the sibling Mistral 5 Nano repo, which was not requested.

## Thinking: `ds4_mistral5_reasoning_effort`

ds4-server reads the request's top-level `reasoning_effort` and writes
Mistral's settings block itself (`ds4_mistral5_settings`), once, after the
system prompt and tools:

| ds4 value | rendered |
|---|---|
| `low` (also `minimal`) | `[MODEL_SETTINGS]{"reasoning_effort": "low"}[/MODEL_SETTINGS]`, prompt ends `[THINK]` |
| `medium`, `high`, `xhigh` | `{"reasoning_effort": "high"}`, prompt ends `[THINK]` |
| `max` | `{"reasoning_effort": "max"}`, prompt ends `[THINK]`, at any context |
| `none` | no settings block and no `[THINK]` |

kodo's tiers are `off` (sent as `none`), `low`, `high` and `max`, with no
`max_tokens` (D26); `medium` would be `high` under another name. The default
is `high`, the card's ("Reasoning effort | Low / High / Max (default: High)")
and ds4-server's. Unlike GLM, `max` needs no particular context:
`ds4_think_mode_for_context` exempts Mistral 5, so the context knob offers no
384K step. `off` only omits the request: DwarfStar's docs say "the model can
still decide to reason", and ds4-server then still splits a leading
`[THINK]…[/THINK]` into reasoning; kodo-vsix's Off description says so. The
tiers are the same four as DeepSeek V4.1's, but the family is its own row so
kodo-vsix can describe Mistral's levels instead of DeepSeek's 50/75/100
(D38). kodo never sends a number (`"0"` is off, `"1"`–`"100"`
render as High), and ds4-server's model aliases (`mistral-5-flash-chat`,
`-reasoner`…) don't apply: the `model` kodo sends is its own entry name, which
starts with `antirez-`.

## MTP: `ds4-mtp`, on by default

Every file carries the MTP layer, so every entry lists `ds4-mtp` and sets
`"mtp_supported": true`. On, it passes `--mtp --mtp-exact-sampling` (D25). For
Mistral 5 `--mtp` alone matters: DwarfStar's Mistral draft cycle always
proposes one token, samples the target token from the verify pass with the
request's sampler and accepts the draft only when they match, so it keeps the
model's distribution without `--mtp-exact-sampling`; the flag only adds a
resample at greedy tool-syntax boundaries, which is harmless. `--mtp-draft`
and `--mtp-margin` have no effect on Mistral 5, and DwarfStar refuses an
external `--mtp-model` and `--dspark` for it. The startup plan was identical
with and without `--mtp` (Measured). Under SSD streaming (every entry's
default) DwarfStar skips its fused MTP decode graph and routes the MTP layer's
experts through the streaming cache, and DwarfStar measured MTP gains only on
Mistral 5 Nano run resident; its own Flash examples leave `--mtp` out. Whether
MTP pays off on Flash with streaming is therefore unknown (Not verified); the
maintainer's default (on) stands, and an entry's `knob_defaults` can turn it
off if it proves slower.

## Context

`context_window` is the native 1,048,576 (GGUF, `params.json` and the card).
The knob is `ds4-context-mistral5` (D24, D37): 32K, 64K, **128K** (default),
256K, 512K and Native (1M). Mistral 5 keeps a plain f32 cache: K and V for the
12 attention blocks plus the MTP layer, and the DSA indexer keys, 33,280 bytes
per token, about 3.1 GiB per 100K tokens, all allocated up front (measured:
1.08 GiB at 32K, 4.12 at 128K, 32.56 at 1M). That is about five times
DeepSeek V4.1's compressed cache (0.79 GiB at 128K), and DwarfStar's automatic streaming budget
keeps the plan near 93.7 GiB on 128 GB, so every GiB of KV comes out of the
expert cache (see Measured). 128K stays the default, as for every other
DwarfStar family: it costs 3 GiB of expert cache against 32K (446 of 9,860
cached Q2_K experts), and an agent session that reads files needs the room.
512K is offered as the step between 256K and the native 1M, which halves the
expert cache on 128 GB. DwarfStar's own examples start Flash at `--ctx 8192`;
kodo offers nothing below 32K (D24). DwarfStar prefills Mistral 5 in
4,096-token chunks under streaming (2,048 resident); kodo passes no
`--prefill-chunk`, so DwarfStar's smaller-batch retry stays on.

## Sampling

The card recommends temperature 1.0, top-p 1.0 and **min-p 0.005**.
ds4-server gives Mistral 5 Flash temperature 1, top-p 1 and **min-p 0.05**
instead, on purpose: "We found that this cuts down on stray words in other
languages, especially in long replies. You can try Mistral's recommended
setting with `--min-p 0.005`" (docs/MODELS.md; `--min-p` is a CLI flag,
ds4-server has none, and its Flash default applies only when a request sends
no `min_p`). kodo keeps DwarfStar's choice: the entries have no sampling knobs
(D7, D28) and kodo sends no `min_p` of its own, so a session runs at min-p
0.05 unless its sampling overrides set one, which reach ds4 per request
(temperature, top-p, min-p, top-k, presence penalty).

## Memory and tips

`min_memory` is **128** for all three: DwarfStar documents only 128 GB for
Flash ("Even the smallest Flash needs --ssd-streaming on a 128 GB machine"),
and nothing is published or measured for 64 GB (16.76 GiB of dense weights
plus the context and buffers leave little for experts there). `memory` is
**128** for Q2_K (DwarfStar's starting point on 128 GB) and IQ2_XXS-Q2_K, and
**256** for MXFP4, which caches only 29% of its experts on 128 GB (D36).

**Every entry streams** (`ds4-ssd-streaming` on, its default): no file fits
in a 128 GB Mac's memory, and resident would need more than the file size
(147.41, 133.75 and 226.32 GiB) plus KV, which even 256 GB holds only for the
two Q2 packs (not measured). On 128 GB at the default 128K DwarfStar plans
93.77 GiB for each: 16.76 GiB of dense weights, 4.12 GiB of KV, 2.65 GiB of
buffers, a prefill expert reserve (6.89 GiB for Q2_K), and the rest as
expert cache, which holds about half of the 18,944 routed experts
(the MTP layer's included) for Q2_K, 56% for IQ2_XXS-Q2_K and 29% for MXFP4.
DwarfStar's measured run: IQ2_XXS-Q2_K on an M5 Max with 10,240 cached experts
at 8K context, MTP off, each run from an empty expert cache: 2,048-token
prefill 169 → 234 t/s and decode 17.8 → 18.4 t/s between DwarfStar commits
`709b8344` and `51bef0dc` (docs/MISTRAL5.md). No Mac numbers exist for Q2_K or MXFP4.

`gpu_tip` says plainly there is no PC path (D6). Disk: 158 GB (Q2_K), 144 GB
(IQ2_XXS-Q2_K) and 243 GB (MXFP4). Keep the file on the internal SSD.

Licence: the Mistral 5 Ecosystem Open-Weight License, a modified MIT licence;
a separate commercial licence from Mistral is required for a
Model-as-a-Service business or above US$1 billion of annual revenue
(temporary internal evaluation is exempt).

## Measured

Measured 2026-12-20 on an Apple M5 Max with 128 GB RAM, DwarfStar
`dd23541a2df7` (kodo's pin), with **sparse stand-in files**: each file
truncated to its full size, its real first 16 MiB (the whole language header)
and the first 4 MiB of its vision GGUF (that header) written at their offsets,
fetched by HTTP range at `d02b239a`, zeros everywhere else. ds4-server ran with
kodo's default argv, `--ctx N --ssd-streaming --mtp --mtp-exact-sampling
--chdir <source>`, loaded the file (including the vision encoder), printed its
startup memory plan and answered `GET /v1/models` within 1 s. The weights are
zeros, so these are **memory plans only, no speed and no quality**.

| file | context | KV (raw + indexer) | buffers | resident | expert cache | prefill reserve | planned |
|---|---|---|---|---|---|---|---|
| Q2_K | 32K | 1.08 GiB (0.81 + 0.26) | 2.65 | 16.76 | 66.35 (9,860 experts) | 6.89 | 93.73 GiB |
| Q2_K | 64K | 2.09 (1.62 + 0.47) | 2.65 | 16.76 | 65.35 (9,711) | 6.89 | 93.74 |
| Q2_K | **128K (default)** | 4.12 (3.25 + 0.87) | 2.65 | 16.76 | 63.35 (9,414) | 6.89 | 93.77 |
| Q2_K | 256K | 8.19 (6.50 + 1.69) | 2.65 | 16.76 | 59.34 (8,819) | 6.89 | 93.83 |
| Q2_K | 512K | 16.31 (13.00 + 3.31) | 2.65 | 16.76 | 51.34 (7,630) | 6.89 | 93.95 |
| Q2_K | 1M | 32.56 (26.00 + 6.56) | 2.65 | 16.76 | 34.35 (5,104) | 6.89 | 93.21 |
| IQ2_XXS-Q2_K | 32K | 1.08 | 2.65 | 16.76 | 67.09 (11,166) | 6.15 | 93.73 |
| IQ2_XXS-Q2_K | **128K** | 4.12 | 2.65 | 16.76 | 64.08 (10,666) | 6.15 | 93.77 |
| IQ2_XXS-Q2_K | 1M | 32.56 | 2.65 | 16.76 | 35.09 (5,840) | 6.15 | 93.21 |
| MXFP4 | 32K | 1.08 | 2.65 | 16.76 | 62.08 (5,698) | 11.16 | 93.72 |
| MXFP4 | **128K** | 4.12 | 2.65 | 16.76 | 59.08 (5,423) | 11.16 | 93.77 |
| MXFP4 | 1M | 32.56 | 2.65 | 16.76 | 30.08 (2,761) | 11.16 | 93.21 |

DwarfStar's automatic budget for Mistral 5 takes a share of the 107.52 GiB
Metal working set for the resident weights plus cached experts that falls as
the context grows (84% at 32K, 81% at 128K, 77% at 256K, 70% at 512K, 54% at
1M), so the plan stays at 93.2–94.0 GiB and the KV is paid for in expert
cache, GiB for GiB. The vision encoder (3.16 GiB) is mapped but is not part of
the plan. The Q2_K 128K plan was identical without `--mtp`. A fully resident
start was not tried: no file fits on 128 GB.

## Not verified

- Speed, quality and load time of any real file, through kodo or standalone.
  Nothing here was run on real weights.
- Any download end to end through kodo (158, 144 and 243 GB), and the
  kodo-vsix install flow for these entries.
- Whether MTP pays off, or slows decoding, on Flash under SSD streaming
  (DwarfStar has no such measurement; its fused MTP graph is off under
  streaming). If it is slower, the entries' `knob_defaults` should turn
  `ds4-mtp` off.
- How the 1M context performs with half the expert cache, and what the
  vision encoder's mapping costs at runtime (it is not in the plan).
- A 64 GB or a 256 GB Mac.
- Tool calls and thinking through kodo's `LlamaPlugin` on this model
  (ds4-server's own tests cover the Tekken tool round trip and the settings
  block).
