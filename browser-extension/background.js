// Grab Stream Catcher - background service worker.
// Watches each tab's network traffic for media (detect.js decides what counts), remembers what it
// found per tab, shows a count on the toolbar icon, and sends a chosen stream to Grab - or, on sites
// where you turned auto-download on, every video the page plays. It also takes what the pages' own
// "Grab" buttons (overlay.js, reddit.js) and the Alt+Shift+D hotkey ask for.

import { classify, explain, parseHls, dashHasDrm, dashIsLive, label, loadsVideo, videoPage, siteOf, autoOn, autoWorthy, autoKey, sniffable, sniffKind } from "./detect.js";
import { scanPage, scanStreams, mergeScans, pickItems } from "./scan.js";
import { crawlScroll, crawlTargets, crawlClick, crawlPause, crawlLinks, followable, pageKey, crawlResults } from "./crawl.js";
import "./media.js";  // globalThis.grabMedia

// Grab takes the first free port from 8765 up (it tries 20)
const GRAB_PORTS = Array.from({ length: 20 }, (_, i) => 8765 + i);
const MAX_ITEMS = 40;

// tabId -> {page, title, played, autoSent, items: [{url, kind, manifest, size, audio, maxHeight, duration, drm, live, hidden, inspected, time}]}
// Kept in memory and mirrored to session storage (the worker can be stopped and restarted any time).
const tabs = new Map();
const ready = chrome.storage.session.get(null).then((all) => {
  for (const [k, v] of Object.entries(all)) if (k.startsWith("tab:")) tabs.set(Number(k.slice(4)), v);
});
const saveTimers = new Map();

function save(tabId) {
  clearTimeout(saveTimers.get(tabId));
  saveTimers.set(tabId, setTimeout(() => {
    const t = tabs.get(tabId);
    t ? chrome.storage.session.set({ [`tab:${tabId}`]: t }) : chrome.storage.session.remove(`tab:${tabId}`);
  }, 300));
  badge(tabId);
}

function visible(t) {
  return (t?.items || []).filter((i) => !i.hidden);
}

// the stream most likely to be the video you mean: a playlist over a plain file, then the highest quality
function bestStream(tabId) {
  return visible(tabs.get(tabId)).filter((i) => !i.drm)
    .sort((a, b) => (b.manifest - a.manifest) || ((b.maxHeight || 0) - (a.maxHeight || 0)))[0];
}

function badge(tabId) {
  const n = visible(tabs.get(tabId)).filter((i) => !i.drm).length;
  chrome.action.setBadgeText({ tabId, text: n ? String(n) : "" }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#3b6ff5" }).catch(() => {});
}

// ✓ or ! on the toolbar icon for a moment, then back to the stream count
function flash(tabId, ok) {
  chrome.action.setBadgeText({ tabId, text: ok ? "✓" : "!" }).catch(() => {});
  setTimeout(() => badge(tabId), 2500);
}

function tabState(tabId) {
  if (!tabs.has(tabId)) tabs.set(tabId, { page: "", title: "", items: [] });
  return tabs.get(tabId);
}

// ---------------------------------------------------------------- detection

chrome.webRequest.onResponseStarted.addListener(
  (d) => { onResponse(withTab(d)).catch(() => {}); },
  { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object", "sub_frame"] },
  ["responseHeaders"],
);

const MAX_OTHER = 40;
const MAX_SNIFFS = 30;  // per page: responses opened to see if they are a playlist

// A request the page's own service worker made has no tab (tabId -1). It belongs to a tab showing that site:
// the one in front if it does, else the one that opened a page there most recently.
let frontTab = -1;
chrome.tabs.onActivated.addListener(({ tabId }) => { frontTab = tabId; });
function withTab(d) {
  if (d.tabId >= 0 || !d.initiator || d.initiator === "null") return d;
  let best = -1, when = -1;
  for (const [id, t] of tabs) {
    try {
      if (new URL(t.page).origin !== d.initiator) continue;
      const rank = id === frontTab ? Infinity : (t.opened || 0);
      if (rank > when) { best = id; when = rank; }
    } catch { /* no page yet */ }
  }
  return best < 0 ? d : { ...d, tabId: best };
}

async function onResponse(d) {
  if (d.tabId < 0) return;
  let hit = classify(d);
  if (!hit && sniffable(d)) hit = await sniff(d);
  const playing = loadsVideo(d);
  const why = hit ? null : explain(d);  // looked like media but wasn't offered: kept for "show everything the page loaded"
  if (!hit && !playing && !why) return;
  await ready;
  const t = tabState(d.tabId);
  if (playing && !t.played) {  // the page is playing a video: on a video page that's what auto-download waits for
    t.played = true;
    save(d.tabId);
    scheduleAuto(d.tabId);
  }
  if (!hit) {
    if (why) noteOther(d.tabId, t, d.url, why);
    return;
  }
  if (t.items.some((i) => i.url === d.url)) return;
  if (t.items.some((i) => i.variants?.includes(d.url))) return;  // a quality level of a stream we already have
  const item = { url: d.url, kind: hit.kind, manifest: hit.manifest, size: hit.size, audio: hit.audio, direct: !!hit.direct,
                 guessed: !!hit.guessed, time: Date.now(), hidden: false };
  t.items.push(item);
  if (crawl.running && d.tabId === crawl.tabId) crawl.caught.push(item);  // the crawl keeps its own list: pages change under it
  if (t.items.length > MAX_ITEMS) t.items.splice(0, t.items.length - MAX_ITEMS);
  save(d.tabId);
  if (hit.manifest) await inspectManifest(d.tabId, item);
  scheduleAuto(d.tabId);
}

// A response that doesn't say what it is: open it and see if it's an HLS or DASH playlist.
const sniffed = new Map();  // tabId -> how many this page
async function sniff(d) {
  const n = sniffed.get(d.tabId) || 0;
  if (n >= MAX_SNIFFS) return null;
  sniffed.set(d.tabId, n + 1);
  try {
    const r = await fetch(d.url, { credentials: "include", cache: "force-cache", signal: AbortSignal.timeout(6000) });
    if (!r.ok) return null;
    const reader = r.body?.getReader();
    if (!reader) return null;
    const { value } = await reader.read();  // the first bytes say it
    reader.cancel().catch(() => {});
    const kind = sniffKind(new TextDecoder().decode(value || new Uint8Array()));
    return kind ? { kind, manifest: true, size: null, audio: false } : null;
  } catch { return null; }
}

// Requests that looked like media but weren't offered. Pieces of a stream are only counted (a long video has hundreds).
function noteOther(tabId, t, url, why) {
  if (why.why === "piece") {
    t.pieces = (t.pieces || 0) + 1;
    return;
  }
  t.other ||= [];
  if (t.other.some((o) => o.url === url)) return;
  t.other.push({ url, why: why.why, kind: why.kind, size: why.size, direct: !!why.direct, time: Date.now() });
  if (t.other.length > MAX_OTHER) t.other.splice(0, t.other.length - MAX_OTHER);
  save(tabId);
}

// Read HLS/DASH manifests: best resolution, duration, DRM, live, and hide the per-quality sub-playlists.
async function inspectManifest(tabId, item) {
  try {
    await readManifest(tabId, item);
  } finally {
    item.inspected = true;  // even if it couldn't be read: Grab sends the page as Referer and may manage
    save(tabId);
  }
}

async function readManifest(tabId, item) {
  let text = "";
  try {
    const r = await fetch(item.url, { credentials: "include", cache: "force-cache", signal: AbortSignal.timeout(8000) });
    if (!r.ok) return;
    text = (await r.text()).slice(0, 2_000_000);
  } catch { return; }  // some servers insist on the page as Referer; the download in Grab sends it
  if (item.guessed && !sniffKind(text)) { item.hidden = true; return; }  // its link named a playlist, but it isn't one
  const t = tabs.get(tabId);
  if (!t) return;
  if (item.kind === "HLS") {
    const p = parseHls(text, item.url);
    if (!p) return;
    item.drm = p.drm;
    if (p.master) {
      item.maxHeight = p.maxHeight;
      // its quality levels, plus its separate audio/subtitle tracks: all part of this one stream
      item.variants = [...p.variants.map((v) => v.url), ...p.renditions];
      for (const other of t.items) if (item.variants.includes(other.url)) other.hidden = true;
      // length of the video: read one quality level's playlist
      try {
        const r = await fetch(item.variants[0], { credentials: "include", cache: "force-cache", signal: AbortSignal.timeout(8000) });
        const v = r.ok ? parseHls(await r.text(), item.variants[0]) : null;
        if (v && !v.master) { item.duration = v.duration; item.drm = item.drm || v.drm; item.live = v.live; }
      } catch { /* fine without */ }
    } else {
      item.duration = p.duration;
      item.live = p.live;
      // a media playlist that belongs to a master we already listed
      if (t.items.some((o) => o.variants?.includes(item.url))) item.hidden = true;
    }
  } else if (item.kind === "DASH") {
    item.drm = dashHasDrm(text);
    item.live = dashIsLive(text);
  }
}

// New page in the tab: forget what the old page played.
const withoutHash = (u) => { try { const x = new URL(u); x.hash = ""; return x.href; } catch { return u; } };
chrome.tabs.onUpdated.addListener(async (tabId, info, tab) => {
  await ready;
  if (info.url) {
    const t = tabState(tabId);
    // only a different page forgets what was found: "#t=30" or "#comments" is the same page, still playing the same video
    if (t.page && withoutHash(t.page) !== withoutHash(info.url)) {
      Object.assign(t, { items: [], other: [], pieces: 0, played: false, autoSent: 0 });
      sniffed.delete(tabId);
    }
    t.page = info.url;
    t.opened = Date.now();
    save(tabId);
  }
  if (info.title || tab.title) tabState(tabId).title = tab.title || info.title;
});
chrome.tabs.onRemoved.addListener((tabId) => {
  tabs.delete(tabId);
  sniffed.delete(tabId);
  chrome.storage.session.remove(`tab:${tabId}`);
  if (crawl.running && crawl.tabId === tabId) crawl.stop = true;
});

// ---------------------------------------------------------------- sharing logins with Grab
// Only these sites' cookies are ever read, and only sent to Grab on this Mac. That lets Grab download
// things that need you logged in (and gets past YouTube's bot check) without access to Brave's files.
const SHARE_SITES = {
  YouTube: ["youtube.com"], Instagram: ["instagram.com"], Reddit: ["reddit.com"], X: ["x.com", "twitter.com"],
  TikTok: ["tiktok.com"], Facebook: ["facebook.com"], Threads: ["threads.net", "threads.com"],
};
const LOGIN_COOKIES = {  // the cookie that shows you're logged in on each site
  YouTube: ["SID", "__Secure-3PSID", "LOGIN_INFO"], Instagram: ["sessionid"], Reddit: ["reddit_session", "token_v2"],
  X: ["auth_token"], TikTok: ["sessionid"], Facebook: ["c_user"], Threads: ["sessionid"],
};
let lastShare = 0;

async function sharingOn() {
  const { shareLogins } = await chrome.storage.local.get("shareLogins");
  return shareLogins !== false;
}

function browserName() {
  const b = (navigator.userAgentData?.brands || []).map((x) => x.brand).find((x) => !/chromium|not/i.test(x));
  return b || "Chromium browser";
}

async function shareLogins(port, force = false) {
  if (!port || !(await sharingOn())) return null;
  if (!force && Date.now() - lastShare < 10 * 60 * 1000) return null;
  lastShare = Date.now();
  const cookies = [], loggedIn = [];
  for (const [site, domains] of Object.entries(SHARE_SITES)) {
    const found = (await Promise.all(domains.map((domain) => chrome.cookies.getAll({ domain })))).flat();
    if (found.some((c) => LOGIN_COOKIES[site].includes(c.name))) loggedIn.push(site);
    cookies.push(...found.map((c) => ({ name: c.name, value: c.value, domain: c.domain, path: c.path, secure: c.secure,
                                         httpOnly: c.httpOnly, hostOnly: c.hostOnly, expirationDate: c.expirationDate })));
  }
  try {
    const r = await fetch(`http://127.0.0.1:${port}/api/ext/cookies`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cookies, sites: loggedIn, browser: browserName() }),
    });
    if (!r.ok) throw new Error(`Grab answered ${r.status}`);
  } catch (e) {
    lastShare = 0;  // try again next time
    await chrome.storage.local.set({ shareError: String(e.message || e) });
    return null;
  }
  await chrome.storage.local.set({ sharedSites: loggedIn, sharedAt: Date.now(), shareError: "" });
  return loggedIn;
}

async function stopSharing() {
  await chrome.storage.local.set({ shareLogins: false, sharedSites: [], sharedAt: 0 });
  const port = await findGrab(true);
  if (port) await fetch(`http://127.0.0.1:${port}/api/ext/cookies`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clear: true }) });
}

// Share by itself: when the browser starts, and (at most every 2 min) as pages load, whenever Grab is running.
// findGrab() also refreshes Grab's key and shares logins (that part at most every 10 min).
let lastAttempt = 0;
const bootTime = Date.now();
async function maybeConnect() {
  const sinceBoot = Date.now() - bootTime;
  if (sinceBoot < 5000) {  // let the browser finish starting (and settings load) first
    setTimeout(maybeConnect, 5000 - sinceBoot + 100);
    return;
  }
  if (Date.now() - lastAttempt < 2 * 60 * 1000) return;
  lastAttempt = Date.now();
  await findGrab().catch(() => {});
}
chrome.runtime.onStartup.addListener(() => { maybeConnect(); });
chrome.runtime.onInstalled.addListener(() => { maybeConnect(); });
chrome.tabs.onUpdated.addListener((_id, info) => { if (info.status === "complete") maybeConnect(); });

// logged in or out of one of those sites: tell Grab a few seconds later
let shareTimer;
chrome.cookies.onChanged.addListener(({ cookie }) => {
  const site = Object.keys(SHARE_SITES).find((s) => SHARE_SITES[s].some((d) => cookie.domain.replace(/^\./, "").endsWith(d)));
  if (!site || !LOGIN_COOKIES[site].includes(cookie.name)) return;
  clearTimeout(shareTimer);
  shareTimer = setTimeout(async () => shareLogins(await findGrab(true), true).catch(() => {}), 4000);
});

// ---------------------------------------------------------------- talking to Grab

async function ping(port) {
  try {
    const r = await fetch(`http://127.0.0.1:${port}/api/ext/ping`, { signal: AbortSignal.timeout(1500) });
    const j = r.ok ? await r.json() : null;
    return j?.app === "grab" ? j : null;
  } catch { return null; }
}

async function findGrab(quiet = false) {
  const { ports } = await chrome.storage.local.get("ports");  // override (used by the automated tests)
  const list = ports?.length ? ports : GRAB_PORTS;
  const answers = await Promise.all(list.map(ping));  // all at once: a closed port answers instantly anyway
  const i = answers.findIndex(Boolean);
  if (i < 0) return null;
  const port = list[i];
  // the extension Grab ships, so the popup can say when this one is older
  chrome.storage.local.set({ grabVersion: answers[i].version || "", grabExtension: answers[i].extension || "" }).catch(() => {});
  // remember Grab's private key, so even the grab:// fallback (Grab closed) downloads right away
  if (!quiet) {
    fetch(`http://127.0.0.1:${port}/api/ext/hello`, { method: "POST" }).then((h) => h.json())
      .then((j) => j.key && chrome.storage.local.set({ grabKey: j.key })).catch(() => {});
    shareLogins(port).catch(() => {});  // keep Grab's copy of your logins fresh (at most every 10 min)
  }
  flushPending(port).catch(() => {});
  return port;
}

// What went wrong, in words you can act on (the raw message stays at the end for the details).
function friendly(status, error) {
  const e = String(error || "");
  if (status === 403 || /forbidden/i.test(e)) {
    return "Grab refused this extension. Load the extension folder from Grab's Settings, then reload it at brave://extensions";
  }
  if (/failed to fetch|networkerror|load failed|err_connection/i.test(e)) return "Couldn't reach Grab. Is it open?";
  if (/timeout|timed out|aborted/i.test(e)) return "Grab didn't answer in time. Try again";
  if (status && status >= 500) return `Grab hit an error (${status}). Try again, or see Grab's log`;
  return e || (status ? `Grab said ${status}` : "Couldn't send it to Grab");
}

async function addToGrab(port, { url, page, title, now, auto, direct, once, kind }) {
  let r;
  try {
    r = await fetch(`http://127.0.0.1:${port}/api/ext/add`, {
      method: "POST", headers: { "Content-Type": "application/json" }, signal: AbortSignal.timeout(30000),
      body: JSON.stringify({ url, page, title, now: !!now, auto: !!auto, direct: !!direct, once: !!once, kind, user_agent: navigator.userAgent }),
    });
  } catch (e) {
    return { ok: false, error: friendly(0, e?.message || e) };
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return { ok: false, error: friendly(r.status, j.error) };
  if (j.pick && j.open?.startsWith("/#pick=")) {  // a subreddit, profile, playlist...: you choose in Grab
    await chrome.tabs.create({ url: `http://127.0.0.1:${port}${j.open}`, active: true });
    return { ok: true, via: "pick" };
  }
  return j.duplicate ? { ok: true, via: "grab", duplicate: true } : { ok: true, via: "grab" };
}

async function send({ url, page, title, now, direct, once, kind }) {
  const port = await findGrab();
  if (port) {
    await shareLogins(port).catch(() => {});
    return addToGrab(port, { url, page, title, now, direct, once, kind });
  }
  // Grab isn't running: open it through its grab:// link (it starts and shows the link to confirm)
  const { grabKey } = await chrome.storage.local.get("grabKey");
  const q = new URLSearchParams({ url, ...(grabKey ? { key: grabKey } : {}) });
  if (page && page !== url) { q.set("referer", page); if (title) q.set("title", title); }
  const opener = await chrome.tabs.create({ url: `grab://add?${q}`, active: true });
  setTimeout(() => chrome.tabs.remove(opener.id).catch(() => {}), 4000);
  return { ok: true, via: "app-link" };
}

// ---------------------------------------------------------------- auto-download
// Off until you turn it on for a site (or every site) in the popup. On a page that is one video on a
// site Grab knows (a YouTube video, an Instagram reel, an X post…) the page link goes to Grab once the
// page plays something; elsewhere each stream the page loads goes (not DRM, live, audio-only or tiny).
// Each video goes once. While Grab isn't running they wait here, and go when it's back.

const AUTO_MAX_PER_PAGE = 15;   // a page that loads more than this is cycling previews, not showing videos
const AUTO_REMEMBER = 2000;     // videos remembered as already sent
const PENDING_MAX = 50, PENDING_HOURS = 12;  // older stream links have usually expired
const autoTimers = new Map();
let autoChain = Promise.resolve();  // one auto-send at a time, so two tabs can't send the same video

async function autoSettings() {
  const { auto } = await chrome.storage.local.get("auto");
  return { all: !!auto?.all, sites: auto?.sites || [] };
}

function scheduleAuto(tabId, delay = 2500) {  // wait for the page to settle (master playlist read, title set)
  clearTimeout(autoTimers.get(tabId));
  autoTimers.set(tabId, setTimeout(() => {
    autoTimers.delete(tabId);
    autoChain = autoChain.then(() => autoCheck(tabId)).catch(() => {});
  }, delay));
}

async function autoCheck(tabId) {
  await ready;
  const t = tabs.get(tabId);
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!t || !tab) return;
  t.page ||= tab.url;  // a tab that was already open when the extension started
  if (tab.url !== t.page || !autoOn(t.page, await autoSettings())) return;  // the tab has moved on, or auto is off here
  const vp = videoPage(t.page);
  const picks = vp
    ? (t.played ? [{ url: vp.url, page: vp.url, title: "" }] : [])   // Grab names it from the site itself
    : visible(t).filter(autoWorthy).map((i) => ({ url: i.url, page: t.page, title: tab.title || t.title || "", direct: i.direct }));
  for (const pick of picks) {
    if ((t.autoSent || 0) >= AUTO_MAX_PER_PAGE) break;
    const r = await autoSend(pick);
    if (!r) continue;
    t.autoSent = (t.autoSent || 0) + 1;
    save(tabId);
    chrome.action.setBadgeText({ tabId, text: r === "waiting" ? "…" : "✓" }).catch(() => {});
    setTimeout(() => badge(tabId), 2500);
  }
}

/** Send one video unless it was sent before. Returns "sent", "waiting" (Grab not running) or null. */
async function autoSend(pick) {
  const key = autoKey(pick.url);
  const { autoSeen = {} } = await chrome.storage.local.get("autoSeen");
  if (autoSeen[key]) return null;
  autoSeen[key] = Date.now();
  const keys = Object.keys(autoSeen);
  if (keys.length > AUTO_REMEMBER) keys.sort((a, b) => autoSeen[a] - autoSeen[b]).slice(0, keys.length - AUTO_REMEMBER).forEach((k) => delete autoSeen[k]);
  await chrome.storage.local.set({ autoSeen });

  const port = await findGrab(true);
  if (!port) {
    const { autoPending = [] } = await chrome.storage.local.get("autoPending");
    autoPending.push({ ...pick, time: Date.now() });
    await chrome.storage.local.set({ autoPending: autoPending.slice(-PENDING_MAX) });
    return "waiting";
  }
  const r = await addToGrab(port, { ...pick, auto: true }).catch((e) => ({ ok: false, error: String(e) }));
  if (!r.ok) {  // try again next time the page plays it
    delete autoSeen[key];
    await chrome.storage.local.set({ autoSeen, autoError: r.error });
    return null;
  }
  await chrome.storage.local.set({ autoError: "" });
  return r.duplicate ? null : "sent";
}

let flushing = false;
async function flushPending(port) {
  if (flushing) return;
  flushing = true;
  try {
    const { autoPending = [] } = await chrome.storage.local.get("autoPending");
    if (!autoPending.length) return;
    await chrome.storage.local.set({ autoPending: [] });
    const fresh = autoPending.filter((p) => Date.now() - p.time < PENDING_HOURS * 3600 * 1000);
    for (const p of fresh) await addToGrab(port, { ...p, auto: true }).catch(() => {});
  } finally {
    flushing = false;
  }
}

async function autoStatus(tabId, page) {
  const settings = await autoSettings();
  const { autoPending = [], autoError = "" } = await chrome.storage.local.get(["autoPending", "autoError"]);
  const vp = videoPage(page);
  return { ...settings, site: siteOf(page), on: autoOn(page, settings), sentHere: tabs.get(tabId)?.autoSent || 0,
           waiting: autoPending.length, error: autoError, videoPage: vp?.site || "" };
}

async function setAuto({ tabId, page, site, all }) {
  const s = await autoSettings();
  if (all !== undefined) s.all = !!all;
  if (site !== undefined) {
    const host = siteOf(page);
    s.sites = s.sites.filter((x) => x !== host);
    if (site && host) s.sites.push(host);
  }
  await chrome.storage.local.set({ auto: s });
  // turning it on also catches the video this page already played
  if (tabId != null && autoOn(page, s)) scheduleAuto(tabId, 0);
  return autoStatus(tabId, page);
}

// ---------------------------------------------------------------- everything on this page

async function scanTabStreams(tabId) {
  let frames;
  try {
    frames = await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, func: scanStreams });
  } catch {
    return { items: [] };
  }
  const seen = new Set();
  const items = [];
  for (const f of frames) {
    for (const s of f.result || []) {
      if (!s?.url || seen.has(s.url)) continue;
      seen.add(s.url);
      items.push(s);
    }
  }
  return { items };
}

async function scanTab(tabId) {
  let frames;
  try {
    await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ["media.js"] });  // scanPage uses it
    frames = await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, func: scanPage });
  } catch {
    return { items: [], error: "This page can't be looked into (browser pages and the extension store are off-limits)." };
  }
  const items = mergeScans(frames.map((f) => f.result || []));
  // plain video files the page played that aren't in its HTML (players that fetch() them)
  for (const s of visible(tabs.get(tabId))) {
    if (!s.manifest && !s.audio && !s.drm && !items.some((i) => i.url === s.url)) items.push({ url: s.url, kind: "video", w: 0, h: 0, name: "" });
  }
  return { items };
}

async function sendMany({ page, title, items }) {
  const port = await findGrab();
  if (!port) return { ok: false, error: "Grab isn't running. Open it, then try again." };
  await shareLogins(port).catch(() => {});
  return addMany(port, { page, title, items });
}

async function addMany(port, { page, title, items, crawled = false }) {
  let r;
  try {
    r = await fetch(`http://127.0.0.1:${port}/api/ext/add_many`, {
      method: "POST", headers: { "Content-Type": "application/json" }, signal: AbortSignal.timeout(30000),
      body: JSON.stringify({ page, title, crawled, items: items.map(({ url, kind, name }) => ({ url, kind, name, page })),
                             user_agent: navigator.userAgent }),
    });
  } catch (e) {
    return { ok: false, error: friendly(0, e?.message || e) };
  }
  const j = await r.json().catch(() => ({}));
  return r.ok ? { ok: true, added: j.added } : { ok: false, error: friendly(r.status, j.error) };
}

// ---------------------------------------------------------------- hover button, hotkey and Reddit buttons
// The page's address and title always come from the tab itself, never from what the page's script sends.

// feeds of many posts: downloading "the page" there would fetch the whole feed, not what you pointed at
const FEEDS = /^(x\.com|twitter\.com|reddit\.com|instagram\.com|youtube\.com|tiktok\.com|facebook\.com|threads\.(net|com)|bsky\.app)$/;
const web = (u) => /^https?:\/\//i.test(u || "");

/** A picture or video from the hover button or the hotkey. item: {kind, url ("" for blob: videos), post} */
async function grabHovered(tab, item = {}) {
  await ready;
  const page = tab?.url || "";
  if (!web(page)) return { ok: false, error: "Only web pages can be downloaded" };
  let url = web(item.url) ? item.url : "", direct = false, title = "", referer = page;
  if (item.kind === "image") {
    if (!url) return { ok: false, error: "This picture has no link of its own" };
    direct = true;  // as it is, under its own name
  } else {
    const post = web(item.post) ? item.post : "";
    if (url && !(post && new URL(url).hostname === "v.redd.it")) {  // (Reddit's plain video files have no sound)
      direct = !/\.(m3u8|mpd)(\?|#|$)/i.test(url);
      title = tab.title || "";
    } else {
      // fed in pieces: the post it's in, the page if it's one video Grab knows, the best stream seen, else the page
      const known = post || videoPage(page)?.url;
      const stream = known ? null : bestStream(tab.id);
      if (stream) {
        url = stream.url;
        direct = !!stream.direct;
        title = tab.title || "";
      } else if (known || !FEEDS.test(siteOf(page))) {
        url = referer = known || page;  // a page link: no Referer, Grab reads the site itself
      } else {
        return { ok: false, error: "Open the post first, then press Grab" };
      }
    }
  }
  const r = await send({ url, page: referer, title, direct, once: true, kind: item.kind === "image" ? "image" : undefined });
  flash(tab.id, r.ok);
  return r;
}

async function redditPost(tab, permalink) {
  const url = grabMedia.redditUrl(permalink);
  if (!url || siteOf(tab?.url || "") !== "reddit.com") return { ok: false, error: "Not a Reddit post" };
  const r = await send({ url, page: url, title: "", once: true });
  flash(tab.id, r.ok);
  return r;
}

// Alt+Shift+D: download what's under the mouse. Only the frame that has the mouse on a picture or video answers.
async function hoverDownload(tabId) {
  const r = await chrome.tabs.sendMessage(tabId, { type: "hovered" }).catch(() => null);
  if (r) return r;
  const error = "Point at a picture or video first";
  chrome.action.setBadgeText({ tabId, text: "?" }).catch(() => {});
  setTimeout(() => badge(tabId), 2500);
  chrome.tabs.sendMessage(tabId, { type: "grabNote", text: error }, { frameId: 0 }).catch(() => {});
  return { ok: false, error };
}

// ---------------------------------------------------------------- popup + right-click menu

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    await ready;
    if (msg.type === "list") {
      const t = tabs.get(msg.tabId);
      const items = visible(t).map((i) => ({ ...i, label: label(i) }))
        .sort((a, b) => (b.manifest - a.manifest) || ((b.maxHeight || 0) - (a.maxHeight || 0)) || ((b.size || 0) - (a.size || 0)));
      return { items, other: t?.other || [], pieces: t?.pieces || 0 };
    }
    if (msg.type === "status") {
      const port = await findGrab();
      let site = null;
      if (port && msg.page?.startsWith("http")) {
        try {
          const r = await fetch(`http://127.0.0.1:${port}/api/ext/check?url=${encodeURIComponent(msg.page)}`, { signal: AbortSignal.timeout(4000) });
          site = (await r.json()).site;
        } catch { /* ignore */ }
      }
      return { running: !!port, site };
    }
    if (msg.type === "send") return send(msg);
    if (msg.type === "grabMedia") return sender.tab ? grabHovered(sender.tab, msg.item) : { ok: false };
    if (msg.type === "redditPost") return redditPost(sender.tab, msg.permalink);
    if (msg.type === "sharing") {
      const { sharedSites = [], sharedAt = 0, shareError = "" } = await chrome.storage.local.get(["sharedSites", "sharedAt", "shareError"]);
      return { on: await sharingOn(), sites: sharedSites, at: sharedAt, error: shareError, all: Object.keys(SHARE_SITES) };
    }
    if (msg.type === "setSharing") {
      if (msg.on) {
        await chrome.storage.local.set({ shareLogins: true });
        return { sites: await shareLogins(await findGrab(true), true) };
      }
      await stopSharing();
      return { sites: [] };
    }
    if (msg.type === "clear") { tabs.set(msg.tabId, { ...tabState(msg.tabId), items: [], other: [], pieces: 0 }); save(msg.tabId); return {}; }
    if (msg.type === "auto") return autoStatus(msg.tabId, msg.page);
    if (msg.type === "scan") return scanTab(msg.tabId);
    if (msg.type === "scanStreams") return scanTabStreams(msg.tabId);
    if (msg.type === "sendMany") return sendMany(msg);
    if (msg.type === "setAuto") return setAuto(msg);
    if (msg.type === "crawlStart") return crawlStart(msg);
    if (msg.type === "crawlStop") { crawl.stop = true; return { ok: true }; }
    if (msg.type === "crawlStatus") return crawlStatus();
    if (msg.type === "versions") {
      await findGrab(true);
      const { grabVersion = "", grabExtension = "" } = await chrome.storage.local.get(["grabVersion", "grabExtension"]);
      return { mine: chrome.runtime.getManifest().version, grab: grabVersion, shipped: grabExtension };
    }
    return {};
  })().then(reply, (e) => reply({ ok: false, error: String(e) }));
  return true;  // async reply
});

// ---------------------------------------------------------------- crawl
// "Crawl" in the popup: in the tab you started it from, scroll the page so it loads everything, click every
// video (twice when the first click only shows the player), catch the links that loads, and send each page's
// finds to Grab. With "follow links" it then opens the pages this one links to on the same site, one by one,
// up to the depth and page count you chose. It never clicks links: video thumbnails that link to their own
// page are visited as pages instead. Stop it from the popup, or by closing the tab.

const crawl = { running: false, tabId: -1, caught: [] };
const CLICK_WAIT = 4000;       // after a click: how long to wait for the video's link to load
const MAX_TARGETS = 80;        // things clicked per page
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function crawlSave() {
  const { caught, queue, seen, keys, ...rest } = crawl;  // what the popup shows
  await chrome.storage.session.set({ crawl: { ...rest, queued: queue?.length || 0 } }).catch(() => {});
}

async function crawlStatus() {
  const { crawl: c } = await chrome.storage.session.get("crawl");
  return c || { running: false };
}

// a worker restart ends a crawl (its state was in memory): say so instead of showing it as running forever
const crawlReady = chrome.storage.session.get("crawl").then(({ crawl: c }) => {
  if (c?.running) return chrome.storage.session.set({ crawl: { ...c, running: false, step: "Stopped: the browser paused the extension. Start it again to go on." } });
}).catch(() => {});

function inPage(tabId, func, args = [], frameIds) {
  const target = frameIds ? { tabId, frameIds } : { tabId, allFrames: true };
  return chrome.scripting.executeScript({ target, func, args }).catch(() => []);
}

async function waitLoaded(tabId, ms = 25000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab) throw new Error("The crawl's tab was closed");
    if (tab.status === "complete") return tab;
    await sleep(300);
  }
  return chrome.tabs.get(tabId);
}

async function crawlStart({ tabId, follow = false, depth = 1, maxPages = 30, pictures = false, videos = true }) {
  await crawlReady;
  if (crawl.running) return { ok: false, error: "A crawl is already running" };
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab || !/^https?:/i.test(tab.url || "")) return { ok: false, error: "Open a web page first" };
  const port = await findGrab();
  if (!port) return { ok: false, error: "Grab isn't running. Open it, then try again." };
  Object.assign(crawl, {
    running: true, stop: false, tabId, start: tab.url, site: siteOf(tab.url), follow: !!follow,
    depth: follow ? Math.max(1, Math.min(5, Number(depth) || 1)) : 0, maxPages: follow ? Math.max(1, Math.min(1000, Number(maxPages) || 30)) : 1,
    pictures: !!pictures, videos: videos !== false, queue: [{ url: tab.url, depth: 0 }], seen: new Set([pageKey(tab.url)]),
    keys: new Set(), caught: [], pages: 0, found: 0, sent: 0, clicked: 0, current: tab.url, step: "Starting", error: "", warn: "", began: Date.now(), ended: 0,
  });
  await crawlSave();
  crawlRun(port).catch((e) => { crawl.error = String(e?.message || e); }).finally(async () => {
    crawl.running = false;
    crawl.ended = Date.now();
    crawl.step = crawl.error ? `Stopped: ${crawl.error}` : crawl.stop ? "Stopped" : "Done";
    await crawlSave();
    badge(tabId);
  });
  return { ok: true };
}

async function crawlRun(port) {
  while (crawl.queue.length && !crawl.stop && crawl.pages < crawl.maxPages) {
    const entry = crawl.queue.shift();
    crawl.pages++;
    await crawlPage(entry, port);
  }
}

async function crawlPage(entry, port) {
  const tabId = crawl.tabId;
  crawl.current = entry.url;
  crawl.step = "Opening the page";
  await crawlSave();
  let tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) throw new Error("The crawl's tab was closed");
  if (pageKey(tab.url) !== pageKey(entry.url)) {
    await chrome.tabs.update(tabId, { url: entry.url });
    await sleep(500);
  }
  tab = await waitLoaded(tabId);
  await sleep(1500);  // players set themselves up after the page loads
  const page = tab.url;
  crawl.seen.add(pageKey(page));
  crawl.caught = [];
  const files = new Map();      // plain video files the players named
  let played = false;
  const vp = videoPage(page);

  // 1. scroll, so lazy lists load every video
  crawl.step = "Scrolling through the page";
  await crawlSave();
  await inPage(tabId, crawlScroll, [25], [0]);

  // 2. click every video, one at a time
  const thumbs = new Set();
  const findTargets = async () => {
    const frames = await inPage(tabId, crawlTargets, [MAX_TARGETS]);
    const list = [];
    for (const f of frames) {
      for (const t of f.result?.targets || []) list.push({ ...t, frameId: f.frameId });
      for (const l of f.result?.links || []) thumbs.add(l);
    }
    return list;
  };
  let targets = crawl.videos ? await findTargets() : [];
  for (let i = 0; i < targets.length && !crawl.stop; i++) {
    const t = targets[i];
    crawl.step = `Playing video ${i + 1} of ${targets.length}`;
    await crawlSave();
    const before = crawl.caught.length;
    const got = () => crawl.caught.length > before;
    let r = (await inPage(tabId, crawlClick, [t.id], [t.frameId]))[0]?.result || {};
    if (r.link) { thumbs.add(r.link); continue; }
    if (r.gone) continue;
    crawl.clicked++;
    for (let w = 0; w < CLICK_WAIT && !got(); w += 250) await sleep(250);
    if (!got() && !(r.src || []).length) {  // the first click only showed the player: click it again
      const again = (await inPage(tabId, crawlClick, [t.id], [t.frameId]))[0]?.result || {};
      r = { ...again, src: [...(r.src || []), ...(again.src || [])] };
      for (let w = 0; w < CLICK_WAIT && !got(); w += 250) await sleep(250);
    }
    if (r.playing || got()) played = true;
    for (const u of r.src || []) files.set(u, { url: u, kind: "video" });
    // a player that opened a page of its own: note it, and come back
    const now = await chrome.tabs.get(tabId).catch(() => null);
    if (now && pageKey(now.url) !== pageKey(page)) {
      await sleep(2500);
      const own = videoPage(now.url);
      if (own) files.set(own.url, { url: own.url, kind: "page" });
      crawl.seen.add(pageKey(now.url));
      await chrome.tabs.update(tabId, { url: page });
      await sleep(500);
      await waitLoaded(tabId);
      await sleep(1500);
      const fresh = await findTargets();
      targets = [...targets.slice(0, i + 1), ...fresh.slice(i + 1)];
      continue;
    }
    await inPage(tabId, crawlPause);
  }
  if (crawl.videos) {
    const t = tabs.get(tabId);
    if (t?.played || t?.pieces) played = true;
  }

  // 3. what the page's HTML names outright (video files; pictures if asked)
  crawl.step = "Collecting what was found";
  await crawlSave();
  let pictures = [];
  const scans = await inPage(tabId, scanStreams);
  for (const f of scans) {
    for (const s of f.result || []) {
      if (crawl.videos && s.url && !/^audio$/i.test(s.kind)) files.set(s.url, { url: s.url, kind: /HLS|DASH/.test(s.kind) ? "stream" : "video" });
    }
  }
  if (crawl.pictures) {
    const found = (await scanTab(tabId)).items || [];
    pictures = pickItems(found, { kind: "image", min: 300 });
  }
  // wait (briefly) for the playlists to be read, so DRM, live streams and quality levels are sorted out
  for (let w = 0; w < 5000 && crawl.caught.some((i) => i.manifest && !i.inspected); w += 250) await sleep(250);

  // 4. send this page's finds to Grab, each video once for the whole crawl
  const fileList = [...files.values()].filter((f) => f.kind !== "page");
  const pages = [...files.values()].filter((f) => f.kind === "page");
  let items = crawlResults({ caught: crawl.caught, files: fileList, pictures, page, played, videoPageUrl: vp?.url || "" });
  for (const p of pages) if (!items.some((i) => i.url === p.url)) items.push({ url: p.url, kind: "page", name: "" });
  items = items.filter((i) => {
    const k = autoKey(i.url);
    if (crawl.keys.has(k)) return false;
    crawl.keys.add(k);
    return true;
  });
  crawl.found += items.length;
  if (items.length) {
    crawl.step = `Sending ${items.length} to Grab`;
    await crawlSave();
    const p2 = (await findGrab(true)) || port;
    const r = await addMany(p2, { page, title: tab.title || "", items, crawled: true });
    if (r.ok) crawl.sent += r.added || 0;
    else crawl.warn = `Some weren't sent: ${r.error}`;  // keep going: the next page may send fine
  }

  // 5. more pages: video thumbnails always (one level, they're this page's videos), other links when following
  const add = (url, d) => {
    if (!followable(url, crawl.site) || crawl.seen.has(pageKey(url))) return;
    crawl.seen.add(pageKey(url));
    crawl.queue.push({ url, depth: d });
  };
  const nextDepth = entry.depth + 1;
  if (nextDepth <= Math.max(1, crawl.depth)) for (const l of thumbs) add(l, nextDepth);
  if (crawl.follow && nextDepth <= crawl.depth) {
    const links = (await inPage(tabId, crawlLinks, [], [0]))[0]?.result || [];
    for (const l of links) add(l, nextDepth);
  }
  if (!crawl.follow) crawl.maxPages = Math.max(crawl.maxPages, 1 + Math.min(thumbs.size, 200));
  await crawlSave();
}

// handles for the end-to-end test (tests/test_extension_e2e.py), harmless otherwise
globalThis.grabCatcher = { tabs, crawl, crawlStart, crawlStatus, send, quickDownload, hoverDownload, findGrab, shareLogins, stopSharing, maybeConnect, setAuto, autoStatus, flushPending, scanTab, sendMany,
                           resetThrottle: () => { lastAttempt = 0; lastShare = 0; } };

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: "grab-link", title: "Download link with Grab", contexts: ["link", "image"] });
    chrome.contextMenus.create({ id: "grab-media", title: "Download this video with Grab", contexts: ["video", "audio"] });
    chrome.contextMenus.create({ id: "grab-page", title: "Download this page with Grab", contexts: ["page"] });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  await ready;
  const page = info.pageUrl || tab?.url || "";
  let url = info.menuItemId === "grab-page" ? page : (info.srcUrl || info.linkUrl || page);
  if (url.startsWith("blob:") || url.startsWith("data:")) {
    // the player feeds the video in pieces (no real URL): use the best stream we saw, or the page itself
    url = bestStream(tab.id)?.url || page;
  }
  const r = await send({ url, page, title: tab?.title || "" });
  flash(tab.id, r.ok);
});

// One keystroke, same as "Download this page" in the popup (Alt+Shift+G; change it at chrome://extensions/shortcuts)
async function quickDownload(tab) {
  await ready;
  tab ||= (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
  const page = tab?.url || "";
  if (!page.startsWith("http")) return { ok: false, error: "only web pages can be downloaded" };
  const r = await send({ url: page, page, title: tab.title || "" });
  flash(tab.id, r.ok);
  return r;
}
chrome.commands.onCommand.addListener(async (command, tab) => {
  if (command === "download-page") return quickDownload(tab);
  if (command !== "download-hovered") return;
  tab ||= (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
  if (tab) await hoverDownload(tab.id);
});
