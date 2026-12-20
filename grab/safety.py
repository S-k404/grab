"""Keeping secrets and local files out of reach of whatever Grab downloads.

Three things live here:

* Header scoping. Only a few request headers are "plain" (safe to send to any host). Everything else
  (Authorization, Cookie, X-... tokens) is "scoped": it is only ever sent to the host it was meant for,
  never to another host that a playlist, a redirect or a page happens to point at, never written to the
  history file, never put on a command line.
* Manifest checks. HLS/DASH playlists a website serves are untrusted. They are read by yt-dlp from a
  temporary file:// copy, so a playlist that names file:///... (or a path that resolves next to the copy)
  would pull local files into the download. safe_manifest() refuses those and pins every address to the
  web address the playlist came from.
* Small guards: web-address-only checks, proxy checks, private (0600) files.
"""

from __future__ import annotations

import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import yt_dlp
from yt_dlp.networking import Request as _YdlRequest

# ---- headers ----------------------------------------------------------------------------------------

PLAIN_HEADERS = frozenset({"user-agent", "accept", "accept-language", "accept-encoding", "referer", "origin"})
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
_BAD_VALUE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
MAX_HEADERS = 24
MAX_HEADER_VALUE = 2048


def is_plain_header(name: str) -> bool:
    return str(name).lower() in PLAIN_HEADERS


def split_headers(headers: dict | None) -> tuple[dict, dict]:
    """(plain, scoped): the headers that may go to any host, and the ones that may only go to their own."""
    plain, scoped = {}, {}
    for k, v in (headers or {}).items():
        (plain if is_plain_header(k) else scoped)[str(k)] = str(v)
    return plain, scoped


def plain_headers(headers: dict | None) -> dict:
    return split_headers(headers)[0]


def clean_header_pairs(raw, *, allow=None) -> dict:
    """Headers from outside (the extension, an API call) with anything malformed dropped: names must be
    token characters, values single-line and short. allow(name) -> bool narrows which names are kept."""
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if len(out) >= MAX_HEADERS:
            break
        if not isinstance(k, str) or not isinstance(v, str) or not _HEADER_NAME.match(k) or _BAD_VALUE.search(v):
            continue
        if allow is not None and not allow(k):
            continue
        out[k] = v[:MAX_HEADER_VALUE]
    return out


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(str(url)).hostname or "").lower()
    except ValueError:
        return ""


def same_host(a: str, b: str) -> bool:
    ha = host_of(a)
    return bool(ha) and ha == host_of(b)


def scoped_for(url: str, groups) -> dict:
    """The scoped headers that may be sent to url. groups: [(headers, scope_url)]: each group's headers go
    only to the host of its scope_url."""
    out: dict[str, str] = {}
    for headers, scope_url in groups or ():
        if headers and same_host(url, scope_url):
            out.update(headers)
    return out


def child_headers(headers: dict | None, parent_url: str, child_urls) -> dict:
    """Headers for downloads fanned out of a playlist/page: the scoped ones only if every child is on the
    parent's own host (a playlist can list any address it likes)."""
    plain, scoped = split_headers(headers)
    if scoped and all(same_host(u, parent_url) for u in child_urls):
        return {**plain, **scoped}
    return plain


# Names of headers Grab keeps scoped (lower case); stripped when a redirect leaves the host.
SCOPED_NAMES: set[str] = set()


def _drop_scoped(request) -> None:
    for store in (request.headers, getattr(request, "unredirected_hdrs", {})):
        for k in [k for k in store if str(k).lower() in SCOPED_NAMES]:
            del store[k]


class ScopedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib redirects that don't carry scoped headers (names given) to a different host."""

    def __init__(self, names):
        super().__init__()
        self.names = {str(n).lower() for n in names}

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and host_of(newurl) != host_of(req.full_url):
            for store in (new.headers, new.unredirected_hdrs):
                for k in [k for k in store if str(k).lower() in self.names]:
                    del store[k]
        return new


class ScopedYoutubeDL(yt_dlp.YoutubeDL):
    """yt-dlp that adds scoped headers only to requests for their own host (not to the CDN a playlist
    points at, not across redirects, not through browser-impersonating transports that follow redirects
    themselves)."""

    def __init__(self, params=None, *, scoped_groups=(), **kw):
        super().__init__(params, **kw)
        self.grab_groups = [(dict(h), u) for h, u in scoped_groups if h]
        for h, _u in self.grab_groups:
            SCOPED_NAMES.update(k.lower() for k in h)
        install_redirect_guard()

    def urlopen(self, req):
        if self.grab_groups and not self.params.get("impersonate"):
            if isinstance(req, str):
                req = _YdlRequest(req)
            if isinstance(req, _YdlRequest) and not req.extensions.get("impersonate"):
                extra = scoped_for(req.url, self.grab_groups)
                if extra:
                    # a copy: yt-dlp builds requests from one shared headers dict, and our tokens must not
                    # leak into it (and from there into the requests for other hosts)
                    req = req.copy()
                    for k, v in extra.items():
                        if k not in req.headers:
                            req.headers[k] = v
        return super().urlopen(req)


_guard_installed = False


def install_redirect_guard() -> None:
    """Make yt-dlp's urllib and requests transports drop scoped headers when a redirect changes host."""
    global _guard_installed
    if _guard_installed:
        return
    _guard_installed = True
    try:
        from yt_dlp.networking import _urllib
        orig = _urllib.RedirectHandler.redirect_request

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            new = orig(self, req, fp, code, msg, headers, newurl)
            if new is not None and host_of(newurl) != host_of(req.full_url):
                _drop_scoped(new)
            return new
        _urllib.RedirectHandler.redirect_request = redirect_request
    except Exception:  # noqa: BLE001 - that transport isn't there in this yt-dlp
        pass
    try:
        from yt_dlp.networking import _requests
        orig_auth = _requests.RequestsSession.rebuild_auth

        def rebuild_auth(self, prepared_request, response):
            orig_auth(self, prepared_request, response)
            if host_of(prepared_request.url) != host_of(response.url):
                for k in [k for k in prepared_request.headers if str(k).lower() in SCOPED_NAMES]:
                    del prepared_request.headers[k]
        _requests.RequestsSession.rebuild_auth = rebuild_auth
    except Exception:  # noqa: BLE001
        pass


# ---- addresses --------------------------------------------------------------------------------------

def is_web_url(url: str) -> bool:
    return str(url).lower().startswith(("http://", "https://"))


def require_web_url(url: str) -> str:
    """Grab downloads web addresses. file:// (a local file) and friends are never fetched, whoever asked."""
    if not is_web_url(url):
        raise RuntimeError("only http(s) links can be downloaded")
    return url


_PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")


def check_proxy(url: str) -> str:
    """The proxy address if it's one Grab can use, "" for none; ValueError for anything else (so a typo
    never quietly turns into a direct connection)."""
    url = (url or "").strip()
    if not url:
        return ""
    p = urllib.parse.urlsplit(url)
    if p.scheme.lower() not in _PROXY_SCHEMES or not p.hostname or re.search(r"[\s\x00-\x1f]", url):
        raise ValueError("proxy must look like http://host:port or socks5://host:port")
    return url


# ---- private files ----------------------------------------------------------------------------------

def write_private(path: Path, text: str) -> None:
    """Write text so that only this user can read the file (0600), replacing it atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---- manifests --------------------------------------------------------------------------------------

class UnsafeManifest(RuntimeError):
    """A playlist that points somewhere other than the web (a local file, ftp...) or can't be read."""


_OK_SCHEMES = ("http", "https", "data")
_LOCAL_SCHEME = re.compile(r"(?<![A-Za-z0-9+.\-])file\s*:", re.IGNORECASE)
_DASH_URL_ATTRS = {"media", "initialization", "sourceurl", "index", "href", "mediaurl", "url", "location"}


def _check_address(value: str, what: str) -> None:
    v = (value or "").strip()
    if not v:
        return
    try:
        scheme = urllib.parse.urlsplit(v).scheme.lower()
    except ValueError:
        raise UnsafeManifest(f"playlist has an unreadable address ({what})") from None
    if scheme and scheme not in _OK_SCHEMES:
        raise UnsafeManifest(f"playlist refers to a non-web address ({what}: {scheme}:)")
    if v.startswith("\\\\"):
        raise UnsafeManifest(f"playlist refers to a network path ({what})")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def safe_hls(body: str, base_url: str) -> str:
    """The playlist with every address made absolute against base_url; raises UnsafeManifest if any
    address isn't http(s)/data."""
    if not is_web_url(base_url):
        raise UnsafeManifest("playlist has no web address to resolve against")
    out = []
    for raw in body.splitlines():
        s = raw.strip()
        if not s:
            out.append(raw)
        elif s.startswith("#"):
            def fix(m):
                _check_address(m.group(1), "URI")
                return f'URI="{urllib.parse.urljoin(base_url, m.group(1))}"'
            out.append(re.sub(r'URI="([^"]*)"', fix, raw))
        else:
            _check_address(s, "segment")
            out.append(urllib.parse.urljoin(base_url, s))
    return "\n".join(out) + "\n"


_NAMESPACES = {
    "": "urn:mpeg:dash:schema:mpd:2011",
    "xlink": "http://www.w3.org/1999/xlink",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "cenc": "urn:mpeg:cenc:2013",
    "mspr": "urn:microsoft:playready",
}


def safe_dash(body: str, base_url: str) -> str:
    """The MPD with every address checked and the playlist's own base made an absolute web address, so
    nothing in it can resolve to the temporary file:// copy yt-dlp reads it from."""
    if not is_web_url(base_url):
        raise UnsafeManifest("playlist has no web address to resolve against")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", body, re.IGNORECASE):
        raise UnsafeManifest("playlist declares XML entities")
    if _LOCAL_SCHEME.search(body):
        raise UnsafeManifest("playlist refers to a local file")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise UnsafeManifest(f"playlist isn't valid XML ({e})") from None
    if _local(root.tag).lower() != "mpd":
        raise UnsafeManifest("not a DASH playlist")
    for el in root.iter():
        name = _local(el.tag).lower()
        if name in ("baseurl", "location"):
            _check_address(el.text or "", name)
        for attr, value in el.attrib.items():
            if _local(attr).lower() in _DASH_URL_ATTRS:
                _check_address(value, _local(attr))
    tops = [c for c in root if _local(c.tag).lower() == "baseurl"]
    if not tops:
        base_dir = urllib.parse.urljoin(base_url, ".")
        esc = base_dir.replace("&", "&amp;").replace("<", "&lt;")

        def inject(m):
            prefix = m.group(2) or ""
            return f"{m.group(1)}<{prefix}BaseURL>{esc}</{prefix}BaseURL>"
        return re.sub(r"(<((?:[\w.-]+:)?)MPD\b[^>]*>)", lambda m: inject(m), body, count=1, flags=re.IGNORECASE)
    if all(is_web_url((c.text or "").strip()) for c in tops):
        return body
    for c in tops:
        c.text = urllib.parse.urljoin(base_url, (c.text or "").strip())
    for prefix, uri in _NAMESPACES.items():
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            pass
    return ET.tostring(root, encoding="unicode")


def safe_manifest(body: str, base_url: str, kind: str) -> str:
    """A playlist some website served, made safe to hand to yt-dlp as a local file (see module doc)."""
    return safe_dash(body, base_url) if kind == "dash" else safe_hls(body, base_url)
