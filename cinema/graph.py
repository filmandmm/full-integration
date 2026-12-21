"""Item-item graph from TMDB 'recommendations' and 'similar' lists (free API).

TMDB recommendations partly reflect what users watch/list together, so they carry a collaborative
signal that crowd keywords lack. Edges are directed: source film -> listed film (rank-weighted).
Stored (non-personal) in catalog/graph.json.gz: {tmdb_id: [[target_id, weight], ...]}.
"""
from __future__ import annotations

import gzip
import json
from concurrent.futures import ThreadPoolExecutor

from .config import PATHS
from .io_utils import write_gzip_atomic
from .tmdb import TMDB

GRAPH_FILE = PATHS.catalog / "graph.json.gz"


def load_graph() -> dict[int, list[tuple[int, float]]]:
    if not GRAPH_FILE.exists():
        return {}
    with gzip.open(GRAPH_FILE, "rt") as f:
        return {int(k): [(int(t), float(w)) for t, w in v] for k, v in json.load(f).items()}


def save_graph(g: dict) -> None:
    """Written whole beside the old file, then swapped in, so a crash never leaves half a graph."""
    blob = json.dumps({str(k): [[t, round(w, 3)] for t, w in v] for k, v in g.items()}, separators=(",", ":"))
    write_gzip_atomic(GRAPH_FILE, blob.encode("utf-8"))


def edges_for(api: TMDB, mid: int) -> list[tuple[int, float]]:
    out: dict[int, float] = {}
    for kind, lst in (("rec", api.recommendations(mid)), ("sim", api.similar(mid))):
        for rank, c in enumerate(lst[:20]):
            w = (1.0 if kind == "rec" else 0.6) * (1 - rank / 25)
            out[c["id"]] = max(out.get(c["id"], 0), w)
    return sorted(out.items(), key=lambda kv: -kv[1])


def build(ids: list[int], workers: int = 8, log=print) -> dict:
    g = load_graph()
    todo = [i for i in ids if i not in g]
    log(f"graph: {len(g)} cached, fetching {len(todo)}")
    api = TMDB()
    with ThreadPoolExecutor(workers) as ex:
        for n, (i, e) in enumerate(zip(todo, ex.map(lambda m: edges_for(api, m), todo))):
            g[i] = e
            if n % 500 == 499:
                save_graph(g)
                log(f"  {n + 1}/{len(todo)}")
    save_graph(g)
    return g
