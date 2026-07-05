# Contributing

Thanks for your interest. This repository publishes skills we run in production,
so the bar is "does it stay true to what actually works", not "does it add more".

## Good contributions

- **CI adapters.** The skills sit on top of a server-side merge queue and call a
  repo-specific `.github/scripts/` policy layer. Adapters or notes that map those
  integration points to other systems (GitHub Actions variants, GitLab, Buildkite,
  systemd instead of launchd) are the most useful thing you can add.
- **Bug fixes** in the portable parts: the lease logic, the batching algorithm,
  the recovery loop, the standalone tests.
- **Docs** that make an integration point clearer.

## Ground rules

- Keep it sanitized. No credentials, tokens, real host names, absolute personal
  paths, or private repo slugs. Use the existing placeholders
  (`YOUR_*_KEYCHAIN_SERVICE`, `<your-org>/<your-repo>`, `<REPO_ROOT>`, `<USER>`).
- Do not weaken a safety rail (the lease, the freshness check, the push gate, the
  "one bad PR never blocks the batch" routing) without explaining the failure mode
  it was protecting against. Most of these rails exist because something broke.
- Match the surrounding style. Plain language, no em dashes (use "-"), no hype
  words.
- Run the standalone tests before opening a PR:
  ```bash
  python3 skills/landing-lander/scripts/tests/test_landing_owner_guard.py
  python3 skills/batch-land/scripts/tests/test_batch_land.py
  ```

## Opening a PR

Describe what you changed and why. If you touched a safety rail or a prompt,
say what behavior you observed that motivated it. Small, focused PRs merge fastest.

## License

By contributing you agree your contribution is licensed under the
[Apache License 2.0](LICENSE).
