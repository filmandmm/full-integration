"""Older cinema (1910-1969), approached through what you already love.

For each classic, the bridge is a modern film you rated highly that is closest in themes and style (theme
space; no people). "Before you press play" notes come from hand-written film-history guidance, triggered
only by facts in the data (release year, country, genre, crowd keywords). Nothing is inferred about a
specific film beyond those facts, and colour/sound are stated as likely or certain accordingly.
"""
from __future__ import annotations

import math
from collections import Counter

import numpy as np
from scipy.stats import norm

from .analysis import film_ref

# ---- era / movement guidance (general film history, keyed on facts we have) ------------------------
MOVEMENTS = [
    # (key, test(year, countries, genres, keywords), title, note)
    ("silent", lambda y, c, g, k: y < 1928 or "silent film" in k, "Silent era",
     "No synchronised dialogue: the story is carried by images, faces and intertitles, with music doing the "
     "emotional work. Performances are broader by design, because the body had to say what voices couldn't. "
     "Watch it with a score on, give it ten minutes to recalibrate your eye, and notice how much it trusts you "
     "to read a face."),
    ("expressionism", lambda y, c, g, k: 1919 <= y <= 1933 and "DE" in c, "Weimar German cinema",
     "German films of the 1920s and early 30s often built inner states into the sets and light themselves: "
     "warped spaces, hard shadows, dread made visible. A lot of later horror and noir grows from here."),
    ("soviet", lambda y, c, g, k: 1924 <= y <= 1935 and ("SU" in c or "RU" in c), "Soviet montage",
     "Meaning comes from the collision of shots: editing as argument. Rhythm matters more than character; "
     "let the cutting carry you."),
    ("precode", lambda y, c, g, k: 1929 <= y <= 1934 and "US" in c, "Early sound Hollywood",
     "Made before strict censorship enforcement began in mid-1934, these can be franker about sex, crime and "
     "cynicism than films a few years later. Dialogue is quick and the pacing tighter than you might expect."),
    ("noir", lambda y, c, g, k: 1940 <= y <= 1959 and ("film noir" in k or ("Crime" in g and ("US" in c or "FR" in c))),
     "Noir and crime of the 40s and 50s",
     "Fatalism, moral compromise, people trapped by one bad decision, and lighting that makes shadows a "
     "character. The DNA of a lot of modern crime and neo-noir is right here."),
    ("hollywood", lambda y, c, g, k: 1935 <= y <= 1959 and "US" in c, "Studio-era Hollywood",
     "Studio films were built for clarity and momentum: classical continuity, stars with strong personas, "
     "scores that tell you what to feel. Meet that directness on its own terms and the craft shows."),
    ("neorealism", lambda y, c, g, k: 1943 <= y <= 1955 and "IT" in c, "Italian neorealism",
     "Postwar Italian films shot in real streets, often with non-professional actors, about ordinary people "
     "under pressure. Plain style, devastating cumulative effect."),
    ("japan", lambda y, c, g, k: 1946 <= y <= 1969 and "JP" in c, "Japan's golden age",
     "Patient framing, compositions held long enough to breathe, and emotion that builds through restraint. "
     "Much of what you may like in slow, contemplative modern cinema has roots here."),
    ("newwave", lambda y, c, g, k: 1958 <= y <= 1969 and "FR" in c, "French New Wave",
     "Young critics-turned-directors breaking the rules: jump cuts, location shooting, characters who talk "
     "about films, a loose, playful energy. Watch it as a mood more than a plot."),
    ("artcinema", lambda y, c, g, k: 1955 <= y <= 1969 and bool({"IT", "SE", "FR", "PL", "CZ", "HU"} & set(c)),
     "European art cinema of the late 50s and 60s",
     "Alienation, faith, memory and ambiguity, explored with long takes and open endings. If existential, "
     "slower films have worked for you, this is their source."),
]
GENRE_NOTES = {
    "Western": "Westerns of this era are often moral tales about law, violence and who gets to belong; the landscape is half the point.",
    "Musical": "Musicals use song as a release valve for emotion the characters can't speak; the numbers ARE the story.",
    "Horror": "Classic horror works through atmosphere and suggestion rather than shocks; let the mood do the work.",
    "Comedy": "Older comedy is fast and verbal; the rhythm of the dialogue is the joke.",
    "War": "War films of this period often carry the weight of a war the makers had lived through.",
}


def notes_for(f: dict, you: dict) -> list[str]:
    y = int(f["year"]) if f.get("year", "").isdigit() else 2000
    c, g = f.get("countries", []), f.get("genres", [])
    k = {kw.lower() for kw in f.get("keywords", [])}
    out = []
    for key, test, title, note in MOVEMENTS:
        if test(y, c, g, k):
            out.append(f"{title}: {note}")
            if key in ("silent", "precode", "noir", "neorealism", "newwave", "japan"):
                break
    for gname, note in GENRE_NOTES.items():
        if gname in g:
            out.append(note)
            break
    # form facts, stated with the right certainty
    if "black and white" in k:
        out.append("Black-and-white: watch how light and shadow do the work colour would. "
                   + (you["bw_note"] if you.get("bw_note") else ""))
    elif y < 1940:
        out.append("Almost certainly black-and-white, like nearly all films of its time.")
    rt = f.get("runtime") or 0
    if rt and rt <= 95:
        out.append(f"Only {rt} minutes: shorter than most of what you watch, an easy commitment.")
    elif rt >= 160:
        out.append(f"{rt} minutes: an evening, but long films have tended to work for you.")
    return out[:4]


def build(films: list[dict], y: np.ndarray, ts, pool: list[dict], pool_mu, pool_lo, pool_hi, rank_mu, evidence,
          b_now: float, effects: list[dict], k_total: int = 30) -> dict:
    # modern favourites: rated 4.5+ (or 4 if few), released 1985 or later
    modern = [(f, r) for f, r in zip(films, y) if (f.get("year") or "0")[:4].isdigit() and int(f["year"]) >= 1985]
    fav = [(f, r) for f, r in modern if r >= 4.5] or [(f, r) for f, r in modern if r >= 4.0]
    if not fav:
        return {"items": [], "note": "Rate a few modern favourites first."}
    Fv = np.vstack([ts.vec(f["id"]) for f, _ in fav])
    favw = np.array([r for _, r in fav])
    # your history with older films
    old = [(f, r) for f, r in zip(films, y) if (f.get("year") or "9999")[:4].isdigit() and int(f["year"]) < 1970]
    by_dec = Counter((f["year"][:3] + "0s") for f, _ in old)
    dec_avg = {d_: round(float(np.mean([r for f, r in old if f["year"][:3] + "0s" == d_])), 2) for d_ in by_dec}
    bw = next((e for e in effects if e["col"] == "concept:formal.black_and_white"), None)
    you = {"n_old": len(old), "avg_old": round(float(np.mean([r for _, r in old])), 2) if old else None,
           "by_decade": [{"d": d_, "n": by_dec[d_], "avg": dec_avg[d_]} for d_ in sorted(by_dec)],
           "bw_effect": bw["effect"] if bw else None,
           "bw_note": ("You've rated black-and-white films a little lower so far, so these were picked for "
                       "themes you already love.") if bw and bw["effect"] < -0.05 else "",
           "best_old": [film_ref(f, r) for f, r in sorted(old, key=lambda t: -t[1])[:8]]}

    idx = [j for j, f in enumerate(pool) if (f.get("year") or "")[:4].isdigit() and 1910 <= int(f["year"]) <= 1969]
    if not idx:
        return {"items": [], "you": you}
    T = np.vstack([ts.vec(pool[j]["id"]) for j in idx])
    S = T @ Fv.T                                            # classics x favourites
    best = S.argmax(axis=1)
    bridge = S.max(axis=1)
    mu = np.array([pool_mu[j] for j in idx]); rmu = np.array([rank_mu[j] for j in idx])
    lo = np.array([pool_lo[j] for j in idx]); hi = np.array([pool_hi[j] for j in idx])
    ev = np.array([evidence[j] for j in idx])
    votes = np.array([pool[j].get("vote_count") or 0 for j in idx], float)
    sig = np.maximum((mu - lo) / 1.2816, 0.15)
    p3 = 1 - norm.cdf((2.75 - mu) / sig)
    score = 0.7 * (rmu - b_now) + 1.1 * bridge + 0.08 * np.log1p(votes)
    score = np.where((ev >= 2) & (p3 >= 0.55), score, -np.inf)

    # pick with variety: one film per director, spread across decades
    order = np.argsort(-score)
    chosen, dirs, per_dec = [], set(), Counter()
    for k in order:
        if not np.isfinite(score[k]) or len(chosen) >= k_total:
            break
        f = pool[idx[k]]
        dset = {p[0] for p in f["crew"].get("director", [])}
        dec = f["year"][:3]
        if dset & dirs or per_dec[dec] >= max(3, k_total // 5):
            continue
        if any(float(T[k] @ T[c]) > 0.85 for c in chosen):
            continue
        chosen.append(k); dirs |= dset; per_dec[dec] += 1

    items = []
    for k in chosen:
        j = idx[k]; f = pool[j]
        order_f = np.argsort(-S[k])[:2]
        bridges = []
        for m in order_f:
            if S[k, m] < 0.2:
                continue
            fav_f, fav_r = fav[m]
            common = [t for t in ts.themes(fav_f, 8) if t in set(ts.themes(f, 10)) | {x.lower() for x in f["keywords"]}][:3]
            bridges.append({**film_ref(fav_f, fav_r), "s": round(float(S[k, m]), 2), "common": common})
        gateway = votes[k] >= 1500 and int(f["year"]) >= 1940
        items.append({**film_ref(f), "mu": round(float(mu[k]), 2), "lo": round(float(lo[k]), 2), "hi": round(float(hi[k]), 2),
                      "p3": round(float(p3[k]), 2), "decade": f["year"][:3] + "0s", "rt": f.get("runtime"),
                      "dir": [p[1] for p in f["crew"].get("director", [])][:1], "c": f["countries"][:2],
                      "g": f["genres"][:2], "themes": ts.themes(f, 4), "bridges": bridges,
                      "notes": notes_for(f, you), "path": "gateway" if gateway else "deeper"})
    items.sort(key=lambda it: (it["path"] != "gateway", -it["mu"]))
    return {"items": items, "you": you,
            "method": "Each pick is matched to the modern films you rated highest by shared themes and style "
                      "(never by people), then filtered for a decent chance you'll rate it 3★ or better. "
                      "'Start here' picks are widely seen sound-era films; 'Deeper cuts' ask a bit more of you."}
