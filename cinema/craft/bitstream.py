"""What is really in your film files, read with ffprobe and ffmpeg (free, local). Files are only ever read.

Four scans, kept per file with a version, and redone only when the file or the scan changes:
  facts   ffprobe: codec, HDR, bitrate, audio and subtitle tracks (a fraction of a second)
  aspect  black bars measured in six short windows, so a film that opens up for IMAX scenes shows more than one ratio
  subs    reading speed from an English .srt beside the film
  deep    the whole film: shot lengths, light levels, a colour strip and loudness range. Only when asked for.

The worker runs one at a time at low priority. It stops the moment Plex plays something (watching.holding, which lasts
until 5 minutes after playback ends), when everything is paused, and at shutdown. A deep scan works through the film in
five-minute pieces and saves after each, so an interruption costs at most one piece.
"""
from __future__ import annotations

import logging
import math
import os
import re
import stat
import statistics
import subprocess
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

from .. import config
from ..acquire import probe, storage
from . import db

LOG = logging.getLogger(__name__)
KINDS = {"facts": 3, "aspect": 1, "subs": 1, "deep": 1}
QUICK = ("facts", "aspect", "subs")
SEGMENT = 300
WINDOWS = (0.12, 0.27, 0.42, 0.57, 0.72, 0.87)
WINDOW_S = 4
UNFINISHED = 10                         # percent empty. Whole disc copies can hold a few blank blocks (2% seen)
GAP = 0.1                               # percent of the file never written: a finished film has none
SHOT_MIN = 0.2                          # two cuts closer than this are one flash or dissolve
_WAKE = threading.Event()
_S: dict = {"thread": None, "now": None}


class Yielded(Exception):
    """Something more important needs the PC: carry on later."""


class Unavailable(Exception):
    """The tool or the file isn't there."""


def hold_reason() -> str:
    """Why scanning must wait right now, or ""."""
    if config.SHUTDOWN.is_set():
        return "the app is closing"
    from ..acquire import hold, watching
    playing = watching.holding()
    if playing:
        return f"{playing} is playing in Plex, or stopped less than {watching.IDLE // 60} minutes ago"
    return "everything is paused" if hold.on() else ""


def _flags() -> dict:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "IDLE_PRIORITY_CLASS", 0)}


def ffmpeg(args: list[str], cwd: str | None = None, timeout: float = 1800) -> str:
    """Run ffmpeg and return what it logged. Killed as soon as hold_reason() says so (Yielded)."""
    exe = probe.ffmpeg_path()
    if not exe:
        raise Unavailable("ffmpeg isn't installed")
    if why := hold_reason():
        raise Yielded(why)
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen([exe, "-hide_banner", "-nostdin", "-y", *args], cwd=cwd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=err, **_flags())
        end = time.time() + timeout
        try:
            while True:
                try:
                    p.wait(0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if why := hold_reason():
                    raise Yielded(why)
                if time.time() > end:
                    raise RuntimeError("ffmpeg took too long")
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(10)
        err.seek(0)
        log = err.read().decode("utf-8", "replace")
    if p.returncode:
        raise RuntimeError((log.strip().splitlines() or ["ffmpeg failed"])[-1][:200])
    return log


# ------------------------------------------------------------------------------------------ quick scans
def blank_pct(path: str, samples: int = 40) -> int:
    """How much of the file is empty. A torrent client reserves a film's full size first, so an unfinished download looks
    whole by its size, and often by its header too."""
    size, blank = os.path.getsize(path), 0
    with open(path, "rb") as f:
        for i in range(samples):
            f.seek(int(size * (i + 0.5) / samples))
            blank += not any(f.read(65536))
    return round(100 * blank / samples)


def unwritten_pct(path: str) -> float:
    """How much of the file was reserved but never written. Exact, so it catches one small gap that sampling misses, and
    a finished film with blank blocks of its own still counts as whole. 0 when Windows doesn't keep count."""
    st = os.stat(path)
    if not st.st_size or not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_SPARSE_FILE:
        return 0.0
    return max(0.0, 100 * (1 - storage.allocated_bytes(path) / st.st_size))


def facts(path: str) -> dict:
    if not probe.ffprobe_path():
        raise Unavailable("ffprobe isn't installed")
    if not Path(path).is_file():
        raise Unavailable("the file isn't there")
    gap = unwritten_pct(path)
    if gap >= GAP:
        return {"blank_pct": max(1, round(gap)), "audio": [], "subs": []}
    blank = blank_pct(path)
    if blank >= UNFINISHED:                      # nothing else about it can be trusted, and ffmpeg would search it for ages
        return {"blank_pct": blank, "audio": [], "subs": []}
    d = probe.details(probe.probe(path))
    if d is None or not d.get("video_codec"):
        raise Unavailable("ffprobe couldn't read this file")
    d["hdr10plus"] = probe.hdr10plus(path) if d.get("hdr") else False
    return d


def aspect(path: str, f: dict) -> dict:
    """Active picture shape in each window. Dark windows say nothing reliable and are left out."""
    if not f.get("duration_s"):
        raise Unavailable("the running time is unknown")
    got = []
    for w in WINDOWS:
        at = f["duration_s"] * w
        log = ffmpeg(["-v", "info", "-ss", f"{at:.0f}", "-t", str(WINDOW_S), "-i", path, "-map", "0:v:0", "-vf",
                      "cropdetect=round=2", "-f", "null", "-"], timeout=180)
        m = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", log)
        if not m:
            continue
        W, H, X, Y = Counter(m).most_common(1)[0][0]
        if int(H) < 0.4 * (f.get("height") or 1) or int(W) < 0.6 * (f.get("width") or 1):
            continue                             # a dark shot, not a picture shape
        got.append({"at_min": round(at / 60, 1), "w": int(W), "h": int(H), "x": int(X), "y": int(Y),
                    "ratio": round(int(W) / int(H), 2)})
    return summarise_aspect(got)


def summarise_aspect(got: list[dict]) -> dict:
    """A dark shot can only make the picture look smaller than it is. So another shape counts when two windows agree on
    it, or when one window shows more picture than the usual shape does (a film opening up for IMAX scenes)."""
    if len(got) < 3:
        return {"kind": "unclear", "windows": got, "ratio": None, "ratios": [], "note": "too few bright shots to measure"}
    groups: list[list[dict]] = []
    for g in sorted(got, key=lambda g: -g["w"] * g["h"]):
        near = next((x for x in groups if abs(x[0]["ratio"] - g["ratio"]) / x[0]["ratio"] <= 0.04), None)
        near.append(g) if near else groups.append([g])
    main = max(groups, key=len)
    real = [x for x in groups if x is main or len(x) >= 2 or x[0]["w"] * x[0]["h"] > 1.05 * main[0]["w"] * main[0]["h"]]
    big = max((x[0] for x in real), key=lambda g: g["w"] * g["h"])
    return {"kind": "variable" if len(real) > 1 else "constant", "ratio": main[0]["ratio"], "ratios": sorted(x[0]["ratio"] for x in real),
            "crop": [big["w"], big["h"], big["x"], big["y"]], "windows": got}


_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def read_srt(text: str) -> list[tuple[float, float, str]]:
    out = []
    for block in re.split(r"\r?\n\s*\r?\n", text.lstrip("\ufeff").strip()):
        m = _TIME.search(block)
        if not m:
            continue
        a, b = ((int(h) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000)
                for h, mi, s, ms in (m.groups()[:4], m.groups()[4:]))
        body = re.sub(r"<[^>]+>|\{[^}]+\}", "", block[m.end():])
        body = re.sub(r"\[[^\]]*\]|\([^)]*\)|♪[^♪]*♪?", " ", body)            # [door slams], (sighs), songs: not dialogue
        body = re.sub(r"\s+", " ", re.sub(r"^\s*-\s*", "", body, flags=re.M)).strip()
        if b > a and re.search(r"\w", body):
            out.append((a, b, body))
    return sorted(out)


def density(cues: list[tuple[float, float, str]], runtime_s: float | None, source: str) -> dict | None:
    """Reading load. Words per minute and characters per second are over the time subtitles are on screen."""
    if len(cues) < 5:
        return None
    end, on = 0.0, 0.0
    for a, b, _ in cues:                         # overlapping lines count once
        on += max(0.0, b - max(a, end))
        end = max(end, b)
    words, chars = sum(len(t.split()) for _, _, t in cues), sum(len(t) for _, _, t in cues)
    total = max(runtime_s or 0, end)
    return {"source": source, "cues": len(cues), "words": words, "wpm": round(words / on * 60), "cps": round(chars / on, 1),
            "words_per_film_min": round(words / total * 60, 1), "no_subs_pct": round(100 * (1 - on / total), 1)}


def sidecar(path: str) -> Path | None:
    from ..acquire.subtitles import EN_SUB
    v = Path(path)
    try:
        near = [f for f in v.parent.iterdir() if f.suffix.lower() == ".srt" and f.name.lower().startswith(v.stem.lower())]
    except OSError:
        return None
    return next((f for f in near if EN_SUB.search(f.name)), None)


def subs(path: str, f: dict) -> dict:
    s = sidecar(path)
    if s is None:
        text = any(x["text"] and x["lang"] in probe.EN and not x["forced"] for x in f.get("subs") or [])
        return {"measured": None, "why": "inside the film file: a deep scan can read them" if text else
                "the subtitles are pictures, not text" if f.get("subs") else "no English subtitles found"}
    d = density(read_srt(s.read_text(encoding="utf-8", errors="replace")), f.get("duration_s"), "sidecar .srt")
    return {"measured": d, "why": "" if d else "too few lines to measure"}


# ------------------------------------------------------------------------------------------ the deep scan
def _meta(text: str) -> list[dict]:
    """ffmpeg's metadata=print output: one dict per frame, with its time as ``t``."""
    out: list[dict] = []
    for ln in text.splitlines():
        if ln.startswith("frame:"):
            m = re.search(r"pts_time:([\d.]+)", ln)
            out.append({"t": float(m[1]) if m else 0.0})
        elif "=" in ln and out:
            k, v = ln.split("=", 1)
            try:
                out[-1][k.removeprefix("lavfi.")] = float(v)
            except ValueError:
                pass
    return out


def _rgb(y: float, u: float, v: float) -> str:
    y, u, v = (y - 16) * 1.164, u - 128, v - 128
    return "#" + "".join(f"{max(0, min(255, round(c))):02x}" for c in (y + 1.793 * v, y - 0.213 * u - 0.533 * v, y + 2.112 * u))


def segment(path: str, start: float, f: dict, crop: list[int] | None, sub_index: int | None) -> dict:
    """One piece of the film, everything read in a single pass over the file."""
    pre = f"crop={':'.join(map(str, crop))}," if crop else ""
    graph = (f"[0:v:0]{pre}scale=320:-2,format=yuv420p,split[a][b];"
             "[a]scdet=threshold=10,metadata=mode=print:key=lavfi.scd.time:file=cuts.txt[va];"
             "[b]fps=1/2,signalstats,metadata=mode=print:file=light.txt[vb]")
    maps = ["-map", "[va]", "-map", "[vb]"]
    if f.get("audio"):
        graph += ";[0:a:0]ebur128=metadata=1,ametadata=mode=print:key=lavfi.r128.S:file=loud.txt[aa]"
        maps += ["-map", "[aa]"]
    with tempfile.TemporaryDirectory(prefix="craft-") as tmp:
        out = ["-filter_complex", graph, *maps, "-f", "null", "-"]
        if sub_index is not None:
            out += ["-map", f"0:{sub_index}", "-c:s", "srt", "lines.srt"]
        ffmpeg(["-v", "error", "-hwaccel", "auto", "-threads", "4", "-ss", f"{start:.3f}", "-t", str(SEGMENT),
                "-i", str(Path(path).resolve()), *out], cwd=tmp)

        def text(n):
            p = Path(tmp) / n
            return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        light = _meta(text("light.txt"))
        loud = Counter(round(x["r128.S"]) for x in _meta(text("loud.txt")) if x.get("r128.S", -999) > -70)
        return {"cuts": [round(start + x["scd.time"], 2) for x in _meta(text("cuts.txt")) if "scd.time" in x],
                "light": [[round(start + x["t"]), round(x["signalstats.YLOW"]), round(x["signalstats.YAVG"]),
                           round(x["signalstats.YHIGH"]), _rgb(x["signalstats.YAVG"], x["signalstats.UAVG"], x["signalstats.VAVG"])]
                          for x in light if "signalstats.YAVG" in x],
                "loud": {str(k): n for k, n in loud.items()},
                "lines": [[round(start + a, 2), round(start + b, 2), t] for a, b, t in read_srt(text("lines.srt"))]}


def loudness_range(hist: dict[str, int]) -> float | None:
    """EBU Tech 3342 on 1 LU bins of short-term loudness: drop what's 20 LU under the average, then the 10th-95th percentile."""
    bins = sorted((float(k), n) for k, n in hist.items())
    total = sum(n for _, n in bins)
    if total < 100:
        return None
    gate = 10 * math.log10(sum(n * 10 ** (k / 10) for k, n in bins) / total) - 20
    bins = [(k, n) for k, n in bins if k >= gate]
    total = sum(n for _, n in bins)

    def pct(p):
        left = p * total
        for k, n in bins:
            left -= n
            if left <= 0:
                return k
        return bins[-1][0]
    return round(pct(0.95) - pct(0.10), 1)


def finish(raw: dict, f: dict) -> dict:
    """The film-level figures from the pieces."""
    dur = f["duration_s"]
    cuts = []
    for t in sorted(raw["cuts"]):
        if t > SHOT_MIN and (not cuts or t - cuts[-1] >= SHOT_MIN):
            cuts.append(t)
    edges = [0.0, *cuts, dur]
    shots = [b - a for a, b in zip(edges, edges[1:]) if b > a]
    light = raw["light"]
    out = {"shots": len(shots), "shot_mean_s": round(sum(shots) / len(shots), 1), "shot_median_s": round(statistics.median(shots), 1),
           "shot_hist": [[lab, sum(lo <= s < hi for s in shots)] for lab, lo, hi in
                         (("under 2 s", 0, 2), ("2-5 s", 2, 5), ("5-10 s", 5, 10), ("10-30 s", 10, 30), ("30 s or more", 30, 1e9))],
           "longest_s": round(max(shots)), "hdr_scale": bool(f.get("hdr"))}
    if light:
        out.update(light_avg=round(statistics.mean(x[2] for x in light), 1), shadow_floor=round(statistics.median(x[1] for x in light), 1),
                   light_hist=[sum(lo <= x[2] < lo + 32 for x in light) for lo in range(0, 256, 32)],
                   dark_pct=round(100 * sum(x[2] < 40 for x in light) / len(light), 1),
                   strip=[light[int(i * len(light) / 120)][4] for i in range(120)] if len(light) >= 120 else [x[4] for x in light])
    out["lra"] = loudness_range(raw["loud"])
    lines = [tuple(x) for x in raw["lines"]]
    out["subs"] = density(lines, dur, "text subtitles in the file") if lines else None
    return out


def deep(file_id: int, path: str, f: dict, before: dict | None) -> dict:
    if not f.get("duration_s"):
        raise Unavailable("the running time is unknown")
    shape = next((s["result"] for s in db.scans(file_id) if s["kind"] == "aspect" and s["status"] == "done"), None) or {}
    en = [x for x in f.get("subs") or [] if x["text"] and x["lang"] in probe.EN and not x["forced"]]
    raw = (before or {}).get("raw") or {"next": 0, "cuts": [], "light": [], "loud": {}, "lines": []}
    while raw["next"] < f["duration_s"] - 1:
        got = segment(path, raw["next"], f, shape.get("crop"), en[0]["index"] if en else None)
        for k in ("cuts", "light", "lines"):
            raw[k] += got[k]
        for k, n in got["loud"].items():
            raw["loud"][k] = raw["loud"].get(k, 0) + n
        raw["next"] += SEGMENT
        db.save_scan(file_id, "deep", "running", {"raw": raw}, min(0.99, raw["next"] / f["duration_s"]))
    return finish(raw, f)


# ------------------------------------------------------------------------------------------ the worker
def run_one(s: dict) -> str:
    """Do one queued scan. Returns its new status."""
    fid, kind = s["file_id"], s["kind"]
    m = db.file(fid)
    db.save_scan(fid, kind, "running", progress=s["progress"])
    _S["now"] = {"file_id": fid, "kind": kind, "title": m and m["title"]}
    try:
        if kind == "facts":
            res = facts(m["path"])
        else:
            f = next((x["result"] for x in db.scans(fid) if x["kind"] == "facts" and x["status"] == "done"), None) or facts(m["path"])
            if f.get("blank_pct"):
                raise Unavailable(f"about {f['blank_pct']}% of the file is empty: it looks like an unfinished download")
            res = aspect(m["path"], f) if kind == "aspect" else subs(m["path"], f) if kind == "subs" else deep(fid, m["path"], f, s["result"])
        db.save_scan(fid, kind, "done", res, 1.0)
        return "done"
    except Yielded as e:
        db.save_scan(fid, kind, "queued", progress=next((x["progress"] for x in db.scans(fid) if x["kind"] == kind), 0), note=f"waiting: {e}")
        return "queued"
    except Unavailable as e:
        db.save_scan(fid, kind, "unavailable", note=str(e))
        return "unavailable"
    except Exception as e:
        LOG.warning("craft %s scan of file %s failed: %s", kind, fid, e)
        db.save_scan(fid, kind, "failed", note=str(e)[:200])
        return "failed"
    finally:
        _S["now"] = None


def _loop() -> None:
    while not config.SHUTDOWN.is_set():
        try:
            s = None if hold_reason() else db.next_scan(list(KINDS))
            if s:
                run_one(s)
                continue
        except Exception as e:
            LOG.warning("craft scanner: %s", e)
        _WAKE.wait(5)                           # short enough to notice a shutdown or the end of a film
        _WAKE.clear()


def start(force: bool = False) -> None:
    """Started with the server, but only opens the database when there is one: no scan is ever run unasked."""
    if not force and not db.exists():
        return
    t = _S["thread"]
    if t is not None and t.is_alive():
        _WAKE.set()
        return
    db.requeue_running()
    _S["thread"] = config.register_thread(threading.Thread(target=_loop, name="craft-scanner", daemon=True))
    _S["thread"].start()


def wake() -> None:
    _WAKE.set()


def status() -> dict:
    return {"ffprobe": bool(probe.ffprobe_path()), "ffmpeg": bool(probe.ffmpeg_path()), "waiting": hold_reason(),
            "now": _S["now"], "counts": db.counts()}
