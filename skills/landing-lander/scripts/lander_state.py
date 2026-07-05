#!/usr/bin/env python3
"""Durable state for the landing-lander: heartbeat, breaker counters, fleet-scale
ledger, fixer/exclusion ledger, and an append-only audit log.

This module owns *only data*. It contains NO merge / validate / fast-forward /
deploy / push primitive — those live in the reused engines (``batch_land.py``,
``landing_batch_drainer.py``, ``release_deploy.sh``, the deploy workflows) which the
lander shells. The lander's trusted-kernel model keeps the irreversible
mutations behind the already-audited tools and keeps *reasoning state* here.

Single-writer contract: every mutating write happens while the caller holds the
lander lock (``claude_orchestrator_lock.py`` against
``.local-state/landing-lander.lock``). Writes are atomic (``.tmp`` + ``os.replace``),
mirroring ``claude_orchestrator_lock._atomic_write``.

State files (all under ``<repo>/.local-state/landing-lander/`` except the
human-facing heartbeat, which is at ``<repo>/.local-state/landing-lander-state.md``
to match the spec):

  state.json                 machine state (breaker, fleet, ledgers, last_*)
  ../landing-lander-state.md heartbeat markdown (spec format, §8)
  audit.jsonl                append-only audit trail (before+after each mutation)
  host-registry.json         shared armed-host registry (host_preflight reads it)

Nothing here ever acts. ``shadow`` vs ``active`` mode is enforced by the CLI in
``landing_lander.py``; this module just records what mode a pass ran in.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------- #
# Defaults (overridable via env; the spec's RESOLVED DECISIONS pin these).
# --------------------------------------------------------------------------- #
DEFAULT_FAILURE_N = 3  # LANDING_LANDER_BREAKER_N  — consecutive terminal fails to trip FAILURE
DEFAULT_STALL_K = 3  # LANDING_LANDER_STALL_K    — consecutive no-progress passes to trip STALL
DEFAULT_FLEET_BASELINE = 1  # runner-fleet baseline size
FLEET_SCALE_CAP_MULT = 2  # hard cap = 2x baseline (RESOLVED DECISION #5)

STATE_DIRNAME = "landing-lander"
HEARTBEAT_BASENAME = "landing-lander-state.md"
STATE_BASENAME = "state.json"
AUDIT_BASENAME = "audit.jsonl"
HOST_REGISTRY_BASENAME = "host-registry.json"

BREAKER_FAILURE = "failure"
BREAKER_STALL = "stall"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def failure_n() -> int:
    return _env_int("LANDING_LANDER_BREAKER_N", DEFAULT_FAILURE_N)


def stall_k() -> int:
    return _env_int("LANDING_LANDER_STALL_K", DEFAULT_STALL_K)


def fleet_scale_enabled() -> bool:
    """Runner scaling ships OFF (RESOLVED DECISION #5)."""
    return os.environ.get("LANDING_LANDER_FLEET_SCALE_ENABLED", "off").strip().lower() in (
        "1",
        "on",
        "true",
        "yes",
    )


# --------------------------------------------------------------------------- #
# Path resolution.
# --------------------------------------------------------------------------- #
_SHARED_ROOT_CACHE: dict[str, str] = {}


def shared_state_root(repo_root: str) -> str:
    """Host-shared state root for this repo's lander state.

    Linked git worktrees (Codex Desktop worktrees, `wt` task worktrees) resolve to
    the MAIN checkout so every worktree reads/writes ONE lock, owner lease, and
    state dir. A worktree-local default made a live owner in one worktree
    invisible from every other worktree (`active_owner: null` split-brain).
    Plain directories and standalone clones resolve to themselves, which keeps
    test sandboxes isolated. Override with LANDING_LANDER_SHARED_ROOT.
    """
    env = os.environ.get("LANDING_LANDER_SHARED_ROOT")
    if env:
        return env
    cached = _SHARED_ROOT_CACHE.get(repo_root)
    if cached:
        return cached
    root = repo_root
    try:
        proc = subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            common = proc.stdout.strip()
            if common:
                if not os.path.isabs(common):
                    common = os.path.normpath(os.path.join(repo_root, common))
                parent = os.path.dirname(common)
                if os.path.basename(common) == ".git" and os.path.isdir(parent):
                    root = parent
    except (OSError, subprocess.SubprocessError):
        pass
    _SHARED_ROOT_CACHE[repo_root] = root
    return root


def state_dir(repo_root: str) -> str:
    env = os.environ.get("LANDING_LANDER_STATE_DIR")
    if env:
        return env
    return os.path.join(shared_state_root(repo_root), ".local-state", STATE_DIRNAME)


def state_path(repo_root: str) -> str:
    return os.path.join(state_dir(repo_root), STATE_BASENAME)


def audit_path(repo_root: str) -> str:
    return os.path.join(state_dir(repo_root), AUDIT_BASENAME)


def host_registry_path(repo_root: str) -> str:
    env = os.environ.get("LANDING_LANDER_HOST_REGISTRY")
    if env:
        return env
    return os.path.join(state_dir(repo_root), HOST_REGISTRY_BASENAME)


def heartbeat_path(repo_root: str) -> str:
    env = os.environ.get("LANDING_LANDER_HEARTBEAT")
    if env:
        return env
    return os.path.join(shared_state_root(repo_root), ".local-state", HEARTBEAT_BASENAME)


# --------------------------------------------------------------------------- #
# Atomic write (mirrors claude_orchestrator_lock._atomic_write).
# --------------------------------------------------------------------------- #
def _atomic_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# State model.
# --------------------------------------------------------------------------- #
def _empty_state() -> dict[str, Any]:
    return {
        "breaker": {
            "failure": {"consecutive": 0, "tripped": False, "context": None, "kind": None},
            "stall": {"stall_passes": 0, "tripped": False, "context": None, "kind": None},
        },
        "fleet": {"size": DEFAULT_FLEET_BASELINE, "baseline": DEFAULT_FLEET_BASELINE},
        "fixers": {},  # key "<pr>:<reason>" -> {pr, reason, spawn_ts, agent_id, deadline, respawned}
        "exclusions": {},  # key "<pr>" -> {count, last_reason, last_ts, attributable_failure}
        "last_pass_ts": None,
        "last_phase": None,
        "last_mode": None,
        "last_batch": None,
        "last_deploy_sha": None,
        "last_live_sha": None,
        "last_outcome": None,
        # In-flight integration PR tracking (the unifier/drain loop). Recorded the
        # moment `land` opens an integration PR and CLEARED only after it merges +
        # its sources are reconciled. This is the CRASH-SAFE resume anchor: on
        # restart the drain loop reads `current_integration_pr` (or re-finds an open
        # `batch-land/integration-*` PR it authored) and RESUMES watching it instead
        # of opening a duplicate batch. See landing_lander.cmd_drain.
        "current_integration_pr": None,  # int | None
        "current_integration_sha": None,  # 40-hex str | None (integration head)
        "current_batch_members": None,  # list[int] | None (source PR numbers)
        # Integration PRs whose sources we've reconciled (closed), so the drain's
        # crash-orphan reconcile sweep skips them (idempotent, no re-comment spam).
        "reconciled_integration_prs": [],  # list[int], most-recent-200 bounded
        # Source PRs on a BATCHING cooldown after their batch failed to merge:
        # {pr_number(str): cooldown_until_ts}. The drain excludes these from new
        # batches (so it does not re-batch a just-failed set), while the serial floor
        # still lands them individually. Persisted so the cooldown survives re-runs.
        "batch_cooldowns": {},
    }


def load_state(repo_root: str) -> dict[str, Any]:
    path = state_path(repo_root)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    # Merge over the empty template so missing keys (older state files) are healed.
    base = _empty_state()
    base.update(data)
    # Ensure nested breaker keys exist.
    br = base.get("breaker") or {}
    empty_br = _empty_state()["breaker"]
    for dim in (BREAKER_FAILURE, BREAKER_STALL):
        if dim not in br or not isinstance(br[dim], dict):
            br[dim] = empty_br[dim]
    base["breaker"] = br
    return base


def save_state(repo_root: str, state: dict[str, Any]) -> None:
    _atomic_write(state_path(repo_root), json.dumps(state, separators=(",", ":"), indent=2))


# --------------------------------------------------------------------------- #
# Breaker logic (two dimensions, §6). Pure-ish: takes state, mutates, returns.
# --------------------------------------------------------------------------- #
def record_failure(state: dict[str, Any], *, kind: str, context: str | None) -> dict[str, Any]:
    """A TERMINAL batch failure (apply_failed rc!=0 OR smoke-fail). Increments the
    FAILURE breaker; trips at ``failure_n()``."""
    f = state["breaker"][BREAKER_FAILURE]
    f["consecutive"] = int(f.get("consecutive", 0)) + 1
    f["kind"] = kind
    f["context"] = context
    if f["consecutive"] >= failure_n():
        f["tripped"] = True
    return state


def reset_failure(state: dict[str, Any]) -> dict[str, Any]:
    """landed / red_no_op / idle reset the FAILURE dimension.

    CRITICAL (§4 ACCOUNTING / adversarial #31): this NEVER resets STALL. A
    poison-PR loop that produces healthy ``red_no_op`` passes forever still trips
    STALL."""
    f = state["breaker"][BREAKER_FAILURE]
    f["consecutive"] = 0
    f["tripped"] = False
    f["kind"] = None
    f["context"] = None
    return state


def record_pass_progress(
    state: dict[str, Any], *, ready_count: int, landed_count: int, context: str | None = None
) -> dict[str, Any]:
    """STALL dimension: trips when work exists (ready_count>0) but nothing lands
    (landed_count==0) for K consecutive passes — INDEPENDENT of rc."""
    s = state["breaker"][BREAKER_STALL]
    if ready_count > 0 and landed_count == 0:
        s["stall_passes"] = int(s.get("stall_passes", 0)) + 1
        s["kind"] = "no_progress"
        s["context"] = context
        if s["stall_passes"] >= stall_k():
            s["tripped"] = True
    else:
        # Real progress (or no work) clears the STALL counter.
        s["stall_passes"] = 0
        s["tripped"] = False
        s["kind"] = None
        s["context"] = None
    return state


def feed_stall(state: dict[str, Any], *, kind: str, context: str | None) -> dict[str, Any]:
    """Other STALL inputs (deploy-live-lag, persistent PAT 401, chronic exclusion,
    master-base-broken). Counts toward the same STALL dimension."""
    s = state["breaker"][BREAKER_STALL]
    s["stall_passes"] = int(s.get("stall_passes", 0)) + 1
    s["kind"] = kind
    s["context"] = context
    if s["stall_passes"] >= stall_k():
        s["tripped"] = True
    return state


def trip_breaker(
    state: dict[str, Any], *, dim: str, kind: str, context: str | None
) -> dict[str, Any]:
    b = state["breaker"][dim]
    b["tripped"] = True
    b["kind"] = kind
    b["context"] = context
    return state


def reset_breaker(state: dict[str, Any], *, dim: str | None = None) -> dict[str, Any]:
    dims = (dim,) if dim else (BREAKER_FAILURE, BREAKER_STALL)
    empty = _empty_state()["breaker"]
    for d in dims:
        state["breaker"][d] = dict(empty[d])
    return state


def breaker_tripped(state: dict[str, Any], *, dim: str | None = None) -> bool:
    if dim:
        return bool(state["breaker"][dim].get("tripped"))
    return any(state["breaker"][d].get("tripped") for d in (BREAKER_FAILURE, BREAKER_STALL))


# --------------------------------------------------------------------------- #
# Fleet-scale ledger (§6). DOWN is always allowed; UP refuses past cap / tripped.
# --------------------------------------------------------------------------- #
def fleet_cap(state: dict[str, Any]) -> int:
    baseline = int(state["fleet"].get("baseline", DEFAULT_FLEET_BASELINE))
    return baseline * FLEET_SCALE_CAP_MULT


def can_scale_up(state: dict[str, Any]) -> tuple[bool, str | None]:
    if not fleet_scale_enabled():
        return False, "fleet scaling disabled (LANDING_LANDER_FLEET_SCALE_ENABLED off)"
    if breaker_tripped(state):
        return False, "breaker tripped: scale-up refused"
    if int(state["fleet"].get("size", 0)) >= fleet_cap(state):
        return False, f"at hard cap {fleet_cap(state)} (2x baseline)"
    return True, None


def set_fleet_size(state: dict[str, Any], size: int) -> dict[str, Any]:
    state["fleet"]["size"] = int(size)
    return state


def reconcile_fleet_to_baseline(state: dict[str, Any]) -> dict[str, Any]:
    """Relaunch AND breaker-trip both reconcile fleet -> baseline (scale-down is
    always permitted, even tripped — adversarial #11)."""
    state["fleet"]["size"] = int(state["fleet"].get("baseline", DEFAULT_FLEET_BASELINE))
    return state


# --------------------------------------------------------------------------- #
# Fixer ledger (delegation tree, §4). Idempotently keyed by {pr, reason}.
# --------------------------------------------------------------------------- #
def _fixer_key(pr: int, reason: str) -> str:
    return f"{pr}:{reason}"


def fixer_active(state: dict[str, Any], *, pr: int, reason: str) -> bool:
    return _fixer_key(pr, reason) in state.get("fixers", {})


def record_fixer(
    state: dict[str, Any], *, pr: int, reason: str, agent_id: str, deadline: float
) -> dict[str, Any]:
    state.setdefault("fixers", {})[_fixer_key(pr, reason)] = {
        "pr": pr,
        "reason": reason,
        "spawn_ts": time.time(),
        "agent_id": agent_id,
        "deadline": deadline,
        "respawned": False,
    }
    return state


def mark_fixer_respawned(state: dict[str, Any], *, pr: int, reason: str) -> dict[str, Any]:
    key = _fixer_key(pr, reason)
    if key in state.get("fixers", {}):
        state["fixers"][key]["respawned"] = True
    return state


def clear_fixer(state: dict[str, Any], *, pr: int, reason: str) -> dict[str, Any]:
    state.get("fixers", {}).pop(_fixer_key(pr, reason), None)
    return state


# --------------------------------------------------------------------------- #
# Exclusion ledger (fairness / reward-hacking guard, adversarial #19/#51).
# --------------------------------------------------------------------------- #
def record_exclusion(
    state: dict[str, Any], *, pr: int, reason: str, attributable_failure: bool
) -> dict[str, Any]:
    key = str(pr)
    rec = state.setdefault("exclusions", {}).get(key, {"count": 0})
    rec["count"] = int(rec.get("count", 0)) + 1
    rec["last_reason"] = reason
    rec["last_ts"] = time.time()
    rec["attributable_failure"] = bool(attributable_failure)
    state["exclusions"][key] = rec
    return state


def clear_exclusion(state: dict[str, Any], *, pr: int) -> dict[str, Any]:
    state.get("exclusions", {}).pop(str(pr), None)
    return state


def chronic_exclusions(state: dict[str, Any], *, threshold: int) -> list[int]:
    """PRs excluded > threshold times WITHOUT an attributable real failure
    (reward-hacking detector). These escalate to a STALL input + ping the operator."""
    out: list[int] = []
    for key, rec in state.get("exclusions", {}).items():
        if int(rec.get("count", 0)) > threshold and not rec.get("attributable_failure"):
            try:
                out.append(int(key))
            except ValueError:
                continue
    return sorted(out)


# --------------------------------------------------------------------------- #
# In-flight integration-PR tracking (the unifier / drain loop, crash-safe resume).
# --------------------------------------------------------------------------- #
def set_current_integration(
    state: dict[str, Any],
    *,
    pr: int | None,
    sha: str | None,
    members: list[int] | None,
) -> dict[str, Any]:
    """Record the integration PR `land` just opened so a crashed/restarted drain
    loop RESUMES watching it (never opens a duplicate). Single source of truth for
    "is there a batch in flight right now"."""
    state["current_integration_pr"] = pr
    state["current_integration_sha"] = sha
    state["current_batch_members"] = list(members) if members else None
    return state


def clear_current_integration(state: dict[str, Any]) -> dict[str, Any]:
    """Clear the in-flight marker once the integration PR has MERGED and its
    sources are reconciled. Only after this is the loop free to open the next
    batch."""
    state["current_integration_pr"] = None
    state["current_integration_sha"] = None
    state["current_batch_members"] = None
    return state


def current_integration_pr(state: dict[str, Any]) -> int | None:
    pr = state.get("current_integration_pr")
    return int(pr) if isinstance(pr, int) else None


def mark_integration_reconciled(state: dict[str, Any], pr: int) -> dict[str, Any]:
    """Record an integration PR whose sources have been reconciled (closed), so the
    drain's crash-orphan reconcile sweep skips it (avoids re-commenting/closing
    already-closed sources). Bounded to the most recent 200."""
    lst = state.setdefault("reconciled_integration_prs", [])
    if int(pr) not in lst:
        lst.append(int(pr))
        del lst[:-200]
    return state


def integration_already_reconciled(state: dict[str, Any], pr: int) -> bool:
    return int(pr) in (state.get("reconciled_integration_prs") or [])


def mark_batch_cooldown(
    state: dict[str, Any], prs: list[int], *, seconds: float, now: float
) -> dict[str, Any]:
    """Put PRs on a BATCHING cooldown (their batch failed to merge), so the drain
    does not immediately re-batch the same failing set; the serial floor still lands
    them individually. ``now`` is passed for testability."""
    cd = state.setdefault("batch_cooldowns", {})
    until = now + seconds
    for p in prs or []:
        cd[str(int(p))] = until
    return state


def cooled_down_prs(state: dict[str, Any], now: float) -> set[int]:
    """PRs still within their batching cooldown (expired entries are ignored)."""
    cd = state.get("batch_cooldowns") or {}
    return {int(k) for k, v in cd.items() if isinstance(v, (int, float)) and v > now}


def prune_batch_cooldowns(state: dict[str, Any], now: float) -> dict[str, Any]:
    """Drop expired cooldown entries so the map does not grow unbounded."""
    cd = state.get("batch_cooldowns") or {}
    state["batch_cooldowns"] = {
        k: v for k, v in cd.items() if isinstance(v, (int, float)) and v > now
    }
    return state


# --------------------------------------------------------------------------- #
# Heartbeat markdown (spec §8 format). Single-writer under lock.
# --------------------------------------------------------------------------- #
@dataclass
class Heartbeat:
    host: str
    pid: int
    pass_ts: float
    phase: str
    last_batch: Any = None
    last_deploy_sha: str | None = None
    last_live_sha: str | None = None
    breaker: dict[str, Any] = field(default_factory=dict)
    fleet_scale: dict[str, Any] = field(default_factory=dict)
    pat_readable: bool = False
    gh_oauth_readable: bool = False
    sla: dict[str, Any] = field(default_factory=dict)
    mode: str = "shadow"

    def render(self) -> str:
        def _j(v: Any) -> str:
            return json.dumps(v, separators=(",", ":")) if v is not None else "null"

        return (
            "# landing-lander heartbeat\n"
            f"host: {self.host}\n"
            f"pid: {self.pid}\n"
            f"mode: {self.mode}\n"
            f"pass_ts: {int(self.pass_ts)}\n"
            f"phase: {self.phase}\n"
            f"last_batch: {_j(self.last_batch)}\n"
            f"last_deploy_sha: {self.last_deploy_sha or 'null'}\n"
            f"last_live_sha: {self.last_live_sha or 'null'}\n"
            f"breaker: {_j(self.breaker)}\n"
            f"fleet_scale: {_j(self.fleet_scale)}\n"
            f"pat_readable: {str(self.pat_readable).lower()}\n"
            f"gh_oauth_readable: {str(self.gh_oauth_readable).lower()}\n"
            f"sla: {_j(self.sla)}\n"
        )


def write_heartbeat(repo_root: str, hb: Heartbeat) -> None:
    _atomic_write(heartbeat_path(repo_root), hb.render())


def breaker_summary(state: dict[str, Any]) -> dict[str, Any]:
    f = state["breaker"][BREAKER_FAILURE]
    s = state["breaker"][BREAKER_STALL]
    tripped = bool(f.get("tripped") or s.get("tripped"))
    kind = None
    context = None
    if f.get("tripped"):
        kind, context = f.get("kind"), f.get("context")
    elif s.get("tripped"):
        kind, context = s.get("kind"), s.get("context")
    return {
        "failure": f"{f.get('consecutive', 0)}/{failure_n()}",
        "stall": f"{s.get('stall_passes', 0)}/{stall_k()}",
        "state": "tripped" if tripped else "ok",
        "kind": kind,
        "context": context,
    }


# --------------------------------------------------------------------------- #
# Audit log (append-only; before+after each mutation).
# --------------------------------------------------------------------------- #
def append_audit(repo_root: str, record: dict[str, Any]) -> None:
    path = audit_path(repo_root)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    record = dict(record)
    record.setdefault("ts", time.time())
    record.setdefault("host", socket.gethostname())
    record.setdefault("pid", os.getpid())
    line = json.dumps(record, separators=(",", ":"))
    # Append is atomic enough for a single-writer-under-lock log.
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def read_audit(repo_root: str) -> list[dict[str, Any]]:
    path = audit_path(repo_root)
    out: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        return []
    return out


# --------------------------------------------------------------------------- #
# Host registry (shared armed-host marker; host_preflight reads it).
# --------------------------------------------------------------------------- #
def read_host_registry(repo_root: str) -> dict[str, Any]:
    try:
        with open(host_registry_path(repo_root), encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {"armed": {}}
    if not isinstance(data, dict):
        return {"armed": {}}
    data.setdefault("armed", {})
    return data


def arm_host(repo_root: str, *, host: str) -> dict[str, Any]:
    reg = read_host_registry(repo_root)
    reg.setdefault("armed", {})[host] = {"armed_ts": time.time(), "pid": os.getpid()}
    _atomic_write(host_registry_path(repo_root), json.dumps(reg, separators=(",", ":"), indent=2))
    return reg


def disarm_host(repo_root: str, *, host: str) -> dict[str, Any]:
    reg = read_host_registry(repo_root)
    reg.get("armed", {}).pop(host, None)
    _atomic_write(host_registry_path(repo_root), json.dumps(reg, separators=(",", ":"), indent=2))
    return reg


def other_armed_hosts(repo_root: str, *, this_host: str) -> list[str]:
    reg = read_host_registry(repo_root)
    return sorted(h for h in reg.get("armed", {}) if h != this_host)
