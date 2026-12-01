"""The GUI page in a real headless browser: queue reordering, Export, Import, the history switch and the picker."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import urllib.parse

import pytest
from test_web import get, gui, post, wait_jobs  # noqa: F401  (gui is a fixture)
from websockets.sync.client import connect

from grab.browser import _launch_browser, _open_page_ws, find_browser


class Page:
    """Just enough DevTools protocol to load the GUI, run JavaScript in it and collect its errors."""

    def __init__(self, ws_url):
        self.ws = connect(ws_url, max_size=50 * 2**20, open_timeout=10).__enter__()
        self.n, self.errors = 0, []
        self.call("Runtime.enable")

    def call(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=30))
            if msg.get("method") == "Runtime.exceptionThrown":
                self.errors.append(msg["params"]["exceptionDetails"])
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["result"]

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def wait(self, expr, what, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            v = self.js(expr)
            if v:
                return v
            time.sleep(0.2)
        shown = self.js("document.querySelector('#jobs').innerText.slice(0, 600)")
        problems = [e.get("exception", {}).get("description") or e.get("text") for e in self.errors]
        raise AssertionError(f"timed out waiting for {what}; the list shows: {shown!r}; page errors: {problems}")


@pytest.fixture
def page(gui):  # noqa: F811
    browser = find_browser()
    if not browser:
        pytest.skip("no Chromium-based browser installed")
    base = gui[0]
    with tempfile.TemporaryDirectory(prefix="grab-ui-test-", ignore_cleanup_errors=True) as profile:
        proc, port = _launch_browser(browser, profile, None)
        try:
            pg = Page(_open_page_ws(port, base))
            pg.call("Page.navigate", url=base)
            pg.wait("document.querySelector('#version') && document.querySelector('#version').textContent.length > 0", "the page to start")
            yield pg
            pg.ws.close()
        finally:
            proc.terminate()
            proc.wait(5)


TITLES = "[...document.querySelectorAll('#jobs .job .title')].map(e => e.textContent.slice(-3))"


def test_queue_buttons_reorder_the_list(page, gui, site):  # noqa: F811
    base, _, _ = gui
    post(base + "/api/prefs", {"prefs": {"workers": 1}})
    post(base + "/api/add", {"urls": f"{site}/slow/big.bin", "options": {"mode": "direct", "aria2": False}})  # one slow connection holds the only worker
    page.wait("!!document.querySelector('#jobs .job.running')", "the first download to start")
    post(base + "/api/add", {"urls": "\n".join(f"{site}/files/data.zip?n={n}" for n in (1, 2, 3))})
    page.wait("document.querySelectorAll('#jobs .job.queued').length === 3", "three waiting downloads")

    assert page.js(TITLES)[1:] == ["n=1", "n=2", "n=3"]
    row = lambda n: f"[...document.querySelectorAll('#jobs .job')].find(r => r.querySelector('.title').textContent.endsWith('n={n}'))"  # noqa: E731
    has = lambda n, act: page.js(f"!!{row(n)}.querySelector('[data-act={act}]')")  # noqa: E731
    assert [has(1, "top"), has(1, "bottom")] == [False, True]     # already first: only "back of the line"
    assert [has(2, "top"), has(2, "bottom")] == [True, True]
    assert [has(3, "top"), has(3, "bottom")] == [True, False]     # already last: only "front of the line"

    page.js(f"{row(3)}.querySelector('[data-act=top]').click()")
    page.wait(f"{TITLES}.slice(1).join() === 'n=3,n=1,n=2'", "the list to follow the new order")
    page.js(f"{row(3)}.querySelector('[data-act=bottom]').click()")
    page.wait(f"{TITLES}.slice(1).join() === 'n=1,n=2,n=3'", "the list to follow the old order again")
    assert not page.errors
    post(base + "/api/cancel", {})


def test_export_button_sends_the_current_tab_and_reports(page, gui, site):  # noqa: F811
    base, _, _ = gui
    assert page.js("document.querySelector('#exportLinks').hidden")          # nothing to export yet
    post(base + "/api/add", {"urls": f"{site}/files/data.zip\n{site}/nothing-here"})
    page.wait("!document.querySelector('#exportLinks').hidden", "the Export button")
    # the real endpoint would also reveal the file in Finder, so stand in for it and check what was asked
    page.js("""(() => { const real = window.fetch; window.fetch = (u, o) => String(u).startsWith('/api/export')
        ? (window.__asked = JSON.parse(o.body), Promise.resolve({json: async () => ({count: 2, path: '/tmp/grab-links-all-1.txt'})}))
        : real(u, o); })()""")
    page.js("document.querySelector('[data-f=failed]').click(); document.querySelector('#exportLinks').click()")
    page.wait("window.__asked", "the export request")
    assert page.js("window.__asked") == {"which": "failed", "reveal": True}
    page.wait("document.querySelector('#toast').textContent.startsWith('Saved 2 links')", "the confirmation")
    assert not page.errors


def test_import_button_puts_the_links_in_the_box(page):
    page.js("""(() => { const dt = new DataTransfer();
        dt.items.add(new File(["# my list\\nhttps://example.com/a.mp4\\nhttps://example.com/b.mp4\\n"], "list.txt", {type: "text/plain"}));
        const input = document.querySelector('#importFile'); input.files = dt.files; input.dispatchEvent(new Event('change')); })()""")
    page.wait("document.querySelector('#urls').value.includes('b.mp4')", "the links to appear in the box")
    assert page.js("document.querySelector('#count').textContent") == "2 links"
    page.js("""(() => { const dt = new DataTransfer(); dt.items.add(new File(["nothing to see"], "empty.txt"));
        const input = document.querySelector('#importFile'); input.files = dt.files; input.dispatchEvent(new Event('change')); })()""")
    page.wait("document.querySelector('#toast').textContent === 'No links found in that file'", "the warning")
    assert page.js("document.querySelector('#count').textContent") == "2 links"     # the box is untouched
    assert not page.errors


def test_history_checkbox_is_saved(page, gui):  # noqa: F811
    base, _, _ = gui
    assert page.js("document.querySelector('#keep_history').checked") is True      # on unless you turn it off
    page.js("document.querySelector('#keep_history').click()")
    deadline = time.time() + 10
    while get(base + "/api/config")["prefs"].get("keep_history") is not False:
        assert time.time() < deadline, "the setting was never saved"
        time.sleep(0.2)
    assert not page.errors


# ---- the picker ----

SUB = "https://www.reddit.com/r/pics/"

# stand in for the three endpoints (no real sites): what was asked is kept in window.__calls
STUB = """(() => {
  window.__calls = [];
  const real = window.fetch;
  const item = (n, title, kind, w, h) => ({id: String(n), url: `https://i.redd.it/${title}.${kind === "video" ? "mp4" : "jpg"}`,
    page: `https://www.reddit.com/r/pics/comments/${title}/x/`, kind, title, w, h, thumb: "", name: `${title}.jpg`, duration: kind === "video" ? 75 : null});
  const pages = {0: [item(1, "alpha", "image", 100, 80), item(2, "beta", "image", 800, 600), item(3, "gamma", "image", 1200, 900),
                     item(4, "delta", "image", null, null), item(5, "epsilon", "video", 1920, 1080), item(6, "zeta", "post", null, null)],
                 6: [item(7, "eta", "image", 900, 900)]};
  window.fetch = (u, o) => {
    const url = String(u), body = o?.body ? JSON.parse(o.body) : null;
    const reply = v => { window.__calls.push([url, body]); return Promise.resolve({json: async () => v}); };
    if (url === "/api/add") return reply(body.pick === false ? {added: 1} : {added: 0, pick: String(body.urls).split("\\n").filter(Boolean)});
    if (url === "/api/list") return reply(window.__listing || {kind: "list", source: body.url, title: "r/pics", site: "Reddit", listing: "L",
                                                               next: body.start ? null : 6, items: pages[body.start]});
    if (url === "/api/add_picked") return reply({added: body.items.length, id: 1});
    return real(u, o);
  };
})()"""

TICKED = "[...document.querySelectorAll('#pkGrid .pktile.on')].map(t => t.getAttribute('aria-label'))"
SHOWN = "[...document.querySelectorAll('#pkGrid .pktile')].filter(t => !t.hidden).map(t => t.getAttribute('aria-label'))"
OPEN = "document.querySelector('#picker').open"


def asked(page, path):
    return [body for url, body in page.js("window.__calls") if url == path]


def click(page, selector, modifiers=0):
    x, y = page.js(f"(() => {{ const e = document.querySelector({json.dumps(selector)}); e.scrollIntoView({{block: 'nearest'}}); "
                   "const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()")
    for kind in ("mousePressed", "mouseReleased"):
        page.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1, modifiers=modifiers)


def press(page, key, code, vk, modifiers=0, text=""):
    page.call("Input.dispatchKeyEvent", type="keyDown", key=key, code=code, windowsVirtualKeyCode=vk, modifiers=modifiers,
              **({"text": text} if text else {}))
    page.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk, modifiers=modifiers)


def tile(n):
    return f'#pkGrid .pktile[data-n="{n}"]'


def paste_and_download(page, text=SUB):
    page.js(f"(() => {{ const t = document.querySelector('#urls'); t.value = {json.dumps(text)}; t.dispatchEvent(new Event('input')); }})()")
    page.js("document.querySelector('#go').click()")
    page.wait(f"{OPEN} && document.querySelectorAll('#pkGrid .pktile').length === 6", "the picker with its items")


def test_download_on_a_subreddit_opens_the_picker_and_gets_only_what_you_tick(page):
    page.js(STUB)
    paste_and_download(page)
    assert page.js(TICKED) == [] and page.js("document.querySelector('#pkGo').disabled")       # nothing starts ticked
    assert page.js("document.querySelector('#pkTitle').textContent") == "r/pics"
    assert page.js("document.querySelector('#pkSub').textContent") == "Reddit · Showing 6"
    assert page.js("document.querySelector('#urls').value") == "" and asked(page, "/api/add_picked") == []

    click(page, tile(0))
    click(page, tile(2), modifiers=8)                                                          # Shift: the range
    assert page.js(TICKED) == ["alpha", "beta", "gamma"]
    click(page, tile(1))                                                                       # click again: untick
    assert page.js(TICKED) == ["alpha", "gamma"] and page.js("document.querySelector('#pkGo').textContent") == "Download 2 selected"

    pick = lambda sel, value: page.js(f"(() => {{ const e = document.querySelector('{sel}'); e.value = '{value}'; "  # noqa: E731
                                      "e.dispatchEvent(new Event(e.tagName === 'SELECT' ? 'change' : 'input')); })()")
    page.js("document.querySelector('#pkKind [data-k=video]').click()")
    assert page.js(SHOWN) == ["epsilon"]
    page.js("document.querySelector('#pkKind [data-k=image]').click()")
    assert page.js(SHOWN) == ["alpha", "beta", "gamma", "delta"]
    page.js("document.querySelector('#pkKind [data-k=all]').click()")
    pick("#pkMin", "500")
    assert page.js(SHOWN) == ["beta", "gamma", "delta", "epsilon", "zeta"]                     # unknown sizes pass
    assert "1 of them hidden" in page.js("document.querySelector('#pkHidden').textContent")
    pick("#pkQ", "ta")
    assert page.js(SHOWN) == ["beta", "delta", "zeta"]
    page.js("document.querySelector('#pkAll').click()")                                        # only what is shown
    assert page.js(TICKED) == ["alpha", "beta", "gamma", "delta", "zeta"]
    pick("#pkQ", "")
    pick("#pkMin", "0")

    page.js("document.querySelector('#pkMore').click()")
    page.wait("document.querySelectorAll('#pkGrid .pktile').length === 7", "the next page")
    assert asked(page, "/api/list")[-1]["start"] == 6 and asked(page, "/api/list")[-1]["listing"] == "L"
    assert page.js("document.querySelector('#pkMore').hidden") and len(page.js(TICKED)) == 5    # ticks stay

    click(page, tile(3))                                                                       # untick delta
    click(page, "#pkGo")
    page.wait(f"!{OPEN}", "the picker to close")
    (sent,) = asked(page, "/api/add_picked")
    assert [i["url"].rsplit("/", 1)[-1] for i in sent["items"]] == ["alpha.jpg", "beta.jpg", "gamma.jpg", "zeta.jpg"]
    assert sent["items"][0] == {"url": "https://i.redd.it/alpha.jpg", "page": "https://www.reddit.com/r/pics/comments/alpha/x/",
                                "kind": "image", "name": "alpha.jpg"}
    assert (sent["source"], sent["title"], sent["options"]["mode"]) == (SUB, "r/pics", "auto")
    page.wait("document.querySelector('#toast').textContent === 'Added 4 picked'", "the confirmation")
    assert page.js("document.querySelector('#urls').value") == ""
    assert not page.errors


def test_picker_keys_escape_and_download_all(page):
    page.js(STUB)
    paste_and_download(page)
    press(page, "ArrowRight", "ArrowRight", 39)                      # nothing focused yet: the first tile
    press(page, "ArrowRight", "ArrowRight", 39)
    assert page.js("document.activeElement.getAttribute('aria-label')") == "beta"
    press(page, " ", "Space", 32, text=" ")
    assert page.js(TICKED) == ["beta"]
    press(page, "ArrowDown", "ArrowDown", 40)
    assert page.js("document.activeElement.getAttribute('aria-label')") != "beta"
    press(page, "a", "KeyA", 65, modifiers=4)                        # ⌘A
    assert len(page.js(TICKED)) == 6
    press(page, "a", "KeyA", 65, modifiers=2)                        # Ctrl+A on other systems
    assert len(page.js(TICKED)) == 6 and page.js("String(getSelection())") == ""

    press(page, "Escape", "Escape", 27)
    page.wait(f"!{OPEN}", "Esc to close the picker")
    page.wait(f"document.querySelector('#urls').value.trim() === '{SUB}'", "the pasted link to come back")
    assert asked(page, "/api/add_picked") == []

    paste_and_download(page)
    assert page.js(TICKED) == []                                     # a fresh start
    press(page, "Enter", "Enter", 13, text="\r")                     # nothing ticked: nothing happens
    assert page.js(OPEN) and asked(page, "/api/add_picked") == []
    click(page, tile(4))
    press(page, "Enter", "Enter", 13, text="\r")
    page.wait(f"!{OPEN}", "Enter to download")
    assert [i["kind"] for i in asked(page, "/api/add_picked")[-1]["items"]] == ["video"]

    paste_and_download(page)
    page.js("document.querySelector('#pkEverything').click()")
    page.wait(f"!{OPEN}", "Download all to close the picker")
    assert (asked(page, "/api/add")[-1]["urls"], asked(page, "/api/add")[-1]["pick"]) == (SUB, False)
    assert not page.errors


def test_picker_takes_several_links_in_turn_and_reports_errors(page):
    page.js(STUB)
    paste_and_download(page, f"{SUB}\nhttps://x.com/nasa")
    assert page.js("document.querySelector('#pkSub').textContent").endswith("Link 1 of 2")
    page.js("""window.__listing = {kind: 'error', error: '[twitter] login required', tip: 'pick your browser', needs_login: true}""")
    page.js("document.querySelector('#pkSkip').click()")
    page.wait("document.querySelector('#pkMsg').textContent.includes('[twitter] login required')", "the error")
    assert "pick your browser" in page.js("document.querySelector('#pkMsg').textContent")
    assert page.js("document.querySelector('#pkSub').textContent") == "Link 2 of 2" and page.js("document.querySelector('#pkSkip').hidden")
    page.js("window.__listing = null; document.querySelector('#pkRetry').click()")
    page.wait("document.querySelectorAll('#pkGrid .pktile').length === 6", "the retry to work")
    page.js("document.querySelector('#pkClose').click()")
    page.wait(f"!{OPEN}", "the close button")
    # a link with one thing in it is simply downloaded
    page.js("window.__listing = {kind: 'single', source: 'x', items: []}; window.grabPick(['https://imgur.com/abc123'])")
    page.wait(f"!{OPEN}", "the single item to download itself")
    assert asked(page, "/api/add")[-1] == {**asked(page, "/api/add")[-1], "urls": "https://imgur.com/abc123", "pick": False}
    assert not page.errors


def test_entry_points_the_setting_and_a_link_from_a_stranger(page, gui):  # noqa: F811
    base, _, _ = gui
    page.js(STUB)
    key = get(base + "/api/config")["send_key"]
    quoted = urllib.parse.quote(SUB, safe="")
    page.js(f"location.hash = '#pick={quoted}'")                      # a link some website made: only offered
    page.wait("!document.querySelector('#banner').hidden", "the banner")
    assert not page.js(OPEN) and asked(page, "/api/list") == []
    page.js("document.querySelector('#bannerX').click()")
    page.js(f"location.hash = '#pick={quoted}&key={key}'")            # from your bookmarklet or extension
    page.wait(f"{OPEN} && document.querySelectorAll('#pkGrid .pktile').length === 6", "the picker")
    assert page.js("location.hash") == ""
    page.js("document.querySelector('#pkClose').click()")
    page.wait(f"!{OPEN}", "closed")

    assert page.js("document.querySelector('#pick_first').checked") is True
    page.js("document.querySelector('#pick_first').click()")
    page.js(f"(() => {{ document.querySelector('#urls').value = '{SUB}'; document.querySelector('#go').click(); }})()")
    page.wait("window.__calls.filter(c => c[0] === '/api/add').length === 1", "the add")
    assert asked(page, "/api/add")[-1]["pick"] is False and not page.js(OPEN)
    deadline = time.time() + 10
    while get(base + "/api/config")["prefs"].get("pick_first") is not False:
        assert time.time() < deadline, "the setting was never saved"
        time.sleep(0.2)
    assert not page.errors


def test_picking_from_a_real_list_saves_just_those_files(page, gui, site):  # noqa: F811
    base, _, tmp = gui
    page.js(f"window.grabPick('{site}/files_index.html')")
    page.wait("document.querySelectorAll('#pkGrid .pktile').length === 3", "the real listing")
    click(page, tile(0))
    click(page, tile(2))
    click(page, "#pkGo")
    page.wait(f"!{OPEN}", "the download to be accepted")
    jobs = wait_jobs(base)
    assert all(j["status"] == "done" for j in jobs), [(j["url"], j["error"]) for j in jobs]
    assert sorted(f.name for f in (tmp / "dl").rglob("*") if f.is_file() and not f.name.startswith(".")) == ["data.zip", "ep1.mp4"]
    assert not page.errors
