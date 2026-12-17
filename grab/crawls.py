"""Crawls Grab hands to the browser extension.

Some sites only give their videos to a real browser (a click on the video, then its Download button, with your
login). Grab can't do that itself, so `grab crawl <page>` (or POST /api/crawl) puts the page in a small queue
here, and the Grab Stream Catcher extension picks it up within a minute and crawls it in a window of its own.
With `every` set, the extension keeps the page on its list of pages to check and downloads only new videos.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid
from pathlib import Path

MAX_TASKS = 500
# the crawl options a task may carry (the same names the extension uses)
OPTION_KEYS = {"videos": bool, "pictures": bool, "buttons": bool, "browser": bool, "next": bool, "follow": bool,
               "depth": int, "maxPages": int, "scroll": str, "minSeconds": int, "onlyNew": bool, "record": bool}


def parse_every(value) -> float:
    """'6h', '30m', '2d', '1w' or a number of hours -> hours (0 = just once). Raises ValueError if it can't tell."""
    if value in (None, "", 0, "0", "once"):
        return 0.0
    if isinstance(value, (int, float)):
        hours = float(value)
    else:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hrs?|hours?|d|days?|w|weeks?)?", str(value).strip().lower())
        if not m:
            raise ValueError(f"not a time: {value!r} (try 6h, 1d or 1w)")
        hours = float(m.group(1)) * {"m": 1 / 60, "h": 1, "d": 24, "w": 168}[(m.group(2) or "h")[0]]
    if hours <= 0:
        raise ValueError(f"not a time: {value!r} (try 6h, 1d or 1w)")
    return max(0.25, min(672.0, hours))


def clean_options(options: dict | None) -> dict:
    out = {}
    for k, kind in OPTION_KEYS.items():
        v = (options or {}).get(k)
        if v is None:
            continue
        try:
            out[k] = bool(v) if kind is bool else int(v) if kind is int else str(v)[:20]
        except (TypeError, ValueError):
            continue
    return out


class CrawlTasks:
    """A small file-backed queue: added by you, taken (once) by the extension."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text())
            return [t for t in data if isinstance(t, dict) and str(t.get("url", "")).startswith(("http://", "https://"))]
        except (OSError, ValueError):
            return []

    def _save(self, tasks: list[dict]):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(tasks, indent=1))
        tmp.replace(self.path)

    def add(self, urls: list[str], every=0, options: dict | None = None) -> list[dict]:
        hours = parse_every(every)
        opts = clean_options(options)
        with self.lock:
            tasks = self._load()
            waiting = {t["url"] for t in tasks}
            added = []
            for url in urls:
                url = str(url).strip()
                if not url.startswith(("http://", "https://")) or url in waiting or len(tasks) >= MAX_TASKS:
                    continue
                t = {"id": uuid.uuid4().hex[:12], "url": url, "every": hours, "options": opts, "added": time.time()}
                tasks.append(t)
                waiting.add(url)
                added.append(t)
            self._save(tasks)
        return added

    def waiting(self) -> list[dict]:
        with self.lock:
            return self._load()

    def take(self) -> list[dict]:
        """Everything waiting, handed to the extension (and so no longer waiting here)."""
        with self.lock:
            tasks = self._load()
            if tasks:
                self._save([])
            return tasks

    def remove(self, task_id: str | None = None) -> int:
        with self.lock:
            tasks = self._load()
            keep = [t for t in tasks if task_id and t["id"] != task_id]
            self._save(keep)
            return len(tasks) - len(keep)


# ---------------------------------------------------------------- grab crawl …

def find_grab(ports=range(8765, 8785), timeout=1.5) -> int | None:
    """The port of the Grab that's running on this computer (the app or grab --gui), or None."""
    import urllib.request
    for port in ports:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ext/ping", timeout=timeout) as r:
                if json.load(r).get("app") == "grab":
                    return port
        except (OSError, ValueError):
            continue
    return None


def _post(port: int, path: str, body: dict) -> dict:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return {"error": json.load(e).get("error") or f"HTTP {e.code}"}
        except ValueError:
            return {"error": f"HTTP {e.code}"}


def cli(argv: list[str]) -> int:
    import argparse
    import urllib.request
    from .core import parse_urls
    p = argparse.ArgumentParser(
        prog="grab crawl",
        description="Crawl pages in your browser with the Grab Stream Catcher extension: it clicks every video, presses "
                    "the site's Download button and downloads like a normal browser download. Grab must be running; the "
                    "extension picks the pages up within a minute.")
    p.add_argument("urls", nargs="*", help="pages to crawl")
    p.add_argument("-f", "--file", action="append", default=[], help="a text file with one page link per line")
    p.add_argument("--every", default="", help="check the pages again this often and download only new videos (6h, 1d, 1w)")
    p.add_argument("--only-new", action="store_true", help="skip videos an earlier crawl already downloaded")
    p.add_argument("--next", action="store_true", help="also go through the list's next pages (Next ›, page 2…)")
    p.add_argument("--follow", type=int, default=0, metavar="DEPTH", help="also open the pages it links to on the same site, this many links deep")
    p.add_argument("--max-pages", type=int, default=0, help="at most this many pages per crawl")
    p.add_argument("--to-the-end", action="store_true", help="scroll endless feeds to the very end")
    p.add_argument("--pictures", action="store_true", help="also download pictures")
    p.add_argument("--min-seconds", type=int, default=0, help="skip videos shorter than this")
    p.add_argument("--list", action="store_true", help="show the crawls still waiting for the extension, and stop")
    p.add_argument("--clear", action="store_true", help="drop the crawls still waiting for the extension, and stop")
    p.add_argument("--port", type=int, default=0, help="Grab's port (found by itself if left out)")
    args = p.parse_args(argv)

    port = args.port or find_grab()
    if not port:
        print("grab crawl: Grab isn't running. Open the Grab app (or run grab --gui), then try again.", file=sys.stderr)
        return 2
    if args.list:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/crawls", timeout=10) as r:
            tasks = json.load(r)["tasks"]
        print(f"{len(tasks)} crawl(s) waiting for the browser extension" + (":" if tasks else "."))
        for t in tasks:
            print(f"  {t['url']}" + (f"   (every {t['every']:g} h)" if t.get("every") else ""))
        return 0
    if args.clear:
        print(f"Dropped {_post(port, '/api/crawl/remove', {}).get('removed', 0)} waiting crawl(s).")
        return 0

    urls = list(args.urls)
    for f in args.file:
        try:
            urls += Path(f).expanduser().read_text().splitlines()
        except OSError as e:
            print(f"grab crawl: can't read {f}: {e}", file=sys.stderr)
            return 2
    urls = parse_urls(urls)
    if not urls:
        p.print_usage()
        print("grab crawl: give at least one page link (or -f pages.txt)", file=sys.stderr)
        return 2
    try:
        every = parse_every(args.every)
    except ValueError as e:
        print(f"grab crawl: --every: {e}", file=sys.stderr)
        return 2
    # only what you asked for: the rest follows your crawl settings in the extension
    options = {"onlyNew": True if args.only_new or every else None, "next": args.next or None, "pictures": args.pictures or None}
    if args.follow:
        options.update(follow=True, depth=args.follow)
    if args.max_pages:
        options["maxPages"] = args.max_pages
    if args.to_the_end:
        options["scroll"] = "end"
    if args.min_seconds:
        options["minSeconds"] = args.min_seconds
    r = _post(port, "/api/crawl", {"urls": urls, "every": every, "options": {k: v for k, v in options.items() if v is not None}})
    if r.get("error"):
        print(f"grab crawl: {r['error']}", file=sys.stderr)
        return 1
    skipped = len(urls) - r["added"]
    print(f"Handed {r['added']} page(s) to the browser extension" + (f", checked every {every:g} h for new videos" if every else "")
          + (f" ({skipped} already waiting)" if skipped else "")
          + ". Keep the browser open: it starts within a minute, in a window of its own.")
    return 0
