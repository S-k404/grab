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

  // the biggest picture a srcset offers ("a.jpg 320w, b.jpg 1280w"), and its width when it says
  const largest = (srcset) => {
    let best = null;
    for (const part of String(srcset || "").split(/,\s+/)) {
      const [u, d = "1x"] = part.trim().split(/\s+/);
      const n = parseFloat(d) || 1;
      if (u && (!best || n > best.n)) best = { u, n, w: d.endsWith("w") ? n : 0 };
    }
    return best;
  };

  /** The best file an <img> stands for: {url (may be relative), w, h, name}. */
  function image(img) {
    const name = img.alt || img.title;
    const link = img.closest("a[href]");
    if (link && isPicture(link.href)) return { url: link.href, w: 0, h: 0, name };  // a thumbnail linking to the full-size picture
    const big = largest(img.getAttribute("srcset")) || largest(img.getAttribute("data-srcset"));
    const lazy = img.getAttribute("data-src") || img.getAttribute("data-original") || img.getAttribute("data-lazy-src");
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
      const url = abs(found.url) || abs(el.currentSrc || el.src);
      return url ? { ...found, url, kind: "image" } : null;
    }
    const url = backgrounds(el).map(abs).find(Boolean);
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

  return { IMG, VID, abs, isPicture, largest, image, videoUrls, backgrounds, best, siteOf, buttonOn, redditUrl, postFromLinks, postLink };
})();
