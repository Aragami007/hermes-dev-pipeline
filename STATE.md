# Repository State Snapshot

- **Status:** Implementation complete; in live pilot on `Aragami007/ask-swift`, hardened from what the pilot found.
- **Verification:** `uv run pytest` (89 passed), ruff check + format clean.
- **Live pilot (2026-12-09):** `hermes-pilot` #1, #3 opened PRs end-to-end on free/Copilot models. `ask-swift` #28 and #26 went issue → Codex → gates → review → PR → human merge (PRs #38, #40); #27 is in progress. Model policy: [docs/STALE_MODELS.md](docs/STALE_MODELS.md).

## Pilot Fixes (2026-12-09)

- `0986650`, `3372e17`: name turn-budget exhaustion; hand out-of-turns work with a diff to the gate-repair loop.
- `5d8243f`, `7612d23`: `:free` models are paced by RPD only; fail fast on 429 in the worker profile.
- `bf75212`: local tag `hermes/resume/issue-N` makes the next run continue saved work instead of starting over.
- `6ed42e7`: book Hermes usage as this call's own uncached spend (Hermes can report gross input, and `--resume` reports running session totals). Before this, the ledger overstated Codex ~50×.
- `fd854b8`, `45d6a9d`: cap resumed workers at their own turn budget. Hermes freezes `--max-turns` at launch, so the cap reads Hermes' live `sessions.api_call_count`.
- `137ec29`: a merged PR (`MERGED`) counts as a finished `Blocked by` dependency.
- `0d7ece5`: default `merge_policy: human-review` opens PRs ready for review; a human still merges. Also fixes `hermes-runner push` (wrong keyword argument).

## Known Gaps

- **Orphaned gateway turns:** Hermes runs each turn in its gateway daemon, so killing the `hermes chat` client (deadline, turn cap, service stop) only detaches it, and the turn keeps running. Planned fix: before dispatch, refuse a worktree that still has a live `session_turn_leases` row; on stop, send `session.interrupt` from Hermes' own Python.
- **Resume after a human decision:** if it runs out of turns, the run goes to `needs-human` without passing through gate repair.
- **Routing:** dense tickets with fewer than 6 acceptance criteria stay on the free-first standard chain. Add the `heavy` label to send them to Codex.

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
