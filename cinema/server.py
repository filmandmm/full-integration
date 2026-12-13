"""Tiny local server (stdlib only): serves the web app and a JSON API for feedback/sync/retrain.

Run on your own machine (e.g. the Plex server) and reach it from the iPhone over Tailscale.
Binds to 127.0.0.1 by default; use ``--host 0.0.0.0`` only on a trusted network.
Optional shared token: set CINEMA_TOKEN in .env; the app then sends it as ``X-Cinema-Token``.
"""
from __future__ import annotations

import json
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import PATHS
from .dataset import append_feedback

STATE = {"running": False, "last": None, "log": []}


def _job(kind: str):
    """Run the job as a fresh `python -m cinema ...` process, so it always uses the code currently on disk
    (a long-running server would otherwise mix old in-memory modules with updated files)."""
    import subprocess
    import sys
    args = {"retrain": ["train", "--no-validate"], "sync": ["nightly"], "full": ["full"]}[kind]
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
        STATE["running"] = False


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(PATHS.web), **kw)

    def _auth(self) -> bool:
        tok = os.environ.get("CINEMA_TOKEN")
        return not tok or self.headers.get("X-Cinema-Token") == tok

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
        if not hasattr(Handler, "_api"):
            Handler._api = TMDB()
        return Handler._api

    def do_GET(self):
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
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
        if self.path.startswith("/api/status"):
            return self._json(200, {"server": True, "running": STATE["running"], "last": STATE["last"],
                                    "log": STATE["log"][-30:]})
        if self.path.startswith("/data/") and not self._auth():
            return self._json(401, {"error": "token required"})
        return super().do_GET()

    def do_POST(self):
        if not self._auth():
            return self._json(401, {"error": "token required"})
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 1_000_000:
            return self._json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "bad json"})
        if self.path == "/api/feedback":
            evs = body.get("events", [])
            return self._json(200, {"saved": append_feedback(evs if isinstance(evs, list) else [])})
        if self.path in ("/api/retrain", "/api/sync", "/api/full"):
            if STATE["running"]:
                return self._json(409, {"error": "a job is already running"})
            kind = {"/api/retrain": "retrain", "/api/sync": "sync", "/api/full": "full"}[self.path]
            threading.Thread(target=_job, args=(kind,), daemon=True).start()
            return self._json(202, {"started": kind})
        return self._json(404, {"error": "unknown endpoint"})

    def log_message(self, fmt, *args):
        pass


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    print(f"Serving {PATHS.web} on http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
