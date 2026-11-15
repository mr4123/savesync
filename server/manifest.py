"""Builds a compact save-location database from the Ludusavi community manifest.

Only the *data* (where each game keeps its saves) is used. The output keeps:
  games[name] = {"f": [[pattern, [os...] | null], ...], "i": [installDir...], "s": steamId}
for file entries tagged "save" (or untagged). Config-only entries are dropped on
purpose: graphics/controller settings usually differ between a PC and a Deck.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

import yaml

log = logging.getLogger("savesync.manifest")

DEFAULT_URL = "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/master/data/manifest.yaml"
REFRESH_SECONDS = 24 * 3600
MAX_MANIFEST_BYTES = 200 * 1024 * 1024   # upstream is ~18 MB


def compact(raw: dict) -> dict:
    games = {}
    for name, g in raw.items():
        if not isinstance(g, dict) or not isinstance(name, str):
            continue
        entries = []
        for pattern, meta in (g.get("files") or {}).items():
            meta = meta or {}
            tags = meta.get("tags") or []
            if tags and "save" not in tags:
                continue
            pattern = str(pattern).replace("\\", "/")
            if not pattern.startswith("<"):
                continue  # absolute paths like C:/... can't be mapped between devices
            if any(seg in ("..", "~") or ":" in seg for seg in pattern.split("/")) or "\x00" in pattern:
                continue  # never let a manifest entry point outside its anchor folder
            conds = meta.get("when") or []
            if pattern.startswith("<root>"):
                # <root> means the store's root; for Steam that's Steam Cloud's userdata.
                conds = [c for c in conds if (c or {}).get("store") != "steam"]
                if meta.get("when") and not conds:
                    continue
            oses = None
            if conds and all((c or {}).get("os") for c in conds):
                oses = sorted({c["os"] for c in conds})
            entries.append([pattern, oses])
        if not entries:
            continue
        out = {"f": entries}
        if g.get("installDir"):
            out["i"] = sorted(g["installDir"].keys())
        steam_id = (g.get("steam") or {}).get("id")
        if steam_id:
            out["s"] = steam_id
        games[name] = out
    return {"generated_at": int(time.time()), "games": games}


class ManifestStore:
    def __init__(self, data_dir: Path, url: str = DEFAULT_URL, local_yaml: Optional[str] = None):
        self.path = data_dir / "manifest.json.gz"
        self.meta_path = data_dir / "manifest.meta.json"
        self.url = url
        self.local_yaml = local_yaml
        self.error: Optional[str] = None
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.path.exists()

    def etag(self) -> Optional[str]:
        try:
            return json.loads(self.meta_path.read_text())["etag"]
        except Exception:
            return None

    def _meta(self) -> dict:
        try:
            return json.loads(self.meta_path.read_text())
        except Exception:
            return {}

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            meta = self._meta()
            if not force and self.ready and time.time() - meta.get("checked_at", 0) < REFRESH_SECONDS:
                return
            try:
                if self.local_yaml:
                    text = Path(self.local_yaml).read_bytes()
                    upstream_etag = hashlib.sha256(text).hexdigest()
                else:
                    req = urllib.request.Request(self.url, headers={"User-Agent": "savesync-server"})
                    if self.ready and meta.get("upstream_etag"):
                        req.add_header("If-None-Match", meta["upstream_etag"])
                    try:
                        if not self.url.lower().startswith("https://"):
                            raise ValueError("SAVESYNC_MANIFEST_URL must be https://")
                        with urllib.request.urlopen(req, timeout=300) as resp:
                            text = resp.read(MAX_MANIFEST_BYTES + 1)
                            if len(text) > MAX_MANIFEST_BYTES:
                                raise ValueError("manifest download is unexpectedly large")
                            upstream_etag = resp.headers.get("ETag")
                    except urllib.error.HTTPError as e:
                        if e.code == 304:
                            meta["checked_at"] = time.time()
                            self.meta_path.write_text(json.dumps(meta))
                            log.info("manifest unchanged upstream")
                            return
                        raise
                if self.ready and upstream_etag and upstream_etag == meta.get("upstream_etag"):
                    meta["checked_at"] = time.time()
                    self.meta_path.write_text(json.dumps(meta))
                    return

                t0 = time.time()
                loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
                parsed = yaml.load(text, Loader=loader)   # Safe loader: plain data only
                if not isinstance(parsed, dict):
                    raise ValueError("manifest is not a mapping")
                data = compact(parsed)
                blob = gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 6)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_bytes(blob)
                os.replace(tmp, self.path)
                self.meta_path.write_text(json.dumps({
                    "etag": hashlib.sha256(blob).hexdigest()[:32],
                    "upstream_etag": upstream_etag,
                    "checked_at": time.time(),
                    "games": len(data["games"]),
                }))
                self.error = None
                log.info("manifest built: %d games, %d KiB, %.1fs",
                         len(data["games"]), len(blob) // 1024, time.time() - t0)
            except Exception as e:  # keep serving the old copy
                self.error = f"{type(e).__name__}: {e}"
                log.exception("manifest refresh failed")

    def run_forever(self) -> None:
        while True:
            self.refresh()
            time.sleep(3600)
