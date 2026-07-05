# agent-skills

Agent skills from the Ottto team. First up: the **landing lander** - an
agent-run PR merge queue.

These are the real skills we run in production, sanitized for public release.
Nothing here is a toy example. The prompts, thresholds, safety rails, and
failure-mode notes are the ones we actually use.

## The landing lander, in one paragraph

The landing lander is an always-on agent that owns a repository's PR-to-production
path. Instead of merging ready PRs one at a time through a serial CI queue, it
batches many ready PRs into a single integration PR, runs the full validation
suite once for the whole batch, and lands that one PR. When a PR in the batch
conflicts or fails, it routes that one PR to a repair agent and keeps the clean
rest moving - one bad PR never blocks the queue. It supervises its own operator
sessions: a host-global lease makes sure exactly one lander is active, a launchd
loop revives a dead owner within a few minutes, and a Codex fallback takes over
if the primary agent's model is unavailable. After a batch merges, the lander
tracks deploy and smoke evidence back to the source PRs, then closes them.

The point of batching: every integration PR costs a full CI + queue + deploy
round. Landing PRs one by one is the biggest source of queue latency and CI cost.
The lander's job is to make most ready PRs ride the next integration.

Read the write-up: <https://ottto.net/blog/landing-lander/>

## What's in here

```
skills/
  landing-lander/          the always-on PR-queue owner
    SKILL.md               the full contract an owner agent reads and follows
    scripts/
      landing_lander.py            the owner CLI: gather, cycle, deploy closeout
      landing_owner_guard.py       the host-global owner lease (claim/heartbeat/release)
      run_landing_owner.sh         claim-before-spawn runner (Claude primary, Codex fallback)
      ensure_landing_owner.sh      the launchd revive loop (one owner on duty)
      install_landing_owner_launchd.sh   install/uninstall the ensure LaunchAgent
      owner_prompt.md              the headless owner agent's system prompt
      fixer_prompt.md              the PR-repair agent's system prompt
      spawn_pr_fixer.sh            spawn a headless repair agent for one deferred PR
      show_owner_session.py        read a headless owner session like a conversation
      host_preflight.py            split-brain guard (one armed host at a time)
      lander_state.py              shared state helpers
      lander_watchdog.sh / _post.py   detect-and-alert watchdog
      com.example.landing-lander-watchdog.plist   launchd template for the watchdog
      automation.toml.template     Codex relay-runner template (fallback surface)
      tests/                       standalone tests for the lander and the lease
  batch-land/              the batching engine the lander depends on
    SKILL.md               how N PRs collapse into one validated integration PR
    scripts/
      batch_land.py                selection, integration, combined-tree validation
      landing_batch_drainer.py     shadow/scheduled drain surface
      batch_drainer_watchdog.py    liveness watchdog for the drainer
      tests/                       standalone tests for batch-land
```

Start with the two `SKILL.md` files. They are written for an agent to read and
follow, and they describe the whole contract: batching policy, scope classes,
conflict-repair rules, lease discipline, and deploy closeout.

## What you must bring yourself

These skills sit **on top of** a server-side merge queue. They do not include one.
To run them against your own repository, you need to supply the pieces below.
Treat this list as the honest cost of adoption.

- **A server-side CI merge queue.** The lander opens an integration PR and lets
  your queue validate and merge it. Our queue validates changed paths against a
  trusted-path policy server-side; batching cannot bypass that. You need your own
  equivalent - a GitHub Actions workflow (or similar) that merges one candidate at
  a time and enforces your own trusted-path rules.

- **The `.github/scripts/` policy modules.** `batch_land.py` imports
  `landing_policy`, `landing_queue`, and `landing_state` by bare module name from
  your repo's `.github/scripts/` directory, and `landing_lander.py` shells out to
  `.github/scripts/pr_landing.py` and `.github/scripts/landing_agent_labels.py`.
  These are **repo-specific** and are not published here. The skills expect your
  repo to provide its own equivalents: a changed-path policy, the queue's
  validator-lane selection, a PR/check data shape, a "route this PR to the owner"
  helper, and a label-ensuring helper. The skill files name exactly which
  functions and constants are reused, so you can map them to your own.

- **The label vocabulary.** The lander drives a set of PR labels
  (`ready-for-agent`, `landing-integration`, `landing-batch-active`,
  `repair-requested`, `operator-hold`, `deployed`, ...). Create them in your repo
  and wire your queue to respect them.

- **Your own validation commands.** The combined-tree validation runs *your*
  test/lint/build lanes. In our repo those are backend, frontend, docs/KB, and
  CI-policy lanes. You point the queue's lane selection at your commands.

- **A release/deploy helper (optional).** The lander shells out to a
  `release-deploy` skill for deploy read-verdicts and release-train dispatch. If
  you want the deploy-closeout half of the loop, provide your own; otherwise run
  the lander with deploy disabled.

- **macOS + launchd, or your own scheduler.** The always-on runner and revive
  loop are built for macOS launchd. The agent CLIs (`claude`, `codex`) and the
  lease logic are portable; the LaunchAgent plumbing is not. Swap in cron,
  systemd, or your own supervisor if you are not on macOS.

- **Agent CLIs on PATH.** The primary owner is a headless `claude -p` session; the
  fallback is `codex exec`. You provide the CLIs and their auth.

Everything above is intentionally left as an integration point. What the skills
give you is the reasoning contract, the batching algorithm, the lease and
recovery discipline, the repair-routing loop, and the prompts - the parts that are
hard to get right and easy to get subtly wrong.

## Sanitization note

This is a sanitized copy of internal skills. Keychain service names, absolute
paths, a private repo slug, host names, and internal identifiers were replaced
with placeholders (look for `YOUR_*_KEYCHAIN_SERVICE`, `<your-org>/<your-repo>`,
`<REPO_ROOT>`, `<USER>`). No credentials, tokens, or secrets are present. The
architecture, prompts, thresholds, and logic are unchanged from what we run.

Some references remain deliberately concrete because they are integration points
you are meant to replace: `.github/scripts/landing_queue.py`, workflow file names,
and the label vocabulary describe *the shape of* the server-side queue this skill
expects. Provide your own equivalents.

## Tests

The test files run standalone (`python3 skills/.../tests/test_*.py`) for the parts
that do not need your server-side policy modules. Tests that assert repo-specific
policy (trusted-path allowlists, queue lane selection) need your `.github/scripts/`
equivalents on the path first.

## License

Apache License 2.0. Copyright 2026 Ottto. See [LICENSE](LICENSE).
