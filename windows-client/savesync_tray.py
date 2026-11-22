#!/usr/bin/env python3
"""SaveSync for Windows: the desktop window plus a system-tray icon.

* The tray icon's colour shows the overall state (green = up to date,
  blue = something to upload/download, orange = conflict, red = error).
* Every few minutes it checks the cloud in the background and shows a
  Windows notification when another device has uploaded newer saves.
* Closing the window hides it to the tray; "Quit SaveSync" in the tray menu exits.
* Only one copy runs: starting it again just brings the window forward.

Command line:
  SaveSync.exe            start (window shown)
  SaveSync.exe --tray     start hidden in the tray (used by "Start with Windows")
"""
from __future__ import annotations

import argparse
import os
import queue
import socket
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

_here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
for _p in (_here, _here.parent / "shared"):
    if (_p / "savesync_core.py").exists():
        sys.path.insert(0, str(_p))
        break

import savesync_core as core  # noqa: E402
import savesync_gui as gui  # noqa: E402
from tray_icons import draw_icon  # noqa: E402

try:
    import pystray
except Exception:  # pragma: no cover - only missing in broken installs
    pystray = None

APP_NAME = "SaveSync"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_TRAY = {"check_minutes": 15, "notify": True, "hint_shown": False}


# --------------------------------------------------------------------------
# Status summary
# --------------------------------------------------------------------------

def summarize(statuses: dict, game_ids: list[str]) -> tuple[str, str]:
    """(icon state, one-line summary) for the games currently configured."""
    if not game_ids:
        return "idle", "No games set up yet"
    known = [statuses[g] for g in game_ids if g in statuses]
    if len(known) < len(game_ids):
        return "busy", "Checking…"
    if all(s.get("offline") for s in known):
        return "idle", "Offline: WireGuard connects when you sync"
    counts: dict[str, int] = {}
    for s in known:
        counts[s.get("action", "error")] = counts.get(s.get("action", "error"), 0) + 1
    if counts.get("error"):
        return "error", f"{counts['error']} game(s) couldn't be checked"
    parts = []
    if counts.get("conflict"):
        parts.append(f"{counts['conflict']} conflict(s)")
    if counts.get("download"):
        parts.append(f"{counts['download']} to download")
    if counts.get("upload"):
        parts.append(f"{counts['upload']} to upload")
    if counts.get("conflict"):
        return "conflict", ", ".join(parts)
    if parts:
        return "pending", ", ".join(parts)
    return "ok", f"All {len(game_ids)} game(s) up to date"


# --------------------------------------------------------------------------
# Start with Windows (per-user Run key; only written when the user ticks it)
# --------------------------------------------------------------------------

def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --tray'
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    return f'"{exe}" "{Path(__file__).resolve()}" --tray'


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if enabled:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------
# Single instance: a lock file plus a localhost socket that accepts "show"
# --------------------------------------------------------------------------

class SingleInstance:
    def __init__(self, data_dir: Path):
        self.lock = core.SyncLock(data_dir / "tray.lock", timeout=0)
        self.port_file = data_dir / "tray.port"
        self._sock: Optional[socket.socket] = None

    def acquire(self) -> bool:
        try:
            self.lock.__enter__()
            return True
        except core.SyncError:
            return False

    def serve(self, on_show: Callable[[], None]) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))          # loopback only
        self._sock.listen(4)
        core.write_private(self.port_file, str(self._sock.getsockname()[1]))

        def loop():
            while True:
                try:
                    conn, _ = self._sock.accept()
                except OSError:
                    return
                with conn:
                    conn.settimeout(2)
                    try:
                        if conn.recv(16).strip() == b"show":   # the only command; nothing else is accepted
                            on_show()
                    except OSError:
                        pass
        threading.Thread(target=loop, name="single-instance", daemon=True).start()

    def signal_existing(self) -> bool:
        try:
            port = int(self.port_file.read_text().strip())
            with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
                c.sendall(b"show\n")
            return True
        except (OSError, ValueError):
            return False

    def release(self) -> None:
        if self._sock:
            self._sock.close()
        self.lock.__exit__(None, None, None)


# --------------------------------------------------------------------------
# Tray controller
# --------------------------------------------------------------------------

class TrayApp:
    def __init__(self, app: gui.App, icon_factory: Optional[Callable] = None):
        self.app = app
        self.q: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self.notified: set = set()
        self.pending_notes: list[str] = []
        self._note_job = None
        self._check_job = None
        self.state, self.summary = "idle", "Starting…"
        self.syncing = False
        app.status_listeners.append(self.on_status)
        app.protocol("WM_DELETE_WINDOW", self.hide_window)
        factory = icon_factory or (pystray.Icon if pystray else None)
        self.icon = factory(APP_NAME, draw_icon("idle"), f"{APP_NAME}: starting…", menu=self._menu()) \
            if factory else None
        app.after(150, self._poll_queue)
        self._schedule_check()

    # ---- settings (stored under "tray" in config.json) -----------------
    def settings(self) -> dict:
        try:
            raw = core.read_raw_config(self.app.config_path)
        except core.SyncError:
            raw = {}
        t = raw.get("tray") if isinstance(raw.get("tray"), dict) else {}
        return {**DEFAULT_TRAY, **t}

    def save_setting(self, **kv) -> None:
        try:
            raw = core.read_raw_config(self.app.config_path)
        except core.SyncError:
            raw = {}
        tray = raw.get("tray") if isinstance(raw.get("tray"), dict) else {}
        tray.update(kv)
        raw["tray"] = tray
        core.write_raw_config(self.app.config_path, raw)

    # ---- menu (pystray calls these on its own thread) --------------------
    def _menu(self):
        if pystray is None:
            return None
        M = pystray.MenuItem
        run = self._on_tk   # hop to the Tk thread for anything that touches the UI
        return pystray.Menu(
            M(lambda item: self.summary, None, enabled=False),
            pystray.Menu.SEPARATOR,
            M("Open SaveSync", run(self.show_window), default=True),
            M("Sync all now", run(self.sync_all)),
            M("Check for changes now", run(self.check_now)),
            pystray.Menu.SEPARATOR,
            M("Notify me about newer cloud saves", run(self.toggle_notify),
              checked=lambda item: bool(self.settings()["notify"])),
            M("Start with Windows", run(self.toggle_autostart),
              checked=lambda item: autostart_enabled(), visible=os.name == "nt"),
            pystray.Menu.SEPARATOR,
            M("Quit SaveSync", run(self.quit)),
        )

    def _on_tk(self, fn: Callable[[], None]):
        return lambda icon=None, item=None: self.q.put(fn)

    def _poll_queue(self) -> None:
        try:
            while True:
                fn = self.q.get_nowait()
                try:
                    fn()
                except Exception as e:
                    self.app.log(f"Tray action failed: {e}", "bad")
        except queue.Empty:
            pass
        if self.app.winfo_exists():
            self.app.after(150, self._poll_queue)

    # ---- icon & notifications ------------------------------------------
    def _set_icon(self, state: str, summary: str) -> None:
        if (state, summary) == (self.state, self.summary):
            return
        self.state, self.summary = state, summary
        if self.icon is not None:
            self.icon.icon = draw_icon(state)
            self.icon.title = f"{APP_NAME}: {summary}"[:127]   # Windows tooltip limit
            try:
                self.icon.update_menu()
            except Exception:
                pass

    def notify(self, message: str, title: str = APP_NAME) -> None:
        if self.icon is not None:
            try:
                self.icon.notify(message[:255], title[:63])
            except Exception:
                pass
        self.app.log(f"{title}: {message}")

    def on_status(self, statuses: dict) -> None:
        engine = self.app.engine
        games = engine.cfg.games if engine else []
        if not self.syncing:
            self._set_icon(*summarize(statuses, [g.id for g in games]))
        if not self.settings()["notify"]:
            return
        names = {g.id: g.name for g in games}
        for gid, s in statuses.items():
            srv = s.get("server") or {}
            action = s.get("action")
            if action in ("download", "conflict") and srv:
                key = (gid, action, srv.get("version"))
                if key in self.notified:
                    continue
                self.notified.add(key)
                if action == "download":
                    self.pending_notes.append(f"{names.get(gid, gid)} (from {srv.get('device', 'another device')})")
                else:
                    self.pending_notes.append(f"{names.get(gid, gid)}: conflict, choose which saves to keep")
        if self.pending_notes:
            # statuses arrive one game at a time; send one combined notification
            if self._note_job:
                self.app.after_cancel(self._note_job)
            self._note_job = self.app.after(1500, self._flush_notes)

    def _flush_notes(self) -> None:
        self._note_job = None
        notes, self.pending_notes = self.pending_notes, []
        if notes:
            title = "Saves need attention" if any("conflict" in n for n in notes) else "Newer cloud saves"
            self.notify("\n".join(notes[:4]) + (f"\n…and {len(notes) - 4} more" if len(notes) > 4 else ""), title)

    # ---- periodic checks -------------------------------------------------
    def _schedule_check(self) -> None:
        minutes = max(1, int(self.settings().get("check_minutes") or 15))
        self._check_job = self.app.after(minutes * 60_000, self._periodic)

    def _periodic(self) -> None:
        if self.app.engine and self.app.worker.pending == 0 and not self.syncing:
            self.app.refresh()
        self._schedule_check()

    def check_now(self) -> None:
        self.app.reload(use_vpn=True)   # re-reads config too; user-initiated, so WireGuard may connect

    # ---- actions -----------------------------------------------------------
    def sync_all(self) -> None:
        engine = self.app.engine
        if engine is None or not engine.cfg.games:
            self.show_window()
            return
        self.syncing = True
        self._set_icon("busy", "Syncing…")
        self.app.run_sync(engine.cfg.games, on_done=self._after_sync)

    def _after_sync(self, results: list[dict]) -> None:
        self.syncing = False
        up = sum(r["action"] == "upload" for r in results)
        down = sum(r["action"] == "download" for r in results)
        conflicts = [r["name"] for r in results if r["action"] == "conflict"]
        errors = [f"{r['name']}: {r['message']}" for r in results if r["action"] == "error"]
        if conflicts:
            self.notify("Choose which saves to keep for: " + ", ".join(conflicts) +
                        ". Open SaveSync from the tray.", "Sync needs a decision")
        elif errors:
            self.notify("\n".join(errors[:3]), "Sync failed")
        else:
            self.notify(f"{up} uploaded, {down} downloaded, {len(results) - up - down} already up to date.",
                        "Sync complete")

    def show_window(self) -> None:
        self.app.show()

    def hide_window(self) -> None:
        self.app.withdraw()
        if self.icon is None:          # no tray available: closing means quitting
            self.quit()
            return
        if not self.settings()["hint_shown"]:
            self.notify("SaveSync is still running here. Right-click the icon for options, or choose Quit.",
                        "Still running in the tray")
            self.save_setting(hint_shown=True)

    def toggle_notify(self) -> None:
        self.save_setting(notify=not self.settings()["notify"])
        if self.icon is not None:
            self.icon.update_menu()

    def toggle_autostart(self) -> None:
        try:
            set_autostart(not autostart_enabled())
        except OSError as e:
            self.notify(f"Couldn't change the startup setting: {e}")
        if self.icon is not None:
            self.icon.update_menu()

    def quit(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        self.app.destroy()

    def run(self) -> None:
        if self.icon is not None:
            if sys.platform == "darwin":
                # macOS needs the tray on the main thread, which Tk owns: run window-only.
                self.icon = None
            else:
                self.icon.run_detached()
        self.app.mainloop()


# --------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="SaveSync")
    p.add_argument("--tray", action="store_true", help="start hidden in the system tray")
    p.add_argument("--config", type=Path, default=None)
    args = p.parse_args(argv)
    config_path = args.config or core.default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)

    instance = SingleInstance(config_path.parent)
    if not instance.acquire():
        instance.signal_existing()   # already running: bring that window forward
        return 0

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    app = gui.App(config_path)
    if args.tray and config_path.exists():
        app.withdraw()
    tray = TrayApp(app)
    instance.serve(lambda: tray.q.put(tray.show_window))
    try:
        tray.run()
    finally:
        instance.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
