// A "Grab" button on every Reddit post (new and old Reddit), like the Reddit bulk downloaders have. It sends the
// post's own link, so Grab gets v.redd.it video with its sound and every picture of a gallery post.
// A content script on reddit.com, after media.js. Only real clicks count.
(() => {
  if (globalThis.grabReddit) return;
  globalThis.grabReddit = true;
  const MARK = "data-grab-button";
  let on = true;

  const textOnly = (post) => post.getAttribute("post-type") === "text"
    || (post.getAttribute("data-domain") || post.getAttribute("domain") || "").startsWith("self.");

  async function grab(permalink, label) {
    label("Adding…", "");
    let r;
    try { r = await chrome.runtime.sendMessage({ type: "redditPost", permalink }); }
    catch { r = { ok: false, error: "Grab's extension was updated: reload this page" }; }
    if (!r?.ok) label("! " + (r?.error || "Couldn't add it"), "fail");
    else label(r.duplicate ? "Already have" : r.via === "app-link" ? "✓ Opening Grab" : "✓ Added", "ok");
  }

  // New Reddit: pinned to the post's top-right corner, in an empty line just above it. The post's own action bar
  // is inside a shadow root that changes often.
  function addChip(post) {
    if (post.previousElementSibling?.hasAttribute(MARK)) return;
    const holder = document.createElement("div");
    holder.setAttribute(MARK, "");
    holder.style.cssText = "position:relative;height:0;z-index:4;";
    if (post.slot) holder.slot = post.slot;
    const shadow = holder.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = `button { all: initial; position: absolute; top: 6px; right: 110px; font: 600 12px/1.2 -apple-system, BlinkMacSystemFont,
      "Segoe UI", sans-serif; color: #fff; background: #3b6ff5; border-radius: 99px; padding: 5px 10px; cursor: pointer; white-space: nowrap;
      max-width: 260px; overflow: hidden; text-overflow: ellipsis; box-shadow: 0 1px 4px rgba(0,0,0,.3); }
      button.ok { background: #19864a; } button.fail { background: #c43131; }`;
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "⬇ Grab";
    button.title = "Download this post with Grab";
    shadow.append(style, button);
    button.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (e.isTrusted) grab(post.getAttribute("permalink"), (text, state) => { button.textContent = text; button.className = state; button.title = text; });
    });
    post.before(holder);
  }

  // Old Reddit: a "grab" link in the post's own row of links (comments, share, save...)
  function addLink(thing) {
    const bar = thing.querySelector(":scope > .entry ul.flat-list.buttons");
    if (!bar || bar.querySelector(`[${MARK}]`)) return;
    const li = document.createElement("li");
    li.setAttribute(MARK, "");
    const a = document.createElement("a");
    a.href = "#";
    a.textContent = "grab";
    a.title = "Download this post with Grab";
    a.addEventListener("click", (e) => {
      e.preventDefault();
      if (e.isTrusted) grab(thing.getAttribute("data-permalink"), (text) => { a.textContent = text.toLowerCase(); a.title = text; });
    });
    li.appendChild(a);
    bar.appendChild(li);
  }

  function scan() {
    if (!on) { document.querySelectorAll(`[${MARK}]`).forEach((x) => x.remove()); return; }
    // a button whose post has gone (Reddit recycles posts as you scroll) goes too
    for (const holder of document.querySelectorAll(`div[${MARK}]`)) {
      if (!holder.nextElementSibling?.matches("shreddit-post[permalink]")) holder.remove();
    }
    for (const post of document.querySelectorAll("shreddit-post[permalink]")) if (!textOnly(post)) addChip(post);
    for (const thing of document.querySelectorAll(".thing.link[data-permalink]")) if (!textOnly(thing)) addLink(thing);
  }

  let queued = 0;
  const soon = () => { queued ||= setTimeout(() => { queued = 0; scan(); }, 150); };  // infinite scroll adds posts in bursts

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && changes.reddit) { on = changes.reddit.newValue !== false; scan(); }
  });
  chrome.storage.local.get("reddit").then(({ reddit }) => {
    on = reddit !== false;
    scan();
    new MutationObserver(soon).observe(document.documentElement,
      { childList: true, subtree: true, attributes: true, attributeFilter: ["permalink", "post-type"] });
  });
})();
