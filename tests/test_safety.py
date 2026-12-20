"""Secrets and local files stay where they belong (grab/safety.py).

* Authorization / X-... tokens go only to the host they were captured for: not to a redirect target, not to the
  CDN a playlist points at, not onto aria2c's command line, not into the history file.
* A playlist some website serves can't make Grab read local files (file:// segments, or paths that resolve next to
  the temporary copy yt-dlp reads it from).
* Grab never fetches file:// links, and a bad proxy is an error, not a quiet direct connection.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from grab import safety
from grab.core import Job, Manager, Options, job_details, parse_urls

from conftest import run

SECRET = {"Authorization": "Bearer SECRET-TOKEN-123", "X-Playback-Token": "tok-SECRET-456"}


def _names(h: dict) -> set[str]:
    return {k.lower() for k in h}


class Site:
    """A tiny recording web server. route(site, handler, path) -> None to answer 404, or (code, headers, body)."""

    def __init__(self, route, host="127.0.0.1"):
        self.seen: list[tuple[str, dict]] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                path = self.path
                site.seen.append((path, {k.lower(): v for k, v in self.headers.items()}))
                out = route(site, self, path)
                code, headers, body = out if out else (404, {}, b"")
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer((host, 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def url(self, path="/", host="127.0.0.1"):
        return f"http://{host}:{self.port}{path}"

    def headers_for(self, path_prefix) -> list[dict]:
        return [h for p, h in self.seen if p.startswith(path_prefix)]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def sites():
    made = []

    def make(route, host="127.0.0.1"):
        s = Site(route, host)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def _leaks(seen_headers: list[dict]) -> set[str]:
    return {n for h in seen_headers for n in h if n in ("authorization", "x-playback-token")}


# ---- header scoping -------------------------------------------------------------------------------------

def test_plain_and_scoped_headers():
    plain, scoped = safety.split_headers({"User-Agent": "UA", "Referer": "https://a/", "Origin": "https://a",
                                          "Authorization": "x", "Cookie": "a=b", "X-Token": "t", "Accept": "*/*"})
    assert set(plain) == {"User-Agent", "Referer", "Origin", "Accept"}
    assert set(scoped) == {"Authorization", "Cookie", "X-Token"}
    assert safety.same_host("https://CDN.example.com/a", "http://cdn.example.com:8080/b")
    assert not safety.same_host("https://cdn.example.com/a", "https://evil.example.net/a")
    assert not safety.same_host("", "")
    # header values/names from outside are checked, not trusted
    clean = safety.clean_header_pairs({"X-A": "ok", "X-B\r\nEvil": "v", "X-C": "line\nbreak", "X-D": 5, "X-E": "e" * 5000})
    assert set(clean) == {"X-A", "X-E"} and len(clean["X-E"]) == safety.MAX_HEADER_VALUE
    # a playlist's children only inherit tokens when they are on the parent's own host
    h = {"User-Agent": "UA", **SECRET}
    assert set(safety.child_headers(h, "https://a.example/p", ["https://a.example/1"])) == set(h)
    assert set(safety.child_headers(h, "https://a.example/p", ["https://a.example/1", "https://evil.example/2"])) == {"User-Agent"}


def test_secret_headers_never_reach_the_history_file(tmp_path):
    job = Job("https://a.example/v.m3u8", Options(out_dir=str(tmp_path), headers={"User-Agent": "UA", "Referer": "https://a/", **SECRET},
                                                  proxy_url="http://127.0.0.1:3128"))
    job.status = "done"
    rec = job.to_record()
    assert rec["opts"]["headers"] == {"User-Agent": "UA", "Referer": "https://a/"}
    assert job.opts.headers["Authorization"]  # the running job still has them in memory
    assert "SECRET" not in json.dumps(rec)

    state = tmp_path / "state" / "history.json"
    mgr = Manager(1, str(state))
    mgr.jobs[job.id] = job
    mgr.save()
    text = state.read_text()
    assert "SECRET" not in text and "Authorization" not in text and "X-Playback-Token" not in text
    assert stat.S_IMODE(state.stat().st_mode) == 0o600  # the history (links, proxy login) is for this user only
    # ... and an old file that still has them is cleaned on load
    again = Job.from_record({**rec, "opts": {**rec["opts"], "headers": {"X-Token": "old", "User-Agent": "UA"}}})
    assert again.opts.headers == {"User-Agent": "UA"}
    # "Copy details" names scoped headers but never shows their values
    text = job_details(job)
    assert "SECRET" not in text and "'Authorization': '(hidden)'" in text and "'User-Agent': 'UA'" in text


@pytest.mark.parametrize("legacy", [False, True], ids=["requests", "urllib"])
def test_ytdlp_sends_tokens_only_to_their_own_host(sites, legacy):
    other = sites(lambda s, h, p: (200, {}, b"ok"), host="127.0.0.1")
    home = sites(lambda s, h, p: (302, {"Location": other.url("/moved", "localhost")}, b"") if p.startswith("/redirect")
                 else (200, {}, b"ok"))
    params = {"quiet": True, **({"compat_opts": ["prefer-legacy-http-handler"]} if legacy else {})}
    with safety.ScopedYoutubeDL(params, scoped_groups=[(SECRET, home.url("/"))]) as ydl:
        ydl.urlopen(home.url("/direct")).read()
        ydl.urlopen(other.url("/segment", "localhost")).read()          # another host (a CDN a playlist names)
        ydl.urlopen(home.url("/redirect")).read()                       # a redirect that leaves the host
    assert _names(home.headers_for("/direct")[0]) >= {"authorization", "x-playback-token"}   # its own host: sent
    assert _leaks(other.headers_for("/segment")) == set()
    assert _leaks(other.headers_for("/moved")) == set()
    assert _names(home.headers_for("/redirect")[0]) >= {"authorization"}  # the first hop (own host) had them


def test_ytdlp_impersonation_never_gets_tokens(sites):
    home = sites(lambda s, h, p: (200, {}, b"ok"))
    with safety.ScopedYoutubeDL({"quiet": True, "impersonate": None}, scoped_groups=[(SECRET, home.url("/"))]) as ydl:
        ydl.params["impersonate"] = "chrome"  # libcurl follows redirects itself, with every header: so none are sent
        try:
            ydl.urlopen(home.url("/x")).read()
        except Exception:  # noqa: BLE001 - the transport may be missing; only what was sent matters
            pass
    assert _leaks(home.headers_for("/x")) == set()


def test_direct_download_keeps_tokens_off_other_hosts(sites, out):
    body = os.urandom(200_000)
    other = sites(lambda s, h, p: (200, {"Content-Type": "application/zip"}, body))
    home = sites(lambda s, h, p: (302, {"Location": other.url("/after", "localhost")}, b"") if p.startswith("/file")
                 else None)
    for aria2 in (False, True):  # aria2c would hand them to every host on the way: Grab uses plain HTTP instead
        jobs = run([home.url("/file.zip")], out / str(aria2), mode="direct", aria2=aria2, headers={"User-Agent": "UA", **SECRET})
        assert jobs[0].status == "done", jobs[0].error
        assert Path(jobs[0].files[-1]).read_bytes() == body
    assert all(_names(h) >= {"authorization", "x-playback-token"} for h in home.headers_for("/file"))
    assert _leaks(other.headers_for("/after")) == set()


def test_direct_download_fallback_transport_follows_redirects_without_tokens(sites, out):
    """The Chrome-TLS retry (after urllib failed) follows redirects itself, so it can drop tokens at a new host."""
    body = os.urandom(150_000)
    other = sites(lambda s, h, p: (200, {"Content-Type": "application/zip"}, body))
    calls = {"n": 0}

    def route(s, h, p):
        calls["n"] += 1
        if calls["n"] == 1:
            return 500, {}, b"first try fails"
        return 302, {"Location": other.url("/after", "localhost")}, b""
    home = sites(route)
    jobs = run([home.url("/file.zip")], out, mode="direct", aria2=False, headers=SECRET)
    assert jobs[0].status == "done", jobs[0].error
    assert Path(jobs[0].files[-1]).read_bytes() == body
    assert len(home.seen) >= 2 and _names(home.seen[-1][1]) >= {"authorization"}
    assert _leaks(other.headers_for("/after")) == set()


def test_hls_stream_tokens_stay_on_the_playlists_host(sites, media, out):
    """A playlist whose segments live on another host: yt-dlp fetches them, but without the tokens."""
    hls = media / "files" / "hls"
    segs = sites(lambda s, h, p: (200, {"Content-Type": "video/mp2t"}, (hls / p.lstrip("/").split("?")[0]).read_bytes())
                 if (hls / p.lstrip("/").split("?")[0]).is_file() else None)

    def playlist(s, h, p):
        if not p.startswith("/stream.m3u8"):
            return None
        text = (hls / "index.m3u8").read_text()
        text = re.sub(r"^(index\d+\.ts)$", lambda m: segs.url("/" + m.group(1), "localhost"), text, flags=re.M)
        return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, text.encode()
    home = sites(playlist)
    jobs = run([home.url("/stream.m3u8")], out, headers={"User-Agent": "UA", **SECRET}, title="tokens", compat=False)
    assert jobs[0].status == "done", (jobs[0].error, jobs[0].log[-5:])
    assert _names(home.headers_for("/stream.m3u8")[0]) >= {"authorization", "x-playback-token"}
    assert segs.seen and _leaks([h for _, h in segs.seen]) == set()


def test_playlist_children_on_other_hosts_do_not_inherit_tokens(sites, media, out):
    """A page whose playlist lists items on another host: that host never gets this link's tokens."""
    other = sites(lambda s, h, p: (200, {}, b"x"))
    parent = Job("https://a.example/list", Options(headers={"User-Agent": "UA", **SECRET}))
    kept = safety.child_headers(parent.opts.headers, parent.url, [other.url("/1")])
    assert kept == {"User-Agent": "UA"}


# ---- playlists that point at local files ---------------------------------------------------------------

HLS_URL = "https://cdn.example.com/v/master.m3u8"


def test_hls_playlist_is_pinned_to_the_web():
    out = safety.safe_manifest("#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k.key\"\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:2,\nseg1.ts\n"
                               "#EXTINF:2,\n/abs/seg2.ts\n#EXTINF:2,\nhttps://other.example/seg3.ts\n", HLS_URL, "hls")
    assert 'URI="https://cdn.example.com/v/k.key"' in out and 'URI="https://cdn.example.com/v/init.mp4"' in out
    assert "https://cdn.example.com/v/seg1.ts" in out and "https://cdn.example.com/abs/seg2.ts" in out
    assert "https://other.example/seg3.ts" in out
    for bad in ("file:///etc/hosts", "FILE:///etc/hosts", "file:/etc/hosts", "ftp://x.example/a.ts", "gopher://x/", "\\\\server\\share\\a.ts"):
        with pytest.raises(safety.UnsafeManifest):
            safety.safe_manifest(f"#EXTM3U\n#EXTINF:2,\n{bad}\n", HLS_URL, "hls")
        with pytest.raises(safety.UnsafeManifest):
            safety.safe_manifest(f'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{bad}"\n#EXTINF:2,\nseg.ts\n', HLS_URL, "hls")
    with pytest.raises(safety.UnsafeManifest):  # nothing to resolve against: relative names would land next to the temp file
        safety.safe_manifest("#EXTM3U\nseg.ts\n", "file:///tmp/x/manifest.m3u8", "hls")


MPD = ('<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" type="static">'
       '{base}<Period><AdaptationSet mimeType="video/mp4"><Representation id="v" bandwidth="1000" width="640" height="360">'
       '{rep}<SegmentTemplate media="{media}" initialization="init.mp4" timescale="1" duration="2"/></Representation></AdaptationSet></Period></MPD>')


def _mpd(base="", rep="", media="seg-$Number$.m4s"):
    return MPD.format(base=base, rep=rep, media=media)


def test_dash_playlist_is_pinned_to_the_web():
    url = "https://cdn.example.com/v/manifest.mpd"
    out = safety.safe_manifest(_mpd(), url, "dash")  # no base of its own: the web address it came from is injected
    assert "<BaseURL>https://cdn.example.com/v/</BaseURL>" in out and out.index("<BaseURL>") < out.index("<Period>")
    out = safety.safe_manifest(_mpd(base="<BaseURL>../media/</BaseURL>"), url, "dash")  # relative base: made absolute
    assert "https://cdn.example.com/media/" in out and "../media/" not in out
    abs_base = _mpd(base="<BaseURL>https://other.example/m/</BaseURL>")
    assert safety.safe_manifest(abs_base, url, "dash") == abs_base  # an absolute web base is left alone
    for evil in ("file:///etc/hosts", "FILE:///etc/hosts", "file:/etc/hosts", "ftp://x/a"):
        for body in (_mpd(base=f"<BaseURL>{evil}</BaseURL>"), _mpd(rep=f"<BaseURL>{evil}</BaseURL>"), _mpd(media=evil)):
            with pytest.raises(safety.UnsafeManifest):
                safety.safe_manifest(body, url, "dash")
    with pytest.raises(safety.UnsafeManifest):
        safety.safe_manifest('<!DOCTYPE MPD [<!ENTITY a "b">]>' + _mpd(), url, "dash")
    with pytest.raises(safety.UnsafeManifest):
        safety.safe_manifest("<MPD", url, "dash")
    with pytest.raises(safety.UnsafeManifest):
        safety.safe_manifest(_mpd(), "file:///tmp/m.mpd", "dash")
    prefixed = _mpd().replace("<MPD ", "<d:MPD ").replace("</MPD>", "</d:MPD>").replace('xmlns="', 'xmlns:d="')
    assert "<d:BaseURL>https://cdn.example.com/v/</d:BaseURL>" in safety.safe_manifest(prefixed, url, "dash")


def test_a_playlist_naming_a_local_file_never_copies_it(sites, out, tmp_path):
    """The real thing: a link that serves an HLS playlist whose segment is a file on this Mac."""
    secret_file = tmp_path / "private.txt"
    secret_file.write_text("TOP-SECRET-LOCAL-FILE " * 5000)
    evil_hls = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{secret_file.as_uri()}\n#EXT-X-ENDLIST\n"
    evil_hls_rel = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n../../../../../../../../../../.." + str(secret_file) + "\n#EXT-X-ENDLIST\n"
    evil_mpd = _mpd(base=f"<BaseURL>{secret_file.as_uri()}</BaseURL>")
    evil_mpd_rel = _mpd(base=f"<BaseURL>../../../../../../../../../..{os.path.dirname(secret_file)}/</BaseURL>", media="private.txt")

    def route(s, h, p):
        if p.startswith("/hls-abs"):
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, evil_hls.encode()
        if p.startswith("/hls-rel"):
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, evil_hls_rel.encode()
        if p.startswith("/mpd-abs"):
            return 200, {"Content-Type": "application/dash+xml"}, evil_mpd.encode()
        if p.startswith("/mpd-rel"):
            return 200, {"Content-Type": "application/dash+xml"}, evil_mpd_rel.encode()
        return None
    site = sites(route)
    for name in ("hls-abs.m3u8", "hls-rel.m3u8", "mpd-abs.mpd", "mpd-rel.mpd"):
        o = out / name
        jobs = run([site.url("/" + name)], o, mode="direct", aria2=False, title=name)
        assert jobs[0].status == "error", (name, jobs[0].status, jobs[0].files)
        copied = [f for f in o.rglob("*") if f.is_file() and b"TOP-SECRET-LOCAL-FILE" in f.read_bytes()[:200_000]] if o.exists() else []
        assert not copied, (name, copied)


def test_local_file_links_are_never_downloads(tmp_path, out):
    local = tmp_path / "private.txt"
    local.write_text("LOCAL-DATA")
    assert parse_urls(f"{local.as_uri()}\nFILE:///etc/hosts\nhttps://a.example/x.mp4") == ["https://a.example/x.mp4"]
    # even if one reaches the engine some other way (a feed, an extractor), it refuses
    from grab.core import run_job
    job = Job(local.as_uri(), Options(out_dir=str(out), mode="direct", aria2=False))
    with pytest.raises(RuntimeError, match="http"):
        run_job(job, Manager(1))
    assert not [f for f in out.rglob("*") if f.is_file()]
    from grab.extract import extract_media
    assert extract_media(local.as_uri()).error


# ---- proxies --------------------------------------------------------------------------------------------

def test_proxy_must_be_a_proxy_address():
    assert safety.check_proxy("") == "" and safety.check_proxy("  http://127.0.0.1:8080 ") == "http://127.0.0.1:8080"
    assert safety.check_proxy("socks5h://user:pw@127.0.0.1:1080")
    for bad in ("file:///etc/hosts", "127.0.0.1:8080", "ftp://x:21", "http://", "http://a b", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            safety.check_proxy(bad)


def test_a_chosen_proxy_beats_the_speed_limiters_and_bad_ones_fail(out):
    from grab.core import _proxy_for
    job = Job("https://a.example/x", Options(proxy_url="http://10.1.2.3:3128"))
    job.proxy = "http://127.0.0.1:9999"  # the speed limiter's local proxy would connect straight out
    assert _proxy_for(job) == "http://10.1.2.3:3128"
    job.opts.proxy_url = ""
    assert _proxy_for(job) == "http://127.0.0.1:9999"
    job.opts.proxy_url = "file:///etc/hosts"
    with pytest.raises(RuntimeError):
        _proxy_for(job)


def test_cli_rejects_a_bad_proxy(capsys):
    from grab.cli import build_parser, options_from_args
    args = build_parser().parse_args(["--proxy", "nonsense", "https://a.example/x"])
    with pytest.raises(SystemExit) as e:
        options_from_args(args)
    assert e.value.code == 2 and "--proxy" in capsys.readouterr().err


def test_private_files(tmp_path):
    p = tmp_path / "d" / "prefs.json"
    safety.write_private(p, "{}")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and p.read_text() == "{}"
    safety.write_private(p, "{\"a\": 1}")
    assert json.loads(p.read_text()) == {"a": 1} and not list(p.parent.glob("*.tmp"))


def test_deep_scan_replays_only_referer_and_tokens_never_cookies():
    from grab.browser import _replayable_headers
    got = _replayable_headers({"Cookie": "sid=1", "cookie": "x", "Referer": "https://a/", "Authorization": "t", "X-Token": "y",
                               "sec-ch-ua": "z", "Sec-Fetch-Mode": "cors", ":authority": "a", "User-Agent": "HeadlessChrome",
                               "Accept": "*/*"})
    assert set(got) == {"Referer", "Authorization", "X-Token"}
