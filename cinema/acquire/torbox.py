"""TorBox API v1 client (https://api.torbox.app, spec: https://api.torbox.app/openapi.json, checked 2026-12-13)."""
from __future__ import annotations

from .http import multipart, request

BASE = "https://api.torbox.app/v1/api"


class TorBox:
    def __init__(self, key: str):
        if not key:
            raise ValueError("TORBOX_API_KEY is not set")
        self.key = key
        self.h = {"Authorization": f"Bearer {key}"}

    def _ok(self, r):
        if isinstance(r, dict) and r.get("success") is False:
            raise RuntimeError(f"TorBox: {r.get('error') or ''} {r.get('detail') or ''}".strip())
        return r.get("data") if isinstance(r, dict) else r

    def me(self) -> dict:
        return self._ok(request("GET", f"{BASE}/user/me", headers=self.h))

    def cached(self, hashes: list[str]) -> set[str]:
        """Hashes TorBox can serve instantly. Uncached hashes are simply absent from the answer."""
        out: set[str] = set()
        hs = [h.lower() for h in hashes if h]
        for i in range(0, len(hs), 100):
            d = self._ok(request("POST", f"{BASE}/torrents/checkcached", params={"format": "list", "list_files": "false"},
                                 headers=self.h, json_body={"hashes": hs[i:i + 100]}))
            for x in d or []:
                if isinstance(x, dict) and x.get("hash"):
                    out.add(x["hash"].lower())
        return out

    def add(self, *, magnet: str | None = None, torrent: bytes | None = None, name: str | None = None,
            seed: int = 1) -> dict:
        """seed: 1 auto, 2 always seed (use for private trackers), 3 never. Returns {hash, torrent_id, ...}."""
        fields = {"seed": str(seed), "allow_zip": "false", "name": name}
        if magnet:
            fields["magnet"] = magnet
        body, ct = multipart(fields, {"file": ("release.torrent", torrent)} if torrent else None)
        # never sent twice by itself: a lost answer may hide an accepted torrent (jobs._add_to_torbox looks it up)
        return self._ok(request("POST", f"{BASE}/torrents/createtorrent", headers={**self.h, "Content-Type": ct},
                                data=body, timeout=120, retries=0))

    def info(self, torrent_id: int) -> dict:
        d = self._ok(request("GET", f"{BASE}/torrents/mylist", params={"id": torrent_id, "bypass_cache": "true"},
                             headers=self.h))
        if isinstance(d, list):          # right after adding, TorBox sometimes answers with a (possibly empty) list
            d = next((t for t in d if isinstance(t, dict) and str(t.get("id")) == str(torrent_id)), {})
        return d or {}

    def mylist(self) -> list[dict]:
        return self._ok(request("GET", f"{BASE}/torrents/mylist", params={"bypass_cache": "true"}, headers=self.h)) or []

    def queued(self) -> list[dict]:
        """Torrents TorBox is holding until one of the plan's download slots frees up."""
        return self._ok(request("GET", f"{BASE}/queued/getqueued", params={"type": "torrent", "bypass_cache": "true"},
                                headers=self.h)) or []

    def find(self, hash_: str | None = None, name: str | None = None) -> tuple[dict | None, bool]:
        """(torrent, still_queued): look a torrent up by hash or name in the active list, then in TorBox's queue."""
        import re as _re
        norm = lambda x: _re.sub(r"[^a-z0-9]+", " ", str(x or "").lower()).strip()

        def hit(t):
            if hash_ and (t.get("hash") or "").lower() == hash_.lower():
                return True
            # TorBox renames torrents (dots, years, groups), so without a hash match on the film's title at the start
            return bool(name) and (t.get("name") == name or (len(norm(name)) >= 4 and norm(t.get("name")).startswith(norm(name) + " ")))
        t = next((t for t in self.mylist() if hit(t)), None)
        if t:
            return t, False
        q = next((t for t in self.queued() if hit(t)), None)
        return q, bool(q)

    def start_queued(self, queued_id: int) -> None:
        """Ask TorBox to start a queued torrent now (it doesn't always pull from its queue when a slot frees up)."""
        self._ok(request("POST", f"{BASE}/queued/controlqueued", headers=self.h,
                         json_body={"queued_id": queued_id, "operation": "start", "type": "torrent"}))

    def link(self, torrent_id: int, file_id: int) -> str:
        return self._ok(request("GET", f"{BASE}/torrents/requestdl",
                                params={"token": self.key, "torrent_id": torrent_id, "file_id": file_id, "redirect": "false"}))

    def control(self, torrent_id: int, operation: str) -> None:
        """operation: stop_seeding | resume | reannounce | delete. There is no "pause": stop_seeding also stops an
        unfinished download and frees its slot, and resume picks it up again."""
        self._ok(request("POST", f"{BASE}/torrents/controltorrent", headers=self.h,
                         json_body={"operation": operation, "torrent_id": torrent_id}))

    def delete(self, torrent_id: int) -> None:
        self._ok(request("POST", f"{BASE}/torrents/controltorrent", headers=self.h,
                         json_body={"operation": "delete", "torrent_id": torrent_id}))

    def delete_queued(self, queued_id: int) -> None:
        self._ok(request("POST", f"{BASE}/queued/controlqueued", headers=self.h,
                         json_body={"queued_id": queued_id, "operation": "delete", "type": "torrent"}))

    @staticmethod
    def ready(t: dict) -> bool:
        return bool(t) and bool(t.get("download_finished") or t.get("download_present")) and bool(t.get("files"))
