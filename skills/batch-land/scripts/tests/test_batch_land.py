#!/usr/bin/env python3
"""Unit tests for the ``batch-land`` engine.

Runnable two ways:
  * ``pytest .agents/skills/batch-land/scripts/tests/test_batch_land.py``
  * ``python3 .agents/skills/batch-land/scripts/tests/test_batch_land.py`` (no
    pytest dependency; a tiny self-runner executes every ``test_*`` function).

The selection/exclusion rules are exercised with synthetic ``Candidate`` objects
(``gh`` mocked away). Conflict-exclusion and bisect run against REAL temporary
git repositories so the merge + ``.gitattributes`` auto-resolve behaviour is the
genuine git behaviour, not a stub. Validation is injected so the bisect logic is
tested without paying real backend/frontend blockers.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SKILL_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_SCRIPTS))

_spec = importlib.util.spec_from_file_location("batch_land", SKILL_SCRIPTS / "batch_land.py")
assert _spec and _spec.loader
bl = importlib.util.module_from_spec(_spec)
sys.modules["batch_land"] = bl
_spec.loader.exec_module(bl)

import landing_state  # noqa: E402

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


# --------------------------------------------------------------------------- #
# Helpers: synthetic PRs + real temp git repos.
# --------------------------------------------------------------------------- #
def make_pr(
    number: int,
    *,
    files: tuple[str, ...] = ("backend/app/foo.py",),
    labels: frozenset[str] = frozenset({"ready-to-land"}),
    state: str = "OPEN",
    base: str = "master",
    draft: bool = False,
    cross_repo: bool = False,
    checks: tuple[dict, ...] = (),
    head_ref_name: str | None = None,
) -> landing_state.PullRequest:
    return landing_state.PullRequest(
        number=number,
        state=state,
        base_ref_name=base,
        base_ref_oid="0" * 40,
        body="",
        head_ref_name=head_ref_name or f"feat/{number}",
        head_ref_oid=f"{number:040x}",
        is_cross_repository=cross_repo,
        is_draft=draft,
        mergeable="MERGEABLE",
        merge_state_status="CLEAN",
        review_decision="",
        labels=labels,
        files=files,
        status_check_rollup=checks,
    )


def make_candidate(
    number: int,
    *,
    title: str = "t",
    author: str = "a",
    created_at: str = "2026-01-01T00:00:00Z",
    **kw,
) -> bl.Candidate:
    pr = make_pr(number, **kw)
    return bl.Candidate(
        number=number,
        title=title,
        author=author,
        created_at=created_at,
        head_sha=pr.head_ref_oid,
        pr=pr,
    )


def green_backend_checks() -> tuple[dict, ...]:
    """Status rollup where both backend blocker checks pass."""
    return (
        {
            "workflowName": "Backend CI",
            "name": "quality",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
        {
            "workflowName": "Backend CI",
            "name": "V1 pipeline golden (PR, required)",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
    )


def git(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=check, capture_output=True, text=True
    )


def write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def init_origin(root: Path, *, gitattributes: str | None = None) -> str:
    """Create a base 'origin' repo with a master branch. Returns base SHA."""
    git(["init", "-q", "-b", "master", "."], root)
    git(["config", "user.name", "t"], root)
    git(["config", "user.email", "t@example.com"], root)
    git(["config", "core.hooksPath", "/dev/null"], root)
    write(root, "backend/seed.py", "value = 0\n")
    if gitattributes is not None:
        write(root, ".gitattributes", gitattributes)
        # Register the keep-generated driver to a deterministic 'take ours' so
        # auto-resolve produces a clean tree in the test (mirrors the real driver
        # contract: a single valid regenerated side, no conflict markers).
        git(["config", "merge.keep-generated.driver", "true"], root)
    git(["add", "-A"], root)
    git(["commit", "-q", "-m", "base"], root)
    # A bare `origin` so `ensure_candidate_head`'s `git fetch origin pull/<n>/head`
    # works against a real remote (the head-freshness gate fails closed otherwise).
    origin = root.parent / (root.name + ".origin.git")
    git(["init", "-q", "--bare", str(origin)], root.parent)
    git(["remote", "add", "origin", str(origin)], root)
    git(["push", "-q", "origin", "master"], root)
    return git(["rev-parse", "HEAD"], root).stdout.strip()


def branch_commit(root: Path, base: str, branch: str, rel: str, content: str, msg: str) -> str:
    """Create a branch off base with a single file change. Returns head SHA.

    Also publishes the head as ``refs/pull/<N>/head`` on ``origin`` (N inferred
    from a ``bN`` branch name) so ``ensure_candidate_head`` can fetch+verify it,
    matching how candidate heads are real PR heads in production.
    """
    git(["checkout", "-q", "-B", branch, base], root)
    write(root, rel, content)
    git(["add", "-A"], root)
    git(["commit", "-q", "-m", msg], root)
    head = git(["rev-parse", "HEAD"], root).stdout.strip()
    # Branches are named bN in these tests; publish pull/N/head so the fetch path
    # resolves. (A candidate's PR number matches the bN index in each test.)
    if branch.startswith("b") and branch[1:].isdigit():
        git(["push", "-q", "origin", f"{branch}:refs/pull/{branch[1:]}/head"], root, check=False)
    git(["checkout", "-q", base], root)
    return head


# --------------------------------------------------------------------------- #
# Selection / exclusion rules.
# --------------------------------------------------------------------------- #
def test_select_includes_green_in_scope_pr(monkeypatch):
    # #100 sits past the FIFO head/next (1, 2), so it is eligible.
    cand = make_candidate(100, checks=green_backend_checks())
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 100], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[100], include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [100]
    assert excluded == []


def test_select_excludes_queue_head_and_next(monkeypatch):
    cands = [make_candidate(n, checks=green_backend_checks()) for n in (10, 11, 12)]
    _patch_selection(monkeypatch, candidates=cands, fifo=[10, 11, 12], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=None
    )
    # 10 (head) and 11 (next) are protected; only 12 lands.
    assert [c.number for c in included] == [12]
    reasons = {e.number: e.reason for e in excluded}
    assert reasons[10].startswith("protected")
    assert reasons[11].startswith("protected")


def test_select_owner_mode_ready_for_agent_has_no_fifo_buffer(monkeypatch):
    labels = frozenset({"ready-for-agent"})
    cands = [
        make_candidate(n, labels=labels, checks=green_backend_checks()) for n in (10, 11, 12)
    ]
    by_number = {c.number: c for c in cands}
    requested_labels: list[str] = []

    def fake_list_ready(*, cwd, label=bl.READY_LABEL):
        requested_labels.append(label)
        return [10, 11, 12]

    monkeypatch.setattr(bl, "list_ready_pr_numbers", fake_list_ready)
    monkeypatch.setattr(bl, "load_candidate", lambda number, cwd: by_number[number])
    monkeypatch.setattr(bl, "merging_queue_pr_numbers", lambda cwd: (set(), True))
    monkeypatch.setattr(bl, "ready_label_authorization_error", lambda number, label, *, cwd: None)

    included, excluded = bl.select(
        cwd=Path("."),
        requested=None,
        include_unsupported=False,
        max_count=None,
        required_label="ready-for-agent",
    )
    assert [c.number for c in included] == [10, 11, 12]
    assert excluded == []
    assert requested_labels == ["ready-for-agent"]


def test_select_owner_mode_still_protects_merging_now_pr(monkeypatch):
    labels = frozenset({"ready-for-agent"})
    cands = [make_candidate(n, labels=labels, checks=green_backend_checks()) for n in (20, 21)]
    by_number = {c.number: c for c in cands}

    monkeypatch.setattr(bl, "list_ready_pr_numbers", lambda *, cwd, label=bl.READY_LABEL: [20, 21])
    monkeypatch.setattr(bl, "load_candidate", lambda number, cwd: by_number[number])
    monkeypatch.setattr(bl, "merging_queue_pr_numbers", lambda cwd: ({20}, True))
    monkeypatch.setattr(bl, "ready_label_authorization_error", lambda number, label, *, cwd: None)

    included, excluded = bl.select(
        cwd=Path("."),
        requested=None,
        include_unsupported=False,
        max_count=None,
        required_label="ready-for-agent",
    )
    assert [c.number for c in included] == [21]
    assert {e.number for e in excluded} == {20}
    assert "merging it now" in excluded[0].detail


def test_select_exclude_skips_set_and_buffers_remaining(monkeypatch):
    # ready FIFO = [1,2,3,4,5]; exclude {1,2} (the drain's batch-cooldown set). The
    # head/next race buffer must be computed on the REMAINING FIFO -> protect 3,4 and
    # batch 5. (Without the post-exclude buffer, 1,2 would absorb the buffer and 3,4
    # would be batched right as the serial queue reaches them -> race.)
    cands = [make_candidate(n, checks=green_backend_checks()) for n in (1, 2, 3, 4, 5)]
    _patch_selection(monkeypatch, candidates=cands, fifo=[1, 2, 3, 4, 5], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=None, exclude={1, 2}
    )
    assert [c.number for c in included] == [5], [c.number for c in included]
    reasons = {e.number: e.reason for e in excluded}
    assert reasons.get(1) == "batch cooldown" and reasons.get(2) == "batch cooldown", reasons
    assert reasons.get(3, "").startswith("protected"), reasons
    assert reasons.get(4, "").startswith("protected"), reasons
    # CONTRACT: the "batch cooldown" reason string and its serial-floor detail are
    # the exact signal the landing-lander uses (landing_lander._is_cooldown_drop) to
    # recognize a TRANSIENT local backoff and keep the source on `ready-for-agent`
    # (never route it to `repair-requested`). Renaming this reason would silently
    # re-break the 2026-07-05 innocent-source-deferral incident, so pin it here.
    details = {e.number: e.detail for e in excluded}
    assert "serial floor" in details.get(1, ""), details
    assert "a recent batch of it failed" in details.get(1, ""), details


def test_select_excludes_merging_now_pr(monkeypatch):
    # FIFO head/next = 20,21 (buffer); PR 22 is being MERGED right now.
    cands = [make_candidate(n, checks=green_backend_checks()) for n in (20, 21, 22)]
    _patch_selection(monkeypatch, candidates=cands, fifo=[20, 21, 22], active={22})
    included, excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=None
    )
    assert included == []
    assert {e.number for e in excluded} == {20, 21, 22}
    assert any(e.number == 22 and "merging it now" in e.detail for e in excluded)


def test_select_does_not_protect_pending_only_pr(monkeypatch):
    # (a) A PR whose ONLY queue run is pending/queued (active={}) is BATCHABLE.
    # The default path loads the whole fifo backlog as candidates, so the FIFO
    # head/next buffer (28, 29) is excluded; PR 30 (behind a pending run only)
    # is NOT protected and batches.
    cands = [make_candidate(n, checks=green_backend_checks()) for n in (28, 29, 30)]
    _patch_selection(monkeypatch, candidates=cands, fifo=[28, 29, 30], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [30]
    # Only the FIFO buffer is excluded -- the pending run did not protect 30.
    assert {e.number for e in excluded} == {28, 29}
    assert all(e.reason == "protected: in-flight queue work" for e in excluded)


def test_select_stale_pending_run_protects_nothing_live(monkeypatch):
    # (c) A stale pending run for an already-merged PR (#999, not in the open
    # backlog) must not protect any live candidate. active={} models "nothing
    # in_progress"; #999 is simply absent from the open ready-to-land set.
    cands = [make_candidate(n, checks=green_backend_checks()) for n in (40, 41, 42)]
    _patch_selection(monkeypatch, candidates=cands, fifo=[40, 41, 42], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=None
    )
    # Only the FIFO head+next buffer (40,41) is protected; 42 batches.
    assert [c.number for c in included] == [42]
    assert {e.number for e in excluded} == {40, 41}


def test_select_excludes_sensitive_and_flags_human(monkeypatch):
    cand = make_candidate(
        30, files=(".github/workflows/backend-deploy.yml",), checks=green_backend_checks()
    )
    # Pad the fifo with two earlier protected PRs so 30 is past head/next.
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 30], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[30], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "sensitive path"
    assert exc.needs_human is True


def test_select_allows_db_migration_when_checks_green(monkeypatch):
    cand = make_candidate(
        31, files=("backend/migrations/versions/0123_add_col.py",), checks=green_backend_checks()
    )
    monkeypatch.setattr(
        bl, "destructive_migration_paths_for_candidate", lambda *, cwd, cand: ([], [], None)
    )
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 31], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[31], include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [31]
    assert excluded == []


def test_select_excludes_destructive_db_migration_and_flags_human(monkeypatch):
    cand = make_candidate(
        32, files=("backend/alembic/versions/0123_drop_col.py",), checks=green_backend_checks()
    )
    monkeypatch.setattr(
        bl,
        "destructive_migration_paths_for_candidate",
        lambda *, cwd, cand: (["backend/alembic/versions/0123_drop_col.py (op.drop_)"], [], None),
    )
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 32], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[32], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "destructive migration"
    assert exc.needs_human is True


def test_select_excludes_uninspectable_db_migration_and_flags_human(monkeypatch):
    cand = make_candidate(
        33, files=("backend/alembic/versions/0123_unknown.py",), checks=green_backend_checks()
    )
    monkeypatch.setattr(
        bl,
        "destructive_migration_paths_for_candidate",
        lambda *, cwd, cand: ([], [], "could not fetch PR head; cannot verify current head"),
    )
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 33], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[33], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "migration inspection unavailable"
    assert exc.needs_human is True


def test_destructive_marker_ignores_downgrade_only_drop():
    text = """
def upgrade() -> None:
    op.create_table("safe_table")

def downgrade() -> None:
    op.drop_table("safe_table")
"""
    assert bl._destructive_marker_in_migration_text(text) is None


def test_destructive_marker_detects_upgrade_drop():
    text = """
def upgrade() -> None:
    op.drop_column("accounts", "legacy_flag")

def downgrade() -> None:
    op.add_column("accounts", sa.Column("legacy_flag", sa.Boolean()))
"""
    assert bl._destructive_marker_in_migration_text(text) == "op.drop_column"


def test_destructive_marker_allows_paired_index_rebuild():
    text = """
def upgrade() -> None:
    op.drop_index("uq_context_footprint_daily_rollup_scope", table_name=_ROLLUP_TABLE)
    op.create_index(
        "uq_context_footprint_daily_rollup_scope",
        _ROLLUP_TABLE,
        ["user_id", "repository_hash", "bucket_date"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )

def downgrade() -> None:
    op.drop_index("uq_context_footprint_daily_rollup_scope", table_name=_ROLLUP_TABLE)
"""
    assert bl._destructive_marker_in_migration_text(text) is None


def test_destructive_marker_detects_unpaired_index_drop():
    text = """
def upgrade() -> None:
    op.drop_index("uq_context_footprint_daily_rollup_scope", table_name=_ROLLUP_TABLE)
    op.create_index(
        "ix_context_footprint_daily_rollups_repository_hash",
        _ROLLUP_TABLE,
        ["repository_hash"],
        unique=False,
    )

def downgrade() -> None:
    pass
"""
    assert bl._destructive_marker_in_migration_text(text) == "op.drop_index"


def test_destructive_marker_allows_paired_unique_constraint_rebuild():
    text = """
def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="unique")
    op.create_unique_constraint(_CONSTRAINT, _TABLE, [*_OLD_COLUMNS, "valid_from"])

def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="unique")
"""
    assert bl._destructive_marker_in_migration_text(text) is None


def test_destructive_marker_detects_unpaired_constraint_drop():
    text = """
def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="foreignkey")
    op.create_unique_constraint(_CONSTRAINT, _TABLE, [*_OLD_COLUMNS, "valid_from"])

def downgrade() -> None:
    pass
"""
    assert bl._destructive_marker_in_migration_text(text) == "op.drop_constraint"


def test_destructive_marker_detects_batch_op_drop():
    text = """
def upgrade() -> None:
    with op.batch_alter_table("accounts") as batch_op:
        batch_op.drop_column("legacy_flag")

def downgrade() -> None:
    pass
"""
    assert bl._destructive_marker_in_migration_text(text) == "batch_op.drop_column"


def test_destructive_marker_detects_raw_delete_after_paired_rebuild():
    text = """
def upgrade() -> None:
    op.drop_index("uq_context_footprint_daily_rollup_scope", table_name=_ROLLUP_TABLE)
    op.create_index(
        "uq_context_footprint_daily_rollup_scope",
        _ROLLUP_TABLE,
        ["user_id", "repository_hash", "bucket_date"],
        unique=True,
    )
    op.execute("delete from context_footprint_daily_rollups")

def downgrade() -> None:
    pass
"""
    assert bl._destructive_marker_in_migration_text(text) == "delete from"


def test_select_excludes_out_of_scope_unless_include(monkeypatch):
    # evals/ path is outside trusted-queue prefixes and is not sensitive.
    cand = make_candidate(40, files=("evals/harness/x.py",), checks=())
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 40], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[40], include_unsupported=False, max_count=None
    )
    assert included == []
    assert excluded[0].reason == "outside trusted-queue scope"

    # With --include, the same PR is no longer scope-excluded (no required checks
    # expected for an evals-only diff, so it passes the check gate).
    included2, excluded2 = bl.select(
        cwd=Path("."), requested=[40], include_unsupported=True, max_count=None
    )
    assert [c.number for c in included2] == [40]
    assert excluded2 == []


def test_select_includes_macos_app_paths(monkeypatch):
    # tools/desktop-app is trusted-queue allowlisted (the operator approved the
    # widening 2026-07-02): macOS app code batches WITHOUT --include.
    cand = make_candidate(
        42, files=("tools/desktop-app/Sources/DesktopApp/App/x.swift",), checks=()
    )
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 42], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[42], include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [42], f"excluded: {[(e.number, e.reason) for e in excluded]}"
    assert excluded == []


def test_select_allows_direct_effort_html(monkeypatch):
    cand = make_candidate(
        41,
        files=("docs/efforts/context-intelligence-northstar.html",),
        checks=(
            {
                "workflowName": "Docs KB CI",
                "name": "docs-kb",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
        ),
    )
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 41], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[41], include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [41]
    assert excluded == []


def test_select_explicit_prs_require_ready_label(monkeypatch):
    # --prs cannot batch a PR that lacks ready-to-land (autoreview P1 trust gate).
    no_label = make_candidate(
        55, labels=frozenset({"some-other-label"}), checks=green_backend_checks()
    )
    _patch_selection(monkeypatch, candidates=[no_label], fifo=[1, 2, 55], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[55], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "missing `ready-to-land` label"


def test_select_excludes_existing_integration_pr(monkeypatch):
    integration = make_candidate(
        56,
        labels=frozenset({"ready-for-agent"}),
        checks=green_backend_checks(),
        head_ref_name="batch-land/integration-20260701-143812",
    )
    _patch_selection(monkeypatch, candidates=[integration], fifo=[1, 2, 56], active=set())
    included, excluded = bl.select(
        cwd=Path("."),
        requested=[56],
        include_unsupported=False,
        max_count=None,
        required_label="ready-for-agent",
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "existing integration PR"


def test_select_excludes_blocked_review_pr(monkeypatch):
    # A PR the queue itself would not land (BLOCKED branch protection / review)
    # must not be folded into a batch and relabeled.
    pr = landing_state.PullRequest(
        number=57,
        state="OPEN",
        base_ref_name="master",
        base_ref_oid="0" * 40,
        body="",
        head_ref_name="f/57",
        head_ref_oid=f"{57:040x}",
        is_cross_repository=False,
        is_draft=False,
        mergeable="MERGEABLE",
        merge_state_status="BLOCKED",
        review_decision="REVIEW_REQUIRED",
        labels=frozenset({"ready-to-land"}),
        files=("backend/app/foo.py",),
        status_check_rollup=green_backend_checks(),
    )
    cand = bl.Candidate(57, "blocked", "a", "2026-01-01T00:00:00Z", pr.head_ref_oid, pr)
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 57], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[57], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "blocked by review/branch protection"
    assert exc.needs_human is True


def test_select_excludes_agent_pr_missing_metadata(monkeypatch):
    # An agent-authored PR (claude/ branch) with no session metadata in the body
    # is one the queue would refuse -> must be excluded, not folded in.
    pr = landing_state.PullRequest(
        number=59,
        state="OPEN",
        base_ref_name="master",
        base_ref_oid="0" * 40,
        body="",
        head_ref_name="claude/feature",
        head_ref_oid=f"{59:040x}",
        is_cross_repository=False,
        is_draft=False,
        mergeable="MERGEABLE",
        merge_state_status="CLEAN",
        review_decision="",
        labels=frozenset({"ready-to-land"}),
        files=("backend/app/foo.py",),
        status_check_rollup=green_backend_checks(),
    )
    cand = bl.Candidate(59, "agent pr", "a", "2026-01-01T00:00:00Z", pr.head_ref_oid, pr)
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 59], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[59], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "missing agent metadata"
    assert exc.needs_human is True


def test_select_includes_agent_pr_with_metadata(monkeypatch):
    # Same agent PR but WITH full session metadata in the body -> eligible.
    body = (
        "- Agent: Claude Code\n- Agent session id: "
        "00000000-0000-4000-8000-000000000001\n- Agent session name: x\n"
        "- Agent session source: local transcript\n"
    )
    pr = landing_state.PullRequest(
        number=60,
        state="OPEN",
        base_ref_name="master",
        base_ref_oid="0" * 40,
        body=body,
        head_ref_name="claude/feature",
        head_ref_oid=f"{60:040x}",
        is_cross_repository=False,
        is_draft=False,
        mergeable="MERGEABLE",
        merge_state_status="CLEAN",
        review_decision="",
        labels=frozenset({"ready-to-land"}),
        files=("backend/app/foo.py",),
        status_check_rollup=green_backend_checks(),
    )
    cand = bl.Candidate(60, "agent pr", "a", "2026-01-01T00:00:00Z", pr.head_ref_oid, pr)
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 60], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[60], include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [60]
    assert excluded == []


def test_select_excludes_conflicting_pr(monkeypatch):
    pr = landing_state.PullRequest(
        number=58,
        state="OPEN",
        base_ref_name="master",
        base_ref_oid="0" * 40,
        body="",
        head_ref_name="f/58",
        head_ref_oid=f"{58:040x}",
        is_cross_repository=False,
        is_draft=False,
        mergeable="CONFLICTING",
        merge_state_status="DIRTY",
        review_decision="",
        labels=frozenset({"ready-to-land"}),
        files=("backend/app/foo.py",),
        status_check_rollup=green_backend_checks(),
    )
    cand = bl.Candidate(58, "dirty", "a", "2026-01-01T00:00:00Z", pr.head_ref_oid, pr)
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 58], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[58], include_unsupported=False, max_count=None
    )
    assert included == []
    assert excluded[0].reason == "conflicts with master"


def test_select_candidate_mode_allows_conflicting_pr(monkeypatch):
    pr = landing_state.PullRequest(
        number=59,
        state="OPEN",
        base_ref_name="master",
        base_ref_oid="0" * 40,
        body="",
        head_ref_name="f/59",
        head_ref_oid=f"{59:040x}",
        is_cross_repository=False,
        is_draft=False,
        mergeable="CONFLICTING",
        merge_state_status="DIRTY",
        review_decision="",
        labels=frozenset({"ready-to-land"}),
        files=("backend/app/foo.py",),
        status_check_rollup=green_backend_checks(),
    )
    cand = bl.Candidate(59, "dirty but repaired", "a", "2026-01-01T00:00:00Z", pr.head_ref_oid, pr)
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 59], active=set())
    included, excluded = bl.select(
        cwd=Path("."),
        requested=[59],
        include_unsupported=False,
        max_count=None,
        allow_conflicting_sources=True,
    )
    assert [c.number for c in included] == [59]
    assert excluded == []


def test_select_excludes_unauthorized_stale_label(monkeypatch):
    # A PR whose ready-to-land label is unauthorized/stale (queue would refuse)
    # must be excluded, not batched.
    cand = make_candidate(61, checks=green_backend_checks())
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 61], active=set())
    # Override the default-authorized stub for #61 only.
    monkeypatch.setattr(
        bl,
        "ready_label_authorization_error",
        lambda number, label, *, cwd: ("label applied by non-writer" if number == 61 else None),
    )
    included, excluded = bl.select(
        cwd=Path("."), requested=[61], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "unauthorized/stale label"
    assert exc.needs_human is True


def test_ready_label_authorization_error_wraps_systemexit(monkeypatch):
    # The queue's verify_ready_label_actor raises SystemExit; we convert it.
    def boom(number, label, *, cwd):
        raise SystemExit(f"Refusing to land PR #{number}: label {label!r} was applied by 'x'")

    monkeypatch.setattr(bl.landing_queue, "verify_ready_label_actor", boom)
    err = bl.ready_label_authorization_error(7, "ready-to-land", cwd=Path("."))
    assert err is not None and "applied by" in err
    assert "Refusing to land" not in err  # prefix trimmed


def test_ready_label_authorization_error_none_when_ok(monkeypatch):
    monkeypatch.setattr(
        bl.landing_queue, "verify_ready_label_actor", lambda number, label, *, cwd: None
    )
    assert bl.ready_label_authorization_error(7, "ready-to-land", cwd=Path(".")) is None


def test_ready_label_authorization_error_handles_gh_api_failure(monkeypatch):
    # The queue helper raises subprocess.CalledProcessError on a gh api failure;
    # we must fail-CLOSED per PR (return a reason), not let it abort the batch.
    import subprocess as _sp

    def boom(number, label, *, cwd):
        raise _sp.CalledProcessError(returncode=1, cmd=["gh", "api"])

    monkeypatch.setattr(bl.landing_queue, "verify_ready_label_actor", boom)
    err = bl.ready_label_authorization_error(7, "ready-to-land", cwd=Path("."))
    assert err is not None and "gh api failed" in err


def test_select_excludes_human_hold_label(monkeypatch):
    cand = make_candidate(
        50, labels=frozenset({"ready-to-land", "hold"}), checks=green_backend_checks()
    )
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 50], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[50], include_unsupported=False, max_count=None
    )
    assert included == []
    (exc,) = excluded
    assert exc.reason == "human-hold label"
    assert exc.needs_human is True


def test_select_excludes_nongreen_checks(monkeypatch):
    failing = (
        {
            "workflowName": "Backend CI",
            "name": "quality",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
        },
        {
            "workflowName": "Backend CI",
            "name": "V1 pipeline golden (PR, required)",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
    )
    cand = make_candidate(60, checks=failing)
    _patch_selection(monkeypatch, candidates=[cand], fifo=[1, 2, 60], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[60], include_unsupported=False, max_count=None
    )
    assert included == []
    assert excluded[0].reason == "non-green required check"
    assert "concluded FAILURE" in excluded[0].detail


def test_select_excludes_draft_and_cross_repo(monkeypatch):
    drafts = make_candidate(70, draft=True, checks=green_backend_checks())
    xrepo = make_candidate(71, cross_repo=True, checks=green_backend_checks())
    _patch_selection(monkeypatch, candidates=[drafts, xrepo], fifo=[1, 2, 70, 71], active=set())
    included, excluded = bl.select(
        cwd=Path("."), requested=[70, 71], include_unsupported=False, max_count=None
    )
    assert included == []
    reasons = {e.number: e.reason for e in excluded}
    assert reasons[70] == "draft"
    assert reasons[71] == "cross-repository PR"


def test_select_max_truncation_is_logged_not_silent(monkeypatch):
    cands = [make_candidate(n, checks=green_backend_checks()) for n in (80, 81, 82, 83)]
    _patch_selection(monkeypatch, candidates=cands, fifo=[80, 81, 82, 83], active=set())
    # head/next removes 80,81 -> 82,83 eligible; --max 1 keeps 82, defers 83.
    included, excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=1
    )
    assert [c.number for c in included] == [82]
    deferred = [e for e in excluded if e.reason == "deferred by --max"]
    assert [e.number for e in deferred] == [83]


def test_select_fifo_ordering_oldest_first(monkeypatch):
    # createdAt out of order; selection must order oldest-first.
    a = make_candidate(90, created_at="2026-01-03T00:00:00Z", checks=green_backend_checks())
    b = make_candidate(91, created_at="2026-01-01T00:00:00Z", checks=green_backend_checks())
    c = make_candidate(92, created_at="2026-01-02T00:00:00Z", checks=green_backend_checks())
    # fifo backlog (already sorted by the gh stub) protects the two oldest: 91, 92.
    _patch_selection(monkeypatch, candidates=[a, b, c], fifo=[91, 92, 90], active=set())
    included, _excluded = bl.select(
        cwd=Path("."), requested=None, include_unsupported=False, max_count=None
    )
    assert [c.number for c in included] == [90]


# --------------------------------------------------------------------------- #
# Conflict-exclusion (real git).
# --------------------------------------------------------------------------- #
def test_merge_clean_candidates_all_merge():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        # Build an integration branch off base and merge both.
        git(["checkout", "-q", "-B", "integration", base], root)
        c1 = make_candidate(1, title="add a")
        c2 = make_candidate(2, title="add b")
        c1 = bl.Candidate(1, "add a", "x", "2026-01-01T00:00:00Z", h1, c1.pr)
        c2 = bl.Candidate(2, "add b", "x", "2026-01-01T00:00:00Z", h2, c2.pr)
        merged, excluded = bl.merge_candidates(repo=root, candidates=[c1, c2])
        assert [c.number for c in merged] == [1, 2]
        assert excluded == []
        # Two merge commits with the batch-land message.
        log = git(["log", "--oneline", f"{base}..HEAD"], root).stdout
        assert "batch-land: PR #1 -- add a" in log
        assert "batch-land: PR #2 -- add b" in log


def test_merge_missing_head_is_head_unavailable_not_conflict():
    # A candidate whose PR ref cannot be fetched (no pull/7/head published) must
    # be excluded as `head unavailable`, NOT silently mis-labeled `conflict`.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)  # origin exists, but no refs/pull/7/head
        git(["checkout", "-q", "-B", "integration", base], root)
        ghost = "0" * 39 + "1"  # a SHA that does not exist locally
        cand = bl.Candidate(7, "ghost", "x", "2026-01-01T00:00:00Z", ghost, make_pr(7))
        merged, excluded = bl.merge_candidates(repo=root, candidates=[cand])
        assert merged == []
        assert [e.number for e in excluded] == [7]
        assert excluded[0].reason == "head unavailable"
        # The repo is left clean (no dangling merge state).
        assert git(["diff", "--name-only", "--diff-filter=U"], root).stdout.strip() == ""


def test_ensure_candidate_head_present_returns_none():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        git(["checkout", "-q", "-B", "integration", base], root)
        cand = bl.Candidate(1, "add a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        # b1 publishes pull/1/head; fetch succeeds and FETCH_HEAD == h1 -> None.
        assert bl.ensure_candidate_head(repo=root, cand=cand) is None


def _setup_repo_with_pull_ref(tmp: Path, pr_number: int):
    """A work repo + a bare `origin` exposing refs/pull/<n>/head. Returns (work, head)."""
    seed = tmp / "seed"
    seed.mkdir()
    base = init_origin(seed)  # also creates origin (seed.origin.git) + pushes master
    origin = seed.parent / (seed.name + ".origin.git")
    # PR head = a commit on top of base; publish it as refs/pull/<n>/head.
    head = branch_commit(seed, base, "prbr", "backend/x.py", "x = 1\n", "pr work")
    git(["push", "-q", "origin", f"prbr:refs/pull/{pr_number}/head"], seed)
    work = tmp / "work"
    # --no-local + --single-branch: a real (non-hardlinked) clone of master only,
    # so refs/pull/* objects are genuinely ABSENT until ensure_candidate_head
    # fetches them (a default local clone shares the object store via alternates).
    git(
        [
            "clone",
            "-q",
            "--no-local",
            "--single-branch",
            "--branch",
            "master",
            str(origin),
            str(work),
        ],
        tmp,
    )
    git(["checkout", "-q", "-B", "integration", "origin/master"], work)
    return work, head


def test_ensure_candidate_head_fetches_when_absent():
    # Head not present locally, but fetchable via pull/<n>/head -> returns None.
    with tempfile.TemporaryDirectory() as tmp:
        work, head = _setup_repo_with_pull_ref(Path(tmp), 42)
        assert bl._object_present(work, head) is False  # not yet local
        cand = bl.Candidate(42, "pr", "x", "2026-01-01T00:00:00Z", head, make_pr(42))
        assert bl.ensure_candidate_head(repo=work, cand=cand) is None
        assert bl._object_present(work, head) is True  # fetched in


def test_ensure_candidate_head_detects_moved_head():
    # The PR's CURRENT head (FETCH_HEAD) differs from the selected SHA -> head moved.
    with tempfile.TemporaryDirectory() as tmp:
        work, current_head = _setup_repo_with_pull_ref(Path(tmp), 43)
        stale = "0" * 39 + "2"  # the SHA we "selected" earlier, now superseded
        cand = bl.Candidate(43, "pr", "x", "2026-01-01T00:00:00Z", stale, make_pr(43))
        reason = bl.ensure_candidate_head(repo=work, cand=cand)
        assert reason is not None and reason.startswith("PR head moved")


def test_merge_real_conflict_is_excluded_not_fatal():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        # Two branches edit the SAME line of seed.py differently -> hard conflict.
        h1 = branch_commit(root, base, "b1", "backend/seed.py", "value = 1\n", "set 1")
        h2 = branch_commit(root, base, "b2", "backend/seed.py", "value = 2\n", "set 2")
        h3 = branch_commit(root, base, "b3", "backend/other.py", "ok = 1\n", "add other")
        git(["checkout", "-q", "-B", "integration", base], root)
        cands = [
            bl.Candidate(1, "set 1", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "set 2", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "add other", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
        ]
        merged, excluded = bl.merge_candidates(repo=root, candidates=cands)
        # #1 merges, #2 conflicts (excluded), #3 still merges cleanly afterward.
        assert [c.number for c in merged] == [1, 3]
        assert [e.number for e in excluded] == [2]
        assert excluded[0].reason == "conflict"
        # Tree is clean (the aborted merge left no markers).
        assert git(["diff", "--name-only", "--diff-filter=U"], root).stdout.strip() == ""


def _twelve_cands_with_conflicts(root: Path, base: str, conflict_idx: set[int]):
    """12 candidates off `base`. Those in `conflict_idx` edit the SAME seed.py line
    that candidate #1 also edits (so they hard-conflict once #1 is in the batch);
    every other candidate touches its own unique file (always clean). Returns the
    candidate list in FIFO order #1..#12."""
    cands = []
    for n in range(1, 13):
        if n == 1:
            head = branch_commit(root, base, "b1", "backend/seed.py", "value = 1\n", "edit seed 1")
        elif n in conflict_idx:
            head = branch_commit(
                root, base, f"b{n}", "backend/seed.py", f"value = {n}\n", f"edit seed {n}"
            )
        else:
            head = branch_commit(root, base, f"b{n}", f"backend/f{n}.py", f"x = {n}\n", f"add f{n}")
        cands.append(bl.Candidate(n, f"pr{n}", "x", "2026-01-01T00:00:00Z", head, make_pr(n)))
    return cands


def test_fill_to_max_tops_up_past_conflicts_to_cap():
    # 12 eligible; #3 and #5 conflict (edit seed.py's line that #1 also edits).
    # --fill-to-max with max_merged=10 must INCLUDE 10 clean PRs -- topping up PAST
    # the two conflicts -- not stop short. (The clean set is exactly
    # {1,2,4,6,7,8,9,10,11,12} = 10, so all ten merge; #3 and #5 are conflict
    # exclusions and nothing is deferred.)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        cands = _twelve_cands_with_conflicts(root, base, conflict_idx={3, 5})
        git(["checkout", "-q", "-B", "integration", base], root)
        merged, excluded = bl.merge_candidates(repo=root, candidates=cands, max_merged=10)
        assert [c.number for c in merged] == [1, 2, 4, 6, 7, 8, 9, 10, 11, 12]
        assert len(merged) == 10  # filled to the cap despite the 2 conflicts in between
        conflicts = [e.number for e in excluded if e.reason == "conflict"]
        assert conflicts == [3, 5]
        assert [e.number for e in excluded if e.reason == "deferred by --max"] == []
        assert git(["diff", "--name-only", "--diff-filter=U"], root).stdout.strip() == ""


def test_fill_to_max_defers_clean_prs_beyond_cap():
    # Same 12 with #3,#5 conflicting (10 clean), but cap at 8: the first 8 CLEAN PRs
    # merge (topping past #3,#5), and the 2 clean PRs reached after the cap filled
    # are recorded as `deferred by --max` -- never silently dropped.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        cands = _twelve_cands_with_conflicts(root, base, conflict_idx={3, 5})
        git(["checkout", "-q", "-B", "integration", base], root)
        merged, excluded = bl.merge_candidates(repo=root, candidates=cands, max_merged=8)
        assert [c.number for c in merged] == [1, 2, 4, 6, 7, 8, 9, 10]
        assert len(merged) == 8
        deferred = sorted(e.number for e in excluded if e.reason == "deferred by --max")
        assert deferred == [11, 12]  # the clean PRs past the filled cap, logged


def test_no_fill_to_max_default_unchanged():
    # WITHOUT the cap (max_merged=None, the default), behavior is byte-identical to
    # before: clean PRs merge, conflicting ones are excluded, nothing is deferred.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        cands = _twelve_cands_with_conflicts(root, base, conflict_idx={3, 5})
        git(["checkout", "-q", "-B", "integration", base], root)
        merged, excluded = bl.merge_candidates(repo=root, candidates=cands)
        assert [c.number for c in merged] == [1, 2, 4, 6, 7, 8, 9, 10, 11, 12]
        assert [e.number for e in excluded if e.reason == "conflict"] == [3, 5]
        assert [e.number for e in excluded if e.reason == "deferred by --max"] == []


def test_fill_to_max_tops_up_past_validation_breaker(monkeypatch):
    # --fill-to-max must top up past a VALIDATION-breaking candidate using a LATER
    # candidate the cap initially deferred -- not only the candidates from the capped
    # first build. 4 PRs, cap 3, PR #2 breaks validation -> the batch tops up to
    # [1, 3, 4] (pulls #4 in past #2), NOT [1, 3] (underfilled).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        h4 = branch_commit(root, base, "b4", "backend/d.py", "d = 1\n", "add d")
        cands = [
            bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "b", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
            bl.Candidate(4, "d", "x", "2026-01-01T00:00:00Z", h4, make_pr(4)),
        ]

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            tree = git(["ls-tree", "-r", "--name-only", "HEAD"], repo).stdout
            ok = "backend/b.py" not in tree.split()  # #2 is the validation breaker
            return [
                bl.ValidationResult(
                    lane="backend blocker", command="x", ok=ok, output_tail="" if ok else "boom"
                )
            ]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=4,
            max_merged=3,
        )
        assert [c.number for c in merged] == [1, 3, 4]  # topped up past #2 with #4
        assert all(v.ok for v in validations)
        dropped = [e.number for e in excl if e.reason == "broke combined validation"]
        assert dropped == [2]
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_merge_generated_union_conflict_auto_resolves():
    attrs = "docs/ai/kb/sources/indexes/by-foo.md merge=union\n"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root, gitattributes=attrs)
        write(root, "docs/ai/kb/sources/indexes/by-foo.md", "- base\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "seed index"], root)
        base = git(["rev-parse", "HEAD"], root).stdout.strip()
        # Two branches append different bullets to the union-attributed index.
        h1 = branch_commit(
            root, base, "b1", "docs/ai/kb/sources/indexes/by-foo.md", "- base\n- one\n", "add one"
        )
        h2 = branch_commit(
            root, base, "b2", "docs/ai/kb/sources/indexes/by-foo.md", "- base\n- two\n", "add two"
        )
        git(["checkout", "-q", "-B", "integration", base], root)
        c1 = bl.Candidate(1, "add one", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        c2 = bl.Candidate(2, "add two", "x", "2026-01-01T00:00:00Z", h2, make_pr(2))
        merged, excluded = bl.merge_candidates(repo=root, candidates=[c1, c2])
        # union driver merges both without markers -> both included.
        assert [c.number for c in merged] == [1, 2]
        assert excluded == []
        content = (root / "docs/ai/kb/sources/indexes/by-foo.md").read_text()
        assert "one" in content and "two" in content


def test_merge_rerere_staged_resolution_is_committed():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        git(["config", "rerere.enabled", "true"], root)
        git(["config", "rerere.autoupdate", "true"], root)
        write(root, "docs/ai/kb/sources/card.md", "base\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "seed card"], root)
        base = git(["rev-parse", "HEAD"], root).stdout.strip()
        h1 = branch_commit(
            root, base, "b1", "docs/ai/kb/sources/card.md", "one\n", "one"
        )
        h2 = branch_commit(
            root, base, "b2", "docs/ai/kb/sources/card.md", "two\n", "two"
        )

        git(["checkout", "-q", "-B", "integration", base], root)
        git(["merge", "--no-ff", "--no-edit", "-m", "merge one", h1], root)
        head_after_one = git(["rev-parse", "HEAD"], root).stdout.strip()
        # Teach rerere the desired generated-doc resolution once.
        first = git(["merge", "--no-ff", "--no-edit", "-m", "merge two", h2], root, check=False)
        assert first.returncode != 0
        write(root, "docs/ai/kb/sources/card.md", "one\ntwo\n")
        git(["add", "docs/ai/kb/sources/card.md"], root)
        git(["commit", "-q", "-m", "record rerere"], root)

        git(["reset", "--hard", head_after_one], root)
        c2 = bl.Candidate(2, "two", "x", "2026-01-01T00:00:00Z", h2, make_pr(2))
        merged, excluded = bl.merge_candidates(
            repo=root, candidates=[c2], allow_doc_conflict_repair=True
        )

        assert [c.number for c in merged] == [2]
        assert excluded == []
        assert (root / "docs/ai/kb/sources/card.md").read_text() == "one\ntwo\n"


def test_merge_rerere_staged_code_resolution_is_excluded():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        git(["config", "rerere.enabled", "true"], root)
        git(["config", "rerere.autoupdate", "true"], root)
        h1 = branch_commit(root, base, "b1", "backend/seed.py", "value = 1\n", "one")
        h2 = branch_commit(root, base, "b2", "backend/seed.py", "value = 2\n", "two")

        git(["checkout", "-q", "-B", "integration", base], root)
        git(["merge", "--no-ff", "--no-edit", "-m", "merge one", h1], root)
        head_after_one = git(["rev-parse", "HEAD"], root).stdout.strip()
        first = git(["merge", "--no-ff", "--no-edit", "-m", "merge two", h2], root, check=False)
        assert first.returncode != 0
        write(root, "backend/seed.py", "value = 12\n")
        git(["add", "backend/seed.py"], root)
        git(["commit", "-q", "-m", "record rerere"], root)

        git(["reset", "--hard", head_after_one], root)
        c2 = bl.Candidate(2, "two", "x", "2026-01-01T00:00:00Z", h2, make_pr(2))
        merged, excluded = bl.merge_candidates(
            repo=root, candidates=[c2], allow_doc_conflict_repair=True
        )

        assert merged == []
        assert [e.number for e in excluded] == [2]
        assert excluded[0].reason == "conflict"
        assert "rerere staged unsupported paths: backend/seed.py" in excluded[0].detail
        assert (root / "backend/seed.py").read_text() == "value = 1\n"


def test_merge_owner_doc_conflict_union_resolves_current_efforts():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        write(
            root,
            "docs/efforts/current-efforts.html",
            "<section>\n<ul>\n<li>Base</li>\n</ul>\n</section>\n",
        )
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "seed effort board"], root)
        base = git(["rev-parse", "HEAD"], root).stdout.strip()
        h1 = branch_commit(
            root,
            base,
            "b1",
            "docs/efforts/current-efforts.html",
            "<section>\n<ul>\n<li>Base</li>\n<li>Owner update</li>\n</ul>\n</section>\n",
            "owner update",
        )
        h2 = branch_commit(
            root,
            base,
            "b2",
            "docs/efforts/current-efforts.html",
            "<section>\n<ul>\n<li>Base</li>\n<li>Source update</li>\n</ul>\n</section>\n",
            "source update",
        )
        git(["checkout", "-q", "-B", "integration", base], root)
        c1 = bl.Candidate(1, "owner update", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        c2 = bl.Candidate(2, "source update", "x", "2026-01-01T00:00:00Z", h2, make_pr(2))
        merged, excluded = bl.merge_candidates(
            repo=root,
            candidates=[c1, c2],
            allow_doc_conflict_repair=True,
        )
        assert [c.number for c in merged] == [1, 2]
        assert excluded == []
        content = (root / "docs/efforts/current-efforts.html").read_text()
        assert "Owner update" in content
        assert "Source update" in content
        assert "<<<<<<<" not in content


def test_merge_owner_doc_conflict_excluded_without_owner_repair():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        write(root, "docs/efforts/current-efforts.html", "status: base\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "seed effort board"], root)
        base = git(["rev-parse", "HEAD"], root).stdout.strip()
        h1 = branch_commit(
            root, base, "b1", "docs/efforts/current-efforts.html", "status: one\n", "one"
        )
        h2 = branch_commit(
            root, base, "b2", "docs/efforts/current-efforts.html", "status: two\n", "two"
        )
        git(["checkout", "-q", "-B", "integration", base], root)
        c1 = bl.Candidate(1, "one", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        c2 = bl.Candidate(2, "two", "x", "2026-01-01T00:00:00Z", h2, make_pr(2))
        merged, excluded = bl.merge_candidates(repo=root, candidates=[c1, c2])
        assert [c.number for c in merged] == [1]
        assert [e.number for e in excluded] == [2]
        assert excluded[0].reason == "conflict"


def test_owner_doc_repair_does_not_resolve_code_conflict():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "frontend/src/foo.test.ts", "expect(1)\n", "one")
        h2 = branch_commit(root, base, "b2", "frontend/src/foo.test.ts", "expect(2)\n", "two")
        git(["checkout", "-q", "-B", "integration", base], root)
        c1 = bl.Candidate(1, "one", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        c2 = bl.Candidate(2, "two", "x", "2026-01-01T00:00:00Z", h2, make_pr(2))
        merged, excluded = bl.merge_candidates(
            repo=root,
            candidates=[c1, c2],
            allow_doc_conflict_repair=True,
        )
        assert [c.number for c in merged] == [1]
        assert [e.number for e in excluded] == [2]
        assert "frontend/src/foo.test.ts" in excluded[0].detail


def test_auto_resolve_commit_failure_is_not_marked_merged(monkeypatch):
    # Built-in `union`/`keep-generated` drivers resolve at merge time, so the
    # manual auto-resolve-then-commit branch is an edge path. Drive it
    # deterministically: stub git so the initial `merge` reports a conflict on a
    # union-attributed path, `check-attr` reports `merge: union`, the conflict
    # clears after `add`, but the `commit` FAILS and HEAD never advances. The PR
    # must be excluded (not marked merged).
    real_git = bl.git
    state = {"head": "aaaa"}

    def fake_git(args, *, cwd, capture=False, check=True):
        sub = args[0]
        out = ""
        rc = 0
        if sub == "rev-parse" and args[1] == "HEAD":
            out = state["head"]
        elif sub == "merge" and args[1] == "--no-ff":
            rc = 1  # conflict
        elif sub == "diff" and "--diff-filter=U" in args:
            # Conflicted before `add`, clear after `add` (tracked via state flag).
            out = "" if state.get("added") else "gen.txt"
        elif sub == "check-attr":
            out = "gen.txt: merge: union\n"
        elif sub == "add":
            state["added"] = True
        elif sub == "commit":
            rc = 1  # commit rejected -> HEAD does NOT advance
        elif sub == "merge" and args[1] == "--abort":
            state["added"] = False
        elif sub == "reset":
            pass
        return _FakeProc(rc, out)

    monkeypatch.setattr(bl, "git", fake_git)
    try:
        cand = bl.Candidate(2, "two", "x", "2026-01-01T00:00:00Z", "b" * 40, make_pr(2))
        # ensure_candidate_head would fetch; stub it to a no-op (present).
        monkeypatch.setattr(bl, "ensure_candidate_head", lambda *, repo, cand: None)
        merged, excluded = bl.merge_candidates(repo=Path("."), candidates=[cand])
    finally:
        monkeypatch.setattr(bl, "git", real_git)
    assert merged == []
    assert [e.number for e in excluded] == [2]
    assert excluded[0].reason == "conflict"


class _FakeProc:
    def __init__(self, returncode, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


# --------------------------------------------------------------------------- #
# Single-merge collapse (validators must see the FULL combined diff).
# --------------------------------------------------------------------------- #
def test_build_and_validate_collapses_to_single_merge(monkeypatch):
    # After build, HEAD must be ONE merge commit with first parent == base_sha,
    # and a HEAD^-based diff (what the backend blocker uses) must see EVERY PR's
    # file -- not just the last one (the stacked-merge under-validation bug).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        cands = [
            bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "b", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
        ]
        captured = {}

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            # Emulate the backend blocker's HEAD^ diff.
            captured["head1"] = git(["rev-parse", "HEAD^1"], repo).stdout.strip()
            captured["head_caret_diff"] = git(
                ["diff", "--name-only", "HEAD^", "HEAD"], repo
            ).stdout.split()
            return [bl.ValidationResult(lane="backend blocker", command="x", ok=True)]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, _excl, _v, integ = bl.build_and_validate(
            repo_root=root, base_sha=base, candidates=cands, run_label="t", skip_heavy=False
        )
        assert [c.number for c in merged] == [1, 2, 3]
        # First parent is base_sha (the queue's single-candidate shape).
        assert captured["head1"] == base
        # HEAD^ diff sees ALL three PRs' files, not just the last.
        assert set(captured["head_caret_diff"]) == {"backend/a.py", "backend/b.py", "backend/c.py"}
        # The collapsed commit carries every PR head as a parent (attribution).
        parents = git(["rev-list", "--parents", "-n", "1", "HEAD"], scratch).stdout.split()[1:]
        assert base in parents and h1 in parents and h2 in parents and h3 in parents
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_build_and_validate_repairs_generated_docs_before_collapse(monkeypatch):
    # Generated KB/source-card repair must run BEFORE the single-merge collapse,
    # so the final queue-shaped candidate contains both the source PR and the
    # owner-generated artifacts while still keeping HEAD^1 == base.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        source_path = "backend/docs/data-pipelines-architecture.md"
        generated_path = (
            "docs/ai/kb/sources/backend-docs-data-pipelines-architecture--cfd8b2a5.md"
        )
        h1 = branch_commit(root, base, "b1", source_path, "# Data pipelines\n\nUpdated.\n", "docs")
        cand = bl.Candidate(1, "docs", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        captured: dict[str, object] = {}

        def fake_repair(*, repo, base_sha):
            write(repo, generated_path, "# Generated source card\n")
            git(["add", generated_path], repo)
            git(["commit", "-q", "-m", "refresh generated docs"], repo)
            return [generated_path], None

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            captured["head1"] = git(["rev-parse", "HEAD^1"], repo).stdout.strip()
            captured["paths"] = list(paths)
            captured["generated"] = git(["show", f"HEAD:{generated_path}"], repo).stdout
            return [bl.ValidationResult(lane="docs/KB", command="x", ok=True)]

        monkeypatch.setattr(bl, "repair_generated_docs_artifacts", fake_repair)
        monkeypatch.setattr(bl, "run_validations", fake_validate)

        scratch, merged, _excl, validations, _integ = bl.build_and_validate(
            repo_root=root, base_sha=base, candidates=[cand], run_label="t", skip_heavy=False
        )

        assert [c.number for c in merged] == [1]
        assert all(v.ok for v in validations)
        assert captured["head1"] == base
        assert set(captured["paths"]) == {source_path, generated_path}
        assert captured["generated"] == "# Generated source card\n"
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


# --------------------------------------------------------------------------- #
# Bisect-on-failure (injected validator).
# --------------------------------------------------------------------------- #
def test_bisect_drops_breaking_pr_until_green(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        cands = [
            bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "b", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
        ]

        # Validator: red while PR #3's file (backend/c.py) is in the combined
        # tree; green once it is gone. (File presence is robust to the single-
        # merge collapse, which rewrites commit messages.)
        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            tree = git(["ls-tree", "-r", "--name-only", "HEAD"], repo).stdout
            ok = "backend/c.py" not in tree.split()
            return [
                bl.ValidationResult(
                    lane="backend blocker",
                    command="x",
                    ok=ok,
                    output_tail="" if ok else "Stale source card for `backend/docs/x.md`",
                )
            ]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=3,
        )
        assert [c.number for c in merged] == [1, 2]
        assert all(v.ok for v in validations)
        dropped = [e for e in excl if e.reason == "broke combined validation"]
        assert [e.number for e in dropped] == [3]
        assert "Stale source card for `backend/docs/x.md`" in dropped[0].detail
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_bisect_keeps_innocents_when_breaker_is_earlier(monkeypatch):
    # The REAL breaker is the FIRST PR (#1); #2 and #3 are innocent. The probe
    # must drop only #1 and keep #2, #3 (blindly dropping the last would lose #3).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        cands = [
            bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "b", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
        ]

        # Red while PR #1's file (backend/a.py) is present; green once #1 is gone
        # (regardless of 2/3). File presence survives the single-merge collapse.
        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            tree = git(["ls-tree", "-r", "--name-only", "HEAD"], repo).stdout
            ok = "backend/a.py" not in tree.split()
            return [
                bl.ValidationResult(
                    lane="backend blocker", command="x", ok=ok, output_tail="" if ok else "boom"
                )
            ]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=6,
        )
        assert all(v.ok for v in validations)
        # Only #1 dropped; the innocent later PRs survive.
        dropped = [e.number for e in excl if e.reason == "broke combined validation"]
        assert dropped == [1]
        assert sorted(c.number for c in merged) == [2, 3]
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_bisect_all_red_drops_everything_no_pr(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        cands = [bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))]

        def always_red(*, repo, base_sha, paths, skip_heavy):
            return [
                bl.ValidationResult(lane="backend blocker", command="x", ok=False, output_tail="no")
            ]

        monkeypatch.setattr(bl, "run_validations", always_red)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=1,
        )
        assert merged == []
        assert integ is None
        assert any(e.reason == "broke combined validation" for e in excl)
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_bisect_drains_with_multiple_independent_breakers(monkeypatch):
    # TWO independent breakers (#1 and #3). The bisect must drop BOTH and return
    # the green remainder (#2, #4) -- not stop red after exhausting one probe pass.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        h4 = branch_commit(root, base, "b4", "backend/d.py", "d = 1\n", "add d")
        cands = [
            bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "b", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
            bl.Candidate(4, "d", "x", "2026-01-01T00:00:00Z", h4, make_pr(4)),
        ]

        # Red while EITHER breaker file is present.
        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            tree = set(git(["ls-tree", "-r", "--name-only", "HEAD"], repo).stdout.split())
            ok = "backend/a.py" not in tree and "backend/c.py" not in tree
            return [bl.ValidationResult(lane="backend blocker", command="x", ok=ok)]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=len(cands),
        )
        assert all(v.ok for v in validations)
        assert sorted(c.number for c in merged) == [2, 4]
        dropped = sorted(e.number for e in excl if e.reason == "broke combined validation")
        assert dropped == [1, 3]
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_bisect_preserves_initial_conflict_exclusions(monkeypatch):
    # The full build conflicts PR #2 (excluded as `conflict`) AND validation is
    # red because of PR #3. After forward construction, #2 must STILL appear in
    # excluded (not silently dropped), and #3 dropped, #1 kept.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        # #1 and #3 touch distinct files; #2 conflicts with #1 on the same line.
        h1 = branch_commit(root, base, "b1", "backend/shared.py", "v = 1\n", "set 1")
        h2 = branch_commit(root, base, "b2", "backend/shared.py", "v = 2\n", "set 2")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        cands = [
            bl.Candidate(1, "set 1", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "set 2", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
        ]

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            tree = set(git(["ls-tree", "-r", "--name-only", "HEAD"], repo).stdout.split())
            ok = "backend/c.py" not in tree  # #3 is the validation breaker
            return [bl.ValidationResult(lane="backend blocker", command="x", ok=ok)]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=len(cands),
        )
        assert all(v.ok for v in validations)
        assert [c.number for c in merged] == [1]
        excluded_by = {e.number: e.reason for e in excl}
        # #2 conflicted in the full build -> preserved as `conflict`.
        assert excluded_by.get(2) == "conflict"
        # #3 broke validation -> `broke combined validation`.
        assert excluded_by.get(3) == "broke combined validation"
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_bisect_no_speculative_probe_exclusions_leak(monkeypatch):
    # A PR present in the FINAL green set must NEVER also appear in `excluded`.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        h2 = branch_commit(root, base, "b2", "backend/b.py", "b = 1\n", "add b")
        h3 = branch_commit(root, base, "b3", "backend/c.py", "c = 1\n", "add c")
        cands = [
            bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1)),
            bl.Candidate(2, "b", "x", "2026-01-01T00:00:00Z", h2, make_pr(2)),
            bl.Candidate(3, "c", "x", "2026-01-01T00:00:00Z", h3, make_pr(3)),
        ]

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            tree = set(git(["ls-tree", "-r", "--name-only", "HEAD"], repo).stdout.split())
            ok = "backend/c.py" not in tree  # only #3 is the breaker
            return [bl.ValidationResult(lane="backend blocker", command="x", ok=ok)]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        scratch, merged, excl, validations, integ = bl.bisect_to_green(
            repo_root=root,
            base_sha=base,
            candidates=cands,
            run_label="t",
            skip_heavy=False,
            max_rebuilds=len(cands),
        )
        merged_nums = {c.number for c in merged}
        excluded_nums = {e.number for e in excl}
        # No PR can be both included and excluded.
        assert merged_nums.isdisjoint(excluded_nums)
        assert sorted(merged_nums) == [1, 2]
        bl.remove_scratch_worktree(repo_root=root, path=scratch)


def test_bisect_does_not_replace_accepted_batch_with_smaller_probe(monkeypatch):
    # A later probe can return a green tree that skipped an already accepted PR
    # while merging the new candidate. Keep the accepted batch and drop the new
    # candidate instead of shrinking [#1] into [#2].
    c1 = make_candidate(1, title="first")
    c2 = make_candidate(2, title="second")
    scratch = Path("/tmp/batch-land-test-scratch")
    calls: list[list[int]] = []
    head_state = {"sha": "base"}
    resets: list[str] = []

    def fake_build_and_validate(**kwargs):
        numbers = [c.number for c in kwargs["candidates"]]
        calls.append(numbers)
        ok = bl.ValidationResult(lane="CI policy", command="x", ok=True)
        red = bl.ValidationResult(lane="CI policy", command="x", ok=False)
        if numbers == [1, 2] and len(calls) == 1:
            return scratch, [c1, c2], [], [red], "full"
        if numbers == [1]:
            head_state["sha"] = "one"
            return scratch, [c1], [], [ok], "one"
        if numbers == [1, 2]:
            head_state["sha"] = "two"
            return scratch, [c2], [], [ok], "two"
        raise AssertionError(f"unexpected probe {numbers}")

    def fake_git(args, *, cwd, capture=False, check=True):
        if args == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, stdout=head_state["sha"] + "\n")
        if args == ["reset", "--hard", "one"]:
            resets.append("one")
            head_state["sha"] = "one"
            return subprocess.CompletedProcess(args, 0, stdout="")
        raise AssertionError(f"unexpected git call {args} in {cwd}")

    monkeypatch.setattr(bl, "build_and_validate", fake_build_and_validate)
    monkeypatch.setattr(bl, "remove_scratch_worktree", lambda **kwargs: None)
    monkeypatch.setattr(bl, "make_scratch_worktree", lambda **kwargs: scratch)
    monkeypatch.setattr(bl, "git", fake_git)

    _scratch, merged, excluded, validations, _sha = bl.bisect_to_green(
        repo_root=Path("/tmp"),
        base_sha="0" * 40,
        candidates=[c1, c2],
        run_label="t",
        skip_heavy=True,
        max_rebuilds=4,
    )

    assert [c.number for c in merged] == [1]
    assert all(v.ok for v in validations)
    assert {e.number: e.reason for e in excluded} == {2: "conflict"}
    assert resets == ["one"]
    assert head_state["sha"] == "one"


# --------------------------------------------------------------------------- #
# Manifest generation.
# --------------------------------------------------------------------------- #
def test_manifest_lists_included_excluded_and_validation():
    plan = bl.BatchPlan(
        base_sha="abc123" + "0" * 34,
        included=[make_candidate(1, title="add a", author="alice")],
        excluded=[
            bl.Exclusion(
                2, "risky infra", "sensitive path", "infra/terraform/x.tf", needs_human=True
            ),
            bl.Exclusion(3, "broke", "broke combined validation", "lane backend blocker"),
        ],
        validations=[
            bl.ValidationResult("lane-ownership", "lane_check", True),
            bl.ValidationResult("backend blocker", "test_backend_ci_blocker.sh", True),
        ],
        integration_sha="def456" + "0" * 34,
        run_label="20260628-000000",
        manifest_path=Path("/tmp/x.md"),
    )
    md = bl.render_manifest(plan, base_sha=plan.base_sha)
    assert "## Included PRs" in md
    assert "| #1 | add a | @alice |" in md
    assert "sensitive path" in md
    assert "broke combined validation" in md
    assert "GREEN" in md  # green plan
    assert "## Flagged for human review" in md
    assert "#2 risky infra" in md


def test_manifest_marks_not_green_and_failure_tail():
    plan = bl.BatchPlan(
        base_sha="a" * 40,
        included=[make_candidate(1)],
        excluded=[],
        validations=[
            bl.ValidationResult("backend blocker", "x", False, output_tail="AssertionError: boom"),
        ],
        integration_sha="b" * 40,
        run_label="r",
        manifest_path=Path("/tmp/x.md"),
    )
    md = bl.render_manifest(plan, base_sha=plan.base_sha)
    assert "NOT GREEN" in md
    assert "Failure tail (backend blocker)" in md
    assert "AssertionError: boom" in md
    assert plan.green is False


def test_manifest_and_pr_body_use_required_label():
    plan = bl.BatchPlan(
        base_sha="a" * 40,
        included=[make_candidate(1)],
        excluded=[],
        validations=[bl.ValidationResult("backend blocker", "x", True)],
        integration_sha="b" * 40,
        run_label="r",
        manifest_path=Path("/tmp/x.md"),
        required_label="ready-for-agent",
    )
    md = bl.render_manifest(plan, base_sha=plan.base_sha)
    body = bl.integration_pr_body(plan, base_sha=plan.base_sha, agent_block="- Agent: Codex")
    assert "Collapses 1 `ready-for-agent` PR(s)" in md
    assert "listed `ready-for-agent` PRs" in body
    assert "listed `ready-to-land` PRs" not in body


# --------------------------------------------------------------------------- #
# Red-tree NO-OP contract (storm-killer): an --apply run that finds no green
# subset lands nothing and exits CLEANLY (0), reported as red_no_op, NOT raised.
# --------------------------------------------------------------------------- #
def _red_no_op_plan() -> bl.BatchPlan:
    # The bisect dropped every candidate (all broke the combined tree): nothing
    # merged, integration_sha None, applied False. This is what execute() returns
    # on the apply path instead of raising.
    return bl.BatchPlan(
        base_sha="a" * 40,
        included=[],
        excluded=[bl.Exclusion(9, "broke", "broke combined validation", "backend blocker")],
        validations=[],
        integration_sha=None,
        run_label="r",
        manifest_path=Path("/tmp/x.md"),
        applied=False,
    )


def test_is_red_no_op_true_for_unapplied_nongreen_apply():
    plan = _red_no_op_plan()
    assert plan.green is False  # no included PRs -> not green
    assert bl.is_red_no_op(plan, mode="apply") is True


def test_is_red_no_op_false_when_applied():
    plan = bl.BatchPlan(
        base_sha="a" * 40,
        included=[make_candidate(1)],
        excluded=[],
        validations=[bl.ValidationResult("backend blocker", "x", True)],
        integration_sha="b" * 40,
        run_label="r",
        manifest_path=Path("/tmp/x.md"),
        applied=True,
    )
    assert plan.green is True
    assert bl.is_red_no_op(plan, mode="apply") is False


def test_is_red_no_op_false_in_dry_run_mode():
    # Dry-run is always a report, never a "no-op failure"; the flag is apply-only.
    plan = _red_no_op_plan()
    assert bl.is_red_no_op(plan, mode="dry-run") is False


def test_render_json_marks_red_no_op_on_apply():
    plan = _red_no_op_plan()
    import json as _json

    obj = _json.loads(bl.render_json(plan, base_sha=plan.base_sha, mode="apply"))
    assert obj["red_no_op"] is True
    assert obj["applied"] is False
    assert obj["green"] is False
    # The dropped breaker is still surfaced so the operator can see WHY nothing
    # batched (it falls back to the serial queue).
    assert obj["excluded"][0]["reason"] == "broke combined validation"


def test_render_json_red_no_op_false_when_landed():
    plan = bl.BatchPlan(
        base_sha="a" * 40,
        included=[make_candidate(1)],
        excluded=[],
        validations=[bl.ValidationResult("backend blocker", "x", True)],
        integration_sha="b" * 40,
        run_label="r",
        manifest_path=Path("/tmp/x.md"),
        applied=True,
    )
    import json as _json

    obj = _json.loads(bl.render_json(plan, base_sha=plan.base_sha, mode="apply"))
    assert obj["red_no_op"] is False
    assert obj["applied"] is True


def test_execute_apply_red_tree_is_clean_no_op_not_raise(monkeypatch):
    # The core fix: execute() on the --apply path with an all-red combined tree
    # must NOT raise -- it returns a plan with applied=False (a clean no-op so the
    # scheduled drainer exits 0 and the serial queue drains the PRs). Before this
    # fix it raised BatchLandError ("combined-tree validation is not green;
    # refusing to open an integration PR") -> exit 1 / no JSON -> drainer
    # DrainerError -> failure storm.
    import argparse

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))

        # Pin the remote tip to our base and the selection to our one candidate, so
        # execute() runs the real integrate+bisect path against the temp repo.
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))
        # The combined tree is always red -> bisect drops the only candidate.
        monkeypatch.setattr(
            bl,
            "run_validations",
            lambda *, repo, base_sha, paths, skip_heavy: [
                bl.ValidationResult(
                    lane="backend blocker", command="x", ok=False, output_tail="boom"
                )
            ],
        )

        args = argparse.Namespace(
            repo_root=str(root),
            run_label="t",
            prs=None,
            include=False,
            max=None,
            fill_to_max=False,
            skip_heavy=False,
            apply=True,
            fast_lane=False,
            fast_lane_reason="",
            required_label="ready-to-land",
            session_id="s",
            session_name="n",
            session_source="src",
        )
        plan = bl.execute(args)  # must NOT raise
        assert plan.applied is False
        assert plan.included == []
        assert plan.green is False
        assert bl.is_red_no_op(plan, mode="apply") is True
        assert any(e.reason == "broke combined validation" for e in plan.excluded)


def test_execute_apply_skip_heavy_opens_pr_without_heavy_and_ff_only(monkeypatch):
    # Unifier path: --apply --skip-heavy must (1) pass skip_heavy=True to the
    # validators (no local heavy run), (2) still open the integration PR on a green
    # tree, and (3) push ff-only -- NEVER a force/+ push to master.
    import argparse

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))

        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))

        captured = {"skip_heavy": None}

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            captured["skip_heavy"] = skip_heavy
            return [bl.ValidationResult(lane="ci-policy", command="x", ok=True)]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        monkeypatch.setattr(
            bl,
            "open_integration_pr",
            lambda **kw: 4242,  # pretend the PR opened
        )
        stepped = {"called": False}

        def fake_step(**kw):
            stepped["called"] = True
            return []

        monkeypatch.setattr(bl, "step_source_prs_out_of_queue", fake_step)

        # Intercept git to (a) run real git for everything EXCEPT push, and (b)
        # assert the push is ff-only (plain `push -u origin <branch>`, no force/+).
        real_git = bl.git
        pushes: list[list[str]] = []

        def guard_git(args, *, cwd, capture=False, check=True):
            if args and args[0] == "push":
                pushes.append(list(args))
                # Never actually push (no remote write in a unit test).
                return _FakeProc(0, "")
            return real_git(args, cwd=cwd, capture=capture, check=check)

        monkeypatch.setattr(bl, "git", guard_git)

        args = argparse.Namespace(
            repo_root=str(root),
            run_label="t",
            prs=None,
            include=False,
            max=None,
            fill_to_max=False,
            skip_heavy=True,
            apply=True,
            fast_lane=False,
            fast_lane_reason="",
            required_label="ready-to-land",
            session_id="s",
            session_name="n",
            session_source="src",
        )
        plan = bl.execute(args)

        assert captured["skip_heavy"] is True, "validators must run in skip-heavy mode"
        assert plan.applied is True and plan.integration_pr == 4242, "PR opened on green tree"
        assert stepped["called"] is True, "sources stepped out of the queue"
        # ff-only guarantee: the ONLY push targets the integration branch; never a
        # force push and never a write to refs/heads/master.
        assert pushes, "a push happened"
        for p in pushes:
            assert "--force" not in p and "-f" not in p, f"no force push: {p}"
            assert not any("refs/heads/master" in str(tok) for tok in p), f"never push master: {p}"
            assert not any(str(tok).startswith("+") for tok in p), f"no +ref force: {p}"


# --------------------------------------------------------------------------- #
# Pre-dispatch freshness gate (refresh_against_master).
# --------------------------------------------------------------------------- #
def _advance_origin_master(root: Path, base: str, rel: str, content: str, msg: str) -> str:
    """Push a new commit on origin/master (off ``base``) and return its SHA.

    Models a fast-lane / queue push landing on master WHILE a batch is being
    assembled. The scratch worktree can ``fetch origin <new_sha>`` it.
    """
    git(["checkout", "-q", "-B", "master-advance", base], root)
    write(root, rel, content)
    git(["add", "-A"], root)
    git(["commit", "-q", "-m", msg], root)
    new_sha = git(["rev-parse", "HEAD"], root).stdout.strip()
    git(["push", "-q", "origin", "master-advance:master"], root)
    git(["checkout", "-q", base], root)
    return new_sha


def _moving_master(base: str, moved: str):
    """latest_master_sha fake: return ``base`` first (assembly), ``moved`` after.

    execute() reads the tip once at assembly and once in the freshness gate; this
    makes the gate observe a moved master exactly once.
    """
    calls = {"n": 0}

    def fake(*, cwd):
        calls["n"] += 1
        return base if calls["n"] == 1 else moved

    return fake


def _freshness_args(root: Path, **overrides):
    import argparse

    base = dict(
        repo_root=str(root),
        run_label="t",
        prs=None,
        include=False,
        max=None,
        fill_to_max=False,
        skip_heavy=True,
        apply=True,
        fast_lane=False,
        fast_lane_reason="",
        required_label="ready-to-land",
        session_id="s",
        session_name="n",
        session_source="src",
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def test_freshness_gate_master_unchanged_is_noop_and_pushes(monkeypatch):
    # Master did not move between assembly and the pre-push gate: the gate is a
    # no-op (outcome not_moved) and the integration PR is opened as before.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))

        # latest_master_sha returns base BOTH times -> gate sees no move.
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))
        monkeypatch.setattr(
            bl, "run_validations",
            lambda *, repo, base_sha, paths, skip_heavy: [
                bl.ValidationResult(lane="ci-policy", command="x", ok=True)
            ],
        )
        monkeypatch.setattr(bl, "open_integration_pr", lambda **kw: 4242)
        monkeypatch.setattr(bl, "step_source_prs_out_of_queue", lambda **kw: [])

        real_git = bl.git
        pushes: list[list[str]] = []

        def guard_git(args, *, cwd, capture=False, check=True):
            if args and args[0] == "push":
                pushes.append(list(args))
                return _FakeProc(0, "")
            return real_git(args, cwd=cwd, capture=capture, check=check)

        monkeypatch.setattr(bl, "git", guard_git)

        plan = bl.execute(_freshness_args(root))

        assert plan.freshness.checked is True
        assert plan.freshness.moved is False
        assert plan.freshness.outcome == "not_moved"
        assert plan.applied is True and plan.integration_pr == 4242
        assert pushes, "integration branch was pushed"


def test_freshness_gate_moved_drops_landed_source_and_rebuilds(monkeypatch):
    # Master moved during assembly. Two sources were batched; #1's change already
    # landed on the new master (it merged meanwhile -- the witnessed fast-lane
    # case), so the gate DROPS #1, re-merges #2 onto the fresh tip, and pushes the
    # refreshed head. #1 must never be re-merged (that is the CONFLICT_REBASE_REQUIRED
    # trigger this gate prevents).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/one.py", "one = 1\n", "add one")
        h2 = branch_commit(root, base, "b2", "backend/two.py", "two = 2\n", "add two")
        c1 = bl.Candidate(1, "one", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        c2 = bl.Candidate(2, "two", "x", "2026-01-01T00:00:01Z", h2, make_pr(2))
        # New master advances with an UNRELATED file, so #2 re-merges cleanly.
        moved = _advance_origin_master(root, base, "backend/newmaster.py", "nm = 9\n", "advance")

        monkeypatch.setattr(bl, "latest_master_sha", _moving_master(base, moved))
        monkeypatch.setattr(bl, "select", lambda **kw: ([c1, c2], []))
        monkeypatch.setattr(
            bl, "run_validations",
            lambda *, repo, base_sha, paths, skip_heavy: [
                bl.ValidationResult(lane="ci-policy", command="x", ok=True)
            ],
        )
        # #1 is now merged/closed on master (landed by the concurrent push); #2 open.
        monkeypatch.setattr(
            bl, "source_pr_is_landed", lambda number, *, cwd: number == 1
        )
        monkeypatch.setattr(bl, "open_integration_pr", lambda **kw: 5151)
        monkeypatch.setattr(bl, "step_source_prs_out_of_queue", lambda **kw: [])

        real_git = bl.git
        pushes: list[list[str]] = []

        def guard_git(args, *, cwd, capture=False, check=True):
            if args and args[0] == "push":
                pushes.append(list(args))
                return _FakeProc(0, "")
            return real_git(args, cwd=cwd, capture=capture, check=check)

        monkeypatch.setattr(bl, "git", guard_git)

        plan = bl.execute(_freshness_args(root))

        assert plan.freshness.moved is True
        assert plan.freshness.outcome == "refreshed"
        assert 1 in plan.freshness.dropped, "the already-landed source #1 was dropped"
        assert [c.number for c in plan.included] == [2], "only #2 survives on the fresh tip"
        assert plan.base_sha == moved, "plan rebased onto the fresh master tip"
        assert plan.applied is True and plan.integration_pr == 5151
        assert pushes, "the refreshed head was pushed"
        assert any(e.number == 1 and e.reason == "already landed" for e in plan.excluded)


def test_freshness_gate_unresolvable_conflict_fails_without_push(monkeypatch):
    # Master moved AND its new commit touches the SAME file as the only batched
    # source, so re-merging that source onto the fresh tip conflicts. With no
    # surviving source the gate refuses: outcome freshness_gate_conflict, NO push,
    # NO integration PR -- the owner rebuilds. This is the clean-failure path.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        # Source #1 edits backend/clash.py.
        h1 = branch_commit(root, base, "b1", "backend/clash.py", "v = 'source'\n", "src edit")
        c1 = bl.Candidate(1, "one", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        # New master edits the SAME file differently -> a real merge conflict.
        moved = _advance_origin_master(
            root, base, "backend/clash.py", "v = 'master'\n", "master edit"
        )

        monkeypatch.setattr(bl, "latest_master_sha", _moving_master(base, moved))
        monkeypatch.setattr(bl, "select", lambda **kw: ([c1], []))
        monkeypatch.setattr(
            bl, "run_validations",
            lambda *, repo, base_sha, paths, skip_heavy: [
                bl.ValidationResult(lane="ci-policy", command="x", ok=True)
            ],
        )
        # #1 is still open (not landed) -> it is NOT dropped for being landed; the
        # DROP happens because it conflicts against the fresh master.
        monkeypatch.setattr(bl, "source_pr_is_landed", lambda number, *, cwd: False)

        opened = {"called": False}
        monkeypatch.setattr(
            bl, "open_integration_pr",
            lambda **kw: opened.__setitem__("called", True) or 1,
        )
        stepped = {"called": False}
        monkeypatch.setattr(
            bl, "step_source_prs_out_of_queue",
            lambda **kw: stepped.__setitem__("called", True) or [],
        )

        real_git = bl.git
        pushes: list[list[str]] = []

        def guard_git(args, *, cwd, capture=False, check=True):
            if args and args[0] == "push":
                pushes.append(list(args))
                return _FakeProc(0, "")
            return real_git(args, cwd=cwd, capture=capture, check=check)

        monkeypatch.setattr(bl, "git", guard_git)

        plan = bl.execute(_freshness_args(root))

        assert plan.freshness.moved is True
        assert plan.freshness.outcome == "freshness_gate_conflict"
        assert plan.applied is False, "nothing applied on an unresolvable conflict"
        assert plan.integration_pr is None, "no integration PR opened"
        assert opened["called"] is False, "open_integration_pr never called"
        assert not pushes, "NO push on a stale/conflicting head"
        # The conflicting source was dropped by the rebuild.
        assert 1 in plan.freshness.dropped
        assert any(e.number == 1 and e.reason == "conflict" for e in plan.excluded)


def test_freshness_gate_candidate_ref_refuses_when_master_moves(monkeypatch):
    # The owner --candidate-ref path cannot be re-merged mechanically, so the gate
    # only re-checks the tip: a moved master -> freshness_gate_conflict, no push.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        plan = bl.BatchPlan(
            base_sha=base,
            included=[bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", "0" * 40, make_pr(1))],
            excluded=[],
            validations=[bl.ValidationResult(lane="ci-policy", command="x", ok=True)],
            integration_sha="a" * 40,
            run_label="t",
            manifest_path=root / "m.md",
        )
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: "f" * 40)
        ok = bl.refresh_candidate_ref_freshness(repo_root=root, plan=plan, base_sha=base)
        assert ok is False
        assert plan.freshness.moved is True
        assert plan.freshness.outcome == "freshness_gate_conflict"


def test_freshness_gate_json_records_outcome(monkeypatch):
    # The gate decision is surfaced in the JSON report (owner transcripts).
    root = Path(".")
    plan = bl.BatchPlan(
        base_sha="a" * 40,
        included=[],
        excluded=[],
        validations=[],
        integration_sha=None,
        run_label="t",
        manifest_path=root / "m.md",
    )
    plan.freshness = bl.FreshnessGate(
        checked=True, moved=True, outcome="refreshed", live_sha="b" * 40,
        dropped=[7], refreshed_head="c" * 40, detail="rebuilt",
    )
    import json as _json

    payload = _json.loads(bl.render_json(plan, base_sha="a" * 40, mode="apply"))
    fg = payload["freshness_gate"]
    assert fg["checked"] is True and fg["moved"] is True
    assert fg["outcome"] == "refreshed"
    assert fg["dropped"] == [7]
    assert fg["refreshed_head"] == "c" * 40


def test_execute_candidate_ref_preserves_tree_and_records_provenance(monkeypatch):
    import argparse

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        # Owner candidate branch: merge the source PR and add an owner-only fix
        # commit. This is the shape needed for easy conflict/semantic repairs.
        git(["checkout", "-q", "-B", "landing-agent/batch-t", base], root)
        git(["merge", "--no-ff", "--no-edit", h1], root)
        write(root, "backend/fix.py", "fixed = True\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "owner fix"], root)
        candidate_sha = git(["rev-parse", "HEAD"], root).stdout.strip()
        candidate_tree = git(["rev-parse", "HEAD^{tree}"], root).stdout.strip()
        git(["push", "-q", "origin", "HEAD:refs/heads/landing-agent/batch-t"], root)

        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))

        captured: dict[str, object] = {}

        def fake_validate(*, repo, base_sha, paths, skip_heavy):
            captured["paths"] = list(paths)
            captured["skip_heavy"] = skip_heavy
            return [bl.ValidationResult(lane="ci-policy", command="x", ok=True)]

        monkeypatch.setattr(bl, "run_validations", fake_validate)
        monkeypatch.setattr(bl, "open_integration_pr", lambda **kw: 5151)
        monkeypatch.setattr(bl, "step_source_prs_out_of_queue", lambda **kw: [])

        args = argparse.Namespace(
            repo_root=str(root),
            run_label="t",
            prs=[1],
            include=False,
            max=None,
            fill_to_max=False,
            candidate_ref="landing-agent/batch-t",
            candidate_sha=candidate_sha,
            skip_heavy=True,
            apply=True,
            fast_lane=False,
            fast_lane_reason="",
            required_label="ready-for-agent",
            session_id="s",
            session_name="n",
            session_source="src",
        )
        plan = bl.execute(args)

        assert plan.applied is True and plan.integration_pr == 5151
        assert plan.candidate_ref == "landing-agent/batch-t"
        assert plan.candidate_sha == candidate_sha
        assert plan.integration_sha and plan.integration_sha != candidate_sha
        assert git(["rev-parse", f"{plan.integration_sha}^{{tree}}"], root).stdout.strip() == candidate_tree
        parents = git(["rev-list", "--parents", "-n", "1", plan.integration_sha], root).stdout.split()
        assert parents[1] == base
        assert h1 in parents[2:]
        assert candidate_sha in parents[2:]
        assert captured["paths"] == ["backend/a.py", "backend/fix.py"]
        assert captured["skip_heavy"] is True


def test_execute_candidate_ref_rejects_missing_source_changes(monkeypatch):
    import argparse

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        # Wrong owner candidate: based on current master, but it never merged or
        # otherwise represented the selected source PR.
        git(["checkout", "-q", "-B", "landing-agent/batch-t", base], root)
        write(root, "backend/fix.py", "fixed = True\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "owner fix only"], root)
        candidate_sha = git(["rev-parse", "HEAD"], root).stdout.strip()
        git(["push", "-q", "origin", "HEAD:refs/heads/landing-agent/batch-t"], root)

        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))
        monkeypatch.setattr(
            bl,
            "run_validations",
            lambda **kw: (_ for _ in ()).throw(AssertionError("validation should not run")),
        )

        args = argparse.Namespace(
            repo_root=str(root),
            run_label="t",
            prs=[1],
            include=False,
            max=None,
            fill_to_max=False,
            candidate_ref="landing-agent/batch-t",
            candidate_sha=candidate_sha,
            skip_heavy=True,
            apply=False,
            fast_lane=False,
            fast_lane_reason="",
            required_label="ready-for-agent",
            session_id="s",
            session_name="n",
            session_source="src",
        )
        try:
            bl.execute(args)
        except bl.BatchLandError as exc:
            assert "candidate source verification failed" in str(exc)
            assert "source PR patch is not represented" in str(exc)
        else:
            raise AssertionError("candidate missing source changes should fail closed")


def test_execute_candidate_ref_rejects_owner_added_sensitive_paths(monkeypatch):
    import argparse

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        git(["checkout", "-q", "-B", "landing-agent/batch-t", base], root)
        git(["merge", "--no-ff", "--no-edit", h1], root)
        write(root, ".github/workflows/owner-added.yml", "name: unsafe\n")
        git(["add", "-A"], root)
        git(["commit", "-q", "-m", "owner adds workflow"], root)
        candidate_sha = git(["rev-parse", "HEAD"], root).stdout.strip()
        git(["push", "-q", "origin", "HEAD:refs/heads/landing-agent/batch-t"], root)

        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))
        monkeypatch.setattr(
            bl,
            "run_validations",
            lambda **kw: (_ for _ in ()).throw(AssertionError("validation should not run")),
        )

        args = argparse.Namespace(
            repo_root=str(root),
            run_label="t",
            prs=[1],
            include=False,
            max=None,
            fill_to_max=False,
            candidate_ref="landing-agent/batch-t",
            candidate_sha=candidate_sha,
            skip_heavy=True,
            apply=False,
            fast_lane=False,
            fast_lane_reason="",
            required_label="ready-for-agent",
            session_id="s",
            session_name="n",
            session_source="src",
        )
        try:
            bl.execute(args)
        except bl.BatchLandError as exc:
            assert "candidate final diff is not eligible" in str(exc)
            assert "outside trusted-queue scope" in str(exc)
            assert ".github/workflows/owner-added.yml" in str(exc)
        else:
            raise AssertionError("candidate with owner-added workflow should fail closed")


def test_execute_apply_skip_heavy_red_ci_policy_opens_nothing(monkeypatch):
    # Safety property preserved: --skip-heavy only marks HEAVY lanes ok. A red
    # NON-skipped lane (ci-policy) keeps plan.green False -> red_no_op -> NO PR.
    import argparse

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        base = init_origin(root)
        h1 = branch_commit(root, base, "b1", "backend/a.py", "a = 1\n", "add a")
        cand = bl.Candidate(1, "a", "x", "2026-01-01T00:00:00Z", h1, make_pr(1))
        monkeypatch.setattr(bl, "latest_master_sha", lambda *, cwd: base)
        monkeypatch.setattr(bl, "select", lambda **kw: ([cand], []))
        # ci-policy lane is RED even though heavy lanes are skipped.
        monkeypatch.setattr(
            bl,
            "run_validations",
            lambda *, repo, base_sha, paths, skip_heavy: [
                bl.ValidationResult(lane="ci-policy", command="x", ok=False, output_tail="boom")
            ],
        )
        opened = {"called": False}
        monkeypatch.setattr(
            bl,
            "open_integration_pr",
            lambda **kw: opened.__setitem__("called", True) or 1,
        )
        args = argparse.Namespace(
            repo_root=str(root),
            run_label="t",
            prs=None,
            include=False,
            max=None,
            fill_to_max=False,
            skip_heavy=True,
            apply=True,
            fast_lane=False,
            fast_lane_reason="",
            required_label="ready-to-land",
            session_id="s",
            session_name="n",
            session_source="src",
        )
        plan = bl.execute(args)
        assert plan.applied is False, "red ci-policy lane must NOT open a PR"
        assert opened["called"] is False, "open_integration_pr never called on red tree"
        assert bl.is_red_no_op(plan, mode="apply") is True


def test_pr_body_includes_agent_metadata_and_closes():
    plan = bl.BatchPlan(
        base_sha="a" * 40,
        included=[make_candidate(11), make_candidate(12)],
        excluded=[],
        validations=[bl.ValidationResult("lane-ownership", "x", True)],
        integration_sha="b" * 40,
        run_label="r",
        manifest_path=Path("/tmp/x.md"),
    )
    block = bl.AGENT_METADATA_BLOCK.format(
        session_id="00000000-0000-4000-8000-000000000001",
        session_name="Claude cross-session orchestrator loop",
        session_source="local transcript",
    )
    body = bl.integration_pr_body(plan, base_sha=plan.base_sha, agent_block=block)
    assert "- Agent: Claude Code" in body
    assert "00000000-0000-4000-8000-000000000001" in body
    assert "Closes (on merge): #11 #12" in body


# --------------------------------------------------------------------------- #
# CLI guards.
# --------------------------------------------------------------------------- #
def test_cli_fast_lane_requires_apply():
    # parser.error raises SystemExit(2) before any work happens.
    try:
        bl.main(["--fast-lane", "--repo-root", "."])
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--fast-lane without --apply should have errored")


def test_cli_apply_requires_session_metadata():
    # --apply without session metadata must error before doing any work.
    try:
        bl.main(["--apply"])
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--apply without session metadata should have errored")


def test_cli_candidate_ref_requires_sha_and_prs():
    try:
        bl.main(["--dry-run", "--candidate-ref", "landing-agent/batch-x"])
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--candidate-ref without --candidate-sha should have errored")

    try:
        bl.main(["--dry-run", "--candidate-ref", "landing-agent/batch-x", "--candidate-sha", "a" * 40])
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--candidate-ref without explicit --prs should have errored")


def test_cli_candidate_ref_rejects_fast_lane():
    try:
        bl.main(
            [
                "--apply",
                "--candidate-ref",
                "landing-agent/batch-x",
                "--candidate-sha",
                "a" * 40,
                "--prs",
                "1",
                "--fast-lane",
                "--fast-lane-reason",
                "x",
                "--session-id",
                "s",
                "--session-name",
                "n",
                "--session-source",
                "src",
            ]
        )
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--candidate-ref with --fast-lane should have errored")


def test_reconcile_fastlane_sources_closes_each(monkeypatch):
    # Fast-lane has no integration PR, so it must close the source PRs directly.
    calls = []

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        calls.append(args)
        return _FakeProc(0, "")

    monkeypatch.setattr(bl, "run", fake_run)
    bl.reconcile_fastlane_sources(
        repo=Path("."), included=[make_candidate(21), make_candidate(22)], merge_sha="d" * 40
    )
    closed = {a[3] for a in calls if a[:3] == ["gh", "pr", "close"]}
    assert closed == {"21", "22"}
    commented = {a[3] for a in calls if a[:3] == ["gh", "pr", "comment"]}
    assert commented == {"21", "22"}


def test_step_source_prs_out_of_queue_removes_labels(monkeypatch):
    # Each included source PR must get `ready-to-land` REMOVED (so its queued run
    # no-ops and only the integration PR rides the serialized queue).
    calls = []

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        calls.append(args)
        return _FakeProc(0, "")

    # After removal, the PR no longer has the label -> verification passes.
    def fake_gh_json(args, *, cwd):
        return {"labels": []}

    monkeypatch.setattr(bl, "run", fake_run)
    monkeypatch.setattr(bl, "gh_json", fake_gh_json)
    included = [make_candidate(11), make_candidate(12)]
    failed = bl.step_source_prs_out_of_queue(
        repo=Path("."), included=included, label="ready-to-land", run_label="r"
    )
    assert failed == []
    removed = [
        a
        for a in calls
        if a[:3] == ["gh", "pr", "edit"] and "--remove-label" in a and "ready-to-land" in a
    ]
    assert {a[3] for a in removed} == {"11", "12"}
    assert {a[3] for a in calls if a[:3] == ["gh", "pr", "comment"]} == {"11", "12"}


def test_step_source_prs_reports_failures(monkeypatch):
    # If a label removal does not take (PR still labeled), it is REPORTED, not
    # swallowed -- the caller surfaces it as a possible racer.
    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        return _FakeProc(0, "")

    # PR #13 still shows the label after removal -> reported as failed.
    def fake_gh_json(args, *, cwd):
        number = args[2]
        return {"labels": [{"name": "ready-to-land"}]} if number == "13" else {"labels": []}

    monkeypatch.setattr(bl, "run", fake_run)
    monkeypatch.setattr(bl, "gh_json", fake_gh_json)
    failed = bl.step_source_prs_out_of_queue(
        repo=Path("."),
        included=[make_candidate(13), make_candidate(14)],
        label="ready-to-land",
        run_label="r",
    )
    assert failed == [13]


def test_run_validations_uses_token_stripped_env(monkeypatch):
    # SECURITY: validators run PR-controlled code, so the env must be the queue's
    # token-stripped candidate_env (same set the landing queue strips: GH_TOKEN,
    # AWS_*, GITHUB_*) -- never the operator's full os.environ.
    monkeypatch.setenv("GH_TOKEN", "secret-gh")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-aws")
    captured_env = {}

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        captured_env.update(env or {})
        return _FakeProc(0, "ok")

    monkeypatch.setattr(bl, "run", fake_run)
    bl.run_validations(
        repo=Path("/scratch"), base_sha="a" * 40, paths=["backend/x.py"], skip_heavy=False
    )
    # The queue-stripped secrets must not reach the validation env.
    assert "GH_TOKEN" not in captured_env
    assert "AWS_SECRET_ACCESS_KEY" not in captured_env
    # Built from candidate_env (queue parity), not a raw os.environ copy.
    assert captured_env == bl.landing_queue.candidate_env() | {
        "LANDING_CANDIDATE_REPO_ROOT": "/scratch"
    }
    # And the candidate root is pinned to the scratch tree.
    assert captured_env.get("LANDING_CANDIDATE_REPO_ROOT") == "/scratch"


def test_validation_commands_are_queue_lanes_only():
    # Validation gates on the queue's blocker lanes; lane-ownership is NOT a gate.
    cmds = bl.validation_commands_for(["backend/app/x.py"])
    lanes = [lane for _cmd, lane in cmds]
    assert "backend blocker" in lanes
    assert "lane-ownership" not in lanes
    assert all("lane_check.py" not in cmd for cmd, _ in cmds)


def test_validation_commands_match_queue_for_docs_only():
    # A Markdown-only diff -> the queue's docs/KB lane (not backend/frontend).
    cmds = bl.validation_commands_for(["docs/dev/note.md"])
    lanes = [lane for _cmd, lane in cmds]
    assert lanes == ["docs/KB"]


def test_validation_commands_route_frontend_source():
    # A hand-written frontend-only diff -> the queue's light "frontend source"
    # lane (lint + typecheck + full unit suite, no contract regen+diff), NOT the
    # full frontend blocker. batch-land inherits the queue's lane selection, so its
    # gate stays byte-identical to the queue's.
    cmds = bl.validation_commands_for(["frontend/src/components/x.tsx"])
    assert [lane for _cmd, lane in cmds] == ["frontend source"], cmds
    assert cmds[0][0] == bl.landing_queue.DEFAULT_FRONTEND_SOURCE_BLOCKER_COMMAND
    # Mixed with backend forfeits the light lane and keeps the FULL frontend
    # blocker (contract coherence could be in play).
    mixed = [
        lane for _c, lane in bl.validation_commands_for(["frontend/src/x.tsx", "backend/app/y.py"])
    ]
    assert mixed == ["backend blocker", "frontend blocker"], mixed


def test_run_validations_skips_frontend_source_in_smoke(monkeypatch):
    # Smoke mode (skip_heavy) must RECORD the slow frontend-source lane as skipped
    # -- it runs npm ci + the full unit suite -- not execute it. Regression guard
    # for the lane being added to run_validations' heavy/skipped set.
    calls = []

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        calls.append(args)
        return _FakeProc(0, "ok")

    monkeypatch.setattr(bl, "run", fake_run)
    results = bl.run_validations(
        repo=Path("/scratch"),
        base_sha="a" * 40,
        paths=["frontend/src/components/x.tsx"],
        skip_heavy=True,
    )
    assert [r.lane for r in results] == ["frontend source"], results
    assert results[0].output_tail == "skipped (smoke)"
    assert results[0].ok is True
    assert calls == [], "frontend source must not execute in smoke mode"


def test_run_validations_runs_docs_kb_in_smoke(monkeypatch):
    # Docs/KB is intentionally not skipped in smoke/apply mode. Generated source
    # card and index drift is cheap to catch locally and otherwise creates red
    # integration PRs after source labels have already been stepped out.
    calls = []

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        calls.append(args)
        return _FakeProc(0, "docs ok")

    monkeypatch.setattr(bl, "run", fake_run)
    results = bl.run_validations(
        repo=Path("/scratch"),
        base_sha="a" * 40,
        paths=["docs/efforts/current-efforts.html"],
        skip_heavy=True,
    )
    assert [r.lane for r in results] == ["docs/KB"], results
    assert results[0].output_tail == "docs ok"
    assert results[0].ok is True
    assert calls, "docs/KB must execute even in smoke mode"


def test_lane_ownership_advisory_uses_host_controller(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        tmp_path = Path(directory)
        control = tmp_path / "control"
        candidate = tmp_path / "candidate"
        candidate.mkdir()
        write(control, "scripts/lane_check.py", "# Trusted host integration fixture.\n")
        monkeypatch.setattr(bl.landing_policy, "__file__", str(control / ".github/scripts/landing_policy.py"))
        base = "1" * 40
        head = "2" * 40

        def classify(args, *, cwd, capture, check):
            assert cwd == control
            assert args == [sys.executable, "-I", str(control / "scripts/lane_check.py"),
                            "--diff-commits", str(candidate.resolve()), base, head]
            return subprocess.CompletedProcess(args, 1, "BLOCKED  costs/report -> lane 'costs' owned by codex")

        monkeypatch.setattr(bl, "run", classify)
        assert "1 combined-tree file(s)" in bl.lane_ownership_advisory(
            repo=candidate, base_sha=base, head_sha=head
        )


def test_lane_ownership_advisory_empty_when_clean(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        control = Path(directory)
        write(control, "scripts/lane_check.py", "# Trusted host integration fixture.")
        monkeypatch.setattr(bl.landing_policy, "__file__", str(control / ".github/scripts/landing_policy.py"))
        monkeypatch.setattr(bl, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "OK"))
        assert bl.lane_ownership_advisory(repo=control, base_sha="1" * 40, head_sha="2" * 40) == ""


def test_standalone_layout_ignores_ambient_parent_checker(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        tmp_path = Path(directory)
        controller = tmp_path / "public/skills/batch-land/scripts/batch_land.py"
        write(tmp_path, ".github/scripts/landing_policy.py", "# ambient policy")
        write(tmp_path, "scripts/lane_check.py", "# ambient checker")
        assert bl.vendored_policy_dir(controller) is None
        monkeypatch.setattr(bl.landing_policy, "__file__", str(tmp_path / "installed/landing_policy.py"))
        assert bl.lane_ownership_advisory(repo=tmp_path, base_sha="1" * 40, head_sha="2" * 40) == ""


def test_parse_pr_list_accepts_hash_and_commas():
    assert bl._parse_pr_list("#1, 2 3,#4") == [1, 2, 3, 4]


def test_parse_included_from_body():
    body = "manifest...\n\nCloses (on merge): #11 #12 #13\n\n- Agent: Claude Code\n"
    assert bl.parse_included_from_body(body) == [11, 12, 13]
    assert bl.parse_included_from_body("no closes line") == []


def test_reconcile_refuses_unmerged_integration_pr(monkeypatch):
    # Reconcile must NO-OP (not close sources) when the integration PR is open.
    def fake_gh_json(args, *, cwd):
        return {"state": "OPEN", "mergedAt": None, "body": "Closes (on merge): #11 #12"}

    closed_calls = []

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        closed_calls.append(args)
        return _FakeProc(0, "")

    monkeypatch.setattr(bl, "gh_json", fake_gh_json)
    monkeypatch.setattr(bl, "run", fake_run)
    closed, status = bl.reconcile_integration_pr(repo=Path("."), integration_pr=99)
    assert closed == []
    assert "not merged" in status
    # No pr close issued.
    assert not any(a[:3] == ["gh", "pr", "close"] for a in closed_calls)


def test_reconcile_closes_open_sources_idempotently(monkeypatch):
    # Merged integration PR -> close the still-open sources, skip already-closed.
    # gh_json is called as gh_json(["pr", "view", "<n>", "--json", ...]) (no "gh").
    def fake_gh_json(args, *, cwd):
        number = args[2]
        if number == "99":
            return {
                "state": "MERGED",
                "mergedAt": "2026-06-28T00:00:00Z",
                "mergeCommit": {"oid": "c" * 40},
                "body": "Closes (on merge): #11 #12",
            }
        # #11 still open, #12 already closed.
        return {"state": "OPEN" if number == "11" else "CLOSED"}

    calls = []

    def fake_run(args, *, cwd, capture=False, check=True, env=None):
        calls.append(args)
        return _FakeProc(0, "")

    monkeypatch.setattr(bl, "gh_json", fake_gh_json)
    monkeypatch.setattr(bl, "run", fake_run)
    closed, status = bl.reconcile_integration_pr(repo=Path("."), integration_pr=99)
    assert closed == [11]  # only the open source PR
    closed_prs = {a[3] for a in calls if a[:3] == ["gh", "pr", "close"]}
    assert closed_prs == {"11"}


def test_cli_apply_allows_skip_heavy_unifier_path():
    # The unifier path (landing-lander ACTIVE): --apply --skip-heavy is now ALLOWED.
    # It opens the integration PR WITHOUT a local heavy run; the integration PR
    # rides the serial queue which validates the combined tree on CI before merge.
    # The OLD guard (parser.error before any work) must be gone: the args parse
    # cleanly with BOTH flags set, and no parser.error fires.
    args = bl.build_parser().parse_args(
        [
            "--apply",
            "--skip-heavy",
            "--session-id",
            "x",
            "--session-name",
            "y",
            "--session-source",
            "z",
        ]
    )
    assert args.apply is True and args.skip_heavy is True
    # The guard chain in main() that ran parser.error on apply+skip-heavy is gone:
    # parse + the remaining guard checks (session metadata IS present here) do not
    # raise SystemExit. We don't run execute() (it would shell git); we just assert
    # the formerly-rejected combination is accepted.


def test_cli_fill_to_max_flag_parses():
    # --fill-to-max is an additive opt-in flag; default off, settable on.
    off = bl.build_parser().parse_args(["--dry-run"])
    assert off.fill_to_max is False
    on = bl.build_parser().parse_args(["--dry-run", "--fill-to-max", "--max", "10"])
    assert on.fill_to_max is True and on.max == 10


def test_cli_allow_conflicting_sources_is_owner_only():
    args = bl.build_parser().parse_args(
        ["--dry-run", "--allow-conflicting-sources", "--required-label", "ready-for-agent"]
    )
    assert args.allow_conflicting_sources is True
    try:
        bl.main(["--dry-run", "--allow-conflicting-sources"])
    except SystemExit as exc:
        assert exc.code == 2
    else:  # pragma: no cover - defensive
        raise AssertionError("--allow-conflicting-sources must require owner ready label")


def test_cli_fast_lane_requires_reason():
    # --fast-lane without --fast-lane-reason must error (master audit footer).
    try:
        bl.main(
            [
                "--apply",
                "--fast-lane",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--fast-lane without --fast-lane-reason should have errored")


def test_cli_fast_lane_rejects_skip_heavy():
    # --skip-heavy is safe ONLY on the PR/queue path (CI validates the integration
    # PR). The fast lane pushes DIRECTLY to master with no CI backstop, so combining
    # it with --skip-heavy (which would push an unvalidated tree) must be rejected.
    try:
        bl.main(
            [
                "--apply",
                "--fast-lane",
                "--fast-lane-reason",
                "hotfix",
                "--skip-heavy",
                "--session-id",
                "x",
                "--session-name",
                "y",
                "--session-source",
                "z",
            ]
        )
    except SystemExit as exc:
        assert exc.code != 0
    else:
        raise AssertionError("--fast-lane --skip-heavy should have errored (no CI backstop)")


# --------------------------------------------------------------------------- #
# Queue-run PR parsing (single + batch + scan titles).
# --------------------------------------------------------------------------- #
def test_queue_run_pr_numbers_single():
    assert bl.queue_run_pr_numbers("Landing Queue [pr:123] [dry-run:false]") == {123}


def test_queue_run_pr_numbers_batch():
    # A batch run title must protect EVERY PR it owns (autoreview P1 regression).
    assert bl.queue_run_pr_numbers("Landing Queue [pr:1626,1624] [dry-run:false]") == {1626, 1624}


def test_queue_run_pr_numbers_scan_and_none():
    assert bl.queue_run_pr_numbers("Landing Queue [pr:scan] [dry-run:false]") == set()
    assert bl.queue_run_pr_numbers("unrelated workflow run") == set()


def test_merging_queue_protects_in_progress_not_pending(monkeypatch):
    # (b) an in_progress run IS protected; pending/queued runs are NOT.
    def fake_gh_json(args, *, cwd):
        return [
            # merging now -> protected (incl. batch members 200, 201)
            {"displayTitle": "Landing Queue [pr:200,201] [dry-run:false]", "status": "in_progress"},
            # serialized behind the lock -> NOT protected
            {"displayTitle": "Landing Queue [pr:300] [dry-run:false]", "status": "pending"},
            {"displayTitle": "Landing Queue [pr:301] [dry-run:false]", "status": "queued"},
            {"displayTitle": "Landing Queue [pr:scan] [dry-run:false]", "status": "queued"},
        ]

    monkeypatch.setattr(bl, "gh_json", fake_gh_json)
    merging, known = bl.merging_queue_pr_numbers(cwd=Path("."))
    assert known is True
    assert merging == {200, 201}
    assert 300 not in merging and 301 not in merging


def test_merging_queue_unknown_when_listing_fails(monkeypatch):
    def boom(args, *, cwd):
        raise bl.BatchLandError("gh run list failed")

    monkeypatch.setattr(bl, "gh_json", boom)
    merging, known = bl.merging_queue_pr_numbers(cwd=Path("."))
    assert merging == set()
    assert known is False


# --------------------------------------------------------------------------- #
# Selection patch helper.
# --------------------------------------------------------------------------- #
def _patch_selection(monkeypatch, *, candidates, fifo, active, extra_fifo=None):
    """Wire ``select``'s gh-touching helpers to in-memory fixtures.

    ``active`` is the set of PRs a queue run is MERGING RIGHT NOW (the narrow
    ``in_progress`` protection); ``pending``/``queued`` runs are not represented
    here because they no longer protect anything.
    """
    by_number = {c.number: c for c in candidates}

    def fake_load(number, cwd):
        if number in by_number:
            return by_number[number]
        # A protected-padding number with no fixture: synthesize a minimal open PR
        # so head/next protection has something to exclude.
        return make_candidate(number, checks=green_backend_checks())

    monkeypatch.setattr(bl, "load_candidate", fake_load)
    monkeypatch.setattr(bl, "list_ready_pr_numbers", lambda cwd, label="ready-to-land": list(fifo))
    monkeypatch.setattr(bl, "merging_queue_pr_numbers", lambda cwd: (set(active), True))
    # Default: label is authorized + fresh (the gate is exercised separately).
    monkeypatch.setattr(bl, "ready_label_authorization_error", lambda number, label, *, cwd: None)


# --------------------------------------------------------------------------- #
# Minimal self-runner (pytest-free).
# --------------------------------------------------------------------------- #
class _MonkeyPatch:
    def __init__(self) -> None:
        self._undo: list = []
        self._env_undo: list = []

    def setattr(self, obj, name, value):
        old = getattr(obj, name)
        self._undo.append((obj, name, old))
        setattr(obj, name, value)

    def setenv(self, name, value):
        self._env_undo.append((name, os.environ.get(name)))
        os.environ[name] = value

    def delenv(self, name, raising=True):
        self._env_undo.append((name, os.environ.get(name)))
        os.environ.pop(name, None)

    def undo(self) -> None:
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)
        self._undo.clear()
        for name, old in reversed(self._env_undo):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        self._env_undo.clear()


def _run_standalone() -> int:
    import inspect

    tests = sorted(
        (name, fn) for name, fn in globals().items() if name.startswith("test_") and callable(fn)
    )
    failures = 0
    for name, fn in tests:
        mp = _MonkeyPatch()
        try:
            params = inspect.signature(fn).parameters
            if "monkeypatch" in params:
                fn(mp)
            else:
                fn()
            print(f"PASS {name}")
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - test harness
            failures += 1
            print(f"FAIL {name}: {exc!r}")
            import traceback

            traceback.print_exc()
        finally:
            mp.undo()
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())
