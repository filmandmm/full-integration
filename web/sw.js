// Offline cache. Everything is network-first so a new version on the PC shows up on the next open;
// the cached copy is only used when the PC can't be reached. Old caches are deleted on activate.
const C = "cinema-v27";
const SHELL = ["./", "index.html", "styles.css", "app.js", "blindspots.js", "modules/craft.js", "modules/craft-program.js", "modules/craft-audit.js", "modules/craft-forensics.js", "modules/craft.css", "manifest.webmanifest", "icon.svg"];
self.addEventListener("install", (e) => e.waitUntil(caches.open(C).then((c) => c.addAll(SHELL.map((u) => new Request(u, { cache: "reload" })))).then(() => self.skipWaiting())));
self.addEventListener("activate", (e) => e.waitUntil(
  caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== C).map((k) => caches.delete(k)))).then(() => self.clients.claim())));
self.addEventListener("fetch", (e) => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin || u.pathname.includes("/api/")) return;
  e.respondWith(fetch(e.request, { cache: "no-store" })
    .then((r) => { if (r.ok) { const cp = r.clone(); caches.open(C).then((c) => c.put(e.request, cp)); } return r; })
    .catch(() => caches.match(e.request, { cacheName: C }).then((r) => r || caches.match(e.request))));
});
