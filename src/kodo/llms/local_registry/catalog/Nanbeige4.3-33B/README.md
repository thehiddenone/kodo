# Nanbeige4.3-33B — catalog notes

Nanbeige's large dense model, released 2026-10-24
(https://huggingface.co/Nanbeige/Nanbeige4.3-33B, Apache 2.0): a 33B
decoder-only model with a 512K context. The card compares it with
Qwen3.8-27B, Muse-Glimmer-30B and Gemma4-31B at their highest thinking
effort. Quants are bartowski's
(https://huggingface.co/bartowski/Nanbeige_Nanbeige4.3-33B-GGUF), made with
llama.cpp b11845 using per-model computed tensor layouts (`layouts/` folder)
and an imatrix calibrated through the model's own chat template. Only BF16
is split (2 shards); `filename` names the first.

**Why bartowski and not mradermacher** (maintainer's choice, 2026-12-13).
The family was requested from `mradermacher/Nanbeige4.3-33B-GGUF`, but its
files (converted 2026-10-26) have no `tokenizer.ggml.metaspace.prepend_scheme`
key. The base model's tokenizer prepends its metaspace only at the very start
of the input ("first"). llama.cpp honors that only when the key is present
(b12751, #31986, whose description reads "This fixes chat prompts for
Nanbeige4.3-33B"). Without the key, even current llama.cpp inserts a space
after every special token, so `<|im_start|>user` gets the wrong role token
and a stray space follows each `<|im_end|>` and `<think>` (the PR's own
before/after token dump shows 13 vs 11 tokens for a one-line prompt). kodo
can't override an entry's tokenizer metadata without a new mechanism. All
eight shipped bartowski quants carry `prepend_scheme = first`, checked
2026-12-13.

**Update 2026-12-13:** the sentence above about overriding tokenizer metadata
was wrong. A catalog file's `base_llama_args` can carry `--override-kv
tokenizer.ggml.metaspace.prepend_scheme=str:first`, and llama.cpp applies a
`str` override even when the GGUF lacks the key. Nanbeige4.2-3B now ships
exactly that (`../Nanbeige4.2-3B/README.md`). The choice of bartowski stands:
its files carry the key, so they need no override.

**Architecture: `llama`**, read off the GGUF header of all eight shipped
quants (2026-12-13). Plain Llama (`LlamaForCausalLM`), **not** the looped
`nanbeige` architecture the 3B uses: 52 layers, 56 query / 8 KV heads of
dimension 128, no sliding window, no experts, vocabulary 166912. The KV cache
is 52 x 8 x (128 + 128) elements per token, about 15 GB at 128K with the
default q8_0 cache and ~28 GB at f16 (the BF16 entry's default). Totals are
**estimated**, not measured (no quant was downloaded): file size + KV + ~3.5 GB
compute, scaled from the 3B's measured 3.0 GB compute buffer at 128K, which is
dominated by the shared 166K vocabulary. Every entry's total at 128K is
therefore file size + ~18 GB (BF16: + ~31 GB).

**Update 2026-12-13:** the 3B's 3.0 GB compute figure, and so the ~3.5 GB
scaled from it, was measured with llama-server's automatic 4 slots:
`kodo-memcheck` didn't add the `--parallel 1` kodo's real launch adds. With
that fixed, the 3B's compute at 128K is 0.88 GB with a q8_0 cache and 0.37 GB
with f16 (`../Nanbeige4.3-3B/README.md`). Scaled the same way (x3.5/3.0), the
33B's compute comes to ~1.1 GB at q8_0 and ~0.5 GB at f16. The KV figures
are unchanged (14.8 GB q8_0, 27.9 GB f16 at 128K), so every entry's total at
128K is now file size + ~16 GB (BF16: + ~28.5 GB): Q8_0 ~51, Q6_K ~45,
Q5_K_M ~41, Q4_K_M ~37, IQ3_M ~34, Q3_K_M ~32, Q2_K ~29 and BF16 ~95 GB.
IQ3_M's `min_memory` drops from 48 to 36, in line with Q3_K_M at the same
total before; every other tier stays. Still estimates: no 33B quant was
loaded.

**Context: native 524288, launched at 128K by default** (maintainer's choice,
2026-12-13). `context_window` is the header's `llama.context_length`, which
matches `config.json`. A private knob, `context-nanbeige43-33b`
(`_knobs_nanbeige.py`), offers 64K, 128K (default), 256K and native 512K (no
args). The full 512K would reserve ~59 GB of q8_0 KV. No option needs
rope-scaling. The architecture is generic `llama`, so no YaRN context knob
could apply anyway: none in `context_knob_architectures()` targets `llama`.
`test/test_local_registry_nanbeige_context.py` pins this.

**MTP: none.** No quant has `llama.nextn_predict_layers`, and the repo has
no standalone heads (`hf_quants.py` lists only the imatrix besides the
quants). All entries set `mtp_supported: false`.

**Thinking tiers: `qwen_reasoning_budget`.** The chat template is byte-for-byte
the 3B's (8003 characters, same in all eight quants and equal to the base
repo's `tokenizer_config.json` `chat_template`): thinking on by default via a
`<think>\n` generation prefix, `enable_thinking=false` for the non-thinking
mode, and `<think>` tags that llama.cpp's parser declares. Budgets use the
mid-size dense scale (512 / 1536 / 4096 / 8192 / 16384, as Qwen38-27B);
default tier `high`. `preserve_thinking` behaves as described in
`../Nanbeige4.3-3B/README.md`: kodo resends past reasoning and leaves the kwarg
unset, so the template keeps it, which is the card's recommendation for agents.

**`llamacpp_version` is 13044**, the same as the 3B and for the same
reasons. The architecture is `llama` (supported forever). The template routes
to the Qwen3-Coder parser, whose empty-string-parameter bug (#33772) was
fixed in b13044. And the GGUF's `prepend_scheme = first` is honored only
from b12751 (#31986). bartowski's b11845 loads the files but tokenizes
every chat prompt wrong. Open upstream issues naming Nanbeige4.3 (searched
2026-12-13): #31794, a vision projector for the separate
Nanbeige4.3-33B-VLM, which doesn't concern this text model.

**Quant ladder** (maintainer's choice, 2026-12-13):
BF16/Q8_0/Q6_K/Q5_K_M/Q4_K_M, the five-rung bartowski precedent, plus a
low-RAM tail of IQ3_M/Q3_K_M/Q2_K, as K2-Horizon-32B ships. This is a
per-tensor-layout repo, where `_L` means "the large size of the base type",
not "embeddings at Q8_0" (doc/ADDING_A_LOCAL_LLM.md §8). The tail was picked
by bytes: IQ3_M 17.8, Q3_K_M 15.9, Q2_K 13.5 GB. The skipped IQ4_XS (18.6 GB)
sits too close to IQ3_M and Q4_K_M to be a real step.

**Sampling: the card's agentic row ships as defaults** (maintainer's choice,
2026-12-13). The 33B card's table: "Agentic and tool-use tasks | 1.0 | 0.95 |
65,536" and "Reasoning and chat tasks | 0.6 | 0.95 | 262,144" (temperature,
top_p, max new tokens). Unlike the 3B card, it gives no top_k, but the 3B
card's top_k 20 is shipped here too so the two sizes behave alike. The GGUF
header has no `general.sampling.*` keys. Every entry defaults `temperature`
to `t10`, `nucleus-sampling` to `k20-p095` and `tail-culling` to `none`
(min-p 0, matching the vLLM/SGLang serving the card documents).

**Not wired:** Nanbeige4.3-33B-VLM (a separate vision model), the
`-Base` checkpoint, and `tool_call_format="json"` (the default `xml` is
what llama.cpp's parser expects). The model is text-only.
