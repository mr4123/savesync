"""Decky Loader backend for SaveSync. Wraps the shared savesync_core module."""
import asyncio
import json
import os
import sys

import decky

# Decky adds py_modules/ to sys.path, but be explicit for older loaders.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "py_modules"))
import savesync_core as core  # noqa: E402
import savesync_detect as detect  # noqa: E402

_last_scan: dict[str, dict] = {}   # candidate key -> candidate, from the latest scan

CONFIG_PATH = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "config.json")

# Typical Proton prefix layout, used in the example config written on first run.
DECK_EXAMPLE = dict(core.EXAMPLE_CONFIG)
DECK_EXAMPLE["device_name"] = "steam-deck"
DECK_EXAMPLE["games"] = [{
    "id": "example-game",
    "name": "Example Game",
    "path": "~/.local/share/Steam/steamapps/compatdata/<APPID>/pfx/drive_c/users/steamuser/AppData/Roaming/ExampleGame",
    "include": [],
    "exclude": ["*.log"],
}]


def _engine() -> core.SyncEngine:
    cfg = core.load_config(core.Path(CONFIG_PATH), home=decky.DECKY_USER_HOME)
    return core.SyncEngine(cfg)


def _err(e: Exception) -> dict:
    return {"ok": False, "error": str(e), "config_path": CONFIG_PATH}


class Plugin:
    async def get_status(self) -> dict:
        def work():
            engine = _engine()
            games = []
            for g in engine.cfg.games:
                try:
                    games.append(engine.status(g))
                except core.SyncError as e:
                    games.append({"id": g.id, "name": g.name, "path": str(g.path),
                                  "action": "error", "label": str(e)})
            return {"ok": True, "device": engine.cfg.device_name,
                    "server": engine.cfg.server_url, "config_path": CONFIG_PATH, "games": games}
        try:
            return await asyncio.to_thread(work)
        except core.SyncError as e:
            return _err(e)
        except Exception as e:  # never crash the panel
            decky.logger.exception("get_status failed")
            return _err(e)

    async def sync_game(self, game_id: str, mode: str = "auto") -> dict:
        if mode not in ("auto", "push", "pull"):
            return _err(ValueError(f"bad mode {mode}"))

        def work():
            engine = _engine()
            return engine.sync(engine.cfg.game(game_id), mode=mode)
        try:
            result = await asyncio.to_thread(work)
            decky.logger.info(f"sync {game_id} ({mode}): {result.get('message')}")
            return {"ok": True, **result}
        except core.ConflictError as e:
            return {"ok": True, "id": game_id, "action": "conflict", "message": str(e)}
        except core.SyncError as e:
            return _err(e)
        except Exception as e:
            decky.logger.exception("sync_game failed")
            return _err(e)

    async def sync_all(self) -> dict:
        def work():
            engine = _engine()
            results = []
            for g in engine.cfg.games:
                try:
                    results.append({"ok": True, **engine.sync(g)})
                except core.ConflictError as e:
                    results.append({"ok": True, "id": g.id, "name": g.name, "action": "conflict", "message": str(e)})
                except core.SyncError as e:
                    results.append({"ok": False, "id": g.id, "name": g.name, "error": str(e)})
            return {"ok": True, "results": results}
        try:
            return await asyncio.to_thread(work)
        except core.SyncError as e:
            return _err(e)
        except Exception as e:
            decky.logger.exception("sync_all failed")
            return _err(e)

    async def detect_games(self) -> dict:
        """Scan Proton/Wine prefixes and native paths for games with known save locations."""
        def work():
            engine = _engine()
            manifest = detect.fetch_manifest(engine.cfg, engine.client, log=decky.logger.info)
            contexts, steam_ids = detect.default_contexts(home=decky.DECKY_USER_HOME,
                                                         detect_cfg=engine.cfg.detect)
            found = detect.detect(manifest, contexts, steam_ids, [g.id for g in engine.cfg.games])
            _last_scan.clear()
            _last_scan.update({c["key"]: c for c in found})
            home = decky.DECKY_USER_HOME.rstrip("/")
            for c in found:
                for loc in c["locations"]:
                    if loc["path"].startswith(home + "/"):
                        loc["display"] = "~" + loc["path"][len(home):]
            return {
                "ok": True,
                "candidates": [c for c in found if not c["configured"]],
                "configured": sum(1 for c in found if c["configured"]),
                "scanned": len(contexts),
            }
        try:
            return await asyncio.to_thread(work)
        except core.SyncError as e:
            return _err(e)
        except Exception as e:
            decky.logger.exception("detect_games failed")
            return _err(e)

    async def add_games(self, keys: list) -> dict:
        def work():
            chosen, seen = [], set()
            for k in keys:
                c = _last_scan.get(k)
                if c and c["id"] not in seen:
                    seen.add(c["id"])
                    chosen.append(c)
            added = detect.add_to_config(core.Path(CONFIG_PATH), chosen, home=decky.DECKY_USER_HOME)
            return {"ok": True, "added": added}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            decky.logger.exception("add_games failed")
            return _err(e)

    async def _main(self):
        os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
        if not os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(DECK_EXAMPLE, f, indent=2)
            decky.logger.info(f"Wrote example config to {CONFIG_PATH}")
        decky.logger.info(f"SaveSync loaded (core {core.__version__}), config: {CONFIG_PATH}")

    async def _unload(self):
        pass
