"""How well a film file suits each room you watch in.

A room is a list of yes / no / unverified answers about what its player, screen and sound can handle. Every finding
says which fact it came from. "Unverified" never lowers a grade: it lowers the confidence shown beside it.
Bitrate is judged by a rule of thumb (see ``bitrate``), and the original theatrical aspect ratio isn't in the local
catalogue, so it is always "unverified".
"""
from __future__ import annotations

import logging
from pathlib import Path

from ..acquire import probe
from . import bitstream, db

LOG = logging.getLogger(__name__)

FLAGS = {"dolby_vision": "Dolby Vision", "dv_profile7": "Dolby Vision from discs (profile 7)", "hdr10": "HDR10", "hdr10plus": "HDR10+",
         "av1": "AV1 video in hardware", "truehd": "Dolby TrueHD", "dts_hd": "DTS-HD Master Audio", "dts": "DTS", "atmos": "Dolby Atmos"}
ANSWERS = ("yes", "no", "unverified")
STATES = ("ready", "planned", "off")
DEFAULT = {"id": None, "name": "Example room", "state": "ready", "screen_in": None, "notes": "", "generic": True,
           "flags": {**{k: "unverified" for k in FLAGS}, "hdr10": "yes", "channels": 2}}
UNVERIFIED = "unverified"
LENGTH_OFF = 0.10                       # further than this from the listed runtime is worth a look
HOLLOW_4K = 3                           # Mb/s: under this, a 4K file holds no more than an ordinary small copy

# How much picture each codec gets out of a bit, against H.264.
CODEC = {"h264": 1.0, "hevc": 1.6, "av1": 2.0, "vp9": 1.5, "vc1": 0.9, "mpeg2video": 0.55, "mpeg4": 0.8}
RULE = "rule of thumb: bits per pixel, adjusted for codec and for film grain in older films"


class Invalid(ValueError):
    """The request makes no sense: a 400."""


def clean_profile(b: dict) -> dict:
    name = b.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 60:
        raise Invalid("a room needs a name (up to 60 characters)")
    state = b.get("state", "ready")
    if state not in STATES:
        raise Invalid(f"state must be one of {', '.join(STATES)}")
    given = b.get("flags")
    if not isinstance(given, dict):
        raise Invalid("flags must be an object")
    if extra := set(given) - set(FLAGS) - {"channels"}:
        raise Invalid(f"unknown flags: {', '.join(sorted(map(str, extra)))[:100]}")
    flags = {k: given.get(k, UNVERIFIED) for k in FLAGS}
    if any(v not in ANSWERS for v in flags.values()):
        raise Invalid("each flag must be yes, no or unverified")
    ch = given.get("channels", 2)
    if isinstance(ch, bool) or not isinstance(ch, int) or not 1 <= ch <= 16:
        raise Invalid("channels must be a whole number from 1 to 16")
    size = b.get("screen_in")
    if size is not None and (isinstance(size, bool) or not isinstance(size, (int, float)) or not 3 <= size <= 600):
        raise Invalid("screen_in must be a size in inches")
    notes = b.get("notes") or ""
    if not isinstance(notes, str) or len(notes) > 500:
        raise Invalid("notes must be text (up to 500 characters)")
    pid = b.get("id")
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
        raise Invalid("id must be a number")
    return {"id": pid, "name": name.strip(), "state": state, "screen_in": size, "flags": {**flags, "channels": ch}, "notes": notes.strip()}


def rooms() -> list[dict]:
    """Your rooms, or one generic example until you add one."""
    mine = [p for p in db.profiles() if p["state"] != "off"]
    return mine or [DEFAULT]


# ------------------------------------------------------------------------------------------ grading
def _find(area: str, level: str, text: str, cost: int = 0) -> dict:
    return {"area": area, "level": level, "text": text, "cost": cost}


def bitrate(f: dict, year: int | None) -> dict | None:
    """Bits per pixel, in H.264 terms. Film grain in older films needs more bits for the same look."""
    w, h, bps = f.get("width"), f.get("height"), f.get("video_bps")
    if not (w and h and bps):
        return None
    fps = f.get("fps") or 24
    bpp = bps / (w * h * fps)
    era = 1.35 if year and year <= 1999 else 1.15 if year and year <= 2009 else 1.0
    eff = bpp * CODEC.get(f.get("video_codec") or "", 1.0) / era
    level = "excellent" if eff >= .25 else "good" if eff >= .12 else "thin" if eff >= .07 else "starved"
    return {"mbps": round(bps / 1e6, 1), "bpp": round(bpp, 3), "effective": round(eff, 3), "level": level,
            "exact": bool(f.get("video_bps_exact")), "rule": RULE}


def track(a: dict) -> dict:
    """What an audio track is, which room flag it needs, and whether it's lossless."""
    c, prof = a.get("codec") or "", str(a.get("profile") or "")
    atmos = "atmos" in prof.lower() or "joc" in prof.lower()
    if c in ("truehd", "mlp"):
        name, need, clear = "TrueHD", "truehd", True
    elif c == "dts" and "MA" in prof:
        name, need, clear = "DTS-HD MA", "dts_hd", True
    elif c == "dts":
        name, need, clear = prof or "DTS", "dts", False
    elif c in ("flac", "alac") or c.startswith("pcm"):
        name, need, clear = c.split("_")[0].upper(), None, True
    else:
        name, need, clear = {"eac3": "Dolby Digital Plus", "ac3": "Dolby Digital", "aac": "AAC", "opus": "Opus"}.get(c, c.upper() or "unknown"), None, False
    ch = a.get("channels") or 0
    size = {1: "mono", 2: "stereo", 6: "5.1", 7: "6.1", 8: "7.1"}.get(ch, f"{ch} channels" if ch else "")
    return {"name": f"{name}{' Atmos' if atmos else ''} {size}".strip(), "need": need, "lossless": clear, "atmos": atmos, "channels": ch}


def _sound(f: dict, flags: dict) -> tuple[list[dict], dict | None]:
    tracks = [{**track(a), "n": n + 1, "lang": a.get("lang")} for n, a in enumerate(f.get("audio") or []) if not a.get("commentary")]
    if not tracks:
        return [_find("sound", "bad", "No audio track found", 40)], None
    # tracks in the first track's language: a dub is never "better sound"
    same = [t for t in tracks if t["lang"] == tracks[0]["lang"]]

    def ok(t):
        if t["need"] == "dts_hd" and flags["dts_hd"] != "yes":        # DTS-HD carries plain DTS inside for older gear
            return "core" if flags["dts"] == "yes" and flags["dts_hd"] == "no" else flags["dts_hd"]
        return flags[t["need"]] if t["need"] else "yes"
    rank = {"yes": 3, UNVERIFIED: 2, "core": 1, "no": 0}
    best = max(same, key=lambda t: (rank[ok(t)] > 0, t["lossless"] and ok(t) in ("yes", UNVERIFIED), rank[ok(t)], t["channels"], -t["n"]))
    out, state = [], ok(best)
    if state == "yes":
        out.append(_find("sound", "ok", f"{best['name']} plays as it is" + (", lossless" if best["lossless"] else ""), 0 if best["lossless"] else 6))
    elif state == "core":
        out.append(_find("sound", "warn", f"{best['name']}: this room plays the plain DTS inside it, not the lossless part", 8))
    elif state == "no":
        out.append(_find("sound", "warn", f"{best['name']} isn't supported here: Plex will convert the sound", 14))
    else:
        out.append(_find("sound", UNVERIFIED, f"{best['name']}: not verified that this room plays it without converting"))
    if best["n"] != 1:
        out.append(_find("sound", "info", f"Pick audio track {best['n']}: the first one ({same[0]['name']}) suits this room less"))
    if best["atmos"] and flags["atmos"] != "yes":
        out.append(_find("sound", "info" if flags["atmos"] == "no" else UNVERIFIED,
                         "Atmos height sound plays as ordinary surround here" if flags["atmos"] == "no" else "Atmos: not verified for this room"))
    if best["channels"] > flags["channels"] and not (best["atmos"] and flags["atmos"] == "yes"):   # Atmos fits itself to the speakers
        out.append(_find("sound", "info", f"{best['channels']} channels are mixed down to this room's {flags['channels']}"))
    return out, best


def _same_film(f: dict, film: dict | None) -> list[dict]:
    """Is it the film, in its own language? ``film``: its catalogue entry."""
    out = []
    kind, why = probe.dubbed([a.get("lang") or "und" for a in f.get("audio") or [] if not a.get("commentary")], film)
    if kind == "dub":
        out.append(_find("sound", "bad", f"Dubbed: {why}", 60))
    elif kind:
        out.append(_find("sound", UNVERIFIED, f"Check the language: {why}. Some films made abroad were shot in English"))
    want, got = (film or {}).get("runtime"), (f.get("duration_s") or 0) / 60
    if want and got and abs(got - want) > LENGTH_OFF * want:
        out.append(_find("picture", UNVERIFIED, f"Runs {got:.0f} minutes, but the film is listed at {want:.0f}: another cut, part of the film, or a different film"))
    return out


def grade(f: dict | None, year: int | None, room: dict, shape: dict | None = None, film: dict | None = None) -> dict:
    """The file's grade in one room, with every reason. ``f``: the ffprobe facts (bitstream.facts). ``film``: its catalogue
    entry, to check the language and length."""
    if not f:
        return {"grade": UNVERIFIED, "score": None, "confidence": "none", "findings": [], "sound": None, "bitrate": None}
    if f.get("blank_pct"):
        return {"grade": "F", "score": 0, "confidence": "high", "sound": None, "bitrate": None, "findings": [
            _find("picture", "bad", f"About {f['blank_pct']}% of this file is empty: it looks like an unfinished download", 100)]}
    fl, out = room["flags"], _same_film(f, film)
    # light range
    hdr, p = f.get("hdr"), f.get("dv_profile")
    has10 = hdr == "hdr10" or hdr == "dv" and (p in (7, 8) and f.get("dv_compat") in (1, 6) or p == 7)
    if hdr == "dv" and p == 5:
        if fl["dolby_vision"] == "yes":
            out.append(_find("picture", "ok", "Dolby Vision profile 5 plays here"))
        else:
            out.append(_find("picture", "bad" if fl["dolby_vision"] == "no" else UNVERIFIED,
                             "Dolby Vision profile 5 has no HDR10 fallback: without Dolby Vision the colours come out wrong",
                             55 if fl["dolby_vision"] == "no" else 0))
    elif hdr == "dv":
        works = fl["dolby_vision"]
        if p == 7 and works == "yes":
            works = fl["dv_profile7"]
        if works == "yes":
            out.append(_find("picture", "ok", f"Dolby Vision (profile {p or '?'}) plays here"))
        elif not has10:
            out.append(_find("picture", UNVERIFIED if works == UNVERIFIED else "warn", f"Dolby Vision profile {p or '?'} without a known HDR10 fallback",
                             0 if works == UNVERIFIED else 20))
        elif works == UNVERIFIED:
            out.append(_find("picture", UNVERIFIED, f"Dolby Vision profile {p}: not verified for this room; it falls back to HDR10"))
        else:
            out.append(_find("picture", "info", f"Dolby Vision profile {p} plays as HDR10 here", 3))
    if hdr == "hlg":
        out.append(_find("picture", UNVERIFIED, "HLG high dynamic range: not verified for this room"))
    if has10 and fl["hdr10"] != "yes" and not (hdr == "dv" and fl["dolby_vision"] == "yes"):
        out.append(_find("picture", "warn" if fl["hdr10"] == "no" else UNVERIFIED,
                         "HDR10 has to be converted to ordinary range here" if fl["hdr10"] == "no" else "HDR10: not verified for this room",
                         20 if fl["hdr10"] == "no" else 0))
    elif hdr == "hdr10":
        out.append(_find("picture", "ok", "HDR10 plays here"))
    if f.get("hdr10plus") and fl["hdr10plus"] != "yes":
        out.append(_find("picture", "info" if fl["hdr10plus"] == "no" else UNVERIFIED, "HDR10+ scene data is ignored here; it plays as HDR10"
                         if fl["hdr10plus"] == "no" else "HDR10+: not verified for this room; it falls back to HDR10"))
    elif f.get("hdr10plus"):
        out.append(_find("picture", "ok", "HDR10+ plays here"))
    if not hdr:
        out.append(_find("picture", "info", "Ordinary range (no HDR in this file)"))
    # codec, size and bitrate
    if f.get("video_codec") == "av1" and fl["av1"] != "yes":
        out.append(_find("picture", "bad" if fl["av1"] == "no" else UNVERIFIED, "AV1 isn't decoded in hardware here: Plex has to convert the picture"
                         if fl["av1"] == "no" else "AV1: not verified for this room", 30 if fl["av1"] == "no" else 0))
    w, h = f.get("width") or 0, f.get("height") or 0
    size, cost = ("4K", 0) if w >= 3000 or h >= 1700 else ("1080p", 8) if w >= 1700 or h >= 900 else ("720p", 20) if w >= 1100 or h >= 650 else ("standard definition", 35)
    if w or h:
        out.append(_find("picture", "ok" if cost < 10 else "warn", f"{size} picture ({w}×{h})", cost))
    else:
        out.append(_find("picture", UNVERIFIED, "Picture size unknown"))
    rate = bitrate(f, year)
    if rate:
        cost = {"excellent": 0, "good": 4, "thin": 14, "starved": 26}[rate["level"]]
        out.append(_find("picture", "ok" if cost < 10 else "warn", f"{rate['mbps']} Mb/s is {rate['level']} for this codec, size and era ({'measured' if rate['exact'] else 'estimated from the file size'}; a rule of thumb)", cost))
        if size == "4K" and rate["level"] == "starved":
            out.append(_find("picture", "warn", "4K in size only: far too little data for 4K detail, so it may be a smaller picture blown up", 10 if rate["mbps"] < HOLLOW_4K else 0))
    else:
        out.append(_find("picture", UNVERIFIED, "Bitrate unknown"))
    sound, best = _sound(f, fl)
    out += sound
    if shape and shape.get("kind") == "variable":
        out.append(_find("shape", "info", f"The picture changes shape: {' and '.join(f'{r:.2f}:1' for r in shape['ratios'])} (as IMAX scenes do)"))
    elif shape and shape.get("kind") == "constant":
        out.append(_find("shape", "info", f"Constant {shape['ratio']:.2f}:1 picture"))
    out.append(_find("shape", UNVERIFIED, "Original theatrical aspect ratio: not in local catalog"))
    if f.get("subs") and not any(s["text"] for s in f["subs"]):
        out.append(_find("subtitles", "info", "Subtitles are pictures, not text: some players make Plex convert the video to show them"))
    score = max(0, 100 - sum(x["cost"] for x in out))
    unknown = sum(x["level"] == UNVERIFIED and x["area"] != "shape" for x in out)
    return {"grade": "A" if score >= 90 else "B" if score >= 78 else "C" if score >= 62 else "D" if score >= 45 else "F", "score": score,
            "confidence": "high" if not unknown else "medium" if unknown == 1 else "low", "findings": out,
            "sound": best["name"] if best else None, "bitrate": rate}


# ------------------------------------------------------------------------------------------ your library
def sync_library() -> int:
    """Learn which film files exist, from Plex. Only file sizes and dates are read here."""
    from ..acquire import audit
    from ..acquire.plex import Plex
    from ..acquire.settings import load
    s = load()
    rows = []
    for m in audit.plex_items(Plex(s.plex_url, s.plex_token)):
        if not m.get("file"):
            continue
        try:
            st = Path(m["file"]).stat()
        except OSError:
            continue                              # Plex runs elsewhere, or the file has gone
        rows.append({"path": str(m["file"]), "tmdb": m.get("tmdb"), "title": m.get("title"), "year": m.get("year"),
                     "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    if not rows:
        raise LookupError("Plex listed no film files this PC can read")
    return db.upsert_files(rows)


def _catalog() -> dict:
    from ..acquire import jobs
    try:
        return jobs._catalog()
    except Exception as e:                        # without it, language and length just aren't checked
        LOG.warning("craft: the film catalogue couldn't be read: %s", e)
        return {}


def _reports(files: list[dict]) -> list[dict]:
    by: dict[int, dict] = {}
    for s in db.scans():
        by.setdefault(s["file_id"], {})[s["kind"]] = s
    rs, out, cat = rooms(), [], _catalog()
    for m in files:
        sc = by.get(m["id"], {})

        def done(kind):
            s = sc.get(kind)
            fresh = s and s["status"] == "done" and s["size"] == m["size"] and s["mtime_ns"] == m["mtime_ns"]
            return s["result"] if fresh else None
        f, shape, subs, deep = (done(k) for k in ("facts", "aspect", "subs", "deep"))
        load = (subs or {}).get("measured") or (deep or {}).get("subs")
        out.append({"file_id": m["id"], "tmdb": m["tmdb"], "title": m["title"], "year": m["year"], "file": Path(m["path"]).name,
                    "gb": round(m["size"] / 1e9, 1), "facts": f, "shape": shape, "subs": load, "subs_why": (subs or {}).get("why"), "deep": deep,
                    "scans": {k: {"status": s["status"], "progress": s["progress"], "note": s["note"]} for k, s in sc.items()},
                    "rooms": [{"id": r["id"], "name": r["name"], "state": r["state"], **grade(f, m["year"], r, shape, cat.get(f"m{m['tmdb']}"))} for r in rs]})
    return out


def library() -> list[dict]:
    return _reports(db.files())


def film(tmdb: int) -> list[dict]:
    """Reports on every copy you own of this film."""
    return _reports(db.files(tmdb))


ORDER = {"A": 5, "B": 4, "C": 3, "D": 2, "F": 1, UNVERIFIED: 0}


def best_room(report: dict) -> dict:
    """The best grade in a room that's ready now (a planned one can't show you a film yet)."""
    ready = [r for r in report["rooms"] if r["state"] == "ready"] or report["rooms"]
    return max(ready, key=lambda r: (ORDER[r["grade"]], r["score"] or 0))


def ask(file_ids: list[int], kinds: list[str], force: bool = False) -> int:
    n = db.queue(file_ids, {k: bitstream.KINDS[k] for k in kinds}, force)
    bitstream.start(force=True)
    return n


def tools() -> dict:
    return {"ffprobe": "available" if probe.ffprobe_path() else "unavailable", "ffmpeg": "available" if probe.ffmpeg_path() else "unavailable"}
