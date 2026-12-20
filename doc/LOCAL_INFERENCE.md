# Local Inference — Robustness of `llama-server` Tool Calling

> How Kōdo hardens local (llama.cpp) inference against the format slips a
> local model makes that a hosted API never would: the `llama-server` launch
> flags, salvaging a tool call a model emitted as plain text, and stripping
> stray `<think>` tags from reasoning.

Companion to [LLM_REGISTRY.md](LLM_REGISTRY.md) (which local models exist and
how they are configured), [SAMPLING.md](SAMPLING.md) (the sampling parameters
sent alongside these launch flags, and why an omitted one is not the same as a
default), [LLM_GATEWAY.md](LLM_GATEWAY.md) (request routing), and
[SECURITY.md](SECURITY.md) §9 (the user-facing confirmation for a recovered
call). All code lives under `kodo/llms/llamacpp/`.

**Update 2026-12-19:** the same managed-server path can now launch DwarfStar's
`ds4-server` for an entry with `"engine": "ds4"` (doc/DS4_BACKEND.md §6). The
launch flags in §2 are llama-server's and don't apply to it. The response
handling in §3-§4 runs unchanged on its stream, since ds4-server also emits
`reasoning_content` and OpenAI tool calls.

---

## 1. The problem

A hosted API (Anthropic) returns tool calls as first-class structured objects.
A local model does not: `llama-server` recognises a tool call only by parsing
the model's raw token stream, and a local model's output format can *slip*.

The motivating failure: **gpt-oss** uses OpenAI's "harmony" format, where a
tool call must go in a `commentary` channel with a `recipient` header naming the
function. On large, escape-heavy arguments (e.g. a whole-file rewrite with
deeply nested quotes) gpt-oss sometimes emits the call's JSON in the **`final`**
(user-facing content) channel instead. `llama-server` then returns that JSON as
ordinary `message.content` with **no** `tool_calls` and, because the recipient
header was never emitted, **no function name**. The turn ends `end_turn` with
zero tool calls, so — without the guards below — the engine treats a failed
tool call as a finished answer: it persists the JSON blob as assistant text and
goes idle. A failed tool call is otherwise indistinguishable from a completed
turn.

Kōdo addresses this on two fronts: reduce the frequency (§2) and catch it
regardless of frequency (§3).

## 2. Launch flags: `--jinja` + `--reasoning-format auto`

`LlamaServer.__build_command` (`_llama_server.py`) launches **every** local
model's `llama-server` with:

```
--jinja --reasoning-format auto
```

- `--jinja` makes `llama-server` use the GGUF's **embedded chat template** and
  enables template-driven, grammar-constrained ("lazy grammar") tool-call
  parsing. Without it the parser is best-effort recognition only, with nothing
  forcing a model back into a valid tool-call structure once its format drifts.
- `--reasoning-format auto` lets the reasoning channel be parsed per the
  model's own convention (for gpt-oss, reasoning arrives as `reasoning_content`
  rather than inline `<think>` tags).

**Scope decision:** applied to all local models, not just gpt-oss. Modern
Qwen/Gemma/gpt-oss GGUFs all ship a valid embedded template, and the salvage
path (§3) covers any residual slip regardless of model. `--jinja` *reduces* the
frequency of a wrong-channel slip but does not eliminate it — it constrains
tool-call **syntax** once a call triggers; it does not force the model to
choose the tool-call channel in the first place. So §3 is still required.

### 2a. Reasoning-budget launch flag (`--reasoning-budget -1`)

For every `base_llm` in `QWEN_REASONING_BUDGET_FAMILY` (Qwen3.x, Gemma 4, and
Ornith-1.0/1.5 — see doc/LLM_REGISTRY.md §4.5), `ensure_llama_running`
(`kodo/llms/llamacpp/_manager.py`) additionally launches with:

```
--reasoning-budget -1 --reasoning-budget-message "<REASONING_BUDGET_MESSAGE>"
```

`-1` here is not merely llama-server's default — it is **mandatory** for the
thinking-mode feature to work at all. llama.cpp only honors a per-request
`thinking_budget_tokens` override (sent by `LlamaPlugin.__raw_stream` via
`_build_thinking_extra_body`, `_llama.py`) when the launch-time budget is
exactly `-1` (unrestricted); any other explicit CLI value locks the budget
server-side and silently ignores every per-request override. The five
template-argument families — GPT-OSS (`GPT_OSS_REASONING_EFFORT_FAMILY`),
Qwen3.8-Flash-Next (`QWEN4EXP_REASONING_EFFORT_FAMILY`), Qwen4-35B-A3B
(`QWEN4_REASONING_EFFORT_FAMILY`), Inkling 2 Mini
(`INKLING_REASONING_EFFORT_FAMILY`) and Muse Glimmer
(`MUSE_GLIMMER_REASONING_STRENGTH_FAMILY`) — get no launch flags at all: their
tiering is purely a per-request `chat_template_kwargs` field
(`reasoning_effort` for the first four, `reasoning_strength` for Muse
Glimmer; Qwen4's `off` tier adds `enable_thinking: false`, LLM_REGISTRY.md
§4.5), with no CLI-side counterpart to configure. Inkling 2 Mini is kept out
of the budget family on purpose: `--reasoning-budget` re-arms on each of its
several thinking blocks, so a budget never ends its thinking
(ggml-org/llama.cpp#32836). `ensure_llama_running` gates the two flags on an exact
`local_thinking_family(...) == "qwen_reasoning_budget"` match, so a new family
never inherits them by accident.

`--reasoning-budget-message` is llama.cpp's own mechanism for injecting text
right before the forced end-of-thinking tag once a finite budget is
exhausted — `REASONING_BUDGET_MESSAGE` (`local_registry/`) is worded to
discourage the model from padding its reasoning out to fill the budget.

**These two flags are forced, not defaulted.** `ensure_llama_running` plain-
assigns both keys into the resolved `llama_args` dict *after* resolving the
active configuration, overwriting anything it happened to set — neither a
knob nor a profile is allowed to touch either flag. This is enforced twice:
`add_profile`/`update_profile` (`local_registry/`) drop any
`RESERVED_LLAMA_ARGS` key (including `--reasoning-budget` and
`--reasoning-budget-message`) from user-supplied `llama_args` before a profile
is saved, and no knob writes them at all; `ensure_llama_running` re-asserts
both on every launch regardless, covering anything saved before that
restriction existed.

**Per-request `max_tokens` is sized against the resolved thinking budget, not
a flat constant.** Every finite Qwen-family tier (every tier but `unlimited`,
see `QWEN_TIER_TOKEN_BUDGETS`, `local_registry/`) could otherwise
consume the *entire* per-request token budget on reasoning alone (e.g.
Qwen36-27B's `high` tier is 8192, the same number the flat cap used to be),
leaving llama-server no room to ever print `REASONING_BUDGET_MESSAGE` or
resume with real content: the stream just truncates
(`finish_reason: "length"`) mid-thought with no warning. `_build_thinking_extra_body`
(`_llama.py`) now returns `(extra_body, max_tokens)`, sizing `max_tokens` as
the resolved tier's budget plus a fixed `_QWEN_MAX_TOKENS_HEADROOM` (8192
tokens) reserved for the exhaustion message and the answer that follows it.
Families with no numeric budget (GPT-OSS) or no thinking family at all keep
the flat `_DEFAULT_MAX_TOKENS`.

**`unlimited` has no cap of either kind** (`UNLIMITED_THINKING_TIER`,
2026-10-01). It sends `thinking_budget_tokens: -1` and omits `max_tokens`
entirely, so llama-server (launched with `--ctx-size 0` and no
`--n-predict`) generates until the model ends its own turn or the slot's
context is full. `REASONING_BUDGET_MESSAGE` never fires on this tier. It used
to be a finite cap (1.5× `huge`, e.g. 9,216 tokens for Ornith 1.5 35B-A3B),
because the original `-1` still rode with the flat 8,192 `max_tokens`, which
cut thinking off mid-thought: the `max_tokens` value was the real cap. With
neither limit, three things still bound a turn. The cyclic-thinking detector
aborts a repetition loop mid-stream (doc/STUCK_DETECTION.md §2.7). A full
context ends with `finish_reason: "length"`, which the stuck-watchdog's
truncated-generation check nudges. The user can cancel at any time, and a
benchmark's own timeout applies too. The cost is a slow turn when a model
rambles without repeating itself, and more context, because earlier turns'
thinking is replayed as `<think>` blocks.

## 3. Salvaging a tool call emitted as plain text

`LlamaPlugin.__raw_stream` (`_llama.py`) watches for the slip and recovers it.

**Buffering.** The content channel is normally streamed live token-by-token.
But if the first non-whitespace character is `{`, the content is *withheld*
(buffered, not streamed) because it might be a whole tool call — streaming it
live would flash the raw JSON into the feed. Ordinary prose (anything not
starting with `{`) streams live as before; the only cost is a slight delay on
the rare turn whose answer genuinely begins with `{`.

**Decision (end of stream).** If the model made no structured tool call and the
buffered content parses as a JSON **object**:

- `_match_salvage_tools` finds the tools whose input schema plausibly owns the
  arguments — the function name was lost, so the tool is inferred from the
  argument **shape**: every provided key must be a declared property of the
  tool, and every required property must be present.
- **Exactly one** match → synthesise `ToolCallEvent(recovered=True)` with a
  fresh `recovered_<uuid>` id; the JSON is **not** shown as text. The engine
  routes `recovered=True` to the security gate, which forces a user
  confirmation outside Autonomous mode (see [SECURITY.md](SECURITY.md) §9). In
  Autonomous mode it just runs.
- **Zero or several** matches → cannot recover unambiguously: raise
  `MalformedToolCallError`. The worker's generic handler turns it into a
  recoverable `error_notice` and resets the phase to `awaiting_user`; the raw
  JSON is discarded (not shown as an answer) and the model is expected to
  retry.

If the buffered content merely *began* with `{` but was not a valid tool-call
object (ordinary prose, or a leading-`{` preamble before a real structured
call), it is released as normal text.

**Tool-less calls never attempt salvage.** The salvage/match step above only
runs when the call actually carries tool schemas (`tools` non-empty). A
tool-less structured-JSON completion — e.g. the security judge (§9 of
[SECURITY.md](SECURITY.md)), whose system prompt demands
`{"verdict": "allow"|"ask", "reason": "..."}` and nothing else — will always
have its answer buffered (it starts with `{`), but with no tool schemas to
match against, `_match_salvage_tools` would always find zero matches and
*always* raise. That previously turned every such call into a spurious
`MalformedToolCallError` regardless of what the model actually said (bug
found 2026-07-07: the judge internally reasoned "allow" on a benign command
but the verdict never reached `parse_judge_verdict` because of this). Fixed by
gating the salvage/raise branch on `tools` being non-empty; a tool-less
`{`-leading answer now falls straight through to the "release as normal text"
step instead.

## 4. Stripping stray `<think>` tags from reasoning

gpt-oss reasoning frequently carries literal `<think>…</think>` tags —
sometimes many in a row, sometimes nested — which are noise once the text is
already shown in a thinking block. `_ThinkTagStripper` (`_llama.py`) removes the
tag **tokens** of **balanced** pairs while keeping the inner text; an
**unmatched** tag is emitted verbatim so nothing is silently swallowed.

- It streams safely: a tag split across two chunks is held until it resolves,
  and an unclosed region is released verbatim on `flush`.
- It is applied to thinking/reasoning text only — never to user-facing output —
  via two independent instances: one for the model's `reasoning_content`
  channel, one for any `<think>` the `ThinkingStreamParser` lifts out of the
  content channel (a `<think>` opened in one channel never closes in the other).
- "Balanced pairs only" is deliberate (a lone `<think>` is left intact rather
  than guessed at). Depth counting handles nesting: an outer balanced region
  has all of its tags stripped.

## 5. Why these are local-only

All three behaviours live in `kodo/llms/llamacpp/` and never touch the
Anthropic plugin: a hosted API returns structured tool calls and signed
thinking blocks, so none of these slips occur there. `ToolCallEvent.recovered`
defaults to `False`, so the cloud path and the crash-resume path are unaffected.
