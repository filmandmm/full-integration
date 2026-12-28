"""The repertory programmer: double bills, chains of films linked by the people who made them, a filter for how much
attention you have tonight, and a spoiler-free page about a film before you watch it.

Everything recommended passes ``eligible``: unseen, inside poolrules (features only, no TV, concerts, specials...), none
of what autopilot never picks (animation, family films...), and nothing your Profile blocks. A double bill never pairs
two films by the same director, or two films of one series. Every link names the credit or graph edge it comes from.
Synopses, taglines and keywords are never sent: they give plots away.
"""
from __future__ import annotations

import heapq
import threading
import time
from collections import defaultdict

from .. import nextup, taste
from . import auditor
from .auditor import Invalid

ROLES = {"director": "director", "dop": "cinematographer", "editor": "editor", "composer": "composer", "writer": "writer",
         "production_design": "production designer", "sound": "sound designer", "sound_mix": "sound mixer"}
CRAFT = tuple(r for r in ROLES if r != "director")
MODES = {"lineage": "The same craftsperson on two films by different directors",
         "shared_craft_opposite_tone": "The same craftsperson at both ends of the mood scale",
         "formal_plus_palate_cleanser": "A slow, demanding film, then a quick, lighter one"}
SOURCES = ("all_unseen", "plex_only")
LOADS = ("none", "light", "medium", "heavy")
PACES = ("any", "slow", "middle", "fast")
SLOW, FAST = 0.4, 1.3                       # the same cut-offs Discover uses for art-house and kinetic films
FORMAL, BRISK = 0.0, 0.9                    # a palate-cleanser bill: The Spirit of the Beehive sits near 0
# A cinematographer or editor in common says more about how two films look and move than a sound mixer does.
WEIGHT = {"dop": .4, "editor": .35, "production_design": .3, "composer": .3, "writer": .2, "sound": .15, "sound_mix": .05}
LOVED = 4.5
FINDABLE = 60                               # Discover's own floor for a film you'd still have to get
_C: dict = {}
_L = threading.Lock()


class Unknown(LookupError):
    """No such film in the local catalogue: a 404."""


# ------------------------------------------------------------------------------------------ the catalogue
def record(tid: int) -> dict:
    c = nextup._cat().get(f"m{tid}")
    if not c:
        raise Unknown(f"film {tid} isn't in the local catalogue")
    return c


def year(c: dict) -> int | None:
    try:
        return int(str(c.get("year") or c.get("release_date") or "")[:4]) or None
    except ValueError:
        return None


def crew(c: dict) -> dict[str, list]:
    got = nextup._lit(c.get("crew"), {})
    return {r: [(int(p[0]), str(p[1])) for p in got.get(r) or []] for r in ROLES}


def directors(tid: int) -> set[int]:
    return {p for p, _ in crew(nextup._cat().get(f"m{tid}") or {})["director"]}


def runtime(c: dict) -> int:
    try:
        return int(float(c.get("runtime") or 0))
    except (TypeError, ValueError):
        return 0


def tone(tid: int) -> float:
    return nextup._tone(taste.features(tid))


def _predictions() -> dict[int, float]:
    p = nextup._embeddings()["pool"]
    return dict(zip(map(int, p["ids"]), map(float, p["mu"])))


def _index() -> dict[int, list[tuple[int, str]]]:
    """person id -> [(film id, role)] over the whole catalogue, rebuilt when the catalogue is."""
    cat = nextup._cat()
    if _C.get("idx_cat") is not cat:
        by: dict[int, list] = defaultdict(list)
        names: dict[int, str] = {}
        for c in cat.values():
            if c.get("media") != "movie":
                continue
            for role, people in crew(c).items():
                for pid, name in people:
                    by[pid].append((int(c["id"]), role))
                    names[pid] = name
        _C.update(idx_cat=cat, idx=dict(by), names=names)
    return _C["idx"]


def _graph() -> dict:
    from ..graph import GRAPH_FILE, load_graph
    t = GRAPH_FILE.stat().st_mtime if GRAPH_FILE.exists() else 0
    if _C.get("graph_t") != t:
        g = load_graph()
        both: dict[int, dict[int, float]] = defaultdict(dict)
        for a, near in g.items():
            for b, w in near:
                both[a][b] = both[b][a] = max(w, both[a].get(b, 0))
        _C.update(graph=both, graph_t=t)
    return _C["graph"]


# ------------------------------------------------------------------------------------------ what may be recommended
def why_not(tid: int, rules, seen: set[int], blocked: set[int], wanted: set[str], saved: set[int], owned: bool = False) -> str:
    """Why this film may not be recommended, or ""."""
    from ..acquire import autopilot
    c = nextup._cat().get(f"m{tid}")
    if not c:
        return "not in the local catalogue"
    if tid in seen:
        return "seen"
    if tid in blocked:
        return "blocked by your Profile"
    if why := rules.reason_excluded(c, tid in saved):
        return why
    if not owned and not nextup.findable(c, FINDABLE):
        return "too obscure to find"
    f = {"id": tid, "t": c.get("title"), "g": nextup._lit(c.get("genres"), []), "l": c.get("lang"),
         "c": autopilot._home_first(nextup._lit(c.get("countries"), []), c.get("lang"))}
    return autopilot._never(f, wanted)


def eligible(source: str = "all_unseen") -> list[int]:
    """Every film that may be recommended. Worked out again when you've seen something, or a rule or the model changed."""
    from ..explore import _watchlist
    from ..poolrules import Rules
    emb, cat, seen = nextup._embeddings(), nextup._cat(), nextup._seen()
    if source == "plex_only":
        from ..acquire import autopilot
        ids = sorted(i for i in autopilot.owned_unwatched() if not (((_measured(i) or {}).get("facts") or {}).get("blank_pct")))          # raises when Plex can't be reached: "nothing owned" would be a lie
    else:
        ids = [int(i) for i in emb["pool"]["ids"]]
    rules_now = taste.load()
    key = (source, id(cat), nextup._C.get("bundle_t"), rules_now["updated"], hash(frozenset(seen)), hash(tuple(ids)))
    with _L:
        hit = _C.get("ok", {}).get(source)
        if hit and hit[0] == key:
            return hit[1]
        if _C.get("rules_for") != (id(cat), hash(frozenset(seen))):
            _C.update(rules_for=(id(cat), hash(frozenset(seen))), rules=Rules(cat, seen))
        blocked = set(taste.pool_adjustments(ids)["blocked"])
        wanted, saved = {r["key"] for r in rules_now["rules"] if r["w"] > 0}, _watchlist()
        out = [i for i in ids if not why_not(i, _C["rules"], seen, blocked, wanted, saved, source == "plex_only")]
        _C.setdefault("ok", {})[source] = (key, out)
        return out


# ------------------------------------------------------------------------------------------ how a film is read
def _measured(tid: int) -> dict | None:
    """What the scanner has measured for a film you own, best copy first."""
    if "own" not in _C or time.time() - _C["own"][0] > 10:
        by: dict[int, dict] = {}
        for r in auditor.library():
            old = by.get(r["tmdb"])
            if r["tmdb"] and (old is None or (auditor.best_room(r)["score"] or 0) > (auditor.best_room(old)["score"] or 0)):
                by[r["tmdb"]] = r
        _C["own"] = (time.time(), by)
    return _C["own"][1].get(tid)


def forget_library() -> None:
    _C.pop("own", None)


def subtitle_load(tid: int, c: dict) -> dict:
    """How much reading a film asks. English films count as none; others are measured when a text subtitle was read,
    and otherwise estimated from pace and genre, and labelled so."""
    m = _measured(tid)
    sub = m and m["subs"]
    if c.get("lang") == "en":
        return {"level": "none", "basis": "in English", "words_per_min": sub["words_per_film_min"] if sub else None}
    if sub:
        w = sub["words_per_film_min"]
        return {"level": "light" if w < 30 else "medium" if w < 65 else "heavy", "basis": "measured", "words_per_min": w,
                "wpm": sub["wpm"], "cps": sub["cps"], "no_subs_pct": sub["no_subs_pct"]}
    k, g = nextup.register(tid) or 0, set(nextup._lit(c.get("genres"), []))
    level = "light" if k < 0.2 else "heavy" if "Comedy" in g and k < FAST else "medium"
    return {"level": level, "basis": "estimated from pace and genre", "words_per_min": None}


def pace(tid: int) -> dict:
    m = _measured(tid)
    deep = m and m["deep"]
    k = nextup.register(tid)
    if deep:
        s = deep["shot_median_s"]
        return {"level": "slow" if s >= 7 else "fast" if s < 3 else "middle", "basis": "measured", "shot_median_s": s, "register": k}
    return {"level": "middle" if k is None else "slow" if k < SLOW else "fast" if k > FAST else "middle",
            "basis": "estimated from genre, form and running time", "register": k}


def card(tid: int, mu: dict[int, float] | None = None) -> dict:
    c = record(tid)
    p = (mu if mu is not None else _predictions()).get(tid)
    m = _measured(tid)
    best = m and auditor.best_room(m)
    poster = c.get("poster")
    return {"id": tid, "t": c.get("title"), "y": year(c), "p": poster if poster not in (None, "None") else None, "rt": runtime(c),
            "lang": c.get("lang"), "countries": nextup._lit(c.get("countries"), []), "genres": nextup._lit(c.get("genres"), []),
            "dir": [n for _, n in crew(c)["director"]][:2], "mu": round(p, 2) if p is not None else None,
            "tone": round(tone(tid), 2), "pace": pace(tid), "load": subtitle_load(tid, c),
            "file": {"grade": best["grade"], "score": best["score"], "room": best["name"]} if best else None}


# ------------------------------------------------------------------------------------------ links between two films
def anthology(tid: int) -> bool:
    """Three directors or more: usually short films by separate crews, so a shared credit says nothing about the whole."""
    return len(directors(tid)) >= 3


def craft_in_common(a: int, b: int) -> dict[int, float]:
    """Craftspeople on both films who directed neither, with how much the strongest shared role says."""
    if anthology(a) or anthology(b):
        return {}
    A, B, bosses = crew(record(a)), crew(record(b)), directors(a) | directors(b)
    ra, rb = defaultdict(set), defaultdict(set)
    for r in CRAFT:
        for src, d in ((A, ra), (B, rb)):
            for pid, _ in src[r]:
                d[pid].add(r)
    return {p: max(min(WEIGHT[x] for x in (r, q)) for r in ra[p] for q in rb[p]) for p in ra.keys() & rb.keys() - bosses}


def shared_crew(a: int, b: int, roles: tuple[str, ...] = CRAFT) -> list[dict]:
    """People credited in one of these roles on both films, rarest first."""
    A, B = crew(record(a)), crew(record(b))
    ra, rb = defaultdict(list), defaultdict(list)
    names = {}
    for r in roles:
        for src, d in ((A, ra), (B, rb)):
            for pid, n in src[r]:
                d[pid].append(r)
                names[pid] = n
    idx = _index()
    both = sorted(ra.keys() & rb.keys(), key=lambda p: (len(idx.get(p, ())), p))
    return [{"type": "crew", "person": names[p], "person_id": p, "roles": [[ROLES[r] for r in ra[p]], [ROLES[r] for r in rb[p]]],
             "source": "catalog credits"} for p in both]


def _graph_link(a: int, b: int) -> list[dict]:
    w = _graph().get(a, {}).get(b)
    return [{"type": "graph", "weight": round(w, 2), "source": "catalog graph (films TMDB lists together)"}] if w else []


def _era_link(a: int, b: int) -> list[dict]:
    ya, yb = year(record(a)), year(record(b))
    return [{"type": "era", "years": [ya, yb], "source": "catalog release years"}] if ya and yb and abs(ya - yb) <= 1 else []


# ------------------------------------------------------------------------------------------ double bills
def _collection(c: dict):
    v = nextup._lit(c.get("collection"), c.get("collection"))
    return str(v[0] if isinstance(v, list) and v else v.get("id") if isinstance(v, dict) else v) if v and v != "None" else None


def may_pair(a: int, b: int) -> bool:
    if a == b or directors(a) & directors(b):
        return False
    ca, cb = _collection(record(a)), _collection(record(b))
    return not (ca and ca == cb)


def double_bills(budget: int, mode: str = "lineage", intermission: int = 15, max_sub_min: int | None = None,
                 source: str = "all_unseen", with_film: int | None = None, n: int = 12) -> dict:
    """Ranked pairs whose running times plus the intermission fit ``budget`` minutes. ``max_sub_min``: at most this many
    minutes of films that aren't in English."""
    if mode not in MODES:
        raise Invalid(f"mode must be one of {', '.join(MODES)}")
    if source not in SOURCES:
        raise Invalid(f"source must be one of {', '.join(SOURCES)}")
    ok, mu = eligible(source), _predictions()
    if with_film is not None:
        record(with_film)                                # unknown: 404
        if with_film not in eligible("all_unseen") and with_film not in ok:
            raise Invalid("that film can't be programmed: you've seen it, or it's one of the kinds you never want")
        ok = [i for i in ok if i != with_film] + [with_film]
    room = budget - intermission
    cat = nextup._cat()
    info = {}
    for i in ok:
        c = cat[f"m{i}"]
        rt = runtime(c)
        if 0 < rt < room:
            info[i] = (rt, 0 if c.get("lang") == "en" else rt, mu.get(i, 3.0))

    def fits(a, b):
        return info[a][0] + info[b][0] <= room and (max_sub_min is None or info[a][1] + info[b][1] <= max_sub_min)

    def better(a, b):                                    # predicted enjoyment, and less of the evening left over
        return (info[a][2] + info[b][2]) / 2 - 0.004 * (room - info[a][0] - info[b][0])
    found: list[tuple[float, int, int]] = []
    if mode == "formal_plus_palate_cleanser":
        reg = {i: nextup.register(i) or 0 for i in info}
        a_side = sorted((i for i in info if reg[i] < FORMAL), key=lambda i: -info[i][2])[:200]
        light = {"Comedy", "Action", "Adventure", "Music", "Romance"}
        b_side = sorted((i for i in info if reg[i] > BRISK and info[i][0] <= 115 and tone(i) > 0
                         and light & set(nextup._lit(cat[f"m{i}"].get("genres"), []))), key=lambda i: -info[i][2])[:200]
        if with_film in info:
            a_side = [with_film] if reg[with_film] < FORMAL else a_side
            b_side = [with_film] if with_film not in a_side and reg[with_film] > BRISK else b_side
        for a in a_side:
            for b in b_side:
                if fits(a, b) and (with_film is None or with_film in (a, b)):
                    linked = max(craft_in_common(a, b).values(), default=0) or (0.25 if _graph_link(a, b) else 0)
                    if linked:                           # a credit or a graph link: sharing a year alone isn't a reason
                        found.append((better(a, b) + linked, a, b))
    else:
        opposite = mode == "shared_craft_opposite_tone"
        pairs = set()
        for pid, films in _index().items():
            mine = sorted({i for i, r in films if i in info and r != "director" and not anthology(i)}, key=lambda i: -info[i][2])[:40]
            if len(mine) < 2:
                continue
            for x, a in enumerate(mine):
                for b in mine[x + 1:]:
                    if (with_film is None or with_film in (a, b)) and fits(a, b):
                        pairs.add((min(a, b), max(a, b)))
        for a, b in pairs:
            gap = abs(tone(a) - tone(b)) if opposite else 0.0
            if opposite and (gap < 0.6 or tone(a) * tone(b) > 0):
                continue
            weight = max(craft_in_common(a, b).values(), default=0)
            if not weight:
                continue
            found.append((better(a, b) + weight + 0.3 * gap, a, b))
    found.sort(key=lambda x: (-x[0], x[1], x[2]))
    out, films, people = [], set(), set()
    for score, a, b in found:
        if len(out) >= n:
            break
        if (a in films or b in films) and with_film is None or with_film is not None and {a, b} - {with_film} & films or not may_pair(a, b):
            continue
        who = set(craft_in_common(a, b))
        if who & people:
            continue                                     # one bill per craftsperson
        first, second = sorted((a, b), key=lambda i: (nextup.register(i) or 0, -info[i][0]))
        links = pair_links(first, second)
        films |= {a, b}
        people |= who
        total = info[a][0] + info[b][0] + intermission
        out.append({"first": card(first, mu), "second": card(second, mu), "links": links, "intermission": intermission, "total_min": total,
                    "spare_min": budget - total, "sub_min": info[a][1] + info[b][1],
                    "contrast": {"pace": [nextup.register(first), nextup.register(second)], "tone": [round(tone(first), 2), round(tone(second), 2)]}})
    return {"mode": mode, "mode_text": MODES[mode], "budget": budget, "source": source, "considered": len(ok), "pairs": out,
            "order": "the slower film comes first"}


def pair_links(a: int, b: int) -> list[dict]:
    keep = craft_in_common(a, b)
    return [x for x in shared_crew(a, b) if x["person_id"] in keep] + _graph_link(a, b) + _era_link(a, b)


# ------------------------------------------------------------------------------------------ craft lineage
def path(a: int, b: int, longest: int = 6) -> dict:
    """The shortest chain of credits (or, failing that, graph links) between two films. Films in between are ones you've
    seen or could be recommended, never an excluded one."""
    record(a), record(b)
    seen, may = nextup._seen(), set(eligible())
    idx, graph, cat = _index(), _graph(), nextup._cat()
    # crew first: a graph link costs as much as two credits; directors count a little extra so craft leads
    best = {a: 0.0}
    prev: dict[int, tuple[int, dict]] = {}
    heap = [(0.0, 0, a)]
    done = set()
    while heap:
        cost, hops, at = heapq.heappop(heap)
        if at in done:
            continue
        done.add(at)
        if at == b:
            break
        if hops >= longest:
            continue
        nexts: dict[int, tuple[float, dict]] = {}
        for role, people in ({} if anthology(at) else crew(cat[f"m{at}"])).items():
            for pid, name in people:
                for f, r2 in idx.get(pid, ()):
                    if anthology(f):
                        continue
                    w = 1.3 if "director" in (role, r2) else 1.0 + 0.0005 * min(400, len(idx[pid]))
                    if f != at and (f not in nexts or w < nexts[f][0]):
                        nexts[f] = (w, {"type": "crew", "person": name, "person_id": pid, "roles": [[ROLES[role]], [ROLES[r2]]], "source": "catalog credits"})
        for f, w in graph.get(at, {}).items():
            if f not in nexts:
                nexts[f] = (2.0, {"type": "graph", "weight": round(w, 2), "source": "catalog graph (films TMDB lists together)"})
        for f, (w, link) in nexts.items():
            if f != b and f not in may and f not in seen or f"m{f}" not in cat:
                continue
            if cost + w < best.get(f, 1e9):
                best[f] = cost + w
                prev[f] = (at, link)
                heapq.heappush(heap, (cost + w, hops + 1, f))
    if a != b and b not in prev:
        return {"found": False, "note": f"no chain of {longest} links or fewer in the local catalogue", "films": [], "links": []}
    films, links, at = [b], [], b
    while at != a:
        at, link = prev[at]
        films.append(at)
        links.append(link)
    films.reverse(), links.reverse()
    return {"found": True, "films": _steps(films, seen), "links": _with_years(films, links)}


def _steps(films: list[int], seen: set[int]) -> list[dict]:
    mu, rated = _predictions(), nextup._embeddings()["rated"]
    return [{**card(i, mu), "seen": i in seen, "r": (rated.get(i) or {}).get("r")} for i in films]


def _with_years(films: list[int], links: list[dict]) -> list[dict]:
    ys = [year(record(i)) for i in films]
    return [{**x, "years_apart": abs(p - q) if p and q else None} for x, p, q in zip(links, ys, ys[1:])]


def chain(seed: int, length: int = 6, source: str = "all_unseen") -> dict:
    """Outward from one film: each next film shares a craftsperson with the last, by a director not used yet, and is unseen."""
    record(seed)
    ok, mu, idx, graph = set(eligible(source)), _predictions(), _index(), _graph()
    films, links, used_people, used_dirs = [seed], [], set(), set(directors(seed))
    while len(films) < length:
        at = films[-1]
        cands: dict[int, tuple[float, int | None]] = {}
        for role in CRAFT:
            for pid, _ in crew(record(at))[role]:
                if pid in used_people or pid in used_dirs:
                    continue
                for f, r in idx.get(pid, ()):
                    if r != "director" and f in ok and not anthology(f) and f not in films and not directors(f) & used_dirs:
                        s = mu.get(f, 3.0) + (0.1 if r == role else 0)
                        if f not in cands or s > cands[f][0]:
                            cands[f] = (s, pid)
        if not cands:
            cands = {f: (mu.get(f, 3.0), None) for f in graph.get(at, {}) if f in ok and f not in films and not directors(f) & used_dirs}
        if not cands:
            break
        f = max(cands, key=lambda i: (cands[i][0], i))
        pid = cands[f][1]
        link = next((x for x in shared_crew(at, f) if x["person_id"] == pid), None) if pid else _graph_link(at, f)[0]
        films.append(f)
        links.append(link)
        used_people.add(pid)
        used_dirs |= directors(f)
    return {"found": len(films) > 1, "films": _steps(films, nextup._seen()), "links": _with_years(films, links),
            "note": "" if len(films) == length else "no further unseen film shares a credit from here"}


# ------------------------------------------------------------------------------------------ how much attention you have
def route(max_min: int = 120, load: str = "heavy", want_pace: str = "any", avoid_dark: bool = False, min_grade: str = "",
          source: str = "all_unseen", n: int = 24) -> dict:
    if load not in LOADS or want_pace not in PACES or source not in SOURCES:
        raise Invalid("load, pace or source isn't one of the choices")
    if min_grade and min_grade not in ("A", "B", "C", "D"):
        raise Invalid("ready must be A, B, C or D")
    cat, mu, out, left = nextup._cat(), _predictions(), [], defaultdict(int)
    ids = sorted(eligible(source), key=lambda i: (-mu.get(i, 0), i))
    dirs: set[int] = set()
    for i in ids:
        c = cat[f"m{i}"]
        if not 0 < runtime(c) <= max_min:
            left["too long"] += 1
            continue
        if LOADS.index(subtitle_load(i, c)["level"]) > LOADS.index(load):
            left["too much reading"] += 1
            continue
        if want_pace != "any" and pace(i)["level"] != want_pace:
            left["another pace"] += 1
            continue
        m = _measured(i)
        if min_grade and (not m or auditor.ORDER[auditor.best_room(m)["grade"]] < auditor.ORDER[min_grade]):
            left["no copy that good, or not measured"] += 1
            continue
        dark = m and m["deep"] and m["deep"].get("dark_pct")
        if avoid_dark and dark is not None and dark >= 50 and not m["deep"]["hdr_scale"]:
            left["very dark picture"] += 1
            continue
        if len(out) < n and not directors(i) & dirs:       # one film per director
            dirs |= directors(i)
            out.append({**card(i, mu), "dark": {"pct": dark, "basis": "measured"} if dark is not None else {"pct": None, "basis": "unverified"}})
    return {"items": out, "considered": len(ids), "left_out": dict(left), "source": source}


# ------------------------------------------------------------------------------------------ before you watch
def dossier(tid: int) -> dict:
    """What to know before a film, without its story."""
    c, rated, cat, idx = record(tid), nextup._embeddings()["rated"], nextup._cat(), _index()
    y = year(c)
    people = []
    for role, ps in crew(c).items():
        for pid, name in ps[:4]:
            mine = {f: r for f, r in idx.get(pid, ()) if f != tid and (rated.get(f) or {}).get("r")}
            loved = sorted((f for f in mine if rated[f]["r"] >= LOVED), key=lambda f: (-rated[f]["r"], f))
            people.append({"role": ROLES[role], "name": name, "id": pid, "rated": len(mine),
                           "mean": round(sum(rated[f]["r"] for f in mine) / len(mine), 2) if mine else None,
                           "anchors": [{"id": f, "t": rated[f]["t"], "y": rated[f]["y"], "r": rated[f]["r"], "as": ROLES[mine[f]]} for f in loved[:4]]})
    same = [x for x in cat.values() if x.get("media") == "movie" and y and year(x) == y and x["id"] != tid]
    where = nextup._lit(c.get("countries"), [])
    yours = sorted((r for r in rated.values() if y and str(r.get("y"))[:4] == str(y) and r["id"] != tid and (r.get("r") or 0) >= LOVED),
                   key=lambda r: (-r["r"], r["id"]))
    known = sorted(same, key=lambda x: -(x.get("vote_count") or 0))[:5]
    copies = auditor.film(tid)
    return {"film": card(tid), "seen": tid in nextup._seen(), "rating": (rated.get(tid) or {}).get("r"),
            "context": {"year": y, "in_catalog": len(same), "same_country": sum(bool(set(where) & set(nextup._lit(x.get("countries"), []))) for x in same),
                        "yours": [{"id": r["id"], "t": r["t"], "r": r["r"]} for r in yours[:5]],
                        "widely_seen": [{"id": x["id"], "t": x["title"]} for x in known]},
            "people": people, "missing_roles": [ROLES[r] for r, ps in crew(c).items() if not ps],
            "copies": copies, "owned": bool(copies), "original_ratio": "unverified: not in local catalog",
            "left_out": "Synopsis, tagline and keywords are left out on purpose."}
