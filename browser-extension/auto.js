// The Automation page: the line of crawls, lists of pages to crawl, pages checked on a schedule, and the settings for them.
import { everyText } from "./crawl.js";

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const safeLink = (u) => (/^https?:\/\//i.test(u || "") ? u : "#");
const ask = (msg) => chrome.runtime.sendMessage(msg);
const n = (k, one, many = one + "s") => `${k} ${k === 1 ? one : many}`;
const WHY = { list: "from your list", check: "checking for new videos", grab: "from Grab" };

function ago(t) {
  if (!t) return "never";
  const m = Math.round((Date.now() - t) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}
function until(c) {
  if (!c.last) return "soon";
  const m = Math.round((c.last + c.every * 3600000 - Date.now()) / 60000);
  if (m <= 1) return "soon";
  return m < 60 ? `in ${m} min` : m < 48 * 60 ? `in ${Math.round(m / 60)} h` : `in ${Math.round(m / 1440)} days`;
}

let prefsShown = false;
async function draw() {
  const s = await ask({ type: "lineStatus" });
  if (!s) return;
  const c = s.crawl;
  const running = !!c?.running;
  if (running) {
    const parts = [n(c.pages || 0, "page"), `${c.clicked || 0} played`, `${(c.downloads || 0) + (c.sent || 0)} downloading`];
    if (c.old) parts.push(`${c.old} already had`);
    if (c.failed) parts.push(`${c.failed} failed`);
    $("#now").innerHTML = `<b>${esc(c.step)}</b> · ${esc(c.site || "")}${c.job ? ` (${esc(WHY[c.job.why] || "")})` : ""}<div class="note">${esc(parts.join(" · "))}</div>`;
  } else if (s.paused) {
    $("#now").innerHTML = `<b>Paused.</b> ${s.resumable ? `The crawl you stopped has ${n(s.resumable.pages, "page")} left. ` : ""}Press Go on to carry on.`;
  } else if (c?.began) {
    $("#now").innerHTML = `Nothing running. Last crawl: ${esc(c.step)} (${esc(c.site || "")}, ${ago(c.ended || c.began)}). <button class="link" id="report">See what each page gave</button>`;
  } else {
    $("#now").textContent = "Nothing running.";
  }
  $("#report")?.addEventListener("click", () => chrome.tabs.create({ url: chrome.runtime.getURL("report.html") }));
  $("#pause").hidden = s.paused || (!running && !s.line.length);
  $("#go").hidden = !s.paused;

  $("#lineHead").textContent = s.line.length ? `Waiting: ${s.line.length}` : "Waiting: none";
  $("#lineClear").hidden = !s.line.length;
  $("#line").innerHTML = s.line.slice(0, 200).map((j) => `
    <div class="item"><div class="u"><a href="${esc(safeLink(j.url))}" target="_blank" rel="noreferrer">${esc(j.url)}</a></div>
      <div class="m">${esc(WHY[j.why] || j.why)}${j.why === "check" && s.prefs.idleOnly ? " · starts when you're away" : ""}</div>
      <div class="acts"><button class="link muted" data-drop="${esc(j.id)}">Remove</button></div></div>`).join("")
    + (s.line.length > 200 ? `<div class="empty">and ${s.line.length - 200} more</div>` : "");

  $("#checksHead").textContent = s.checks.length ? n(s.checks.length, "page") + " checked for new videos" : "No pages yet";
  $("#checkAll").hidden = !s.checks.length;
  const opts = (h) => [1, 3, 6, 12, 24, 72, 168].map((v) => `<option value="${v}" ${v === h ? "selected" : ""}>${everyText(v)}</option>`).join("")
    + ([1, 3, 6, 12, 24, 72, 168].includes(h) ? "" : `<option value="${h}" selected>${everyText(h)}</option>`);
  $("#checks").innerHTML = s.checks.map((k) => `
    <div class="item ${k.on === false ? "off" : ""}"><div class="u"><a href="${esc(safeLink(k.url))}" target="_blank" rel="noreferrer">${esc(k.url)}</a></div>
      <div class="m">Checked ${ago(k.last)}${k.last ? ` · ${n(k.lastNew || 0, "new video")} · ${k.total || 0} in all` : ""}${k.on === false ? " · off" : ` · next ${until(k)}`}${k.lastError ? ` · <span class="err">${esc(k.lastError)}</span>` : ""}</div>
      <div class="acts">
        <select data-every="${esc(k.id)}" title="How often">${opts(k.every)}</select>
        <button class="link" data-now="${esc(k.id)}">Check now</button>
        <button class="link muted" data-on="${esc(k.id)}" data-v="${k.on === false ? "1" : ""}">${k.on === false ? "Turn on" : "Turn off"}</button>
        <button class="link muted" data-del="${esc(k.id)}">Remove</button>
      </div></div>`).join("");

  $("#remembered").textContent = `${n(s.remembered, "video")} remembered as downloaded by crawls (for "only new videos").`;
  if (!prefsShown) {
    prefsShown = true;
    $("#pIdle").checked = s.prefs.idleOnly;
    $("#pIdleMin").value = s.prefs.idleMinutes;
    $("#pNotify").checked = s.prefs.notify;
    $("#pRetry").checked = s.prefs.retry;
    $("#pParallel").value = s.prefs.parallel;
    $("#pGrab").checked = s.prefs.fromGrab;
    document.body.dataset.ready = "1";  // (the automated test waits for this)
  }
}

$("#line").onclick = async (e) => {
  const id = e.target.dataset?.drop;
  if (id) { await ask({ type: "lineRemove", id }); draw(); }
};
$("#lineClear").onclick = async () => { await ask({ type: "lineRemove", all: true }); draw(); };
$("#pause").onclick = async () => { await ask({ type: "linePause" }); await ask({ type: "crawlStop" }); draw(); };
$("#go").onclick = async () => {
  const r = await ask({ type: "lineGo" });
  if (r && r.ok === false && r.error) $("#now").innerHTML = `<span class="err">${esc(r.error)}</span>`;
  draw();
};

$("#listGo").onclick = async () => {
  const { crawlOptions = {} } = await chrome.storage.local.get("crawlOptions");
  const r = await ask({ type: "lineAdd", text: $("#listText").value, opts: { ...crawlOptions, onlyNew: $("#listNew").checked } });
  $("#listMsg").innerHTML = r?.ok ? `<span class="good">${n(r.added, "page")} added to the line.</span>` : `<span class="err">${esc(r?.error || "Couldn't add them")}</span>`;
  if (r?.ok) $("#listText").value = "";
  draw();
};

$("#checkGo").onclick = async () => {
  const { crawlOptions = {} } = await chrome.storage.local.get("crawlOptions");
  const r = await ask({ type: "checkAdd", text: $("#checkText").value, every: Number($("#checkEvery").value),
                        opts: { ...crawlOptions, next: $("#checkNext").checked } });
  $("#checkMsg").innerHTML = r?.ok ? `<span class="good">${n(r.added, "page")} added; checking now.</span>` : `<span class="err">${esc(r?.error || "Couldn't add them")}</span>`;
  if (r?.ok) $("#checkText").value = "";
  draw();
};
$("#checkAll").onclick = async () => { await ask({ type: "checkNow" }); draw(); };
$("#checks").onclick = async (e) => {
  const d = e.target.dataset || {};
  if (d.now) await ask({ type: "checkNow", id: d.now });
  else if (d.del) await ask({ type: "checkSet", id: d.del, remove: true });
  else if (d.on) await ask({ type: "checkSet", id: d.on, on: !!d.v });
  else return;
  draw();
};
$("#checks").onchange = async (e) => {
  if (e.target.dataset?.every) { await ask({ type: "checkSet", id: e.target.dataset.every, every: Number(e.target.value) }); draw(); }
};

const prefs = { pIdle: "idleOnly", pIdleMin: "idleMinutes", pNotify: "notify", pRetry: "retry", pParallel: "parallel", pGrab: "fromGrab" };
for (const [id, k] of Object.entries(prefs)) {
  $(`#${id}`).addEventListener("change", async (e) => {
    const v = e.target.type === "checkbox" ? e.target.checked : Number(e.target.value);
    await ask({ type: "autoPrefs", set: { [k]: v } });
  });
}
$("#forget").onclick = async () => {
  if (!confirm("Forget which videos crawls downloaded? The next check of each page will download everything on it again.")) return;
  await ask({ type: "doneForget" });
  draw();
};

draw();
chrome.storage.onChanged.addListener((c, area) => {
  if (area === "session" ? c.crawl : c.crawlLine || c.crawlChecks || c.linePaused) draw();
});
setInterval(draw, 30000);  // "3 min ago" keeps up
