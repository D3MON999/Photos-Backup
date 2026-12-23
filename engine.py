"""Google Photos backup engine: scan, download, verify, and move verified items to Google's trash.

clear() is the only thing here that changes the account, and it never deletes permanently.
"""
import base64
import collections
import csv
import ctypes
import ctypes.wintypes as wt
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import gpmc.api
import requests
from gpmc.db_update_parser import _get_items_list, _parse_media_item, parse_db_update

gpmc.api.RETRIES = 0  # its own retries can block for minutes and ignore Pause; call() retries instead

HOME = Path.home() / ".google-photos-backup"
CRED = HOME / "account.bin"
WORKERS = 4
PAUSE = 0.3  # shared by all workers: about 200 requests a minute
RESERVE = 500 * 2**20  # stop before the drive is completely full
GROUPS = ("quota", "unlimited", "shared", "unknown")
SAVED = "('exact','size','check')"
MAIN = ("quota", "unlimited", "unknown")  # shared items are never deleted
TRIAL = 5  # the first delete only moves this many, until Google confirms it worked
BATCH = 50
ALBUMS = "Albums and descriptions.csv"
ONE_FOLDER = "Uses my storage"


class Halt(Exception):
    """Stops the whole run; the message is shown to the user."""


class Paused(Exception):
    pass


# ---------- account ----------
class Blob(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def dpapi(data: bytes, encrypt: bool) -> bytes:
    """Encrypt/decrypt so that only this Windows user can read it."""
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    src = Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    dst = Blob()
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(ctypes.cast(dst.data, ctypes.c_void_p))


def sign_in(cookie: str) -> str:
    """Swap the one-time oauth_token cookie for a lasting sign-in and store it encrypted."""
    cookie = cookie.strip().strip('"').removeprefix("oauth_token=")
    if not re.fullmatch(r"oauth2_4/\S{10,8000}", cookie):
        raise Halt("That isn't the oauth_token value. It starts with oauth2_4/")
    photos, play = "24bb24c05e47e0aefa68a58a766179d9b613a600", "38918a453d07199354f8b19af05ec6562ced5788"
    common = {"androidId": secrets.token_hex(8), "device_country": "us", "operatorCountry": "us",
              "google_play_services_version": "240913000", "source": "android"}
    try:
        r = requests.post("https://android.clients.google.com/auth", timeout=30, allow_redirects=False,
                          headers={"User-Agent": "GoogleAuth/1.4", "Accept-Encoding": "identity"},
                          data=common | {"accountType": "HOSTED_OR_GOOGLE", "Email": "oauth-token@example.com",
                                         "has_permission": "1", "add_account": "1", "ACCESS_TOKEN": "1",
                                         "Token": cookie, "service": "ac2dm", "lang": "en", "sdk_version": "17",
                                         "client_sig": play, "callerSig": play, "droidguard_results": "dummy123"})
    except requests.RequestException:
        raise Halt("Couldn't reach Google. Check your internet and try again.") from None
    reply = dict(line.split("=", 1) for line in r.text.splitlines() if "=" in line)
    if "Token" not in reply or "Email" not in reply:
        raise Halt("Google refused that value. They only work once, so sign in again and copy a new one.")
    cred = urlencode(common | {
        "app": "com.google.android.apps.photos", "callerPkg": "com.google.android.apps.photos",
        "callerSig": photos, "client_sig": photos, "Email": reply["Email"], "lang": "en_US",
        "oauth2_foreground": "1", "sdk_version": "33", "Token": reply["Token"],
        "service": "oauth2:openid https://www.googleapis.com/auth/mobileapps.native https://www.googleapis.com/auth/photos.native"})
    HOME.mkdir(exist_ok=True)
    CRED.write_bytes(dpapi(cred.encode(), True))
    return reply["Email"]


def load_account() -> tuple[str, str]:
    """(email, credential), or two empty strings when signed out."""
    try:
        cred = dpapi(CRED.read_bytes(), False).decode()
        return dict(parse_qsl(cred))["Email"], cred
    except (OSError, KeyError, ValueError):
        return "", ""


# ---------- reading Google's replies ----------
def dig(node, *path):
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node


def classify(raw: dict, item) -> str:
    """By Google's own storage record: 1 and the bytes charged, or 2 and 0. Anything else is 'unknown', never guessed."""
    flag, charged = dig(raw, "2", "35", "1"), dig(raw, "2", "35", "2")
    if item.origin != "self":
        return "shared"
    if flag is None or (flag == 1) != bool(charged):
        return "unknown"
    return "quota" if flag == 1 else "unlimited"


def text(value) -> str:
    """Google's empty fields decode as {}, not as empty text."""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value if isinstance(value, str) else ""


def to_row(raw: dict, scan_id: int) -> dict:
    item = _parse_media_item(raw)
    try:
        digest = base64.urlsafe_b64decode(item.dedup_key + "=" * (-len(item.dedup_key) % 4))
    except ValueError:
        digest = b""
    sha = digest.hex() if len(digest) == 20 else None
    live, edited = int(item.is_micro_video), int(item.is_edited)
    return {"key": item.media_key, "name": item.file_name, "sha": sha, "size": item.size_bytes, "kind": item.type,
            "taken": item.utc_timestamp, "tz": item.timezone_offset or 0, "grp": classify(raw, item), "copy": int(not item.is_canonical),
            "saver": int(not item.is_original_quality), "live": live, "edited": edited,
            "trashed": int(bool(item.trash_timestamp)), "seen": scan_id, "album": item.collection_id,
            # the decoder names a field "3-1" when its type differs from the first item's
            "caption": next(filter(None, (text(v) for k, v in raw["2"].items() if k.split("-")[0] == "3")), ""),
            # same bytes and same companion files = needs downloading only once
            "same": f"{sha}:{live}{edited}" if sha else item.media_key}


def good_link(value) -> str | None:
    text = value.decode("utf-8", "ignore") if isinstance(value, bytes) else value
    if not isinstance(text, str):
        return None
    url = urlsplit(text)
    return text if url.scheme == "https" and (url.hostname or "").endswith(".googleusercontent.com") else None


def pick_links(reply: dict, row) -> tuple[str | None, list[tuple[str, str]]]:
    """(original file, [(suffix, companion link)]). Paths checked against a real account."""
    node = dig(reply, "1", "5")
    shown, original = good_link(dig(node, "2", "5")), good_link(dig(node, "2", "6"))
    extras = []
    if row["live"] and (motion := good_link(dig(node, "5", "2", "5"))):
        extras.append((" (motion).mp4", motion))
    if row["edited"] and original and shown:
        extras.append((" (edited)", shown))
    return original or shown or good_link(dig(node, "3", "5")), extras


# ---------- files ----------
def safe_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ") or "unnamed"
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, dot, ext = name, "", ""
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)", stem.split(".")[0].strip()):
        stem = "_" + stem
    return stem[:120].rstrip(". ") + dot + ext


def month_folder(row) -> str:
    tz = row["tz"] if abs(row["tz"]) <= 15 * 3600_000 else 0
    try:
        when = datetime(1970, 1, 1) + timedelta(milliseconds=row["taken"] + tz)
    except OverflowError:
        return "Unknown date"
    return f"{when:%Y/%m}" if row["taken"] and 1900 <= when.year <= 2100 else "Unknown date"


def sha1_file(path: Path, stop: threading.Event | None = None) -> str:
    sha = hashlib.sha1()
    with path.open("rb") as f:
        while chunk := f.read(2**20):
            if stop and stop.is_set():
                raise Paused
            sha.update(chunk)
    return sha.hexdigest()


def place(part: Path, folder: Path, relative: str, digest: str, taken: int) -> str:
    """Move a finished download to its name without ever replacing a different file."""
    target = folder / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    size, n = part.stat().st_size, 0
    while True:
        spot = target.with_name(f"{target.stem} ({n}){target.suffix}") if n else target
        try:
            part.rename(spot)  # on Windows this fails if the name is taken
            break
        except FileExistsError:
            if spot.is_file() and spot.stat().st_size == size and sha1_file(spot) == digest:
                part.unlink()  # already saved, for example just before a crash
                break
            n += 1
    try:
        os.utime(spot, (taken / 1000, taken / 1000))
    except (OSError, ValueError, OverflowError):
        pass  # some drives can't store old dates; the file itself is fine
    return spot.relative_to(folder).as_posix()


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS items (
    key TEXT PRIMARY KEY, name TEXT, sha TEXT, size INTEGER, kind INTEGER, taken INTEGER, tz INTEGER, grp TEXT,
    saver INTEGER, live INTEGER, edited INTEGER, trashed INTEGER, seen INTEGER, same TEXT,
    status TEXT DEFAULT '', note TEXT DEFAULT '', files TEXT DEFAULT '[]', copy INTEGER DEFAULT 0,
    album TEXT DEFAULT '', caption TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS albums (key TEXT PRIMARY KEY, title TEXT);
CREATE INDEX IF NOT EXISTS by_same ON items (same, status);
CREATE INDEX IF NOT EXISTS by_sha ON items (sha);
"""


class Engine:
    def __init__(self, make_api=gpmc.api.Api):
        self.make_api, self.api, self.db, self.folder = make_api, None, None, None
        self.lock = threading.RLock()  # guards db
        self.gate = threading.Lock()  # one shared pace, and one shared wait, for all workers
        self.stop = threading.Event()
        self.phase, self.message, self.error = "idle", "", ""
        self.done = self.total = 0
        self.received = 0
        self.taking = None  # local time (ms) of the photo being saved, for "Now saving August 2024"
        self.speed_log = collections.deque(maxlen=20)
        self.limit, self.pace, self.free_at = 0, threading.Lock(), 0.0  # bytes a second, 0 = no limit
        self.one_folder, self.together = True, False  # the setting, and whether this download follows it
        self.ended = lambda phase, seconds, ok, text: None  # the app shows a notification
        self.viewer, self.viewing = None, threading.Lock()
        self.email, self.cred = load_account()
        self._summary = (0.0, None)  # (good until, data)
        self._need = (0.0, None, (0, 0))

    # ----- storage -----
    def open_folder(self, folder: str):
        path = Path(folder.strip().strip('"'))
        if not path.is_absolute() or not path.anchor or not Path(path.anchor).exists():
            raise Halt("Pick a full folder path on a connected drive, such as D:\\Google Photos")
        try:
            (path / ".photos-backup" / "parts").mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(path / ".photos-backup" / "library.db", check_same_thread=False, timeout=30)
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            have = {r["name"] for r in db.execute("PRAGMA table_info(items)")}
            missing = {"copy": "INTEGER DEFAULT 0", "album": "TEXT DEFAULT ''", "caption": "TEXT DEFAULT ''"}.items()
            if missing := [f"{name} {kind}" for name, kind in missing if name not in have]:
                with db:  # made by an older version: scan again to fill these in, keeping what is downloaded
                    for column in missing:
                        db.execute(f"ALTER TABLE items ADD COLUMN {column}")
                    db.execute("UPDATE meta SET v='' WHERE k IN ('sync','resume')")
        except (OSError, sqlite3.Error) as e:
            raise Halt(f"Can't use that folder: {e}") from None
        with self.lock:
            if self.db:
                self.db.close()
            self.db, self.folder = db, path
        self._summary, self._need = (0.0, None), (0.0, None, (0, 0))

    def meta(self, key, value=None):
        with self.lock, self.db:
            if value is not None:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))
                return value
            row = self.db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
            return row[0] if row else ""

    def query(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def write(self, sql, *args):
        with self.lock, self.db:
            self.db.execute(sql, args)

    # ----- talking to Google -----
    def nap(self, seconds):
        if self.stop.wait(seconds):
            raise Paused

    def call(self, fn, *args):
        waits, limited = [3, 10, 30], 0
        while True:
            with self.gate:
                self.nap(PAUSE)
            try:
                return fn(*args)
            except RuntimeError:
                raise Halt("Google no longer accepts this sign-in. Sign in again.") from None
            except requests.HTTPError as e:
                code = e.response.status_code
                if code == 401 or (code < 500 and code != 429 and "/auth" in (e.response.url or "")):
                    raise Halt("Google no longer accepts this sign-in. Sign in again.") from None
                if code == 429:
                    limited += 1
                    if limited > 10:
                        raise Halt("Google keeps asking us to slow down. Try again in a few hours.") from None
                    self.message = "Google asked us to slow down. Waiting a minute..."
                    with self.gate:
                        self.nap(60)
                    self.message = ""
                    continue
                if code < 500 or not waits:
                    raise
            except (requests.ConnectionError, requests.Timeout):
                if not waits:
                    raise
            self.nap(waits.pop(0))

    # ----- jobs -----
    def start(self, phase, job, *args):
        if self.phase != "idle":
            raise Halt("Something is already running.")
        if not self.db:
            raise Halt("Choose a backup folder first.")
        if phase != "checking":
            if not self.cred:
                raise Halt("Sign in first.")
            owner = self.meta("email") or self.meta("email", self.email)
            if owner != self.email:
                raise Halt("This folder holds a different account's backup. Choose another folder.")
            self.api = self.make_api(self.cred)
        self.stop.clear()
        self.phase, self.message, self.error = phase, "", ""
        self.done = self.total = self.received = 0
        self.speed_log.clear()
        threading.Thread(target=self._run, args=(job, *args), daemon=True).start()

    def _run(self, job, *args):
        # keep the PC awake while this thread works (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        phase, began, paused = self.phase, time.monotonic(), False
        try:
            self.message = job(*args)
        except Paused:
            self.message, paused = "Paused. Everything so far is saved.", True
        except Halt as e:
            self.error = str(e)
        except (requests.RequestException, OSError, sqlite3.Error) as e:
            self.error = f"Stopped: {self.explain(e)}. Everything so far is saved."
        except Exception as e:  # a bug must show up in the window, not vanish with the thread
            self.error = f"Unexpected problem ({type(e).__name__}). Everything so far is saved."
        finally:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            self._summary, self._need = (0.0, None), (0.0, None, (0, 0))
            self.phase = "idle"
        if not paused:
            self.ended(phase, time.monotonic() - began, not self.error, self.error or self.message)

    @staticmethod
    def explain(e) -> str:
        """Plain reason, without the private links that request errors contain."""
        if isinstance(e, requests.HTTPError):
            return f"Google answered with error {e.response.status_code}"
        if isinstance(e, requests.RequestException):
            return "connection problem"
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            return "the drive is full"
        return f"drive problem ({e.strerror or type(e).__name__})" if isinstance(e, OSError) else f"database problem ({e})"

    # ----- scan -----
    def save_page(self, reply, scan_id, metas=()):
        rows, unreadable = [], 0
        for raw in _get_items_list(reply, "2"):
            try:
                rows.append(to_row(raw, scan_id))
            except Exception:
                unreadable += 1
        with self.lock, self.db:
            for row in rows:
                cols = list(row)
                self.db.execute(
                    f"INSERT INTO items ({','.join(cols)}) VALUES ({','.join(':' + c for c in cols)}) "
                    f"ON CONFLICT(key) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols[1:])}, "
                    "status=CASE WHEN items.same IS excluded.same THEN items.status ELSE '' END", row)
            self.db.executemany("INSERT OR REPLACE INTO albums VALUES (?, ?)",
                                [(a["1"], text(dig(a, "2", "5")) or "Untitled album") for a in _get_items_list(reply, "3") if isinstance(a.get("1"), str)])
            for k, v in metas:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, str(v)))
            if unreadable:
                self.db.execute("INSERT INTO meta VALUES ('unreadable', ?) ON CONFLICT(k) DO UPDATE SET v=v+excluded.v", (unreadable,))
        self.done += len(rows)
        return parse_db_update(reply)

    def scan(self):
        try:
            return (self._changes() if self.meta("sync") else self._full_scan()) + self.save_albums()
        except requests.HTTPError as e:
            if e.response.status_code != 400:
                raise
        self.meta("sync", "")  # Google forgot our bookmark: start over, keeping what is downloaded
        self.meta("resume", "")
        self.done = 0
        return self._full_scan() + self.save_albums()

    def save_albums(self) -> str:
        """One row per saved photo that has an album or description. Trashed items stay listed: clearing must not lose their albums."""
        found = {}
        for r in self.query("SELECT files, caption, title FROM items LEFT JOIN albums ON albums.key=items.album "
                            f"WHERE status IN {SAVED} AND (title IS NOT NULL OR caption<>'') ORDER BY taken"):
            titles, captions = found.setdefault(json.loads(r["files"])[0][0], ({}, {}))
            titles |= {r["title"]: 1} if r["title"] else {}
            captions |= {r["caption"]: 1} if r["caption"] else {}
        if not found:
            return ""
        # a leading quote stops Excel from running an album title as a formula
        plain = lambda words: "; ".join("'" + w if w[0] in "=+-@\t\r" else w for w in words)
        temp = self.folder / ".photos-backup" / "albums.tmp"
        try:
            with temp.open("w", encoding="utf-8-sig", newline="") as f:
                out = csv.writer(f)
                out.writerow(["File", "Albums", "Description"])
                out.writerows([path, plain(t), plain(c)] for path, (t, c) in found.items())
            os.replace(temp, self.folder / ALBUMS)
        except PermissionError:
            return f" The album list wasn't updated because {ALBUMS} is open. Close it and check for new photos."
        return ""

    def _full_scan(self):
        resume, scan_id = self.meta("resume"), int(self.meta("scan_id") or 0)
        if not resume:
            scan_id += 1
            self.meta("unreadable", 0)
            reply = self.call(self.api.get_library_state)
            sync, resume = parse_db_update(reply)[:2]
            self.save_page(reply, scan_id, [("scan_id", scan_id), ("next_sync", sync), ("resume", resume)])
        else:
            self.done = self.query("SELECT count(*) FROM items WHERE seen=?", scan_id)[0][0]
        while resume:
            reply = self.call(self.api.get_library_page_init, resume)
            resume = parse_db_update(reply)[1]
            self.save_page(reply, scan_id, [("resume", resume)])
        with self.lock, self.db:
            self.db.execute("UPDATE items SET trashed=1 WHERE seen<>?", (scan_id,))
        self.meta("sync", self.meta("next_sync"))
        self.meta("scanned", int(time.time()))
        return "Scan finished."

    def _changes(self):
        scan_id = int(self.meta("scan_id") or 0)
        for _ in range(20):
            sync = self.meta("sync")
            reply = first = self.call(self.api.get_library_state, sync)
            next_sync = parse_db_update(first)[0]
            while True:
                _, resume, _, deleted = self.save_page(reply, scan_id)
                with self.lock, self.db:
                    self.db.executemany("UPDATE items SET trashed=1 WHERE key=?", [(k,) for k in deleted])
                if not resume:
                    break
                reply = self.call(self.api.get_library_page, resume, sync)
            self.meta("sync", next_sync or sync)
            if dig(first, "1", "7") != 2 or next_sync in ("", sync):
                break
        self.meta("scanned", int(time.time()))
        return "Library is up to date."

    # ----- download -----
    def wanted(self, groups) -> str:
        """SQL condition; groups are checked against a fixed list, so this is safe to inline."""
        chosen = ",".join(f"'{g}'" for g in GROUPS if g in groups) or "''"
        return f"trashed=0 AND status NOT IN {SAVED} AND grp IN ({chosen})"

    def forget_missing(self):
        """Files deleted or cut short on disk go back in the queue."""
        for row in self.query(f"SELECT key, files FROM items WHERE status IN {SAVED}"):
            if self.stop.is_set():
                raise Paused
            for path, _, size in json.loads(row["files"]):
                try:
                    ok = (self.folder / path).stat().st_size == size
                except FileNotFoundError:
                    ok = False
                if not ok:
                    self.write("UPDATE items SET status='', note='missing from the backup folder' WHERE key=?", row["key"])
                    break

    def share_results(self):
        self.write("UPDATE items SET (status, note, files) = (SELECT 'exact', '', d.files FROM items d WHERE d.same=items.same AND d.status='exact') "
                   f"WHERE status NOT IN {SAVED} AND EXISTS (SELECT 1 FROM items d WHERE d.same=items.same AND d.status='exact')")

    def needed(self, groups) -> tuple[int, int]:
        """(files, bytes) still to download, counting identical files once."""
        return tuple(self.query(f"SELECT count(*), coalesce(sum(s),0) FROM (SELECT max(size) s FROM items WHERE {self.wanted(groups)} GROUP BY same)")[0])

    def download(self, groups, force=False):
        self.message = "Checking files already saved..."
        self.together = self.one_folder and set(groups) == {"quota"}
        if not self.folder.is_dir():
            raise Halt("The backup folder isn't available. Is the drive connected?")
        self.meta("verified", "")
        self.forget_missing()
        self.share_results()
        for old in (self.folder / ".photos-backup" / "parts").glob("*.part"):
            old.unlink()
        self.total, size = self.needed(groups)
        free = shutil.disk_usage(self.folder).free
        if size + RESERVE > free and not force:
            raise Halt(f"Not enough space: {size / 2**30:.1f} GB needed, {free / 2**30:.1f} GB free.")
        self.message = ""
        jobs, when = collections.OrderedDict(), {}
        for r in self.query(f"SELECT key, same, taken + tz AS local FROM items WHERE {self.wanted(groups)} "
                            "ORDER BY saver, copy OR grp='shared', taken"):
            jobs.setdefault(r["same"], []).append(r["key"])
            when.setdefault(r["same"], r["local"])
        queue, take, halted = iter(jobs.items()), threading.Lock(), []
        self.bad_streak = 0

        def worker():
            while not self.stop.is_set():
                with take:
                    same, keys = next(queue, (None, None))
                if keys is None:
                    return
                self.taking = when[same]
                try:
                    self.save_one(keys)
                except Paused:
                    return
                except BaseException as e:
                    halted.append(e)
                    self.stop.set()
                    return
                self.done += 1

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(WORKERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if halted:
            raise halted[0]
        if self.stop.is_set():
            raise Paused
        self.share_results()  # the same file in a group that wasn't ticked is saved too
        albums = self.save_albums()
        failed = self.query("SELECT count(*) FROM items WHERE status='failed' AND trashed=0")[0][0]
        self.phase, self.done = "checking", 0
        checked = self.check_disk()
        return (f"{failed} items failed. Press Download to retry them. " if failed else "Every selected item is downloaded. ") + checked + albums

    def throttle(self, size):
        """Spreads all workers' downloads so that together they stay under the limit."""
        if self.limit:
            with self.pace:
                now = time.monotonic()
                self.free_at = max(self.free_at, now) + size / self.limit
                wait = self.free_at - now
            Engine.nap(self, wait)

    def fetch(self, url, part: Path) -> tuple[str, int]:
        """Download to part, continuing after a dropped connection when Google allows it."""
        sha, size, waits = hashlib.sha1(), 0, [2, 10, 30]
        with part.open("wb") as f:
            while True:
                try:
                    with requests.get(url, stream=True, timeout=60, headers={"Accept-Encoding": "identity"} |
                                      ({"Range": f"bytes={size}-"} if size else {})) as r:
                        r.raise_for_status()
                        if size and not (r.status_code == 206 and r.headers.get("Content-Range", "").startswith(f"bytes {size}-")):
                            f.seek(0)
                            f.truncate()
                            sha, size = hashlib.sha1(), 0
                        length = r.headers.get("Content-Length")
                        expect = size + int(length) if length else None
                        for chunk in r.iter_content(2**18):
                            if self.stop.is_set():
                                raise Paused
                            f.write(chunk)
                            sha.update(chunk)
                            size += len(chunk)
                            self.received += len(chunk)
                            self.throttle(len(chunk))
                        if expect is not None and size != expect:
                            raise requests.ConnectionError("cut short")
                        return sha.hexdigest(), size
                except requests.RequestException as e:
                    code = e.response.status_code if e.response is not None else 0
                    if not waits or (400 <= code < 500 and code != 429):
                        raise
                    self.nap(60 if code == 429 else waits[0])
                    waits.pop(0)

    def save_one(self, keys):
        """Save one distinct file. keys are items Google lists as identical; the best copy wins."""
        parts = self.folder / ".photos-backup" / "parts"
        best, note = None, "no download link"
        try:
            for key in keys:
                row = self.query("SELECT * FROM items WHERE key=?", key)[0]
                if best and row["size"] == best["size"]:
                    continue
                if shutil.disk_usage(self.folder).free < row["size"] + RESERVE:
                    raise Halt("The drive is almost full. Free some space, then press Download to continue.")
                got = {"row": row, "parts": []}
                try:
                    main, extras = pick_links(self.call(self.api.get_download_urls, key), row)
                    if not main:
                        continue
                    if len(extras) < row["live"] + row["edited"]:
                        got["note"] = "a companion file (motion clip or edited version) had no link"
                    for suffix, url in [("", main), *extras]:
                        part = parts / f"{secrets.token_hex(8)}.part"
                        got["parts"].append((suffix, part))
                        digest, size = self.fetch(url, part)
                        got["parts"][-1] = (suffix, part, digest, size)
                except requests.RequestException as e:
                    note = self.explain(e)
                    self.drop(got)
                    continue
                except BaseException:
                    self.drop(got)
                    raise
                _, _, digest, size = got["parts"][0]
                got |= {"size": size, "status": "exact" if digest == row["sha"] else "size" if size == row["size"] else "check"}
                rank = ("check", "size", "exact").index
                if best and rank(got["status"]) <= rank(best["status"]):
                    self.drop(got)
                    continue
                self.drop(best)
                best = got
                if got["status"] == "exact":
                    break
            if not best:
                self.bad_streak += 1
                self.finish(keys, "failed", note, [])
                if self.bad_streak >= 12:
                    raise Halt("Too many failures in a row. Check your internet, then press Download to continue.")
                return
            self.bad_streak = 0
            row = best["row"]
            name = Path(safe_name(row["name"]))
            files = []
            for suffix, part, digest, size in best["parts"]:
                final = f"{name.stem}{suffix}" + ("" if suffix.endswith(".mp4") else name.suffix)
                files.append([place(part, self.folder, f"{ONE_FOLDER if self.together else month_folder(row)}/{final}", digest, row["taken"]), digest, size])
            why = {"exact": "", "check": "size and hash both differ from Google's record",
                   "size": "Google kept only a compressed copy" if row["saver"] else "hash differs from Google's record"}[best["status"]]
            self.finish(keys, best["status"], "; ".join(filter(None, [why, best.get("note")])), files)
        except BaseException:
            self.drop(best)
            raise

    @staticmethod
    def drop(got):
        for entry in (got or {}).get("parts", []):
            entry[1].unlink(missing_ok=True)

    def finish(self, keys, status, note, files):
        with self.lock, self.db:
            self.db.executemany("UPDATE items SET status=?, note=?, files=? WHERE key=?",
                                [(status, note, json.dumps(files), k) for k in keys])

    # ----- re-check files on disk -----
    def check_disk(self):
        if not self.folder.is_dir():
            raise Halt("The backup folder isn't available. Is the drive connected?")
        rows = self.query(f"SELECT DISTINCT files FROM items WHERE status IN {SAVED}")
        self.total, damaged = len(rows), 0
        for row in rows:
            for path, digest, _ in json.loads(row["files"]):
                try:
                    ok = sha1_file(self.folder / path, self.stop) == digest
                except FileNotFoundError:
                    ok = False
                if not ok:
                    damaged += 1
                    self.write("UPDATE items SET status='', note='missing or changed on disk' WHERE files=?", row["files"])
                    break
            self.done += 1
        self.meta("verified", "" if damaged else int(time.time()))
        return (f"{damaged} saved items are missing or changed. Press Download to get them again." if damaged
                else "All saved files were read back from the drive and are intact.")

    # ----- move verified items to Google's trash -----
    def deletable(self, groups) -> str:
        """SQL condition: proven identical to Google's original, and so is every other version with the same hash."""
        chosen = ",".join(f"'{g}'" for g in MAIN if g in groups) or "''"
        return (f"trashed=0 AND copy=0 AND grp IN ({chosen}) AND status='exact' AND note='' AND sha IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM items d WHERE d.sha=items.sha AND d.trashed=0 AND (d.status<>'exact' OR d.note<>''))")

    def clearing(self, groups) -> str:
        """What clear() moves next, in its order. Shared with the preview, so it shows what really goes."""
        first = f"kind, size, key LIMIT {TRIAL}" if self.meta("trial") != "passed" else "taken, key"
        return f"FROM items WHERE {self.deletable(groups)} ORDER BY {first}"

    def preview(self, groups, start) -> list[dict]:
        return [dict(r) for r in self.query(f"SELECT * FROM (SELECT key, name, kind, size, taken + tz AS taken {self.clearing(groups)}) LIMIT 24 OFFSET ?", start)]

    def thumbnail(self, key) -> bytes:
        if not self.db or not self.query("SELECT 1 FROM items WHERE key=?", key):
            return b""
        with self.viewing:  # one at a time, so previews never look like a flood of requests
            if not self.viewer or self.viewer[0] != self.cred:
                self.viewer = self.cred, self.make_api(self.cred)
            time.sleep(PAUSE / 3)
            try:
                return self.viewer[1].get_thumbnail(key, 240, 240, crop=True)
            except (requests.RequestException, RuntimeError):
                return b""

    def on_disk(self, row) -> bool:
        files = json.loads(row["files"])
        try:
            return bool(files) and files[0][1] == row["sha"] and all(sha1_file(self.folder / p, self.stop) == h for p, h, _ in files)
        except FileNotFoundError:
            return False

    def clear(self, groups):
        if not self.meta("verified"):
            raise Halt("Check saved files first. Nothing was deleted.")
        if self.meta("resume") or not self.meta("sync"):
            raise Halt("Finish the scan first. Nothing was deleted.")
        self.message = "Getting the latest changes from Google..."
        self.scan()
        trial = self.meta("trial") != "passed"
        rows = self.query(f"SELECT key, sha, files {self.clearing(groups)}")
        self.done, self.total, self.message = 0, len(rows), ""
        sent, skipped = set(), 0
        for start in range(0, len(rows), BATCH):
            batch = []
            for row in rows[start:start + BATCH]:
                if self.on_disk(row):  # read again right before deleting, not trusted from earlier
                    batch.append(row["sha"])
                else:
                    skipped += 1
                    self.meta("verified", "")
                    self.write("UPDATE items SET status='', note='missing or changed on disk' WHERE key=?", row["key"])
            if self.stop.is_set():
                raise Paused
            if batch:
                keys = [base64.urlsafe_b64encode(bytes.fromhex(sha)).decode().rstrip("=") for sha in batch]
                self.call(self.api.move_remote_media_to_trash, keys)
                sent.update(batch)
            self.done = min(start + BATCH, len(rows))
        self.message = "Waiting for Google to confirm..."
        left, total = sent, self.done
        for wait in (2, 5, 10, 20, 30):
            if not left:
                break
            self.nap(wait)
            self.scan()
            self.done = total
            left = sent & {r["sha"] for r in self.query("SELECT sha FROM items WHERE trashed=0 AND copy=0 AND grp<>'shared'")}
        kept = f" {skipped} were kept because their saved file is missing or changed." if skipped else ""
        if left:
            raise Halt(f"Google hasn't confirmed {len(left)} of {len(sent)} items. Look in the Google Photos trash before trying again.{kept}")
        if sent and trial:
            self.meta("trial", "passed")
            return f"Trial worked: {len(sent)} items are in Google's trash. Look at them there, then delete the rest.{kept}"
        return f"{len(sent)} items are in Google's trash. Google deletes them for good after 30 days.{kept}"

    # ----- for the window -----
    def summary(self):
        until, data = self._summary
        began = time.monotonic()
        if began > until or data is None:
            groups = {r["grp"]: dict(r) for r in self.query(
                # every file once, however many times Google lists it
                "SELECT grp, count(*) items, sum(size) bytes, sum(status='exact') exact, sum(status='size') size_only, "
                "sum(status='check') to_check, sum(status='failed') failed "
                "FROM (SELECT grp, max(size) size, max(status) status FROM items WHERE trashed=0 GROUP BY grp, same) GROUP BY grp")}
            clear = {g: (*self.query(f"SELECT count(*), coalesce(sum(size),0) FROM items WHERE {self.deletable([g])}")[0],
                         self.query("SELECT count(*) FROM items WHERE trashed=0 AND copy=0 AND grp=?", g)[0][0])
                     for g in groups if g in MAIN}
            years = [tuple(r) for r in self.query(
                f"SELECT CAST(strftime('%Y', (taken + tz) / 1000, 'unixepoch') AS INTEGER) y, count(DISTINCT same), count(DISTINCT CASE WHEN status IN {SAVED} THEN same END) FROM items "
                f"WHERE trashed=0 AND grp IN {MAIN} AND taken IS NOT NULL GROUP BY y HAVING y IS NOT NULL ORDER BY y")]
            problems = [dict(r) for r in self.query(
                "SELECT name, status, note, files FROM items WHERE trashed=0 AND note<>'' ORDER BY status='size', status LIMIT 300")]
            data = {"groups": groups, "clear": clear, "years": years, "verified": bool(self.meta("verified")),
                    "trial": self.meta("trial") != "passed", "trial_size": TRIAL, "problems": problems, "scanned": self.meta("scanned"),
                    "albums": ALBUMS if (self.folder / ALBUMS).exists() else "", "partial": not self.meta("sync"), "unreadable": int(self.meta("unreadable") or 0)}
            now = time.monotonic()
            self._summary = (now + max(4, 20 * (now - began)), data)  # big libraries refresh less often
        return data

    def need(self, groups):
        until, known, result = self._need
        began = time.monotonic()
        if began > until or known != groups:
            result = self.needed(groups)
            now = time.monotonic()
            self._need = (now + max(2, 20 * (now - began)), groups, result)
        return result

    def state(self, groups):
        now = time.monotonic()
        if self.phase == "downloading" and (not self.speed_log or now - self.speed_log[-1][0] >= 1):
            self.speed_log.append((now, self.received))
        speed = 0
        if len(self.speed_log) > 1:
            (t0, b0), (t1, b1) = self.speed_log[0], self.speed_log[-1]
            speed = (b1 - b0) / (t1 - t0)
        out = {"email": self.email, "folder": str(self.folder or ""), "phase": self.phase, "message": self.message,
               "error": self.error, "done": self.done, "total": self.total, "speed": speed, "limit": self.limit, "one_folder": self.one_folder, "taking": self.taking,
               "stopping": self.stop.is_set() and self.phase != "idle"}
        if self.db:
            files, size = self.need(groups)
            try:
                free = shutil.disk_usage(self.folder).free
            except OSError:
                free = None
            out |= self.summary() | {"need_files": files, "need_bytes": size, "free": free, "reserve": RESERVE}
        return out
