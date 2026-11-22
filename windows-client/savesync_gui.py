#!/usr/bin/env python3
"""SaveSync desktop GUI (Windows; also runs on Linux/macOS with Tk installed).

Same sync engine as the CLI. All network/disk work runs on one background
thread; the window only ever touches Tk from the main thread.
"""
from __future__ import annotations

import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Optional

_here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
for _p in (_here, _here.parent / "shared"):
    if (_p / "savesync_core.py").exists():
        sys.path.insert(0, str(_p))
        break

import savesync_core as core  # noqa: E402
import savesync_detect as detect  # noqa: E402

APP_NAME = "SaveSync"
PAD = 8

STATUS_STYLE = {
    "in_sync": ("Up to date", "ok"),
    "upload": ("Will upload (this PC is newer)", "pending"),
    "download": ("Will download (cloud is newer)", "pending"),
    "conflict": ("Conflict: choose a side", "bad"),
    "nothing": ("No saves yet", "muted"),
    "error": ("Error", "bad"),
    "checking": ("Checking…", "muted"),
}


def fmt_time(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""


def open_folder(path: Path) -> None:
    """Open a folder in the file manager. Only ever folders: on Windows,
    os.startfile on a file would *run* it."""
    path = Path(path)
    while not path.is_dir() and path.parent != path:
        path = path.parent
    if not path.is_dir():
        return
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def url_is_http(url: str) -> bool:
    return url.strip().lower().startswith("http://")


def split_patterns(text: str) -> list[str]:
    return [p.strip() for p in text.replace(";", ",").split(",") if p.strip()]


# --------------------------------------------------------------------------
# Background worker: one thread, tasks run in order, results back on Tk thread
# --------------------------------------------------------------------------

class Worker:
    def __init__(self, root: tk.Misc, on_busy: Callable[[bool], None]):
        self.root = root
        self.on_busy = on_busy
        self.tasks: "queue.Queue[tuple]" = queue.Queue()
        self.results: "queue.Queue[tuple]" = queue.Queue()
        self.pending = 0
        threading.Thread(target=self._loop, daemon=True).start()
        self.root.after(80, self._poll)

    def submit(self, fn: Callable, done: Optional[Callable] = None, fail: Optional[Callable] = None) -> None:
        self.pending += 1
        self.on_busy(True)
        self.tasks.put((fn, done, fail))

    def post_ui(self, fn: Callable[[], None]) -> None:
        """Run fn on the Tk thread, in order with task results (callable from the worker thread)."""
        self.results.put(("ui", fn))

    def _loop(self) -> None:
        while True:
            fn, done, fail = self.tasks.get()
            try:
                self.results.put((done, fail, fn(), None))
            except Exception as e:  # delivered to the Tk thread
                self.results.put((done, fail, None, e))

    def _poll(self) -> None:
        try:
            while True:
                item = self.results.get_nowait()
                if item[0] == "ui":
                    item[1]()
                    continue
                done, fail, value, err = item
                self.pending -= 1
                try:
                    if err is not None:
                        if fail:
                            fail(err)
                        else:
                            messagebox.showerror(APP_NAME, str(err))
                    elif done:
                        done(value)
                finally:
                    if self.pending == 0:
                        self.on_busy(False)
        except queue.Empty:
            pass
        self.root.after(80, self._poll)


# --------------------------------------------------------------------------
# Dialog base
# --------------------------------------------------------------------------

class Dialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, title: str):
        super().__init__(parent)
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.resizable(True, True)
        self.body = ttk.Frame(self, padding=PAD * 1.5)
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda e: self.destroy())

    def show_modal(self) -> None:
        self.update_idletasks()
        p = self.master.winfo_toplevel()
        x = p.winfo_rootx() + max(0, (p.winfo_width() - self.winfo_reqwidth()) // 2)
        y = p.winfo_rooty() + max(0, (p.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f"+{x}+{y}")
        self.grab_set()
        self.focus_set()

    def buttons(self, *specs: tuple[str, Callable, bool]) -> ttk.Frame:
        bar = ttk.Frame(self.body)
        bar.grid(row=99, column=0, columnspan=4, sticky="e", pady=(PAD * 1.5, 0))
        for text, cmd, primary in specs:
            ttk.Button(bar, text=text, command=cmd, style="Accent.TButton" if primary else "TButton").pack(
                side="left", padx=(PAD, 0))
        return bar


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

class SettingsDialog(Dialog):
    def __init__(self, app: "App", first_run: bool = False):
        super().__init__(app, "SaveSync settings")
        self.app = app
        raw = {}
        if app.config_path.exists():
            try:
                raw = core.read_raw_config(app.config_path)
            except core.SyncError:
                raw = {}
        if first_run:
            ttk.Label(self.body, text="Welcome! Point SaveSync at your server to get started.",
                      style="Heading.TLabel").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, PAD))
        self.url = tk.StringVar(value=raw.get("server_url", "http://"))
        self.key = tk.StringVar(value=raw.get("api_key", ""))
        self.device = tk.StringVar(value=raw.get("device_name") or socket.gethostname().lower())
        self.ca_cert = tk.StringVar(value=raw.get("ca_cert", ""))
        self.allow_http = bool(raw.get("allow_insecure_http", False))
        vpn = raw.get("vpn") if isinstance(raw.get("vpn"), dict) else {}
        self.vpn_on = tk.BooleanVar(value=bool(vpn.get("enabled", False)))
        self.vpn_tunnel = tk.StringVar(value=vpn.get("tunnel", ""))
        self.vpn_when_needed = tk.BooleanVar(value=vpn.get("mode", "when_needed") == "when_needed")
        self.show_key = tk.BooleanVar(value=False)

        rows = [("Server URL", self.url, "e.g. http://192.168.1.50:8420"),
                ("API key", self.key, "The SAVESYNC_API_KEY from the server's .env"),
                ("Device name", self.device, "Shown in version history, e.g. gaming-pc")]
        self.key_entry = None
        for i, (label, var, hint) in enumerate(rows, start=1):
            ttk.Label(self.body, text=label).grid(row=i * 2 - 1, column=0, sticky="w", pady=(PAD, 0))
            e = ttk.Entry(self.body, textvariable=var, width=48, show="•" if var is self.key else "")
            e.grid(row=i * 2 - 1, column=1, sticky="ew", pady=(PAD, 0))
            ttk.Label(self.body, text=hint, style="Muted.TLabel").grid(row=i * 2, column=1, sticky="w")
            if var is self.key:
                self.key_entry = e
                ttk.Checkbutton(self.body, text="Show", variable=self.show_key,
                                command=lambda: self.key_entry.configure(show="" if self.show_key.get() else "•")
                                ).grid(row=i * 2 - 1, column=2, padx=(PAD, 0), pady=(PAD, 0))
        ttk.Label(self.body, text="CA certificate").grid(row=7, column=0, sticky="w", pady=(PAD, 0))
        ttk.Entry(self.body, textvariable=self.ca_cert, width=48).grid(row=7, column=1, sticky="ew", pady=(PAD, 0))
        ttk.Button(self.body, text="Browse…", command=self.browse_ca).grid(row=7, column=2, padx=(PAD, 0),
                                                                          pady=(PAD, 0))
        ttk.Label(self.body, text="Optional: only for an https:// server with a self-signed certificate",
                  style="Muted.TLabel").grid(row=8, column=1, sticky="w")
        self.body.columnconfigure(1, weight=1)
        self.result = ttk.Label(self.body, text="", wraplength=420)
        self.result.grid(row=20, column=0, columnspan=3, sticky="w", pady=(PAD, 0))

        ttk.Label(self.body, text="WireGuard", style="Heading.TLabel").grid(
            row=12, column=0, columnspan=3, sticky="w", pady=(PAD * 2, 0))
        ttk.Checkbutton(self.body, text="Connect WireGuard for syncs, then disconnect", variable=self.vpn_on).grid(
            row=13, column=0, columnspan=3, sticky="w", pady=(PAD / 2, 0))
        ttk.Label(self.body, text="Tunnel").grid(row=14, column=0, sticky="w", pady=(PAD / 2, 0))
        tunnel_row = ttk.Frame(self.body)
        tunnel_row.grid(row=14, column=1, sticky="w", pady=(PAD / 2, 0))
        ttk.Entry(tunnel_row, textvariable=self.vpn_tunnel, width=24).pack(side="left")
        ttk.Button(tunnel_row, text="Detect", command=self.detect_vpn).pack(side="left", padx=(PAD, 0))
        ttk.Button(self.body, text="Test WireGuard", command=self.test_vpn).grid(row=14, column=2, padx=(PAD, 0),
                                                                                pady=(PAD / 2, 0))
        ttk.Checkbutton(self.body, text="Only when the server isn't reachable directly (e.g. away from home)",
                        variable=self.vpn_when_needed).grid(row=15, column=0, columnspan=3, sticky="w",
                                                            pady=(PAD / 2, 0))
        ttk.Label(self.body, text="Uses the tunnel already in your WireGuard app (name as shown there). "
                                  "One-time setup: run vpn-setup.ps1 as administrator. "
                                  "Background checks never connect the VPN.",
                  style="Muted.TLabel", wraplength=420).grid(row=16, column=0, columnspan=3, sticky="w")
        if url_is_http(self.url.get()):
            ttk.Label(self.body, text="Plain http:// is fine on your home network or a VPN. Anyone on the same "
                                      "network can read the API key, so use https:// for anything else.",
                      style="Muted.TLabel", wraplength=420).grid(row=9, column=0, columnspan=3, sticky="w",
                                                                 pady=(PAD, 0))
        self.config_label = ttk.Label(self.body, text=f"Config file: {app.config_path}", style="Muted.TLabel")
        self.config_label.grid(row=21, column=0, columnspan=3, sticky="w", pady=(PAD, 0))
        self.buttons(("Test connection", self.test, False), ("Cancel", self.destroy, False),
                     ("Save", self.save, True))
        self.show_modal()

    def browse_ca(self) -> None:
        chosen = filedialog.askopenfilename(parent=self, title="Choose the server's certificate (PEM)",
                                            filetypes=[("Certificates", "*.pem *.crt *.cer"), ("All files", "*")])
        if chosen:
            self.ca_cert.set(chosen.replace("\\", "/"))

    def test(self) -> None:
        url, key, ca = self.url.get().strip(), self.key.get().strip(), self.ca_cert.get().strip() or None
        self.result.configure(text="Testing…", style="TLabel")

        def work():
            c = core.ServerClient(url, key, timeout=8, ca_cert=ca, allow_insecure_http=self.allow_http)
            info = c.health()
            games = c.games()   # also checks the API key
            return info, games

        def done(r):
            info, games = r
            if self.winfo_exists():
                self.result.configure(text=f"Connected to SaveSync {info.get('version', '')}: "
                                           f"{len(games)} game(s) in the cloud.", style="Ok.TLabel")

        def fail(e):
            if self.winfo_exists():
                self.result.configure(text=f"Failed: {e}", style="Bad.TLabel")
        self.app.worker.submit(work, done, fail)

    def detect_vpn(self) -> None:
        def work():
            import savesync_vpn
            return savesync_vpn.windows_configured_tunnel()

        def done(name):
            if not self.winfo_exists():
                return
            if name:
                self.vpn_tunnel.set(name)
                self.vpn_on.set(True)
                self.result.configure(text=f"Found: vpn-setup.ps1 was set up for your '{name}' tunnel.",
                                      style="Ok.TLabel")
            else:
                self.result.configure(text="Not set up yet: run vpn-setup.ps1 as administrator once, then Detect.",
                                      style="Bad.TLabel")
        self.app.worker.submit(work, done)

    def test_vpn(self) -> None:
        url, key, ca = self.url.get().strip(), self.key.get().strip(), self.ca_cert.get().strip() or None
        tunnel = self.vpn_tunnel.get().strip()
        self.result.configure(text="Connecting WireGuard…", style="TLabel")

        def work():
            import savesync_vpn
            client = core.ServerClient(url, key, timeout=8, ca_cert=ca, allow_insecure_http=self.allow_http)
            return savesync_vpn.test_connection(core.VpnConfig(enabled=True, tunnel=tunnel),
                                                self.app.config_path.parent, client)

        def done(msg):
            if self.winfo_exists():
                self.result.configure(text=msg, style="Ok.TLabel")

        def fail(e):
            if self.winfo_exists():
                self.result.configure(text=f"WireGuard test failed: {e}", style="Bad.TLabel")
        self.app.worker.submit(work, done, fail)

    def save(self) -> None:
        try:
            core.save_settings(self.app.config_path, self.url.get(), self.key.get(), self.device.get(),
                               ca_cert=self.ca_cert.get())
            if self.vpn_on.get() or self.vpn_tunnel.get().strip():
                core.save_vpn_settings(self.app.config_path, self.vpn_on.get(), self.vpn_tunnel.get(),
                                       self.vpn_when_needed.get())
        except core.SyncError as e:
            self.result.configure(text=str(e), style="Bad.TLabel")
            return
        self.destroy()
        self.app.reload()


# --------------------------------------------------------------------------
# Game editor
# --------------------------------------------------------------------------

class LocationDialog(Dialog):
    def __init__(self, parent: tk.Misc, app: "App", loc: dict, legacy: bool, on_ok: Callable[[dict], None]):
        super().__init__(parent, "Save folder")
        self.app, self.on_ok, self.legacy = app, on_ok, legacy
        self.name = tk.StringVar(value=loc.get("name", ""))
        self.path = tk.StringVar(value=loc.get("path", ""))
        self.include = tk.StringVar(value=", ".join(loc.get("include") or []))
        self.exclude = tk.StringVar(value=", ".join(loc.get("exclude") or []))
        b = self.body
        r = 0
        if not legacy:
            ttk.Label(b, text="Location name").grid(row=r, column=0, sticky="w")
            ttk.Entry(b, textvariable=self.name, width=50).grid(row=r, column=1, columnspan=2, sticky="ew")
            r += 1
            ttk.Label(b, text="Must be the same on every device for this game; the folder can differ.",
                      style="Muted.TLabel").grid(row=r, column=1, columnspan=2, sticky="w")
            r += 1
        ttk.Label(b, text="Folder").grid(row=r, column=0, sticky="w", pady=(PAD, 0))
        ttk.Entry(b, textvariable=self.path, width=50).grid(row=r, column=1, sticky="ew", pady=(PAD, 0))
        ttk.Button(b, text="Browse…", command=self.browse).grid(row=r, column=2, padx=(PAD, 0), pady=(PAD, 0))
        r += 1
        ttk.Label(b, text="%APPDATA%, %USERPROFILE% and ~ are allowed.", style="Muted.TLabel").grid(
            row=r, column=1, sticky="w")
        r += 1
        ttk.Label(b, text="Only files").grid(row=r, column=0, sticky="w", pady=(PAD, 0))
        ttk.Entry(b, textvariable=self.include).grid(row=r, column=1, columnspan=2, sticky="ew", pady=(PAD, 0))
        r += 1
        ttk.Label(b, text="Comma-separated patterns like *.sav, Saves/*. Empty = everything.",
                  style="Muted.TLabel").grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1
        ttk.Label(b, text="Skip files").grid(row=r, column=0, sticky="w", pady=(PAD, 0))
        ttk.Entry(b, textvariable=self.exclude).grid(row=r, column=1, columnspan=2, sticky="ew", pady=(PAD, 0))
        r += 1
        ttk.Label(b, text="e.g. *.log, Cache", style="Muted.TLabel").grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1
        self.preview = ttk.Label(b, text="", wraplength=460)
        self.preview.grid(row=r, column=0, columnspan=3, sticky="w", pady=(PAD, 0))
        b.columnconfigure(1, weight=1)
        self.buttons(("Check files", self.check, False), ("Cancel", self.destroy, False), ("OK", self.ok, True))
        self.show_modal()

    def browse(self) -> None:
        start = core.expand_path(self.path.get()) if self.path.get().strip() else Path.home()
        while not start.exists() and start.parent != start:
            start = start.parent
        chosen = filedialog.askdirectory(parent=self, initialdir=str(start), title="Choose the save folder")
        if chosen:
            self.path.set(chosen.replace("\\", "/"))
            if not self.legacy and not self.name.get().strip():
                self.name.set("Saves")
            self.check()

    def _loc(self) -> core.Location:
        return core.Location(self.name.get().strip(), core.expand_path(self.path.get()),
                             split_patterns(self.include.get()), split_patterns(self.exclude.get()))

    def check(self) -> None:
        if not self.path.get().strip():
            self.preview.configure(text="Choose a folder first.", style="Bad.TLabel")
            return
        loc = self._loc()
        if not loc.path.is_dir():
            self.preview.configure(text=f"Folder doesn't exist yet: {loc.path}", style="Muted.TLabel")
            return
        files = core.collect_location(loc)
        names = ", ".join(rel for rel, _ in files[:6]) + (" …" if len(files) > 6 else "")
        self.preview.configure(text=f"{len(files)} file(s) would sync" + (f": {names}" if files else ""),
                               style="Ok.TLabel" if files else "Muted.TLabel")

    def ok(self) -> None:
        if not self.path.get().strip():
            self.preview.configure(text="Choose a folder.", style="Bad.TLabel")
            return
        name = self.name.get().strip()
        if not self.legacy and (not core.LOCATION_NAME_RE.match(name) or name.endswith((" ", "."))):
            self.preview.configure(text="Location name: letters, digits, spaces, '.', '_' or '-', "
                                        "starting with a letter or digit.", style="Bad.TLabel")
            return
        self.on_ok({"name": name, "path": self.path.get().strip().replace("\\", "/"),
                    "include": split_patterns(self.include.get()), "exclude": split_patterns(self.exclude.get())})
        self.destroy()


class GameDialog(Dialog):
    def __init__(self, app: "App", game_id: Optional[str] = None):
        super().__init__(app, "Edit game" if game_id else "Add game")
        self.app, self.orig_id = app, game_id
        raw = core.get_raw_game(app.config_path, game_id) if game_id else {}
        self.legacy = bool(game_id) and not raw.get("locations")
        if self.legacy:
            self.locs = [{"name": "", "path": raw.get("path", ""), "include": raw.get("include") or [],
                          "exclude": raw.get("exclude") or []}]
        else:
            self.locs = [dict(l) for l in raw.get("locations", [])]
        self.extra = {k: v for k, v in raw.items()
                      if k not in ("id", "name", "path", "include", "exclude", "locations")}

        self.name = tk.StringVar(value=raw.get("name", ""))
        self.gid = tk.StringVar(value=raw.get("id", ""))
        self.id_touched = bool(game_id)
        b = self.body
        ttk.Label(b, text="Game name").grid(row=0, column=0, sticky="w")
        name_entry = ttk.Entry(b, textvariable=self.name, width=46)
        name_entry.grid(row=0, column=1, sticky="ew")
        ttk.Label(b, text="Game ID").grid(row=1, column=0, sticky="w", pady=(PAD, 0))
        id_entry = ttk.Entry(b, textvariable=self.gid, width=46)
        id_entry.grid(row=1, column=1, sticky="ew", pady=(PAD, 0))
        id_entry.bind("<Key>", lambda e: setattr(self, "id_touched", True))
        ttk.Label(b, text="Must match the ID used for this game on your other devices.",
                  style="Muted.TLabel").grid(row=2, column=1, sticky="w")
        self.name.trace_add("write", self._name_changed)

        ttk.Label(b, text="Save folders", style="Heading.TLabel").grid(row=3, column=0, columnspan=2,
                                                                       sticky="w", pady=(PAD * 2, PAD / 2))
        frame = ttk.Frame(b)
        frame.grid(row=4, column=0, columnspan=2, sticky="nsew")
        self.tree = ttk.Treeview(frame, columns=("name", "path", "filters"), show="headings", height=5,
                                 selectmode="browse")
        for col, text, w in (("name", "Location", 170), ("path", "Folder", 330), ("filters", "Filters", 110)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, stretch=(col == "path"))
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.edit_loc())
        side = ttk.Frame(frame)
        side.pack(side="left", fill="y", padx=(PAD, 0))
        ttk.Button(side, text="Add…", command=self.add_loc,
                   state="disabled" if self.legacy else "normal").pack(fill="x")
        ttk.Button(side, text="Edit…", command=self.edit_loc).pack(fill="x", pady=(PAD / 2, 0))
        ttk.Button(side, text="Remove", command=self.remove_loc,
                   state="disabled" if self.legacy else "normal").pack(fill="x", pady=(PAD / 2, 0))
        if self.legacy:
            ttk.Label(b, text="This game uses a single folder (simple config form).",
                      style="Muted.TLabel").grid(row=5, column=0, columnspan=2, sticky="w")
        self.msg = ttk.Label(b, text="", wraplength=560)
        self.msg.grid(row=6, column=0, columnspan=2, sticky="w", pady=(PAD, 0))
        if game_id:
            ttk.Label(b, text="Changing folders resets this game's sync history on this device, so the next "
                              "sync asks before overwriting anything.",
                      style="Muted.TLabel", wraplength=560).grid(row=7, column=0, columnspan=2, sticky="w")
        b.columnconfigure(1, weight=1)
        b.rowconfigure(4, weight=1)
        self.buttons(("Cancel", self.destroy, False), ("Save", self.save, True))
        self.refresh_locs()
        self.show_modal()
        name_entry.focus_set()

    def _name_changed(self, *_):
        if not self.id_touched:
            self.gid.set(core.game_id_for(self.name.get()) if self.name.get().strip() else "")

    def refresh_locs(self):
        self.tree.delete(*self.tree.get_children())
        for i, l in enumerate(self.locs):
            filters = ", ".join(l.get("include") or []) or "all files"
            if l.get("exclude"):
                filters += " − " + ", ".join(l["exclude"])
            self.tree.insert("", "end", iid=str(i), values=(l.get("name") or "(single folder)", l.get("path", ""),
                                                             filters))

    def add_loc(self):
        default = {"name": "Saves" if not self.locs else f"Saves {len(self.locs) + 1}"}
        LocationDialog(self, self.app, default, False, lambda l: (self.locs.append(l), self.refresh_locs()))

    def edit_loc(self):
        sel = self.tree.selection()
        if not sel and len(self.locs) == 1:
            sel = ("0",)
        if not sel:
            return
        i = int(sel[0])

        def apply(l):
            self.locs[i] = l
            self.refresh_locs()
        LocationDialog(self, self.app, self.locs[i], self.legacy, apply)

    def remove_loc(self):
        sel = self.tree.selection()
        if sel:
            del self.locs[int(sel[0])]
            self.refresh_locs()

    def save(self):
        name, gid = self.name.get().strip(), self.gid.get().strip()
        if not name:
            self.msg.configure(text="Enter a game name.", style="Bad.TLabel")
            return
        if not self.locs:
            self.msg.configure(text="Add at least one save folder.", style="Bad.TLabel")
            return
        game = dict(self.extra, id=gid, name=name)
        if self.legacy:
            l = self.locs[0]
            game.update(path=l["path"], include=l["include"] or None, exclude=l["exclude"] or None)
        else:
            game["locations"] = [{k: v for k, v in l.items() if k in ("name", "path", "include", "exclude")
                                  and (v or k in ("name", "path"))} for l in self.locs]
        if self.orig_id and gid != self.orig_id and not messagebox.askyesno(
                APP_NAME, f"Change the game ID from '{self.orig_id}' to '{gid}'?\n\n"
                          "Cloud saves are stored by ID, so this device will sync with a different "
                          "cloud entry.", parent=self):
            return
        try:
            core.upsert_game(self.app.config_path, game, replace_id=self.orig_id)
        except core.SyncError as e:
            self.msg.configure(text=str(e), style="Bad.TLabel")
            return
        self.destroy()
        self.app.log(f"Saved settings for {name}")
        self.app.reload(select=gid)


# --------------------------------------------------------------------------
# Scan for games
# --------------------------------------------------------------------------

class ScanDialog(Dialog):
    def __init__(self, app: "App"):
        super().__init__(app, "Scan for games")
        self.app = app
        self.candidates: list[dict] = []
        self.checked: set[str] = set()
        self.show_steam = tk.BooleanVar(value=False)
        b = self.body
        self.status = ttk.Label(b, text="Looking for installed games and their save folders…")
        self.status.grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(b, mode="indeterminate", length=200)
        self.progress.grid(row=0, column=1, sticky="e")
        self.progress.start(12)
        frame = ttk.Frame(b)
        frame.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(PAD, 0))
        self.tree = ttk.Treeview(frame, columns=("add", "game", "status", "where", "folder"), show="headings",
                                 height=14, selectmode="browse")
        for col, text, w, stretch in (("add", "Add", 44, False), ("game", "Game", 220, False),
                                      ("status", "Found", 190, False), ("where", "Where", 150, False),
                                      ("folder", "Save folder", 380, True)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, stretch=stretch, anchor="center" if col == "add" else "w")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<Button-1>", self._click)
        self.tree.bind("<space>", lambda e: self._toggle(self.tree.focus()))
        self.tree.tag_configure("steam", foreground=app.colors["muted"])
        opts = ttk.Frame(b)
        opts.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(PAD, 0))
        self.steam_check = ttk.Checkbutton(opts, text="Show games installed through Steam (they already "
                                                      "have Steam Cloud)", variable=self.show_steam,
                                           command=self.render)
        self.steam_check.pack(side="left")
        self.note = ttk.Label(b, text="", style="Muted.TLabel", wraplength=900)
        self.note.grid(row=3, column=0, columnspan=2, sticky="w", pady=(PAD / 2, 0))
        b.columnconfigure(0, weight=1)
        b.rowconfigure(1, weight=1)
        self.add_btn = self.buttons(("Close", self.destroy, False), ("Add selected", self.add, True))
        self.geometry("1040x520")
        self.show_modal()
        self.app.worker.submit(self._scan, self._scanned, self._failed)

    def _scan(self):
        engine = self.app.engine
        with engine.vpn():
            manifest = detect.fetch_manifest(engine.cfg, engine.client, log=lambda m: None)
        contexts, steam_ids = detect.default_contexts(detect_cfg=engine.cfg.detect)
        return detect.detect(manifest, contexts, steam_ids, [g.id for g in engine.cfg.games]), len(contexts)

    def _scanned(self, r):
        if not self.winfo_exists():
            return
        found, scanned = r
        self.progress.stop()
        self.progress.grid_remove()
        self.candidates = [c for c in found if not c["configured"]]
        configured = len(found) - len(self.candidates)
        seen = set()
        for c in self.candidates:   # preselect: has saves, not Steam, first of each game
            if c["status"] == "saves" and not c["via_steam"] and c["id"] not in seen:
                self.checked.add(c["key"])
                seen.add(c["id"])
        self.status.configure(text=f"Scanned {scanned} location(s). "
                                   f"{configured} game(s) found are already in your list.")
        self.note.configure(text="Click a row to tick or untick it. Games the scanner can't find (or found in "
                                 "the wrong place) can be added with \"Add game…\" in the main window.")
        self.render()

    def _failed(self, e):
        if self.winfo_exists():
            self.progress.stop()
            self.status.configure(text=f"Scan failed: {e}", style="Bad.TLabel")

    def render(self):
        self.tree.delete(*self.tree.get_children())
        for c in self.candidates:
            if c["via_steam"] and not self.show_steam.get():
                continue
            folder = next((l["path"] for l in c["locations"] if l["exists"]), c["locations"][0]["path"])
            extra = len([l for l in c["locations"] if l["exists"]]) - 1
            if extra > 0:
                folder += f"  (+{extra} more)"
            status = c["status_text"] + (f", {c['files']} files" if c["files"] else "")
            self.tree.insert("", "end", iid=c["key"], tags=("steam",) if c["via_steam"] else (),
                             values=("☑" if c["key"] in self.checked else "☐", c["name"], status,
                                     c["context"], folder))
        hidden = sum(1 for c in self.candidates if c["via_steam"])
        self.steam_check.configure(text=f"Show games installed through Steam ({hidden}; they already have "
                                        "Steam Cloud)")
        if not self.tree.get_children():
            self.tree.insert("", "end", iid="__none__", values=("", "No new games found", "", "", ""))

    def _click(self, event):
        row = self.tree.identify_row(event.y)
        if row:
            self._toggle(row)

    def _toggle(self, key):
        if not key or key == "__none__":
            return
        self.checked.symmetric_difference_update({key})
        self.tree.set(key, "add", "☑" if key in self.checked else "☐")

    def add(self):
        chosen, ids, dupes = [], set(), []
        for c in self.candidates:
            if c["key"] in self.checked:
                if c["id"] in ids:
                    dupes.append(f"{c['name']} ({c['context']})")
                    continue
                ids.add(c["id"])
                chosen.append(c)
        if not chosen:
            messagebox.showinfo(APP_NAME, "Tick at least one game.", parent=self)
            return
        added = detect.add_to_config(self.app.config_path, chosen)
        msg = f"Added {len(added)} game(s)."
        if dupes:
            msg += "\n\nSkipped duplicates (each game can be added once):\n" + "\n".join(dupes)
        self.app.log(f"Added from scan: {', '.join(c['name'] for c in chosen)}")
        self.destroy()
        messagebox.showinfo(APP_NAME, msg + "\n\nFirst sync tip: if a game has saves both here and in the "
                                            "cloud, you'll be asked which to keep.", parent=self.app)
        self.app.reload()


# --------------------------------------------------------------------------
# Version history
# --------------------------------------------------------------------------

class VersionsDialog(Dialog):
    def __init__(self, app: "App", game: core.GameConfig):
        super().__init__(app, f"{game.name}: cloud versions")
        self.app, self.game = app, game
        b = self.body
        ttk.Label(b, text="Restoring an older version replaces this PC's saves (after backing them up). "
                          "Your next sync then uploads it as the newest version.",
                  wraplength=560, style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.tree = ttk.Treeview(b, columns=("v", "when", "device", "size"), show="headings", height=10,
                                 selectmode="browse")
        for col, text, w in (("v", "Version", 70), ("when", "Uploaded", 160), ("device", "From", 160),
                             ("size", "Size", 90)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        self.tree.grid(row=1, column=0, sticky="nsew", pady=(PAD, 0))
        b.rowconfigure(1, weight=1)
        b.columnconfigure(0, weight=1)
        self.buttons(("Open local backups", self.open_backups, False), ("Close", self.destroy, False),
                     ("Restore selected", self.restore, True))
        self.show_modal()
        def load():
            with app.engine.vpn():
                return app.engine.client.versions(game.id)
        self.app.worker.submit(load, self._loaded)

    def _loaded(self, versions):
        if not self.winfo_exists():
            return
        for v in versions:
            self.tree.insert("", "end", iid=str(v["version"]), values=(
                f"v{v['version']}", fmt_time(v["created_at"]), v["device"], f"{v['size'] / 1024:.0f} KiB"))
        if not versions:
            self.tree.insert("", "end", iid="__none__", values=("", "No cloud versions yet", "", ""))

    def open_backups(self):
        path = self.app.engine.cfg.data_dir / "backups" / self.game.id
        path.mkdir(parents=True, exist_ok=True)
        open_folder(path)

    def restore(self):
        sel = self.tree.selection()
        if not sel or sel[0] == "__none__":
            return
        v = int(sel[0])
        if not messagebox.askyesno(APP_NAME, f"Replace this PC's saves for {self.game.name} with cloud "
                                             f"version v{v}?\n\nCurrent local saves are backed up first.",
                                   parent=self):
            return
        self.destroy()
        self.app.run_sync([self.game], "pull", version=v)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

class App(tk.Tk):
    def __init__(self, config_path: Path):
        super().__init__()
        self.config_path = Path(config_path)
        self.engine: Optional[core.SyncEngine] = None
        self.statuses: dict[str, dict] = {}
        # Called with self.statuses whenever a game's status changes (used by the tray icon).
        self.status_listeners: list[Callable[[dict], None]] = []
        self._log_q: "queue.Queue[str]" = queue.Queue()   # messages from the worker thread
        self.title(APP_NAME)
        self.geometry("1080x660")
        self.minsize(820, 480)
        self._setup_style()
        self.worker = Worker(self, self._set_busy)
        self._build()
        self.after(200, self._drain_log_queue)
        self.after(50, self.reload)

    # ---- look & feel ---------------------------------------------------
    def _setup_style(self):
        style = ttk.Style(self)
        if "vista" in style.theme_names() and os.name == "nt":
            style.theme_use("vista")
        elif "clam" in style.theme_names():
            style.theme_use("clam")
        self.colors = {"ok": "#1a7f37", "pending": "#0b62c4", "bad": "#c62828", "muted": "#6b6f76"}
        base = ("Segoe UI", 10) if os.name == "nt" else None
        if base:
            self.option_add("*Font", base)
        style.configure("Heading.TLabel", font=(base[0] if base else "TkDefaultFont", 11, "bold"))
        style.configure("Title.TLabel", font=(base[0] if base else "TkDefaultFont", 14, "bold"))
        style.configure("Muted.TLabel", foreground=self.colors["muted"])
        style.configure("Ok.TLabel", foreground=self.colors["ok"])
        style.configure("Bad.TLabel", foreground=self.colors["bad"])
        style.configure("Pending.TLabel", foreground=self.colors["pending"])
        style.configure("Accent.TButton", font=(base[0] if base else "TkDefaultFont", 10, "bold"))
        style.configure("Treeview", rowheight=26)

    def _build(self):
        top = ttk.Frame(self, padding=(PAD * 1.5, PAD * 1.5, PAD * 1.5, PAD))
        top.pack(fill="x")
        self.btn_sync_all = ttk.Button(top, text="⟳  Sync all", style="Accent.TButton", command=self.sync_all)
        self.btn_sync_all.pack(side="left")
        self.btn_refresh = ttk.Button(top, text="Refresh", command=lambda: self.refresh(use_vpn=True))
        self.btn_refresh.pack(side="left", padx=(PAD, 0))
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=PAD * 1.5)
        self.btn_scan = ttk.Button(top, text="Scan for games…", command=self.scan)
        self.btn_scan.pack(side="left")
        self.btn_add = ttk.Button(top, text="Add game…", command=lambda: self._needs_engine(lambda: GameDialog(self)))
        self.btn_add.pack(side="left", padx=(PAD, 0))
        ttk.Button(top, text="Settings…", command=lambda: SettingsDialog(self)).pack(side="right")
        self.server_label = ttk.Label(top, text="", style="Muted.TLabel")
        self.server_label.pack(side="right", padx=PAD)

        panes = ttk.PanedWindow(self, orient="vertical")
        panes.pack(fill="both", expand=True, padx=PAD * 1.5)
        upper = ttk.PanedWindow(panes, orient="horizontal")
        panes.add(upper, weight=4)

        # game list
        listf = ttk.Frame(upper)
        upper.add(listf, weight=3)
        self.tree = ttk.Treeview(listf, columns=("status", "local", "cloud", "last"), show="tree headings",
                                 selectmode="extended")
        self.tree.heading("#0", text="Game")
        self.tree.column("#0", width=230)
        for col, text, w in (("status", "Status", 220), ("local", "On this PC", 90),
                             ("cloud", "Cloud", 230), ("last", "Last synced", 130)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        sb = ttk.Scrollbar(listf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        for tag, color in self.colors.items():
            self.tree.tag_configure(tag, foreground=color)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        self.tree.bind("<Double-1>", lambda e: self.sync_selected())
        self.empty_hint = ttk.Label(listf, text="No games yet.\nClick “Scan for games…” to find them,\n"
                                                "or “Add game…” to add one by hand.",
                                    style="Muted.TLabel", justify="center")

        # detail pane
        self.detail = ttk.Frame(upper, padding=(PAD * 1.5, 0, 0, 0))
        upper.add(self.detail, weight=2)
        self.d_title = ttk.Label(self.detail, text="", style="Title.TLabel", wraplength=330)
        self.d_title.pack(anchor="w")
        self.d_status = ttk.Label(self.detail, text="Select a game", style="Muted.TLabel", wraplength=330)
        self.d_status.pack(anchor="w", pady=(PAD / 2, PAD))
        self.d_info = ttk.Label(self.detail, text="", wraplength=330, justify="left")
        self.d_info.pack(anchor="w", fill="x")
        self.d_buttons = ttk.Frame(self.detail)
        self.d_buttons.pack(anchor="w", fill="x", pady=(PAD * 1.5, 0))
        self.b_sync = ttk.Button(self.d_buttons, text="Sync", style="Accent.TButton", command=self.sync_selected)
        self.b_push = ttk.Button(self.d_buttons, text="Keep this PC's saves (upload)", command=self.push_selected)
        self.b_pull = ttk.Button(self.d_buttons, text="Use cloud saves (download)", command=self.pull_selected)
        self.b_versions = ttk.Button(self.d_buttons, text="Version history…", command=self.versions_selected)
        self.b_edit = ttk.Button(self.d_buttons, text="Edit folders…", command=self.edit_selected)
        self.b_open = ttk.Button(self.d_buttons, text="Open save folder", command=self.open_selected)
        self.b_remove = ttk.Button(self.d_buttons, text="Remove from list", command=self.remove_selected)
        self.action_buttons = [self.b_sync, self.b_push, self.b_pull, self.b_versions, self.b_edit,
                               self.b_open, self.b_remove]

        # log
        logf = ttk.Frame(panes, padding=(0, PAD, 0, 0))
        panes.add(logf, weight=1)
        ttk.Label(logf, text="Activity", style="Heading.TLabel").pack(anchor="w")
        self.logbox = tk.Text(logf, height=7, wrap="word", state="disabled", relief="flat",
                              background=self.cget("background"), borderwidth=0, highlightthickness=0)
        self.logbox.pack(fill="both", expand=True)
        for tag, color in self.colors.items():
            self.logbox.tag_configure(tag, foreground=color)

        status = ttk.Frame(self, padding=(PAD * 1.5, PAD / 2))
        status.pack(fill="x", side="bottom")
        self.busy_bar = ttk.Progressbar(status, mode="indeterminate", length=140)
        self.busy_label = ttk.Label(status, text="", style="Muted.TLabel")
        self.busy_label.pack(side="left")
        self.show_detail()

    # ---- helpers -------------------------------------------------------
    def log(self, text: str, tag: str = "") -> None:
        self._flush_log_queue()   # keep worker-thread messages (e.g. WireGuard) in order
        self._write_log(text, tag)

    def _flush_log_queue(self) -> None:
        q = getattr(self, "_log_q", None)
        while q is not None:
            try:
                self._write_log(q.get_nowait(), "muted")
            except queue.Empty:
                break

    def _write_log(self, text: str, tag: str = "") -> None:
        self.logbox.configure(state="normal")
        self.logbox.insert("end", time.strftime("%H:%M:%S  "), "muted")
        self.logbox.insert("end", text + "\n", tag)
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self.busy_label.configure(text="Working…")
            self.busy_bar.pack(side="left", padx=(PAD, 0))
            self.busy_bar.start(12)
        else:
            self.busy_bar.stop()
            self.busy_bar.pack_forget()
            self.busy_label.configure(text="")
        state = "disabled" if busy else "normal"
        for b in (self.btn_sync_all, self.btn_refresh, self.btn_scan, self.btn_add):
            b.configure(state=state)
        self.show_detail()

    def _needs_engine(self, fn: Callable) -> None:
        if self.engine is None:
            SettingsDialog(self, first_run=True)
        else:
            fn()

    def selected_games(self) -> list[core.GameConfig]:
        if not self.engine:
            return []
        ids = set(self.tree.selection())
        return [g for g in self.engine.cfg.games if g.id in ids]

    # ---- loading & status ---------------------------------------------
    def reload(self, select: Optional[str] = None, use_vpn: bool = False) -> None:
        try:
            cfg = core.load_config(self.config_path)
        except core.SyncError as e:
            self.engine = None
            self.tree.delete(*self.tree.get_children())
            missing = not self.config_path.exists() or "missing" in str(e)
            if missing:
                self.server_label.configure(text="Not connected")
                self.show()          # may be hidden in the tray; settings need a visible parent
                SettingsDialog(self, first_run=True)
            else:
                self.log(str(e), "bad")
                messagebox.showerror(APP_NAME, f"{e}\n\nFix the file or use Settings.")
            return
        self.engine = core.SyncEngine(cfg)
        self.server_label.configure(text=f"{cfg.device_name}  →  {cfg.server_url}")
        known = {g.id for g in cfg.games}
        self.statuses = {k: v for k, v in self.statuses.items() if k in known}
        self.tree.delete(*self.tree.get_children())
        for g in cfg.games:
            self.tree.insert("", "end", iid=g.id, text=g.name)
            self._render_row(g.id)
        if cfg.games:
            self.empty_hint.place_forget()
        else:
            self.empty_hint.place(relx=0.5, rely=0.4, anchor="center")
        if select and select in known:
            self.tree.selection_set(select)
            self.tree.see(select)
        self.refresh(use_vpn=use_vpn)

    def _render_row(self, gid: str) -> None:
        s = self.statuses.get(gid)
        if s is None:
            values, tag = (STATUS_STYLE["checking"][0], "", "", ""), "muted"
        elif s.get("action") == "error" and s.get("offline"):
            values, tag = ("Offline: WireGuard connects when you sync", "", "", ""), "muted"
        elif s.get("action") == "error":
            values, tag = (f"Error: {s.get('error', '')}", "", "", ""), "bad"
        else:
            text, tag = STATUS_STYLE[s["action"]]
            srv = s.get("server")
            cloud = f"v{srv['version']} · {srv['device']} · {fmt_time(srv['created_at'])}" if srv else "—"
            last = (s.get("last_sync") or {}).get("synced_at", "")[:16].replace("T", " ")
            local = f"{s['local_files']} files" if s.get("path_exists") else "no folder"
            values = (text, local, cloud, last or "never")
        if self.tree.exists(gid):
            self.tree.item(gid, values=values, tags=(tag,))

    def refresh(self, use_vpn: bool = False) -> None:
        """Re-check every game. use_vpn=True for user-initiated checks: connects
        WireGuard first if it's configured and the server isn't reachable directly."""
        if not self.engine:
            return
        session = self._vpn_begin(self.engine) if use_vpn else None
        self._queue_status_checks(self.engine)
        self._vpn_end(session)

    # VPN sessions span several worker tasks; the worker runs tasks in order on one thread.
    def _vpn_begin(self, engine: core.SyncEngine):
        if not engine.cfg.vpn.enabled:
            return None
        session = engine.vpn(log=lambda m: self.worker.post_ui(lambda: self.log(m, "muted")))
        self.worker.submit(session.__enter__, lambda _: None,
                           lambda e: self.log(f"WireGuard: {e}", "bad"))
        return session

    def _vpn_end(self, session) -> None:
        if session is not None:
            self.worker.submit(lambda: session.__exit__(None, None, None), lambda _: None,
                               lambda e: self.log(f"WireGuard: couldn't disconnect: {e}", "bad"))

    def _drain_log_queue(self) -> None:
        self._flush_log_queue()
        self.after(200, self._drain_log_queue)

    def _queue_status_checks(self, engine: core.SyncEngine) -> None:
        for g in engine.cfg.games:
            def work(g=g):
                try:
                    return g.id, engine.status(g)
                except core.SyncError as e:
                    offline = engine.cfg.vpn.enabled and "Cannot reach server" in str(e)
                    return g.id, {"action": "error", "error": str(e), "offline": offline}

            def done(r):
                gid, s = r
                if self.engine is engine:
                    self.statuses[gid] = s
                    self._render_row(gid)
                    self.show_detail()
                    self._notify_status()
            self.worker.submit(work, done)

    def show_detail(self) -> None:
        for b in self.action_buttons:
            b.pack_forget()
        games = self.selected_games()
        if not games:
            self.d_title.configure(text="")
            self.d_status.configure(text="Select a game to see details.\nDouble-click a game to sync it.",
                                    style="Muted.TLabel")
            self.d_info.configure(text="")
            return
        busy = self.worker.pending > 0
        state = "disabled" if busy else "normal"
        if len(games) > 1:
            self.d_title.configure(text=f"{len(games)} games selected")
            self.d_status.configure(text="", style="TLabel")
            self.d_info.configure(text="\n".join(g.name for g in games))
            self.b_sync.configure(text=f"Sync {len(games)} games", state=state)
            self.b_sync.pack(fill="x")
            return
        g = games[0]
        s = self.statuses.get(g.id)
        self.d_title.configure(text=g.name)
        action = s["action"] if s else "checking"
        text, tag = STATUS_STYLE.get(action, ("", "muted"))
        if action == "error":
            text = f"Error: {s.get('error')}"
        elif action == "conflict":
            text = ("Conflict: this PC and the cloud both changed since the last sync "
                    "(or this is the first sync here). Choose which saves to keep.")
        self.d_status.configure(text=text, style={"ok": "Ok.TLabel", "bad": "Bad.TLabel",
                                                  "pending": "Pending.TLabel"}.get(tag, "Muted.TLabel"))
        lines = []
        for loc in g.locations:
            lines.append(f"📁 {loc.path}" + ("" if loc.path.is_dir() else "  (not created yet)"))
            if loc.include:
                lines.append(f"     only: {', '.join(loc.include)}")
        if s and s.get("server"):
            srv = s["server"]
            lines.append(f"\nCloud: v{srv['version']} from {srv['device']}, {fmt_time(srv['created_at'])}")
        if s and s.get("last_sync"):
            lines.append(f"Last synced here: {s['last_sync'].get('synced_at', '')[:16].replace('T', ' ')}")
        self.d_info.configure(text="\n".join(lines))
        self.b_sync.configure(text="Sync", state=state)
        if action == "conflict":
            self.b_pull.configure(state=state)
            self.b_push.configure(state=state)
            self.b_pull.pack(fill="x")
            self.b_push.pack(fill="x", pady=(PAD / 2, 0))
        else:
            self.b_sync.pack(fill="x")
        for b in (self.b_versions, self.b_edit, self.b_open, self.b_remove):
            b.configure(state=state)
            b.pack(fill="x", pady=(PAD / 2, 0))
        if action != "conflict":
            self.b_push.configure(state=state)
            self.b_pull.configure(state=state)
            self.b_push.pack(fill="x", pady=(PAD * 1.5, 0))
            self.b_pull.pack(fill="x", pady=(PAD / 2, 0))

    # ---- actions -------------------------------------------------------
    def _notify_status(self) -> None:
        for fn in list(self.status_listeners):
            try:
                fn(self.statuses)
            except Exception as e:   # a listener must never break the window
                self.log(f"Status listener failed: {e}", "bad")

    def show(self) -> None:
        """Bring the window to the front (also used by the tray icon)."""
        self.deiconify()
        self.lift()
        self.focus_force()
        self.attributes("-topmost", True)
        self.after(200, lambda: self.attributes("-topmost", False))

    def run_sync(self, games: list[core.GameConfig], mode: str = "auto", version: Optional[int] = None,
                 summary: bool = False, on_done: Optional[Callable[[list], None]] = None) -> None:
        engine = self.engine
        if not engine:
            return
        results: list[dict] = []
        session = self._vpn_begin(engine)
        for i, g in enumerate(games):
            def work(g=g):
                try:
                    return engine.sync(g, mode=mode, version=version)
                except core.ConflictError as e:
                    return {"id": g.id, "name": g.name, "action": "conflict", "message": str(e)}
                except core.SyncError as e:
                    return {"id": g.id, "name": g.name, "action": "error", "message": str(e)}

            def done(r, last=(i == len(games) - 1)):
                tag = {"upload": "pending", "download": "pending", "in_sync": "ok", "conflict": "bad",
                       "error": "bad"}.get(r["action"], "")
                self.log(f"{r['name']}: {r['message']}", tag)
                results.append(r)
                if last:
                    if summary:
                        self._summarize(results)
                    if on_done:
                        on_done(results)
            self.worker.submit(work, done)
        if games:
            self._queue_status_checks(engine)   # still inside the VPN session
        self._vpn_end(session)

    def _summarize(self, results: list[dict]) -> None:
        conflicts = [r["name"] for r in results if r["action"] == "conflict"]
        errors = [f"{r['name']}: {r['message']}" for r in results if r["action"] == "error"]
        if conflicts or errors:
            msg = ""
            if conflicts:
                msg += ("These games changed both here and in the cloud. Select each one and choose which "
                        "saves to keep:\n• " + "\n• ".join(conflicts))
            if errors:
                msg += ("\n\n" if msg else "") + "Errors:\n• " + "\n• ".join(errors)
            messagebox.showwarning(APP_NAME, msg, parent=self)
            if conflicts:
                ids = [r["id"] for r in results if r["action"] == "conflict"]
                self.tree.selection_set(ids)
        else:
            up = sum(r["action"] == "upload" for r in results)
            down = sum(r["action"] == "download" for r in results)
            self.log(f"Sync complete: {up} uploaded, {down} downloaded, "
                     f"{len(results) - up - down} already up to date.", "ok")

    def sync_all(self) -> None:
        self._needs_engine(lambda: self.run_sync(self.engine.cfg.games, summary=True)
                           if self.engine.cfg.games else self.scan())

    def sync_selected(self) -> None:
        games = self.selected_games()
        if games:
            self.run_sync(games, summary=True)

    def _confirm_force(self, g: core.GameConfig, mode: str) -> bool:
        s = self.statuses.get(g.id) or {}
        srv = s.get("server")
        cloud = f"cloud v{srv['version']} from {srv['device']} ({fmt_time(srv['created_at'])})" if srv else "nothing"
        if mode == "push":
            return messagebox.askyesno(APP_NAME, f"Upload this PC's saves for {g.name} as the newest cloud "
                                                 f"version?\n\nThe cloud currently has {cloud}. Older versions "
                                                 "stay in version history.", parent=self)
        return messagebox.askyesno(APP_NAME, f"Replace this PC's saves for {g.name} with {cloud}?\n\n"
                                             "This PC's current saves are backed up first.", parent=self)

    def push_selected(self) -> None:
        games = self.selected_games()
        if len(games) == 1 and self._confirm_force(games[0], "push"):
            self.run_sync(games, "push")

    def pull_selected(self) -> None:
        games = self.selected_games()
        if len(games) == 1 and self._confirm_force(games[0], "pull"):
            self.run_sync(games, "pull")

    def versions_selected(self) -> None:
        games = self.selected_games()
        if len(games) == 1:
            VersionsDialog(self, games[0])

    def edit_selected(self) -> None:
        games = self.selected_games()
        if len(games) == 1:
            GameDialog(self, games[0].id)

    def open_selected(self) -> None:
        games = self.selected_games()
        if len(games) == 1:
            open_folder(games[0].locations[0].path)

    def remove_selected(self) -> None:
        games = self.selected_games()
        if len(games) != 1:
            return
        g = games[0]
        if messagebox.askyesno(APP_NAME, f"Remove {g.name} from this PC's list?\n\nNo files are deleted, and "
                                         "the cloud copies stay on the server.", parent=self):
            core.remove_game(self.config_path, g.id)
            self.log(f"Removed {g.name} from the list")
            self.reload()

    def scan(self) -> None:
        self._needs_engine(lambda: ScanDialog(self))


def main() -> None:
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    config = Path(sys.argv[1]) if len(sys.argv) > 1 else core.default_config_path()
    App(config).mainloop()


if __name__ == "__main__":
    main()
