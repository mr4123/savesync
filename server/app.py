"""SaveSync server: stores versioned save archives per game.

Env vars:
  SAVESYNC_API_KEY        required; clients send it as "Authorization: Bearer <key>"
  SAVESYNC_DATA           data directory (default ./data)
  SAVESYNC_KEEP_VERSIONS  versions kept per game (default 20)
  SAVESYNC_MAX_UPLOAD_MB  max archive size (default 1024)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import sqlite3
import logging
import threading
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from manifest import DEFAULT_URL as DEFAULT_MANIFEST_URL, ManifestStore

DATA_DIR = Path(os.environ.get("SAVESYNC_DATA", "./data")).resolve()
API_KEY = os.environ.get("SAVESYNC_API_KEY", "")
KEEP_VERSIONS = max(1, int(os.environ.get("SAVESYNC_KEEP_VERSIONS", "20")))
MAX_UPLOAD = int(os.environ.get("SAVESYNC_MAX_UPLOAD_MB", "1024")) * 1024 * 1024

GAME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")

if not API_KEY:
    raise SystemExit("SAVESYNC_API_KEY must be set")

DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "archives").mkdir(exist_ok=True)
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


app = FastAPI(title="SaveSync", version="0.2.0", lifespan=lifespan)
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


def require_key(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if not hmac.compare_digest(token.encode(), API_KEY.encode()):
        raise HTTPException(401, "Invalid API key")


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

    declared = int(request.headers.get("content-length") or 0)
    if declared > MAX_UPLOAD:
        raise HTTPException(413, "Archive too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_UPLOAD:
            raise HTTPException(413, "Archive too large")
    if not body.startswith(b"PK"):
        raise HTTPException(400, "Body must be a zip archive")
    zip_sha = hashlib.sha256(body).hexdigest()

    async with _write_lock:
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
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(body)
            os.replace(tmp, path)

            conn.execute(
                "INSERT INTO games (game_id, name) VALUES (?, ?) "
                "ON CONFLICT(game_id) DO UPDATE SET name=excluded.name",
                (game_id, name or game_id),
            )
            conn.execute(
                "INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (game_id, version, time.time(), device, content_hash, zip_sha, len(body)),
            )

            # prune old versions
            old = conn.execute(
                "SELECT version FROM versions WHERE game_id=? ORDER BY version DESC LIMIT -1 OFFSET ?",
                (game_id, KEEP_VERSIONS),
            ).fetchall()
            for r in old:
                archive_path(game_id, r["version"]).unlink(missing_ok=True)
                conn.execute("DELETE FROM versions WHERE game_id=? AND version=?", (game_id, r["version"]))

            row = conn.execute(
                "SELECT * FROM versions WHERE game_id=? AND version=?", (game_id, version)
            ).fetchone()
            return row_to_dict(row)
