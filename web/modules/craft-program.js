/* Craft Studio: tonight's shortlist, double bills, craft chains and the spoiler-free page about a film. */
const MODES = [["lineage", "Same craftsperson"], ["shared_craft_opposite_tone", "Same craftsperson, opposite mood"], ["formal_plus_palate_cleanser", "Slow film, then a light one"]];
const SOURCES = [["all_unseen", "Any film I haven't seen"], ["plex_only", "Only films in my Plex"]];
const LANG = (() => { try { return new Intl.DisplayNames(["en"], { type: "language" }); } catch { return null; } })();
const lang = (l) => { try { return LANG?.of(l === "cn" ? "zh" : l) || l; } catch { return l; } };
const mins = (m) => m >= 60 ? `${Math.floor(m / 60)} h${m % 60 ? ` ${m % 60} min` : ""}` : `${m} min`;
const options = (rows, on) => rows.map(([v, l]) => `<option value="${v}"${v === on ? " selected" : ""}>${l}</option>`).join("");
const list = (xs) => xs.length < 2 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`;

export function linkText(l, esc) {
  if (!l) return "";
  if (l.type === "crew") {
    const [a, b] = l.roles.map((r) => list(r));
    return `<b>${esc(l.person)}</b>, ${esc(a)}${a === b ? " on both" : ` here, ${esc(b)} on the next`}`;
  }
  if (l.type === "graph") return "Listed together by TMDB";
  return `Released within a year of each other (${esc(l.years.join(", "))})`;
}

function facts(f, esc) {
  const load = f.load.level === "none" ? "" : `${esc(lang(f.lang))}, ${f.load.level} reading${f.load.basis === "measured" ? ` (${f.load.words_per_min} words a minute, measured)` : " (estimated)"}`;
  return [`${f.rt} min`, `${f.pace.level === "middle" ? "medium" : f.pace.level} pace${f.pace.basis === "measured" ? " (measured)" : ""}`, load].filter(Boolean).join(" · ");
}

function card(f, C, extra = "") {
  const { esc } = C;
  return `<article class="cf-film" data-id="${f.id}">${C.poster(f)}<div class="cf-film-b"><button type="button" class="cf-title" data-film="${f.id}">${esc(f.t)}</button>
    <div class="small muted">${esc(f.y ?? "year unknown")} · ${esc(f.dir.join(", ") || "director not in local catalog")}</div>
    <div class="small">${facts(f, esc)}</div>
    <div class="small">${f.r ? `You rated it ${f.r}★` : f.seen ? "Seen, not rated" : f.mu != null ? `Predicted ${f.mu.toFixed(1)}★` : "No prediction for this one"}${f.file ? ` · your copy: ${f.file.grade === "unverified" ? "not measured" : `grade ${f.file.grade}`}` : ""}</div>
    ${extra}<div class="cf-acts"><button type="button" class="btn cf-sm" data-cfdossier="${f.id}">Before you watch</button>${f.seen ? "" : C.host.plexBtn(f.id, f.t, f.y)}</div></div></article>`;
}

const saved = async (C, body) => { try { await C.api("programs", body); C.host.toast("Saved"); } catch (e) { C.host.toast(e.message); } };

// ---------------------------------------------------------------- tonight
export function tonight(el, C) {
  el.innerHTML = `<form class="cf-form panel"><label>Time I have<select name="max_min">${options([[90, "1 h 30 min"], [105, "1 h 45 min"], [120, "2 h"], [150, "2 h 30 min"], [180, "3 h"], [400, "All night"]], 120)}</select></label>
    <label>Subtitles<select name="load">${options([["heavy", "Any amount of reading"], ["medium", "Medium at most"], ["light", "Light at most"], ["none", "English only"]], "heavy")}</select></label>
    <label>Pace<select name="pace">${options([["any", "Any pace"], ["slow", "Slow"], ["middle", "Medium"], ["fast", "Fast"]], "any")}</select></label>
    <label>From<select name="source">${options(SOURCES, "all_unseen")}</select></label>
    <label>Copy quality<select name="ready">${options([["", "Doesn't matter"], ["C", "I own a C or better"], ["B", "I own a B or better"], ["A", "I own an A"]], "")}</select></label>
    <label class="cf-check"><input type="checkbox" name="avoid_dark" value="1"> Skip very dark films (only scanned ones can be checked)</label></form><div class="cf-out"></div>`;
  const form = el.querySelector("form"), out = el.querySelector(".cf-out");
  const run = () => C.load(out, "Finding films that fit…", () => C.api("route?" + new URLSearchParams(new FormData(form))), (d) => {
    const left = Object.entries(d.left_out).map(([k, n]) => `${n.toLocaleString()} ${k}`).join(", ");
    out.innerHTML = `<p class="small muted cf-note">${d.considered.toLocaleString()} unseen films considered${left ? `; left out: ${C.esc(left)}` : ""}. One film per director.</p>
      <div class="cf-grid">${d.items.map((f) => card(f, C)).join("")}</div>${d.items.length ? "" : `<p>No film fits all of that. Allow more time or reading, or another pace.</p>`}`;
  });
  form.addEventListener("change", run);
  form.addEventListener("submit", (e) => e.preventDefault());
  run();
}

// ---------------------------------------------------------------- double bills
export function bills(el, C) {
  let first = null;
  el.innerHTML = `<form class="cf-form panel"><label>The whole evening<select name="budget">${options([[180, "3 h"], [210, "3 h 30 min"], [240, "4 h"], [270, "4 h 30 min"], [300, "5 h"], [360, "6 h"]], 240)}</select></label>
    <label>What links them<select name="mode">${options(MODES, "lineage")}</select></label>
    <label>Break between<select name="intermission">${options([[0, "None"], [10, "10 min"], [15, "15 min"], [30, "30 min"], [45, "45 min"]], 15)}</select></label>
    <label>Subtitled film time<select name="max_sub_min">${options([["", "No limit"], [0, "None"], [100, "Up to 1 h 40 min"], [130, "Up to 2 h 10 min"]], "")}</select></label>
    <label>From<select name="source">${options(SOURCES, "all_unseen")}</select></label><div class="cf-pick"></div></form><div class="cf-out"></div><div class="cf-saved"></div>`;
  const form = el.querySelector("form"), out = el.querySelector(".cf-out"), mine = el.querySelector(".cf-saved");
  let pairs = [];
  const run = () => {
    const q = new URLSearchParams(new FormData(form));
    if (first) q.set("with", first.id);
    C.load(out, "Pairing films…", () => C.api("double-bills?" + q), (d) => {
      pairs = d.pairs;
      out.innerHTML = `<p class="small muted cf-note">${C.esc(d.mode_text)}. ${C.esc(d.order[0].toUpperCase() + d.order.slice(1))}. Never two films by one director.</p>
        <div class="cf-bills">${d.pairs.map((p, i) => `<section class="panel cf-bill"><div class="cf-two">${card(p.first, C)}${card(p.second, C)}</div>
          <ul class="cf-links">${p.links.slice(0, 4).map((l) => `<li>${linkText(l, C.esc)}</li>`).join("")}</ul>
          <div class="cf-sum"><span class="num">${p.first.rt} + ${p.intermission} break + ${p.second.rt} = <b>${p.total_min} min</b></span><span class="muted small">${p.spare_min ? `${p.spare_min} min to spare` : "fills it exactly"}</span>
          <button type="button" class="btn cf-sm" data-save="${i}">Save</button></div></section>`).join("")}</div>${d.pairs.length ? "" : "<p>No pair fits. Allow a longer evening, or choose another link.</p>"}`;
    });
  };
  const list_ = () => C.load(mine, "", () => C.api("programs"), (d) => { drawSaved(mine, d, C); });
  C.picker(el.querySelector(".cf-pick"), "Build around (optional)", (f) => { const had = first; first = f; if (f || had) run(); });
  form.addEventListener("change", (e) => { if (e.target.name) run(); });
  form.addEventListener("submit", (e) => e.preventDefault());
  out.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-save]");
    if (!b) return;
    const p = pairs[Number(b.dataset.save)];
    b.disabled = true;
    await saved(C, { kind: "double_bill", title: `${p.first.t} + ${p.second.t}`.slice(0, 160), films: [p.first.id, p.second.id], intermission: p.intermission });
    list_();
  });
  run();
  list_();
}

function drawSaved(el, d, C) {
  el.innerHTML = d.programs.length ? `<h2>Saved</h2><div class="cf-list">${d.programs.map((p) => `<div class="cf-row"><div><b>${C.esc(p.title)}</b><div class="small muted">${p.kind === "chain" ? "Craft chain" : "Double bill"} · ${p.items.map((i) => C.esc(`${i.film.t} (${i.film.y ?? "?"})`)).join(" → ")}</div></div><button type="button" class="btn cf-sm" data-forget="${p.id}">Remove</button></div>`).join("")}</div>` : "";
  el.onclick = async (e) => {
    const b = e.target.closest("[data-forget]");
    if (!b) return;
    try { drawSaved(el, await C.api("programs/delete", { id: Number(b.dataset.forget) }), C); } catch (x) { C.host.toast(x.message); }
  };
}

// ---------------------------------------------------------------- chains
export function chains(el, C) {
  let a = null, b = null, last = null;
  el.innerHTML = `<div class="cf-form panel"><div class="cf-pick" data-end="a"></div><div class="cf-pick" data-end="b"></div></div><div class="cf-out"><p class="muted">Pick a film to see where its crew leads. Add a second film to find the shortest chain of credits between the two.</p></div>`;
  const out = el.querySelector(".cf-out");
  const run = () => {
    if (!a) return;
    C.load(out, "Following the credits…", () => C.api("lineage?" + new URLSearchParams({ from: a.id, ...(b ? { to: b.id } : {}) })), (d) => {
      last = d;
      if (!d.found) { out.innerHTML = `<p>${C.esc(d.note[0].toUpperCase() + d.note.slice(1))}.</p>`; return; }
      out.innerHTML = `<p class="small muted cf-note">${b ? `${d.links.length} ${d.links.length === 1 ? "link" : "links"} apart. Films in between are ones you've seen or could be recommended.` : "Every next film is one you haven't seen, by a director not used yet."}</p>
        <ol class="cf-chain">${d.films.map((f, i) => `<li>${card(f, C)}${d.links[i] ? `<div class="cf-link">${linkText(d.links[i], C.esc)}${d.links[i].years_apart != null ? `<span class="muted"> · ${d.links[i].years_apart === 0 ? "same year" : `${d.links[i].years_apart} years apart`}</span>` : ""}</div>` : ""}</li>`).join("")}</ol>
        ${d.films.length > 1 && d.films.length <= 12 ? `<button type="button" class="btn" data-savechain>Save this chain</button>` : ""}${d.note ? `<p class="small muted">${C.esc(d.note)}</p>` : ""}`;
    });
  };
  C.picker(el.querySelector('[data-end="a"]'), "Start from", (f) => { a = f; run(); });
  C.picker(el.querySelector('[data-end="b"]'), "Reach (optional)", (f) => { const had = b; b = f; if (f || had) run(); });
  out.addEventListener("click", (e) => {
    if (e.target.closest("[data-savechain]")) saved(C, { kind: "chain", title: `${last.films[0].t} → ${last.films[last.films.length - 1].t}`.slice(0, 160), films: last.films.map((f) => f.id) });
  });
}

// ---------------------------------------------------------------- before you watch
export function dossier(dlg, C, id) {
  const { esc } = C;
  dlg.innerHTML = `<div class="cf-dhead"><button type="button" class="btn cf-sm" data-shut>Close</button></div><div class="cf-dossier"></div>`;
  dlg.querySelector("[data-shut]").onclick = () => dlg.close();
  dlg.onclick = (e) => { if (e.target === dlg || e.target.closest("[data-film]")) dlg.close(); };
  if (!dlg.open) dlg.showModal();
  C.load(dlg.querySelector(".cf-dossier"), "Opening the file on this film…", () => C.api(`film/${id}/dossier`), (d) => {
    const f = d.film, c = d.context, copy = d.copies[0], people = d.people.filter((p) => p.anchors.length), others = d.people.filter((p) => !p.anchors.length);
    const names = (xs) => xs.map((x) => `<button type="button" class="cf-inline" data-film="${x.id}">${esc(x.t)}</button>${x.r ? ` ${x.r}★` : ""}`).join(", ");
    dlg.querySelector(".cf-dossier").innerHTML = `<header class="cf-dtitle">${C.poster(f)}<div><h2>${esc(f.t)}</h2><p class="muted">${esc(f.y ?? "year unknown")} · ${f.rt || "unknown"} min · ${esc(lang(f.lang))} · ${esc(f.genres.join(", "))}</p>
        <p>${facts(f, esc)}</p>${d.rating ? `<p>You rated it ${d.rating}★.</p>` : ""}</div></header>
      <h3>People you already love</h3>${people.length ? `<ul class="cf-plain">${people.map((p) => `<li><b>${esc(p.name)}</b> <span class="muted">${esc(p.role)}</span><div class="small">${names(p.anchors)}</div></li>`).join("")}</ul>` : `<p class="muted">Nobody on this crew made a film you rated 4.5★ or higher.</p>`}
      ${others.length ? `<h3>Also behind the camera</h3><p class="small">${others.map((p) => `${esc(p.name)} <span class="muted">(${esc(p.role)}${p.rated ? `, ${p.rated} rated, average ${p.mean.toFixed(1)}★` : ""})</span>`).join(", ")}</p>` : ""}
      ${d.missing_roles.length ? `<p class="small muted">Not in local catalog: ${esc(list(d.missing_roles))}.</p>` : ""}
      <h3>${esc(c.year ?? "Its year")}</h3><p class="small">${c.yours.length ? `Your favorites from that year: ${names(c.yours)}. ` : ""}${c.widely_seen.length ? `Widely seen that year: ${names(c.widely_seen)}.` : ""}</p>
      <h3>Your copy</h3>${copy ? `<p class="small">${esc(copy.file)} · ${copy.gb} GB</p>${copy.rooms.map((r) => `<p><b>${esc(r.name)}: ${r.grade === "unverified" ? "not measured yet" : `grade ${r.grade}`}</b></p><ul class="cf-plain small">${r.findings.map((x) => `<li>${esc(x.text)}</li>`).join("")}</ul>`).join("")}` : `<p class="muted">Not in your library. ${C.host.plexBtn(f.id, f.t, f.y)}</p>`}
      <p class="small muted">Original aspect ratio: ${esc(d.original_ratio)}. ${esc(d.left_out)}</p>`;
  });
}
