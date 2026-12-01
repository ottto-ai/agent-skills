#!/usr/bin/env python3
"""batch-land: collapse a deep queue-safe PR backlog into ONE validated
integration PR that drains N PRs through a single trusted-queue slot.

WHY
---
The repo's trusted Landing Queue is serialized: it lands one PR at a time, and a
deep backlog (16+ ready PRs) can take hours, especially after a single
queue run hangs and wedges everything behind it. ``batch-land`` is the durable
drain. It does NOT modify, bypass, or race the queue (that is Codex's lane). It
builds one integration branch off the current ``origin/master``, merges each
eligible PR head into it, validates the COMBINED tree with the SAME validators
the queue would run on that tree, writes a manifest, and -- only with
``--apply`` -- opens a single integration PR that rides the EXISTING trusted
queue (or, only when explicitly asked, the documented operator-approved fast lane).

SAFETY MODEL (non-negotiable)
-----------------------------
* ``--dry-run`` is the DEFAULT. Dry-run integrates + validates + writes a
  manifest entirely in a scratch worktree. It NEVER pushes, opens a PR, applies
  a label, or mutates any PR.
* NEVER force-push. NEVER reset or rebase ``master``. The integration branch is
  built fresh off the current remote tip and only ever fast-forward-merged on
  the explicit ``--fast-lane`` path (no force).
* Exclude-don't-block: a PR that conflicts, fails its checks, is out of scope,
  touches an operator-gated infra/workflow path, or breaks the combined tree is
  EXCLUDED with a logged reason. One bad apple never sinks the batch. There are no silent caps:
  ``--max`` truncation, queue head/next protection, and every exclusion are all
  logged with a reason and surfaced in the manifest.
* Idempotent / resumable: PRs already merged into ``master`` are skipped with a
  reason. Re-running after a partial batch re-selects only what is still open
  and unlanded.
* Worktree rule: all integration work happens in a dedicated scratch git
  worktree under the repo's ignored ``.local-state/`` tree, never the main
  checkout and never ``master``.

ALGORITHM
---------
1. SELECT eligible PRs (default: all open PRs with the required label; or ``--prs``).
   EXCLUDE, logging each reason:
     (a) the PR(s) a Landing Queue run is MERGING RIGHT NOW (the single
         ``in_progress`` run; ``MERGING_QUEUE_STATUSES``) plus a FIFO head+next
         race buffer. This is intentionally NARROWER than the queue's broad
         active set: a PR sitting in a ``pending``/``queued`` run is serialized
         behind the lock and stays batchable -- that is the stuck backlog this
         tool drains. See ``MERGING_QUEUE_STATUSES`` for the full rationale;
     (b) non-green required blocker checks (per ``landing_policy``);
     (c) paths outside trusted-queue-eligible prefixes unless ``--include``;
     (d) sensitive paths (infra/terraform, OIDC, production workflows) ->
         exclude + flag for a human;
     (e) labels ``needs-review`` / ``hold`` / ``do-not-merge``.
2. INTEGRATION branch off the current ``origin/master`` (fetch first).
3. MERGE each candidate in FIFO order. First FETCH the candidate's
   ``pull/<n>/head`` and verify the head SHA is present (a PR head from a branch
   this checkout never fetched is not guaranteed local; a missing object would
   fail the merge with no conflicts and be mis-labeled ``conflict``). Then
   ``git merge --no-ff <head sha>`` into one merge commit
   ``batch-land: PR #X -- <title>`` (authorship preserved). On CONFLICT: attempt
   a safe auto-resolve ONLY for generated/union-attributed files
   (``.gitattributes`` ``merge=union``/``keep-generated`` paths); otherwise
   ``git merge --abort`` and EXCLUDE that PR (reason ``conflict``), then continue.
   A head that cannot be fetched is excluded as ``head unavailable`` (distinct
   from ``conflict``), never silently dropped.
4. After stacking, COLLAPSE the per-PR merges into ONE merge commit whose first
   parent is base (remaining parents = the PR heads) so ``HEAD^1 == base`` and
   ``HEAD^``-based validators see the FULL combined diff. Then VALIDATE the
   COMBINED tree with the queue's own lane selection
   (``landing_queue.blocker_lane_labels`` -> ``candidate_blocker_commands``):
   backend blocker, frontend blocker, docs/KB, CI policy -- exactly the commands
   the queue runs on that tree (lane-ownership is a non-gating advisory). On
   FAILURE -> greedy FORWARD CONSTRUCTION: rebuild from empty, add candidates in
   FIFO order, keep each only if the set stays green; drop+log breakers (reason
   ``broke combined validation``). Drops only true breakers (any number), keeps
   every innocent, O(n) builds. NEVER open a PR on a red combined tree.
5. MANIFEST: write ``.local-state/batch-land/<runlabel>.md`` (included PRs table
   #/title/author + excluded + reasons + validation results) and use it as the
   integration PR body.
6. OPEN one integration PR ``batch-land: N PRs (#A #B ...)`` with the manifest +
   agent-metadata bullets, apply ``ready-to-land`` so it rides the trusted queue.
   ``--fast-lane`` (ff-only, no force) is taken ONLY when explicitly passed.
   With ``--candidate-ref``/``--candidate-sha``, validate an owner-built
   candidate tree instead of mechanically merging PR heads; the script still
   verifies the advertised candidate SHA and source PR heads, then rewrites only
   the commit shape so the queue validates the full candidate diff.
7. RECONCILE after merge: close each included PR with
   ``landed via batch-land #<n> (<sha>)``.

Steps 2-5 always run (dry-run included, locally). Steps 6-7 require ``--apply``.

This module reuses, rather than re-implements, the repo's landing policy and
queue validator selection:
  * ``landing_policy``: sensitive-path, trusted-queue-scope, and expected
    blocker-check predicates (shared with the queue);
  * ``landing_state``: the ``PullRequest`` shape and check helpers;
  * ``landing_queue``: ``blocker_lane_labels`` / ``candidate_blocker_commands``
    and the ``DEFAULT_*_BLOCKER_COMMAND`` constants, so the combined-tree
    validation is byte-identical to what the queue would run on the same tree.
Reusing these means batch-land can never select a tree the queue would reject
for scope/sensitivity, and never validate it more loosely than the queue.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

# The landing tooling lives in ``.github/scripts`` and imports its siblings by
# bare module name (``import landing_policy``). Put that directory on the path so
# we reuse the exact same policy + validator-selection code the queue uses.
def vendored_policy_dir(controller: Path) -> Path | None:
    suffix = (".agents", "skills", "batch-land", "scripts", "batch_land.py")
    if controller.parts[-len(suffix):] != suffix:
        return None
    root = controller.parents[4]
    scripts = root / ".github" / "scripts"
    if (root / ".git").exists() and (scripts / "landing_policy.py").is_file():
        return scripts
    return None


_policy_dir = vendored_policy_dir(Path(__file__).resolve())
if _policy_dir is not None:
    sys.path.insert(0, str(_policy_dir))

import landing_policy  # noqa: E402
import landing_queue  # noqa: E402
import landing_state  # noqa: E402
import pr_landing_doctor  # noqa: E402

READY_LABEL = "ready-to-land"
# Owner-mode integration PRs carry this instead of the source intake label
# (accept-side lives in landing_queue.resolve_required_label / pr_landing).
OWNER_INTEGRATION_LABEL = "landing-integration"
HUMAN_HOLD_LABELS = frozenset({"needs-review", "hold", "do-not-merge"})
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CONFLICT_MARKER_RE = re.compile(r"^(<<<<<<<|=======|>>>>>>>)", re.MULTILINE)
INTEGRATION_BRANCH_PREFIXES = (
    "batch-land/integration-",
    "landing-agent/integration-",
)
OWNER_DOC_CONFLICT_SUFFIXES = frozenset({".md", ".html", ".htm"})
GENERATED_DOCS_REPAIR_COMMAND = (
    'cd "${LANDING_CANDIDATE_REPO_ROOT}/backend" && '
    'uv run python "${LANDING_CONTROL_REPO_ROOT}/backend/scripts/repo_kb.py" '
    'source-card create --all && '
    'uv run python "${LANDING_CONTROL_REPO_ROOT}/backend/scripts/repo_kb.py" source-index --write'
)

# batch-land's queue-run protection is INTENTIONALLY NARROWER than the queue's
# own ``landing_state.ACTIVE_QUEUE_STATUSES`` ({queued, in_progress, pending,
# requested, waiting}).
#
# The Landing Queue serializes on a concurrency lock
# (``concurrency: group: landing-queue-master, cancel-in-progress: false``):
# at most ONE run is ``in_progress`` (actually fetching master, merging the PR,
# pushing); every other run is ``pending``/``queued``/``waiting`` -- serialized
# BEHIND that lock, often for hours, and frequently STALE (a pending run whose PR
# was already landed/fast-laned out of band simply no-ops when it finally runs).
#
# The queue's broad set answers "work the queue will eventually do". batch-land
# needs the narrower question "which PR is being merged RIGHT NOW" -- because a
# PR that is only sitting in a ``pending`` run is exactly the stuck backlog
# batch-land exists to drain. When the batch lands that PR, the stale pending run
# no-ops. So we protect ONLY the genuinely-merging ``in_progress`` run here, and
# keep the FIFO head+next buffer in ``select()`` as the race-safety margin for the
# next PR the lock might grab mid-run.
MERGING_QUEUE_STATUSES = frozenset({"in_progress"})

# PR fields we fetch from ``gh pr list`` / ``gh pr view``. Keep in sync with
# ``landing_state.PullRequest`` so we can reuse the queue's check helpers.
PR_VIEW_FIELDS = (
    "baseRefName",
    "baseRefOid",
    "body",
    "files",
    "headRefName",
    "headRefOid",
    "isCrossRepository",
    "isDraft",
    "labels",
    "mergeStateStatus",
    "mergeable",
    "number",
    "reviewDecision",
    "state",
    "statusCheckRollup",
    "title",
    "author",
    "createdAt",
)

# DB-migration path detection. Migrations are not operator-gated by path alone:
# the owner lander is allowed to batch additive/well-understood migrations when
# checks are green and the combined tree validates. Destructive/risky migration
# markers in upgrade() still gate the PR for human/operator review.
MIGRATION_PATH_HINTS = (
    "backend/migrations/",
    "backend/alembic/",
    "/migrations/",
    "/alembic/versions/",
)
DESTRUCTIVE_MIGRATION_MARKERS = (
    "op.drop_",
    "drop table",
    "drop column",
    "truncate",
    "delete from",
    "rebuild",
    "destructive",
)
UPGRADE_FUNCTION_RE = re.compile(
    r"(?ms)^def\s+upgrade\s*\([^)]*\)\s*(?:->\s*[^:]+)?\s*:\s*(.*?)(?=^def\s+downgrade\s*\(|\Z)"
)


class BatchLandError(RuntimeError):
    """Fatal, surfaced error. Never used to mask a per-PR exclusion."""


# --------------------------------------------------------------------------- #
# Subprocess helpers (loud, never-silent).
# --------------------------------------------------------------------------- #
def run(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    capture: bool = False,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command. Captures combined output when ``capture`` is set.

    On a non-zero exit with ``check`` we raise ``BatchLandError`` carrying the
    captured output, so a failing git/gh call is never swallowed.
    """
    proc = subprocess.run(
        list(args),
        cwd=str(cwd) if cwd is not None else None,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        env=env,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stdout or "").strip()
        raise BatchLandError(
            f"command failed ({proc.returncode}): {shlex.join(list(args))}"
            + (f"\n{detail}" if detail else "")
        )
    return proc


def gh_json(args: Sequence[str], *, cwd: Path) -> object:
    proc = run(["gh", *args], cwd=cwd, capture=True)
    try:
        return json.loads(proc.stdout or "null")
    except json.JSONDecodeError as exc:  # pragma: no cover - gh contract
        raise BatchLandError(
            f"gh returned invalid JSON for {shlex.join(list(args))}: {exc}"
        ) from exc


def git(
    args: Sequence[str],
    *,
    cwd: Path,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], cwd=cwd, capture=capture, check=check)


# --------------------------------------------------------------------------- #
# Data models.
# --------------------------------------------------------------------------- #
@dataclasses.dataclass(frozen=True)
class Candidate:
    """An open source PR considered for the batch."""

    number: int
    title: str
    author: str
    created_at: str
    head_sha: str
    pr: landing_state.PullRequest


@dataclasses.dataclass
class Exclusion:
    number: int
    title: str
    reason: str
    detail: str = ""
    needs_human: bool = False


@dataclasses.dataclass
class ValidationResult:
    lane: str
    command: str
    ok: bool
    output_tail: str = ""


@dataclasses.dataclass
class FreshnessGate:
    """Outcome of the pre-push master-freshness re-check (see ``refresh_against_master``).

    Recorded on ``BatchPlan`` and surfaced in the JSON report so owner transcripts
    show why an integration head was (or was not) refreshed before it was pushed.
    ``checked`` is False when the gate never ran (dry-run, red no-op, fast lane --
    which has its own ff-only moved-master guard). ``outcome`` is one of
    ``not_moved`` / ``refreshed`` / ``freshness_gate_conflict``.
    """

    checked: bool = False
    moved: bool = False
    outcome: str = ""
    live_sha: str | None = None
    dropped: list[int] = dataclasses.field(default_factory=list)
    refreshed_head: str | None = None
    detail: str = ""


@dataclasses.dataclass
class BatchPlan:
    base_sha: str
    included: list[Candidate]
    excluded: list[Exclusion]
    validations: list[ValidationResult]
    integration_sha: str | None
    run_label: str
    manifest_path: Path
    required_label: str = READY_LABEL
    candidate_ref: str | None = None
    candidate_sha: str | None = None
    applied: bool = False
    integration_pr: int | None = None
    advisories: list[str] = dataclasses.field(default_factory=list)
    freshness: FreshnessGate = dataclasses.field(default_factory=FreshnessGate)

    @property
    def green(self) -> bool:
        return bool(self.included) and all(v.ok for v in self.validations)


# --------------------------------------------------------------------------- #
# PR loading + selection.
# --------------------------------------------------------------------------- #
def _pr_from_payload(payload: dict[str, Any]) -> landing_state.PullRequest:
    labels = frozenset(
        str(label.get("name", "")) for label in payload.get("labels", []) if isinstance(label, dict)
    )
    files = tuple(
        str(item.get("path"))
        for item in payload.get("files", [])
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    )
    return landing_state.PullRequest(
        number=int(payload["number"]),
        state=str(payload.get("state") or ""),
        base_ref_name=str(payload.get("baseRefName") or ""),
        base_ref_oid=str(payload.get("baseRefOid") or ""),
        body=str(payload.get("body") or ""),
        head_ref_name=str(payload.get("headRefName") or ""),
        head_ref_oid=str(payload.get("headRefOid") or ""),
        is_cross_repository=bool(payload.get("isCrossRepository", False)),
        is_draft=bool(payload.get("isDraft", False)),
        mergeable=payload.get("mergeable"),
        merge_state_status=payload.get("mergeStateStatus"),
        review_decision=str(payload.get("reviewDecision") or ""),
        labels=labels,
        files=files,
        status_check_rollup=tuple(
            item for item in payload.get("statusCheckRollup", []) if isinstance(item, dict)
        ),
    )


def _author_login(payload: dict[str, Any]) -> str:
    author = payload.get("author")
    if isinstance(author, dict):
        return str(author.get("login") or author.get("name") or "unknown")
    return "unknown"


def load_candidate(number: int, *, cwd: Path) -> Candidate:
    payload = gh_json(
        ["pr", "view", str(number), "--json", ",".join(PR_VIEW_FIELDS)],
        cwd=cwd,
    )
    if not isinstance(payload, dict):  # pragma: no cover - gh contract
        raise BatchLandError(f"gh pr view #{number} returned non-object payload")
    pr = _pr_from_payload(payload)
    return Candidate(
        number=pr.number,
        title=str(payload.get("title") or ""),
        author=_author_login(payload),
        created_at=str(payload.get("createdAt") or ""),
        head_sha=pr.head_ref_oid,
        pr=pr,
    )


def list_ready_pr_numbers(*, cwd: Path, label: str = READY_LABEL) -> list[int]:
    payload = gh_json(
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
            "number,createdAt",
        ],
        cwd=cwd,
    )
    if not isinstance(payload, list):  # pragma: no cover - gh contract
        raise BatchLandError("gh pr list returned non-list payload")
    rows = [item for item in payload if isinstance(item, dict)]
    rows.sort(key=lambda item: str(item.get("createdAt") or ""))
    return [int(item["number"]) for item in rows]


def merging_queue_pr_numbers(*, cwd: Path) -> tuple[set[int], bool]:
    """PRs owned by a Landing Queue run that is MERGING RIGHT NOW.

    Protects only ``in_progress`` runs (``MERGING_QUEUE_STATUSES``), NOT the
    queue's broad active set -- a ``pending``/``queued`` run is just serialized
    behind the lock and its PR is batchable (see ``MERGING_QUEUE_STATUSES``). A
    batch run title (``[pr:A,B]``) contributes every PR it owns.

    Returns ``(pr_numbers, known)``. ``known`` is False when the Actions run
    listing could not be read; callers then fall back to FIFO head/next
    protection only and log that queue state was unknown.
    """
    try:
        payload = gh_json(
            [
                "run",
                "list",
                "--workflow",
                "landing-queue.yml",
                "--limit",
                "60",
                "--json",
                "displayTitle,status",
            ],
            cwd=cwd,
        )
    except BatchLandError:
        return set(), False
    if not isinstance(payload, list):
        return set(), False
    merging: set[int] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").lower()
        if status not in MERGING_QUEUE_STATUSES:
            continue
        merging |= queue_run_pr_numbers(str(item.get("displayTitle") or ""))
    return merging, True


# ``landing_state.LANDING_QUEUE_PR_RE`` only matches a single-PR title
# ``Landing Queue [pr:123]``. The queue ALSO dispatches BATCH runs whose title is
# ``Landing Queue [pr:1626,1624]`` and scan runs ``[pr:scan]``. Capture the whole
# ``[pr:...]`` payload so an active *batch* run protects every PR it owns -- the
# single-PR regex alone would let a batch run's PRs slip into our selection and
# race the queue. This was caught in autoreview (P1) and the smoke test showed a
# real ``[pr:1626,1624]`` run live.
QUEUE_RUN_PR_SEGMENT_RE = re.compile(r"\bLanding Queue \[pr:([^\]]*)\]")


def queue_run_pr_numbers(display_title: str) -> set[int]:
    """All integer PR numbers a Landing Queue run title owns.

    Handles single (``[pr:123]``), batch (``[pr:1626,1624]``), and non-numeric
    (``[pr:scan]``) titles. Returns an empty set when no numeric PRs are named.
    """
    match = QUEUE_RUN_PR_SEGMENT_RE.search(display_title)
    if match is None:
        return set()
    numbers: set[int] = set()
    for token in match.group(1).split(","):
        token = token.strip()
        if token.isdigit():
            numbers.add(int(token))
    return numbers


def migration_paths(files: Iterable[str]) -> list[str]:
    hits: list[str] = []
    for path in files:
        lowered = path.lower()
        if lowered.endswith(".py") and any(hint in lowered for hint in MIGRATION_PATH_HINTS):
            hits.append(path)
        elif lowered.endswith(".sql") and "migration" in lowered:
            hits.append(path)
    return hits


def _migration_upgrade_body(text: str) -> str | None:
    match = UPGRADE_FUNCTION_RE.search(text)
    if match is None:
        return None
    return match.group(1).lower()


def _call_expr_key(node: ast.AST, source: str) -> str:
    segment = ast.get_source_segment(source, node)
    if segment is not None:
        return " ".join(segment.lower().split())
    return ast.dump(node, include_attributes=False).lower()


def _constant_string_kw(call: ast.Call, name: str) -> str | None:
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            if isinstance(keyword.value.value, str):
                return keyword.value.value.lower()
    return None


def _call_receiver_and_attr(call: ast.Call) -> tuple[str, str] | None:
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
    ):
        return func.value.id, func.attr
    return None


def _op_call_attr(call: ast.Call) -> str | None:
    receiver_and_attr = _call_receiver_and_attr(call)
    if receiver_and_attr is None:
        return None
    receiver, attr = receiver_and_attr
    if receiver == "op":
        return attr
    return None


def _paired_rebuild_drop_marker(text: str) -> str | None:
    """Return the unsafe drop marker, if upgrade() drops more than paired rebuilds."""
    try:
        module = ast.parse(text)
    except SyntaxError:
        return "op.drop_"

    upgrade = next(
        (node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "upgrade"),
        None,
    )
    if upgrade is None:
        return "missing upgrade()"

    drop_indexes: set[str] = set()
    create_indexes: set[str] = set()
    drop_unique_constraints: set[tuple[str, str | None]] = set()
    create_unique_constraints: set[tuple[str, str | None]] = set()

    for call in (node for node in ast.walk(upgrade) if isinstance(node, ast.Call)):
        receiver_and_attr = _call_receiver_and_attr(call)
        if receiver_and_attr is not None:
            receiver, receiver_attr = receiver_and_attr
            if receiver != "op" and receiver_attr.startswith("drop_"):
                return f"{receiver}.{receiver_attr}"

        attr = _op_call_attr(call)
        if attr is None:
            continue

        if attr == "drop_index":
            if not call.args:
                return "op.drop_index"
            drop_indexes.add(_call_expr_key(call.args[0], text))
        elif attr == "create_index":
            if call.args:
                create_indexes.add(_call_expr_key(call.args[0], text))
        elif attr == "drop_constraint":
            if not call.args:
                return "op.drop_constraint"
            constraint_type = _constant_string_kw(call, "type_")
            if constraint_type != "unique":
                return "op.drop_constraint"
            table_key = _call_expr_key(call.args[1], text) if len(call.args) > 1 else None
            drop_unique_constraints.add((_call_expr_key(call.args[0], text), table_key))
        elif attr == "create_unique_constraint":
            if call.args:
                table_key = _call_expr_key(call.args[1], text) if len(call.args) > 1 else None
                create_unique_constraints.add((_call_expr_key(call.args[0], text), table_key))
        elif attr.startswith("drop_"):
            return f"op.{attr}"

    if drop_indexes - create_indexes:
        return "op.drop_index"
    if drop_unique_constraints - create_unique_constraints:
        return "op.drop_constraint"
    return None


def _destructive_marker_in_migration_text(text: str) -> str | None:
    upgrade_body = _migration_upgrade_body(text)
    if upgrade_body is None:
        return "missing upgrade()"
    for marker in DESTRUCTIVE_MIGRATION_MARKERS:
        if marker == "op.drop_" and marker in upgrade_body:
            paired_marker = _paired_rebuild_drop_marker(text)
            if paired_marker is not None:
                return paired_marker
            continue
        if marker in upgrade_body:
            return marker
    return None


def destructive_migration_paths_in_tree(
    *, repo: Path, revision: str, paths: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Return destructive migration hits and migration files we could not inspect."""
    destructive: list[str] = []
    unreadable: list[str] = []
    for path in migration_paths(paths):
        shown = git(["show", f"{revision}:{path}"], cwd=repo, capture=True, check=False)
        if shown.returncode != 0:
            unreadable.append(path)
            continue
        marker = _destructive_marker_in_migration_text(shown.stdout or "")
        if marker:
            destructive.append(f"{path} ({marker})")
    return destructive, unreadable


def destructive_migration_paths_for_candidate(
    *, cwd: Path, cand: Candidate
) -> tuple[list[str], list[str], str | None]:
    """Inspect migration files in a PR head without treating all migrations as sensitive."""
    if not migration_paths(cand.pr.files):
        return [], [], None
    unavailable = ensure_candidate_head(repo=cwd, cand=cand)
    if unavailable:
        return [], [], unavailable
    destructive, unreadable = destructive_migration_paths_in_tree(
        repo=cwd, revision=cand.head_sha, paths=cand.pr.files
    )
    return destructive, unreadable, None


def ready_label_authorization_error(number: int, label: str, *, cwd: Path) -> str | None:
    """None if the label is authorized + fresh, else a reason string.

    Reuses the queue's ``verify_ready_label_actor``, which refuses a PR whose
    ``ready-to-land`` was applied by a non-writer OR whose head changed after the
    label was applied (stale approval). The queue function raises ``SystemExit``
    with a descriptive message; we convert it to an exclusion reason. A failure to
    read the GitHub events API (rare) is surfaced as an error rather than silently
    treated as authorized -- fail-closed on the approval boundary.
    """
    try:
        # ``landing_queue``'s shared helpers echo every gh/git command to STDOUT
        # ("+ gh api ...", "+ gh repo view ..."). When ``batch_land`` is itself
        # being run with ``--json`` and its stdout captured by a parent (the
        # scheduled drainer's ``run_batch_land``), that echo pollutes the JSON
        # stream and breaks the parse. Contain the queue's stdout to STDERR for
        # this in-process call so our machine-readable stdout stays pure JSON.
        # CI logs merge stdout+stderr, so the trace is not lost.
        with contextlib.redirect_stdout(sys.stderr):
            landing_queue.verify_ready_label_actor(number, label, cwd=cwd)
    except SystemExit as exc:
        msg = str(exc) or "label authorization/freshness check failed"
        # Trim the queue's "Refusing to land PR #N: " prefix for a tidy reason.
        return msg.split(": ", 1)[1] if ": " in msg else msg
    except subprocess.CalledProcessError as exc:
        # The queue helper uses its own subprocess.run(..., check=True); a failed
        # gh events/permission API call raises here. Fail-CLOSED per PR (exclude
        # this one), never abort the whole batch.
        return f"could not verify label authorization (gh api failed, rc={exc.returncode})"
    except BatchLandError as exc:
        return f"could not verify label authorization: {exc}"
    return None


def check_blockers(pr: landing_state.PullRequest) -> list[str]:
    """Non-green required blocker checks, mirroring the doctor's analysis."""
    expected = landing_policy.expected_blocker_checks(pr.files)
    by_key = {
        key: check
        for check in pr.status_check_rollup
        for key in [landing_state.check_key(check)]
        if key in landing_policy.BLOCKER_CHECKS
    }
    problems: list[str] = []
    for key in sorted(expected):
        check = by_key.get(key)
        label = landing_state.check_label(key)
        if check is None:
            problems.append(f"{label} not reported")
            continue
        status, conclusion = landing_state.check_status(check)
        if status != "COMPLETED":
            problems.append(f"{label} is {status or 'pending'}")
        elif conclusion != "SUCCESS":
            problems.append(f"{label} concluded {conclusion or 'without success'}")
    return problems


def select(
    *,
    cwd: Path,
    requested: list[int] | None,
    include_unsupported: bool,
    max_count: int | None,
    required_label: str = READY_LABEL,
    allow_conflicting_sources: bool = False,
    exclude: set[int] | list[int] | None = None,
) -> tuple[list[Candidate], list[Exclusion]]:
    """Apply the SELECT/EXCLUDE rules. Returns ``(included, excluded)``.

    Every exclusion carries a logged reason. ``--max`` truncation and queue
    head/next protection are recorded as exclusions, not silent caps.

    ``required_label`` (default ``ready-to-land``) is enforced on EVERY path,
    including explicit ``--prs``. The default ``gh pr list`` path is already
    label-filtered, but explicit selection must not be able to fold an
    unapproved open PR into an integration PR and label it -- that would bypass
    the human approval gate the label represents (autoreview P1).

    ``allow_conflicting_sources`` is only for owner-mode repair paths: either an
    explicit candidate ref or the active landing owner scratch-merge path.
    Branch-protection/review, required-label, path-safety, checks, and
    label-freshness gates still apply.
    """
    if requested:
        numbers = list(dict.fromkeys(requested))  # de-dup, preserve order
        explicit = True
    else:
        numbers = list_ready_pr_numbers(cwd=cwd, label=required_label)
        explicit = False

    excluded: list[Exclusion] = []
    candidates: list[Candidate] = []
    for number in numbers:
        cand = load_candidate(number, cwd=cwd)
        candidates.append(cand)

    # Protection has two narrow parts (see MERGING_QUEUE_STATUSES):
    #   1. The PR(s) being MERGED RIGHT NOW (the single in_progress queue run).
    #   2. In legacy ready-to-land mode only, a FIFO head+next buffer (the 2
    #      oldest required-label PRs) as the race margin for the next PR the
    #      serial lock might grab mid-run.
    # Everything else in a `pending`/`queued` run is just serialized behind the
    # lock -- that is the stuck backlog batch-land drains, so it stays batchable.
    # Owner-mode ready-for-agent disables the FIFO buffer: the reasoning lander
    # is the only queue owner, so there is no serial floor racing to grab the
    # head. Keeping the buffer there strands small owner-mode backlogs forever.
    excl_set = set(exclude or ())
    owner_mode_label = required_label == "ready-for-agent"
    owner_mode_flag = os.environ.get("LANDING_AGENT_OWNS_QUEUE") == "1"
    queue_protected: set[int] = set()
    if not (owner_mode_label or owner_mode_flag):
        fifo_backlog = list_ready_pr_numbers(cwd=cwd, label=required_label)
        # Compute the FIFO head+next race buffer on the backlog AFTER removing the
        # excluded set (e.g. the drain's batch-cooldown PRs). Otherwise, if excluded
        # PRs are the oldest ready ones, they would "consume" the 2-PR buffer even
        # though they are not being batched, leaving the next NON-excluded PRs
        # (which the serial queue reaches right after) without their race margin.
        fifo_after_exclude = [n for n in fifo_backlog if n not in excl_set]
        queue_protected = set(fifo_after_exclude[:2])  # FIFO head + next-in-line buffer
    merging_prs, queue_known = merging_queue_pr_numbers(cwd=cwd)
    queue_protected |= merging_prs

    included: list[Candidate] = []
    ordering = candidates if explicit else sorted(candidates, key=lambda c: c.created_at)
    for cand in ordering:
        pr = cand.pr

        if cand.number in excl_set:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "batch cooldown",
                    "excluded from this batch (a recent batch of it failed); the serial floor lands it",
                )
            )
            continue
        if pr.state != "OPEN":
            excluded.append(Exclusion(cand.number, cand.title, "not open", f"state={pr.state}"))
            continue
        if pr.is_draft:
            excluded.append(Exclusion(cand.number, cand.title, "draft"))
            continue
        if pr.is_cross_repository:
            excluded.append(Exclusion(cand.number, cand.title, "cross-repository PR"))
            continue
        if pr.base_ref_name != "master":
            excluded.append(
                Exclusion(cand.number, cand.title, "base is not master", f"base={pr.base_ref_name}")
            )
            continue

        # Merge-state / review gate (mirror the queue's validate_pr refusals): a
        # PR the queue itself would not currently land -- conflicting with master
        # (DIRTY/CONFLICTING) or held by branch-protection / required review
        # (BLOCKED, REVIEW_REQUIRED, CHANGES_REQUESTED) -- must not be folded into
        # a batch and relabeled. This keeps the approval/branch-protection boundary
        # for every source PR.
        mergeable = str(pr.mergeable or "").upper()
        merge_state = str(pr.merge_state_status or "").upper()
        review = str(pr.review_decision or "").upper()
        if (mergeable == "CONFLICTING" or merge_state == "DIRTY") and not allow_conflicting_sources:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "conflicts with master",
                    f"mergeable={mergeable or '-'} mergeStateStatus={merge_state or '-'}",
                )
            )
            continue
        if merge_state == "BLOCKED" or review in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "blocked by review/branch protection",
                    f"mergeStateStatus={merge_state or '-'} reviewDecision={review or '-'}",
                    needs_human=True,
                )
            )
            continue

        # Trust gate: the PR must currently carry the required label. Enforced on
        # ALL paths so explicit --prs cannot batch an unapproved PR (the label is
        # the human approval signal the queue trusts).
        if required_label not in pr.labels:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    f"missing `{required_label}` label",
                    "not approved for landing",
                )
            )
            continue

        if pr.head_ref_name.startswith(INTEGRATION_BRANCH_PREFIXES):
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "existing integration PR",
                    "reconcile, queue, supersede, or close this integration separately; do not batch it as a source PR",
                )
            )
            continue

        # Agent-metadata gate (mirror the queue's validate_pr): an agent-authored
        # source PR missing `Agent session id/name/source` is one the queue itself
        # would refuse. Folding it into the integration PR (which carries only the
        # batch operator's metadata) and closing it would bypass the per-source
        # audit requirement. Exclude it.
        metadata_blockers = pr_landing_doctor.agent_metadata_blockers(pr)
        if metadata_blockers:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "missing agent metadata",
                    "; ".join(metadata_blockers),
                    needs_human=True,
                )
            )
            continue

        # (a) protect only the merging-now run + the FIFO head/next race buffer.
        if cand.number in queue_protected:
            why = (
                "Landing Queue run is merging it now"
                if cand.number in merging_prs
                else "FIFO queue head/next-in-line buffer"
            )
            detail = why if queue_known else f"{why} (queue run state unknown)"
            excluded.append(
                Exclusion(cand.number, cand.title, "protected: in-flight queue work", detail)
            )
            continue

        # (e) human-hold labels.
        held = sorted(pr.labels & HUMAN_HOLD_LABELS)
        if held:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "human-hold label",
                    ", ".join(held),
                    needs_human=True,
                )
            )
            continue

        # (d) sensitive paths (infra/terraform, OIDC, prod workflows).
        sensitive = landing_policy.sensitive_paths(pr.files)
        if sensitive:
            detail = "; ".join(sensitive)
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "sensitive path",
                    detail,
                    needs_human=True,
                )
            )
            continue

        destructive_migrations, unreadable_migrations, migration_error = (
            destructive_migration_paths_for_candidate(cwd=cwd, cand=cand)
        )
        if migration_error:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "migration inspection unavailable",
                    migration_error,
                    needs_human=True,
                )
            )
            continue
        if unreadable_migrations:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "migration inspection unavailable",
                    ", ".join(unreadable_migrations[:8]),
                    needs_human=True,
                )
            )
            continue
        if destructive_migrations:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "destructive migration",
                    ", ".join(destructive_migrations[:8]),
                    needs_human=True,
                )
            )
            continue

        # (c) out-of-trusted-queue-scope paths (unless --include).
        unsupported = landing_policy.trusted_queue_unsupported_paths(pr.files)
        if unsupported and not include_unsupported:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "outside trusted-queue scope",
                    "; ".join(unsupported[:8]),
                )
            )
            continue

        if not pr.files:
            excluded.append(Exclusion(cand.number, cand.title, "empty changed-file list"))
            continue

        # (b) non-green required checks.
        problems = check_blockers(pr)
        if problems:
            excluded.append(
                Exclusion(cand.number, cand.title, "non-green required check", "; ".join(problems))
            )
            continue

        # Label-actor / freshness gate (mirror the queue's verify_ready_label_actor):
        # the queue refuses a PR whose `ready-to-land` was applied by a non-writer,
        # or whose head changed AFTER the label was applied (stale approval). Only
        # the LAST gate before inclusion, so the gh-api event lookup runs only for
        # otherwise-eligible PRs. Run for live data only (skip when --pr-json-style
        # offline inputs are used -- not applicable here, but defensive).
        auth_error = ready_label_authorization_error(cand.number, required_label, cwd=cwd)
        if auth_error is not None:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "unauthorized/stale label",
                    auth_error,
                    needs_human=True,
                )
            )
            continue

        included.append(cand)

    # --max truncation: keep the oldest N, log the rest as deferred (never silent).
    if max_count is not None and len(included) > max_count:
        deferred = included[max_count:]
        included = included[:max_count]
        for cand in deferred:
            excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "deferred by --max",
                    f"over the {max_count}-PR cap for this run",
                )
            )

    return included, excluded


# --------------------------------------------------------------------------- #
# Integration build (merge with conflict-exclusion).
# --------------------------------------------------------------------------- #
def _gitattributes_auto_resolvable(repo: Path, conflicted: list[str]) -> bool:
    """True iff every conflicted path is a generated/union-attributed file.

    Only paths whose ``.gitattributes`` merge driver is ``union`` or
    ``keep-generated`` (the deterministic generated artifacts) are safe to
    auto-resolve, matching the queue's generated-repair contract. Any other
    conflicted path means a real semantic overlap -> abort + exclude.
    """
    if not conflicted:
        return False
    proc = git(["check-attr", "merge", "--", *conflicted], cwd=repo, capture=True)
    attrs: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        # format: "<path>: merge: <value>"
        parts = line.rsplit(": ", 2)
        if len(parts) == 3 and parts[1] == "merge":
            attrs[parts[0]] = parts[2].strip()
    safe = {"union", "keep-generated"}
    return all(attrs.get(path) in safe for path in conflicted)


def _conflicted_paths(repo: Path) -> list[str]:
    proc = git(["diff", "--name-only", "--diff-filter=U"], cwd=repo, capture=True)
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def _staged_paths(repo: Path) -> list[str]:
    proc = git(["diff", "--cached", "--name-only"], cwd=repo, capture=True)
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def _owner_doc_conflict_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    suffix = Path(normalized).suffix.lower()
    if suffix not in OWNER_DOC_CONFLICT_SUFFIXES:
        return False
    if normalized == "docs/efforts/current-efforts.html":
        return True
    return normalized.startswith(
        (
            "docs/efforts/",
            "docs/ai/kb/",
            "docs/ai/",
            "docs/dev/",
        )
    )


def _owner_doc_conflict_resolvable(conflicted: list[str]) -> bool:
    return bool(conflicted) and all(_owner_doc_conflict_path(path) for path in conflicted)


def _owner_rerere_staged_path_allowed(path: str) -> bool:
    return landing_policy.generated_repair_supported_path(path) or _owner_doc_conflict_path(path)


def _stage_blob(repo: Path, stage: int, path: str) -> str | None:
    proc = git(["show", f":{stage}:{path}"], cwd=repo, capture=True, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def _union_merge_text(*, repo: Path, path: str, base: str, ours: str, theirs: str) -> str | None:
    with tempfile.TemporaryDirectory(prefix="batch-land-doc-union-") as tmp:
        tmp_path = Path(tmp)
        ours_path = tmp_path / "ours"
        base_path = tmp_path / "base"
        theirs_path = tmp_path / "theirs"
        ours_path.write_text(ours, encoding="utf-8")
        base_path.write_text(base, encoding="utf-8")
        theirs_path.write_text(theirs, encoding="utf-8")
        proc = run(
            [
                "git",
                "merge-file",
                "--union",
                "-p",
                str(ours_path),
                str(base_path),
                str(theirs_path),
            ],
            cwd=repo,
            capture=True,
            check=False,
        )
    if proc.returncode > 1:
        return None
    resolved = proc.stdout or ""
    if CONFLICT_MARKER_RE.search(resolved):
        return None
    return resolved


def _resolve_owner_doc_conflicts(repo: Path, conflicted: list[str]) -> tuple[bool, str]:
    """Resolve owner-mode docs/KB/effort-board conflicts with a 3-way union.

    This is intentionally separate from the generated-file merge-driver repair.
    It only runs for high-churn textual docs paths under the active landing owner,
    never for code, tests, workflow, infra, migration, or generated runtime files.
    The combined docs/KB validators still gate the final integration tree.
    """
    if not _owner_doc_conflict_resolvable(conflicted):
        return False, "conflicted path outside owner docs/KB/effort-board repair scope"

    repaired: list[str] = []
    for path in conflicted:
        ours = _stage_blob(repo, 2, path)
        theirs = _stage_blob(repo, 3, path)
        base = _stage_blob(repo, 1, path) or ""
        if ours is None and theirs is None:
            git(["rm", "-f", "--", path], cwd=repo, check=False)
            repaired.append(path)
            continue
        if ours is None:
            resolved = theirs
        elif theirs is None:
            resolved = ours
        else:
            resolved = _union_merge_text(
                repo=repo, path=path, base=base, ours=ours, theirs=theirs
            )
        if resolved is None or CONFLICT_MARKER_RE.search(resolved):
            return False, f"owner doc union repair left unresolved markers in {path}"
        out = repo / path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(resolved, encoding="utf-8")
        git(["add", "--", path], cwd=repo)
        repaired.append(path)

    still = _conflicted_paths(repo)
    if still:
        return False, "owner doc union repair did not clear conflicts: " + ", ".join(still[:8])
    return True, "owner doc union repair: " + ", ".join(repaired[:8])


def _object_present(repo: Path, sha: str) -> bool:
    return git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo, check=False).returncode == 0


def ensure_candidate_head(*, repo: Path, cand: Candidate) -> str | None:
    """Make ``cand.head_sha`` available locally; return an exclusion reason or None.

    PR head commits from branches this checkout never fetched are NOT guaranteed
    to be present, and a present-but-stale local copy could let the head-moved
    check read a previous fetch. So ALWAYS fetch ``pull/<n>/head`` first (the
    queue does the same), then read THIS fetch's ``FETCH_HEAD``:

    * fetch failure -> ``head unavailable``. We FAIL CLOSED here even when a local
      object with ``cand.head_sha`` exists: a transient fetch failure means we
      cannot prove the PR's CURRENT head still equals the SHA whose checks and
      ready-label freshness we validated. Merging a possibly-stale local SHA and
      later closing the source PR as landed would be unsafe, so we exclude instead.
    * ``FETCH_HEAD`` (the PR's CURRENT head) differs from ``cand.head_sha`` (the
      SHA whose checks we validated at selection) -> ``head moved`` -- skip
      rather than batch an unvalidated SHA.

    Either way the PR is excluded with a distinct, logged reason; it is never
    silently dropped and never mis-labeled ``conflict``.
    """
    fetched = git(
        ["fetch", "--no-tags", "origin", f"pull/{cand.number}/head"],
        cwd=repo,
        check=False,
        capture=True,
    )
    if fetched.returncode != 0:
        # Fail closed: a present local object cannot be proven to be the current
        # head, so do not fall back to it.
        return "could not fetch PR head; cannot verify current head"
    current = git(["rev-parse", "FETCH_HEAD"], cwd=repo, check=False, capture=True)
    current_sha = (current.stdout or "").strip()
    if not current_sha:
        # Same fail-closed reasoning: cannot resolve the fetched head -> exclude.
        return "could not resolve fetched PR head"
    if current_sha != cand.head_sha:
        # The PR head advanced between selection (when we read its checks) and now.
        return f"PR head moved ({cand.head_sha[:12]} -> {current_sha[:12]}) since selection"
    if not _object_present(repo, cand.head_sha):  # pragma: no cover - defensive
        return "PR head not present after fetch"
    return None


def candidate_source_representation_error(
    *, repo: Path, base_sha: str, candidate_sha: str, cand: Candidate
) -> str | None:
    """Return why ``candidate_sha`` does not represent ``cand``'s source diff.

    Candidate-ref mode is allowed to contain human/agent conflict repairs, but a
    source PR must not be closed merely because its number was listed. The best
    proof is ancestry: a real merge of the source PR head into the owner
    candidate. As a second safe path, accept a clean merge-tree no-op: merging
    the source PR head into the candidate using the current master base produces
    exactly the candidate tree, which means the source's final diff is already
    represented even if the owner used a patch-equivalent workflow.
    """
    if _is_ancestor(repo=repo, ancestor=cand.head_sha, descendant=candidate_sha):
        return None

    candidate_tree = git(["rev-parse", f"{candidate_sha}^{{tree}}"], cwd=repo, capture=True).stdout.strip()
    merged = git(
        [
            "merge-tree",
            "--write-tree",
            "--merge-base",
            base_sha,
            candidate_sha,
            cand.head_sha,
        ],
        cwd=repo,
        capture=True,
        check=False,
    )
    if merged.returncode != 0:
        detail = (merged.stderr or merged.stdout or "").strip()
        return (
            "source PR head is not an ancestor of the candidate and merge-tree "
            "cannot prove its patch is already represented"
            + (f": {detail[:500]}" if detail else "")
        )

    merged_tree = (merged.stdout or "").splitlines()[0].strip() if merged.stdout else ""
    if merged_tree != candidate_tree:
        changed = git(
            ["diff", "--name-only", candidate_tree, merged_tree],
            cwd=repo,
            capture=True,
            check=False,
        )
        paths = [line for line in (changed.stdout or "").splitlines() if line.strip()]
        suffix = f"; merging the source head would still change: {', '.join(paths[:8])}" if paths else ""
        return (
            "source PR patch is not represented in the candidate tree"
            f"{suffix}"
        )

    return None


def candidate_combined_path_policy_error(
    *, repo: Path, revision: str, paths: list[str], include_unsupported: bool
) -> str | None:
    """Return why an owner candidate's final diff is not queue-safe."""
    sensitive = landing_policy.sensitive_paths(paths)
    destructive, unreadable_migrations = destructive_migration_paths_in_tree(
        repo=repo, revision=revision, paths=paths
    )
    unsupported = landing_policy.trusted_queue_unsupported_paths(paths)

    parts: list[str] = []
    if sensitive:
        parts.append("sensitive paths: " + "; ".join(sensitive[:8]))
    if destructive:
        parts.append("destructive migrations: " + "; ".join(destructive[:8]))
    if unreadable_migrations:
        parts.append("migration inspection unavailable: " + "; ".join(unreadable_migrations[:8]))
    if unsupported and not include_unsupported:
        parts.append("outside trusted-queue scope: " + "; ".join(unsupported[:8]))
    if parts:
        return "candidate final diff is not eligible for queue batching: " + " | ".join(parts)
    return None


def merge_candidates(
    *,
    repo: Path,
    candidates: list[Candidate],
    max_merged: int | None = None,
    allow_doc_conflict_repair: bool = False,
) -> tuple[list[Candidate], list[Exclusion]]:
    """Merge each candidate into the current integration branch (FIFO).

    Each candidate's PR head is fetched and verified present before merging
    (a missing object is excluded with a distinct reason, never mis-labeled as a
    conflict). On conflict, attempt an auto-resolve ONLY for generated/union-
    attributed files. In owner mode, also attempt a docs/KB/effort-board
    three-way union for known textual coordination files. Otherwise abort and
    exclude that PR. Returns ``(merged, exclusions)``.

    ``max_merged`` (the ``--fill-to-max`` cap) bounds the number of PRs that
    actually MERGE, not the number considered. The loop keeps walking the FIFO
    list, SKIPPING conflicting PRs (recorded as ``conflict`` exclusions), and
    stops only once ``max_merged`` PRs have merged cleanly — so a batch tops up
    PAST the conflicts to reach the cap instead of ending short the way a
    ``select()``-side ``--max`` truncation (which counts conflicts toward the
    cap) would. Candidates never reached because the cap filled first are
    recorded as ``deferred by --max`` (never silently dropped). ``None`` = no
    cap (the default selection-side ``--max`` truncation path is unaffected).
    """
    merged: list[Candidate] = []
    excluded: list[Exclusion] = []
    for idx, cand in enumerate(candidates):
        # Fill-to-max cap reached: defer every remaining (not-yet-attempted) PR
        # with a distinct, logged reason so it is recoverable next run.
        if max_merged is not None and len(merged) >= max_merged:
            for rest in candidates[idx:]:
                excluded.append(
                    Exclusion(
                        rest.number,
                        rest.title,
                        "deferred by --max",
                        f"over the {max_merged}-PR fill-to-max cap for this run",
                    )
                )
            break
        unavailable = ensure_candidate_head(repo=repo, cand=cand)
        if unavailable is not None:
            excluded.append(Exclusion(cand.number, cand.title, "head unavailable", unavailable))
            continue

        head_before = git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip()
        commit_msg = f"batch-land: PR #{cand.number} -- {cand.title}".strip()
        proc = git(
            ["merge", "--no-ff", "--no-edit", "-m", commit_msg, cand.head_sha],
            cwd=repo,
            capture=True,
            check=False,
        )
        if proc.returncode == 0:
            merged.append(cand)
            continue

        # Merge failed -- inspect conflicts.
        conflicted = _conflicted_paths(repo)
        repair_detail = ""
        if not conflicted:
            # Git can still return nonzero after rerere autoupdated and staged a
            # complete resolution. Treat that as a resolved merge only in the
            # owner docs/KB repair path and only for generated/docs files; rerere
            # can also stage prior code/workflow/migration resolutions, which must
            # not bypass the conflict policy.
            staged_paths = _staged_paths(repo)
            unsupported_staged = [
                path for path in staged_paths if not _owner_rerere_staged_path_allowed(path)
            ]
            if allow_doc_conflict_repair and staged_paths and not unsupported_staged:
                commit = git(["commit", "--no-edit", "-m", commit_msg], cwd=repo, check=False)
                head_after = git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip()
                if commit.returncode == 0 and head_after != head_before:
                    merged.append(cand)
                    continue
            elif staged_paths:
                repair_detail = "rerere staged unsupported paths: " + ", ".join(
                    unsupported_staged[:8] if unsupported_staged else staged_paths[:8]
                )
        if conflicted and _gitattributes_auto_resolvable(repo, conflicted):
            # Let the configured merge driver's resolution stand: re-add and commit.
            git(["add", "--", *conflicted], cwd=repo)
            still = _conflicted_paths(repo)
            commit = (
                git(["commit", "--no-edit", "-m", commit_msg], cwd=repo, check=False)
                if not still
                else None
            )
            head_after = git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip()
            # Only count it as merged if the commit ACTUALLY created a new commit.
            # A failed/no-op commit (hook reject, "nothing to commit") must not be
            # reported as included -- that would put a PR in the manifest whose
            # merge commit does not exist.
            if commit is not None and commit.returncode == 0 and head_after != head_before:
                merged.append(cand)
                continue
            # Auto-resolve did not cleanly land a commit: fall through to abort.
        elif conflicted and allow_doc_conflict_repair:
            repaired, repair_detail = _resolve_owner_doc_conflicts(repo, conflicted)
            if repaired:
                commit = git(["commit", "--no-edit", "-m", commit_msg], cwd=repo, check=False)
                head_after = git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip()
                if commit.returncode == 0 and head_after != head_before:
                    merged.append(cand)
                    continue
                repair_detail = "owner doc union repair resolved files but commit failed"
        # Real conflict (or auto-resolve did not fully clear / commit): abort + exclude.
        git(["merge", "--abort"], cwd=repo, check=False)
        # Defensive: if the merge state was already cleared (commit half-applied),
        # hard-reset back to the pre-merge HEAD so the integration branch is clean.
        if git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip() != head_before:
            git(["reset", "--hard", head_before], cwd=repo, check=False)
        detail = "merge conflict against the integration branch" + (
            f": {', '.join(conflicted[:6])}" if conflicted else ""
        )
        if repair_detail:
            detail += f"; {repair_detail}"
        excluded.append(
            Exclusion(
                cand.number,
                cand.title,
                "conflict",
                detail,
            )
        )
    return merged, excluded


# --------------------------------------------------------------------------- #
# Combined-tree validation (mirror the queue's lane selection).
# --------------------------------------------------------------------------- #
def combined_changed_paths(*, repo: Path, base_sha: str) -> list[str]:
    proc = git(["diff", "--name-only", f"{base_sha}...HEAD"], cwd=repo, capture=True)
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def worktree_changed_paths(*, repo: Path) -> list[str]:
    paths: set[str] = set()
    for args in (
        ["diff", "--name-only"],
        ["diff", "--cached", "--name-only"],
        ["ls-files", "--others", "--exclude-standard"],
    ):
        proc = git(args, cwd=repo, capture=True)
        paths.update(line for line in (proc.stdout or "").splitlines() if line.strip())
    return sorted(path for path in paths if path and not path.startswith(".local-state/"))


def _output_tail(text: str, *, lines: int = 25) -> str:
    return "\n".join((text or "").splitlines()[-lines:])


def repair_generated_docs_artifacts(
    *, repo: Path, base_sha: str
) -> tuple[list[str], ValidationResult | None]:
    """Refresh generated KB source-card/index artifacts in the scratch candidate.

    The trusted queue already has a generated-artifact repair path. Batch-land
    needs the same narrow behavior before its local docs/KB validation so ordinary
    source-card/index churn does not force singleton source-branch rebase loops.
    Only generated KB paths are allowed to change; other repair output becomes a
    validation failure and the scratch tree is reset to the pre-repair head.
    """
    candidate_paths = combined_changed_paths(repo=repo, base_sha=base_sha)
    if not landing_queue.needs_kb_generated_repair(candidate_paths):
        return [], None

    candidate_sha = git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip()
    control_root = landing_queue.prepare_generated_repair_control_root(
        cwd=repo,
        kb_repair_command=GENERATED_DOCS_REPAIR_COMMAND,
        openapi_repair_command="",
    )
    env = landing_queue.generated_repair_env(
        cwd=repo,
        control_root=control_root,
        repair_date=landing_queue.generated_repair_date(None),
    )
    proc = run(
        ["bash", "-lc", GENERATED_DOCS_REPAIR_COMMAND],
        cwd=repo,
        capture=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        git(["reset", "--hard", candidate_sha], cwd=repo, check=False)
        git(["clean", "-fd"], cwd=repo, check=False)
        return [], ValidationResult(
            lane="generated docs repair",
            command=GENERATED_DOCS_REPAIR_COMMAND,
            ok=False,
            output_tail=_output_tail(proc.stdout or f"repair exited {proc.returncode}"),
        )

    repair_paths = worktree_changed_paths(repo=repo)
    if not repair_paths:
        return [], None
    unsupported = landing_policy.generated_repair_unsupported_paths(repair_paths)
    if unsupported:
        git(["reset", "--hard", candidate_sha], cwd=repo, check=False)
        git(["clean", "-fd"], cwd=repo, check=False)
        return [], ValidationResult(
            lane="generated docs repair",
            command=GENERATED_DOCS_REPAIR_COMMAND,
            ok=False,
            output_tail="Generated docs repair changed unsupported paths:\n- "
            + "\n- ".join(unsupported[:12]),
        )

    git(["add", "--", *repair_paths], cwd=repo)
    staged = git(["diff", "--cached", "--quiet"], cwd=repo, check=False)
    if staged.returncode == 0:
        return [], None
    git(
        ["commit", "--no-verify", "-m", "batch-land: refresh generated docs artifacts"],
        cwd=repo,
    )
    return repair_paths, None


def validation_commands_for(paths: list[str]) -> list[tuple[str, str]]:
    """The (command, lane) pairs the trusted queue would run on this tree.

    Reuses ``landing_queue.candidate_blocker_commands`` so batch-land's gate is
    byte-identical to the queue's. This is the GATING set: the combined tree must
    pass exactly these lanes (backend/frontend/docs/CI) before a PR is opened.

    Lane *ownership* (``scripts/lane_check.py``) is deliberately NOT here -- it is
    a Claude<->Codex orchestrator EDIT guard (who may modify a file), not a
    landing gate. A batch integration PR legitimately transports Codex- and
    shared-owned PRs through one queue slot without editing them, so lane
    ownership is surfaced as a manifest advisory (``lane_ownership_advisory``)
    rather than a bisect-triggering failure.
    """
    queue_lanes = landing_queue.candidate_blocker_commands(
        paths,
        # The queue has no module-level backend constant; its ``--blocker-command``
        # argparse default is this literal. Pinned verbatim so the backend lane is
        # byte-identical to the queue's.
        blocker_command="cd backend && ./scripts/test_backend_ci_blocker.sh",
        docs_blocker_command=landing_queue.DEFAULT_DOCS_BLOCKER_COMMAND,
        frontend_blocker_command=landing_queue.DEFAULT_FRONTEND_BLOCKER_COMMAND,
        ci_blocker_command=landing_queue.DEFAULT_CI_BLOCKER_COMMAND,
        frontend_generated_blocker_command=landing_queue.DEFAULT_FRONTEND_REPAIR_BLOCKER_COMMAND,
        frontend_source_blocker_command=landing_queue.DEFAULT_FRONTEND_SOURCE_BLOCKER_COMMAND,
    )
    return [(command, lane) for command, lane in queue_lanes]


def lane_ownership_advisory(*, repo: Path, base_sha: str, head_sha: str) -> str:
    """Advisory note: which combined-tree files cross a non-Claude owned lane.

    Runs ``scripts/lane_check.py`` over the combined diff but treats the result
    as INFORMATIONAL. Returns a human-readable note for the manifest/summary, or
    an empty string when everything is Claude-owned/unknown. Never gates landing.
    """
    # The controller supplies the classifier and registry; Git supplies only paths.
    source = getattr(landing_policy, "__file__", None)
    if not source:
        return ""
    policy = Path(source).resolve()
    if policy.parts[-3:] != (".github", "scripts", "landing_policy.py"):
        return ""
    control = policy.parents[2]
    script = control / "scripts" / "lane_check.py"
    if not script.is_file():
        return ""
    proc = run(
        [sys.executable, "-I", str(script), "--diff-commits", str(repo.resolve()), base_sha, head_sha],
        cwd=control,
        capture=True,
        check=False,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode == 0:
        return ""
    blocked = [line for line in out.splitlines() if line.startswith("BLOCKED")]
    if not blocked:
        return ""
    return (
        f"{len(blocked)} combined-tree file(s) belong to a Codex/shared-owned lane "
        "(expected for a multi-agent batch; landing not gated on this):\n"
        + "\n".join(f"  {line}" for line in blocked[:12])
    )


def run_validations(
    *,
    repo: Path,
    base_sha: str,
    paths: list[str],
    skip_heavy: bool,
) -> list[ValidationResult]:
    """Run the queue's gating validators on the combined tree.

    ``skip_heavy`` (smoke mode) records the heavy backend/frontend lanes as
    ``skipped`` so a slow full validation does not block a dry-run smoke check;
    the manifest flags it. The docs/KB and CI-policy lanes are light enough and
    catch generated-artifact drift, so they always run.
    """
    # SECURITY: the blocker commands execute PR-controlled code (npm scripts,
    # backend/docs tooling) from the merged candidate tree. Use the queue's
    # token-stripped ``candidate_env()`` -- NOT the operator's full os.environ --
    # so a malicious ready-to-land PR cannot read/exfiltrate GH_TOKEN, AWS
    # credentials, demo creds, etc. during validation. This mirrors exactly what
    # the landing queue runs candidate validators with.
    env = landing_queue.candidate_env()
    # Set UNCONDITIONALLY to the scratch integration tree. Several blocker scripts
    # (backend blocker, frontend contract validation) prefer this var over cwd; an
    # inherited value from the operator/orchestrator shell (e.g. a prior landing
    # run) would otherwise make them validate a DIFFERENT checkout while we report
    # the scratch tree green. Pin it to ``repo``.
    env["LANDING_CANDIDATE_REPO_ROOT"] = str(repo)
    results: list[ValidationResult] = []
    # Lanes recorded as skipped in smoke mode (they install deps / run suites and
    # are slow or environment-dependent). `frontend source` runs npm ci + lint +
    # typecheck + the full unit suite, so it is skipped in smoke exactly like the
    # full `frontend blocker`; the light docs/KB and CI-policy lanes always run.
    heavy_lanes = {
        "backend blocker",
        "frontend blocker",
        "frontend source",
        "frontend generated-types",
    }
    for command, lane in validation_commands_for(paths):
        if skip_heavy and lane in heavy_lanes:
            results.append(
                ValidationResult(lane=lane, command=command, ok=True, output_tail="skipped (smoke)")
            )
            continue
        proc = run(["bash", "-lc", command], cwd=repo, capture=True, check=False, env=env)
        tail = "\n".join((proc.stdout or "").splitlines()[-25:])
        results.append(
            ValidationResult(lane=lane, command=command, ok=proc.returncode == 0, output_tail=tail)
        )
    return results


def first_failing_lane(results: list[ValidationResult]) -> ValidationResult | None:
    for result in results:
        if not result.ok:
            return result
    return None


def validation_failure_detail(result: ValidationResult) -> str:
    detail = f"removed during bisect; failing lane {result.lane}"
    tail = " | ".join(line.strip() for line in (result.output_tail or "").splitlines()[-6:] if line.strip())
    if tail:
        detail += f"; {tail[:700]}"
    return detail


# --------------------------------------------------------------------------- #
# Scratch worktree management.
# --------------------------------------------------------------------------- #
def make_scratch_worktree(*, repo_root: Path, base_sha: str, run_label: str) -> Path:
    scratch_root = repo_root / ".local-state" / "batch-land" / "worktrees"
    scratch_root.mkdir(parents=True, exist_ok=True)
    path = scratch_root / run_label
    if path.exists():
        git(["worktree", "remove", "--force", str(path)], cwd=repo_root, check=False)
    branch = f"batch-land/integration-{run_label}"
    git(["worktree", "add", "--detach", str(path), base_sha], cwd=repo_root)
    git(["checkout", "-B", branch, base_sha], cwd=path)
    return path


def make_candidate_worktree(*, repo_root: Path, candidate_sha: str, run_label: str) -> Path:
    scratch_root = repo_root / ".local-state" / "batch-land" / "worktrees"
    scratch_root.mkdir(parents=True, exist_ok=True)
    path = scratch_root / run_label
    if path.exists():
        git(["worktree", "remove", "--force", str(path)], cwd=repo_root, check=False)
    branch = f"batch-land/integration-{run_label}"
    git(["worktree", "add", "--detach", str(path), candidate_sha], cwd=repo_root)
    git(["checkout", "-B", branch, candidate_sha], cwd=path)
    return path


def remove_scratch_worktree(*, repo_root: Path, path: Path, delete_branch: bool = True) -> None:
    """Remove the scratch worktree and (by default) its local scratch branch.

    Deleting the local ``batch-land/integration-<label>`` branch keeps the main
    checkout's branch namespace clean. On the ``--apply`` path the branch has
    already been pushed, so ``origin`` retains the PR head; the local copy is
    disposable.
    """
    branch = f"batch-land/integration-{path.name}"
    git(["worktree", "remove", "--force", str(path)], cwd=repo_root, check=False)
    if delete_branch:
        git(["branch", "-D", branch], cwd=repo_root, check=False)


def resolve_candidate_ref(*, repo: Path, candidate_ref: str, expected_sha: str) -> str:
    """Resolve a pushed owner candidate ref and require the exact advertised SHA."""
    if not SHA_RE.match(expected_sha):
        raise BatchLandError(f"--candidate-sha must be a 40-hex commit SHA: {expected_sha!r}")

    fetched = git(["fetch", "--no-tags", "origin", candidate_ref], cwd=repo, check=False)
    if fetched.returncode == 0:
        actual = git(["rev-parse", "FETCH_HEAD^{commit}"], cwd=repo, capture=True).stdout.strip()
    else:
        resolved = git(
            ["rev-parse", f"{candidate_ref}^{{commit}}"],
            cwd=repo,
            capture=True,
            check=False,
        )
        if resolved.returncode != 0:
            raise BatchLandError(
                f"could not fetch or resolve candidate ref {candidate_ref!r}: "
                f"{(fetched.stderr or fetched.stdout or resolved.stderr or resolved.stdout or '').strip()}"
            )
        actual = resolved.stdout.strip()

    if actual != expected_sha:
        raise BatchLandError(
            f"candidate ref {candidate_ref!r} resolved to {actual}, expected {expected_sha}"
        )
    return actual


def _is_ancestor(*, repo: Path, ancestor: str, descendant: str) -> bool:
    return (
        git(["merge-base", "--is-ancestor", ancestor, descendant], cwd=repo, check=False).returncode
        == 0
    )


# --------------------------------------------------------------------------- #
# Manifest.
# --------------------------------------------------------------------------- #
def render_manifest(plan: BatchPlan, *, base_sha: str) -> str:
    now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = []
    lines.append(f"# batch-land run `{plan.run_label}`")
    lines.append("")
    lines.append(
        f"Collapses {len(plan.included)} `{plan.required_label}` PR(s) into one integration "
        "PR that drains them through a single trusted-queue slot."
    )
    lines.append("")
    lines.append(f"- Generated: {now}")
    lines.append(f"- Integration base (`origin/master`): `{base_sha}`")
    if plan.integration_sha:
        lines.append(f"- Integration head: `{plan.integration_sha}`")
    if plan.candidate_ref:
        lines.append(f"- Owner candidate ref: `{plan.candidate_ref}`")
    if plan.candidate_sha:
        lines.append(f"- Owner candidate SHA: `{plan.candidate_sha}`")
    lines.append(f"- Combined-tree validation: {'GREEN' if plan.green else 'NOT GREEN'}")
    lines.append("")

    lines.append("## Included PRs")
    lines.append("")
    if plan.included:
        lines.append("| PR | Title | Author |")
        lines.append("| -- | ----- | ------ |")
        for cand in plan.included:
            safe_title = cand.title.replace("|", "\\|")
            lines.append(f"| #{cand.number} | {safe_title} | @{cand.author} |")
    else:
        lines.append("_None._")
    lines.append("")

    lines.append("## Excluded PRs")
    lines.append("")
    if plan.excluded:
        lines.append("| PR | Title | Reason | Detail | Needs human |")
        lines.append("| -- | ----- | ------ | ------ | ----------- |")
        for exc in plan.excluded:
            safe_title = exc.title.replace("|", "\\|")
            safe_detail = (exc.detail or "").replace("|", "\\|").replace("\n", " ")
            flag = "yes" if exc.needs_human else ""
            lines.append(
                f"| #{exc.number} | {safe_title} | {exc.reason} | {safe_detail} | {flag} |"
            )
    else:
        lines.append("_None._")
    lines.append("")

    lines.append("## Combined-tree validation")
    lines.append("")
    if plan.validations:
        lines.append("| Lane | Result | Command |")
        lines.append("| ---- | ------ | ------- |")
        for result in plan.validations:
            status = "PASS" if result.ok else "FAIL"
            if result.output_tail == "skipped (smoke)":
                status = "SKIP"
            safe_cmd = result.command.replace("|", "\\|")
            lines.append(f"| {result.lane} | {status} | `{safe_cmd}` |")
        failing = first_failing_lane(plan.validations)
        if failing is not None and failing.output_tail:
            lines.append("")
            lines.append(f"### Failure tail ({failing.lane})")
            lines.append("")
            lines.append("```")
            lines.append(failing.output_tail)
            lines.append("```")
    else:
        lines.append("_Not run._")
    lines.append("")

    if plan.advisories:
        lines.append("## Advisories (non-gating)")
        lines.append("")
        for note in plan.advisories:
            lines.append("```")
            lines.append(note)
            lines.append("```")
        lines.append("")

    human_flags = [exc for exc in plan.excluded if exc.needs_human]
    if human_flags:
        lines.append("## Flagged for human review")
        lines.append("")
        for exc in human_flags:
            lines.append(f"- #{exc.number} {exc.title}: {exc.reason} ({exc.detail})")
        lines.append("")

    return "\n".join(lines) + "\n"


def write_manifest(plan: BatchPlan, *, base_sha: str) -> None:
    plan.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    plan.manifest_path.write_text(render_manifest(plan, base_sha=base_sha), encoding="utf-8")


def collapse_to_single_merge(*, repo: Path, base_sha: str, merged: list[Candidate]) -> str:
    """Rewrite HEAD as ONE merge commit: tree=current, parents=[base_sha, *heads].

    The combined working tree is already built (the per-PR ``--no-ff`` stack).
    We commit-tree that exact tree with ``base_sha`` as the FIRST parent and each
    merged PR head as an additional parent (so authorship/attribution and "what
    landed" are preserved), then reset the branch to it. The result is the
    queue's single-candidate shape: ``HEAD^1 == base_sha`` and ``HEAD^{tree}``
    unchanged, so the validated tree is identical but every ``HEAD^``-based
    validator now diffs the FULL combined change. Returns the new HEAD sha.
    """
    tree = git(["rev-parse", "HEAD^{tree}"], cwd=repo, capture=True).stdout.strip()
    numbers = " ".join(f"#{c.number}" for c in merged)
    body_lines = [f"batch-land: {len(merged)} PRs ({numbers})", ""]
    body_lines += [f"- PR #{c.number}: {c.title}".rstrip() for c in merged]
    message = "\n".join(body_lines) + "\n"
    parents: list[str] = ["-p", base_sha]
    for cand in merged:
        parents += ["-p", cand.head_sha]
    new_sha = git(
        ["commit-tree", tree, *parents, "-m", message], cwd=repo, capture=True
    ).stdout.strip()
    if not new_sha:  # pragma: no cover - defensive
        raise BatchLandError("commit-tree produced no sha while collapsing the batch")
    git(["reset", "--hard", new_sha], cwd=repo)
    return new_sha


def collapse_candidate_ref_to_single_merge(
    *,
    repo: Path,
    base_sha: str,
    included: list[Candidate],
    candidate_ref: str,
    candidate_sha: str,
) -> str:
    """Rewrite an owner-supplied candidate tree into the queue's merge shape.

    The tree stays byte-for-byte equal to ``candidate_sha^{tree}``, but the new
    commit has ``base_sha`` as first parent so existing queue validators diff the
    whole candidate. Source PR heads and the original candidate SHA are additional
    parents for provenance.
    """
    tree = git(["rev-parse", f"{candidate_sha}^{{tree}}"], cwd=repo, capture=True).stdout.strip()
    numbers = " ".join(f"#{c.number}" for c in included)
    body_lines = [
        f"batch-land candidate: {len(included)} PRs ({numbers})",
        "",
        f"Owner-Candidate-Ref: {candidate_ref}",
        f"Owner-Candidate-SHA: {candidate_sha}",
        "",
    ]
    body_lines += [f"- PR #{c.number}: {c.title} ({c.head_sha})".rstrip() for c in included]
    message = "\n".join(body_lines) + "\n"
    parents: list[str] = ["-p", base_sha]
    parent_shas = {base_sha}
    for cand in included:
        if cand.head_sha not in parent_shas:
            parents += ["-p", cand.head_sha]
            parent_shas.add(cand.head_sha)
    if candidate_sha not in parent_shas:
        parents += ["-p", candidate_sha]
    new_sha = git(
        ["commit-tree", tree, *parents, "-m", message], cwd=repo, capture=True
    ).stdout.strip()
    if not new_sha:  # pragma: no cover - defensive
        raise BatchLandError("commit-tree produced no sha while collapsing candidate ref")
    git(["reset", "--hard", new_sha], cwd=repo)
    return new_sha


# --------------------------------------------------------------------------- #
# Bisect-on-failure.
# --------------------------------------------------------------------------- #
def build_and_validate(
    *,
    repo_root: Path,
    base_sha: str,
    candidates: list[Candidate],
    run_label: str,
    skip_heavy: bool,
    max_merged: int | None = None,
    allow_doc_conflict_repair: bool = False,
) -> tuple[Path, list[Candidate], list[Exclusion], list[ValidationResult], str | None]:
    """Build the integration branch and validate the combined tree once.

    Returns ``(scratch_path, merged, conflict_exclusions, validations,
    integration_sha)``. ``integration_sha`` is None when nothing merged.
    ``max_merged`` (``--fill-to-max``) caps how many PRs merge (skipping
    conflicts to top up to the cap); ``None`` leaves merging uncapped.
    """
    scratch = make_scratch_worktree(repo_root=repo_root, base_sha=base_sha, run_label=run_label)
    merged, conflict_exc = merge_candidates(
        repo=scratch,
        candidates=candidates,
        max_merged=max_merged,
        allow_doc_conflict_repair=allow_doc_conflict_repair,
    )
    if not merged:
        return scratch, merged, conflict_exc, [], None
    _repair_paths, repair_failure = repair_generated_docs_artifacts(
        repo=scratch, base_sha=base_sha
    )
    # Collapse the per-PR merge stack into ONE merge commit whose FIRST PARENT is
    # base_sha. The queue validators (notably test_backend_ci_blocker.sh) compute
    # changed paths from HEAD^/HEAD^1, which is correct for the queue's single
    # candidate merge but, on a stack of merge commits, points at the previous
    # batch commit -- so they would diff only the LAST PR and report a false-green
    # tree. After this collapse HEAD^1 == base_sha, so every HEAD^-based validator
    # sees the FULL combined change (the queue's single-candidate shape).
    collapse_to_single_merge(repo=scratch, base_sha=base_sha, merged=merged)
    if repair_failure is not None:
        integration_sha = git(["rev-parse", "HEAD"], cwd=scratch, capture=True).stdout.strip()
        return scratch, merged, conflict_exc, [repair_failure], integration_sha
    paths = combined_changed_paths(repo=scratch, base_sha=base_sha)
    validations = run_validations(
        repo=scratch, base_sha=base_sha, paths=paths, skip_heavy=skip_heavy
    )
    integration_sha = git(["rev-parse", "HEAD"], cwd=scratch, capture=True).stdout.strip()
    return scratch, merged, conflict_exc, validations, integration_sha


def build_and_validate_candidate_ref(
    *,
    repo_root: Path,
    base_sha: str,
    candidates: list[Candidate],
    run_label: str,
    candidate_ref: str,
    candidate_sha: str,
    include_unsupported: bool,
    skip_heavy: bool,
) -> tuple[Path, list[Candidate], list[Exclusion], list[ValidationResult], str]:
    """Validate an owner-supplied candidate ref as the exact replacement tree."""
    actual_sha = resolve_candidate_ref(
        repo=repo_root, candidate_ref=candidate_ref, expected_sha=candidate_sha
    )
    scratch = make_candidate_worktree(
        repo_root=repo_root, candidate_sha=actual_sha, run_label=run_label
    )
    if not _is_ancestor(repo=scratch, ancestor=base_sha, descendant=actual_sha):
        remove_scratch_worktree(repo_root=repo_root, path=scratch)
        raise BatchLandError(
            f"candidate {candidate_ref!r} ({actual_sha[:12]}) is not based on current "
            f"origin/master {base_sha[:12]}; rebuild the candidate from current master"
        )

    exclusions: list[Exclusion] = []
    for cand in candidates:
        unavailable = ensure_candidate_head(repo=scratch, cand=cand)
        if unavailable:
            exclusions.append(Exclusion(cand.number, cand.title, "head unavailable", unavailable))
            continue
        unrepresented = candidate_source_representation_error(
            repo=scratch, base_sha=base_sha, candidate_sha=actual_sha, cand=cand
        )
        if unrepresented:
            exclusions.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "source changes absent from candidate",
                    unrepresented,
                    needs_human=True,
                )
            )
    if exclusions:
        remove_scratch_worktree(repo_root=repo_root, path=scratch)
        detail = "; ".join(f"#{e.number}: {e.detail}" for e in exclusions)
        raise BatchLandError(f"candidate source verification failed: {detail}")

    integration_sha = collapse_candidate_ref_to_single_merge(
        repo=scratch,
        base_sha=base_sha,
        included=candidates,
        candidate_ref=candidate_ref,
        candidate_sha=actual_sha,
    )
    paths = combined_changed_paths(repo=scratch, base_sha=base_sha)
    policy_error = candidate_combined_path_policy_error(
        repo=scratch, revision="HEAD", paths=paths, include_unsupported=include_unsupported
    )
    if policy_error:
        remove_scratch_worktree(repo_root=repo_root, path=scratch)
        raise BatchLandError(policy_error)
    validations = run_validations(
        repo=scratch, base_sha=base_sha, paths=paths, skip_heavy=skip_heavy
    )
    return scratch, candidates, [], validations, integration_sha


def bisect_to_green(
    *,
    repo_root: Path,
    base_sha: str,
    candidates: list[Candidate],
    run_label: str,
    skip_heavy: bool,
    max_rebuilds: int,
    max_merged: int | None = None,
    allow_doc_conflict_repair: bool = False,
) -> tuple[Path, list[Candidate], list[Exclusion], list[ValidationResult], str | None]:
    """Find the maximal candidate set whose combined tree is green.

    Strategy: GREEDY FORWARD CONSTRUCTION. Start from the full set; if it is
    already green, done (the common case -- one build). Otherwise rebuild from
    empty, adding candidates one at a time in FIFO order and KEEPING each only if
    the set stays green. A PR that turns the set red is dropped (reason
    ``broke combined validation``); every PR that does not is kept. This is
    correct for ANY number of independent breakers -- each breaker is dropped, no
    innocent PR is ever excluded -- in O(n) validating builds.

    Correctness rules (both autoreview-driven):
      * Exclusions are taken ONLY from the final accepted build, never from
        speculative trial builds, so a PR in the final ``merged`` set can never
        also appear in ``excluded``.
      * Multiple independent breakers are all dropped; the loop never returns a
        red plan while green PRs remain addable.
    """
    n = len(candidates)
    budget = max(max_rebuilds, 2 * n + 2)

    # Fast path: the whole set is already green. With ``--fill-to-max`` the
    # ``max_merged`` cap is applied HERE (merge_candidates tops up past conflicts
    # to the cap), so ``merged`` — and therefore ``addable`` below — is already
    # bounded by the cap; the forward-construction trials never exceed it.
    scratch, merged, conf_exc, validations, integration_sha = build_and_validate(
        repo_root=repo_root,
        base_sha=base_sha,
        candidates=candidates,
        run_label=run_label,
        skip_heavy=skip_heavy,
        max_merged=max_merged,
        allow_doc_conflict_repair=allow_doc_conflict_repair,
    )
    if not merged or first_failing_lane(validations) is None:
        merged_numbers = {m.number for m in merged}
        final_excl = [e for e in conf_exc if e.number not in merged_numbers]
        return scratch, merged, final_excl, validations, integration_sha

    # Forward construction: rebuild incrementally, keeping only PRs that stay green.
    if max_merged is not None:
        # --fill-to-max: forward-construct from the FULL eligible FIFO so a
        # VALIDATION-breaking candidate is skipped and LATER clean candidates top the
        # batch up to the cap -- not only the candidates from the capped first build
        # (which would underfill while clean deferred PRs remain available).
        addable = list(candidates)
    else:
        # Default: work from the candidates that actually merged in the full build
        # (conflict/head-unavailable PRs are already excluded with their own reasons).
        addable = [c for c in candidates if c.number in {m.number for m in merged}]
    # Preserve the FULL build's conflict/head-unavailable exclusions: those PRs are
    # not in `addable`, so they must still be surfaced in the manifest (else they
    # would be silently dropped -- neither included nor explained).
    initial_conf = list(conf_exc)
    broke: list[Exclusion] = []
    failing_lane = (first_failing_lane(validations) or ValidationResult("?", "", False)).lane
    accepted: list[Candidate] = []
    rebuilds = 0
    # The accepted-set build state (empty so far).
    remove_scratch_worktree(repo_root=repo_root, path=scratch)
    scratch = make_scratch_worktree(repo_root=repo_root, base_sha=base_sha, run_label=run_label)
    merged, validations, integration_sha = [], [], None
    last_conf: list[Exclusion] = []

    for cand in addable:
        if rebuilds >= budget:
            break
        if max_merged is not None and len(accepted) >= max_merged:
            # --fill-to-max cap reached: defer every remaining candidate (logged,
            # never silently dropped) instead of building past the cap.
            broke.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "deferred by --max",
                    f"over the {max_merged}-PR fill-to-max cap for this run",
                )
            )
            continue
        trial = accepted + [cand]
        rebuilds += 1
        remove_scratch_worktree(repo_root=repo_root, path=scratch)
        scr, mgd, conf, vals, sha = build_and_validate(
            repo_root=repo_root,
            base_sha=base_sha,
            candidates=trial,
            run_label=run_label,
            skip_heavy=skip_heavy,
            allow_doc_conflict_repair=allow_doc_conflict_repair,
        )
        scratch = scr
        cand_merged = cand.number in {m.number for m in mgd}
        mgd_numbers = {m.number for m in mgd}
        accepted_preserved = {a.number for a in accepted}.issubset(mgd_numbers)
        if cand_merged and accepted_preserved and first_failing_lane(vals) is None:
            # Keep it: this becomes the new accepted build.
            accepted = [c for c in trial if c.number in mgd_numbers]
            merged, validations, integration_sha, last_conf = mgd, vals, sha, conf
        else:
            # Adding `cand` broke validation (or it conflicted onto the accepted
            # set): drop it. Distinguish the reason.
            reason = (
                "broke combined validation"
                if cand_merged and accepted_preserved
                else "conflict"
            )
            failing = first_failing_lane(vals) or ValidationResult(failing_lane, "", False)
            detail = (
                validation_failure_detail(failing)
                if cand_merged and accepted_preserved
                else "conflicts with the accepted batch"
            )
            broke.append(Exclusion(cand.number, cand.title, reason, detail))

    # Final exclusions: the full build's conflict/head-unavailable drops + the
    # accepted build's conflict drops + forward-construction breakers. De-dup by
    # PR number (initial_conf and last_conf can overlap), and never list a PR that
    # ended up in `merged`.
    merged_numbers = {m.number for m in merged}
    final_excl = []
    seen: set[int] = set()
    for exc in initial_conf + last_conf + broke:
        if exc.number in merged_numbers or exc.number in seen:
            continue
        seen.add(exc.number)
        final_excl.append(exc)
    for cand in addable:
        if cand.number in merged_numbers or cand.number in seen:
            continue
        seen.add(cand.number)
        final_excl.append(
            Exclusion(
                cand.number,
                cand.title,
                "not in final green subset",
                "not retained by forward construction after conflict/validation probes",
            )
        )
    if merged and integration_sha:
        current_head = git(["rev-parse", "HEAD"], cwd=scratch, capture=True).stdout.strip()
        if current_head != integration_sha:
            git(["reset", "--hard", integration_sha], cwd=scratch)
    return scratch, merged, final_excl, validations, integration_sha


# --------------------------------------------------------------------------- #
# Apply path: push, open PR, label, reconcile.
# --------------------------------------------------------------------------- #
AGENT_METADATA_BLOCK = """\
- Agent: Claude Code
- Agent session id: {session_id}
- Agent session name: {session_name}
- Agent session source: {session_source}"""


def integration_pr_body(plan: BatchPlan, *, base_sha: str, agent_block: str) -> str:
    manifest = render_manifest(plan, base_sha=base_sha)
    numbers = " ".join(f"#{c.number}" for c in plan.included)
    footer = (
        "\n---\n\n"
        "This integration PR was assembled by the `batch-land` skill "
        f"(`.agents/skills/batch-land/`). It drains the listed `{plan.required_label}` PRs "
        "through a single trusted-queue slot. The combined tree was validated with "
        "the same lane validators the trusted Landing Queue runs.\n\n"
        f"Closes (on merge): {numbers}\n\n"
        f"{agent_block}\n"
    )
    return manifest + footer


def open_integration_pr(
    *,
    repo: Path,
    plan: BatchPlan,
    base_sha: str,
    branch: str,
    agent_block: str,
    label: str,
) -> int:
    numbers = " ".join(f"#{c.number}" for c in plan.included)
    title = f"batch-land: {len(plan.included)} PRs ({numbers})"
    body = integration_pr_body(plan, base_sha=base_sha, agent_block=agent_block)
    # Write the body to a real temp file. NOTE: ``repo`` is a linked worktree, so
    # ``repo/.git`` is a gitdir-POINTER FILE, not a directory -- writing under it
    # would raise NotADirectoryError. tempfile keeps us out of the work tree too.
    fd, body_path = tempfile.mkstemp(prefix="batch-land-pr-body-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        proc = run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                "master",
                "--head",
                branch,
                "--title",
                title,
                "--body-file",
                body_path,
            ],
            cwd=repo,
            capture=True,
        )
    finally:
        os.unlink(body_path)
    url = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else ""
    number = _pr_number_from_url(url)
    if number is None:
        raise BatchLandError(f"could not parse PR number from gh output: {url!r}")
    run(["gh", "pr", "edit", str(number), "--add-label", label], cwd=repo)
    return number


def _pr_number_from_url(url: str) -> int | None:
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _pr_has_label(repo: Path, number: int, label: str) -> bool:
    payload = gh_json(["pr", "view", str(number), "--json", "labels"], cwd=repo)
    if not isinstance(payload, dict):
        return False
    return any(
        isinstance(item, dict) and item.get("name") == label for item in payload.get("labels", [])
    )


def step_source_prs_out_of_queue(
    *, repo: Path, included: list[Candidate], label: str, run_label: str
) -> list[int]:
    """Remove ``label`` from each source PR so only the integration PR rides the queue.

    The Landing Queue is serialized. If the included PRs keep their own required
    queue label and queued runs, those runs would land one-by-one and
    race the integration PR -- defeating the drain. So we step every source PR
    out: remove the label (its pending run then no-ops) and leave a note. The
    source PRs are closed by ``reconcile_closed`` once the integration PR merges.
    (We remove the label rather than closing immediately so the source PRs stay
    open and recoverable.)

    Each removal is VERIFIED (re-read the labels); ``--remove-label`` failures are
    not swallowed. Returns the list of PR numbers that could NOT be stepped out,
    so the caller can surface them (a still-labeled source could race the
    integration PR). Called only AFTER the integration PR/commit exists, so a
    failure here is never an orphaning wedge.
    """
    failed: list[int] = []
    for cand in included:
        note = (
            f"batch-land run `{run_label}` is landing this PR as part of one "
            f"integration PR. Removing `{label}` so it steps out of the "
            "serialized queue; this PR will be closed when the integration PR merges."
        )
        run(["gh", "pr", "comment", str(cand.number), "--body", note], cwd=repo, check=False)
        removed = run(
            ["gh", "pr", "edit", str(cand.number), "--remove-label", label],
            cwd=repo,
            check=False,
            capture=True,
        )
        # Verify by re-reading: the label must be gone regardless of gh's exit.
        try:
            still_labeled = _pr_has_label(repo, cand.number, label)
        except BatchLandError:
            still_labeled = removed.returncode != 0
        if still_labeled:
            failed.append(cand.number)
    return failed


def reconcile_closed(*, repo: Path, plan: BatchPlan) -> None:
    if plan.integration_pr is None or plan.integration_sha is None:
        return
    for cand in plan.included:
        note = (
            f"Landed via batch-land #{plan.integration_pr} "
            f"({plan.integration_sha[:12]}). Closing the source PR."
        )
        run(["gh", "pr", "comment", str(cand.number), "--body", note], cwd=repo, check=False)
        run(["gh", "pr", "close", str(cand.number)], cwd=repo, check=False)


def reconcile_fastlane_sources(
    *, repo: Path, included: list[Candidate], merge_sha: str | None
) -> None:
    """Close the source PRs after a fast-lane batch landed them on ``master``.

    The fast-lane path pushes the integration commit straight to ``master`` and
    has NO integration PR for a later ``--reconcile-pr`` to reference, so it must
    close the sources here. Idempotent on already-closed PRs (best-effort
    comment+close; a re-run simply no-ops on a closed PR).
    """
    sha_suffix = f" ({merge_sha[:12]})" if merge_sha else ""
    for cand in included:
        note = f"Landed on master via batch-land fast-lane{sha_suffix}. Closing the source PR."
        run(["gh", "pr", "comment", str(cand.number), "--body", note], cwd=repo, check=False)
        run(["gh", "pr", "close", str(cand.number)], cwd=repo, check=False)


CLOSES_RE = re.compile(r"(?i)Closes \(on merge\):\s*([#\d\s]+)")


def parse_included_from_body(body: str) -> list[int]:
    """Extract the included source PR numbers from an integration PR body."""
    match = CLOSES_RE.search(body)
    if match is None:
        return []
    return [int(tok.lstrip("#")) for tok in match.group(1).split() if tok.lstrip("#").isdigit()]


def reconcile_integration_pr(*, repo: Path, integration_pr: int) -> tuple[list[int], str]:
    """Close the source PRs of a MERGED integration PR. Returns (closed, status).

    Idempotent: refuses unless the integration PR is merged; skips already-closed
    source PRs. Derives the source PRs from the integration PR body's
    ``Closes (on merge): #A #B ...`` line. This is the post-merge step 8 the apply
    path intentionally does NOT block on (batch-land never waits on a queue merge);
    the operator/orchestrator runs it once the integration PR lands.
    """
    payload = gh_json(
        ["pr", "view", str(integration_pr), "--json", "state,mergedAt,mergeCommit,body"],
        cwd=repo,
    )
    if not isinstance(payload, dict):
        raise BatchLandError(f"could not read integration PR #{integration_pr}")
    if str(payload.get("state") or "").upper() != "MERGED" and not payload.get("mergedAt"):
        return [], f"integration PR #{integration_pr} is not merged yet; nothing to reconcile"
    merge_commit = payload.get("mergeCommit")
    sha = ""
    if isinstance(merge_commit, dict):
        sha = str(merge_commit.get("oid") or "")
    sources = parse_included_from_body(str(payload.get("body") or ""))
    if not sources:
        return [], f"integration PR #{integration_pr} body lists no `Closes (on merge): ...` PRs"
    closed: list[int] = []
    for number in sources:
        view = gh_json(["pr", "view", str(number), "--json", "state"], cwd=repo)
        if isinstance(view, dict) and str(view.get("state") or "").upper() != "OPEN":
            continue  # already closed/merged -> idempotent skip
        note = (
            f"Landed via batch-land #{integration_pr}"
            + (f" ({sha[:12]})" if sha else "")
            + ". Closing the source PR."
        )
        run(["gh", "pr", "comment", str(number), "--body", note], cwd=repo, check=False)
        run(["gh", "pr", "close", str(number)], cwd=repo, check=False)
        closed.append(number)
    return closed, f"closed {len(closed)} source PR(s) for integration #{integration_pr}"


# --------------------------------------------------------------------------- #
# Output rendering.
# --------------------------------------------------------------------------- #
def render_summary(plan: BatchPlan, *, base_sha: str, mode: str) -> str:
    lines: list[str] = []
    lines.append(f"batch-land [{mode}] run {plan.run_label}")
    lines.append(f"base origin/master: {base_sha}")
    lines.append(f"included: {len(plan.included)}  excluded: {len(plan.excluded)}")
    if plan.included:
        lines.append("INCLUDED:")
        for cand in plan.included:
            lines.append(f"  + #{cand.number} {cand.title} (@{cand.author})")
    if plan.excluded:
        lines.append("EXCLUDED:")
        for exc in plan.excluded:
            flag = " [HUMAN]" if exc.needs_human else ""
            detail = f" -- {exc.detail}" if exc.detail else ""
            lines.append(f"  - #{exc.number} {exc.title}: {exc.reason}{detail}{flag}")
    if plan.validations:
        lines.append("VALIDATION (combined tree):")
        for result in plan.validations:
            status = "PASS" if result.ok else "FAIL"
            if result.output_tail == "skipped (smoke)":
                status = "SKIP"
            lines.append(f"  {status} {result.lane}")
        failing = first_failing_lane(plan.validations)
        if failing is not None and failing.output_tail:
            lines.append(f"  first failure ({failing.lane}):")
            for ln in failing.output_tail.splitlines()[-12:]:
                lines.append(f"    {ln}")
    if plan.advisories:
        lines.append("ADVISORIES (non-gating):")
        for note in plan.advisories:
            for ln in note.splitlines():
                lines.append(f"  {ln}")
    if plan.freshness.checked:
        fg = plan.freshness
        lines.append(f"FRESHNESS GATE: {fg.outcome} (master moved: {fg.moved})")
        if fg.dropped:
            lines.append("  dropped (already landed / conflict on fresh master): "
                         + ", ".join(f"#{n}" for n in fg.dropped))
        if fg.detail:
            lines.append(f"  {fg.detail}")
    lines.append(f"combined-tree green: {plan.green}")
    lines.append(f"manifest: {plan.manifest_path}")
    if plan.applied and plan.integration_pr is not None:
        lines.append(f"integration PR: #{plan.integration_pr}")
        lines.append(
            "next: land it via pr-landing, then reconcile the source PRs once it "
            f"merges:\n  batch_land.py --reconcile-pr {plan.integration_pr}"
        )
    elif plan.applied:
        lines.append("integration commit pushed to master via fast-lane")
    return "\n".join(lines)


def is_red_no_op(plan: BatchPlan, *, mode: str) -> bool:
    """True when an --apply run correctly landed NOTHING on a non-green tree.

    This is the healthy "cannot batch right now" outcome: ``bisect_to_green``
    found no green subset (every candidate broke / conflicted, or none were
    eligible), so batch-land opens no integration PR and the serial Landing Queue
    drains those PRs instead. It is NOT a failure -- callers (the scheduled
    drainer) treat it as a clean no-op (exit 0) so it does not storm-fail every
    fire. A genuine engine crash never reaches here: it raises BatchLandError and
    is reported as exit 1 with no JSON. Only meaningful in apply mode (dry-run is
    always a report).
    """
    return mode == "apply" and not plan.applied and not plan.green


def render_json(plan: BatchPlan, *, base_sha: str, mode: str) -> str:
    return json.dumps(
        {
            "mode": mode,
            "run_label": plan.run_label,
            "base_sha": base_sha,
            "integration_sha": plan.integration_sha,
            "candidate_ref": plan.candidate_ref,
            "candidate_sha": plan.candidate_sha,
            "green": plan.green,
            "applied": plan.applied,
            "red_no_op": is_red_no_op(plan, mode=mode),
            "integration_pr": plan.integration_pr,
            "manifest": str(plan.manifest_path),
            "included": [
                {"number": c.number, "title": c.title, "author": c.author} for c in plan.included
            ],
            "excluded": [
                {
                    "number": e.number,
                    "title": e.title,
                    "reason": e.reason,
                    "detail": e.detail,
                    "needs_human": e.needs_human,
                }
                for e in plan.excluded
            ],
            "validations": [
                {"lane": v.lane, "ok": v.ok, "command": v.command} for v in plan.validations
            ],
            "advisories": list(plan.advisories),
            "freshness_gate": {
                "checked": plan.freshness.checked,
                "moved": plan.freshness.moved,
                "outcome": plan.freshness.outcome,
                "live_sha": plan.freshness.live_sha,
                "dropped": list(plan.freshness.dropped),
                "refreshed_head": plan.freshness.refreshed_head,
                "detail": plan.freshness.detail,
            },
        },
        indent=2,
        sort_keys=True,
    )


# --------------------------------------------------------------------------- #
# Orchestration.
# --------------------------------------------------------------------------- #
def latest_master_sha(*, cwd: Path) -> str:
    proc = run(["git", "ls-remote", "origin", "master"], cwd=cwd, capture=True)
    first = (proc.stdout or "").splitlines()
    if not first:
        raise BatchLandError("git ls-remote origin master returned nothing")
    return first[0].split()[0]


def source_pr_is_landed(number: int, *, cwd: Path) -> bool:
    """True when source PR ``number`` is already merged/closed (no longer open).

    Used by the freshness gate when master moved: a source PR that merged into
    master meanwhile (e.g. a fast-lane push landing a PR that is inside this
    batch -- the witnessed 2026-07-05 failure) must be DROPPED from the batch, or
    re-merging its head duplicates a change already on the new base and the queue
    dispatch fails ``CONFLICT_REBASE_REQUIRED``.
    """
    payload = gh_json(["pr", "view", str(number), "--json", "state,mergedAt"], cwd=cwd)
    if not isinstance(payload, dict):  # pragma: no cover - gh contract
        return False
    state = str(payload.get("state") or "").upper()
    return bool(payload.get("mergedAt")) or state in {"MERGED", "CLOSED"}


def refresh_against_master(
    *,
    scratch: Path,
    repo_root: Path,
    plan: BatchPlan,
    base_sha: str,
    skip_heavy: bool,
) -> bool:
    """Pre-push freshness gate: re-check ``origin/master`` and refresh if it moved.

    Runs AFTER assembly/validation and IMMEDIATELY BEFORE the integration branch
    is pushed / the integration PR is opened. Rationale (witnessed 2026-07-05):
    a 10-PR integration was assembled over ~25 min on a base that went stale when
    a fast-lane push landed a PR that was INSIDE the batch; the queue dispatch
    then failed ``CONFLICT_REBASE_REQUIRED`` and the whole batch was rebuilt
    (~40 min burned). A local ``ls-remote`` re-check catches that in seconds.

    Returns ``True`` when the head is safe to push (master did not move, or the
    batch was cleanly rebuilt on the fresh tip) and ``False`` when the batch could
    NOT be settled on the new master (outcome ``freshness_gate_conflict``). The
    caller must NOT push on ``False`` -- it is a clean no-op reported via
    ``plan.freshness`` in the JSON, so the owner rebuilds; we never push a
    known-stale head. Records the decision on ``plan.freshness`` and updates
    ``plan.base_sha`` / ``plan.integration_sha`` when the batch is rebuilt.
    """
    live = latest_master_sha(cwd=repo_root)
    plan.freshness.checked = True
    plan.freshness.live_sha = live
    if live == base_sha:
        plan.freshness.moved = False
        plan.freshness.outcome = "not_moved"
        plan.freshness.refreshed_head = plan.integration_sha
        return True

    # Master moved since assembly. Make the new tip present locally, then rebuild
    # the integration on it from the already-merged sources.
    plan.freshness.moved = True
    fetched = git(["fetch", "-q", "--no-tags", "origin", live], cwd=scratch, check=False)
    if fetched.returncode != 0 or not _object_present(scratch, live):
        git(["fetch", "-q", "origin", "master:refs/remotes/origin/master"], cwd=scratch, check=False)
        if not _object_present(scratch, live):
            live = git(
                ["rev-parse", "refs/remotes/origin/master"], cwd=scratch, capture=True
            ).stdout.strip()
            plan.freshness.live_sha = live
        if not _object_present(scratch, live):
            plan.freshness.outcome = "freshness_gate_conflict"
            plan.freshness.detail = f"could not make new master SHA {live[:12]} present locally"
            return False

    # Drop any source whose changes are already contained in the new master
    # (merged/closed meanwhile -- e.g. landed by a fast-lane push). Re-checking PR
    # state is the authoritative signal; the subsequent rebuild also drops any
    # source whose head now conflicts against or is empty on the new base.
    dropped: list[int] = []
    survivors: list[Candidate] = []
    for cand in plan.included:
        if source_pr_is_landed(cand.number, cwd=repo_root):
            dropped.append(cand.number)
            plan.excluded.append(
                Exclusion(
                    cand.number,
                    cand.title,
                    "already landed",
                    f"merged/closed on master ({base_sha[:12]} -> {live[:12]}) during assembly; "
                    "dropped by freshness gate",
                )
            )
        else:
            survivors.append(cand)

    # Rebuild the integration on the NEW tip: reset the scratch branch to live
    # master and re-merge the surviving heads. ``merge_candidates`` excludes any
    # source that now conflicts against the fresh base (reason ``conflict``), which
    # IS the "drop the conflicting source and retry" behaviour -- no octopus-merge
    # reshaping, and the queue's ``HEAD^1 == base`` contract is preserved by the
    # re-collapse below.
    git(["reset", "--hard", live], cwd=scratch)
    remerged, remerge_excl = merge_candidates(repo=scratch, candidates=survivors)
    plan.excluded.extend(remerge_excl)
    dropped.extend(exc.number for exc in remerge_excl)
    plan.freshness.dropped = dropped

    if not remerged:
        # Nothing survives on the new base. Refuse to push a stale/empty head; the
        # owner rebuilds (or the serial queue drains what is left).
        plan.freshness.outcome = "freshness_gate_conflict"
        plan.freshness.detail = (
            f"no source survives on refreshed master {live[:12]}; "
            + (f"dropped #{', #'.join(str(n) for n in dropped)}" if dropped else "empty batch")
        )
        return False

    new_head = collapse_to_single_merge(repo=scratch, base_sha=live, merged=remerged)
    paths = combined_changed_paths(repo=scratch, base_sha=live)
    # Re-run only the light lanes (skip the heavy backend/frontend suites): the
    # tree already passed the full lane selection at assembly, and the queue
    # re-validates the combined tree on CI before it merges. ``skip_heavy`` here
    # keeps the gate cheap (seconds) while still catching generated-doc / CI-policy
    # drift introduced by the fresh master merge.
    revalidations = run_validations(repo=scratch, base_sha=live, paths=paths, skip_heavy=True)
    plan.included = remerged
    plan.validations = revalidations
    plan.integration_sha = new_head
    plan.base_sha = live
    plan.freshness.refreshed_head = new_head

    if not plan.green:
        # The fresh master merge broke a light lane (rare). Do not push; the owner
        # rebuilds. (Heavy-lane breakage would surface on CI for the integration PR;
        # this only guards the cheap local lanes we just re-ran.)
        plan.freshness.outcome = "freshness_gate_conflict"
        first = first_failing_lane(revalidations)
        plan.freshness.detail = "light lane failed after merging fresh master" + (
            f" ({first.lane})" if first is not None else ""
        )
        return False

    plan.freshness.outcome = "refreshed"
    plan.freshness.detail = (
        f"master moved {base_sha[:12]} -> {live[:12]}; rebuilt integration on new tip"
        + (f"; dropped #{', #'.join(str(n) for n in dropped)}" if dropped else "")
    )
    return True


def refresh_candidate_ref_freshness(
    *, repo_root: Path, plan: BatchPlan, base_sha: str
) -> bool:
    """Freshness gate for the owner-supplied ``--candidate-ref`` path.

    An owner-built candidate tree is not mechanically re-mergeable, so we do not
    rebuild it here. We only re-check the authoritative remote tip: if master did
    not move, return ``True`` (proceed); if it moved, return ``False``
    (``freshness_gate_conflict``) so the owner rebuilds the candidate on the fresh
    base -- never push a stale candidate head that the queue would reject as
    CONFLICT_REBASE_REQUIRED.
    """
    live = latest_master_sha(cwd=repo_root)
    plan.freshness.checked = True
    plan.freshness.live_sha = live
    if live == base_sha:
        plan.freshness.moved = False
        plan.freshness.outcome = "not_moved"
        plan.freshness.refreshed_head = plan.integration_sha
        return True
    plan.freshness.moved = True
    plan.freshness.outcome = "freshness_gate_conflict"
    plan.freshness.detail = (
        f"origin/master moved {base_sha[:12]} -> {live[:12]} since the candidate tree "
        "was built; rebuild the --candidate-ref on the new tip and rerun"
    )
    return False


def run_label_now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%d-%H%M%S")


def execute(args: argparse.Namespace) -> BatchPlan:
    repo_root = Path(args.repo_root).resolve()
    run_label = args.run_label or run_label_now()
    candidate_ref = getattr(args, "candidate_ref", "") or ""
    candidate_sha = getattr(args, "candidate_sha", "") or ""

    # Integrate off the authoritative current remote tip. Resolve the SHA FIRST
    # via ls-remote, then fetch THAT EXACT SHA so it is guaranteed present
    # locally. (A plain `fetch master` then a separate `ls-remote` races: on this
    # fast-moving master, master can advance between the two, leaving base_sha
    # absent and failing `git worktree add <base_sha>`.)
    base_sha = latest_master_sha(cwd=repo_root)
    fetched_base = git(["fetch", "-q", "--no-tags", "origin", base_sha], cwd=repo_root, check=False)
    if fetched_base.returncode != 0 or not _object_present(repo_root, base_sha):
        # Fallback for servers that reject fetch-by-SHA: fetch the branch and
        # re-pin to whatever tip we actually got (still a consistent base).
        git(["fetch", "-q", "origin", "master:refs/remotes/origin/master"], cwd=repo_root)
        if not _object_present(repo_root, base_sha):
            base_sha = git(
                ["rev-parse", "refs/remotes/origin/master"], cwd=repo_root, capture=True
            ).stdout.strip()
        if not _object_present(repo_root, base_sha):
            raise BatchLandError(f"could not make base master SHA {base_sha[:12]} present locally")

    # --fill-to-max changes WHERE the --max cap is applied. Normally select()
    # truncates to the first --max ELIGIBLE PRs and defers the rest; a conflict
    # later in merge then leaves the batch SHORT of --max. With --fill-to-max we
    # do NOT truncate at selection (pass max_count=None), select ALL eligible,
    # and cap the MERGED count downstream (merge_candidates skips conflicts and
    # stops at --max) so the batch tops up to --max clean PRs.
    select_max = None if args.fill_to_max else args.max
    included, pre_excl = select(
        cwd=repo_root,
        requested=args.prs,
        include_unsupported=args.include,
        max_count=select_max,
        required_label=args.required_label,
        allow_conflicting_sources=bool(candidate_ref)
        or bool(getattr(args, "allow_conflicting_sources", False)),
        exclude=getattr(args, "exclude", None),
    )

    manifest_path = repo_root / ".local-state" / "batch-land" / f"{run_label}.md"
    plan = BatchPlan(
        base_sha=base_sha,
        included=[],
        excluded=list(pre_excl),
        validations=[],
        integration_sha=None,
        run_label=run_label,
        manifest_path=manifest_path,
        required_label=args.required_label,
        candidate_ref=candidate_ref,
        candidate_sha=candidate_sha,
    )

    if not included:
        write_manifest(plan, base_sha=base_sha)
        return plan

    if candidate_ref:
        scratch, merged, build_excl, validations, integration_sha = build_and_validate_candidate_ref(
            repo_root=repo_root,
            base_sha=base_sha,
            candidates=included,
            run_label=run_label,
            candidate_ref=candidate_ref,
            candidate_sha=candidate_sha,
            include_unsupported=args.include,
            skip_heavy=args.skip_heavy,
        )
    else:
        owner_doc_repair = (
            bool(getattr(args, "allow_conflicting_sources", False))
            and args.required_label == "ready-for-agent"
        )
        scratch, merged, build_excl, validations, integration_sha = bisect_to_green(
            repo_root=repo_root,
            base_sha=base_sha,
            candidates=included,
            run_label=run_label,
            skip_heavy=args.skip_heavy,
            max_rebuilds=len(included),
            max_merged=args.max if args.fill_to_max else None,
            allow_doc_conflict_repair=owner_doc_repair,
        )
    plan.included = merged
    plan.excluded.extend(build_excl)
    plan.validations = validations
    plan.integration_sha = integration_sha
    # Lane-ownership is advisory only (multi-agent batches legitimately transport
    # Codex/shared-owned PRs); compute it on the final settled combined tree.
    if merged and integration_sha:
        note = lane_ownership_advisory(repo=scratch, base_sha=base_sha, head_sha=integration_sha)
        if note:
            plan.advisories.append(note)
    write_manifest(plan, base_sha=base_sha)

    if not args.apply:
        remove_scratch_worktree(repo_root=repo_root, path=scratch)
        return plan

    # --- apply path ---
    if not plan.green:
        # A non-green (or empty) combined tree is NOT an error -- it is the
        # healthy "cannot batch right now" outcome. `bisect_to_green` already
        # dropped every conflicting / validation-breaking PR; if NOTHING green
        # survives (all candidates broke the combined tree, or they interact
        # badly), the correct action is to land NOTHING and let the serial Landing
        # Queue drain those PRs one at a time. We must NOT raise here: raising
        # makes the scheduled drainer -- which fires on every queue completion --
        # exit nonzero on EVERY fire whenever the backlog's combined tree is red,
        # producing a failure STORM that red-flags every run and false-trips the
        # liveness watchdog (a red workflow conclusion reads as a stall).
        #
        # So return the (already-written) manifest plan as a CLEAN NO-OP:
        # applied=False, integration_pr=None. The caller distinguishes this
        # green-no-op from a genuine engine crash by the exit code: a no-op exits
        # 0 with a parseable JSON report whose `applied` is False and
        # `red_no_op` is True; a genuine error (git/gh failure) still raises
        # BatchLandError -> exit 1 with no JSON. See main()'s exit logic.
        remove_scratch_worktree(repo_root=repo_root, path=scratch)
        return plan

    branch = f"batch-land/integration-{run_label}"
    if args.fast_lane:
        agent_block = AGENT_METADATA_BLOCK.format(
            session_id=args.session_id,
            session_name=args.session_name,
            session_source=args.session_source,
        )
        # Fast lane lands the integration commit on master directly; its
        # master-moved check + push happen here. Only AFTER it succeeds do we step
        # the sources out -- by then they are already superseded by the merge, and
        # a pre-push failure never leaves them orphaned.
        _fast_lane_land(
            repo=scratch,
            plan=plan,
            base_sha=base_sha,
            agent_block=agent_block,
            fast_lane_reason=args.fast_lane_reason,
        )
    else:
        # PRE-DISPATCH FRESHNESS GATE: master moves often; a batch assembled over
        # many minutes can go stale (a fast-lane push may land a PR that is INSIDE
        # this batch -- witnessed 2026-07-05). Re-check the authoritative remote tip
        # and, if it moved, drop already-landed sources + rebuild on the fresh tip
        # BEFORE pushing, so the queue dispatch does not fail CONFLICT_REBASE_REQUIRED
        # on a stale base. Raises freshness_gate_conflict (no push) if it cannot
        # settle cleanly. Runs only on the PR/queue path; the fast lane above has its
        # own ff-only moved-master guard in _fast_lane_land.
        if candidate_ref:
            # An owner-supplied candidate tree cannot be mechanically re-merged, so
            # we only re-check the tip: if master moved, refuse (owner rebuilds the
            # candidate on the new base) rather than pushing a stale head.
            fresh_ok = refresh_candidate_ref_freshness(
                repo_root=repo_root, plan=plan, base_sha=base_sha
            )
        else:
            fresh_ok = refresh_against_master(
                scratch=scratch,
                repo_root=repo_root,
                plan=plan,
                base_sha=base_sha,
                skip_heavy=args.skip_heavy,
            )
        base_sha = plan.base_sha
        write_manifest(plan, base_sha=base_sha)
        if not fresh_ok:
            # freshness_gate_conflict: master moved and the batch could not be
            # settled on the fresh tip. Do NOT push a stale head -- this is a clean
            # no-op (applied=False) reported via plan.freshness in the JSON so the
            # owner rebuilds. Same non-raising contract as the red no-op above: the
            # scheduled drainer must not storm-fail on a stale-base fire.
            remove_scratch_worktree(repo_root=repo_root, path=scratch)
            return plan
        git(["push", "-u", "origin", branch], cwd=scratch)
        agent_block = AGENT_METADATA_BLOCK.format(
            session_id=args.session_id,
            session_name=args.session_name,
            session_source=args.session_source,
        )
        # Open + label the integration PR FIRST so a replacement is queued before
        # we touch the source PRs. If push/create/label fails, the sources still
        # carry their labels and queued runs -- nothing is orphaned.
        # Owner mode: the integration carries its OWN state label so
        # ready-for-agent means exactly "source waiting for owner intake"
        # (landing_queue.resolve_required_label accepts it queue-side).
        integration_label = (
            OWNER_INTEGRATION_LABEL if args.required_label == "ready-for-agent" else args.required_label
        )
        plan.integration_pr = open_integration_pr(
            repo=scratch,
            plan=plan,
            base_sha=base_sha,
            branch=branch,
            agent_block=agent_block,
            label=integration_label,
        )
        plan.applied = True

    # The integration PR / fast-lane commit now exists as the replacement. Step
    # the source PRs out of the serialized queue so their already-queued runs do
    # not land one-by-one ahead of (or racing) it. Failures are surfaced loudly
    # (a still-labeled source could race), but are NOT a wedge: the replacement
    # is already queued/landed.
    failed_steps = step_source_prs_out_of_queue(
        repo=repo_root,
        included=plan.included,
        label=args.required_label,
        run_label=run_label,
    )
    if failed_steps:
        plan.advisories.append(
            "WARNING: could not remove `"
            + args.required_label
            + "` from source PR(s) "
            + ", ".join(f"#{n}" for n in failed_steps)
            + "; they may still race the integration PR. Remove the label manually: "
            + " ".join(f"gh pr edit {n} --remove-label {args.required_label}" for n in failed_steps)
        )

    if args.fast_lane:
        # The integration commit is already on master, and there is NO integration
        # PR for a later `--reconcile-pr` to reference. So close the source PRs
        # right here (they are landed). The PR path defers this to `--reconcile-pr`
        # once the integration PR merges.
        reconcile_fastlane_sources(
            repo=repo_root, included=plan.included, merge_sha=plan.integration_sha
        )
    write_manifest(plan, base_sha=base_sha)
    # Remove the scratch worktree. Keep the local branch on the PR path (origin
    # holds the pushed head; the local branch is a harmless reference). The
    # fast-lane path already merged to master, so its local branch is disposable.
    remove_scratch_worktree(repo_root=repo_root, path=scratch, delete_branch=args.fast_lane)
    return plan


def _fast_lane_land(
    *,
    repo: Path,
    plan: BatchPlan,
    base_sha: str,
    agent_block: str,
    fast_lane_reason: str,
) -> None:
    """operator-approved fast lane: ff-only merge into master, no force.

    Before the push, stack a metadata-carrying commit on the integration tip so
    the commit that lands on ``master`` carries the repo-required audit footer
    (``Agent``/session id/name/source + ``Fast lane reason``). This footer cannot
    be added after the push without rewriting ``master`` history, so it must be
    on the pushed tip.

    Re-checks that ``origin/master`` has not moved off ``base_sha`` since we
    built the integration branch. If it moved, we refuse (the ff-only merge
    would not apply) and tell the operator to rerun; we never reset/rebase
    master to force it.
    """
    current = plan.integration_sha
    if current is None:  # pragma: no cover - guarded by caller
        raise BatchLandError("no integration head to fast-lane")
    if not fast_lane_reason:
        raise BatchLandError(
            "--fast-lane requires --fast-lane-reason for the required master audit trail"
        )
    live = latest_master_sha(cwd=repo)
    if live != base_sha:
        raise BatchLandError(
            f"origin/master moved ({base_sha[:12]} -> {live[:12]}) since the integration "
            "branch was built; ff-only fast-lane would not apply. Rerun batch-land to "
            "rebuild on the new tip."
        )
    numbers = " ".join(f"#{c.number}" for c in plan.included)
    audit_msg = (
        f"batch-land fast-lane: {len(plan.included)} PRs ({numbers})\n\n"
        f"Landed via batch-land (integration of {numbers}).\n\n"
        f"{agent_block}\n"
        f"- Fast lane reason: {fast_lane_reason}\n"
    )
    # Empty commit carrying the audit footer, on top of the validated tip. The
    # tree is unchanged, so the validated tree still lands.
    git(["commit", "--allow-empty", "-m", audit_msg], cwd=repo)
    audited = git(["rev-parse", "HEAD"], cwd=repo, capture=True).stdout.strip()
    # Push the audited integration commit straight to master as a fast-forward.
    git(["push", "origin", f"{audited}:refs/heads/master"], cwd=repo)
    plan.integration_sha = audited
    plan.applied = True
    plan.integration_pr = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch_land.py",
        description="Collapse a ready-to-land PR backlog into one validated integration PR.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Integrate + validate + write manifest locally; no push/PR (DEFAULT).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="After a green combined-tree validation, open the integration PR.",
    )
    mode.add_argument(
        "--reconcile-pr",
        type=int,
        default=None,
        help="Post-merge step: close the source PRs of an already-MERGED "
        "integration PR (derived from its `Closes (on merge): ...` body). Idempotent.",
    )
    parser.add_argument(
        "--prs",
        type=_parse_pr_list,
        default=None,
        help="Comma/space-separated PR numbers to consider instead of all ready-to-land.",
    )
    parser.add_argument(
        "--exclude",
        type=_parse_pr_list,
        default=None,
        help="Comma/space-separated PR numbers to EXCLUDE from this batch (e.g. the "
        "landing-lander's batch-cooldown set). The FIFO head/next race buffer is "
        "computed on the backlog AFTER removing these, so the next non-excluded PRs "
        "keep their margin. Excluded PRs are still landable by the serial queue.",
    )
    parser.add_argument(
        "--include",
        action="store_true",
        help="Include PRs whose paths are outside trusted-queue scope "
        "(still excludes sensitive paths).",
    )
    parser.add_argument(
        "--fast-lane",
        action="store_true",
        help="operator-approved ff-only merge to master (no force). Only with --apply; "
        "requires --fast-lane-reason.",
    )
    parser.add_argument(
        "--fast-lane-reason",
        default="",
        help="Reason recorded in the master audit footer (required with --fast-lane).",
    )
    parser.add_argument(
        "--max",
        type=int,
        default=None,
        help="Cap the batch at N PRs (oldest first); the rest are logged as deferred.",
    )
    parser.add_argument(
        "--fill-to-max",
        action="store_true",
        help="Fill the batch UP TO --max successfully-combined PRs: select ALL "
        "eligible and merge FIFO, skipping conflicts, stopping when the INCLUDED "
        "count reaches --max (vs the default, which truncates to the first --max "
        "eligible and can end SHORT when one conflicts). Off by default.",
    )
    parser.add_argument(
        "--allow-conflicting-sources",
        action="store_true",
        help="Owner-mode repair path: do not pre-exclude DIRTY/CONFLICTING PRs. "
        "Let the scratch integration merge try them, then exclude only the PRs "
        "that actually conflict, fail policy, or fail validation. Allowed only "
        "with --required-label ready-for-agent.",
    )
    parser.add_argument(
        "--candidate-ref",
        default="",
        help="Owner-built candidate ref to validate and open as the integration PR. "
        "Requires --candidate-sha and explicit --prs.",
    )
    parser.add_argument(
        "--candidate-sha",
        default="",
        help="Exact 40-hex SHA expected at --candidate-ref.",
    )
    parser.add_argument(
        "--skip-heavy",
        action="store_true",
        help="Skip the heavy backend/frontend lanes (docs/KB and CI-policy still run). "
        "On --dry-run this is smoke mode. On --apply it is the unifier path: the "
        "integration PR is opened WITHOUT a local heavy run and rides the serial "
        "queue, which validates the combined tree on CI before merge.",
    )
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--run-label", default=None)
    parser.add_argument("--required-label", default=READY_LABEL)
    parser.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    parser.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    parser.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of text.")
    return parser


def _parse_pr_list(value: str) -> list[int]:
    tokens = value.replace(",", " ").split()
    out: list[int] = []
    for token in tokens:
        token = token.lstrip("#")
        if not token.isdigit():
            raise argparse.ArgumentTypeError(f"not a PR number: {token!r}")
        out.append(int(token))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.reconcile_pr is not None:
        # Post-merge reconcile-only mode: close the source PRs of a merged
        # integration PR. No worktree, no validation.
        try:
            closed, status = reconcile_integration_pr(
                repo=Path(args.repo_root).resolve(), integration_pr=args.reconcile_pr
            )
        except BatchLandError as exc:
            print(f"batch-land error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"reconciled": closed, "status": status}, indent=2))
        else:
            print(status)
            for number in closed:
                print(f"  closed #{number}")
        return 0

    if args.fast_lane and not args.apply:
        parser.error("--fast-lane requires --apply")
    if args.fast_lane and not args.fast_lane_reason:
        parser.error("--fast-lane requires --fast-lane-reason for the required master audit footer")
    if args.fast_lane and args.skip_heavy:
        # CRITICAL: --skip-heavy is safe ONLY on the PR/queue apply path, where the
        # integration PR rides the serial Landing Queue and CI validates the combined
        # tree before it merges. The fast lane has NO such backstop -- it pushes the
        # integration commit DIRECTLY to master -- so skipping the heavy lanes there
        # would push an unvalidated tree to master. Forbid the combination.
        parser.error(
            "--skip-heavy cannot be combined with --fast-lane: the fast lane pushes "
            "directly to master with no CI backstop, so the heavy lanes must run. "
            "Use --apply --skip-heavy (PR/queue path, CI-validated) or drop --skip-heavy."
        )
    if bool(args.candidate_ref) != bool(args.candidate_sha):
        parser.error("--candidate-ref and --candidate-sha must be provided together")
    if args.candidate_ref and not args.prs:
        parser.error("--candidate-ref requires explicit --prs so source PR provenance is fixed")
    if args.candidate_ref and args.fast_lane:
        parser.error("--candidate-ref cannot use --fast-lane; open an integration PR for queue validation")
    if args.candidate_ref and args.fill_to_max:
        parser.error("--candidate-ref cannot use --fill-to-max; pass the exact --prs in the candidate")
    if args.allow_conflicting_sources and args.required_label != "ready-for-agent":
        parser.error("--allow-conflicting-sources is owner-only; use --required-label ready-for-agent")
    if args.candidate_sha and not SHA_RE.match(args.candidate_sha):
        parser.error("--candidate-sha must be a 40-hex commit SHA")
    # ``--apply --skip-heavy`` is the UNIFIER path (landing-lander ACTIVE mode):
    # combine the included set, open ONE integration PR, and step the source PRs
    # out of the queue WITHOUT running the heavy backend/frontend lanes on this
    # machine — the integration PR rides the SAME serial Landing Queue, which
    # validates the combined tree on CI before it merges. Docs/KB still runs
    # locally because generated source-card/index drift is common and cheap to
    # catch before opening a red integration PR. Previously ALL --apply
    # --skip-heavy was forbidden; it is now allowed for the PR/queue path only
    # (the --fast-lane combination is rejected just above).
    #
    # Every OTHER safety property is unchanged and still enforced by this same
    # apply path (verified, not asserted):
    #   * ff-only; NEVER force-push / reset / rebase master (push is a plain
    #     ``git push`` of the integration branch; only the queue lands master).
    #   * A tree that fails a NON-skipped lane still does NOT open a PR:
    #     ``--skip-heavy`` only marks the HEAVY lanes ok; docs/KB and CI-policy
    #     still run, and ``plan.green`` requires ``all(v.ok)``, so a red
    #     generated-doc or CI-policy lane keeps ``plan.green`` False -> red_no_op,
    #     no PR opened.
    #   * sensitive infra / production workflow paths are excluded by ``select()``.
    #   * the union/auto-resolve conflict handling in ``merge_candidates`` is
    #     untouched.
    if args.apply and not (args.session_id and args.session_name and args.session_source):
        parser.error(
            "--apply opens an agent-authored PR; provide --session-id, --session-name, "
            "and --session-source (or BATCH_LAND_SESSION_* env vars)"
        )

    # Keep STDOUT pure for the final machine-readable payload. `execute()` shells
    # out to git/gh: `landing_queue`'s helpers `print("+ <cmd>")` (Python-level
    # stdout) AND git writes "HEAD is now at ...", "Deleted branch ...", "Updating
    # files" to its OWN stdout, which is OS file descriptor 1 -- inherited by the
    # subprocess, NOT routed through `sys.stdout`. When this process runs with
    # `--json` and a parent (the scheduled `landing_batch_drainer`) captures its
    # stdout, that noise corrupts the JSON. So during the whole working phase we
    # redirect the OS-level fd 1 to fd 2 (covers BOTH python prints and inherited
    # subprocess stdout), then emit ONLY the final report to the saved real stdout.
    # CI merges stdout+stderr, so nothing is lost. `--json` is the parsed contract;
    # the human path can stay on plain stdout (no capture), but routing both the
    # same way keeps behavior uniform and the JSON contract bullet-proof.
    real_stdout_fd = os.dup(1)
    try:
        os.dup2(2, 1)  # fd 1 (stdout) -> fd 2 (stderr) for the working phase.
        try:
            plan = execute(args)
        except BatchLandError as exc:
            print(f"batch-land error: {exc}", file=sys.stderr)
            return 1
        finally:
            sys.stdout.flush()
            os.dup2(real_stdout_fd, 1)  # restore real stdout before emitting JSON.
    finally:
        os.close(real_stdout_fd)

    mode = "apply" if args.apply else "dry-run"
    output = (
        render_json(plan, base_sha=plan.base_sha, mode=mode)
        if args.json
        else render_summary(plan, base_sha=plan.base_sha, mode=mode)
    )
    print(output)
    # Exit code contract (apply mode):
    #   * landed an integration PR / fast-lane commit (applied=True) -> 0.
    #   * RED NO-OP: nothing landed because no green subset survived the bisect
    #     (or the backlog was empty) -> 0. This is the HEALTHY "cannot batch right
    #     now; serial queue takes over" outcome. Returning nonzero here was the
    #     failure-STORM bug: the scheduled drainer fires on every queue completion,
    #     so a red backlog made EVERY fire exit nonzero, red-flagging every run and
    #     false-tripping the liveness watchdog. The no-op is reported via the JSON
    #     `red_no_op`/`applied` fields, not via a failure exit.
    #   * A genuine engine error never reaches here: it raised BatchLandError above
    #     and already returned 1 (with no JSON). That is the ONLY nonzero apply exit.
    # Dry-run always returns 0 (it is a report).
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
