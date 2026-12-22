const CACHE = "tap-fare-v42";
const CORE = ["/", "/staff", "/agent", "/static/index.html", "/static/agent.html", "/static/styles.css?v=42", "/static/app.js?v=42", "/static/agent.js?v=42", "/static/manifest.webmanifest"];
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
  if (url.origin === self.location.origin) {
    event.respondWith(caches.match(event.request).then((cached) => cached || fetch(event.request).then((response) => {
      if (response.ok) caches.open(CACHE).then((cache) => cache.put(event.request, response.clone()));
      return response;
    })));
  }
});
