/* ============================================================================
   Spotify Pro Service Worker — PWA App Shell + Offline Played Audio Cache
============================================================================ */

const SHELL_CACHE = 'spotify-pro-shell-v6';
const AUDIO_CACHE = 'spotify-pro-audio-v1';
const ART_CACHE = 'spotify-pro-art-v1';
const SHELL_ASSETS = [
  '/offline-shell',
  '/manifest.webmanifest',
  '/icon-192.png'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE)
      .then((cache) => cache.addAll(SHELL_ASSETS).catch(() => { }))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  const keep = new Set([SHELL_CACHE, AUDIO_CACHE, ART_CACHE]);
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => !keep.has(k)).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

async function buildRangeResponse(cachedResponse, rangeHeader) {
  if (!rangeHeader) return cachedResponse;
  const match = /bytes=(\d+)-(\d*)/.exec(rangeHeader);
  if (!match) return cachedResponse;
  const buf = await cachedResponse.arrayBuffer();
  const total = buf.byteLength;
  const start = Math.min(Number(match[1]), total - 1);
  const end = match[2] ? Math.min(Number(match[2]), total - 1) : total - 1;
  if (start > end || total === 0) {
    return new Response(null, {
      status: 416,
      headers: { 'Content-Range': `bytes */${total}` }
    });
  }
  const sliced = buf.slice(start, end + 1);
  return new Response(sliced, {
    status: 206,
    statusText: 'Partial Content',
    headers: {
      'Content-Type': cachedResponse.headers.get('Content-Type') || 'audio/mp4',
      'Content-Range': `bytes ${start}-${end}/${total}`,
      'Content-Length': String(sliced.byteLength),
      'Accept-Ranges': 'bytes'
    }
  });
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);

  // 1. Audio streams: Serve from offline AUDIO_CACHE first if already played/cached!
  if (url.pathname.startsWith('/api/stream/') && !url.pathname.endsWith('/warmup')) {
    event.respondWith(
      caches.open(AUDIO_CACHE).then(async (cache) => {
        const cached = await cache.match(url.pathname);
        if (cached) {
          return buildRangeResponse(cached, req.headers.get('Range'));
        }
        return fetch(req);
      })
    );
    return;
  }

  // 2. Skip caching mutable/live API calls and auth/reset pages
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname === '/login' ||
    url.pathname === '/signup' ||
    url.pathname.includes('password-reset') ||
    url.pathname.startsWith('/auth/')
  ) {
    return;
  }

  // 3. Cached album/artist artwork images (cache-first when already cached offline)
  if (req.destination === 'image' && url.origin !== self.location.origin) {
    event.respondWith(
      caches.open(ART_CACHE).then(async (cache) => {
        const cached = await cache.match(req);
        if (cached) return cached;
        return fetch(req);
      })
    );
    return;
  }

  // 4. App shell & navigation routes: Network-first with a cached offline app shell
  if (url.origin === self.location.origin) {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.status === 200 && !res.redirected) {
            const copy = res.clone();
            const cacheKey = (url.pathname.startsWith('/track/') || url.pathname.startsWith('/playlist/') || url.pathname.startsWith('/artist/'))
              ? '/dashboard'
              : req;
            caches.open(SHELL_CACHE).then((c) => c.put(cacheKey, copy)).catch(() => { });
          }
          return res;
        })
        .catch(() => req.mode === 'navigate'
          ? caches.match('/offline-shell').then((r) => r || caches.match(req))
          : caches.match(req))
    );
  }
});
