"""Tiny local server (stdlib only): serves the web app and a JSON API for feedback/sync/retrain.

Run on your own machine (e.g. the Plex server) and reach it from the iPhone over Tailscale.
Binds to 127.0.0.1 by default; use ``--host 0.0.0.0`` only on a trusted network.
Optional shared token: set CINEMA_TOKEN in .env; the app then sends it as ``X-Cinema-Token``.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import signal
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import PATHS, SHUTDOWN, background_threads
from .dataset import append_feedback

STATE = {"running": False, "last": None, "log": []}
_STATE_LOCK = threading.Lock()       # one retrain/sync at a time, even when two taps arrive together
_API_LOCK = threading.Lock()
LOG = logging.getLogger(__name__)


def _job(kind: str):
    """Run the job as a fresh `python -m cinema ...` process, so it always uses the code currently on disk
    (a long-running server would otherwise mix old in-memory modules with updated files)."""
    import subprocess
    import sys
    args = {"retrain": ["train", "--no-validate"], "sync": ["nightly"], "full": ["full"]}[kind]
    with _STATE_LOCK:
        STATE["running"], STATE["log"] = kind, []
    try:
        p = subprocess.Popen([sys.executable, "-u", "-m", "cinema", *args], cwd=str(PATHS.root),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace")
        for line in p.stdout:
            STATE["log"].append(line.rstrip())
            del STATE["log"][:-200]
        code = p.wait()
        tail = [l for l in STATE["log"] if l.strip()][-1:] or [""]
        if code == 0 and not any("in progress; skipping" in l for l in STATE["log"][-3:]):
            STATE["last"] = {"kind": kind, "ok": True}
        elif code == 0:
            STATE["last"] = {"kind": kind, "ok": False, "error": "a scheduled run is in progress; try again shortly"}
        else:
            STATE["last"] = {"kind": kind, "ok": False, "error": tail[0][-300:],
                             "trace": "\n".join(STATE["log"][-40:])[-2000:]}
    except Exception as e:  # report to the app instead of crashing the server
        STATE["last"] = {"kind": kind, "ok": False, "error": str(e)}
    finally:
        with _STATE_LOCK:
            STATE["running"] = False


def _start_job(kind: str) -> bool:
    """Claim the one job slot and start ``kind``; False when a job is already running."""
    with _STATE_LOCK:
        if STATE["running"]:
            return False
        STATE["running"] = kind          # claimed before the thread starts, so a second tap sees it
    threading.Thread(target=_job, args=(kind,), daemon=True).start()
    return True


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(PATHS.web), **kw)

    def _auth(self) -> bool:
        tok = os.environ.get("CINEMA_TOKEN")
        return not tok or self.headers.get("X-Cinema-Token") == tok

    def _same_origin(self) -> bool:
        """Downloads are triggered by POST, so refuse requests another website makes from your browser:
        they must be JSON (which forces a CORS preflight this server never approves) and, when the browser
        names an origin, it must be this server's own."""
        from urllib.parse import urlsplit
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return False
        origin = self.headers.get("Origin")
        return not origin or urlsplit(origin).netloc == (self.headers.get("Host") or "")

    def _events_ok(self, query: dict) -> bool:
        """The live feed is a plain GET (EventSource can't send headers): with CINEMA_TOKEN set, the token may come
        as ?token=; without one, refuse requests other websites make from your browser."""
        from urllib.parse import urlsplit
        tok = os.environ.get("CINEMA_TOKEN")
        if tok:
            return self.headers.get("X-Cinema-Token") == tok or (query.get("token") or [""])[0] == tok
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != (self.headers.get("Host") or ""):
            return False
        return (self.headers.get("Sec-Fetch-Site") or "same-origin") in ("same-origin", "none")

    def _sse(self, query: dict) -> None:
        """Server-Sent Events: one ``job`` event per visible change, a comment every 15 s to keep proxies open.
        Closes after 10 minutes; the browser reconnects with Last-Event-ID and misses nothing still buffered."""
        import time as _t
        from .acquire import notify
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            seq = int(self.headers.get("Last-Event-ID") or (query.get("since") or ["-1"])[0])
        except ValueError:
            seq = -1
        if seq < 0 or seq > notify.current_seq():
            seq = notify.current_seq()
        end = _t.time() + 600
        try:
            self.wfile.write(f"retry: 3000\nevent: hello\ndata: {json.dumps({'seq': seq})}\n\n".encode())
            self.wfile.flush()
            while _t.time() < end and not SHUTDOWN.is_set():
                evs = notify.since(seq, timeout=15)
                if SHUTDOWN.is_set():
                    break
                if not evs:
                    self.wfile.write(b": ping\n\n")
                for n, e in evs:
                    self.wfile.write(f"id: {n}\nevent: {e.get('type', 'job')}\ndata: {json.dumps(e, default=str)}\n\n".encode())
                    seq = n
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        self.close_connection = True

    def _json(self, code: int, obj) -> None:
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _tmdb(self):
        from .tmdb import TMDB
        with _API_LOCK:
            if not hasattr(Handler, "_api"):
                Handler._api = TMDB()
        return Handler._api

    def do_GET(self):
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
        owned = (parse_qs(u.query).get("owned") or ["0"])[0] in ("1", "true", "yes")
        if u.path == "/api/plex/events":
            if not self._events_ok(parse_qs(u.query)):
                return self._json(401, {"error": "token required"})
            return self._sse(parse_qs(u.query))
        if u.path.startswith("/api/craft/"):
            if not self._auth():
                return self._json(401, {"error": "token required"})
            from .craft import api as craft
            return self._json(*craft.get(u.path, parse_qs(u.query)))
        if u.path == "/api/next":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from . import nextup, shown
                r = nextup.report(force=bool(parse_qs(u.query).get("refresh")), owned_only=owned)
                shown.page("next", r, owned)
                return self._json(200, r)
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path in ("/api/genres", "/api/genre"):
            if not self._auth():
                return self._json(401, {"error": "token required"})
            from . import genres, shown
            try:
                if u.path == "/api/genres":
                    return self._json(200, genres.summary())
                r = genres.one((parse_qs(u.query).get("g") or [""])[0], owned_only=owned)
                shown.page("genre", r, owned)
                return self._json(200, r)
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path.startswith("/api/discover"):
            if not self._auth():
                return self._json(401, {"error": "token required"})
            from . import explore, shown
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/api/discover":
                    r = explore.lanes(q.get("seed", ""), owned_only=owned)
                    shown.page("discover", r, owned)
                    return self._json(200, r)
                if u.path == "/api/discover/rewatch":
                    return self._json(200, explore.rewatch_page(q.get("seed", "")))
                if u.path == "/api/discover/find":
                    r = explore.find(**{k: q[k] for k in ("mood", "length", "era", "colour", "genre", "seed") if k in q}, owned_only=owned)
                    shown.page("find", r, owned)
                    return self._json(200, r)
                if u.path == "/api/discover/surprise":
                    r = explore.surprise(q.get("seed", ""))
                    shown.page("find", r)
                    return self._json(200, r)
                if u.path == "/api/discover/duel":
                    return self._json(200, explore.duel(q.get("seed", "")))
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path in ("/api/taste", "/api/taste/blame", "/api/forme/palettes"):
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from . import taste
                if u.path == "/api/taste/blame":
                    return self._json(200, {"options": taste.blame_options(int((parse_qs(u.query).get("id") or ["0"])[0]))})
                if u.path == "/api/forme/palettes":
                    from . import palettes
                    return self._json(200, palettes.report(start=True))
                from .nextup import _embeddings
                ids = [int(i) for i in _embeddings()["pool"]["ids"]]
                from .nextup import live_seen
                P = taste.pool_adjustments(ids)
                return self._json(200, {**taste.load(), **P, "blocked": sorted(set(P["blocked"]) | live_seen())})
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path == "/api/plex/autopilot":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from .acquire import autopilot
                return self._json(200, {**autopilot.status(), "plan": autopilot.plan(12)})
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path == "/api/blindspots":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from .blindspots import engine
                mw = int((parse_qs(u.query).get("max_watches") or ["0"])[0])
                return self._json(200, engine.report(max_watches=mw))
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path == "/api/blindspots/health":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from .blindspots import engine
                return self._json(200, engine.health())
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path == "/api/plex/health":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from . import plexhealth
                return self._json(200, {**plexhealth.report(), "startup_problems": _problems()})
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if u.path == "/api/search":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            q = (parse_qs(u.query).get("q") or [""])[0].strip()
            if len(q) < 2:
                return self._json(200, {"results": []})
            try:
                res = self._tmdb().search_movie(q)
            except Exception as e:
                return self._json(502, {"error": str(e)})
            out = [{"id": r["id"], "t": r.get("title"), "y": (r.get("release_date") or "")[:4], "p": r.get("poster_path"),
                    "ov": (r.get("overview") or "")[:200], "vc": r.get("vote_count")} for r in res[:20]]
            return self._json(200, {"results": out})
        if u.path.startswith("/api/film/"):
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from .catalog import compact_movie
                from .pipeline import film_detail
                d = self._tmdb().movie(int(u.path.rsplit("/", 1)[1]))
                return self._json(200, film_detail(compact_movie(d)) if d else {"error": "not found"})
            except Exception as e:
                return self._json(502, {"error": str(e)})
        if u.path == "/api/seeding/legacy-audit":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            from .acquire import home
            audit = home.legacy_audit()
            fmt = (parse_qs(u.query).get("format") or [""])[0].lower()
            if fmt in ("csv", "txt", "text"):
                data = (audit["checklist_csv"] if fmt == "csv" else audit["checklist_text"]).encode("utf-8")
                ctype = "text/csv; charset=utf-8" if fmt == "csv" else "text/plain; charset=utf-8"
                ext = "csv" if fmt == "csv" else "txt"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="tracker-checklist.{ext}"')
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            return self._json(200, audit)
        if u.path == "/api/plex/status":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            from .acquire import hold, home, jobs, storage
            from .acquire import load as pc
            from .acquire.settings import load
            try:
                from .acquire import autopilot
                L = autopilot.library()
                lib = sorted(L.get("tmdb") or ())
                links = {"machine": L.get("machine"), "keys": {str(k): v for k, v in (L.get("rating_keys") or {}).items()}}
                unwatched = sorted(autopilot.owned_unwatched(L))
            except Exception:
                lib, links, unwatched = [], {}, []
            s_cfg = load()
            stor = storage.snapshot(jobs.all_jobs_raw(), s_cfg, active_space=dict(jobs._SPACE))
            return self._json(200, {"config": s_cfg.public(), "jobs": jobs.list_jobs_for_api(60), "library": lib,
                                    "plex_links": links, "unwatched": unwatched, "paused_all": hold.since(), "home": home.status(),
                                    "torbox_slots": jobs.slots_telemetry(), "storage": stor, "throughput": pc.snapshot(),
                                    "startup_problems": _problems()})
        if u.path == "/api/plex/releases":
            if not self._auth():
                return self._json(401, {"error": "token required"})
            try:
                from .acquire import jobs
                from .acquire.settings import load
                tid = int((parse_qs(u.query).get("tmdb") or ["0"])[0])
                film = jobs.film_info(tid)
                cands, report = jobs.find_candidates(load(), film, log=lambda m: None)
                keep = ("title", "size", "seeders", "source", "res", "group", "cached", "why", "hash", "score", "private")
                out = [{k: c.get(k) for k in keep} for c in cands if c["score"] != float("-inf")][:25]
                return self._json(200, {"film": film, "releases": out, "sources": report})
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if self.path.startswith("/api/status"):
            if not self._auth():         # enough to tell the app (and the desktop launcher) the server is up
                return self._json(200, {"server": True})
            return self._json(200, {"server": True, "running": STATE["running"], "last": STATE["last"],
                                    "log": STATE["log"][-30:]})
        if self.path.startswith("/data/") and not self._auth():
            return self._json(401, {"error": "token required"})
        if u.path == "/data/bundle.json" and PATHS.bundle != PATHS.web / "data" / "bundle.json":
            return self._bundle()            # CINEMA_HOME moved the bundle out of web/ (e.g. the test sample)
        return super().do_GET()

    def _bundle(self) -> None:
        try:
            b = PATHS.bundle.read_bytes()
        except OSError:
            return self._json(404, {"error": "no bundle"})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        craft_call = self.path.startswith("/api/craft/")
        if not self._auth():             # Craft Studio answers a wrong token with 403, like a wrong origin
            return self._json(403 if craft_call else 401, {"error": "token required"})
        if not self._same_origin():      # every POST changes something: refuse other websites' requests outright
            return self._json(403, {"error": "cross-site request refused"})
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            return self._json(400, {"error": "bad Content-Length"})
        if n < 0:
            return self._json(400, {"error": "bad Content-Length"})
        if n > 1_000_000:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:                  # not JSON, or not UTF-8
            return self._json(400, {"error": "bad json"})
        if not isinstance(body, dict):      # every endpoint reads named fields: a list or a number used to crash it
            return self._json(400, {"error": "the body must be a JSON object"})
        if craft_call:
            from .craft import api as craft
            return self._json(*craft.post(self.path, body))
        if self.path == "/api/feedback":
            evs = body.get("events", [])
            return self._json(200, {"saved": append_feedback(evs if isinstance(evs, list) else [])})
        if self.path == "/api/taste":
            from . import taste
            from .nextup import _embeddings
            try:
                added = None
                if body.get("rule"):
                    r = body["rule"]
                    taste.add_rule(str(r["key"]), int(r.get("w", 0)), str(r.get("label") or ""), str(r.get("why") or ""))
                if body.get("remove"):
                    taste.remove_rule(str(body["remove"]))
                if body.get("text"):
                    _, added = taste.add_text(str(body["text"])[:600])
                if body.get("bad"):
                    b = body["bad"]
                    taste.report_bad(int(b["id"]), str(b.get("title") or ""), str(b.get("why") or ""), list(b.get("keys") or [])[:8])
                if body.get("unbad"):
                    taste.unbad(int(body["unbad"]))
                if body.get("reset"):
                    taste.reset()
                ids = [int(i) for i in _embeddings()["pool"]["ids"]]
                from .nextup import live_seen
                P = taste.pool_adjustments(ids)
                return self._json(200, {**taste.load(), **P, "blocked": sorted(set(P["blocked"]) | live_seen()), "added": added})
            except Exception as e:
                return self._json(400, {"error": str(e)[:300]})
        if self.path == "/api/discover/duel":
            from . import explore
            return self._json(200, explore.duel_pick(int(body["win"]), int(body["lose"])))
        if self.path == "/api/next/tell":
            from . import nextup
            try:
                nextup.tell_set(int(body["tmdb_id"]), str(body.get("title") or ""), dict(body.get("aspects") or {}))
                return self._json(200, nextup.report())
            except Exception as e:
                return self._json(400, {"error": str(e)[:300]})
        if self.path == "/api/next/last":
            from . import nextup
            try:
                nextup.set_last(None if body.get("clear") else int(body.get("tmdb_id")), str(body.get("title") or ""),
                                body.get("year"))
                return self._json(200, nextup.report())
            except Exception as e:
                return self._json(400, {"error": str(e)[:300]})
        if self.path == "/api/plex/autopilot":
            from .acquire import autopilot
            try:
                if body.get("settings"):
                    autopilot.update_settings(body["settings"])
                msg = autopilot.step(force=True) if body.get("add_now") else None
                return self._json(200, {**autopilot.status(), "msg": msg})
            except Exception as e:
                return self._json(502, {"error": str(e)[:300]})
        if self.path == "/api/plex/add":
            from .acquire import jobs, tier
            try:
                tid = int(body.get("tmdb_id"))
            except (TypeError, ValueError):
                return self._json(400, {"error": "tmdb_id required"})
            y = body.get("year")
            yr = int(y) if str(y or "").isdigit() else None
            q = body.get("quality")    # showcase / standard / light; left out, the film is weighed (acquire/tier.py)
            if q is not None and q not in tier.TIERS:
                return self._json(400, {"error": "quality is showcase, standard or light"})
            # Cedric (2026-12-22): never fetch a film he's seen "unless instructed". A click in the app is his
            # instruction (seen_ok); so is asking for a better copy of a film he has (upgrade). Anything else is checked.
            if not body.get("seen_ok") and not body.get("upgrade"):
                try:
                    seen = jobs.seen_already(tid, str(body.get("title") or ""), yr)
                except Exception as e:
                    return self._json(503, {"error": f"couldn't check whether you've seen it ({str(e)[:120]}); "
                                                     "send seen_ok to add it anyway"})
                if seen:
                    return self._json(409, {"error": "you've already seen this film; send seen_ok to add it anyway",
                                             "seen": True})
            up = body.get("upgrade")      # release names, best first: fetch exactly these in place of the copy in Plex
            up = [str(x) for x in up if str(x).strip()] if isinstance(up, list) else None
            j = jobs.submit(tid, str(body.get("title") or ""), int(y) if str(y or "").isdigit() else None,
                            body.get("hash") or None, upgrade=up or None, rush=bool(body.get("rush")), quality=q)
            return self._json(202, {k: v for k, v in j.items() if k != "candidates"})
        if self.path == "/api/plex/rush":
            from .acquire import jobs
            j = jobs.set_rush(str(body.get("id") or ""), body.get("on", True) is not False)
            if not j:
                return self._json(404, {"error": "no such job"})
            return self._json(200, {"id": j["id"], "rush": bool(j.get("rush"))})
        if self.path in ("/api/plex/pause", "/api/plex/resume"):
            from .acquire import jobs
            f = jobs.pause if self.path.endswith("pause") else jobs.resume
            return self._json(200, {"ok": f(str(body.get("id") or ""))})
        if self.path in ("/api/plex/pause-all", "/api/plex/resume-all"):
            from .acquire import hold
            return self._json(200, {"ok": True, "paused_all": hold.switch(self.path.endswith("pause-all"))})
        if self.path == "/api/plex/size":
            from .acquire import jobs
            return self._json(200, {"ok": jobs.answer_size(str(body.get("id") or ""), bool(body.get("big")))})
        if self.path == "/api/plex/reveal":
            from .acquire import jobs
            return self._json(200, jobs.reveal(str(body.get("id") or "")))
        if self.path == "/api/plex/retry":
            from .acquire import jobs
            # a failed film carries on as the same job; anything else is the same request again, keeping the
            # release you picked, the size cap, who asked and why
            n = jobs.retry(str(body.get("id") or ""))
            if not n:
                return self._json(404, {"error": "no such job"})
            return self._json(202, {k: v for k, v in n.items() if k != "candidates"})
        if self.path == "/api/plex/cancel":
            from .acquire import jobs
            return self._json(200, {"cancelled": jobs.cancel(str(body.get("id") or ""))})
        if self.path == "/api/blindspots/prefs":
            from .blindspots import prefs
            muted = body.get("muted_genres")
            if not isinstance(muted, list):
                return self._json(400, {"error": "muted_genres must be a list of genre names"})
            saved = prefs.save_prefs([str(g) for g in muted])
            return self._json(200, saved.model_dump())
        if self.path == "/api/seeding/legacy-audit/ack":
            from .acquire import home
            hashes = body.get("hashes") if isinstance(body.get("hashes"), list) else None
            return self._json(200, home.acknowledge_legacy(hashes=hashes, all_items=bool(body.get("all"))))
        if self.path == "/api/shutdown":
            peer = (self.client_address[0] if self.client_address else "")
            if peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return self._json(403, {"error": "shutdown is localhost-only"})
            self._json(200, {"ok": True, "stopping": True})
            threading.Thread(target=request_shutdown, args=(self.server,), name="graceful-shutdown", daemon=True).start()
            return
        if self.path in ("/api/retrain", "/api/sync", "/api/full"):
            kind = {"/api/retrain": "retrain", "/api/sync": "sync", "/api/full": "full"}[self.path]
            if not _start_job(kind):
                return self._json(409, {"error": "a job is already running"})
            return self._json(202, {"started": kind})
        return self._json(404, {"error": "unknown endpoint"})

    def log_message(self, fmt, *args):
        pass


class _Server(ThreadingHTTPServer):
    # On Windows "reuse address" lets a second copy of the app share the port with the first, and both would then run
    # the download queue. Without it the second copy stops with an error, as it should.
    allow_reuse_address = os.name != "nt"


# Background parts that failed to start: shown in /api/plex/status and /api/plex/health and in the app's log, so a
# part that isn't running is never mistaken for one that's running quietly.
STARTUP_PROBLEMS: dict[str, str] = {}


def _start_part(name: str, module: str, func: str) -> bool:
    """Start one background part on its own: a failure (even failing to import) is logged in full and recorded, and
    the other parts still start."""
    try:
        getattr(importlib.import_module(module), func)()
        STARTUP_PROBLEMS.pop(name, None)
        return True
    except Exception as e:
        LOG.exception("%s didn't start", name)
        STARTUP_PROBLEMS[name] = f"{type(e).__name__}: {e}"[:300]
        print(f"{name} didn't start: {e}")
        return False


def _resume_jobs() -> None:
    from .acquire import jobs
    n = jobs.resume_unfinished()
    if n:
        print(f"Resuming {n} unfinished Add to Plex job(s)")


# Started in this order, each on its own, so one failing never keeps the next from starting.
PARTS = (("Plex playback watch", "cinema.acquire.watching", "start"),        # no copying while a film plays in Plex
         ("Add to Plex resume", "cinema.server", "_resume_jobs"),
         ("TorBox/qBit control plane", "cinema.acquire.jobs", "start_control_plane"),  # 30s slot reconciliation & nudge
         ("private-tracker seed guard", "cinema.acquire.jobs", "start_seed_guard"),
         ("seeding from this PC", "cinema.acquire.home", "start"),          # private trackers through qBittorrent
         ("Add to Plex self-heal", "cinema.acquire.selfheal", "start"),     # failed films are tried again by themselves
         ("Plex health monitor", "cinema.plexhealth", "start"),             # watches Plex every 15 s
         ("Plex autopilot", "cinema.acquire.autopilot", "start"),           # fills Plex from recommendations
         ("nightly backup", "cinema.backup", "start"),                      # a copy of the app's records on another drive
         ("Craft Studio scanner", "cinema.craft.bitstream", "start"))       # finishes scans you asked for, never during a film


def _problems() -> dict[str, str]:
    """Parts that didn't start, plus a backup or seeding that keeps failing (they must never fail quietly)."""
    from . import backup
    from .acquire import home
    bad = {"nightly backup": backup.problem(), "seeding from this PC": home.problem()}
    return {**STARTUP_PROBLEMS, **{k: v for k, v in bad.items() if v}}


def _log_to_file() -> None:
    """Warnings from the download queue and its helpers go to data/logs/app.log (kept to 5 x 2 MB). The app starts
    at logon without a console window, so without this they went nowhere. Leaves any logging already set up alone."""
    root = logging.getLogger()
    if root.handlers:
        return
    from logging.handlers import RotatingFileHandler
    try:
        d = PATHS.data / "logs"
        d.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(d / "app.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    except OSError as e:
        print("couldn't open the app log:", e)
        return
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(h)
    root.setLevel(logging.INFO)


def _wake_all() -> None:
    """Wake every cooperative background waiter immediately when shutting down."""
    SHUTDOWN.set()
    try:
        from .acquire import jobs, notify
        jobs.wake_control_plane()
        with jobs._TURN:
            jobs._TURN.notify_all()
        notify.wake()
    except Exception:
        pass


def request_shutdown(srv: ThreadingHTTPServer | None = None) -> None:
    """Signal all cooperative background loops and stop the HTTP server loop cleanly."""
    _wake_all()
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass


def join_background(timeout: float = 3.0) -> None:
    """Join registered background threads with a bounded total timeout so exit stays under 5 s."""
    deadline = time.time() + timeout
    for t in background_threads():
        if t is threading.current_thread():
            continue
        left = deadline - time.time()
        if left <= 0:
            break
        t.join(timeout=left)


def make_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    SHUTDOWN.clear()
    srv = _Server((host, port), Handler)
    srv.daemon_threads = True
    _log_to_file()
    for name, module, func in PARTS:
        _start_part(name, module, func)
    return srv


def _install_signal_handlers(srv: ThreadingHTTPServer) -> None:
    if threading.current_thread() is not threading.main_thread():
        return

    def _on_signal(signum, frame):
        threading.Thread(target=request_shutdown, args=(srv,), name="signal-shutdown", daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    print(f"Serving {PATHS.web} on http://{host}:{port}", flush=True)
    srv = make_server(host, port)
    _install_signal_handlers(srv)
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        _wake_all()
        join_background(timeout=3.0)
        srv.server_close()
        try:
            from .acquire import store
            store.close_all()
        except Exception:
            pass
        try:
            from .craft import db as craft_db
            craft_db.close_all()
        except Exception:
            pass
