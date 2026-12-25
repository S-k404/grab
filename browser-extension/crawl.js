// Crawl: go through a page (and, if you ask, its next pages and the pages it links to on the same site), click
// every video - and again when the first click only shows the player - then press the site's own Download button
// for it when there is one, so the browser downloads it the way it would for you. What has no button is
// downloaded by the browser too (plain files) or sent to Grab (streams, which come in pieces).
//
// The functions marked "runs in the page" are copied into the page by chrome.scripting, so they use nothing
// from outside their own body. The others are pure helpers the Node tests import.

// ---------------------------------------------------------------- runs in the page

/**
 * Neutralize transparent clickjacking overlays and ad-popup traps before clicking videos or buttons,
 * without touching legitimate video players or same-site controls. Returns how many overlays were disarmed.
 */
export function crawlGuard() {
  let disarmed = 0;
  const vw = window.innerWidth || 1280, vh = window.innerHeight || 800;
  const roots = [document];
  const all = [];
  for (let i = 0; i < roots.length && all.length < 8000; i++) {
    for (const el of roots[i].querySelectorAll("*")) {
      all.push(el);
      if (el.shadowRoot && roots.length < 200) roots.push(el.shadowRoot);
    }
  }
  const videos = all.filter((el) => el.localName === "video").map((v) => v.getBoundingClientRect()).filter((r) => r.width >= 60 && r.height >= 40);
  const overlapsVideo = (r) => videos.some((v) => {
    const w = Math.min(r.right, v.right) - Math.max(r.left, v.left);
    const h = Math.min(r.bottom, v.bottom) - Math.max(r.top, v.top);
    return w > 0 && h > 0 && (w * h) / Math.max(1, v.width * v.height) > 0.35;
  });
  for (const el of all) {
    const tag = el.localName;
    if (tag === "video" || tag === "audio" || tag === "iframe" || tag === "body" || tag === "html" || tag === "button") continue;
    if (el.hasAttribute?.("data-grab-crawl") || el.hasAttribute?.("data-grab-dl")) continue;
    let st;
    try { st = getComputedStyle(el); } catch { continue; }
    if (st.display === "none" || st.visibility === "hidden" || st.pointerEvents === "none") continue;
    if (st.position !== "fixed" && st.position !== "absolute") continue;
    const z = parseInt(st.zIndex, 10) || 0;
    const r = el.getBoundingClientRect();
    if (r.width < 120 || r.height < 80) continue;
    const isFull = r.width >= vw * 0.55 && r.height >= vh * 0.55;
    const coversPlayer = overlapsVideo(r);
    if (!isFull && !coversPlayer) continue;
    if (el.querySelector("video, audio, iframe")) continue;
    const txt = (el.innerText || "").trim();
    const invisible = parseFloat(st.opacity || "1") <= 0.05 || (st.backgroundColor === "rgba(0, 0, 0, 0)" && !txt && !el.querySelector("img, svg, canvas"));
    const blankTrap = tag === "a" && (el.getAttribute("target") === "_blank" || /^javascript:/i.test(el.getAttribute("href") || "")) && (!txt || invisible);
    const highBlank = z >= 999 && invisible;
    if (blankTrap || highBlank || (coversPlayer && invisible && tag !== "video")) {
      el.style.setProperty("pointer-events", "none", "important");
      if (blankTrap || (isFull && invisible)) el.style.setProperty("display", "none", "important");
      el.setAttribute("data-grab-overlay", "1");
      disarmed++;
    }
  }
  return disarmed;
}

/**
 * Extract the clearest human title for the current page/video (og:title, JSON-LD VideoObject name, h1, or document.title),
 * avoiding generic placeholder titles like "Just a moment...", "Redirecting...", "Embed", or "Player".
 */
export function crawlBestTitle() {
  const BAD = /^(just a moment\.{0,3}|attention required!?|please wait\.{0,3}|loading\.{0,3}|redirecting\.{0,3}|embed|player|video player|watch|untitled|home|index)$/i;
  const ok = (s) => {
    const t = String(s || "").replace(/\s+/g, " ").trim();
    return t.length >= 2 && !BAD.test(t) ? t.slice(0, 200) : "";
  };
  const og = document.querySelector('meta[property="og:title"]')?.getAttribute("content");
  const tw = document.querySelector('meta[name="twitter:title"]')?.getAttribute("content");
  let ldName = "";
  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const stack = [JSON.parse(s.textContent || "{}")];
      while (stack.length && !ldName) {
        const n = stack.pop();
        if (Array.isArray(n)) stack.push(...n);
        else if (n && typeof n === "object") {
          if (/video|movie|episode|media/i.test(String(n["@type"] || "")) && ok(n.name)) ldName = ok(n.name);
          for (const v of Object.values(n)) if (v && typeof v === "object") stack.push(v);
        }
      }
    } catch { /* ignore */ }
  }
  const h1 = document.querySelector("h1")?.innerText;
  return ok(ldName) || ok(og) || ok(tw) || ok(h1) || ok(document.title) || String(document.title || "").trim().slice(0, 200);
}

/**
 * Scroll down step by step so lazy pages load their videos, pressing "Load more" when the end is reached.
 * back: return to the top afterwards. Returns {steps, grew, atEnd, more}.
 */
export async function crawlScroll(maxSteps, back = true) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const root = document.scrollingElement || document.documentElement;
  const MORE = /^(load|show|see|view|display)\s+(more|all)\b|^more\s+(videos|results|posts|items|clips|photos|media)\b|^(mehr (laden|anzeigen)|voir plus|afficher plus|cargar más|ver más|mostrar más|carregar mais|mostra(re)? altr|показать ещё|загрузить ещё|加载更多|查看更多|もっと見る|더 보기)/i;
  const here = () => { const u = new URL(location.href); u.hash = ""; return u.href; };
  const moreButton = () => {
    for (const el of document.querySelectorAll("button, a, [role=button]")) {
      const t = (el.innerText || el.getAttribute("aria-label") || "").trim();
      if (!t || t.length > 40 || !MORE.test(t) || el.disabled || el.hasAttribute("data-grab-more")) continue;
      const r = el.getBoundingClientRect(), s = getComputedStyle(el);
      if (r.width < 10 || r.height < 10 || s.visibility === "hidden" || s.display === "none") continue;
      if (el.localName === "a" && el.getAttribute("href") && !/^(#|javascript:)/i.test(el.getAttribute("href"))) {
        try { const u = new URL(el.href); u.hash = ""; if (u.href !== here()) continue; } catch { continue; }  // a link to page 2: the crawl's "next pages"
      }
      return el;
    }
    return null;
  };
  const startH = root.scrollHeight;
  let last = -1, still = 0, steps = 0, more = 0;
  for (; steps < maxSteps && still < 3; steps++) {
    window.scrollBy(0, Math.max(400, Math.round(innerHeight * 0.85)));
    await sleep(650);
    const h = root.scrollHeight, atEnd = innerHeight + scrollY >= h - 4;
    if (atEnd && h === last && more < 40) {
      const b = moreButton();
      if (b) {
        b.setAttribute("data-grab-more", "1");  // pressed once: a button that stays means there's no more
        b.scrollIntoView({ block: "center" });
        b.click();
        more++;
        await sleep(1500);
        setTimeout(() => b.removeAttribute("data-grab-more"), 4000);
        still = 0; last = -1;
        continue;
      }
    }
    still = atEnd && h === last ? still + 1 : 0;
    last = h;
  }
  if (back) {
    window.scrollTo(0, 0);
    await sleep(300);
  }
  return { steps, grew: root.scrollHeight > startH || more > 0, atEnd: still >= 3, more };
}

/**
 * Find what to click in this frame: every <video>, every play button, every player-looking box, and video
 * thumbnails that link to their own page. Each gets a data-grab-crawl mark the click step finds it by. Things
 * already clicked (data-grab-done) are left out, so a long page can be gone through screen by screen.
 * Returns [{id, kind: "video"|"play"|"player", top}] for things to click and [{link}] for thumbnails.
 */
export function crawlTargets(max) {
  const roots = [document], all = [];
  for (let i = 0; i < roots.length && all.length < 12000; i++) {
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
  // what was clicked already counts as taken, so its play button and player box aren't clicked again
  const kept = all.filter((el) => el.hasAttribute?.("data-grab-done")).map((el) => ({ el, b: box(el), done: true }));
  let fresh = 0;
  for (const c of cands) {
    const link = linkOf(c.el);
    if (link) { links.add(link); continue; }  // clicking it would leave the page: visit it instead
    const same = (k) => k.el === c.el || k.el.contains(c.el) || c.el.contains(k.el)
      || (k.b.w > 0 && c.b.w > 0 && (overlap(k.b, c.b) > 0.5 || inside(c.b, k.b)));
    if (kept.some(same)) continue;
    kept.push(c);
    if (++fresh >= max) break;
  }
  const todo = kept.filter((c) => !c.done).sort((a, b) => (a.b.y - b.b.y) || (a.b.x - b.b.x));
  const stamp = Date.now().toString(36);
  const out = todo.map((c, n) => {
    const id = `${stamp}-${n}`;
    c.el.setAttribute("data-grab-crawl", id);
    return { id, kind: c.kind, top: Math.round(c.b.y) };
  });
  return { targets: out, links: [...links].slice(0, 300) };
}

/**
 * Get ready to click one marked thing (attr="data-grab-crawl" for a video, "data-grab-dl" for a download
 * button): scroll it into view and work out where to click, in this frame's own coordinates.
 * Returns {gone} if it isn't there any more, {link} if clicking it would open another page (only for videos:
 * those are visited as pages instead), else {x, y, overLink, href, top, child}.
 */
export async function crawlAim(id, attr = "data-grab-crawl", allowLink = false) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const find = () => {
    const roots = [document];
    for (let i = 0; i < roots.length; i++) {
      const hit = roots[i].querySelector(`[${attr}="${CSS.escape(id)}"]`);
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
  el.setAttribute(attr === "data-grab-dl" ? "data-grab-dl-done" : "data-grab-done", "1");
  el.scrollIntoView({ block: "center", inline: "center" });
  await sleep(400);
  const r = el.getBoundingClientRect();
  if (r.width < 1 || r.height < 1) return { x: -1, y: -1, overLink: true, href: location.href, top: window === top, child: window.parent === top };
  const x = Math.round(Math.max(r.left, 0) + Math.min(r.width, innerWidth) / 2), y = Math.round(Math.max(r.top, 0) + Math.min(r.height, innerHeight) / 2);
  let target = document.elementFromPoint(x, y) || el;
  while (target?.shadowRoot) {
    const inner = target.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === target) break;
    target = inner;
  }
  // If a transparent clickjacking overlay sits right on top of the video/button, disarm it and re-aim
  for (let strip = 0; strip < 3 && target && target !== el && !el.contains(target) && !target.contains?.(el) && target.localName !== "iframe"; strip++) {
    const ts = getComputedStyle(target);
    const invisible = parseFloat(ts.opacity || "1") <= 0.05 || (ts.backgroundColor === "rgba(0, 0, 0, 0)" && !(target.innerText || "").trim() && !target.querySelector("video, audio, img"));
    const blankLink = target.localName === "a" && target.getAttribute("target") === "_blank" && !target.querySelector("video, img");
    if (!invisible && !blankLink) break;
    target.style.setProperty("pointer-events", "none", "important");
    target = document.elementFromPoint(x, y) || el;
    while (target?.shadowRoot) {
      const inner = target.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === target) break;
      target = inner;
    }
  }
  // a real click lands on whatever is on top: only safe when that's the thing itself (or something inside the same player)
  const covered = target !== el && !el.contains(target) && !target.contains?.(el) && target.localName !== "iframe";
  const link = linkOf(target);
  if (!allowLink && link && linkOf(el)) return { link };
  return { x, y, overLink: covered || (!allowLink && !!link) || target.localName === "iframe", href: location.href, top: window === top, child: window.parent === top };
}

/** The top page: where the frame showing this address is on screen (brought into view), or null if unsure which. */
export function crawlFrameAt(href) {
  const norm = (u) => { try { const x = new URL(u, location.href); x.hash = ""; return x.href; } catch { return ""; } };
  const path = (u) => { try { const x = new URL(u, location.href); return x.origin + x.pathname; } catch { return ""; } };
  const orig = (u) => { try { return new URL(u, location.href).origin; } catch { return ""; } };
  const frames = [...document.querySelectorAll("iframe, frame")];
  let hits = frames.filter((f) => f.src && norm(f.src) === norm(href));
  if (!hits.length) hits = frames.filter((f) => f.src && path(f.src) === path(href));
  if (!hits.length) hits = frames.filter((f) => f.src && orig(f.src) === orig(href));
  if (!hits.length) {
    // Embedded player iframe redirected to another domain/token URL: match if there is one main player-sized iframe
    hits = frames.filter((f) => { const r = f.getBoundingClientRect(); return r.width >= 200 && r.height >= 120; });
  }
  if (hits.length !== 1) return null;
  const f = hits[0];
  f.scrollIntoView({ block: "nearest", inline: "nearest" });
  const r = f.getBoundingClientRect();
  return { x: Math.round(r.left + f.clientLeft), y: Math.round(r.top + f.clientTop) };
}

/**
 * After the click (or instead of a real one, if synthetic): play the video there, muted, and say what it plays.
 * Returns {playing, src: [plain links], duration (seconds, 0 if unknown), blob: fed in pieces by the page}.
 */
export async function crawlPlay(id, x, y, synthetic) {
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
  const el = find();
  if (!el) return { gone: true };
  if (synthetic) {
    const r = el.getBoundingClientRect();
    if (x < 0) { x = Math.round(r.left + r.width / 2); y = Math.round(r.top + r.height / 2); }
    let target = document.elementFromPoint(x, y) || el;
    while (target?.shadowRoot) {
      const inner = target.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === target) break;
      target = inner;
    }
    if (target.localName === "iframe" || (target !== el && !el.contains(target) && !target.contains?.(el))) target = el;
    for (let n = target; n; n = n.parentElement) if (n.localName === "a" && n.hasAttribute("href")) { target = el; break; }  // never leave the page
    const opts = { bubbles: true, cancelable: true, composed: true, clientX: x, clientY: y, screenX: x, screenY: y, button: 0, view: window };
    for (const type of ["pointerover", "pointerenter", "mouseover", "mouseenter", "pointermove", "mousemove", "pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      const Ev = type.startsWith("pointer") ? PointerEvent : MouseEvent;
      target.dispatchEvent(new Ev(type, { ...opts, pointerType: "mouse", isPrimary: true, buttons: /down/.test(type) ? 1 : 0 }));
    }
  }
  await sleep(250);
  const r = el.getBoundingClientRect();
  const cx = x < 0 ? r.left + r.width / 2 : x, cy = y < 0 ? r.top + r.height / 2 : y;
  const videos = new Set(el.localName === "video" ? [el] : [...el.querySelectorAll("video")]);
  for (const v of document.querySelectorAll("video")) {
    const b = v.getBoundingClientRect();
    if (cx >= b.left && cx <= b.right && cy >= b.top && cy <= b.bottom) videos.add(v);
  }
  for (const v of videos) {
    try { v.muted = true; v.play()?.catch(() => {}); } catch { /* some players refuse */ }
  }
  await sleep(250);
  // how long it is (for "skip videos shorter than"): known once the start of the file has loaded
  for (let w = 0; w < 2000 && videos.size && ![...videos].some((v) => Number.isFinite(v.duration) && v.duration > 0); w += 200) await sleep(200);
  const src = [];
  let duration = 0, blob = false;
  for (const v of videos) {
    for (const u of [v.currentSrc, v.getAttribute("src"), ...[...v.querySelectorAll("source")].map((s) => s.getAttribute("src"))]) {
      if (!u) continue;
      if (/^blob:/i.test(u)) { blob = true; continue; }
      if (/^data:/i.test(u)) continue;
      try { src.push(new URL(u, location.href).href); } catch { /* not a link */ }
    }
    if (Number.isFinite(v.duration) && v.duration > duration) duration = v.duration;
  }
  return { playing: [...videos].some((v) => !v.paused), src: [...new Set(src)], duration: Math.round(duration), blob };
}

/** Stop every video in this frame (so the next one's link is the only new thing), and leave full screen. */
export function crawlPause() {
  for (const v of document.querySelectorAll("video")) { try { v.pause(); } catch { /* fine */ } }
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  return true;
}

/** Close whatever the click opened over the page (a lightbox, a player dialog, an ad popup modal): Escape, then a close button. */
export async function crawlDismiss() {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const open = () => [...document.querySelectorAll(
    "dialog[open], [role=dialog], [aria-modal=true], .modal.show, .modal.open, .lightbox, .fancybox-container, .mfp-wrap, " +
    "[class*='popup' i][style*='block'], [class*='interstitial' i], [id*='popup' i]"
  )].filter((el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 100 && r.height > 100 && s.display !== "none" && s.visibility !== "hidden" && !el.querySelector("video:not([paused])");
  });
  if (!open().length) return false;
  for (const t of [document.activeElement || document.body, document]) {
    t.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true, cancelable: true }));
  }
  await sleep(300);
  for (const d of open()) {
    const close = d.querySelector("[aria-label*=close i], [title*=close i], .close, .btn-close, [class*=close i], [data-dismiss], [data-bs-dismiss]");
    if (close) close.click();
    else if (d.localName === "dialog") d.close?.();
  }
  await sleep(300);
  return true;
}

// The site's own download buttons and links. Everything about recognising them is in these two functions:
// words for "download" in many languages, or a link straight to a video file, and never "get our app".
/** Mark every download button the page shows now as seen, so the ones a click brings up can be told apart. */
export function crawlDlMark() {
  const DL = /download|herunterladen|t[ée]l[ée]charger|descargar|scaricare|baixar|скачать|загрузить|下载|下載|ダウンロード|다운로드|indir|pobierz|downloaden|ladda ner|stáhnout|letöltés|tải về|unduh/i;
  let n = 0;
  for (const el of document.querySelectorAll("a, button, [role=button], [role=menuitem], [role=link], input[type=button], input[type=submit], [onclick], [data-download]")) {
    const w = [el.innerText, el.value, el.getAttribute("aria-label"), el.getAttribute("title"), typeof el.className === "string" ? el.className : "", el.id].join(" ");
    if (el.hasAttribute("download") || DL.test(w)) { el.setAttribute("data-grab-dl-seen", "1"); n++; }
  }
  return n;
}

/**
 * The site's download buttons for one video (id: its data-grab-crawl mark) or for the whole page (id ""):
 * first the ones in the same box as that video, then ones that appeared since crawlDlMark (a menu or a dialog the
 * click opened), then - for a whole page - any. Each gets a data-grab-dl mark. Best first: links straight to a
 * file, the highest quality, the plainest "Download".
 * Returns [{dl, href, label, quality, how: "near"|"new"|"page"}].
 */
export function crawlDownloads(id, wholePage) {
  const DL = /download|herunterladen|t[ée]l[ée]charger|descargar|scaricare|baixar|скачать|загрузить|下载|下載|ダウンロード|다운로드|indir|pobierz|downloaden|ladda ner|stáhnout|letöltés|tải về|unduh/i;
  const NOT = /\b(app|apps|application|extension|add-?on|browser|desktop|client|software|installer|setup|vpn|antivirus|cleaner|toolbar|pdf|e-?book|brochure|catalog(ue)?|whitepaper|driver|firmware|font|theme|template|plugin|wallpaper|subtitles?|captions?|transcript|sheet|guide|manual|cv|resume)\b|app ?store|google ?play|play ?store|get it on|fast download|download player|update player/i;
  const FILE = /\.(mp4|m4v|webm|mov|mkv|avi|flv|wmv|ts|mp3|m4a|aac|wav|flac|ogg|opus|jpe?g|png|gif|webp|avif|heic|zip)(\?|#|$)/i;
  const BAD_HREF = /apps\.apple\.com|itunes\.apple\.com|play\.google\.com|microsoft\.com\/store|chrome\.google\.com\/webstore|chromewebstore|addons\.mozilla|doubleclick\.net|googlesyndication\.com|popads\.net|popcash\.net|propellerads\.com|exoclick\.com|juicyads\.com|trafficjunky\.net|hilltopads\.net|adsterra\.com|clickadu\.com|tsyndicate\.com|realsrv\.com|\.(dmg|exe|msi|pkg|apk|ipa|deb|rpm|pdf|epub|docx?|xlsx?|pptx?)(\?|#|$)/i;
  const VIDEO_PAGE = /\/(watch|video|videos|v|clip|clips|reel|reels|embed|player|movie|episode)s?\b/i;
  const roots = [document], all = [];
  for (let i = 0; i < roots.length && all.length < 12000; i++) {
    for (const el of roots[i].querySelectorAll("*")) {
      all.push(el);
      if (el.shadowRoot && roots.length < 300) roots.push(el.shadowRoot);
    }
  }
  for (const el of all) if (el.hasAttribute?.("data-grab-dl")) el.removeAttribute("data-grab-dl");
  const shown = (el) => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width >= 8 && r.height >= 8 && s.display !== "none" && s.visibility !== "hidden" && parseFloat(s.opacity || "1") > 0.05;
  };
  const CTRL = /^(a|button|input|summary)$/;
  const controls = all.filter((el) => {
    if (el.hasAttribute?.("data-grab-dl-done") || !el.getAttribute) return false;
    const role = el.getAttribute("role") || "";
    if (!CTRL.test(el.localName) && !/button|menuitem|link|option/.test(role) && !el.hasAttribute("onclick") && !el.hasAttribute("data-download")) return false;
    if (el.localName === "input" && !/^(button|submit)$/i.test(el.type)) return false;
    if (el.disabled || el.getAttribute("aria-disabled") === "true" || !shown(el)) return false;
    const href = el.localName === "a" ? el.getAttribute("href") || "" : "";
    let abs = "";
    try { abs = href && !/^(javascript:|#)/i.test(href) ? new URL(href, location.href).href : ""; } catch { /* not a link */ }
    if (abs && BAD_HREF.test(abs)) return false;
    const text = ((el.innerText || el.value || "").trim()).slice(0, 80);
    const w = [text, el.getAttribute("aria-label"), el.getAttribute("title"), typeof el.className === "string" ? el.className : "", el.id,
               el.getAttribute("data-testid"), el.getAttribute("data-action")].filter(Boolean).join(" ");
    if (NOT.test(text) || NOT.test(el.getAttribute("aria-label") || "") || NOT.test(el.getAttribute("title") || "")) return false;
    // a "download" link that is just another video's page (a list of "Download" links to each video's page) still counts
    el._grab = { abs, text, file: !!abs && (FILE.test(abs) || el.hasAttribute("download")), page: !!abs && VIDEO_PAGE.test(abs) };
    // or a link labelled with a quality ("1080p", "HD", "Original"): a download menu's entries
    return el.hasAttribute("download") || DL.test(w) || (!!abs && /^\s*(\d{3,4}\s*p|4k|uhd|hd|sd|full ?hd|original|source|high|low|medium|mp4|webm)\b/i.test(text));
  });
  // nested matches (a <span>Download</span> inside the <a>): keep the outermost control
  const outer = controls.filter((el) => !controls.some((o) => o !== el && o.contains(el)));

  const quality = (t) => {
    const m = /(\d{3,4})\s*p\b/i.exec(t) || /\b(\d{3,4})\s*x\s*(\d{3,4})\b/.exec(t);
    if (m) return Number(m[2] || m[1]);
    return /\b4k|2160|uhd\b/i.test(t) ? 2160 : /\bfull ?hd|fhd\b/i.test(t) ? 1080 : /\bhd\b/i.test(t) ? 720 : /\bsd\b/i.test(t) ? 480 : 0;
  };
  let found = [], how = "";
  const marked = id ? (() => {
    for (const r of roots) { const hit = r.querySelector(`[data-grab-crawl="${CSS.escape(id)}"]`); if (hit) return hit; }
    return null;
  })() : null;
  if (marked) {
    // up from the video, until a box holds a download button - but not a box holding other videos as well
    const others = (box) => [...box.querySelectorAll("[data-grab-crawl], [data-grab-done], video")].filter((v) => v !== marked && !marked.contains(v) && !v.contains(marked)).length;
    for (let n = marked, up = 0; n && up < 12; n = n.parentElement || n.getRootNode?.().host, up++) {
      const near = outer.filter((el) => n.contains(el));
      if (near.length) { if (others(n) <= 1) { found = near; how = "near"; } break; }
      if (n.localName === "body") break;
    }
  }
  if (!found.length && (id || !wholePage)) { found = outer.filter((el) => !el.hasAttribute("data-grab-dl-seen")); how = "new"; }
  if (!found.length && wholePage) { found = outer; how = "page"; }
  const list = found.map((el) => ({ el, ...el._grab, quality: quality(el._grab.text + " " + (el.getAttribute("aria-label") || "") + " " + (el._grab.abs || "")) }))
    .sort((a, b) => (b.file - a.file) || (b.quality - a.quality) || (a.text.length - b.text.length));
  const stamp = Date.now().toString(36);
  return list.slice(0, 12).map((c, n) => {
    const dl = `${stamp}-${n}`;
    c.el.setAttribute("data-grab-dl", dl);
    return { dl, href: c.abs, file: c.file, label: c.text.slice(0, 60), quality: c.quality, how };
  });
}

/** Press a marked download button the page's way (when a real click isn't possible). */
export function crawlTap(dl) {
  const roots = [document];
  for (let i = 0; i < roots.length; i++) {
    const hit = roots[i].querySelector(`[data-grab-dl="${CSS.escape(dl)}"]`);
    if (hit) { hit.setAttribute("data-grab-dl-done", "1"); hit.click(); return true; }
    for (const el of roots[i].querySelectorAll("*")) if (el.shadowRoot && roots.length < 300) roots.push(el.shadowRoot);
  }
  return false;
}

/** The link to this list's next page ("Next ›", rel=next, the number after the current one), or "". */
export function crawlNext() {
  const here = (() => { const u = new URL(location.href); u.hash = ""; return u.href; })();
  const ok = (a) => {
    try {
      const u = new URL(a.href, location.href);
      u.hash = "";
      return /^https?:$/.test(u.protocol) && u.href !== here ? u.href : "";
    } catch { return ""; }
  };
  const rel = document.querySelector("link[rel~=next][href], a[rel~=next][href]");
  if (rel && ok(rel)) return ok(rel);
  const NEXT = /^(next|next page|next ›|next »|older|older posts|older entries|›|»|→|>|>>|weiter|nächste|suivant|suivante|siguiente|próxima|próximo|successiva|avanti|далее|следующая|下一页|下一頁|次へ|次のページ|다음|sonraki|następna|volgende)$/i;
  for (const a of document.querySelectorAll("a[href]")) {
    const t = (a.innerText || a.getAttribute("aria-label") || a.getAttribute("title") || "").replace(/\s+/g, " ").trim();
    const aria = a.getAttribute("aria-label") || a.getAttribute("title") || "";
    if ((NEXT.test(t) || /^next( page)?$/i.test(aria)) && ok(a)) return ok(a);
  }
  // numbered pages: the link right after the current page's number
  const cur = document.querySelector("[aria-current=page], .pagination .active, .pagination .current, .pager .current, nav .current, .page-numbers.current");
  const n = cur && parseInt((cur.innerText || "").trim(), 10);
  if (n) {
    for (const a of document.querySelectorAll("a[href]")) {
      if ((a.innerText || "").trim() === String(n + 1) && ok(a)) return ok(a);
    }
  }
  return "";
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

/** The biggest video playing (or ready) in this frame, marked so crawlRecord can find it: {id, w, h, playing} or null. */
export function crawlBiggestVideo() {
  let best = null;
  for (const v of document.querySelectorAll("video")) {
    const r = v.getBoundingClientRect(), area = r.width * r.height;
    if (area < 100 * 60 || v.readyState < 1) continue;
    if (!best || (!v.paused && best.v.paused) || (v.paused === best.v.paused && area > best.area)) best = { v, area };
  }
  if (!best) return null;
  const id = "rec-" + Date.now().toString(36);
  best.v.setAttribute("data-grab-crawl", id);
  return { id, w: Math.round(best.v.videoWidth), h: Math.round(best.v.videoHeight), playing: !best.v.paused };
}

/**
 * Record one video while it plays, from the start to the end (or maxSeconds), and hand the recording over in
 * pieces (chrome.runtime "recChunk" messages: the service worker passes them to Grab). For players that never
 * fetch a file or a playlist of their own. The sound is recorded without being played out loud.
 * Returns {ok, seconds, error}.
 */
export async function crawlRecord(id, maxSeconds, rid) {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const roots = [document];
  let el = null;
  for (let i = 0; i < roots.length && !el; i++) {
    el = roots[i].querySelector(`[data-grab-crawl="${CSS.escape(id)}"]`);
    for (const x of roots[i].querySelectorAll("*")) if (x.shadowRoot && roots.length < 300) roots.push(x.shadowRoot);
  }
  const v = el?.localName === "video" ? el : el?.querySelector("video") || [...document.querySelectorAll("video")].find((x) => !x.paused);
  if (!v) return { ok: false, error: "No video to record" };
  if (!window.MediaRecorder || !v.captureStream) return { ok: false, error: "This browser can't record videos" };
  let stream;
  try { stream = v.captureStream(); } catch (e) {
    return { ok: false, error: /secur|origin|taint/i.test(String(e)) ? "The video comes from another site that doesn't allow recording it" : String(e?.message || e) };
  }
  const tracks = [...stream.getVideoTracks()];
  try {  // the sound, without playing it out loud: through an audio graph that isn't connected to the speakers
    const ctx = new AudioContext();
    const src = ctx.createMediaElementSource(v), dest = ctx.createMediaStreamDestination();
    src.connect(dest);
    await ctx.resume().catch(() => {});
    if (ctx.state === "running") { v.muted = false; v.volume = 1; tracks.push(...dest.stream.getAudioTracks()); }
    else tracks.push(...stream.getAudioTracks());
  } catch { tracks.push(...stream.getAudioTracks()); }
  if (!tracks.some((t) => t.kind === "video")) {
    await sleep(1000);  // the track appears once the video plays
    tracks.push(...v.captureStream().getVideoTracks());
  }
  const type = ["video/webm;codecs=vp9,opus", "video/webm;codecs=vp8,opus", "video/webm"].find((t) => MediaRecorder.isTypeSupported(t)) || "";
  const rec = new MediaRecorder(new MediaStream(tracks), type ? { mimeType: type, videoBitsPerSecond: 6_000_000 } : {});
  let seq = 0, stop = false, chain = Promise.resolve(), failed = "";
  const toB64 = (blob) => new Promise((res) => { const f = new FileReader(); f.onload = () => { const u = String(f.result), i = u.indexOf("base64,"); res(i < 0 ? "" : u.slice(i + 7)); }; f.readAsDataURL(blob); });
  const sendPiece = (blob, end) => {
    chain = chain.then(async () => {
      if (failed) return;
      const r = await chrome.runtime.sendMessage({ type: "recChunk", rid, seq: seq++, end, data: blob.size ? await toB64(blob) : "" }).catch((e) => ({ ok: false, error: String(e) }));
      if (!r?.ok) failed = r?.error || "Grab didn't take the recording";
      if (r?.stop) stop = true;
    });
    return chain;
  };
  rec.ondataavailable = (e) => { if (e.data?.size) sendPiece(e.data, false); };
  const done = new Promise((res) => { rec.onstop = res; });
  try {  // from the start (it may have played to its end already): wait for the jump back before recording
    if (Number.isFinite(v.duration) && v.duration > 0 && v.currentTime > 0) {
      const seeked = new Promise((res) => { v.addEventListener("seeked", res, { once: true }); setTimeout(res, 3000); });
      v.currentTime = 0;
      await seeked;
    }
  } catch { /* live or not seekable */ }
  v.play()?.catch(() => {});
  for (let w = 0; w < 4000 && (v.paused || v.ended); w += 200) await sleep(200);
  if (v.paused || v.ended) return { ok: false, error: "The video wouldn't play" };
  rec.start(3000);
  const began = Date.now();
  let stalled = 0;
  while (!stop && !failed && !v.ended && (Date.now() - began) / 1000 < maxSeconds) {
    await sleep(1000);
    if (v.paused && !v.ended) { v.play()?.catch(() => {}); if (++stalled > 30) break; } else stalled = 0;
  }
  rec.stop();
  await done;
  await chain;
  await sendPiece(new Blob([]), true);
  try { v.pause(); } catch { /* fine */ }
  const seconds = Math.round((Date.now() - began) / 1000);
  return failed ? { ok: false, seconds, error: failed } : { ok: true, seconds };
}

// ---------------------------------------------------------------- pure helpers (tested under Node)

// links a crawler must never open: they log you out, change things, or aren't pages
const UNSAFE = /log-?out|sign-?out|logoff|delete|remove|unsubscribe|deactivate|\/cart\b|checkout|\/settings|\/account|\/admin|\/edit\b|\/report\b|\/block\b|\/share\b|action=|\/api\//i;
const NOT_PAGE = /\.(jpe?g|png|gif|webp|avif|svg|ico|css|js|mjs|json|xml|rss|atom|zip|rar|7z|tar|gz|pdf|exe|dmg|pkg|apk|mp4|m4v|webm|mov|mkv|mp3|m4a|wav|flac|m3u8|mpd)(\?|$)/i;
const FALSE_TAB_HOSTS = /(^|\.)(doubleclick\.net|googlesyndication\.com|adnxs\.com|popads\.net|popcash\.net|propellerads\.com|exoclick\.com|juicyads\.com|trafficjunky\.net|hilltopads\.net|adsterra\.com|clickadu\.com|tsyndicate\.com|realsrv\.com|taboola\.com|outbrain\.com|onclickalgo\.com|onclkds\.com|acscdn\.com|pushame\.com|monetag\.com|richads\.com|adcash\.com|popunder\.net)$/i;

/** Is a newly opened tab/popup a false ad/redirect tab rather than a downloadable file or same-site page? */
export function isFalseTabUrl(href, site = "") {
  if (!href || /^(about:blank|javascript:|data:)/i.test(href)) return true;
  let u;
  try { u = new URL(href); } catch { return true; }
  if (!/^https?:$/.test(u.protocol)) return true;
  const host = u.hostname.toLowerCase().replace(/^(www|m|mobile)\./, "");
  if (FALSE_TAB_HOSTS.test(host)) return true;
  if (fileLike(href)) return false;
  if (site && (host === site || host.endsWith("." + site))) return false;
  // External non-file tab opened during a video/button click is almost always an ad popup/popunder
  return Boolean(site);
}

/** May the crawl open this link? Same site only (subdomains count), http(s), and nothing that changes things. */
export function followable(href, site) {
  let u;
  try { u = new URL(href); } catch { return false; }
  if (!/^https?:$/.test(u.protocol)) return false;
  const host = u.hostname.toLowerCase().replace(/^(www|m|mobile)\./, "");
  if (host !== site && !host.endsWith("." + site)) return false;
  return !UNSAFE.test(u.pathname + u.search) && !NOT_PAGE.test(u.pathname);
}

/**
 * Is this tab showing a "prove you're human" page instead of the real one? (Injected, so self-contained.) A captcha
 * on a page that has its content - under a comment form, say - doesn't count. The crawl never clicks one: it waits
 * for you to solve it.
 */
export function crawlCaptcha() {
  const title = (document.title || "").trim();
  if (/^(just a moment\b|attention required!|verify(ing)? (that )?you('re| are) (a )?human|are you (a )?(robot|human)|robot check|security check$|captcha$|access to this page has been denied|ddos-guard|pardon our interruption)/i.test(title)) return true;
  if (document.querySelector("#challenge-form, #challenge-running, #cf-challenge-running, #px-captcha, script[src*='/cdn-cgi/challenge-platform/'][src*='orchestrate'], iframe[src*='captcha-delivery.com']")) return true;
  const box = document.querySelector(".cf-turnstile, .g-recaptcha, .h-captcha, iframe[src*='challenges.cloudflare.com'], iframe[src*='hcaptcha.com'], iframe[src*='recaptcha']");
  const words = (document.body?.innerText || "").trim();
  return !!box && !document.querySelector("video, audio, article, form input[type='password']") && words.length < 600
    && /human|robot|captcha|verify|unusual traffic|security check/i.test(words + " " + title);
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

/** A link straight to a media file (the browser can download it as it is). */
export function fileLike(href) {
  try { return /\.(mp4|m4v|webm|mov|mkv|avi|flv|wmv|mp3|m4a|aac|wav|flac|ogg|opus|jpe?g|png|gif|webp|avif|heic)$/i.test(new URL(href).pathname); } catch { return false; }
}

/** One part of a download path: no slashes or characters macOS or Windows refuse, not too long. */
export function cleanPart(s, max = 120) {
  const t = String(s || "").replace(/[\u0000-\u001f\u007f/\\:*?"<>|]+/g, " ").replace(/\s+/g, " ").replace(/^[.\s]+|[.\s]+$/g, "");
  return [...t].slice(0, max).join("").trim();
}

/**
 * Where a crawl's browser download goes, inside the browser's download folder: <folder>/<name>. The name is the
 * browser's own (from the site or the link), except an opaque id ("a8f9c03e.mp4", "download") becomes the
 * page's title, which is what you'd recognise.
 */
export function dlPath(folder, filename, title = "", mime = "") {
  const base = cleanPart(String(filename || "").split(/[\\/]/).pop(), 150) || "download";
  const dot = base.lastIndexOf(".");
  let stem = dot > 0 ? base.slice(0, dot) : base, ext = dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
  if (!ext || !/^[a-z0-9]{2,5}$/.test(ext)) {
    stem = base;
    ext = /webm/.test(mime) ? "webm" : /video|mp4/.test(mime) ? "mp4" : /audio\/mpeg/.test(mime) ? "mp3" : /audio/.test(mime) ? "m4a"
      : /image\/(jpe?g|png|gif|webp|avif)/.test(mime) ? mime.split("/")[1].replace("jpeg", "jpg") : "";
  }
  const digits = (stem.match(/\d/g) || []).length;
  const opaque = /^(download|file|video|media|index|master|playlist|get|stream|blob|play(back)?|source|output|movie|watch|player|v|untitled|(4320|2160|1440|1080|720|540|480|360|240)p?|(video|stream|clip)[_-]?(hd|sd|uhd|fhd|\d{3,4}p?)|hd|sd)$/i.test(stem)
    || /^[a-f0-9-]{8,}$/i.test(stem)
    || (/^[\w-]{8,}$/.test(stem) && digits / stem.length >= 0.25);
  const nice = opaque && cleanPart(title, 100) ? cleanPart(title, 100) : stem;
  const name = ext ? `${nice}.${ext}` : nice;
  return [...String(folder || "").split("/").map((p) => cleanPart(p, 80)).filter((p) => p && p !== ".."), name].join("/");
}

/** The folder a crawl's browser downloads go in: next to Grab's ("grab/<site>") when Grab's folder is in Downloads. */
export function dlFolder(downloadsSub, site) {
  const parts = String(downloadsSub || "").split("/").map((p) => cleanPart(p, 80)).filter((p) => p && p !== "..");
  return [...(parts.length ? parts : ["Grab"]), cleanPart(site, 80) || "crawl"].join("/");
}

/** The crawl's settings, from what you chose (saved, then this time's), kept to sane values. */
export const CRAWL_DEFAULTS = {
  videos: true, pictures: false, buttons: true, browser: true, real: true, follow: false, depth: 2, maxPages: 30, next: false,
  scroll: "normal", window: false, review: false, minSeconds: 0, minPicture: 300, record: false, recordMax: 300, onlyNew: false,
};
export function crawlSettings(...given) {
  const o = { ...CRAWL_DEFAULTS };
  for (const g of given) for (const [k, v] of Object.entries(g || {})) if (k in CRAWL_DEFAULTS && v !== undefined && v !== null) o[k] = v;
  for (const k of ["videos", "pictures", "buttons", "browser", "real", "follow", "next", "window", "review", "record", "onlyNew"]) o[k] = !!o[k];
  const num = (v, lo, hi, d) => { const n = Number(v); return Number.isFinite(n) ? Math.max(lo, Math.min(hi, Math.round(n))) : d; };
  o.depth = num(o.depth, 1, 5, 2);
  o.maxPages = num(o.maxPages, 1, 1000, 30);
  o.minSeconds = num(o.minSeconds, 0, 3600, 0);
  o.minPicture = num(o.minPicture, 0, 4000, 300);
  o.recordMax = num(o.recordMax, 10, 4 * 3600, 300);
  o.scroll = o.scroll === "end" ? "end" : "normal";
  if (!o.videos && !o.pictures) o.videos = true;
  return o;
}

/** Leave out videos known to be shorter than minSeconds (previews, ads): a duration from the player or the playlist. */
export function longEnough(item, minSeconds, durations = new Map()) {
  if (!minSeconds || item.kind === "image" || item.kind === "page") return true;
  const d = item.duration || durations.get(item.url) || 0;
  return !d || d >= minSeconds;
}

// ---------------------------------------------------------------- automation helpers

/** The page links in what you pasted (one per line, or anything with links in it), each once, in order. */
export function pageList(text, max = 500) {
  const out = [], seen = new Set();
  for (const m of String(text || "").matchAll(/https?:\/\/[^\s"'<>]+/gi)) {
    const url = m[0].replace(/[),.;\]]+$/, "");
    try { new URL(url); } catch { continue; }
    const k = pageKey(url);
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(url);
    if (out.length >= max) break;
  }
  return out;
}

/** "6h", "30m", "2d", "1w" or a number of hours -> hours (at least a quarter of an hour, at most four weeks); 0 if it can't tell. */
export function parseEvery(v) {
  if (typeof v === "number") return Number.isFinite(v) && v > 0 ? Math.max(0.25, Math.min(672, v)) : 0;
  const m = String(v || "").trim().toLowerCase().match(/^(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?|w|weeks?)?$/);
  if (!m) return 0;
  const n = Number(m[1]), u = (m[2] || "h")[0];
  return parseEvery(u === "m" ? n / 60 : u === "d" ? n * 24 : u === "w" ? n * 168 : n);
}

/** How often, said the way you'd say it. */
export function everyText(hours) {
  if (!hours) return "once";
  if (hours < 1) return `every ${Math.round(hours * 60)} min`;
  if (hours % 168 === 0) return hours === 168 ? "every week" : `every ${hours / 168} weeks`;
  if (hours % 24 === 0) return hours === 24 ? "every day" : `every ${hours / 24} days`;
  return hours === 1 ? "every hour" : `every ${hours} hours`;
}

/** The pages to check now: on, and never checked or last checked at least "every" hours ago. Oldest first. */
export function dueChecks(checks, now = Date.now()) {
  return (checks || []).filter((c) => c && c.on !== false && c.url && c.every > 0 && (!c.last || now - c.last >= c.every * 3600 * 1000 - 30000))
    .sort((a, b) => (a.last || 0) - (b.last || 0));
}

/** Is it a download error worth trying again (the connection or the server, not a missing file, a full disk or a refusal)? */
export function retryable(error) {
  return /^(NETWORK_(FAILED|TIMEOUT|DISCONNECTED|SERVER_DOWN)|SERVER_(FAILED|NO_RANGE|CONTENT_LENGTH_MISMATCH)|FILE_TOO_SHORT|CRASH)$/i.test(String(error || ""));
}
