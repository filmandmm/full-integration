"""Design matrix with provenance.

Each column carries: block (model group), lens (analytical model), tier (T0 personal observation,
T1 catalogue fact, T2 crowd descriptor, T2d crowd-derived concept), and a human label.

Deliberately EXCLUDED as predictors (reverse causation / leakage):
  * rewatch count — you rewatch films *because* you liked them;
  * Letterboxd likes — a deterministic function of the rating (likes == rated >= 4);
  * review presence/length — written after watching and more often for films you rate higher.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import scipy.sparse as sp
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import SplineTransformer

from . import lexicon
from .countries import country, language

USE_IMDB = False  # tested 2026-11-07: no gain over TMDB (MAE 0.6896 -> 0.6913 added, 0.6906 replacing); off

# film id -> titles of *curated lists made by others* that contain it (set by the pipeline).
# Your own lists are never used as features: you add films to them after watching (reverse causation).
LIST_MEMBERS: dict[int, list[str]] = {}

PEOPLE_ROLES = {   # role -> (lens, label prefix, min rated films)
    "director": ("authorship", "Director", 2),
    "writer": ("authorship", "Writer", 2),
    "dop": ("formal", "Cinematographer", 2),
    "editor": ("formal", "Editor", 2),
    "composer": ("formal", "Composer", 2),
    "sound": ("formal", "Sound", 2),
    "production_design": ("formal", "Production designer", 2),
}
T_ORIGIN = pd.Timestamp("2022-01-01")


def years_since(ts) -> np.ndarray:
    ts = pd.to_datetime(pd.Series(ts))
    return ((ts - T_ORIGIN).dt.days / 365.25).to_numpy(dtype=float)


def _mean_std(v: np.ndarray) -> tuple[float, float]:
    """nanmean/nanstd without numpy's "mean of empty slice" warning when a column is all missing (e.g. no IMDb data).
    An all-missing column gives (nan, 1.0): it is never used (use_imdb needs half the films to have it)."""
    v = np.asarray(v, float)
    if not np.isfinite(v).any():
        return float("nan"), 1.0
    return float(np.nanmean(v)), float(np.nanstd(v) or 1)


@dataclass
class Col:
    name: str
    block: str
    lens: str
    tier: str
    label: str


@dataclass
class FeatureSpace:
    """Vocabulary fitted on training (rated) films; can transform any catalogue film."""
    cols: list[Col] = field(default_factory=list)
    vocab: dict = field(default_factory=dict)
    dense_stats: dict = field(default_factory=dict)
    spline: SplineTransformer | None = None
    tfidf: TfidfVectorizer | None = None
    svd: TruncatedSVD | None = None
    emb_tfidf: TfidfVectorizer | None = None
    emb_svd: TruncatedSVD | None = None
    text_dims: int = 24
    time_varying: bool = False       # let genre/concept effects differ between early and recent viewing
    cf_factors: dict = field(default_factory=dict)   # tmdb id -> MovieLens item vector (optional)
    graph_index: dict = field(default_factory=dict)   # target id -> [(source residual, weight)]
    emb_dims: int = 64

    # ------------------------------------------------------------------ fit
    def fit(self, films: list[dict], view_years: np.ndarray, min_kw: int = 8, seed: int = 7) -> "FeatureSpace":
        n = len(films)
        self.vocab = {}
        cnt = lambda it: pd.Series([x for f in films for x in set(it(f))]).value_counts() if n else pd.Series()
        self.vocab["genre"] = sorted(cnt(lambda f: f["genres"]).index)
        cc = cnt(lambda f: f["countries"][:3])
        self.vocab["country"] = sorted(cc[cc >= 8].index)
        lc = cnt(lambda f: [f["lang"]] if f.get("lang") else [])
        self.vocab["lang"] = sorted(lc[lc >= 8].index)
        kc = cnt(lambda f: [k.lower() for k in f["keywords"]])
        self.vocab["kw"] = sorted(kc[kc >= min_kw].index)
        coc = cnt(lambda f: f["companies"][:4])
        self.vocab["company"] = sorted(coc[coc >= 4].index)
        self.vocab["people"] = {}
        names = {}
        for role, (_, _, mn) in PEOPLE_ROLES.items():
            pc = cnt(lambda f, r=role: [p[0] for p in f["crew"].get(r, [])])
            ids = sorted(pc[pc >= mn].index)
            self.vocab["people"][role] = ids
            for f in films:
                for pid, nm in f["crew"].get(role, []):
                    names[(role, pid)] = nm
        ac = cnt(lambda f: [p[0] for p in f["cast"][:5]])
        self.vocab["people"]["cast"] = sorted(ac[ac >= 3].index)
        for f in films:
            for pid, nm in f["cast"][:5]:
                names[("cast", pid)] = nm
        self.vocab["names"] = names
        lm = cnt(lambda f: LIST_MEMBERS.get(f["id"], []))
        self.vocab["curated"] = sorted(lm[lm >= 15].index)
        cl = cnt(lambda f: [f["collection"]] if f.get("collection") else [])
        self.vocab["collection"] = sorted(cl[cl >= 3].index)

        # dense stats for standardisation
        va = np.array([f["vote_avg"] or np.nan for f in films], float)
        vc = np.log1p(np.array([f["vote_count"] or 0 for f in films], float))
        ia = np.array([f.get("imdb_avg") or np.nan for f in films], float)
        iv = np.log1p(np.array([f.get("imdb_votes") or 0 for f in films], float))
        self.use_imdb = USE_IMDB and np.isfinite(ia).mean() > 0.5
        rt = np.clip(np.array([f["runtime"] or np.nan for f in films], float), 60, 200)
        yr = np.array([float(f["year"]) if f.get("year") else np.nan for f in films], float)
        self.dense_stats = {k: _mean_std(v) for k, v in
                            {"vote_avg": va, "log_votes": vc, "runtime": rt, "year": yr,
                             "imdb_avg": ia, "imdb_log_votes": iv}.items()}
        self.spline = SplineTransformer(n_knots=5, degree=3, extrapolation="constant").fit(
            view_years.reshape(-1, 1))
        docs = [self._overview(f) for f in films]
        self.tfidf = TfidfVectorizer(min_df=3, max_df=0.5, stop_words="english", sublinear_tf=True).fit(docs)
        T = self.tfidf.transform(docs)
        self.svd = TruncatedSVD(max(1, min(self.text_dims, T.shape[1] - 1)), random_state=seed).fit(T)
        return self

    def fit_graph(self, films: list[dict], y: np.ndarray, graph: dict | None) -> None:
        """Index the TMDB rec graph by *target*, keeping only edges whose source is a training film,
        each carrying that film's rating residual (rating minus training mean). Uses no label of the
        target film itself, so the feature is leakage-free for any film scored later."""
        self.graph_index = {}
        self.graph_out = graph or {}
        self.train_resid = {}
        if not graph:
            return
        mu = float(np.mean(y))
        for f, yi in zip(films, y):
            self.train_resid[f["id"]] = float(yi - mu)
        for f, yi in zip(films, y):
            for tgt, w in graph.get(f["id"], []):
                if tgt != f["id"]:                     # a film never informs its own feature
                    self.graph_index.setdefault(tgt, []).append((float(yi - mu), w))

    def graph_feats(self, films: list[dict], k: float = 2.0) -> np.ndarray:
        out = np.zeros((len(films), 5))
        for i, f in enumerate(films):
            e = self.graph_index.get(f["id"])
            if e:
                r = np.array([x[0] for x in e]); w = np.array([x[1] for x in e])
                out[i, 0] = (w * r).sum() / (w.sum() + k)                 # films of yours that TMDB links *to* this one
                out[i, 1] = np.log1p(w.sum())
                out[i, 2] = (w * (r > 0.5)).sum() / (w.sum() + k)
            # films of yours that this film's own TMDB lists point to (needs this film's edges fetched)
            oe = [(self.train_resid[t], w) for t, w in self.graph_out.get(f["id"], []) if t in self.train_resid
                  and t != f["id"]]
            if oe:
                r = np.array([x[0] for x in oe]); w = np.array([x[1] for x in oe])
                out[i, 3] = (w * r).sum() / (w.sum() + k)
                out[i, 4] = np.log1p(w.sum())
        return out

    def fit_embedding(self, films: list[dict], seed: int = 7) -> None:
        """Content embedding for similarity (fit on rated + candidate catalogue; no ratings used)."""
        docs = [self._emb_doc(f) for f in films]
        self.emb_tfidf = TfidfVectorizer(token_pattern=r"[^ ]+", min_df=2, sublinear_tf=True).fit(docs)
        self.emb_svd = TruncatedSVD(self.emb_dims, random_state=seed).fit(self.emb_tfidf.transform(docs))

    @staticmethod
    def _overview(f: dict) -> str:
        return f"{f.get('overview', '')} {f.get('tagline', '')}"

    @staticmethod
    def _emb_doc(f: dict) -> str:
        tok = lambda s: s.lower().replace(" ", "_")
        parts = [f"kw:{tok(k)}" for k in f["keywords"]] + [f"g:{tok(g)}" for g in f["genres"]] * 2
        for role in ("director", "writer", "dop", "composer", "editor"):
            w = 3 if role == "director" else 1
            parts += [f"{role}:{p[0]}" for p in f["crew"].get(role, [])] * w
        parts += [f"c:{c}" for c in f["countries"][:2]] + [f"l:{f.get('lang')}"]
        if f.get("year"):
            parts.append(f"dec:{f['year'][:3]}0")
        parts += [f"cast:{p[0]}" for p in f["cast"][:4]]
        return " ".join(parts)

    def embed(self, films: list[dict]) -> np.ndarray:
        E = self.emb_svd.transform(self.emb_tfidf.transform([self._emb_doc(f) for f in films]))
        return E / np.maximum(np.linalg.norm(E, axis=1, keepdims=True), 1e-9)

    # ------------------------------------------------------------ transform
    def transform(self, films: list[dict], view_years: np.ndarray, theatrical: np.ndarray | None = None
                  ) -> tuple[sp.csr_matrix, list[Col]]:
        n = len(films)
        blocks: list[tuple[sp.spmatrix, list[Col]]] = []

        def dense(name, block, lens, tier, label, vals):
            vals = np.clip(np.asarray(vals, float), -3, 9)   # cap long tails (squared terms reach 9)
            blocks.append((sp.csr_matrix(np.asarray(vals, float).reshape(-1, 1)), [Col(name, block, lens, tier, label)]))

        # drift (T0): personal time trend, spline on viewing date
        S = self.spline.transform(view_years.reshape(-1, 1))
        blocks.append((sp.csr_matrix(S), [Col(f"time_{i}", "time", "drift", "T0", f"Viewing-date spline {i}")
                                          for i in range(S.shape[1])]))
        th = np.zeros(n) if theatrical is None else theatrical.astype(float)
        dense("theatrical", "context", "context", "T0", "Seen in a cinema / premium format (diary tag)", th)

        # consensus (crowd rating)
        m, s = self.dense_stats["vote_avg"]
        va = np.array([f["vote_avg"] if f["vote_avg"] else m for f in films], float)
        z = np.clip((va - m) / s, -3, 3)
        if not (getattr(self, "use_imdb", False) and USE_IMDB == "replace"):
            dense("vote_avg", "consensus", "consensus", "T2", "TMDB average rating", z)
            dense("vote_avg_sq", "consensus", "consensus", "T2", "TMDB average rating (curvature)", z ** 2)
        m2, s2 = self.dense_stats["log_votes"]
        lv = np.log1p(np.array([f["vote_count"] or 0 for f in films], float))
        dense("log_votes", "consensus", "consensus", "T2", "TMDB vote count (log, popularity)", (lv - m2) / s2)

        if getattr(self, "use_imdb", False):
            m, s_ = self.dense_stats["imdb_avg"]
            ia = np.array([f.get("imdb_avg") or np.nan for f in films], float)
            miss = ~np.isfinite(ia)
            z = np.clip((np.where(miss, m, ia) - m) / s_, -3, 3)
            dense("imdb_avg", "consensus", "consensus", "T2", "IMDb average rating", z)
            dense("imdb_avg_sq", "consensus", "consensus", "T2", "IMDb average rating (curvature)", z ** 2)
            m, s_ = self.dense_stats["imdb_log_votes"]
            iv = np.log1p(np.array([f.get("imdb_votes") or 0 for f in films], float))
            dense("imdb_log_votes", "consensus", "consensus", "T2", "IMDb vote count (log)", np.clip((iv - m) / s_, -3, 3))
            dense("imdb_missing", "consensus", "consensus", "T2", "No IMDb rating", miss.astype(float))

        # era & runtime (T1)
        m, s = self.dense_stats["year"]
        yr = np.array([float(f["year"]) if f.get("year") else m for f in films], float)
        z = np.clip((yr - m) / s, -3, 3)
        dense("year", "era", "era", "T1", "Release year", z)
        dense("year_sq", "era", "era", "T1", "Release year (curvature)", z ** 2)
        m, s = self.dense_stats["runtime"]
        rt_raw = np.array([f["runtime"] if f.get("runtime") else m for f in films], float)
        rt = np.clip(rt_raw, 60, 200)
        dense("runtime", "formal_runtime", "formal", "T1", "Runtime (capped 60–200 min)", np.clip((rt - m) / s, -3, 3))
        dense("runtime_long", "formal_runtime", "formal", "T1", "Runtime over 150 min", (rt_raw > 150).astype(float))
        dense("runtime_short", "formal_runtime", "formal", "T1", "Runtime under 90 min", (rt_raw < 90).astype(float))

        def onehot(block, lens, tier, prefix, vocab, getter, label_fn=lambda v: v):
            idx = {v: i for i, v in enumerate(vocab)}
            r, c = [], []
            for i, f in enumerate(films):
                for v in set(getter(f)):
                    j = idx.get(v)
                    if j is not None:
                        r.append(i); c.append(j)
            M = sp.csr_matrix((np.ones(len(r)), (r, c)), shape=(n, len(vocab)))
            blocks.append((M, [Col(f"{prefix}:{v}", block, lens, tier, label_fn(v)) for v in vocab]))

        onehot("genre", "genre", "T2", "genre", self.vocab["genre"], lambda f: f["genres"], lambda v: f"Genre: {v}")
        onehot("origin", "origin", "T1", "country", self.vocab["country"], lambda f: f["countries"][:3],
               lambda v: f"Country: {country(v)}")
        onehot("origin", "origin", "T1", "lang", self.vocab["lang"], lambda f: [f.get("lang")],
               lambda v: f"Original language: {language(v)}")
        onehot("studio", "authorship", "T1", "company", self.vocab["company"], lambda f: f["companies"][:4],
               lambda v: f"Studio: {v}")
        onehot("franchise", "intensity", "T1", "collection", self.vocab["collection"],
               lambda f: [f.get("collection")], lambda v: f"Franchise: {v}")
        names = self.vocab["names"]
        for role, (lens, lab, _) in PEOPLE_ROLES.items():
            onehot(f"people_{role}", lens, "T1", role, self.vocab["people"][role],
                   lambda f, r=role: [p[0] for p in f["crew"].get(r, [])],
                   lambda v, r=role, lab=lab: f"{lab}: {names.get((r, v), v)}")
        onehot("people_cast", "performance", "T1", "cast", self.vocab["people"]["cast"],
               lambda f: [p[0] for p in f["cast"][:5]], lambda v: f"Actor: {names.get(('cast', v), v)}")
        onehot("curated", "collaborative", "T2", "list", self.vocab.get("curated", []),
               lambda f: LIST_MEMBERS.get(f["id"], []), lambda v: f"On curated list: {v}")
        onehot("keywords", "keywords", "T2", "kw", self.vocab["kw"], lambda f: [k.lower() for k in f["keywords"]],
               lambda v: f"Keyword: {v}")

        # crowd-derived concepts (T2d), one column per concept, grouped by lens
        cn = lexicon.concept_names()
        C = np.array([[lexicon.score(f["keywords"], f["genres"])[k] for k in cn] for f in films]) if n else np.zeros((0, len(cn)))
        for lens in lexicon.CONCEPTS:
            js = [j for j, (l, _) in enumerate(cn) if l == lens]
            blocks.append((sp.csr_matrix(C[:, js]), [Col(f"concept:{cn[j][0]}.{cn[j][1]}", f"concept_{lens}",
                                                         "atmosphere" if lens == "atmosphere" else
                                                         "thematic" if lens in ("thematic", "intensity") else lens,
                                                         "T2d", cn[j][1].replace("_", " ").capitalize())
                                                     for j in js]))
        # keyword coverage (how much crowd tagging exists — controls for sparse metadata)
        nkw = np.array([len(f["keywords"]) for f in films], float)
        dense("kw_coverage", "consensus", "consensus", "T2", "Amount of crowd tagging (log)", np.log1p(nkw) - 2)

        # collaborative filtering: MovieLens item vectors (optional, only on machines that have the data)
        if self.cf_factors:
            dims = len(next(iter(self.cf_factors.values())))
            CF = np.zeros((n, dims + 1))
            for i, f in enumerate(films):
                v = self.cf_factors.get(f["id"])
                if v is not None:
                    CF[i, :dims] = v * np.sqrt(dims)
                    CF[i, dims] = 1.0
            blocks.append((sp.csr_matrix(CF), [Col(f"cf_{j}", "cf", "collaborative", "T2", f"MovieLens taste factor {j}")
                                               for j in range(dims)] +
                           [Col("cf_known", "cf", "collaborative", "T2", "Known to MovieLens raters")]))
        # collaborative signal: TMDB recommendation graph x your ratings (T2, crowd co-occurrence)
        if self.graph_index:
            G = self.graph_feats(films)
            blocks.append((sp.csr_matrix(G), [
                Col("graph_mean", "graph", "collaborative", "T2", "Films TMDB links from your rated films (avg. residual)"),
                Col("graph_volume", "graph", "collaborative", "T2", "Number of your rated films linking here"),
                Col("graph_loved", "graph", "collaborative", "T2", "Share of links from films you loved"),
                Col("graph_out_mean", "graph", "collaborative", "T2", "Your films on this film's TMDB lists (avg. residual)"),
                Col("graph_out_volume", "graph", "collaborative", "T2", "Number of your films on its TMDB lists")]))
        # synopsis text topics (T1-derived)
        T = self.svd.transform(self.tfidf.transform([self._overview(f) for f in films]))
        blocks.append((sp.csr_matrix(T), [Col(f"text_{i}", "text", "narrative", "T1", f"Synopsis topic {i}")
                                          for i in range(T.shape[1])]))
        if self.time_varying:
            # varying-coefficient terms: block value x (viewing year, centred at 2024, clipped)
            tv = np.clip(view_years - 2.0, -2, 1.5).reshape(-1, 1)
            for M, cs in list(blocks):
                if cs and cs[0].block in ("genre", "concept_atmosphere", "concept_thematic", "concept_formal",
                                          "concept_intensity", "consensus"):
                    blocks.append((sp.csr_matrix(M.multiply(tv)), [Col(c.name + "@t", "time_varying", "drift", c.tier,
                                                                       c.label + " × viewing date") for c in cs]))
        X = sp.hstack([b[0] for b in blocks]).tocsr()
        cols = [c for b in blocks for c in b[1]]
        self.cols = cols
        return X, cols

    def concept_matrix(self, films: list[dict]) -> np.ndarray:
        cn = lexicon.concept_names()
        return np.array([[lexicon.score(f["keywords"], f["genres"])[k] for k in cn] for f in films])


def block_slices(cols: list[Col]) -> dict[str, np.ndarray]:
    out: dict[str, list[int]] = {}
    for j, c in enumerate(cols):
        out.setdefault(c.block, []).append(j)
    return {k: np.array(v) for k, v in out.items()}


def list_tiebreak_offsets(lists: list[dict], rating_by_key: dict[str, float], spread: float = 0.2) -> dict[str, float]:
    """Use personal ranked lists to break star-rating ties: within each list, films sharing a rating
    get offsets in [-spread, +spread] by rank (top of the group = +spread). Averaged across lists."""
    acc: dict[str, list[float]] = {}
    for L in lists:
        if not L.get("personal") or len(L["items"]) > 100:
            continue
        by_r: dict[float, list[tuple[int, str]]] = {}
        for it in L["items"]:
            r = rating_by_key.get(it["key"])
            if r is not None and not math.isnan(r):
                by_r.setdefault(r, []).append((it["position"], it["key"]))
        for r, grp in by_r.items():
            if len(grp) < 2:
                continue
            grp.sort()
            k = len(grp)
            for rank, (_, key) in enumerate(grp):
                acc.setdefault(key, []).append(spread * (1 - 2 * rank / (k - 1)))
    return {k: float(np.mean(v)) for k, v in acc.items()}
