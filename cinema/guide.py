"""Cedric's personal film discovery guide (data/state/discovery_guide.md, private): ~800 ranked recommendations in 16
genre families, each with a one-line craft rationale, plus 50 films to deprioritize. Parsed to TMDB ids and used as a
strong signal: guide films get a rank-scaled boost and show their rationale; avoid-list films are marked down."""
from __future__ import annotations

import json
import re

from . import nextup
from .config import PATHS

SRC = PATHS.state / "discovery_guide.md"
OUT = PATHS.state / "discovery_guide.json"
YOURS = PATHS.state / "your_list.json"      # films you sent in chat with a reason each, and ones to mark down
ENTRY = re.compile(r"^\s*(\d+)\.\s+\*\*(.+?)\s+\((\d{4})\)(?:\s+—\s+(High|Moderate|Context)[^*]*)?\*\*(?:\s+\*\*\[WL\]\*\*)?\s+—\s+(.+)$")
_C: dict = {}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower().replace("&", "and")).strip()


def parse() -> dict:
    """{"recs": {tmdb_id: {...}}, "avoid": {tmdb_id: {...}}, "unmatched": [...]}"""
    idx: dict[str, list] = {}
    for k, v in nextup._cat().items():
        if v.get("media") == "movie":
            for t in {v.get("title"), v.get("original_title")}:
                if t:
                    idx.setdefault(_norm(t), []).append((int(str(v.get("year") or 0)[:4] or 0), int(k[1:]), int(v.get("vote_count") or 0)))
    out = {"recs": {}, "avoid": {}, "unmatched": []}
    sec = None
    for ln in SRC.read_text(encoding="utf-8").splitlines():
        if ln.startswith("## "):
            h = ln[3:].strip()
            sec = "avoid" if "deprioritize" in h.lower() else h.split(" — ")[0] if " — " in h else None
            continue
        m = ENTRY.match(ln)
        if not m or not sec:
            continue
        rank, title, year, risk, why = int(m.group(1)), m.group(2).strip(), int(m.group(3)), m.group(4), m.group(5).strip()
        hits = [(abs(y - year), -vc, i) for y, i, vc in idx.get(_norm(title), []) if abs(y - year) <= 1]
        if not hits:
            out["unmatched"].append({"t": title, "y": year, "sec": sec, "rank": rank})
            continue
        i = sorted(hits)[0][2]
        row = {"t": title, "y": year, "rank": rank, "why": why}
        if sec == "avoid":
            out["avoid"][i] = {**row, "risk": risk or "Moderate"}
        else:
            out["recs"][i] = {**row, "family": sec}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def load() -> dict:
    if "g" not in _C:
        try:
            d = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else (parse() if SRC.exists() else {})
        except Exception:
            d = {}
        _C["g"] = {"recs": {int(k): v for k, v in (d.get("recs") or {}).items()},
                   "avoid": {int(k): v for k, v in (d.get("avoid") or {}).items()}}
        try:
            y = json.loads(YOURS.read_text(encoding="utf-8"))
            for k, v in y.get("recs", {}).items():
                if v["rank"] <= _C["g"]["recs"].get(int(k), {"rank": 999})["rank"]:
                    _C["g"]["recs"][int(k)] = v
                _C["g"]["avoid"].pop(int(k), None)
            for k, v in y.get("avoid", {}).items():
                _C["g"]["avoid"][int(k)] = v
                _C["g"]["recs"].pop(int(k), None)
        except (OSError, ValueError):
            pass
    return _C["g"]


def bonus(tid: int) -> float:
    """Stars to add: up to +0.45 for a guide top-10, tapering to +0.2 at rank 50; avoid list -0.3 to -0.8."""
    g = load()
    if tid in g["recs"]:
        r = g["recs"][tid]["rank"]
        return 0.45 if r <= 10 else 0.45 - 0.25 * (r - 10) / 40
    if tid in g["avoid"]:
        return {"High": -0.8, "Moderate": -0.5}.get(g["avoid"][tid].get("risk"), -0.3)
    return 0.0


def why(tid: int) -> str | None:
    x = load()["recs"].get(tid)
    return x["why"] if x else None


# The guide's documentaries that play like films (staged, essayistic, archive-driven or stylised). The rest are
# interview-led, which you said you don't want, so the normal documentary rules still apply to them.
FILMLIKE_DOCS = {"the arbor", "the thin blue line", "the look of silence", "american movie", "fire of love", "the imposter",
                 "fast, cheap & out of control", "cameraperson", "sherman's march", "stories we tell", "the gleaners and i",
                 "grizzly man", "lessons of darkness", "man on wire", "tabloid", "senna", "stop making sense", "gimme shelter",
                 "the decline of western civilization", "mr. death: the rise and fall of fred a. leuchter, jr."}


def vouched(f: dict) -> bool:
    """A hand-picked film skips the pool's TV-film, concert and documentary filters (never the seen or length ones)."""
    if int(f.get("id") or 0) not in load()["recs"]:
        return False
    return "Documentary" not in (f.get("genres") or []) or (f.get("title") or "").lower() in FILMLIKE_DOCS
