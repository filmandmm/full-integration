/* Craft Studio: the page's frame. app.js imports this the first time the tab is opened and calls mount(); each part of
   the page is its own module. One root element lives as long as the app does, so a redraw never loses what you typed. */
import * as program from "./craft-program.js";
import * as audit from "./craft-audit.js";
import * as forensics from "./craft-forensics.js";

const TABS = [
  ["tonight", "Tonight", program.tonight],
  ["bills", "Double bills", program.bills],
  ["chains", "Craft chains", program.chains],
  ["files", "Picture & sound", audit.files],
  ["looks", "Second looks", forensics.looks],
  ["people", "Chemistry", forensics.people],
  ["drift", "Taste over time", forensics.drift],
  ["debrief", "Debrief", forensics.debrief],
];
const KEY = "cinema.craft.tab";
let root = null, C = null, now = "tonight";

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, body) {
  const init = body
    ? { method: "POST", headers: { "Content-Type": "application/json", ...C.host.tokenHeader() }, body: JSON.stringify(body) }
    : { cache: "no-store", headers: C.host.tokenHeader() };
  let r;
  try { r = await fetch("api/craft/" + path, init); } catch { throw new Error("Can't reach your PC"); }
  let d = {};
  try { d = await r.json(); } catch { /* not JSON: the status says enough */ }
  if (!r.ok) throw Object.assign(new Error(d.error || `Your PC answered ${r.status}`), { status: r.status, data: d });
  return d;
}

/* Loads into ``el``; an answer that comes back after a newer request, or after the tab was left, is dropped. */
async function load(el, text, get, draw) {
  const mine = (el._ask = (el._ask || 0) + 1);
  el.setAttribute("aria-busy", "true");
  el.innerHTML = `<p class="muted cf-wait">${esc(text)}</p>`;
  try {
    const d = await get();
    if (el._ask === mine) draw(d);
  } catch (e) {
    if (el._ask === mine) el.innerHTML = `<p class="cf-problem" role="alert">${esc(e.message)}</p>`;
  } finally {
    if (el._ask === mine) el.removeAttribute("aria-busy");
  }
}

const poster = (f) => f.p
  ? `<img class="cf-poster" src="https://image.tmdb.org/t/p/w185${esc(f.p)}" alt="" loading="lazy" decoding="async">`
  : `<div class="cf-poster cf-noposter" aria-hidden="true">${esc((f.t || "?")[0])}</div>`;

/* A search box over the local catalogue. ``pick(film)`` gets {id, t, y, seen}, or null when cleared. */
function picker(el, label, pick) {
  const id = "cf" + Math.random().toString(36).slice(2, 9);
  el.innerHTML = `<label class="cf-label" for="${id}">${esc(label)}</label><input id="${id}" type="search" autocomplete="off" placeholder="Type a film title"><div class="cf-hits" role="listbox" aria-label="${esc(label)}: matches"></div>`;
  const box = el.querySelector("input"), hits = el.querySelector(".cf-hits");
  let timer = 0, asked = 0;
  box.addEventListener("input", () => {
    clearTimeout(timer);
    pick(null);
    const mine = ++asked, q = box.value.trim();
    if (q.length < 2) { hits.innerHTML = ""; return; }
    timer = setTimeout(async () => {
      try {
        const d = await api("find?q=" + encodeURIComponent(q));
        if (mine !== asked) return;
        hits.innerHTML = d.results.map((f, i) => `<button type="button" role="option" data-hit="${i}">${esc(f.t)} <span class="muted">${esc(f.y ?? "")}${f.seen ? " · seen" : ""}</span></button>`).join("") || `<p class="muted small">No film by that name in the local catalog.</p>`;
        hits._films = d.results;
      } catch (e) { if (mine === asked) hits.innerHTML = `<p class="cf-problem">${esc(e.message)}</p>`; }
    }, 200);
  });
  const set = (f) => { asked++; clearTimeout(timer); box.value = f ? `${f.t}${f.y ? ` (${f.y})` : ""}` : ""; hits.innerHTML = ""; pick(f); };
  hits.addEventListener("click", (e) => { const b = e.target.closest("[data-hit]"); if (b) set(hits._films[Number(b.dataset.hit)]); });
  return { set };
}

function show(tab) {
  const t = TABS.find((x) => x[0] === tab) || TABS[0];
  now = t[0];
  try { localStorage.setItem(KEY, now); } catch { /* private window */ }
  root.querySelectorAll("[data-cftab]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.cftab === now)));
  const old = root.querySelector(".cf-body"), body = document.createElement("div");
  body.className = "cf-body";
  body.dataset.view = now;
  old.replaceWith(body);
  t[2](body, C);
}

function build(host) {
  root = document.createElement("section");
  root.id = "craft";
  root.innerHTML = `<div class="cf-top"><h1>Craft Studio</h1><p class="muted">Double bills and chains built from film credits, how your files play in your rooms, and what your ratings say about the people behind the camera.</p>
    <div class="seg" role="group" aria-label="Craft Studio sections">${TABS.map(([k, l]) => `<button type="button" data-cftab="${k}">${l}</button>`).join("")}</div></div>
    <div class="cf-body"></div><dialog class="cf-dialog" aria-label="Before you watch"></dialog>`;
  C = { host, api, load, esc, poster, picker, root, show, dossier: (id) => program.dossier(root.querySelector("dialog"), C, id) };
  root.addEventListener("click", (e) => {
    const b = e.target.closest("[data-cftab],[data-cfdossier]");
    if (!b) return;
    if (b.dataset.cftab) show(b.dataset.cftab);
    else C.dossier(Number(b.dataset.cfdossier));
  });
  try { now = localStorage.getItem(KEY) || now; } catch { /* private window */ }
}

export function mount(place, host) {
  const first = !root;
  if (first) build(host);
  C.host = host;
  place.replaceChildren(root);
  if (first) show(now);
}
