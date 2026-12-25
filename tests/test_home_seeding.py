"""Seeding from this PC, the hard parts: qBittorrent's login and answers (against a local stand-in for its Web API),
your pauses, recovery after failures, seeding the tracker never heard about, cleanup safety, and what survives a
restart. No network: the stand-in listens on 127.0.0.1 only."""
import json
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cinema.acquire import home
from cinema.acquire.http import HTTPError
from tests.test_home import on_disk, pc, torrent  # noqa: F401


# ------------------------------------------------------------------------------------------------ qBittorrent's Web API
class WebUI:
    """Just enough of qBittorrent's Web API: login with a session cookie, the cross-site check, and a few reads."""

    def __init__(self, password="secret", cookie="QBT_SID_8080", answer=None):
        self.password, self.cookie, self.answer = password, cookie, answer
        self.sessions, self.logins, self.seen = set(), 0, []
        ui = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, headers=()):
                b = body if isinstance(body, bytes) else body.encode()
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _authed(self):
                c = self.headers.get("Cookie") or ""
                return any(f"{ui.cookie}={sid}" in c for sid in ui.sessions)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                ui.seen.append(("POST", self.path, self.headers.get("Origin"), self.headers.get("Referer")))
                if self.path.endswith("/auth/login"):
                    ui.logins += 1
                    f = urllib.parse.parse_qs(body)
                    if f.get("password") == [ui.password]:
                        sid = f"s{ui.logins}"
                        ui.sessions.add(sid)
                        return self._send(200, "Ok.", [("Set-Cookie", f"{ui.cookie}={sid}; HttpOnly; path=/")])
                    return self._send(200, "Fails.")             # qBittorrent says no with a 200
                if not self._authed():
                    return self._send(403, "Forbidden")
                return self._send(200, "")

            def do_GET(self):
                ui.seen.append(("GET", self.path, None, None))
                if not self._authed():
                    return self._send(403, "Forbidden")
                if "/app/version" in self.path:
                    return self._send(200, ui.answer if ui.answer is not None else "v5.0.3")
                if "/torrents/info" in self.path:
                    return self._send(200, json.dumps([{"hash": "a" * 40, "state": "stalledUP"}]))
                return self._send(200, "[]")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def webui():
    made = []

    def make(**kw):
        made.append(WebUI(**kw))
        return made[-1]
    yield make
    for w in made:
        w.close()


def test_logs_in_once_with_the_session_cookie_and_sends_the_cross_site_headers(webui):
    ui = webui()
    q = home.Qbit(ui.url, "user", "secret")
    assert q.version() == "v5.0.3" and q.mine()[0]["state"] == "stalledUP"
    q.stop("a" * 40)
    assert ui.logins == 1 and q.cookie.startswith("QBT_SID_8080=")            # 5.x cookie name, kept for every call
    post = [x for x in ui.seen if x[0] == "POST" and "login" not in x[1]][0]
    assert post[2] == ui.url and post[3] == ui.url + "/"
    ui.sessions.clear()                                                       # qBittorrent restarted: session gone
    assert q.version() == "v5.0.3" and ui.logins == 2                         # logs in again by itself, once


def test_a_wrong_password_or_none_is_refused_not_taken_for_qbittorrent_being_down(webui):
    ui = webui()
    with pytest.raises(home.Refused, match="turned down"):
        home.Qbit(ui.url, "user", "wrong").version()                          # 200 "Fails." is still a no
    with pytest.raises(home.Refused, match="QBIT_PASSWORD"):
        home.Qbit(ui.url).version()                                           # no password and no localhost bypass


def test_an_answer_that_isnt_qbittorrents_is_refused(webui):
    ui = webui(answer="<html>login</html>")
    with pytest.raises(home.BadAnswer):
        home.Qbit(ui.url, "user", "secret").version()
    with pytest.raises(home.BadAnswer):
        home._rows("<html>", "its torrents")
    with pytest.raises(home.BadAnswer):
        home._rows([1, 2], "its torrents")
    assert home._rows(None, "x") == [] and home._rows([{"a": 1}], "x") == [{"a": 1}]


def test_refused_is_reported_and_qbittorrent_isnt_started_a_second_time(monkeypatch):
    s = home.load()
    s.qbit_url = "http://127.0.0.1:1"
    launched = []
    monkeypatch.setattr(home, "_launch", lambda s: launched.append(1))
    monkeypatch.setattr(home.Qbit, "version", lambda self: (_ for _ in ()).throw(home.Refused("no entry")))
    with pytest.raises(home.Refused):
        home.client(s)
    assert launched == [] and home._S["error"] == "no entry"
    monkeypatch.setattr(home.Qbit, "version", lambda self: (_ for _ in ()).throw(HTTPError(0, "cannot reach")))
    with pytest.raises(HTTPError):
        home.client(s)
    assert launched == [1] and "isn't answering" in home._S["error"]
    monkeypatch.setattr(home.Qbit, "version", lambda self: "v5.0.3")
    monkeypatch.setattr(home.Qbit, "prefs", lambda self: {"queueing_enabled": False})
    home.client(s)
    assert home._S["restarted"] and not home._S["down_since"] and home._S["error"] == ""


def test_qbittorrents_own_settings_are_never_changed():
    assert not hasattr(home, "PREFS") and not hasattr(home.Qbit, "set_prefs") and not hasattr(home.Qbit, "upload_limit")


# ------------------------------------------------------------------------------------------------ seeding
def _seeding(pc, name="Film 1995", size=2000):  # noqa: F811
    data = os.urandom(size)
    blob, d = torrent(name + ".mkv", {name + ".mkv": data})
    pc.c.know(blob, d)
    assert home.seed_existing(pc.c, blob, on_disk(pc, name.replace(" 19", " (19") + ")", data), pc.s) == ""
    h = home.parse_torrent(blob)["hash"]
    home._note(h, "", name)
    return h


def test_a_pause_you_make_in_qbittorrent_is_kept_and_your_resume_is_noticed(pc):  # noqa: F811
    h = _seeding(pc)
    home.tend(pc.c, pc.s)
    assert home.status()["seeding"] == 1 and ("no_share_limit", h) in pc.c.log
    pc.c.pause_in_qbittorrent(h)
    pc.c.log.clear()
    home.tend(pc.c, pc.s); home.tend(pc.c, pc.s)
    assert ("start", h) not in pc.c.log and home.status()["paused"] == ["Film 1995.mkv"]
    assert [r["state"] for r in home.status()["torrents"]] == ["paused"]
    pc.c.start(h)                                                            # you start it again
    home.tend(pc.c, pc.s)
    assert home.status()["paused"] == [] and home.status()["seeding"] == 1


def test_a_seed_stopped_by_a_qbittorrent_restart_is_started_again_but_not_forever(pc):  # noqa: F811
    h = _seeding(pc)
    home.tend(pc.c, pc.s)
    pc.c.pause_in_qbittorrent(h)
    home._S["restarted"] = True                                              # qBittorrent was away in between
    pc.c.log.clear()
    home.tend(pc.c, pc.s)
    assert ("start", h) in pc.c.log and home.status()["paused"] == []
    for _ in range(home.RECOVER_TRIES):                                      # it keeps stopping by itself
        home._S["restarted"] = True
        pc.c.pause_in_qbittorrent(h)
        home.tend(pc.c, pc.s)
    assert home.status()["broken"] == ["Film 1995.mkv (keeps stopping)"] and home.status()["recoveries"] == home.RECOVER_TRIES


def test_seeding_the_tracker_never_heard_about_doesnt_count(pc, monkeypatch):  # noqa: F811
    h = _seeding(pc)
    pc.c.tr[h] = [{"url": "https://tracker.example-host/a/user", "status": 4, "msg": "unregistered torrent"}]
    t0 = time.time()
    monkeypatch.setattr(home.time, "time", lambda: t0)
    home.tend(pc.c, pc.s)
    for k in range(1, 4):                                                    # three looks, 5 minutes apart
        monkeypatch.setattr(home.time, "time", lambda k=k: t0 + k * home.TEND_EVERY)
        home.tend(pc.c, pc.s)
    row = home.status()["torrents"][0]
    assert row["tracker"] == "failing" and row["tracker_msg"] == "unregistered torrent"
    assert home._kv("home_lost", {})[h] == 3 * home.TEND_EVERY
    need = pc.s.private_seed_hours * 3600 * home.MARGIN
    pc.c.t[h]["seeding_time"] = need + 600                                   # enough by qBittorrent's own count...
    home.tend(pc.c, pc.s)
    assert not home.stopped(pc.c.one(h))                                     # ...but 15 minutes never reached the tracker
    pc.c.t[h]["seeding_time"] = need + 3 * home.TEND_EVERY
    pc.c.tr[h][0]["status"] = 2
    home.tend(pc.c, pc.s)
    assert home.stopped(pc.c.one(h)) and h in home._kv("home_done", {})      # done, with the evidence kept


def test_a_seed_qbittorrents_queue_holds_back_is_started_by_force(pc):  # noqa: F811
    h = _seeding(pc)
    pc.c.t[h]["state"] = "queuedUP"
    home.tend(pc.c, pc.s)
    assert ("force_start", h) in pc.c.log and home.status()["torrents"][0]["state"] == "queued"


def test_outstanding_seeding_survives_three_restarts(pc):  # noqa: F811
    h = _seeding(pc)
    home.tend(pc.c, pc.s)
    pc.c.pause_in_qbittorrent(h)
    home.tend(pc.c, pc.s)
    pc.c.log.clear()
    for _ in range(3):                                                       # the app starts again from nothing
        home._S.clear()
        home._S.update(home._fresh())
        home._STOPPED_HERE.clear()
        home.tend(pc.c, pc.s)
        assert home.status()["paused"] == ["Film 1995.mkv"] and ("start", h) not in pc.c.log
    pc.c.start(h)
    home._S.clear(); home._S.update(home._fresh())
    home.tend(pc.c, pc.s)
    assert home.status()["seeding"] == 1 and home.status()["paused"] == []


def test_a_film_that_vanished_from_qbittorrent_before_its_share_is_owed_again(pc, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    rows = [{"hash": "gone1", "name": "Gone 1990", "size": 10, "private": True, "ratio": 0.1, "download_finished": True,
             "active": False, "files": [{"name": "Gone 1990.mkv", "size": 10}]},
            {"hash": "done1", "name": "Done 1991", "size": 10, "private": True, "ratio": 0.1, "download_finished": True,
             "active": False, "files": [{"name": "Done 1991.mkv", "size": 10}]}]
    monkeypatch.setattr("cinema.acquire.plex.Plex.sections", lambda self: [])
    home._note("gone1", "", "Gone 1990")                                     # was seeding here once
    home._note("done1", "", "Done 1991")
    home._save("home_done", {"done1": {"t": 1, "ratio": 1.1, "seeded_h": 0}})  # did its share, then was tidied away
    home.repay(pc.s, SimpleNamespace(mylist=lambda: rows), pc.c)
    assert home.status()["owed"] == 1                                        # only the one that hadn't done its share


# ------------------------------------------------------------------------------------------------ files
def test_cleanup_never_touches_a_name_in_the_plex_folder(pc):  # noqa: F811
    data = os.urandom(2000)
    blob, d = torrent("film.mkv", {"film.mkv": data})
    pc.c.know(blob, d)
    plex_file = on_disk(pc, "Film (1995)", data)
    h = home.parse_torrent(blob)["hash"]
    pc.c.add(blob, plex_file.parent)                                         # a torrent pointed at the Plex folder
    pc.c.t[h]["files"] = [{"name": plex_file.name, "size": 2000}]
    os.link(plex_file, pc.movies / "other-name.mkv")                         # so the film has two names
    home._tidy(pc.c, h, pc.s)
    assert plex_file.exists() and h in pc.c.t
    home._tidy(pc.c, "f" * 40, pc.s)                                         # a torrent that's gone: nothing happens


def test_a_file_already_there_with_the_same_size_but_other_bytes_is_refused(tmp_path):
    a, b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    a.write_bytes(b"x" * 5000)
    b.write_bytes(b"x" * 4999 + b"y")
    with pytest.raises(RuntimeError, match="isn't the same file"):
        home.link(a, b)
    b.write_bytes(b"x" * 5000)
    home.link(a, b)                                                          # same bytes: fine, nothing changed


def test_no_copy_when_it_would_eat_the_space_kept_free(tmp_path, monkeypatch):
    src = tmp_path / "s" / "film.mkv"
    src.parent.mkdir()
    src.write_bytes(b"x" * 100)
    monkeypatch.setattr(home.os, "link", lambda a, b: (_ for _ in ()).throw(OSError("another drive")))
    monkeypatch.setattr(home.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    s = type("S", (), {"min_free_gb": 50})()
    with pytest.raises(RuntimeError, match="less than 50 GB free"):
        home.link(src, tmp_path / "m" / "film.mkv", s)
    assert not (tmp_path / "m" / "film.mkv").exists()


# ------------------------------------------------------------------------------------------------ health
def test_status_is_only_up_after_a_real_answer_and_says_when_a_worker_stops(monkeypatch):
    monkeypatch.setenv("QBIT_URL", "http://127.0.0.1:1")
    st = home.status()
    assert st["up"] is False and st["checked"] is None and st["workers"] == "stopped"
    home._S["last_ok"] = time.time()
    assert home.status()["up"] is True
    home._S["last_ok"] = time.time() - home.UP_FOR - 1
    assert home.status()["up"] is False                                      # an old answer proves nothing now


def test_a_stopped_worker_is_started_again_and_never_twice(monkeypatch):
    monkeypatch.setenv("QBIT_URL", "")
    gate = threading.Event()
    monkeypatch.setattr(home, "_loop", lambda: gate.wait(5))
    monkeypatch.setattr(home, "_repay_loop", lambda: gate.wait(5))
    ths = [threading.Thread(target=home.start) for _ in range(5)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    first = home._S["thread"]
    assert first.is_alive() and home._S["recoveries"] == 0                   # five calls, one worker
    gate.set()
    first.join(2)
    home._S["repay"].join(2)
    gate.clear()
    home.start()
    assert home._S["thread"] is not first and home._S["thread"].is_alive() and home._S["recoveries"] == 2
    gate.set()


def test_a_checked_film_left_stopped_by_a_failed_takeover_is_started(pc):  # noqa: F811
    """Live, 2026-12-22: the takeover hash-checked four films, then failed on qBittorrent 5.3's share-limit call before
    starting them. With no record of them they stayed stopped, so their TorBox slots could never be freed."""
    data = os.urandom(2000)
    blob, d = torrent("Orphan 1990.mkv", {"Orphan 1990.mkv": data})
    pc.c.know(blob, d)
    film = on_disk(pc, "Orphan (1990)", data)
    h = home.parse_torrent(blob)["hash"]
    pc.c.add(blob, pc.seeds)
    home.link(film, pc.seeds / "Orphan 1990.mkv")
    pc.c.recheck(h)
    assert pc.c.one(h)["state"] == "pausedUP" and h not in home._notes()       # complete, stopped, no record
    home.tend(pc.c, pc.s)
    assert ("start", h) in pc.c.log and home.status()["torrents"][0]["state"] == "resuming"
    home.tend(pc.c, pc.s)
    assert home.status()["seeding"] == 1
