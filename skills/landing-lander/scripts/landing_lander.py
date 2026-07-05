#!/usr/bin/env python3
"""landing-lander — the local reasoning loop that wraps the already-shipped
landing/deploy ENGINES and adds deploy+smoke+confirm-live, loop-back, delegation,
and a local heartbeat+breaker. In owner mode it owns the ready-for-agent queue.

Trusted-kernel model (spec §2/§3): this file decides WHAT; the SHELLED tools
guarantee SAFE. It contains ZERO merge / validate / fast-forward / deploy
primitive of its own. It ``import``s ``landing_policy`` READ-ONLY (sensitive-path
predicate for the gather double-guard) and ``lander_state`` (durable reasoning
state), and it SHELLS everything that mutates:

  * select / union-merge / validate-once / bisect / ff / reconcile -> batch_land.py
  * scheduled --apply wrapper (3-outcome)                          -> landing_batch_drainer.py
  * single-instance lock + heartbeat                               -> claude_orchestrator_lock.py
  * deploy read verdicts + normal release-train dispatch           -> release_deploy.sh
  * standalone explicit deploy subcommand                          -> backend/frontend-deploy.yml via gh
  * Slack alerts                                                   -> batch_drainer_watchdog.post_slack

SHADOW-FIRST (RESOLVED DECISION #7): the top-level ``--mode`` flag defaults to
``shadow`` (watch-only). In shadow mode the lander gathers + assembles + reports
what it WOULD do but NEVER merges/lands/deploys/scales/labels. Real mutation
requires ``--mode active``. The landed code is INERT until deliberately turned on.

Every mutating subcommand re-verifies its safety invariant AT ACTION TIME and
refuses (nonzero) on violation — safety never depends on the agent reasoning
correctly. There is NO code path that force-pushes, resets/rebases master, or
merges a failing tree (those primitives simply do not exist here; the shelled
tools own them and enforce ff-only / red-no-op themselves).

Exit codes:
  0  success / healthy (incl. red_no_op, idle)
  2  usage error
  3  refused: a live OTHER holder owns the lock (stand down)
  4  refused: another host is armed (host-preflight; stand down)
  6  refused: invariant violation (would-mutate guard tripped)
  7  apply_failed / smoke-fail (terminal batch failure; feeds FAILURE breaker)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))

# Module logger. The lander's mandate is "fail loud": every external command
# (gh, git, bash release_deploy.sh, the batch/drainer/lock scripts) that fails has
# its returncode + stderr logged here, instead of being silently swallowed into a
# happy-path JSON default. Diagnostics also go to the append-only audit log.
log = logging.getLogger("landing_lander")
if not log.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("landing-lander[%(levelname)s] %(message)s"))
    log.addHandler(_h)
    log.setLevel(os.environ.get("LANDING_LANDER_LOG_LEVEL", "WARNING").upper())
REPO_ROOT_GUESS = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))

sys.path.insert(0, HERE)
import lander_state as ls  # noqa: E402

# --------------------------------------------------------------------------- #
# Reused-tool paths (resolved relative to repo root at call time so a worktree or
# a test sandbox can redirect them).
# --------------------------------------------------------------------------- #
LOCK_BASENAME = "landing-lander.lock"  # distinct from the general orchestrator lock
ACTIVE_OWNER_BASENAME = "active-owner.json"

# How long a failed batch's source PRs stay on a batching cooldown (the drain skips
# re-batching them; the serial floor lands them individually). Default 2h.
BATCH_COOLDOWN_S = float(os.environ.get("LANDING_LANDER_BATCH_COOLDOWN_S", "7200"))

# INFRA-FAILURE CLASSIFICATION.
# A batch can fail to merge for two very different reasons:
#   * INFRASTRUCTURE — the failure is a property of `master` or the environment,
#     NOT of any source PR: the merged candidate's baseline was already red on
#     `master` (BASELINE_RED), `master` moved mid-assembly so the candidate is
#     stale (CONFLICT_REBASE_REQUIRED / stale base), or the pre-dispatch
#     master-freshness gate could not settle the candidate on the new tip
#     (freshness_gate_conflict). Every source in the batch is INNOCENT; cooling
#     them down (skipping re-batch) and — far worse — later routing them to
#     `repair-requested` punishes innocent PRs for a broken baseline / a
#     fast-lane that moved master. Rebuild on the fresh/repaired base instead.
#   * SOURCE-ATTRIBUTABLE — a source conflicts with the base or with a peer, a
#     source breaks combined validation, or a bisect isolates it. A batching
#     cooldown (local state) is warranted so the drain does not immediately
#     re-batch the same failing set; the serial floor lands them individually and
#     isolates the genuinely bad one.
#
# Infra failures must NEVER count toward any per-source cooldown/deferral. These
# tokens are matched case-insensitively as substrings against every status /
# reason / error string a queue payload or recovery `kind` surfaces, so an infra
# marker appearing anywhere in the signal classifies the whole batch as infra.
INFRA_FAILURE_TOKENS = (
    "baseline_red",  # queue classification: master baseline already red
    "conflict_rebase_required",  # master moved -> candidate is stale
    "stale_base",  # non-queue stale-base doctor status
    "stale-base",
    "freshness_gate_conflict",  # pre-dispatch master-freshness gate could not settle
)


def _is_infra_failure(*signals: str | None) -> bool:
    """True iff any signal carries an INFRASTRUCTURE-failure marker (see
    ``INFRA_FAILURE_TOKENS``). Signals are recovery ``kind`` strings
    (``not_queue_owned:<status>``), raw queue statuses, ``dropped`` reasons, or
    error text. Matched case-insensitively as substrings so, e.g.,
    ``not_queue_owned:CONFLICT_REBASE_REQUIRED`` classifies as infra. An infra
    failure must NOT cool down / defer its (innocent) source PRs."""
    blob = " ".join(str(s) for s in signals if s).lower()
    return any(token in blob for token in INFRA_FAILURE_TOKENS)


# The engine (batch_land.select) drops a cooled-down source with this exact reason
# (see batch_land.py: Exclusion(..., "batch cooldown", ...)). It is a TRANSIENT
# local-state backoff, never a defect — it must never be routed to repair-requested.
COOLDOWN_DROP_REASON = "batch cooldown"


def _is_cooldown_drop(reason: str | None) -> bool:
    """True iff a dropped source's reason is the transient batching-cooldown
    exclusion (local-state backoff), which must NOT be relabeled/deferred."""
    return COOLDOWN_DROP_REASON in str(reason or "").lower()

# Modes.
MODE_SHADOW = "shadow"
MODE_ACTIVE = "active"

# Labels.
OWNER_FLAG_ENV = "LANDING_AGENT_OWNS_QUEUE"
LEGACY_READY_LABEL = "ready-to-land"
READY_LABEL = "ready-for-agent"
REPAIR_REQUESTED_LABEL = "repair-requested"
OPERATOR_HOLD_LABEL = "operator-hold"
# Integration PRs carry their own state label (label split): READY_LABEL means
# exactly "source PR waiting for owner intake". Transition: integrations opened
# before the split may still carry READY_LABEL; treat either as labeled.
INTEGRATION_LABEL = "landing-integration"
SELF_MANAGED_LABEL = "self-managed"


def _integration_diag_label(labels: set[str]) -> str:
    """Label to diagnose/queue an integration PR with: the one it carries."""
    return INTEGRATION_LABEL if INTEGRATION_LABEL in labels else READY_LABEL


# Owner-built integration branches (batch_land opens `batch-land/integration-*`;
# candidate-ref flows may use `landing-agent/*`). A PR on one of these is an
# integration, never a source, whatever labels it carries.
INTEGRATION_BRANCH_PREFIXES = ("batch-land/", "landing-agent/")


def _is_integration_branch(head_ref_name: str | None) -> bool:
    return bool(head_ref_name) and head_ref_name.startswith(INTEGRATION_BRANCH_PREFIXES)

# Hardcoded deploy workflow names — the lander can target NO other workflow (§3).
BACKEND_DEPLOY_WF = "backend-deploy.yml"
FRONTEND_DEPLOY_WF = "frontend-deploy.yml"

# Exit codes.
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_LOCK_REFUSED = 3
EXIT_HOST_REFUSED = 4
EXIT_INVARIANT = 6
EXIT_TERMINAL_FAIL = 7

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


# --------------------------------------------------------------------------- #
# Path resolution helpers (all overridable for tests).
# --------------------------------------------------------------------------- #
def _repo_root(arg: str | None) -> str:
    if arg:
        return os.path.abspath(arg)
    env = os.environ.get("LANDING_LANDER_REPO_ROOT")
    if env:
        return os.path.abspath(env)
    return REPO_ROOT_GUESS


def lock_path(repo_root: str) -> str:
    env = os.environ.get("LANDING_LANDER_LOCK")
    if env:
        return env
    # Shared across linked worktrees (ls.shared_state_root): a lock taken from a
    # Codex/Claude task worktree must be visible from every other worktree.
    return os.path.join(ls.shared_state_root(repo_root), ".local-state", LOCK_BASENAME)


def active_owner_path(repo_root: str) -> str:
    env = os.environ.get("LANDING_LANDER_ACTIVE_OWNER")
    if env:
        return env
    return os.path.join(
        ls.shared_state_root(repo_root), ".local-state", "landing-lander", ACTIVE_OWNER_BASENAME
    )


def _tool(repo_root: str, rel: str, env_override: str | None = None) -> str:
    if env_override:
        v = os.environ.get(env_override)
        if v:
            return v
    return os.path.join(repo_root, rel)


def batch_land_path(repo_root: str) -> str:
    return _tool(
        repo_root, ".agents/skills/batch-land/scripts/batch_land.py", "LANDING_LANDER_BATCH_LAND"
    )


def pr_landing_path(repo_root: str) -> str:
    return _tool(repo_root, ".github/scripts/pr_landing.py", "LANDING_LANDER_PR_LANDING")


def drainer_path(repo_root: str) -> str:
    return _tool(
        repo_root,
        ".agents/skills/batch-land/scripts/landing_batch_drainer.py",
        "LANDING_LANDER_DRAINER",
    )


def lock_script_path(repo_root: str) -> str:
    return _tool(repo_root, "scripts/claude_orchestrator_lock.py", "LANDING_LANDER_LOCK_SCRIPT")


def release_deploy_path(repo_root: str) -> str:
    return _tool(
        repo_root,
        ".agents/skills/release-deploy/scripts/release_deploy.sh",
        "LANDING_LANDER_RELEASE_DEPLOY",
    )


def landing_policy_dir(repo_root: str) -> str:
    return os.path.join(repo_root, ".github", "scripts")


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def owner_flag_enabled(repo_root: str) -> bool:
    """Return true only when the repo-level owner-mode flag is enabled.

    Prefer the shared label helper when available so CLI and workflow behavior
    agree. The env var wins to keep local tests and emergency operator checks
    explicit. Fail closed for active mutation.
    """
    env_value = os.environ.get(OWNER_FLAG_ENV)
    if env_value is not None:
        return _truthy(env_value)
    scripts_dir = landing_policy_dir(repo_root)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import landing_agent_labels  # type: ignore

        return bool(landing_agent_labels.repo_owner_flag_enabled(cwd=Path(repo_root)))
    except Exception as exc:  # noqa: BLE001 - fail closed on active mutation
        log.warning("owner flag check failed (%s); treating owner mode as disabled", exc)
        return False


# --------------------------------------------------------------------------- #
# Subprocess helper.
# --------------------------------------------------------------------------- #
def _run(
    cmd: list[str], *, cwd: str | None = None, env: dict | None = None
) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    except FileNotFoundError as exc:
        # The binary (gh / git / bash) is not on PATH. Surface a synthetic
        # nonzero result instead of crashing with a stack trace.
        log.warning("command not found: %s (%s)", cmd[0] if cmd else "?", exc)
        return subprocess.CompletedProcess(
            cmd, 127, stdout="", stderr=f"{cmd[0] if cmd else '?'}: not found"
        )
    if proc.returncode != 0:
        log.warning(
            "command rc=%s: %s\nstderr: %s",
            proc.returncode,
            " ".join(cmd[:3]) + (" ..." if len(cmd) > 3 else ""),
            (proc.stderr or "").strip()[:2000],
        )
    return proc


def _last_json_obj(text: str) -> dict | None:
    """Extract the LAST top-level JSON object from arbitrary command output.

    The reused engines (batch_land.py render_json, landing_batch_drainer.py public
    report, batch_land reconcile) all print with ``json.dumps(..., indent=2)`` —
    MULTI-LINE objects whose last line is just ``}``. A naive "last non-empty line"
    parser returns None for those, which silently degrades the whole decision
    surface to ``{}``. This brace-balances across newlines and returns the last
    complete top-level object, so the lander reads the engines' REAL contract.
    """
    text = text or ""
    objs: list[dict] = []
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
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
                    chunk = text[start : i + 1]
                    try:
                        obj = json.loads(chunk)
                        if isinstance(obj, dict):
                            objs.append(obj)
                    except ValueError:
                        pass
                    start = -1
    return objs[-1] if objs else None


# Backwards-compatible alias (the test harness references _last_json_line).
def _last_json_line(text: str) -> dict | None:
    return _last_json_obj(text)


def _pr_num(item):
    """Extract a PR number from an engine list item. The REAL engines
    (batch_land render_json, drainer would_batch) key it as ``number``; older
    stubs used ``pr``. Accept a bare int too."""
    if isinstance(item, dict):
        return item.get("number", item.get("pr"))
    return item


def _pr_numbers(items) -> list:
    return [_pr_num(i) for i in (items or [])]


# --------------------------------------------------------------------------- #
# landing_policy (read-only import for the gather double-guard).
# --------------------------------------------------------------------------- #
# Always-on supplement covering the BROAD prefixes that landing_policy
# intentionally does NOT flag. landing_policy.sensitive_paths() matches only a
# fixed SENSITIVE_WORKFLOW_EXACT list + SENSITIVE_INFRA_PREFIXES; a generic NEW
# `.github/workflows/foo.yml` returns []. These prefixes therefore run
# UNCONDITIONALLY (not as a "policy unavailable" fallback) so the gather guard
# treats EVERY workflow/infra-terraform file as sensitive regardless of the
# narrower policy list. Do NOT gate this on `pol is None` — that would silently
# open the gather guard to all generic workflow PRs.
ALWAYS_SENSITIVE_PREFIXES = (".github/workflows/", "infra/terraform/")

# Non-production workflows the operator approved for agent-managed landing:
# lint/docs CI + notification-only files with no production credentials. The
# exception is DOUBLE-KEYED: a path must be in this literal list AND confirmed
# live by landing_policy (trusted-queue supported and not sensitive) to clear
# the guard. Policy import failure therefore stays fail-closed, and a policy
# rollback (removing a file from the allowlist) re-blocks it here automatically.
NON_PRODUCTION_WORKFLOW_EXCEPTIONS = frozenset(
    {
        ".github/workflows/frontend-ci.yml",
        ".github/workflows/docs-kb-ci.yml",
        ".github/workflows/zizmor.yml",
        ".github/workflows/master-merge-notification.yml",
        ".github/workflows/backend-ci.yml",
        ".github/workflows/backend-full-tests.yml",
        ".github/workflows/landing-queue-stale-label.yml",
    }
)


def _load_landing_policy(repo_root: str):
    pdir = landing_policy_dir(repo_root)
    if pdir not in sys.path:
        sys.path.insert(0, pdir)
    try:
        import landing_policy  # type: ignore

        return landing_policy
    except ImportError as exc:
        log.warning("landing_policy import failed (%s); using always-on prefix guard only", exc)
        return None


def _paths_are_sensitive(repo_root: str, paths: list[str]) -> bool:
    """Gather double-guard: a PR touching infra / .github/workflows / sensitive
    workflow exact paths is NEVER eligible (label-independent).

    Security guard — fails CLOSED. If the authoritative landing_policy predicate
    cannot be imported OR raises, we still apply the broad ALWAYS_SENSITIVE_PREFIXES
    guard AND log loudly, so a transient policy error can never silently downgrade
    a sensitive PR into the eligible set."""
    pol = _load_landing_policy(repo_root)

    def _cleared_non_prod_workflow(p: str) -> bool:
        """Double-keyed exception: literal list AND live policy confirmation.
        No policy module (or a policy error) => NOT cleared (fail closed)."""
        if p not in NON_PRODUCTION_WORKFLOW_EXCEPTIONS or pol is None:
            return False
        try:
            return not pol.sensitive_paths([p]) and pol.trusted_queue_supported_path(p)
        except Exception as exc:  # noqa: BLE001 - guard must not crash gather
            log.error("landing_policy exception check raised (%s); keeping %s sensitive", exc, p)
            return False

    # (1) Broad prefix guard — ALWAYS applied (covers generic workflow/infra files
    # the narrow policy list does not enumerate). Only the double-keyed
    # non-production workflow exceptions clear it.
    for p in paths:
        if any(p.startswith(pre) for pre in ALWAYS_SENSITIVE_PREFIXES):
            if _cleared_non_prod_workflow(p):
                continue
            return True
    # (2) Authoritative policy predicate (catches additional exact/infra roots).
    if pol is not None:
        try:
            if pol.sensitive_paths(paths):
                return True
        except Exception as exc:  # noqa: BLE001 - security guard must not crash gather
            # Fail CLOSED: a policy error is treated as "could not clear this PR".
            log.error("landing_policy.sensitive_paths raised (%s); treating PR as sensitive", exc)
            return True
    return False


# --------------------------------------------------------------------------- #
# Lock (atomic in-process O_EXCL acquire; the lander adds NO merge/ff logic).
# --------------------------------------------------------------------------- #
# Why the lander does NOT rely on the reused claude_orchestrator_lock.py for
# mutual exclusion or heartbeat (verified against scripts/claude_orchestrator_lock.py):
#   * `cmd_acquire` writes the INVOKING subprocess pid. When the lander shells the
#     script the subprocess exits immediately, so the stored pid is dead and
#     `_holder_is_live` (os.kill(pid,0)) returns False — a second pass would steal
#     the lock and run `land` concurrently (two integration PRs). No mutual
#     exclusion at all under the shell-each-time model.
#   * `cmd_heartbeat` refuses unless `existing.pid == os.getpid()` of the heartbeat
#     subprocess, which is NEVER true shell-each-time, so heartbeat is a permanent
#     no-op and a legitimately-long pass can have its lock judged stale.
# So the lander acquires its OWN atomic O_EXCL token, held by THIS lander process
# for the LIFETIME of the pass, and writes heartbeat_ts directly via the atomic
# writer keyed on session_hint. The lander process pid is alive for the whole pass,
# so liveness/staleness are meaningful. (Spec §6 / §12 Q1 / adversarial #12-lock.)
# The reused script remains the source of truth for the GENERAL orchestrator lock;
# the lander only borrows its on-disk schema and stale-window default.

# Module-global handle to the O_EXCL sidecar fd held for the pass lifetime.
_LOCK_FD: int | None = None


def _lock_session(repo_root: str) -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _read_lock_file(repo_root: str) -> dict | None:
    try:
        with open(lock_path(repo_root), encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _holder_is_live(data: dict | None, *, stale_seconds: float) -> bool:
    """A holder is live iff its pid (if local-host) is alive AND its heartbeat is
    fresh. For a non-local host we cannot evaluate the pid, so we trust
    heartbeat-freshness only — but the single-armed-host rule (host-preflight)
    makes a non-local holder a stand-down case regardless."""
    if not data:
        return False
    ts = data.get("heartbeat_ts")
    if not isinstance(ts, (int, float)):
        return False  # no/garbage heartbeat -> takeable (a never-heartbeating wedge)
    if (time.time() - float(ts)) >= stale_seconds:
        return False  # stale
    host = (data.get("session_hint") or "").split(":")[0]
    # Prefer the explicit `pid` field; fall back to the pid embedded in session_hint.
    pid = data.get("pid")
    if not isinstance(pid, int):
        try:
            pid = int((data.get("session_hint") or "").split(":")[-1])
        except ValueError:
            pid = None
    if host == socket.gethostname() and isinstance(pid, int):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False  # local holder is dead
        except (PermissionError, OSError):
            return True
    return True


def _write_lock_file(repo_root: str, *, acquired_ts: float | None = None) -> None:
    now = time.time()
    payload = {
        "pid": os.getpid(),
        "heartbeat_ts": now,
        "acquired_ts": acquired_ts if acquired_ts is not None else now,
        "session_hint": _lock_session(repo_root),
    }
    ls._atomic_write(lock_path(repo_root), json.dumps(payload, separators=(",", ":")))


def _token_holder_dead(token_path: str) -> bool:
    """True iff the token records a holder on THIS host whose pid is dead. Lets a
    KILLED run's token be reclaimed immediately instead of waiting out the stale
    window (a hard-killed drain otherwise orphans the token for `stale_seconds`).
    Empty/unparseable/non-local/alive -> False, preserving the race-safe token_age
    behavior (a sibling that just created the token but has not written it yet)."""
    try:
        with open(token_path, encoding="utf-8") as fh:
            sess = fh.read().strip()
    except OSError:
        return False
    if not sess or ":" not in sess:
        return False  # not yet written (acquire race) -> be cautious, not "dead"
    host, _, pid_s = sess.rpartition(":")
    if host != socket.gethostname() or not pid_s.isdigit():
        return False  # non-local holder -> cannot evaluate pid; defer to age/heartbeat
    try:
        os.kill(int(pid_s), 0)
    except ProcessLookupError:
        return True  # local holder is dead -> reclaimable now
    except (PermissionError, OSError):
        return False  # exists but not ours to signal -> treat as alive
    return False  # alive


def lock_acquire(repo_root: str, *, stale_seconds: float) -> tuple[bool, dict]:
    """ATOMIC acquire (adversarial #12-lock): hold an O_CREAT|O_EXCL sidecar token
    for the lifetime of the pass, then re-read and assert ownership before
    proceeding. If a live OTHER holder owns the lock, refuse (stand down)."""
    global _LOCK_FD
    if _LOCK_FD is not None:
        return True, {"already_held": True}

    existing = _read_lock_file(repo_root)
    if existing is not None and existing.get("session_hint") != _lock_session(repo_root):
        if _holder_is_live(existing, stale_seconds=stale_seconds):
            return False, {
                "refused": "live other holder",
                "holder": existing.get("session_hint"),
                "heartbeat_age_s": round(time.time() - float(existing.get("heartbeat_ts", 0)), 2),
            }
        log.warning("taking over stale/dead lander lock (prev %s)", existing.get("session_hint"))

    token = lock_path(repo_root) + ".token"
    os.makedirs(os.path.dirname(token) or ".", exist_ok=True)
    # The O_EXCL token is the atomic gate. Whoever creates it wins; a racing
    # second pass on the same host fails with EEXIST and stands down.
    try:
        fd = os.open(token, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        # Token present. A racing sibling may have JUST created the token and not yet
        # written the lock file, so `existing` (read above) can be None even though a
        # live acquirer holds the token RIGHT NOW. Decide reclaim on the TOKEN's own
        # age, never on `existing` alone: a FRESH token => a live sibling is
        # acquiring/holding => stand down (closes the acquire race where the holder
        # created the token before writing the lock file). Reclaim only a token that
        # is BOTH older than the stale window AND has no live lock-file holder, so a
        # long-but-alive pass that is still heartbeating is never stolen.
        fresh = _read_lock_file(repo_root)  # re-read: the holder may have written it by now
        holder_live = (
            fresh is not None
            and fresh.get("session_hint") != _lock_session(repo_root)
            and _holder_is_live(fresh, stale_seconds=stale_seconds)
        )
        try:
            token_age = time.time() - os.path.getmtime(token)
        except OSError:
            token_age = 0.0  # token vanished mid-check -> treat as contended, refuse
        # A token whose recorded holder is a DEAD local pid is reclaimable
        # immediately (a hard-killed run), regardless of token_age.
        token_dead = _token_holder_dead(token)
        if (holder_live or token_age < stale_seconds) and not token_dead:
            return False, {
                "refused": "live other holder (token held)",
                "token_age_s": round(token_age, 2),
            }
        log.warning(
            "reclaiming stale/dead lander token (age %.0fs, holder_dead=%s)", token_age, token_dead
        )
        try:
            os.unlink(token)
            fd = os.open(token, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except (FileExistsError, OSError) as exc:
            return False, {"refused": f"could not reclaim stale token ({exc})"}
    os.write(fd, f"{_lock_session(repo_root)}\n".encode())
    _LOCK_FD = fd

    _write_lock_file(repo_root)
    # Re-read and ASSERT ownership after the write (defeat a read-then-write race).
    check = _read_lock_file(repo_root)
    if not check or check.get("session_hint") != _lock_session(repo_root):
        _release_token(repo_root)
        return False, {"refused": "ownership assertion failed after write (raced)"}
    return True, {"acquired": True, "holder": _lock_session(repo_root)}


def _release_token(repo_root: str) -> None:
    global _LOCK_FD
    if _LOCK_FD is not None:
        try:
            os.close(_LOCK_FD)
        except OSError:
            pass
        _LOCK_FD = None
    token = lock_path(repo_root) + ".token"
    try:
        with open(token, encoding="utf-8") as fh:
            holder = fh.readline().strip()
    except OSError:
        return
    if holder != _lock_session(repo_root):
        return
    try:
        os.unlink(token)
    except OSError:
        pass


def lock_status(repo_root: str) -> dict:
    data = _read_lock_file(repo_root)
    if not data:
        return {"held": False, "pid": None, "age_s": None, "_rc": 0}
    age = None
    ts = data.get("heartbeat_ts")
    if isinstance(ts, (int, float)):
        age = round(time.time() - float(ts), 2)
    live = _holder_is_live(data, stale_seconds=1800.0)
    return {
        "held": True,
        "pid": data.get("pid"),
        "session_hint": data.get("session_hint"),
        "age_s": age,
        "live": live,
        "ours": data.get("session_hint") == _lock_session(repo_root),
        "_rc": 0,
    }


def lock_held_by_us(repo_root: str) -> bool:
    """Ownership keyed on the lander's stable session string (host:pid)."""
    if os.environ.get("LANDING_LANDER_SKIP_LOCK_CHECK") == "1":
        return True
    data = _read_lock_file(repo_root)
    if not data:
        return False
    return data.get("session_hint") == _lock_session(repo_root)


def lock_heartbeat(repo_root: str) -> bool:
    """Bump heartbeat_ts IFF we hold the lock. Writes directly via the atomic
    writer keyed on session_hint (NOT the reused script's pid-keyed heartbeat,
    which is a no-op under shell-each-time). Returns False if we do not hold it."""
    data = _read_lock_file(repo_root)
    if not data or data.get("session_hint") != _lock_session(repo_root):
        log.warning(
            "heartbeat: we do not hold the lock (holder=%s)",
            None if not data else data.get("session_hint"),
        )
        return False
    _write_lock_file(repo_root, acquired_ts=data.get("acquired_ts"))
    return True


def lock_release(repo_root: str) -> None:
    """Release only if the lock's session_hint is ours; also drop the O_EXCL token."""
    data = _read_lock_file(repo_root)
    if data and data.get("session_hint") == _lock_session(repo_root):
        try:
            os.unlink(lock_path(repo_root))
        except OSError:
            pass
    _release_token(repo_root)


# --------------------------------------------------------------------------- #
# Active Codex owner marker.
# --------------------------------------------------------------------------- #
def _active_owner_session(args) -> str | None:
    value = (
        getattr(args, "session_id", None)
        or os.environ.get("LANDING_LANDER_SESSION_ID")
        or os.environ.get("CODEX_THREAD_ID")
    )
    value = str(value or "").strip()
    return value or None


def _read_active_owner(repo_root: str) -> dict | None:
    try:
        with open(active_owner_path(repo_root), encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def active_owner_claim(repo_root: str, args, *, phase: str) -> bool:
    """Record which Codex session owns this active lander pass.

    This is intentionally not the primary lock. The O_EXCL local lock prevents
    concurrent local processes. This marker catches a resumed stale process after
    a sleep/standby gap: a newer lander can overwrite the marker after acquiring
    the lock, and the old process must stop when it wakes and sees a mismatch.
    """
    if not _is_active(args):
        return False
    session_id = _active_owner_session(args)
    if not session_id:
        return False
    existing = _read_active_owner(repo_root)
    started_at = (
        existing.get("started_at")
        if existing and existing.get("session_id") == session_id
        else time.time()
    )
    payload = {
        "session_id": session_id,
        "session_name": getattr(args, "session_name", "") or "",
        "session_source": getattr(args, "session_source", "") or "",
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "phase": phase,
        "started_at": started_at,
        "updated_at": time.time(),
    }
    os.makedirs(os.path.dirname(active_owner_path(repo_root)) or ".", exist_ok=True)
    ls._atomic_write(active_owner_path(repo_root), json.dumps(payload, separators=(",", ":")))
    return True


def active_owner_current(repo_root: str, args) -> tuple[bool, str | None]:
    """Return false when a stale resumed session no longer owns active work."""
    if not _is_active(args):
        return True, None
    session_id = _active_owner_session(args)
    if not session_id:
        return True, None
    data = _read_active_owner(repo_root)
    if not data:
        return False, "active owner marker missing"
    if data.get("session_id") != session_id:
        return (
            False,
            f"active owner changed to {data.get('session_id')!r}",
        )
    return True, None


def active_owner_touch(repo_root: str, args, *, phase: str) -> tuple[bool, str | None]:
    """Refresh this session's active-owner marker without stealing ownership."""
    if not _is_active(args):
        return True, None
    session_id = _active_owner_session(args)
    if not session_id:
        return True, None
    data = _read_active_owner(repo_root)
    if not data:
        return False, "active owner marker missing"
    if data.get("session_id") != session_id:
        return False, f"active owner changed to {data.get('session_id')!r}"
    data.update(
        {
            "session_name": getattr(args, "session_name", "") or "",
            "session_source": getattr(args, "session_source", "") or "",
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "phase": phase,
            "updated_at": time.time(),
        }
    )
    os.makedirs(os.path.dirname(active_owner_path(repo_root)) or ".", exist_ok=True)
    ls._atomic_write(active_owner_path(repo_root), json.dumps(data, separators=(",", ":")))
    return True, None


def active_owner_release(repo_root: str, args) -> None:
    session_id = _active_owner_session(args)
    if not session_id:
        return
    data = _read_active_owner(repo_root)
    if data and data.get("session_id") == session_id:
        try:
            os.unlink(active_owner_path(repo_root))
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Credential readability (PAT vs gh OAuth reported DISTINCTLY, adversarial #18).
# --------------------------------------------------------------------------- #
def _pat_readable(repo_root: str) -> bool:
    if os.environ.get("LANDING_LANDER_FAKE_PAT_READABLE") is not None:
        return os.environ["LANDING_LANDER_FAKE_PAT_READABLE"] == "1"
    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return True
    service = os.environ.get(
        "LANDING_GITHUB_TOKEN_KEYCHAIN_SERVICE", "YOUR_GITHUB_TOKEN_KEYCHAIN_SERVICE"
    )
    if shutil.which("security") is None:
        return False
    proc = _run(["security", "find-generic-password", "-s", service, "-w"])
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _read_pat(repo_root: str) -> str | None:
    if os.environ.get("LANDING_LANDER_FAKE_PAT_READABLE") == "0":
        return None  # test seam: explicit "no readable PAT"
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if tok:
        return tok
    service = os.environ.get(
        "LANDING_GITHUB_TOKEN_KEYCHAIN_SERVICE", "YOUR_GITHUB_TOKEN_KEYCHAIN_SERVICE"
    )
    if shutil.which("security") is None:
        return None
    proc = _run(["security", "find-generic-password", "-s", service, "-w"])
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _gh_oauth_readable(repo_root: str) -> bool:
    if os.environ.get("LANDING_LANDER_FAKE_GH_OAUTH_READABLE") is not None:
        return os.environ["LANDING_LANDER_FAKE_GH_OAUTH_READABLE"] == "1"
    if shutil.which("gh") is None:
        return False
    return _run(["gh", "auth", "status"]).returncode == 0


# --------------------------------------------------------------------------- #
# git ground-truth helpers (read-only).
# --------------------------------------------------------------------------- #
def _origin_master_tip(repo_root: str) -> tuple[str | None, str | None]:
    """Return (tip_sha, error). On git/network failure tip is None and error
    holds the ls-remote stderr so callers can DISTINGUISH 'could not determine
    origin/master' from 'sha is genuinely not an ancestor'."""
    if os.environ.get("LANDING_LANDER_FAKE_MASTER_TIP"):
        return os.environ["LANDING_LANDER_FAKE_MASTER_TIP"], None
    proc = _run(["git", "ls-remote", "origin", "master"], cwd=repo_root)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or f"git ls-remote rc={proc.returncode}"
        log.error("could not determine origin/master tip: %s", err)
        return None, err
    line = proc.stdout.strip().split("\n")[0] if proc.stdout.strip() else ""
    sha = line.split("\t")[0] if line else None
    if not sha:
        return None, "git ls-remote origin master returned no ref"
    return sha, None


def _refresh_origin_master(repo_root: str) -> tuple[bool, str | None]:
    """Fetch origin/master unless tests supply a fake master tip."""
    if os.environ.get("LANDING_LANDER_FAKE_MASTER_TIP"):
        return True, None
    proc = _run(["git", "fetch", "-q", "origin", "master"], cwd=repo_root)
    if proc.returncode == 0:
        return True, None
    err = (proc.stderr or proc.stdout or "").strip() or f"git fetch rc={proc.returncode}"
    return False, err


def _is_ancestor(repo_root: str, ancestor: str, descendant: str) -> bool:
    """True iff `ancestor` is an ancestor-or-equal of `descendant`. NOTE: a git
    error also returns False (fail-closed). Callers that must distinguish a real
    'not an ancestor' from a git failure should resolve the tip first via
    _origin_master_tip (which surfaces its error)."""
    if os.environ.get("LANDING_LANDER_FAKE_ANCESTOR") is not None:
        return os.environ["LANDING_LANDER_FAKE_ANCESTOR"] == "1"
    proc = _run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=repo_root)
    # rc 0 = ancestor; rc 1 = not ancestor; rc >1 = git error (already logged by _run).
    return proc.returncode == 0


# --------------------------------------------------------------------------- #
# Mode / mutation guard. The single chokepoint every mutating action passes.
# --------------------------------------------------------------------------- #
def _mode(args) -> str:
    return getattr(args, "mode", MODE_SHADOW) or MODE_SHADOW


def _is_active(args) -> bool:
    return _mode(args) == MODE_ACTIVE


def foreign_live_lease_refusal(repo_root: str, args) -> str | None:
    """Refusal string when a LIVE owner lease (landing_owner_guard.py) belongs to a
    DIFFERENT agent. This closes the non-owner bypass where a source-side session
    invoked active `land`/`drain` directly while the reasoning owner was alive
    (singleton integrations #1995/#1997 were opened that way). No lease, or a
    stale lease, does not block — manual operator runs stay possible when nobody
    is on duty."""
    if os.environ.get("LANDING_LANDER_SKIP_LEASE_CHECK") == "1":
        return None
    try:
        import landing_owner_guard as guard
    except ImportError:
        return None
    try:
        info = guard.evaluate(repo_root)
    except Exception as exc:  # noqa: BLE001 - a broken lease file must not wedge the lander
        log.warning("owner lease unreadable (%s); continuing without lease gate", exc)
        return None
    if info.get("verdict") not in guard.LIVE_VERDICTS:
        return None
    lease = info.get("lease") or {}
    lease_agent = str(lease.get("agent_id") or "").strip()
    ours = _active_owner_session(args) or ""
    if lease_agent and lease_agent != ours:
        return (
            f"owner lease held by live agent {lease_agent!r} (phase {lease.get('phase')!r}, "
            f"{info.get('seconds_since_activity')}s since activity); stand down and route "
            "source PRs via pr_landing.py land, or take over a stale owner via "
            "landing_owner_guard.py claim --takeover"
        )
    return None


def _owner_lease_summary(repo_root: str) -> dict | None:
    """Compact owner-lease view for `status --json` (verdict + identity only)."""
    try:
        import landing_owner_guard as guard
    except ImportError:
        return None
    try:
        info = guard.evaluate(repo_root)
    except Exception as exc:  # noqa: BLE001 - status must never crash on a bad lease file
        return {"verdict": "unreadable", "error": str(exc)}
    lease = info.get("lease") or {}
    return {
        "verdict": info.get("verdict"),
        "agent_id": lease.get("agent_id"),
        "surface": lease.get("surface"),
        "session_name": lease.get("session_name"),
        "phase": lease.get("phase"),
        "note": lease.get("note"),
        "seconds_since_activity": info.get("seconds_since_activity"),
        "may_claim": info.get("may_claim"),
    }


def _owner_args(args, **fields) -> argparse.Namespace:
    """Internal-call Namespace that PRESERVES the outer session identity, so the
    lease gate recognizes the owner's own follow-up mutations (reconcile after a
    merge, orphan sweeps, recovery closes) instead of refusing them as foreign."""
    return argparse.Namespace(
        mode=MODE_ACTIVE,
        session_id=getattr(args, "session_id", None),
        session_name=getattr(args, "session_name", "") or "",
        session_source=getattr(args, "session_source", "") or "",
        json=True,
        **fields,
    )


def mutation_preconditions(
    repo_root: str, args, *, dim: str | None = None
) -> tuple[bool, str | None]:
    """Common refuse-on-violation gate for EVERY mutating subcommand (§3 footer):
      (i)  owner-mode repo flag is enabled for active queue ownership,
      (ia) no LIVE owner lease held by a different agent,
      (ii) host-preflight clean (no other armed host),
      (iii) we hold the lock,
      (iv) the relevant breaker is not tripped.
    Returns (ok, refusal_reason)."""
    # (i) owner-mode flag.
    if _is_active(args) and not owner_flag_enabled(repo_root):
        return (
            False,
            f"{OWNER_FLAG_ENV} is not enabled; old queue ownership remains active",
        )
    # (ia) owner lease held by someone else and still live -> refuse.
    if _is_active(args):
        lease_refusal = foreign_live_lease_refusal(repo_root, args)
        if lease_refusal:
            return False, lease_refusal
    # (ii) host-preflight.
    others = ls.other_armed_hosts(repo_root, this_host=socket.gethostname())
    if others:
        return False, f"another host armed: {others[0]} (host-preflight refuse)"
    # (iii) lock ownership (skippable only for tests via env, never in active prod path).
    if os.environ.get("LANDING_LANDER_SKIP_LOCK_CHECK") != "1":
        if not lock_held_by_us(repo_root):
            return False, "lock not held by us"
    # (iv) breaker.
    state = ls.load_state(repo_root)
    if ls.breaker_tripped(state, dim=dim):
        b = ls.breaker_summary(state)
        return False, f"breaker tripped ({b['kind']}): {b['context']}"
    return True, None


def _shadow_block(args, action: str) -> dict | None:
    """In shadow mode, return a 'would-do' record instead of acting."""
    if _is_active(args):
        return None
    return {"mode": MODE_SHADOW, "would": action, "acted": False}


# --------------------------------------------------------------------------- #
# Audit wrapper.
# --------------------------------------------------------------------------- #
def _audit(repo_root: str, *, subcommand: str, phase: str, mode: str, **extra) -> None:
    ls.append_audit(repo_root, {"subcommand": subcommand, "phase": phase, "mode": mode, **extra})


# --------------------------------------------------------------------------- #
# Slack alert (reuse batch_drainer_watchdog.post_slack).
# --------------------------------------------------------------------------- #
def _post_slack(repo_root: str, text: str) -> bool:
    """Post to #your-alerts-channel via the reused watchdog. The notification path must
    NEVER fail silently — a breaker trip that stands down with no human alert is a
    worst case. We catch only the SPECIFIC expected failures (optional-module
    import, missing webhook env, and the watchdog's own network/HTTP error) and
    log each loudly so an alert-send failure is itself observable."""
    wpath = os.path.join(repo_root, ".agents", "skills", "batch-land", "scripts")
    if wpath not in sys.path:
        sys.path.insert(0, wpath)
    try:
        import batch_drainer_watchdog as wd  # type: ignore
    except ImportError as exc:
        log.error("slack alert FAILED to import batch_drainer_watchdog (%s): %r", exc, text)
        return False
    webhook = os.environ.get(wd.WEBHOOK_ENV)
    if not webhook:
        log.error("slack alert NOT SENT: %s unset. text=%r", wd.WEBHOOK_ENV, text)
        return False
    try:
        ok = wd.post_slack(webhook, text)
    except Exception as exc:  # noqa: BLE001 - watchdog post_slack may raise urllib/HTTP errors
        log.error("slack post_slack raised (%s); alert NOT delivered: %r", exc, text)
        return False
    if not ok:
        log.error("slack post_slack returned False; alert NOT delivered: %r", text)
    return ok


# =========================================================================== #
# Subcommands.
# =========================================================================== #
def cmd_host_preflight(repo_root: str, args) -> int:
    others = ls.other_armed_hosts(repo_root, this_host=socket.gethostname())
    out = {
        "may_run": not others,
        "other_armed_host": others[0] if others else None,
    }
    print(json.dumps(out, separators=(",", ":")))
    return EXIT_OK if not others else EXIT_HOST_REFUSED


def cmd_gather(repo_root: str, args) -> int:
    """Eligible iff ready-for-agent AND NOT self-managed AND no sensitive path.
    Read-only by construction. Uses gh OAuth token, NOT the deploy PAT (#18)."""
    eligible: list[dict] = []
    skipped_self_managed: list[dict] = []
    skipped_sensitive: list[dict] = []

    try:
        prs = _gather_ready_prs(repo_root)
    except GatherSourceError as exc:
        _post_slack(
            repo_root, f"landing-lander: PR source UNREADABLE — {exc}. Standing down (not idle)."
        )
        out = {
            "error": "pr_source_unreadable",
            "detail": str(exc),
            "eligible": [],
            "skipped_self_managed": [],
            "skipped_sensitive": [],
        }
        _audit(repo_root, subcommand="gather", phase="gather", mode=_mode(args), error=str(exc))
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_TERMINAL_FAIL
    for pr in prs:
        labels = {lb.get("name") for lb in (pr.get("labels") or [])}
        number = pr.get("number")
        if SELF_MANAGED_LABEL in labels:
            skipped_self_managed.append({"pr": number})
            continue
        if READY_LABEL not in labels:
            continue
        paths = pr.get("files") or []
        if _paths_are_sensitive(repo_root, paths):
            skipped_sensitive.append({"pr": number, "paths": paths})
            continue
        eligible.append({"pr": number, "title": pr.get("title")})

    # gathered-vs-eligible delta (under-gather detector, #19).
    delta = {
        "ready_seen": sum(
            1 for p in prs if READY_LABEL in {lb.get("name") for lb in (p.get("labels") or [])}
        ),
        "eligible": len(eligible),
        "skipped_self_managed": len(skipped_self_managed),
        "skipped_sensitive": len(skipped_sensitive),
    }
    out = {
        "eligible": eligible,
        "skipped_self_managed": skipped_self_managed,
        "skipped_sensitive": skipped_sensitive,
        "gathered_vs_eligible_delta": delta,
    }
    _audit(repo_root, subcommand="gather", phase="gather", mode=_mode(args), delta=delta)
    print(json.dumps(out, separators=(",", ":")))
    return EXIT_OK


class GatherSourceError(RuntimeError):
    """The PR source (gh) could not be read. DISTINCT from 'no eligible PRs' so a
    broken gh / network / auth failure surfaces as a degraded stand-down with an
    alert, instead of silently masquerading as 'idle / nothing to do' while
    ready-for-agent PRs pile up unnoticed (#19/#25)."""


def _gather_ready_prs(repo_root: str) -> list[dict]:
    """Read the ready PR set via gh (OAuth token). Raises GatherSourceError when
    the source is unreadable (gh absent, rc!=0, or unparseable JSON) so the caller
    distinguishes a read failure from a genuinely-empty set. Test seam:
    LANDING_LANDER_FAKE_PRS points at a JSON file of PR dicts;
    LANDING_LANDER_FAKE_PRS_FAIL=1 forces the source-error path."""
    if os.environ.get("LANDING_LANDER_FAKE_PRS_FAIL") == "1":
        raise GatherSourceError("forced gh failure (test seam)")
    fake = os.environ.get("LANDING_LANDER_FAKE_PRS")
    if fake:
        try:
            with open(fake, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise GatherSourceError(f"could not read fake PR file ({exc})") from exc
        return _source_prs_only(data if isinstance(data, list) else [])
    if shutil.which("gh") is None:
        raise GatherSourceError("gh CLI not found on PATH (cannot read ready PRs)")
    proc = _run(
        [
            "gh",
            "pr",
            "list",
            "--label",
            READY_LABEL,
            "--state",
            "open",
            "--json",
            "number,title,labels,files,headRefName",
            "--limit",
            "100",
        ],
        cwd=repo_root,
    )
    if proc.returncode != 0:
        raise GatherSourceError((proc.stderr or "").strip() or f"gh pr list rc={proc.returncode}")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        raise GatherSourceError(f"gh pr list returned unparseable JSON ({exc})") from exc
    if not isinstance(data, list):
        raise GatherSourceError("gh pr list did not return a list")
    return _source_prs_only(data)


def _source_prs_only(data: list[dict]) -> list[dict]:
    """Filter a ready-labeled PR list down to true SOURCE PRs and normalize files.

    An owner integration PR that still carries READY_LABEL (an old-guidance owner
    added it, or a pre-split integration) is NOT a source waiting for batching.
    Excluding integration branches by construction means ready_count / gather
    never double-count an integration as ready intake — correctness does not
    depend on the agent remembering not to add the label."""
    sources = [pr for pr in data if not _is_integration_branch(pr.get("headRefName"))]
    # gh returns files as [{"path": ...}]; normalize to a list of paths.
    for pr in sources:
        files = pr.get("files")
        if files and isinstance(files[0], dict):
            pr["files"] = [f.get("path") for f in files if f.get("path")]
    return sources


def cmd_assemble(repo_root: str, args) -> int:
    """Integrate+validate the COMBINED tree in SCRATCH, never master. Mutates
    nothing (always batch_land --dry-run). Safe in BOTH shadow and active mode —
    assembly is inherently read-only."""
    max_size = args.max if args.max is not None else _env_int("LANDING_BATCH_MAX_SIZE", 10)
    cmd = [
        sys.executable,
        batch_land_path(repo_root),
        "--dry-run",
        "--json",
        "--repo-root",
        repo_root,
        "--max",
        str(max_size),
        "--required-label",
        READY_LABEL,
        "--fill-to-max",
        "--allow-conflicting-sources",
    ]
    if not _is_active(args):
        # Watch-only: merge-preview only -- skip the local test suite (CI validates the
        # combined tree at land time), mirroring the shadow path in cmd_pass.
        cmd.append("--skip-heavy")
    proc = _run(cmd, cwd=repo_root)
    payload = _last_json_obj(proc.stdout + "\n" + proc.stderr)
    if payload is None or proc.returncode != 0:
        # A crashed/garbled assembler must NOT report success: any caller keying on
        # exit code would see green while assembly is actually broken.
        out = {
            "error": "could not parse batch_land --dry-run JSON"
            if payload is None
            else f"batch_land --dry-run rc={proc.returncode}",
            "rc": proc.returncode,
            "stderr": (proc.stderr or "").strip()[:2000],
        }
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_TERMINAL_FAIL
    included = _pr_numbers(payload.get("included"))
    excluded = payload.get("excluded") or []
    conflicts = [
        {"pr": _pr_num(e), "reason": e.get("reason")}
        for e in excluded
        if (e.get("reason") or "").startswith("conflict")
    ]
    out = {
        "include": included,
        "exclude": [{"pr": _pr_num(e), "reason": e.get("reason")} for e in excluded],
        "green": (bool(payload.get("green")) if _is_active(args) else None),
        "validated": _is_active(
            args
        ),  # shadow = merge-preview (no local tests); CI validates at land
        "integration_sha": payload.get("integration_sha"),
        # red_no_op = nothing included and the combined tree is not green.
        "red_no_op": (not included) and not payload.get("green"),
        "conflicts": conflicts,
    }
    _audit(
        repo_root,
        subcommand="assemble",
        phase="assemble",
        mode=_mode(args),
        green=out["green"],
        n_include=len(out["include"]),
        n_exclude=len(out["exclude"]),
    )
    print(json.dumps(out, separators=(",", ":")))
    return EXIT_OK


def _land_core(repo_root: str, args) -> tuple[int, dict]:
    """Core land logic for the UNIFIER path. Returns (rc, result) where
    result['outcome'] is the CLASSIFIED engine outcome (landed | red_no_op |
    apply_failed | shadow_skipped | refused | usage). cmd_land prints it; cmd_pass
    /cmd_drain consume the outcome (NOT the bare rc, since landed and red_no_op
    both exit 0).

    ACTIVE mode shells ``batch_land.py --apply --skip-heavy --fill-to-max --max N
    --allow-conflicting-sources`` DIRECTLY (not the drainer): combine up to N
    ready-for-agent PRs into ONE integration PR, including DIRTY/CONFLICTING PRs
    that actually scratch-merge cleanly, WITHOUT running the heavy
    backend/frontend/docs lanes locally — the integration PR rides the SAME
    serial Landing Queue, which validates the combined tree on CI before it
    merges. ``batch_land.py``'s ``--json``
    (render_json) is the contract we read; unlike the drainer's public report it
    surfaces ``integration_pr`` AND ``integration_sha``, which we CAPTURE and RECORD
    in lander_state (``current_integration_pr`` / ``current_integration_sha`` /
    ``current_batch_members``) as the crash-safe drain-loop resume anchor.

    Safety (enforced by the shelled engine, not by this file): NEVER opens/lands a
    red tree (a red non-skipped lane keeps plan.green False -> red_no_op exit 0);
    ff-only; NEVER force/reset/rebase master."""
    block = _shadow_block(args, "land via batch_land.py --apply --skip-heavy --fill-to-max")
    if block is not None:
        _audit(repo_root, subcommand="land", phase="land", mode=MODE_SHADOW, acted=False)
        return EXIT_OK, {**block, "outcome": "shadow_skipped"}

    # Test seam: force a classified outcome (refused/usage/apply_failed) to exercise
    # the drain's handling of land refusals without racing real invariant checks.
    forced = os.environ.get("LANDING_LANDER_FAKE_LAND_OUTCOME")
    if forced:
        forced_rc = {
            "refused": EXIT_INVARIANT,
            "usage": EXIT_USAGE,
            "apply_failed": EXIT_TERMINAL_FAIL,
        }.get(forced, EXIT_OK)
        return forced_rc, {"outcome": forced, "refused": "forced by test seam"}

    ok, reason = mutation_preconditions(repo_root, args, dim=ls.BREAKER_FAILURE)
    if not ok:
        return EXIT_INVARIANT, {"refused": reason, "outcome": "refused"}

    if not (args.session_id and args.session_name and args.session_source):
        return EXIT_USAGE, {
            "error": "land --apply requires --session-id/--session-name/--session-source",
            "outcome": "usage",
        }

    _audit(repo_root, subcommand="land", phase="land", mode=MODE_ACTIVE, stage="before")

    max_size = args.max if args.max is not None else _env_int("LANDING_BATCH_MAX_SIZE", 10)
    cmd = [
        sys.executable,
        batch_land_path(repo_root),
        "--apply",
        "--skip-heavy",  # unifier: no local heavy run; CI validates on the serial queue
        "--fill-to-max",  # top up to N clean PRs even if some in between conflict
        "--allow-conflicting-sources",  # owner repair path: scratch-merge DIRTY/CONFLICTING
        "--repo-root",
        repo_root,
        "--max",
        str(max_size),
        "--required-label",
        READY_LABEL,
        "--session-id",
        args.session_id,
        "--session-name",
        args.session_name,
        "--session-source",
        args.session_source,
        "--json",
    ]
    # EXCLUDE the drain's batch-cooldown set so the engine does not re-batch a
    # just-failed set; the engine still computes its FIFO head/next race buffer on
    # the backlog AFTER removing these (so the next non-cooled PRs keep their
    # margin), and the serial floor lands the cooled ones individually.
    exclude = getattr(args, "exclude", None)
    if exclude:
        cmd += ["--exclude", ",".join(str(int(p)) for p in exclude)]
    proc = _run(cmd, cwd=repo_root)
    payload = _last_json_obj(proc.stdout + "\n" + proc.stderr) or {}
    outcome = _classify_drainer(payload, proc.returncode)

    # batch_land render_json keys: applied, red_no_op, integration_pr,
    # integration_sha, included ([{number,...}]). `would_batch`/`merged_prs` are the
    # drainer's older key names — accepted as fallbacks so a stub using either shape
    # still works.
    merged = _pr_numbers(
        payload.get("included") or payload.get("would_batch") or payload.get("merged_prs")
    )
    integration_pr = payload.get("integration_pr")
    integration_sha = payload.get("integration_sha")

    state = ls.load_state(repo_root)
    if outcome == "apply_failed":
        ls.record_failure(
            state, kind="apply_failed", context=str(payload.get("error") or proc.returncode)
        )
    else:
        # landed / red_no_op both reset FAILURE (never STALL).
        ls.reset_failure(state)
    if outcome == "landed" and integration_pr is not None:
        # Record the in-flight integration PR as the crash-safe resume anchor. The
        # drain loop reads this on restart to RESUME watching instead of opening a
        # duplicate batch.
        ls.set_current_integration(
            state, pr=int(integration_pr), sha=integration_sha, members=merged
        )
        state["last_batch"] = {
            "integration_pr": int(integration_pr),
            "integration_sha": integration_sha,
            "merged_prs": merged,
            "outcome": "integration_opened",
            "engine_outcome": outcome,
        }
    ls.save_state(repo_root, state)

    out = {
        "outcome": outcome,
        "integration_pr": integration_pr,
        "integration_sha": integration_sha,
        "merged_prs": merged,
        "dropped": _dropped_items(payload),
    }
    _audit(
        repo_root,
        subcommand="land",
        phase="land",
        mode=MODE_ACTIVE,
        stage="after",
        outcome=outcome,
        integration_pr=integration_pr,
    )
    return (EXIT_TERMINAL_FAIL if outcome == "apply_failed" else EXIT_OK), out


def cmd_land(repo_root: str, args) -> int:
    """CLI entry: run the core land and print its classified result."""
    rc, out = _land_core(repo_root, args)
    stream = sys.stderr if out.get("outcome") in ("refused", "usage") else sys.stdout
    print(json.dumps(out, separators=(",", ":")), file=stream)
    return rc


def _dropped_items(payload: dict) -> list:
    drop = payload.get("would_exclude") or payload.get("dropped") or payload.get("excluded") or []
    return [
        {
            "pr": _pr_num(e),
            "reason": e.get("reason") if isinstance(e, dict) else None,
            "detail": e.get("detail") if isinstance(e, dict) else None,
        }
        for e in drop
    ]


def _comment_once(repo_root: str, pr: int, body: str) -> bool:
    if shutil.which("gh") is None:
        return False
    view = _run(["gh", "pr", "view", str(pr), "--json", "comments"], cwd=repo_root)
    if view.returncode == 0:
        try:
            comments = (json.loads(view.stdout or "{}") or {}).get("comments") or []
        except ValueError:
            comments = []
        if any((comment.get("body") or "") == body for comment in comments if isinstance(comment, dict)):
            return True
    proc = _run(["gh", "pr", "comment", str(pr), "--body", body], cwd=repo_root)
    return proc.returncode == 0


def _transition_deferred_label(repo_root: str, pr: int, add_label: str) -> bool:
    if shutil.which("gh") is None:
        return False
    proc = _run(
        [
            "gh",
            "pr",
            "edit",
            str(pr),
            "--add-label",
            add_label,
            "--remove-label",
            READY_LABEL,
        ],
        cwd=repo_root,
    )
    return proc.returncode == 0


def _deferred_label_for(reason: str, detail: str) -> str:
    text = f"{reason}\n{detail}".lower()
    if (
        "outside trusted-queue scope" in text
        or "operator-gated" in text
        or "operator gated" in text
        or "sensitive path" in text
    ):
        return OPERATOR_HOLD_LABEL
    return REPAIR_REQUESTED_LABEL


def _defer_dropped_sources(repo_root: str, dropped: list) -> list[dict]:
    base_sha, _ = _origin_master_tip(repo_root)
    deferred = []
    for item in dropped:
        pr = item.get("pr") if isinstance(item, dict) else None
        if not isinstance(pr, int):
            continue
        reason = str(item.get("reason") or "not batchable")
        detail = str(item.get("detail") or "no detail reported")

        # TRANSIENT / INFRA drop -> do NOT relabel. A PR dropped because it is on a
        # batching cooldown (the engine's "batch cooldown" exclusion, a transient
        # LOCAL-state backoff) or because the engine's structured drop REASON is an
        # infrastructure failure (BASELINE_RED / stale base / freshness_gate_conflict)
        # is INNOCENT: it is not a defective PR a fixer should repair. Routing it to
        # `repair-requested` (which hides it from intake and can spawn a fixer agent)
        # punishes it for a broken master baseline or a fast-lane that moved master —
        # exactly the incident this fix closes. Leave it on `{READY_LABEL}` (label
        # invariant preserved); the local cooldown alone gates re-batching and expires
        # on its own.
        #
        # Classify off the structured `reason` ONLY, never the free-text `detail`: a
        # genuinely source-attributable drop (e.g. reason "broke combined validation")
        # whose detail merely MENTIONS an infra token must still defer, not evade
        # cooldown on a coincidental substring (autoreview P2, 2026-07-05).
        if _is_cooldown_drop(reason) or _is_infra_failure(reason):
            deferred.append(
                {
                    "pr": pr,
                    "reason": reason,
                    "detail": detail,
                    "label_added": None,
                    "commented": False,
                    # No label change was needed, so this "transition" trivially
                    # succeeds — the drain must not treat a benign cooldown drop as a
                    # failed deferral and stand down.
                    "label_transitioned": True,
                    "skipped_relabel": "transient_or_infra",
                }
            )
            continue

        add_label = _deferred_label_for(reason, detail)
        if add_label == OPERATOR_HOLD_LABEL:
            action = (
                f"Moving this PR from `{READY_LABEL}` to `{OPERATOR_HOLD_LABEL}` so it "
                "stays visible without respawning the landing owner. Operator action: "
                "approve the trust/scope policy change, direct-merge outside the "
                f"queue, or reapply `{READY_LABEL}` after changing the PR so it is "
                "queue-eligible."
            )
        else:
            action = (
                f"Moving this PR from `{READY_LABEL}` to `{REPAIR_REQUESTED_LABEL}` "
                "atomically so it stays visible while branch repair is owned. Author "
                "or fixer action: resolve/rebase the listed files against current "
                f"`master`, rerun required checks, then reapply `{READY_LABEL}`."
            )
        body = (
            "Landing owner deferral (`deferred_conflicts`).\n\n"
            "The owner attempted to include this PR in the current batch, but no safe "
            "integration candidate was available.\n\n"
            f"- Attempted base: `{base_sha or 'unknown'}`\n"
            f"- Reason: {reason}\n"
            f"- Evidence: {detail}\n\n"
            f"{action}"
        )
        label_transitioned = _transition_deferred_label(repo_root, pr, add_label)
        commented = _comment_once(repo_root, pr, body) if label_transitioned else False
        deferred.append(
            {
                "pr": pr,
                "reason": reason,
                "detail": detail,
                "label_added": add_label,
                "commented": commented,
                "label_transitioned": label_transitioned,
            }
        )
    return deferred


def _classify_drainer(payload: dict, rc: int) -> str:
    """Classify off the REAL drainer schema (landing-batch-drainer/shadow.v1).
      apply_failed  iff rc!=0 OR the report's apply_failed flag is set
      landed        iff applied==True (an integration PR was opened/landed)
      red_no_op     otherwise (no green subset to batch right now; HEALTHY, rc 0)
    A real apply failure already returns rc=2 from the drainer, so a FAILURE is
    never masked as success; this also stops mislabeling a real LAND as red_no_op
    (which the old 'outcome'-key path did, since the engine never emits 'outcome')."""
    if rc != 0 or payload.get("apply_failed") is True:
        return "apply_failed"
    if payload.get("applied") is True:
        return "landed"
    return "red_no_op"


def _reconcile_core(repo_root: str, args) -> tuple[int, dict]:
    """Core reconcile: shell batch_land.py --reconcile-pr N. Refuses unless the
    integration PR is MERGED (the engine enforces this; idempotent close of
    sources). Returns (rc, result); cmd_reconcile prints it, cmd_drain consumes it."""
    block = _shadow_block(args, f"reconcile integration PR #{args.integration_pr}")
    if block is not None:
        return EXIT_OK, {**block, "closed_sources": []}
    ok, reason = mutation_preconditions(repo_root, args)
    if not ok:
        return EXIT_INVARIANT, {"refused": reason}
    _audit(
        repo_root,
        subcommand="reconcile",
        phase="reconcile",
        mode=MODE_ACTIVE,
        stage="before",
        integration_pr=args.integration_pr,
    )
    cmd = [
        sys.executable,
        batch_land_path(repo_root),
        "--reconcile-pr",
        str(args.integration_pr),
        "--repo-root",
        repo_root,
        "--json",
    ]
    proc = _run(cmd, cwd=repo_root)
    payload = _last_json_obj(proc.stdout + "\n" + proc.stderr) or {}
    # The real engine prints {"reconciled": [...], "status": ...}; accept the
    # legacy key too for stubbed tests.
    closed = payload.get("reconciled")
    if closed is None:
        closed = payload.get("closed_sources") or []
    out = {"closed_sources": closed, "status": payload.get("status"), "rc": proc.returncode}
    _audit(repo_root, subcommand="reconcile", phase="reconcile", mode=MODE_ACTIVE, stage="after")
    # Propagate a reconcile-engine failure as a non-OK rc so callers (the drain
    # loop) can KEEP the in-flight marker + retry rather than reporting a clean
    # close. Previously this always returned EXIT_OK, masking a failed close.
    return (EXIT_OK if proc.returncode == 0 else EXIT_TERMINAL_FAIL), out


def cmd_reconcile(repo_root: str, args) -> int:
    rc, out = _reconcile_core(repo_root, args)
    stream = sys.stderr if "refused" in out else sys.stdout
    print(json.dumps(out, separators=(",", ":")), file=stream)
    return rc


def cmd_deploy(repo_root: str, args) -> int:
    """Dispatch backend-deploy.yml / frontend-deploy.yml DIRECTLY with explicit
    source_sha + dedupe_mode=explicit + supersede_if_stale=true.

    Refuse-on-violation invariants (ALL re-checked here, at action time):
      (a) <sha> MUST be an ancestor of origin/master (cannot deploy unlanded SHA).
      (b) SHA-monotonic: refuse a SHA older than the last successfully-deployed SHA.
      (c) explicit source_sha; NEVER --ref=master, NEVER dedupe_mode=force routine.
      (d) workflow names hardcoded.
      (e) PAT read at use-time.
    """
    sha = args.batch_sha
    services = args.services
    if not SHA_RE.match(sha or ""):
        print(
            json.dumps({"refused": "batch-sha must be a 40-char hex SHA"}, separators=(",", ":")),
            file=sys.stderr,
        )
        return EXIT_INVARIANT
    if services not in ("b", "f", "bf"):
        print(
            json.dumps({"refused": "services must be b|f|bf"}, separators=(",", ":")),
            file=sys.stderr,
        )
        return EXIT_USAGE

    # Invariant (a): ancestor of origin/master. Distinguish a git/network failure
    # (could not determine the tip) from a genuine non-ancestor SHA so an operator
    # is not sent chasing a phantom unlanded-SHA problem.
    tip, tip_err = _origin_master_tip(repo_root)
    if tip is None:
        print(
            json.dumps(
                {
                    "refused": f"could not determine origin/master tip (git ls-remote failed: {tip_err})"
                },
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_INVARIANT
    if not _is_ancestor(repo_root, sha, tip):
        print(
            json.dumps(
                {"refused": f"sha {sha} is not an ancestor of origin/master {tip} (unlanded)"},
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_INVARIANT

    state = ls.load_state(repo_root)
    # Invariant (b): SHA-monotonic.
    last = state.get("last_deploy_sha")
    if last and last != sha and not _is_ancestor(repo_root, last, sha):
        # last is NOT an ancestor of sha => sha is older-or-divergent => refuse.
        print(
            json.dumps(
                {
                    "refused": f"sha {sha} is older-or-divergent than last-deployed {last} (monotonic guard)"
                },
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_INVARIANT
    if last == sha:
        out = {
            "dispatched": [],
            "skipped": ["b", "f"],
            "reason": "already deployed (dedupe by SHA)",
        }
        print(json.dumps(out, separators=(",", ":")))
        return EXIT_OK

    block = _shadow_block(args, f"deploy {sha} services={services}")
    if block is not None:
        print(
            json.dumps(
                {**block, "dispatched": [], "skipped": list(services)}, separators=(",", ":")
            )
        )
        return EXIT_OK

    ok, reason = mutation_preconditions(repo_root, args, dim=ls.BREAKER_FAILURE)
    if not ok:
        print(json.dumps({"refused": reason}, separators=(",", ":")), file=sys.stderr)
        return EXIT_INVARIANT

    pat = _read_pat(repo_root)
    if not pat:
        ls.feed_stall(state, kind="pat_401", context="deploy PAT unreadable")
        ls.save_state(repo_root, state)
        print(
            json.dumps(
                {"refused": "deploy PAT unreadable from Keychain (deploy authority denied)"},
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_INVARIANT

    wanted = []
    if "b" in services:
        wanted.append((BACKEND_DEPLOY_WF, "b"))
    if "f" in services:
        wanted.append((FRONTEND_DEPLOY_WF, "f"))

    _audit(
        repo_root,
        subcommand="deploy",
        phase="deploy",
        mode=MODE_ACTIVE,
        stage="before",
        sha=sha,
        services=services,
    )
    dispatched: list[str] = []
    failed: list[dict] = []
    for wf, code in wanted:
        rc, derr = _dispatch_deploy(repo_root, wf=wf, sha=sha, pat=pat)
        if rc == 0:
            dispatched.append(code)
        else:
            failed.append({"service": code, "wf": wf, "rc": rc, "stderr": derr})

    wanted_codes = [c for _, c in wanted]
    all_ok = set(dispatched) == set(wanted_codes)

    # CRITICAL (deploy-loss guard): only advance last_deploy_sha when EVERY wanted
    # service dispatched cleanly. A partial/total dispatch failure must NOT poison
    # the SHA-monotonic dedupe ledger, or the next pass would short-circuit to
    # "already deployed" and the failed service is silently dropped forever.
    if all_ok:
        state["last_deploy_sha"] = sha
        ls.save_state(repo_root, state)
        out = {
            "dispatched": dispatched,
            "skipped": [],
            "failed": [],
            "reason": "dispatched explicit source_sha",
        }
        _audit(
            repo_root,
            subcommand="deploy",
            phase="deploy",
            mode=MODE_ACTIVE,
            stage="after",
            sha=sha,
            dispatched=dispatched,
        )
        print(json.dumps(out, separators=(",", ":")))
        return EXIT_OK

    # Some/all wanted services failed to dispatch. Make it observable: feed the
    # FAILURE breaker, alert Slack with the gh stderr, do NOT advance the SHA, and
    # return a terminal exit so the loop/agent retries instead of seeing a green no-op.
    ls.record_failure(
        state,
        kind="deploy_dispatch_failed",
        context=f"sha {sha}: failed services {[f['service'] for f in failed]}",
    )
    ls.save_state(repo_root, state)
    detail = "; ".join(
        f"{f['service']}({f['wf']}) rc={f['rc']}: {f['stderr'][:200]}" for f in failed
    )
    _post_slack(repo_root, f"landing-lander: DEPLOY DISPATCH FAILED for {sha} — {detail}")
    out = {
        "dispatched": dispatched,
        "skipped": [],
        "failed": failed,
        "reason": "deploy dispatch failed; last_deploy_sha NOT advanced (will retry)",
    }
    _audit(
        repo_root,
        subcommand="deploy",
        phase="deploy",
        mode=MODE_ACTIVE,
        stage="after",
        sha=sha,
        dispatched=dispatched,
        failed=[f["service"] for f in failed],
    )
    print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
    return EXIT_TERMINAL_FAIL


def _dispatch_deploy(repo_root: str, *, wf: str, sha: str, pat: str) -> tuple[int, str]:
    """gh workflow run <wf> -f source_sha=<sha> -f dedupe_mode=explicit
    -f supersede_if_stale=true. NEVER --ref=master for the SHA; pinned to the
    deploy workflow. Returns (rc, stderr) so the caller can surface WHY a dispatch
    failed (gh missing vs 401/403 PAT vs API/network error).
    Test seam: LANDING_LANDER_FAKE_DISPATCH controls the fake outcome:
      '1' (or unset-with-stub) -> success; 'fail' -> both fail; 'fail:f' -> only f."""
    fake = os.environ.get("LANDING_LANDER_FAKE_DISPATCH")
    if fake is not None:
        if fake == "1":
            return 0, ""
        if fake == "fail":
            return 1, "fake dispatch failure"
        if fake.startswith("fail:"):
            failing = set(fake.split(":", 1)[1].split(","))
            code = "b" if wf == BACKEND_DEPLOY_WF else "f"
            return (1, "fake dispatch failure") if code in failing else (0, "")
        return 0, ""
    if shutil.which("gh") is None:
        return 127, "gh CLI not found on PATH (deploy authority unavailable)"
    env = dict(os.environ)
    env["GH_TOKEN"] = pat
    cmd = [
        "gh",
        "workflow",
        "run",
        wf,
        "--ref",
        "master",  # workflow file location only; the SHA to deploy is source_sha
        "-f",
        f"source_sha={sha}",
        "-f",
        "dedupe_mode=explicit",
        "-f",
        "supersede_if_stale=true",
    ]
    proc = _run(cmd, cwd=repo_root, env=env)
    err = (proc.stderr or "").strip()
    if proc.returncode != 0 and ("401" in err or "403" in err or "Bad credentials" in err):
        err = f"PAT auth error (check Keychain copy on this host): {err}"
    return proc.returncode, err


def cmd_smoke(repo_root: str, args) -> int:
    """Confirm-live = batch tip is ANCESTOR-OR-EQUAL of the live SHA for BOTH
    services (coverage), via train-status `covered`/`live_included_in_newer_release`
    — NOT strict equality (adversarial #15). covered-by-newer-train = success."""
    sha = args.batch_sha
    if not SHA_RE.match(sha or ""):
        print(
            json.dumps({"verdict": "failed", "error": "bad sha"}, separators=(",", ":")),
            file=sys.stderr,
        )
        return EXIT_TERMINAL_FAIL
    status, status_err = _train_status(repo_root, sha)
    if status_err is not None:
        # CRITICAL (broken confirm-live): an unreadable/unparseable/failed
        # train-status is NOT evidence of liveness. Treat it as a HARD smoke
        # failure (feed the breaker, return nonzero) — never silently assert the
        # batch is live with no data. The opposite ("degraded->success") would
        # mark a deploy healthy whenever the deploy-status engine is down.
        # Watch-only in shadow: report the failed verdict but do NOT feed the breaker
        # or write durable state (shadow-smoke-mutates-state finding).
        if _is_active(args):
            state = ls.load_state(repo_root)
            ls.record_failure(
                state,
                kind="smoke_status_unreadable",
                context=f"train-status unreadable: {status_err}",
            )
            ls.save_state(repo_root, state)
        out = {
            "verdict": "failed",
            "backend": "unknown",
            "frontend": "unknown",
            "error": f"train-status unreadable: {status_err}",
        }
        _post_slack(
            repo_root, f"landing-lander: SMOKE could not read train-status for {sha} ({status_err})"
        )
        _audit(
            repo_root,
            subcommand="smoke",
            phase="smoke",
            mode=_mode(args),
            verdict="failed",
            sha=sha,
            error="train_status_unreadable",
        )
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_TERMINAL_FAIL

    backend = _coverage_verdict(repo_root, sha, _service_train_status(status, "backend"))
    frontend = _coverage_verdict(repo_root, sha, _service_train_status(status, "frontend"))
    # `unknown` (no live SHA reported for a service) does NOT confirm-live: it is a
    # failure, not a silent success. Only explicit live/covered for BOTH services
    # advances last_live_sha.
    if "failed" in (backend, frontend) or "unknown" in (backend, frontend):
        verdict = "failed"
    elif backend == "live" and frontend == "live":
        verdict = "live"
    elif "degraded" in (backend, frontend):
        verdict = "degraded"
    else:
        verdict = "covered"

    # SHADOW is watch-only: report the verdict (read-only) but NEVER mutate durable
    # state or feed the breaker. Only active mode advances last_live_sha / records a
    # smoke failure (shadow-smoke-mutates-state finding).
    if _is_active(args):
        state = ls.load_state(repo_root)
        if verdict == "failed":
            ls.record_failure(state, kind="smoke_fail", context=f"batch {sha} not covered by live")
        else:
            state["last_live_sha"] = (
                status.get("latest_master_sha") or status.get("live_sha") or state.get("last_live_sha")
            )
        ls.save_state(repo_root, state)

    out = {"verdict": verdict, "backend": backend, "frontend": frontend}
    _audit(repo_root, subcommand="smoke", phase="smoke", mode=_mode(args), verdict=verdict, sha=sha)
    print(json.dumps(out, separators=(",", ":")))
    return EXIT_TERMINAL_FAIL if verdict == "failed" else EXIT_OK


def _train_status(repo_root: str, ref: str | None = None) -> tuple[dict, str | None]:
    """Read release_deploy.sh train-status --json. Returns (status, error). On a
    nonzero rc, unparseable output, or empty {} the error is set so the caller
    can treat an unreadable status as a HARD failure (never a silent success).
    Test seam: LANDING_LANDER_FAKE_TRAIN_STATUS points at a JSON file;
    LANDING_LANDER_FAKE_TRAIN_STATUS_SEQUENCE points at a JSON list and advances
    one element per read;
    LANDING_LANDER_FAKE_TRAIN_STATUS_FAIL=1 forces the failed-engine path."""
    if os.environ.get("LANDING_LANDER_FAKE_TRAIN_STATUS_FAIL") == "1":
        return {}, "forced train-status failure (test seam)"
    fake_seq = os.environ.get("LANDING_LANDER_FAKE_TRAIN_STATUS_SEQUENCE")
    if fake_seq:
        try:
            with open(fake_seq, encoding="utf-8") as fh:
                seq = json.load(fh)
            if not isinstance(seq, list) or not seq:
                return {}, "empty train-status sequence"
            idx_path = fake_seq + ".idx"
            try:
                with open(idx_path, encoding="utf-8") as fh:
                    idx = int((fh.read() or "0").strip() or "0")
            except (OSError, ValueError):
                idx = 0
            data = seq[min(idx, len(seq) - 1)]
            with open(idx_path, "w", encoding="utf-8") as fh:
                fh.write(str(idx + 1))
            return (data, None) if isinstance(data, dict) and data else ({}, "empty train-status")
        except (OSError, ValueError) as exc:
            return {}, f"could not read fake train-status sequence ({exc})"
    fake = os.environ.get("LANDING_LANDER_FAKE_TRAIN_STATUS")
    if fake:
        try:
            with open(fake, encoding="utf-8") as fh:
                data = json.load(fh)
            return (data, None) if isinstance(data, dict) and data else ({}, "empty train-status")
        except (OSError, ValueError) as exc:
            return {}, f"could not read fake train-status ({exc})"
    cmd = ["bash", release_deploy_path(repo_root), "train-status"]
    if ref:
        cmd.extend(["all", ref])
    cmd.append("--json")
    proc = _run(cmd, cwd=repo_root)
    if proc.returncode != 0:
        return {}, (proc.stderr or "").strip() or f"train-status rc={proc.returncode}"
    parsed = _last_json_obj(proc.stdout)
    if not parsed:
        return {}, "train-status produced no parseable JSON"
    return parsed, None


def _service_train_status(status: dict, service: str) -> dict:
    services = status.get("services")
    if isinstance(services, dict) and isinstance(services.get(service), dict):
        return services[service]
    svc = status.get(service)
    return svc if isinstance(svc, dict) else {}


def _service_train_verdict(svc: dict) -> str:
    if _service_smoke_pending(svc):
        return "smoke_pending"
    for node in (svc.get("latest_master"), svc.get("target"), svc):
        if isinstance(node, dict) and str(node.get("verdict") or "") in TRAIN_ACTIVE_VERDICTS:
            return str(node.get("verdict"))
    coverage = str(svc.get("coverage") or "")
    if coverage.startswith("active_"):
        return "orchestrator_in_progress"
    for node in (svc.get("target"), svc.get("latest_master"), svc):
        if isinstance(node, dict) and node.get("verdict"):
            return str(node.get("verdict"))
    return ""


def _service_train_next_action(svc: dict) -> str:
    for node in (svc.get("latest_master"), svc.get("target"), svc):
        if (
            isinstance(node, dict)
            and str(node.get("verdict") or "") in TRAIN_ACTIVE_VERDICTS
            and node.get("next_action")
        ):
            return str(node.get("next_action"))
    for node in (svc, svc.get("target"), svc.get("latest_master")):
        if isinstance(node, dict) and node.get("next_action"):
            return str(node.get("next_action"))
    return ""


def _service_train_covered(svc: dict) -> bool:
    if _service_smoke_pending(svc):
        return False
    verdict = _service_train_verdict(svc)
    coverage = str(svc.get("coverage") or "")
    if verdict in TRAIN_ACTIVE_VERDICTS or coverage.startswith("active_"):
        return False
    if verdict == "deploy_skipped_no_runtime_change" or "deploy_skipped_no_runtime_change" in coverage:
        return True
    if svc.get("covered") is True or svc.get("live_included_in_newer_release") is True:
        return _service_smoke_terminal_or_unreported(svc)
    for node in (svc.get("target"), svc.get("latest_master")):
        if isinstance(node, dict) and (
            node.get("covered") is True or node.get("live_included_in_newer_release") is True
        ):
            return _service_smoke_terminal_or_unreported(svc)
    return False


def _service_smoke_status(svc: dict) -> str:
    current = svc.get("current_release")
    for node in (current if isinstance(current, dict) else None, svc):
        if not isinstance(node, dict):
            continue
        smoke = node.get("smoke")
        if isinstance(smoke, dict) and smoke.get("status"):
            return str(smoke.get("status"))
    return ""


def _service_smoke_terminal_or_unreported(svc: dict) -> bool:
    current = svc.get("current_release")
    if not isinstance(current, dict):
        return True
    status = _service_smoke_status(svc)
    return status in ("passed", "skipped", "not_required")


def _service_smoke_pending(svc: dict) -> bool:
    current = svc.get("current_release")
    if not isinstance(current, dict):
        return False
    verdict = ""
    for node in (svc.get("target"), svc.get("latest_master"), svc):
        if isinstance(node, dict) and node.get("verdict"):
            verdict = str(node.get("verdict"))
            break
    coverage = str(svc.get("coverage") or "")
    if verdict == "deploy_skipped_no_runtime_change" or "deploy_skipped_no_runtime_change" in coverage:
        return False
    status = _service_smoke_status(svc)
    return status not in ("passed", "skipped", "not_required")


def _coverage_verdict(repo_root: str, sha: str, svc: dict) -> str:
    """Per-service coverage: live | covered | degraded | failed | unknown.

    `unknown` (the service dict carried no live-SHA signal at all) is NOT a pass:
    cmd_smoke maps it to a failure so a missing/garbage per-service status never
    silently confirms-live."""
    if _service_train_covered(svc):
        return "covered"
    live_sha = svc.get("live_sha")
    current = svc.get("current_release")
    if not live_sha and isinstance(current, dict):
        live_sha = current.get("source_sha")
    if live_sha and isinstance(current, dict) and _service_smoke_pending(svc):
        return "unknown"
    if live_sha == sha:
        return "live"
    if live_sha and _is_ancestor(repo_root, sha, live_sha):
        return "covered"
    if svc.get("degraded"):
        return "degraded"
    if live_sha:
        return "failed"  # live SHA does not contain the batch tip
    return "unknown"  # no live SHA reported -> NOT confirm-live (caller fails it)


def cmd_breaker(repo_root: str, args) -> int:
    state = ls.load_state(repo_root)
    if args.action == "trip":
        # trip is a mutation -> needs mode/lock; but allowed even in shadow for
        # operability (an operator can trip to halt). Record it.
        ls.trip_breaker(
            state, dim=args.dim or ls.BREAKER_FAILURE, kind="manual", context="manual trip"
        )
        ls.save_state(repo_root, state)
    elif args.action == "reset":
        ls.reset_breaker(state, dim=args.dim)
        ls.save_state(repo_root, state)
    summary = ls.breaker_summary(state)
    f = state["breaker"][ls.BREAKER_FAILURE]
    s = state["breaker"][ls.BREAKER_STALL]
    out = {
        "state": summary["state"],
        "kind": summary["kind"],
        "consecutive_failures": f.get("consecutive", 0),
        "stall_passes": s.get("stall_passes", 0),
        "context": summary["context"],
    }
    print(json.dumps(out, separators=(",", ":")))
    return EXIT_OK


def cmd_heartbeat(repo_root: str, args) -> int:
    """Bump lock heartbeat IFF we hold the lock; record phase + ts to the
    markdown heartbeat file. If we BELIEVE we hold the lock but the bump fails
    (lock lost / lock file gone), do NOT write an 'all-good' heartbeat — reflect
    lock_lost so a watchdog cannot conclude we are healthy + holding the lock
    when we are not (split-brain risk the host-preflight is trying to prevent)."""
    skip = os.environ.get("LANDING_LANDER_SKIP_LOCK_CHECK") == "1"
    # lock_lost only matters in ACTIVE mode: shadow never acquires a lock, so a
    # standalone shadow heartbeat is pure observability (no ownership to lose).
    active = _is_active(args)
    lock_lost = False
    if active and not skip:
        if lock_held_by_us(repo_root):
            if not lock_heartbeat(repo_root):
                lock_lost = True
                log.error("heartbeat: we believed we held the lock but the bump failed (lock lost)")
        else:
            lock_lost = True
    elif not skip and lock_held_by_us(repo_root):
        # If we happen to hold the lock (e.g. inside an active pass calling this in
        # shadow-shaped args), still bump it.
        lock_heartbeat(repo_root)
    state = ls.load_state(repo_root)
    state["last_phase"] = args.phase
    state["last_pass_ts"] = time.time()
    ls.save_state(repo_root, state)
    _write_heartbeat(
        repo_root,
        args,
        phase=("lock_lost" if lock_lost else args.phase),
        state=state,
        lock_lost=lock_lost,
    )
    if lock_lost:
        print(
            json.dumps({"phase": args.phase, "lock_lost": True}, separators=(",", ":")),
            file=sys.stderr,
        )
        return EXIT_INVARIANT
    return EXIT_OK


def _write_heartbeat(
    repo_root: str, args, *, phase: str, state: dict, lock_lost: bool = False
) -> None:
    hb = ls.Heartbeat(
        host=socket.gethostname(),
        pid=os.getpid(),
        pass_ts=time.time(),
        phase=phase,
        last_batch=state.get("last_batch"),
        last_deploy_sha=state.get("last_deploy_sha"),
        last_live_sha=state.get("last_live_sha"),
        breaker=ls.breaker_summary(state),
        fleet_scale=state.get("fleet"),
        pat_readable=_pat_readable(repo_root),
        gh_oauth_readable=_gh_oauth_readable(repo_root),
        sla={"land_min": 20, "live_min": 30, "live_sla_suspended": False, "lock_lost": lock_lost},
        mode=_mode(args),
    )
    ls.write_heartbeat(repo_root, hb)


def cmd_scale_runners(repo_root: str, args) -> int:
    """UP refuses past cap / while tripped / when disabled. DOWN ALWAYS permitted
    (even tripped) — adversarial #11. Ships OFF by default."""
    state = ls.load_state(repo_root)
    if args.direction == "down":
        # DOWN is always allowed, even when tripped, even in shadow we record intent.
        block = _shadow_block(args, "scale runners down to baseline")
        if block is not None:
            print(
                json.dumps(
                    {
                        **block,
                        "fleet_size": state["fleet"]["size"],
                        "baseline": state["fleet"]["baseline"],
                    },
                    separators=(",", ":"),
                )
            )
            return EXIT_OK
        ls.reconcile_fleet_to_baseline(state)
        ls.save_state(repo_root, state)
        _audit(
            repo_root, subcommand="scale-runners", phase="scale", mode=MODE_ACTIVE, direction="down"
        )
        print(
            json.dumps(
                {"fleet_size": state["fleet"]["size"], "baseline": state["fleet"]["baseline"]},
                separators=(",", ":"),
            )
        )
        return EXIT_OK

    # UP path.
    can, why = ls.can_scale_up(state)
    if not can:
        print(
            json.dumps(
                {"refused": why, "fleet_size": state["fleet"]["size"]}, separators=(",", ":")
            ),
            file=sys.stderr,
        )
        return EXIT_INVARIANT
    block = _shadow_block(args, "scale runners up")
    if block is not None:
        print(json.dumps({**block, "fleet_size": state["fleet"]["size"]}, separators=(",", ":")))
        return EXIT_OK
    ok, reason = mutation_preconditions(repo_root, args)
    if not ok:
        print(json.dumps({"refused": reason}, separators=(",", ":")), file=sys.stderr)
        return EXIT_INVARIANT
    ls.set_fleet_size(state, int(state["fleet"]["size"]) + 1)
    ls.save_state(repo_root, state)
    _audit(repo_root, subcommand="scale-runners", phase="scale", mode=MODE_ACTIVE, direction="up")
    print(
        json.dumps(
            {"fleet_size": state["fleet"]["size"], "baseline": state["fleet"]["baseline"]},
            separators=(",", ":"),
        )
    )
    return EXIT_OK


def cmd_status(repo_root: str, args) -> int:
    state = ls.load_state(repo_root)
    lock = lock_status(repo_root)
    others = ls.other_armed_hosts(repo_root, this_host=socket.gethostname())
    try:
        ready_count: int | None = len(_gather_ready_prs(repo_root))
    except GatherSourceError as exc:
        log.warning("status: PR source unreadable (%s)", exc)
        ready_count = None  # None = unknown (source unreadable), distinct from 0
    out = {
        "mode": _mode(args),
        "pass_ts": state.get("last_pass_ts"),
        "phase": state.get("last_phase"),
        "lock_age": lock.get("age_s"),
        "active_owner": _read_active_owner(repo_root),
        "owner_lease": _owner_lease_summary(repo_root),
        "shared_state_root": ls.shared_state_root(repo_root),
        "ready_count": ready_count,
        "owner_flag_enabled": owner_flag_enabled(repo_root),
        "ready_label": READY_LABEL,
        "last_batch": state.get("last_batch"),
        "last_deploy_sha": state.get("last_deploy_sha"),
        "last_live_sha": state.get("last_live_sha"),
        "breaker_state": ls.breaker_summary(state),
        "fleet_scale": state.get("fleet"),
        "gh_oauth_readable": _gh_oauth_readable(repo_root),
        "pat_readable": _pat_readable(repo_root),
        "armed_hosts": others,
    }
    print(json.dumps(out, separators=(",", ":")))
    return EXIT_OK


def cmd_audit(repo_root: str, args) -> int:
    records = ls.read_audit(repo_root)
    if args.tail:
        records = records[-args.tail :]
    print(json.dumps(records, separators=(",", ":")))
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Integration-PR watch + crash-safe resume (the drain loop, §4 steps 7-11).
# --------------------------------------------------------------------------- #
def _pr_state(repo_root: str, pr: int) -> tuple[str | None, str | None, str | None]:
    """Read an integration PR's state via `gh pr view <n> --json state,mergeCommit`.

    Returns (state, merge_sha, error). state is e.g. OPEN | MERGED | CLOSED;
    merge_sha is mergeCommit.oid once MERGED (the master tip the batch landed at).
    A read failure sets error (caller decides retry vs give up), distinct from a
    genuine non-merged state. Test seam: LANDING_LANDER_FAKE_PR_STATES points at a
    JSON file mapping "<pr>" -> {"state":..., "merge_sha":...} OR
    "<pr>" -> [list of successive states polled in order]."""
    fake = os.environ.get("LANDING_LANDER_FAKE_PR_STATES")
    if fake:
        try:
            with open(fake, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return None, None, f"could not read fake PR states ({exc})"
        entry = data.get(str(pr))
        if entry is None:
            return None, None, f"no fake state for PR #{pr}"
        if isinstance(entry, list):
            # Successive-poll list: pop the front via a per-pr cursor file so each
            # poll advances. Index tracked in a sibling cursor.
            idx = _fake_state_cursor(fake, pr)
            entry = entry[min(idx, len(entry) - 1)]
            _bump_fake_state_cursor(fake, pr)
        if not isinstance(entry, dict):
            return None, None, "fake state entry malformed"
        return entry.get("state"), entry.get("merge_sha"), None
    if shutil.which("gh") is None:
        return None, None, "gh CLI not found on PATH"
    proc = _run(["gh", "pr", "view", str(pr), "--json", "state,mergeCommit"], cwd=repo_root)
    if proc.returncode != 0:
        return None, None, (proc.stderr or "").strip() or f"gh pr view rc={proc.returncode}"
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return None, None, f"gh pr view unparseable JSON ({exc})"
    state = data.get("state")
    merge = data.get("mergeCommit")
    merge_sha = merge.get("oid") if isinstance(merge, dict) else None
    return state, merge_sha, None


def _fake_state_cursor(fake_path: str, pr: int) -> int:
    cursor = f"{fake_path}.cursor.{pr}"
    try:
        with open(cursor, encoding="utf-8") as fh:
            return int(fh.read().strip() or "0")
    except (OSError, ValueError):
        return 0


def _bump_fake_state_cursor(fake_path: str, pr: int) -> None:
    cursor = f"{fake_path}.cursor.{pr}"
    nxt = _fake_state_cursor(fake_path, pr) + 1
    try:
        with open(cursor, "w", encoding="utf-8") as fh:
            fh.write(str(nxt))
    except OSError:
        pass


def _find_authored_integration_pr(repo_root: str) -> int | None:
    """Crash-safe resume fallback: find an OPEN PR whose head branch is
    `batch-land/integration-*` (the branch batch_land.py opens). Used when the
    in-flight marker in state was lost but a batch is genuinely still open, so the
    loop RESUMES watching it instead of opening a duplicate. Test seam:
    LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR forces a returned number ('' = none)."""
    fake = os.environ.get("LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR")
    if fake is not None:
        return int(fake) if fake.strip().isdigit() else None
    if shutil.which("gh") is None:
        return None
    proc = _run(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--json",
            "number,headRefName,labels",
            "--limit",
            "100",
        ],
        cwd=repo_root,
    )
    if proc.returncode != 0:
        log.warning("resume: could not list open PRs to re-find an integration PR")
        return None
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        return None
    candidates: list[tuple[int, bool]] = []
    for pr in data if isinstance(data, list) else []:
        head = pr.get("headRefName") or ""
        number = pr.get("number")
        if head.startswith("batch-land/integration-") and isinstance(number, int):
            label_names = {(label or {}).get("name") for label in (pr.get("labels") or [])}
            has_ready_label = bool(label_names & {READY_LABEL, INTEGRATION_LABEL})
            candidates.append((number, has_ready_label, _integration_diag_label(label_names)))
    if not candidates:
        return None

    # Do not let a pending-check singleton monopolize the owner cycle. Prefer
    # integrations that are already queue-owned/stalled. An unlabeled
    # QUEUE_TRUSTED_READY integration may be deliberately deferred by the queue
    # after a policy failure (for example BASELINE_RED); do not resurrect it ahead
    # of clean source PRs just because it still has an open batch-land branch.
    scored: list[tuple[int, int]] = []
    rank_by_status = {
        "QUEUE_ALREADY_LABELED": 0,
        "QUEUE_LABELED_STALLED": 1,
        "QUEUE_TRUSTED_READY": 2,
        "QUEUE_TRUSTED_LABELED": 2,
        **{status: 3 for status in RECOVERABLE_RECORDED_INTEGRATION_STATUSES},
    }
    for number, has_ready_label, diag_label in candidates:
        diag = _diagnose_pr(repo_root, number, required_label=diag_label)
        status = diag.get("status")
        if status == "QUEUE_TRUSTED_READY" and not has_ready_label:
            log.warning(
                "resume: integration PR #%s is trusted-ready but unlabeled; "
                "treating it as deferred instead of re-adding `%s`",
                number,
                diag_label,
            )
            continue
        if status in rank_by_status:
            scored.append((rank_by_status[status], number))
        elif status == "WAIT_CHECKS":
            log.warning("resume: integration PR #%s is waiting on checks; not monopolizing cycle", number)
        else:
            log.warning("resume: integration PR #%s not actionable yet (status=%s)", number, status)
    if not scored:
        return None
    scored.sort()
    return scored[0][1]


def _diagnose_pr(repo_root: str, pr: int, *, required_label: str) -> dict:
    proc = _run(
        [
            sys.executable,
            pr_landing_path(repo_root),
            "diagnose",
            "--repo-root",
            repo_root,
            "--pr",
            str(pr),
            "--required-label",
            required_label,
            "--json",
        ],
        cwd=repo_root,
    )
    return _last_json_obj(proc.stdout + "\n" + proc.stderr) or {"status": "UNKNOWN"}


def _pr_label_names(repo_root: str, pr: int) -> set[str]:
    """Current label names on a PR (empty set on any read failure). Test seam:
    LANDING_LANDER_FAKE_PR_LABELS points at JSON mapping "<pr>" -> [names]."""
    fake = os.environ.get("LANDING_LANDER_FAKE_PR_LABELS")
    if fake:
        try:
            with open(fake, encoding="utf-8") as fh:
                data = json.load(fh)
            return set(data.get(str(pr)) or [])
        except (OSError, ValueError):
            return set()
    if shutil.which("gh") is None:
        return set()
    proc = _run(["gh", "pr", "view", str(pr), "--json", "labels"], cwd=repo_root)
    if proc.returncode != 0:
        return set()
    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError:
        return set()
    return {(lb or {}).get("name") for lb in (payload.get("labels") or [])} - {None}


def _ensure_owner_integration_queued(repo_root: str, args, pr: int) -> tuple[bool, dict]:
    """Queue/requeue an existing owner integration PR before watching it.

    The drain's orphan-resume path used to watch any open integration PR. That
    blocks forever when the PR is merely open and still waiting for checks, and
    it can ignore another green integration that is ready to queue. This helper
    keeps watching reserved for PRs the queue actually owns or can own now.
    """
    if (
        os.environ.get("LANDING_LANDER_FAKE_OPEN_INTEGRATION_PR") is not None
        and not os.environ.get("LANDING_LANDER_PR_LANDING")
    ):
        return True, {"status": "FAKE_QUEUE_OWNED"}
    proc = _run(
        [
            sys.executable,
            pr_landing_path(repo_root),
            "land",
            "--repo-root",
            repo_root,
            "--pr",
            str(pr),
            "--required-label",
            # Land the integration under the label it actually carries
            # (landing-integration after the split; ready-for-agent pre-split).
            _integration_diag_label(_pr_label_names(repo_root, pr)),
            "--allow-owner-integration",
            "--json",
        ],
        cwd=repo_root,
    )
    payload = _last_json_obj(proc.stdout + "\n" + proc.stderr) or {}
    status = payload.get("status")
    queue_status = ((payload.get("queueVerification") or {}).get("status"))
    actions = payload.get("actions") or []
    queued = queue_status == "QUEUE_ALREADY_LABELED" or any(
        "requeued Landing Queue run" in str(action)
        or "Landing Queue dispatch" in str(action)
        for action in actions
    )
    if status == "QUEUE_ALREADY_LABELED":
        queued = True
    if status == "QUEUE_TRUSTED_LABELED" and not queued:
        payload["error"] = "owner integration was labeled but no queue dispatch/active queue evidence was found"
    if status == "QUEUE_LABELED_STALLED" and not queued:
        payload["error"] = "owner integration is stalled and no successful requeue/active queue evidence was found"
    if proc.returncode != 0:
        payload["error"] = f"pr_landing.py land rc={proc.returncode}"
    return queued, payload


RECOVERABLE_RECORDED_INTEGRATION_STATUSES = {
    # Concrete completed/non-actionable statuses. Unknown verifier failures keep
    # the marker so a later owner run can retry instead of closing a healthy PR.
    "CONFLICT_REBASE_REQUIRED",
    "FIX_CHECKS",
    "BLOCKED_PR_STATE",
    "OPERATOR_REVIEW_REQUIRED",
    "BLOCKED_AGENT_METADATA",
    "REMOVE_READY_LABEL",
}

WAITABLE_RECORDED_INTEGRATION_STATUSES = {
    "WAIT_CHECKS",
    "WAIT_QUEUE_DRAIN",
}


_ORIGINAL_LANDING_DECISION_RE = re.compile(r"\bOriginal landing decision was ([A-Z0-9_]+)\.")


def _queue_payload_statuses(payload: dict) -> list[str]:
    statuses: list[str] = []

    def add(value: object) -> None:
        if value is None:
            return
        text = str(value).strip()
        if text and text not in statuses:
            statuses.append(text)

    status = payload.get("status")
    add(status)
    queue_verification = payload.get("queueVerification")
    if isinstance(queue_verification, dict):
        add(queue_verification.get("status"))
    for reason in payload.get("reasons") or []:
        match = _ORIGINAL_LANDING_DECISION_RE.search(str(reason))
        if match:
            add(match.group(1))
    add(payload.get("error"))
    return statuses


def _recoverable_integration_status(payload: dict) -> tuple[str | None, str]:
    statuses = _queue_payload_statuses(payload)
    recoverable = next(
        (status for status in statuses if status in RECOVERABLE_RECORDED_INTEGRATION_STATUSES),
        None,
    )
    status = recoverable or (statuses[0] if statuses else "unknown")
    return recoverable, status


def _waitable_integration_status(payload: dict) -> tuple[str | None, str]:
    statuses = _queue_payload_statuses(payload)
    waitable = next(
        (status for status in statuses if status in WAITABLE_RECORDED_INTEGRATION_STATUSES),
        None,
    )
    status = waitable or (statuses[0] if statuses else "unknown")
    return waitable, status


def _find_merged_integration_prs(repo_root: str, *, limit: int = 20) -> list[int]:
    """Recent MERGED ``batch-land/integration-*`` PRs, for the drain's crash-orphan
    reconcile sweep: an integration PR can MERGE while the lander is DOWN before its
    local marker saved, so the open-only resume misses it and its sources stay open
    + de-labeled. Test seam: LANDING_LANDER_FAKE_MERGED_INTEGRATION_PRS = comma-sep
    numbers ('' = none)."""
    fake = os.environ.get("LANDING_LANDER_FAKE_MERGED_INTEGRATION_PRS")
    if fake is not None:
        return [int(t) for t in fake.split(",") if t.strip().isdigit()]
    if shutil.which("gh") is None:
        return []
    proc = _run(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "merged",
            "--json",
            "number,headRefName",
            "--limit",
            str(limit),
        ],
        cwd=repo_root,
    )
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        return []
    return [
        pr.get("number")
        for pr in (data if isinstance(data, list) else [])
        if (pr.get("headRefName") or "").startswith("batch-land/integration-")
        and isinstance(pr.get("number"), int)
    ]


# batch_land.integration_pr_body writes "Closes (on merge): #A #B ..."; mirror its
# parser (batch_land.CLOSES_RE / parse_included_from_body) so the orphan-resume path
# can recover the source members from the integration PR itself.
_CLOSES_RE = re.compile(r"(?i)Closes \(on merge\):\s*([#\d\s]+)")


# Anchored to the queue's OWN authored rejection phrasing (landing_queue.py:
# baseline_red_reject writes "Landing queue classified this failure as
# `BASELINE_RED`"). Anchoring to the queue's decision sentence — not a bare token
# anywhere — means a human/bot comment that merely MENTIONS or NEGATES an infra
# term ("this is not a stale base issue") does NOT flip the batch to infra
# (autoreview P2/P3, 2026-07-05). CONFLICT_REBASE_REQUIRED is intentionally NOT
# comment-scanned: the drain already detects it from the STRUCTURED doctor status
# at the not-queue-owned sites, and the queue's rebase-rejection message does not
# reliably carry the literal token, so a bare-token comment scan would only add
# false positives here.
_QUEUE_INFRA_REJECTION_RES = (
    (
        "baseline_red",
        re.compile(r"classified this failure as[`\s*]*baseline_red", re.IGNORECASE),
    ),
)


def _integration_infra_rejection(repo_root: str, pr: int) -> str | None:
    """Return an INFRA-failure marker if the queue REJECTED this integration PR for
    an infrastructure reason (BASELINE_RED), else None.

    A closed/timed-out integration PR carries the queue's rejection reason in its
    comments (see landing_queue.baseline_red_reject). The ``not_queue_owned`` path
    already sees BASELINE_RED and CONFLICT_REBASE_REQUIRED in the structured doctor
    status; the closed/watch_timeout path does not, so we read the PR's own comments
    to catch the BASELINE_RED case (which removes the label and closes the PR out of
    band) and avoid punishing innocent sources for a red master baseline. We match
    the queue's authored DECISION sentence (``_QUEUE_INFRA_REJECTION_RES``), NOT a
    bare infra token anywhere, so an unrelated/negating comment cannot misclassify a
    source-attributable failure as infra. A read failure returns None (fail-safe
    toward the existing source-attributable cooldown behavior).

    Test seam: LANDING_LANDER_FAKE_PR_COMMENTS points at a JSON file mapping
    "<pr>" -> a single concatenated comment-body string."""
    text = ""
    fake = os.environ.get("LANDING_LANDER_FAKE_PR_COMMENTS")
    if fake is not None:
        try:
            with open(fake, encoding="utf-8") as fh:
                text = (json.load(fh) or {}).get(str(pr), "") or ""
        except (OSError, ValueError):
            text = ""
    elif shutil.which("gh") is not None:
        proc = _run(["gh", "pr", "view", str(pr), "--json", "comments"], cwd=repo_root)
        if proc.returncode == 0:
            try:
                comments = (json.loads(proc.stdout or "{}") or {}).get("comments") or []
            except ValueError:
                comments = []
            text = "\n".join(
                str(c.get("body") or "") for c in comments if isinstance(c, dict)
            )
    for marker, pattern in _QUEUE_INFRA_REJECTION_RES:
        if pattern.search(text):
            return marker
    return None


def _hydrate_members_from_pr(repo_root: str, pr: int) -> list[int]:
    """Recover an integration PR's source members from its body's
    ``Closes (on merge): #A #B ...`` line. Used by the orphan-resume path, where
    the in-memory member list was lost, so a later non-merge can still re-label
    (not strand) the sources. Test seam: LANDING_LANDER_FAKE_PR_BODY points at a
    JSON file mapping "<pr>" -> body string."""
    body = ""
    fake = os.environ.get("LANDING_LANDER_FAKE_PR_BODY")
    if fake:
        try:
            with open(fake, encoding="utf-8") as fh:
                body = (json.load(fh) or {}).get(str(pr), "") or ""
        except (OSError, ValueError):
            body = ""
    elif shutil.which("gh") is not None:
        proc = _run(["gh", "pr", "view", str(pr), "--json", "body"], cwd=repo_root)
        if proc.returncode == 0:
            try:
                body = (json.loads(proc.stdout or "{}") or {}).get("body") or ""
            except ValueError:
                body = ""
    m = _CLOSES_RE.search(body)
    if not m:
        return []
    return [int(tok.lstrip("#")) for tok in m.group(1).split() if tok.strip("#").isdigit()]


def _watch_integration_pr(
    repo_root: str,
    args,
    pr: int,
    *,
    poll_interval: float,
    max_polls: int,
    ensure_queue: bool = False,
) -> tuple[str, str | None]:
    """Poll the integration PR until it MERGES (the serial queue lands it).
    Heartbeat inside every wait. Returns (status, merge_sha):
      "merged"        -> merge_sha is the master tip the batch landed at.
      "closed"        -> the PR was closed WITHOUT merging (rebuild next cycle).
      "watch_timeout" -> still open after max_polls (do not spin forever).
    A transient gh read error is retried (not fatal) until max_polls."""
    for _ in range(max(1, max_polls)):
        state, merge_sha, err = _pr_state(repo_root, pr)
        if err is None:
            if state == "MERGED":
                return "merged", merge_sha
            if state == "CLOSED":
                return "closed", None
            if state == "OPEN" and ensure_queue:
                queued, queue_payload = _ensure_owner_integration_queued(repo_root, args, pr)
                if not queued:
                    recoverable_status, status = _recoverable_integration_status(queue_payload)
                    if recoverable_status is not None:
                        return f"not_queue_owned:{status}", None
                    waitable_status, status = _waitable_integration_status(queue_payload)
                    if waitable_status is None:
                        log.warning(
                            "watch PR #%s: queue ownership not yet proven (status=%s); retrying",
                            pr,
                            status,
                        )
        else:
            log.warning("watch PR #%s: transient read error (%s); retrying", pr, err)
        # Heartbeat inside the wait so a long queue validation never looks stale.
        owner_ok, owner_reason = active_owner_touch(repo_root, args, phase="watch")
        if not owner_ok:
            log.warning("watch PR #%s: active owner lost before wait (%s)", pr, owner_reason)
            return "owner_lost", None
        st = ls.load_state(repo_root)
        _write_heartbeat(repo_root, args, phase="watch", state=st)
        if lock_held_by_us(repo_root):
            lock_heartbeat(repo_root)
        _sleep(poll_interval)
        owner_ok, owner_reason = active_owner_current(repo_root, args)
        if not owner_ok:
            log.warning("watch PR #%s: active owner lost after wait (%s)", pr, owner_reason)
            return "owner_lost", None
    return "watch_timeout", None


def _sleep(seconds: float) -> None:
    """Indirection so tests can stub out real sleeping. Honors
    LANDING_LANDER_FAKE_NO_SLEEP=1 (used by tests / stubbed watch loops)."""
    if os.environ.get("LANDING_LANDER_FAKE_NO_SLEEP") == "1":
        return
    time.sleep(max(0.0, seconds))


def _resolve_master_tip(repo_root: str, fallback_sha: str | None) -> str | None:
    """Resolve the exact landed batch SHA.

    For a merged integration PR, GitHub's ``mergeCommit.oid`` is the batch evidence
    and safest deploy/smoke target. A later owner-tooling fast lane can move
    ``origin/master`` before crash-orphan reconciliation runs; using that newer tip
    would make the owner report the wrong integration merge SHA. If GitHub does not
    report a merge commit, fall back to the current remote tip as the best available
    ground truth.
    """
    if fallback_sha and SHA_RE.match(fallback_sha):
        return fallback_sha
    tip, _err = _origin_master_tip(repo_root)
    return tip or fallback_sha


def _recover_unmerged_batch(repo_root: str, integration_pr: int, members: list[int]) -> dict:
    """Un-strand a batch whose integration PR did NOT merge.

    The unifier steps the source PRs out of the queue (removes ``ready-for-agent``)
    the MOMENT it opens the integration PR — so if that PR then fails CI / never
    merges, those sources are de-labeled AND not landed -> STRANDED. This closes
    the dead integration PR and RE-ADDS ``ready-for-agent`` to each source member,
    handing them back to the serial Landing Queue, which lands them one-by-one and
    isolates the genuinely bad PR.

    SAFETY: it re-labels the sources ONLY after CONFIRMING (a fresh ``_pr_state``
    read) that the integration PR is no longer OPEN. Re-queuing sources while the
    integration PR is still open would reintroduce the very race this recovery
    prevents, so a close that does not take (transient gh/auth error) returns
    ``close_failed`` and leaves the sources stepped out (stranded but NOT racing)
    for an operator/next-run retry. A PR that raced to MERGED returns
    ``merged_after_all`` (sources are superseded -> not re-labeled).

    Test seam: LANDING_LANDER_FAKE_NO_GH_MUTATE=1 fakes the gh close/edit MUTATIONS
    (NOT the _pr_state confirmation, which uses LANDING_LANDER_FAKE_PR_STATES)."""
    fake_mutate = os.environ.get("LANDING_LANDER_FAKE_NO_GH_MUTATE") == "1"
    # 1. Close the dead integration PR + delete its branch (best-effort; closing
    #    an already-closed PR is a harmless non-zero).
    if not fake_mutate:
        _run(["gh", "pr", "close", str(integration_pr), "--delete-branch"], cwd=repo_root)
    # 2. CONFIRM it is no longer OPEN before re-queuing sources (re-labeling while
    #    it is still open re-creates the race the unifier's step-out prevents).
    state, _sha, err = _pr_state(repo_root, integration_pr)
    if state == "MERGED":
        # Raced to merge after the watch gave up: sources are superseded; do NOT
        # re-label (would re-land merged content). The caller reconciles + clears.
        return {
            "closed_integration_pr": integration_pr,
            "merged_after_all": True,
            "relabeled": [],
            "relabel_failed": [],
        }
    if err is not None or state == "OPEN":
        log.error(
            "recover: integration PR #%s still open/unknown (%s) after close; NOT "
            "re-labeling sources to avoid a race",
            integration_pr,
            err or state,
        )
        return {
            "closed_integration_pr": None,
            "close_failed": True,
            "relabeled": [],
            "relabel_failed": list(members or []),
        }
    # 3. Confirmed CLOSED -> re-queue the stranded sources.
    relabeled: list[int] = []
    failed: list[int] = []
    # Test seam: force re-label failure for specific PRs (comma-sep) under fake_mutate.
    fake_relabel_fail = {
        int(t)
        for t in os.environ.get("LANDING_LANDER_FAKE_RELABEL_FAIL", "").split(",")
        if t.strip().isdigit()
    }
    for n in members or []:
        if fake_mutate:
            (failed if n in fake_relabel_fail else relabeled).append(n)
            continue
        proc = _run(["gh", "pr", "edit", str(n), "--add-label", READY_LABEL], cwd=repo_root)
        (relabeled if proc.returncode == 0 else failed).append(n)
    if failed:
        log.warning(
            "recover: could not re-label stranded source PR(s) %s; re-add `%s` manually",
            failed,
            READY_LABEL,
        )
    return {
        "closed_integration_pr": integration_pr,
        "relabeled": relabeled,
        "relabel_failed": failed,
    }


def _recover_and_dispose(
    repo_root: str,
    resume_pr: int,
    state: dict,
    *,
    kind: str,
    recovered_outcome: str,
    owner_args=None,
) -> tuple[str, str, int, dict]:
    """Run un-strand recovery for a non-merging integration PR and decide the
    drain's disposition. Returns ``(outcome, detail, rc, batch_entry)``. On a
    confirmed-closed recovery the in-flight marker is CLEARED here (the drive
    stops cleanly); on a ``close_failed`` it LEAVES the marker so the next drain
    resumes + retries the close, and returns a terminal-fail outcome + alert."""
    members = state.get("current_batch_members")
    if not members:
        # Last-ditch hydration: a marker-resume (or an orphan whose earlier
        # hydration failed) can reach recovery with no members. Recover them from
        # the integration PR body so we can actually un-strand the sources.
        members = _hydrate_members_from_pr(repo_root, resume_pr)
    members = members or []
    recovery = _recover_unmerged_batch(repo_root, resume_pr, members)
    entry = {"integration_pr": resume_pr, "result": kind, "recovery": recovery}
    if recovery.get("close_failed"):
        _post_slack(
            repo_root,
            f"landing-lander drain: could NOT close non-merging integration PR "
            f"#{resume_pr}; sources left stepped out (no race), marker kept for "
            "retry. Manual attention needed.",
        )
        return (
            "recover_close_failed",
            f"could not close integration PR #{resume_pr} to un-strand its sources",
            EXIT_TERMINAL_FAIL,
            entry,
        )
    if recovery.get("merged_after_all"):
        # Raced to MERGED after the watch gave up: its changes are in master and the
        # sources were stepped out at open, so RECONCILE (close them) like a normal
        # merge BEFORE clearing the marker. A reconcile failure keeps the marker for
        # retry (do not report a clean drain).
        rec_rc, _rec_out = _reconcile_core(
            repo_root,
            _owner_args(owner_args, integration_pr=resume_pr),
        )
        if rec_rc != EXIT_OK:
            _post_slack(
                repo_root,
                f"landing-lander drain: integration PR #{resume_pr} merged late but "
                "reconcile (close sources) failed; marker kept for retry.",
            )
            return (
                "reconcile_failed",
                f"integration PR #{resume_pr} merged late but source reconcile failed",
                EXIT_TERMINAL_FAIL,
                entry,
            )
        ls.mark_integration_reconciled(state, resume_pr)
        ls.clear_current_integration(state)
        ls.save_state(repo_root, state)
        return (
            "merged_after_watch_gave_up",
            f"integration PR #{resume_pr} merged after the watch budget; sources reconciled",
            EXIT_OK,
            entry,
        )
    # Confirmed CLOSED. If we do NOT actually know the source members (state lost
    # them AND body hydration failed), we cannot un-strand them -> KEEP the marker +
    # terminal-fail rather than clearing the anchor blind. The sources were stepped
    # out at open, so clearing here would strand them with no retry handle; the next
    # drain resumes and re-tries hydration (succeeds once gh recovers).
    if not members:
        _post_slack(
            repo_root,
            f"landing-lander drain: integration PR #{resume_pr} did not merge but its "
            "source members are UNKNOWN (state + body hydration both empty); marker "
            "kept, manual recovery may be needed.",
        )
        return (
            "recover_members_unknown",
            f"integration PR #{resume_pr} not merged but its source members are unknown",
            EXIT_TERMINAL_FAIL,
            entry,
        )
    # If re-labeling some sources FAILED, those are still stranded (de-labeled). KEEP
    # the marker + alert + terminal-fail so the next drain resumes and retries the
    # re-label, rather than clearing the anchor and reporting success.
    if recovery.get("relabel_failed"):
        _post_slack(
            repo_root,
            f"landing-lander drain: re-label FAILED for source PR(s) "
            f"{recovery['relabel_failed']} of integration PR #{resume_pr}; marker kept "
            "for retry.",
        )
        return (
            "recover_relabel_failed",
            f"could not re-label stranded source PR(s) {recovery['relabel_failed']}",
            EXIT_TERMINAL_FAIL,
            entry,
        )
    # Full success -> clear the in-flight marker.
    ls.clear_current_integration(state)
    ls.save_state(repo_root, state)
    return (
        recovered_outcome,
        f"integration PR #{resume_pr} did not merge ({kind}); closed it and re-labeled sources",
        EXIT_OK,
        entry,
    )


def cmd_drain(repo_root: str, args) -> int:
    """ACTIVE drain loop (§4 steps 7-11): be the SOLE PR unifier. Repeatedly combine
    up to LANDING_BATCH_MAX_SIZE clean ready-for-agent PRs into ONE integration PR
    (via _land_core -> batch_land.py --apply --skip-heavy --fill-to-max), hand it to
    the serial queue, WATCH that exact PR until it MERGES, optionally deploy+smoke
    (gated behind --deploy, DEFAULT OFF), reconcile the source PRs, then loop to
    drain the whole backlog.

    SHADOW: drain is an ACTIVE-only orchestration. In shadow mode it does nothing
    (reports would-drain) — use `pass`/`assemble` for the watch-only preview.

    Crash-safe + resumable: the in-flight integration PR is recorded in lander_state
    (current_integration_pr) the moment it opens and cleared only after it merges +
    reconciles. On restart, drain reads that marker (or re-finds an open
    batch-land/integration-* PR it authored) and RESUMES watching instead of opening
    a duplicate. Bounded by --max-iterations so a batch that will not merge stops
    with a clear summary rather than spinning forever.

    Un-stranding: the engine steps the source PRs out of the queue at integration-
    PR OPEN time, so a PR that fails CI / never merges would strand its sources. On
    a closed-unmerged or watch-timeout outcome the loop closes the dead integration
    PR and re-labels its sources (`_recover_unmerged_batch`) so the serial floor
    lands them one-by-one, then STOPS (no immediate re-batch of the same red set)."""
    if not _is_active(args):
        out = {
            "mode": MODE_SHADOW,
            "would": "drain the ready-for-agent backlog via repeated integration PRs",
            "acted": False,
            "note": "drain is active-only; use `pass`/`assemble` for the watch-only preview",
        }
        print(json.dumps(out, separators=(",", ":")))
        return EXIT_OK

    # -1 HOST-PREFLIGHT.
    others = ls.other_armed_hosts(repo_root, this_host=socket.gethostname())
    if others:
        out = {"outcome": "stand_down", "reason": f"host {others[0]} armed"}
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_HOST_REFUSED

    if not owner_flag_enabled(repo_root):
        out = {
            "outcome": "stand_down",
            "reason": f"{OWNER_FLAG_ENV} is not enabled; old queue ownership remains active",
        }
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_INVARIANT

    lease_refusal = foreign_live_lease_refusal(repo_root, args)
    if lease_refusal:
        out = {"outcome": "stand_down", "reason": lease_refusal}
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_LOCK_REFUSED

    if not (args.session_id and args.session_name and args.session_source):
        print(
            json.dumps(
                {"error": "drain requires --session-id/--session-name/--session-source"},
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_USAGE

    max_iters = max(1, int(args.max_iterations))
    poll_interval = float(args.poll_interval)
    max_polls = max(1, int(args.watch_max_polls))
    batches: list[dict] = []
    outcome = "drained"
    detail: str | None = None
    rc = EXIT_OK
    recovered_orphan_integrations: set[int] = set()

    # 0 LOCK (held for the WHOLE drain so no second pass/drain runs concurrently).
    acquired_lock = False
    claimed_owner = False
    skip_lock = os.environ.get("LANDING_LANDER_SKIP_LOCK_CHECK") == "1"
    if not skip_lock:
        ok, info = lock_acquire(repo_root, stale_seconds=args.stale_seconds)
        if not ok:
            print(
                json.dumps(
                    {"outcome": "stand_down", "reason": "live other lock holder", "lock": info},
                    separators=(",", ":"),
                ),
                file=sys.stderr,
            )
            return EXIT_LOCK_REFUSED
        acquired_lock = True
    try:
        claimed_owner = active_owner_claim(repo_root, args, phase="drain")
        # CRASH-ORPHAN RECONCILE SWEEP (once at startup): an integration PR can
        # MERGE while the lander is down before its local marker was saved -> the
        # open-only resume below misses it and its sources stay open + de-labeled.
        # Reconcile recent MERGED integration PRs we have not already reconciled
        # (idempotent; ledgered so each is closed once, with no re-comment spam).
        sweep_state = ls.load_state(repo_root)
        swept: list[int] = []
        for mpr in _find_merged_integration_prs(repo_root):
            if ls.integration_already_reconciled(sweep_state, mpr):
                continue
            sweep_rc, _ = _reconcile_core(repo_root, _owner_args(args, integration_pr=mpr))
            if sweep_rc == EXIT_OK:
                ls.mark_integration_reconciled(sweep_state, mpr)
                swept.append(mpr)
        if swept:
            ls.save_state(repo_root, sweep_state)
            log.warning(
                "drain: reconciled %d crash-orphaned merged integration PR(s): %s",
                len(swept),
                swept,
            )

        for iteration in range(max_iters):
            state = ls.load_state(repo_root)
            _write_heartbeat(repo_root, args, phase="drain", state=state)

            # BREAKER GATE — a tripped breaker halts the drain (the serial floor
            # keeps landing underneath; the breaker only stops OUR auto-action).
            if ls.breaker_tripped(state):
                b = ls.breaker_summary(state)
                ls.reconcile_fleet_to_baseline(state)
                ls.save_state(repo_root, state)
                _post_slack(
                    repo_root,
                    f"landing-lander drain: breaker tripped ({b['kind']}) — standing down. "
                    f"{b['context']}",
                )
                outcome, detail = "breaker_tripped", b["context"]
                break

            # RESUME: a recorded in-flight PR (crash-safe), else re-find an open
            # integration PR we authored. Resume watching it; do NOT open a new one.
            resume_pr = ls.current_integration_pr(state)
            if resume_pr is not None:
                # A recorded integration may have been removed from the queue after
                # a failed merge/rebase attempt. Do not blindly watch an open PR
                # unless the queue still owns it or can be requeued now.
                pr_state, _merge_sha, state_err = _pr_state(repo_root, int(resume_pr))
                if state_err is not None:
                    outcome, detail, rc = (
                        "resume_state_unreadable",
                        f"integration PR #{resume_pr} state unreadable: {state_err}",
                        EXIT_TERMINAL_FAIL,
                    )
                    break
                if pr_state == "OPEN":
                    queued, queue_payload = _ensure_owner_integration_queued(
                        repo_root, args, int(resume_pr)
                    )
                    if not queued:
                        recoverable_status, status = _recoverable_integration_status(queue_payload)
                        if recoverable_status is None:
                            outcome, detail, rc = (
                                "resume_queue_unverified",
                                (
                                    f"integration PR #{resume_pr} is open but queue ownership "
                                    f"could not be proven (status={status}); marker kept for retry"
                                ),
                                EXIT_TERMINAL_FAIL,
                            )
                            break
                        log.warning(
                            "drain: recorded integration PR #%s is not queue-owned/actionable "
                            "(%s); recovering instead of watching",
                            resume_pr,
                            status,
                        )
                        outcome, detail, rc, entry = _recover_and_dispose(
                            repo_root,
                            int(resume_pr),
                            state,
                            kind=f"not_queue_owned:{status}",
                            recovered_outcome="batch_not_queue_owned_recovered",
                            owner_args=args,
                        )
                        batches.append(entry)
                        if rc != EXIT_OK:
                            break
                        cooled_members = (entry.get("recovery") or {}).get("relabeled") or (
                            state.get("current_batch_members") or []
                        )
                        # INFRA vs SOURCE (see _is_infra_failure): a recorded
                        # integration that lost queue ownership to an infra failure
                        # (stale base / BASELINE_RED / freshness_gate_conflict) has
                        # innocent sources — rebuild on a fresh base, do not cool down.
                        if _is_infra_failure(f"not_queue_owned:{status}", status):
                            log.warning(
                                "drain: recorded integration #%s not-queue-owned via INFRA "
                                "failure (%s); skipping source cooldown for %d innocent PR(s)",
                                resume_pr,
                                status,
                                len(cooled_members),
                            )
                            entry["cooldown_skipped"] = "infra_failure"
                            entry["failure_class"] = "infra"
                        else:
                            entry["failure_class"] = "source"
                            cd_state = ls.load_state(repo_root)
                            ls.mark_batch_cooldown(
                                cd_state, cooled_members, seconds=BATCH_COOLDOWN_S, now=time.time()
                            )
                            ls.save_state(repo_root, cd_state)
                        continue
            if resume_pr is None:
                found = _find_authored_integration_pr(repo_root)
                if found is not None and int(found) in recovered_orphan_integrations:
                    log.warning(
                        "drain: ignoring already-recovered orphan integration PR #%s "
                        "during this drain",
                        found,
                    )
                    found = None
                if found is not None:
                    resume_pr = int(found)
                    log.warning("drain: resuming actionable integration PR #%s", resume_pr)
                    queued, queue_payload = _ensure_owner_integration_queued(
                        repo_root, args, resume_pr
                    )
                    if not queued:
                        recoverable_status, status = _recoverable_integration_status(queue_payload)
                        if recoverable_status is not None:
                            log.warning(
                                "drain: orphan integration PR #%s is not queue-owned/actionable "
                                "(%s); recovering instead of leaving it head-of-line",
                                resume_pr,
                                status,
                            )
                            members = state.get("current_batch_members") or _hydrate_members_from_pr(
                                repo_root, resume_pr
                            )
                            ls.set_current_integration(
                                state,
                                pr=resume_pr,
                                sha=state.get("current_integration_sha"),
                                members=members,
                            )
                            ls.save_state(repo_root, state)
                            outcome, detail, rc, entry = _recover_and_dispose(
                                repo_root,
                                resume_pr,
                                state,
                                kind=f"not_queue_owned:{status}",
                                recovered_outcome="orphan_not_queue_owned_recovered",
                                owner_args=args,
                            )
                            batches.append(entry)
                            if rc != EXIT_OK:
                                break
                            # A stale orphan with an INFRA failure (stale base /
                            # CONFLICT_REBASE_REQUIRED / BASELINE_RED /
                            # freshness_gate_conflict) has innocent sources and should be
                            # rebuilt on a fresh/repaired base immediately — do NOT cool
                            # them down. Other terminal statuses may reflect a genuine
                            # source problem (red checks, policy block), so cool those
                            # sources before any later batch attempt.
                            cooled_members = (entry.get("recovery") or {}).get(
                                "relabeled"
                            ) or members
                            if _is_infra_failure(
                                f"not_queue_owned:{status}", recoverable_status, status
                            ):
                                log.warning(
                                    "drain: orphan integration #%s not-queue-owned via INFRA "
                                    "failure (%s); skipping source cooldown for %d innocent "
                                    "PR(s)",
                                    resume_pr,
                                    status,
                                    len(cooled_members),
                                )
                                entry["cooldown_skipped"] = "infra_failure"
                                entry["failure_class"] = "infra"
                            else:
                                entry["failure_class"] = "source"
                                cd_state = ls.load_state(repo_root)
                                ls.mark_batch_cooldown(
                                    cd_state,
                                    cooled_members,
                                    seconds=BATCH_COOLDOWN_S,
                                    now=time.time(),
                                )
                                ls.save_state(repo_root, cd_state)
                            recovered_orphan_integrations.add(resume_pr)
                            resume_pr = None
                            continue
                        log.warning(
                            "drain: integration PR #%s is not queue-owned/actionable (%s); "
                            "continuing to source batching",
                            resume_pr,
                            status,
                        )
                        resume_pr = None
                    else:
                        log.warning(
                            "drain: integration PR #%s is queue-owned/actionable (%s)",
                            resume_pr,
                            queue_payload.get("status")
                            or (queue_payload.get("queueVerification") or {}).get("status"),
                        )
                if resume_pr is not None and found is not None:
                    # Hydrate members from the PR body when state lost them, so a
                    # later non-merge can re-label (not strand) the sources.
                    members = state.get("current_batch_members") or _hydrate_members_from_pr(
                        repo_root, resume_pr
                    )
                    ls.set_current_integration(
                        state,
                        pr=resume_pr,
                        sha=state.get("current_integration_sha"),
                        members=members,
                    )
                    ls.save_state(repo_root, state)

            if resume_pr is None:
                # No batch in flight -> gather + open the next one.
                try:
                    prs = _gather_ready_prs(repo_root)
                except GatherSourceError as exc:
                    ls.feed_stall(state, kind="pr_source_unreadable", context=str(exc))
                    ls.save_state(repo_root, state)
                    _post_slack(
                        repo_root,
                        f"landing-lander drain: PR source UNREADABLE — {exc}. Standing down.",
                    )
                    outcome, detail, rc = "pr_source_unreadable", str(exc), EXIT_TERMINAL_FAIL
                    break
                eligible = _eligible_numbers(repo_root, prs)
                # Exclude PRs on a batching cooldown (a recent batch of theirs failed
                # to merge): the serial floor lands those individually; we must not
                # re-batch a just-failed set. Prune expired cooldowns first.
                cd_state = ls.load_state(repo_root)
                ls.prune_batch_cooldowns(cd_state, time.time())
                ls.save_state(repo_root, cd_state)
                cooled = ls.cooled_down_prs(cd_state, time.time())
                eligible = [n for n in eligible if n not in cooled]
                if not eligible:
                    # Nothing batchable: backlog empty, or all remaining are on
                    # cooldown / conflicting (the serial floor is handling those).
                    outcome = "drained"
                    if cooled:
                        detail = (
                            f"{len(cooled)} PR(s) on batch cooldown (serial floor handling them)"
                        )
                    break

                land_args = argparse.Namespace(
                    mode=MODE_ACTIVE,
                    max=args.max,
                    session_id=args.session_id,
                    session_name=args.session_name,
                    session_source=args.session_source,
                    # Cooldown set -> engine excludes them AND keeps the FIFO race
                    # buffer on the remaining non-cooled PRs (preserves queue safety).
                    exclude=sorted(cooled),
                )
                land_rc, land_out = _land_core(repo_root, land_args)
                land_outcome = land_out.get("outcome")
                if land_outcome == "apply_failed":
                    outcome, detail, rc = "apply_failed", "batch_land --apply failed", land_rc
                    break
                if land_outcome in ("refused", "usage"):
                    # An INVARIANT refusal (lock lost / another host armed / breaker
                    # tripped after our earlier checks) — do NOT mask it as a healthy
                    # red no-op; stand down with a failure + alert.
                    _post_slack(
                        repo_root,
                        f"landing-lander drain: land refused ({land_outcome}); standing down "
                        "(invariant violation, not a clean no-op).",
                    )
                    outcome, detail, rc = (
                        "land_refused",
                        f"land refused: {land_outcome}",
                        EXIT_TERMINAL_FAIL,
                    )
                    break
                if land_outcome != "landed":
                    # red_no_op: no green subset to batch right now. In owner mode,
                    # source PRs are not on the legacy serial floor, so make the
                    # deferral concrete and step them out of owner intake instead of
                    # tripping the stall breaker on the same known conflicts.
                    dropped = land_out.get("dropped") or []
                    deferred = _defer_dropped_sources(repo_root, dropped) if dropped else []
                    state = ls.load_state(repo_root)
                    failed_deferrals = [d for d in deferred if not d.get("label_transitioned")]
                    # A benign cooldown/infra drop is NOT a deferral: it stays
                    # ready-for-agent, gated only by its local-state backoff. Count
                    # only genuinely relabeled sources as "deferred conflicts" so a
                    # cycle where every drop was a cooldown reports red_no_op (nothing
                    # batchable) rather than a phantom conflict deferral.
                    relabeled_deferrals = [d for d in deferred if d.get("label_added")]
                    if failed_deferrals:
                        failed_labels = ", ".join(
                            f"#{d.get('pr')}->{d.get('label_added')}" for d in failed_deferrals
                        )
                        _post_slack(
                            repo_root,
                            "landing-lander drain: deferral label transition failed for "
                            f"{failed_labels}; standing down so owner intake is not marked healthy.",
                        )
                        ls.record_pass_progress(
                            state,
                            ready_count=len(eligible),
                            landed_count=0,
                            context="drain deferral_failed",
                        )
                        outcome = "deferral_failed"
                        detail = f"failed to transition {len(failed_deferrals)} deferred PR label(s)"
                        rc = EXIT_TERMINAL_FAIL
                        batches.append(
                            {
                                "result": "deferral_failed",
                                "deferred": deferred,
                                "failed": failed_deferrals,
                            }
                        )
                    elif relabeled_deferrals:
                        ls.reset_breaker(state, dim=ls.BREAKER_STALL)
                    else:
                        ls.record_pass_progress(
                            state,
                            ready_count=len(eligible),
                            landed_count=0,
                            context="drain red_no_op",
                        )
                    ls.save_state(repo_root, state)
                    if failed_deferrals:
                        break
                    if relabeled_deferrals:
                        outcome = "deferred_conflicts"
                        detail = f"deferred {len(relabeled_deferrals)} conflicting PR(s)"
                        batches.append(
                            {"result": "deferred_conflicts", "deferred": relabeled_deferrals}
                        )
                    else:
                        # Either no drops, or every drop was a benign cooldown/infra
                        # exclusion (sources stay ready-for-agent, local backoff gates
                        # them). Nothing batchable right now -> healthy red_no_op.
                        outcome = "red_no_op"
                    break
                resume_pr = land_out.get("integration_pr")
                if resume_pr is None:
                    outcome, detail = "landed_no_pr_number", "engine landed but reported no PR #"
                    break
                resume_pr = int(resume_pr)

            # WATCH the integration PR until it MERGES (the serial queue lands it).
            watch_status, merge_sha = _watch_integration_pr(
                repo_root,
                args,
                resume_pr,
                poll_interval=poll_interval,
                max_polls=max_polls,
                ensure_queue=True,
            )
            if watch_status == "owner_lost":
                outcome, detail, rc = (
                    "owner_lost",
                    "active owner marker changed while waiting; standing down",
                    EXIT_LOCK_REFUSED,
                )
                batches.append({"integration_pr": resume_pr, "result": "owner_lost"})
                break
            if watch_status.startswith("not_queue_owned:"):
                state = ls.load_state(repo_root)
                members = state.get("current_batch_members") or []
                outcome, detail, rc, entry = _recover_and_dispose(
                    repo_root,
                    resume_pr,
                    state,
                    kind=watch_status,
                    recovered_outcome="batch_not_queue_owned_recovered",
                    owner_args=args,
                )
                batches.append(entry)
                if rc != EXIT_OK:
                    break
                # INFRA vs SOURCE: a not-queue-owned recovery caused by an infra
                # failure (BASELINE_RED / CONFLICT_REBASE_REQUIRED / stale base /
                # freshness_gate_conflict) means the SOURCES ARE INNOCENT — the
                # candidate was stale or the master baseline was red. Rebuild on a
                # fresh/repaired base next tick; do NOT cool down (or later defer)
                # the innocent sources. Only a source-attributable status cools down.
                cooled_members = (entry.get("recovery") or {}).get("relabeled") or members
                if _is_infra_failure(watch_status):
                    log.warning(
                        "drain: batch #%s not-queue-owned via INFRA failure (%s); "
                        "skipping source cooldown for %d innocent PR(s), will rebuild "
                        "on a fresh base",
                        resume_pr,
                        watch_status,
                        len(cooled_members),
                    )
                    entry["cooldown_skipped"] = "infra_failure"
                    entry["failure_class"] = "infra"
                else:
                    entry["failure_class"] = "source"
                    cd_state = ls.load_state(repo_root)
                    ls.mark_batch_cooldown(
                        cd_state, cooled_members, seconds=BATCH_COOLDOWN_S, now=time.time()
                    )
                    ls.save_state(repo_root, cd_state)
                continue
            if watch_status in ("watch_timeout", "closed"):
                # Non-merge: the sources were stepped out of the queue at open.
                # Recover (confirm-closed + re-label so the serial floor lands them).
                # On SUCCESS, put the set on a batching cooldown and CONTINUE draining
                # the rest of the backlog — one bad batch must not halt the whole
                # drive. On a recovery FAILURE (marker kept) STOP for attention.
                kind = "closed_unmerged" if watch_status == "closed" else "watch_timeout"
                rec_name = (
                    "batch_unmerged_recovered"
                    if watch_status == "closed"
                    else "watch_timeout_recovered"
                )
                state = ls.load_state(repo_root)
                members = state.get("current_batch_members") or []
                outcome, detail, rc, entry = _recover_and_dispose(
                    repo_root, resume_pr, state, kind=kind, recovered_outcome=rec_name, owner_args=args
                )
                batches.append(entry)
                if rc != EXIT_OK:
                    break  # recovery failed (marker kept) -> stop for attention
                if outcome in ("batch_unmerged_recovered", "watch_timeout_recovered"):
                    # A real non-merge: cooldown the set so the next iteration does
                    # NOT re-batch it; the serial floor lands them individually
                    # (isolating any genuinely bad PR). merged_after_watch_gave_up
                    # actually merged, so there is nothing to cool down. Use the
                    # ACTUALLY-recovered set (recovery may HYDRATE members from the
                    # PR body when state had none, e.g. an orphan resume) — never the
                    # stale pre-call `members`, or a hydrated set would re-batch.
                    cooled_members = (entry.get("recovery") or {}).get("relabeled") or members
                    # INFRA vs SOURCE: a closed/timed-out integration PR the queue
                    # rejected for an infra reason (BASELINE_RED / stale base) carries
                    # that classification in its comments. Innocent sources must NOT be
                    # cooled down for a red master baseline or a fast-lane that moved
                    # master; rebuild on a fresh/repaired base next tick instead.
                    infra_marker = _integration_infra_rejection(repo_root, resume_pr)
                    if infra_marker is not None:
                        log.warning(
                            "drain: batch #%s did not merge via INFRA failure (%s); "
                            "skipping source cooldown for %d innocent PR(s), will rebuild "
                            "on a fresh base",
                            resume_pr,
                            infra_marker,
                            len(cooled_members),
                        )
                        entry["cooldown_skipped"] = "infra_failure"
                        entry["failure_class"] = "infra"
                    else:
                        entry["failure_class"] = "source"
                        cd_state = ls.load_state(repo_root)
                        ls.mark_batch_cooldown(
                            cd_state, cooled_members, seconds=BATCH_COOLDOWN_S, now=time.time()
                        )
                        ls.save_state(repo_root, cd_state)
                continue

            # MERGED. Resolve the landed master tip from ground truth.
            merged_tip = _resolve_master_tip(repo_root, merge_sha)
            state = ls.load_state(repo_root)
            members = state.get("current_batch_members") or []

            # DEPLOY + SMOKE (gated behind --deploy; DEFAULT OFF for the first run).
            deploy_result = "skipped (--deploy off)"
            if args.deploy and merged_tip and SHA_RE.match(merged_tip):
                deploy_result = _drain_deploy_and_smoke(repo_root, args, merged_tip)
                if deploy_result.startswith("failed"):
                    outcome, detail, rc = (
                        "deploy_or_smoke_failed",
                        deploy_result,
                        EXIT_TERMINAL_FAIL,
                    )
                    batches.append(
                        {
                            "integration_pr": resume_pr,
                            "merge_sha": merged_tip,
                            "result": deploy_result,
                        }
                    )
                    break

            # RECONCILE the source PRs (idempotent; engine refuses unless merged).
            rec_args = _owner_args(args, integration_pr=resume_pr)
            rec_rc, _rec_out = _reconcile_core(repo_root, rec_args)
            if rec_rc != EXIT_OK:
                # The batch MERGED (its changes are in master) but closing the
                # sources failed. KEEP the in-flight marker so a restart resumes +
                # RETRIES reconcile, surface a failure (do NOT report a clean
                # drain), and stop.
                _post_slack(
                    repo_root,
                    f"landing-lander drain: batch #{resume_pr} MERGED but reconcile "
                    "(close sources) failed; sources left open, marker kept for retry.",
                )
                outcome, detail, rc = (
                    "reconcile_failed",
                    f"integration PR #{resume_pr} merged but source reconcile failed",
                    EXIT_TERMINAL_FAIL,
                )
                batches.append(
                    {
                        "integration_pr": resume_pr,
                        "merge_sha": merged_tip,
                        "result": "merged_reconcile_failed",
                    }
                )
                break

            # Clear the in-flight marker only AFTER merge + SUCCESSFUL reconcile.
            state = ls.load_state(repo_root)
            ls.mark_integration_reconciled(state, resume_pr)
            ls.clear_current_integration(state)
            state["last_live_sha"] = (
                merged_tip
                if (args.deploy and deploy_result.startswith("deployed+"))
                else state.get("last_live_sha")
            )
            ls.save_state(repo_root, state)
            batches.append(
                {
                    "integration_pr": resume_pr,
                    "merge_sha": merged_tip,
                    "members": members,
                    "deploy": deploy_result,
                    "result": "merged",
                }
            )
            _write_heartbeat(repo_root, args, phase="drain", state=ls.load_state(repo_root))
            # Loop back: re-gather and open the next batch immediately.
        else:
            # Ran the full iteration budget without breaking -> cap reached.
            outcome = "iteration_cap_reached"
            detail = f"hit --max-iterations={max_iters} with work possibly remaining"

        out = {
            "outcome": outcome,
            "batches_landed": [b for b in batches if b.get("result") == "merged"],
            "batches": batches,
            "iterations": len(batches),
            "detail": detail,
        }
        stream = sys.stderr if rc != EXIT_OK else sys.stdout
        print(json.dumps(out, separators=(",", ":")), file=stream)
        return rc
    finally:
        if claimed_owner:
            active_owner_release(repo_root, args)
        if acquired_lock:
            lock_release(repo_root)


def _eligible_numbers(repo_root: str, prs: list[dict]) -> list[int]:
    """ready-for-agent MINUS self-managed, sensitive double-guarded (shared by
    pass + drain)."""
    eligible: list[int] = []
    for pr in prs:
        labels = {lb.get("name") for lb in (pr.get("labels") or [])}
        if SELF_MANAGED_LABEL in labels or READY_LABEL not in labels:
            continue
        if _paths_are_sensitive(repo_root, pr.get("files") or []):
            continue
        eligible.append(pr.get("number"))
    return eligible


TRAIN_ACTIVE_VERDICTS = {
    "candidate_building",
    "deploy_in_progress",
    "orchestrator_in_progress",
    "smoke_pending",
}
TRAIN_RETRYABLE_BLOCKED_VERDICTS = {
    "blocked_current_pointer_missing",
    "blocked_runtime_lock_active_owner",
}
TRAIN_DISPATCH_VERDICTS = {
    "candidate_ready_no_active_deploy",
    "missing_candidate_no_active_ci",
}


def _train_coverage_verdict(repo_root: str, sha: str, status: dict) -> tuple[str, str, str]:
    backend = _coverage_verdict(repo_root, sha, _service_train_status(status, "backend"))
    frontend = _coverage_verdict(repo_root, sha, _service_train_status(status, "frontend"))
    if "failed" in (backend, frontend) or "unknown" in (backend, frontend):
        return "failed", backend, frontend
    if backend == "live" and frontend == "live":
        return "live", backend, frontend
    if "degraded" in (backend, frontend):
        return "degraded", backend, frontend
    return "covered", backend, frontend


def _train_service_summary(status: dict) -> list[tuple[str, str, str]]:
    summary = []
    for service in ("backend", "frontend"):
        svc = _service_train_status(status, service)
        summary.append((service, _service_train_verdict(svc), _service_train_next_action(svc)))
    return summary


def _dispatch_release_train(repo_root: str, args, sha: str) -> tuple[int, str]:
    """Dispatch the normal deploy helper for latest master.

    The helper owns candidate rebuild, orchestrator dedupe, no-runtime skips, and
    post-deploy smoke. The lander intentionally does not dispatch backend/frontend
    deploy workflows directly from the drain loop; direct explicit deploys can race
    trusted candidate creation.
    """
    fake = os.environ.get("LANDING_LANDER_FAKE_DEPLOY_HELPER")
    if fake is not None:
        if fake in ("1", "ok"):
            return EXIT_OK, "fake deploy helper dispatched"
        return EXIT_TERMINAL_FAIL, f"fake deploy helper failure: {fake}"

    refreshed, refresh_err = _refresh_origin_master(repo_root)
    if not refreshed:
        return EXIT_TERMINAL_FAIL, f"could not refresh origin/master before deploy: {refresh_err}"
    tip, tip_err = _origin_master_tip(repo_root)
    if tip is None:
        return EXIT_TERMINAL_FAIL, f"could not determine origin/master before deploy: {tip_err}"
    if not _is_ancestor(repo_root, sha, tip):
        return (
            EXIT_TERMINAL_FAIL,
            f"landed sha {sha} is not included in current origin/master {tip}",
        )

    env = dict(os.environ)
    env.setdefault("LANDING_DEPLOY_REASON", f"landing-lander batch {sha}")
    cmd = ["bash", release_deploy_path(repo_root), "all"]
    proc = _run(cmd, cwd=repo_root, env=env)
    detail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return (EXIT_OK if proc.returncode == 0 else EXIT_TERMINAL_FAIL), (
        detail or f"release_deploy.sh all rc={proc.returncode}"
    )


def _record_train_live(repo_root: str, sha: str, status: dict, verdict: str) -> None:
    state = ls.load_state(repo_root)
    state["last_live_sha"] = status.get("latest_master_sha") or status.get("live_sha") or sha
    ls.save_state(repo_root, state)
    _audit(
        repo_root,
        subcommand="smoke",
        phase="smoke",
        mode=MODE_ACTIVE,
        verdict=verdict,
        sha=sha,
    )


def _drain_deploy_and_smoke(repo_root: str, args, sha: str) -> str:
    """Deploy the merged batch SHA through the normal release train, then wait
    until train-status proves the batch is live/covered.

    This deliberately avoids direct explicit backend/frontend deploy dispatches:
    those can run before trusted candidate records exist. The deploy helper owns
    candidate rebuilds, orchestrator dedupe, no-runtime skips, and smoke.
    """
    max_polls = max(1, int(getattr(args, "watch_max_polls", 1) or 1))
    deploy_poll_cap = max(1, _env_int("LANDING_LANDER_DEPLOY_MAX_POLLS", 8))
    max_polls = min(max_polls, deploy_poll_cap)
    interval = max(0.0, float(getattr(args, "poll_interval", 0.0) or 0.0))
    dispatched = False
    last_detail = "train-status not checked"

    for poll_idx in range(max_polls):
        owner_ok, owner_reason = active_owner_touch(repo_root, args, phase="deploy")
        if not owner_ok:
            return f"failed: deploy (owner lost: {owner_reason})"
        _write_heartbeat(repo_root, args, phase="deploy", state=ls.load_state(repo_root))
        status, status_err = _train_status(repo_root, sha)
        if status_err is not None:
            last_detail = f"train-status unreadable: {status_err}"
            if poll_idx < max_polls - 1 and interval > 0:
                owner_ok, owner_reason = active_owner_touch(repo_root, args, phase="deploy_wait")
                if not owner_ok:
                    return f"failed: deploy (owner lost: {owner_reason})"
                _write_heartbeat(repo_root, args, phase="deploy_wait", state=ls.load_state(repo_root))
                time.sleep(interval)
            continue

        verdict, backend_cov, frontend_cov = _train_coverage_verdict(repo_root, sha, status)
        if verdict != "failed":
            _record_train_live(repo_root, sha, status, verdict)
            return f"deployed+{verdict}"

        service_summary = _train_service_summary(status)
        active = [
            (svc, v, action)
            for svc, v, action in service_summary
            if v in TRAIN_ACTIVE_VERDICTS or v in TRAIN_RETRYABLE_BLOCKED_VERDICTS
        ]
        dispatchable = [
            (svc, v, action) for svc, v, action in service_summary if v in TRAIN_DISPATCH_VERDICTS
        ]
        blocked = [(svc, v, action) for svc, v, action in service_summary if v.startswith("blocked")]
        if active:
            last_detail = "; ".join(f"{svc}:{v}:{action}" for svc, v, action in active)
        elif blocked:
            detail = "; ".join(f"{svc}:{v}:{action}" for svc, v, action in blocked)
            return f"failed: deploy ({detail})"
        elif (dispatchable or not dispatched) and not dispatched:
            _audit(
                repo_root,
                subcommand="deploy",
                phase="deploy",
                mode=MODE_ACTIVE,
                stage="before",
                sha=sha,
                services="bf",
            )
            d_rc, d_detail = _dispatch_release_train(repo_root, args, sha)
            if d_rc != EXIT_OK:
                return f"failed: deploy ({d_detail})"
            state = ls.load_state(repo_root)
            state["last_deploy_sha"] = sha
            ls.save_state(repo_root, state)
            _audit(
                repo_root,
                subcommand="deploy",
                phase="deploy",
                mode=MODE_ACTIVE,
                stage="after",
                sha=sha,
                dispatched=["release-train"],
            )
            dispatched = True
            last_detail = d_detail
        else:
            service_detail = "; ".join(
                f"{svc}:{v or 'no-verdict'}:{action}" for svc, v, action in service_summary
            )
            return (
                "failed: smoke "
                f"(not covered; backend={backend_cov}, frontend={frontend_cov}; {service_detail})"
            )

        if poll_idx < max_polls - 1 and interval > 0:
            owner_ok, owner_reason = active_owner_touch(repo_root, args, phase="deploy_wait")
            if not owner_ok:
                return f"failed: deploy (owner lost: {owner_reason})"
            _write_heartbeat(repo_root, args, phase="deploy_wait", state=ls.load_state(repo_root))
            time.sleep(interval)

    return f"deferred: deploy/smoke evidence (wait timeout; last train state: {last_detail})"


def cmd_pass(repo_root: str, args) -> int:
    """One idempotent, crash-safe iteration of the §4 loop. In shadow mode it
    runs the read-only stages (host-preflight, gather, assemble, smoke-read) and
    REPORTS what it WOULD land/deploy without doing it."""
    trace: list[str] = []
    mode = _mode(args)

    # -1 HOST-PREFLIGHT.
    others = ls.other_armed_hosts(repo_root, this_host=socket.gethostname())
    trace.append("host-preflight")
    if others:
        out = {
            "phase_trace": trace,
            "outcome": "stand_down",
            "next_action": "wait",
            "reason": f"host {others[0]} armed",
        }
        print(json.dumps(out, separators=(",", ":")))
        return EXIT_HOST_REFUSED

    if mode == MODE_ACTIVE and not owner_flag_enabled(repo_root):
        out = {
            "phase_trace": trace,
            "outcome": "stand_down",
            "next_action": "wait",
            "reason": f"{OWNER_FLAG_ENV} is not enabled; old queue ownership remains active",
        }
        print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
        return EXIT_INVARIANT

    if mode == MODE_ACTIVE:
        lease_refusal = foreign_live_lease_refusal(repo_root, args)
        if lease_refusal:
            out = {
                "phase_trace": trace,
                "outcome": "stand_down",
                "next_action": "wait",
                "reason": lease_refusal,
            }
            print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
            return EXIT_LOCK_REFUSED

    # 0 LOCK (only in active mode; shadow does not need exclusivity to observe).
    acquired_lock = False
    claimed_owner = False
    if mode == MODE_ACTIVE and os.environ.get("LANDING_LANDER_SKIP_LOCK_CHECK") != "1":
        ok, info = lock_acquire(repo_root, stale_seconds=args.stale_seconds)
        trace.append("lock")
        if not ok:
            out = {
                "phase_trace": trace,
                "outcome": "stand_down",
                "next_action": "wait",
                "reason": "live other lock holder",
                "lock": info,
            }
            print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
            return EXIT_LOCK_REFUSED
        acquired_lock = True

    try:
        claimed_owner = active_owner_claim(repo_root, args, phase="pass")
        state = ls.load_state(repo_root)
        # 1 HEARTBEAT.
        _write_heartbeat(repo_root, args, phase="start", state=state)
        trace.append("heartbeat")

        # 3 BREAKER GATE.
        if ls.breaker_tripped(state):
            trace.append("breaker_gate")
            # Scale fleet down to baseline (always allowed) and stand down.
            ls.reconcile_fleet_to_baseline(state)
            ls.save_state(repo_root, state)
            _write_heartbeat(repo_root, args, phase="breaker_tripped", state=state)
            b = ls.breaker_summary(state)
            _post_slack(
                repo_root,
                f"landing-lander: breaker tripped ({b['kind']}) — standing down. {b['context']}",
            )
            out = {
                "phase_trace": trace,
                "outcome": "breaker_tripped",
                "next_action": "await_reset",
                "breaker": b,
            }
            print(json.dumps(out, separators=(",", ":")))
            return EXIT_OK

        # 4 GATHER.
        try:
            prs = _gather_ready_prs(repo_root)
        except GatherSourceError as exc:
            # A broken PR source is NOT idle. Stand down with an alert (and feed a
            # STALL input, like the PAT-401 path) so a chronically-broken gh trips
            # the breaker rather than masquerading as 'nothing to do'.
            ls.feed_stall(state, kind="pr_source_unreadable", context=str(exc))
            ls.save_state(repo_root, state)
            _write_heartbeat(repo_root, args, phase="degraded", state=state)
            _post_slack(
                repo_root,
                f"landing-lander: PR source UNREADABLE — {exc}. Standing down (not idle).",
            )
            out = {
                "phase_trace": trace,
                "outcome": "pr_source_unreadable",
                "next_action": "wait",
                "reason": str(exc),
            }
            print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
            return EXIT_TERMINAL_FAIL
        eligible = []
        for pr in prs:
            labels = {lb.get("name") for lb in (pr.get("labels") or [])}
            if SELF_MANAGED_LABEL in labels or READY_LABEL not in labels:
                continue
            if _paths_are_sensitive(repo_root, pr.get("files") or []):
                continue
            eligible.append(pr.get("number"))
        trace.append("gather")
        if not eligible:
            _write_heartbeat(repo_root, args, phase="idle", state=state)
            out = {"phase_trace": trace, "outcome": "idle", "next_action": "wait"}
            print(json.dumps(out, separators=(",", ":")))
            return EXIT_OK

        # 5 ASSEMBLE (read-only).
        max_size = args.max if args.max is not None else _env_int("LANDING_BATCH_MAX_SIZE", 10)
        assemble_cmd = [
            sys.executable,
            batch_land_path(repo_root),
            "--dry-run",
            "--json",
            "--repo-root",
            repo_root,
            "--max",
            str(max_size),
            "--required-label",
            READY_LABEL,
            "--fill-to-max",
            "--allow-conflicting-sources",
        ]
        if mode == MODE_SHADOW:
            # Watch-only is a MERGE PREVIEW: combine the branches + detect conflicts
            # WITHOUT running the test suite locally (--skip-heavy marks the heavy
            # backend/frontend/docs lanes ok without executing them). The build servers
            # validate the combined tree at LAND time, not this machine.
            assemble_cmd.append("--skip-heavy")
        proc = _run(assemble_cmd, cwd=repo_root)
        assembled = _last_json_obj(proc.stdout + "\n" + proc.stderr)
        trace.append("assemble")
        if assembled is None or proc.returncode != 0:
            # A crashed assembler must NOT be classified as a benign all-red no-op.
            # Stand down with an alert; in active mode feed a STALL input.
            if mode == MODE_ACTIVE:
                ls.feed_stall(
                    state,
                    kind="assembler_failed",
                    context=f"batch_land --dry-run rc={proc.returncode}",
                )
                ls.save_state(repo_root, state)
            _write_heartbeat(repo_root, args, phase="degraded", state=state)
            _post_slack(
                repo_root,
                f"landing-lander: ASSEMBLER FAILED (rc={proc.returncode}); standing down.",
            )
            out = {
                "phase_trace": trace,
                "outcome": "assemble_failed",
                "next_action": "wait",
                "rc": proc.returncode,
            }
            print(json.dumps(out, separators=(",", ":")), file=sys.stderr)
            return EXIT_TERMINAL_FAIL
        green = bool(assembled.get("green"))
        include = _pr_numbers(assembled.get("included"))

        if mode == MODE_SHADOW:
            # Watch-only MERGE PREVIEW (assembled with --skip-heavy above): report which
            # PRs combine cleanly and which CONFLICT, WITHOUT a local test run. The build
            # servers validate the combined tree at land time. This report is the AGENT's
            # INPUT -- per the SKILL the agent then reasons about each conflict (resolve
            # vs exclude+ping) and which set it would actually batch -- not a final verdict.
            excluded = assembled.get("excluded") or []
            conflicts = [
                {"pr": _pr_num(e), "reason": e.get("reason")}
                for e in excluded
                if (e.get("reason") or "").startswith("conflict")
            ]
            _write_heartbeat(repo_root, args, phase="assemble", state=state)
            out = {
                "phase_trace": trace,
                "outcome": "shadow_report",
                "mode": MODE_SHADOW,
                "would_batch": include,  # PRs that COMBINE cleanly (merge-preview)
                "conflicts": conflicts,  # PRs that clash -> agent decides resolve vs ping
                "excluded": [{"pr": _pr_num(e), "reason": e.get("reason")} for e in excluded],
                "eligible_count": len(eligible),
                "validated": False,  # NOT tested locally; CI validates the tree at land time
                "next_action": "report_only",
                "note": "merge-preview only (no local tests); CI validates the combined tree at land time",
            }
            ls.record_pass_progress(
                state, ready_count=len(eligible), landed_count=0, context="shadow pass"
            )
            # Shadow STALL counting would mislabel a watch-only run as stalled;
            # reset it so shadow never trips a breaker.
            ls.record_pass_progress(state, ready_count=0, landed_count=0)
            ls.save_state(repo_root, state)
            print(json.dumps(out, separators=(",", ":")))
            return EXIT_OK

        # ACTIVE mode from here on.
        if not green or not include:
            # all-red -> red_no_op (HEALTHY), back off, feed STALL accounting.
            ls.reset_failure(state)
            ls.record_pass_progress(
                state, ready_count=len(eligible), landed_count=0, context="all-excluded red_no_op"
            )
            ls.save_state(repo_root, state)
            _write_heartbeat(repo_root, args, phase="assemble", state=state)
            out = {"phase_trace": trace, "outcome": "red_no_op", "next_action": "back_off"}
            print(json.dumps(out, separators=(",", ":")))
            return EXIT_OK

        # 6 LAND. Consume cmd_land's CLASSIFIED outcome, never the bare rc: a healthy
        # red_no_op also exits 0, so keying "landed" off rc==EXIT_OK would falsely
        # report a no-op as landed and send the operator to deploy a phantom batch.
        trace.append("land")
        land_args = argparse.Namespace(
            mode=MODE_ACTIVE,
            max=max_size,
            session_id=args.session_id,
            session_name=args.session_name,
            session_source=args.session_source,
        )
        rc, land_out = _land_core(repo_root, land_args)
        outcome = land_out.get("outcome")
        landed = outcome == "landed"
        state = ls.load_state(repo_root)
        ls.record_pass_progress(
            state,
            ready_count=len(eligible),
            landed_count=1 if landed else 0,  # red_no_op => 0 => still feeds STALL
            context="active land pass",
        )
        ls.save_state(repo_root, state)
        _write_heartbeat(repo_root, args, phase="land", state=state)
        if outcome == "landed":
            next_action = "watch_to_merge_then_deploy"
        elif outcome == "red_no_op":
            next_action = "back_off"  # nothing landed -> do NOT deploy
        else:
            next_action = "investigate"  # apply_failed / refused / usage
        out = {
            "phase_trace": trace,
            "outcome": outcome,
            "merged_prs": land_out.get("merged_prs"),
            "integration_sha": land_out.get("integration_sha"),
            "next_action": next_action,
        }
        print(json.dumps(out, separators=(",", ":")))
        return rc
    finally:
        if claimed_owner:
            active_owner_release(repo_root, args)
        if acquired_lock:
            lock_release(repo_root)


def cmd_loop(repo_root: str, args) -> int:
    """Local scheduler when the host has no native one. Repeats `pass`."""
    interval = max(1.0, float(args.interval) * 60.0)
    while True:
        cmd_pass(repo_root, args)
        time.sleep(interval)


def cmd_cycle(repo_root: str, args) -> int:
    """Owner-facing release cycle.

    Shadow mode runs the reasoning preview (`pass`): gather ready-for-agent PRs,
    assemble a scratch candidate, surface conflicts/exclusions, and stop.
    Active mode runs the full drain loop: open integration PRs, watch merge,
    reconcile sources, and monitor/deploy/smoke unless --no-deploy is set.
    """
    if not _is_active(args):
        return cmd_pass(repo_root, args)
    args.deploy = not getattr(args, "no_deploy", False)
    return cmd_drain(repo_root, args)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# --------------------------------------------------------------------------- #
# Argument parsing.
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="landing_lander.py", description="The landing-lander orchestration CLI."
    )
    ap.add_argument("--repo-root", default=None)
    ap.add_argument(
        "--mode",
        choices=[MODE_SHADOW, MODE_ACTIVE],
        default=os.environ.get("LANDING_LANDER_MODE", MODE_SHADOW),
        help="shadow (default; watch-only, never mutates) | active (real action)",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("host-preflight")

    g = sub.add_parser("gather")
    g.add_argument("--json", action="store_true")

    a = sub.add_parser("assemble")
    a.add_argument("--json", action="store_true")
    a.add_argument("--max", type=int, default=None)

    ln = sub.add_parser("land")
    ln.add_argument("--json", action="store_true")
    ln.add_argument("--max", type=int, default=None)
    ln.add_argument("--stale-seconds", type=float, default=1800.0)
    ln.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    ln.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    ln.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))

    rc = sub.add_parser("reconcile")
    rc.add_argument("--integration-pr", type=int, required=True)
    rc.add_argument("--json", action="store_true")
    rc.add_argument("--stale-seconds", type=float, default=1800.0)

    dp = sub.add_parser("deploy")
    dp.add_argument("--batch-sha", required=True)
    dp.add_argument("--services", required=True, help="b|f|bf")
    dp.add_argument("--json", action="store_true")
    dp.add_argument("--stale-seconds", type=float, default=1800.0)

    sm = sub.add_parser("smoke")
    sm.add_argument("--batch-sha", required=True)
    sm.add_argument("--json", action="store_true")
    sm.add_argument("--stale-seconds", type=float, default=1800.0)

    br = sub.add_parser("breaker")
    br.add_argument("action", choices=["status", "trip", "reset"])
    br.add_argument("--dim", choices=[ls.BREAKER_FAILURE, ls.BREAKER_STALL], default=None)
    br.add_argument("--json", action="store_true")

    hb = sub.add_parser("heartbeat")
    hb.add_argument("--phase", default="start")

    sr = sub.add_parser("scale-runners")
    sr.add_argument("direction", choices=["up", "down"])
    sr.add_argument("--json", action="store_true")

    ps = sub.add_parser("pass")
    ps.add_argument("--json", action="store_true")
    ps.add_argument("--max", type=int, default=None)
    ps.add_argument("--stale-seconds", type=float, default=1800.0)
    ps.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    ps.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    ps.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))

    dr = sub.add_parser("drain")
    dr.add_argument("--json", action="store_true")
    dr.add_argument(
        "--max",
        type=int,
        default=None,
        help="per-batch PR cap (default LANDING_BATCH_MAX_SIZE / 10)",
    )
    dr.add_argument(
        "--deploy",
        action="store_true",
        help="After each batch merges, deploy+smoke the merged SHA. DEFAULT OFF "
        "(the first drain runs land-only; flip on once the merge loop is proven).",
    )
    dr.add_argument(
        "--max-iterations",
        type=int,
        default=_env_int("LANDING_LANDER_DRAIN_MAX_ITERS", 25),
        help="Hard cap on integration batches per drain run (don't spin forever).",
    )
    dr.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("LANDING_LANDER_DRAIN_POLL_INTERVAL", "30")),
        help="Seconds between integration-PR merge-state polls.",
    )
    dr.add_argument(
        "--watch-max-polls",
        type=int,
        default=_env_int("LANDING_LANDER_DRAIN_WATCH_MAX_POLLS", 120),
        help="Max polls to await a single integration PR merge before timing out.",
    )
    dr.add_argument("--stale-seconds", type=float, default=1800.0)
    dr.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    dr.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    dr.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))

    lp = sub.add_parser("loop")
    lp.add_argument("--interval", type=float, default=3.0, help="minutes between passes")
    lp.add_argument("--max", type=int, default=None)
    lp.add_argument("--stale-seconds", type=float, default=1800.0)
    lp.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    lp.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    lp.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))

    cy = sub.add_parser("cycle")
    cy.add_argument("--json", action="store_true")
    cy.add_argument("--max", type=int, default=None)
    cy.add_argument(
        "--no-deploy",
        action="store_true",
        help="Active cycle only: stop after merge + source reconciliation instead of deploy/smoke tracking.",
    )
    cy.add_argument(
        "--max-iterations",
        type=int,
        default=_env_int("LANDING_LANDER_DRAIN_MAX_ITERS", 25),
        help="Hard cap on integration batches per active cycle run.",
    )
    cy.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("LANDING_LANDER_DRAIN_POLL_INTERVAL", "30")),
        help="Seconds between integration-PR merge-state polls in active mode.",
    )
    cy.add_argument(
        "--watch-max-polls",
        type=int,
        default=_env_int("LANDING_LANDER_DRAIN_WATCH_MAX_POLLS", 120),
        help="Max polls to await a single integration PR merge before timing out.",
    )
    cy.add_argument("--stale-seconds", type=float, default=1800.0)
    cy.add_argument("--session-id", default=os.environ.get("BATCH_LAND_SESSION_ID", ""))
    cy.add_argument("--session-name", default=os.environ.get("BATCH_LAND_SESSION_NAME", ""))
    cy.add_argument("--session-source", default=os.environ.get("BATCH_LAND_SESSION_SOURCE", ""))

    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")

    au = sub.add_parser("audit")
    au.add_argument("--tail", type=int, default=None)
    au.add_argument("--json", action="store_true")

    return ap


_DISPATCH = {
    "host-preflight": cmd_host_preflight,
    "gather": cmd_gather,
    "assemble": cmd_assemble,
    "land": cmd_land,
    "reconcile": cmd_reconcile,
    "deploy": cmd_deploy,
    "smoke": cmd_smoke,
    "breaker": cmd_breaker,
    "heartbeat": cmd_heartbeat,
    "scale-runners": cmd_scale_runners,
    "pass": cmd_pass,
    "drain": cmd_drain,
    "cycle": cmd_cycle,
    "loop": cmd_loop,
    "status": cmd_status,
    "audit": cmd_audit,
}


# Standalone mutating subcommands that must run UNDER the lander lock when invoked
# directly in active mode. (`pass`/`loop` acquire the lock themselves; `breaker`
# and `scale-runners down` are deliberate lock-independent operability paths.)
# Without this, a standalone `deploy`/`smoke`/`reconcile` would always refuse on
# `lock_held_by_us` (the deploy half of the pipeline would be non-functional).
_STANDALONE_LOCKED = {"land", "deploy", "smoke", "reconcile"}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = _repo_root(args.repo_root)
    cmd = args.command

    needs_lock = (
        cmd in _STANDALONE_LOCKED
        and _is_active(args)
        and os.environ.get("LANDING_LANDER_SKIP_LOCK_CHECK") != "1"
        # shadow-blocked subcommands never reach the lock check; they short-circuit.
    )
    if not needs_lock:
        return _DISPATCH[cmd](repo_root, args)

    # Acquire + HOLD the lock for this standalone mutation, re-asserting ownership
    # in-process (the per-mutation lock check inside the subcommand then passes).
    stale = getattr(args, "stale_seconds", 1800.0)
    ok, info = lock_acquire(repo_root, stale_seconds=stale)
    if not ok:
        print(
            json.dumps(
                {"refused": "could not acquire lander lock", "lock": info}, separators=(",", ":")
            ),
            file=sys.stderr,
        )
        return EXIT_LOCK_REFUSED
    try:
        return _DISPATCH[cmd](repo_root, args)
    finally:
        lock_release(repo_root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
