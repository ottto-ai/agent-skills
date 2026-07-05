# batch-land

The batching engine the [landing-lander](../landing-lander/) depends on. It
collapses a deep backlog of ready PRs into **one** validated integration PR that
drains through a single queue slot.

`SKILL.md` is the full contract. This file is the human map.

## What it does

Given N ready PRs, it builds one integration branch and validates the combined
tree. If the tree fails, it does not give up on the batch - it bisects to green:
rebuild from empty, add PRs one at a time, keep each only while the tree stays
green, and drop the ones that break it (routed to repair with evidence). Right
before opening the integration PR, it re-reads the target branch tip and rebuilds
on the fresh tip if it moved, so it never dispatches a stale tree. It can also
validate an owner-built candidate ref/sha that already carries conflict fixes.

Dry-run first. It never bypasses or races your queue.

## Scripts

| File | Responsibility |
| --- | --- |
| `batch_land.py` | Selection, integration-branch construction, combined-tree validation, bisect-to-green, and the pre-dispatch freshness check. |
| `landing_batch_drainer.py` | Shadow / scheduled drain surface. |
| `batch_drainer_watchdog.py` | Liveness watchdog for the drainer. |
| `scripts/tests/` | Standalone tests for batch-land. |

## Bring your own

Batching sits on top of your server-side merge queue and reuses your repo's
`.github/scripts/` policy modules for changed-path rules and lane selection. See
the [root README](../../README.md#what-you-must-bring-yourself).
