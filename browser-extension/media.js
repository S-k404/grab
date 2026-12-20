// What a picture or video on a page really is: the full-size file behind a thumbnail, the largest srcset
// candidate, a lazy-loaded source, a video's own file, a CSS background, the post it belongs to.
// "Everything on page" (scan.js, injected after this file), the hover button (overlay.js) and the Reddit buttons
// (reddit.js) all use it. It's a classic script so it can be a content script, and it only sets itself up once
// however often it's injected. The service worker, the popup and the Node tests import it for the pure helpers.
globalThis.grabMedia ||= (() => {
  const IMG = /\.(jpe?g|png|gif|webp|avif|bmp|tiff?|heic)(\?|#|$)/i;
  const VID = /\.(mp4|m4v|webm|mov|mkv|ogv)(\?|#|$)/i;

  /** An absolute http(s) address, or null (data:, blob:, and SVGs, which are icons and logos). */
  const abs = (u) => {
    try {
      const x = new URL(String(u).trim(), document.baseURI);
      return /^https?:$/.test(x.protocol) && !/\.svg(\?|#|$)/i.test(x.pathname) ? x.href : null;
    } catch { return null; }
  };

  // a link to a picture file (a wiki's "/wiki/File:Name.jpg" is a page about it, not the file)
  const isPicture = (href) => IMG.test(href) && !/\/wiki\/[^/?#]+:/.test(href);

  /** Upgrade resized/thumbnail/proxy CDN image URLs to their full-resolution original. */
  function upgradeImageUrl(raw, depth = 0) {
    if (depth > 2 || !raw || !/^https?:\/\//i.test(raw)) return raw;
    let u;
    try { u = new URL(raw); } catch { return raw; }
    const host = u.hostname.toLowerCase(), path = u.pathname;
    // Next.js /_next/image?url=...
    if (path.startsWith("/_next/image") && u.searchParams.get("url")) {
      try {
        const inner = new URL(decodeURIComponent(u.searchParams.get("url")), u.origin).href;
        if (inner !== raw) return upgradeImageUrl(inner, depth + 1);
      } catch { /* keep */ }
    }
    // Cloudflare Image Resizing /cdn-cgi/image/<opts>/<target>
    const cf = /^\/cdn-cgi\/image\/[^/]+\/(.+)$/.exec(path);
    if (cf) {
      try {
        const target = /^https?:\/\//i.test(cf[1]) ? cf[1] + u.search : new URL("/" + cf[1].replace(/^\/+/, ""), u.origin).href + u.search;
        if (target !== raw) return upgradeImageUrl(target, depth + 1);
      } catch { /* keep */ }
    }
    // Substack image proxy
    if (host.endsWith("substackcdn.com") && path.includes("/image/fetch/")) {
      const m = /\/(https?(?:%3A|:)(?:%2F|\/){2}.+)$/i.exec(path);
      if (m) { try { return decodeURIComponent(m[1]); } catch { /* keep */ } }
    }
    // Wikimedia / Wikipedia thumbnails (non-SVG)
    if (host === "upload.wikimedia.org" && path.includes("/thumb/")) {
      const m = /^(\/wikipedia\/[^/]+)\/thumb\/(.+)\/[^/]+$/.exec(path);
      if (m && !/\.svg$/i.test(m[2])) return `${u.origin}${m[1]}/${m[2]}`;
    }
    // Fandom / Wikia
    if (/\.(wikia\.nocookie\.net|fandom\.com)$/.test(host) && path.includes("/revision/latest/")) {
      return `${u.origin}${path.split("/revision/latest/")[0]}/revision/latest`;
    }
    // Pinterest
    if (host === "i.pinimg.com") {
      const m = /^\/(?:75x75_RS|170x|236x|474x|564x|600x315|736x|1200x)\/(.+)$/.exec(path);
      if (m) return `${u.origin}/originals/${m[1]}`;
    }
    // Imgur 1-letter thumbnails
    if (host === "i.imgur.com") {
      const m = /^\/([A-Za-z0-9]{7}|[A-Za-z0-9]{5})[sbtmlh]\.(jpe?g|png|webp|gif)$/i.exec(path);
      if (m) return `${u.origin}/${m[1]}.${m[2]}`;
    }
    // WordPress Jetpack Photon & -WxH thumbnails
    if (/^i[0-3]\.wp\.com$/.test(host) && path.split("/").length >= 3) {
      try {
        const inner = new URL("https://" + path.replace(/^\/+/, ""));
        for (const [k, v] of u.searchParams) if (!/^(w|h|resize|fit|crop|quality|ssl|strip)$/i.test(k)) inner.searchParams.set(k, v);
        return upgradeImageUrl(inner.href, depth + 1);
      } catch { /* keep */ }
    }
    if (path.includes("/wp-content/uploads/")) {
      const np = path.replace(/-\d{2,4}x\d{2,4}(\.(?:jpe?g|png|webp|gif|avif))$/i, "$1");
      if (np !== path) return `${u.origin}${np}${u.search}`;
    }
    // Shopify CDN
    if (host === "cdn.shopify.com" || /\/cdn\/shop\/(files|products)\//.test(path)) {
      const np = path.replace(/_(?:pico|icon|thumb|small|compact|medium|large|grande|\d{2,4}x\d{0,4}(?:_crop_\w+)?)(\.(?:jpe?g|png|webp|gif|avif))$/i, "$1");
      const nu = new URL(u.href);
      nu.pathname = np;
      nu.searchParams.delete("width");
      nu.searchParams.delete("height");
      return nu.href;
    }
    // Google / Blogger
    if (/(^|\.)(googleusercontent\.com|bp\.blogspot\.com|ggpht\.com)$/.test(host)) {
      let np = path.replace(/=[whs]\d+[^/?#]*$/, "=s0");
      if (np === path) np = path.replace(/\/[whs]\d+(?:-[a-z0-9-]+)*\/([^/]+)$/i, "/s0/$1");
      if (np !== path) return `${u.origin}${np}${u.search}`;
    }
    // Medium / Miro
    if (host === "miro.medium.com") {
      const np = path.replace(/^\/v2\/resize:fit:\d+(?:\/format:webp)?\//, "/v2/").replace(/^\/max\/\d+\//, "/max/4096/");
      if (np !== path) return `${u.origin}${np}${u.search}`;
    }
    // Tumblr
    if (host.endsWith("media.tumblr.com")) {
      let np = path.replace(/\/s\d{2,4}x\d{2,4}\//, "/s2048x3072/");
      if (np === path) np = path.replace(/_(?:250|400|500|540|640)(\.(?:jpe?g|png|gif|webp))$/i, "_1280$1");
      if (np !== path) return `${u.origin}${np}${u.search}`;
    }
    // Discord proxy
    if (host === "media.discordapp.net" && path.startsWith("/attachments/")) {
      const nu = new URL(u.href);
      nu.hostname = "cdn.discordapp.com";
      for (const k of ["width", "height", "format", "quality"]) nu.searchParams.delete(k);
      return nu.href;
    }
    // Twitter / X
    if (host === "pbs.twimg.com" && path.startsWith("/media/")) {
      const nu = new URL(u.href);
      nu.pathname = path.replace(/:(orig|large|medium|small|thumb)$/i, "");
      if (nu.pathname !== path || nu.searchParams.get("name") !== "orig") {
        nu.searchParams.set("name", "orig");
        return nu.href;
      }
    }
    // Reddit preview -> i.redd.it
    if (host === "preview.redd.it" && /\.(jpe?g|png|gif|webp)$/i.test(path)) {
      const name = path.split("/").pop().split("-v0-").pop();
      return `https://i.redd.it/${name}`;
    }
    return raw;
  }

  // the biggest picture a srcset offers ("a.jpg 320w, b.jpg 1280w"), handling URLs with commas and tight commas
  const largest = (srcset) => {
    let best = null;
    const raw = String(srcset || "").trim();
    if (!raw) return null;
    for (const m of raw.matchAll(/((?:[^\s,]|,(?!\s*(?:https?:|\/\/|\/)))+)(?:\s+(\d+(?:\.\d+)?)(w|x))?(?:\s*,\s*|$)/gi)) {
      const u = (m[1] || "").replace(/,+$/, "");
      if (!u || u.startsWith("data:")) continue;
      const num = m[2] ? parseFloat(m[2]) : 1;
      const unit = m[3] || "x";
      const score = unit === "w" ? num : num * 1000;
      if (!best || score > best.score) best = { u, n: num, w: unit === "w" ? num : 0, score };
    }
    return best;
  };

  /** The best file an <img> stands for: {url (may be relative), w, h, name}. */
  function image(img) {
    const name = img.alt || img.title;
    const link = img.closest("a[href]");
    if (link) {
      const lb = link.getAttribute("data-pswp-src") || link.getAttribute("data-lg-src") || link.getAttribute("data-src");
      if (lb && !/^(data|blob|javascript):/i.test(lb)) return { url: lb, w: 0, h: 0, name };
      if (isPicture(link.href)) return { url: link.href, w: 0, h: 0, name };  // a thumbnail linking to the full-size picture
    }
    for (const attr of ["data-orig-file", "data-large-file", "data-full-src", "data-full", "data-full-url", "data-hi-res-src", "data-highres", "data-zoom-image", "data-zoom", "data-src-large"]) {
      const full = img.getAttribute(attr);
      if (full && !full.startsWith("data:")) return { url: full, w: 0, h: 0, name };
    }
    const big = largest(img.getAttribute("srcset")) || largest(img.getAttribute("data-srcset")) || largest(img.getAttribute("data-lazy-srcset"));
    const lazy = img.getAttribute("data-src") || img.getAttribute("data-original") || img.getAttribute("data-lazy-src") || img.getAttribute("data-actualsrc") || img.getAttribute("data-lazy");
    const nw = img.naturalWidth, nh = img.naturalHeight;
    if (big && big.w) return { url: big.u, w: big.w, h: nw ? Math.round(big.w * nh / nw) : 0, name };
    if (big) return { url: big.u, w: nw * big.n, h: nh * big.n, name };
    if (lazy && (!img.currentSrc || img.currentSrc.startsWith("data:") || nw < 50)) return { url: lazy, w: 0, h: 0, name };
    return { url: img.currentSrc || img.src, w: nw, h: nh, name };
  }

  /** Every address a <video> mentions (some are blob:, some empty). */
  const videoUrls = (v) => [
    v.currentSrc, v.getAttribute("src"), v.getAttribute("data-src"), v.getAttribute("data-hls"),
    v.getAttribute("data-hls-url"), v.getAttribute("data-mp4"), v.getAttribute("data-video"),
    v.getAttribute("data-stream"), v.getAttribute("data-fallback-url"),
    ...[...v.querySelectorAll("source")].map((s) => s.getAttribute("src") || s.getAttribute("data-src")),
  ];

  /** The pictures in an element's CSS background. */
  const backgrounds = (el) => {
    const bg = getComputedStyle(el).backgroundImage;
    return bg && bg !== "none" ? [...bg.matchAll(/url\(["']?([^"')]+)["']?\)/g)].map((m) => m[1]) : [];
  };

  /**
   * The one file to download for an element: {url, kind: "image"|"video", w, h, name}. A video fed in pieces
   * (blob:) has url "" - it has no file of its own. null: there's nothing here.
   */
  function best(el) {
    if (!el) return null;
    if (el.localName === "video") {
      const urls = videoUrls(el).filter((u) => u && !u.startsWith("blob:")).map(abs).filter(Boolean);
      const url = urls.find((u) => VID.test(u)) || urls.find((u) => /\.(m3u8|mpd)(\?|#|$)/i.test(u)) || urls[0] || "";
      return { url, kind: "video", w: el.videoWidth, h: el.videoHeight, name: el.title || "" };
    }
    if (el.localName === "img") {
      const found = image(el);
      // a <picture> may offer a bigger file for this screen than the one showing
      if (el.parentElement?.localName === "picture" && !isPicture(el.closest("a[href]")?.href || "")) {
        for (const s of el.parentElement.querySelectorAll("source[srcset]")) {
          const big = (!s.media || matchMedia(s.media).matches) && largest(s.getAttribute("srcset"));
          if (big && big.w > (found.w || 0)) Object.assign(found, { url: big.u, w: big.w, h: 0 });
        }
      }
      const rawUrl = abs(found.url) || abs(el.currentSrc || el.src);
      const url = rawUrl ? upgradeImageUrl(rawUrl) : null;
      return url ? { ...found, url, kind: "image" } : null;
    }
    const rawBg = backgrounds(el).map(abs).find(Boolean);
    const url = rawBg ? upgradeImageUrl(rawBg) : null;
    return url ? { url, kind: "image", w: el.clientWidth, h: el.clientHeight, name: "" } : null;
  }

  /** Host name as you think of the site: "www.x.com" and "old.reddit.com" are "x.com" and "reddit.com". */
  const siteOf = (url) => {
    try { return new URL(url).hostname.toLowerCase().replace(/^(www|m|mobile|old|new)\./, ""); } catch { return ""; }
  };

  /** Is the hover button on for this page? settings: {all: true, off: ["x.com", …]} (a site covers its subdomains). */
  const buttonOn = (url, { all = true, off = [] } = {}) => {
    const host = siteOf(url);
    return all !== false && !off.some((s) => host === s || host.endsWith("." + s));
  };

  /** "/r/pics/comments/abc/title/" -> the post's full address; "" for anything else. */
  const redditUrl = (permalink) =>
    (/^\/(r|u|user)\/[\w-]+\/comments\/\w+(\/[^?#]*)?$/.test(permalink || "") ? "https://www.reddit.com" + permalink : "");

  /** Among the links in a post on X or Instagram, the one to the post itself. */
  function postFromLinks(site, hrefs) {
    const pattern = site === "x.com" || site === "twitter.com" ? /^\/\w+\/status\/\d+/
      : site === "instagram.com" ? /^\/(?:[\w.]+\/)?(?:p|reel|reels|tv)\/[\w-]+/ : null;
    for (const href of pattern ? hrefs : []) {
      try {
        const u = new URL(href), m = siteOf(href) === site && pattern.exec(u.pathname);
        if (m) return u.origin + m[0];
      } catch { /* not a link */ }
    }
    return "";
  }

  // closest() that also climbs out of shadow roots (Reddit's video player lives in one)
  const up = (el, selector) => {
    for (let n = el; n; n = n.getRootNode?.().host) {
      const hit = n.closest?.(selector);
      if (hit) return hit;
    }
    return null;
  };

  /** The post a video is in (Reddit, X, Instagram), or "". */
  function postLink(el) {
    const site = siteOf(location.href);
    if (site === "reddit.com") {
      const post = up(el, "shreddit-post[permalink], .thing[data-permalink]");
      return post ? redditUrl(post.getAttribute("permalink") || post.getAttribute("data-permalink")) : "";
    }
    const article = up(el, "article");
    if (!article) return "";
    // the timestamp link is the post's own (a quoted post inside it comes with other links)
    const links = [...article.querySelectorAll("a[href]")].sort((a, b) => !!b.querySelector("time") - !!a.querySelector("time"));
    return postFromLinks(site, links.map((a) => a.href));
  }

  return { IMG, VID, abs, isPicture, upgradeImageUrl, largest, image, videoUrls, backgrounds, best, siteOf, buttonOn, redditUrl, postFromLinks, postLink };
})();
