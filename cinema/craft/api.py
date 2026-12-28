"""``/api/craft/*``: the server hands every such request here. Each function returns (HTTP status, JSON object).

Bad input is 400, a film or record that doesn't exist is 404, and something this PC lacks (Plex, ffprobe) is 503 with
``"status": "unavailable"``. The server checks the token and the origin before a change gets here.
"""
from __future__ import annotations

import logging

from .. import nextup
from . import auditor, bitstream, db, forensics, programmer
from .auditor import Invalid
from .programmer import Unknown

LOG = logging.getLogger(__name__)
PREFIX = "/api/craft/"


# ------------------------------------------------------------------------------------------ reading what was sent
def _int(q: dict, key: str, default: int | None, lo: int, hi: int) -> int | None:
    raw = (q.get(key) or [""])[0]
    if raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise Invalid(f"{key} must be a whole number") from None
    if not lo <= v <= hi:
        raise Invalid(f"{key} must be from {lo} to {hi}")
    return v


def _str(q: dict, key: str, default: str = "") -> str:
    return (q.get(key) or [default])[0]


def _need(b: dict, key: str) -> int:
    v = b.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not 0 < v < 2 ** 53:
        raise Invalid(f"{key} must be a positive whole number")
    return v


def _ids(b: dict, key: str, most: int) -> list[int]:
    v = b.get(key)
    if not isinstance(v, list) or not 0 < len(v) <= most or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in v):
        raise Invalid(f"{key} must be a list of 1 to {most} film ids")
    return list(dict.fromkeys(v))


# ------------------------------------------------------------------------------------------ GET
def status(q):
    return {**bitstream.status(), "tools": auditor.tools(), "rooms": len(db.profiles()), "files": len(db.files())}


def profile(q):
    return {"rooms": db.profiles(), "using": auditor.rooms(), "flags": auditor.FLAGS, "answers": auditor.ANSWERS, "states": auditor.STATES}


def library(q):
    """One line per copy: the full findings come with /film/{id}/presentation."""
    out = []
    for r in auditor.library():
        f = r["facts"] or {}
        rooms = [{"id": x["id"], "name": x["name"], "state": x["state"], "grade": x["grade"], "score": x["score"], "confidence": x["confidence"],
                  "worst": next((y["text"] for y in sorted(x["findings"], key=lambda y: -y["cost"]) if y["level"] in ("warn", "bad")), "")} for x in r["rooms"]]
        rate = r["rooms"][0]["bitrate"]
        out.append({k: r[k] for k in ("file_id", "tmdb", "title", "year", "file", "gb", "scans")} | {
            "rooms": rooms, "height": f.get("height"), "width": f.get("width"), "codec": f.get("video_codec"), "hdr": f.get("hdr"), "dv_profile": f.get("dv_profile"),
            "bitrate": rate, "sound": r["rooms"][0]["sound"], "shape": r["shape"] and {k: r["shape"].get(k) for k in ("kind", "ratio", "ratios")},
            "subs": r["subs"], "deep": r["deep"] and {k: r["deep"].get(k) for k in ("shot_median_s", "lra", "dark_pct", "strip")}})
    return {"files": out, "tools": auditor.tools(), "counts": db.counts(), "rooms": auditor.rooms()}


def film(q, tid, what):
    if what == "dossier":
        return programmer.dossier(tid)
    copies = auditor.film(tid)
    who = forensics.known(tid)
    return {"film": who, "copies": copies, "status": "measured" if any(c["facts"] for c in copies) else "not measured yet" if copies else "not in your library",
            "tools": auditor.tools()}


def double_bills(q):
    return programmer.double_bills(_int(q, "budget", 240, 60, 720), _str(q, "mode", "lineage"), _int(q, "intermission", 15, 0, 90),
                                   _int(q, "max_sub_min", None, 0, 720), _str(q, "source", "all_unseen"), _int(q, "with", None, 1, 2 ** 53), _int(q, "n", 12, 1, 30))


def lineage(q):
    a = _int(q, "from", None, 1, 2 ** 53)
    if a is None:
        raise Invalid("from is missing")
    b = _int(q, "to", None, 1, 2 ** 53)
    if b is not None:
        return programmer.path(a, b, _int(q, "longest", 6, 1, 8))
    source = _str(q, "source", "all_unseen")
    if source not in programmer.SOURCES:
        raise Invalid("source isn't one of the choices")
    return programmer.chain(a, _int(q, "length", 6, 2, 12), source)


def route(q):
    return programmer.route(_int(q, "max_min", 120, 60, 400), _str(q, "load", "heavy"), _str(q, "pace", "any"), _str(q, "avoid_dark") == "1",
                            _str(q, "ready"), _str(q, "source", "all_unseen"), _int(q, "n", 24, 1, 60))


def find(q):
    """Films in the local catalogue whose title holds these words, best known first. No request leaves this PC."""
    want = " ".join(_str(q, "q").lower().split())
    if len(want) < 2:
        return {"results": []}
    if len(want) > 100:
        raise Invalid("that's too long for a title")
    cat, seen, hits = nextup._cat(), nextup._seen(), {}
    for title, films in nextup._title_index().items():
        if want in title:
            for _, tid in films:
                exact = 2 if title == want else 1 if title.startswith(want) else 0
                hits[tid] = max(hits.get(tid, 0), exact)
    top = sorted(hits, key=lambda i: (-hits[i], -(cat[f"m{i}"].get("vote_count") or 0), i))[:10]
    return {"results": [{"id": i, "t": cat[f"m{i}"].get("title"), "y": programmer.year(cat[f"m{i}"]), "seen": i in seen} for i in top]}


def chemistry(q):
    return forensics.chemistry(_str(q, "role") or None, _int(q, "person", None, 1, 2 ** 53), _int(q, "n", 60, 1, 500))


def drift(q):
    return forensics.drift()


def reevaluate(q):
    return forensics.reevaluate(n=_int(q, "n", 40, 1, 200))


def debriefs(q):
    return forensics.debriefs()


def programs(q):
    out = db.programs()
    for p in out:
        for i in p["items"]:
            i["film"] = forensics.known(i["tmdb"])
    return {"programs": out}


GETS = {"status": status, "profile": profile, "library": library, "double-bills": double_bills, "lineage": lineage, "route": route, "find": find,
        "chemistry": chemistry, "drift": drift, "reevaluate": reevaluate, "debriefs": debriefs, "programs": programs}


# ------------------------------------------------------------------------------------------ POST
def save_profile(b):
    if "delete" in b:
        if not db.delete_profile(_need(b, "delete")):
            raise Unknown("no such room")
    else:
        p = auditor.clean_profile(b)
        if any(x["name"].lower() == p["name"].lower() and x["id"] != p["id"] for x in db.profiles()):
            raise Invalid("you already have a room with that name")
        try:
            db.save_profile(p)
        except LookupError as e:
            raise Unknown(str(e)) from None
    programmer.forget_library()
    return profile({})


def scan(b):
    """quick: find your files and read the basics of each. deep: whole films, only the ones named. stop: forget the queue."""
    what = b.get("what")
    if what == "stop":
        return {"stopped": db.stop_queued()}
    if what == "deep":
        ids = _ids(b, "films", 20)
        files = []
        for tid in ids:
            forensics.known(tid)
            mine = db.files(tid)
            if not mine:
                raise Unknown(f"film {tid} isn't among your scanned files")
            files += [f["id"] for f in mine]
        kinds = ["facts", "aspect", "deep"]
    elif what == "quick":
        try:
            auditor.sync_library()
        except Exception as e:                   # Plex off, no token, or a library on another PC
            LOG.info("craft: the library couldn't be read: %s", e)
            return 503, {"status": "unavailable", "error": f"your Plex library couldn't be read: {type(e).__name__}", "tools": auditor.tools()}
        files, kinds = [f["id"] for f in db.files()], list(bitstream.QUICK)
    else:
        raise Invalid("what must be quick, deep or stop")
    n = auditor.ask(files, kinds, b.get("again") is True)
    programmer.forget_library()
    missing = [k for k, v in auditor.tools().items() if v == "unavailable"]
    return 202, {"queued": n, "files": len(files), "tools": auditor.tools(), "status": "unavailable" if missing else "queued"}


def save_program(b):
    kind, title = b.get("kind"), b.get("title")
    if kind not in ("double_bill", "chain"):
        raise Invalid("kind must be double_bill or chain")
    if not isinstance(title, str) or not title.strip() or len(title) > 160:
        raise Invalid("a programme needs a title (up to 160 characters)")
    ids = _ids(b, "films", 12)
    if len(ids) != 2 if kind == "double_bill" else len(ids) < 2:
        raise Invalid("a double bill is two different films, a chain is at least two")
    gap = b.get("intermission", 0)
    if isinstance(gap, bool) or not isinstance(gap, int) or not 0 <= gap <= 90:
        raise Invalid("intermission must be 0 to 90 minutes")
    for tid in ids:
        programmer.record(tid)
    if kind == "double_bill":
        if not programmer.may_pair(*ids):
            raise Invalid("a double bill can't be two films by one director or from one series")
        allowed = set(programmer.eligible())
        if bad := [i for i in ids if i not in allowed]:
            raise Invalid(f"film {bad[0]} can't be programmed: you've seen it, or it's one of the kinds you never want")
    # the links come from the catalogue again, never from the browser
    items = [{"tmdb": t, "gap_min": gap if n else 0, "link": {"links": programmer.pair_links(ids[n - 1], t)} if n else {}} for n, t in enumerate(ids)]
    db.save_program(kind, title.strip(), {"intermission": gap}, items)
    return programs({})


def _delete(fn, what):
    def go(b):
        if not fn(_need(b, "id")):
            raise Unknown(f"no such {what}")
        return debriefs({}) if what == "debrief" else programs({})
    return go


POSTS = {"profile": save_profile, "scan": scan, "debrief": lambda b: forensics.save_debrief(b), "debrief/delete": _delete(db.delete_debrief, "debrief"),
         "programs": save_program, "programs/delete": _delete(db.delete_program, "programme")}


# ------------------------------------------------------------------------------------------ the door
def _answer(fn, *a) -> tuple[int, dict]:
    try:
        r = fn(*a)
        return r if isinstance(r, tuple) else (200, r)
    except Unknown as e:
        return 404, {"error": str(e)}
    except Invalid as e:
        return 400, {"error": str(e)}
    except FileNotFoundError:
        return 503, {"status": "unavailable", "error": "the app has no data yet: run a retrain first"}
    except Exception as e:
        LOG.exception("craft request failed")
        return 502, {"error": f"{type(e).__name__}: {e}"[:300]}


def get(path: str, query: dict) -> tuple[int, dict]:
    rest = path[len(PREFIX):].strip("/")
    bits = rest.split("/")
    if bits[0] == "film" and len(bits) == 3 and bits[2] in ("presentation", "dossier"):
        if not bits[1].isdigit() or len(bits[1]) > 15:
            return 400, {"error": "the film id must be a number"}
        return _answer(film, query, int(bits[1]), bits[2])
    fn = GETS.get(rest)
    return _answer(fn, query) if fn else (404, {"error": "unknown endpoint"})


def post(path: str, body: dict) -> tuple[int, dict]:
    fn = POSTS.get(path[len(PREFIX):].strip("/"))
    return _answer(fn, body) if fn else (404, {"error": "unknown endpoint"})
