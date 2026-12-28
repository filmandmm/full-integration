"""What your ratings say about the people behind the camera, how your taste has moved, which films may deserve another
look, and a 15-second debrief after a film.

Everything here is an association in what you happened to watch and rate, never a cause: you choose films, so a
pairing you love may only be one whose best films you picked. Debriefs stay in craft_lab.sqlite: the rating model, its
features and its validation never read them.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta

import numpy as np

from .. import nextup
from ..config import PATHS
from ..models import ShrunkGroupMean
from . import auditor, db, programmer
from .auditor import Invalid
from .programmer import CRAFT, ROLES, Unknown

NOTE = "An association in the films you chose to watch, not a cause."
MIN_PAIR = 3
Z90 = 1.645
SCORES = {"direction_staging": "Direction and staging", "cinematography_lighting": "Cinematography and lighting",
          "editing_rhythm": "Editing and rhythm", "sound_score": "Sound and score", "structure_writing": "Structure and writing",
          "technical_presentation": "Technical presentation"}
TAGS = ("fresh", "fatigued", "demo_worthy", "rewatch_target")
TIERS = (("under 90 min", 0, 90), ("90-119 min", 90, 120), ("120-149 min", 120, 150), ("150 min or more", 150, 10 ** 6))


def _rated() -> list[dict]:
    """Your rated films that are in the catalogue."""
    cat = nextup._cat()
    return [{**r, "c": cat[f"m{r['id']}"]} for r in nextup._embeddings()["rated"].values() if r.get("r") is not None and f"m{r['id']}" in cat]


def _day(r: dict) -> date | None:
    try:
        return date.fromisoformat(str(r.get("d"))[:10])
    except ValueError:
        return None


def _ref(r: dict) -> dict:
    return {"id": r["id"], "t": r["t"], "y": r["y"], "p": r.get("p"), "r": r["r"], "d": r.get("d")}


# ------------------------------------------------------------------------------------------ who works well with whom
def chemistry(role: str | None = None, person: int | None = None, n: int = 60) -> dict:
    """Director and craftsperson pairings with at least three rated films. ``effect`` is what's left of your rating after
    your average, the director's own effect and the craftsperson's own effect, pulled toward zero when films are few."""
    if role is not None and role not in CRAFT:
        raise Invalid(f"role must be one of {', '.join(CRAFT)}")
    R = _rated()
    if not R:
        return {"rows": [], "note": NOTE, "films": 0}
    people = [programmer.crew(r["c"]) for r in R]
    y = np.array([float(r["r"]) for r in R])
    dirs = [[p for p, _ in c["director"]] for c in people]
    hands = [sorted({p for x in CRAFT for p, _ in c[x]} - set(d)) for c, d in zip(people, dirs)]
    left = y - y.mean()
    left = left - ShrunkGroupMean().fit(dirs, left).predict(dirs)
    left = left - ShrunkGroupMean().fit(hands, left).predict(hands)
    pairs = [[(d, h) for d in ds for h in hs] for ds, hs in zip(dirs, hands)]
    fit = ShrunkGroupMean().fit(pairs, left)
    names, roles, films_of, by_dir = {}, defaultdict(set), defaultdict(set), defaultdict(set)
    for i, c in enumerate(people):
        for x, ps in c.items():
            for pid, nm in ps:
                names[pid] = nm
                if x != "director":
                    films_of[pid].add(i)
                    roles[(i, pid)].add(x)
                else:
                    by_dir[pid].add(i)
    rows = []
    for (d, h), (eff, sd, count, _) in fit.effects.items():
        both = sorted(by_dir[d] & films_of[h], key=lambda i: (-y[i], i))
        did = {x for i in both for x in roles[(i, h)]}
        if count < MIN_PAIR or role and role not in did or person is not None and person not in (d, h):
            continue
        apart, without = films_of[h] - by_dir[d], by_dir[d] - films_of[h]
        rows.append({"director": names[d], "director_id": d, "person": names[h], "person_id": h, "roles": [ROLES[x] for x in CRAFT if x in did],
                     "n": count, "mean": round(float(y[both].mean()), 2), "effect": round(eff, 3),
                     "ci": [round(eff - Z90 * sd, 3), round(eff + Z90 * sd, 3)],
                     "separable": len(apart) >= 2,          # otherwise their effect can't be told from the director's
                     "person_elsewhere": {"n": len(apart), "mean": round(float(y[list(apart)].mean()), 2) if apart else None},
                     "director_without": {"n": len(without), "mean": round(float(y[list(without)].mean()), 2) if without else None},
                     "films": [_ref(R[i]) for i in both[:12]]})
    rows.sort(key=lambda r: (not r["separable"], -abs(r["effect"]), r["director"], r["person"]))
    return {"rows": rows[:n], "total": len(rows), "separable": sum(r["separable"] for r in rows), "films": len(R), "note": NOTE,
            "mean": round(float(y.mean()), 2)}


# ------------------------------------------------------------------------------------------ how your taste has moved
def _quarter(d: date) -> str:
    return f"{d.year}Q{(d.month + 2) // 3}"


def drift() -> dict:
    """Per quarter and group: how many films, the sum of your ratings, and the sum of (rating - the model's held-out
    prediction). Sums, so the page can move a window over time and average exactly."""
    cells: dict = defaultdict(lambda: [0, 0.0, 0, 0.0])
    undated = 0
    for r in _rated():
        d = _day(r)
        if d is None:
            undated += 1
            continue
        rt, y = programmer.runtime(r["c"]), programmer.year(r["c"])
        groups = [("all", "All films")]
        groups += [("runtime", lab) for lab, lo, hi in TIERS if rt and lo <= rt < hi]
        groups += [("decade", f"{y // 10 * 10}s")] if y else []
        for g in groups:
            c = cells[(g, _quarter(d))]
            c[0] += 1
            c[1] += float(r["r"])
            if r.get("oof") is not None:
                c[2] += 1
                c[3] += float(r["r"]) - float(r["oof"])
    if not cells:
        return {"quarters": [], "groups": [], "undated": undated, "note": NOTE}
    have = sorted({q for _, q in cells})
    (y0, q0), (y1, q1) = ((int(x[:4]), int(x[5])) for x in (have[0], have[-1]))
    quarters = [f"{n // 4}Q{n % 4 + 1}" for n in range(y0 * 4 + q0 - 1, y1 * 4 + q1)]
    order = {"all": 0, "runtime": 1, "decade": 2}
    tier = {lab: i for i, (lab, _, _) in enumerate(TIERS)}
    out = []
    for kind, lab in sorted({g for g, _ in cells}, key=lambda g: (order[g[0]], tier.get(g[1], 0), g[1])):
        out.append({"kind": kind, "label": lab, "cells": [[c[0], round(c[1], 2), c[2], round(c[3], 3)] if (c := cells.get(((kind, lab), q))) else None
                                                          for q in quarters]})
    return {"quarters": quarters, "groups": out, "undated": undated, "note": NOTE, "cell": ["films", "sum of ratings", "films with a prediction", "sum of rating minus prediction"]}


# ------------------------------------------------------------------------------------------ worth another look
def _rewatchable(tid: int, c: dict, rules, wanted: set[str]) -> bool:
    """You've seen these, so only what a film is counts: nothing you never want is suggested again either."""
    from ..acquire import autopilot
    f = {"id": tid, "t": c.get("title"), "g": nextup._lit(c.get("genres"), []), "l": c.get("lang"),
         "c": autopilot._home_first(nextup._lit(c.get("countries"), []), c.get("lang"))}
    return not rules.reason_excluded(c) and not autopilot._never(f, wanted)


def reevaluate(today: date | None = None, n: int = 40) -> dict:
    from .. import taste
    from ..blindspots.canon import load_canon
    from ..poolrules import Rules
    today, R, cat = today or date.today(), _rated(), nextup._cat()
    rules = Rules(cat, {r["id"] for r in R})
    rules.watched, rules.watched_by_dir = set(), {}        # these are all seen: judge only what they are
    my = taste.load()["rules"]
    wanted = {r["key"] for r in my if r["w"] > 0}
    blocked = set(taste.pool_adjustments([r["id"] for r in R])["blocked"])
    R = [r for r in R if r["id"] not in blocked and _rewatchable(r["id"], r["c"], rules, wanted)]
    # (a) you've since come to love someone who made it
    by: dict[tuple[str, int], list] = defaultdict(list)
    for r in R:
        r["day"] = _day(r)
        for role in ("director", "dop", "editor", "composer"):
            for pid, nm in programmer.crew(r["c"])[role]:
                if r["day"] and r["r"] >= programmer.LOVED:
                    by[(role, pid)].append((r, nm))
    old = today - timedelta(days=730)
    catch = []
    for r in R:
        if not (2.5 <= r["r"] <= 3.5 and r["day"] and r["day"] <= old):
            continue
        why = []
        for role in ("director", "dop", "editor", "composer"):
            for pid, nm in programmer.crew(r["c"])[role]:
                later = [x for x, _ in by[(role, pid)] if x["day"] > r["day"]]
                if len(later) >= 3:
                    why.append({"role": ROLES[role], "person": nm, "films": [_ref(x) for x in sorted(later, key=lambda x: (-x["r"], x["id"]))[:6]], "n": len(later)})
        if why:
            catch.append({**_ref(r), "why": sorted(why, key=lambda w: -w["n"])})
    catch.sort(key=lambda x: (-x["why"][0]["n"], x["d"], x["id"]))
    # (b) you now own a high-grade copy
    copies: dict[int, tuple] = {}
    for rep in auditor.library():
        best = auditor.best_room(rep)
        if best["state"] == "ready" and best["grade"] in ("A", "B") and (rep["tmdb"] not in copies or best["score"] > copies[rep["tmdb"]][0]["score"]):
            copies[rep["tmdb"]] = (best, rep)
    before = {}
    for d in reversed(db.debriefs()):
        before.setdefault(d["tmdb"], d)                    # the first debrief with a graded copy
    upgrade = []
    for r in R:
        if 3.0 <= r["r"] <= 4.0 and r["id"] in copies:
            best, rep = copies[r["id"]]
            was = (before.get(r["id"]) or {}).get("file_grade")
            if was in auditor.ORDER and auditor.ORDER[was] >= auditor.ORDER[best["grade"]]:
                continue                                   # you've already seen a copy this good
            upgrade.append({**_ref(r), "grade": best["grade"], "score": best["score"], "room": best["name"], "confidence": best["confidence"], "before": was,
                            "text": f"You now own a grade {best['grade']} copy; " + (f"the one you saw was grade {was}." if was else "how you first saw it is unverified.")})
    upgrade.sort(key=lambda x: (-x["score"], -x["r"], x["id"]))
    # (c) far from what the model expected, among films others hold up as great
    canon = {f.tmdb_id for f in load_canon().films}
    try:
        members = json.loads(PATHS.bundle.read_text(encoding="utf-8")).get("pantheon") or {}
    except (OSError, ValueError):
        members = {}
    masters = {int(m["id"]): m["name"] for m in members.get("members") or [] if str(m.get("id", "")).isdigit()}
    far = []
    for r in R:
        if r.get("oof") is None or abs(r["r"] - r["oof"]) < 1.5:
            continue
        who = [masters[p] for p in programmer.directors(r["id"]) if p in masters]
        if r["id"] in canon or who:
            far.append({**_ref(r), "expected": r["oof"], "gap": round(r["r"] - r["oof"], 2), "because": (["in the canon list"] if r["id"] in canon else [])
                        + [f"by {w}, in your pantheon" for w in who]})
    far.sort(key=lambda x: (-abs(x["gap"]), x["id"]))
    return {"note": NOTE, "context": {"items": catch[:n], "total": len(catch)}, "presentation": {"items": upgrade[:n], "total": len(upgrade)},
            "deviation": {"items": far[:n], "total": len(far)}}


# ------------------------------------------------------------------------------------------ the 15-second debrief
def known(tid: int) -> dict:
    """A film you could have watched: in the catalogue, rated, or a file you own."""
    c = nextup._cat().get(f"m{tid}")
    if c:
        return {"id": tid, "t": c.get("title"), "y": programmer.year(c)}
    r = nextup._embeddings()["rated"].get(tid) or next(iter(db.files(tid)), None)
    if not r:
        raise Unknown(f"film {tid} isn't in the local catalogue")
    return {"id": tid, "t": r.get("t") or r.get("title"), "y": r.get("y") or r.get("year")}


def save_debrief(b: dict) -> dict:
    tid = b.get("tmdb")
    if isinstance(tid, bool) or not isinstance(tid, int) or tid <= 0:
        raise Invalid("tmdb must be a film's id")
    scores = b.get("scores")
    if not isinstance(scores, dict) or set(scores) - set(SCORES):
        raise Invalid(f"scores may only hold {', '.join(SCORES)}")
    scores = {k: v for k, v in scores.items() if v is not None}            # a skipped one is left out, not guessed
    if not scores or any(isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 5 for v in scores.values()):
        raise Invalid("give at least one score, each a whole number from 1 to 5")
    tags = b.get("tags") or []
    if not isinstance(tags, list) or any(t not in TAGS for t in tags):
        raise Invalid(f"tags may only be {', '.join(TAGS)}")
    if {"fresh", "fatigued"} <= set(tags):
        raise Invalid("fresh and fatigued can't both be true")
    note = b.get("note") or ""
    if not isinstance(note, str) or len(note) > 1000:
        raise Invalid("note must be text (up to 1000 characters)")
    try:
        when = datetime.strptime(b["watched_on"], "%Y-%m-%d").date() if b.get("watched_on") else date.today()
    except (TypeError, ValueError):
        raise Invalid("watched_on must be a date like 2026-01-31") from None
    if when > date.today():
        raise Invalid("watched_on is in the future")
    room = b.get("profile_id")
    if room is not None and (isinstance(room, bool) or not isinstance(room, int)):
        raise Invalid("profile_id must be a number")
    film, seen = known(tid), None
    if room is not None:
        if room not in {p["id"] for p in db.profiles()}:
            raise Unknown("no such room")
        # which copy, and how good it was there, so a better one later can be noticed
        seen = max(((r["file"], x) for r in auditor.film(tid) for x in r["rooms"] if x["id"] == room), key=lambda t: t[1]["score"] or 0, default=None)
    rec = {"tmdb": tid, "watched_on": when.isoformat(), "scores": scores, "tags": sorted(set(tags)), "note": note.strip(),
           "file_name": seen and seen[0], "file_grade": seen and seen[1]["grade"], "profile": next((p["name"] for p in db.profiles() if p["id"] == room), None)}
    return {"id": db.add_debrief(rec), **rec, "film": film}


def debriefs() -> dict:
    rows = []
    for d in db.debriefs():
        try:
            film = known(d["tmdb"])
        except Unknown:
            film = {"id": d["tmdb"], "t": None, "y": None}
        rows.append({**d, "film": film})
    means = {}
    for k in SCORES:
        v = [d["scores"][k] for d in rows if k in d["scores"]]
        means[k] = {"n": len(v), "mean": round(sum(v) / len(v), 2) if v else None}
    return {"items": rows, "means": means, "labels": SCORES, "tags": list(TAGS), "note": "Kept apart from the rating model: these never change a prediction."}
