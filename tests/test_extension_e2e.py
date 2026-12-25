"""End-to-end: the Stream Catcher extension in a real Chromium browser, talking to a real Grab.

A headless Helium/Chromium loads the extension, opens the local test site's player page (which plays
an MP4 and an HLS stream whose video bytes need the page as Referer), and we check through the
DevTools protocol that the extension found the right streams, that its popup renders, and that
sending them makes Grab download playable files named after the page.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import _Site, duration

EXT_DIR = Path(os.environ.get("GRAB_EXT_DIR") or Path(__file__).resolve().parent.parent / "browser-extension")
EXT_ID = "hejmghgkkgadcieojoganellldeehhog"
BROWSERS = [  # branded Google Chrome no longer allows --load-extension, Chromium builds do
    "/Applications/Helium.app/Contents/MacOS/Helium",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _browser() -> str:
    for b in BROWSERS:
        if os.path.exists(b):
            return b
    pytest.skip("no Chromium-based browser that can load extensions (Helium, Chromium, Brave)")


class CDP:
    """Minimal Chrome DevTools Protocol client (websockets comes with yt-dlp)."""

    def __init__(self, ws_url):
        from websockets.sync.client import connect
        self.ws = connect(ws_url, max_size=50 * 2**20, open_timeout=10).__enter__()
        self.n = 0
        self.events = []

    def call(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=30))
            if "method" in msg:
                self.events.append(msg)
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg["result"]

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def close(self):
        self.ws.close()


def _targets(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
        return json.load(r)


def _wait(fn, timeout=30, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def grab_server(tmp_path):
    proc = subprocess.Popen([sys.executable, "-m", "grab.web", "--no-browser", "--port", str(_free_port()), "--no-auto-update",
                             "--state-dir", str(tmp_path / "state"), "--out", str(tmp_path / "dl")],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    port = int(re.search(r":(\d+)/", proc.stdout.readline()).group(1))
    yield port, tmp_path / "dl"
    proc.send_signal(signal.SIGTERM)
    proc.wait(10)


@contextlib.contextmanager
def _running_browser(tmp_path, *extra):
    exe, dbg = _browser(), _free_port()
    # whatever the browser downloads lands here, never in your Downloads folder
    prefs = tmp_path / "profile" / "Default" / "Preferences"
    if not prefs.exists():
        prefs.parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "downloads").mkdir(exist_ok=True)
        prefs.write_text(json.dumps({"download": {"default_directory": str(tmp_path / "downloads"), "prompt_for_download": False,
                                                  "directory_upgrade": True}, "savefile": {"default_directory": str(tmp_path / "downloads")}}))
    proc = subprocess.Popen([exe, "--headless=new", f"--remote-debugging-port={dbg}", f"--user-data-dir={tmp_path / 'profile'}",
                             f"--load-extension={EXT_DIR}", f"--disable-extensions-except={EXT_DIR}",
                             "--no-first-run", "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required",
                             *extra, *(["--enable-logging=stderr", "--v=0"] if os.environ.get("GRAB_BROWSER_LOG") else []), "about:blank"],
                            stdout=subprocess.DEVNULL,
                            stderr=open(os.environ["GRAB_BROWSER_LOG"], "w") if os.environ.get("GRAB_BROWSER_LOG") else subprocess.DEVNULL)
    try:
        _wait(lambda: _try_targets(dbg), 20, "browser to start")
        sw = _wait(lambda: next((t for t in _targets(dbg) if t["type"] == "service_worker" and EXT_ID in t["url"]), None),
                   20, "extension service worker (is the extension loading?)")
        yield dbg, sw
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture
def browser(tmp_path, site):
    with _running_browser(tmp_path) as running:
        yield running


def _try_targets(port):
    try:
        return _targets(port) is not None
    except (urllib.error.URLError, ConnectionError, OSError):
        return False


def test_keyboard_shortcut_sends_the_current_page(site, browser, grab_server):
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")  # talk to the test Grab, not your real one
    assert sw.js("grabCatcher.findGrab()") == grab_port

    # the shortcut is registered (a user can move it at chrome://extensions/shortcuts)
    command = sw.js("chrome.commands.getAll().then(cs => cs.find(c => c.name === 'download-page'))")
    assert command and command["shortcut"] and "Grab" in command["description"]   # shown as ⌥⇧G on a Mac
    assert sw.js("chrome.runtime.getManifest().commands['download-page'].suggested_key.default") == "Alt+Shift+G"

    page_url = f"{site}/player.html"
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    b.call("Target.createTarget", url=page_url)
    tab = _wait(lambda: sw.js(f"chrome.tabs.query({{}}).then(ts => ts.find(t => t.url === '{page_url}' && t.title))"), 15, "the page to load")

    # what the keystroke runs: the page and its title go to Grab, and the icon confirms it
    assert sw.js(f"grabCatcher.quickDownload({json.dumps(tab)})") == {"ok": True, "via": "grab"}
    assert sw.js(f"chrome.action.getBadgeText({{tabId: {tab['id']}}})") == "✓"

    def queued():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/jobs") as r:
            return [j for j in json.load(r)["jobs"] if j["url"] == page_url]
    _wait(lambda: len(queued()) == 1, 20, "Grab to receive the page")

    # browser pages can't be downloaded: nothing is sent
    r = sw.js("grabCatcher.quickDownload({id: 1, url: 'chrome://extensions', title: 'Extensions'})")
    assert r["ok"] is False and len(queued()) == 1
    for c in (b, sw):
        c.close()


def test_videos_that_used_to_slip_past_are_found(site, browser, grab_server):
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")  # talk to the test Grab, not your real one
    assert sw.js("grabCatcher.findGrab()") == grab_port
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])

    def state(path):
        tabs = json.loads(sw.js("JSON.stringify([...grabCatcher.tabs.entries()])"))
        return next(({"id": i, **t} for i, t in tabs if t.get("page", "").startswith(f"{site}{path}")), None)

    def open_page(path):
        b.call("Target.createTarget", url=f"{site}{path}")
        return _wait(lambda: state(path), 15, f"{path} to load")

    # 1. a signed CDN link: no extension, and the server only says application/octet-stream
    page = open_page("/octet.html")
    found = _wait(lambda: [i for i in state("/octet.html")["items"] if not i["hidden"]], 20, "the unlabelled video to be found")
    assert found[0]["kind"] == "Video" and found[0]["direct"] is True and found[0]["size"] > 10_000_000
    assert sw.js(f"chrome.action.getBadgeText({{tabId: {page['id']}}})") == "1"
    r = sw.js(f"grabCatcher.send({{url: {json.dumps(found[0]['url'])}, page: {json.dumps(site + '/octet.html')}, "
              f"title: 'Octet page', direct: {json.dumps(found[0]['direct'])}}})")
    assert r == {"ok": True, "via": "grab"}, r

    def jobs():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/jobs") as r:
            js = json.load(r)["jobs"]
        return js if js and all(j["status"] in ("done", "error", "skipped") for j in js) else None
    (job,) = _wait(jobs, 60, "Grab to download it")
    assert job["status"] == "done", (job["error"], job["log"])
    f = Path(job["files"][-1])
    assert f.name == "Octet page.mp4" and duration(f) > 5          # named by the page, and by what the file turned out to be

    # 2. a whole video that happens to be called part1.mp4 is not "a piece of a stream"
    open_page("/parts.html")
    found = _wait(lambda: [i for i in state("/parts.html")["items"] if not i["hidden"]], 20, "video_part1.mp4 to be found")
    assert found[0]["kind"] == "MP4" and found[0]["url"].endswith("/parts/video_part1.mp4") and "direct" in found[0] and not found[0]["direct"]

    # 3. the page rewrites its #hash while playing: that's still the same page, so what was found stays
    open_page("/hash.html")
    _wait(lambda: state("/hash.html")["items"], 20, "the video on the hash page")
    _wait(lambda: state("/hash.html")["page"].endswith("#t=5"), 20, "the page to change its #hash")
    assert [i["url"].split("/")[-1] for i in state("/hash.html")["items"]] == ["clip.mp4"]

    # 4. only a tiny preview and stream pieces: not offered, but "show everything" lists them, with the reason
    pre = open_page("/previews.html")
    _wait(lambda: state("/previews.html").get("other") and state("/previews.html").get("pieces"), 20, "the near-misses to be noted")
    assert not [i for i in state("/previews.html")["items"] if not i["hidden"]]
    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={pre['id']}")["targetId"]
    pt = _wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")
    pc = CDP(pt["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("!!document.querySelector('#more') && !document.querySelector('#more').hidden"), 10, "the 'show everything' link")
    assert "(1)" in pc.js("document.querySelector('#showAll').textContent")
    assert pc.js("document.querySelector('#otherList').hidden")                       # closed until asked for
    pc.js("document.querySelector('#showAll').click()")
    assert pc.js("document.querySelectorAll('#otherList .item').length") == 1
    assert "Under 400 KB" in pc.js("document.querySelector('#otherList .why').textContent")
    assert "tiny-preview.mp4" in pc.js("document.querySelector('#otherList .u').textContent")
    assert "1 piece of streams" in pc.js("document.querySelector('#otherList .note').textContent")

    # 5. a stream the page's own service worker fetched (no tab on the request): it belongs to the page's tab
    open_page("/sw_page.html")
    found = _wait(lambda: [i for i in state("/sw_page.html")["items"] if not i["hidden"]], 20, "the worker's stream")
    assert found[0]["kind"] == "HLS" and "from=worker" in found[0]["url"]

    # 6. a playlist named only in the query, from a server that calls it text/plain: read, and kept
    open_page("/query.html")
    found = _wait(lambda: [i for i in state("/query.html")["items"] if not i["hidden"] and i.get("inspected")], 20, "the query-named playlist")
    assert found[0]["kind"] == "HLS" and found[0]["maxHeight"] == 360
    for c in (pc, b, sw):
        c.close()


def test_extension_finds_streams_and_grab_downloads_them(site, browser, grab_server, tmp_path):
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")  # talk to the test Grab, not your real one
    assert sw.js("grabCatcher.findGrab()") == grab_port
    with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/config") as r:
        key = json.load(r)["send_key"]
    _wait(lambda: sw.js("chrome.storage.local.get('grabKey').then(r => r.grabKey)") == key, 10, "extension to receive Grab's key")

    # open the player page in a new tab, like a user would
    page_url = f"{site}/player.html"
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        browser_ws = json.load(r)["webSocketDebuggerUrl"]
    b = CDP(browser_ws)
    b.call("Target.createTarget", url=page_url)

    # the extension should list the HLS master (with its resolution) and the MP4, but not the preview clip
    def found():
        tabs = sw.js("JSON.stringify([...grabCatcher.tabs.values()])")
        items = [i for t in json.loads(tabs) for i in t["items"] if not i.get("hidden")]
        urls = {i["url"].split("/")[-1]: i for i in items}
        return urls if {"master.m3u8", "clip.mp4"} <= urls.keys() and urls["master.m3u8"].get("maxHeight") else None
    items = _wait(found, 30, "the extension to detect the page's streams")
    assert items["master.m3u8"]["kind"] == "HLS" and items["master.m3u8"]["maxHeight"] == 360
    _wait(lambda: found()["master.m3u8"].get("duration"), 10, "HLS duration")
    assert 5 < found()["master.m3u8"]["duration"] < 7  # read from the 360p playlist
    assert items["clip.mp4"]["kind"] == "MP4" and items["clip.mp4"]["size"] > 10_000_000
    assert "tiny-preview.mp4" not in items          # ignored: too small to be a real video
    assert "index.m3u8" not in items                # hidden: it's a quality level of master.m3u8

    # the toolbar badge shows how many streams were found
    tab_id = sw.js(f"chrome.tabs.query({{}}).then(ts => ts.find(t => t.url === '{page_url}').id)")
    assert sw.js(f"chrome.action.getBadgeText({{tabId: {tab_id}}})") == "2"

    # the popup lists them (screenshot saved next to the test output for a visual check)
    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}")["targetId"]
    pt = _wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")
    pc = CDP(pt["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("document.querySelectorAll('#list .item').length") == 2, 10, "popup to list 2 streams")
    assert "connected" in pc.js("document.querySelector('#conn').textContent")
    assert "My Test Video Page" in pc.js("document.querySelector('#ptitle').textContent")
    import base64
    pc.call("Emulation.setDeviceMetricsOverride", width=380, height=420, deviceScaleFactor=2, mobile=False)
    shot = pc.call("Page.captureScreenshot", format="png")["data"]
    (tmp_path / "popup.png").write_bytes(base64.b64decode(shot))
    os.environ["GRAB_POPUP_SHOT"] = str(tmp_path / "popup.png")

    # press Download on both (the same call the popup button makes)
    for name in ("master.m3u8", "clip.mp4"):
        r = sw.js(f"grabCatcher.send({{url: {json.dumps(items[name]['url'])}, page: {json.dumps(page_url)}, title: 'My Test Video Page'}})")
        assert r == {"ok": True, "via": "grab"}, r

    # Grab downloads both - which only works because the extension passed the page as Referer
    def jobs():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/jobs") as r:
            js = json.load(r)["jobs"]
        return js if len(js) == 2 and all(j["status"] in ("done", "error") for j in js) else None
    done = _wait(jobs, 90, "Grab to finish both downloads")
    assert [j["status"] for j in done] == ["done", "done"], [j["error"] for j in done]
    for j in done:
        f = Path(j["files"][-1])
        assert f.parent == out / "127.0.0.1"                          # the page's site folder
        assert f.name.startswith("My Test Video Page [") and f.suffix == ".mp4"  # named after the page
        assert j["title"] == "My Test Video Page"
        assert duration(f) > 5
    for c in (pc, b, sw):
        c.close()


def test_auto_download_sends_what_the_page_plays_once(site, browser, grab_server):
    """Auto-download: off by default; switched on, the page's video goes to Grab by itself (waiting while
    Grab isn't running), and opening the page again doesn't download it twice."""
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    page_url = f"{site}/player.html"

    def jobs():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/jobs") as r:
            return json.load(r)["jobs"]

    def found():
        items = [i for t in json.loads(sw.js("JSON.stringify([...grabCatcher.tabs.values()])")) for i in t["items"]
                 if not i.get("hidden") and i.get("inspected", not i["manifest"])]
        return len(items) >= 2

    # off by default: the page plays, the extension lists its streams, nothing is downloaded
    b.call("Target.createTarget", url=page_url)
    _wait(found, 30, "the extension to detect the page's streams")
    time.sleep(4)
    assert jobs() == []
    tab_id = sw.js(f"chrome.tabs.query({{}}).then(ts => ts.find(t => t.url === '{page_url}').id)")

    # switched on while Grab isn't running: what the page already played waits in the extension
    sw.js(f"chrome.storage.local.set({{ports: [{_free_port()}]}})")
    status = sw.js(f"grabCatcher.setAuto({{tabId: {tab_id}, page: '{page_url}', site: true}})")
    assert status["on"] and status["site"] == "127.0.0.1" and not status["all"]
    pending = _wait(lambda: (lambda p: p if len(p) == 2 else None)(
        sw.js("chrome.storage.local.get('autoPending').then(r => r.autoPending || [])")), 20, "two videos to wait for Grab")
    assert {p["url"].rsplit("/", 1)[-1] for p in pending} == {"master.m3u8", "clip.mp4"}  # not the preview or the 360p level
    assert all(p["page"] == page_url and p["title"] == "My Test Video Page" for p in pending)
    assert jobs() == []

    # Grab is back: they go, and download like a click would have
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")
    assert sw.js("grabCatcher.findGrab()") == grab_port

    def finished():
        js = jobs()
        return js if len(js) == 2 and all(j["status"] in ("done", "error") for j in js) else None
    done = _wait(finished, 90, "Grab to finish the auto-downloads")
    assert [j["status"] for j in done] == ["done", "done"], [j["error"] for j in done]
    assert all(Path(j["files"][-1]).parent == out / "127.0.0.1" and j["title"] == "My Test Video Page" for j in done)
    assert sw.js("chrome.storage.local.get('autoPending').then(r => r.autoPending.length)") == 0

    # the same page again: the extension remembers these videos...
    b.call("Target.createTarget", url=page_url)
    time.sleep(7)
    assert len(jobs()) == 2
    # ...and if it forgot, Grab still wouldn't fetch them twice
    sw.js("chrome.storage.local.remove('autoSeen')")
    b.call("Target.createTarget", url=page_url)
    time.sleep(7)
    assert len(jobs()) == 2
    assert sw.js("chrome.storage.local.get('autoError').then(r => r.autoError)") == ""
    b.close()
    sw.close()


def test_everything_on_the_page(site, browser, grab_server, tmp_path):
    """The popup's "Everything on page": finds the page's pictures and videos (full-size and lazy ones too),
    hides icons, and Grab saves the ticked ones in a folder named after the page, each under its own name."""
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    page_url = f"{site}/gallery.html"
    b.call("Target.createTarget", url=page_url)
    tab_id = _wait(lambda: sw.js(f"chrome.tabs.query({{}}).then(ts => (ts.find(t => t.url === '{page_url}' && t.status === 'complete') || {{}}).id)"),
                   20, "the gallery page to load")
    time.sleep(1)  # the video's size arrives just after the page

    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}")["targetId"]
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("!!document.querySelector('#scanBtn') && !document.querySelector('#scanBtn').disabled"), 10, "popup")
    pc.js("document.querySelector('#scanBtn').click()")
    names = lambda: pc.js("[...document.querySelectorAll('.tile')].map(t => t.dataset.url.split('/').pop())")  # noqa: E731
    expect = {"big.png", "wide.jpg", "lazy.jpg", "large.jpg", "image.jpg", "noext?format=png", "bg.jpg", "ep1.mp4"}
    _wait(lambda: expect <= {n for n in names()}, 15, "the popup to list the page's pictures and video")
    shown = names()
    assert "icon.png" not in shown and "thumb.jpg" not in shown and "small.jpg" not in shown  # icon; smaller copies
    assert len(shown) == 9 and shown.count("image.jpg") == 2
    assert pc.js("document.querySelector('#main, .page').hidden") and not pc.js("document.querySelector('#everything').hidden")

    pc.js("document.querySelector('#minSize').value = '0'; document.querySelector('#minSize').dispatchEvent(new Event('change'))")
    assert "icon.png" in names()                                      # any size: the icon too
    pc.js("document.querySelector('#minSize').value = '200'; document.querySelector('#minSize').dispatchEvent(new Event('change'))")
    pc.js("document.querySelector('[data-k=video]').click()")
    assert names() == ["ep1.mp4"]
    pc.js("document.querySelector('[data-k=all]').click()")
    assert pc.js("document.querySelectorAll('.tile.on').length") == 0                                      # you pick
    assert pc.js("document.querySelector('#getSel').disabled") and pc.js("document.querySelector('#getSel').textContent") == "Download"
    pc.js("document.querySelector('#selAll').click()")
    assert pc.js("document.querySelector('#getSel').textContent") == "Download 9"
    pc.js("[...document.querySelectorAll('.tile')].find(t => t.dataset.url.endsWith('bg.jpg')).click()")  # untick one
    assert pc.js("document.querySelector('#getSel').textContent") == "Download 8"
    import base64
    pc.call("Emulation.setDeviceMetricsOverride", width=380, height=560, deviceScaleFactor=2, mobile=False)
    (tmp_path / "everything.png").write_bytes(base64.b64decode(pc.call("Page.captureScreenshot", format="png")["data"]))
    pc.js("document.querySelector('#getSel').click()")
    _wait(lambda: pc.js("document.querySelector('#getSel').textContent") == "Added 8 ✓", 10, "Grab to take them")

    def finished():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/jobs") as r:
            js = json.load(r)["jobs"]
        kids = [j for j in js if j["parent"]]
        return js if len(kids) == 8 and all(j["status"] in ("done", "error", "skipped") for j in kids) else None
    jobs = _wait(finished, 60, "Grab to download them")
    (group,) = [j for j in jobs if not j["parent"]]
    assert group["title"] == "8 files from Holiday Photos" and group["children"] == 8
    assert all(j["status"] == "done" for j in jobs if j["parent"]), [
        (j["url"], j["status"], j["error"]) for j in jobs if j["parent"] and j["status"] != "done"]
    folder = out / "127.0.0.1" / "Holiday Photos"
    assert {f.name for f in folder.iterdir()} == {"big.png", "wide.jpg", "lazy.jpg", "large.jpg", "image.jpg", "image (2).jpg",
                                                  "noext.png", "ep1.mp4"}
    assert (folder / "image.jpg").read_bytes() != (folder / "image (2).jpg").read_bytes()  # two pictures, both kept
    for c in (pc, b, sw):
        c.close()


def test_crawl_plays_every_video_and_sends_them(site, browser, grab_server, tmp_path):
    """The popup's Crawl: scrolls the page so the lazy thumbnail appears, clicks each player twice (the first
    click only shows it), catches a playlist whose server calls it text/plain, visits the thumbnail's video page
    and the page's links (same site only, never "Log out"), and Grab downloads every video it found."""
    from conftest import SITE_HITS
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = _connect(sw_target, grab_port)
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    page_url = f"{site}/crawl.html"
    b.call("Target.createTarget", url=page_url)
    tab_id = _wait(lambda: sw.js(f"chrome.tabs.query({{}}).then(ts => (ts.find(t => t.url === '{page_url}' && t.status === 'complete') || {{}}).id)"),
                   20, "the crawl page to load")
    SITE_HITS.clear()

    # start it from the popup (in a window of its own, so the crawled tab stays in front, as it would for you)
    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}", newWindow=True)["targetId"]
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("document.querySelector('#cHost')?.textContent") == "127.0.0.1", 10, "the popup to set itself up")
    _wait(lambda: pc.js("document.body?.dataset.crawlReady") == "1", 10, "the crawl settings to load")
    pc.js("document.querySelector('#cBrowser').click()")  # this one checks what Grab gets: plain files go to Grab too
    assert not pc.js("document.querySelector('#cBrowser').checked")
    pc.js("document.querySelector('#cFollow').click()")
    assert not pc.js("document.querySelector('#cOpts').hidden")
    pc.js("document.querySelector('#cDepth').value = '1'; document.querySelector('#cMax').value = '10'")
    pc.js("document.querySelector('#cStart').click()")
    _wait(lambda: pc.js("!document.querySelector('#cStop').hidden"), 10, "the crawl to start")
    pc.close()
    b.call("Target.closeTarget", targetId=popup)  # the popup closes when you click away; the crawl goes on

    status = _wait(lambda: (lambda c: c if c and not c.get("running") else None)(sw.js("grabCatcher.crawlStatus()")),
                   150, "the crawl to finish")
    assert status["step"] == "Done", status
    assert status["clicked"] >= 3 and status["pages"] == 3, status       # crawl page, its video page, the About page
    assert "/crawl_video.html" in SITE_HITS and "/page.html" in SITE_HITS
    assert "/logout" not in SITE_HITS                                     # never opened
    assert "/vague/stream" in SITE_HITS                                   # the second click started episode two

    def finished():
        js = _jobs(grab_port)
        kids = [j for j in js if j["parent"]]
        return js if len(kids) >= 3 and all(j["status"] in ("done", "error", "skipped") for j in kids) else None
    jobs = _wait(finished, 120, "Grab to download what the crawl found")
    groups = {j["title"] for j in jobs if not j["parent"]}
    assert any(t.endswith("crawled from Crawl Me") for t in groups), groups
    assert any(t.endswith("crawled from Crawl Video Page") for t in groups), groups
    kids = [j for j in jobs if j["parent"]]
    assert all(j["status"] == "done" for j in kids), [(j["url"], j["status"], j["error"]) for j in kids if j["status"] != "done"]
    urls = {urllib.parse.urlparse(j["url"]).path for j in kids}
    assert {"/files/clip.mp4", "/vague/stream", "/files/vp9.webm"} <= urls, urls
    files = [f for f in (out / "127.0.0.1").rglob("*") if f.is_file()]
    assert len(files) >= 3 and all(duration(f) > 1 for f in files if f.suffix in (".mp4", ".webm", ".mkv")), files

    # the popup shows how it went
    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}", newWindow=True)["targetId"]
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")["webSocketDebuggerUrl"])
    info = _wait(lambda: (lambda t: t if t.startswith("Done") else None)(pc.js("document.querySelector('#cInfo')?.textContent || ''")), 10, "crawl status")
    assert "3 pages" in info and "sent to Grab" in info
    for c in (pc, b, sw):
        c.close()


def test_crawl_presses_each_videos_download_button_like_a_person(site, browser, grab_server, tmp_path):
    """The crawl as on a site where you click a video, then its Download button: the players and buttons only
    answer real clicks, the download needs the page's cookie and the page as Referer (so only a normal browser
    download gets it), one Download opens a menu of qualities, "Download our app" is left alone, a "Load more"
    button and the next page are gone through, and a Download link that gives an empty file is reported, not kept."""
    from conftest import SITE_HITS
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    sw.call("Runtime.enable")
    sw.call("Inspector.enable")
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    page_url = f"{site}/dl.html"
    b.call("Target.createTarget", url=page_url)
    tab_id = _wait(lambda: sw.js(f"chrome.tabs.query({{}}).then(ts => (ts.find(t => t.url === '{page_url}' && t.status === 'complete') || {{}}).id)"),
                   20, "the feed to load")
    SITE_HITS.clear()

    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}", newWindow=True)["targetId"]
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("document.body?.dataset.crawlReady") == "1", 10, "the crawl settings to load")
    # the defaults: the site's Download button, the browser's own downloads, real clicks
    assert pc.js("['#cButtons', '#cBrowser', '#cReal'].every(s => document.querySelector(s).checked)")
    pc.js("document.querySelector('#cNext').click()")
    assert not pc.js("document.querySelector('#cOpts').hidden")
    pc.js("document.querySelector('#cStart').click()")
    _wait(lambda: pc.js("!document.querySelector('#cStop').hidden"), 10, "the crawl to start")
    pc.close()
    b.call("Target.closeTarget", targetId=popup)

    try:
        status = _wait(lambda: (lambda c: c if c and not c.get("running") else None)(sw.js("grabCatcher.crawlStatus()")),
                       240, "the crawl to finish")
    except TimeoutError:
        diag = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/report.html")["targetId"]
        dc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == diag), None), 10, "report")["webSocketDebuggerUrl"])
        time.sleep(1)
        last = dc.js("Promise.all([chrome.storage.session.get('crawl'), chrome.storage.local.get('crawlLog')]).then(JSON.stringify)")
        raise AssertionError(("DIAG", last, [e for e in sw.events if e["method"] != "Runtime.executionContextCreated"][-15:], sw_target["id"], [(t["id"], t["type"], t["url"][:60]) for t in _targets(dbg)]))
    assert status["step"] == "Done", status
    assert status["pages"] == 2, status                                   # the feed and its next page
    assert status["buttons"] >= 4, (status, sorted(set(SITE_HITS)))       # videos 1-3, and video four behind "Load more"
    assert "/app-trap" not in SITE_HITS                                   # "Download our app" was never pressed
    assert {"/sitedl/1", "/sitedl/2", "/sitedl/3-1080", "/sitedl/4"} <= set(SITE_HITS), sorted(set(SITE_HITS))
    assert "/sitedl/3-720" not in SITE_HITS                               # the best quality, not every one

    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    def saved():
        names = {f.name for f in folder.glob("*")} if folder.is_dir() else set()
        return names if {"Video 1.mp4", "Video 2.mp4", "Video 3-1080.mp4", "Video 4.mp4"} <= names else None
    try:
        names = _wait(saved, 30, "the browser to save the four videos")
    except AssertionError:
        dls = sw.js("chrome.downloads.search({}).then(ds => ds.map(d => [d.url, d.state, d.error, d.filename, d.bytesReceived]))")
        raise AssertionError((dls, sw.js("chrome.storage.local.get('crawlLog').then(r => r.crawlLog)")))
    assert not any(n.endswith((".crdownload", ".part")) for n in names), names
    for n in ("Video 1.mp4", "Video 2.mp4", "Video 3-1080.mp4", "Video 4.mp4"):
        assert (folder / n).stat().st_size > 1000 and duration(folder / n) > 1, n   # real videos, not error pages
    assert not any("blank" in n for n in names), names                    # the empty file wasn't kept...
    log = _wait(lambda: (lambda l: l if l and any(p.get("failed") for p in l["pages"]) else None)(
        sw.js("chrome.storage.local.get('crawlLog').then(r => r.crawlLog)")), 20, "the empty download to be reported")
    fails = [f for p in log["pages"] for f in p.get("failed", [])]
    assert any("/empty/blank.mp4" in f["url"] and "empty" in f["why"] for f in fails), fails   # ...and the report says why
    assert not sw.js("grabCatcher.dbg.on")                                 # the debugger is let go of at the end
    for c in (b, sw):
        c.close()


def _open_tab(dbg, sw, url):
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    b.call("Target.createTarget", url=url)
    tab_id = _wait(lambda: sw.js(f"chrome.tabs.query({{}}).then(ts => (ts.find(t => t.url === {json.dumps(url)} && t.status === 'complete') || {{}}).id)"),
                   20, f"{url} to load")
    return b, tab_id


def _crawl_done(sw, timeout=240):
    return _wait(lambda: (lambda c: c if c and not c.get("running") else None)(sw.js("grabCatcher.crawlStatus()")), timeout, "the crawl to finish")


def test_crawl_scrolls_an_endless_feed_to_the_end_and_skips_short_videos(site, browser, grab_server, tmp_path):
    """"Scroll to the very end" goes through a feed that grows a post each time you reach its end, far past what
    a normal scroll reaches; "skip videos shorter than 10 seconds" downloads only the two long ones."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/endless.html")
    r = sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, scroll: 'end', minSeconds: 10, buttons: false, real: false}})")
    assert r["ok"], r
    status = _crawl_done(sw, 400)
    assert status["step"] == "Done", status
    assert status["clicked"] >= 12, status                               # all twelve posts, the last only at the very end
    assert status["skipped"] >= 8, status                                # the 2-second ones
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    names = _wait(lambda: (lambda n: n if len(n) >= 2 and not any(x.endswith(".crdownload") for x in n) else None)(
        sorted(f.name for f in folder.glob("*")) if folder.is_dir() else []), 30, "the two long videos")
    assert len(names) == 2 and all(n.startswith("clip") for n in names), names
    assert all(duration(folder / n) > 10 for n in names), names
    for c in (b, sw):
        c.close()


def test_a_crawl_waits_for_you_to_solve_a_captcha_then_goes_on(site, browser, grab_server, tmp_path):
    """The crawl never touches the captcha: it says so and waits. Solved, it goes on; ignored, it reports the page."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/captcha/film.html")
    assert sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, buttons: false, real: false}})")["ok"]
    _wait(lambda: "captcha" in (sw.js("grabCatcher.crawlStatus()").get("step") or ""), 40, "the crawl to ask for you")
    assert sw.js("grabCatcher.crawlStatus()")["clicked"] == 0
    # "solving" it: the site gives its cookie and shows the page
    sw.js(f"chrome.cookies.set({{url: '{site}/', name: 'human', value: 'yes'}}).then(() => chrome.tabs.reload({tab_id})).then(() => true)")
    status = _crawl_done(sw)
    assert status["step"] == "Done" and status["clicked"] >= 1 and not status.get("failed"), status

    sw.js(f"chrome.cookies.remove({{url: '{site}/', name: 'human'}}).then(() => {{ grabCatcher.crawl.captchaWait = 3000; return true; }})")
    assert sw.js(f"chrome.tabs.update({tab_id}, {{url: '{site}/captcha/other.html'}}).then(() => true)")
    _wait(lambda: (lambda t: t["status"] == "complete" and "other" in t["url"])(sw.js(f"chrome.tabs.get({tab_id})")), 20, "the next page")
    assert sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, buttons: false, real: false}})")["ok"]
    status = _crawl_done(sw)
    assert status["failed"] == 1 and status["clicked"] == 0, status
    for c in (b, sw):
        c.close()


def test_crawl_review_list_then_download_and_the_report(site, browser, grab_server, tmp_path):
    """"Show me the list first": nothing downloads until you say so; then the ticked ones download, and the
    report page shows what each page gave."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/dl.html")
    assert sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, review: true}})")["ok"]
    status = _crawl_done(sw)
    assert status["step"] == "Done" and status["reviewed"] >= 1 and status["reviewing"] >= 1, status
    assert status["downloads"] == 0 and status["sent"] == 0, status      # nothing downloaded yet
    review = sw.js("chrome.storage.local.get('crawlReview').then(r => r.crawlReview.items)")
    assert any(i["url"].endswith("/files/clip.mp4") and i["how"] == "browser" for i in review), review
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    assert not folder.exists() or not any(folder.iterdir())

    # the popup shows the list, all ticked
    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}", newWindow=True)["targetId"]
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("!!document.querySelector('#review') && !document.querySelector('#review').hidden"), 10, "the review list")
    assert pc.js("document.querySelectorAll('#rvList input:checked').length") == len(review)
    pc.js("document.querySelector('#rvGo').click()")
    _wait(lambda: pc.js("document.querySelector('#review').hidden"), 20, "the list to be downloaded")
    _wait(lambda: folder.is_dir() and any(f.suffix == ".mp4" for f in folder.iterdir()), 30, "the ticked video")
    assert sw.js("chrome.storage.local.get('crawlReview').then(r => r.crawlReview || null)") is None
    pc.close()

    # the report
    rep = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/report.html")["targetId"]
    rc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == rep), None), 10, "report")["webSocketDebuggerUrl"])
    text = _wait(lambda: (lambda t: t if "Download Feed" in t else None)(rc.js("document.body?.innerText || ''")), 10, "the report")
    assert "Played" in text and "Pages" in text
    for c in (rc, b, sw):
        c.close()


def test_crawl_from_the_hotkey_in_its_own_window_stops_and_resumes(site, browser, grab_server, tmp_path):
    """Alt+Shift+C (and the right-click item) start a crawl with your last settings and stop it again; a stopped
    crawl resumes where it stopped, here in a window of its own that closes when it's done."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    command = sw.js("chrome.commands.getAll().then(cs => cs.find(c => c.name === 'crawl-page'))")
    assert command and sw.js("chrome.runtime.getManifest().commands['crawl-page'].suggested_key.default") == "Alt+Shift+C"
    b, tab_id = _open_tab(dbg, sw, f"{site}/dl.html")
    sw.js("chrome.storage.local.set({crawlOptions: {next: true, window: true}})")
    windows = sw.js("chrome.windows.getAll().then(ws => ws.length)")
    sw.js(f"chrome.tabs.get({tab_id}).then(t => grabCatcher.crawlToggle(t))")
    try:
        status = _wait(lambda: (lambda c: c if c.get("running") and c.get("clicked", 0) >= 1 else None)(sw.js("grabCatcher.crawlStatus()")), 60, "it to start")
    except AssertionError:
        raise AssertionError(("DIAG", sw.js("grabCatcher.crawlStatus()")))
    assert status["tabId"] != tab_id and status["windowId"], status       # in a new window
    assert sw.js("chrome.windows.getAll().then(ws => ws.length)") == windows + 1
    sw.js(f"chrome.tabs.get({tab_id}).then(t => grabCatcher.crawlToggle(t))")  # again: stop
    status = _crawl_done(sw, 60)
    assert status["step"] == "Stopped" and status["resumable"] and status["resumable"]["pages"] >= 1, status

    assert sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, resume: true}})")["ok"]
    status = _crawl_done(sw)
    assert status["step"] == "Done" and status["pages"] == 2, status      # the feed again (it was cut short), then page 2
    assert not sw.js("grabCatcher.crawlStatus()")["resumable"]
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    want = {"Video 1.mp4", "Video 2.mp4", "Video 3-1080.mp4", "Video 4.mp4"}
    _wait(lambda: folder.is_dir() and want <= {f.name for f in folder.iterdir()}, 30, "all four videos")
    _wait(lambda: sw.js("chrome.windows.getAll().then(ws => ws.length)") == windows, 10, "its window to close")
    for c in (b, sw):
        c.close()


def test_videos_with_no_link_are_recorded(site, browser, grab_server, tmp_path):
    """A player that makes its video from pieces it fetches itself has nothing to download: the crawl (when asked)
    and the popup's "Record this video" record it while it plays, and Grab saves the recording."""
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/mse.html")
    assert sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, record: true, recordMax: 30}})")["ok"]
    status = _crawl_done(sw, 120)
    assert status["step"] == "Done" and status["recorded"] == 1, (sw.js("JSON.stringify(grabCatcher.crawl.log)"))
    try:
        rec = _wait(lambda: next(iter((out / "127.0.0.1").glob("*(recorded).webm")), None) if (out / "127.0.0.1").is_dir() else None, 10, "the recording")
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(rec)],
                               capture_output=True, text=True).stdout.split()
        assert "video" in probe and "audio" in probe, probe             # a real video, with its sound
    except AssertionError:
        raise AssertionError(("DIAG", status, sorted(str(f) for f in out.parent.rglob("*recorded*")), sw.js("grabCatcher.crawl.log")))
    assert rec.name == "MSE Player (recorded).webm" and rec.stat().st_size > 20_000, (rec, rec.stat().st_size)

    # the popup's button, on the same page (playing again)
    sw.js(f"chrome.scripting.executeScript({{target: {{tabId: {tab_id}}}, func: () => {{ location.reload(); }}}})")
    time.sleep(2)
    sw.js(f"chrome.scripting.executeScript({{target: {{tabId: {tab_id}}}, func: () => document.querySelector('.video-player').click()}})")
    time.sleep(1.5)
    r = sw.js(f"grabCatcher.recordTab({tab_id})")
    assert r["ok"] and r["seconds"] >= 2, r
    recs = sorted((out / "127.0.0.1").glob("*(recorded*).webm"))
    assert len(recs) == 2 and all(f.stat().st_size > 20_000 for f in recs), recs
    for c in (b, sw):
        c.close()


def test_crawl_clicks_a_player_embedded_from_another_site(site, browser, grab_server, tmp_path):
    """A player in a frame from another site: the crawl finds it inside the frame, clicks it for real (twice) where
    the frame is on the page, and presses its Download button there."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/framed.html")
    time.sleep(1)
    assert sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}}})")["ok"]
    status = _crawl_done(sw)
    assert status["step"] == "Done" and status["buttons"] == 1 and status["real"], status
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    _wait(lambda: (folder / "Framed 9.mp4").is_file() and (folder / "Framed 9.mp4").stat().st_size > 1000, 30, "the embedded video")
    for c in (b, sw):
        c.close()


# ---- the hover button, Alt+Shift+D and the Reddit buttons ----

class Tab:
    """A page in the test browser, with real (trusted) mouse input."""

    def __init__(self, dbg, url):
        with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
            browser_ws = CDP(json.load(r)["webSocketDebuggerUrl"])
        target = browser_ws.call("Target.createTarget", url=url)["targetId"]
        browser_ws.close()
        found = _wait(lambda: next((t for t in _targets(dbg) if t["id"] == target), None), 10, url)
        self.cdp = CDP(found["webSocketDebuggerUrl"])
        _wait(lambda: self.cdp.js(f"location.href === {json.dumps(url)} && document.readyState === 'complete'"), 20, f"{url} to load")
        time.sleep(0.5)  # content scripts run once the page is idle

    def move(self, x, y):
        self.cdp.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)

    def point_at(self, selector):
        self.cdp.call("Page.bringToFront")
        x, y = self.cdp.js(f"(() => {{ const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect(); "
                           "return [r.x + r.width / 2, r.y + r.height / 2]; })()")
        self.move(1, 1)
        self.move(x, y)

    def click_at(self, x, y):
        for kind in ("mousePressed", "mouseReleased"):
            self.cdp.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)

    def buttons(self):
        """The extension's buttons. They sit in closed shadow roots, so only DevTools can look inside."""
        root = self.cdp.call("DOM.getDocument", depth=-1, pierce=True)["root"]
        found = []

        def walk(node, inside):
            attrs = node.get("attributes") or []
            inside = inside or node.get("localName") == "grab-button" or "data-grab-button" in attrs[::2]
            if inside and node.get("localName") in ("button", "a"):
                found.append(node["nodeId"])
            for kid in node.get("children", []) + node.get("shadowRoots", []):
                walk(kid, inside)

        walk(root, False)
        out = []
        for node_id in found:
            obj = self.cdp.call("DOM.resolveNode", nodeId=node_id)["object"]["objectId"]
            info = self.on(obj, "function() { const r = this.getBoundingClientRect(); return {text: this.textContent, "
                                "visible: r.width > 0, x: r.x + r.width / 2, y: r.y + r.height / 2, top: r.top, right: r.right}; }")
            out.append({**info, "id": obj})
        return out

    def on(self, object_id, function):
        return self.cdp.call("Runtime.callFunctionOn", objectId=object_id, functionDeclaration=function,
                             returnByValue=True)["result"].get("value")

    def button(self):
        """The hover button, if it's showing."""
        return next((b for b in self.buttons() if b["visible"]), None)

    def wait_button(self, text="⬇ Grab"):
        return _wait(lambda: (lambda b: b if b and b["text"] == text else None)(self.button()), 10, f"the button to say {text!r}")


def _jobs(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs") as r:
        return json.load(r)["jobs"]


def _finished(port, count):
    js = _jobs(port)
    return js if len(js) == count and all(j["status"] in ("done", "error", "skipped") for j in js) else None


def _set_prefs(port, prefs):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/prefs", data=json.dumps({"prefs": prefs}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req).read()


def _connect(sw_target, grab_port):
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")  # talk to the test Grab, not your real one
    assert sw.js("grabCatcher.findGrab()") == grab_port
    return sw


def _tab_id(sw, url):
    return sw.js(f"chrome.tabs.query({{}}).then(ts => (ts.find(t => t.url === {json.dumps(url)}) || {{}}).id)")


def test_hover_button_downloads_what_you_point_at(site, browser, grab_server):
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = _connect(sw_target, grab_port)
    tab = Tab(dbg, f"{site}/hover.html")

    # only on pictures and videos that are big enough
    assert tab.button() is None
    tab.point_at("#linked img")
    button = tab.wait_button()
    box = tab.cdp.js("(() => { const r = document.querySelector('#linked img').getBoundingClientRect(); return [r.top, r.right]; })()")
    assert box[0] <= button["top"] < box[0] + 30 and box[1] - 30 < button["right"] <= box[1]   # its top-right corner
    for selector, shows in [("#small img", False), ("#covered .cover", True), ("#text p", False), ("#bg", True), ("#video video", True)]:
        tab.point_at(selector)
        if shows:
            tab.wait_button()
        else:
            _wait(lambda: tab.button() is None, 10, f"no button on {selector}")

    # a page can't press it for you
    tab.point_at("#linked img")
    tab.on(tab.wait_button()["id"], "function() { this.click(); this.dispatchEvent(new MouseEvent('click', {bubbles: true})); }")
    time.sleep(1.5)
    assert _jobs(grab_port) == []

    # a real click: the full-size picture behind the thumbnail, under its own name
    button = tab.wait_button()
    tab.click_at(button["x"], button["y"])
    tab.wait_button("✓ Added")
    assert tab.cdp.js("location.pathname") == "/hover.html"                 # the picture's link wasn't followed
    (job,) = _wait(lambda: _finished(grab_port, 1), 60, "Grab to download the picture")
    assert job["status"] == "done", (job["error"], job["log"])
    assert job["url"] == f"{site}/files/pics/wide.jpg" and job["mode"] == "direct"
    assert Path(job["files"][-1]) == out / "127.0.0.1" / "wide.jpg"

    # the same one again
    tab.point_at("#text p")
    _wait(lambda: tab.button() is None, 10, "the button to go")
    tab.point_at("#linked img")
    button = tab.wait_button()
    tab.click_at(button["x"], button["y"])
    tab.wait_button("Already have")
    assert len(_jobs(grab_port)) == 1

    # a video with a file of its own: that file, with the page as Referer
    tab.point_at("#video video")
    button = tab.wait_button()
    tab.click_at(button["x"], button["y"])
    tab.wait_button("✓ Added")
    jobs = _wait(lambda: _finished(grab_port, 2), 60, "Grab to download the video")
    video = next(j for j in jobs if j["url"].endswith("/files/ep1.mp4"))
    assert video["status"] == "done" and Path(video["files"][-1]).name == "ep1.mp4"
    for c in (tab.cdp, sw):
        c.close()


def test_hotkey_and_the_switch_per_site(site, browser, grab_server):
    dbg, sw_target = browser
    grab_port, out = grab_server
    sw = _connect(sw_target, grab_port)
    command = sw.js("chrome.commands.getAll().then(cs => cs.find(c => c.name === 'download-hovered'))")
    assert command and command["shortcut"] and "under the mouse" in command["description"]
    assert sw.js("chrome.runtime.getManifest().commands['download-hovered'].suggested_key.default") == "Alt+Shift+D"
    page_url = f"{site}/hover.html"
    tab = Tab(dbg, page_url)
    tab_id = _tab_id(sw, page_url)
    tab.point_at("#linked img")
    tab.wait_button()

    # switch the button off for this site, in the popup
    popup = Tab(dbg, f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}")
    _wait(lambda: popup.cdp.js("document.querySelector('#hoverHost').textContent") == "127.0.0.1", 10, "the popup's switch")
    assert popup.cdp.js("document.querySelector('#hoverOn').checked") is True
    assert popup.cdp.js("document.querySelector('#redditRow').hidden") is True
    popup.cdp.js("document.querySelector('#hoverOn').click()")
    _wait(lambda: sw.js("chrome.storage.local.get('overlay').then(r => r.overlay && r.overlay.off)") == ["127.0.0.1"], 10, "the switch to be saved")
    tab.point_at("#text p")
    tab.point_at("#linked img")
    time.sleep(1)
    assert tab.button() is None

    # the hotkey works all the same: whatever is under the mouse
    tab.point_at("#bg")
    time.sleep(0.3)
    assert sw.js(f"grabCatcher.hoverDownload({tab_id})") == {"ok": True, "via": "grab"}
    tab.wait_button("✓ Added")
    (job,) = _wait(lambda: _finished(grab_port, 1), 60, "Grab to download the background picture")
    assert job["status"] == "done" and Path(job["files"][-1]) == out / "127.0.0.1" / "bg.jpg"

    # nothing under the mouse: a "?" and a short note
    tab.point_at("#text p")
    time.sleep(0.3)
    r = sw.js(f"grabCatcher.hoverDownload({tab_id})")
    assert r == {"ok": False, "error": "Point at a picture or video first"}
    assert sw.js(f"chrome.action.getBadgeText({{tabId: {tab_id}}})") == "?"
    tab.wait_button("Point at a picture or video first")
    assert len(_jobs(grab_port)) == 1

    # and back on
    popup.cdp.js("document.querySelector('#hoverOn').click()")
    _wait(lambda: sw.js("chrome.storage.local.get('overlay').then(r => r.overlay.off)") == [], 10, "the switch to be saved")
    tab.point_at("#linked img")
    tab.wait_button()
    for c in (tab.cdp, popup.cdp, sw):
        c.close()


@pytest.fixture
def reddit_port(media, tmp_path):
    """A local stand-in for www.reddit.com. Over HTTPS, because browsers insist on it for that name."""
    if not shutil.which("openssl"):
        pytest.skip("openssl not installed")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=www.reddit.com",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), type("Reddit", (_Site,), {"root": media}))
    srv.daemon_threads = True
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    srv.socket = tls.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_grab_buttons_on_reddit_posts(reddit_port, grab_server, tmp_path):
    """New and old Reddit, stood in for by a local page: the browser sends www.reddit.com to this machine."""
    grab_port, _ = grab_server
    now = dt.datetime.now()   # a closed download window: links to reddit.com only wait in the list, nothing goes online
    _set_prefs(grab_port, {"window_on": True, "window_start": f"{now + dt.timedelta(hours=2):%H:%M}",
                           "window_end": f"{now + dt.timedelta(hours=3):%H:%M}"})
    rules = f"--host-resolver-rules=MAP www.reddit.com 127.0.0.1:{reddit_port}"
    with _running_browser(tmp_path, rules, "--ignore-certificate-errors") as (dbg, sw_target):
        sw = _connect(sw_target, grab_port)
        page_url = "https://www.reddit.com/reddit.html"
        tab = Tab(dbg, page_url)
        # one per post with something to download (not on text posts), including the one that arrived later
        buttons = _wait(lambda: (lambda b: b if len(b) == 3 else None)(tab.buttons()), 15, "the buttons on the posts")
        assert sorted(b["text"] for b in buttons) == ["grab", "⬇ Grab", "⬇ Grab"]
        new = sorted((b for b in buttons if b["text"] == "⬇ Grab"), key=lambda b: b["top"])
        post = tab.cdp.js("(() => { const r = document.querySelector('shreddit-post').getBoundingClientRect(); return [r.top, r.right]; })()")
        assert post[0] <= new[0]["top"] < post[0] + 30 and new[0]["right"] <= post[1]          # on the post, near its corner

        tab.on(new[0]["id"], "function() { this.click(); }")       # not a real click
        time.sleep(1.5)
        assert _jobs(grab_port) == []

        def press(button, says):
            tab.cdp.call("Page.bringToFront")
            tab.click_at(button["x"], button["y"])
            _wait(lambda: any(b["text"] == says for b in tab.buttons()), 10, f"a button to say {says!r}")

        press(new[0], "✓ Added")
        old = next(b for b in tab.buttons() if b["text"] == "grab")
        press(old, "✓ added")
        assert sorted(j["url"] for j in _jobs(grab_port)) == [
            "https://www.reddit.com/r/pics/comments/aaa111/a_picture/", "https://www.reddit.com/r/pics/comments/ccc333/old_picture/"]
        press(next(b for b in tab.buttons() if b["text"] == "✓ Added"), "Already have")
        assert len(_jobs(grab_port)) == 2

        # the popup can switch them off
        tab_id = _tab_id(sw, page_url)
        popup = Tab(dbg, f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}")
        _wait(lambda: popup.cdp.js("!document.querySelector('#redditRow').hidden && document.querySelector('#redditOn').checked"), 10, "the toggle")
        popup.cdp.js("document.querySelector('#redditOn').click()")
        _wait(lambda: not [b for b in tab.buttons() if b["visible"] and b["text"] in ("grab", "⬇ Grab", "Already have")], 10,
              "the buttons to go")
        popup.cdp.js("document.querySelector('#redditOn').click()")
        _wait(lambda: len([b for b in tab.buttons() if b["text"] in ("grab", "⬇ Grab")]) == 3, 10, "the buttons to come back")
        for c in (tab.cdp, popup.cdp, sw):
            c.close()


def test_a_collection_opens_the_picker_instead_of_downloading(site, browser, grab_server):
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    sub = "https://www.reddit.com/r/pics/"
    assert sw.js(f"grabCatcher.send({{url: '{sub}', page: '{sub}'}})") == {"ok": True, "via": "pick"}
    # a tab with Grab's picker opens (the page takes the address apart straight away, so look for Grab's own page)
    opened = _wait(lambda: next((t for t in _targets(dbg) if t["type"] == "page" and t["url"].startswith(f"http://127.0.0.1:{grab_port}/")), None),
                   10, "Grab's page to open")
    page = CDP(opened["webSocketDebuggerUrl"])
    _wait(lambda: page.js("!!document.querySelector('#picker') && document.querySelector('#picker').open"), 15, "the picker")
    assert page.js("document.querySelector('#pkTitle').textContent") != ""
    assert page.js("location.hash") == "" and _jobs(grab_port) == []
    time.sleep(0.5)
    assert page.js("!document.querySelector('grab-button')")          # no hover button on Grab itself
    for c in (page, sw):
        c.close()


def test_only_the_extension_may_add(site, grab_server):
    port, _ = grab_server
    body = json.dumps({"url": f"{site}/files/data.zip"}).encode()
    for origin in ("https://evil.example", None, "chrome-extension://someotherextensionidxxxxxxxxxxx"):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ext/add", data=body, method="POST",
                                     headers={"Content-Type": "application/json", **({"Origin": origin} if origin else {})})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 403
    ok = urllib.request.Request(f"http://127.0.0.1:{port}/api/ext/add", data=body, method="POST",
                                headers={"Content-Type": "application/json", "Origin": f"chrome-extension://{EXT_ID}"})
    with urllib.request.urlopen(ok) as r:
        assert json.load(r)["added"] == 1
        assert r.headers["Access-Control-Allow-Origin"] == f"chrome-extension://{EXT_ID}"


def test_detection_unit_tests_pass():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    r = subprocess.run(["node", "--test", str(Path(__file__).with_name("test_extension.mjs"))], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.online
def test_extension_on_a_real_player_site(browser):
    """A real third-party player (the hls.js demo page) - the extension should find its HLS stream."""
    dbg, sw_target = browser
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    stream = "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8"
    b.call("Target.createTarget", url=f"https://hlsjs.video-dev.org/demo/?src={urllib.parse.quote(stream, safe='')}")

    def found():
        items = [i for t in json.loads(sw.js("JSON.stringify([...grabCatcher.tabs.values()])")) for i in t["items"] if not i.get("hidden")]
        return next((i for i in items if i["url"] == stream and i.get("maxHeight")), None)
    item = _wait(found, 45, "the extension to spot the demo player's stream")
    assert item["kind"] == "HLS" and item["maxHeight"] >= 720
    assert not [i for t in json.loads(sw.js("JSON.stringify([...grabCatcher.tabs.values()])")) for i in t["items"]
                if not i.get("hidden") and i["url"].endswith(".ts")]  # no segment spam
    sw.close()
    b.close()


@pytest.mark.online
def test_popup_shows_the_video_on_a_youtube_page(browser, grab_server):
    """YouTube's streams are skipped on purpose, so the popup must show the video itself, not "Nothing yet",
    and its Download button sends just that video (no playlist, no start time)."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    b.call("Target.createTarget", url="https://www.youtube.com/watch?v=jNQXAC9IVRw&list=PLbpi6ZahtOH6Blw3RGYpWkSByi_T7Rygb&t=3s")
    tab_id = _wait(lambda: sw.js("chrome.tabs.query({}).then(ts => (ts.find(t => t.url.includes('jNQXAC9IVRw')) || {}).id)"),
                   30, "the YouTube tab")
    popup = b.call("Target.createTarget", url=f"chrome-extension://{EXT_ID}/popup.html?tab={tab_id}")["targetId"]
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["id"] == popup), None), 10, "popup")["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("!!document.querySelector('#sendVideo')"), 15, "the video to show in the popup")
    assert pc.js("document.querySelector('#listHead').textContent") == "Video on this page"
    assert "Nothing yet" not in pc.js("document.body.textContent")
    pc.js("document.querySelector('#sendVideo').click()")

    def jobs():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/jobs") as r:
            return json.load(r)["jobs"]
    (job,) = _wait(jobs, 15, "Grab to get the video")
    assert job["url"] == "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    for c in (pc, b, sw):
        c.close()


def test_extension_shares_only_chosen_logins(browser, grab_server, tmp_path):
    """Fake logins in a throwaway browser profile: only the chosen sites reach Grab; logout/login re-shares; off deletes."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")
    for url, name, value in [("https://www.youtube.com/", "SID", "fake-yt"), ("https://www.instagram.com/", "sessionid", "fake-ig"),
                             ("https://example.com/", "private", "do-not-share")]:
        sw.js(f"chrome.cookies.set({{url: '{url}', name: '{name}', value: '{value}', expirationDate: 2000000000}})")
    assert sw.js(f"grabCatcher.shareLogins({grab_port}, true)") == ["YouTube", "Instagram"]

    def shared():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/config") as r:
            return json.load(r)["shared_logins"]
    state = Path(os.environ.get("GRAB_TEST_STATE", "")) if os.environ.get("GRAB_TEST_STATE") else None
    info = shared()
    assert info["sites"] == ["Instagram", "YouTube"] and info["browser"]
    cookies_txt = (tmp_path / "state" / "logins" / "extension-cookies.txt").read_text()
    assert "fake-yt" in cookies_txt and "fake-ig" in cookies_txt and "do-not-share" not in cookies_txt

    # logging in to X in the browser is picked up by itself within a few seconds
    sw.js("chrome.cookies.set({url: 'https://x.com/', name: 'auth_token', value: 'fake-x', expirationDate: 2000000000})")
    _wait(lambda: "X" in shared().get("sites", []), 15, "the new X login to be shared")

    # switching sharing off deletes Grab's copy
    sw.js("grabCatcher.stopSharing()")
    _wait(lambda: shared() == {}, 10, "Grab's copy to be deleted")
    assert not (tmp_path / "state" / "logins" / "extension-cookies.txt").exists()
    sw.close()


def test_extension_shares_by_itself_when_pages_load(site, browser, grab_server, tmp_path):
    """No popup, no button: loading any page while Grab runs is enough for the logins to reach Grab."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = CDP(sw_target["webSocketDebuggerUrl"])
    sw.js(f"chrome.storage.local.set({{ports: [{grab_port}]}})")
    sw.js("chrome.cookies.set({url: 'https://www.youtube.com/', name: 'SID', value: 'fake-auto', expirationDate: 2000000000})")
    sw.js("grabCatcher.resetThrottle()")
    with urllib.request.urlopen(f"http://127.0.0.1:{dbg}/json/version") as r:
        b = CDP(json.load(r)["webSocketDebuggerUrl"])
    b.call("Target.createTarget", url=f"{site}/page.html")       # just browsing

    def shared():
        with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/config") as r:
            return json.load(r)["shared_logins"].get("sites", [])
    _wait(lambda: "YouTube" in shared(), 20, "the extension to share by itself")
    assert sw.js("chrome.storage.local.get('shareError').then(r => r.shareError)") == ""
    b.close()
    sw.close()


# ---------------------------------------------------------------- automation (auto.html)

def _line_idle(sw, timeout=300):
    """The line has run dry: nothing running, nothing waiting."""
    def idle():
        s = sw.js("grabCatcher.lineStatus()")
        return s if not s["busy"] and not s["line"] else None
    return _wait(idle, timeout, "the line of crawls to finish")


def _videos(folder):
    return sorted(f.name for f in folder.glob("*") if not f.name.endswith((".crdownload", ".part"))) if folder.is_dir() else []


def test_a_pasted_list_of_pages_is_crawled_one_after_another_by_itself(site, browser, grab_server, tmp_path):
    """The Automation page: paste two pages, press Crawl them, and each is crawled in a window of its own, one after
    the other, with your crawl settings (which it leaves as they were), and a notice says when it's all done."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    sw.js("chrome.storage.local.set({crawlOptions: {next: false, window: false, review: false}})")
    b, _ = _open_tab(dbg, sw, f"chrome-extension://{EXT_ID}/auto.html")
    windows = sw.js("chrome.windows.getAll().then(ws => ws.length)")
    pc = CDP(_wait(lambda: next((t for t in _targets(dbg) if t["url"].endswith("/auto.html") and t["type"] == "page"), None), 10, "the page")["webSocketDebuggerUrl"])
    _wait(lambda: pc.js("document.body.dataset.ready") == "1", 10, "the automation page")
    pc.js(f"document.querySelector('#listText').value = 'my pages:\\n{site}/dl.html\\n{site}/dl2.html\\n{site}/dl.html (again)'")
    pc.js("document.querySelector('#listGo').click()")
    _wait(lambda: "2 pages added" in pc.js("document.querySelector('#listMsg').textContent"), 10, "the pages to be added")
    status = _wait(lambda: (lambda c: c if c.get("running") else None)(sw.js("grabCatcher.crawlStatus()")), 60, "the first crawl to start")
    assert status["windowId"] and status["job"]["why"] == "list", status          # in a window of its own
    _wait(lambda: "from your list" in pc.js("document.querySelector('#now').textContent") or None, 20, "the page to show it")
    s = _line_idle(sw)
    assert s["stats"] is None and not s["paused"], s
    log = sw.js("chrome.storage.local.get('crawlLog').then(r => r.crawlLog)")
    assert log["start"].endswith("/dl2.html"), log["start"]                      # the second one ran last, after the first
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    want = {"Video 1.mp4", "Video 2.mp4", "Video 3-1080.mp4", "Video 4.mp4"}
    _wait(lambda: want <= set(_videos(folder)), 30, "the videos from both pages")
    assert not any("(1)" in n for n in _videos(folder)), _videos(folder)          # each once
    assert sw.js("chrome.storage.local.get('crawlOptions').then(r => r.crawlOptions)")["window"] is False  # your settings stay yours
    _wait(lambda: sw.js("chrome.windows.getAll().then(ws => ws.length)") == windows, 15, "the crawl windows to close")
    notes = _wait(lambda: sw.js("chrome.notifications.getAll()") or None, 15, "the notice")
    assert len(notes) == 1, notes
    for c in (pc, b, sw):
        c.close()


def test_a_checked_page_downloads_only_its_new_videos_each_time(site, media, browser, grab_server, tmp_path):
    """"Check for new videos": the page is crawled at once, then again later; the second time only the video that
    was added since downloads (the others are known), and no more than one download runs at a time when asked."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    page = media / "channel.html"
    tpl = "<!doctype html><html><head><title>My Channel</title></head><body>{}</body></html>"
    vid = '<p><video src="/slow/{}.mp4" muted playsinline preload="metadata" width="320" height="240"></video></p>'
    page.write_text(tpl.format(vid.format("ep1") + vid.format("ep2")))
    sw.js("grabCatcher.setAutoPrefs({parallel: 1})")
    sw.js("""globalThis.__most = 0; globalThis.__now = 0;
      chrome.downloads.onCreated.addListener(() => { globalThis.__most = Math.max(globalThis.__most, ++globalThis.__now); });
      chrome.downloads.onChanged.addListener((d) => { if (['complete', 'interrupted'].includes(d.state?.current)) globalThis.__now--; })""")
    r = sw.js(f"grabCatcher.checkAdd({{urls: ['{site}/channel.html'], every: '1d', opts: {{buttons: false, real: false}}}})")
    assert r["ok"] and r["added"] == 1, r
    _line_idle(sw)
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    assert _wait(lambda: (lambda v: v if len(v) == 2 else None)(_videos(folder)), 30, "both videos") == ["ep1.mp4", "ep2.mp4"]
    check = sw.js("grabCatcher.lineStatus()")["checks"][0]
    assert check["last"] and check["lastNew"] == 2 and check["every"] == 24, check
    assert sw.js("globalThis.__most") == 1                                         # one at a time

    # later: a new video on the page; the next check gets only that one
    page.write_text(tpl.format(vid.format("ep3") + vid.format("ep1") + vid.format("ep2")))
    assert sw.js(f"grabCatcher.lineHandle({{type: 'checkNow', id: {json.dumps(check['id'])}}})")["added"] == 1
    _wait(lambda: sw.js("grabCatcher.crawl.running") or sw.js("grabCatcher.lineStatus()")["checks"][0]["last"] > check["last"], 30, "the check to start")
    _line_idle(sw)
    assert _wait(lambda: (lambda v: v if len(v) == 3 else None)(_videos(folder)), 30, "the new video") == ["ep1.mp4", "ep2.mp4", "ep3.mp4"]
    status = sw.js("grabCatcher.crawlStatus()")
    assert status["old"] >= 2, status                                              # the two it had were left alone
    check = sw.js("grabCatcher.lineStatus()")["checks"][0]
    assert check["lastNew"] == 1 and check["total"] == 3, check
    assert sw.js("chrome.notifications.getAll()")                                 # it found something, so it says so
    sw.close()


def test_a_page_with_download_buttons_checked_again_downloads_nothing_twice(site, browser, grab_server, tmp_path):
    """A checked page whose videos come from the site's Download buttons: the second check presses them again, but a
    download it already has is stopped before it saves anything, and the line stays quiet about it."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    assert sw.js(f"grabCatcher.checkAdd({{urls: ['{site}/dl.html'], every: 6}})")["ok"]
    _line_idle(sw)
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    first = _wait(lambda: (lambda v: v if {"Video 1.mp4", "Video 2.mp4", "Video 3-1080.mp4"} <= set(v) else None)(_videos(folder)), 30, "the first check")
    sw.js("chrome.notifications.getAll().then(ns => Promise.all(Object.keys(ns).map(id => chrome.notifications.clear(id))))")
    check = sw.js("grabCatcher.lineStatus()")["checks"][0]
    sw.js(f"grabCatcher.lineHandle({{type: 'checkNow', id: {json.dumps(check['id'])}}})")
    _wait(lambda: sw.js("grabCatcher.lineStatus()")["checks"][0]["last"] > check["last"], 300, "the second check")
    _line_idle(sw)
    time.sleep(2)
    assert _videos(folder) == first, (first, _videos(folder))                   # nothing new, no "Video 1 (1).mp4"
    status = sw.js("grabCatcher.crawlStatus()")
    assert status["old"] >= 3 and status["buttons"] >= 3, status                 # pressed, and stopped as known
    assert sw.js("grabCatcher.lineStatus()")["checks"][0]["lastNew"] == 0
    assert not sw.js("chrome.notifications.getAll()")                            # nothing new: no notice
    assert not sw.js("chrome.downloads.search({state: 'in_progress'})")
    sw.close()


def test_grab_crawl_hands_pages_to_the_extension(site, browser, grab_server, tmp_path):
    """`grab crawl <page>` in a terminal: Grab keeps it until the extension's next look (once a minute; here at
    once), which crawls it; with --every the page also goes on the list of pages to check."""
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    run = lambda *a: subprocess.run([sys.executable, "-m", "grab.cli", "crawl", "--port", str(grab_port), *a], capture_output=True, text=True, timeout=60)
    r = run(f"{site}/dl2.html")
    assert r.returncode == 0 and "Handed 1 page" in r.stdout, r.stdout + r.stderr
    r = run(f"{site}/dl.html", "--every", "12h")
    assert r.returncode == 0, r.stdout + r.stderr
    sw.js("grabCatcher.autoTick()")
    s = sw.js("grabCatcher.lineStatus()")
    assert [c["url"] for c in s["checks"]] == [f"{site}/dl.html"] and s["checks"][0]["every"] == 12, s["checks"]
    with urllib.request.urlopen(f"http://127.0.0.1:{grab_port}/api/crawls") as resp:
        assert json.load(resp)["tasks"] == []                                     # taken, so not handed over twice
    _line_idle(sw)
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    _wait(lambda: {"Video 1.mp4", "Video 2.mp4", "Video 3-1080.mp4", "Video 4.mp4"} <= set(_videos(folder)), 30, "both pages' videos")
    sw.close()


def test_failed_downloads_are_tried_again_and_scheduled_checks_can_wait_till_you_are_away(site, browser, grab_server, tmp_path):
    """A download the server fails once (a 503) is tried again and saved whole. And with "only when I've been away",
    a due check waits in the line (a pasted list would not)."""
    from conftest import SITE_HITS
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/player.html")
    SITE_HITS.clear()
    folder = "Grab/retry"
    r = sw.js(f"grabCatcher.browserDownload('{site}/flaky/ep1.mp4', {{page: '{site}/player.html', folder: '{folder}'}})")
    assert r["ok"], r
    saved = tmp_path / "downloads" / "Grab" / "retry" / "ep1.mp4"
    _wait(lambda: saved.is_file() and saved.stat().st_size > 1000 and not list(saved.parent.glob("*.crdownload")), 40, "the download, tried again")
    assert duration(saved) > 1
    assert SITE_HITS.count("/flaky/ep1.mp4") >= 3, SITE_HITS                     # probe, the failed one, the retry...

    sw.js("grabCatcher.setAutoPrefs({idleOnly: true, idleMinutes: 120})")
    sw.js("chrome.storage.local.set({linePaused: false})")
    sw.js(f"grabCatcher.lineAdd([{{url: '{site}/dl.html', why: 'check', checkId: 'x'}}])")
    r = sw.js("grabCatcher.lineNext()")
    assert r == {"ok": False, "why": "waiting till you're away"}, r
    assert not sw.js("grabCatcher.crawl.running")
    sw.js("grabCatcher.lineHandle({type: 'lineRemove', all: true})")
    for c in (b, sw):
        c.close()


def test_crawl_blocks_false_tabs_popups_dialogs_and_preserves_real_title(site, browser, grab_server, tmp_path):
    """A hostile page with an invisible full-screen clickjacking overlay, false popup tabs opened on click,
    a blocking confirm() dialog, a fake 'Fast Download (VPN)' ad link, and a real Download button serving an
    opaque filename ('720p.mp4'): the crawl must NEVER get stuck, must close every false tab automatically,
    must click through to the real video, and must save it named after the real page title."""
    from conftest import SITE_HITS
    dbg, sw_target = browser
    grab_port, _ = grab_server
    sw = _connect(sw_target, grab_port)
    b, tab_id = _open_tab(dbg, sw, f"{site}/popup_trap.html")
    SITE_HITS.clear()
    tabs_before = sw.js("chrome.tabs.query({}).then(ts => ts.length)")

    r = sw.js(f"grabCatcher.crawlStart({{tabId: {tab_id}, buttons: true, browser: true, real: true}})")
    assert r["ok"], r
    status = _crawl_done(sw, 120)
    assert status["step"] == "Done", status
    assert status["popupsBlocked"] >= 1, status
    assert status["buttons"] >= 1, status
    assert "/empty/ad.mp4" not in SITE_HITS                                  # fake VPN download trap was never clicked
    assert "/sitedl-opaque/720p.mp4" in SITE_HITS, sorted(set(SITE_HITS))    # real download button was pressed

    # No leftover false ad tabs remain open
    _wait(lambda: sw.js("chrome.tabs.query({}).then(ts => ts.length)") <= tabs_before, 10, "false tabs to be closed")
    assert sw.js(f"chrome.tabs.get({tab_id}).then(t => t.url)") == f"{site}/popup_trap.html"

    # Proper video file downloaded AND saved with the real page title (NOT '720p.mp4')
    folder = tmp_path / "downloads" / "Grab" / "127.0.0.1"
    want = folder / "Real Documentary Episode 7.mp4"
    _wait(lambda: want.is_file() and want.stat().st_size > 1000 and not list(folder.glob("*.crdownload")),
          30, "video saved under its real title")
    assert duration(want) > 1.5
    assert not (folder / "720p.mp4").exists()
    for c in (b, sw):
        c.close()
