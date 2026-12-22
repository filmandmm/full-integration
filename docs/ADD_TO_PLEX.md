# Add to Plex

Every film in the app has a **＋ Plex** button: beside the title in each recommendation, and as a full
panel at the top of every film sheet. When you press it, the app does the rest on your PC:

1. **Looks up the film.** It gets the title, year and IMDb id from the recommender's catalog, or from TMDB.
2. **Checks Plex.** If the film is already in your movie library, it stops and shows *In Plex ✓*.
3. **Searches every source you've set up, all at once.** It ranks every release it finds (see *How a release is chosen*).
4. **Sends the best release to TorBox.**
   - A release TorBox already has (*cached*) is ready instantly.
   - Otherwise TorBox downloads it first.
   - If TorBox refuses a release, the next-best one is tried.
5. **Downloads the film to your Plex folder** as soon as TorBox is done. For example:
   `D:\Movies\Interstellar (2014)\Interstellar 2014 UHD BluRay 2160p DTS-HD MA 5 1 HEVC REMUX-FraMeSToR.mkv`
   - English and other subtitle files come along.
   - The file keeps its release name, so you can see which copy you got.
   - After the scan the app checks that Plex recognised the right film, and corrects it if not.
   - The file is written as `.part` and renamed only when complete.
   - An interrupted download resumes.
6. **Tells Plex to scan that one folder.** The film shows up within seconds.

The button shows live progress: *Finding release… → TorBox 40% → To Plex 71% → In Plex ✓*.

- **Stop** cancels a job.
- **Pause all downloads**, at the top of the Downloads page, stops every copy to your PC and holds every new film,
  autopilot's included, until you press **Resume all downloads**. Partly copied films keep what they have, films you
  paused one by one stay paused, and TorBox finishes what it already started on its own servers. It survives a restart.
- **Choose release** lists every release found, with its score and reasons. Press *Use* on a different one if you want it.
- Jobs survive a restart: anything waiting or downloading picks up where it left off when the app starts again.

The same steps work from a terminal:

```
python -m cinema plex-check                         # test every setting and source
python -m cinema plex-add "Spirit of the Beehive 1973" --dry-run   # show the ranking only
python -m cinema plex-add 157336                    # by TMDB id, and actually add it
```

## Setup (once, on the PC that runs Plex)

Add these lines to `.env` in the app folder. `.env` is git-ignored and never leaves your PC. Then run
`python -m cinema plex-check`.

```
# required
TORBOX_API_KEY=...        # torbox.app -> Settings -> API key
PLEX_TOKEN=...            # Plex Web: any film -> ... -> Get Info -> View XML -> X-Plex-Token=... in the address
PLEX_MOVIES_DIR=D:\Movies # the folder your Plex movie library points at
# optional
PLEX_URL=http://127.0.0.1:32400
PLEX_SECTION_ID=          # only if the folder is in more than one library
SEEDPOOL_API_KEY=         # seedpool -> your profile -> Settings -> API key
PROWLARR_URL=http://127.0.0.1:9696   # for TorrentLeech (and any other tracker you add to Prowlarr)
PROWLARR_API_KEY=         # Prowlarr -> Settings -> General -> API Key
PROWLARR_INDEXER_IDS=     # blank = all indexers
TORRENTIO_URL=https://torrentio.strem.fun   # public hash index; set to off to disable
ZILEAN_URL=               # a Zilean instance (indexes Debrid Media Manager hashlists), if you run one
ACQUIRE_MAX_RESOLUTION=2160
ACQUIRE_MAX_SIZE_GB=120
ACQUIRE_MIN_SEEDERS=1
TORBOX_DELETE_AFTER=0     # 1 = remove public torrents from TorBox once they're in Plex
```

## Sources

| Source | How the app reaches it | Status |
|---|---|---|
| **TorrentLeech** | Through **Prowlarr**, which has a built-in TorrentLeech indexer. TorrentLeech has no public API. Install Prowlarr (free), add TorrentLeech with your login, and put Prowlarr's URL and API key in `.env`. | Built; needs your Prowlarr |
| **seedpool** | Its UNIT3D API: `/api/torrents/filter?imdbId=…` with your API key. | Built; field names unconfirmed (run plex-check) |
| **Debrid Media Manager** | DMM's own search needs a CAPTCHA-backed token, so no app can call it directly. DMM's hashlists are searchable through **Zilean**. The public Zilean instance is gone (404 on 2026-12-13), so this needs a Zilean you run yourself, or DMM's sponsor API. | Built for Zilean; off by default |
| **Torrentio** | Public hash index of public trackers, searched by IMDb id. | Working (live test 2026-12-13: 500 Interstellar releases) |
| **TorBox search** | TorBox's own search API, by IMDb id. | **Guess**: endpoint not confirmed from docs yet. plex-check tells you if it works. |
| Anything else | Add it to Prowlarr; the app searches every Prowlarr indexer. | Built |

## How a release is chosen

The weights are in `config/release_prefs.json`. To customise them, copy that file to `data/state/release_prefs.json` and edit the copy.

| What | Points |
|---|---|
| Remux | +60 |
| BluRay encode | +30 |
| WEB-DL | +18 |
| WEBRip | +10 |
| 2160p | +40 |
| 1080p | +30 |
| 720p | +8 |
| Trusted groups: FraMeSToRe, NAHOM, KRaLiMaRKo, FGT, EPSiLON, BLURANiUM, … | +30 |
| Good groups: BenTheMen, SPARKS, FLUX, … | +22 |
| YIFY/YTS, EVO, MeGusta, … | −40 |
| Seeders | +3 × log₂(1 + seeders) |
| Already cached on TorBox (instant) | +25 |
| HDR / Dolby Vision / Atmos / TrueHD / DTS-HD / Criterion | small bonuses |

Where a copy comes from earns no points. When the copy picked would have to download, or would hold one of TorBox's
places while it seeds to a private tracker, a copy that is **just as good** and easier to get goes first: one TorBox
already has, then a well-shared public one. "Just as good" (`release.as_good`) means nothing is given up: same cut,
no lower resolution, HDR and Dolby Vision kept, never a lesser type (remux > Blu-ray > web), no less trusted a group,
lossless sound kept, no much smaller file. A film stuck in TorBox's own queue looks for such a copy every 10 minutes
and searches the sources again twice a day.

Some releases are never picked: cams and telesyncs, 3D, samples and extras, TV episodes, anything above
`ACQUIRE_MAX_RESOLUTION` or `ACQUIRE_MAX_SIZE_GB`, and anything under 300 MB.

## Backups

The server writes one zip a day (after 4 AM, or as soon as the PC is on) with the download queue, seeding records,
autopilot, taste settings, prediction log and Letterboxd export. It goes to `BACKUP_DIR`, or `CinemaBackups` in your
user folder, and the newest 14 are kept. Keys and films are not in it. By hand: `python -m cinema backup`. To restore,
stop the app and unzip the file over the app's folder. If a backup fails, the app says so.

## Read before you turn on private trackers

- **Check each tracker's rules on cloud clients.** Many private trackers ban debrid and cloud torrent
  clients. TorrentLeech's wiki says any debrid service "will eventually lead to your account being disabled" (checked
  December 2026), so use it from your own PC (next section). seedpool's rules aren't public: read them after you log in.
- **The app keeps private torrents seeding**, but TorBox may not: it adds them with TorBox's *always seed* setting, yet
  finished ones were seen to stop about a day later (December 2026, plan without long-term seeding). So a private copy
  is only taken when nothing as good is public or ready.
- **TorBox restricts private torrents to some plans.** If TorBox refuses one, the job falls back to the next-best release.
- **Keep the app private.** The server only listens on your own PC (`127.0.0.1`). Reach it from your
  phone through Tailscale (see README), never by opening a port to the internet. Download requests from
  other websites are refused.

## Private trackers from your own PC

With `QBIT_URL` set, films from the trackers in `HOME_TRACKERS` (TorrentLeech by default) skip TorBox. qBittorrent, which
is free, downloads and seeds them on this PC (`cinema/acquire/home.py`).

1. In qBittorrent, open Tools > Options > Web UI. Turn it on, set the address to `127.0.0.1`, and tick *Bypass
   authentication for clients on localhost*.
2. Put `QBIT_URL=http://127.0.0.1:8080` (your port) in `.env` and restart the app.

What happens then:

- **New films** download into `CinemaSeeding` at the top of the film's drive. The Plex folder gets a hard link: a second
  name for the same file, so it takes no extra space.
- **Films TorBox stopped seeding too early** are checked against their torrent and seeded from the copy you have, one at a
  time. A copy that differs anywhere is left alone. `python -m cinema seed-plan` lists them and changes nothing.
- **Films still seeding on TorBox to nobody** (no peers, nothing uploading) are taken over the same way. Once this PC
  seeds the whole film, the app stops it on TorBox, which frees one of TorBox's download slots. A copy that differs
  anywhere stays seeding on TorBox. A film someone is downloading from on TorBox stays there too.
- **Seeding stops** after `PRIVATE_SEED_HOURS` or at `PRIVATE_MIN_RATIO`, plus 5%, counted from when this PC started
  seeding it. The second name goes a month later.
- **Uploads** stay under `HOME_UPLOAD_KBPS`, and drop to 30 KB/s while a film plays in Plex or downloads are paused.
- A release TorBox already holds still comes from TorBox, because the tracker isn't involved.

Other members of the tracker can see your home internet address, as with any torrent program. The PC has to stay on, and
a film that's still seeding shouldn't be moved. The app turns off DHT, PeX, local discovery and queueing in qBittorrent,
because private trackers require it; this applies to every torrent in it.

## API references (checked 2026-12-13)

- TorBox: https://api.torbox.app/openapi.json (createtorrent, mylist, checkcached, requestdl, controltorrent); rate limits https://api-docs.torbox.app/docs/rate-limits
- UNIT3D torrent API: https://hdinnovations.github.io/UNIT3D/torrent_api.html
- Prowlarr TorrentLeech definition: https://github.com/Prowlarr/Indexers/blob/master/definitions/v11/torrentleech.yml
- Plex naming: https://support.plex.tv/articles/naming-and-organizing-your-movie-media-files/
- Plex partial scan: `GET /library/sections/{id}/refresh?path=…` (https://forums.plex.tv/t/how-to-use-the-new-api-path-parameter/624501)

## Watching while films download

Copying to your PC stops by itself while a big film (20 GB or more, or 25 Mbps and up) plays in Plex, because both use
the same hard drive. It carries on from where it was once nothing big has played for 15 minutes. Pausing the film counts
as stopped. TorBox's own downloads keep going, since they don't touch your PC.
