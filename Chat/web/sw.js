/* 1102-C: 壳SWR+媒体cache-first —— 手机HTTP缓存被iOS整体驱逐(1102案: 11-01晚起iPhone每次冷开
 * woff2/头像/图标全量200重下, 连immutable字体都照拉; 主人手机300G+空闲非储存压力), 改由 Cache API
 * (SW caches, 远比HTTP网络缓存持久)兜底: /media/* /icons/* 全接管.
 * 策略: 壳(HTML/manifest)=SWR(命中即回+后台静默校准, 忘bump CACHE_V最多滞后一开);
 *       /media/* /icons/* =纯cache-first(immutable+键唯一, 零后台校准); /api/*不拦截(数据须新鲜).
 * 副产物: 字体css?r=N重挂的请求也被缓存吸收, 不再触发woff2在途杀死+重下(1102案会话内双下载指纹).
 * ⚠任何前端/媒体/字体改动 → 一律 bump CACHE_V(activate清chat-*旧缓存全量重拉)=唯一破缓存手段;
 *   媒体键剥query(?r=/?v=均无效); 字体包装css文件名固定,"换新文件名"仅对woff2子集成立.
 * install只预缓存壳: addAll('./icons/*')在/chat作用域落带前缀键, 与fetch的norm键不一致, 故图标/媒体首开自然落缓存.
 */
const CACHE_V = 'chat-v1102c2';
const API = p => p.startsWith('/api/') || p.startsWith('/chat/api/');
const MEDIA = p => p.startsWith('/media/') || p.startsWith('/chat/media/') || p.startsWith('/icons/') || p.startsWith('/chat/icons/');
const norm = p => (p === '/chat' || p.startsWith('/chat/')) ? (p.slice(5) || '/') : p;   /* 剥前缀统一cache键 */

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE_V)
    .then(c => c.addAll(['./', './manifest.json']))
    .then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(ks => Promise.all(ks.filter(k => k.startsWith('chat-') && k !== CACHE_V).map(k => caches.delete(k))))   /* 只清自家缓存, 不误伤同源其他应用 */
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;
  const u = new URL(e.request.url);
  if (u.origin !== self.location.origin || API(u.pathname)) return;
  const media = MEDIA(u.pathname);
  e.respondWith((async () => {
    const c = await caches.open(CACHE_V);
    const key = media ? new Request(norm(u.pathname)) : e.request;   /* 媒体键剥query+剥/chat前缀(css?r=N重挂同键命中) */
    const hit = await c.match(key);
    if (hit) {                                   /* 媒体immutable零校准; 壳fire-and-forget后台校准 */
      if (!media) fetch(e.request, { cache: 'no-cache' })
        .then(r => { if (r && r.ok) c.put(key, r.clone()) }).catch(() => {});
      return hit;
    }
    const net = fetch(e.request, { cache: 'no-cache' })              /* 协商式: etag 304快; 304非ok不覆写 */
      .then(r => { if (r && r.ok) c.put(key, r.clone()); return r; })
      .catch(() => null);
    return (await net) || new Response('offline & no cache', { status: 504, statusText: 'offline' });
  })());
});
