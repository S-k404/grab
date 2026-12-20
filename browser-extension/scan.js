// "Everything on this page": every picture and video file a page shows or links to.
// scanPage() runs inside the page itself (chrome.scripting copies its source there), so the only thing it uses
// from outside its own body is globalThis.grabMedia: media.js is injected into the page just before it.
// pickItems() is the popup's filter; it runs under Node for the tests.

export function scanPage() {
  const { VID, abs, isPicture, upgradeImageUrl, largest, image, videoUrls, backgrounds } = globalThis.grabMedia;
  const found = new Map();
  const add = (raw, kind, w, h, name) => {
    let url = raw && abs(raw);
    if (!url) return;
    if (kind === "image" && upgradeImageUrl) url = upgradeImageUrl(url);
    const old = found.get(url);
    if (old) {
      old.w = Math.max(old.w, w || 0);
      old.h = Math.max(old.h, h || 0);
      return;
    }
    found.set(url, { url, kind, w: w || 0, h: h || 0, name: String(name || "").replace(/\s+/g, " ").trim().slice(0, 100) });
  };

  const roots = [document];
  const allEls = [];
  for (let ri = 0; ri < roots.length; ri++) {
    for (const el of roots[ri].querySelectorAll("*")) {
      allEls.push(el);
      if (el.shadowRoot && roots.length < 300) roots.push(el.shadowRoot);
      if (allEls.length >= 20000) break;
    }
    if (allEls.length >= 20000) break;
  }
  const qAll = (sel) => roots.flatMap((r) => [...r.querySelectorAll(sel)]);

  // Collapse <picture> blocks into their single highest-resolution image (no duplicate fallback + source)
  const pictureImgs = new Set();
  for (const pic of qAll("picture")) {
    const img = pic.querySelector("img");
    if (img) pictureImgs.add(img);
    let best = img ? image(img) : { url: "", w: 0, h: 0, name: "" };
    if (!(img && isPicture(img.closest("a[href]")?.href || ""))) {
      for (const s of pic.querySelectorAll("source[srcset], source[data-srcset]")) {
        const big = largest(s.getAttribute("srcset") || s.getAttribute("data-srcset"));
        if (big && (big.w > (best.w || 0) || !best.url)) best = { ...best, url: big.u, w: big.w || best.w };
      }
    }
    if (best.url) add(best.url, "image", best.w, best.h, best.name);
  }
  for (const img of qAll("img")) {
    if (pictureImgs.has(img)) continue;
    const i = image(img);
    add(i.url, "image", i.w, i.h, i.name);
  }
  for (const v of qAll("video")) {
    for (const u of videoUrls(v)) if (u && !u.startsWith("blob:")) add(u, "video", v.videoWidth, v.videoHeight, v.title);
  }
  for (const a of qAll("audio")) {
    const urls = [a.currentSrc, a.getAttribute("src"), a.getAttribute("data-src"),
                  ...[...a.querySelectorAll("source")].map((s) => s.getAttribute("src") || s.getAttribute("data-src"))];
    for (const u of urls) if (u && !u.startsWith("blob:")) add(u, "audio", 0, 0, a.title);
  }
  for (const a of qAll("a[href]")) {
    if (VID.test(a.href)) add(a.href, "video", 0, 0, a.textContent || a.title);
    else if (isPicture(a.href)) add(a.href, "image", 0, 0, a.textContent || a.title);
  }
  for (const m of document.querySelectorAll('meta[property^="og:image"], meta[property^="og:video"], meta[name="twitter:image"]')) {
    const prop = m.getAttribute("property") || "";
    if (/^og:(image|video)(:url|:secure_url)?$/.test(prop) || m.getAttribute("name")) add(m.content, prop.startsWith("og:video") ? "video" : "image");
  }
  // pictures set as CSS backgrounds (galleries and hero images often are)
  for (const el of allEls) {
    for (const u of backgrounds(el)) add(u, "image", el.clientWidth, el.clientHeight);
  }
  return [...found.values()];
}

/** The popup's filter: pictures, videos or both, optional search query, and a minimum size (unknown sizes always pass). */
export function pickItems(items, { kind = "all", min = 0, q = "" } = {}) {
  const needle = String(q || "").trim().toLowerCase();
  return items.filter((i) => {
    const kindMatch = kind === "all" || i.kind === kind || (kind === "video" && i.kind === "stream");
    const sizeMatch = !min || !(i.w || i.h) || Math.max(i.w, i.h) >= min;
    const textMatch = !needle || (i.name || "").toLowerCase().includes(needle) || (i.url || "").toLowerCase().includes(needle);
    return kindMatch && sizeMatch && textMatch;
  });
}

/** Lightweight self-contained DOM probe for unplayed/paused streams on the page. */
export function scanStreams() {
  const out = new Map();
  const abs = (u) => {
    try {
      const x = new URL(String(u).trim(), document.baseURI);
      return /^https?:$/.test(x.protocol) ? x.href : null;
    } catch { return null; }
  };
  const kindOf = (u, fallback = "MP4") => (/\.m3u8(\?|#|$)/i.test(u) ? "HLS" : /\.mpd(\?|#|$)/i.test(u) ? "DASH" : fallback);
  const add = (raw, kind, labelText) => {
    if (!raw || /^(blob|data):/i.test(raw)) return;
    const url = abs(raw);
    if (!url || out.has(url)) return;
    out.set(url, { url, kind: kind || kindOf(url), label: labelText || `${kind || kindOf(url)} · on page` });
  };
  const roots = [document];
  let visited = 0;
  for (let ri = 0; ri < roots.length && visited < 4000; ri++) {
    for (const el of roots[ri].querySelectorAll("*")) {
      visited++;
      if (el.shadowRoot && roots.length < 200) roots.push(el.shadowRoot);
      if (visited >= 4000) break;
    }
  }
  const qAll = (sel) => roots.flatMap((r) => [...r.querySelectorAll(sel)]);

  for (const v of qAll("video, audio")) {
    const fb = v.tagName === "AUDIO" ? "Audio" : "MP4";
    for (const attr of ["currentSrc", "src", "data-src", "data-hls", "data-hls-url", "data-mp4", "data-video", "data-stream", "data-fallback-url"]) {
      const val = attr === "currentSrc" ? v.currentSrc : v.getAttribute(attr);
      if (val) add(val, kindOf(val, fb));
    }
    for (const s of v.querySelectorAll("source")) {
      const val = s.getAttribute("src") || s.getAttribute("data-src");
      if (val) add(val, kindOf(val, fb));
    }
  }
  for (const m of document.querySelectorAll('meta[property^="og:video"], meta[property^="og:audio"], meta[name="twitter:player:stream"]')) {
    const val = m.getAttribute("content");
    if (val) add(val, kindOf(val, m.getAttribute("property")?.includes("audio") ? "Audio" : "MP4"));
  }
  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const stack = [JSON.parse(s.textContent || "{}")];
      while (stack.length) {
        const n = stack.pop();
        if (Array.isArray(n)) stack.push(...n);
        else if (n && typeof n === "object") {
          if (typeof n.contentUrl === "string") add(n.contentUrl, kindOf(n.contentUrl, "Video"));
          for (const v of Object.values(n)) if (v && typeof v === "object") stack.push(v);
        }
      }
    } catch { /* ignore invalid json-ld */ }
  }
  for (const s of qAll("script:not([src])")) {
    const txt = (s.textContent || "").replace(/\\\//g, "/").replace(/\\u0026/gi, "&");
    for (const m of txt.matchAll(/(?:https?:)?\/\/[^"'\s<>\\]+?\.(?:m3u8|mpd)(?:\?[^"'\s<>\\]*)?/gi)) {
      add(m[0], kindOf(m[0]), `${kindOf(m[0])} · in script`);
    }
    for (const m of txt.matchAll(/["'](\/[^"'\s<>\\]+?\.(?:m3u8|mpd)(?:\?[^"'\s<>\\]*)?)["']/gi)) {
      add(m[1], kindOf(m[1]), `${kindOf(m[1])} · in script`);
    }
    for (const m of txt.matchAll(/(?:hls|dash|stream|playlist|mediaUrl|media_url|videoUrl|video_url|mp4Url|mp4_url|src|file)\s*[:=]\s*["']([^"']+\.(?:m3u8|mpd|mp4|webm|m4v|mov|mp3|m4a)(?:\?[^"']*)?)["']/gi)) {
      add(m[1], kindOf(m[1]), `${kindOf(m[1])} · in script`);
    }
  }
  return [...out.values()];
}

/** Results from every frame of the page in one list (the same file once, with the biggest size seen). */
export function mergeScans(lists) {
  const out = new Map();
  for (const i of lists.flat()) {
    const old = out.get(i.url);
    if (!old) out.set(i.url, { ...i });
    else Object.assign(old, { w: Math.max(old.w, i.w), h: Math.max(old.h, i.h), name: old.name || i.name });
  }
  return [...out.values()];
}
