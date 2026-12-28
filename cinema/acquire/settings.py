"""Settings for the Add to Plex pipeline, read from ``.env`` (git-ignored) / environment variables.

All of these are optional except TORBOX_API_KEY, PLEX_TOKEN and PLEX_MOVIES_DIR. A source is used only when
its settings are present, so you can start with TorBox + Plex and add trackers later.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from ..config import PATHS


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip().lower() in ("1", "true", "yes", "on")


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _s(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def db_path() -> str:
    """CINEMA_DB_PATH: where the app's small state database lives, if not beside data/state's files (store.db_for)."""
    return os.path.expandvars(_s("CINEMA_DB_PATH"))


def craft_db_path() -> str:
    """CINEMA_CRAFT_DB_PATH: the same for Craft Studio's database (cinema/craft/db.py)."""
    return os.path.expandvars(_s("CINEMA_CRAFT_DB_PATH"))


@dataclass
class AcquireSettings:
    # --- TorBox (required) ---
    torbox_key: str = field(default_factory=lambda: _s("TORBOX_API_KEY"))
    # TorBox's own search API. Off by default: search-api.torbox.app doesn't resolve in public DNS (Dec 2026), and
    # each failed lookup cost ~6 s of retry backoff on every search. Set TORBOX_SEARCH=1 to try it again.
    torbox_search: bool = field(default_factory=lambda: _b("TORBOX_SEARCH", False))
    torbox_search_url: str = field(default_factory=lambda: _s("TORBOX_SEARCH_URL", "https://search-api.torbox.app"))
    torbox_delete_after: bool = field(default_factory=lambda: _b("TORBOX_DELETE_AFTER", False))
    # Films downloading at TorBox at once: the plan's download slots (3 on Essential, 10 on Pro). The rest wait in the app.
    torbox_slots: int = field(default_factory=lambda: max(1, int(_f("TORBOX_SLOTS", 10))))
    # --- Plex (required) ---
    plex_url: str = field(default_factory=lambda: _s("PLEX_URL", "http://127.0.0.1:32400").rstrip("/"))
    plex_token: str = field(default_factory=lambda: _s("PLEX_TOKEN"))
    plex_section: str = field(default_factory=lambda: _s("PLEX_SECTION_ID"))          # blank = detect from the folder
    movies_dir: str = field(default_factory=lambda: _s("PLEX_MOVIES_DIR"))             # e.g. D:\Movies
    plex_path_as_seen_by_plex: str = field(default_factory=lambda: _s("PLEX_MOVIES_DIR_ON_PLEX"))  # only if Plex sees a different path
    # --- Private trackers (optional) ---
    seedpool_url: str = field(default_factory=lambda: _s("SEEDPOOL_URL", "https://seedpool.org").rstrip("/"))
    seedpool_key: str = field(default_factory=lambda: _s("SEEDPOOL_API_KEY"))
    prowlarr_url: str = field(default_factory=lambda: _s("PROWLARR_URL").rstrip("/"))   # TorrentLeech + anything else via Prowlarr
    prowlarr_key: str = field(default_factory=lambda: _s("PROWLARR_API_KEY"))
    prowlarr_indexers: str = field(default_factory=lambda: _s("PROWLARR_INDEXER_IDS"))  # comma list; blank = all
    # --- Public hash indexes (optional, on by default) ---
    zilean_url: str = field(default_factory=lambda: _s("ZILEAN_URL", "").rstrip("/"))
    knaben_url: str = field(default_factory=lambda: _s("KNABEN_URL", "https://api.knaben.org/v1").rstrip("/"))
    torrentio_url: str = field(default_factory=lambda: _s("TORRENTIO_URL", "https://torrentio.strem.fun").rstrip("/"))
    # --- Choice ---
    max_resolution: int = field(default_factory=lambda: int(_f("ACQUIRE_MAX_RESOLUTION", 2160)))
    max_size_gb: float = field(default_factory=lambda: _f("ACQUIRE_MAX_SIZE_GB", 120))
    min_seeders: int = field(default_factory=lambda: int(_f("ACQUIRE_MIN_SEEDERS", 1)))
    min_free_gb: float = field(default_factory=lambda: _f("MIN_FREE_GB", 50))        # always left free on the movies drive
    stall_hours: float = field(default_factory=lambda: _f("ACQUIRE_STALL_HOURS", 3))   # no progress this long = try another release
    wait_hours: float = field(default_factory=lambda: _f("ACQUIRE_WAIT_HOURS", 24))   # give up on a stalled TorBox download
    download_subtitles: bool = field(default_factory=lambda: _b("ACQUIRE_SUBTITLES", True))
    # --- Private trackers: seeding obligations (no hit-and-runs). A private torrent keeps seeding on TorBox until
    # this many hours after it finished, or until its ratio reaches PRIVATE_MIN_RATIO; public ones stop at once.
    private_seed_hours: float = field(default_factory=lambda: _f("PRIVATE_SEED_HOURS", 240))
    private_min_ratio: float = field(default_factory=lambda: _f("PRIVATE_MIN_RATIO", 1.0))
    # --- Private trackers from this PC (cinema/acquire/home.py). Off until QBIT_URL is set: qBittorrent's Web UI on this PC
    # with "bypass authentication for clients on localhost" on. Trackers named here are never used through TorBox then.
    qbit_url: str = field(default_factory=lambda: _s("QBIT_URL").rstrip("/"))             # e.g. http://127.0.0.1:8080
    # Its Web UI login. Blank = rely on its "Bypass authentication for clients on localhost" option instead.
    qbit_user: str = field(default_factory=lambda: _s("QBIT_USERNAME"))
    qbit_password: str = field(default_factory=lambda: _s("QBIT_PASSWORD"))
    qbit_exe: str = field(default_factory=lambda: _s("QBIT_EXE", r"C:\Program Files\qBittorrent\qbittorrent.exe"))
    home_trackers: str = field(default_factory=lambda: _s("HOME_TRACKERS", "torrentleech"))
    home_upload_kbps: float = field(default_factory=lambda: _f("HOME_UPLOAD_KBPS", 1500))   # kilobytes a second, all films together
    home_seed_dir: str = field(default_factory=lambda: _s("HOME_SEED_DIR"))                # blank = CinemaSeeding on each film's drive
    max_private_downloads: int = field(default_factory=lambda: max(1, int(_f("MAX_CONCURRENT_PRIVATE_DOWNLOADS", 4))))
    max_local_copies: int = field(default_factory=lambda: max(1, int(_f("MAX_CONCURRENT_LOCAL_COPIES", 4))))
    # --- Phone alerts via ntfy (free; off unless NTFY_TOPIC is set). Pick a long, unguessable topic name.
    ntfy_topic: str = field(default_factory=lambda: _s("NTFY_TOPIC"))
    ntfy_url: str = field(default_factory=lambda: _s("NTFY_URL", "https://ntfy.sh").rstrip("/"))
    # --- English subtitles for foreign-language films (OpenSubtitles.com, free API key) ---
    english_subs: bool = field(default_factory=lambda: _b("ENGLISH_SUBTITLES", True))
    opensubtitles_key: str = field(default_factory=lambda: _s("OPENSUBTITLES_API_KEY"))
    opensubtitles_user: str = field(default_factory=lambda: _s("OPENSUBTITLES_USERNAME"))
    opensubtitles_password: str = field(default_factory=lambda: _s("OPENSUBTITLES_PASSWORD"))

    def sources(self) -> list[str]:
        out = []
        if self.torbox_key and self.torbox_search:
            out.append("torbox")
        if self.seedpool_key:
            out.append("seedpool")
        if self.prowlarr_url and self.prowlarr_key:
            out.append("prowlarr")
        if self.zilean_url and self.zilean_url.lower() != "off":
            out.append("zilean")
        if self.torrentio_url and self.torrentio_url.lower() != "off":
            out.append("torrentio")
        if self.knaben_url and self.knaben_url.lower() != "off":
            out.append("knaben")
        if _s("ARCHIVE_ORG", "on").lower() != "off":
            out.append("archive")
        return out

    def missing(self) -> list[str]:
        need = []
        if not self.torbox_key:
            need.append("TORBOX_API_KEY")
        if not self.plex_token:
            need.append("PLEX_TOKEN")
        if not self.movies_dir:
            need.append("PLEX_MOVIES_DIR")
        return need

    def public(self) -> dict:
        """What the app may see: which pieces are configured, never the secrets themselves."""
        return {"ready": not self.missing(), "missing": self.missing(), "sources": self.sources(),
                "movies_dir": self.movies_dir, "max_resolution": self.max_resolution, "plex": bool(self.plex_token),
                "push": bool(self.ntfy_topic), "private_seed_hours": self.private_seed_hours}


def load() -> AcquireSettings:
    return AcquireSettings()


PREFS_DEFAULT = PATHS.root / "config" / "release_prefs.json"
PREFS_OVERRIDE = PATHS.state / "release_prefs.json"


def release_prefs() -> dict:
    """Release-group tiers and scoring weights. Edit config/release_prefs.json, or put a personal copy in
    data/state/release_prefs.json (that one wins)."""
    p = PREFS_OVERRIDE if PREFS_OVERRIDE.exists() else PREFS_DEFAULT
    return json.loads(Path(p).read_text(encoding="utf-8"))
