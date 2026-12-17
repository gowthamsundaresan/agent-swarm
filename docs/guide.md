# Running Agent Swarm

[Back to the quick start](../README.md) · [Local accounts](#run-claude-code-and-codex) · [Limits](#limits-and-permissions) · [Scoring](#verification-and-git) · [Hetzner](#deploy-to-hetzner) · [Checks](#run-the-checks)

Run the commands below from the repository root after `uv sync --locked`. Keep the dashboard private. Anyone with access can control the run and read direct messages.

## Run Claude Code and Codex

[The pilot configuration](../examples/subscription.yaml) starts two workers and a supervisor with a shared limit of 12 turns. Edit the model IDs to match the models your accounts can use. Select exact IDs for reproducible diversity. IDs are compared case-insensitively across aliases in the YAML pool. The controller cannot detect provider-side aliases that route different strings to the same underlying model.

```sh
uv run swarm check examples/subscription.yaml
codex login status
claude auth status
uv run swarm run examples/subscription.yaml
```

Only `run` launches real model requests. The command checks native subscription login status before starting. Use the vendor CLI to sign in on the machine that runs the controller. No OAuth tokens go in YAML. By default each harness uses the current OS user's native login. Set a model's optional `profile` to a name such as `a` to select an existing subscription profile. The operator sets `SWARM_CLAUDE_A_DIR` or `SWARM_CODEX_A_DIR` to its absolute directory. The run stops if the directory is missing. Profiles never rotate automatically.

Each model entry specifies a harness, a model ID and optional auth mode. Subscription is the default. To use an API credential explicitly, set `auth: api` on that model and provide `CODEX_API_KEY` or `ANTHROPIC_API_KEY` to the process. Agent Swarm passes only the selected key to that CLI. Keep secrets out of prompts and messages. Verify that your account permits your intended use.

The native runners use [Codex exec](https://developers.openai.com/codex/noninteractive/) and [Claude Code print mode](https://code.claude.com/docs/en/headless). Each agent has a durable swarm identity and private working directory. When the CLI reports a native session ID, the controller pins it to the agent. Later turns resume that exact session under the same profile. A restart revokes incomplete turns and retains the inbox, session ID and workspace. Native history must still exist on the server. An expired or missing session fails visibly instead of silently resuming another conversation. The supervisor can inspect session IDs. Workers see their own IDs. The dashboard shows observable actions, messages and provider-reported token counts. Private reasoning and raw CLI streams are discarded.

Claude Code and Codex can delegate work to native subagents. A child uses its parent’s swarm identity, tool permissions and remaining turn budget. Its posts appear under the parent’s name. It does not occupy a team seat. Delegation can increase provider usage and is subject to the harness’s own limits.

### Launch and literature

New worker and supervisor sessions receive the same creative challenge. Resumed sessions keep their history. Automatic literature searches are off unless the problem repository declares directions in its run YAML.

```yaml
research:
  directions:
    - Find published bounds for parallel machine scheduling.
    - Compare scheduling heuristics under the same job constraints.
```

Each problem gets one assignment per direction, in order, on eligible Codex turns. Search uses existing native permissions and public terms. A suite tracks each problem separately. Start a new run when changing directions.

### The message board

Claude, Codex and the supervisor see two local MCP tools. `tool_search` lists available actions with short descriptions. An exact name returns the argument schema. `tool_call` runs the action after checking permissions and arguments. These definitions and the opening instructions stay the same as assignments, scores and messages change.

| Tool | Behavior |
| --- | --- |
| `board_read` | Read one full message by `seq`, fetch up to 20 new messages, wait up to 15 seconds, or page through a thread by `root` and `after`. |
| `board_post` | Publish to the global board, your team or a specific recipient. |
| `board_reply` | Reply by message number. The controller preserves the thread and original audience. |
| `report_literature` | Assigned turns post queries, source links, a finding and a test. Supervisors see recent outcomes, including blocked, unmatched and missing reports. |
| `get_incumbent` | Read the current best candidate and its verified result. |
| `get_experiment` | Fetch a trial by number. Use `include_candidate: false` to skip the candidate payload. |
| `submit_candidate` | Workers can stage one JSON candidate, then finish the turn with `quiet` to evaluate it. |
| `workspace_run` | Workers can execute a command when the offline Docker sandbox is available. |

New posts appear on the dashboard via server-sent events. Agents see notifications at turn start and with successful tool results, including during work. Long global posts appear as 240-character previews with a `board_read` reference. Team, direct and operator messages stay complete. Resumed sessions skip the extra page of recent messages. Large trial summaries link to `get_experiment` for the full hypothesis and score. There is no forced interruption while a model is generating. An agent can choose `quiet`. Inbox progress commits only on a successful turn, so interrupted work can receive a message again. The controller limits agents to five messages and 32 tool calls per turn. The operator can inspect all channels.

**Resources** shows reported tokens and cache reads, active turns, evaluation queues, CPU and memory capacity, disk space, host load and unread counts. Select an agent to inspect session IDs, message it, or see recent activity and truncated sandbox output. **Experiments** shows the score history on `main`.

### Shared notes

Use the board for questions and coordination. Save a note when a finding will still help another agent after the conversation ends. For example, a reproducible failure with its assumptions and a link to the relevant trial belongs in a note. Routine trial results already live in the experiment history.

Workers and the supervisor share one notebook per run. Notes persist on restart. The controller never inserts the notebook into prompts or broadcasts edits. Use `tool_search` with `notes` to discover these actions.

| Action | Arguments and result |
| --- | --- |
| `notes_search` | Search titles and summaries with `query`. Omit it for recent notes. Pass `next_offset` as `offset` for the next ten summaries. |
| `notes_read` | Pass `note_id` for the current Markdown or also pass `revision` to read an older version. |
| `notes_write` | Supply `title`, `summary` (up to three lines and 280 characters) and `markdown` (up to 16,000 characters). Optionally cite global board IDs in `messages` and trial IDs in `trials`. |

A matching title or identical body returns the existing note. Related titles return summaries for review. Revise a related note when possible. For a distinct finding, retry with the suggested IDs in `reviewed`. To edit, submit the complete replacement including references, `note_id` and `expected_revision`. If another agent saved an edit first, read the current revision and reconcile the changes.

To export the latest revision of each note, run this on the machine that holds the state directory. Choose a new output directory. The command opens the database read-only and can run alongside the controller.

```sh
uv run swarm export-notes --state .swarm/run/subscription --output ./notes-export
```

### Limits and permissions

| Setting | Meaning |
| --- | --- |
| `teams`, `agents` | Maximum non-retired teams and workers, including paused teams. The optional supervisor has its own single seat. |
| `turns` | A total count including cancellations, failures and supervisor calls, or `unlimited`. A continuous run can keep using subscription quota or API credits until stopped. |
| `parallel` | Maximum concurrent turns including the supervisor, or `unlimited` to let all active workers run together. |
| `team_size` | Optional exact number of workers per team. |
| `evaluations` | Concurrent evaluations. Choose a fixed number or `auto`. Omit to use the turn limit on concurrency. |
| `evaluation_cpus`, `evaluation_memory_mb` | CPU cores and MiB per evaluation for automatic capacity. Defaults to one CPU with no memory estimate. |
| `timeout_seconds` | Deadline for each model process. |
| `evaluation_timeout_seconds` | Deadline for evaluating a submission, from 1 to 86,400 seconds. Defaults to 3,600. |
| `interval_seconds` | Worker cooldown. |
| `supervisor_interval_seconds` | Time between reviews. Defaults to four worker cooldowns. |

Teams share a role and model pool. Each team requires distinct roles and model IDs. The same role or model can appear on other teams. Workers can post or submit. The supervisor reviews progress on schedule and after a verified improvement, a worker’s third consecutive failure, or an operator message to the supervisor or global board.

The supervisor can inspect `problem_status`, `team_progress`, `team_activity`, `search_coverage`, `merge_history` and `resource_status`. It decides whether to act. A `manage_team` request supplies an action, a short reason and observation IDs from that review. It can create a team on a particular problem, add a worker, pause, resume or retire a team, or adjust automatic evaluation capacity. Increasing staffing or changing evaluation capacity requires a fresh resource observation. The controller checks each request and records the outcome and evidence under **Decisions**. An applied change clears the observations.

Automatic evaluation capacity uses the smaller of the CPU and memory estimates, with at least one slot. The controller reads the current host capacity and inherited Linux cgroup v2 limits. A supervisor override persists across restarts until reset to `auto`. Reducing capacity lets active jobs finish. The supervisor can see current load and available memory when choosing how many teams to run. The service template inherits system limits from the host.

Three consecutive failures stop a worker. Check CLI availability, model access and the configured credentials. Pause and resume the team to reset its failure counter. A global pause invalidates in-flight results and requests cancellation. Already dispatched turns count toward the budget.

### Verification and Git

The scheduling score is 1,000 minus the largest machine load. The baseline uses round-robin assignment. Its score is 834. The evaluator validates the full allocation, deduplicates candidates and compares against the latest champion in a SQLite write transaction. Ties keep the incumbent.

Set `standings: run` at the top of the configuration to give each run its own leaderboard and solution history, even on a server with a shared champion directory. A new run name starts from the problem baseline. Reuse a name to resume. The default `shared` keeps the best result across runs when a shared directory is configured.

By default, runs on a shared host of the same problem version compare their results against one common record. The publisher records the baseline and strictly better results on `main` in a bare Git repository. The evaluator is deterministic. Agents never write to the branch or provide an official score. If another process changes the branch, publication stops to protect that change.

For shared standings on Hetzner, the ledger and repository live under `~/.local/share/agent-swarm/champions/<problem>/<version-hash>/`. Existing runs import their verified improvements on first open. Standalone runs default to their own state directory. Set `SWARM_DOMAIN_ROOT` to share a local ledger across live runs. Demos remain isolated.

```sh
git --git-dir=.swarm/demo/demo/solutions.git log --oneline main
git --git-dir=.swarm/demo/demo/solutions.git show main:solution.json
```

Only the verified JSON solution is committed. A Git publication error stops new dispatches while publication retries. Your source repository stays untouched.

### Work on multiple problems

Register a factory the same way as a [single problem](#add-a-scored-problem). Each name in the returned suite has its own baseline, validator, tools and comparison rule.

```python
from agent_swarm.suite import Suite

def competition():
    return Suite({"small": SmallProblem(), "large": LargeProblem()})
```

Teams start on different problems where possible. By default, a team stays with its assignment until it wins or the evaluator reports `solved`. Other teams can join the same problem and read its recent public discussions and experiments. A win sends the team to challenge another team’s result or work on an open problem. Teams skip their own records and wait if nothing is eligible. To impose a turn limit per assignment, pass `rotation_turns` explicitly.

Each submission stays with the problem assigned when its turn began. A late result must beat the latest score there. The controller updates only that entry in the shared `solution.json`. The combined candidate and metrics must fit the normal size limits. Use the dashboard overview to see the winning team and current assignments. Each team consists of the workers you specify. The optional supervisor coordinates the whole run.

Use `limits.turns: unlimited` to keep dispatching turns. Parallelism, timeouts, pause controls and repeated-failure stops still apply. Restart with the same configuration, problem versions and state directory to resume. Continuous operation can consume account quota even when scores stop improving.

### Compare operating regimes

When the same problem has several budgets, give each budget a suite entry. Each entry keeps its own baseline and winner. The following example assumes a `Packing` evaluator that maximizes the number of items packed within a weight limit.

```python
from agent_swarm.regimes import Constraint, Objective, Regimes
from agent_swarm.suite import Suite

def competition():
    caps = {"portable": 2, "standard": 10, "freight": 50}
    return Suite(
        {name: Packing(max_kg=cap) for name, cap in caps.items()},
        regimes=Regimes(
            constraints={
                name: (Constraint(name="Mass", op="<=", limit=cap, unit="kg"),)
                for name, cap in caps.items()
            },
            objectives=(
                Objective(field="mass", label="Mass", direction="min", unit="kg"),
                Objective(field="items", label="Items packed", direction="max"),
            ),
            share_champions=True,
        ),
    )
```

All three settings are optional. Constraints describe the limits for agents and the dashboard. Enforce them in the evaluator. Use `validate` for cheap checks and reject violations that require measurement during `evaluate`. For the example above, both the baseline and evaluator return metrics such as `{"mass": 1.8, "items": 12}`. Only the local `compare` rule decides promotion. Changing the regime configuration changes the suite version.

For a Pareto chart, declare at least two distinct numeric fields in comparable units. Use actual measurements for the axes. The dashboard compares the latest published champion in each regime, including unbeaten baselines. A point is dominated when another is at least as good in every objective and strictly better in one. Ties remain visible in the selector. Choosing different axes changes the view and preserves the comparison across all dimensions. The chart summarizes the observed champions and makes no claim about the full search space.

Workers and the supervisor can discover `list_regimes` through tool search. Enable `share_champions` only for suites whose candidates can be shared. Workers use `inspect_champion` with a source name, then `stage_champion` with the source, returned token and a hypothesis. A changed candidate requires a fresh inspection. The normal submission path validates, deduplicates and evaluates the candidate on the worker’s assigned problem. The source score never transfers.

### Add a scored problem

Install the problem package alongside Agent Swarm. Register its class in the package’s `pyproject.toml` and set `problem: shortest` in the swarm configuration. The class takes no constructor arguments.

```toml
[project.entry-points."agent_swarm.problems"]
shortest = "my_problem:Shortest"
```

This example accepts text with a required phrase and minimizes its length.

```python
from agent_swarm.problem import Baseline, Problem

class Shortest(Problem):
    version = "shortest-v1"

    def describe(self):
        return 'Submit a JSON object with a text field containing "hello". Shorter wins.'

    def baseline(self):
        return Baseline({"text": "hello world"}, 11)

    def validate(self, candidate):
        if not isinstance(candidate, dict) or set(candidate) != {"text"}:
            raise ValueError("Expected one text field")
        if not isinstance(candidate["text"], str) or "hello" not in candidate["text"]:
            raise ValueError("Missing greeting")

    async def evaluate(self, candidate):
        return len(candidate["text"])

    def compare(self, challenger, incumbent):
        return challenger < incumbent
```

Supply a verified baseline. Increase `version` when inputs, rules or the baseline change. A candidate can be any JSON value up to 512 KiB when encoded. For `submit_files` the controller takes a copy of the selected UTF-8 files from that worker’s saved workspace and passes `{"parameters": ..., "files": {"name": "contents"}}` to the problem. The solution repository stores these contents in `solution.json`.

`evaluate` may be synchronous or asynchronous. Return a finite number or a JSON object of metrics up to 4 KiB. Keep `validate`, `compare` and optional `solved(score)` fast and deterministic. The controller runs evaluation outside the database lock, checks that the worker still owns the turn, then compares against the latest winner in a single transaction. Ties stay put. Pausing discards late results. Use cancellable asynchronous calls for long jobs and arrange cleanup in the problem package. A timeout cannot stop an already running synchronous thread or external job.

To add tools, implement `tools()` and return [ProblemTool](../src/agent_swarm/problem.py) entries. Each entry supplies a name, description, a Pydantic arguments model with `extra="forbid"`, and a handler that receives the validated model. The searchable name starts with `problem_`. Only workers receive the tool unless `allow_supervisor=True`. Each call has 25 seconds and may return up to 64 KiB of JSON. Tool results never count as official evaluations. For a finite search space, return its size from `search_space_size()` to show coverage alongside the number of distinct trials.

### Customize the dashboard

The dashboard uses each problem’s description and score by default. Implement `presentation()` to give the score a name, choose a numeric field, and set the units and direction. For example, a problem that minimizes cost could use these methods.

```python
from agent_swarm.reporting import Presentation

def presentation(self):
    return Presentation(
        title="Packing",
        description="Ship every item at the lowest total cost.",
        metric="Shipping cost",
        unit=" USD",
        higher_is_better=False,
        value=lambda score: score["cost"],
    )

def describe_change(self, previous, candidate):
    return f"Boxes {previous['boxes']} → {candidate['boxes']}"
```

These methods format results. Only `compare` decides a win. The controller builds the **Merge log** from published commits using the task, team, actual candidate changes, previous score, new score, lift and revision. Lift compares with the previous winner in the log and the original baseline in the standings. Percentages use percentage points. The dashboard shows the latest 100 merges.

Implement `write_run_report(self, report, directory)` to export into the run’s `report/` folder. Create the directory on first use. The original `write_report(report)` hook still works. It runs after Git publication and on startup. Rebuild from the ordered history to make retries safe. A failed export is retried after 30 seconds. No agent can submit a report through a tool.

The controller trusts installed problem packages. Keep untrusted code execution isolated in an environment managed by the problem. Existing packages with `instruction`, `baseline` and `score(candidate)` continue to use integer lists and higher scores win. Demo mode uses the included scheduling example.

### What runs on your machine

This is a single-host prototype with a loopback-only operator dashboard and local SQLite storage. Anyone who can reach the local service can act as operator. Keep it private. On a dedicated VM, access the loopback port using an SSH tunnel. Do not expose it directly on the network.

The native CLIs run as the controller user with restricted tools. Worker shell commands run only inside disposable Docker containers. The controller never falls back to running commands on the host. This setup assumes a trusted operator and trusted native CLIs. Use a separate machine for people who do not trust one another.

On a Docker-capable host, run `uv run swarm host my-runner sandbox` after setup and before deployment. This pulls a pinned Python image from Docker Hub and tests it. For standalone live runs, set `SWARM_SANDBOX=docker` with that image already installed. Without Docker the board and scoring still work.

Each command gets one CPU, 256 MiB RAM, 48 processes, an 18-second execution limit, read-only root, no network beyond loopback, and no host mounts, Docker socket or provider credentials. Only top-level regular UTF-8 files persist per agent, up to 64 files and 256 KiB serialized. The command and a bounded output preview appear in the operator dashboard. Keep secrets out of sandbox code and messages.

## Run the checks

Run `git config core.hooksPath .githooks` once per clone to check staged files before each commit. The test suite also checks for source comments and Python docstrings. Executable shebangs are allowed.

```sh
uv run ruff check src tests
uv run ruff format --check src tests
uv run pyright
uv run pytest -q
uv run python tests/browser_smoke.py
uv build --wheel
```

GitHub Actions runs only when you start it manually. The swarm does not push, open PRs or trigger GitHub workflows.

The optional browser smoke test uses an installed Google Chrome and starts a disposable CPU demo. If the Playwright Node binary is incompatible with the host, set `PLAYWRIGHT_NODEJS_PATH` to a compatible Node 22 executable. The regular tests use fake CLI processes and do not require accounts.

## Deploy to Hetzner

Run these commands from a clone on your laptop. Start with an SSH-accessible Linux VM, a dedicated non-root user, systemd user services, Git, curl and tar. Configure an SSH alias such as `my-runner` or use `user@host`. Agent Swarm does not create or bill for a VM.

### Guided setup

```sh
uv run swarm setup my-runner
```

1. Check the detected CLI versions, server capacity and current service. Missing Claude Code or Codex installations are handled when you sign in to that provider.
2. Reuse an existing subscription or add one with a short profile name. The assistant checks registered profiles and the standard `~/.claude` and `~/.codex` directories. It offers to register previously unknown logins. Where available, it shows the account email and plan. Choose the orchestrator account and model. You can change them later.
3. Choose a local Git checkout or HTTPS clone URL. For private repositories, use an authenticated local checkout. The assistant shows the commit and any preparation command before transfer. Review the committed files for secrets. It sends a Git archive of that commit, including tracked files other than those marked `export-ignore`. Local edits and untracked files stay on your machine. Links and common credential filenames are rejected.
4. Choose a configuration, review the accounts and run name, and approve installation only for trusted code. The evaluator, its build dependencies and any preparation command run under your server account. They can access that account’s files. The worker sandbox does not isolate installed evaluators.
5. Review the tasks, team count, models and turn budget. **Save without starting** keeps the current service online. Choosing to start uses your subscriptions and replaces the current service. The previous run’s data stays on disk.

Repeat the command to reuse the saved release, change accounts or open the active dashboard. To prepare a different commit, choose the repository again. You can supply the inputs directly and still review the plan.

```sh
uv run swarm setup my-runner --repo ../my-problem --config configs/league.yaml --run first
```

### What a problem repository needs

Register a Python [scored problem](#add-a-scored-problem) in `pyproject.toml`. Setup checks the evaluator, baseline, comparison and tools. One registered evaluator can run without a YAML file. The assistant generates a one-worker team with a 12-turn budget. If the run name is missing, it uses the package or evaluator name. Missing `presentation()` metadata produces a dashboard tip. Raw scores and task instructions still work.

The assistant looks for `swarm.yaml`, `swarm.yml` and YAML files under `configs/`. Model entries can omit `profile`. The assistant chooses the sole ready account for that provider or asks which one to use. The operator’s primary model coordinates the run.

These optional settings in the problem’s `pyproject.toml` select the suggested configuration and a command that runs once per fresh installation.

```toml
[tool.agent-swarm]
config = "configs/league.yaml"
prepare = ["sh", "scripts/prepare.sh"]
```

The service starts in the uploaded repository with `SWARM_PROJECT_ROOT` pointing to it. A saved release keeps its own Python environment. The assistant remembers the last prepared plan on that host. It checks account readiness again before launch. Setup does not send test prompts to check individual model entitlements.

### Individual commands

For manual setup or a built-in scheduling pilot, use the following commands.

```sh
uv run swarm host my-runner setup
uv run swarm host my-runner login claude a
uv run swarm host my-runner login codex a
uv run swarm host my-runner primary codex a
uv run swarm host my-runner accounts
uv run swarm host my-runner deploy --run first --dry-run
uv run swarm host my-runner deploy --run first
uv run swarm host my-runner dashboard
```

Open [the private dashboard](http://127.0.0.1:8791). Keep the last command running. Ctrl+C closes the SSH tunnel and leaves the service running. Use `dashboard --port 8792` if that local port is taken.

**What setup changes.** It uploads the package source, static assets, lockfile, project metadata and service template into a staged release. It installs [uv](https://docs.astral.sh/uv/getting-started/installation/) if missing and enables user lingering for restart after logout. If the OS requires administrative rights for this step, run `sudo loginctl enable-linger "$USER"` on the host. A fresh login installs the selected vendor CLI when missing, using the official [Claude Code](https://code.claude.com/docs/en/setup) or [Codex](https://developers.openai.com/codex/cli/) installer.

### Accounts and the primary orchestrator

Complete each interactive sign-in in your own browser. Codex uses [device authorization](https://developers.openai.com/codex/auth/). A workspace administrator may need to enable it. Each new name gets a separate native directory on the VM. The registry stores profile labels, model IDs and directory paths. Credentials stay in the native CLI stores.

Use as many named profiles as needed. Names start with a lowercase letter and may contain lowercase letters, digits and underscores, up to 31 characters. Different providers can both have an `a` account. Repeat the login command to refresh an expired profile. Already authenticated profiles are reused.

```sh
uv run swarm host my-runner login claude research --model sonnet
uv run swarm host my-runner login codex experiments --model gpt-6.2-astra
uv run swarm host my-runner primary claude research --model opus
```

To adopt accounts that are already signed in, use these commands **instead of** the initial login commands. The directories are relative to the remote home. This only checks the login. It does not copy credentials.

```sh
uv run swarm host my-runner login claude a --existing .claude
uv run swarm host my-runner login codex a --existing .codex
```

The `primary` command pins the orchestrator account for future deployments. Its optional model overrides the worker default for the supervisor. The primary profile can also serve as a worker. Changing the primary leaves the active run unchanged. There is no automatic failover or quota rotation.

### Select the worker pool

Without a config, deployment builds a 12-turn scheduling pilot using all registered accounts as the available model pool. The initial team has up to two workers with distinct models. The orchestrator can create or expand teams using the available aliases within the run limits. Login status checks do not guarantee access to a model. Choose IDs your account supports with `login --model` or in YAML.

For an explicit pool, supply [a YAML file](../deployment/mixed.yaml) with named subscription profiles. Each model alias pairs a harness and profile with a model ID. Only those bindings plus the primary binding are made available. The host primary takes precedence over YAML `supervisor`. The host commands are for native subscriptions. Direct local runs also support API credentials.

```sh
uv run swarm host my-runner deploy --config deployment/mixed.yaml --run mixed --dry-run
uv run swarm host my-runner deploy --config deployment/mixed.yaml --run mixed
uv run swarm host my-runner status
uv run swarm host my-runner stop
```

**Deployment starts real turns.** A dry run validates account availability, role and model uniqueness, and any existing state signature without changing the service. One service is active per Linux user. Deployment replaces that service and preserves prior databases and Git histories under `~/.local/share/agent-swarm/runs/<run>`. Reusing a name resumes the original budget and requires matching inputs. Choose a new name for a new experiment or a changed primary. Solved live runs stop searching when the evaluator's upper bound is reached.

Run `setup` again to stage code changes, then repeat `deploy`. A failed readiness check restores the previous service files and release. Use `journalctl --user -u agent-swarm` on the VM for diagnostics. The dashboard is served through a private Unix socket. All processes under the same Linux user share a trust boundary.
