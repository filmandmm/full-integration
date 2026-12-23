"""Command line: python -m cinema <command>

  import <export.zip>   unpack a new Letterboxd export into data/raw/export
  enrich [--no-expand]  RSS sync + TMDB matching/metadata (+ candidate expansion)
  train [--no-validate] fit models, analyses, recommendations; write the app bundle
  sync                  check the Letterboxd RSS feed; retrain only if something new arrived (cheap; run often)
  nightly               sync + enrich new titles + retrain (no candidate re-expansion)
  full                  enrich with expansion + train with validation
  serve [--host --port] run the local web app + API
  stop [--host --port]  gracefully stop a running local server (localhost only, no taskkill /F)
  report                print the validation summary
  doctor                check .env, TMDB key, Letterboxd feed and data, with fixes
  feedback <file.json>  import feedback copied from the phone app
  standalone <out.html> build a single self-contained HTML file (app + data)
  app [--port --host]   desktop app: the app in its own window, server + Add to Plex running inside it
  plex-check            test the Add to Plex settings: TorBox, Plex, folder, and every release source
  seed-plan             read-only: films a private tracker is still owed seeding for, and whether they're on this PC
  plex-add <tmdb id|title> [--dry-run] [--seen-ok]  find the best release and add it to Plex (dry run: only show the ranking)
  plex-subs [title] [--dry-run]  fetch English subtitles for foreign-language films in Plex that have none
  plex-audit [--json]   read-only report: duplicate copies, leftover partial files, missing English subtitles,
                        and the biggest files per hour of film
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .config import PATHS


def _validation_old(days: float = 30) -> bool:
    try:
        return time.time() - (PATHS.out / "validation.json").stat().st_mtime > days * 86400
    except OSError:
        return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cinema")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import"); p.add_argument("zip", type=Path)
    p = sub.add_parser("enrich"); p.add_argument("--no-expand", action="store_true")
    p = sub.add_parser("train"); p.add_argument("--no-validate", action="store_true")
    sub.add_parser("nightly"); sub.add_parser("full"); sub.add_parser("report"); sub.add_parser("sync")
    sub.add_parser("doctor"); sub.add_parser("backup")
    p = sub.add_parser("feedback"); p.add_argument("file", type=Path)
    p = sub.add_parser("standalone"); p.add_argument("out", type=Path); p.add_argument("--fragment", action="store_true")
    p = sub.add_parser("serve"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("stop"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8765)
    p.add_argument("--timeout", type=float, default=10.0)
    p = sub.add_parser("app"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8765)
    sub.add_parser("plex-check"); sub.add_parser("seed-plan")
    p = sub.add_parser("plex-add"); p.add_argument("film", nargs="+"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--seen-ok", action="store_true")
    p = sub.add_parser("plex-subs"); p.add_argument("title", nargs="*"); p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("plex-audit"); p.add_argument("--json", action="store_true"); p.add_argument("--top", type=int, default=20)
    a = ap.parse_args(argv)

    if a.cmd == "import":
        from .ingest import unpack
        print("unpacked to", unpack(a.zip))
    elif a.cmd == "enrich":
        from . import enrich
        print(json.dumps(enrich.run(expand=not a.no_expand), indent=1, default=str))
    elif a.cmd == "train":
        from . import pipeline
        from .lock import pipeline_lock
        with pipeline_lock() as got:
            if not got:
                print("Another run is in progress; skipping.")
                return 0
            pipeline.run(validate_model=not a.no_validate)
    elif a.cmd in ("nightly", "full", "sync"):
        from . import enrich, pipeline, rss
        from .lock import pipeline_lock
        with pipeline_lock() as got:
            if not got:
                print("Another run is in progress; skipping.")
                return 0
            if a.cmd == "sync":
                from datetime import datetime
                try:
                    n_new, _ = rss.sync()
                except Exception as e:
                    print(f"{datetime.now():%Y-%m-%d %H:%M} RSS check failed: {e}")
                    return 1
                if not n_new:
                    print(f"{datetime.now():%Y-%m-%d %H:%M} no new Letterboxd entries")
                    return 0
                print(f"{datetime.now():%Y-%m-%d %H:%M} {n_new} new Letterboxd entries; retraining")
            enrich.run(expand=(a.cmd == "full"))
            # the nightly run repeats the full accuracy test (and the choices made from it) once a month
            pipeline.run(validate_model=(a.cmd == "full" or (a.cmd == "nightly" and _validation_old())))
    elif a.cmd == "serve":
        from .server import serve
        serve(a.host, a.port)
    elif a.cmd == "stop":
        return _stop_server(a.host, a.port, a.timeout)
    elif a.cmd == "feedback":
        from .dataset import append_feedback
        evs = json.loads(a.file.read_text(encoding="utf-8")).get("events", [])
        print(f"imported {append_feedback(evs)} of {len(evs)} events")
    elif a.cmd == "standalone":
        from .standalone import build
        print("wrote", build(a.out, fragment=a.fragment))
    elif a.cmd == "app":
        from .desktop import run
        return run(a.port, a.host)
    elif a.cmd == "plex-check":
        from .acquire.check import run
        return run()
    elif a.cmd == "seed-plan":
        from .acquire import home
        rows = home.plan()
        for r in rows:
            print(f"{r['gb']:6.1f} GB  {'on this PC' if r['film'] else 'not here  '}  {r['tracker'] or '?':14} {r['name']}")
        print(f"{len(rows)} films owe seeding; {sum(bool(r['film']) for r in rows)} of them are on this PC")
    elif a.cmd == "plex-add":
        from .acquire.check import add
        return add(" ".join(a.film), dry_run=a.dry_run, seen_ok=a.seen_ok)
    elif a.cmd == "plex-subs":
        from .acquire.settings import load
        from .acquire.subtitles import sweep
        r = sweep(load(), " ".join(a.title), dry_run=a.dry_run)
        print(f"checked {r['checked']}, needed English subtitles {r['needed']}, added {r['added']}"
              + (f"; none found for: {', '.join(r['missing'])}" if r["missing"] else ""))
        return 0
    elif a.cmd == "plex-audit":
        from .acquire import audit
        r = audit.run(top=a.top)
        print(json.dumps(r, indent=1, default=str) if a.json else audit.format_report(r))
        return 0
    elif a.cmd == "backup":
        from .backup import run
        print("backup written:", run())
    elif a.cmd == "doctor":
        from .doctor import run
        return run()
    elif a.cmd == "report":
        vf = PATHS.out / "validation.json"
        if not vf.exists():
            print("No validation results yet: the training run hasn't completed. Fix any error above, then run "
                  "`python -m cinema full` again.")
            return 1
        v = json.loads(vf.read_text(encoding="utf-8"))
        t = v["temporal"]
        print(f"Temporal holdout: train {t['n_train']} ({t['train_period'][0]}…{t['train_period'][1]}), "
              f"test {t['n_test']} ({t['test_period'][0]}…{t['test_period'][1]})")
        f = lambda x, d=3: "  –  " if x is None else f"{x:.{d}f}"
        for m, s in t["metrics"].items():
            print(f"  {m:42s} MAE {f(s['mae'])}  RMSE {f(s['rmse'])}  rank-r {f(s['spearman'])}  P@{s['k']} {f(s['precision_at_k'], 2)}")
        print("  80% interval coverage:", round(t["intervals"]["coverage80"], 3))
        if "rolling" in v:
            R = v["rolling"]
            print(f"Rolling origin ({len(R['windows'])} forward windows):")
            for m, x in R["mean_mae"].items():
                print(f"  {m:42s} MAE {x:.3f}")
            print(f"  top-20 picks rated 4★+: {R['mean_top20_hit']:.0%} (base rate {R['base_rate_4plus']:.0%}); "
                  f"80% coverage {R['mean_coverage80']:.0%}")
    return 0


def _stop_server(host: str = "127.0.0.1", port: int = 8765, timeout: float = 10.0) -> int:
    """Gracefully stop a running local server via POST /api/shutdown (localhost only)."""
    import os
    import urllib.error
    import urllib.request

    if host not in ("127.0.0.1", "localhost", "::1"):
        print("stop refuses non-localhost addresses")
        return 1
    base = f"http://{host}:{port}"
    headers = {"Content-Type": "application/json", "Origin": base}
    tok = os.environ.get("CINEMA_TOKEN")
    if tok:
        headers["X-Cinema-Token"] = tok
    req = urllib.request.Request(f"{base}/api/shutdown", data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except urllib.error.URLError:
        print(f"No server answering on {base}")
        return 0
    except Exception as e:
        print(f"Shutdown request failed: {e}")
        return 1
    end = time.time() + max(0.5, float(timeout))
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"{base}/api/status", timeout=1):
                pass
        except Exception:
            print(f"Server on {base} stopped cleanly.")
            return 0
        time.sleep(0.15)
    print(f"Server on {base} did not exit within {timeout:g}s")
    return 1


if __name__ == "__main__":
    sys.exit(main())
