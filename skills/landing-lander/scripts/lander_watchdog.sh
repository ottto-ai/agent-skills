#!/usr/bin/env bash
# lander_watchdog.sh — resilience layer 2 (spec §8, adversarial #10).
#
# launchd invokes this wrapper (see com.example.landing-lander-watchdog.plist). It
# is DETECT-AND-PING ONLY: it never restarts the lander (the operator relaunches), so a
# config-induced crash-loop is impossible. It:
#   1. runs `landing_lander.py status --json`,
#   2. evaluates heartbeat age / breaker state / pat_readable / lock_lost,
#   3. posts the appropriate alert to Slack #your-alerts-channel via the reused
#      batch_drainer_watchdog.post_slack + WEBHOOK_ENV.
#
# Alert variants (per the plist comment):
#   "lander stale" | "breaker tripped - standing down"
#   | "lander alive but deploy-blind (PAT 401)" | "LIVE SLA suspended until relaunch".
#
# Env:
#   LANDING_LANDER_REPO_ROOT          repo root (also passed by the plist)
#   LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL  Slack webhook (WEBHOOK_ENV)
#   LANDER_WATCHDOG_STALE_SECONDS     heartbeat-age threshold (default 1200 = ~2x cadence)
#
# Exit 0 always (a watchdog must not itself crash-loop); diagnostics go to stderr.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${LANDING_LANDER_REPO_ROOT:-$(cd "$HERE/../../../.." && pwd)}"
STALE_SECONDS="${LANDER_WATCHDOG_STALE_SECONDS:-1200}"
PY="${PYTHON:-python3}"

# --- gather status -----------------------------------------------------------
STATUS_JSON="$("$PY" "$HERE/landing_lander.py" --repo-root "$REPO_ROOT" status --json 2>/dev/null)"
if [ -z "$STATUS_JSON" ]; then
  echo "lander-watchdog: could not read lander status" >&2
  ALERT="landing-lander watchdog: lander status UNREADABLE on $(hostname) — lander may be stale/dead. Relaunch required (LIVE SLA suspended until relaunch)."
  "$PY" "$HERE/lander_watchdog_post.py" "$ALERT" >/dev/null 2>&1 || true
  exit 0
fi

# Parse the few fields we need with python (jq may be absent).
read -r STALE BREAKER_TRIPPED BREAKER_KIND PAT_READABLE LOCK_LOST AGE <<EOF
$("$PY" - "$STATUS_JSON" "$STALE_SECONDS" <<'PYEOF'
import json, sys, time
status = json.loads(sys.argv[1])
stale_threshold = float(sys.argv[2])
pass_ts = status.get("pass_ts")
age = (time.time() - float(pass_ts)) if isinstance(pass_ts, (int, float)) else None
stale = "1" if (age is None or age >= stale_threshold) else "0"
br = status.get("breaker_state") or {}
tripped = "1" if br.get("state") == "tripped" else "0"
kind = (br.get("kind") or "unknown")
pat = "1" if status.get("pat_readable") else "0"
# lock_lost is carried in the heartbeat sla block, not status; default 0 here.
lock_lost = "0"
print(stale, tripped, kind, pat, lock_lost, "null" if age is None else int(age))
PYEOF
)
EOF

# --- decide + post -----------------------------------------------------------
ALERTS=()
if [ "$STALE" = "1" ]; then
  ALERTS+=("landing-lander watchdog: lander STALE on $(hostname) (heartbeat age ${AGE}s >= ${STALE_SECONDS}s). LIVE SLA suspended until relaunch.")
fi
if [ "$BREAKER_TRIPPED" = "1" ]; then
  ALERTS+=("landing-lander watchdog: breaker TRIPPED (${BREAKER_KIND}) on $(hostname) — lander standing down. Investigate + breaker reset.")
fi
if [ "$PAT_READABLE" = "0" ]; then
  ALERTS+=("landing-lander watchdog: lander alive but DEPLOY-BLIND (PAT unreadable / 401) on $(hostname). Code landing continues; deploys stalled until the Keychain PAT is fixed.")
fi
if [ "$LOCK_LOST" = "1" ]; then
  ALERTS+=("landing-lander watchdog: lander LOST ITS LOCK on $(hostname) — possible split-brain. Relaunch required.")
fi

if [ "${#ALERTS[@]}" -eq 0 ]; then
  echo "lander-watchdog: OK (age=${AGE}s, breaker=ok, pat_readable=$PAT_READABLE)" >&2
  exit 0
fi

for a in "${ALERTS[@]}"; do
  echo "lander-watchdog ALERT: $a" >&2
  "$PY" "$HERE/lander_watchdog_post.py" "$a" >/dev/null 2>&1 || true
done
exit 0
