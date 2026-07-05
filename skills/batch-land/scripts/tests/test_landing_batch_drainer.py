#!/usr/bin/env python3
"""Unit tests for the ``landing-batch-drainer`` shadow wrapper.

Runnable two ways (matching ``test_batch_land.py``):
  * ``pytest .agents/skills/batch-land/scripts/tests/test_landing_batch_drainer.py``
  * ``python3 .agents/skills/batch-land/scripts/tests/test_landing_batch_drainer.py``
    (no pytest dependency; a tiny self-runner executes every ``test_*`` function).

The drainer is a thin wrapper around ``batch_land.py``; ``batch_land.py`` itself is
covered by ``test_batch_land.py``. These tests pin the wrapper's OWN logic:
  * the serial-vs-batch projection math (pure functions);
  * the shadow report shape (what it would batch / exclude / project);
  * the apply seatbelts (refuses to land without the env flag + session metadata);
  * the report-writing side effects (json + md + latest pointer).
``batch_land.py`` is stubbed via a fake executable on disk so no real git/gh/CI
runs.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

SKILL_SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_SCRIPTS.parents[3]
sys.path.insert(0, str(SKILL_SCRIPTS))

_spec = importlib.util.spec_from_file_location(
    "landing_batch_drainer", SKILL_SCRIPTS / "landing_batch_drainer.py"
)
assert _spec and _spec.loader
drn = importlib.util.module_from_spec(_spec)
sys.modules["landing_batch_drainer"] = drn
_spec.loader.exec_module(drn)


# --------------------------------------------------------------------------- #
# Helpers.
# --------------------------------------------------------------------------- #
def _fake_batch_land_payload(
    *, included: list[dict], excluded: list[dict] | None = None, green: bool = True
) -> dict:
    return {
        "mode": "dry-run",
        "run_label": "stub",
        "base_sha": "b" * 40,
        "integration_sha": ("i" * 40) if included else None,
        "green": green,
        "applied": False,
        "integration_pr": None,
        "manifest": "/tmp/manifest.md",
        "included": included,
        "excluded": excluded or [],
        "validations": [
            {"lane": "backend blocker", "ok": green, "command": "cd backend && ..."}
        ],
        "advisories": [],
    }


def _install_fake_batch_land(tmp: Path, payload: dict) -> None:
    """Write a fake batch_land.py that prints ``payload`` as JSON and exits 0.

    The drainer invokes ``sys.executable <BATCH_LAND> ... --json``; we point its
    ``BATCH_LAND`` at this stub so the real engine never runs.
    """
    stub = tmp / "fake_batch_land.py"
    stub.write_text(
        "import json,sys\n"
        f"print(json.dumps({payload!r}))\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    drn.BATCH_LAND = stub  # redirect the module-level path


def _args(**overrides):
    """Build an argparse-like namespace with drainer defaults + overrides."""
    parser = drn.build_parser()
    base = parser.parse_args([])
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


# --------------------------------------------------------------------------- #
# Projection math.
# --------------------------------------------------------------------------- #
def test_projection_serial_tail_is_linear_in_n():
    p = drn.project(7, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    # k-th PR waits k*(V+M); tail = N*(V+M) = 7*9.5.
    assert p.serial_tail_min == 7 * 9.5 == 66.5


def test_projection_batch_tail_is_constant_in_n():
    small = drn.project(2, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    big = drn.project(50, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    # Batch tail = W + V + M, independent of N.
    assert small.batch_tail_min == big.batch_tail_min == 8.0 + 9.5 == 17.5


def test_projection_serial_total_is_triangular():
    p = drn.project(4, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    # (V+M) * N*(N+1)/2 = 9.5 * 10 = 95.
    assert p.serial_total_wait_min == 9.5 * (4 * 5 / 2) == 95.0


def test_projection_tail_saved_matches_design_doc_table():
    # Design doc table (V=8, M=1.5, W=8): N=7 -> tail saved 49.0 min.
    p = drn.project(7, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    assert p.tail_saved_min == 66.5 - 17.5 == 49.0


def test_projection_meets_20min_target_flag():
    p = drn.project(10, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    # Batch tail 17.5 <= 20 -> meets target even at a 10-deep queue.
    assert p.batch_tail_min <= 20.0
    assert p.to_dict()["meets_20min_target"] is True


def test_projection_zero_pr_batch_is_all_zero():
    p = drn.project(0, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    assert p.serial_tail_min == 0.0
    assert p.batch_tail_min == 0.0
    assert p.tail_saved_min == 0.0
    assert p.total_saved_min == 0.0


def test_projection_negative_n_clamped_to_zero():
    p = drn.project(-3, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    assert p.n == 0


# --------------------------------------------------------------------------- #
# Report shape.
# --------------------------------------------------------------------------- #
def test_report_counts_and_lists_included_excluded():
    payload = _fake_batch_land_payload(
        included=[
            {"number": 11, "title": "feat a", "author": "alice"},
            {"number": 12, "title": "fix b", "author": "bob"},
        ],
        excluded=[
            {
                "number": 99,
                "title": "migration",
                "reason": "sensitive path",
                "detail": "migration:backend/migrations/x.py",
                "needs_human": True,
            }
        ],
    )
    proj = drn.project(2, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="shadow",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["would_batch_count"] == 2
    assert report["would_exclude_count"] == 1
    assert report["lands_anything"] is False
    assert report["combined_tree_green"] is True
    assert [x["number"] for x in report["would_batch"]] == [11, 12]
    assert report["would_exclude"][0]["needs_human"] is True
    assert report["schema"] == "landing-batch-drainer/shadow.v1"


def test_report_markdown_mentions_migration_exclusion_and_projection():
    payload = _fake_batch_land_payload(
        included=[{"number": 11, "title": "feat a", "author": "alice"}],
        excluded=[
            {"number": 99, "title": "db change", "reason": "sensitive path",
             "detail": "migration:x", "needs_human": True}
        ],
    )
    proj = drn.project(1, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="shadow",
        generated_at="2026-06-28 00:00 UTC",
    )
    md = drn.render_markdown(report)
    assert "SHADOW MODE" in md
    assert "LANDED NOTHING" in md
    assert "#99" in md and "sensitive path" in md
    assert "Tail-PR wait saved" in md


def test_report_markdown_empty_queue_still_renders():
    payload = _fake_batch_land_payload(included=[])
    proj = drn.project(0, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="shadow",
        generated_at="2026-06-28 00:00 UTC",
    )
    md = drn.render_markdown(report)
    assert "No eligible `ready-to-land` PRs to batch this cycle." in md
    assert "Empty/zero-PR batch this cycle" in md


# --------------------------------------------------------------------------- #
# End-to-end drain() with a stubbed batch_land.py (no real git/gh/CI).
# --------------------------------------------------------------------------- #
def test_drain_shadow_writes_json_md_and_latest_pointer():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        payload = _fake_batch_land_payload(
            included=[{"number": 7, "title": "x", "author": "a"}]
        )
        _install_fake_batch_land(tmp, payload)
        out_dir = tmp / "shadow"
        report = drn.drain(_args(
            shadow=True, apply=False, repo_root=str(tmp), run_label="RUN1",
            out_dir=str(out_dir),
        ))
        assert report["mode"] == "shadow"
        assert report["would_batch_count"] == 1
        assert (out_dir / "RUN1.json").is_file()
        assert (out_dir / "RUN1.md").is_file()
        assert (out_dir / "latest.json").is_file()
        assert (out_dir / "latest.md").is_file()
        loaded = json.loads((out_dir / "RUN1.json").read_text())
        assert loaded["projection"]["meets_20min_target"] is True


def test_drain_shadow_never_passes_apply_to_batch_land():
    # The stub records argv; assert --dry-run (never --apply) reached batch_land.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        argv_log = tmp / "argv.txt"
        stub = tmp / "fake_batch_land.py"
        payload = _fake_batch_land_payload(included=[])
        stub.write_text(
            "import json,sys\n"
            f"open({str(argv_log)!r},'w').write(' '.join(sys.argv))\n"
            f"print(json.dumps({payload!r}))\n",
            encoding="utf-8",
        )
        drn.BATCH_LAND = stub
        drn.drain(_args(shadow=True, apply=False, repo_root=str(tmp),
                        run_label="R", out_dir=str(tmp / "s")))
        recorded = argv_log.read_text()
        assert "--dry-run" in recorded
        assert "--apply" not in recorded


def test_drain_passes_prs_through_to_batch_land():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        argv_log = tmp / "argv.txt"
        stub = tmp / "fake_batch_land.py"
        payload = _fake_batch_land_payload(included=[])
        stub.write_text(
            "import json,sys\n"
            f"open({str(argv_log)!r},'w').write(' '.join(sys.argv))\n"
            f"print(json.dumps({payload!r}))\n",
            encoding="utf-8",
        )
        drn.BATCH_LAND = stub
        drn.drain(_args(shadow=True, apply=False, repo_root=str(tmp),
                        run_label="R", out_dir=str(tmp / "s"), prs="1,2,3"))
        recorded = argv_log.read_text()
        assert "--prs 1,2,3" in recorded


def test_drain_apply_refuses_without_env_seatbelt():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _install_fake_batch_land(tmp, _fake_batch_land_payload(included=[]))
        os.environ.pop(drn.APPLY_ENABLED_ENV, None)
        raised = False
        try:
            drn.drain(_args(
                shadow=False, apply=True, repo_root=str(tmp),
                session_id="sid", session_name="sname", session_source="ssrc",
                out_dir=str(tmp / "s"),
            ))
        except drn.DrainerError as exc:
            raised = True
            assert drn.APPLY_ENABLED_ENV in str(exc)
        assert raised, "expected --apply to refuse without the env seatbelt"


def test_drain_apply_refuses_without_session_metadata():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _install_fake_batch_land(tmp, _fake_batch_land_payload(included=[]))
        os.environ[drn.APPLY_ENABLED_ENV] = "1"
        raised = False
        try:
            drn.drain(_args(
                shadow=False, apply=True, repo_root=str(tmp),
                session_id="", session_name="", session_source="",
                out_dir=str(tmp / "s"),
            ))
        except drn.DrainerError as exc:
            raised = True
            assert "session" in str(exc).lower()
        finally:
            os.environ.pop(drn.APPLY_ENABLED_ENV, None)
        assert raised, "expected --apply to refuse without session metadata"


def test_report_apply_engine_error_is_failed():
    # ENGINE ERROR: apply mode + batch_land.py exited NONZERO (a git/gh crash) ->
    # apply_failed. This is the ONLY genuine apply failure -- it must propagate
    # nonzero so the watchdog/monitoring sees a real fault. `included` here is
    # whatever the crashing engine managed to print; the rc is the gate.
    payload = _fake_batch_land_payload(
        included=[{"number": 9, "title": "x", "author": "a"}], green=False
    )
    payload["applied"] = False
    payload["_batch_land_rc"] = 2  # engine errored
    proj = drn.project(1, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="apply",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["apply_failed"] is True
    assert report["applied"] is False


def test_report_apply_red_tree_clean_exit_is_noop_not_failed():
    # RED NO-OP (the storm-killer, 2026-06-29): a NON-EMPTY batch whose combined
    # tree had no green subset -> batch_land.py lands NOTHING and now exits CLEANLY
    # (rc 0, red_no_op=True). Even though candidates existed and applied=False, this
    # is the HEALTHY "cannot batch right now; serial queue takes over" outcome, NOT
    # a failure. Before this fix it exited 2 and red-flagged EVERY drainer fire on a
    # red backlog (a failure storm) and false-tripped the liveness watchdog. See
    # docs/dev/2026-06-29-drainer-bisect-noop-on-red.md.
    payload = _fake_batch_land_payload(
        included=[], excluded=[{"number": 9, "title": "x", "reason": "broke combined validation"}],
        green=False,
    )
    payload["applied"] = False
    payload["red_no_op"] = True
    payload["_batch_land_rc"] = 0  # clean no-op exit
    proj = drn.project(0, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="apply",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["apply_failed"] is False
    assert report["red_no_op"] is True
    assert report["applied"] is False


def test_report_apply_empty_batch_clean_exit_is_noop_not_failed():
    # NO-OP FAST-EXIT (event-driven trigger, 2026-06-29): an EMPTY projected batch
    # on the apply path with a CLEAN engine exit (rc 0) is a healthy no-op, NOT
    # apply_failed -- most `workflow_run` events find nothing newly ready-to-land,
    # and treating each as a failure would RED the drainer + false-trip the
    # watchdog. See docs/dev/2026-06-29-batch-trigger-reliability.md.
    payload = _fake_batch_land_payload(included=[], green=False)
    payload["applied"] = False
    payload["_batch_land_rc"] = 0
    proj = drn.project(0, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="apply",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["apply_failed"] is False
    assert report["would_batch_count"] == 0


def test_report_apply_empty_batch_engine_error_still_failed():
    # The other side: an empty batch is a no-op ONLY on a clean exit. An engine
    # error (rc!=0) on an empty projection is still a real failure -- the fast-exit
    # must not swallow a crash.
    payload = _fake_batch_land_payload(included=[], green=False)
    payload["applied"] = False
    payload["_batch_land_rc"] = 2
    proj = drn.project(0, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="apply",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["apply_failed"] is True


def test_report_apply_not_failed_when_landed():
    payload = _fake_batch_land_payload(
        included=[{"number": 1, "title": "t", "author": "a"}], green=True
    )
    payload["applied"] = True
    payload["_batch_land_rc"] = 0
    proj = drn.project(1, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="apply",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["apply_failed"] is False


def test_report_shadow_is_never_apply_failed():
    payload = _fake_batch_land_payload(included=[], green=False)
    payload["applied"] = False
    proj = drn.project(0, validate_min=8.0, merge_min=1.5, cadence_min=8.0)
    report = drn.build_report(
        payload, projection=proj, run_label="rl", mode="shadow",
        generated_at="2026-06-28 00:00 UTC",
    )
    assert report["apply_failed"] is False


def test_main_apply_returns_2_when_nothing_landed():
    # End-to-end: --apply with a stub whose ENGINE errored (sys.exit(2)) -> main
    # rc 2. Even an empty projection is a real failure when batch_land.py itself
    # exits nonzero (the no-op fast-exit only spares a CLEAN empty exit; an engine
    # error is still loud). A clean empty-batch no-op (rc 0) is covered by the
    # report-level tests above.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        payload = _fake_batch_land_payload(included=[], green=False)
        payload["applied"] = False
        stub = tmp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            f"print(json.dumps({payload!r}))\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        drn.BATCH_LAND = stub
        os.environ[drn.APPLY_ENABLED_ENV] = "1"
        import io
        import contextlib

        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = drn.main([
                    "--apply", "--repo-root", str(tmp), "--run-label", "R",
                    "--out-dir", str(tmp / "s"),
                    "--session-id", "sid", "--session-name", "n",
                    "--session-source", "src",
                ])
        finally:
            os.environ.pop(drn.APPLY_ENABLED_ENV, None)
        assert rc == 2


def test_main_apply_returns_0_on_red_no_op():
    # End-to-end STORM-KILLER: --apply with a stub that reports a RED NO-OP -- it
    # had candidates but landed none (applied=False, red_no_op=True) and exited
    # CLEANLY (sys.exit(0)). The drainer must return 0 (a healthy no-op), NOT 2.
    # This is the exact live failure: the drainer fires on every queue completion;
    # on a red backlog it would otherwise exit nonzero on EVERY fire -> a failure
    # storm that false-trips the watchdog. With batch_land.py now exiting 0 on a
    # red tree, the drainer treats it as the clean no-op it is.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        payload = _fake_batch_land_payload(
            included=[],
            excluded=[{"number": 7, "title": "x", "reason": "broke combined validation"}],
            green=False,
        )
        payload["applied"] = False
        payload["red_no_op"] = True
        stub = tmp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            f"print(json.dumps({payload!r}))\n"
            "sys.exit(0)\n",  # red tree is a CLEAN exit now
            encoding="utf-8",
        )
        drn.BATCH_LAND = stub
        os.environ[drn.APPLY_ENABLED_ENV] = "1"
        import io
        import contextlib

        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = drn.main([
                    "--apply", "--repo-root", str(tmp), "--run-label", "R",
                    "--out-dir", str(tmp / "s"),
                    "--session-id", "sid", "--session-name", "n",
                    "--session-source", "src",
                ])
        finally:
            os.environ.pop(drn.APPLY_ENABLED_ENV, None)
        assert rc == 0


def test_drain_raises_on_unparseable_batch_land_output():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        stub = tmp / "fake_batch_land.py"
        stub.write_text("print('not json at all')\n", encoding="utf-8")
        drn.BATCH_LAND = stub
        raised = False
        try:
            drn.drain(_args(shadow=True, apply=False, repo_root=str(tmp),
                            run_label="R", out_dir=str(tmp / "s")))
        except drn.DrainerError:
            raised = True
        assert raised, "expected a DrainerError on unparseable batch_land JSON"


# --------------------------------------------------------------------------- #
# Resilient JSON extraction (the 2026-06-28 scheduled-run failure hardening).
#
# batch_land.py shells out to git (worktree add / checkout -B / merge --abort)
# whose progress + `fatal:` lines can LEAK onto stdout AHEAD of the --json report
# and break a naive json.loads. The drainer must recover the JSON object rather
# than die -- a leaked git line must never wedge an ingestion-critical lander.
# --------------------------------------------------------------------------- #
def test_extract_json_fast_path_clean_stdout():
    assert drn.extract_json_object('{"green": true, "included": []}') == {
        "green": True,
        "included": [],
    }


def test_extract_json_recovers_oneline_json_after_git_noise():
    # The EXACT real failure: git worktree/checkout lines precede a one-line report.
    noisy = (
        "Preparing worktree (detached HEAD d67bf9b50)\n"
        "Switched to a new branch 'batch-land/integration-20260628-194349'\n"
        "fatal: There is no merge to abort (MERGE_HEAD missing).\n"
        '{"green": false, "included": [], "excluded": [{"number": 1648}]}'
    )
    obj = drn.extract_json_object(noisy)
    assert obj is not None
    assert obj["green"] is False
    assert obj["excluded"][0]["number"] == 1648


def test_extract_json_recovers_multiline_json_after_noise():
    # A pretty-printed (multi-line) report preceded by git noise.
    noisy = (
        "Preparing worktree (detached HEAD abc)\n"
        "{\n"
        '  "green": true,\n'
        '  "included": [{"number": 7, "title": "a {brace} in text"}]\n'
        "}\n"
    )
    obj = drn.extract_json_object(noisy)
    assert obj is not None
    assert obj["included"][0]["number"] == 7
    # The brace inside the string value must not confuse the balanced scan.
    assert obj["included"][0]["title"] == "a {brace} in text"


def test_extract_json_returns_none_on_pure_garbage():
    assert drn.extract_json_object("not json at all\nstill not json") is None
    assert drn.extract_json_object("") is None


def test_extract_json_picks_last_object_when_multiple():
    # If multiple objects appear, the report is the LAST one printed.
    text = '{"stale": true}\nnoise\n{"green": true, "final": true}'
    obj = drn.extract_json_object(text)
    assert obj == {"green": True, "final": True}


def test_drain_survives_git_noise_prefixed_report():
    # End-to-end: a batch_land stub that prints git noise THEN the JSON report,
    # and exits nonzero (as the real all-excluded/red-tree dry-run did). The
    # drainer must still produce a report, not raise.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        stub = tmp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            "print('Preparing worktree (detached HEAD abc)')\n"
            "print(\"Switched to a new branch 'batch-land/integration-x'\")\n"
            "sys.stderr.write('fatal: There is no merge to abort')\n"
            "print(json.dumps({'included':[],'excluded':[{'number':1648,"
            "'title':'x','reason':'conflict'}],'green':False,'base_sha':'b'*40,"
            "'integration_sha':None,'validations':[],'advisories':[]}))\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        drn.BATCH_LAND = stub
        report = drn.drain(
            _args(shadow=True, apply=False, repo_root=str(tmp),
                  run_label="R", out_dir=str(tmp / "s"))
        )
        # Recovered the report despite the leaked git lines + nonzero exit.
        assert report["would_batch_count"] == 0
        assert report["would_exclude_count"] == 1
        assert report["would_exclude"][0]["number"] == 1648


def test_main_json_strips_internal_keys(capsys_unavailable=None):
    # main(--json) must not leak the _json_path/_md_path internal keys.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _install_fake_batch_land(
            tmp, _fake_batch_land_payload(
                included=[{"number": 1, "title": "t", "author": "a"}]
            )
        )
        import io
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = drn.main([
                "--shadow", "--json", "--repo-root", str(tmp),
                "--run-label", "R", "--out-dir", str(tmp / "s"),
            ])
        assert rc == 0
        out = json.loads(buf.getvalue())
        assert "_json_path" not in out
        assert "_md_path" not in out
        assert out["would_batch_count"] == 1


# --------------------------------------------------------------------------- #
# Self-runner (no pytest).
# --------------------------------------------------------------------------- #
def _run_standalone() -> int:
    tests = sorted(
        (name, fn)
        for name, fn in globals().items()
        if name.startswith("test_") and callable(fn)
    )
    # Each test gets a fresh BATCH_LAND each time it installs a stub, but reset the
    # module path between tests so a stub never leaks into the next test.
    original_batch_land = drn.BATCH_LAND
    failures = 0
    for name, fn in tests:
        drn.BATCH_LAND = original_batch_land
        try:
            fn()
            print(f"PASS {name}")
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - test harness
            failures += 1
            print(f"FAIL {name}: {exc!r}")
            import traceback

            traceback.print_exc()
    drn.BATCH_LAND = original_batch_land
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())
