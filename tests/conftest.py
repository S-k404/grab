"""Shared fixtures: a local test website (no internet needed) and helpers to run downloads.

The test site serves real media made with ffmpeg plus a few deliberately awkward endpoints:
  /files/...   normal static files with Range support
  /picky/...   rejects Range requests bigger than 4 MB with 503 (forces the auto-fix path)
  /slow/...    sends at ~1 MB/s so a download can be paused mid-way
  /protected/  video bytes only with the player page as Referer (403 otherwise), like many video CDNs
  /player.html a video page (for the browser-extension test) playing protected MP4 + HLS
  /feed.xml    an RSS feed (newest first) of the episodes listed in feed.txt - tests add episodes to it
  /page.html   a web page with no media in it
  anything missing -> 404
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from grab.core import Manager, Options


@pytest.fixture(autouse=True, scope="session")
def _never_touch_the_real_grab_folder(tmp_path_factory):
    """Tests get their own Grab folder; fail loudly if anything writes to the real one."""
    import os
    import sys
    if sys.platform == "darwin":
        real = Path.home() / "Library/Application Support/Grab"
    elif sys.platform.startswith("win"):
        real = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Grab"
    else:
        real = Path.home() / ".config" / "grab"
    os.environ["GRAB_STATE_DIR"] = str(tmp_path_factory.mktemp("grab-state"))
    before = {p: p.stat().st_mtime for p in real.rglob("*") if p.is_file() and "runtime" not in p.parts} if real.exists() else {}
    yield
    after = {p: p.stat().st_mtime for p in real.rglob("*") if p.is_file() and "runtime" not in p.parts} if real.exists() else {}
    app_files = {"history.json", "prefs.json", "update.json", "watch.json"}  # the running app saves these itself
    changed = [str(p) for p in after if (p not in before and p.name not in app_files and not p.name.endswith(".tmp"))
               or ("logins" in p.parts and before.get(p) != after[p])]
    assert not changed, f"tests touched the real Grab folder: {changed}"


def pytest_addoption(parser):
    parser.addoption("--online", action="store_true", help="also run tests that use real sites (YouTube, Flickr)")


def pytest_configure(config):
    config.addinivalue_line("markers", "online: needs the internet; run with --online")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--online"):
        return
    skip = pytest.mark.skip(reason="needs --online")
    for item in items:
        if "online" in item.keywords:
            item.add_marker(skip)


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="session")
def media(tmp_path_factory) -> Path:
    """Generate the test site's files once per test run."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    root = tmp_path_factory.mktemp("site")
    (root / "files").mkdir()
    # 12 s noisy video (~13 MB) so it is bigger than one 10 MB download chunk
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30", "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "12", "-vf", "noise=alls=60:allf=t", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-b:v", "10M",
            "-minrate", "10M", "-maxrate", "10M", "-bufsize", "4M", "-c:a", "aac", "-shortest", str(root / "files/clip.mp4"))
    # a short HLS stream (playlist + 1-second segments)
    (root / "files/hls").mkdir()
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-f", "lavfi", "-i", "sine=frequency=330", "-t", "6",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac", "-f", "hls", "-hls_time", "1",
            "-hls_playlist_type", "vod", str(root / "files/hls/index.m3u8"))
    (root / "files/data.zip").write_bytes(os.urandom(3 * 1024 * 1024))
    (root / "files/big.bin").write_bytes(os.urandom(6 * 1024 * 1024))
    (root / "page.html").write_text("<html><body><h1>No video here</h1><p>Just text.</p></body></html>")
    for n in range(1, 5):  # short episodes for the watch-list tests
        _ffmpeg("-f", "lavfi", "-i", f"testsrc=size=320x240:rate=15", "-f", "lavfi", "-i", f"sine=frequency={200 + 100 * n}",
                "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
                str(root / f"files/ep{n}.mp4"))
    (root / "feed.txt").write_text("ep2\nep1\n")
    # sources YouTube serves at 1440p/4K: VP9 (WebM, Opus audio) and 10-bit HDR AV1
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-f", "lavfi", "-i", "sine=frequency=500", "-t", "3",
            "-c:v", "libvpx-vp9", "-b:v", "2M", "-deadline", "realtime", "-cpu-used", "8", "-c:a", "libopus", "-shortest",
            str(root / "files/vp9.webm"))
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-f", "lavfi", "-i", "sine=frequency=600", "-t", "3",
            "-c:v", "libsvtav1", "-preset", "12", "-pix_fmt", "yuv420p10le", "-svtav1-params",
            "color-primaries=9:transfer-characteristics=16:matrix-coefficients=9", "-c:a", "aac", "-shortest",
            str(root / "files/hdr_av1.mp4"))
    # H.264 in 4:4:4 (QuickTime can't play it, so it must be converted) and HEVC already tagged hvc1 (must be left alone)
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=15", "-f", "lavfi", "-i", "sine=frequency=700", "-t", "2",
            "-c:v", "libx264", "-pix_fmt", "yuv444p", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
            str(root / "files/h264_444.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=15", "-f", "lavfi", "-i", "sine=frequency=800", "-t", "2",
            "-c:v", "libx265", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-tag:v", "hvc1", "-c:a", "aac", "-shortest",
            str(root / "files/hevc_hvc1.mp4"))
    # what a MediaSource player is fed: fragmented MP4 (H.264 baseline + AAC), 4 seconds
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-f", "lavfi", "-i", "sine=frequency=900", "-t", "4",
            "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.0", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest", "-movflags", "frag_keyframe+empty_moov+default_base_moof", str(root / "files/frag.mp4"))
    (root / "files/hls/master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360\nindex.m3u8\n")
    (root / "files/tiny-preview.mp4").write_bytes((root / "files/clip.mp4").read_bytes()[:100_000])
    shutil.copyfile(root / "files/ep1.mp4", root / "files/ep1.mov")
    (root / "spa.html").write_text("""<!doctype html><html><head><title>Dynamic SPA Player</title></head><body>
<div id="app">Loading player...</div>
<script>
setTimeout(() => {
  fetch("/files/hls/master.m3u8").then(r => r.text()).then(() => fetch("/files/hls/index.m3u8"));
}, 100);
</script></body></html>""")
    (root / "embed_player.html").write_text("""<!doctype html><html><head><title>Embedded Frame</title></head><body>
<script>
const cfg = {"hlsUrl": "\\/files\\/hls\\/master.m3u8"};
</script></body></html>""")
    (root / "embed_host.html").write_text("""<!doctype html><html><head><title>Hosted Video Article</title></head><body>
<h1>Article</h1><iframe src="/embed_player.html"></iframe></body></html>""")
    # things to point at, for the extension's hover button (a fixed layout, so everything is in view)
    (root / "hover.html").write_text("""<!doctype html><html><head><title>Hover Page</title><style>
body { margin: 0; padding: 16px; display: grid; grid-template-columns: repeat(3, 240px); gap: 16px; }
.box { width: 240px; height: 170px; position: relative; }
.box img, .box video { width: 240px; height: 170px; display: block; }
.cover { position: absolute; inset: 0; }
.tile { width: 240px; height: 170px; background: url('/files/pics/bg.jpg') center / cover; }
</style></head><body>
<div class="box" id="linked"><a href="/files/pics/wide.jpg"><img src="/files/pics/thumb.jpg" alt="Sunset"></a></div>
<div class="box" id="covered"><img src="/files/pics/lazy.jpg" alt="Under a see-through layer"><div class="cover"></div></div>
<div class="box" id="small"><img src="/files/pics/large.jpg" style="width:90px;height:60px" alt="Too small for a button"></div>
<div class="box" id="video"><video src="/files/ep1.mp4" muted preload="metadata"></video></div>
<div class="tile" id="bg"></div>
<div class="box" id="text"><p>Just text.</p></div>
</body></html>""")
    (root / "watch").mkdir()
    (root / "watch/ep1.html").write_text("""<!doctype html><html><head><title>Episode 1</title></head><body>
<video src="/files/ep1.mp4" controls></video></body></html>""")
    # videos and their thumbnails: one that can be read, two that can't, and an article with a player among its photos
    (root / "cover_webm.html").write_text("""<!doctype html><html><head><title>Webm With Cover</title><meta property="og:image" content="/files/pics/wide.jpg">
<script type="application/ld+json">{"@type": "VideoObject", "name": "Webm With Cover", "thumbnailUrl": "/files/pics/wide.jpg", "contentUrl": "/files/vp9.webm"}</script>
</head><body><video src="/files/vp9.webm" poster="/files/pics/wide.jpg"></video></body></html>""")
    (root / "no_source.html").write_text("""<!doctype html><html><head><title>Unreadable Player</title><meta property="og:type" content="video.other">
<meta property="og:image" content="/files/pics/wide.jpg"></head><body><video poster="/files/pics/wide.jpg"></video><img src="/files/pics/big.png" alt="Next video"></body></html>""")
    (root / "watch/lost.html").write_text("""<!doctype html><html><head><title>Lost Video</title></head><body><img src="/files/pics/wide.jpg"></body></html>""")
    (root / "article.html").write_text("""<!doctype html><html><head><title>Photo Story</title><meta property="og:type" content="article"></head><body>
<video poster="/files/pics/wide.jpg"></video><img src="/files/pics/big.png" alt="One"><img src="/files/pics/large.jpg" alt="Two"></body></html>""")
    # a stand-in for new and old Reddit's posts (the test browser maps www.reddit.com to this site)
    (root / "reddit.html").write_text("""<!doctype html><html><head><title>r/pics</title><style>
#feed { width: 600px; }
shreddit-post { display: block; height: 90px; border: 1px solid #ccc; margin-bottom: 8px; }
.thing { width: 600px; margin: 8px 0; } ul.flat-list { list-style: none; display: flex; gap: 10px; }
</style></head><body>
<div id="feed">
  <article><shreddit-post permalink="/r/pics/comments/aaa111/a_picture/" post-type="image">A picture</shreddit-post></article>
  <article><shreddit-post permalink="/r/pics/comments/bbb222/just_words/" post-type="text">Just words</shreddit-post></article>
</div>
<div class="thing link" data-permalink="/r/pics/comments/ccc333/old_picture/" data-domain="i.redd.it"><div class="entry">
  <ul class="flat-list buttons"><li><a href="#">comments</a></li></ul></div></div>
<div class="thing link" data-permalink="/r/pics/comments/ddd444/old_words/" data-domain="self.pics"><div class="entry">
  <ul class="flat-list buttons"><li><a href="#">comments</a></li></ul></div></div>
<script>
// infinite scroll: another post arrives later
setTimeout(() => document.querySelector("#feed").insertAdjacentHTML("beforeend",
  '<article><shreddit-post permalink="/r/pics/comments/eee555/a_video/" post-type="video">A video</shreddit-post></article>'), 1200);
</script></body></html>""")
    (root / "files_index.html").write_text("""<!doctype html><html><head><title>Release Bundle</title></head><body>
<a href="/files/ep1.mp4">Episode One</a>
<a href="/files/ep2.mp4">Episode Two</a>
<a href="/files/data.zip">Checksum Archive</a>
</body></html>""")
    (root / "player.html").write_text("""<!doctype html><html><head><title>My Test Video Page</title></head><body>
<h1>Player</h1>
<video id="v" src="/protected/clip.mp4" autoplay muted playsinline></video>
<script>
  // what a typical HLS player does: load the master playlist, then the quality it picks
  fetch("/protected/hls/master.m3u8").then(r => r.text()).then(() => fetch("/protected/hls/index.m3u8"));
  fetch("/files/tiny-preview.mp4");  // a hover-preview clip that should NOT be offered
</script></body></html>""")
    # delivery styles the extension used to miss: an unlabelled signed-CDN video, a whole video called part1.mp4,
    # a page that rewrites its #hash while playing, and one that only loads a tiny preview plus stream pieces
    (root / "octet.html").write_text("""<!doctype html><html><head><title>Octet page</title></head><body>
<video src="/octet/abc123?sig=1" autoplay muted playsinline></video></body></html>""")
    (root / "parts.html").write_text("""<!doctype html><html><head><title>Parts page</title></head><body>
<video src="/parts/video_part1.mp4" autoplay muted playsinline></video></body></html>""")
    (root / "hash.html").write_text("""<!doctype html><html><head><title>Hash page</title></head><body>
<video id="v" src="/files/clip.mp4" autoplay muted playsinline></video>
<script>document.getElementById("v").addEventListener("loadeddata", () => setTimeout(() => { location.hash = "t=5"; }, 800));</script>
</body></html>""")
    (root / "previews.html").write_text("""<!doctype html><html><head><title>Previews page</title></head><body>
<video src="/files/tiny-preview.mp4" autoplay muted playsinline></video>
<script>fetch("/files/hls/index0.ts");</script></body></html>""")
    # a photo page for the extension's "Everything on this page"
    pics = root / "files/pics"
    for name, size in [("big.png", "1200x800"), ("icon.png", "16x16"), ("thumb.jpg", "160x90"), ("wide.jpg", "1600x900"),
                       ("lazy.jpg", "800x600"), ("small.jpg", "300x200"), ("large.jpg", "1200x800"), ("bg.jpg", "900x450"),
                       ("a/image.jpg", "400x300"), ("b/image.jpg", "500x300"), ("noext.png", "400x300")]:
        (pics / name).parent.mkdir(parents=True, exist_ok=True)
        _ffmpeg("-f", "lavfi", "-i", f"testsrc=size={size}", "-frames:v", "1", str(pics / name))
    (pics / "noext.png").rename(pics / "noext")  # like X's pictures: .../media/ID?format=png
    # Valid 1x1 lossless WebP image (no libwebp encoder needed) and 2-frame animated GIF
    (pics / "real.webp").write_bytes(
        b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00\x2f\x00\x00\x00\x10\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
    )
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=4", "-t", "1", str(pics / "anim.gif"))
    # Two-hop iframe embed: outer -> mid -> inner (keeps outer page title)
    (root / "hop_inner.html").write_text("""<!doctype html><html><head><title>Inner Embed</title></head><body>
<script>const cfg = {"file": "/files/ep2.mp4"};</script></body></html>""")
    (root / "hop_mid.html").write_text("""<!doctype html><html><head><title>Middle Frame</title></head><body>
<iframe src="/hop_inner.html"></iframe></body></html>""")
    (root / "hop_outer.html").write_text("""<!doctype html><html><head><title>Two-Hop Article Title</title></head><body>
<iframe src="/hop_mid.html"></iframe></body></html>""")
    # Hostile streaming page with clickjacking overlay, false popup tabs, JS confirm dialog,
    # fake VPN download trap, and a real Download button serving an opaque filename ("720p.mp4")
    (root / "ad_trap.html").write_text("""<!doctype html><html><head><title>Fake Ad Tab</title></head><body>
<h1>Fake Ad Landing</h1><a href="/empty/ad.mp4" download>Fast Download</a></body></html>""")
    (root / "popup_trap.html").write_text("""<!doctype html><html><head>
<title>Watch - Real Documentary Episode 7 | VideoSite</title>
<meta property="og:title" content="Real Documentary Episode 7">
<style>
body { margin: 0; padding: 16px; font: 14px sans-serif; }
#clickjack { position: fixed; inset: 0; opacity: 0.01; z-index: 99999; cursor: pointer; }
.post { max-width: 520px; }
.video-player { width: 480px; height: 270px; background: #112; color: #fff; display: grid; place-items: center; cursor: pointer; }
.video-player video { width: 480px; height: 270px; }
.bar { height: 44px; padding: 8px 0; display: flex; gap: 10px; }
</style></head><body>
<h1>Real Documentary Episode 7</h1>
<div id="clickjack"></div>
<div class="post">
  <div class="video-player" id="vp"><span>Click to watch</span></div>
  <div class="bar" id="bar"></div>
</div>
<script>
const adUrl = () => location.protocol + "//localhost:" + location.port + "/ad_trap.html";
document.getElementById("clickjack").addEventListener("click", () => {
  window.open(adUrl() + "?src=clickjack", "_blank", "noopener");
});
const vp = document.getElementById("vp");
let clicks = 0;
vp.addEventListener("click", () => {
  clicks++;
  if (clicks === 1) {
    // First click opens a false popunder/popup tab
    window.open(adUrl() + "?src=popunder", "_blank");
    vp.innerHTML = "<span>Click again to start player</span>";
    return;
  }
  if (clicks === 2) {
    // Second click triggers a blocking JS confirm dialog + another false tab
    try { window.confirm("Enable browser notifications?"); } catch (_) {}
    window.open(adUrl() + "?src=layer2", "_blank", "noopener");
    vp.innerHTML = "<span>Ready — click to play</span>";
    return;
  }
  if (clicks !== 3) return;
  const v = document.createElement("video");
  v.muted = true; v.playsInline = true; v.src = "/files/ep1.mp4";
  vp.replaceChildren(v);
  v.play().catch(() => {});
  const bar = document.getElementById("bar");
  bar.innerHTML = '<a class="fake-dl" href="' + adUrl() + '?src=vpn">Fast Download (VPN)</a>'
                + '<button class="real-dl">Download</button>';
  bar.querySelector(".real-dl").addEventListener("click", () => {
    const a = document.createElement("a");
    a.href = "/sitedl-opaque/720p.mp4"; a.download = "720p.mp4"; document.body.append(a); a.click(); a.remove();
  });
});
</script></body></html>""")
    (root / "gallery.html").write_text("""<!doctype html><html><head><title>Holiday Photos</title>
<meta property="og:image" content="/files/pics/big.png">
<style>.hero { width: 600px; height: 300px; background: url('/files/pics/bg.jpg') center / cover; }</style></head><body>
<div class="hero"></div>
<img src="/files/pics/big.png" alt="Beach">
<img src="/files/pics/icon.png" width="16" height="16" alt="logo">
<a href="/files/pics/wide.jpg"><img src="/files/pics/thumb.jpg" alt="Sunset"></a>
<img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="/files/pics/lazy.jpg" alt="Later">
<img src="/files/pics/small.jpg" srcset="/files/pics/small.jpg 300w, /files/pics/large.jpg 1200w" sizes="300px" alt="Mountain">
<img src="/files/pics/a/image.jpg"><img src="/files/pics/b/image.jpg">
<img src="/files/pics/noext?format=png">
<video src="/files/ep1.mp4" muted preload="metadata"></video>
</body></html>""")
    # for the extension's crawl: a long list of players that each need two clicks (the first only shows the
    # player), one served as a playlist that calls itself text/plain, a lazy-loaded thumbnail linking to a video
    # page, a link to follow, and a log-out link a crawl must never open
    (root / "crawl.html").write_text("""<!doctype html><html><head><title>Crawl Me</title><style>
body { margin: 0; padding: 16px; font: 14px sans-serif; }
.video-player { width: 480px; height: 270px; background: #223; color: #fff; display: grid; place-items: center; margin-bottom: 700px; }
.video-player video { width: 100%; height: 100%; }
#more a { display: inline-block; position: relative; }
</style></head><body>
<a href="/logout">Log out</a> <a href="/page.html">About</a>
<div class="video-player" data-start="file"><span>Episode one</span></div>
<div class="video-player" data-start="vague"><span>Episode two</span></div>
<div id="more"></div>
<script>
for (const box of document.querySelectorAll(".video-player")) {
  box.addEventListener("click", () => {
    box.dataset.clicks = String(Number(box.dataset.clicks || 0) + 1);
    if (box.dataset.clicks === "1") { box.innerHTML = "<span>Player ready: click to play</span>"; return; }
    if (box.dataset.clicks !== "2") return;
    const v = document.createElement("video");
    v.muted = true; v.playsInline = true;
    box.replaceChildren(v);
    if (box.dataset.start === "file") { v.src = "/files/clip.mp4"; v.play().catch(() => {}); }
    else fetch("/vague/stream?id=2").then((r) => r.text()).then(() => fetch("/vague/index.m3u8"));
  });
}
// the thumbnail only appears once you scroll to the end
addEventListener("scroll", () => {
  if (innerHeight + scrollY < document.documentElement.scrollHeight - 50 || document.querySelector("#more a")) return;
  document.querySelector("#more").innerHTML = '<a href="/crawl_video.html"><img src="/files/pics/thumb.jpg" width="320" height="180"><span>0:03</span></a>';
});
</script></body></html>""")
    (root / "crawl_video.html").write_text("""<!doctype html><html><head><title>Crawl Video Page</title><style>
body { margin: 0; padding: 16px; } .wrap { position: relative; width: 480px; height: 270px; }
video { width: 480px; height: 270px; background: #000; }
.play-button { position: absolute; left: 200px; top: 95px; width: 80px; height: 80px; }
</style></head><body><div class="wrap"><video id="v" muted playsinline></video>
<button class="play-button" aria-label="Play">Play</button></div>
<script>
document.querySelector(".play-button").addEventListener("click", () => {
  const v = document.getElementById("v");
  v.src = "/files/vp9.webm"; v.play().catch(() => {});
});
</script></body></html>""")
    # for the crawl's "press the site's own Download button": players and buttons that only answer real
    # (trusted) clicks, a download that needs the page's cookie and the page as Referer (a normal browser download),
    # a Download menu of qualities, a "Download our app" button it must leave alone, a "Load more" button, a next
    # page, and a Download link that gives an empty file
    feed_js = """<script>
document.cookie = "session=dl1; path=/";
function post(box) {
  box.addEventListener("click", (e) => {
    if (!e.isTrusted) return;
    box.dataset.clicks = String(Number(box.dataset.clicks || 0) + 1);
    if (box.dataset.clicks === "1") { box.innerHTML = "<span>Player ready: click to play</span>"; return; }
    if (box.dataset.clicks !== "2") return;
    const v = document.createElement("video");
    v.muted = true; v.playsInline = true; v.src = "/files/clip.mp4";
    box.replaceChildren(v);
    v.play().catch(() => {});
    const id = box.dataset.id, bar = box.parentElement.querySelector(".bar");
    if (box.dataset.menu) {
      bar.innerHTML = '<button class="dl-toggle">Download ▾</button>';
      bar.firstChild.addEventListener("click", (ev) => {
        if (!ev.isTrusted) return;
        bar.innerHTML += '<div class="menu"><a href="/sitedl/' + id + '-720">720p</a> <a href="/sitedl/' + id + '-1080">1080p</a></div>';
      });
    } else {
      bar.innerHTML = '<button class="download">Download</button>';
      bar.firstChild.addEventListener("click", (ev) => {
        if (!ev.isTrusted) return;
        const a = document.createElement("a");
        a.href = "/sitedl/" + id; a.download = ""; document.body.append(a); a.click(); a.remove();
      });
    }
  });
}
document.querySelectorAll(".video-player").forEach(post);
const more = document.querySelector("#loadmore");
if (more) more.addEventListener("click", () => {
  more.insertAdjacentHTML("beforebegin", '<div class="post"><div class="video-player" data-id="4"><span>Video four</span></div><div class="bar"></div></div>');
  post(more.previousElementSibling.querySelector(".video-player"));
  more.remove();
});
</script>"""
    feed_css = """<style>body { margin: 0; padding: 16px; font: 14px sans-serif; }
.post { margin-bottom: 500px; } .video-player { width: 480px; height: 270px; background: #223; color: #fff; display: grid; place-items: center; }
.video-player video, .post > video { width: 480px; height: 270px; } .bar { height: 40px; padding: 6px 0; }</style>"""
    (root / "dl.html").write_text(f"""<!doctype html><html><head><title>Download Feed</title>{feed_css}</head><body>
<button class="app-btn" onclick="location.href='/app-trap'">Download our app</button>
<div class="post"><div class="video-player" data-id="1"><span>Video one</span></div><div class="bar"></div></div>
<div class="post"><div class="video-player" data-id="2"><span>Video two</span></div><div class="bar"></div></div>
<div class="post"><div class="video-player" data-id="3" data-menu="1"><span>Video three</span></div><div class="bar"></div></div>
<nav><a rel="next" href="/dl2.html">Next ›</a></nav>
{feed_js}</body></html>""")
    (root / "dl2.html").write_text(f"""<!doctype html><html><head><title>Download Feed 2</title>{feed_css}</head><body>
<div class="post"><video src="/files/ep1.mp4" muted playsinline preload="metadata"></video><div class="bar"><a href="/empty/blank.mp4" download>Download</a></div></div>
<button id="loadmore">Load more</button>
{feed_js}</body></html>""")
    # a player embedded from another site (localhost vs 127.0.0.1): the real clicks have to land inside its frame
    (root / "framed.html").write_text("""<!doctype html><html><head><title>Framed Player</title></head><body style="margin:0">
<div style="height: 900px; padding: 16px">Scroll down for the video</div>
<iframe id="f" width="640" height="420" style="border: 6px solid #444; margin-left: 40px"></iframe>
<script>document.getElementById("f").src = location.protocol + "//localhost:" + location.port + "/dlframe.html";</script>
</body></html>""")
    (root / "dlframe.html").write_text(f"""<!doctype html><html><head><title>Embedded</title>{feed_css}</head><body>
<div class="post"><div class="video-player" data-id="9"><span>Embedded video</span></div><div class="bar"></div></div>
{feed_js.replace('"/sitedl/"', '"/framedl/"')}</body></html>""")
    # an endless feed: tall posts, a new one each time you reach the end, so only "scroll to the very end" gets the
    # last; long videos (12 s) at the top and bottom, 2-second ones between (for "skip videos shorter than")
    (root / "endless.html").write_text("""<!doctype html><html><head><title>Endless Feed</title><style>
body { margin: 0; padding: 16px; } .post { height: 1500px; } video { width: 400px; height: 225px; }</style></head><body>
<div id="feed"></div><script>
let n = 0;
function add() {
  n++;
  const src = n === 1 || n === 12 ? "/files/clip.mp4?n=" + n : "/files/ep" + (1 + n % 4) + ".mp4?n=" + n;
  document.querySelector("#feed").insertAdjacentHTML("beforeend", '<div class="post"><video muted playsinline preload="none" src="' + src + '"></video></div>');
}
add(); add();
addEventListener("scroll", () => {
  if (n < 12 && innerHeight + scrollY >= document.documentElement.scrollHeight - 20) setTimeout(add, 200);
});
</script></body></html>""")
    # a player that makes its own video from pieces it fetches (MediaSource): no file or playlist to download, so
    # only recording it works
    (root / "mse.html").write_text("""<!doctype html><html><head><title>MSE Player</title><style>
body { margin: 0; padding: 16px; } .video-player { width: 480px; height: 270px; background: #000; color: #fff; display: grid; place-items: center; }
video { width: 480px; height: 270px; }</style></head><body>
<div class="video-player"><span>Play</span></div><script>
document.querySelector(".video-player").addEventListener("click", function start() {
  const box = document.querySelector(".video-player");
  box.removeEventListener("click", start);
  const v = document.createElement("video");
  v.muted = true; v.playsInline = true;
  const ms = new MediaSource();
  v.src = URL.createObjectURL(ms);
  box.replaceChildren(v);
  ms.addEventListener("sourceopen", async () => {
    const sb = ms.addSourceBuffer('video/mp4; codecs="avc1.42E01E, mp4a.40.2"');
    const data = await (await fetch("/mse/piece")).arrayBuffer();
    sb.addEventListener("updateend", () => { if (ms.readyState === "open") ms.endOfStream(); }, { once: true });
    sb.appendBuffer(data);
  });
  v.play().catch(() => {});
});
</script></body></html>""")
    # players that fetch through the page's own service worker (those requests belong to no tab), and one whose
    # playlist link names the .m3u8 only in its query
    (root / "sw.js").write_text("""self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("message", () => { fetch("/files/hls/master.m3u8?from=worker").then((r) => r.text()); });""")
    (root / "sw_page.html").write_text("""<!doctype html><html><head><title>Worker page</title></head><body>
<script>navigator.serviceWorker.register("/sw.js").then(() => navigator.serviceWorker.ready).then((reg) => reg.active.postMessage("go"));</script>
</body></html>""")
    (root / "query.html").write_text("""<!doctype html><html><head><title>Query page</title></head><body>
<script>fetch("/vague/stream?file=master.m3u8").then((r) => r.text());</script></body></html>""")
    return root


SITE_HITS: list[str] = []  # every path the test site was asked for (the crawl test checks what it opened)


class _Site(BaseHTTPRequestHandler):
    root: Path
    hits: list = SITE_HITS
    flaked: set = set()  # /flaky/ files that already failed once

    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self._serve(head=True)

    def do_GET(self):
        self._serve()

    def _serve(self, head=False):
        path = self.path.split("?")[0]
        self.hits.append(path)
        mode = "normal"
        if path.startswith("/captcha/"):  # a "prove you're human" page until its cookie is there, then a video's page
            solved = "human=yes" in (self.headers.get("Cookie") or "")
            body = (b"<!doctype html><html><head><title>Behind The Check</title></head><body><video src='/files/ep1.mp4' muted></video></body></html>"
                    if solved else
                    b"<!doctype html><html><head><title>Just a moment...</title><meta property='og:image' content='/files/pics/big.png'></head>"
                    b"<body><img src='/files/pics/big.png' width='600' height='400'><p>Verify you are human</p></body></html>")
            self.send_response(200 if solved else 403)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/cut/"):  # hangs up after a fifth of the file
            body = (self.root / "files" / path[len("/cut/"):]).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body[:len(body) // 5])
            self.close_connection = True
            return
        if path.startswith("/picture-as-video/"):  # a video's address that answers with its thumbnail
            body = (self.root / "files/pics/wide.jpg").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/walled/"):  # looks like a picture, answers with a login page
            body = b"<!doctype html><html><body>Please log in</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path == "/feed.xml":
            base = f"http://{self.headers.get('Host')}"
            eps = [e for e in (self.root / "feed.txt").read_text().split() if e]
            items = "".join(f"<item><title>Episode {e[2:]}</title><guid>{e}</guid>"
                            f'<enclosure url="{base}/files/{e}.mp4" type="video/mp4" length="1"/></item>' for e in eps)
            body = (f'<?xml version="1.0"?><rss version="2.0"><channel><title>Test Podcast</title>'
                    f"<link>{base}/</link>{items}</channel></rss>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/protected/"):
            path = "/files/" + path[len("/protected/"):]
            needs = f"http://{self.headers.get('Host')}/player.html"
            if not path.endswith(".m3u8") and self.headers.get("Referer") != needs:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if path.startswith("/sitedl-opaque/"):  # real video served with an opaque filename ("720p.mp4")
            body = (self.root / "files" / "ep1.mp4").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Disposition", 'attachment; filename="720p.mp4"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/webp-as-jpg/"):  # WebP bytes served at a .jpg URL (CDN auto-format)
            body = (self.root / "files/pics/real.webp").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/hls-as-mp4/"):  # .mp4 URL that actually serves an HLS playlist
            base = f"http://{self.headers.get('Host')}"
            body = (f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360\n{base}/files/hls/index.m3u8\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/sitedl/"):  # the site's own Download button: only for the page's visitor, as the browser asks
            host = self.headers.get("Host")
            ok = "session=dl1" in (self.headers.get("Cookie") or "") and (self.headers.get("Referer") or "").startswith(f"http://{host}/dl")
            name = path[len("/sitedl/"):]
            body = (self.root / "files" / "clip.mp4").read_bytes() if ok else b""
            self.send_response(200 if ok else 403)
            if ok:
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="Video {name}.mp4"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path == "/mse/piece":  # bytes for a MediaSource player: no name, no type that says video
            body = (self.root / "files" / "frag.mp4").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/framedl/"):  # the embedded player's download: only from inside its own frame
            ok = (self.headers.get("Referer") or "").startswith(f"http://localhost:{self.server.server_address[1]}/dlframe")
            body = (self.root / "files" / "clip.mp4").read_bytes() if ok else b""
            self.send_response(200 if ok else 403)
            if ok:
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="Framed {path.rsplit("/", 1)[-1]}.mp4"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        if path.startswith("/flaky/") and not self.headers.get("Range") and path not in self.flaked:
            # the first whole-file request fails (a server hiccup); asked again, it works
            self.flaked.add(path)
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/flaky/"):
            path = "/files/" + path[len("/flaky/"):]
        if path.startswith("/empty/"):  # answers "here's your video" with nothing in it
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/cookie-protected/"):
            if "session=ok123" not in (self.headers.get("Cookie") or ""):
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            path = "/files/" + path[len("/cookie-protected/"):]
        vague = path.startswith("/vague/")
        if vague:  # an HLS stream whose server calls everything text/plain, at a link that doesn't say m3u8
            name = path[len("/vague/"):]
            path = "/files/hls/" + ("master.m3u8" if name == "stream" else name)
        if path.startswith("/parts/"):  # a whole video whose name looks like a piece of one
            path = "/files/clip.mp4"
        octet = path.startswith("/octet/")
        if octet:  # a signed CDN link: no extension, and the server doesn't say it's a video
            path = "/files/clip.mp4"
        if path.startswith("/longid/"):
            path = "/files/ep1.mp4"
        cdn_slice = False
        if path.startswith("/cdn-range/"):
            path = "/files/" + path[len("/cdn-range/"):]
            cdn_slice = "bytestart=" in self.path
        for prefix in ("/picky/", "/slow/"):
            if path.startswith(prefix):
                mode, path = prefix.strip("/"), "/files/" + path[len(prefix):]
        f = self.root / path.lstrip("/")
        if not f.is_file():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size = min(100, f.stat().st_size) if cdn_slice else f.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            start, end = int(m.group(1)), int(m.group(2)) if m.group(2) else size - 1
            end = min(end, size - 1)
            if mode == "picky" and end - start + 1 > 4 * 1024 * 1024:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        ctype = {".js": "text/javascript", ".mp4": "video/mp4", ".mov": "video/quicktime", ".html": "text/html", ".m3u8": "application/vnd.apple.mpegurl",
                 ".ts": "video/mp2t", ".zip": "application/zip", ".png": "image/png", ".jpg": "image/jpeg"}.get(f.suffix, "application/octet-stream")
        if octet:
            ctype = "application/octet-stream"
        if vague:
            ctype = "text/plain"
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(64 * 1024, left))
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)
                if mode == "slow":
                    time.sleep(0.06)  # ~1 MB/s per connection


@pytest.fixture(scope="session")
def site(media):
    handler = type("Site", (_Site,), {"root": media, "hits": SITE_HITS})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def out(tmp_path) -> Path:
    return tmp_path / "downloads"


def run(urls, out_dir, timeout=120, mgr=None, **opts):
    """Download urls with a fresh Manager and return the finished jobs."""
    mgr = mgr or Manager(4)
    jobs = mgr.add(urls, Options(out_dir=str(out_dir), **opts))
    deadline = time.time() + timeout
    while not mgr.idle():
        assert time.time() < deadline, f"timed out: {[(j.status, j.stage) for j in mgr.jobs.values()]}"
        time.sleep(0.2)
    return jobs


def duration(path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, check=True)
    return float(r.stdout.strip())
