# Kōdo

<p align="center">
    <img src="images/kodo256px.svg" width="256" height="256" alt="Kodo"/>
</p>

[![Kodo CI](https://github.com/thehiddenone/kodo/actions/workflows/ci.yml/badge.svg)](https://github.com/thehiddenone/kodo/actions/workflows/ci.yml)
[![VS Code Marketplace](https://vsmarketplacebadges.dev/version/StanislavMorozov.vs-kodo.svg)](https://marketplace.visualstudio.com/items?itemName=StanislavMorozov.vs-kodo)

**Kōdo** is an AI coding assistant that turns natural language into working code through a multi-agent LLM workflow. It's built from the ground up to run on your own hardware, model included. That's the pitch. [Status](#status) at the bottom says plainly how much of it holds up today and how much is still a plan with code attached. Read it before you get your hopes up.

## Key features

This list describes what's implemented. It doesn't rate how well each part works in practice; that's what [Status](#status) is for.

**Local models are first-class** — the same agents, tools, and approval gates as a hosted API, a curated catalogue of 262 builds across 35 families, and a hardware check before every download. See [Local LLMs are first-class](#local-llms-are-first-class-theyre-still-small-models-though).

**Models larger than your memory** — a second local engine, DwarfStar, streams the experts of huge MoE models from your SSD, so a Mac can run DeepSeek V4.1 Flash (748B) from a file several times the size of its RAM. See [Bigger than memory](#bigger-than-memory-dwarfstar-and-ssd-streaming).

**Nine cloud providers** — Anthropic, OpenAI, Meta, Google, Alibaba, DeepSeek, and Kimi, plus the OpenRouter and AWS Bedrock aggregators. See [Cloud models](#cloud-models).

**Multi-agent workflow** — two main entry agents, the Kōdo guide and the Problem Solver, each drive their own slice of a shared pool of twenty-plus specialised sub-agents, and the two slices barely overlap. The guide runs author/critic pairs: a critic sends a draft back until it's good enough, for up to five rounds, and then escalates to you. The Problem Solver runs Investigator, Planner, and Developer sub-agents instead. The toolchain sub-agents are the only part both use.

**TDD by construction (guided mode)** — the Test Coder writes tests from requirements before any implementation exists, and the Coder's loop ends when they pass. The tests check observable outcomes, not call counts or internal mocks; the Test Design Critic is there because LLMs left alone write brittle, implementation-coupled tests. The Problem Solver has no test-first rule; see [Two ways to work](#two-ways-to-work).

**Approval gates with feedback loops (guided mode)** — every stage ends at a gate. Agree to go on, or give feedback, and Kōdo re-runs only the agent pair responsible, never the whole workflow. Agents write straight into `src/` and `test/`, but nothing there counts as accepted until you approve it, and the git mirror rolls back anything you reject.

**Full control over changes via the git mirror** — Kōdo commits every change an agent makes to a shadow git mirror inside `.kodo/checkpoints/`. It doesn't touch your own repository, or need one. You can roll the whole workspace back to any point and forward again, undo or redo a single change's files, and diff any two states. Nothing is destructive. See [`doc/CHECKPOINTS.md`](doc/CHECKPOINTS.md).

**Crash-safe sessions** — Kōdo saves every session as it runs and resumes it where it stopped, even mid-turn, after a crash or a window reload. Sessions run side by side in tabs, across VS Code windows, against one shared local server. See [`doc/SESSIONS.md`](doc/SESSIONS.md).

**Security layer** — Kōdo judges every tool call before it runs: allow it, or ask you. The Tool Control posture (permissive, defensive, or smart) sets the rules. In smart mode, a fixed set of rules checks each shell command, also for targets outside the workspace. If the rules can't clear a call, Kōdo asks you, or screens the command as described next. See [`doc/SECURITY.md`](doc/SECURITY.md).

**Command screening** — in smart and in autonomous mode, most commands that Kōdo would ask you about run in an operating-system sandbox first. There a command can write only in the workspace and in temporary folders, can't read places like `~/.ssh`, and has no network. If nothing was blocked, the command is done and you are never asked. If something was blocked, Kōdo's security expert, an AI agent on the session's own LLM, looks at what the command tried and decides: let it do that and run it again, ask you, or send it back to the agent with a reason. Commands such as `sudo` or `git commit` go to the expert before they run. It works on macOS and on Linux with [bubblewrap](https://github.com/containers/bubblewrap) installed; a stock Ubuntu 24.04 also needs an AppArmor profile for it ([§5.3](doc/COMMAND_SCREENING.md#53-linux)). On other machines smart mode asks you as before, and in autonomous mode such commands run without a check ([§5.7](doc/COMMAND_SCREENING.md#57-when-confinement-is-not-available)). `python -m kodo.confine` tests the sandbox of your machine. You can switch screening off in Kōdo Settings. See [`doc/COMMAND_SCREENING.md`](doc/COMMAND_SCREENING.md).

**Your own agents** — drop a bundle into `~/.kodo/agents` and it shows up in the agent picker: a prompt, a small JSON file that says how the agent is chosen, and any sub-agents it drives. Install one from a local folder or a git repository with `python -m kodo --install-agent`, or from Kōdo Settings → Agents, with no restart. Names starting with `kodo_` belong to the built-in agents. The same panel copies a built-in agent for you to edit, validates an agent, and benchmarks it. The **Agent Builder** agent writes or revises agents with you. See [`doc/USER_AGENTS.md`](doc/USER_AGENTS.md) and [`doc/AGENT_BUILDER.md`](doc/AGENT_BUILDER.md).

**Agent Skills** — drop a skill directory into `~/.kodo/skills` and agents follow it. Kōdo reads the open [Agent Skill](https://github.com/anthropics/skills) `SKILL.md` format, so skills written for other agent runtimes work unchanged. Each skill's description goes into the prompt, and an agent loads the full instructions when a task matches. See [`doc/SKILLS.md`](doc/SKILLS.md).

**Web-capable research** — an agent-driven web search that runs its own discovery, reading, and synthesis loop, with browser-backed and static page extraction. See [`doc/WEB_SEARCH.md`](doc/WEB_SEARCH.md).

**Quantified quality control** — `kodo-harbor` runs any Kōdo agent, built-in or your own, with any cloud or local model on [Harbor](https://harborframework.com) benchmark tasks such as Terminal-Bench 2.0. Each task runs a real headless session in its own Docker sandbox, and the task's own verifier tests score it, not an LLM judge. That gives prompt changes a number instead of a gut feeling, which matters most for local models: a prompt that suits one open-weight family can fail on another. See [`doc/HARBOR.md`](doc/HARBOR.md).

**Visual Studio Code extension** — streamed agent output, side-by-side diffs in Kōdo's own diff panel, approval and permission prompts, estimated running cost, checkpoint controls, and a Kōdo Settings panel for browsing, downloading, and managing local models, all inside the IDE.

**Narrow extension surfaces** — LLM providers are plugins (the nine cloud providers above, plus llama.cpp and DwarfStar). Agents and sub-agents are markdown prompts, so adding a role should take a prompt plus a schema, not an engine change. See [`doc/ADDING_A_SUBAGENT.md`](doc/ADDING_A_SUBAGENT.md). A new built-in local model is a catalogue file per quant, not code; see [`doc/ADDING_A_LOCAL_LLM.md`](doc/ADDING_A_LOCAL_LLM.md).

## Local LLMs are first-class (they're still small models, though)

Kōdo treats a GGUF under llama.cpp the same way it treats a hosted API: same agents, same tools, same approval gates. These are the unglamorous parts that make that true:

- **A curated model catalogue.** 262 ready-to-install builds across 35 families, among them Qwen 4 35B-A3B, Qwen 3.8, Laguna S and XS 2.1, Ornith 1.5 (9B, 35B-A3B, and 122B), Gemma 4, Granite 4.2, and Nanbeige 4.3. Each entry carries its quant spec, its size on disk, and hand-written hardware guidance for both discrete-GPU PCs and Apple Silicon Macs. Older families, such as Qwen 3.6 and GPT-OSS, sit in a separate Historical list.

- **Hardware-fit detection.** Kōdo reads your GPU VRAM and system RAM and checks every build against them *before* you download. A red warning means the build won't run on your machine; a yellow one means it'll crawl at large contexts. The sizing counts on llama.cpp splitting a model between GPU and system RAM (by layer for dense models, by expert for MoE models), so Kōdo judges a modest consumer GPU by what it can actually run, not by VRAM alone.

- **A real download manager.** Downloads pause and resume, even across restarts and crashes. Kōdo handles split-shard GGUFs, shows live progress in every open window, and reports background failures instead of hiding them. See [`doc/LOCAL_MODEL_MANAGER.md`](doc/LOCAL_MODEL_MANAGER.md).

- **Agentic reliability hardening.** Kōdo parses a local model's tool calls out of its raw token stream, and local models get that format wrong far more often than hosted APIs do. Kōdo launches `llama-server` with grammar-constrained tool parsing. When the model writes a tool call as plain text, Kōdo can salvage it, but asks you first, because salvaging silently is the kind of shortcut that bites you later. It also strips stray `<think>` tags from the transcript. That's what gets a session through 200 tool calls instead of 20. It isn't a cure: sessions still fall over.

- **Bring your own.** Any HuggingFace GGUF, any local model file, or the URL of a llama-server you already run elsewhere, plus a binary override to use your own `llama-server` build. The Model Importer agent can turn a HuggingFace GGUF repository into catalogue entries for you.

None of this makes a small model smarter. It just keeps bad tooling from killing a session before the model gets to show what it can do. Those are two different problems, and this section solves only one of them.

## Bigger than memory: DwarfStar and SSD streaming

llama.cpp needs the whole model in VRAM or RAM. Kōdo's second local engine, antirez's [DwarfStar](https://github.com/antirez/ds4) (`ds4`), doesn't. It keeps the dense weights in memory and reads the routed MoE experts from the model file on your SSD when it needs them, with a cache in RAM for the experts it uses most. That lets a Mac run a model several times larger than its memory. The catalogue lists 64 GB of unified memory as the minimum for DeepSeek V4.1 Flash's 366 GB Q2 build. On a 128 GB M5 Max, a 502 GB build generated about 12 tokens a second in a short test (not a benchmark).

Kōdo ships five DwarfStar families: DeepSeek V4.1 Flash (748B), Qwen3.8-Flash-Next, GLM-5.3-Flash, Mistral 5 Flash Preview, and Amazon Ergo (1.1T). They use antirez's ready-made GGUFs. Kōdo builds DwarfStar from a pinned commit and checks the source download's SHA-256 first. Amazon Ergo runs only on DwarfStar's `ergo` branch, so Kōdo builds that branch next to the main one. A file that fits in memory can run without streaming; GLM-5.3-Flash Q2 does by default on a 128 GB Mac.

The catch: DwarfStar runs on Apple Silicon only, and streaming is slow. Even a short prompt reads every layer's experts from the SSD, so the first token can take 15 seconds. Amazon Ergo generates under 2 tokens a second. You trade speed for a model you otherwise couldn't run at all. See [`doc/DS4_BACKEND.md`](doc/DS4_BACKEND.md).

## Cloud models

Prefer a hosted model? Kōdo supports model families from Anthropic, OpenAI, Meta, Google, Alibaba, DeepSeek, and Kimi, plus two aggregators: OpenRouter (hundreds of models behind one key) and AWS Bedrock (models served from your own AWS account, with short-term tokens generated from your AWS profile). Per-agent effort tiers and prompt caching keep multi-agent token costs down, but you pay API prices per token, which will likely cost more than a flat-rate subscription to the same vendor's own coding tools. Caching is automatic on most providers, and Kōdo places explicit breakpoints for Anthropic. Meta's opt-in "contributor" tier trades cheaper pricing for letting Meta train on your traffic; it's off by default and comes with a warning. Either way, the server, your files, your specs, checkpoints, and session history stay on your machine.

Further out is a hybrid mode that treats local and cloud models as one pool. A small local model would triage each step and hand off to a frontier model only when the work needs one, keeping routine steps on your own GPU. None of that exists yet.

## Concept

Most AI coding tools live or die by your prompt. Know exactly what you want and how to ask, and they shine. Don't, and you get something plausible that misses. Kōdo is built on the belief that the bar shouldn't be that high.

So instead of expecting you to get every detail right up front, Kōdo asks. Its agents interview you, probe your goals, and surface the decisions you didn't know you had to make, turning a rough idea into a precise spec before anyone writes code. The specs live next to your source code, and they're yours.

The long-term goal: the spec is the source of truth, code is derived from it, and you update the spec and Kōdo handles the rest. That's a real direction, but a distant one. Today Kōdo helps you build a spec and works from it for one pass. You shouldn't yet trust it to keep spec and code in sync over a project's whole life.

The second core idea: none of this should require a subscription, an API key, or shipping your code to someone else's datacenter. With a cloud model, only the LLM API call leaves your machine. With a local model, nothing leaves your machine, period. Whether what comes back is any good is a separate question; see [Small models, dense contexts](#small-models-dense-contexts).

For now Kōdo sticks to backend software (logic, APIs, data pipelines), where tests can check correctness instead of a human squinting at a UI. That's a scope limit, not a flex. UI work is harder to grade automatically, and shipping something that only *looks* done isn't the goal.

## Small models, dense contexts

Are local models good enough for serious, multi-step engineering? Honestly, not on their own, and probably never at the very top end. A 9–35B open-weight model won't out-think a frontier hosted model like Fable, or whatever else is burning a small country's power grid in a datacenter somewhere, and Kōdo doesn't claim otherwise. It tries to close as much of the gap as engineering can, mainly through context engineering.

A monolithic coding agent builds up one enormous transcript and re-reads all of it on every turn. Long context is exactly where local models struggle: quality drops, and the KV cache eats the memory the weights need. Kōdo tries never to put a model there. Each sub-agent starts with a clean context that holds only the inputs for its one job: the spec section under review, the test plan to implement, an investigation summary. It does the job, returns a schema-validated result, and exits. Every context stays small and dense, which is where a mid-size open-weight model does its best work, or at least its least embarrassing work. When a long session grows anyway, Kōdo compacts the context to fit the active model's real context window.

The second half of the plan is verification. Kōdo writes tests from requirements before any implementation exists, pairs every author agent with a critic, and counts work as done when the tests pass. You give up *right on the first try*, which is what frontier-model prices pay for, and get *verifiably right after enough iteration*. On your own GPU, iteration costs electricity and patience instead of tokens. Whether that trade pays off on real projects is still unproven; see [Status](#status).

## Two ways to work

**The guided pipeline** takes a green-field idea to a tested system through staged specification and review: the full workflow below. It's the more ambitious mode and, right now, the one to trust least. It's mostly untested end-to-end and hasn't yet produced a delivery good enough to prove the approach. The steps are real and they run; what's missing is a track record. Watch it and poke at it, but don't put it on a deadline. [`doc/GUIDED_DEV_MODE.md`](doc/GUIDED_DEV_MODE.md) covers its design and flow.

**The Problem Solver** is the everyday entrance, and the mode people actually use day to day. Point it at any codebase, Kōdo-built or not, and ask for a change, a fix, or a written investigation. For substantial work it runs dedicated Investigator, Planner, and Developer sub-agents. Small asks it just does, with no ceremony for a one-file change.

To be explicit, this isn't the same rigor at a smaller scale. TDD-by-construction and author/critic review exist only in the guided pipeline; the Problem Solver has no test-first rule and no critic checking its diff. That's a real capability gap, and a deliberate one: the Problem Solver won't get a critic.

The plan is to bring the modes together: the Problem Solver would learn to work on guided projects and update the spec alongside the code, so an urgent fix never leaves the two out of sync. That isn't built yet.

## The guided workflow

This is the pipeline as designed and as it exists in code. "Exists in code" and "reliably produces something good" are not the same claim; see above.

1. **Init** — `Kōdo: Create New Project` lays down `.kodo/` (with a `kodo.md` for your standing instructions), `specs/`, `src/`, and `test/`.
2. **Prompt** — describe your idea in the WebView. The Narrative Author drafts a top-level description, optionally after investigating your existing code and the web.
3. **Architecture** — the Architect splits the work into components and emits a dependency graph, which Kōdo later uses to schedule integration tests.
4. **Per-component specs** — for each component, author/critic pairs iterate on Requirements, then Functional Design, then a Test Plan, with an approval gate between every stage.
5. **Tests first** — the Test Coder writes failing tests from the test plan. Nothing is implemented yet.
6. **Implementation** — the Coder iterates until every test passes; the Code Critic reviews the diff.
7. **End-to-end** — where the Architect calls for it, an end-to-end test plan and suite assemble the whole system behind declared seams and test it as a black box.
8. **Final approval** — the workflow closes and you review the full checkpoint history. Getting here cleanly on a real project is the part still being worked out.

At each gate you can **Agree** (go on) or **give feedback** (re-run only the responsible author/critic pair with your input). A global **STOP** is always available. **Autonomous mode** runs the workflow unattended: agents write down assumptions instead of asking questions, and the security layer stays on.

## A Kōdo project's structure

A Kōdo project keeps its specifications and documentation apart from the code generated from them.

```text
specs/    specification and documentation files — narrative, responsibilities, per-component specs
src/      generated source code — all components and modules, including entry points
test/     generated unit tests, integration tests, and the end-to-end test
.kodo/    kodo.md with your standing instructions, plus Kōdo's working state — checkpoint mirror (git), settings, logs
```

What you write in `.kodo/kodo.md`, Kōdo's main agent follows in every session of that project: how to run the tests, what never to do, which language to answer in. `~/.kodo/kodo.md` does the same for all your projects. The main agent passes on what applies when it hands work to a sub-agent.

Loosely, specs should relate to generated code the way source relates to a compiled binary. That's the intent, not yet a property of the system (see [Concept](#concept)). You own `specs/`, and you approve or reject everything agents write to `src/` and `test/`.

## Building the project

The project uses [hatch](https://hatch.pypa.io) for environment and build management. Versions follow `major.minor.build` (e.g. `0.1.7`). There's no separate patch slot: the build number *is* the third component. It lives in the `build_number` file. `hatch run build` stamps it into `pyproject.toml` and `__init__.py` and increments it after a successful build. Pushing that incremented `build_number` to `main` ships a release, through two chained GitHub Actions workflows:

1. [`ci.yml`](.github/workflows/ci.yml) runs `hatch run check` on every push and PR to `main`; that's the badge at the top of this README. A second job in the same workflow runs only if the check passes. It diffs the push against the previous commit, and only if `build_number` changed does it `hatch build` the wheel and upload it as an artifact. Every push runs `hatch run check` exactly once, release or not.
2. [`publish-kodo.yml`](.github/workflows/publish-kodo.yml) runs when `ci.yml` completes. If that run failed, or produced no artifact (it wasn't a `build_number` push), it does nothing. Otherwise it downloads the artifact and publishes it to PyPI.

There's no manual "now go publish" step. Bumping the file *is* the trigger, which is a little unsettling if you think about it too hard, so it's best not to.

### Development cycle

```text
code change  →  build  →  test  →  commit  →  hatch run build  →  push to main  →  CI publishes to PyPI
```

| Command | What it does |
| --- | --- |
| `hatch run fmt` | Auto-format source with ruff. |
| `hatch run lint` | Lint source with ruff. |
| `hatch run typecheck` | Type-check with mypy. |
| `hatch run test` | Run the test suite with pytest. |
| `hatch run check` | Run fmt, lint, typecheck, and tests — no build. |
| `hatch build` | Quick wheel + sdist using the current version in `pyproject.toml`. Does **not** increment `build_number` or run checks. Use during development to verify the build. |
| `hatch run check-version` | Sync `__version__` in `__init__.py` from `pyproject.toml`. |
| `hatch run build` | Full release pipeline: stamp version, fmt, lint, typecheck, test, build, post-increment `build_number`. |

`build_number` holds the build number of the work in progress. Commit your changes *before* you run `hatch run build`, so the committed source matches the build number in the repository. Run `hatch run build` last, once the code is done, the tests are green, and everything is committed. It produces a numbered wheel, then advances `build_number` to the next iteration.

If a `kodo-vsix` checkout sits next to this repo (`../kodo-vsix`), `scripts/post_build.py` also sets its `package.json` `version` to the `py-kodo` version just built. `kodo-vsix` installs `py-kodo` from PyPI pinned to its own extension version (see `kodo-vsix/src/uv-setup.ts`), so the two must always move together. Without that checkout, the script does nothing.

The extension's upgrade check relies on this pinning. On every activation, `kodo-vsix` compares the installed `py-kodo` version with its own and upgrades it if the extension is ahead (see `maybeUpgradeKodo` in `kodo-vsix/src/uv-setup.ts`). The shared server runs out of that venv, so `kodo-vsix` first sends `server.shutdown` ([doc/WS_PROTOCOL.md §7.6g](doc/WS_PROTOCOL.md)), waits for it to exit, upgrades, and starts a fresh server; other windows reconnect on their own. A failed upgrade never blocks startup.

## Status

Early-stage. That's meant literally, not as the usual GitHub-README hedge for "basically done, but legally we have to say this."

Kōdo is on PyPI: **[`pip install py-kodo`](https://pypi.org/project/py-kodo/)**. It exists mainly so the VS Code extension has something to install. It does include a few command-line tools: `kodo-headless` runs one prompt through one agent with no UI, `kodo-harbor` runs benchmarks, and `kodo-memcheck` measures how much memory a local model really takes (see [`doc/HEADLESS.md`](doc/HEADLESS.md)). There's no interactive console mode yet. If you're a person looking for a coding assistant, install the [Kōdo extension from the VS Code Marketplace](https://marketplace.visualstudio.com/items?itemName=StanislavMorozov.vs-kodo) instead; it installs and sets up this package for you.

Guided mode, the full staged pipeline described above, is mostly untested end-to-end. So far it hasn't produced a delivery good enough to point at and say "see, this is why you'd use it." The stages run, the gates work, the checkpoints land. Nobody has yet shown that chaining all of it on a real, non-trivial project produces something worth the ceremony. That isn't fine print; it's where things stand.

The Problem Solver is in much better shape, mostly because people have actually driven it, hard and often, including on Kōdo's own codebase. Most of Kōdo is written with Claude Code (the CLI tool; different thing, confusing name overlap, sorry), and lately Kōdo has written parts of itself too. No recursive AI-slop feedback loop so far. Either that's mildly encouraging, or nobody has pushed hard enough to find out.

None of this closes the gap with a frontier hosted model, and it isn't meant to. A local 9–35B GGUF under llama.cpp won't out-plan, out-argue, or out-code Fable or any other current heavyweight, and no amount of context engineering, checkpointing, or agent choreography changes that. Kōdo can keep a small model from tripping over bad tooling on the way to whatever ceiling it has. The real wager: most engineering work doesn't need frontier-grade reasoning if the workflow around a smaller model stops wasting the reasoning it has. It's a stubborn wager, not a proven one.

v1.0 ships when Kōdo shows it can do the work, not when a feature list is done. `kodo-harbor` ([`doc/HARBOR.md`](doc/HARBOR.md)) runs real Kōdo sessions end-to-end (real server, real protocol, real tools and gates, no VS Code, no human) inside Harbor's task sandboxes, with local models under test. v1.0 ships when a battery of medium-to-high-complexity scenarios builds end-to-end in that harness with all generated tests passing: an HTTP/HTTPS server in C++ or Rust, a transactional in-memory database, a distributed-consensus NoSQL key/value store, and more. Kōdo hasn't passed that battery yet.

Current scope: backend software; green-field guided mode (in theory, see above); cloud models from Anthropic, OpenAI, Meta, Google, Alibaba, DeepSeek, Kimi, OpenRouter, and AWS Bedrock; local models on llama.cpp or DwarfStar. None of this is a reason to stop, just a reason to be upfront while the work goes on, slowly, on ordinary hardware.
