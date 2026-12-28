/* Craft Studio: how each film file you own will look and sound in your rooms. Files are only ever read. */
const NAME = { h264: "H.264", hevc: "HEVC", av1: "AV1", vc1: "VC-1", mpeg2video: "MPEG-2", mpeg4: "MPEG-4", vp9: "VP9" };
const HDR = { dv: "Dolby Vision", hdr10: "HDR10", hlg: "HLG" };
const size = (f) => !f.width && f.rooms[0]?.score === 0 ? "unfinished file" : !f.width ? "size unknown" : f.width >= 3000 ? "4K" : f.width >= 1700 ? "1080p" : f.width >= 1100 ? "720p" : "SD";
const LEVEL = { ok: "Fine", warn: "Weak", bad: "Problem", info: "Note", unverified: "Unverified" };

const badge = (r) => `<span class="cf-grade" data-g="${r.grade[0]}" title="${r.score == null ? "Not measured yet" : `${r.score} of 100, ${r.confidence} confidence`}">${r.grade === "unverified" ? "?" : r.grade}</span>`;

function bars(rows, unit, label) {
  const top = Math.max(1, ...rows.map((r) => r[1])), all = rows.reduce((n, r) => n + r[1], 0) || 1;
  return `<div class="cf-bars" role="img" aria-label="${label}: ${rows.map((r) => `${r[0]} ${r[1]}`).join(", ")}">${rows.map(([l, n]) => `<div class="cf-bar" title="${l}: ${n} ${unit} (${Math.round(100 * n / all)}%)"><span>${l}</span><i style="--w:${(100 * n / top).toFixed(1)}%"></i><span class="num">${n}</span></div>`).join("")}</div>`;
}

export function deepBlock(d) {
  if (!d) return "";
  return `<div class="cf-deep">${d.strip ? `<div class="cf-strip" role="img" aria-label="The film's colors from start to end">${d.strip.map((c) => `<i style="background:${c}"></i>`).join("")}</div>` : ""}
    <div class="cf-stats"><div><b class="num">${d.shot_median_s} s</b><span>middle shot length</span></div><div><b class="num">${d.shots.toLocaleString()}</b><span>shots, longest ${d.longest_s} s</span></div>
      <div><b class="num">${d.lra == null ? "?" : `${d.lra} LU`}</b><span>loudness range${d.lra == null ? ": unverified" : d.lra >= 18 ? ": very wide" : ""}</span></div><div><b class="num">${d.dark_pct ?? "?"}%</b><span>of the film is very dark${d.hdr_scale ? " (HDR code values)" : ""}</span></div></div>
    <div class="cf-two"><div><h4>Shot lengths</h4>${bars(d.shot_hist, "shots", "Shot lengths")}</div>${d.light_hist ? `<div><h4>Light, dark to bright</h4>${bars(d.light_hist.map((n, i) => [`${i * 32}-${i * 32 + 31}`, n]), "samples", "Brightness")}</div>` : ""}</div></div>`;
}

function detail(c, C) {
  const { esc } = C, s = c.shape, sub = c.subs;
  return `<div class="cf-detail">${c.rooms.map((r) => `<section><h3>${badge(r)} ${esc(r.name)}${r.state === "planned" ? " <span class=\"chip\">not set up yet</span>" : ""}</h3><ul class="cf-find">${r.findings.map((x) => `<li data-l="${x.level}"><b>${LEVEL[x.level]}</b> ${esc(x.text)}</li>`).join("") || "<li>Not measured yet</li>"}</ul></section>`).join("")}
    <section><h3>Measured</h3><p class="small">${s?.ratio ? `Picture shape ${s.ratios.map((x) => x.toFixed(2)).join(" and ")}:1` : "Picture shape: unverified"}</p>
      <p class="small">${sub ? `Subtitles (${esc(sub.source)}): ${sub.wpm} words a minute and ${sub.cps} characters a second while shown; nothing to read for ${sub.no_subs_pct}% of the film` : `Subtitle reading speed: unverified${c.subs_why ? ` (${esc(c.subs_why)})` : ""}`}</p>
      ${c.deep ? "" : c.scans.deep && ["queued", "running"].includes(c.scans.deep.status) ? `<p class="small">Deep scan: ${Math.round(100 * c.scans.deep.progress)}% done${c.scans.deep.note ? ` (${esc(c.scans.deep.note)})` : ""}</p>` : `<button type="button" class="btn cf-sm" data-deep="${c.tmdb}">Deep scan this film</button><p class="small muted">Reads the whole film once: shots, light, color and loudness. Often 10 to 30 minutes, and it waits while Plex is playing.${c.scans.deep?.note ? ` Last try: ${esc(c.scans.deep.note)}.` : ""}</p>`}</section>
    ${deepBlock(c.deep)}</div>`;
}

export function files(el, C) {
  const { esc } = C;
  let data = null, q = "", only = "", timer = 0;
  el.innerHTML = `<div class="cf-rooms"></div><div class="cf-tools panel"></div><div class="cf-form cf-narrow"><label>Find a film<input type="search" data-q placeholder="Title"></label><label>Show<select data-only><option value="">Every copy</option><option value="weak">Weak or problem copies</option><option value="unverified">Not measured yet</option></select></label></div><div class="cf-out"></div>`;
  const out = el.querySelector(".cf-out"), tools = el.querySelector(".cf-tools");
  const alive = () => el.isConnected;

  function draw() {
    const n = data.files.length, c = data.counts, sum = (st) => Object.values(c).reduce((t, k) => t + (k[st] || 0), 0);
    const gone = Object.entries(data.tools).filter(([, v]) => v === "unavailable").map(([k]) => k), busy = sum("queued") + sum("running");
    tools.innerHTML = `<div>${gone.length ? `<b>${esc(gone.join(" and "))}: unavailable.</b> Install ${gone.length > 1 ? "them" : "it"} to measure files. ` : ""}${n ? `${n} film files known.` : "No files looked at yet."} ${busy ? `<b>${busy} scans waiting or running.</b> They pause while Plex is playing.` : ""}</div>
      <div class="cf-acts"><button type="button" class="btn primary" data-quick>${n ? "Check for new files" : "Look at my files"}</button>${busy ? `<button type="button" class="btn" data-stop>Stop scans</button>` : ""}</div>`;
    const rows = data.files.filter((f) => (!q || (f.title || "").toLowerCase().includes(q)) && (!only || f.rooms.some((r) => r.state === "ready" && (only === "weak" ? "CDF".includes(r.grade) : r.grade === "unverified"))));
    out.innerHTML = rows.length ? `<div class="cf-list">${rows.slice(0, 300).map((f) => `<div class="cf-item"><button type="button" class="cf-row cf-file" data-open="${f.file_id}" data-tmdb="${f.tmdb ?? ""}" aria-expanded="false"><span class="cf-grades">${f.rooms.map(badge).join("")}</span><span><b>${esc(f.title)}</b> <span class="muted">${esc(f.year ?? "")}</span><span class="small muted cf-line">${size(f)}${f.hdr ? ` ${HDR[f.hdr]}` : ""} · ${esc(NAME[f.codec] || f.codec || "codec unknown")}${f.bitrate ? ` · ${f.bitrate.mbps} Mb/s` : ""}${f.sound ? ` · ${esc(f.sound)}` : ""} · ${f.gb} GB</span>${f.rooms.some((r) => r.worst) ? `<span class="small cf-line">${esc(f.rooms.find((r) => r.worst).worst)}</span>` : ""}</span></button></div>`).join("")}</div>${rows.length > 300 ? `<p class="small muted">Showing 300 of ${rows.length}. Search to narrow it down.</p>` : ""}`
      : `<p class="muted">${n ? "No copy matches." : "Craft Studio reads each file's details and samples its picture shape. It never changes a file."}</p>`;
    if (busy) { clearTimeout(timer); timer = setTimeout(refresh, 8000); }
  }
  async function refresh() {
    if (!alive() || out.querySelector('[aria-expanded="true"]') || out.contains(document.activeElement)) { if (alive()) timer = setTimeout(refresh, 8000); return; }
    try { data = await C.api("library"); if (alive()) draw(); } catch { /* the next tap says what's wrong */ }
  }
  const first = () => C.load(out, "Reading what's known about your files…", () => C.api("library"), (d) => { data = d; draw(); });
  tools.addEventListener("click", async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    b.disabled = true;
    try { const r = await C.api("scan", { what: b.hasAttribute("data-stop") ? "stop" : "quick" }); C.host.toast(r.stopped != null ? "Scans stopped" : r.queued ? `${r.queued} scans queued` : "Everything is up to date"); await first(); } catch (x) { C.host.toast(x.message); b.disabled = false; }
  });
  el.querySelector("[data-q]").addEventListener("input", (e) => { q = e.target.value.trim().toLowerCase(); if (data) draw(); });
  el.querySelector("[data-only]").addEventListener("change", (e) => { only = e.target.value; if (data) draw(); });
  out.addEventListener("click", async (e) => {
    const deep = e.target.closest("[data-deep]"), row = e.target.closest("[data-open]");
    if (deep) {
      deep.disabled = true;
      try { await C.api("scan", { what: "deep", films: [Number(deep.dataset.deep)] }); C.host.toast("Deep scan queued"); } catch (x) { C.host.toast(x.message); deep.disabled = false; }
      return;
    }
    if (!row) return;
    const item = row.parentElement, old = item.querySelector(".cf-more");
    row.setAttribute("aria-expanded", String(!old));
    if (old) { old.remove(); return; }
    const more = document.createElement("div");
    more.className = "cf-more";
    item.append(more);
    if (!row.dataset.tmdb) { more.innerHTML = `<p class="muted">Plex hasn't matched this file to a film.</p>`; return; }
    C.load(more, "Reading the findings…", () => C.api(`film/${row.dataset.tmdb}/presentation`), (d) => { more.innerHTML = detail(d.copies.find((c) => c.file_id === Number(row.dataset.open)) || d.copies[0], C); });
  });
  rooms(el.querySelector(".cf-rooms"), C, first);
  first();
}

// ---------------------------------------------------------------- rooms
function rooms(el, C, changed) {
  const { esc } = C;
  let d = null, edit = null;
  const word = { ready: "Ready now", planned: "Not set up yet", off: "Left out" };
  function draw() {
    const mine = d.rooms;
    el.innerHTML = `<h2>Rooms</h2>${mine.length ? "" : `<p class="muted">Until you add a room, files are graded for a plain HDR10 screen with stereo sound.</p>`}
      <div class="cf-roomlist">${mine.map((r) => `<div class="panel cf-room"><b>${esc(r.name)}</b> <span class="chip">${word[r.state]}</span><div class="small">${r.screen_in ? `${r.screen_in} inch screen · ` : ""}${r.flags.channels === 2 ? "stereo" : r.flags.channels === 6 ? "5.1 at ear level" : r.flags.channels === 8 ? "7.1 at ear level" : `${r.flags.channels} channels`}</div>
        <div class="small">Plays: ${esc(Object.entries(d.flags).filter(([k]) => r.flags[k] === "yes").map(([, l]) => l).join(", ") || "nothing confirmed")}</div><div class="small muted">Unverified: ${esc(Object.entries(d.flags).filter(([k]) => r.flags[k] === "unverified").map(([, l]) => l).join(", ") || "nothing")}</div>
        <button type="button" class="btn cf-sm" data-edit="${r.id}">Change</button></div>`).join("")}<button type="button" class="btn cf-add" data-edit="new">Add a room</button></div>${edit ? form(edit) : ""}`;
    if (edit) el.querySelector("form input").focus();
  }
  const form = (r) => `<form class="panel cf-form cf-roomform"><label>Name<input name="name" required maxlength="60" value="${esc(r.name)}"></label><label>Status<select name="state">${d.states.map((s) => `<option value="${s}"${s === r.state ? " selected" : ""}>${word[s]}</option>`).join("")}</select></label>
    <label>Screen (inches)<input name="screen_in" type="number" min="3" max="600" step="any" value="${r.screen_in ?? ""}"></label><label>Speakers<select name="channels">${[[2, "Stereo"], [6, "5.1 (or 5.2) at ear level"], [8, "7.1 at ear level"], ...([2, 6, 8].includes(r.flags.channels) ? [] : [[r.flags.channels, `${r.flags.channels} channels`]])].map(([v, l]) => `<option value="${v}"${v === r.flags.channels ? " selected" : ""}>${l}</option>`).join("")}</select></label>
    ${Object.entries(d.flags).map(([k, l]) => `<label>${esc(l)}<select name="flag_${k}">${[["yes", "Yes"], ["no", "No"], ["unverified", "Unverified"]].map(([v, t]) => `<option value="${v}"${v === r.flags[k] ? " selected" : ""}>${t}</option>`).join("")}</select></label>`).join("")}
    <label class="cf-wide">Notes<input name="notes" maxlength="500" value="${esc(r.notes || "")}"></label><div class="cf-acts cf-wide"><button class="btn primary">Save room</button><button type="button" class="btn" data-cancel>Cancel</button>${r.id ? `<button type="button" class="btn" data-drop="${r.id}">Delete room</button>` : ""}</div></form>`;
  el.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-edit],[data-cancel],[data-drop]");
    if (!b) return;
    if (b.dataset.edit) { edit = b.dataset.edit === "new" ? { name: "", state: "ready", screen_in: null, notes: "", flags: { ...Object.fromEntries(Object.keys(d.flags).map((k) => [k, "unverified"])), channels: 2 } } : d.rooms.find((r) => r.id === Number(b.dataset.edit)); return draw(); }
    if (b.hasAttribute("data-cancel")) { edit = null; return draw(); }
    if (!confirm("Delete this room?")) return;
    try { d = await C.api("profile", { delete: Number(b.dataset.drop) }); edit = null; draw(); changed(); } catch (x) { C.host.toast(x.message); }
  });
  el.addEventListener("submit", async (e) => {
    e.preventDefault();
    const v = Object.fromEntries(new FormData(e.target));
    const body = { id: edit.id ?? null, name: v.name, state: v.state, screen_in: v.screen_in === "" ? null : Number(v.screen_in), notes: v.notes, flags: { ...Object.fromEntries(Object.keys(d.flags).map((k) => [k, v["flag_" + k]])), channels: Number(v.channels) } };
    try { d = await C.api("profile", body); edit = null; draw(); C.host.toast("Room saved"); changed(); } catch (x) { C.host.toast(x.message); }
  });
  C.load(el, "", () => C.api("profile"), (r) => { d = r; draw(); });
}
