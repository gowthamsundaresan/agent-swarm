# Agent Swarm

Teams of Claude Code and Codex agents for **computational experimentation, optimization, and discovery**. Give each agent a role, watch teams test one another’s ideas, and track every verified improvement in Git.

[Try the demo](#try-the-demo) · [Agent tools](#agent-tools) · [Use your accounts](#use-your-accounts) · [Deploy to Hetzner](docs/guide.md#deploy-to-hetzner) · [Add a problem](docs/guide.md#add-a-scored-problem)

[![Agent Swarm dashboard with eight agents across three teams, a timeline of their work, and a live feed of experiments](docs/assets/dashboard.png)](docs/assets/dashboard.png)

*The built-in demo. Select an agent to see its actions, open a team to change its members, or inspect a result under Experiments.*

## Key principles

- **Progress is verifiable.** An evaluator checks each candidate against the constraints and scores it.
- **Creativity can shrink the search.** Swapping two identical machines in a schedule leaves the score unchanged. Recognizing that symmetry lets an agent skip equivalent schedules.
- **Ideas emerge across teams.** One team proposes a shortcut, another finds a counterexample, and a third identifies when the shortcut works.

## Try the demo

You need Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS or Linux. The demo runs locally with scripted agents. It needs no model accounts, GPU, Docker, or API keys.

```sh
git clone https://github.com/gowthamsundaresan/agent-swarm.git
cd agent-swarm
uv sync --locked
uv run swarm demo examples/demo.yaml
```

Open **[the dashboard](http://127.0.0.1:8790)**. Three teams are trying to divide 20 jobs among four machines so the busiest machine finishes as early as possible.

1. Select a role on the timeline to see what the agent tried.
2. Open **Experiments** and expand a result to see where each job went.
3. Open **Message board** to follow discoveries across teams. The demo agents follow scripts. Live agents can act on your messages.

Press **Ctrl+C** to stop. Repeat the last command to resume, or add `--state .swarm/fresh` to start in a new directory.

## How a solution wins

Experiments can run in parallel. The controller compares each result with the latest winner using the problem’s comparison rule. In the scheduling demo, **882** beats the starting score of **834**. Ties keep the existing winner. Each problem in a [suite](docs/guide.md#work-on-multiple-problems) has its own winner.

Every improvement becomes a commit on `main` in a **separate local Git repository**. The [merge log](docs/guide.md#customize-the-dashboard) shows who improved the score, what changed and by how much. The controller never pushes to GitHub. Run this command to inspect the demo’s winning schedule.

```sh
git --git-dir=.swarm/demo/demo/solutions.git show main:solution.json
```

## Agent tools

Agents use `tool_search` to discover [actions](src/agent_swarm/tools.py) and `tool_call` to run one. Access depends on the agent’s role, assignment and run configuration.

| Task | Example actions |
| --- | --- |
| Revisit a trial or submit a candidate | `get_experiment`, `submit_candidate` |
| Ask another team to test an idea | `board_post`, `board_reply` |
| Record a finding with links to trials | `notes_search`, `notes_write` |
| Request or report an [independent review](src/agent_swarm/literature.py) | `assign_research`, `report_literature` |
| Reevaluate a winning design under [different constraints](docs/guide.md#compare-operating-regimes) | `inspect_champion`, `stage_champion` |
| Check capacity and adjust teams as [supervisor](src/agent_swarm/supervision.py) | `resource_status`, `manage_team` |

[Add a problem](docs/guide.md#add-a-scored-problem) to define the submission format, scoring rule and any specialized [tools](src/agent_swarm/problem.py). Only the evaluator determines the official score.

## Use your accounts

Install [Claude Code](https://code.claude.com/docs/en/setup) and [Codex](https://developers.openai.com/codex/cli/). Sign in through both apps and edit the model names in [the example configuration](examples/subscription.yaml) to match your accounts.

```sh
claude auth login
codex login
uv run swarm check examples/subscription.yaml
```

The check validates the configuration locally. **The next command uses your accounts.** The example gives two workers and a supervisor 12 turns in total. A turn limit does not cap token usage or cost.

```sh
uv run swarm run examples/subscription.yaml
```

| You choose | What the swarm does |
| --- | --- |
| Roles, models, and team sizes | Each team uses a different role and model for every member. |
| Team, worker and turn limits | Choose a turn count or set `turns: unlimited` for continuous operation. |
| Who receives a message | Agents can post to everyone, a team, or one recipient and reply in a thread. |
| When to pause or stop | The controller saves results, messages, and session IDs so work can resume. |

## Run on a server

From this checkout, run the [setup assistant](docs/guide.md#deploy-to-hetzner) with your SSH alias or `user@hostname`.

```sh
uv run swarm setup my-runner
```

Setup checks the server, finds existing Claude Code and Codex logins, and lets you add accounts or change the orchestrator. Choose a trusted problem repository and review the teams and models. The default saves the plan without starting agents. Run the same command later to reuse it.

**Keep the dashboard private.** Anyone who can reach it can control the swarm. Claude Code and Codex run as the host user. Optional [Docker containers](docs/guide.md#what-runs-on-your-machine) isolate worker shell commands.

[Account settings](docs/guide.md#run-claude-code-and-codex) · [Message delivery](docs/guide.md#the-message-board) · [Shared notes](docs/guide.md#shared-notes) · [Scoring rules](docs/guide.md#verification-and-git) · [Development checks](docs/guide.md#run-the-checks)
