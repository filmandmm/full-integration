"""Profile (who you are as a viewer) and the trait explorer (every theme/style/format you've rated)."""
from __future__ import annotations

import math
import re
from collections import Counter

import numpy as np

from . import lexicon
from .analysis import ASPECTS, film_ref
from .countries import country

TASTE_BLOCKS = ("concept_", "keywords", "genre", "origin")     # what a "trait" is (not people, not stats)


def trait_test(col: str):
    """Return a predicate f(film)->bool for a model column name, or None if it isn't a film trait."""
    if col.startswith("concept:"):
        lens, name = col[8:].split(".", 1)
        return lambda f: lexicon.score(f["keywords"], f["genres"])[(lens, name)] >= 0.5
    if col.startswith("kw:"):
        k = col[3:]
        return lambda f: k in {x.lower() for x in f["keywords"]}
    if col.startswith("genre:"):
        g = col[6:]
        return lambda f: g in f["genres"]
    if col.startswith("country:"):
        c = col[8:]
        return lambda f: c in f["countries"][:3]
    if col.startswith("lang:"):
        l_ = col[5:]
        return lambda f: f.get("lang") == l_
    return None


def _unseen(test, pool, pool_mu, k=6):
    idx = [j for j, p in enumerate(pool) if test(p)]
    idx.sort(key=lambda j: -pool_mu[j])
    out, dirs = [], set()
    for j in idx:
        d = {p[0] for p in pool[j]["crew"].get("director", [])}
        if d & dirs:
            continue
        dirs |= d
        out.append({**film_ref(pool[j]), "mu": round(float(pool_mu[j]), 2)})
        if len(out) == k:
            break
    return out


def build(films, y, rated, favorites_uris, effects, people, pool, pool_mu, b_now) -> dict:
    mean = float(np.mean(y))
    weight = lambda e: abs(e["effect"]) * math.sqrt(min(e["n"], 40))
    is_trait = lambda e: e["block"].startswith(TASTE_BLOCKS) and e["n"] >= 5

    defining = []
    for e in sorted([e for e in effects if is_trait(e) and e["status"] == "robust" and e["effect"] > 0], key=lambda e: -weight(e)):
        test = trait_test(e["col"])
        if not test:
            continue
        mine = sorted([(f, r) for f, r in zip(films, y) if test(f)], key=lambda t: -t[1])
        defining.append({"col": e["col"], "label": e["label"].split(": ", 1)[-1], "kind": e["block"].split("_")[0], "tier": e["tier"],
                         "effect": e["effect"], "ci": e["ci"], "n": e["n"], "avg": e["raw_mean_with"],
                         "films": [film_ref(f, r) for f, r in mine[:10]], "next": _unseen(test, pool, pool_mu, 4)})
        if len(defining) == 6:
            break
    aversions = []
    for e in sorted([e for e in effects if is_trait(e) and e["status"] == "robust" and e["effect"] < 0], key=lambda e: -weight(e)):
        test = trait_test(e["col"])
        if not test:
            continue
        mine = sorted([(f, r) for f, r in zip(films, y) if test(f)], key=lambda t: t[1])
        aversions.append({"col": e["col"], "label": e["label"].split(": ", 1)[-1], "tier": e["tier"], "effect": e["effect"], "n": e["n"],
                          "avg": e["raw_mean_with"], "films": [film_ref(f, r) for f, r in mine[:6]]})
        if len(aversions) == 4:
            break

    # canon: your Letterboxd favourites, then every 5-star film, most recent first
    uri_to_i = {u: i for i, u in enumerate(rated["uri"])}
    fav = [film_ref(films[uri_to_i[u]], y[uri_to_i[u]]) for u in favorites_uris if u in uri_to_i]
    fives = [film_ref(films[i], y[i]) for i in np.argsort(-np.arange(len(y))) if y[i] >= 5.0]
    trusted = [{"id": p["id"], "name": p["name"], "n": p["n"], "mean": p["mean"], "effect": p["effect"], "films": p["films"][:6]}
               for p in people.get("director", []) if p["n"] >= 3][:6]

    # your own words: the warmest sentences from reviews of films you loved
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    sia = SentimentIntensityAnalyzer()
    quotes = []
    for i in np.where(y >= 4.5)[0]:
        text = rated["review"].iloc[i]
        if not isinstance(text, str) or len(text) < 40:
            continue
        for s in re.split(r"(?<=[.!?])\s+", text.replace("\n", " ")):
            if 40 <= len(s) <= 240 and any(re.search(rx, s, re.I) for rx in ASPECTS.values()):
                c = sia.polarity_scores(s)["compound"]
                if c >= 0.6:
                    quotes.append((c, s, i))
    quotes.sort(key=lambda t: -t[0])
    seen, words = set(), []
    for c, s, i in quotes:
        if i in seen:
            continue
        seen.add(i)
        words.append({"q": s, **film_ref(films[i], y[i])})
        if len(words) == 6:
            break

    dec = Counter((f.get("year") or "")[:3] + "0s" for f in films if f.get("year"))
    countries = Counter(country(c) for f in films for c in f["countries"][:1] if c != "US")
    stats = {"n": int(len(y)), "avg": round(mean, 2), "fives": int((y >= 5).sum()),
             "share4": round(float((y >= 4).mean()), 2), "top_decade": dec.most_common(1)[0][0] if dec else None,
             "top_countries": [c for c, _ in countries.most_common(4)]}
    return {"stats": stats, "defining": defining, "aversions": aversions, "favorites": fav, "fives": fives[:30],
            "trusted": trusted, "words": words}


def traits(films, y, effects, pool, pool_mu, max_keywords: int = 80) -> list[dict]:
    """Every theme/style/format/genre/country/era you've rated, with your record and what to watch next."""
    mean = float(np.mean(y))
    eff = {e["col"]: e for e in effects}
    rows = []

    def add(col, kind, label, test, tier):
        idx = [i for i, f in enumerate(films) if test(f)]
        if len(idx) < 4:
            return
        r = y[idx]
        order = sorted(idx, key=lambda i: -y[i])
        e = eff.get(col)
        rows.append({"col": col, "kind": kind, "label": label, "tier": tier, "n": len(idx),
                     "avg": round(float(r.mean()), 2), "diff": round(float(r.mean() - mean), 2),
                     "effect": e["effect"] if e else None, "status": e["status"] if e else None,
                     "best": [film_ref(films[i], y[i]) for i in order[:10]],
                     "worst": [film_ref(films[i], y[i]) for i in order[::-1][:4] if y[i] <= mean - 0.5],
                     "next": _unseen(test, pool, pool_mu, 6)})

    for (lens, name) in lexicon.concept_names():
        add(f"concept:{lens}.{name}", {"formal": "Form", "atmosphere": "Atmosphere", "thematic": "Theme",
                                       "intensity": "Intensity"}[lens], name.replace("_", " ").capitalize(),
            trait_test(f"concept:{lens}.{name}"), "T2d")
    for g in sorted({g for f in films for g in f["genres"]}):
        add(f"genre:{g}", "Genre", g, trait_test(f"genre:{g}"), "T2")
    for c, _ in Counter(c for f in films for c in f["countries"][:1]).most_common(16):
        add(f"country:{c}", "Country", country(c), trait_test(f"country:{c}"), "T1")
    for d in sorted({(f.get("year") or "")[:3] for f in films if f.get("year")}):
        add(f"decade:{d}", "Era", f"{d}0s", (lambda dd: lambda f: (f.get("year") or "")[:3] == dd)(d), "T1")
    kw = Counter(k.lower() for f in films for k in set(f["keywords"]))
    generic = {"duringcreditsstinger", "aftercreditsstinger", "woman director", "based on novel or book", "sequel", "remake"}
    for k, n_ in kw.most_common(400):
        if k in generic or n_ < 8 or "," in k:
            continue
        add(f"kw:{k}", "Keyword", k, trait_test(f"kw:{k}"), "T2")
        if sum(r["kind"] == "Keyword" for r in rows) >= max_keywords:
            break
    rows.sort(key=lambda r: -r["diff"])
    return rows
