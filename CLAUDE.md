# CLAUDE.md

Single-user local Python web app (`python -m cinema serve`) on Windows 10. **This repository is public.**
The harness in `.claude/settings.json` enforces the rules below with hooks; this file explains them.

## Architecture (two parts, one app)

1. **Taste recommender** (`cinema/`, top level). Reads a Letterboxd export, enriches it with TMDB,
   trains interpretable models and ranks unseen films.
   - Pipeline: `ingest.py` -> `enrich.py` / `tmdb.py` -> `features.py` -> `models.py` -> `recommend.py`.
   - Live ranking surfaces: `nextup.py` (Next tab), `explore.py` (Discover), `genres.py`, `taste.py`
     (profile rules and "bad suggestion" overrides re-rank everything live).
   - Server and API: `server.py` (stdlib HTTP), UI in `web/` (`app.js`, `index.html`, `styles.css`).
2. **Add-to-Plex acquisition pipeline** (`cinema/acquire/`). One button: find release -> TorBox -> copy
   into the Plex folder -> Plex scan.
   - `sources.py` queries indexers (Prowlarr/TorrentLeech, seedpool, Torrentio, TorBox search, Zilean).
   - `release.py` parses and ranks releases (`parse`, `score`, `compact`, `best_dv`) using
     `config/release_prefs.json`.
   - `torbox.py` (TorBox API), `jobs.py` (job queue, copy workers), `plex.py` (scan), `autopilot.py`
     (background filling), `watching.py` (pauses heavy disk work during playback), `subtitles.py`.

### Data boundary: `source` vs `format`

- Today the key `source` is overloaded: `sources.py` sets it to the **indexer name** ("seedpool",
  "TorBox search"), and `release.parse()` also returns `source` as the **release type**
  ("remux", "bluray", "web-dl"), which overwrites the indexer name when merged in `release.rank`.
- Phase 1 splits them: `source` = indexer name only; `format` = release type only. Once Phase 1 lands,
  never write a release type into `source` or an indexer name into `format`. Update `jobs.py`,
  `check.py` and tests together when touching either key.

### Where state lives

| Path | What | Tracked? |
|---|---|---|
| `.env` | API keys, tokens, local paths | **No** (git-ignored, never read or print it) |
| `data/raw/` | Letterboxd export | No (read-blocked for the agent) |
| `data/state/` | jobs, autopilot, taste overrides, fill list, shown-history | No |
| `data/cache/`, `data/out/` | TMDB cache, palettes, trained pools | No |
| `catalog/films.json.gz`, `catalog/graph.json.gz` | film catalog, rewritten at runtime | Tracked, but **never commit changes** |
| `config/release_prefs.json` | release-group tiers and weights | Tracked |

The running app, its download queue and autopilot own `data/state/`. Do not hand-edit those files while
the server runs; go through the app's API or functions.

## Public-repo hygiene (hard rules)

- Never commit or stage `.env`, anything under `data/`, `catalog/films.json.gz` or `catalog/graph.json.gz`.
  If `git status` shows the catalog modified, leave it unstaged (`git add` specific paths, never `-A`/`.`).
- Never put personal usernames, machine hostnames, tailnet names, emails or handles in tracked files,
  code comments, commit messages or test fixtures. Use placeholders (`example-host`, `user`).
- Never hard-code keys/tokens. Read them through `cinema/acquire/settings.py` from the environment.
- Never echo secret values into chat, logs or test output.
- The app must stay free: no paid APIs or usage-billed services.

## Guardrails enforced automatically

- `PreToolUse` (Edit|Write) -> `python scripts/hook_guard.py --mode pre-edit`: blocks edits to `.env`,
  `catalog/films.json.gz`, `catalog/graph.json.gz` and `data/raw/`.
- `PostToolUse` (Edit|Write) -> `python scripts/hook_guard.py --mode post-edit`: `py_compile` on edited
  `.py` files; `node --check` on `web/app.js`. A syntax error is reported on the same turn; fix it at once.
- `Stop` -> `python scripts/preflight.py --stop-hook`: full test suite plus a secret/catalog scan of the
  git diff. If it fails, repair the cause before finishing. It never loops (`stop_hook_active` short-circuits).
- `permissions.deny` keeps `.env` and `data/raw/**` out of model context.

## Verification

Run before declaring any change done:

```
python scripts/preflight.py
```

It runs `pytest -q -p no:cacheprovider` with a fresh `--basetemp` under `.pytest_tmp/` (removed
afterwards), because plain `pytest` on this Windows machine crashes at teardown on the system temp
symlink. Do not run bare `pytest`; if you must run a subset, use
`python -m pytest tests/test_x.py -q -p no:cacheprovider --basetemp .pytest_tmp` (then delete `.pytest_tmp/`).

Then it scans added lines of `git diff` and `git diff --cached` for leaked `.env` values and secret
patterns, and fails if either catalog file is staged.

## Working rules

- Use `python`, not `py -3` (the `py` launcher is not installed). Some `scripts/*.bat` still say `py -3`.
- Run `/clear` between discrete phases (e.g. after a feature lands and is verified, before the next one),
  so stale context never leaks into the next task. Re-read this file after clearing.
- Do not stop, restart or disrupt the running server, download queue or autopilot unless asked.
- Commit only when asked; stage explicit paths; keep commits small and descriptive.
- Add or update a test in `tests/` for every behaviour change; keep tests offline (no network, no `.env`).
