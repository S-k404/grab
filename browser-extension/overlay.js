// The "Grab" button on whatever picture or video you point at, and the Alt+Shift+D hotkey ("download what's
// under the mouse"). A content script in every page and frame, after media.js.
// Only real clicks count (a page can't press the button for you), and the button lives in a closed shadow root so
// a page can't relabel it. The service worker takes the page address from the tab itself, not from here.
(() => {
  if (globalThis.grabOverlay || document.querySelector('meta[name="grab-ui"]')) return;  // once; and not on Grab's own page
  globalThis.grabOverlay = true;
  const M = globalThis.grabMedia;
  const MIN_BUTTON = 200;  // the button appears on things at least this big (long side)...
  const MIN_HOTKEY = 40;   // ...the hotkey also takes smaller ones, since you're pointing right at them

  // the site the tab shows, also from inside its frames: the popup's switch is per site
  const siteUrl = location.ancestorOrigins?.length ? location.ancestorOrigins[location.ancestorOrigins.length - 1] : location.href;
  let on = false;
  let host = null, button = null, current = null;
  let pointer = null, pending = 0, hideTimer = 0;

  // ---- what's under the mouse

  // everything painted at this point, topmost first, looking into shadow roots too
  function stack(x, y, root = document, seen = new Set()) {
    const out = [];
    for (const el of root.elementsFromPoint(x, y)) {
      if (seen.has(el) || el === host) continue;
      seen.add(el);
      if (el.shadowRoot) out.push(...stack(x, y, el.shadowRoot, seen));
      out.push(el);
    }
    return out;
  }

  function picture(el) {
    if (el.localName === "img" || el.localName === "video") return true;
    // a CSS background that is the content (a gallery tile), not a texture behind a block of text
    if (!M.backgrounds(el).some((u) => M.abs(u)) || el.textContent.trim().length > 80) return false;
    const s = getComputedStyle(el);
    return /cover|contain|100%/.test(s.backgroundSize) || s.backgroundRepeat === "no-repeat";
  }

  // a solid layer over a picture (a dialog, a cookie banner) means you aren't pointing at the picture; small
  // badges on it (a duration, a "new" label) don't count
  function blocks(cover, target) {
    const color = /rgba?\(([^)]+)\)/.exec(getComputedStyle(cover).backgroundColor);
    const parts = color ? color[1].split(/[\s,/]+/).filter(Boolean) : [];
    if (parts.length < 3 || (parts.length > 3 && parseFloat(parts[3]) < 0.8)) return false;
    const c = cover.getBoundingClientRect(), t = target.getBoundingClientRect();
    return c.width * c.height > t.width * t.height * 0.25 && !cover.contains(target);
  }

  function mediaAt(x, y, min) {
    const covers = [];
    const big = (r) => Math.max(r.width, r.height) >= min && Math.min(r.width, r.height) >= Math.min(min, 100);
    for (const el of stack(x, y).slice(0, 25)) {
      if (el.localName === "iframe") return null;  // the frame's own button answers there
      if (el === document.body || el === document.documentElement) break;
      if (big(el.getBoundingClientRect()) && picture(el) && getComputedStyle(el).visibility !== "hidden") {
        return covers.some((c) => blocks(c, el)) ? null : el;
      }
      covers.push(el);
    }
    // a player that lets clicks pass through its video (pointer-events: none) hides it from the stack above
    for (const v of document.querySelectorAll("video")) {
      const r = v.getBoundingClientRect();
      if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom && big(r) && getComputedStyle(v).visibility !== "hidden") {
        return covers.some((c) => !c.contains(v) && blocks(c, v)) ? null : v;
      }
    }
    return null;
  }

  // what the mouse is on right now, in this frame (the hotkey asks every frame; only the one with the mouse answers)
  function underMouse() {
    const hovered = document.querySelectorAll(":hover");
    const innermost = hovered[hovered.length - 1];
    if (!pointer || !innermost || innermost.localName === "iframe" || innermost.localName === "frame") return null;
    return mediaAt(pointer.x, pointer.y, MIN_HOTKEY);
  }

  // ---- the button

  function build() {
    if (host) return;
    host = document.createElement("grab-button");
    host.style.cssText = "all:initial!important;position:fixed!important;z-index:2147483647!important;display:none!important;";
    const shadow = host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = `button { all: initial; display: block; font: 600 12px/1.2 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: #fff; background: #3b6ff5; border: 1px solid rgba(255,255,255,.8); border-radius: 7px; padding: 6px 10px; cursor: pointer;
      box-shadow: 0 2px 10px rgba(0,0,0,.4); white-space: nowrap; max-width: 280px; overflow: hidden; text-overflow: ellipsis; }
      button.ok { background: #19864a; } button.fail { background: #c43131; }`;
    button = document.createElement("button");
    button.type = "button";
    shadow.append(style, button);
    // keep the click to ourselves: no lightbox opening underneath, no focus stolen
    for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "dblclick"]) {
      button.addEventListener(type, (e) => { e.stopPropagation(); if (type === "mousedown") e.preventDefault(); });
    }
    button.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (e.isTrusted && current) act(current);
    });
  }

  function say(text, state = "") {
    button.textContent = text;
    button.className = state;
    button.title = state ? text : "Download this with Grab (Alt+Shift+D)";
  }

  const put = (name, value) => host.style.setProperty(name, value, "important");

  function attach(near) {
    // inside an open modal dialog (or a full-screen player) only its own content can be clicked
    const full = document.fullscreenElement;
    const parent = near?.closest?.("dialog:modal") || (full && !/^(img|video|iframe)$/.test(full.localName) ? full : document.documentElement);
    if (host.parentNode !== parent) parent.appendChild(host);
  }

  function show(el) {
    build();
    attach(el);
    clearTimeout(hideTimer);
    if (el !== current) { current = el; say("⬇ Grab"); }
    put("display", "block");
    const r = el.getBoundingClientRect(), b = host.getBoundingClientRect();
    put("left", `${Math.max(4, Math.min(r.right - b.width - 8, innerWidth - b.width - 4))}px`);
    put("top", `${Math.max(4, Math.min(r.top + 8, innerHeight - b.height - 4))}px`);
  }

  function hide() {
    clearTimeout(hideTimer);
    current = null;
    if (host) put("display", "none");
  }

  function note(text) {  // "Point at a picture or video first"
    build();
    attach();
    current = null;
    say(text, "fail");
    put("display", "block");
    put("left", `${Math.max(4, (innerWidth - host.getBoundingClientRect().width) / 2)}px`);
    put("top", `${Math.max(4, innerHeight - 60)}px`);
    clearTimeout(hideTimer);
    hideTimer = setTimeout(hide, 2500);
  }

  // ---- downloading

  async function act(el) {
    const m = M.best(el);
    if (!m) return { ok: false, error: "Nothing to download here" };
    show(el);
    say("Adding…");
    let r;
    try {
      r = await chrome.runtime.sendMessage({ type: "grabMedia", item: { kind: m.kind, url: m.url, post: m.kind === "video" ? M.postLink(el) : "" } });
    } catch {
      r = { ok: false, error: "Grab's extension was updated: reload this page" };
    }
    if (current === el) {
      if (!r?.ok) say(`! ${r?.error || "Couldn't add it"}`, "fail");
      else say(r.duplicate ? "Already have" : r.via === "pick" ? "✓ Pick in Grab" : r.via === "app-link" ? "✓ Opening Grab" : "✓ Added", "ok");
      show(el);  // the text changed width
      if (!on) hideTimer = setTimeout(hide, 2000);  // switched off here: it only appeared to answer the hotkey
    }
    return r || { ok: false };
  }

  // ---- following the mouse

  function consider() {
    pending = 0;
    if (!on || !pointer) return;
    const el = mediaAt(pointer.x, pointer.y, MIN_BUTTON);
    if (el) show(el);
    else hide();
  }

  function follow(e) {
    if (!e.isTrusted) return;
    pointer = { x: e.clientX, y: e.clientY };
    if (host && e.composedPath().includes(host)) return;  // on the button itself: keep it
    if (on && !pending) pending = setTimeout(consider, 40);
  }

  addEventListener("pointerover", follow, { capture: true, passive: true });
  addEventListener("pointermove", follow, { capture: true, passive: true });
  addEventListener("pointerout", (e) => {
    if (!e.isTrusted || e.relatedTarget) return;  // still in this frame
    pointer = null;
    if (!host || !e.composedPath().includes(host)) hide();
  }, { capture: true, passive: true });
  addEventListener("scroll", hide, { capture: true, passive: true });

  chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (msg?.type === "grabNote" && window === top) note(msg.text);
    if (msg?.type !== "hovered") return;
    const el = underMouse();
    if (!el) return;  // another frame may have it
    act(el).then(reply);
    return true;
  });

  const load = () => chrome.storage.local.get("overlay").then(({ overlay }) => {
    on = M.buttonOn(siteUrl, overlay);
    if (!on) hide();
  });
  chrome.storage.onChanged.addListener((changes, area) => { if (area === "local" && changes.overlay) load(); });
  load();
})();
