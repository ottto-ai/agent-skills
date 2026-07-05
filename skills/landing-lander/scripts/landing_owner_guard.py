#!/usr/bin/env python3
"""landing_owner_guard.py — host-global OWNER LEASE for the reasoning landing agent.

The Python lock in ``landing_lander.py`` serializes concurrent *processes* for the
duration of one command. This guard serializes the *agent session* that owns the
queue across many tool invocations, long CI waits, and process restarts. Exactly
one lease exists per repo per host; it lives in the shared state dir
(``lander_state.shared_state_root``), so every linked worktree sees the same file.

Liveness is a BUNDLE, never a single signal (North Star handoff issue #1):
  1. lease heartbeat age (``updated_at``; owners heartbeat on phase changes),
  2. the Python lander's active-owner marker for the same agent id (the lander
     touches it every watch/deploy poll, covering long blocking tool calls),
  3. the agent transcript mtime (Claude Code ``~/.claude/projects/*/<id>.jsonl``,
     or an explicit ``--transcript`` path for Codex rollout JSONLs),
  4. an optional spawned-process pid (dead pid => stale immediately),
  5. a phase-declared ``expected_wait_until`` (+grace) for bounded external waits.

Verdicts: ``no_owner`` | ``live`` | ``live_wait`` | ``stale`` | ``stale_dead_pid``.
Mutating landers refuse while a DIFFERENT agent's lease is in a LIVE verdict;
``claim --takeover`` adopts a stale lease and archives the previous owner into
``history`` so the successor knows what it inherited. A dead recorded pid makes
the lease takeable immediately (the owner process is gone; nothing can mutate).

Exit codes: 0 ok, 2 usage, 4 refused (live other owner / not the owner).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT_GUESS = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
sys.path.insert(0, HERE)
import lander_state as ls  # noqa: E402

LEASE_BASENAME = "owner-lease.json"
CLAIM_LOCK_BASENAME = "owner-lease.claim-lock"
ACTIVE_OWNER_BASENAME = "active-owner.json"

DEFAULT_FRESH_SECONDS = 900.0  # heartbeat/transcript considered fresh under 15 min
DEFAULT_WAIT_GRACE_SECONDS = 600.0  # slack after a declared expected_wait_until
CLAIM_LOCK_STALE_SECONDS = 60.0
HISTORY_MAX = 12

VERDICT_NO_OWNER = "no_owner"
VERDICT_LIVE = "live"
VERDICT_LIVE_WAIT = "live_wait"
VERDICT_STALE = "stale"
VERDICT_STALE_DEAD_PID = "stale_dead_pid"
LIVE_VERDICTS = {VERDICT_LIVE, VERDICT_LIVE_WAIT}

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REFUSED = 4


def fresh_seconds() -> float:
    raw = os.environ.get("LANDING_OWNER_FRESH_SECONDS")
    try:
        return float(raw) if raw else DEFAULT_FRESH_SECONDS
    except ValueError:
        return DEFAULT_FRESH_SECONDS


def wait_grace_seconds() -> float:
    raw = os.environ.get("LANDING_OWNER_WAIT_GRACE_SECONDS")
    try:
        return float(raw) if raw else DEFAULT_WAIT_GRACE_SECONDS
    except ValueError:
        return DEFAULT_WAIT_GRACE_SECONDS


def _repo_root(arg: str | None) -> str:
    if arg:
        return os.path.abspath(arg)
    env = os.environ.get("LANDING_LANDER_REPO_ROOT")
    if env:
        return os.path.abspath(env)
    return REPO_ROOT_GUESS


def lease_path(repo_root: str) -> str:
    env = os.environ.get("LANDING_OWNER_LEASE")
    if env:
        return env
    return os.path.join(ls.state_dir(repo_root), LEASE_BASENAME)


def _claim_lock_path(repo_root: str) -> str:
    return os.path.join(ls.state_dir(repo_root), CLAIM_LOCK_BASENAME)


def _active_owner_marker_path(repo_root: str) -> str:
    env = os.environ.get("LANDING_LANDER_ACTIVE_OWNER")
    if env:
        return env
    return os.path.join(ls.state_dir(repo_root), ACTIVE_OWNER_BASENAME)


def read_lease(repo_root: str) -> dict | None:
    try:
        with open(lease_path(repo_root), encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _write_lease(repo_root: str, lease: dict) -> None:
    ls._atomic_write(lease_path(repo_root), json.dumps(lease, separators=(",", ":"), indent=2))


def _pid_alive(pid: int | None) -> bool | None:
    """True/False for a local pid; None when unknown (no pid recorded)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _discover_transcript(agent_id: str) -> str | None:
    """Best-effort transcript path for a Claude Code session id (newest match).
    Codex owners should record --transcript explicitly instead."""
    if not agent_id:
        return None
    home = os.path.expanduser("~")
    pattern = os.path.join(home, ".claude", "projects", "*", f"{agent_id}.jsonl")
    matches = glob.glob(pattern)
    if not matches:
        return None
    return max(matches, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)


def _mtime(path: str | None) -> float | None:
    if not path:
        return None
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def activity_evidence(repo_root: str, lease: dict) -> dict:
    """All activity signals for the lease owner, newest-wins."""
    agent_id = str(lease.get("agent_id") or "")
    signals: dict[str, float | None] = {
        "lease_heartbeat": lease.get("updated_at")
        if isinstance(lease.get("updated_at"), (int, float))
        else None,
    }
    # The Python lander touches its active-owner marker during long watch loops.
    try:
        with open(_active_owner_marker_path(repo_root), encoding="utf-8") as fh:
            marker = json.load(fh)
        if isinstance(marker, dict) and str(marker.get("session_id") or "") == agent_id:
            ts = marker.get("updated_at")
            if isinstance(ts, (int, float)):
                signals["lander_marker"] = float(ts)
    except (FileNotFoundError, ValueError, OSError):
        pass
    transcript = lease.get("transcript_path") or _discover_transcript(agent_id)
    ts = _mtime(transcript)
    if ts is not None:
        signals["transcript"] = ts
        signals["transcript_path"] = transcript  # type: ignore[assignment]
    return signals


def evaluate(repo_root: str) -> dict:
    """Liveness verdict for the current lease. Pure read; never mutates."""
    now = time.time()
    lease = read_lease(repo_root)
    if not lease or not str(lease.get("agent_id") or "").strip():
        return {
            "lease": None,
            "verdict": VERDICT_NO_OWNER,
            "seconds_since_activity": None,
            "activity": {},
            "may_claim": True,
            "fresh_seconds": fresh_seconds(),
        }

    signals = activity_evidence(repo_root, lease)
    numeric = [v for k, v in signals.items() if isinstance(v, (int, float))]
    last_activity = max(numeric) if numeric else None
    age = (now - last_activity) if last_activity is not None else None
    fresh = fresh_seconds()

    pid_alive = _pid_alive(lease.get("pid"))
    host_matches = str(lease.get("host") or "") == socket.gethostname()

    expected_wait = lease.get("expected_wait_until")
    in_declared_wait = (
        isinstance(expected_wait, (int, float)) and now <= float(expected_wait) + wait_grace_seconds()
    )

    if pid_alive is False and host_matches:
        # The recorded spawned process is DEAD on this host: the owner cannot act
        # anymore, so it is takeable immediately (crash recovery within one ensure
        # tick, not after the full fresh window). A live-but-stale pid never
        # RESCUES a quiet lease — an alive pid only ever accelerates staleness.
        verdict = VERDICT_STALE_DEAD_PID
    elif age is not None and age < fresh:
        verdict = VERDICT_LIVE
    elif in_declared_wait:
        verdict = VERDICT_LIVE_WAIT
    else:
        verdict = VERDICT_STALE

    return {
        "lease": lease,
        "verdict": verdict,
        "seconds_since_activity": round(age, 1) if age is not None else None,
        "activity": signals,
        "pid_alive": pid_alive,
        "in_declared_wait": in_declared_wait,
        "may_claim": verdict not in LIVE_VERDICTS,
        "fresh_seconds": fresh,
    }


class ClaimContention(RuntimeError):
    pass


class _ClaimLock:
    """Tiny O_CREAT|O_EXCL critical section around lease read-modify-write."""

    def __init__(self, repo_root: str):
        self.path = _claim_lock_path(repo_root)
        self.fd: int | None = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        for attempt in (1, 2):
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.write(self.fd, f"{socket.gethostname()}:{os.getpid()}\n".encode())
                return self
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(self.path)
                except OSError:
                    age = 0.0
                if attempt == 1 and age >= CLAIM_LOCK_STALE_SECONDS:
                    try:
                        os.unlink(self.path)  # crashed claimer; reclaim
                        continue
                    except OSError:
                        pass
                raise ClaimContention(
                    f"another claim is in progress ({self.path}, age {age:.0f}s)"
                ) from None
        raise ClaimContention("claim lock unavailable")

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass
        return False


def _archive_to_history(lease: dict, *, end_reason: str) -> list[dict]:
    history = lease.get("history") or []
    entry = {
        "agent_id": lease.get("agent_id"),
        "surface": lease.get("surface"),
        "session_name": lease.get("session_name"),
        "runner": lease.get("runner"),
        "started_at": lease.get("started_at"),
        "ended_at": time.time(),
        "end_reason": end_reason,
        "last_phase": lease.get("phase"),
        "last_note": lease.get("note"),
    }
    history.append(entry)
    return history[-HISTORY_MAX:]


def _parse_wait(value: str | None) -> float | None:
    """--expected-wait-until accepts '+SECONDS' (relative) or an epoch float."""
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    try:
        if text.startswith("+"):
            return time.time() + float(text[1:])
        return float(text)
    except ValueError:
        raise SystemExit(f"invalid --expected-wait-until {value!r}; use +SECONDS or epoch")


def cmd_claim(repo_root: str, args) -> int:
    try:
        with _ClaimLock(repo_root):
            info = evaluate(repo_root)
            verdict = info["verdict"]
            # Read the RAW file (not evaluate()'s view, which nulls a released
            # tombstone) so history survives release -> re-claim.
            lease = read_lease(repo_root)
            if lease and str(lease.get("agent_id")) == args.agent_id:
                # Re-claim by the same agent refreshes in place (idempotent).
                pass
            elif verdict in LIVE_VERDICTS and not args.force_takeover:
                _emit(
                    args,
                    {
                        "claimed": False,
                        "reason": f"live owner {lease.get('agent_id')!r} (verdict {verdict})",
                        "verdict": verdict,
                        "lease": lease,
                    },
                )
                return EXIT_REFUSED
            elif verdict not in (VERDICT_NO_OWNER,) and not (
                args.takeover or args.force_takeover
            ):
                _emit(
                    args,
                    {
                        "claimed": False,
                        "reason": (
                            f"stale owner {lease.get('agent_id')!r} (verdict {verdict}); "
                            "pass --takeover to adopt it"
                        ),
                        "verdict": verdict,
                        "lease": lease,
                    },
                )
                return EXIT_REFUSED

            now = time.time()
            history = []
            prev_agent = str(lease.get("agent_id") or "").strip() if lease else ""
            if lease and prev_agent and prev_agent != args.agent_id:
                end_reason = (
                    f"taken_over_by={args.agent_id} verdict={verdict}"
                    + (" FORCED" if args.force_takeover and verdict in LIVE_VERDICTS else "")
                )
                history = _archive_to_history(lease, end_reason=end_reason)
            elif lease:
                history = lease.get("history") or []

            started_at = (
                lease.get("started_at")
                if lease and str(lease.get("agent_id")) == args.agent_id
                else now
            )
            new_lease = {
                "agent_id": args.agent_id,
                "surface": args.surface,
                "session_name": args.session_name,
                "runner": args.runner,
                "host": socket.gethostname(),
                "pid": args.pid,
                "workdir": args.workdir or os.getcwd(),
                "started_at": started_at,
                "updated_at": now,
                "heartbeat_count": 0,
                "phase": args.phase,
                "note": args.note,
                "expected_wait_until": None,
                "transcript_path": args.transcript or None,
                "history": history,
            }
            _write_lease(repo_root, new_lease)
            _emit(args, {"claimed": True, "verdict_before": verdict, "lease": new_lease})
            return EXIT_OK
    except ClaimContention as exc:
        _emit(args, {"claimed": False, "reason": str(exc)})
        return EXIT_REFUSED


def cmd_heartbeat(repo_root: str, args) -> int:
    lease = read_lease(repo_root)
    if not lease:
        _emit(args, {"ok": False, "reason": "no lease; claim first"})
        return EXIT_REFUSED
    if str(lease.get("agent_id")) != args.agent_id:
        _emit(
            args,
            {
                "ok": False,
                "reason": f"lease belongs to {lease.get('agent_id')!r}; stop mutating queue state",
            },
        )
        return EXIT_REFUSED
    lease["updated_at"] = time.time()
    lease["heartbeat_count"] = int(lease.get("heartbeat_count") or 0) + 1
    if args.phase:
        lease["phase"] = args.phase
    if args.note is not None:
        lease["note"] = args.note
    if args.pid is not None:
        lease["pid"] = args.pid
    if args.transcript:
        lease["transcript_path"] = args.transcript
    if args.expected_wait_until is not None:
        lease["expected_wait_until"] = _parse_wait(args.expected_wait_until)
    if args.clear_wait:
        lease["expected_wait_until"] = None
    _write_lease(repo_root, lease)
    _emit(args, {"ok": True, "lease": lease})
    return EXIT_OK


def cmd_release(repo_root: str, args) -> int:
    lease = read_lease(repo_root)
    if not lease:
        _emit(args, {"released": False, "reason": "no lease"})
        return EXIT_OK
    if str(lease.get("agent_id")) != args.agent_id and not args.force:
        _emit(
            args,
            {
                "released": False,
                "reason": f"lease belongs to {lease.get('agent_id')!r} (use --force to clear)",
            },
        )
        return EXIT_REFUSED
    history = _archive_to_history(lease, end_reason=args.end_reason or "released")
    tombstone = {"agent_id": None, "history": history, "released_at": time.time()}
    _write_lease(repo_root, tombstone)
    _emit(args, {"released": True, "end_reason": args.end_reason or "released"})
    return EXIT_OK


def cmd_status(repo_root: str, args) -> int:
    info = evaluate(repo_root)
    if args.json:
        print(json.dumps(info, separators=(",", ":")))
    else:
        lease = info.get("lease") or {}
        print(
            f"owner-lease: verdict={info['verdict']} agent={lease.get('agent_id')} "
            f"surface={lease.get('surface')} phase={lease.get('phase')} "
            f"age_s={info.get('seconds_since_activity')} may_claim={info.get('may_claim')}"
        )
        if lease.get("note"):
            print(f"note: {lease['note']}")
    return EXIT_OK


def _emit(args, payload: dict) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, separators=(",", ":")))
    else:
        print(json.dumps(payload, indent=2))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="landing_owner_guard.py",
        description="Host-global owner lease for the reasoning landing agent.",
    )
    ap.add_argument("--repo-root", default=None)
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common_identity(p):
        p.add_argument("--agent-id", required=True, help="agent/session id (lease identity)")
        # Accept --json in either position (`--json status` and `status --json`).
        # SUPPRESS keeps the subparser from clobbering a parent-parsed True with
        # its own False default when the flag came before the subcommand.
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p = sub.add_parser("claim", help="claim the lease (refuses a LIVE other owner)")
    common_identity(p)
    p.add_argument("--surface", default="claude-code", help="claude-code | codex | manual")
    p.add_argument("--session-name", default="")
    p.add_argument("--runner", default="manual", help="launchd-ensure | manual | codex-automation")
    p.add_argument("--pid", type=int, default=None)
    p.add_argument("--workdir", default=None)
    p.add_argument("--phase", default="startup")
    p.add_argument("--note", default="")
    p.add_argument("--transcript", default=None)
    p.add_argument("--takeover", action="store_true", help="adopt a STALE lease")
    p.add_argument(
        "--force-takeover",
        action="store_true",
        help="steal even a LIVE lease (operator emergencies only)",
    )

    p = sub.add_parser("heartbeat", help="refresh the lease (owner only)")
    common_identity(p)
    p.add_argument("--phase", default=None)
    p.add_argument("--note", default=None)
    p.add_argument("--pid", type=int, default=None)
    p.add_argument("--transcript", default=None)
    p.add_argument(
        "--expected-wait-until",
        default=None,
        help="'+SECONDS' or epoch; declares a bounded external wait (CI/deploy)",
    )
    p.add_argument("--clear-wait", action="store_true")

    p = sub.add_parser("release", help="release the lease (owner only; --force to clear)")
    common_identity(p)
    p.add_argument("--end-reason", default="released")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("status", help="liveness verdict (read-only)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = _repo_root(args.repo_root)
    if args.cmd == "claim":
        return cmd_claim(repo_root, args)
    if args.cmd == "heartbeat":
        return cmd_heartbeat(repo_root, args)
    if args.cmd == "release":
        return cmd_release(repo_root, args)
    if args.cmd == "status":
        return cmd_status(repo_root, args)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
