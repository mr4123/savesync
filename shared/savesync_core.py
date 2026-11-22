"""SaveSync core: the sync logic shared by the Windows CLI and the Decky plugin.

Standard library only, so it runs on stock Python on Windows and inside
Decky Loader's bundled Python on the Steam Deck.

How a sync decides what to do
-----------------------------
For each game we keep a small piece of local state: the server version and the
content hash of the save folder at the moment of the last successful sync.

* local changed, server unchanged  -> upload
* server changed, local unchanged  -> download
* both changed (or first sync on this device and they differ) -> conflict,
  and you pick a side with push/pull. Nothing is overwritten automatically.

Before any download replaces local files, the current local saves are zipped
into a local backup folder, so a wrong pull is always recoverable.

Security model
--------------
Archives come from the server, which might be compromised or impersonated, so
extraction never trusts them: member names are validated (no absolute paths,
"..", drive letters, alternate data streams, reserved device names), every
write is checked to stay inside its save folder even through symlinks,
symlinks are never followed, and size limits stop zip bombs. Files are
unpacked into a private staging folder first and only moved into place once
the whole archive has been read and CRC-checked.

The API key is only sent to the configured server: redirects and environment
proxies are disabled, and plain http:// is refused for public addresses.
"""
from __future__ import annotations

import fnmatch
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

__version__ = "0.3.0"

GAME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
LOCATION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,119}$")
WIN_RESERVED_RE = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9]|conin\$|conout\$)(\..*)?$", re.I)
WIN_BAD_CHARS = set('<>"|?*')
MAX_MEMBERS = 100_000
DEFAULT_MAX_ARCHIVE_MB = 1024      # largest archive we'll download or upload
DEFAULT_MAX_UNPACKED_MB = 4096     # largest total size an archive may expand to
MAX_ERROR_BODY = 64 * 1024
IS_POSIX = os.name == "posix"


class SyncError(Exception):
    """Any failure that should be shown to the user as a message."""


class ConflictError(SyncError):
    """The server has a newer version than the one this upload was based on."""


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass
class Location:
    """One save folder of a game.

    `name` is the folder's key inside the archive. It is device-independent
    (e.g. "winAppData_Team Cherry_Hollow Knight"), so the same location can live
    at a Windows path on the PC and inside a Proton prefix on the Deck.
    A game configured with a single plain "path" has one location named "",
    stored at the archive root.
    """
    name: str
    path: Path
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)


@dataclass
class GameConfig:
    id: str
    name: str
    locations: list[Location]

    @property
    def path(self) -> Path:
        return self.locations[0].path

    @property
    def named(self) -> bool:
        return bool(self.locations[0].name)


TUNNEL_NAME_RE = re.compile(r"^[A-Za-z0-9_=+.-]{1,32}$")   # WireGuard for Windows' tunnel-name rule
VPN_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,64}$")      # NetworkManager names may contain spaces


@dataclass
class VpnConfig:
    """Bring a WireGuard tunnel up around syncs (see savesync_vpn.py)."""
    enabled: bool = False
    tunnel: str = ""                 # existing WireGuard tunnel (Windows) / NetworkManager VPN connection (Linux)
    mode: str = "when_needed"        # "when_needed": only if the server isn't reachable directly; or "always"
    connect_timeout: int = 30        # seconds to wait for the server after connecting


def parse_vpn(raw) -> VpnConfig:
    if not isinstance(raw, dict):
        return VpnConfig()
    v = VpnConfig(enabled=bool(raw.get("enabled", False)), tunnel=str(raw.get("tunnel", "")).strip(),
                  mode=str(raw.get("mode", "when_needed")), connect_timeout=int(raw.get("connect_timeout", 30)))
    if v.mode not in ("when_needed", "always"):
        raise SyncError("vpn.mode must be \"when_needed\" or \"always\"")
    if v.enabled:
        rule = TUNNEL_NAME_RE if os.name == "nt" else VPN_NAME_RE
        if not rule.match(v.tunnel):
            raise SyncError("Enter the name of your VPN tunnel, exactly as the WireGuard app shows it"
                            if os.name == "nt" else "Choose your VPN connection")
    v.connect_timeout = max(5, min(v.connect_timeout, 180))
    return v


@dataclass
class Config:
    server_url: str
    api_key: str
    device_name: str
    games: list[GameConfig]
    data_dir: Path            # where state.json and backups/ live
    keep_local_backups: int = 10
    timeout: int = 15
    detect: dict = field(default_factory=dict)   # {"install_roots": [...], "prefixes": [...]}
    ca_cert: Optional[str] = None                # PEM file to trust for https:// (self-signed server)
    allow_insecure_http: bool = False            # allow http:// to non-private addresses
    max_archive_mb: int = DEFAULT_MAX_ARCHIVE_MB
    max_unpacked_mb: int = DEFAULT_MAX_UNPACKED_MB
    vpn: VpnConfig = field(default_factory=VpnConfig)

    def game(self, game_id: str) -> GameConfig:
        for g in self.games:
            if g.id == game_id:
                return g
        raise SyncError(f"Unknown game '{game_id}'. Known: {', '.join(g.id for g in self.games) or 'none'}")


EXAMPLE_CONFIG = {
    "server_url": "http://192.168.1.50:8420",
    "api_key": "change-me",
    "device_name": "my-device",
    "keep_local_backups": 10,
    "detect": {"install_roots": [], "prefixes": []},
    "games": [
        {
            "id": "example-game",
            "name": "Example Game",
            "path": "~/path/to/save/folder",
            "include": [],
            "exclude": ["*.log"],
        }
    ],
}


def expand_path(raw: str, home: Optional[str] = None) -> Path:
    """Expand %VAR% / $VAR and a leading ~ (optionally against a given home)."""
    s = os.path.expandvars(raw.strip())
    if s == "~" or s.startswith("~/") or s.startswith("~\\"):
        s = (home or os.path.expanduser("~")) + s[1:]
    return Path(s)


def parse_game(g: dict, home: Optional[str] = None) -> GameConfig:
    """Validate one game entry from config.json and turn it into a GameConfig."""
    gid = str(g.get("id", "")).strip()
    if not GAME_ID_RE.match(gid):
        raise SyncError(f"Invalid game id '{gid}': use lowercase letters, digits, '.', '_' or '-'")
    if g.get("locations"):
        locs = []
        for loc in g["locations"]:
            lname = str(loc.get("name", ""))
            if not LOCATION_NAME_RE.match(lname) or lname.endswith((" ", ".")):
                raise SyncError(f"Game '{gid}': invalid location name '{lname}' "
                                "(letters, digits, space, '.', '_', '-'; must start with a letter or digit)")
            if any(l.name.lower() == lname.lower() for l in locs):
                raise SyncError(f"Game '{gid}': duplicate location name '{lname}'")
            if not str(loc.get("path", "")).strip():
                raise SyncError(f"Game '{gid}': location '{lname}' has no folder")
            locs.append(Location(lname, expand_path(loc["path"], home),
                                 list(loc.get("include") or []), list(loc.get("exclude") or [])))
    elif str(g.get("path", "")).strip():
        locs = [Location("", expand_path(g["path"], home),
                         list(g.get("include") or []), list(g.get("exclude") or []))]
    else:
        raise SyncError(f"Game '{gid}' needs a folder ('path' or 'locations')")
    return GameConfig(id=gid, name=str(g.get("name") or gid), locations=locs)


def read_raw_config(config_path: Path) -> dict:
    config_path = Path(config_path)
    if not config_path.exists():
        raise SyncError(f"Config not found: {config_path}")
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SyncError(
            f"Config is not valid JSON ({config_path}): {e}. "
            "Tip: use forward slashes in Windows paths, or escape backslashes as \\\\."
        ) from e


def load_config(config_path: Path, home: Optional[str] = None) -> Config:
    config_path = Path(config_path)
    raw = read_raw_config(config_path)
    for key in ("server_url", "api_key", "device_name"):
        if not raw.get(key):
            raise SyncError(f"Config is missing '{key}'")

    games = []
    seen = set()
    for g in raw.get("games", []):
        game = parse_game(g, home)
        if game.id in seen:
            raise SyncError(f"Duplicate game id '{game.id}'")
        seen.add(game.id)
        games.append(game)

    return Config(
        server_url=raw["server_url"].rstrip("/"),
        api_key=raw["api_key"],
        device_name=raw["device_name"],
        games=games,
        data_dir=config_path.parent,
        keep_local_backups=int(raw.get("keep_local_backups", 10)),
        timeout=int(raw.get("timeout", 15)),
        detect=dict(raw.get("detect") or {}),
        ca_cert=raw.get("ca_cert") or None,
        allow_insecure_http=bool(raw.get("allow_insecure_http", False)),
        max_archive_mb=int(raw.get("max_archive_mb", DEFAULT_MAX_ARCHIVE_MB)),
        max_unpacked_mb=int(raw.get("max_unpacked_mb", DEFAULT_MAX_UNPACKED_MB)),
        vpn=parse_vpn(raw.get("vpn")),
    )


def default_config_path() -> Path:
    """%APPDATA%/SaveSync/config.json on Windows, ~/.config/savesync/config.json elsewhere."""
    if os.environ.get("SAVESYNC_CONFIG"):
        return Path(os.environ["SAVESYNC_CONFIG"])
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "SaveSync" / "config.json"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "savesync" / "config.json"


def write_example_config(config_path: Path) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(EXAMPLE_CONFIG, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------
# Config editing (used by the GUI and the Decky plugin)
# --------------------------------------------------------------------------

def game_id_for(name: str) -> str:
    """Stable game id from a display name, e.g. 'Hollow Knight' -> 'hollow-knight'."""
    import unicodedata
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:64].strip("-")
    return s or "game-" + hashlib.sha1(name.encode()).hexdigest()[:8]


def write_private(path: Path, text: str) -> None:
    """Atomically write a file only the current user can read (it may hold the API key)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if IS_POSIX:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    if IS_POSIX:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def write_raw_config(config_path: Path, raw: dict) -> None:
    write_private(Path(config_path), json.dumps(raw, indent=2))


def save_settings(config_path: Path, server_url: str, api_key: str, device_name: str,
                  ca_cert: Optional[str] = None) -> None:
    """Save connection settings. ca_cert=None leaves it unchanged, "" clears it."""
    server_url, api_key, device_name = server_url.strip().rstrip("/"), api_key.strip(), device_name.strip()
    config_path = Path(config_path)
    existing = read_raw_config(config_path) if config_path.exists() else {}
    check_server_url(server_url, bool(existing.get("allow_insecure_http", False)))
    if ca_cert:
        if not expand_path(ca_cert).is_file():
            raise SyncError(f"CA certificate not found: {ca_cert}")
    if not api_key:
        raise SyncError("API key is required")
    if not device_name:
        raise SyncError("Device name is required")
    config_path = Path(config_path)
    if config_path.exists():
        raw = read_raw_config(config_path)
    else:
        raw = {"keep_local_backups": 10, "detect": {"install_roots": [], "prefixes": []}, "games": []}
    raw.update(server_url=server_url, api_key=api_key, device_name=device_name)
    if ca_cert is not None:
        if ca_cert.strip():
            raw["ca_cert"] = ca_cert.strip().replace("\\", "/")
        else:
            raw.pop("ca_cert", None)
    write_raw_config(config_path, raw)


def save_vpn_settings(config_path: Path, enabled: bool, tunnel: str, when_needed: bool = True) -> None:
    """Save the "vpn" block (validated). Keeps connect_timeout if already set."""
    config_path = Path(config_path)
    raw = read_raw_config(config_path) if config_path.exists() else {}
    old = raw.get("vpn") if isinstance(raw.get("vpn"), dict) else {}
    block = {**old, "enabled": bool(enabled), "tunnel": tunnel.strip(),
             "mode": "when_needed" if when_needed else "always"}
    parse_vpn(block)   # raises SyncError on bad input
    raw["vpn"] = block
    write_raw_config(config_path, raw)


def get_raw_game(config_path: Path, game_id: str) -> dict:
    for g in read_raw_config(config_path).get("games", []):
        if g.get("id") == game_id:
            return g
    raise SyncError(f"Unknown game '{game_id}'")


def forget_sync_state(data_dir: Path, game_id: str) -> None:
    """Make the next sync of this game behave like a first sync (conflicts instead of overwrites)."""
    path = Path(data_dir) / "state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return
    if state.pop(game_id, None) is not None:
        write_raw_config(path, state)


def _locations_key(g: dict) -> str:
    if g.get("locations"):
        locs = g["locations"]
    else:
        locs = [{"name": "", "path": g.get("path"), "include": g.get("include"), "exclude": g.get("exclude")}]
    return json.dumps([[l.get("name"), l.get("path"), l.get("include") or [], l.get("exclude") or []]
                       for l in locs], sort_keys=True)


def upsert_game(config_path: Path, game: dict, replace_id: Optional[str] = None,
                home: Optional[str] = None) -> GameConfig:
    """Add a game (replace_id=None) or replace an existing one. Validates first.

    If the folders of an existing game change, its sync state is reset so the
    next sync can't silently upload the new folder over the cloud copy."""
    parsed = parse_game(game, home)
    config_path = Path(config_path)
    raw = read_raw_config(config_path)
    games = raw.setdefault("games", [])
    idx = next((i for i, g in enumerate(games) if g.get("id") == replace_id), None) if replace_id else None
    if replace_id and idx is None:
        raise SyncError(f"Unknown game '{replace_id}'")
    if any(g.get("id") == parsed.id for i, g in enumerate(games) if i != idx):
        raise SyncError(f"A game with id '{parsed.id}' already exists")
    entry = {k: v for k, v in game.items() if v not in (None, "")}
    if idx is None:
        games[:] = [g for g in games if g.get("id") != EXAMPLE_CONFIG["games"][0]["id"]]
        games.append(entry)
    else:
        old = games[idx]
        games[idx] = entry
        if replace_id != parsed.id or _locations_key(old) != _locations_key(entry):
            forget_sync_state(config_path.parent, replace_id)
            forget_sync_state(config_path.parent, parsed.id)
    write_raw_config(config_path, raw)
    return parsed


def remove_game(config_path: Path, game_id: str) -> None:
    """Remove a game from this device's config. Cloud versions stay on the server."""
    config_path = Path(config_path)
    raw = read_raw_config(config_path)
    before = len(raw.get("games", []))
    raw["games"] = [g for g in raw.get("games", []) if g.get("id") != game_id]
    if len(raw["games"]) == before:
        raise SyncError(f"Unknown game '{game_id}'")
    write_raw_config(config_path, raw)
    forget_sync_state(config_path.parent, game_id)


# --------------------------------------------------------------------------
# Save folder handling
# --------------------------------------------------------------------------

def _matches(rel: str, patterns: list[str]) -> bool:
    """Case-insensitive glob match against the relative path, its filename, or a
    parent directory (so "Saves" or "*/Saves" matches "Saves/slot1.sav")."""
    rel = rel.lower()
    name = rel.rsplit("/", 1)[-1]
    for p in patterns:
        p = p.lower().replace("\\", "/").rstrip("/")
        if fnmatch.fnmatchcase(rel, p) or fnmatch.fnmatchcase(name, p) or fnmatch.fnmatchcase(rel, p + "/*"):
            return True
    return False


def _is_link(path: str) -> bool:
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda p: False)(path))


def collect_location(loc: Location) -> list[tuple[str, Path]]:
    """(path relative to the location, absolute path) for every tracked file."""
    root = loc.path
    if not root.is_dir():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(root):   # followlinks=False
        # Never descend into symlinked/junction folders: they could pull in files
        # from anywhere on disk (and extraction refuses to write through them).
        dirnames[:] = sorted(d for d in dirnames if not _is_link(os.path.join(dirpath, d)))
        for fn in filenames:
            full = Path(dirpath) / fn
            if _is_link(str(full)) or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            if loc.include and not _matches(rel, loc.include):
                continue
            if loc.exclude and _matches(rel, loc.exclude):
                continue
            out.append((rel, full))
    return out


def collect_files(game: GameConfig) -> list[tuple[str, Path]]:
    """Sorted (archive path, absolute path) for every tracked file of the game."""
    out = []
    for loc in game.locations:
        prefix = f"{loc.name}/" if loc.name else ""
        out.extend((prefix + rel, full) for rel, full in collect_location(loc))
    out.sort(key=lambda t: t[0])
    return out


def hash_files(files: list[tuple[str, Path]]) -> Optional[str]:
    """Content hash of the save set (paths + bytes, ignores timestamps). None if empty."""
    if not files:
        return None
    h = hashlib.sha256()
    for rel, full in files:
        fh = hashlib.sha256()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                fh.update(chunk)
        h.update(rel.encode("utf-8") + b"\0" + fh.digest() + b"\n")
    return h.hexdigest()


def build_zip(files: list[tuple[str, Path]], extra: Optional[list[tuple[zipfile.ZipInfo, bytes]]] = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel, full in files:
            try:
                _safe_member(rel)
            except SyncError:
                raise SyncError(f"Can't sync '{rel}': its name isn't valid on every system "
                                "(reserved name, trailing dot/space, or special characters). "
                                "Add it to the location's 'Skip files' list.") from None
            zf.write(full, rel)
        for info, data in extra or []:
            zf.writestr(info, data)
    return buf.getvalue()


def _route(game: GameConfig, member: str) -> Optional[tuple[Location, str]]:
    """Map an archive path to (location, path inside it); None if this device lacks it."""
    if not game.named:
        return game.locations[0], member
    top, _, rest = member.partition("/")
    if not rest:
        return None
    for loc in game.locations:
        if loc.name.lower() == top.lower():
            return loc, rest
    return None


def foreign_members(data: bytes, game: GameConfig) -> list[tuple[zipfile.ZipInfo, bytes]]:
    """Archive members for locations this device doesn't have (kept on upload)."""
    if not game.named:
        return []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return [(i, zf.read(i)) for i in zf.infolist()
                if not i.is_dir() and _route(game, _safe_member(i.filename)) is None]


def _safe_member(name: str) -> str:
    """Validate an archive member name; returns the normalised relative path."""
    def bad():
        raise SyncError(f"Refusing unsafe path in archive: {name!r}")
    if "\\" in name or "\x00" in name:
        bad()
    p = PurePosixPath(name)
    parts = [x for x in p.parts if x not in ("", ".")]
    if p.is_absolute() or not parts:
        bad()
    for x in parts:
        if (x == ".." or ":" in x or x != x.rstrip(" .") or WIN_RESERVED_RE.match(x)
                or any(ord(c) < 32 or ord(c) == 127 for c in x)
                or (os.name == "nt" and WIN_BAD_CHARS.intersection(x))):
            bad()
    return "/".join(parts)


def _safe_target(loc: Location, rel: str) -> Path:
    """Destination for `rel` inside `loc`, refusing anything that resolves outside it
    (e.g. through a symlinked folder) or that would replace a folder."""
    target = loc.path.joinpath(*rel.split("/"))
    root_real = os.path.realpath(loc.path)
    parent_real = os.path.realpath(target.parent)
    try:
        inside = os.path.commonpath([root_real, parent_real]) == root_real
    except ValueError:   # different drives on Windows
        inside = False
    if not inside:
        raise SyncError(f"Refusing to write outside the save folder: {rel}")
    if target.is_dir() and not os.path.islink(target):
        raise SyncError(f"Can't restore '{rel}': a folder with that name exists in {loc.path}")
    return target


def extract_zip(data: bytes, game: GameConfig, staging_root: Optional[Path] = None,
                max_unpacked: int = DEFAULT_MAX_UNPACKED_MB * 1024 * 1024) -> list[str]:
    """Replace the tracked files with the archive's contents.

    Everything is unpacked (and CRC-checked) into a private staging folder
    first; local files are only touched once the whole archive is known good.
    Returns the names of archive locations this device has no folder for
    (their files are left on the server and preserved by later uploads)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise SyncError(f"Downloaded archive is corrupt: {e}") from e
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_MEMBERS:
            raise SyncError("Archive has too many files")
        if sum(i.file_size for i in infos) > max_unpacked:
            raise SyncError("Archive would expand beyond the size limit (max_unpacked_mb)")
        members, skipped = [], set()
        for info in infos:
            if stat.S_ISLNK(info.external_attr >> 16):
                raise SyncError(f"Refusing symlink in archive: {info.filename!r}")
            if info.flag_bits & 0x1:
                raise SyncError("Encrypted archives are not supported")
            member = _safe_member(info.filename)
            routed = _route(game, member)
            if routed is None:
                skipped.add(member.split("/", 1)[0])
            else:
                members.append((info, routed))

        # 1. Stage: read every member fully (zipfile verifies CRCs) under a byte budget.
        root = Path(staging_root) if staging_root else Path(tempfile.gettempdir())
        root.mkdir(parents=True, exist_ok=True)
        if IS_POSIX and staging_root:
            try:
                os.chmod(root, 0o700)
            except OSError:
                pass
        stage = Path(tempfile.mkdtemp(prefix=f"{game.id}-", dir=root))
        try:
            written, staged = 0, []
            for n, (info, (loc, rel)) in enumerate(members):
                tmp = stage / f"{n:06d}"
                try:
                    with zf.open(info) as src, open(tmp, "wb") as dst:
                        while True:
                            chunk = src.read(1 << 20)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > max_unpacked:
                                raise SyncError("Archive expands beyond the size limit (max_unpacked_mb)")
                            dst.write(chunk)
                except (zipfile.BadZipFile, zlib_error()) as e:
                    raise SyncError(f"Downloaded archive is corrupt ({info.filename}): {e}") from None
                _safe_target(loc, rel)          # fail before touching anything local
                staged.append((tmp, info, loc, rel))

            # 2. Swap: remove the old tracked files, move the new ones in.
            for _, full in collect_files(game):
                full.unlink()
            for tmp, info, loc, rel in staged:
                target = _safe_target(loc, rel)  # re-check right before writing
                target.parent.mkdir(parents=True, exist_ok=True)
                _safe_target(loc, rel)           # ...and after creating parent folders
                if os.path.islink(target):
                    target.unlink()           # replace the link itself, never its target
                shutil.move(str(tmp), str(target))
                try:
                    ts = time.mktime(info.date_time + (0, 0, -1))
                    os.utime(target, (ts, ts), follow_symlinks=False)
                except (OverflowError, ValueError, OSError, NotImplementedError):
                    pass
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    return sorted(skipped)


def zlib_error():
    import zlib
    return zlib.error


def backup_local(cfg: Config, game: GameConfig, files: list[tuple[str, Path]]) -> Optional[Path]:
    if not files:
        return None
    bdir = cfg.data_dir / "backups" / game.id
    bdir.mkdir(parents=True, exist_ok=True)
    if IS_POSIX:
        for d in (cfg.data_dir / "backups", bdir):
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
    path = bdir / time.strftime("%Y%m%d-%H%M%S.zip")
    n = 1
    while path.exists():
        path = bdir / time.strftime(f"%Y%m%d-%H%M%S-{n}.zip")
        n += 1
    path.write_bytes(build_zip(files))
    backups = sorted(bdir.glob("*.zip"))
    for old in backups[: max(0, len(backups) - cfg.keep_local_backups)]:
        old.unlink(missing_ok=True)
    return path


# --------------------------------------------------------------------------
# Server API client
# --------------------------------------------------------------------------

def is_private_host(host: str) -> bool:
    """LAN/VPN/loopback addresses where plain http:// is acceptable."""
    h = host.lower().rstrip(".").strip("[]")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return (h == "localhost" or "." not in h or
                h.endswith((".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain",
                            ".localhost", ".ts.net", ".test")))
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")))   # Tailscale/CGNAT


def check_server_url(url: str, allow_insecure_http: bool = False) -> None:
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise SyncError("Server URL must look like http://192.168.1.50:8420 or https://savesync.example.com")
    if u.username or u.password:
        raise SyncError("Don't put a username or password in the server URL; use the API key field")
    if u.query or u.fragment:
        raise SyncError("The server URL shouldn't contain '?' or '#'")
    if u.scheme == "http" and not allow_insecure_http and not is_private_host(u.hostname):
        raise SyncError(
            f"Refusing plain http:// to {u.hostname}: it looks like a public address, so the API key and "
            "your saves would travel unencrypted. Use https:// (see the README), or set "
            "\"allow_insecure_http\": true in the config if you're sure.")


_RESOLVED: dict = {}   # host -> monotonic time of last successful lookup


def _resolve_with_timeout(host: str, port: int, timeout: float, base_url: str) -> None:
    """Python's socket timeout doesn't cover DNS lookups, which can hang for a long
    time when you're away from the network that knows the server's name. Look the
    name up on a helper thread and give up after `timeout` seconds."""
    try:
        ipaddress.ip_address(host.strip("[]"))
        return                                  # an IP address: nothing to look up
    except ValueError:
        pass
    if time.monotonic() - _RESOLVED.get(host, -1e9) < 60:
        return
    result: dict = {}

    def lookup():
        try:
            socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result["ok"] = True
        except OSError as e:
            result["err"] = e
    t = threading.Thread(target=lookup, name="dns", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise SyncError(f"Cannot reach server at {base_url}: looking up '{host}' timed out "
                        "(not on your home network or VPN?)")
    if "err" in result:
        raise SyncError(f"Cannot reach server at {base_url}: can't find '{host}' "
                        "(not on your home network or VPN?)")
    _RESOLVED[host] = time.monotonic()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends the Authorization header on redirects, even to other hosts."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SyncError(f"Server redirected to {newurl}; refusing to follow (it could leak the API key). "
                        "Put the final address in the server settings.")


def _check_version_info(d) -> dict:
    if not (isinstance(d, dict) and isinstance(d.get("version"), int) and d["version"] > 0
            and isinstance(d.get("content_hash"), str) and re.fullmatch(r"[0-9a-f]{64}", d["content_hash"])):
        raise SyncError("Server sent malformed version information")
    d["device"] = str(d.get("device", ""))[:64]
    try:
        d["created_at"] = float(d.get("created_at", 0))
    except (TypeError, ValueError):
        d["created_at"] = 0.0
    try:
        d["size"] = int(d.get("size", 0))
    except (TypeError, ValueError):
        d["size"] = 0
    return d


class ServerClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 15, ca_cert: Optional[str] = None,
                 allow_insecure_http: bool = False, max_bytes: int = DEFAULT_MAX_ARCHIVE_MB * 1024 * 1024):
        check_server_url(base_url, allow_insecure_http)
        self.base_url = base_url.strip().rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_bytes = max_bytes
        # After the server proves unreachable, fail the rest of a batch (e.g. checking 10
        # games) immediately instead of waiting out the timeout once per game.
        self._unreachable_until = 0.0
        self._unreachable_msg = ""
        try:
            ctx = ssl.create_default_context(cafile=str(expand_path(ca_cert)) if ca_cert else None)
        except (OSError, ssl.SSLError) as e:
            raise SyncError(f"Can't load CA certificate {ca_cert}: {e}") from None
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),          # never hand the key to an environment proxy
            _NoRedirect(),
            urllib.request.HTTPSHandler(context=ctx),
        )

    def _request(self, method: str, path: str, *, query: Optional[dict] = None,
                 data: Optional[bytes] = None, headers: Optional[dict] = None,
                 timeout: Optional[int] = None, fail_fast: bool = True) -> tuple[int, dict, bytes]:
        if fail_fast and time.monotonic() < self._unreachable_until:
            raise SyncError(self._unreachable_msg)
        try:
            return self._request_once(method, path, query=query, data=data, headers=headers, timeout=timeout)
        except SyncError as e:
            if str(e).startswith("Cannot reach server") or str(e).startswith("Timed out"):
                self._unreachable_until = time.monotonic() + 20
                self._unreachable_msg = str(e)
            raise

    def _request_once(self, method: str, path: str, *, query: Optional[dict] = None,
                      data: Optional[bytes] = None, headers: Optional[dict] = None,
                      timeout: Optional[int] = None) -> tuple[int, dict, bytes]:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("User-Agent", f"savesync/{__version__}")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        u = urllib.parse.urlsplit(self.base_url)
        _resolve_with_timeout(u.hostname or "", u.port or (443 if u.scheme == "https" else 80),
                              timeout or self.timeout, self.base_url)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                body = resp.read(self.max_bytes + 1)
                if len(body) > self.max_bytes:
                    raise SyncError("Server response is larger than max_archive_mb; refusing")
                return resp.status, dict(resp.headers), body
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, dict(e.headers), b""
            body = e.read(MAX_ERROR_BODY)
            try:
                detail = json.loads(body).get("detail", body.decode(errors="replace"))
            except Exception:
                detail = body.decode(errors="replace")
            if e.code == 409:
                raise ConflictError(str(detail)) from None
            if e.code == 404:
                return 404, dict(e.headers), body
            if e.code == 401:
                raise SyncError("Server rejected the API key (401)") from None
            if e.code == 429:
                raise SyncError("Too many failed logins from this address; the server is ignoring it for "
                                "a few minutes") from None
            raise SyncError(f"Server error {e.code}: {str(detail)[:500]}") from None
        except ssl.SSLCertVerificationError as e:
            raise SyncError(f"Server's HTTPS certificate isn't trusted ({e.verify_message}). For a "
                            "self-signed certificate, set the CA certificate in settings.") from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError):
                raise SyncError(f"Server's HTTPS certificate isn't trusted ({e.reason.verify_message}). For a "
                                "self-signed certificate, set the CA certificate in settings.") from None
            raise SyncError(f"Cannot reach server at {self.base_url}: {e.reason}") from None
        except TimeoutError:
            raise SyncError(f"Timed out talking to {self.base_url}") from None

    def _json(self, method: str, path: str, **kw):
        status, _, body = self._request(method, path, **kw)
        if status == 404:
            return None
        try:
            return json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise SyncError("Server sent an invalid response (is the URL pointing at SaveSync?)") from None

    def reachable(self, timeout: float = 3) -> bool:
        """Quick check whether the server answers right now (used to decide on the VPN)."""
        try:
            status, _, _ = self._request("GET", "/api/health", timeout=timeout, fail_fast=False)
            if status == 200:
                self._unreachable_until = 0.0        # reachable again (e.g. the VPN just connected)
            return status == 200
        except SyncError:
            return False

    def health(self) -> dict:
        return self._json("GET", "/api/health")

    def manifest(self, etag: Optional[str] = None) -> tuple[Optional[bytes], Optional[str]]:
        """Gzipped save-location database. Returns (None, etag) if unchanged."""
        status, headers, body = self._request(
            "GET", "/api/manifest", headers={"If-None-Match": etag} if etag else None, timeout=120)
        new_etag = {k.lower(): v for k, v in headers.items()}.get("etag")
        if status == 304:
            return None, etag
        if status == 404:
            raise SyncError("This server doesn't support game detection; update the server")
        return body, new_etag

    def games(self) -> list[dict]:
        r = self._json("GET", "/api/games") or []
        return r if isinstance(r, list) else []

    def latest(self, game_id: str) -> Optional[dict]:
        _check_game_id(game_id)
        r = self._json("GET", f"/api/games/{game_id}/latest")
        return _check_version_info(r) if r is not None else None

    def versions(self, game_id: str) -> list[dict]:
        _check_game_id(game_id)
        r = self._json("GET", f"/api/games/{game_id}/versions") or []
        return [_check_version_info(v) for v in r] if isinstance(r, list) else []

    def upload(self, game_id: str, name: str, data: bytes, content_hash: str,
               base_version: Optional[int], device: str, force: bool) -> dict:
        _check_game_id(game_id)
        if len(data) > self.max_bytes:
            raise SyncError("Saves are larger than max_archive_mb; raise it in the config if this is expected")
        return _check_version_info(self._json("POST", f"/api/games/{game_id}/versions", data=data, query={
            "content_hash": content_hash,
            "base_version": base_version,
            "device": device,
            "name": name,
            "force": "true" if force else "false",
        }, headers={"Content-Type": "application/zip"}))

    def download(self, game_id: str, version: int) -> tuple[bytes, Optional[str]]:
        _check_game_id(game_id)
        version = int(version)
        status, headers, body = self._request("GET", f"/api/games/{game_id}/versions/{version}/download")
        if status == 404:
            raise SyncError(f"Version {version} of '{game_id}' not found on server")
        expected = {k.lower(): v for k, v in headers.items()}.get("x-zip-sha256")
        if expected and hashlib.sha256(body).hexdigest() != expected:
            raise SyncError("Downloaded archive failed its checksum; try again")
        return body, expected


# --------------------------------------------------------------------------
# Sync engine
# --------------------------------------------------------------------------

def _check_game_id(game_id: str) -> None:
    if not GAME_ID_RE.match(game_id or ""):
        raise SyncError(f"Invalid game id {game_id!r}")


def decide(local_hash: Optional[str], server: Optional[dict], state: Optional[dict]) -> str:
    """Pick one of: nothing, in_sync, upload, download, conflict."""
    if local_hash is None and server is None:
        return "nothing"
    if server is None:
        return "upload"
    if local_hash is None:
        return "download"
    if local_hash == server["content_hash"]:
        return "in_sync"
    if state is None:
        return "conflict"   # first sync on this device and the two differ
    local_changed = local_hash != state.get("hash")
    server_changed = server["version"] != state.get("version")
    if local_changed and not server_changed:
        return "upload"
    if server_changed and not local_changed:
        return "download"
    if not local_changed and not server_changed:
        # Hashes differ only because devices track different subsets
        # (e.g. a location one device doesn't have). Nothing changed.
        return "in_sync"
    return "conflict"


ACTION_LABELS = {
    "nothing": "No saves anywhere yet",
    "in_sync": "Up to date",
    "upload": "Local is newer: will upload",
    "download": "Cloud is newer: will download",
    "conflict": "Conflict: both changed",
}


class SyncLock:
    """Exclusive lock on a file, shared by every SaveSync process for one config."""

    def __init__(self, path: Path, timeout: float = 120):
        self.path = Path(path)
        self.timeout = timeout
        self._f = None

    def _try_lock(self) -> bool:
        try:
            if os.name == "nt":
                import msvcrt
                self._f.seek(0)
                msvcrt.locking(self._f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __enter__(self) -> "SyncLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, "a+b")
        deadline = time.monotonic() + self.timeout
        while not self._try_lock():
            if time.monotonic() > deadline:
                self._f.close()
                self._f = None
                raise SyncError("Another SaveSync sync is still running; try again in a moment")
            time.sleep(0.2)
        return self

    def __exit__(self, *exc) -> None:
        if self._f is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._f.seek(0)
                msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._f.fileno(), fcntl.LOCK_UN)
        finally:
            self._f.close()
            self._f = None


class _NoVpn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class SyncEngine:
    def vpn(self, log: Optional[Callable[[str], None]] = None):
        """Context manager that brings the configured WireGuard tunnel up for the
        duration of a user-initiated operation (no-op when the VPN isn't enabled)."""
        if not self.cfg.vpn.enabled:
            return _NoVpn()
        import savesync_vpn   # imported lazily: only needed when a VPN is configured
        return savesync_vpn.VpnSession(self.cfg.vpn, self.cfg.data_dir, self.client, log=log)

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = ServerClient(cfg.server_url, cfg.api_key, cfg.timeout, ca_cert=cfg.ca_cert,
                                   allow_insecure_http=cfg.allow_insecure_http,
                                   max_bytes=cfg.max_archive_mb * 1024 * 1024)
        self.state_path = cfg.data_dir / "state.json"

    # state ---------------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_state(self, game_id: str, version: int, content_hash: Optional[str]) -> None:
        state = self._load_state()
        state[game_id] = {"version": version, "hash": content_hash,
                          "synced_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        write_private(self.state_path, json.dumps(state, indent=2))

    # operations ----------------------------------------------------------
    def status(self, game: GameConfig) -> dict:
        files = collect_files(game)
        local_hash = hash_files(files)
        server = self.client.latest(game.id)
        state = self._load_state().get(game.id)
        action = decide(local_hash, server, state)
        return {
            "id": game.id,
            "name": game.name,
            "path": "\n".join(str(l.path) for l in game.locations),
            "path_exists": any(l.path.is_dir() for l in game.locations),
            "local_files": len(files),
            "local_hash": local_hash,
            "server": server,
            "last_sync": state,
            "action": action,
            "label": ACTION_LABELS[action],
        }

    def sync(self, game: GameConfig, mode: str = "auto", version: Optional[int] = None) -> dict:
        """mode: 'auto' (safe), 'push' (force local -> cloud), 'pull' (force cloud -> local).

        Holds a cross-process lock, so the tray app, the main window and the CLI
        (used by the Playnite extension) never sync at the same time."""
        with SyncLock(self.cfg.data_dir / "sync.lock"):
            return self._sync(game, mode, version)

    def _sync(self, game: GameConfig, mode: str, version: Optional[int]) -> dict:
        files = collect_files(game)
        local_hash = hash_files(files)
        server = self.client.latest(game.id)
        state = self._load_state().get(game.id)

        if mode == "push":
            action = "upload" if local_hash else "nothing"
            if local_hash is None:
                raise SyncError(f"No local saves found for {game.name} at {game.path}")
        elif mode == "pull":
            if server is None:
                raise SyncError(f"No cloud saves exist for {game.name} yet")
            action = "download"
        else:
            action = decide(local_hash, server, state)

        result = {"id": game.id, "name": game.name, "action": action}

        if action == "nothing":
            result["message"] = "No saves on this device or the server yet"
        elif action == "in_sync":
            self._save_state(game.id, server["version"], local_hash)
            result["message"] = f"Up to date (v{server['version']})"
        elif action == "conflict":
            result["message"] = (
                "Both this device and the cloud changed since the last sync. "
                "Choose push (keep this device) or pull (keep the cloud)."
            )
            result["server"] = server
        elif action == "upload":
            extra = []
            if server and game.named:
                old, _ = self.client.download(game.id, server["version"])
                extra = foreign_members(old, game)
            data = build_zip(files, extra)
            base = state.get("version") if state else None
            info = self.client.upload(game.id, game.name, data, local_hash, base,
                                      self.cfg.device_name, force=(mode == "push"))
            self._save_state(game.id, info["version"], local_hash)
            result["message"] = f"Uploaded {len(files)} file(s) as v{info['version']}"
            result["version"] = info["version"]
        elif action == "download":
            target = version if version is not None else server["version"]
            data, _ = self.client.download(game.id, target)
            backup = backup_local(self.cfg, game, files)
            skipped = extract_zip(data, game, staging_root=self.cfg.data_dir / "staging",
                                  max_unpacked=self.cfg.max_unpacked_mb * 1024 * 1024)
            new_hash = hash_files(collect_files(game))
            if skipped:
                result["skipped_locations"] = skipped
            # Pulling an older version is a rollback: record it as a local change on
            # top of the latest version, so the next sync uploads it instead of
            # immediately re-downloading the newer one.
            recorded_hash = new_hash if target == server["version"] else "rollback"
            self._save_state(game.id, server["version"], recorded_hash)
            result["message"] = f"Downloaded v{target}" + (f" (backup: {backup.name})" if backup else "")
            if skipped:
                result["message"] += f"; kept on server only (no folder here): {', '.join(skipped)}"
            result["version"] = target
            result["backup"] = str(backup) if backup else None
        return result
