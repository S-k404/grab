"""Download engine shared by the CLI and the web GUI.

Each URL becomes a Job. A Manager runs up to `workers` jobs at the same time.
For every job the engine tries, in order:

  1. yt-dlp      - video/audio from ~1800 sites, handles HLS (m3u8), DASH (mpd),
                   ISM, RTMP etc. HLS/DASH fragments are fetched in parallel.
  2. gallery-dl  - image/gallery posts (Reddit, Twitter/X, Imgur, Instagram,
                   Pixiv, DeviantArt, boorus, ...), used when yt-dlp finds no video.
  3. direct      - anything else that isn't an HTML page (zip, pdf, iso, ...),
                   fetched with aria2c multi-connection or a plain HTTP stream.
"""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import filecmp
import hashlib
import itertools
import json
import logging
import mimetypes
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yt_dlp
from yt_dlp.postprocessor.embedthumbnail import EmbedThumbnailPP
from yt_dlp.utils import DownloadCancelled, PostProcessingError, parse_bytes, sanitize_filename

from .browser import _parse_netscape_cookies
from .safety import (
    ScopedRedirectHandler,
    ScopedYoutubeDL,
    UnsafeManifest,
    check_proxy,
    child_headers,
    host_of,
    is_plain_header,
    plain_headers,
    require_web_url,
    safe_manifest,
    same_host,
    scoped_for,
    split_headers,
    write_private,
)
from .extract import (
    THUMB_ONLY,
    ExtractedItem,
    ExtractionResult,
    _filename_from_cd,
    correct_media_ext,
    extract_google_drive_confirm,
    extract_media,
    is_threads_url,
    is_video_link,
    missing_media_ext,
    not_media_reason,
    resolve_file_host,
    sniff_image_ext,
    strip_byte_range,
    upgrade_image_url,
)

MODES = ("auto", "video", "audio", "images", "direct")
QUALITIES = ("best", "2160", "1440", "1080", "720", "480", "360")
IMAGE_FORMATS = ("original", "png", "jpg", "webp")
NAMING_STYLES = ("default", "uploader", "date", "clean")
BROWSERS = ("", "extension", "chrome", "safari", "firefox", "zen", "brave", "edge", "chromium", "opera", "vivaldi")

# browser id -> app names to look for in /Applications (to only offer browsers you actually have)
BROWSER_APPS = {
    "chrome": ["Google Chrome"], "safari": ["Safari"], "firefox": ["Firefox"], "zen": ["Zen", "Zen Browser"],
    "brave": ["Brave Browser"], "edge": ["Microsoft Edge"], "chromium": ["Chromium"], "opera": ["Opera"], "vivaldi": ["Vivaldi"],
}
BROWSER_NAMES = {"extension": "Logins shared by the Brave extension", "chrome": "Chrome", "safari": "Safari", "firefox": "Firefox", "zen": "Zen", "brave": "Brave",
                 "edge": "Edge", "chromium": "Chromium", "opera": "Opera", "vivaldi": "Vivaldi"}


# Every download's progress notes and errors also go to a log file (see start_log_file), so a failure can be
# looked into after the fact. Nothing is printed when no file is set up (the CLI and tests).
log = logging.getLogger("grab")
log.addHandler(logging.NullHandler())


def start_log_file(path: Path | None = None) -> Path:
    """Log to <state dir>/logs/grab.log, kept small: 1 MB, plus two older files."""
    from logging.handlers import RotatingFileHandler
    path = Path(path or state_dir() / "logs" / "grab.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    for h in [h for h in log.handlers if isinstance(h, RotatingFileHandler)]:
        log.removeHandler(h)
        h.close()
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return path


def state_dir() -> Path:
    """Where Grab keeps history, settings and shared logins."""
    if os.environ.get("GRAB_STATE_DIR"):  # tests / portable setups
        return Path(os.environ["GRAB_STATE_DIR"]).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Grab"
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "Grab"
    return Path.home() / ".config" / "grab"


# ---- logins shared by the browser extension (no access to the browser's own files needed) ----

def shared_cookies_path() -> Path:
    return state_dir() / "logins" / "extension-cookies.txt"


def shared_logins_info() -> dict:
    try:
        return json.loads((state_dir() / "logins" / "extension-cookies.json").read_text())
    except (OSError, ValueError):
        return {}


def _netscape_lines(cookies: list[dict], note: str) -> tuple[list[str], int]:
    """chrome.cookies cookies as the lines of a Netscape cookies.txt, and how many there are."""
    lines = ["# Netscape HTTP Cookie File", f"# {note}", ""]
    n = 0
    for c in cookies if isinstance(cookies, list) else []:
        if not isinstance(c, dict):
            continue
        name, value, domain = str(c.get("name", "")), str(c.get("value", "")), str(c.get("domain", ""))
        if not name or not domain or any(ch in name + value + domain for ch in "\t\n\r"):
            continue
        host_only = bool(c.get("hostOnly"))
        dom = domain.lstrip(".") if host_only else ("." + domain.lstrip("."))
        prefix = "#HttpOnly_" if c.get("httpOnly") else ""
        exp = int(c.get("expirationDate") or 0)
        lines.append("\t".join([prefix + dom, "FALSE" if host_only else "TRUE", str(c.get("path") or "/"),
                                "TRUE" if c.get("secure") else "FALSE", str(exp), name, value]))
        n += 1
    return lines, n


def save_crawl_cookies(cookies: list[dict]) -> str:
    """The browser's cookies for the files and streams of one crawled page (only their hosts), as a private
    cookies.txt those downloads use, so they're fetched the way the browser fetched them. Deleted after 2 days."""
    import tempfile
    d = state_dir() / "logins"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    for old in d.glob("crawl-*.txt"):
        try:
            if time.time() - old.stat().st_mtime > 2 * 86400:
                old.unlink()
        except OSError:
            pass
    lines, n = _netscape_lines(cookies[:2000] if isinstance(cookies, list) else [], "From a Grab crawl. Private: readable by your user only.")
    if not n:
        return ""
    fd, path = tempfile.mkstemp(prefix="crawl-", suffix=".txt", dir=d)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    return path


def save_shared_cookies(cookies: list[dict], sites: list[str], browser: str = "") -> int:
    """Write the extension's cookies as a private Netscape cookies.txt (what yt-dlp / gallery-dl read)."""
    d = state_dir() / "logins"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    lines, n = _netscape_lines(cookies, "Shared by the Grab browser extension. Private: readable by your user only.")
    tmp = d / "extension-cookies.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, shared_cookies_path())
    meta = {"sites": sorted(set(sites)), "cookies": n, "browser": browser, "updated": time.time()}
    (d / "extension-cookies.json").write_text(json.dumps(meta))
    return n


def clear_shared_cookies():
    for name in ("extension-cookies.txt", "extension-cookies.json"):
        (state_dir() / "logins" / name).unlink(missing_ok=True)


def resolve_login(o: "Options") -> tuple[str | None, tuple | None]:
    """(cookies file, browser) to use: your cookies.txt > a browser Grab can read > logins shared by the extension."""
    shared = str(shared_cookies_path()) if shared_cookies_path().is_file() else None
    if o.cookies_file:
        return o.cookies_file, None
    if o.cookies_browser == "extension":
        return shared, None
    if o.cookies_browser and not (browser_data_blocked(o.cookies_browser) and shared):
        return None, cookie_source(o.cookies_browser)
    return shared, None  # nothing chosen (or macOS blocks that browser): use what the extension shared, if anything


@contextlib.contextmanager
def login_for(o: "Options"):
    """Yields (private temp copy of the cookies file, browser spec). The copy is deleted afterwards
    (yt-dlp and gallery-dl write cookies back to their file, so parallel downloads each get their own)."""
    import tempfile
    src, browser = resolve_login(o)
    tmp = None
    if src and os.path.isfile(src):
        d = state_dir() / "logins"
        d.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="job-", suffix=".txt", dir=d)
        os.close(fd)
        os.chmod(tmp, 0o600)
        shutil.copyfile(src, tmp)
    try:
        yield tmp, browser
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def installed_browsers() -> list[str]:
    roots = [Path("/Applications"), Path("/System/Applications"), Path("/System/Volumes/Preboot/Cryptexes/App/System/Applications"),
             Path.home() / "Applications"]
    return [b for b, apps in BROWSER_APPS.items() if any((r / f"{a}.app").exists() for r in roots for a in apps)]


def _zen_profile() -> str | None:
    """Zen is Firefox-based: yt-dlp/gallery-dl read it as 'firefox' pointed at Zen's profile folder."""
    import configparser
    base = Path.home() / "Library/Application Support/zen"
    ini = configparser.ConfigParser()
    try:
        ini.read(base / "profiles.ini")
    except configparser.Error:
        pass
    for section in ini.sections():  # [Install...] Default= is the profile Zen actually opens
        if section.startswith("Install") and ini[section].get("Default"):
            return str(base / ini[section]["Default"])
    profiles = sorted(base.glob("Profiles/*/cookies.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(profiles[0].parent) if profiles else None


def cookie_source(browser: str) -> tuple | None:
    """yt-dlp's cookiesfrombrowser tuple: (browser, profile, keyring, container)."""
    if not browser:
        return None
    if browser == "zen":
        prof = _zen_profile()
        return ("firefox", prof, None, None) if prof else ("firefox", None, None, None)
    return (browser, None, None, None)


def cookie_arg(browser: str) -> str:
    """The same, as gallery-dl's --cookies-from-browser value."""
    src = cookie_source(browser)
    return f"{src[0]}:{src[1]}" if src and src[1] else (src[0] if src else "")


_LOGIN_HINTS = ("sign in", "log in", "login", "logged-in", "authenticat", "cookies", "private", "members-only",
                "confirm your age", "not be found", "blocked by network security", "unavailable", "authoriz", "401", "403")


def needs_login(msg: str) -> bool:
    """Would picking a logged-in browser probably fix this error?"""
    m = (msg or "").lower()
    if classify(m) == "captcha" or (classify(m) == "gone" and "instagram" not in m):
        return False
    return any(k in m for k in _LOGIN_HINTS) and not cookie_problem(m)


BROWSER_DATA = {  # where each browser keeps its profiles
    "chrome": "Google/Chrome", "brave": "BraveSoftware/Brave-Browser", "edge": "Microsoft Edge", "chromium": "Chromium",
    "opera": "com.operasoftware.Opera", "vivaldi": "Vivaldi", "firefox": "Firefox", "zen": "zen",
}
FULL_DISK_ACCESS = ("open System Settings → Privacy & Security → Full Disk Access, switch on Grab "
                    "(use + to add it from your Applications folder if it isn't listed), then press Retry")


def browser_data_blocked(browser: str) -> bool:
    """Is macOS keeping Grab out of this browser's data folder (privacy protection)?"""
    if sys.platform != "darwin":
        return False
    d = BROWSER_DATA.get(browser)
    if not d:
        return False
    path = Path.home() / "Library/Application Support" / d
    try:
        os.listdir(path)
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def cookie_problem(msg: str) -> str:
    """Explain a failure to *read* the chosen browser's cookies (macOS permissions etc.), or ''."""
    m = (msg or "").lower()
    if sys.platform.startswith("win") and (
        "app-bound" in m
        or "dpapi" in m
        or "decrypt" in m
        or ("could not copy" in m and "cookie" in m)
        or ("permission" in m and "cookie" in m)
    ):
        return ("Windows browsers lock cookies while open or use App-Bound Encryption. Close that browser and retry, "
                "or click 'Share logins' in the Grab browser extension.")
    if "safari" in m and ("operation not permitted" in m or "permission" in m or "binarycookies" in m):
        return ("Safari keeps its cookies private: open System Settings → Privacy & Security → Full Disk Access and turn on "
                "Grab (and Terminal, for the command line), or pick another browser you're logged in with.")
    if "keyring" in m or "safe storage" in m or "decrypt" in m or "keychain" in m:
        return ("macOS asks once before Grab may read this browser's logins (a Keychain prompt). Press Retry and choose "
                "'Always Allow'.")
    if "operation not permitted" in m or (("could not find" in m) and "cookie" in m and
                                          any(browser_data_blocked(b) for b in BROWSER_DATA if b in m)):
        return "macOS is protecting that browser's data from other apps. To let Grab use your login, " + FULL_DISK_ACCESS + "."
    if ("could not find" in m or "no such file" in m) and "cookie" in m:
        return "Grab couldn't find that browser's data. Open it once and log in to the site, then retry."
    return ""

# Links ending in these go straight to aria2c instead of yt-dlp / gallery-dl.
DIRECT_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "zst", "lz4", "iso", "dmg", "pkg", "exe", "msi",
    "apk", "apks", "xapk", "ipa", "deb", "rpm", "appimage", "pdf", "epub", "mobi", "azw3", "fb2", "djvu",
    "cbz", "cbr", "torrent", "bin", "dat", "img", "raw", "csv", "tsv", "json", "jsonl", "parquet", "txt",
    "md", "srt", "vtt", "ass", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "psd",
    "ai", "blend", "stl", "obj", "fbx", "glb", "gltf", "usdz", "safetensors", "ckpt", "gguf", "onnx", "pt",
    "pth", "ttf", "otf", "woff2", "jpg", "jpeg", "png", "gif", "webp", "avif", "heic", "heif", "bmp", "tif",
    "tiff", "svg", "mp3", "m4a", "aac", "flac", "wav", "ogg", "opus", "wma",
}

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


def _bin(name: str) -> str | None:
    """Find a tool next to the running interpreter first (the venv), then on PATH."""
    parent = Path(sys.executable).parent
    candidates = [f"{name}.exe", f"{name}.cmd", name] if sys.platform.startswith("win") else [name]
    for cand in candidates:
        local = parent / cand
        if local.exists():
            return str(local)
    return shutil.which(name)


ARIA2C = _bin("aria2c")
GALLERY_DL = _bin("gallery-dl")
FFMPEG = _bin("ffmpeg")


@dataclasses.dataclass
class Options:
    out_dir: str = str(Path.home() / "Downloads" / "grab")
    mode: str = "auto"
    quality: str = "best"
    container: str = "mp4"          # mp4 | mkv | webm
    audio_format: str = "m4a"       # m4a | mp3 | opus | flac | wav
    subtitles: bool = False
    cookies_browser: str = ""       # load login cookies from this browser
    cookies_file: str = ""          # or from a Netscape cookies.txt
    referer: str = ""
    headers: dict = dataclasses.field(default_factory=dict)
    fragments: int = 8              # parallel HLS/DASH fragment downloads per video
    aria2: bool = True              # use aria2c (multi-connection) for direct file downloads
    aria2_streams: bool = False     # also hand yt-dlp's plain-HTTP video streams to aria2c (no live %)
    aria2_conns: int = 16
    archive: bool = True            # skip things already downloaded
    expand_playlists: bool = True   # split playlists/channels into parallel jobs
    items: str = ""                 # only these playlist/gallery items, e.g. "1-20" or "1,4,9-12"
    smart: bool = True              # on errors, automatically retry with other download strategies
    folders: str = "site"           # "site": Youtube/, Reddit/, ... sub-folders  |  "none": everything in out_dir
    title: str = ""                 # name to use when the link itself has none (raw streams from the browser extension)
    media: str = "all"              # profiles/galleries: "all" | "images" (photos only) | "videos" (videos only)
    scan: int = 0                   # only look at the newest N entries of each playlist/profile level (0 = all)
    watch: str = ""                 # id of the watched source this download came from (see watch.py)
    compat: bool = True             # best quality, but as H.264/HEVC MP4 that plays everywhere (AV1/VP9 get converted)
    clip: str = ""                  # only this part, e.g. "1:20-2:45" (end may be empty = to the end)
    sponsorblock: bool = True       # YouTube: cut sponsor segments, self-promotion and "subscribe" reminders
    chapters: bool = True           # keep chapter markers
    thumbnail: bool = True          # embed the thumbnail as cover art
    sub_langs: str = ""             # subtitles to embed: "en", "en,es", "all" ("" = none)
    polite: bool = True             # Instagram, X, TikTok...: one download at a time per site, with random pauses
    rate_limit: str = ""            # e.g. "5M" per job
    subfolder: str = ""             # set for playlist children
    filename: str = ""              # exact file name for one link of a page batch (see batch_names), so clashes stay apart
    image_format: str = "original"  # "original" | "png" | "jpg" | "webp" (convert WebP/AVIF/HEIC to compatible images)
    upgrade_images: bool = True     # upgrade CDN/thumbnail image links to full-resolution originals (with fallback)
    naming: str = "default"         # "default" | "uploader" | "date" | "clean"
    proxy_url: str = ""             # optional HTTP/SOCKS5 proxy (e.g. http://127.0.0.1:8080 or socks5://...)
    deep_extract: bool = False      # force headless Chromium deep network + DOM extraction directly

    @classmethod
    def from_dict(cls, d: dict) -> "Options":
        fields = {f.name: f for f in dataclasses.fields(cls)}
        kw = {}
        for k, v in (d or {}).items():
            if k not in fields or v is None:
                continue
            t = fields[k].type
            if t == "int":
                v = int(v)
            elif t == "bool":
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            kw[k] = v
        return cls(**kw)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


_ids = itertools.count(1)


@dataclasses.dataclass
class Job:
    url: str
    opts: Options
    id: int = dataclasses.field(default_factory=lambda: next(_ids))
    parent: int | None = None
    status: str = "queued"          # queued | running | paused | done | skipped | error | cancelled
    stage: str = ""
    tool: str = ""
    title: str = ""
    site: str = ""
    thumbnail: str = ""             # remote URL, or a local image path (galleries)
    uploader: str = ""
    duration: float | None = None
    size: int | None = None         # bytes on disk once finished
    children: int = 0               # playlist parents: number of items queued
    strategy: str = ""              # fallback that made it work, e.g. "fewer connections"
    force: bool = False             # "Start now": ignore the download window
    auto_paused: bool = False       # paused because the download window closed (resumes when it opens)
    proxy: str = ""                 # speed-limiter proxy this download goes through
    min_height: int | None = None   # fallback strategies must not quietly drop below this quality
    created: float = dataclasses.field(default_factory=time.time)
    pause_requested: bool = False
    progress: float | None = None
    downloaded: int = 0
    total: int | None = None
    speed: float | None = None
    eta: int | None = None
    files: list = dataclasses.field(default_factory=list)
    error: str = ""
    log: collections.deque = dataclasses.field(default_factory=lambda: collections.deque(maxlen=60))
    started: float | None = None
    finished: float | None = None
    cancel_event: threading.Event = dataclasses.field(default_factory=threading.Event)
    proc: subprocess.Popen | None = None

    def __post_init__(self):
        if not self.site:
            self.site = urllib.parse.urlparse(self.url).netloc.removeprefix("www.").removeprefix("m.")

    def snapshot(self) -> dict:
        return {
            "id": self.id, "url": self.url, "parent": self.parent, "status": self.status,
            "stage": self.stage, "tool": self.tool, "title": self.title or self.url, "has_title": bool(self.title),
            "site": self.site, "thumbnail": self.thumbnail, "uploader": self.uploader,
            "duration": self.duration, "size": self.size, "children": self.children, "strategy": self.strategy,
            "force": self.force, "auto_paused": self.auto_paused,
            "progress": self.progress, "downloaded": self.downloaded, "total": self.total,
            "speed": self.speed, "eta": self.eta, "files": list(self.files),
            "error": self.error, "log": list(self.log)[-12:], "created": self.created,
            "finished": self.finished, "mode": self.opts.mode, "opts_watch": self.opts.watch,
            "cookies_browser": self.opts.cookies_browser,
            "needs_login": self.status == "error" and needs_login(self.error),
            "needs_human": self.status == "error" and classify(self.error) == "captcha",
            "cookie_problem": cookie_problem(self.error) if self.status == "error" else "",
            "elapsed": ((self.finished or time.time()) - self.started) if self.started else None,
        }

    # persisted between app launches
    _KEEP = ("id", "url", "parent", "status", "stage", "tool", "title", "site", "thumbnail", "uploader",
             "duration", "size", "children", "strategy", "force", "auto_paused", "progress", "files", "error", "created",
             "started", "finished")

    def to_record(self) -> dict:
        rec = {k: getattr(self, k) for k in self._KEEP}
        rec["opts"] = self.opts.to_dict()
        rec["opts"]["headers"] = plain_headers(self.opts.headers)  # tokens/Authorization never reach the history file
        if self.status == "error":
            rec["log"] = list(self.log)  # so "Copy details" still works after a restart
        return rec

    @classmethod
    def from_record(cls, rec: dict) -> "Job":
        job = cls(url=rec["url"], opts=Options.from_dict(rec.get("opts") or {}), id=rec["id"])
        job.opts.headers = plain_headers(job.opts.headers)
        for k in cls._KEEP:
            if k in rec and k not in ("id", "url"):
                setattr(job, k, rec[k])
        job.log.extend(str(x) for x in rec.get("log") or [])
        if job.status in ("queued", "running", "paused"):
            job.status, job.stage = "paused", "paused (app was closed)"
        return job

    def reset(self):
        self.status, self.stage, self.error = "queued", "", ""
        self.progress, self.speed, self.eta, self.downloaded, self.total = None, None, None, 0, None
        self.files, self.size, self.started, self.finished, self.strategy = [], None, None, None, ""
        self.cancel_event, self.pause_requested, self.proc = threading.Event(), False, None

    def note(self, msg: str):
        self.log.append(msg)
        log.info("#%d %s", self.id, msg)


class Manager:
    """Queue of jobs with a configurable number of parallel workers."""

    HISTORY_LIMIT = 1000

    def __init__(self, workers: int = 4, state_file: str | None = None, keep_history: bool = True):
        self.workers = max(1, workers)
        self.keep_history = keep_history    # False: finished jobs are never written to disk (only what's still waiting)
        self.jobs: dict[int, Job] = {}
        self.queue: collections.deque[int] = collections.deque()
        self.running: set[int] = set()
        self.cv = threading.Condition()
        self.state_file = Path(state_file) if state_file else None
        self.learned: dict[str, str] = {}   # site -> strategy that fixed errors there last time
        self.hold = False                   # True while the updater installs: queued jobs wait
        self.window_open = True             # False outside the download window (see schedule.py)
        self.proxy: str | None = None       # total-speed-limiter proxy, when a cap is configured
        self.polite_ready: dict[str, float] = {}  # site group -> earliest time its next download may start
        self.outdated_hook = None           # called with a job id when an error suggests yt-dlp is outdated
        if self.state_file:
            self._load()
            threading.Thread(target=self._autosave, daemon=True).start()
        threading.Thread(target=self._scheduler, daemon=True).start()

    # ---- public API -------------------------------------------------------
    def add(self, urls, opts: Options, parent: int | None = None, front: bool = False,
            titles: dict[str, str] | None = None, filenames: dict[str, str] | None = None) -> list[Job]:
        """titles: names to use for links that don't carry their own (e.g. podcast feed items).
        filenames: exact file names to save under (direct downloads from one page)."""
        new = []
        for u in parse_urls(urls):
            job = Job(url=u, opts=dataclasses.replace(opts, title=(titles or {}).get(u) or opts.title,
                                                      filename=(filenames or {}).get(u) or opts.filename), parent=parent)
            new.append(job)
        with self.cv:
            for job in new:
                self.jobs[job.id] = job
            ids = [j.id for j in new]
            if front:
                self.queue.extendleft(reversed(ids))
            else:
                self.queue.extend(ids)
            self.cv.notify_all()
        return new

    def add_group(self, url: str, title: str, batches: list[tuple[list[str], Options, dict[str, str]]],
                  thumbnail: str = "") -> Job:
        """One row in the list (e.g. "23 files from <page>") with its downloads underneath.
        batches: (links, options, names) - links that share options, and the file name for each."""
        parent = Job(url=url, opts=batches[0][1], title=title, status="done", progress=100.0, thumbnail=thumbnail)
        with self.cv:
            self.jobs[parent.id] = parent
        kids = [k for urls, o, names in batches if urls
                for k in self.add(urls, o, parent=parent.id, titles=names, filenames=names)]
        parent.children, parent.stage, parent.finished = len(kids), f"page · {len(kids)} files", time.time()
        return parent

    def set_workers(self, n: int):
        with self.cv:
            self.workers = max(1, min(32, int(n)))
            self.cv.notify_all()

    def cancel(self, job_id: int | None = None):
        with self.cv:
            targets = [self.jobs[job_id]] if job_id in self.jobs else list(self.jobs.values()) if job_id is None else []
            for job in targets:
                if job.status == "queued":
                    job.status = "cancelled"
                    if job.id in self.queue:
                        self.queue.remove(job.id)
                elif job.status == "paused":
                    job.status, job.stage = "cancelled", ""
                elif job.status == "running":
                    job.cancel_event.set()
                    if job.proc and job.proc.poll() is None:
                        job.proc.terminate()
            self.cv.notify_all()

    def pause(self, job_id: int | None = None, auto: bool = False):
        """Stop a job but keep its partial download so resume continues where it left off."""
        with self.cv:
            targets = [self.jobs[job_id]] if job_id in self.jobs else list(self.jobs.values()) if job_id is None else []
            for job in targets:
                if job.status in ("queued", "running"):
                    job.auto_paused = auto
                if job.status == "queued":
                    job.status, job.stage = "paused", "paused"
                    if job.id in self.queue:
                        self.queue.remove(job.id)
                elif job.status == "running":
                    job.pause_requested = True
                    job.cancel_event.set()
                    if job.proc and job.proc.poll() is None:
                        job.proc.terminate()
            self.cv.notify_all()

    def resume(self, job_id: int | None = None, statuses=("paused",)):
        with self.cv:
            targets = [self.jobs[job_id]] if job_id in self.jobs else list(self.jobs.values()) if job_id is None else []
            for job in targets:
                if job.status in statuses and job.id not in self.running:
                    job.reset()
                    self.queue.append(job.id)
            self.cv.notify_all()

    def start_now(self, job_id: int | None = None):
        """Ignore the download window for this job (or all waiting jobs)."""
        with self.cv:
            targets = [self.jobs[job_id]] if job_id in self.jobs else list(self.jobs.values()) if job_id is None else []
            for job in targets:
                if job.status in ("queued", "paused"):
                    job.force, job.auto_paused = True, False
                    if job.status == "queued":
                        job.stage = ""
                        if job.id in self.queue:
                            self.queue.remove(job.id)
                        self.queue.appendleft(job.id)
            self.cv.notify_all()
        for job in targets:
            if job.status == "paused":
                self.resume(job.id)

    def retry(self, job_id: int | None = None):
        self.resume(job_id, statuses=("error", "cancelled", "paused"))

    def remove(self, job_id: int):
        self.cancel(job_id)
        with self.cv:
            for jid in [job_id] + [j.id for j in self.jobs.values() if j.parent == job_id and j.status != "running"]:
                if jid in self.queue:
                    self.queue.remove(jid)
                self.jobs.pop(jid, None)

    def clear_finished(self, failed: bool = False) -> int:
        """Take finished jobs off the list (their files stay where they are). failed=True ("Clear all")
        clears failed ones too. Queued, downloading and paused jobs stay, and so do playlists still downloading."""
        with self.cv:
            ids = self._finished_ids(failed)
            for jid in ids:
                del self.jobs[jid]
        try:
            self.save()  # gone for good, even if Grab quits right away
        except OSError:
            pass
        return len(ids)

    def _finished_ids(self, failed: bool) -> list[int]:
        """Jobs that are over (the caller holds the lock). failed=True counts failed ones too. A playlist or page
        group stays while any of its items is still going."""
        gone = ("done", "skipped", "cancelled") + (("error",) if failed else ())
        busy = {j.parent for j in self.jobs.values() if j.status not in gone}
        return [j.id for j in self.jobs.values() if j.status in gone and j.id not in busy]

    def set_keep_history(self, keep: bool):
        """Turn history on or off. Off only changes what is saved, so the list on screen stays until Grab quits."""
        self.keep_history = keep
        try:
            self.save()
        except OSError:
            pass

    def move(self, job_id: int, to: str) -> bool:
        """Reorder a waiting job: "top" makes it the next to start, "bottom" lets everything else go first.
        Only queued jobs have a place in the line (paused and finished ones don't)."""
        with self.cv:
            job = self.jobs.get(job_id)
            if to not in ("top", "bottom") or not job or job.status != "queued" or job_id not in self.queue:
                return False
            self.queue.remove(job_id)
            (self.queue.appendleft if to == "top" else self.queue.append)(job_id)
            self.cv.notify_all()
            return True

    def export_rows(self, which: str = "all") -> list[dict]:
        """Links to save as a list that "grab -f" and the Import button read again. "failed" and "active" give
        each download that is failed/cancelled or still going (not the playlist around it); "done": finished ones;
        "all": everything as it was added (a playlist counts once, not once per video)."""
        with self.cv:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created)
            known = set(self.jobs)
        leaf = {"failed": ("error", "cancelled"), "active": ("queued", "running", "paused")}
        if which in leaf:
            picked = [j for j in jobs if j.status in leaf[which] and not j.children]
        else:
            ok = ("done", "skipped") if which == "done" else None
            picked = [j for j in jobs if (j.parent is None or j.parent not in known) and (ok is None or j.status in ok)]
        seen, rows = set(), []
        for j in picked:
            if j.url not in seen:
                seen.add(j.url)
                rows.append({"url": j.url, "title": j.title, "status": j.status, "site": j.site})
        return rows

    def has_url(self, url: str) -> bool:
        """Is this link already queued, downloading or downloaded? (Failed and cancelled ones don't count.)"""
        with self.cv:
            return any(j.url == url and j.status not in ("error", "cancelled") for j in self.jobs.values())

    def release_hold(self):
        with self.cv:
            self.hold = False
            self.cv.notify_all()

    def learn(self, site: str, strategy: str | None):
        with self.cv:
            if strategy:
                self.learned[site] = strategy
            else:
                self.learned.pop(site, None)

    def forget(self):
        with self.cv:
            self.learned.clear()

    def get(self, job_id) -> Job | None:
        with self.cv:
            return self.jobs.get(job_id)

    def snapshot(self) -> list[dict]:
        with self.cv:
            jobs = list(self.jobs.values())
            waiting = (jid for jid in self.queue if jid in self.jobs and self.jobs[jid].status == "queued")
            pos = {jid: n for n, jid in enumerate(waiting, 1)}
        return [{**j.snapshot(), "queue_pos": pos.get(j.id)} for j in jobs]

    def idle(self) -> bool:
        with self.cv:
            waiting = any(j.status == "paused" and j.auto_paused for j in self.jobs.values())
            return not self.queue and not self.running and not waiting

    def wait(self, poll=0.3, on_tick=None):
        while not self.idle():
            if on_tick:
                on_tick()
            time.sleep(poll)
        if on_tick:
            on_tick()

    # ---- persistence --------------------------------------------------------
    def _load(self):
        global _ids
        try:
            data = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        self.learned = dict(data.get("learned") or {})
        for rec in data.get("jobs", [])[-self.HISTORY_LIMIT:]:
            try:
                job = Job.from_record(rec)
            except Exception:  # noqa: BLE001 - skip unreadable history rows
                continue
            self.jobs[job.id] = job
        if self.jobs:
            _ids = itertools.count(max(self.jobs) + 1)
        if not self.keep_history:
            for jid in self._finished_ids(failed=True):
                del self.jobs[jid]

    def save(self):
        if not self.state_file:
            return
        with self.cv:
            skip = set() if self.keep_history else set(self._finished_ids(failed=True))
            recs = [j.to_record() for j in self.jobs.values() if j.id not in skip][-self.HISTORY_LIMIT:]
        write_private(self.state_file, json.dumps({"version": 1, "jobs": recs, "learned": self.learned}))

    def _autosave(self):
        last = None
        while True:
            time.sleep(2)
            with self.cv:
                sig = (tuple((j.id, j.status, len(j.files), j.title, j.thumbnail) for j in self.jobs.values()),
                       tuple(sorted(self.learned.items())))
            if sig != last:
                try:
                    self.save()
                    last = sig
                except OSError:
                    pass

    # ---- internals --------------------------------------------------------
    def _next(self) -> int | None:
        """First queued job allowed to start now (download window, update hold, worker limit, polite mode)."""
        if self.hold or len(self.running) >= self.workers:
            return None
        now = time.time()
        busy = {polite_group(self.jobs[r].url) for r in self.running if r in self.jobs}
        for jid in list(self.queue):
            job = self.jobs.get(jid)
            if job is None or job.status != "queued":
                self.queue.remove(jid)
                continue
            if not (self.window_open or job.force):
                continue
            group = polite_group(job.url) if job.opts.polite else None
            if group and (group in busy or now < self.polite_ready.get(group, 0)):
                job.stage = f"polite mode: one {group} download at a time"
                continue
            if job.stage.startswith("polite mode"):
                job.stage = ""
            return jid
        return None

    def _scheduler(self):
        while True:
            with self.cv:
                while (jid := self._next()) is None:
                    self.cv.wait(timeout=2)
                self.queue.remove(jid)
                job = self.jobs[jid]
                job.proxy = self.proxy or ""
                job.status = "running"
                job.started = time.time()
                self.running.add(job.id)
            threading.Thread(target=self._run, args=(job,), daemon=True).start()

    def _run(self, job: Job):
        o = job.opts
        log.info("#%d start %s (mode %s, quality %s, login %s%s)", job.id, job.url, o.mode, o.quality,
                 o.cookies_browser or ("cookies.txt" if o.cookies_file else "none"), f", from {o.referer}" if o.referer else "")
        try:
            run_job(job, self)
        except DownloadCancelled:
            job.status = "cancelled"
        except Exception as e:  # noqa: BLE001 - surface everything to the UI
            job.status = "error"
            job.error = job.error or str(e)
            job.stage = ""
            log.error("#%d failed: %s", job.id, job.error, exc_info=True)
            if self.outdated_hook:
                from .updater import looks_outdated
                if looks_outdated(job.error + " " + " ".join(job.log)):
                    self.outdated_hook(job.id)
        finally:
            if job.cancel_event.is_set() and job.status != "done":
                job.status = "paused" if job.pause_requested else "cancelled"
                job.stage = "paused" if job.pause_requested else ""
            job.finished = time.time()
            job.speed = None
            job.eta = None
            job.proc = None
            group = polite_group(job.url) if job.opts.polite else None
            if group:
                self.polite_ready[group] = job.finished + random.uniform(*POLITE_GAP)
            sizes = [os.path.getsize(f) for f in job.files if os.path.isfile(f)]
            job.size = sum(sizes) if sizes else job.size
            log.info("#%d %s%s%s", job.id, job.status, f" with {job.strategy}" if job.strategy else "",
                     f": {', '.join(job.files)}" if job.status == "done"
                     else f": {job.error.splitlines()[0] if job.error else ''}" if job.status == "error" else "")
            with self.cv:
                self.running.discard(job.id)
                cfile = job.opts.cookies_file
                if cfile and Path(cfile).name.startswith("page-"):
                    in_use = any(
                        j.id != job.id
                        and j.status in ("queued", "downloading", "paused")
                        and j.opts.cookies_file == cfile
                        for j in self.jobs.values()
                    )
                    if not in_use:
                        try:
                            Path(cfile).unlink(missing_ok=True)
                        except OSError:
                            pass
                self.cv.notify_all()


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _strip_url_token(part: str) -> str:
    """Clean markdown wrappers and trailing prose punctuation around a pasted URL."""
    part = part.strip()
    if "](" in part:
        m = re.search(r"\]\(((?:https?|feed|itpc)://\S+|//\S+)$", part, re.I)
        if m:
            part = m.group(1)
    part = part.lstrip("<>\"'(").rstrip("<>\"'")
    while part:
        if part[-1] in ",;!?":
            part = part[:-1]
        elif part[-1] == ")" and part.count(")") > part.count("("):
            part = part[:-1]
        elif part[-1] == "]" and part.count("]") > part.count("["):
            part = part[:-1]
        elif part[-1] == ".":
            part = part[:-1]
        else:
            break
    return part.strip("<>\"'")


def parse_urls(text) -> list[str]:
    """Accept a string or list; one URL per line, '#' comments allowed, de-duplicated."""
    if isinstance(text, str):
        text = text.splitlines()
    seen, out = set(), []
    for line in text:
        for raw_part in str(line).split():
            part = _strip_url_token(raw_part)
            if not part or part.startswith("#"):
                break
            part = re.sub(r"^(?:feed|itpc)://", "https://", part, flags=re.I)
            if part.startswith("//"):
                part = "https:" + part
            if not re.match(r"^[a-z][a-z0-9+.-]*://", part, re.I):
                if "." in part and "/" in part:
                    part = "https://" + part
                else:
                    continue
            host = urllib.parse.urlparse(part).hostname or ""
            if not ("." in host or host == "localhost" or ":" in host):
                continue
            part = unwrap_url(part)
            if re.match(r"^file:", part, re.I):  # a link to a file on this Mac is never a download
                continue
            if part not in seen:
                seen.add(part)
                out.append(part)
    return out


# Pages that just wrap or redirect to another link: host -> query parameters that hold the real URL.
_WRAPPERS = {
    "reddit.com": ("url",),            # reddit.com/media?url=https://i.redd.it/x.jpeg (Reddit's image viewer)
    "out.reddit.com": ("url",),
    "google.com": ("q", "url"),        # google.com/url?q=...
    "l.facebook.com": ("u",),
    "lm.facebook.com": ("u",),
    "l.messenger.com": ("u",),
    "l.instagram.com": ("u",),
    "lm.instagram.com": ("u",),
    "l.threads.net": ("u",),
    "l.threads.com": ("u",),
    "l.wl.co": ("u",),
    "youtube.com": ("q",),             # youtube.com/redirect?q=...
    "steamcommunity.com": ("url",),    # /linkfilter/?url=...
    "away.vk.com": ("to",),
    "slack-redir.net": ("url",),
    "t.umblr.com": ("z",),
    "href.li": (),
    "duckduckgo.com": ("uddg",),       # duckduckgo.com/l/?uddg=...
}
_WRAPPER_PATHS = ("/media", "/url", "/l.php", "/redirect", "/linkfilter", "/away.php", "/away", "/link", "/")
_SOCIAL_MIRRORS = {
    "vxtwitter.com": "x.com",
    "fxtwitter.com": "x.com",
    "fixupx.com": "x.com",
    "twittpr.com": "x.com",
    "xcancel.com": "x.com",
    "nitter.net": "x.com",
    "nitter.poast.org": "x.com",
    "nitter.privacydev.net": "x.com",
    "ddinstagram.com": "instagram.com",
    "kkinstagram.com": "instagram.com",
    "uuinstagram.com": "instagram.com",
    "instagramez.com": "instagram.com",
    "vxtiktok.com": "tiktok.com",
    "tnktok.com": "tiktok.com",
    "tfxktok.com": "tiktok.com",
    "rxddit.com": "reddit.com",
    "vxreddit.com": "reddit.com",
    "fixthreads.net": "threads.net",
    "vxthreads.net": "threads.net",
    "fxbsky.app": "bsky.app",
    "bskx.app": "bsky.app",
    "bsyy.app": "bsky.app",
    "vxbilibili.com": "bilibili.com",
    "fxbilibili.com": "bilibili.com",
}


# Parameters that only tell a site who shared a link, from where and in which campaign.
_TRACKERS = re.compile(
    r"^(utm_\w+|hsa_\w+|(pk|mtm|piwik|matomo)_(campaign|kwd|keyword|source|medium|content|cid|group|placement)|fbclid|gclid|gclsrc|dclid|"
    r"gbraid|wbraid|msclkid|twclid|ttclid|yclid|ysclid|li_fat_id|epik|igsh|igshid|mibextid|mc_[ce]id|mkt_tok|_hsenc|_hsmi|__hs\w+|"
    r"vero_id|vero_conv|oly_enc_id|oly_anon_id|_openstat|wickedid|rb_clickid|srsltid|_ga|_gl|_branch_match_id|_branch_referrer|"
    r"__twitter_impression|ref_src|ref_url|s_cid|ncid|cmpid|spm)$", re.I)
_SITE_TRACKERS = {  # names that mean something else on other sites
    "youtube.com": "si feature pp ab_channel source_ve_path embeds_referring_euri embeds_referring_origin cbrd ucbcb",
    "youtu.be": "si feature pp",
    "x.com": "s t cxt", "twitter.com": "s t cxt",
    "instagram.com": "ig_rid ig_mid",
    "threads.net": "xmt slof", "threads.com": "xmt slof",
    "tiktok.com": "_r _t _d is_from_webapp is_copy_url sender_device sender_web_id web_id share_app_id share_link_id share_item_id "
                  "share_iid sec_uid sec_user_id social_sharing tt_from u_code ug_source ug_btm refer referer_url referer_video_id "
                  "enter_method sharer_language",
    "facebook.com": "rdid share_url __tn__ __xts__[0] __cft__[0] sfnsn paipv eav extid wtsid refsrc fref hc_ref notif_id notif_t ref",
    "reddit.com": "share_id rdt ref ref_source ref_campaign correlation_id $deep_link",
    "spotify.com": "si nd", "soundcloud.com": "si",
    "twitch.tv": "tt_content tt_medium tt_campaign",
    "vimeo.com": "share fl fe",
    "linkedin.com": "trk trackingid lipi rcm",
    "bilibili.com": "spm_id_from from_spmid vd_source share_source share_medium share_plat share_session_id share_tag share_times unique_k",
}
_SITE_TRACKERS = {host: frozenset(names.split()) for host, names in _SITE_TRACKERS.items()}
# A signature covers the whole address: change anything in a link that has one and the server refuses it
_SIGNED = re.compile(r"(^|[-_])(sig|sign|signature|hmac|policy|token|hash|md5|hdnts|hdnea|hdntl|expires?|exp|oh|oe)$|^x-(amz|goog)-", re.I)


def strip_tracking(url: str) -> str:
    """The link without what only tells the site who shared it (?utm_source=, ?fbclid=, YouTube's ?si=, X's ?s=&t= ...).
    Everything else stays exactly as it was written, and signed links aren't touched."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
    except ValueError:
        return url
    if p.scheme.lower() not in ("http", "https"):
        return url
    fragment = "" if re.match(r":~:|utm_|xtor=|at_medium=", p.fragment, re.I) else p.fragment
    parts = p.query.split("&") if p.query else []
    names = [urllib.parse.unquote_plus(x.partition("=")[0]) for x in parts]
    if not any(_SIGNED.search(n) for n in names):
        own = _SITE_TRACKERS.get(re.sub(r"^(www|m|mobile|old|new|music|open|web|vm|vt|clips|player)\.", "", host.lower()), frozenset())
        parts = [x for x, n in zip(parts, names) if not (_TRACKERS.match(n) or n.lower() in own)]
    query = "&".join(parts)
    if query == p.query and fragment == p.fragment:
        return url
    return urllib.parse.urlunsplit(p._replace(query=query, fragment=fragment))


def unwrap_url(url: str) -> str:
    """The link that actually has the media (see _unwrap), without tracking."""
    return strip_tracking(_unwrap(url))


def _unwrap(url: str, _depth: int = 0) -> str:
    """Turn wrapper/redirect/preview/mirror links into the link that actually has the media.

    reddit.com/media?url=https%3A%2F%2Fi.redd.it%2Fabc.jpeg  ->  https://i.redd.it/abc.jpeg
    preview.redd.it/abc.jpg?width=640&s=...                 ->  https://i.redd.it/abc.jpg   (full size)
    pbs.twimg.com/media/abc?format=jpg&name=small           ->  ...&name=orig              (full size)
    fxtwitter.com/user/status/123                           ->  https://x.com/user/status/123
    google.com/url?q=..., l.facebook.com/l.php?u=..., youtube.com/redirect?q=... -> the target
    """
    if _depth > 3:
        return url
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("old.").removeprefix("new.")
    q = urllib.parse.parse_qs(p.query)
    if host == "href.li" and p.query.startswith("http"):
        return _unwrap(urllib.parse.unquote(p.query), _depth + 1)
    if host.endswith(".safelinks.protection.outlook.com"):
        target = (q.get("url") or [""])[0]
        if re.match(r"^https?://", target):
            return _unwrap(target, _depth + 1)
    if host == "youtube.com" and p.path.startswith("/attribution_link"):
        rel = urllib.parse.unquote((q.get("u") or [""])[0])
        if rel.startswith("/"):
            return _unwrap("https://www.youtube.com" + rel, _depth + 1)
        if re.match(r"^https?://", rel):
            return _unwrap(rel, _depth + 1)
    if host.startswith("google.") and p.path.startswith("/amp/s/"):
        amp_target = "https://" + p.path[len("/amp/s/"):]
        if p.query:
            amp_target += "?" + p.query
        return _unwrap(amp_target, _depth + 1)
    mirror_target = next((canon for m, canon in _SOCIAL_MIRRORS.items() if host == m or host.endswith("." + m)), None)
    if mirror_target:
        scheme = p.scheme or "https"
        return _unwrap(urllib.parse.urlunsplit(p._replace(scheme=scheme, netloc=mirror_target)), _depth + 1)
    keys = _WRAPPERS.get(host) or (_WRAPPERS.get("google.com") if host.startswith("google.") else None)
    if keys and (p.path.rstrip("/") + "/").startswith(tuple(w.rstrip("/") + "/" for w in _WRAPPER_PATHS)):
        if host == "reddit.com" and not p.path.startswith("/media"):
            keys = ()
        if host == "youtube.com" and not p.path.startswith("/redirect"):
            keys = ()
        for k in keys:
            target = (q.get(k) or [""])[0]
            if re.match(r"^https?://", target):
                return _unwrap(target, _depth + 1)
    if host == "preview.redd.it" and re.search(r"\.(jpe?g|png|gif|webp)$", p.path, re.I):
        name = p.path.rsplit("/", 1)[-1].split("-v0-")[-1]  # "some-title-v0-abc123.jpeg" -> "abc123.jpeg"
        return f"https://i.redd.it/{name}"
    if host == "pbs.twimg.com" and p.path.startswith("/media/"):
        path = re.sub(r":(orig|large|medium|small|thumb)$", "", p.path, flags=re.I)
        if path != p.path or ("name" in q and q.get("name") != ["orig"]) or (not q and "." in path.rsplit("/", 1)[-1]):
            q["name"] = ["orig"]
            return urllib.parse.urlunsplit(p._replace(path=path, query=urllib.parse.urlencode({k: v[0] for k, v in q.items()})))
    if host == "i.imgur.com" and p.path.lower().endswith(".gifv"):
        return urllib.parse.urlunsplit(p._replace(path=p.path[:-5] + ".mp4"))
    # Strip temporal media fragments (e.g. video.mov#t=0.1) so yt-dlp doesn't misread ".1" as the extension
    if re.match(r"^t=\d", p.fragment or "") and re.search(
        r"\.(mp4|mov|webm|mkv|m4v|m4a|mp3|aac|ogg|opus|flac|wav)$", p.path, re.I
    ):
        return urllib.parse.urlunsplit(p._replace(fragment=""))
    return url


# Hosts (including their CDNs) -> the folder name used for that site, so direct links like
# i.redd.it/x.jpg land next to Reddit videos instead of in a generic folder.
SITE_FOLDERS = {
    "reddit.com": "Reddit", "redd.it": "Reddit", "redditmedia.com": "Reddit", "redditstatic.com": "Reddit",
    "x.com": "Twitter", "twitter.com": "Twitter", "twimg.com": "Twitter", "t.co": "Twitter",
    "youtube.com": "Youtube", "youtu.be": "Youtube", "googlevideo.com": "Youtube", "ytimg.com": "Youtube",
    "instagram.com": "Instagram", "cdninstagram.com": "Instagram", "facebook.com": "Facebook",
    "fbcdn.net": "Facebook", "fb.watch": "Facebook", "threads.com": "Threads", "threads.net": "Threads",
    "l.threads.net": "Threads", "l.threads.com": "Threads",
    "imgur.com": "Imgur", "tiktok.com": "TikTok", "tiktokcdn.com": "TikTok", "vimeo.com": "Vimeo", "vimeocdn.com": "Vimeo",
    "twitch.tv": "Twitch", "flickr.com": "Flickr", "staticflickr.com": "Flickr", "tumblr.com": "Tumblr",
    "pinterest.com": "Pinterest", "pinimg.com": "Pinterest", "discordapp.com": "Discord", "discordapp.net": "Discord",
    "bsky.app": "Bluesky", "bsky.network": "Bluesky", "bsky.social": "Bluesky",
    "dailymotion.com": "DailyMotion", "soundcloud.com": "Soundcloud", "sndcdn.com": "Soundcloud",
    "bandcamp.com": "Bandcamp", "bcbits.com": "Bandcamp",
    "github.com": "GitHub", "githubusercontent.com": "GitHub", "huggingface.co": "HuggingFace",
    "gitlab.com": "GitLab", "codeberg.org": "Codeberg",
    "drive.google.com": "GoogleDrive", "docs.google.com": "GoogleDrive", "googleusercontent.com": "GoogleDrive",
    "dropbox.com": "Dropbox", "dropboxusercontent.com": "Dropbox",
    "mediafire.com": "MediaFire", "mega.nz": "MEGA", "pixeldrain.com": "Pixeldrain", "gofile.io": "Gofile",
    "disk.yandex.com": "YandexDisk", "disk.yandex.ru": "YandexDisk", "yadi.sk": "YandexDisk",
    "onedrive.live.com": "OneDrive", "1drv.ms": "OneDrive",
    "archive.org": "Archive", "wikimedia.org": "Wikimedia", "wikipedia.org": "Wikimedia",
    "bilibili.com": "Bilibili", "b23.tv": "Bilibili", "rumble.com": "Rumble", "kick.com": "Kick",
    "streamable.com": "Streamable", "loom.com": "Loom", "vk.com": "VK", "vkvideo.ru": "VK",
    "patreon.com": "Patreon", "pixiv.net": "Pixiv", "pximg.net": "Pixiv",
    "deviantart.com": "DeviantArt", "wixmp.com": "DeviantArt", "artstation.com": "ArtStation",
    "kemono.su": "Kemono", "kemono.cr": "Kemono", "kemono.party": "Kemono",
    "coomer.su": "Coomer", "coomer.st": "Coomer", "coomer.party": "Coomer",
    "redgifs.com": "RedGifs",
}
_NOT_A_SITE = {"Generic", "HTML5MediaEmbed", "HTML5MediaEmbedIE", "GenericIE"}


def site_folder(url: str, extractor_key: str | None = None) -> str:
    """Folder name for a download: yt-dlp's site name when it has one, else derived from the link's host."""
    if extractor_key and extractor_key not in _NOT_A_SITE:
        return extractor_key.replace("Tab", "")
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    for domain, name in SITE_FOLDERS.items():
        if host == domain or host.endswith("." + domain):
            return name
    if not host or re.fullmatch(r"[\d.]+|.*:.*", host) or "." not in host:  # IP address / localhost
        return host or "Other"
    labels = host.removeprefix("www.").split(".")
    # keep "bbc.co.uk"-style names whole, otherwise the main domain: cdn.kernel.org -> kernel.org
    keep = 3 if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in ("co", "com", "org", "net", "ac", "gov") else 2
    return ".".join(labels[-keep:]) or "Other"


def target_dir(o: "Options", url: str, extractor_key: str | None = None) -> str:
    if o.folders == "none":
        return o.out_dir
    if o.referer and (extractor_key is None or extractor_key in _NOT_A_SITE):
        url = o.referer  # a raw stream from cdn.example.net belongs with the page it played on
    return os.path.join(o.out_dir, sanitize_filename(site_folder(url, extractor_key)))


def _hint_name(o: "Options", url: str) -> str | None:
    """'Page title [ab12cd].%(ext)s' for raw streams whose own name is useless (master.m3u8, index...)."""
    if not o.title:
        return None
    import hashlib
    title = sanitize_filename(o.title).encode()[:150].decode(errors="ignore")  # bytes: macOS allows 255 per name
    # "%" would be read as a template field by yt-dlp
    return f"{title.replace('%', '%%')} [{hashlib.sha1(url.encode()).hexdigest()[:6]}]{_clip_suffix(o)}.%(ext)s"


_OPAQUE_STEM_RE = re.compile(
    r"^(?:download|file|video|media|index|master|playlist|stream|get|blob|play(?:back)?|source|output|untitled|"
    r"(?:4320|2160|1440|1080|720|540|480|360|240)p?|(?:video|stream|clip)[_-]?(?:hd|sd|uhd|fhd|\d{3,4}p?)|"
    r"[a-f0-9]{16,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$",
    re.IGNORECASE,
)


def _is_opaque_stem(stem: str) -> bool:
    """True when a URL's filename says nothing about the title (video.mp4, 1080p.mp4, master, a8f9c0...)."""
    s = (stem or "").strip()
    return not s or bool(_OPAQUE_STEM_RE.match(s))


def batch_names(items: list[tuple[str, str]], hints: dict[str, str] | None = None) -> dict[str, str]:
    """File names for links downloaded together ([(url, "image"|"video"|"audio"|"file")]): the link's own name,
    with an extension when it has none (X: ...?format=jpg), and "name (2).jpg" when two would clash.
    hints: a better name for links whose own name has no extension (Bluesky: .../com.atproto.sync.getBlob?...)
    or for videos/audio whose URL filename is generic (video.mp4, 1080p.mp4, master.mp4)."""
    names, seen = {}, set()
    for url, kind in items:
        u = urllib.parse.urlparse(url)
        tail = u.path.rstrip("/").rsplit("/", 1)[-1]
        base = sanitize_filename(urllib.parse.unquote(tail)) or "file"
        stem, dot, ext = base.rpartition(".")
        if not dot or not re.fullmatch(r"[A-Za-z0-9]{2,5}", ext):
            hint = sanitize_filename((hints or {}).get(url) or "")
            h_stem, h_dot, h_ext = hint.rpartition(".")
            if h_stem and h_dot and re.fullmatch(r"[A-Za-z0-9]{2,5}", h_ext):
                stem, ext = h_stem, h_ext
            else:
                fmt = (urllib.parse.parse_qs(u.query).get("format") or [""])[0].lower()
                fallback = {"video": "mp4", "audio": "mp3", "file": "bin"}.get(kind, "jpg")
                stem = (hint if hint and _is_opaque_stem(base) else base)
                ext = fmt if re.fullmatch(r"[a-z0-9]{2,5}", fmt) else fallback
        elif kind in ("video", "audio") and _is_opaque_stem(stem):
            hint = sanitize_filename((hints or {}).get(url) or "")
            if hint:
                h_stem = hint.rpartition(".")[0] if re.search(r"\.[A-Za-z0-9]{2,5}$", hint) else hint
                if h_stem and not _is_opaque_stem(h_stem):
                    stem = h_stem
        stem = stem.encode()[:120].decode(errors="ignore") or "file"
        name, n = f"{stem}.{ext}", 2
        while name.lower() in seen:
            name, n = f"{stem} ({n}).{ext}", n + 1
        seen.add(name.lower())
        names[url] = name
    return names


def name_pattern(o: "Options") -> str:
    clip = _clip_suffix(o)
    style = getattr(o, "naming", "default") or "default"
    if style == "uploader":
        return f"%(uploader,channel,creator|Unknown).50B - %(title).100B [%(id).64B]{clip}.%(ext)s"
    if style == "date":
        return f"%(upload_date>%Y-%m-%d|undated)s - %(title).110B [%(id).64B]{clip}.%(ext)s"
    if style == "clean":
        return f"%(title).150B{clip}.%(ext)s"
    return f"%(title).120B [%(id).64B]{clip}.%(ext)s"


def _cap_filename(name: str, max_bytes: int = 230) -> str:
    """Keep a single path component safely under macOS/POSIX 255-byte filename limits."""
    raw = name.encode("utf-8", errors="ignore")
    if len(raw) <= max_bytes:
        return name
    stem, dot, ext = name.rpartition(".")
    if dot and len(ext) <= 10:
        suffix = "." + ext
        budget = max(16, max_bytes - len(suffix.encode("utf-8")))
        return stem.encode("utf-8", errors="ignore")[:budget].decode("utf-8", errors="ignore").rstrip() + suffix
    return raw[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def _sec(t: str) -> float | None:
    t = (t or "").strip()
    if not t:
        return None
    parts = [float(x) for x in t.split(":")]
    if len(parts) > 3 or any(p < 0 for p in parts):
        raise ValueError(f"bad time {t!r}")
    return sum(p * 60 ** i for i, p in enumerate(reversed(parts)))


def parse_clip(spec: str) -> tuple[str, str] | None:
    """'1:20-2:45' -> ('80', '165');  '90-' -> ('90', 'inf');  '' -> None."""
    spec = (spec or "").replace(" ", "").replace("–", "-")
    if not spec:
        return None
    a, _, b = spec.partition("-")
    start, end = _sec(a) or 0, _sec(b)
    if end is not None and end <= start:
        raise ValueError("the clip must end after it starts")
    return (f"{start:g}", "inf" if end is None else f"{end:g}")


def _fmt_time(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _clip_suffix(o: "Options") -> str:
    try:
        c = parse_clip(o.clip)
    except ValueError:
        return ""
    return f" (clip {_fmt_time(float(c[0]))}-{'end' if c[1] == 'inf' else _fmt_time(float(c[1]))})" if c else ""


def _sub_langs(spec: str) -> str:
    """'en, es' -> 'en.*,es.*' ; 'all' -> every language except live chat."""
    spec = (spec or "").replace(" ", "")
    if spec.lower() == "all":
        return "all,-live_chat"
    return ",".join(f"{l}.*" if "*" not in l and "-" not in l else l for l in spec.split(",") if l)


# Links to a whole account / feed, where gallery-dl (all posts: photos + videos) beats yt-dlp.
_PROFILE_PATTERNS = [
    (r"(^|\.)instagram\.com$", r"^/(?!p/|reel/|reels/|tv/|stories/|explore/)[^/]+/?(tagged/|reels/|saved/)?$"),
    (r"(^|\.)instagram\.com$", r"^/stories/"),
    (r"(^|\.)reddit\.com$", r"^/(r|u|user)/[^/]+/?((hot|new|top|rising|controversial|submitted|gilded)/?)?$"),
    (r"(^|\.)(x|twitter)\.com$", r"^/(?!i/|home|search|explore|settings|messages|notifications)[^/]+/?(media|likes|with_replies|highlights)?/?$"),
    (r"^bsky\.app$", r"^/profile/[^/]+/?(media|likes)?/?$"),
    (r"(^|\.)tiktok\.com$", r"^/@[^/]+/photo/\d+"),
    (r"(^|\.)facebook\.com$", r"^/(media/set|[^/]+/photos|photo/?$)"),
    (r"^gofile\.io$", r"^/d/[\w-]+"),
    (r"^pixeldrain\.com$", r"^/(l|d)/[\w-]+"),
    (r"^catbox\.moe$", r"^/c/[\w-]+"),
    (r"(^|\.)(bunkr\.[a-z]+|cyberdrop\.[a-z]+|cyberfile\.[a-z]+|saint2\.[a-z]+)$", r"^/(a|album)/"),
    (r"(^|\.)patreon\.com$", r"^/([^/]+/(posts|collections)|collection/)"),
    (r"(^|\.)(tumblr\.com|pinterest\.[a-z.]+|deviantart\.com|flickr\.com|artstation\.com|pixiv\.net|behance\.net|"
     r"imgur\.com|danbooru\.donmai\.us|gelbooru\.com|furaffinity\.net|newgrounds\.com|kemono\.(su|party|cr)|"
     r"coomer\.(su|party|st)|redgifs\.com|vsco\.co|mastodon\.social|weibo\.com|fanbox\.cc|fantia\.jp|"
     r"subscribestar\.(com|adult)|misskey\.io|nijie\.info|sankakucomplex\.com|rule34\.xxx|e621\.net|e926\.net|"
     r"paheal\.net|safebooru\.org|yande\.re|konachan\.(com|net)|zerochan\.net)$", r""),
]


def prefers_gallery(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    for prefix in ("www.", "old.", "new.", "sh.", "np.", "mobile.", "m."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    path = p.path or "/"
    return any(re.search(h, host) and re.search(pth, path) for h, pth in _PROFILE_PATTERNS)


# Playlists and channels that yt-dlp (not gallery-dl) expands into many videos.
_COLLECTION_PATTERNS = [
    (r"(^|\.)youtube\.com$", r"^/(playlist|(@[^/]+|(channel|c|user)/[^/]+)(/(featured|videos|shorts|streams|playlists|releases|podcasts))?)/?$"),
    (r"(^|\.)tiktok\.com$", r"^/@[^/]+/?$"),
    (r"(^|\.)vimeo\.com$", r"^/((showcase|album)/\d+|channels/[^/]+)/?$"),
    (r"(^|\.)soundcloud\.com$", r"^/[^/]+/sets/[^/]+/?$"),
]
# A link ending like this is one file, even on a gallery site (i.imgur.com/abc.jpg).
_ONE_FILE_EXTS = DIRECT_EXTS | {"mp4", "webm", "mov", "m4v", "mkv", "avi", "flv", "ts", "gifv", "m3u8", "mpd"}


def is_collection(url: str) -> bool:
    """Does this link lead to many things (a subreddit, profile, channel, playlist or gallery)? Those are the
    ones Grab lets you pick from. Every entry point (the app, the bookmarklet, the extension) asks here."""
    url = unwrap_url(url)
    if _ext(url) in _ONE_FILE_EXTS:
        return False
    if prefers_gallery(url):
        return True
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    if re.search(r"(^|\.)(youtube\.com|youtu\.be)$", host) and "list" in urllib.parse.parse_qs(p.query):
        return True
    return any(re.search(h, host) and re.search(pth, p.path or "/") for h, pth in _COLLECTION_PATTERNS)


# Sites that watch for automated activity on logged-in accounts. Polite mode = one download at a
# time per site, a random gap between downloads, and pauses between requests.
POLITE_SITES = {
    "instagram.com": "Instagram", "cdninstagram.com": "Instagram", "x.com": "X", "twitter.com": "X", "twimg.com": "X",
    "tiktok.com": "TikTok", "tiktokcdn.com": "TikTok", "facebook.com": "Facebook", "fb.watch": "Facebook",
    "reddit.com": "Reddit", "redd.it": "Reddit", "threads.net": "Threads", "threads.com": "Threads",
}
POLITE_GAP = (4.0, 12.0)  # seconds between two downloads from the same site


def polite_group(url: str) -> str | None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return next((name for dom, name in POLITE_SITES.items() if host == dom or host.endswith("." + dom)), None)


def friendly_name(url: str) -> str:
    """Short name for a link: '@nasa (Instagram)', 'r/pics', '@NASA (YouTube)'..."""
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("old.").removeprefix("m.")
    parts = [x for x in p.path.split("/") if x]
    site = site_folder(url)
    if "reddit.com" in host and len(parts) >= 2 and parts[0] in ("r", "u", "user"):
        return f"{'r' if parts[0] == 'r' else 'u'}/{parts[1]}"
    if host == "bsky.app" and len(parts) >= 2:
        return f"@{parts[1]} (Bluesky)"
    if parts and parts[0].startswith("@"):
        return f"{parts[0]} ({'YouTube' if site == 'Youtube' else site})"
    if host.endswith("instagram.com") and parts and parts[0] in ("p", "reel", "reels", "tv"):
        return "Instagram post"
    if host.endswith(("instagram.com", "x.com", "twitter.com", "tiktok.com", "threads.net", "threads.com")) and parts:
        return f"@{parts[0].lstrip('@')} ({site})"
    if site == "Youtube":
        q = urllib.parse.parse_qs(p.query)
        if "list" in q:
            return f"YouTube playlist {q['list'][0][:12]}"
        if len(parts) >= 2 and parts[0] in ("channel", "c", "user"):
            return f"{parts[1]} (YouTube)"
    return f"{parts[-1]} ({site})" if parts else site


def _ext(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    return path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""


def _archive_path(out_dir: str) -> Path:
    return Path(out_dir) / ".grab-archive.txt"


def _in_archive(out_dir: str, archive_id: str) -> bool:
    p = _archive_path(out_dir)
    if not archive_id or not p.is_file():
        return False
    try:
        return archive_id in p.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return False


def _record_archive(out_dir: str, archive_id: str) -> None:
    if not archive_id:
        return
    p = _archive_path(out_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not _in_archive(out_dir, archive_id):
        with p.open("a", encoding="utf-8") as f:
            f.write(archive_id + "\n")


def _write_temp_cookies(cookies_text: str, prefix: str = "sniff-") -> str | None:
    """Write Netscape cookie-jar text to a private 0o600 temp file inside logins/."""
    if not cookies_text:
        return None
    d = state_dir() / "logins"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".txt", dir=d)
    os.close(fd)
    os.chmod(path, 0o600)
    Path(path).write_text(cookies_text, encoding="utf-8")
    return path


def _download_item(
    job: Job,
    mgr: Manager | None,
    item: ExtractedItem,
    res: ExtractionResult,
    cookie_file: str | None,
) -> None:
    """Download a single ExtractedItem via yt-dlp (including inline DASH MPD) or direct HTTP."""
    o = job.opts
    if item.archive_id and o.archive and not o.clip and _in_archive(o.out_dir, item.archive_id):
        job.status = "skipped"
        job.stage = "already downloaded"
        job.progress = 100.0
        return

    hdrs = dict(item.headers or {})
    hdrs.setdefault("Referer", o.referer or job.url)
    title_ov = item.title or res.title or o.title or ""
    if item.archive_id.startswith("threads "):
        id_ov = item.archive_id.split(" ", 1)[1]
    else:
        id_ov = hashlib.sha1((item.url or job.url).encode()).hexdigest()[:8]

    scope = item.url or job.url  # tokens captured with this file belong to its host and no other
    before_files = list(job.files)
    site_key_ov = res.site or None
    custom_arch = bool(item.archive_id)

    if item.dash_xml:
        with tempfile.TemporaryDirectory(prefix="grab-mpd-") as tmpdir:
            mpd_path = Path(tmpdir) / "manifest.mpd"
            try:
                # yt-dlp reads this copy through file://, so first make sure it points at the web only
                mpd_path.write_text(safe_manifest(item.dash_xml, scope if scope.startswith("http") else job.url, "dash"),
                                    encoding="utf-8")
                run_ytdlp(
                    job, mgr,
                    target_url=mpd_path.as_uri(),
                    out_site_key=site_key_ov,
                    extra_cookie_file=cookie_file,
                    extra_headers=hdrs,
                    scope_url=scope,
                    title_override=title_ov,
                    id_override=id_ov,
                    allow_file_urls=True,
                    disable_archive=custom_arch,
                )
            except DownloadCancelled:
                raise
            except Exception as dash_err:  # noqa: BLE001
                if not item.fallback_url:
                    raise
                job.note(f"[grab] DASH manifest failed ({_clean_err(dash_err)}), trying progressive video")
                job.files = list(before_files)
                job.progress = None
                run_ytdlp(
                    job, mgr,
                    target_url=item.fallback_url,
                    out_site_key=site_key_ov,
                    extra_cookie_file=cookie_file,
                    extra_headers=hdrs,
                    scope_url=scope,
                    title_override=title_ov,
                    id_override=id_ov,
                    disable_archive=custom_arch,
                )
    elif item.kind in ("stream", "video", "audio"):
        try:
            run_ytdlp(
                job, mgr,
                target_url=item.url,
                out_site_key=site_key_ov,
                extra_cookie_file=cookie_file,
                extra_headers=hdrs,
                scope_url=scope,
                title_override=title_ov,
                id_override=id_ov,
                disable_archive=custom_arch,
            )
        except DownloadCancelled:
            raise
        except Exception as yt_item_err:  # noqa: BLE001
            if item.fallback_url and item.fallback_url != item.url:
                job.note(f"[grab] primary media failed ({_clean_err(yt_item_err)}), trying fallback source")
                job.files = list(before_files)
                job.progress = None
                try:
                    run_ytdlp(
                        job, mgr,
                        target_url=item.fallback_url,
                        out_site_key=site_key_ov,
                        extra_cookie_file=cookie_file,
                        extra_headers=hdrs,
                        scope_url=scope,
                        title_override=title_ov,
                        id_override=id_ov,
                        disable_archive=custom_arch,
                    )
                    if item.archive_id and o.archive and not o.clip and job.status == "done":
                        _record_archive(o.out_dir, item.archive_id)
                    return
                except DownloadCancelled:
                    raise
                except Exception as fb_err:  # noqa: BLE001
                    job.note(f"[grab] fallback yt-dlp failed ({_clean_err(fb_err)})")
            if item.kind == "stream" or o.clip or (o.mode == "audio" and item.kind != "audio") or classify(str(yt_item_err)) == "gone":
                raise
            job.note(f"[grab] yt-dlp couldn't fetch media ({_clean_err(yt_item_err)}) -> direct download")
            job.files = list(before_files)
            job.progress = None
            run_direct(
                job, mgr,
                target_url=item.url,
                extra_cookie_file=cookie_file,
                extra_headers=hdrs,
                dest_site=site_key_ov,
                title_override=title_ov,
                fallback_url=item.fallback_url,
            )
            _refuse_pictures(job)
    else:
        run_direct(
            job, mgr,
            target_url=item.url,
            extra_cookie_file=cookie_file,
            extra_headers=hdrs,
            dest_site=site_key_ov,
            title_override=title_ov,
            fallback_url=item.fallback_url,
        )

    if item.archive_id and o.archive and not o.clip and job.status == "done":
        _record_archive(o.out_dir, item.archive_id)


def _refuse_pictures(job: Job):
    """After a video's link was downloaded as a plain file: if a picture came (its thumbnail), that isn't the video."""
    for f in list(job.files):
        path = Path(f)
        if path.is_file():
            with path.open("rb") as fh:
                kind = sniff_image_ext(fh.read(64))
            if kind and kind != "gif":
                if job.status != "skipped":   # (never one that was there before)
                    path.unlink()
                job.files.remove(f)
                raise RuntimeError(THUMB_ONLY + _tip(THUMB_ONLY))


_PICTURE_LINK = re.compile(r"([^/]+)\.(?:jpe?g|png|gif|webp|avif|bmp|tiff?|heic)$", re.I)
_MEDIA_LINK = re.compile(r"([^/]+)\.(?:mp4|m4v|webm|mov|mkv|avi|flv|mp3|m4a|flac|ogg|opus|wav)$", re.I)


def is_file_link(url: str) -> bool:
    """Does this link name one picture, video or sound file (.../abc.jpeg)?"""
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    return bool(_PICTURE_LINK.search(path) or _MEDIA_LINK.search(path))


def _only_the_linked(url: str, items: list) -> list:
    """The link was for one file, but the site showed a page instead (the file was deleted, needs a login...). Of what is
    on that page only that very file counts, never the avatars, icons and other posts around it."""
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    if _MEDIA_LINK.search(path):   # (a player page serves the video under any name)
        return [it for it in items if it.kind != "image"]
    if not (m := _PICTURE_LINK.search(path)):
        return items
    want = m[1].lower()

    def same(it):
        name = urllib.parse.unquote(urllib.parse.urlparse(it.url).path).rsplit("/", 1)[-1].lower().rsplit(".", 1)[0]
        return name == want or (min(len(name), len(want)) >= 5 and (name in want or want in name))
    if found := [it for it in items if same(it)]:
        return found
    # an image host's page with just that picture, under another name
    home = lambda u: ".".join(site_key(u).split(".")[-2:])  # noqa: E731
    return items if len(items) == 1 and home(items[0].url) == home(url) and not polite_group(url) else []


def _download_extracted(job: Job, mgr: Manager | None, res: ExtractionResult) -> None:
    """Download single items, Threads carousels, or multi-file pages from ExtractionResult."""
    o = job.opts
    if res.site:
        job.site = res.site
    if res.title and not job.title:
        job.title = res.title

    items = list(res.items)
    if res.site != "Threads" and is_file_link(job.url):
        items = _only_the_linked(job.url, items)
        if not items:
            raise RuntimeError("This link is for one file, but the site only showed a page without it, so nothing was saved. "
                               "The file was probably deleted, or it is private.")
    if res.site != "Threads" and len(items) > 1:
        items = _pick(items, o.items or (f"1-{o.scan}" if o.scan else ""))
        if not items:
            raise RuntimeError("No items matched your selection range")

    if len(items) > 1 and res.site != "Threads" and mgr is not None:
        sub = o.subfolder or sanitize_filename(res.title or site_folder(job.url))
        page_cookie = _write_temp_cookies(res.cookies_text, prefix=f"page-{job.id}-") if (res.cookies_text and not o.cookies_file) else None
        urls = [it.url for it in items]
        child_opts = dataclasses.replace(
            o,
            items="",
            subfolder=sub,
            deep_extract=False,   # these are the files themselves: no browser for each of them
            referer=o.referer or job.url,
            cookies_file=page_cookie or o.cookies_file,
            headers=child_headers(o.headers, job.url, urls),
        )
        titles = {it.url: it.title for it in items if it.title}
        kids = mgr.add(urls, child_opts, parent=job.id, front=True, titles=titles)
        for k, it in zip(kids, items):
            k.title = it.title or k.title
        job.children = len(kids)
        job.stage = f"page · {len(kids)} files"
        job.progress = 100.0
        job.status = "done"
        return

    tmp_cookie = _write_temp_cookies(res.cookies_text)
    try:
        all_files: list[str] = []
        skipped_all = True
        for idx, item in enumerate(items, 1):
            if len(items) > 1:
                job.stage = f"item {idx}/{len(items)}"
            job.files = []
            _download_item(job, mgr, item, res, tmp_cookie)
            if job.status != "skipped":
                skipped_all = False
            for f in job.files:
                if f not in all_files:
                    all_files.append(f)
        job.files = all_files
        if res.title:
            job.title = res.title
        job.status = "skipped" if skipped_all else "done"
        job.stage = "already downloaded" if job.status == "skipped" else ""
        job.progress = 100.0
        _image_thumb(job)
    finally:
        if tmp_cookie:
            Path(tmp_cookie).unlink(missing_ok=True)


def run_job(job: Job, mgr: Manager):
    o = job.opts
    Path(o.out_dir).mkdir(parents=True, exist_ok=True)
    parse_clip(o.clip)  # a bad time range fails right away with a clear message
    real = unwrap_url(job.url)  # also covers retries of links added before unwrapping existed
    if real != job.url:
        job.note(f"[grab] cleaned link: {job.url} -> {real}")
        job.url, job.site = real, site_key(real)
    unranged = strip_byte_range(job.url)
    if unranged != job.url:
        job.note(f"[grab] stripped CDN byte-range query -> {unranged}")
        job.url = unranged

    if o.deep_extract and is_file_link(job.url) and o.mode in ("auto", "images", "video") and not o.clip:
        try:   # the file itself first: some sites show a browser a page around it instead
            run_direct(job, mgr)
            if o.mode == "video" or is_video_link(job.url):
                _refuse_pictures(job)
            return
        except DownloadCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            job.note(f"[grab] the file itself: {_clean_err(e)} -> opening it in a browser")
            job.files, job.progress = [], None
    if o.deep_extract:
        job.tool = "grab"
        job.stage = "deep browser extraction"
        with login_for(o) as (cookie_file, _b):
            res = extract_media(
                job.url, mode=o.mode, cookie_file=cookie_file, referer=o.referer,
                cancel_event=job.cancel_event, note=job.note,
                proxy=_proxy_for(job), force_browser=True, upgrade_images=o.upgrade_images,
                user_agent=_browser_name(o),
            )
        if res.drm and not res.items:
            raise RuntimeError(f"{res.drm} — Grab can't download DRM-protected streams.")
        if res.items:
            job.strategy = "browser extract"
            return _download_extracted(job, mgr, res)
        why = res.error or "No downloadable media found in browser extraction"
        raise RuntimeError(why + (_tip(why) if res.error else ""))

    if o.mode == "direct" or (o.mode == "auto" and _ext(job.url) in DIRECT_EXTS):
        return run_direct(job, mgr)
    if is_threads_url(job.url) and o.mode != "images":
        job.tool = "grab"
        job.stage = "extracting Threads post"
        with login_for(o) as (cookie_file, _b):
            res = extract_media(
                job.url, mode=o.mode, cookie_file=cookie_file, referer=o.referer,
                cancel_event=job.cancel_event, note=job.note,
                proxy=_proxy_for(job), upgrade_images=o.upgrade_images, user_agent=_browser_name(o),
            )
        if res.items:
            return _download_extracted(job, mgr, res)
        if res.drm:
            raise RuntimeError(f"{res.drm} — Grab can't download DRM-protected streams.")
        login_hint = (
            "\nTip: if this Threads post is private or rate-limited, choose your browser under 'Logged-in cookies' (or share logins from the extension)."
            if not cookie_file else ""
        )
        raise RuntimeError((res.error or "Threads: no downloadable media found at this post") + login_hint)

    if o.mode == "images":
        try:
            return run_gallery_smart(job)
        except DownloadCancelled:
            raise
        except Exception as img_err:  # noqa: BLE001
            err_s = str(img_err)
            if job.cancel_event.is_set() or classify(err_s) in ("gone", "login", "bot"):
                raise
            job.note(f"gallery-dl: {err_s} -> trying page image extraction")
            job.files, job.progress = [], None
            job.stage = "extracting page images"
            with login_for(o) as (cookie_file, _b):
                res = extract_media(
                    job.url, mode="images", cookie_file=cookie_file, referer=o.referer,
                    cancel_event=job.cancel_event, note=job.note,
                    proxy=_proxy_for(job), upgrade_images=o.upgrade_images, user_agent=_browser_name(o),
                )
            if res.items:
                return _download_extracted(job, mgr, res)
            err_s = res.error if res.captcha else err_s
            raise RuntimeError(err_s + _tip(err_s)) from None
    if o.mode == "auto" and prefers_gallery(job.url):
        # whole profiles / subreddits / boards: gallery-dl gets every post's photos AND videos
        try:
            return run_gallery_smart(job)
        except DownloadCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            if job.cancel_event.is_set() or classify(str(e)) == "gone":
                raise
            gdl_first = str(e)
            job.note(f"gallery-dl: {gdl_first} -> trying yt-dlp")
            job.files, job.progress = [], None
            try:
                return run_ytdlp_smart(job, mgr)
            except DownloadCancelled:
                raise
            except Exception as e2:  # noqa: BLE001
                yt_second = _clean_err(e2)
                if job.cancel_event.is_set() or classify(yt_second) == "gone":
                    raise RuntimeError(yt_second + _tip(yt_second)) from None
                job.note(f"yt-dlp: {yt_second} -> trying page extraction")
                job.files, job.progress = [], None
                with login_for(o) as (cookie_file, _b):
                    res = extract_media(
                        job.url, mode=o.mode, cookie_file=cookie_file, referer=o.referer,
                        cancel_event=job.cancel_event, note=job.note,
                        proxy=_proxy_for(job), upgrade_images=o.upgrade_images, user_agent=_browser_name(o),
                    )
                if res.drm and not res.items:
                    raise RuntimeError(f"{res.drm} — Grab can't download DRM-protected streams.") from None
                if res.items:
                    return _download_extracted(job, mgr, res)
                if res.captcha or res.thumb_only:
                    raise RuntimeError(res.error + _tip(res.error)) from None
                raise RuntimeError(f"gallery-dl: {gdl_first}\nyt-dlp: {yt_second}" + _tip(gdl_first + " " + yt_second)) from None

    try:
        return run_ytdlp_smart(job, mgr)
    except DownloadCancelled:
        raise
    except Exception as e:  # noqa: BLE001
        yt_err = _clean_err(e)
        if job.cancel_event.is_set() or classify(yt_err) in ("gone", "bot"):
            raise RuntimeError(yt_err + _tip(yt_err)) from None
        if not o.smart and (o.mode in ("video", "audio") or o.clip) and classify(yt_err) != "novideo":
            raise RuntimeError(yt_err + _tip(yt_err)) from None
        job.note(f"yt-dlp: {yt_err}")
        if "video's thumbnail" in yt_err and "." + _ext(job.url) in _VIDEO_COMPAT_EXTS:
            raise RuntimeError(yt_err + _tip(yt_err)) from None  # the file itself is a picture: gallery-dl would just save it

    # yt-dlp found no video -> image/gallery post?
    gdl_err = ""
    if GALLERY_DL and o.mode not in ("video", "audio") and not o.clip:
        job.progress = None
        try:
            return run_gallery_smart(job)
        except DownloadCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            gdl_err = str(e)
            job.note(f"gallery-dl: {gdl_err}")

    # Direct raw file (when not restricted to video/audio/clip slicing).
    if o.mode not in ("video", "audio") and not o.clip:
        ctype = _content_type(job.url, o)
        if ctype and "html" not in ctype and not (ctype.startswith("image/") and is_video_link(job.url)):
            return run_direct(job, mgr)

    # Universal HTML / JS / iframe / headless Chromium CDP extraction fallback.
    job.progress = None
    job.stage = "extracting page media"
    with login_for(o) as (cookie_file, _b):
        res = extract_media(
            job.url, mode=o.mode, cookie_file=cookie_file, referer=o.referer,
            cancel_event=job.cancel_event, note=job.note,
            proxy=_proxy_for(job), upgrade_images=o.upgrade_images, user_agent=_browser_name(o),
        )
    if res.is_direct_content:
        if (o.mode == "video" or is_video_link(job.url)) and all(it.kind == "image" for it in res.items):
            raise RuntimeError(THUMB_ONLY + _tip(THUMB_ONLY))
        if not o.smart and (o.mode in ("video", "audio") or o.clip):
            raise RuntimeError(yt_err + _tip(yt_err)) from None
        if not o.clip and o.mode != "audio":
            tmp_c = _write_temp_cookies(res.cookies_text)
            try:
                return run_direct(job, mgr, target_url=res.url, extra_cookie_file=tmp_c)
            finally:
                if tmp_c:
                    Path(tmp_c).unlink(missing_ok=True)
    if res.drm and not res.items:
        raise RuntimeError(f"{res.drm} — Grab can't download DRM-protected streams.")
    if res.items and not (o.clip and all(it.kind in ("file", "image") for it in res.items)):
        return _download_extracted(job, mgr, res)

    if res.captcha or res.thumb_only:
        raise RuntimeError(res.error + _tip(res.error))
    lines = [f"yt-dlp: {yt_err}"] + ([f"gallery-dl: {gdl_err}"] if gdl_err else [])
    raise RuntimeError("\n".join(lines) + _tip(yt_err + " " + gdl_err))


# ---------------------------------------------------------------------------
# Smart fallback: when a download fails, look at *why* and retry with a strategy that fixes that
# kind of failure. What worked is remembered per site and tried first next time.
# ---------------------------------------------------------------------------

def classify(msg: str) -> str:
    m = msg.lower()
    if "captcha" in m or "verify you are human" in m:
        return "captcha"
    if "not a bot" in m:  # YouTube's bot check: another player often gets past it, else a login does
        return "bot"
    if any(k in m for k in ("sign in", "login", "log in", "authenticat", "cookies", "private video", "members-only",
                            "age-restricted", "confirm your age", "inappropriate for some users")):
        return "login"
    if any(k in m for k in ("its thumbnail", "video's thumbnail", "unsupported url", "no video", "no media", "there's no video", "no downloadable")):
        return "novideo"
    if any(k in m for k in ("requested format", "format is not available", "ffmpeg", "postprocessing", "merging",
                            "conversion failed", "invalid data found")):
        return "format"
    if "404" in m or ("not found" in m and "format" not in m) or "does not exist" in m:
        return "gone"
    if any(k in m for k in ("429", "too many requests", "403", "forbidden", "timed out", "timeout", "connection reset",
                            "connection aborted", "remote end closed", "incompleteread", "incomplete read", "fragment",
                            "unable to download video data", "http error 5", "ssl", "temporary failure",
                            "giving up after", "broken pipe", "content too short", "did not get any data", "network")):
        return "network"
    return "other"


def _tip(msg: str) -> str:
    kind, m = classify(msg), msg.lower()
    if "[instagram]" in m and any(k in m for k in ("not found", "not be found", "login", "redirect", "401", "403")):
        return "\nTip: Instagram only shows profiles to logged-in users - choose your browser under 'Logged-in cookies' (you must be logged in to Instagram there)."
    if ("[reddit]" in m and "blocked" in m) or ("[twitter]" in m and ("unavailable" in m or "authoriz" in m or "login" in m)):
        return "\nTip: this site blocks logged-out downloads from your network - choose your browser under 'Logged-in cookies' (you must be logged in to the site there)."
    if kind == "captcha":
        return ("\nTip: open the page in your browser and solve the check there, then press Grab's button on that page (with "
                "'Share my logins with Grab' on, so the site knows it's you).")
    if "its thumbnail" in m or "video's thumbnail" in m:
        return ("\nTip: open the page in your browser, play the video, then press Grab's button there. If it's the picture you "
                "want, choose 'Images'.")
    if kind == "login":
        return "\nTip: this needs you logged in - pick your browser under 'Logged-in cookies' (CLI: -c chrome)."
    if kind == "gone":
        return "\nTip: the page wasn't found (404) - check that the link is complete and still online."
    if "429" in m or "too many requests" in m:
        return "\nTip: the site is rate-limiting you - lower 'Downloads at the same time' and retry in a few minutes."
    if kind == "network":
        return "\nTip: every download strategy hit network errors - check your connection or VPN, then press Retry."
    if re.search(r"\.(jpe?g|png|gif|webp|avif)\b", m):
        return ("\nTip: this looks like an image link. Try the 'Images' or 'Direct file' preset, "
                "or open the image on its own and copy its address.")
    if kind == "novideo" or "unsupported url" in m:
        return ("\nTip: if the video plays in your browser, open DevTools > Network, filter 'm3u8' or 'mpd' or 'mp4', "
                "copy that request URL and add it with this page as Referer (CLI: -r PAGE_URL). "
                "DRM-protected services (Netflix, Prime, Disney+...) can't be downloaded.")
    return ""


def _is_youtube(url: str) -> bool:
    host = urllib.parse.urlparse(url).hostname or ""
    return host.endswith("youtube.com") or host.endswith("youtu.be")


def site_key(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return "youtube.com" if host.endswith("youtu.be") else host.removeprefix("www.").removeprefix("m.")


def _use_aria2(p: dict, conns: int):
    p["external_downloader"] = {"http": ARIA2C}
    p["external_downloader_args"] = {"aria2c": [f"-x{conns}", f"-s{conns}", "-k1M", "--summary-interval=0",
                                                "--console-log-level=error", "--quiet=true"]}
    p.pop("http_chunk_size", None)


def _use_native(p: dict):
    p.pop("external_downloader", None)
    p.pop("external_downloader_args", None)
    p["http_chunk_size"] = 10 * 1024 * 1024


def _use_impersonate(p: dict):
    from yt_dlp.networking.impersonate import ImpersonateTarget
    p["impersonate"] = ImpersonateTarget.from_str("chrome")


def _use_safari_impersonate(p: dict):
    from yt_dlp.networking.impersonate import ImpersonateTarget
    p["impersonate"] = ImpersonateTarget.from_str("safari")


def _use_ffmpeg_hls(p: dict):
    if FFMPEG:
        p["hls_prefer_native"] = False
        p["external_downloader"] = {"m3u8": FFMPEG, "m3u8_native": FFMPEG, "dash": FFMPEG}


# name -> (label shown in the UI, how it changes the yt-dlp options)
STRATEGIES = {
    "gentle": ("fewer connections", lambda p: p.update(
        concurrent_fragment_downloads=2, http_chunk_size=2 * 1024 * 1024, retries=20, fragment_retries=20,
        sleep_interval_requests=0.75, socket_timeout=60)),
    "client": ("another YouTube player", lambda p: p.update(
        extractor_args={"youtube": {"player_client": ["tv", "web_safari", "mweb"]}})),
    "impersonate": ("browser TLS", _use_impersonate),
    "safari": ("Safari TLS", _use_safari_impersonate),
    "ipv4": ("IPv4 only", lambda p: p.update(source_address="0.0.0.0")),
    "ffmpeg_hls": ("ffmpeg stream downloader", _use_ffmpeg_hls),
    "aria2": ("aria2c multi-connection", lambda p: (_use_aria2(p, 4), p.update(continuedl=False))),
    "native": ("built-in downloader", lambda p: (_use_native(p), p.update(continuedl=False))),
    "simple": ("simpler format", lambda p: p.update(
        format="b/bv*+ba/best", format_sort=[], continuedl=False)),
}


def ladder(kind: str, job: Job, tried: list[str]) -> list[str]:
    """Strategies worth trying for this kind of error, in order."""
    o = job.opts
    switch_dl = "native" if (o.aria2_streams and ARIA2C) else ("aria2" if ARIA2C else None)
    yt = "client" if _is_youtube(job.url) else None
    is_stream_url = _ext(job.url) in ("m3u8", "mpd") or "m3u8" in job.url.lower() or "mpd" in job.url.lower()
    ff_hls = "ffmpeg_hls" if (FFMPEG and is_stream_url) else None
    order = {
        "network": ["gentle", yt, "impersonate", "ipv4", ff_hls, switch_dl, "safari", "simple"],
        "captcha": ["impersonate"],  # some checks only look at how the program connects; the rest is for you to solve
        "bot": [],  # other YouTube players only offer 360p without a login; the fix is a browser login
        "format": ["simple", yt, ff_hls, "impersonate"],
        "other": ["gentle", yt, "impersonate", ff_hls, "ipv4"],
    }.get(kind, [])
    if split_headers(o.headers)[1]:  # tokens only travel through yt-dlp's own, host-scoped requests
        order = [s for s in order if s not in ("aria2", "ffmpeg_hls", "impersonate", "safari")]
    return [s for s in order if s and s not in tried]


class _CoverPP(EmbedThumbnailPP):
    """Puts the thumbnail in the video as its cover. Where that can't be done (WebM, AVI...) the video is still fine:
    only the loose picture goes, instead of the download counting as failed and starting over."""

    def run(self, info):
        def pictures():
            return {t["filepath"] for t in info.get("thumbnails") or [] if t.get("filepath")}
        converted = {f for f in (str(Path(p).with_suffix(".png")) for p in pictures()) if not os.path.exists(f)}
        try:
            return super().run(info)
        except (PostProcessingError, OSError) as e:
            self.to_screen(f"No cover in this file: {e}")
            loose = (pictures() | converted) - {info.get("filepath")}
            self._delete_downloaded_files(*(f for f in loose if os.path.isfile(f)), info=info)
            return [], info


def run_ytdlp_smart(job: Job, mgr: Manager):
    o, site = job.opts, site_key(job.url)
    start = mgr.learned.get(site) if o.smart else None
    start = start if start in STRATEGIES else None
    tried: list[str] = [start] if start else []
    try:
        run_ytdlp(job, mgr, start)
        if start:
            job.strategy = STRATEGIES[start][0]
        return
    except DownloadCancelled:
        raise
    except Exception as e:  # noqa: BLE001
        err = _clean_err(e)
        if not o.smart or job.cancel_event.is_set():
            raise
    if start:  # what worked last time didn't this time - try the normal way next
        tried.insert(0, "")
    kind = classify(err)
    steps = ([""] if start else []) + ladder(kind, job, tried)
    for i, name in enumerate(steps, 1):
        label = STRATEGIES[name][0] if name else "standard settings"
        job.note(f"[grab] {kind} error: {err} -> retrying with {label}")
        job.stage = f"retrying with {label} ({i}/{len(steps)})"
        job.progress, job.speed, job.eta, job.files = None, None, None, []
        try:
            run_ytdlp(job, mgr, name or None)
        except DownloadCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            err = _clean_err(e)
            if job.cancel_event.is_set():
                raise
            new_kind = classify(err)
            if new_kind in ("login", "gone", "novideo"):
                break
            continue
        job.strategy = label if name else ""
        mgr.learn(site, name or None)
        job.note(f"[grab] {label} worked - will use it first for {site} next time" if name else "[grab] standard settings worked")
        return
    raise RuntimeError(err)


def run_gallery_smart(job: Job):
    try:
        return run_gallery(job)
    except DownloadCancelled:
        raise
    except Exception as e:  # noqa: BLE001
        if not job.opts.smart or job.cancel_event.is_set() or classify(str(e)) != "network":
            raise
        job.note(f"[grab] gallery-dl: {e} -> retrying slower")
        job.stage = "retrying slower"
    run_gallery(job, gentle=True)
    job.strategy = "slower requests"


def _clean_err(e: Exception) -> str:
    msg = str(e).replace("\x1b[0;31m", "").replace("\x1b[0m", "")
    msg = re.sub(r"^ERROR:\s*", "", msg)
    return msg.split("\n")[0][:400]


def _scoped_groups(job: Job, extra_headers: dict | None = None, scope_url: str = "") -> list:
    """[(scoped headers, address whose host they belong to)]: tokens/Authorization given with the job belong
    to the job's own host; those captured for one extracted file belong to that file's host."""
    groups = []
    own = split_headers(job.opts.headers)[1]
    if own:
        groups.append((own, job.url))
    item = split_headers(extra_headers)[1]
    if item and scope_url:
        groups.append((item, scope_url))
    return groups


def _proxy_for(job: Job) -> str:
    """The proxy this download uses. A proxy you chose beats the speed limiter's own local one (which would
    connect straight out and skip yours); a malformed one is an error, never a quiet direct connection."""
    try:
        return check_proxy(job.opts.proxy_url) or job.proxy
    except ValueError as e:
        raise RuntimeError(str(e)) from None


def _headers(o: Options) -> dict:
    """The headers that may go to any host (UA, Referer, Origin...). Tokens/Authorization/Cookie from
    o.headers are scoped to one host instead: see _scoped_groups."""
    h = {"User-Agent": USER_AGENT}
    h.update(plain_headers(o.headers))
    if o.referer:
        h["Referer"] = o.referer
        p = urllib.parse.urlparse(o.referer)
        h.setdefault("Origin", f"{p.scheme}://{p.netloc}")
    return h


def _browser_name(o: Options) -> str:
    """The User-Agent the browser extension sent along, or ""."""
    return next((v for k, v in (o.headers or {}).items() if k.lower() == "user-agent"), "")


def _content_type(url: str, o: Options) -> str:
    try:
        req = urllib.request.Request(url, method="HEAD", headers=_headers(o))
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.headers.get("Content-Type", "")
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# yt-dlp
# ---------------------------------------------------------------------------

class _Log:
    def __init__(self, job: Job):
        self.job = job

    def debug(self, msg):
        if msg.startswith("[debug]"):
            return
        if "has already been recorded in the archive" in msg or "has already been downloaded" in msg:
            self.job.stage = "already downloaded"
            self.job.status = "skipped" if self.job.status == "running" else self.job.status
        self.job.note(msg)

    info = debug

    def warning(self, msg):
        self.job.note(f"WARNING: {msg}")

    def error(self, msg):
        self.job.note(msg)


def ytdlp_options(job: Job, strategy: str | None = None, login: tuple = (None, None)) -> dict:
    o = job.opts
    sub = sanitize_filename(o.subfolder) if o.subfolder else ""
    if o.folders == "none":
        sub = ""
    tmpl = os.path.join(target_dir(o, job.url), sub, name_pattern(o))

    if o.mode == "audio":
        fmt = "ba/b"
        sort = []
    else:
        fmt = "bv*+ba/b"
        res = "res" if o.quality == "best" else f"res:{o.quality}"
        if o.compat:
            # highest resolution first; at equal resolution prefer H.264 + AAC (no conversion needed)
            sort = [res, "vcodec:h264", "acodec:aac", "ext:mp4:m4a"]
        else:
            sort = [] if o.quality == "best" else [res]
            if o.container == "mp4":
                sort += ["vcodec:h264", "ext:mp4:m4a"] if o.quality != "best" else ["ext:mp4:m4a"]

    # post-processing, built with yt-dlp's own option parser so it behaves exactly like its CLI flags
    args = ["--embed-metadata"]
    if o.mode == "audio":
        args += ["-x", "--audio-format", o.audio_format, "--audio-quality", "0"]
    if o.chapters:
        args += ["--embed-chapters"]
    if o.sponsorblock:
        args += ["--sponsorblock-remove", "sponsor,selfpromo,interaction"]
    if o.thumbnail:
        args += ["--embed-thumbnail"]
    langs = _sub_langs(o.sub_langs or ("en" if o.subtitles else ""))
    if langs and o.mode != "audio":
        args += ["--embed-subs", "--write-subs", "--write-auto-subs", "--sub-langs", langs]
    clip = parse_clip(o.clip)
    if clip:
        args += ["--download-sections", f"*{clip[0]}-{clip[1]}", "--force-keyframes-at-cuts"]
    extra = yt_dlp.parse_options(args).ydl_opts
    pps = extra["postprocessors"]

    params = {
        **{k: extra[k] for k in ("writethumbnail", "writesubtitles", "writeautomaticsub", "subtitleslangs",
                                 "download_ranges", "force_keyframes_at_cuts") if extra.get(k) is not None},
        "outtmpl": {"default": tmpl},
        "format": fmt,
        "format_sort": sort,
        "merge_output_format": ("mp4" if o.compat else o.container) if o.mode != "audio" else None,
        "postprocessors": pps,
        "concurrent_fragment_downloads": max(1, o.fragments),
        "retries": 10,
        "fragment_retries": 10,
        "file_access_retries": 5,
        "extractor_retries": 3,
        "socket_timeout": 30,
        "continuedl": True,
        "noprogress": True,
        "quiet": False,
        "no_warnings": False,
        "logger": _Log(job),
        "http_headers": _headers(o) if (o.referer or o.headers) else {},
        "noplaylist": False,
        "windowsfilenames": False,
        # no "trim_file_name": yt-dlp counts the whole folder path in it, which cut the [id] off names in
        # deep folders. name_pattern/_hint_name keep titles to 150 bytes instead.
        "progress_hooks": [lambda d: _progress(job, d)],
        "postprocessor_hooks": [lambda d: _pp_progress(job, d)],
    }
    if FFMPEG:
        params["ffmpeg_location"] = FFMPEG
    effective_proxy = _proxy_for(job)
    if effective_proxy:
        params["proxy"] = effective_proxy
    if o.polite and polite_group(job.url):
        params.update(sleep_interval_requests=1.5, sleep_interval=2, max_sleep_interval=6)
    if o.items:
        params["playlist_items"] = o.items
    if o.archive and not o.clip:  # a clip isn't "the video" - don't mark the whole video as downloaded
        params["download_archive"] = os.path.join(o.out_dir, ".grab-archive.txt")
    if login[1]:
        params["cookiesfrombrowser"] = login[1]
    if login[0]:
        params["cookiefile"] = login[0]
    if o.rate_limit:
        params["ratelimit"] = parse_bytes(o.rate_limit)
    if o.aria2_streams and ARIA2C:
        n = str(max(1, min(16, o.aria2_conns)))
        params["external_downloader"] = {"http": ARIA2C}  # HLS/DASH stay on the native parallel-fragment downloader
        params["external_downloader_args"] = {"aria2c": [
            f"-x{n}", f"-s{n}", "-k1M", "--summary-interval=0", "--console-log-level=error", "--quiet=true",
        ]}
    else:
        params["http_chunk_size"] = 10 * 1024 * 1024  # avoids YouTube throttling on the native downloader
    if strategy:
        STRATEGIES[strategy][1](params)
    return params


def _progress(job: Job, d: dict):
    if job.cancel_event.is_set():
        raise DownloadCancelled()
    info = d.get("info_dict") or {}
    h = info.get("height")
    if job.min_height and h and h < job.min_height and info.get("vcodec") not in (None, "none"):
        raise RuntimeError(f"only {h}p was available this way (wanted at least {job.min_height}p)")
    if d["status"] == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        fi, fc = d.get("fragment_index"), d.get("fragment_count")
        if total:
            job.progress = min(100.0, done * 100.0 / total)
        elif fc:
            job.progress = min(100.0, (fi or 0) * 100.0 / fc)
        job.downloaded, job.total = done, total
        job.speed, job.eta = d.get("speed"), d.get("eta")
        vc, ac = info.get("vcodec"), info.get("acodec")
        kind = "audio" if vc == "none" else "video" if ac == "none" else "media"
        proto = (info.get("protocol") or "").split("+")[0]
        tag = {"m3u8_native": "HLS", "m3u8": "HLS", "http_dash_segments": "DASH"}.get(proto, "")
        job.stage = f"downloading {kind}" + (f" ({tag} x{job.opts.fragments})" if tag else "")
        if info.get("title") and (not job.title or not job.thumbnail):
            _meta(job, info)
    elif d["status"] == "finished":
        # Before ffmpeg touches it: a thumbnail sent instead of the video would become a "video" of one frame.
        # ("elapsed": it was downloaded just now; a file that was there already isn't looked at)
        got = Path(d.get("filename") or "")
        if "elapsed" in d and got.is_file():
            with got.open("rb") as f:
                bad = not_media_reason("video.mp4", f.read(4096), got.stat().st_size) if info.get("vcodec") != "none" else ""
            if "thumbnail" in bad:
                got.unlink()
                raise RuntimeError(bad)
        job.progress = 100.0
        job.stage = "processing"


def _pp_progress(job: Job, d: dict):
    if job.cancel_event.is_set():
        raise DownloadCancelled()
    if d["status"] == "started":
        job.stage = {"Merger": "merging video+audio", "FFmpegExtractAudio": "converting audio",
                     "FFmpegMetadata": "writing metadata", "FFmpegEmbedSubtitle": "embedding subtitles"
                     }.get(d.get("postprocessor"), "processing")
    elif d["status"] == "finished" and d.get("postprocessor") == "MoveFiles":
        fp = (d.get("info_dict") or {}).get("filepath")
        if fp and fp not in job.files:
            job.files.append(fp)


COMPATIBLE_VIDEO = {"h264", "hevc", "mpeg4", "prores", "mjpeg"}


def _probe(path: str) -> dict:
    r = subprocess.run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_entries",
                        "stream=index,codec_type,codec_name,codec_tag_string,pix_fmt,color_transfer,color_primaries,color_space,disposition:format=duration",
                        "-of", "json", path], capture_output=True, text=True, timeout=60)
    return json.loads(r.stdout or "{}")


_COMPATIBLE_AUDIO = {"aac", "mp3", "alac", "ac3", "eac3"}
_TEXT_SUBS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "srt", "text"}
_COMPATIBLE_CONTAINERS = {".mp4", ".m4v", ".mov"}
_VIDEO_COMPAT_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".flv", ".ts", ".ogv"}
_CONVERTIBLE_IMAGE_EXTS = {".webp", ".avif", ".heic", ".heif", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


def _is_animated_image(path: str) -> bool:
    """True for animated GIFs or animated WebPs (never flatten animations to a single frame)."""
    try:
        data = Path(path).read_bytes()[:256 * 1024]
    except OSError:
        return False
    if data[:6] in (b"GIF87a", b"GIF89a"):
        # Multiple Graphic Control Extension blocks indicate animation
        return data.count(b"\x21\xf9\x04") > 1
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return b"ANIM" in data[:128] or b"ANMF" in data[:256]
    return False


def convert_image(job: Job, path: str, target_fmt: str) -> str:
    """Convert a downloaded image (e.g. WebP/AVIF/HEIC) into a universally compatible format (png/jpg/webp)."""
    fmt = (target_fmt or "original").lower()
    if fmt == "original" or fmt not in ("png", "jpg", "webp") or not FFMPEG or not os.path.isfile(path):
        return path
    p = Path(path)
    cur = p.suffix.lower()
    if cur not in _CONVERTIBLE_IMAGE_EXTS:
        return path
    norm_cur = ".jpg" if cur == ".jpeg" else cur
    want = f".{fmt}"
    if norm_cur == want or _is_animated_image(path):
        return path
    out = p.with_suffix(f".conv{want}")
    cmd = [FFMPEG, "-v", "error", "-y", "-i", path, "-frames:v", "1"]
    if fmt == "jpg":
        cmd += ["-q:v", "2"]
    elif fmt == "webp":
        cmd += ["-quality", "90"]
    cmd.append(str(out))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.SubprocessError:
        out.unlink(missing_ok=True)
        return path
    if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        job.note(f"[grab] couldn't convert {p.name} to {fmt.upper()}, kept original")
        return path
    final = p.with_suffix(want)
    os.replace(out, final)
    if final != p:
        p.unlink(missing_ok=True)
    job.note(f"[grab] converted image {cur.lstrip('.').upper()} → {fmt.upper()}")
    return str(final)


def make_compatible(job: Job, path: str) -> str:
    """Ensure video is QuickTime/Apple-compatible H.264/HEVC in MP4:
    - AV1/VP9/etc. (or 10-bit/4:2:2/4:4:4 H.264) -> HEVC (VideoToolbox on macOS)
    - Wrong container (.mkv/.webm/.ts/...) or Opus/FLAC/Vorbis audio or hev1 tag -> fast remux / audio-only AAC
    Keeps compatible H.264/HEVC MP4 untouched. Returns the new path."""
    if not FFMPEG or not os.path.isfile(path):
        return path
    try:
        info = _probe(path)
    except (OSError, ValueError, subprocess.SubprocessError):
        return path
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    if not video:
        return path
    vcodec = (video.get("codec_name") or "").lower()
    pix = (video.get("pix_fmt") or "").lower()
    vtag = (video.get("codec_tag_string") or "").lower()
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    suffix = Path(path).suffix.lower()

    need_v_transcode = (
        vcodec not in COMPATIBLE_VIDEO
        or (vcodec == "h264" and pix not in ("", "yuv420p", "yuvj420p", "nv12"))
        or (vcodec == "hevc" and ("422" in pix or "444" in pix))
    )
    need_v_tag_fix = not need_v_transcode and vcodec == "hevc" and vtag != "hvc1"
    need_a_transcode = any((s.get("codec_name") or "").lower() not in _COMPATIBLE_AUDIO for s in audio)
    need_container = suffix not in _COMPATIBLE_CONTAINERS
    if not (need_v_transcode or need_v_tag_fix or need_a_transcode or need_container):
        return path

    duration = float((info.get("format") or {}).get("duration") or 0)
    ten_bit = "10" in pix or "12" in pix
    vt = "hevc_videotoolbox" if sys.platform == "darwin" else "libx265"
    vi = video["index"]
    out = str(Path(path).with_suffix("")) + ".compatible.mp4"
    cmd = [FFMPEG, "-v", "error", "-y", "-i", path, "-map", f"0:{vi}"]
    for s in streams:
        if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") and (s.get("codec_name") or "").lower() in ("mjpeg", "png"):
            cmd += ["-map", f"0:{s['index']}"]
    if audio:
        cmd += ["-map", "0:a"]
    text_subs = [s for s in streams if s.get("codec_type") == "subtitle" and (s.get("codec_name") or "").lower() in _TEXT_SUBS]
    for s in text_subs:
        cmd += ["-map", f"0:{s['index']}"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-c", "copy"]

    if need_v_transcode:
        cmd += ["-c:v:0", vt, "-tag:v:0", "hvc1"]
        if vt == "hevc_videotoolbox":
            cmd += ["-q:v:0", "62", "-profile:v:0", "main10" if ten_bit else "main", "-pix_fmt:v:0", "p010le" if ten_bit else "nv12"]
        else:
            cmd += ["-crf:v:0", "20", "-pix_fmt:v:0", "yuv420p10le" if ten_bit else "yuv420p"]
        for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"), ("color_space", "-colorspace")):
            if video.get(key) and video[key] != "unknown":
                cmd += [f"{flag}:v:0", video[key]]  # keep HDR looking right
    elif need_v_tag_fix:
        cmd += ["-tag:v:0", "hvc1"]

    if need_a_transcode:
        cmd += ["-c:a", "aac", "-b:a", "256k"]
    elif suffix in (".ts", ".m2ts", ".aac") and any((s.get("codec_name") or "").lower() == "aac" for s in audio):
        cmd += ["-bsf:a", "aac_adtstoasc"]

    for out_si, s in enumerate(text_subs):
        if (s.get("codec_name") or "").lower() != "mov_text":
            cmd += [f"-c:s:{out_si}", "mov_text"]

    cmd += ["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", out]
    job.stage = f"making it compatible: {vcodec.upper()} → HEVC" if need_v_transcode else "remuxing to compatible MP4"
    job.progress, job.speed, job.eta = 0.0, None, None
    job.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    t0 = time.time()
    for line in job.proc.stdout:
        if job.cancel_event.is_set():
            job.proc.terminate()
            break
        if line.startswith("out_time_us=") and duration:
            try:
                done = int(line.split("=")[1]) / 1e6
            except ValueError:
                continue
            job.progress = min(99.9, done * 100 / duration)
            rate = done / max(time.time() - t0, 0.01)
            job.eta = int((duration - done) / rate) if rate > 0 else None
    rc = job.proc.wait()
    err = job.proc.stderr.read() if job.proc.stderr else ""
    job.proc = None
    if job.cancel_event.is_set():
        Path(out).unlink(missing_ok=True)
        raise DownloadCancelled()
    if rc != 0 or not os.path.isfile(out):
        Path(out).unlink(missing_ok=True)
        job.note(f"[grab] couldn't make compatible MP4, kept the original: {err.strip()[-300:]}")
        return path
    final = str(Path(path).with_suffix(".mp4"))
    os.replace(out, final)
    if final != path:
        Path(path).unlink(missing_ok=True)
    if need_v_transcode:
        job.note(f"[grab] converted {vcodec} → HEVC for compatibility")
    else:
        job.note(f"[grab] remuxed to compatible MP4 ({vcodec})")
    job.progress = 100.0
    return final


def _pick(entries, spec: str) -> list:
    """Apply an items spec like '1-20,25,30-' to a (possibly lazy, huge) entry list."""
    if not spec:
        return list(entries)
    ranges = []
    for part in spec.replace(" ", "").split(","):
        a, _, b = part.partition("-")
        lo = int(a) if a else 1
        hi = (int(b) if b else None) if "-" in part else lo
        ranges.append((lo, hi))
    stop = None if any(hi is None for _, hi in ranges) else max(hi for _, hi in ranges)
    out = []
    for i, e in enumerate(itertools.islice(entries, stop), 1):
        if any(lo <= i and (hi is None or i <= hi) for lo, hi in ranges):
            out.append(e)
    return out


def _meta(job: Job, info: dict):
    """Copy display metadata (title, thumbnail, uploader...) from a yt-dlp info dict."""
    job.title = info.get("title") or info.get("fulltitle") or job.title
    if not job.thumbnail:
        thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
        # prefer a mid-size jpg/webp over the largest image
        mid = [t for t in thumbs if (t.get("width") or 0) and 300 <= t["width"] <= 800]
        job.thumbnail = info.get("thumbnail") or (mid or thumbs or [{}])[-1].get("url", "")
    job.uploader = info.get("uploader") or info.get("channel") or info.get("creator") or job.uploader
    job.duration = info.get("duration") or job.duration
    if info.get("extractor_key") and info["extractor_key"] != "Generic":
        job.site = info["extractor_key"].replace("Tab", "")
    if job.opts.title and (info.get("extractor_key") or info.get("ie_key")) in (_NOT_A_SITE | {None}):
        job.title = job.opts.title  # raw stream: its own title is just "master"/"index"


def run_ytdlp(
    job: Job,
    mgr: Manager | None,
    strategy: str | None = None,
    *,
    target_url: str | None = None,
    out_site_key: str | None = None,
    extra_cookie_file: str | None = None,
    extra_headers: dict | None = None,
    title_override: str | None = None,
    id_override: str | None = None,
    allow_file_urls: bool = False,
    disable_archive: bool = False,
    scope_url: str = "",
):
    job.tool = "yt-dlp"
    o0 = job.opts
    job.min_height = None
    if strategy in ("client", "simple") and o0.mode != "audio" and (o0.quality == "best" or int(o0.quality or 0) >= 720):
        job.min_height = 720  # a "fix" that only gets 360p isn't a fix
    if not job.stage.startswith("retrying"):
        job.stage = "extracting"
    o = job.opts
    fetch_url = target_url or job.url
    with login_for(o) as login:
        params = ytdlp_options(job, strategy, login)
        if allow_file_urls:
            params["enable_file_urls"] = True
        if extra_cookie_file:
            params["cookiefile"] = extra_cookie_file
        groups = _scoped_groups(job, extra_headers, scope_url or fetch_url)
        if groups:
            # tokens go only to their own host, through yt-dlp itself: aria2c/ffmpeg would send them everywhere
            for key in ("external_downloader", "external_downloader_args"):
                params.pop(key, None)
            params["hls_prefer_native"] = True
        if extra_headers:
            merged_hdrs = dict(params.get("http_headers") or {})
            merged_hdrs.update(plain_headers(extra_headers))
            ref = next((v for k, v in merged_hdrs.items() if k.lower() == "referer"), "")
            if ref and not any(k.lower() == "origin" for k in merged_hdrs):
                rp = urllib.parse.urlparse(ref)
                if rp.scheme and rp.netloc:
                    merged_hdrs["Origin"] = f"{rp.scheme}://{rp.netloc}"
            params["http_headers"] = merged_hdrs
        if disable_archive:
            params.pop("download_archive", None)
        covers = [p for p in params.get("postprocessors") or [] if p.get("key") == "EmbedThumbnail"]
        params["postprocessors"] = [p for p in params.get("postprocessors") or [] if p not in covers]
        with ScopedYoutubeDL(params, scoped_groups=groups) as ydl:
            if covers:
                ydl.add_post_processor(_CoverPP(ydl))
            info = ydl.extract_info(fetch_url, download=False, process=False)
            if info is None:
                if job.status == "skipped":  # yt-dlp found it in the download archive
                    job.progress = 100.0
                    return
                raise RuntimeError("extraction returned nothing")
            _meta(job, info)
            if title_override:
                job.title = title_override
                info["title"] = title_override
            if id_override:
                info["id"] = id_override
            # now that we know the site, point the output at its folder (yt-dlp reads this when naming files)
            sub = sanitize_filename(o.subfolder) if (o.subfolder and o.folders != "none") else ""
            key = out_site_key or info.get("extractor_key") or info.get("ie_key")
            if out_site_key:
                job.site = out_site_key.replace("Tab", "")
            hint_opts = dataclasses.replace(o, title=title_override or o.title) if (title_override and not o.title) else o
            name = (_hint_name(hint_opts, job.url) if key in _NOT_A_SITE or key is None else None) or name_pattern(o)
            if o.title and (key in _NOT_A_SITE or key is None):
                job.title = o.title
            ydl.params["outtmpl"]["default"] = os.path.join(target_dir(o, job.url, key), sub, name)

            # Fan playlists/channels out into separate jobs so they download in parallel.
            if info.get("_type") in ("playlist", "multi_video"):
                entries = _pick(info.get("entries") or [], o.items or (f"1-{o.scan}" if o.scan else ""))
                info["entries"] = entries
                urls = [e.get("url") for e in entries if e and e.get("_type") in ("url", "url_transparent")]
                if o.expand_playlists and len(entries) > 1 and len(urls) == len(entries):
                    child = dataclasses.replace(o, items="", subfolder=info.get("title") or info.get("id") or "playlist",
                                                headers=child_headers(o.headers, job.url, urls))
                    titles = {unwrap_url(e["url"]): e.get("title") or "" for e in entries if e.get("url")}
                    kids = mgr.add(urls, child, parent=job.id, front=True, titles=titles)
                    if not job.thumbnail:
                        first = entries[0] or {}
                        job.thumbnail = (first.get("thumbnails") or [{}])[-1].get("url", "") or first.get("thumbnail", "")
                    for k, e in zip(kids, entries):
                        k.title = e.get("title") or ""
                        k.duration = e.get("duration")
                        k.thumbnail = (e.get("thumbnails") or [{}])[-1].get("url", "") or e.get("thumbnail") or ""
                        k.uploader = e.get("uploader") or e.get("channel") or job.uploader
                        k.site = job.site
                    job.children = len(kids)
                    job.stage = f"playlist · {len(urls)} items"
                    job.progress = 100.0
                    job.status = "done"
                    return

            ydl.process_ie_result(info, download=True)

    if o.compat and o.mode != "audio" and job.status == "running":
        job.files = [make_compatible(job, f) for f in job.files]
    if job.status == "running":
        job.status = "done"
    job.progress = 100.0
    job.stage = "" if job.status == "done" else "already downloaded"


# ---------------------------------------------------------------------------
# gallery-dl
# ---------------------------------------------------------------------------

def gallery_filter_args(o: Options, url: str = "") -> list[str]:
    """Photos-only / videos-only. (gallery-dl's --range counts what passes this filter, so every
    run over the same source - including the watch list's first-check setup - must use the same one.)"""
    if o.media == "images":
        return ["--filter", "extension in ('jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'heic', 'bmp', 'tif', 'tiff')"]
    if o.mode == "auto" and is_video_link(url):  # a video's own page: its cover is not the download
        return ["--filter", "extension not in ('jpg', 'jpeg', 'png', 'webp', 'avif', 'heic')"]
    if o.media == "videos":
        return ["--filter", "extension in ('mp4', 'webm', 'mov', 'm4v', 'mkv', 'avi', 'flv', 'ts', 'm3u8')"]
    return []


def run_gallery(job: Job, gentle: bool = False):
    if not GALLERY_DL:
        raise RuntimeError("gallery-dl is not installed")
    o = job.opts
    job.tool, job.stage, job.progress = "gallery-dl", "fetching images" + (" (slower)" if gentle else ""), None
    where = ["-D", o.out_dir] if o.folders == "none" else ["-d", o.out_dir]  # -d keeps gallery-dl's site/user folders
    cmd = [GALLERY_DL, *where, "--retries", "8" if gentle else "4", "--http-timeout", "60" if gentle else "30",
           "-o", f"user-agent={USER_AGENT}"]
    if gentle:
        cmd += ["--sleep-request", "1.5-3", "--sleep", "0.5-1.5"]
    if o.items:
        cmd += ["--range", o.items]
    elif o.scan:
        cmd += ["--range", f"1-{o.scan}"]
    cmd += gallery_filter_args(o, job.url)
    if o.watch:
        cmd += ["--abort", "15"]  # newest first: after 15 already-downloaded files in a row, nothing older is new
    if o.archive:
        cmd += ["--download-archive", os.path.join(o.out_dir, ".grab-gallery.sqlite3")]
    login_cm = login_for(o)
    cookie_file, browser = login_cm.__enter__()
    if browser:
        cmd += ["--cookies-from-browser", f"{browser[0]}:{browser[1]}" if browser[1] else browser[0]]
    if cookie_file:
        cmd += ["--cookies", cookie_file]
    if o.referer:
        cmd += ["-o", f"headers.Referer={o.referer}"]
    if o.rate_limit:
        cmd += ["--limit-rate", o.rate_limit]
    effective_proxy = _proxy_for(job)
    if effective_proxy:
        cmd += ["--proxy", effective_proxy]
    if o.polite and polite_group(job.url):
        cmd += ["--sleep", "1.5-4", "--sleep-request", "1.5-3"]  # human-ish pace through a profile
    cmd.append(job.url)

    try:
        _gallery_proc(job, cmd)
        if job.status == "done":
            if o.compat:
                for i, f in enumerate(list(job.files)):
                    if Path(f).suffix.lower() in _VIDEO_COMPAT_EXTS:
                        job.files[i] = make_compatible(job, f)
            if o.image_format != "original":
                for i, f in enumerate(list(job.files)):
                    job.files[i] = convert_image(job, f, o.image_format)
            _image_thumb(job)
    finally:
        login_cm.__exit__(None, None, None)  # delete the private cookies copy


def _gallery_proc(job: Job, cmd: list[str]):
    job.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    skipped = 0
    err_lines: list[str] = []

    def _drain_err():
        for line in job.proc.stderr:
            err_lines.append(line.rstrip())
            job.note(line.rstrip())

    t = threading.Thread(target=_drain_err, daemon=True)
    t.start()
    for line in job.proc.stdout:
        line = line.rstrip()
        if job.cancel_event.is_set():
            job.proc.terminate()
            raise DownloadCancelled()
        if line.startswith("# "):
            skipped += 1
        elif line:
            job.files.append(line)
            if not job.title:
                job.title = Path(line).parent.name
            if not job.thumbnail and Path(line).suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"):
                job.thumbnail = line
        job.stage = f"{len(job.files)} files" + (f", {skipped} already had" if skipped else "")
    rc = job.proc.wait()
    t.join(2)
    if job.cancel_event.is_set():
        raise DownloadCancelled()
    if not job.files and not skipped:
        msg = next((l for l in reversed(err_lines) if "error" in l.lower()), err_lines[-1] if err_lines else f"exit {rc}" if rc else "nothing to download there")
        raise RuntimeError(re.sub(r"^\[[^\]]+\]\[error\]\s*", "", msg))
    job.status = "skipped" if not job.files else "done"
    job.stage = "already downloaded" if not job.files else (f"{skipped} already had" if skipped else "")
    job.progress = 100.0


# ---------------------------------------------------------------------------
# direct HTTP (aria2c multi-connection, or a plain stream)
# ---------------------------------------------------------------------------

_ARIA_RE = re.compile(r"\[#\w+\s+([\d.]+\w+)/([\d.]+\w+)\((\d+)%\).*?DL:([\d.]+\w+)(?:.*?ETA:(\w+))?")
_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}


def _bytes(s: str) -> int:
    m = re.match(r"([\d.]+)(\w+)", s)
    return int(float(m.group(1)) * _UNITS.get(m.group(2), 1)) if m else 0


def _eta(s: str | None) -> int | None:
    if not s:
        return None
    total = 0
    for n, u in re.findall(r"(\d+)([hms])", s):
        total += int(n) * {"h": 3600, "m": 60, "s": 1}[u]
    return total


class _ManifestRedirect(Exception):
    """Raised when a direct download URL actually returned an HLS (#EXTM3U) or DASH (<MPD) manifest."""

    def __init__(self, url: str, body: str = "", kind: str = "hls"):
        super().__init__(url)
        self.url = url
        self.body = body
        self.kind = kind


# Direct files are downloaded into a hidden folder of their own link and only then moved next to the others: two links
# whose files are called the same can't write into each other, and nothing that is there already is overwritten.
PARTS = ".grab-part"
_fetching: dict[str, threading.Lock] = {}
_files_lock = threading.Lock()


def keep_file(src: Path, dest: Path, copy: bool = False) -> tuple[Path, bool]:
    """src into the folder dest under its own name, or "name (2)": (where it is, was that same file there already)."""
    with _files_lock:
        dest.mkdir(parents=True, exist_ok=True)
        target, n = dest / src.name, 2
        while target.exists():
            if target.is_file() and not Path(f"{target}.aria2").exists() and filecmp.cmp(target, src, shallow=False):
                if not copy:
                    src.unlink()
                return target, True
            target, n = dest / f"{src.stem} ({n}){src.suffix}", n + 1
        if copy:
            half = target.with_name(f".{target.name}.part")
            try:
                shutil.copyfile(src, half)
                os.replace(half, target)
            finally:
                half.unlink(missing_ok=True)
        else:
            os.replace(src, target)
    return target, False


def _fetched() -> dict:
    """{a link and its folder: the file it gave last time, with its size and time}."""
    try:
        data = json.loads((state_dir() / "fetched.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _fetched_before(key: str) -> Path | None:
    """The file this link gave last time, if it is still exactly that file."""
    try:
        path, size, mtime = _fetched()[key]
        st = os.stat(path)
        return Path(path) if (st.st_size, st.st_mtime_ns) == (size, mtime) else None
    except (KeyError, OSError, TypeError, ValueError):
        return None


def _remember_fetched(key: str, path: Path):
    with _files_lock:
        data = _fetched()
        data.pop(key, None)
        st = path.stat()
        data[key] = [str(path.resolve()), st.st_size, st.st_mtime_ns]
        write_private(state_dir() / "fetched.json", json.dumps(dict(list(data.items())[-5000:])))


def run_direct(
    job: Job,
    mgr: Manager | None = None,
    *,
    target_url: str | None = None,
    extra_cookie_file: str | None = None,
    extra_headers: dict | None = None,
    dest_site: str | None = None,
    title_override: str | None = None,
    fallback_url: str = "",
):
    o = job.opts
    out = Path(target_dir(o, job.url, dest_site))
    if o.subfolder and o.folders != "none":  # e.g. everything from one page goes in a folder named after it
        out = out / sanitize_filename(o.subfolder)
    out.mkdir(parents=True, exist_ok=True)
    # (a different name or picture format asked for is a different file)
    key = hashlib.sha1(f"{out.resolve()}\n{target_url or job.url}\n{o.filename}\n{o.image_format}".encode()).hexdigest()[:20]
    with _files_lock:
        turn = _fetching.setdefault(key, threading.Lock())
    while not turn.acquire(timeout=0.3):   # the same link is being downloaded right now
        job.stage = "waiting for the same link"
        if job.cancel_event.is_set():
            raise DownloadCancelled()
    part = out / PARTS / key
    try:
        if o.archive and (had := _fetched_before(key)):
            job.title = job.title or title_override or o.title or had.name
            job.files.append(str(had))
            job.status, job.stage, job.progress = "skipped", "already downloaded", 100.0
            _image_thumb(job)
            return
        with _files_lock:   # (not while another link's download is removing the empty .grab-part)
            part.mkdir(parents=True, exist_ok=True)
        for f in part.iterdir():   # a finished file left by an interrupted try: fetched again, whole
            if f.suffix not in (".aria2", ".part") and not Path(f"{f}.aria2").exists():
                f.unlink()
        _fetch_direct(job, mgr, part, target_url=target_url, extra_cookie_file=extra_cookie_file,
                      extra_headers=extra_headers, dest_site=dest_site, title_override=title_override,
                      fallback_url=fallback_url)
        _move_out(job, part, out, key if mgr is None or mgr.keep_history else "")
    finally:
        with _files_lock:
            for d in (part, part.parent):   # (an unfinished download stays in there for Retry)
                with contextlib.suppress(OSError):
                    d.rmdir()
        turn.release()


def _move_out(job: Job, part: Path, out: Path, key: str):
    mine = [i for i, f in enumerate(job.files) if Path(f).parent.resolve() == part.resolve() and Path(f).is_file()]
    same = []
    for i in mine:
        old = job.files[i]
        target, there = keep_file(Path(old), out)
        job.files[i] = str(target)
        if job.thumbnail == old:
            job.thumbnail = str(target)
        same.append(there)
        if key:   # ("": you don't want a history on disk)
            _remember_fetched(key, target)
    if same and all(same):
        job.status, job.stage = "skipped", "already downloaded"


def _fetch_direct(
    job: Job,
    mgr: Manager | None,
    out: Path,
    *,
    target_url: str | None,
    extra_cookie_file: str | None,
    extra_headers: dict | None,
    dest_site: str | None,
    title_override: str | None,
    fallback_url: str,
):
    o = job.opts
    raw_target = target_url or resolve_file_host(job.url) or job.url
    effective_url = raw_target
    fb_url = fallback_url
    if o.upgrade_images and not fb_url:
        upgraded = upgrade_image_url(raw_target)
        if upgraded and upgraded != raw_target:
            effective_url = upgraded
            fb_url = raw_target
    site = site_key(job.url)
    job.tool = "aria2c" if (o.aria2 and ARIA2C) else "http"
    job.stage = "downloading"
    if title_override and not job.title:
        job.title = title_override
    if not job.title:
        job.title = o.title or urllib.parse.unquote(urllib.parse.urlparse(effective_url).path.rsplit("/", 1)[-1]) or job.url

    def _fetch_one(fetch_target: str, cookie_file: str | None):
        if job.tool == "aria2c":
            _direct_aria2_with_fallback(
                job, out, mgr, o, site, url=fetch_target, cookie_file=cookie_file, extra_headers=extra_headers,
                scope_url=raw_target,
            )
        else:
            _direct_http(job, out, url=fetch_target, cookie_file=cookie_file, extra_headers=extra_headers,
                         scope_url=raw_target)

    with login_for(o) as (login_cookie, _browser):
        cookie_file = extra_cookie_file or login_cookie
        try:
            try:
                _fetch_one(effective_url, cookie_file)
            except _ManifestRedirect as mr:
                job.note("[grab] link returned a streaming manifest -> switching to yt-dlp")
                job.files.clear()
                job.progress = None
                if mr.body:
                    ext = "mpd" if mr.kind == "dash" else "m3u8"
                    # yt-dlp reads this copy through file://: a playlist naming local files/paths is refused
                    resolved = safe_manifest(mr.body, mr.url, mr.kind)
                    with tempfile.TemporaryDirectory(prefix="grab-manifest-") as tmpdir:
                        mpath = Path(tmpdir) / f"manifest.{ext}"
                        mpath.write_text(resolved, encoding="utf-8")
                        run_ytdlp(
                            job, mgr,
                            target_url=mpath.as_uri(),
                            out_site_key=dest_site,
                            extra_cookie_file=cookie_file,
                            extra_headers=extra_headers,
                            scope_url=effective_url,
                            title_override=title_override or o.title or None,
                            allow_file_urls=True,
                        )
                else:
                    run_ytdlp(
                        job, mgr,
                        target_url=mr.url,
                        out_site_key=dest_site,
                        extra_cookie_file=cookie_file,
                        extra_headers=extra_headers,
                        scope_url=effective_url,
                        title_override=title_override or o.title or None,
                    )
                return
            except DownloadCancelled:
                raise
            except Exception as primary_err:  # noqa: BLE001
                if fb_url and fb_url != effective_url and not job.cancel_event.is_set():
                    job.note(f"[grab] upgraded URL failed ({_clean_err(primary_err)}), falling back to original URL")
                    job.files.clear()
                    job.progress = None
                    _fetch_one(fb_url, cookie_file)
                else:
                    raise
            if job.status == "done":
                if o.compat and o.mode != "direct":
                    for i, f in enumerate(list(job.files)):
                        if Path(f).suffix.lower() in _VIDEO_COMPAT_EXTS:
                            job.files[i] = make_compatible(job, f)
                if o.image_format != "original":
                    for i, f in enumerate(list(job.files)):
                        job.files[i] = convert_image(job, f, o.image_format)
        finally:
            _image_thumb(job)


def _image_thumb(job: Job):
    """A downloaded picture is its own thumbnail."""
    for f in job.files:
        if Path(f).suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif") and Path(f).is_file():
            job.thumbnail = f
            return


def _direct_aria2_with_fallback(
    job: Job,
    out: Path,
    mgr,
    o: Options,
    site: str,
    *,
    url: str | None = None,
    cookie_file: str | None = None,
    extra_headers: dict | None = None,
    scope_url: str = "",
):
    """aria2c with many connections, then 1 connection (some servers refuse more), then plain HTTP."""
    if scoped_for(url or job.url, _scoped_groups(job, extra_headers, scope_url or url or job.url)):
        # aria2c would send the tokens to every host it is redirected to; plain HTTP sends them to their own only
        job.tool, job.strategy = "http", "plain HTTP"
        return _direct_http(job, out, url=url, cookie_file=cookie_file, extra_headers=extra_headers, scope_url=scope_url)
    err = None
    first = 1 if (mgr and o.smart and mgr.learned.get("direct:" + site) == "one-connection") else max(1, min(16, o.aria2_conns))
    for conns in dict.fromkeys((first, 1)):
        try:
            _direct_aria2(job, out, conns, url=url, cookie_file=cookie_file, extra_headers=extra_headers)
            if conns == 1 and first != 1:
                job.strategy = "1 connection"
                if mgr and o.smart:
                    mgr.learn("direct:" + site, "one-connection")
            return
        except (DownloadCancelled, _ManifestRedirect):
            raise
        except Exception as e:  # noqa: BLE001 - some servers refuse many connections; back off
            err = e
            job.note(f"aria2c x{conns} failed: {e}")
            job.stage = "retrying with 1 connection"
    job.tool = "http"
    job.strategy = "plain HTTP"
    try:
        return _direct_http(job, out, url=url, cookie_file=cookie_file, extra_headers=extra_headers, scope_url=scope_url)
    except (DownloadCancelled, _ManifestRedirect):
        raise
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"{err}; plain HTTP: {e}") from None


def _direct_aria2(
    job: Job,
    out: Path,
    conns: int,
    *,
    url: str | None = None,
    cookie_file: str | None = None,
    extra_headers: dict | None = None,
):
    o = job.opts
    require_web_url(url or job.url)
    hdrs = _headers(o)  # tokens aren't passed on aria2c's command line (_direct_aria2_with_fallback keeps them off it)
    if extra_headers:
        hdrs.update(plain_headers(extra_headers))
    n = str(conns)
    job.stage = f"downloading ({conns} connection{'s' if conns > 1 else ''})"
    cmd = [ARIA2C, f"-x{n}", f"-s{n}", "-k1M", "--file-allocation=none", "--summary-interval=1",
           "--console-log-level=notice", "--show-console-readout=true", "--auto-file-renaming=false",
           "--allow-overwrite=false", "--content-disposition-default-utf8=true", "-d", str(out)]
    for k, v in hdrs.items():
        cmd.append(f"--header={k}: {v}")
    if o.rate_limit:
        cmd.append(f"--max-download-limit={o.rate_limit}")
    if cookie_file:
        cmd.append(f"--load-cookies={cookie_file}")
    effective_proxy = _proxy_for(job)
    if effective_proxy:
        cmd.append(f"--all-proxy={effective_proxy}")
    cmd.append(url or job.url)
    job.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    buf, tail = b"", collections.deque(maxlen=20)
    while True:
        chunk = job.proc.stdout.read1(4096) if hasattr(job.proc.stdout, "read1") else job.proc.stdout.read(4096)
        if not chunk:
            break
        if job.cancel_event.is_set():
            job.proc.terminate()
            raise DownloadCancelled()
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()
        for raw in parts:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            m = _ARIA_RE.search(line)
            if m:
                job.downloaded, job.total = _bytes(m.group(1)), _bytes(m.group(2))
                job.progress = float(m.group(3))
                job.speed = _bytes(m.group(4))
                job.eta = _eta(m.group(5))
            else:
                tail.append(line)
                job.note(line)
                done = re.search(r"Download complete: (.+)$", line)
                if done:
                    job.files.append(done.group(1).strip())
    rc = job.proc.wait()
    if job.cancel_event.is_set():
        raise DownloadCancelled()
    if rc != 0:
        # 13 = file already exists
        if rc == 13:
            job.status, job.stage = "skipped", "already downloaded"
            return
        detail = next((l.split("errorCode=", 1)[-1] for l in reversed(tail) if l.startswith("->")), "")
        raise RuntimeError(f"aria2c: {re.sub(r'^\d+\s*', '', detail) or f'exit code {rc}'}")
    if job.files:
        saved = Path(job.files[-1])
        if saved.is_file():
            sz = saved.stat().st_size
            with saved.open("rb") as f:
                head = f.read(4096)
            low_head = head.lstrip().lower()
            if sz <= 512 * 1024 and low_head.startswith((b"<!doctype html", b"<html")):
                is_gdrive = bool(extract_google_drive_confirm(saved.read_text("utf-8", "replace"), url or job.url))
                if job.opts.mode != "direct" or is_gdrive:
                    saved.unlink(missing_ok=True)
                    job.files.clear()
                    job.status, job.progress = "downloading", None
                    raise RuntimeError("aria2c received an HTML page instead of file")
            if low_head.startswith(b"#extm3u") or (b"<mpd" in low_head[:512]):
                m_body = saved.read_text("utf-8", "replace") if sz <= 2 * 1024 * 1024 else ""
                m_kind = "hls" if low_head.startswith(b"#extm3u") else "dash"
                saved.unlink(missing_ok=True)
                job.files.clear()
                raise _ManifestRedirect(url or job.url, body=m_body, kind=m_kind)
            bad = not_media_reason(saved.name, head, sz)
            if bad:
                saved.unlink(missing_ok=True)
                job.files.clear()
                raise RuntimeError(bad)
            fixed_name = correct_media_ext(saved.name, head[:512])
            if fixed_name and fixed_name != saved.name:
                new_path = saved.with_name(fixed_name)
                if not new_path.exists():
                    saved.rename(new_path)
                    job.files[-1] = str(new_path)
    job.status, job.progress, job.stage = "done", 100.0, ""


def _cookiejar_from_file(cookie_file: str | None):
    """Build an http.cookiejar.CookieJar from a Netscape file (including #HttpOnly_ entries)."""
    import http.cookiejar

    jar = http.cookiejar.CookieJar()
    if not cookie_file:
        return jar
    for c in _parse_netscape_cookies(cookie_file):
        dom = c["domain"]
        jar.set_cookie(http.cookiejar.Cookie(
            version=0,
            name=c["name"],
            value=c["value"],
            port=None,
            port_specified=False,
            domain=dom,
            domain_specified=True,
            domain_initial_dot=dom.startswith("."),
            path=c["path"],
            path_specified=True,
            secure=bool(c["secure"]),
            expires=int(c["expires"]) if c.get("expires") else None,
            discard=False,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None} if c.get("httpOnly") else {},
        ))
    return jar


def _has_file_ext(name: str) -> bool:
    return bool(re.search(r"\.[a-z0-9]{1,8}$", Path(name).name, re.I))


def _pick_download_name(raw_name: str, final_url: str, title: str, ctype: str) -> str:
    url_tail = urllib.parse.unquote(urllib.parse.urlparse(final_url).path.rstrip("/").rsplit("/", 1)[-1])
    clean_title = title.strip() if title and not title.startswith(("http://", "https://")) else ""
    title_stem = clean_title.rpartition(".")[0] if _has_file_ext(clean_title) else clean_title
    url_stem, url_dot, url_ext = url_tail.rpartition(".")
    raw_stem, raw_dot, raw_ext = (raw_name or "").rpartition(".")
    # If the server/URL filename is generic ("video.mp4", "720p.mp4", "a8f9c03e.mp4") and we have a real title,
    # save under the real title so downloads stay recognizable (never duplicating extensions).
    if title_stem and not _is_opaque_stem(title_stem):
        if raw_name and _is_opaque_stem(raw_stem) and raw_dot and len(raw_ext) <= 6 and title_stem.lower() != raw_stem.lower():
            raw_name = f"{title_stem}.{raw_ext}"
        elif not raw_name and url_dot and _has_file_ext(url_tail) and _is_opaque_stem(url_stem) and title_stem.lower() != url_stem.lower():
            url_tail = f"{title_stem}.{url_ext}"
    name = (
        raw_name
        or (url_tail if _has_file_ext(url_tail) else "")
        or (clean_title if _has_file_ext(clean_title) else "")
        or clean_title    # an opaque CDN id ("a3f9c0…") makes a worse name than the page's title
        or url_tail
        or "download"
    )
    base_ct = (ctype or "").split(";", 1)[0].strip().lower()
    if not _has_file_ext(name) and base_ct and base_ct != "application/octet-stream":
        ext = mimetypes.guess_extension(base_ct) or ""
        if ext == ".jpe":
            ext = ".jpg"
        if ext:
            name += ext
    return _cap_filename(sanitize_filename(name))


def _write_http_stream(
    job: Job, out: Path, raw_name: str, total: int | None, ctype: str, chunks, *, final_url: str = ""
) -> str | None:
    """Stream chunks into a safe capped .part file and finalize; return a confirm URL to follow if GDrive interstitial."""
    pre_buf = bytearray()
    chunk_iter = iter(chunks)
    if "text/html" in (ctype or "").lower():
        for chunk in chunk_iter:
            if not chunk:
                continue
            pre_buf.extend(chunk)
            if len(pre_buf) > 512 * 1024:
                break
        if pre_buf:
            confirm = extract_google_drive_confirm(pre_buf.decode("utf-8", "replace"), final_url or job.url)
            if confirm:
                return confirm
        # "Direct file" saves what the server sends; but a file picked from a page (it has a name of its own) that
        # turns out to be a web page - a login wall, a viewer page - must fail, not be saved as "photo.jpg"
        named = job.opts.filename
        if job.opts.mode != "direct" or (named and not named.lower().endswith((".html", ".htm"))):
            raise RuntimeError("Server returned an HTML page instead of media")

    name = _pick_download_name(raw_name or job.opts.filename, final_url or job.url, job.title or "", ctype)
    dest = out / name
    half = dest.with_name(dest.name + ".aria2")   # aria2c's note next to a file it didn't finish
    if dest.exists() and not half.exists():
        job.status, job.stage = "skipped", "already downloaded"
        return None
    job.total = total
    tmp = dest.with_suffix(dest.suffix + ".part")
    t0, done = time.time(), 0
    try:
        with open(tmp, "wb") as f:
            if pre_buf:
                f.write(pre_buf)
                done += len(pre_buf)
                job.downloaded = done
            for chunk in chunk_iter:
                if job.cancel_event.is_set():
                    raise DownloadCancelled()
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                job.downloaded = done
                el = max(time.time() - t0, 1e-3)
                job.speed = done / el
                if total:
                    job.progress = done * 100.0 / total
                    job.eta = int((total - done) / job.speed) if job.speed else None
        if total and done < total:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"content too short: the connection ended after {done * 100 // total}% of the file")
        with open(tmp, "rb") as f:
            head = f.read(4096)
        low_head = head.lstrip().lower()
        if low_head.startswith(b"#extm3u") or (b"<mpd" in low_head[:512]):
            m_body = tmp.read_text("utf-8", "replace") if done <= 2 * 1024 * 1024 else ""
            m_kind = "hls" if low_head.startswith(b"#extm3u") else "dash"
            tmp.unlink(missing_ok=True)
            raise _ManifestRedirect(final_url or job.url, body=m_body, kind=m_kind)
        bad = not_media_reason(dest.name, head, done)
        if bad:  # an empty file or HTML/JSON error message: fail, don't keep a broken "video.mp4" / "photo.jpg"
            tmp.unlink(missing_ok=True)
            raise RuntimeError(bad)
        fixed_name = correct_media_ext(dest.name, head[:512])   # missing ext OR mismatched image ext (e.g. WebP at .jpg)
        if fixed_name and fixed_name != dest.name:
            dest = dest.with_name(fixed_name)
            if dest.exists():
                tmp.unlink(missing_ok=True)
                job.status, job.stage = "skipped", "already downloaded"
                return None
        os.replace(tmp, dest)
        half.unlink(missing_ok=True)
        job.files.append(str(dest))
        job.status, job.progress, job.stage = "done", 100.0, ""
    except Exception as e:
        if not job.pause_requested:
            tmp.unlink(missing_ok=True)
        if "curl: (18)" in str(e):   # curl's own words for a connection that ended too early
            raise RuntimeError("content too short: the connection ended before the whole file arrived") from None
        raise
    return None


def _direct_http(
    job: Job,
    out: Path,
    *,
    url: str | None = None,
    cookie_file: str | None = None,
    extra_headers: dict | None = None,
    scope_url: str = "",
):
    fetch_url = require_web_url(url or job.url)  # never file:// or anything else that isn't the web
    base_hdrs = _headers(job.opts)
    if extra_headers:
        base_hdrs.update(plain_headers(extra_headers))
    groups = _scoped_groups(job, extra_headers, scope_url or fetch_url)
    scoped_names = {k for h, _u in groups for k in h}

    def hdrs_for(target: str) -> dict:
        """Plain headers for any address; the tokens only for their own host."""
        return {**base_hdrs, **scoped_for(target, groups)}

    effective_proxy = _proxy_for(job)
    handlers = [
        urllib.request.ProxyHandler({"http": effective_proxy, "https": effective_proxy} if effective_proxy else {}),
        urllib.request.HTTPCookieProcessor(_cookiejar_from_file(cookie_file)),
        ScopedRedirectHandler(scoped_names),  # replaces the default redirect handler: no tokens to other hosts
    ]
    opener = urllib.request.build_opener(*handlers)
    try:
        cur = fetch_url
        for _ in range(2):
            req = urllib.request.Request(cur, headers=hdrs_for(cur))
            with opener.open(req, timeout=30) as r:
                raw_name = _filename_from_cd(r.headers.get("Content-Disposition", ""))
                total = int(r.headers.get("Content-Length") or 0) or None
                ctype = r.headers.get("Content-Type", "")
                nxt = _write_http_stream(
                    job, out, raw_name, total, ctype,
                    iter(lambda: r.read(1 << 20), b""), final_url=r.geturl(),
                )
                if not nxt or nxt == cur:
                    return
                cur = require_web_url(nxt)
        raise RuntimeError("Server returned an HTML confirmation page instead of media")
    except (DownloadCancelled, _ManifestRedirect):
        raise
    except Exception as urllib_err:  # noqa: BLE001
        if job.cancel_event.is_set() or (
            isinstance(urllib_err, urllib.error.HTTPError) and urllib_err.code in (404, 410)
        ):
            raise
        # Retry with Chrome TLS fingerprint for Cloudflare/bot-guarded direct files
        from curl_cffi import requests as cf_requests

        sess = cf_requests.Session(impersonate="chrome")
        if cookie_file:
            for c in _parse_netscape_cookies(cookie_file):
                try:
                    sess.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
                except Exception:  # noqa: BLE001
                    pass
        proxies = {"http": effective_proxy, "https": effective_proxy} if effective_proxy else None

        def get(target: str):
            """GET that follows redirects itself, so tokens are only sent to the host they belong to."""
            for _hop in range(8):
                resp = sess.get(target, headers=hdrs_for(target), timeout=30, stream=True, proxies=proxies,
                                allow_redirects=False)
                loc = resp.headers.get("location") or resp.headers.get("Location")
                if resp.status_code in (301, 302, 303, 307, 308) and loc:
                    resp.close()
                    target = require_web_url(urllib.parse.urljoin(target, loc))
                    continue
                return resp
            raise RuntimeError("too many redirects")

        cur = fetch_url
        for _ in range(2):
            resp = get(cur)
            try:
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP Error {resp.status_code}")
                cd = resp.headers.get("Content-Disposition", "") or resp.headers.get("content-disposition", "")
                raw_name = _filename_from_cd(cd)
                total = int(resp.headers.get("Content-Length") or resp.headers.get("content-length") or 0) or None
                if (resp.headers.get("Content-Encoding") or "identity").lower() != "identity":
                    total = None  # that's the size of the packed file; what arrives here is unpacked
                ctype = resp.headers.get("Content-Type", "") or resp.headers.get("content-type", "")
                nxt = _write_http_stream(job, out, raw_name, total, ctype, resp.iter_content(), final_url=resp.url)
                if not nxt or nxt == cur:
                    return
                cur = require_web_url(nxt)
            finally:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
        raise RuntimeError("Server returned an HTML confirmation page instead of media")


# ---------------------------------------------------------------------------
# helpers for UIs
# ---------------------------------------------------------------------------

def human_bytes(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def human_eta(s) -> str:
    if s is None:
        return ""
    s = int(s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def job_details(job: Job) -> str:
    """Everything needed to see why a download failed, as plain text to paste somewhere. Login cookies and
    other secrets are never included (only where the login came from)."""
    import platform
    from importlib import metadata

    from . import __version__
    def version(pkg):
        try:
            return metadata.version(pkg)
        except metadata.PackageNotFoundError:
            return "not installed"
    o = job.opts
    when = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-"  # noqa: E731
    headers = {k: (v if is_plain_header(k) else "(hidden)") for k, v in (o.headers or {}).items()}
    login = o.cookies_browser or ("your cookies.txt" if o.cookies_file else "none")
    lines = [
        f"Grab {__version__} · yt-dlp {yt_dlp.version.__version__} · gallery-dl {version('gallery-dl')} · "
        f"macOS {platform.mac_ver()[0] or platform.platform()} ({platform.machine()})",
        f"Link: {job.url}",
        f"Title: {job.title or '-'}   Site: {job.site}",
        f"Status: {job.status}{f' ({job.stage})' if job.stage else ''}   Tool: {job.tool or '-'}   Auto-fix: {job.strategy or '-'}",
        f"Added {when(job.created)} · started {when(job.started)} · ended {when(job.finished)}",
        f"Options: mode {o.mode}, quality {o.quality}, container {o.container}, compatible {'on' if o.compat else 'off'}, "
        f"smart {'on' if o.smart else 'off'}, polite {'on' if o.polite else 'off'}, aria2 {'on' if o.aria2 else 'off'}"
        + (f", clip {o.clip}" if o.clip else "") + (f", items {o.items}" if o.items else ""),
        f"Login: {login}" + (f"   Referer: {o.referer}" if o.referer else "") + (f"   Headers: {headers}" if headers else ""),
        f"Saving to: {o.out_dir}",
    ]
    if job.files:
        lines.append("Files: " + ", ".join(job.files))
    lines += ["", "Error:", job.error or "-", "", f"Log (last {len(job.log)} lines):", *job.log]
    return "\n".join(lines)


def tool_status() -> dict:
    return {
        "yt-dlp": yt_dlp.version.__version__,
        "gallery-dl": bool(GALLERY_DL),
        "aria2c": bool(ARIA2C),
        "ffmpeg": bool(FFMPEG),
    }
