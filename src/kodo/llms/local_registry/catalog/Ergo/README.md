# Ergo — catalog notes

Added 2026-12-20. Base model `Amazon-FMR/Ergo`, "Amazon Ergo" (Amazon Ergo
Open-Weights License, Amazon Frontier Model Research, repo created
2026-11-23). The shipped file is antirez's ready-made DwarfStar GGUF in
`antirez/ergo-gguf` (repo commit `6d4d3445d2d0a91250a5c898e1a4fbe05584ef16`,
2026-12-02). It is the fifth catalog family that runs on **DwarfStar**
(`"engine": "ds4"`), and the first that runs on a DwarfStar build other than
kodo's main one: only DwarfStar's `ergo` branch loads it, so kodo builds that
branch beside the main build (D33). The engine and the shared decisions are in
[doc/DS4_BACKEND.md](../../../../../../doc/DS4_BACKEND.md) (D23–D32 for this
round, D33 for the per-entry builds, D39–D41 for this family). This file
records the model-specific facts and choices.

## What the maintainer asked for

"add additional models for ds4 backend: antirez/qwen3.8-flash-next-gguf,
antirez/glm-5.3-flash-gguf, antirez/mistral-5-flash-gguf, antirez/ergo-gguf",
then "add each model in its own branch, commit each one separately", then,
while away: "work on your own, use your best judgement, document decisions."
Asked how to run a model only DwarfStar's `ergo` branch supports, the
maintainer chose a **per-entry DwarfStar build**: a catalog entry may need its
own DwarfStar commit, and several builds live side by side under
`~/.kodo/ds4/<commit[:12]>/` (D33). This family is the last of the four.

## Architecture, read off the GGUF header

Read 2026-12-20 by HTTP range from the file at `6d4d3445` (the first
15,122,432 bytes, the whole header up to the data start):

- GGUF v3, 1,149 tensors. `general.architecture = ergo`,
  `general.name = Amazon Ergo`, `general.source.url` = `Amazon-FMR/Ergo` at
  `5700ec7d`. No `general.file_type`, `general.size_label` or licence keys.
- 64 blocks, `embedding_length = 8192`, `context_length = 1048576` (the card:
  "Context window | 1M tokens", "Maximum output | 128K tokens"), vocabulary
  262,144 (BPE, pre-tokenizer `ergo`).
- Attention: 64 query heads and 8 KV heads of 128; a sliding window of 512 in
  three of every four layers and global attention in every fourth
  (`attention.global_period = 4`, 16 global layers).
- MoE: layer 0 is dense (FFN 32,768); layers 1–63 have 256 routed experts, 8
  used per token, width 4,096, with squared ReLU and no gate projection (up
  and down only), plus a shared expert of 8,192. The card: 1.1T total and 55B
  active parameters.
- Tensor types: routed `ffn_up_exps` IQ2_XXS (calibrated) and `ffn_down_exps`
  Q2_K; attention, shared experts, router, the dense FFN and `output.weight`
  BF16, as released; norms and `token_embd` F32. One expert pair (up plus
  down) is 18.75 MiB; the 16,128 routed pairs are 295.31 GiB; everything else
  except the embeddings is 39.50 GiB, which DwarfStar keeps resident.
- **No MTP** (no `nextn` keys or tensors) and **no vision** (the card: "Text
  only").
- `tokenizer.chat_template` is Amazon's `chat_template.jinja`, byte for byte,
  but ds4-server doesn't use it: it renders Ergo's turns (`System<ctrl0>…`,
  `User`, `Assistant`, `CodeExecutor`, reasoning between `<ctrl1>` and
  `<ctrl2>`, tool calls as `<ctrl3>{json}<ctrl4>`) in C and parses tool calls
  back into OpenAI form.

## Why DwarfStar, and why its `ergo` build

DwarfStar's author converted Ergo for DwarfStar ("Run the 342.83 GiB Ergo GGUF
from a local SSD on Metal, CUDA or ROCm") and kodo ships no llama.cpp entry
for it. The file is far larger than any Mac's memory: DwarfStar keeps the
39.5 GiB of non-expert weights resident and reads routed expert pairs from the
file through a cache.

Ergo support exists only on DwarfStar's `ergo` branch (head `c980180a044d`,
2026-12-02), which is 46 commits ahead of and 117 behind `main`. kodo's main
pin (`dd23541a2df7`) has no `ergo` loader; there the file would reach
DeepSeek's validator. Moving the single pin to `ergo` would have cost the
other families DwarfStar's December work (for example V4.1's `low` effort,
commit `a49e6443`, and the V4.1 SSD-prefill commits of 2026-12-15 to 17), so
the maintainer chose per-entry builds (D33): this entry's spec names
`DS4_ERGO_BUILD`, installing it builds that commit beside the main build, and
only this entry launches from it. Every other DwarfStar family stays on the
main build.

## Shipped entry

One file, downloaded ready to run with the ordinary model download at the
pinned revision. Spec: `ANTIREZ_ERGO_IQ2_XXS_Q2_K` in
`kodo.llms.ds4._models`, with `build=DS4_ERGO_BUILD`.

| entry | file | size | SHA-256 | DwarfStar build |
|---|---|---|---|---|
| `antirez-ergo-iq2-xxs-q2-k` | `Ergo-IQ2_XXS-Q2_K.gguf` | 368,112,467,968 B (342.83 GiB) | `5458f08f…4e72` | `ergo` at `c980180a044d720ca3188ed25d21c7306e40553d` (tarball SHA-256 `fd56d16f…4b46`, 18,710,033 B) |

The size and SHA-256 are Hugging Face's LFS values, and the ergo branch's
README quotes both ("The reference GGUF is 368,112,467,968 bytes. Its SHA-256
is `5458f08f…`"); its `download_model.sh` checks only the size. DwarfStar's
README: calibration "reached 16,076 of the 16,128 routed experts", "All 1,023
tensors outside the routed experts match Amazon's checkpoint byte for byte",
and on a held-out 190-token comparison the original MXFP4 checkpoint scored
4.563 perplexity and the GGUF 4.753. `quant_author` is antirez (the repo
owner, kodo's rule); `llm_author` is "Amazon" (the card: "Developer | Amazon
Frontier Model Research (FMR)"; no catalog entry named Amazon before).

## Thinking: `ds4_ergo_reasoning`

Ergo has no effort levels. ds4-server reads the request's top-level
`reasoning_effort` (or `thinking`, `think`, `chat_template_kwargs`) and, for
Ergo, writes no effort text at all (`render_ergo_chat`): it ends the prompt
with `Assistant<ctrl0><ctrl1>` when reasoning is enabled and adds `<ctrl2>`
(an empty reasoning block) when it is not. `low`, `medium`, `high`, `xhigh`,
`max` and `"1"`–`"100"` all render the same prompt; only `none`, `"0"` and
the boolean switches turn it off. Amazon's card: "**Fixed reasoning effort:**
Amazon Ergo always reasons".

So kodo offers two tiers, **`on`** (sent as `high`, ds4-server's own default)
and `off` (sent as `none`), default `on`, with no `max_tokens` (D26, D41).
Amazon's template supports turning thinking off, but the card documents no
quality without it; kodo-vsix's Off description says so. The ergo branch has
no `amazon-ergo` thinking alias, and the `model` kodo sends is the entry name
anyway. Verified on the ergo build with the sparse file (Measured): `none` →
HTTP 200 with plain content, `high` → HTTP 200 with `reasoning_content`, an
unknown value → HTTP 400.

**Default system prompt.** ds4-server injects "You are Ergo, a model built by
Amazon. …" as the system turn when a request has none. kodo always sends a
system message (`_build_oai_messages`, even an empty one), so it never
applies: with an empty system message the ergo build's prompt was 12 tokens,
without one 49 (Measured). Tool definitions go into kodo's system turn.

## MTP

None: the file has no MTP layer, and Ergo's loader refuses `--mtp-model` and
`--dspark` ("ds4: Ergo requires a single Metal, CUDA or ROCm GPU and a valid
Ergo GGUF"). The entry doesn't list `ds4-mtp`, so `mtp_supported` is false and
kodo passes no MTP flag.

## Context

`context_window` is the native 1,048,576. Ergo keeps a plain f32 KV cache: K
and V of 8 heads of 128 for the 16 global layers at every position (128 KiB per
token), plus the 48 sliding-window layers at 2,560 positions (0.94 GiB), all
allocated up front, plus about 1.33 GiB of prefill scratch at DwarfStar's
2,048-token Ergo chunk. That is 18.3 GiB at 128K and 130 GiB at 1M.

The knob is `ds4-context-ergo` (D24, D40): 32K, **64K** (default), 128K and
256K. The automatic expert cache is a fifth of what is left after the
resident weights and the context (below), so it shrinks only from 12.0 GiB
at 32K to 11.2 GiB at 64K, 9.6 GiB at 128K and 6.4 GiB at 256K. The default
is 64K rather than every other family's 128K because DwarfStar measured
Ergo's prompt reading at 57–69 tokens a second on an M5 Max (DwarfStar's
default chunk), so 64K tokens already take about 20 minutes to fill and 128K
over half an hour, while 64K still holds an agent's system prompt, tools and
some files. 512K is not offered: on 128 GB it starts with 9 cached expert
pairs and a 1,024-token chunk, which streams almost every expert for every
token. 1M is not offered: it doesn't start on 128 GB ("Ergo context and expert
cache exceed the GPU budget"). DwarfStar's own examples use `--ctx 8192`. kodo
passes no `--prefill-chunk`; DwarfStar's `--prefill-chunk 8192` would read an
8,000-token prompt at 70 instead of 57 tokens a second at about four times the
scratch memory (not offered, §8 of the engine doc).

## Sampling

Amazon's card has no sampling section; `generation_config.json` sets
temperature 1.0 and top-p 0.99. ds4-server has no sampling flags; with
reasoning on it uses temperature 1, top-k 0, top-p 1 and min-p 0.05 for any
value the request doesn't set, and decodes tool-call syntax greedily. kodo
keeps DwarfStar's defaults (D7, D28): the entry has no sampling knobs and kodo
sends none of its own, so a session runs at ds4-server's values unless its
sampling overrides set some, which reach ds4 per request (temperature, top-p,
min-p, top-k, presence penalty).

## Memory and tips

`min_memory` and `memory` are **128**: DwarfStar ran it on 128 GB machines
only ("Each 128 GB machine ran the full GGUF from its local SSD with automatic
cache sizing"), and nothing is documented or measured for 64 GB (39.5 GiB of
resident weights plus the context would leave a few GiB for experts at most).

**SSD streaming is required** (`ds4-ssd-streaming` on, its default): running
resident needs all 295 GiB of experts plus the resident weights and the
context in the GPU budget, more than 340 GiB, and on 128 GB a start with
streaming off fails ("Ergo context and expert cache exceed the GPU budget;
use --ssd-streaming or reduce --ctx", Measured).

The automatic expert cache is small **on purpose**: when the model is larger
than the Metal budget, DwarfStar caches only a fifth of the free budget in
Metal buffers and leaves the rest to macOS, whose file cache then holds
recently read experts and keeps the resident weights out of the VM
compressor ("On a 128 GiB M5 Max, about 14 GiB of expert pairs sustains
decode", `ds4_ergo_graph.inc`). The `ds4-expert-cache` knob still works: a
fixed size up to what is free is honoured (32 GB → 1,747 pairs at 64K) and a
larger one is lowered to it (80 GB → 3,044 pairs, 55.74 GiB, Measured), at the
cost of that file cache. Whether a larger cache is faster is not known.

**Speed: very slow.** DwarfStar's own measurement on an M5 Max with 128 GB,
the full file from its local SSD with the automatic cache: **about
1.66 tokens a second of generation** (190 teacher-forced tokens), and prompt
reading at 9.13 / 21.68 / 68.78 tokens a second for 128 / 512 / 2,048-token
prompts and 56.95 for 8,000 tokens with the default chunk (70.11 with
`--prefill-chunk 8192`). DGX Spark: 1.60 generation; Strix Halo: 1.02. An
agent turn that writes a few hundred tokens takes minutes, so the entry suits
a patient question more than an agent session; the `mac_tip` says so. It is
shipped because the maintainer asked for it.

`gpu_tip` says plainly there is no PC path (D6): DwarfStar runs Ergo on CUDA
and ROCm too, but kodo builds only the Metal target. Disk: 368 GB. Keep the
file on the internal SSD. DwarfStar's README notes that on macOS 26.5.2 two
early stress runs with uncached reads into Metal buffers ended in watchdog
resets, and that the final build streamed 8.03 TiB through the expert cache
with normal memory pressure.

Licence: the Amazon Ergo Open-Weights License with an Acceptable Use Policy;
a Model-as-a-Service business whose group revenue exceeds US$20 million in
any 12 months needs a separate written agreement with Amazon (internal use
and use inside one's own product are exempt).

## Measured

Measured 2026-12-20 on an Apple M5 Max with 128 GB RAM.

**The ergo build through kodo's own installer.** `install_ds4(~/.kodo,
build=DS4_ERGO_BUILD)` downloaded the tarball (SHA-256 checked), unpacked it to
`~/.kodo/ds4/c980180a044d/`, ran `make ds4-server` and recorded it in about
13 s. The main build (`dd23541a2df7`, recorded before D33 in
`ds4-meta.json`) was left byte-identical and is still found as the main
build; both are listed side by side.

**Memory plans**, with a **sparse stand-in file**: the file truncated to its
full size, its real first 15,122,432 bytes (the whole header) fetched by HTTP
range at `6d4d3445` and written at offset 0, zeros everywhere else.
ds4-server from the ergo build ran with kodo's default argv, `--ctx N
--ssd-streaming --chdir <source>`, loaded the file, printed its plan and
answered `GET /v1/models` (`amazon-ergo`) 4–7 s after launch. The weights are
zeros, so these are **memory plans only, no speed and no quality**. Ergo's
loader prints its own lines instead of the `ds4: memory:` summary the other
families print; the resident weights (39.50 GiB) are computed from the header.
At 512K ds4-server first prints 66.27 GiB of context buffers for a 2,048-token
prefill chunk; the Ergo session then halves the chunk to 1,024 so the buffers
(65.23 GiB) leave room for one expert pair, and the row shows that halved plan.

| context | KV | context buffers (KV + scratch) | prefill chunk | automatic expert cache |
|---|---|---|---|---|
| 8K | 1.94 GiB | 3.27 GiB | 2,048 | 12.56 GiB (686 pairs) |
| 32K | 4.94 | 6.27 | 2,048 | 11.96 (653) |
| **64K (default)** | 8.94 | 10.27 | 2,048 | 11.15 (609) |
| 128K | 16.94 | 18.27 | 2,048 | 9.56 (522) |
| 256K | 32.94 | 34.27 | 2,048 | 6.35 (347) |
| 512K | 64.56 | 65.23 | 1,024 | 0.16 (9) |
| 1M | — | 130.27 | — | does not start: "Ergo context and expert cache exceed the GPU budget; use --ssd-streaming or reduce --ctx" |

At 64K: `--ssd-streaming-cache-experts 32GB` gave 1,747 pairs (31.99 GiB) and
`80GB` was lowered to 3,044 pairs (55.74 GiB), which is all that is free; with
streaming off the start failed with the message above. The numbers fit
DwarfStar's budget rule exactly: about 66.0 GiB left after the resident
weights (a budget of about 105.5 GiB: the 107.5 GiB Metal working set minus
2 GiB), minus the context buffers, divided by 18.75 MiB, then a fifth.

**Requests** on the same sparse file (ergo build, `--ctx 32768`): `reasoning_effort`
`none` and `high` were accepted (HTTP 200; `high` streamed into
`reasoning_content`), an unknown value was HTTP 400. A request with kodo's
empty system message had a 12-token prompt (13 with `none`, which adds
`<ctrl2>`); without a system message it had 49, the injected default system
prompt. The generated tokens are meaningless (zero weights).

## Not verified

- Speed, quality and load time of the real file, through kodo or standalone.
  Nothing here was run on real weights; the speed figures are DwarfStar's.
- The 368 GB download end to end through kodo, and the kodo-vsix install flow
  for this entry (which builds the ergo DwarfStar first).
- Tool calls and thinking through kodo's `LlamaPlugin` on real weights
  (ds4-server's own `test_ergo_chat_protocol` covers Ergo's tool round trip).
- Whether a larger fixed expert cache beats the automatic one, and whether
  `--prefill-chunk 8192` would be worth a knob.
- A 64 GB or 256 GB Mac.
- Whether the ergo build still runs the other DwarfStar families (statically
  likely for DeepSeek V4.1, not run); it doesn't matter to kodo, which runs
  them on the main build.
