# Repository State Snapshot

- **Status:** Implementation complete and verified (Phases 1–6 + post-review hardening fixes).
- **Verification:** `uv run pytest` (76 passed), ruff check + format clean. 2026-12-09 audit: live pilot (`Aragami007/hermes-pilot` #1, #3) opened Draft PRs end-to-end on free/Copilot models; see [docs/STALE_MODELS.md](docs/STALE_MODELS.md).

## Completed Modules & Artifacts

- **Contracts & Docs:** [AGENTS.md](AGENTS.md), [README.md](README.md), [docs/SPEC.md](docs/SPEC.md), [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md), [docs/adr/0001-architecture.md](docs/adr/0001-architecture.md), [.hermes/repo.yaml](.hermes/repo.yaml), [.github/ISSUE_TEMPLATE/agent-ticket.md](.github/ISSUE_TEMPLATE/agent-ticket.md).
- **Skills (`skills/`):**
  - `skills/bootstrap-repo/` — `SKILL.md`, 0-token scaffolder (`scripts/scaffold.py` with `repos.yaml` `name` alignment and initial commit/push for `X2`), architecture renderer (`scripts/render_arch.py`), and all `templates/`.
  - `skills/hermes-auto-issue/` — companion setup & operations `SKILL.md`.
- **Runner (`runner/src/hermes_runner/`):**
  - Core: `config.py` (`X2` trusted-branch loading, `name`/`repo` compatibility), `state.py` (SQLite WAL + `fcntl.flock`), `github.py`, `gatekeeper.py`, `worktree.py`.
  - Scheduling & Adapters: `router.py`, `budget.py`, `handoff.py`, `adapters/` (`base.py`, `hermes.py`, `agy.py`, `codex.py`, `claude.py`, `custom.py`).
  - Execution & AFK I/O: `executor.py`, `gates.py`, `reviewer.py`, `templates.py` (`1:`/`1.`/`1)` decision parsing), `notify.py`, `commands.py`, `watch.py`, `state_sync.py` (`## Recent Merged PRs` + `## Top-Level Modules`), `cli.py` (`X2` `decide`, `P1` `HERMES_HOME`, `S1` clean baseline worktree, `D3`/`W1`/`Z3` `command` resume + `--reply`).
- **Packaging (`runner/systemd/`, `runner/launchd/`, `scripts/install.sh`):** Linux `systemd --user` + macOS `launchd` units, safe `install.sh` (`--force` guard for profile `config.yaml`, escaped `$HOME` plist substitution).
- **Tests (`runner/tests/`):** 16 test modules covering all core seams, adapters, CLI commands, templates, `state_sync`, scaffolding round-trips, and packaging safety.

## Top-Level Modules

- `docs/`
- `runner/`
- `scripts/`
- `skills/`

## Recent Merged PRs

- _None yet._
