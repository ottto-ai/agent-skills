#!/usr/bin/env bash
# Install Ottto agent skills into your agent's skills directory.
#
#   ./install.sh --claude            # into ~/.claude/skills
#   ./install.sh --codex             # into ${CODEX_HOME:-~/.codex}/skills
#   ./install.sh --claude --codex    # both
#   ./install.sh --dest <dir>        # into an explicit directory
#   ./install.sh --only landing-lander [--claude ...]
#
# Copies each skill folder (SKILL.md, README.md, scripts/) into the target.
# Idempotent: an existing skill of the same name is replaced.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
src="$here/skills"

skills=(landing-lander batch-land)
dests=()
only=""

usage() {
  sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --claude) dests+=("$HOME/.claude/skills") ;;
    --codex)  dests+=("${CODEX_HOME:-$HOME/.codex}/skills") ;;
    --dest)   shift; [ $# -gt 0 ] || { echo "error: --dest needs a directory" >&2; exit 2; }; dests+=("$1") ;;
    --only)   shift; [ $# -gt 0 ] || { echo "error: --only needs a skill name" >&2; exit 2; }; only="$1" ;;
    -h|--help) usage 0 ;;
    *) echo "error: unknown argument '$1'" >&2; usage 2 ;;
  esac
  shift
done

if [ "${#dests[@]}" -eq 0 ]; then
  echo "error: pick at least one target (--claude, --codex, or --dest <dir>)" >&2
  usage 2
fi

if [ -n "$only" ]; then
  case " ${skills[*]} " in *" $only "*) skills=("$only") ;; *) echo "error: no skill named '$only'" >&2; exit 2 ;; esac
fi

for dest in "${dests[@]}"; do
  mkdir -p "$dest"
  for skill in "${skills[@]}"; do
    if [ ! -d "$src/$skill" ]; then
      echo "warn: $src/$skill not found, skipping" >&2
      continue
    fi
    rm -rf "${dest:?}/$skill"
    cp -R "$src/$skill" "$dest/$skill"
    echo "installed $skill -> $dest/$skill"
  done
done

echo "done. Skills load by name in your agent (landing-lander, batch-land)."
