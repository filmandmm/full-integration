---
name: verify
description: How to check a change in this repo by really running the app (server, Add to Plex ranking, UI) instead of only reading the diff. Use before committing any behavior change.
---

# Verify a change by running it

Tests come first: `python scripts/preflight.py` (the Stop hook runs it too). Then exercise the part that
changed the way the owner would, try one thing that should fail, and show the output or a screenshot in
your report.

There are two places this runs. Check which one you are in before starting anything.

## A. Fresh clone or cloud session (no `.env`, no `data/`)

Setup, from the repo root:

```
python -m pip install -e ".[test]"
python scripts/preflight.py
```

Start a throwaway server on a spare port. With no `.env` the Add to Plex workers and Plex monitors stay
idle, so nothing is downloaded:

```
python -m cinema serve --port 8799 > /tmp/serve.log 2>&1 &
sleep 5
curl -s http://127.0.0.1:8799/ | head -c 200                 # the PWA shell
curl -s http://127.0.0.1:8799/api/plex/status | head -c 400  # config summary, never secrets
```

What you can and can't check here:

| Changed | How to check it |
|---|---|
| `web/` | `node --check web/app.js`, then a headless screenshot of the page (Playwright: `chromium.launch()`, `page.goto("http://127.0.0.1:8799/")`). Recommender tabs show an error without a bundle; that is expected here. |
| `cinema/acquire/release.py`, `config/release_prefs.json` | Rank real release names offline and print the order: `python -c "from cinema.acquire import release; print([r['title'] for r in release.rank([{'title': '...', 'size': 7e10, 'seeders': 20}, ...])])"`. Include the owner's reference releases from `tests/test_acquire.py`. |
| `cinema/server.py` | Hit the endpoint with curl. Should fail: a POST to `/api/plex/add` with a foreign `Origin` or no JSON content type must answer 403. |
| Recommender (`nextup.py`, `explore.py`, `genres.py`, `taste.py`, models) | Needs `web/data/bundle.json`, which is built from the owner's private Letterboxd export and is not in git. Rely on the offline tests (they monkeypatch the data); say in your report that the live pages were not checked. |
| Anything needing TMDB, TorBox, Plex or indexers | Not reachable from a fresh clone. Say so; don't fake keys to get past it. |

Stop the server when done (`kill %1`, or the PID you started) and delete `data/` if you created it.

## B. The owner's Windows PC (the live install)

The real server is already running at `http://127.0.0.1:8765`, started at logon, with the download queue
and autopilot inside it.

- Never start a second server in the same folder: it would run the queue and autopilot twice over the same
  `data/state/`. Never stop or restart the live one unless the owner asked.
- Read-only checks that are safe at any time: `GET /api/plex/status`, `/api/next`, `/api/discover`,
  `/api/genres`, `/api/taste`; `python -m cinema plex-add "<title>" --dry-run` (ranks, adds nothing);
  `python -m cinema plex-check`; `python -m cinema plex-audit`; `python -m cinema doctor`.
- A code change only reaches the live server after a restart. Ask the owner before restarting, or tell
  the owner the change takes effect at the next logon.
- Run tests with `python scripts/preflight.py`, never bare `pytest` (it crashes at teardown on this
  machine's temp folder). Here the bundle exists, so the 7 bundle-dependent tests run too.

## Report

Say what you ran, paste the relevant output (trimmed), and name anything you could not check and why.
