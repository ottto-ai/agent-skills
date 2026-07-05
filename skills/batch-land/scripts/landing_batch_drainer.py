#!/usr/bin/env python3
"""landing-batch-drainer: a scheduled SHADOW wrapper around ``batch_land.py``.

WHAT
----
The trusted Landing Queue is serial (one PR per ~7-10 min CI validation + merge),
so a deep ``ready-to-land`` backlog makes the tail PR wait ``O(N)``. This drainer
is the proactive, fixed-cadence collector that collapses the *entire current*
backlog into ONE validated integration commit, converting the serial ``O(N)``
tail into a batch ``O(1)`` tail (design:
``docs/dev/2026-06-28-batch-native-landing-drainer.md``).

It is a THIN wrapper: it does NOT re-implement selection, exclusion, integration,
collapse, or combined-tree validation -- all of that lives in ``batch_land.py``
(#1630) and is already test-covered. The drainer adds exactly the three things the
scheduled-drain use case needs and ``batch_land.py`` does not:

  1. it is the thing a workflow runs on a schedule;
  2. it computes the PROJECTED wait-time SAVED (serial queue vs batch), so the
     shadow log accumulates real go/no-go evidence before any cutover;
  3. it writes an INSPECTABLE shadow report (markdown + json) under the gitignored
     ``.local-state/batch-land/shadow/`` tree (also uploaded as a workflow
     artifact + GitHub step summary).

SAFETY MODEL (this pass = SHADOW)
---------------------------------
* The DEFAULT mode is ``--shadow``: it runs ``batch_land.py --dry-run --json`` and
  reports. It LANDS NOTHING -- no ``--apply``, no push, no PR, no merge, no label
  mutation. ``batch_land.py``'s dry-run does all integration/validation in a
  scratch worktree under ``.local-state/`` and never mutates a PR.
* The drainer HAS an ``--apply`` path for the eventual operator-gated cutover, but it
  is GATED behind ``--apply`` (never the default) AND additionally behind the env
  flag ``LANDING_BATCH_DRAINER_APPLY_ENABLED=1`` as a second seatbelt, so a
  mis-wired schedule cannot land. The shadow workflow passes neither.
* The drainer NEVER edits ``landing-queue.yml``, NEVER touches an ``in_progress``
  queue run, and NEVER force-pushes master. On the apply path it only ever feeds
  ONE integration PR to the SAME serial queue (or, with the explicit
  ``batch_land.py`` fast-lane that this wrapper does not enable here, an ff-only
  master merge).

USAGE
-----
    # SHADOW (default): dry-run + projection + report. Lands nothing.
    landing_batch_drainer.py
    landing_batch_drainer.py --shadow --json

    # Tunable validation-time / merge-time / cadence assumptions for the math.
    landing_batch_drainer.py --validate-min 8 --merge-min 1.5 --cadence-min 8

    # CUTOVER (operator-gated; NOT used by the shadow workflow):
    LANDING_BATCH_DRAINER_APPLY_ENABLED=1 landing_batch_drainer.py --apply \
        --session-id <uuid> --session-name '<name>' --session-source '<source>'
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

# This wrapper lives next to ``batch_land.py`` in the batch-land skill.
HERE = Path(__file__).resolve().parent
BATCH_LAND = HERE / "batch_land.py"
# repo_root = .../.agents/skills/batch-land/scripts -> up 4 = repo root.
REPO_ROOT_GUESS = HERE.parents[3]

# Default cost assumptions for the serial-vs-batch projection. These are the
# observed-typical values from the design doc; all are overridable via CLI so the
# shadow log can be re-derived against measured numbers without code changes.
DEFAULT_VALIDATE_MIN = 8.0   # combined / per-PR CI validation (~7-10 min)
DEFAULT_MERGE_MIN = 1.5      # merge + push
DEFAULT_CADENCE_MIN = 8.0    # drainer schedule (*/8); worst-case wait for a tick

# Second seatbelt for the cutover. ``--apply`` ALSO requires this env to be "1".
APPLY_ENABLED_ENV = "LANDING_BATCH_DRAINER_APPLY_ENABLED"


class DrainerError(RuntimeError):
    """Fatal, surfaced error."""


# --------------------------------------------------------------------------- #
# Projection math (serial queue vs batch). Pure functions -> easy to unit-test.
# --------------------------------------------------------------------------- #
@dataclasses.dataclass(frozen=True)
class Projection:
    """Serial-vs-batch wait-time projection for a batch of ``n`` included PRs.

    All times in MINUTES. ``n`` is the number of PRs the batch would land in one
    integration commit (``len(included)``).
    """

    n: int
    validate_min: float
    merge_min: float
    cadence_min: float

    @property
    def per_land_min(self) -> float:
        return self.validate_min + self.merge_min

    @property
    def serial_tail_min(self) -> float:
        """Wait for the LAST PR under the serial queue: ``n * (V + M)``."""
        return self.n * self.per_land_min

    @property
    def serial_total_wait_min(self) -> float:
        """Sum of EVERY PR's wait under the serial queue.

        FIFO: the k-th PR waits ``k*(V+M)``; total = ``(V+M) * n*(n+1)/2``.
        """
        return self.per_land_min * (self.n * (self.n + 1) / 2.0)

    @property
    def batch_tail_min(self) -> float:
        """Wait for any PR under the batch path: ``W + V + M`` (constant in n)."""
        if self.n == 0:
            return 0.0
        return self.cadence_min + self.per_land_min

    @property
    def batch_total_wait_min(self) -> float:
        """All ``n`` PRs land in one batch, each waiting ``W + V + M``."""
        return self.n * self.batch_tail_min

    @property
    def tail_saved_min(self) -> float:
        """Improvement for the worst-case (tail) PR: serial tail - batch tail."""
        return self.serial_tail_min - self.batch_tail_min

    @property
    def total_saved_min(self) -> float:
        """Aggregate wait removed across all PRs (serial total - batch total)."""
        return self.serial_total_wait_min - self.batch_total_wait_min

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "assumptions_min": {
                "validate": self.validate_min,
                "merge": self.merge_min,
                "cadence": self.cadence_min,
            },
            "serial_tail_min": round(self.serial_tail_min, 2),
            "serial_total_wait_min": round(self.serial_total_wait_min, 2),
            "batch_tail_min": round(self.batch_tail_min, 2),
            "batch_total_wait_min": round(self.batch_total_wait_min, 2),
            "tail_saved_min": round(self.tail_saved_min, 2),
            "total_saved_min": round(self.total_saved_min, 2),
            "meets_20min_target": self.batch_tail_min <= 20.0,
        }


def project(
    n: int, *, validate_min: float, merge_min: float, cadence_min: float
) -> Projection:
    return Projection(
        n=max(n, 0),
        validate_min=validate_min,
        merge_min=merge_min,
        cadence_min=cadence_min,
    )


# --------------------------------------------------------------------------- #
# batch_land.py invocation (subprocess, JSON contract).
# --------------------------------------------------------------------------- #
def run_batch_land(
    *,
    repo_root: Path,
    apply: bool,
    extra_args: list[str],
    session_id: str = "",
    session_name: str = "",
    session_source: str = "",
) -> dict[str, Any]:
    """Run ``batch_land.py`` and return its parsed ``--json`` payload.

    SHADOW (``apply=False``) passes ``--dry-run --json``; ``batch_land.py``
    integrates + validates in a scratch worktree and mutates NOTHING. The apply
    path (cutover only) passes ``--apply`` + the agent-metadata session flags.

    ``batch_land.py`` exits 0 on a dry-run report, and on apply it exits 0 both
    when it LANDS and when it is a clean RED/EMPTY NO-OP (no green subset to batch
    right now -- the serial queue takes over; reported via the JSON ``red_no_op``/
    ``applied`` fields). A nonzero apply exit means a genuine engine error. We
    treat a parseable JSON payload as the report regardless of exit (``build_report``
    decides ``apply_failed`` from the captured rc), and only raise here when the
    JSON itself is unreadable (a crash that printed no report).
    """
    if not BATCH_LAND.is_file():  # pragma: no cover - packaging guard
        raise DrainerError(f"batch_land.py not found at {BATCH_LAND}")
    cmd = [sys.executable, str(BATCH_LAND), "--repo-root", str(repo_root), "--json"]
    if apply:
        cmd.append("--apply")
        cmd += ["--session-id", session_id]
        cmd += ["--session-name", session_name]
        cmd += ["--session-source", session_source]
    else:
        cmd.append("--dry-run")
    cmd += extra_args
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    payload_text = (proc.stdout or "").strip()
    if not payload_text:
        raise DrainerError(
            "batch_land.py produced no JSON output "
            f"(rc={proc.returncode}); stderr:\n{(proc.stderr or '').strip()}"
        )
    payload = extract_json_object(payload_text)
    if payload is None:
        raise DrainerError(
            f"batch_land.py returned no parseable JSON object (rc={proc.returncode})."
            f"\n--- stdout ---\n{payload_text[:2000]}"
            f"\n--- stderr ---\n{(proc.stderr or '').strip()[:1000]}"
        )
    if not isinstance(payload, dict):  # pragma: no cover - contract
        raise DrainerError("batch_land.py JSON payload was not an object")
    payload["_batch_land_rc"] = proc.returncode
    return payload


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the report JSON object from possibly-noisy ``batch_land.py`` stdout.

    ROBUSTNESS: ``batch_land.py`` prints its ``--json`` report as the last thing on
    stdout, but it shells out to git (worktree add / checkout -B / merge --abort)
    whose progress/``fatal:`` lines can leak onto stdout AHEAD of the JSON (e.g.
    "Preparing worktree (detached HEAD ...)"). A naive ``json.loads`` of the whole
    stdout then raises and the drainer dies (the 2026-06-28 scheduled-run failure).

    We never want a leaked git line to wedge an ingestion-critical lander, so parse
    DEFENSIVELY, in order:
      1. The whole stripped text (fast path -- clean stdout).
      2. The last line that parses as a JSON object (the engine prints the report
         via a single ``print``; ``json.dumps`` with no indent -> one line).
      3. A brace-balanced scan for the LAST top-level ``{...}`` object in the text
         (covers a pretty-printed / multi-line JSON report preceded by noise).
    Returns the parsed object, or None if no JSON object is recoverable.
    """
    text = text.strip()
    if not text:
        return None
    # 1. Fast path: the entire stdout is the JSON object.
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # 2. Last single line that is a JSON object (the common one-line report case).
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    # 3. Brace-balanced scan for the LAST top-level {...} (multi-line JSON + noise).
    return _last_balanced_object(text)


def _last_balanced_object(text: str) -> dict[str, Any] | None:
    """Return the last brace-balanced top-level JSON object in ``text``, or None.

    Scans for ``{ ... }`` spans whose braces balance (ignoring braces inside
    strings / escapes) and returns the last one that ``json.loads`` to a dict.
    """
    candidates: list[str] = []
    depth = 0
    start = -1
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    candidates.append(text[start : i + 1])
                    start = -1
    for span in reversed(candidates):
        try:
            obj = json.loads(span)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


# --------------------------------------------------------------------------- #
# Shadow report rendering.
# --------------------------------------------------------------------------- #
def _included(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [x for x in payload.get("included", []) if isinstance(x, dict)]


def _excluded(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [x for x in payload.get("excluded", []) if isinstance(x, dict)]


def build_report(
    payload: dict[str, Any],
    *,
    projection: Projection,
    run_label: str,
    mode: str,
    generated_at: str,
) -> dict[str, Any]:
    """Assemble the machine-readable shadow report dict."""
    included = _included(payload)
    excluded = _excluded(payload)
    rc = payload.get("_batch_land_rc")
    applied = bool(payload.get("applied"))
    red_no_op = bool(payload.get("red_no_op"))
    # APPLY (cutover) mode failure semantics. The drainer fires on EVERY serial-
    # queue completion (`workflow_run`), so MISLABELING a healthy no-op as a
    # failure is catastrophic: it produces a failure STORM that red-flags every
    # run AND false-trips the liveness watchdog (a red workflow conclusion reads as
    # a stall).
    #
    # batch_land.py --apply has exactly THREE outcomes; only the last is a failure:
    #   1. LANDED: applied=True, exit 0 -> success.
    #   2. RED / EMPTY NO-OP: there was no green subset to batch RIGHT NOW (the
    #      bisect dropped every candidate, the candidates interact badly, or the
    #      backlog was empty). batch_land.py lands NOTHING and exits 0
    #      (`red_no_op=True`, or `applied=False` with a clean rc 0). The serial
    #      Landing Queue drains those PRs instead. This is the HEALTHY, EXPECTED
    #      outcome on most fires -- NOT a failure.
    #   3. ENGINE ERROR: batch_land.py itself crashed (a git/gh failure, a raised
    #      BatchLandError) and exited NONZERO (rc not in {0, None}). THAT is the
    #      only genuine apply failure; it must propagate nonzero so the
    #      watchdog/monitoring sees a real fault rather than a false-green.
    #
    # So the gate is the ENGINE EXIT CODE alone: apply_failed iff batch_land.py
    # exited nonzero. A no-op (red tree OR empty backlog) exits 0 and is explicitly
    # NOT a failure -- this is the storm-killer. `red_no_op` is surfaced in the
    # report for triage/forward-compat; the rc check is the gate, so an older
    # batch_land.py that lacks the field still behaves correctly as long as it
    # exits 0 on a no-op (which it now does). Shadow mode never lands and is never
    # apply_failed. See docs/dev/2026-06-29-drainer-bisect-noop-on-red.md.
    clean_rc = rc in (0, None)
    apply_failed = (mode == "apply") and (not clean_rc)
    return {
        "schema": "landing-batch-drainer/shadow.v1",
        "run_label": run_label,
        "mode": mode,
        "generated_at": generated_at,
        "lands_anything": mode != "shadow",
        "applied": applied,
        "apply_failed": apply_failed,
        "red_no_op": red_no_op,
        "base_sha": payload.get("base_sha"),
        "integration_sha": payload.get("integration_sha"),
        "combined_tree_green": bool(payload.get("green")),
        "would_batch_count": len(included),
        "would_exclude_count": len(excluded),
        "would_batch": [
            {
                "number": x.get("number"),
                "title": x.get("title"),
                "author": x.get("author"),
            }
            for x in included
        ],
        "would_exclude": [
            {
                "number": x.get("number"),
                "title": x.get("title"),
                "reason": x.get("reason"),
                "detail": x.get("detail"),
                "needs_human": bool(x.get("needs_human")),
            }
            for x in excluded
        ],
        "validations": payload.get("validations", []),
        "advisories": payload.get("advisories", []),
        "projection": projection.to_dict(),
        "batch_land_rc": payload.get("_batch_land_rc"),
    }


def render_markdown(report: dict[str, Any]) -> str:
    proj = report["projection"]
    n = report["would_batch_count"]
    lines: list[str] = []
    lines.append(f"# landing-batch-drainer shadow report `{report['run_label']}`")
    lines.append("")
    lines.append(
        "SHADOW MODE -- this run LANDED NOTHING. It reports what the batch-native "
        "drainer *would* batch + land and the projected wait-time saved vs the "
        "serial Landing Queue."
        if report["mode"] == "shadow"
        else f"MODE: {report['mode']} (lands_anything={report['lands_anything']})."
    )
    lines.append("")
    lines.append(f"- Generated: {report['generated_at']}")
    lines.append(f"- Integration base (`origin/master`): `{report.get('base_sha')}`")
    if report.get("integration_sha"):
        lines.append(f"- Integration head (dry-run): `{report['integration_sha']}`")
    if report["would_batch_count"] == 0:
        validation_state = "N/A (empty batch -- nothing to validate)"
    else:
        validation_state = "GREEN" if report["combined_tree_green"] else "NOT GREEN"
    lines.append(f"- Combined-tree validation: {validation_state}")
    lines.append(f"- Would batch: **{n}** PR(s); would exclude: "
                 f"**{report['would_exclude_count']}**")
    lines.append("")

    lines.append("## Would batch into one integration PR")
    lines.append("")
    if report["would_batch"]:
        lines.append("| PR | Title | Author |")
        lines.append("| -- | ----- | ------ |")
        for x in report["would_batch"]:
            title = str(x.get("title") or "").replace("|", "\\|")
            lines.append(f"| #{x.get('number')} | {title} | @{x.get('author')} |")
    else:
        lines.append("_No eligible `ready-to-land` PRs to batch this cycle._")
    lines.append("")

    lines.append("## Would exclude (routed to serial / human / dropped)")
    lines.append("")
    if report["would_exclude"]:
        lines.append("| PR | Title | Reason | Detail | Human |")
        lines.append("| -- | ----- | ------ | ------ | ----- |")
        for x in report["would_exclude"]:
            title = str(x.get("title") or "").replace("|", "\\|")
            detail = str(x.get("detail") or "").replace("|", "\\|").replace("\n", " ")
            flag = "yes" if x.get("needs_human") else ""
            lines.append(
                f"| #{x.get('number')} | {title} | {x.get('reason')} | {detail} | {flag} |"
            )
    else:
        lines.append("_None._")
    lines.append("")

    lines.append("## Projected wait-time (serial queue vs batch)")
    lines.append("")
    a = proj["assumptions_min"]
    lines.append(
        f"Assumptions (min): validate={a['validate']}, merge={a['merge']}, "
        f"drainer cadence={a['cadence']}."
    )
    lines.append("")
    if n == 0:
        lines.append(
            "_Empty/zero-PR batch this cycle: no wait to save. The drainer ran "
            "correctly and would have formed the batch above had any PR been "
            "eligible._"
        )
    else:
        lines.append("| Metric | Serial queue | Batch drainer |")
        lines.append("| ------ | -----------: | ------------: |")
        lines.append(
            f"| Tail-PR wait (min) | {proj['serial_tail_min']} | {proj['batch_tail_min']} |"
        )
        lines.append(
            f"| Total wait across all {n} PR(s) (min) "
            f"| {proj['serial_total_wait_min']} | {proj['batch_total_wait_min']} |"
        )
        lines.append("")
        lines.append(
            f"- **Tail-PR wait saved: {proj['tail_saved_min']} min** "
            f"(serial {proj['serial_tail_min']} -> batch {proj['batch_tail_min']})."
        )
        lines.append(
            f"- Aggregate wait saved across the batch: {proj['total_saved_min']} min."
        )
        lines.append(
            f"- Meets the <20-min target: "
            f"**{'YES' if proj['meets_20min_target'] else 'NO'}** "
            f"(batch tail {proj['batch_tail_min']} min)."
        )
    lines.append("")

    if report.get("advisories"):
        lines.append("## Advisories (non-gating)")
        lines.append("")
        for note in report["advisories"]:
            lines.append("```")
            lines.append(str(note))
            lines.append("```")
        lines.append("")

    return "\n".join(lines) + "\n"


def render_console(report: dict[str, Any]) -> str:
    proj = report["projection"]
    n = report["would_batch_count"]
    lines = [
        f"landing-batch-drainer [{report['mode']}] {report['run_label']}",
        f"base origin/master: {report.get('base_sha')}",
        f"would batch: {n}  would exclude: {report['would_exclude_count']}  "
        f"combined-tree green: {report['combined_tree_green']}",
    ]
    for x in report["would_batch"]:
        lines.append(f"  + #{x.get('number')} {x.get('title')} (@{x.get('author')})")
    for x in report["would_exclude"]:
        flag = " [HUMAN]" if x.get("needs_human") else ""
        detail = f" -- {x.get('detail')}" if x.get("detail") else ""
        lines.append(f"  - #{x.get('number')} {x.get('title')}: "
                     f"{x.get('reason')}{detail}{flag}")
    if n == 0:
        lines.append("projection: empty batch this cycle (drainer ran; nothing to save)")
    else:
        lines.append(
            f"projection: tail wait {proj['serial_tail_min']}min (serial) -> "
            f"{proj['batch_tail_min']}min (batch); "
            f"tail saved {proj['tail_saved_min']}min; "
            f"meets <20min: {'YES' if proj['meets_20min_target'] else 'NO'}"
        )
    lines.append(f"shadow report: see --out-dir")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Output writing.
# --------------------------------------------------------------------------- #
def write_reports(
    report: dict[str, Any], *, out_dir: Path, run_label: str
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{run_label}.json"
    md_path = out_dir / f"{run_label}.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    # A stable "latest" pointer so an inspector / artifact upload always has a
    # fixed filename regardless of the timestamped run label.
    (out_dir / "latest.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "latest.md").write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


def append_step_summary(report: dict[str, Any]) -> None:
    """Append the markdown report to ``$GITHUB_STEP_SUMMARY`` when in Actions."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    try:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(render_markdown(report))
            handle.write("\n")
    except OSError:  # pragma: no cover - best effort
        pass


# --------------------------------------------------------------------------- #
# Orchestration.
# --------------------------------------------------------------------------- #
def run_label_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%d-%H%M%S")


def drain(args: argparse.Namespace) -> dict[str, Any]:
    repo_root = Path(args.repo_root).resolve()
    run_label = args.run_label or run_label_now()
    generated_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M UTC")

    apply = bool(args.apply)
    if apply:
        # Second seatbelt: even with --apply, refuse unless explicitly enabled by
        # env. The shadow workflow never sets this, so a mis-wired schedule that
        # somehow passed --apply still cannot land.
        if os.environ.get(APPLY_ENABLED_ENV) != "1":
            raise DrainerError(
                f"--apply requires {APPLY_ENABLED_ENV}=1 (cutover seatbelt). "
                "Shadow mode does not land; this is the operator-gated flip."
            )
        if not (args.session_id and args.session_name and args.session_source):
            raise DrainerError(
                "--apply opens an agent-authored integration PR; provide "
                "--session-id, --session-name, and --session-source"
            )

    extra: list[str] = []
    if args.max is not None:
        extra += ["--max", str(args.max)]
    if args.include:
        extra.append("--include")
    if args.prs:
        # Pass-through to batch_land.py: restrict the candidate set to these PRs
        # instead of the whole ready-to-land backlog. Useful for a canary dry-run
        # of a specific set. batch_land.py STILL enforces every gate (ready-label,
        # metadata, sensitive paths, conflicts) on these PRs.
        extra += ["--prs", args.prs]
    if args.skip_heavy and not apply:
        # Smoke dry-run only; batch_land.py forbids --skip-heavy with --apply.
        extra.append("--skip-heavy")

    payload = run_batch_land(
        repo_root=repo_root,
        apply=apply,
        extra_args=extra,
        session_id=args.session_id,
        session_name=args.session_name,
        session_source=args.session_source,
    )

    projection = project(
        len(_included(payload)),
        validate_min=args.validate_min,
        merge_min=args.merge_min,
        cadence_min=args.cadence_min,
    )
    mode = "apply" if apply else "shadow"
    report = build_report(
        payload,
        projection=projection,
        run_label=run_label,
        mode=mode,
        generated_at=generated_at,
    )

    out_dir = Path(args.out_dir) if args.out_dir else (
        repo_root / ".local-state" / "batch-land" / "shadow"
    )
    json_path, md_path = write_reports(report, out_dir=out_dir, run_label=run_label)
    report["_json_path"] = str(json_path)
    report["_md_path"] = str(md_path)
    append_step_summary(report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="landing_batch_drainer.py",
        description=(
            "Scheduled SHADOW drainer: run batch_land.py in dry-run, project the "
            "wait-time saved vs the serial Landing Queue, and write a shadow report. "
            "Lands nothing unless the operator-gated --apply path is explicitly enabled."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--shadow",
        action="store_true",
        default=True,
        help="DEFAULT. Dry-run batch_land.py + project + report. Lands nothing.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help=(
            "CUTOVER ONLY (operator-gated). Open the integration PR via batch_land.py "
            f"--apply. Additionally requires {APPLY_ENABLED_ENV}=1 and session flags."
        ),
    )
    parser.add_argument("--repo-root", default=str(REPO_ROOT_GUESS))
    parser.add_argument("--run-label", default=None)
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Where to write the shadow report (default "
        ".local-state/batch-land/shadow/).",
    )
    parser.add_argument("--max", type=int, default=None,
                        help="Cap the batch at N PRs (passed through to batch_land.py).")
    parser.add_argument(
        "--prs",
        default=None,
        help="Comma/space-separated PR numbers to consider instead of the whole "
        "ready-to-land backlog (passed through to batch_land.py; all gates still "
        "enforced). Useful for a canary dry-run of a specific set.",
    )
    parser.add_argument("--include", action="store_true",
                        help="Include out-of-trusted-scope PRs (passed through; "
                        "sensitive still excluded).")
    parser.add_argument(
        "--skip-heavy",
        action="store_true",
        help="Shadow smoke mode: skip heavy backend/frontend/docs lanes in the "
        "dry-run (CI-policy still runs). Ignored on --apply.",
    )
    parser.add_argument("--validate-min", type=float, default=DEFAULT_VALIDATE_MIN,
                        help="Assumed CI validation minutes (projection).")
    parser.add_argument("--merge-min", type=float, default=DEFAULT_MERGE_MIN,
                        help="Assumed merge+push minutes (projection).")
    parser.add_argument("--cadence-min", type=float, default=DEFAULT_CADENCE_MIN,
                        help="Drainer cadence minutes / worst-case tick wait (projection).")
    parser.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    parser.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    parser.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))
    parser.add_argument("--json", action="store_true",
                        help="Emit the full report JSON to stdout instead of the console summary.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = drain(args)
    except DrainerError as exc:
        print(f"landing-batch-drainer error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        # Drop internal underscore-prefixed keys from the public JSON.
        public = {k: v for k, v in report.items() if not k.startswith("_")}
        print(json.dumps(public, indent=2, sort_keys=True))
    else:
        print(render_console(report))
        print(f"  json: {report.get('_json_path')}")
        print(f"  md:   {report.get('_md_path')}")
    # In APPLY (cutover) mode, return nonzero when nothing actually landed so the
    # cutover workflow's monitoring/retry treats a no-op apply as the failure it
    # is, instead of a false-green. The report is already written for diagnostics.
    # Shadow mode is a report and always returns 0.
    if report.get("apply_failed"):
        print(
            "landing-batch-drainer: --apply did not land an integration PR "
            f"(applied={report.get('applied')}, batch_land_rc={report.get('batch_land_rc')})",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
