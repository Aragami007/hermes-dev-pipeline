---
name: hermes-auto-issue
description: Install, configure, verify, and operate hermes-runner — the zero-token local GitHub issue orchestrator with 5-hour quota pacing, isolated 1:1 worker sessions, M2M reviews, and AFK WhatsApp + GitHub Mobile control.
---

# `hermes-auto-issue` — Setup & Operations Guide

Operate the zero-token local GitHub issue orchestrator (`hermes-runner`) on Linux (`systemd --user`) or macOS (`launchd`).

## 1. Install & Profile Setup

From the repository root, run the portable installer:

```bash
./scripts/install.sh
```

What `install.sh` does (using `$HOME` and XDG directories, zero hardcoded user paths):
- Symlinks `skills/bootstrap-repo` and `skills/hermes-auto-issue` into `${XDG_CONFIG_HOME:-$HOME/.config}/agents/skills` (and `~/.gemini/config/skills` if present).
- Installs the `hermes-runner` CLI via `uv tool install -e .`.
- Creates the isolated `-p issue-runner` Hermes profile (`${HERMES_HOME:-$HOME/.hermes}/profiles/issue-runner/`) with `mcp_servers: {}`, memory disabled, no `SOUL.md`, and symlinks **only** to `tdd` and `ponytail`.
- Optionally installs the 2-minute poller (`--install-service`: `systemd --user` on Linux or `launchd` on macOS).

## 2. Verify Health (`doctor`)

```bash
hermes-runner doctor
```

Checks:
- `hermes`, `agy`, `gh`, `git`, and `uv` availability + `gh auth status`.
- Isolated `-p issue-runner` Hermes profile exists and stays minimal.
- `${XDG_CONFIG_HOME:-$HOME/.config}/hermes-runner/repos.yaml` and every registered repo's `.hermes/repo.yaml` validate cleanly.

## 3. Configure Notifications (Optional AFK WhatsApp / Mobile)

1. Pair WhatsApp once via `hermes whatsapp` (or configure Telegram/Slack/webhook).
2. In `<repo>/.hermes/repo.yaml`, set:
   ```yaml
   notifications:
     enabled: true
     provider: hermes-send
     target: whatsapp
     events: ["stage", "decision", "pr_opened", "needs_human"]
     github_progress_comment: true
   ```
3. Supported pre-LLM WhatsApp commands (0 LLM tokens):
   - `approve <repo>` — approve pending 5-hour plan and begin dispatching.
   - `replan <repo> #<N> <fast|standard|heavy>` — override an issue's tier and recompute the plan.
   - `#<N> <1|2|3>` — answer a `---DECISION_NEEDED---` pause and `--resume` the worker.
   - `pause <repo>` / `status` — pause polling or fetch a compact status snapshot.

## 4. Day-to-Day Operations

| Task | Command |
|---|---|
| Preview 5-hour combined-pool schedule | `hermes-runner plan [repo]` |
| Propose plan to WhatsApp for approval | `hermes-runner plan [repo] --propose` |
| Approve plan from CLI | `hermes-runner approve <repo>` |
| Run one poll pass manually | `hermes-runner poll` |
| Run a single issue interactively | `hermes-runner run-issue <repo-path> <issue-number>` |
| Live AFK terminal checkpoint UI | `hermes-runner watch [repo]` |
| One-shot status snapshot | `hermes-runner status` |
| Resume a paused `awaiting-human` issue | `hermes-runner decide <repo-path> <issue-number> <choice>` |

## 5. Safety & Troubleshooting

- **Tamper-proof gates:** `gates.*` and `security.*` are always read from `origin/<default_branch>`, never from the worker worktree. Push `.hermes/repo.yaml` changes to the default branch before polling.
- **Broken `main` baseline:** if `origin/<default_branch>` fails `gates.test` or `gates.lint`, dispatch is paused automatically at 0 tokens until `main` is green again.
- **`needs-human` worktrees:** failed or escalated runs preserve `.worktrees/issue-<N>` for local inspection. Fix or clean up the worktree, then swap `needs-human` back to `ready-for-agent` to retry.
