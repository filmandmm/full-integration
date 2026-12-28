"""A page left open notices that the app was updated (watchVersion in web/app.js)."""
import dataclasses
import os
import threading
import urllib.request
from http.server import ThreadingHTTPServer


def test_open_pages_can_see_that_the_app_files_changed(monkeypatch, tmp_path):
    from cinema import server
    for n in ("app.js", "styles.css"):
        (tmp_path / n).write_text("old")
        os.utime(tmp_path / n, (1_700_000_000, 1_700_000_000))
    monkeypatch.setattr(server, "PATHS", dataclasses.replace(server.PATHS, web=tmp_path))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def seen(name):
        r = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/{name}", method="HEAD")
        with urllib.request.urlopen(r, timeout=10) as a:
            return a.headers["Last-Modified"]
    try:
        for n in ("app.js", "styles.css"):
            before = seen(n)
            assert before and seen(n) == before          # nothing changed: the page stays as it is
            os.utime(tmp_path / n, (1_700_000_100, 1_700_000_100))
            assert seen(n) != before
    finally:
        srv.shutdown()
        srv.server_close()
