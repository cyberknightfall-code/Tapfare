const CACHE = "tap-fare-v52";
const CORE = ["/", "/staff", "/agent", "/static/index.html", "/static/agent.html", "/static/styles.css?v=48", "/static/wallet-design.css?v=50", "/static/app.js?v=49", "/static/transit-map.css?v=2", "/static/transit-map.js?v=2", "/static/leaflet/leaflet.css", "/static/leaflet/leaflet.js", "/static/agent.js?v=45", "/static/manifest.webmanifest", "/static/icon-192.png", "/static/icon-512.png", "/static/icon-maskable-512.png", "/static/favicon.ico?v=2", "/static/icon-192.png?v=2"];
self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(CORE)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (
    event.request.method !== "GET"
    || url.pathname.startsWith("/api/")
    || event.request.headers.has("authorization")
    || event.request.headers.has("x-operator-key")
  ) return;
  if (["/privacy", "/terms", "/refunds", "/cookies", "/contact", "/delete-account"].includes(url.pathname)) {
    event.respondWith(fetch(event.request));
    return;
  }
  if (url.origin === self.location.origin) {
    event.respondWith(caches.match(event.request).then((cached) => cached || fetch(event.request).then((response) => {
      if (response.ok) caches.open(CACHE).then((cache) => cache.put(event.request, response.clone()));
      return response;
    })));
  }
});
