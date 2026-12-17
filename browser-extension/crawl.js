// Crawl: go through a page (and, if you ask, the pages it links to on the same site), play every video on it
// by clicking it - and clicking it again when the first click only shows the player - so the video's real link
// loads, then send what was found to Grab, page by page.
//
// The functions marked "runs in the page" are copied into the page by chrome.scripting, so they use nothing
// from outside their own body. The others are pure helpers the Node tests import.

// ---------------------------------------------------------------- runs in the page

/** Scroll down step by step so lazy pages load their videos, then back to the top. Returns how many steps it took. */
export async function crawlScroll(maxSteps) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const root = document.scrollingElement || document.documentElement;
  let last = -1, still = 0, steps = 0;
  for (; steps < maxSteps && still < 3; steps++) {
    window.scrollBy(0, Math.max(400, Math.round(innerHeight * 0.85)));
    await sleep(650);
    const h = root.scrollHeight, atEnd = innerHeight + scrollY >= h - 4;
    still = atEnd && h === last ? still + 1 : 0;
    last = h;
  }
  window.scrollTo(0, 0);
  await sleep(300);
  return steps;
}

/**
 * Find what to click in this frame: every <video>, every play button, every player-looking box, and video
 * thumbnails that link to their own page. Each gets a data-grab-crawl mark the click step finds it by.
 * Returns [{id, kind: "video"|"play"|"player", top}] for things to click and [{link}] for thumbnails.
 */
export function crawlTargets(max) {
  const roots = [document], all = [];
  for (let i = 0; i < roots.length && all.length < 8000; i++) {
    for (const el of roots[i].querySelectorAll("*")) {
      all.push(el);
      if (el.shadowRoot && roots.length < 300) roots.push(el.shadowRoot);
    }
  }
  for (const el of all) if (el.hasAttribute?.("data-grab-crawl")) el.removeAttribute("data-grab-crawl");

  const words = (el) => [el.getAttribute("aria-label"), el.getAttribute("title"), typeof el.className === "string" ? el.className : el.getAttribute("class"),
                         el.id, el.getAttribute("data-testid"), el.getAttribute("data-action")].filter(Boolean).join(" ");
  const PLAY = /(^|[^a-z])play([^a-z]|$)|play[-_ ]?(button|btn|icon|overlay|toggle)|bigplay|vjs-big-play|ytp-large-play|plyr__control--overlaid/i;
  const NOT_PLAY = /playlist|display|autoplay|playback[-_ ]?(rate|speed)|replay|player[-_ ]?(settings|menu)|playing|pause|play[-_ ]?store|google[-_ ]?play|playground/i;
  const PLAYER = /(^|[\s_-])(video|player|media[-_]?player|clip|reel|vjs|jwplayer|jw-|plyr|flowplayer|mejs|shaka|hls|dplayer|artplayer|videojs)([\s_-]|$)/i;
  const DURATION = /^\s*\d{1,2}:\d{2}(:\d{2})?\s*$/;
  const shown = (el) => {
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden" && parseFloat(s.opacity || "1") > 0.02;
  };
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return { x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height };
  };
  const otherPage = (href) => {
    try {
      const u = new URL(href, location.href);
      if (!/^https?:$/.test(u.protocol)) return false;
      const here = new URL(location.href);
      u.hash = ""; here.hash = "";
      return u.href !== here.href;
    } catch { return false; }
  };
  const linkOf = (el) => {
    for (let n = el; n; n = n.parentElement || n.getRootNode?.().host) {
      if (n.localName === "a" && n.hasAttribute("href")) return otherPage(n.href) ? n.href : "";
    }
    return "";
  };

  const cands = [];
  for (const el of all) {
    const tag = el.localName;
    if (tag === "video") {
      const b = box(el);
      if ((b.w >= 60 && b.h >= 40) || (b.w === 0 && el.closest("[hidden]") === null && (el.currentSrc || el.getAttribute("src") || el.querySelector("source")))) {
        cands.push({ el, kind: "video", b, rank: 0 });
      }
      continue;
    }
    if (tag === "iframe" || tag === "script" || tag === "style" || tag === "body" || tag === "html") continue;
    const w = words(el);
    if (!w) continue;
    if (PLAY.test(w) && !NOT_PLAY.test(w)) {
      const b = box(el);
      if (b.w >= 18 && b.h >= 18 && shown(el)) cands.push({ el, kind: "play", b, rank: 1 });
    } else if (PLAYER.test(w)) {
      const b = box(el);
      if (b.w >= 160 && b.h >= 90 && b.w * b.h < innerWidth * innerHeight * 3 && shown(el)) cands.push({ el, kind: "player", b, rank: 2 });
    }
  }
  // video thumbnails in a list: a link around a picture with a duration ("3:41") or a play icon on it
  const links = new Set();
  for (const a of roots.flatMap((r) => [...r.querySelectorAll("a[href]")])) {
    if (!otherPage(a.href) || !a.querySelector("img, picture, video, [style*='background']")) continue;
    const timed = [...a.querySelectorAll("span, div, time, p, b")].some((x) => x.childElementCount === 0 && DURATION.test(x.textContent || ""));
    const played = [...a.querySelectorAll("*")].some((x) => { const t = words(x); return PLAY.test(t) && !NOT_PLAY.test(t); });
    if (timed || played || /\/(watch|video|videos|v|clip|clips|reel|reels|embed|player|movie|episode)s?\b/i.test(new URL(a.href).pathname)) links.add(a.href);
  }

  // one click per player: a play button on top of a video is the same player as the video
  const overlap = (a, b) => {
    const w = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x), h = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
    return w > 0 && h > 0 ? (w * h) / Math.max(1, Math.min(a.w * a.h, b.w * b.h)) : 0;
  };
  const inside = (a, b) => a.x >= b.x - 2 && a.y >= b.y - 2 && a.x + a.w <= b.x + b.w + 2 && a.y + a.h <= b.y + b.h + 2;
  cands.sort((a, b) => (a.rank - b.rank) || (a.b.w * a.b.h - b.b.w * b.b.h));  // the innermost player, not the list around them
  const kept = [];
  for (const c of cands) {
    const link = linkOf(c.el);
    if (link) { links.add(link); continue; }  // clicking it would leave the page: visit it instead
    const same = (k) => k.el === c.el || k.el.contains(c.el) || c.el.contains(k.el)
      || (k.b.w > 0 && c.b.w > 0 && (overlap(k.b, c.b) > 0.5 || inside(c.b, k.b)));
    if (kept.some(same)) continue;
    kept.push(c);
    if (kept.length >= max) break;
  }
  kept.sort((a, b) => (a.b.y - b.b.y) || (a.b.x - b.b.x));
  const stamp = Date.now().toString(36);
  const out = kept.map((c, n) => {
    const id = `${stamp}-${n}`;
    c.el.setAttribute("data-grab-crawl", id);
    return { id, kind: c.kind, top: Math.round(c.b.y) };
  });
  return { targets: out, links: [...links].slice(0, 300) };
}

/**
 * Click one marked thing the way a person would (on its middle, so a play overlay on top gets it), and start
 * any video there muted (browsers let a muted video start without a real click). Never follows a link.
 * Returns {gone} if it's no longer there, {link} if the click would open another page, else {playing, src}.
 */
export async function crawlClick(id) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const find = () => {
    const roots = [document];
    for (let i = 0; i < roots.length; i++) {
      const hit = roots[i].querySelector(`[data-grab-crawl="${CSS.escape(id)}"]`);
      if (hit) return hit;
      for (const el of roots[i].querySelectorAll("*")) if (el.shadowRoot && roots.length < 300) roots.push(el.shadowRoot);
    }
    return null;
  };
  const otherPage = (href) => {
    try {
      const u = new URL(href, location.href), here = new URL(location.href);
      if (!/^https?:$/.test(u.protocol)) return false;
      u.hash = ""; here.hash = "";
      return u.href !== here.href;
    } catch { return false; }
  };
  const linkOf = (el) => {
    for (let n = el; n; n = n.parentElement || n.getRootNode?.().host) {
      if (n.localName === "a" && n.hasAttribute("href")) return otherPage(n.href) ? n.href : "";
    }
    return "";
  };
  const el = find();
  if (!el) return { gone: true };
  el.scrollIntoView({ block: "center", inline: "center" });
  await sleep(400);
  const r = el.getBoundingClientRect();
  const x = Math.round(r.left + Math.min(r.width, innerWidth) / 2), y = Math.round(r.top + Math.min(r.height, innerHeight) / 2);
  let target = document.elementFromPoint(x, y) || el;
  while (target?.shadowRoot) {
    const inner = target.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === target) break;
    target = inner;
  }
  if (target.localName === "iframe") target = el;  // a frame's own crawl clicks inside it
  const link = linkOf(target);
  if (link) {
    if (linkOf(el)) return { link };
    target = el;  // something on top would open a page: press the player itself
  }
  const opts = { bubbles: true, cancelable: true, composed: true, clientX: x, clientY: y, screenX: x, screenY: y, button: 0, view: window };
  for (const type of ["pointerover", "pointerenter", "mouseover", "mouseenter", "pointermove", "mousemove", "pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
    const Ev = type.startsWith("pointer") ? PointerEvent : MouseEvent;
    target.dispatchEvent(new Ev(type, { ...opts, pointerType: "mouse", isPrimary: true, buttons: /down/.test(type) ? 1 : 0 }));
  }
  await sleep(250);
  const videos = new Set(el.localName === "video" ? [el] : [...el.querySelectorAll("video")]);
  for (const v of document.querySelectorAll("video")) {
    const b = v.getBoundingClientRect();
    if (x >= b.left && x <= b.right && y >= b.top && y <= b.bottom) videos.add(v);
  }
  for (const v of videos) {
    try { v.muted = true; v.play()?.catch(() => {}); } catch { /* some players refuse */ }
  }
  await sleep(250);
  const src = [];
  for (const v of videos) {
    for (const u of [v.currentSrc, v.getAttribute("src"), ...[...v.querySelectorAll("source")].map((s) => s.getAttribute("src"))]) {
      if (!u || /^(blob|data):/i.test(u)) continue;
      try { src.push(new URL(u, location.href).href); } catch { /* not a link */ }
    }
  }
  return { playing: [...videos].some((v) => !v.paused), src: [...new Set(src)] };
}

/** Stop every video in this frame (so the next one's link is the only new thing), and leave full screen. */
export function crawlPause() {
  for (const v of document.querySelectorAll("video")) { try { v.pause(); } catch { /* fine */ } }
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  return true;
}

/** The links on this page, for following (absolute, no #fragment). */
export function crawlLinks() {
  const out = new Set();
  for (const a of document.querySelectorAll("a[href]")) {
    try {
      const u = new URL(a.href, location.href);
      u.hash = "";
      out.add(u.href);
    } catch { /* not a link */ }
    if (out.size >= 2000) break;
  }
  return [...out];
}

// ---------------------------------------------------------------- pure helpers (tested under Node)

// links a crawler must never open: they log you out, change things, or aren't pages
const UNSAFE = /log-?out|sign-?out|logoff|delete|remove|unsubscribe|deactivate|\/cart\b|checkout|\/settings|\/account|\/admin|\/edit\b|\/report\b|\/block\b|\/share\b|action=|\/api\//i;
const NOT_PAGE = /\.(jpe?g|png|gif|webp|avif|svg|ico|css|js|mjs|json|xml|rss|atom|zip|rar|7z|tar|gz|pdf|exe|dmg|pkg|apk|mp4|m4v|webm|mov|mkv|mp3|m4a|wav|flac|m3u8|mpd)(\?|$)/i;

/** May the crawl open this link? Same site only (subdomains count), http(s), and nothing that changes things. */
export function followable(href, site) {
  let u;
  try { u = new URL(href); } catch { return false; }
  if (!/^https?:$/.test(u.protocol)) return false;
  const host = u.hostname.toLowerCase().replace(/^(www|m|mobile)\./, "");
  if (host !== site && !host.endsWith("." + site)) return false;
  return !UNSAFE.test(u.pathname + u.search) && !NOT_PAGE.test(u.pathname);
}

/** The same page however it's written: no #fragment, no tracking parameters, no trailing slash. */
export function pageKey(href) {
  try {
    const u = new URL(href);
    u.hash = "";
    for (const k of [...u.searchParams.keys()]) if (/^(utm_|fbclid|gclid|ref$|ref_src|si$|igsh)/i.test(k)) u.searchParams.delete(k);
    return (u.origin + u.pathname.replace(/\/+$/, "") + (u.search || "")).toLowerCase();
  } catch { return href; }
}

/**
 * What to send to Grab from one page: the streams and files the clicks made the page load (not ads, DRM, live
 * streams, sound-only tracks or a quality level of a stream already listed), the plain video files the players
 * named, and, if nothing usable showed up but the page did play video, the page itself (Grab looks inside it).
 */
export function crawlResults({ caught = [], files = [], pictures = [], page, played = false, videoPageUrl = "" }) {
  const out = new Map();
  const add = (url, kind, name = "") => { if (url && /^https?:/i.test(url) && !out.has(url)) out.set(url, { url, kind, name }); };
  if (videoPageUrl) add(videoPageUrl, "page");
  for (const i of caught) {
    if (i.hidden || i.drm || i.live || i.audio) continue;
    add(i.url, i.manifest ? "stream" : "video");
  }
  for (const f of files) add(f.url, f.kind === "audio" ? "audio" : "video", f.name);
  const videos = out.size;
  for (const p of pictures) add(p.url, "image", p.name);
  if (!videos && played && page) add(page, "page");
  return [...out.values()];
}
