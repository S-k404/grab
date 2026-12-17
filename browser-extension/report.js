// What the last crawl did, page by page: how many videos it played, how each was downloaded, and what failed and why.
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const safeLink = (u) => (/^https?:\/\//i.test(u || "") ? u : "#");

async function draw() {
  const { crawlLog: log } = await chrome.storage.local.get("crawlLog");
  const { crawl: now } = await chrome.storage.session.get("crawl");
  if (!log?.pages?.length) return;
  const when = new Date(log.began).toLocaleString();
  $("#sub").textContent = `${log.site || ""} · started ${when} from ${log.start || ""}${now?.running ? " · still running" : log.step ? ` · ${log.step}` : ""}`;
  const sum = (k) => log.pages.reduce((a, p) => a + (k === "failed" ? (p.failed || []).length : p[k] || 0), 0);
  const totals = [["Pages", log.pages.length], ["Played", sum("clicked")], ["With the site's button", sum("buttons")], ["Downloaded in Brave", sum("browser")],
                  ["Sent to Grab", sum("grab")], ["Recorded", sum("recorded")], ["Failed", sum("failed")]];
  $("#totals").innerHTML = totals.map(([k, v]) => `<div><b>${v}</b><span>${esc(k)}</span></div>`).join("");
  $("#table").hidden = false;
  $("#rows").innerHTML = log.pages.map((p) => `
    <tr>
      <td><a href="${esc(safeLink(p.url))}" target="_blank" rel="noreferrer">${esc(p.title || p.url)}</a>
        ${(p.failed || []).map((f) => `<div class="fail">✕ ${esc(f.why)}: ${esc(f.url)}</div>`).join("")}</td>
      <td class="n">${p.clicked || 0}</td><td class="n">${p.buttons || 0}</td><td class="n">${p.browser || 0}</td><td class="n">${p.grab || 0}</td>
      <td class="n">${p.recorded || 0}</td><td class="n">${p.review || 0}</td><td class="n">${p.skipped || 0}</td>
      <td class="n ${p.nothing ? "" : "none"}">${p.nothing || 0}</td>
    </tr>`).join("");
}
draw();
chrome.storage.onChanged.addListener((c) => { if (c.crawlLog || c.crawl) draw(); });
