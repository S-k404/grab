// Grab Stream Catcher - background service worker.
// Watches each tab's network traffic for media (detect.js decides what counts), remembers what it
// found per tab, shows a count on the toolbar icon, and sends a chosen stream to Grab - or, on sites
// where you turned auto-download on, every video the page plays. It also takes what the pages' own
// "Grab" buttons (overlay.js, reddit.js) and the Alt+Shift+D hotkey ask for.

import { classify, explain, parseHls, parseDash, dashHasDrm, dashIsLive, label, loadsVideo, videoPage, siteOf, autoOn, autoWorthy, autoKey, sniffable, sniffKind, pendingSplit } from "./detect.js";
import { scanPage, scanStreams, mergeScans, pickItems } from "./scan.js";
import { crawlGuard, crawlBestTitle, crawlScroll, crawlTargets, crawlAim, crawlFrameAt, crawlPlay, crawlPause, crawlDismiss, crawlDlMark, crawlDownloads, crawlTap, crawlNext,
         crawlLinks, crawlBiggestVideo, crawlRecord, crawlCaptcha, followable, isFalseTabUrl, pageKey, crawlResults, fileLike, dlPath, dlFolder, crawlSettings, longEnough,
         pageList, parseEvery, dueChecks, retryable } from "./crawl.js";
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

// the stream most likely to be the video you mean: video over audio-only, a playlist over a plain file, then highest quality
function bestStream(tabId) {
  return visible(tabs.get(tabId)).filter((i) => !i.drm)
    .sort((a, b) => (Number(!b.audio) - Number(!a.audio)) || (b.manifest - a.manifest) || ((b.maxHeight || 0) - (a.maxHeight || 0)))[0];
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

// Capture real request headers (Referer from iframes, Origin, Authorization, custom playback tokens) per request
const reqHeadersById = new Map();
const MAX_REQ_HDRS = 400;
function recordReqHeaders(d) {
  if (!d?.requestId || !d.requestHeaders?.length) return;
  const keep = {};
  for (const h of d.requestHeaders) {
    const lk = (h.name || "").toLowerCase();
    if (lk === "referer" || lk === "origin" || lk === "authorization" || lk.startsWith("x-")) {
      if (h.value) keep[h.name] = h.value;
    }
  }
  if (!Object.keys(keep).length) return;
  reqHeadersById.set(d.requestId, keep);
  if (reqHeadersById.size > MAX_REQ_HDRS) {
    const oldest = reqHeadersById.keys().next().value;
    if (oldest !== undefined) reqHeadersById.delete(oldest);
  }
}
try {
  chrome.webRequest.onBeforeSendHeaders.addListener(
    recordReqHeaders,
    { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object", "sub_frame"] },
    ["requestHeaders", "extraHeaders"],
  );
} catch {
  chrome.webRequest.onBeforeSendHeaders.addListener(
    recordReqHeaders,
    { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object", "sub_frame"] },
    ["requestHeaders"],
  );
}

// Temporary session DNR rule so manifest reads/sniffs carry the real Referer/Origin that the player sent
let inspectRuleSeq = 9000;
async function fetchWithHeaders(url, reqHeaders, timeoutMs = 8000) {
  const ref = Object.entries(reqHeaders || {}).find(([k]) => k.toLowerCase() === "referer")?.[1] || "";
  const orig = Object.entries(reqHeaders || {}).find(([k]) => k.toLowerCase() === "origin")?.[1] || "";
  const auth = Object.entries(reqHeaders || {}).find(([k]) => k.toLowerCase() === "authorization")?.[1] || "";
  let ruleId = 0;
  if (ref || orig) {
    try {
      const host = new URL(url).hostname;
      ruleId = ++inspectRuleSeq;
      if (inspectRuleSeq > 9899) inspectRuleSeq = 9000;
      const mods = [];
      if (ref) mods.push({ header: "Referer", operation: "set", value: ref });
      if (orig) mods.push({ header: "Origin", operation: "set", value: orig });
      await chrome.declarativeNetRequest.updateSessionRules({ addRules: [{
        id: ruleId, priority: 1,
        action: { type: "modifyHeaders", requestHeaders: mods },
        condition: { requestDomains: [host], tabIds: [chrome.tabs.TAB_ID_NONE] },
      }] }).catch(() => { ruleId = 0; });
    } catch { ruleId = 0; }
  }
  try {
    const headers = auth ? { Authorization: auth } : undefined;
    return await fetch(url, { credentials: "include", cache: "force-cache", ...(headers ? { headers } : {}), signal: AbortSignal.timeout(timeoutMs) });
  } finally {
    if (ruleId) chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [ruleId] }).catch(() => {});
  }
}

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
  const reqHeaders = reqHeadersById.get(d.requestId) || null;
  reqHeadersById.delete(d.requestId);
  let hit = classify(d);
  if (!hit && sniffable(d)) hit = await sniff(d, reqHeaders);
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
    if (why) noteOther(d.tabId, t, d.url, why, reqHeaders);
    return;
  }
  if (t.items.some((i) => i.url === d.url)) return;
  if (t.items.some((i) => i.variants?.includes(d.url))) return;  // a quality level of a stream we already have
  const item = { url: d.url, kind: hit.kind, manifest: hit.manifest, size: hit.size, audio: hit.audio, direct: !!hit.direct,
                 guessed: !!hit.guessed, time: Date.now(), hidden: false, ...(reqHeaders ? { reqHeaders } : {}) };
  t.items.push(item);
  if (crawl.running && d.tabId === crawl.tabId) crawl.caught.push(item);  // the crawl keeps its own list: pages change under it
  if (t.items.length > MAX_ITEMS) t.items.splice(0, t.items.length - MAX_ITEMS);
  save(d.tabId);
  if (hit.manifest) await inspectManifest(d.tabId, item);
  scheduleAuto(d.tabId);
}

// A response that doesn't say what it is: open it and see if it's an HLS or DASH playlist.
const sniffed = new Map();  // tabId -> how many this page
async function sniff(d, reqHeaders = null) {
  const n = sniffed.get(d.tabId) || 0;
  if (n >= MAX_SNIFFS) return null;
  sniffed.set(d.tabId, n + 1);
  try {
    const r = await fetchWithHeaders(d.url, reqHeaders, 6000);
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
function noteOther(tabId, t, url, why, reqHeaders = null) {
  if (why.why === "piece") {
    t.pieces = (t.pieces || 0) + 1;
    return;
  }
  t.other ||= [];
  if (t.other.some((o) => o.url === url)) return;
  t.other.push({ url, why: why.why, kind: why.kind, size: why.size, direct: !!why.direct, time: Date.now(), ...(reqHeaders ? { reqHeaders } : {}) });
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
    const r = await fetchWithHeaders(item.url, item.reqHeaders, 8000);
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
      item.variantsInfo = [...new Map(
        p.variants.filter((v) => v.height).sort((a, b) => (b.height - a.height) || ((b.bandwidth || 0) - (a.bandwidth || 0)))
          .map((v) => [v.height, { height: v.height, bandwidth: v.bandwidth, codecs: v.codecs || "" }]),
      ).values()];
      for (const other of t.items) if (item.variants.includes(other.url)) other.hidden = true;
      // length of the video: read one quality level's playlist
      try {
        const r = await fetchWithHeaders(item.variants[0], item.reqHeaders, 8000);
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
    const d = parseDash(text, item.url);
    if (d) {
      item.drm = d.drm;
      item.live = d.live;
      if (d.maxHeight) item.maxHeight = d.maxHeight;
      if (d.duration) item.duration = d.duration;
      item.variantsInfo = [...new Map(
        d.variants.filter((v) => v.height).sort((a, b) => (b.height - a.height) || ((b.bandwidth || 0) - (a.bandwidth || 0)))
          .map((v) => [v.height, { height: v.height, bandwidth: v.bandwidth, codecs: v.codecs || "" }]),
      ).values()];
    } else {
      item.drm = dashHasDrm(text);
      item.live = dashIsLive(text);
    }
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
  if (crawl.running && crawl.tabId === tabId) Object.assign(crawl, { stop: true, stopBy: "its tab was closed" });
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
  chrome.storage.local.set({ grabVersion: answers[i].version || "", grabExtension: answers[i].extension || "",
                             grabDownloadsSub: answers[i].downloads_sub ?? "" }).catch(() => {});
  // remember Grab's private key, so even the grab:// fallback (Grab closed) downloads right away
  if (!quiet) {
    fetch(`http://127.0.0.1:${port}/api/ext/hello`, { method: "POST" }).then((h) => h.json())
      .then((j) => j.key && chrome.storage.local.set({ grabKey: j.key })).catch(() => {});
    shareLogins(port).catch(() => {});  // keep Grab's copy of your logins fresh (at most every 10 min)
  }
  flushPending(port).catch(() => {});
  if (answers[i].crawls > 0) pullGrabCrawls(port);  // crawls Grab was asked for (grab crawl …)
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

async function addToGrab(port, { url, page, title, now, auto, direct, once, kind, headers, quality, mode, cookies }) {
  let r;
  try {
    r = await fetch(`http://127.0.0.1:${port}/api/ext/add`, {
      method: "POST", headers: { "Content-Type": "application/json" }, signal: AbortSignal.timeout(30000),
      body: JSON.stringify({
        url, page, title, now: !!now, auto: !!auto, direct: !!direct, once: !!once, kind,
        ...(headers && Object.keys(headers).length ? { headers } : {}),
        ...(quality ? { quality } : {}),
        ...(mode ? { mode } : {}),
        ...(cookies?.length ? { cookies } : {}),
        user_agent: navigator.userAgent,
      }),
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

async function send({ url, page, title, now, direct, once, kind, headers, quality, mode }) {
  const port = await findGrab();
  if (port) {
    await shareLogins(port).catch(() => {});
    // When login sharing is on, attach cookies for the stream/page host so logged-in downloads work on ANY site
    let cookies = null;
    if (await sharingOn()) {
      const hosts = [url, ...(page && page !== url ? [page] : [])];
      cookies = await cookiesFor(hosts).catch(() => null);
    }
    return addToGrab(port, { url, page, title, now, direct, once, kind, headers, quality, mode, cookies });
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
    : visible(t).filter(autoWorthy).map((i) => ({ url: i.url, page: t.page, title: tab.title || t.title || "", direct: i.direct, headers: i.reqHeaders }));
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
    const [safe, headers] = pendingSplit(pick);  // the queue is on disk: tokens wait in memory (session storage) instead
    if (headers) {
      const { autoPendingHdrs = {} } = await chrome.storage.session.get("autoPendingHdrs").catch(() => ({}));
      autoPendingHdrs[pick.url] = headers;
      const urls = Object.keys(autoPendingHdrs);
      if (urls.length > PENDING_MAX) delete autoPendingHdrs[urls[0]];
      await chrome.storage.session.set({ autoPendingHdrs }).catch(() => {});
    }
    autoPending.push({ ...safe, time: Date.now() });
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
    const { autoPendingHdrs = {} } = await chrome.storage.session.get("autoPendingHdrs").catch(() => ({}));
    await chrome.storage.session.remove("autoPendingHdrs").catch(() => {});
    for (const p of fresh) await addToGrab(port, { ...p, ...(autoPendingHdrs[p.url] ? { headers: autoPendingHdrs[p.url] } : {}), auto: true }).catch(() => {});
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
  // detected streams and plain video files the page played that aren't in its HTML (players that fetch() them)
  for (const s of visible(tabs.get(tabId))) {
    if (!s.audio && !s.drm && !items.some((i) => i.url === s.url)) {
      items.push({ url: s.url, kind: s.manifest ? "stream" : "video", w: 0, h: s.maxHeight || 0, name: s.manifest ? `${s.kind}${s.maxHeight ? ` ${s.maxHeight}p` : ""}` : "" });
    }
  }
  return { items };
}

async function sendMany({ page, title, items }) {
  const port = await findGrab();
  if (!port) return { ok: false, error: "Grab isn't running. Open it, then try again." };
  await shareLogins(port).catch(() => {});
  const cookies = (await sharingOn()) ? await cookiesFor([page, ...items.map((i) => i.url)]).catch(() => null) : null;
  return addMany(port, { page, title, items, cookies });
}

async function addMany(port, { page, title, items, crawled = false, cookies = null }) {
  let r;
  try {
    r = await fetch(`http://127.0.0.1:${port}/api/ext/add_many`, {
      method: "POST", headers: { "Content-Type": "application/json" }, signal: AbortSignal.timeout(30000),
      body: JSON.stringify({ page, title, crawled, items: items.map(({ url, kind, name }) => ({ url, kind, name, page })),
                             user_agent: navigator.userAgent, ...(cookies?.length ? { cookies } : {}) }),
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
        var streamHeaders = stream.reqHeaders || null;
      } else if (known || !FEEDS.test(siteOf(page))) {
        url = referer = known || page;  // a page link: no Referer, Grab reads the site itself
      } else {
        return { ok: false, error: "Open the post first, then press Grab" };
      }
    }
  }
  const r = await send({ url, page: referer, title, direct, once: true, kind: item.kind === "image" ? "image" : undefined, headers: typeof streamHeaders !== "undefined" ? streamHeaders : undefined });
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
    if (msg.type === "crawlResume") return crawlStart({ tabId: msg.tabId, resume: true });
    if (msg.type === "crawlStop") { if (crawl.running) Object.assign(crawl, { stop: true, stopBy: "you" }); return { ok: true }; }
    if (msg.type === "crawlForget") { await chrome.storage.local.remove("crawlResume"); return { ok: true }; }
    if (msg.type === "crawlStatus") return crawlStatus();
    if (msg.type === "crawlSendReview") return crawlSendReview(msg);
    if (msg.type === "crawlDiscard") { await chrome.storage.local.remove("crawlReview"); return { ok: true }; }
    if (msg.type === "recordTab") return recordTab(msg.tabId);
    if (msg.type === "recordStop") { for (const r of recordings.values()) r.stop = true; return { ok: true }; }
    if (msg.type === "recChunk") return recChunk(msg);
    if (/^(line|check|autoPrefs|doneForget)/.test(msg.type || "")) return (await lineHandle(msg)) ?? {};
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
// "Crawl" in the popup (or right-click → Crawl this page, or Alt+Shift+C): in the tab you started it from, scroll
// the page so it loads everything, click every video (twice when the first click only shows the player), press
// the site's own Download button for it when it has one, and download what that and the player load the way the
// browser does: plain files with the browser's own downloads, streams (which come in pieces) through Grab with
// the browser's cookies. With "next pages" / "follow links" it goes on to the list's next pages and the pages
// this one links to on the same site. It never clicks links to other pages: video thumbnails that link to their
// own page are visited as pages instead. Stop it from the popup, with Alt+Shift+C, or by closing the tab; it
// can be resumed later where it stopped.

const crawl = { running: false, tabId: -1, caught: [] };
const CLICK_WAIT = 4000;       // after a click: how long to wait for the video's link to load
const MAX_TARGETS = 80;        // things clicked per pass
const MAX_PAGE_TARGETS = 1000; // things clicked on one page, "to the very end" included
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const STATUS_KEYS = ["running", "tabId", "windowId", "site", "start", "current", "step", "pages", "found", "sent", "clicked", "downloads", "failed",
                     "buttons", "recorded", "skipped", "reviewed", "real", "error", "warn", "began", "ended", "maxPages", "review", "old", "job", "stopBy", "popupsBlocked"];
async function crawlSave() {
  const status = Object.fromEntries(STATUS_KEYS.map((k) => [k, crawl[k]]));
  await chrome.storage.session.set({ crawl: { ...status, queued: crawl.queue?.length || 0 } }).catch(() => {});
}

async function crawlStatus() {
  const { crawl: c } = await chrome.storage.session.get("crawl");
  const { crawlResume: r, crawlReview: rv } = await chrome.storage.local.get(["crawlResume", "crawlReview"]);
  return { ...(c || { running: false }), resumable: !c?.running && r?.queue?.length ? { pages: r.queue.length, site: r.site, start: r.start } : null,
           reviewing: rv?.items?.length || 0 };
}

// a worker restart ends a crawl (its state was in memory): say so, and keep it resumable
const crawlReady = chrome.storage.session.get("crawl").then(({ crawl: c }) => {
  if (c?.running) return chrome.storage.session.set({ crawl: { ...c, running: false, step: `Stopped (at “${c.step}”): the browser paused the extension. Press Resume to go on` } });
}).catch(() => {});

// so it can be resumed where it stopped (after a stop, a browser restart, a closed tab)
async function crawlKeep(current) {
  if (!crawl.opts) return;
  await chrome.storage.local.set({ crawlResume: {
    opts: crawl.opts, site: crawl.site, start: crawl.start, began: crawl.began, windowId: crawl.windowId || 0, job: crawl.job || null,
    queue: current ? [current, ...crawl.queue] : crawl.queue, seen: [...crawl.seen].slice(-20000), keys: [...crawl.keys].slice(-20000),
    stats: { pages: crawl.pages - (current ? 1 : 0), found: crawl.found, sent: crawl.sent, clicked: crawl.clicked, downloads: crawl.downloads,
             failed: crawl.failed, buttons: crawl.buttons, recorded: crawl.recorded, skipped: crawl.skipped, old: crawl.old },
  } }).catch(() => {});
}

// what each page gave, for the report (report.html)
async function crawlLogSave() {
  await chrome.storage.local.set({ crawlLog: { site: crawl.site, start: crawl.start, began: crawl.began, ended: crawl.ended, step: crawl.step,
                                               pages: crawl.log.slice(-1000) } }).catch(() => {});
}
function logFor(page) {
  return crawl.log?.findLast?.((l) => l.url === page) || crawl.log?.[crawl.log.length - 1];
}

function inPage(tabId, func, args = [], frameIds, timeoutMs = 15000) {
  const target = frameIds ? { tabId, frameIds } : { tabId, allFrames: true };
  // Never let a frozen iframe, dialog, or stuck page hang a crawl step forever
  return Promise.race([
    chrome.scripting.executeScript({ target, func, args }).catch(() => []),
    sleep(timeoutMs).then(() => []),
  ]);
}
const first = async (p) => (await p)[0]?.result;

async function refocusCrawl() {
  if (!crawl.running || crawl.tabId < 0) return;
  await chrome.tabs.update(crawl.tabId, { active: true }).catch(() => {});
  const winId = crawl.tabWindowId || crawl.windowId;
  if (winId) await chrome.windows.update(winId, { focused: true }).catch(() => {});
}

async function waitLoaded(tabId, ms = 20000) {
  const end = Date.now() + ms;
  while (Date.now() < end && !crawl.stop) {
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab) throw new Error("The crawl's tab was closed");
    if (tab.status === "complete") return tab;
    await sleep(300);
  }
  return chrome.tabs.get(tabId);
}

async function goTo(tabId, url) {
  await chrome.tabs.update(tabId, { url });
  await sleep(500);
  const tab = await waitLoaded(tabId);
  await sleep(1500);  // players set themselves up after the page loads
  return tab;
}

/** Recover quickly when a click/button hijacked the crawl tab onto an off-site ad or false page. */
async function recoverToPage(tabId, page) {
  await chrome.tabs.goBack(tabId).catch(() => {});
  await sleep(700);
  const now = await chrome.tabs.get(tabId).catch(() => null);
  if (!now || pageKey(now.url) !== pageKey(page)) {
    return goTo(tabId, page);
  }
  await waitLoaded(tabId, 10000).catch(() => {});
  await sleep(500);
  return now;
}

// ---- real clicks: the browser's own input, through the debugger (Brave shows a bar while it's on)

const dbg = { tabId: -1, on: false };
async function dbgOn(tabId) {
  if (dbg.on && dbg.tabId === tabId) return true;
  await dbgOff();
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
  } catch (e) {
    crawl.warn = /another debugger|already attached/i.test(String(e)) ? "Real clicks off: close the developer tools on that tab." : "Real clicks off: using page clicks.";
    return false;
  }
  Object.assign(dbg, { tabId, on: true });
  // Auto-dismiss alert/confirm/prompt/beforeunload dialogs so a site can never freeze the crawl
  await chrome.debugger.sendCommand({ tabId }, "Page.enable").catch(() => {});
  // the page behaves as if its window has focus, also while you use another window
  await chrome.debugger.sendCommand({ tabId }, "Emulation.setFocusEmulationEnabled", { enabled: true }).catch(() => {});
  return true;
}
async function dbgOff() {
  if (!dbg.on) return;
  dbg.on = false;
  await chrome.debugger.detach({ tabId: dbg.tabId }).catch(() => {});
}
chrome.debugger.onEvent.addListener((source, method, params) => {
  if (!dbg.on || source.tabId !== dbg.tabId) return;
  if (method === "Page.javascriptDialogOpening") {
    const accept = params?.type === "beforeunload" || params?.type === "confirm";
    chrome.debugger.sendCommand({ tabId: dbg.tabId }, "Page.handleJavaScriptDialog", { accept }).catch(() => {});
  }
});
chrome.debugger.onDetach.addListener((source, reason) => {
  if (source.tabId !== dbg.tabId) return;
  dbg.on = false;
  if (crawl.running && reason === "canceled_by_user") { crawl.real = false; crawl.warn = "Real clicks off (the debugging bar was closed): using page clicks."; }
});
async function realClick(x, y) {
  const send = (p) => chrome.debugger.sendCommand({ tabId: dbg.tabId }, "Input.dispatchMouseEvent", p);
  await send({ type: "mouseMoved", x, y });
  await send({ type: "mousePressed", x, y, button: "left", buttons: 1, clickCount: 1 });
  await sleep(40);
  await send({ type: "mouseReleased", x, y, button: "left", buttons: 0, clickCount: 1 });
}

/** Click a marked thing: a real click where it is when possible, else nothing (the caller makes a page click). */
async function press(tabId, frameId, id, attr, allowLink) {
  const aim = (await first(inPage(tabId, crawlAim, [id, attr, allowLink], [frameId]))) || { gone: true };
  if (aim.gone || aim.link || !dbg.on || aim.overLink || aim.x < 0) return { ...aim, real: false };
  let off = { x: 0, y: 0 };
  if (!aim.top) {
    if (!aim.child) return { ...aim, real: false };  // a frame inside a frame: can't tell where it is
    off = await first(inPage(tabId, crawlFrameAt, [aim.href], [0]));
    if (!off) return { ...aim, real: false };
  }
  try {
    await realClick(aim.x + off.x, aim.y + off.y);
    return { ...aim, real: true };
  } catch {
    dbg.on = false;
    return { ...aim, real: false };
  }
}

/** Click a video target (real or page click), play it muted, and say what it plays. */
async function playTarget(tabId, t) {
  crawl.clickingUntil = Date.now() + 5000;
  const a = await press(tabId, t.frameId, t.id, "data-grab-crawl", false);
  if (a.gone || a.link) return a;
  const r = (await first(inPage(tabId, crawlPlay, [t.id, a.x ?? -1, a.y ?? -1, !a.real], [t.frameId]))) || {};
  return { ...r, real: a.real };
}

// ---- downloads through the browser itself: its cookies, its connection, the page as referrer

const dlInfo = new Map();      // downloadId -> {url, page, title, folder, ruleId, fallback, site}
const dlPending = new Map();   // url -> {page, title, folder}: our own downloads, until the browser gives them an id
const dlWatch = { open: 0, started: 0, known: 0 };  // known: of those, ones an earlier crawl had (stopped)  // a site's download button was just pressed: the next download is from it
let dlRule = 7000;

async function crawlFolder() {
  const { grabDownloadsSub = "" } = await chrome.storage.local.get("grabDownloadsSub");
  return dlFolder(grabDownloadsSub, crawl.site || "crawl");
}

/**
 * Is this link a file the browser can download? Asks for its first bytes, as the browser (its cookies, the page as
 * Referer). "" if it looks fine (or can't tell), else why not. Done before every download the crawl starts itself:
 * a few failed downloads in a row crash the extension's service worker in Chromium browsers.
 */
async function probe(url) {
  try {
    const r = await fetch(url, { headers: { Range: "bytes=0-4095" }, credentials: "include", cache: "no-store", signal: AbortSignal.timeout(15000) });
    const type = (r.headers.get("content-type") || "").toLowerCase();
    const total = Number((r.headers.get("content-range") || "").split("/")[1] ?? NaN);
    let first = new Uint8Array();
    if (r.body) {
      const reader = r.body.getReader();
      first = (await reader.read()).value || first;
      reader.cancel().catch(() => {});
    }
    if (!r.ok) return `the site refused it (HTTP ${r.status})`;
    if (total === 0 || !first.length) return "the site sent an empty file";
    if (/^(text\/html|application\/json|application\/xhtml)/.test(type)) return "the site sent a web page instead of the file";
    return "";
  } catch {
    return "";  // can't tell from here (a timeout, a CORS-only server): let the browser try
  }
}

/** Download a file with the browser's own downloads, as the page would (its cookies, the page as Referer). */
async function browserDownload(url, { page = "", title = "", folder = "", fallback = true, tries = 0 } = {}) {
  let host;
  try { host = new URL(url).hostname; } catch { return { ok: false, error: "not a link" }; }
  if (crawl.dlUrls?.has(url) && !tries) return { ok: true, duplicate: true };
  await downloadSlot();
  const ruleId = ++dlRule;
  if (page) {
    await chrome.declarativeNetRequest.updateSessionRules({ addRules: [{
      id: ruleId, priority: 1,
      action: { type: "modifyHeaders", requestHeaders: [{ header: "Referer", operation: "set", value: page }] },
      condition: { requestDomains: [host], tabIds: [chrome.tabs.TAB_ID_NONE] },
    }] }).catch(() => {});
  }
  const bad = await probe(url);
  if (bad) {
    chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [ruleId] }).catch(() => {});
    return { ok: false, error: bad, refused: /refused/.test(bad) };
  }
  crawl.dlUrls?.add(url);
  dlPending.set(url, { page, title, folder });
  try {
    const id = await chrome.downloads.download({ url, conflictAction: "uniquify", saveAs: false });
    dlInfo.set(id, { url, page, title, folder, ruleId, fallback, mine: true, tries });
    return { ok: true, id };
  } catch (e) {
    dlPending.delete(url);
    chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [ruleId] }).catch(() => {});
    return { ok: false, error: String(e?.message || e) };
  }
}

chrome.downloads.onCreated.addListener((item) => {
  if (dlInfo.has(item.id) || item.byExtensionId === chrome.runtime.id) return;
  // a download right after the crawl pressed a site's Download button is that video
  if (crawl.running && dlWatch.open && Date.now() - dlWatch.open < 20000) {
    dlWatch.started++;
    for (const u of [item.url, item.finalUrl]) if (u) crawl.dlUrls?.add(u);  // the page loading it isn't a new find
    // "only new videos": one an earlier crawl downloaded is stopped before it saves anything
    if (crawl.onlyNew && [item.url, item.finalUrl].some((u) => u && crawl.doneKeys?.has(autoKey(u)))) {
      crawl.old = (crawl.old || 0) + 1;
      dlWatch.known++;
      const log = logFor(crawl.current);
      if (log) log.old = (log.old || 0) + 1;
      chrome.downloads.cancel(item.id).then(() => chrome.downloads.erase({ id: item.id })).catch(() => {});
      return;
    }
    dlInfo.set(item.id, { url: item.url, page: crawl.current, title: crawl.title || "", folder: crawl.folder, site: true });
  }
});

function nameDownload(item, suggest) {
  const info = dlInfo.get(item.id) || dlPending.get(item.url) || dlPending.get(item.finalUrl);
  if (!info?.folder) return suggest();
  dlPending.delete(item.url);
  suggest({ filename: dlPath(info.folder, item.filename, info.title, item.mime), conflictAction: "uniquify" });
}
chrome.downloads.onDeterminingFilename.addListener(nameDownload);

chrome.downloads.onChanged.addListener(async (d) => {
  const info = dlInfo.get(d.id);
  const state = d.state?.current;
  if (!info || (state !== "complete" && state !== "interrupted")) return;
  const [item] = await chrome.downloads.search({ id: d.id }).catch(() => []);
  // the connection or the server failed: try again a little later (twice at most), from where it stopped if it can
  const error = item?.error || d.error?.current || "";
  if (state === "interrupted" && retryable(error) && (info.tries || 0) < 2 && (await autoPrefs()).retry) {
    info.tries = (info.tries || 0) + 1;
    if (crawl.running) crawl.retried = (crawl.retried || 0) + 1;
    await sleep(3000 * info.tries);
    if (item?.canResume && await chrome.downloads.resume(d.id).then(() => true, () => false)) return;  // same download, same entry
    dlInfo.delete(d.id);
    if (info.ruleId) chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [info.ruleId] }).catch(() => {});
    chrome.downloads.erase({ id: d.id }).catch(() => {});
    const again = await browserDownload(item?.finalUrl || info.url, { page: info.page, title: info.title, folder: info.folder,
                                                                    fallback: info.fallback ?? true, tries: info.tries });
    if (again.ok) return;
    if (crawl.running || crawl.ended) { noteFailed(info.page, info.url, `the download failed (${again.error})`); crawlLogSave(); crawlSave(); }
    return;
  }
  dlInfo.delete(d.id);
  if (info.ruleId) chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [info.ruleId] }).catch(() => {});
  let why = "";
  if (state === "interrupted") why = `the download failed (${String(item?.error || d.error?.current || "error").toLowerCase().replace(/_/g, " ")})`;
  else if (item && !item.fileSize && !item.bytesReceived) why = "the site sent an empty file";
  else if (item && /^(text\/html|application\/json|text\/plain)/.test(item.mime || "") && (item.fileSize || 0) < 2 << 20) why = "the site sent a web page instead of the file";
  if (!why) {  // saved: a later crawl with "only new videos" leaves it alone
    markDone([info.url, item?.url, item?.finalUrl]);
    return;
  }
  if (state === "complete" && item) chrome.downloads.removeFile(d.id).catch(() => {});  // don't leave an empty "video.mp4"
  if (crawl.running || crawl.ended) {
    crawl.failed = (crawl.failed || 0) + 1;
    const log = logFor(info.page);
    if (log) (log.failed ||= []).push({ url: info.url, why });
    crawlLogSave();
    crawlSave();
  }
  // If a site Download button produced an empty/HTML/failed file, automatically fall back to the real captured streams
  // so the title still gets downloaded at all costs.
  if (info.site && info.fallbackItems?.length) {
    const port = await findGrab(true);
    if (port) {
      const items = info.fallbackItems;
      await addMany(port, { page: info.page, title: info.title, items, crawled: true,
                            cookies: await cookiesFor(items.filter((i) => i.kind !== "page").map((i) => i.url)) });
    }
  }
  // our own download of a file the player loaded: Grab gets a go at it, with the browser's cookies
  if (info.mine && info.fallback && !/web page/.test(why)) {
    const port = await findGrab(true);
    if (port) await addMany(port, { page: info.page, title: info.title, items: [{ url: info.url, kind: "video", name: info.title }], crawled: true,
                                    cookies: await cookiesFor([info.url]) });
  }
});

function noteFailed(page, url, why) {
  crawl.failed = (crawl.failed || 0) + 1;
  const log = logFor(page);
  if (log) (log.failed ||= []).push({ url, why });
}

/** The browser's cookies for these links' hosts (only those), so Grab fetches them the way the browser did. */
async function cookiesFor(urls) {
  const out = new Map();
  const seenHosts = new Set();
  for (const u of urls) {
    let host;
    try { host = new URL(u).host; } catch { continue; }
    if (seenHosts.has(host)) continue;
    seenHosts.add(host);
    for (const c of await chrome.cookies.getAll({ url: u }).catch(() => [])) out.set(`${c.domain}|${c.path}|${c.name}`, c);
    if (out.size > 1500) break;
  }
  return [...out.values()];
}

// Tabs & popup windows opened during a crawl (ad popunders, false tabs, or a legitimate download in a new tab):
// immediately re-focus the crawl tab/window, kill false/ad tabs fast so the crawl never stalls, and only keep real
// download files or same-site download pages.
const popups = [];
async function handleNewCrawlTab(tab) {
  if (!crawl.running || tab.id === crawl.tabId) return;
  const clicking = Date.now() < (crawl.clickingUntil || 0);
  const fromCrawlTab = tab.openerTabId === crawl.tabId;
  const sameWinDuringClick = clicking && crawl.tabWindowId && tab.windowId === crawl.tabWindowId;
  const newWinDuringClick = clicking && crawl.tabWindowId && tab.windowId !== crawl.tabWindowId && (tab.openerTabId == null || tab.openerTabId === crawl.tabId);
  if (!fromCrawlTab && !sameWinDuringClick && !newWinDuringClick) return;

  // Immediately pull focus back so the crawl tab never goes into background throttling
  refocusCrawl();

  let url = "";
  const initial = tab.pendingUrl || tab.url || "";
  if (initial && !/^(about:blank|chrome:|brave:|edge:)/.test(initial)) url = initial;
  // Wait briefly (at most 1.5s, not 6s) for a blank redirect tab to reveal whether it's a real file or a false ad tab
  for (let i = 0; i < 6 && !url; i++) {
    await sleep(250);
    const t = await chrome.tabs.get(tab.id).catch(() => null);
    if (!t) return;
    const u = t.pendingUrl || t.url || "";
    if (u && !/^(about:blank|chrome:|brave:|edge:)/.test(u)) url = u;
  }
  chrome.tabs.remove(tab.id).catch(() => {});
  refocusCrawl();
  if (!crawl.running) return;
  if (!url || isFalseTabUrl(url, crawl.site)) {
    crawl.popupsBlocked = (crawl.popupsBlocked || 0) + 1;
    crawl.lastFalseTabAt = Date.now();
    return;
  }
  popups.push({ url, time: Date.now() });
}
chrome.tabs.onCreated.addListener((tab) => { handleNewCrawlTab(tab).catch(() => {}); });
chrome.windows.onCreated.addListener(async (win) => {
  if (!crawl.running || win.id === crawl.windowId || win.id === crawl.tabWindowId) return;
  if (win.type !== "popup" || Date.now() >= (crawl.clickingUntil || 0)) return;
  refocusCrawl();
  await sleep(300);
  const full = await chrome.windows.get(win.id, { populate: true }).catch(() => null);
  if (!full?.tabs?.length) return;
  const urls = full.tabs.map((t) => t.pendingUrl || t.url || "").filter((u) => u && !/^(about:blank|chrome:|brave:|edge:)/.test(u));
  const good = urls.find((u) => !isFalseTabUrl(u, crawl.site));
  chrome.windows.remove(win.id).catch(() => {});
  refocusCrawl();
  if (good) popups.push({ url: good, time: Date.now() });
  else {
    crawl.popupsBlocked = (crawl.popupsBlocked || 0) + 1;
    crawl.lastFalseTabAt = Date.now();
  }
});

// ---- the site's own Download button

/**
 * Press the site's download button for one video (t), or for the whole page (t null), and see that a download
 * starts. Follows a menu of qualities (a second round of buttons), a download page (the button leads to a page
 * with the real one), and a new tab. Never gets trapped on off-site ad redirects. Returns {done, moved, dlIds}.
 */
async function siteButton(tabId, page, t, fallbackItems = []) {
  let moved = false;
  for (let round = 0; round < 3 && !crawl.stop; round++) {
    await inPage(tabId, crawlGuard);
    const frames = await inPage(tabId, crawlDownloads, [t?.id || "", !t || (round > 0 && moved)]);
    const list = frames.flatMap((f) => (f.result || []).map((c) => ({ ...c, frameId: f.frameId })))
      .sort((a, b) => ({ near: 0, new: 1, page: 2 }[a.how] - { near: 0, new: 1, page: 2 }[b.how]) || (b.file - a.file) || (b.quality - a.quality));
    const c = list[0];
    if (!c) break;
    crawl.step = `Pressing the site's “${c.label || "Download"}” button`;
    await crawlSave();
    if (c.file && c.href) {  // a link straight to the file: the browser downloads it (no click needed)
      const r = await browserDownload(c.href, { page, title: crawl.title, folder: crawl.folder });
      await inPage(tabId, crawlAim, [c.dl, "data-grab-dl", true], [c.frameId]);  // marks it done
      if (r.ok) { if (!r.duplicate) crawl.downloads++; return { done: true, moved }; }
      noteFailed(page, c.href, r.error);
      continue;
    }
    await downloadSlot();
    const startedBefore = dlWatch.started, knownBefore = dlWatch.known, popsBefore = popups.length, falseBefore = crawl.popupsBlocked || 0;
    dlWatch.open = Date.now();
    crawl.clickingUntil = Date.now() + 6500;
    const p = await press(tabId, c.frameId, c.dl, "data-grab-dl", true);
    if (p.gone) continue;
    if (!p.real) await inPage(tabId, crawlTap, [c.dl], [c.frameId]);
    // what happens: a download, a new tab, an ad popup, the tab going to another page, or more buttons (a menu)
    let now = null;
    for (let w = 0; w < 6000 && !crawl.stop; w += 250) {
      await sleep(250);
      if (dlWatch.started > startedBefore) {
        // Attach fallback streams to the site-button download so if it yields empty/HTML, Grab rescues the video
        if (fallbackItems.length) {
          for (const info of dlInfo.values()) if (info.site && !info.fallbackItems) info.fallbackItems = fallbackItems;
        }
        if (dlWatch.known === knownBefore) crawl.downloads++;
        return { done: true, moved };
      }
      if (popups.length > popsBefore) break;
      if ((crawl.popupsBlocked || 0) > falseBefore && w >= 750) break;  // click only popped a false ad tab: move on fast
      now = await chrome.tabs.get(tabId).catch(() => null);
      if (now && pageKey(now.url) !== pageKey(page) && w > 750) break;
    }
    for (const pop of popups.slice(popsBefore)) {
      if (fileLike(pop.url)) {
        const r = await browserDownload(pop.url, { page, title: crawl.title, folder: crawl.folder });
        if (r.ok) { crawl.downloads++; return { done: true, moved }; }
        noteFailed(page, pop.url, r.error);
      } else if (followable(pop.url, crawl.site)) {  // a download page in a new tab: look at it here
        await goTo(tabId, pop.url);
        moved = true;
        now = await chrome.tabs.get(tabId).catch(() => null);
        break;
      }
    }
    now ||= await chrome.tabs.get(tabId).catch(() => null);
    if (now && pageKey(now.url) !== pageKey(page)) {
      if (fileLike(now.url)) {  // the button opened the file itself in the tab
        moved = true;
        const r = await browserDownload(now.url, { page, title: crawl.title, folder: crawl.folder });
        await goTo(tabId, page);
        if (r.ok) { crawl.downloads++; return { done: true, moved }; }
        noteFailed(page, now.url, r.error);
        return { done: false, moved };
      }
      // Off-site ad/scam redirect: NEVER wait 12s or press buttons on an ad site! Immediately bounce back.
      if (!followable(now.url, crawl.site)) {
        crawl.popupsBlocked = (crawl.popupsBlocked || 0) + 1;
        await recoverToPage(tabId, page);
        moved = true;
        continue;
      }
      moved = true;
      // a same-site download page (often with a countdown): wait for its button, then go round again on it
      await waitLoaded(tabId, 15000).catch(() => {});
      for (let w = 0; w < 10000 && !crawl.stop; w += 1000) {
        const found = (await inPage(tabId, crawlDownloads, ["", true])).some((f) => f.result?.length);
        if (found) break;
        await sleep(1000);
      }
      page = (await chrome.tabs.get(tabId).catch(() => ({ url: page }))).url;
      t = null;
      continue;
    }
  }
  return { done: false, moved };
}

// ---- recording a video that has no link (the page feeds it in pieces it makes itself)

const recordings = new Map();  // rid -> {page, name, port}
async function recordVideo(tabId, frameId, id, page, name, maxSeconds) {
  const port = await findGrab(true);
  if (!port) return { ok: false, error: "Grab isn't running" };
  const rid = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
  recordings.set(rid, { page, name, port });
  try {
    return (await first(inPage(tabId, crawlRecord, [id, maxSeconds, rid], [frameId]))) || { ok: false, error: "The page didn't record" };
  } finally {
    recordings.delete(rid);
  }
}
async function recChunk(msg) {
  const rec = recordings.get(msg.rid);
  if (!rec) return { ok: false, error: "Recording stopped" };
  const bytes = msg.data ? Uint8Array.from(atob(msg.data), (c) => c.charCodeAt(0)) : new Uint8Array();
  const q = new URLSearchParams({ id: msg.rid, seq: String(msg.seq), name: rec.name || "video", page: rec.page || "", end: msg.end ? "1" : "0" });
  try {
    const r = await fetch(`http://127.0.0.1:${rec.port}/api/ext/record?${q}`, { method: "POST", headers: { "Content-Type": "application/octet-stream" },
                                                                              body: bytes, signal: AbortSignal.timeout(60000) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.ok === false) return { ok: false, error: r.ok ? j.error || "Nothing was recorded" : friendly(r.status, j.error) };
    if (msg.end && j.saved) rec.saved = j.saved;
    return { ok: true, stop: rec.stop || (crawl.running && crawl.stop) };
  } catch (e) {
    return { ok: false, error: friendly(0, e?.message || e) };
  }
}

/** "Record this video" in the popup: the biggest video on the page, from the start, until it ends (an hour at most). */
async function recordTab(tabId) {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab || !/^https?:/.test(tab.url || "")) return { ok: false, error: "Open a web page first" };
  const frames = await inPage(tabId, crawlBiggestVideo);
  const best = frames.filter((f) => f.result).sort((a, b) => (b.result.playing - a.result.playing) || (b.result.w * b.result.h - a.result.w * a.result.h))[0];
  if (!best) return { ok: false, error: "No video on this page (start playing it first)" };
  chrome.storage.session.set({ recording: { tabId, began: Date.now(), page: tab.url } }).catch(() => {});
  const r = await recordVideo(tabId, best.frameId, best.result.id, tab.url, tab.title || "", 3600);
  chrome.storage.session.set({ recording: { tabId, ended: Date.now(), ...r } }).catch(() => {});
  return r;
}

// ---- starting, stopping, resuming

/**
 * Start a crawl: in the tab msg.tabId (or a window of its own), or at msg.url in a window of its own (the
 * automation line, msg.job), or go on with the one that was stopped (msg.resume).
 */
const CLOSED = /tab was closed/;
let ending = false;  // a crawl has stopped but what comes after it (its note in the line, the next one) isn't done yet
async function crawlStart(msg = {}) {
  await crawlReady;
  if (crawl.running) return { ok: false, error: "A crawl is already running" };
  let tab = msg.tabId != null ? await chrome.tabs.get(msg.tabId).catch(() => null) : null;
  const port = await findGrab(true);
  const { crawlOptions = {}, crawlResume } = await chrome.storage.local.get(["crawlOptions", "crawlResume"]);
  const resume = msg.resume ? crawlResume : null;
  if (msg.resume && !resume?.queue?.length) return { ok: false, error: "Nothing to resume" };
  const opts = crawlSettings(crawlOptions, resume?.opts, msg.resume ? {} : msg.job ? msg.job.opts : msg);
  const job = msg.job || resume?.job || null;
  if (job) Object.assign(opts, { window: true, review: false });  // the line runs in a window of its own, and downloads
  const from = msg.url || (resume ? resume.start : tab?.url) || "";  // the page you started it on
  if (!/^https?:/i.test(from) || (!tab && !msg.url && !resume)) return { ok: false, error: "Open a web page first" };
  if (!port && !(opts.browser && opts.review === false)) return { ok: false, error: "Grab isn't running. Open it, then try again." };
  if (!msg.resume && !job) await chrome.storage.local.set({ crawlOptions: opts });
  if (msg.resume && job) await chrome.storage.local.set({ linePaused: false });  // resuming the line's crawl carries the line on too
  let windowId = 0;
  if (opts.window || !tab || !/^https?:/i.test(tab.url || "")) {  // a window of its own, so you can keep using yours (keep it visible: hidden pages don't play)
    // resuming: the window it had, if it's still open
    const old = resume?.windowId && await chrome.windows.get(resume.windowId, { populate: true }).catch(() => null);
    const w = old?.tabs?.length ? old : await chrome.windows.create({ url: resume?.queue?.[0]?.url || from, focused: true, width: 1100, height: 800 });
    windowId = w.id;
    if (old) chrome.windows.update(w.id, { focused: true }).catch(() => {});
    tab = await waitLoaded(w.tabs[0].id).catch(() => w.tabs[0]);
  }
  const site = resume?.site || siteOf(from);
  const stats = resume?.stats || {};
  Object.assign(crawl, {
    running: true, stop: false, stopBy: "", tabId: tab.id, windowId, tabWindowId: tab.windowId || windowId || 0,
    clickingUntil: 0, popupsBlocked: 0, lastFalseTabAt: 0, needsReload: !!resume,
    opts, start: resume?.start || from, site, ...opts,
    depth: opts.follow ? opts.depth : 0, maxPages: opts.follow || opts.next ? opts.maxPages : 1,
    queue: resume ? resume.queue : [{ url: from, depth: 0 }], seen: new Set(resume ? resume.seen : [pageKey(from)]),
    keys: new Set(resume?.keys || []), caught: [], log: resume ? (await chrome.storage.local.get("crawlLog")).crawlLog?.pages || [] : [],
    pages: stats.pages || 0, found: stats.found || 0, sent: stats.sent || 0, clicked: stats.clicked || 0, downloads: stats.downloads || 0,
    failed: stats.failed || 0, buttons: stats.buttons || 0, recorded: stats.recorded || 0, skipped: stats.skipped || 0, reviewed: 0,
    current: from, step: resume ? "Resuming" : "Starting", error: "", warn: "", began: resume?.began || Date.now(), ended: 0, title: "",
    folder: "", real: false, useButtons: opts.buttons, dlUrls: new Set(), job, old: stats.old || 0, retried: 0,
    doneKeys: opts.onlyNew ? await doneKeys() : null,
  });
  if (resume) crawl.maxPages = Math.max(crawl.maxPages, crawl.pages + 1);
  crawl.folder = await crawlFolder();
  if (!resume && opts.review) await chrome.storage.local.set({ crawlReview: { began: crawl.began, site, items: [] } });
  if (opts.real) crawl.real = await dbgOn(tab.id);
  await crawlSave();
  ending = true;
  crawlRun(port).catch((e) => { crawl.error = String(e?.message || e); }).finally(async () => {
    crawl.running = false;
    crawl.ended = Date.now();
    crawl.step = crawl.error ? `Stopped: ${crawl.error}` : crawl.stop ? (crawl.stopBy === "you" || !crawl.stopBy ? "Stopped" : `Stopped: ${crawl.stopBy}`) : "Done";
    await dbgOff();
    // resumable when you stopped it (or closed its window); a crawl of the line that failed is noted, and the line goes on
    if (crawl.stop || (crawl.error && (!crawl.job || CLOSED.test(crawl.error)))) await crawlKeep(null);
    else await chrome.storage.local.remove("crawlResume");
    await crawlLogSave();
    await crawlSave();
    badge(crawl.tabId);
    if (crawl.windowId && !crawl.stop && !crawl.error) chrome.windows.remove(crawl.windowId).catch(() => {});
    await crawlEnded().catch(() => {});
    ending = false;
  });
  return { ok: true };
}

async function crawlRun(port) {
  while (crawl.queue.length && !crawl.stop && crawl.pages < crawl.maxPages) {
    const entry = crawl.queue.shift();
    crawl.pages++;
    await crawlKeep(entry);
    let finished;
    try {
      finished = await crawlPage(entry, port);
    } catch (e) {
      crawl.queue.unshift(entry);
      crawl.pages--;
      throw e;
    }
    if (!finished) {  // stopped half way: that page comes first next time
      crawl.queue.unshift(entry);
      crawl.pages--;
    }
    await crawlKeep(null);
    await crawlLogSave();
  }
}

const CAPTCHA_WAIT = 5 * 60 * 1000;  // how long a crawl waits for you to solve one before it goes on with the next page

/** A captcha instead of the page: only you can solve it, in the crawl's window. true: the real page is there. */
async function captchaSolved(tabId) {
  const wall = () => first(inPage(tabId, crawlCaptcha, [], [0])).catch(() => false);
  if (!(await wall())) return true;
  await sleep(4000);  // some checks pass by themselves
  if (!(await wall())) return true;
  const real = crawl.real;
  await dbgOff();  // (it is switched on again below)
  crawl.step = "This site wants a captcha: solve it in the crawl's window, then the crawl goes on";
  await crawlSave();
  await refocusCrawl();
  notify("The crawl needs you", "The site asks to prove you're human. Solve it in the crawl's window and the crawl goes on.");
  const end = Date.now() + (crawl.captchaWait || CAPTCHA_WAIT);
  let ok = false;
  while (!ok && Date.now() < end && !crawl.stop) {
    await sleep(1500);
    if (!(await chrome.tabs.get(tabId).catch(() => null))) throw new Error("The crawl's tab was closed");
    ok = !(await wall());
  }
  if (ok) await waitLoaded(tabId);
  if (real && !crawl.stop) crawl.real = await dbgOn(tabId);
  return ok;
}

async function crawlPage(entry, port) {
  const tabId = crawl.tabId;
  crawl.current = entry.url;
  crawl.step = "Opening the page";
  await crawlSave();
  let tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab) throw new Error("The crawl's tab was closed");
  if (pageKey(tab.url) !== pageKey(entry.url) || crawl.needsReload) {
    crawl.needsReload = false;
    tab = await goTo(tabId, entry.url);
  } else { tab = await waitLoaded(tabId); await sleep(1500); }
  if (!(await captchaSolved(tabId))) {
    if (crawl.stop) return false;
    const log = { url: entry.url, title: "", clicked: 0, nothing: 0, buttons: 0, browser: 0, grab: 0, recorded: 0, skipped: 0, review: 0, old: 0, failed: [] };
    crawl.log.push(log);
    crawl.seen.add(pageKey(entry.url));
    noteFailed(entry.url, entry.url, "the site wanted a captcha and nobody solved it");
    return true;
  }
  tab = await chrome.tabs.get(tabId);
  if (crawl.real && !dbg.on) crawl.real = await dbgOn(tabId);
  const page = tab.url;
  crawl.tabWindowId = tab.windowId || crawl.tabWindowId || 0;
  const bestTitle = await first(inPage(tabId, crawlBestTitle, [], [0]));
  crawl.title = bestTitle || tab.title || "";
  crawl.seen.add(pageKey(page));
  crawl.caught = [];
  await inPage(tabId, crawlGuard);  // disarm invisible clickjacking ad overlays before scrolling or clicking
  const log = { url: page, title: crawl.title, clicked: 0, nothing: 0, buttons: 0, browser: 0, grab: 0, recorded: 0, skipped: 0, review: 0, old: 0, failed: [] };
  crawl.log.push(log);
  const files = new Map();      // plain video files the players named
  const handled = new Set();    // links whose video the site's Download button already got
  const durations = new Map();  // link -> seconds, from the player that loaded it
  let played = false;
  const vp = videoPage(page);

  // 1. scroll, so lazy lists load every video (and press "Load more")
  crawl.step = "Scrolling through the page";
  await crawlSave();
  const budget = crawl.scroll === "end" ? 400 : 25;
  let used = (await first(inPage(tabId, crawlScroll, [Math.min(budget, 25), true], [0])))?.steps || 0;

  // 2. click every video, one at a time; on a long page, screen by screen down to the end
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
  let total = 0, dry = 0;
  while (crawl.videos && !crawl.stop) {
    let targets = await findTargets();
    for (let i = 0; i < targets.length && !crawl.stop && total < MAX_PAGE_TARGETS; i++) {
      const t = targets[i];
      crawl.step = `Playing video ${total + 1}${crawl.scroll === "end" ? "" : ` of ${targets.length}`}`;
      await crawlSave();
      await inPage(tabId, crawlGuard);
      await inPage(tabId, crawlDlMark);  // the download buttons showing now: the ones a click brings up are this video's
      const before = crawl.caught.length;
      const got = () => crawl.caught.length > before;
      let r = { src: [], duration: 0, blob: false, playing: false };
      let normalClicks = 0, popupClicks = 0, hijacked = false;
      // Click through false-tab ad layers (up to 4 popunder clicks) + 2 normal player clicks so popups never stall playback
      for (let attempt = 0; attempt < 5 && !crawl.stop; attempt++) {
        const falseBefore = crawl.popupsBlocked || 0;
        const clickRes = await playTarget(tabId, t);
        if (clickRes.link) { r = clickRes; break; }
        if (clickRes.gone) { if (attempt === 0) r = clickRes; break; }
        r = {
          ...clickRes,
          src: [...new Set([...(r.src || []), ...(clickRes.src || [])])],
          duration: clickRes.duration || r.duration,
          blob: clickRes.blob || r.blob,
          playing: clickRes.playing || r.playing,
        };
        if (attempt === 0) { total++; crawl.clicked++; log.clicked++; }

        // Check fast whether the click opened a false tab or hijacked the current tab to an off-site ad
        const waitMs = attempt === 0 ? CLICK_WAIT : CLICK_WAIT;
        let sawPopup = false;
        for (let w = 0; w < waitMs && !got() && !crawl.stop; w += 250) {
          await sleep(250);
          if ((crawl.popupsBlocked || 0) > falseBefore) { sawPopup = true; break; }
          if (w >= 500) {
            const curTab = await chrome.tabs.get(tabId).catch(() => null);
            if (curTab && pageKey(curTab.url) !== pageKey(page)) {
              if (!followable(curTab.url, crawl.site)) {
                // Click hijacked this tab onto an off-site ad page: bounce back immediately without getting stuck
                crawl.popupsBlocked = (crawl.popupsBlocked || 0) + 1;
                await recoverToPage(tabId, page);
                hijacked = true;
              }
              break;
            }
          }
        }
        if (got() || (r.src || []).length || r.playing) break;
        if (hijacked) break;
        if (sawPopup && popupClicks < 3) {
          popupClicks++;
          await refocusCrawl();
          await inPage(tabId, crawlGuard);
          await sleep(300);
          continue;  // false tab closed immediately: click the player again right away
        }
        normalClicks++;
        if (normalClicks >= 2) break;  // already clicked twice cleanly (first showed player, second played)
      }
      if (r.link) { thumbs.add(r.link); continue; }
      if (r.gone) continue;
      if (r.playing || got()) played = true;
      const fromThis = [...crawl.caught.slice(before).map((i) => i.url), ...(r.src || [])];
      const fallbackFromThis = [
        ...crawl.caught.slice(before).filter((i) => !i.hidden && !i.drm && !i.live && !i.audio)
          .map((i) => ({ url: i.url, kind: i.manifest ? "stream" : "video", name: crawl.title })),
        ...(r.src || []).map((u) => ({ url: u, kind: /\.(m3u8|mpd)(\?|$)/i.test(u) ? "stream" : "video", name: crawl.title })),
      ];
      for (const u of r.src || []) files.set(u, { url: u, kind: "video" });
      if (r.duration) for (const u of fromThis) durations.set(u, r.duration);
      if (!fromThis.length && !r.playing) log.nothing++;

      // the site's own Download button for this video: the browser downloads it as it would for you
      let leftPage = hijacked, viaButton = false;
      const short = r.duration && crawl.minSeconds && r.duration < crawl.minSeconds;
      if (!hijacked && crawl.useButtons && !crawl.review && !short) {
        const b = await siteButton(tabId, page, t, fallbackFromThis);
        leftPage = b.moved;
        if (b.done) {
          viaButton = true;
          crawl.buttons++;
          log.buttons++;
          for (const u of fromThis) handled.add(u);
        }
      }
      // nothing to download it from: record it while it plays, if you asked for that
      if (crawl.record && !leftPage && !viaButton && !fromThis.length && r.blob) {
        crawl.step = `Recording video ${total} (it plays in full)`;
        await crawlSave();
        const rec = await recordVideo(tabId, t.frameId, t.id, page, crawl.title || "video", crawl.recordMax);
        if (rec.ok) { crawl.recorded++; log.recorded++; }
        else log.failed.push({ url: page, why: `couldn't record: ${rec.error}` });
      }
      // a player (or a button) that took the tab to another page: note same-site pages, bounce off-site ads immediately
      const now = await chrome.tabs.get(tabId).catch(() => null);
      if (now && pageKey(now.url) !== pageKey(page)) {
        if (!followable(now.url, crawl.site) && !videoPage(now.url)) {
          crawl.popupsBlocked = (crawl.popupsBlocked || 0) + 1;
          await recoverToPage(tabId, page);
        } else {
          await sleep(2500);
          const own = videoPage(now.url);
          if (own) files.set(own.url, { url: own.url, kind: "page" });
          crawl.seen.add(pageKey(now.url));
          await goTo(tabId, page);
        }
        leftPage = true;
      }
      if (leftPage) {  // the page was loaded again: what's still to do on it
        await inPage(tabId, crawlScroll, [Math.min(budget, 25), true], [0]);
        const fresh = await findTargets();
        targets = [...targets.slice(0, i + 1), ...fresh.filter((f) => f.top > t.top - 2)];
        continue;
      }
      await inPage(tabId, crawlPause);
      await inPage(tabId, crawlDismiss, [], [t.frameId]);
    }
    if (crawl.scroll !== "end" || total >= MAX_PAGE_TARGETS || used >= budget) break;
    crawl.step = "Scrolling further down";
    await crawlSave();
    const s = (await first(inPage(tabId, crawlScroll, [Math.min(10, budget - used), false], [0]))) || {};
    used += s.steps || 1;
    if (!targets.length && !s.grew) { if (++dry >= 2 || s.atEnd) break; } else dry = 0;
  }
  if (crawl.videos) {
    const t = tabs.get(tabId);
    if (t?.played || t?.pieces) played = true;
  }
  // a page with one video and its Download button somewhere else on the page
  if (crawl.videos && crawl.useButtons && !crawl.review && !log.buttons && !crawl.stop && (total <= 1 || vp)) {
    await inPage(tabId, crawlDlMark);
    const pageFallbacks = [
      ...crawl.caught.filter((i) => !i.hidden && !i.drm && !i.live && !i.audio)
        .map((i) => ({ url: i.url, kind: i.manifest ? "stream" : "video", name: crawl.title })),
      ...[...files.values()].filter((f) => f.kind !== "page").map((f) => ({ url: f.url, kind: f.kind, name: crawl.title })),
    ];
    const b = await siteButton(tabId, page, null, pageFallbacks);
    if (b.done) {
      crawl.buttons++;
      log.buttons++;
      for (const i of crawl.caught) handled.add(i.url);
      for (const u of files.keys()) handled.add(u);
    }
    if (b.moved) await goTo(tabId, page);
  }
  if (crawl.stop) return false;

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
    pictures = pickItems(found, { kind: "image", min: crawl.minPicture });
  }
  // wait (briefly) for the playlists to be read, so DRM, live streams and quality levels are sorted out
  for (let w = 0; w < 5000 && crawl.caught.some((i) => i.manifest && !i.inspected); w += 250) await sleep(250);

  // 4. download this page's finds, each video once for the whole crawl
  const fileList = [...files.values()].filter((f) => f.kind !== "page");
  const pages = [...files.values()].filter((f) => f.kind === "page");
  let items = crawlResults({ caught: crawl.caught, files: fileList, pictures, page, played: played && !log.buttons, videoPageUrl: log.buttons ? "" : vp?.url || "" });
  for (const p of pages) if (!items.some((i) => i.url === p.url)) items.push({ url: p.url, kind: "page", name: "" });
  const caughtBy = new Map(crawl.caught.map((i) => [i.url, i]));
  items = items.filter((i) => {
    if (handled.has(i.url) || crawl.dlUrls.has(i.url)) return false;
    if (!longEnough({ ...i, duration: caughtBy.get(i.url)?.duration }, crawl.minSeconds, durations)) { crawl.skipped++; log.skipped++; return false; }
    const k = autoKey(i.url);
    if (crawl.keys.has(k)) return false;
    crawl.keys.add(k);
    if (crawl.onlyNew && i.kind !== "page" && crawl.doneKeys?.has(k)) { crawl.old++; log.old++; return false; }  // an earlier crawl got it
    return true;
  });
  crawl.found += items.length;
  if (items.length && crawl.review) {
    const { crawlReview = { items: [] } } = await chrome.storage.local.get("crawlReview");
    crawlReview.items = [...(crawlReview.items || []), ...items.map((i) => ({ ...i, page, title: crawl.title, how: deliveryOf(i) }))].slice(0, 3000);
    await chrome.storage.local.set({ crawlReview });
    crawl.reviewed += items.length;
    log.review += items.length;
  } else if (items.length) {
    crawl.step = `Downloading ${items.length}`;
    await crawlSave();
    const r = await deliver({ page, title: crawl.title, items, folder: crawl.folder, port });
    crawl.sent += r.grab;
    crawl.downloads += r.browser;
    log.grab += r.grab;
    log.browser += r.browser;
    if (r.error) crawl.warn = `Some weren't sent: ${r.error}`;  // keep going: the next page may send fine
  }

  // 5. more pages: video thumbnails always (one level, they're this page's videos), the next page of a list, other links when following
  const add = (url, d, front = false) => {
    if (!followable(url, crawl.site) || crawl.seen.has(pageKey(url))) return;
    crawl.seen.add(pageKey(url));
    crawl.queue[front ? "unshift" : "push"]({ url, depth: d });
  };
  const nextDepth = entry.depth + 1;
  if (nextDepth <= Math.max(1, crawl.depth)) for (const l of thumbs) add(l, nextDepth);
  if (crawl.next) {
    const next = await first(inPage(tabId, crawlNext, [], [0]));
    if (next) add(next, entry.depth);
  }
  if (crawl.follow && nextDepth <= crawl.depth) {
    const links = (await first(inPage(tabId, crawlLinks, [], [0]))) || [];
    for (const l of links) add(l, nextDepth);
  }
  if (!crawl.follow) crawl.maxPages = Math.max(crawl.maxPages, crawl.pages + Math.min(crawl.queue.length, 200));
  await crawlSave();
  return true;
}

/** How an item is downloaded: "browser" (a plain file, as the browser would) or "grab" (streams and pages). */
function deliveryOf(i, browser = crawl.browser) {
  return browser && (i.kind === "video" || i.kind === "image" || i.kind === "audio") && !/\.(m3u8|mpd)(\?|$)/i.test(i.url) ? "browser" : "grab";
}

/** Download a page's finds: plain files with the browser's own downloads, the rest through Grab (with the browser's cookies). */
async function deliver({ page, title, items, folder, port, browser = crawl.browser }) {
  const out = { browser: 0, grab: 0, error: "" };
  const toGrab = [];
  for (const i of items) {
    if (deliveryOf(i, browser) === "browser") {
      const r = await browserDownload(i.url, { page, title: i.name || title, folder });
      if (r.ok) { if (!r.duplicate) out.browser++; continue; }
      if (!r.refused) { noteFailed(page, i.url, r.error); continue; }  // empty, or a web page: Grab would get the same
    }
    toGrab.push(i);
  }
  if (toGrab.length) {
    const p = (await findGrab(true)) || port;
    if (!p) return { ...out, error: "Grab isn't running" };
    const cookies = await cookiesFor(toGrab.filter((i) => i.kind !== "page").map((i) => i.url));
    const r = await addMany(p, { page, title, items: toGrab, crawled: true, cookies });
    if (r.ok) { out.grab += r.added || 0; markDone(toGrab.filter((i) => i.kind !== "page").map((i) => i.url)); }
    else out.error = r.error;
  }
  return out;
}

/** "Download these" in the popup's review list: what you kept ticked, page by page. */
async function crawlSendReview({ urls = [] }) {
  const { crawlReview } = await chrome.storage.local.get("crawlReview");
  const keep = new Set(urls);
  const chosen = (crawlReview?.items || []).filter((i) => keep.has(i.url));
  if (!chosen.length) return { ok: false, error: "Nothing ticked" };
  const port = await findGrab(true);
  const { crawlOptions = {} } = await chrome.storage.local.get("crawlOptions");
  const opts = crawlSettings(crawlOptions);
  const { grabDownloadsSub = "" } = await chrome.storage.local.get("grabDownloadsSub");
  const folder = dlFolder(grabDownloadsSub, crawlReview.site || "crawl");
  const byPage = new Map();
  for (const i of chosen) byPage.set(i.page, [...(byPage.get(i.page) || []), i]);
  const total = { browser: 0, grab: 0, error: "" };
  for (const [page, list] of byPage) {
    const r = await deliver({ page, title: list[0].title || "", items: list, folder, port, browser: opts.browser });
    total.browser += r.browser;
    total.grab += r.grab;
    total.error ||= r.error;
  }
  await chrome.storage.local.remove("crawlReview");
  return { ok: !total.error || total.browser + total.grab > 0, ...total };
}

/** Right-click → Crawl this page, and Alt+Shift+C: start with your last settings, or stop the one running. */
async function crawlToggle(tab) {
  if (!tab?.id) return;
  const note = (text) => chrome.tabs.sendMessage(tab.id, { type: "grabNote", text }).catch(() => {});
  if (crawl.running) {
    Object.assign(crawl, { stop: true, stopBy: "you" });
    return note("Stopping the crawl (Resume it from Grab's button)");
  }
  const r = await crawlStart({ tabId: tab.id });
  note(r.ok ? "Crawling this page: keep it in front" : r.error);
  if (!r.ok) flash(tab.id, false);
}

// ---------------------------------------------------------------- automation
// The Automation page (auto.html) runs crawls by themselves, one after another, each in a window of its own:
// a list of pages you paste, pages it checks again on a schedule for videos it hasn't downloaded yet, and
// crawls Grab hands over (`grab crawl <link>` in a terminal, a script, a Shortcut). A timer looks every minute
// for checks that are due and for Grab's crawls. Stopping a crawl pauses the line until you press Go on.

const AUTO_PREFS = { idleOnly: false, idleMinutes: 5, notify: true, retry: true, fromGrab: true, parallel: 4 };
const DONE_MAX = 30000;  // videos remembered as downloaded by a crawl (for "only new videos")
const LINE_MAX = 1000, CHECKS_MAX = 200;

async function autoPrefs() {
  const { autoPrefs: p = {} } = await chrome.storage.local.get("autoPrefs");
  const o = { ...AUTO_PREFS, ...p };
  o.parallel = Math.max(1, Math.min(20, Math.round(Number(o.parallel)) || AUTO_PREFS.parallel));
  o.idleMinutes = Math.max(1, Math.min(120, Math.round(Number(o.idleMinutes)) || AUTO_PREFS.idleMinutes));
  return o;
}
async function setAutoPrefs(change = {}) {
  const p = await autoPrefs();
  for (const k of Object.keys(AUTO_PREFS)) if (change[k] !== undefined) p[k] = typeof AUTO_PREFS[k] === "boolean" ? !!change[k] : Number(change[k]);
  await chrome.storage.local.set({ autoPrefs: p });
  return autoPrefs();
}

// ---- what crawls downloaded, so a check later on gets only the new ones

let doneCache = null, doneTimer = null;
async function doneMap() {
  if (!doneCache) doneCache = (await chrome.storage.local.get("crawlDone")).crawlDone || {};
  return doneCache;
}
async function doneKeys() {
  return new Set(Object.keys(await doneMap()));
}
async function markDone(urls) {
  const m = await doneMap();
  const now = Date.now();
  for (const u of urls) {
    if (!u || !/^https?:/i.test(u)) continue;
    const k = autoKey(u);
    m[k] = now;
    crawl.doneKeys?.add(k);
  }
  clearTimeout(doneTimer);
  doneTimer = setTimeout(() => {
    const keys = Object.keys(m);
    if (keys.length > DONE_MAX) keys.sort((a, b) => m[a] - m[b]).slice(0, keys.length - DONE_MAX).forEach((k) => delete m[k]);
    chrome.storage.local.set({ crawlDone: m }).catch(() => {});
  }, 500);
}

// ---- at most N of the crawl's own downloads at once (a page of 200 videos doesn't start 200 downloads)

async function downloadSlot() {
  const { parallel } = await autoPrefs();
  const pruneDead = async () => {
    const active = await chrome.downloads.search({ state: "in_progress" }).catch(() => null);
    if (!active) return;
    const liveIds = new Set(active.map((d) => d.id));
    for (const [id, info] of dlInfo) {
      if (!liveIds.has(id)) {
        dlInfo.delete(id);
        if (info.ruleId) chrome.declarativeNetRequest.updateSessionRules({ removeRuleIds: [info.ruleId] }).catch(() => {});
      }
    }
  };
  const busy = () => [...dlInfo.values()].filter((i) => i.mine || i.site).length;
  if (busy() < parallel) return;
  await pruneDead();
  if (busy() < parallel) return;
  const step = crawl.step;
  for (let w = 0; w < 3 * 60 * 1000 && busy() >= parallel && !crawl.stop; w += 500) {
    if (w > 0 && w % 5000 === 0) await pruneDead();
    if (crawl.running && w === 1000) { crawl.step = `Waiting for a download to finish (${busy()} at once at most)`; crawlSave(); }
    await sleep(500);
  }
  if (crawl.running && crawl.step !== step && !crawl.stop) crawl.step = step;
}

// ---- the line

let lineLock = Promise.resolve();
function withLine(fn) {
  const p = lineLock.then(fn);
  lineLock = p.catch(() => {});
  return p;
}
const newId = () => `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 7)}`;

/** Put pages in the line: [{url, opts, why: "list" | "check" | "grab", checkId}]. A page already waiting isn't added twice. */
async function lineAdd(list) {
  return withLine(async () => {
    const { crawlLine = [] } = await chrome.storage.local.get("crawlLine");
    let added = 0;
    for (const j of list) {
      if (!/^https?:\/\//i.test(j.url || "")) continue;
      if (crawlLine.some((x) => pageKey(x.url) === pageKey(j.url))) continue;
      if (j.checkId && crawl.running && crawl.job?.checkId === j.checkId) continue;  // being checked right now
      if (crawlLine.length >= LINE_MAX) break;
      crawlLine.push({ id: newId(), url: j.url, opts: j.opts || {}, why: j.why || "list", checkId: j.checkId || "", added: Date.now() });
      added++;
    }
    await chrome.storage.local.set({ crawlLine });
    return added;
  });
}

let starting = false;
/** Start the next crawl in the line, unless one is running, the line is paused, or (scheduled ones) you're not away. */
async function lineNext() {
  if (starting) return { ok: false, why: "starting" };
  starting = true;
  try {
    await crawlReady;
    if (crawl.running) return { ok: false, why: "running" };
    const { crawlLine = [], linePaused = false } = await chrome.storage.local.get(["crawlLine", "linePaused"]);
    if (linePaused) return { ok: false, why: "paused" };
    // a crawl of the line the browser cut short (it paused the extension): that one goes on first, twice at most
    const { crawlResume } = await chrome.storage.local.get("crawlResume");
    if (crawlResume?.job && crawlResume.queue?.length) {
      if ((crawlResume.job.resumes || 0) < 2) {
        crawlResume.job.resumes = (crawlResume.job.resumes || 0) + 1;
        await chrome.storage.local.set({ crawlResume });
        return crawlStart({ resume: true });
      }
      await chrome.storage.local.remove("crawlResume");
    }
    if (!crawlLine.length) return { ok: false, why: "empty" };
    const prefs = await autoPrefs();
    const away = !prefs.idleOnly || (await chrome.idle.queryState(prefs.idleMinutes * 60).catch(() => "active")) === "idle";
    const job = crawlLine.find((j) => j.why === "list" || away);  // the pages you listed go now; the rest wait till you're away, if you asked
    if (!job) return { ok: false, why: "waiting till you're away" };
    await withLine(async () => {
      const { crawlLine: now = [] } = await chrome.storage.local.get("crawlLine");
      await chrome.storage.local.set({ crawlLine: now.filter((j) => j.id !== job.id) });
    });
    // a crawl you stopped yourself stays resumable: it's put aside while the line runs, and comes back after
    const { crawlResumeHeld } = await chrome.storage.local.get("crawlResumeHeld");
    if (crawlResume?.queue?.length && !crawlResume.job && !crawlResumeHeld) await chrome.storage.local.set({ crawlResumeHeld: crawlResume });
    const { lineStats } = await chrome.storage.local.get("lineStats");
    if (!lineStats) await chrome.storage.local.set({ lineStats: { began: Date.now(), crawls: 0, pages: 0, got: 0, old: 0, failed: 0, errors: [], kinds: [] } });
    const r = await crawlStart({ url: job.url, job });
    if (!r.ok) {
      await lineNote(job, { error: r.error });
      setTimeout(() => lineNext(), 1500);
    }
    return r;
  } finally {
    starting = false;
  }
}

/** Add what one crawl of the line did to the line's totals (for the notice at the end), and to its check. */
async function lineNote(job, { pages = 0, got = 0, old = 0, failed = 0, error = "" }) {
  const { lineStats: st = { began: Date.now(), crawls: 0, pages: 0, got: 0, old: 0, failed: 0, errors: [], kinds: [] } } = await chrome.storage.local.get("lineStats");
  Object.assign(st, { crawls: st.crawls + 1, pages: st.pages + pages, got: st.got + got, old: st.old + old, failed: st.failed + failed });
  if (error) st.errors = [...(st.errors || []), `${job.url}: ${error}`].slice(-20);
  if (!st.kinds.includes(job.why)) st.kinds.push(job.why);
  await chrome.storage.local.set({ lineStats: st });
  if (job.checkId) {
    await withLine(async () => {
      const { crawlChecks = [] } = await chrome.storage.local.get("crawlChecks");
      const c = crawlChecks.find((x) => x.id === job.checkId);
      if (!c) return;
      Object.assign(c, { last: Date.now(), lastNew: got, total: (c.total || 0) + got, lastError: error || "" });
      await chrome.storage.local.set({ crawlChecks });
    });
  }
}

/** A crawl ended (any crawl): count it, start the next in the line, or say it's all done. */
async function crawlEnded() {
  const job = crawl.job;
  const got = (crawl.downloads || 0) + (crawl.sent || 0) + (crawl.recorded || 0);
  if (crawl.stop || CLOSED.test(crawl.error || "")) {  // you stopped it: the line waits for you
    if (job) await chrome.storage.local.set({ linePaused: true });
    return;
  }
  if (job) await lineNote(job, { pages: crawl.pages, got, old: crawl.old || 0, failed: crawl.failed || 0, error: crawl.error });
  // a crawl you'd stopped yourself, put aside while the line ran, can be resumed again
  const { crawlResume, crawlResumeHeld, crawlLine = [], lineStats } = await chrome.storage.local.get(["crawlResume", "crawlResumeHeld", "crawlLine", "lineStats"]);
  if (crawlResumeHeld && !crawlResume) await chrome.storage.local.set({ crawlResume: crawlResumeHeld });
  if (crawlResumeHeld && (!crawlResume || crawlResume.began === crawlResumeHeld.began)) await chrome.storage.local.remove("crawlResumeHeld");
  if (crawlLine.length) {
    setTimeout(() => lineNext(), 1500);
    return;
  }
  const prefs = await autoPrefs();
  if (lineStats) {
    await chrome.storage.local.remove("lineStats");
    // scheduled checks that found nothing new stay quiet
    const quiet = lineStats.kinds.every((k) => k === "check") && !lineStats.got && !lineStats.failed && !lineStats.errors.length;
    if (prefs.notify && !quiet) {
      const n = (k, one, many = one + "s") => `${k} ${k === 1 ? one : many}`;
      const parts = [`${n(lineStats.got, "video")} downloaded`];
      if (lineStats.old) parts.push(`${lineStats.old} already had`);
      if (lineStats.failed) parts.push(`${lineStats.failed} failed`);
      notify(`Grab: ${n(lineStats.crawls, "crawl")} done`, parts.join(" · ") + (lineStats.errors.length ? `. ${lineStats.errors[0]}` : ""));
    }
  } else if (!job && prefs.notify && crawl.began && Date.now() - crawl.began > 15000) {  // a crawl you started yourself
    const parts = [`${got} downloaded`];
    if (crawl.reviewed) parts.push(`${crawl.reviewed} to check in the list`);
    if (crawl.old) parts.push(`${crawl.old} already had`);
    if (crawl.failed) parts.push(`${crawl.failed} failed`);
    notify(crawl.error ? "Grab: the crawl stopped" : "Grab: crawl done", (crawl.error ? `${crawl.error}. ` : "") + parts.join(" · "));
  }
}

function notify(title, message) {
  chrome.notifications?.create(`grab-${Date.now()}`, { type: "basic", iconUrl: "icons/icon128.png", title, message: String(message).slice(0, 300), priority: 0 })
    .catch?.(() => {});
}
chrome.notifications?.onClicked.addListener((id) => {
  if (!id.startsWith("grab-")) return;
  chrome.tabs.create({ url: chrome.runtime.getURL("report.html") }).catch(() => {});
  chrome.notifications.clear(id).catch(() => {});
});

// ---- pages checked on a schedule

/** Check these pages every `every` hours (a number, or "6h", "1d"…); a page already on the list gets the new interval. */
async function checkAdd({ urls = [], text = "", every = 24, opts = {}, now = true }) {
  const hours = parseEvery(every);
  if (!hours) return { ok: false, error: "How often? (for example 6h, 1d or 1w)" };
  const list = [...urls, ...pageList(text)].filter((u) => /^https?:\/\//i.test(u || ""));
  if (!list.length) return { ok: false, error: "No page links in that" };
  const added = await withLine(async () => {
    const { crawlChecks = [] } = await chrome.storage.local.get("crawlChecks");
    const out = [];
    for (const url of list) {
      let c = crawlChecks.find((x) => pageKey(x.url) === pageKey(url));
      if (c) Object.assign(c, { every: hours, on: true, opts: { ...c.opts, ...crawlOptsOnly(opts) } });
      else {
        if (crawlChecks.length >= CHECKS_MAX) break;
        c = { id: newId(), url, every: hours, on: true, opts: crawlOptsOnly(opts), added: Date.now(), last: 0, lastNew: 0, total: 0, site: siteOf(url) };
        crawlChecks.push(c);
      }
      out.push(c);
    }
    await chrome.storage.local.set({ crawlChecks });
    return out;
  });
  if (now) {
    await lineAdd(added.map((c) => ({ url: c.url, opts: { ...c.opts, onlyNew: true }, why: "check", checkId: c.id })));
    lineNext();
  }
  return { ok: true, added: added.length };
}
function crawlOptsOnly(o = {}) {
  const keep = ["videos", "pictures", "buttons", "browser", "real", "follow", "depth", "maxPages", "next", "scroll", "minSeconds", "minPicture", "record",
                "recordMax", "onlyNew"];
  return Object.fromEntries(keep.filter((k) => o[k] !== undefined && o[k] !== null).map((k) => [k, o[k]]));
}
async function checkSet({ id, every, on, remove }) {
  return withLine(async () => {
    const { crawlChecks = [] } = await chrome.storage.local.get("crawlChecks");
    const c = crawlChecks.find((x) => x.id === id);
    if (!c) return { ok: false, error: "No such page" };
    if (remove) crawlChecks.splice(crawlChecks.indexOf(c), 1);
    if (on !== undefined) c.on = !!on;
    if (every !== undefined && parseEvery(every)) c.every = parseEvery(every);
    await chrome.storage.local.set({ crawlChecks });
    return { ok: true };
  });
}
async function checkNow({ id }) {
  const { crawlChecks = [] } = await chrome.storage.local.get("crawlChecks");
  const list = crawlChecks.filter((c) => !id || c.id === id);
  const n = await lineAdd(list.map((c) => ({ url: c.url, opts: { ...c.opts, onlyNew: true }, why: "check", checkId: c.id })));
  await chrome.storage.local.set({ linePaused: false });
  lineNext();
  return { ok: true, added: n };
}

async function queueDueChecks() {
  const { crawlChecks = [] } = await chrome.storage.local.get("crawlChecks");
  const due = dueChecks(crawlChecks);
  if (due.length) await lineAdd(due.map((c) => ({ url: c.url, opts: { ...c.opts, onlyNew: true }, why: "check", checkId: c.id })));
}

// ---- crawls Grab hands over

let pulling = null;
function pullGrabCrawls(port) {  // one look at a time; a second caller waits for the one under way
  return pulling ||= pullNow(port).finally(() => { pulling = null; });
}
async function pullNow(port) {
  if (!(await autoPrefs()).fromGrab) return 0;
  try {
    const r = await fetch(`http://127.0.0.1:${port}/api/ext/crawl_tasks`, { method: "POST", headers: { "Content-Type": "application/json" },
                                                                            body: "{}", signal: AbortSignal.timeout(5000) });
    const { tasks = [] } = r.ok ? await r.json() : {};
    let n = 0;
    for (const t of tasks) {
      const opts = crawlOptsOnly(t.options || {});
      if (t.every > 0) n += (await checkAdd({ urls: [t.url], every: t.every, opts, now: true })).added || 0;
      else n += await lineAdd([{ url: t.url, opts, why: "grab" }]);
    }
    if (n) {
      await chrome.storage.local.set({ linePaused: false });
      lineNext();
    }
    return n;
  } catch { return 0; }
}

// ---- the timer

async function autoTick() {
  const port = await findGrab(true).catch(() => null);
  if (port) await pullGrabCrawls(port);  // crawls Grab was asked for
  await queueDueChecks().catch(() => {});
  return lineNext();
}
chrome.alarms?.get("grab-auto").then((a) => { if (!a) chrome.alarms.create("grab-auto", { periodInMinutes: 1, delayInMinutes: 0.5 }); }).catch(() => {});
chrome.alarms?.onAlarm.addListener((a) => { if (a.name === "grab-auto") autoTick().catch(() => {}); });

/** Everything the Automation page shows. */
async function lineStatus() {
  const got = await chrome.storage.local.get(["crawlLine", "crawlChecks", "linePaused", "lineStats", "crawlResume"]);
  const { crawl: now } = await chrome.storage.session.get("crawl");
  const done = Object.keys(await doneMap()).length;
  return { line: got.crawlLine || [], checks: got.crawlChecks || [], paused: !!got.linePaused, stats: got.lineStats || null,
           crawl: now || null, resumable: !now?.running && got.crawlResume?.queue?.length ? { pages: got.crawlResume.queue.length, site: got.crawlResume.site, job: !!got.crawlResume.job } : null,
           prefs: await autoPrefs(), remembered: done, busy: starting || ending || crawl.running };
}

async function lineGo() {
  await chrome.storage.local.set({ linePaused: false });
  const { crawlResume } = await chrome.storage.local.get("crawlResume");
  if (!crawl.running && crawlResume?.job && crawlResume.queue?.length) return crawlStart({ resume: true });  // the one you stopped first
  return lineNext();
}

async function lineHandle(msg) {
  switch (msg.type) {
    case "lineStatus": return lineStatus();
    case "lineAdd": {
      const urls = [...(msg.urls || []), ...pageList(msg.text || "")];
      if (!urls.length) return { ok: false, error: "No page links in that" };
      const added = await lineAdd(urls.map((url) => ({ url, opts: crawlOptsOnly(msg.opts || {}), why: "list" })));
      await chrome.storage.local.set({ linePaused: false });
      lineNext();
      return { ok: true, added };
    }
    case "lineRemove":
      await withLine(async () => {
        const { crawlLine = [] } = await chrome.storage.local.get("crawlLine");
        await chrome.storage.local.set({ crawlLine: msg.all ? [] : crawlLine.filter((j) => j.id !== msg.id) });
      });
      return { ok: true };
    case "linePause": await chrome.storage.local.set({ linePaused: true }); return { ok: true };
    case "lineGo": return lineGo();
    case "checkAdd": return checkAdd(msg);
    case "checkSet": return checkSet(msg);
    case "checkNow": return checkNow(msg);
    case "autoPrefs": return setAutoPrefs(msg.set || {});
    case "doneForget": doneCache = {}; await chrome.storage.local.remove("crawlDone"); return { ok: true };
    default: return null;
  }
}

// handles for the end-to-end test (tests/test_extension_e2e.py), harmless otherwise
globalThis.grabCatcher = { tabs, crawl, crawlStart, lineAdd, lineNext, lineStatus, lineHandle, checkAdd, autoTick, pullGrabCrawls, markDone, setAutoPrefs, crawlStatus, crawlSendReview, recordTab, crawlToggle, dbg, browserDownload, nameDownload, send, quickDownload, hoverDownload, findGrab, shareLogins, stopSharing, maybeConnect, setAuto, autoStatus, flushPending, scanTab, sendMany,
                           resetThrottle: () => { lastAttempt = 0; lastShare = 0; } };

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: "grab-link", title: "Download link with Grab", contexts: ["link", "image"] });
    chrome.contextMenus.create({ id: "grab-media", title: "Download this video with Grab", contexts: ["video", "audio"] });
    chrome.contextMenus.create({ id: "grab-page", title: "Download this page with Grab", contexts: ["page"] });
    chrome.contextMenus.create({ id: "grab-crawl", title: "Crawl this page with Grab (or stop the crawl)", contexts: ["page"] });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  await ready;
  if (info.menuItemId === "grab-crawl") return crawlToggle(tab);
  const page = info.pageUrl || tab?.url || "";
  let url = info.menuItemId === "grab-page" ? page : (info.srcUrl || info.linkUrl || page);
  let headers, direct, kind;
  if (info.mediaType === "image" && /^https?:/i.test(url)) {
    url = grabMedia.upgradeImageUrl(url);
    direct = true;
    kind = "image";
  }
  if (url.startsWith("blob:") || url.startsWith("data:")) {
    // the player feeds the video in pieces (no real URL): use the best stream we saw, or the page itself
    const best = bestStream(tab.id);
    url = best?.url || page;
    headers = best?.reqHeaders;
    direct = best?.direct;
  }
  const r = await send({ url, page, title: tab?.title || "", headers, direct, kind });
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
  if (command === "crawl-page") return crawlToggle(tab || (await chrome.tabs.query({ active: true, currentWindow: true }))[0]);
  if (command !== "download-hovered") return;
  tab ||= (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
  if (tab) await hoverDownload(tab.id);
});
