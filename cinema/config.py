"""Paths and settings. All personal data lives under ``data/`` (git-ignored)."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHUTDOWN = threading.Event()
_BG_THREADS: list[threading.Thread] = []
_BG_LOCK = threading.Lock()


def register_thread(t: threading.Thread) -> threading.Thread:
    """Track a background worker thread so graceful shutdown can join it cleanly."""
    with _BG_LOCK:
        _BG_THREADS[:] = [x for x in _BG_THREADS if x.is_alive()]
        _BG_THREADS.append(t)
    return t


def background_threads() -> list[threading.Thread]:
    with _BG_LOCK:
        return [x for x in _BG_THREADS if x.is_alive()]


def _load_dotenv() -> None:
    if os.environ.get("CINEMA_NO_DOTENV") in ("1", "true", "yes"):
        return
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():     # -sig: Notepad may add a BOM
            line = line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

# CINEMA_HOME points the personal files (data/ and the app bundle) at another folder, e.g. the made-up sample
# under tests/sample, so a fresh clone can run every page without anyone's real data. Code, web/ and the shared
# catalog/ stay in the repository. Unset (the normal case) changes nothing.
HOME = Path(os.environ["CINEMA_HOME"]).resolve() if os.environ.get("CINEMA_HOME") else ROOT


@dataclass(frozen=True)
class Paths:
    root: Path = ROOT
    data: Path = HOME / "data"
    raw: Path = HOME / "data" / "raw"
    export: Path = HOME / "data" / "raw" / "export"
    cache: Path = HOME / "data" / "cache"
    state: Path = HOME / "data" / "state"          # personal, persistent (ledger, feedback, rss)
    out: Path = HOME / "data" / "out"              # model outputs / reports
    catalog: Path = ROOT / "catalog"               # non-personal TMDB/Wikidata metadata (committed)
    web: Path = ROOT / "web"
    bundle: Path = HOME / "web" / "data" / "bundle.json"   # personal; git-ignored

    def ensure(self) -> "Paths":
        for p in (self.data, self.raw, self.cache, self.state, self.out, self.catalog, self.bundle.parent):
            p.mkdir(parents=True, exist_ok=True)
        return self


@dataclass
class Settings:
    letterboxd_user: str = os.environ.get("LETTERBOXD_USER", "")      # set in .env; no personal default in a public repo
    tmdb_key: str | None = os.environ.get("TMDB_API_KEY")
    tmdb_rps: float = 35.0                 # stay well under TMDB's published soft limit
    seed: int = 7
    use_curated_lists: bool = False        # tested 2026-11-07: worsened temporal MAE (0.690 -> 0.712); off
    use_movielens: bool = True             # used only if data/movielens exists AND the nested check says it helps
    use_graph: bool = False                # TMDB rec-graph features: neutral in rolling-origin tests (0.7488 vs 0.7486); off
    min_match_confidence: float = 0.65    # matches below this are not used for training
    # candidate pool
    min_candidate_votes: int = 25          # for fetching candidates
    recs_seed_films: int = 400             # top-rated films used to expand candidates
    # What may be recommended at all is defined in cinema/poolrules.py (features only, no TV/concerts/specials, ...)
    # AI plugins are OFF and paid ones additionally require an explicit CLI approval flag.
    enabled_plugins: list[str] = field(default_factory=list)


PATHS = Paths().ensure()
SETTINGS = Settings()
