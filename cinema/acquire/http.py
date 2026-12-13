"""Small stdlib HTTP helpers (JSON, multipart upload, streamed download with resume)."""
from __future__ import annotations

import json
import os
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


def download(url: str, dest: Path, progress=None, chunk: int = 4 << 20, should_stop=None) -> Path:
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
                if have and r.status != 206:      # server ignored the range: start again
                    have = 0
                    part.unlink(missing_ok=True)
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
                        if progress:
                            progress(done, total)
            if total and part.stat().st_size < total:
                raise ConnectionError("download ended early")
            os.replace(part, dest)
            return dest
        except urllib.error.HTTPError as e:
            if e.code == 416 and part.exists():   # already complete
                os.replace(part, dest)
                return dest
            if attempt == 5 or e.code in (401, 403, 404):
                raise HTTPError(e.code, "download failed") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == 5:
                raise HTTPError(0, f"download failed: {e}") from None
        time.sleep(5 * (attempt + 1))
    return dest
