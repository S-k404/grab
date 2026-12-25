"""GUI server: a tiny local web server (127.0.0.1 only) around the same Manager the CLI uses.
Used by Grab.app (inside a native window) and by `grab-gui` (in your browser)."""

from __future__ import annotations

import argparse
import collections
import dataclasses
import hmac
import json
import mimetypes
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .core import (BROWSER_NAMES, BROWSERS, IMAGE_FORMATS, MODES, NAMING_STYLES, QUALITIES, USER_AGENT, Manager,
                   Options, installed_browsers, is_collection, parse_urls, strip_tracking, tool_status, unwrap_url)
from .crawls import CrawlTasks
from .safety import check_proxy, clean_header_pairs, write_private
from .schedule import Scheduler
from .updater import Updater
from .watch import Watcher

UI = Path(__file__).with_name("ui.html")

# The "Grab Stream Catcher" browser extension has a fixed ID (from the key in its manifest). Browsers
# stamp every request an extension makes with "Origin: chrome-extension://<id>", and web pages can't
# fake that, so this is what lets the extension - and only it - add downloads.
EXTENSION_ORIGINS = {"chrome-extension://hejmghgkkgadcieojoganellldeehhog"}

# The extension in this project, and the copy browsers load it from (outside Documents, so they need no folder
# access). Grab refreshes the copy whenever it starts, so the copy can't fall behind the app.
EXT_SOURCE = Path(__file__).resolve().parent.parent / "browser-extension"


def _ext_version(folder: Path) -> str:
    try:
        return str(json.loads((folder / "manifest.json").read_text()).get("version") or "")
    except (OSError, ValueError):
        return ""


def _sync_extension(sd: Path) -> None:
    """Copy the project's browser extension to <state dir>/browser-extension when the copy differs."""
    import filecmp
    import shutil
    dst = sd / "browser-extension"
    if not (EXT_SOURCE / "manifest.json").is_file() or EXT_SOURCE.resolve() == dst.resolve():
        return
    skip = {"package.json", ".DS_Store"}
    want = {f.relative_to(EXT_SOURCE) for f in EXT_SOURCE.rglob("*") if f.is_file() and f.name not in skip}
    have = {f.relative_to(dst) for f in dst.rglob("*") if f.is_file()} if dst.is_dir() else set()
    if want == have and all(filecmp.cmp(EXT_SOURCE / f, dst / f, shallow=False) for f in want):
        return
    try:
        for f in have - want:
            (dst / f).unlink(missing_ok=True)
        for f in sorted(want):
            (dst / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(EXT_SOURCE / f, dst / f)
        from .core import log
        log.info("browser extension copy updated to %s", _ext_version(dst))
    except OSError as e:
        from .core import log
        log.warning("couldn't update the browser extension copy: %s", e)


# Same presets as the buttons in the UI, so links from the extension use the one you picked in Grab.
PRESETS = {
    "best": {"mode": "auto", "quality": "best"}, "2160": {"mode": "auto", "quality": "2160"},
    "1440": {"mode": "auto", "quality": "1440"}, "480": {"mode": "auto", "quality": "480"}, "1080": {"mode": "auto", "quality": "1080"},
    "720": {"mode": "auto", "quality": "720"}, "mp3": {"mode": "audio", "audio_format": "mp3"},
    "m4a": {"mode": "audio", "audio_format": "m4a"}, "images": {"mode": "images"}, "file": {"mode": "direct"},
}


def _supported_site(url: str) -> str | None:
    """Name of the yt-dlp or built-in extractor for this page, if it's a known site."""
    from .core import prefers_gallery, site_folder, unwrap_url
    from .extract import is_threads_url, resolve_file_host
    url = unwrap_url(url)
    if is_threads_url(url):
        return "Threads"
    from yt_dlp.extractor import gen_extractor_classes
    if not hasattr(_supported_site, "ies"):
        _supported_site.ies = [ie for ie in gen_extractor_classes() if ie.ie_key() != "Generic"]
    for ie in _supported_site.ies:
        try:
            if ie.suitable(url) and ie.working():
                return ie.ie_key().replace("Tab", "")
        except Exception:  # noqa: BLE001
            continue
    if prefers_gallery(url) or resolve_file_host(url):
        return site_folder(url)
    return None


from .core import state_dir  # noqa: E402  (kept importable from here for the CLI)


class State:
    mgr: Manager
    defaults: Options
    prefs_file: Path
    updater: Updater
    scheduler: Scheduler
    watcher: Watcher
    crawls: CrawlTasks
    # the last few things the picker listed: {id: {"source": url, "thumbs": {item id: url}}}, for /api/pickthumb
    listings: collections.OrderedDict = collections.OrderedDict()
    listings_lock = threading.Lock()

    @classmethod
    def send_key(cls) -> str:
        """Private key for 'Send to Grab' links: links carrying it download right away, without asking."""
        prefs = cls.prefs()
        if not prefs.get("send_key"):
            prefs["send_key"] = secrets.token_urlsafe(16)
            cls.save_prefs(prefs)
        return prefs["send_key"]

    @classmethod
    def base_options(cls) -> Options:
        o = Options.from_dict({**cls.defaults.to_dict(), **cls.prefs()})
        o.out_dir = str(Path(o.out_dir or cls.defaults.out_dir).expanduser())
        return o

    @classmethod
    def prefs(cls) -> dict:
        try:
            return json.loads(cls.prefs_file.read_text())
        except (OSError, ValueError):
            return {}

    @classmethod
    def save_prefs(cls, prefs: dict):
        write_private(cls.prefs_file, json.dumps(prefs, indent=1))  # holds the send key and maybe a proxy login


def _open(path: str, reveal: bool):
    p = Path(path)
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)] if reveal and p.exists() else ["open", str(p)])
    elif sys.platform.startswith("win"):
        subprocess.Popen(["explorer", "/select,", str(p)] if reveal else ["explorer", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p.parent if reveal else p)])


# ---- picking: a subreddit, profile, channel, playlist or gallery opens the picker instead of downloading ----

def _pick_first(urls: list[str], opts: Options) -> tuple[list[str], list[str]]:
    """(links to download now, links to let you pick from). "Only items" and "Direct file" already say what to get."""
    if State.prefs().get("pick_first", True) is False or opts.mode == "direct" or opts.items:
        return urls, []
    return [u for u in urls if not is_collection(u)], [u for u in urls if is_collection(u)]


def _pick_path(url: str) -> str:
    """The GUI address that opens the picker for this link. The key shows Grab made it (a link some website
    made up only pre-fills, like /add)."""
    return f"/#pick={urllib.parse.quote(url, safe='')}&key={urllib.parse.quote(State.send_key(), safe='')}"


def _remember_listing(listing_id: str, result: dict) -> str:
    with State.listings_lock:
        entry = State.listings.get(listing_id)
        if not entry or entry["source"] != result["source"]:  # not "Load more" of one we have
            listing_id, entry = secrets.token_urlsafe(12), {"source": result["source"], "thumbs": {}}
        entry["thumbs"].update({i["id"]: i["thumb"] for i in result["items"] if i["thumb"]})
        State.listings[listing_id] = entry
        State.listings.move_to_end(listing_id)
        while len(State.listings) > 5:
            State.listings.popitem(last=False)
    return listing_id


def _image_type(data: bytes, ctype: str) -> str:
    """The picture type of these bytes, or "" (never SVG: it can run scripts)."""
    for magic, kind in ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png"), (b"GIF8", "image/gif")):
        if data.startswith(magic):
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    ctype = ctype.split(";")[0].strip().lower()
    return ctype if ctype in ("image/bmp", "image/tiff", "image/heic") else ""


def _pick_thumb(handler: "Handler", q: dict):
    """A picker thumbnail for sites that refuse hotlinking (Pixiv, some boorus): fetched here with the listed
    page as Referer. Only addresses a recent listing returned are ever fetched - this is not an open proxy."""
    entry = State.listings.get((q.get("l") or [""])[0])
    url = entry and entry["thumbs"].get((q.get("i") or [""])[0])
    if not url or not url.startswith(("http://", "https://")):
        return handler._send(404, {"error": "no thumbnail"})
    limit = 8 * 1024 * 1024
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Referer": urllib.parse.quote(entry["source"], safe=":/?&=#%+,;@!")})
        with urllib.request.urlopen(req, timeout=15) as r:
            data, ctype = r.read(limit + 1), r.headers.get("Content-Type", "")
    except Exception:  # noqa: BLE001 - the picker shows an icon instead
        return handler._send(502, {"error": "couldn't fetch the thumbnail"})
    kind = _image_type(data, ctype)
    if not kind or len(data) > limit:
        return handler._send(404, {"error": "not a picture"})
    handler._send(200, data, kind, {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"})


def _add_picked(page: str, title: str, items, base_opts: Options, ua: str = "", heading: str = "{n} picked from {name}",
                now: bool = False, cookies_file: str = ""):
    """Download exactly these [{url, page, kind, name}]: what you ticked in the picker, or in the extension's
    "Everything on page". One row in the list, saved in a folder named after the page. Files (pictures, plain
    videos) are fetched as they are, each under its own name; posts, and videos that are a web page, go through
    the normal pipeline, so Reddit video keeps its sound and a gallery post comes whole."""
    from .core import _ONE_FILE_EXTS, _ext, batch_names
    page = page if page.startswith(("http://", "https://")) else ""
    files, streams, posts, hints, seen = [], [], [], {}, set()
    for i in (items if isinstance(items, list) else [])[:2000]:
        url = unwrap_url(str(i.get("url") or "")) if isinstance(i, dict) else ""
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        kind = i.get("kind") if i.get("kind") in ("video", "audio", "file", "post", "page", "stream") else "image"
        if kind in ("post", "page") or (url == unwrap_url(str(i.get("page") or "")) and _ext(url) not in _ONE_FILE_EXTS):
            posts.append(url)       # a web page: Grab has to look inside it
        elif kind == "stream" or _ext(url) in ("m3u8", "mpd"):  # a playlist, even one whose link doesn't say so
            streams.append(url)
        else:
            files.append((url, kind))
            hints[url] = str(i.get("name") or "")[:200]
    if not seen:
        return None
    host = urllib.parse.urlparse(page).netloc.removeprefix("www.")
    folder = (title or host or "page").replace("/", "-").encode()[:80].decode(errors="ignore").strip()
    headers = {**(base_opts.headers or {}), **({"User-Agent": ua} if ua else {})}
    own = dict(title="", filename="", items="", scan=0, watch="", subfolder=folder)
    # the browser's own cookies for these files' hosts (a crawl sends them): fetched the way the browser fetched them
    login = {"cookies_file": cookies_file} if cookies_file else {}
    mode = "auto" if base_opts.mode == "direct" else base_opts.mode
    batches = [
        # one plain connection each, named by batch_names
        ([u for u, _ in files], dataclasses.replace(base_opts, mode="direct", aria2=False, clip="", referer=page,
                                                    headers=headers, **login, **own), batch_names(files, hints)),
        (streams, dataclasses.replace(base_opts, mode="auto" if mode == "images" else mode, referer=page,
                                      headers=headers, **login, **own), {}),
        (posts, dataclasses.replace(base_opts, mode=mode, referer="", **own), {}),
    ]
    batches = [b for b in batches if b[0]]
    group = State.mgr.add_group(page or batches[0][0][0], heading.format(n=len(seen), name=title or host or "a page"),
                                batches, thumbnail=next((u for u, k in files if k == "image"), ""))
    if now:
        for job in State.mgr.snapshot():
            if job["parent"] == group.id:
                State.mgr.start_now(job["id"])
    return group


class Handler(BaseHTTPRequestHandler):
    server_version = f"grab/{__version__}"

    def log_message(self, *_):
        pass

    def _send(self, code: int, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith(("application/json", "text/html", "text/plain")) else "max-age=3600")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _extension(self) -> str | None:
        origin = self.headers.get("Origin", "")
        return origin if origin in EXTENSION_ORIGINS else None

    def do_OPTIONS(self):  # CORS preflight from the extension
        origin = self._extension()
        if not origin:
            return self._send(403, {"error": "forbidden"})
        self._send(204, b"", "text/plain", {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "GET, POST",
                                            "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "600"})

    def _ext_send(self, code, body):
        self._send(code, body, headers={"Access-Control-Allow-Origin": self._extension() or "null", "Vary": "Origin"})

    def _same_origin(self) -> bool:
        # Block other websites from driving the downloader through your browser.
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        return host.split(":")[0] in ("127.0.0.1", "localhost") and (origin is None or origin == f"http://{host}")

    def _host_ok(self) -> bool:
        # only answer requests addressed to this machine (blocks DNS-rebinding tricks from web pages)
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._send(200, UI.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/add":
            # "Send to Grab" bookmarklet. With Grab's private key it downloads right away (or opens the picker);
            # without it (e.g. a link some website made) it only pre-fills the box for you to confirm.
            link = (q.get("url") or [""])[0]
            if hmac.compare_digest((q.get("key") or [""])[0], State.send_key()) and link.startswith(("http://", "https://")):
                prefs = State.prefs()
                opts = Options.from_dict({**State.base_options().to_dict(), **PRESETS.get(prefs.get("preset", "best"), {})})
                if _pick_first([link], opts)[1]:
                    return self._send(302, b"", "text/plain", {"Location": _pick_path(link)})
                State.mgr.add([link], opts)
                return self._send(302, b"", "text/plain", {"Location": "/#added=" + urllib.parse.quote(link, safe="")})
            return self._send(302, b"", "text/plain", {"Location": "/#add=" + urllib.parse.quote(link, safe="")})
        if u.path == "/api/ext/ping":
            # read-only "is Grab running?" - browsers don't put an Origin on extension GETs, and web
            # pages can't read the answer anyway (no CORS header for them)
            return self._ext_send(200, {"app": "grab", "version": __version__,
                                        "extension": _ext_version(EXT_SOURCE) or _ext_version(state_dir() / "browser-extension"),
                                        "preset": State.prefs().get("preset", "best"),
                                        "downloads_sub": _downloads_sub(),
                                        "crawls": len(State.crawls.waiting())})
        if u.path == "/api/ext/check":  # read-only: "does Grab know this site?"
            page = (q.get("url") or [""])[0]
            return self._ext_send(200, {"site": _supported_site(page) if page.startswith("http") else None})
        if u.path == "/api/crawls":  # crawls waiting for the browser extension to pick them up
            return self._send(200, {"tasks": State.crawls.waiting()})
        if u.path == "/api/jobs":
            return self._send(200, {"jobs": State.mgr.snapshot(), "workers": State.mgr.workers, "learned": State.mgr.learned,
                                    "update": State.updater.status, "schedule": State.scheduler.status,
                                    "watch": State.watcher.snapshot()})
        if u.path == "/api/config":
            return self._send(200, {
                "defaults": State.defaults.to_dict(), "tools": tool_status(), "version": __version__,
                "modes": MODES, "qualities": QUALITIES, "image_formats": IMAGE_FORMATS, "naming_styles": NAMING_STYLES,
                "browsers": BROWSERS, "workers": State.mgr.workers,
                "prefs": State.prefs(), "port": self.server.server_address[1],
                "installed_browsers": [{"id": b, "name": BROWSER_NAMES[b]} for b in installed_browsers()],
                "send_key": State.send_key(),
                "log_file": str(__import__("grab.core", fromlist=["state_dir"]).state_dir() / "logs" / "grab.log"),
                "shared_logins": __import__("grab.core", fromlist=["shared_logins_info"]).shared_logins_info(),
                "extension_dir": next((str(p) for p in (state_dir() / "browser-extension",
                                                        Path(__file__).resolve().parent.parent / "browser-extension")
                                       if (p / "manifest.json").is_file()), ""),
            })
        if u.path == "/api/details":  # "Copy details" on a failed download
            from .core import job_details
            job = State.mgr.get(int((q.get("id") or ["0"])[0] or 0))
            if not job:
                return self._send(404, {"error": "no such download"})
            return self._send(200, job_details(job).encode(), "text/plain; charset=utf-8")
        if u.path == "/api/pickthumb":
            return _pick_thumb(self, q)
        if u.path.startswith("/api/thumb/"):
            job = State.mgr.get(int(u.path.rsplit("/", 1)[-1] or 0))
            if job and job.thumbnail in job.files and Path(job.thumbnail).is_file():
                ctype = mimetypes.guess_type(job.thumbnail)[0] or "application/octet-stream"
                return self._send(200, Path(job.thumbnail).read_bytes(), ctype)
            return self._send(404, {"error": "no thumbnail"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/api/ext/add":
            return self._ext_add()
        if urllib.parse.urlparse(self.path).path == "/api/ext/add_many":
            return _ext_add_many(self)
        if urllib.parse.urlparse(self.path).path == "/api/ext/record":
            return _ext_record(self)
        if urllib.parse.urlparse(self.path).path == "/api/ext/cookies":
            # logins shared by the extension (only for the sites it's set to share)
            if not self._extension():
                return self._send(403, {"error": "forbidden"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                return self._ext_send(400, {"error": "bad json"})
            from .core import clear_shared_cookies, save_shared_cookies
            if body.get("clear"):
                clear_shared_cookies()
                return self._ext_send(200, {"ok": True, "cleared": True})
            n = save_shared_cookies(list(body.get("cookies") or [])[:5000], [str(x) for x in body.get("sites") or []][:20],
                                    str(body.get("browser") or "")[:40])
            return self._ext_send(200, {"ok": True, "saved": n})
        if urllib.parse.urlparse(self.path).path == "/api/ext/crawl_tasks":
            # the extension takes the crawls waiting for it (each once)
            if not self._extension():
                return self._send(403, {"error": "forbidden"})
            return self._ext_send(200, {"tasks": State.crawls.take()})
        if urllib.parse.urlparse(self.path).path == "/api/ext/hello":
            if not self._extension():
                return self._send(403, {"error": "forbidden"})
            return self._ext_send(200, {"key": State.send_key()})  # so its grab:// fallback downloads right away too
        if not self._same_origin():
            return self._send(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        mgr, path, jid = State.mgr, urllib.parse.urlparse(self.path).path, body.get("id")

        if path == "/api/add":
            opts = Options.from_dict({**State.defaults.to_dict(), **(body.get("options") or {})})
            opts.out_dir = str(Path(opts.out_dir or State.defaults.out_dir).expanduser())
            if body.get("workers"):
                mgr.set_workers(body["workers"])
            urls, pick = parse_urls(body.get("urls", "")), []
            if body.get("pick") is not False:  # false: "Download all", whatever the setting says
                urls, pick = _pick_first(urls, opts)
            jobs = mgr.add(urls, opts)
            if body.get("now"):  # "Start right away" even outside the download window
                for j in jobs:
                    mgr.start_now(j.id)
            return self._send(200, {"added": len(jobs), **({"pick": pick} if pick else {})})
        if path == "/api/quick_add":
            # menu-bar "Paste Link and Download": your saved format and options, no window needed
            prefs = State.prefs()
            opts = Options.from_dict({**State.base_options().to_dict(), **PRESETS.get(prefs.get("preset", "best"), {})})
            urls, pick = _pick_first(parse_urls(body.get("urls", "")), opts)
            jobs = mgr.add(urls, opts)
            return self._send(200, {"added": len(jobs), **({"pick": pick} if pick else {})})
        if path == "/api/add_picked":  # {"source", "title", "items": [{url, page, kind}], "options"}: the ticked ones
            opts = Options.from_dict({**State.defaults.to_dict(), **(body.get("options") or {})})
            opts.out_dir = str(Path(opts.out_dir or State.defaults.out_dir).expanduser())
            group = _add_picked(str(body.get("source") or ""), str(body.get("title") or "")[:200], body.get("items"), opts,
                                now=bool(body.get("now")))
            if not group:
                return self._send(400, {"error": "nothing to download"})
            return self._send(200, {"added": group.children, "id": group.id})
        if path == "/api/prefs":
            try:
                check_proxy(str((body.get("prefs") or {}).get("proxy_url") or ""))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            State.save_prefs(body.get("prefs") or {})
            if body.get("prefs", {}).get("workers"):
                mgr.set_workers(body["prefs"]["workers"])
            mgr.set_keep_history(body.get("prefs", {}).get("keep_history", True) is not False)
            State.scheduler.tick()  # apply new speed cap / download window right away
            return self._send(200, {"ok": True})
        if path == "/api/workers":
            mgr.set_workers(body.get("workers", 4))
            return self._send(200, {"workers": mgr.workers})
        actions = {"/api/cancel": mgr.cancel, "/api/pause": mgr.pause, "/api/resume": mgr.resume, "/api/retry": mgr.retry,
                   "/api/start_now": mgr.start_now}
        if path in actions:
            actions[path](jid)
            return self._send(200, {"ok": True})
        if path == "/api/move":  # {"id", "to": "top" | "bottom"}: where a waiting download stands in the line
            return self._send(200, {"ok": mgr.move(jid, str(body.get("to") or ""))})
        if path == "/api/export":  # {"which": "all" | "active" | "done" | "failed", "reveal": bool}: a .txt list in the download folder
            which = body.get("which") if body.get("which") in ("all", "active", "done", "failed") else "all"
            rows = mgr.export_rows(which)
            if not rows:
                return self._send(200, {"count": 0})
            folder = Path(State.base_options().out_dir)
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"grab-links-{which}-{time.strftime('%Y%m%d-%H%M%S')}.txt"
            target.write_text("".join(r["url"] + "\n" for r in rows), encoding="utf-8")
            if body.get("reveal"):
                _open(str(target), reveal=True)
            return self._send(200, {"count": len(rows), "path": str(target)})
        if path == "/api/retry_deep":
            # Force headless Chromium network + DOM extraction for tricky JS/popup pages
            job = mgr.get(jid)
            if not job:
                return self._send(400, {"error": "unknown download"})
            job.opts.deep_extract = True
            mgr.retry(jid)
            return self._send(200, {"ok": True})
        if path == "/api/retry_login":
            # "Use your login from <browser>": retry this download with that browser's cookies
            job, browser = mgr.get(jid), str(body.get("browser") or "")
            if not job or browser not in BROWSERS or not browser:
                return self._send(400, {"error": "unknown download or browser"})
            job.opts.cookies_browser = browser
            mgr.retry(jid)
            if body.get("default") and not State.prefs().get("cookies_browser"):
                State.save_prefs({**State.prefs(), "cookies_browser": browser})  # remember it for future downloads
            return self._send(200, {"ok": True})
        if path == "/api/remove":
            mgr.remove(jid)
            return self._send(200, {"ok": True})
        if path == "/api/doctor":
            from .doctor import run_checks
            return self._send(200, {"checks": run_checks(body.get("out_dir") or State.defaults.out_dir,
                                                         cookies_browser=State.prefs().get("cookies_browser", ""))})
        if path == "/api/analyze":
            from .analyze import analyze
            try:
                return self._send(200, analyze(str(body.get("url") or ""), State.base_options(), deep=bool(body.get("deep"))))
            except Exception as e:  # noqa: BLE001
                from .core import _clean_err, _tip, needs_login
                msg = _clean_err(e)
                return self._send(200, {"kind": "error", "error": msg, "tip": _tip(msg).strip().removeprefix("Tip: "),
                                        "needs_login": needs_login(msg)})
        if path == "/api/list":  # what a link holds, for the picker; downloads nothing
            from .core import _clean_err, _tip, needs_login
            from .listing import list_items
            try:
                urls = parse_urls(str(body.get("url") or ""))
                if not urls:
                    raise RuntimeError("that doesn't look like a link")
                opts = Options.from_dict({**State.base_options().to_dict(), **(body.get("options") or {})})
                result = list_items(urls[0], opts, body.get("start") or 0, min(int(body.get("count") or 60), 500))
            except Exception as e:  # noqa: BLE001
                msg = _clean_err(e)
                return self._send(200, {"kind": "error", "error": msg, "tip": _tip(msg).strip().removeprefix("Tip: "),
                                        "needs_login": needs_login(msg)})
            result["listing"] = _remember_listing(str(body.get("listing") or ""), result)
            return self._send(200, result)
        if path == "/api/update/check":
            State.updater.request()
            return self._send(200, {"ok": True})
        if path.startswith("/api/watch/"):
            w, sid = State.watcher, body.get("id")
            try:
                if path == "/api/watch/add":
                    src = w.add(body.get("url", ""), **{k: body.get(k) for k in ("name", "every_hours", "start", "latest", "preset", "media", "cookies_browser", "scan")})
                    threading.Thread(target=w.tick, daemon=True).start()  # first check right away
                    return self._send(200, {"ok": True, "source": src.to_dict()})
                if path == "/api/watch/update":
                    return self._send(200, {"ok": True, "source": w.update(sid, **{k: v for k, v in body.items() if k != "id"}).to_dict()})
                if path == "/api/watch/remove":
                    w.remove(sid)
                    return self._send(200, {"ok": True})
                if path == "/api/watch/check":
                    w.check_now(sid)
                    w.tick()
                    return self._send(200, {"ok": True})
            except (ValueError, KeyError) as e:
                return self._send(400, {"error": str(e).strip("'")})
        if path == "/api/crawl":
            # {"urls": "…" | [...], "every": "6h" (optional), "options": {...}}: crawled in the browser by the extension
            raw = body.get("urls", "")
            urls = parse_urls("\n".join(raw) if isinstance(raw, list) else str(raw))
            if not urls:
                return self._send(400, {"error": "no page links"})
            try:
                added = State.crawls.add(urls, body.get("every") or 0, body.get("options") or {})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"added": len(added), "tasks": added})
        if path == "/api/crawl/remove":  # {"id"} or {} for all of them
            return self._send(200, {"removed": State.crawls.remove(body.get("id") or None)})
        if path == "/api/forget":
            mgr.forget()
            return self._send(200, {"ok": True})
        if path == "/api/clear":  # {"all": true} also clears failed downloads
            return self._send(200, {"ok": True, "cleared": mgr.clear_finished(failed=bool(body.get("all")))})
        if path == "/api/reveal_log":
            from .core import state_dir
            _open(str(state_dir() / "logs" / "grab.log"), reveal=True)
            return self._send(200, {"ok": True})
        if path in ("/api/reveal", "/api/open"):
            job = mgr.get(jid) if jid else None
            if job and job.files:
                target = next((f for f in reversed(job.files) if Path(f).exists()), job.files[-1])
                _open(target, reveal=path == "/api/reveal")
            elif not jid:
                # the output folder the page is set to (only folders, never files)
                folder = Path(body.get("path") or State.defaults.out_dir).expanduser()
                folder.mkdir(parents=True, exist_ok=True)
                if folder.is_dir():
                    _open(str(folder), reveal=False)
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


def _ext_add_impl(handler: Handler):
    if not handler._extension():
        return handler._send(403, {"error": "forbidden"})
    try:
        body = json.loads(handler.rfile.read(int(handler.headers.get("Content-Length") or 0)) or b"{}")
    except ValueError:
        return handler._ext_send(400, {"error": "bad json"})
    url, page = str(body.get("url") or ""), str(body.get("page") or "")
    if not url.startswith(("http://", "https://")):
        return handler._ext_send(400, {"error": "only http(s) links can be downloaded"})
    # auto-download, the hover button and the Reddit buttons: what you already have isn't fetched twice
    if (body.get("auto") or body.get("once")) and (State.mgr.has_url(url) or State.mgr.has_url(unwrap_url(url))):
        return handler._ext_send(200, {"added": 0, "ids": [], "duplicate": True})
    prefs = State.prefs()
    opts = Options.from_dict({**State.defaults.to_dict(), **prefs, **PRESETS.get(prefs.get("preset", "best"), {})})
    opts.out_dir = str(Path(opts.out_dir or State.defaults.out_dir).expanduser())
    # a click on a subreddit, profile, playlist...: the extension opens the picker instead
    if not body.get("auto") and not body.get("direct") and _pick_first([url], opts)[1]:
        return handler._ext_send(200, {"pick": True, "added": 0, "ids": [], "open": _pick_path(url)})
    if body.get("direct") and url != page:  # a plain video file the browser was playing: yt-dlp can't tell what it is
        from .core import DIRECT_EXTS, _ext
        from .listing import IMAGE_EXTS
        opts.mode = "direct"
        # a single plain connection: named by what the file turns out to be, and a picture never "resumes" into
        # another one that happens to have the same name
        if _ext(url) not in DIRECT_EXTS or _ext(url) in IMAGE_EXTS:
            opts.aria2 = False
        if body.get("kind") == "image":  # the hover button: save it under its own name, and only if it is a picture
            from .core import batch_names
            clean = unwrap_url(url)
            opts.filename = batch_names([(clean, "image")])[clean]
    if body.get("quality") and str(body.get("quality")) in QUALITIES:
        opts.quality = str(body["quality"])
    if body.get("mode") in MODES:
        opts.mode = str(body["mode"])
    # Optional per-site cookies for this download (when sharing is enabled, works on any site the user is logged into)
    raw_cookies = body.get("cookies")
    if isinstance(raw_cookies, list) and raw_cookies and not opts.cookies_file:
        from .core import save_crawl_cookies
        cpath = save_crawl_cookies(raw_cookies)
        if cpath:
            opts.cookies_file = cpath
    # Optional real request headers captured by the extension (iframe Referer, Origin, Authorization, etc.)
    # Authorization / X-... tokens are only ever sent to this link's own host (never to another host a playlist
    # or redirect points at) and are kept out of the history file: see grab/safety.py
    safe_hdrs = clean_header_pairs(body.get("headers"), allow=lambda n: (
        n.lower() in ("referer", "origin", "authorization", "user-agent", "accept", "accept-language") or n.lower().startswith("x-")))
    captured_ref = next((v for k, v in safe_hdrs.items() if k.lower() == "referer"), "")
    if url != page or captured_ref:  # a raw stream: it needs the real Referer (iframe or page), headers, and page title
        ref = captured_ref or (strip_tracking(page) if page.startswith("http") else "")
        if ref:
            opts.referer = ref
        if url != page:
            opts.title = str(body.get("title") or "")[:200]
        ua = str(body.get("user_agent") or "")
        merged = {**(opts.headers or {}), **{k: v for k, v in safe_hdrs.items() if k.lower() != "referer"}}
        if ua:
            merged.setdefault("User-Agent", ua)  # same browser identity that played it
        if merged:
            opts.headers = merged
    elif body.get("user_agent") and any(isinstance(c, dict) and c.get("name") == "cf_clearance" for c in raw_cookies or []):
        # you solved this site's captcha in the browser: the pass it gave only counts together with the browser's name
        opts.headers = {**(opts.headers or {}), "User-Agent": str(body["user_agent"])[:300]}
    jobs = State.mgr.add([url], opts)
    if body.get("now"):
        for j in jobs:
            State.mgr.start_now(j.id)
    return handler._ext_send(200, {"added": len(jobs), "ids": [j.id for j in jobs]})


Handler._ext_add = _ext_add_impl


def _ext_add_many(handler: Handler):
    """"Everything on this page" in the extension: the pictures and videos you ticked, as one group in the
    list, saved in a folder named after the page, each under its own name."""
    if not handler._extension():
        return handler._send(403, {"error": "forbidden"})
    try:
        body = json.loads(handler.rfile.read(int(handler.headers.get("Content-Length") or 0)) or b"{}")
    except ValueError:
        return handler._ext_send(400, {"error": "bad json"})
    prefs = State.prefs()
    base = Options.from_dict({**State.base_options().to_dict(), **PRESETS.get(prefs.get("preset", "best"), {})})
    cookies = body.get("cookies")
    cookies_file = ""
    if isinstance(cookies, list) and cookies:
        from .core import save_crawl_cookies
        cookies_file = save_crawl_cookies(cookies)
    group = _add_picked(str(body.get("page") or ""), str(body.get("title") or "")[:200], body.get("items"), base,
                        str(body.get("user_agent") or ""),
                        heading="{n} crawled from {name}" if body.get("crawled") else "{n} files from {name}",
                        cookies_file=cookies_file)
    if not group:
        return handler._ext_send(400, {"error": "nothing to download"})
    return handler._ext_send(200, {"added": group.children, "id": group.id})


def _downloads_sub() -> str:
    """Grab's download folder as a path inside ~/Downloads ("grab"), so files the browser downloads for a crawl
    land next to Grab's; "" when it's somewhere else."""
    try:
        out = Path(State.base_options().out_dir).expanduser().resolve()
        return out.relative_to((Path.home() / "Downloads").resolve()).as_posix()
    except (ValueError, OSError, AttributeError):
        return ""


_RECORDINGS: dict[str, dict] = {}
_REC_LOCK = threading.Lock()


def _ext_record(handler: Handler):
    """A video the extension records while it plays (players that never fetch a file or a playlist of their own),
    sent in order, piece by piece: ?id=&seq=0,1,2…&name=&page=&end=1 on the last. Saved in Grab's folder as
    "<name> (recorded).webm"."""
    if not handler._extension():
        return handler._send(403, {"error": "forbidden"})
    q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    rid = (q.get("id") or [""])[0]
    try:
        seq = int((q.get("seq") or ["-1"])[0])
        n = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        return handler._ext_send(400, {"error": "bad request"})
    if not (8 <= len(rid) <= 64 and rid.isalnum()) or seq < 0 or n < 0 or n > 64 * 1024 * 1024:
        return handler._ext_send(400, {"error": "bad request"})
    data = handler.rfile.read(n) if n else b""
    from .core import sanitize_filename, site_folder
    with _REC_LOCK:
        rec = _RECORDINGS.get(rid)
        if seq == 0 and not rec:
            page = (q.get("page") or [""])[0]
            name = sanitize_filename((q.get("name") or [""])[0])[:150] or "video"
            out = Path(State.base_options().out_dir).expanduser()
            try:
                if page.startswith("http"):
                    out = out / site_folder(page)
            except Exception:  # noqa: BLE001 - the main folder will do
                pass
            out.mkdir(parents=True, exist_ok=True)
            final, k = out / f"{name} (recorded).webm", 2
            while final.exists():
                final, k = out / f"{name} (recorded {k}).webm", k + 1
            rec = _RECORDINGS[rid] = {"part": final.with_suffix(".webm.part"), "final": final, "next": 0, "size": 0}
        if not rec or seq != rec["next"]:
            return handler._ext_send(409, {"error": "out of order", "next": rec["next"] if rec else 0})
        with open(rec["part"], "ab") as f:
            f.write(data)
        rec["next"] += 1
        rec["size"] += len(data)
        if (q.get("end") or ["0"])[0] == "1":
            del _RECORDINGS[rid]
            if rec["size"] == 0:
                rec["part"].unlink(missing_ok=True)
                return handler._ext_send(200, {"ok": False, "error": "Nothing was recorded"})
            rec["part"].rename(rec["final"])
            return handler._ext_send(200, {"ok": True, "saved": str(rec["final"]), "size": rec["size"]})
    return handler._ext_send(200, {"ok": True})


def main(argv=None):
    p = argparse.ArgumentParser(prog="grab-gui", description="GUI for grab (opens in your browser)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--out", default=Options().out_dir)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--state-dir", default=str(state_dir()), help="where history and settings are kept")
    p.add_argument("--no-auto-update", action="store_true", help="never update yt-dlp/gallery-dl by itself")
    p.add_argument("--exit-with-parent", action="store_true", help="quit when the launching app goes away (used by Grab.app)")
    a = p.parse_args(argv)

    sd = Path(a.state_dir).expanduser()
    os.environ["GRAB_STATE_DIR"] = str(sd)  # everything (history, settings, shared logins) lives in this one folder
    State.prefs_file = sd / "prefs.json"
    from .core import log, start_log_file
    start_log_file(sd / "logs" / "grab.log")
    log.info("engine %s started (yt-dlp %s)", __version__, tool_status()["yt-dlp"])
    _sync_extension(sd)
    workers = State.prefs().get("workers") or a.jobs
    State.mgr = Manager(int(workers), state_file=str(sd / "history.json"),
                        keep_history=State.prefs().get("keep_history", True) is not False)
    State.defaults = Options(out_dir=str(Path(a.out).expanduser()))

    srv = None
    for port in range(a.port, a.port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit("grab-gui: no free port")
    srv.daemon_threads = True

    def restart():
        """Re-exec ourselves so a freshly installed yt-dlp / gallery-dl is actually loaded.
        Same process id and port, so Grab.app and open pages just reconnect."""
        State.mgr.save()
        srv.server_close()
        sys.stdout.flush()
        cmd = [sys.executable, "-m", "grab.web", "--no-browser", "--port", str(srv.server_address[1]),
               "--jobs", str(a.jobs), "--out", a.out, "--state-dir", a.state_dir]
        if a.exit_with_parent:
            cmd.append("--exit-with-parent")
        if sys.platform.startswith("win"):
            subprocess.Popen(cmd)
            os._exit(0)
        os.execv(sys.executable, cmd)

    State.scheduler = Scheduler(State.mgr, State.prefs).start()
    State.watcher = Watcher(State.mgr, sd / "watch.json", State.base_options).start()
    State.crawls = CrawlTasks(sd / "crawl_tasks.json")
    State.updater = Updater(State.mgr, sd / "update.json", State.prefs, restart)
    State.updater.after_restart()
    State.mgr.outdated_hook = State.updater.request
    if a.no_auto_update:
        State.updater.status.update(state="off", message="Automatic updates are disabled for this session")
    else:
        State.updater.start()

    if a.exit_with_parent:
        # If Grab.app is force-quit or crashes it can't stop us; notice and shut down cleanly ourselves.
        parent = os.getppid()

        def watch_parent():
            while os.getppid() == parent:
                time.sleep(2)
            if sys.platform.startswith("win"):
                State.mgr.pause()
                State.mgr.save()
                os._exit(0)
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=watch_parent, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"grab GUI running at {url}  (Ctrl-C to quit)", flush=True)
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    def _stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)  # a parent may have started us with SIGINT ignored
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        # Pause (not cancel) so unfinished downloads show up as resumable next launch.
        State.mgr.pause()
        deadline = time.time() + 2.5
        while State.mgr.running and time.time() < deadline:
            time.sleep(0.1)
        State.mgr.save()
        print("\nbye")


if __name__ == "__main__":
    main()
