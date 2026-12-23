"""Plex health: watch the Plex server and explain lag and buffering.

A background thread in the app server takes a snapshot every 15 seconds:

* every Plex playback session: who and where (LAN, remote, over Tailscale), direct play / direct stream /
  transcode and *why* Plex transcodes (codec, container, bitrate limit, subtitles burned in), how fast the
  transcoder runs compared with real time, the player's state (playing / buffering / paused);
* the PC: CPU, memory, network out, disk read rate and free space on each library drive;
* Tailscale: whether each device reaches the PC directly or through a relay (relays are slow);
* our own TorBox → Plex downloads, which compete with playback for the disk and the network.

``diagnose`` turns a snapshot into findings: what is wrong (or about to be), why, and the fix. When a session
buffers or the transcoder falls below real time, an incident is written to the state database (data/state/cinema.db;
the older data/state/plex_incidents.jsonl is imported once and kept)
with the snapshot that explains it, so "it buffered last night" can still be answered the next day.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from .config import PATHS, SHUTDOWN, register_thread

try:
    import psutil
except ImportError:   # the page still works; PC numbers are left out
    psutil = None

INTERVAL = 15
HISTORY = deque(maxlen=24 * 60 * 60 // INTERVAL)       # 24 h of snapshots (trimmed copies)
INCIDENTS_FILE = PATHS.state / "plex_incidents.jsonl"
_STATE = {"last": None, "findings": [], "thread": None, "error": None, "static": None, "static_t": 0.0}
_LOCK = threading.Lock()
_PREV = {"net": None, "disk": None, "t": None}
_PROCS: dict = {}                      # pid -> psutil.Process, kept so cpu_percent() measures since the last tick
_TS = {"t": 0.0, "peers": None}        # tailscale status, cached for TS_EVERY seconds
TS_EVERY = 60
_GPUS: list | None = None              # graphics card names: they don't change while the app runs
INCIDENT_COOLDOWN = 10 * 60            # a problem that stays active is written once, not every 15 s
_INC_SEEN: dict[str, float] = {}       # incident key -> when it was last seen active


# ------------------------------------------------------------------------------------------- collection
def _plex():
    from .acquire.settings import load
    from .acquire.plex import Plex
    s = load()
    return Plex(s.plex_url, s.plex_token), s


def _mc(d) -> dict:
    return (d or {}).get("MediaContainer") or {}


def _sessions(plex) -> list[dict]:
    out = []
    for m in _mc(plex._get("/status/sessions")).get("Metadata", []):
        media = (m.get("Media") or [{}])[0]
        part = (media.get("Part") or [{}])[0]
        ts = m.get("TranscodeSession") or {}
        sess, player = m.get("Session") or {}, m.get("Player") or {}
        streams = part.get("Stream", [])
        sub = next((st for st in streams if st.get("streamType") == 3 and st.get("selected")), None)
        out.append({
            "title": m.get("grandparentTitle") and f"{m.get('grandparentTitle')}: {m.get('title')}" or m.get("title"),
            "year": m.get("year"), "user": (m.get("User") or {}).get("title"),
            "player": player.get("title") or player.get("product"), "platform": player.get("platform"),
            "state": player.get("state"), "local": bool(player.get("local")), "address": player.get("address"),
            "relayed": bool(player.get("relayed")), "secure": player.get("secure"),
            "location": sess.get("location"), "bandwidth_kbps": sess.get("bandwidth"),
            "progress": round((m.get("viewOffset") or 0) / max(1, m.get("duration") or 1), 3),
            "source": {"res": media.get("videoResolution"), "vcodec": media.get("videoCodec"),
                       "acodec": media.get("audioCodec"), "container": media.get("container"),
                       "bitrate_kbps": media.get("bitrate"), "hdr": any((st.get("colorTrc") or "") in ("smpte2084", "arib-std-b67")
                                                                       for st in streams if st.get("streamType") == 1)},
            "decision": part.get("decision") or ("transcode" if ts else "directplay"),
            "video_decision": ts.get("videoDecision"), "audio_decision": ts.get("audioDecision"),
            "subtitle_decision": ts.get("subtitleDecision") or (sub or {}).get("decision"),
            "subtitle": (sub or {}).get("codec"),
            "hw": bool(ts.get("transcodeHwFullPipeline") or ts.get("transcodeHwEncoding")),
            "hw_requested": bool(ts.get("transcodeHwRequested")),
            "speed": ts.get("speed"), "throttled": ts.get("throttled"),
            "target": {"vcodec": ts.get("videoCodec"), "acodec": ts.get("audioCodec"), "container": ts.get("container"),
                       "width": ts.get("width"), "height": ts.get("height")},
        })
    return out


def _pc(paths: list[str]) -> dict:
    out = {"drives": []}
    seen = set()
    for p in paths:
        drive = Path(p).anchor or p
        if drive in seen or not Path(drive).exists():
            continue
        seen.add(drive)
        try:
            u = shutil.disk_usage(drive)
            out["drives"].append({"drive": drive, "free_gb": round(u.free / 1e9, 1), "total_gb": round(u.total / 1e9, 1),
                                  "free_pct": round(100 * u.free / u.total, 1)})
        except OSError:
            pass
    if not psutil:
        return out
    now = time.time()
    out["cpu_pct"] = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    out["mem_pct"] = vm.percent
    net, disk = psutil.net_io_counters(), psutil.disk_io_counters()
    if _PREV["t"]:
        dt = max(1e-3, now - _PREV["t"])
        out["net_out_mbps"] = round((net.bytes_sent - _PREV["net"].bytes_sent) * 8 / dt / 1e6, 1)
        out["net_in_mbps"] = round((net.bytes_recv - _PREV["net"].bytes_recv) * 8 / dt / 1e6, 1)
        if disk and _PREV["disk"]:
            out["disk_read_mbs"] = round((disk.read_bytes - _PREV["disk"].read_bytes) / dt / 1e6, 1)
            out["disk_write_mbs"] = round((disk.write_bytes - _PREV["disk"].write_bytes) / dt / 1e6, 1)
    _PREV.update(net=net, disk=disk, t=now)
    try:
        out["plex_cpu_pct"], out["transcoders"] = _plex_cpu()
    except Exception:
        pass
    return out


def _plex_cpu() -> tuple[float, int]:
    """Plex's share of the CPU. cpu_percent(None) measures since the previous call on the same Process object, so
    a fresh object every tick always read 0: the objects are kept by PID across ticks."""
    alive, total, tc = set(), 0.0, 0
    for p in psutil.process_iter(["name"]):
        name = (p.info.get("name") or "").lower()
        if not name.startswith("plex"):
            continue
        alive.add(p.pid)
        proc = _PROCS.get(p.pid)
        if proc is None:
            _PROCS[p.pid] = proc = p
        try:
            total += proc.cpu_percent(None)
        except Exception:
            _PROCS.pop(p.pid, None)
            continue
        tc += "transcoder" in name
    for pid in list(_PROCS):
        if pid not in alive:
            del _PROCS[pid]
    return round(total / (psutil.cpu_count() or 1), 1), tc


def _tailscale() -> list[dict]:
    """Peers and how each reaches this PC. Cached for a minute: the CLI is slow and paths rarely change."""
    if _TS["peers"] is not None and time.time() - _TS["t"] < TS_EVERY:
        return _TS["peers"]
    out = _tailscale_now()
    _TS.update(t=time.time(), peers=out)
    return out


def _tailscale_now() -> list[dict]:
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        d = json.loads(r.stdout or "{}")
    except Exception:
        return []
    out = []
    for p in (d.get("Peer") or {}).values():
        name = p.get("HostName")
        if not name or name == "localhost":      # iOS reports 'localhost'; the MagicDNS name is the real one
            name = (p.get("DNSName") or "").split(".")[0] or name
        out.append({"name": name, "os": p.get("OS"), "online": p.get("Online"),
                    "ip": (p.get("TailscaleIPs") or [None])[0],
                    "direct": bool(p.get("CurAddr")), "relay": p.get("Relay") or None})
    return out


def _static(plex) -> dict:
    """Server facts that rarely change (refreshed every 10 minutes)."""
    if _STATE["static"] and time.time() - _STATE["static_t"] < 600:
        return _STATE["static"]
    info = _mc(plex._get("/"))
    prefs = {s.get("id"): s.get("value") for s in _mc(plex._get("/:/prefs")).get("Setting", [])}
    gpus = _gpus()
    st = {"version": info.get("version"), "plex_pass": bool(info.get("myPlexSubscription")),
          "remote_access": info.get("myPlexMappingState"), "signed_in": info.get("myPlexSigninState"),
          "hw_accel_pref": prefs.get("HardwareAcceleratedCodecs"), "hw_encode_pref": prefs.get("HardwareAcceleratedEncoders"),
          "transcoder_quality": prefs.get("TranscoderQuality"), "transcoder_temp": prefs.get("TranscoderTempDirectory") or "",
          "wan_stream_kbps": prefs.get("WanPerStreamMaxUploadRate"), "wan_total_kbps": prefs.get("WanTotalMaxUploadRate"),
          "relay": prefs.get("RelayEnabled"), "gpus": gpus}
    _STATE.update(static=st, static_t=time.time())
    return st


def _gpus() -> list[str]:
    """Graphics card names, asked once per process (a PowerShell call takes seconds)."""
    global _GPUS
    if _GPUS is None:
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "(Get-CimInstance Win32_VideoController).Name"], capture_output=True, text=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _GPUS = [x.strip() for x in r.stdout.splitlines() if x.strip()]
        except Exception:
            _GPUS = []
    return _GPUS


def _downloads() -> list[dict]:
    """Copies writing to this PC right now. TorBox-side downloads and copies on hold for playback don't touch the
    disk or the home network, so they can't be what makes playback stutter."""
    try:
        from .acquire import hold, jobs, watching
        if hold.on() or watching.holding():
            return []
        return [{"title": j.get("title"), "status": j.get("status"), "speed": j.get("speed")}
                for j in jobs.list_jobs() if j.get("status") == "downloading"]
    except Exception:
        return []


def snapshot() -> dict:
    plex, s = _plex()
    snap = {"t": time.time()}
    try:
        snap["sessions"] = _sessions(plex)
        snap["plex_up"] = True
    except Exception as e:
        snap.update(sessions=[], plex_up=False, plex_error=str(e)[:200])
    try:
        snap["server"] = _static(plex) if snap["plex_up"] else {}
        secs = plex.sections() if snap["plex_up"] else []
    except Exception:
        snap["server"], secs = {}, []
    snap["libraries"] = [{"title": x["title"], "type": x["type"], "paths": x["paths"]} for x in secs]
    snap["pc"] = _pc([p for x in secs for p in x["paths"]] + [s.movies_dir or ""])
    snap["tailscale"] = _tailscale()
    snap["downloads"] = _downloads()
    return snap


# ------------------------------------------------------------------------------------------- diagnosis
def _f(level: str, title: str, why: str, fix: str, key: str) -> dict:
    return {"level": level, "title": title, "why": why, "fix": fix, "key": key}


def diagnose(snap: dict) -> list[dict]:
    out = []
    if not snap.get("plex_up"):
        return [_f("bad", "Plex isn't answering", snap.get("plex_error", ""),
                   "Start Plex Media Server (system tray), or restart the PC.", "down")]
    srv, pc, ts = snap.get("server") or {}, snap.get("pc") or {}, snap.get("tailscale") or []
    nvidia = any("nvidia" in g.lower() or "radeon" in g.lower() or "intel" in g.lower() for g in srv.get("gpus", []))
    gpu = next((g for g in srv.get("gpus", []) if g), "your graphics card")
    sessions = snap.get("sessions", [])
    # -- live sessions
    for x in sessions:
        name = f"{x['title']} on {x['player'] or x['platform'] or 'a player'}"
        src = x["source"]
        if x["state"] == "buffering":
            out.append(_f("bad", f"Buffering now: {name}", _cause(x, snap), _fix(x, snap), "buf:" + str(x["title"])))
        if x["decision"] == "transcode" and x["video_decision"] == "transcode":
            reason = _why_transcode(x)
            if x.get("speed") is not None and float(x["speed"]) < 1.0:
                out.append(_f("bad", f"Transcoder too slow for {name}",
                              f"Plex converts the video at {float(x['speed']):.1f}x real time (it needs at least 1.0x), "
                              f"{'in software on the CPU' if not x['hw'] else 'on the GPU'}. {reason}",
                              _fix(x, snap), "slow:" + str(x["title"])))
            else:
                out.append(_f("warn", f"Transcoding: {name}", reason + (" Done on the GPU." if x["hw"] else " Done on the CPU."),
                              _fix(x, snap), "tc:" + str(x["title"])))
        elif x["decision"] in ("copy", "directstream") or x["video_decision"] == "copy":
            out.append(_f("ok", f"Direct stream: {name}",
                          "The video passes through untouched; only the container"
                          f"{' or audio (' + str(x['audio_decision']) + ')' if x['audio_decision'] == 'transcode' else ''} is converted. Cheap.",
                          "Nothing to fix.", "ds:" + str(x["title"])))
        else:
            out.append(_f("ok", f"Direct play: {name}", f"{src.get('res') or '?'} {src.get('vcodec') or ''} played as is, "
                          f"at {round((src.get('bitrate_kbps') or 0) / 1000, 1)} Mbps.", "Nothing to fix.", "dp:" + str(x["title"])))
        if not x["local"] and x.get("relayed"):
            out.append(_f("bad", f"{name} goes through Plex Relay",
                          "Plex Relay caps remote streams at about 2 Mbps (1 Mbps without Plex Pass), so anything better than "
                          "low-quality video buffers or gets transcoded down.",
                          "Open the Plex app through your Tailscale address instead, or fix Remote Access "
                          "(Plex → Settings → Remote Access must say 'Fully accessible').", "relay:" + str(x["title"])))
    # -- the PC
    if pc.get("cpu_pct", 0) > 90:
        out.append(_f("bad", f"CPU is maxed out ({pc['cpu_pct']:.0f}%)",
                      f"Plex uses {pc.get('plex_cpu_pct', '?')}% of it. A busy CPU makes software transcoding fall behind.",
                      "Stop other heavy programs, or let the GPU transcode (needs Plex Pass).", "cpu"))
    if pc.get("mem_pct", 0) > 92:
        out.append(_f("warn", f"Memory almost full ({pc['mem_pct']:.0f}%)", "Windows starts swapping to disk, which slows everything.",
                      "Close programs you aren't using.", "mem"))
    def _drive_root(p: str) -> str:
        raw = (p or "").strip()
        if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
            return (raw[:2] + "\\").lower()
        return (Path(raw).anchor or "").lower()

    movies_drive = ""
    try:
        from .acquire.settings import load
        movies_drive = _drive_root(load().movies_dir or "")
    except Exception:
        pass
    for d in pc.get("drives", []):
        if d["free_gb"] < 60:
            is_movies = bool(movies_drive) and _drive_root(str(d["drive"])) == movies_drive
            why = ("You keep at least 50 GB free on the movies drive. Below that, Add to Plex and autopilot stop "
                   "downloading to this drive, and a full drive can stall Plex's transcoder."
                   if is_movies else
                   "This drive isn't your Add to Plex download drive, but low free space here can still stall "
                   "Plex's metadata, transcoder temp files, or Windows.")
            fix = ("Free up space or move some films to another drive." if is_movies else
                   "Clear temporary files or move Plex's transcoder temp folder to a drive with more free space.")
            out.append(_f("bad" if d["free_gb"] < 50 else "warn",
                          f"Drive {d['drive']} is getting full ({d['free_gb']} GB free)", why, fix, "disk:" + d["drive"]))
    dls = snap.get("downloads") or []
    if dls and sessions:
        out.append(_f("warn", "A download is running while someone watches",
                      f"{len(dls)} Add to Plex download(s) ({', '.join(str(d['title']) for d in dls[:3])}) share the disk and "
                      "network with playback. On a spinning hard drive this alone can cause stutter.",
                      "Usually fine for 1080p. If 4K stutters, pause the download in the app.", "dl"))
    # -- Tailscale paths
    for p in ts:
        if p["online"] and not p["direct"] and p["relay"]:
            out.append(_f("warn", f"{p['name']} reaches this PC through a Tailscale relay ({p['relay']})",
                          "There's no direct connection, so traffic detours through a Tailscale relay server. Relays are "
                          "slow (often a few Mbps): fine for the app, not for 4K or high-bitrate films.",
                          "Usually fixes itself when both ends are on Wi-Fi without a strict firewall. On this PC, allow "
                          "Tailscale through Windows Firewall; on your router, enable UPnP. Check with: tailscale ping "
                          f"{p['name']}.", "tsrelay:" + str(p["name"])))
    # -- server set-up
    if srv and not srv.get("plex_pass") and nvidia:
        out.append(_f("warn", "Transcoding runs on the CPU, not your GPU",
                      f"You have {gpu}, which can transcode many 4K streams, but Plex only uses the GPU with Plex Pass. "
                      "Without it every transcode, including 4K HDR tone-mapping, falls on the CPU.",
                      "Get Plex Pass to switch on hardware transcoding, or set players to Original/Maximum quality so they "
                      "direct play.", "hw"))
    elif srv.get("plex_pass") and srv.get("hw_accel_pref") in ("0", "false", False):
        out.append(_f("warn", "Hardware transcoding is switched off",
                      "You have Plex Pass and a capable GPU, but 'Use hardware acceleration when available' is off.",
                      "Plex → Settings → Transcoder → tick 'Use hardware acceleration when available'.", "hwpref"))
    if srv.get("remote_access") not in (None, "mapped"):
        out.append(_f("warn", "Plex Remote Access isn't fully working",
                      f"Plex reports '{srv.get('remote_access')}', so outside your home Plex apps fall back to the slow relay.",
                      "Plex → Settings → Remote Access → enable, and allow port 32400 on your router (or use Tailscale).", "ra"))
    if not out:
        out.append(_f("ok", "All clear", "Plex is up, nothing is buffering and the PC has headroom.", "Nothing to fix.", "ok"))
    order = {"bad": 0, "warn": 1, "ok": 2}
    return sorted(out, key=lambda f: order[f["level"]])


def _height(res) -> int | None:
    """Plex's videoResolution as lines: "4k" -> 2160, "1080" / "1080p" -> 1080, "sd" -> 480."""
    r = str(res or "").strip().lower()
    if r in ("4k", "uhd", "2160", "2160p"):
        return 2160
    if r == "sd":
        return 480
    r = r.rstrip("pi")
    return int(r) if r.isdigit() else None


def _why_transcode(x: dict) -> str:
    src, tgt = x["source"], x["target"]
    bits = []
    if src.get("vcodec") and tgt.get("vcodec") and src["vcodec"] != tgt["vcodec"]:
        bits.append(f"the player can't decode {src['vcodec'].upper()}, so it's converted to {tgt['vcodec'].upper()}")
    if src.get("hdr"):
        bits.append("the film is HDR and the player isn't, so Plex tone-maps it (very heavy without a GPU)")
    h = _height(src.get("res"))
    if tgt.get("height") and h and int(tgt["height"] or 0) < h - 50:
        bits.append(f"the player asked for a lower quality ({tgt['height']}p), usually a quality or bandwidth setting")
    if x.get("subtitle_decision") == "burn":
        bits.append(f"{(x.get('subtitle') or 'image').upper()} subtitles are burned into the picture, which forces a transcode")
    if not bits:
        bits.append("the player or its quality setting doesn't accept the original")
    return "Why: " + "; ".join(bits) + "."


def _cause(x: dict, snap: dict) -> str:
    pc = snap.get("pc") or {}
    why = []
    if x.get("speed") is not None and float(x["speed"]) < 1.0:
        why.append(f"the transcoder runs at only {float(x['speed']):.1f}x real time")
    if x.get("relayed"):
        why.append("the stream goes through Plex Relay (about 2 Mbps)")
    if not x["local"] and (x["source"].get("bitrate_kbps") or 0) > 20000 and x["decision"] != "transcode":
        why.append(f"a {round(x['source']['bitrate_kbps'] / 1000)} Mbps file is sent over the internet as is; most "
                   "upload speeds and phone connections can't keep up")
    if pc.get("cpu_pct", 0) > 90:
        why.append(f"the CPU is at {pc['cpu_pct']:.0f}%")
    if pc.get("disk_read_mbs") is not None and snap.get("downloads"):
        why.append("an Add to Plex download is using the same disk")
    relay = [p for p in snap.get("tailscale", []) if p["online"] and not p["direct"] and p["relay"]]
    if relay and not x["local"]:
        why.append("Tailscale is relaying traffic instead of a direct connection")
    return ("Likely cause: " + "; ".join(why) + ".") if why else ("The server looks fine, so the bottleneck is probably the "
                                                                   "network between the PC and the player (Wi-Fi or mobile signal).")


def _fix(x: dict, snap: dict) -> str:
    if x.get("subtitle_decision") == "burn":
        return "Pick an SRT subtitle instead of PGS/VobSub, or switch subtitles off."
    if x["source"].get("hdr") and x["decision"] == "transcode":
        return "Play 4K HDR on a 4K HDR TV or player (direct play), or choose the 1080p version for this device."
    if x.get("relayed") or (not x["local"] and (x["source"].get("bitrate_kbps") or 0) > 20000):
        return "Lower the remote quality in the player (Settings → Quality → Remote) to 8–12 Mbps, or watch the 1080p version."
    if x["decision"] == "transcode" and not x["hw"]:
        return "Set the player's quality to Original/Maximum so it direct plays, or get Plex Pass for GPU transcoding."
    return "Move the player closer to the router or use a wired connection."


# ------------------------------------------------------------------------------------------- monitor
def _trim(snap: dict) -> dict:
    pc = snap.get("pc") or {}
    return {"t": snap["t"], "cpu": pc.get("cpu_pct"), "mem": pc.get("mem_pct"), "plex_cpu": pc.get("plex_cpu_pct"),
            "net_out": pc.get("net_out_mbps"), "disk_read": pc.get("disk_read_mbs"),
            "streams": len(snap.get("sessions", [])),
            "transcodes": sum(1 for x in snap.get("sessions", []) if x["video_decision"] == "transcode"),
            "buffering": sum(1 for x in snap.get("sessions", []) if x["state"] == "buffering")}


def _incident(snap: dict, findings: list[dict]) -> None:
    bad = [f for f in findings if f["level"] == "bad" and f["key"].startswith(("buf:", "slow:", "down"))]
    now = snap.get("t") or time.time()
    with _LOCK:
        new = [f for f in bad if now - _INC_SEEN.get(f["key"], -1e18) > INCIDENT_COOLDOWN]
        for f in bad:                      # still active: pushes its cooldown on, so an all-night outage is one entry
            _INC_SEEN[f["key"]] = now
        for k in [k for k, t in _INC_SEEN.items() if now - t > INCIDENT_COOLDOWN]:
            del _INC_SEEN[k]
    bad = new
    if not bad:
        return
    rec = {"t": snap["t"], "findings": bad, "sessions": snap.get("sessions"), "pc": snap.get("pc"),
           "downloads": snap.get("downloads")}
    from .acquire import store
    try:
        store.add_incident(store.db_for(INCIDENTS_FILE), rec)
    except Exception:              # the database is away: keep the incident in the old log rather than lose it
        INCIDENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with INCIDENTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")


def tick() -> dict:
    snap = snapshot()
    findings = diagnose(snap)
    with _LOCK:
        _STATE.update(last=snap, findings=findings, error=None)
        HISTORY.append(_trim(snap))
    _incident(snap, findings)
    return snap


_PRUNED = [0.0]


def _maybe_prune() -> None:
    if time.time() - _PRUNED[0] < 86400:
        return
    _PRUNED[0] = time.time()
    try:
        from .acquire import store
        db = store.db_for(INCIDENTS_FILE)
        store.ensure_imported(db, "plex_incidents", INCIDENTS_FILE, store.import_incidents_jsonl)
        dropped = store.prune_incidents(db, keep=500, max_age_days=30)
        if dropped:
            store.checkpoint(db)
    except Exception:
        pass


def _loop() -> None:
    while not SHUTDOWN.is_set():
        try:
            _maybe_prune()
            tick()
        except Exception as e:
            _STATE["error"] = str(e)[:300]
        if SHUTDOWN.wait(INTERVAL):
            break


def start() -> None:
    with _LOCK:
        t = _STATE.get("thread")
        if t is not None and t.is_alive():
            return
        if psutil:
            psutil.cpu_percent(interval=None)
        t = register_thread(threading.Thread(target=_loop, name="plex-health", daemon=True))
        _STATE["thread"] = t
        t.start()


def incidents(limit: int = 50) -> list[dict]:
    from .acquire import store
    try:
        db = store.db_for(INCIDENTS_FILE)
        store.ensure_imported(db, "plex_incidents", INCIDENTS_FILE, store.import_incidents_jsonl)
        return [{"t": r["t"], "findings": r["findings"]} for r in store.incidents(db, limit) if "t" in r]
    except Exception:
        pass
    if not INCIDENTS_FILE.exists():
        return []
    lines = INCIDENTS_FILE.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for ln in reversed(lines):
        try:
            r = json.loads(ln)
            out.append({"t": r["t"], "findings": r["findings"]})
        except Exception:
            pass
    return out


def report() -> dict:
    with _LOCK:
        snap, findings = _STATE["last"], list(_STATE["findings"])
        hist = list(HISTORY)[-240:]          # last hour
    if snap is None:
        snap = tick()
        findings = _STATE["findings"]
    return {"now": snap, "findings": findings + media_findings(), "history": hist, "incidents": incidents(),
            "error": _STATE["error"], "interval": INTERVAL}


def media_findings(days: float = 30) -> list[dict]:
    """Files the app fetched recently whose ffprobe check found a playback risk (Dolby Vision Profile 5: no HDR10
    fallback, so a TV or player without Dolby Vision shows it with purple and green colours)."""
    try:
        from .acquire import jobs
        out = []
        for j in jobs.list_jobs():
            if j.get("media_warn") and j.get("status") in ("done", "scanning") and time.time() - (j.get("updated") or 0) < days * 86400:
                out.append(_f("warn", f"Dolby Vision Profile 5: {j.get('title')} ({j.get('year')})", j["media_warn"],
                              "Play it on the SHIELD (it handles Profile 5). On other devices, fetch an HDR10 or Profile 8 "
                              "copy with Choose release.", "dv5:" + str(j.get("tmdb"))))
        return out
    except Exception:
        return []
