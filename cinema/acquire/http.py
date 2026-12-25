"""Small stdlib HTTP helpers (JSON, multipart upload, streamed download with resume)."""
from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UA = "cinema-intelligence/0.2 (+personal Add to Plex)"


class HTTPError(RuntimeError):
    def __init__(self, code: int, msg: str, retry_after: float | None = None):
        super().__init__(f"HTTP {code}: {msg}")
        self.code, self.retry_after = code, retry_after


def request(method: str, url: str, *, params: dict | None = None, headers: dict | None = None,
            data: bytes | None = None, json_body=None, timeout: float = 30, raw: bool = False, retries: int = 2):
    if params:
        q = urllib.parse.urlencode([(k, v) for k, vs in params.items() if vs is not None
                                    for v in (vs if isinstance(vs, (list, tuple)) else [vs])])
        url += ("&" if "?" in url else "?") + q
    h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    if json_body is not None:
        data = json.dumps(json_body).encode()
        h["Content-Type"] = "application/json"
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if raw:
                    return body
                if not body:
                    return None
                try:
                    return json.loads(body)
                except json.JSONDecodeError:
                    return body.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            ra = e.headers.get("Retry-After") if e.headers else None
            msg = e.read()[:400].decode("utf-8", "replace")
            if e.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(min(60, float(ra) if ra and ra.isdigit() else 3 * (attempt + 1)))
                continue
            raise HTTPError(e.code, msg, float(ra) if ra and ra.isdigit() else None) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise HTTPError(0, f"cannot reach {urllib.parse.urlsplit(url).netloc}: {e}") from None


def multipart(fields: dict, files: dict | None = None) -> tuple[bytes, str]:
    """fields: name -> str; files: name -> (filename, bytes)."""
    b = uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        if v is None:
            continue
        out += f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for k, (fn, content) in (files or {}).items():
        out += (f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fn}\"\r\n"
                f"Content-Type: application/x-bittorrent\r\n\r\n").encode() + content + b"\r\n"
    out += f"--{b}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={b}"


def download(url: str, dest: Path, progress=None, chunk: int = 4 << 20, should_stop=None, on_bytes=None) -> Path:
    """Stream ``url`` to ``dest`` via ``dest.part``; resumes a partial file with a Range request."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    for attempt in range(6):
        have = part.stat().st_size if part.exists() else 0
        h = {"User-Agent": UA}
        if have:
            h["Range"] = f"bytes={have}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                total = int(r.headers.get("Content-Length") or 0)
                if have and (r.status != 206 or _range_start(r.headers.get("Content-Range")) != have):
                    have = 0                      # server ignored the range, or sent another part: start again
                    part.unlink(missing_ok=True)
                    if r.status == 206:           # those bytes don't start at 0 either: ask again from the start
                        raise ConnectionError("the server answered with the wrong part of the file")
                total += have
                with open(part, "ab" if have else "wb") as f:
                    done = have
                    while True:
                        if should_stop and should_stop():
                            raise InterruptedError("cancelled")
                        buf = r.read(chunk)
                        if not buf:
                            break
                        f.write(buf)
                        done += len(buf)
                        if on_bytes:
                            on_bytes(len(buf))
                        if progress:
                            progress(done, total)
            if total and part.stat().st_size < total:
                raise ConnectionError("download ended early")
            os.replace(part, dest)
            return dest
        except urllib.error.HTTPError as e:
            if e.code == 416 and part.exists():
                # "nothing left to send" only means complete when the server's size is exactly what we hold
                m = re.match(r"bytes \*/(\d+)", (e.headers.get("Content-Range") if e.headers else "") or "")
                if m and int(m.group(1)) == part.stat().st_size:
                    os.replace(part, dest)
                    return dest
                part.unlink(missing_ok=True)      # bigger than the file, or of unknown size: start again
                if attempt == 5:
                    raise HTTPError(e.code, "download failed") from None
                continue
            if attempt == 5 or e.code in (401, 403, 404):
                raise HTTPError(e.code, "download failed") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == 5:
                raise HTTPError(0, f"download failed: {e}") from None
        time.sleep(5 * (attempt + 1))
    return dest


def _range_start(content_range: str | None) -> int | None:
    """Where a 206 answer's bytes start ('bytes 100-199/1000' -> 100); None when the header is missing or odd."""
    m = re.match(r"bytes (\d+)-(\d+)/(\d+|\*)", (content_range or "").strip())
    return int(m.group(1)) if m else None


# ------------------------------------------------------------------ fast downloads
CONNECTIONS = 16          # one connection to TorBox swings between 2 and 16 MB/s; many together fill the line
PIECE = 32 << 20          # each connection fetches the film in pieces of this size
PROBE_TRIES, PROBE_WAIT = 3, 2.0        # the first "how big is it?" request
REFRESH_TRIES, REFRESH_WAIT = 3, 2.0    # asking TorBox for a fresh link when one expires


def _written(part: Path, piece: int) -> list[int]:
    """Pieces with no blank 4 KB page. Compressed video never has one, so a blank means it wasn't written."""
    out, blank, i = [], bytes(4096), 0
    with open(part, "rb") as f:
        while b := f.read(piece):
            if not (b.count(blank) and any(b[k:k + 4096] == blank[:len(b) - k] for k in range(0, len(b), 4096))):
                out.append(i)
            i += 1
    return out


def fetch(link, dest: Path, progress=None, should_stop=None, connections: int = CONNECTIONS, piece: int = PIECE,
          on_bytes=None) -> Path:
    """Download over many connections at once into ``dest.part``, then rename. ``link()`` returns the address and is
    asked again if it expires. Finished pieces are listed in ``dest.part.json``, so a restart only repeats the pieces
    that were in flight. A ``.part`` without that list (from ``download``, or a crash) is checked piece by piece:
    only pieces with no zero-filled hole count as done, so a sparse file never passes for a finished one."""
    url = [link()]
    total = 0
    for attempt in range(PROBE_TRIES):         # one dropped probe used to send a multi-GB film down the slow path
        try:
            with urllib.request.urlopen(urllib.request.Request(url[0], headers={"User-Agent": UA, "Range": "bytes=0-0"}), timeout=60) as r:
                m = re.match(r"bytes 0-0/(\d+)", r.headers.get("Content-Range") or "") if r.status == 206 else None
                total = int(m.group(1)) if m else 0
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            if attempt == PROBE_TRIES - 1:
                break
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 404, 410):
                try:
                    url[0] = link()
                except Exception:
                    pass
            time.sleep(PROBE_WAIT * (attempt + 1))
    part = dest.with_name(dest.name + ".part")
    book = dest.with_name(dest.name + ".part.json")
    if total < 2 * piece and not book.exists():     # subtitles, or a server without ranges
        return download(url[0], dest, progress=progress, should_stop=should_stop, on_bytes=on_bytes)
    if not total:
        raise HTTPError(0, "download failed: the server didn't answer")
    dest.parent.mkdir(parents=True, exist_ok=True)
    n = (total + piece - 1) // piece
    size = lambda i: min(piece, total - i * piece)
    have: set[int] = set()
    if part.exists():
        try:
            try:
                b = json.loads(book.read_text()) if book.exists() else None
            except ValueError:                   # the list was damaged by a crash: look at the film itself
                b = {"total": total, "piece": piece, "have": _written(part, piece)}
            if b is None:
                # no list of finished pieces: an old sequential .part is solid up to its length, but a sparse
                # multi-connection file of that length can hold zero-filled holes, so look at the data itself
                have = {i for i in _written(part, piece) if i * piece + size(i) <= part.stat().st_size}
            elif b["total"] == total and b["piece"] == piece:
                have = {i for i in b["have"] if i * piece + size(i) <= part.stat().st_size}
        except (ValueError, KeyError, OSError):
            pass
    else:
        part.touch()
    todo = [i for i in range(n) if i not in have][::-1]
    lock, done, bad = threading.Lock(), [sum(map(size, have))], []
    _refresh_lock = threading.Lock()         # one worker refreshes an expired link; the others keep copying

    def keep() -> None:                      # caller holds the lock
        tmp = book.with_name(book.name + ".tmp")
        try:                                 # atomic: a crash mid-write must not leave a damaged list
            tmp.write_text(json.dumps({"total": total, "piece": piece, "have": sorted(have)}))
            os.replace(tmp, book)
        except OSError:
            pass                             # briefly locked by another program: the next piece saves it

    def refresh(old: str) -> None:
        """Ask for a fresh address, outside the progress lock, a few times. A failed refresh never ends the copy:
        the piece's own retries carry on with whatever address is current."""
        with _refresh_lock:
            if url[0] != old:                # another worker already got a fresh one
                return
            for k in range(REFRESH_TRIES):
                try:
                    url[0] = link()
                    return
                except Exception:
                    if k < REFRESH_TRIES - 1:
                        time.sleep(REFRESH_WAIT * (k + 1))

    def one(i: int, f) -> None:
        start, want = i * piece, size(i)
        for attempt in range(8):
            got, u = 0, url[0]
            try:
                req = urllib.request.Request(u, headers={"User-Agent": UA, "Range": f"bytes={start}-{start + want - 1}"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    if r.status != 206:
                        raise ConnectionError("the server ignored the range")
                    m = re.match(r"bytes (\d+)-(\d+)/(\d+|\*)", (r.headers.get("Content-Range") or "").strip())
                    if m and (int(m.group(1)) != start or int(m.group(2)) != start + want - 1
                              or m.group(3) != "*" and int(m.group(3)) != total):
                        # another part, or a file of another size behind a refreshed link: never write it here
                        raise ConnectionError("the server sent a different part of the file")
                    f.seek(start)
                    while got < want:
                        if bad or should_stop and should_stop():
                            raise InterruptedError("cancelled")
                        buf = r.read(min(1 << 20, want - got))
                        if not buf:
                            raise ConnectionError("download ended early")
                        f.write(buf)
                        got += len(buf)
                        if on_bytes:
                            on_bytes(len(buf))
                        with lock:
                            done[0] += len(buf)
                            if progress:
                                progress(done[0], total)
                f.flush()
                with lock:
                    have.add(i)
                    keep()
                return
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
                with lock:
                    done[0] -= got
                if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 404, 410) and url[0] == u:
                    refresh(u)               # the address expired: get a fresh one
                if attempt == 7:
                    raise HTTPError(getattr(e, "code", 0) or 0, f"download failed: {type(e).__name__}") from None
                time.sleep(min(30, 1 + 2 * attempt))

    def worker() -> None:
        try:
            with open(part, "r+b") as f:
                while not bad:
                    with lock:
                        if not todo:
                            return
                        i = todo.pop()
                    one(i, f)
        except BaseException as e:
            bad.append(e)

    with lock:
        keep()
    ts = [threading.Thread(target=worker, daemon=True) for _ in range(connections)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    if bad:
        raise next((e for e in bad if not isinstance(e, InterruptedError)), bad[0])
    if len(have) != n or part.stat().st_size != total:
        raise HTTPError(0, "download failed: the file is incomplete")
    with open(part, "r+b") as f:         # one final fsync before atomic rename (avoids 1,000+ HDD flushes mid-copy)
        os.fsync(f.fileno())
    os.replace(part, dest)
    book.unlink(missing_ok=True)
    return dest
