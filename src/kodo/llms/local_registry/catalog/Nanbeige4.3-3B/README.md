# Nanbeige4.3-3B — catalog notes

Nanbeige's compact agentic model, released 2026-12-08
(https://huggingface.co/Nanbeige/Nanbeige4.3-3B, Apache 2.0), built on
Nanbeige4.2-3B: a Looped Transformer with 3B non-embedding parameters and a
512K context. The card positions it for coding, tool use, office work and deep
research, and it has a "fast non-thinking mode". Quants are Nanbeige's own
(https://huggingface.co/Nanbeige/Nanbeige4.3-3B-GGUF). The card says Q6_K and
Q4_K_M are "quantized with sensitivity-aware mixed precision and QAD + Online
RL-QAT under quantized KV cache (`q8_0 / q5_1` for `Q6_K` and `q5_1 / q5_1`
for `Q4_K_M`), while `Q8_0` is verified with `q8_0 / q8_0` KV cache". The
repo's files were last rewritten 2026-12-09, a day after release; the headers
below were read from those files.

**Architecture: `nanbeige`**, read off the GGUF header of all four shipped
quants (2026-12-13). 22 physical layers run twice (`nanbeige.num_loops = 2`,
`skip_loop_final_norm = false`), each with 48 query / 8 KV heads of dimension
128, no sliding window, no experts. `general.file_type` reads 15 on every
quant, Q8_0 included, because of Nanbeige's mixed-precision layouts; the
file names and sizes are what tell the rungs apart.

**The KV cache is twice what the layer count suggests.** llama.cpp shares the
weights across loops but gives each loop its own KV slot
(`src/models/nanbeige.cpp`: "Share physical weights across loops; each slot
still has its own KV index"), so 44 layers keep a cache: 44 x 8 x (128 + 128)
elements per token. `kodo-memcheck nanbeige-nanbeige43-3b-q8-0` on a Mac
(llama.cpp b13171) measured, at 128K: weights 4226 MiB, KV 11968 MiB, compute
3003 MiB, **20.2 GB total** with a q8_0 cache and 30.7 GB with f16. At 64K
with q8_0 it is 12.4 GB. The other entries' totals are derived from the
Q8_0 measurement (file size + ~15.7 GB at q8_0; BF16 + ~26 GB at f16, its
`kv-cache` default). So the cache, not the weights, decides which machine
fits, which is why the tips point at the 64K context option instead of a
smaller rung. The KV cache knob's default q8_0 is one of the KV types the card
lists for every quant. Its q4_0 option is not one of the types the QAT runs
targeted.

**Update 2026-12-13:** the measurement above overstated the compute buffer.
`kodo-memcheck` launched without `--parallel 1`, which kodo adds to every
real launch (`_with_default_parallel` in `_profiles.py`), so llama-server
reserved its automatic 4 slots and a compute buffer about 3.4x larger. Found
while fixing Nanbeige4.2-3B (`../Nanbeige4.2-3B/README.md`), where a direct
`--parallel 1` load gave smaller numbers. memcheck now adds `--parallel 1`
when the resolved args set no slot count. Re-measured the same way (Mac,
b13171, `-c` and `-ctk/-ctv` given explicitly): at 128K, weights 4226 MiB, KV
11968 MiB, compute 877 MiB, **17.9 GB total** (17071 MiB) with a q8_0
cache, and 28.4 GB with f16 (compute 373 MiB). At 64K with q8_0 it is
11.2 GB. memcheck prints these rounded up, as 18.0, 28.5 and 11.3. The KV
cache is unchanged; only compute shrank, from 3003 to 877 MiB. The derived totals are
now file size + ~13.5 GB at q8_0 (BF16: + ~24 GB at f16), so the tips read
Q8_0 ~18, Q6_K ~17, Q4_K_M ~16 and BF16 ~32 GB. Every `min_memory`/`memory`
tier stays the same (24/24, BF16 36/48): none of the totals crosses a tier
boundary.

**Context: native 524288, launched at 128K by default** (maintainer's choice,
2026-12-13). `context_window` is the header's `nanbeige.context_length`,
matching `config.json`'s `max_position_embeddings`. kodo's base
`--ctx-size 0` would allocate all of it (~50 GB of q8_0 KV), and `--fit`
won't shrink an explicit 0. So the family has a private knob,
`context-nanbeige43-3b` (`_knobs_nanbeige.py`): 64K (the size the card's own
llama.cpp examples use), 128K (default), 256K, and native 512K (no args). No
option needs rope-scaling. The memory totals and tips are quoted at 128K.
`test/test_local_registry_nanbeige_context.py` pins this.

**MTP: none.** No quant has `nanbeige.nextn_predict_layers`, and the repo has
no standalone heads. Nanbeige publishes a separate DFlash2 draft model
(`Nanbeige/Nanbeige4.3-3B-Dflash2-GGUF`); kodo has no way to declare a
separate draft model, so it isn't wired. All entries set
`mtp_supported: false`.

**Thinking tiers: `qwen_reasoning_budget`**, the same as Nanbeige4.2-3B. The
chat template (8003 characters, identical in all four quants and to the base
repo's `tokenizer_config.json` `chat_template`) differs from 4.2's in a single
added `{%- set content = content|trim %}` on assistant turns. It opens the
generation prompt with `<think>\n`, so the model thinks by default, and
`enable_thinking=false` pre-fills an empty `<think>\n\n</think>`. llama.cpp's
parser declares the `<think>` tags, so `--reasoning-budget -1` plus the
per-request `thinking_budget_tokens` work as for the rest of the family. No
`enable_thinking` kwarg is sent (it thinks by default, unlike `Qwen35-9B`).
Budgets copy Nanbeige4.2-3B's small-model scale (2048 / 4096 / 8192 / 16384 /
32768), the same as the other ~3-9B families; default tier `high`.

`preserve_thinking`: the card recommends `True` for "multi-turn tool use,
office tasks, and code-agent workflows". The template drops earlier turns'
reasoning only when `preserve_thinking` is explicitly `false`. kodo sends no
such kwarg, and it puts past reasoning back into assistant content as
`<think>…</think>`, which the template splits back out into
`reasoning_content`. So kodo already gets the card's agent behavior without
setting anything.

**`llamacpp_version` is 13044.** Four checks:
1. The `nanbeige` architecture landed in b10153 (#25994), with a one-line
   follow-up for Nanbeige4.2-3B in b10644 (#27730). The card says
   "Requires `llama.cpp >= v0.4.0`", which isn't a llama.cpp version
   scheme.
2. Chat parser: `common/chat.cpp`'s `common_chat_template_detect_params_init`
   routes this template to the **Qwen3-Coder** parser (it contains
   `<tool_call>`, `<function=` and `<parameter=`, with newlines between the
   tags). Before b13044 (#33772) that parser let an empty string parameter
   swallow the next one, which kodo's `edit_file` triggers with an empty
   `new_string`. Since then (to b13250), `common/chat.cpp` and the parser
   files have had only a compiler-warning fix (#34560) and a new server flag
   (#32033).
3. Tokenizer: the GGUF carries `tokenizer.ggml.metaspace.prepend_scheme =
   first`, which llama.cpp honors for SPM vocabularies only since b12751
   (#31986, "This fixes chat prompts for Nanbeige4.3-33B"). Before that a
   space was inserted after every special token, corrupting the role tokens
   of every turn. Covered by the pin.
4. Open upstream issues naming Nanbeige (searched 2026-12-13): #34081 and
   #33058 (loop-mechanism refactors, no behavior bug) and #31794 (vision
   projector for the separate 33B-VLM). None blocks the text model.

**Quant ladder:** all four files in Nanbeige's repo: BF16 8.34, Q8_0 4.43,
Q6_K 3.72 (the card's "Recommended") and Q4_K_M 2.79 GB. There are no other
rungs. The entry names (`nanbeige-nanbeige43-3b-*`) intentionally equal the
names the Model Importer gave this repo's quants in a user catalog
(`~/.kodo/local_llms/Nanbeige43-3B/`). Once those user files are deleted, the
shipped entries take over the existing downloads without a purge.

**Sampling: the card's agentic row ships as defaults** (maintainer's choice,
2026-12-13). The card's table: "Agentic and tool-use tasks | 1.0 | 0.95 | 20 |
65,536 | `True`" and "Reasoning and chat tasks | 0.6 | 0.95 | 20 | 131,072 |
`False`" (temperature, top_p, top_k, max new tokens, preserve_thinking). The
GGUF header embeds the chat row (`general.sampling.temp = 0.6`, top_p 0.95,
top_k 20). kodo is an agent harness, so every entry defaults `temperature`
to `t10`, `nucleus-sampling` to `k20-p095` and `tail-culling` to `none`
(min-p 0, as in the vLLM/SGLang setups the card documents, rather than
llama.cpp's own 0.05). Granite 4.2, K2-Horizon-32B and Qwen4-35B-A3B made the
same choice.

**Not wired:** the DFlash2 draft model (above), `tool_call_format="json"`
(the template's default `xml` is what llama.cpp's Qwen3-Coder parser
expects), and Nanbeige4.3-3B-Vision (a separate community model). The model
is text-only.
