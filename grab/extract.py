"""Content extractors for Threads, dynamic pages, embedded players, and multi-file links."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import html as html_lib
import json
from pathlib import Path
import re
import threading
import urllib.parse

from curl_cffi import requests as cf_requests

from .browser import SniffResult, _parse_netscape_cookies, sniff_page

_CHROME_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_THREADS_HOSTS = ("threads.com", "threads.net")

_VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "mkv", "flv", "avi", "ts", "ogv"}
_AUDIO_EXTS = {"mp3", "m4a", "aac", "ogg", "opus", "flac", "wav"}
_STREAM_EXTS = {"m3u8", "mpd", "f4m"}
_FILE_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "zst", "iso", "dmg", "pkg", "exe", "msi",
    "apk", "apks", "xapk", "ipa", "deb", "rpm", "appimage", "pdf", "epub", "mobi", "azw3", "fb2", "djvu",
    "cbz", "cbr", "torrent", "bin", "img", "safetensors", "ckpt", "gguf", "onnx", "pt", "pth",
    "parquet", "jsonl", "srt", "vtt", "ass", "ttf", "otf", "woff2",
}
_IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "avif", "heic"}

_SKIP_IFRAME_HOSTS = (
    "googlesyndication.com", "doubleclick.net", "googletagmanager.com", "google-analytics.com",
    "recaptcha.net", "hcaptcha.com", "challenges.cloudflare.com", "connect.facebook.net",
    "popads.net", "popcash.net", "propellerads.com", "exoclick.com", "juicyads.com",
    "trafficjunky.net", "hilltopads.net", "adsterra.com", "clickadu.com", "tsyndicate.com",
    "realsrv.com", "taboola.com", "outbrain.com", "amazon-adsystem.com", "adnxs.com",
)

_AD_HOSTS_RE = re.compile(
    r"(^|\.)(doubleclick\.net|googlesyndication\.com|imasdk\.googleapis\.com|adnxs\.com|moatads\.com|"
    r"spotxchange\.com|springserve\.com|innovid\.com|teads\.tv|2mdn\.net|taboola\.com|outbrain\.com|"
    r"amazon-adsystem\.com|popads\.net|popcash\.net|propellerads\.com|exoclick\.com|juicyads\.com|"
    r"rlcdn\.com|trafficjunky\.net|hilltopads\.net|adsterra\.com|clickadu\.com|tsyndicate\.com|realsrv\.com)$",
    re.IGNORECASE,
)
_AD_PATH_RE = re.compile(r"(/vast\b|/vmap\b|preroll|midroll|postroll|/ads/|storyboard|trickplay|\.bif(\?|$))", re.IGNORECASE)
_PREVIEW_HINT_RE = re.compile(r"(?:^|[/._-])(preview|teaser|trailer|hover|sample|thumb|thumbnail|poster|promo|intro|bumper)(?:[/._-]|$|\d)", re.IGNORECASE)
_ICON_IMG_RE = re.compile(r"(?:^|[/._-])(favicon|avatar_default|default_avatar|sprite|spacer|blank|pixel|1x1|transparent|tracking|beacon|emoji|twemoji|badge|loader|spinner)(?:[/._-]|$|\d)", re.IGNORECASE)
_BAD_TITLE_RE = re.compile(r"^(?:just a moment\.{0,3}|attention required!?|please wait\.{0,3}|loading\.{0,3}|redirecting\.{0,3}|embed|player|video player|watch|untitled|home|index)$", re.IGNORECASE)

_MEDIA_URL_RE = re.compile(
    r"""(https?:(?:\\/|/){2}[^"'<>\s\\]+?\.(?:m3u8|mpd|mp4|webm|mov|m4a|mp3)(?:\?[^"'<>\s\\]*)?|"""
    r"""(?<=["'=])//[^"'<>\s\\]+\.[^"'<>\s\\]+?\.(?:m3u8|mpd|mp4|webm|mov|m4a|mp3)(?:\?[^"'<>\s\\]*)?)""",
    re.IGNORECASE,
)
_ENCODED_MEDIA_RE = re.compile(
    r"""(https?%3A%2F%2F[^"'<>\s&\\]+?\.(?:m3u8|mpd|mp4|webm|mov|m4a|mp3)(?:%3F[^"'<>\s&\\]*)?)""",
    re.IGNORECASE,
)
_PLAYER_KEY_RE = re.compile(
    r"""["'](?:hlsUrl|dashUrl|mp4Url|streamUrl|manifestUrl|videoUrl|video_url|contentUrl|"""
    r"""playback_url|playable_url|playable_url_quality_hd|hls|dash|stream|playlist|source|"""
    r"""mediaUrl|media_url|videoSrc|audioSrc|mp3|mp3Url|downloadUrl|download_url|fallbackUrl|"""
    r"""hd_src|sd_src|file|src)["']\s*:\s*["']"""
    r"""((?:https?:|/)[^"'\s<>\\]+?\.(?:m3u8|mpd|mp4|webm|mov|m4a|mp3)(?:\?[^"'\s<>\\]*)?|https?:[^"']+)["']""",
    re.IGNORECASE,
)
_ATOB_RE = re.compile(r"""atob\(\s*["']([A-Za-z0-9+/=]{16,})["']\s*\)""")
_TAG_ATTR_RE = re.compile(r"""([a-zA-Z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
_PACKER_RE = re.compile(
    r"""eval\(\s*function\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*[dr]\s*\).*?return\s+p\s*\}\s*\(\s*"""
    r"""(['"])((?:\\.|(?!\1).)*)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['"])((?:\\.|(?!\5).)*)\5\.split\(\s*['"]\|['"]\s*\)""",
    re.DOTALL,
)
_HEX_ESC_RE = re.compile(r"\\x([0-9a-fA-F]{2})")


@dataclass
class ExtractedItem:
    """A single downloadable media stream, video, audio, image, or file discovered on a page."""

    url: str
    kind: str  # "stream" | "video" | "audio" | "image" | "file"
    title: str = ""
    ext: str = ""
    dash_xml: str = ""
    fallback_url: str = ""
    headers: dict = field(default_factory=dict)
    archive_id: str = ""
    size: int = 0
    width: int = 0
    height: int = 0


@dataclass
class ExtractionResult:
    """Full extraction output returned by Grab's built-in extractors and browser sniffer."""

    url: str
    site: str = ""
    title: str = ""
    items: list[ExtractedItem] = field(default_factory=list)
    cookies_text: str = ""
    drm: str = ""
    live: bool = False
    is_direct_content: bool = False
    status: int = 0
    error: str = ""
    captcha: bool = False       # the site showed a "prove you're human" page instead of the real one
    thumb_only: bool = False    # there is a video here, but all that was found of it is its picture
    posters: set[str] = field(default_factory=set)  # the pictures that stand for a video on this page


CAPTCHA = "This site asks you to prove you're human (a captcha), so nothing was saved."
THUMB_ONLY = "There is a video here, but Grab only found its thumbnail, so nothing was saved."

_WALL_TITLE_RE = re.compile(r"<title[^>]*>\s*(?:just a moment\b|attention required!|verify(?:ing)? (?:that )?you(?:'re| are) (?:a )?human|"
                            r"are you (?:a )?(?:robot|human)|robot check|security check\s*<|captcha\s*<|access to this page has been denied|"
                            r"ddos-guard|pardon our interruption)", re.IGNORECASE)
_WALL_RE = re.compile(r"_cf_chl_opt|/cdn-cgi/challenge-platform/[^\"']*orchestrate|geo\.captcha-delivery\.com|px-captcha|"
                      r"_Incapsula_Resource|sucuri_cloudproxy_js|awsWafCookieDomainList", re.IGNORECASE)
_CAPTCHA_RE = re.compile(r"cf-turnstile|challenges\.cloudflare\.com|h-captcha|hcaptcha\.com|g-recaptcha|recaptcha/(?:api|enterprise)\.js|"
                         r"captcha|unusual traffic|verify (?:that )?you(?:'re| are) (?:a )?human", re.IGNORECASE)


def captcha_wall(status: int, headers: dict | None, html: str) -> bool:
    """Is this a "prove you're human" page instead of the one that was asked for? A captcha *on* a normal page (under
    a comment form, say) doesn't count: that page has its content."""
    if str((headers or {}).get("cf-mitigated") or "").lower() == "challenge":
        return True
    head = (html or "")[:300_000]
    if not head:
        return False
    if _WALL_TITLE_RE.search(head):
        return True
    refused = status in (401, 403, 405, 429, 503)
    return bool((refused or len(head) < 20_000) and _WALL_RE.search(head)) or bool(refused and _CAPTCHA_RE.search(head))


_VIDEO_PAGE_RE = re.compile(r"(?:^|[/_.-])(?:watch|videos?|clips?|reels?|shorts|embed)(?:/[^/]|[-_]?\d{3,}|\.(?:php|html?|aspx?)$)", re.IGNORECASE)


def is_video_link(url: str) -> bool:
    """Does the address alone say "a video's own page"? (/watch?v=..., /video/123, /reel/...; the extension's
    videoAddress() has the same idea.) Not a picture's or a file's own address."""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if p.scheme not in ("http", "https") or _ext_of(url) in _IMAGE_EXTS:
        return False
    if host == "youtu.be":
        return len(p.path) > 5
    if host == "vimeo.com" and re.match(r"/\d+", p.path):
        return True
    if host.endswith("reddit.com") or "/wiki/" in p.path:   # r/videos is a name, not a video
        return False
    return bool(_VIDEO_PAGE_RE.search(p.path)
                or (re.search(r"/(?:watch|videos?|clip)/?$", p.path, re.IGNORECASE) and re.search(r"(?:^|&)(?:v|id|video|clip)=", p.query)))


def _host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")


def _ext_of(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.lower()
    tail = path.rsplit("/", 1)[-1]
    if "." not in tail:
        return ""
    return tail.rsplit(".", 1)[-1]


def is_threads_url(url: str) -> bool:
    """Return True for threads.com or threads.net URLs."""
    host = _host_of(url)
    return host in _THREADS_HOSTS or host.endswith((".threads.com", ".threads.net"))


def threads_post_code(url: str) -> str:
    """Extract post shortcode from a Threads post URL, or empty string."""
    parts = [p for p in urllib.parse.urlsplit(url).path.split("/") if p]
    for i, part in enumerate(parts):
        if part in ("post", "t") and i + 1 < len(parts):
            return parts[i + 1]
    return ""


def strip_byte_range(url: str) -> str:
    """Strip CDN byte-range query parameters (bytestart, byteend, range) from signed media URLs."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    filtered = [(k, v) for k, v in q if k.lower() not in ("bytestart", "byteend", "range")]
    if len(filtered) == len(q):
        return url
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(filtered)))


_PAGE_ASSET_EXTS = {"js", "mjs", "css", "map", "woff", "woff2", "ttf", "otf", "eot", "svg", "ico"}
_NOT_VIDEO_EXTS = _PAGE_ASSET_EXTS | _IMAGE_EXTS | {
    "html", "htm", "xhtml", "php", "asp", "aspx", "jsp", "vtt", "srt", "ass", "txt", "pdf", "json", "xml",
}


def _is_page_asset(url: str) -> bool:
    """A page's own scripts, styles and fonts, and Meta's static bundle (/rsrc.php/: UI sounds and animations).
    Never the media itself, however a player config names them."""
    if re.search(r"(^|\.)redditstatic\.com$", urllib.parse.urlsplit(url).hostname or "", re.I):   # Reddit's own avatars and icons
        return True
    return _ext_of(url) in _PAGE_ASSET_EXTS or "/rsrc.php/" in urllib.parse.urlsplit(url).path


def _is_ad_url(url: str) -> bool:
    """True for known ad networks, VAST/VMAP tags, prerolls, and video scrubbing storyboards."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return bool(_AD_HOSTS_RE.search(host) or _AD_PATH_RE.search(url))


def _is_video_candidate(url: str) -> bool:
    """Reject images, webpages, scripts, subtitles, and ads accidentally matched by generic player keys."""
    if _is_page_asset(url) or _is_ad_url(url):
        return False
    ext = _ext_of(url)
    if ext in _NOT_VIDEO_EXTS:
        return False
    return True


def sniff_image_ext(head: bytes) -> str:
    """The extension an image file's first bytes give it ("" when they don't look like a raster image)."""
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"hevx", b"mif1", b"msf1"):
            return "heic"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tif"
    return ""


def sniff_media_ext(head: bytes) -> str:
    """The extension a media file's first bytes give it ("" when they don't look like audio or video)."""
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevx", b"mif1", b"msf1", b"avif", b"avis"):
            return ""  # pictures share the container
        return "mov" if brand == b"qt  " else "m4a" if brand in (b"M4A ", b"M4B ") else "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm" if b"webm" in head[:64] else "mkv"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"FLV\x01":
        return "flv"
    if head[:4] == b"RIFF":
        return {b"AVI ": "avi", b"WAVE": "wav"}.get(head[8:12], "")
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return "aac" if head[1] & 0x06 == 0 else "mp3"   # ADTS (AAC) or an MPEG audio frame
    if len(head) > 188 and head[0] == 0x47 and head[188] == 0x47:
        return "ts"
    return ""


def missing_media_ext(name: str, head: bytes) -> str:
    """The extension to add to a finished download whose name has none ("Episode 3", "abc123"): what it turned out to be."""
    if Path(name).suffix.lower().lstrip(".") in (_VIDEO_EXTS | _AUDIO_EXTS | _IMAGE_EXTS):
        return ""
    return sniff_media_ext(head) or sniff_image_ext(head)


def correct_media_ext(name: str, head: bytes) -> str | None:
    """Return a corrected filename when a downloaded image/media file has no extension or a mismatched image extension
    (e.g. a CDN returned WebP or AVIF bytes for a '.jpg' link). Returns None when the name already matches."""
    cur_ext = Path(name).suffix.lower().lstrip(".")
    if not cur_ext or cur_ext not in (_VIDEO_EXTS | _AUDIO_EXTS | _IMAGE_EXTS):
        guessed = sniff_media_ext(head) or sniff_image_ext(head)
        return f"{name}.{guessed}" if guessed else None
    if cur_ext in _IMAGE_EXTS:
        real = sniff_image_ext(head)
        norm_cur = {"jpeg": "jpg", "tiff": "tif", "heif": "heic"}.get(cur_ext, cur_ext)
        if real and real != norm_cur:
            return str(Path(name).with_suffix(f".{real}"))
    return None


def not_media_reason(name: str, head: bytes, size: int) -> str:
    """Why a downloaded file named like a video, a sound or a picture isn't one ("" when it may well be): it came
    back empty, or as text - an error message, a web page, JSON - which is what an expired or login-only link sends."""
    ext = Path(name).suffix.lower().lstrip(".")
    if ext not in (_VIDEO_EXTS | _AUDIO_EXTS | _IMAGE_EXTS):
        return ""
    if size == 0:
        return "The server sent an empty file (the link may have expired, or the site only gives it to the browser)"
    if ext in _VIDEO_EXTS and sniff_image_ext(head) not in ("", "gif"):
        return "The server sent a picture (the video's thumbnail) instead of the video"
    if sniff_media_ext(head) or sniff_image_ext(head) or head[:4] == b"RIFF":
        return ""
    text = head.lstrip()[:200]
    if not text:
        return "The server sent an empty file (the link may have expired, or the site only gives it to the browser)"
    printable = sum(32 <= b < 127 or b in (9, 10, 13) for b in text) / len(text)
    if printable > 0.95 and size < 2 * 1024 * 1024:
        what = ("a web page" if text.lower().startswith((b"<!doctype", b"<html", b"<head", b"<body")) else
                "an error message (JSON)" if text[:1] in (b"{", b"[") else
                "a playlist, not the file" if text.startswith(b"#EXTM3U") else "a text message")
        return f"The server sent {what} instead of the file (the link may have expired, or it needs your login)"
    return ""


def upgrade_image_url(url: str, _depth: int = 0) -> str | None:
    """Upgrade resized/proxy/thumbnail CDN image URLs to full-resolution originals.
    Returns the upgraded URL or None when unchanged. Callers should keep the original URL as fallback."""
    if _depth > 2 or not url or not url.startswith(("http://", "https://")):
        return None
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    path = p.path or ""
    q = urllib.parse.parse_qs(p.query, keep_blank_values=True)

    # 1. Next.js /_next/image?url=...&w=384&q=75 -> unwrap target image
    if path.startswith("/_next/image") and q.get("url"):
        inner = urllib.parse.unquote(q["url"][0])
        target = urllib.parse.urljoin(f"{p.scheme}://{p.netloc}", inner)
        if target.startswith(("http://", "https://")) and target != url:
            return upgrade_image_url(target, _depth + 1) or target

    # 2. Cloudflare Image Resizing /cdn-cgi/image/<opts>/<target>
    m_cf = re.match(r"^/cdn-cgi/image/[^/]+/(.+)$", path)
    if m_cf:
        rest = m_cf.group(1)
        if rest.startswith(("http://", "https://")):
            target = rest + (f"?{p.query}" if p.query else "")
        else:
            target = urllib.parse.urljoin(f"{p.scheme}://{p.netloc}/", rest.lstrip("/")) + (f"?{p.query}" if p.query else "")
        if target != url:
            return upgrade_image_url(target, _depth + 1) or target

    # 3. Substack image fetch proxy
    if host.endswith("substackcdn.com") and "/image/fetch/" in path:
        m_sub = re.search(r"/(https?(?:%3A|:)(?:%2F|/){2}.+)$", path, re.IGNORECASE)
        if m_sub:
            target = urllib.parse.unquote(m_sub.group(1))
            if target.startswith(("http://", "https://")) and target != url:
                return target

    # 4. Wikimedia / Wikipedia thumbnails -> full original (for non-SVG images)
    if host == "upload.wikimedia.org" and "/thumb/" in path:
        m_wk = re.match(r"^(/wikipedia/[^/]+)/thumb/(.+)/[^/]+$", path)
        if m_wk and not m_wk.group(2).lower().endswith(".svg"):
            return urllib.parse.urlunsplit(p._replace(path=f"{m_wk.group(1)}/{m_wk.group(2)}", query=""))

    # 5. Fandom / Wikia scale-to-width-down / window-crop -> full /revision/latest
    if host.endswith((".wikia.nocookie.net", ".fandom.com")) and "/revision/latest/" in path:
        base_path = path.split("/revision/latest/", 1)[0] + "/revision/latest"
        return urllib.parse.urlunsplit(p._replace(path=base_path, query=""))

    # 6. Pinterest thumbnails -> originals
    if host == "i.pinimg.com":
        m_pin = re.match(r"^/(?:75x75_RS|170x|236x|474x|564x|600x315|736x|1200x)/(.+)$", path)
        if m_pin:
            return urllib.parse.urlunsplit(p._replace(path="/originals/" + m_pin.group(1), query=""))

    # 7. Imgur 1-letter size suffix thumbnails (s/b/t/m/l/h) -> full original
    if host == "i.imgur.com":
        m_im = re.match(r"^/([A-Za-z0-9]{7}|[A-Za-z0-9]{5})[sbtmlh]\.(jpe?g|png|webp|gif)$", path, re.IGNORECASE)
        if m_im:
            return urllib.parse.urlunsplit(p._replace(path=f"/{m_im.group(1)}.{m_im.group(2)}", query=""))

    # 8. WordPress Jetpack Photon (i0..i3.wp.com) & /wp-content/uploads/...-WxH.ext
    if re.match(r"^i[0-3]\.wp\.com$", host) and path.count("/") >= 2:
        inner = "https://" + path.lstrip("/")
        cleaned_q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
                     if k.lower() not in ("w", "h", "resize", "fit", "crop", "quality", "ssl", "strip")]
        target = inner + (f"?{urllib.parse.urlencode(cleaned_q)}" if cleaned_q else "")
        return upgrade_image_url(target, _depth + 1) or target
    if "/wp-content/uploads/" in path:
        new_path = re.sub(r"-\d{2,4}x\d{2,4}(\.(?:jpe?g|png|webp|gif|avif))$", r"\1", path, flags=re.IGNORECASE)
        if new_path != path:
            return urllib.parse.urlunsplit(p._replace(path=new_path))

    # 9. Shopify CDN resize suffix & ?width=
    if host == "cdn.shopify.com" or "/cdn/shop/files/" in path or "/cdn/shop/products/" in path:
        new_path = re.sub(
            r"_(?:pico|icon|thumb|small|compact|medium|large|grande|\d{2,4}x\d{0,4}(?:_crop_\w+)?)(\.(?:jpe?g|png|webp|gif|avif))$",
            r"\1", path, flags=re.IGNORECASE,
        )
        cleaned_q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
                     if k.lower() not in ("width", "height")]
        new_q = urllib.parse.urlencode(cleaned_q)
        if new_path != path or new_q != p.query:
            return urllib.parse.urlunsplit(p._replace(path=new_path, query=new_q))

    # 10. Google / Blogger / YouTube avatars & photos -> =s0 / /s0/
    if re.search(r"(^|\.)(googleusercontent\.com|bp\.blogspot\.com|ggpht\.com)$", host):
        new_path = re.sub(r"=[whs]\d+[^/?#]*$", "=s0", path)
        if new_path == path:
            new_path = re.sub(r"/[whs]\d+(?:-[a-z0-9-]+)*/([^/]+)$", r"/s0/\1", path, flags=re.IGNORECASE)
        if new_path != path:
            return urllib.parse.urlunsplit(p._replace(path=new_path))

    # 11. Medium / Miro -> remove resize:fit
    if host == "miro.medium.com":
        new_path = re.sub(r"^/v2/resize:fit:\d+(?:/format:webp)?/", "/v2/", path)
        if new_path == path:
            new_path = re.sub(r"^/max/\d+/", "/max/4096/", path)
        if new_path != path:
            return urllib.parse.urlunsplit(p._replace(path=new_path))

    # 12. Tumblr -> highest resolution
    if host.endswith("media.tumblr.com"):
        new_path = re.sub(r"/s\d{2,4}x\d{2,4}/", "/s2048x3072/", path)
        if new_path == path:
            new_path = re.sub(r"_(?:250|400|500|540|640)(\.(?:jpe?g|png|gif|webp))$", r"_1280\1", path, flags=re.IGNORECASE)
        if new_path != path:
            return urllib.parse.urlunsplit(p._replace(path=new_path))

    # 13. Discord media proxy -> cdn.discordapp.com (keep signature query params)
    if host == "media.discordapp.net" and path.startswith("/attachments/"):
        cleaned_q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
                     if k.lower() not in ("width", "height", "format", "quality")]
        return urllib.parse.urlunsplit(p._replace(netloc="cdn.discordapp.com", query=urllib.parse.urlencode(cleaned_q)))

    # 14. Twitter / X pbs.twimg.com -> name=orig
    if host == "pbs.twimg.com" and path.startswith("/media/"):
        new_path = re.sub(r":(orig|large|medium|small|thumb)$", "", path, flags=re.IGNORECASE)
        if new_path != path or q.get("name") != ["orig"]:
            q["name"] = ["orig"]
            return urllib.parse.urlunsplit(p._replace(path=new_path, query=urllib.parse.urlencode({k: v[0] for k, v in q.items()})))

    # 15. Reddit preview.redd.it -> i.redd.it
    if host == "preview.redd.it" and re.search(r"\.(jpe?g|png|gif|webp)$", path, re.IGNORECASE):
        name = path.rsplit("/", 1)[-1].split("-v0-")[-1]
        return f"https://i.redd.it/{name}"

    return None


def unpack_packer_js(script: str) -> list[str]:
    """Safely unpack Dean Edwards eval(function(p,a,c,k,e,d)...) packed JavaScript in pure Python (no eval)."""
    if "function(p,a,c,k,e," not in script:
        return []
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def encode_base(n: int, base: int) -> str:
        if n == 0:
            return "0"
        out = []
        while n:
            n, r = divmod(n, base)
            out.append(alphabet[r] if r < len(alphabet) else "")
        return "".join(reversed(out))

    results: list[str] = []
    for m in _PACKER_RE.finditer(script):
        payload = m.group(2).replace(r"\'", "'").replace(r'\"', '"').replace(r"\\", "\\")
        try:
            radix = int(m.group(3))
            count = int(m.group(4))
        except ValueError:
            continue
        if not (2 <= radix <= 62) or count <= 0 or count > 20000:
            continue
        symtab = m.group(6).split("|")
        lookup = {encode_base(i, radix): symtab[i] for i in range(min(count, len(symtab))) if symtab[i]}
        unpacked = re.sub(r"\b\w+\b", lambda tok: lookup.get(tok.group(0), tok.group(0)), payload)
        results.append(unpacked)
    return results


def _filename_from_cd(cd: str) -> str:
    """Safely extract a basename filename from a Content-Disposition header."""
    if not cd:
        return ""
    m = re.search(r"""filename\*\s*=\s*([^';\r\n]+)'[^']*'([^;\r\n]+)""", cd, re.IGNORECASE)
    if m:
        raw = m.group(2).strip().strip('"').strip("'")
        name = urllib.parse.unquote(raw)
    else:
        m = re.search(r"""filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)""", cd, re.IGNORECASE)
        if not m:
            return ""
        name = urllib.parse.unquote((m.group(1) or m.group(2) or "").strip().strip("'"))
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return "" if name in ("", ".", "..") else name


def extract_google_drive_confirm(html: str, base_url: str) -> str | None:
    """Extract the confirmed download URL from Google Drive's large-file virus-scan HTML warning."""
    if not html or "download-form" not in html:
        return None
    m = re.search(r"""<form\b([^>]*id=["']download-form["'][^>]*)>(.*?)</form>""", html, re.I | re.S)
    if not m:
        return None
    action = _parse_attrs(m.group(1)).get("action") or base_url
    action_url = urllib.parse.urljoin(base_url, action)
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(action_url).query, keep_blank_values=True))
    for inp in re.finditer(r"""<input\b([^>]+)>""", m.group(2), re.IGNORECASE):
        attrs = _parse_attrs(inp.group(1))
        name = attrs.get("name")
        if name:
            params[name] = attrs.get("value", "")
    if not params.get("id"):
        return None
    parts = urllib.parse.urlsplit(action_url)
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(params)))


def resolve_file_host(url: str) -> str | None:
    """Rewrite common file-sharing viewer URLs (Dropbox, Drive, HuggingFace, GitHub, GitLab, etc.) to direct downloads."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path
    q = urllib.parse.parse_qs(parts.query, keep_blank_values=True)

    if host.endswith("dropbox.com") and (path.startswith("/s/") or path.startswith("/scl/") or path.startswith("/sh/")):
        q["dl"] = ["1"]
        q.pop("raw", None)
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q, doseq=True)))

    if host == "drive.google.com":
        m = re.match(r"^/file/d/([^/]+)", path)
        fid = m.group(1) if m else (q.get("id", [""])[0])
        if fid:
            return f"https://drive.usercontent.google.com/download?id={urllib.parse.quote(fid)}&export=download&confirm=t"

    if host == "docs.google.com":
        m = re.match(r"^/(document|spreadsheets|presentation)/d/([^/]+)", path)
        if m:
            doc_type, doc_id = m.group(1), urllib.parse.quote(m.group(2))
            fmt = {"document": "pdf", "spreadsheets": "xlsx", "presentation": "pptx"}[doc_type]
            return f"https://docs.google.com/{doc_type}/d/{doc_id}/export?format={fmt}"

    if host == "pixeldrain.com" and path.startswith("/u/"):
        fid = path[3:].strip("/")
        if fid:
            return f"https://pixeldrain.com/api/file/{fid}?download"

    if host == "github.com":
        segs = [s for s in path.split("/") if s]
        if len(segs) >= 5 and segs[2] in ("blob", "raw"):
            owner, repo, _kind, ref = segs[:4]
            rest = "/".join(segs[4:])
            return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{rest}"

    if host in ("huggingface.co", "hf.co"):
        segs = [s for s in path.split("/") if s]
        if "blob" in segs:
            idx = segs.index("blob")
            if idx >= 2 and idx + 2 < len(segs):
                new_segs = [*segs[:idx], "resolve", *segs[idx + 1:]]
                return f"https://huggingface.co/{'/'.join(new_segs)}?download=true"

    if host == "gitlab.com" and "/-/blob/" in path:
        new_path = path.replace("/-/blob/", "/-/raw/", 1)
        q["inline"] = ["false"]
        return urllib.parse.urlunsplit(parts._replace(path=new_path, query=urllib.parse.urlencode(q, doseq=True)))

    if host == "codeberg.org":
        segs = [s for s in path.split("/") if s]
        if len(segs) >= 6 and segs[2] == "src" and segs[3] in ("branch", "commit", "tag"):
            new_segs = [*segs[:2], "raw", *segs[3:]]
            return f"https://codeberg.org/{'/'.join(new_segs)}"

    if host == "commons.wikimedia.org" and path.startswith("/wiki/File:"):
        fname = path[len("/wiki/File:"):]
        if fname:
            return f"https://commons.wikimedia.org/wiki/Special:FilePath/{fname}"

    if (host == "onedrive.live.com" and ("resid" in q or "id" in q) and "/edit" not in path.lower()) or (
        host.endswith(".sharepoint.com") and re.search(r"/:[a-z]:/", path) and "/edit" not in path.lower()
    ):
        if "download" not in q:
            q["download"] = ["1"]
            return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q, doseq=True)))

    return None


def _cookies_text_from_jar(jar) -> str:
    """Convert curl_cffi/http cookies to Netscape cookie-jar format."""
    lines = ["# Netscape HTTP Cookie File"]
    for c in jar:
        domain = getattr(c, "domain", "") or ""
        name = getattr(c, "name", "") or ""
        if not domain or not name:
            continue
        subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        path = getattr(c, "path", None) or "/"
        secure = "TRUE" if getattr(c, "secure", False) else "FALSE"
        exp = int(getattr(c, "expires", None) or 0)
        lines.append(f"{domain}\t{subdomains}\t{path}\t{secure}\t{exp}\t{name}\t{getattr(c, 'value', '')}")
    return "\n".join(lines) + "\n" if len(lines) > 1 else ""


def fetch_page_curl(
    url: str,
    cookie_file: str | Path | None = None,
    referer: str = "",
    timeout: float = 15.0,
    proxy: str = "",
    user_agent: str = "",
) -> tuple[str, int, dict, str, bool, str]:
    """Fetch *url* with Chrome TLS impersonation, bailing early on non-HTML binary streams."""
    sess = cf_requests.Session(impersonate="chrome")
    if cookie_file:
        for c in _parse_netscape_cookies(cookie_file):
            try:
                sess.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
            except Exception:  # noqa: BLE001
                pass
    hdrs = dict(_CHROME_HEADERS)
    if referer:
        hdrs["Referer"] = referer
    if user_agent:
        hdrs["User-Agent"] = user_agent
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        resp = sess.get(url, headers=hdrs, timeout=timeout, stream=True, allow_redirects=True, proxies=proxies)
    except Exception as e:  # noqa: BLE001
        return url, 0, {}, "", False, ""

    try:
        status = int(resp.status_code)
        final_url = str(resp.url)
        r_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        ctype = r_headers.get("content-type", "").split(";")[0].strip().lower()
        cookies_text = _cookies_text_from_jar(sess.cookies.jar) if hasattr(sess.cookies, "jar") else ""

        is_html = (not ctype) or ("html" in ctype) or ("xhtml" in ctype) or ctype.startswith("text/plain")
        is_manifest = ("mpegurl" in ctype) or ("dash+xml" in ctype) or _ext_of(final_url) in _STREAM_EXTS
        is_json = "json" in ctype
        if status < 400 and ctype and not is_html and not is_manifest and not is_json:
            return final_url, status, r_headers, "", True, cookies_text

        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content():
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= 6 * 1024 * 1024:
                break
        text = b"".join(chunks).decode("utf-8", errors="replace")
        cookies_text = _cookies_text_from_jar(sess.cookies.jar) if hasattr(sess.cookies, "jar") else cookies_text
        return final_url, status, r_headers, text, False, cookies_text
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass


def _parse_attrs(tag_text: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _TAG_ATTR_RE.finditer(tag_text):
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        attrs[m.group(1).lower()] = html_lib.unescape(val or "")
    return attrs


def _clean_escaped_url(raw: str, base_url: str) -> str:
    s = raw.strip().replace("\\/", "/").replace("\\x2f", "/").replace("\\x2F", "/")
    try:
        if "\\u" in s:
            s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
    except Exception:  # noqa: BLE001
        pass
    s = html_lib.unescape(s)
    if s.startswith(("data:", "blob:", "javascript:", "#")):
        return ""
    return urllib.parse.urljoin(base_url, s)


def _iter_json_payloads(html: str) -> list:
    """Extract parsed JSON structures from <script type="application/json"> tags."""
    payloads = []
    for m in re.finditer(r"""<script\b([^>]*)>(.*?)</script>""", html, re.IGNORECASE | re.DOTALL):
        attrs = _parse_attrs(m.group(1))
        stype = attrs.get("type", "").lower()
        body = m.group(2).strip()
        if not body:
            continue
        if "json" in stype or "data-sjs" in attrs:
            try:
                payloads.append(json.loads(body))
                continue
            except Exception:  # noqa: BLE001
                pass
        if any(k in body for k in ("video_versions", "video_dash_manifest", "carousel_media")):
            for gm in re.finditer(r"(\{.*\})", body, re.DOTALL):
                try:
                    payloads.append(json.loads(gm.group(1)))
                    break
                except Exception:  # noqa: BLE001
                    continue
    return payloads


def _best_video_from_node(node: dict) -> tuple[str, str]:
    """Return (dash_xml, best_progressive_url) from a Threads/Instagram post or carousel item."""
    dash_xml = node.get("video_dash_manifest") or node.get("dash_manifest") or ""
    if isinstance(dash_xml, dict):
        dash_xml = dash_xml.get("xml") or ""
    versions = node.get("video_versions") or []
    best_url = ""
    if isinstance(versions, list) and versions:
        ranked = sorted(
            (v for v in versions if isinstance(v, dict) and v.get("url")),
            key=lambda v: (int(v.get("width") or 0) * int(v.get("height") or 0), -int(v.get("type") or 0)),
            reverse=True,
        )
        if ranked:
            best_url = ranked[0]["url"]
    return str(dash_xml), best_url


def _best_image_from_node(node: dict) -> str:
    """Return highest-resolution non-avatar candidate URL from a Threads/Instagram node."""
    img2 = node.get("image_versions2") or {}
    cands = img2.get("candidates") if isinstance(img2, dict) else []
    if not isinstance(cands, list) or not cands:
        return ""
    ranked = sorted(
        (c for c in cands if isinstance(c, dict) and c.get("url")),
        key=lambda c: int(c.get("width") or 0) * int(c.get("height") or 0),
        reverse=True,
    )
    return ranked[0]["url"] if ranked else ""


def _threads_items_from_post(post: dict, code: str, title: str, page_url: str) -> list[ExtractedItem]:
    """Convert one matched Threads post dict into ExtractedItem entries."""
    items: list[ExtractedItem] = []
    seen: set[str] = set()
    archive_id = f"threads {code}" if code else ""
    carousel = post.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        for idx, slide in enumerate(carousel, 1):
            if not isinstance(slide, dict):
                continue
            slide_title = f"{title} ({idx})" if title and len(carousel) > 1 else title
            dash_xml, vid_url = _best_video_from_node(slide)
            if dash_xml or vid_url:
                key = vid_url or f"dash:{idx}"
                if key not in seen:
                    seen.add(key)
                    items.append(ExtractedItem(
                        url=vid_url or page_url,
                        kind="video",
                        title=slide_title,
                        dash_xml=dash_xml,
                        fallback_url=vid_url,
                        archive_id=archive_id if idx == 1 else f"{archive_id}_{idx}" if archive_id else "",
                    ))
                continue
            img_url = _best_image_from_node(slide)
            if img_url and img_url not in seen:
                seen.add(img_url)
                items.append(ExtractedItem(
                    url=img_url,
                    kind="image",
                    title=slide_title,
                    archive_id=archive_id if idx == 1 else f"{archive_id}_{idx}" if archive_id else "",
                ))
        return items

    dash_xml, vid_url = _best_video_from_node(post)
    if dash_xml or vid_url:
        items.append(ExtractedItem(
            url=vid_url or page_url,
            kind="video",
            title=title,
            dash_xml=dash_xml,
            fallback_url=vid_url,
            archive_id=archive_id,
        ))
        return items

    audio_node = post.get("audio")
    audio_url = audio_node.get("audio_src") if isinstance(audio_node, dict) else ""
    if audio_url:
        items.append(ExtractedItem(
            url=str(audio_url),
            kind="audio",
            title=title,
            archive_id=archive_id,
        ))
        return items

    img_url = _best_image_from_node(post)
    if img_url:
        items.append(ExtractedItem(
            url=img_url,
            kind="image",
            title=title,
            archive_id=archive_id,
        ))
    return items


def _collect_threads_posts(obj, current_code: str, out: list[tuple[str, dict]]) -> None:
    """Recursively gather post dicts carrying media along with their shortcode."""
    if isinstance(obj, list):
        for elem in obj:
            _collect_threads_posts(elem, current_code, out)
        return
    if not isinstance(obj, dict):
        return
    code = str(obj.get("code") or current_code or "")
    has_audio = isinstance(obj.get("audio"), dict) and bool(obj["audio"].get("audio_src"))
    has_media = has_audio or any(
        obj.get(k) for k in ("video_versions", "video_dash_manifest", "dash_manifest", "carousel_media", "image_versions2")
    )
    if has_media:
        out.append((code, obj))
        if obj.get("carousel_media"):
            return  # already owns its carousel slides
    for k, v in obj.items():
        if k in ("quoted_post", "reposted_post") and has_media:
            continue
        _collect_threads_posts(v, code, out)


def parse_threads_payloads(payloads: list, page_url: str, target_code: str = "") -> ExtractionResult:
    """Extract the target Threads post (or profile posts) video/DASH/carousel/photo/audio items."""
    code = target_code or threads_post_code(page_url)
    candidates: list[tuple[str, dict]] = []
    for p in payloads:
        _collect_threads_posts(p, "", candidates)

    res = ExtractionResult(url=page_url, site="Threads")
    if not candidates:
        return res

    chosen: list[tuple[str, dict]] = []
    if code:
        chosen = [(c, p) for c, p in candidates if c == code]
    if not chosen:
        if not code:
            # Profile / feed page: keep one entry per unique post shortcode
            seen_codes: set[str] = set()
            for c, p in candidates:
                key = c or str(p.get("pk") or len(seen_codes))
                if key not in seen_codes:
                    seen_codes.add(key)
                    chosen.append((c, p))
        else:
            # Only fall back to codeless payloads (e.g. embed payload) when no other post shortcodes exist
            has_other_codes = any(c for c, _p in candidates)
            if not has_other_codes:
                chosen = candidates[:1]

    for c, post in chosen:
        user = ((post.get("user") or {}) if isinstance(post.get("user"), dict) else {}).get("username", "")
        cap_obj = post.get("caption")
        caption = (cap_obj.get("text") if isinstance(cap_obj, dict) else str(cap_obj or "")).strip()
        caption_line = " ".join(caption.splitlines())[:80].strip()
        if user and caption_line:
            title = f"@{user} - {caption_line}"
        elif user:
            title = f"@{user} - {c or 'post'}"
        else:
            title = caption_line or f"Threads {c}"
        if not res.title:
            res.title = title
        res.items.extend(_threads_items_from_post(post, c or code, title, page_url))
    return res


def _parse_srcset(srcset: str) -> tuple[str, int]:
    """Return (best_url, width_px) from an HTML srcset attribute (handles commas inside CDN URLs and tight commas)."""
    if not srcset:
        return "", 0
    best_u, best_score, best_w = "", 0.0, 0
    # Match "<url> [<width>w|<density>x]" while preserving commas inside CDN URLs (e.g. /cdn-cgi/image/w=400,q=80/...)
    tokens = re.findall(
        r"""((?:[^\s,]|,(?!\s*(?:https?:|//|/)))+)(?:\s+(\d+(?:\.\d+)?)(w|x))?(?:\s*,\s*|$)""",
        srcset.strip(),
        re.IGNORECASE,
    )
    for raw_u, num_s, unit in tokens:
        u = raw_u.rstrip(",")
        if not u or u.startswith("data:"):
            continue
        if num_s and unit == "w":
            w = int(float(num_s))
            score = float(w)
        elif num_s and unit == "x":
            w = 0
            score = float(num_s) * 1000.0
        else:
            w = 0
            score = 1.0
        if score > best_score or not best_u:
            best_u, best_score, best_w = u, score, w
    return best_u, best_w


def _is_good_title(t: str) -> bool:
    t = (t or "").strip()
    return bool(t) and len(t) >= 2 and not _BAD_TITLE_RE.match(t)


def _best_page_title(html: str, meta: dict[str, list[str]], title_hint: str = "") -> str:
    """Pick the clearest human title from og:title, twitter:title, <title>, or <h1>, skipping placeholder titles."""
    title_m = re.search(r"""<title[^>]*>(.*?)</title>""", html, re.IGNORECASE | re.DOTALL)
    doc_title = html_lib.unescape(re.sub(r"\s+", " ", title_m.group(1)).strip()) if title_m else ""
    h1_m = re.search(r"""<h1\b[^>]*>(.*?)</h1>""", html, re.IGNORECASE | re.DOTALL)
    h1_title = html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h1_m.group(1))).strip()) if h1_m else ""

    cands = [
        *(meta.get("og:title") or []),
        *(meta.get("twitter:title") or []),
        doc_title,
        h1_title,
        title_hint,
    ]
    for c in cands:
        clean = re.sub(r"\s+", " ", str(c or "")).strip()
        if _is_good_title(clean):
            return clean[:200]
    return (doc_title or h1_title or title_hint or "").strip()[:200]


def _video_variant_stem(url: str) -> str:
    """Normalize a video URL by removing quality/resolution tokens (1080p, 720p, hd, sd, etc.) so sibling
    resolutions of the same video share a stem while distinct episodes (ep1, ep2) stay distinct."""
    p = urllib.parse.urlsplit(url)
    path = re.sub(
        r"(?:[_./-])?(?:4320|2160|1440|1080|720|540|480|360|240|144)p?(?=[_./-]|$)|"
        r"(?:[_./-])(?:uhd|fhd|fullhd|hd|sd|hq|lq|high|med|medium|low|mobile|orig|original)(?=[_./-]|$)",
        "",
        p.path,
        flags=re.IGNORECASE,
    )
    path = re.sub(r"\.[a-z0-9]{2,5}$", "", path, flags=re.IGNORECASE)
    return f"{(p.hostname or '').lower()}{path.lower()}"


def _video_rank(item: ExtractedItem) -> tuple[int, int, int, int, int]:
    """Rank video/stream candidates: real > preview, stream > progressive, higher res > lower res, bigger > smaller."""
    u = item.url
    not_preview = int(not _PREVIEW_HINT_RE.search(urllib.parse.urlsplit(u).path))
    is_stream = int(item.kind == "stream")
    is_master = int(is_stream and bool(re.search(r"(master|playlist|manifest)", u, re.IGNORECASE)))
    m = re.search(r"(?:^|[^\d])(4320|2160|1440|1080|720|540|480|360|240)p?(?:[^\d]|$)", u, re.IGNORECASE)
    res_hint = int(m.group(1)) if m else (
        2160 if re.search(r"[_./-](4k|uhd)(?:[_./-]|$)", u, re.I) else
        1080 if re.search(r"[_./-](fhd|fullhd|high|hd)(?:[_./-]|$)", u, re.I) else 0
    )
    size = item.size or 0
    return (not_preview, is_stream, is_master, res_hint, size)


def _rank_and_collapse_videos(items: list[ExtractedItem]) -> list[ExtractedItem]:
    """Filter ad/storyboard videos, drop preview clips when real videos exist, and collapse quality variants
    of the same video (e.g. 360p/720p/1080p) into the best item with runner-up as fallback_url."""
    vids = [it for it in items if it.kind in ("stream", "video") and not _is_ad_url(it.url)]
    others = [it for it in items if it.kind not in ("stream", "video")]
    if len(vids) <= 1:
        return vids + others

    # If we have any non-preview video/stream, drop obvious preview/teaser clips
    real_vids = [it for it in vids if not _PREVIEW_HINT_RE.search(urllib.parse.urlsplit(it.url).path)]
    if real_vids:
        vids = real_vids

    # Collapse sibling quality variants sharing the same normalized stem
    by_stem: dict[str, list[ExtractedItem]] = {}
    order: list[str] = []
    for it in vids:
        stem = _video_variant_stem(it.url)
        if stem not in by_stem:
            by_stem[stem] = []
            order.append(stem)
        by_stem[stem].append(it)

    collapsed: list[ExtractedItem] = []
    for stem in order:
        group = sorted(by_stem[stem], key=_video_rank, reverse=True)
        best = group[0]
        if not best.fallback_url and len(group) > 1:
            fb = next((g.url for g in group[1:] if g.kind != "stream"), group[1].url)
            if fb != best.url:
                best.fallback_url = fb
        collapsed.append(best)

    collapsed.sort(key=_video_rank, reverse=True)
    return collapsed + others


def _is_likely_icon_or_tracker(url: str, attrs: dict[str, str]) -> bool:
    """Reject tiny icons, favicons, avatars, 1x1 tracking pixels, and SVGs when harvesting page images."""
    ext = _ext_of(url)
    if ext in ("svg", "ico") or _is_ad_url(url) or _is_page_asset(url):
        return True
    if _ICON_IMG_RE.search(urllib.parse.urlsplit(url).path):
        return True
    try:
        w = int(re.sub(r"[^\d]", "", attrs.get("width") or "") or 0)
        h = int(re.sub(r"[^\d]", "", attrs.get("height") or "") or 0)
        if (w and w < 100) and (h and h < 100):
            return True
        if (w and w <= 48) or (h and h <= 48):
            return True
    except ValueError:
        pass
    cls = (attrs.get("class") or "") + " " + (attrs.get("id") or "")
    if re.search(r"\b(avatar|favicon|emoji|smiley|icon-sm|logo-icon)\b", cls, re.IGNORECASE):
        return True
    return False


def _extract_images_from_html(
    html: str,
    base_url: str,
    title: str = "",
    meta: dict[str, list[str]] | None = None,
    upgrade: bool = True,
) -> list[ExtractedItem]:
    """Harvest full-resolution images from <picture>, <img>, lightbox <a>, JSON-LD, CSS backgrounds, and OG tags."""
    items: list[ExtractedItem] = []
    seen: set[str] = set()

    def add_img(raw_url: str, img_title: str = "", w: int = 0, h: int = 0, attrs: dict[str, str] | None = None):
        orig = _clean_escaped_url(raw_url, base_url)
        if not orig or _is_likely_icon_or_tracker(orig, attrs or {}):
            return
        upgraded = upgrade_image_url(orig) if upgrade else None
        final = upgraded or orig
        fb = orig if (upgraded and upgraded != orig) else ""
        if final in seen or orig in seen:
            return
        seen.add(final)
        seen.add(orig)
        items.append(ExtractedItem(
            url=final,
            kind="image",
            title=(img_title or title).strip()[:200],
            ext=_ext_of(final) or _ext_of(orig),
            fallback_url=fb,
            width=w,
            height=h,
        ))

    def _dims(attrs: dict[str, str]) -> tuple[int, int]:
        try:
            w = int(re.sub(r"[^\d]", "", attrs.get("width") or attrs.get("data-width") or "") or 0)
            h = int(re.sub(r"[^\d]", "", attrs.get("height") or attrs.get("data-height") or "") or 0)
            return w, h
        except ValueError:
            return 0, 0

    _FULL_IMG_ATTRS = (
        "data-orig-file", "data-large-file", "data-full-src", "data-full", "data-full-url",
        "data-hi-res-src", "data-highres", "data-zoom-image", "data-zoom", "data-src-large",
        "data-original", "data-actualsrc", "data-lazy-src", "data-src", "data-lazy", "src",
    )

    def _best_img_tag(attrs: dict[str, str]) -> tuple[str, int, int]:
        w, h = _dims(attrs)
        # Full-res data attrs beat src/srcset thumbnails
        for k in ("data-orig-file", "data-large-file", "data-full-src", "data-full", "data-full-url",
                  "data-hi-res-src", "data-highres", "data-zoom-image", "data-zoom", "data-src-large"):
            if attrs.get(k):
                return attrs[k], w, h
        for sk in ("srcset", "data-srcset", "data-lazy-srcset"):
            if attrs.get(sk):
                u, sw = _parse_srcset(attrs[sk])
                if u:
                    return u, max(w, sw), h
        for k in _FULL_IMG_ATTRS:
            val = attrs.get(k) or ""
            if val and not val.startswith("data:"):
                return val, w, h
        return "", w, h

    # 1. Lightbox & full-size linked thumbnails: <a href="...jpg" ...><img ...></a>
    consumed_spans: list[tuple[int, int]] = []
    for am in re.finditer(r"""<a\b([^>]+)>(.*?)</a>""", html, re.IGNORECASE | re.DOTALL):
        a_attrs = _parse_attrs(am.group(1))
        cand_href = (
            a_attrs.get("data-pswp-src") or a_attrs.get("data-lg-src") or a_attrs.get("data-src")
            or a_attrs.get("data-href") or a_attrs.get("href") or ""
        )
        u = _clean_escaped_url(cand_href, base_url)
        if not u:
            continue
        is_pic_link = (
            (_ext_of(u) in _IMAGE_EXTS and not re.search(r"/wiki/[^/?#]+:", u))
            or any(k in a_attrs for k in ("data-fancybox", "data-lightbox", "data-pswp-src", "data-lg-src"))
            or ("format=" in urllib.parse.urlsplit(u).query.lower() and any(f in u.lower() for f in ("jpg", "jpeg", "png", "webp", "avif")))
        )
        if is_pic_link and ("<img" in am.group(2).lower() or _ext_of(u) in _IMAGE_EXTS):
            img_m = re.search(r"""<img\b([^>]+)>""", am.group(2), re.IGNORECASE)
            img_attrs = _parse_attrs(img_m.group(1)) if img_m else {}
            lbl = img_attrs.get("alt") or img_attrs.get("title") or a_attrs.get("title") or a_attrs.get("data-caption") or ""
            w, h = _dims(a_attrs)
            if not (w and h) and a_attrs.get("data-pswp-width"):
                w, h = int(a_attrs.get("data-pswp-width") or 0), int(a_attrs.get("data-pswp-height") or 0)
            add_img(u, lbl, w, h, img_attrs)
            consumed_spans.append(am.span())

    def _in_consumed(pos: int) -> bool:
        return any(lo <= pos < hi for lo, hi in consumed_spans)

    # 2. <picture> blocks (collapse <source srcset> + fallback <img> into the single best image)
    for pm in re.finditer(r"""<picture\b[^>]*>(.*?)</picture>""", html, re.IGNORECASE | re.DOTALL):
        if _in_consumed(pm.start()):
            continue
        inner = pm.group(1)
        best_u, best_w, best_h, best_alt, best_attrs = "", 0, 0, "", {}
        for sm in re.finditer(r"""<source\b([^>]+)>""", inner, re.IGNORECASE):
            s_attrs = _parse_attrs(sm.group(1))
            u, sw = _parse_srcset(s_attrs.get("srcset") or s_attrs.get("data-srcset") or "")
            if u and (sw > best_w or not best_u):
                best_u, best_w = u, sw
        im = re.search(r"""<img\b([^>]+)>""", inner, re.IGNORECASE)
        if im:
            i_attrs = _parse_attrs(im.group(1))
            iu, iw, ih = _best_img_tag(i_attrs)
            best_alt = i_attrs.get("alt") or i_attrs.get("title") or ""
            best_attrs = i_attrs
            if iu and (iw > best_w or not best_u):
                best_u, best_w, best_h = iu, iw, ih
            else:
                best_h = ih
        if best_u:
            add_img(best_u, best_alt, best_w, best_h, best_attrs)
            consumed_spans.append(pm.span())

    # 3. Standalone <img> tags
    for im in re.finditer(r"""<img\b([^>]+)>""", html, re.IGNORECASE):
        if _in_consumed(im.start()):
            continue
        attrs = _parse_attrs(im.group(1))
        u, w, h = _best_img_tag(attrs)
        if u:
            add_img(u, attrs.get("alt") or attrs.get("title") or "", w, h, attrs)

    # 4. Inline CSS background-image: url(...)
    for bm in re.finditer(r"""background(?:-image)?\s*:[^;"']*url\(\s*['"]?([^"')]+)['"]?\s*\)""", html, re.IGNORECASE):
        raw_bg = bm.group(1).strip()
        if _ext_of(raw_bg) in _IMAGE_EXTS:
            add_img(raw_bg)

    # 5. JSON-LD ImageObject / Article.image / Product.image
    for m in re.finditer(r"""<script[^>]+type=["']application/ld\+json["'][^>]*>(.*?)</script>""", html, re.I | re.S):
        try:
            ld = json.loads(m.group(1))
        except Exception:  # noqa: BLE001
            continue
        stack = [ld]
        while stack:
            node = stack.pop(0)
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                t = str(node.get("@type") or "").lower()
                if "image" in t:
                    iu = node.get("contentUrl") or node.get("url")
                    if isinstance(iu, str):
                        add_img(iu, str(node.get("name") or node.get("caption") or ""))
                img_field = node.get("image")
                if isinstance(img_field, str):
                    add_img(img_field, str(node.get("name") or node.get("headline") or ""))
                elif isinstance(img_field, dict) and isinstance(img_field.get("url") or img_field.get("contentUrl"), str):
                    add_img(str(img_field.get("contentUrl") or img_field.get("url")), str(node.get("name") or ""))
                elif isinstance(img_field, list):
                    for elem in img_field:
                        if isinstance(elem, str):
                            add_img(elem, str(node.get("name") or ""))
                        elif isinstance(elem, dict) and isinstance(elem.get("url") or elem.get("contentUrl"), str):
                            add_img(str(elem.get("contentUrl") or elem.get("url")), str(elem.get("name") or ""))
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)

    # 6. OpenGraph / Twitter image fallback
    if meta:
        for k in ("og:image:secure_url", "og:image:url", "og:image", "twitter:image", "twitter:image:src"):
            for val in meta.get(k, []):
                add_img(val)

    return items


def _res_score(attrs: dict[str, str], url: str) -> tuple[int, int, int]:
    """Score a <video>/<audio> candidate so adaptive streams and higher-resolution MP4 sources win."""
    stype = (attrs.get("type") or "").lower()
    ext = _ext_of(url)
    is_stream = int("mpegurl" in stype or "dash+xml" in stype or ext in _STREAM_EXTS)
    res_hint = 0
    for k in ("data-res", "data-height", "res", "height", "size", "label"):
        m = re.search(r"(\d{3,4})", attrs.get(k, ""))
        if m:
            res_hint = max(res_hint, int(m.group(1)))
    if not res_hint:
        m = re.search(r"(\d{3,4})p\b", url, re.IGNORECASE)
        if m:
            res_hint = int(m.group(1))
    is_mp4 = int(ext in ("mp4", "m4v", "mov", "m4a") or "mp4" in stype)
    return (is_stream, res_hint, is_mp4)


def extract_from_html(
    url: str,
    html: str,
    title_hint: str = "",
    *,
    want_images: bool = False,
    upgrade_images: bool = True,
) -> tuple[ExtractionResult, list[str], bool]:
    """Parse HTML for streams, video/audio, JSON-LD, OpenGraph, packed JS, iframes, images, and downloadable files.

    Returns ``(result, iframe_urls, has_dynamic_scripts)``.
    """
    base_url = url
    base_m = re.search(r"""<base\b([^>]+)>""", html, re.IGNORECASE)
    if base_m:
        href = _parse_attrs(base_m.group(1)).get("href", "")
        if href:
            base_url = urllib.parse.urljoin(url, href)

    meta: dict[str, list[str]] = {}
    for m in re.finditer(r"""<(?:meta|link)\b([^>]+)>""", html, re.IGNORECASE):
        attrs = _parse_attrs(m.group(1))
        key = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
        val = attrs.get("content") or (attrs.get("href") if attrs.get("itemprop") else "") or ""
        if key and val:
            meta.setdefault(key, []).append(val)

    res = ExtractionResult(url=url, title=_best_page_title(html, meta, title_hint))
    seen: set[str] = set()
    iframes: list[str] = []
    # A page about one video, and a page that has a video among other things. Their thumbnails are never the download.
    video_page = is_video_link(url) or any(v.lower().startswith("video") for v in meta.get("og:type", [])) \
        or any(v.lower() == "player" for v in meta.get("twitter:card", []))
    has_video = video_page or any(k.startswith("og:video") for k in meta)
    posters = [v for k in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src", "thumbnailurl")
               for v in meta.get(k, [])]

    def add_iframe(raw_src: str):
        u = _clean_escaped_url(raw_src, base_url)
        if not u or _is_ad_url(u):
            return
        host = _host_of(u)
        if host and not any(host.endswith(s) for s in _SKIP_IFRAME_HOSTS) and u not in iframes:
            iframes.append(u)

    def add_item(raw_url: str, kind: str, title: str = "", fallback_url: str = ""):
        u = _clean_escaped_url(raw_url, base_url)
        if not u or u in seen:
            return
        if kind in ("stream", "video", "audio") and not _is_video_candidate(u):
            return
        if kind != "file" and _is_page_asset(u):
            return
        seen.add(u)
        fb = _clean_escaped_url(fallback_url, base_url) if fallback_url else ""
        res.items.append(ExtractedItem(url=u, kind=kind, title=title or res.title, ext=_ext_of(u), fallback_url=fb))

    # 1. JSON-LD VideoObject / AudioObject / MediaObject (and embedUrl iframes)
    for m in re.finditer(r"""<script[^>]+type=["']application/ld\+json["'][^>]*>(.*?)</script>""", html, re.I | re.S):
        try:
            ld = json.loads(m.group(1))
        except Exception:  # noqa: BLE001
            continue
        stack = [ld]
        while stack:
            node = stack.pop(0)
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                t = str(node.get("@type") or "").lower()
                if "video" in t:
                    has_video = True
                    for pic in (node.get("thumbnailUrl"), node.get("thumbnail"), node.get("image")):
                        for one in pic if isinstance(pic, list) else [pic]:
                            one = (one.get("contentUrl") or one.get("url")) if isinstance(one, dict) else one
                            if isinstance(one, str):
                                posters.append(one)
                c_url = node.get("contentUrl") or ""
                if c_url and isinstance(c_url, str):
                    kind = "audio" if "audio" in t else ("image" if "image" in t else "video")
                    if _ext_of(c_url) in _STREAM_EXTS:
                        kind = "stream"
                    if kind != "image" or want_images:
                        add_item(c_url, kind, str(node.get("name") or ""))
                emb = node.get("embedUrl") or ""
                if emb and isinstance(emb, str) and ("video" in t or "media" in t or not t):
                    add_iframe(emb)
                if not _is_good_title(res.title) and isinstance(node.get("name"), str) and _is_good_title(node["name"]):
                    res.title = node["name"].strip()[:200]
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)

    # 2. <video> / <audio> tags & nested <source> (collapse alternative encodings/resolutions per media element)
    media_block_re = re.compile(r"""<(video|audio)\b([^>]*)>(.*?)</\1>|<(video|audio)\b([^>]*)>""", re.I | re.S)
    for m in media_block_re.finditer(html):
        tag = (m.group(1) or m.group(4) or "video").lower()
        attrs = _parse_attrs(m.group(2) or m.group(5) or "")
        inner = m.group(3) or ""
        if tag == "video":
            has_video = True
            posters += [attrs[k] for k in ("poster", "data-poster") if attrs.get(k)]
        cands: list[tuple[tuple[int, int, int], str, str]] = []
        for attr_name in (
            "src", "data-src", "data-hls", "data-hls-url", "data-dash-url", "data-mp4", "data-mp4-url",
            "data-video", "data-video-url", "data-audio", "data-audio-url", "data-stream", "data-stream-url",
            "data-file", "data-url", "data-source", "data-playlist",
        ):
            raw = attrs.get(attr_name, "")
            if raw:
                ext = _ext_of(raw)
                kind = "stream" if (ext in _STREAM_EXTS or "hls" in attr_name or "dash" in attr_name) else (
                    "audio" if tag == "audio" or ext in _AUDIO_EXTS else "video"
                )
                cands.append((_res_score(attrs, raw), raw, kind))
        for cfg_attr in ("data-setup", "data-config", "data-player"):
            setup = attrs.get(cfg_attr, "")
            if setup.startswith("{"):
                try:
                    cfg = json.loads(setup)
                    for src_entry in cfg.get("sources") or []:
                        if isinstance(src_entry, dict) and src_entry.get("src"):
                            s_url = str(src_entry["src"])
                            cands.append((
                                _res_score({"type": str(src_entry.get("type") or ""), "label": str(src_entry.get("label") or "")}, s_url),
                                s_url,
                                "stream" if _ext_of(s_url) in _STREAM_EXTS else "video",
                            ))
                except Exception:  # noqa: BLE001
                    pass
        for sm in re.finditer(r"""<source\b([^>]+)>""", inner, re.IGNORECASE):
            s_attrs = _parse_attrs(sm.group(1))
            s_url = s_attrs.get("src") or s_attrs.get("data-src") or ""
            stype = (s_attrs.get("type") or "").lower()
            if s_url:
                if "mpegurl" in stype or "dash+xml" in stype or _ext_of(s_url) in _STREAM_EXTS:
                    kind = "stream"
                elif tag == "audio" or stype.startswith("audio/"):
                    kind = "audio"
                else:
                    kind = "video"
                cands.append((_res_score(s_attrs, s_url), s_url, kind))
        if cands:
            cands.sort(key=lambda x: x[0], reverse=True)
            best_url, best_kind = cands[0][1], cands[0][2]
            fb_url = next((u for _sc, u, k in cands[1:] if k != "stream"), "")
            add_item(best_url, best_kind, fallback_url=fb_url)

    # 3. Inline scripts: escaped/hex URLs, Dean Edwards packed JS, player config JSON, URL-encoded & atob(...) URLs
    scripts = list(re.finditer(r"""<script\b([^>]*)>(.*?)</script>""", html, re.IGNORECASE | re.DOTALL))
    has_scripts = any(
        "src=" in _parse_attrs(s.group(1)) or "json" not in _parse_attrs(s.group(1)).get("type", "").lower()
        for s in scripts
    )
    for sm in scripts:
        s_body = sm.group(2)
        if not s_body:
            continue
        chunks = [s_body, *unpack_packer_js(s_body)]
        for body_part in chunks:
            norm_body = (
                body_part.replace("\\/", "/")
                .replace("\\u002f", "/").replace("\\u002F", "/")
                .replace("\\u0026", "&").replace("&amp;", "&")
            )
            if "\\x" in norm_body:
                norm_body = _HEX_ESC_RE.sub(
                    lambda hm: chr(int(hm.group(1), 16)) if 32 <= int(hm.group(1), 16) < 127 else hm.group(0),
                    norm_body,
                )
            for um in _PLAYER_KEY_RE.finditer(norm_body):
                u = um.group(1)
                ext = _ext_of(u)
                kind = "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video")
                add_item(u, kind)
            for um in _MEDIA_URL_RE.finditer(norm_body):
                u = um.group(1)
                ext = _ext_of(u)
                kind = "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video")
                add_item(u, kind)
            for em in _ENCODED_MEDIA_RE.finditer(norm_body):
                u = urllib.parse.unquote(em.group(1))
                ext = _ext_of(u)
                kind = "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video")
                add_item(u, kind)
            for am in _ATOB_RE.finditer(body_part):
                try:
                    dec = base64.b64decode(am.group(1)).decode("utf-8", "ignore").strip()
                except Exception:  # noqa: BLE001
                    continue
                if dec.startswith(("http://", "https://", "//", "/")) and _ext_of(dec) in (_STREAM_EXTS | _VIDEO_EXTS | _AUDIO_EXTS):
                    ext = _ext_of(dec)
                    kind = "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video")
                    add_item(dec, kind)
                elif dec.startswith("{"):
                    for um in _MEDIA_URL_RE.finditer(dec.replace("\\/", "/")):
                        u = um.group(1)
                        ext = _ext_of(u)
                        add_item(u, "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video"))

    # 4. OpenGraph / Twitter / schema.org video & audio meta tags (skip passive og:video if a stream was already found)
    has_stream = any(it.kind == "stream" for it in res.items)
    if not has_stream:
        for k in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream", "contenturl"):
            for val in meta.get(k, []):
                ext = _ext_of(val)
                kind = "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video")
                add_item(val, kind)
    for k in ("og:audio", "og:audio:url", "og:audio:secure_url"):
        for val in meta.get(k, []):
            add_item(val, "audio")

    # 5. Embedded iframes & twitter:player / object / embed
    for im in re.finditer(r"""<iframe\b([^>]+)>""", html, re.IGNORECASE):
        attrs = _parse_attrs(im.group(1))
        for attr in ("src", "data-src", "data-lazy-src", "data-litespeed-src", "data-embed", "data-iframe-src"):
            if attrs.get(attr):
                add_iframe(attrs[attr])
                break
    for em in re.finditer(r"""<(?:embed|object)\b([^>]+)>""", html, re.IGNORECASE):
        attrs = _parse_attrs(em.group(1))
        src = attrs.get("src") or attrs.get("data") or ""
        if src:
            ext = _ext_of(src)
            if ext in (_STREAM_EXTS | _VIDEO_EXTS | _AUDIO_EXTS):
                add_item(src, "stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video"))
            else:
                add_iframe(src)
    for tp in meta.get("twitter:player", []):
        add_iframe(tp)

    # 6. JDownloader-style downloadable <a href> files (only when no stream/video player was found)
    if not res.items and not want_images:
        for am in re.finditer(r"""<a\b([^>]+)>(.*?)</a>""", html, re.IGNORECASE | re.DOTALL):
            attrs = _parse_attrs(am.group(1))
            href = attrs.get("href") or ""
            u = _clean_escaped_url(href, base_url)
            if not u:
                continue
            resolved = resolve_file_host(u)
            if resolved:
                link_title = html_lib.unescape(re.sub(r"<[^>]+>", " ", am.group(2))).strip()
                add_item(resolved, "file", link_title)
                continue
            ext = _ext_of(u)
            if ext in (_VIDEO_EXTS | _AUDIO_EXTS | _STREAM_EXTS | _FILE_EXTS) or "download" in attrs:
                link_title = html_lib.unescape(re.sub(r"<[^>]+>", " ", am.group(2))).strip()
                if ext in _STREAM_EXTS:
                    kind = "stream"
                elif ext in _VIDEO_EXTS:
                    kind = "video"
                elif ext in _AUDIO_EXTS:
                    kind = "audio"
                elif ext in _IMAGE_EXTS:
                    kind = "image"
                else:
                    kind = "file"
                add_item(u, kind, link_title)

    # 7. Page images: always extracted in image mode, or when no video/stream/audio/file was found on the page
    if has_video and not want_images:
        for raw in posters:
            if u := _clean_escaped_url(raw, base_url):
                res.posters |= {u, upgrade_image_url(u) or u}
        if video_page:
            res.items = [it for it in res.items if it.kind != "image"]
        res.thumb_only = not res.items
    if want_images or (not res.items and not video_page):
        for img_item in _extract_images_from_html(html, base_url, title=res.title, meta=meta, upgrade=upgrade_images):
            if img_item.url in res.posters or img_item.fallback_url in res.posters:
                continue
            res.thumb_only = False
            if img_item.url not in seen:
                seen.add(img_item.url)
                res.items.append(img_item)

    res.items = _rank_and_collapse_videos(res.items)
    # Prefer streaming manifests or video/audio over generic fallback items when ordered
    priority = {"stream": 0, "video": 1, "audio": 2, "file": 3, "image": 4}
    res.items.sort(key=lambda it: priority.get(it.kind, 9))
    return res, iframes, has_scripts or bool(iframes)


def _hls_child_urls(manifest_url: str, body: str) -> set[str]:
    """Return variant playlist and rendition URIs referenced inside an HLS master manifest."""
    children: set[str] = set()
    lines = body.splitlines()
    for i, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].strip().startswith("#")):
                j += 1
            if j < len(lines):
                children.add(urllib.parse.urljoin(manifest_url, lines[j].strip()))
        elif line.startswith(("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:")):
            m = re.search(r'URI="([^"]+)"', line, re.IGNORECASE)
            if m:
                children.add(urllib.parse.urljoin(manifest_url, m.group(1)))
    return children


def _merge_sniff_result(
    res: ExtractionResult,
    sniff: SniffResult,
    url: str,
    threads_mode: bool = False,
    target_code: str = "",
    want_images: bool = False,
    upgrade_images: bool = True,
) -> ExtractionResult:
    """Populate *res* from headless browser capture (manifests, GraphQL JSON, progressive media, DOM, images)."""
    if sniff.cookies_text:
        res.cookies_text = sniff.cookies_text
    if sniff.live:
        res.live = True
    best_title = (
        sniff.title if _is_good_title(sniff.title) else
        sniff.heading if _is_good_title(sniff.heading) else
        res.title or sniff.title or sniff.heading
    )
    if best_title and not _is_good_title(res.title):
        res.title = best_title

    if threads_mode:
        payloads = list(_iter_json_payloads(sniff.html)) if sniff.html else []
        for jp in sniff.json_payloads:
            try:
                payloads.append(json.loads(jp["body"]))
            except Exception:  # noqa: BLE001
                pass
        t_res = parse_threads_payloads(payloads, sniff.url or url, target_code=target_code)
        if t_res.items:
            res.site = "Threads"
            res.title = res.title or t_res.title or best_title
            res.items.extend(t_res.items)
            return res

    # Hide sub-playlists (e.g. 360p/index.m3u8) that belong to a master HLS manifest
    hidden_variants: set[str] = set()
    for man in sniff.manifests:
        if man["kind"] == "hls":
            hidden_variants.update(_hls_child_urls(man["url"], man.get("body") or ""))

    seen = {it.url for it in res.items} | hidden_variants
    # 1. Non-DRM HLS / DASH manifests captured over CDP network
    for man in sniff.manifests:
        if man["url"] not in seen and not _is_ad_url(man["url"]):
            seen.add(man["url"])
            res.items.append(ExtractedItem(
                url=man["url"],
                kind="stream",
                title=best_title or res.title,
                ext="m3u8" if man["kind"] == "hls" else "mpd",
                headers=man.get("headers") or {},
            ))

    # 2. Direct media responses captured over CDP
    for m in sniff.media_urls:
        m_url = m["url"]
        if "bytestart=" in m_url.lower() or "byteend=" in m_url.lower():
            m_url = strip_byte_range(m_url)
        if m_url in seen or not _is_video_candidate(m_url):
            continue
        seen.add(m_url)
        res.items.append(ExtractedItem(
            url=m_url,
            kind=m["kind"],
            title=best_title or res.title,
            ext=_ext_of(m_url),
            headers=m.get("headers") or {},
            size=int(m.get("size") or 0),
        ))

    # 3. Rendered DOM & GraphQL JSON bodies
    video_page = not want_images and is_video_link(url)
    if sniff.html:
        dom_res, _iframes, _dyn = extract_from_html(
            sniff.url or url, sniff.html, title_hint=best_title,
            want_images=want_images, upgrade_images=upgrade_images,
        )
        if not _is_good_title(res.title) and dom_res.title:
            res.title = dom_res.title
        res.posters |= dom_res.posters
        video_page = video_page or dom_res.thumb_only
        # If CDP already captured live manifests/media, only supplement with other streams (unless image mode)
        have_network = any(it.kind in ("stream", "video", "audio") for it in res.items)
        for it in dom_res.items:
            if have_network and not want_images and it.kind != "stream":
                continue
            if it.url not in seen:
                seen.add(it.url)
                res.items.append(it)

    for jp in sniff.json_payloads:
        body = jp.get("body") or ""
        norm = body.replace("\\/", "/")
        for um in _PLAYER_KEY_RE.finditer(norm):
            u = _clean_escaped_url(um.group(1), sniff.url or url)
            if u and u not in seen and _is_video_candidate(u):
                seen.add(u)
                ext = _ext_of(u)
                res.items.append(ExtractedItem(
                    url=u,
                    kind="stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video"),
                    title=best_title or res.title,
                    ext=ext,
                ))
        for um in _MEDIA_URL_RE.finditer(norm):
            u = _clean_escaped_url(um.group(1), sniff.url or url)
            if u and u not in seen and _is_video_candidate(u):
                seen.add(u)
                ext = _ext_of(u)
                res.items.append(ExtractedItem(
                    url=u,
                    kind="stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video"),
                    title=best_title or res.title,
                    ext=ext,
                ))

    # 4. Rendered high-res DOM images (in image mode or when no video/stream was found)
    if want_images or not (video_page or any(it.kind in ("stream", "video", "audio") for it in res.items)):
        for im in getattr(sniff, "images", None) or []:
            orig = _clean_escaped_url(im.get("url") or "", sniff.url or url)
            if not orig or _is_likely_icon_or_tracker(orig, {}):
                continue
            upgraded = upgrade_image_url(orig) if upgrade_images else None
            final = upgraded or orig
            if final in seen or orig in seen or (not want_images and (final in res.posters or orig in res.posters)):
                continue
            seen.add(final)
            seen.add(orig)
            res.items.append(ExtractedItem(
                url=final,
                kind="image",
                title=(im.get("alt") or best_title or res.title)[:200],
                ext=_ext_of(final) or _ext_of(orig),
                fallback_url=orig if (upgraded and upgraded != orig) else "",
                width=int(im.get("w") or 0),
                height=int(im.get("h") or 0),
            ))

    res.items = _rank_and_collapse_videos(res.items)
    if video_page and not any(it.kind != "image" for it in res.items):
        res.items, res.thumb_only = [], True
    if not any(it.kind in ("stream", "video", "audio") for it in res.items) and captcha_wall(0, None, sniff.html):
        res.items, res.captcha = [], True
    if sniff.drm and not res.items:
        res.drm = sniff.drm
    return _explained(res)


def _explained(res: ExtractionResult) -> ExtractionResult:
    if not res.items and not res.error:
        res.error = CAPTCHA if res.captcha else THUMB_ONLY if res.thumb_only else ""
    return res


def _filter_by_mode(items: list[ExtractedItem], mode: str) -> list[ExtractedItem]:
    if mode == "video":
        return [it for it in items if it.kind in ("stream", "video")]
    if mode == "audio":
        return [it for it in items if it.kind in ("stream", "audio", "video")]
    if mode == "images":
        return [it for it in items if it.kind == "image"]
    return items


def _direct_result(final_url: str, status: int, r_headers: dict, cookies_text: str) -> ExtractionResult:
    cd_name = _filename_from_cd(r_headers.get("content-disposition", ""))
    ext = _ext_of(final_url) or (cd_name.rsplit(".", 1)[-1].lower() if "." in cd_name else "")
    if not ext:
        ctype = (r_headers.get("content-type") or "").split(";")[0].strip().lower()
        import mimetypes
        guessed = mimetypes.guess_extension(ctype) or ""
        ext = guessed.lstrip(".").lower()
    kind = "audio" if ext in _AUDIO_EXTS else ("video" if ext in _VIDEO_EXTS else ("image" if ext in _IMAGE_EXTS else "file"))
    size = 0
    try:
        size = int(r_headers.get("content-length") or 0)
    except ValueError:
        size = 0
    return ExtractionResult(
        url=final_url,
        title=cd_name,
        items=[ExtractedItem(url=final_url, kind=kind, title=cd_name, ext=ext, size=size)],
        cookies_text=cookies_text,
        is_direct_content=True,
        status=status,
    )


def _manifest_item_if_any(final_url: str, r_headers: dict, text: str) -> ExtractedItem | None:
    """Detect direct HLS/DASH manifests (by Content-Type, URL extension, or body signature)."""
    ctype = (r_headers.get("content-type") or "").split(";")[0].strip().lower()
    ext = _ext_of(final_url)
    head = (text or "").lstrip()[:512]
    is_hls = "mpegurl" in ctype or ext == "m3u8" or head.startswith("#EXTM3U")
    is_dash = "dash+xml" in ctype or ext == "mpd" or ("<MPD" in head or "<mpd" in head)
    if is_hls:
        return ExtractedItem(url=final_url, kind="stream", ext="m3u8")
    if is_dash:
        return ExtractedItem(url=final_url, kind="stream", ext="mpd", dash_xml=text if "<MPD" in head or "<mpd" in head else "")
    return None


def _ytdlp_known_extractor(url: str) -> str | None:
    """Return yt-dlp extractor key if a non-Generic extractor handles *url*."""
    from yt_dlp.extractor import gen_extractor_classes
    if not hasattr(_ytdlp_known_extractor, "ies"):
        _ytdlp_known_extractor.ies = [ie for ie in gen_extractor_classes() if ie.ie_key() != "Generic"]
    for ie in _ytdlp_known_extractor.ies:
        try:
            if ie.suitable(url) and ie.working():
                return ie.ie_key().replace("Tab", "")
        except Exception:  # noqa: BLE001
            continue
    return None


def _meta_refresh_url(html: str, base_url: str) -> str | None:
    m = re.search(
        r"""<meta\b[^>]*http-equiv\s*=\s*["']?refresh["']?[^>]*content\s*=\s*["']([^"']+)["']""",
        html,
        re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"""<meta\b[^>]*content\s*=\s*["']([^"']+)["'][^>]*http-equiv\s*=\s*["']?refresh["']?""",
            html,
            re.IGNORECASE,
        )
    if not m:
        return None
    um = re.search(r"""^\s*(\d+)?\s*[;,]\s*url\s*=\s*['"]?([^'">\s]+)""", m.group(1), re.IGNORECASE)
    if not um:
        return None
    delay = int(um.group(1) or 0)
    if delay > 5:
        return None
    target = urllib.parse.urljoin(base_url, html_lib.unescape(um.group(2).strip()))
    return target if target != base_url and target.startswith(("http://", "https://")) else None


def _resolve_host_or_redirect(
    orig_url: str,
    final_url: str,
    html: str,
    cookie_file: str | Path | None,
) -> ExtractionResult | None:
    """Resolve Google Drive confirm pages, MediaFire, Yandex Disk, Pixeldrain albums, Archive.org, and meta-refresh."""
    host = _host_of(final_url)
    orig_host = _host_of(orig_url)
    path = urllib.parse.urlsplit(final_url).path

    # 1. Google Drive virus-scan interstitial form
    if "drive.google.com" in host or "drive.usercontent.google.com" in host:
        confirmed = extract_google_drive_confirm(html, final_url)
        if confirmed:
            return ExtractionResult(
                url=confirmed,
                site="Google Drive",
                items=[ExtractedItem(url=confirmed, kind="file")],
                is_direct_content=True,
                status=200,
            )

    # 2. MediaFire direct download button
    if host.endswith("mediafire.com") and html:
        m = re.search(r"""<a\b[^>]*id=["']downloadButton["'][^>]*>""", html, re.IGNORECASE)
        if m:
            attrs = _parse_attrs(m.group(0))
            dl = ""
            if attrs.get("data-scrambled-url"):
                try:
                    dl = base64.b64decode(attrs["data-scrambled-url"]).decode("utf-8", "ignore").strip()
                except Exception:  # noqa: BLE001
                    dl = ""
            if not dl and (attrs.get("href") or "").startswith(("http://", "https://")):
                dl = attrs["href"]
            if dl:
                return ExtractionResult(
                    url=dl,
                    site="MediaFire",
                    items=[ExtractedItem(url=dl, kind="file", ext=_ext_of(dl))],
                    is_direct_content=True,
                    status=200,
                )

    # 3. Yandex Disk public share API
    if orig_host in ("yadi.sk", "disk.yandex.ru", "disk.yandex.com") or host in ("yadi.sk", "disk.yandex.ru", "disk.yandex.com"):
        api_url = f"https://cloud-api.yandex.net/v1/disk/public/resources/download?public_key={urllib.parse.quote(orig_url, safe='')}"
        _u, st, _h, body, _d, _c = fetch_page_curl(api_url, cookie_file=cookie_file, timeout=10.0)
        if st == 200 and body:
            try:
                href = json.loads(body).get("href")
                if href:
                    return ExtractionResult(
                        url=href,
                        site="Yandex Disk",
                        items=[ExtractedItem(url=href, kind="file")],
                        is_direct_content=True,
                        status=200,
                    )
            except Exception:  # noqa: BLE001
                pass

    # 4. Pixeldrain album /l/<id>
    if host == "pixeldrain.com" and path.startswith("/l/"):
        lid = path[3:].strip("/").split("/")[0]
        if lid:
            _u, st, _h, body, _d, _c = fetch_page_curl(f"https://pixeldrain.com/api/list/{lid}", cookie_file=cookie_file, timeout=10.0)
            if st == 200 and body:
                try:
                    data = json.loads(body)
                    files = data.get("files") or []
                    items = [
                        ExtractedItem(
                            url=f"https://pixeldrain.com/api/file/{f['id']}?download",
                            kind="file",
                            title=str(f.get("name") or f["id"]),
                            ext=_ext_of(str(f.get("name") or "")),
                            size=int(f.get("size") or 0),
                        )
                        for f in files if isinstance(f, dict) and f.get("id")
                    ]
                    if items:
                        return ExtractionResult(url=final_url, site="Pixeldrain", title=str(data.get("title") or ""), items=items, status=200)
                except Exception:  # noqa: BLE001
                    pass

    # 5. Internet Archive /details/<id> downloadable files metadata API
    if host == "archive.org" and path.startswith("/details/"):
        item_id = path[len("/details/"):].strip("/").split("/")[0]
        if item_id:
            _u, st, _h, body, _d, _c = fetch_page_curl(f"https://archive.org/metadata/{urllib.parse.quote(item_id)}", timeout=12.0)
            if st == 200 and body:
                try:
                    meta = json.loads(body)
                    title = str(((meta.get("metadata") or {}) if isinstance(meta.get("metadata"), dict) else {}).get("title") or item_id)
                    items: list[ExtractedItem] = []
                    for f in meta.get("files") or []:
                        if not isinstance(f, dict):
                            continue
                        name = str(f.get("name") or "")
                        if not name or name.endswith(("_meta.xml", "_files.xml", "_meta.sqlite", ".torrent", "__ia_thumb.jpg")):
                            continue
                        if f.get("source") == "metadata":
                            continue
                        ext = _ext_of(name)
                        if ext in (_VIDEO_EXTS | _AUDIO_EXTS | _FILE_EXTS | _IMAGE_EXTS):
                            kind = "video" if ext in _VIDEO_EXTS else ("audio" if ext in _AUDIO_EXTS else ("image" if ext in _IMAGE_EXTS else "file"))
                            items.append(ExtractedItem(
                                url=f"https://archive.org/download/{urllib.parse.quote(item_id)}/{urllib.parse.quote(name)}",
                                kind=kind,
                                title=name,
                                ext=ext,
                                size=int(f.get("size") or 0),
                            ))
                    if items:
                        return ExtractionResult(url=final_url, site="Internet Archive", title=title, items=items, status=200)
                except Exception:  # noqa: BLE001
                    pass

    # 6. HTML <meta http-equiv="refresh"> redirect (SourceForge mirrors, download gates, etc.)
    if html:
        redir = _meta_refresh_url(html, final_url)
        if redir:
            r_url, r_st, r_hdrs, _r_html, r_direct, r_cookies = fetch_page_curl(redir, cookie_file=cookie_file, referer=final_url)
            if r_direct:
                return _direct_result(r_url, r_st, r_hdrs, r_cookies)
    return None


_THREADS_RESTRICTED_RE = re.compile(r"isn.{1,8}t available to everyone", re.IGNORECASE)


def extract_threads(
    url: str,
    cookie_file: str | Path | None = None,
    cancel_event: threading.Event | None = None,
    allow_browser: bool = True,
    note=None,
) -> ExtractionResult:
    """Extract video/DASH/carousel/photo/audio items from a Threads post, profile, or embed page."""
    code = threads_post_code(url)
    final_url, status, r_hdrs, html, is_direct, cookies_text = fetch_page_curl(url, cookie_file=cookie_file)
    if is_direct:
        res = _direct_result(final_url, status, r_hdrs, cookies_text)
        res.site = "Threads"
        return res

    payloads = _iter_json_payloads(html) if html else []
    res = parse_threads_payloads(payloads, final_url, target_code=code)
    res.status = status
    res.cookies_text = cookies_text

    # Try lightweight /embed endpoint before spawning headless Chromium
    if not res.items and code and "/embed" not in urllib.parse.urlsplit(final_url).path:
        base_path = urllib.parse.urlsplit(final_url)._replace(query="", fragment="")
        embed_url = urllib.parse.urlunsplit(base_path._replace(path=base_path.path.rstrip("/") + "/embed"))
        _, _st, _h, emb_html, _, emb_cookies = fetch_page_curl(embed_url, cookie_file=cookie_file, referer=final_url)
        if emb_html:
            emb_res = parse_threads_payloads(_iter_json_payloads(emb_html), final_url, target_code=code)
            if emb_res.items:
                res.items = emb_res.items
                res.title = res.title or emb_res.title
            else:
                html_res, _iframes, _dyn = extract_from_html(final_url, emb_html)
                if html_res.items:
                    res.items = html_res.items
                    res.title = res.title or html_res.title
            if emb_cookies:
                res.cookies_text = emb_cookies

    # Check OpenGraph tags on main HTML if no JSON media existed
    if not res.items and html:
        html_res, _iframes, _dyn = extract_from_html(final_url, html)
        if html_res.items:
            res.items = html_res.items
            res.title = res.title or html_res.title

    if not res.items and allow_browser and status not in (404, 410):
        sniff = sniff_page(url, cookie_file=cookie_file, cancel_event=cancel_event, note=note)
        res = _merge_sniff_result(res, sniff, url, threads_mode=True, target_code=code)
        if not res.items and _THREADS_RESTRICTED_RE.search(sniff.html or ""):
            res.error = "Threads says this post isn't available to everyone (it may be private, or limited by age or region)."

    return res


def extract_media(
    url: str,
    mode: str = "auto",
    cookie_file: str | Path | None = None,
    referer: str = "",
    cancel_event: threading.Event | None = None,
    allow_browser: bool = True,
    note=None,
    *,
    proxy: str = "",
    force_browser: bool = False,
    upgrade_images: bool = True,
    user_agent: str = "",
) -> ExtractionResult:
    """Universal extractor combining curl_cffi TLS, file hosts, static/packed HTML/JS mining, 2-hop iframes, and headless CDP sniffing."""
    want_images = mode == "images"
    if not url.lower().startswith(("http://", "https://")):  # never read a local file (file://) for a page
        return ExtractionResult(url=url, error="only http(s) links can be downloaded")
    if is_threads_url(url) and not force_browser:
        return extract_threads(url, cookie_file=cookie_file, cancel_event=cancel_event, allow_browser=allow_browser, note=note)

    # A pass you got by solving a site's captcha in your browser only counts together with that browser's name
    hdrs = {k: v for k, v in (("Referer", referer), ("User-Agent", user_agent)) if v} or None
    if force_browser and allow_browser:
        sniff = sniff_page(url, cookie_file=cookie_file, headers=hdrs, cancel_event=cancel_event, note=note, proxy=proxy)
        res = _merge_sniff_result(
            ExtractionResult(url=url), sniff, url,
            threads_mode=is_threads_url(url), want_images=want_images, upgrade_images=upgrade_images,
        )
        res.items = _filter_by_mode(res.items, mode)
        return res

    rewritten = resolve_file_host(url)
    target_url = rewritten or url

    final_url, status, r_hdrs, html, is_direct, cookies_text = fetch_page_curl(
        target_url, cookie_file=cookie_file, referer=referer, proxy=proxy, user_agent=user_agent,
    )
    if is_direct:
        return _direct_result(final_url, status, r_hdrs, cookies_text)

    wall = captcha_wall(status, r_hdrs, html)
    if wall and note:
        note("[grab] the site shows a captcha page")
    if status in (404, 410):
        return ExtractionResult(url=final_url, status=status, error=f"HTTP Error {status}")

    # Direct HLS / DASH manifest responses (even when served as text/plain without extension)
    man_item = _manifest_item_if_any(final_url, r_hdrs, html) if status < 400 else None
    if man_item:
        return ExtractionResult(url=final_url, items=[man_item], cookies_text=cookies_text, status=status)

    res = ExtractionResult(url=final_url, cookies_text=cookies_text, status=status)
    iframes: list[str] = []
    has_dynamic = False

    # JSON API endpoint directly returned
    ctype = (r_hdrs.get("content-type") or "").split(";")[0].strip().lower()
    if "json" in ctype and html:
        norm = html.replace("\\/", "/")
        seen_j: set[str] = set()
        for pat in (_PLAYER_KEY_RE, _MEDIA_URL_RE):
            for um in pat.finditer(norm):
                u = _clean_escaped_url(um.group(1), final_url)
                if u and u not in seen_j and _is_video_candidate(u):
                    seen_j.add(u)
                    ext = _ext_of(u)
                    res.items.append(ExtractedItem(
                        url=u,
                        kind="stream" if ext in _STREAM_EXTS else ("audio" if ext in _AUDIO_EXTS else "video"),
                        ext=ext,
                    ))
        res.items = _filter_by_mode(_rank_and_collapse_videos(res.items), mode)
        if res.items:
            return res

    if html and not wall:   # (a captcha page's logos and pictures aren't what you asked for)
        res, iframes, has_dynamic = extract_from_html(
            final_url, html, want_images=want_images, upgrade_images=upgrade_images,
        )
        res.cookies_text = cookies_text
        res.status = status
        res.items = _filter_by_mode(res.items, mode)
        if is_video_link(url) and not want_images and res.items and all(it.kind == "image" for it in res.items):
            res.items, res.thumb_only = [], True   # (the link was redirected to a page that doesn't look like one)

    # Host-specific HTML/API resolvers (Google Drive virus-scan confirm, MediaFire, Yandex, Pixeldrain album, Archive.org, meta-refresh)
    if (not res.items or "drive.usercontent.google.com" in final_url) and status < 400 and not wall:
        host_res = _resolve_host_or_redirect(url, final_url, html, cookie_file)
        if host_res and host_res.items:
            host_res.cookies_text = host_res.cookies_text or cookies_text
            if not host_res.is_direct_content:
                host_res.items = _filter_by_mode(host_res.items, mode)
            if host_res.items:
                return host_res

    # Inspect embedded player iframes up to 2 hops deep when no video/stream was found on outer page
    only_images = bool(res.items) and all(it.kind == "image" for it in res.items)
    if (not res.items or (only_images and not want_images)) and iframes and not want_images:
        frame_queue: list[tuple[str, str, int]] = [(f, final_url, 1) for f in iframes[:6]]
        visited_frames: set[str] = {final_url}
        found_video_items: list[ExtractedItem] = []
        while frame_queue and not found_video_items:
            frame_url, frame_ref, depth = frame_queue.pop(0)
            if frame_url in visited_frames or depth > 2:
                continue
            visited_frames.add(frame_url)
            if is_threads_url(frame_url):
                f_res = extract_threads(frame_url, cookie_file=cookie_file, cancel_event=cancel_event, allow_browser=False)
                if f_res.items:
                    found_video_items.extend(f_res.items)
                    res.title = res.title or f_res.title
                    res.site = res.site or f_res.site
                    break
            known_site = _ytdlp_known_extractor(frame_url)
            if known_site:
                found_video_items.append(ExtractedItem(
                    url=frame_url,
                    kind="video",
                    title=res.title,
                    headers={"Referer": frame_ref},
                ))
                break
            f_url, _f_st, fh, f_html, f_direct, f_cookies = fetch_page_curl(
                frame_url, cookie_file=cookie_file, referer=frame_ref, proxy=proxy,
            )
            if f_direct:
                d_res = _direct_result(f_url, _f_st, fh, f_cookies)
                for it in d_res.items:
                    it.title = res.title or it.title
                found_video_items.extend(d_res.items)
                res.cookies_text = res.cookies_text or f_cookies
                break
            f_man = _manifest_item_if_any(f_url, fh, f_html)
            if f_man:
                f_man.title = res.title
                f_man.headers = {"Referer": frame_ref}
                found_video_items.append(f_man)
                break
            if f_html:
                f_res, sub_iframes, f_dyn = extract_from_html(
                    f_url, f_html, title_hint=res.title, want_images=False, upgrade_images=upgrade_images,
                )
                if f_dyn:
                    has_dynamic = True
                f_vids = [it for it in _filter_by_mode(f_res.items, mode) if it.kind in ("stream", "video", "audio")]
                if f_vids:
                    for it in f_vids:
                        if res.title and (not it.title or it.title == f_res.title or not _is_good_title(it.title)):
                            it.title = res.title
                        it.headers.setdefault("Referer", f_url)
                    found_video_items.extend(f_vids)
                    break
                if depth < 2:
                    for sf in sub_iframes[:3]:
                        if sf not in visited_frames:
                            frame_queue.append((sf, f_url, depth + 1))
        if found_video_items:
            res.items = _rank_and_collapse_videos(found_video_items)

    # Escalate to headless Chromium when the page has JS/iframes or bot-blocked status and no real media yet
    only_images = bool(res.items) and all(it.kind == "image" for it in res.items)
    need_browser = (
        allow_browser
        and (not res.items or (only_images and not want_images and bool(iframes)))
        and (has_dynamic or wall or res.thumb_only or status in (0, 403, 429, 503))
    )
    if need_browser:
        sniff = sniff_page(url, cookie_file=cookie_file, headers=hdrs, cancel_event=cancel_event, note=note, proxy=proxy)
        sniff_res = _merge_sniff_result(
            ExtractionResult(url=final_url, title=res.title, cookies_text=res.cookies_text),
            sniff, url, want_images=want_images, upgrade_images=upgrade_images,
        )
        sniff_res.items = _filter_by_mode(sniff_res.items, mode)
        if sniff_res.items:
            # Prefer real browser-captured videos/streams over fallback images found in static HTML
            if only_images and any(it.kind in ("stream", "video", "audio") for it in sniff_res.items):
                sniff_res.items = [it for it in sniff_res.items if it.kind in ("stream", "video", "audio")]
            res = sniff_res
        elif not res.items:
            res.drm = sniff_res.drm
            res.thumb_only = res.thumb_only or sniff_res.thumb_only
            res.captcha = sniff_res.captcha   # (some checks let a browser through by themselves)
            wall = wall and (sniff_res.captcha or not sniff.html)

    res.captcha = not res.items and (wall or res.captcha)
    return _explained(res)
