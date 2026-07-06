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
| **landing-lander** | An always-on agent that owns a repository's PR-to-production path: batches ready PRs into one integration, validates once, lands, routes failures to repair, and tracks deploy + smoke evidence back to each PR. | [README](skills/landing-lander/README.md) &middot; [SKILL.md](skills/landing-lander/SKILL.md) |
| **batch-land** | The batching engine underneath it. Collapses N ready PRs into one validated integration PR, drops conflicting PRs by bisecting to green, and never races the queue. | [README](skills/batch-land/README.md) &middot; [SKILL.md](skills/batch-land/SKILL.md) |

Each skill's own `README.md` has its overview, install notes, script map, and the
integration points you bring yourself. The write-up behind the landing lander is
at **[ottto.net/blog/landing-lander](https://ottto.net/blog/landing-lander/)**.

## Quick start

Skills are folders. Drop them where your agent looks for skills.

```bash
git clone https://github.com/ottto-ai/agent-skills
cd agent-skills

# Install into Claude Code (~/.claude/skills) and/or Codex ($CODEX_HOME/skills)
./install.sh --claude          # Claude Code
./install.sh --codex           # Codex
./install.sh --claude --codex  # both
./install.sh --only landing-lander --claude
./install.sh --help            # options, including --dest <dir>
```

Or install by hand - copy the folders you want:

```bash
cp -r skills/landing-lander skills/batch-land ~/.claude/skills/
```

In your agent, the skills then load by name (`landing-lander`, `batch-land`).
Start by reading each skill's `SKILL.md`: it is the full contract the agent
follows.

## Repository layout

```
agent-skills/
├── install.sh                 # copy skills into your agent's skills dir
├── skills/
│   ├── landing-lander/        # the always-on PR-queue owner
│   │   ├── SKILL.md           #   the contract an owner agent reads
│   │   ├── README.md          #   overview, install, script map, integration points
│   │   └── scripts/           #   lander CLI, owner lease, runner, prompts, tests
│   └── batch-land/            # the batching engine the lander depends on
│       ├── SKILL.md           #   how N PRs collapse into one integration PR
│       ├── README.md          #   overview + script map
│       └── scripts/           #   selection, integration, validation, tests
├── CONTRIBUTING.md
└── LICENSE
```

## What these skills expect from you

Both skills sit **on top of** a server-side merge queue - they do not ship one.
Adopting them means supplying your own CI merge workflow, a `.github/scripts/`
policy layer, a label vocabulary, and your validation commands. Each skill's
README lists its integration points in full; the landing-lander README has the
complete checklist.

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

## Contributing

Issues and PRs are welcome - especially adapters that map the `.github/scripts/`
integration points to other CI systems. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache License 2.0](LICENSE). Copyright 2026 Ottto.
