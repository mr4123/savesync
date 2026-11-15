"""SaveSync detection: find save folders of installed games on Windows and Linux.

Uses the Ludusavi community manifest (served, compacted, by the SaveSync
server) purely as data: "game X keeps saves at <winAppData>/Foo/Saves".

The key idea for Windows <-> Proton portability: every save location gets a
device-independent *name* derived from the manifest pattern text, e.g.
    "<winAppData>/StardewValley/Saves"  ->  location "winAppData_StardewValley_Saves"
The archive stores files under that name, and each device maps the name to
its own folder: C:/Users/me/AppData/Roaming/StardewValley/Saves on the PC,
.../compatdata/<id>/pfx/drive_c/users/steamuser/AppData/Roaming/StardewValley/Saves
on the Deck. No absolute paths are ever stored in an archive.

Where we look
  Windows: the current user's AppData/Documents/etc. and common game folders.
  Linux / Steam Deck: every Wine/Proton prefix we can find (Steam compatdata on
  all libraries incl. SD cards, Heroic, Lutris, Bottles, ~/.wine) mapped to the
  Windows locations inside it, plus native Linux paths (~/.config, ~/.local/share).

Standard library only.
"""
from __future__ import annotations

import fnmatch
import gzip
import hashlib
import io
import json
import os
import re
import string
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

import savesync_core as core

PATTERN_RE = re.compile(r"^<([A-Za-z]+)>(.*)$")
GLOB_RE = re.compile(r"[*?\[]|<[A-Za-z]+>")
FILE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,5}$")
MAX_MANIFEST_JSON = 256 * 1024 * 1024


def pattern_ok(pattern) -> bool:
    """Manifest entries come from the network: never let one escape its anchor folder."""
    if not isinstance(pattern, str) or "\x00" in pattern or "\\" in pattern or len(pattern) > 1024:
        return False
    segs = pattern.split("/")
    return not any(seg in ("..", "~") or ":" in seg for seg in segs)


MS_STORE_RE = re.compile(r"^<(winLocalAppData|winProgramData)>/Packages/", re.I)

# Folders too generic to ever sync as a whole (lowercase).
GENERIC_DIRS = {
    "appdata", "local", "locallow", "roaming", "documents", "my documents", "my games",
    "saved games", "savedgames", "library", "application support", ".config", ".local",
    "share", "games", "saves", "savegames", "save", "users", "public", "programdata",
    "packages", "unity3d", "temp", "documents and settings", "steam", "userdata",
}


# --------------------------------------------------------------------------
# Filesystem helpers (case-insensitive, cached; Wine prefixes are case-sensitive
# on disk but Windows games and the manifest are not)
# --------------------------------------------------------------------------

class FS:
    def __init__(self):
        self._ls: dict[str, dict[str, str]] = {}

    def entries(self, d: Path) -> dict[str, str]:
        key = str(d)
        if key not in self._ls:
            try:
                self._ls[key] = {n.lower(): n for n in os.listdir(d)}
            except OSError:
                self._ls[key] = {}
        return self._ls[key]

    def child(self, d: Path, name: str) -> Optional[Path]:
        actual = self.entries(d).get(name.lower())
        return d / actual if actual is not None else None

    def resolve(self, base: Path, parts: Iterable[str]) -> tuple[Path, bool]:
        """Walk parts case-insensitively. Returns (path with real casing where it exists, exists)."""
        cur, exists = base, os.path.isdir(base)
        for part in parts:
            nxt = self.child(cur, part) if exists else None
            if nxt is None:
                exists = False
                cur = cur / part
            else:
                cur = nxt
        return cur, exists and os.path.exists(cur)


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------

class _Trie:
    __slots__ = ("children", "games")

    def __init__(self):
        self.children: dict[str, _Trie] = {}
        self.games: set[str] = set()


class Manifest:
    """Indexes the manifest so a scan only evaluates games whose folders exist."""

    def __init__(self, data: dict):
        games = data.get("games") if isinstance(data, dict) else None
        if not isinstance(games, dict):
            raise core.SyncError("Game database is malformed")
        # keep only well-formed entries with safe patterns
        self.games: dict[str, dict] = {}
        for name, g in games.items():
            if not isinstance(name, str) or not isinstance(g, dict) or not isinstance(g.get("f"), list):
                continue
            files = [[p, o] for p, o in (e for e in g["f"] if isinstance(e, list) and len(e) == 2)
                     if pattern_ok(p) and (o is None or (isinstance(o, list) and all(isinstance(x, str) for x in o)))]
            if files:
                self.games[name[:200]] = {"f": files,
                                          "i": [d for d in g.get("i", []) if isinstance(d, str) and pattern_ok(d)
                                                and "/" not in d and d not in ("", ".")],
                                          "s": g.get("s") if isinstance(g.get("s"), int) else None}
        self.tries: dict[str, _Trie] = {}
        self.by_install: dict[str, set[str]] = {}
        self.slow: set[str] = set()
        for name, g in self.games.items():
            for pattern, _oses in g["f"]:
                m = PATTERN_RE.match(pattern)
                if not m:
                    continue
                ph, rest = m.group(1), m.group(2)
                if ph == "base":
                    for d in g.get("i", []):
                        self.by_install.setdefault(d.lower(), set()).add(name)
                    continue
                if ph == "root" or (rest and not rest.startswith("/")):
                    self.slow.add(name)
                    continue
                node = self.tries.setdefault(ph, _Trie())
                parts = [p for p in rest.split("/") if p]
                static = []
                for p in parts:
                    if GLOB_RE.search(p):
                        break
                    static.append(p)
                if not static:
                    self.slow.add(name)
                    continue
                for p in static:
                    node = node.children.setdefault(p.lower(), _Trie())
                node.games.add(name)

    @classmethod
    def from_gzip(cls, blob: bytes) -> "Manifest":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(blob)) as f:
                raw = f.read(MAX_MANIFEST_JSON + 1)
            if len(raw) > MAX_MANIFEST_JSON:
                raise core.SyncError("Game database is unexpectedly large")
            return cls(json.loads(raw))
        except (OSError, EOFError, ValueError) as e:
            raise core.SyncError(f"Game database is corrupt: {e}") from None


def fetch_manifest(cfg: core.Config, client: core.ServerClient, log: Callable[[str], None] = print) -> Manifest:
    """Download the manifest from the server (cached locally, revalidated by ETag)."""
    cache = cfg.data_dir / "manifest.json.gz"
    etag_file = cfg.data_dir / "manifest.etag"
    etag = etag_file.read_text().strip() if cache.exists() and etag_file.exists() else None
    try:
        blob, new_etag = client.manifest(etag)
        if blob is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(blob)
            etag_file.write_text(new_etag or "")
    except core.SyncError as e:
        if not cache.exists():
            raise
        log(f"Using cached game database ({e})")
    return Manifest.from_gzip(cache.read_bytes())


# --------------------------------------------------------------------------
# Scan contexts: one per Windows user / Wine prefix / native Linux home
# --------------------------------------------------------------------------

@dataclass
class Context:
    label: str
    os: str                                   # which manifest entries apply: "windows" | "linux"
    roots: dict[str, Path]                    # placeholder -> folder
    install_roots: list[Path] = field(default_factory=list)   # where <base> = <root>/<installDir> is searched
    game_roots: list[Path] = field(default_factory=list)      # installs here count as "installed" on their own
    user: str = ""
    steam_appid: Optional[str] = None         # a Steam game's own compatdata prefix
    hint: Optional[str] = None                # e.g. Heroic prefix folder name / shortcut name


def _win_known_folder(guid: str) -> Optional[str]:
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]
        u = uuid.UUID(guid)
        g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        p = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p)) == 0:
            value = p.value
            ctypes.windll.ole32.CoTaskMemFree(p)
            return value
    except Exception:
        pass
    return None


def _steam_libraries(steam_roots: Iterable[Path]) -> list[Path]:
    libs: list[Path] = []
    seen = set()
    for root in steam_roots:
        steamapps = root / "steamapps"
        if not steamapps.is_dir():
            continue
        cands = [steamapps]
        try:
            vdf = (steamapps / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
            cands += [Path(p.replace("\\\\", "\\")) / "steamapps" for p in re.findall(r'"path"\s+"([^"]+)"', vdf)]
        except OSError:
            pass
        for c in cands:
            try:
                key = str(c.resolve()).lower()
            except OSError:
                continue
            if key not in seen and c.is_dir():
                seen.add(key)
                libs.append(c)
    return libs


def _steam_appids(libs: Iterable[Path]) -> set[str]:
    ids = set()
    for lib in libs:
        try:
            for f in os.listdir(lib):
                m = re.match(r"appmanifest_(\d+)\.acf$", f)
                if m:
                    ids.add(m.group(1))
        except OSError:
            pass
    return ids


def _shortcut_names(steam_roots: Iterable[Path]) -> dict[str, str]:
    """Non-Steam shortcut appid (as used for compatdata folders) -> name, from shortcuts.vdf."""
    names: dict[str, str] = {}
    for root in steam_roots:
        for vdf in (root / "userdata").glob("*/config/shortcuts.vdf"):
            try:
                data = vdf.read_bytes()
            except OSError:
                continue
            appid = None
            for m in re.finditer(rb"\x02appid\x00(.{4})|\x01appname\x00([^\x00]*)\x00", data, re.I | re.S):
                if m.group(1) is not None:
                    appid = str(int.from_bytes(m.group(1), "little"))
                elif appid is not None:
                    names[appid] = m.group(2).decode("utf-8", errors="replace")
                    appid = None
    return names


def windows_contexts(extra_install_roots: Iterable[str] = ()) -> tuple[list[Context], set[str]]:
    env = os.environ
    home = Path(env.get("USERPROFILE", str(Path.home())))
    docs = _win_known_folder("FDD39AD0-238F-46AF-ADB4-6C85480369C7") or str(home / "Documents")
    roots = {
        "home": home,
        "winAppData": Path(env.get("APPDATA", home / "AppData/Roaming")),
        "winLocalAppData": Path(env.get("LOCALAPPDATA", home / "AppData/Local")),
        "winDocuments": Path(docs),
        "winPublic": Path(env.get("PUBLIC", "C:/Users/Public")),
        "winProgramData": Path(env.get("PROGRAMDATA", "C:/ProgramData")),
        "winDir": Path(env.get("WINDIR", "C:/Windows")),
    }
    game_roots = [home / "Games", home / "Games/Heroic", roots["winAppData"] / "itch/apps"]
    for letter in string.ascii_uppercase:
        drive = Path(f"{letter}:/")
        if not drive.exists():
            continue
        game_roots += [drive / "Games", drive / "GOG Games", drive / "Epic Games",
                       drive / "Program Files/Epic Games", drive / "Program Files (x86)/GOG Galaxy/Games",
                       drive / "Program Files/GOG Galaxy/Games"]
    game_roots += [Path(core.expand_path(p)) for p in extra_install_roots]
    install_roots = game_roots + [Path(env.get("ProgramFiles", "C:/Program Files")),
                                  Path(env.get("ProgramFiles(x86)", "C:/Program Files (x86)"))]

    steam_roots = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam_roots.append(Path(winreg.QueryValueEx(k, "SteamPath")[0]))
    except Exception:
        pass
    steam_roots.append(Path(env.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam")
    steam_ids = _steam_appids(_steam_libraries(steam_roots))

    ctx = Context("Windows", "windows", roots,
                  install_roots=[p for p in install_roots if p.is_dir()],
                  game_roots=[p for p in game_roots if p.is_dir()],
                  user=env.get("USERNAME", home.name))
    return [ctx], steam_ids


def _prefix_contexts(drive_c: Path, label: str, linux_install_roots: list[Path], **kw) -> list[Context]:
    users = drive_c / "users"
    out = []
    try:
        names = sorted(n for n in os.listdir(users) if n.lower() != "public" and (users / n).is_dir())
    except OSError:
        return out
    if "steamuser" in names:      # Proton: one real user
        names = ["steamuser"]
    for user in names:
        uhome = users / user
        fs = FS()
        docs = fs.child(uhome, "Documents") or fs.child(uhome, "My Documents") or uhome / "Documents"
        appdata = fs.child(uhome, "AppData") or uhome / "AppData"
        roots = {
            "home": uhome,
            "winAppData": fs.child(appdata, "Roaming") or appdata / "Roaming",
            "winLocalAppData": fs.child(appdata, "Local") or appdata / "Local",
            "winDocuments": docs,
            "winPublic": users / "Public",
            "winProgramData": fs.child(drive_c, "ProgramData") or drive_c / "ProgramData",
            "winDir": fs.child(drive_c, "windows") or drive_c / "windows",
        }
        inside = [p for p in (drive_c / "Program Files", drive_c / "Program Files (x86)",
                              drive_c / "Games", drive_c / "GOG Games") if p.is_dir()]
        out.append(Context(label + ("" if len(names) == 1 else f" ({user})"), "windows", roots,
                           install_roots=inside + linux_install_roots, game_roots=inside, user=user, **kw))
    return out


def linux_contexts(home: Optional[str] = None, extra_install_roots: Iterable[str] = (),
                   extra_prefixes: Iterable[str] = ()) -> tuple[list[Context], set[str]]:
    h = Path(home or os.path.expanduser("~"))
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or h / ".local/share")
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or h / ".config")
    if home:  # running as another user (Decky): don't trust our own XDG vars
        xdg_data, xdg_config = h / ".local/share", h / ".config"

    linux_games = [p for p in (h / "Games", h / "Games/Heroic", h / "Games/Heroic/GOG",
                               h / "Games/Heroic/Epic", h / "Games/Lutris")
                   if p.is_dir()] + [core.expand_path(p, str(h)) for p in extra_install_roots]

    steam_roots = [p for p in (xdg_data / "Steam", h / ".steam/steam", h / ".steam/root",
                               h / ".var/app/com.valvesoftware.Steam/.local/share/Steam") if p.is_dir()]
    libs = _steam_libraries(steam_roots)
    for media in (Path("/run/media"), Path("/media")):          # SD cards / USB drives
        for pat in ("*/steamapps", "*/*/steamapps", "*/SteamLibrary/steamapps", "*/*/SteamLibrary/steamapps"):
            for lib in media.glob(pat):
                if lib.is_dir() and all(lib.resolve() != l.resolve() for l in libs):
                    libs.append(lib)
    steam_ids = _steam_appids(libs)
    shortcuts = _shortcut_names(steam_roots)

    def tilde(p: Path) -> str:
        s = str(p)
        return "~" + s[len(str(h)):] if s.startswith(str(h)) else s

    contexts = [Context("Linux (native)", "linux",
                        {"home": h, "xdgData": xdg_data, "xdgConfig": xdg_config},
                        install_roots=linux_games, game_roots=linux_games, user=h.name)]

    seen: set[str] = set()

    def add_prefix(drive_c: Path, label: str, **kw):
        try:
            key = str(drive_c.resolve())
        except OSError:
            return
        if key in seen or not drive_c.is_dir():
            return
        seen.add(key)
        contexts.extend(_prefix_contexts(drive_c, label, linux_games, **kw))

    for lib in libs:
        compat = lib / "compatdata"
        try:
            ids = sorted(os.listdir(compat))
        except OSError:
            continue
        for appid in ids:
            drive_c = compat / appid / "pfx/drive_c"
            if appid in steam_ids:
                add_prefix(drive_c, f"Proton: Steam app {appid}", steam_appid=appid)
            elif appid in shortcuts:
                add_prefix(drive_c, f"Proton: {shortcuts[appid]} ({tilde(compat / appid)})", hint=shortcuts[appid])
            elif appid != "0":
                add_prefix(drive_c, f"Proton: {tilde(compat / appid)}")

    def scan_prefix_dir(base: Path, depth: int):
        if not base.is_dir():
            return
        for d in sorted(base.iterdir()):
            if not d.is_dir():
                continue
            for dc in (d / "drive_c", d / "pfx/drive_c"):
                if dc.is_dir():
                    add_prefix(dc, f"Wine: {tilde(d)}", hint=d.name)
                    break
            else:
                if depth > 1:
                    scan_prefix_dir(d, depth - 1)

    scan_prefix_dir(h / "Games/Heroic/Prefixes", 2)
    scan_prefix_dir(h / ".var/app/com.heroicgameslauncher.hgl/data/Games/Heroic/Prefixes", 2)
    scan_prefix_dir(h / "Games", 1)                                   # Lutris default
    scan_prefix_dir(h / ".var/app/com.usebottles.bottles/data/bottles/bottles", 1)
    scan_prefix_dir(xdg_data / "bottles/bottles", 1)
    add_prefix(h / ".wine/drive_c", "Wine: ~/.wine")
    for p in extra_prefixes:
        pp = core.expand_path(p, str(h))
        add_prefix(pp / "drive_c" if (pp / "drive_c").is_dir() else pp / "pfx/drive_c", f"Wine: {p}")

    return contexts, steam_ids


def default_contexts(home: Optional[str] = None, detect_cfg: Optional[dict] = None) -> tuple[list[Context], set[str]]:
    detect_cfg = detect_cfg or {}
    extra_roots = detect_cfg.get("install_roots", [])
    if os.name == "nt":
        return windows_contexts(extra_roots)
    return linux_contexts(home, extra_roots, detect_cfg.get("prefixes", []))


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------

game_id_for = core.game_id_for


def location_name(key: str) -> str:
    """Device-independent folder key for a manifest pattern prefix."""
    s = key.replace("<", "").replace(">", "").replace("/", "_")
    s = re.sub(r"[^A-Za-z0-9 ._-]+", "_", s)
    s = re.sub(r"_+", "_", s).strip(" ._")
    if len(s) > 100:
        s = s[:90].rstrip(" ._") + "_" + hashlib.sha1(key.encode()).hexdigest()[:8]
    return s


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


@dataclass
class _Loc:
    name: str
    path: Path
    include: Optional[set[str]]       # None = whole folder
    exists: bool
    from_base: bool


def _evaluate(name: str, g: dict, ctx: Context, fs: FS) -> Optional[dict]:
    locs: dict[str, _Loc] = {}
    installed = False

    for pattern, oses in g["f"]:
        if oses and ctx.os not in oses:
            continue
        m = PATTERN_RE.match(pattern)
        if not m:
            continue
        ph, rest = m.group(1), m.group(2)
        if MS_STORE_RE.search(pattern) or not pattern_ok(pattern):
            continue   # Microsoft Store containers aren't portable; unsafe patterns are never used
        comps = rest.split("/")
        head_suffix, tail = comps[0], [c for c in comps[1:] if c]

        # Anchors: (pattern text of the anchor, folder)
        anchors: list[tuple[str, Path, bool]] = []
        if ph == "base":
            for root in ctx.install_roots:
                for d in g.get("i", []):
                    p = fs.child(root, d)
                    if p is not None and p.is_dir():
                        anchors.append(("<base>", p, root in ctx.game_roots or
                                        (ctx.hint is not None and _norm(ctx.hint) in (_norm(d), _norm(name)))))
        elif ph == "root":
            anchors = [("<root>", r, False) for r in ctx.install_roots]
        elif ph in ctx.roots:
            anchors = [(f"<{ph}>", ctx.roots[ph], False)]
        if not anchors:
            continue

        for anchor_text, anchor, counts_as_install in anchors:
            if head_suffix:   # e.g. "<winLocalAppData>Low"
                anchor = fs.child(anchor.parent, anchor.name + head_suffix) or anchor.parent / (anchor.name + head_suffix)
                anchor_text += head_suffix
            if counts_as_install:
                installed = True

            parts = [p.replace("<osUserName>", ctx.user) for p in tail]
            k = next((i for i, p in enumerate(parts) if GLOB_RE.search(p)), len(parts))
            static, globbed = parts[:k], parts[k:]
            include: Optional[str] = "/".join(re.sub(r"<[A-Za-z]+>", "*", p) for p in globbed) or None

            if not globbed and static:
                target, exists = fs.resolve(anchor, static)
                is_dir = exists and target.is_dir()
                if not is_dir and ((exists and target.is_file()) or (not exists and FILE_EXT_RE.search(static[-1]))):
                    include = target.name
                    static = static[:-1]
            if not static or all(s.lower() in GENERIC_DIRS for s in static):
                continue   # never sync a whole generic folder like AppData/LocalLow

            base, exists = fs.resolve(anchor, static)
            lname = location_name("/".join([anchor_text] + [p for p in tail[:len(static)]]))
            key = lname.lower()
            loc = locs.get(key)
            if loc is None:
                locs[key] = loc = _Loc(lname, base, set() if include else None, exists, ph == "base")
            if include is None:
                loc.include = None
            elif loc.include is not None:
                loc.include.add(include)
            loc.exists = loc.exists or exists

    if not locs:
        return None

    out_locs, total = [], 0
    for loc in sorted(locs.values(), key=lambda l: l.name.lower()):
        inc = sorted(loc.include) if loc.include else []
        n = len(core.collect_location(core.Location(loc.name, loc.path, inc))) if loc.exists else 0
        total += n
        out_locs.append({"name": loc.name, "path": str(loc.path), "include": inc, "files": n, "exists": loc.exists})

    folder_exists = any(l.exists for l in locs.values() if not l.from_base)
    if total:
        status = "saves"
    elif folder_exists:
        status = "empty"
    elif installed:
        status = "installed"
    else:
        return None
    return {"status": status, "files": total, "locations": out_locs}


STATUS_TEXT = {"saves": "saves found", "empty": "save folder exists but is empty",
               "installed": "installed, no saves yet"}


def detect(manifest: Manifest, contexts: list[Context], steam_ids: set[str],
           configured_ids: Iterable[str] = (), progress: Optional[Callable[[str], None]] = None) -> list[dict]:
    configured = set(configured_ids)
    results = []
    for ctx in contexts:
        if progress:
            progress(ctx.label)
        fs = FS()
        hits = set(manifest.slow)

        def walk(node: _Trie, d: Path):
            for comp, child in node.children.items():
                p = fs.child(d, comp)
                if p is None:
                    continue
                hits.update(child.games)
                if child.children and p.is_dir():
                    walk(child, p)

        for ph, root in ctx.roots.items():
            if ph in manifest.tries:
                walk(manifest.tries[ph], root)
        for root in ctx.install_roots:
            for entry in fs.entries(root):
                hits.update(manifest.by_install.get(entry, ()))

        for name in sorted(hits):
            g = manifest.games[name]
            r = _evaluate(name, g, ctx, fs)
            if r is None:
                continue
            gid = game_id_for(name)
            steam_id = str(g.get("s") or "")
            # A Steam game's own prefix, or (outside prefixes) a Steam install of this game.
            via_steam = bool(ctx.steam_appid) or (
                ctx.label in ("Windows", "Linux (native)") and bool(steam_id) and steam_id in steam_ids)
            results.append({
                "key": f"{gid}|{ctx.label}",
                "id": gid,
                "name": name,
                "context": ctx.label,
                "via_steam": bool(via_steam),
                "configured": gid in configured,
                "status_text": STATUS_TEXT[r["status"]],
                **r,
            })
    order = {"saves": 0, "empty": 1, "installed": 2}
    results.sort(key=lambda c: (c["configured"], c["via_steam"], order[c["status"]], c["name"].lower()))
    return results


# --------------------------------------------------------------------------
# Writing results to config.json
# --------------------------------------------------------------------------

def add_to_config(config_path: Path, candidates: list[dict], home: Optional[str] = None) -> list[str]:
    config_path = Path(config_path)
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    games = [g for g in raw.get("games", []) if g.get("id") != core.EXAMPLE_CONFIG["games"][0]["id"]]
    existing = {g.get("id") for g in games}
    h = home or os.path.expanduser("~")

    def pretty(p: str) -> str:
        if os.name != "nt" and (p == h or p.startswith(h.rstrip("/") + "/")):
            p = "~" + p[len(h.rstrip("/")):]
        return p.replace("\\", "/")

    added = []
    for c in candidates:
        if c["id"] in existing:
            continue
        games.append({
            "id": c["id"],
            "name": c["name"],
            "detected_in": c["context"],
            "locations": [{"name": l["name"], "path": pretty(l["path"]), "include": l["include"]}
                          for l in c["locations"]],
        })
        existing.add(c["id"])
        added.append(c["id"])
    raw["games"] = games
    core.write_raw_config(config_path, raw)
    return added
