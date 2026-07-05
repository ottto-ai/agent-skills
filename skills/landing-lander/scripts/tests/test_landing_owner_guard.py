#!/usr/bin/env python3
"""Tests for landing_owner_guard.py (host-global owner lease) plus the
shared-state-root resolution and the lander's lease gate.

Runnable two ways (matching test_landing_lander.py):
  * pytest .agents/skills/landing-lander/scripts/tests/test_landing_owner_guard.py
  * python3 .agents/skills/landing-lander/scripts/tests/test_landing_owner_guard.py
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SKILL_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SKILL_SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ls = _load("lander_state")
guard = _load("landing_owner_guard")
lander = _load("landing_lander")


class Sandbox:
    """Isolated state dir + env seams, restored on exit."""

    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="owner-guard-test-"))
        self._saved_env: dict[str, str | None] = {}
        self.set("LANDING_LANDER_REPO_ROOT", str(self.tmp))
        self.set("LANDING_LANDER_STATE_DIR", str(self.tmp / ".local-state" / "landing-lander"))
        self.set("LANDING_LANDER_ACTIVE_OWNER", None)
        self.set("LANDING_OWNER_LEASE", None)
        self.set("LANDING_OWNER_FRESH_SECONDS", None)
        self.set("LANDING_OWNER_WAIT_GRACE_SECONDS", None)
        self.set("LANDING_LANDER_SKIP_LEASE_CHECK", None)
        self.set("LANDING_LANDER_SHARED_ROOT", None)
        lander.log.setLevel("CRITICAL")

    def set(self, key: str, val: str | None) -> None:
        if key not in self._saved_env:
            self._saved_env[key] = os.environ.get(key)
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val

    def restore(self) -> None:
        for key, val in self._saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

    @property
    def root(self) -> str:
        return str(self.tmp)


def _claim_args(agent_id: str, **over) -> argparse.Namespace:
    base = dict(
        agent_id=agent_id,
        surface="claude-code",
        session_name="test owner",
        runner="manual",
        pid=None,
        workdir=None,
        phase="startup",
        note="",
        transcript=None,
        takeover=False,
        force_takeover=False,
        json=True,
    )
    base.update(over)
    return argparse.Namespace(**base)


def _hb_args(agent_id: str, **over) -> argparse.Namespace:
    base = dict(
        agent_id=agent_id,
        phase=None,
        note=None,
        pid=None,
        transcript=None,
        expected_wait_until=None,
        clear_wait=False,
        json=True,
    )
    base.update(over)
    return argparse.Namespace(**base)


def _release_args(agent_id: str, **over) -> argparse.Namespace:
    base = dict(agent_id=agent_id, end_reason="test done", force=False, json=True)
    base.update(over)
    return argparse.Namespace(**base)


def _backdate_lease(root: str, seconds: float) -> None:
    lease = guard.read_lease(root)
    assert lease
    lease["updated_at"] = time.time() - seconds
    guard._write_lease(root, lease)


# --------------------------------------------------------------------------- #
# Guard basics.
# --------------------------------------------------------------------------- #
def test_claim_empty_then_live_status():
    sb = Sandbox()
    try:
        assert guard.evaluate(sb.root)["verdict"] == guard.VERDICT_NO_OWNER
        rc = guard.cmd_claim(sb.root, _claim_args("agent-a"))
        assert rc == guard.EXIT_OK
        info = guard.evaluate(sb.root)
        assert info["verdict"] == guard.VERDICT_LIVE
        assert info["lease"]["agent_id"] == "agent-a"
        assert info["may_claim"] is False
    finally:
        sb.restore()


def test_second_claim_refused_while_live():
    sb = Sandbox()
    try:
        assert guard.cmd_claim(sb.root, _claim_args("agent-a")) == guard.EXIT_OK
        rc = guard.cmd_claim(sb.root, _claim_args("agent-b"))
        assert rc == guard.EXIT_REFUSED
        # Even an explicit --takeover must not steal a LIVE lease.
        rc = guard.cmd_claim(sb.root, _claim_args("agent-b", takeover=True))
        assert rc == guard.EXIT_REFUSED
        assert guard.read_lease(sb.root)["agent_id"] == "agent-a"
        # Same-agent re-claim is an idempotent refresh, not a takeover.
        assert guard.cmd_claim(sb.root, _claim_args("agent-a")) == guard.EXIT_OK
    finally:
        sb.restore()


def test_heartbeat_owner_only():
    sb = Sandbox()
    try:
        assert guard.cmd_claim(sb.root, _claim_args("agent-a")) == guard.EXIT_OK
        assert guard.cmd_heartbeat(sb.root, _hb_args("agent-a", phase="batch")) == guard.EXIT_OK
        lease = guard.read_lease(sb.root)
        assert lease["phase"] == "batch"
        assert lease["heartbeat_count"] == 1
        assert guard.cmd_heartbeat(sb.root, _hb_args("agent-b")) == guard.EXIT_REFUSED
    finally:
        sb.restore()


def test_stale_lease_needs_takeover_flag_and_archives_history():
    sb = Sandbox()
    try:
        assert guard.cmd_claim(sb.root, _claim_args("agent-a", phase="merge_watch")) == guard.EXIT_OK
        _backdate_lease(sb.root, seconds=guard.fresh_seconds() + 60)
        assert guard.evaluate(sb.root)["verdict"] == guard.VERDICT_STALE
        # Plain claim refuses with a hint; --takeover adopts.
        assert guard.cmd_claim(sb.root, _claim_args("agent-b")) == guard.EXIT_REFUSED
        assert guard.cmd_claim(sb.root, _claim_args("agent-b", takeover=True)) == guard.EXIT_OK
        lease = guard.read_lease(sb.root)
        assert lease["agent_id"] == "agent-b"
        assert lease["history"], "previous owner must be archived"
        prev = lease["history"][-1]
        assert prev["agent_id"] == "agent-a"
        assert prev["last_phase"] == "merge_watch"
        assert "taken_over_by=agent-b" in prev["end_reason"]
    finally:
        sb.restore()


def test_dead_pid_is_takeable_immediately():
    sb = Sandbox()
    try:
        # Spawn a real short-lived process and let it exit -> dead pid.
        proc = subprocess.Popen(["true"])
        proc.wait()
        assert guard.cmd_claim(sb.root, _claim_args("agent-a", pid=proc.pid)) == guard.EXIT_OK
        info = guard.evaluate(sb.root)
        assert info["verdict"] == guard.VERDICT_STALE_DEAD_PID
        assert info["may_claim"] is True
        assert guard.cmd_claim(sb.root, _claim_args("agent-b", takeover=True)) == guard.EXIT_OK
    finally:
        sb.restore()


def test_expected_wait_keeps_live_then_expires():
    sb = Sandbox()
    try:
        sb.set("LANDING_OWNER_WAIT_GRACE_SECONDS", "0")
        assert guard.cmd_claim(sb.root, _claim_args("agent-a")) == guard.EXIT_OK
        assert (
            guard.cmd_heartbeat(
                sb.root, _hb_args("agent-a", phase="ci_wait", expected_wait_until="+3600")
            )
            == guard.EXIT_OK
        )
        _backdate_lease(sb.root, seconds=guard.fresh_seconds() + 60)
        assert guard.evaluate(sb.root)["verdict"] == guard.VERDICT_LIVE_WAIT
        # Expire the declared wait -> stale.
        lease = guard.read_lease(sb.root)
        lease["expected_wait_until"] = time.time() - 1
        guard._write_lease(sb.root, lease)
        assert guard.evaluate(sb.root)["verdict"] == guard.VERDICT_STALE
    finally:
        sb.restore()


def test_lander_marker_counts_as_activity():
    sb = Sandbox()
    try:
        assert guard.cmd_claim(sb.root, _claim_args("agent-a")) == guard.EXIT_OK
        _backdate_lease(sb.root, seconds=guard.fresh_seconds() + 120)
        assert guard.evaluate(sb.root)["verdict"] == guard.VERDICT_STALE
        # A fresh active-owner marker touch by the SAME session id revives liveness
        # (the Python lander touches it during long watch loops while the agent is
        # blocked inside the tool call and cannot heartbeat the lease).
        marker_path = Path(ls.state_dir(sb.root)) / "active-owner.json"
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps({"session_id": "agent-a", "updated_at": time.time()}), encoding="utf-8"
        )
        info = guard.evaluate(sb.root)
        assert info["verdict"] == guard.VERDICT_LIVE
        assert "lander_marker" in info["activity"]
        # A DIFFERENT session's marker must not revive this lease.
        marker_path.write_text(
            json.dumps({"session_id": "someone-else", "updated_at": time.time()}),
            encoding="utf-8",
        )
        assert guard.evaluate(sb.root)["verdict"] == guard.VERDICT_STALE
    finally:
        sb.restore()


def test_release_then_reclaim_preserves_history():
    sb = Sandbox()
    try:
        assert guard.cmd_claim(sb.root, _claim_args("agent-a")) == guard.EXIT_OK
        assert guard.cmd_release(sb.root, _release_args("agent-a")) == guard.EXIT_OK
        info = guard.evaluate(sb.root)
        assert info["verdict"] == guard.VERDICT_NO_OWNER
        assert info["may_claim"] is True
        # Non-owner release refuses without --force.
        assert guard.cmd_claim(sb.root, _claim_args("agent-b")) == guard.EXIT_OK
        assert guard.cmd_release(sb.root, _release_args("agent-x")) == guard.EXIT_REFUSED
        lease = guard.read_lease(sb.root)
        assert lease["agent_id"] == "agent-b"
        hist_agents = [h["agent_id"] for h in lease["history"]]
        assert "agent-a" in hist_agents
        assert None not in hist_agents, "released tombstone must not pollute history"
    finally:
        sb.restore()


# --------------------------------------------------------------------------- #
# Lander integration: the lease gates active mutation.
# --------------------------------------------------------------------------- #
def _active_args(session_id: str | None) -> argparse.Namespace:
    return argparse.Namespace(
        mode="active",
        session_id=session_id,
        session_name="t",
        session_source="t",
    )


def test_foreign_live_lease_blocks_active_mutation():
    sb = Sandbox()
    try:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_AGENT_OWNS_QUEUE", "1")
        assert guard.cmd_claim(sb.root, _claim_args("owner-1")) == guard.EXIT_OK
        # Different session -> refused with a routing hint.
        refusal = lander.foreign_live_lease_refusal(sb.root, _active_args("intruder"))
        assert refusal and "owner-1" in refusal
        ok, reason = lander.mutation_preconditions(sb.root, _active_args("intruder"))
        assert not ok and "owner-1" in (reason or "")
        # The lease owner itself passes the lease gate.
        assert lander.foreign_live_lease_refusal(sb.root, _active_args("owner-1")) is None
        # No session id at all is still blocked while someone owns the queue.
        assert lander.foreign_live_lease_refusal(sb.root, _active_args(None)) is not None
        # Stale lease no longer blocks.
        _backdate_lease(sb.root, seconds=guard.fresh_seconds() + 60)
        assert lander.foreign_live_lease_refusal(sb.root, _active_args("intruder")) is None
        # Escape hatch for tests/operators.
        assert guard.cmd_claim(sb.root, _claim_args("owner-1", takeover=True)) == guard.EXIT_OK
        sb.set("LANDING_LANDER_SKIP_LEASE_CHECK", "1")
        assert lander.foreign_live_lease_refusal(sb.root, _active_args("intruder")) is None
    finally:
        sb.restore()


def test_internal_owner_args_pass_lease_gate():
    """Regression: internal reconcile/recovery namespaces built by the drain loop
    must carry the owner's session identity, or the owner's OWN live lease would
    block its post-merge reconcile (autoreview P1 on the first patch)."""
    sb = Sandbox()
    try:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_AGENT_OWNS_QUEUE", "1")
        assert guard.cmd_claim(sb.root, _claim_args("owner-1")) == guard.EXIT_OK
        outer = _active_args("owner-1")
        internal = lander._owner_args(outer, integration_pr=1234)
        assert internal.session_id == "owner-1"
        assert internal.integration_pr == 1234
        ok, reason = lander.mutation_preconditions(sb.root, internal)
        assert ok, f"owner's internal call must pass the lease gate: {reason}"
        # A session-less internal namespace (the old bug) is refused.
        bare = lander._owner_args(argparse.Namespace(), integration_pr=1234)
        ok, reason = lander.mutation_preconditions(sb.root, bare)
        assert not ok and "owner-1" in (reason or "")
    finally:
        sb.restore()


def test_shadow_mode_ignores_lease():
    sb = Sandbox()
    try:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        assert guard.cmd_claim(sb.root, _claim_args("owner-1")) == guard.EXIT_OK
        args = argparse.Namespace(mode="shadow", session_id="x", session_name="t", session_source="t")
        ok, _reason = lander.mutation_preconditions(sb.root, args)
        assert ok
    finally:
        sb.restore()


# --------------------------------------------------------------------------- #
# Shared state root resolution.
# --------------------------------------------------------------------------- #
def test_shared_state_root_plain_dir_is_itself():
    sb = Sandbox()
    try:
        assert ls.shared_state_root(sb.root) == sb.root
    finally:
        sb.restore()


def test_shared_state_root_linked_worktree_resolves_to_main_checkout():
    tmp = Path(tempfile.mkdtemp(prefix="shared-root-test-"))
    main = tmp / "main"
    main.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}

    def git(*argv, cwd):
        subprocess.run(
            ["git", *argv],
            cwd=str(cwd),
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )

    git("init", "-q", "-b", "master", cwd=main)
    git("config", "user.email", "t@t", cwd=main)
    git("config", "user.name", "t", cwd=main)
    (main / "f.txt").write_text("x", encoding="utf-8")
    git("add", "f.txt", cwd=main)
    git("commit", "-q", "-m", "init", cwd=main)
    wt = tmp / "wt"
    git("worktree", "add", "-q", str(wt), "-b", "task", cwd=main)

    resolved_main = os.path.realpath(str(main))
    assert os.path.realpath(ls.shared_state_root(str(main))) == resolved_main
    assert os.path.realpath(ls.shared_state_root(str(wt))) == resolved_main
    # And the lease/lock paths from BOTH checkouts converge on one file.
    saved = os.environ.pop("LANDING_LANDER_STATE_DIR", None)
    saved_lock = os.environ.pop("LANDING_LANDER_LOCK", None)
    try:
        assert os.path.realpath(guard.lease_path(str(wt))) == os.path.realpath(
            guard.lease_path(str(main))
        )
        assert os.path.realpath(lander.lock_path(str(wt))) == os.path.realpath(
            lander.lock_path(str(main))
        )
    finally:
        if saved is not None:
            os.environ["LANDING_LANDER_STATE_DIR"] = saved
        if saved_lock is not None:
            os.environ["LANDING_LANDER_LOCK"] = saved_lock


# --------------------------------------------------------------------------- #
# Self-runner (no pytest dependency).
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"ERROR {name}: {exc!r}")
    sys.exit(1 if failures else 0)
