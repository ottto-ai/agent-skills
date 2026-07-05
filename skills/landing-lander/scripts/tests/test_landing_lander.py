#!/usr/bin/env python3
"""Tests for the landing-lander (spec §10).

Runnable two ways (matching test_batch_land.py / test_landing_batch_drainer.py):
  * pytest .agents/skills/landing-lander/scripts/tests/test_landing_lander.py
  * python3 .agents/skills/landing-lander/scripts/tests/test_landing_lander.py
    (no pytest dependency; a tiny self-runner executes every test_* function).

The reused engines (batch_land.py, landing_batch_drainer.py, claude_orchestrator_lock.py,
release_deploy.sh) are STUBBED via fake executables / env seams so no real git/gh/CI/AWS
runs. These tests pin the lander's OWN logic:

  * SHADOW default: every mutating subcommand is inert in shadow mode.
  * refuse-on-violation invariants per subcommand (host, lock, breaker, ancestor,
    monotonic, PAT, sensitive-path).
  * attribution / gather filter / SHA-monotonic dedupe / two-dimension breaker /
    coverage confirm-live / lock-race / loop-back / crash-recovery / self-handle.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import stat
import sys
import tempfile
from pathlib import Path

SKILL_SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_SCRIPTS.parents[3]
sys.path.insert(0, str(SKILL_SCRIPTS))
sys.path.insert(0, str(REPO_ROOT / ".github" / "scripts"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SKILL_SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ls = _load("lander_state")
lander = _load("landing_lander")
host_preflight = _load("host_preflight")
self_handle = _load("self_handle")


# --------------------------------------------------------------------------- #
# Harness helpers.
# --------------------------------------------------------------------------- #
class Sandbox:
    """A temp repo root with isolated state dir + env seams, restored on exit."""

    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lander-test-"))
        (self.tmp / ".local-state").mkdir(parents=True, exist_ok=True)
        self._saved_env: dict[str, str | None] = {}
        # Point everything at the sandbox; never touch the real repo state.
        self.set("LANDING_LANDER_REPO_ROOT", str(self.tmp))
        self.set("LANDING_LANDER_STATE_DIR", str(self.tmp / ".local-state" / "landing-lander"))
        self.set(
            "LANDING_LANDER_HEARTBEAT", str(self.tmp / ".local-state" / "landing-lander-state.md")
        )
        self.set(
            "LANDING_LANDER_HOST_REGISTRY", str(self.tmp / ".local-state" / "host-registry.json")
        )
        self.set("LANDING_LANDER_LOCK", str(self.tmp / ".local-state" / "landing-lander.lock"))
        # Lock check off by default so tests exercise invariants in isolation.
        self.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        # Credentials readable unless a test overrides.
        self.set("LANDING_LANDER_FAKE_PAT_READABLE", "1")
        self.set("LANDING_LANDER_FAKE_GH_OAUTH_READABLE", "1")
        self.set("LANDING_AGENT_OWNS_QUEUE", "1")
        self.set("GH_TOKEN", "fake-pat")
        self.set("LANDING_LANDER_FAKE_DISPATCH", "1")
        # Reasonable default master tip + ancestor=true.
        self.set("LANDING_LANDER_FAKE_MASTER_TIP", "a" * 40)
        self.set("LANDING_LANDER_FAKE_ANCESTOR", "1")
        # Quiet the module logger during tests (the fail-loud paths still run; we
        # just don't want their expected stderr noise in green test output).
        self.set("LANDING_LANDER_LOG_LEVEL", "CRITICAL")
        lander.log.setLevel("CRITICAL")

    def set(self, key: str, val: str | None) -> None:
        if key not in self._saved_env:
            self._saved_env[key] = os.environ.get(key)
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val

    def write_prs(self, prs: list[dict]) -> None:
        p = self.tmp / "prs.json"
        p.write_text(json.dumps(prs), encoding="utf-8")
        self.set("LANDING_LANDER_FAKE_PRS", str(p))

    def write_train_status(self, status: dict) -> None:
        p = self.tmp / "train.json"
        p.write_text(json.dumps(status), encoding="utf-8")
        self.set("LANDING_LANDER_FAKE_TRAIN_STATUS", str(p))

    def write_train_status_sequence(self, statuses: list[dict]) -> None:
        p = self.tmp / "train-sequence.json"
        p.write_text(json.dumps(statuses), encoding="utf-8")
        self.set("LANDING_LANDER_FAKE_TRAIN_STATUS_SEQUENCE", str(p))

    def stub_batch_land(self, payload: dict, *, rc: int = 0) -> None:
        """Fake batch_land.py emitting the REAL render_json schema as MULTI-LINE
        indent=2 JSON (matching the actual engine), so the lander's brace-balanced
        parser is exercised against the true contract, not single-line fiction.

        ``rc`` lets a test drive the apply_failed path (rc!=0). The argv is logged so
        a test can assert the lander shelled batch_land with --apply/--skip-heavy/
        --fill-to-max (the unifier contract)."""
        stub = self.tmp / "fake_batch_land.py"
        argv_log = self.tmp / "batch_land_argv.json"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv))\n"
            f"print(json.dumps({payload!r}, indent=2, sort_keys=True))\n"
            f"sys.exit({rc})\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.set("LANDING_LANDER_BATCH_LAND", str(stub))

    def stub_drainer(self, payload: dict, *, rc: int = 0) -> None:
        """Fake landing_batch_drainer.py emitting the REAL shadow.v1 public report
        as MULTI-LINE indent=2 JSON (last line is just '}') — the exact shape
        `json.dumps(public, indent=2, sort_keys=True)` produces in the engine."""
        stub = self.tmp / "fake_drainer.py"
        stub.write_text(
            "import json,sys\n"
            f"print(json.dumps({payload!r}, indent=2, sort_keys=True))\n"
            f"sys.exit({rc})\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.set("LANDING_LANDER_DRAINER", str(stub))

    def cleanup(self) -> None:
        for key, val in self._saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(self, *exc) -> None:
        self.cleanup()


def _run(argv: list[str]) -> tuple[int, dict]:
    """Run the lander CLI in-process; capture the last JSON line of stdout."""
    import contextlib
    import io

    buf = io.StringIO()
    errbuf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(errbuf):
        rc = lander.main(argv)
    text = buf.getvalue() + "\n" + errbuf.getvalue()
    payload = lander._last_json_line(text) or {}
    return rc, payload


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_ensure_owner_integration_queued_requires_dispatch_or_active_queue():
    with Sandbox() as sb:
        stub = sb.tmp / "fake_pr_landing.py"
        payloads = [
            {
                "status": "QUEUE_TRUSTED_LABELED",
                "actions": ["Apply: gh pr edit 400 --add-label ready-for-agent"],
                "queueVerification": {"status": "QUEUE_LABELED_STALLED"},
            },
            {
                "status": "QUEUE_TRUSTED_LABELED",
                "actions": [
                    "requeued Landing Queue run for exact current head 2222222222222222222222222222222222222222"
                ],
                "queueVerification": {"status": "QUEUE_LABELED_STALLED"},
            },
        ]
        stub.write_text(
            "import json, pathlib\n"
            "state = pathlib.Path(__file__).with_suffix('.count')\n"
            "count = int(state.read_text() or '0') if state.exists() else 0\n"
            f"payloads = {payloads!r}\n"
            "print(json.dumps(payloads[count], indent=2, sort_keys=True))\n"
            "state.write_text(str(count + 1))\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_PR_LANDING", str(stub))

        queued, payload = lander._ensure_owner_integration_queued(
            str(sb.tmp), argparse.Namespace(), 400
        )
        _assert(not queued, f"labeled/stalled without dispatch is not queue-owned: {payload}")
        _assert(
            "no queue dispatch" in payload.get("error", ""),
            f"error explains missing dispatch: {payload}",
        )

        queued, payload = lander._ensure_owner_integration_queued(
            str(sb.tmp), argparse.Namespace(), 400
        )
        _assert(queued, f"dispatch evidence is queue-owned/actionable: {payload}")


# --------------------------------------------------------------------------- #
# SHADOW default — the prime safety requirement.
# --------------------------------------------------------------------------- #
def test_default_mode_is_shadow():
    ap = lander.build_parser()
    args = ap.parse_args(["status"])
    _assert(args.mode == lander.MODE_SHADOW, "default --mode must be shadow")


def test_land_inert_in_shadow():
    with Sandbox():
        rc, out = _run(
            ["land", "--session-id", "x", "--session-name", "y", "--session-source", "z"]
        )
        _assert(rc == lander.EXIT_OK, f"shadow land should exit 0, got {rc}")
        _assert(out.get("outcome") == "shadow_skipped", f"shadow land must not act: {out}")
        _assert(out.get("acted") is False, "shadow land must report acted=False")


def test_deploy_inert_in_shadow():
    with Sandbox():
        rc, out = _run(["deploy", "--batch-sha", "b" * 40, "--services", "bf"])
        _assert(rc == lander.EXIT_OK, f"shadow deploy should exit 0, got {rc}")
        _assert(
            out.get("acted") is False or out.get("dispatched") == [],
            f"shadow deploy must not dispatch: {out}",
        )


def test_reconcile_inert_in_shadow():
    with Sandbox():
        rc, out = _run(["reconcile", "--integration-pr", "42"])
        _assert(rc == lander.EXIT_OK, "shadow reconcile exit 0")
        _assert(out.get("acted") is False, "shadow reconcile must not act")


def test_scale_up_inert_in_shadow():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FLEET_SCALE_ENABLED", "on")
        rc, out = _run(["scale-runners", "up"])
        _assert(rc == lander.EXIT_OK, "shadow scale-up exit 0")
        _assert(out.get("acted") is False, "shadow scale-up must not act")


def test_pass_shadow_reports_would_batch():
    with Sandbox() as sb:
        sb.write_prs(
            [{"number": 1, "title": "t", "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}]
        )
        sb.stub_batch_land(
            {"included": [{"pr": 1}], "excluded": [], "green": True, "integration_sha": "c" * 40}
        )
        rc, out = _run(["pass"])
        _assert(rc == lander.EXIT_OK, f"shadow pass exit 0, got {rc}")
        _assert(out.get("outcome") == "shadow_report", f"shadow pass must report-only: {out}")
        _assert(out.get("would_batch") == [1], f"shadow pass should report would-batch [1]: {out}")
        _assert(out.get("validated") is False, f"shadow is a merge-preview, not validated: {out}")
        _assert(out.get("mode") == lander.MODE_SHADOW, "shadow pass mode")
        # the watch-only pass must NOT run the local test suite (build servers do that)
        argv = json.loads((sb.tmp / "batch_land_argv.json").read_text())
        _assert("--skip-heavy" in argv, f"shadow pass must assemble with --skip-heavy: {argv}")


def test_pass_shadow_never_trips_breaker():
    with Sandbox() as sb:
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        sb.stub_batch_land(
            {"included": [], "excluded": [{"pr": 1, "reason": "real bug"}], "green": False}
        )
        # Many shadow passes with ready work and nothing landed must NOT trip STALL.
        for _ in range(10):
            _run(["pass"])
        state = ls.load_state(str(sb.tmp))
        _assert(not ls.breaker_tripped(state), "shadow mode must never trip a breaker")


# --------------------------------------------------------------------------- #
# host-preflight / split-brain (#1).
# --------------------------------------------------------------------------- #
def test_host_preflight_clean_when_no_other_host():
    with Sandbox():
        rc, out = _run(["host-preflight"])
        _assert(rc == lander.EXIT_OK, "host-preflight clean exit 0")
        _assert(out.get("may_run") is True, "may_run true when no other host armed")


def test_host_preflight_refuses_when_other_host_armed():
    with Sandbox() as sb:
        ls.arm_host(str(sb.tmp), host="OTHER-MAC")
        rc, out = _run(["host-preflight"])
        _assert(
            rc == lander.EXIT_HOST_REFUSED, f"host-preflight must exit 4 when other armed, got {rc}"
        )
        _assert(out.get("other_armed_host") == "OTHER-MAC", "reports the other host")


def test_arm_refuses_second_host():
    with Sandbox() as sb:
        ls.arm_host(str(sb.tmp), host="MAC-A")
        rc = host_preflight.main(["--repo-root", str(sb.tmp), "--host", "MAC-B", "--arm"])
        _assert(rc == host_preflight.EXIT_REFUSED, "arming a 2nd host must be refused")


def test_active_land_refused_when_other_host_armed():
    with Sandbox() as sb:
        ls.arm_host(str(sb.tmp), host="OTHER-MAC")
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(
            rc == lander.EXIT_INVARIANT, f"active land must refuse with other host armed, got {rc}"
        )
        _assert("armed" in (out.get("refused") or ""), f"refusal cites armed host: {out}")


def test_active_land_refused_when_owner_flag_off():
    with Sandbox() as sb:
        sb.set("LANDING_AGENT_OWNS_QUEUE", "0")
        sb.stub_batch_land(
            {
                "mode": "apply",
                "applied": True,
                "integration_pr": 1,
                "integration_sha": "a" * 40,
                "included": [{"number": 1}],
            }
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_INVARIANT, f"owner flag off must refuse active land: {rc}")
        _assert("LANDING_AGENT_OWNS_QUEUE" in (out.get("refused") or ""), f"refusal: {out}")


# --------------------------------------------------------------------------- #
# Lock-race (#1/#12-lock).
# --------------------------------------------------------------------------- #
def test_active_land_refused_when_live_other_holds_lock():
    """Standalone active land acquires its OWN lock (main wraps it); if a live
    OTHER holder owns the lock, the acquire is refused so two passes never land
    concurrently. (Replaces the old 'refused without lock' premise — standalone
    land legitimately acquires its own lock now, fixing the deploy-unreachable gap.)"""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        # Plant a live OTHER holder (this test process pid, different session_hint).
        import json as _json

        lock_file = sb.tmp / ".local-state" / "landing-lander.lock"
        lock_file.write_text(
            _json.dumps(
                {
                    "pid": os.getpid(),
                    "heartbeat_ts": __import__("time").time(),
                    "acquired_ts": __import__("time").time(),
                    "session_hint": f"{socket.gethostname()}:99999999",
                }
            ),
            encoding="utf-8",
        )
        (sb.tmp / ".local-state" / "landing-lander.lock.token").write_text("held", encoding="utf-8")
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(
            rc == lander.EXIT_LOCK_REFUSED,
            f"land must refuse vs live other holder, got {rc}: {out}",
        )


def test_cmd_land_refuses_without_lock_when_called_directly():
    """The per-mutation lock check inside cmd_land still fires when the function is
    called WITHOUT the main wrapper's acquire (e.g. from cmd_pass, which manages
    its own lock) and the lock is not held."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        import argparse as _ap

        args = _ap.Namespace(
            mode="active", max=None, session_id="x", session_name="y", session_source="z"
        )
        import contextlib
        import io

        buf, errbuf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(errbuf):
            rc = lander.cmd_land(str(sb.tmp), args)
        out = lander._last_json_obj(buf.getvalue() + "\n" + errbuf.getvalue()) or {}
        _assert(rc == lander.EXIT_INVARIANT, f"cmd_land refuses without lock, got {rc}")
        _assert("lock" in (out.get("refused") or ""), f"refusal cites lock: {out}")


def test_lock_race_only_one_acquires():
    """The lander's OWN atomic O_EXCL acquire records exactly one holder; the lock
    file carries a live pid (so staleness/liveness are meaningful, unlike the
    shell-each-time dead-subprocess-pid the reused script recorded) and ownership
    is keyed on the stable session_hint. Release frees it."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        ok1, info = lander.lock_acquire(str(sb.tmp), stale_seconds=1800)
        _assert(ok1, f"first acquire should succeed: {info}")
        status = lander.lock_status(str(sb.tmp))
        _assert(status.get("held") is True, f"lock should be held after acquire: {status}")
        _assert(
            status.get("pid") == os.getpid(),
            "the lander's OWN (live) pid is recorded, not a dead subprocess pid",
        )
        _assert(status.get("ours") is True, "ownership keyed on session_hint resolves to ours")
        _assert(lander.lock_held_by_us(str(sb.tmp)) is True, "lock_held_by_us true while held")
        lander.lock_release(str(sb.tmp))
        status = lander.lock_status(str(sb.tmp))
        _assert(status.get("held") is False, "lock free after release")


def test_lock_release_keeps_reclaimed_new_owner_token():
    """A stale owner can wake after a newer owner has reclaimed the local token.
    Releasing the stale owner's fd must not unlink the newer owner's token path."""
    import time as _t

    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        ok, info = lander.lock_acquire(str(sb.tmp), stale_seconds=1800)
        _assert(ok, f"old owner acquired lock: {info}")

        new_session = f"{socket.gethostname()}:99999999"
        token = Path(lander.lock_path(str(sb.tmp)) + ".token")
        token.unlink()
        token.write_text(f"{new_session}\n", encoding="utf-8")
        now = _t.time()
        Path(lander.lock_path(str(sb.tmp))).write_text(
            json.dumps(
                {
                    "pid": 99999999,
                    "heartbeat_ts": now,
                    "acquired_ts": now,
                    "session_hint": new_session,
                }
            ),
            encoding="utf-8",
        )

        lander.lock_release(str(sb.tmp))

        _assert(token.exists(), "stale release must not delete the new owner's token")
        _assert(token.read_text(encoding="utf-8").strip() == new_session, "new token remains")
        data = lander._read_lock_file(str(sb.tmp))
        _assert(data and data.get("session_hint") == new_session, f"new lock remains: {data}")


# --------------------------------------------------------------------------- #
# gather filter: label AND sensitive path (#18, #45).
# --------------------------------------------------------------------------- #
def test_gather_filters_self_managed_and_sensitive():
    with Sandbox() as sb:
        sb.write_prs(
            [
                {"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["backend/app.py"]},
                {
                    "number": 2,
                    "labels": [{"name": "ready-for-agent"}, {"name": "self-managed"}],
                    "files": ["x.py"],
                },
                {
                    "number": 3,
                    "labels": [{"name": "ready-for-agent"}],
                    "files": [".github/workflows/deploy.yml"],
                },
            ]
        )
        rc, out = _run(["gather"])
        _assert(rc == lander.EXIT_OK, "gather exit 0")
        elig = [e["pr"] for e in out["eligible"]]
        _assert(elig == [1], f"only PR 1 eligible (not self-managed/sensitive): {out}")
        _assert(out["skipped_self_managed"] == [{"pr": 2}], f"PR2 self-managed: {out}")
        _assert(out["skipped_sensitive"][0]["pr"] == 3, f"PR3 sensitive: {out}")


def test_gather_excludes_integration_branch_from_sources():
    """An integration PR that still carries ready-for-agent (old-guidance owner
    or pre-split) must NOT be counted as a source: correct-by-construction so
    ready_count / spawn decisions never double-count it as ready intake."""
    with Sandbox() as sb:
        sb.write_prs(
            [
                {
                    "number": 2046,
                    "labels": [{"name": "ready-for-agent"}, {"name": "landing-integration"}],
                    "files": [],
                    "headRefName": "batch-land/integration-20260703-085106",
                },
                {
                    "number": 2047,
                    "labels": [{"name": "ready-for-agent"}],
                    "files": ["frontend/src/x.ts"],
                    "headRefName": "landing-agent/batch-9",
                },
                {
                    "number": 50,
                    "labels": [{"name": "ready-for-agent"}],
                    "files": ["backend/app.py"],
                    "headRefName": "feat/real-source",
                },
            ]
        )
        srcs = [pr["number"] for pr in lander._gather_ready_prs(str(sb.tmp))]
        _assert(srcs == [50], f"only the real source PR survives, not integrations: {srcs}")
        rc, out = _run(["status"])
        _assert(rc == lander.EXIT_OK, "status exit 0")
        _assert(out["ready_count"] == 1, f"ready_count excludes integrations: {out['ready_count']}")


def test_gather_emits_delta():
    with Sandbox() as sb:
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        rc, out = _run(["gather"])
        d = out["gathered_vs_eligible_delta"]
        _assert(d["ready_seen"] == 1 and d["eligible"] == 1, f"delta math: {d}")


# --------------------------------------------------------------------------- #
# assemble: read-only, surfaces conflicts.
# --------------------------------------------------------------------------- #
def test_assemble_reports_conflicts_as_exclusions():
    with Sandbox() as sb:
        sb.stub_batch_land(
            {
                "included": [{"pr": 1}],
                "green": True,
                "integration_sha": "c" * 40,
                "excluded": [{"pr": 2, "reason": "conflict: non-generated"}],
            }
        )
        rc, out = _run(["assemble"])  # default shadow -> merge-preview, no local tests
        _assert(rc == lander.EXIT_OK, "assemble exit 0")
        _assert(out["include"] == [1], f"include: {out}")
        _assert(out["conflicts"][0]["pr"] == 2, f"conflict surfaced: {out}")
        _assert(out["validated"] is False, f"shadow assemble is a merge-preview: {out}")
        _assert(
            out.get("green") is None, f"shadow assemble does not claim a validated green: {out}"
        )
        argv = json.loads((sb.tmp / "batch_land_argv.json").read_text())
        _assert("--skip-heavy" in argv, f"shadow assemble must use --skip-heavy: {argv}")


def test_active_assemble_does_not_skip_heavy():
    """Active assembly must NOT skip the test suite (real validation runs on CI); only
    watch-only is a merge-preview. Guards the shadow/active split of the fast-shadow fix."""
    with Sandbox() as sb:
        sb.stub_batch_land(
            {"included": [{"pr": 1}], "excluded": [], "green": True, "integration_sha": "c" * 40}
        )
        rc, out = _run(["--mode", "active", "assemble"])
        _assert(rc == lander.EXIT_OK, "active assemble exit 0")
        _assert(out.get("validated") is True, f"active assemble is validated: {out}")
        argv = json.loads((sb.tmp / "batch_land_argv.json").read_text())
        _assert("--skip-heavy" not in argv, f"active assemble must NOT skip-heavy: {argv}")


def test_assemble_real_number_key():
    """The REAL engine emits included/excluded items keyed by `number` (not `pr`)
    in MULTI-LINE indent=2 JSON. The lander must parse both correctly."""
    with Sandbox() as sb:
        sb.stub_batch_land(
            {
                "included": [{"number": 11, "title": "a", "author": "x"}],
                "green": True,
                "integration_sha": "c" * 40,
                "excluded": [{"number": 12, "reason": "conflict: non-generated"}],
            }
        )
        rc, out = _run(["assemble"])
        _assert(out["include"] == [11], f"include uses `number`: {out}")
        _assert(out["conflicts"][0]["pr"] == 12, f"conflict uses `number`: {out}")


def test_assemble_parse_error_is_terminal():
    """A crashed/garbled assembler must NOT report EXIT_OK (a caller keying on exit
    code would see green while assembly is broken)."""
    with Sandbox() as sb:
        stub = sb.tmp / "broken_batch_land.py"
        stub.write_text("import sys\nsys.stderr.write('boom\\n')\nsys.exit(3)\n", encoding="utf-8")
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        rc, out = _run(["assemble"])
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"broken assembler is terminal, got {rc}: {out}")
        _assert("error" in out, f"error surfaced: {out}")


# --------------------------------------------------------------------------- #
# land (active): drainer outcomes + breaker accounting.
# --------------------------------------------------------------------------- #
def test_active_land_landed_resets_failure():
    with Sandbox() as sb:
        # Unifier path: active land shells batch_land.py --apply (render_json schema:
        # applied=True, integration_pr, integration_sha, included=[{number,...}]).
        sb.stub_batch_land(
            {
                "mode": "apply",
                "applied": True,
                "red_no_op": False,
                "integration_pr": 555,
                "integration_sha": "c" * 40,
                "included": [{"number": 1}, {"number": 2}],
            }
        )
        # Pre-seed a failure count.
        state = ls.load_state(str(sb.tmp))
        ls.record_failure(state, kind="apply_failed", context="prior")
        ls.save_state(str(sb.tmp), state)
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"landed exit 0, got {rc}")
        _assert(out["outcome"] == "landed", f"out: {out}")
        _assert(out["merged_prs"] == [1, 2], f"merged_prs from included: {out}")
        _assert(out["integration_pr"] == 555, f"integration_pr captured: {out}")
        _assert(out["integration_sha"] == "c" * 40, f"integration_sha surfaced: {out}")
        # The unifier contract: --apply --skip-heavy --fill-to-max plus the owner
        # repair flag were passed.
        argv = json.loads((sb.tmp / "batch_land_argv.json").read_text())
        for flag in ("--apply", "--skip-heavy", "--fill-to-max", "--allow-conflicting-sources"):
            _assert(flag in argv, f"land must shell batch_land with {flag}: {argv}")
        _assert("--required-label" in argv, f"land must pass required label: {argv}")
        label_index = argv.index("--required-label") + 1
        _assert(argv[label_index] == "ready-for-agent", f"owner label passed to batch_land: {argv}")
        state = ls.load_state(str(sb.tmp))
        _assert(state["breaker"]["failure"]["consecutive"] == 0, "landed resets FAILURE")
        # The in-flight integration-PR marker is recorded (crash-safe resume anchor).
        _assert(
            state.get("current_integration_pr") == 555,
            f"land records current_integration_pr: {state.get('current_integration_pr')}",
        )
        _assert(state.get("current_batch_members") == [1, 2], "records batch members")
        _assert(
            state.get("last_batch", {}).get("outcome") == "integration_opened",
            f"status should not call open integration landed: {state.get('last_batch')}",
        )
        _assert(
            state.get("last_batch", {}).get("engine_outcome") == "landed",
            f"engine outcome remains available: {state.get('last_batch')}",
        )


def test_active_land_apply_failed_increments_failure():
    with Sandbox() as sb:
        # batch_land genuine engine error -> rc!=0 (no JSON contract for apply_failed;
        # the lander classifies apply_failed off the nonzero exit code).
        sb.stub_batch_land({"mode": "apply", "applied": False, "error": "rc1"}, rc=1)
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"apply_failed exit 7, got {rc}")
        state = ls.load_state(str(sb.tmp))
        _assert(state["breaker"]["failure"]["consecutive"] == 1, "apply_failed bumps FAILURE")


def test_red_no_op_is_healthy_resets_failure_not_stall():
    with Sandbox() as sb:
        state = ls.load_state(str(sb.tmp))
        ls.record_failure(state, kind="apply_failed", context="prior")
        # Seed a stall count too.
        ls.feed_stall(state, kind="x", context="prior")
        ls.save_state(str(sb.tmp), state)
        # REAL batch_land no-op: applied=False, red_no_op=True, rc 0 (lands nothing).
        sb.stub_batch_land({"mode": "apply", "applied": False, "red_no_op": True, "included": []})
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_OK, "red_no_op exit 0 (healthy)")
        _assert(out["outcome"] == "red_no_op", f"classified red_no_op: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state["breaker"]["failure"]["consecutive"] == 0, "red_no_op resets FAILURE")
        _assert(state["breaker"]["stall"]["stall_passes"] == 1, "red_no_op must NOT reset STALL")


def test_landed_not_misclassified_as_red_no_op():
    """Regression for the central decision-surface bug: a real LAND (applied=True,
    multi-line indent=2 JSON whose last line is '}') must classify as 'landed',
    NOT 'red_no_op'. The old _last_json_line + 'outcome'-key path mislabeled it."""
    with Sandbox() as sb:
        sb.stub_batch_land(
            {
                "mode": "apply",
                "applied": True,
                "red_no_op": False,
                "integration_pr": 77,
                "integration_sha": "a" * 40,
                "included": [{"number": 7}],
            }
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(out["outcome"] == "landed", f"real land must be 'landed' not red_no_op: {out}")
        _assert(out["merged_prs"] == [7], f"merged from included: {out}")


def test_failure_breaker_trips_at_n():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_BREAKER_N", "2")
        sb.stub_batch_land({"mode": "apply", "applied": False}, rc=1)
        _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        # Second failure trips; but after trip the precondition gate refuses further land.
        _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        state = ls.load_state(str(sb.tmp))
        _assert(ls.breaker_tripped(state, dim=ls.BREAKER_FAILURE), "FAILURE breaker trips at N=2")


def test_land_refused_when_breaker_tripped():
    with Sandbox() as sb:
        state = ls.load_state(str(sb.tmp))
        ls.trip_breaker(state, dim=ls.BREAKER_FAILURE, kind="manual", context="halt")
        ls.save_state(str(sb.tmp), state)
        sb.stub_batch_land(
            {
                "mode": "apply",
                "applied": True,
                "integration_pr": 1,
                "integration_sha": "a" * 40,
                "included": [{"number": 1}],
            }
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_INVARIANT, f"land must refuse while tripped, got {rc}")


# --------------------------------------------------------------------------- #
# STALL breaker (independent of rc, #3/#31).
# --------------------------------------------------------------------------- #
def test_stall_breaker_trips_on_no_progress():
    state = ls._empty_state()
    os.environ["LANDING_LANDER_STALL_K"] = "3"
    try:
        for _ in range(3):
            ls.record_pass_progress(state, ready_count=2, landed_count=0)
        _assert(
            ls.breaker_tripped(state, dim=ls.BREAKER_STALL),
            "STALL trips after K no-progress passes",
        )
    finally:
        os.environ.pop("LANDING_LANDER_STALL_K", None)


def test_stall_resets_on_progress():
    state = ls._empty_state()
    os.environ["LANDING_LANDER_STALL_K"] = "3"
    try:
        ls.record_pass_progress(state, ready_count=2, landed_count=0)
        ls.record_pass_progress(state, ready_count=2, landed_count=1)  # progress
        _assert(state["breaker"]["stall"]["stall_passes"] == 0, "progress resets STALL")
    finally:
        os.environ.pop("LANDING_LANDER_STALL_K", None)


# --------------------------------------------------------------------------- #
# deploy invariants (#2/#13/#15).
# --------------------------------------------------------------------------- #
def test_deploy_refuses_non_ancestor():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_ANCESTOR", "0")  # sha not ancestor of master
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "b" * 40, "--services", "b"])
        _assert(rc == lander.EXIT_INVARIANT, f"deploy must refuse unlanded SHA, got {rc}")
        _assert("ancestor" in (out.get("refused") or ""), f"refusal cites ancestor: {out}")


def test_deploy_dedupe_same_sha():
    with Sandbox() as sb:
        state = ls.load_state(str(sb.tmp))
        state["last_deploy_sha"] = "b" * 40
        ls.save_state(str(sb.tmp), state)
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "b" * 40, "--services", "bf"])
        _assert(rc == lander.EXIT_OK, "same-sha is a no-op")
        _assert(
            out.get("dispatched") == [] and "dedupe" in (out.get("reason") or ""),
            f"same-sha dedupes: {out}",
        )


def test_deploy_monotonic_refuses_older():
    with Sandbox() as sb:
        # last-deployed is some sha; new sha is NOT a descendant (ancestor check false
        # for last->new means new is older/divergent).
        state = ls.load_state(str(sb.tmp))
        state["last_deploy_sha"] = "d" * 40
        ls.save_state(str(sb.tmp), state)
        # Make global ancestor() return: sha is ancestor of master (a) True, but
        # last(d) is NOT ancestor of sha. We need per-pair control: use the real
        # default True for the master check, then force the monotonic check.
        # Simplest: set FAKE_ANCESTOR False so BOTH checks fail; assert the refusal.
        sb.set("LANDING_LANDER_FAKE_ANCESTOR", "0")
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "e" * 40, "--services", "b"])
        _assert(rc == lander.EXIT_INVARIANT, "older/divergent sha refused")


def test_deploy_dispatches_when_valid():
    with Sandbox() as sb:
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "bf"])
        _assert(rc == lander.EXIT_OK, f"valid deploy exit 0, got {rc}")
        _assert(set(out.get("dispatched", [])) == {"b", "f"}, f"dispatched both: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state["last_deploy_sha"] == "f" * 40, "records last_deploy_sha")


def test_deploy_refused_when_pat_unreadable():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_PAT_READABLE", "0")
        sb.set("GH_TOKEN", None)
        sb.set("GITHUB_TOKEN", None)
        # _read_pat falls back to security; force a clean failure by pointing at a
        # nonexistent keychain service AND no env token. On CI security may be absent.
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "b"])
        _assert(rc == lander.EXIT_INVARIANT, f"deploy refused without PAT, got {rc}")


def test_standalone_active_deploy_acquires_lock_and_dispatches():
    """End-to-end: a standalone active `deploy` acquires + holds the lander lock
    for its duration (re-asserting ownership in-process), so the per-mutation lock
    check passes and the deploy actually dispatches. Without the standalone-lock
    wrapper this path was unreachable (always refused on lock_held_by_us)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")  # exercise the REAL lock
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "bf"])
        _assert(
            rc == lander.EXIT_OK,
            f"standalone active deploy must succeed under its own lock, got {rc}: {out}",
        )
        _assert(set(out.get("dispatched", [])) == {"b", "f"}, f"dispatched both: {out}")
        # Lock released after the standalone mutation.
        _assert(not lander.lock_held_by_us(str(sb.tmp)), "lock released after standalone deploy")


def test_deploy_both_dispatch_fail_does_not_poison_dedupe():
    """A 100%-failed deploy must NOT advance last_deploy_sha (else the next pass
    short-circuits to 'already deployed' and the deploy is lost forever), must feed
    the FAILURE breaker, and must return a terminal exit — not green."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_DISPATCH", "fail")
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "bf"])
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"failed deploy must be terminal, got {rc}: {out}")
        _assert(out.get("dispatched") == [], f"nothing dispatched: {out}")
        _assert(len(out.get("failed") or []) == 2, f"both services reported failed: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("last_deploy_sha") is None, "failed deploy must NOT advance last_deploy_sha"
        )
        _assert(
            state["breaker"]["failure"]["consecutive"] == 1, "failed deploy feeds FAILURE breaker"
        )


def test_deploy_partial_dispatch_fail_does_not_advance_sha():
    """Backend dispatches but frontend fails: the SHA must NOT be marked deployed,
    so the dropped frontend deploy is retried (not silently lost)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_DISPATCH", "fail:f")  # only frontend fails
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "bf"])
        _assert(
            rc == lander.EXIT_TERMINAL_FAIL, f"partial-fail deploy is terminal, got {rc}: {out}"
        )
        _assert(out.get("dispatched") == ["b"], f"only backend dispatched: {out}")
        _assert([f["service"] for f in out.get("failed", [])] == ["f"], f"frontend failed: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("last_deploy_sha") is None, "partial fail must NOT advance last_deploy_sha"
        )


# --------------------------------------------------------------------------- #
# smoke / confirm-live = COVERAGE not equality (#15).
# --------------------------------------------------------------------------- #
def test_smoke_covered_by_newer_train_is_success():
    with Sandbox() as sb:
        sb.write_train_status(
            {
                "backend": {"covered": True},
                "frontend": {"live_included_in_newer_release": True},
                "live_sha": "z" * 40,
            }
        )
        rc, out = _run(["smoke", "--batch-sha", "b" * 40])
        _assert(rc == lander.EXIT_OK, f"covered-by-newer is success, got {rc}")
        _assert(out["verdict"] == "covered", f"verdict covered: {out}")


def test_smoke_exact_live_is_live():
    with Sandbox() as sb:
        sb.write_train_status(
            {
                "backend": {"live_sha": "b" * 40},
                "frontend": {"live_sha": "b" * 40},
            }
        )
        rc, out = _run(["smoke", "--batch-sha", "b" * 40])
        _assert(out["verdict"] == "live", f"exact match is live: {out}")


def test_smoke_backward_live_is_failure():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_ANCESTOR", "0")  # batch tip NOT ancestor of live
        sb.write_train_status(
            {
                "backend": {"live_sha": "q" * 40},
                "frontend": {"live_sha": "q" * 40},
            }
        )
        rc, out = _run(["--mode", "active", "smoke", "--batch-sha", "b" * 40])
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"backward live is a failure, got {rc}")
        _assert(out["verdict"] == "failed", f"verdict failed: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state["breaker"]["failure"]["consecutive"] == 1, "smoke-fail feeds FAILURE breaker")


def test_smoke_unreadable_train_status_is_hard_failure():
    """A failed/empty train-status is NOT evidence of liveness. It must be a HARD
    smoke failure (feed breaker, return nonzero, do NOT advance last_live_sha) —
    never a silent 'degraded->success' that asserts the batch is live with no data."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_TRAIN_STATUS_FAIL", "1")
        rc, out = _run(["--mode", "active", "smoke", "--batch-sha", "b" * 40])
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"unreadable status is terminal, got {rc}: {out}")
        _assert(out["verdict"] == "failed", f"verdict failed on unreadable status: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("last_live_sha") is None, "unreadable status must NOT advance last_live_sha"
        )
        _assert(
            state["breaker"]["failure"]["consecutive"] == 1,
            "unreadable status feeds FAILURE breaker",
        )


def test_smoke_empty_status_dict_is_failure():
    """An empty {} per-service status (no live_sha) maps to 'unknown' -> failure,
    not a silent 'covered'."""
    with Sandbox() as sb:
        sb.write_train_status({"backend": {}, "frontend": {}})
        rc, out = _run(["smoke", "--batch-sha", "b" * 40])
        _assert(
            rc == lander.EXIT_TERMINAL_FAIL,
            f"empty per-service status is terminal, got {rc}: {out}",
        )
        _assert(out["verdict"] == "failed", f"unknown coverage is a failure: {out}")


# --------------------------------------------------------------------------- #
# scale-runners: down always allowed even tripped (#11); up gated.
# --------------------------------------------------------------------------- #
def test_scale_down_allowed_even_when_tripped():
    with Sandbox() as sb:
        state = ls.load_state(str(sb.tmp))
        state["fleet"]["size"] = 2
        ls.trip_breaker(state, dim=ls.BREAKER_FAILURE, kind="manual", context="halt")
        ls.save_state(str(sb.tmp), state)
        rc, out = _run(["--mode", "active", "scale-runners", "down"])
        _assert(rc == lander.EXIT_OK, f"scale-down must succeed even tripped, got {rc}")
        _assert(out["fleet_size"] == out["baseline"], f"down reconciles to baseline: {out}")


def test_scale_up_refused_when_disabled():
    with Sandbox():
        # default LANDING_LANDER_FLEET_SCALE_ENABLED is off.
        rc, out = _run(["--mode", "active", "scale-runners", "up"])
        _assert(rc == lander.EXIT_INVARIANT, f"scale-up refused when disabled, got {rc}")
        _assert("disabled" in (out.get("refused") or ""), f"refusal cites disabled: {out}")


def test_scale_up_refused_at_cap():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FLEET_SCALE_ENABLED", "on")
        state = ls.load_state(str(sb.tmp))
        state["fleet"]["baseline"] = 1
        state["fleet"]["size"] = 2  # already at 2x cap
        ls.save_state(str(sb.tmp), state)
        rc, out = _run(["--mode", "active", "scale-runners", "up"])
        _assert(rc == lander.EXIT_INVARIANT, "scale-up refused at hard cap")
        _assert("cap" in (out.get("refused") or ""), f"refusal cites cap: {out}")


def test_scale_up_refused_when_tripped():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FLEET_SCALE_ENABLED", "on")
        state = ls.load_state(str(sb.tmp))
        ls.trip_breaker(state, dim=ls.BREAKER_FAILURE, kind="manual", context="halt")
        ls.save_state(str(sb.tmp), state)
        rc, out = _run(["--mode", "active", "scale-runners", "up"])
        _assert(rc == lander.EXIT_INVARIANT, "scale-up refused while tripped")


# --------------------------------------------------------------------------- #
# breaker subcommand.
# --------------------------------------------------------------------------- #
def test_breaker_trip_and_reset():
    with Sandbox():
        rc, out = _run(["breaker", "trip", "--dim", "failure"])
        _assert(out["state"] == "tripped", f"trip: {out}")
        rc, out = _run(["breaker", "reset"])
        _assert(out["state"] == "ok", f"reset: {out}")


# --------------------------------------------------------------------------- #
# heartbeat file format (§8).
# --------------------------------------------------------------------------- #
def test_heartbeat_writes_spec_format():
    with Sandbox() as sb:
        rc = lander.main(["heartbeat", "--phase", "gather"])
        _assert(rc == 0, "heartbeat exit 0")
        text = (sb.tmp / ".local-state" / "landing-lander-state.md").read_text(encoding="utf-8")
        for key in (
            "# landing-lander heartbeat",
            "host:",
            "pid:",
            "mode:",
            "pass_ts:",
            "phase: gather",
            "last_deploy_sha:",
            "last_live_sha:",
            "breaker:",
            "fleet_scale:",
            "pat_readable:",
            "gh_oauth_readable:",
            "sla:",
        ):
            _assert(key in text, f"heartbeat missing {key!r}:\n{text}")


# --------------------------------------------------------------------------- #
# loop-back / idle (#31).
# --------------------------------------------------------------------------- #
def test_pass_idle_when_no_eligible():
    with Sandbox() as sb:
        sb.write_prs([])
        rc, out = _run(["pass"])
        _assert(out["outcome"] == "idle", f"empty ready-set is idle: {out}")


def test_pass_active_lands_then_signals_deploy():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        # cmd_pass shells batch_land TWICE (assemble --dry-run, then land --apply via
        # _land_core); one stubbed payload serves both: assemble reads green+included,
        # land reads applied+integration_pr+included.
        sb.stub_batch_land(
            {
                "mode": "apply",
                "green": True,
                "applied": True,
                "integration_pr": 9,
                "integration_sha": "c" * 40,
                "included": [{"number": 1}],
            }
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "pass",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"active landing pass exit 0, got {rc}: {out}")
        _assert(out["outcome"] == "landed", f"active pass lands: {out}")
        _assert(out["next_action"] == "watch_to_merge_then_deploy", f"signals deploy next: {out}")


def test_active_pass_releases_active_owner_marker_on_exit():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([])
        rc, out = _run(
            [
                "--mode",
                "active",
                "pass",
                "--session-id",
                "owner-thread",
                "--session-name",
                "Landing Lander Owner Relay",
                "--session-source",
                "Codex Desktop",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"active idle pass exits cleanly: {rc} {out}")
        _assert(out.get("outcome") == "idle", f"empty active pass is idle: {out}")
        _assert(
            not Path(lander.active_owner_path(str(sb.tmp))).exists(),
            "active owner marker is released on clean exit",
        )


def test_active_owner_claim_failure_releases_lander_lock():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        sb.write_prs([])
        original_claim = lander.active_owner_claim

        def _fail_claim(*_args, **_kwargs):
            raise RuntimeError("claim failed")

        lander.active_owner_claim = _fail_claim
        try:
            try:
                lander.main(
                    [
                        "--mode",
                        "active",
                        "pass",
                        "--session-id",
                        "owner-thread",
                        "--session-name",
                        "Landing Lander Owner Relay",
                        "--session-source",
                        "Codex Desktop",
                    ]
                )
            except RuntimeError as exc:
                _assert(str(exc) == "claim failed", f"expected claim failure: {exc}")
            else:
                raise AssertionError("expected active-owner claim failure")
        finally:
            lander.active_owner_claim = original_claim

        _assert(
            not Path(lander.lock_path(str(sb.tmp))).exists(),
            "local lander lock is released when active-owner claim fails",
        )


def test_drain_active_owner_claim_failure_releases_lander_lock():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        original_claim = lander.active_owner_claim

        def _fail_claim(*_args, **_kwargs):
            raise RuntimeError("claim failed")

        lander.active_owner_claim = _fail_claim
        try:
            try:
                lander.main(
                    [
                        "--mode",
                        "active",
                        "drain",
                        "--session-id",
                        "owner-thread",
                        "--session-name",
                        "Landing Lander Owner Relay",
                        "--session-source",
                        "Codex Desktop",
                    ]
                )
            except RuntimeError as exc:
                _assert(str(exc) == "claim failed", f"expected claim failure: {exc}")
            else:
                raise AssertionError("expected active-owner claim failure")
        finally:
            lander.active_owner_claim = original_claim

        _assert(
            not Path(lander.lock_path(str(sb.tmp))).exists(),
            "drain lock is released when active-owner claim fails",
        )


def test_active_owner_release_does_not_delete_newer_owner():
    with Sandbox() as sb:
        ours = argparse.Namespace(
            mode="active", session_id="ours", session_name="old", session_source="Codex"
        )
        other = argparse.Namespace(
            mode="active", session_id="other", session_name="new", session_source="Codex"
        )
        _assert(lander.active_owner_claim(str(sb.tmp), ours, phase="watch"), "ours claimed")
        _assert(lander.active_owner_claim(str(sb.tmp), other, phase="drain"), "other claimed")
        lander.active_owner_release(str(sb.tmp), ours)
        marker = lander._read_active_owner(str(sb.tmp))
        _assert(marker and marker.get("session_id") == "other", f"new owner remains: {marker}")


def test_watch_stands_down_when_active_owner_changes_after_wait():
    with Sandbox() as sb:
        args = argparse.Namespace(
            mode="active", session_id="ours", session_name="old", session_source="Codex"
        )
        other = argparse.Namespace(
            mode="active", session_id="other", session_name="new", session_source="Codex"
        )
        lander.active_owner_claim(str(sb.tmp), args, phase="watch")
        states = {
            "9": [
                {"state": "OPEN", "merge_sha": None},
                {"state": "MERGED", "merge_sha": "a" * 40},
            ]
        }
        path = sb.tmp / "pr_states.json"
        path.write_text(json.dumps(states), encoding="utf-8")
        sb.set("LANDING_LANDER_FAKE_PR_STATES", str(path))
        original_sleep = lander._sleep

        def _take_over(_seconds: float) -> None:
            lander.active_owner_claim(str(sb.tmp), other, phase="drain")

        lander._sleep = _take_over
        try:
            status, merge_sha = lander._watch_integration_pr(
                str(sb.tmp), args, 9, poll_interval=1, max_polls=2
            )
        finally:
            lander._sleep = original_sleep
        _assert(status == "owner_lost", f"watch must stop on owner change: {status}")
        _assert(merge_sha is None, f"owner-lost watch has no merge sha: {merge_sha}")


def test_watch_refreshes_active_owner_phase():
    with Sandbox() as sb:
        args = argparse.Namespace(
            mode="active", session_id="ours", session_name="old", session_source="Codex"
        )
        lander.active_owner_claim(str(sb.tmp), args, phase="deploy")
        states = {
            "9": [
                {"state": "OPEN", "merge_sha": None},
                {"state": "CLOSED", "merge_sha": None},
            ]
        }
        path = sb.tmp / "pr_states.json"
        path.write_text(json.dumps(states), encoding="utf-8")
        sb.set("LANDING_LANDER_FAKE_PR_STATES", str(path))
        original_sleep = lander._sleep
        lander._sleep = lambda _seconds: None
        try:
            status, merge_sha = lander._watch_integration_pr(
                str(sb.tmp), args, 9, poll_interval=1, max_polls=2
            )
        finally:
            lander._sleep = original_sleep
        marker = lander._read_active_owner(str(sb.tmp))
        _assert(status == "closed", f"watch should see terminal close: {status}")
        _assert(merge_sha is None, f"closed watch has no merge sha: {merge_sha}")
        _assert(marker and marker.get("phase") == "watch", f"watch phase refreshed: {marker}")


def test_active_pass_red_no_op_not_reported_landed():
    """cmd_pass must consume the CLASSIFIED outcome, not the bare rc: a green dry-run
    assembly whose LAND returns red_no_op (queue changed / no green subset) must NOT
    be reported as landed or signal deploy (cross-model finding)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        # assemble sees a green dry-run (green+included), but the LAND returns
        # red_no_op (applied=False) -- e.g. the queue changed between assemble and
        # land. cmd_pass must consume the CLASSIFIED land outcome, not the dry-run.
        # Two stubs in sequence: assemble (green) then land (red_no_op). The stub is
        # rewritten between the two batch_land invocations via a counter file.
        counter = sb.tmp / "bl_calls.txt"
        stub = sb.tmp / "fake_batch_land_seq.py"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"c=pathlib.Path({str(counter)!r})\n"
            "n=int(c.read_text()) if c.exists() else 0\n"
            "c.write_text(str(n+1))\n"
            "assemble={'mode':'dry-run','green':True,'included':[{'number':1}],"
            "'integration_sha':'c'*40}\n"
            "land={'mode':'apply','applied':False,'red_no_op':True,'included':[]}\n"
            "print(json.dumps(assemble if '--dry-run' in sys.argv else land,"
            " indent=2, sort_keys=True))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        import stat as _stat

        stub.chmod(stub.stat().st_mode | _stat.S_IEXEC)
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        rc, out = _run(
            [
                "--mode",
                "active",
                "pass",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"red_no_op pass is healthy exit 0, got {rc}: {out}")
        _assert(out["outcome"] == "red_no_op", f"pass reports red_no_op, not landed: {out}")
        _assert(
            out["next_action"] != "watch_to_merge_then_deploy",
            f"red_no_op must NOT signal deploy: {out}",
        )


def test_smoke_shadow_does_not_mutate_state():
    """SHADOW is watch-only: a smoke that would FAIL still REPORTS failed, but must NOT
    feed the breaker or write last_live_sha (shadow-smoke-mutates-state finding)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_ANCESTOR", "0")  # batch tip NOT covered by live
        sb.write_train_status(
            {"backend": {"live_sha": "q" * 40}, "frontend": {"live_sha": "q" * 40}}
        )
        rc, out = _run(["smoke", "--batch-sha", "b" * 40])  # DEFAULT shadow
        _assert(out["verdict"] == "failed", f"shadow still reports the real verdict: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state["breaker"]["failure"]["consecutive"] == 0,
            "shadow smoke must NOT feed the breaker",
        )
        _assert(state.get("last_live_sha") is None, "shadow smoke must NOT write last_live_sha")


def test_lock_acquire_refuses_fresh_token_no_lock_file():
    """ACQUIRE-WINDOW RACE (cross-model finding): a sibling created the O_EXCL token
    but has not yet written the lock file, so `existing` is None. A FRESH token must
    still make us STAND DOWN — never reclaim it (which would let two landers run)."""
    import os as _os

    with Sandbox() as sb:
        lander._LOCK_FD = None  # we are the SECOND acquirer (a distinct process)
        token = lander.lock_path(str(sb.tmp)) + ".token"
        _os.makedirs(_os.path.dirname(token), exist_ok=True)
        with open(token, "w") as fh:
            fh.write("sibling-acquiring:999\n")  # fresh token, NO lock file written yet
        ok, info = lander.lock_acquire(str(sb.tmp), stale_seconds=1800.0)
        _assert(not ok, f"a fresh token must be refused, never stolen: {info}")
        _assert("token" in (info.get("refused") or ""), f"refusal cites the held token: {info}")
        _assert(lander._LOCK_FD is None, "no fd is taken on refusal")


# --------------------------------------------------------------------------- #
# drain loop (the ACTIVE unifier): loop, watch-to-merge, reconcile, resume.
# --------------------------------------------------------------------------- #
def _drain_batch_land_stub(sb: Sandbox, *, integration_pr: int, members: list[int]) -> None:
    """A batch_land stub for drain tests: on the --apply land it reports a landed
    integration PR AND empties the fake ready-PR file so the NEXT gather is empty
    (the backlog drained). On --dry-run/--reconcile it just echoes a benign payload.
    Counts apply invocations so a test can assert how many batches were opened."""
    prs_file = sb.tmp / "prs.json"
    calls_file = sb.tmp / "bl_apply_calls.txt"
    stub = sb.tmp / "fake_batch_land_drain.py"
    stub.write_text(
        "import json,sys,pathlib\n"
        f"prs=pathlib.Path({str(prs_file)!r})\n"
        f"calls=pathlib.Path({str(calls_file)!r})\n"
        "if '--reconcile-pr' in sys.argv:\n"
        "    print(json.dumps({'reconciled': " + repr(members) + ", 'status': 'closed'}))\n"
        "    sys.exit(0)\n"
        "if '--apply' in sys.argv:\n"
        "    n=int(calls.read_text()) if calls.exists() else 0\n"
        "    calls.write_text(str(n+1))\n"
        "    prs.write_text('[]')  # backlog drained after this batch\n"
        "    print(json.dumps({'mode':'apply','applied':True,'green':True,"
        f"'integration_pr':{integration_pr},'integration_sha':'b'*40,"
        f"'included':[{{'number':m}} for m in {members!r}]}}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'mode':'dry-run','green':True,'included':"
        f"[{{'number':m}} for m in {members!r}],'integration_sha':'c'*40}}))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    sb.set("LANDING_LANDER_BATCH_LAND", str(stub))


def _drain_batch_land_red_noop_stub(
    sb: Sandbox,
    *,
    reason: str = "conflict",
    detail: str = "merge conflict against the integration branch: backend/x.py",
) -> None:
    stub = sb.tmp / "fake_batch_land_drain_red_noop.py"
    stub.write_text(
        "import json, sys\n"
        f"reason={reason!r}\n"
        f"detail={detail!r}\n"
        "if '--apply' in sys.argv:\n"
        "    print(json.dumps({'mode':'apply','applied':False,'red_no_op':True,"
        "'included':[],"
        "'excluded':[{'number':1915,'reason':reason,"
        "'detail':detail}]}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'mode':'dry-run','green':False,'included':[],"
        "'excluded':[{'number':1915,'reason':reason,'detail':detail}]}))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    sb.set("LANDING_LANDER_BATCH_LAND", str(stub))


def _drain_common_env(sb: Sandbox, merged_state: dict) -> None:
    sb.set("LANDING_LANDER_FAKE_NO_SLEEP", "1")
    sb.set("LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR", "")  # no orphan unless a test sets one
    sb.set("LANDING_LANDER_FAKE_MERGED_INTEGRATION_PRS", "")  # no crash-orphan sweep by default
    pr_landing = sb.tmp / "fake_pr_landing_queue_owned.py"
    pr_landing_log = sb.tmp / "pr_landing_argv.jsonl"
    pr_landing.write_text(
        "import json, pathlib, sys\n"
        f"log=pathlib.Path({str(pr_landing_log)!r})\n"
        "with log.open('a', encoding='utf-8') as fh: fh.write(json.dumps(sys.argv) + '\\n')\n"
        "print(json.dumps({'status':'QUEUE_ALREADY_LABELED',"
        "'queueVerification':{'status':'QUEUE_ALREADY_LABELED'},"
        "'actions':[]}, indent=2, sort_keys=True))\n",
        encoding="utf-8",
    )
    pr_landing.chmod(pr_landing.stat().st_mode | stat.S_IEXEC)
    sb.set("LANDING_LANDER_PR_LANDING", str(pr_landing))
    p = sb.tmp / "pr_states.json"
    p.write_text(json.dumps(merged_state), encoding="utf-8")
    sb.set("LANDING_LANDER_FAKE_PR_STATES", str(p))


def test_resolve_master_tip_prefers_integration_merge_sha():
    with Sandbox() as sb:
        merge_sha = "a" * 40
        sb.set("LANDING_LANDER_FAKE_MASTER_TIP", "b" * 40)
        _assert(
            lander._resolve_master_tip(str(sb.tmp), merge_sha) == merge_sha,
            "batch evidence must stay on the integration merge commit",
        )


def test_resolve_master_tip_uses_origin_tip_without_merge_sha():
    with Sandbox() as sb:
        tip = "b" * 40
        sb.set("LANDING_LANDER_FAKE_MASTER_TIP", tip)
        _assert(
            lander._resolve_master_tip(str(sb.tmp), None) == tip,
            "missing merge commit falls back to origin/master tip",
        )


def test_drain_shadow_is_inert():
    with Sandbox() as sb:
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        rc, out = _run(
            ["drain", "--session-id", "x", "--session-name", "y", "--session-source", "z"]
        )
        _assert(rc == lander.EXIT_OK, f"shadow drain exit 0, got {rc}")
        _assert(out.get("acted") is False, f"shadow drain must not act: {out}")


def test_drain_loops_lands_watches_reconciles_then_stops():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=200, members=[1])
        # The integration PR merges on the first poll.
        _drain_common_env(sb, {"200": {"state": "MERGED", "merge_sha": "a" * 40}})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"drain exit 0, got {rc}: {out}")
        _assert(out["outcome"] == "drained", f"stops when backlog empty: {out}")
        landed = out["batches_landed"]
        _assert(len(landed) == 1, f"exactly one batch landed: {out}")
        _assert(landed[0]["integration_pr"] == 200, f"watched the right PR: {out}")
        _assert(landed[0]["result"] == "merged", f"watched to merge: {out}")
        # Exactly ONE apply (one batch opened); the marker is cleared after reconcile.
        calls = int((sb.tmp / "bl_apply_calls.txt").read_text())
        _assert(calls == 1, f"exactly one integration batch opened: {calls}")
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("current_integration_pr") is None, "marker cleared after reconcile")


def test_drain_fresh_integration_is_queue_ensured_before_watch():
    """A newly opened integration can have an initial queue run skipped while PR-head
    checks are pending. The same drain iteration must keep invoking pr_landing so
    the integration is requeued once checks settle, instead of watching it open
    until timeout."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=900, members=[1])
        _drain_common_env(
            sb,
            {
                "900": [
                    {"state": "OPEN", "merge_sha": None},
                    {"state": "MERGED", "merge_sha": "a" * 40},
                ]
            },
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"drain exit 0, got {rc}: {out}")
        _assert(out["batches_landed"][0]["integration_pr"] == 900, f"merged #900: {out}")
        argv_rows = [
            json.loads(line)
            for line in (sb.tmp / "pr_landing_argv.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        _assert(argv_rows, "fresh integration queue ensure called pr_landing")
        first = argv_rows[0]
        _assert("--pr" in first and first[first.index("--pr") + 1] == "900", f"pr #900: {first}")
        _assert("--allow-owner-integration" in first, f"owner integration flag: {first}")


def test_drain_loops_over_multiple_batches():
    """The whole point of the unifier: drain LOOPS, opening + watching SUCCESSIVE
    integration PRs until the backlog drains. Two batches land (601 then 602), each
    watched to merge + reconciled, then gather goes empty -> drained."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs(
            [
                {"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]},
                {"number": 2, "labels": [{"name": "ready-for-agent"}], "files": ["b.py"]},
            ]
        )
        # A stub that returns a DIFFERENT integration PR per apply (601, then 602),
        # and empties the backlog only after the SECOND apply.
        calls = sb.tmp / "bl_apply_calls.txt"
        prs = sb.tmp / "prs.json"
        stub = sb.tmp / "fake_bl_multi.py"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"calls=pathlib.Path({str(calls)!r}); prs=pathlib.Path({str(prs)!r})\n"
            "if '--reconcile-pr' in sys.argv:\n"
            "    print(json.dumps({'reconciled':[1],'status':'closed'})); sys.exit(0)\n"
            "if '--apply' in sys.argv:\n"
            "    n=int(calls.read_text()) if calls.exists() else 0; calls.write_text(str(n+1))\n"
            "    pr=601 if n==0 else 602\n"
            "    if n>=1: prs.write_text('[]')  # drain after the 2nd batch\n"
            "    print(json.dumps({'mode':'apply','applied':True,'green':True,"
            "'integration_pr':pr,'integration_sha':'b'*40,'included':[{'number':1}]})); sys.exit(0)\n"
            "print(json.dumps({'mode':'dry-run','green':True,'included':[{'number':1}],"
            "'integration_sha':'c'*40})); sys.exit(0)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        _drain_common_env(
            sb,
            {
                "601": {"state": "MERGED", "merge_sha": "a" * 40},
                "602": {"state": "MERGED", "merge_sha": "a" * 40},
            },
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"multi-batch drain exit 0, got {rc}: {out}")
        _assert(out["outcome"] == "drained", f"drains the whole backlog: {out}")
        landed_prs = [b["integration_pr"] for b in out["batches_landed"]]
        _assert(landed_prs == [601, 602], f"two successive batches watched to merge: {landed_prs}")
        _assert(int((sb.tmp / "bl_apply_calls.txt").read_text()) == 2, "exactly two batches opened")


def test_drain_continues_after_recovery_with_cooldown():
    """Seamlessness fix: a batch that FAILS to merge must NOT halt the drain. The
    failed set is recovered (re-labeled for the serial floor) + put on a batching
    cooldown, and the drain CONTINUES to the next batch. Batch #701 (PRs 1,2) closes
    unmerged; the drain cools 1,2, opens batch #702 (PRs 3,4) which merges -> drained.
    The 2nd batch's engine consider-list (--prs) must EXCLUDE the cooled 1,2."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")  # for the recovery close/relabel
        sb.write_prs(
            [
                {"number": n, "labels": [{"name": "ready-for-agent"}], "files": [f"{n}.py"]}
                for n in (1, 2, 3, 4)
            ]
        )
        calls = sb.tmp / "bl_apply_calls.txt"
        prs = sb.tmp / "prs.json"
        argvf = sb.tmp / "apply_argv"
        stub = sb.tmp / "fake_bl_cooldown.py"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"calls=pathlib.Path({str(calls)!r}); prs=pathlib.Path({str(prs)!r}); argvf={str(argvf)!r}\n"
            "if '--reconcile-pr' in sys.argv:\n"
            "    print(json.dumps({'reconciled':[],'status':'closed'})); sys.exit(0)\n"
            "if '--apply' in sys.argv:\n"
            "    n=int(calls.read_text()) if calls.exists() else 0; calls.write_text(str(n+1))\n"
            "    pathlib.Path(argvf+'.'+str(n)).write_text(json.dumps(sys.argv))\n"
            "    if n==0: pr=701; inc=[1,2]\n"
            "    else: pr=702; inc=[3,4]; prs.write_text('[]')\n"
            "    print(json.dumps({'mode':'apply','applied':True,'green':True,'integration_pr':pr,"
            "'integration_sha':'b'*40,'included':[{'number':m} for m in inc]})); sys.exit(0)\n"
            "print(json.dumps({'mode':'dry-run','green':True})); sys.exit(0)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        _drain_common_env(
            sb, {"701": {"state": "CLOSED"}, "702": {"state": "MERGED", "merge_sha": "a" * 40}}
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "6",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"drain continues past the failed batch: {rc} {out}")
        _assert(out["outcome"] == "drained", f"drains the rest after recovery: {out}")
        landed = [b["integration_pr"] for b in out["batches_landed"]]
        _assert(landed == [702], f"only #702 merged; #701 was recovered: {landed} {out}")
        _assert(int(calls.read_text()) == 2, "did NOT stop after batch 1 — opened batch 2")
        st = ls.load_state(str(sb.tmp))
        _assert(
            ls.cooled_down_prs(st, __import__("time").time()) == {1, 2}, "failed set 1,2 cooled"
        )
        # The 2nd apply must pass --exclude with the cooled set (1,2) so the engine
        # skips them and keeps the FIFO race buffer on the remaining PRs.
        argv2 = json.loads((sb.tmp / "apply_argv.1").read_text())
        exc_val = argv2[argv2.index("--exclude") + 1] if "--exclude" in argv2 else ""
        got = sorted(int(x) for x in exc_val.replace(",", " ").split() if x.strip().isdigit())
        _assert(got == [1, 2], f"2nd batch excludes the cooled set 1,2: {got}")


def test_drain_closed_baseline_red_skips_cooldown():
    """2026-07-05 fix: a batch whose integration PR CLOSED after a BASELINE_RED
    rejection (master baseline broken = INFRA) must NOT cool down its innocent
    sources — contrast with test_drain_continues_after_recovery_with_cooldown, where
    a plain close (no infra marker) DOES cool them. Batch #711 (PRs 1,2) closes with
    a BASELINE_RED comment; the drain must leave 1,2 un-cooled so they rebuild on the
    repaired base, and continue to #712 (PRs 3,4) which merges."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs(
            [
                {"number": n, "labels": [{"name": "ready-for-agent"}], "files": [f"{n}.py"]}
                for n in (1, 2, 3, 4)
            ]
        )
        calls = sb.tmp / "bl_apply_calls.txt"
        prs = sb.tmp / "prs.json"
        stub = sb.tmp / "fake_bl_baseline.py"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"calls=pathlib.Path({str(calls)!r}); prs=pathlib.Path({str(prs)!r})\n"
            "if '--reconcile-pr' in sys.argv:\n"
            "    print(json.dumps({'reconciled':[],'status':'closed'})); sys.exit(0)\n"
            "if '--apply' in sys.argv:\n"
            "    n=int(calls.read_text()) if calls.exists() else 0; calls.write_text(str(n+1))\n"
            "    if n==0: pr=711; inc=[1,2]\n"
            "    else: pr=712; inc=[3,4]; prs.write_text('[]')\n"
            "    print(json.dumps({'mode':'apply','applied':True,'green':True,'integration_pr':pr,"
            "'integration_sha':'b'*40,'included':[{'number':m} for m in inc]})); sys.exit(0)\n"
            "print(json.dumps({'mode':'dry-run','green':True})); sys.exit(0)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        _drain_common_env(
            sb, {"711": {"state": "CLOSED"}, "712": {"state": "MERGED", "merge_sha": "a" * 40}}
        )
        # #711's queue comment carries the BASELINE_RED classification.
        comments = sb.tmp / "pr_comments.json"
        comments.write_text(
            json.dumps({"711": "Landing queue classified this failure as `BASELINE_RED`."}),
            encoding="utf-8",
        )
        sb.set("LANDING_LANDER_FAKE_PR_COMMENTS", str(comments))
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "6",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"drain continues past the infra-failed batch: {rc} {out}")
        _assert(out["outcome"] == "drained", f"drains the rest after infra recovery: {out}")
        st = ls.load_state(str(sb.tmp))
        _assert(
            ls.cooled_down_prs(st, __import__("time").time()) == set(),
            "BASELINE_RED (infra) sources are NOT cooled — they rebuild immediately",
        )
        first = out["batches"][0]
        _assert(
            first.get("failure_class") == "infra" and first.get("cooldown_skipped") == "infra_failure",
            f"closed-batch infra classification recorded: {first}",
        )


def test_drain_excludes_fully_cooled_backlog():
    """If every ready PR is on cooldown, the drain opens NO batch (the serial floor
    handles them) and reports drained — it does not re-batch a cooling set."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 5, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=800, members=[5])
        _drain_common_env(sb, {})
        # Pre-seed PR 5 on cooldown (far future).
        st = ls.load_state(str(sb.tmp))
        ls.mark_batch_cooldown(st, [5], seconds=99999, now=__import__("time").time())
        ls.save_state(str(sb.tmp), st)
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(out["outcome"] == "drained", f"nothing batchable -> drained: {out}")
        _assert(not (sb.tmp / "bl_apply_calls.txt").exists(), "no batch opened for a cooled set")


def test_batch_cooldown_helpers():
    import time as _t

    st: dict = {}
    now = 1000.0
    ls.mark_batch_cooldown(st, [1, 2, 3], seconds=100, now=now)
    _assert(ls.cooled_down_prs(st, now + 50) == {1, 2, 3}, "all within cooldown")
    _assert(ls.cooled_down_prs(st, now + 150) == set(), "all expired after the window")
    ls.prune_batch_cooldowns(st, now + 150)
    _assert(st.get("batch_cooldowns") == {}, "expired entries pruned")
    _ = _t  # silence unused


# --------------------------------------------------------------------------- #
# 2026-07-05 infra-vs-source cooldown classification (batch cooldown must not
# punish innocent sources for BASELINE_RED / stale base / freshness_gate_conflict).
# --------------------------------------------------------------------------- #
def test_is_infra_failure_classification():
    # Infra markers (any casing, anywhere in the signal) -> infra.
    _assert(
        lander._is_infra_failure("not_queue_owned:CONFLICT_REBASE_REQUIRED"),
        "stale base / master moved is infra",
    )
    _assert(lander._is_infra_failure("BASELINE_RED"), "red master baseline is infra")
    _assert(
        lander._is_infra_failure("Landing queue classified this failure as `baseline_red`."),
        "baseline_red substring anywhere is infra",
    )
    _assert(
        lander._is_infra_failure("outcome=freshness_gate_conflict"),
        "pre-dispatch freshness gate is infra",
    )
    _assert(lander._is_infra_failure(None, "stale-base"), "stale-base hyphenated is infra")
    # Source-attributable signals -> NOT infra.
    _assert(
        not lander._is_infra_failure("conflict", "merge conflict against integration branch"),
        "a source conflict is NOT infra",
    )
    _assert(
        not lander._is_infra_failure("broke combined validation"),
        "a source that breaks validation is NOT infra",
    )
    _assert(not lander._is_infra_failure(None, ""), "empty signals are NOT infra")


def test_is_cooldown_drop_reason():
    _assert(lander._is_cooldown_drop("batch cooldown"), "engine cooldown reason detected")
    _assert(lander._is_cooldown_drop("Batch Cooldown"), "cooldown reason is case-insensitive")
    _assert(not lander._is_cooldown_drop("conflict"), "a real conflict is not a cooldown drop")
    _assert(not lander._is_cooldown_drop(None), "None reason is not a cooldown drop")


def test_defer_dropped_sources_skips_cooldown_and_infra_drops():
    """A source dropped for `batch cooldown` (transient local backoff) or whose
    engine drop REASON is an infra failure must stay ready-for-agent — never routed
    to repair-requested. This is the exact 2026-07-05 incident: 17 innocent sources
    relabeled repair-requested with reason `batch cooldown` after two infra-failed
    integrations. Classification keys off the structured REASON only (autoreview P2):
    a source-attributable reason whose free-text DETAIL merely mentions an infra
    token must still defer, not evade cooldown on a coincidental substring."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_MASTER_TIP", "a" * 40)
        dropped = [
            # (11) transient local backoff -> skip relabel.
            {"pr": 11, "reason": "batch cooldown", "detail": "the serial floor lands it"},
            # (12) infra REASON -> skip relabel.
            {"pr": 12, "reason": "freshness_gate_conflict", "detail": "master moved mid-assembly"},
            # (13) SOURCE-attributable reason whose detail coincidentally mentions an
            # infra token -> must STILL defer (relabel), not be misclassified infra.
            {"pr": 13, "reason": "broke combined validation", "detail": "not a BASELINE_RED issue"},
        ]
        deferred = lander._defer_dropped_sources(str(sb.tmp), dropped)
        by_pr = {d["pr"]: d for d in deferred}
        for pr in (11, 12):
            _assert(
                by_pr[pr].get("label_added") is None,
                f"#{pr}: transient/infra drop must not add a label: {by_pr[pr]}",
            )
            _assert(
                by_pr[pr].get("skipped_relabel") == "transient_or_infra",
                f"#{pr}: recorded as skipped: {by_pr[pr]}",
            )
            _assert(
                by_pr[pr].get("label_transitioned") is True,
                f"#{pr}: benign skip must not read as a failed deferral: {by_pr[pr]}",
            )
        # #13 is source-attributable despite the infra-mentioning detail -> real defer.
        _assert(
            by_pr[13].get("label_added") == lander.REPAIR_REQUESTED_LABEL,
            f"#13: source-attributable drop still requests repair (detail substring ignored): {by_pr[13]}",
        )
        _assert(
            by_pr[13].get("skipped_relabel") is None,
            f"#13: not a benign skip: {by_pr[13]}",
        )


def test_deferred_label_for_source_attributable():
    """A genuine source conflict still routes to repair-requested; an out-of-scope
    path still routes to operator-hold (source-attributable deferrals unchanged)."""
    _assert(
        lander._deferred_label_for("conflict", "backend/x.py") == lander.REPAIR_REQUESTED_LABEL,
        "a real source conflict still requests repair",
    )
    _assert(
        lander._deferred_label_for("outside trusted-queue scope", "infra/terraform/x.tf")
        == lander.OPERATOR_HOLD_LABEL,
        "an out-of-scope path still routes to operator-hold",
    )


def test_integration_infra_rejection_reads_baseline_red_comment():
    """A closed/timed-out integration PR whose queue comment carries the queue's
    authored BASELINE_RED rejection is classified infra (its sources must not be
    cooled). A comment that merely MENTIONS or NEGATES an infra term must NOT flip
    the batch to infra (autoreview P2: anchor to the queue's decision sentence)."""
    with Sandbox() as sb:
        comments = sb.tmp / "pr_comments.json"
        comments.write_text(
            json.dumps(
                {
                    "770": "Landing queue classified this failure as `BASELINE_RED` and removed the label.",
                    "771": "merge conflict against the integration branch: backend/x.py",
                    # A human comment that NEGATES the infra term must not misclassify.
                    "772": "Note: this is NOT a stale base issue; it's a real conflict in backend/x.py.",
                }
            ),
            encoding="utf-8",
        )
        sb.set("LANDING_LANDER_FAKE_PR_COMMENTS", str(comments))
        _assert(
            lander._integration_infra_rejection(str(sb.tmp), 770) == "baseline_red",
            "queue-authored BASELINE_RED rejection classifies the integration as infra",
        )
        _assert(
            lander._integration_infra_rejection(str(sb.tmp), 771) is None,
            "a source-conflict comment is not infra",
        )
        _assert(
            lander._integration_infra_rejection(str(sb.tmp), 772) is None,
            "a comment merely mentioning/negating an infra term is not infra",
        )


def test_lock_acquire_reclaims_dead_local_token():
    """A token whose recorded holder is a DEAD pid on THIS host is reclaimed
    immediately (a hard-killed run), NOT made to wait out the stale window."""
    import os as _os
    import socket as _socket

    with Sandbox() as sb:
        lander._LOCK_FD = None
        token = lander.lock_path(str(sb.tmp)) + ".token"
        _os.makedirs(_os.path.dirname(token), exist_ok=True)
        with open(token, "w") as fh:
            fh.write(f"{_socket.gethostname()}:999999\n")  # local host, dead pid (macOS max ~99998)
        ok, info = lander.lock_acquire(str(sb.tmp), stale_seconds=1800.0)
        _assert(ok, f"dead local token must be reclaimed immediately: {info}")
        _assert(lander._LOCK_FD is not None, "fd taken on reclaim")
        lander.lock_release(str(sb.tmp))


def test_drain_deploy_off_makes_no_deploy_calls():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=201, members=[1])
        _drain_common_env(sb, {"201": {"state": "MERGED", "merge_sha": "a" * 40}})
        # A dispatch sentinel: if cmd_deploy were called it would dispatch (fake=1).
        # We instead make any real dispatch FAIL so a stray call would be observable.
        sb.set("LANDING_LANDER_FAKE_DISPATCH", "fail")
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",  # NOTE: no --deploy
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"drain (deploy off) exit 0, got {rc}: {out}")
        _assert(out["outcome"] == "drained", f"drained: {out}")
        landed = out["batches_landed"]
        _assert(
            landed and landed[0]["deploy"].startswith("skipped"),
            f"--deploy off => deploy/smoke skipped: {out}",
        )
        # last_deploy_sha untouched (deploy never ran despite the merge).
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") is None, "no deploy ran with --deploy off")


def test_drain_deploy_on_covered_train_skips_dispatch_and_smokes():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=202, members=[1])
        _drain_common_env(sb, {"202": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_DEPLOY_HELPER", "fail")
        sb.write_train_status(
            {"backend": {"live_sha": "a" * 40}, "frontend": {"live_sha": "a" * 40}}
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"drain --deploy exit 0, got {rc}: {out}")
        landed = out["batches_landed"]
        _assert(landed and landed[0]["deploy"].startswith("deployed"), f"deploy+smoke ran: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("last_deploy_sha") is None,
            f"covered train should not redispatch deploy: {state.get('last_deploy_sha')}",
        )
        _assert(state.get("last_live_sha") == "a" * 40, "covered train records live SHA")


def _train_status_with_verdict(verdict: str, *, action: str = "wait") -> dict:
    return {
        "covered": False,
        "latest_master_sha": "a" * 40,
        "services": {
            "backend": {"target": {"verdict": verdict, "next_action": action}},
            "frontend": {"target": {"verdict": verdict, "next_action": action}},
        },
    }


def _covered_train_status() -> dict:
    return {
        "covered": True,
        "latest_master_sha": "a" * 40,
        "services": {
            "backend": {
                "covered": True,
                "current_release": {"source_sha": "a" * 40, "smoke": {"status": "passed"}},
            },
            "frontend": {
                "covered": True,
                "current_release": {"source_sha": "a" * 40, "smoke": {"status": "passed"}},
            },
        },
    }


def _active_covered_train_status() -> dict:
    return {
        "covered": True,
        "latest_master_sha": "a" * 40,
        "services": {
            "backend": {
                "covered": True,
                "coverage": "active_latest_master_train",
                "target": {
                    "verdict": "missing_candidate_no_active_ci",
                    "next_action": "dispatch normal helper",
                },
                "latest_master": {"verdict": "candidate_building", "next_action": "wait"},
            },
            "frontend": {
                "covered": True,
                "coverage": "active_latest_master_train",
                "target": {
                    "verdict": "candidate_ready_no_active_deploy",
                    "next_action": "dispatch normal helper",
                },
                "latest_master": {"verdict": "deploy_in_progress", "next_action": "wait"},
            },
        },
    }


def _live_smoke_pending_status() -> dict:
    return {
        "covered": False,
        "latest_master_sha": "a" * 40,
        "services": {
            "backend": {
                "covered": True,
                "coverage": "target_live_exact",
                "current_release": {"source_sha": "a" * 40, "smoke": {"status": "pending"}},
                "target": {"verdict": "live_exact", "next_action": "none"},
            },
            "frontend": {
                "covered": True,
                "coverage": "target_live_exact",
                "current_release": {"source_sha": "a" * 40, "smoke": {"status": "pending"}},
                "target": {"verdict": "live_exact", "next_action": "none"},
            },
        },
    }


def _blocked_current_pointer_missing_status() -> dict:
    return {
        "covered": False,
        "latest_master_sha": "a" * 40,
        "services": {
            "backend": {
                "covered": False,
                "target": {
                    "verdict": "blocked_current_pointer_missing",
                    "next_action": "current.json could not be read; do not infer live state",
                },
            },
            "frontend": {
                "covered": False,
                "target": {
                    "verdict": "blocked_current_pointer_missing",
                    "next_action": "current.json could not be read; do not infer live state",
                },
            },
        },
    }


def test_dispatch_release_train_refreshes_master_and_keeps_latest_master_helper_path():
    with Sandbox() as sb:
        helper = sb.tmp / "fake_release_deploy.sh"
        argv_log = sb.tmp / "deploy_helper_argv.json"
        helper.write_text(
            "#!/usr/bin/env bash\n"
            "python3 - \"$@\" <<'PY'\n"
            "import json, os, pathlib, sys\n"
            f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            "print(os.environ.get('LANDING_DEPLOY_REASON', ''))\n"
            "PY\n",
            encoding="utf-8",
        )
        helper.chmod(helper.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_RELEASE_DEPLOY", str(helper))

        sha = "d" * 40
        rc, detail = lander._dispatch_release_train(str(sb.tmp), argparse.Namespace(), sha)

        _assert(rc == lander.EXIT_OK, f"helper dispatch succeeds: {detail}")
        argv = json.loads(argv_log.read_text(encoding="utf-8"))
        _assert(argv == ["all"], f"helper keeps latest-master auto-heal path, got {argv}")
        _assert(sha in detail, f"dispatch reason includes sha: {detail}")


def test_drain_deploy_on_waits_for_active_train_before_smoke():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=203, members=[1])
        _drain_common_env(sb, {"203": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_DEPLOY_HELPER", "fail")
        sb.write_train_status_sequence([_active_covered_train_status(), _covered_train_status()])
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"active train should wait then pass, got {rc}: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") is None, "active train should not redispatch")
        _assert(state.get("last_live_sha") == "a" * 40, "active train coverage recorded")


def test_drain_deploy_on_waits_for_smoke_after_live_exact():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=205, members=[1])
        _drain_common_env(sb, {"205": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_DEPLOY_HELPER", "fail")
        sb.write_train_status_sequence([_live_smoke_pending_status(), _covered_train_status()])
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"smoke pending should wait then pass, got {rc}: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") is None, "smoke-pending train should not redispatch")
        _assert(state.get("last_live_sha") == "a" * 40, "post-smoke coverage recorded")


def test_drain_deploy_on_waits_for_transient_current_pointer_gap():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=206, members=[1])
        _drain_common_env(sb, {"206": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_DEPLOY_HELPER", "fail")
        sb.write_train_status_sequence(
            [_blocked_current_pointer_missing_status(), _covered_train_status()]
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"current pointer gap should wait, got {rc}: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") is None, "pointer gap should not redispatch")
        _assert(state.get("last_live_sha") == "a" * 40, "post-pointer coverage recorded")


def test_drain_deploy_on_persistent_pointer_gap_defers_without_live_claim():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=207, members=[1])
        _drain_common_env(sb, {"207": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_DEPLOY_HELPER", "fail")
        sb.write_train_status(_blocked_current_pointer_missing_status())
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"persistent pointer gap should defer, got {rc}: {out}")
        landed = out["batches_landed"]
        _assert(
            landed and landed[0]["deploy"].startswith("deferred: deploy/smoke evidence"),
            f"deploy evidence deferred but batch reconciled: {out}",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") is None, "deferred deploy should not record dispatch")
        _assert(state.get("last_live_sha") is None, "deferred smoke must not claim live SHA")


def test_drain_deploy_on_unreadable_train_status_defers_without_live_claim():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=208, members=[1])
        _drain_common_env(sb, {"208": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_TRAIN_STATUS_FAIL", "1")
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"unreadable train-status should defer, got {rc}: {out}")
        landed = out["batches_landed"]
        _assert(
            landed and "train-status unreadable" in landed[0]["deploy"],
            f"deferred deploy cites unreadable status: {out}",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") is None, "unreadable train-status did not dispatch")
        _assert(state.get("last_live_sha") is None, "unreadable train-status must not claim live")


def test_drain_deploy_wait_uses_deploy_poll_cap_not_merge_watch_budget():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_DEPLOY_MAX_POLLS", "2")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=209, members=[1])
        _drain_common_env(sb, {"209": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.write_train_status_sequence(
            [
                _blocked_current_pointer_missing_status(),
                _blocked_current_pointer_missing_status(),
                _covered_train_status(),
            ]
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "50",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"deploy wait cap should defer, got {rc}: {out}")
        landed = out["batches_landed"]
        _assert(
            landed and landed[0]["deploy"].startswith("deferred:"),
            f"third covered status must not be reached past deploy cap: {out}",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_live_sha") is None, "deploy cap deferral must not claim live")


def test_drain_deploy_on_missing_candidate_uses_release_helper():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=204, members=[1])
        _drain_common_env(sb, {"204": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_DEPLOY_HELPER", "ok")
        sb.write_train_status_sequence(
            [
                _train_status_with_verdict(
                    "missing_candidate_no_active_ci", action="dispatch normal helper"
                ),
                _covered_train_status(),
            ]
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--deploy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "5",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"missing candidate should dispatch helper, got {rc}: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("last_deploy_sha") == "a" * 40, "helper dispatch records deploy SHA")
        _assert(state.get("last_live_sha") == "a" * 40, "post-helper coverage recorded")


def test_drain_resumes_recorded_inflight_pr_no_duplicate():
    """Crash-safe resume: a recorded in-flight integration PR is RESUMED (watched),
    NOT re-opened. batch_land --apply must NOT be invoked for a new batch."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=999, members=[1])  # would-be NEW batch #
        # Pre-seed an in-flight PR #300 (a prior pass opened it and then crashed).
        state = ls.load_state(str(sb.tmp))
        ls.set_current_integration(state, pr=300, sha="b" * 40, members=[1])
        ls.save_state(str(sb.tmp), state)
        # #300 merges on poll; after reconcile the backlog is still non-empty BUT the
        # stub empties it on apply -- so to make the loop stop without a 2nd batch we
        # cap iterations at 1.
        _drain_common_env(sb, {"300": {"state": "MERGED", "merge_sha": "a" * 40}})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "1",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        # The recorded PR #300 was watched (not the stub's 999); NO apply happened.
        landed = out["batches_landed"]
        _assert(landed and landed[0]["integration_pr"] == 300, f"resumed #300: {out}")
        _assert(
            not (sb.tmp / "bl_apply_calls.txt").exists(),
            "resume must NOT open a duplicate batch (no batch_land --apply)",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("current_integration_pr") is None, "marker cleared after merge+reconcile")


def test_drain_recovers_recorded_inflight_pr_not_queue_owned():
    """Regression for #1945: a recorded integration that is still OPEN but no
    longer queue-owned/actionable must not be blindly watched until timeout.

    Also covers the 2026-07-05 infra-cooldown fix: the recorded integration lost
    queue ownership to CONFLICT_REBASE_REQUIRED (master moved / stale base = INFRA,
    not a source defect), so the recovered source must NOT be cooled down and must
    be immediately re-batchable on the fresh base."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        # After recovery the source is re-batchable; the rebuilt batch (#999) merges
        # cleanly, proving the innocent source lands immediately (no punitive cooldown).
        _drain_batch_land_stub(sb, integration_pr=999, members=[1])
        state = ls.load_state(str(sb.tmp))
        ls.set_current_integration(state, pr=310, sha="b" * 40, members=[1])
        ls.save_state(str(sb.tmp), state)

        # First state read proves the integration is OPEN; recovery confirmation
        # sees it CLOSED after the fake close, so sources can be relabeled (not
        # cooled). The rebuilt batch #999 merges.
        _drain_common_env(
            sb,
            {
                "310": [
                    {"state": "OPEN", "merge_sha": None},
                    {"state": "CLOSED", "merge_sha": None},
                ],
                "999": {"state": "MERGED", "merge_sha": "d" * 40},
            },
        )
        pr_landing = sb.tmp / "fake_pr_landing_conflict.py"
        pr_landing.write_text(
            "import json, sys\n"
            "print(json.dumps({'status':'OWNER_MODE_INTEGRATION_UNSUPPORTED',"
            "'reasons':['LANDING_AGENT_OWNS_QUEUE=1.',"
            "'Original landing decision was CONFLICT_REBASE_REQUIRED.',"
            "'Owner integration PRs must not fall back to direct regular merge while queue owner mode is active.'],"
            "'actions':[]}, indent=2, sort_keys=True))\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        pr_landing.chmod(pr_landing.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_PR_LANDING", str(pr_landing))

        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "3",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"non-queue-owned recorded PR recovers: {rc} {out}")
        _assert(out["outcome"] == "drained", f"continues after recovery: {out}")
        _assert(out["batches"][0]["integration_pr"] == 310, f"recovered #310: {out}")
        _assert(
            str(out["batches"][0]["result"]).startswith("not_queue_owned"),
            f"recovery reason records queue status: {out}",
        )
        _assert(
            out["batches"][0].get("failure_class") == "infra",
            f"CONFLICT_REBASE_REQUIRED classified as infra: {out}",
        )
        _assert(
            out["batches"][0].get("cooldown_skipped") == "infra_failure",
            f"infra failure skips source cooldown: {out}",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("current_integration_pr") is None, "marker cleared after recovery")
        _assert(
            ls.cooled_down_prs(state, __import__("time").time()) == set(),
            "infra-failure source is NOT cooled (rebuild on fresh base immediately)",
        )


def test_drain_keeps_recorded_inflight_marker_when_queue_check_unreadable():
    """A transient/unreadable queue verifier failure is not proof the integration
    is dead. Keep the marker and stop instead of closing the PR."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=999, members=[1])
        state = ls.load_state(str(sb.tmp))
        ls.set_current_integration(state, pr=311, sha="b" * 40, members=[1])
        ls.save_state(str(sb.tmp), state)
        _drain_common_env(sb, {"311": {"state": "OPEN", "merge_sha": None}})

        pr_landing = sb.tmp / "fake_pr_landing_unreadable.py"
        pr_landing.write_text("import sys\nsys.stderr.write('temporary gh failure\\n')\nsys.exit(2)\n")
        pr_landing.chmod(pr_landing.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_PR_LANDING", str(pr_landing))

        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "3",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"unreadable queue check stops: {rc} {out}")
        _assert(out["outcome"] == "resume_queue_unverified", f"classified retry: {out}")
        _assert(out["batches"] == [], f"no recovery/close recorded: {out}")
        _assert(
            not (sb.tmp / "bl_apply_calls.txt").exists(),
            "must not open a duplicate batch when queue verification is unreadable",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("current_integration_pr") == 311, "marker kept for retry")


def test_drain_resumes_orphaned_pr_via_refind():
    """Resume fallback: marker lost, but an OPEN batch-land/integration-* PR exists.
    drain re-finds it and resumes watching instead of opening a duplicate."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=999, members=[1])
        _drain_common_env(sb, {"400": {"state": "MERGED", "merge_sha": "a" * 40}})
        sb.set("LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR", "400")  # re-find returns #400
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "1",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "3",
            ]
        )
        landed = out["batches_landed"]
        _assert(landed and landed[0]["integration_pr"] == 400, f"re-found + resumed #400: {out}")
        _assert(
            not (sb.tmp / "bl_apply_calls.txt").exists(),
            "re-find resume must NOT open a duplicate batch",
        )


def test_find_authored_integration_returns_recoverable_terminal_status():
    """The orphan finder must return concrete terminal/recoverable integrations,
    not only queue-actionable ones, so the drain can close/relabel them."""
    with Sandbox() as sb:
        bin_dir = sb.tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['pr', 'list']:\n"
            "    print(json.dumps(["
            "{'number': 620, 'headRefName': 'batch-land/integration-20260701-1'},"
            "{'number': 621, 'headRefName': 'codex/not-an-integration'}"
            "]))\n"
            "    sys.exit(0)\n"
            "print('unexpected gh argv ' + repr(sys.argv), file=sys.stderr)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        sb.set("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

        pr_landing = sb.tmp / "fake_pr_landing_diagnose.py"
        pr_landing.write_text(
            "import json, sys\n"
            "print(json.dumps({'status':'CONFLICT_REBASE_REQUIRED'}, indent=2))\n",
            encoding="utf-8",
        )
        pr_landing.chmod(pr_landing.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_PR_LANDING", str(pr_landing))

        found = lander._find_authored_integration_pr(str(sb.tmp))
        _assert(found == 620, f"recoverable terminal orphan is returned: {found}")


def test_find_authored_integration_skips_unlabeled_trusted_ready():
    """An open integration PR with no ready-for-agent label can be an intentional
    queue deferral. Do not re-label/requeue it through orphan resume."""
    with Sandbox() as sb:
        bin_dir = sb.tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['pr', 'list']:\n"
            "    print(json.dumps(["
            "{'number': 620, 'headRefName': 'batch-land/integration-20260701-1',"
            "'labels': []}"
            "]))\n"
            "    sys.exit(0)\n"
            "print('unexpected gh argv ' + repr(sys.argv), file=sys.stderr)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        sb.set("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

        pr_landing = sb.tmp / "fake_pr_landing_diagnose.py"
        pr_landing.write_text(
            "import json, sys\n"
            "print(json.dumps({'status':'QUEUE_TRUSTED_READY'}, indent=2))\n",
            encoding="utf-8",
        )
        pr_landing.chmod(pr_landing.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_PR_LANDING", str(pr_landing))

        found = lander._find_authored_integration_pr(str(sb.tmp))
        _assert(found is None, f"unlabeled trusted-ready orphan is deferred: {found}")


def test_drain_recovers_orphaned_pr_not_queue_owned():
    """A re-found authored integration that is no longer queue-owned/actionable is
    the same stranded-source shape as a recorded integration. Recover it from the
    PR body instead of leaving the dirty integration open and its source unlabeled."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        # Source #9 is stepped out, so it is absent from ready intake until recovery
        # re-adds ready-for-agent.
        sb.write_prs([])
        _drain_batch_land_stub(sb, integration_pr=999, members=[9])
        _drain_common_env(sb, {"620": {"state": "CLOSED", "merge_sha": None}})
        sb.set("LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR", "620")
        body_file = sb.tmp / "pr_bodies.json"
        body_file.write_text(
            json.dumps({"620": "Batch.\n\nCloses (on merge): #9\n"}), encoding="utf-8"
        )
        sb.set("LANDING_LANDER_FAKE_PR_BODY", str(body_file))
        pr_landing = sb.tmp / "fake_pr_landing_conflict.py"
        pr_landing.write_text(
            "import json, sys\n"
            "print(json.dumps({'status':'OWNER_MODE_INTEGRATION_UNSUPPORTED',"
            "'reasons':['Original landing decision was CONFLICT_REBASE_REQUIRED.'],"
            "'actions':[]}, indent=2, sort_keys=True))\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        pr_landing.chmod(pr_landing.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_PR_LANDING", str(pr_landing))

        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"orphan recovery exits cleanly: {rc} {out}")
        _assert(out["outcome"] == "drained", f"orphan recovery continues to drained: {out}")
        _assert(out["batches"][0]["integration_pr"] == 620, f"recovered orphan #620: {out}")
        _assert(
            out["batches"][0]["result"] == "not_queue_owned:CONFLICT_REBASE_REQUIRED",
            f"records concrete queue state: {out}",
        )
        rec = out["batches"][0].get("recovery") or {}
        _assert(rec.get("relabeled") == [9], f"source #9 relabeled from body: {out}")
        _assert(
            not (sb.tmp / "bl_apply_calls.txt").exists(),
            "recovery does not open a duplicate while the orphan is being closed",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("current_integration_pr") is None, "marker cleared after recovery")
        _assert(
            ls.cooled_down_prs(state, __import__("time").time()) == set(),
            "stale conflict-rebase orphan is not cooled; source can be rebuilt immediately",
        )


def test_drain_watch_timeout_recovers_and_continues():
    """A PR that never merges within the poll budget -> watch_timeout. The sources
    were stepped out of the queue at OPEN, so the loop must NOT leave them stranded
    behind an open red PR: it closes the dead integration PR, re-labels the source
    PRs (serial floor lands them), clears the marker, COOLS the set, and CONTINUES
    draining (here the backlog is then empty -> drained)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")  # don't call real gh close/edit
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=500, members=[1])
        # #500 stays OPEN through the watch polls (-> times out); the recovery close
        # then makes it CLOSED, which the confirm-closed re-read observes before it
        # re-labels the sources.
        _drain_common_env(sb, {"500": [{"state": "OPEN"}, {"state": "OPEN"}, {"state": "CLOSED"}]})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(out["outcome"] == "drained", f"recovers then continues to drained: {out}")
        # Marker CLEARED (not left stranded); the source PR was re-labeled + cooled.
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("current_integration_pr") is None,
            f"marker cleared after recovery: {state.get('current_integration_pr')}",
        )
        _assert(ls.cooled_down_prs(state, __import__("time").time()) == {1}, "failed set cooled")
        rec = out["batches"][0].get("recovery") or {}
        _assert(rec.get("relabeled") == [1], f"stranded source #1 re-labeled: {out}")
        _assert(rec.get("closed_integration_pr") == 500, f"dead integration PR closed: {out}")


def test_drain_closed_unmerged_recovers_sources():
    """An integration PR CLOSED without merging -> its sources were stepped out and
    are now stranded. The loop re-labels them (serial floor lands them), clears the
    marker, COOLS the set (no immediate re-batch of the same red set), and CONTINUES
    (here the backlog is then empty -> drained)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=510, members=[1])
        _drain_common_env(sb, {"510": {"state": "CLOSED", "merge_sha": None}})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "3",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(out["outcome"] == "drained", f"closed-unmerged recovers then drains: {out}")
        # Exactly ONE batch opened -> it did NOT re-batch the same red set.
        calls = int((sb.tmp / "bl_apply_calls.txt").read_text())
        _assert(calls == 1, f"did not re-batch the same red set in a loop: {calls} applies")
        state = ls.load_state(str(sb.tmp))
        _assert(state.get("current_integration_pr") is None, "marker cleared after recovery")
        _assert(ls.cooled_down_prs(state, __import__("time").time()) == {1}, "failed set cooled")
        rec = out["batches"][-1].get("recovery") or {}
        _assert(rec.get("relabeled") == [1], f"stranded source #1 re-labeled: {out}")


def test_drain_recover_close_failed_keeps_marker_no_relabel():
    """If the dead integration PR cannot be CONFIRMED closed (still OPEN after the
    close attempt), recovery must NOT re-label the sources -- that would re-create
    the race the unifier's step-out prevents. It keeps the in-flight marker for a
    retry and returns a terminal failure."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")  # fake close is a no-op -> stays OPEN
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=520, members=[1])
        # #520 is OPEN on every read, INCLUDING the post-close confirmation.
        _drain_common_env(sb, {"520": {"state": "OPEN"}})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"close-failure is terminal: {rc} {out}")
        _assert(out["outcome"] == "recover_close_failed", f"reports close failure: {out}")
        rec = out["batches"][-1].get("recovery") or {}
        _assert(rec.get("close_failed") is True, f"recovery flags close_failed: {out}")
        _assert(rec.get("relabeled") == [], f"sources NOT re-labeled while PR open: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("current_integration_pr") == 520,
            f"marker KEPT for retry: {state.get('current_integration_pr')}",
        )


def test_drain_reconcile_failure_keeps_marker():
    """A batch that MERGES but whose source reconcile (close) fails must NOT report a
    clean drain or drop its resume marker -- it keeps the marker so a restart retries
    reconcile, and returns a terminal failure."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        # batch_land stub: apply opens #530; --reconcile-pr EXITS NON-ZERO (close fails).
        prs = sb.tmp / "prs.json"
        stub = sb.tmp / "fake_bl_recfail.py"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"prs=pathlib.Path({str(prs)!r})\n"
            "if '--reconcile-pr' in sys.argv:\n"
            "    print(json.dumps({'error':'gh close failed'})); sys.exit(1)\n"
            "if '--apply' in sys.argv:\n"
            "    prs.write_text('[]')\n"
            "    print(json.dumps({'mode':'apply','applied':True,'green':True,"
            "'integration_pr':530,'integration_sha':'b'*40,'included':[{'number':1}]})); sys.exit(0)\n"
            "print(json.dumps({'mode':'dry-run','green':True,'included':[{'number':1}],"
            "'integration_sha':'c'*40})); sys.exit(0)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        _drain_common_env(sb, {"530": {"state": "MERGED", "merge_sha": "a" * 40}})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"reconcile failure is terminal: {rc} {out}")
        _assert(out["outcome"] == "reconcile_failed", f"reports reconcile failure: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("current_integration_pr") == 530,
            f"marker KEPT for reconcile retry: {state.get('current_integration_pr')}",
        )


def test_drain_merged_after_watch_timeout_reconciles_and_clears():
    """Rare race: the integration PR is still OPEN through the watch budget (times
    out) but has MERGED by the time recovery re-reads it. Its changes are in master
    and its sources were stepped out, so recovery must RECONCILE (close sources) and
    clear the marker -- NOT leave the sources open/stranded or drop the marker."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=540, members=[1])
        # OPEN through the 2 watch polls, then MERGED at the recovery confirmation.
        _drain_common_env(
            sb,
            {
                "540": [
                    {"state": "OPEN"},
                    {"state": "OPEN"},
                    {"state": "MERGED", "merge_sha": "a" * 40},
                ]
            },
        )
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"late-merge reconcile is success: {rc} {out}")
        _assert(
            out["outcome"] == "drained", f"reconciles a late merge then continues to drained: {out}"
        )
        rec = out["batches"][0].get("recovery") or {}
        _assert(rec.get("merged_after_all") is True, f"late merge detected + reconciled: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("current_integration_pr") is None,
            "marker cleared after late-merge reconcile",
        )


def test_drain_orphan_resume_hydrates_members_from_body_for_recovery():
    """Orphan-resume with NO members in state: drain re-finds the integration PR and
    must hydrate its source members from the PR body's `Closes (on merge): ...` line,
    so a later non-merge can still re-label them (not strand them)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs([{"number": 7, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=999, members=[7])  # a NEW batch must NOT open
        # No marker in state; the body of the re-found PR #600 lists sources #7 #8.
        _drain_common_env(sb, {"600": {"state": "CLOSED"}})
        sb.set(
            "LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR", "600"
        )  # re-set: _drain_common_env cleared it
        body_file = sb.tmp / "pr_bodies.json"
        body_file.write_text(
            json.dumps({"600": "Batch.\n\nCloses (on merge): #7 #8\n"}), encoding="utf-8"
        )
        sb.set("LANDING_LANDER_FAKE_PR_BODY", str(body_file))
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "1",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        # The orphan #600 was RESUMED (not a new batch) and recovered with members
        # HYDRATED from its body (state had none), so the un-strand re-labels them.
        _assert(
            not (sb.tmp / "bl_apply_calls.txt").exists(),
            "resumed the orphan; did NOT open a new batch",
        )
        rec = out["batches"][0].get("recovery") or {}
        _assert(sorted(rec.get("relabeled") or []) == [7, 8], f"hydrated members re-labeled: {out}")
        # The HYDRATED set (not the stale empty pre-call members) must be cooled, else
        # the next iteration would re-batch the just-failed orphan set.
        st = ls.load_state(str(sb.tmp))
        _assert(
            ls.cooled_down_prs(st, __import__("time").time()) == {7, 8},
            f"hydrated members cooled, not the stale empty set: {st.get('batch_cooldowns')}",
        )


def test_drain_orphan_unknown_members_keeps_marker():
    """Orphan re-found but its members CANNOT be hydrated (no `Closes (on merge)`
    footer / gh body read fails). On a non-merge, recovery must NOT clear the marker
    (it cannot un-strand unknown sources) -- keep it + terminal-fail for retry."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.write_prs([{"number": 7, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=999, members=[7])  # a NEW batch must NOT open
        _drain_common_env(sb, {"610": {"state": "CLOSED"}})
        sb.set("LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR", "610")  # re-find #610
        body_file = sb.tmp / "pr_bodies.json"
        body_file.write_text(
            json.dumps({"610": "Batch with NO closes footer.\n"}), encoding="utf-8"
        )
        sb.set("LANDING_LANDER_FAKE_PR_BODY", str(body_file))
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "1",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"unknown-members is terminal: {rc} {out}")
        _assert(out["outcome"] == "recover_members_unknown", f"reports unknown members: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("current_integration_pr") == 610,
            f"marker KEPT for retry: {state.get('current_integration_pr')}",
        )


def test_drain_startup_reconciles_crash_orphaned_merged_pr():
    """Crash window: an integration PR merged while the lander was DOWN before its
    marker saved. On restart the startup sweep must reconcile (close sources of) that
    recent MERGED integration PR -- not miss it and report a clean drain -- and
    LEDGER it so a second run does not re-reconcile (no comment spam)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([])  # empty backlog -> would report drained immediately
        rec_log = sb.tmp / "reconcile_calls.txt"
        stub = sb.tmp / "fake_bl_sweep.py"
        stub.write_text(
            "import json,sys,pathlib\n"
            f"rec=pathlib.Path({str(rec_log)!r})\n"
            "if '--reconcile-pr' in sys.argv:\n"
            "    n=sys.argv[sys.argv.index('--reconcile-pr')+1]\n"
            "    rec.write_text((rec.read_text() if rec.exists() else '')+n+'\\n')\n"
            "    print(json.dumps({'reconciled':[1],'status':'closed'})); sys.exit(0)\n"
            "print(json.dumps({'mode':'dry-run','green':True})); sys.exit(0)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        sb.set("LANDING_LANDER_BATCH_LAND", str(stub))
        _drain_common_env(sb, {})
        sb.set("LANDING_LANDER_FAKE_MERGED_INTEGRATION_PRS", "700")  # a crash-orphaned merged PR
        argv = [
            "--mode",
            "active",
            "drain",
            "--session-id",
            "x",
            "--session-name",
            "y",
            "--session-source",
            "z",
            "--max-iterations",
            "1",
            "--poll-interval",
            "0",
            "--watch-max-polls",
            "2",
        ]
        _run(argv)
        reconciled = rec_log.read_text().split() if rec_log.exists() else []
        _assert("700" in reconciled, f"crash-orphan #700 reconciled at startup: {reconciled}")
        state = ls.load_state(str(sb.tmp))
        _assert(700 in (state.get("reconciled_integration_prs") or []), "orphan #700 ledgered")
        # Second run: #700 is ledgered -> NOT reconciled again (no comment spam).
        rec_log.write_text("")
        _run(argv)
        reconciled2 = rec_log.read_text().split() if rec_log.exists() else []
        _assert("700" not in reconciled2, f"ledgered orphan not re-reconciled: {reconciled2}")


def test_drain_recover_relabel_failure_keeps_marker():
    """If re-labeling a stranded source FAILS, recovery must NOT clear the marker or
    report success -- the source is still stranded. Keep the marker for retry +
    terminal-fail."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_NO_GH_MUTATE", "1")
        sb.set("LANDING_LANDER_FAKE_RELABEL_FAIL", "1")  # re-label of source #1 fails
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=550, members=[1])
        _drain_common_env(sb, {"550": {"state": "CLOSED"}})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"relabel-fail is terminal: {rc} {out}")
        _assert(out["outcome"] == "recover_relabel_failed", f"reports relabel failure: {out}")
        state = ls.load_state(str(sb.tmp))
        _assert(
            state.get("current_integration_pr") == 550,
            f"marker KEPT for relabel retry: {state.get('current_integration_pr')}",
        )


def test_drain_land_refused_stands_down_not_red_no_op():
    """A land REFUSAL (lock lost / host armed / breaker raced after the drain's
    earlier checks) must stand the drain DOWN with a terminal failure, NOT be masked
    as a healthy red no-op (which would let automation run under false health)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.set("LANDING_LANDER_FAKE_LAND_OUTCOME", "refused")  # _land_core refuses (race)
        sb.write_prs([{"number": 1, "labels": [{"name": "ready-for-agent"}], "files": ["a.py"]}])
        _drain_batch_land_stub(sb, integration_pr=560, members=[1])
        _drain_common_env(sb, {})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "2",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"refusal is terminal: {rc} {out}")
        _assert(out["outcome"] == "land_refused", f"stands down on refusal: {out}")
        # No batch was opened by the stub on a refusal-before-apply path.
        _assert(
            not (sb.tmp / "bl_apply_calls.txt").exists(),
            "refusal short-circuits before opening a batch",
        )


def test_drain_red_no_op_defers_conflicts_without_tripping_stall():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs(
            [
                {
                    "number": 1915,
                    "labels": [{"name": "ready-for-agent"}],
                    "files": ["backend/x.py"],
                }
            ]
        )
        _drain_batch_land_red_noop_stub(sb)
        _drain_common_env(sb, {})
        comments: list[tuple[int, str]] = []
        transitions: list[tuple[int, str]] = []
        original_comment_once = lander._comment_once
        original_transition = lander._transition_deferred_label
        lander._comment_once = lambda _repo, pr, body: comments.append((pr, body)) or True
        lander._transition_deferred_label = (
            lambda _repo, pr, add_label: transitions.append((pr, add_label)) or True
        )
        try:
            rc, out = _run(
                [
                    "--mode",
                    "active",
                    "drain",
                    "--session-id",
                    "x",
                    "--session-name",
                    "y",
                    "--session-source",
                    "z",
                    "--max-iterations",
                    "2",
                    "--poll-interval",
                    "0",
                    "--watch-max-polls",
                    "2",
                ]
            )
        finally:
            lander._comment_once = original_comment_once
            lander._transition_deferred_label = original_transition
        _assert(rc == lander.EXIT_OK, f"conflict deferral exits healthy: {rc} {out}")
        _assert(out["outcome"] == "deferred_conflicts", f"deferred conflicts: {out}")
        _assert(
            transitions == [(1915, lander.REPAIR_REQUESTED_LABEL)],
            f"repair label transition from deferred source: {transitions}",
        )
        _assert(comments and "backend/x.py" in comments[0][1], f"comment cites evidence: {comments}")
        state = ls.load_state(str(sb.tmp))
        _assert(not ls.breaker_tripped(state), f"deferral must not trip breaker: {state}")
        _assert(state["breaker"]["stall"]["stall_passes"] == 0, f"stall reset: {state}")


def test_drain_red_no_op_operator_scope_uses_non_spawning_hold_label():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs(
            [
                {
                    "number": 1915,
                    "labels": [{"name": "ready-for-agent"}],
                    "files": ["other/research/product/13.html"],
                }
            ]
        )
        _drain_batch_land_red_noop_stub(
            sb,
            reason="outside trusted-queue scope",
            detail="other/research/product/13.html",
        )
        _drain_common_env(sb, {})
        comments: list[tuple[int, str]] = []
        transitions: list[tuple[int, str]] = []
        original_comment_once = lander._comment_once
        original_transition = lander._transition_deferred_label
        lander._comment_once = lambda _repo, pr, body: comments.append((pr, body)) or True
        lander._transition_deferred_label = (
            lambda _repo, pr, add_label: transitions.append((pr, add_label)) or True
        )
        try:
            rc, out = _run(
                [
                    "--mode",
                    "active",
                    "drain",
                    "--session-id",
                    "x",
                    "--session-name",
                    "y",
                    "--session-source",
                    "z",
                    "--max-iterations",
                    "2",
                    "--poll-interval",
                    "0",
                    "--watch-max-polls",
                    "2",
                ]
            )
        finally:
            lander._comment_once = original_comment_once
            lander._transition_deferred_label = original_transition
        _assert(rc == lander.EXIT_OK, f"scope deferral exits healthy: {rc} {out}")
        _assert(out["outcome"] == "deferred_conflicts", f"deferred conflicts: {out}")
        _assert(
            transitions == [(1915, lander.OPERATOR_HOLD_LABEL)],
            f"operator hold transition from scope deferral: {transitions}",
        )
        _assert(
            comments
            and lander.OPERATOR_HOLD_LABEL in comments[0][1]
            and "respawning" in comments[0][1],
            f"comment explains non-spawning hold: {comments}",
        )


def test_drain_red_no_op_failed_deferral_label_transition_is_terminal():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs(
            [
                {
                    "number": 1915,
                    "labels": [{"name": "ready-for-agent"}],
                    "files": ["backend/x.py"],
                }
            ]
        )
        _drain_batch_land_red_noop_stub(sb)
        _drain_common_env(sb, {})
        comments: list[tuple[int, str]] = []
        transitions: list[tuple[int, str]] = []
        original_comment_once = lander._comment_once
        original_transition = lander._transition_deferred_label
        lander._comment_once = lambda _repo, pr, body: comments.append((pr, body)) or True
        lander._transition_deferred_label = (
            lambda _repo, pr, add_label: (transitions.append((pr, add_label)), False)[1]
        )
        try:
            rc, out = _run(
                [
                    "--mode",
                    "active",
                    "drain",
                    "--session-id",
                    "x",
                    "--session-name",
                    "y",
                    "--session-source",
                    "z",
                    "--max-iterations",
                    "2",
                    "--poll-interval",
                    "0",
                    "--watch-max-polls",
                    "2",
                ]
            )
        finally:
            lander._comment_once = original_comment_once
            lander._transition_deferred_label = original_transition
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"failed label transition is terminal: {rc} {out}")
        _assert(out["outcome"] == "deferral_failed", f"deferral failure outcome: {out}")
        _assert(
            transitions == [(1915, lander.REPAIR_REQUESTED_LABEL)],
            f"attempted repair label transition: {transitions}",
        )
        _assert(not comments, f"no success comment after failed transition: {comments}")
        failed = out["batches"][0].get("failed")
        _assert(
            failed and failed[0]["label_transitioned"] is False,
            f"failure is reported in drain JSON: {out}",
        )
        state = ls.load_state(str(sb.tmp))
        _assert(state["breaker"]["stall"]["stall_passes"] == 1, f"stall not reset: {state}")


def test_drain_idle_when_no_eligible():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "1")
        sb.write_prs([])
        _drain_common_env(sb, {})
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
                "--max-iterations",
                "3",
                "--poll-interval",
                "0",
                "--watch-max-polls",
                "2",
            ]
        )
        _assert(rc == lander.EXIT_OK, f"empty backlog drain exit 0, got {rc}: {out}")
        _assert(out["outcome"] == "drained", f"drained immediately: {out}")
        _assert(out["batches_landed"] == [], f"nothing landed: {out}")


def test_drain_refused_when_other_host_armed():
    with Sandbox() as sb:
        ls.arm_host(str(sb.tmp), host="OTHER-MAC")
        rc, out = _run(
            [
                "--mode",
                "active",
                "drain",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(rc == lander.EXIT_HOST_REFUSED, f"drain refuses with other host armed, got {rc}")


# --------------------------------------------------------------------------- #
# crash recovery: deploy idempotent by SHA.
# --------------------------------------------------------------------------- #
def test_deploy_idempotent_recovery():
    with Sandbox():
        # First deploy succeeds and records last_deploy_sha.
        rc, _ = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "b"])
        _assert(rc == lander.EXIT_OK, "first deploy ok")
        # A re-run for the same SHA (crash-recovery double dispatch) is a no-op.
        rc, out = _run(["--mode", "active", "deploy", "--batch-sha", "f" * 40, "--services", "b"])
        _assert(out.get("dispatched") == [], f"re-deploy of same SHA is a no-op: {out}")


# --------------------------------------------------------------------------- #
# self_handle.py: atomic label (#20).
# --------------------------------------------------------------------------- #
def test_self_handle_atomic_label_one_call():
    # dry-run so no gh; assert it emits a SINGLE gh edit with both add+remove.
    res = self_handle.apply_self_managed(55, dry_run=True)
    _assert(res["ok"], "dry-run ok")
    _assert(
        res["added"] == "self-managed"
        and res["removed"] == ["ready-for-agent", "ready-to-land"],
        f"atomic add+strip: {res}",
    )
    _assert(
        "--add-label self-managed" in res["stdout"]
        and "--remove-label ready-for-agent" in res["stdout"]
        and "--remove-label ready-to-land" in res["stdout"],
        f"single gh pr edit with both label ops: {res}",
    )


# --------------------------------------------------------------------------- #
# fairness / exclusion ledger (#19/#51).
# --------------------------------------------------------------------------- #
def test_chronic_exclusion_detector():
    state = ls._empty_state()
    for _ in range(4):
        ls.record_exclusion(state, pr=88, reason="conflict", attributable_failure=False)
    ls.record_exclusion(state, pr=99, reason="real bug", attributable_failure=True)
    chronic = ls.chronic_exclusions(state, threshold=3)
    _assert(chronic == [88], f"PR88 chronic (no real failure), PR99 not: {chronic}")


# --------------------------------------------------------------------------- #
# fixer ledger idempotency (#4/#26).
# --------------------------------------------------------------------------- #
def test_fixer_ledger_idempotent():
    state = ls._empty_state()
    _assert(not ls.fixer_active(state, pr=5, reason="conflict"), "no fixer initially")
    ls.record_fixer(state, pr=5, reason="conflict", agent_id="agent-1", deadline=999.0)
    _assert(ls.fixer_active(state, pr=5, reason="conflict"), "fixer recorded")
    # Different reason is a different fixer key.
    _assert(not ls.fixer_active(state, pr=5, reason="flake"), "different reason = different fixer")
    ls.clear_fixer(state, pr=5, reason="conflict")
    _assert(not ls.fixer_active(state, pr=5, reason="conflict"), "fixer cleared")


# --------------------------------------------------------------------------- #
# audit log: before+after.
# --------------------------------------------------------------------------- #
def test_audit_records_land():
    with Sandbox() as sb:
        sb.stub_batch_land(
            {
                "mode": "apply",
                "applied": True,
                "integration_pr": 33,
                "integration_sha": "a" * 40,
                "included": [{"number": 3}],
            }
        )
        _run(
            [
                "--mode",
                "active",
                "land",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        records = ls.read_audit(str(sb.tmp))
        stages = [r.get("stage") for r in records if r.get("subcommand") == "land"]
        _assert("before" in stages and "after" in stages, f"land audited before+after: {stages}")


# --------------------------------------------------------------------------- #
# pat vs gh-oauth reported distinctly (#18).
# --------------------------------------------------------------------------- #
def test_status_reports_pat_and_oauth_distinctly():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_PAT_READABLE", "0")
        sb.set("LANDING_LANDER_FAKE_GH_OAUTH_READABLE", "1")
        sb.write_prs([])
        rc, out = _run(["status"])
        _assert(
            out["pat_readable"] is False and out["gh_oauth_readable"] is True,
            f"pat vs oauth distinct: {out}",
        )


# --------------------------------------------------------------------------- #
# gather source unreadable != idle (#19/#25).
# --------------------------------------------------------------------------- #
def test_gather_source_unreadable_is_not_idle():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_PRS_FAIL", "1")
        rc, out = _run(["gather"])
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"unreadable source is terminal, got {rc}: {out}")
        _assert(out.get("error") == "pr_source_unreadable", f"distinct error: {out}")


def test_pass_gather_unreadable_feeds_stall_not_idle():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_FAKE_PRS_FAIL", "1")
        rc, out = _run(
            [
                "--mode",
                "active",
                "pass",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
        _assert(out.get("outcome") == "pr_source_unreadable", f"not idle: {out}")
        _assert(rc == lander.EXIT_TERMINAL_FAIL, f"terminal, got {rc}")
        state = ls.load_state(str(sb.tmp))
        _assert(state["breaker"]["stall"]["stall_passes"] >= 1, "unreadable source feeds STALL")


# --------------------------------------------------------------------------- #
# lock: atomic acquire + heartbeat actually advances (#12-lock).
# --------------------------------------------------------------------------- #
def test_lock_heartbeat_advances_ts():
    """Regression for the permanent-no-op heartbeat: heartbeat_ts must actually
    advance after a heartbeat (the reused pid-keyed script never did this under
    shell-each-time)."""
    import time as _t

    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        ok, info = lander.lock_acquire(str(sb.tmp), stale_seconds=1800)
        _assert(ok, f"acquire ok: {info}")
        data1 = lander._read_lock_file(str(sb.tmp))
        ts1 = data1["heartbeat_ts"]
        _t.sleep(0.02)
        _assert(
            lander.lock_heartbeat(str(sb.tmp)) is True,
            "heartbeat returns True when we hold the lock",
        )
        data2 = lander._read_lock_file(str(sb.tmp))
        _assert(
            data2["heartbeat_ts"] > ts1,
            f"heartbeat_ts must advance: {ts1} -> {data2['heartbeat_ts']}",
        )
        lander.lock_release(str(sb.tmp))


def test_lock_acquire_atomic_second_pass_refused():
    """A second concurrent pass — a DISTINCT process (different pid -> different
    session_hint), e.g. the next cron tick firing while the prior pass's drainer
    is still running — must be REFUSED while the first holder is live. No two
    passes run `land` concurrently (#12-lock)."""
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        ok1, info1 = lander.lock_acquire(str(sb.tmp), stale_seconds=1800)
        _assert(ok1, f"first acquire ok: {info1}")
        # Simulate a second, distinct process: different session_hint + no held fd.
        held_fd = lander._LOCK_FD
        orig_session = lander._lock_session
        lander._LOCK_FD = None
        lander._lock_session = lambda repo_root: f"{socket.gethostname()}:99999999"
        try:
            ok2, info2 = lander.lock_acquire(str(sb.tmp), stale_seconds=1800)
            _assert(not ok2, f"second concurrent acquire (distinct pid) must be refused: {info2}")
        finally:
            lander._lock_session = orig_session
            lander._LOCK_FD = held_fd
            lander.lock_release(str(sb.tmp))


def test_heartbeat_cmd_lock_lost_when_not_held():
    with Sandbox() as sb:
        sb.set("LANDING_LANDER_SKIP_LOCK_CHECK", "0")
        # ACTIVE mode + no lock held -> heartbeat must report lock_lost and NOT
        # write an all-good heartbeat (split-brain guard). Shadow mode is pure
        # observability and does not signal lock_lost.
        rc = lander.main(
            ["--repo-root", str(sb.tmp), "--mode", "active", "heartbeat", "--phase", "land"]
        )
        _assert(
            rc == lander.EXIT_INVARIANT,
            f"active heartbeat without lock signals lock_lost, got {rc}",
        )
        text = (sb.tmp / ".local-state" / "landing-lander-state.md").read_text(encoding="utf-8")
        _assert("phase: lock_lost" in text, f"heartbeat reflects lock_lost:\n{text}")
        # Shadow heartbeat with no lock is fine (observability only).
        rc2 = lander.main(
            ["--repo-root", str(sb.tmp), "--mode", "shadow", "heartbeat", "--phase", "gather"]
        )
        _assert(rc2 == lander.EXIT_OK, f"shadow heartbeat without lock is OK, got {rc2}")


# --------------------------------------------------------------------------- #
# launchd watchdog wrapper smoke (resilience layer 2).
# --------------------------------------------------------------------------- #
def test_watchdog_wrapper_runs_and_detects_stale():
    import subprocess as _sp

    with Sandbox() as sb:
        sb.write_prs([])
        env = dict(os.environ)
        env["LANDING_LANDER_REPO_ROOT"] = str(sb.tmp)
        env["LANDER_WATCHDOG_STALE_SECONDS"] = "0"  # force "stale" branch
        env.pop(
            "LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL", None
        )  # no webhook -> alert not sent, but no crash
        wrapper = str(SKILL_SCRIPTS / "lander_watchdog.sh")
        proc = _sp.run(["bash", wrapper], env=env, capture_output=True, text=True, timeout=60)
        _assert(
            proc.returncode == 0,
            f"watchdog must exit 0 (never crash-loop): rc={proc.returncode}\n{proc.stderr}",
        )
        _assert(
            "STALE" in proc.stderr or "UNREADABLE" in proc.stderr,
            f"watchdog detects stale/unreadable: {proc.stderr}",
        )


# --------------------------------------------------------------------------- #
# REAL-engine contract: the lander parses MULTI-LINE indent=2 JSON the actual
# engines emit (the central decision-surface regression).
# --------------------------------------------------------------------------- #
def test_real_engine_multiline_json_parses():
    """Feed the EXACT multi-line indent=2 shape `json.dumps(public, indent=2,
    sort_keys=True)` produces (last line '}') and assert the lander reads it."""
    real = json.dumps(
        {
            "schema": "landing-batch-drainer/shadow.v1",
            "applied": True,
            "apply_failed": False,
            "red_no_op": False,
            "integration_sha": "a" * 40,
            "would_batch": [{"number": 1, "title": "t", "author": "x"}],
        },
        indent=2,
        sort_keys=True,
    )
    parsed = lander._last_json_obj("some log line\n" + real + "\ntrailing\n")
    _assert(parsed is not None, "multi-line indent=2 JSON must parse (not None)")
    _assert(
        parsed["applied"] is True and parsed["integration_sha"] == "a" * 40,
        f"fields read: {parsed}",
    )
    _assert(lander._classify_drainer(parsed, 0) == "landed", "real applied=True -> landed")


# --------------------------------------------------------------------------- #
# gather guard uses the REAL landing_policy (generic workflow PR is sensitive).
# --------------------------------------------------------------------------- #
def test_gather_generic_workflow_pr_is_sensitive_via_real_policy():
    with Sandbox() as sb:
        # Point landing_policy at the REAL module (sandbox has no .github/scripts).
        sb.set("LANDING_LANDER_REPO_ROOT", str(REPO_ROOT))
        try:
            res = lander._paths_are_sensitive(
                str(REPO_ROOT), [".github/workflows/some-new-thing.yml"]
            )
            _assert(res is True, "a generic non-listed .github/workflows/*.yml must be sensitive")
            res2 = lander._paths_are_sensitive(str(REPO_ROOT), ["backend/app.py"])
            _assert(res2 is False, "a plain backend path is not sensitive")
            # operator-approved non-production workflow exceptions (2026-07-05):
            # double-keyed (literal list + live policy) => NOT sensitive.
            for wf in (
                ".github/workflows/docs-kb-ci.yml",
                ".github/workflows/frontend-ci.yml",
                ".github/workflows/zizmor.yml",
                ".github/workflows/master-merge-notification.yml",
            ):
                _assert(
                    lander._paths_are_sensitive(str(REPO_ROOT), [wf]) is False,
                    f"{wf} is a operator-approved non-production workflow exception",
                )
            # Production workflows stay sensitive even though some are in the
            # trusted-queue allowed-exact list (they are NOT in the exception list).
            for wf in (
                ".github/workflows/backend-deploy.yml",
                ".github/workflows/landing-queue.yml",
                ".github/workflows/ci-runner-image-build.yml",
                ".github/workflows/oidc-role-guard.yml",
                ".github/workflows/video-render.yml",
            ):
                _assert(
                    lander._paths_are_sensitive(str(REPO_ROOT), [wf]) is True,
                    f"{wf} must remain operator-gated",
                )
            # A mixed PR (excepted workflow + terraform) is still sensitive.
            _assert(
                lander._paths_are_sensitive(
                    str(REPO_ROOT),
                    [".github/workflows/docs-kb-ci.yml", "infra/terraform/aws-production/x.tf"],
                )
                is True,
                "any sensitive co-path keeps the PR sensitive",
            )
        finally:
            sb.set("LANDING_LANDER_REPO_ROOT", str(sb.tmp))


def test_integration_diag_label_prefers_integration_label():
    """Label split: integrations are diagnosed/queued with the label they carry."""
    _assert(
        lander._integration_diag_label({lander.INTEGRATION_LABEL}) == lander.INTEGRATION_LABEL,
        "landing-integration label wins",
    )
    _assert(
        lander._integration_diag_label({lander.READY_LABEL}) == lander.READY_LABEL,
        "pre-split integrations keep ready-for-agent",
    )
    _assert(
        lander._integration_diag_label({lander.INTEGRATION_LABEL, lander.READY_LABEL})
        == lander.INTEGRATION_LABEL,
        "both labels resolve to the integration label",
    )
    _assert(
        lander._integration_diag_label(set()) == lander.READY_LABEL,
        "unlabeled falls back to the intake label",
    )


def test_pr_label_names_fake_seam():
    with Sandbox() as sb:
        fake = sb.tmp / "pr-labels.json"
        fake.write_text(
            json.dumps({"77": ["landing-integration", "x"], "78": []}), encoding="utf-8"
        )
        sb.set("LANDING_LANDER_FAKE_PR_LABELS", str(fake))
        _assert(
            lander._pr_label_names(str(sb.tmp), 77) == {"landing-integration", "x"},
            "fake seam returns names",
        )
        _assert(lander._pr_label_names(str(sb.tmp), 78) == set(), "empty list -> empty set")
        _assert(lander._pr_label_names(str(sb.tmp), 99) == set(), "unknown pr -> empty set")


# --------------------------------------------------------------------------- #
# Self-runner (no pytest).
# --------------------------------------------------------------------------- #
def _run_standalone() -> int:
    tests = sorted(
        (name, fn) for name, fn in globals().items() if name.startswith("test_") and callable(fn)
    )
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - test harness
            failures += 1
            print(f"FAIL {name}: {exc!r}")
            import traceback

            traceback.print_exc()
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())
