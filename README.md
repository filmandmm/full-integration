# Cinematic Intelligence + Add to Plex

**One app for what to watch next and for getting it onto Plex.** It is the Cinematic Intelligence
recommender, imported from `cinema-intelligence-learning` @ `fb1bce5`, with an **Add to Plex** button on
every film. Press the button and the app does the rest:

1. It finds the best release (remux first, trusted groups, seeders) across TorrentLeech (via Prowlarr), seedpool, Torrentio, TorBox search and Debrid Media Manager hashlists (via Zilean).
2. It sends that release to TorBox.
3. When TorBox has it, it downloads the film straight into your Plex folder on `D:`.
4. It tells Plex to scan the folder.

There is no clicking between sites. See **[docs/ADD_TO_PLEX.md](docs/ADD_TO_PLEX.md)**.

- **Desktop app:** `python -m cinema app`, or double-click `scripts\windows-app.bat`. `scripts\windows-shortcut.bat` adds a Desktop and Start-menu icon.
- **Phone app:** the same app over Tailscale, added to the Home Screen (below). The Plex button works from the phone, and the download runs on the PC.
- **Keys:** keys and tokens live only in `.env`, which is git-ignored. This repository is public. `.env.example` lists every setting.

---

A personal cinematic intelligence system built from your Letterboxd history. It models *your* taste with
interpretable statistics, predicts ratings for unseen films with calibrated uncertainty, explains every
recommendation through films you've rated, and checks itself against your real ratings.

**Everything runs for free**: local Python + scikit-learn, the free TMDB API, your public Letterboxd RSS
feed, and a static web app on your phone. No paid AI or usage-billed service is connected. The paid
extension point in `cinema/plugins/` refuses to run without explicit approval, and the app's *Lab → Data &
AI* screen lists exactly what is active.

| | Free & active | Would need paid AI (not active) |
|---|---|---|
| Rating prediction, confidence ranges, validation | ✅ ridge / boosting / kNN ensemble, conformal intervals | |
| Taste analysis (six lenses, directors, dislikes, drift) | ✅ bootstrap effects, empirical-Bayes people effects | |
| Atmosphere / theme / form traits | ✅ derived from TMDB crowd keywords via a documented lexicon | AI-inferred traits (dread, dream logic) per film |
| Your reviews | ✅ aspect sentiment with VADER (open-source lexicon) | Critic-style reading of your reviews |
| Explanations | ✅ model contributions + nearest rated films | AI-written prose explanations |
| Learning from new ratings | ✅ RSS sync, nightly retrain, instant on-phone update | |

## What it does

- **Next (home)**: your streak over the last 12 films (rough patch / mixed / riding high) and picks driven by
  it: safe 3★+ bets after a rough run, "keep it going" when you're on a roll. Continuity runs through themes
  and style, never the same director back to back. Your last 30/50 films each show the forecast made
  *before* you watched, what you gave it, and why it worked or didn't.
- **Your pantheon**: the directors listed in `config/pantheon.txt` (edit freely; a copy at
  `data/state/pantheon.txt` overrides it). Discover, Taste and Directors centre on them: unseen films by
  them, *kindred spirits* (directors whose work sits nearest the pantheon in theme and style), and the
  traits that set the pantheon apart. The list is used for curation only and never as a model input, so
  validation stays honest.
- **Classics (1910–1969)**: older films bridged from modern favourites you rated 4.5★+, with notes on the
  movement and how to watch them.
- **Log any film**: tap any film (watched or not), or search all of TMDB, to log it with date, stars,
  rewatch and notes. Letterboxd has no public write API, so the app can't post to your account. Each sheet
  has *Open in Letterboxd*, and Lab → *Export for Letterboxd* writes a CSV for letterboxd.com/import.
- **Pool rules**: features only (≥60 min). No TV, concerts, specials, filmed stage shows, re-edits of
  films you've logged, or conventional documentaries; essay and observational docs stay. Low vote counts
  are fine (≥20 TMDB votes). Every exclusion and its reason is listed in Lab.
- **Favorites**: your Letterboxd *All Time Top 25* as a ranked chart, with a breakdown of what it has in common and the
  five-star films you've watched since you last updated it. Every 5★, 4.5★ and 4★ film, five stars first.
  Your most-loved and least-liked directors, actors, composers, cinematographers and editors (four or more rated
  films each), ranked on a confidence-adjusted average. Each comes with a written case: rank among peers, how you rate
  them against your usual and against their reputation, consistency, the model's estimate of their own effect,
  career arc, rewatches, collaborators and your own review words.
- **Fingerprint**: evidence-backed statements, each with an effect size, a 90% interval, a provenance badge
  (*Yours* / *Fact* / *Crowd* / *Crowd-derived*) and the films behind it.
- **Discover**: *Safe bets*, *Discovery* (novel but predicted good) and *Experiments* (films chosen to
  settle uncertain hypotheses about your taste), diversified with MMR. Search ~4,000+ unseen films.
- **Watchlist**: rebuilt automatically each retrain from all three modes.
- **Taste**: six lenses (formal filmmaking, atmosphere, emotion & theme, authorship, artistic ambition,
  negative preferences), plus drift ("standards vs choices") and your own review language.
- **Directors & crew**: shrunken effects with intervals for directors, cinematographers, composers,
  writers, editors and actors, plus their unseen films ranked for you.
- **Lab**: the prediction ledger (predictions frozen *before* you watch, scored after), the temporal
  backtest against baselines, calibration, interval coverage, cross-validation, ablations.

See `docs/ARCHITECTURE.md` for the design and `docs/METHODS.md` for the statistics.

## Using it on your iPhone

**Option A: no setup (claude.ai artifact).** Claude publishes the app as a private page on claude.ai that
opens in the Claude iPhone app or Safari. Ratings, *not interested*, *seen* and *want* you enter there:
- update nearby predictions instantly on the phone (Gaussian-process update);
- are saved to the page's private store, readable only by you. In a later Claude session, ask
  *"retrain from my app feedback"*: Claude reads that store, imports it (`cinema feedback`), retrains and
  republishes the page at the same link.

**Option B: self-hosted (full app, runs on your Plex machine).** See below. Nightly retraining from your
Letterboxd RSS feed is automatic; the phone talks to your server directly.

## Setup (once)

```bash
git clone <this repo> && cd cinema-intelligence-learning
python3 -m pip install -e .            # numpy, pandas, scipy, scikit-learn, vaderSentiment
echo "TMDB_API_KEY=<your key>" > .env  # free key from themoviedb.org → Settings → API
echo "LETTERBOXD_USER=mmaandfilm" >> .env
python3 -m cinema import ~/Downloads/letterboxd-export.zip
python3 -m cinema full                 # first run: ~1–2 h (TMDB fetch, cached afterwards) + ~10 min training
python3 -m cinema serve                # http://127.0.0.1:8765
```

Personal data (`data/`, `web/data/`, `.env`) is git-ignored. Only code and the non-personal TMDB metadata
cache (`catalog/films.json.gz`) are committed.

## Windows quick start

1. Install **Python 3.12** from python.org (tick *Add python.exe to PATH*) and **GitHub Desktop**.
2. In GitHub Desktop: *Clone repository* → `filmandmm/cinema-intelligence-learning`, then switch to the
   branch `claude/cinematic-intelligence-system-ljlqdi`.
3. Double-click `scripts\windows-setup.bat` and paste your TMDB key into the `.env` that opens.
4. In a terminal in the repo folder: `python -m cinema import "C:\path\to\letterboxd-export.zip"`
5. Double-click `scripts\windows-full.bat` (first run 30–90 min).
6. Double-click `scripts\windows-serve.bat` and open <http://127.0.0.1:8765>.
7. Optional: `scripts\windows-schedule.bat` retrains nightly and starts the server at logon.

## Private hosting on your Plex machine (free)

The app is static files plus a tiny API served by `python -m cinema serve`. To reach it from your iPhone
without exposing it to the internet, use [Tailscale](https://tailscale.com) (free personal plan):

1. Install Tailscale on the Plex machine and the iPhone, sign in to both with the same account.
2. On the Plex machine: `python -m cinema serve` (listens on 127.0.0.1:8765), then
   `tailscale serve --bg 8765`. This gives an HTTPS address like `https://plex-box.<tailnet>.ts.net`
   that only your own devices can open.
3. Open that address in Safari on the iPhone → Share → **Add to Home Screen**. It runs full-screen and
   caches itself for offline use.

Optional: set `CINEMA_TOKEN=<random string>` in `.env` as a second lock; the app will then need it.

## Optional: MovieLens collaborative filtering (more accurate, free, on your machine)

Download `ml-32m.zip` from <https://grouplens.org/datasets/movielens/> in your browser and put it in
`data/movielens/`. The next `python -m cinema full` builds 48-d taste vectors from 32M ratings (a few
minutes) and **keeps them only if a nested forward-in-time check on your own ratings says they lower the
error**; the decision is printed and saved in `data/state/cf_decision.json`. MovieLens is free for
non-commercial use and may not be redistributed, so it is never committed.

## Keeping it learning

- **Automatic:** schedule `python -m cinema nightly` (cron / systemd timer / Task Scheduler). It pulls your
  latest diary entries from the Letterboxd RSS feed, brings in new releases and refreshes votes and
  details (`cinema/fresh.py`), retrains, scores the ledger and the lists you use, and rebuilds the app data. Example cron line: `17 4 * * * cd ~/cinema-intelligence-learning && python3 -m cinema nightly`
- **From the phone:** ratings, *not interested* (with a reason), *already seen* and *want* are saved on the
  phone and sent to your server. Ratings also update nearby predictions instantly on the phone.
  *Lab → Sync & retrain* triggers a retrain from the phone.
- **Monthly or so:** run `python -m cinema full` to refresh the candidate pool and re-run full validation.
  A fresh Letterboxd export (`cinema import …`) catches anything the RSS feed missed (it only shows ~50 recent entries).

## Commands

| Command | Does |
|---|---|
| `cinema import <zip>` | unpack a Letterboxd export |
| `cinema enrich` | RSS sync + TMDB matching/metadata + candidate expansion |
| `cinema train` | validation, final model, analyses, recommendations, app bundle |
| `cinema nightly` / `cinema full` | the two routine pipelines above |
| `cinema serve` | run the web app + API |
| `cinema report` | print the validation table |
| `cinema feedback <file>` | import feedback copied from the phone (when no server was reachable) |
| `cinema standalone <out.html>` | single self-contained HTML (app + data) to open offline |

Fix a wrong film match by adding `key,tmdb_id,media_type` to `data/state/match_overrides.csv`
(the key format is `normalised title|year`, shown in *Lab → Match review*).

## Data sources & attribution

- Your Letterboxd export and public RSS feed.
- [TMDB](https://www.themoviedb.org). *This product uses the TMDB API but is not endorsed or certified by TMDB.*
- VADER sentiment lexicon (MIT licence).
