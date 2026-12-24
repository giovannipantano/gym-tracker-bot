const CACHE_NAME = "gym-tracker-cache-v7";
const SHELL = "/";
const STATIC_ASSETS = ["/static/manifest.json", "/static/icons/icon-192.png", "/static/icons/favicon-32.png"];

// Sul PC di sviluppo la pagina arriva sempre dal server, così le modifiche si vedono al primo ricaricamento
const IS_DEV = ["localhost", "127.0.0.1"].includes(self.location.hostname);

// Salva la pagina insieme ai file con versione (?v=...) che usa, così la prossima apertura non ha bisogno della rete.
// Prima i file e poi la pagina: se qualcosa non arriva, resta in uso la copia precedente, completa.
async function storeShell(response) {
  const cache = await caches.open(CACHE_NAME);
  const text = await response.clone().text();
  const assets = [...new Set([...text.matchAll(/"(\/static\/vendor\/[^"]+\?v=[^"]+)"/g)].map((m) => m[1]))];
  for (const url of assets) {
    if (!(await cache.match(url))) await cache.add(url);
  }
  const previous = await cache.match(SHELL);
  const changed = !!previous && (await previous.text()) !== text;
  await cache.put(SHELL, response);
  // Via le versioni vecchie degli stessi file
  for (const request of await cache.keys()) {
    const url = new URL(request.url);
    if (url.pathname.startsWith("/static/vendor/") && !assets.includes(url.pathname + url.search)) await cache.delete(request);
  }
  return changed;
}

self.addEventListener("install", (event) => {
  // Ogni risorsa è aggiunta separatamente: se una non risponde, l'installazione non fallisce per intero
  event.waitUntil(Promise.allSettled([
    fetch(SHELL, { cache: "no-cache" }).then((r) => (r.ok ? storeShell(r) : null)),
    ...STATIC_ASSETS.map((url) => caches.open(CACHE_NAME).then((cache) => cache.add(url)))
  ]));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))))
  );
  self.clients.claim();
});

// La pagina si apre subito dalla copia sul telefono; intanto si scarica quella nuova per la volta dopo.
// Se è cambiata, l'app lo viene a sapere e propone di aggiornare.
async function openShell(event) {
  const cache = await caches.open(CACHE_NAME);
  const saved = await cache.match(SHELL);
  const update = fetch(SHELL, { cache: "no-cache" }).then(async (response) => {
    if (!response.ok) return { response, changed: false };
    const changed = await storeShell(response.clone()).catch(() => false);
    return { response, changed };
  });
  if (!saved || IS_DEV) {
    return update.then((u) => u.response).catch(() => saved || Response.error());
  }
  event.waitUntil(update.then(async ({ changed }) => {
    if (!changed) return;
    // Con una rete veloce il controllo finisce prima che la pagina sia aperta: la si aspetta per qualche secondo
    for (let i = 0; i < 20; i++) {
      const client = await self.clients.get(event.resultingClientId);
      if (client) return client.postMessage({ type: "new-version" });
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
  }).catch(() => {}));
  return saved;
}

self.addEventListener("fetch", (event) => {
  // Solo richieste GET: le altre non sono memorizzabili in cache
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);

  // Le chiamate API verso il database devono sempre transitare sulla rete
  if (url.pathname.startsWith("/api/") || url.pathname === "/unsubscribe") return;

  if (url.origin === self.location.origin && url.pathname === SHELL && event.request.mode === "navigate") {
    event.respondWith(openShell(event));
    return;
  }

  // File con la versione nell'indirizzo: non cambiano mai, quindi la copia sul telefono è sempre buona
  const versioned = url.origin === self.location.origin && url.pathname.startsWith("/static/vendor/") && url.searchParams.has("v");
  const fromNetwork = () => fetch(event.request).then((response) => {
    if (response && response.status === 200) {
      const copy = response.clone();
      caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
    }
    return response;
  });
  event.respondWith(versioned
    ? caches.match(event.request).then((saved) => saved || fromNetwork())
    : fromNetwork().catch(() => caches.match(event.request).then((saved) => saved || Response.error())));
});
