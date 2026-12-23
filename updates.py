"""Finds a newer release on GitHub, downloads it, proves it by hash and swaps it in on restart."""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from engine import Halt

VERSION = "1.0.0"
ASSET = "PhotosBackup.exe"
API = "https://api.github.com/repos/D3MON999/Photos-Backup/releases/latest"
FILES = "https://github.com/D3MON999/Photos-Backup/releases/download/"
PAGE = "https://github.com/D3MON999/Photos-Backup/releases/latest"
MAX_BYTES = 200 * 2**20


def number(version: str) -> tuple:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version)
    return tuple(map(int, m.groups())) if m else ()


def ask(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "PhotosBackup"}), timeout=30)


class Updates:
    # shortcut: trusts GitHub's own hash for the file, add a signature if someone else can ever publish releases
    def __init__(self, exe=Path(sys.executable) if getattr(sys, "frozen", False) else None):
        self.exe, self.state, self.busy, self.sha = exe, {"text": ""}, threading.Lock(), ""
        if exe:
            self.new, self.old = exe.with_name(exe.name + ".new"), exe.with_name(exe.name + ".old")

    def start(self):
        threading.Thread(target=self.check, daemon=True).start()

    def check(self):
        if self.state.get("ready") or not self.busy.acquire(blocking=False):
            return
        try:
            self.state = {"text": "Checking for updates..."}
            self.state = self.find()
        except urllib.error.HTTPError as e:
            self.state = {"text": "No updates yet." if e.code == 404 else "Couldn't check for updates."}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.state = {"text": "Couldn't check for updates."}
        finally:
            self.busy.release()

    def find(self) -> dict:
        with ask(API) as r:
            release = json.loads(r.read(2**22))
        found = number(release["tag_name"])
        if found <= number(VERSION):
            return {"text": "You have the latest version."}
        name = ".".join(map(str, found))
        by_hand = {"text": f"Version {name} is out.", "page": True}
        file = next((a for a in release["assets"] if a["name"] == ASSET), None)
        sha = re.fullmatch(r"sha256:([0-9a-f]{64})", (file or {}).get("digest") or "")
        if not self.exe or not sha or not file["browser_download_url"].startswith(FILES):
            return by_hand
        self.state = {"text": f"Downloading version {name}..."}
        try:
            size, digest = 0, hashlib.sha256()
            with ask(file["browser_download_url"]) as r, open(self.new, "wb") as f:
                while part := r.read(2**20):
                    size += len(part)
                    if size > MAX_BYTES:
                        break
                    digest.update(part)
                    f.write(part)
            if digest.hexdigest() != sha[1]:
                self.new.unlink()
                return {"text": f"Version {name} didn't download correctly. Try again later."}
        except OSError:  # no connection, or the app sits in a folder it can't write to
            self.new.unlink(missing_ok=True)
            return by_hand
        self.sha = sha[1]
        return {"text": f"Version {name} is ready.", "ready": True}

    def install(self):
        try:
            if hashlib.sha256(self.new.read_bytes()).hexdigest() != self.sha:
                raise OSError
            os.replace(self.exe, self.old)  # Windows lets a running program be renamed, not overwritten
            try:
                os.replace(self.new, self.exe)
            except OSError:
                os.replace(self.old, self.exe)
                raise
        except OSError:
            self.state = {"text": "The update couldn't be installed.", "page": True}
            raise Halt("The update couldn't be installed. Your current version still works.") from None

    def restart(self):
        subprocess.Popen([self.exe, "--updated", *(a for a in sys.argv[1:] if a != "--updated")],
                         env=os.environ | {"PYINSTALLER_RESET_ENVIRONMENT": "1"})

    def tidy(self):
        for _ in range(30):  # the old version needs a moment to close
            try:
                self.old.unlink(missing_ok=True)
                return
            except OSError:
                time.sleep(1)
