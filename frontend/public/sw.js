// EmBird Offline-Capable Service Worker
const SHELL_CACHE = 'embird-shell-v1'
const EDITION_CACHE = 'embird-editions-v1'

const SHELL_ASSETS = [
  '/',
  '/index.html',
  '/manifest.json',
  '/embird-logo-bird-v2.png',
  '/embird-logo-192x192.png',
  '/embird-text.svg',
]

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => {})
  )
  self.skipWaiting()
})

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key !== SHELL_CACHE && key !== EDITION_CACHE)
          .map((key) => caches.delete(key))
      )
    )
  )
  self.clients.claim()
})

function isCacheableBriefingApi(url) {
  const path = url.pathname
  return (
    path === '/api/topics' ||
    /\/api\/[^/]+\/editions(\/.*)?$/.test(path) ||
    /\/api\/[^/]+\/edition\.json$/.test(path) ||
    /\/api\/[^/]+\/stories\/\d+$/.test(path) ||
    /\/api\/[^/]+\/news\/clusters$/.test(path)
  )
}

self.addEventListener('fetch', (event) => {
  const { request } = event
  if (request.method !== 'GET') return

  const url = new URL(request.url)
  if (url.origin !== self.location.origin) return

  // Network-first with offline cache fallback for briefing API payloads
  if (isCacheableBriefingApi(url)) {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response.ok) {
            const copy = response.clone()
            caches.open(EDITION_CACHE).then((cache) => cache.put(request, copy))
          }
          return response
        })
        .catch(() => caches.match(request))
    )
    return
  }

  // Skip caching other API routes (auth, search, stats, etc.)
  if (url.pathname.startsWith('/api/')) return

  // Navigation requests: network-first, falling back to cached SPA shell
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(() => caches.match('/index.html'))
    )
    return
  }

  // Static assets: stale-while-revalidate
  event.respondWith(
    caches.match(request).then((cached) => {
      const networkFetch = fetch(request)
        .then((response) => {
          if (response.ok) {
            const copy = response.clone()
            caches.open(SHELL_CACHE).then((cache) => cache.put(request, copy))
          }
          return response
        })
        .catch(() => cached)
      return cached || networkFetch
    })
  )
})
