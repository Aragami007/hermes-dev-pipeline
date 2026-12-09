#!/usr/bin/env bash
set -euo pipefail

# Idempotently create the 7 standard hermes-runner GitHub labels.
# Usage: setup_labels.sh [--repo owner/name]

REPO_ARGS=()
if [[ "${1:-}" == "--repo" && -n "${2:-}" ]]; then
  REPO_ARGS=(--repo "$2")
fi

create_label() {
  local name="$1"
  local color="$2"
  local desc="$3"
  gh label create "$name" --color "$color" --description "$desc" --force "${REPO_ARGS[@]}"
}

create_label "ready-for-agent" "0e8a16" "Atomic vertical slice ready for hermes-runner (never on parent specs)"
create_label "in-progress"     "fbca04" "Claimed by an active worker"
create_label "standard-risk"   "1d76db" "Default vertical slice (1 unified review call)"
create_label "high-risk"       "b60205" "Auth/security, migrations, concurrency, destructive actions, or wide refactors"
create_label "awaiting-human"  "5319e7" "Paused cleanly on ---DECISION_NEEDED--- (0 tokens while waiting)"
create_label "needs-human"     "d93f0b" "Failed, escalated, or crashed run needing manual inspection"
create_label "blocked"         "cfd3d7" "Blocked by an open Blocked by: #N dependency"
