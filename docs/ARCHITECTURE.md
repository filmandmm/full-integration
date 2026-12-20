# Cinematic Intelligence System — Architecture & Implementation Plan

Status: **IMPLEMENTED (v0.1, 2026-11-07)**, under the constraint *free services only*.

> **Revision after approval.** The user ruled out paid AI scoring, paid APIs and usage-based billing.
> What changed against the proposal below:
> * **No Claude API / T3 inferred features.** Atmosphere, theme and form traits come from TMDB crowd keywords
>   through a documented lexicon (tier *T2d, crowd-derived*). `cinema/plugins/` keeps an extension point
>   that refuses paid providers unless they are explicitly enabled **and** approved per run.
> * **No Cloudflare / D1 / R2 / Workers.** The system runs on the user's own machine (e.g. the Plex server):
>   a stdlib Python server (`python -m cinema serve`) serves the PWA and a small JSON API, reached
>   privately from the iPhone over Tailscale. State lives in git-ignored `data/` (SQLite cache, CSV/JSONL state).
> * **Continuous learning** = Letterboxd RSS sync + nightly retrain + an on-phone Gaussian-process update.
> * **No streaming-availability lookup** (the user sources films via Plex).
> * Wikidata enrichment was deferred: TMDB alone gave enough formal facts for v0.1.
>
> Sections §1–§10 below are the original proposal, kept for the record. `docs/METHODS.md` describes what
> is actually implemented.
Date: 2026-11-07

---

## 0. Data profile (from the export of 2026-11-07, user MMAandFILM)

The raw export is **not committed** to the repository. Everything below is aggregate statistics.

### 0.1 Files and volumes

| File | Rows | Notes |
|---|---|---|
| `watched.csv` | 2,070 films | `Date, Name, Year, Letterboxd URI`. 1 row has no year (*The Leftovers*, a TV series). |
| `ratings.csv` | 2,041 films | Every rated film is in `watched`. 29 watched films are unrated. |
| `diary.csv` | 2,325 entries, 2,060 films | 313 rewatches; 2,295 entries carry a rating; 192 films have more than one entry. Watch dates run 2018-12 → 2026-11, with 97% of entries from 2022 onwards. |
| `reviews.csv` | 858 reviews, 789 films | 49k words; median 21 words; 271 reviews of ≥50 words. |
| `watchlist.csv` | 2,404 films | 15 overlap with `watched` and must be excluded. |
| `likes/films.csv` | 755 films | **751 of your 754 films rated ≥4 are liked**, so likes repeat the rating and add no independent signal. Not used as a feature. |
| `lists/*.csv` | 71 lists, 6,862 entries | **64 are your own rankings** (>90% of their films watched), 22 of them per director. 7 are curated or other lists (13–86% watched). |
| `profile.csv` | 1 | 4 favourite films, used as strong positives. The personal fields are not stored. |
| `comments.csv`, `deleted/`, `orphaned/` | — | Ignored. |

### 0.2 Ratings

```
 0.5 ▏    8      Mean 3.37 · SD 1.00 · median 3.5
 1.0 ▍   28      37% of films rated ≥4 · 27% rated ≤2.5
 1.5 █   81
 2.0 ██▎ 186
 2.5 ███▏258
 3.0 ████ 324
 3.5 █████ 402
 4.0 ████▏332
 4.5 ██▉ 237
 5.0 ██▎ 185
```

The full half-star range is used, and the distribution is roughly symmetric. That is good for
regression: the model has to tell apart grades of disappointment, not just "liked" vs "didn't".

### 0.3 Findings that change the design

1. **Ratings fall steadily over time.** Mean rating by year of first viewing: 2022 3.90 → 2023
   3.49 → 2024 3.44 → 2025 3.10 → 2026 3.10. This could be stricter standards, more adventurous
   choices, or both, and the data alone can't separate them. **Consequence:** the baseline needs
   a time-varying personal mean, and the temporal holdout becomes essential. A model fitted on
   2022–24 that ignores this would over-predict 2026 films by about 0.3★.
2. **There was a re-rating campaign in early 2024.** 907 current ratings were set in 2024, with
   bulk days of up to 58 ratings. 100 films have a current rating different from their last
   diary rating, 72 of those changed in 2024, and 84 of the 100 went down. **Consequence:** the
   target is the *current* rating. The diary rating is kept as an earlier measurement, and the
   gap is analysed under negative preferences / drift. The rating date is not the viewing date
   (253 ratings were set more than 90 days after the last viewing), so viewing chronology always
   comes from `Watched Date`.
3. **The URIs don't join across files**, as expected: diary URIs never match watched URIs. Joins
   use normalised `(Name, Year)`. In this export there are zero collisions and zero orphans, so
   the join is clean.
4. **Your ranked lists are a second, finer-grained source of preference.** Across your own
   ranked lists of ≤100 films there are 26,605 pairs of rated films:
   - 18,640 agree with your star ratings.
   - **5,828 break ties** between films you gave the same rating.
   - 2,137 (8%) contradict your ratings. Most of these probably reflect lists made at a
     different time from the ratings.

   **Consequence:** the lists are used as a pairwise ranking signal (especially inside a
   director's filmography, for the authorship lens), and as an extra validation measure (rank
   correlation within lists). The contradictions become inputs to the drift analysis.
5. **Diary tags are viewing context, not aesthetics.** Only 57 entries have tags, and the most
   common are cinemas and formats: *The Kentucky Theatre*, *IMAX*, *70mm*, *35mm*. **Consequence:**
   they are not used to validate aesthetic features. Instead they feed a *viewing-context*
   variable (a theatrical or premium-format viewing), which is a plausible **confound** to check:
   do films seen in a cinema get higher ratings because of the setting?
6. **Your reviews are the richest observed evidence of what you value.** First pass, counting
   keywords only: this detects mentions, not sentiment, so "not boring" counts as "boring". Each
   figure is the mean rating difference from your 3.59 average for reviewed films, with a 95% CI:

   | Mentions | n | Δ rating |
   |---|---|---|
   | emotion / tears / heart | 35 | **+0.69 ± 0.21** |
   | rewatch | 43 | +0.47 ± 0.30 |
   | sound design | 24 | +0.37 ± 0.32 |
   | atmosphere | 35 | +0.31 ± 0.23 |
   | score / music | 164 | +0.22 ± 0.13 |
   | performance / acting | 146 | +0.24 ± 0.15 |
   | cinematography / camera | 95 | +0.04 ± 0.18 |
   | story / plot | 95 | −0.09 ± 0.21 |
   | weird / strange / bizarre | 33 | −0.28 ± 0.27 |
   | bored / boring | 51 | **−0.59 ± 0.34** |

   These are descriptive associations within reviewed films, which skew higher-rated (3.59 vs
   3.37), so they aren't taste conclusions yet. Phase 4 replaces this with sentence-level,
   aspect-based analysis of what you *say* about each aspect.
7. **Some entries are TV.** *Twin Peaks*, *Twin Peaks: The Return*, *The Leftovers* and many
   individual *Black Mirror* episodes appear in the export. **Consequence:** matching tries TMDB
   movie search first, then TV and episode lookup. TV entries are flagged with their media type,
   excluded from the film models by default, and kept for the fingerprint.
8. **Candidate pool:** the 2,404-film watchlist is your own stated interest, so it becomes the
   first candidate pool, with a "you saved this" prior. The 7 curated lists (e.g. *Beyond Film:
   Transcendent Experiences*, *High Art Genre Movies*) are a second pool.
9. **The scale suits interpretable models.** About 2,040 ratings plus about 26k pairwise
   comparisons supports regularised models with a few hundred features. Most individual
   directors have fewer than 10 rated films, so shrinkage of director effects is mandatory.

### 0.4 Data handling

- The raw export lives in R2 (and in `data/raw/`, which git ignores, during local development). It is never committed.
- Each import is stored as a snapshot (`import_id`) with a content hash. Re-importing a newer export appends; it doesn't overwrite. This keeps the history needed to recompute past model versions.

## 1. Design principles

1. **Provenance on every feature.** Each value records its tier, source, retrieval date and
   confidence. The UI shows a badge for each tier.

   | Tier | Name | Examples | Badge |
   |---|---|---|---|
   | T0 | Personal observation | your ratings, dates, rewatches, tags, review text | *Yours* |
   | T1 | Catalogue fact | director, cinematographer, editor, composer, year, runtime, country, language, black-and-white, aspect ratio | *Fact* |
   | T2 | Crowd descriptor | TMDB keywords (user-contributed, noisy), TMDB genres | *Crowd tag* |
   | T3 | Inferred characteristic | rubric scores such as "dread 0–3" or "dream logic 0–3", text embeddings | *Inferred* |

2. **No fabricated metadata.** A value that can't be retrieved stays `NULL`. T3 inference is
   allowed to *abstain*, and does so when the model reports low familiarity with a film.
3. **Interpretable first.** Regularised linear models with shrinkage, plus nearest-neighbour
   evidence. A non-linear model is kept only if it beats them on held-out data.
4. **Claims carry uncertainty.** Every taste statement shows an effect size, an interval and the
   films supporting it. Weak findings are labelled as *hypotheses*, not traits.
5. **Correlation is not causation.** The UI says "films with X tend to get higher ratings from
   you", never "you like X because…". Confounds are surfaced where they are known. For example,
   a liking for slow cinema may be confounded with director reputation or with how old a film
   is when you watch it.
6. **Private by default.** Your ratings never leave your own infrastructure. External APIs only
   ever receive film identifiers and public film metadata.

---

## 2. System architecture

```
 ┌──────────────── iPhone (Safari / Home-Screen PWA) ────────────────┐
 │ SvelteKit static app · service-worker cache · offline read        │
 └───────────────┬───────────────────────────────────────────────────┘
                 │ HTTPS, behind Cloudflare Access (email OTP / passkey)
 ┌───────────────▼──────────────┐      ┌───────────────────────────┐
 │ Cloudflare Pages (static UI) │      │ Cloudflare Worker (API)   │
 │ + precomputed JSON bundles   │◄────►│ feedback, ratings, sync,  │
 └──────────────────────────────┘      │ triggers retrain          │
                                       └──────┬───────────┬────────┘
                                              │           │ repository_dispatch
                                       ┌──────▼─────┐  ┌──▼─────────────────────────┐
                                       │ D1 (SQLite)│  │ GitHub Actions (private)   │
                                       │ R2 (raw    │◄─┤ Python analytics pipeline: │
                                       │ CSV, model │  │ ingest → match → enrich →  │
                                       │ artefacts) │  │ features → train → validate│
                                       └────────────┘  │ → recommend → publish      │
                                                       └──┬──────────┬────────┬─────┘
                                                          │          │        │
                                                     TMDB API   Wikidata   Claude API
                                                     (free)     (free)     (optional,
                                                                            film-only)
```

### 2.1 Components

| Component | Technology | Role |
|---|---|---|
| Analytics pipeline | Python 3.12, polars/pandas, scikit-learn, LightGBM, rapidfuzz, httpx | All modelling. Deterministic and versioned, with a fixed random seed. |
| Scheduler | GitHub Actions (nightly, plus on demand after new ratings) | Retraining. A run is expected to take about 2–6 minutes. |
| Database | Cloudflare D1 (SQLite) | Films, people, features with provenance, your events, prediction ledger, hypotheses, watchlist. |
| Object store | Cloudflare R2 | Raw uploaded CSVs, model artefacts, JSON bundles. |
| API | Cloudflare Worker (TypeScript) | Upload/import, feedback, ratings, match corrections, triggering retrains. |
| Front end | SvelteKit (static adapter), TypeScript, Tailwind, D3 | Mobile-first PWA. Precomputed data keeps it fast. |
| Authentication | Cloudflare Access | Only your email can reach the app or the API. |

**Why this shape:** Python is the right tool for statistics, but you don't need a Python
*server*, so a scheduled batch job plus a thin edge API keeps running costs at zero.
Precomputed JSON makes the iPhone experience fast and usable offline.

### 2.2 Core data model (D1)

- `films(tmdb_id PK, title, year, runtime, original_language, countries, is_bw, aspect_ratio, …, fetched_at)`
- `film_people(tmdb_id, person_id, job)` — job ∈ Director, Director of Photography, Editor, Original Music Composer, Sound Designer, Production Designer, Screenplay
- `film_features(tmdb_id, feature, value, tier, source, confidence, model_version, created_at)`
- `lb_entries(id, kind[watched|rating|diary], name, year, lb_uri, rating, rewatch, tags, watched_date, logged_date, import_id)`
- `title_matches(name, year, tmdb_id, method, confidence, reviewed_by_user)`
- `predictions(id, tmdb_id, model_version, mean, lo80, hi80, confidence, mode, explanation_json, created_at)` — **append-only ledger**
- `outcomes(prediction_id, actual_rating, rated_at)` → realised error
- `feedback(tmdb_id, type[not_interested|seen|want|explanation_wrong|…], reason, created_at)`
- `hypotheses(id, statement, lens, effect, ci_lo, ci_hi, n_support, status[open|supported|refuted|inconclusive])`
- `experiments(id, hypothesis_id, tmdb_id, predicted_if_true, predicted_if_false, result)`
- `model_versions(version, trained_at, metrics_json, feature_set, data_snapshot_hash)`
- `watchlist(tmdb_id, score, mode, added_at, removed_reason)`

---

## 3. Metadata sources (all documented, no scraping)

| Source | Cost / terms | Used for |
|---|---|---|
| **TMDB API** | Free for non-commercial use. Needs a free API key and a visible attribution. | Title matching; crew by job; genres; keywords; runtime; countries and languages; overview; vote average and count (crowd consensus); recommendations and similar titles (candidate films); watch providers (JustWatch data, attribution required). |
| **Wikidata SPARQL** | Free, CC0 | Cross-check of cinematographer, editor and composer; colour (black-and-white); aspect ratio; film movements (e.g. Dogme 95); festival selections and awards; "based on". |
| **Letterboxd RSS** (optional) | Free, official public feed of *your* profile | Automatic import of new diary entries and ratings. Needs a public profile. |
| **Claude API** (optional, paid) | Per token, see §8 | T3 inferred rubric scores only. Receives film metadata only, **never your ratings**. |

Letterboxd pages are **not scraped**. Its terms forbid it, and the CSV exports plus RSS cover
everything needed.

**Title matching:** TMDB `search/movie` with `year`, with candidates scored by title similarity,
year (±1), original-title match and popularity. Matches below a confidence threshold go to a
*Match Review* screen in the app. Accuracy is reported in Phase 1.

---

## 4. The six analytical models ("lenses")

Each lens is a separate feature block with its own fitted sub-model. Each lens produces:
(a) a per-film lens score, (b) feature effects with bootstrap 90% intervals,
(c) supporting and contradicting films. A stacked combiner learns how much each lens
contributes to predicting your rating, and that weighting is itself a finding to report.

| # | Lens | Observed inputs (T1/T2) | Inferred inputs (T3, optional) | Method |
|---|---|---|---|---|
| 1 | **Formal filmmaking** | Cinematographer, editor, composer and sound-designer identity; black-and-white; aspect ratio; runtime; silent; keywords such as *long take*, *nonlinear timeline*, *one shot*, *found footage* | Visual stylisation, camera-movement salience, editing tempo, sound-design salience, narrative linearity and ellipsis, compositional formalism | Ridge regression plus random effects for crew |
| 2 | **Atmosphere and sensory experience** | Keywords: *surrealism*, *dream*, *isolation*, *paranoia*, *nightmare*, *hallucination*, *slow cinema* | Dread, isolation, surreal or dream logic, psychological unease, audiovisual immersion, pacing | Ridge regression with monotone spline terms on the rubric scores |
| 3 | **Directorial authorship** | Director, plus their films' feature vectors | — | Hierarchical (empirical-Bayes) director effects shrunk by sample size; a director "signature" (the mean of their films' feature vectors); *within-director* analysis of which deviations from the signature you rate higher (e.g. a director's austere films versus their maximalist ones) |
| 4 | **Emotional and thematic** | Keywords: *grief*, *obsession*, *loneliness*, *existentialism*, *moral dilemma* | Tragedy, obsession, alienation, moral ambiguity, existential weight, emotional intensity, with contrast dimensions (warmth, humour, irony) so the model isn't one-sided | Ridge regression |
| 5 | **Artistic ambition** | Lens 1 and 2 features | Degree of experimentation, *plus modulators*: narrative anchoring, emotional grounding, ironic detachment, maximalism vs minimalism, whether style serves theme | Interaction model: experimentation × modulator. The aim is to find *which kinds* of experimentation predict high versus low ratings. Output: candidate distinctions, each with intervals and example films on both sides. |
| 6 | **Negative preferences** | All of the above, plus T0 drift | — | (a) Low-rated film profile versus your baseline. (b) **Contradiction pairs**: films close in feature space but ≥2 stars apart, and the features that separate them. (c) Films the model got most wrong, in both directions. (d) Films you rate well below the crowd consensus. (e) Rating drift between diary and current ratings, and across rewatches. |

Your **review text** (T0) is used to *validate* inferred features. For example: do films where
you praise the atmosphere get high T3 atmosphere scores? It is also mined for your own
vocabulary. Your **ranked lists** add within-tie and within-director pairwise preferences.

### 4.1 T3 inferred characteristics (optional, paid)

- A fixed, versioned rubric of about 30 dimensions, each on a 0–3 scale with written anchors, plus a self-reported *familiarity* score per film. Low familiarity → abstain (`NULL`).
- The prompt contains only TMDB metadata, keywords and the overview. It forbids quality judgements, to limit leakage of critical reputation.
- Reliability is checked before use: repeat annotation of a 100-film subset to measure test–retest stability; agreement with TMDB keywords and with your tags.
- **Adopted only if the ablation shows held-out improvement.** Otherwise the system runs on T0–T2 alone, and the report says so.

---

## 5. Prediction engine

**Target:** current rating (0.5–5), modelled as a deviation from your time-varying mean rating.

**Models compared:**

| ID | Model | Purpose |
|---|---|---|
| B0 | Your global mean | Floor |
| B1 | Your mean + decade/genre offsets | Simple taste |
| B2 | Linear calibration of TMDB vote average | **Crowd-consensus baseline — likely the strongest simple baseline, and must be beaten** |
| B3 | Shrunken director mean | Auteur heuristic |
| B4 | Item-kNN over features | Similarity-only |
| M1 | Stacked lens model (ridge + random effects) | Primary interpretable model |
| M2 | LightGBM on the same features (+ SHAP) | Non-linear check; kept only if it clearly beats M1 |
| E | Ensemble of M1 (+ M2) + B4 | Chosen by nested cross-validation |

**Uncertainty:**
- **CV+ conformal prediction intervals** (80%), with coverage checked on held-out data.
- **Familiarity score:** how dense your rated films are near the candidate in feature space. Intervals widen in sparse regions.
- **Metadata completeness:** missing or abstained features widen the interval.
- Shown as: *"Predicted 3.9 ★ (80% range 3.2–4.5) · Confidence: medium — few rated films like this."*

**Validation protocol** (results shown on an in-app *Model Report* page and in `docs/VALIDATION.md`):
1. **Temporal holdout:** train on films seen before a cutoff (the most recent ~20% by viewing date), test on later ones. This mimics real use.
2. **Repeated 5-fold cross-validation** for stability, reported as mean ± SD.
3. **Metrics:** MAE, RMSE, Spearman ρ, precision@k for "rated ≥ 4", interval coverage, calibration plot.
4. **Ablations:** each lens and each tier (especially T3) removed in turn.
5. **Leakage controls:** features are frozen per snapshot; LLM rubrics exclude quality judgements; current TMDB vote averages can contain post-viewing information, and this is disclosed.
6. **Live out-of-sample evaluation:** every prediction is written to the ledger *before* you watch the film. When you rate it, the actual error is recorded. This is the most honest measure, and the *Prediction History* screen tracks it against the baselines.

Expected accuracy, so it isn't oversold: personal rating prediction from a few hundred to a few
thousand ratings on a half-star scale often reaches an MAE of around 0.55–0.8 stars, and the
crowd-consensus baseline is hard to beat by a wide margin. The report will show the real
numbers, including if they're unflattering.

---

## 6. Recommendation system

**Candidate generation** (excluding anything in `watched.csv`, matched by TMDB ID, plus alternate cuts and versions):
- TMDB recommendations and similar titles for your top-rated films
- Filmographies of directors, cinematographers and composers you favour
- TMDB keyword *discover* for strongly predictive keywords
- Wikidata movement and festival membership
- Your Letterboxd watchlist, if provided

**Scoring modes:**

| Mode | Objective |
|---|---|
| **Safe bets** | High predicted rating, narrow interval |
| **Discovery** | Good predicted rating × distance from what you've already rated (new countries, eras, crew) |
| **Experiments** | Films chosen to test a specific open hypothesis: the ones where predictions with and without that hypothesis differ most (maximum expected information gain) |

The modes are blended into a feed with **diversity re-ranking (MMR)** so it isn't twenty films
by the same director.

**Explanations** are generated deterministically from the model, not written by an LLM, so they
can't misstate the evidence:
> *Predicted 4.2 ★ (3.6–4.7), confidence medium.*
> **For:** long-take construction and isolation themes shared with *Film A* (4.5★) and *Film B* (4.0★); cinematographer also shot *Film C* (4.5★).
> **Against:** maximalist editing resembles *Film D* (2.0★), a pattern you tend to rate lower.
> Basis: 3 facts · 2 crowd tags · 1 inferred trait.

**Hypothesis engine:** findings from lenses 5 and 6 become explicit, testable statements
(e.g. *"H4: you rate surreal films lower when emotional grounding is low"*), each with an effect
size, an interval and a status. Experiment recommendations are attached to hypotheses. When you
rate a film, the hypothesis is updated and the result is shown.

**Auto-maintained watchlist:** the top N from the blended feed, refreshed at each retrain, with
the reason each film was added and its streaming availability in your region. Films marked
*not interested* or *seen* drop off permanently.

**Continuous learning:**
- In-app rating → Worker → D1 → retrain triggered (result in about 5 minutes); a full retrain also runs nightly.
- Optional nightly Letterboxd RSS import.
- Explicit feedback: *not interested* (with reason chips: "too slow", "dislike this director", "seen enough like it"…), *already seen* (+ rating), *explanation is wrong*. Feedback reasons become features and hypothesis evidence.
- Model versions are snapshotted, so earlier predictions can always be traced to the model that made them.

---

## 7. iPhone interface

A PWA installed to the Home Screen: full-screen standalone display, safe-area insets, dark
cinematic theme (deep black, subtle film grain, poster-led layout, serif display type paired with
a clean sans), bottom tab bar, large touch targets, swipe gestures, offline cache, and a small
JavaScript bundle (target under 200 KB).

| Tab | Contents |
|---|---|
| **Fingerprint** | Your lens profile with evidence strength; 8–12 signature statements, each with an interval, supporting and contradicting films, and provenance badges; a *Facts / Inferences* toggle |
| **Taste** | Interactive drill-down per lens: effect plots with intervals, contradiction-pair explorer, rating drift over time, hypotheses and their status |
| **Discover** | Swipeable cards: poster, predicted rating ± interval, confidence, explanation, mode label; actions: *Want*, *Not interested (why?)*, *Seen → rate* |
| **Directors** | Shrunken director effects (and cinematographers and composers), each person's signature, your ratings across their films, their unseen films ranked |
| **Ledger** | Prediction history; actual errors once rated; rolling MAE against baselines; calibration |
| **Watchlist** | Auto-maintained list with reasons and availability; pin or dismiss |
| ⋯ | Model Report (validation), Import & Sync, Match Review, Data Sources & Attribution |

---

## 8. Costs (before any paid integration)

| Item | Cost | Notes |
|---|---|---|
| Cloudflare Pages, Workers, D1, R2, Access | **$0** | Personal use stays well within the free tiers (exact limits re-checked when implementing) |
| GitHub private repo + Actions | **$0** | Free tier minutes far exceed nightly runs of a few minutes each |
| TMDB API | **$0** | Free non-commercial key; attribution required |
| Wikidata, Letterboxd RSS | **$0** | |
| Custom domain (optional) | ~$10/year | `*.pages.dev` is free |
| **Claude API — T3 annotation (optional)** | One-time for ~3,000 films (≈1,500 input + 400 output tokens each): **Claude Haiku 5.5 ≈ $1** (≈ $0.50 via Batch API) · **Claude Sonnet 5.5 ≈ $21** (≈ $10.50 batch) · **Claude Opus 5.5 ≈ $42** (≈ $21 batch). Ongoing for ~200 new candidates a month: cents to about $1.50 a month. | Based on list prices of $0.10/$0.50, $2/$10 and $4/$20 per million input/output tokens. Thinking tokens are billed as output and could raise these figures 1.5–3×. **Proposal:** a $1–5 pilot on 200 films with Haiku 5.5 and Sonnet 5.5, then adopt only if held-out error improves. |

**Expected running cost without the LLM: $0/month. With it: under about $2/month after a one-time setup of $1–25.**

---

## 9. Phased implementation plan

Each phase ends at a **gate**: a short report back to you before the next phase starts.

| Phase | Deliverable | Gate |
|---|---|---|
| **0. Data intake & profiling** | ✅ *Exploratory profile done (§0).* Remaining: reproducible ingest module, schema validation, import snapshots, list parser, profiling report generated by the pipeline | You confirm §0 matches your understanding |
| **1. Metadata & provenance** | TMDB matching with confidence scores; Wikidata enrichment; provenance-tagged feature store; Match Review list | Match accuracy and coverage report (e.g. "97% auto-matched, 41 need review") |
| **2. Baselines & interpretable core** | Validation harness; B0–B4; M1 on T0–T2 features; first `docs/VALIDATION.md` with **real errors** | You see actual MAE versus baselines |
| **3. App v1** | Cloudflare setup with Access; PWA shell; Fingerprint (observed features only), Model Report, basic Discover; Watched exclusion | Use it on your iPhone |
| **4. Lens analyses** | All six lenses, director hierarchy, contradiction pairs, drift, hypotheses registry; Taste and Directors screens | Review the findings for face validity |
| **5. Inferred features (paid, optional)** | Rubric v1; pilot (cost approved separately); reliability and ablation; adopt or reject | Decision based on measured lift |
| **6. Full recommender** | Candidate generation, three modes, MMR, explanations, experiments, auto-watchlist, streaming availability | — |
| **7. Continuous learning** | In-app ratings and feedback, retrain on dispatch, nightly job, ledger and live error tracking, optional RSS import | Live evaluation starts accumulating |

---

## 10. Known limitations and threats to validity

- **Selection bias:** you only rate films you chose to watch, so predictions for very unfamiliar
  territory are extrapolations. The familiarity score and the Experiments mode exist to make this
  explicit and to reduce it.
- **Crowd-tag noise:** TMDB keyword coverage is uneven and skews towards popular films. Obscure
  films have sparser features and get wider intervals.
- **Inferred features:** may encode reputation, and are weaker for obscure films. They are kept
  only if they're reliable and actually help prediction.
- **Rating-scale drift:** your standards may change over time. This is modelled with a
  time-varying mean, and inspectable.
- **Small-sample findings:** interactions in lenses 5 and 6 can overfit. They are shrunk,
  bootstrapped, and labelled as hypotheses until tested.
