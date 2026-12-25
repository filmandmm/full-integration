"""The 16 taste territories from your directive, as plain, checkable rules over catalogue facts (genres, keywords,
language, pace register, budget, votes). They name what a film offers, measure how broad a slate is, and give
Discover rows a territory to explore. A film can sit in several. Rules, not guesses: nothing here invents attributes.
"""
from __future__ import annotations

import functools
import re

from . import nextup


def _kw(c):
    return {k.lower() for k in nextup._lit(c.get("keywords"), [])}


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


_STEMS = ("philosoph", "metaphys", "hallucinat", "spiritual", "unemploy", "existential")   # may run on: "philosophy"


@functools.lru_cache(maxsize=None)
def _rx(w: str):
    """A word's start-of-word pattern, and its end-of-word one (None where the word may run on)."""
    end = None if not w.isalpha() or w.endswith(_STEMS) else re.compile(re.escape(w) + r"(?![a-z])")
    return re.compile(r"(?<![a-z])" + re.escape(w)), end


def _has(kw, *words):
    """Whole-word match inside TMDB keywords ("band" must not match "husband"; "god" not "godfather")."""
    return any(start.search(k) and (end is None or end.search(k)) for k in kw for start, end in map(_rx, words))


T = [
    ("metaphysical", "Metaphysical and spiritual", lambda g, kw, reg, c: _has(kw, "existential", "spiritual", "philosoph", "metaphys", "afterlife", "god", "faith", "soul")),
    ("surreal", "Surreal and dreamlike", lambda g, kw, reg, c: _has(kw, "surreal", "dream", "nightmare", "hallucinat")),
    ("kinetic", "Kinetic and aggressive", lambda g, kw, reg, c: "Action" in g and reg > 1.6),
    ("highconcept", "High-concept commercial action", lambda g, kw, reg, c: bool({"Action", "Science Fiction"} & g) and (_num(c.get("budget")) >= 3e7 or _num(c.get("vote_count")) >= 3000)),
    ("studiothriller", "Adult studio thrillers", lambda g, kw, reg, c: "Thriller" in g and "Horror" not in g and (_num(c.get("budget")) >= 1.5e7 or _num(c.get("vote_count")) >= 1500)),
    ("urbancrime", "Urban crime", lambda g, kw, reg, c: "Crime" in g and _has(kw, "gang", "drug", "heist", "police", "street", "robbery", "hood", "dealer", "mafia")),
    ("spectacle", "Large-scale spectacle", lambda g, kw, reg, c: bool({"Adventure", "Science Fiction", "Fantasy", "History", "War"} & g) and _num(c.get("budget")) >= 8e7),
    ("workingclass", "Working-class realism", lambda g, kw, reg, c: "Drama" in g and _has(kw, "working class", "poverty", "blue collar", "unemploy", "factory", "council estate", "housing project")),
    ("drama", "Mainstream drama", lambda g, kw, reg, c: "Drama" in g and reg >= 0.4 and _num(c.get("vote_count")) >= 2000),
    ("occult", "Occult and supernatural horror", lambda g, kw, reg, c: "Horror" in g and _has(kw, "occult", "witch", "cult", "satan", "demon", "ritual", "possession", "pagan")),
    ("genrehorror", "Aggressive genre horror", lambda g, kw, reg, c: "Horror" in g and _has(kw, "gore", "slasher", "splatter", "home invasion", "brutal", "body horror", "torture")),
    ("comedy", "Absurd and personality comedy", lambda g, kw, reg, c: "Comedy" in g and "Horror" not in g),
    ("music", "Music-driven", lambda g, kw, reg, c: "Music" in g or _has(kw, "musician", "hip-hop", "hip hop", "rapper", "band", "rock and roll", "dance", "dj")),
    ("intlgenre", "International genre cinema", lambda g, kw, reg, c: c.get("lang") not in (None, "en") and bool({"Action", "Thriller", "Crime", "Horror", "Science Fiction", "Comedy"} & g) and reg > 0.8),
    ("sports", "Sports", lambda g, kw, reg, c: _has(kw, "sport", "boxing", "boxer", "football", "basketball", "baseball", "racing", "mma", "fighter")),
    ("romance", "Romance", lambda g, kw, reg, c: "Romance" in g),
    ("blackcinema", "Black cinema", lambda g, kw, reg, c: _has(kw, "african american", "black people", "blaxploitation", "hood film", "harlem", "civil rights")),
]
LABEL = {k: l for k, l, _ in T}
_cache: dict = {}


def of(tmdb_id: int) -> set[str]:
    if tmdb_id in _cache:
        return _cache[tmdb_id]
    c = nextup._cat().get(f"m{tmdb_id}") or {}
    g = set(nextup._lit(c.get("genres"), []))
    kw = _kw(c); reg = nextup.register(tmdb_id) or 0.0
    out = {k for k, _, f in T if c and f(g, kw, reg, c)}
    _cache[tmdb_id] = out
    return out


def coverage(ids) -> int:
    s = set()
    for i in ids:
        s |= of(int(i))
    return len(s)
