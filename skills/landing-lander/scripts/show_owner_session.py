#!/usr/bin/env python3
"""show_owner_session.py — read a landing-owner agent session like a conversation.

The Claude Code interactive resume picker HIDES headless (-p) sessions, which is
what the always-on owners are, so this is the first-class way to review what an
owner actually did (its full reasoning + every tool call), straight from the
transcript JSONL.

Usage:
  show_owner_session.py                 # latest owner session, last 40 events
  show_owner_session.py --list          # all owner sessions, newest first
  show_owner_session.py <session-id>    # a specific session (prefix ok)
  show_owner_session.py latest --all    # full transcript
  show_owner_session.py latest -n 80    # last 80 events

To OPEN one interactively instead (browse in the Claude Code UI without
appending to the historical record):
  cd ~/worktrees/landing-owner-workspace && claude --resume <session-id> --fork-session
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time

WORKSPACE_PROJECT_GLOB = os.path.expanduser("~/.claude/projects/*landing-owner-workspace*/*.jsonl")


def _sessions() -> list[str]:
    files = glob.glob(WORKSPACE_PROJECT_GLOB)
    return sorted(files, key=lambda p: os.path.getmtime(p), reverse=True)


def _resolve(target: str) -> str | None:
    files = _sessions()
    if not files:
        return None
    if target in ("", "latest"):
        return files[0]
    for f in files:
        if os.path.basename(f).startswith(target):
            return f
    return None


def _text_of(content) -> list[str]:
    """Render a message content payload into printable lines."""
    out: list[str] = []
    if isinstance(content, str):
        if content.strip():
            out.append(content.strip())
        return out
    if not isinstance(content, list):
        return out
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and (block.get("text") or "").strip():
            out.append(block["text"].strip())
        elif btype == "thinking" and (block.get("thinking") or "").strip():
            out.append("[thinking] " + block["thinking"].strip())
        elif btype == "tool_use":
            brief = json.dumps(block.get("input") or {}, separators=(",", ":"))
            if len(brief) > 160:
                brief = brief[:160] + "…"
            out.append(f"→ {block.get('name')}({brief})")
        elif btype == "tool_result":
            rc = block.get("content")
            text = ""
            if isinstance(rc, str):
                text = rc
            elif isinstance(rc, list):
                text = " ".join(
                    b.get("text", "") for b in rc if isinstance(b, dict) and b.get("type") == "text"
                )
            text = " ".join(text.split())
            if len(text) > 200:
                text = text[:200] + "…"
            marker = "✗" if block.get("is_error") else "✓"
            if text:
                out.append(f"  {marker} {text}")
    return out


def _ts(rec: dict) -> str:
    raw = rec.get("timestamp")
    if isinstance(raw, str) and len(raw) >= 19:
        return raw[11:19]
    if isinstance(raw, (int, float)):
        return time.strftime("%H:%M:%S", time.gmtime(raw / 1000 if raw > 1e12 else raw))
    return "--:--:--"


def render(path: str, *, limit: int | None, truncate: int) -> None:
    title = os.path.basename(path).removesuffix(".jsonl")
    print(f"# owner session {title}")
    print(f"# transcript: {path}\n")
    events: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            rtype = rec.get("type")
            if rtype == "custom-title":
                events.append(f"[title] {rec.get('customTitle')}")
                continue
            if rtype not in ("user", "assistant"):
                continue
            msg = rec.get("message") or {}
            role = msg.get("role") or rtype
            lines = _text_of(msg.get("content"))
            if not lines:
                continue
            stamp = _ts(rec)
            for i, text in enumerate(lines):
                if truncate and len(text) > truncate and not text.startswith("→"):
                    text = text[:truncate] + "…"
                prefix = f"{stamp} {role:9s} " if i == 0 else " " * 19
                events.append(prefix + text)
    if limit is not None and len(events) > limit:
        print(f"[… {len(events) - limit} earlier events; use --all to see everything]\n")
        events = events[-limit:]
    print("\n".join(events))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="show_owner_session.py")
    ap.add_argument("session", nargs="?", default="latest", help="'latest', a session id, or an id prefix")
    ap.add_argument("--list", action="store_true", help="list owner sessions, newest first")
    ap.add_argument("-n", "--events", type=int, default=40, help="show the last N events (default 40)")
    ap.add_argument("--all", action="store_true", help="show the full transcript")
    ap.add_argument("--truncate", type=int, default=600, help="truncate long text blocks (0 = never)")
    args = ap.parse_args(argv)

    if args.list:
        files = _sessions()
        if not files:
            print("no owner sessions found", file=sys.stderr)
            return 1
        for f in files:
            sid = os.path.basename(f).removesuffix(".jsonl")
            mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(f)))
            size_kb = os.path.getsize(f) // 1024
            print(f"{mtime}  {sid}  {size_kb}KB")
        return 0

    path = _resolve(args.session)
    if not path:
        print(f"no owner session matching {args.session!r}", file=sys.stderr)
        return 1
    render(path, limit=None if args.all else args.events, truncate=args.truncate)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
