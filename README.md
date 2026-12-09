# `/bootstrap-repo` + `hermes-runner`

A portable, Python-first agentic coding stack that turns a spec into GitHub
issues, and GitHub issues into tested, reviewed PRs that are **ready for review**.
A human always merges.

| Component | Where | What it does |
|---|---|---|
| **`/bootstrap-repo`** | [`skills/bootstrap-repo/`](skills/bootstrap-repo/) | Zero-token scaffolder that turns a spec into an agent-ready repo: `AGENTS.md`, `STATE.md`, `.hermes/repo.yaml`, `.hermes/PROMPT.md`, issue template, 7 labels, architecture diagram, `repos.yaml` registration. |
| **`hermes-runner`** | [`runner/`](runner/) | Zero-token local issue orchestrator (`systemd --user` / `launchd`). It claims issues into isolated worktrees, runs one worker session per issue, gates and reviews the result, and opens the PR. |

## Architecture

[![hermes-runner architecture: GitHub issues flow through a local poller and gatekeeper into an isolated worktree, a Hermes worker session implements them, local gates and a fresh review loop repair the work, and a ready-for-review PR goes back to GitHub for a human to merge.](docs/assets/architecture.png)](docs/final-architecture.html)

1. **Poll (0 tokens).** A timer polls every 2 minutes. The gatekeeper skips untrusted authors, open `Blocked by: #N` dependencies, and parent specs. The 5-hour pacer checks each provider against its 80% cap in `state.db`.
2. **Claim.** The issue is labelled `in-progress` and checked out into `.worktrees/issue-N`. The worker gets a handoff of about 300 tokens.
3. **Implement.** One Hermes worker session (`-p issue-runner`) works through a model chain: Codex, OpenRouter `:free`, or Copilot, depending on the tier (`fast` / `standard` / `heavy`).
4. **Gate and repair.** `ruff` and `pytest` run locally at 0 tokens. New scaffolds allow one gate-repair attempt of up to four turns. A repeat of the same failure with no worktree changes ends repair on that model.

   New scaffolds set `worker.fresh_gate_repairs: true` to send the ticket and a short gate-failure handoff in a fresh session on the same worktree. Existing configs can opt in. This leaves room for the repair when the implementation conversation has filled the context window.
   With `worker.runner_owns_checks: true` and a configured test gate, the worker writes tests and the runner executes them after the edits. The worker plugin returns literal file contents, keeps edit diagnostics, and drops echoed diffs from uneventful edits.
   For an edit-only workload, pair runner-owned checks with `worker.toolsets: [file]`. The worker submits implementation and test patches together in one model turn and the runner executes the configured tests.
5. **Review.** A fresh session returns an M2M JSON verdict. Blocking findings go back to the worker.
6. **Publish.** A secret-guarded push opens the PR ready for review, and a notification goes out (`hermes send` → Discord or WhatsApp). If the worker needs a decision it pauses as `awaiting-human` until you reply.

The interactive version is [`docs/final-architecture.html`](docs/final-architecture.html).

## Key properties

- **One runtime dependency.** `pyyaml` only; everything else is the Python 3.12+ stdlib (`sqlite3`, `fcntl`, `subprocess`, `json`, `re`, `pathlib`).
- **Zero-token plumbing.** Polling, dependency resolution, worktrees, `auto_fix`, test and lint gates, PR creation, notification templates, and pre-LLM command parsing are deterministic Python.
- **Free-first quota pacing.** Tiers route across OpenRouter `:free` (1,000 requests/day), Copilot, OpenAI Codex, Antigravity Gemini, and Claude, each held under 80% of its 5-hour window.
- **Pluggable adapters.** `hermes` (default), `agy`, `codex`, `claude`, or `custom`, chosen by `worker.engine` in `.hermes/repo.yaml`.
- **Tamper-proof gates.** `gates.*` and `security.*` are read from `origin/<default_branch>`, never from the worker's worktree. Every subprocess runs with `shell=False`, and pre-push checks block secret files and pushes to the default branch.
- **Human in the loop, away from keyboard.** A live terminal dashboard (`hermes-runner watch`), one edited GitHub progress comment, stage alerts, and `---DECISION_NEEDED---` pauses you answer with `#N 1` or `/decide 1`.

## Quickstart

### 1. Install

```bash
git clone <repo-url>
cd Skills
./scripts/install.sh --install-service
```

This symlinks `skills/bootstrap-repo` and `skills/hermes-auto-issue`, installs the
`hermes-runner` CLI with `uv`, creates the isolated `-p issue-runner` Hermes profile
(with only the `tdd` and `ponytail` skills), and enables the 2-minute poller.

### 2. Check your environment

```bash
hermes-runner doctor
```

### 3. Bootstrap a repository

From a project that has `docs/SPEC.md`, invoke `/bootstrap-repo`, or call the scaffolder directly:

```bash
python3 skills/bootstrap-repo/scripts/scaffold.py \
  --target /path/to/my-project \
  --repo owner/my-project \
  --json '{
    "purpose": "Short description of my-project.",
    "module_map": [{"path": "src/app/", "description": "Core logic"}],
    "gates": {
      "auto_fix": ["uv run ruff format .", "uv run ruff check --fix ."],
      "test": "uv run pytest",
      "lint": "uv run ruff check .",
      "format_check": "uv run ruff format --check ."
    }
  }'
```

| Flag | Effect |
|---|---|
| `--no-github` | Bootstrap locally only |
| `--with-claude-pointer` | Add a one-line `CLAUDE.md` pointer |
| `--editorial-diagram` | Emit a graph digest for a `diagram-design` subagent |

### 4. Ticket, plan, and watch

```bash
# In a fresh session: create ready-for-agent issues from the spec
/to-tickets docs/SPEC.md

# Preview the 5-hour schedule, then approve it
hermes-runner plan --propose
hermes-runner approve my-project

# Follow progress live
hermes-runner watch
```

## CLI reference

| Command | Purpose |
|---|---|
| `hermes-runner poll` | One poll pass across registered repos (run by the timer) |
| `hermes-runner run-issue <repo> <issue>` | Run one issue with live checkpoint output |
| `hermes-runner plan [repo] [--propose]` | 5-hour combined-pool forecast (`--propose` sends it as a notification) |
| `hermes-runner approve <repo>` | Approve the pending plan so polling starts dispatching |
| `hermes-runner watch [repo]` | Live terminal checkpoint dashboard |
| `hermes-runner decide <repo> <issue> <choice>` | Resume an `awaiting-human` session with your choice |
| `hermes-runner status` | Snapshot of progress, active workers, and blocked issues |
| `hermes-runner push <repo> <issue>` | Commit, secret-check, and push a worktree, then open its PR |
| `hermes-runner command <text>` | Zero-token handler for chat commands such as `#N 1` |
| `hermes-runner doctor` | Check CLIs, auth, the `-p issue-runner` profile, and YAML configs |

## Operating notes

- **Merge policy.** `merge_policy: human-review` (the default) opens PRs ready for review. Set `human-draft` in `.hermes/repo.yaml` to open drafts instead. The runner never merges.
- **Tuning a live Hermes install.** Run `bash scripts/install.sh --tune-live` on the Hermes host. It tightens the default profile's limits, keeps messaging credentials on that profile, and sets the issue worker's wrap-up budget. Start a fresh Discord chat with `/new` to pick up the new defaults.
- **Stopping a run.** The runner enforces its own subprocess deadline, but on a shared gateway, ending the local Hermes client can leave an admitted turn running. If that turn stays active, interrupt the session from Hermes before retrying the issue.
- **Quota accounting.** The pacer includes default-profile Codex usage when the profiles share OAuth credentials and the usage record falls inside the rolling window.
- **Hermes provider usage.** The installer enables the profile-local usage recorder for `issue-runner`. Restart an existing worker gateway to load it. It records token counts before Hermes can discard truncated replies and reconciles them with the native usage report. The recorder stores counters and session IDs in `runner-provider-usage.db` for the profile. Requests that return without usage remain unmeasured.
- **Hermes file paths.** The worker plugin routes file-tool paths aimed at the main checkout to the active issue worktree. This keeps those edits in the directory the runner tests.
- **Per-issue token budget.** Set `quota.max_total_tokens_per_issue` in the target repository's trusted `.hermes/repo.yaml`. New scaffolds start at 1,000,000 total tokens, including cache reads and output from implementation, repair, and review attempts. The ledger keeps usage across reruns for the same issue. An omitted or null setting leaves this budget disabled. Hermes workers are monitored through the gateway session ledger. A request already in flight can overshoot the budget, and other engines may only report usage after returning. Budgeted reviews run in sequence so each attempt can account for the previous one.

## Documentation

| Doc | Contents |
|---|---|
| [`docs/SPEC.md`](docs/SPEC.md) | Full specification and invariants |
| [`docs/adr/0001-architecture.md`](docs/adr/0001-architecture.md) | Architecture Decision Record |
| [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md) | Implementation roadmap |
| [`STATE.md`](STATE.md) | Current status, pilot fixes, and known gaps |
| [`docs/NEEDS_HUMAN.md`](docs/NEEDS_HUMAN.md) | What to do for every `needs-human` and `awaiting-human` case |
| [`docs/final-architecture.html`](docs/final-architecture.html) | Current architecture diagram |
| [`docs/detailed-architecture.html`](docs/detailed-architecture.html), [`docs/user-journey.html`](docs/user-journey.html) | Original design diagrams (pre-pilot; some details, such as draft PRs, are out of date) |

## Development

```bash
uv run ruff format runner/ skills/
uv run ruff check runner/ skills/
uv run pytest
```
