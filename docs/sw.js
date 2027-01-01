const APP_CACHE = "paperang-app-v5";
const SHARE_CACHE = "paperang-share-v1";
const ASSETS = ["./", "./index.html", "./app.js?v=5", "./paperang.mjs?v=5", "./manifest.json", "./icon-192.png", "./icon-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(APP_CACHE).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== APP_CACHE && k !== SHARE_CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);

  // Android Web Share Target (POST multipart/form-data from Google Photos / Gallery / text apps)
  if (e.request.method === "POST" && url.pathname.endsWith("/share-target")) {
    e.respondWith((async () => {
      const form = await e.request.formData();
      const cache = await caches.open(SHARE_CACHE);
      await cache.delete("./_shared_image");
      await cache.delete("./_shared_text");

      const file = form.get("image");
      if (file && typeof file.arrayBuffer === "function" && file.size > 0) {
        const buf = await file.arrayBuffer();
        await cache.put(
          "./_shared_image",
          new Response(buf, { headers: { "Content-Type": file.type || "image/jpeg" } }),
        );
        return Response.redirect("./?shared=image", 303);
      }

      const text = [form.get("title"), form.get("text"), form.get("url")].filter(Boolean).join("\n");
      if (text) {
        await cache.put("./_shared_text", new Response(text, { headers: { "Content-Type": "text/plain" } }));
        return Response.redirect("./?shared=text", 303);
      }

      return Response.redirect("./", 303);
    })());
    return;
  }

  // Network-first (bypassing HTTP cache) so GitHub Pages updates arrive immediately, with offline fallback
  if (e.request.method === "GET" && url.origin === self.location.origin) {
    e.respondWith(
      fetch(e.request, { cache: "no-cache" })
        .then((res) => {
          if (res.ok) {
            const copy = res.clone();
            caches.open(APP_CACHE).then((c) => c.put(e.request, copy));
          }
          return res;
        })
        .catch(() => caches.match(e.request)),
    );
  }
});
