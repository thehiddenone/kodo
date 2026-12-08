# Qwen4-35B-A3B — catalog notes

Added 2026-12-07 from `unsloth/Qwen4-35B-A3B-GGUF` (base model
`Qwen/Qwen4-35B-A3B`, Apache 2.0, released 2026-12-03). The first open model
of the Qwen4 series, and the second `qwen4exp` family in the catalog after
`Qwen38-Flash-Next`.

## Architecture, read off the GGUF headers

Every fact below was read from the headers of **all ten shipped quants** (and
the 13 unshipped ones) by HTTP range fetch, not from the card. All 23 agree.

- `general.architecture = qwen4exp`, `block_count = 41` (40 trunk layers +
  1 MTP layer), `context_length = 1048576`.
- 35B total / ~3B active: 256 experts, 8 routed + 1 shared per token
  (`expert_count = 256`, `expert_used_count = 8`), so every `gpu_tip` uses
  expert-offload wording.
- On top of that sits a **~20B-parameter n-gram embedding table** (16 hashed
  heads of ~10M rows, `qwen4exp.ple.*`), which is why a "35B" model's BF16 is
  113 GB and even UD-IQ1_M is 22.3 GB. unsloth's own app can page this table
  from SSD; kodo counts it in full in the memory totals.
- Hybrid stack, `10 × (3 × Gated DeltaNet → 1 × Qwen Sparse Attention)`
  (`attention.recurrent_layers`, `full_attention_interval = 4`). Only the 10
  QSA layers and the MTP layer keep a KV cache: 2 KV heads × (256 + 256) dims,
  plus the QSA indexer's raw and pooled 128-dim keys (llama.cpp's
  `llama_memory_hybrid_idx`, `indexer_kpool_row = 2`). That is about 15 KB per
  token at q8_0, so **~15.7 GB at 1M** (~29.5 GB at f16), ~3.9 GB at 256K.
  The 30 DeltaNet layers hold a constant-size recurrent state.
- Header keys match Qwen38-Flash-Next's set plus `attention.recurrent_layers`
  and `nextn_predict_layers`.

`mmproj-{BF16,F16,F32}.gguf` are **not** wired up: the base model is
multimodal (`image-text-to-text`), but `LocalLLMEntry` has no projector field
(doc/ADDING_A_LOCAL_LLM.md §8). These entries are text-only.

## Chat template

All 23 quants embed one identical template (11373 chars). It is byte-identical
to `models/templates/Qwen4-35B-A3B.jinja` in llama.cpp (added by #33626 as
the parser test fixture). It is **not** byte-identical to the base repo's
current `tokenizer-compat/chat_template.jinja`: Qwen updated that file on
2026-12-03 16:54 UTC, after unsloth's quants were cut. The diff moves the
prefilled `<think>` / `</think>` outside the `{% generation %}` mask and adds an
`effort == 'off'` branch for past assistant turns. Both versions render the
**same text** for every conversation (the mask only matters for training), so
the embedded template is fine for inference.

Tool calls use the Qwen3-Coder XML form (`<tool_call><function=…><parameter=…>`),
and thinking uses `<think>…</think>` with no newlines around the reasoning
("compact think").

## llama.cpp pin: b13044

Checked against llama.cpp `master` at `aa16847d7` (b13057), 2026-12-08:

1. **Architecture.** `qwen4exp` itself dates from b10660 (Qwen38-Flash-Next).
   The 40-layer / Qwen4 variant, the `qwen4` pre-tokenizer and the
   compact-think chat parsing landed together in **#33626** (`model: qwen4`,
   first release **b12969**).
2. **Chat parser.** The template is routed to the `qwen3-coder` PEG parser,
   which #33626 taught compact think (`thinking_end_tags = {"</think>",
   "<tool_call>"}`) and the `<|im_start|>tool` role. Fixes since b12969 to
   `common/chat.cpp`, `common/parsers/qwen3-coder.cpp` and the peg parser:
   - #33701 (b12999) applies a named `tool_choice`. kodo doesn't send one.
   - **#33772 (b13044)**: a string parameter whose value is empty (the model
     writes `<parameter=x>\n</parameter>`) swallowed the *next* parameter.
     kodo's `edit_file` with `new_string: ""` is exactly that, so this one
     sets the pin.
3. **MTP.** #33778 (b13005) fixed the MTP hidden-state norm (draft acceptance
   only, the target output is unchanged), and #33702 (b13004) is a
   performance fix. Both are below the pin.
4. **Open upstream issues** (searched `"Qwen4-35B-A3B"`, `qwen4exp`,
   `Qwen4`):
   - **#33673**: CUDA (and HIP) illegal memory access with `draft-mtp` at
     draft depth ≥ 2, mid-generation after ~1000 tokens. kodo's MTP options
     pass only `--spec-type draft-mtp`, so llama.cpp's default depth of 3
     applies. MTP stays off by default. If it crashes, turn it off. No Metal
     reports in the thread as of 2026-12-07.
   - **#33743** (fix PR #33760 open): `reasoning_effort: "off"` in
     `chat_template_kwargs` returns HTTP 500, because llama-server always
     passes `enable_thinking=true` and the template rejects the combination.
     kodo sends `enable_thinking: false` alongside `off`, which works before
     and after the fix (see Thinking below).
   - #33789: a silent crash on Windows with long Chinese prompts. The
     reporter says English prompts work. Noted, not pinned.
   - #33969, #33943: vision regressions. They don't apply to these text-only
     entries.
   - #33816 (open PR): `--fit` doesn't yet count the MTP hidden-state device
     buffer, so a launch that `--fit` sizes tightly can OOM with MTP on.

## Context: native 1M, by default

`--ctx-size 0` launches at the GGUF's full 1M.
`test_no_shipped_entry_launches_above_256k_by_default` normally forbids a
default above 256K. **Maintainer decision (2026-12-07): launch at the native
1M by default**, because the KV cache here is ~15.7 GB at 1M (q8_0), roughly
what K2-Horizon-32B pays at 128K. The private `context-qwen4` knob
(`_knobs_qwen4.py`) offers Native 1M (default) / 512K / 256K. Each is an
explicit `--ctx-size` within the trained length, so no YaRN is involved. The
existing `context-qwen4exp` knob would be wrong here: it YaRN-extends
Flash-Next's 262144 native. The ceiling test lists `context-qwen4` in
`_KNOBS_ALLOWED_ABOVE_CEILING`, with this reason.

So **`min_memory`/`memory` and both tips are quoted at 1M**, not at the
catalog's usual 128K: total ≈ file + 15.7 GB KV (29.5 GB for BF16's f16
default) + ~3 GB compute. Each tip also gives the 256K total, which is
~12 GB lower and is what lets the small rungs fit a 32-36 GB machine.

## MTP: built-in layers + all five heads

Every quant carries one built-in MTP layer (`nextn_predict_layers = 1`),
which unsloth re-grafted with Qwen's updated MTP weights on 2026-12-07 (the
base repo's "Update MTP weights (1207)"). A file downloaded before that date
has the old layer. unsloth's `MTP/graft_mtp.py` patches it in place. So every
entry is `mtp_supported: true` and lists `spec-decoding-mtp`.

The repo's `MTP/` folder also has five standalone heads. Each was checked with
`gguf_header.py --tensors`: `qwen4exp`, `nextn_predict_layers = 1`, has
`token_embd.weight` and `output.weight`, and has no
`nextn_shared_target_tensors`, so all are self-contained (there are no
`shared-*` heads in this repo). **Maintainer decision (2026-12-07): ship all
five** (`bf16` 3.76, `q8_0` 2.01, `q6_k` 1.80, `q5_k` 1.69, `q4_k` 1.58 GB):
10.8 GB that downloads with each user's first quant of the family. The served
picker is `off`, `builtin`, `bf16`, `q8_0`, `q6_k`, `q5_k`, `q4_k`. Each head
carries `llamacpp_version` 13005 (#33778), below the entries' 13044 pin, so in
practice the entry pin governs.

unsloth's measurements (one B200, UD-Q4_K_XL, greedy, 3 draft tokens; no
MTP: 146.6 t/s): updated built-in 1.51x, updated Q8_0 head 1.63x, mean
accepted length 3.07 for both, and the same across quant sizes. Mind #33673
above, which hits exactly the depth-3 default.

## Thinking: new family `qwen4_reasoning_effort`

The template takes `reasoning_effort` in `{xhigh, high, low, off}` (default
`high`) and raises on anything else, including Qwen38-Flash-Next's `medium`.
GPT-OSS's and Muse Glimmer's ladders also include `medium`. So this is a new
family, `QWEN4_REASONING_EFFORT_FAMILY`. **Maintainer decision (2026-12-07):
offer all four tiers, `off`/`low`/`high`/`xhigh`, default `high`.** Tiers go
as `chat_template_kwargs.reasoning_effort`, and `off` additionally sends
`enable_thinking: false` because of #33743. `enable_thinking=false` with
`reasoning_effort="off"` is the template's own consistent combination. The card
warns that low effort in multi-turn agentic work can cost more in retries
than it saves.

## Quant ladder

**Maintainer decision (2026-12-07):** the newest unsloth precedent
(Ornith15-122B's ten): BF16, Q8_0, UD-Q6_K_XL, UD-Q5_K_XL, UD-Q4_K_XL,
UD-Q3_K_XL, UD-IQ3_XXS, UD-Q2_K_XL, UD-IQ2_XXS, UD-IQ1_M. Not shipped:
UD-Q8_K_XL, UD-Q6_K, UD-Q5_K_M/S, UD-Q4_K_M/S, UD-IQ4_NL/XS, UD-IQ3_S,
UD-IQ2_M/S/XS, UD-IQ1_S. With the ~20B n-gram table in every file, the
low rungs save less than usual: UD-IQ1_M is 62% of UD-Q4_K_XL's size.

## Sampling

**Maintainer decision (2026-12-07): ship the card's thinking-mode
recommendation.** The card says: "Thinking Mode: `temperature=1.0`,
`top_p=0.95`, `top_k=20`, `min_p=0.0`, `presence_penalty=0.0`,
`repetition_penalty=1.0`". The header's `general.sampling.*` keys agree
(temp 1.0, top_k 20, top_p 0.95). Every entry's `knob_defaults` has
`temperature: t10`, `nucleus-sampling: k20-p095` and `tail-culling: none`
(min_p 0, overriding llama.cpp's 0.05). The card's non-thinking set (temp 0.7,
top_p 0.8, presence_penalty 1.5) applies to the `off` tier, but kodo's
defaults are per entry, not per tier, so the thinking set ships.

## Attribution

`llm_author` is Alibaba Cloud and `quant_author` is Unsloth (the repo owner).
`license_url` points to the base repo's `LICENSE` (added 2026-12-04).

## Not verified

Nobody has run these quants under kodo yet. The memory totals are header
arithmetic, not `kodo-memcheck` measurements.
