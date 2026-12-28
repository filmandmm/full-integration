/* Cinematic intelligence: mobile app (no build step, no dependencies).
   Data: data/bundle.json from your server (or window.__BUNDLE__ in the single-file build).
   Every film anywhere opens one sheet where you can log it, rate it, mark a rewatch and write about it. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const h = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (x, d = 2) => (x == null || Number.isNaN(x) ? "–" : Number(x).toFixed(d));
  const sgn = (x, d = 2) => (x == null ? "–" : (x > 0 ? "+" : x < 0 ? "−" : "±") + Math.abs(x).toFixed(d));
  const pct = (x) => (x == null ? "–" : Math.round(x * 100) + "%");
  const IMG = "https://image.tmdb.org/t/p/";
  const today = () => new Date().toISOString().slice(0, 10);
  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* storage unavailable */ } },
  };
  const S = {
    b: null, tab: store.get("cinema.tab2", "next"), disc: "hub", fm: store.get("cinema.fm", "directors"), tadj: new Map(), tblock: new Set(), role: "director", taste: "pantheon",
    events: store.get("cinema.events.v1", []), server: false, adj: new Map(), q: "", open: {}, win: "30",
    traitKind: "All", pantheonOnly: false, plex: { cfg: null, by: new Map(), links: {} }, owned: store.get("cinema.owned", false), sse: false, live: [], liveQ: "", fav: store.get("cinema.fav", "chart"), favDir: "top", favMin: 4,
  };

  // ---------------------------------------------------------------- data
  async function load() {
    if (window.__BUNDLE__) return window.__BUNDLE__;
    const r = await fetch("data/bundle.json", { cache: "no-cache", headers: tokenHeader() });
    if (!r.ok) throw new Error(`bundle.json: HTTP ${r.status}`);
    return r.json();
  }
  function tokenHeader() { const t = store.get("cinema.token", ""); return t ? { "X-Cinema-Token": t } : {}; }
  function q8(b64, dims) {
    const bin = atob(b64); const out = new Float32Array(bin.length);
    for (let i = 0; i < bin.length; i++) { let v = bin.charCodeAt(i); if (v > 127) v -= 256; out[i] = v / 127; }
    return { E: out, n: bin.length / dims, dims };
  }
  let DEV = null, RATED = new Map(), POOL = new Map();
  function index() {
    RATED = new Map(S.b.rated.map((r) => [r.id, r]));
    const d = S.b.device;
    if (d) {
      DEV = { d, P: q8(d.pool.E, d.dims), pidx: new Map(d.pool.ids.map((id, i) => [id, i])) };
      d.pool.ids.forEach((id, i) => POOL.set(id, { id, t: d.pool.t[i], y: d.pool.y[i], p: d.pool.p[i], mu: d.pool.mu[i], lo: d.pool.lo[i], hi: d.pool.hi[i] }));
    }
  }
  const dot = (A, i, j, k) => { let s = 0; const a = i * k, b = j * k; for (let t = 0; t < k; t++) s += A[a + t] * A[b + t]; return s; };

  // ---------------------------------------------------------------- your logs (events)
  let LB = { n: -1, m: new Map() };
  function latestBy(types) {
    if (LB.n !== S.events.length) LB = { n: S.events.length, m: new Map() };
    const key = types.join(); let m = LB.m.get(key); if (m) return m;
    m = new Map();
    for (const e of S.events) { if (types.includes(e.type)) m.set(e.tmdb_id, e); if (e.type === "undo") m.delete(e.tmdb_id); }
    LB.m.set(key, m); return m;
  }
  const myRating = (id) => latestBy(["rate"]).get(id)?.rating ?? RATED.get(id)?.r ?? null;
  let EX = { n: -1, s: null };
  function excluded() { if (EX.n !== S.events.length) EX = { n: S.events.length, s: new Set([...latestBy(["rate", "seen", "not_interested"]).keys(), ...S.tblock]) }; return EX.s; }
  function deviceUpdate() {
    S.adj = new Map(); if (!DEV) return;
    const { d, P, pidx } = DEV; const k = d.dims;
    const rated = [...latestBy(["rate"]).values()].filter((e) => pidx.has(e.tmdb_id));
    if (!rated.length) return;
    const idx = rated.map((e) => pidx.get(e.tmdb_id)); const res = rated.map((e, i) => e.rating - d.pool.mu[idx[i]]);
    const { ell, s2, noise } = d.kernel; const kern = (sim) => s2 * Math.exp((sim - 1) / ell); const n = idx.length;
    const K = idx.map((a, i) => idx.map((b, j) => kern(dot(P.E, a, b, k)) + (i === j ? noise : 0)));
    const L = K.map(() => new Array(n).fill(0));
    for (let i = 0; i < n; i++) for (let j = 0; j <= i; j++) { let s = K[i][j]; for (let t = 0; t < j; t++) s -= L[i][t] * L[j][t]; L[i][j] = i === j ? Math.sqrt(Math.max(s, 1e-9)) : s / L[j][j]; }
    const solve = (b) => { const y = b.slice(); for (let i = 0; i < n; i++) { for (let t = 0; t < i; t++) y[i] -= L[i][t] * y[t]; y[i] /= L[i][i]; } for (let i = n - 1; i >= 0; i--) { for (let t = i + 1; t < n; t++) y[i] -= L[t][i] * y[t]; y[i] /= L[i][i]; } return y; };
    const alpha = solve(res);
    for (let c = 0; c < P.n; c++) {
      const kc = idx.map((j) => kern(dot(P.E, c, j, k))); let delta = 0; for (let t = 0; t < n; t++) delta += kc[t] * alpha[t];
      if (Math.abs(delta) < 0.02) continue;
      const v = solve(kc); let red = 0; for (let t = 0; t < n; t++) red += kc[t] * v[t];
      const sig = d.pool.sig[c]; const scale = Math.sqrt(Math.max(sig * sig - red, 0.35 * sig * sig)) / sig;
      const mu = Math.min(5, Math.max(0.5, d.pool.mu[c] + delta));
      S.adj.set(d.pool.ids[c], { mu, lo: Math.max(0.5, mu - (d.pool.mu[c] - d.pool.lo[c]) * scale), hi: Math.min(5, mu + (d.pool.hi[c] - d.pool.mu[c]) * scale), delta });
    }
  }
  function pred(it) {
    const a = S.adj.get(it.id); const p = a ? { mu: a.mu, lo: a.lo, hi: a.hi, upd: a.delta } : { mu: it.mu, lo: it.lo, hi: it.hi };
    const t = S.tadj.get(it.id);
    // A genre response can cover films outside the device pool. Use one preference total.
    const preference = it.preference ?? t?.[0] ?? 0;
    p.order = p.mu == null ? null : p.mu + preference;
    p.rules = it.preferenceReasons ?? t?.[1];
    return p;
  }
  function addEvent(e) { e.ts = new Date().toISOString(); S.events.push(e); store.set("cinema.events.v1", S.events); deviceUpdate(); pushEvents().then(() => { if (e.type === "rate" || e.type === "seen") { S.nx = null; window.CinemaBlindspots?.invalidate?.(); } }); saveCloud(e); render(); }
  async function pushEvents() {
    if (!S.server) return; const unsent = S.events.filter((e) => !e.sent); if (!unsent.length) return;
    try { const r = await fetch("api/feedback", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ events: unsent }) });
      if (r.ok) { unsent.forEach((e) => (e.sent = true)); store.set("cinema.events.v1", S.events); } } catch { /* kept for later */ }
  }
  async function detectServer() {
    if (window.__BUNDLE__) return;
    try { const r = await fetch("api/status", { cache: "no-store", headers: tokenHeader() }); S.server = r.ok && (await r.json()).server === true; } catch { S.server = false; }
    if (S.server) { watchVersion(); pushEvents(); refreshPlex().then(render); loadTaste().then(() => S.b && render()); }
  }
  // a page left open keeps its old code after the app is updated: notice the new files and reload, on the same tab
  const webVersion = async () => {
    const v = await Promise.all(["app.js", "blindspots.js", "styles.css", ...["craft.js", "craft-program.js", "craft-audit.js", "craft-forensics.js", "craft.css"].map((f) => "modules/" + f)].map(async (u) => { const r = await fetch(u, { method: "HEAD", cache: "no-store" }); return r.ok ? r.headers.get("Last-Modified") : null; }));
    return v.every(Boolean) ? v.join("|") : null;
  };
  let webSeen = null, webTimer = null;
  async function checkVersion() {
    let v = null; try { v = await webVersion(); } catch { /* PC unreachable: ask again later */ }
    if (!v) return;
    if (!webSeen) { webSeen = v; return; }
    const busy = document.querySelector(".sheet") || document.activeElement?.matches?.("input,textarea,select");
    if (v !== webSeen && !busy) location.reload();   // busy: the next check does it
  }
  function watchVersion() {
    if (webTimer) return;
    webTimer = setInterval(checkVersion, 60000); checkVersion();
    document.addEventListener("visibilitychange", () => { if (!document.hidden) checkVersion(); });
  }
  // private cloud store when running as a claude.ai artifact (owner-only)
  const EF = ["type", "tmdb_id", "media_type", "rating", "reason", "ts", "title", "note", "rewatch", "date", "year"];
  async function saveCloud(e) {
    if (!S.db) return; const body = {}; for (const k of EF) if (e[k] != null) body[k] = e[k];
    try { await S.db.collection("feedback").doc(String(e.tmdb_id)).set(body); S.cloud = "saved"; } catch (err) { S.cloud = err?.code === "quota_exceeded" ? "full" : "error"; }
  }
  async function connectCloud() {
    if (!window.__BUNDLE__ || !window.claude?.use) return;
    const db = await window.claude.use("db"); if (!db) { S.cloud = "off"; return; }
    S.db = db; S.cloud = "connecting";
    const timer = setTimeout(() => { if (S.cloud === "connecting") S.cloud = "slow"; }, 10000);
    db.collection("feedback").onSnapshot((snap) => {
      if (!snap.metadata.fromCache) { clearTimeout(timer); if (S.cloud !== "saved") S.cloud = "synced"; }
      const newest = new Map(); for (const e of S.events) { const o = newest.get(e.tmdb_id); if (!o || e.ts > o.ts) newest.set(e.tmdb_id, e); }
      let ch = false; for (const d of snap.docs) { const e = d.data(); if (!e || typeof e.tmdb_id !== "number") continue; const o = newest.get(e.tmdb_id); if (!o || e.ts > o.ts) { S.events.push({ ...e, cloud: true }); ch = true; } }
      if (ch) { store.set("cinema.events.v1", S.events); deviceUpdate(); render(); }
    }, () => { clearTimeout(timer); S.cloud = "error"; });
  }

  // ---------------------------------------------------------------- your rules (set in Profile) applied everywhere
  async function loadTaste() {
    if (!S.server) return;
    try { const r = await fetch("api/taste", { cache: "no-store", headers: tokenHeader() }); if (r.ok) setTaste(await r.json()); } catch { /* offline */ }
  }
  function setTaste(d) {
    S.T = d; S.tadj = new Map(Object.entries(d.adj || {}).map(([k, v]) => [Number(k), v])); S.tblock = new Set(d.blocked || []); EX.n = -1;
  }
  async function tastePost(body, msg) {
    try {
      const r = await fetch("api/taste", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify(body) });
      const d = await r.json(); if (!r.ok) { toast(d.error || "Couldn't save"); return null; }
      setTaste(d); S.nx = null; S.auto = null; if (msg) toast(msg); render(); return d;
    } catch { toast("Can't reach your PC"); return null; }
  }
  const ruleOf = (key) => (S.T?.rules || []).find((r) => r.key.toLowerCase() === String(key).toLowerCase());
  // "more / less of this" switches that can sit inside any row (spans, so they can live inside a button)
  function ruleBtns(key, label) {
    if (!S.server) return "";
    const w = ruleOf(key)?.w || 0;
    const b = (on, next, txt) => `<span class="rb${on ? " on" : ""}" role="button" tabindex="0" data-rule="${h(key)}" data-rl="${h(label)}" data-rw="${next}" aria-pressed="${on}" aria-label="${txt} of ${h(label)}">${txt}</span>`;
    return `<span class="rbs">${b(w > 0, w > 0 ? 0 : 1, w > 1 ? "More ++" : "More")}${b(w < 0, w < 0 ? 0 : -1, w < -2 ? "Never" : w < -1 ? "Less −−" : "Less")}</span>`;
  }
  document.addEventListener("click", (ev) => {
    const el = ev.target.closest("[data-rule],[data-unbad],[data-rmrule],[data-wrule],[data-tastetext],[data-badopen],[data-badsend],[data-blame],[data-tastereset],[data-ex]"); if (!el) return;
    ev.stopPropagation(); ev.preventDefault();
    if (el.dataset.rule) { const w = Number(el.dataset.rw); return tastePost({ rule: { key: el.dataset.rule, label: el.dataset.rl, w } }, w ? `${w > 0 ? "More" : "Less"} ${el.dataset.rl}: lists updated` : `Cleared your rule on ${el.dataset.rl}`); }
    if (el.dataset.unbad) return tastePost({ unbad: Number(el.dataset.unbad) }, "Back in your recommendations");
    if (el.dataset.rmrule) return tastePost({ remove: el.dataset.rmrule }, "Rule removed");
    if (el.dataset.wrule) { const r = (S.T?.rules || []).find((x) => x.id === el.dataset.wrule); if (r) return tastePost({ rule: { key: r.key, label: r.label, why: r.why, w: Number(el.dataset.w) } }); return; }
    if (el.dataset.ex !== undefined) { const ta = $("#tastetext"); if (ta) { ta.value = el.dataset.ex; ta.focus(); } return; }
    if (el.hasAttribute("data-tastetext")) { const t = $("#tastetext")?.value.trim(); if (!t) return toast("Write what you want more or less of");
      return tastePost({ text: t }).then((d) => { if (!d) return; S.lastAdded = d.added || []; toast(d.added?.length ? `Understood ${d.added.length} rule${d.added.length > 1 ? "s" : ""}` : "Saved as a note; I couldn't turn it into a rule"); render(); }); }
    if (el.hasAttribute("data-tastereset")) { if (confirm("Remove all your rules and bad-suggestion flags?")) tastePost({ reset: true }, "Back to the model's own view"); return; }
    if (el.hasAttribute("data-badopen")) return openBlame(el.closest(".sheet"));
    if (el.dataset.blame !== undefined) { el.setAttribute("aria-pressed", el.getAttribute("aria-pressed") === "true" ? "false" : "true"); return; }
    if (el.hasAttribute("data-badsend")) {
      const sh = el.closest(".sheet"); const keys = [...sh.querySelectorAll('[data-blame][aria-pressed="true"]')].map((b) => ({ key: b.dataset.blame, label: b.dataset.bl }));
      const why = $("#badwhy", sh)?.value.trim() || "";
      return tastePost({ bad: { id: Number(sh.dataset.id), title: sh.dataset.title, why, keys } }, keys.length ? `Got it: less ${keys.map((k) => k.label).join(", ")}` : "Removed, and noted why").then(closeSheet);
    }
  }, true);
  document.addEventListener("keydown", (ev) => { if ((ev.key === "Enter" || ev.key === " ") && ev.target.matches?.("span.rb")) { ev.preventDefault(); ev.target.click(); } });
  async function openBlame(sh) {
    const box = $("#badbox", sh); if (!box) return; box.hidden = false; box.innerHTML = `<p class="small muted">Loading…</p>`;
    let opts = [];
    try { opts = (await (await fetch("api/taste/blame?id=" + sh.dataset.id, { headers: tokenHeader() })).json()).options || []; } catch { /* offline */ }
    box.innerHTML = `<span class="small"><b>What made it a bad pick?</b> Tap anything to blame. Each becomes a "less of this" rule you can change in Profile.</span>
      <div class="chips">${opts.map((o) => `<button class="chip" data-blame="${h(o.key)}" data-bl="${h(o.label)}" aria-pressed="false" style="border:0">${h(o.label)} <span class="muted">${h(o.kind)}</span></button>`).join("")}</div>
      <label>Why, in your words (optional)<textarea id="badwhy" placeholder="e.g. too cold and procedural, I want more feeling"></textarea></label>
      <button class="btn primary" data-badsend>Remove it and learn</button>`;
  }

  // ---------------------------------------------------------------- components
  const hue = (id) => (id * 47) % 360;
  function poster(f, w = 56, size) {
    size = size || (w <= 64 ? "w92" : w <= 110 ? "w154" : "w342");
    const bg = `linear-gradient(160deg, hsl(${hue(f.id)} 28% 30%), hsl(${(hue(f.id) + 40) % 360} 35% 14%))`;
    const src = f.p ? (S.b.posters?.[f.p] || (window.__BUNDLE__ ? "" : IMG + size + f.p)) : "";
    return `<div class="poster" style="width:${w ? w + "px" : "100%"};background:${bg}"><div class="tc">${h(f.t)}</div>${src ? `<img loading="lazy" decoding="async" alt="" src="${h(src)}" onerror="this.remove()">` : ""}</div>`;
  }
  function strip(lo, hi, mu, actual) {
    const x = (v) => 4 + ((v - 0.5) / 4.5) * 192; let t = "";
    for (let v = 0.5; v <= 5.001; v += 0.5) t += `<line class="tick" x1="${x(v)}" x2="${x(v)}" y1="${v % 1 ? 8 : 6}" y2="12"/>`;
    return `<svg class="strip" viewBox="0 0 200 18" preserveAspectRatio="none" role="img" aria-label="80% range ${fmt(lo, 1)} to ${fmt(hi, 1)}"><line class="axis" x1="4" x2="196" y1="10" y2="10"/>${t}
      ${lo != null ? `<rect class="band" x="${x(lo)}" y="5" width="${Math.max(2, x(hi) - x(lo))}" height="10" rx="2"/>` : ""}${mu != null ? `<circle class="dot" cx="${x(mu)}" cy="10" r="4"/>` : ""}${actual != null ? `<rect class="actual" x="${x(actual) - 1.5}" y="2" width="3" height="14"/>` : ""}</svg>`;
  }
  const tierName = { T0: "Yours", T1: "Fact", T2: "Crowd", T2d: "Crowd-derived", T3: "Inferred" };
  const tier = (t) => `<span class="tier ${h(t)}">${h(tierName[t] || t)}</span>`;
  function mini(f, extra = "") {
    const r = myRating(f.id);
    return `<button class="mini" data-film="${f.id}">${poster(f, 84)}<span class="t">${h(f.t)}</span>${f.r != null || r != null ? `<span class="r">${fmt(r ?? f.r, 1)}★</span>` : ""}${extra}</button>`;
  }
  const reel = (list, extra) => `<div class="reel">${list.map((f) => mini(f, extra ? extra(f) : "")).join("")}</div>`;
  function pick(it, opts = {}) {
    const p = pred(it); const reasons = it.reasons || (it.explain?.for || []).slice(0, 2).map((r) => r.label);
    const prob = opts.p3 && it.p3 != null ? ` · ${pct(it.p3)} ≥3★` : "";
    return `<button class="pick" data-film="${it.id}">${poster(it, 64)}<div style="min-width:0"><div class="top"><b>${h(it.t)} <span class="muted">${h(it.y)}</span></b><span class="num">${fmt(p.mu, 1)}★</span></div>
      <div class="sub small muted">${h((it.dir || [])[0] || S.b.films[it.id]?.crew?.director?.[0] || "")}${it.pantheon ? ` <span class="star">★ pantheon</span>` : ""}${prob}${p.upd ? ` · <span class="updated">${sgn(p.upd, 1)} on phone</span>` : ""} ${plexBtn(it.id, it.t, it.y)}</div>
      ${strip(p.lo, p.hi, p.mu)}<ul class="why-list">${reasons.slice(0, 4).map((r) => `<li>${h(r)}</li>`).join("")}${(p.rules || []).map((r) => `<li class="rule">${h(r)}</li>`).join("")}</ul></div></button>`;
  }
  const pickList = (items, opts) => `<div class="plain">${items.filter((it) => !excluded().has(it.id)).map((it) => pick(it, opts)).join("") || `<div class="empty">Nothing left here. Retrain to refresh.</div>`}</div>`;
  // ---------------------------------------------------------------- Add to Plex
  const PLEX_ACTIVE = new Set(["queued", "looking", "adding", "torbox", "downloading", "scanning"]);
  // "Pause all downloads" is on: these steps wait. TorBox carries on with films it already has, and Plex with its scan
  const onHold = (j) => !!S.plex.pausedAll && ["queued", "looking", "adding", "downloading"].includes(j.status);
  function plexLabel(j) {
    if (!j) return "＋ Plex";
    const p = Math.round((j.progress || 0) * 100);
    if (onHold(j)) return p ? `On hold ${p}%` : "On hold";
    return ({ queued: "Queued…", looking: "Finding release…", adding: "Sending to TorBox…", torbox: `TorBox ${p}%`,
      downloading: `To Plex ${p}%`, scanning: "Plex scanning…", done: "In Plex ✓", in_plex: "In Plex ✓",
      failed: "Failed · retry", cancelled: "＋ Plex", paused: "Paused", asking: "Big file: choose" })[j.status] || "＋ Plex";
  }
  // Plex Web deep link from the server's machineIdentifier and the film's ratingKey (opens the Plex app on a phone)
  function plexUrl(id) {
    const L = S.plex.links || {}; const rk = L.keys?.[String(id)];
    return L.machine && rk ? `https://app.plex.tv/desktop/#!/server/${encodeURIComponent(L.machine)}/details?key=${encodeURIComponent("/library/metadata/" + rk)}` : "";
  }
  const plexPlay = (id) => plexUrl(id) ? `<span class="plexbtn plexplay" role="link" tabindex="0" data-plexopen="${id}" aria-label="Open in Plex">▶ Plex</span>` : "";
  function plexBtn(id, t, y) {
    if (!S.server) return "";
    const j = S.plex.by.get(id); const st = j ? j.status : "none";
    if (S.plex.lib?.has(id) && !(j && PLEX_ACTIVE.has(j.status))) return `<span class="plexbtn inlib" data-st="in_plex" title="Already in your Plex">In Plex ✓</span>${plexPlay(id)}`;
    return `<span class="plexbtn" role="button" tabindex="0" data-plex="${id}" data-pt="${h(t)}" data-py="${h(y || "")}" data-st="${h(st)}" aria-label="Add ${h(t)} to Plex">${h(plexLabel(j))}</span>`;
  }
  // over 50 GB: never fetched without asking
  function sizeAsk(j) {
    if (!j || j.status !== "asking" || !j.ask) return "";
    const { big, small } = j.ask, d = (c) => `${c.gb} GB ${c.res === 2160 ? "4K" : c.res ? c.res + "p" : ""}${c.hdr ? " HDR" : ", no HDR"}`;
    return `<div class="stack sizeask"><div class="small">The best copy is a big file. Which do you want?</div><div class="row"><button class="btn primary" data-sizebig="${h(j.id)}">${h(d(big))}</button>${small ? `<button class="btn" data-sizesmall="${h(j.id)}">${h(d(small))}</button>` : ""}<button class="btn ghost" data-plexcancel="${h(j.id)}">Skip it</button></div></div>`;
  }
  function plexPanel(id, t, y) {
    if (!S.server) return "";
    const cfg = S.plex.cfg; const j = S.plex.by.get(id);
    const ch = j?.chosen; const busy = j && PLEX_ACTIVE.has(j.status);
    const setup = cfg && !cfg.ready ? `<p class="small muted" style="margin:0">Not set up yet: add ${h(cfg.missing.join(", "))} to <span class="mono">.env</span> on your PC (see docs/ADD_TO_PLEX.md).</p>` : "";
    if (j?.status === "asking") return `<div class="panel stack plexpanel" data-plexpanel="${id}"><span class="eyebrow">Plex</span>${sizeAsk(j)}<div data-plexlist></div></div>`;
    return `<div class="panel stack plexpanel" data-plexpanel="${id}"><span class="eyebrow">Plex</span>
      <div class="row">${busy ? `<button class="btn" data-plexcancel="${h(j.id)}">Stop</button>` : `<button class="btn primary" data-plex="${id}" data-pt="${h(t)}" data-py="${h(y || "")}">${j && (j.status === "done" || j.status === "in_plex") ? "In Plex ✓" : "Add to Plex"}</button>`}
      <button class="btn ghost" data-plexrel="${id}">Choose release</button>${plexUrl(id) ? `<a class="btn" href="${h(plexUrl(id))}" target="_blank" rel="noopener">▶ Play in Plex</a>` : ""}</div>
      ${j?.media_warn ? `<div class="small bad">${h(j.media_warn)}</div>` : ""}${j?.sound_warn ? `<div class="small bad">Check the sound: ${h(j.sound_warn)}</div>` : ""}
      ${j ? `<div class="small"><b>${h(plexLabel(j))}</b>${j.error ? ` · <span class="bad">${h(j.error)}</span>` : ""}</div>${j.progress != null && busy ? `<div class="plexbar"><i style="width:${Math.round((j.progress || 0) * 100)}%"></i></div>` : ""}` : ""}
      ${ch ? `<div class="small muted mono" style="word-break:break-all">${h(ch.title)}${ch.size ? " · " + (ch.size / 1e9).toFixed(1) + " GB" : ""}${ch.source ? " · " + h(ch.source) : ""}</div>` : ""}
      ${j?.log?.length ? `<details class="small muted"><summary>Log</summary><pre class="mono" style="white-space:pre-wrap;margin:4px 0 0">${h(j.log.slice(-12).join("\n"))}</pre></details>` : ""}
      ${setup}<div data-plexlist></div></div>`;
  }
  let plexTimer = null, plexSig = "";
  async function refreshPlex() {
    clearTimeout(plexTimer);
    if (!S.server) return;
    try {
      const r = await fetch("api/plex/status", { cache: "no-store", headers: tokenHeader() });
      if (r.ok) {
        const d = await r.json(); S.plex.cfg = d.config; S.plex.pausedAll = d.paused_all || 0; S.plex.home = d.home || null; S.plex.slots = d.torbox_slots || null; S.plex.storage = d.storage || null; S.plex.throughput = d.throughput || null;
        const bad = Object.keys(d.startup_problems || {}); if (bad.length && !S.startupWarned) { S.startupWarned = true; toast(`Not running on the PC: ${bad.join(", ")} (see data/logs/app.log)`); } if (d.library) S.plex.lib = new Set(d.library); if (d.plex_links) S.plex.links = d.plex_links;
        // a status answer that left before a live update arrived must not put the older state back
        const fresher = (j) => { const o = S.plex.by.get(j.tmdb); return o && o.id === j.id && (o.updated || 0) > (j.updated || 0) ? { ...j, ...o } : j; };
        const jobs = d.jobs.map(fresher);
        const by = new Map(); for (const j of jobs.slice().reverse()) by.set(j.tmdb, j); S.plex.by = by; S.plex.all = jobs;
        const sig = JSON.stringify([S.plex.pausedAll, S.plex.slots, S.plex.storage, S.plex.throughput, S.plex.home && [S.plex.home.up, S.plex.home.checked, S.plex.home.workers, S.plex.home.error, S.plex.home.seeding, S.plex.home.downloading, S.plex.home.owed, S.plex.home.uploaded, S.plex.home.upspeed, S.plex.home.broken, S.plex.home.unpaid, S.plex.home.legacy_audit_count, S.plex.home.legacy_ack_count, S.plex.home.paused, S.plex.home.recoveries, S.plex.home.torrents, S.plex.home.downloads], jobs.map((j) => [j.id, j.status, j.progress, j.live_msg || "", (j.log || []).length])]);
        if (sig !== plexSig) { plexSig = sig; paintPlex(); if (S.tab === "downloads") render(); }
        const n = jobs.filter((j) => PLEX_ACTIVE.has(j.status) || j.status === "asking").length, b = document.querySelector('.labbtn[data-tab="downloads"] span'); if (b) b.textContent = n ? `Downloads ${n}` : "Downloads";
      }
    } catch { /* PC unreachable: try again later */ }
    const active = [...S.plex.by.values()].some((j) => PLEX_ACTIVE.has(j.status));
    plexTimer = setTimeout(refreshPlex, active && !S.sse ? 3000 : 30000);   // live feed open: polling is only a safety net
    connectEvents();
  }
  // ---- live job updates (Server-Sent Events); if the feed drops, the 3-second polling above takes over again
  let es = null, esFull = null;
  function connectEvents() {
    if (es || !window.EventSource || !S.server) return;
    const tok = store.get("cinema.token", "");
    es = new EventSource("api/plex/events" + (tok ? "?token=" + encodeURIComponent(tok) : ""));
    es.addEventListener("hello", () => { S.sse = true; });
    es.addEventListener("hold", () => refreshPlex());          // paused or resumed from another device
    es.addEventListener("job", (e) => {
      let d; try { d = JSON.parse(e.data).job; } catch { return; }
      if (!d || d.tmdb == null) return;
      const old = S.plex.by.get(d.tmdb); const j = { ...(old && old.id === d.id ? old : {}), ...d };
      if (d.msg) j.log = [...(j.log || []), d.msg].slice(-40);
      S.plex.by.set(d.tmdb, j);
      const all = S.plex.all || []; const k = all.findIndex((x) => x.id === d.id); if (k >= 0) all[k] = j; else S.plex.all = [j, ...all];
      paintPlex();
      if (S.tab === "downloads") render();
      if (!old || old.status !== d.status) { clearTimeout(esFull); esFull = setTimeout(refreshPlex, 800); }   // counts, library, links
    });
    es.onerror = () => { S.sse = false; if (es && es.readyState === 2) { es = null; setTimeout(connectEvents, 5000); } clearTimeout(plexTimer); plexTimer = setTimeout(refreshPlex, 3000); };
  }
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest("[data-plexopen]"); if (!t) return;
    ev.preventDefault(); ev.stopPropagation();
    const u = plexUrl(Number(t.dataset.plexopen)); if (u) window.open(u, "_blank", "noopener");
  }, true);
  function paintPlex() {
    document.querySelectorAll("span.plexbtn[data-plex]").forEach((el) => {
      const j = S.plex.by.get(Number(el.dataset.plex)); el.textContent = plexLabel(j); el.dataset.st = j ? j.status : "none"; });
    const pp = document.querySelector("[data-plexpanel]");
    if (pp) { const sh = pp.closest(".sheet"); const keep = pp.querySelector("[data-plexlist]")?.innerHTML || "";
      pp.outerHTML = plexPanel(Number(pp.dataset.plexpanel), sh?.dataset.title, sh?.dataset.year);
      const np = document.querySelector("[data-plexpanel] [data-plexlist]"); if (np) np.innerHTML = keep; }
  }
  async function plexAdd(id, t, y, hash) {
    const j = S.plex.by.get(id);
    if (j && (j.status === "done" || j.status === "in_plex") && !hash) return toast("Already in Plex");
    if (j && PLEX_ACTIVE.has(j.status)) return toast("Already on its way");
    if (j && j.status === "asking" && !hash) return go("downloads");
    try {
      const r = await fetch("api/plex/add", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ tmdb_id: id, title: t, year: y, hash, seen_ok: true }) });
      const d = await r.json();
      if (!r.ok) return toast(d.error || "Couldn't start");
      S.plex.by.set(id, d); paintPlex(); toast(S.plex.pausedAll ? `${t} is in line. All downloads are paused, so it starts when you resume` : `Adding ${t} to Plex`); refreshPlex();
    } catch { toast("Couldn't reach your PC"); }
  }
  async function plexReleases(id) {
    const box = document.querySelector("[data-plexpanel] [data-plexlist]"); if (!box) return;
    box.innerHTML = `<p class="small muted">Searching every source…</p>`;
    try {
      const r = await fetch("api/plex/releases?tmdb=" + id, { headers: tokenHeader() }); const d = await r.json();
      if (!r.ok) { box.innerHTML = `<p class="small bad">${h(d.error || "Search failed")}</p>`; return; }
      const errs = Object.entries(d.sources || {}).filter(([, v]) => v.error).map(([k]) => k);
      box.innerHTML = (d.releases.length ? d.releases.map((c, i) => `<div class="relrow"><div style="min-width:0"><div class="mono small" style="word-break:break-all">${i === 0 ? "★ " : ""}${h(c.title)}</div>
        <div class="small muted">${c.size ? (c.size / 1e9).toFixed(1) + " GB · " : ""}${c.seeders != null ? c.seeders + " seeders · " : ""}${c.cached ? "instant on TorBox · " : ""}${h(c.source)} · score ${Math.round(c.score)}</div></div>
        <button class="chip" data-plexpick="${h(c.hash || "")}" ${c.hash ? "" : "disabled"} style="border:0">Use</button></div>`).join("") : `<p class="small muted">No usable release found.</p>`)
        + (errs.length ? `<p class="small muted">Couldn't reach: ${h(errs.join(", "))}</p>` : "");
    } catch { box.innerHTML = `<p class="small bad">Couldn't reach your PC</p>`; }
  }
  function toast(msg) { const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.append(t); setTimeout(() => t.remove(), 2600); }
  const seg = (name, opts, cur) => `<div class="seg" role="group">${opts.map(([k, l]) => `<button data-${name}="${k}" aria-pressed="${cur === k}">${l}</button>`).join("")}</div>`;

  // charts (theme tokens, to scale)
  function effectChart(effects, w = 340) {
    if (!effects.length) return `<p class="muted small">Nothing strong enough to show.</p>`;
    const rowH = 30, lw = 150, pad = 8, H = effects.length * rowH + 24; const ext = Math.max(0.3, ...effects.map((e) => Math.max(Math.abs(e.ci[0]), Math.abs(e.ci[1]))));
    const x = (v) => lw + pad + ((v + ext) / (2 * ext)) * (w - lw - pad * 2);
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="Effects with 90% intervals"><line class="zero" x1="${x(0)}" x2="${x(0)}" y1="0" y2="${H - 18}"/>`;
    [-ext, ext].forEach((v) => (s += `<text x="${x(v)}" y="${H - 4}" text-anchor="${v < 0 ? "start" : "end"}">${sgn(v, 2)}★</text>`));
    effects.forEach((e, i) => { const y = i * rowH + 6, cy = y + 9; const lab = e.label.length > 24 ? e.label.slice(0, 23) + "…" : e.label;
      s += `<text class="lab" x="0" y="${cy + 4}">${h(lab)}</text><rect class="${e.effect >= 0 ? "pos" : "neg"}" x="${x(Math.min(0, e.effect))}" y="${y + 3}" width="${Math.max(1, Math.abs(x(e.effect) - x(0)))}" height="12" rx="2" opacity="${e.status === "robust" ? 1 : 0.45}"/>`;
      s += `<line class="ci" x1="${x(e.ci[0])}" x2="${x(e.ci[1])}" y1="${cy}" y2="${cy}"/>`; });
    return s + "</svg>";
  }
  function lineChart(rows, w = 340, H = 170) {
    if (rows.length < 2) return ""; const vals = rows.flatMap((r) => [r.raw, r.adjusted]);
    const lo = Math.floor((Math.min(...vals) - 0.1) * 4) / 4, hi = Math.ceil((Math.max(...vals) + 0.1) * 4) / 4; const L = 34, R = 8, T = 8, B = 28;
    const x = (i) => L + (i / (rows.length - 1)) * (w - L - R), y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="Average rating over time">`;
    for (let v = lo; v <= hi + 1e-9; v += 0.25) s += `<line class="grid" x1="${L}" x2="${w - R}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v.toFixed(2)}</text>`;
    const path = (k) => rows.map((r, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(r[k]).toFixed(1)}`).join("");
    s += `<path class="line-b" d="${path("adjusted")}"/><path class="line-a" d="${path("raw")}"/>`; const st = Math.ceil(rows.length / 6);
    rows.forEach((r, i) => { if (i % st === 0 || i === rows.length - 1) s += `<text x="${x(i)}" y="${H - 8}" text-anchor="middle">${h(r.q)}</text>`; });
    return s + "</svg>";
  }
  function scatter(rows, w = 340, H = 300) {
    const L = 30, R = 8, T = 8, B = 28; const x = (v) => L + ((v - 0.5) / 4.5) * (w - L - R), y = (v) => T + (1 - (v - 0.5) / 4.5) * (H - T - B);
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="Predicted versus actual">`;
    for (let v = 1; v <= 5; v++) s += `<line class="grid" x1="${x(v)}" x2="${x(v)}" y1="${T}" y2="${H - B}"/><line class="grid" x1="${L}" x2="${w - R}" y1="${y(v)}" y2="${y(v)}"/><text x="${x(v)}" y="${H - 10}" text-anchor="middle">${v}</text><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v}</text>`;
    s += `<line class="ref" x1="${x(0.5)}" y1="${y(0.5)}" x2="${x(5)}" y2="${y(5)}"/>`;
    rows.forEach((r, i) => (s += `<circle class="pt" cx="${x(r.pred)}" cy="${y(r.actual + ((i * 37) % 11 - 5) * 0.012)}" r="2.4"/>`));
    return s + `<text x="${(L + w - R) / 2}" y="${H}" text-anchor="middle">predicted ★</text></svg>`;
  }
  function hbars(rows, fmtv = (v) => fmt(v, 2)) {
    if (!rows.length) return ""; const w = 340, rowH = 26, lw = 170, H = rows.length * rowH + 4, mx = Math.max(...rows.map((r) => Math.abs(r.v))) || 1;
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="Bar chart">`;
    rows.forEach((r, i) => { const y = i * rowH + 2, bw = (Math.abs(r.v) / mx) * (w - lw - 60); s += `<text class="lab" x="0" y="${y + 15}">${h(String(r.k).slice(0, 26))}</text><rect class="${r.hi ? "barhi" : "barfill"}" x="${lw}" y="${y + 5}" width="${Math.max(1, bw)}" height="12" rx="2"/><text x="${lw + bw + 6}" y="${y + 15}">${fmtv(r.v)}</text>`; });
    return s + "</svg>";
  }
  function histogram(vals, w = 340, H = 120) {
    const bins = Array.from({ length: 10 }, (_, i) => 0.5 + i * 0.5), c = bins.map((b) => vals.filter((v) => Math.abs(v - b) < 0.01).length), mx = Math.max(...c), bw = (w - 8) / 10;
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="Your rating distribution">`;
    c.forEach((n, i) => { const bh = (n / mx) * (H - 32); s += `<rect class="${bins[i] >= 4 ? "barhi" : "barfill"}" x="${4 + i * bw + 2}" y="${H - 18 - bh}" width="${bw - 4}" height="${bh}" rx="2"/><text x="${4 + i * bw + bw / 2}" y="${H - 4}" text-anchor="middle">${bins[i] % 1 ? "½" : bins[i]}</text><text x="${4 + i * bw + bw / 2}" y="${H - 21 - bh}" text-anchor="middle">${n}</text>`; });
    return s + "</svg>";
  }

  // ---------------------------------------------------------------- NEXT (home): streak + lanes + recent films
  const V = {};
  // ---- "after your last watch": server picks from Letterboxd RSS / Plex history / your logs / your own input
  const ownedQ = (sep = "?") => (S.owned ? sep + "owned=1" : "");
  const ownedPill = () => S.server ? `<button class="pill owned ${S.owned ? "on" : ""}" data-owned aria-pressed="${S.owned}" title="Only films already in your Plex that you haven't watched">In My Plex (Unwatched)</button>` : "";
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest("[data-owned]"); if (!t) return;
    ev.preventDefault(); ev.stopPropagation();
    S.owned = !S.owned; store.set("cinema.owned", S.owned);
    S.nx = null; S.dx = null; S.fx = null;
    if (S.gone?.g) loadGenre(S.gone.g); else render();
  }, true);
  async function loadNext(refresh) {
    if (!S.server) return;
    try { const r = await fetch("api/next" + (refresh ? "?refresh=1" + ownedQ("&") : ownedQ()), { cache: "no-store", headers: tokenHeader() }); S.nx = r.ok ? await r.json() : { error: (await r.json()).error }; }
    catch { S.nx = { error: "Can't reach your PC" }; }
    if (S.tab === "next") render();
  }
  async function setLast(body) {
    try { const r = await fetch("api/next/last", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify(body) }); S.nx = await r.json(); }
    catch { toast("Can't reach your PC"); }
    S.lastQ = ""; S.lastRes = []; render();
  }
  let lastTimer = null;
  function lastSearch() {
    clearTimeout(lastTimer); const q = S.lastQ;
    if (!q || q.length < 2) { S.lastRes = []; return; }
    lastTimer = setTimeout(async () => { try { const d = await (await fetch("api/search?q=" + encodeURIComponent(q), { headers: tokenHeader() })).json(); if (S.lastQ === q) { S.lastRes = d.results || []; paintLastRes(); } } catch { /* offline */ } }, 300);
  }
  function paintLastRes() {
    const box = $("#lastres"); if (!box) return;
    box.innerHTML = (S.lastRes || []).slice(0, 6).map((x) => `<button class="pick" data-setlast="${x.id}" data-lt="${h(x.t)}" data-ly="${h(x.y)}" style="grid-template-columns:44px 1fr">${poster(x, 44)}<div><b>${h(x.t)}</b> <span class="muted">${h(x.y)}</span></div></button>`).join("");
  }
  const LANE = {
    similar: ["Close match", "same feel, pace and look"],
    flip: ["Complete 180", "the opposite in pace, mood and genre"],
    inspired: ["Inspired picks", "a hidden link to it"],
    reliable: ["Reliable and easy", "well liked, easy to get into"],
    rewatch: ["Rewatch a favourite", "films you've loved more than once"],
  };
  const tellVal = (N, k) => N.tell?.[k] ?? (k === "overall" ? N.last?.rating : null);
  // five big stars you tap or swipe across: left half of a star = half, right half = whole
  const STARP = "M12 1.8l3.1 6.5 7.1.9-5.2 4.9 1.3 7.1L12 17.7l-6.3 3.5L7 14.1 1.8 9.2l7.1-.9z";
  const starRow = (k, label, v) => {
    const five = `<svg viewBox="0 0 120 24" aria-hidden="true">${[0, 1, 2, 3, 4].map((i) => `<path transform="translate(${i * 24} 0)" d="${STARP}"/>`).join("")}</svg>`;
    return `<div class="tellrow"><div class="tellhead"><span>${h(label)}</span><b class="mono" data-tellv="${k}">${v == null ? "not rated" : fmt(v, 1) + "★"}</b></div>
      <div class="starpick" data-tell="${k}" data-v="${v ?? ""}" style="--v:${(v || 0) * 20}%" role="slider" tabindex="0" aria-label="${h(label)}" aria-valuemin="0.5" aria-valuemax="5" aria-valuenow="${v ?? 0}" aria-valuetext="${v == null ? "not rated" : v + " stars"}">${five}<span class="on">${five}</span></div></div>`;
  };
  function setStars(el, v) {
    v = Math.max(0.5, Math.min(5, v)); if (String(v) === el.dataset.v) return;
    el.dataset.v = v; el.style.setProperty("--v", v * 20 + "%"); el.setAttribute("aria-valuenow", v); el.setAttribute("aria-valuetext", v + " stars");
    const b = document.querySelector(`[data-tellv="${el.dataset.tell}"]`); if (b) b.textContent = fmt(v, 1) + "★";
    const id = S.nx?.last?.id; if (S.tellDraft?.id !== id) S.tellDraft = { id, a: {} }; S.tellDraft.a[el.dataset.tell] = v;   // survives a redraw
    S.tellOpen = true;
  }
  const starAt = (el, x) => { const r = el.getBoundingClientRect(); return Math.ceil(((x - r.left) / r.width) * 10) / 2; };
  let starDrag = null;
  document.addEventListener("pointerdown", (ev) => { const el = ev.target.closest?.(".starpick"); if (el) { starDrag = { el, x: ev.clientX, moved: false }; } });
  document.addEventListener("pointermove", (ev) => { if (!starDrag) return; if (!starDrag.moved && Math.abs(ev.clientX - starDrag.x) < 6) return; starDrag.moved = true; setStars(starDrag.el, starAt(starDrag.el, ev.clientX)); });
  document.addEventListener("pointerup", (ev) => { if (!starDrag) return; setStars(starDrag.el, starAt(starDrag.el, ev.clientX)); starDrag = null; });
  document.addEventListener("pointercancel", () => { starDrag = null; });   // it was a scroll, not a rating
  document.addEventListener("keydown", (ev) => {
    const el = ev.target.closest?.(".starpick"); if (!el) return;
    const d = { ArrowRight: 0.5, ArrowUp: 0.5, ArrowLeft: -0.5, ArrowDown: -0.5 }[ev.key]; if (!d) return;
    ev.preventDefault(); setStars(el, (Number(el.dataset.v) || 0) + d);
  });
  function tellView(N) {
    const L = N.last; const A = N.aspects || {}; const open = S.tellOpen || (!N.tell || !Object.keys(N.tell).length) && false;
    const row = (k) => { const v = tellVal(N, k); return starRow(k, A[k], S.tellDraft?.id === L.id && S.tellDraft.a[k] != null ? S.tellDraft.a[k] : v); };
    const done = N.tell && Object.keys(N.tell).some((k) => A[k]);
    return `<details class="small tellmore" ${open ? "open" : ""}><summary>${done ? "How you felt about it (edit)" : "Tell me more: how did it land?"}</summary>
      <p class="muted" style="margin:6px 0">Tap or swipe the stars. The left half of a star gives you a half.</p>
      ${["overall", "craft", "acting", "style", "plot", "score"].map(row).join("")}
      <div class="row"><button class="btn primary" data-tellsave="${L.id}" data-tt="${h(L.t)}">Save and re-plan</button></div></details>`;
  }
  // ---- cinematic building blocks
  const hex = (c) => (/^#[0-9a-f]{6}$/i.test(c || "") ? c : null);
  const NXI = new Map();   // Next picks by id, so the film sheet can show their full reasoning
  function setAmbient(sw) {
    const c = (sw || []).map(hex).filter(Boolean); const r = document.documentElement.style;
    if (c[0]) { r.setProperty("--amb", c[0]); r.setProperty("--amb2", c[1] || c[0]); } else { r.removeProperty("--amb"); r.removeProperty("--amb2"); }
  }
  function fcard(it, i, why) {
    const p = pred(it); const c = (it.sw || []).map(hex).filter(Boolean);
    const label = "Predicted rating: what the app expects you to give this film.";
    const src = it.p ? (S.b?.posters?.[it.p] || (window.__BUNDLE__ ? "" : IMG + "w342" + it.p)) : "";
    return `<button class="fcard" data-film="${it.id}" style="--i:${i};--c1:${c[0] || "var(--amb)"};--c2:${c[1] || c[0] || "var(--amb2)"};--h:${hue(it.id)}">
      <span class="fc-img">${src ? `<img loading="lazy" decoding="async" alt="" src="${h(src)}" onerror="this.remove()">` : ""}<span class="fc-tc">${h(it.t)}</span></span>
      ${Number.isFinite(p.mu) && myRating(it.id) == null ? `<span class="fc-pred" title="${label}" aria-label="${label}">Predicted: ${fmt(p.mu, 1)}<small>★</small></span>` : ""}
      <span class="fc-body"><b>${h(it.t)}</b><span class="fc-sub">${h([it.y, it.dir?.[0]].filter(Boolean).join(" · "))}</span>
        <span class="fc-why">${h(why ?? it.short ?? it.why?.[0] ?? "")}</span>${plexBtn(it.id, it.t, it.y)}</span></button>`;
  }
  const rail = (cards) => `<div class="rail-wrap"><button class="rail-btn l" data-rail="-1" aria-label="Scroll left">‹</button><div class="rail">${cards}</div><button class="rail-btn r" data-rail="1" aria-label="Scroll right">›</button></div>`;
  document.addEventListener("click", (ev) => { const b = ev.target.closest("[data-rail]"); if (!b) return; const r = b.parentElement.querySelector(".rail"); r.scrollBy({ left: Number(b.dataset.rail) * r.clientWidth * 0.85, behavior: "smooth" }); });
  // cards lean toward the pointer
  document.addEventListener("pointermove", (ev) => {
    const c = ev.target.closest?.(".fcard"); if (!c || ev.pointerType !== "mouse") return;
    const r = c.getBoundingClientRect(); c.style.setProperty("--rx", ((ev.clientY - r.top) / r.height - 0.5) * -10 + "deg"); c.style.setProperty("--ry", ((ev.clientX - r.left) / r.width - 0.5) * 12 + "deg");
  });
  document.addEventListener("pointerout", (ev) => { const c = ev.target.closest?.(".fcard"); if (c && !c.contains(ev.relatedTarget)) { c.style.removeProperty("--rx"); c.style.removeProperty("--ry"); } });
  const stars = (r) => r == null ? "" : "★".repeat(Math.floor(r)) + (r % 1 ? "½" : "");
  function afterView() {
    if (!S.server) return "";
    const N = S.nx; if (!N) { loadNext(false); return `<section class="cine-hero loading"><div class="cine-inner"><span class="eyebrow">Checking what you watched last…</span></div></section>`; }
    if (N.error) return `<div class="panel small">${h(N.error)}</div>`;
    const L = N.last; if (!L) return "";
    setAmbient(L.sw);
    N.items.forEach((it) => NXI.set(it.id, it));
    const src = { Letterboxd: "Letterboxd", Plex: "Plex", "this app": "logged here", you: "set by you", "your last export": "last export" }[L.source] || L.source;
    const groups = []; for (const it of N.items) { const g = (it.sec || "en") + ":" + it.lane; if (!groups.length || groups.at(-1)[0] !== g) groups.push([g, []]); groups.at(-1)[1].push(it); }
    const TT = Object.fromEntries(N.tiers || []);
    if (!S.tierOpen) S.tierOpen = Object.fromEntries(groups.map(([l]) => [l, true]));
    const best = ["acting", "score", "style", "craft", "plot"].filter((k) => (N.tell?.[k] ?? 0) >= 4).sort((a, b) => N.tell[b] - N.tell[a])[0];
    const bestW = { acting: "the acting", score: "the score", style: "its style", craft: "the craft", plot: "the story" }[best];
    const verdict = { loved: "You loved it. Close matches first.", liked: `You liked it${bestW ? `, above all ${bestW}` : ""}. More in that direction first.`, mixed: "Middling for you, so we change direction.", missed: `It didn't land, so we change direction${L.dir?.[0] ? `, with nothing more by ${L.dir[0]}` : ""}.`, unrated: "Rate it and the order adapts." }[N.mode] || "";
    const sw = (L.sw || []).map(hex).filter(Boolean);
    const panel = S.heroPanel;
    let lastSec = null;
    const tiers = groups.map(([g, its], k) => { const [sec, lane] = g.split(":"); const head = sec !== lastSec ? `<h2 class="sec-h">${sec === "en" ? "In English" : sec === "xx" ? "Foreign language" : "Other ways to go"}</h2>` : ""; lastSec = sec;
      return `${head}<section class="tier2 ${S.tierOpen[g] ? "open" : ""}" data-tier="${g}" style="--k:${k % 3}">
      <button class="tier-h" data-tiertoggle="${g}" aria-expanded="${!!S.tierOpen[g]}"><span class="tier-n">0${k % 3 + 1}</span><span class="tier-t"><b>${h(TT[lane] || LANE[lane]?.[0] || lane)}</b><small>${h(LANE[lane]?.[1] || "")}</small></span><span class="tier-c">${its.length}</span><span class="tier-x" aria-hidden="true"></span></button>
      ${S.tierOpen[g] ? rail(its.map((it, i) => fcard(it, i)).join("")) : ""}</section>`; }).join("");
    return `<section class="cine-hero" style="--bgimg:url('${L.b ? IMG + "w1280" + L.b : ""}')">
        <div class="cine-bg"></div><div class="cine-shade"></div>
        <div class="cine-inner">
          <span class="eyebrow">Last watched · ${h(src)}${L.when ? " · " + h(L.when) : ""}</span>
          <h1 class="cine-title"><small>After</small>${h(L.t)}</h1>
          <div class="cine-meta">${h([L.dir?.[0], L.y, L.c?.[0]].filter(Boolean).join(" · "))}${tellVal(N, "overall") != null ? ` <span class="cine-stars">${stars(tellVal(N, "overall"))}</span>` : ""}</div>
          ${sw.length ? `<div class="cine-sw">${sw.map((c) => `<i style="background:${c}"></i>`).join("")}</div>` : ""}
          <p class="cine-verdict">${h(verdict)}</p>
          <div class="cine-actions"><button class="pill ${panel === "tell" ? "on" : ""}" data-heropanel="tell">Tell me more</button><button class="pill ${panel === "last" ? "on" : ""}" data-heropanel="last">Not this film?</button><button class="pill ghost" data-nextrefresh aria-label="Check again">↻</button>${ownedPill()}</div>
        </div></section>
      ${panel === "tell" ? `<div class="panel herop">${tellView(N).replace('<details class="small tellmore" ', '<details class="small tellmore" open ')}</div>` : ""}
      ${panel === "last" ? `<div class="panel herop"><input type="search" id="lastq" placeholder="Type the film you just watched" value="${h(S.lastQ || "")}" autocomplete="off"><div id="lastres" class="plain"></div>${L.source === "you" ? `<button class="btn ghost" data-clearlast>Back to automatic</button>` : ""}</div>` : ""}
      ${N.rut?.rut ? `<div class="panel small rutnote"><b>Rough patch?</b> ${h(N.rut.why)}. The change-of-pace picks come first for now, and Discover opens with reliably good films.</div>` : ""}
      ${N.note ? `<div class="panel small">${h(N.note)}</div>` : ""}${N.owned_only && !N.items.length ? `<div class="panel small">None of your unwatched Plex films fit after this one. Turn off In My Plex to see everything.</div>` : ""}${tiers}`;
  }
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest("[data-tiertoggle],[data-heropanel]"); if (!t) return;
    if (t.dataset.tiertoggle) { S.tierOpen[t.dataset.tiertoggle] = !S.tierOpen[t.dataset.tiertoggle]; return render(); }
    S.heroPanel = S.heroPanel === t.dataset.heropanel ? null : t.dataset.heropanel; render();
    if (S.heroPanel === "last") $("#lastq")?.focus();
  });
  document.addEventListener("toggle", (ev) => { const t = ev.target; if (t.matches?.("details.tier")) { S.tierOpen = S.tierOpen || {}; S.tierOpen[t.dataset.tier] = t.open; } }, true);
  document.addEventListener("input", (ev) => {
    if (ev.target.id === "lastq") { S.lastQ = ev.target.value; lastSearch(); }
  });
  document.addEventListener("click", async (ev) => {
    const el = ev.target.closest("[data-tellsave]"); if (!el) return;
    ev.stopPropagation(); const aspects = {};
    document.querySelectorAll("[data-tell]").forEach((r) => { if (r.dataset.v) aspects[r.dataset.tell] = Number(r.dataset.v); });
    if (!Object.keys(aspects).length) return toast("Tap at least one row of stars");
    el.disabled = true; el.textContent = "Re-planning…";
    try { const r = await fetch("api/next/tell", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ tmdb_id: Number(el.dataset.tellsave), title: el.dataset.tt, aspects }) });
      const d = await r.json(); if (!r.ok) { toast(d.error || "Couldn't save"); } else { S.nx = d; S.tellDraft = null; toast("Saved. Your next ten are re-planned."); loadTaste(); } }
    catch { toast("Can't reach your PC"); }
    render();
  }, true);
  document.addEventListener("click", (ev) => {
    const el = ev.target.closest("[data-setlast],[data-clearlast],[data-nextrefresh]"); if (!el) return;
    ev.stopPropagation();
    if (el.dataset.setlast) return setLast({ tmdb_id: Number(el.dataset.setlast), title: el.dataset.lt, year: el.dataset.ly });
    if (el.hasAttribute("data-clearlast")) return setLast({ clear: true });
    S.nx = null; loadNext(true); render();
  }, true);
  V.next = () => {
    const R = S.b.recent || {}; const st = R.streak; const films = R.films || [];
    if (!films.length) return `<div class="next">${afterView()}<div class="panel">${h(R.note || "No recent analysis yet. Retrain to build it.")}</div></div>`;
    const modeTxt = { hot: "Riding high", rough: "Rough patch", mixed: "Mixed run" }[st.mode];
    const bar = films.slice(0, st.window).slice().reverse().map((f) => `<i class="${f.r >= 3.5 ? "hi" : f.r <= 2.5 ? "lo" : "mid"}" title="${h(f.t)} ${f.r}★"><b style="height:${(f.r / 5) * 100}%"></b></i>`).join("");
    const sm = R.summary?.[S.win];
    const recentRows = films.slice(0, Number(S.win)).map((f) => {
      const open = S.open["r:" + f.id];
      return `<button class="log" data-rec="${f.id}" aria-expanded="${!!open}">${poster(f, 44)}<div style="min-width:0"><b>${h(f.t)}</b> <span class="muted small">${h(f.y)}</span><div class="small muted">${h(f.d)}${f.dir?.[0] ? " · " + h(f.dir[0]) : ""}</div></div>
        <div class="vs">${fmt(myRating(f.id) ?? f.r, 1)}★<small>pred ${fmt(f.pred, 1)} · <span class="verdict ${f.verdict}">${{ beat: "beat it", short: "fell short", close: "as expected" }[f.verdict]}</span></small></div></button>${open ? recentDetail(f) : ""}`;
    }).join("");
    return `<div class="next">${afterView()}<section class="section streak"><h2>Your streak · last ${st.window} films</h2>
      <div class="panel stack"><div class="row"><span class="mode ${st.mode}">${modeTxt}</span><span class="small muted">last 5 avg ${fmt(st.last5, 1)}★ · ${st.high10} of 10 at 3.5★+ · ${st.low10} at 2.5★ or less${st.run >= 2 ? ` · ${st.run} in a row at 3.5★+` : ""}</span></div>
        <div class="streakbar" aria-label="Your last ${st.window} ratings, oldest to newest">${bar}</div>
        ${st.landing.length ? `<div class="small"><b>Landing:</b> <span class="chips">${st.landing.map((t) => `<span class="chip good">${h(t.t)} · ${fmt(t.avg, 1)}★</span>`).join("")}</span></div>` : ""}
        ${st.missing.length ? `<div class="small"><b>Missing:</b> <span class="chips">${st.missing.map((t) => `<span class="chip badc">${h(t.t)} · ${fmt(t.avg, 1)}★</span>`).join("")}</span></div>` : ""}</div></section>
      ${S.server && S.nx?.items?.length ? "" : (R.lanes || []).map((L) => `<div class="section lane"><div class="lane-h"><h2>${h(L.title)}</h2></div><p class="lede small">${h(L.blurb)}</p>${pickList(L.items, { p3: L.key === "back" || L.key === "steady" })}</div>`).join("")}
      <div class="section"><div class="row"><h2>Your recent films</h2><span class="spacer"></span>${seg("win", [["30", "Last 30"], ["50", "Last 50"]], S.win)}</div>
        ${sm ? `<div class="stats"><div class="stat"><b>${fmt(sm.mae, 2)}</b><span>forecast error (★); your usual ${fmt(sm.mae_base, 2)}</span></div><div class="stat"><b>${pct(sm.within_range)}</b><span>inside the 80% range</span></div><div class="stat"><b>${sm.worked}/${sm.didnt}</b><span>worked / didn't</span></div></div>
        ${sm.strengths.length ? `<div class="small"><b>Working lately:</b> <span class="chips">${sm.strengths.map((r) => `<button class="chip good" data-trait-name="${h(r.name)}" style="border:0">${h(r.name)} ${sgn(r.diff, 1)}</button>`).join("")}</span></div>` : ""}
        ${sm.weak.length ? `<div class="small"><b>Not working lately:</b> <span class="chips">${sm.weak.map((r) => `<button class="chip badc" data-trait-name="${h(r.name)}" style="border:0">${h(r.name)} ${sgn(r.diff, 1)}</button>`).join("")}</span></div>` : ""}` : ""}
        <p class="small muted">${h(R.method)}</p><div class="plain">${recentRows}</div></div></div>`;
  };
  function recentDetail(f) {
    const nx = f.next; const w = f.words || {};
    return `<div class="detail">
      <div>${strip(f.lo, f.hi, f.pred, myRating(f.id) ?? f.r)}<p class="small" style="margin:4px 0 0">Forecast before you watched: <b>${fmt(f.pred, 1)}★</b> (range ${fmt(f.lo, 1)}–${fmt(f.hi, 1)}). You gave it <b>${fmt(f.r, 1)}★</b>; your usual at the time was ${fmt(f.base, 1)}★.${f.ledger ? ` Frozen in the ledger on ${h(f.ledger.at)}: ${fmt(f.ledger.pred, 1)}★.` : ""}</p></div>
      ${f.why.for.length || f.why.against.length ? `<div><span class="eyebrow">What the model expected, and why</span><div class="reasons">${f.why.for.map((x) => `<div class="reason"><span class="v p">${sgn(x.v)}</span><span>${h(x.label)}</span>${tier(x.tier)}</div>`).join("")}${f.why.against.map((x) => `<div class="reason"><span class="v n">${sgn(x.v)}</span><span>${h(x.label)}</span>${tier(x.tier)}</div>`).join("")}</div></div>` : ""}
      ${f.like.length ? `<div><span class="eyebrow">Close in theme to films you loved</span>${reel(f.like, (x) => x.why?.length ? `<span class="small muted">${h(x.why[0])}</span>` : "")}</div>` : ""}
      ${f.unlike.length ? `<div><span class="eyebrow">…and to films that didn't work</span>${reel(f.unlike, (x) => x.why?.length ? `<span class="small muted">${h(x.why[0])}</span>` : "")}</div>` : ""}
      ${w.praise || w.criticism ? `<div><span class="eyebrow">In your words</span>${w.praise ? `<blockquote>“${h(w.praise.q)}”</blockquote>` : ""}${w.criticism ? `<blockquote>“${h(w.criticism.q)}”</blockquote>` : ""}</div>` : ""}
      ${f.learned.length ? `<div><span class="eyebrow">What this taught the model</span><div class="reasons">${f.learned.map((x) => `<div class="reason"><span class="v ${x.delta > 0 ? "p" : "n"}">${sgn(x.delta)}</span><span>${h(x.label)}</span></div>`).join("")}</div></div>` : ""}
      ${f.themes?.length ? `<div class="chips">${f.themes.map((t) => `<span class="chip">${h(t)}</span>`).join("")}</div>` : ""}
      ${nx ? `<div><span class="eyebrow">${nx.kind === "more" ? "Because it worked: next" : "Instead, try"}</span>${pickList(nx.items)}${nx.skip?.length ? `<span class="eyebrow">Probably skip</span>${pickList(nx.skip)}` : ""}</div>` : ""}
      <button class="btn" data-film="${f.id}">Open, log again or write about it</button></div>`;
  }

  // ---------------------------------------------------------------- DISCOVER hub
  const traitLabel = (col) => (S.b.traits || []).find((t) => t.col === col)?.label;
  // Variety: a film appears in only one lane per screen, films you've already been shown sink a little each time,
  // films already in Plex sink, and a daily shuffle swaps near-ties so lanes change from day to day.
  const SEEN_K = "cinema.shown"; const shownMap = store.get(SEEN_K, {});
  const DAY = new Date().toISOString().slice(0, 10);
  const jit = (id) => { let x = 0; for (const ch of DAY + id) x = (x * 31 + ch.charCodeAt(0)) | 0; return ((x >>> 0) % 1000) / 1000 - 0.5; };
  let laneUsed = new Set();
  // A long runtime or a favoured decade alone shouldn't put a film at the top of every list (Fiddler on the Roof
  // ranked #1 purely on its 181 minutes and 1971 date), so that part of the prediction is damped for ranking.
  const generic = (it) => 0.7 * (it.explain?.for || []).filter((f) => /^Runtime|^Release year/.test(f.label)).reduce((a, f) => a + Math.max(0, f.v - 0.2), 0);
  function laneItems(list, n = 14, filt) {
    const ex = excluded(), seen = new Set();
    const out = (list || []).map((x) => POOL.get(x.id) ? { ...POOL.get(x.id), ...x } : x)
      .filter((it) => it && !ex.has(it.id) && !laneUsed.has(it.id) && !seen.has(it.id) && seen.add(it.id) && (!filt || filt(it)))
      .map((it) => { const sh = shownMap[it.id]; const days = sh ? sh.filter((d) => d !== DAY).length : 0;
        return { it, k: pred(it).order - generic(it) - 0.12 * Math.min(days, 6) - (S.plex.lib?.has(it.id) ? 0.25 : 0) + 0.25 * jit(it.id) }; })
      .sort((a, b) => b.k - a.k).slice(0, n).map((x) => x.it);
    out.forEach((it) => laneUsed.add(it.id));
    return out;
  }
  function noteShown(ids) {
    let ch = false;
    for (const id of ids) { const a = shownMap[id] || []; if (a.at(-1) !== DAY) { shownMap[id] = [...a, DAY].slice(-6); ch = true; } }
    if (ch) store.set(SEEN_K, shownMap);
  }
  function whyOf(it) {
    const p = pred(it);
    if (p.rules?.length) return p.rules[0];
    if (it.reasons?.length) return it.reasons[0];
    const l = it.like?.[0]; if (l) return `close to ${l.t}${l.r ? ` (you: ${fmt(l.r, 1)}★)` : ""}`;
    const f = plainList(it.explain?.for, it)[0]; return f ? f[0] : "";
  }
  // the model's feature names, said the way a person would
  function plain(x, it) {
    const L = x.label, pos = x.v > 0, fd = S.b.films[it.id] || {};
    if (/curvature|crowd tagging/i.test(L)) return null;
    let m;
    if (L.startsWith("Runtime (capped")) return pos ? `its length${fd.rt ? ` (${fd.rt} min)` : ""} suits you` : `its length${fd.rt ? ` (${fd.rt} min)` : ""} counts against it`;
    if (L === "Runtime over 150 min") return pos ? "long films (150+ min) tend to land for you" : "you're harder on films over 150 minutes";
    if (L === "Runtime under 90 min") return pos ? "short films tend to land for you" : "you're harder on films under 90 minutes";
    if (L === "Release year") return `${pos ? "its era" : "its era counts against it"}${it.y ? ` (${String(it.y).slice(0, 3)}0s)` : ""}${pos ? " suits you" : ""}`;
    if (L.startsWith("TMDB vote count")) return pos ? "how widely seen it is fits what you like" : "it's more (or less) mainstream than you tend to like";
    if (L === "TMDB average rating") return pos ? "the crowd rates it highly, and you usually agree" : "the crowd rates it lower";
    if (L === "Synopsis themes") return pos ? "its story's themes match films you love" : "its story's themes match films you didn't like";
    if ((m = L.match(/^Original language: (.+)/))) return `in ${m[1]}`;
    if ((m = L.match(/^Keyword: (.+)/))) return `${pos ? "about" : "about"} ${m[1]}`;
    if ((m = L.match(/^Country: (.+)/))) return `from ${m[1]}`;
    if ((m = L.match(/^Studio: (.+)/))) return `made at ${m[1]}`;
    if ((m = L.match(/^(Director|Writer|Composer|Editor|Cinematographer|Actor|Sound): (.+)/))) return `${{ Director: "directed by", Writer: "written by", Composer: "music by", Editor: "edited by", Cinematographer: "shot by", Actor: "with", Sound: "sound by" }[m[1]]} ${m[2]}${pos ? ", whose work you rate highly" : ""}`;
    return L.toLowerCase();
  }
  const plainList = (xs, it) => (xs || []).map((x) => [plain(x, it), x.v]).filter(([t]) => t);
  function hubCard(it, why, i = 0) {
    return fcard(it, i, why ?? whyOf(it));
  }
  const countryName = (c) => (S.b.traits || []).find((t) => t.col === "country:" + c)?.label || c;
  function hubLanes() {
    const f = S.b.feed || {}, P = S.b.pantheon || {}, PR = S.b.profile || {}, C = S.b.classics || {};
    const L = [];
    const homeC = new Set((S.b.traits || []).filter((t) => t.kind === "Country" && t.n >= 40).map((t) => t.col.slice(8)));
    const cOf = (it) => S.b.films[it.id]?.c?.[0];
    L.push({ k: "best", title: "Top picks for you", blurb: "Your highest predicted ratings.", items: laneItems(f.best) });
    if (P.from_pantheon?.length) L.push({ k: "pantheon", title: "From directors you love", blurb: "Films you haven't seen by your favourite directors.", items: laneItems(P.from_pantheon) });
    (PR.defining || []).filter((d) => d.next?.length).slice(0, 3).forEach((d) => L.push({ trait: d.col, title: `Because ${d.label.toLowerCase()} works on you`, blurb: `Films with it average ${fmt(d.avg, 2)}★ from you over ${d.n} films (${sgn(d.effect)}★ after accounting for everything else). Unseen ones:`, items: laneItems(d.next), why: () => d.label }));
    if (P.kindred?.length) L.push({ k: "kindred", title: "Directors like your favourites", blurb: "New directors whose work is close to the ones you love.", items: laneItems(P.kindred) });
    const far = laneItems([...(f.best || []), ...(f.discovery || []), ...(f.safe || [])], 14, (it) => cOf(it) && !homeC.has(cOf(it)));
    if (far.length >= 4) L.push({ title: "Countries you rarely watch", blurb: "Strong picks from places you've barely explored.", items: far, why: (it) => `${countryName(cOf(it))} · ${whyOf(it)}` });
    L.push({ k: "discovery", title: "Something different", blurb: "Unlike most of what you watch, but likely to land.", items: laneItems(f.discovery) });
    L.push({ k: "safe", title: "Safe bets", blurb: "The least likely to disappoint you.", items: laneItems(f.safe) });
    if (f.your_watchlist?.length) L.push({ k: "lbwl", title: "Your watchlist", blurb: "Films you saved on Letterboxd, best first.", items: laneItems(f.your_watchlist) });
    const gw = (C.items || []).filter((i) => i.path === "gateway");
    if (gw.length) L.push({ k: "classics", title: "Classics", blurb: "Older films linked to ones you loved.", items: laneItems(gw), why: (it) => it.bridges?.[0] ? `if ${it.bridges[0].t} worked` : "" });
    if (f.experiments?.length) L.push({ k: "experiments", title: "Help it learn you", blurb: "Rating these teaches the app the most about your taste.", items: laneItems(f.experiments, 10), why: (it) => it.hypothesis?.statement || whyOf(it) });
    return L.filter((l) => l.items.length);
  }
  function tonight() {
    const f = S.b.feed || {}; const pool = laneItems([...(f.best || []), ...(S.b.pantheon?.from_pantheon || []), ...(f.discovery || [])], 40);
    pool.forEach((it) => laneUsed.delete(it.id));
    const out = []; const cs = new Set(), ds = new Set();
    for (const it of pool) { const c = S.b.films[it.id]?.c?.[0] || "?", d = String(it.y || "").slice(0, 3);
      if (out.length && (cs.has(c) || ds.has(d))) continue; out.push(it); cs.add(c); ds.add(d); if (out.length === 3) break; }
    return out;
  }
  function bigPick(it, k) {
    const p = pred(it); const ex = it.explain || { for: [], against: [] }; const fd = S.b.films[it.id] || {};
    return `<div class="panel bigpick"><button class="row" data-film="${it.id}" style="background:none;border:0;padding:0;text-align:left;width:100%;align-items:flex-start">${poster(it, 92, "w342")}
      <div style="min-width:0;flex:1"><span class="eyebrow">${["Top pick", "Something else", "A wild card"][k]}</span><h3 style="margin:2px 0">${h(it.t)} <span class="muted">${h(it.y || "")}</span></h3>
        <div class="small muted">${h([fd.crew?.director?.[0] || it.dir?.[0], fd.c?.map(countryName)[0], fd.rt ? fd.rt + " min" : ""].filter(Boolean).join(" · "))}</div>
        <div class="bigpred"><b>${fmt(p.mu, 1)}★</b><span class="mono small">80% range ${fmt(p.lo, 1)}–${fmt(p.hi, 1)}</span></div>${strip(p.lo, p.hi, p.mu)}</div></button>
      <ul class="why-list">${[...plainList(ex.for, it).slice(0, 3).map(([t, v]) => `${t} (${sgn(v)}★)`), ...(p.rules || []), ...(it.like?.length ? [`close in theme to ${it.like.slice(0, 2).map((l) => l.t).join(" and ")}, which you loved`] : [])].map((x) => `<li>${h(x)}</li>`).join("")}
        ${plainList(ex.against, it).slice(0, 1).map(([t, v]) => `<li class="bad">against it: ${h(t)} (${sgn(v)}★)</li>`).join("")}</ul>
      ${fd.ov ? `<p class="small muted" style="margin:0">${h(fd.ov)}</p>` : ""}<div class="row">${plexBtn(it.id, it.t, it.y)}</div></div>`;
  }

  // ---------------------------------------------------------------- PROFILE: what the model believes, and your controls
  const WEIGHTS = [[-3, "Never"], [-2, "Much less"], [-1, "Less"], [1, "More"], [2, "Much more"]];
  function controlsView() {
    if (!S.server) return `<div class="panel small muted">Open the app through your PC to edit your taste.</div>`;
    const T = S.T; if (!T) { loadTaste().then(render); return `<div class="panel small muted">Loading your rules…</div>`; }
    const hits = T.hits || {};
    return `<div class="section"><h2>Tell it what you want</h2>
      <p class="lede small">Write it the way you'd say it. It turns your words into rules on genres, countries, decades, length, moods and people, and every list (Next, Discover, Plex autopilot) shifts straight away.</p>
      <div class="panel stack"><textarea id="tastetext" rows="3" placeholder="e.g. more Iranian and Taiwanese cinema, less true-crime thrillers, never anything over 3 hours, I love Béla Tarr"></textarea>
        <div class="row"><button class="btn primary" data-tastetext>Apply</button><span class="chips">${["more slow cinema from the 60s", "less superhero and action", "never horror", "more films under 100 minutes", "I love Apichatpong Weerasethakul"].map((x) => `<button class="chip" data-ex="${h(x)}" style="border:0">${h(x)}</button>`).join("")}</span></div>
        ${S.lastAdded ? `<div class="small">${S.lastAdded.length ? "Understood: " + S.lastAdded.map((r) => `<b>${r.w > 0 ? "more" : r.w <= -3 ? "never" : "less"} ${h(r.label)}</b>`).join(", ") : "I kept that as a note but couldn't match it to anything I can measure. Try naming a genre, country, decade, length, mood or person."}</div>` : ""}</div></div>
      <div class="section"><div class="row"><h2>Your rules</h2><span class="spacer"></span>${T.rules.length || T.bad.length ? `<button class="chip" data-tastereset style="border:0">Reset all</button>` : ""}</div>
        <p class="lede small">${T.rules.length ? "More moves matching films up the list. Less moves them down. Never hides them from recommendations. Your predicted ratings stay the same." : "None yet. Add some above, tap More or Less anywhere in For Me, or flag a bad suggestion from any film."}</p>
        <div class="plain">${T.rules.map((r) => `<div class="rulerow"><div style="min-width:0"><b>${h(r.label)}</b> <span class="small muted">${h(r.key.split(":")[0])} · ${hits[r.id] ?? 0} films · ${h(r.src)}</span>${r.why ? `<div class="small muted">“${h(r.why)}”</div>` : ""}</div>
          <div class="seg">${WEIGHTS.map(([w, l]) => `<button data-wrule="${r.id}" data-w="${w}" aria-pressed="${r.w === w}">${l}</button>`).join("")}</div><button class="chip" data-rmrule="${r.id}" aria-label="Remove rule" style="border:0">×</button></div>`).join("")}</div></div>
      ${T.bad.length ? `<div class="section"><h2>Bad suggestions you flagged</h2><div class="plain">${T.bad.map((b) => `<div class="rulerow"><div><b>${h(b.t)}</b>${b.blamed?.length ? ` <span class="small muted">blamed: ${h(b.blamed.join(", "))}</span>` : ""}${b.why ? `<div class="small muted">“${h(b.why)}”</div>` : ""}</div><span></span><button class="chip" data-unbad="${b.id}" style="border:0">Undo</button></div>`).join("")}</div></div>` : ""}
      ${T.notes?.length ? `<details class="panel small"><summary>Everything you've told it (${T.notes.length})</summary>${T.notes.map((n) => `<p style="margin:8px 0 0">“${h(n.text)}” <span class="muted">→ ${n.rules.length ? h(n.rules.join(", ")) : "kept as a note"}</span></p>`).join("")}</details>` : ""}`;
  }
  function beliefRow(d, kind) {
    const key = d.col.startsWith("lang:") || d.col.startsWith("concept:") || /^(kw|genre|country|decade):/.test(d.col) ? d.col : null;
    const fix = kind === "def" ? -(d.effect > 0.4 ? 2 : 1) : (d.effect < -0.4 ? 2 : 1); const r = key && ruleOf(key);
    return `<div class="panel stack"><div class="row"><button data-trait="${h(d.col)}" style="background:none;border:0;padding:0;text-align:left"><b>${h(d.label)}</b></button>${tier(d.tier)}<span class="spacer"></span><span class="num" style="color:${d.effect >= 0 ? "var(--accent)" : "var(--bad)"}">${sgn(d.effect)}★</span></div>
      <span class="small muted">${d.n} films · you average ${fmt(d.avg, 2)}★ with it</span>${reel(d.films.slice(0, 8))}
      ${key && S.server ? `<div class="row small"><span class="muted">${r ? `Your rule: ${r.w > 0 ? "more" : r.w <= -3 ? "never" : "less"}` : "Is that right?"}</span><span class="spacer"></span>${ruleBtns(key, d.label)}<span class="rb" role="button" tabindex="0" data-rule="${h(key)}" data-rl="${h(d.label)}" data-rw="${fix}">Not me</span></div>` : ""}</div>`;
  }

  // ---------------------------------------------------------------- FOR ME: your people, themes, looks, places and eras
  const FM = [
    ["directors", "Directors", "role", "director"], ["composers", "Composers", "role", "composer"], ["actors", "Actors", "role", "cast"],
    ["dop", "Cinematographers", "role", "dop"], ["editors", "Editors", "role", "editor"], ["writers", "Writers", "people", "writer"],
    ["themes", "Themes & moods", "traits", "Theme,Atmosphere,Intensity"], ["form", "Form & style", "traits", "Form"], ["motifs", "Motifs", "traits", "Keyword"],
    ["palettes", "Colour palettes", "pal"], ["genres", "Genres", "traits", "Genre"], ["countries", "Countries", "traits", "Country"], ["eras", "Eras", "traits", "Era"],
    ["pantheon", "Directors you love", "taste", "pantheon"], ["top25", "Your top 25", "chart"], ["fives", "Five-star halls", "stars"],
    ["lenses", "What drives your ratings", "taste", "lenses"], ["negative", "Dislikes & contradictions", "taste", "negative"], ["reviews", "Your words", "taste", "reviews"],
    ["ambition", "Experimental films", "taste", "ambition"], ["drift", "How your taste moved", "taste", "drift"], ["hypotheses", "Open questions", "taste", "hypotheses"],
  ];
  const traitsOf = (kinds) => (S.b.traits || []).filter((t) => kinds.split(",").includes(t.kind));
  const bestTrait = (kinds, minN = 8) => traitsOf(kinds).filter((t) => t.n >= minN).sort((a, b) => (b.effect ?? b.diff * 0.5) - (a.effect ?? a.diff * 0.5))[0];
  let palTimer = null;
  async function loadPal() {
    clearTimeout(palTimer); if (!S.server) return;
    try { const r = await fetch("api/forme/palettes", { cache: "no-store", headers: tokenHeader() }); S.pal = await r.json(); } catch { S.pal = { error: "Can't reach your PC" }; }
    if (S.pal?.progress?.running) palTimer = setTimeout(loadPal, 5000);
    if (S.tab === "forme") render();
  }
  const sw = (cols) => `<span class="sw">${(cols || []).filter((c) => /^#[0-9a-f]{6}$/i.test(c)).map((c) => `<i style="background:${c}"></i>`).join("")}</span>`;
  function topCards() {
    const F = S.b.favorites || {}; const cards = [];
    const role = (r, label, fm) => { const x = F.roles?.[r]?.rows?.[0]; if (x) cards.push([fm, label, x.name, `${fmt(x.mean, 2)}★ over ${x.n} films`]); };
    role("director", "Director", "directors"); role("composer", "Composer", "composers"); role("cast", "Actor", "actors"); role("dop", "Cinematographer", "dop"); role("editor", "Editor", "editors");
    const tr = (kinds, label, fm, n) => { const t = bestTrait(kinds, n); if (t) cards.push([fm, label, t.label, `${fmt(t.avg, 2)}★ over ${t.n} films`]); };
    tr("Theme,Atmosphere,Intensity", "Theme", "themes"); tr("Form", "Style", "form"); tr("Genre", "Genre", "genres", 15); tr("Country", "Country", "countries", 10); tr("Era", "Era", "eras", 15);
    const pal = S.pal?.palettes?.[0]; if (pal) cards.push(["palettes", "Palette", pal.name, `${fmt(pal.avg, 2)}★ over ${pal.n} films`, pal.swatch]);
    return cards.map(([fm, label, name, sub, swc]) => `<button class="fmtop" data-fm="${fm}" aria-pressed="${S.fm === fm}"><span class="eyebrow">Top ${h(label.toLowerCase())}</span><b>${h(name)}</b>${swc ? sw(swc) : ""}<span class="small muted">${h(sub)}</span></button>`).join("");
  }
  function traitList(kinds) {
    const low = S.favDir === "low"; let rows = traitsOf(kinds).filter((t) => t.n >= 4);
    rows.sort((a, b) => (low ? 1 : -1) * ((a.effect ?? a.diff * 0.5) - (b.effect ?? b.diff * 0.5)));
    const key = "tl:" + kinds + S.favDir, n = lim(key, 30);
    return `<div class="row">${seg("favdir", [["top", "Most loved"], ["low", "Least liked"]], S.favDir)}</div>
      <p class="lede small">How you rate films with each one against your overall average. Tap a name for your best and worst with it and unseen films that have it. More and Less steer every list.</p>
      <div class="plain">${rows.slice(0, n).map((t) => `<div class="trow"><button data-trait="${h(t.col)}" class="nm" style="background:none;border:0;padding:0;text-align:left;min-width:0"><b>${h(t.label)}</b><span class="small muted">${t.n} films · avg ${fmt(t.avg, 2)}★${t.status === "robust" ? " · confirmed" : ""}</span></button>
        <div class="diffbar"><i class="${t.diff >= 0 ? "p" : "n"}" style="width:${Math.min(50, Math.abs(t.diff) * 40)}%"></i></div><span class="num">${sgn(t.diff, 2)}</span>${ruleBtns(t.col, t.label)}</div>`).join("")}</div>${moreBtn(key, Math.min(n, rows.length), rows.length, 30)}`;
  }
  function peopleList(role) {
    let rows = S.b.people[role] || []; const q = S.q.toLowerCase(); if (q) rows = rows.filter((r) => r.name.toLowerCase().includes(q));
    const key = `pl:${role}:${q}`;
    return `<input type="search" id="pq" placeholder="Filter by name" value="${h(S.q)}" autocomplete="off"><div class="plain">${rows.slice(0, lim(key, 40)).map((r) => { const open = S.open[`${role}:${r.id}`];
      return `<button class="person" data-person="${r.id}" data-prole="${role}" aria-expanded="${!!open}"><div class="nm"><b>${h(r.name)}</b><span>${r.n} films · avg ${fmt(r.mean, 2)}★ · ${sgn(r.effect)} vs your baseline</span></div>${ruleBtns("person:" + r.name, r.name)}</button>${open ? personDetail(r) : ""}`; }).join("")}</div>${moreBtn(key, Math.min(rows.length, lim(key, 40)), rows.length, 40)}`;
  }
  function palettesView() {
    if (!S.server) return `<div class="panel small muted">Colour palettes are read on your PC. Open the app through it.</div>`;
    const P = S.pal; if (!P) { loadPal(); return `<div class="panel small muted">Reading your films' colours…</div>`; }
    if (P.error) return `<div class="panel small">${h(P.error)}</div>`;
    const pr = P.progress || {};
    return `<p class="lede small">Each film's look, read from a still: its five main colours and its light. Films are grouped into palette families, ranked by how much more (or less) you like them than your ${fmt(P.mean, 2)}★ average.</p>
      ${pr.running ? `<div class="panel small">Reading stills: ${pr.done} of ${pr.total}…</div>` : ""}
      <div class="cards">${(P.palettes || []).map((p) => { const open = S.open["pal:" + p.key];
        return `<div class="panel stack palcard"><button class="row" data-pal="${p.key}" aria-expanded="${!!open}" style="background:none;border:0;padding:0;text-align:left;width:100%"><div style="min-width:0;flex:1"><b>${h(p.name)}</b><div class="small muted">${h(p.blurb)}</div></div><span class="num" style="color:${p.diff >= 0 ? "var(--accent)" : "var(--bad)"}">${sgn(p.diff, 2)}★</span></button>
          <div class="palbar">${p.films.slice(0, 18).map((f) => `<i style="background:${/^#[0-9a-f]{6}$/i.test(f.sw[0]) ? f.sw[0] : "transparent"}" title="${h(f.t)}"></i>`).join("")}</div>
          <span class="small muted">${p.n} films you've rated (${pct(p.share)} of them) · avg ${fmt(p.avg, 2)}★ · ${p.fives} at five stars</span>
          ${open ? `<span class="eyebrow">Your best in this palette</span><div class="reel">${p.films.slice(0, 16).map((f) => `<button class="mini" data-film="${f.id}">${poster(f, 84)}${sw(f.sw)}<span class="t">${h(f.t)}</span><span class="r">${fmt(f.r, 1)}★</span></button>`).join("")}</div>
            ${p.unseen.length ? `<span class="eyebrow">Unseen, in this palette</span><div class="reel">${laneItems(p.unseen, 16).map((f) => `<button class="mini" data-film="${f.id}">${poster(f, 84)}${sw(f.sw)}<span class="t">${h(f.t)}</span><span class="r">${fmt(pred(f).mu, 1)}★</span></button>`).join("")}</div>` : ""}` : ""}</div>`; }).join("")}</div>
      <p class="small muted">Read from ${(P.n_read || 0).toLocaleString()} film stills (TMDB backdrops). Black bars are ignored.</p>`;
  }
  V.forme = () => {
    const F = S.b.favorites || {}; const cur = FM.find((x) => x[0] === S.fm) || FM[0];
    if (!S.pal && S.server) loadPal();
    let body = "";
    if (cur[2] === "role") body = F.roles?.[cur[3]] ? favPeople(F, cur[3]) : peopleList(cur[3]);
    else if (cur[2] === "people") body = peopleList(cur[3]);
    else if (cur[2] === "traits") body = traitList(cur[3]);
    else if (cur[2] === "pal") body = palettesView();
    else if (cur[2] === "chart") body = favChart(F);
    else if (cur[2] === "stars") body = favStars(F);
    else if (cur[2] === "taste") { S.taste = cur[3]; S.tasteBare = true; body = V.taste(); S.tasteBare = false; }
    const P = S.b.profile || {}; const d = (P.defining || []).slice(0, 3).map((x) => x.label.toLowerCase());
    const dir = F.roles?.director?.rows?.slice(0, 3).map((r) => r.name) || [];
    return `<section class="hero"><span class="eyebrow">For me</span><h1>What you love, and who makes it</h1>
        <p class="lede">${d.length ? `You're pulled toward ${h(d.join(", "))}` : ""}${dir.length ? `, and nobody lands for you like ${h(dir.join(", "))}` : ""}. Tap anything to see the films behind it; More and Less steer what gets recommended and added to Plex.</p></section>
      <div class="fmtops">${topCards()}</div>
      <div class="forme"><div class="fmmenu" role="tablist">${FM.map(([k, l]) => `<button data-fm="${k}" aria-pressed="${S.fm === k}">${h(l)}</button>`).join("")}</div>
      <div class="section"><h2>${h(cur[1])}</h2>${body}</div></div>`;
  };

  // ---------------------------------------------------------------- DISCOVER
  // ---- Genres: what works for you inside each genre, and 50+ picks per genre on that logic
  async function loadGenres() { try { S.gx = await api("api/genres"); } catch { S.gx = { error: 1 }; } if (S.tab === "genres") render(); }
  async function loadGenre(g) { S.gone = { busy: g }; render(); try { S.gone = await api("api/genre?g=" + encodeURIComponent(g) + ownedQ("&")); } catch { S.gone = null; } render(); window.scrollTo(0, 0); }
  const effChip = (w, bad) => `<span class="gchip ${bad ? "bad" : ""}" title="${w.n} of your films">${h(w.label)} <b>${w.eff > 0 ? "+" : ""}${fmt(w.eff, 1)}★</b></span>`;
  function genreOne(G) {
    const sh = S.gShow || 50;
    const mini = (x, bad) => `<button class="gmini" data-film="${x.id}">${poster(x, 46)}<span><b>${h(x.t)}</b> <span class="muted small">${h(x.y || "")}</span><span class="small ${bad ? "gbad" : "ggood"}">${"★".repeat(Math.floor(x.r))}${x.r % 1 ? "½" : ""}</span>${x.why ? `<span class="small muted">${bad ? "missed on: " : "worked: "}${h(x.why)}</span>` : ""}</span></button>`;
    return `<section class="hero"><button class="chip" data-gback style="border:0">‹ All genres</button><span class="eyebrow" style="display:block;margin-top:10px">${G.n} of your films · ${fmt(G.avg, 2)}★ average · ${Math.round(G.hit * 100)}% at 4★+</span><h1>${h(G.label)}</h1></section>
      <div class="panel gwhy"><h3>What works for you</h3><div class="gchips">${G.works.map((w) => effChip(w)).join("")}</div>
        <h3 style="margin-top:12px">What doesn't</h3><div class="gchips">${G.fails.map((w) => effChip(w, true)).join("")}</div>
        <p class="small muted" style="margin:10px 0 0">Stars are how much higher or lower you rate ${h(G.label.toLowerCase())} films that have it, compared with your other ${h(G.label.toLowerCase())} films.</p></div>
      <div class="section"><div class="row"><h2>${G.recs.length} ${G.owned_only ? "in your Plex, unwatched" : "picks for you"}</h2><span class="spacer"></span>${ownedPill()}</div><p class="lede small">${G.owned_only ? `Unwatched ${h(G.label.toLowerCase())} films already in your Plex, ranked the same way.` : `Unseen ${h(G.label.toLowerCase())} films, ranked by your predicted rating and how well they fit what works above. Chosen from ${G.pool.toLocaleString()} unseen ${h(G.label.toLowerCase())} films.`}</p>
        <div class="ggrid">${G.recs.slice(0, sh).map((x, i) => fcard({ ...x, why: [x.short] }, i, x.short + (x.risk ? " · " + x.risk : ""))).join("")}</div>
        ${G.recs.length > sh ? `<button class="btn" data-gmore>Show all ${G.recs.length}</button>` : ""}</div>
      <details class="section gfold" open><summary><h2 style="display:inline">Your top ${G.top.length}</h2></summary><div class="glist">${G.top.map((x) => mini(x)).join("")}</div></details>
      ${G.low.length ? `<details class="section gfold"><summary><h2 style="display:inline">The ones that missed (${G.low.length})</h2></summary><div class="glist">${G.low.map((x) => mini(x, true)).join("")}</div></details>` : ""}`;
  }
  V.genres = () => {
    if (!S.server) return `<div class="panel">Genres needs your PC.</div>`;
    if (S.gone?.busy) return `<section class="cine-hero loading"><div class="cine-inner"><span class="eyebrow">Reading your ${h(S.gone.busy)} films…</span></div></section>`;
    if (S.gone?.recs) { S.gone.recs.forEach((x) => NXI.set(x.id, { ...x, why: [x.short, x.risk].filter(Boolean) })); return genreOne(S.gone); }
    const X = S.gx; if (!X) { loadGenres(); return `<section class="cine-hero loading"><div class="cine-inner"><span class="eyebrow">Breaking down your genres…</span></div></section>`; }
    if (X.error) return `<div class="panel">Couldn't load genres.</div>`;
    return `<section class="hero"><span class="eyebrow">Genres</span><h1>Your genres</h1><div class="row">${ownedPill()}</div><p class="lede small">What works for you in each genre, learned from your ${X.rated.toLocaleString()} ratings, and the unseen films that fit it, from ${X.pool.toLocaleString()} candidates.</p></section>
      <div class="gtiles">${X.genres.map((g, i) => `<button class="gtile" data-genre="${h(g.g)}" style="--i:${i};--h:${hue(g.cover?.id || i)}">
        <span class="gt-bg">${g.cover?.p ? `<img alt="" loading="lazy" src="${IMG}w342${g.cover.p}">` : ""}</span>
        <span class="gt-body"><b>${h(g.label)}</b><span class="small">${fmt(g.avg, 1)}★ avg · ${g.n} seen</span><span class="small gt-w">${g.works.slice(0, 2).map((w) => h(w.label)).join(" · ")}</span></span>
        <span class="gt-vs ${g.vs >= 0 ? "up" : "down"}">${g.vs >= 0 ? "+" : ""}${fmt(g.vs, 1)}</span></button>`).join("")}</div>`;
  };
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest("[data-genre],[data-gback],[data-gmore]"); if (!t) return;
    ev.preventDefault(); ev.stopPropagation();
    if (t.dataset.genre) { S.gShow = 50; return loadGenre(t.dataset.genre); }
    if (t.dataset.gback != null) { S.gone = null; return render(); }
    if (t.dataset.gmore != null) { S.gShow = 999; return render(); }
  }, true);
  V.discover = () => {
    const P = S.b.pantheon || {}, f = S.b.feed, C = S.b.classics || {};
    const modes = [["hub", "For you"], ["pantheon", "Directors you love"], ["kindred", "Similar directors"], ["best", "Top picks"], ["safe", "Safe bets"], ["discovery", "Something different"], ["classics", "Classics"], ["experiments", "Help it learn"], ["auto", "Saved here"], ["lbwl", "Your watchlist"]];
    const blurb = {
      pantheon: "Unseen features by the filmmakers you named, best predicted first, one film per director.",
      kindred: "Filmmakers outside your list whose body of work sits closest to your pantheon. The reason names who they're kin to.",
      best: "Ranked purely by predicted rating, which tested best on films you went on to watch. One per director.",
      safe: "Predicted rating minus half the uncertainty: the fewest duds in testing.",
      discovery: "Predicted above your recent average and far from what you've already seen.",
      experiments: "Chosen to settle an open question about your taste.",
      auto: "Rebuilt every retrain from the lists above.", lbwl: "Films you saved on Letterboxd, ranked by prediction.",
    }[S.disc] || "";
    let body = "";
    if (S.disc === "hub") return discoverHub();
    if (S.disc === "pantheon") body = pickList(P.from_pantheon || []);
    else if (S.disc === "kindred") body = pickList(P.kindred || []);
    else if (S.disc === "classics") body = classicsView(C);
    else if (S.disc === "auto") body = pickList(f.auto_watchlist);
    else if (S.disc === "lbwl") body = pickList(f.your_watchlist);
    else body = pickList(f[S.disc] || []);
    return `<section class="hero"><span class="eyebrow">Discover</span><h1>Find your next film</h1></section>
      <input type="search" id="q" placeholder="Search any film to log or look up" value="${h(S.q)}" autocomplete="off">
      ${S.q.length >= 2 ? searchResults() : ""}
      <div class="section">${seg("disc", modes, S.disc)}${blurb ? `<p class="lede small">${blurb}</p>` : ""}${body}</div>`;
  };
  // ---- Discover: lanes drawn live from the whole pool on the PC, plus things to play with
  const api = async (u, body) => { const r = await fetch(u, body ? { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify(body) } : { cache: "no-store", headers: tokenHeader() }); return r.json(); };
  async function loadDisc(seed) { try { S.dx = await api("api/discover" + (seed ? "?seed=" + seed + ownedQ("&") : ownedQ())); } catch { S.dx = { error: 1 }; } if (S.tab === "discover") render(); }
  const F = { mood: [["any", "Any mood"], ["dark", "Heavy"], ["light", "Light"]], length: [["any", "Any length"], ["short", "Under 100m"], ["mid", "100–140m"], ["long", "Epic"]],
    era: [["any", "Any era"], ["old", "Pre-1960"], ["mid", "60s–80s"], ["new", "90s–00s"], ["now", "2010+"]],
    colour: [["any", "Any look"], ["mono", "Black & white"], ["amber", "Golden"], ["cold", "Cold blue"], ["verdant", "Green"], ["neon", "Neon"], ["crimson", "Red"], ["shadow", "Dark"], ["pastel", "Pastel"]] };
  async function runFind() { const q = new URLSearchParams({ ...S.flt, seed: String(Date.now()), ...(S.owned ? { owned: "1" } : {}) }); S.fx = { busy: 1 }; render(); try { S.fx = await api("api/discover/find?" + q); } catch { S.fx = null; } render(); }
  function playView() {
    const sp = S.spin; const du = S.duel;
    return `<div class="play">
      <div class="playcard spin ${sp?.busy ? "busy" : ""}"><span class="eyebrow">Surprise me</span>
        ${sp?.item ? `<div class="spin-res">${fcard(sp.item, 0)}</div>` : `<p class="small muted">One random film from the thousands that fit you.</p>`}
        <button class="btn primary" data-spin>${sp?.item ? "Spin again" : "Spin"}</button></div>
      <div class="playcard duel"><span class="eyebrow">This or that</span>
        ${du?.a && du?.b ? `<p class="small muted">Which would you rather watch? Your picks nudge every list.</p><div class="duel-row">${[du.a, du.b].map((x, k) => `<button class="duel-opt" data-duelwin="${x.id}" data-duellose="${(k ? du.a : du.b).id}">${poster(x, 120, "w342")}<b>${h(x.t)}</b><span class="small muted">${h([x.y, x.c?.[0]].filter(Boolean).join(" · "))}</span></button>`).join(`<span class="duel-vs">or</span>`)}</div>`
          : `<p class="small muted">Two very different films. Pick one, and the app learns what you're after.</p><button class="btn" data-duelnew>Start</button>`}
        ${du?.n ? `<span class="small muted">${du.n} picked so far</span>` : ""}</div>
    </div>
    <div class="section"><h2>Pick a vibe</h2>${Object.entries(F).map(([k, opts]) => `<div class="chips">${opts.map(([v, l]) => `<button class="chip ${((S.flt || {})[k] || "any") === v ? "on" : ""}" data-flt="${k}" data-fv="${v}">${l}</button>`).join("")}</div>`).join("")}
      ${S.fx?.busy ? `<p class="small muted">Looking…</p>` : S.fx?.items ? (S.fx.items.length ? `<p class="small muted">${S.fx.matched.toLocaleString()} films fit; here are ${S.fx.items.length}. <button class="chip" data-fltgo>Shuffle</button></p>${rail(S.fx.items.map((x, i) => fcard(x, i)).join(""))}` : `<p class="small muted">Nothing fits all of that. Loosen one.</p>`) : ""}</div>`;
  }
  // ---- Rewatch: films you rated 3-5 stars, in rows made for watching together
  async function loadRewatch(seed) { try { S.rw = await api("api/discover/rewatch" + (seed ? "?seed=" + seed : "")); } catch { S.rw = { error: 1 }; } if (S.tab === "rewatch") render(); }
  V.rewatch = () => {
    if (!S.server) return `<section class="hero"><span class="eyebrow">Rewatch</span><h1>Worth seeing again</h1><p class="lede small">Open the app from your PC's address to see this.</p></section>`;
    if (!S.rw) loadRewatch();
    const R = S.rw || {}; const lanes = R.lanes || [];
    lanes.forEach((L) => L.items.forEach((it) => NXI.set(it.id, { ...it, why: [it.short] })));
    return `<div class="pagehead"><section class="hero"><span class="eyebrow">Rewatch</span><h1>Worth seeing again</h1>
        <p class="lede small">Only films you rated 3★ or more, favouring ones you haven't seen in a while. Good for sharing.</p></section>
      <div class="row"><span class="spacer"></span><button class="chip" data-rwshuffle>↻ New picks</button></div></div>
      ${R.error ? `<p class="small muted">Couldn't reach the PC.</p>` : !S.rw ? `<p class="small muted">Picking films…</p>` : ""}
      ${lanes.map((L) => `<div class="hublane"><h3>${h(L.title)}</h3><p class="lede small">${h(L.blurb)}</p>${rail(L.items.map((it, i) => hubCard(it, it.short, i)).join(""))}</div>`).join("")}`;
  };
  document.addEventListener("click", (ev) => { const t = ev.target.closest("[data-rwshuffle]"); if (!t) return; ev.preventDefault(); S.rw = null; loadRewatch(String(Date.now())); render(); });
  function discoverHub() {
    // Discover: six sections, each row with one job. Search on top, section jump chips, play tools at the end.
    laneUsed = new Set();
    if (!S.server) {
      const lanes = hubLanes(); noteShown(lanes.flatMap((L) => L.items.map((x) => x.id)));
      return `<section class="hero"><span class="eyebrow">Discover</span><h1>Find your next film</h1></section>
        <input type="search" id="q" placeholder="Search any film" value="${h(S.q)}" autocomplete="off">${S.q.length >= 2 ? searchResults() : ""}
        ${lanes.map((L) => `<div class="section hublane"><h3>${h(L.title)}</h3><p class="lede small">${h(L.blurb)}</p>${rail(L.items.map((it, i) => hubCard(it, L.why ? L.why(it) : undefined, i)).join(""))}</div>`).join("")}`;
    }
    if (!S.dx) loadDisc();
    const D = S.dx || {}; const lanes = D.lanes || [];
    lanes.forEach((L) => L.items.forEach((it) => { laneUsed.add(it.id); NXI.set(it.id, { ...it, why: [it.short] }); }));
    noteShown(lanes.flatMap((L) => L.items.map((x) => x.id)));
    const secs = [...(D.secs || []), ["play", "Play"]];
    const row = (L) => `<div class="hublane"><h3>${h(L.title)}</h3><p class="lede small">${h(L.blurb)}</p>${rail(L.items.map((it, i) => hubCard(it, it.short, i)).join(""))}</div>`;
    return `<div class="pagehead"><section class="hero"><span class="eyebrow">Discover</span><h1>Find your next film</h1>
        <p class="lede small">${D.owned_only ? `Only the ${D.pool ? D.pool.toLocaleString() + " " : ""}unwatched films already in your Plex: press play tonight.` : `Drawn live from ${D.pool ? D.pool.toLocaleString() : "thousands of"} films that fit you. No film appears twice on this page.`}</p></section>
      <input type="search" id="q" placeholder="Search any film" value="${h(S.q)}" autocomplete="off"></div>
      ${S.q.length >= 2 ? searchResults() : ""}
      <div class="dnav">${secs.map(([k, l]) => `<a class="chip" href="#ds-${k}" data-dsec="${k}">${h(l)}</a>`).join("")}<span class="spacer"></span>${ownedPill()}<button class="chip" data-discshuffle>↻ New picks</button></div>
      ${D.error ? `<p class="small muted">Couldn't reach the PC. Pull to refresh.</p>` : !S.dx ? `<p class="small muted">Picking films…</p>` : ""}
      ${(D.secs || []).map(([k, l]) => `<section class="dsec" id="ds-${k}"><h2 class="dsec-h">${h(l)}</h2>${lanes.filter((L) => L.sec === k).map(row).join("")}</section>`).join("")}
      <section class="dsec" id="ds-play"><h2 class="dsec-h">Play</h2>${playView()}</section>`;
  }
  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("[data-spin],[data-duelnew],[data-duelwin],[data-flt],[data-fltgo],[data-discshuffle],[data-dsec]"); if (!t) return;
    ev.preventDefault(); ev.stopPropagation();
    if (t.dataset.dsec) { document.getElementById("ds-" + t.dataset.dsec)?.scrollIntoView({ behavior: "smooth", block: "start" }); return; }
    if (t.dataset.discshuffle != null) { S.dx = null; loadDisc(String(Date.now())); return render(); }
    if (t.dataset.spin != null) { S.spin = { ...(S.spin || {}), busy: 1 }; render(); try { S.spin = await api("api/discover/surprise?seed=" + Date.now()); } catch { S.spin = null; } if (S.spin?.item) NXI.set(S.spin.item.id, { ...S.spin.item, why: [S.spin.item.short] }); return render(); }
    if (t.dataset.duelwin) { const n = await api("api/discover/duel", { win: Number(t.dataset.duelwin), lose: Number(t.dataset.duellose) }).catch(() => ({})); toast("Noted"); S.duel = { n: n.n }; }
    if (t.dataset.duelnew != null || t.dataset.duelwin) { const n = S.duel?.n; try { S.duel = await api("api/discover/duel?seed=" + Date.now()); } catch { S.duel = null; } if (S.duel && n) S.duel.n = n; return render(); }
    if (t.dataset.flt) { S.flt = { ...(S.flt || {}), [t.dataset.flt]: t.dataset.fv }; return runFind(); }
    if (t.dataset.fltgo != null) return runFind();
  }, true);
  function searchResults() {
    const q = S.q.toLowerCase(), seen = [], pool = [];
    for (const r of S.b.rated) if (r.t.toLowerCase().includes(q) && seen.length < 12) seen.push(r);
    for (const it of POOL.values()) if (String(it.t).toLowerCase().includes(q) && pool.length < 12) pool.push(it);
    const local = new Set([...seen, ...pool].map((x) => x.id)); const live = (S.live || []).filter((x) => !local.has(x.id));
    return `<div class="section"><h3>Results</h3>
      ${seen.length ? `<span class="eyebrow">You've seen</span>${reel(seen)}` : ""}
      ${pool.length ? `<span class="eyebrow">In your recommendation pool</span><div class="plain">${pool.map((it) => pick({ ...it, reasons: [] })).join("")}</div>` : ""}
      ${S.server ? (live.length ? `<span class="eyebrow">Everything else on TMDB</span><div class="plain">${live.map((x) => `<button class="pick" data-film="${x.id}" data-live="1">${poster(x, 64)}<div><b>${h(x.t)}</b> <span class="muted">${h(x.y)}</span><p class="small muted" style="margin:4px 0 0">${h(x.ov)}</p></div></button>`).join("")}</div>` : S.liveQ === S.q ? "" : `<p class="small muted">Searching TMDB…</p>`)
        : `<p class="small muted">Connect through your PC to search every film on TMDB.</p>`}</div>`;
  }
  let liveTimer = null;
  function liveSearch() {
    if (!S.server || S.q.length < 2) return; clearTimeout(liveTimer); const q = S.q;
    liveTimer = setTimeout(async () => { try { const r = await fetch("api/search?q=" + encodeURIComponent(q), { headers: tokenHeader() }); const d = await r.json(); if (S.q === q) { S.live = d.results || []; S.liveQ = q; render(); } } catch { /* offline */ } }, 350);
  }
  function classicsView(C) {
    const you = C.you || {}; const items = (C.items || []).filter((it) => !excluded().has(it.id));
    const card = (it) => { const p = pred(it); const open = S.open["c:" + it.id];
      return `<div class="plain" style="margin-bottom:10px"><button class="pick" data-film="${it.id}">${poster(it, 64)}<div style="min-width:0"><div class="top"><b>${h(it.t)} <span class="muted">${h(it.y)}</span></b><span class="num">${fmt(p.mu, 1)}★</span></div>
        <div class="small muted">${h(it.dir?.[0] || "")} · ${h(it.decade)} · ${pct(it.p3)} chance of 3★+</div>
        <ul class="why-list">${it.bridges.map((b) => `<li>if ${h(b.t)} (${fmt(b.r, 1)}★) worked${b.common.length ? `: ${h(b.common.join(", "))}` : ""}</li>`).join("")}</ul></div></button>
        <button class="btn ghost" data-cnote="${it.id}" style="margin:0 12px 12px">${open ? "Hide" : "Before you press play"}</button>
        ${open ? `<div class="detail">${it.notes.map((n) => `<p class="note-era">${h(n)}</p>`).join("")}</div>` : ""}</div>`; };
    const gw = items.filter((i) => i.path === "gateway"), dp = items.filter((i) => i.path !== "gateway");
    return `<div class="panel small">You've rated ${you.n_old || 0} films from before 1970 (avg ${fmt(you.avg_old, 2)}★). ${(you.by_decade || []).map((d) => `${h(d.d)}: ${d.n} at ${fmt(d.avg, 1)}★`).join(" · ")}. ${h(you.bw_note || "")}</div>
      ${you.best_old?.length ? `<span class="eyebrow">Older films you already loved</span>${reel(you.best_old)}` : ""}
      <p class="small muted">${h(C.method || "")}</p>
      ${gw.length ? `<h3>Start here</h3>${gw.map(card).join("")}` : ""}${dp.length ? `<h3>Deeper cuts</h3>${dp.map(card).join("")}` : ""}`;
  }

  // ---------------------------------------------------------------- FAVORITES
  const LIMIT = {};
  const lim = (key, d) => LIMIT[key] || d;
  const moreBtn = (key, shown, total, d, step = 40) => shown < total ? `<button class="btn more" data-more="${key}" data-cur="${shown}" data-step="${step}">Show ${Math.min(step, total - shown)} more · ${total - shown} left</button>` : "";
  V.favorites = () => {
    const F = S.b.favorites; if (!F || !F.roles) return `<div class="panel">Retrain on your PC to build your favorites.</div>`;
    const segs = [["chart", "Your top 25"], ["stars", "Five stars"], ["director", "Directors"], ["cast", "Actors"], ["composer", "Composers"], ["dop", "Cinematographers"], ["editor", "Editors"]];
    const title = S.fav === "chart" ? "Your all-time top 25" : S.fav === "stars" ? "The films you rated highest" : (S.favDir === "low" ? "Who you rate lowest" : "Who you rate highest");
    const body = S.fav === "chart" ? favChart(F) : S.fav === "stars" ? favStars(F) : favPeople(F, S.fav);
    return `<section class="hero"><span class="eyebrow">Favorites</span><h1>${title}</h1></section>${seg("fav", segs, S.fav)}${body}`;
  };
  const filmMeta = (x) => [x.dir?.[0], x.c?.[0], x.rt ? x.rt + " min" : "", x.nv > 1 ? `seen ${x.nv}×` : ""].filter(Boolean).map(h).join(" · ");
  function favChart(F) {
    const C = F.chart; if (!C) return `<div class="panel small">There's no list called “All Time Top 25” in your Letterboxd export. Make or rename one on Letterboxd, then sync.</div>`;
    const it = C.items, st = C.stats, pod = it.slice(0, 3), rest = it.slice(3);
    const allFive = st.fives === it.length;
    return `<p class="lede small">${h(C.title)}${C.as_of ? " · " + h(C.as_of) : ""}. Your own order from Letterboxd. Tap any film to log or revisit it.</p>
      <div class="podium">${pod.map((x) => `<button class="pod p${x.pos}" data-film="${x.id}">${poster(x, 0, "w342")}<span class="rk">${x.pos}</span><div class="pt"><b>${h(x.t)}</b><span class="small muted">${h(x.y)} · ${h(x.dir?.[0] || "")}</span>${x.pos === 1 && x.q ? `<span class="small q">“${h(x.q)}”</span>` : ""}<span class="gold">${fmt(x.r, 1)}★${x.nv > 1 ? ` · seen ${x.nv}×` : ""}</span></div></button>`).join("")}</div>
      <div class="plain">${rest.map((x) => `<button class="c25" data-film="${x.id}"><span class="rk">${x.pos}</span>${poster(x, 52)}<div style="min-width:0"><b>${h(x.t)}</b> <span class="muted small">${h(x.y)}</span><div class="small muted">${filmMeta(x)}</div>${x.q ? `<div class="small q">“${h(x.q)}”</div>` : ""}</div><span class="gold">${fmt(x.r, 1)}★</span></button>`).join("")}</div>
      ${C.missing?.length ? `<p class="small muted">Not matched to your ratings: ${C.missing.map((m) => `#${m.pos} ${h(m.t)}`).join(", ")}.</p>` : ""}
      <div class="section"><h2>What your top 25 says</h2>
        <div class="stats"><div class="stat"><b>${st.avg_year}</b><span>average release year</span></div><div class="stat"><b>${st.avg_runtime ?? "–"}m</b><span>average runtime</span></div><div class="stat"><b>${fmt(st.crowd_avg, 1)}</b><span>crowd average /10 (TMDB)</span></div></div>
        <div class="stats"><div class="stat"><b>${st.rewatched}/${it.length}</b><span>seen more than once</span></div><div class="stat"><b>${st.pantheon}/${it.length}</b><span>by your pantheon</span></div><div class="stat"><b>${st.fives}/${it.length}</b><span>rated five stars</span></div></div>
        <div class="panel stack small">
          <span>${allFive ? "Every film on it is a five-star rating, so the order is pure preference: your ratings can't separate them, only the list can." : `Your order and your ratings ${st.position_vs_rating != null && st.position_vs_rating > 0.4 ? "line up closely" : "only loosely agree"}.`}
          ${st.position_vs_crowd != null ? ` Your order versus the crowd's scores: rank correlation ${sgn(st.position_vs_crowd, 2)}. ${Math.abs(st.position_vs_crowd) < 0.3 ? "Your ranking has almost nothing to do with consensus." : st.position_vs_crowd > 0 ? "You and the crowd broadly agree on the order." : "You rank the crowd's favourites lower."}` : ""}</span>
          <span><b>Decades:</b> ${st.decades.map(([d, n]) => `${h(d)} ${n}`).join(" · ")}</span>
          <span><b>Countries:</b> ${st.countries.map(([c, n]) => `${h(c)} ${n}`).join(" · ")}</span>
          <span><b>Genres:</b> ${st.genres.map(([g, n]) => `${h(g)} ${n}`).join(" · ")}</span>
          ${st.repeat_directors.length ? `<span><b>Twice on the list:</b> ${st.repeat_directors.map(([d, n]) => `${h(d)} (${n})`).join(", ")}. Everyone else appears once.</span>` : ""}</div>
        ${st.model_surprise?.length ? `<div class="panel stack small"><span class="eyebrow">Where you outran the model</span>${st.model_surprise.map((m) => `<button class="row" data-film="${m.id}" style="background:none;border:0;padding:0;text-align:left"><b>${h(m.t)}</b><span class="spacer"></span><span class="muted">blind estimate ${fmt(5 - m.gap, 1)}★ → you ${sgn(m.gap, 1)}</span></button>`).join("")}<span class="muted">Estimated without seeing your rating. These are the films your taste profile least explains.</span></div>` : ""}</div>
      ${C.since?.length ? `<div class="section"><h2>Contenders</h2><p class="lede small">Five-star films you've watched since this list was last updated. Any of them for the 25?</p>${reel(C.since)}</div>` : ""}
      ${C.url ? `<a class="linkbtn" href="${h(C.url)}" target="_blank" rel="noopener">Open the list on Letterboxd ↗</a>` : ""}`;
  }
  function favStars(F) {
    const halls = F.halls || []; const fv = F.five_vs_four || {};
    const trait = (t) => h(t.replace(/^(genre|country|decade|theme|runtime): /, ""));
    const hallView = (H) => {
      const cls = H.star === 5 ? "five" : H.star === 4.5 ? "h45" : "h4"; const key = "hall" + H.star;
      const n = lim(key, H.star === 5 ? 60 : 24); const films = H.ids.slice(0, n).map((id) => RATED.get(id)).filter(Boolean);
      const badge = (id) => H.rank25?.[id] ? `<span class="badge">#${H.rank25[id]}</span>` : H.rank100?.[id] ? `<span class="badge alt">${H.rank100[id]}</span>` : "";
      const stars = H.star === 5 ? "★★★★★" : H.star === 4.5 ? "★★★★½" : "★★★★";
      return `<section class="hall ${cls}"><div class="hall-head"><span class="hstars">${stars}</span><h2>${H.n} ${H.star === 5 ? "five-star films" : H.star === 4.5 ? "at four and a half" : "at four stars"}</h2>
          <p class="small muted">${pct(H.share)} of everything you've rated · ${H.rewatched} rewatched · average ${H.avg_runtime ?? "–"} min · crowd ${fmt(H.crowd_avg, 1)}/10 · ${H.pantheon} by your pantheon${H.star === 5 ? " · ordered by your top 25, then top 100, then rewatches" : ""}</p></div>
        <div class="hall-grid">${films.map((f) => `<button class="tile" data-film="${f.id}" aria-label="${h(f.t)}">${poster(f, 0, H.star === 5 ? "w154" : "w92")}${badge(f.id)}<span class="tt">${h(f.t)}</span></button>`).join("")}</div>
        ${moreBtn(key, films.length, H.ids.length, n, H.star === 5 ? 60 : 48)}
        <details class="panel small"><summary>What's in it</summary><div class="stack" style="margin-top:8px">
          ${H.directors.length ? `<span><b>Directors:</b> ${H.directors.map(([d, c]) => `${h(d)} ×${c}`).join(" · ")}</span>` : ""}
          <span><b>Decades:</b> ${H.decades.map(([d, c]) => `${h(d)} ${c}`).join(" · ")}</span>
          <span><b>Countries:</b> ${H.countries.map(([d, c]) => `${h(d)} ${c}`).join(" · ")}</span>
          <span><b>When you gave them:</b> ${H.by_year.map(([y, c]) => `${h(y)} ${c}`).join(" · ")}</span></div></details></section>`;
    };
    const five = halls.find((x) => x.star === 5);
    return `${five ? hallView(five) : ""}
      ${fv.up?.length ? `<div class="section"><h2>What makes a five, not a four</h2><p class="lede small">Traits that turn up noticeably more (or less) often in your five-star films than in your 4 and 4.5★ films. Only differences unlikely to be chance are shown.</p>
        <div class="plain">${fv.up.map((t) => `<div class="trait-row" style="grid-template-columns:1fr auto"><div class="nm"><b>${trait(t.t)}</b><span>${pct(t.five)} of your fives · ${pct(t.near)} of your 4–4.5★</span></div><span class="num" style="color:var(--gold)">${(t.five / Math.max(t.near, 0.001)).toFixed(1)}×</span></div>`).join("")}
        ${(fv.down || []).map((t) => `<div class="trait-row" style="grid-template-columns:1fr auto"><div class="nm"><b>${trait(t.t)}</b><span>${pct(t.five)} of your fives · ${pct(t.near)} of your 4–4.5★</span></div><span class="num" style="color:var(--bad)">${(t.five / Math.max(t.near, 0.001)).toFixed(1)}×</span></div>`).join("")}</div></div>` : ""}
      ${halls.filter((x) => x.star !== 5).map(hallView).join("")}`;
  }
  function favPeople(F, role) {
    const R = F.roles[role]; if (!R?.rows?.length) return `<div class="panel small">Not enough films per person yet.</div>`;
    const low = S.favDir === "low", min = Number(S.favMin); const byId = new Map(R.rows.map((r) => [r.id, r]));
    let rows = (low ? R.bottom.map((id) => byId.get(id)) : R.rows).filter((r) => r && r.n >= min);
    const q = S.q.toLowerCase(); if (q) rows = R.rows.filter((r) => r.name.toLowerCase().includes(q) && r.n >= min);
    const key = `fp:${role}:${S.favDir}:${min}:${q}`, n = lim(key, 25); const shown = rows.slice(0, n);
    const sc = R.rows.map((r) => (low ? r.score_low : r.score)), lo = Math.min(...sc), hi = Math.max(...sc);
    const meter = (r) => `<div class="meter"><i style="left:${(((low ? r.score_low : r.score) - lo) / (hi - lo || 1)) * 100}%"></i></div>`;
    return `<div class="lead"><div><p class="lede small">${R.n_people} ${h(R.label.toLowerCase())} you've rated four or more films by, against your overall average of ${fmt(F.your_mean, 2)}★. ${low ? "Least liked: they need to be reliably poor, not just one bad night." : "Ranked by a confidence-adjusted average, so steady excellence beats a lucky handful."} Tap a name for the full case.</p>
      <div class="row">${seg("favdir", [["top", "Most loved"], ["low", "Least liked"]], S.favDir)}${seg("favmin", [["4", "4+ films"], ["5", "5+ films"]], String(S.favMin))}</div>
      <input type="search" id="fq" placeholder="Find ${/^[aeiou]/i.test(R.noun) ? "an" : "a"} ${h(R.noun)}" value="${h(S.q)}" autocomplete="off"></div>
      <div class="panel">${peerHist(R, shown.slice(0, 10), low)}</div></div>
      <div class="plain">${shown.map((r, k) => { const open = S.open[`fp:${role}:${r.id}`];
        return `<button class="prow${k < 3 && !q ? " top3" : ""}${low ? " low" : ""}" data-fp="${role}:${r.id}" aria-expanded="${!!open}"><span class="rk">${k + 1}</span><div class="nm"><b>${r.pantheon ? `<span class="star">★</span> ` : ""}${h(r.name)}</b><span>${r.n} films · avg ${fmt(r.mean, 2)}★ · ${pct(r.hit4)} at 4★+</span>${meter(r)}</div><div class="sc"><b>${fmt(low ? r.score_low : r.score, 2)}</b><small>${low ? "bottom " + Math.max(1, Math.round((1 - r.pct) * 100)) + "%" : "top " + Math.max(1, Math.round((1 - r.pct) * 100)) + "%"}</small></div></button>${open ? fpDetail(role, r) : ""}`; }).join("") || `<div class="empty">No one matches.</div>`}</div>
      ${moreBtn(key, shown.length, rows.length, 25)}
      <details class="panel small"><summary>How the ranking works</summary><p style="margin:8px 0 0">${h(F.method)}</p></details>`;
  }
  function peerHist(R, shown, low) {
    const sc = R.rows.map((r) => (low ? r.score_low : r.score)); const lo = Math.floor(Math.min(...sc) * 10) / 10, hi = Math.ceil(Math.max(...sc) * 10) / 10;
    const nb = Math.max(1, Math.round((hi - lo) / 0.1)); const c = new Array(nb).fill(0); const hit = new Set();
    const bin = (v) => Math.min(nb - 1, Math.max(0, Math.floor((v - lo) / 0.1)));
    sc.forEach((v) => c[bin(v)]++); shown.forEach((r) => hit.add(bin(low ? r.score_low : r.score)));
    const w = 340, H = 96, mx = Math.max(...c), bw = (w - 8) / nb;
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="All ${R.n_people} ${h(R.label)} by adjusted score">`;
    c.forEach((n, i) => { const bh = (n / mx) * (H - 30); s += `<rect class="${hit.has(i) ? "barhi" : "barfill"}" x="${4 + i * bw + 0.5}" y="${H - 18 - bh}" width="${Math.max(1, bw - 1)}" height="${bh}" rx="1"/>`; });
    s += `<text x="4" y="${H - 4}">${lo.toFixed(1)}★</text><text x="${w - 4}" y="${H - 4}" text-anchor="end">${hi.toFixed(1)}★</text><text x="${w / 2}" y="${H - 4}" text-anchor="middle">all ${R.n_people} ${h(R.label.toLowerCase())} · highlighted: your ${low ? "bottom" : "top"} 10</text>`;
    return s + "</svg>";
  }
  function ratingDots(films, M) {
    const cnt = {}; films.forEach(([, r]) => (cnt[r] = (cnt[r] || 0) + 1)); const mx = Math.max(...Object.values(cnt));
    const w = 340, H = mx * 9 + 30, x = (v) => 14 + ((v - 0.5) / 4.5) * (w - 28); const k = {};
    let s = `<svg class="chart" viewBox="0 0 ${w} ${H}" role="img" aria-label="Your rating of each of their films"><line class="grid" x1="14" x2="${w - 14}" y1="${H - 17}" y2="${H - 17}"/>`;
    for (let v = 1; v <= 5; v++) s += `<text x="${x(v)}" y="${H - 3}" text-anchor="middle">${v}★</text>`;
    s += `<line class="ref" x1="${x(M)}" x2="${x(M)}" y1="2" y2="${H - 17}"/><text x="${x(M) + 4}" y="10">your avg</text>`;
    films.forEach(([, r]) => { k[r] = (k[r] || 0) + 1; s += `<circle class="${r >= 4 ? "pos" : r <= 2.5 ? "neg" : "pt"}" cx="${x(r)}" cy="${H - 17 - k[r] * 9 + 3}" r="3.6"/>`; });
    return s + "</svg>";
  }
  function fpDetail(role, r) {
    const F = S.b.favorites; const films = (r.films || []).map(([id, rt]) => { const f = RATED.get(id); return f ? { ...f, r: rt } : null; }).filter(Boolean);
    if (!r.why) return `<div class="fpdetail small muted">${r.n} films, average ${fmt(r.mean, 2)}★ (±${fmt(r.sd, 1)}), ${pct(r.hit4)} at 4★ or higher. Full analysis is kept for each list's top 40 and bottom 30; search finds everyone else.</div>`;
    const a = r.adjusted;
    return `<div class="fpdetail">
      <div class="stats"><div class="stat"><b>${fmt(r.mean, 2)}</b><span>your average (${r.n} films)</span></div><div class="stat"><b>${fmt(S.favDir === "low" ? r.score_low : r.score, 2)}</b><span>confidence-adjusted</span></div><div class="stat"><b>${S.favDir === "low" ? "bottom " + Math.max(1, Math.round((1 - r.pct) * 100)) : "top " + Math.max(1, Math.round((1 - r.pct) * 100))}%</b><span>of ${F.roles[role].n_people} ${h(F.roles[role].label.toLowerCase())}</span></div></div>
      <div class="stats"><div class="stat"><b>${sgn(r.vs_usual, 2)}</b><span>vs your usual at the time</span></div><div class="stat"><b>${sgn(r.vs_crowd, 2)}</b><span>vs their crowd reputation</span></div><div class="stat"><b>${a ? sgn(a[0], 2) : "–"}</b><span>${a ? "their own effect in the model" : "not a model feature"}</span></div></div>
      <div class="panel">${ratingDots(r.films, F.your_mean)}</div>
      <ul class="why-list">${r.why.map((x) => `<li>${h(x)}</li>`).join("")}</ul>
      ${r.quote ? `<div class="stack" style="gap:4px"><p class="big-quote">“${h(r.quote.q)}”</p><button class="small muted" data-film="${r.quote.id}" style="background:none;border:0;text-align:left;padding:0 0 0 15px">${h(RATED.get(r.quote.id)?.t || "")}</button></div>` : ""}
      ${r.partners?.length ? `<div class="chips">${r.partners.map((p) => `<span class="chip">with ${h(p.name)} · ${p.n} films · ${fmt(p.avg, 1)}★</span>`).join("")}</div>` : ""}
      <span class="eyebrow">Every film, your rating</span>${reel(films)}
      ${(() => { const pr = (S.b.people[role] || []).find((x) => x.id === r.id); return pr?.unseen?.length ? `<span class="eyebrow">Unseen, predicted for you</span>${reel(laneItems(pr.unseen, 16), (x) => `<span class="small muted">${fmt(pred(x).mu, 1)}★</span>`)}` : ""; })()}
      ${S.server ? `<div class="row small"><span class="muted">Recommend more or less of ${h(r.name)}:</span>${ruleBtns("person:" + r.name, r.name)}</div>` : ""}</div>`;
  }

  // ---------------------------------------------------------------- PROFILE
  V.profile = () => {
    const P = S.b.profile, st = P.stats, PA = S.b.pantheon || {};
    return `<section class="hero"><span class="eyebrow">${h(S.b.meta.user)}</span><h1>Who you are as a viewer</h1>
        <p class="lede">${st.n.toLocaleString()} films, ${st.fives} at five stars. You rate ${pct(st.share4)} of what you watch 4★ or higher. Beyond the US you watch most from ${h(st.top_countries.join(", "))}.</p></section>
      <div class="split">${P.favorites.length ? `<div class="section"><h2>Your four</h2>${reel(P.favorites)}</div>` : ""}
      <div>${controlsView()}</div></div>
      <div class="section"><h2>What it believes about you</h2><p class="lede small">Learned from your ratings: the traits that lift them most after accounting for everything else. If it's wrong, say so: <b>Not me</b> cancels it out, More and Less push it further.</p>
        <div class="cards">${P.defining.map((d) => beliefRow(d, "def")).join("")}</div></div>
      ${P.trusted.length ? `<div class="section"><h2>Filmmakers you trust most</h2><div class="cards">${P.trusted.map((t) => `<div class="panel stack"><div class="row"><b>${h(t.name)}</b><span class="spacer"></span><span class="small muted">${t.n} films · ${fmt(t.mean, 2)}★</span>${ruleBtns("person:" + t.name, t.name)}</div>${reel(t.films)}</div>`).join("")}</div></div>` : ""}
      <div class="split">${PA.members?.length ? `<div class="section"><h2>Directors you love</h2><p class="lede small">${PA.members.length} filmmakers you named. ${PA.signature?.length ? "What unites them: " + h(PA.signature.slice(0, 6).join(", ")) + "." : ""}</p><button class="btn" data-tab="forme" data-taste-go="pantheon">Explore your pantheon</button></div>` : ""}
      ${P.fives.length ? `<div class="section"><h2>Recent five-star films</h2>${reel(P.fives.slice(0, 20))}</div>` : ""}</div>
      ${P.words.length ? `<div class="section"><h2>In your own words</h2><div class="cards">${P.words.map((w) => `<div class="stack" style="gap:6px"><p class="big-quote">“${h(w.q)}”</p><button class="small muted" data-film="${w.id}" style="background:none;border:0;text-align:left;padding:0 0 0 15px">${h(w.t)} · ${fmt(w.r, 1)}★</button></div>`).join("")}</div></div>` : ""}
      ${P.aversions.length ? `<div class="section"><h2>What it thinks doesn't work for you</h2><div class="cards">${P.aversions.map((a) => beliefRow(a, "av")).join("")}</div></div>` : ""}
      <div class="section"><h2>Your scale</h2><div class="panel">${histogram(S.b.rated.map((r) => myRating(r.id) ?? r.r))}</div></div>`;
  };

  // ---------------------------------------------------------------- TASTE
  V.taste = () => {
    const tabs = [["pantheon", "Favourite directors"], ["traits", "Themes & styles"], ["lenses", "Lenses"], ["ambition", "Ambition"], ["negative", "Dislikes"], ["drift", "Drift"], ["reviews", "Your words"], ["hypotheses", "Open questions"]];
    const b = S.b; let body = "";
    if (S.taste === "pantheon") {
      const P = b.pantheon || {};
      body = `<div class="section"><h2>Your pantheon's signature</h2><p class="lede small">What's distinctly more common in your pantheon's films than in cinema at large.</p><div class="chips">${(P.signature || []).map((t) => `<span class="chip good">${h(t)}</span>`).join("")}</div></div>
        <div class="section"><h2>Families</h2><p class="lede small">Your filmmakers grouped by the character of their work (who made it plus themes and style), with how you rate each family.</p>
        ${(P.families || []).map((f) => `<div class="panel fam"><div class="row"><b>${h(f.traits.slice(0, 3).join(" · "))}</b><span class="spacer"></span><span class="num">${fmt(f.avg, 2)}★</span></div><div class="names">${h(f.directors.join(", "))}</div><span class="small muted">${f.n} filmmakers · ${f.n_rated} of their films rated</span></div>`).join("")}</div>
        <div class="section"><h2>Every filmmaker</h2><div class="plain">${(P.members || []).map((m) => { const open = S.open["pm:" + m.id];
          return `<button class="person" data-pm="${m.id}" style="grid-template-columns:1fr 70px"><div class="nm"><b>${h(m.name)}</b><span>${m.n_rated ? `${m.n_rated} rated · avg ${fmt(m.avg, 2)}★` : "none rated yet"} · ${m.unseen.length} unseen</span></div><span class="ef">${m.avg != null ? fmt(m.avg, 1) + "★" : ""}</span></button>
          ${open ? `<div class="pdetail">${m.films.length ? reel(m.films) : ""}${m.unseen.length ? `<span class="eyebrow">Unseen, predicted</span>${reel(m.unseen, (x) => `<span class="small muted">${fmt(x.mu, 1)}★</span>`)}` : ""}</div>` : ""}`; }).join("")}</div></div>
        <p class="small muted">${h(P.method || "")}</p>`;
    } else if (S.taste === "traits") {
      const kinds = ["All", ...new Set((b.traits || []).map((t) => t.kind))];
      const rows = (b.traits || []).filter((t) => S.traitKind === "All" || t.kind === S.traitKind);
      body = `<p class="lede small">Everything you've watched, by theme, mood, form, genre, country and era: how you rate it compared with your average. Tap any for films and what to watch next.</p>${seg("tk", kinds.map((k) => [k, k]), S.traitKind)}
        <div class="plain">${rows.map((t) => `<button class="trait-row" data-trait="${h(t.col)}"><div class="nm"><b>${h(t.label)}</b><span>${h(t.kind)} · ${t.n} films · avg ${fmt(t.avg, 2)}★${t.status === "robust" ? " · confirmed" : ""}</span></div><div class="diffbar"><i class="${t.diff >= 0 ? "p" : "n"}" style="width:${Math.min(50, Math.abs(t.diff) * 40)}%"></i></div><span class="num" style="text-align:right">${sgn(t.diff, 2)}</span></button>`).join("")}</div>`;
    } else if (S.taste === "lenses") {
      const names = { formal: "Formal filmmaking", atmosphere: "Atmosphere", thematic: "Emotion & theme", authorship: "Authorship", performance: "Performers", keywords: "Crowd keywords", genre: "Genre", era: "Era", origin: "Origin", consensus: "Crowd consensus", narrative: "Synopsis themes", context: "Viewing context" };
      body = `<p class="lede small">Effects are adjusted for everything else in the model, with 90% intervals. Associations, not causes.</p>` + Object.keys(names).filter((k) => b.lenses[k]).map((k) => { const L = b.lenses[k]; const rows = [...L.positive.slice(0, 6), ...L.negative.slice(0, 6).reverse()];
        return `<div class="section"><h2>${h(names[k])}</h2><div class="panel">${effectChart(rows)}</div><details class="panel"><summary>Films behind it</summary><div class="stack" style="margin-top:10px">${rows.map((e) => `<div><div class="row"><b>${h(e.label)}</b>${tier(e.tier)}<span class="status ${e.status}">${e.status}</span></div>${reel(e.effect > 0 ? e.top : e.bottom)}</div>`).join("")}</div></details></div>`; }).join("");
    } else if (S.taste === "ambition") {
      const a = b.ambition;
      body = `<div class="section"><h2>When experimentation works</h2><p class="lede small">${h(a.definition)} ${a.n_experimental} rated (avg ${a.mean_experimental}★ vs ${a.mean_other}★).</p><div class="panel">${effectChart(a.interactions.map((i) => ({ label: "+ " + i.modulator, effect: i.interaction, ci: i.ci, status: i.status })))}</div>
        <h3>Experimental films you loved</h3>${reel(a.loved)}<h3>…and ones that didn't work</h3>${reel(a.disliked)}</div>`;
    } else if (S.taste === "negative") {
      const n = b.negative;
      body = `<div class="section"><h2>What shows up in your low ratings</h2><div class="panel">${effectChart(n.low_profile.slice(0, 12).map((r) => ({ label: r.label, effect: -r.log_odds, ci: [-r.ci[1], -r.ci[0]], status: "robust" })))}</div></div>
        <div class="section"><h2>Contradictions</h2><p class="lede small">Near-identical on paper, at least two stars apart.</p><div class="panel">${n.contradictions.slice(0, 14).map((p) => `<div class="pair"><button class="side" data-film="${p.liked.id}" style="background:none;border:0;text-align:left;padding:0">${poster(p.liked, 40)}<div><b class="r" style="color:var(--accent)">${fmt(p.liked.r, 1)}★</b><br>${h(p.liked.t)}</div></button><div class="vs">vs</div><button class="side" data-film="${p.disliked.id}" style="background:none;border:0;text-align:left;padding:0">${poster(p.disliked, 40)}<div><b class="r" style="color:var(--bad)">${fmt(p.disliked.r, 1)}★</b><br>${h(p.disliked.t)}</div></button><div class="small muted" style="grid-column:1/-1">${p.separating_features.length ? "Separated by: " + p.separating_features.map((s) => h(s.label)).join(", ") : "Nothing in the data separates these."}</div></div>`).join("")}</div></div>
        <div class="section"><h2>You versus the crowd</h2><h3>Acclaimed films you disliked</h3>${reel(n.crowd.acclaimed_you_disliked.slice(0, 12))}<h3>Films you rate far above the crowd</h3>${reel(n.crowd.you_rate_above_crowd.slice(0, 12))}</div>`;
    } else if (S.taste === "drift") {
      const d = b.drift;
      body = `<div class="section"><h2>Standards versus choices</h2><p class="lede small">${h(d.note)}</p><div class="panel">${lineChart(d.quarters)}<div class="legend"><span><i style="background:var(--accent)"></i>raw average</span><span><i style="background:var(--cool)"></i>adjusted for which films</span></div></div>
        <div class="panel small">${d.rerated.n} films re-rated after logging (${d.rerated.down} down, ${d.rerated.up} up).</div></div>`;
    } else if (S.taste === "reviews") {
      const r = b.reviews;
      body = `<div class="section"><h2>What your reviews say</h2><p class="lede small">${h(r.method)}</p><div class="panel">${hbars(r.aspects.map((a) => ({ k: a.aspect, v: a.corr_sentiment_rating ?? 0 })), (v) => "r " + fmt(v, 2))}</div>
        ${r.aspects.map((a) => `<details class="panel"><summary>${h(a.aspect)}</summary>${a.praise.map((q) => `<blockquote>“${h(q.q)}” · ${h(q.film)}, ${fmt(q.r, 1)}★</blockquote>`).join("")}${a.criticism.map((q) => `<blockquote>“${h(q.q)}” · ${h(q.film)}, ${fmt(q.r, 1)}★</blockquote>`).join("")}</details>`).join("")}</div>`;
    } else if (S.taste === "hypotheses") {
      const exps = b.feed.experiments;
      body = `<div class="section"><h2>Open questions about your taste</h2>${b.hypotheses.map((x) => { const tests = exps.filter((e) => e.hypothesis?.id === x.id);
        return `<div class="panel stack"><div class="row"><span class="status ${x.status}">${x.status}</span>${tier(x.tier)}</div><b>${h(x.statement)}</b><span class="small muted">Estimate ${sgn(x.effect)}★ [${sgn(x.ci[0])}, ${sgn(x.ci[1])}] from ${x.n} films.</span>${tests.length ? reel(tests) : ""}</div>`; }).join("")}</div>`;
    }
    if (S.tasteBare) return body;
    return `<section class="hero"><span class="eyebrow">Taste</span><h1>Themes, styles &amp; your pantheon</h1></section>${seg("taste", tabs, S.taste)}${body}`;
  };

  // ---------------------------------------------------------------- DIRECTORS
  V.directors = () => {
    const roles = [["director", "Directors"], ["dop", "Cinematographers"], ["composer", "Composers"], ["writer", "Writers"], ["editor", "Editors"], ["cast", "Actors"]];
    let rows = S.b.people[S.role] || []; const q = S.q.toLowerCase(); const dkey = `dir:${S.role}:${q}:${S.pantheonOnly}`;
    if (q) rows = rows.filter((r) => r.name.toLowerCase().includes(q));
    if (S.role === "director" && S.pantheonOnly) rows = rows.filter((r) => r.pantheon);
    const ext = 1.2, bar = (r) => { const x = (v) => 4 + ((Math.max(-ext, Math.min(ext, v)) + ext) / (2 * ext)) * 112;
      return `<svg viewBox="0 0 120 14" width="120" height="14" aria-hidden="true"><line x1="60" x2="60" y1="0" y2="14" stroke="var(--line)"/><line x1="${x(r.ci[0])}" x2="${x(r.ci[1])}" y1="7" y2="7" stroke="var(--muted)"/><circle cx="${x(r.effect)}" cy="7" r="4" fill="${r.effect >= 0 ? "var(--accent)" : "var(--bad)"}"/></svg>`; };
    return `<section class="hero"><span class="eyebrow">Authorship</span><h1>Directors &amp; crew</h1><p class="lede small">How far above or below your baseline you rate their work, shrunk toward zero when there are few films. ★ marks your pantheon.</p></section>
      ${seg("role", roles, S.role)}${S.role === "director" ? `<label class="toggle"><input type="checkbox" id="ponly" ${S.pantheonOnly ? "checked" : ""}> Favourites only</label>` : ""}
      <input type="search" id="pq" placeholder="Filter by name" value="${h(S.q)}" autocomplete="off">
      <div class="plain">${rows.slice(0, lim(dkey, 40)).map((r) => { const open = S.open[`${S.role}:${r.id}`];
        return `<button class="person" data-person="${r.id}" aria-expanded="${!!open}"><div class="nm"><b>${r.pantheon ? `<span class="star">★</span> ` : ""}${h(r.name)}</b><span>${r.n} films · avg ${fmt(r.mean, 2)}★</span></div>${bar(r)}<span class="ef">${sgn(r.effect)}</span></button>
        ${open ? personDetail(r) : ""}`; }).join("")}</div>${moreBtn(dkey, Math.min(rows.length, lim(dkey, 40)), rows.length, 40)}`;
  };
  const personDetail = (r) => `<div class="pdetail">${reel(r.films)}${r.unseen?.length ? `<h3>Unseen, predicted</h3>${reel(r.unseen, (x) => `<span class="small muted">${fmt(x.mu, 1)}★</span>`)}` : ""}</div>`;

  // ---------------------------------------------------------------- LAB
  // ---------------------------------------------------------------- Plex health
  let healthTimer = null;
  async function refreshHealth() {
    clearTimeout(healthTimer);
    if (!S.server) return;
    try {
      const r = await fetch("api/plex/health", { cache: "no-store", headers: tokenHeader() });
      S.health = r.ok ? await r.json() : { error: (await r.json().catch(() => ({}))).error || `HTTP ${r.status}` };
    } catch { S.health = { error: "Can't reach your PC" }; }
    if (!S.auto || Date.now() - (S.autoT || 0) > 60000) await refreshAuto(false);
    if (S.tab === "health") { render(); healthTimer = setTimeout(refreshHealth, 15000); }
  }
  async function refreshAuto(paint = true) {
    try { const r = await fetch("api/plex/autopilot", { cache: "no-store", headers: tokenHeader() }); if (r.ok) { S.auto = await r.json(); S.autoT = Date.now(); } } catch { /* offline */ }
    if (paint && S.tab === "health") render();
  }
  async function autoPost(body) {
    try { const r = await fetch("api/plex/autopilot", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify(body) });
      const d = await r.json(); if (d.msg) toast(d.msg); else if (d.error) toast(d.error); } catch { toast("Can't reach your PC"); }
    S.autoT = 0; return refreshAuto(true);
  }
  function autoView() {
    const a = S.auto; if (!a) return "";
    if (a.error) return `<div class="section"><h2>Autopilot</h2><div class="panel small">${h(a.error)}</div></div>`;
    const s = a.settings, ago = (t) => { const m = Math.round((Date.now() / 1000 - t) / 60); return m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`; };
    const num = (k, label, step, min, max) => `<label class="aset"><span class="small muted">${label}</span><input type="number" data-auto="${k}" value="${s[k]}" step="${step}" min="${min}" max="${max}"></label>`;
    const st = { done: "in Plex", in_plex: "already in Plex", failed: "no release found", cancelled: "cancelled" };
    return `<div class="section"><h2>Autopilot: builds your Plex for you</h2>
      <div class="panel"><div class="row"><label class="row"><input type="checkbox" data-auto="enabled" ${s.enabled ? "checked" : ""}> <b>${s.enabled ? "On" : "Off"}</b></label>
        <span class="small muted">${a.shelf ? `${a.shelf.waiting} waiting in Plex + ${a.shelf.coming} on the way, of ${s.shelf} · ${a.shelf.watched} watched · ` : ""}${a.storage?.readable ? `${Math.round(a.storage.free_gb)} GB free (${Math.round(a.storage.usable_gb)} GB usable above ${Math.round(a.storage.reserve_gb)} GB floor · ${Math.round(a.storage.committed_gb)} GB committed${a.storage.speculative_gb ? ` + ${Math.round(a.storage.speculative_gb)} GB queued` : ""})` : a.free_gb != null ? Math.round(a.free_gb) + " GB free" : ""}${a.library_size ? ` · ${a.library_size.toLocaleString()} films in Plex` : ""}</span>
        <button class="chip" data-autonow>Add the next one now</button></div>
        <div class="row aset-row">${num("shelf", "keep waiting in Plex", 10, 0, 1000)}${num("max_gb", "max GB per film", 5, 5, 120)}${num("min_free_gb", "keep free (GB)", 25, 20, 2000)}${num("min_stars", "quality floor (★)", 0.1, 2.5, 4.8)}
          ${num("max_active", "downloads at once by day", 1, 1, 10)}${num("night_max_active", "downloads at once overnight", 1, 1, 10)}${num("night_from", "overnight from (hour, 0 = 12am)", 1, 0, 23)}${num("night_to", "until (hour)", 1, 0, 23)}
          <label class="aset"><span class="small muted">variety ${Math.round(s.variety * 100)}%</span><input type="range" data-auto="variety" min="0" max="1" step="0.05" value="${s.variety}"></label></div>
        ${a.last_msg ? `<p class="small muted">Last check${a.last_run ? " " + ago(a.last_run) : ""}: ${h(a.last_msg)}</p>` : ""}</div>
      <h3 class="small muted">Up next</h3><div class="panel">${(a.plan || []).map((f, i) => `<div class="aplan"><span class="mono small muted">${i + 1}</span><div><b>${h(f.t)}</b> <span class="small muted">${h(f.y || "")}</span><div class="small muted">${h(f.why)}</div></div></div>`).join("") || `<p class="small muted">${a.plan ? "Nothing left above your quality floor." : "Waiting for your recommendations to finish building."}</p>`}</div>
      ${(a.history || []).length ? `<h3 class="small muted">Added by autopilot</h3><div class="panel">${a.history.slice(0, 25).map((x) => `<div class="aplan"><span class="small muted">${ago(x.t)}</span><div><b>${h(x.title)}</b> <span class="small muted">${h(x.year || "")} · ${h(st[x.status] || (x.status ? x.status + (x.progress ? " " + Math.round(x.progress * 100) + "%" : "") : ""))}</span><div class="small muted">${h(x.why)}</div></div></div>`).join("")}</div>` : ""}</div>`;
  }
  document.addEventListener("change", (ev) => {
    const el = ev.target.closest("[data-auto]"); if (!el) return;
    const k = el.dataset.auto, v = el.type === "checkbox" ? el.checked : Number(el.value);
    autoPost({ settings: { [k]: v } });
  });
  document.addEventListener("click", (ev) => { if (ev.target.closest("[data-autonow]")) autoPost({ add_now: true }); });
  function spark(vals, max, label) {
    const v = vals.map((x) => (x == null ? 0 : x)); if (!v.length) return "";
    const W = 240, H = 40, m = Math.max(max || 0, ...v, 1);
    const pts = v.map((x, i) => `${(i / Math.max(1, v.length - 1)) * W},${H - (x / m) * (H - 4) - 2}`).join(" ");
    return `<div class="hspark"><span class="small muted">${h(label)}</span><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><polyline points="${pts}" fill="none" stroke="currentColor" stroke-width="1.5" vector-effect="non-scaling-stroke"/></svg></div>`;
  }
  function slotsBox(tb) {   // live TorBox 10-slot telemetry with status pills
    if (!tb) return "";
    if (typeof tb === "string") return tb ? `<p class="small bad" role="status">${h(tb[0].toUpperCase() + tb.slice(1))}.</p>` : "";
    const limit = Math.max(1, Number(tb.limit || 10));
    const all = Array.isArray(tb.slots) ? tb.slots : [];
    const active = all.filter((s) => s.active);
    const queued = all.filter((s) => s.classification === "queued");
    const label = { downloading: "downloading", public_finishing: "public copy", verified_reclaimable: "reclaimable",
      legacy_private_seed: "private seed", duplicate: "duplicate", queued: "queued", free: "free" };
    const pills = [];
    for (let i = 0; i < limit; i++) {
      const sl = active[i];
      if (sl) {
        const pct = Math.round((Number(sl.progress || 0)) * 100);
        const qb = sl.matched_in_qbit ? (sl.qbit_working ? " · qBit working" : " · in qBit") : "";
        pills.push(`<span class="slot-pill" data-cls="${h(sl.classification || "downloading")}" title="${h(sl.title || "")}${h(qb)}"><b>#${i + 1}</b> ${h((sl.title || "Active").slice(0, 22))} <em>${h(label[sl.classification] || sl.classification)} ${pct}%</em></span>`);
      } else {
        pills.push(`<span class="slot-pill" data-cls="free"><b>#${i + 1}</b> <em>free</em></span>`);
      }
    }
    const why = tb.why ? `<p class="small bad" role="status">${h(tb.why[0].toUpperCase() + tb.why.slice(1))}.</p>` : "";
    const qline = queued.length ? ` · ${queued.length} queued at TorBox` : "";
    return `<div class="panel tb-slots"><div class="tb-slots-h"><b>TorBox slots</b><span class="small muted">${Number(tb.active_count || 0)} / ${limit} active${qline}</span></div>${why}<div class="slot-grid">${pills.join("")}</div></div>`;
  }
  function seedLine(m) {   // films a private tracker wants shared, seeded from this PC (cinema/acquire/home.py); only what was seen
    if (!m) return "";
    const films = (n) => `${n} film${n === 1 ? "" : "s"}`;
    const size = (b) => b >= 1e12 ? `${(b / 1e12).toFixed(2)} TB` : b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : b >= 1e6 ? `${Math.round(b / 1e6)} MB` : `${Math.round(b / 1e3)} kB`;
    const ago = (t) => { const s = Math.max(0, Date.now() / 1000 - t); return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`; };
    const names = (xs) => xs.slice(0, 3).map(h).join(", ") + (xs.length > 3 ? ` and ${xs.length - 3} more` : "");
    if (!m.up) return `<p class="small bad" role="status">${m.checked ? `qBittorrent last answered ${ago(m.checked)}` : "qBittorrent hasn't answered yet"}${m.error ? `: ${h(m.error)}` : ""}. Private-tracker films aren't being seeded from your PC.</p>`;
    const worker = m.workers !== "ok" ? `<p class="small bad" role="status">The seeding worker has ${h(m.workers)}; the app starts it again within 5 minutes.</p>` : "";
    const dlCount = Number(m.downloading || 0);
    const head = `<p class="small muted">qBittorrent answered ${ago(m.checked)} (${h(m.auth)}) · downloading ${films(dlCount)} · seeding ${films(m.seeding || 0)} · ${size(m.upspeed || 0)}/s up · ${size(m.uploaded || 0)} shared${m.owed ? ` · ${m.owed} still to take over` : ""}${m.done ? ` · ${m.done} done` : ""}${m.recoveries ? ` · ${m.recoveries} recover${m.recoveries === 1 ? "y" : "ies"}` : ""}${m.tended ? ` · checked ${ago(m.tended)}` : ""}</p>`;
    const dlRows = (m.downloads || []).map((d) => `<li><b>${h(d.name)}</b> · ${h(d.state)} · ${Math.round((d.progress || 0) * 100)}%${d.dlspeed ? ` · ${size(d.dlspeed)}/s` : ""}</li>`).join("");
    const dlList = dlRows ? `<details class="small" open><summary>Active qBittorrent downloads (${dlCount})</summary><ul>${dlRows}</ul></details>` : "";
    const word = { seeding: "seeding", idle: "seeding, nobody downloading", queued: "held by qBittorrent's queue", paused: "paused by you", resuming: "starting again", broken: "stopped" };
    const rows = (m.torrents || []).map((t) => `<li><b>${h(t.name)}</b> · ${h(word[t.state] || t.state)}${t.tracker ? ` · tracker ${h(t.tracker)}${t.tracker_msg ? ` (${h(t.tracker_msg)})` : ""}` : ""} · ${t.seeded_h} of ${t.need_h} h confirmed · ratio ${t.ratio} of ${t.need_ratio}</li>`).join("");
    const list = rows ? `<details class="small"><summary>Active qBittorrent seeds (${(m.torrents || []).length})</summary><ul>${rows}</ul></details>` : "";
    const paused = (m.paused || []).length ? `<p class="small muted">Paused by you in qBittorrent, left alone: ${names(m.paused)}.</p>` : "";
    const broken = (m.broken || []).length ? `<p class="small bad" role="status">qBittorrent stopped seeding ${films(m.broken.length)}, so ${m.broken.length === 1 ? "it isn't" : "they aren't"} earning their share: ${names(m.broken)}. Open qBittorrent on your PC to fix ${m.broken.length === 1 ? "it" : "them"}.</p>` : "";
    const activeRec = m.active_recoverable || [];
    const activeErr = activeRec.length ? `<p class="small bad" role="status">${films(activeRec.length)} recoverable seeding issue${activeRec.length === 1 ? "" : "s"}: ${activeRec.slice(0, 3).map((u) => `${h(u.name)} (${h(u.why)})`).join(", ")}${activeRec.length > 3 ? ` and ${activeRec.length - 3} more` : ""}.</p>` : "";
    const legN = Number(m.legacy_audit_count || 0), ackN = Number(m.legacy_ack_count || 0);
    const legacyBox = (legN || ackN) ? `<details class="panel small audit-box"><summary>Legacy unrecoverable tracker audit (${legN} to review${ackN ? `, ${ackN} acknowledged` : ""})</summary><p class="muted">Historical private torrents whose file is missing from this PC, pruned on the tracker, or mismatched. Export a checklist to check them on your tracker, then acknowledge so they stop cluttering live alerts.</p><div class="row audit-actions"><button class="btn" data-audit-export="csv">Export Tracker Checklist (CSV)</button><button class="btn" data-audit-export="txt">Export Tracker Checklist (Text)</button>${legN ? `<button class="btn primary" data-audit-ack="all">Acknowledge After Checking Tracker</button>` : ""}</div></details>` : "";
    return head + worker + broken + activeErr + paused + dlList + list + legacyBox;
  }
  V.downloads = () => {
    const title = `<section class="hero"><span class="eyebrow">Add to Plex</span><h1>Downloads</h1><p class="lede">Every film you've sent to Plex, where it is now and where it's saved.</p></section>`;
    if (!S.server) return title + `<div class="empty">Open the app from your PC or over Tailscale to see downloads.</div>`;
    const js = [...(S.plex.all || [])], one = js.filter((j) => j.status === "paused").length;
    const stor = S.plex.storage, tp = S.plex.throughput;
    const storLine = stor?.readable ? `<p class="small muted">Drive ${h(stor.drive)} ${Math.round(stor.free_gb)} GB free · ${Math.round(stor.reserve_gb)} GB reserve · ${Math.round(stor.usable_gb)} GB usable · ${Math.round(stor.committed_gb)} GB committed (${stor.counts?.committed || 0})${stor.speculative_gb ? ` · ${Math.round(stor.speculative_gb)} GB queued (${stor.counts?.speculative || 0})` : ""} · ${Math.round(stor.available_gb)} GB available${tp ? ` · ${tp.total_mb_s} MB/s (TorBox ${tp.torbox_mb_s}, qBit ${tp.qbit_mb_s})` : ""}</p>` : "";
    const head = title + (S.plex.pausedAll
      ? `<div class="panel dl-all on" role="status"><div><b>All downloads are paused</b><p class="small muted">Nothing copies to your PC and no new film starts. Partly copied films keep what they have, and TorBox finishes what it already started on its own servers.${one ? ` ${one === 1 ? "The film you paused by itself stays paused." : `The ${one} films you paused one by one stay paused.`}` : ""}</p></div><button class="btn primary" data-pauseall="0">Resume all downloads</button></div>`
      : `<div class="dl-all"><button class="btn" data-pauseall="1">Pause all downloads</button></div>`) + storLine + slotsBox(S.plex.slots) + seedLine(S.plex.home);
    if (!js.length) { refreshPlex(); return head + `<div class="empty">Nothing yet. Press ＋ Plex on any film.</div>`; }
    const stage = (j) => onHold(j) ? "On hold" : j.status === "torbox" && j.torbox_state === "queued" ? "Waiting for a free TorBox slot" : j.status === "downloading" && j.home_hash ? "Downloading in qBittorrent" : ({ queued: "Queued", looking: "Finding a release", adding: "Sending to TorBox", torbox: "TorBox downloading", downloading: "Copying to your PC", scanning: "Plex is scanning", done: "In Plex", in_plex: "Already in Plex", failed: "Failed", cancelled: "Stopped", paused: "Paused", asking: "Needs your answer" })[j.status] || j.status;
    const row = (j) => { const p = Math.round((j.progress || 0) * 100), busy = PLEX_ACTIVE.has(j.status), last = j.live_msg || ((j.log || []).at(-1) || "").slice(9);
      return `<article class="dl" data-st="${h(j.status)}"><div class="dl-top"><b>${h(j.title || "")}</b>${j.year ? ` <span class="muted">${h(j.year)}</span>` : ""}<span class="dl-st">${h(stage(j))}${busy && (p || !onHold(j)) ? ` · ${p}%` : ""}</span></div>
        <div class="dl-bar"><i style="width:${j.status === "done" || j.status === "in_plex" ? 100 : p}%"></i></div>
        ${j.error ? `<div class="small bad">${h(j.error)}</div>` : last && !onHold(j) ? `<div class="small muted">${h(last)}</div>` : ""}
        ${j.where ? `<div class="small dl-path">${h(j.where)}</div>` : ""}
        ${sizeAsk(j)}<div class="row">${j.where ? `<button class="btn" data-reveal="${h(j.id)}">Show in folder</button>` : ""}${busy || j.status === "paused" ? `<button class="btn${j.rush ? " primary" : ""}" data-rush="${h(j.id)}" data-on="${j.rush ? 0 : 1}" title="${j.rush ? "Let it queue like any other film" : "Download this one first: every other film waits for it"}">${j.rush ? "Rushed ✓" : "Rush"}</button>` : ""}${busy ? `<button class="btn" data-pause="${h(j.id)}">Pause</button>` : ""}${j.status === "paused" ? `<button class="btn primary" data-resume="${h(j.id)}">Resume</button>` : ""}${busy || j.status === "paused" ? `<button class="btn" data-plexcancel="${h(j.id)}">Stop</button>` : ""}${j.status === "failed" || j.status === "cancelled" ? `<button class="btn primary" data-retry="${h(j.id)}">Retry</button>` : ""}</div></article>`; };
    const live = (j) => PLEX_ACTIVE.has(j.status) || j.status === "paused" || j.status === "asking";
    const act = js.filter(live).sort((a, b) => (b.status === "asking") - (a.status === "asking")), rest = js.filter((j) => !live(j));
    return head + (act.length ? `<h2 class="sec-h">On the way (${act.length})</h2><div class="cards dls">${act.map(row).join("")}</div>` : "") + (rest.length ? `<h2 class="sec-h">Finished</h2><div class="cards dls">${rest.slice(0, 30).map(row).join("")}</div>` : "");
  };
  V.health = () => {
    const d = S.health;
    if (!S.server) return `<section class="hero"><span class="eyebrow">Plex</span><h1>Server health</h1></section><div class="empty">Open the app from your PC or over Tailscale to see Plex health.</div>`;
    if (!d) { refreshHealth(); return `<section class="hero"><span class="eyebrow">Plex</span><h1>Server health</h1></section><div class="empty">Checking Plex…</div>`; }
    if (d.error && !d.now) return `<section class="hero"><span class="eyebrow">Plex</span><h1>Server health</h1></section><div class="empty">${h(d.error)}</div>`;
    const n = d.now, pc = n.pc || {}, sv = n.server || {}, H = d.history || [];
    const lvl = { bad: "Problem", warn: "Worth fixing", ok: "OK" };
    const worst = d.findings.find((f) => f.level !== "ok");
    const t = (s) => new Date(s * 1000).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
    const sess = (n.sessions || []).map((x) => `<div class="panel hsess"><b>${h(x.title)}</b> <span class="small muted">${h(x.user || "")} · ${h(x.player || x.platform || "")} · ${x.local ? "home network" : x.relayed ? "Plex Relay" : "remote"}</span>
      <div class="small">${h(x.state || "")} · ${h({ directplay: "direct play", copy: "direct stream", transcode: "transcode" }[x.decision] || x.decision)}${x.speed != null ? ` at ${Number(x.speed).toFixed(1)}x` : ""}${x.hw ? " (GPU)" : x.decision === "transcode" ? " (CPU)" : ""} · source ${h(x.source.res || "?")} ${h(x.source.vcodec || "")} ${Math.round((x.source.bitrate_kbps || 0) / 100) / 10} Mbps${x.bandwidth_kbps ? ` · using ${Math.round(x.bandwidth_kbps / 100) / 10} Mbps` : ""}</div>
      <div class="hbar"><i style="width:${Math.round((x.progress || 0) * 100)}%"></i></div></div>`).join("");
    return `${S.noData ? `<div class="panel small muted">Your recommendations are still being built; the other tabs appear when that finishes.</div>` : ""}<section class="hero"><span class="eyebrow">Plex · checked every ${d.interval}s</span><h1>${worst ? (worst.level === "bad" ? "Needs attention" : "Running, with things to improve") : "All good"}</h1>
        <p class="lede small">Plex ${h(sv.version || "?")} · ${sv.plex_pass ? "Plex Pass" : "no Plex Pass"} · Remote Access ${h(sv.remote_access || "?")} · ${h((sv.gpus || []).join(", "))}</p></section>
      <div class="board">${autoView()}
      <div class="section"><h2>Right now</h2>
        <div class="stats"><div class="stat"><b>${(n.sessions || []).length}</b><span>streams</span></div><div class="stat"><b>${pc.cpu_pct != null ? Math.round(pc.cpu_pct) + "%" : "–"}</b><span>CPU (Plex ${pc.plex_cpu_pct ?? "–"}%)</span></div><div class="stat"><b>${pc.net_out_mbps ?? "–"}</b><span>Mbps out</span></div><div class="stat"><b>${pc.mem_pct != null ? Math.round(pc.mem_pct) + "%" : "–"}</b><span>memory</span></div></div>
        ${sess || `<div class="panel small muted">Nobody is watching right now.</div>`}</div>
      <div class="section"><h2>Diagnosis</h2>${d.findings.map((f) => `<div class="panel hfind" data-lvl="${f.level}"><div class="row"><span class="hdot"></span><b>${h(f.title)}</b><span class="small muted">${lvl[f.level]}</span></div><p class="small">${h(f.why)}</p>${f.level !== "ok" ? `<p class="small"><b>Fix:</b> ${h(f.fix)}</p>` : ""}</div>`).join("")}</div>
      <div class="section"><h2>Last hour</h2><div class="panel">${spark(H.map((x) => x.cpu), 100, "CPU %")}${spark(H.map((x) => x.net_out), 0, "Upload Mbps")}${spark(H.map((x) => x.disk_read), 0, "Disk read MB/s")}${spark(H.map((x) => x.streams), 0, "Streams")}</div></div>
      <div class="section"><h2>Drives</h2><div class="panel small">${(pc.drives || []).map((x) => `<div class="row"><b>${h(x.drive)}</b><span>${x.free_gb} GB free of ${x.total_gb} (${x.free_pct}%)</span></div>`).join("")}</div></div>
      <div class="section"><h2>Devices on Tailscale</h2><div class="panel small">${(n.tailscale || []).map((p) => `<div class="row"><b>${h(p.name)}</b><span>${p.online ? (p.direct ? "direct connection" : "via relay " + h(p.relay || "")) : "offline"}</span></div>`).join("") || "None"}</div></div>
      <div class="section"><h2>Past lag and buffering</h2>${(d.incidents || []).length ? d.incidents.slice(0, 20).map((i) => `<div class="panel small"><b>${h(t(i.t))}</b>${i.findings.map((f) => `<p>${h(f.title)}. ${h(f.why)} <b>Fix:</b> ${h(f.fix)}</p>`).join("")}</div>`).join("") : `<div class="panel small muted">No buffering or slow transcodes recorded yet. Every one is logged here with its cause.</div>`}</div></div>`;
  };
  V.lab = () => {
    const b = S.b, v = b.validation, L = b.ledger, t = v?.temporal, PA = b.pantheon?.accuracy;
    const R = v?.rolling; const ms = R ? Object.entries(R.mean_mae) : []; const best = Math.min(...ms.map(([, x]) => x));
    const logs = [...latestBy(["rate", "seen"]).values()], W = b.shown || { lists: [] };
    return `<section class="hero"><span class="eyebrow">Lab · model ${h(b.meta.version)}</span><h1>Is it right?</h1></section><div class="board">
      ${R ? `<div class="section"><h2>Forward-in-time test</h2><p class="lede small">Trained only on films you'd watched before each cutoff, then asked to predict the next batch. Lower error is better.</p>
        <div class="stats"><div class="stat"><b>${fmt(R.mean_mae["E ensemble (M1+M2+kNN)"])}</b><span>average error (★)</span></div><div class="stat"><b>${pct(R.mean_top20_hit)}</b><span>top-20 picks rated 4★+ (base ${pct(R.base_rate_4plus)})</span></div><div class="stat"><b>${pct(R.mean_coverage80)}</b><span>inside 80% range</span></div></div>
        <div class="panel scroll-x"><table><thead><tr><th>Model</th><th class="n">avg</th>${R.windows.map((w) => `<th class="n">${h(w.from.slice(0, 7))}</th>`).join("")}</tr></thead><tbody>${ms.map(([k, x]) => `<tr class="${x === best ? "best" : ""}"><td>${h(k)}</td><td class="n">${fmt(x, 3)}</td>${R.windows.map((w) => `<td class="n">${fmt(w.mae[k], 3)}</td>`).join("")}</tr>`).join("")}</tbody></table></div></div>` : ""}
      ${PA ? `<div class="section"><h2>Directors you love</h2><div class="panel small">Out-of-fold error on films by your pantheon: <b>${fmt(PA.pantheon.mae, 2)}★</b> over ${PA.pantheon.n} films (you average ${fmt(PA.pantheon.avg, 2)}★ on them) versus ${fmt(PA.others.mae, 2)}★ on everything else (${fmt(PA.others.avg, 2)}★ average).</div></div>` : ""}
      <div class="section"><h2>Prediction ledger</h2>${L?.n ? `<div class="stats"><div class="stat"><b>${L.n}</b><span>scored</span></div><div class="stat"><b>${fmt(L.mae_model)}</b><span>model error</span></div><div class="stat"><b>${fmt(L.mae_mean)}</b><span>your-average error</span></div></div>
        <div class="plain">${L.rows.slice(0, 30).map((r) => `<button class="log" data-film="${r.id}" style="grid-template-columns:1fr auto"><div><b>${h(r.t)}</b><div class="small muted">predicted ${h(r.predicted_at)} · watched ${h(r.watched)}</div></div><div class="vs">${fmt(r.actual, 1)}★<small>pred ${fmt(r.pred, 1)}</small></div></button>`).join("")}</div>`
        : `<div class="panel small">${L?.n_predictions ? L.n_predictions.toLocaleString() + " predictions frozen so far; they're scored as you rate those films." : "Predictions are frozen at each retrain and scored when you rate the films."}</div>`}</div>
      <div class="section"><h2>Did the app's picks work?</h2>${W.all?.rated ? `<div class="stats"><div class="stat"><b>${W.all.rated}</b><span>picks you watched and rated</span></div><div class="stat"><b>${pct(W.all.liked)}</b><span>rated 4★+${W.own?.rated ? ` (${pct(W.own.liked)} of ${W.own.rated} you found yourself)` : ""}</span></div><div class="stat"><b>${W.all.error == null ? "–" : fmt(W.all.error)}</b><span>average forecast error (★)</span></div></div>
        <div class="panel scroll-x"><table><thead><tr><th>List</th><th class="n">shown</th><th class="n">rated</th><th class="n">avg ★</th><th class="n">4★+</th></tr></thead><tbody>${W.lists.map((x) => `<tr><td>${h(x.list)}</td><td class="n">${x.shown}</td><td class="n">${x.rated}</td><td class="n">${x.rated ? fmt(x.avg) : "–"}</td><td class="n">${x.rated ? pct(x.liked) : "–"}</td></tr>`).join("")}</tbody></table></div>`
        : `<div class="panel small">Every film Next, Discover, Genres and autopilot put forward is now written down with its forecast. Scores appear here as you rate those films.</div>`}</div>
      ${t ? `<div class="section"><h2>Backtest</h2><div class="panel">${scatter(v.temporal_backtest)}</div><div class="panel small">80% ranges held ${pct(t.intervals.coverage80)} of held-out ratings. Ranked-list agreement ${pct(t.list_concordance?.model_agreement)}.</div></div>` : ""}
      <div class="section"><h2>Letterboxd</h2><div class="panel stack small"><span>${logs.length} films logged in this app. Letterboxd has no public way for apps to write to your diary, so use <b>Open in Letterboxd</b> on any film, or export these logs in Letterboxd's own import format and upload them at letterboxd.com/import.</span>
        <div class="row"><button class="btn primary" id="lbexport" ${logs.length ? "" : "disabled"}>Export for Letterboxd</button><button class="btn" id="copyfb">Copy app data</button></div><textarea id="fbtext" readonly hidden></textarea></div></div>
      <div class="section"><h2>Sync</h2><div class="panel stack small">${S.server ? `<span>Connected to your PC. Logs from this phone are saved there.</span><div class="row"><button class="btn primary" data-job="sync">Sync Letterboxd &amp; retrain</button><button class="btn" data-job="full">Full rebuild</button></div><span id="jobstatus" class="muted"></span>` : `<span>${window.__BUNDLE__ ? "Snapshot copy: logs are kept privately with this page." : "No server detected."}</span>`}</div></div>
      ${b.meta.pool_excluded ? `<div class="section"><h2>What's never recommended</h2><div class="panel small">${Object.entries(b.meta.pool_excluded).map(([k, n]) => `${h(k)}: ${n}`).join(" · ")}</div></div>` : ""}
      <div class="section"><h2>Data &amp; AI</h2><div class="plain scroll-x"><table><tbody>${(b.meta.features || []).map((c) => `<tr><td><b>${h(c.name)}</b><br><span class="small muted">${h(c.description)}</span></td><td><span class="status ${c.active ? "robust" : "weak"}">${c.active ? "active · free" : c.cost === "free" ? "optional" : "off · would cost"}</span></td></tr>`).join("")}</tbody></table></div>
      <p class="small muted">This product uses the TMDB API but is not endorsed or certified by TMDB.</p></div></div>`;
  };
  V.blindspots = () => window.CinemaBlindspots
    ? window.CinemaBlindspots.render({ h, plexBtn, tokenHeader, toast, rerender: render })
    : `<div class="panel"><h2>Blindspots</h2><p class="muted">Blindspots module failed to load.</p></div>`;

  // Craft Studio is its own set of ES modules, fetched the first time its tab is opened.
  V.craft = () => `<div id="craftplace"><p class="muted">Opening Craft Studio…</p></div>`;
  async function mountCraft() {
    const host = { plexBtn, tokenHeader, toast, recent: () => { const f = S.b?.recent?.films?.[0]; return f ? { id: f.id, t: f.t, y: f.y } : null; } };
    try { const m = await import("./modules/craft.js"); const at = $("#craftplace"); if (at) m.mount(at, host); }
    catch (e) { console.error(e); const at = $("#craftplace"); if (at) at.innerHTML = `<p>Craft Studio didn't load. Reload the page to try again.</p>`; }
  }

  // ---------------------------------------------------------------- film sheet (log anything)
  function findAny(id) {
    if (NXI.has(id)) { const x = NXI.get(id); return { ...x, reasons: x.why }; }
    for (const k of Object.keys(S.b.feed)) { const x = (S.b.feed[k] || []).find((y) => y.id === id); if (x) return x; }
    for (const L of S.b.recent?.lanes || []) { const x = L.items.find((y) => y.id === id); if (x) return x; }
    for (const k of ["from_pantheon", "kindred"]) { const x = (S.b.pantheon?.[k] || []).find((y) => y.id === id); if (x) return x; }
    const c = (S.b.classics?.items || []).find((y) => y.id === id); if (c) return c;
    return POOL.get(id) || null;
  }
  async function openFilm(id) {
    let f = S.b.films[id]; const it = findAny(id); const r = RATED.get(id); const recent = (S.b.recent?.films || []).find((x) => x.id === id);
    const liveHit = (S.live || []).find((x) => x.id === id);
    if (!f && S.server) { try { const res = await fetch("api/film/" + id, { headers: tokenHeader() }); if (res.ok) f = await res.json(); } catch { /* offline */ } }
    const base = f || it || r || liveHit || { id, t: "Film " + id }; const t = base.t, y = base.y;
    const p = it ? pred(it) : null; const mine = myRating(id); const seen = r || latestBy(["rate", "seen"]).has(id);
    const myLogs = S.events.filter((e) => e.tmdb_id === id && (e.type === "rate" || e.type === "seen"));
    const reasons = it?.reasons || []; const ex = it?.explain; const crew = f?.crew || {};
    const html = `<div class="grab"><button aria-label="Close" data-close></button></div><div class="stack">
      ${(f?.b || it?.b) ? `<div class="sheet-bd" style="background-image:url('${IMG}w780${f?.b || it?.b}')"></div>` : ""}
      <div class="film-head">${poster({ id, t, p: base.p }, 96, "w342")}<div class="stack" style="gap:6px"><span class="eyebrow">${h(y)}${f?.rt ? " · " + f.rt + " min" : ""}${f?.c?.length ? " · " + h(f.c.join(", ")) : ""}</span><h2>${h(t)}</h2>${crew.director?.length ? `<span class="small">Directed by ${h(crew.director.join(", "))}</span>` : ""}</div></div>
      <div class="fs-col">${plexPanel(id, t, y)}
      ${seen ? `<div class="panel"><div class="bigpred"><b>${fmt(mine, 1)}★</b><span class="muted">your rating${r?.nv > 1 ? ` · seen ${r.nv} times` : ""}${r?.d ? " · first logged " + h(r.d) : ""}</span></div>${recent ? `<p class="small muted" style="margin:6px 0 0">Forecast before you watched: ${fmt(recent.pred, 1)}★.</p>` : r?.oof ? `<p class="small muted" style="margin:6px 0 0">Model estimate without seeing your rating: ${fmt(r.oof, 1)}★.</p>` : ""}</div>` : ""}
      ${Number.isFinite(p?.mu) && !seen ? `<div class="panel stack"><span class="eyebrow">Predicted rating · what the app expects you to give this film</span><div class="bigpred"><b>${fmt(p.mu, 1)}★</b><span class="mono">80% range ${fmt(p.lo, 1)}–${fmt(p.hi, 1)}</span></div>${strip(p.lo, p.hi, p.mu)}${p.upd ? `<span class="updated">Adjusted ${sgn(p.upd, 2)}★ on this phone</span>` : ""}
        ${(p.rules || []).filter(r => !reasons.includes(r)).map(r => `<span class="small muted">${h(r)}</span>`).join("")}</div>` : ""}
      ${reasons.length ? `<div class="panel"><span class="eyebrow">Why it's here</span><ul class="why-list">${reasons.map((x) => `<li>${h(x)}</li>`).join("")}</ul></div>` : ""}
      ${ex && (ex.for.length || ex.against.length) ? `<div class="panel stack"><span class="eyebrow">What the model weighs</span><div class="reasons">${ex.for.map((x) => `<div class="reason"><span class="v p">${sgn(x.v)}</span><span>${h(x.label)}</span>${tier(x.tier)}</div>`).join("")}${ex.against.map((x) => `<div class="reason"><span class="v n">${sgn(x.v)}</span><span>${h(x.label)}</span>${tier(x.tier)}</div>`).join("")}</div></div>` : ""}
      ${it?.notes?.length ? `<div class="panel stack"><span class="eyebrow">Before you press play</span>${it.notes.map((n) => `<p class="note-era">${h(n)}</p>`).join("")}</div>` : ""}
      </div><div class="fs-col"><div class="panel form"><span class="eyebrow">${seen ? "Log it again" : "Log it"}</span>
        <label for="ldate">Date watched<input type="date" id="ldate" value="${today()}" max="${today()}"></label>
        <div class="stars" role="group" aria-label="Rating">${Array.from({ length: 10 }, (_, i) => (i + 1) / 2).map((v) => `<button data-star="${v}" aria-pressed="false">${v % 1 ? "½" : v}</button>`).join("")}</div>
        <label class="toggle"><input type="checkbox" id="lrw" ${seen ? "checked" : ""}> Rewatch</label>
        <label for="lnote">Your thoughts (optional)<textarea id="lnote" placeholder="What worked, what didn't…"></textarea></label>
        <div class="row"><button class="btn primary" data-save="${id}">Save log</button><a class="linkbtn" href="https://letterboxd.com/tmdb/${id}/" target="_blank" rel="noopener">Open in Letterboxd ↗</a></div>
        ${!seen ? `<div class="row"><button class="btn" data-act="want">Want to watch</button><button class="btn ghost" data-act="not_interested">Not interested</button>${S.server ? `<button class="btn ghost" data-badopen>Bad suggestion…</button>` : ""}</div><div id="badbox" class="stack" hidden></div><div class="row" id="reasons" hidden>${["Too slow", "Not my genre", "Seen enough like it", "Too violent", "Not available"].map((x) => `<button class="chip" data-reason="${h(x)}" style="border:0">${h(x)}</button>`).join("")}</div>` : ""}
        ${myLogs.length ? `<div class="small muted">Logged in this app: ${myLogs.map((e) => `${h(e.date || e.ts.slice(0, 10))}${e.rating ? " " + fmt(e.rating, 1) + "★" : ""}${e.rewatch ? " (rewatch)" : ""}`).join(" · ")} <button class="chip" data-act="undo" style="border:0">Undo last</button></div>` : ""}</div>
      ${f ? `<div class="panel stack"><span class="eyebrow">Facts ${tier("T1")}</span><dl class="kv">${[["Director", crew.director], ["Writer", crew.writer], ["Cinematography", crew.dop], ["Editing", crew.editor], ["Music", crew.composer], ["Cast", f.cast], ["Genre", f.g]].filter(([, v]) => v?.length).map(([k, v]) => `<dt>${k}</dt><dd>${h(v.join(", "))}</dd>`).join("")}</dl>${f.ov ? `<p class="small" style="margin:0">${h(f.ov)}</p>` : ""}</div>
        ${f.concepts?.length ? `<div class="panel stack"><span class="eyebrow">Crowd-derived traits ${tier("T2d")}</span>${f.concepts.map((c) => `<div class="small"><b>${h(c.c)}</b> <span class="muted">from tags: ${h(c.ev.join(", "))}</span></div>`).join("")}</div>` : ""}` : ""}
      ${it?.like?.length ? `<div class="stack"><span class="eyebrow">Close to films you loved</span>${reel(it.like)}</div>` : ""}
      <a class="small muted" href="https://www.themoviedb.org/movie/${id}" target="_blank" rel="noopener">TMDB ↗</a></div></div>`;
    closeSheet();
    const scrim = document.createElement("div"); scrim.className = "scrim"; scrim.dataset.close = "";
    const sh = document.createElement("div"); sh.className = "sheet film-sheet"; sh.setAttribute("role", "dialog"); sh.setAttribute("aria-label", t); sh.innerHTML = html; sh.dataset.id = id; sh.dataset.title = t; sh.dataset.year = y || "";
    document.body.append(scrim, sh); document.body.classList.add("sheet-open"); sh.querySelector("[data-close]").focus({ preventScroll: true }); swipe(sh);
  }
  function openTrait(col, name) {
    const t = (S.b.traits || []).find((x) => x.col === col || (name && x.label.toLowerCase() === String(name).toLowerCase()));
    if (!t) return toast("No detail for that one yet");
    const html = `<div class="grab"><button aria-label="Close" data-close></button></div><div class="stack"><span class="eyebrow">${h(t.kind)}</span><h2>${h(t.label)}</h2>
      <p class="small">${t.n} films · your average ${fmt(t.avg, 2)}★ (${sgn(t.diff, 2)} vs your overall)${t.effect != null ? ` · adjusted effect ${sgn(t.effect)}★ (${h(t.status)})` : ""}</p>
      ${S.server ? `<div class="row small"><span class="muted">Recommend more or less of it:</span>${ruleBtns(t.col, t.label)}</div>` : ""}
      <span class="eyebrow">Your best with it</span>${reel(t.best)}${t.worst.length ? `<span class="eyebrow">…and the ones that didn't work</span>${reel(t.worst)}` : ""}
      ${t.next.length ? `<span class="eyebrow">Unseen, predicted for you</span>${reel(t.next, (x) => `<span class="small muted">${fmt(x.mu, 1)}★</span>`)}` : ""}</div>`;
    closeSheet(); const scrim = document.createElement("div"); scrim.className = "scrim"; scrim.dataset.close = "";
    const sh = document.createElement("div"); sh.className = "sheet"; sh.innerHTML = html; document.body.append(scrim, sh); document.body.classList.add("sheet-open"); swipe(sh);
  }
  function closeSheet() { document.querySelectorAll(".sheet,.scrim").forEach((e) => e.remove()); document.body.classList.remove("sheet-open"); }
  function swipe(sh) {
    let y0 = null, dy = 0;
    sh.addEventListener("touchstart", (e) => { if (sh.scrollTop <= 0) { y0 = e.touches[0].clientY; dy = 0; sh.classList.add("dragging"); } }, { passive: true });
    sh.addEventListener("touchmove", (e) => { if (y0 == null) return; dy = e.touches[0].clientY - y0; if (dy > 0) { sh.style.transform = `translateY(${dy}px)`; if (e.cancelable) e.preventDefault(); } else { y0 = null; sh.style.transform = ""; } }, { passive: false });
    sh.addEventListener("touchend", () => { if (y0 == null) return; sh.classList.remove("dragging"); y0 = null; if (dy > 110) closeSheet(); else { sh.classList.add("settle"); sh.style.transform = ""; setTimeout(() => sh.classList.remove("settle"), 220); } });
  }
  function letterboxdCSV() {
    const rows = [["tmdbID", "Title", "Year", "Rating", "WatchedDate", "Rewatch", "Review"]];
    for (const e of S.events) if (e.type === "rate" || e.type === "seen") rows.push([e.tmdb_id, e.title || "", e.year || "", e.rating ?? "", e.date || (e.ts || "").slice(0, 10), e.rewatch ? "true" : "false", e.note || ""]);
    return rows.map((r) => r.map((v) => `"${String(v).replace(/"/g, '""')}"`).join(",")).join("\n");
  }

  // ---------------------------------------------------------------- shell & events
  const TABS = [
    ["next", "Next", '<path d="M5 4l10 8-10 8z"/><path d="M19 5v14"/>'],
    ["discover", "Discover", '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 9h18M7 5v4M12 5v4M17 5v4"/>'],
    ["genres", "Genres", '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>'],
    ["forme", "For Me", '<path d="M12 20.5s-7.5-4.6-7.5-10.2A4.3 4.3 0 0 1 12 7.6a4.3 4.3 0 0 1 7.5 2.7c0 5.6-7.5 10.2-7.5 10.2z"/>'],
    ["rewatch", "Rewatch", '<path d="M4 12a8 8 0 1 0 2.3-5.6"/><path d="M4 4v4h4"/>'],
    ["profile", "Profile", '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/>'],
  ];
  function render() {
    const m = $("main"), y = window.scrollY;
    if (["favorites", "taste", "directors"].includes(S.tab)) S.tab = "forme";   // folded into For Me
    if (!V[S.tab]) S.tab = "next";
    if (!S.b && S.tab !== "blindspots") S.tab = "health";       // recommendations not built yet: Plex health & Blindspots still work
    document.body.classList.toggle("bs-wide", S.tab === "blindspots");
    m.innerHTML = V[S.tab]();
    if (S.tab === "craft") mountCraft();
    const tabsHtml = TABS.map(([k, l, ic]) => `<button data-tab="${k}" aria-current="${S.tab === k ? "page" : "false"}"><svg viewBox="0 0 24 24" aria-hidden="true">${ic}</svg>${l}</button>`).join("");
    if ($(".tabs").innerHTML !== tabsHtml) $(".tabs").innerHTML = tabsHtml;
    if (S.b) $(".edge").textContent = `${S.b.meta.n_pool.toLocaleString()} unseen · ${S.b.meta.version.slice(0, 8)}`;
    document.querySelectorAll(".labbtn").forEach((b) => b.setAttribute("aria-current", S.tab === b.dataset.tab ? "page" : "false"));
    fitRails();
    window.scrollTo(0, y);
  }
  function fitRails() {
    const all = [...document.querySelectorAll(".rail-wrap")]; const fits = all.map((w) => { const r = w.querySelector(".rail"); return r.scrollWidth <= r.clientWidth + 4; });
    all.forEach((w, i) => w.classList.toggle("fits", fits[i]));
  }
  let fitTimer = null; window.addEventListener("resize", () => { clearTimeout(fitTimer); fitTimer = setTimeout(fitRails, 150); });
  function go(tab) { if (tab !== "next") setAmbient(null); S.tab = tab; S.q = ""; store.set("cinema.tab2", tab); if (tab === "health") S.health = null; if (tab === "downloads") refreshPlex(); render(); window.scrollTo(0, 0); }
  // open/close a detail panel in place instead of re-rendering the whole page
  function toggleInline(el, key, make) {
    S.open[key] = !S.open[key]; el.setAttribute("aria-expanded", String(!!S.open[key]));
    const nx = el.nextElementSibling;
    if (nx && (nx.dataset.inline === key || nx.matches(".detail,.pdetail,.fpdetail"))) nx.remove();
    if (S.open[key]) { const html = make(); if (html) { el.insertAdjacentHTML("afterend", html); el.nextElementSibling.dataset.inline = key; } }
  }

  document.addEventListener("click", async (ev) => {
    const el = ev.target.closest("[data-pauseall],[data-plex],[data-plexrel],[data-plexpick],[data-plexcancel],[data-sizebig],[data-sizesmall],[data-reveal],[data-retry],[data-rush],[data-pause],[data-resume],[data-tab],[data-film],[data-disc],[data-taste],[data-role],[data-person],[data-pm],[data-close],[data-star],[data-save],[data-act],[data-reason],[data-job],[data-win],[data-rec],[data-tk],[data-trait],[data-trait-name],[data-cnote],[data-fav],[data-favdir],[data-favmin],[data-fp],[data-more],[data-fm],[data-pal],#copyfb,#lbexport,#ponly");
    if (!el) return;
    if (el.dataset.plex) { ev.preventDefault(); ev.stopPropagation(); return plexAdd(Number(el.dataset.plex), el.dataset.pt, el.dataset.py); }
    if (el.dataset.plexrel) return plexReleases(Number(el.dataset.plexrel));
    if (el.dataset.reveal) { try { const r = await fetch("api/plex/reveal", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ id: el.dataset.reveal }) }); const d = await r.json(); toast(d.ok ? "Opened on your PC" : d.error); } catch { toast("Couldn't reach your PC"); } return; }
    if (el.dataset.pauseall) {
      const op = el.dataset.pauseall === "1" ? "pause-all" : "resume-all"; el.disabled = true;
      try {
        const r = await fetch("api/plex/" + op, { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: "{}" });
        if (!r.ok) throw new Error(r.status);
        S.plex.pausedAll = (await r.json()).paused_all; toast(S.plex.pausedAll ? "All downloads paused" : "Downloads resumed");
      } catch { toast("Couldn't reach your PC, so nothing changed"); }
      if (S.tab === "downloads") render();
      return refreshPlex();
    }
    if (el.dataset.rush) { const on = el.dataset.on === "1"; try { await fetch("api/plex/rush", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ id: el.dataset.rush, on }) }); toast(on ? "Rushed: it goes first and the rest wait for it" : "No longer rushed"); } catch { toast("Couldn't reach your PC"); } return refreshPlex(); }
    if (el.dataset.pause || el.dataset.resume) { const op = el.dataset.pause ? "pause" : "resume"; try { await fetch("api/plex/" + op, { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ id: el.dataset.pause || el.dataset.resume }) }); toast(op === "pause" ? "Paused" : "Resumed"); } catch { toast("Couldn't reach your PC"); } return refreshPlex(); }
    if (el.dataset.retry) { try { await fetch("api/plex/retry", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ id: el.dataset.retry }) }); toast("Trying again"); } catch { /* offline */ } return refreshPlex(); }
    if (el.dataset.sizebig || el.dataset.sizesmall) { try { await fetch("api/plex/size", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ id: el.dataset.sizebig || el.dataset.sizesmall, big: !!el.dataset.sizebig }) }); toast("Got it"); } catch { toast("Couldn't reach your PC"); } return refreshPlex(); }
    if (el.dataset.plexcancel) { try { await fetch("api/plex/cancel", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ id: el.dataset.plexcancel }) }); } catch { /* offline */ } return refreshPlex(); }
    if (el.dataset.plexpick !== undefined) { const sh2 = el.closest(".sheet"); if (!el.dataset.plexpick) return; return plexAdd(Number(sh2.dataset.id), sh2.dataset.title, sh2.dataset.year, el.dataset.plexpick); }
    if (el.dataset.tab) { if (el.dataset.tasteGo) { S.taste = el.dataset.tasteGo; S.fm = el.dataset.tasteGo; } return go(el.dataset.tab); }
    if (el.dataset.fm) { S.fm = el.dataset.fm; S.q = ""; store.set("cinema.fm", S.fm); render(); return $(".fmmenu")?.nextElementSibling?.scrollIntoView({ block: "start" }); }
    if (el.dataset.pal) { const k = "pal:" + el.dataset.pal; S.open[k] = !S.open[k]; return render(); }
    if (el.hasAttribute("data-close")) return closeSheet();
    if (el.dataset.film) return openFilm(Number(el.dataset.film));
    if (el.dataset.disc) { S.disc = el.dataset.disc; return render(); }
    if (el.dataset.taste) { S.taste = el.dataset.taste; return render(); }
    if (el.dataset.role) { S.role = el.dataset.role; S.q = ""; return render(); }
    if (el.dataset.win) { S.win = el.dataset.win; return render(); }
    if (el.dataset.tk) { S.traitKind = el.dataset.tk; return render(); }
    if (el.dataset.trait) return openTrait(el.dataset.trait);
    if (el.dataset.traitName) return openTrait(null, el.dataset.traitName);
    if (el.id === "ponly") { S.pantheonOnly = el.checked; return render(); }
    if (el.dataset.fav) { S.fav = el.dataset.fav; S.q = ""; store.set("cinema.fav", S.fav); return render(); }
    if (el.dataset.favdir) { S.favDir = el.dataset.favdir; return render(); }
    if (el.dataset.favmin) { S.favMin = Number(el.dataset.favmin); return render(); }
    if (el.dataset.more) { LIMIT[el.dataset.more] = Number(el.dataset.cur) + Number(el.dataset.step); return render(); }
    if (el.dataset.fp) { const [role, pid] = el.dataset.fp.split(":"); const r = S.b.favorites.roles[role].rows.find((x) => x.id === Number(pid)); return toggleInline(el, "fp:" + el.dataset.fp, () => fpDetail(role, r)); }
    if (el.dataset.rec) { const f = (S.b.recent?.films || []).find((x) => x.id === Number(el.dataset.rec)); return toggleInline(el, "r:" + el.dataset.rec, () => recentDetail(f)); }
    if (el.dataset.person) { const role = el.dataset.prole || S.role; const r = (S.b.people[role] || []).find((x) => x.id === Number(el.dataset.person)); return toggleInline(el, role + ":" + el.dataset.person, () => personDetail(r)); }
    if (el.dataset.cnote) { const it = (S.b.classics?.items || []).find((x) => x.id === Number(el.dataset.cnote)); S.open["c:" + it.id] = !S.open["c:" + it.id]; el.textContent = S.open["c:" + it.id] ? "Hide" : "Before you press play";
      const nx = el.nextElementSibling; if (nx && nx.matches(".detail")) nx.remove(); if (S.open["c:" + it.id]) el.insertAdjacentHTML("afterend", `<div class="detail">${it.notes.map((n) => `<p class="note-era">${h(n)}</p>`).join("")}</div>`); return; }
    if (el.dataset.pm) { const k = "pm:" + el.dataset.pm; S.open[k] = !S.open[k]; return render(); }
    const sh = el.closest(".sheet"); const id = sh ? Number(sh.dataset.id) : null; const title = sh?.dataset.title, year = sh?.dataset.year;
    if (el.dataset.star) { sh.querySelectorAll("[data-star]").forEach((b) => b.setAttribute("aria-pressed", b === el ? "true" : "false")); return; }
    if (el.dataset.save) {
      const star = sh.querySelector('[data-star][aria-pressed="true"]'); const note = $("#lnote", sh).value.trim(); const date = $("#ldate", sh).value || today(); const rw = $("#lrw", sh).checked;
      const e = { type: star ? "rate" : "seen", tmdb_id: id, media_type: "movie", title, year, date, rewatch: rw };
      if (star) e.rating = Number(star.dataset.star); if (note) e.note = note;
      addEvent(e); toast(star ? `Logged ${e.rating}★${rw ? " (rewatch)" : ""}. Also log it on Letterboxd.` : "Logged as seen"); return openFilm(id);
    }
    if (el.dataset.act === "not_interested") { $("#reasons", sh).hidden = false; return; }
    if (el.dataset.reason) { addEvent({ type: "not_interested", tmdb_id: id, media_type: "movie", reason: el.dataset.reason, title }); toast("Removed from your recommendations"); return closeSheet(); }
    if (el.dataset.act) { addEvent({ type: el.dataset.act, tmdb_id: id, media_type: "movie", title }); toast({ want: "Saved as want-to-watch", undo: "Undone" }[el.dataset.act] || "Saved"); return openFilm(id); }
    if (el.dataset.auditExport) {
      const fmt = el.dataset.auditExport === "csv" ? "csv" : "txt";
      try {
        const r = await fetch(`api/seeding/legacy-audit?format=${fmt}`, { cache: "no-store", headers: tokenHeader() });
        if (!r.ok) { toast("Couldn't export checklist"); return; }
        const text = await r.text();
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([text], { type: fmt === "csv" ? "text/csv" : "text/plain" }));
        a.download = `tracker-checklist.${fmt}`;
        document.body.append(a); a.click(); a.remove();
        toast(`Tracker checklist (${fmt.toUpperCase()}) exported`);
      } catch { toast("Couldn't reach your PC"); }
      return;
    }
    if (el.dataset.auditAck) {
      try {
        const r = await fetch("api/seeding/legacy-audit/ack", { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: JSON.stringify({ all: true }) });
        toast(r.ok ? "Legacy audit items acknowledged" : "Couldn't acknowledge");
        refreshPlex();
      } catch { toast("Couldn't reach your PC"); }
      return;
    }
    if (el.dataset.job) { try { const r = await fetch(`api/${el.dataset.job}`, { method: "POST", headers: { "Content-Type": "application/json", ...tokenHeader() }, body: "{}" }); toast(r.ok ? "Started; this takes a few minutes" : "A job is already running"); pollJob(); } catch { toast("Couldn't reach your PC"); } return; }
    if (el.id === "lbexport") {
      const csv = letterboxdCSV(); const ta = $("#fbtext"); ta.value = csv; ta.hidden = false;
      const dl = window.claude?.use ? await window.claude.use("downloads").catch(() => null) : null;
      if (dl) { try { await dl.save({ filename: "letterboxd-import.csv", data: new Blob([csv], { type: "text/csv" }) }); } catch { /* declined: text shown instead */ } }
      else { try { const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" })); a.download = "letterboxd-import.csv"; document.body.append(a); a.click(); a.remove(); } catch { /* blocked: text shown instead */ } }
      try { await navigator.clipboard.writeText(csv); toast("Export ready (also copied)"); } catch { toast("Export ready below"); }
      return;
    }
    if (el.id === "copyfb") { const txt = JSON.stringify({ events: S.events }, null, 1); const ta = $("#fbtext"); ta.value = txt; ta.hidden = false; try { await navigator.clipboard.writeText(txt); toast("Copied"); } catch { ta.select(); } }
  });
  let inputTimer = null;
  document.addEventListener("input", (ev) => {
    if (["q", "pq", "fq"].includes(ev.target.id)) { S.q = ev.target.value; const id = ev.target.id; if (id === "q") liveSearch();
      clearTimeout(inputTimer); inputTimer = setTimeout(() => { const cur = $("#" + id); const pos = cur ? cur.selectionStart : S.q.length; render(); const el = $("#" + id); if (el) { el.focus({ preventScroll: true }); el.setSelectionRange(pos, pos); } }, 160); }
  });
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeSheet();
    if ((ev.key === "Enter" || ev.key === " ") && ev.target.matches?.("span.plexbtn")) { ev.preventDefault(); ev.target.click(); } });
  async function pollJob() {
    for (let i = 0; i < 400; i++) { await new Promise((r) => setTimeout(r, 3000));
      try { const s = await (await fetch("api/status", { cache: "no-store", headers: tokenHeader() })).json(); const el = $("#jobstatus"); if (el) el.textContent = s.log.slice(-1)[0] || "Working…";
        if (!s.running) { if (s.last?.ok) { S.b = await load(); index(); deviceUpdate(); render(); toast("Updated"); } else toast("Retrain failed: " + (s.last?.error || "unknown")); return; } } catch { return; } }
  }
  (async function boot() {
    try { S.b = await load(); } catch (e) { S.noData = e.message; await detectServer(); if (S.server) { S.tab = "health"; return render(); } $("main").innerHTML = `<div class="panel"><h2>No data yet</h2><p>${h(e.message)}</p><p class="small muted">Run <span class="mono">python -m cinema full</span> on your PC, then reload.</p></div>`; return; }
    index(); deviceUpdate(); render(); detectServer(); connectCloud();
    if ("serviceWorker" in navigator && !window.__BUNDLE__ && location.protocol === "https:") { navigator.serviceWorker.register("sw.js", { updateViaCache: "none" }).then((r) => r.update()).catch(() => {});
      let reloaded = false; navigator.serviceWorker.addEventListener("controllerchange", () => { if (!reloaded && navigator.serviceWorker.controller) { reloaded = true; location.reload(); } }); }
  })();
})();
