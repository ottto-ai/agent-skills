#!/usr/bin/env python3
"""``self_handle.py`` — the helper an AUTHORING agent calls for a SPECIAL PR
(fast-lane hotfix, infra/terraform, workflow-file change) BEFORE it self-lands.

The lander owns only the COMMON pipe. Specials are self-handled by their author
and must be invisible to the lander's GATHER and the legacy queue. The label
contract (§7) is:

  ready-for-agent  -> the lander (or serial floor) handles it
  ready-to-land    -> legacy queue handles it while owner mode is off
  self-managed   -> GATHER skips it; only specials carry this

Adversarial #20 / #45: there must be NO window where a special carries
``ready-for-agent`` WITHOUT ``self-managed`` (the lander would grab it), and it
must not keep ``ready-to-land`` during the cutover window (the legacy queue would
grab it). So this helper ATOMICALLY (in one ``gh`` call) ADDS ``self-managed``
AND REMOVES both ready labels BEFORE the author performs any self-land action.

This script is the ONLY label-mutation surface in the skill. It performs NO
merge / land / deploy of its own — the author does that with the appropriate
already-audited tool (``batch_land.py --fast-lane``, ``aws-production-infra.yml``,
or a pinned-head-SHA workflow merge). This helper just makes the PR invisible to
the lander first.

Exit codes:
  0  labels applied (or already correct)
  2  usage error
  5  gh failure (label mutation did not succeed)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

READY_LABEL = "ready-for-agent"
LEGACY_READY_LABEL = "ready-to-land"
SELF_MANAGED_LABEL = "self-managed"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_GH_FAIL = 5


def _gh(args: list[str], *, dry_run: bool) -> tuple[int, str, str]:
    cmd = ["gh", *args]
    if dry_run:
        return 0, f"DRY-RUN: {' '.join(cmd)}", ""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        # gh not installed: return a clear, non-crashing error so the operator
        # learns WHY the self-handle label step failed (instead of a stack trace,
        # which would leave a SPECIAL PR visible to the lander).
        return EXIT_GH_FAIL, "", "gh CLI not found on PATH"
    return proc.returncode, proc.stdout, proc.stderr


def apply_self_managed(pr: int, *, dry_run: bool) -> dict:
    """Atomically add ``self-managed`` AND remove both ready labels in ONE gh call.

    ``gh pr edit --add-label X --remove-label Y --remove-label Z`` is a single
    API mutation, so a special never transiently carries a queue-ready label
    without self-managed."""
    rc, out, err = _gh(
        [
            "pr",
            "edit",
            str(pr),
            "--add-label",
            SELF_MANAGED_LABEL,
            "--remove-label",
            READY_LABEL,
            "--remove-label",
            LEGACY_READY_LABEL,
        ],
        dry_run=dry_run,
    )
    return {
        "pr": pr,
        "ok": rc == 0,
        "added": SELF_MANAGED_LABEL,
        "removed": [READY_LABEL, LEGACY_READY_LABEL],
        "dry_run": dry_run,
        "stdout": out.strip(),
        "stderr": err.strip(),
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="self_handle.py",
        description="Mark a SPECIAL PR self-managed (atomic add self-managed + strip ready labels).",
    )
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument(
        "--dry-run",
        action="store_true",
        default=os.environ.get("SELF_HANDLE_DRY_RUN") == "1",
        help="print the gh command without mutating labels",
    )
    ap.add_argument("--json", action="store_true")
    return ap


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    result = apply_self_managed(args.pr, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, separators=(",", ":")))
    elif result["ok"]:
        verb = "would mark" if result["dry_run"] else "marked"
        print(f"self-handle: {verb} PR #{args.pr} self-managed (stripped ready labels).")
    else:
        why = result["stderr"] or result["stdout"] or "gh pr edit failed (no error output)"
        print(f"self-handle: FAILED to label PR #{args.pr}: {why}", file=sys.stderr)
    return EXIT_OK if result["ok"] else EXIT_GH_FAIL


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
