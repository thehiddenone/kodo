# Inkling-2-Mini — catalog notes

Added 2026-12-13 from `unsloth/Inkling-2-Mini-GGUF` (created 2026-11-20).
The base model is `thinkingmachines/Inkling-2-Mini` (Apache 2.0, provider
Thinking Machines Lab, Inc., released 2026-11-20), a finetune of
`thinkingmachines/Inkling-2-Mini-Base`. It is the first `inkling2_loop`
family in the catalog.

## Architecture, read off the GGUF headers

Every fact below was read from the headers of **all ten root quants** by HTTP
range fetch, not from the card (UD-IQ4_XS re-read on 2026-12-13 while adding
the family). The ten headers are identical except `general.file_type` and the
`quantize.imatrix.*` keys.

- `general.architecture = inkling2_loop`, `block_count = 24`,
  `context_length = 1048576`, `embedding_length = 2304`.
- A **looped MoE**: `loop.start = 6`, `loop.end = 18`, `loop.count = 3`, so
  physical layers 6..17 run three times (48 layer applications per token from
  24 layers of weights, as the card says). 26.4B parameters in total, 3.4B
  active (5.4B effective per token counting the loops). Each token goes to 8
  of 128 experts (`expert_count = 128`, `expert_used_count = 8`), so every
  `gpu_tip` uses expert-offload wording.
- Attention: 24 query heads, 8 KV heads, key/value length 128 (the same for
  the `_swa` keys). `sliding_window = 1024`, and `sliding_window_pattern` marks
  physical layers 5, 11, 17 and 23 as full attention, the rest as SWA.
- No `nextn_predict_layers` key (no MTP, see below). Vocabulary 201024
  (200058 unpadded), BPE (`tokenizer.ggml.model = gpt2`,
  `tokenizer.ggml.pre = inkling2`). There is no metaspace `prepend_scheme`
  key, and none is needed (doc/ADDING_A_LOCAL_LLM.md §8's Nanbeige trap
  doesn't apply to a BPE tokenizer).
- The experts of blocks 0-19 are native NVFP4 (GGML type 40, with per-expert
  F32 `.scale` tensors) in every rung down to UD-IQ4_XS; the rungs differ in
  blocks 20-23's experts (BF16 in UD-Q8_K_XL, Q8_0 in UD-Q4_K_XL, mixed 4/5-bit
  in UD-IQ4_XS) and in the non-expert tensors. UD-Q8_K_XL is BF16 everywhere
  except those 40 NVFP4 tensors (`general.file_type = 32`). UD-Q3_K_XL and
  below re-quantize more experts: 32, 20, 11, 7 and 3 NVFP4 expert tensors
  remain in Q3_K_XL, IQ3_XXS, Q2_K_XL, IQ2_XXS and IQ1_M.

**The repo rewrote its files once.** On 2026-11-23 unsloth replaced every
root quant with the mainline-llama.cpp `inkling2_loop` layout: the root files
have the same LFS oids as the `Mainline_Support/*.gguf_file` copies. The
earlier Unsloth-fork layout (`general.architecture = inkling2`,
`block_count = 48`, `num_loops = 3`) now sits in `Old_Support/`. The
`Mainline_Support/README.md` still says "The root files use Unsloth's looped
layout"; that sentence predates the rewrite and is stale (the root UD-IQ4_XS
header reads `inkling2_loop` as of 2026-12-13). No kodo user can hold an
old-layout copy under a catalog filename, because this family is new.

`mmproj-{BF16,F16,F32}.gguf` (0.64 / 0.64 / 1.27 GB) are **not** wired up:
the model takes images, but `LocalLLMEntry` has no projector field
(doc/ADDING_A_LOCAL_LLM.md §8). These entries are text-only.

## KV cache and memory

llama.cpp gives each loop pass its own KV slot
(`src/models/inkling2-loop.cpp`: `n_slot = n_phys + (n_passes - 1) *
(core_end - core_start)`), so the model keeps 24 + 2 × 12 = **48 slots**. Only
**8 are full-attention**: physical layers 5, 11, 17 and 23, plus 11 and 17
again on each of the two extra passes. The other 40 are SWA slots of 1536
cells (the 1024 window plus the 512 ubatch, padded; `llama-kv-cache-iswa.cpp`),
which don't grow with the context. The guide's `block_count × num_loops`
formula would overcount this architecture, which loops only its core.

At q8_0 (the `kv-cache` default; UD-Q8_K_XL keeps it, as every shipped
UD-Q8_K_XL does) that is about 1.3 GB at 64K, 2.4 GB at 128K, **4.7 GB at
256K**, 9.3 GB at 512K and 18.4 GB at 1M.

llama.cpp's compute buffer also grows with the context: about 1.4 GiB at 4K,
2.3 GiB at 128K and 9.3 GiB at 1M (`-ngl 0`, measured upstream after #33256;
see the pin below). Linear between those points, that is about 3.3 GiB
(3.5 GB) at 256K.

So **`min_memory`/`memory` and both tips are quoted at 256K**, the default:
total ≈ file + 4.7 GB KV + ~3.5 GB compute ≈ file + 8 GB. Each `gpu_tip` also
gives the 128K total (file + 2.4 + ~2.5 GB). These are header arithmetic and
upstream measurements, **not** `kodo-memcheck` runs: no quant was downloaded.

| rung | file | total at 256K | at 128K | min_memory / memory |
|---|---|---|---|---|
| UD-Q8_K_XL | 22.9 GB | ~31 GB | ~28 GB | 32 / 48 |
| UD-Q4_K_XL | 17.6 GB | ~26 GB | ~23 GB | 32 / 32 |
| UD-IQ4_XS | 15.7 GB | ~24 GB | ~21 GB | 32 / 32 |
| UD-Q3_K_XL | 13.6 GB | ~22 GB | ~19 GB | 24 / 32 |
| UD-IQ3_XXS | 11.7 GB | ~20 GB | ~17 GB | 24 / 32 |
| UD-Q2_K_XL | 9.14 GB | ~17 GB | ~14 GB | 24 / 24 |
| UD-IQ2_XXS | 8.49 GB | ~17 GB | ~13 GB | 24 / 24 |
| UD-IQ1_M | 8.02 GB | ~16 GB | ~13 GB | 24 / 24 |

On a GPU with experts offloaded, llama.cpp's `--n-cpu-moe N` moves the experts
of the *first* N layers to RAM. Blocks 0-5 are the cheap ones to move: blocks
6-17 are read three times per token (llama.cpp #33040 measures up to 2x decode
loss when a multi-GPU split cuts through them, and the open PR #32777 is about
`--fit` spilling them first).

## Chat template

All ten quants embed one byte-identical template (md5
`efdbddbd97bc986609857fa80b2d6567`), identical to the base repo's current
`chat_template.jinja`, which hasn't changed since upload (2026-11-20).
`tokenizer_config.json` has no `chat_template`. llama.cpp's parser fixture
`models/templates/thinkingmachines-Inkling-2-Small.jinja` differs only by the
`{% generation %}` training-mask wrapper, which llama.cpp's Jinja parser
supports, so the rendered text is the same.

llama.cpp routes the template to its dedicated Inkling PEG parser
(`common/chat.cpp` `is_inkling_template` → `common_chat_params_init_inkling`).
Thinking opens with `<|content_thinking|>` and closes with `<|end_message|>`.
A tool call is
`<|message_model|>NAME<|content_invoke_tool_json|>{"name":…,"args":{…}}<|end_message|>`.
With tools present the grammar is non-lazy.

The template raises when a past tool call's arguments are a JSON string
("tool call arguments must be a parsed object"). llama.cpp converts string
arguments to objects for templates whose probed caps report
`supports_object_arguments` (`common/chat.cpp`), and kodo sends OpenAI-style
string arguments in history. Whether the probe marks this template that way
was **not verified at runtime**: no chat session was run.

**Update 2026-12-13:** checked in the source, it does. The capability probe
(`common/jinja/caps.cpp`) renders a tool call whose arguments are an object
`{"arg": …}` and sets `supports_object_arguments` when the template read
`arguments.arg`. This template passes the arguments through `tojson`, which
marks every nested value as read (`mark_used(val_input, true)` in
`common/jinja/value.cpp`), so the flag is set. `workaround::func_args_not_string`
then parses kodo's string arguments into objects (`common/chat.cpp`, before
`common_chat_try_specialized_template` hands over to the Inkling parser). So
multi-turn tool use should render. It still hasn't been run.

## llama.cpp pin: b13141

1. **Architecture.** `inkling2_loop` landed in #32694 (**b12600**). Fixes that
   change output: #32704 (b12611) restores the NVFP4 per-expert scales on loop
   passes 2-3 (without it perplexity is about 130 instead of 7.65); #32799
   (b12641) sets `ignore_merges` for the `inkling2` pre-tokenizer; #32807
   (b12642) copies every expert of a host weight shared by the looped layers
   under `--n-cpu-moe`.
2. **Chat parser.** The Inkling parser came with #32381 (b12455); #32833
   (**b12650**) rewrote the parser and grammar; #33555 (b13000) added media
   markers. #32825 (b12672) added Metal NVFP4.
3. **MTP.** Not applicable (none shipped, see below).
4. **Memory.** **#33256 (b13141)**: before it, llama.cpp reserved about 7 GB
   of CUDA compute buffer whenever experts sat in host RAM, which is exactly
   the `gpu_tip` expert-offload setup. After it the buffer is the 1.4-9.3 GiB
   quoted above. **Maintainer decision (2026-12-13): pin 13141** so the shipped
   memory totals and tips hold. b13141 is tagged on that commit and its
   release assets exist; an upstream maintainer named b13145 as the first
   *published* release with it (releases build in queue order). Later
   Inkling commits through b13250 (#33053 b12757, #33060 b12793, #33186
   b12828, #33726 b13129) are performance work or refactors. The rejected
   alternative was **12672**, the lowest build with correct output everywhere,
   whose memory figures would be wrong on offload. The highest pin in the
   catalog before this family was 13044.

**Open upstream issues** (searched 2026-12-13):

- **#32808** (open PR) / Metal: Metal's `supports_op` rejects any
  `FLASH_ATTN_EXT` with a bias, and a quantized V cache forces flash attention
  on, so the global attention runs on the CPU. M3 Ultra at b13146, q8_0 KV,
  8K depth: 155 t/s prompt / 11.2 t/s generation stock vs 978 / 34.1 with the
  PR (~3x). At 32K, stock f16 generated 3.95 t/s vs 29.2 patched (~7x, b13065).
  An f16 cache doesn't avoid it: with flash attention off, Metal attention
  runs unfused at 6.51 t/s at 32K (b12934). See the Mac decision below.
- #32836: `--reasoning-budget` re-arms on each new thinking block, so Inkling
  can think forever under the budget mechanism. This is why the family isn't
  in `QWEN_REASONING_BUDGET_FAMILY` (see Thinking).
- #32966: the model can call an undeclared `bash` tool with
  `tool_choice: auto`. kodo answers an unknown tool with an
  `Unknown tool` error result, and the loop continues.
- #33667 (fix PR #33785 open): `tool_choice: required`/`none` mishandled. kodo
  sends no `tool_choice`.
- #32710, #32778: NaN or `?` output reports, still open.
- #32830: Vulkan hybrid-offload garbling.
- #33150: `-np 2` on HIP. kodo forces `--parallel 1`.
- #33040 / #32777: layer placement around the loop core (above).
- #32744: shared experts cached three times with `--moe-cache-mib`. kodo
  never passes it.
- #32707: slow prefill and a crash on an RTX 5090 at b12600 with
  ggml-org's IQ4_NL. Its current status is unverified (comments unread).

## Context: 256K by default

`--ctx-size 0` would launch at the GGUF's full 1M, with ~18.4 GB of q8_0 KV
and a ~9 GiB compute buffer. **Maintainer decision (2026-12-13): default to
256K** through a private knob, `context-inkling2` (`_knobs_inkling.py`), with
64K, 128K, 256K (default), 512K and Native 1M (no args, falling through to the
base `--ctx-size 0`). Each is an explicit `--ctx-size` within the trained
length, so no rope-scaling and no `--override-kv`, and the knob stays out of
`context_knob_architectures()`. 256K is within
`test_no_shipped_entry_launches_above_256k_by_default`'s ceiling, so no
exemption. Rejected: 128K (the catalog's usual default, ~3 GB less per
entry) and the native 1M (Q4_K_XL about 46 GB total, needing a ceiling
exemption).

## MTP: none

The quants have no `nextn_predict_layers`, so every entry is
`mtp_supported: false` with no MTP knob. The repo's DSpark drafters
(`dspark-Inkling-2-Mini-Q8_0.gguf`, `dspark-Inkling-2-Mini-Q8_0_Old.gguf`,
`dspark/dspark-Inkling-2-Mini-BF16.gguf`, plus the `Mainline_Support/`
`.gguf_file` copies) are **rejected**: their `general.architecture` is
`dflash`, they have no `nextn_predict_layers` and no `token_embd`/`output`
tensors, and they need `--spec-type draft-dspark` (mainline support is the
open PR #32218), for which kodo has no knob. They fail guide §4a checks 1, 2
and 3. The base repo's `mtp.safetensors` (636 MB, `mtp_config.block_size 8`)
is the source of these block drafters, not draft-mtp layers. So no
`mtp_sidecars.json`.

## Thinking: new family `inkling_reasoning_effort`

The template reads `reasoning_effort` as a string from
`{none: 0.0, minimal: 0.1, low: 0.2, medium: 0.7, high: 0.9, xhigh: 0.99,
max: 0.99}` or a float in [0, 0.99], defaults to 0.9 (`high`) and raises on
any other string. It renders a `Thinking effort level: N` system message. It
never reads `enable_thinking` and has no off level, and the card says the
minimum doesn't fully disable reasoning. llama.cpp's capability probe sees the
levels as none/minimal/low/medium/high/max: `xhigh` and `max` render the same
0.99, and the probe keeps the higher name, `max`, as canonical
(`common/jinja/caps.cpp`; `tests/test-chat.cpp` asserts this list for the
Inkling-2-Small fixture). Both strings are accepted through
`chat_template_kwargs`, which is how kodo sends tiers.

**Maintainer decision (2026-12-13): a new family, `inkling_reasoning_effort`,
with tiers `low`, `medium`, `high`, `max` (in that order), default `high`**,
sent as `chat_template_kwargs.reasoning_effort`. `max` is the 0.99 level,
under llama.cpp's canonical name. Rejected: `xhigh` as the top tier's name
(the same 0.99, but llama.cpp treats it as an alias); six tiers with
`none`/`minimal` (an "off" that isn't one); joining the GPT-OSS family
(default `medium` instead of the model's 0.9, no 0.99 level, and its vsix
tooltip calls `medium` the model's default); and the budget family (#32836
above). The card also warns that the model sometimes got stuck in long
reasoning loops and recommends limits on output tokens and agent turns.

In kodo-vsix the tiers read Low, Medium, High (the model's default) and Max,
with the existing glyphs 🕯️ 💡 🔥 🌋. "Max" reuses the 🌋 that Anthropic's,
OpenAI's and Bedrock's Max tiers already show, so `THINKING_GLYPH` needed no
new entry.

## Quant ladder

**Maintainer decision (2026-12-13): eight rungs**, the Qwen4-35B-A3B unsloth
ladder minus the rungs this repo lacks (no BF16, Q8_0, Q6 or Q5 builds), plus
UD-IQ4_XS: UD-Q8_K_XL, UD-Q4_K_XL, UD-IQ4_XS, UD-Q3_K_XL, UD-IQ3_XXS,
UD-Q2_K_XL, UD-IQ2_XXS, UD-IQ1_M. UD-Q8_K_XL stands in for BF16/Q8_0.
UD-IQ4_XS is 1.9 GB below UD-Q4_K_XL at nearly the same KLD and shares its
NVFP4 experts in blocks 0-19. Not shipped: UD-Q4_K_M (16.61 GB, KLD 0.0108,
practically UD-Q4_K_XL again) and UD-IQ1_S (7.76 GB, only 0.26 GB below
UD-IQ1_M with worse KLD). Also rejected: the plain seven-rung Qwen4 ladder,
all ten, and a compact four (Q8_K_XL/Q4_K_XL/Q3_K_XL/Q2_K_XL).

unsloth's KLD table (vs UD-Q8_K_XL, KLD / same top token): UD-Q4_K_XL 0.0107 /
98.0%, UD-Q4_K_M 0.0108 / 97.9%, UD-IQ4_XS 0.0109 / 97.7%, UD-Q3_K_XL 0.0174 /
96.3%, UD-IQ3_XXS 0.0269 / 94.7%, UD-Q2_K_XL 0.0595 / 91.6%, UD-IQ2_XXS
0.0726 / 90.6%, UD-IQ1_M 0.0867 / 90.2%, UD-IQ1_S 0.0911 / 89.4%.

Note that the XL names don't match their `general.file_type`: UD-Q8_K_XL is 32
(BF16), UD-Q4_K_XL 7 (Q8_0), UD-Q3_K_XL 12 (Q3_K_M), UD-Q2_K_XL 10 (Q2_K).
UD-Q8_K_XL and UD-Q4_K_M carry no `quantize.imatrix.*` keys.

## Sampling

**Maintainer decision (2026-12-13): ship it.** The base card gives no
sampling advice. unsloth's `Mainline_Support/README.md` says: "Recommended
sampling is temperature 1.0 with no truncation (top-p 1.0, top-k off, min-p
0)." The GGUF headers agree (`general.sampling.temp = 1.0`, `top_k = 0`,
`top_p = 1.0`, `min_p = 0.0`), and so does the base `generation_config.json`
(`"temperature": 1.0`). Every entry's `knob_defaults` is
`{"temperature": "t10", "nucleus-sampling": "p100", "tail-culling": "none"}`:
`p100` is the shared knob's `--top-k 0 --top-p 1.00` rung, and `none` sends
`--min-p 0.0`, overriding llama.cpp's own 0.05. This is the first shipped
family to default to `p100`. The rejected alternative was the shared defaults
(temp 0.8, llama.cpp's top-k 40 / top-p 0.95 / min-p 0.05).

## Mac

**Maintainer decision (2026-12-13): ship now** and say so. Output is correct
on Metal, but until llama.cpp #32808 lands, generation is about 3x slower at
8K of context and about 7x slower at 32K (M3 Ultra figures above), and an f16
KV cache doesn't avoid it. Every `mac_tip` states this. The pin is a floor,
so users get the fix with their next llama.cpp update once it merges. The
rejected alternative was deferring the family until #32808 merges.

## Rejected family slugs

`Inkling-2-Mini` was chosen (2026-12-13): the upstream name exactly, dashed
with the version kept, like `Laguna-S-2.1` and `Ling-3.0-Flash`. Rejected:
`Inkling2-Mini` (version folded in, like `Ornith15-9B`) and
`Inkling2-Mini-26B-A3B` (size-suffixed, like `Qwen4-35B-A3B`).

## Attribution

`llm_author` is Thinking Machines Lab and `quant_author` is Unsloth (the repo
owner). The base repo has no `LICENSE` file; its card states Apache 2.0, so
`license_url` points to the Apache License 2.0 text (as Nanbeige's entries do).

## Not verified

Nobody has run these quants under kodo yet: no chat or tool-calling session,
no `kodo-memcheck` measurement. The memory totals are header arithmetic plus
upstream compute-buffer measurements. The `supports_object_arguments` probe
result for the template was checked only in llama.cpp's source (Chat template,
above), not at runtime.
