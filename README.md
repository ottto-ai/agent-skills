<p align="center">
  <img src="./.github/banner.jpg" alt="Ottto Agent Skills" width="100%" />
</p>

<h1 align="center">Ottto Agent Skills</h1>

<p align="center">
  Production agent skills from the <a href="https://ottto.net">Ottto</a> team.<br/>
  The real workflows we run - sanitized, not toy examples.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License: Apache 2.0" /></a>
  <img src="https://img.shields.io/badge/skills-2-brightgreen.svg" alt="Skills: 2" />
  <img src="https://img.shields.io/badge/agents-Claude%20Code%20%7C%20Codex-ff6b2c.svg" alt="Agents: Claude Code, Codex" />
  <a href="https://ottto.net/blog/landing-lander/"><img src="https://img.shields.io/badge/writeup-ottto.net-1b140c.svg" alt="Write-up" /></a>
  <a href="https://github.com/ottto-ai/agent-skills/stargazers"><img src="https://img.shields.io/github/stars/ottto-ai/agent-skills?style=social" alt="GitHub stars" /></a>
</p>

---

These are the actual skills we run in production, sanitized for public release.
The prompts, thresholds, safety rails, and failure-mode notes are the ones we
use every day - not simplified examples. Each skill packages a hard-won workflow
into instructions an agent reads and follows.

## Skills

| Skill | What it does | Docs |
| --- | --- | --- |
| **landing-lander** | An always-on agent that owns a repository's PR-to-production path: batches ready PRs into one integration, validates once, lands, routes failures to repair, and tracks deploy + smoke evidence back to each PR. | [SKILL.md](skills/landing-lander/SKILL.md) |
| **batch-land** | The batching engine underneath it. Collapses N ready PRs into one validated integration PR, drops conflicting PRs by bisecting to green, and never races the queue. | [SKILL.md](skills/batch-land/SKILL.md) |

## The landing lander

When 30+ coding agents open pull requests at once, writing code stops being the
bottleneck - merging does. The landing lander makes landing itself an agent.

Instead of merging ready PRs one at a time through a serial CI queue, it batches
many into a single integration PR, runs the full validation suite **once** for
the whole batch, and lands that. When a PR conflicts or fails, it routes that one
PR to a repair agent and keeps the clean rest moving - one bad PR never blocks the
queue. It supervises its own operator sessions: a host-global lease keeps exactly
one lander active, an always-on loop revives a dead owner within minutes, and a
Codex fallback takes over if the primary model is unavailable.

Every integration PR costs one full CI + deploy round, so batching is the single
biggest lever on queue latency and CI spend. In one afternoon it landed 25 PRs in
batches of 10, 7, 3, and 5 - each batch paying the pipeline once.

**Read the full write-up: [ottto.net/blog/landing-lander](https://ottto.net/blog/landing-lander/)**

## Quick start

Skills are folders. Drop them where your agent looks for skills.

```bash
git clone https://github.com/ottto-ai/agent-skills
cd agent-skills

# Install into Claude Code (~/.claude/skills) and/or Codex ($CODEX_HOME/skills)
./install.sh --claude          # Claude Code
./install.sh --codex           # Codex
./install.sh --claude --codex  # both
./install.sh --help            # options, including --dest <dir>
```

Or install by hand - copy the folders you want:

```bash
cp -r skills/landing-lander skills/batch-land ~/.claude/skills/
```

Then, in your agent, the skills load by name (`landing-lander`, `batch-land`).
Start by reading the two `SKILL.md` files: they are the full contract - batching
policy, scope classes, conflict-repair rules, lease discipline, and deploy
closeout.

## What you must bring yourself

These skills sit **on top of** a server-side merge queue. They do not ship one.
Treat this list as the honest cost of adoption - each item is an integration
point you are meant to supply.

- **A server-side CI merge queue.** The lander opens an integration PR and lets
  your queue validate and merge it. You need your own workflow (GitHub Actions or
  similar) that merges one candidate at a time and enforces your trusted-path
  rules server-side. Batching never bypasses that.
- **Your repo's policy modules.** `batch_land.py` and `landing_lander.py` call
  into a `.github/scripts/` layer (changed-path policy, queue lane selection, a
  PR/check data shape, a route-to-owner helper, a label helper). These are
  repo-specific and not published here; the skill files name exactly which
  functions and constants they reuse so you can map them to your own.
- **The label vocabulary.** The lander drives PR labels (`ready-for-agent`,
  `landing-integration`, `landing-batch-active`, `repair-requested`,
  `operator-hold`, `deployed`, ...). Create them and wire your queue to respect
  them.
- **Your validation commands.** Combined-tree validation runs *your* test, lint,
  and build lanes. Point the queue's lane selection at your commands.
- **A release/deploy helper (optional).** For the deploy-closeout half of the
  loop, provide a deploy read-verdict + release dispatch helper. Otherwise run
  with deploy disabled.
- **A scheduler.** The always-on runner and revive loop ship for macOS launchd.
  The lease logic and agent CLIs are portable; swap in cron, systemd, or your own
  supervisor elsewhere.
- **Agent CLIs on PATH.** The primary owner is a headless `claude -p` session; the
  fallback is `codex exec`. You provide the CLIs and their auth.

What the skills give you is the part that is hard to get right and easy to get
subtly wrong: the reasoning contract, the batching algorithm, the lease and
recovery discipline, the repair-routing loop, and the prompts.

## Repository layout

```
agent-skills/
├── install.sh                 # copy skills into your agent's skills dir
├── skills/
│   ├── landing-lander/        # the always-on PR-queue owner
│   │   ├── SKILL.md           #   the contract an owner agent reads
│   │   ├── README.md          #   human overview + file map
│   │   └── scripts/           #   lander CLI, owner lease, runner, prompts, tests
│   └── batch-land/            # the batching engine the lander depends on
│       ├── SKILL.md           #   how N PRs collapse into one integration PR
│       ├── README.md          #   human overview + file map
│       └── scripts/           #   selection, integration, validation, tests
├── CONTRIBUTING.md
└── LICENSE
```

Each skill's `README.md` maps every script to its responsibility.

## Testing

Test files run standalone for the parts that do not need your server-side policy
modules:

```bash
python3 skills/landing-lander/scripts/tests/test_landing_owner_guard.py
python3 skills/batch-land/scripts/tests/test_batch_land.py
```

Tests that assert repo-specific policy (trusted-path allowlists, queue lane
selection) need your `.github/scripts/` equivalents on the path first.

## Sanitization note

This is a sanitized copy of internal skills. Keychain service names, absolute
paths, a private repo slug, host names, and internal identifiers were replaced
with placeholders (`YOUR_*_KEYCHAIN_SERVICE`, `<your-org>/<your-repo>`,
`<REPO_ROOT>`, `<USER>`). No credentials, tokens, or secrets are present. The
architecture, prompts, thresholds, and logic are unchanged from what we run.

Some references stay deliberately concrete because they are integration points
you replace - `.github/scripts/landing_queue.py`, workflow file names, and the
label vocabulary describe *the shape of* the server-side queue this skill expects.

## Contributing

Issues and PRs are welcome - especially adapters that map the `.github/scripts/`
integration points to other CI systems. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache License 2.0](LICENSE). Copyright 2026 Ottto.
