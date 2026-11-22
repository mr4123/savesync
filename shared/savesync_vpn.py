r"""Bring a WireGuard tunnel up for the duration of a sync, then take it down.

Used through ``SyncEngine.vpn()`` around user-initiated operations (sync, push,
pull, version history, scanning). Background checks never connect the VPN.

Behaviour
  * mode "when_needed" (default): if the server answers directly (e.g. you're
    at home), the tunnel is left alone. Otherwise it is connected first.
  * mode "always": connect for every operation.
  * A tunnel that was already up before SaveSync touched it is never taken down.
  * Several SaveSync processes (tray app, Playnite's CLI calls, the Deck
    plugin) share the tunnel: a small state file records which processes are
    using it, and only the last one out disconnects.

Platforms (both drive the VPN you already have; nothing is imported or copied)
  * Windows: a tunnel already imported into the official WireGuard app. Turning a
    tunnel on/off means installing/removing its Windows service, which needs admin
    rights, so ``vpn-setup.ps1`` (run once as administrator) registers two scheduled
    tasks that run exactly what the app's Activate/Deactivate do:
      wireguard.exe /installtunnelservice "...\Data\Configurations\<name>.conf.dpapi"
      wireguard.exe /uninstalltunnelservice <name>
    SaveSync triggers them without a UAC prompt.
  * Linux / Steam Deck: a VPN connection in NetworkManager (Desktop Mode's network
    settings), switched with ``nmcli``. If SteamOS refuses the plugin, ``vpn-setup.sh``
    (once, with sudo) adds a polkit rule allowing the deck user to switch it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Optional

import savesync_core as core

TASK_UP = "SaveSync VPN Up"
TASK_DOWN = "SaveSync VPN Down"
STATE_FILE = "vpn-state.json"


def _clean_env() -> dict:
    """Environment for system tools. Decky's bundled Python sets LD_LIBRARY_PATH to its
    own libraries, which breaks programs like nmcli; restore the original."""
    env = dict(os.environ)
    if os.name != "nt":
        orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if orig:
            env["LD_LIBRARY_PATH"] = orig
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def _run(cmd: list[str], timeout: float = 30) -> subprocess.CompletedProcess:
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000   # CREATE_NO_WINDOW
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_clean_env(), **kwargs)
    except FileNotFoundError:
        raise core.SyncError(f"'{cmd[0]}' was not found on this system") from None
    except subprocess.TimeoutExpired:
        raise core.SyncError(f"'{cmd[0]}' took too long to respond") from None


def _wait(cond: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.5)
    return cond()


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------

class WindowsWireGuard:
    """WireGuard for Windows: tunnel "x" runs as service "WireGuardTunnel$x"."""

    def __init__(self, tunnel: str):
        self.tunnel = tunnel
        self.service = f"WireGuardTunnel${tunnel}"

    def is_up(self) -> bool:
        r = _run(["sc.exe", "query", self.service], timeout=10)
        return r.returncode == 0 and bool(re.search(r"STATE\s*:\s*4\b|RUNNING", r.stdout))

    def up(self) -> None:
        r = _run(["schtasks.exe", "/Run", "/TN", TASK_UP], timeout=20)
        if r.returncode != 0:
            raise core.SyncError(
                "SaveSync isn't allowed to switch WireGuard on this PC yet. Run windows-client\\vpn-setup.ps1 "
                "as administrator once (see the README).")
        if not _wait(self.is_up, 20):
            configured = windows_configured_tunnel()
            hint = (f" vpn-setup.ps1 was set up for '{configured}'; use that name in Settings or run it again."
                    if configured and configured != self.tunnel else "")
            raise core.SyncError(f"The WireGuard tunnel '{self.tunnel}' didn't start.{hint}")

    def down(self) -> None:
        _run(["schtasks.exe", "/Run", "/TN", TASK_DOWN], timeout=20)
        _wait(lambda: not self.is_up(), 20)


class NetworkManagerWireGuard:
    """NetworkManager connection (SteamOS, most Linux desktops)."""

    def __init__(self, tunnel: str):
        self.tunnel = tunnel
        self.nmcli = shutil.which("nmcli") or "/usr/bin/nmcli"

    def is_up(self) -> bool:
        r = _run([self.nmcli, "-t", "-f", "NAME", "connection", "show", "--active"], timeout=15)
        return r.returncode == 0 and self.tunnel in [_nm_unescape(line) for line in r.stdout.splitlines()]

    def up(self) -> None:
        r = _run([self.nmcli, "connection", "up", "id", self.tunnel], timeout=60)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip()
            low = msg.lower()
            if "not authorized" in low or "insufficient privileges" in low or "permission" in low:
                raise core.SyncError(
                    "SteamOS isn't letting SaveSync switch your VPN yet. In Desktop Mode, open Konsole and run "
                    "once: sudo ~/homebrew/plugins/SaveSync/vpn-setup.sh")
            if "unknown connection" in low or "no such connection" in low or "not found" in low:
                raise core.SyncError(
                    f"There's no VPN connection named '{self.tunnel}' any more. Pick it again in SaveSync's "
                    "Server settings.")
            raise core.SyncError(f"Couldn't connect the VPN '{self.tunnel}': {msg[:300]}")

    def down(self) -> None:
        _run([self.nmcli, "connection", "down", "id", self.tunnel], timeout=30)


def _nm_unescape(field: str) -> str:
    """nmcli -t escapes ':' and '\\' inside fields with a backslash."""
    out, i = [], 0
    while i < len(field):
        if field[i] == "\\" and i + 1 < len(field):
            out.append(field[i + 1])
            i += 2
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _nm_split(line: str) -> list[str]:
    parts, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i:i + 2])
            i += 2
            continue
        if c == ":":
            parts.append(_nm_unescape("".join(cur)))
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append(_nm_unescape("".join(cur)))
    return parts


def list_vpn_connections() -> list[dict]:
    """VPN connections NetworkManager already has (WireGuard and VPN-plugin types), for a picker."""
    if os.name == "nt":
        return []
    nmcli = shutil.which("nmcli") or "/usr/bin/nmcli"
    if not os.path.exists(nmcli):
        raise core.SyncError("NetworkManager (nmcli) wasn't found on this device")
    r = _run([nmcli, "-t", "-f", "NAME,TYPE,ACTIVE", "connection", "show"], timeout=15)
    if r.returncode != 0:
        raise core.SyncError(f"Couldn't list network connections: {(r.stderr or r.stdout).strip()[:200]}")
    out = []
    for line in r.stdout.splitlines():
        f = _nm_split(line)
        if len(f) >= 3 and f[1] in ("wireguard", "vpn"):
            out.append({"name": f[0], "type": f[1], "active": f[2] == "yes"})
    return out


def windows_configured_tunnel() -> Optional[str]:
    """The tunnel vpn-setup.ps1 was set up for, read from its scheduled task (None if not set up)."""
    if os.name != "nt":
        return None
    try:
        r = _run(["schtasks.exe", "/Query", "/TN", TASK_UP, "/XML"], timeout=15)
    except core.SyncError:
        return None
    if r.returncode != 0:
        return None
    m = re.search(r"/installtunnelservice\s+(?:&quot;|\")?(.*?)(?:&quot;|\")?\s*</Arguments>", r.stdout, re.S)
    if not m:
        return None
    name = re.sub(r"\.conf(\.dpapi)?$", "", re.split(r"[\\/]", m.group(1).strip())[-1])
    return name if core.TUNNEL_NAME_RE.match(name) else None


def default_backend(tunnel: str):
    return WindowsWireGuard(tunnel) if os.name == "nt" else NetworkManagerWireGuard(tunnel)


# --------------------------------------------------------------------------
# Which SaveSync processes are using the tunnel
# --------------------------------------------------------------------------

def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.GetLastError() == 5                 # access denied: it exists
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259                          # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class VpnSession:
    def __init__(self, vpn: core.VpnConfig, data_dir: Path, client: core.ServerClient,
                 backend=None, log: Optional[Callable[[str], None]] = None, pid: Optional[int] = None):
        self.vpn = vpn
        self.data_dir = Path(data_dir)
        self.client = client
        self.backend = backend or default_backend(vpn.tunnel)
        self.log = log or (lambda m: None)
        self.pid = pid or os.getpid()
        self._entered = False

    # state ------------------------------------------------------------------
    def _lock(self) -> core.SyncLock:
        return core.SyncLock(self.data_dir / "vpn.lock", timeout=120)

    def _load(self) -> dict:
        try:
            st = json.loads((self.data_dir / STATE_FILE).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            st = {}
        holders = [int(p) for p in st.get("holders", []) if isinstance(p, int)]
        return {"ours": bool(st.get("ours", False)), "holders": [p for p in holders if pid_alive(p)]}

    def _save(self, st: dict) -> None:
        core.write_private(self.data_dir / STATE_FILE, json.dumps(st))

    def _wait_reachable(self) -> bool:
        return _wait(lambda: self.client.reachable(timeout=3), self.vpn.connect_timeout)

    # context manager ----------------------------------------------------------
    def __enter__(self) -> "VpnSession":
        with self._lock():
            st = self._load()
            if not st["holders"]:                 # first SaveSync user of the tunnel
                up_now = self.backend.is_up()
                if not up_now:
                    st["ours"] = False
                need = self.vpn.mode == "always" or not self.client.reachable(timeout=3)
                if need and not up_now:
                    self.log(f"Connecting VPN ({self.vpn.tunnel})…")
                    self.backend.up()
                    st["ours"] = True
                    self._save(st)                # recorded first, so a crash still gets cleaned up later
                    if not self._wait_reachable():
                        try:
                            self.backend.down()
                        finally:
                            st["ours"] = False
                            self._save(st)
                        raise core.SyncError(
                            f"Connected VPN '{self.vpn.tunnel}', but the server still isn't reachable at "
                            f"{self.client.base_url}. Check the tunnel's AllowedIPs include your server.")
                    self.log("VPN connected")
            st["holders"].append(self.pid)
            self._save(st)
            self._entered = True
        return self

    def __exit__(self, *exc) -> bool:
        if not self._entered:
            return False
        self._entered = False
        with self._lock():
            st = self._load()
            if self.pid in st["holders"]:
                st["holders"].remove(self.pid)
            if not st["holders"] and st["ours"]:
                try:
                    if self.backend.is_up():
                        self.log(f"Disconnecting VPN ({self.vpn.tunnel})")
                        self.backend.down()
                finally:
                    st["ours"] = False
            self._save(st)
        return False


def test_connection(vpn: core.VpnConfig, data_dir: Path, client: core.ServerClient, backend=None) -> str:
    """Connect (even if the server is reachable directly), check the server, disconnect."""
    if not (vpn.tunnel or "").strip():
        raise core.SyncError("Choose or enter your VPN tunnel first")
    backend = backend or default_backend(vpn.tunnel)
    was_up = backend.is_up()
    with VpnSession(replace(vpn, enabled=True, mode="always"), data_dir, client, backend=backend):
        if not client.reachable(timeout=5):
            raise core.SyncError(f"The tunnel is up, but the server isn't reachable at {client.base_url}")
    if was_up:
        return f"VPN '{vpn.tunnel}' was already connected and the server is reachable through it."
    return f"Connected VPN '{vpn.tunnel}', reached the server, and disconnected again. It works."
