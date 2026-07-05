#!/usr/bin/env bash
# run_landing_owner.sh — spawn ONE headless Claude Code session as the landing
# owner agent, guarded by the host-global owner lease (landing_owner_guard.py).
#
# Claim-before-spawn makes double-spawn impossible: whoever loses the lease claim
# exits without starting an agent. The runner then WAITS for the agent process and
# releases the lease on exit, so launchd's one-instance-per-label semantics give a
# natural "revive within one ensure tick" loop.
#
# Env knobs (all optional):
#   LANDING_OWNER_MODEL           default claude-opus-4-8
#   LANDING_OWNER_EFFORT          default high        (medium|high|xhigh)
#   LANDING_OWNER_FALLBACK_MODEL  default claude-sonnet-5
#   LANDING_OWNER_BUDGET_USD      default 25          (per owner session)
#   LANDING_OWNER_WORKSPACE       default ~/worktrees/landing-owner-workspace
#   LANDING_OWNER_RUNNER_KIND     default manual      (launchd-ensure sets its own)
#   LANDING_OWNER_TAKEOVER=1      pass --takeover on claim (adopt a STALE lease)
#
# Exit codes: 0 spawned+finished or stood down cleanly; 1 setup failure.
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
STATE_DIR="${LANDING_LANDER_STATE_DIR:-$MAIN_ROOT/.local-state/landing-lander}"
LOG_DIR="$STATE_DIR/agent-logs"
mkdir -p "$LOG_DIR"

MODEL="${LANDING_OWNER_MODEL:-claude-opus-4-8}"
EFFORT="${LANDING_OWNER_EFFORT:-high}"
FALLBACK="${LANDING_OWNER_FALLBACK_MODEL:-claude-sonnet-5}"
WORKSPACE="${LANDING_OWNER_WORKSPACE:-$HOME/worktrees/landing-owner-workspace}"
RUNNER_KIND="${LANDING_OWNER_RUNNER_KIND:-manual}"
# Codex fallback: when the Claude spawn fails FAST (auth/quota/plan exhausted),
# hand the SAME lease to a Codex owner so the queue never stalls on one vendor.
CODEX_MODEL="${LANDING_OWNER_CODEX_MODEL:-gpt-5.5}"
CODEX_EFFORT="${LANDING_OWNER_CODEX_EFFORT:-high}"
FALLBACK_WINDOW_S="${LANDING_OWNER_FALLBACK_WINDOW_S:-180}"

# --- process-group detach (chain-spawn survival) ------------------------------
# The engine must run in its OWN session / process group, NOT the caller's. The
# runner is normally invoked by launchd's ensure loop (already detached), but an
# owner MUST NOT chain-spawn its successor from its own shell (owner_prompt.md
# forbids it). Defense in depth: if a misguided chain-spawn happens anyway, a
# child sharing the exiting owner's process group is torn down by the parent's
# process-group cleanup and dies instantly with a 0-byte engine log (observed
# 2026-07-05 at shift handover, runner=manual). Launching the engine as a new
# session leader breaks that shared-group link so it survives parent teardown.
# macOS ships no `setsid`, so we always use a tiny python session-leader wrapper
# that setsid()s, writes its OWN pid (which becomes the engine pid after the
# in-place exec) to a pidfile, then exec()s the engine (stdin — the piped prompt
# — is preserved across the exec; stdout/stderr are redirected by the caller).
# We record the real engine pid via the pidfile because with a piped launch
# (`printf ... | detach engine ... &`) the shell's `$!` is the pipeline
# subshell, NOT the engine — so kill/heartbeat/caffeinate must target the pidfile
# pid to correctly follow the detached engine.
detach_engine() {
  # $1 = pidfile to receive the detached engine's real pid; $2... = command.
  local _pidfile="$1"; shift
  python3 -c '
import os, sys
os.setsid()
pidfile = sys.argv[1]
with open(pidfile, "w") as fh:
    fh.write(str(os.getpid()))
os.execvp(sys.argv[2], sys.argv[2:])
' "$_pidfile" "$@"
}

command -v gh >/dev/null || { echo "run-landing-owner: gh not on PATH" >&2; exit 1; }
if ! command -v claude >/dev/null && ! command -v codex >/dev/null; then
  echo "run-landing-owner: neither claude nor codex CLI on PATH" >&2
  exit 1
fi

AGENT_ID="$(uuidgen | tr '[:upper:]' '[:lower:]')"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
LOG="$LOG_DIR/owner-$TS-$AGENT_ID.log"
RUNS_LOG="$STATE_DIR/owner-runs.log"

claim_flags=()
if [ "${LANDING_OWNER_TAKEOVER:-0}" = "1" ]; then claim_flags+=(--takeover); fi
# ${arr[@]+...} keeps macOS bash 3.2 happy with empty arrays under set -u.
if ! python3 "$GUARD" --repo-root "$MAIN_ROOT" --json claim \
    --agent-id "$AGENT_ID" \
    --surface claude-code \
    --runner "$RUNNER_KIND" \
    --session-name "Landing Owner Agent $TS" \
    --phase spawning \
    --note "runner spawning headless claude ($MODEL/$EFFORT)" \
    --workdir "$WORKSPACE" \
    ${claim_flags[@]+"${claim_flags[@]}"}; then
  echo "run-landing-owner: lease not claimable (live or contended owner); standing down." >&2
  exit 0
fi
echo "$(date -u +%FT%TZ) claimed agent_id=$AGENT_ID runner=$RUNNER_KIND" >>"$RUNS_LOG"

release() {
  python3 "$GUARD" --repo-root "$MAIN_ROOT" --json release \
    --agent-id "$AGENT_ID" --end-reason "$1" >/dev/null 2>&1 || true
  echo "$(date -u +%FT%TZ) released agent_id=$AGENT_ID reason=$1" >>"$RUNS_LOG"
}

# --- workspace: a dedicated detached worktree of the MAIN checkout ------------
if [ ! -e "$WORKSPACE/.git" ]; then
  git -C "$MAIN_ROOT" worktree prune >/dev/null 2>&1 || true
  if ! git -C "$MAIN_ROOT" worktree add --detach "$WORKSPACE" origin/master >/dev/null 2>&1; then
    git -C "$MAIN_ROOT" fetch -q origin master || true
    if ! git -C "$MAIN_ROOT" worktree add --detach "$WORKSPACE" origin/master; then
      release "workspace worktree creation failed"
      exit 1
    fi
  fi
else
  git -C "$WORKSPACE" fetch -q origin master || true
  git -C "$WORKSPACE" checkout -q --detach origin/master 2>/dev/null || true
  git -C "$WORKSPACE" reset -q --hard origin/master 2>/dev/null || true
  git -C "$WORKSPACE" clean -fdq 2>/dev/null || true
fi

PROMPT="$(sed -e "s|__AGENT_ID__|$AGENT_ID|g" \
              -e "s|__WORKSPACE__|$WORKSPACE|g" \
              -e "s|__MAIN_ROOT__|$MAIN_ROOT|g" \
              -e "s|__STATE_DIR__|$STATE_DIR|g" \
              "$HERE/owner_prompt.md")"

cd "$WORKSPACE" || { release "workspace missing"; exit 1; }
# Trust decision (operator decision): the owner runs fully unrestricted —
# permission prompts disabled, no spend cap, web tools and MCP servers enabled.
# Nobody is watching an always-on owner, and the operator explicitly chose freedom over
# caps. Blast radius still bounded by: a private single-author repo (all ready
# PRs come from the operator's own agents), server-side trusted-path validation in the
# Landing Queue, the repo-scoped Keychain PAT, and the owner lease. Revisit
# before ever accepting external contributors' PRs.
spawn_owner() {
  # $1 = engine (claude|codex). Sets OWNER_PID (the detached engine pid — for
  # kill/heartbeat/caffeinate), PIPELINE_PID (the runner's direct child — the only
  # pid `wait` can block on for the engine's exit code), and ENGINE.
  ENGINE="$1"
  # Each engine is launched via `detach_engine` so it becomes a new session
  # leader (own process group) and survives a parent process-group teardown — see
  # the helper above. The pipeline's `$!` is the pipeline subshell, so we read the
  # engine's REAL pid from the pidfile (written by the wrapper before it exec()s
  # into the engine) and use THAT for kill/heartbeat/caffeinate.
  ENGINE_PIDFILE="$STATE_DIR/agent-logs/owner-$AGENT_ID.enginepid"
  rm -f "$ENGINE_PIDFILE"
  if [ "$ENGINE" = "claude" ]; then
    printf '%s' "$PROMPT" | detach_engine "$ENGINE_PIDFILE" claude -p \
      --session-id "$AGENT_ID" \
      --model "$MODEL" \
      --effort "$EFFORT" \
      --fallback-model "$FALLBACK" \
      --dangerously-skip-permissions \
      -n "landing-owner-$TS" \
      >>"$LOG" 2>&1 &
  else
    printf '%s\n\nNOTE: you are the CODEX FALLBACK owner for this lease (the Claude spawn failed fast). The lease agent id above is still yours; heartbeat and release with it exactly as instructed.\n' "$PROMPT" | detach_engine "$ENGINE_PIDFILE" codex exec \
      --dangerously-bypass-approvals-and-sandbox \
      --skip-git-repo-check \
      -C "$WORKSPACE" \
      -m "$CODEX_MODEL" \
      -c "model_reasoning_effort=\"$CODEX_EFFORT\"" \
      - >>"$LOG" 2>&1 &
  fi
  PIPELINE_PID=$!
  # Wait briefly for the wrapper to setsid + write its pid, then adopt the real
  # engine pid. Fall back to the pipeline pid if the pidfile never appears (engine
  # failed to launch); the caller's fast-fail path then handles it.
  OWNER_PID="$PIPELINE_PID"
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if [ -s "$ENGINE_PIDFILE" ]; then
      _epid="$(tr -dc '0-9' < "$ENGINE_PIDFILE" 2>/dev/null || true)"
      if [ -n "$_epid" ] && kill -0 "$_epid" 2>/dev/null; then OWNER_PID="$_epid"; fi
      break
    fi
    sleep 0.2
  done
  # Keep the Mac from idle-sleeping while the owner is on duty.
  caffeinate -i -w "$OWNER_PID" >/dev/null 2>&1 &
  python3 "$GUARD" --repo-root "$MAIN_ROOT" --json heartbeat \
    --agent-id "$AGENT_ID" --pid "$OWNER_PID" --phase startup \
    --note "$ENGINE pid $OWNER_PID log $LOG" >/dev/null 2>&1 || true
  # LOG-GROWTH KEEPALIVE: an agent blocked inside ONE long tool call (5-PR batch
  # assembly, big validation) cannot heartbeat and — on the codex engine, which
  # has no Claude transcript for the guard to watch — can look stale mid-work
  # and get falsely taken over. Heartbeat ONLY when the engine log actually
  # grew: real output = honest activity; a wedged-but-silent engine gets no
  # keepalive and correctly goes stale. Self-terminates with the engine pid.
  (
    _ka_last=0
    while kill -0 "$OWNER_PID" 2>/dev/null; do
      sleep 240
      _ka_size=$(stat -f%z "$LOG" 2>/dev/null || echo 0)
      if [ "${_ka_size:-0}" -gt "$_ka_last" ]; then
        _ka_last=$_ka_size
        python3 "$GUARD" --repo-root "$MAIN_ROOT" --json heartbeat \
          --agent-id "$AGENT_ID" >/dev/null 2>&1 || true
      fi
    done
  ) &
  echo "$(date -u +%FT%TZ) spawned engine=$ENGINE agent_id=$AGENT_ID pid=$OWNER_PID" >>"$RUNS_LOG"
  echo "run-landing-owner: agent $AGENT_ID engine $ENGINE pid $OWNER_PID log $LOG"
}

trap 'kill "$OWNER_PID" 2>/dev/null; release "runner interrupted"; exit 130' INT TERM

# --- operator alerting on repeated spawn failure ------------------------------
# If BOTH engines keep failing fast (Claude quota/auth AND Codex broken), the
# queue would stall silently while work waits. Track consecutive fast failures
# across runner invocations; alert the operator at 2 (~10 min of ticks) and then
# every 6th failure (~every 30 min) via a macOS notification, plus Slack via
# LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL or the Keychain item
# `YOUR_SLACK_WEBHOOK_KEYCHAIN_SERVICE` (env wins; store once with
#   security add-generic-password -a "$USER" -s YOUR_SLACK_WEBHOOK_KEYCHAIN_SERVICE -w '<url>').
FAIL_COUNT_FILE="$STATE_DIR/spawn-fast-failures.count"
SLACK_WEBHOOK="${LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL:-$(security find-generic-password -s YOUR_SLACK_WEBHOOK_KEYCHAIN_SERVICE -w 2>/dev/null || true)}"

alert_operator() {
  local msg="$1"
  echo "$(date -u +%FT%TZ) ALERT $msg" >>"$RUNS_LOG"
  osascript -e "display notification \"$msg\" with title \"Landing Owner\" sound name \"Basso\"" \
    >/dev/null 2>&1 || true
  if [ -n "$SLACK_WEBHOOK" ]; then
    curl -fsS -m 10 -X POST -H 'Content-type: application/json' \
      --data "{\"text\":\"landing-owner: $msg\"}" \
      "$SLACK_WEBHOOK" >/dev/null 2>&1 || true
  fi
}

record_spawn_outcome() {
  # $1 = rc, $2 = total elapsed seconds. Success = clean exit OR a real session
  # (outlived the fast-failure window); either resets the failure streak.
  if [ "$1" -eq 0 ] || [ "$2" -ge "$FALLBACK_WINDOW_S" ]; then
    rm -f "$FAIL_COUNT_FILE"
    return
  fi
  local n=0
  [ -f "$FAIL_COUNT_FILE" ] && n=$(cat "$FAIL_COUNT_FILE" 2>/dev/null || echo 0)
  n=$((n + 1))
  echo "$n" >"$FAIL_COUNT_FILE"
  if [ "$n" -eq 2 ] || [ $((n % 6)) -eq 0 ]; then
    alert_operator "$n consecutive fast owner-spawn failures (last engine=$ENGINE rc=$1); queue work may be stalled. See $LOG_DIR"
  fi
}

# A FAST non-zero Claude exit (auth error, quota/usage-limit exhausted, plan
# problem, crash-on-start) triggers the Codex fallback on the same lease. A
# healthy owner that exits 0 quickly (work vanished between probe and spawn)
# does NOT fall back; the ensure loop re-evaluates on the next tick.
OWNER_PID=""
PIPELINE_PID=""
ENGINE="claude"
RC=1
TOTAL_START=$(date +%s)
# `wait` blocks on PIPELINE_PID (the runner's direct child pipeline whose exit
# status is the engine's), NOT OWNER_PID — the detached engine lives in its own
# session and is not a waitable child of this shell.
if command -v claude >/dev/null; then
  START_TS=$(date +%s)
  spawn_owner claude
  wait "$PIPELINE_PID"
  RC=$?
  ELAPSED=$(( $(date +%s) - START_TS ))
  if [ "$RC" -ne 0 ] && [ "$ELAPSED" -lt "$FALLBACK_WINDOW_S" ] && command -v codex >/dev/null; then
    echo "run-landing-owner: claude exited fast (rc=$RC after ${ELAPSED}s); falling back to codex ($CODEX_MODEL/$CODEX_EFFORT)" | tee -a "$LOG"
    spawn_owner codex
    wait "$PIPELINE_PID"
    RC=$?
  fi
else
  spawn_owner codex
  wait "$PIPELINE_PID"
  RC=$?
fi

TOTAL_ELAPSED=$(( $(date +%s) - TOTAL_START ))
record_spawn_outcome "$RC" "$TOTAL_ELAPSED"
release "$ENGINE exited rc=$RC"
echo "run-landing-owner: agent $AGENT_ID engine $ENGINE finished rc=$RC"
exit 0
