"""Offline tests against a fake Google. Run: python test_app.py"""
import base64
import csv
import hashlib
import json
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

import app
import engine
import updates

engine.PAUSE = 0
engine.good_link = lambda v: v or None
FILES, HITS, RANGES = {}, Counter(), []


class Files(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        name = self.path[1:]
        HITS[name] += 1
        if name not in FILES:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        data, start = FILES[name], 0
        if (rng := self.headers.get("Range")) and "norange" not in name:
            RANGES.append(name)
            start = int(rng[6:-1])
        self.send_response(206 if start else 200)
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        if "drop" in name and HITS[name] == 1:
            self.wfile.write(data[: len(data) // 2])
            self.wfile.flush()
            self.connection.shutdown(2)
            self.close_connection = True
            return
        self.wfile.write(data[start:])

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Files)
threading.Thread(target=srv.serve_forever, daemon=True).start()
JAN = 1736899200000  # 2025-01-15


def item(key, name, data, listed=None, copy=False, rec=(2, 0, 2), url=None, taken=JAN, live=None, edited=None, video=False, origin=1):
    """An item as gpmc decodes it, plus its download reply."""
    url = url or key
    FILES[url] = data
    link = lambda n: f"http://127.0.0.1:{srv.server_port}/{n}"
    sha = hashlib.sha1(listed if listed is not None else data).digest()
    d5 = {"1": 2 if video else 1, "3" if video else "2": {"4": {}} if edited else {"1": {}}}
    media = {"3": {"5": link(url)}} if video else {"2": {"5": link(url), "6": link(url)}}
    if live:
        FILES[key + "m"] = live
        d5["5"] = {"2": {"4": {"1": 1}}}
        media["5"] = {"2": {"5": link(key + "m")}}
    if edited:
        FILES[key + "e"] = edited
        media["2"]["5"] = link(key + "e")
    raw = {"1": key, "5": d5, "2": {
        "4": name, "7": taken, "8": 19800000, "9": taken, "10": len(data), "5": [{"1": 27}] if copy else [],
        "21": {"1": base64.urlsafe_b64encode(sha).decode().rstrip("=")}, "30": {"1": origin}, "35": dict(zip("123", rec))}}
    return raw, {"1": {"5": media}}


def http_error(code):
    r = requests.Response()
    r.status_code, r.url = code, "https://photosdata-pa.googleapis.com/x"
    return requests.HTTPError(response=r)


class FakeGoogle:
    def __init__(self):
        self.binned, self.ignore = [], False
        self.items, self.fail_page, self.expired, self.new, self.gone, self.asked = {}, False, False, [], [], 0

    def __call__(self, cred):
        return self

    def add(self, *a, **k):
        raw, links = item(*a, **k)
        self.items[raw["1"]] = (raw, links)
        return raw

    def get_library_state(self, sync=""):
        if sync:
            if self.expired:
                self.expired = False
                raise http_error(400)
            return {"1": {"6": "s2", "2": self.new, "9": [{"1": {"1": 1, "2": {"1": k}}} for k in self.gone]}}
        raws = [r for r, _ in self.items.values()]
        return {"1": {"1": "more", "6": "s1", "2": raws[:3]}}

    def get_library_page_init(self, resume):
        assert resume == "more"
        if self.fail_page:
            raise http_error(404)
        return {"1": {"2": [r for r, _ in self.items.values()][3:]}}

    def get_thumbnail(self, key, *size, crop):
        return b"picture of " + key.encode()

    def move_remote_media_to_trash(self, keys):
        self.binned += keys
        if not self.ignore:
            for raw, _ in self.items.values():
                if raw["2"]["21"]["1"] in keys and not raw["2"]["5"]:
                    self.new.append(raw | {"2": raw["2"] | {"16": {"3": 1}}})

    def get_download_urls(self, key):
        self.asked += 1
        return self.items[key][1]


def run(e, phase, job, *args, expect_error=False):
    e.start(phase, job, *args)
    end = time.time() + 30
    while e.phase != "idle":
        assert time.time() < end, "timed out"
        time.sleep(0.01)
    assert bool(e.error) == expect_error, (e.error, e.message)
    return e.error or e.message


def one(e, key):
    r = dict(e.query("SELECT * FROM items WHERE key=?", key)[0])
    r["files"] = json.loads(r["files"])
    return r


def new_engine(g, folder):
    e = engine.Engine(g)
    e.email, e.cred = "me@example.com", "x"
    e.nap = lambda s: engine.Engine.nap(e, min(s, 0.01))
    e.open_folder(str(folder))
    return e


def test_backup(tmp):
    g, big = FakeGoogle(), bytes(range(256)) * 8000
    g.add("a", "same.jpg", b"first")
    g.add("b", "same.jpg", b"second")
    g.add("q", "paid.jpg", b"paid", rec=(1, 4, 2))
    g.add("c", "copy of a.jpg", b"first", copy=True)
    g.add("s", "saver.jpg", b"small!", listed=b"the original", copy=True, rec=(2, 0, 1))
    g.add("l", "live.HEIC", b"still", live=b"moving")
    g.add("e", "ed.jpg", b"plain", edited=b"cropped")
    g.add("v", "clip.mp4", big, url="drop1", video=True)
    g.add("w", "clip2.mp4", big[::-1], url="drop-norange", video=True)
    g.add("x", "con.jpg", b"reserved", taken=0)
    g.add("p", "../../evil:name?.jpg", b"path")
    g.add("m", "gone.jpg", b"missing", origin=4)
    g.add("u", "odd.jpg", b"odd", rec=(2, 9, 2))
    del FILES["m"]
    e = new_engine(g, tmp)

    g.fail_page = True
    run(e, "scanning", e.scan, expect_error=True)
    assert e.meta("resume") == "more" and e.query("SELECT count(*) FROM items")[0][0] == 3
    g.fail_page = False
    run(e, "scanning", e.scan)
    assert [one(e, k)["grp"] for k in "aqcmu"] == ["unlimited", "quota", "unlimited", "shared", "unknown"] and one(e, "c")["copy"] == 1

    msg = run(e, "downloading", e.download, engine.GROUPS)
    assert "1 items failed" in msg, msg
    a, b = one(e, "a"), one(e, "b")
    assert {a["files"][0][0], b["files"][0][0]} == {"2025/01/same.jpg", "2025/01/same (1).jpg"}
    assert (tmp / a["files"][0][0]).read_bytes() == b"first" and a["status"] == "exact"
    assert one(e, "c")["files"] == a["files"], "identical file saved once"
    assert one(e, "s")["status"] == "size" and "compressed" in one(e, "s")["note"]
    assert (tmp / "2025/01/live (motion).mp4").read_bytes() == b"moving"
    assert (tmp / "2025/01/ed.jpg").read_bytes() == b"plain" and (tmp / "2025/01/ed (edited).jpg").read_bytes() == b"cropped"
    assert one(e, "v")["status"] == one(e, "w")["status"] == "exact" and RANGES == ["drop1"]
    assert one(e, "x")["files"][0][0] == "Unknown date/_con.jpg"
    assert one(e, "p")["files"][0][0] == "2025/01/_.._evil_name_.jpg"
    assert one(e, "m")["status"] == "failed" and one(e, "m")["note"].endswith("404")
    assert abs((tmp / a["files"][0][0]).stat().st_mtime * 1000 - JAN) < 2000
    assert not list((tmp / ".photos-backup/parts").iterdir())

    # nothing is downloaded twice; the failed one is retried
    FILES["m"], asked = b"missing", g.asked
    run(e, "downloading", e.download, engine.GROUPS)
    assert g.asked == asked + 1 and one(e, "m")["status"] == "exact"

    # missing files come back; silent damage is found by the disk check
    (tmp / a["files"][0][0]).unlink()
    run(e, "downloading", e.download, engine.GROUPS)
    assert (tmp / one(e, "a")["files"][0][0]).read_bytes() == b"first" and one(e, "a")["note"] == ""
    assert "intact" in run(e, "checking", e.check_disk)
    (tmp / "2025/01/live (motion).mp4").write_bytes(b"mOving")
    assert "1 saved items" in run(e, "checking", e.check_disk) and one(e, "l")["status"] == ""

    # later changes: one new, one deleted on Google, and the local file stays
    g.new, g.gone = [g.add("n", "new.jpg", b"new")], ["b"]
    run(e, "scanning", e.scan)
    assert one(e, "b")["trashed"] == 1 and (tmp / b["files"][0][0]).exists() and one(e, "n")["status"] == ""

    # an expired bookmark means a full rescan that keeps what was saved
    g.expired = True
    del g.items["q"]
    run(e, "scanning", e.scan)
    assert one(e, "a")["status"] == "exact" and one(e, "q")["trashed"] == 1 and one(e, "b")["trashed"] == 0

    s = e.state(engine.GROUPS)
    assert s["need_files"] == 2 and s["groups"]["unlimited"]["size_only"] == 1, s  # n and the damaged l
    json.dumps(s)
    e2 = new_engine(g, tmp)
    e2.email = "other@example.com"
    try:
        e2.start("scanning", e2.scan)
        raise AssertionError("mixed two accounts")
    except engine.Halt:
        pass
    e.db.close(), e2.db.close()


def test_limits(tmp):
    g = FakeGoogle()
    for n in range(40):
        g.add(f"k{n}", f"{n}.jpg", b"%d" % n)
    e = new_engine(g, tmp)
    run(e, "scanning", e.scan)
    real, usage = shutil.disk_usage, type(shutil.disk_usage(tmp))
    engine.shutil.disk_usage = lambda p: usage(100, 99, 1)
    assert "Not enough space" in run(e, "downloading", e.download, engine.GROUPS, expect_error=True)
    assert "almost full" in run(e, "downloading", e.download, engine.GROUPS, True, expect_error=True)
    engine.shutil.disk_usage = real

    ask = g.get_download_urls
    g.get_download_urls = lambda k: (e.stop.set() if g.asked == 10 else None, ask(k))[1]
    assert "Paused" in run(e, "downloading", e.download, engine.GROUPS)
    g.get_download_urls = ask
    left = e.needed(engine.GROUPS)[0]
    assert 0 < left < 40
    calls = []
    g.get_download_urls = lambda k: (calls.append(k), (_ for _ in ()).throw(http_error(429)) if len(calls) == 1 else None, ask(k))[2]
    run(e, "downloading", e.download, engine.GROUPS)
    assert e.needed(engine.GROUPS) == (0, 0) and len(list(tmp.glob("2025/01/*"))) == 40
    e.write("UPDATE items SET status=''")  # as if the app died before recording: files are recognised, not doubled
    run(e, "downloading", e.download, engine.GROUPS)
    assert len(list(tmp.glob("2025/01/*"))) == 40

    e.write("UPDATE items SET status=''")
    g.get_download_urls = lambda k: (_ for _ in ()).throw(requests.ConnectionError("https://private.link"))
    msg = run(e, "downloading", e.download, engine.GROUPS, expect_error=True)
    assert "Too many failures" in msg and "private" not in json.dumps(e.state(engine.GROUPS))
    g.get_download_urls = lambda k: (_ for _ in ()).throw(http_error(401))
    assert "Sign in again" in run(e, "downloading", e.download, engine.GROUPS, expect_error=True)
    e.db.close()


def test_clear(tmp):
    g = FakeGoogle()
    names = {}
    def add(key, data, **k):
        names[g.add(key, key + ".jpg", data, **k)["2"]["21"]["1"]] = key
    for n in range(60):
        add(f"k{n}", b"photo %d" % n)
    add("paid", b"uses quota, and is long", rec=(1, 9, 2))
    add("saver", b"tiny", listed=b"original", rec=(2, 0, 1))  # only size-checked
    add("nofile", b"never downloads")
    add("twin", b"has an edited copy")
    add("twincopy", b"has an edited copy", copy=True, edited=b"edit")
    add("album", b"album only", copy=True)
    add("shared", b"from a friend", origin=4)
    del FILES["nofile"], FILES["twincopye"]
    e = new_engine(g, tmp)
    run(e, "scanning", e.scan)
    assert "Nothing was deleted" in run(e, "deleting", e.clear, engine.GROUPS, expect_error=True)
    msg = run(e, "downloading", e.download, engine.GROUPS)
    assert "2 items failed" in msg and "read back" in msg, msg
    assert e.state(engine.GROUPS)["clear"] == {"unlimited": (60, sum(len(b"photo %d" % n) for n in range(60)), 63), "quota": (1, 23, 1)}

    # Google ignoring the request is noticed, and the trial isn't passed
    g.ignore = True
    assert "hasn't confirmed 5 of 5" in run(e, "deleting", e.clear, ["unlimited"], expect_error=True)
    assert len(g.binned) == 5 and e.meta("trial") != "passed"
    g.ignore, g.binned = False, []
    assert e.state(engine.GROUPS)["years"] == [(2025, 66, 64)], e.state(engine.GROUPS)["years"]
    assert "Trial worked: 5" in run(e, "deleting", e.clear, ["unlimited"]) and len(g.binned) == 5

    # a file damaged after the check, same size, is caught right before deleting
    victim = next(k for k in (f"k{n}" for n in range(60)) if not one(e, k)["trashed"])
    path = tmp / one(e, victim)["files"][0][0]
    path.write_bytes(b"X" * path.stat().st_size)
    g.binned = []
    assert "1 were kept" in run(e, "deleting", e.clear, ["unlimited"])
    gone = {names[k] for k in g.binned}
    assert len(gone) == 54 and victim not in gone and all(k[0] == "k" for k in gone), gone
    assert "Check saved files first" in run(e, "deleting", e.clear, engine.GROUPS, expect_error=True)
    run(e, "downloading", e.download, engine.GROUPS)
    g.binned = []
    run(e, "deleting", e.clear, engine.GROUPS)
    assert {names[k] for k in g.binned} == {victim, "paid"}  # never saver, nofile, twin, copies or shared
    assert len(list(tmp.glob("2025/01/k*"))) == 61, "local files are untouched"
    e.db.close()


def test_storage_only(tmp):
    """Only what uses the account's storage: downloaded alone, cleared alone, and copies sorted by their own record."""
    g = FakeGoogle()
    paid, free = (1, 9, 2), (2, 0, 2)
    for key, data, k in [("paid", b"paid", dict(rec=paid)), ("paidcopy", b"paid", dict(rec=paid, copy=True)),
                         ("freecopy", b"paid", dict(rec=free, copy=True)), ("album", b"album", dict(rec=paid, copy=True)),
                         ("free", b"free", dict(rec=free)), ("free2", b"free", dict(rec=free, copy=True))]:
        g.add(key, key + ".jpg", data, **k)
    e = new_engine(g, tmp)
    run(e, "scanning", e.scan)
    groups = e.state(["quota"])["groups"]
    assert (groups["quota"]["items"], groups["quota"]["bytes"], groups["unlimited"]["items"]) == (2, 9, 2), groups
    assert e.needed(["quota"]) == (2, 9)
    run(e, "downloading", e.download, ["quota"])
    saved = lambda folder: sorted(p.name for p in tmp.glob(folder + "/*"))
    assert saved(engine.ONE_FOLDER) == ["album.jpg", "paid.jpg"] and not (tmp / "2025").exists()
    g.new = [g.add("later", "paid.jpg", b"same name, other photo", rec=paid, taken=JAN + 90 * 86400_000)]
    run(e, "scanning", e.scan)
    run(e, "downloading", e.download, ["quota"])
    assert saved(engine.ONE_FOLDER) == ["album.jpg", "paid (1).jpg", "paid.jpg"], "nothing is replaced"
    e.write("UPDATE items SET trashed=1 WHERE key='later'")
    g.new, _ = [], g.items.pop("later")
    assert one(e, "freecopy")["status"] == "exact" and one(e, "free")["status"] == ""
    run(e, "deleting", e.clear, ["quota"])
    sha = lambda b: base64.urlsafe_b64encode(hashlib.sha1(b).digest()).decode().rstrip("=")
    assert g.binned == [sha(b"paid")], "never the unlimited photo or the copy-only one"

    # a folder from 1.2 is scanned again, without losing what was downloaded
    e.db.execute("ALTER TABLE items DROP COLUMN copy")
    e.db.execute("UPDATE items SET grp='copy' WHERE key='album'")
    e.db.commit(), e.db.close()
    e = new_engine(g, tmp)
    assert e.state(["quota"])["partial"]
    run(e, "scanning", e.scan)
    album = one(e, "album")
    assert (album["grp"], album["copy"], album["status"]) == ("quota", 1, "exact") and not e.state(["quota"])["partial"]
    e.db.close()


def test_window(tmp):
    app.HOME, app.SETTINGS, app.RUNNING = tmp, tmp / "settings.json", tmp / "running.json"
    e = engine.Engine(FakeGoogle())
    e.email = e.cred = ""
    a = app.App(e)
    s = ThreadingHTTPServer(("127.0.0.1", 0), app.handler(a))
    threading.Thread(target=s.serve_forever, daemon=True).start()

    def post(path, body, **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{s.server_port}{path}", json.dumps(body).encode(), headers)
        try:
            return json.loads(urllib.request.urlopen(req, timeout=10).read())
        except urllib.error.HTTPError as err:
            return err.code

    ok = {"X-Token": a.token}
    assert post("/state", {}) == 403 and post("/state", {}, **{"X-Token": "no"}) == 403
    assert post("/state", {}, Host="evil.example", **ok) == 403
    assert post("/state", {}, **ok)["phase"] == "idle"
    assert "full folder path" in post("/act", {"do": "folder", "folder": "photos"}, **ok)["error"]
    assert post("/act", {"do": "folder", "folder": str(tmp / "b")}, **ok) == {}
    assert "Sign in first" in post("/act", {"do": "scan"}, **ok)["error"]
    assert "Type DELETE" in post("/act", {"do": "clear", "groups": ["quota"]}, **ok)["error"]
    assert "oauth2_4" in post("/act", {"do": "signin", "cookie": "nope"}, **ok)["error"]
    assert app.App(engine.Engine(FakeGoogle())).engine.folder == tmp / "b", "folder is remembered"
    assert b"Photos Backup" in urllib.request.urlopen(f"http://127.0.0.1:{s.server_port}/").read()
    assert engine.dpapi(engine.dpapi(b"secret", True), False) == b"secret"


def test_extras(tmp):
    """Albums and descriptions, previews, the speed limit and the finished signal."""
    g = FakeGoogle()
    for n in range(7):
        g.add(f"k{n}", f"{n}.jpg", b"x" * (n + 1) * 50_000)
    copy = g.add("in album", "0.jpg", b"x" * 50_000, copy=True)
    copy["2"] |= {"1": {"1": "A"}}
    g.items["k0"][0]["2"]["3-1"] = b"Gran, \"90\""  # how the decoder names a field whose type changed
    g.items["k1"][0]["2"]["3"] = {}  # no description
    page = g.get_library_state
    g.get_library_state = lambda sync="": (r := page(sync), r["1"].update({"3": {"1": "A", "2": {"5": "=Goa; 2025"}}}))[0]
    e, ends = new_engine(g, tmp), []
    e.ended = lambda *a: ends.append(a)
    run(e, "scanning", e.scan)
    assert not (tmp / engine.ALBUMS).exists(), "nothing saved yet"
    e.limit = 2 * 2**20
    began = time.monotonic()
    run(e, "downloading", e.download, engine.GROUPS)  # 1.4 MB
    took = time.monotonic() - began
    assert 0.5 < took < 5, took
    table = lambda: list(csv.reader((tmp / engine.ALBUMS).open(encoding="utf-8-sig", newline="")))
    want = [["File", "Albums", "Description"], ["2025/01/0.jpg", "'=Goa; 2025", 'Gran, "90"']]
    assert table() == want, table()

    g.new = [g.add("p", "p.jpg", b"paid", rec=(1, 4, 2)), g.add("p2", "p2.jpg", b"paid 2", rec=(1, 6, 2))]
    run(e, "scanning", e.scan)
    g.new = []
    e.one_folder = False
    run(e, "downloading", e.download, ["quota"])
    assert (tmp / "2025/01/p.jpg").exists() and not (tmp / engine.ONE_FOLDER).exists(), "off: folders by month"
    ends[1:] = [ends[1]]

    # the preview is exactly what goes
    shown = [p["key"] for p in e.preview(["unlimited"], 0)]
    assert shown == ["k0", "k1", "k2", "k3", "k4"] and e.preview(["unlimited"], 5) == [] and len(e.preview(["quota"], 0)) == 2
    assert e.thumbnail("k0") == b"picture of k0" and e.thumbnail("someone else's") == b""
    run(e, "deleting", e.clear, ["unlimited"])
    assert set(g.binned) == {g.items[k][0]["2"]["21"]["1"] for k in shown}
    assert [p["key"] for p in e.preview(["unlimited"], 0)] == ["k5", "k6"]
    e.write("UPDATE items SET trashed=1 WHERE key='in album'")
    run(e, "scanning", e.scan)
    assert table() == want, "clearing keeps the album list"

    assert [(a[0], a[2]) for a in ends] == [("scanning", True), ("downloading", True), ("deleting", True), ("scanning", True)]
    run(e, "scanning", lambda: (e.stop.set(), e.nap(1)))
    assert len(ends) == 4, "no notification for a job the user paused"
    e.db.close()


def test_helper(tmp):
    """Only our own extension can hand over a sign-in, and only while signed out."""
    app.HOME, app.SETTINGS = tmp, tmp / "settings.json"
    e, got = engine.Engine(FakeGoogle()), []
    e.email = e.cred = ""
    a = app.App(e)
    app.sign_in, app.load_account = got.append, lambda: ("me@example.com", "x")
    s = app.HelperServer(("127.0.0.1", 0), app.helper_handler(a))
    threading.Thread(target=s.serve_forever, daemon=True).start()
    send = lambda **h: requests.post(f"http://127.0.0.1:{s.server_port}/signin", data="oauth2_4/fake", headers=h, timeout=10)
    for h in ({}, {"Origin": "https://evil.example"}, {"Origin": "chrome-extension://" + "a" * 32}, {"Origin": app.HELPER, "Host": "evil.example"}):
        assert send(**h).status_code == 403 and not got
    assert send(Origin=app.HELPER).json() == {} and got == ["oauth2_4/fake"] and e.email
    assert "already signed in" in send(Origin=app.HELPER).json()["error"] and len(got) == 1

    ext = Path(app.__file__).parent / "extension"
    manifest = json.loads((ext / "manifest.json").read_text("utf-8"))
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    assert app.HELPER == "chrome-extension://" + "".join(chr(97 + int(c, 16)) for c in digest)
    assert f"127.0.0.1:{app.HELPER_PORT}/" in (ext / "popup.js").read_text("utf-8")

    assert app.App(engine.Engine(FakeGoogle())).engine.one_folder, "on unless turned off"
    a.act({"do": "one_folder", "on": False})
    assert not e.one_folder and not app.App(engine.Engine(FakeGoogle())).engine.one_folder
    a.act({"do": "limit", "limit": 5})
    app.remember(folder="Z:/gone")
    assert e.limit == 5 * 2**20 and app.App(engine.Engine(FakeGoogle())).engine.limit == 5 * 2**20, "the limit is remembered"


def test_updates(tmp):
    exe, new = tmp / "PhotosBackup.exe", b"new version" * 1000
    release = {"tag_name": "v1.10.0", "assets": [{"name": updates.ASSET, "digest": "", "browser_download_url": ""}]}

    class GitHub(BaseHTTPRequestHandler):
        def do_GET(self):
            body = new if self.path.endswith(".exe") else json.dumps(release).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    s = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_port}/"
    updates.API, updates.FILES, updates.VERSION = base, base + "files/", "1.9.0"

    def find(tag, digest, url):
        exe.write_bytes(b"old")
        release["tag_name"], release["assets"][0]["digest"], release["assets"][0]["browser_download_url"] = tag, digest, url
        u = updates.Updates(exe)
        u.check()
        return u

    good, url = "sha256:" + hashlib.sha256(new).hexdigest(), base + "files/v1.10.0/PhotosBackup.exe"
    for tag in ("v1.9.0", "v1.8.9", "nightly"):
        assert "latest" in find(tag, good, url).state["text"]
    assert "correctly" in find("v1.10.0", "sha256:" + "0" * 64, url).state["text"]
    for digest, where in ((None, url), (good, base + "elsewhere/PhotosBackup.exe")):
        assert find("v1.10.0", digest, where).state.get("page"), "unproven files are never downloaded"
    assert not list(tmp.glob("*.new"))

    u = find("v1.10.0", good, url)
    assert u.state["ready"]
    u.new.write_bytes(b"tampered")
    try:
        u.install()
        raise AssertionError("a changed file was installed")
    except engine.Halt:
        assert exe.read_bytes() == b"old"
    u = find("v1.10.0", good, url)
    u.install()
    assert exe.read_bytes() == new and u.old.read_bytes() == b"old"
    u.tidy()
    assert not u.old.exists()


if __name__ == "__main__":
    for test in (test_backup, test_limits, test_clear, test_storage_only, test_window, test_updates, test_extras, test_helper):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            test(Path(d))
        print(test.__name__, "passed")
