# landing-lander

An always-on agent that owns a repository's PR-to-production path. It batches
ready PRs into one integration, validates once, lands it, routes failures to
repair, and tracks deploy + smoke evidence back to each source PR - then closes
them.

`SKILL.md` is the full contract the owner agent reads and follows. This file is
the human map: what each script is responsible for.

## How it runs

A scheduler wakes a small probe every few minutes. The probe uses only the GitHub
CLI to count ready PRs and open integrations - no agent, no tokens, when there is
nothing to do. When there is work, it claims the host-global lease and spawns a
headless owner session (Claude primary, Codex fallback). Exactly one owner is ever
active. A dead owner is detected and revived within minutes; a new owner inherits
the previous one's state.

Read the write-up for the architecture and the failure-mode story:
<https://ottto.net/blog/landing-lander/>

## Scripts

| File | Responsibility |
| --- | --- |
| `landing_lander.py` | The owner CLI the agent drives: gather ready PRs, run a cycle, close sources, deploy closeout. Refuses to mutate unless the caller holds the lease. Ships in shadow mode until turned on. |
| `landing_owner_guard.py` | The host-global owner lease: claim, heartbeat, release, takeover, and the multi-signal liveness verdict that decides whether the current owner is alive or stale. |
| `run_landing_owner.sh` | Claim-before-spawn runner. Sets up a clean workspace, renders the prompt, spawns the headless owner, falls back to a second engine, and runs the log-growth keepalive. |
| `ensure_landing_owner.sh` | The revive loop: one owner on duty. Checks for work with GitHub CLI only and spawns an owner when there is something to do. |
| `install_landing_owner_launchd.sh` | Install / uninstall the ensure loop as a macOS LaunchAgent. |
| `owner_prompt.md` | The headless owner agent's system prompt. |
| `fixer_prompt.md` | The PR-repair agent's system prompt. |
| `spawn_pr_fixer.sh` | Spawn a one-shot headless repair agent for a single deferred PR. |
| `show_owner_session.py` | Read a headless owner session back like a conversation, for review. |
| `host_preflight.py` | Split-brain guard: keep one armed host at a time. |
| `lander_state.py` | Shared state helpers. |
| `lander_watchdog.sh`, `lander_watchdog_post.py` | Detect-and-alert watchdog. |
| `com.example.landing-lander-watchdog.plist` | launchd template for the watchdog. |
| `automation.toml.template` | Codex relay-runner template (fallback surface). |
| `scripts/tests/` | Standalone tests for the lander and the lease. |

## Bring your own

This skill expects a server-side merge queue and a repo-specific `.github/scripts/`
policy layer. See the [root README](../../README.md#what-you-must-bring-yourself)
for the full list of integration points.
