"""List what a subreddit, profile, channel, playlist or gallery holds, without downloading any of it.

The picker in the GUI and `grab --list` show these, and only what you pick gets downloaded. The routing
follows run_job: gallery-dl for profiles and galleries (and "Images"), yt-dlp for playlists and channels,
then the other one and Grab's page extractor when the first can't.

Each engine returns every entry from the first one up to the page asked for (plus one, to know whether
there is more); list_items() cuts the page out. An entry is
    {url, page, kind: "image"|"video"|"audio"|"file"|"post", thumb, title, w, h, size, duration, ext, name, n}
where `page` is the post it came from (url == page: a web page Grab has to open to find the file) and `n` is
the number `grab -i` knows it by (None when --items can't single it out).
"""

from __future__ import annotations

import html
import json
import re
import subprocess
import urllib.parse

import yt_dlp
from yt_dlp.utils import unsmuggle_url

from . import core
from .core import Options, classify, friendly_name, login_for, needs_login, prefers_gallery, site_folder, unwrap_url
from .extract import extract_media, is_threads_url, resolve_file_host, strip_byte_range

IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "avif", "heic", "heif", "bmp", "tif", "tiff"}
VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "mkv", "avi", "flv", "ts", "m3u8", "mpd", "ogv"}
AUDIO_EXTS = {"mp3", "m4a", "aac", "ogg", "opus", "wav", "flac", "wma"}

PAGE_SIZE = 60
MAX_COUNT = 5000
GALLERY_TIMEOUT = 120


def kind_of(ext: str, fallback: str = "file") -> str:
    ext = (ext or "").lower()
    return "image" if ext in IMAGE_EXTS else "video" if ext in VIDEO_EXTS else "audio" if ext in AUDIO_EXTS else fallback


def _entry(url: str, kind: str, page: str, *, thumb="", title="", w=None, h=None, size=None, duration=None,
           ext="", name="") -> dict:
    title = " ".join(str(title or "").split())[:200]
    return {"url": url, "page": page, "kind": kind, "thumb": thumb if str(thumb).startswith(("http://", "https://")) else "",
            "title": title, "w": _int(w), "h": _int(h), "size": _int(size), "duration": _number(duration),
            "ext": (ext or "").lower(), "name": name, "n": None}


def _number(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _int(v) -> int | None:
    v = _number(v)
    return int(v) if v else None


def _first_str(*values) -> str:
    return next((v for v in values if isinstance(v, str) and v.strip()), "")


# ---------------------------------------------------------------------------
# gallery-dl: `gallery-dl -j` prints what it would download, one message per item
# ---------------------------------------------------------------------------

_URL, _QUEUE, _ERROR = 3, 6, -1


def _gallery_json(url: str, o: Options, limit: int) -> tuple[str, str, int]:
    """(stdout, stderr, exit code) of `gallery-dl -j` for the first `limit` items of this link."""
    if not core.GALLERY_DL:
        raise RuntimeError("gallery-dl is not installed")
    # --range counts files and --child-range counts linked posts (Imgur albums, Redgifs…): both need a limit
    cmd = [core.GALLERY_DL, "-j", "--range", f"1-{limit}", "--child-range", f"1-{limit}",
           "-o", f"user-agent={core.USER_AGENT}", *core.gallery_filter_args(o, url)]
    if o.referer:
        cmd += ["-o", f"headers.Referer={o.referer}"]
    with login_for(o) as (cookie_file, browser):
        if browser:
            cmd += ["--cookies-from-browser", f"{browser[0]}:{browser[1]}" if browser[1] else browser[0]]
        if cookie_file:
            cmd += ["--cookies", cookie_file]
        cmd.append(url)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=GALLERY_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RuntimeError("the site took too long to answer (timed out)") from None
    return r.stdout, r.stderr, r.returncode


def _gallery_messages(stdout: str) -> list[list]:
    """The messages: one JSON array normally, one message per line with the `output.jsonl` setting."""
    try:
        data = json.loads(stdout)
    except ValueError:
        data = []
        for line in stdout.splitlines():
            try:
                data.append(json.loads(line))
            except ValueError:
                continue
    return [m for m in data if isinstance(m, list) and len(m) >= 2] if isinstance(data, list) else []


def _gallery_raw(url: str, o: Options, limit: int, depth: int = 0) -> list[list]:
    """The link's file and linked-post messages, following a profile that only points at its own sub-pages."""
    out, err, code = _gallery_json(url, o, limit)
    messages = _gallery_messages(out)
    found = [m for m in messages if m[0] in (_URL, _QUEUE) and len(m) >= 3 and isinstance(m[1], str) and isinstance(m[2], dict)]
    if not found:
        site = site_folder(url).lower()
        for m in messages:
            if m[0] == _ERROR and isinstance(m[1], dict):
                what, msg = str(m[1].get("error") or ""), str(m[1].get("message") or "").strip().strip("\"'")
                if what.startswith("Auth"):
                    msg = f"login required ({what}) {msg}".strip()
                raise RuntimeError(f"[{site}] {msg or what or 'gallery-dl failed'}")
        if code != 0:
            lines = [x for x in err.splitlines() if x.strip()]
            line = next((x for x in reversed(lines) if "error" in x.lower()), lines[-1] if lines else f"exit {code}")
            raise RuntimeError(line.replace("[gallery-dl][error] ", "").replace("[error] ", " ").strip())
        return []
    # "bsky.app/profile/x" (and X, Instagram, Pixiv… profiles) only answers with its /media or /timeline page:
    # a linked post with no metadata of its own. List that page instead.
    if depth < 2 and all(m[0] == _QUEUE and set(m[2]) <= {"category", "subcategory"} for m in found):
        deeper: list[list] = []
        for m in found[:4]:
            deeper += _gallery_raw(m[1], o, limit, depth + 1)
            if len(deeper) >= limit:
                break
        return deeper
    return found


def _reddit_media(meta: dict) -> dict:
    """Per-picture details of a gallery post (a crosspost keeps them in the original)."""
    parents = meta.get("crosspost_parent_list") or []
    return meta.get("media_metadata") or (parents[-1].get("media_metadata") if parents else None) or {}


def _about_320(sizes: list, width_key: str, url_key: str) -> str:
    sizes = [s for s in sizes if isinstance(s, dict) and s.get(url_key)]
    pick = next((s for s in sizes if (s.get(width_key) or 0) >= 320), sizes[-1] if sizes else None)
    return html.unescape(pick[url_key]) if pick else ""


def _gallery_entry(message: list, source: str) -> dict | None:
    code, url, meta = message[0], message[1], message[2]
    reddit = meta.get("category") == "reddit"
    permalink = "https://www.reddit.com" + meta["permalink"] if reddit and meta.get("permalink") else ""
    ytdl = url.startswith("ytdl:")
    if ytdl:
        url = permalink or url[5:]  # the post link, so yt-dlp joins Reddit's separate picture and sound
    if not url.startswith(("http://", "https://")):
        return None  # e.g. "text:" (a text post saved as a file)

    ext = str(meta.get("extension") or core._ext(url)).lower()
    if code == _QUEUE:
        kind, page, ext = "post", permalink or url, ""
    elif ytdl:
        kind, page, ext = "video", url, ext or "mp4"
    else:
        kind, page = kind_of(ext), permalink or source

    w, h = meta.get("width") or meta.get("image_width"), meta.get("height") or meta.get("image_height")
    duration = meta.get("duration")
    thumb = ""
    if reddit:
        one = _reddit_media(meta).get(str(meta.get("filename") or "")) or {}
        if code == _URL and one:  # one picture of a gallery: its own preview and size, not the first picture's
            full = one.get("s") or {}
            w, h = w or full.get("x"), h or full.get("y")
            thumb = _about_320(one.get("p") or [], "x", "u")
        elif code == _QUEUE or not meta.get("num"):
            images = ((meta.get("preview") or {}).get("images") or [{}])[0]
            full = images.get("source") or {}
            w, h = w or full.get("width"), h or full.get("height")
            thumb = _about_320(images.get("resolutions") or [], "width", "url") or html.unescape(full.get("url") or "")
        video = (meta.get("secure_media") or meta.get("media") or {}).get("reddit_video") or {}
        duration = duration or video.get("duration")
    else:
        sizes = meta.get("image_urls") if isinstance(meta.get("image_urls"), dict) else {}  # Pixiv
        thumb = _first_str(meta.get("preview_url"), meta.get("preview_file_url"), sizes.get("square_medium"),
                           meta.get("sample_url"), meta.get("display_url") if kind == "video" else "",
                           meta.get("thumbnail") if kind == "video" else "")
        if thumb.startswith("//"):
            thumb = "https:" + thumb
    if not thumb and kind == "image":
        thumb = url
        p = urllib.parse.urlsplit(url)
        if p.hostname == "pbs.twimg.com" and "name=" in p.query:
            thumb = url.replace("name=orig", "name=small")

    title = _first_str(meta.get("title"), meta.get("content"), meta.get("description"), meta.get("filename"))
    if re.fullmatch(r"[0-9a-fA-F]{16,}", title):
        title = ""  # a file hash (boorus) says nothing; the picker shows the size instead
    if title and reddit and code == _URL and meta.get("num"):
        title = f"{title} ({meta['num']})"
    name = f"{meta['filename']}.{ext}" if code == _URL and not ytdl and ext and meta.get("filename") else ""
    return _entry(url, kind, page, thumb=thumb, title=title, w=w, h=h,
                  size=meta.get("filesize") or meta.get("file_size") or meta.get("size"),
                  duration=duration, ext=ext, name=name)


def _list_gallery(url: str, o: Options, limit: int) -> dict:
    entries, number, tags = [], 0, ""
    for message in _gallery_raw(url, o, limit):
        tags = tags or str(message[2].get("search_tags") or "")
        e = _gallery_entry(message, url)
        if message[0] == _URL:
            number += 1  # what --range (grab -i) counts: files, not linked posts
        if e:
            e["n"] = number if message[0] == _URL else None
            entries.append(e)
    # a booru search is "landscape (safebooru.org)", not "index.php"
    return {"title": f"{tags} ({site_folder(url)})" if tags else friendly_name(url), "entries": entries, "loose": True}


# ---------------------------------------------------------------------------
# yt-dlp: a "flat" playlist reads the list of videos without opening each one
# ---------------------------------------------------------------------------

class _Quiet:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def _ytdlp_entry(e: dict, source: str) -> dict | None:
    formats = e.get("formats") or []
    if e.get("_type") in ("url", "url_transparent"):
        url = e.get("url") or e.get("webpage_url")
        page = url
    else:  # several videos found inside one page: their own file, with that page as Referer
        url = e.get("url") or (formats[-1].get("url") if formats else None) or e.get("webpage_url")
        page = source if url != e.get("webpage_url") else url
    if not url or not url.startswith(("http://", "https://")):
        return None
    ext = core._ext(url)
    if kind_of(ext) != "file":  # a media file is fetched as it is: drop yt-dlp's "#__youtubedl_smuggle=" notes
        clean = unsmuggle_url(url)[0]
        url, page = clean, clean if page == url else page
    ie = str(e.get("ie_key") or e.get("extractor_key") or "")
    kind = kind_of(ext, "audio" if ie.startswith(("Soundcloud", "Bandcamp")) else "video")
    if kind == "file":
        kind = "video"
    thumbs = [t for t in e.get("thumbnails") or [] if t.get("url")]
    return _entry(url, kind, page, thumb=e.get("thumbnail") or (thumbs[-1]["url"] if thumbs else ""),
                  title=e.get("title") or urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]),
                  size=e.get("filesize") or e.get("filesize_approx"), duration=e.get("duration"), ext=ext)


def _list_ytdlp(url: str, o: Options, limit: int) -> dict:
    params = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist",
              "playlistend": limit, "noplaylist": False, "socket_timeout": 30, "logger": _Quiet()}
    if o.referer:
        params["http_headers"] = {"Referer": o.referer}
    entries: list[dict] = []
    nested, position = False, 0
    with login_for(o) as (cookie_file, browser):
        if browser:
            params["cookiesfrombrowser"] = browser
        if cookie_file:
            params["cookiefile"] = cookie_file
        with yt_dlp.YoutubeDL(params) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise RuntimeError("nothing found at this link")
            if info.get("entries") is None:  # one video, not a list
                e = _entry(url, "video", url, thumb=info.get("thumbnail") or "", title=info.get("title"),
                           duration=info.get("duration"))
                e["n"] = 1
                return {"title": info.get("title") or friendly_name(url), "entries": [e], "single": True}

            def walk(node: dict, depth: int):
                nonlocal nested, position
                for e in node.get("entries") or []:
                    if len(entries) >= limit:
                        return
                    if not e:
                        position += 1  # an unavailable video still has its place in the playlist
                        continue
                    key = str(e.get("ie_key") or e.get("extractor_key") or "")
                    link = str(e.get("url") or e.get("webpage_url") or "")
                    if e.get("entries") is not None:  # a channel's tab, already listed
                        nested = True
                        walk(e, depth + 1)
                    elif depth < 2 and link and (e.get("_type") == "playlist" or key.endswith(("Tab", "Playlist"))):
                        nested = True
                        try:
                            walk(ydl.extract_info(link, download=False) or {}, depth + 1)
                        except Exception as err:  # noqa: BLE001 - one broken tab shouldn't hide the others
                            core.log.info("listing: skipped %s: %s", link, err)
                    else:
                        position += 1
                        item = _ytdlp_entry(e, url)
                        if item:
                            item["n"] = position
                            entries.append(item)

            walk(info, 0)
    return {"title": info.get("title") or friendly_name(url), "entries": entries, "nested": nested}


# ---------------------------------------------------------------------------
# Grab's page extractor
# ---------------------------------------------------------------------------

def _list_page(url: str, o: Options, limit: int) -> dict:
    with login_for(o) as (cookie_file, _browser):
        res = extract_media(
            url, mode=o.mode, cookie_file=cookie_file, referer=o.referer,
            proxy=o.proxy_url, force_browser=o.deep_extract, upgrade_images=o.upgrade_images,
        )
    if res.drm and not res.items:
        raise RuntimeError(f"{res.drm} — Grab can't download DRM-protected streams.")
    if not res.items:
        raise RuntimeError(res.error or "nothing found at this link")
    entries = []
    for n, it in enumerate(res.items[:limit], 1):
        link = (it.fallback_url or url) if it.dash_xml else it.url
        kind = "post" if link == url else {"stream": "video"}.get(it.kind, it.kind)
        ext = (it.ext or core._ext(link)).lower()
        tail = urllib.parse.unquote(urllib.parse.urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1])
        e = _entry(
            link, kind, url,
            thumb=link if kind == "image" else "",
            title=it.title or tail,
            w=it.width or None,
            h=it.height or None,
            size=it.size,
            ext=ext,
        )
        e["n"] = n
        entries.append(e)
    return {"title": res.title or friendly_name(url), "entries": entries, "site": res.site, "loose": True}


# ---------------------------------------------------------------------------

def list_items(url: str, o: Options, start: int = 0, count: int = PAGE_SIZE) -> dict:
    """What the link holds: {kind: "list"|"single", source, title, site, next, nested, items}.
    "single" means there is nothing to choose between. `next` is the start of the following page, or None."""
    url = strip_byte_range(unwrap_url(url.strip()))
    if not url.startswith(("http://", "https://")):
        raise RuntimeError("only http(s) links can be listed")
    start, count = max(0, int(start or 0)), max(1, min(MAX_COUNT, int(count or PAGE_SIZE)))
    limit = start + count + 1

    gallery_first = prefers_gallery(url) or o.mode == "images"
    if core._ext(url) in core.DIRECT_EXTS and not prefers_gallery(url):
        found = {"title": friendly_name(url), "entries": [_entry(url, kind_of(core._ext(url)), url, ext=core._ext(url))], "single": True}
    else:
        if is_threads_url(url) or (resolve_file_host(url) and not gallery_first):
            engines = [_list_page]
        elif gallery_first:
            engines = [_list_gallery, _list_ytdlp, _list_page]
        else:
            engines = [_list_ytdlp, _list_gallery, _list_page]
        found, errors = None, []
        for engine in engines:
            try:
                found = engine(url, o, limit)
                break
            except Exception as e:  # noqa: BLE001 - try the next engine
                msg = core._clean_err(e)
                errors.append(msg)
                # a missing page, or one that wants a login, won't be better with another engine - and the page
                # extractor would "find" a login page's logos
                if classify(msg) in ("gone", "bot", "login") or (gallery_first and engine is _list_gallery and needs_login(msg)):
                    break
        if found is None:
            raise RuntimeError(errors[0] if errors else "nothing found at this link")

    entries = found["entries"]
    page = entries[start:start + count]
    for i, e in enumerate(page, start + 1):
        e["id"] = str(i)
    # "single": yt-dlp says it's one video, or a gallery/page link turned out to hold one thing (imgur.com/abc).
    # A channel or playlist with one video in it is still a list.
    single = start == 0 and bool(found.get("single") or (found.get("loose") and len(entries) == 1))
    return {"kind": "single" if single else "list", "source": url, "title": found.get("title") or friendly_name(url),
            "site": found.get("site") or site_folder(url), "nested": bool(found.get("nested")),
            "next": start + count if len(entries) > start + count else None, "items": page}
