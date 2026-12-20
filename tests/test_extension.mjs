// Unit tests for the browser extension's media detection.  Run: node --test tests/
import { test } from "node:test";
import assert from "node:assert/strict";
import { pickItems, mergeScans } from "../browser-extension/scan.js";
import { classify, explain, parseHls, parseDash, parseIsoDuration, dashHasDrm, dashIsLive, label, totalSize, loadsVideo, videoPage, siteOf, autoOn, autoWorthy, autoKey,
         sniffable, sniffKind, pendingSplit } from "../browser-extension/detect.js";
import { followable, isFalseTabUrl, pageKey, crawlResults, fileLike, cleanPart, dlPath, dlFolder, crawlSettings, longEnough, pageList, parseEvery, everyText, dueChecks,
         retryable } from "../browser-extension/crawl.js";
import "../browser-extension/media.js";  // globalThis.grabMedia (a classic script: only its pure helpers run here)
const { redditUrl, buttonOn, postFromLinks, siteOf: mediaSiteOf, upgradeImageUrl, largest } = globalThis.grabMedia;

const H = (o) => Object.entries(o).map(([name, value]) => ({ name, value: String(value) }));
const req = (url, headers = {}, type = "xmlhttprequest", statusCode = 200) => ({ url, type, statusCode, responseHeaders: H(headers) });

test("HLS and DASH manifests are found by content type or extension", () => {
  assert.equal(classify(req("https://cdn.site.com/v/master.m3u8"))?.kind, "HLS");
  assert.equal(classify(req("https://cdn.site.com/play?id=1", { "Content-Type": "application/vnd.apple.mpegurl" }))?.kind, "HLS");
  assert.equal(classify(req("https://cdn.site.com/play?id=1", { "Content-Type": "application/x-mpegURL" }))?.kind, "HLS");
  assert.equal(classify(req("https://cdn.site.com/v/stream.mpd"))?.kind, "DASH");
  assert.equal(classify(req("https://cdn.site.com/m", { "Content-Type": "application/dash+xml" }))?.kind, "DASH");
  assert.ok(classify(req("https://cdn.site.com/v/master.m3u8")).manifest);
});

test("progressive video played by a <video> tag is found, with its real size", () => {
  const r = classify(req("https://media.site.com/clip.mp4", { "Content-Type": "video/mp4", "Content-Range": "bytes 0-1048575/52428800" }, "media", 206));
  assert.deepEqual(r, { kind: "MP4", manifest: false, size: 52428800, audio: false });
  assert.equal(classify(req("https://m.site.com/a.mp3", { "Content-Type": "audio/mpeg", "Content-Length": 5e6 }, "media"))?.kind, "MP3");
  assert.equal(classify(req("https://m.site.com/a.mp3", { "Content-Type": "audio/mpeg", "Content-Length": 5e6 }, "media"))?.audio, true);
  assert.equal(classify(req("https://m.site.com/song.m4a", { "Content-Length": 5e6 }, "media"))?.audio, true);
  assert.equal(classify(req("https://m.site.com/stream?id=9", { "Content-Type": "video/webm", "Content-Length": 9e6 }, "media"))?.kind, "WEBM");
  assert.equal(classify(req("https://m.site.com/dl?id=7", { "Content-Type": "application/octet-stream", "Content-Disposition": 'attachment; filename="clip.mp4"', "Content-Length": 9e6 }, "media"))?.kind, "MP4");
});

test("stream pieces, previews, ads and errors are ignored", () => {
  assert.equal(classify(req("https://cdn.site.com/v/seg-12.ts", { "Content-Type": "video/mp2t" })), null);
  assert.equal(classify(req("https://cdn.site.com/v/chunk_00042.m4s", { "Content-Type": "video/iso.segment" })), null);
  assert.equal(classify(req("https://cdn.site.com/v/init.mp4", { "Content-Type": "video/mp4", "Content-Length": 9e6 }, "media")), null);
  assert.equal(classify(req("https://cdn.site.com/hover-preview.mp4", { "Content-Type": "video/mp4", "Content-Length": 120000 }, "media")), null);
  assert.equal(classify(req("https://pubads.g.doubleclick.net/ad.mp4", { "Content-Type": "video/mp4", "Content-Length": 9e6 }, "media")), null);
  assert.equal(classify(req("https://cdn.site.com/missing.m3u8", {}, "xmlhttprequest", 404)), null);
  assert.equal(classify(req("https://site.com/watch.mp4", { "Content-Type": "text/html" }, "main_frame")), null);
  // a small XHR'd mp4 is most likely a player fragment, not a whole video
  assert.equal(classify(req("https://cdn.site.com/a.mp4", { "Content-Type": "video/mp4", "Content-Length": 800000 })), null);
});

test("YouTube's internal streams are skipped (Grab downloads YouTube from the page link instead)", () => {
  assert.equal(classify(req("https://rr3---sn-abc.googlevideo.com/videoplayback?itag=137", { "Content-Type": "video/mp4", "Content-Length": 9e7 }, "media")), null);
});

test("HLS master playlist: variants and best resolution", () => {
  const master = `#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
360p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
https://cdn.site.com/1080p/index.m3u8`;
  const p = parseHls(master, "https://cdn.site.com/v/master.m3u8");
  assert.equal(p.master, true);
  assert.equal(p.maxHeight, 1080);
  assert.deepEqual(p.variants.map((v) => v.url), ["https://cdn.site.com/v/360p/index.m3u8", "https://cdn.site.com/1080p/index.m3u8"]);
});

test("HLS media playlist: duration, and DRM detection", () => {
  const media = "#EXTM3U\n#EXTINF:6.0,\na.ts\n#EXTINF:6.0,\nb.ts\n#EXTINF:3.5,\nc.ts\n#EXT-X-ENDLIST";
  assert.deepEqual(parseHls(media, "https://x/y.m3u8"), { master: false, duration: 15.5, segments: 3, drm: false, live: false });
  const fairplay = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://abc",KEYFORMAT="com.apple.streamingkeydelivery"\n#EXTINF:6,\na.ts';
  assert.equal(parseHls(fairplay, "https://x/y.m3u8").drm, true);
  const aes = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXTINF:6,\na.ts';  // plain AES-128 is fine (yt-dlp decrypts it)
  assert.equal(parseHls(aes, "https://x/y.m3u8").drm, false);
  assert.equal(parseHls("<html>nope</html>", "https://x/"), null);
});

test("DASH DRM detection", () => {
  assert.ok(dashHasDrm('<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>'));
  assert.ok(!dashHasDrm('<MPD><Period><AdaptationSet mimeType="video/mp4"/></Period></MPD>'));
});

test("labels and sizes", () => {
  assert.equal(label({ kind: "HLS", maxHeight: 1080, duration: 3725 }), "HLS · up to 1080p · 1:02:05");
  assert.equal(label({ kind: "MP4", size: 52428800 }), "MP4 · 50 MB");
  assert.equal(label({ kind: "HLS", manifest: true, size: 312, maxHeight: 720 }), "HLS · up to 720p");  // playlist size isn't the video size
  assert.equal(totalSize(H({ "Content-Length": 1234 })), 1234);
  assert.equal(totalSize([]), null);
});

test("HLS: separate audio tracks belong to the master, and live playlists are spotted", () => {
  const master = `#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",URI="audio/en.m3u8"
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=90000,URI="iframes.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,AUDIO="aud"
1080p.m3u8`;
  const p = parseHls(master, "https://cdn.site.com/v/master.m3u8");
  assert.deepEqual(p.renditions, ["https://cdn.site.com/v/audio/en.m3u8", "https://cdn.site.com/v/iframes.m3u8"]);
  assert.deepEqual(p.variants.map((v) => v.url), ["https://cdn.site.com/v/1080p.m3u8"]);
  assert.equal(parseHls("#EXTM3U\n#EXTINF:6,\na.ts\n#EXTINF:6,\nb.ts", "https://x/").live, true);  // no end: live
  assert.equal(parseHls("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:6,\na.ts", "https://x/").live, false);
  assert.ok(dashIsLive('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic" minimumUpdatePeriod="PT2S">'));
  assert.ok(!dashIsLive('<MPD type="static" mediaPresentationDuration="PT1M">'));
});

test("auto-download: what counts as a page playing a video", () => {
  assert.ok(loadsVideo(req("https://rr3---sn-abc.googlevideo.com/videoplayback?itag=137&range=0-9999", { "Content-Type": "application/vnd.yt-ump" })));
  assert.ok(loadsVideo(req("https://scontent.cdninstagram.com/v/t50/clip.mp4?bytestart=0&byteend=9999", { "Content-Type": "video/mp4" })));
  assert.ok(loadsVideo(req("https://video.twimg.com/ext_tw_video/1/pu/pl/abc.m3u8", { "Content-Type": "application/x-mpegURL" })));
  assert.ok(loadsVideo(req("https://site.com/v", {}, "media")));
  assert.ok(!loadsVideo(req("https://site.com/song", { "Content-Type": "audio/mpeg" }, "media")));     // music isn't a video
  assert.ok(!loadsVideo(req("https://site.com/api/feed", { "Content-Type": "application/json" })));
  assert.ok(!loadsVideo(req("https://pubads.g.doubleclick.net/ad.mp4", { "Content-Type": "video/mp4" }, "media")));
  assert.ok(!loadsVideo(req("https://site.com/gone.mp4", { "Content-Type": "video/mp4" }, "media", 404)));
});

test("auto-download: single-video pages give a clean link; feeds, channels and profiles don't count", () => {
  const vp = (u) => videoPage(u)?.url ?? null;
  assert.equal(vp("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&t=42s"), "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
  assert.equal(vp("https://m.youtube.com/watch?app=desktop&v=dQw4w9WgXcQ"), "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
  assert.equal(vp("https://youtu.be/dQw4w9WgXcQ?si=abc"), "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
  assert.equal(vp("https://www.youtube.com/shorts/abcdefghijk"), "https://www.youtube.com/shorts/abcdefghijk");
  assert.equal(vp("https://www.instagram.com/reel/C9xYz12AbCd/?igsh=xyz"), "https://www.instagram.com/reel/C9xYz12AbCd");
  assert.equal(vp("https://www.threads.com/@someone/post/DfukAgqkV3p"), "https://www.threads.com/@someone/post/DfukAgqkV3p");
  assert.equal(vp("https://www.threads.net/t/DfukAgqkV3p"), "https://www.threads.net/t/DfukAgqkV3p");
  assert.equal(vp("https://x.com/someone/status/1850000000000000000?s=20"), "https://x.com/someone/status/1850000000000000000");
  assert.equal(vp("https://www.reddit.com/r/videos/comments/abc123/a_title/"), "https://www.reddit.com/r/videos/comments/abc123");
  assert.equal(vp("https://www.tiktok.com/@user/video/7300000000000000000"), "https://www.tiktok.com/@user/video/7300000000000000000");
  assert.equal(vp("https://www.facebook.com/watch/?v=123456"), "https://www.facebook.com/watch/?v=123456");
  assert.equal(videoPage("https://vimeo.com/76979871").site, "Vimeo");
  for (const u of ["https://www.youtube.com/", "https://www.youtube.com/@channel/videos", "https://www.youtube.com/playlist?list=PL1",
                   "https://www.youtube.com/live/abcdefghijk", "https://x.com/home", "https://x.com/someone",
                   "https://www.instagram.com/someone/", "https://www.instagram.com/someone/reels/", "https://www.reddit.com/r/videos/",
                   "https://www.twitch.tv/somechannel", "https://example.com/watch?v=dQw4w9WgXcQ", "chrome://newtab/"]) {
    assert.equal(videoPage(u), null, u);
  }
});

test("auto-download: on for chosen sites (and their subdomains) or every site", () => {
  assert.equal(siteOf("https://www.x.com/home"), "x.com");
  assert.ok(autoOn("https://x.com/home", { sites: ["x.com"] }));
  assert.ok(autoOn("https://video.example.org/v/1", { sites: ["example.org"] }));
  assert.ok(!autoOn("https://notx.com/", { sites: ["x.com"] }));
  assert.ok(!autoOn("https://x.com/home", { sites: [] }));
  assert.ok(autoOn("https://anything.net/", { all: true }));
  assert.ok(!autoOn("chrome://extensions/", { all: true }));
});

test("auto-download: which found streams go (not DRM, live, audio, tiny, unread or part of another)", () => {
  const ok = { url: "u", manifest: true, inspected: true, duration: 120 };
  assert.ok(autoWorthy(ok));
  assert.ok(autoWorthy({ url: "u", manifest: false, size: 5e7 }));                 // a plain MP4: no duration known, fine
  assert.ok(autoWorthy({ ...ok, duration: undefined }));                           // couldn't read its length
  for (const bad of [{ drm: true }, { live: true }, { audio: true }, { hidden: true }, { inspected: false }, { duration: 2 }]) {
    assert.ok(!autoWorthy({ ...ok, ...bad }), JSON.stringify(bad));
  }
});

test("auto-download: the same video keeps its key when the link is re-signed", () => {
  const a = "https://cdn.site.com/v/abc/master.m3u8?token=111&expires=1700000000&quality=hd";
  const b = "https://cdn.site.com/v/abc/master.m3u8?expires=1800000000&quality=hd&token=999";
  assert.equal(autoKey(a), autoKey(b));
  assert.equal(autoKey(a), "cdn.site.com/v/abc/master.m3u8?quality=hd");
  assert.notEqual(autoKey("https://s.com/play?id=1"), autoKey("https://s.com/play?id=2"));
  assert.equal(autoKey("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), autoKey("https://youtube.com/watch?v=dQw4w9WgXcQ&t=5"));
});

test("everything on the page: filter by kind and size, unknown sizes always shown", () => {
  const items = [{ url: "a", kind: "image", w: 1200, h: 800 }, { url: "b", kind: "image", w: 16, h: 16 },
                 { url: "c", kind: "image", w: 0, h: 0 }, { url: "d", kind: "video", w: 320, h: 240 }];
  assert.deepEqual(pickItems(items, { min: 200 }).map((i) => i.url), ["a", "c", "d"]);
  assert.deepEqual(pickItems(items, { min: 1000 }).map((i) => i.url), ["a", "c"]);
  assert.deepEqual(pickItems(items, { kind: "video" }).map((i) => i.url), ["d"]);
  assert.equal(pickItems(items).length, 4);
  // the same picture found in two frames: listed once, with the bigger size
  const merged = mergeScans([[{ url: "a", kind: "image", w: 0, h: 0, name: "" }], [{ url: "a", kind: "image", w: 640, h: 480, name: "Cat" }]]);
  assert.deepEqual(merged, [{ url: "a", kind: "image", w: 640, h: 480, name: "Cat" }]);
});

test("a <video> request the server doesn't label is still media (signed CDN links, octet-stream)", () => {
  const signed = "https://cdn.site.com/v/a3f9c0e1?sig=abc&exp=1";
  assert.deepEqual(classify(req(signed, { "Content-Type": "application/octet-stream", "Content-Length": 9e6 }, "media")),
                   { kind: "Video", manifest: false, size: 9e6, audio: false, direct: true });   // direct: Grab must treat it as a plain file
  assert.equal(classify(req(signed, { "Content-Length": 9e6 }, "media"))?.kind, "Video");          // no content type at all
  assert.equal(classify(req(signed, { "Content-Type": "binary/octet-stream", "Content-Length": 9e6 }, "media"))?.kind, "Video");
  // only when a media tag is playing it: a page fetch()ing an unlabelled blob could be anything
  assert.equal(classify(req(signed, { "Content-Type": "application/octet-stream", "Content-Length": 9e6 })), null);
  // an error page or a picture is never video, whoever asked
  assert.equal(classify(req(signed, { "Content-Type": "text/html", "Content-Length": 9e6 }, "media")), null);
  assert.equal(classify(req(signed, { "Content-Type": "image/png", "Content-Length": 9e6 }, "media")), null);
  assert.equal(classify(req(signed, { "Content-Type": "application/json", "Content-Length": 9e6 }, "media")), null);
  // previews are still previews, and links with a real extension need no flag
  assert.equal(classify(req(signed, { "Content-Type": "application/octet-stream", "Content-Length": 120000 }, "media")), null);
  assert.equal(classify(req("https://m.site.com/clip.mp4", { "Content-Type": "video/mp4", "Content-Length": 9e6 }, "media")).direct, undefined);
  // a download link whose file name only arrives in Content-Disposition has no extension in the link itself
  const dl = classify(req("https://m.site.com/dl?id=7", { "Content-Type": "application/octet-stream", "Content-Disposition": 'attachment; filename="clip.mp4"', "Content-Length": 9e6 }, "media"));
  assert.equal(dl.kind, "MP4");
  assert.equal(dl.direct, true);
});

test("a file called part2.mp4 is a video; a small one named like that is a piece", () => {
  assert.equal(classify(req("https://cdn.site.com/series/part2.mp4", { "Content-Type": "video/mp4", "Content-Length": 90e6 }, "media"))?.kind, "MP4");
  assert.equal(classify(req("https://cdn.site.com/series/video_part1.mp4", { "Content-Type": "video/mp4", "Content-Range": "bytes 0-999999/45000000" }, "media"))?.kind, "MP4");
  assert.equal(classify(req("https://cdn.site.com/v/seg-12.mp4", { "Content-Type": "video/mp4", "Content-Length": 2e6 }, "media")), null);
  assert.equal(classify(req("https://cdn.site.com/v/chunk3.mp4", { "Content-Type": "video/mp4" }, "media")), null);   // unsized: a piece
  assert.equal(classify(req("https://cdn.site.com/v/chunk_00042.m4s", { "Content-Type": "video/iso.segment", "Content-Length": 50e6 }, "media")), null);   // never, however big
});

test("explain: why something that looks like media was left out", () => {
  assert.deepEqual(explain(req("https://cdn.site.com/v/seg-12.ts", { "Content-Type": "video/mp2t" })), { why: "piece", size: null });
  assert.equal(explain(req("https://cdn.site.com/v/chunk_00042.m4s", { "Content-Type": "video/iso.segment", "Content-Length": 9e5 }, "media")).why, "piece");
  assert.deepEqual(explain(req("https://cdn.site.com/hover-preview.mp4", { "Content-Type": "video/mp4", "Content-Length": 120000 }, "media")),
                   { why: "small", kind: "MP4", size: 120000, direct: false });
  assert.deepEqual(explain(req("https://cdn.site.com/blob/9f3a", { "Content-Type": "application/octet-stream", "Content-Length": 90000 }, "media")),
                   { why: "small", kind: "Video", size: 90000, direct: true });
  assert.equal(explain(req("https://cdn.site.com/a.mp4", { "Content-Type": "video/mp4", "Content-Length": 800000 })).why, "fetched");
  // not worth listing: what classify() accepts, ads, YouTube's own streams, errors, pages and pictures
  assert.equal(explain(req("https://cdn.site.com/big.mp4", { "Content-Type": "video/mp4", "Content-Length": 9e6 }, "media")), null);
  assert.equal(explain(req("https://pubads.g.doubleclick.net/ad.mp4", { "Content-Type": "video/mp4", "Content-Length": 9e4 }, "media")), null);
  assert.equal(explain(req("https://rr3---sn-abc.googlevideo.com/videoplayback?itag=137", { "Content-Type": "video/mp4", "Content-Length": 9e4 }, "media")), null);
  assert.equal(explain(req("https://cdn.site.com/missing.mp4", {}, "media", 404)), null);
  assert.equal(explain(req("https://cdn.site.com/watch.mp4", { "Content-Type": "text/html" }, "media")), null);
  assert.equal(explain(req("https://cdn.site.com/logo.png", { "Content-Type": "image/png", "Content-Length": 9e4 }, "xmlhttprequest")), null);
  assert.equal(explain(req("https://cdn.site.com/api/v1", { "Content-Type": "application/json" }, "xmlhttprequest")), null);
});

test("a Reddit button sends the post's own full address, and nothing else", () => {
  assert.equal(redditUrl("/r/pics/comments/abc123/a_title/"), "https://www.reddit.com/r/pics/comments/abc123/a_title/");
  assert.equal(redditUrl("/user/some-one/comments/abc123/a_t%C3%AFtle/"), "https://www.reddit.com/user/some-one/comments/abc123/a_t%C3%AFtle/");
  assert.equal(redditUrl("/r/pics/comments/abc123"), "https://www.reddit.com/r/pics/comments/abc123");
  for (const bad of ["", null, "/r/pics/", "/settings", "//evil.example/r/x/comments/1/", "https://evil.example/r/x/comments/1/",
                     "/r/pics/comments/abc/t/?next=https://evil.example", "/r/../comments/abc/"]) {
    assert.equal(redditUrl(bad), "", String(bad));
  }
});

test("a video fed in pieces goes to the post it is in (X, Instagram)", () => {
  assert.equal(postFromLinks("x.com", ["https://x.com/nasa", "https://x.com/nasa/status/1234567890/photo/1", "https://x.com/other/status/9"]),
               "https://x.com/nasa/status/1234567890");
  assert.equal(postFromLinks("instagram.com", ["https://www.instagram.com/someone/", "https://www.instagram.com/reel/Cabc-123/?igsh=1"]),
               "https://www.instagram.com/reel/Cabc-123");
  assert.equal(postFromLinks("instagram.com", ["https://www.instagram.com/someone/p/Cabc_1/"]), "https://www.instagram.com/someone/p/Cabc_1");
  assert.equal(postFromLinks("x.com", ["https://evil.example/a/status/1", "not a link"]), "");  // only the site's own links
  assert.equal(postFromLinks("example.com", ["https://example.com/a/status/1"]), "");
});

test("the hover button has a switch per site", () => {
  assert.equal(buttonOn("https://www.example.com/page"), true);                                   // on everywhere to start with
  assert.equal(buttonOn("https://www.example.com/page", { all: true, off: ["example.com"] }), false);
  assert.equal(buttonOn("https://sub.example.com/", { off: ["example.com"] }), false);            // a site covers its subdomains
  assert.equal(buttonOn("https://notexample.com/", { off: ["example.com"] }), true);
  assert.equal(buttonOn("https://other.org/", { off: ["example.com"] }), true);
  assert.equal(buttonOn("https://other.org/", { all: false }), false);
  assert.equal(mediaSiteOf("https://old.reddit.com/r/x"), siteOf("https://old.reddit.com/r/x"));  // the same idea of "site"
});

test("a link to a picture file is told apart from a wiki's page about one", () => {
  const { isPicture } = globalThis.grabMedia;
  assert.ok(isPicture("https://cdn.example.com/full/photo.jpg?x=1"));
  assert.ok(isPicture("https://upload.wikimedia.org/wikipedia/commons/a/ab/Name.jpg"));
  assert.ok(!isPicture("https://en.wikipedia.org/wiki/File:Name.jpg"));
  assert.ok(!isPicture("https://de.wikipedia.org/wiki/Datei:Name.png"));
  assert.ok(!isPicture("https://example.com/photo"));
});

test("a playlist named only in the query is found, and marked for checking", () => {
  const r = classify(req("https://cdn.site.com/get?file=master.m3u8&sig=1", { "Content-Type": "application/octet-stream", "Content-Length": 900 }));
  assert.equal(r?.kind, "HLS");
  assert.ok(r.manifest && r.guessed);
  assert.equal(classify(req("https://cdn.site.com/get?f=a.mpd", { "Content-Type": "text/plain" }))?.kind, "DASH");
  assert.equal(classify(req("https://cdn.site.com/get?f=a.m3u8", { "Content-Type": "text/html" })), null);  // a page about it
});

test("a whole video the player fetch()es without saying its size is found", () => {
  assert.equal(classify(req("https://cdn.site.com/v/abc.mp4", { "Content-Type": "video/mp4" }))?.kind, "MP4");
  assert.equal(classify(req("https://cdn.site.com/v/abc", { "Content-Type": "video/mp4" })), null);         // no name: may be a piece
  assert.equal(classify(req("https://cdn.site.com/v/abc.mp4", { "Content-Type": "video/mp4", "Content-Length": 500e3 })), null);  // small, fetched
});

test("responses that don't say what they are get opened to look for a playlist", () => {
  const vague = (url, ct, len, extra = {}) => ({ ...req(url, { "Content-Type": ct, ...(len ? { "Content-Length": len } : {}) }), method: "GET", ...extra });
  assert.ok(sniffable(vague("https://cdn.site.com/api/stream?id=4", "text/plain", 800)));
  assert.ok(sniffable(vague("https://cdn.site.com/playlist", "application/octet-stream")));
  assert.ok(sniffable(vague("https://cdn.site.com/m/manifest", "application/xml; charset=utf-8", 4000)));
  assert.ok(!sniffable(vague("https://cdn.site.com/app.js", "text/plain", 800)));                      // a script
  assert.ok(!sniffable(vague("https://cdn.site.com/api/data", "application/json", 800)));              // says what it is
  assert.ok(!sniffable(vague("https://cdn.site.com/big", "application/octet-stream", 9e6)));           // too big for a playlist
  assert.ok(!sniffable(vague("https://cdn.site.com/seg/index3.ts", "application/octet-stream", 800))); // a piece
  assert.ok(!sniffable(vague("https://cdn.site.com/api", "text/plain", 800, { method: "POST" })));     // never re-sent
  assert.ok(!sniffable(vague("https://cdn.site.com/x", "text/plain", 800, { type: "media" })));
  assert.equal(sniffKind("#EXTM3U\n#EXT-X-VERSION:3\n"), "HLS");
  assert.equal(sniffKind("\uFEFF  #EXTM3U\n"), "HLS");
  assert.equal(sniffKind('<?xml version="1.0"?>\n<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'), "DASH");
  assert.equal(sniffKind("hello"), "");
});

test("crawl: only pages on the same site, and never links that log you out or change things", () => {
  assert.ok(followable("https://www.site.com/videos/2", "site.com"));
  assert.ok(followable("https://cdn.site.com/watch?v=1", "site.com"));                   // a subdomain
  assert.ok(!followable("https://other.com/videos/2", "site.com"));
  assert.ok(!followable("https://notsite.com/x", "site.com"));
  for (const bad of ["/logout", "/account/sign-out", "/user/delete?id=3", "/cart", "/settings/privacy", "/api/v1/list", "/x?action=like"]) {
    assert.ok(!followable("https://site.com" + bad, "site.com"), bad);
  }
  assert.ok(!followable("https://site.com/pics/a.jpg", "site.com"));                     // a file, not a page
  assert.ok(!followable("mailto:me@site.com", "site.com"));
  assert.equal(pageKey("https://Site.com/videos/?utm_source=x#top"), pageKey("https://site.com/videos"));
  assert.notEqual(pageKey("https://site.com/videos?page=2"), pageKey("https://site.com/videos?page=3"));
});

test("crawl: what one page sends to Grab", () => {
  const caught = [
    { url: "https://cdn.site.com/a/master.m3u8", manifest: true },
    { url: "https://cdn.site.com/a/720.m3u8", manifest: true, hidden: true },     // a quality level of the one above
    { url: "https://cdn.site.com/drm.mpd", manifest: true, drm: true },
    { url: "https://cdn.site.com/live.m3u8", manifest: true, live: true },
    { url: "https://cdn.site.com/sound.m4a", audio: true },
    { url: "https://cdn.site.com/b.mp4" },
  ];
  const r = crawlResults({ caught, files: [{ url: "https://cdn.site.com/b.mp4" }, { url: "https://cdn.site.com/c.webm" }],
                           pictures: [{ url: "https://img.site.com/p.jpg", name: "P" }], page: "https://site.com/v", played: true });
  assert.deepEqual(r.map((i) => [i.url.split("/").pop(), i.kind]),
                   [["master.m3u8", "stream"], ["b.mp4", "video"], ["c.webm", "video"], ["p.jpg", "image"]]);
  // the page played video but no link showed up: Grab looks inside the page itself
  assert.deepEqual(crawlResults({ page: "https://site.com/v", played: true }), [{ url: "https://site.com/v", kind: "page", name: "" }]);
  assert.deepEqual(crawlResults({ page: "https://site.com/v", played: false }), []);
  // a page Grab knows (YouTube, X...) goes as its link, first
  assert.equal(crawlResults({ page: "https://x.com/a/status/1", videoPageUrl: "https://x.com/a/status/1" })[0].kind, "page");
});

test("crawl: browser downloads go in Grab's folder, named after the video when the link's name says nothing", () => {
  assert.equal(dlFolder("grab", "example.com"), "grab/example.com");
  assert.equal(dlFolder("", "example.com"), "Grab/example.com");       // Grab's folder isn't in Downloads
  assert.equal(dlFolder("../x", "a.b"), "x/a.b");                        // never climbs out
  assert.equal(dlPath("grab/example.com", "Sunset at the beach.mp4", "Page"), "grab/example.com/Sunset at the beach.mp4");
  assert.equal(dlPath("grab/example.com", "a8f9c03e1b2c.mp4", "My Holiday Clip"), "grab/example.com/My Holiday Clip.mp4");
  assert.equal(dlPath("grab/x", "download", "Title: one/two", "video/webm"), "grab/x/Title one two.webm");
  assert.equal(dlPath("grab/x", "video", "", "video/mp4"), "grab/x/video.mp4");
  assert.equal(cleanPart('a/b\\c:d*e?"f<g>h|i'), "a b c d e f g h i");
  assert.ok(fileLike("https://cdn.x.com/v/clip.mp4?token=1") && !fileLike("https://x.com/watch?v=1") && !fileLike("nope"));
});

test("crawl: settings are kept to sane values", () => {
  const o = crawlSettings({ depth: 99, maxPages: -3, scroll: "weird", videos: false, pictures: false, minSeconds: "30", bogus: 1 });
  assert.equal(o.depth, 5);
  assert.equal(o.maxPages, 1);
  assert.equal(o.scroll, "normal");
  assert.equal(o.videos, true);           // something has to be crawled
  assert.equal(o.minSeconds, 30);
  assert.equal(o.buttons, true);          // the site's Download button, the browser's own downloads and real clicks are on unless turned off
  assert.equal(o.browser, true);
  assert.equal(o.real, true);
  assert.ok(!("bogus" in o));
  assert.equal(crawlSettings({ scroll: "end" }, { scroll: "normal" }).scroll, "normal");  // later wins
});

test("crawl: videos shorter than you asked for are skipped, unknown lengths are kept", () => {
  const d = new Map([["https://c/a.mp4", 8]]);
  assert.equal(longEnough({ url: "https://c/a.mp4", kind: "video" }, 30, d), false);
  assert.equal(longEnough({ url: "https://c/b.mp4", kind: "video" }, 30, d), true);
  assert.equal(longEnough({ url: "https://c/s.m3u8", kind: "stream", duration: 600 }, 30), true);
  assert.equal(longEnough({ url: "https://c/s.m3u8", kind: "stream", duration: 12 }, 30), false);
  assert.equal(longEnough({ url: "https://c/p.jpg", kind: "image" }, 30, d), true);
  assert.equal(longEnough({ url: "https://c/a.mp4", kind: "video" }, 0, d), true);
});

test("automation: the page links in what you paste, each once", () => {
  const text = "videos:\nhttps://site.com/a\n  https://site.com/a/  (same)\nsee https://site.com/b?page=2, and https://other.org/x).\nnot-a-link";
  assert.deepEqual(pageList(text), ["https://site.com/a", "https://site.com/b?page=2", "https://other.org/x"]);
  assert.deepEqual(pageList(""), []);
  assert.equal(pageList(Array.from({ length: 30 }, (_, i) => `https://s.com/${i}`).join(" "), 10).length, 10);
});

test("automation: how often, from what you type", () => {
  assert.equal(parseEvery("6h"), 6);
  assert.equal(parseEvery("30m"), 0.5);
  assert.equal(parseEvery("2d"), 48);
  assert.equal(parseEvery("1w"), 168);
  assert.equal(parseEvery(24), 24);
  assert.equal(parseEvery("1m"), 0.25);       // not more often than every quarter hour
  assert.equal(parseEvery("99w"), 672);       // nor less often than every four weeks
  assert.equal(parseEvery("soon"), 0);
  assert.equal(parseEvery(-3), 0);
  assert.equal(everyText(24), "every day");
  assert.equal(everyText(6), "every 6 hours");
  assert.equal(everyText(168), "every week");
  assert.equal(everyText(0.5), "every 30 min");
});

test("automation: which pages are due for a check", () => {
  const now = Date.UTC(2026, 11, 17, 12);
  const h = 3600 * 1000;
  const checks = [
    { id: "a", url: "https://s.com/a", every: 6, last: now - 7 * h },
    { id: "b", url: "https://s.com/b", every: 6, last: now - 1 * h },   // checked an hour ago
    { id: "c", url: "https://s.com/c", every: 24, last: 0 },            // never checked
    { id: "d", url: "https://s.com/d", every: 1, last: 0, on: false },  // turned off
  ];
  assert.deepEqual(dueChecks(checks, now).map((c) => c.id), ["c", "a"]);  // the oldest first
  assert.deepEqual(dueChecks([], now), []);
});

test("automation: download errors worth another try", () => {
  for (const e of ["NETWORK_FAILED", "NETWORK_TIMEOUT", "SERVER_FAILED", "network_disconnected"]) assert.ok(retryable(e), e);
  for (const e of ["FILE_NO_SPACE", "SERVER_FORBIDDEN", "SERVER_BAD_CONTENT", "USER_CANCELED", "", undefined]) assert.ok(!retryable(e), e);
});

test("crawl: 'only new videos' is a setting like the others", () => {
  assert.equal(crawlSettings({}).onlyNew, false);
  assert.equal(crawlSettings({ onlyNew: 1 }).onlyNew, true);
});

test("DASH manifest parsing: resolutions, duration, variants, DRM and live", () => {
  assert.equal(parseIsoDuration("PT1H2M15.5S"), 3735.5);
  assert.equal(parseIsoDuration("PT45S"), 45);
  assert.equal(parseIsoDuration("bad"), null);
  const mpd = `<?xml version="1.0"?>
  <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT3M10S">
    <Period>
      <AdaptationSet mimeType="video/mp4">
        <Representation id="1" height="720" bandwidth="2500000" codecs="avc1.64001f"/>
        <Representation id="2" height="1080" bandwidth="5500000" codecs="avc1.640028"/>
      </AdaptationSet>
      <AdaptationSet mimeType="audio/mp4">
        <Representation id="a1" mimeType="audio/mp4" bandwidth="128000"/>
      </AdaptationSet>
    </Period>
  </MPD>`;
  const d = parseDash(mpd, "https://cdn.site.com/stream.mpd");
  assert.equal(d.maxHeight, 1080);
  assert.equal(d.duration, 190);
  assert.equal(d.drm, false);
  assert.equal(d.live, false);
  assert.deepEqual(d.variants.map((v) => v.height), [720, 1080]);
  assert.equal(parseDash("<html>not mpd</html>"), null);
});

test("HLS master playlist parses codecs and frame rate", () => {
  const master = `#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",FRAME-RATE=59.94
1080p60.m3u8`;
  const p = parseHls(master, "https://cdn.site.com/master.m3u8");
  assert.equal(p.variants[0].codecs, "avc1.640028,mp4a.40.2");
  assert.equal(p.variants[0].fps, 60);
});

test("media: upgradeImageUrl and srcset with commas in CDN URLs", () => {
  assert.equal(upgradeImageUrl("https://site.com/_next/image?url=https%3A%2F%2Fcdn.site.com%2Fp.jpg&w=384&q=75"), "https://cdn.site.com/p.jpg");
  assert.equal(upgradeImageUrl("https://site.com/cdn-cgi/image/width=400,quality=80/https://cdn.site.com/a.png"), "https://cdn.site.com/a.png");
  assert.equal(upgradeImageUrl("https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Cat.jpg/320px-Cat.jpg"), "https://upload.wikimedia.org/wikipedia/commons/a/ab/Cat.jpg");
  assert.equal(upgradeImageUrl("https://i.pinimg.com/236x/aa/bb/pic.jpg"), "https://i.pinimg.com/originals/aa/bb/pic.jpg");
  assert.equal(upgradeImageUrl("https://i.imgur.com/AbCdEf1m.jpg"), "https://i.imgur.com/AbCdEf1.jpg");
  assert.equal(upgradeImageUrl("https://pbs.twimg.com/media/Abc?format=jpg&name=small"), "https://pbs.twimg.com/media/Abc?format=jpg&name=orig");
  assert.equal(upgradeImageUrl("https://preview.redd.it/abc.jpg?width=640"), "https://i.redd.it/abc.jpg");
  const big = largest("/cdn-cgi/image/w=400,q=80/a.jpg 400w,/cdn-cgi/image/w=1600,q=80/a.jpg 1600w");
  assert.equal(big.u, "/cdn-cgi/image/w=1600,q=80/a.jpg");
  assert.equal(big.w, 1600);
});

test("everything on page: search filter q and stream kind", () => {
  const items = [
    { url: "https://cdn.site.com/sunset.jpg", kind: "image", w: 1200, h: 800, name: "Beach sunset" },
    { url: "https://cdn.site.com/master.m3u8", kind: "stream", w: 0, h: 1080, name: "HLS 1080p" },
    { url: "https://cdn.site.com/cat.png", kind: "image", w: 800, h: 600, name: "Cat" },
  ];
  assert.deepEqual(pickItems(items, { kind: "video" }).map((i) => i.kind), ["stream"]);
  assert.deepEqual(pickItems(items, { q: "sunset" }).map((i) => i.name), ["Beach sunset"]);
  assert.deepEqual(pickItems(items, { q: "1080p" }).map((i) => i.kind), ["stream"]);
});

test("crawl: false-tab detection and opaque filename title preservation", () => {
  assert.equal(isFalseTabUrl("https://popads.net/go?id=1", "example.com"), true);
  assert.equal(isFalseTabUrl("https://other-site.org/landing", "example.com"), true);
  assert.equal(isFalseTabUrl("https://cdn.example.com/watch/1", "example.com"), false);
  assert.equal(isFalseTabUrl("https://other-cdn.net/files/real.mp4", "example.com"), false);
  assert.equal(dlPath("Grab/site", "720p.mp4", "Real Documentary Episode 7"), "Grab/site/Real Documentary Episode 7.mp4");
  assert.equal(dlPath("Grab/site", "1080p.mp4", "Real Documentary Episode 7"), "Grab/site/Real Documentary Episode 7.mp4");
  assert.equal(dlPath("Grab/site", "video_hd.mp4", "Real Documentary Episode 7"), "Grab/site/Real Documentary Episode 7.mp4");
  assert.equal(dlPath("Grab/site", "master.mp4", "Real Documentary Episode 7"), "Grab/site/Real Documentary Episode 7.mp4");
  assert.equal(dlPath("Grab/site", "clip.mp4", "Endless Feed"), "Grab/site/clip.mp4");
});

test("the offline queue (on disk) never holds request headers: Authorization / X-... tokens stay in memory", () => {
  const pick = { url: "https://cdn.site.com/a.m3u8", page: "https://site.com/v", title: "T", direct: false,
                 headers: { Authorization: "Bearer SECRET", "X-Token": "tok", Referer: "https://site.com/" } };
  const [safe, headers] = pendingSplit(pick);
  assert.deepEqual(Object.keys(safe).sort(), ["direct", "page", "title", "url"]);
  assert.ok(!JSON.stringify(safe).includes("SECRET") && !("headers" in safe));
  assert.equal(headers.Authorization, "Bearer SECRET");
  assert.equal(pick.headers.Authorization, "Bearer SECRET");  // the original is untouched
  assert.deepEqual(pendingSplit({ url: "u", headers: {} }), [{ url: "u" }, null]);
  assert.deepEqual(pendingSplit({ url: "u" }), [{ url: "u" }, null]);
});
