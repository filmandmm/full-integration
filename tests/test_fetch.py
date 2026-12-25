import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cinema.acquire import http

DATA = os.urandom(1_000_003)
P = 64 << 10


@pytest.fixture
def srv(monkeypatch):
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    st = {"asked": [], "expired": set(), "cut": set()}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path in st["expired"]:
                self.send_response(403); self.end_headers(); return
            a, b = map(int, re.match(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
            b = min(b, len(DATA) - 1)
            st["asked"].append(a)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
            self.send_header("Content-Length", str(b - a + 1)); self.end_headers()
            body = DATA[a:b + 1]
            if a in st["cut"]:
                st["cut"].discard(a); body = body[:1000]      # the connection drops part-way, once
            self.wfile.write(body)
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    st["url"] = f"http://127.0.0.1:{s.server_port}"
    yield st
    s.shutdown()


def test_pieces_join_up_even_when_connections_drop_and_links_expire(srv, tmp_path):
    srv["cut"] = {P, 5 * P}
    srv["expired"] = set()
    links = iter(["/old", "/new", "/new", "/new"])

    def link():
        return srv["url"] + next(links)
    seen = []

    def prog(done, total):
        seen.append((done, total))
        srv["expired"].add("/old")               # the first address stops working once it has started
    out = http.fetch(link, tmp_path / "f.mkv", progress=prog, connections=6, piece=P)
    assert out.read_bytes() == DATA
    assert max(seen)[0] == len(DATA) and seen[-1][1] == len(DATA)
    assert os.listdir(tmp_path) == ["f.mkv"]


def test_resumes_old_partial_files_and_its_own(srv, tmp_path):
    part = tmp_path / "f.mkv.part"
    part.write_bytes(DATA[:4 * P + 10])          # left by the one-connection downloader
    http.fetch(lambda: srv["url"] + "/x", tmp_path / "f.mkv", connections=4, piece=P)
    assert (tmp_path / "f.mkv").read_bytes() == DATA
    assert min(a for a in srv["asked"] if a) == 4 * P

    srv["asked"].clear()
    hole = bytearray(DATA); hole[3 * P:4 * P] = bytes(P)
    n = -(-len(DATA) // P)
    (tmp_path / "g.mkv.part").write_bytes(hole)
    (tmp_path / "g.mkv.part.json").write_text(json.dumps({"total": len(DATA), "piece": P, "have": [i for i in range(n) if i != 3]}))
    http.fetch(lambda: srv["url"] + "/x", tmp_path / "g.mkv", connections=4, piece=P)
    assert (tmp_path / "g.mkv").read_bytes() == DATA
    assert [a for a in srv["asked"] if a] == [3 * P]


def test_stop_keeps_the_partial_file(srv, tmp_path):
    n = [0]

    def stop():
        n[0] += 1
        return n[0] > 5
    with pytest.raises(InterruptedError):
        http.fetch(lambda: srv["url"] + "/x", tmp_path / "f.mkv", should_stop=stop, connections=2, piece=P)
    assert (tmp_path / "f.mkv.part").exists() and not (tmp_path / "f.mkv").exists()


def test_damaged_list_keeps_the_written_pieces(srv, tmp_path):
    dest = tmp_path / "f.mkv"
    part = bytearray(DATA); part[2 * P:3 * P] = bytes(P)          # piece 2 never reached the disk
    (tmp_path / "f.mkv.part").write_bytes(part)
    (tmp_path / "f.mkv.part.json").write_bytes(bytes(300))
    http.fetch(lambda: srv["url"] + "/f", dest, piece=P)
    assert dest.read_bytes() == DATA
    assert sorted(x for x in srv["asked"] if x) == [2 * P]
