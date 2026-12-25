"""The right file: the video and not its thumbnail, whole, from the real page and not a captcha, by a link without tracking."""

from pathlib import Path

import pytest

from conftest import duration, run
from grab import core
from grab.core import Options, classify, needs_login, parse_urls, strip_tracking
from grab.extract import THUMB_ONLY, captcha_wall, extract_media, is_video_link, not_media_reason

PICTURES = {".jpg", ".jpeg", ".png", ".webp", ".avif"}


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    monkeypatch.setenv("GRAB_NO_HEADLESS", "1")


def saved(out):
    return sorted(p for p in Path(out).rglob("*") if p.is_file() and not p.name.startswith("."))


# ---- the video, not its thumbnail

@pytest.mark.parametrize("compat", [True, False])
def test_a_webm_video_comes_once_and_without_a_loose_thumbnail(site, out, compat):
    (job,) = run([f"{site}/cover_webm.html"], out, archive=False, compat=compat)
    assert job.status == "done", job.error
    files = saved(out)
    assert len(files) == 1 and files[0].suffix in (".webm", ".mp4"), files
    assert files == [Path(f) for f in job.files]
    assert duration(files[0]) > 2
    assert not job.strategy   # it worked the first time


def test_the_cover_never_costs_a_picture_of_yours(site, out):
    (first,) = run([f"{site}/cover_webm.html"], out, archive=False, compat=False)
    video = Path(first.files[0])
    mine = video.with_suffix(".png")
    mine.write_bytes(b"mine")
    video.unlink()
    (job,) = run([f"{site}/cover_webm.html"], out, archive=False, compat=False)
    assert job.status == "done", job.error
    assert mine.is_file()


def test_an_mp4_still_gets_its_cover(site, out):
    (job,) = run([f"{site}/watch/ep1.html"], out, archive=False)
    assert job.status == "done", job.error
    assert [p.suffix for p in saved(out)] == [".mp4"]


@pytest.mark.parametrize("page", ["no_source.html", "watch/lost.html"])
@pytest.mark.parametrize("mode", ["auto", "video"])
def test_only_a_thumbnail_is_a_failure_not_a_download(site, out, page, mode):
    (job,) = run([f"{site}/{page}"], out, archive=False, mode=mode)
    assert job.status == "error" and not saved(out), saved(out)
    if mode == "auto":
        assert THUMB_ONLY in job.error and not needs_login(job.error)


def test_the_picture_is_still_there_for_who_asks_for_it(site, out):
    (job,) = run([f"{site}/no_source.html"], out, archive=False, mode="images")
    assert job.status == "done", job.error
    assert saved(out) and all(p.suffix in PICTURES for p in saved(out))


def test_an_articles_photos_come_without_its_players_poster(site):
    res = extract_media(f"{site}/article.html")
    assert sorted(it.url.rsplit("/", 1)[-1] for it in res.items) == ["big.png", "large.jpg"]


def test_a_videos_address_that_sends_a_picture(site, out):
    (job,) = run([f"{site}/picture-as-video/film.mp4"], out, archive=False)
    assert job.status == "error" and "thumbnail" in job.error
    assert not saved(out)
    assert not_media_reason("film.mp4", b"GIF89a", 9999) == ""   # (an animation may be what was meant)


@pytest.mark.parametrize("url,yes", [
    ("https://site.tv/watch?v=abc", True), ("https://site.tv/video/12345", True), ("https://site.tv/videos/some-title", True),
    ("https://site.tv/view_video.php?id=3", True), ("https://www.instagram.com/reel/Cabc/", True), ("https://youtu.be/jNQXAC9IVRw", True),
    ("https://site.tv/video-games/review", False), ("https://site.tv/videos", False), ("https://site.tv/video/poster.jpg", False),
    ("https://www.reddit.com/r/videos/comments/abc/title/", False), ("https://en.wikipedia.org/wiki/Video_2000", False),
    ("https://www.instagram.com/p/Cabc/", False), ("https://site.tv/photos/123", False), ("ftp://site.tv/video/1", False),
])
def test_addresses_of_videos(url, yes):
    assert is_video_link(url) is yes


def test_gallery_dl_leaves_covers_out_of_a_videos_page():
    assert "not in" in core.gallery_filter_args(Options(), "https://site.tv/video/12345")[1]
    assert core.gallery_filter_args(Options(), "https://site.tv/photos/12345") == []
    assert "not in" not in core.gallery_filter_args(Options(mode="images", media="images"), "https://site.tv/video/12345")[1]


# ---- the whole file

@pytest.mark.parametrize("aria2", [False, True])
def test_a_download_that_is_cut_off_is_not_done(site, out, aria2):
    (job,) = run([f"{site}/cut/ep1.mp4"], out, archive=False, mode="direct", aria2=aria2)
    assert job.status == "error", saved(out)
    assert not [p for p in saved(out) if p.suffix == ".mp4" and not p.with_name(p.name + ".aria2").exists()]
    if not aria2:
        assert classify(job.error) == "network" and not saved(out)


# ---- captcha

def test_a_captcha_page_is_never_the_download(site, out):
    (job,) = run([f"{site}/captcha/film.html"], out, archive=False)
    assert job.status == "error" and not saved(out)
    assert classify(job.error) == "captcha" and "solve the check" in job.error
    snap = job.snapshot()
    assert snap["needs_human"] and not snap["needs_login"]


def test_after_you_solved_it_the_browsers_cookies_open_the_page(site, out, tmp_path):
    jar = tmp_path / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t0\thuman\tyes\n")
    (job,) = run([f"{site}/captcha/film.html"], out, archive=False, cookies_file=str(jar))
    assert job.status == "done", job.error
    assert [p.suffix for p in saved(out)] == [".mp4"]


@pytest.mark.parametrize("status,headers,html,wall", [
    (403, {"cf-mitigated": "challenge"}, "", True),
    (200, {}, "<title>Just a moment...</title>", True),
    (429, {}, "<title>Sorry</title><div class='g-recaptcha'></div>", True),
    (403, {}, "<script src='https://geo.captcha-delivery.com/captcha/'></script>", True),
    (200, {}, "<title>My blog</title><p>Hello</p><form><div class='g-recaptcha'></div></form>", False),
    (200, {}, "<title>CAPTCHA - Wikipedia</title><p>A captcha is ...</p>", False),
    (200, {}, "<title>Film</title><script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>", False),
    (403, {}, "<title>Forbidden</title>", False),
    (0, None, "", False),
])
def test_what_counts_as_a_captcha_page(status, headers, html, wall):
    assert captcha_wall(status, headers, html) is wall


# ---- tracking

@pytest.mark.parametrize("link,clean", [
    ("https://youtu.be/jNQXAC9IVRw?si=AbC&t=5", "https://youtu.be/jNQXAC9IVRw?t=5"),
    ("https://www.youtube.com/watch?v=jNQXAC9IVRw&pp=x&feature=share&list=PL1", "https://www.youtube.com/watch?v=jNQXAC9IVRw&list=PL1"),
    ("https://x.com/a/status/1?s=20&t=abc", "https://x.com/a/status/1"),
    ("https://fxtwitter.com/a/status/1?s=20", "https://x.com/a/status/1"),
    ("https://www.instagram.com/reel/Cabc/?igsh=xyz==", "https://www.instagram.com/reel/Cabc/"),
    ("https://www.tiktok.com/@a/video/1?is_from_webapp=1&sender_device=pc", "https://www.tiktok.com/@a/video/1"),
    ("https://site.tv/a?utm_source=x&id=7&fbclid=q&gclid=1", "https://site.tv/a?id=7"),
    ("https://l.facebook.com/l.php?u=https%3A%2F%2Fsite.tv%2Fa%3Futm_source%3Dfb%26id%3D7&h=x", "https://site.tv/a?id=7"),
    ("https://duckduckgo.com/l/?uddg=https%3A%2F%2Fsite.tv%2Fa&rut=1", "https://site.tv/a"),
    ("https://site.tv/a#:~:text=hello", "https://site.tv/a"),
])
def test_tracking_is_removed(link, clean):
    assert parse_urls(link) == [clean]
    assert core.unwrap_url(clean) == clean


@pytest.mark.parametrize("link", [
    "https://site.tv/a?s=20&t=abc&si=1&ref=2",                                       # those names mean something here
    "https://cdn.site.tv/v.mp4?utm_source=x&Expires=1&Signature=abc&Key-Pair-Id=K",   # signed: any change breaks it
    "https://bucket.s3.amazonaws.com/v.mp4?X-Amz-Signature=abc&utm_source=x",
    "https://v16-webapp.tiktok.com/video/x/?_r=1&l=2",                               # not the site's own pages
    "https://site.tv/a?q=a+b%20c&empty=&flag&z=%E2%9C%93#part-2",                    # written as it was
    "https://www.youtube.com/watch?v=jNQXAC9IVRw&t=90",
])
def test_everything_else_in_a_link_stays(link):
    assert strip_tracking(link) == link


def test_an_old_link_is_cleaned_when_it_is_downloaded(site, out):
    mgr = core.Manager(1)
    (job,) = mgr.add([f"{site}/files/ep1.mp4"], Options(out_dir=str(out), archive=False))
    job.url += "?utm_source=old"
    mgr.wait()
    assert job.status == "done" and "utm_" not in job.url
