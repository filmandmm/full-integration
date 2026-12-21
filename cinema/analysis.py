"""Interpretable taste analysis on top of the fitted models.

Wording rule: effects are *associations conditional on the other features in the model*, never causes.
Every effect has a bootstrap 90% interval and is labelled:
  robust      — interval excludes zero
  suggestive  — |effect| >= 0.08 stars but interval includes zero  (=> becomes a testable hypothesis)
"""
from __future__ import annotations

import re

import numpy as np
import pandas as pd
import scipy.sparse as sp
from sklearn.linear_model import Ridge

from . import lexicon
from .features import Col, block_slices
from .models import ShrunkGroupMean

SKIP_EFFECT_BLOCKS = {"time"}


def topic_labels(fs, n_terms: int = 4) -> dict[int, str]:
    terms = np.array(fs.tfidf.get_feature_names_out())
    out = {}
    for i, comp in enumerate(fs.svd.components_):
        out[i] = ", ".join(terms[np.argsort(-comp)[:n_terms]])
    return out


def film_ref(f: dict, rating: float | None = None) -> dict:
    d = {"id": f["id"], "t": f["title"], "y": f.get("year", ""), "p": f.get("poster")}
    if rating is not None:
        d["r"] = float(rating)
    return d


def lens_effects(cols: list[Col], coef: np.ndarray, boot: np.ndarray, X: sp.csr_matrix, y: np.ndarray,
                 films: list[dict], fs) -> list[dict]:
    Xc = X.tocsc()
    tl = topic_labels(fs)
    lo, hi = np.quantile(boot, [0.05, 0.95], axis=0)
    out = []
    for j, c in enumerate(cols):
        if c.block in SKIP_EFFECT_BLOCKS:
            continue
        x = Xc[:, j].toarray().ravel()
        binary = set(np.unique(x)) <= {0.0, 1.0}
        dense_std = c.block in ("consensus", "era", "text") or c.name in ("runtime",)
        if dense_std:
            act = 1.0
            present = x > 0.5
        else:
            nz = x[x > 0]
            act = float(nz.mean()) if len(nz) else 0.0
            present = x > (0.3 if not binary else 0.5)
        n = int(present.sum())
        if n < 3:
            continue
        eff, elo, ehi = coef[j] * act, lo[j] * act, hi[j] * act
        status = "robust" if (elo > 0 or ehi < 0) else ("suggestive" if abs(eff) >= 0.08 else "weak")
        label = c.label
        if c.block == "text":
            label = f"Synopsis theme: {tl[int(c.name.split('_')[1])]}"
        idx = np.where(present)[0]
        srt = idx[np.argsort(-y[idx])]
        out.append({
            "col": c.name, "label": label, "lens": c.lens, "block": c.block, "tier": c.tier,
            "effect": round(float(eff), 3), "ci": [round(float(elo), 3), round(float(ehi), 3)],
            "status": status, "n": n, "unit": "per SD" if dense_std else "when present",
            "raw_mean_with": round(float(y[present].mean()), 2), "raw_mean_without": round(float(y[~present].mean()), 2),
            "top": [film_ref(films[i], y[i]) for i in srt[:4]],
            "bottom": [film_ref(films[i], y[i]) for i in srt[::-1][:3]],
        })
    return out


def lens_summary(effects: list[dict], ablation: dict | None) -> dict:
    lenses = {}
    for e in effects:
        lenses.setdefault(e["lens"], []).append(e)
    out = {}
    for lens, es in lenses.items():
        es_sorted = sorted(es, key=lambda e: -e["effect"])
        out[lens] = {
            "positive": [e for e in es_sorted if e["effect"] > 0 and e["status"] != "weak"][:12],
            "negative": [e for e in es_sorted[::-1] if e["effect"] < 0 and e["status"] != "weak"][:12],
            "n_robust": sum(e["status"] == "robust" for e in es),
        }
    out["_ablation"] = ablation
    return out


def people_table(films: list[dict], y: np.ndarray, base: np.ndarray, role: str, min_n: int = 2,
                 cols: list[Col] | None = None, coef: np.ndarray | None = None, boot: np.ndarray | None = None) -> list[dict]:
    getter = (lambda f: f["cast"][:5]) if role == "cast" else (lambda f: f["crew"].get(role, []))
    groups = [[p[0] for p in getter(f)] for f in films]
    eb = ShrunkGroupMean().fit(groups, y - base)
    names, film_idx = {}, {}
    for i, f in enumerate(films):
        for pid, nm in getter(f):
            names[pid] = nm
            film_idx.setdefault(pid, []).append(i)
    adj = {}
    if cols is not None:
        lo, hi = np.quantile(boot, [0.05, 0.95], axis=0)
        for j, c in enumerate(cols):
            if c.name.startswith(f"{role}:"):
                adj[int(c.name.split(":")[1])] = (float(coef[j]), float(lo[j]), float(hi[j]))
    rows = []
    for pid, (eff, sd, n, raw) in eb.effects.items():
        if n < min_n:
            continue
        idx = sorted(film_idx[pid], key=lambda i: -y[i])
        rows.append({
            "id": int(pid), "name": names[pid], "n": n, "mean": round(float(np.mean(y[idx])), 2),
            "effect": round(eff, 3), "ci": [round(eff - 1.645 * sd, 3), round(eff + 1.645 * sd, 3)],
            "adjusted": [round(v, 3) for v in adj[pid]] if pid in adj else None,
            "films": [film_ref(films[i], y[i]) for i in idx],
        })
    rows.sort(key=lambda r: -r["effect"])
    return rows


def drift_analysis(dates: pd.Series, y: np.ndarray, time_contrib: np.ndarray, films_df: pd.DataFrame) -> dict:
    df = pd.DataFrame({"d": pd.to_datetime(dates.values), "y": y, "t": time_contrib})
    df["q"] = df["d"].dt.to_period("Q").astype(str)
    g = df.groupby("q").agg(raw=("y", "mean"), adjusted=("t", "mean"), n=("y", "size")).reset_index()
    g = g[g["n"] >= 10]
    g["adjusted"] = g["adjusted"] - g["adjusted"].iloc[0] + g["raw"].iloc[0] if len(g) else g["adjusted"]
    ch = films_df.dropna(subset=["diary_last_rating", "rating"])
    ch = ch[ch["diary_last_rating"] != ch["rating"]]
    rewatch = films_df[(films_df["n_views"] > 1) & films_df["diary_first_rating"].notna()]
    rw = rewatch[rewatch["diary_first_rating"] != rewatch["diary_last_rating"]]
    return {
        "quarters": g.round(3).to_dict("records"),
        "note": ("'raw' is your average rating per quarter of viewing. 'adjusted' is the model's drift term: "
                 "the change in rating holding film characteristics fixed. If raw falls faster than adjusted, "
                 "part of the decline comes from which films you chose, not stricter standards."),
        "rerated": {"n": int(len(ch)), "down": int((ch["rating"] < ch["diary_last_rating"]).sum()),
                    "up": int((ch["rating"] > ch["diary_last_rating"]).sum()),
                    "examples": [{"t": r.name, "y": r.year, "from": float(r.diary_last_rating), "to": float(r.rating)}
                                 for r in ch.reindex((ch["rating"] - ch["diary_last_rating"]).abs()
                                                     .sort_values(ascending=False).index).head(12).itertuples()]},
        "rewatch_changes": {"n_rewatched_rated": int(len(rewatch)), "changed": int(len(rw)),
                            "mean_change": float((rewatch["diary_last_rating"] - rewatch["diary_first_rating"]).mean())
                            if len(rewatch) else None},
    }


def log_odds(a_pos, a_n, b_pos, b_n):
    """Haldane-corrected log-odds ratio and SE."""
    a, b, c, d = a_pos + .5, a_n - a_pos + .5, b_pos + .5, b_n - b_pos + .5
    lor = np.log(a * d / (b * c))
    se = np.sqrt(1 / a + 1 / b + 1 / c + 1 / d)
    return lor, se


def negative_analysis(cols, X, y, films, oof, E, contrib, crowd_pred) -> dict:
    Xc = X.tocsc()
    low, high = y <= 2.5, y >= 4.0
    prof = []
    for j, c in enumerate(cols):
        if c.block in ("time", "text", "consensus", "era") or c.name.startswith("runtime"):
            continue
        x = Xc[:, j].toarray().ravel() > (0.3 if c.tier == "T2d" else 0.5)
        if x.sum() < 10:
            continue
        lor, se = log_odds(int((x & low).sum()), int(low.sum()), int((x & high).sum()), int(high.sum()))
        if abs(lor) / se > 1.645:
            idx = np.where(x & low)[0]
            prof.append({"label": c.label, "tier": c.tier, "lens": c.lens, "log_odds": round(float(lor), 3),
                         "ci": [round(float(lor - 1.645 * se), 3), round(float(lor + 1.645 * se), 3)],
                         "share_low": round(float(x[low].mean()), 3), "share_high": round(float(x[high].mean()), 3),
                         "films": [film_ref(films[i], y[i]) for i in idx[np.argsort(y[idx])][:4]]})
    prof.sort(key=lambda r: -r["log_odds"])

    # contradiction pairs: very similar films rated >= 2 stars apart
    S = E @ E.T
    np.fill_diagonal(S, -1)
    iu = np.triu_indices(len(y), 1)
    gap = np.abs(y[iu[0]] - y[iu[1]])
    sims = S[iu]
    m = (gap >= 2.0) & (sims >= 0.6)
    order = np.argsort(-sims[m])[:40]
    pa, pb = iu[0][m][order], iu[1][m][order]
    labels = [c.label for c in cols]
    pairs = []
    for a, b in zip(pa, pb):
        hi_i, lo_i = (a, b) if y[a] > y[b] else (b, a)
        diff = contrib[hi_i] - contrib[lo_i]
        top = np.argsort(-diff)[:3]
        expl_gap = float(diff.sum())
        pairs.append({"liked": film_ref(films[hi_i], y[hi_i]), "disliked": film_ref(films[lo_i], y[lo_i]),
                      "similarity": round(float(S[a, b]), 3),
                      "model_explained_gap": round(expl_gap, 2), "actual_gap": float(y[hi_i] - y[lo_i]),
                      "separating_features": [{"label": labels[j], "tier": cols[j].tier, "delta": round(float(diff[j]), 3)}
                                              for j in top if diff[j] > 0.02]})
    # model surprises (out-of-fold)
    res = y - oof
    so = np.argsort(res)
    surprises = {"lower_than_expected": [dict(film_ref(films[i], y[i]), pred=round(float(oof[i]), 2)) for i in so[:20]],
                 "higher_than_expected": [dict(film_ref(films[i], y[i]), pred=round(float(oof[i]), 2)) for i in so[::-1][:20]]}
    # crowd divergence
    div = y - crowd_pred
    do = np.argsort(div)
    concept_cols = [j for j, c in enumerate(cols) if c.tier == "T2d" or c.block == "genre"]
    Xd = X[:, concept_cols].toarray()
    r = Ridge(alpha=30).fit(Xd, div)
    dv = sorted(({"label": cols[j].label, "tier": cols[j].tier, "coef": round(float(cf), 3)}
                 for j, cf in zip(concept_cols, r.coef_)), key=lambda d: d["coef"])
    crowd = {"acclaimed_you_disliked": [dict(film_ref(films[i], y[i]), crowd=round(float(crowd_pred[i]), 2),
                                             tmdb=films[i]["vote_avg"]) for i in do[:20]],
             "you_rate_above_crowd": [dict(film_ref(films[i], y[i]), crowd=round(float(crowd_pred[i]), 2),
                                           tmdb=films[i]["vote_avg"]) for i in do[::-1][:20]],
             "drivers_below_crowd": dv[:8], "drivers_above_crowd": dv[::-1][:8],
             "corr_with_crowd": round(float(np.corrcoef(y, crowd_pred)[0, 1]), 3)}
    neg_effects = None
    return {"low_profile": prof[:25], "high_profile": sorted(prof, key=lambda r: r["log_odds"])[:15],
            "contradictions": pairs, "surprises": surprises, "crowd": crowd, "neg_effects": neg_effects}


EXPERIMENTAL = [("formal", "experimental_form"), ("formal", "nonlinear"), ("formal", "long_take"),
                ("formal", "minimalism"), ("atmosphere", "surreal_dream"), ("formal", "stylized_visuals")]
MODULATORS = {
    "emotional intensity": ("intensity", "emotional_intensity"), "dread": ("atmosphere", "dread"),
    "humour / warmth": ("thematic", "humor_warmth"), "existential themes": ("thematic", "existential"),
    "violence": ("thematic", "violence_brutality"), "psychological unease": ("atmosphere", "psychological_unease"),
    "melancholy": ("atmosphere", "melancholy"), "love / romance": ("thematic", "love_romance"),
    "isolation": ("atmosphere", "isolation"), "obsession": ("thematic", "obsession"),
}


def ambition_analysis(films: list[dict], y: np.ndarray, base: np.ndarray, fs, B: int = 300, seed: int = 7) -> dict:
    """When does stylistic experimentation work for you? Interaction models on crowd-derived concepts."""
    C = fs.concept_matrix(films)
    cn = lexicon.concept_names()
    ix = {k: i for i, k in enumerate(cn)}
    e = C[:, [ix[k] for k in EXPERIMENTAL]].max(axis=1)
    va = np.array([f["vote_avg"] or 6.5 for f in films])
    rt = np.array([f["runtime"] or 110 for f in films], float)
    mods = {k: C[:, ix[v]] for k, v in MODULATORS.items()}
    mods["crowd acclaim (TMDB ≥ 7.5)"] = (va >= 7.5).astype(float)
    mods["long runtime (> 140 min)"] = (rt > 140).astype(float)
    r = y - base
    rng = np.random.default_rng(seed)
    rows = []
    for name, m in mods.items():
        Z = np.column_stack([np.ones(len(r)), e, m, e * m])
        beta = np.linalg.lstsq(Z, r, rcond=None)[0]
        bs = []
        for _ in range(B):
            i = rng.integers(0, len(r), len(r))
            bs.append(np.linalg.lstsq(Z[i], r[i], rcond=None)[0][3])
        lo, hi = np.quantile(bs, [0.05, 0.95])
        both = (e > 0.3) & (m > 0.3)
        exp_only = (e > 0.3) & (m <= 0.3)
        rows.append({"modulator": name, "interaction": round(float(beta[3]), 3), "ci": [round(float(lo), 3), round(float(hi), 3)],
                     "status": "robust" if lo > 0 or hi < 0 else ("suggestive" if abs(beta[3]) >= 0.15 else "weak"),
                     "mean_experimental_with": round(float(y[both].mean()), 2) if both.sum() else None,
                     "n_with": int(both.sum()),
                     "mean_experimental_without": round(float(y[exp_only].mean()), 2) if exp_only.sum() else None,
                     "n_without": int(exp_only.sum()),
                     "examples_with": [film_ref(films[i], y[i]) for i in np.where(both)[0][np.argsort(-y[both])][:4]]})
    rows.sort(key=lambda d: -d["interaction"])
    exp = e > 0.3
    hi_e, lo_e = exp & (y >= 4), exp & (y <= 2.5)
    return {"n_experimental": int(exp.sum()), "mean_experimental": round(float(y[exp].mean()), 2) if exp.any() else None,
            "mean_other": round(float(y[~exp].mean()), 2), "interactions": rows,
            "loved": [film_ref(films[i], y[i]) for i in np.where(hi_e)[0][np.argsort(-y[hi_e])][:10]],
            "disliked": [film_ref(films[i], y[i]) for i in np.where(lo_e)[0][np.argsort(y[lo_e])][:10]],
            "definition": "Experimental = crowd keywords for experimental/avant-garde form, non-linear structure, "
                          "long takes, minimalism/slow cinema, surreal or dream logic, or heavy stylisation."}


ASPECTS = {
    "sound design": r"sound design|\bsound(s|scape)?\b|audio|mix(ing)?\b",
    "score / music": r"\bscore\b|soundtrack|music|composer|\bsong",
    "cinematography": r"cinematograph|camera|\bshots?\b|framing|frame|lighting|lens|visual",
    "colour": r"colou?rs?\b|palette",
    "editing / pacing": r"editing|\bedit(s|ed)?\b|\bcuts?\b|pac(e|ing)|slow|runtime|dragg?",
    "performances": r"perform|acting|\bactor|actress|\bcast\b",
    "story / writing": r"\bstory\b|\bplot\b|script|writing|written|dialogue|narrative",
    "characters": r"character",
    "atmosphere / mood": r"atmospher|mood|vibe|tone|dread|tension|eerie|unsettl",
    "emotion": r"emotion|cried|cry|tears|heart|moved|moving|sad",
    "ending": r"\bending\b|\bend\b|finale|conclusion",
    "ambiguity / meaning": r"ambigu|interpret|meaning|symbol|metaphor|vague|confus",
    "originality": r"original|unique|different|fresh|creative",
}


def review_analysis(films_df: pd.DataFrame) -> dict:
    """Aspect-level sentiment in your own reviews (T0: your words), using the free VADER lexicon."""
    from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    sia = SentimentIntensityAnalyzer()
    rv = films_df[(films_df["review"].str.len() > 0) & films_df["rating"].notna()]
    rows = {a: [] for a in ASPECTS}
    quotes = {a: [] for a in ASPECTS}
    for r in rv.itertuples():
        sents = re.split(r"(?<=[.!?])\s+", r.review.replace("\n", " "))
        for s in sents:
            if len(s) < 15:
                continue
            for a, rx in ASPECTS.items():
                if re.search(rx, s, re.I):
                    comp = sia.polarity_scores(s)["compound"]
                    rows[a].append((comp, r.rating, r.name))
                    quotes[a].append((comp, s[:220], r.name, r.rating))
    out = []
    for a, v in rows.items():
        if len(v) < 8:
            continue
        comp = np.array([x[0] for x in v])
        rat = np.array([x[1] for x in v])
        pos, neg = comp > 0.3, comp < -0.1
        q = sorted(quotes[a], key=lambda t: -t[0])
        out.append({"aspect": a, "mentions": len(v), "films": len({x[2] for x in v}),
                    "mean_sentiment": round(float(comp.mean()), 3),
                    "corr_sentiment_rating": round(float(np.corrcoef(comp, rat)[0, 1]), 3) if comp.std() > 0 else None,
                    "rating_when_positive": round(float(rat[pos].mean()), 2) if pos.sum() >= 3 else None,
                    "rating_when_negative": round(float(rat[neg].mean()), 2) if neg.sum() >= 3 else None,
                    "praise": [{"q": t[1], "film": t[2], "r": t[3]} for t in q[:2]],
                    "criticism": [{"q": t[1], "film": t[2], "r": t[3]} for t in q[::-1][:2] if t[0] < -0.1]})
    out.sort(key=lambda d: -(d["corr_sentiment_rating"] or 0))
    return {"n_reviews": int(len(rv)), "aspects": out,
            "method": "Sentence-level aspect detection (keyword patterns) + VADER sentiment (free, local). "
                      "Sentiment lexicons miss sarcasm and film-specific language; treat as indicative."}


def hypotheses(effects: list[dict], ambition: dict, max_n: int = 12) -> list[dict]:
    """Open questions, taste-level first: crowd-derived concepts, keywords, genres and formal facts,
    then a couple of person/franchise questions, then ambition interactions."""
    def make(e):
        direction = "higher" if e["effect"] > 0 else "lower"
        return {"id": f"H-{e['col']}", "kind": "feature", "col": e["col"], "lens": e["lens"], "tier": e["tier"],
                "statement": f"You rate films with “{e['label']}” {direction} than otherwise-similar films.",
                "effect": e["effect"], "ci": e["ci"], "n": e["n"], "status": "open"}
    cand = [e for e in effects if e["status"] == "suggestive" and e["block"] not in ("text", "consensus", "time", "context")]
    weight = lambda e: abs(e["effect"]) * min(e["n"], 40) ** 0.5
    person = lambda e: e["block"].startswith("people_") or e["block"] in ("franchise", "studio")
    taste = sorted([e for e in cand if not person(e) and e["n"] >= 8], key=lambda e: -weight(e))[:6]
    people = sorted([e for e in cand if person(e) and e["n"] >= 3], key=lambda e: -weight(e))[:2]
    hs = [make(e) for e in taste + people]
    # confound check: a robust association that may reflect how you choose films (see recommend.py)
    long = next((e for e in effects if e["col"] == "runtime_long" and e["status"] == "robust" and e["effect"] > 0), None)
    if long:
        hs.insert(0, {"id": "H-runtime_long", "kind": "feature", "col": "runtime_long", "lens": "formal", "tier": "T1",
                      "confound": True, "effect": long["effect"], "ci": long["ci"], "n": long["n"], "status": "open",
                      "statement": "Long films (150+ min) earn your higher ratings on their own merits, rather than "
                                   "because you only start the ones you're already invested in."})
    for it in ambition["interactions"]:
        if it["status"] in ("suggestive", "robust") and it["n_with"] >= 8:
            d = "more" if it["interaction"] > 0 else "less"
            hs.append({"id": f"H-amb-{it['modulator']}", "kind": "interaction", "modulator": it["modulator"],
                       "lens": "ambition", "tier": "T2d",
                       "statement": f"Stylistic experimentation works {d} for you when combined with {it['modulator']}.",
                       "effect": it["interaction"], "ci": it["ci"], "n": it["n_with"],
                       "status": "supported" if it["status"] == "robust" else "open"})
    return hs[:max_n]


def fingerprint(effects, people, drift, ambition, crowd, reviews, y) -> list[dict]:
    """Short, evidence-backed statements. Only 'robust' effects become statements."""
    st = []
    rob = [e for e in effects if e["status"] == "robust" and e["block"] not in ("text",)]

    def pick(cands, k, per_lens=2):
        out, seen = [], {}
        for e in cands:
            if seen.get(e["lens"], 0) < per_lens:
                out.append(e)
                seen[e["lens"]] = seen.get(e["lens"], 0) + 1
            if len(out) == k:
                break
        return out

    caveat = {"context": " Could reflect which films you choose to see in a cinema rather than the cinema itself.",
              "consensus": " Crowd ratings partly encode the same qualities you respond to."}
    weight = lambda e: abs(e["effect"]) * min(e["n"], 40) ** 0.5     # effect, weighted by evidence
    pos = pick(sorted([e for e in rob if e["effect"] > 0], key=lambda e: -weight(e)), 7, per_lens=1)
    neg = pick(sorted([e for e in rob if e["effect"] < 0], key=lambda e: -weight(e)), 5, per_lens=1)
    for e in pos:
        st.append({"kind": "draw", "lens": e["lens"], "tier": e["tier"],
                   "text": f"{e['label']} — +{e['effect']:.2f}★ {e['unit']}",
                   "detail": f"90% interval +{e['ci'][0]:.2f} to +{e['ci'][1]:.2f}; {e['n']} rated films; "
                             f"raw average {e['raw_mean_with']} vs {e['raw_mean_without']}.{caveat.get(e['lens'], '')}",
                   "films": e["top"][:3]})
    for e in neg:
        st.append({"kind": "aversion", "lens": e["lens"], "tier": e["tier"],
                   "text": f"{e['label']} — {e['effect']:.2f}★ {e['unit']}",
                   "detail": f"90% interval {e['ci'][0]:.2f} to {e['ci'][1]:.2f}; {e['n']} rated films; "
                             f"raw average {e['raw_mean_with']} vs {e['raw_mean_without']}.{caveat.get(e['lens'], '')}",
                   "films": e["bottom"][:3]})
    if people:
        top = [p for p in people if p["n"] >= 3][:3]
        if top:
            st.append({"kind": "auteur", "lens": "authorship", "tier": "T1",
                       "text": "Directors you rate most consistently above your baseline: " + ", ".join(p["name"] for p in top),
                       "detail": "Shrunken (empirical-Bayes) director effects; directors with few films are pulled toward zero.",
                       "films": [p["films"][0] for p in top]})
    q = drift["quarters"]
    if len(q) >= 2:
        st.append({"kind": "drift", "lens": "drift", "tier": "T0",
                   "text": f"Your average rating moved from {q[0]['raw']:.2f} ({q[0]['q']}) to {q[-1]['raw']:.2f} ({q[-1]['q']}).",
                   "detail": drift["note"], "films": []})
    amb = [i for i in ambition["interactions"] if i["status"] == "robust"]
    if amb:
        i = amb[0]
        st.append({"kind": "ambition", "lens": "ambition", "tier": "T2d",
                   "text": f"Experimentation lands best for you alongside {i['modulator']} (interaction {i['interaction']:+.2f}).",
                   "detail": ambition["definition"], "films": i["examples_with"][:3]})
    st.append({"kind": "crowd", "lens": "consensus", "tier": "T2",
               "text": f"Your ratings correlate {crowd['corr_with_crowd']:.2f} with the TMDB crowd (calibrated).",
               "detail": "Below 1.0 means a meaningful part of your taste is not explained by consensus.",
               "films": crowd["you_rate_above_crowd"][:3]})
    if reviews["aspects"] and reviews["aspects"][0]["corr_sentiment_rating"] is not None:   # None: no spread to correlate
        a = reviews["aspects"][0]
        st.append({"kind": "words", "lens": "reviews", "tier": "T0",
                   "text": f"In your own reviews, how you feel about {a['aspect']} tracks your rating most closely "
                           f"(r = {a['corr_sentiment_rating']:.2f}).",
                   "detail": reviews["method"], "films": []})
    return st
