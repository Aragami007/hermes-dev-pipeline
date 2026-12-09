# Implementation Plan — Paired `/bootstrap-repo` & `hermes-runner`

> Read [AGENTS.md](../AGENTS.md) and [docs/SPEC.md](SPEC.md) first. Build test-first (`tdd`) with minimal, clean code (`ponytail`). Only 1 runtime pip dependency (`pyyaml`); Python 3.12+ stdlib for everything else.

---

## Phase 1 — `/bootstrap-repo` Skill & 0-Token Scaffolder (`Z1`, `H1–H6`, `P1–P3`)
1. Create `skills/bootstrap-repo/templates/`:
   - `AGENTS.md.tmpl` (includes Issue Tracker & 7-label table `H3`, risk-tier rubric, `to-spec` → `docs/SPEC.md` rule `H1`, skill references by name, trust `AGENTS.md`/`STATE.md` index `H5`)
   - `STATE.md.tmpl`
   - `repo.yaml.tmpl` (portable `worker.engine`, free-first 1,000 req/day OpenRouter chain, 80% 5h caps, `gates.auto_fix`, `merge_policy`, `security`, `notifications`)
   - `PROMPT.md.tmpl` (headless `tdd` seam override `H2`, `tdd`↔`ponytail` precedence `H4`, `>50 KB` read ban `S4`, fenced `---PR_SUMMARY---` `M2`, `---DECISION_NEEDED---` `D2`, low-churn `STATE.md` `T6`)
   - `agent-ticket.md.tmpl` (Matt Pocock `to-tickets` schema + optional `Risk tier`)
   - `0001-architecture.md.tmpl`, `README.md.tmpl`, `gitignore.tmpl`
2. Implement `skills/bootstrap-repo/scripts/scaffold.py`:
   - Reads a tiny 3-field JSON input (`purpose`, `module_map`, `gates`) + flags (`--with-claude-pointer`, `--no-github`, `--editorial-diagram`).
   - Renders all templates, runs `render_arch.py` (0-token Mermaid/SVG fallback), initializes git, creates GitHub repo + 7 labels (`gh`), and registers the repo in `${XDG_CONFIG_HOME:-$HOME/.config}/hermes-runner/repos.yaml` with `approval_mode: whatsapp-plan`.
3. Write `skills/bootstrap-repo/SKILL.md` (thin `writing-for-agents` steps: extract 3 fields from `docs/SPEC.md` → run `scaffold.py` → optionally delegate `--editorial-diagram` with ~10-line digest `M3` → instruct fresh `/to-tickets` session `H5`).
4. Write `skills/hermes-auto-issue/SKILL.md` (portable setup/operations skill for installing, pairing WhatsApp, running `doctor`/`plan`/`watch`).
5. Add tests in `runner/tests/test_scaffold.py` (temp dir, `--no-github`, verifies rendered files & zero hardcoded paths).

## Phase 2 — `hermes-runner` Core State, Config, GitHub & Gatekeeper (`X1–X5`, `S1–S6`, `O1`)
1. `config.py`: load global `repos.yaml` and trusted-branch `.hermes/repo.yaml` (`git show origin/<default_branch>:.hermes/repo.yaml` for `gates.*` & `security.*` — `X2`).
2. `state.py`: SQLite WAL (`busy_timeout=5000`) + `fcntl.flock` lockfile; tables for `runs`, `checkpoints` (7 stages), `usage_ledger` (rolling 5h + daily RPD), `main_health_cache`, `plans` (approval state), and `cooldowns` (per-provider/per-model 429).
3. `github.py`: `shell=False` `gh` wrapper (list issues, check trusted author/labeler `X1`, check duplicate PR `S6`, swap labels, create Draft PR, update single edited progress comment `O3`, fetch `/decide` comments `D3`, scrub secret tokens `X4`).
4. `gatekeeper.py`: skips `spec`/`epic` issues (`H1`), resolves `Blocked by: #N` (both `## Blocked by` section and inline), enforces concurrency cap, verifies `main` SHA health (`S1`), handles dead PID recovery (`S2`).
5. `worktree.py`: create/reset `.worktrees/issue-<N>` on `issue-<N>`, pre-push branch & secret glob guard (`X4`), post-merge cleanup + `state_sync.py` (`Z5`).
6. Unit tests: `test_config.py`, `test_state.py`, `test_gatekeeper.py`, `test_worktree.py`.

## Phase 3 — 3-Tier Router, Combined-Pool 5h Pacer & `RunnerAdapter`s (`B1–B4`, `P4`, `W2`, `W4`)
1. `router.py`: deterministic 0-token classifier (`fast` / `standard` / `heavy`) + free-first ordered `chain` walker respecting 80% 5h caps, OpenRouter daily RPD, and per-model 429 cooldowns.
2. `budget.py`: self-calibrating pre-run estimator from `--usage-file` history + combined-pool multi-window bin-packer (`hermes-runner plan`) + 429 auto-calibration.
3. `handoff.py`: builds ~300-token 15-line git-worktree `HANDOFF` block on 429 or `:free → paid` escalation (`W4`).
4. `adapters/`:
   - `base.py`: `RunnerAdapter` protocol (`run_once`, `resume`, `parse_usage`, `check_installed`) + `RunResult` dataclass.
   - `hermes.py`: `hermes -p issue-runner chat --oneshot --in --query-file -t ... -s ... --max-turns --run-budget --yolo --format stream-json --usage-file` (live `stream-json` turn/tool parsing into `state.py`).
   - `agy.py`, `codex.py`, `claude.py`, `custom.py`: minimal portable adapters.
5. Unit tests: `test_router.py`, `test_budget.py`, `test_handoff.py`, `test_adapters.py`.

## Phase 4 — Execution, 0-Token Auto-Fix Gates, M2M Review & AFK I/O (`T1–T8`, `M1–M2`, `W1`, `W3`, `D1–D4`, `Z2–Z4`)
1. `gates.py`: runs `gates.auto_fix` at 0 tokens before `gates.test`/`lint`/`format_check`, truncates failing output to tail 80 lines (`T7`).
2. `reviewer.py`: lockfile/asset-filtered diff (`T7`), empty/oversized diff guard (`S3`), tier-scaled `agy -p --disable-slash-commands --output-format json --json-schema` (`low` for `fast` / skip docs-only, 1× `high` for `std`, 2× parallel `high` for `heavy`), strict linear fix loop (`S5`, max 1 `--resume --max-turns 10`).
3. `executor.py`: static→dynamic `--query-file` builder (no `AGENTS.md` double-load `T4`), orchestrates `implement` → `---DECISION_NEEDED---` pause (`D2`) → `gates` (≤2 fixes, `--max-turns 8`) → `review` → `publish` / `escalate`.
4. `templates.py` + `notify.py`: 0-token Python templates for WhatsApp (`hermes send`), webhooks, GitHub live checkpoint comment, and Draft PR body (`---PR_SUMMARY---` + `Closes #N`).
5. `commands.py`: pre-LLM regex parser for `approve`, `replan`, `#N <choice>`, `pause`, `status` (`W1`, `Z3`).
6. `watch.py` + `cli.py`: pure-Python ANSI live checkpoint dashboard (`hermes-runner watch`) + all CLI subcommands (`poll`, `run-issue`, `plan`, `approve`, `decide`, `watch`, `status`, `doctor`).
7. Unit & integration tests: `test_gates.py`, `test_reviewer.py`, `test_executor.py`, `test_commands.py`, `test_cli.py`.

## Phase 5 — Packaging, Schedulers, Docs & Verification
1. Add `runner/systemd/hermes-runner.{service,timer}` (Linux) and `runner/launchd/com.hermes.runner.plist` (macOS).
2. Add portable `scripts/install.sh` (symlinks skills, installs `hermes-runner` via `uv tool install -e .`, creates minimal `-p issue-runner` Hermes profile with only `tdd` + `ponytail` symlinks, optionally installs timer).
3. Write `README.md` (with architecture overview, quickstart, and public-user guide).
4. Run full verification gates: `uv run ruff check runner/`, `uv run ruff format --check runner/`, `uv run pytest`, `uv run hermes-runner doctor`.
5. Update `STATE.md` to reflect completed implementation.
