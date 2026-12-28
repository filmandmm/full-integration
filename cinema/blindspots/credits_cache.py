"""Local SQLite credits cache with explicit three-state schema validation (valid / partial / failed).

Reads raw TMDB /movie/{id}?append_to_response=credits payloads from the existing
``data/cache/tmdb.sqlite`` first (zero network calls) and optionally backfills missing IDs
through ``cinema.tmdb.TMDB`` during offline sync/build scripts. Runtime page loads NEVER
trigger live TMDB API calls.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import ValidationError

from ..config import PATHS
from .schemas import MovieCreditsRecord, PersonRef, RawTMDBMovie

DEFAULT_DB = PATHS.cache / "blindspots_credits.sqlite"
DEFAULT_TMDB_SQLITE = PATHS.cache / "tmdb.sqlite"

_TMDB_MOVIE_SUFFIXES = (
    urllib.parse.urlencode([("append_to_response", "credits,keywords,release_dates")]),
    urllib.parse.urlencode([("append_to_response", "credits,keywords")]),
    urllib.parse.urlencode([("append_to_response", "credits")]),
)

LEAD_BILLING_MAX_ORDER = 3
ORIGINAL_COMPOSER_JOB = "Original Music Composer"


def _year_of(release_date: str | None) -> int | None:
    if not release_date:
        return None
    s = str(release_date)[:4]
    return int(s) if s.isdigit() else None


def extract_movie_credits(tmdb_id: int, raw: dict | None, fetched_at: float | None = None) -> MovieCreditsRecord:
    """Validate a raw TMDB movie+credits payload and classify strictly into valid | partial | failed."""
    now = fetched_at if fetched_at is not None else time.time()
    if not isinstance(raw, dict):
        return MovieCreditsRecord(
            tmdb_id=tmdb_id,
            status="failed",
            anomalies=["empty_or_not_found"],
            fetched_at=now,
            error="missing or non-dict TMDB movie payload",
        )
    try:
        movie = RawTMDBMovie.model_validate(raw)
    except ValidationError as exc:
        return MovieCreditsRecord(
            tmdb_id=tmdb_id,
            status="failed",
            anomalies=["schema_validation_error"],
            fetched_at=now,
            error=str(exc)[:300],
        )
    if movie.id != tmdb_id:
        return MovieCreditsRecord(
            tmdb_id=tmdb_id,
            status="failed",
            anomalies=["id_mismatch"],
            fetched_at=now,
            error=f"expected tmdb_id={tmdb_id}, got {movie.id}",
        )

    anomalies: list[str] = []
    cr = movie.credits
    if cr is None or (not cr.cast and not cr.crew):
        anomalies.append("missing_credits")

    directors: list[PersonRef] = []
    seen_dir: set[int] = set()
    composers: list[PersonRef] = []
    seen_comp: set[int] = set()

    if cr is not None:
        for cm in cr.crew:
            if cm.job == "Director" and cm.id not in seen_dir:
                seen_dir.add(cm.id)
                directors.append(PersonRef(id=cm.id, name=cm.name, gender=cm.gender, profile_path=cm.profile_path))
            elif cm.job == ORIGINAL_COMPOSER_JOB and cm.id not in seen_comp:
                seen_comp.add(cm.id)
                composers.append(PersonRef(id=cm.id, name=cm.name, gender=cm.gender, profile_path=cm.profile_path))

    lead_actors: list[PersonRef] = []
    lead_actresses: list[PersonRef] = []
    unspecified_leads: list[PersonRef] = []
    seen_cast: set[int] = set()
    missing_order = False
    unspecified_gender = False

    if cr is not None:
        if not cr.cast and "missing_credits" not in anomalies:
            anomalies.append("missing_cast")
        for idx, member in enumerate(cr.cast):
            if member.order is None:
                if idx <= LEAD_BILLING_MAX_ORDER:
                    missing_order = True
                continue
            if member.order > LEAD_BILLING_MAX_ORDER:
                continue
            if member.id in seen_cast:
                continue
            seen_cast.add(member.id)
            pref = PersonRef(
                id=member.id,
                name=member.name,
                gender=member.gender,
                order=member.order,
                profile_path=member.profile_path,
            )
            if member.gender == 2:
                lead_actors.append(pref)
            elif member.gender == 1:
                lead_actresses.append(pref)
            else:
                unspecified_gender = True
                unspecified_leads.append(pref)

    if not directors and "missing_credits" not in anomalies:
        anomalies.append("missing_director")
    if missing_order:
        anomalies.append("missing_cast_order")
    if unspecified_gender:
        anomalies.append("unspecified_lead_gender")

    status = "valid" if not anomalies else "partial"
    return MovieCreditsRecord(
        tmdb_id=tmdb_id,
        status=status,
        anomalies=anomalies,
        title=movie.title,
        year=_year_of(movie.release_date),
        genres=[g.name for g in movie.genres if g.name],
        countries=[c.iso_3166_1 for c in movie.production_countries if c.iso_3166_1],
        poster_path=movie.poster_path,
        directors=directors,
        lead_actors=lead_actors,
        lead_actresses=lead_actresses,
        unspecified_leads=unspecified_leads,
        original_composers=composers,
        fetched_at=now,
    )


class CreditsCache:
    """Thread-safe local SQLite store for normalized movie credits."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS movie_credits (
                tmdb_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                record_json TEXT NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def put_many(self, records: list[MovieCreditsRecord]) -> None:
        if not records:
            return
        rows = [(r.tmdb_id, r.status, r.model_dump_json(), float(r.fetched_at)) for r in records]
        with self._lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO movie_credits (tmdb_id, status, record_json, fetched_at) VALUES (?, ?, ?, ?)",
                rows,
            )
            self._conn.commit()

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, value))
            self._conn.commit()

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return row[0] if row else None

    def get_many(self, tmdb_ids: set[int] | list[int]) -> dict[int, MovieCreditsRecord]:
        ids = [int(i) for i in tmdb_ids]
        if not ids:
            return {}
        out: dict[int, MovieCreditsRecord] = {}
        with self._lock:
            for start in range(0, len(ids), 900):
                chunk = ids[start:start + 900]
                placeholders = ",".join("?" * len(chunk))
                rows = self._conn.execute(
                    f"SELECT tmdb_id, record_json FROM movie_credits WHERE tmdb_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for tid, blob in rows:
                    try:
                        out[int(tid)] = MovieCreditsRecord.model_validate_json(blob)
                    except ValidationError:
                        out[int(tid)] = MovieCreditsRecord(
                            tmdb_id=int(tid),
                            status="failed",
                            anomalies=["corrupt_cache_row"],
                            error="cached row failed Pydantic validation",
                        )
        return out

    def existing_statuses(self) -> dict[int, str]:
        with self._lock:
            rows = self._conn.execute("SELECT tmdb_id, status FROM movie_credits").fetchall()
        return {int(tid): str(st) for tid, st in rows}

    def ingest_from_tmdb_sqlite(
        self,
        tmdb_ids: set[int] | list[int],
        tmdb_sqlite_path: Path | None = None,
        overwrite: bool = False,
    ) -> dict[str, int]:
        """Pull already-cached raw TMDB movie+credits JSON blobs from tmdb.sqlite with zero network calls."""
        src = Path(tmdb_sqlite_path) if tmdb_sqlite_path is not None else DEFAULT_TMDB_SQLITE
        counts = {"checked": 0, "ingested": 0, "valid": 0, "partial": 0, "failed": 0, "missing_in_src": 0}
        if not src.exists():
            counts["missing_in_src"] = len(tmdb_ids)
            return counts

        existing = {} if overwrite else self.existing_statuses()
        todo = [int(i) for i in tmdb_ids if overwrite or int(i) not in existing or existing[int(i)] == "failed"]
        counts["checked"] = len(todo)
        if not todo:
            return counts

        sdb = sqlite3.connect(src, timeout=30)
        batch: list[MovieCreditsRecord] = []
        try:
            for tid in todo:
                row = None
                for suffix in _TMDB_MOVIE_SUFFIXES:
                    row = sdb.execute("SELECT v, t FROM cache WHERE k=?", (f"/movie/{tid}?{suffix}",)).fetchone()
                    if row:
                        break
                if not row:
                    counts["missing_in_src"] += 1
                    continue
                try:
                    raw = json.loads(row[0])
                except (TypeError, ValueError):
                    raw = None
                rec = extract_movie_credits(tid, raw, fetched_at=float(row[1] or time.time()))
                batch.append(rec)
                counts["ingested"] += 1
                counts[rec.status] += 1
        finally:
            sdb.close()

        self.put_many(batch)
        if batch:
            self.set_meta("last_sync_at", str(time.time()))
        return counts

    def backfill(
        self,
        tmdb_ids: set[int] | list[int],
        api=None,
        tmdb_sqlite_path: Path | None = None,
        workers: int = 8,
        retry_failed: bool = False,
        log=None,
    ) -> dict[str, int]:
        """Populate cache from tmdb.sqlite first, then fetch remaining IDs via TMDB API (rate-limited)."""
        ids = sorted({int(i) for i in tmdb_ids})
        from_local = self.ingest_from_tmdb_sqlite(ids, tmdb_sqlite_path=tmdb_sqlite_path, overwrite=False)
        existing = self.existing_statuses()
        todo = [
            tid for tid in ids
            if tid not in existing or (retry_failed and existing[tid] == "failed")
        ]
        fetched = {"fetched": 0, "valid": 0, "partial": 0, "failed": 0}
        if todo and api is not None:
            if log:
                log(f"blindspots credits: {from_local['ingested']} loaded from local tmdb.sqlite, fetching {len(todo)} via TMDB")

            def _fetch_one(tid: int) -> MovieCreditsRecord:
                try:
                    raw = api.movie(tid)
                except Exception as exc:
                    return MovieCreditsRecord(
                        tmdb_id=tid,
                        status="failed",
                        anomalies=["network_or_api_error"],
                        fetched_at=time.time(),
                        error=str(exc)[:300],
                    )
                return extract_movie_credits(tid, raw, fetched_at=time.time())

            batch: list[MovieCreditsRecord] = []
            with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                for idx, rec in enumerate(ex.map(_fetch_one, todo), 1):
                    batch.append(rec)
                    fetched["fetched"] += 1
                    fetched[rec.status] += 1
                    if len(batch) >= 100:
                        self.put_many(batch)
                        batch.clear()
                        if log and idx % 200 == 0:
                            log(f"  enriched {idx}/{len(todo)} movies...")
            if batch:
                self.put_many(batch)
            self.set_meta("last_sync_at", str(time.time()))

        return {
            "total_requested": len(ids),
            "from_tmdb_sqlite": from_local["ingested"],
            "fetched_live": fetched["fetched"],
            "valid": from_local["valid"] + fetched["valid"],
            "partial": from_local["partial"] + fetched["partial"],
            "failed": from_local["failed"] + fetched["failed"],
        }

    def health_summary(self, watched_ids: set[int]) -> dict[str, int | float | None]:
        records = self.get_many(watched_ids)
        valid = sum(1 for r in records.values() if r.status == "valid")
        partial = sum(1 for r in records.values() if r.status == "partial")
        failed = sum(1 for r in records.values() if r.status == "failed")
        last_raw = self.get_meta("last_sync_at")
        try:
            last_sync_at = float(last_raw) if last_raw else None
        except ValueError:
            last_sync_at = None
        return {
            "watched_count": len(watched_ids),
            "cached_credits_count": len(records),
            "missing_credits_count": max(0, len(watched_ids) - len(records)),
            "valid_count": valid,
            "partial_count": partial,
            "failed_count": failed,
            "last_sync_at": last_sync_at,
        }
