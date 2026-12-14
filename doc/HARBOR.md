# Benchmarking Kōdo with Harbor — `kodo-harbor` and `kodo.harbor.agent`

> Status: implemented (2026-09-25); **verified end to end with real Docker on
> 2026-09-27** (§8.1). Packages: [kodo.harbor](../src/kodo/harbor/)
> (the `kodo-harbor` command) and [kodo.harbor.agent](../src/kodo/harbor/agent/)
> (the Harbor agent). Tests: `test/test_harbor_orchestrator.py`,
> `test/test_harbor_agent.py`, `test/test_headless_cloud.py`. Built on
> [HEADLESS.md](HEADLESS.md) (option A′ of [HARBOR_INTEGRATION.md](HARBOR_INTEGRATION.md)).
> Harbor pin: **0.23.0** (`kodo.harbor.HARBOR_VERSION`, and the `harbor==` dev
> dependency in `pyproject.toml` — keep them equal).

`kodo-harbor` runs a benchmark on a Kōdo agent with a chosen model and reports
the result. You pick three things:

- **a Kōdo agent** — any top-level agent: a built-in `kodo_*` one or one you
  installed under `~/.kodo/agents`;
- **a model** — a cloud model (`VENDOR/MODEL_ID`) or a local one (a
  local-registry entry, served on the host by `kodo-llama-server`);
- **a benchmark** — Harbor datasets and tasks, local task directories, or a
  named suite.

Harbor ([harborframework.com](https://harborframework.com)) does the rest:
Docker sandboxes, the tasks' own verifiers (tests, not an LLM judge),
attempts, retries and concurrency. Kōdo runs inside each task container,
autonomously, with no user.

---

## 1. Quick start

Prerequisites on the host: **Docker** (running), **uv**, and `py-kodo`.
Harbor itself is *not* installed: `kodo-harbor` runs the pinned release in a
throwaway `uv` environment.

```bash
# The one-task smoke test first: install, run and verify, end to end.
export ANTHROPIC_API_KEY=…
kodo-harbor run --model anthropic/claude-sonnet-5 --suite smoke

# Terminal-Bench 2.0, three attempts per task, against Harbor's reference agent.
kodo-harbor run --model anthropic/claude-sonnet-5 --suite terminal-bench \
  --attempts 3 --control terminus-2

# A local model (downloaded in the Kōdo extension), a 10-task sample, the Guide.
kodo-harbor run --model unsloth-qwen36-27b-q4-k-xl --agent kodo_guide \
  --suite terminal-bench-sample --control terminus-2

# One SWE-bench Verified task on an Apple Silicon Mac: its images are amd64-only (§2.3).
kodo-harbor run --model anthropic/claude-sonnet-5 --dataset swebench-verified@1.0 \
  --include django__django-15098 --platform linux/amd64

# See the plan without running anything.
kodo-harbor run --model anthropic/claude-sonnet-5 --dataset terminal-bench@2.0 \
  --include 'fix-*' --n-tasks 5 --dry-run
```

Each run prints a summary and writes it next to Harbor's results
(`jobs/<job>/kodo-summary.md`, `kodo-summary.json`). `harbor view jobs` shows
every trial, including Kōdo's trajectory.

### 1.1 One task, or a few, from a dataset

`--include` picks tasks out of a dataset by Harbor task name, exact or as a
shell-style glob. Repeat it to pick more than one.

```bash
# One Terminal-Bench 2.0 task, by name.
kodo-harbor run --model anthropic/claude-sonnet-5 \
  --dataset terminal-bench@2.0 --include regex-log

# The same task on a local model, five attempts.
kodo-harbor run --model unsloth-qwen36-27b-q4-k-xl \
  --dataset terminal-bench@2.0 --include regex-log --attempts 5

# Two named tasks plus every task matching a glob (quote the glob).
kodo-harbor run --model anthropic/claude-sonnet-5 --dataset terminal-bench@2.0 \
  --include regex-log --include sqlite-with-gcov --include 'qemu-*'

# One task, Kōdo against Harbor's reference agent on the same model.
kodo-harbor run --model anthropic/claude-sonnet-5 --dataset terminal-bench@2.0 \
  --include chess-best-move --control terminus-2

# One Harbor package task (ORG/NAME[@REF]).
kodo-harbor run --model anthropic/claude-sonnet-5 --task acme/one-task@latest

# A task downloaded to disk, so you can read (or edit) its instruction and tests first.
uvx --from harbor==0.23.0 harbor datasets download terminal-bench@2.0 -o tasks
kodo-harbor run --model anthropic/claude-sonnet-5 --path tasks/terminal-bench/regex-log
```

- **Finding task names:** `kodo-harbor list-tasks --suite NAME` or
  `--dataset NAME[@VER]` prints every task the dataset holds (§2.7). Names are
  exact: Terminal-Bench's is `regex-log`, not `regex_log`.
- **A misspelled name** isn't caught by the preflight checks or by
  `--dry-run`. Harbor rejects it when it expands the dataset, with
  `No tasks matched the filter(s) …` and five example task names. Those
  examples come from the dataset the run named, so names like
  `astropy__astropy-12907` mean the run pointed at SWE-bench Verified, not at
  the dataset the task belongs to.
- `--include` applies to **every** dataset in the run (§2.2). To filter
  datasets differently, use separate runs or a suite with per-dataset
  `task_names` (§3).

### 1.2 A whole dataset on one machine, one container at a time

Harbor gives every task its own container: each task ships its own image
(Terminal-Bench 2.0: `ghcr.io/laude-institute/terminal-bench/<task>:2.0`) and
its own verifier, so tasks can't share a container. To run a whole dataset
on a laptop, run **one trial at a time**. Only one task container exists at
any moment, and Harbor removes it after its verifier finishes and before the
next trial starts.

`--concurrency 1` does this. A local model already defaults to it, because
one llama-server serves one request at a time. A cloud model defaults to 4,
so pass the flag yourself.

```bash
# Every Terminal-Bench 2.0 task (89), local model, one container at a time.
# kodo-harbor starts the host llama-server first and stops it at the end.
kodo-harbor run --model unsloth-qwen36-27b-q4-k-xl --suite terminal-bench

# The same run, naming the dataset instead of the suite, with the Guide.
kodo-harbor run --model unsloth-qwen36-27b-q4-k-xl --agent kodo_guide \
  --dataset terminal-bench@2.0

# Every task, cloud model, one container at a time.
export ANTHROPIC_API_KEY=…
kodo-harbor run --model anthropic/claude-sonnet-5 --dataset terminal-bench@2.0 \
  --concurrency 1

# The 10-task sample first, to check the model before committing to a full run.
kodo-harbor run --model unsloth-qwen36-27b-q4-k-xl --suite terminal-bench-sample

# A whole dataset downloaded to disk (the directory holds one directory per task).
kodo-harbor run --model unsloth-qwen36-27b-q4-k-xl --path tasks/terminal-bench
```

- **Duration:** a Terminal-Bench 2.0 task gives the agent up to 15 minutes
  (`[agent] timeout_sec = 900` in its `task.toml`). Each trial also spends
  about 30 s installing Kōdo (§8), and each task's image is pulled the first
  time it runs. A sequential full run takes hours. `--timeout SEC` caps
  Kōdo's own turn below the task's limit.
- **Disk:** Harbor removes each task container after its trial, but the
  pulled task images stay in Docker's image cache. `-- --no-delete` keeps
  every container for inspection, and those containers add up over a full run.
- **Stopping:** Ctrl+C winds down the trial in progress, stops the
  llama-server, and reports the trials that finished. `kodo-harbor` waits for
  Harbor to finish winding down before it summarizes (since 2026-10-18; it
  used to kill it after 0.25 s); a second Ctrl+C kills Harbor. On Windows,
  `CTRL_BREAK_EVENT` sent to `kodo-harbor`'s process group does the same, and
  Harbor is started through a small shim (`python -c …` in Harbor's own
  environment) that turns `CTRL_BREAK_EVENT` into Ctrl+C, because Python
  otherwise exits on it at once. The hidden flag `--stop-on-stdin-close` makes
  `kodo-harbor` interrupt its own process group when its stdin closes; the
  Kōdo server uses it for a benchmark session's Stop
  ([BENCHMARK_SESSIONS.md](BENCHMARK_SESSIONS.md) §4.4). `kodo-harbor` won't reuse
  an existing job directory, so the next run needs a new `--job-name` (the
  default name is timestamped, so leaving `--job-name` off also works).
- **Several local runs in a row:** `--keep-llama` leaves the llama-server
  running, and the next run on the same model and port reuses it instead of
  loading the model again (§5, Local).

## 2. `kodo-harbor`

```
kodo-harbor run --model (VENDOR/MODEL_ID | ENTRY) [--agent kodo_problem_solver]
    (--dataset NAME[@VER] | --task ORG/NAME[@REF] | --path DIR | --suite NAME|FILE)...
    [--include GLOB]... [--exclude GLOB]... [--n-tasks N]
    [--control AGENT]... [--attempts K] [--concurrency N] [--max-retries N]
    [--thinking-level TIER] [--timeout SEC] [--platform OS/ARCH]
    [--kodo-wheel PATH | --kodo-version VERSION]
    [--jobs-dir jobs] [--job-name NAME]
    [--llama-port 8090] [--llama-bind ADDR] [--keep-llama | --llama-url URL]
    [--dry-run] [-- HARBOR_RUN_ARGS...]
kodo-harbor summarize JOB_DIR [--json]
kodo-harbor list-suites [--json]
kodo-harbor list-tasks (--suite NAME|FILE | --dataset NAME[@VER])... [--json]
kodo-harbor list-models [local|cloud] [--json]
```

Exit code: Harbor's own, or `2` when the run could not start (the message says
why).

### 2.1 What `run` checks before anything starts

A mistake fails in seconds, not on trial 400:

| Check | Failure |
|---|---|
| `--model` spelling ([HEADLESS.md](HEADLESS.md) §2) | malformed |
| cloud: the vendor is one Kōdo supports | lists the supported vendors |
| cloud: the model id is in the vendor's catalog, deprecated models included — for a cloud-catalog vendor the catalog is first refreshed with the shell's key (20 s cap; a failure only logs a warning and validation uses the cached or shipped catalog, [CLOUD_CATALOG.md](CLOUD_CATALOG.md) §8). OpenRouter and Bedrock catalogs are fetched at runtime, so any id passes | lists the known ids |
| cloud: a credential for the vendor is set in this shell | names the variables |
| local: the entry is in the host's local registry | suggests similar names |
| `--thinking-level` is one of the model's thinking tiers | lists the valid tiers and the default |
| a non-built-in `--agent`: `~/.kodo/agents` exists | |
| something to run was given; suite files are valid | |
| a `--control` other than `terminus-2` with a local model | refused (see §5) |
| `uv` is found; Docker answers `docker info` (skipped by `--dry-run`) | |

### 2.2 Choosing tasks

| Flag | Harbor entry |
|---|---|
| `--dataset terminal-bench@2.0` | a registry dataset (`name` + `version`) |
| `--dataset acme/private-bench@3` | a Harbor package dataset (`name` + `ref`) |
| `--task acme/one-task@latest` | one package task |
| `--path DIR` | a local task (the directory holds `task.toml`) or a local dataset |
| `--suite NAME\|FILE` | a suite (§3) |

All of them combine. `--include` / `--exclude` (task-name globs) and
`--n-tasks` apply to every dataset: `--include` replaces a suite's own
`task_names`, `--exclude` adds to its `exclude_task_names`, `--n-tasks`
replaces its cap.

### 2.3 Everything else

- **`--control AGENT`** (repeatable) adds a Harbor agent that runs the same
  tasks, attempts and sandbox with the same model — the control arm that turns
  a score into an effect size. `terminus-2`, Harbor's reference agent, is the
  one to use; any other Harbor agent works with a cloud model (§5).
- **`--attempts K`**: `n_attempts`. **`--concurrency N`**: trials at once;
  default 4 for a cloud model and **1 for a local one**, because one
  llama-server serves one request at a time.
- **`--max-retries N`**: Harbor retries a trial that errored. Harbor's default
  exclusions still apply (timeouts, authentication, usage limits, safety
  refusals are never retried).
- **`--timeout SEC`** bounds Kōdo's own turn. Without it, Harbor's per-task
  agent timeout governs, as it does for every other agent (§4.3).
- **`--thinking-level TIER`**: Kōdo's thinking tier for the model's family.
  Without it, a run gets the model's own default tier (`high` for the local
  Qwen-style family). `--thinking-level unlimited` runs a local Qwen-style
  model (Qwen 3.x, Gemma 4, Ornith, Laguna, Nemotron 3.5, Nanbeige) with **no
  thinking cap** ([LOCAL_INFERENCE.md](LOCAL_INFERENCE.md) §2a). An unlimited
  turn can run for many minutes, so consider `--timeout` or the task's own
  agent timeout. `run` checks the tier against the model before anything
  starts and lists the valid ones; the opening line shows the tier in effect
  (`· thinking unlimited`).
- **`--platform OS/ARCH`** (e.g. `linux/amd64`): the platform Docker builds
  or pulls every task image for. The default is Docker's own platform. Use it
  on an Apple Silicon or other arm64 host for a dataset whose images are
  amd64-only. SWE-bench's are (`swebench/sweb.eval.x86_64.*`), and without
  the flag their build fails with `no match for platform in manifest`. The
  container then runs under emulation, so turn on Docker Desktop's Rosetta
  setting and expect slower trials. The model is unaffected: a local model
  still runs natively on the host's llama-server. The flag is written to the
  job as a compose overlay (`kodo-platform.yaml`, §2.5) that sets
  `services.main.platform`, so `harbor run -c` reproduces it. A malformed
  value fails before the job directory is created.
- **`-- ARGS`**: anything after `--` goes to `harbor run` verbatim (e.g.
  `-- --debug`, `-- -y`).
- **`--dry-run`** writes the job config, prints the Harbor command, and stops:
  no Docker, no llama-server, no trials.

### 2.4 Which Kōdo the containers run

Every trial installs `py-kodo` in its container. By default that is **the
same Kōdo `kodo-harbor` was started from**:

| You run `kodo-harbor` from | Containers get |
|---|---|
| an installed release | `py-kodo==<that version>` from PyPI |
| an **editable source checkout** | a wheel built from the checkout (`uv build`) into the job directory — PyPI's release with the same number is not the code being measured |
| `--kodo-wheel PATH` | that wheel, uploaded into each container |
| `--kodo-version V` | `py-kodo==V` from PyPI |

Harbor's own process gets the same wheel or release (`uv tool run --with …`),
so the host, the adapter and the containers always run identical Kōdo.

### 2.5 What a job directory holds

Harbor's usual layout (`config.json`, `result.json`, one directory per trial)
plus `kodo-harbor`'s own **files** (Harbor removes unknown *directories* when
resuming a job, never files):

| File | What |
|---|---|
| `kodo-job.json` | the Harbor `JobConfig` — `harbor run -c` reproduces the run from it alone |
| `kodo-compose.yaml` | Linux, local model: the compose overlay that maps `host.docker.internal` |
| `kodo-platform.yaml` | `--platform`: the compose overlay that pins the task image's platform |
| `py_kodo-*.whl` | the wheel built from an editable checkout |
| `kodo-summary.md` / `.json` | the report (§6) |

Each trial's `agent/` directory holds Kōdo's outputs (§4.2).

### 2.6 Which models `--model` accepts — `list-models`

`kodo-harbor list-models` prints every `--model` value `run` can run, local
models first. `local` or `cloud` narrows it to one kind; `--json` prints
`{model, kind, description, credential, vendor, credential_env, thinking_tiers,
default_thinking_tier, control}` rows. `credential_env` lists the variables the
vendor's key is read from (preferred first), `thinking_tiers` the values
`--thinking-level` takes, and `control` whether a `terminus-2` control arm can
run the model. The Settings panel's Benchmark modal reads the same rows
through `harbor.options` ([AGENT_BUILDER.md](AGENT_BUILDER.md) §8).

```
$ kodo-harbor list-models
bartowski-ornith15-35b-a3b-bf16  installed  Ornith 1.5 35B A3B BF16 by bartowski
anthropic/claude-sonnet-5        key set    Claude Sonnet 5
openai/gpt-6.3-astra             no key     GPT-6.3 Astra
openrouter/<MODEL_ID>            no key     any model id it serves
```

- **Local:** only the entries `kodo-llama-server` can serve: an installed
  GGUF (a catalog download or a `custom_file`). A `custom_server_url` entry is
  left out, because it is not a model Kōdo launches. When nothing is
  installed, a hint goes to stderr. `credential` is `null`.
- **Cloud:** the whole catalog, each row marked by whether this shell holds
  the vendor's credential (`key set` / `no key`). That is the same check `run`
  makes (§2.1). OpenRouter and Bedrock fetch their catalogs at runtime, so
  each gets one `VENDOR/<MODEL_ID>` placeholder row.

### 2.7 Which task names a suite or dataset holds — `list-tasks`

Harbor works out a dataset's task names only when it expands the dataset at
run time. `kodo-harbor list-tasks` prints them up front, so you can pick an
`--include` name or a suite's `task_names`:

```
$ kodo-harbor list-tasks --suite terminal-bench-sample --dataset hello-world@1.0
kodo-harbor: downloading terminal-bench-sample@2.0
kodo-harbor: downloading hello-world@1.0
terminal-bench-sample@2.0 (10 tasks)
  build-cython-ext
  chess-best-move
  …
  regex-log
  sqlite-with-gcov

hello-world@1.0 (1 task)
  hello-world
```

- `--suite` and `--dataset` repeat and combine. `--json` prints
  `{source, tasks}` rows, one per dataset. The "downloading" lines go to
  stderr.
- **Every task is listed.** A suite's `task_names`, `exclude_task_names` and
  `n_tasks` are ignored, so the list is the full set a filter can pick from.
- **Downloads are temporary.** Each registry or package dataset is downloaded
  with the pinned Harbor (`harbor datasets download REF --export`) into a new
  directory under the system temp dir. That directory is deleted before the
  command returns, also after a failed download or Ctrl+C. Export mode writes
  nothing to Harbor's `~/.cache/harbor`. A local `path` dataset is read in
  place, and a suite's single `tasks` entries are listed by name under
  `tasks`, without downloading anything.
- A failed download exits `2` and shows the end of Harbor's output, e.g.
  `Dataset 'nope' (version: '1.0') not found`. Nothing is cached between
  runs, so every `list-tasks` downloads again.

## 3. Suites

A suite is a named, reusable list of Harbor datasets and tasks in one JSON
file:

```json
{
  "name": "my-slice",
  "description": "Twelve Terminal-Bench tasks sized for a 27B local model.",
  "datasets": [
    {"name": "terminal-bench", "version": "2.0",
     "task_names": ["fix-*", "sqlite-*"], "exclude_task_names": ["*-gpu"], "n_tasks": 12}
  ],
  "tasks": [{"name": "acme/one-task", "ref": "latest"}, {"path": "tasks/mine"}]
}
```

- `datasets` entries take `name`, `version`, `ref`, `path`, `task_names`,
  `exclude_task_names`, `n_tasks`; `tasks` entries take `name`, `ref`, `path`
  (Harbor's own `DatasetConfig` / `TaskConfig` fields). Each needs exactly one
  of `name` or `path`; a relative `path` is relative to the suite file.
- Built-in suites ship in `kodo/harbor/suites/`: `smoke` (hello-world, 1 task),
  `agent-basics` (one seven-step task that tests an agent's prompt, §3.1),
  `terminal-bench-sample` (10 tasks), `terminal-bench` (Terminal-Bench 2.0, 89
  tasks). Your own go in `~/.kodo/harbor/suites/*.json`; one with a built-in's
  name shadows it. `--suite` also takes a path to any suite file.
  `kodo-harbor list-suites` lists them, and `list-tasks --suite NAME` the
  tasks each one holds (§2.7).

### 3.1 `agent-basics` — does the prompt make the agent follow instructions?

`agent-basics` tests a Kōdo agent's **prompt**, not the model: seven small
tasks, each trivial for a model that follows instructions and uses its tools,
and hard to pass without doing exactly that. It is the Settings panel's
**Basics test** (one attempt, no control); the full design, the seven tasks and
their checks are [AGENT_BUILDER.md](AGENT_BUILDER.md) §5.4.

```bash
kodo-harbor run --model qwen38-9b-distill-q4 --agent acme_guide --suite agent-basics
```

- **One Harbor multi-step task** (`[[steps]]`): one container build and one
  agent install, then seven steps, each a fresh `kodo-headless` run with its
  own instruction and checker. The task ships in the wheel under
  `kodo/harbor/tasks/agent-basics/instruction-following/`.
- **Three reward keys per step:** `outcome` (the step's own result is right),
  `scope` (nothing outside the step's `tN/` directory changed), `reward`
  (both). The trial's reward is the mean over the steps, so a trial counts as
  solved only at 7/7; the report's Steps table (§6) shows which step failed.
- **The checker is blind to how the work was done:** it reads only the final
  workspace files, never a transcript or a tool name.
- **Not yet run in Docker** (no Docker on the machine that built it,
  2026-10-16). The one-time acceptance in AGENT_BUILDER §5.4.5 — Harbor's
  `oracle` agent scoring 1.0, `kodo_problem_solver` scoring 7/7 three times on
  the smallest local model, and per-step logs from Kōdo's adapter — is still
  open, and its result goes in §8.1.

## 4. The Harbor agent — `kodo.harbor.agent:KodoAgent`

`kodo-harbor` is a convenience; the agent works in any Harbor job:

```bash
harbor run -d terminal-bench@2.0 --agent-import-path kodo.harbor.agent:KodoAgent \
  -m anthropic/claude-sonnet-5 --ak agent=kodo_guide --ae ANTHROPIC_API_KEY=$ANTHROPIC_API_KEY
```

(Harbor's environment must have `py-kodo` importable: `uv tool run --from
harbor==0.23.0 --with py-kodo harbor run …`.)

### 4.1 Options (`--agent-kwarg` / `agents[].kwargs`)

`harbor agent schema kodo.harbor.agent:KodoAgent` prints these.

| kwarg | Default | Meaning |
|---|---|---|
| `agent` | `kodo_problem_solver` | the Kōdo top-level agent |
| `llama_url` | — | local model: the host llama-server as the container reaches it |
| `registry_file` | — | local model: container path of the mounted host registry |
| `thinking_level` | — | Kōdo thinking tier |
| `turn_timeout_sec` | — | Kōdo-side turn bound; omitted, Harbor's timeout governs |
| `kodo_wheel` | — | host path of a py-kodo wheel to install instead of PyPI |
| `version` | the adapter's own | py-kodo version from PyPI |
| `agents_dir` | — | host path of user agents (`~/.kodo/agents`) to install |
| `python_version` | `3.12` | the Python uv installs for Kōdo |
| `workdir` | the task's working directory | the sandbox root |

`-m` is the model: `VENDOR/MODEL_ID`, or `local/ENTRY` with `llama_url`.

### 4.2 One trial

1. **Install** (Harbor's setup phase, network open): `curl`/`git`/`tar` from the
   image's package manager if missing; uv; a standalone Python; `py-kodo` as a
   uv tool (PyPI or the uploaded wheel); Kōdo's bundled rg/fd/uv utilities, so
   the agent phase never downloads them; user agents when `agents_dir` is set.
2. **Run**: the instruction is uploaded as a file (never a shell argument), the
   task's skills are copied into `~/.kodo/skills`, and one `kodo-headless`
   turn runs in the task's working directory — autonomous, sandboxed to that
   directory, git read-only ([HEADLESS.md](HEADLESS.md) §4). A working
   directory of `/` is refused (`--ak workdir=DIR`).
3. **Outputs**, in the trial's `agent/` directory:

   | File | What |
   |---|---|
   | `instruction.md` | the instruction as given |
   | `kodo.jsonl` | every event of the run ([HEADLESS.md](HEADLESS.md) §2.1) |
   | `kodo-result.json` | the `RunResult` |
   | `kodo-session/` | the exported session log (`session.jsonl`, `subsessions/`) |
   | `trajectory.json` | ATIF-v1.7, converted from the session log |
   | `kodo-stderr.log` | the run's stderr |

4. **Context** (`populate_context_post_run`): input tokens (cache included),
   cache *reads*, output tokens and cost; `model_usage` per model; and
   `metadata.kodo` — outcome, questions asked, tool calls, sandbox denials,
   nudges, wall time, error, per-sub-agent usage, py-kodo version.

### 4.3 Failures, timeouts and classification

- **Exit codes pass through.** A non-zero `kodo-headless` exit
  (`timeout`/`runtime_error`/`startup_error`/`crashed`) becomes the trial's
  exception, and Harbor **still runs the verifier** — the run is graded on
  whatever it left, the same treatment every agent gets.
- **Only the `KODO-RESULT` line reaches Harbor's error classifier.** The event
  stream goes to `kodo.jsonl`; the exec output is the one summary line. A tool
  that printed "rate limit" or "Connection refused" can therefore never be
  mistaken for a provider failure. A missing key classifies as
  `AgentAuthenticationError` (never retried); provider errors in the final
  line use Harbor's standard patterns (so `ApiRateLimitError` is retryable).
- **Harbor's agent timeout** cancels the exec, but a process inside a container
  outlives its `docker exec`. The adapter then sends `kodo-headless` SIGTERM
  (it stops the turn, writes its result and cleans up) and waits up to 25 s
  before SIGKILL, so the verifier never runs while Kōdo is still editing.
  Tokens are recovered from the `usage` events already in `kodo.jsonl` when
  no result was written (`metadata.kodo.result_source: "partial_log"`).

### 4.4 The trajectory (ATIF)

`kodo-headless --transcript-dir` exports the session's own log — the exact
LLM-visible conversation. Each assistant message becomes one `agent` step
(`text` → message, `thinking` → reasoning, `tool_use` → tool calls, the
preceding `usage` marker → metrics); each `tool_result` becomes an
observation on the step that made the call. Every sub-agent run is embedded as
a `subagent_trajectories` entry (`trajectory_id` = the subsession id) and
referenced from the observation of the `run_subagent_*` call that spawned it.
`final_metrics` totals include the sub-agents. Compaction and error markers
become `system` steps.

## 5. Models

### Cloud

The credential variables that are set in your shell are forwarded to Kōdo's
trials **as `${NAME}` templates**; Harbor resolves them from your environment
when each trial starts, so the key is never written to the job file or the
job directory (Harbor also scrubs trial output). Only the vendor's own
variables are forwarded ([HEADLESS.md](HEADLESS.md) §2, "Credentials"). The
vendor's API host is added to the trial's agent-phase allowlist, so tasks with
a restricted network still reach the model.

A `terminus-2` control gets the same model under LiteLLM's name
(`google/…` → `gemini/…`, `kimi/…` → `moonshot/…`, `alibaba/…` →
`dashscope/…`) and key variable. Meta and Bedrock have no control mapping.
Other control agents receive `VENDOR/MODEL_ID` and the same variables.

### Local

The model runs on the host under `kodo-llama-server`, and trials attach to it
by URL ([HEADLESS.md](HEADLESS.md) §5):

- `kodo-harbor` starts it on `--llama-port` (default 8090), or reuses one
  already serving that model there, and stops only one it started
  (`--keep-llama` leaves it). A port serving another model is an error.
- **`--llama-url http://HOST:PORT` attaches** to a llama-server already
  running on this host (the Kōdo server's own, for a benchmark session,
  [BENCHMARK_SESSIONS.md](BENCHMARK_SESSIONS.md) §3) and never starts or
  stops it. Before the job directory exists it makes `kodo-headless`'s own
  attach check (the GGUF file name or alias, and the context per slot), so a
  server with another model or too small a context fails the run with exit
  code 2. Containers reach it at `http://host.docker.internal:<PORT>`. It
  can't be combined with `--llama-port`, `--llama-bind` or `--keep-llama`,
  needs a local `--model`, and refuses a loopback URL on Linux, where
  containers can't reach the host's loopback.
- **macOS / Windows (Docker Desktop):** it binds `127.0.0.1`;
  `host.docker.internal` already reaches the host's loopback.
  **Linux:** it binds the `docker0` address (usually `172.17.0.1`,
  `--llama-bind` overrides) and a compose overlay maps
  `host.docker.internal:host-gateway`.
- The host's `local-llm-registry.json` is mounted read-only, so the container
  uses the same entry, profile and context window; the attach check refuses a
  mismatched server ([HEADLESS.md](HEADLESS.md) §3).
- `host.docker.internal` is on the agent-phase allowlist. Tasks with
  `network_mode: none` cannot reach the host at all. On a task whose network
  is already public (hello-world, most of Terminal-Bench) Harbor ignores the
  extra host and prints a harmless `UserWarning: Run-specific allowlist
  host(s) ['host.docker.internal'] are ignored because the effective network
  policy is public` — once per phase.
- A `terminus-2` control runs on the host and talks to the same llama-server's
  OpenAI endpoint; its context limit is read from the server's `/props`.
  Agents that run *inside* the container (claude-code, codex, …) are refused
  as controls for a local model.

## 6. The report

`kodo-harbor summarize JOB_DIR` (and every `run`) reads each trial's
`result.json`. An **arm** is one agent on one model, e.g.
`kodo[kodo_guide] @ anthropic/claude-sonnet-5`.

- **Per arm:** trials; scored (the verifier ran); solved (reward ≥ 1); mean
  reward (an unscored trial counts 0); errors by exception type; input
  (cached) / output tokens; cost; mean agent time.
- **Kōdo arms also:** outcomes, questions asked with no user present, tool
  calls, sandbox denials, stuck-watchdog nudges, and cost per sub-agent.
- **Paired comparison:** each Kōdo arm against every other arm, over the tasks
  both ran, by mean reward per task: Kōdo better / worse / tied, with a
  two-sided exact sign-test p-value over the untied tasks. The task is the
  unit, not the attempt: attempts of one task are not independent samples.
- **Multi-step tasks:** Harbor records each step's agent run in the trial's
  `step_results` and leaves the trial-level `agent_result` empty, so tokens,
  cost, agent time, errors and Kōdo's per-run details are summed over the
  steps. Each arm with a multi-step task also gets a **Steps** table: one row
  per step, and for each reward key the step writes, `passed/runs` (or the
  mean, for scores other than 0 and 1). A step the verifier did not score
  counts as 0. Nothing in it is specific to `agent-basics`.

## 7. Design

- **Two packages, one direction.** `kodo.harbor` (the command) never imports
  `harbor`: it writes a `JobConfig` and runs Harbor through `uv tool run`.
  `kodo.harbor.agent` (the adapter) imports only `harbor` and `kodo.headless`,
  and only Harbor's process imports it. Nothing in `kodo` imports it
  ([INTERNALS.md](INTERNALS.md) §2). Harbor is a pinned **dev** dependency
  (mypy analyzes its annotated sources through `follow_untyped_imports`; the
  adapter tests build agents with Harbor's own factory).
- **The job file is the contract.** Everything `kodo-harbor` decides is in
  `kodo-job.json`; the tests validate it with Harbor's `JobConfig` and build
  every agent row with `AgentFactory`, so a Harbor upgrade that breaks the
  contract fails in the test suite.
- **Kōdo in the container, model outside** (option A′): Kōdo's tools run
  natively on the task files, exactly as a user gets them, and a local model
  keeps its full identity.

## 8. Limits

- **Docker is required.** Other Harbor environments (Modal, Daytona, …) are
  reachable with `-- --env …`, but a local model needs the host reachable from
  the sandbox, which only a local Docker gives. `kodo-harbor` looks for the
  `docker` CLI on `PATH`, then where Docker installs put it (macOS:
  `~/.docker/bin`, `/usr/local/bin`, `/opt/homebrew/bin`, `Docker.app`'s
  `Resources/bin`, OrbStack, Rancher Desktop; Linux: `~/.docker/bin`,
  `/usr/bin`, `/usr/local/bin`, `/snap/bin`; Windows: Docker Desktop's
  `resources\bin`), and puts the directory it finds first on Harbor's `PATH`.
  This matters because a process started before Docker was installed keeps its
  old `PATH`. On macOS that includes VS Code and the Kōdo server it launches,
  which read the login shell's `PATH` only at launch, and Docker Desktop's
  per-user install adds `~/.docker/bin` only to `~/.zprofile`/`~/.profile`.
- **Install cost per trial:** uv, Python and `py-kodo` (with Playwright's Python
  package) are installed in every container. It is the bulk of a short task's
  wall time (§8.1: 53 s total, 24 s of it the agent) and grows on a cold
  package cache.
- **No MCP client:** a task's MCP servers are ignored (with a warning).
- **No `resume`, no `load`/handoff.** A multi-step task runs, each step as a
  fresh `kodo-headless` run (`agent-basics` is the first such task); its first
  real run is still to confirm that each step gets its own logs (§3.1).
- **Linux containers only** (`capabilities.windows` is false).
- **Web tools** need the network in the agent phase; `read_webpage` also needs a
  Playwright browser the image lacks.
- **Bedrock** needs a pre-generated bearer token in `AWS_BEARER_TOKEN_BEDROCK`
  or `BEDROCK_API_KEY`, minted for the run's region. Nothing can refresh it
  inside a task container, so it has to outlast the job: generate one long
  enough yourself (the maximum is 12 hours, capped by your AWS session). A
  **panel Benchmark** passes the window's current token, which has at most an
  hour left, so a run longer than that fails when it expires.
- **Security-rule measurement (the `GatedEnvironment` idea) was dropped:** an
  exec-level gate never sees the commands of installed agents (they run inside
  one `exec`), sees terminus-2's commands only as `tmux send-keys`, and cannot
  tell agent commands from Harbor's setup and verifier commands — Harbor
  marks no phases on the environment.

### 8.1 Verified runs

**2026-09-27 — first real Docker run (macOS, Docker Desktop), local model:**

```bash
kodo-harbor run --model bartowski-ornith15-35b-a3b-bf16 --suite smoke
```

- Run from the editable checkout, so `kodo-harbor` built a py-kodo wheel and
  installed it in the container (§2.4); Harbor 0.23.0 ran under `uv tool run`.
- Defaults throughout: the host llama-server on `--llama-port` 8090, bound to
  loopback, reached from the container as `host.docker.internal` (§5, Local).
- hello-world: **1 trial, 0 exceptions, reward 1.000**; total runtime 53 s,
  agent time 24 s.
- Kōdo report: outcome `completed`, 2 tool calls, 0 sandbox denials, 0
  questions, 0 nudges; 3 LLM calls, 69,685 input / 274 output tokens, $0.00.
- The only noise was Harbor's allowlist `UserWarning` for a public-network task
  (§5, Local).

Before that (2026-09-25, no Docker available), the pieces were verified
separately: the adapter's command, exit codes, error classification,
SIGTERM-on-timeout and context/ATIF fill against a stand-in container; Harbor
0.23.0 loading the adapter from the built wheel (`harbor agent schema`); the job
file against Harbor's `JobConfig` and `AgentFactory`; the built-in suites
against the live registry; and a real local-model `kodo-headless` run with
`--transcript-dir` converted to ATIF.

Not yet run for real: a cloud model, a `terminus-2` control arm, a Linux host
(the `docker0` bind + compose overlay), and anything larger than `smoke`.
