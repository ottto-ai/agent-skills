#!/usr/bin/env bash
# spawn_pr_fixer.sh — spawn ONE headless repair agent for a deferred source PR.
#
# The landing owner calls this when a PR was deferred for branch repair
# (repair-requested label) and the author session is inactive or its deadline
# passed. Non-blocking: spawns the fixer detached and returns; the OWNER stays
# responsible for polling the PR (head moved + MERGEABLE + checks green) and
# re-routing it into the next batch.
#
#   spawn_pr_fixer.sh <pr-number> [evidence-note]
#
# Env knobs:
#   LANDING_FIXER_MODEL   default claude-sonnet-5
#   LANDING_FIXER_EFFORT  default high
set -uo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

PR="${1:?usage: spawn_pr_fixer.sh <pr-number> [evidence-note]}"
NOTE="${2:-see the repair-requested deferral comment on the PR}"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_GUESS="$(cd "$HERE/../../../.." && pwd)"
COMMON_DIR="$(git -C "$REPO_GUESS" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
if [ -n "$COMMON_DIR" ] && [ "$(basename "$COMMON_DIR")" = ".git" ]; then
  MAIN_ROOT="$(dirname "$COMMON_DIR")"
else
  MAIN_ROOT="$REPO_GUESS"
fi
STATE_DIR="${LANDING_LANDER_STATE_DIR:-$MAIN_ROOT/.local-state/landing-lander}"
LOG_DIR="$STATE_DIR/fixer-logs"
mkdir -p "$LOG_DIR"

command -v claude >/dev/null || { echo "spawn-pr-fixer: claude CLI not on PATH" >&2; exit 1; }

MODEL="${LANDING_FIXER_MODEL:-claude-sonnet-5}"
EFFORT="${LANDING_FIXER_EFFORT:-high}"
SESSION="$(uuidgen | tr '[:upper:]' '[:lower:]')"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
WORKSPACE="$HOME/worktrees/pr-fixer-$PR"
LOG="$LOG_DIR/fixer-$PR-$TS-$SESSION.log"

# Fresh detached worktree per fixer (removed by the fixer itself at the end;
# prune covers crashes). A stale one from a previous attempt is rebuilt.
git -C "$MAIN_ROOT" worktree remove --force "$WORKSPACE" >/dev/null 2>&1 || true
git -C "$MAIN_ROOT" worktree prune >/dev/null 2>&1 || true
git -C "$MAIN_ROOT" fetch -q origin master || true
git -C "$MAIN_ROOT" worktree add --detach "$WORKSPACE" origin/master >/dev/null 2>&1 || {
  echo "spawn-pr-fixer: could not create fixer worktree" >&2; exit 1; }

PROMPT="$(sed -e "s|__PR__|$PR|g" \
              -e "s|__NOTE__|$(printf '%s' "$NOTE" | sed 's/[|&]/ /g')|g" \
              -e "s|__WORKSPACE__|$WORKSPACE|g" \
              -e "s|__MAIN_ROOT__|$MAIN_ROOT|g" \
              "$HERE/fixer_prompt.md")"

cd "$WORKSPACE" || exit 1
printf '%s' "$PROMPT" | nohup claude -p \
  --session-id "$SESSION" \
  --model "$MODEL" \
  --effort "$EFFORT" \
  --dangerously-skip-permissions \
  -n "pr-fixer-$PR-$TS" \
  >>"$LOG" 2>&1 &
PID=$!
echo "$(date -u +%FT%TZ) spawned fixer pr=$PR session=$SESSION pid=$PID model=$MODEL log=$LOG" \
  >>"$STATE_DIR/fixer-runs.log"
echo "spawn-pr-fixer: pr=$PR session=$SESSION pid=$PID log=$LOG"
exit 0
