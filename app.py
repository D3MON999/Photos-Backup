"""Window for the backup engine: a local-only web page shown in an Edge app window."""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import winreg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import updates
from engine import CRED, GROUPS, HOME, Engine, Halt, load_account, sign_in

SETTINGS = HOME / "settings.json"
RUNNING = HOME / "running.json"
PAGE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "index.html"
HELPER_PORT = 47831  # also in extension/popup.js
HELPER = "chrome-extension://ddpjjnidkhiljnhpjokghgmmmfljfhif"  # fixed by "key" in extension/manifest.json
LIMITS = (0, 1, 2, 5, 10, 20)  # MB a second
IDLE_EXIT = 300  # a minimised window only checks in about once a minute
PICK_FOLDER = """[Console]::OutputEncoding=[Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
# the owner must really be on screen (just invisible), or Windows opens the dialog behind the app
$owner = New-Object Windows.Forms.Form -Property @{TopMost=$true; Opacity=0; ShowInTaskbar=$false; StartPosition='CenterScreen'}
$owner.Show(); $owner.Activate()
$d = New-Object Windows.Forms.FolderBrowserDialog -Property @{Description='Choose where to save your photos'}
if ($d.ShowDialog($owner) -eq 'OK') { [Console]::Write($d.SelectedPath) }"""

TOAST = """$ErrorActionPreference='Stop'
[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')
$t=$x.GetElementsByTagName('text')
[void]$t.Item(0).AppendChild($x.CreateTextNode($env:PB_TITLE)); [void]$t.Item(1).AppendChild($x.CreateTextNode($env:PB_TEXT))
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('PhotosBackup').Show([Windows.UI.Notifications.ToastNotification]::new($x))"""


def toast(title, text):
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\AppUserModelId\PhotosBackup") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "Photos Backup")
        subprocess.Popen(["powershell", "-NoProfile", "-Command", TOAST], env=os.environ | {"PB_TITLE": title, "PB_TEXT": text},
                         creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError:
        pass  # the window shows the same message


def ended(phase, seconds, ok, text):
    if seconds >= 30:  # after a short job the user is still looking at the window
        done = {"scanning": "Scan finished", "downloading": "Download finished", "checking": "Check finished", "deleting": "Moved to Google's trash"}
        toast(done[phase] if ok else "Photos Backup stopped", text)


def remember(**values):
    """Changes only the given settings."""
    try:
        old = json.loads(SETTINGS.read_text("utf-8"))
    except (OSError, ValueError):
        old = {}
    HOME.mkdir(exist_ok=True)
    SETTINGS.write_text(json.dumps(old | values), "utf-8")


class App:
    def __init__(self, engine):
        self.engine, self.token, self.seen = engine, secrets.token_urlsafe(24), time.monotonic()
        self.updates, self.restarting = updates.Updates(), False
        self.engine.ended = ended
        try:
            saved = json.loads(SETTINGS.read_text("utf-8"))
            self.engine.limit = saved.get("limit", 0) * 2**20
            self.engine.one_folder = saved.get("one_folder", True)
            self.engine.open_folder(saved["folder"])
        except (OSError, ValueError, KeyError, Halt):
            pass  # first run, or the drive is unplugged: the window asks for a folder

    def act(self, body: dict):
        e, do = self.engine, body.get("do")
        groups = [g for g in GROUPS if g in body.get("groups", [])]
        if do == "pause":
            e.stop.set()
        elif do == "show":
            if e.folder:
                os.startfile(e.folder)
        elif do == "limit":
            if body.get("limit") not in LIMITS:
                raise Halt("Unknown speed limit.")
            e.limit = body["limit"] * 2**20
            remember(limit=body["limit"])
        elif do == "one_folder":
            e.one_folder = body.get("on") is True
            remember(one_folder=e.one_folder)
        elif do == "preview":
            return {"items": e.preview(groups, max(0, int(body.get("start", 0)))) if e.db else []}
        elif do == "helper":
            folder = HOME / "Browser helper"  # kept, because the browser loads the helper from here
            shutil.copytree(PAGE.parent / "extension", folder / "Photos Backup Helper", dirs_exist_ok=True)
            os.startfile(folder)
        elif do == "find_update":
            self.updates.start()
        elif do == "update_page":
            webbrowser.open(updates.PAGE)
        elif self.restarting:
            raise Halt("Restarting to update...")
        elif e.phase != "idle":
            raise Halt("Pause first, then try again.")
        elif do == "update":
            if not self.updates.state.get("ready"):
                raise Halt("There's no update to install yet.")
            self.updates.install()
            self.restarting = True
        elif do == "google":
            webbrowser.open("https://accounts.google.com/EmbeddedSetup")
        elif do == "signin":
            sign_in(str(body.get("cookie", "")))
            e.email, e.cred = load_account()
        elif do == "signout":
            CRED.unlink(missing_ok=True)
            e.email, e.cred = "", ""
        elif do == "browse":
            done = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", PICK_FOLDER],
                                  capture_output=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW)
            return {"folder": done.stdout.strip()}
        elif do == "folder":
            e.open_folder(str(body.get("folder", "")))
            remember(folder=str(e.folder))
        elif do == "scan":
            e.start("scanning", e.scan)
        elif do == "download":
            e.start("downloading", e.download, groups, body.get("force") is True)
        elif do == "clear":
            if body.get("confirm") != "DELETE":
                raise Halt("Type DELETE to confirm. Nothing was deleted.")
            e.start("deleting", e.clear, groups)
        elif do == "check":
            e.start("checking", e.check_disk)
        else:
            raise Halt("Unknown action.")
        return {}


def handler(app):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body, kind="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            # other websites and programs can reach localhost too: require our own address and secret
            good = self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}" and secrets.compare_digest(
                self.headers.get("X-Token", "").encode(), app.token.encode())
            if not good:
                self.reply(403, b'{"error":"Not allowed"}')
            return good

        def do_GET(self):
            if self.path == "/":
                self.reply(200, PAGE.read_bytes(), "text/html")
            else:
                self.reply(404, b"{}")

        def do_POST(self):
            if not self.allowed():
                return
            app.seen = time.monotonic()
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 100_000)))
                if self.path == "/thumb":
                    image = app.engine.thumbnail(str(body.get("key")))
                    return self.reply(200 if image else 404, image, "image/jpeg")
                if self.path == "/state":
                    out = app.engine.state([g for g in GROUPS if g in body.get("groups", [])])
                    out |= {"version": updates.VERSION, "update": app.updates.state}
                else:
                    out = app.act(body)
            except Halt as e:
                out = {"error": str(e)}
            except Exception as e:
                out = {"error": f"Unexpected problem ({type(e).__name__})."}
            self.reply(200, json.dumps(out).encode())

        def log_message(self, *args):
            pass

    return Handler


def helper_handler(app):
    """Takes the sign-in value from the browser helper. Only our own extension can send this Origin; websites can't fake it."""
    class Helper(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Origin") != HELPER or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            app.seen = time.monotonic()
            try:
                if app.engine.email:
                    raise Halt("Photos Backup is already signed in.")
                app.act({"do": "signin", "cookie": self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 10_000)).decode()})
                out = {}
            except Halt as e:
                out = {"error": str(e)}
            except Exception as e:
                out = {"error": f"Unexpected problem ({type(e).__name__})."}
            body = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", HELPER)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Helper


class HelperServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        # on Windows another program could otherwise share this port and receive the sign-in
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def listen_for_helper(app):
    for _ in range(10):  # just after an update the old version may still hold the port
        try:
            return HelperServer(("127.0.0.1", HELPER_PORT), helper_handler(app)).serve_forever()
        except OSError:
            time.sleep(2)


def show(port, token):
    url = f"http://127.0.0.1:{port}/#{token}"  # the part after # never leaves the browser
    for base in ("ProgramFiles(x86)", "ProgramFiles"):
        edge = Path(os.environ.get(base, "C:/none")) / "Microsoft/Edge/Application/msedge.exe"
        if edge.exists():
            subprocess.Popen([edge, f"--app={url}", "--window-size=1180,780"])
            return
    webbrowser.open(url)


def already_running() -> bool:
    try:
        old = json.loads(RUNNING.read_text("utf-8"))
        ask = urllib.request.Request(f"http://127.0.0.1:{old['port']}/state", b"{}", {"X-Token": old["token"]})
        with urllib.request.urlopen(ask, timeout=5) as r:
            r.read()
        show(old["port"], old["token"])
        return True
    except (OSError, ValueError, KeyError):
        return False


def main():
    HOME.mkdir(exist_ok=True)
    if already_running():
        return
    app = App(Engine())
    server = None
    if "--updated" in sys.argv:  # keep the old address, so the open window carries on by itself
        try:
            old = json.loads(RUNNING.read_text("utf-8"))
            server, app.token = ThreadingHTTPServer(("127.0.0.1", old["port"]), handler(app)), old["token"]
        except (OSError, ValueError, KeyError):
            pass
    kept = server is not None
    server = server or ThreadingHTTPServer(("127.0.0.1", 0), handler(app))
    RUNNING.write_text(json.dumps({"port": server.server_port, "token": app.token}), "utf-8")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=listen_for_helper, args=(app,), daemon=True).start()
    if app.updates.exe:
        threading.Thread(target=app.updates.tidy, daemon=True).start()
        app.updates.start()
    if not kept and "--no-window" not in sys.argv:
        show(server.server_port, app.token)
    while not app.restarting and (app.engine.phase != "idle" or time.monotonic() - app.seen < IDLE_EXIT):
        time.sleep(1)
    server.shutdown()
    server.server_close()
    if app.restarting:
        app.updates.restart()
    else:
        RUNNING.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
