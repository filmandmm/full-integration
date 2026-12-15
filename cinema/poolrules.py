"""What may be recommended at all. Rules are by what a film IS, not how popular it is.

Your watchlist bypasses only the documentary and low-metadata rules. TV, shorts, concerts, specials,
stage recordings and re-edits are never recommended, even when saved.

  * Features only: runtime of at least 60 minutes (unknown runtime: excluded).
  * No TV: TMDB "TV Movie" genre, miniseries/series/episode keywords, season/episode titles.
  * No concerts, stand-up/comedy specials, making-ofs or behind-the-scenes.
  * Documentaries only when they are film-facing: experimental / essay / observational / hybrid forms,
    or made by an auteur whose fiction films you've watched (e.g. Pedro Costa, Werner Herzog).
  * No re-edits or compilations of films you've logged (same director + same base title + an
    edit-type title or a much longer runtime), e.g. "Kill Bill: The Whole Bloody Affair".
  * No filmed stage productions, music-video compilations, or TV series compiled into one long entry.
  * At least 20 TMDB votes (only to avoid empty metadata; arthouse films often have few votes).
"""
from __future__ import annotations

import re

MIN_RUNTIME = 60
MIN_VOTES = 20

TV_KW = {"miniseries", "tv miniseries", "tv mini-series", "tv series", "web series", "anthology series",
         "tv special", "live broadcast", "television special", "episode", "tv show"}
TV_TITLE = re.compile(r"\b(season|series|episode|episodes)\s*\d|\bs\d+\s*e\d+\b", re.I)
STAGE_KW = {"filmed theater", "filmed theatre", "filmed play", "nt live", "live theatre", "stage recording",
            "filmed stage production", "filmed opera", "filmed ballet"}
REEDIT_KW = {"edited from film", "re-edit", "compilation film", "supercut", "fan edit"}
BROADCASTERS = {"DR", "SVT", "NRK", "YLE", "ZDF", "WDR", "NDR", "SWR", "BR", "ARD", "ORF", "RAI", "NHK", "BBC",
                "ITV", "HBO", "Showtime", "TV 2", "TVE", "Channel 4 Television", "Sky", "Canal+ Séries"}
FORMAT_KW = {"concert film", "concert", "live performance", "music tour", "stand-up comedy", "stand up comedy",
             "stand-up special", "comedy special", "making of", "behind the scenes", "featurette", "music video",
             "short film", "duringcreditsstinger-only"}
ART_DOC_KW = {"experimental film", "essay film", "avant-garde", "observational documentary", "poetic documentary",
              "hybrid documentary", "docufiction", "slow cinema", "video essay", "city symphony", "ethnographic film",
              "non-narrative", "visual poem", "meta film", "direct cinema", "cinéma vérité", "cinema verite",
              "film essay", "avant-garde film"}
CONVENTIONAL_DOC_RX = re.compile(r"\b(sports?|music|health|biographical|true crime|gamer|political|history|historical|"
                                 r"nature|wildlife|celebrity|religious|travel|food|business|crime|war|military|science|"
                                 r"space|social media|investigative|concert|rockumentary) documentary\b")
CONVENTIONAL_DOC_KW = {"biography", "celebrity", "sport", "sports", "olympics", "olympic games", "true crime",
                       "interview", "talking heads", "history", "historical", "politics", "political", "activism",
                       "musician", "singer", "band", "comedian", "athlete", "football", "basketball", "boxing",
                       "music", "rock band", "rapper", "hip-hop", "television", "actor", "actress", "royal family",
                       "fashion", "business", "wildlife", "nature documentary", "space exploration", "archive footage",
                       "celebrity interview", "concert footage", "courtroom", "lawsuit", "trial", "conspiracy theory",
                       "biographical", "social media", "video game", "gaming", "extreme sports", "pope"}
EDIT_WORDS = re.compile(r"\b(trilogy|complete|whole|saga|collection|edition|cut|version|redux|restored|extended|"
                        r"uncut|special|remastered|director'?s|affair|anthology|marathon)\b", re.I)


def base_title(t: str) -> str:
    t = (t or "").lower()
    t = re.split(r":| - | vol\.?\s*\d| volume \d| part \w+| chapter \w+", t)[0]
    return re.sub(r"[^a-z0-9 ]+", "", t).strip()


class Rules:
    def __init__(self, catalog: dict, watched_ids: set[int]):
        self.watched = watched_ids
        # directors who make fiction features (their documentaries are film-facing by default)
        self.fiction_dirs = {p[0] for f in catalog.values() if f.get("media") == "movie" and "Documentary" not in f["genres"]
                             and (f.get("runtime") or 0) >= MIN_RUNTIME for p in f["crew"].get("director", [])}
        # auteurs: directors with at least two theatrical fiction features (their TV films count as films)
        from collections import Counter
        fc = Counter(p[0] for f in catalog.values() if f.get("media") == "movie" and "Documentary" not in f["genres"]
                     and "TV Movie" not in f["genres"] and (f.get("runtime") or 0) >= MIN_RUNTIME
                     for p in f["crew"].get("director", []))
        self.auteurs = {d for d, n in fc.items() if n >= 2}
        # documentaries are film-facing when made by an auteur whose fiction you've watched (Costa, Herzog, ...)
        watched_dirs = {p[0] for f in catalog.values() if f.get("media") == "movie" and f["id"] in watched_ids
                        and "Documentary" not in f["genres"] for p in f["crew"].get("director", [])}
        self.trusted_doc_dirs = self.auteurs & watched_dirs
        # watched films by director, for re-edit detection
        self.watched_by_dir: dict[int, list[dict]] = {}
        for f in catalog.values():
            if f.get("media") == "movie" and f["id"] in watched_ids:
                for p in f["crew"].get("director", []):
                    self.watched_by_dir.setdefault(p[0], []).append(f)

    def reason_excluded(self, f: dict, on_watchlist: bool = False) -> str | None:
        if f.get("media") != "movie" or f["id"] in self.watched or f.get("adult"):
            return "seen / not a film"
        dup = self._reedit_of(f)
        if dup:
            return f"re-edit of {dup}"
        kws = {k.lower() for k in f.get("keywords", [])}
        title = f.get("title") or ""
        rt = f.get("runtime") or 0
        if rt < MIN_RUNTIME:
            return "short or unknown runtime"
        from . import guide
        if guide.vouched(f):       # on your discovery guide
            return None
        if kws & STAGE_KW:
            return "filmed stage production"
        if kws & REEDIT_KW:
            return "re-edit / compilation"
        if f["genres"] == ["Music"]:
            return "music compilation"
        if rt >= 240 and (set(f.get("companies", [])) & BROADCASTERS or (f.get("vote_count") or 0) < 60):
            return "television (series compiled as one entry)"
        dirs = {p[0] for p in f["crew"].get("director", [])}
        if kws & TV_KW or TV_TITLE.search(title):
            return "television"
        if "TV Movie" in f["genres"] and not (dirs & self.auteurs and (f.get("runtime") or 0) >= 80):
            return "television"
        if kws & FORMAT_KW or title.lower().startswith(("the making of", "making of")):
            return "concert / special / making-of"
        if on_watchlist:          # your own saved films skip only the documentary and metadata rules
            return None
        if "Documentary" in f["genres"]:
            conventional = bool(kws & CONVENTIONAL_DOC_KW) or any(CONVENTIONAL_DOC_RX.search(k) for k in kws)
            art = bool(kws & ART_DOC_KW) and not conventional
            if "Music" in f["genres"] and not art:
                return "music documentary"
            if conventional:
                return "conventional documentary"
            if not (art or (dirs & self.trusted_doc_dirs and kws)):
                return "conventional documentary"
        if (f.get("vote_count") or 0) < MIN_VOTES:
            return "too little metadata"
        return None

    def _reedit_of(self, f: dict) -> str | None:
        bt = EDIT_WORDS.sub("", base_title(f.get("title"))).strip()
        if not bt:
            return None
        for p in f["crew"].get("director", []):
            for w in self.watched_by_dir.get(p[0], []):
                wt = base_title(w.get("title"))
                if not (wt == bt or (EDIT_WORDS.search(f.get("title") or "") and bt.startswith(wt))):
                    continue
                longer = (f.get("runtime") or 0) >= 1.4 * (w.get("runtime") or 999) and (f.get("runtime") or 0) >= 180
                if EDIT_WORDS.search(f.get("title") or "") or longer:
                    return w["title"]
        return None
