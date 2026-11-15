"""SaveSync server: stores versioned save archives per game.

Env vars:
  SAVESYNC_API_KEY          required, 16+ characters; clients send "Authorization: Bearer <key>"
  SAVESYNC_DATA             data directory (default ./data)
  SAVESYNC_KEEP_VERSIONS    versions kept per game (default 20)
  SAVESYNC_MAX_UPLOAD_MB    max archive size (default 512)
  SAVESYNC_MAX_UNPACKED_MB  max total uncompressed size of an archive (default 4096)
  SAVESYNC_AUTH_MAX_FAILS   failed logins per IP before a 5-minute lockout (default 10)

Security notes: archives are validated (safe member names, no symlinks, size
limits) before they are stored, because every other device will extract them.
The server never extracts archives itself.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import zipfile
from pathlib import PurePosixPath
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from manifest import DEFAULT_URL as DEFAULT_MANIFEST_URL, ManifestStore

DATA_DIR = Path(os.environ.get("SAVESYNC_DATA", "./data")).resolve()
API_KEY = os.environ.get("SAVESYNC_API_KEY", "")
KEEP_VERSIONS = max(1, int(os.environ.get("SAVESYNC_KEEP_VERSIONS", "20")))
MAX_UPLOAD = int(os.environ.get("SAVESYNC_MAX_UPLOAD_MB", "512")) * 1024 * 1024
MAX_UNPACKED = int(os.environ.get("SAVESYNC_MAX_UNPACKED_MB", "4096")) * 1024 * 1024
MAX_MEMBERS = 100_000
AUTH_MAX_FAILS = max(1, int(os.environ.get("SAVESYNC_AUTH_MAX_FAILS", "10")))
AUTH_WINDOW = 300      # seconds in which failures are counted
AUTH_LOCKOUT = 300     # seconds an IP is locked out after too many failures

GAME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f]*$")   # no control characters in device/name
WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)

log = logging.getLogger("savesync")

if len(API_KEY) < 16 or API_KEY in ("change-me", "changeme", "paste-your-api-key-here"):
    raise SystemExit("SAVESYNC_API_KEY must be set to a random value of at least 16 characters.\n"
                     "Generate one with: python3 -c \"import secrets; print(secrets.token_urlsafe(32))\"")

os.umask(0o077)   # archives and the database are readable by the server user only
DATA_DIR.mkdir(parents=True, exist_ok=True)
for _d in (DATA_DIR / "archives", DATA_DIR / "tmp"):
    _d.mkdir(exist_ok=True)
for _stale in (DATA_DIR / "tmp").glob("*.upload"):   # interrupted uploads
    _stale.unlink(missing_ok=True)
if not os.access(DATA_DIR, os.W_OK):
    raise SystemExit(f"Data directory {DATA_DIR} is not writable by uid {os.getuid()}")
DB_PATH = DATA_DIR / "savesync.db"

MANIFEST = ManifestStore(
    DATA_DIR,
    url=os.environ.get("SAVESYNC_MANIFEST_URL", DEFAULT_MANIFEST_URL),
    local_yaml=os.environ.get("SAVESYNC_MANIFEST_FILE") or None,
)


@asynccontextmanager
async def lifespan(_app):
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=MANIFEST.run_forever, name="manifest", daemon=True).start()
    yield


# No interactive docs/OpenAPI schema: nothing unauthenticated beyond /api/health.
app = FastAPI(title="SaveSync", version="0.3.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response
_write_lock = asyncio.Lock()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


with closing(db()) as _c, _c:
    _c.executescript("""
    CREATE TABLE IF NOT EXISTS games (
        game_id TEXT PRIMARY KEY,
        name    TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS versions (
        game_id      TEXT NOT NULL,
        version      INTEGER NOT NULL,
        created_at   REAL NOT NULL,
        device       TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        zip_sha256   TEXT NOT NULL,
        size         INTEGER NOT NULL,
        PRIMARY KEY (game_id, version)
    );
    """)


_auth_failures: dict[str, list[float]] = {}   # ip -> [count, window_start, locked_until]
_auth_lock = threading.Lock()


def require_key(request: Request) -> None:
    """Constant-time API key check with per-IP lockout after repeated failures.

    Behind a reverse proxy all clients share the proxy's IP, so a lockout
    applies to everyone until it expires (5 minutes)."""
    ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    with _auth_lock:
        rec = _auth_failures.get(ip)
        if rec and rec[2] > now:
            raise HTTPException(429, "Too many failed attempts; try again later",
                                headers={"Retry-After": str(int(rec[2] - now) + 1)})
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if hmac.compare_digest(token.encode("utf-8", "replace"), API_KEY.encode()):
        with _auth_lock:
            _auth_failures.pop(ip, None)
        return
    with _auth_lock:
        if len(_auth_failures) > 10_000:   # bound memory under a spray of IPs
            _auth_failures.clear()
        rec = _auth_failures.get(ip)
        if not rec or now - rec[1] > AUTH_WINDOW:
            rec = [0, now, 0.0]
        rec[0] += 1
        if rec[0] >= AUTH_MAX_FAILS:
            rec[2] = now + AUTH_LOCKOUT
            log.warning("locking out %s for %ds after %d failed API key attempts", ip, AUTH_LOCKOUT, rec[0])
        _auth_failures[ip] = rec
    raise HTTPException(401, "Invalid API key")


def check_text(value: Optional[str], what: str) -> Optional[str]:
    if value is not None and not TEXT_RE.match(value):
        raise HTTPException(400, f"Invalid characters in {what}")
    return value


def validate_archive(path: Path) -> None:
    """Reject archives that could hurt a client that extracts them."""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_MEMBERS:
                raise HTTPException(400, "Archive has too many files")
            total = 0
            for info in infos:
                name = info.filename
                p = PurePosixPath(name)
                parts = [x for x in p.parts if x not in ("", ".")]
                if ("\\" in name or p.is_absolute() or not parts or ".." in parts
                        or any(":" in x or not TEXT_RE.match(x) or x != x.rstrip(" .") or WIN_RESERVED.match(x)
                               for x in parts)):
                    raise HTTPException(400, f"Unsafe file name in archive: {name!r}")
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise HTTPException(400, f"Symlinks are not allowed in archives: {name!r}")
                if info.flag_bits & 0x1:
                    raise HTTPException(400, "Encrypted archives are not supported")
                total += info.file_size
                if total > MAX_UNPACKED:
                    raise HTTPException(400, "Archive expands to more than the allowed size")
    except zipfile.BadZipFile:
        raise HTTPException(400, "Body must be a valid zip archive") from None


def check_game_id(game_id: str) -> str:
    if not GAME_ID_RE.match(game_id):
        raise HTTPException(400, "Invalid game id")
    return game_id


def archive_path(game_id: str, version: int) -> Path:
    return DATA_DIR / "archives" / game_id / f"{version:06d}.zip"


def row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["created_at_iso"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(d["created_at"]))
    return d


def latest_row(conn: sqlite3.Connection, game_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM versions WHERE game_id=? ORDER BY version DESC LIMIT 1", (game_id,)
    ).fetchone()


@app.get("/api/health")
def health():
    return {"ok": True, "version": app.version}


@app.get("/api/manifest", dependencies=[Depends(require_key)])
def get_manifest(request: Request):
    """Compact save-location database (gzipped JSON) used by client detection."""
    if not MANIFEST.ready:
        msg = "Server is still downloading the game database; try again in a minute"
        if MANIFEST.error:
            msg = f"Server could not build the game database: {MANIFEST.error}"
        raise HTTPException(503, msg)
    etag = MANIFEST.etag()
    if etag and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return FileResponse(MANIFEST.path, media_type="application/gzip",
                        headers={"ETag": etag or ""})


@app.get("/api/games", dependencies=[Depends(require_key)])
def list_games():
    with closing(db()) as conn:
        games = conn.execute("SELECT * FROM games ORDER BY name").fetchall()
        out = []
        for g in games:
            latest = latest_row(conn, g["game_id"])
            out.append({**dict(g), "latest": row_to_dict(latest) if latest else None})
        return out


@app.get("/api/games/{game_id}/latest", dependencies=[Depends(require_key)])
def get_latest(game_id: str):
    check_game_id(game_id)
    with closing(db()) as conn:
        r = latest_row(conn, game_id)
    if not r:
        raise HTTPException(404, "No versions for this game")
    return row_to_dict(r)


@app.get("/api/games/{game_id}/versions", dependencies=[Depends(require_key)])
def list_versions(game_id: str):
    check_game_id(game_id)
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT * FROM versions WHERE game_id=? ORDER BY version DESC", (game_id,)
        ).fetchall()
    return [row_to_dict(r) for r in rows]


@app.get("/api/games/{game_id}/versions/{version}/download", dependencies=[Depends(require_key)])
def download(game_id: str, version: int):
    check_game_id(game_id)
    with closing(db()) as conn:
        r = conn.execute(
            "SELECT * FROM versions WHERE game_id=? AND version=?", (game_id, version)
        ).fetchone()
    path = archive_path(game_id, version)
    if not r or not path.exists():
        raise HTTPException(404, "Version not found")
    return FileResponse(
        path, media_type="application/zip",
        filename=f"{game_id}-v{version}.zip",
        headers={"X-Zip-Sha256": r["zip_sha256"], "X-Content-Hash": r["content_hash"]},
    )


@app.post("/api/games/{game_id}/versions", dependencies=[Depends(require_key)])
async def upload(
    game_id: str,
    request: Request,
    content_hash: str = Query(...),
    device: str = Query(..., max_length=64),
    name: Optional[str] = Query(None, max_length=128),
    base_version: Optional[int] = Query(None),
    force: bool = Query(False),
):
    check_game_id(game_id)
    if not HASH_RE.match(content_hash):
        raise HTTPException(400, "content_hash must be a sha256 hex digest")
    check_text(device, "device")
    check_text(name, "name")

    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise HTTPException(400, "Bad Content-Length") from None
    if declared > MAX_UPLOAD:
        raise HTTPException(413, "Archive too large")

    # Stream to a private temp file (not RAM), hashing as we go.
    fd, tmp_name = tempfile.mkstemp(dir=DATA_DIR / "tmp", suffix=".upload")
    tmp = Path(tmp_name)
    try:
        sha, size = hashlib.sha256(), 0
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise HTTPException(413, "Archive too large")
                sha.update(chunk)
                f.write(chunk)
        await asyncio.to_thread(validate_archive, tmp)
        zip_sha = sha.hexdigest()
        async with _write_lock:
            return await asyncio.to_thread(_store_upload, game_id, tmp, size, zip_sha, content_hash,
                                           device, name, base_version, force)
    finally:
        tmp.unlink(missing_ok=True)


def _store_upload(game_id: str, tmp: Path, size: int, zip_sha: str, content_hash: str, device: str,
                  name: Optional[str], base_version: Optional[int], force: bool) -> dict:
    pruned: list[Path] = []
    with closing(db()) as conn, conn:
        latest = latest_row(conn, game_id)
        if latest and not force and base_version != latest["version"]:
            raise HTTPException(
                409,
                f"Cloud has v{latest['version']} from '{latest['device']}', "
                f"but this upload is based on {('v' + str(base_version)) if base_version else 'nothing'}",
            )
        if latest and latest["content_hash"] == content_hash:
            return row_to_dict(latest)   # identical content: no new version

        version = (latest["version"] + 1) if latest else 1
        path = archive_path(game_id, version)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, path)

        conn.execute(
            "INSERT INTO games (game_id, name) VALUES (?, ?) "
            "ON CONFLICT(game_id) DO UPDATE SET name=excluded.name",
            (game_id, name or game_id),
        )
        conn.execute(
            "INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (game_id, version, time.time(), device, content_hash, zip_sha, size),
        )

        # prune old versions
        old = conn.execute(
            "SELECT version FROM versions WHERE game_id=? ORDER BY version DESC LIMIT -1 OFFSET ?",
            (game_id, KEEP_VERSIONS),
        ).fetchall()
        for r in old:
            pruned.append(archive_path(game_id, r["version"]))
            conn.execute("DELETE FROM versions WHERE game_id=? AND version=?", (game_id, r["version"]))

        row = row_to_dict(conn.execute(
            "SELECT * FROM versions WHERE game_id=? AND version=?", (game_id, version)
        ).fetchone())
    for p in pruned:   # only after the commit succeeded
        p.unlink(missing_ok=True)
    return row
