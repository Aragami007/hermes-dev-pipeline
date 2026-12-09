# Skills — Paired `/bootstrap-repo` & `hermes-runner` Repository

Portable, Python-first agentic coding stack uniting `/bootstrap-repo` (template-driven repo scaffolding) and `hermes-runner` (zero-token local GitHub issue orchestrator with 5-hour combined-pool quota pacing, pluggable `RunnerAdapter`s, M2M reviews, and AFK WhatsApp + GitHub Mobile control).

## Module Map

- `skills/bootstrap-repo/` — Portable `Agent Skills` package (`SKILL.md`, `scripts/scaffold.py`, `scripts/render_arch.py`, `templates/`).
- `skills/hermes-auto-issue/` — Companion setup/operations skill for installing & configuring the runner.
- `runner/src/hermes_runner/` — Python 3.12+ package (`pyyaml` only runtime dep):
  - `cli.py`, `config.py`, `state.py` — CLI entrypoints, YAML loaders, SQLite WAL + `fcntl.flock` ledger.
  - `github.py`, `gatekeeper.py`, `worktree.py` — 0-token `gh` wrapper, trust/deps/spec-skip gate, isolated worktrees.
  - `router.py`, `budget.py`, `handoff.py` — 3-tier complexity router, free-first 5h/1k-RPD pool pacer, ~300-tok handoff builder.
  - `adapters/` — `base.py` (`RunnerAdapter` protocol) + `hermes.py`, `agy.py`, `codex.py`, `claude.py`, `custom.py`.
  - `executor.py`, `gates.py`, `reviewer.py` — 1:1 execution, 0-token `auto_fix` + gates, tier-scaled M2M JSON review.
  - `templates.py`, `notify.py`, `commands.py`, `watch.py`, `state_sync.py` — 0-token WA/GitHub formatting, pre-LLM WA command parser, live ANSI checkpoint UI, post-merge `STATE.md` sync.
- `runner/tests/` — Unit & integration tests (mocked `git`/`gh`/agent CLIs).
- `scripts/install.sh` — Portable installer (symlinks skills, installs CLI via `uv`, configures `-p issue-runner` profile + `systemd --user` / `launchd`).

## Verification Commands

- Auto-fix: `uv run ruff format runner/ && uv run ruff check --fix runner/`
- Lint & format check: `uv run ruff check runner/ && uv run ruff format --check runner/`
- Tests: `uv run pytest`
- Doctor: `uv run hermes-runner doctor`

## Hard Invariants

- **Single runtime pip dependency:** `pyyaml` only; use Python 3.12+ stdlib (`sqlite3`, `fcntl`, `subprocess`, `json`, `re`, `pathlib`) for everything else.
- **Zero hardcoded user paths or OS lock-in:** use `$HOME`, XDG dirs, and relative paths (`P1–P4`).
- **Zero shell injection:** always `subprocess.run([...], shell=False)` with list arguments and `--query-file` (`X3`).
- **Tamper-proof gates:** always read `gates.*` and `security.*` from trusted `origin/<default_branch>`, never from the worker worktree (`X2`).
- **Zero upstream plugin forks:** never modify `~/.gemini/config/plugins/`; keep all handoff rules inside repo templates & runner code (`H1–H6`).
- **Single-source `AGENTS.md`:** no `CLAUDE.md` or `GEMINI.md` in this repo.

## Issue Tracker & Labels (GitHub via `gh`)

| Label | Role |
|---|---|
| `ready-for-agent` | Atomic vertical slice ready for `hermes-runner` (never on parent specs) |
| `in-progress` | Claimed by active worker |
| `standard-risk` | Default vertical slice (1 unified review call) |
| `high-risk` | Auth/security, migrations, concurrency, destructive/external actions, or wide refactors (2 parallel review calls) |
| `awaiting-human` | Paused cleanly on `---DECISION_NEEDED---` (0 tokens while waiting) |
| `needs-human` | Failed / escalated / crashed run needing manual inspection |
| `blocked` | Blocked by open `Blocked by: #N` dependency |

## Disclosed Docs & Skills

- Architecture spec (all invariants `T1–T8`, `H1–H6`, `M1–M4`, `S1–S7`, `P1–P4`, `X1–X5`, `O1–O4`, `D1–D4`, `B1–B4`, `W1–W4`, `Z1–Z5`): [docs/SPEC.md](docs/SPEC.md)
- Implementation roadmap for fresh sessions: [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md)
- Architecture Decision Record: [docs/adr/0001-architecture.md](docs/adr/0001-architecture.md)
- Living state snapshot: [STATE.md](STATE.md)
- Human protocol for every `needs-human` case: [docs/NEEDS_HUMAN.md](docs/NEEDS_HUMAN.md)
- Stale/unavailable model IDs (never put these in a chain; Copilot `auto` is dead): [docs/STALE_MODELS.md](docs/STALE_MODELS.md)
- Diagrams: [docs/final-architecture.html](docs/final-architecture.html), [docs/detailed-architecture.html](docs/detailed-architecture.html), [docs/user-journey.html](docs/user-journey.html)
- Workstation skills (referenced by name, never copied): `tdd`, `ponytail`, `ponytail-review`, `ponytail-audit`, `code-review`, `pr`, `to-spec`, `to-tickets`, `writing-for-agents`, `diagram-design`.
