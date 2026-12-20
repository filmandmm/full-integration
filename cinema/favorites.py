"""Favorites: who you rate most and least, how they compare with their peers, your all-time list, and
the films you gave the most stars.

Everything here describes what you have already rated (provenance T0 "yours" plus T1 facts). Nothing is
fed back into the prediction model, so these rankings can't leak into validation.

Ranking people
--------------
For each person with at least MIN_N rated films in a role:

* average   : your plain mean rating of their films.
* shrunk    : (sum + K * M) / (n + K), with M your overall mean and K = 3. Pulls a small filmography toward
              your norm, so four lucky films can't outrank twelve great ones.
* score     : shrunk − 0.5 · se, where se = their spread / sqrt(n + K), and their spread is their own SD
              shrunk toward everyone's pooled SD (weight K) so a few films can't fake steadiness. Inconsistency is penalised:
              of two people with the same average, the steadier one ranks higher. The bottom list uses
              shrunk + 0.5 · se, so the person needs to be reliably poor to rank as disliked.
* vs usual  : mean of (rating − your running average when you watched it). Corrects for periods when
              you rated everything higher or lower.
* vs crowd  : mean of (rating − what the crowd's opinion of that film implies for you). The implied rating
              comes from a linear fit of your ratings on TMDB's average and vote count. Positive means
              you like their films more than their reputation predicts.
* vs model  : the ridge model's coefficient for this person, holding genre, era, other crew and cast
              fixed, with a bootstrap 90% interval (directors, cinematographers, composers and editors
              only; actors aren't separate model features).
* peers     : percentile and z-score of the score among everyone in the same role with MIN_N+ films.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

import numpy as np
import pandas as pd

from .countries import NAMES as COUNTRY

MIN_N = 4
K = 3.0
ROLES = {"director": ("Directors", "director"), "cast": ("Actors", "actor"), "composer": ("Composers", "composer"),
         "dop": ("Cinematographers", "cinematographer"), "editor": ("Editors", "editor")}
CAST_DEPTH = 8          # billed cast considered (TMDB order); deeper credits are mostly cameos


def _people(f: dict, role: str) -> list:
    return f["cast"][:CAST_DEPTH] if role == "cast" else f["crew"].get(role, [])


def _spearman(a, b) -> float | None:
    a, b = np.asarray(a, float), np.asarray(b, float)
    if len(a) < 5 or np.std(a) == 0 or np.std(b) == 0:
        return None
    ra, rb = pd.Series(a).rank().to_numpy(), pd.Series(b).rank().to_numpy()
    return float(np.corrcoef(ra, rb)[0, 1])


def _stars(x: float) -> str:
    return f"{x:.1f}★"


def _signed(x: float, d: int = 2) -> str:
    return ("+" if x > 0 else "−" if x < 0 else "±") + f"{abs(x):.{d}f}"


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _quote(text) -> str | None:
    if not isinstance(text, str) or len(text.strip()) < 25:
        return None
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    if len(t) <= 220:
        return t
    cut = t[:220]
    return cut[: max(cut.rfind(". "), cut.rfind("! "), 120) + 1].strip() + "…"


def person_tables(films, y, rated: pd.DataFrame, base, crowd_pred, people_rows: dict, lists_pos: dict,
                  pantheon_ids: set[int]) -> dict:
    M = float(y.mean())
    resid_base = y - base
    resid_crowd = y - crowd_pred
    years = np.array([float(f.get("year") or "nan") if str(f.get("year") or "").isdigit() else np.nan for f in films])
    crowd = np.array([f.get("vote_avg") or np.nan for f in films], float)
    views = rated["n_views"].fillna(1).astype(int).to_numpy()
    reviews = rated["review"].tolist()
    watch_order = np.arange(len(y))           # rated is sorted by view date
    keys = rated["key"].tolist()
    out = {}
    for role, (label, noun) in ROLES.items():
        idx: dict[int, list[int]] = defaultdict(list)
        names: dict[int, str] = {}
        for i, f in enumerate(films):
            for pid, nm in _people(f, role):
                if i not in idx[pid]:
                    idx[pid].append(i)
                    names[pid] = nm
        adjusted = {r["id"]: r.get("adjusted") for r in people_rows.get(role, []) if r.get("adjusted")}
        # pooled within-person spread, so se is comparable across people
        groups = [y[ix] for ix in idx.values() if len(ix) >= MIN_N]
        if not groups:
            out[role] = {"label": label, "rows": []}
            continue
        pooled_sd = float(np.sqrt(np.mean([np.var(g, ddof=1) for g in groups])))
        rows = []
        for pid, ix in idx.items():
            n = len(ix)
            if n < MIN_N:
                continue
            ix = np.array(ix)
            r = y[ix]
            shrunk = (r.sum() + K * M) / (n + K)
            # the person's own spread, shrunk toward the pooled spread when there are few films
            own_var = float(r.var(ddof=1)) if n > 1 else pooled_sd ** 2
            spread = math.sqrt(((n - 1) * own_var + K * pooled_sd ** 2) / (n - 1 + K))
            se = spread / math.sqrt(n + K)
            # collaborators: for actors the directors they worked with; for crew the directors; for directors, actors
            co_role = "cast" if role == "director" else "director"
            co = Counter()
            co_sum = defaultdict(float)
            for i in ix:
                for cid, cnm in _people(films[i], co_role):
                    if cid == pid:
                        continue
                    co[(cid, cnm)] += 1
                    co_sum[(cid, cnm)] += y[i]
            partners = [{"name": k[1], "n": c, "avg": round(co_sum[k] / c, 2)} for k, c in co.most_common(6) if c >= 2][:3]
            order = ix[np.argsort(-r, kind="stable")]
            best, worst = order[0], order[-1]
            in_lists = sorted({nm for i in ix for nm, pos in lists_pos.get(keys[i], {}).items()})
            rows.append({
                "id": int(pid), "name": names[pid], "n": int(n),
                "mean": round(float(r.mean()), 3), "median": float(np.median(r)), "sd": round(float(r.std(ddof=1)), 3),
                "shrunk": round(float(shrunk), 3), "score": round(float(shrunk - 0.5 * se), 3),
                "score_low": round(float(shrunk + 0.5 * se), 3),
                "hit4": round(float((r >= 4).mean()), 3), "fives": int((r >= 5).sum()), "miss": round(float((r <= 2.5).mean()), 3),
                "lowest": float(r.min()), "highest": float(r.max()),
                "vs_usual": round(float(resid_base[ix].mean()), 3), "vs_crowd": round(float(resid_crowd[ix].mean()), 3),
                "crowd_avg": round(float(np.nanmean(crowd[ix])), 2) if np.isfinite(crowd[ix]).any() else None,
                "adjusted": adjusted.get(pid), "pantheon": role == "director" and pid in pantheon_ids,
                "arc_release": _spearman(years[ix][np.isfinite(years[ix])], r[np.isfinite(years[ix])]) if np.isfinite(years[ix]).sum() >= 5 else None,
                "arc_watch": _spearman(watch_order[ix], r),
                "agree_crowd": _spearman(crowd[ix][np.isfinite(crowd[ix])], r[np.isfinite(crowd[ix])]) if np.isfinite(crowd[ix]).sum() >= 5 else None,
                "views": int(views[ix].sum()), "rewatched": int((views[ix] > 1).sum()),
                "best": int(films[best]["id"]), "worst": int(films[worst]["id"]),
                "quote": next(({"id": int(films[i]["id"]), "q": q} for i in order[:3] if (q := _quote(reviews[i]))), None),
                "partners": partners, "lists": in_lists[:4],
                "films": [[int(films[i]["id"]), float(y[i])] for i in order],
            })
        if not rows:
            out[role] = {"label": label, "rows": []}
            continue
        scores = np.array([r["score"] for r in rows])
        mu_s, sd_s = float(scores.mean()), float(scores.std()) or 1.0
        means = np.array([r["mean"] for r in rows])
        for r in rows:
            r["pct"] = round(float((scores < r["score"]).mean()), 3)
            r["z"] = round((r["score"] - mu_s) / sd_s, 2)
        top = sorted(rows, key=lambda r: (-r["score"], -r["n"]))
        for k, r in enumerate(top):
            r["rank"] = k + 1
        bottom_order = sorted(rows, key=lambda r: (r["score_low"], -r["n"]))
        for k, r in enumerate(bottom_order):
            r["rank_low"] = k + 1
        for r in rows:
            r["why"] = _rationale(r, noun, len(rows), M, means)
            for k in ("arc_release", "arc_watch", "agree_crowd"):
                if r[k] is not None:
                    r[k] = round(r[k], 2)
        keep = {r["id"] for r in top[:40]} | {r["id"] for r in bottom_order[:30]}
        slim = ("id", "name", "n", "mean", "sd", "score", "score_low", "rank", "rank_low", "pct", "z", "hit4", "vs_crowd", "pantheon")
        top = [r if r["id"] in keep else {k: r[k] for k in slim} for r in top]
        out[role] = {
            "label": label, "noun": noun, "n_people": len(rows), "pooled_sd": round(pooled_sd, 3),
            "peer_mean": round(float(means.mean()), 3), "peer_sd": round(float(means.std()), 3),
            "rows": top,
            "bottom": [r["id"] for r in bottom_order[:30]],
        }
    return {"min_n": MIN_N, "k": K, "your_mean": round(M, 3), "roles": out}


def _rationale(r: dict, noun: str, n_peers: int, M: float, peer_means: np.ndarray) -> list[str]:
    out = []
    n, m = r["n"], r["mean"]
    top_share = 1 - r["pct"]
    if r["rank"] == 1:
        out.append(f"Your highest-ranked {noun} of the {n_peers} with four or more rated films ({r['z']:.1f} SD above the {noun} average).")
    elif r["pct"] >= 0.5:
        out.append(f"{_ordinal(r['rank'])} of {n_peers} {noun}s with four or more rated films: "
                   f"above {math.floor(r['pct'] * 100)}% of them ({r['z']:.1f} SD above the {noun} average).")
    elif r["rank_low"] == 1:
        out.append(f"Your lowest-ranked {noun} of the {n_peers} with four or more rated films ({abs(r['z']):.1f} SD below the {noun} average).")
    else:
        out.append(f"{_ordinal(r['rank_low'])} from the bottom of {n_peers} {noun}s with four or more rated films: "
                   f"below {math.floor(top_share * 100)}% of them ({abs(r['z']):.1f} SD below the {noun} average).")
    out.append(f"{n} films at an average of {_stars(m)} against your overall {_stars(M)}. "
               f"Allowing for how many films there are and how consistent they were, that's a confidence-adjusted {_stars(r['score'] if r['pct'] >= .5 else r['score_low'])}.")
    if r["sd"] <= 0.45:
        cons = f"Remarkably steady: every film between {_stars(r['lowest'])} and {_stars(r['highest'])}."
    elif r["sd"] >= 1.1:
        cons = f"Erratic: films range from {_stars(r['lowest'])} to {_stars(r['highest'])}."
    else:
        cons = f"Spread of ±{r['sd']:.1f}★ ({_stars(r['lowest'])}–{_stars(r['highest'])})."
    out.append(f"{cons} {round(r['hit4'] * 100)}% at 4★ or higher, {r['fives']} at five stars, {round(r['miss'] * 100)}% at 2.5★ or lower.")
    usual, crowd = r["vs_usual"], r["vs_crowd"]
    out.append(f"{_signed(usual)}★ against your running average when you watched each one, and {_signed(crowd)}★ against what "
               f"their films' crowd reputation (TMDB {r['crowd_avg'] if r['crowd_avg'] is not None else '–'}/10) predicts you'd give. "
               + ("You value them well beyond their reputation." if crowd >= 0.4 else
                  "You rate them below their reputation." if crowd <= -0.4 else
                  "Your view roughly matches their reputation."))
    if r.get("adjusted"):
        a, lo, hi = r["adjusted"]
        if abs(a) >= 0.05:
            sure = "a reliable" if (lo > 0 or hi < 0) else "a tentative"
            out.append(f"Holding genre, era, themes, other crew and cast fixed, their name alone is worth {_signed(a)}★ in the model "
                       f"(90% interval {_signed(lo)} to {_signed(hi)}): {sure} {'lift' if a > 0 else 'drag'} in its own right.")
        else:
            out.append("Holding genre, era, themes and the rest of the crew fixed, their name adds little on its own: "
                       "their films land where they do mostly through the kind of films they are and who else made them.")
    if r.get("arc_release") is not None and abs(r["arc_release"]) >= 0.4:
        out.append(f"You prefer their {'later' if r['arc_release'] > 0 else 'earlier'} work (rank correlation between release year and your rating {r['arc_release']:+.2f}).")
    if r.get("arc_watch") is not None and abs(r["arc_watch"]) >= 0.4:
        out.append(f"Your ratings of them have been {'rising' if r['arc_watch'] > 0 else 'falling'} over the time you've watched them ({r['arc_watch']:+.2f}).")
    if r.get("agree_crowd") is not None:
        a = r["agree_crowd"]
        out.append("You and the crowd agree on which of their films are best." if a >= 0.5 else
                   "You and the crowd disagree on which of their films are best." if a <= -0.1 else
                   f"Only loose agreement with the crowd on which of theirs is best ({a:+.2f}).")
    if r["rewatched"]:
        out.append(f"You've rewatched {r['rewatched']} of their films ({r['views']} viewings in all).")
    if r["partners"]:
        p = r["partners"][0]
        out.append(f"Most often with {p['name']} ({p['n']} films together, {_stars(p['avg'])} average).")
    if r["lists"]:
        out.append("On your lists: " + ", ".join(r["lists"]) + ".")
    return out


# ------------------------------------------------------------------ your all-time list + star halls
def _find_list(lists: list[dict], patterns: list[str]) -> dict | None:
    for pat in patterns:
        for L in lists:
            if re.search(pat, L.get("title") or "", re.I):
                return L
    return None


def list_positions(lists: list[dict]) -> tuple[dict, dict | None, dict | None]:
    """key -> {list title: position} for the all-time lists; also the top-25 and top-100 list objects."""
    t25 = _find_list(lists, [r"all[\s-]*time\s+top\s*25\b", r"\btop\s*25\b"])
    t100 = _find_list(lists, [r"all[\s-]*time\s+top\s*100\b", r"\btop\s*100\b"])
    pos: dict[str, dict] = defaultdict(dict)
    for L in (t25, t100):
        if L:
            for it in L["items"]:
                if it.get("position") is not None:
                    pos[it["key"]][L["title"]] = int(it["position"])
    return pos, t25, t100


def _traits(f: dict) -> list[str]:
    out = [f"genre: {g}" for g in f.get("genres", [])]
    out += [f"country: {COUNTRY.get(c, c)}" for c in f.get("countries", [])[:2]]
    y = str(f.get("year") or "")
    if y.isdigit():
        out.append(f"decade: {y[:3]}0s")
    rt = f.get("runtime") or 0
    if rt >= 150:
        out.append("runtime: 150+ min")
    elif rt and rt < 95:
        out.append("runtime: under 95 min")
    out += [f"theme: {k}" for k in f.get("keywords", [])[:12]]
    return out


def chart_and_halls(films, y, rated: pd.DataFrame, oof, lists: list[dict], pantheon_ids: set[int]) -> dict:
    from .analysis import log_odds
    pos, t25, t100 = list_positions(lists)
    by_key = {k: i for i, k in enumerate(rated["key"])}
    dates = rated["view_date"].dt.strftime("%Y-%m-%d").tolist()
    views = rated["n_views"].fillna(1).astype(int).to_numpy()
    reviews = rated["review"].tolist()

    def card(i, extra=None):
        f = films[i]
        d = {"id": int(f["id"]), "t": f["title"], "y": f.get("year"), "p": f.get("poster"), "r": float(y[i]),
             "d": dates[i], "nv": int(views[i]), "oof": round(float(oof[i]), 2),
             "dir": [p[1] for p in f["crew"].get("director", [])][:2], "rt": f.get("runtime"),
             "c": [COUNTRY.get(c, c) for c in f.get("countries", [])[:2]], "crowd": f.get("vote_avg")}
        if extra:
            d.update(extra)
        return d

    chart = None
    if t25:
        items, missing = [], []
        for it in sorted(t25["items"], key=lambda x: x["position"]):
            i = by_key.get(it["key"])
            if i is None:
                missing.append({"pos": it["position"], "t": it.get("name"), "y": it.get("year")})
                continue
            q = _quote(reviews[i])
            items.append(card(i, {"pos": int(it["position"]), "q": q, "_i": i,
                                   "pan": any(p[0] in pantheon_ids for p in films[i]["crew"].get("director", []))}))
        if items:
            r = np.array([x["r"] for x in items])
            ps = np.array([x["pos"] for x in items])
            crowd = np.array([x["crowd"] or np.nan for x in items], float)
            dec = Counter(f"{str(x['y'])[:3]}0s" for x in items if str(x["y"]).isdigit())
            ctry = Counter(c for x in items for c in x["c"])
            dirs = Counter(d for x in items for d in x["dir"])
            genres = Counter(g for x in items for g in films[x.pop("_i")].get("genres", []))
            listed_ids = {x["id"] for x in items}
            m = re.search(r"as of ([A-Za-z]+ \d{1,2}(?:st|nd|rd|th)?,? \d{4})", t25.get("description") or "")
            since = None
            if m:
                try:
                    since = pd.to_datetime(re.sub(r"(st|nd|rd|th)", "", m.group(1)))
                except (ValueError, TypeError):
                    since = None
            newer = [card(i) for i in range(len(films))
                     if y[i] >= 5 and (films[i].get("runtime") or 0) >= 60 and films[i]["id"] not in listed_ids and since is not None
                     and rated["view_date"].iloc[i] > since]
            chart = {
                "title": t25["title"], "url": t25.get("url"), "as_of": t25.get("description") or "",
                "items": items, "missing": missing,
                "stats": {
                    "avg_rating": round(float(r.mean()), 2), "fives": int((r >= 5).sum()),
                    "avg_year": int(np.mean([int(x["y"]) for x in items if str(x["y"]).isdigit()])),
                    "avg_runtime": int(np.mean([x["rt"] for x in items if x["rt"]])) if any(x["rt"] for x in items) else None,
                    "crowd_avg": round(float(np.nanmean(crowd)), 2),
                    "decades": dec.most_common(), "countries": ctry.most_common(6),
                    "repeat_directors": [[d, c] for d, c in dirs.most_common() if c >= 2],
                    "genres": genres.most_common(6),
                    "pantheon": sum(x["pan"] for x in items),
                    "rewatched": sum(x["nv"] > 1 for x in items),
                    "position_vs_rating": _spearman(ps, -r),
                    "position_vs_crowd": _spearman(ps[np.isfinite(crowd)], -crowd[np.isfinite(crowd)]),
                    "model_surprise": sorted(({"id": x["id"], "t": x["t"], "gap": round(x["r"] - x["oof"], 2)} for x in items),
                                             key=lambda z: -z["gap"])[:3],
                },
                "since": [x for x in sorted(newer, key=lambda z: z["d"], reverse=True)][:12],
            }

    # star halls: 5, 4.5, 4
    order_key = lambda i: (pos.get(rated["key"].iloc[i], {}).get(t25["title"] if t25 else "", 999),
                           pos.get(rated["key"].iloc[i], {}).get(t100["title"] if t100 else "", 999),
                           -views[i], dates[i])
    halls = []
    hall_ids = {}
    for star in (5.0, 4.5, 4.0):
        ix = [i for i in range(len(y)) if y[i] == star]
        ix.sort(key=order_key)
        hall_ids[star] = ix
        dirs = Counter(d for i in ix for d in [p[1] for p in films[i]["crew"].get("director", [])][:1])
        dec = Counter(f"{str(films[i].get('year'))[:3]}0s" for i in ix if str(films[i].get("year") or "").isdigit())
        ctry = Counter(COUNTRY.get(c, c) for i in ix for c in films[i].get("countries", [])[:1])
        halls.append({
            "star": star, "n": len(ix), "share": round(len(ix) / len(y), 3),
            "ids": [int(films[i]["id"]) for i in ix],
            "rank25": {int(films[i]["id"]): pos[rated["key"].iloc[i]].get(t25["title"]) for i in ix
                       if t25 and t25["title"] in pos.get(rated["key"].iloc[i], {})},
            "rank100": {int(films[i]["id"]): pos[rated["key"].iloc[i]].get(t100["title"]) for i in ix
                        if t100 and t100["title"] in pos.get(rated["key"].iloc[i], {})},
            "directors": [[d, c] for d, c in dirs.most_common(8) if c >= 2],
            "decades": sorted(dec.items()), "countries": ctry.most_common(6),
            "rewatched": int(sum(views[i] > 1 for i in ix)),
            "avg_runtime": int(np.mean([films[i]["runtime"] for i in ix if films[i].get("runtime")])) if ix else None,
            "crowd_avg": round(float(np.nanmean([films[i].get("vote_avg") or np.nan for i in ix])), 2) if ix else None,
            "pantheon": int(sum(any(p[0] in pantheon_ids for p in films[i]["crew"].get("director", [])) for i in ix)),
            "by_year": sorted(Counter(dates[i][:4] for i in ix).items()),
        })
    # what separates a five from a four: traits over-represented in 5★ vs 4–4.5★ (log-odds, Haldane-corrected)
    five, near = hall_ids[5.0], hall_ids[4.5] + hall_ids[4.0]
    sep = []
    if len(five) >= 10 and len(near) >= 10:
        cf, cn = Counter(), Counter()
        for i in five:
            cf.update(set(_traits(films[i])))
        for i in near:
            cn.update(set(_traits(films[i])))
        for t in set(cf) | set(cn):
            a, b = cf[t], cn[t]
            if a + b < 8:
                continue
            lor, se = log_odds(a, len(five), b, len(near))
            if abs(lor) >= 1.645 * se:
                sep.append({"t": t, "five": round(a / len(five), 3), "near": round(b / len(near), 3), "lor": round(float(lor), 2)})
        sep.sort(key=lambda s: -s["lor"])
    return {"chart": chart, "halls": halls, "five_vs_four": {"up": [s for s in sep if s["lor"] > 0][:10],
                                                             "down": [s for s in sep if s["lor"] < 0][-8:][::-1]},
            "positions": {"t25": t25["title"] if t25 else None, "t100": t100["title"] if t100 else None}}


def build(films, y, rated: pd.DataFrame, base, oof, people_rows: dict, lists: list[dict], pantheon_ids: set[int]) -> dict:
    from sklearn.linear_model import LinearRegression
    crowd_X = np.array([[f.get("vote_avg") or 6.5, np.log1p(f.get("vote_count") or 0)] for f in films])
    Xc = np.column_stack([crowd_X, base])
    crowd_pred = LinearRegression().fit(Xc, y).predict(Xc)
    pos, _, _ = list_positions(lists)
    people = person_tables(films, y, rated, base, crowd_pred, people_rows, pos, pantheon_ids)
    return {**people, **chart_and_halls(films, y, rated, oof, lists, pantheon_ids),
            "method": ("Ranked by a confidence-adjusted average: your mean rating of their films, pulled toward your overall "
                       f"mean as if you'd also rated {int(K)} average films by them, minus half a standard error so steadier "
                       "filmographies rank above erratic ones. Only people with four or more rated films are ranked. "
                       "'vs usual' compares each rating with your running average at the time; 'vs crowd' with what the "
                       "film's TMDB reputation predicts for you; 'model' is the person's own effect holding everything else fixed.")}
