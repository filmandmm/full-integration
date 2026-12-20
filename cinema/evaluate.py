"""Offline evaluation of what the app recommends, so changes can be compared before/after on the same scenarios.

`python -m cinema.evaluate snapshot NAME` writes data/out/eval/NAME.json (private, git-ignored) with, for each scenario,
the films shown and simple, checkable properties of the slate:
  * mix: share of art-house / middle-ground / kinetic genre films (by the pace register),
  * appetites: how many of your taste appetites the slate touches (once appetite.py exists),
  * crowd: median TMDB score and votes (is prestige or obscurity taking over?),
  * leaks: watched films shown as unseen discoveries (must be 0), duplicates (must be 0).
`python -m cinema.evaluate compare A B` prints the two side by side.
Shown-history and day-shuffle effects are switched off so both runs see the same conditions.
"""
from __future__ import annotations

import json
import sys
from collections import Counter

import numpy as np

from . import explore, nextup
from .config import PATHS

OUT = PATHS.out / "eval"
SCENARIOS = {  # follow-up scenarios from the directive (by TMDB id; ratings come from your diary)
    "after Under the Skin": 97370, "after Once Were Warriors": 527, "after History of the Occult": 649294,
    "after Stalker (Tarkovsky)": 1398, "after Hardcore Henry": 325348, "after Gamer": 18501, "after Pressure": 1318413,
}


def _quiet():
    explore._note = lambda ids: None
    explore._read = (lambda orig: (lambda p, d: d if p in (explore.SHOWN,) else orig(p, d)))(explore._read)
    nextup._shown_add = lambda *a, **k: None
    nextup._shown_get = lambda: {}


def _props(ids: list[int]) -> dict:
    cat = nextup._cat(); seen = nextup._seen()
    reg = [nextup.register(i) for i in ids]
    b = Counter("art" if (r or 0) < 0.4 else "kinetic" if (r or 0) > 1.3 else "middle" for r in reg)
    va = [float((cat.get(f"m{i}") or {}).get("vote_avg") or 0) for i in ids]
    vc = [float((cat.get(f"m{i}") or {}).get("vote_count") or 0) for i in ids]
    out = {"n": len(ids), "mix": {k: round(b[k] / max(1, len(ids)), 2) for k in ("art", "middle", "kinetic")},
           "crowd_median": round(float(np.median(va)), 2) if va else None, "votes_median": int(np.median(vc)) if vc else None,
           "leaks": sum(i in seen for i in ids), "dupes": len(ids) - len(set(ids))}
    try:
        from . import territories
        out["territories"] = territories.coverage(ids)
    except Exception:
        pass
    try:
        from . import appetite
        a = appetite.assign(ids)
        out["appetites"] = len(set(a.values()))
    except Exception:
        pass
    return out


def snapshot(name: str) -> dict:
    _quiet()
    res = {}
    d = explore.lanes("eval")
    ids = [x["id"] for L in d["lanes"] if not L.get("seen") for x in L["items"]]
    res["Discover (all rows)"] = {**_props(ids), "rows": {L["title"]: [x["t"] for x in L["items"]] for L in d["lanes"]}}
    top = d["lanes"][0]
    res["Discover: top row"] = {**_props([x["id"] for x in top["items"]]), "films": [x["t"] for x in top["items"]]}
    emb = nextup._embeddings()
    for label, tid in SCENARIOS.items():
        r = emb["rated"].get(tid) or {}
        last = {"id": tid, "t": r.get("t"), "rating": r.get("r")}
        items = []
        for lang in ("en", "xx"):
            items += [dict(x, sec=lang) for x in nextup.picks(last, lang=lang).get("items", [])]
        res[label] = {**_props([x["id"] for x in items]),
                      "tiers": {f"{x['sec']}:{x['lane']}": [] for x in items}}
        for x in items:
            res[label]["tiers"][f"{x['sec']}:{x['lane']}"].append(x["t"])
    try:
        from . import genres
        for g in ("Action", "Horror", "Thriller", "In-your-face comedy"):
            recs = genres.one(g).get("recs", [])[:30]
            res[f"Genres: {g}"] = {**_props([x["id"] for x in recs]), "films": [x["t"] for x in recs[:12]]}
    except Exception as e:
        res["Genres"] = {"error": str(e)}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
    return res


def compare(a: str, b: str) -> str:
    A = json.loads((OUT / f"{a}.json").read_text(encoding="utf-8"))
    B = json.loads((OUT / f"{b}.json").read_text(encoding="utf-8"))
    lines = []
    for k in A:
        if k not in B or "mix" not in A[k]:
            continue
        f = lambda x: f"art {x['mix']['art']:.0%} · mid {x['mix']['middle']:.0%} · kinetic {x['mix']['kinetic']:.0%} · crowd {x['crowd_median']} · votes {x['votes_median']}" + (f" · appetites {x['appetites']}" if "appetites" in x else "") + (f" · territories {x['territories']}" if "territories" in x else "") + f" · leaks {x['leaks']}"
        lines.append(f"{k}\n  before: {f(A[k])}\n  after:  {f(B[k])}")
    return "\n".join(lines)


if __name__ == "__main__":
    if sys.argv[1] == "snapshot":
        r = snapshot(sys.argv[2])
        for k, v in r.items():
            print(k, {x: v.get(x) for x in ("mix", "crowd_median", "votes_median", "leaks", "dupes", "appetites")})
    else:
        print(compare(sys.argv[2], sys.argv[3]))
