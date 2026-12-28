/* Film Savant & Blindspots view (self-contained additive module, zero build step).
   Consumes /api/blindspots, /api/blindspots/health, and /api/blindspots/prefs (100% local cache, zero live TMDB calls). */
(() => {
  "use strict";
  const IMG = "https://image.tmdb.org/t/p/";
  const BS = {
    data: null,
    health: null,
    loading: false,
    error: "",
    maxWatches: 0,
    subA: "overall",     // "overall" | "magnum"
    focus: "all",        // "all" | "films" | "directors" | "actors" | "actresses" | "composers" | "matrix"
    q: "",
    era: "",
    movement: "",
    country: "",
    crash: null,         // { title, subtitle, films }
    showAll: { overall: false, directors: false, actors: false, actresses: false, composers: false },
  };

  let H = null;          // host helpers injected by app.js

  function esc(s) {
    return H ? H.h(s) : String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function initials(name) {
    const clean = String(name || "?").replace(/['"<>\\]/g, "").trim();
    const parts = clean.split(/\s+/).filter(Boolean);
    const out = (parts[0]?.[0] || "?") + (parts.length > 1 ? parts[parts.length - 1][0] : "");
    return out.toUpperCase();
  }

  function portrait(path, name) {
    if (path) {
      return `<img class="bs-portrait" src="${IMG}w185${esc(path)}" alt="${esc(name)}" loading="lazy" decoding="async" onerror="this.outerHTML='<div class=\\'bs-portrait bs-avatar\\'>${esc(initials(name))}</div>'">`;
    }
    return `<div class="bs-portrait bs-avatar" aria-hidden="true">${esc(initials(name))}</div>`;
  }

  function posterImg(path, title) {
    if (path) {
      return `<img class="bs-poster" src="${IMG}w185${esc(path)}" alt="${esc(title)}" loading="lazy" decoding="async" onerror="this.outerHTML='<div class=\\'bs-poster bs-poster-fb\\'>${esc(initials(title))}</div>'">`;
    }
    return `<div class="bs-poster bs-poster-fb" aria-hidden="true">${esc(initials(title))}</div>`;
  }

  function plexAction(f) {
    if (!f || !f.tmdb_id) return "";
    return H && H.plexBtn ? H.plexBtn(f.tmdb_id, f.title || "", f.year || "") : "";
  }

  function filmPill(label, f) {
    if (!f) return "";
    return `<div class="bs-film-pill">
      <button type="button" class="bs-film-link" data-film="${f.tmdb_id}">
        <span class="bs-pill-tag">${esc(label)}</span>
        <span class="bs-pill-title">${esc(f.title)}</span>
        ${f.year ? `<span class="bs-pill-yr mono">${esc(f.year)}</span>` : ""}
      </button>
      <div class="bs-pill-act">${plexAction(f)}</div>
    </div>`;
  }

  async function fetchAll(force = false) {
    if (BS.loading) return;
    if (BS.data && !force) return;
    BS.loading = true;
    BS.error = "";
    const hdrs = H ? H.tokenHeader() : {};
    try {
      const [rData, rHealth] = await Promise.all([
        fetch(`api/blindspots?max_watches=${BS.maxWatches}`, { cache: "no-store", headers: hdrs }),
        fetch("api/blindspots/health", { cache: "no-store", headers: hdrs }),
      ]);
      if (!rData.ok) throw new Error(`HTTP ${rData.status}`);
      BS.data = await rData.json();
      if (rHealth.ok) BS.health = await rHealth.json();
    } catch (err) {
      BS.error = err?.message || "Could not load blindspots data";
    } finally {
      BS.loading = false;
      if (H && H.rerender) H.rerender();
    }
  }

  async function toggleMuteGenre(genre) {
    if (!BS.data) return;
    const cur = new Set(BS.data.genres_matrix?.muted_genres || []);
    if (cur.has(genre)) cur.delete(genre);
    else cur.add(genre);
    const hdrs = { "Content-Type": "application/json", ...(H ? H.tokenHeader() : {}) };
    try {
      const r = await fetch("api/blindspots/prefs", {
        method: "POST",
        headers: hdrs,
        body: JSON.stringify({ muted_genres: [...cur] }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      BS.crash = null;
      if (H && H.toast) H.toast(cur.has(genre) ? `Muted ${genre} from weakest genres` : `Unmuted ${genre}`);
      await fetchAll(true);
    } catch {
      if (H && H.toast) H.toast("Could not save muted genre preference");
    }
  }

  function matchesText(haystack) {
    if (!BS.q) return true;
    return String(haystack || "").toLowerCase().includes(BS.q.toLowerCase());
  }

  function filterFilms(list) {
    return list.filter((f) => {
      if (BS.era && f.decade !== BS.era) return false;
      if (BS.movement && f.movement !== BS.movement) return false;
      if (BS.country && !(f.countries || []).includes(BS.country)) return false;
      if (BS.q && !matchesText(`${f.title} ${f.year} ${(f.director_names || []).join(" ")} ${f.movement} ${f.craft_significance}`)) return false;
      return true;
    });
  }

  function filterDirectors(list) {
    return list.filter((d) => {
      if (BS.era && !String(d.era || "").includes(BS.era.slice(0, 3))) return false;
      if (BS.movement && d.movement !== BS.movement) return false;
      if (BS.q && !matchesText(`${d.name} ${d.nationality} ${d.movement} ${d.craft_signature} ${d.entry_film?.title} ${d.magnum_opus?.title}`)) return false;
      return true;
    });
  }

  function filterPeople(list, noteKey) {
    return list.filter((p) => {
      if (BS.era && !String(p.era || "").includes(BS.era.slice(0, 3))) return false;
      const filmsTxt = (p.essential_films || []).map((f) => f.title).join(" ");
      if (BS.q && !matchesText(`${p.name} ${p.era} ${p[noteKey]} ${filmsTxt}`)) return false;
      return true;
    });
  }

  function renderTelemetry(d) {
    const t = d.telemetry || {};
    const h = BS.health;
    const cards = [
      ["Canon Films", t.films],
      ["Directors", t.directors],
      ["Actors", t.actors],
      ["Actresses", t.actresses],
      ["Composers", t.composers],
    ];
    return `<section class="bs-telemetry panel" data-bs-section="telemetry">
      <div class="bs-tele-head">
        <div>
          <span class="eyebrow">Film Savant Telemetry</span>
          <h1>Blindspots &amp; Canon Coverage</h1>
          <p class="lede">100% deterministic cross-reference of your <b>${(t.watched_library_total || 0).toLocaleString()}</b> watched films against verified TMDB person &amp; movie IDs.</p>
        </div>
        <div class="bs-overall-badge">
          <div class="bs-overall-num mono">${esc(t.overall_pct ?? 0)}%</div>
          <div class="eyebrow">Savant Score</div>
          ${h ? `<div class="bs-health-pill mono" title="Credits cache status">${h.valid_count} valid · ${h.partial_count} partial · ${h.failed_count} failed</div>` : ""}
        </div>
      </div>
      <div class="bs-tele-grid">
        ${cards.map(([label, c]) => `
          <div class="bs-tele-card">
            <div class="bs-tele-row"><span class="bs-tele-label">${esc(label)}</span><span class="mono bs-tele-pct">${c ? c.pct : 0}%</span></div>
            <div class="bs-bar"><i style="width:${Math.min(100, c ? c.pct : 0)}%"></i></div>
            <div class="small muted mono">${c ? `${c.watched} / ${c.total} seen` : "–"}</div>
          </div>`).join("")}
      </div>
    </section>`;
  }

  function renderControls(d) {
    const flt = d.filters || { eras: [], movements: [], countries: [] };
    const navs = [
      ["all", "All 6 Sections"],
      ["films", "A · Films"],
      ["directors", `B · Directors (${(d.directors || []).length})`],
      ["actors", `C · Actors (${(d.actors || []).length})`],
      ["actresses", `D · Actresses (${(d.actresses || []).length})`],
      ["composers", `E · Composers (${(d.composers || []).length})`],
      ["matrix", "F · Genres & Matrix"],
    ];
    return `<div class="bs-controls panel">
      <div class="bs-ctrl-row">
        <div class="seg" role="group" aria-label="Watch depth">
          <button type="button" data-bs-depth="0" aria-pressed="${BS.maxWatches === 0}">0 Watched (Pure Blindspots)</button>
          <button type="button" data-bs-depth="1" aria-pressed="${BS.maxWatches === 1}">≤ 1 Watched (Surface-Level)</button>
        </div>
        <input type="search" id="bs-search" class="bs-search" value="${esc(BS.q)}" placeholder="Filter titles, directors, actors, composers, movements…">
      </div>
      <div class="bs-ctrl-row">
        <div class="seg bs-secnav" role="group" aria-label="Section filter">
          ${navs.map(([k, lbl]) => `<button type="button" data-bs-focus="${k}" aria-pressed="${BS.focus === k}">${esc(lbl)}</button>`).join("")}
        </div>
        <div class="bs-selects">
          <select id="bs-era" aria-label="Filter by era/decade">
            <option value="">All Eras</option>
            ${(flt.eras || []).map((e) => `<option value="${esc(e)}"${BS.era === e ? " selected" : ""}>${esc(e)}</option>`).join("")}
          </select>
          <select id="bs-movement" aria-label="Filter by movement">
            <option value="">All Movements</option>
            ${(flt.movements || []).map((m) => `<option value="${esc(m)}"${BS.movement === m ? " selected" : ""}>${esc(m)}</option>`).join("")}
          </select>
          <select id="bs-country" aria-label="Filter by country">
            <option value="">All Countries</option>
            ${(flt.countries || []).map((c) => `<option value="${esc(c)}"${BS.country === c ? " selected" : ""}>${esc(c)}</option>`).join("")}
          </select>
          ${(BS.q || BS.era || BS.movement || BS.country) ? `<button type="button" class="btn ghost small" data-bs-clear="1">Reset</button>` : ""}
        </div>
      </div>
    </div>`;
  }

  function renderSectionA(d) {
    if (BS.focus !== "all" && BS.focus !== "films") return "";
    const overall = filterFilms(d.overall_blindspots || []);
    const gaps = (d.magnum_opus_gaps || []).filter((g) => {
      if (BS.movement && g.movement !== BS.movement) return false;
      if (BS.q && !matchesText(`${g.director_name} ${g.film?.title} ${g.movement} ${g.craft_significance}`)) return false;
      return true;
    });
    const cap = BS.showAll.overall ? overall.length : 24;
    const shownOverall = overall.slice(0, cap);

    return `<section class="bs-section" data-bs-section="overall">
      <div class="bs-sec-head">
        <div>
          <span class="eyebrow">Section A</span>
          <h2>Biggest Overall Blindspots</h2>
        </div>
        <div class="seg" role="group" aria-label="Section A mode">
          <button type="button" data-bs-suba="overall" aria-pressed="${BS.subA === "overall"}">Canonical Films (${overall.length})</button>
          <button type="button" data-bs-suba="magnum" aria-pressed="${BS.subA === "magnum"}">Magnum Opus Gaps (${gaps.length})</button>
        </div>
      </div>
      ${BS.subA === "overall" ? `
        <div class="bs-film-grid">
          ${shownOverall.map((f) => `
            <article class="bs-film-card panel">
              <div class="bs-film-top">
                <button type="button" class="bs-poster-btn" data-film="${f.tmdb_id}">${posterImg(f.poster_path, f.title)}</button>
                <div class="bs-film-meta">
                  <div class="bs-rank-line">
                    <span class="bs-rank mono">#${f.canon_rank}</span>
                    ${(f.sources || []).slice(0, 2).map((s) => `<span class="chip">${esc(s)}</span>`).join("")}
                  </div>
                  <h3 class="bs-title"><button type="button" class="bs-link-h" data-film="${f.tmdb_id}">${esc(f.title)}</button> <span class="muted mono">(${f.year})</span></h3>
                  <div class="small muted">${esc((f.director_names || []).join(", "))}${f.countries?.length ? " · " + esc(f.countries.slice(0, 2).join(", ")) : ""}${f.movement ? " · " + esc(f.movement) : ""}</div>
                  <p class="bs-blurb">${esc(f.craft_significance)}</p>
                  <div class="bs-card-actions">${plexAction(f)}</div>
                </div>
              </div>
            </article>`).join("") || `<p class="muted">No matching canonical films for these filters.</p>`}
        </div>
        ${overall.length > cap ? `<div class="bs-more-wrap"><button type="button" class="btn" data-bs-more="overall">Show all ${overall.length} canonical blindspots</button></div>` : ""}
      ` : `
        <p class="small muted">Directors you have already watched and rated highly, whose #1 or #2 canonical masterpiece you have not seen yet.</p>
        <div class="bs-film-grid">
          ${gaps.map((g) => `
            <article class="bs-film-card panel">
              <div class="bs-film-top">
                <button type="button" class="bs-poster-btn" data-film="${g.film.tmdb_id}">${posterImg(g.film.poster_path, g.film.title)}</button>
                <div class="bs-film-meta">
                  <div class="bs-rank-line">
                    <span class="chip bs-gap-chip">${esc(g.gap_label)}</span>
                    <span class="small muted">${esc(g.director_name)} · ${g.director_watched} seen${g.director_avg_rating ? ` · ${g.director_avg_rating}★ avg` : ""}</span>
                  </div>
                  <h3 class="bs-title"><button type="button" class="bs-link-h" data-film="${g.film.tmdb_id}">${esc(g.film.title)}</button> <span class="muted mono">${g.film.year ? `(${g.film.year})` : ""}</span></h3>
                  <p class="bs-blurb">${esc(g.craft_significance)}</p>
                  <div class="bs-card-actions">${plexAction(g.film)}</div>
                </div>
              </div>
            </article>`).join("") || `<p class="muted">No Magnum Opus gaps match these filters.</p>`}
        </div>
      `}
    </section>`;
  }

  function renderSectionB(d) {
    if (BS.focus !== "all" && BS.focus !== "directors") return "";
    const dirs = filterDirectors(d.directors || []);
    const cap = BS.showAll.directors ? dirs.length : 30;
    const shown = dirs.slice(0, cap);
    return `<section class="bs-section" data-bs-section="directors">
      <div class="bs-sec-head">
        <div>
          <span class="eyebrow">Section B · Strict crew.job === "Director"</span>
          <h2>Top ${(d.directors || []).length} Directors Yet to See</h2>
        </div>
        <span class="small muted mono">${dirs.length} matching</span>
      </div>
      <div class="bs-person-grid">
        ${shown.map((dir) => `
          <article class="bs-person-card panel" data-bs-director-id="${dir.tmdb_person_id}">
            <div class="bs-person-head">
              ${portrait(dir.profile_path, dir.name)}
              <div class="bs-person-info">
                <div class="bs-rank-line">
                  <span class="bs-rank mono">#${dir.rank}</span>
                  <span class="chip">${esc(dir.movement)}</span>
                  ${dir.watched_count > 0 ? `<span class="chip mono">${dir.watched_count} seen</span>` : ""}
                </div>
                <h3>${esc(dir.name)}</h3>
                <div class="small muted">${esc(dir.nationality)} · ${esc(dir.era)}</div>
              </div>
            </div>
            <p class="bs-blurb">${esc(dir.craft_signature)}</p>
            <div class="bs-ess-list">
              ${filmPill("Entry Point", dir.entry_film)}
              ${filmPill("Magnum Opus", dir.magnum_opus)}
            </div>
          </article>`).join("") || `<p class="muted">No matching directors.</p>`}
      </div>
      ${dirs.length > cap ? `<div class="bs-more-wrap"><button type="button" class="btn" data-bs-more="directors">Show all ${dirs.length} directors</button></div>` : ""}
    </section>`;
  }

  function renderPerformersSection(sectionId, eyebrow, title, list, stateKey) {
    if (BS.focus !== "all" && BS.focus !== stateKey) return "";
    const items = filterPeople(list || [], "craft_note");
    const cap = BS.showAll[stateKey] ? items.length : 20;
    const shown = items.slice(0, cap);
    return `<section class="bs-section" data-bs-section="${sectionId}">
      <div class="bs-sec-head">
        <div>
          <span class="eyebrow">${esc(eyebrow)}</span>
          <h2>${esc(title)}</h2>
        </div>
        <span class="small muted mono">${items.length} matching</span>
      </div>
      <div class="bs-person-grid">
        ${shown.map((p) => `
          <article class="bs-person-card panel">
            <div class="bs-person-head">
              ${portrait(p.profile_path, p.name)}
              <div class="bs-person-info">
                <div class="bs-rank-line">
                  <span class="bs-rank mono">#${p.rank}</span>
                  <span class="small muted mono">${esc(p.era)}</span>
                  ${p.watched_count > 0 ? `<span class="chip mono">${p.watched_count} lead seen</span>` : ""}
                </div>
                <h3>${esc(p.name)}</h3>
              </div>
            </div>
            <p class="bs-blurb">${esc(p.craft_note)}</p>
            <div class="bs-ess-list">
              ${(p.essential_films || []).slice(0, 2).map((f, i) => filmPill(`Essential #${i + 1}`, f)).join("")}
            </div>
          </article>`).join("") || `<p class="muted">No matching entries.</p>`}
      </div>
      ${items.length > cap ? `<div class="bs-more-wrap"><button type="button" class="btn" data-bs-more="${stateKey}">Show all ${items.length}</button></div>` : ""}
    </section>`;
  }

  function renderSectionE(d) {
    if (BS.focus !== "all" && BS.focus !== "composers") return "";
    const items = filterPeople(d.composers || [], "sonic_signature");
    const cap = BS.showAll.composers ? items.length : 20;
    const shown = items.slice(0, cap);
    return `<section class="bs-section" data-bs-section="composers">
      <div class="bs-sec-head">
        <div>
          <span class="eyebrow">Section E · Strict crew.job === "Original Music Composer"</span>
          <h2>Top ${(d.composers || []).length} Composers Yet to Hear</h2>
        </div>
        <span class="small muted mono">${items.length} matching</span>
      </div>
      <div class="bs-person-grid">
        ${shown.map((c) => `
          <article class="bs-person-card panel">
            <div class="bs-person-head">
              ${portrait(c.profile_path, c.name)}
              <div class="bs-person-info">
                <div class="bs-rank-line">
                  <span class="bs-rank mono">#${c.rank}</span>
                  <span class="small muted mono">${esc(c.era)}</span>
                  ${c.watched_count > 0 ? `<span class="chip mono">${c.watched_count} seen</span>` : ""}
                </div>
                <h3>${esc(c.name)}</h3>
              </div>
            </div>
            <p class="bs-blurb">${esc(c.sonic_signature)}</p>
            <div class="bs-ess-list">
              ${(c.essential_films || []).slice(0, 2).map((f, i) => filmPill(`Score #${i + 1}`, f)).join("")}
            </div>
          </article>`).join("") || `<p class="muted">No matching composers.</p>`}
      </div>
      ${items.length > cap ? `<div class="bs-more-wrap"><button type="button" class="btn" data-bs-more="composers">Show all ${items.length} composers</button></div>` : ""}
    </section>`;
  }

  function renderSectionF(d) {
    if (BS.focus !== "all" && BS.focus !== "matrix") return "";
    const gm = d.genres_matrix || {};
    const weak = gm.weakest_genres || [];
    const allG = gm.all_genres || [];
    const decades = gm.decades || [];
    const heatmap = gm.heatmap || [];

    return `<section class="bs-section" data-bs-section="matrix">
      <div class="bs-sec-head">
        <div>
          <span class="eyebrow">Section F · Deficit vs Canonical Baseline</span>
          <h2>Weakest Genres, Eras &amp; Movements Matrix</h2>
        </div>
      </div>

      <div class="panel bs-mute-bar">
        <div class="eyebrow">Muted / Excluded Genres (click to toggle)</div>
        <div class="bs-mute-chips">
          ${allG.map((g) => `<button type="button" class="chip bs-mute-chip${g.muted ? " is-muted" : ""}" data-bs-mute="${esc(g.genre)}" aria-pressed="${g.muted}">${g.muted ? "✕ " : ""}${esc(g.genre)}</button>`).join("")}
        </div>
      </div>

      <div class="bs-genre-grid">
        ${weak.map((g) => `
          <button type="button" class="bs-genre-card panel" data-bs-crash-genre="${esc(g.genre)}">
            <div class="bs-rank-line">
              <h3>${esc(g.genre)}</h3>
              <span class="bs-deficit mono ${g.deficit_score > 0 ? "bad" : "good"}">${g.deficit_score > 0 ? "+" : ""}${g.deficit_score} pts</span>
            </div>
            <div class="small muted mono">${g.watched_count} seen · You ${g.user_pct}% vs Canon ${g.canon_pct}%${g.avg_rating ? ` · ${g.avg_rating}★ avg` : ""}</div>
            <div class="small bs-cta">Open 5-Film Crash Course →</div>
          </button>`).join("")}
      </div>

      <div class="panel bs-heatmap-wrap">
        <div class="bs-sec-head" style="margin-bottom:10px">
          <div>
            <span class="eyebrow">Decade × Genre Heatmap</span>
            <h3>Click any highlighted cell for a 5-Film Crash Course</h3>
          </div>
          <div class="bs-legend small muted">
            <span class="bs-leg severe">0 seen (deep)</span>
            <span class="bs-leg high">0 seen</span>
            <span class="bs-leg moderate">Thin</span>
            <span class="bs-leg covered">Covered</span>
          </div>
        </div>
        <div class="bs-table-scroll">
          <table class="bs-heatmap">
            <thead>
              <tr><th>Genre</th>${decades.map((dec) => `<th class="mono">${esc(dec)}</th>`).join("")}</tr>
            </thead>
            <tbody>
              ${heatmap.map((row) => `
                <tr>
                  <th class="bs-hm-genre">${esc(row.genre)}</th>
                  ${row.cells.map((cell) => `
                    <td>
                      ${cell.canon_count > 0 ? `
                        <button type="button" class="bs-hm-cell lvl-${cell.deficit_level}" data-bs-cell="${esc(row.genre)}|${esc(cell.decade)}" title="${esc(row.genre)} · ${esc(cell.decade)}: ${cell.watched_count} watched / ${cell.canon_count} canon">
                          <span class="mono">${cell.watched_count}/${cell.canon_count}</span>
                        </button>` : `<span class="bs-hm-empty">·</span>`}
                    </td>`).join("")}
                </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>

      ${BS.crash ? `
        <div class="panel bs-crash-panel" data-bs-crash-open="1">
          <div class="bs-sec-head">
            <div>
              <span class="eyebrow">5-Film Crash Course (Chronological)</span>
              <h3>${esc(BS.crash.title)}</h3>
              ${BS.crash.subtitle ? `<p class="small muted" style="margin:2px 0 0">${esc(BS.crash.subtitle)}</p>` : ""}
            </div>
            <button type="button" class="btn ghost small" data-bs-close-crash="1">Close</button>
          </div>
          <div class="bs-film-grid" style="margin-top:12px">
            ${(BS.crash.films || []).map((f, idx) => `
              <article class="bs-film-card panel">
                <div class="bs-film-top">
                  <button type="button" class="bs-poster-btn" data-film="${f.tmdb_id}">${posterImg(f.poster_path, f.title)}</button>
                  <div class="bs-film-meta">
                    <div class="bs-rank-line"><span class="bs-rank mono">Step ${idx + 1}</span><span class="chip mono">${f.year}</span></div>
                    <h3 class="bs-title"><button type="button" class="bs-link-h" data-film="${f.tmdb_id}">${esc(f.title)}</button></h3>
                    <div class="small muted">${esc((f.director_names || []).join(", "))} · ${esc(f.movement || "")}</div>
                    <p class="bs-blurb">${esc(f.craft_significance || "")}</p>
                    <div class="bs-card-actions">${plexAction(f)}</div>
                  </div>
                </div>
              </article>`).join("") || `<p class="muted">You have already seen every canonical film in this slice!</p>`}
          </div>
        </div>` : ""}
    </section>`;
  }

  function renderView(helpers) {
    H = helpers;
    if (!BS.data && !BS.loading && !BS.error) {
      fetchAll(false);
    }
    if (BS.loading && !BS.data) {
      return `<div class="bs-view"><div class="panel"><h2>Loading Film Savant &amp; Blindspots…</h2><p class="muted">Computing deterministic canon coverage from your local credits cache.</p></div></div>`;
    }
    if (BS.error && !BS.data) {
      return `<div class="bs-view"><div class="panel"><h2>Could not load Blindspots</h2><p class="bad">${esc(BS.error)}</p><button type="button" class="btn" data-bs-retry="1">Retry</button></div></div>`;
    }
    const d = BS.data;
    if (!d) return "";
    return `<div class="bs-view">
      ${renderTelemetry(d)}
      ${renderControls(d)}
      ${renderSectionA(d)}
      ${renderSectionB(d)}
      ${renderPerformersSection("actors", 'Section C · Strict gender === 2 & billing order <= 3', `Top ${(d.actors || []).length} Actors Yet to See`, d.actors, "actors")}
      ${renderPerformersSection("actresses", 'Section D · Strict gender === 1 & billing order <= 3', `Top ${(d.actresses || []).length} Actresses Yet to See`, d.actresses, "actresses")}
      ${renderSectionE(d)}
      ${renderSectionF(d)}
    </div>`;
  }

  // Event delegation scoped strictly to Blindspots controls
  document.addEventListener("click", (ev) => {
    const el = ev.target.closest("[data-bs-depth],[data-bs-focus],[data-bs-suba],[data-bs-more],[data-bs-mute],[data-bs-crash-genre],[data-bs-cell],[data-bs-close-crash],[data-bs-clear],[data-bs-retry]");
    if (!el) return;
    if (el.dataset.bsDepth !== undefined) {
      const next = Number(el.dataset.bsDepth);
      if (next !== BS.maxWatches) {
        BS.maxWatches = next;
        fetchAll(true);
      }
      return;
    }
    if (el.dataset.bsFocus) {
      BS.focus = el.dataset.bsFocus;
      if (H && H.rerender) H.rerender();
      return;
    }
    if (el.dataset.bsSuba) {
      BS.subA = el.dataset.bsSuba;
      if (H && H.rerender) H.rerender();
      return;
    }
    if (el.dataset.bsMore) {
      BS.showAll[el.dataset.bsMore] = true;
      if (H && H.rerender) H.rerender();
      return;
    }
    if (el.dataset.bsMute) {
      toggleMuteGenre(el.dataset.bsMute);
      return;
    }
    if (el.dataset.bsCrashGenre && BS.data) {
      const g = (BS.data.genres_matrix?.all_genres || []).find((x) => x.genre === el.dataset.bsCrashGenre);
      if (g) {
        BS.crash = {
          title: `${g.genre} — 5-Film Crash Course`,
          subtitle: `You: ${g.user_pct}% vs Canon: ${g.canon_pct}% (deficit ${g.deficit_score > 0 ? "+" : ""}${g.deficit_score} pts)`,
          films: g.crash_course || [],
        };
        if (H && H.rerender) H.rerender();
        document.querySelector(".bs-crash-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
      return;
    }
    if (el.dataset.bsCell && BS.data) {
      const [genre, decade] = el.dataset.bsCell.split("|");
      const row = (BS.data.genres_matrix?.heatmap || []).find((r) => r.genre === genre);
      const cell = row?.cells?.find((c) => c.decade === decade);
      if (cell) {
        BS.crash = {
          title: `${decade} ${genre} — 5-Film Crash Course`,
          subtitle: `${cell.watched_count} of ${cell.canon_count} canonical films watched in this decade & genre`,
          films: cell.crash_course || [],
        };
        if (H && H.rerender) H.rerender();
        document.querySelector(".bs-crash-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
      return;
    }
    if (el.dataset.bsCloseCrash) {
      BS.crash = null;
      if (H && H.rerender) H.rerender();
      return;
    }
    if (el.dataset.bsClear) {
      BS.q = ""; BS.era = ""; BS.movement = ""; BS.country = "";
      if (H && H.rerender) H.rerender();
      return;
    }
    if (el.dataset.bsRetry) {
      fetchAll(true);
    }
  });

  let searchTimer = null;
  document.addEventListener("input", (ev) => {
    if (ev.target?.id === "bs-search") {
      BS.q = ev.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        const cur = document.getElementById("bs-search");
        const pos = cur ? cur.selectionStart : BS.q.length;
        if (H && H.rerender) H.rerender();
        const after = document.getElementById("bs-search");
        if (after) { after.focus({ preventScroll: true }); after.setSelectionRange(pos, pos); }
      }, 120);
    }
  });

  document.addEventListener("change", (ev) => {
    const id = ev.target?.id;
    if (id === "bs-era") { BS.era = ev.target.value; if (H && H.rerender) H.rerender(); }
    if (id === "bs-movement") { BS.movement = ev.target.value; if (H && H.rerender) H.rerender(); }
    if (id === "bs-country") { BS.country = ev.target.value; if (H && H.rerender) H.rerender(); }
  });

  window.CinemaBlindspots = {
    render: renderView,
    invalidate: () => { BS.data = null; },
  };
})();
