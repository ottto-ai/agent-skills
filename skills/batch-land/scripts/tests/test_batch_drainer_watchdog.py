#!/usr/bin/env python3
"""Unit tests for ``batch_drainer_watchdog`` (the batch-lander health-monitor).

Runnable two ways (matching ``test_landing_batch_drainer.py`` /
``test_batch_land.py``):
  * ``pytest .agents/skills/batch-land/scripts/tests/test_batch_drainer_watchdog.py``
  * ``python3 .agents/skills/batch-land/scripts/tests/test_batch_drainer_watchdog.py``
    (no pytest dependency; a tiny self-runner executes every ``test_*`` function).

Coverage:
  * LIVENESS assessment: no runs / stale newest / unhealthy newest / fresh /
    active-in-flight.
  * BACKLOG / SLO assessment: within-SLO / breach / mid-land exclusion /
    missing-data conservatism / worst-first ordering.
  * Alert side-effects: Slack post is best-effort (never raises), the conspicuous
    .local-state signal + STALL marker write-and-self-clear, the orchestrator-bus
    append.
  * Self-heal gating: liveness stall re-dispatches, a pure SLO breach does NOT.
  * Self-heal TARGET (the gap fixed here): the kick re-dispatches the SERIAL
    Landing Queue scan (landing-queue.yml) -- whose completion re-arms the
    drainer's workflow_run trigger -- NOT the drainer's own dry-run dispatch;
    overridable; shells the no-input scan path; best-effort on gh failure.
  * main() exit contract: 0 healthy, 3 on stall, 0 with --soft-exit.
  * FAILURE-MODE HARDENING (the wedge contract): proves via batch_land.py's own
    exclusion helpers that a migration/sensitive PR is excluded (routed to the
    serial queue), and that the drainer's --apply path returns nonzero on a no-op
    apply so a failed run can't false-green and wedge the next.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import stat
import sys
import tempfile
from pathlib import Path

SKILL_SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_SCRIPTS.parents[3]
sys.path.insert(0, str(SKILL_SCRIPTS))

_spec = importlib.util.spec_from_file_location(
    "batch_drainer_watchdog", SKILL_SCRIPTS / "batch_drainer_watchdog.py"
)
assert _spec and _spec.loader
wd = importlib.util.module_from_spec(_spec)
sys.modules["batch_drainer_watchdog"] = wd
_spec.loader.exec_module(wd)

# The drainer (for the apply-failure hardening test).
_dspec = importlib.util.spec_from_file_location(
    "landing_batch_drainer", SKILL_SCRIPTS / "landing_batch_drainer.py"
)
assert _dspec and _dspec.loader
drn = importlib.util.module_from_spec(_dspec)
sys.modules["landing_batch_drainer"] = drn
_dspec.loader.exec_module(drn)

NOW = dt.datetime(2026, 6, 28, 19, 40, tzinfo=dt.UTC)


# --------------------------------------------------------------------------- #
# Helpers.
# --------------------------------------------------------------------------- #
def _run(
    minutes_ago: float | None,
    *,
    status="completed",
    conclusion="success",
    rid=1,
    event="schedule",  # default = landing run; dispatch dry-runs pass event="workflow_dispatch"
):
    created = (NOW - dt.timedelta(minutes=minutes_ago)) if minutes_ago is not None else None
    return wd.RunInfo(
        database_id=rid, status=status, conclusion=conclusion, created_at=created, event=event
    )


def _pr(number, minutes_ago: float | None, *, is_landing=False, title="t", author="a"):
    # minutes_ago=None models a FAILED label-time lookup: ready_since unknown,
    # ready_since_known=False (fetch_ready_prs sets the flag the same way).
    ready = (NOW - dt.timedelta(minutes=minutes_ago)) if minutes_ago is not None else None
    return wd.ReadyPR(
        number=number,
        title=title,
        author=author,
        ready_since=ready,
        is_landing=is_landing,
        ready_since_known=minutes_ago is not None,
    )


# --------------------------------------------------------------------------- #
# Time parsing.
# --------------------------------------------------------------------------- #
def test_parse_iso8601_handles_z_suffix():
    ts = wd.parse_iso8601("2026-06-28T18:07:11Z")
    assert ts == dt.datetime(2026, 6, 28, 18, 7, 11, tzinfo=dt.UTC)


def test_parse_iso8601_bad_returns_none():
    assert wd.parse_iso8601("") is None
    assert wd.parse_iso8601("not-a-date") is None


def test_age_minutes_is_nonnegative():
    assert wd.age_minutes(NOW + dt.timedelta(minutes=5), now=NOW) == 0.0
    assert wd.age_minutes(NOW - dt.timedelta(minutes=30), now=NOW) == 30.0


# --------------------------------------------------------------------------- #
# LIVENESS.
# --------------------------------------------------------------------------- #
def test_liveness_no_runs_is_stall():
    v = wd.assess_liveness([], max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "no_runs"


def test_liveness_stale_newest_is_stall():
    # Mirrors the real incident: newest run 86 min old (last shadow run 18:07).
    v = wd.assess_liveness([_run(86)], max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "stale_run"
    assert v.newest_run_age_min == 86.0


def test_liveness_fresh_newest_is_ok():
    v = wd.assess_liveness([_run(5)], max_run_age_min=20.0, now=NOW)
    assert not v.stalled and v.reason == "fresh_run"


def test_liveness_unhealthy_recent_is_stall():
    # Recent but failed: a failing drainer is not a working drainer.
    v = wd.assess_liveness(
        [_run(3, conclusion="failure")], max_run_age_min=20.0, now=NOW
    )
    assert v.stalled and v.reason == "unhealthy_run"


def test_liveness_active_run_within_bound_is_alive():
    # A recent in-flight landing run beats a stale completed one.
    runs = [_run(90, rid=1), _run(5, status="in_progress", conclusion="", rid=2)]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert not v.stalled and v.reason == "active_run" and v.newest_run_id == 2


def test_liveness_stuck_active_run_is_stall():
    # autoreview P2: an in_progress run stuck past the active bound is a stall,
    # not "healthy forever".
    runs = [_run(45, status="in_progress", conclusion="", rid=2)]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW, max_active_age_min=30.0)
    assert v.stalled and v.reason == "stuck_active" and v.newest_run_id == 2


def test_liveness_only_dispatch_runs_is_stall():
    # autoreview P1: dispatch dry-runs do NOT land, so a workflow that only has
    # recent dispatch runs (and no scheduled landing run) is a LANDING stall --
    # the dispatch must not reset the liveness clock.
    runs = [_run(2, rid=9, event="workflow_dispatch")]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "no_runs"
    assert "dispatch" in v.detail.lower()


def test_liveness_fresh_schedule_run_beats_recent_dispatch():
    # A fresh SCHEDULED run is alive; a fresher dispatch dry-run is ignored for
    # the landing-liveness judgment.
    runs = [_run(6, rid=1, event="schedule"), _run(1, rid=2, event="workflow_dispatch")]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert not v.stalled and v.reason == "fresh_run" and v.newest_run_id == 1


def test_liveness_stale_schedule_not_masked_by_recent_dispatch():
    # The masking bug: a stale scheduled run + a fresh dispatch must STILL be a
    # stall (the dispatch drained nothing).
    runs = [_run(90, rid=1, event="schedule"), _run(2, rid=2, event="workflow_dispatch")]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "stale_run" and v.newest_run_id == 1


def test_liveness_picks_newest_schedule_among_many():
    runs = [
        _run(90, rid=1, event="schedule"),
        _run(4, rid=2, event="schedule"),
        _run(40, rid=3, event="schedule"),
    ]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert not v.stalled and v.newest_run_id == 2


# --------------------------------------------------------------------------- #
# LIVENESS — event-driven `workflow_run` trigger (2026-06-29).
# The drainer now LANDS on `workflow_run` (serial-queue completion) as well as
# `schedule`; both add `--apply`. So a fresh `workflow_run` run must satisfy
# liveness, and a `workflow_dispatch` run must STILL not (it is a --shadow dry run).
# See docs/dev/2026-06-29-batch-trigger-reliability.md.
# --------------------------------------------------------------------------- #
def test_workflow_run_is_a_landing_event():
    # Membership contract: workflow_run counts as a landing event; dispatch never.
    assert "schedule" in wd._LANDING_EVENTS
    assert "workflow_run" in wd._LANDING_EVENTS
    assert "workflow_dispatch" not in wd._LANDING_EVENTS
    assert wd.RunInfo(1, "completed", "success", NOW, event="workflow_run").is_landing_event
    assert not wd.RunInfo(
        2, "completed", "success", NOW, event="workflow_dispatch"
    ).is_landing_event


def test_liveness_fresh_workflow_run_is_ok():
    # A fresh `workflow_run` landing run satisfies liveness on its own.
    v = wd.assess_liveness(
        [_run(5, rid=1, event="workflow_run")], max_run_age_min=20.0, now=NOW
    )
    assert not v.stalled and v.reason == "fresh_run" and v.newest_run_id == 1


def test_liveness_workflow_run_satisfies_when_schedule_stale():
    # The whole point of the event-driven trigger: even if the `schedule` backstop
    # is stale, a recent `workflow_run` land keeps the pipeline LIVE (no false RED).
    runs = [
        _run(90, rid=1, event="schedule"),
        _run(3, rid=2, event="workflow_run"),
    ]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert not v.stalled and v.reason == "fresh_run" and v.newest_run_id == 2


def test_liveness_only_dispatch_still_stall_post_workflow_run():
    # Widening to include workflow_run must NOT blind the watchdog: a workflow with
    # ONLY dispatch dry-runs (no schedule, no workflow_run) is still a LANDING
    # stall -- the dispatch drained nothing and must not reset the clock.
    runs = [_run(2, rid=9, event="workflow_dispatch")]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "no_runs"
    assert "dispatch" in v.detail.lower()


def test_liveness_stale_workflow_run_is_stall():
    # A workflow_run landing run that itself went stale (no newer land) is a stall,
    # exactly like a stale scheduled run -- the filter widening did not soften the
    # staleness clock.
    runs = [_run(80, rid=1, event="workflow_run")]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "stale_run" and v.newest_run_age_min == 80.0


def test_liveness_stale_workflow_run_not_masked_by_recent_dispatch():
    # Mirror the schedule masking test for the new event: a stale workflow_run land
    # + a fresh dispatch must STILL be a stall (the dispatch drained nothing).
    runs = [
        _run(90, rid=1, event="workflow_run"),
        _run(2, rid=2, event="workflow_dispatch"),
    ]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "stale_run" and v.newest_run_id == 1


def test_skipped_workflow_run_is_not_a_landing_event():
    # autoreview P1: a `workflow_run` run that the drainer job `if:` SKIPPED (the
    # self-loop / non-success guards) is recorded with conclusion `skipped` and ran
    # NO --apply job. It must NOT count as a landing event -- otherwise a recent
    # skipped run (e.g. the drainer's own integration-PR land completion) masks a
    # real stall.
    assert not wd.RunInfo(
        1, "completed", "skipped", NOW, event="workflow_run"
    ).is_landing_event
    assert not wd.RunInfo(
        2, "completed", "neutral", NOW, event="workflow_run"
    ).is_landing_event
    # A real applied workflow_run (success) IS a landing event.
    assert wd.RunInfo(
        3, "completed", "success", NOW, event="workflow_run"
    ).is_landing_event


def test_liveness_recent_skipped_workflow_run_does_not_mask_stale_land():
    # The exact P1 failure: a stale real land (90 min) + a FRESH skipped
    # workflow_run (2 min, the drainer's own integration-PR land that the if:
    # skipped). The skipped run must be ignored, so the verdict is STILL a stall on
    # the stale real land -- not a false `fresh_run` off the skipped run.
    runs = [
        _run(90, rid=1, event="workflow_run", conclusion="success"),
        _run(2, rid=2, event="workflow_run", conclusion="skipped"),
    ]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "stale_run" and v.newest_run_id == 1


def test_liveness_only_skipped_workflow_runs_is_stall():
    # A workflow that has ONLY skipped workflow_run runs (all self-loop/non-success
    # completions, no real land) is a landing stall -- none executed --apply.
    runs = [
        _run(2, rid=1, event="workflow_run", conclusion="skipped"),
        _run(5, rid=2, event="workflow_run", conclusion="skipped"),
    ]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert v.stalled and v.reason == "no_runs"


def test_liveness_active_workflow_run_with_empty_conclusion_is_alive():
    # An in-flight workflow_run apply (status in_progress, empty conclusion) is a
    # landing run mid-drain -- the skipped-conclusion exclusion must not wrongly
    # drop an active run (empty conclusion != skipped).
    runs = [_run(3, rid=1, status="in_progress", conclusion="", event="workflow_run")]
    v = wd.assess_liveness(runs, max_run_age_min=20.0, now=NOW)
    assert not v.stalled and v.reason == "active_run" and v.newest_run_id == 1


# --------------------------------------------------------------------------- #
# BACKLOG / SLO.
# --------------------------------------------------------------------------- #
def test_backlog_within_slo_is_ok():
    v = wd.assess_backlog([_pr(1, 5), _pr(2, 18)], slo_min=20.0, now=NOW)
    assert not v.breached and v.reason == "within_slo"


def test_backlog_breach_when_pr_past_slo():
    v = wd.assess_backlog([_pr(1, 35)], slo_min=20.0, now=NOW)
    assert v.breached and v.reason == "slo_breach"
    assert v.worst_age_min == 35.0
    assert [p.number for p in v.offenders] == [1]


def test_backlog_excludes_pr_currently_landing():
    # A PR mid-land (inside an in_progress queue run) is NOT an offender.
    v = wd.assess_backlog([_pr(1, 45, is_landing=True)], slo_min=20.0, now=NOW)
    assert not v.breached


def test_merging_status_set_excludes_queued():
    # autoreview P1: only in_progress counts as "landing"; a queued/pending queue
    # run (serialized behind the lock, can sit stale) must NOT suppress the SLO
    # alert. Mirrors batch_land.py's MERGING_QUEUE_STATUSES.
    assert "in_progress" in wd._MERGING_QUEUE_STATUSES
    assert "queued" not in wd._MERGING_QUEUE_STATUSES
    assert "pending" not in wd._MERGING_QUEUE_STATUSES
    assert "waiting" not in wd._MERGING_QUEUE_STATUSES


def test_backlog_fails_closed_on_unknown_ready_since():
    # autoreview P2: a ready PR whose label time can't be determined must FAIL
    # CLOSED -- surfaced as an offender, never silently skipped (and never aged
    # by updatedAt, which advances on later activity and would dodge the SLO).
    v = wd.assess_backlog([_pr(1, None)], slo_min=20.0, now=NOW)
    assert v.breached and v.reason == "unknown_ready_time"
    assert v.worst_age_min is None
    assert [p.number for p in v.offenders] == [1]


def test_backlog_unknown_landing_pr_is_still_excluded():
    # A PR mid-land is handled regardless of whether its label time is known.
    v = wd.assess_backlog([_pr(1, None, is_landing=True)], slo_min=20.0, now=NOW)
    assert not v.breached


def test_backlog_known_breach_dominates_label_over_unknown():
    # A concrete SLO breach + an unknown-age PR: verdict labels as slo_breach and
    # worst_age_min comes from the known breach; the unknown PR sorts last.
    v = wd.assess_backlog([_pr(1, None), _pr(2, 40)], slo_min=20.0, now=NOW)
    assert v.breached and v.reason == "slo_breach"
    assert v.worst_age_min == 40.0
    assert [p.number for p in v.offenders] == [2, 1]


def test_render_console_no_crash_on_unknown_age_offender():
    # The unknown-age (worst_age_min=None) path must render, not raise on a
    # None :.0f format.
    backlog = wd.assess_backlog([_pr(7, None)], slo_min=20.0, now=NOW)
    liveness = wd.assess_liveness([], max_run_age_min=20.0, now=NOW)
    report = wd.build_report(
        liveness=liveness,
        backlog=backlog,
        max_run_age_min=20.0,
        slo_min=20.0,
        drainer_workflow="landing-queue-batch-shadow.yml",
        now=NOW,
    )
    out = wd.render_console(report)
    assert "unknown_ready_time" in out
    assert "#7" in out
    # The alert text/blocks/bus builders must also not crash on None ages.
    assert wd._slack_text(report)
    assert wd._slack_blocks(report)


def test_backlog_orders_worst_first():
    v = wd.assess_backlog(
        [_pr(1, 25), _pr(2, 50), _pr(3, 30)], slo_min=20.0, now=NOW
    )
    assert [p.number for p in v.offenders] == [2, 3, 1]


# --------------------------------------------------------------------------- #
# [pr:...] run-name parsing.
# --------------------------------------------------------------------------- #
def test_parse_pr_numbers_from_batch_runname():
    assert wd._parse_pr_numbers("Landing Queue [pr:1646,1636,1632] [dry-run:false]") == {
        1646,
        1636,
        1632,
    }


def test_parse_pr_numbers_single_and_scan():
    assert wd._parse_pr_numbers("Landing Queue [pr:1648]") == {1648}
    assert wd._parse_pr_numbers("Landing Queue [pr:scan]") == set()


# --------------------------------------------------------------------------- #
# Alert side-effects.
# --------------------------------------------------------------------------- #
def test_post_slack_empty_url_is_noop_false():
    assert wd.post_slack("", "hi") is False


def test_post_slack_never_raises_on_bad_url():
    # Unreachable host: must return False, not raise (best-effort contract).
    assert wd.post_slack("http://127.0.0.1:0/nope", "hi") is False


def _stall_report(stalled=True, breached=False, liveness_reason="stale_run"):
    return {
        "schema": "batch-drainer-watchdog/health.v1",
        "run_label": "20260628-194000",
        "generated_at": "2026-06-28 19:40 UTC",
        "stalled": stalled,
        "max_run_age_min": 20.0,
        "slo_min": 20.0,
        "drainer_workflow": "landing-queue-batch-shadow.yml",
        "run_url": None,
        "liveness": {
            "stalled": stalled and liveness_reason != "within_slo",
            "reason": liveness_reason,
            "detail": "newest run 86 min old",
            "newest_run_id": 1,
            "newest_run_age_min": 86.0,
        },
        "backlog": {
            "breached": breached,
            "reason": "slo_breach" if breached else "within_slo",
            "worst_age_min": 35.0 if breached else None,
            "offenders": (
                [{"number": 7, "title": "x", "author": "a", "age_min": 35.0}]
                if breached
                else []
            ),
        },
    }


def test_write_signal_writes_latest_and_stall_marker():
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "wd"
        latest, marker = wd.write_signal(_stall_report(), out_dir=out)
        assert latest.exists() and json.loads(latest.read_text())["stalled"] is True
        assert marker is not None and marker.exists()
        assert "STALL detected" in marker.read_text()


def test_write_signal_clears_stale_marker_on_recovery():
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "wd"
        wd.write_signal(_stall_report(stalled=True), out_dir=out)  # create marker
        assert (out / "STALL").exists()
        # Now a healthy run must remove it (pipeline recovered).
        latest, marker = wd.write_signal(_stall_report(stalled=False), out_dir=out)
        assert marker is None
        assert not (out / "STALL").exists()
        assert json.loads(latest.read_text())["stalled"] is False


def test_append_bus_signal_writes_block_on_stall():
    with tempfile.TemporaryDirectory() as tmp:
        bus = Path(tmp) / "claude-bus.md"
        bus.write_text("# bus\n", encoding="utf-8")
        ok = wd.append_bus_signal(_stall_report(breached=True), bus_path=bus)
        assert ok
        text = bus.read_text()
        assert "BATCH-LANDER STALL" in text and "#7" in text


def test_append_bus_signal_noop_when_healthy():
    with tempfile.TemporaryDirectory() as tmp:
        bus = Path(tmp) / "claude-bus.md"
        bus.write_text("# bus\n", encoding="utf-8")
        assert wd.append_bus_signal(_stall_report(stalled=False), bus_path=bus) is False
        assert bus.read_text() == "# bus\n"


# --------------------------------------------------------------------------- #
# Report shape.
# --------------------------------------------------------------------------- #
def test_build_report_marks_stall_on_either_signal():
    healthy_live = wd.LivenessVerdict(False, "fresh_run", 5.0, 1, "")
    breach = wd.BacklogVerdict(True, "slo_breach", 40.0, (_pr(9, 40),))
    rep = wd.build_report(
        liveness=healthy_live,
        backlog=breach,
        max_run_age_min=20.0,
        slo_min=20.0,
        drainer_workflow="x.yml",
        now=NOW,
    )
    # Healthy liveness but a backlog breach => overall stall.
    assert rep["stalled"] is True
    assert rep["backlog"]["offenders"][0]["number"] == 9


def test_build_report_healthy_when_both_ok():
    rep = wd.build_report(
        liveness=wd.LivenessVerdict(False, "fresh_run", 5.0, 1, ""),
        backlog=wd.BacklogVerdict(False, "within_slo", None, ()),
        max_run_age_min=20.0,
        slo_min=20.0,
        drainer_workflow="x.yml",
        now=NOW,
    )
    assert rep["stalled"] is False


# --------------------------------------------------------------------------- #
# Self-heal gating (stubs the gh-driven I/O via monkeypatched module fns).
# --------------------------------------------------------------------------- #
def _patch_io(monkeypatch_like, *, runs, prs, active=None, dispatch_ok=True):
    """Replace the watchdog's gh-touching fns with in-memory fakes.

    No real ``monkeypatch`` fixture (self-runner has none): we save+restore the
    module attrs manually in each test via ``_Restore``.
    """
    wd.fetch_runs = lambda **kw: runs
    wd.fetch_ready_prs = lambda **kw: prs
    wd.fetch_active_landing_pr_numbers = lambda **kw: (active or set())
    wd._dispatched = {"count": 0, "workflows": []}

    def _fake_dispatch(**kw):
        wd._dispatched["count"] += 1
        # Record WHICH workflow the kick targeted so a test can prove self-heal
        # re-dispatches the serial queue (re-arms the drainer's workflow_run),
        # NOT the drainer's own dry-run dispatch (the gap this fix closes).
        wd._dispatched["workflows"].append(kw.get("workflow"))
        return dispatch_ok

    wd.self_heal_dispatch = _fake_dispatch


class _Restore:
    """Save/restore the module-level fns the orchestration tests monkeypatch.

    Also FREEZES the clock to ``NOW`` (run_watchdog/main call ``wd._utcnow()``
    directly, but the test fixtures build RunInfo/ReadyPR ages relative to the
    fixed ``NOW`` constant -- without freezing, a test's "5 min old" run is judged
    against the real wall clock and flakes).
    """

    _ATTRS = (
        "fetch_runs",
        "fetch_ready_prs",
        "fetch_active_landing_pr_numbers",
        "self_heal_dispatch",
        "post_slack",
        "_utcnow",
    )

    def __enter__(self):
        self._saved = {a: getattr(wd, a) for a in self._ATTRS}
        # Never hit the network during orchestration tests.
        wd.post_slack = lambda *a, **k: False
        # Freeze the clock so fixture ages (relative to NOW) are judged correctly.
        wd._utcnow = lambda: NOW
        return self

    def __exit__(self, *exc):
        for a, v in self._saved.items():
            setattr(wd, a, v)


def test_self_heal_redispatches_on_liveness_stall():
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(90)], prs=[])
        args = wd.build_parser().parse_args(
            ["--repo-root", tmp, "--self-heal", "--no-alert"]
        )
        rep = wd.run_watchdog(args)
        assert rep["stalled"] and rep["liveness"]["reason"] == "stale_run"
        assert rep["self_heal_dispatched"] is True
        assert wd._dispatched["count"] == 1


def test_self_heal_kicks_serial_queue_not_drainer():
    # THE FIX: a self-heal kick must re-dispatch the SERIAL Landing Queue
    # (landing-queue.yml) -- its successful completion fires the drainer's
    # workflow_run PRIMARY trigger and re-arms real --apply landing. Kicking the
    # DRAINER instead (its own workflow_dispatch is a dry run that lands nothing
    # AND emits no workflow_run) could NOT restart event-driven landing when both
    # the cron and the serial queue were dead -- the self-heal gap this closes.
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        # Point --drainer-workflow at a DISTINCT non-default name so a regression
        # that kicks the drainer (args.drainer_workflow) instead of the serial
        # queue would be caught by the workflow-name assertion below.
        _patch_io(None, runs=[_run(90)], prs=[])
        args = wd.build_parser().parse_args(
            [
                "--repo-root",
                tmp,
                "--self-heal",
                "--no-alert",
                "--drainer-workflow",
                "landing-queue-batch-apply.yml",
            ]
        )
        rep = wd.run_watchdog(args)
        assert rep["self_heal_dispatched"] is True
        # Kicked exactly the serial queue, not the (distinct) drainer workflow.
        assert wd._dispatched["workflows"] == [wd.SERIAL_QUEUE_WORKFLOW]
        assert wd.SERIAL_QUEUE_WORKFLOW == "landing-queue.yml"
        assert wd._dispatched["workflows"][0] != args.drainer_workflow
        assert rep["self_heal_workflow"] == "landing-queue.yml"


def test_self_heal_workflow_override_is_honored():
    # The self-heal target is overridable without a code edit (mirrors
    # --drainer-workflow), e.g. if the serial queue's filename ever changes.
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(90)], prs=[])
        args = wd.build_parser().parse_args(
            [
                "--repo-root",
                tmp,
                "--self-heal",
                "--no-alert",
                "--self-heal-workflow",
                "landing-queue-renamed.yml",
            ]
        )
        rep = wd.run_watchdog(args)
        assert rep["self_heal_dispatched"] is True
        assert wd._dispatched["workflows"] == ["landing-queue-renamed.yml"]


def test_self_heal_dispatch_shells_serial_queue_scan():
    # The real dispatch helper must `gh workflow run landing-queue.yml --ref
    # master` with NO pr_number/batch_prs input (so it takes the SCAN path) and
    # leave dry_run at its default true (the kick itself pushes no master; the
    # scan only DISPATCHES the real landing runs). Capture the argv via a fake
    # _run_gh rather than shelling out.
    captured = {}

    def _fake_run_gh(argv, *, cwd):
        captured["argv"] = argv
        captured["cwd"] = cwd
        return ""

    saved = wd._run_gh
    wd._run_gh = _fake_run_gh
    try:
        ok = wd.self_heal_dispatch(cwd=Path("/x"))
    finally:
        wd._run_gh = saved
    assert ok is True
    assert captured["argv"] == ["workflow", "run", "landing-queue.yml", "--ref", "master"]
    # No -f pr_number / -f batch_prs flags => the no-input SCAN path. And no
    # `-f dry_run=...` override => dry_run stays at the workflow default (true),
    # so the kick never pushes master itself.
    assert "pr_number" not in " ".join(captured["argv"])
    assert "batch_prs" not in " ".join(captured["argv"])
    assert "dry_run" not in " ".join(captured["argv"])


def test_self_heal_dispatch_never_raises_on_gh_failure():
    # Best-effort contract: a gh failure returns False, never raises (a Slack/CI
    # hiccup in the kick must not crash the watchdog or change its stall verdict).
    def _boom(argv, *, cwd):
        raise wd.WatchdogError("gh blew up")

    saved = wd._run_gh
    wd._run_gh = _boom
    try:
        assert wd.self_heal_dispatch(cwd=Path("/x")) is False
    finally:
        wd._run_gh = saved


def test_self_heal_does_not_fire_on_pure_slo_breach():
    # Drainer is RUNNING (fresh) but a PR is stuck past SLO: re-dispatch won't fix
    # an excluded/blocked PR, so we must NOT self-heal (would mask the real issue).
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(4)], prs=[_pr(7, 45)])
        args = wd.build_parser().parse_args(
            ["--repo-root", tmp, "--self-heal", "--no-alert"]
        )
        rep = wd.run_watchdog(args)
        assert rep["stalled"] and rep["backlog"]["breached"]
        assert rep["liveness"]["stalled"] is False
        assert wd._dispatched["count"] == 0
        assert "self_heal_dispatched" not in rep


def test_run_watchdog_healthy_writes_no_marker():
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(5)], prs=[_pr(1, 5)])
        args = wd.build_parser().parse_args(["--repo-root", tmp, "--no-alert"])
        rep = wd.run_watchdog(args)
        assert rep["stalled"] is False
        assert not (Path(tmp) / ".local-state" / "batch-land" / "watchdog" / "STALL").exists()


# --------------------------------------------------------------------------- #
# main() exit contract.
# --------------------------------------------------------------------------- #
def test_main_exit_3_on_stall():
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(90)], prs=[])
        rc = wd.main(["--repo-root", tmp, "--no-alert"])
        assert rc == 3


def test_main_soft_exit_returns_zero_on_stall():
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(90)], prs=[])
        rc = wd.main(["--repo-root", tmp, "--no-alert", "--soft-exit"])
        assert rc == 0


def test_main_exit_0_when_healthy():
    with _Restore(), tempfile.TemporaryDirectory() as tmp:
        _patch_io(None, runs=[_run(4)], prs=[_pr(1, 3)])
        rc = wd.main(["--repo-root", tmp, "--no-alert"])
        assert rc == 0


# --------------------------------------------------------------------------- #
# FAILURE-MODE HARDENING — the wedge contract.
#
# These prove (1) a sensitive/migration PR is EXCLUDED from the batch (so it
# rides the serial queue fallback instead of wedging the batch), and (2) the
# drainer's --apply path returns NONZERO on a no-op apply so a failed run can't
# false-green and block the next cycle. Combined, a bad batch cannot wedge the
# pipeline: the offender is excluded + the rest continue, and a failed apply is
# loud, not silent.
# --------------------------------------------------------------------------- #
def _import_batch_land():
    spec = importlib.util.spec_from_file_location(
        "batch_land", SKILL_SCRIPTS / "batch_land.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["batch_land"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_wedge_migration_pr_is_detected_for_exclusion():
    bl = _import_batch_land()
    # A DB-migration file must be flagged (batch_land excludes + routes to human/
    # serial queue; it never lets a migration ride the auto-batch).
    files = ["backend/migrations/0131_add_col.py", "frontend/src/x.ts"]
    hits = bl.migration_paths(files)
    assert "backend/migrations/0131_add_col.py" in hits
    # A plain code file is NOT a migration -> stays eligible.
    assert bl.migration_paths(["frontend/src/x.ts"]) == []


def test_wedge_sql_migration_pr_is_detected():
    bl = _import_batch_land()
    assert bl.migration_paths(["db/migration/0007_backfill.sql"]) == [
        "db/migration/0007_backfill.sql"
    ]


def test_drainer_apply_engine_error_returns_nonzero():
    # The drainer's apply path must EXIT NONZERO ONLY when batch_land.py itself
    # ERRORED -- i.e. it exited NONZERO (a git/gh crash). That is the single genuine
    # apply failure; it reds the workflow so a real fault is not masked as green. A
    # red COMBINED TREE is NOT this case -- the engine now lands nothing and exits 0
    # on a red tree (see test_drainer_apply_red_tree_clean_exit_is_noop_exit_0).
    with tempfile.TemporaryDirectory() as tmp:
        tmpp = Path(tmp)
        # Fake batch_land that printed a report but then EXITED NONZERO (rc 2):
        # an engine fault. The drainer keys failure off the rc, not off `applied`.
        stub = tmpp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            "print(json.dumps({'included':[{'number':1,'title':'t','author':'a'}],"
            "'excluded':[],'green':False,'applied':False,'red_no_op':False,"
            "'base_sha':'b'*40,'integration_sha':None,'validations':[],'advisories':[]}))\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        original = drn.BATCH_LAND
        drn.BATCH_LAND = stub
        try:
            import os as _os

            _os.environ["LANDING_BATCH_DRAINER_APPLY_ENABLED"] = "1"
            rc = drn.main(
                [
                    "--apply",
                    "--repo-root",
                    str(tmpp),
                    "--out-dir",
                    str(tmpp / "out"),
                    "--session-id",
                    "11111111-1111-1111-1111-111111111111",
                    "--session-name",
                    "wedge-test",
                    "--session-source",
                    "unit-test",
                ]
            )
            # engine errored (rc 2) => apply_failed => drainer exit 2.
            assert rc == 2
        finally:
            drn.BATCH_LAND = original
            import os as _os

            _os.environ.pop("LANDING_BATCH_DRAINER_APPLY_ENABLED", None)


def test_drainer_apply_red_tree_clean_exit_is_noop_exit_0():
    # STORM-KILLER: a NON-empty batch whose combined tree had NO green subset ->
    # batch_land.py lands nothing and exits CLEANLY (rc 0, red_no_op=True). Even
    # though candidates existed and applied=False, the drainer must return 0 (a
    # healthy fall-back-to-serial no-op), NOT 2. Before the fix the engine exited 2
    # here and the drainer red-flagged EVERY fire on a red backlog (a failure storm
    # that false-tripped the watchdog).
    with tempfile.TemporaryDirectory() as tmp:
        tmpp = Path(tmp)
        stub = tmpp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            "print(json.dumps({'included':[],"
            "'excluded':[{'number':1,'title':'t','reason':'broke combined validation'}],"
            "'green':False,'applied':False,'red_no_op':True,'base_sha':'b'*40,"
            "'integration_sha':None,'validations':[],'advisories':[]}))\n"
            "sys.exit(0)\n",  # red tree is a CLEAN exit now
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        original = drn.BATCH_LAND
        drn.BATCH_LAND = stub
        try:
            import os as _os

            _os.environ["LANDING_BATCH_DRAINER_APPLY_ENABLED"] = "1"
            rc = drn.main(
                [
                    "--apply",
                    "--repo-root",
                    str(tmpp),
                    "--out-dir",
                    str(tmpp / "out"),
                    "--session-id",
                    "11111111-1111-1111-1111-111111111111",
                    "--session-name",
                    "wedge-test",
                    "--session-source",
                    "unit-test",
                ]
            )
            # red no-op (clean rc 0) => NOT apply_failed => drainer exit 0.
            assert rc == 0
        finally:
            drn.BATCH_LAND = original
            import os as _os

            _os.environ.pop("LANDING_BATCH_DRAINER_APPLY_ENABLED", None)


def test_drainer_apply_empty_batch_is_clean_noop_exit_0():
    # NO-OP FAST-EXIT (event-driven trigger, 2026-06-29): an EMPTY projected batch
    # on the apply path is a CLEAN no-op -- batch_land.py writes the manifest and
    # exits 0 without opening any PR. The drainer must NOT treat this as
    # apply_failed (which would exit 2 and RED the workflow on every quiet
    # `workflow_run` event + false-trip the watchdog). Exit 0, no false-failure.
    with tempfile.TemporaryDirectory() as tmp:
        tmpp = Path(tmp)
        # Fake batch_land that found NO candidates: empty included/excluded, no PR,
        # applied=false, exit 0 (its real empty-batch contract -- see
        # batch_land.py:1675 `if not included: write_manifest; return plan`).
        stub = tmpp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            "print(json.dumps({'included':[],'excluded':[],'green':False,"
            "'applied':False,'base_sha':'b'*40,'integration_sha':None,"
            "'validations':[],'advisories':[]}))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        original = drn.BATCH_LAND
        drn.BATCH_LAND = stub
        try:
            import os as _os

            _os.environ["LANDING_BATCH_DRAINER_APPLY_ENABLED"] = "1"
            rc = drn.main(
                [
                    "--apply",
                    "--repo-root",
                    str(tmpp),
                    "--out-dir",
                    str(tmpp / "out"),
                    "--session-id",
                    "11111111-1111-1111-1111-111111111111",
                    "--session-name",
                    "noop-test",
                    "--session-source",
                    "unit-test",
                ]
            )
            # Empty batch + clean exit => healthy no-op, exit 0 (NOT apply_failed).
            assert rc == 0
        finally:
            drn.BATCH_LAND = original
            import os as _os

            _os.environ.pop("LANDING_BATCH_DRAINER_APPLY_ENABLED", None)


def test_drainer_apply_empty_batch_with_engine_error_still_fails():
    # Guard the other side: an empty batch is a no-op ONLY when batch_land.py
    # exited cleanly. If the engine ITSELF errored (rc!=0) on an empty projection,
    # that is a real failure and must still exit nonzero -- the no-op fast-exit
    # must not swallow an engine crash.
    with tempfile.TemporaryDirectory() as tmp:
        tmpp = Path(tmp)
        stub = tmpp / "fake_batch_land.py"
        stub.write_text(
            "import json,sys\n"
            "print(json.dumps({'included':[],'excluded':[],'green':False,"
            "'applied':False,'base_sha':'b'*40,'integration_sha':None,"
            "'validations':[],'advisories':[]}))\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        original = drn.BATCH_LAND
        drn.BATCH_LAND = stub
        try:
            import os as _os

            _os.environ["LANDING_BATCH_DRAINER_APPLY_ENABLED"] = "1"
            rc = drn.main(
                [
                    "--apply",
                    "--repo-root",
                    str(tmpp),
                    "--out-dir",
                    str(tmpp / "out"),
                    "--session-id",
                    "11111111-1111-1111-1111-111111111111",
                    "--session-name",
                    "noop-err-test",
                    "--session-source",
                    "unit-test",
                ]
            )
            assert rc == 2
        finally:
            drn.BATCH_LAND = original
            import os as _os

            _os.environ.pop("LANDING_BATCH_DRAINER_APPLY_ENABLED", None)


def test_drainer_apply_requires_seatbelt_env():
    # Defense-in-depth: --apply without the env seatbelt refuses (can't land even
    # if a mis-wired schedule passes --apply).
    rc = drn.main(
        [
            "--apply",
            "--session-id",
            "11111111-1111-1111-1111-111111111111",
            "--session-name",
            "x",
            "--session-source",
            "y",
        ]
    )
    assert rc == 1  # DrainerError -> exit 1


# --------------------------------------------------------------------------- #
# Self-runner (no pytest).
# --------------------------------------------------------------------------- #
def _run_standalone() -> int:
    tests = sorted(
        (name, fn)
        for name, fn in globals().items()
        if name.startswith("test_") and callable(fn)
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
