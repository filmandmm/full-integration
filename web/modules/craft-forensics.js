/* Craft Studio: films worth another look, director and crew pairings, taste over time, and the 15-second debrief. */
const signed = (x, d = 2) => { const s = Math.abs(x).toFixed(d); return Number(s) === 0 ? s : (x > 0 ? "+" : "−") + s; };
const row = (f, C, text) => `<div class="cf-row"><div class="cf-look">${C.poster(f)}<div><button type="button" class="cf-title" data-film="${f.id}">${C.esc(f.t)}</button> <span class="muted">${C.esc(f.y)}</span><div class="small">You rated it <b>${f.r}★</b>${f.d ? ` <span class="muted">on ${C.esc(f.d)}</span>` : ""}</div><div class="small">${text}</div></div></div></div>`;

// ---------------------------------------------------------------- second looks
export function looks(el, C) {
  const { esc } = C;
  C.load(el, "Checking your ratings…", () => C.api("reevaluate"), (d) => {
    const part = (title, about, x, text, none) => `<section><h2>${title} <span class="muted num">${x.total}</span></h2><p class="small muted">${about}</p>${x.items.length ? `<div class="cf-list">${x.items.map((f) => row(f, C, text(f))).join("")}</div>${x.total > x.items.length ? `<p class="small muted">Showing the strongest ${x.items.length}.</p>` : ""}` : `<p>${none}</p>`}</section>`;
    el.innerHTML = `<p class="small muted cf-note">${esc(d.note)}</p><div class="cf-cols">
      ${part("You know them better now", "Films you rated 2.5 to 3.5★ at least two years ago, by someone who has since made three or more films you rated 4.5★ or higher.", d.context, (f) => `${esc(f.why[0].person)} (${esc(f.why[0].role)}): you've since rated ${f.why[0].n} of their films 4.5★ or higher, such as ${esc(f.why[0].films.slice(0, 2).map((x) => x.t).join(" and "))}`, "No film meets all of that yet.")}
      ${part("A better copy", "Films you rated 3 to 4★ that you now own in grade A or B.", d.presentation, (f) => esc(f.text), "None yet. This fills in once your files have been looked at.")}
      ${part("Far from expected", "Canon and pantheon films you rated at least 1.5★ away from what the model expected.", d.deviation, (f) => `Expected ${f.expected.toFixed(1)}★, a gap of ${signed(f.gap, 1)}; ${esc(f.because.join(", "))}`, "None are that far off.")}</div>`;
  });
}

// ---------------------------------------------------------------- chemistry
const ROLES = [["", "Any role"], ["dop", "Cinematographers"], ["editor", "Editors"], ["composer", "Composers"], ["writer", "Writers"], ["production_design", "Production designers"], ["sound", "Sound designers"], ["sound_mix", "Sound mixers"]];
export function people(el, C) {
  const { esc } = C;
  el.innerHTML = `<div class="cf-form cf-narrow"><label>Paired with<select data-role>${ROLES.map(([v, l]) => `<option value="${v}">${l}</option>`).join("")}</select></label></div><div class="cf-out"></div>`;
  const out = el.querySelector(".cf-out"), sel = el.querySelector("select");
  const run = () => C.load(out, "Comparing pairings…", () => C.api("chemistry" + (sel.value ? "?role=" + sel.value : "")), (d) => {
    const lim = Math.max(0.3, ...d.rows.flatMap((r) => r.ci.map(Math.abs))), x = (v) => (50 + 50 * v / lim).toFixed(1), clear = d.rows.filter((r) => r.ci[0] > 0 || r.ci[1] < 0).length;
    out.innerHTML = d.rows.length ? `<p class="cf-note">${clear ? `${clear} of these ${d.rows.length} pairings stand clear of zero.` : "None of these pairings stands clear of zero: once the director and the craftsperson are each accounted for, the pairing itself tells you little."}</p>
      <p class="small muted">Stars left over after your average, the director and the craftsperson. The line is a 90% range. ${esc(d.note)}</p>
      <div class="cf-scroll"><table class="cf-table"><thead><tr><th>Director and craftsperson</th><th>Films</th><th>Average</th><th class="cf-ci-h"><span>−${lim.toFixed(1)}★</span><span>0</span><span>+${lim.toFixed(1)}★</span></th><th>Left over</th><th>Without each other</th></tr></thead><tbody>
      ${d.rows.map((r) => `<tr title="${esc(r.films.map((f) => `${f.t} ${f.r}★`).join(", "))}"><td><b>${esc(r.director)}</b> and <b>${esc(r.person)}</b><div class="small muted">${esc(r.roles.join(", "))}</div></td><td class="num">${r.n}</td><td class="num">${r.mean.toFixed(2)}★</td>
        <td class="cf-ci" aria-hidden="true"><i class="z"></i><i class="r" style="left:${x(r.ci[0])}%;right:${(100 - x(r.ci[1])).toFixed(1)}%"></i><i class="p" style="left:${x(r.effect)}%"></i></td><td class="num">${signed(r.effect)}<div class="small muted">${signed(r.ci[0])} to ${signed(r.ci[1])}</div></td>
        <td class="small">${r.separable ? `${esc(r.person)}: ${r.person_elsewhere.mean.toFixed(2)}★ over ${r.person_elsewhere.n}` : `<span class="muted">Can't be told apart from the director</span>`}</td></tr>`).join("")}</tbody></table></div><p class="small muted">${d.rows.length} of ${d.total} pairings with three or more rated films, clearest first.</p>` : `<p>No pairing has three rated films yet.</p>`;
  });
  sel.addEventListener("change", run);
  run();
}

// ---------------------------------------------------------------- taste over time
export function drift(el, C) {
  const { esc } = C, W = 260, H = 84, WIN = 4, MIN = 5;
  C.load(el, "Adding up your ratings…", () => C.api("drift"), (d) => {
    if (!d.quarters.length) { el.innerHTML = "<p>No dated ratings yet.</p>"; return; }
    let at = d.quarters.length - 1, what = "mean", kind = "runtime";
    const calc = (g) => d.quarters.map((_, i) => {
      const s = [0, 0, 0, 0];
      for (let k = Math.max(0, i - WIN + 1); k <= i; k++) if (g.cells[k]) g.cells[k].forEach((v, j) => { s[j] += v; });
      const [n, sum] = what === "mean" ? [s[0], s[1]] : [s[2], s[3]];
      return { n, v: n >= MIN ? sum / n : null };
    });
    el.innerHTML = `<div class="cf-form cf-narrow"><label>Show<select data-what><option value="mean">Your average rating</option><option value="gap">Rating minus the model's prediction</option></select></label><label>Split by<select data-kind><option value="runtime">Running time</option><option value="decade">Release decade</option></select></label>
      <label class="cf-wide">Year ending <output></output><input type="range" min="0" max="${d.quarters.length - 1}" value="${at}"></label></div><div class="cf-multi"></div><details class="cf-table-view"><summary>See the numbers as a table</summary><div class="cf-scroll"></div></details>
      <p class="small muted">Each point covers the four quarters up to it, and needs at least ${MIN} films. ${esc(d.note)}${d.undated ? ` ${d.undated} undated ratings are left out.` : ""}</p>`;
    const box = el.querySelector(".cf-multi"), range = el.querySelector("input"), table = el.querySelector(".cf-table-view .cf-scroll");
    let series = [], lo = 0, hi = 5;
    const px = (i) => d.quarters.length < 2 ? W / 2 : 4 + i * (W - 8) / (d.quarters.length - 1), py = (v) => H - 4 - (v - lo) / (hi - lo) * (H - 8);
    const fmt = (v) => v == null ? "too few films" : what === "mean" ? `${v.toFixed(2)}★` : `${signed(v)}★`;
    const name = (q) => `${["March", "June", "September", "December"][q[5] - 1]} ${q.slice(0, 4)}`;
    function mark() {
      el.querySelector("output").textContent = name(d.quarters[at]);
      range.setAttribute("aria-valuetext", name(d.quarters[at]));
      series.forEach((s, i) => {
        const p = s.pts[at], fig = box.children[i];
        fig.querySelector(".v").textContent = fmt(p.v);
        fig.querySelector(".n").textContent = `${p.n} films`;
        fig.querySelector("line.at").setAttribute("x1", px(at)); fig.querySelector("line.at").setAttribute("x2", px(at));
        const c = fig.querySelector("circle"); c.setAttribute("visibility", p.v == null ? "hidden" : "visible");
        if (p.v != null) { c.setAttribute("cx", px(at)); c.setAttribute("cy", py(p.v)); }
      });
    }
    function draw() {
      series = d.groups.filter((g) => g.kind === "all" || g.kind === kind).map((g) => ({ g, pts: calc(g) })).filter((s) => s.pts.some((p) => p.v != null));
      const all = series.flatMap((s) => s.pts.map((p) => p.v)).filter((v) => v != null);
      [lo, hi] = what === "mean" ? [Math.floor(Math.min(...all, 3) * 2) / 2, Math.ceil(Math.max(...all, 3.5) * 2) / 2] : [-Math.max(.5, ...all.map(Math.abs)), Math.max(.5, ...all.map(Math.abs))];
      const base = what === "mean" ? null : 0;
      box.innerHTML = series.map((s) => {
        let path = "", pen = false;
        s.pts.forEach((p, i) => { if (p.v == null) { pen = false; return; } path += `${pen ? "L" : "M"}${px(i).toFixed(1)} ${py(p.v).toFixed(1)}${pen ? "" : "h0"}`; pen = true; });
        return `<figure class="panel"><figcaption><b>${esc(s.g.label)}</b><span><span class="v num"></span> <span class="n muted small"></span></span></figcaption><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">${base == null ? "" : `<line class="base" x1="0" x2="${W}" y1="${py(0)}" y2="${py(0)}"/>`}<line class="at" y1="0" y2="${H}"/><path d="${path}"/><circle r="4"/></svg><div class="cf-axis small muted"><span>${d.quarters[0].slice(0, 4)}</span><span>${lo.toFixed(1)} to ${hi.toFixed(1)}★</span><span>${d.quarters[d.quarters.length - 1].slice(0, 4)}</span></div></figure>`;
      }).join("") || "<p>Too few dated ratings to draw.</p>";
      table.innerHTML = `<table class="cf-table"><thead><tr><th>Year ending</th>${series.map((s) => `<th>${esc(s.g.label)}</th>`).join("")}</tr></thead><tbody>${d.quarters.map((q, i) => `<tr><td>${name(q)}</td>${series.map((s) => `<td class="num">${s.pts[i].v == null ? "–" : fmt(s.pts[i].v)}</td>`).join("")}</tr>`).reverse().join("")}</tbody></table>`;
      if (series.length) mark();
    }
    range.addEventListener("input", () => { at = Number(range.value); mark(); });
    box.addEventListener("pointermove", (e) => {
      const svg = e.target.closest("svg");
      if (!svg) return;
      const r = svg.getBoundingClientRect(), i = Math.round(((e.clientX - r.left) / r.width * W - 4) / (W - 8) * (d.quarters.length - 1));
      at = Math.max(0, Math.min(d.quarters.length - 1, i)); range.value = at; mark();
    });
    el.querySelector("[data-what]").addEventListener("change", (e) => { what = e.target.value; draw(); });
    el.querySelector("[data-kind]").addEventListener("change", (e) => { kind = e.target.value; draw(); });
    draw();
  });
}

// ---------------------------------------------------------------- debrief
const TAG = { fresh: "I was fresh", fatigued: "I was tired", demo_worthy: "Show it off to guests", rewatch_target: "Watch it again" };
export function debrief(el, C) {
  const { esc } = C;
  let film = null, scores = {}, labels = {};
  const day = new Date(), today = `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, "0")}-${String(day.getDate()).padStart(2, "0")}`;
  C.load(el, "Opening your debriefs…", () => Promise.all([C.api("debriefs"), C.api("profile")]), ([d, p]) => {
    labels = d.labels;
    el.innerHTML = `<div class="cf-cols"><form class="panel cf-debrief"><h2>Just watched something?</h2><div class="cf-pick"></div>
      ${Object.entries(labels).map(([k, l]) => `<div class="cf-score" role="group" aria-label="${esc(l)}"><span>${esc(l)}</span><span>${[1, 2, 3, 4, 5].map((n) => `<button type="button" data-k="${k}" data-n="${n}" aria-pressed="false" aria-label="${esc(l)}: ${n} of 5">${n}</button>`).join("")}</span></div>`).join("")}
      <p class="small muted">1 is poor, 5 is superb. Skip any you can't judge.</p>
      <div class="cf-tags">${d.tags.map((t) => `<label class="cf-check"><input type="checkbox" name="tag" value="${t}"> ${TAG[t] || t}</label>`).join("")}</div>
      <div class="cf-form"><label>Watched on<input type="date" name="on" value="${today}" max="${today}"></label><label>Where<select name="room"><option value="">Somewhere else</option>${p.rooms.filter((r) => r.state === "ready").map((r) => `<option value="${r.id}">${esc(r.name)}</option>`).join("")}</select></label><label class="cf-wide">Note<input name="note" maxlength="1000"></label></div>
      <button class="btn primary">Save debrief</button><p class="small muted">${esc(d.note)}</p></form><div class="cf-past"></div></div>`;
    const form = el.querySelector("form"), past = el.querySelector(".cf-past");
    const pick = C.picker(form.querySelector(".cf-pick"), "Film", (f) => { film = f; });
    const recent = C.host.recent?.();
    if (recent) pick.set(recent);
    function draw(x) {
      past.innerHTML = `<h2>Your debriefs</h2>${x.items.length ? `<div class="cf-bars">${Object.entries(labels).map(([k, l]) => { const m = x.means[k]; return `<div class="cf-bar" title="${esc(l)}: ${m.n} scores"><span>${esc(l)}</span><i style="--w:${m.mean ? m.mean * 20 : 0}%"></i><span class="num">${m.mean ? m.mean.toFixed(1) : "–"}</span></div>`; }).join("")}</div>
        <div class="cf-list">${x.items.map((i) => `<div class="cf-row"><div><b>${esc(i.film.t || "Film " + i.tmdb)}</b> <span class="muted">${esc(i.watched_on)}${i.profile ? ` · ${esc(i.profile)}` : ""}${i.file_grade ? ` · grade ${esc(i.file_grade)} copy` : ""}</span><div class="small">${Object.entries(i.scores).map(([k, n]) => `${esc(labels[k])} ${n}`).join(" · ")}</div>${i.tags.length ? `<div class="small muted">${i.tags.map((t) => TAG[t] || t).join(" · ")}</div>` : ""}${i.note ? `<div class="small">${esc(i.note)}</div>` : ""}</div><button type="button" class="btn cf-sm" data-drop="${i.id}">Remove</button></div>`).join("")}</div>` : `<p class="muted">None yet. Six taps after a film is all it takes.</p>`}`;
    }
    draw(d);
    form.addEventListener("click", (e) => {
      const b = e.target.closest("[data-k]");
      if (!b) return;
      const { k } = b.dataset, n = Number(b.dataset.n);
      if (scores[k] === n) delete scores[k]; else scores[k] = n;
      form.querySelectorAll(`[data-k="${k}"]`).forEach((x) => x.setAttribute("aria-pressed", String(Number(x.dataset.n) === scores[k])));
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!film) return C.host.toast("Pick the film first");
      const v = new FormData(form);
      try {
        await C.api("debrief", { tmdb: film.id, scores, tags: v.getAll("tag"), note: v.get("note"), watched_on: v.get("on"), profile_id: v.get("room") ? Number(v.get("room")) : null });
        C.host.toast("Debrief saved");
        scores = {}; pick.set(null); form.reset();
        form.querySelectorAll("[data-k]").forEach((x) => x.setAttribute("aria-pressed", "false"));
        draw(await C.api("debriefs"));
      } catch (x) { C.host.toast(x.message); }
    });
    past.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-drop]");
      if (b && confirm("Remove this debrief?")) try { draw(await C.api("debrief/delete", { id: Number(b.dataset.drop) })); } catch (x) { C.host.toast(x.message); }
    });
  });
}
