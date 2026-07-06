# landing-lander

An always-on agent that owns a repository's PR-to-production path. When 30+
coding agents open pull requests at once, writing code stops being the
bottleneck - merging does. This skill makes landing itself an agent.

Instead of merging ready PRs one at a time through a serial CI queue, it batches
many into a single integration PR, runs the full validation suite **once** for
the whole batch, and lands that. When a PR conflicts or fails, it routes that one
PR to a repair agent and keeps the clean rest moving - one bad PR never blocks the
queue. It supervises its own operator sessions: a host-global lease keeps exactly
one owner active, an always-on loop revives a dead owner within minutes, and a
Codex fallback takes over if the primary model is unavailable. After a batch
merges, it tracks deploy and smoke evidence back to each source PR, then closes
them.

Every integration PR costs one full CI + deploy round, so batching is the single
biggest lever on queue latency and CI spend. In one afternoon it landed 32 PRs in
batches of 10, 10, 7, and 5 - each batch paying the pipeline once.

**Full write-up (architecture + the failure-mode story):
[ottto.net/blog/landing-lander](https://ottto.net/blog/landing-lander/)**

## Install

From the repository root:

```bash
../../install.sh --only landing-lander --claude   # or --codex, or --dest <dir>
```

Or copy the folder by hand into your agent's skills directory:

```bash
cp -r . ~/.claude/skills/landing-lander
```

`SKILL.md` is the full contract the owner agent reads and follows - batching
policy, scope classes, conflict-repair rules, lease discipline, and deploy
closeout. Start there.

## How it runs

A scheduler wakes a small probe every few minutes. The probe uses only the GitHub
CLI to count ready PRs and open integrations - no agent, no tokens, when there is
nothing to do. When there is work, it claims the host-global lease and spawns a
headless owner session (a frontier model for a real batch, a smaller model for one
or two PRs, with a Codex fallback). Exactly one owner is ever active. A dead owner
is detected and revived within minutes; a new owner inherits the previous one's
state.

## Scripts

| File | Responsibility |
| --- | --- |
| `landing_lander.py` | The owner CLI the agent drives: gather ready PRs, run a cycle, close sources, deploy closeout. Refuses to mutate unless the caller holds the lease. Ships in shadow mode until turned on. |
| `landing_owner_guard.py` | The host-global owner lease: claim, heartbeat, release, takeover, and the multi-signal liveness verdict that decides whether the current owner is alive or stale. |
| `run_landing_owner.sh` | Claim-before-spawn runner. Sets up a clean workspace, renders the prompt, sizes the model to the backlog, spawns the headless owner, falls back to a second engine, and runs the log-growth keepalive. |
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

## What you must bring yourself

This skill sits **on top of** a server-side merge queue. It does not ship one.
Treat this list as the honest cost of adoption - each item is an integration point
you are meant to supply.

- **A server-side CI merge queue.** The owner opens an integration PR and lets your
  queue validate and merge it. You need your own workflow (GitHub Actions or
  similar) that merges one candidate at a time and enforces your trusted-path rules
  server-side. Batching never bypasses that.
- **Your repo's policy modules.** `landing_lander.py` (and the `batch-land` builder
  it uses) call into a `.github/scripts/` layer: changed-path policy, queue lane
  selection, a PR/check data shape, a route-to-owner helper, a label helper. These
  are repo-specific and not published here; the skill files name exactly which
  functions and constants they reuse so you can map them to your own.
- **The label vocabulary.** The owner drives PR labels (`ready-for-agent`,
  `landing-integration`, `landing-batch-active`, `repair-requested`,
  `operator-hold`, `deployed`, ...). Create them and wire your queue to respect
  them.
- **Your validation commands.** Combined-tree validation runs *your* test, lint,
  and build lanes. Point the queue's lane selection at your commands.
- **A release/deploy helper (optional).** For the deploy-closeout half of the loop,
  provide a deploy read-verdict + release dispatch helper. Otherwise run with
  deploy disabled.
- **A scheduler.** The always-on runner and revive loop ship for macOS launchd. The
  lease logic and agent CLIs are portable; swap in cron, systemd, or your own
  supervisor elsewhere.
- **Agent CLIs on PATH.** The primary owner is a headless `claude -p` session; the
  fallback is `codex exec`. You provide the CLIs and their auth.

What the skill gives you is the part that is hard to get right and easy to get
subtly wrong: the reasoning contract, the batching algorithm, the lease and
recovery discipline, the repair-routing loop, and the prompts.

## Depends on

[`batch-land`](../batch-land/) - the batching engine this skill drives to collapse
N PRs into one validated integration PR.
