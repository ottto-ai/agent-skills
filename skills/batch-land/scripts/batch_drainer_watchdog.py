#!/usr/bin/env python3
"""batch-drainer-watchdog: health-monitor for the batch-native landing pipeline.

WHY
---
The batch-native landing drainer (``landing_batch_drainer.py``, run by
``.github/workflows/landing-queue-batch-shadow.yml`` and, post-cutover, its
``--apply`` sibling) is the proactive collector that keeps any ``ready-to-land``
PR landing inside the **<20-min SLO** (design:
``docs/dev/2026-06-28-batch-native-landing-drainer.md``). It runs on a GitHub
Actions ``schedule:`` cron.

GitHub's ``schedule:`` is **best-effort with no SLA**: its own docs warn that
scheduled runs *may be dropped* under high load, which peaks at the top of every
hour -- exactly where a ``*/8`` cron ticks (``0,8,16,24,...``). A silently-dropped
tick means the drainer stops, the backlog grows past the SLO, and nobody is told.
The ``*/8`` shadow cron was in fact observed to fire ZERO scheduled runs after it
merged (only manual dispatches), which is the precise failure this watchdog
exists to catch.

This watchdog is the **independent health layer**. On its own cadence it answers
two questions and ALERTS LOUDLY when either is bad:

  (A) **Liveness** -- has the drainer produced a run/report within
      ``--max-run-age-min`` (default 20)? If the newest drainer workflow run is
      older than that (or there are NONE), the scheduled pipeline has stalled.

  (B) **SLO / backlog** -- is any open ``ready-to-land`` PR older than
      ``--slo-min`` (default 20) and NOT already being landed? If so the pipeline
      is not meeting its promise even if a run fired recently.

When it detects a stall it:
  * posts to Slack ``#your-alerts-channel`` via the repo's incoming-webhook pattern
    (``LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL``; best-effort, swallowed on error);
  * writes a CONSPICUOUS signal file under ``.local-state/batch-land/watchdog/``
    and updates a stable ``latest.json`` / ``STALL`` marker the orchestrator reads;
  * optionally fires a SELF-HEAL kick (``--self-heal`` + ``gh workflow run``) that
    re-dispatches the SERIAL Landing Queue scan. Post the 2026-06-29
    trigger-reliability redesign the drainer's PRIMARY landing trigger is a
    ``workflow_run`` on the serial queue's successful completion, so kicking the
    serial-queue scan re-arms event-driven ``--apply`` landing even when BOTH the
    cron and the serial queue have gone quiet -- it genuinely RESTARTS a stalled
    pipeline. (Kicking the drainer directly would NOT: its own
    ``workflow_dispatch`` is a dry run that lands nothing and emits no
    ``workflow_run`` to re-arm the event path -- the self-heal gap this watchdog
    closes.) The kick itself lands nothing (the scan only DISPATCHES landing runs
    + its completion re-triggers the drainer); the stall stays RED + alerted until
    a recovered run clears it.

SAFETY
------
This watchdog **lands nothing** and **mutates no PR**. Its only side effects are:
a Slack post, local report files under the gitignored ``.local-state/`` tree, and
(only with ``--self-heal``) a ``workflow_dispatch`` of the serial Landing Queue's
SCAN path (no ``pr_number`` / ``batch_prs`` input, ``dry_run`` left at its default
true) -- it re-triggers the existing, seat-belted scan/queue + drainer chain; it
never pushes master or bypasses validation. It exits nonzero on a detected stall
so the watchdog workflow's own run goes RED (a second, GitHub-native signal) --
unless ``--soft-exit`` is passed.

USAGE
-----
    # Local read-only health check (no Slack, no dispatch):
    batch_drainer_watchdog.py --no-alert

    # CI health check w/ Slack + conspicuous signal, exit nonzero on stall:
    batch_drainer_watchdog.py

    # CI health check + self-heal (re-dispatch the serial Landing Queue scan on a
    # liveness stall -- re-arms the drainer's workflow_run landing trigger):
    batch_drainer_watchdog.py --self-heal

    # Tunables:
    batch_drainer_watchdog.py --max-run-age-min 20 --slo-min 20 \
        --drainer-workflow landing-queue-batch-shadow.yml
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
# repo_root = .../.agents/skills/batch-land/scripts -> up 4 = repo root.
REPO_ROOT_GUESS = HERE.parents[3]

# The ``ready-to-land`` trusted-queue label (kept in sync with batch_land.py /
# landing_queue.py). A PR carrying this label is a candidate the drainer/queue
# is responsible for landing inside the SLO.
READY_LABEL = "ready-to-land"

# Default thresholds. Both default to the 20-min SLO so the watchdog fires the
# instant the pipeline misses its promise; overridable so the cadence/SLO can be
# tuned without code changes.
DEFAULT_MAX_RUN_AGE_MIN = 20.0   # newest drainer run older than this => stalled
DEFAULT_SLO_MIN = 20.0           # a ready-to-land PR older than this => SLO breach

# The drainer workflow the watchdog watches for LIVENESS.
# Shadow today; the cutover swaps this to the --apply workflow file name via the
# workflow input / env, NOT a code edit here.
DEFAULT_DRAINER_WORKFLOW = "landing-queue-batch-shadow.yml"

# The SERIAL Landing Queue workflow the watchdog re-dispatches to SELF-HEAL.
#
# Why dispatch the serial queue, NOT the drainer (the self-heal gap fixed here):
# post the 2026-06-29 trigger-reliability redesign the drainer's PRIMARY landing
# trigger is a ``workflow_run`` on THIS serial Landing Queue's successful
# completion. The drainer's OWN ``workflow_dispatch`` path, by contrast, is a
# hard-coded DRY RUN that lands nothing AND -- being a dispatch, not a serial-queue
# completion -- generates no ``workflow_run`` either, so dispatching the DRAINER
# could not restart event-driven landing when BOTH the cron and the serial queue
# had gone quiet (a genuinely stalled pipeline could not recover). Dispatching the
# serial queue with NO ``pr_number`` / ``batch_prs`` input takes its SCAN path: it
# re-scans the open ``ready-to-land`` set and dispatches landing runs, and --
# critically -- its successful completion fires the drainer's ``workflow_run``
# PRIMARY trigger, re-arming the real ``--apply`` landing path. So the self-heal
# kick now actually RESTARTS the pipeline rather than only producing a diagnostic
# dry-run. This is the same scan-dispatch the landing runbook documents as the
# manual unstick (``gh workflow run landing-queue.yml``).
SERIAL_QUEUE_WORKFLOW = "landing-queue.yml"

# Slack incoming-webhook env var, following the repo's
# ``<DOMAIN>_SLACK_WEBHOOK_URL`` convention (cf. PROVIDER_IMPACT_SLACK_WEBHOOK_URL,
# PRICING_ALERT_SLACK_WEBHOOK_URL). Points at #your-alerts-channel. Unset => no Slack post
# (best-effort), so the watchdog is green before the secret is provisioned.
WEBHOOK_ENV = "LANDING_QUEUE_ALERT_SLACK_WEBHOOK_URL"
_WEBHOOK_TIMEOUT_SECONDS = 15

# GitHub Actions run conclusions that mean "this drainer run did NOT complete a
# healthy drain". A FAILED newest run is itself a stall signal even if recent.
_UNHEALTHY_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out", "startup_failure", "action_required"}
)
# Statuses for an in-flight run.
_ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})

# ONLY the genuinely-merging queue status counts as "this PR is being landed".
# A `queued`/`pending` Landing Queue run is serialized behind the queue's
# concurrency lock and can sit stale for a long time WITHOUT touching the PR --
# batch_land.py itself protects ONLY `in_progress` runs for exactly this reason
# (MERGING_QUEUE_STATUSES). Treating queued runs as "landing" would let a PR with
# a stale queued run dodge the SLO alert. So we mirror the engine: in_progress
# only.
_MERGING_QUEUE_STATUSES = frozenset({"in_progress"})

# The drainer LANDS on its `schedule` tick AND on `workflow_run` (the
# event-driven serial-queue-completion trigger); BOTH add `--apply`. Its
# `workflow_dispatch` path is a hard-coded `--shadow` dry run that drains nothing
# ("Dispatch never lands"). So liveness for the LANDING pipeline is judged on the
# newest SCHEDULED-or-workflow_run run, and dispatches are still EXCLUDED --
# otherwise a dry-run dispatch (incl. the watchdog's own self-heal kick) would
# reset the liveness clock and MASK a landing stall. Once `schedule` is demoted to
# the `*/15` backstop and `workflow_run` carries most real landings, INCLUDING
# `workflow_run` here is what keeps the watchdog from under-counting liveness and
# false-REDing. See docs/dev/2026-06-29-batch-trigger-reliability.md.
_LANDING_EVENTS = frozenset({"schedule", "workflow_run"})

# Conclusions a COMPLETED `workflow_run` run can carry when the drainer job's
# `if:` GATE SKIPPED it (the self-loop guard skips `batch-land/integration-*`
# completions; the success-only guard skips non-success upstream completions).
# A skipped/neutral run NEVER executed the `--apply` job, so it drained nothing
# and MUST NOT count as landing liveness -- otherwise a recent skipped
# workflow_run (e.g. the drainer's own integration-PR land) would be selected as
# the newest landing run and falsely report `fresh_run`, masking a real stall.
# (autoreview P1.) `schedule` runs never hit these conclusions -- their `if:`
# always passes -- so this only narrows the workflow_run arm.
_NON_EXECUTED_CONCLUSIONS = frozenset({"skipped", "neutral", "stale"})

# An ACTIVE drainer run counts as liveness only within a BOUNDED age. A run stuck
# queued behind runner capacity or hung `in_progress` past this is itself the
# silent-stop this watchdog exists to catch, so beyond it we raise a distinct
# stuck-active stall rather than reporting healthy forever. Generous headroom over
# the drainer's own 20-min timeout so a normal long run is never flagged.
_MAX_ACTIVE_RUN_AGE_MIN = 30.0


class WatchdogError(RuntimeError):
    """Fatal, surfaced error (e.g. gh unavailable)."""


# --------------------------------------------------------------------------- #
# Time helpers.
# --------------------------------------------------------------------------- #
def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def parse_iso8601(value: str) -> dt.datetime | None:
    """Parse a GitHub ISO-8601 timestamp (``...Z``) into an aware UTC datetime."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def age_minutes(then: dt.datetime, *, now: dt.datetime) -> float:
    """Whole-minutes age of ``then`` relative to ``now`` (>=0)."""
    delta = (now - then).total_seconds() / 60.0
    return max(delta, 0.0)


# --------------------------------------------------------------------------- #
# Pure assessment logic (no I/O) -> unit-testable.
# --------------------------------------------------------------------------- #
@dataclasses.dataclass(frozen=True)
class RunInfo:
    """The slice of a drainer workflow run the watchdog reasons over."""

    database_id: int
    status: str
    conclusion: str
    created_at: dt.datetime | None
    event: str = ""

    @property
    def is_active(self) -> bool:
        return (self.status or "").lower() in _ACTIVE_RUN_STATUSES

    @property
    def is_unhealthy_completion(self) -> bool:
        return (self.conclusion or "").lower() in _UNHEALTHY_CONCLUSIONS

    @property
    def is_landing_event(self) -> bool:
        """True if this run took the LANDING path (--apply via `schedule` or
        `workflow_run`), not a dry-run dispatch. Only landing runs satisfy the
        pipeline's liveness.

        A `workflow_run` run that the drainer job's `if:` SKIPPED (the
        self-loop / non-success guards) is recorded by GitHub with a
        skipped/neutral conclusion and ran NO `--apply` job, so it is NOT a
        landing run -- excluding those here stops a recent skipped run from
        masking a real stall (autoreview P1). An ACTIVE run has an empty
        conclusion and is still a landing run in flight (handled by the active
        branch of assess_liveness)."""
        if (self.event or "").lower() not in _LANDING_EVENTS:
            return False
        return (self.conclusion or "").lower() not in _NON_EXECUTED_CONCLUSIONS


@dataclasses.dataclass(frozen=True)
class ReadyPR:
    """An open ``ready-to-land`` PR with the time the ``ready-to-land`` label was
    applied.

    ``ready_since`` is the label-applied time from the PR timeline. When that
    lookup fails (gh/api error or a timeline with no ``labeled`` event for the
    label), ``ready_since`` is None and ``ready_since_known`` is False -- we do
    NOT substitute ``updatedAt``, which advances on any later PR activity and
    would make an old, breaching PR look young enough to DODGE the SLO alert (a
    watchdog false negative). An unknown ready-time is instead failed CLOSED by
    ``assess_backlog`` (surfaced as a suspected breach), never silently aged."""

    number: int
    title: str
    author: str
    ready_since: dt.datetime | None
    is_landing: bool = False  # already inside an active queue/batch run
    ready_since_known: bool = True  # False => label time unavailable (fail closed)


@dataclasses.dataclass(frozen=True)
class LivenessVerdict:
    stalled: bool
    reason: str
    newest_run_age_min: float | None
    newest_run_id: int | None
    detail: str = ""


@dataclasses.dataclass(frozen=True)
class BacklogVerdict:
    breached: bool
    reason: str
    worst_age_min: float | None
    offenders: tuple[ReadyPR, ...] = ()


def assess_liveness(
    runs: Iterable[RunInfo],
    *,
    max_run_age_min: float,
    now: dt.datetime,
    landing_only: bool = True,
    max_active_age_min: float = _MAX_ACTIVE_RUN_AGE_MIN,
) -> LivenessVerdict:
    """Decide whether the drainer has produced a healthy LANDING run recently.

    The drainer LANDS only on its ``schedule`` trigger; a ``workflow_dispatch`` is
    a hard-coded ``--shadow`` dry run that drains nothing. So with
    ``landing_only=True`` (default) we judge liveness on the newest SCHEDULED run
    and IGNORE dispatch dry-runs for the staleness clock -- otherwise a dry-run
    dispatch (including the watchdog's own self-heal kick) would reset the clock
    and MASK a real landing stall.

    Rules, in order:
      * An ACTIVE landing run within ``max_active_age_min`` => alive (mid-drain).
      * An ACTIVE landing run OLDER than that => STALLED (``stuck_active``: queued
        behind runner capacity / hung -- the silent stop we exist to catch).
      * No landing runs at all => STALLED (``no_runs``: the schedule never produced
        a landing run, or every tick was dropped).
      * Newest completed landing run older than ``max_run_age_min`` => STALLED
        (``stale_run``: a dropped/skipped schedule tick).
      * Newest completed landing run UNHEALTHY => STALLED (``unhealthy_run``).
      * Otherwise => alive (``fresh_run``).
    """
    runs = list(runs)
    considered = [r for r in runs if r.is_landing_event] if landing_only else runs

    if not considered:
        # Distinguish "the workflow has literally no runs" from "it only has
        # dispatch dry-runs but no scheduled landing run" -- both are a landing
        # stall, but the detail differs for triage.
        detail = (
            "The drainer workflow has produced NO runs. The schedule never "
            "activated or every tick was dropped."
            if not runs
            else (
                "The drainer has recent runs but NONE took the landing "
                "(scheduled --apply) path -- only dispatch dry-runs, which drain "
                "nothing. A scheduled tick was dropped/skipped."
            )
        )
        return LivenessVerdict(
            stalled=True, reason="no_runs", newest_run_age_min=None,
            newest_run_id=None, detail=detail,
        )

    # An in-flight landing run is alive only within a BOUNDED age.
    active = [r for r in considered if r.is_active]
    if active:
        # Newest active by created_at.
        run = max(active, key=lambda r: r.created_at or dt.datetime.min.replace(tzinfo=dt.UTC))
        age = age_minutes(run.created_at, now=now) if run.created_at is not None else None
        if age is not None and age > max_active_age_min:
            return LivenessVerdict(
                stalled=True, reason="stuck_active", newest_run_age_min=age,
                newest_run_id=run.database_id,
                detail=(
                    f"Drainer run {run.database_id} has been {run.status} for "
                    f"{age:.0f} min (> {max_active_age_min:.0f} min) -- stuck behind "
                    f"runner capacity or hung."
                ),
            )
        return LivenessVerdict(
            stalled=False, reason="active_run", newest_run_age_min=age,
            newest_run_id=run.database_id,
            detail=f"Drainer run {run.database_id} is {run.status} (in flight).",
        )

    # Newest completed landing run by created_at (no-timestamp sorts last).
    newest = max(considered, key=lambda r: r.created_at or dt.datetime.min.replace(tzinfo=dt.UTC))
    if newest.created_at is None:
        return LivenessVerdict(
            stalled=True, reason="no_timestamp", newest_run_age_min=None,
            newest_run_id=newest.database_id,
            detail="Newest drainer landing run has no parseable created_at timestamp.",
        )

    age = age_minutes(newest.created_at, now=now)
    if age > max_run_age_min:
        return LivenessVerdict(
            stalled=True, reason="stale_run", newest_run_age_min=age,
            newest_run_id=newest.database_id,
            detail=(
                f"Newest drainer landing run {newest.database_id} is {age:.0f} min "
                f"old (> {max_run_age_min:.0f} min threshold). A scheduled --apply "
                f"tick was likely dropped/skipped."
            ),
        )

    if newest.is_unhealthy_completion:
        return LivenessVerdict(
            stalled=True, reason="unhealthy_run", newest_run_age_min=age,
            newest_run_id=newest.database_id,
            detail=(
                f"Newest drainer landing run {newest.database_id} completed "
                f"'{newest.conclusion}' {age:.0f} min ago -- a failing drainer is "
                f"not a working drainer."
            ),
        )

    return LivenessVerdict(
        stalled=False, reason="fresh_run", newest_run_age_min=age,
        newest_run_id=newest.database_id,
        detail=f"Newest drainer landing run {newest.database_id} is {age:.0f} min old.",
    )


def assess_backlog(
    prs: Iterable[ReadyPR], *, slo_min: float, now: dt.datetime
) -> BacklogVerdict:
    """Decide whether any ready-to-land PR has waited past the SLO.

    A PR that is already inside an active queue/batch run (``is_landing``) is NOT
    an offender -- it is being handled. Otherwise:

      * Known ``ready_since`` older than ``slo_min`` => an offender (``slo_breach``).
      * UNKNOWN ``ready_since`` (label-time lookup failed) => FAIL CLOSED: also an
        offender (reason ``unknown_ready_time``). It sits on the ``ready-to-land``
        list yet we cannot prove it is within SLO, and the watchdog must never go
        silent on a ready PR it can't age -- silently skipping it is exactly the
        SLO false-negative this path exists to catch. An unknown-age offender
        sorts AFTER any known-age breach (its age is None) so a concrete breach
        still drives ``worst_age_min``.

    Offenders are sorted worst (oldest) first; unknown-age last.
    """
    offenders: list[tuple[float | None, ReadyPR]] = []
    has_known_breach = False
    has_unknown = False
    for pr in prs:
        if pr.is_landing:
            continue
        if not pr.ready_since_known or pr.ready_since is None:
            # Fail closed: a ready PR whose label time we cannot determine is
            # surfaced, not skipped.
            offenders.append((None, pr))
            has_unknown = True
            continue
        age = age_minutes(pr.ready_since, now=now)
        if age > slo_min:
            offenders.append((age, pr))
            has_known_breach = True
    if not offenders:
        return BacklogVerdict(
            breached=False,
            reason="within_slo",
            worst_age_min=None,
            offenders=(),
        )
    # Known breaches (numeric age) sort before unknown-age (None) offenders.
    offenders.sort(key=lambda t: (t[0] is not None, t[0] or 0.0), reverse=True)
    worst_age = offenders[0][0]  # None iff every offender is unknown-age
    reason = "slo_breach" if has_known_breach else "unknown_ready_time"
    if has_known_breach and has_unknown:
        reason = "slo_breach"  # a concrete breach dominates the verdict label
    return BacklogVerdict(
        breached=True,
        reason=reason,
        worst_age_min=worst_age,
        offenders=tuple(pr for _, pr in offenders),
    )


# --------------------------------------------------------------------------- #
# GitHub I/O (gh CLI). Isolated so the assessment logic stays pure/testable.
# --------------------------------------------------------------------------- #
def _run_gh(args: list[str], *, cwd: Path) -> str:
    proc = subprocess.run(
        ["gh", *args], text=True, capture_output=True, check=False, cwd=str(cwd)
    )
    if proc.returncode != 0:
        raise WatchdogError(
            f"gh {' '.join(args)} failed (rc={proc.returncode}): "
            f"{(proc.stderr or '').strip()[:500]}"
        )
    return proc.stdout or ""


def fetch_runs(
    *, cwd: Path, workflow: str, limit: int = 20
) -> list[RunInfo]:
    """Fetch recent runs of the drainer workflow via ``gh run list``."""
    out = _run_gh(
        [
            "run",
            "list",
            "--workflow",
            workflow,
            "--limit",
            str(limit),
            "--json",
            "databaseId,status,conclusion,createdAt,event",
        ],
        cwd=cwd,
    )
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError as exc:  # pragma: no cover - gh contract
        raise WatchdogError(f"gh run list returned unparseable JSON: {exc}") from exc
    runs: list[RunInfo] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        runs.append(
            RunInfo(
                database_id=int(row.get("databaseId") or 0),
                status=str(row.get("status") or ""),
                conclusion=str(row.get("conclusion") or ""),
                created_at=parse_iso8601(str(row.get("createdAt") or "")),
                event=str(row.get("event") or ""),
            )
        )
    return runs


def _ready_since_from_timeline(
    *, cwd: Path, number: int, label: str
) -> dt.datetime | None:
    """Best-effort: when did ``label`` get applied to this PR?

    Uses the PR timeline (``labeled`` events). Falls back to None if the timeline
    is unavailable -- ``fetch_ready_prs`` then uses ``updatedAt`` as a coarse
    proxy so a missing timeline never silences the SLO check entirely.
    """
    try:
        out = _run_gh(
            [
                "api",
                f"repos/{{owner}}/{{repo}}/issues/{number}/timeline",
                "--paginate",
                "-H",
                "Accept: application/vnd.github+json",
            ],
            cwd=cwd,
        )
    except WatchdogError:
        return None
    try:
        events = json.loads(out or "[]")
    except json.JSONDecodeError:
        return None
    latest: dt.datetime | None = None
    for ev in events if isinstance(events, list) else []:
        if not isinstance(ev, dict):
            continue
        if ev.get("event") != "labeled":
            continue
        lbl = ev.get("label") or {}
        if isinstance(lbl, dict) and lbl.get("name") == label:
            ts = parse_iso8601(str(ev.get("created_at") or ""))
            if ts is not None and (latest is None or ts > latest):
                latest = ts
    return latest


def fetch_ready_prs(
    *, cwd: Path, label: str = READY_LABEL, active_pr_numbers: set[int] | None = None
) -> list[ReadyPR]:
    """List open ``ready-to-land`` PRs with their ready-since time."""
    out = _run_gh(
        [
            "pr",
            "list",
            "--state",
            "open",
            "--label",
            label,
            "--limit",
            "100",
            "--json",
            "number,title,author,updatedAt",
        ],
        cwd=cwd,
    )
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError as exc:  # pragma: no cover - gh contract
        raise WatchdogError(f"gh pr list returned unparseable JSON: {exc}") from exc
    active = active_pr_numbers or set()
    prs: list[ReadyPR] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = int(row.get("number") or 0)
        author = row.get("author") or {}
        author_login = author.get("login") if isinstance(author, dict) else ""
        labeled_at = _ready_since_from_timeline(cwd=cwd, number=number, label=label)
        # Do NOT fall back to updatedAt: it advances on any post-label PR activity
        # (a new comment, a re-check), so substituting it would make an old,
        # breaching ready PR look young and DODGE the SLO alert -- the exact false
        # negative a watchdog must never produce. An unknown label time is failed
        # CLOSED downstream (assess_backlog surfaces it as a suspected breach).
        prs.append(
            ReadyPR(
                number=number,
                title=str(row.get("title") or ""),
                author=str(author_login or ""),
                ready_since=labeled_at,
                is_landing=number in active,
                ready_since_known=labeled_at is not None,
            )
        )
    return prs


def fetch_active_landing_pr_numbers(*, cwd: Path) -> set[int]:
    """PR numbers currently inside a genuinely-MERGING Landing Queue run.

    Reads ``gh run list`` for the serial queue and parses the ``[pr:...]``
    run-name payload (the same payload batch_land.py protects). A PR that is
    actually mid-land must NOT be alerted on as an SLO breach.

    CRITICAL (autoreview P1): we count ONLY ``in_progress`` runs
    (``_MERGING_QUEUE_STATUSES``), NOT the broad active set. A ``queued`` /
    ``pending`` queue run is serialized behind the queue concurrency lock and can
    sit STALE for a long time without touching its PR -- treating it as "landing"
    would let a PR with a stale queued run dodge the SLO alert (the exact false
    negative the batch engine avoids by protecting only ``in_progress``).
    Best-effort: returns an empty set if the queue runs can't be read.
    """
    try:
        out = _run_gh(
            [
                "run",
                "list",
                "--workflow",
                "landing-queue.yml",
                "--limit",
                "15",
                "--json",
                "status,name,displayTitle",
            ],
            cwd=cwd,
        )
    except WatchdogError:
        return set()
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError:
        return set()
    active: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "").lower() not in _MERGING_QUEUE_STATUSES:
            continue
        label = str(row.get("displayTitle") or row.get("name") or "")
        active |= _parse_pr_numbers(label)
    return active


def _parse_pr_numbers(run_name: str) -> set[int]:
    """Extract PR numbers from a queue run name like ``[pr:1646,1636,1632]``."""
    import re

    nums: set[int] = set()
    for m in re.finditer(r"pr:([0-9,\s]+)", run_name):
        for tok in re.split(r"[,\s]+", m.group(1)):
            if tok.isdigit():
                nums.add(int(tok))
    return nums


# --------------------------------------------------------------------------- #
# Alerting: Slack webhook + conspicuous local signal + self-heal dispatch.
# --------------------------------------------------------------------------- #
def post_slack(webhook_url: str, text: str, *, blocks: list[dict] | None = None) -> bool:
    """POST a message to a Slack incoming webhook. Best-effort.

    Returns True on a 2xx, False otherwise. NEVER raises -- a Slack hiccup must
    not change the watchdog's stall verdict or crash its run.
    """
    if not webhook_url:
        return False
    payload: dict[str, Any] = {"text": text}
    if blocks:
        payload["blocks"] = blocks
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_WEBHOOK_TIMEOUT_SECONDS) as resp:
            return 200 <= int(getattr(resp, "status", 0) or resp.getcode()) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _slack_blocks(report: dict[str, Any]) -> list[dict]:
    """Block Kit body for the stall alert (loud + actionable)."""
    lines: list[str] = []
    liveness = report["liveness"]
    backlog = report["backlog"]
    if liveness["stalled"]:
        lines.append(f":rotating_light: *Drainer LIVENESS stall* — {liveness['detail']}")
    if backlog["breached"]:
        worst = backlog.get("worst_age_min")
        worst_label = f"worst {worst:.0f} min" if worst is not None else "age unknown"
        lines.append(
            f":hourglass_flowing_sand: *SLO breach* — {len(backlog['offenders'])} "
            f"ready-to-land PR(s) past the {report['slo_min']:.0f}-min SLO "
            f"({worst_label})."
        )
        for off in backlog["offenders"][:8]:
            age = off.get("age_min")
            age_label = f"{age:.0f} min" if age is not None else "ready-since unknown"
            lines.append(f"   • #{off['number']} {off['title']} ({age_label})")
    if report.get("self_heal_dispatched"):
        lines.append(
            ":wrench: Self-heal: re-dispatched the serial Landing Queue scan — its "
            "completion fires the drainer's workflow_run trigger and re-arms real "
            "--apply landing. Watch for recovery; this kick lands nothing itself."
        )
    elif report.get("self_heal_attempted"):
        lines.append(":warning: Self-heal dispatch was attempted but FAILED — needs a human.")
    run_url = report.get("run_url")
    footer = f"watchdog run: {run_url}" if run_url else "batch-drainer-watchdog"
    return [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "Batch-native landing pipeline: STALL detected",
            },
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": footer}],
        },
    ]


def _slack_text(report: dict[str, Any]) -> str:
    parts = ["[batch-drainer-watchdog] STALL detected:"]
    if report["liveness"]["stalled"]:
        parts.append(f"liveness={report['liveness']['reason']}")
    if report["backlog"]["breached"]:
        worst = report["backlog"].get("worst_age_min")
        worst_label = f"worst {worst:.0f}min" if worst is not None else "age unknown"
        parts.append(
            f"{report['backlog']['reason']}={len(report['backlog']['offenders'])} "
            f"PR(s) {worst_label}"
        )
    return " ".join(parts)


def self_heal_dispatch(*, cwd: Path, workflow: str = SERIAL_QUEUE_WORKFLOW) -> bool:
    """Self-heal a stalled landing pipeline by re-dispatching the SERIAL Landing
    Queue scan via ``gh workflow run``. Best-effort.

    Why this RESTARTS landing (the gap this function fixes): post the 2026-06-29
    trigger-reliability redesign the drainer's PRIMARY landing trigger is a
    ``workflow_run`` on the serial Landing Queue's successful completion. Kicking
    the DRAINER directly would not help -- its ``workflow_dispatch`` is a dry run
    that lands nothing and emits no ``workflow_run`` to re-arm the event path. So
    we kick the SERIAL queue instead: dispatched with NO ``pr_number`` /
    ``batch_prs`` input it runs the SCAN job (re-scanning the open ``ready-to-land``
    set and dispatching landing runs), and its successful completion fires the
    drainer's ``workflow_run`` PRIMARY trigger -- re-establishing the event-driven
    ``--apply`` landing clock even when BOTH the cron and the serial queue had gone
    quiet. ``dry_run`` is left at its default (true) so this kick itself pushes no
    master; the scan only DISPATCHES the real landing runs, exactly the manual
    unstick the landing runbook documents (``gh workflow run landing-queue.yml``).

    Returns True if the dispatch was accepted. NEVER raises.
    """
    try:
        _run_gh(["workflow", "run", workflow, "--ref", "master"], cwd=cwd)
        return True
    except WatchdogError:
        return False


def write_signal(report: dict[str, Any], *, out_dir: Path) -> tuple[Path, Path | None]:
    """Write the watchdog report + a conspicuous STALL marker the orchestrator reads.

    Always writes ``latest.json``. On a stall, also writes a timestamped report
    and a top-level ``STALL`` marker file (presence == conspicuous, fast to grep).
    On a healthy run, REMOVES any stale ``STALL`` marker so it self-clears.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    latest = out_dir / "latest.json"
    latest.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    marker = out_dir / "STALL"
    if report["stalled"]:
        label = report["run_label"]
        (out_dir / f"{label}.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        marker.write_text(
            f"STALL detected at {report['generated_at']}\n"
            f"liveness: {report['liveness']['reason']} — {report['liveness']['detail']}\n"
            f"backlog: {report['backlog']['reason']}\n",
            encoding="utf-8",
        )
        return latest, marker
    # Healthy: clear any stale marker so a recovered pipeline reads clean.
    if marker.exists():
        try:
            marker.unlink()
        except OSError:  # pragma: no cover - best effort
            pass
    return latest, None


def append_bus_signal(report: dict[str, Any], *, bus_path: Path) -> bool:
    """Append a conspicuous stall block to the Claude orchestrator bus ledger.

    Only on a stall. Best-effort: a missing/unwritable bus never crashes the run.
    The orchestrator (and operator) read this file, so a stall surfaces in the roster
    even if Slack is unreachable.
    """
    if not report["stalled"]:
        return False
    try:
        liveness = report["liveness"]
        backlog = report["backlog"]
        block = [
            "",
            "---",
            f"**[{report['generated_at']}] :rotating_light: BATCH-LANDER STALL "
            f"(batch-drainer-watchdog, auto-detected)**",
        ]
        if liveness["stalled"]:
            block.append(f"- LIVENESS: {liveness['reason']} — {liveness['detail']}")
        if backlog["breached"]:
            worst = backlog.get("worst_age_min")
            worst_label = f"worst {worst:.0f}min" if worst is not None else "age unknown"
            label = "SLO BREACH" if backlog["reason"] == "slo_breach" else "READY-AGE UNKNOWN"
            block.append(
                f"- {label}: {len(backlog['offenders'])} ready-to-land PR(s) past "
                f"{report['slo_min']:.0f}min SLO ({worst_label}): "
                + ", ".join(f"#{o['number']}" for o in backlog["offenders"][:10])
            )
        if report.get("self_heal_dispatched"):
            block.append(
                "- SELF-HEAL: re-dispatched the serial Landing Queue scan; its "
                "completion fires the drainer's workflow_run trigger and re-arms "
                "real --apply landing (the kick itself lands nothing)."
            )
        elif report.get("self_heal_attempted"):
            block.append("- SELF-HEAL: dispatch FAILED — needs a human.")
        block.append(
            "- The system detected this, not a human. Check the drainer schedule / "
            "CodeBuild runner backlog."
        )
        with open(bus_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(block) + "\n")
        return True
    except OSError:  # pragma: no cover - best effort
        return False


# --------------------------------------------------------------------------- #
# Orchestration.
# --------------------------------------------------------------------------- #
def _now_label() -> str:
    return _utcnow().strftime("%Y%m%d-%H%M%S")


def _run_url() -> str | None:
    run_id = os.environ.get("GITHUB_RUN_ID")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not (run_id and repo):
        return None
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return f"{server}/{repo}/actions/runs/{run_id}"


def build_report(
    *,
    liveness: LivenessVerdict,
    backlog: BacklogVerdict,
    max_run_age_min: float,
    slo_min: float,
    drainer_workflow: str,
    now: dt.datetime,
) -> dict[str, Any]:
    stalled = liveness.stalled or backlog.breached
    offenders = [
        {
            "number": pr.number,
            "title": pr.title,
            "author": pr.author,
            "age_min": round(age_minutes(pr.ready_since, now=now), 1)
            if pr.ready_since
            else None,
        }
        for pr in backlog.offenders
    ]
    return {
        "schema": "batch-drainer-watchdog/health.v1",
        "run_label": _now_label(),
        "generated_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        "stalled": stalled,
        "max_run_age_min": max_run_age_min,
        "slo_min": slo_min,
        "drainer_workflow": drainer_workflow,
        "run_url": _run_url(),
        "liveness": {
            "stalled": liveness.stalled,
            "reason": liveness.reason,
            "detail": liveness.detail,
            "newest_run_id": liveness.newest_run_id,
            "newest_run_age_min": round(liveness.newest_run_age_min, 1)
            if liveness.newest_run_age_min is not None
            else None,
        },
        "backlog": {
            "breached": backlog.breached,
            "reason": backlog.reason,
            "worst_age_min": round(backlog.worst_age_min, 1)
            if backlog.worst_age_min is not None
            else None,
            "offenders": offenders,
        },
    }


def render_console(report: dict[str, Any]) -> str:
    lines = [
        f"batch-drainer-watchdog {report['run_label']} "
        f"[{'STALL' if report['stalled'] else 'OK'}]",
        f"  liveness: {report['liveness']['reason']} — {report['liveness']['detail']}",
        f"  backlog:  {report['backlog']['reason']}"
        + (
            (
                (
                    f" (worst {report['backlog']['worst_age_min']:.0f} min, "
                    if report["backlog"]["worst_age_min"] is not None
                    else " (age unknown, "
                )
                + f"{len(report['backlog']['offenders'])} offender(s))"
            )
            if report["backlog"]["breached"]
            else " (within SLO)"
        ),
    ]
    for off in report["backlog"]["offenders"]:
        age = off.get("age_min")
        age_label = f"{age} min" if age is not None else "ready-since unknown"
        lines.append(f"    - #{off['number']} {off['title']} ({age_label})")
    if report.get("self_heal_dispatched"):
        lines.append(
            "  self-heal: re-dispatched serial Landing Queue scan "
            "(re-arms drainer workflow_run; kick lands nothing itself)"
        )
    elif report.get("self_heal_attempted"):
        lines.append("  self-heal: dispatch FAILED")
    return "\n".join(lines)


def run_watchdog(args: argparse.Namespace) -> dict[str, Any]:
    cwd = Path(args.repo_root).resolve()
    now = _utcnow()

    runs = fetch_runs(cwd=cwd, workflow=args.drainer_workflow)
    liveness = assess_liveness(runs, max_run_age_min=args.max_run_age_min, now=now)

    active = fetch_active_landing_pr_numbers(cwd=cwd)
    prs = fetch_ready_prs(cwd=cwd, active_pr_numbers=active)
    backlog = assess_backlog(prs, slo_min=args.slo_min, now=now)

    report = build_report(
        liveness=liveness,
        backlog=backlog,
        max_run_age_min=args.max_run_age_min,
        slo_min=args.slo_min,
        drainer_workflow=args.drainer_workflow,
        now=now,
    )

    # Self-heal kick: on a LIVENESS stall (the drainer stopped producing landing
    # runs), re-dispatch the SERIAL Landing Queue scan (see self_heal_dispatch).
    # Its successful completion fires the drainer's ``workflow_run`` PRIMARY
    # trigger, re-arming real ``--apply`` landing -- so this RESTARTS the pipeline,
    # not just a diagnostic dry-run. We do NOT kick on a pure SLO breach -- that
    # means the drainer IS running but a PR is excluded/blocked, which a re-scan
    # won't fix and could mask.
    if args.self_heal and liveness.stalled and liveness.reason in {
        "no_runs",
        "stale_run",
        "unhealthy_run",
        "no_timestamp",
        "stuck_active",
    }:
        report["self_heal_attempted"] = True
        report["self_heal_workflow"] = args.self_heal_workflow
        report["self_heal_dispatched"] = self_heal_dispatch(
            cwd=cwd, workflow=args.self_heal_workflow
        )

    # Side effects (all best-effort, none change the verdict).
    out_dir = (
        Path(args.out_dir)
        if args.out_dir
        else (cwd / ".local-state" / "batch-land" / "watchdog")
    )
    write_signal(report, out_dir=out_dir)

    if report["stalled"] and not args.no_alert:
        webhook = os.environ.get(WEBHOOK_ENV, "")
        report["slack_posted"] = post_slack(
            webhook, _slack_text(report), blocks=_slack_blocks(report)
        )
        bus_path = Path(args.bus_path) if args.bus_path else (
            cwd / ".local-state" / "claude-bus.md"
        )
        report["bus_signalled"] = append_bus_signal(report, bus_path=bus_path)

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch_drainer_watchdog.py",
        description=(
            "Health-monitor for the batch-native landing pipeline. Detects a "
            "drainer LIVENESS stall (no recent run/report) or an SLO backlog "
            "breach (a ready-to-land PR past the SLO) and alerts loudly: Slack "
            "#your-alerts-channel, a conspicuous .local-state signal, the orchestrator "
            "bus, and optional self-heal re-dispatch."
        ),
    )
    parser.add_argument("--repo-root", default=str(REPO_ROOT_GUESS))
    parser.add_argument(
        "--drainer-workflow",
        default=os.environ.get("DRAINER_WORKFLOW", DEFAULT_DRAINER_WORKFLOW),
        help="Workflow file the drainer runs as (shadow today; --apply post-cutover).",
    )
    parser.add_argument(
        "--max-run-age-min",
        type=float,
        default=DEFAULT_MAX_RUN_AGE_MIN,
        help="Stall if the newest drainer run is older than this (min).",
    )
    parser.add_argument(
        "--slo-min",
        type=float,
        default=DEFAULT_SLO_MIN,
        help="SLO breach if a ready-to-land PR has waited longer than this (min).",
    )
    parser.add_argument(
        "--self-heal",
        action="store_true",
        help="On a liveness stall, re-dispatch the serial Landing Queue scan "
        "(gh workflow run) -- its completion fires the drainer's workflow_run "
        "PRIMARY trigger and re-arms real --apply landing.",
    )
    parser.add_argument(
        "--self-heal-workflow",
        default=os.environ.get("SELF_HEAL_WORKFLOW", SERIAL_QUEUE_WORKFLOW),
        help="Workflow the self-heal kick re-dispatches. Defaults to the serial "
        "Landing Queue (landing-queue.yml) whose completion re-arms the drainer's "
        "event-driven landing; overridable without a code edit.",
    )
    parser.add_argument(
        "--no-alert",
        action="store_true",
        help="Compute the verdict + write the local signal but do NOT post to "
        "Slack or the bus (local/read-only diagnosis).",
    )
    parser.add_argument(
        "--soft-exit",
        action="store_true",
        help="Always exit 0 even on a detected stall (the local signal + alerts "
        "still fire). Default: exit 3 on a stall so the watchdog run goes RED.",
    )
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--bus-path", default=None)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full report JSON to stdout instead of the console summary.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_watchdog(args)
    except WatchdogError as exc:
        print(f"batch-drainer-watchdog error: {exc}", file=sys.stderr)
        # A watchdog that itself cannot run is a stall of last resort: exit nonzero
        # so the watchdog workflow run goes RED and is itself noticed.
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_console(report))
    if report["stalled"]:
        if not args.soft_exit:
            print(
                "batch-drainer-watchdog: STALL detected (exit 3). See the Slack "
                "alert / .local-state/batch-land/watchdog/STALL.",
                file=sys.stderr,
            )
            return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
