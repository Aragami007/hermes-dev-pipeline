# Human protocol: every `needs-human` case

The runner stops and hands an issue to you in the cases below. Find yours by the message in the
Discord alert or the issue comment (`hermes-runner escalated to needs-human at <stage>: <reason>`),
then follow that row. Placeholders: `<repo>` is `owner/name`, `<path>` the local clone, `<N>` the
issue number.

## Every case: three steps

1. **Look.** `hermes-runner status` shows the stages and the reason. The worker's code is in
   `<path>/.worktrees/issue-<N>`; `git -C <path>/.worktrees/issue-<N> diff origin/main --stat`.
2. **Save the work before you requeue.** The next run force-resets that worktree. If it holds
   anything worth keeping:
   ```bash
   cd <path>/.worktrees/issue-<N>
   git add -A && git commit -m "WIP run <run> (#<N>): <why>, archived before requeue"
   tag="archive/$(date +%F)/issue-<N>-run<run>"
   git tag "$tag" && git push origin "$tag"
   ```
3. **Choose one ending.**
   - **Requeue** after fixing the cause:
     `gh issue edit <N> -R <repo> --remove-label needs-human --add-label ready-for-agent`
   - **Finish by hand**: commit in the worktree, `git push -u origin issue-<N>`, open the PR yourself.
   - **Split or rewrite** the issue into smaller tickets, then close this one.

Requeuing without changing anything repeats the same failure. Each row below says what to change.

## Budget and providers

| Message | Why | What to do |
|---|---|---|
| `did not start this issue: Issue token budget exhausted (<cap> total tokens); <used> used across earlier runs` | The issue's runs already used its whole cap. The cap counts every run, cached input included. | Decide whether it is worth more tokens. If yes, raise `quota.max_total_tokens_per_issue` in the target repo's `.hermes/repo.yaml`, **push it to `main`** (the runner reads only `origin/main`), then requeue. If no, split it or finish by hand. |
| `Issue token budget exhausted (<cap> total tokens)` at a stage | The cap ran out mid-run (implement, gate repair or review). | Same as above. The worktree holds the partial work: archive it (step 2) first. |
| `rate-limit on <provider>/<model> (no fallback)` | Every model in the tier's chain is rate-limited or cooling down. | Wait for the 5 h window (`hermes-runner plan` shows headroom), or add a fallback to `models.tiers.<tier>.chain`. Then requeue. |
| `stale model on <provider>/<model> (no fallback)` | The model is retired or unrouted. | Replace it in the chain with a verified ID (see `docs/STALE_MODELS.md`), push to `main`, requeue. |

## Implementation

| Message | Why | What to do |
|---|---|---|
| `Turn budget exhausted (x/x)` with no repair | The worker ran out of turns **without changing any file**. | The ticket is too big or unclear. Split it, or add the `heavy` label for a larger model and turn budget, then requeue. |
| `worker exited with code <n>` or another worker error | Hermes or the provider failed (auth, crash, timeout). | Run `hermes -p issue-runner doctor` and check the provider's login. Fix it, then requeue. |
| `resumed session failed (<n>)` | The worker failed after your `/decide` answer. | Read the worktree. Requeue, or finish by hand with your decision applied. |

## Scope guard

| Message | Why | What to do |
|---|---|---|
| `Diff guard tripped: <f>/<F> files, <l>/<L> changed lines` | A standard-risk change grew past the review limits. It can trip at any stage. | Usually the ticket is too broad: split it. If the size is right, add the `high-risk` label (no size limit, two reviews), then requeue. Check the diff for stray generated files first. |

## Local gates (tests, lint, format)

| Message | Why | What to do |
|---|---|---|
| `Gate \`<gate>\` failed after retries` | The repair attempts could not get `<gate>` green. | `cd` into the worktree and run the gate command from `.hermes/repo.yaml`. If the test is wrong or flaky, fix it on `main` first. If the code is close, finish by hand. |
| Repair worker error or timeout at `local_gates` | The repair session itself failed. | As for a worker error above. |
| Paid escalation failed at `local_gates` | The free model failed the gates and the paid handoff also failed. | Treat as a hard ticket: archive, then split or finish by hand. |

## Fresh review

| Message | Why | What to do |
|---|---|---|
| `<engine> unavailable: <error>` (in the review reason) | Each review engine failed. The engine's own error follows the colon. | Fix that error (login, quota, gateway), then requeue. Gates passed, so the code is usually fine. |
| `<engine> returned invalid review JSON` | The reviewer answered without the required verdict format. | Requeue once. If it repeats, change `models.review.chain`. |
| `<engine> did not report review token usage` | A budgeted review succeeded but reported no usage, so it could not be counted. | Update the engine CLI, or use an engine that reports usage. |
| `review deadline reached` | All review attempts together exceeded `models.review.timeout_seconds`. | Raise the timeout, or shrink the diff. |
| `Review failed with no resumable session` | The review found blocking issues but there is no worker session to repair them. | Read the findings in the issue comment and fix them by hand in the worktree. |
| `review repair exited with code <n>` | The repair session failed. | As for a worker error. |
| `Final gates failed after review repair (<gate>)` | The repair broke a gate. | Run the gate in the worktree and finish by hand. |
| `Final gates passed, but review repair was incomplete (...)` | Green tests do not prove the blocking finding is fixed. | Check each blocking finding in the diff yourself. If they are fixed, push and open the PR by hand. |

## Publishing

| Message | Why | What to do |
|---|---|---|
| `Blocked secret file in worktree: <file>` | A file matching `security.blocked_secret_globs` would be pushed. | **Do not push.** Delete the file from the worktree and check that no secret reached any commit (`git log -p`). Rotate the secret if it did. Then requeue. |
| `Unsafe target branch '<b>'` | The branch name is not `issue-<N>`. | Should not happen; report it as a runner bug. Do not push by hand. |

## Process and gateway

| Message | Why | What to do |
|---|---|---|
| `worker process (PID <p>) exited unexpectedly` | The runner process died mid-run (service stop, reboot, crash). | Check `journalctl --user -u hermes-runner`. Archive, then requeue. |
| `Gateway stop unconfirmed for <session>` | The runner could not confirm that a Hermes turn stopped, so it may still be running and editing. | Wait for it to stop: `hermes-runner status`, or check that the session's turn lease has cleared. If it is stuck, run `systemctl --user restart hermes-gateway` once no other turns are live. Then requeue. |

## Not `needs-human`, but still yours

| Signal | What it means | What to do |
|---|---|---|
| `awaiting-human` label, alert with a question and numbered options | The worker paused on a real decision. It costs nothing while it waits. | Reply `/decide <option>` on the issue, or run `hermes-runner decide <path> <N> <option>`. |
| `main is red at <sha>` alert (once per failing commit), `[main-red]` in `journalctl --user -u hermes-runner` | `main` fails its own tests, so nothing is dispatched for that repo. | Fix `main`. Dispatch resumes on its own. |
| `Waiting (stays queued): Hermes session <s> is still active` alert and issue comment (once) | An earlier turn still holds the worktree. The issue stays queued. | As for `Gateway stop unconfirmed`. |
| `Waiting (stays queued): No eligible provider under 80% cap` alert and issue comment (once) | Every provider for that tier is near its 5 h cap. The issue stays queued and starts when the window frees up. | Wait, or raise `quota.providers.<p>.max_uncached_tokens_per_window`. |
| Run `requeued`, comment `requeued this issue at <stage>: Gateway draining` | A Hermes update or restart was in progress. | Nothing. It retries on the next poll. |
| Issue never claimed, no message | The author or labeler is untrusted, there is an open `Blocked by: #N`, a PR already exists on `issue-<N>`, or the plan awaits approval. | Check those in that order. `hermes-runner approve <repo>` approves a pending plan. |
