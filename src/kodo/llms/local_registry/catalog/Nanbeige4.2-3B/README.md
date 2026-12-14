# Nanbeige4.2-3B — catalog notes

Nanbeige's compact agentic model (https://huggingface.co/Nanbeige/Nanbeige4.2-3B,
Apache 2.0): a Looped Transformer with 3B non-embedding parameters, the base
Nanbeige4.3-3B was built on. The card gives a context length "of up to
262,144 tokens (256K)", and `config.json` has `max_position_embeddings`
262144. Nanbeige publishes no GGUF of its own for 4.2
(`Nanbeige/Nanbeige4.2-3B-GGUF` returns 401). The quants are bartowski's
(https://huggingface.co/bartowski/Nanbeige_Nanbeige4.2-3B-GGUF, "release b10159
for quantization"). The family has shipped since bfdf65f (2026-08-09), first
in the hardcoded catalog and as JSON files since 0f613be (2026-10-03). This
README was written on 2026-12-13, when the problems below were found and
fixed.

**Architecture: `nanbeige`**, read off bartowski's Q8_0 header (2026-12-13).
22 physical layers run twice (`nanbeige.block_count = 22`,
`nanbeige.num_loops = 2`), with 8 KV heads of dimension 128/128, vocabulary
166144 and `nanbeige.context_length = 262144`. These are the same
architecture and dimensions as Nanbeige4.3-3B, so that family's measurements
carry over. llama.cpp shares the weights across loops but gives each loop its
own KV slot (`src/models/nanbeige.cpp:66`: "Share physical weights across
loops; each slot still has its own KV index"), so 44 layers keep a cache:
44 x 8 x (128 + 128) elements per token.

**Tokenizer: every entry overrides `tokenizer.ggml.metaspace.prepend_scheme`**
(maintainer's choice, 2026-12-13). The base `tokenizer.json` uses a Metaspace
pre-tokenizer with `"prepend_scheme": "first"`: the metaspace is prepended
only at the very start of the input, never after a special token. llama.cpp's
converter writes that as the GGUF key `tokenizer.ggml.metaspace.prepend_scheme`
only since b11819 (2026-10-22, #23343), and llama.cpp honors the key for SPM
vocabularies only since b12751 (#31986). bartowski converted at b10159, so
none of the five shipped files has the key (all have `add_space_prefix = True`).
Without it, even current llama.cpp inserts a space after every special token.
llama-server's `/tokenize` on b13171 (`<|im_start|>user\nHello there<|im_end|>\n<|im_start|>assistant\n<think>\n`)
shows it: without the key, `(2028, ' user')` follows `<|im_start|>` and
`(152343, ' ')` follows `<|im_end|>` and `<think>`. That is the wrong role
token and a stray space in every turn. With the override it is `(2714, 'user')`,
and `(13, '\n')` after each special token.

So every entry file sets

```json
"base_llama_args": {"--override-kv": "tokenizer.ggml.metaspace.prepend_scheme=str:first"}
```

It is the first shipped catalog file to use `base_llama_args`. llama.cpp
applies a `str` override even when the GGUF lacks the key, because the vocab
loader reads it through `ml.get_key`, which checks overrides first
(`src/llama-vocab.cpp:3065`, `src/llama-model-loader.cpp:257-260`). Verify it
with llama-server's `/tokenize` endpoint, not `llama-tokenize`, which ignores
`--override-kv`. Tested on llama-server b13171 against bartowski's Q2_K
(2026-12-13).

Limits:
- A user-defined profile replaces the Default profile's args entirely, so a
  profile created **before** this change doesn't inherit the override and
  still mis-tokenizes. Profiles created afterwards are seeded from the Default
  profile's args, override included. A user with an old profile can add the
  arg in the profile editor ("Metadata override") or recreate the profile.
- Launch args are a flag-to-value map, so a knob that wrote `--override-kv`
  would replace this one. None of the knobs these entries offer does, and
  `test/test_local_registry_nanbeige42_tokenizer.py` checks every option of
  every knob.

Alternatives considered: of the 51 Nanbeige4.2 GGUF repos on the Hub
(2026-12-13), only `Mungert/Nanbeige4.2-3B-GGUF` (b11873, 2026-10-26) has the
key. Switching to it would have purged every user's download for a
single-uploader repo with a fifth of bartowski's downloads. The override fixes
the existing downloads instead.

**Entry names were renamed** (maintainer's choice, 2026-12-13). The stems were
misspelled `bartowski-nanbiege42-3b-*` from bfdf65f on, and they are now
`bartowski-nanbeige42-3b-*` with the quant part unchanged (`q8_0`, `q4_k_l`,
…). The descriptions and `llm_author` had the same misspelling and now read
"Nanbeige 4.2 3B <QUANT> by bartowski" and "Nanbeige". There is no rename
migration (doc/ADDING_A_LOCAL_LLM.md §4), and the maintainer accepted the
consequence: at the next start, every user's profiles, active profile and
knob selections for the old names are forgotten, and the downloaded GGUF
under the old name is deleted, so the quant has to be downloaded again.

**Context: native 262144, launched at 128K by default** (maintainer's choice,
2026-12-13). Until now the entries had no context knob, so kodo's base
`--ctx-size 0` allocated the full 256K, and `--fit` won't shrink an explicit
0. Together with the f16 KV default (below), a Q8_0 launch reserved about
52 GB. The family now has a private knob, `context-nanbeige42-3b`
(`_knobs_nanbeige.py`): 64K, 128K (default) and native 256K (no args). It
can't reuse `context-nanbeige43-3b`, whose native option is 512K. No option
needs rope-scaling, and the knob writes no `--override-kv`, so it can't
replace the tokenizer override. The memory totals and tips are quoted at 128K.
`test/test_local_registry_nanbeige_context.py` pins it.

**KV cache: q8_0, except f16 on BF16.** All five entries defaulted to an f16
KV cache, which breaks the catalog rule (`{"kv-cache": "f16"}` for F16/BF16
weights only). Only BF16 keeps it now. The card says nothing about KV cache
types.

**Memory** (measured with `--parallel 1`, as kodo launches). llama-server
loading bartowski's Q2_K and `kodo-memcheck` on the installed Nanbeige4.3-3B
Q8_0 (b13171, Mac) measured the same buffers: at 128K, KV 11968 MiB and
compute 877 MiB with a q8_0 cache, KV 22528 MiB and compute 373 MiB with f16.
With the Q8_0 weights (4226 MiB) that is **17.9 GB** at q8_0 and 28.4 GB at
f16. At 64K with q8_0 it is 11.2 GB. The other entries are derived as file size + ~13.5 GB
(BF16: + ~24 GB at f16): Q6_K_L ~17.3, Q5_K_L ~16.9, Q4_K_L ~16.5 and BF16
~32.3 GB. So the quantized entries are 24/24 (were 8/12) and BF16 36/48 (was
16/16). The cache, not the weights, decides which machine fits, which is why
the tips point at the 64K option. These are Metal buffers; CUDA compute
buffers weren't measured.

`kodo-memcheck` used to launch without `--parallel 1`, so llama-server
reserved its automatic 4 slots and a compute buffer about 3.4x larger. That
is why Nanbeige4.3-3B was first quoted at 20.2 GB. memcheck now adds
`--parallel 1` (doc/MEMCHECK.md), and the 4.3 figures were corrected the same
day.

**`llamacpp_version` is 13044** (was 10159, bartowski's build). Four checks:
1. The `nanbeige` architecture landed in b10153 (#25994), with a follow-up
   for Nanbeige4.2-3B in b10644 (#27730).
2. Chat parser: `common/chat.cpp` routes this template to the **Qwen3-Coder**
   parser (`<tool_call>`, `<function=`, `<parameter=`), and the template's
   default `tool_call_format` is `xml`, the format that parser expects.
   Before b13044 (#33772) that parser let an empty string parameter swallow
   the next one, which kodo's `edit_file` triggers with an empty
   `new_string`.
3. Tokenizer: the override above needs the SPM `prepend_scheme` handling
   from b12751 (#31986). Covered by the pin.
4. Open upstream issues naming Nanbeige (searched 2026-12-13): #34081 and
   #33058 (loop-mechanism refactors). None blocks the text model.

**Thinking tiers: `qwen_reasoning_budget`**, unchanged. The template opens
the generation prompt with `<think>`, and `enable_thinking=false` pre-fills an
empty think block. Nanbeige4.3's template adds a single
`{%- set content = content|trim %}` line on assistant turns and is otherwise
identical. Budgets are the small-model scale (2048 / 4096 / 8192 / 16384 /
32768), default `high`. The chat template is byte-identical in all five
bartowski quants and the base repo's `tokenizer_config.json` (md5
`1fb98b0fe70936f799f9aa1602af5b3c`).

**Sampling: the card's agentic row ships as defaults** (maintainer's choice,
2026-12-13). The card's table gives temperatures only: "Agentic and tool-use
tasks | 1.0 | 65,536" and "Reasoning and chat tasks | 0.6 | 131,072". Its
transformers snippet, `generation_config.json` and the GGUF header
(`general.sampling.temp = 0.6`, top_p 0.95, top_k 20) carry 0.6 / 0.95 / 20.
kodo is an agent harness, so every entry defaults `temperature` to `t10`,
`nucleus-sampling` to `k20-p095` and `tail-culling` to `none` (min-p 0, not
llama.cpp's own 0.05), the same as both Nanbeige 4.3 families. Before this
change the entries shipped no sampling defaults.

**The housekeeper titler shares the fix.** The `nanbeige42-3b-titler`
option (`kodo.titling`) downloads the same bartowski Q4_K_L and has the same
tokenizer problem. It launches its own fixed argv, not the catalog entry's
args, so `HousekeeperLlmOption` gained `extra_llama_args`, and this option
appends the same `--override-kv`. It runs on whatever llama.cpp build is
installed, so the fix takes effect only on b12751 and later. A titler process
that is already running is adopted rather than relaunched, so the override
applies from its next restart.

**Update 2026-12-13 (later):** the titler option is gone. `kodo.titling` now
offers `nanbeige43-3b-titler`, Nanbeige's own Nanbeige4.3-3B Q4_K_M, which
carries the tokenizer key and needs no override. kodo deletes an already
downloaded `nanbeige42-3b-titler` the next time it starts its titler.

**Not wired:** `tool_call_format="json"` (the default `xml` is what
llama.cpp's parser expects). MTP stays off (`mtp_supported: false`, as
before).
