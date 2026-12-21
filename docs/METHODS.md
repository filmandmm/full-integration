# Methods

How the system turns your Letterboxd history into predictions, analyses and recommendations, and how
it checks itself. Everything here runs locally with open-source libraries.

## 1. Data and provenance

| Tier | Badge in app | Source | Examples |
|---|---|---|---|
| T0 | *Yours* | Letterboxd export, RSS feed, in-app feedback | ratings, viewing dates, cinema/format tags, reviews, ranked lists |
| T1 | *Fact* | TMDB | director, cinematographer, editor, composer, writer, cast, runtime, year, countries, language, studio |
| T2 | *Crowd* | TMDB | genres, user-contributed keywords, crowd average rating and vote count |
| T2d | *Crowd-derived* | `cinema/lexicon.py` applied to T2 keywords | atmosphere (dread, isolation, surreal/dream, unease, immersion, melancholy), themes (tragedy, grief, obsession, alienation, moral ambiguity, existential…), form (long take, non-linear, black-and-white, experimental, minimalism, found footage…) |
| T3 | *Inferred* | none: reserved for optional AI plugins | not used |

Missing metadata stays missing; nothing is imputed into the catalogue. Concept scores are
`1 − exp(−hits)` over matching keywords (one hit ≈ 0.63). The lexicon is versioned and editable.

**Title matching.** Letterboxd titles are matched to TMDB by searching on title and year (falling back to
±1 year, then TV). Candidates are scored on title similarity, year agreement and popularity. Blind accuracy
against the TMDB ids in your RSS feed was **49/50**. Matches below 0.65 confidence are excluded from
training and listed in *Lab → Match review*.

**Excluded predictors.** These are excluded because of reverse causation or leakage: rewatch count (you
rewatch what you love), Letterboxd likes (identical to rating ≥ 4 in your data), and whether or how long
you reviewed a film.

## 2. Target

The target is your **current** rating (0.5–5). Viewing chronology comes from diary watch dates. When your
own ranked lists put two films with the same star rating in an order, the tie is broken by up to ±0.2★.
This is kept only because it lowered held-out error on the *raw* ratings (see the validation report).

## 3. Features (~5,000 columns)

Drift spline on viewing date (T0) · cinema/premium-format viewing (T0) · TMDB crowd rating, vote count,
tagging coverage · release year · runtime (capped at 60–200 min, with long/short flags) · genres · country and
language · studios · franchises · people (director, writer, cinematographer, editor, composer, sound,
production designer, top-billed cast; ≥2 rated films, or ≥3 for actors) · TMDB keywords (≥8 rated
films) · crowd-derived concepts · 24 synopsis topics (TF-IDF → SVD on TMDB overviews). Continuous
features are standardised and capped at ±3 SD.

A separate **content embedding** (64-d LSA over keywords, genres, people, country, decade) is fitted on
the whole catalogue *without ratings* and used for similarity: kNN, neighbours in explanations,
contradiction pairs, diversity and on-phone learning.

**Collaborative signal (TMDB recommendation graph; built and tested, currently off; see the experiments below).** For ~12,800 films, TMDB's *recommendations* and
*similar* lists, rank-weighted, form a 491k-edge graph that partly reflects what people watch together.
For any film, five features summarise how the graph connects it to *your* training ratings:
- for films of yours that link *to* it: the shrunken mean residual, the volume, and the share you loved;
- for films of yours on *its own* lists: the shrunken mean residual and the volume.

No film's own rating is used for itself, so it is leakage-free.

**Optional MovieLens collaborative filtering** (`cinema/movielens.py`). A truncated SVD of 32M ratings
(user-mean-centred) gives each film a 48-d taste vector. It switches on only where the dataset exists on
your machine **and** a nested temporal check on your ratings says it lowers error. It couldn't be fetched
in the build environment: the dataset host's TLS chain ends at a root that current Mozilla trust stores
no longer include, and verification was not disabled.

## 4. Models

| | Model | Notes |
|---|---|---|
| B0 | global mean | floor |
| B1 | time-aware personal mean | exponentially weighted, uses only earlier ratings |
| B2 | crowd consensus | linear calibration of TMDB rating + vote count + B1 |
| B3 | shrunken director mean | empirical Bayes on residuals from B1 |
| B4 | content kNN | k = 25, softmax-weighted by similarity |
| M1 | **group ridge** | separate penalty per feature block (tuned by 5-fold CV), i.e. a Gaussian prior with block-specific variance; behaves like random-effects shrinkage for people and keywords |
| M2 | gradient boosting | scikit-learn HistGradientBoosting on the dense blocks |
| E | **ensemble** | non-negative stacking of M1, M2, B4 on out-of-fold predictions |

**Recency weighting** (half-life 365/730/1095 days or none) is chosen by a nested temporal split inside
the training data only. On your data, *no weighting* won.

**Accuracy experiments.** A single temporal split turned out to vary by about ±0.01 MAE with nothing
more than the order of tied viewing dates, which is larger than most candidate improvements. Decisions
therefore rest on **rolling-origin evaluation**: train before each of four cutoffs (60/70/80/90% of
viewing dates), test on the next window, and average.

| Change | Evidence | Decision |
|---|---|---|
| TMDB recommendation graph (in + out links) | single split 0.697 → 0.690, but rolling 0.7486 → 0.7488 and fewer top-20 hits | **off** (neutral; code kept) |
| Curated lists saved from others | single split 0.690 → 0.712 | off |
| Isotonic calibration of the ensemble | 0.697 → 0.698, fewer top-50 hits | off |
| IMDb ratings, added or replacing TMDB's | 0.690 → 0.691 / 0.691 | off |
| Time-varying taste (genre/concept × date) | 0.690 → 0.697 | off |
| Bigger/smaller boosting, kNN k = 60 | within ±0.001 | unchanged |
| Recency-weighted training | chosen by a nested check averaged over three windows, and only when it gains more than 0.002 | per run |
| **Forward-chained interval calibration** | rolling coverage of 80% ranges 74.7% → 78.2%, error unchanged | **on** |
| **List tie-breaks recomputed per fold** (closes a small leak) | rolling 0.7486 → 0.7472 | **on** |

Some decisions were made on the evaluation data, so the reported figures are slightly optimistic. The
live prediction ledger, which scores predictions frozen before you watch, is the fully independent check.

## 5. Uncertainty

Locally adaptive split-conformal prediction. Out-of-fold absolute residuals are modelled from difficulty
signals: unfamiliarity (low similarity to rated films), disagreement between models, sparse crowd tagging
and low vote count. Normalised residual quantiles then give 50% and 80% ranges. The calibration residuals come from
**forward-chained** fits (each film predicted by a model trained only on films you watched earlier), so the
ranges account for how your taste drifts. Calibration weights
recent residuals more (half-life 365 days) because your ratings drift. **Coverage is measured on held-out
films and reported**, not assumed. Confidence labels (high/medium/low) are terciles of interval width;
their held-out error is reported per label.

## 6. Validation

1. **Rolling origin** (headline): four forward-in-time windows, averaged.
1. **Temporal holdout**: train before the 80th-percentile date, test after. Used for ablations and calibration tables.
2. **Repeated 5-fold CV** (×2), as a stability check.
3. Metrics: MAE, RMSE, Spearman rank correlation, precision@50 (share of the top-50 predicted that you
   rated 4★+), interval coverage, calibration table, and agreement with your own ranked lists on
   held-out film pairs.
4. **Ablations**: each lens removed in turn, and each lens alone (plus drift).
5. **Live ledger**: every surfaced recommendation is frozen with its baselines *before* you watch it,
   then scored when the rating arrives. This is the only fully out-of-sample measure.

6. **List scores**: Next, Discover, Genres and autopilot rank with rules set by hand on top of the model. Every film
   they put in front of you is written down with its forecast (`cinema/shown.py`), and each retrain scores every list
   with the ratings you gave afterwards, next to the films you found yourself. A Next row moves ahead of another only
   when both have 8 rated films and it is clearly better (0.25★ after shrinking).

The nightly run repeats the full test once a month.

Disclosed leakage: TMDB crowd ratings are current values and can include votes cast after your viewing.

## 7. Analyses

- **Lens effects**: full-model ridge coefficients × typical activation, with bootstrap (B = 200) 90%
  intervals. *Robust* means the interval excludes 0; *suggestive* means |effect| ≥ 0.08★ but the interval
  includes 0. Bootstrap intervals of a penalised estimator are centred on shrunk values, so effects lean
  toward zero.
- **People**: empirical-Bayes (normal–normal) shrunken means of rating minus your time-aware baseline;
  between-person variance estimated by method of moments. The adjusted ridge effect is shown alongside.
- **Artistic ambition**: experimentation index = max of the experimental-form concepts. For each
  modulator (emotional intensity, dread, humour, existential themes…) the model fits
  `residual ~ e + m + e×m` with bootstrap intervals for the interaction.
- **Negative preferences**: Haldane-corrected log-odds of traits in ≤2.5★ versus ≥4★ films; contradiction
  pairs (embedding similarity ≥ 0.6, ratings ≥ 2★ apart) with the model's best separating features;
  out-of-fold surprises; divergence from a calibrated crowd prediction and its drivers.
- **Drift**: raw quarterly mean against the model's drift term, which holds film characteristics fixed.
  Also diary-vs-current re-ratings and rewatch changes.
- **Your reviews**: sentence-level aspect detection with VADER sentiment, and the correlation of
  aspect sentiment with your rating.

## 8. Recommendations

**Candidate pool.** TMDB recommendations and similar titles for your top 400 films, filmographies of
people you rate above your average, the filmographies of every pantheon director, classics discovered by
decade from 1910 to 1969, and your Letterboxd watchlist. `cinema/poolrules.py` removes:
- anything watched, dismissed, unreleased or adult;
- runtime under 60 minutes;
- television: keywords, title patterns, TV movies not made by an auteur, and ≥240-minute broadcaster
  series compilations;
- filmed stage productions, concerts and music-only titles, specials and making-ofs;
- re-edits of a film you've logged: same director and base title plus an edit word, or a much longer
  runtime (e.g. *Kill Bill: The Whole Bloody Affair*);
- conventional documentaries.

Documentaries tagged as essay, observational or experimental, or made by a director whose fiction you
have watched, are kept. The vote floor is 20, so low-popularity films such as Pedro Costa's stay in.
Films on your own watchlist bypass only the documentary and metadata rules. Each exclusion and its
reason is stored in `meta.pool_excluded`.

**Extrapolation guard.** Each prediction is shrunk toward your current baseline according to how far the
film is from anything you've rated: full trust at or above median familiarity, 40% at the 5th
percentile. This is part of the validated model.

**Ranking signals.**
- *Evidence*: the number of taste-specific features active for the film (known people, learned keywords,
  crowd-derived concepts). A film scored only on generic statistics can't be explained through your
  taste, so it isn't a safe bet.
- *Selection-sensitive features*: runtime is strongly associated with your ratings (films over 150 min
  average 4.07★), but that plausibly reflects *which* long films you choose to start. Predictions keep
  the full effect. Ranking uses half of it, and the question is an open hypothesis with dedicated
  experiments: long films that are otherwise taste-neutral for you.

**Modes.**
- **Safe**: needs full familiarity, medium or high confidence and ≥4 evidence features; score is
  (μ − ½·selection effect) − 0.5 × (80% width). Diversified with maximal marginal relevance (λ = 0.75).
- **Discovery**: needs μ ≥ your recent mean + 0.25, familiarity trust ≥ 0.6 and ≥3 evidence features;
  score adds 0.9 × novelty (1 − familiarity).
- **Experiments**: for each open hypothesis, the films with the largest expected information about it
  (feature activation × bootstrap SD of its coefficient, relative to predictive variance), restricted to
  films predicted at or above your recent mean.
- **Explanations**: the largest positive and negative M1 contributions relative to your average film,
  with provenance badges, plus the most similar films you rated highly and poorly.

## 8b. Streak curation, pantheon and classics

**Streak modes**, from the last 12 films:
- **Rough patch**: ≥5 of the last 10 at ≤2.5★, or the last 5 average ≤2.75★, or the last 3 all ≤2.5★.
  Picks are ranked by P(≥3★) from the conformal range, using a normal approximation with half-star
  rounding. Calibration: a stated 74% landed at 73% and a stated 84% at 79%.
- **Riding high**: ≥7 of the last 10 at ≥3.5★, or the last 3 all ≥3.5★ with a last-5 average ≥3.5★.
  Picks continue what is landing.
- **Mixed**: otherwise.

**Lanes** use `ThemeSpace`, a TF-IDF + SVD space built from keywords, genres, crowd-derived concepts,
synopsis, country and decade, with no people. Continuity comes from themes and style. Directors from
the last few films are excluded, and each list holds at most one film per director. The content space
*with* people is kept for prediction because it validates better (MAE 0.749 vs 0.756).

**Recent forecasts** are refitted every 10 films using only films watched earlier, so every "predicted"
value shown is out-of-sample.

**Ranking evidence.** In rolling-origin tests, the plain prediction gave the best top-20 hit rate
("Best for you"), and μ − 0.5 × width produced the fewest duds ("Safe"). Affinity-to-favourites boosts
and runtime dampening did not improve either, so they were not adopted.

**Pantheon.** Each director's vector is the mean of their films' content and theme embeddings. KMeans
groups the pantheon into families. Kindred spirits are non-pantheon directors with the highest cosine
similarity to the nearest pantheon members. Signature traits are features whose log-odds of appearing in
pantheon films versus the rest of your history is highest. The pantheon is not a feature, so it cannot
leak into validation.

**Classics.** Films from 1910 to 1969 are found through TMDB discover by decade. Each is bridged to the
4.5★+ favourites from 1985 onward that are nearest to it in theme space, and paired with movement and
genre notes on how to read it.

## 8c. Favorites

Descriptive only. These rankings use ratings you've already given and never feed the predictor.

**Who is ranked.** People with at least 4 rated films in a role: director, top-8 billed cast, composer,
cinematographer, editor.

**Ranking.**
- *Shrunk average*: `(Σ ratings + 3 · your mean) / (n + 3)`.
- *Spread*: their own standard deviation, shrunk toward the pooled within-person SD with weight 3.
- *se*: spread / √(n + 3).
- *Most loved*: ranked by shrunk average − 0.5 · se.
- *Least liked*: ranked by shrunk average + 0.5 · se.

So for the same average, a steadier filmography ranks higher, and a disliked person has to be reliably poor.

**Context shown for each person.**
- *Vs usual*: mean of (rating − your running average at the time you watched).
- *Vs crowd*: mean of (rating − a linear prediction of your rating from TMDB average and log vote count).
- *Model effect*: the person's own ridge coefficient, holding everything else fixed, with a bootstrap 90% interval.
- *Peers*: percentile and z-score of the ranking score among everyone in the same role.
- *Arc*: Spearman correlation of your rating with release year, and with watch order.
- *Crowd agreement*: Spearman correlation of your rating with the crowd's, across that person's films.
- Rewatches, most frequent collaborator, and which of your all-time lists they appear on.

**Top 25.** Taken from the list whose title matches *All Time Top 25*, with summary statistics. *Contenders*
are five-star films watched after the list's "as of" date that aren't on it.

**What makes a five, not a four.** Traits (genre, country, decade, runtime band, TMDB keywords) compared
between your 5★ films and your 4–4.5★ films with Haldane-corrected log-odds. Only differences beyond
1.645 SE are shown.

## 9. Learning on the phone

Between retrains, ratings entered in the app update predictions with a Gaussian-process posterior on
the residuals: `Δμ(c) = k_cᵀ (K + σ²I)⁻¹ e`, with kernel `k(a,b) = s² exp((cos(a,b) − 1)/ℓ)`. Here
`s²`, `ℓ` and `σ²` are fitted from the empirical covariance of out-of-fold residuals against embedding
similarity. Intervals shrink by the posterior variance reduction, with a floor. The next server retrain
absorbs these ratings properly.

## 10. Correlation ≠ causation

All effects are associations within films you chose to watch (selection bias). They are conditional on
the other model features, which can absorb or mask each other. Confounds are flagged where they are
known. One example: the cinema/premium-format effect may reflect *which* films you choose to see in a
cinema.
