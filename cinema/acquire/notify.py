"""Job updates as they happen: a live feed for open browsers (Server-Sent Events) and optional phone alerts.

Live feed: every job change is published here; ``GET /api/plex/events`` (server.py) streams them, so the app updates
the moment a film moves on instead of asking every 3 seconds.

Phone alerts (off by default) use ntfy (https://ntfy.sh, free, no account): set NTFY_TOPIC in .env to a long,
unguessable name, subscribe to that topic in the ntfy phone app, and you get one short alert when a film
  * needs your answer (``asking``: the best copy is over 50 GB),
  * is ready to watch in Plex (``done``),
  * failed.
Nothing else is sent. NTFY_URL points at your own ntfy server if you run one.
"""
from __future__ import annotations

import collections
import logging
import threading
import time
import urllib.request

from .settings import load

LOG = logging.getLogger(__name__)
ALERT = {"asking", "done", "failed"}
_COND = threading.Condition()
_EVENTS: collections.deque = collections.deque(maxlen=500)   # (seq, event) for clients catching up
_SEQ = [0]
_LAST: dict[str, tuple] = {}                                 # job id -> what was last published, to skip repeats
_SENT: set[tuple[str, str]] = set()                          # (job id, status) already pushed to the phone
KEYS = ("id", "tmdb", "title", "year", "status", "progress", "eta", "speed", "error", "updated", "bytes", "total_bytes")


# ------------------------------------------------------------------------------------------ live feed
def publish(event: dict) -> int:
    with _COND:
        _SEQ[0] += 1
        _EVENTS.append((_SEQ[0], event))
        _COND.notify_all()
        return _SEQ[0]


def current_seq() -> int:
    return _SEQ[0]


def wake() -> None:
    """Wake any SSE listener waiting in since() (e.g. during graceful shutdown)."""
    with _COND:
        _COND.notify_all()


def since(seq: int, timeout: float = 15.0) -> list[tuple[int, dict]]:
    """Events newer than ``seq``, waiting up to ``timeout`` seconds for the first one."""
    from ..config import SHUTDOWN
    end = time.time() + timeout
    with _COND:
        while _SEQ[0] <= seq and not SHUTDOWN.is_set():
            left = end - time.time()
            if left <= 0:
                return []
            _COND.wait(min(left, 1.0))
        return [(n, e) for n, e in _EVENTS if n > seq]


def job_event(j: dict, before: str | None = None) -> None:
    """Called on every job update (jobs._upd). Publishes a small event when something visible changed, and sends a
    phone alert when the film reaches asking, done or failed."""
    if not j or not j.get("id"):
        return
    ev = {k: j.get(k) for k in KEYS if j.get(k) is not None}
    if j.get("log"):
        ev["msg"] = j["log"][-1]
    sig = (ev.get("status"), round(float(ev.get("progress") or 0), 3), ev.get("msg"))
    if _LAST.get(j["id"]) == sig:
        return
    _LAST[j["id"]] = sig
    publish({"type": "job", "job": ev})
    st = j.get("status")
    if st in ALERT and st != before:
        alert(j)


# ------------------------------------------------------------------------------------------ phone alerts
def message(j: dict) -> dict | None:
    """The alert for a job, or None if its status isn't one that alerts."""
    name = f"{j.get('title') or 'A film'}" + (f" ({j['year']})" if j.get("year") else "")
    st = j.get("status")
    if st == "done":
        return {"title": "Ready in Plex", "body": f"{name} is ready to watch.", "tags": "clapper", "priority": "default"}
    if st == "asking":
        ask = (j.get("ask") or {}).get("big") or {}
        size = f" The best copy is {ask['gb']} GB." if ask.get("gb") else ""
        return {"title": "Big file: your call", "body": f"{name} needs your answer in Downloads.{size}",
                "tags": "question", "priority": "high"}
    if st == "failed":
        err = str(j.get("error") or "").strip()
        return {"title": "Download failed", "body": f"{name} failed" + (f": {err[:160]}" if err else "."),
                "tags": "warning", "priority": "default"}
    return None


def _post(url: str, data: bytes, headers: dict, timeout: float = 15) -> int:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def send(title: str, body: str, tags: str = "", priority: str = "default", settings=None) -> bool:
    """Push one alert to the ntfy topic. False (and nothing sent) when NTFY_TOPIC isn't set or the push failed."""
    s = settings or load()
    topic = getattr(s, "ntfy_topic", "")
    if not topic:
        return False
    url = f"{(getattr(s, 'ntfy_url', '') or 'https://ntfy.sh').rstrip('/')}/{topic}"
    # HTTP headers must be latin-1: titles with other characters go in the body instead
    safe_title = title.encode("latin-1", "replace").decode("latin-1")
    headers = {"Title": safe_title, "Priority": priority, "Content-Type": "text/plain; charset=utf-8"}
    if tags:
        headers["Tags"] = tags
    try:
        return 200 <= _post(url, body.encode("utf-8"), headers) < 300
    except Exception as e:
        LOG.warning("ntfy alert not sent: %s", e)
        return False


def alert(j: dict, background: bool = True) -> bool:
    """Send the alert for this job's status once (a restart or a repeated update never sends it twice)."""
    m = message(j)
    s = load()
    if not m or not getattr(s, "ntfy_topic", ""):
        return False
    key = (str(j.get("id")), str(j.get("status")))
    if key in _SENT:
        return False
    _SENT.add(key)
    go = lambda: send(m["title"], m["body"], m["tags"], m["priority"], settings=s)
    if background:
        threading.Thread(target=go, name="ntfy", daemon=True).start()
        return True
    return go()
