#!/usr/bin/env bash
# ensure_landing_owner.sh — keep exactly ONE landing owner agent on duty.
#
# Designed for launchd (StartInterval ~300s, one instance per label): each tick it
# checks the owner lease and either exits (live owner / nothing to do), clears a
# stale lease, or spawns a fresh owner via run_landing_owner.sh and WAITS for it,
# so the next tick after an owner dies revives one within ~5 minutes.
#
# Spawn conditions (any):
#   * work exists: ready-for-agent / ready-to-land sources, open batch-land
#     integration PRs (they need queue/merge/deploy/closeout watching), or
#     repair-requested PRs that may need a fixer / re-entry, or
#   * a wake file was touched: <state>/owner-wake, or
#   * the lease is stale and work exists (spawn with takeover).
#
# Kill switches:
#   * file <state>/owner-disabled            -> never spawn (operator hold)
#   * repo variable LANDING_AGENT_OWNS_QUEUE != 1 -> never spawn (owner mode off)
set -uo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_GUESS="$(cd "$HERE/../../../.." && pwd)"
COMMON_DIR="$(git -C "$REPO_GUESS" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
if [ -n "$COMMON_DIR" ] && [ "$(basename "$COMMON_DIR")" = ".git" ]; then
  MAIN_ROOT="$(dirname "$COMMON_DIR")"
else
  MAIN_ROOT="$REPO_GUESS"
fi
GUARD="$MAIN_ROOT/.agents/skills/landing-lander/scripts/landing_owner_guard.py"
RUNNER="$MAIN_ROOT/.agents/skills/landing-lander/scripts/run_landing_owner.sh"
STATE_DIR="${LANDING_LANDER_STATE_DIR:-$MAIN_ROOT/.local-state/landing-lander}"
mkdir -p "$STATE_DIR"
TICK_LOG="$STATE_DIR/ensure.log"

log() { echo "$(date -u +%FT%TZ) $*" >>"$TICK_LOG"; }

# Janitor: reap the lander's OWN kill-orphaned batch-land scratch worktrees.
# batch_land removes its scratch on clean exit, but a SIGKILL/crash/sleep skips
# that cleanup, leaving batch-land/integration-* scratch worktrees behind. They
# accumulate and degrade `wt list` (load-bearing for the whole landing flow).
# Only touch the lander's own paths (main checkout .local-state + the owner
# workspace), and only dirs older than 6h (mtime) — an active batch_land scratch
# is minutes old, so this never races a live run. Codex-nested scratches are out
# of scope (their own sessions/wt tooling reap them).
prune_stale_scratch_worktrees() {
  local n=0 d
  for base in "$MAIN_ROOT/.local-state/batch-land/worktrees" \
              "$HOME/worktrees/landing-owner-workspace/.local-state/batch-land/worktrees"; do
    [ -d "$base" ] || continue
    while IFS= read -r d; do
      [ -n "$d" ] || continue
      # First try a clean worktree removal (registered scratch); then rm -rf any
      # leftover dir (an unregistered scratch whose registration was already
      # pruned but whose files remain). rm is safe: $d is strictly a
      # <base>/<timestamp> scratch dir under batch-land/worktrees.
      git -C "$MAIN_ROOT" worktree remove --force "$d" >/dev/null 2>&1
      case "$d" in */batch-land/worktrees/*) [ -e "$d" ] && rm -rf "$d";; esac
      [ -e "$d" ] || n=$((n+1))
    done < <(find "$base" -mindepth 1 -maxdepth 1 -type d -mmin +360 2>/dev/null)
  done
  [ "$n" -gt 0 ] && { git -C "$MAIN_ROOT" worktree prune >/dev/null 2>&1; log "janitor: reaped $n stale batch-land scratch worktree(s)"; }
  return 0
}
prune_stale_scratch_worktrees

if [ -f "$STATE_DIR/owner-disabled" ]; then
  log "hold: owner-disabled file present"
  exit 0
fi

VERDICT="$(python3 "$GUARD" --repo-root "$MAIN_ROOT" --json status 2>/dev/null \
  | python3 -c 'import json,sys; print((json.load(sys.stdin) or {}).get("verdict",""))' 2>/dev/null || true)"

case "$VERDICT" in
  live|live_wait)
    log "ok: live owner ($VERDICT)"
    exit 0
    ;;
esac

# gh context: run from the main checkout so repo resolution works.
cd "$MAIN_ROOT" || exit 0
if ! command -v gh >/dev/null; then
  log "skip: gh not available"
  exit 0
fi
OWNER_FLAG="$(gh variable get LANDING_AGENT_OWNS_QUEUE 2>/dev/null || true)"
if [ "$OWNER_FLAG" != "1" ]; then
  log "hold: LANDING_AGENT_OWNS_QUEUE=$OWNER_FLAG (owner mode off or unreadable)"
  exit 0
fi

# SOURCE intake only: exclude integration branches so an integration that still
# carries ready-for-agent (old-guidance owner / pre-split) is not counted as a
# waiting source — it is counted once as INTEG below.
READY="$(gh pr list --label ready-for-agent --state open --limit 100 --json headRefName \
  --jq '[.[]|select((.headRefName|startswith("batch-land/"))or(.headRefName|startswith("landing-agent/"))|not)]|length' 2>/dev/null || echo 0)"
LEGACY="$(gh pr list --label ready-to-land --state open --json number --jq 'length' 2>/dev/null || echo 0)"
INTEG="$(gh pr list --state open --limit 100 --json headRefName \
  --jq '[.[]|select(.headRefName|startswith("batch-land/"))]|length' 2>/dev/null || echo 0)"
# Deferred repairs are owner-owned work too: an owner must be on duty to drive
# fixers and re-route repaired PRs, even when nothing else is ready. Operator
# holds are explicitly NOT work: they wait for a human policy/trust decision and
# should not respawn no-op owners.
REPAIR="$(gh pr list --label repair-requested --state open --json number --jq 'length' 2>/dev/null || echo 0)"
HOLD="$(gh pr list --label operator-hold --state open --json number --jq 'length' 2>/dev/null || echo 0)"

# Alert the OPERATOR (macOS notification + optional Slack) the first time each
# PR enters operator-hold — a hold is by definition "waiting on the operator", and a
# label that nobody notices is a silent stall. Deterministic here (every tick,
# diff vs known set) rather than trusting agents to remember to notify. Repeat
# reminder daily (~at most once per 24h per PR) while the hold persists.
# Slack destination: env wins; otherwise the Keychain item
# `YOUR_SLACK_WEBHOOK_KEYCHAIN_SERVICE` (store once with:
#   security add-generic-password -a "$USER" -s YOUR_SLACK_WEBHOOK_KEYCHAIN_SERVICE -w '<url>')
SLACK_WEBHOOK="${LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL:-$(security find-generic-password -s YOUR_SLACK_WEBHOOK_KEYCHAIN_SERVICE -w 2>/dev/null || true)}"
notify_operator() {
  local msg="$1" pr="${2:-}"
  echo "$(date -u +%FT%TZ) ALERT $msg" >>"$TICK_LOG"
  # Banner + sound (transient; leaves a Notification Center trail).
  osascript -e "display notification \"$msg\" with title \"Landing Owner — waiting on you\" sound name \"Glass\"" \
    >/dev/null 2>&1 || true
  # PERSISTENT floating dialog — stays on screen until the operator clicks.
  # Detached so the ensure tick never blocks on it. "Approve & Land" IS the
  # approval surface: it records the decision on the PR (comment), atomically
  # swaps operator-hold -> ready-for-agent, and wakes an owner — the durable
  # state lives on the PR, so whichever owner spawns next continues the work
  # (owners are ephemeral by design; there is no session to resume).
  if [ -n "$pr" ]; then
    local url="https://github.com/<your-org>/<your-repo>/pull/$pr"
    local gh_bin; gh_bin="$(command -v gh)"
    ( nohup osascript \
        -e "set r to display dialog \"$msg\" with title \"Landing Owner — waiting on you\" buttons {\"Approve & Land\", \"Open PR #$pr\", \"Dismiss\"} default button 3 with icon caution" \
        -e "if button returned of r starts with \"Open\" then do shell script \"open $url\"" \
        -e "if button returned of r starts with \"Approve\" then do shell script \"$gh_bin pr comment $pr --body 'Operator approved via hold dialog (operator); returning to owner intake.' >/dev/null 2>&1; $gh_bin pr edit $pr --add-label ready-for-agent --remove-label operator-hold >/dev/null 2>&1; /usr/bin/touch $STATE_DIR/owner-wake; exit 0\"" \
        -e "if button returned of r starts with \"Approve\" then display notification \"PR #$pr approved — returned to owner intake; an owner spawns within ~5 min\" with title \"Landing Owner\"" \
        >/dev/null 2>&1 & ) || true
  fi
  if [ -n "$SLACK_WEBHOOK" ]; then
    if [ -n "$pr" ]; then
      # Block Kit: an "Open PR" button (URL buttons work in plain incoming
      # webhooks) + the approval paths. TRUE approve-in-Slack execution would
      # need an interactivity endpoint / Socket Mode listener; the one-comment
      # `/approve` on the PR (operator-approve.yml) is the from-anywhere path.
      curl -fsS -m 10 -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"landing-owner: $msg\",\"blocks\":[{\"type\":\"section\",\"text\":{\"type\":\"mrkdwn\",\"text\":\"*landing-owner:* $msg\"}},{\"type\":\"actions\",\"elements\":[{\"type\":\"button\",\"style\":\"primary\",\"text\":{\"type\":\"plain_text\",\"text\":\"Open PR #$pr\"},\"url\":\"$url\"}]},{\"type\":\"context\",\"elements\":[{\"type\":\"mrkdwn\",\"text\":\"Approve: comment \`/approve\` on the PR (works from phone) · click *Approve & Land* on the Mac dialog · or \`gh pr edit $pr --add-label ready-for-agent --remove-label operator-hold\`\"}]}]}" \
        "$SLACK_WEBHOOK" >/dev/null 2>&1 || true
    else
      curl -fsS -m 10 -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"landing-owner: $msg\"}" \
        "$SLACK_WEBHOOK" >/dev/null 2>&1 || true
    fi
  fi
}
HOLD_SEEN="$STATE_DIR/operator-holds-seen.txt"   # lines: <pr> <epoch-last-alerted>
if [ "${HOLD:-0}" -gt 0 ]; then
  now_epoch=$(date +%s)
  gh pr list --label operator-hold --state open --limit 50 --json number,title \
    --jq '.[]|"\(.number)\t\(.title)"' 2>/dev/null | while IFS=$'\t' read -r prn title; do
    [ -n "$prn" ] || continue
    title="${title//\"/}"; title="${title//\\/}"   # keep notification/Slack JSON well-formed
    last=$(awk -v p="$prn" '$1==p{print $2}' "$HOLD_SEEN" 2>/dev/null | tail -1)
    if [ -z "$last" ] || [ $((now_epoch - last)) -ge 86400 ]; then
      notify_operator "PR #$prn needs YOUR decision (operator-hold): ${title:0:80}" "$prn"
      { grep -v "^$prn " "$HOLD_SEEN" 2>/dev/null; echo "$prn $now_epoch"; } > "$HOLD_SEEN.tmp" \
        && mv "$HOLD_SEEN.tmp" "$HOLD_SEEN"
    fi
  done
else
  # No holds -> clear the seen-set so a future re-hold of the same PR re-alerts.
  rm -f "$HOLD_SEEN" 2>/dev/null
fi

WAKE=0
if [ -f "$STATE_DIR/owner-wake" ]; then WAKE=1; rm -f "$STATE_DIR/owner-wake"; fi
WORK=$((READY + LEGACY + INTEG + REPAIR))

if [ "$WORK" -eq 0 ] && [ "$WAKE" -eq 0 ]; then
  case "$VERDICT" in
    stale|stale_dead_pid)
      python3 "$GUARD" --repo-root "$MAIN_ROOT" --json release \
        --agent-id ensure --force --end-reason "stale owner cleared by ensure (queue idle)" \
        >/dev/null 2>&1 || true
      log "cleared stale lease (verdict=$VERDICT, queue idle)"
      ;;
    *)
      log "idle: no work (ready=$READY legacy=$LEGACY integrations=$INTEG repairs=$REPAIR holds=$HOLD)"
      ;;
  esac
  exit 0
fi

TAKEOVER=0
case "$VERDICT" in stale|stale_dead_pid) TAKEOVER=1 ;; esac
log "spawn: work ready=$READY legacy=$LEGACY integrations=$INTEG repairs=$REPAIR holds=$HOLD wake=$WAKE verdict=$VERDICT takeover=$TAKEOVER"

LANDING_OWNER_RUNNER_KIND=launchd-ensure LANDING_OWNER_TAKEOVER="$TAKEOVER" \
  bash "$RUNNER" >>"$TICK_LOG" 2>&1
log "runner finished rc=$?"
exit 0
