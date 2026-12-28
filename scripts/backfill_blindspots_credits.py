"""Incremental / initial backfill of TMDB credits for watched films into blindspots_credits.sqlite.

Usage:
    python scripts/backfill_blindspots_credits.py              # local tmdb.sqlite first, then TMDB API for missing
    python scripts/backfill_blindspots_credits.py --local-only # read only from existing data/cache/tmdb.sqlite
    python scripts/backfill_blindspots_credits.py --retry-failed
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cinema import nextup
from cinema.blindspots.credits_cache import CreditsCache
from cinema.tmdb import TMDB


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--local-only", action="store_true", help="only ingest from data/cache/tmdb.sqlite (no network)")
    ap.add_argument("--retry-failed", action="store_true", help="re-fetch previously failed movie IDs")
    ap.add_argument("--workers", type=int, default=8, help="concurrent TMDB worker threads")
    args = ap.parse_args(argv)

    watched = nextup._seen()
    cache = CreditsCache()
    try:
        api = None if args.local_only else TMDB()
        res = cache.backfill(watched, api=api, workers=args.workers, retry_failed=args.retry_failed, log=print)
        health = cache.health_summary(watched)
        print("Backfill result:", res)
        print("Cache health:", health)
        return 0
    finally:
        cache.close()


if __name__ == "__main__":
    sys.exit(main())
