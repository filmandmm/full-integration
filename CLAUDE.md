# CLAUDE.md

A single-user app that runs on the owner's Windows 10 PC: a Letterboxd-driven film recommender plus an
"Add to Plex" button (indexers -> TorBox -> copy into the Plex folder -> Plex scan). The repository is public.

## Run the checks

```
python scripts/preflight.py
```

This is the test command. It runs pytest with its own `--basetemp`, because bare `pytest` crashes at teardown
on the PC's temp-folder symlink, then scans the diff for secrets. The Stop hook and CI run the same script.
To check a change by actually running the app, follow `.claude/skills/verify/SKILL.md`.

## Things the code doesn't tell you

- The live server runs on the owner's PC at `127.0.0.1:8765` (started at logon, reached from the owner's phone over
  Tailscale) with the download queue and autopilot inside it. Don't stop, restart or start a second copy of
  it unless the owner asks, because a second copy would run the queue twice over the same `data/state/`.
- `data/state/` belongs to the running app. Change it through the app's API or functions, not by hand,
  because the server rewrites those files from memory.
- `catalog/films.json.gz` and `catalog/graph.json.gz` are tracked but rewritten at runtime. Don't stage
  changes to them; stage explicit paths rather than `git add -A`.
- `source` on a release means the indexer ("seedpool"); `format` means the release type ("remux"). Keep
  them apart, because `jobs.py`, `check.py` and the UI read both.
- On the PC use `python`; the `py` launcher isn't installed.
- The app has to stay free: no paid APIs or usage-billed services.

## Public-repo hygiene

Anything committed here is public, so keys, tokens and personal details stay out of tracked files, tests,
commit messages and logs. Read keys through `cinema/acquire/settings.py` from the environment, and use
placeholders (`example-host`, `user`) for names and hosts. `.env` and `data/raw/` are blocked by deny rules
and the edit hook; the preflight scan catches the rest.

## Working

- Commit as you go and open a PR. Merge only when the owner says so in chat, and only once the `preflight` check
  on the PR's current head is green.
- Every behavior change gets a test in `tests/`. Tests stay offline: no network, no `.env`.
- `REVIEW.md` says what counts as a serious bug here.
