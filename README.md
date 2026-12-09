# Paired `/bootstrap-repo` & `hermes-runner`

A portable, Python-first agentic coding stack that turns specs or audit findings into verified, ready-for-review PRs with minimal token burn:

1. **`/bootstrap-repo` (`skills/bootstrap-repo/`)** — 0-token template scaffolder that converts a spec or planning thread into an agent-ready GitHub repository (`AGENTS.md`, `STATE.md`, `.hermes/repo.yaml`, `.hermes/PROMPT.md`, issue template, 7 labels, architecture diagram, and `repos.yaml` registration).
2. **`hermes-runner` (`runner/`)** — zero-token local GitHub issue orchestrator (`systemd --user` on Linux / `launchd` on macOS) with isolated 1:1 worker sessions, combined-pool 5-hour quota pacing, pluggable `RunnerAdapter`s, M2M JSON reviews, and AFK WhatsApp + GitHub Mobile control.

## Architecture

```mermaid
flowchart LR
  Spec["docs/SPEC.md"] --> Bootstrap["/bootstrap-repo (scaffold.py)"]
  Bootstrap --> Repo["Agent-Ready Repo + 7 Labels"]
  Repo --> Poll["2m Poller (0 tokens)"]
  Poll --> Gatekeeper["Gatekeeper + 5h Pacer (SQLite WAL)"]
  Gatekeeper --> Worker["1:1 Isolated Worktree Worker"]
  Worker --> Gates["0-Token Auto-Fix & Gates"]
  Gates --> Review["Fresh M2M JSON Review"]
  Review --> PR["PR ready for review + AFK Alerts"]
```

- Full specification: [docs/SPEC.md](docs/SPEC.md)
- Architecture Decision Record: [docs/adr/0001-architecture.md](docs/adr/0001-architecture.md)
- Visual diagrams: [docs/final-architecture.html](docs/final-architecture.html), [docs/detailed-architecture.html](docs/detailed-architecture.html), [docs/user-journey.html](docs/user-journey.html)

## Key Properties

- **Single runtime pip dependency:** `pyyaml` only; Python 3.12+ stdlib (`sqlite3`, `fcntl`, `subprocess`, `json`, `re`, `pathlib`) for everything else.
- **0-token mechanical plumbing:** polling, `Blocked by` resolution, worktrees, `auto_fix` (`ruff format`/`--fix`), test/lint gates, PR creation (ready for review by default; a human merges), WhatsApp/GitHub templates, and pre-LLM command parsing all run in deterministic Python.
- **Free-first 5-hour combined-pool pacer:** routes `fast`/`standard`/`heavy` tiers across OpenRouter `:free` (1,000 req/day), Copilot Pro, OpenAI Codex, Antigravity Gemini, and Claude while honoring per-provider 80% 5-hour caps and ~300-token git-worktree handoffs.
- **Pluggable `RunnerAdapter`s:** supports `hermes` (default), `agy`, `codex`, `claude`, and `custom` via `worker.engine` in `.hermes/repo.yaml`.
- **Tamper-proof & secure:** `gates.*` and `security.*` are always read from `origin/<default_branch>`, all subprocesses run with `shell=False`, untrusted authors are ignored at 0 tokens, and pre-push checks block secret files and default-branch pushes.
- **AFK observability & two-way relay:** live terminal checkpoint UI (`hermes-runner watch`), one edited GitHub Mobile progress comment, WhatsApp stage alerts (`hermes send`), and 0-token `---DECISION_NEEDED---` pauses resumed via `#N 1` or `/decide 1`.

## Quickstart

### 1. Install

```bash
git clone <repo-url>
cd Skills
./scripts/install.sh --install-service
```

This symlinks `skills/bootstrap-repo` and `skills/hermes-auto-issue`, installs the `hermes-runner` CLI via `uv`, creates the isolated `-p issue-runner` Hermes profile (with only `tdd` + `ponytail` symlinks), and enables the 2-minute poller (`systemd --user` on Linux, `launchd` on macOS).

### 2. Verify your environment

```bash
hermes-runner doctor
```

### 3. Bootstrap a repository

From a project containing `docs/SPEC.md` (or after brainstorming), invoke `/bootstrap-repo` — or call the 0-token scaffolder directly:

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

Use `--no-github` for local-only bootstrapping, `--with-claude-pointer` to add a 1-line `CLAUDE.md` pointer, or `--editorial-diagram` to emit a compact graph digest for an isolated `diagram-design` subagent.

### 4. Ticket, plan, and watch

1. Start a fresh session and run `/to-tickets docs/SPEC.md` to create `ready-for-agent` issues.
2. Preview or propose the 5-hour schedule:
   ```bash
   hermes-runner plan --propose
   hermes-runner approve my-project
   ```
3. Monitor live progress:
   ```bash
   hermes-runner watch
   ```

## CLI Reference

| Command | Purpose |
|---|---|
| `hermes-runner poll` | Single poll pass across registered repos (invoked by timer) |
| `hermes-runner run-issue <repo> <issue>` | Run a single issue with live checkpoint output |
| `hermes-runner plan [repo] [--propose]` | Compute 5-hour combined-pool forecast (`--propose` sends to WhatsApp) |
| `hermes-runner approve <repo>` | Approve pending plan so polling begins dispatching |
| `hermes-runner watch [repo]` | Live ANSI terminal checkpoint dashboard |
| `hermes-runner decide <repo> <issue> <choice>` | Resume a paused `awaiting-human` session with chosen option |
| `hermes-runner status` | One-shot snapshot of progress, active workers, and blocked issues |
| `hermes-runner doctor` | Verify CLIs, auth, `-p issue-runner` profile, and YAML configs |

### Tune an existing Hermes installation

Run `bash scripts/install.sh --tune-live` on the Hermes host. This applies tighter
limits to the default profile, keeps messaging credentials on that profile, and
sets the issue worker's server-side wrap-up budget. Start a fresh Discord chat
with `/new` to pick up the new session defaults. Use `hermes-runner status` or
`hermes-runner watch` for routine progress checks.

The runner enforces the configured subprocess deadline independently. On a
shared gateway, ending a local Hermes client can leave an already admitted
turn running on the gateway. If that turn remains active, interrupt that
session from Hermes before retrying the issue. The quota calculation includes
default-profile Codex usage when the profiles share OAuth credentials and
the usage record falls entirely within the rolling window.

## Development & Verification

```bash
uv run ruff format runner/ skills/
uv run ruff check runner/ skills/
uv run pytest
```
