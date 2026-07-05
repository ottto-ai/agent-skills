#!/usr/bin/env python3
"""Tiny shim: post one alert line to Slack #your-alerts-channel via the REUSED
``batch_drainer_watchdog.post_slack`` + ``WEBHOOK_ENV``. Used by
``lander_watchdog.sh`` so the bash wrapper stays simple and the notification path
is the same audited code the rest of the skill uses.

Exit 0 on a delivered alert, 1 otherwise (the wrapper ignores the code — a
watchdog must never crash-loop — but it is useful for the smoke test)."""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.environ.get("LANDING_LANDER_REPO_ROOT") or os.path.abspath(
    os.path.join(HERE, "..", "..", "..", "..")
)


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: lander_watchdog_post.py <text>", file=sys.stderr)
        return 2
    text = " ".join(argv)
    wpath = os.path.join(REPO_ROOT, ".agents", "skills", "batch-land", "scripts")
    if wpath not in sys.path:
        sys.path.insert(0, wpath)
    try:
        import batch_drainer_watchdog as wd  # type: ignore
    except ImportError as exc:
        print(
            f"lander_watchdog_post: cannot import batch_drainer_watchdog ({exc})", file=sys.stderr
        )
        return 1
    webhook = os.environ.get(wd.WEBHOOK_ENV)
    if not webhook:
        print(
            f"lander_watchdog_post: {wd.WEBHOOK_ENV} unset; alert NOT sent: {text}", file=sys.stderr
        )
        return 1
    try:
        ok = wd.post_slack(webhook, text)
    except Exception as exc:  # noqa: BLE001 - urllib/HTTP errors
        print(f"lander_watchdog_post: post_slack raised ({exc})", file=sys.stderr)
        return 1
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
