// 把记账页存在手机上，打开时直接用存着的，不等网络。只管“/”和它用到的脚本、样式：
// 账目和登录一律照常问服务器，这里碰都不碰；管理后台也不归它管。
//
// 最前面的 VERSION 和 FILES 由 app/web.py 加上。网页有改动，这个文件就跟着变，浏览器发现后在后台存好新版，下次打开就是新的。

const CACHE = `page-${VERSION}`;

/** 一个不少、都是同一版，才存下来。服务器正好在更新时会对不上，这次就算了，浏览器过后会再试 */
async function save() {
  const got = await Promise.all(
    FILES.map(async (path) => {
      const resp = await fetch(path);
      if (!resp.ok || resp.headers.get("X-Web-Version") !== VERSION) throw new Error(`${path} 不是这一版`);
      return [path, resp];
    })
  );
  const cache = await caches.open(CACHE);
  await Promise.all(got.map(([path, resp]) => cache.put(path, resp)));
}

/** 存储出了问题就当没存过，照常走网络 */
const orNothing = (promise) => promise.catch(() => undefined);

/** 网页只用这一版存的 */
async function openPage(event) {
  const saved = await orNothing(caches.open(CACHE).then((cache) => cache.match("/", { ignoreVary: true })));
  if (saved) return saved;
  event.waitUntil(orNothing(save())); // 被系统清掉了，重新存一份
  return fetch(event.request);
}

/** 脚本和样式的网址里有版本号，在哪一版里找到的都不会错 */
async function openFile(request, path) {
  return (await orNothing(caches.match(path, { ignoreVary: true }))) || fetch(request);
}

self.addEventListener("install", (event) => event.waitUntil(save().then(() => self.skipWaiting())));

self.addEventListener("activate", (event) => {
  // 上一版先留着：可能有个页面刚用它打开到一半。再早的清掉
  const clean = async () => {
    const others = (await caches.keys()).filter((name) => name.startsWith("page-") && name !== CACHE);
    await Promise.all(others.slice(0, -1).map((name) => caches.delete(name)));
  };
  event.waitUntil(clean());
});

self.addEventListener("fetch", (event) => {
  const { method, mode, url } = event.request;
  const { origin, pathname } = new URL(url);
  if (method !== "GET" || origin !== location.origin) return;
  if (mode === "navigate") {
    if (pathname === "/") event.respondWith(openPage(event));
  } else if (pathname.startsWith("/s/")) {
    event.respondWith(openFile(event.request, pathname));
  }
});
