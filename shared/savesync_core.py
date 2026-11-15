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
"""
from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Optional

__version__ = "0.1.0"

GAME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
LOCATION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,119}$")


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


def load_config(config_path: Path, home: Optional[str] = None) -> Config:
    config_path = Path(config_path)
    if not config_path.exists():
        raise SyncError(f"Config not found: {config_path}")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SyncError(
            f"Config is not valid JSON ({config_path}): {e}. "
            "Tip: use forward slashes in Windows paths, or escape backslashes as \\\\."
        ) from e

    for key in ("server_url", "api_key", "device_name"):
        if not raw.get(key):
            raise SyncError(f"Config is missing '{key}'")

    games = []
    seen = set()
    for g in raw.get("games", []):
        gid = str(g.get("id", "")).strip()
        if not GAME_ID_RE.match(gid):
            raise SyncError(f"Invalid game id '{gid}': use lowercase letters, digits, '.', '_' or '-'")
        if gid in seen:
            raise SyncError(f"Duplicate game id '{gid}'")
        seen.add(gid)
        if g.get("locations"):
            locs = []
            for loc in g["locations"]:
                lname = str(loc.get("name", ""))
                if not LOCATION_NAME_RE.match(lname) or lname.endswith((" ", ".")):
                    raise SyncError(f"Game '{gid}': invalid location name '{lname}'")
                if any(l.name.lower() == lname.lower() for l in locs):
                    raise SyncError(f"Game '{gid}': duplicate location name '{lname}'")
                if not loc.get("path"):
                    raise SyncError(f"Game '{gid}': location '{lname}' has no 'path'")
                locs.append(Location(lname, expand_path(loc["path"], home),
                                     list(loc.get("include") or []), list(loc.get("exclude") or [])))
        elif g.get("path"):
            locs = [Location("", expand_path(g["path"], home),
                             list(g.get("include") or []), list(g.get("exclude") or []))]
        else:
            raise SyncError(f"Game '{gid}' needs a 'path' or 'locations'")
        games.append(GameConfig(id=gid, name=g.get("name") or gid, locations=locs))

    return Config(
        server_url=raw["server_url"].rstrip("/"),
        api_key=raw["api_key"],
        device_name=raw["device_name"],
        games=games,
        data_dir=config_path.parent,
        keep_local_backups=int(raw.get("keep_local_backups", 10)),
        timeout=int(raw.get("timeout", 15)),
        detect=dict(raw.get("detect") or {}),
    )


def write_example_config(config_path: Path) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(EXAMPLE_CONFIG, indent=2), encoding="utf-8")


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


def collect_location(loc: Location) -> list[tuple[str, Path]]:
    """(path relative to the location, absolute path) for every tracked file."""
    root = loc.path
    if not root.is_dir():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in filenames:
            full = Path(dirpath) / fn
            if not full.is_file():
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
    p = PurePosixPath(name.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or (p.parts and ":" in p.parts[0]):
        raise SyncError(f"Refusing unsafe path in archive: {name}")
    return p.as_posix()


def extract_zip(data: bytes, game: GameConfig) -> list[str]:
    """Replace the tracked files with the archive's contents.

    Returns the names of archive locations this device has no folder for
    (their files are left on the server and preserved by later uploads)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise SyncError(f"Downloaded archive is corrupt: {e}") from e
    with zf:
        bad = zf.testzip()
        if bad:
            raise SyncError(f"Downloaded archive is corrupt at {bad}")
        members, skipped = [], set()
        for info in zf.infolist():
            if info.is_dir():
                continue
            routed = _route(game, _safe_member(info.filename))
            if routed is None:
                skipped.add(info.filename.split("/", 1)[0])
            else:
                members.append((info, routed))

        for _, full in collect_files(game):
            full.unlink()

        for info, (loc, rel) in members:
            target = loc.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            try:
                ts = time.mktime(info.date_time + (0, 0, -1))
                os.utime(target, (ts, ts))
            except (OverflowError, ValueError, OSError):
                pass
    return sorted(skipped)


def backup_local(cfg: Config, game: GameConfig, files: list[tuple[str, Path]]) -> Optional[Path]:
    if not files:
        return None
    bdir = cfg.data_dir / "backups" / game.id
    bdir.mkdir(parents=True, exist_ok=True)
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

class ServerClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 15):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(self, method: str, path: str, *, query: Optional[dict] = None,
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
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, dict(e.headers), b""
            body = e.read()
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
            raise SyncError(f"Server error {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise SyncError(f"Cannot reach server at {self.base_url}: {e.reason}") from None
        except TimeoutError:
            raise SyncError(f"Timed out talking to {self.base_url}") from None

    def _json(self, method: str, path: str, **kw):
        status, _, body = self._request(method, path, **kw)
        if status == 404:
            return None
        return json.loads(body)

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

    def latest(self, game_id: str) -> Optional[dict]:
        return self._json("GET", f"/api/games/{game_id}/latest")

    def versions(self, game_id: str) -> list[dict]:
        return self._json("GET", f"/api/games/{game_id}/versions") or []

    def upload(self, game_id: str, name: str, data: bytes, content_hash: str,
               base_version: Optional[int], device: str, force: bool) -> dict:
        return self._json("POST", f"/api/games/{game_id}/versions", data=data, query={
            "content_hash": content_hash,
            "base_version": base_version,
            "device": device,
            "name": name,
            "force": "true" if force else "false",
        }, headers={"Content-Type": "application/zip"})

    def download(self, game_id: str, version: int) -> tuple[bytes, Optional[str]]:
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


class SyncEngine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = ServerClient(cfg.server_url, cfg.api_key, cfg.timeout)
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
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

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
        """mode: 'auto' (safe), 'push' (force local -> cloud), 'pull' (force cloud -> local)."""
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
            skipped = extract_zip(data, game)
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
