"""The GUI server: starts the real `grab-gui` process and talks to its HTTP API."""

from __future__ import annotations

import datetime as dt
import json
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.fixture
def gui(tmp_path):
    proc = subprocess.Popen([sys.executable, "-m", "grab.web", "--no-browser", "--port", "0", "--no-auto-update",
                             "--state-dir", str(tmp_path / "state"), "--out", str(tmp_path / "dl")],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    line = proc.stdout.readline()
    m = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
    assert m, line
    base = f"http://127.0.0.1:{m.group(1)}"
    yield base, proc, tmp_path
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        proc.wait(10)


def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def post(url, body, origin=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"Origin": origin} if origin else {})})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def wait_jobs(base, timeout=90):
    deadline = time.time() + timeout
    while True:
        jobs = get(base + "/api/jobs")["jobs"]
        if jobs and all(j["status"] not in ("queued", "running") for j in jobs):
            return jobs
        assert time.time() < deadline, jobs
        time.sleep(0.3)


def test_page_and_config(gui):
    base, _, _ = gui
    html = urllib.request.urlopen(base + "/").read().decode()
    assert "<title>Grab</title>" in html
    cfg = get(base + "/api/config")
    assert cfg["tools"]["yt-dlp"] and "best" in cfg["qualities"]


def test_other_websites_cannot_control_it(gui):
    base, _, _ = gui
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/api/add", {"urls": "https://example.com/a.zip"}, origin="https://evil.example")
    assert e.value.code == 403
    assert get(base + "/api/jobs")["jobs"] == []


def test_send_to_grab_link_only_prefills(gui):
    base, _, _ = gui
    req = urllib.request.Request(base + "/add?url=https%3A%2F%2Fyoutu.be%2Fabc")
    opener = urllib.request.build_opener(type("NoRedirect", (urllib.request.HTTPRedirectHandler,),
                                              {"redirect_request": lambda *a, **k: None}))
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(req)
    assert e.value.code == 302 and e.value.headers["Location"] == "/#add=https%3A%2F%2Fyoutu.be%2Fabc"
    assert get(base + "/api/jobs")["jobs"] == []  # nothing was downloaded


def test_prefs_are_saved(gui):
    base, _, _ = gui
    post(base + "/api/prefs", {"prefs": {"preset": "mp3", "workers": 6}})
    cfg = get(base + "/api/config")
    assert cfg["prefs"]["preset"] == "mp3" and cfg["workers"] == 6


def test_download_through_api_and_history_on_quit(gui, site):
    base, proc, tmp = gui
    assert post(base + "/api/add", {"urls": f"{site}/files/data.zip\n{site}/nothing-here"})["added"] == 2
    jobs = {j["url"].rsplit("/", 1)[-1]: j for j in wait_jobs(base)}
    assert jobs["data.zip"]["status"] == "done" and jobs["data.zip"]["files"]
    assert jobs["nothing-here"]["status"] == "error"
    # files that aren't a job's thumbnail can't be fetched through the thumbnail endpoint
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"{base}/api/thumb/{jobs['data.zip']['id']}")
    # remove + retry endpoints
    post(base + "/api/remove", {"id": jobs["nothing-here"]["id"]})
    assert len(get(base + "/api/jobs")["jobs"]) == 1
    proc.send_signal(signal.SIGTERM)
    proc.wait(10)
    saved = json.loads((tmp / "state" / "history.json").read_text())
    assert [j["status"] for j in saved["jobs"]] == ["done"]


def test_clear_all_hides_past_downloads_but_keeps_files(gui, site):
    base, _, tmp = gui
    post(base + "/api/add", {"urls": f"{site}/files/data.zip\n{site}/nothing-here"})
    jobs = {j["url"].rsplit("/", 1)[-1]: j for j in wait_jobs(base)}
    downloaded = Path(jobs["data.zip"]["files"][-1])
    # "Clear finished" keeps the failed one, so it can still be retried
    assert post(base + "/api/clear", {})["cleared"] == 1
    assert [j["status"] for j in get(base + "/api/jobs")["jobs"]] == ["error"]
    # "Clear all" empties the list, and history at once (no waiting for the next autosave or a quit)
    assert post(base + "/api/clear", {"all": True})["cleared"] == 1
    assert get(base + "/api/jobs")["jobs"] == []
    assert json.loads((tmp / "state" / "history.json").read_text())["jobs"] == []
    assert downloaded.is_file()  # only the list is cleared, never your files


def _start(state, out):
    proc = subprocess.Popen([sys.executable, "-m", "grab.web", "--no-browser", "--port", "0", "--no-auto-update",
                             "--state-dir", str(state), "--out", str(out)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc, "http://127.0.0.1:" + re.search(r":(\d+)/", proc.stdout.readline()).group(1)


def test_failed_download_details_and_log_file(gui, site):
    base, proc, tmp = gui
    post(base + "/api/add", {"urls": f"{site}/nothing-here", "options": {"headers": {"Cookie": "secret=1", "User-Agent": "UA"}}})
    (job,) = wait_jobs(base)
    assert job["status"] == "error"

    def details(b):
        with urllib.request.urlopen(f"{b}/api/details?id={job['id']}") as r:
            assert r.headers["Cache-Control"] == "no-store"
            return r.read().decode()
    text = details(base)
    assert f"Link: {site}/nothing-here" in text and "yt-dlp" in text and "Error:\n" in text and "Log (last" in text
    assert "secret=1" not in text and "'Cookie': '(hidden)'" in text and "'User-Agent': 'UA'" in text  # never a login
    # everything is in the log file too, which stays small
    log = (tmp / "state" / "logs" / "grab.log").read_text()
    assert f"#{job['id']} start {site}/nothing-here" in log and f"#{job['id']} error: " in log
    assert get(base + "/api/config")["log_file"] == str(tmp / "state" / "logs" / "grab.log")
    # a failed download keeps its log after Grab restarts, so Copy details still has something to say
    log_part = text.split("Log (last", 1)[1].split("\n", 1)[1]
    assert log_part.strip()
    proc.send_signal(signal.SIGTERM)
    proc.wait(10)
    proc2, base2 = _start(tmp / "state", tmp / "dl")
    try:
        assert details(base2).split("Log (last", 1)[1].split("\n", 1)[1] == log_part
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{base2}/api/details?id=999")
    finally:
        proc2.send_signal(signal.SIGTERM)
        proc2.wait(10)


def test_only_the_extension_may_add_a_page_of_files(gui, site):
    base, _, _ = gui
    body = {"page": f"{site}/gallery.html", "title": "Holiday Photos", "items": [{"url": f"{site}/files/pics/big.png", "kind": "image"}]}
    for origin in (None, "https://evil.example"):
        with pytest.raises(urllib.error.HTTPError) as e:
            post(base + "/api/ext/add_many", body, origin=origin)
        assert e.value.code == 403
    ext = "chrome-extension://hejmghgkkgadcieojoganellldeehhog"
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/api/ext/add_many", {**body, "items": [{"url": "file:///etc/passwd"}, {"url": "javascript:alert(1)"}]}, origin=ext)
    assert e.value.code == 400  # only web links
    assert post(base + "/api/ext/add_many", body, origin=ext)["added"] == 1
    jobs = wait_jobs(base)
    assert [j["status"] for j in jobs] == ["done", "done"]
    assert jobs[-1]["files"][-1].endswith("/127.0.0.1/Holiday Photos/big.png")


def test_auto_download_skips_what_grab_already_has(gui, site):
    base, _, _ = gui
    ext = "chrome-extension://hejmghgkkgadcieojoganellldeehhog"
    url = f"{site}/files/data.zip"
    assert post(base + "/api/ext/add", {"url": url, "page": url, "auto": True}, origin=ext)["added"] == 1
    again = post(base + "/api/ext/add", {"url": url, "page": url, "auto": True}, origin=ext)
    assert again["added"] == 0 and again["duplicate"]
    assert post(base + "/api/ext/add", {"url": url, "page": url}, origin=ext)["added"] == 1  # a click is always taken
    assert sorted(j["status"] for j in wait_jobs(base)) == ["done", "skipped"]   # the same file isn't kept twice


def _no_redirect(url, headers=None):
    opener = urllib.request.build_opener(type("NoRedirect", (urllib.request.HTTPRedirectHandler,),
                                              {"redirect_request": lambda *a, **k: None}))
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(urllib.request.Request(url, headers=headers or {}))
    return e.value


def test_send_to_grab_with_key_downloads_right_away(gui, site):
    base, _, _ = gui
    key = get(base + "/api/config")["send_key"]
    assert len(key) >= 16
    link = urllib.parse.quote(f"{site}/files/data.zip", safe="")
    # a link some website made (no key / wrong key): only pre-fills, downloads nothing
    for k in ("", "&key=wrong"):
        r = _no_redirect(f"{base}/add?url={link}{k}")
        assert r.headers["Location"].startswith("/#add=")
    assert get(base + "/api/jobs")["jobs"] == []
    # your own Send to Grab button (has the key): downloads straight away
    r = _no_redirect(f"{base}/add?key={key}&url={link}")
    assert r.headers["Location"].startswith("/#added=")
    jobs = wait_jobs(base)
    assert [j["status"] for j in jobs] == ["done"]
    assert get(base + "/api/config")["send_key"] == key  # stable across requests


def test_requests_for_other_hosts_are_refused(gui):
    base, _, _ = gui
    req = urllib.request.Request(base + "/api/config", headers={"Host": "evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403


def test_only_the_extension_gets_the_key(gui):
    base, _, _ = gui
    with pytest.raises(urllib.error.HTTPError):
        post(base + "/api/ext/hello", {}, origin="https://evil.example")
    req = urllib.request.Request(base + "/api/ext/hello", data=b"{}", method="POST",
                                 headers={"Origin": "chrome-extension://hejmghgkkgadcieojoganellldeehhog"})
    with urllib.request.urlopen(req) as r:
        assert json.load(r)["key"] == get(base + "/api/config")["send_key"]


def test_menu_bar_paste_uses_saved_format(gui, site):
    base, _, _ = gui
    post(base + "/api/prefs", {"prefs": {"preset": "mp3"}})
    assert post(base + "/api/quick_add", {"urls": f"see this {site}/files/clip.mp4 and"})["added"] == 1
    (job,) = wait_jobs(base)
    assert job["status"] == "done", job["error"]
    assert job["mode"] == "audio" and job["files"][-1].endswith(".mp3")   # your saved "MP3 audio" choice


def test_move_endpoint_changes_who_is_next(gui, site):
    base, _, _ = gui
    post(base + "/api/prefs", {"prefs": {"workers": 1}})
    post(base + "/api/add", {"urls": f"{site}/slow/big.bin", "options": {"mode": "direct", "aria2": False}})  # one slow connection holds the only worker
    deadline = time.time() + 20
    while not any(j["status"] == "running" for j in get(base + "/api/jobs")["jobs"]):
        assert time.time() < deadline
        time.sleep(0.1)
    post(base + "/api/add", {"urls": "\n".join(f"{site}/files/data.zip?n={n}" for n in (1, 2, 3))})

    def line():
        waiting = [j for j in get(base + "/api/jobs")["jobs"] if j["queue_pos"]]
        return [j["url"][-1] for j in sorted(waiting, key=lambda j: j["queue_pos"])]

    assert line() == ["1", "2", "3"]
    third = next(j for j in get(base + "/api/jobs")["jobs"] if j["url"].endswith("n=3"))
    assert post(base + "/api/move", {"id": third["id"], "to": "top"}) == {"ok": True}
    assert line() == ["3", "1", "2"]
    assert post(base + "/api/move", {"id": third["id"], "to": "bottom"}) == {"ok": True}
    assert line() == ["1", "2", "3"]
    assert post(base + "/api/move", {"id": third["id"], "to": "sideways"}) == {"ok": False}
    post(base + "/api/cancel", {})


def test_export_writes_a_list_that_can_be_imported_again(gui, site):
    base, _, tmp = gui
    assert post(base + "/api/export", {"which": "all"}) == {"count": 0}       # nothing yet: no empty file
    post(base + "/api/add", {"urls": f"{site}/files/data.zip\n{site}/nothing-here"})
    wait_jobs(base)
    failed = post(base + "/api/export", {"which": "failed"})
    assert failed["count"] == 1
    assert Path(failed["path"]).parent == tmp / "dl" and Path(failed["path"]).name.startswith("grab-links-failed-")
    assert Path(failed["path"]).read_text() == f"{site}/nothing-here\n"
    everything = post(base + "/api/export", {"which": "nonsense"})              # unknown view: everything
    assert Path(everything["path"]).read_text().split() == [f"{site}/files/data.zip", f"{site}/nothing-here"]


def test_history_switch_is_saved_and_cleans_the_file(gui, site):
    base, proc, tmp = gui
    post(base + "/api/add", {"urls": f"{site}/files/data.zip"})
    wait_jobs(base)
    history = tmp / "state" / "history.json"
    deadline = time.time() + 10
    while not (history.exists() and json.loads(history.read_text())["jobs"]):   # autosave runs every couple of seconds
        assert time.time() < deadline
        time.sleep(0.2)
    post(base + "/api/prefs", {"prefs": {"keep_history": False}})
    assert json.loads(history.read_text())["jobs"] == []
    assert len(get(base + "/api/jobs")["jobs"]) == 1                            # still on screen
    assert get(base + "/api/config")["prefs"]["keep_history"] is False


def test_extension_sends_a_cdn_video_with_no_extension_as_a_plain_file(gui, site):
    """A signed CDN link (no extension, application/octet-stream) is what yt-dlp can only save as .unknown_video."""
    base, _, tmp = gui
    ext = "chrome-extension://hejmghgkkgadcieojoganellldeehhog"
    page = f"{site}/octet.html"
    post(base + "/api/ext/add", {"url": f"{site}/octet/abc123?sig=1", "page": page, "title": "Octet page", "direct": True}, origin=ext)
    (done,) = wait_jobs(base)
    assert done["status"] == "done", (done["error"], done["log"])
    (file,) = done["files"]
    assert Path(file).parent == tmp / "dl" / "127.0.0.1" and Path(file).name == "Octet page.mp4"   # named by what it is
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", file],
                           capture_output=True, text=True)
    assert float(probe.stdout) > 5                                                                 # and it plays
    assert not list((tmp / "dl").rglob("*.unknown_video")) and not list((tmp / "dl").rglob("*.part"))


# ---- picking what to download ----

EXT = "chrome-extension://hejmghgkkgadcieojoganellldeehhog"


def hold_downloads(base, **prefs):
    """Close the download window, so links to real sites only wait in the list: nothing goes online."""
    now = dt.datetime.now()
    post(base + "/api/prefs", {"prefs": {**prefs, "window_on": True, "window_start": f"{now + dt.timedelta(hours=2):%H:%M}",
                                         "window_end": f"{now + dt.timedelta(hours=3):%H:%M}"}})


def jobs_of(base):
    return get(base + "/api/jobs")["jobs"]


SUB = "https://www.reddit.com/r/pics/"


def test_listing_and_picking_are_closed_to_other_websites(gui, site):
    base, _, _ = gui
    for path, body in (("/api/list", {"url": f"{site}/files_index.html"}),
                       ("/api/add_picked", {"source": SUB, "title": "x", "items": [{"url": f"{site}/files/data.zip", "kind": "file"}]})):
        for origin in ("https://evil.example", EXT):
            with pytest.raises(urllib.error.HTTPError) as e:
                post(base + path, body, origin=origin)
            assert e.value.code == 403
    assert jobs_of(base) == []


def test_list_shows_what_a_link_holds_and_downloads_nothing(gui, site):
    base, _, tmp = gui
    r = post(base + "/api/list", {"url": f"{site}/files_index.html", "count": 2})
    assert r["kind"] == "list" and r["title"] == "Release Bundle" and r["next"] == 2 and r["listing"]
    assert [i["url"].rsplit("/", 1)[-1] for i in r["items"]] == ["ep1.mp4", "ep2.mp4"]
    more = post(base + "/api/list", {"url": f"{site}/files_index.html", "start": 2, "count": 2, "listing": r["listing"]})
    assert [i["title"] for i in more["items"]] == ["Checksum Archive"] and more["next"] is None and more["listing"] == r["listing"]
    bad = post(base + "/api/list", {"url": f"{site}/nothing-here"})
    assert bad["kind"] == "error" and "404" in bad["error"] and bad["needs_login"] is False and "Tip" not in bad["tip"]
    assert jobs_of(base) == [] and not (tmp / "dl").exists()


def test_a_subreddit_waits_for_you_to_pick(gui):
    base, _, _ = gui
    hold_downloads(base)
    r = post(base + "/api/add", {"urls": SUB})
    assert r == {"added": 0, "pick": [SUB]} and jobs_of(base) == []
    assert post(base + "/api/quick_add", {"urls": f"look {SUB}"}) == {"added": 0, "pick": [SUB]}
    # a single post, a direct file preset and "Only items" don't need asking
    single = "https://www.reddit.com/r/pics/comments/abc/a_title/"
    assert post(base + "/api/add", {"urls": f"{SUB}\n{single}"}) == {"added": 1, "pick": [SUB]}
    assert post(base + "/api/add", {"urls": "https://x.com/nasa", "options": {"items": "1-5"}}) == {"added": 1}
    assert post(base + "/api/add", {"urls": "https://x.com/other", "options": {"mode": "direct"}}) == {"added": 1}
    # "Download all instead"
    assert post(base + "/api/add", {"urls": SUB, "pick": False}) == {"added": 1}
    assert SUB in [j["url"] for j in jobs_of(base)]


def test_picking_can_be_switched_off(gui):
    base, _, _ = gui
    hold_downloads(base, pick_first=False)
    assert post(base + "/api/add", {"urls": SUB}) == {"added": 1}
    assert post(base + "/api/quick_add", {"urls": "https://x.com/nasa"}) == {"added": 1}
    assert post(base + "/api/ext/add", {"url": "https://x.com/other", "page": "https://x.com/other"}, origin=EXT)["added"] == 1
    assert [j["status"] for j in jobs_of(base)] == ["queued"] * 3


def test_bookmarklet_and_extension_open_the_picker(gui):
    base, _, _ = gui
    hold_downloads(base)
    key = get(base + "/api/config")["send_key"]
    quoted = urllib.parse.quote(SUB, safe="")
    r = _no_redirect(f"{base}/add?key={key}&url={quoted}")
    assert r.headers["Location"] == f"/#pick={quoted}&key={key}"
    # without the key it still only pre-fills
    assert _no_redirect(f"{base}/add?url={quoted}").headers["Location"] == f"/#add={quoted}"
    r = post(base + "/api/ext/add", {"url": SUB, "page": SUB}, origin=EXT)
    assert r == {"pick": True, "added": 0, "ids": [], "open": f"/#pick={quoted}&key={key}"}
    assert jobs_of(base) == []
    # auto-download never asks
    assert post(base + "/api/ext/add", {"url": SUB, "page": SUB, "auto": True}, origin=EXT)["added"] == 1


def test_hover_and_reddit_buttons_do_not_fetch_twice(gui):
    base, _, _ = gui
    hold_downloads(base)
    permalink = "https://www.reddit.com/r/pics/comments/abc/a_title/"
    body = {"url": permalink, "page": permalink, "once": True}
    assert post(base + "/api/ext/add", body, origin=EXT)["added"] == 1
    assert post(base + "/api/ext/add", body, origin=EXT) == {"added": 0, "ids": [], "duplicate": True}
    # a picture is compared after its link is cleaned up (preview.redd.it -> i.redd.it)
    picture = {"url": "https://preview.redd.it/abc123.jpg?width=640&s=x", "page": permalink, "direct": True, "once": True}
    assert post(base + "/api/ext/add", picture, origin=EXT)["added"] == 1
    assert post(base + "/api/ext/add", {**picture, "url": "https://i.redd.it/abc123.jpg"}, origin=EXT)["duplicate"]


def test_picked_items_are_one_group_files_as_they_are_and_posts_through_the_normal_pipeline(gui, site):
    base, _, tmp = gui
    hold_downloads(base)
    post_link = "https://www.reddit.com/r/pics/comments/abc/a_title/"
    items = [
        {"url": f"{site}/files/pics/a/image.jpg", "page": post_link, "kind": "image"},
        {"url": f"{site}/files/pics/b/image.jpg", "page": post_link, "kind": "image"},
        {"url": f"{site}/files/ep1.mp4", "page": f"{site}/files/ep1.mp4", "kind": "video"},   # a plain file
        {"url": post_link, "page": post_link, "kind": "video"},                                 # Reddit video: its post
        {"url": "https://www.redgifs.com/watch/x", "page": post_link, "kind": "post"},
        {"url": "file:///etc/passwd", "kind": "image"}, {"url": "javascript:alert(1)", "kind": "image"}, "nonsense",
    ]
    options = {"mode": "audio", "audio_format": "mp3", "items": "1-2", "out_dir": str(tmp / "dl")}
    r = post(base + "/api/add_picked", {"source": SUB, "title": "r/pics", "items": items, "options": options})
    assert r["added"] == 5
    jobs = jobs_of(base)
    (group,) = [j for j in jobs if not j["parent"]]
    assert group["title"] == "5 picked from r/pics" and group["children"] == 5 and group["url"] == SUB
    kids = {j["url"]: j["mode"] for j in jobs if j["parent"] == group["id"]}
    assert kids == {f"{site}/files/pics/a/image.jpg": "direct", f"{site}/files/pics/b/image.jpg": "direct",
                    f"{site}/files/ep1.mp4": "direct", post_link: "audio", "https://www.redgifs.com/watch/x": "audio"}
    deadline = time.time() + 10
    while not (history := json.loads((tmp / "state" / "history.json").read_text() if (tmp / "state" / "history.json").exists() else '{"jobs": []}'))["jobs"]:
        assert time.time() < deadline
        time.sleep(0.2)
    opts = {j["url"]: j["opts"] for j in history["jobs"] if j["parent"]}
    picture, linked = opts[f"{site}/files/pics/b/image.jpg"], opts[post_link]
    assert (picture["referer"], picture["aria2"], picture["filename"], picture["items"]) == (SUB, False, "image (2).jpg", "")
    assert picture["subfolder"] == linked["subfolder"] == "r-pics"
    assert (linked["referer"], linked["filename"], linked["items"]) == ("", "", "")
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/api/add_picked", {"source": SUB, "title": "x", "items": []})
    assert e.value.code == 400


def test_picked_files_are_saved_under_their_own_names(gui, site):
    base, _, tmp = gui
    items = [{"url": f"{site}/files/pics/{n}", "page": f"{site}/gallery.html", "kind": "image"}
             for n in ("a/image.jpg", "b/image.jpg", "noext?format=png")]
    assert post(base + "/api/add_picked", {"source": f"{site}/gallery.html", "title": "Holiday Photos", "items": items,
                                           "options": {"out_dir": str(tmp / "dl")}})["added"] == 3
    jobs = wait_jobs(base)
    assert all(j["status"] == "done" for j in jobs), [(j["url"], j["error"]) for j in jobs]
    assert {f.name for f in (tmp / "dl" / "127.0.0.1" / "Holiday Photos").iterdir()} == {"image.jpg", "image (2).jpg", "noext.png"}


def test_everything_on_page_sends_web_pages_through_the_normal_pipeline(gui, site):
    base, _, _ = gui
    hold_downloads(base)
    body = {"page": f"{site}/gallery.html", "title": "Holiday Photos", "items": [
        {"url": f"{site}/files/pics/big.png", "kind": "image"}, {"url": f"{site}/player.html", "kind": "page"}]}
    assert post(base + "/api/ext/add_many", body, origin=EXT)["added"] == 2
    jobs = jobs_of(base)
    assert [j["title"] for j in jobs if not j["parent"]] == ["2 files from Holiday Photos"]
    assert {j["url"].rsplit("/", 1)[-1]: j["mode"] for j in jobs if j["parent"]} == {"big.png": "direct", "player.html": "auto"}


def test_pickthumb_fetches_only_what_a_listing_returned(site):
    from grab import web
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # the picture only answers with the listed page as Referer, like Pixiv's
        listing = web._remember_listing("", {"source": f"{site}/player.html", "items": [
            {"id": "1", "thumb": f"{site}/protected/pics/big.png"}, {"id": "2", "thumb": f"{site}/page.html"},
            {"id": "3", "thumb": "file:///etc/passwd"}]})
        with urllib.request.urlopen(f"{base}/api/pickthumb?l={listing}&i=1") as r:
            assert r.headers["Content-Type"] == "image/png" and r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.read().startswith(b"\x89PNG")

        def refused(query, headers=None):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(f"{base}/api/pickthumb?{query}", headers=headers or {}))
            return e.value.code
        assert refused(f"l={listing}&i=2") == 404                              # not a picture
        assert refused(f"l={listing}&i=3") == 404                              # not a web address
        assert refused(f"l={listing}&i=9") == refused("l=made-up&i=1") == 404
        assert refused(f"url={urllib.parse.quote(site + '/files/pics/big.png')}") == 404   # not an open proxy
        assert refused(f"l={listing}&i=1", {"Host": "evil.example"}) == 403
        for n in range(6):                                                     # only the last five listings are kept
            web._remember_listing("", {"source": f"{site}/{n}", "items": []})
        assert refused(f"l={listing}&i=1") == 404
    finally:
        srv.shutdown()


def test_a_web_page_posing_as_a_picture_fails_instead_of_being_saved(gui, site):
    base, _, tmp = gui
    post(base + "/api/add_picked", {"source": f"{site}/gallery.html", "title": "Walled", "options": {"out_dir": str(tmp / "dl")},
                                    "items": [{"url": f"{site}/walled/photo.jpg", "page": f"{site}/gallery.html", "kind": "image"}]})
    post(base + "/api/ext/add", {"url": f"{site}/walled/hovered.jpg", "page": f"{site}/gallery.html", "direct": True,
                                 "once": True, "kind": "image"}, origin=EXT)
    jobs = [j for j in wait_jobs(base) if not j["children"]]
    assert [j["status"] for j in jobs] == ["error", "error"], [(j["url"], j["files"]) for j in jobs]
    assert all("HTML page instead of media" in j["error"] for j in jobs)
    assert not [f for f in (tmp / "dl").rglob("*") if f.is_file()]


def _post_raw(url, data: bytes, origin=None):
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/octet-stream", **({"Origin": origin} if origin else {})})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def test_a_crawl_downloads_with_the_browsers_cookies_and_refuses_empty_files(gui, site):
    """A crawled page's files come with the browser's cookies for their hosts (kept private, in a file only you can
    read), so a file only the logged-in browser may have downloads; a file that comes back empty fails with the
    reason instead of leaving an empty "video.mp4"."""
    base, _, tmp = gui
    page = f"{site}/crawl.html"
    cookies = [{"domain": "127.0.0.1", "hostOnly": True, "path": "/", "name": "session", "value": "ok123", "secure": False}]
    body = {"page": page, "title": "Crawled", "crawled": True, "cookies": cookies, "items": [
        {"url": f"{site}/cookie-protected/clip.mp4", "kind": "video", "name": "Clip"},
        {"url": f"{site}/empty/blank.mp4", "kind": "video", "name": "Blank"}]}
    assert post(base + "/api/ext/add_many", body, origin=EXT)["added"] == 2
    jobs = {j["url"].rsplit("/", 1)[-1]: j for j in wait_jobs(base) if j["parent"]}
    assert jobs["clip.mp4"]["status"] == "done", jobs["clip.mp4"]["error"]
    assert jobs["blank.mp4"]["status"] == "error" and "empty file" in jobs["blank.mp4"]["error"], jobs["blank.mp4"]
    saved = {f.name for f in (tmp / "dl" / "127.0.0.1" / "Crawled").iterdir()}
    assert saved == {"clip.mp4"}, saved                                   # no empty blank.mp4 left behind
    kept = list((tmp / "state" / "logins").glob("crawl-*.txt"))
    assert len(kept) == 1 and oct(kept[0].stat().st_mode & 0o777) == "0o600"
    assert "ok123" in kept[0].read_text()
    # without the cookies the protected file isn't given out (the cookies really were what made it work)
    post(base + "/api/ext/add_many", {**body, "cookies": [], "title": "No cookies",
                                      "items": [{"url": f"{site}/cookie-protected/vp9.webm", "kind": "video"}]}, origin=EXT)
    late = [j for j in wait_jobs(base) if j["url"].endswith("vp9.webm")]
    assert late and late[0]["status"] == "error"


def test_not_media_reason_tells_a_video_from_an_error_message():
    from grab.extract import not_media_reason
    mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100
    assert not_media_reason("clip.mp4", mp4, 5000) == ""
    assert "empty" in not_media_reason("clip.mp4", b"", 0)
    assert "web page" in not_media_reason("clip.mp4", b"<!DOCTYPE html><html>Forbidden", 40)
    assert "JSON" in not_media_reason("clip.mp4", b'{"error": "token expired"}', 26)
    assert "playlist" in not_media_reason("clip.mp4", b"#EXTM3U\n#EXT-X-VERSION:3\n", 30)
    assert not_media_reason("photo.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 50, 54) == ""
    assert not_media_reason("notes.txt", b"hello", 5) == ""               # not supposed to be media: left alone
    assert not_media_reason("clip.mp4", bytes(range(256)) * 4, 1024) == ""  # binary we don't recognise: kept


def test_a_recording_from_the_extension_is_saved_piece_by_piece(gui):
    base, _, tmp = gui
    q = "id=abcdef0123456789&name=My%20Clip&page=https%3A%2F%2Fexample.com%2Fwatch%2F1"
    with pytest.raises(urllib.error.HTTPError) as e:
        _post_raw(f"{base}/api/ext/record?{q}&seq=0", b"x")              # only the extension may send one
    assert e.value.code == 403
    assert _post_raw(f"{base}/api/ext/record?{q}&seq=0", b"\x1aE\xdf\xa3webm-part-one", origin=EXT)["ok"]
    with pytest.raises(urllib.error.HTTPError) as e:
        _post_raw(f"{base}/api/ext/record?{q}&seq=5", b"lost", origin=EXT)  # out of order: refused, nothing written
    assert e.value.code == 409
    assert _post_raw(f"{base}/api/ext/record?{q}&seq=1", b"-part-two", origin=EXT)["ok"]
    done = _post_raw(f"{base}/api/ext/record?{q}&seq=2&end=1", b"", origin=EXT)
    assert done["ok"] and done["saved"].endswith("My Clip (recorded).webm")
    f = Path(done["saved"])
    assert f.read_bytes() == b"\x1aE\xdf\xa3webm-part-one-part-two"
    assert f.parent.name == "example.com" and f.parent.parent == tmp / "dl"
    with pytest.raises(urllib.error.HTTPError) as e:                     # a bad id
        _post_raw(f"{base}/api/ext/record?id=../../x&seq=0", b"x", origin=EXT)
    assert e.value.code == 400


def test_ping_says_where_grabs_folder_is_inside_downloads(gui):
    base, _, _ = gui
    assert "downloads_sub" in get(base + "/api/ext/ping")


EXT = "chrome-extension://hejmghgkkgadcieojoganellldeehhog"


def test_crawls_wait_in_grab_until_the_extension_takes_them(gui):
    """`grab crawl` / POST /api/crawl: pages wait in Grab (each once), the ping says how many, only the extension may
    take them, and taking them empties the queue."""
    base, _, tmp = gui
    r = post(base + "/api/crawl", {"urls": "https://site.example/videos\nhttps://site.example/videos\nnot a link", "every": "6h",
                                   "options": {"next": True, "onlyNew": True, "bogus": 1, "depth": "2"}})
    assert r["added"] == 1, r
    t = r["tasks"][0]
    assert t["url"] == "https://site.example/videos" and t["every"] == 6 and t["options"] == {"next": True, "depth": 2, "onlyNew": True}
    assert post(base + "/api/crawl", {"urls": ["https://site.example/videos"]})["added"] == 0   # already waiting
    assert get(base + "/api/ext/ping")["crawls"] == 1
    assert [x["url"] for x in get(base + "/api/crawls")["tasks"]] == ["https://site.example/videos"]
    assert json.loads((tmp / "state" / "crawl_tasks.json").read_text())[0]["url"] == "https://site.example/videos"
    with pytest.raises(urllib.error.HTTPError) as e:  # a web page can't take them (nor see them)
        post(base + "/api/ext/crawl_tasks", {}, origin="https://evil.example")
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:  # nor add one
        post(base + "/api/crawl", {"urls": "https://site.example/x"}, origin="https://evil.example")
    assert e.value.code == 403
    taken = post(base + "/api/ext/crawl_tasks", {}, origin=EXT)["tasks"]
    assert [x["url"] for x in taken] == ["https://site.example/videos"]
    assert post(base + "/api/ext/crawl_tasks", {}, origin=EXT)["tasks"] == []                  # each once
    assert get(base + "/api/ext/ping")["crawls"] == 0


def test_crawl_bad_requests_and_removing(gui):
    base, _, _ = gui
    for body, word in (({"urls": ""}, "no page links"), ({"urls": "https://s.example/a", "every": "soon"}, "not a time")):
        with pytest.raises(urllib.error.HTTPError) as e:
            post(base + "/api/crawl", body)
        assert e.value.code == 400 and word in json.load(e.value)["error"]
    ids = [t["id"] for t in post(base + "/api/crawl", {"urls": "https://s.example/a https://s.example/b"})["tasks"]]
    assert post(base + "/api/crawl/remove", {"id": ids[0]})["removed"] == 1
    assert [t["url"] for t in get(base + "/api/crawls")["tasks"]] == ["https://s.example/b"]
    assert post(base + "/api/crawl/remove", {})["removed"] == 1
    assert get(base + "/api/crawls")["tasks"] == []


def test_grab_crawl_command_hands_pages_to_grab(gui, tmp_path):
    base, _, _ = gui
    port = base.rsplit(":", 1)[1]
    pages = tmp_path / "pages.txt"
    pages.write_text("# my pages\nhttps://s.example/one\nhttps://s.example/two\n")
    run = lambda *a: subprocess.run([sys.executable, "-m", "grab.cli", "crawl", "--port", port, *a], capture_output=True, text=True, timeout=60)
    r = run("-f", str(pages), "https://s.example/three", "--every", "1d", "--next", "--to-the-end")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Handed 3 page(s)" in r.stdout and "every 24 h" in r.stdout
    tasks = get(base + "/api/crawls")["tasks"]
    assert [t["url"] for t in tasks] == ["https://s.example/three", "https://s.example/one", "https://s.example/two"]
    assert tasks[0]["every"] == 24 and tasks[0]["options"] == {"onlyNew": True, "next": True, "scroll": "end"}
    r = run("--list")
    assert r.returncode == 0 and "3 crawl(s) waiting" in r.stdout and "https://s.example/two" in r.stdout
    r = run("https://s.example/x", "--every", "whenever")
    assert r.returncode == 2 and "not a time" in r.stderr
    r = run("--clear")
    assert r.returncode == 0 and "Dropped 3" in r.stdout
    r = subprocess.run([sys.executable, "-m", "grab.cli", "crawl", "--port", "1", "https://s.example/x"], capture_output=True, text=True, timeout=60)
    assert r.returncode != 0


def test_api_config_retry_deep_and_ext_headers_quality(gui, site):
    base, _, tmp = gui
    cfg = get(base + "/api/config")
    assert "image_formats" in cfg and "webp" in cfg["image_formats"]
    assert "naming_styles" in cfg and "uploader" in cfg["naming_styles"]

    hold_downloads(base)
    # Extension sends captured iframe headers, quality choice, and per-host cookies
    body = {
        "url": f"{site}/files/hls/master.m3u8",
        "page": f"{site}/player.html",
        "title": "Captured Stream Title",
        "quality": "720p",
        "headers": {"Referer": f"{site}/embed_player.html", "Origin": site, "X-Playback-Token": "tok123"},
        "cookies": [{"domain": "127.0.0.1", "hostOnly": True, "path": "/", "name": "session", "value": "ok123", "secure": False}],
    }
    r = post(base + "/api/ext/add", body, origin=EXT)
    assert r["added"] == 1 and r["ids"]
    # Test /api/retry_deep switches job to deep_extract=True and requeues it
    job_id = r["ids"][0]
    deep_r = post(base + "/api/retry_deep", {"id": job_id})
    assert deep_r == {"ok": True}
    # Unknown job id -> 400
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/api/retry_deep", {"id": 999999})
    assert e.value.code == 400
    # /api/ext/add cookies persisted to private crawl-*.txt file
    kept = list((tmp / "state" / "logins").glob("crawl-*.txt"))
    assert kept and "ok123" in kept[0].read_text()


def test_ext_add_keeps_tokens_out_of_history_and_files_private(gui, site):
    """Authorization / X-... tokens captured by the extension live in memory only; Cookie is never accepted;
    the history and prefs files are readable by this user alone; a bad proxy is refused."""
    import stat
    base, _, tmp = gui
    hold_downloads(base)
    body = {"url": f"{site}/files/hls/master.m3u8", "page": f"{site}/player.html",
            "headers": {"Referer": f"{site}/embed.html", "Authorization": "Bearer SECRET-TOKEN-1",
                        "X-Playback-Token": "tok-SECRET-2", "Cookie": "sid=SECRET-COOKIE-3", "X-Bad\r\nEvil": "v"}}
    assert post(base + "/api/ext/add", body, origin=EXT)["added"] == 1
    history = tmp / "state" / "history.json"
    deadline = time.time() + 15
    while not (history.exists() and "master.m3u8" in history.read_text()):  # autosaved every couple of seconds
        assert time.time() < deadline, "history was never saved"
        time.sleep(0.3)
    text = history.read_text()
    assert "SECRET" not in text and "Authorization" not in text and "Cookie" not in text and "Evil" not in text
    assert f"{site}/embed.html" in text  # the plain Referer is kept
    for f in (history, tmp / "state" / "prefs.json"):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/api/prefs", {"prefs": {"proxy_url": "file:///etc/hosts"}})
    assert e.value.code == 400
