#!/usr/bin/env bash
# install_landing_owner_launchd.sh — install/uninstall the always-on ensure loop.
#
#   install_landing_owner_launchd.sh install    # render plist + bootstrap
#   install_landing_owner_launchd.sh uninstall  # bootout + remove plist
#   install_landing_owner_launchd.sh status     # launchctl print summary
#
# The LaunchAgent runs ensure_landing_owner.sh every 300s (one instance at a
# time; ticks are skipped while a spawned owner session is still running), so a
# dead/stale owner is replaced within ~5 minutes whenever queue work exists.
set -euo pipefail

LABEL="com.example.landing-owner-ensure"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_GUESS="$(cd "$HERE/../../../.." && pwd)"
COMMON_DIR="$(git -C "$REPO_GUESS" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
if [ -n "$COMMON_DIR" ] && [ "$(basename "$COMMON_DIR")" = ".git" ]; then
  MAIN_ROOT="$(dirname "$COMMON_DIR")"
else
  MAIN_ROOT="$REPO_GUESS"
fi
ENSURE="$MAIN_ROOT/.agents/skills/landing-lander/scripts/ensure_landing_owner.sh"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
STATE_DIR="$MAIN_ROOT/.local-state/landing-lander"
INTERVAL="${LANDING_OWNER_ENSURE_INTERVAL:-300}"

cmd="${1:-install}"
case "$cmd" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$STATE_DIR"
    cat >"$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$ENSURE</string>
  </array>
  <key>StartInterval</key><integer>$INTERVAL</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$STATE_DIR/ensure-launchd.out.log</string>
  <key>StandardErrorPath</key><string>$STATE_DIR/ensure-launchd.err.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
</dict>
</plist>
PLIST_EOF
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "installed $LABEL (interval ${INTERVAL}s, ensure=$ENSURE)"
    launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | sed -n '1,6p' || true
    ;;
  uninstall)
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "uninstalled $LABEL"
    ;;
  status)
    launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | sed -n '1,25p' \
      || echo "$LABEL not loaded"
    ;;
  *)
    echo "usage: $0 install|uninstall|status" >&2
    exit 2
    ;;
esac
