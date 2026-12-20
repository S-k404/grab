import { videoPage } from "./detect.js";
import { pickItems } from "./scan.js";
import { everyText, pageKey } from "./crawl.js";
import "./media.js";  // globalThis.grabMedia

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const ask = (msg) => chrome.runtime.sendMessage(msg);

// popup.html?tab=<id> opens it for a specific tab (handy for debugging and the automated test)
const forced = Number(new URLSearchParams(location.search).get("tab"));
const [tab] = forced ? [await chrome.tabs.get(forced)] : await chrome.tabs.query({ active: true, currentWindow: true });
const page = tab?.url || "";
const host = (() => { try { return new URL(page).hostname.replace(/^www\./, ""); } catch { return ""; } })();
$("#ptitle").textContent = tab?.title || page;
$("#psub").textContent = host;
// One video on a site Grab knows (a YouTube video, an X post…): Grab gets it from the page link, so its
// streams are never listed. The popup shows the video itself instead of "nothing found".
const vp = videoPage(page);
let knownSite = "";  // set when Grab says it supports this site

async function sendIt(btn, payload) {
  showError("");
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = "Sending…";
  const r = await ask({ type: "send", page, title: tab?.title || "", ...payload });
  if (r?.ok) {
    btn.textContent = r.via === "grab" ? "Added ✓" : r.via === "pick" ? "Pick in Grab ✓" : "Opening Grab…";
    btn.classList.add("done");
  } else {
    btn.textContent = "Failed";
    btn.classList.add("fail");
    btn.title = r?.error || "";
    showError(r?.error || "Couldn't send it to Grab");
    setTimeout(() => { btn.textContent = old; btn.classList.remove("fail"); btn.disabled = false; }, 2500);
  }
}

// the reason, where you can read it (it stays until the next try)
function showError(text) {
  const e = $("#sendErr");
  e.textContent = text;
  e.hidden = !text;
}

$("#sendPage").onclick = (e) => sendIt(e.target, { url: page });
$("#sendPage").disabled = !page.startsWith("http");

// connection + "does Grab know this site?"
ask({ type: "status", page }).then((s) => {
  setTimeout(() => showSharing(), 1200);  // connecting just shared the logins: show the result
  const c = $("#conn");
  c.textContent = s.running ? "● connected" : "○ Grab not running";
  c.className = "conn " + (s.running ? "ok" : "off");
  c.title = s.running ? "" : "Grab will be opened when you download something";
  if (s.site) {
    $("#psub").innerHTML = `${esc(host)} · <span class="good">Grab supports ${esc(s.site)}: best option, all qualities</span>`;
    knownSite = s.site;
    if (!vp) render();  // a video page doesn't need it (and re-drawing would reset its Download button)
  }
});

async function render() {
  let { items, other = [], pieces = 0 } = await ask({ type: "list", tabId: tab.id });
  if (!items.length && !vp && !knownSite && page.startsWith("http")) {
    const dom = await ask({ type: "scanStreams", tabId: tab.id }).catch(() => ({ items: [] }));
    items = dom?.items || [];
  }
  $("#clear").hidden = !items.length;
  $("#listHead").textContent = vp && !items.length ? "Video on this page" : "Streams found on this page";
  if (!items.length && vp) {
    $("#list").innerHTML = `
      <div class="item">
        <div class="k">${esc(vp.site)} video · best quality</div>
        <div class="u">Found. Grab downloads it from the page link, with sound and the real title.</div>
        <div class="acts"><button class="go" id="sendVideo">Download</button></div>
      </div>`;
    $("#sendVideo").onclick = (e) => sendIt(e.target, { url: vp.url, page: vp.url });
  } else if (!items.length) {
    $("#list").innerHTML = knownSite
      ? `<div class="empty">Open a video and press <b>Download this page</b>. Grab gets ${esc(knownSite)} videos from the
         page link (best quality and title), so their streams aren't listed here.</div>`
      : `<div class="empty">Nothing yet. Start playing the video, then open this again.<br>
         For YouTube, Reddit, X and other known sites, <b>Download this page</b> gives the best result.</div>`;
  } else {
    $("#list").innerHTML = items.map((i, n) => {
      const qSel = (!i.drm && i.variantsInfo?.length > 1)
        ? `<div class="qrow"><select class="qsel" data-q="${n}" title="Choose stream quality">
             <option value="">Best${i.maxHeight ? ` (${i.maxHeight}p)` : ""}</option>
             ${i.variantsInfo.map((v) => `<option value="${v.height}p">${v.height}p</option>`).join("")}
             <option value="audio">Audio only</option>
           </select></div>`
        : "";
      return `
      <div class="item ${i.drm ? "drm" : ""}">
        <div class="k">${esc(i.label)}</div>
        <div class="u" title="${esc(i.url)}">${esc(new URL(i.url).hostname)} · ${esc(new URL(i.url).pathname.split("/").pop() || "/")}</div>
        ${qSel}
        <div class="acts">
          <button data-copy="${n}" title="Copy stream link">Copy</button>
          <button class="go" data-go="${n}" ${i.drm ? "disabled" : ""}>Download</button>
        </div>
      </div>`;
    }).join("");
    $("#list").onclick = (e) => {
      const go = e.target.closest("[data-go]"), cp = e.target.closest("[data-copy]");
      if (go) {
        const idx = Number(go.dataset.go), item = items[idx];
        const qVal = $("#list").querySelector(`[data-q="${idx}"]`)?.value || "";
        const extra = qVal === "audio" ? { mode: "audio" } : qVal ? { quality: qVal } : {};
        sendIt(go, { url: item.url, direct: item.direct, ...(item.reqHeaders ? { headers: item.reqHeaders } : {}), ...extra });
      }
      if (cp) navigator.clipboard.writeText(items[Number(cp.dataset.copy)].url).then(() => { cp.textContent = "Copied"; });
    };
  }
  showOther(other, pieces);
  $("#foot").innerHTML = items.length
    ? "Tip: right-click any video, link or image → <b>Download with Grab</b>."
    : "Grab Stream Catcher watches pages for HLS, DASH and MP4 streams.";
}
// Everything the page loaded that looked like media but wasn't offered, each with the reason, for when the video you're
// watching isn't in the list above. (Pieces of a stream are only counted: there are hundreds and none works alone.)
const WHY = {
  small: "Under 400 KB: usually a preview or a sound, but it may be your clip",
  fetched: "Loaded in small parts by the page: may be a fragment, may be the whole video",
};
const mb = (n) => (n >= 1 << 20 ? `${(n / (1 << 20)).toFixed(n < 10 << 20 ? 1 : 0)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
let others = [];
function showOther(other, pieces) {
  others = other;
  $("#more").hidden = !other.length && !pieces;
  const open = !$("#otherList").hidden;
  const showBtn = $("#showAll");
  showBtn.hidden = !other.length;
  showBtn.textContent = open ? "Hide" : `Not seeing your video? Show everything else the page loaded (${other.length})`;
  const note = pieces ? `<div class="note">The page also loaded ${pieces} piece${pieces === 1 ? "" : "s"} of streams. They don't work alone: use the stream in the list above, or <b>Download this page</b>.</div>` : "";
  $("#otherList").innerHTML = other.map((o, n) => `
    <div class="item other">
      <div class="k">${esc(o.kind)}${o.size ? ` · ${mb(o.size)}` : ""}</div>
      <div class="u" title="${esc(o.url)}">${esc(new URL(o.url).hostname)} · ${esc(new URL(o.url).pathname.split("/").pop() || "/")}</div>
      <div class="why">${esc(WHY[o.why] || "")}</div>
      <div class="acts">
        <button data-ocopy="${n}" title="Copy link">Copy</button>
        <button class="go" data-ogo="${n}">Download</button>
      </div>
    </div>`).join("") + note;
  if (!other.length) $("#otherList").hidden = !pieces;  // only the note to show
}
$("#showAll").onclick = () => {
  const list = $("#otherList");
  list.hidden = !list.hidden;
  $("#showAll").textContent = list.hidden ? `Not seeing your video? Show everything else the page loaded (${others.length})` : "Hide";
};
$("#otherList").onclick = (e) => {
  const go = e.target.closest("[data-ogo]"), cp = e.target.closest("[data-ocopy]");
  if (go) {
    const o = others[Number(go.dataset.ogo)];
    sendIt(go, { url: o.url, direct: o.direct, ...(o.reqHeaders ? { headers: o.reqHeaders } : {}) });
  }
  if (cp) navigator.clipboard.writeText(others[Number(cp.dataset.ocopy)].url).then(() => { cp.textContent = "Copied"; });
};
$("#clear").onclick = async () => { await ask({ type: "clear", tabId: tab.id }); render(); };

// everything on this page: every picture and video, to tick and download together
let scanned = [], chosen = new Set(), kind = "all";
const shown = () => pickItems(scanned, { kind, min: Number($("#minSize").value), q: $("#eSearch")?.value || "" });
const px = (i) => (i.w && i.h ? `${i.w}×${i.h}` : i.w || i.h ? `${i.w || i.h}px` : "");

$("#scanBtn").disabled = !page.startsWith("http");
$("#scanBtn").onclick = async () => {
  document.querySelectorAll(".main, .page").forEach((el) => { el.hidden = true; });
  $("#everything").hidden = false;
  $("#grid").innerHTML = `<div class="empty small" style="grid-column: 1 / -1">Looking through the page…</div>`;
  const r = await ask({ type: "scan", tabId: tab.id });
  scanned = r.items || [];
  chosen = new Set();  // nothing ticked: you pick what you want
  drawGrid(r.error);
};
$("#back").onclick = () => {
  $("#everything").hidden = true;
  document.querySelectorAll(".main, .page").forEach((el) => { el.hidden = false; });
};
$("#kind").onclick = (e) => {
  const b = e.target.closest("[data-k]");
  if (!b) return;
  kind = b.dataset.k;
  $("#kind").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  drawGrid();
};
$("#minSize").onchange = () => drawGrid();
$("#eSearch").oninput = () => drawGrid();
$("#selAll").onclick = () => { shown().forEach((i) => chosen.add(i.url)); drawGrid(); };
$("#selNone").onclick = () => { shown().forEach((i) => chosen.delete(i.url)); drawGrid(); };
$("#copySel").onclick = () => {
  const picked = shown().filter((i) => chosen.has(i.url));
  const targets = picked.length ? picked : shown();
  if (!targets.length) return;
  navigator.clipboard.writeText(targets.map((i) => i.url).join("\n")).then(() => {
    const b = $("#copySel"), old = b.textContent;
    b.textContent = `Copied ${targets.length}`;
    setTimeout(() => { b.textContent = old; }, 1800);
  });
};

function drawGrid(error) {
  const list = shown();
  const pics = scanned.filter((i) => i.kind === "image").length, vids = scanned.length - pics;
  $("#ecount").textContent = `${pics} picture${pics === 1 ? "" : "s"} · ${vids} video${vids === 1 ? "" : "s"}`;
  $("#grid").innerHTML = list.length ? list.map((i, n) => `
    <button class="tile ${chosen.has(i.url) ? "on" : ""}" data-n="${n}" data-url="${esc(i.url)}" title="${esc(i.name ? `${i.name}\n${i.url}` : i.url)}">
      ${i.kind === "image"
        ? `<img src="${esc(i.url)}" loading="lazy" referrerpolicy="no-referrer" alt="">`
        : i.kind === "stream"
          ? `<span class="vid"><b>▶</b>${esc(i.name || "Stream")}</span>`
          : `<span class="vid"><b>▶</b>${esc(new URL(i.url).pathname.split("/").pop().slice(0, 40))}</span>`}
      ${px(i) ? `<span class="dim">${px(i)}</span>` : ""}
      <span class="tick">✓</span>
    </button>`).join("")
    : `<div class="empty small" style="grid-column: 1 / -1">${esc(error || (scanned.length
        ? ($("#eSearch")?.value.trim() ? "No items match that filter." : "Nothing that big here. Try a smaller size.")
        : "No pictures or videos found on this page."))}</div>`;
  $("#grid").onclick = (e) => {
    const t = e.target.closest(".tile");
    if (!t) return;
    const url = list[Number(t.dataset.n)].url;
    chosen.has(url) ? chosen.delete(url) : chosen.add(url);
    t.classList.toggle("on", chosen.has(url));
    countSel();
  };
  countSel();
}
function countSel() {
  const n = shown().filter((i) => chosen.has(i.url)).length, b = $("#getSel");
  b.textContent = n ? `Download ${n}` : "Download";
  b.disabled = !n;
  b.classList.remove("done", "fail");
}
$("#getSel").onclick = async () => {
  const b = $("#getSel"), items = shown().filter((i) => chosen.has(i.url));
  b.disabled = true;
  b.textContent = "Sending…";
  const r = await ask({ type: "sendMany", page, title: tab?.title || "", items });
  if (r?.ok) {
    b.textContent = `Added ${r.added} ✓`;
    b.classList.add("done");
  } else {
    b.textContent = "Failed";
    b.classList.add("fail");
    b.title = r?.error || "";
    $("#ecount").textContent = r?.error || "Couldn't send to Grab";
    showError(r?.error || "Couldn't send to Grab");
    setTimeout(countSel, 3000);
  }
};

// auto-download: videos this site plays go to Grab by themselves
async function showAuto(s) {
  s = s || await ask({ type: "auto", tabId: tab.id, page });
  const web = page.startsWith("http"), n = (k) => `${k} video${k === 1 ? "" : "s"}`;
  $("#autoHost").textContent = s.site || "this site";
  $("#autoSite").checked = s.on;
  $("#autoSite").disabled = !web || s.all;
  $("#autoAll").checked = s.all;
  $("#autoInfo").textContent = !web ? "Works on web pages only."
    : s.on && s.error ? `Couldn't send to Grab (${s.error}).`
    : s.waiting ? `Grab isn't running: ${n(s.waiting)} waiting, sent when it opens.`
    : !s.on ? "Off. When on, every video the site plays goes straight to Grab, once each."
    : s.sentHere ? `On. ${n(s.sentHere)} from this page sent to Grab.`
    : s.videoPage ? `On. ${s.videoPage} videos download as soon as they start playing.`
    : "On. Videos this site plays go to Grab (not ads, live streams or DRM).";
}
async function setAuto(change) {
  showAuto(await ask({ type: "setAuto", tabId: tab.id, page, ...change }));
  setTimeout(() => showAuto(), 2000);  // turning it on sends what this page already played
}
$("#autoSite").onchange = (e) => setAuto({ site: e.target.checked });
$("#autoAll").onchange = (e) => setAuto({ all: e.target.checked });
showAuto();

// the Grab button on pictures and videos (a switch per site), and on Reddit posts
async function showButtons() {
  const { overlay = {}, reddit } = await chrome.storage.local.get(["overlay", "reddit"]);
  const web = page.startsWith("http");
  $("#hoverHost").textContent = (web && grabMedia.siteOf(page)) || "this site";
  $("#hoverOn").checked = web && grabMedia.buttonOn(page, overlay);
  $("#hoverOn").disabled = !web;
  $("#redditRow").hidden = !web || grabMedia.siteOf(page) !== "reddit.com";
  $("#redditOn").checked = reddit !== false;
}
$("#hoverOn").onchange = async (e) => {
  const { overlay = {} } = await chrome.storage.local.get("overlay");
  const site = grabMedia.siteOf(page);
  const off = (overlay.off || []).filter((s) => site !== s && !site.endsWith("." + s));
  if (!e.target.checked) off.push(site);
  await chrome.storage.local.set({ overlay: { all: true, off } });
};
$("#redditOn").onchange = (e) => chrome.storage.local.set({ reddit: e.target.checked });
showButtons();

// logins shared with Grab
async function showSharing(s) {
  s = s || await ask({ type: "sharing" });
  $("#shareOn").checked = s.on;
  $("#shareInfo").textContent = s.on && s.error ? `Couldn't share with Grab (${s.error}). Is Grab open?`
    : !s.on
    ? "Off. Grab can't download things that need you logged in (YouTube may ask it to prove it's not a bot)."
    : s.sites?.length ? `Shared: ${s.sites.join(", ")}. Only these sites, only with Grab on this Mac.`
    : `On, but you're not logged in to ${s.all.join(", ")} in this browser yet.`;
}
$("#shareOn").onchange = async (e) => {
  $("#shareInfo").textContent = e.target.checked ? "Sharing…" : "Stopping and deleting Grab's copy…";
  await ask({ type: "setSharing", on: e.target.checked });
  showSharing();
};
showSharing();
render();

// an extension older than the one Grab ships: the browser keeps running the old files until it's reloaded
const newer = (a, b) => {
  const x = String(a).split(".").map(Number), y = String(b).split(".").map(Number);
  for (let i = 0; i < Math.max(x.length, y.length); i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) > (y[i] || 0);
  return false;
};
ask({ type: "versions" }).then((v) => {
  if (!v?.shipped || !newer(v.shipped, v.mine)) return;
  $("#updateText").textContent = `Grab has a newer extension (${v.shipped}; this is ${v.mine}).`;
  $("#update").hidden = false;
}).catch(() => {});
$("#reloadExt").onclick = () => chrome.runtime.reload();

// crawl: click every video on this page (and its next pages, and the pages it links to, if you want), press the
// site's Download button for it, and download what it finds
const crawlHost = grabMedia.siteOf(page);
$("#cHost").textContent = crawlHost || "this site";
const web = page.startsWith("http");
const OPTS = { cVideos: "videos", cPics: "pictures", cButtons: "buttons", cNext: "next", cFollow: "follow", cBrowser: "browser", cReal: "real",
               cReview: "review", cWindow: "window", cRecord: "record", cDepth: "depth", cMax: "maxPages", cScroll: "scroll", cMinSec: "minSeconds", cNew: "onlyNew",
               cMinPic: "minPicture", cRecMax: "recordMax" };
function readOpts() {
  const o = {};
  for (const [id, k] of Object.entries(OPTS)) {
    const el = $(`#${id}`);
    o[k] = el.type === "checkbox" ? el.checked : el.localName === "select" && /^\d+$/.test(el.value) ? Number(el.value) : el.value;
  }
  return o;
}
function showOpts() {
  $("#cOpts").hidden = !$("#cFollow").checked && !$("#cNext").checked;
  $("#cDepthRow").hidden = !$("#cFollow").checked;
}
chrome.storage.local.get("crawlOptions").then(({ crawlOptions: o }) => {  // last time's choices
  for (const [id, k] of Object.entries(OPTS)) {
    if (o?.[k] === undefined) continue;
    const el = $(`#${id}`);
    if (el.type === "checkbox") el.checked = !!o[k];
    else if ([...el.options].some((x) => x.value === String(o[k]))) el.value = String(o[k]);
  }
  showOpts();
  document.body.dataset.crawlReady = "1";  // (the automated test waits for this before changing them)
});
for (const id of Object.keys(OPTS)) {
  $(`#${id}`).addEventListener("change", () => { showOpts(); chrome.storage.local.set({ crawlOptions: readOpts() }); });
}
$("#cStart").disabled = !web;

function showCrawl(c) {
  const mine = c && c.tabId === tab?.id;
  const running = !!c?.running;
  $("#cStart").hidden = running && mine;
  $("#cStart").disabled = running || !web;
  $("#cStop").hidden = !running;
  $("#cResume").hidden = running || !c?.resumable;
  $("#cForget").hidden = running || !c?.resumable;
  if (c?.resumable) $("#cResume").textContent = `Resume (${c.resumable.pages} page${c.resumable.pages === 1 ? "" : "s"} left)`;
  $("#cReport").hidden = !c?.began;
  if (c?.reviewing && !running) showReview();
  if (!c?.began) return;
  const n = (k, one, many = one + "s") => `${k} ${k === 1 ? one : many}`;
  const parts = [n(c.pages, "page"), `${c.clicked} played`];
  if (c.buttons) parts.push(`${c.buttons} with the site's button`);
  if (c.downloads) parts.push(`${c.downloads} downloading in Brave`);
  if (c.sent) parts.push(`${c.sent} sent to Grab`);
  if (c.recorded) parts.push(`${c.recorded} recorded`);
  if (c.reviewed) parts.push(`${c.reviewed} to check`);
  if (c.skipped) parts.push(`${c.skipped} too short`);
  if (c.old) parts.push(`${c.old} already had`);
  if (c.popupsBlocked) parts.push(`${n(c.popupsBlocked, "popup")} blocked`);
  if (c.failed) parts.push(`${c.failed} failed`);
  $("#crawlState").textContent = running ? (c.real ? "running · real clicks" : "running") : "";
  $("#cInfo").textContent = running
    ? `${c.step}… ${parts.join(" · ")}${c.queued ? ` · ${c.queued} more pages waiting` : ""}${mine ? "" : " (in another tab)"}${c.warn ? `. ${c.warn}` : ""}`
    : `${c.step}. ${parts.join(" · ")}.${c.warn ? ` ${c.warn}` : ""}`;
}
async function refreshCrawl() { showCrawl(await ask({ type: "crawlStatus" })); }
$("#cStart").onclick = async () => {
  const o = readOpts();
  if (!o.videos && !o.pictures) { $("#cInfo").textContent = "Tick Videos, Pictures or both."; return; }
  $("#cStart").disabled = true;
  const r = await ask({ type: "crawlStart", tabId: tab.id, ...o });
  if (!r?.ok) {
    $("#cInfo").textContent = r?.error || "Couldn't start";
    $("#cStart").disabled = false;
  }
  refreshCrawl();
};
$("#cStop").onclick = () => ask({ type: "crawlStop" });
$("#cResume").onclick = async () => {
  $("#cResume").disabled = true;
  const r = await ask({ type: "crawlResume", tabId: tab.id });
  $("#cResume").disabled = false;
  if (!r?.ok) $("#cInfo").textContent = r?.error || "Couldn't resume";
  refreshCrawl();
};
$("#cForget").onclick = async () => { await ask({ type: "crawlForget" }); refreshCrawl(); };
$("#cReport").onclick = () => chrome.tabs.create({ url: chrome.runtime.getURL("report.html") });
$("#cAuto").onclick = () => chrome.tabs.create({ url: chrome.runtime.getURL("auto.html") });
$("#cCheck").disabled = !web;
$("#cCheck").onclick = async () => {
  $("#cCheck").disabled = true;
  const r = await ask({ type: "checkAdd", urls: [page], every: Number($("#cEvery").value), opts: readOpts() });
  $("#cCheckInfo").textContent = r?.ok ? `Checking it ${$("#cEvery").selectedOptions[0].textContent}, starting now in a window of its own. Only new videos download.`
    : r?.error || "Couldn't add it";
  $("#cCheck").disabled = false;
};
chrome.storage.local.get("crawlChecks").then(({ crawlChecks = [] }) => {
  const c = crawlChecks.find((x) => pageKey(x.url) === pageKey(page));
  if (c) $("#cCheckInfo").textContent = `Checked for new videos ${everyText(c.every)}${c.on === false ? " (turned off)" : ""}. Change it in Automation.`;
});
refreshCrawl();
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "session" && changes.crawl) refreshCrawl();
  if (area === "session" && changes.recording) showRecording(changes.recording.newValue);
});

// the list to check before downloading ("Show me the list before anything downloads")
let review = [];
async function showReview() {
  const { crawlReview } = await chrome.storage.local.get("crawlReview");
  review = crawlReview?.items || [];
  $("#review").hidden = !review.length;
  if (!review.length) return;
  let lastPage = "";
  $("#rvList").innerHTML = review.map((i, n) => {
    const head = i.page !== lastPage ? `<div class="page">${esc(i.title || i.page)}</div>` : "";
    lastPage = i.page;
    let name = i.name || "";
    try { name ||= decodeURIComponent(new URL(i.url).pathname.split("/").pop()) || new URL(i.url).hostname; } catch { name ||= i.url; }
    return `${head}<label title="${esc(i.url)}"><input type="checkbox" data-rv="${n}" checked><span class="k">${esc(i.kind)}</span><span class="u">${esc(name)}</span></label>`;
  }).join("");
  countReview();
}
function countReview() {
  const n = $("#rvList").querySelectorAll("input:checked").length;
  $("#rvHead").textContent = `${review.length} found · ${n} ticked`;
  $("#rvGo").textContent = n ? `Download ${n}` : "Download";
  $("#rvGo").disabled = !n;
}
$("#rvList").onchange = countReview;
$("#rvAll").onclick = () => { $("#rvList").querySelectorAll("input").forEach((x) => { x.checked = true; }); countReview(); };
$("#rvNone").onclick = () => { $("#rvList").querySelectorAll("input").forEach((x) => { x.checked = false; }); countReview(); };
$("#rvGo").onclick = async () => {
  const urls = [...$("#rvList").querySelectorAll("input:checked")].map((x) => review[Number(x.dataset.rv)].url);
  $("#rvGo").disabled = true;
  $("#rvGo").textContent = "Downloading…";
  const r = await ask({ type: "crawlSendReview", urls });
  if (r?.ok) {
    $("#review").hidden = true;
    $("#cInfo").textContent = `Downloading ${r.browser} in Brave, ${r.grab} sent to Grab.${r.error ? ` Some weren't sent: ${r.error}` : ""}`;
  } else {
    $("#rvGo").disabled = false;
    countReview();
    showError(r?.error || "Couldn't download them");
  }
};
$("#rvDrop").onclick = async () => { await ask({ type: "crawlDiscard" }); $("#review").hidden = true; };
showReview();

// "Record this video": for players that never load a file or a stream that can be downloaded
function showRecording(r) {
  const now = r && r.tabId === tab?.id;
  const on = now && r.began && !r.ended;
  $("#recBtn").disabled = !web || !!on;
  $("#recStop").hidden = !on;
  $("#recInfo").textContent = !now ? "" : on ? "Recording while it plays…"
    : r.ok ? `Recorded ${Math.round((r.seconds || 0) / 60)} min: saved in Grab's folder.` : r.error ? `Couldn't record: ${r.error}` : "";
}
$("#recBtn").disabled = !web;
$("#recBtn").onclick = () => {
  $("#recInfo").textContent = "Starting…";
  ask({ type: "recordTab", tabId: tab.id }).then((r) => { if (!r?.ok) $("#recInfo").textContent = `Couldn't record: ${r?.error || "error"}`; });
};
$("#recStop").onclick = () => ask({ type: "recordStop" });
chrome.storage.session.get("recording").then(({ recording }) => showRecording(recording));
