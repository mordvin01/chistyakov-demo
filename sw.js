// Офлайн-режим и обновления.
// Саму страницу берём из сети, чтобы новая версия была видна сразу при запуске.
// Без сети или при очень медленной сети открывается сохранённая копия.
// Иконки и манифест берём из кэша и обновляем в фоне.
// CACHE совпадает с BUILD в index.html: меняйте их вместе при каждой публикации.
const CACHE = 'chistyakov-v9';
const FILES = ['./', 'index.html', 'manifest.webmanifest',
  'icons/apple-touch-icon.png', 'icons/icon-192.png', 'icons/icon-512.png', 'icons/mark.svg'];
const WAIT = 4000;

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE)
    .then(c => c.addAll(FILES.map(f => new Request(f, { cache: 'reload' }))))
    .then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  const old = caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim())
    .then(oldPages);
  e.waitUntil(old);
  // Перезагрузку не ждём: её запрос дойдёт до воркера, только когда он закончит включаться.
  old.then(pages => pages.forEach(page => page.navigate && page.navigate(page.url).catch(() => {}))).catch(() => {});
});

// Открытая страница отвечает, какой она версии, и сама решает, когда обновиться.
// Страницы прежних версий ответить не умеют: их перезагружаем отсюда.
async function oldPages() {
  const pages = await self.clients.matchAll({ type: 'window' });
  const silent = await Promise.all(pages.map(page => new Promise(done => {
    const channel = new MessageChannel();
    channel.port1.onmessage = () => done(false);
    setTimeout(() => done(true), 1500);
    page.postMessage({ build: CACHE }, [channel.port2]);
  })));
  return pages.filter((page, i) => silent[i]);
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET' || new URL(req.url).origin !== location.origin) return;
  e.respondWith(req.mode === 'navigate' ? page(e) : file(e));
});

// Копию кладём в кэш, не задерживая показ страницы.
function keep(e, net, key) {
  e.waitUntil(net.then(res => {
    if (!res.ok) return;
    const copy = res.clone();
    return caches.open(CACHE).then(c => c.put(key, copy));
  }).catch(() => {}));
}

async function page(e) {
  const key = new URL(e.request.url);
  key.search = '';
  const net = fetch(e.request.url, { cache: 'no-cache', credentials: 'same-origin', redirect: 'manual' });
  keep(e, net, key.href);
  try {
    return await Promise.race([net, new Promise((_, late) => setTimeout(late, WAIT))]);
  } catch {
    return (await caches.match(key.href)) || (await caches.match('./')) || net;
  }
}

async function file(e) {
  const net = fetch(e.request, { cache: 'no-cache' });
  keep(e, net, e.request);
  return (await caches.match(e.request, { ignoreSearch: true })) || net;
}
