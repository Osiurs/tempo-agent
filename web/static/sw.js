// Service worker - cache-first for static assets, network-first for HTML pages
const CACHE_NAME = 'tempo-v0.9.0-r2';
const STATIC_ASSETS = [
  '/static/app.tailwind.css',
  '/static/app.css',
  '/static/app.js',
  '/static/manifest.json',
  '/static/vendor/htmx.min.js',
  '/static/vendor/alpine.min.js',
  '/static/vendor/ph-regular.css',
  '/static/vendor/ph-fill.css',
  '/static/vendor/ph-bold.css',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(STATIC_ASSETS).catch(() => {})));
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then(keys =>
    Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)))
  ));
  self.clients.claim();
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  if (url.pathname === '/login' || url.pathname === '/logout' || url.pathname.startsWith('/api/') || url.pathname.startsWith('/tempo-local/')) return;

  // Cache-first for /static
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(
      caches.match(e.request).then(hit => hit || fetch(e.request).then(res => {
        if (res.ok) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(e.request, clone));
        }
        return res;
      }))
    );
    return;
  }

  // Network-first for HTML pages; fall back to cached HTML when offline
  if (e.request.headers.get('accept')?.includes('text/html') && !e.request.headers.get('hx-request')) {
    e.respondWith(
      fetch(e.request).then(res => {
        if (res.ok && !res.redirected) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(e.request, clone));
        }
        return res;
      }).catch(() => caches.match(e.request))
    );
  }
});
