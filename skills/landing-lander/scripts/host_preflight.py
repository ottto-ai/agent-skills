#!/usr/bin/env python3
"""Split-brain guard for the landing-lander (adversarial #1, RESOLVED DECISION #1).

The reused single-instance lock (``claude_orchestrator_lock.py``) is
single-host-only: it stores a bare ``pid`` and tests liveness with a LOCAL
``os.kill(pid, 0)``, which is meaningless across Macs (host A reading host B's pid
evaluates it in host A's own pid namespace). Until the lock is made cross-host
correct (deferred per RESOLVED DECISION #1), exactly ONE host may run the lander.

This preflight reads the shared host-registry marker
(``.local-state/landing-lander/host-registry.json``) and REFUSES (exit 4) if any
OTHER host has armed itself. Every pass calls this first; arming a second host is
a deliberate, registry-recorded act done by ``--arm`` and undone by ``--disarm``.

Exit codes:
  0  may run on this host (no other host armed)
  2  usage error
  4  REFUSED: another host is armed (stand down)
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# repo root = up from .agents/skills/landing-lander/scripts
REPO_ROOT_GUESS = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))

sys.path.insert(0, HERE)
import lander_state as ls  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REFUSED = 4


def _repo_root(arg: str | None) -> str:
    if arg:
        return arg
    env = os.environ.get("LANDING_LANDER_REPO_ROOT")
    if env:
        return env
    return REPO_ROOT_GUESS


def evaluate(repo_root: str, this_host: str) -> dict:
    others = ls.other_armed_hosts(repo_root, this_host=this_host)
    return {
        "this_host": this_host,
        "may_run": not others,
        "other_armed_host": others[0] if others else None,
        "other_armed_hosts": others,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="host_preflight.py",
        description="Refuse to run the lander if a second host is armed (split-brain guard).",
    )
    ap.add_argument("--repo-root", default=None)
    ap.add_argument("--host", default=None, help="override this host name (tests)")
    ap.add_argument("--arm", action="store_true", help="register THIS host as armed")
    ap.add_argument("--disarm", action="store_true", help="unregister THIS host")
    ap.add_argument("--json", action="store_true")
    return ap


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    repo_root = _repo_root(args.repo_root)
    this_host = args.host or socket.gethostname()

    if args.arm and args.disarm:
        print("host-preflight: --arm and --disarm are mutually exclusive", file=sys.stderr)
        return EXIT_USAGE

    if args.arm:
        # Arming refuses if ANOTHER host is already armed (deliberate single-host rule).
        info = evaluate(repo_root, this_host)
        if not info["may_run"]:
            if args.json:
                print(json.dumps({**info, "armed": False}, separators=(",", ":")))
            else:
                print(
                    f"host-preflight: REFUSED to arm — host {info['other_armed_host']!r} "
                    "is already armed. Disarm it first (single-armed-host rule).",
                    file=sys.stderr,
                )
            return EXIT_REFUSED
        ls.arm_host(repo_root, host=this_host)
        out = {**evaluate(repo_root, this_host), "armed": True}
        print(
            json.dumps(out, separators=(",", ":"))
            if args.json
            else f"host-preflight: armed {this_host}"
        )
        return EXIT_OK

    if args.disarm:
        ls.disarm_host(repo_root, host=this_host)
        out = {**evaluate(repo_root, this_host), "armed": False}
        print(
            json.dumps(out, separators=(",", ":"))
            if args.json
            else f"host-preflight: disarmed {this_host}"
        )
        return EXIT_OK

    info = evaluate(repo_root, this_host)
    if args.json:
        print(json.dumps(info, separators=(",", ":")))
    elif info["may_run"]:
        print(f"host-preflight: OK — {this_host} may run (no other host armed).")
    else:
        print(
            f"host-preflight: REFUSED — host {info['other_armed_host']!r} is armed; "
            "stand down (single-armed-host rule, adversarial #1).",
            file=sys.stderr,
        )
    return EXIT_OK if info["may_run"] else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
