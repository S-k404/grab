"""Listing a link without downloading it: which links count as collections, what each engine reports, and the
file names picked items get. No internet: gallery-dl's answers are stored samples."""

from __future__ import annotations

import json

import pytest

from grab import listing
from grab.core import Options, batch_names, is_collection


@pytest.mark.parametrize("url", [
    "https://www.reddit.com/r/pics/", "https://old.reddit.com/user/someone/submitted/", "https://x.com/nasa",
    "https://www.instagram.com/nasa/", "https://bsky.app/profile/bsky.app", "https://imgur.com/a/abc123",
    "https://www.youtube.com/playlist?list=PL123", "https://www.youtube.com/watch?v=abcdefghijk&list=PL123",
    "https://youtu.be/abcdefghijk?list=PL123", "https://www.youtube.com/@nasa", "https://m.youtube.com/@nasa/videos",
    "https://www.youtube.com/channel/UC123", "https://www.youtube.com/c/NASA", "https://www.youtube.com/user/NASA/shorts",
    "https://www.tiktok.com/@nasa", "https://vimeo.com/showcase/123", "https://vimeo.com/channels/staffpicks",
    "https://soundcloud.com/artist/sets/album",
])
def test_collections_are_recognised(url):
    assert is_collection(url)


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=abcdefghijk", "https://www.youtube.com/shorts/abcdefghijk", "https://www.youtube.com/@nasa/live",
    "https://youtu.be/abcdefghijk", "https://www.tiktok.com/@nasa/video/7300000000000000000", "https://vimeo.com/123456",
    "https://vimeo.com/showcase/123/video/456", "https://vimeo.com/channels/staffpicks/123456", "https://soundcloud.com/artist/track",
    "https://www.reddit.com/r/pics/comments/abc123/title/", "https://x.com/nasa/status/123", "https://www.instagram.com/p/abc/",
    # one file, even on a gallery site
    "https://i.imgur.com/abc123.jpg", "https://i.imgur.com/abc123.gifv", "https://64.media.tumblr.com/x/y.png",
    "https://cdn.example.com/file.zip", "https://example.com/some/page",
])
def test_single_things_are_not_collections(url):
    assert not is_collection(url)


def test_batch_names_use_the_link_then_the_hint_then_the_kind():
    blob = "https://pds.example/xrpc/com.atproto.sync.getBlob?did=x&cid="
    items = [("https://a.example/p/photo.jpg", "image"), ("https://b.example/photo.jpg", "image"),
             (blob + "1", "image"), (blob + "2", "audio"), ("https://c.example/dl", "file")]
    names = batch_names(items, {blob + "1": "bafy123.jpeg", "https://a.example/p/photo.jpg": "ignored.png"})
    assert list(names.values()) == ["photo.jpg", "photo (2).jpg", "bafy123.jpeg", "com.atproto.sync.getBlob.mp3", "dl.bin"]


# ---- gallery-dl -j, from a stored sample ----

REDDIT = {"category": "reddit", "subcategory": "subreddit"}


def post(pid, **extra):
    return {**REDDIT, "id": pid, "permalink": f"/r/pics/comments/{pid}/a_title/", "title": f"Post {pid}", "num": 0, **extra}


PREVIEW = {"images": [{"source": {"url": "https://preview.redd.it/one.jpg?s=full&amp;x=1", "width": 3000, "height": 2000},
                       "resolutions": [{"url": "https://preview.redd.it/one.jpg?width=108&amp;s=a", "width": 108, "height": 72},
                                       {"url": "https://preview.redd.it/one.jpg?width=320&amp;s=b", "width": 320, "height": 213}]}]}
GALLERY_META = {"two": {"status": "valid", "s": {"x": 800, "y": 600, "u": "https://preview.redd.it/two.jpg?s=1"},
                        "p": [{"x": 108, "y": 81, "u": "https://preview.redd.it/two.jpg?width=108&amp;s=2"},
                              {"x": 640, "y": 480, "u": "https://preview.redd.it/two.jpg?width=640&amp;s=3"}]}}
SAMPLE = [
    [2, post("aaa")],
    [3, "https://i.redd.it/one.jpg", post("aaa", filename="one", extension="jpg", preview=PREVIEW)],
    [3, "https://i.redd.it/two.jpg", post("bbb", filename="two", extension="jpg", num=1, media_metadata=GALLERY_META)],
    [3, "ytdl:https://v.redd.it/xyz/DASHPlaylist.mpd",
     post("ccc", filename="xyz", extension="mp4", secure_media={"reddit_video": {"duration": 42}})],
    [6, "https://www.redgifs.com/watch/somegif", post("ddd")],
    [3, "text:just words", post("eee", extension="txt")],
    [3, "https://i.redd.it/three.gif", post("fff", filename="three", extension="gif")],
]


def stub(monkeypatch, answers: dict, calls: list | None = None, stderr="", code=0):
    """Stand in for `gallery-dl -j`: answers[url] is the JSON it would print."""
    def fake(url, o, limit):
        if calls is not None:
            calls.append((url, limit))
        data = answers[url]
        return (data if isinstance(data, str) else json.dumps(data, indent=2)), stderr, code
    monkeypatch.setattr(listing, "_gallery_json", fake)


SUB = "https://www.reddit.com/r/pics/"


def test_gallery_listing_reads_files_videos_and_linked_posts(monkeypatch):
    stub(monkeypatch, {SUB: SAMPLE})
    r = listing.list_items(SUB, Options())
    assert (r["kind"], r["title"], r["site"], r["next"], r["source"]) == ("list", "r/pics", "Reddit", None, SUB)
    one, two, video, linked, gif = r["items"]          # the text post has nothing to download
    permalink = lambda p: f"https://www.reddit.com/r/pics/comments/{p}/a_title/"  # noqa: E731

    assert (one["kind"], one["url"], one["page"], one["title"], one["name"]) == (
        "image", "https://i.redd.it/one.jpg", permalink("aaa"), "Post aaa", "one.jpg")
    assert (one["w"], one["h"]) == (3000, 2000)
    assert one["thumb"] == "https://preview.redd.it/one.jpg?width=320&s=b"           # the preview, unescaped
    # a picture of a gallery post gets its own preview and size, not the first picture's
    assert (two["w"], two["h"], two["title"]) == (800, 600, "Post bbb (1)")
    assert two["thumb"] == "https://preview.redd.it/two.jpg?width=640&s=3"
    # video: the post link, so yt-dlp joins picture and sound
    assert (video["kind"], video["url"], video["page"], video["duration"]) == ("video", permalink("ccc"), permalink("ccc"), 42)
    assert (linked["kind"], linked["url"], linked["page"]) == ("post", "https://www.redgifs.com/watch/somegif", permalink("ddd"))
    assert gif["kind"] == "image" and gif["thumb"] == "https://i.redd.it/three.gif"   # no preview: the picture itself
    # numbered as --items counts: files only (the text post is a file too), not links to other sites
    assert [i["n"] for i in r["items"]] == [1, 2, 3, None, 5]
    assert [i["id"] for i in r["items"]] == ["1", "2", "3", "4", "5"]


def test_gallery_listing_pages_and_limits_both_files_and_linked_posts(monkeypatch):
    calls = []
    stub(monkeypatch, {SUB: SAMPLE}, calls)
    first = listing.list_items(SUB, Options(), 0, 2)
    assert [i["id"] for i in first["items"]] == ["1", "2"] and first["next"] == 2
    assert calls[-1] == (SUB, 3)                          # one more than the page, to know there is more
    rest = listing.list_items(SUB, Options(), first["next"], 10)
    assert [i["id"] for i in rest["items"]] == ["3", "4", "5"] and rest["next"] is None
    assert calls[-1] == (SUB, 13)


def test_gallery_dl_gets_both_ranges_the_media_filter_and_the_login(monkeypatch, tmp_path):
    seen = {}
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")

    class Done:
        stdout, stderr, returncode = "[]", "", 0

    def run(cmd, **kw):
        seen.update(cmd=cmd, timeout=kw["timeout"])
        return Done()
    monkeypatch.setattr(listing.subprocess, "run", run)
    monkeypatch.setattr(listing.core, "GALLERY_DL", "gallery-dl")
    listing.list_items(SUB, Options(media="images", cookies_file=str(cookies)), 0, 60)
    cmd = seen["cmd"]
    assert cmd[1] == "-j" and cmd[cmd.index("--range") + 1] == "1-61" and cmd[cmd.index("--child-range") + 1] == "1-61"
    assert "extension in ('jpg'" in cmd[cmd.index("--filter") + 1]
    assert "--cookies" in cmd and cmd[-1] == SUB and seen["timeout"] == 120


def test_output_one_message_per_line_is_read_too(monkeypatch):
    stub(monkeypatch, {SUB: "\n".join(json.dumps(m) for m in SAMPLE)})
    assert len(listing.list_items(SUB, Options())["items"]) == 5


def test_a_profile_that_only_points_at_its_media_page_is_followed(monkeypatch):
    profile, media = "https://bsky.app/profile/someone", "https://bsky.app/profile/someone/media"
    stub(monkeypatch, {
        profile: [[6, media, {"category": "bluesky", "subcategory": "user"}]],
        media: [[3, f"https://cdn.bsky.app/img/{n}.jpeg", {"category": "bluesky", "extension": "jpeg", "content": f"pic {n}"}]
                for n in (1, 2, 3)],
    })
    r = listing.list_items(profile, Options())
    assert [i["title"] for i in r["items"]] == ["pic 1", "pic 2", "pic 3"] and r["source"] == profile


def test_a_gallery_link_with_one_thing_is_single(monkeypatch):
    url = "https://imgur.com/abc123"
    stub(monkeypatch, {url: [[3, "https://i.imgur.com/abc123.jpg", {"category": "imgur", "extension": "jpg"}]]})
    assert listing.list_items(url, Options())["kind"] == "single"


@pytest.mark.parametrize("error, message, expected", [
    ("AbortExtraction", "\"You've been blocked by network security.\"", "[reddit] You've been blocked by network security."),
    ("AuthRequired", "authenticated cookies needed", "[reddit] login required (AuthRequired) authenticated cookies needed"),
])
def test_gallery_errors_become_the_listing_error(monkeypatch, error, message, expected):
    stub(monkeypatch, {SUB: [[-1, {"error": error, "message": message}]]})
    # a login problem is reported at once: other engines would only "find" the login page
    monkeypatch.setattr(listing, "_list_ytdlp", lambda *a: pytest.fail("should not try yt-dlp"))
    monkeypatch.setattr(listing, "_list_page", lambda *a: pytest.fail("should not try the page extractor"))
    with pytest.raises(RuntimeError) as e:
        listing.list_items(SUB, Options())
    assert str(e.value) == expected


def test_only_web_links_are_listed():
    for url in ("file:///etc/passwd", "ftp://example.com/x", "-j"):
        with pytest.raises(RuntimeError):
            listing.list_items(url, Options())


# ---- the local test site ----

def test_page_extractor_lists_a_files_index(site):
    r = listing.list_items(f"{site}/files_index.html", Options())
    assert (r["kind"], r["title"], r["next"]) == ("list", "Release Bundle", None)
    assert [(i["n"], i["kind"], i["url"].rsplit("/", 1)[-1], i["title"]) for i in r["items"]] == [
        (1, "video", "ep1.mp4", "Episode One"), (2, "video", "ep2.mp4", "Episode Two"), (3, "file", "data.zip", "Checksum Archive")]
    assert all(i["page"] == f"{site}/files_index.html" for i in r["items"])


def test_page_extractor_lists_the_video_of_a_photo_page(site):
    found = listing._list_page(f"{site}/gallery.html", Options(), 60)
    assert found["title"] == "Holiday Photos"
    assert [(i["kind"], i["url"].rsplit("/", 1)[-1]) for i in found["entries"]] == [("video", "ep1.mp4")]


def test_a_page_with_one_video_is_single(site):
    assert listing.list_items(f"{site}/player.html", Options())["kind"] == "single"


def test_ytdlp_lists_a_feed_without_downloading(site, media, tmp_path):
    episodes = (media / "feed.txt").read_text().split()
    r = listing.list_items(f"{site}/feed.xml", Options(out_dir=str(tmp_path / "dl")))
    assert (r["kind"], r["title"]) == ("list", "Test Podcast")
    assert [i["url"] for i in r["items"]] == [f"{site}/files/{e}.mp4" for e in episodes]   # no "#__youtubedl_smuggle"
    assert all(i["kind"] == "video" and i["page"] == i["url"] for i in r["items"])
    assert [i["n"] for i in r["items"]] == list(range(1, len(episodes) + 1))
    assert not (tmp_path / "dl").exists()
    second = listing.list_items(f"{site}/feed.xml", Options(), 1, 1)
    assert [i["url"] for i in second["items"]] == [f"{site}/files/{episodes[1]}.mp4"]


def test_a_missing_page_says_so(site):
    with pytest.raises(RuntimeError) as e:
        listing.list_items(f"{site}/nothing-here", Options())
    assert "404" in str(e.value)


def test_cli_list_prints_numbers_and_downloads_nothing(monkeypatch, capsys, tmp_path):
    from grab import cli
    stub(monkeypatch, {SUB: SAMPLE})
    monkeypatch.setattr(cli, "app_prefs", dict)
    assert cli.main(["--list", "-o", str(tmp_path / "dl"), SUB]) == 0
    out = capsys.readouterr().out
    assert "r/pics  ·  Reddit  ·  5 items" in out and "3000x2000" in out and "0:42" in out
    assert "    1  image" in out and "    -  post" in out and "https://www.redgifs.com/watch/somegif" in out
    assert 'grab -i 3,7 "https://www.reddit.com/r/pics/"' in out
    assert not (tmp_path / "dl").exists()
    assert cli.main(["--list", "-i", "2,3", SUB]) == 0
    shown = capsys.readouterr().out
    assert "Post bbb (1)" in shown and "Post ccc" in shown and "Post aaa" not in shown
