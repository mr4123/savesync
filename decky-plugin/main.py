"""Decky Loader backend for SaveSync. Wraps the shared savesync_core module.

Runs as the deck user (plugin.json has no "root" flag); keep it that way, the
plugin never needs elevated rights.
"""
import asyncio
import contextlib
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
# First-run config: no server yet, so the panel opens on "Server settings".
DECK_EXAMPLE = {"device_name": "steam-deck", "keep_local_backups": 10,
                "detect": {"install_roots": [], "prefixes": []}, "games": []}


def _engine() -> core.SyncEngine:
    cfg = core.load_config(core.Path(CONFIG_PATH), home=decky.DECKY_USER_HOME)
    return core.SyncEngine(cfg)


def _tilde(path: str) -> str:
    home = decky.DECKY_USER_HOME.rstrip("/")
    path = path.strip()
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def _nearest_existing(path: str) -> str:
    p = core.Path(path)
    while not p.is_dir() and p.parent != p:
        p = p.parent
    return str(p)


def _norm(name: str) -> str:
    return "".join(c for c in name.lower() if c.isalnum())


DECK_DEFAULTS = {"on_close": "ask", "warn_on_launch": True}


def _deck_settings(raw: dict) -> dict:
    d = raw.get("deck") if isinstance(raw.get("deck"), dict) else {}
    out = {**DECK_DEFAULTS, **{k: v for k, v in d.items() if k in ("on_close", "warn_on_launch")}}
    out["app_links"] = {str(k): str(v) for k, v in (d.get("app_links") or {}).items()} \
        if isinstance(d.get("app_links"), dict) else {}
    out["ignored_apps"] = [str(x) for x in d.get("ignored_apps") or []] \
        if isinstance(d.get("ignored_apps"), list) else []
    return out


def _update_deck_settings(fn) -> None:
    path = core.Path(CONFIG_PATH)
    with core.SyncLock(path.parent / "config.lock", timeout=10):
        raw = core.read_raw_config(path)
        d = _deck_settings(raw)
        fn(d)
        raw["deck"] = d
        core.write_raw_config(path, raw)


def _err(e: Exception) -> dict:
    return {"ok": False, "error": str(e), "config_path": CONFIG_PATH}


class Plugin:
    async def get_status(self, use_vpn: bool = False) -> dict:
        """use_vpn=True for the Refresh button: connects WireGuard first if configured and needed.
        The automatic check when the panel opens never does."""
        def work():
            engine = _engine()
            if not use_vpn:
                engine.client.timeout = min(engine.client.timeout, 5)   # automatic check: be quick off-network
            games = []
            with (engine.vpn(log=decky.logger.info) if use_vpn else contextlib.nullcontext()):
                for g in engine.cfg.games:
                    try:
                        games.append(engine.status(g))
                    except core.SyncError as e:
                        if engine.cfg.vpn.enabled and "Cannot reach server" in str(e):
                            games.append({"id": g.id, "name": g.name, "path": str(g.path), "action": "offline",
                                          "label": "Offline: VPN connects when you sync"})
                        else:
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
            with engine.vpn(log=decky.logger.info):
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
            with engine.vpn(log=decky.logger.info):
                for g in engine.cfg.games:
                    try:
                        results.append({"ok": True, **engine.sync(g)})
                    except core.ConflictError as e:
                        results.append({"ok": True, "id": g.id, "name": g.name, "action": "conflict",
                                        "message": str(e)})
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
            with engine.vpn(log=decky.logger.info):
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

    # ---- settings & editing (so the config never needs hand-editing) ----

    async def get_config(self) -> dict:
        try:
            raw = core.read_raw_config(core.Path(CONFIG_PATH))
        except core.SyncError as e:
            return _err(e)
        home = decky.DECKY_USER_HOME.rstrip("/")
        games = []
        for g in raw.get("games", []):
            locs = g.get("locations") or [{"name": "", "path": g.get("path", ""), "include": g.get("include") or []}]
            games.append({"id": g.get("id"), "name": g.get("name") or g.get("id"),
                          "locations": [{"name": l.get("name", ""), "path": l.get("path", ""),
                                         "abs": str(core.expand_path(l.get("path", ""), home)),
                                         "start": _nearest_existing(str(core.expand_path(l.get("path", "") or "~", home))),
                                         "include": l.get("include") or []} for l in locs]})
        example = raw.get("server_url") == core.EXAMPLE_CONFIG["server_url"]
        compat = os.path.join(home, ".local/share/Steam/steamapps/compatdata")
        return {"ok": True, "config_path": CONFIG_PATH, "home": home,
                "picker_start": compat if os.path.isdir(compat) else home,
                "server_url": "" if example else raw.get("server_url", ""),
                "device_name": raw.get("device_name") or "steam-deck",
                "ca_cert": raw.get("ca_cert", ""),
                "has_api_key": bool(raw.get("api_key")) and raw.get("api_key") != core.EXAMPLE_CONFIG["api_key"],
                "games": games}

    async def test_connection(self, server_url: str, api_key: str, ca_cert: str = "") -> dict:
        def work():
            raw = core.read_raw_config(core.Path(CONFIG_PATH))
            key = api_key or raw.get("api_key", "")
            ca = core.expand_path(ca_cert, decky.DECKY_USER_HOME) if ca_cert.strip() else None
            c = core.ServerClient(server_url, key, timeout=8, ca_cert=str(ca) if ca else None,
                                  allow_insecure_http=bool(raw.get("allow_insecure_http", False)))
            info = c.health()
            return {"ok": True, "version": info.get("version"), "games": len(c.games())}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    async def save_settings(self, server_url: str, api_key: str, device_name: str, ca_cert: str = "") -> dict:
        """Empty api_key keeps the current one; empty ca_cert clears it."""
        def work():
            key = api_key
            if not key:
                key = core.read_raw_config(core.Path(CONFIG_PATH)).get("api_key", "")
            ca = _tilde(ca_cert) if ca_cert.strip() else ""
            if ca and not core.expand_path(ca, decky.DECKY_USER_HOME).is_file():
                raise core.SyncError(f"CA certificate not found: {ca_cert}")
            core.save_settings(core.Path(CONFIG_PATH), server_url, key, device_name, ca_cert=ca)
            return {"ok": True}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    async def set_location_path(self, game_id: str, index: int, path: str) -> dict:
        def work():
            cfg_path = core.Path(CONFIG_PATH)
            g = dict(core.get_raw_game(cfg_path, game_id))
            p = _tilde(path)
            if g.get("locations"):
                locs = [dict(l) for l in g["locations"]]
                locs[int(index)]["path"] = p
                g["locations"] = locs
            else:
                g["path"] = p
            core.upsert_game(cfg_path, g, replace_id=game_id, home=decky.DECKY_USER_HOME)
            return {"ok": True}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    async def add_manual_game(self, name: str, game_id: str, location_name: str, path: str) -> dict:
        def work():
            gid = (game_id or "").strip() or core.game_id_for(name)
            game = {"id": gid, "name": name.strip() or gid,
                    "locations": [{"name": (location_name or "Saves").strip(), "path": _tilde(path)}]}
            core.upsert_game(core.Path(CONFIG_PATH), game, home=decky.DECKY_USER_HOME)
            return {"ok": True, "id": gid}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    async def remove_game(self, game_id: str) -> dict:
        try:
            await asyncio.to_thread(core.remove_game, core.Path(CONFIG_PATH), game_id)
            return {"ok": True}
        except Exception as e:
            return _err(e)

    async def list_versions(self, game_id: str) -> dict:
        try:
            def work():
                engine = _engine()
                with engine.vpn(log=decky.logger.info):
                    return engine.client.versions(game_id)
            versions = await asyncio.to_thread(work)
            return {"ok": True, "versions": versions}
        except Exception as e:
            return _err(e)

    async def restore_version(self, game_id: str, version: int) -> dict:
        def work():
            engine = _engine()
            with engine.vpn(log=decky.logger.info):
                return engine.sync(engine.cfg.game(game_id), mode="pull", version=int(version))
        try:
            return {"ok": True, **(await asyncio.to_thread(work))}
        except Exception as e:
            return _err(e)

    # ---- game start/stop hooks (called by the frontend's Steam lifetime listener) ----

    async def get_hooks(self) -> dict:
        try:
            d = _deck_settings(core.read_raw_config(core.Path(CONFIG_PATH)))
            return {"ok": True, "on_close": d["on_close"], "warn_on_launch": d["warn_on_launch"],
                    "linked": len(d["app_links"]), "ignored": len(d["ignored_apps"])}
        except Exception as e:
            return _err(e)

    async def save_hooks(self, on_close: str, warn_on_launch: bool) -> dict:
        if on_close not in ("ask", "auto", "off"):
            return _err(ValueError("bad on_close"))
        try:
            _update_deck_settings(lambda d: d.update(on_close=on_close, warn_on_launch=bool(warn_on_launch)))
            return {"ok": True}
        except Exception as e:
            return _err(e)

    async def forget_links(self) -> dict:
        try:
            _update_deck_settings(lambda d: d.update(app_links={}, ignored_apps=[]))
            return {"ok": True}
        except Exception as e:
            return _err(e)

    async def resolve_app(self, app_id: int, app_name: str) -> dict:
        """Which SaveSync game (if any) a Steam app is. Links are remembered.

        Order: remembered link -> a save folder inside compatdata/<app_id>/ ->
        same name. Unmatched non-Steam shortcuts get a list of candidates so the
        frontend can ask the user once."""
        def work():
            app = str(int(app_id))
            raw = core.read_raw_config(core.Path(CONFIG_PATH))
            d = _deck_settings(raw)
            cfg = core.load_config(core.Path(CONFIG_PATH), home=decky.DECKY_USER_HOME)
            games = {g.id: g for g in cfg.games}
            base = {"ok": True, "app_id": app, "is_shortcut": int(app_id) >= 0x80000000,
                    "on_close": d["on_close"], "warn_on_launch": d["warn_on_launch"]}
            if app in d["ignored_apps"]:
                return {**base, "game": None, "ignored": True}
            linked = d["app_links"].get(app)
            if linked in games:
                return {**base, "game": {"id": linked, "name": games[linked].name}}
            marker = f"/compatdata/{app}/"
            match = next((g for g in cfg.games if any(marker in str(l.path) + "/" for l in g.locations)), None)
            if match is None and app_name:
                want_norm, want_id = _norm(app_name), core.game_id_for(app_name)
                match = next((g for g in cfg.games if _norm(g.name) == want_norm or g.id == want_id), None)
            if match is not None:
                _update_deck_settings(lambda dd: dd["app_links"].__setitem__(app, match.id))
                return {**base, "game": {"id": match.id, "name": match.name}}
            return {**base, "game": None,
                    "candidates": sorted(({"id": g.id, "name": g.name} for g in cfg.games),
                                         key=lambda x: x["name"].lower())}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    async def link_app(self, app_id: int, game_id: str) -> dict:
        """Remember which SaveSync game an app is; empty game_id = never ask about this app."""
        def work():
            app = str(int(app_id))
            def upd(d):
                if game_id:
                    if not core.GAME_ID_RE.match(game_id):
                        raise core.SyncError("bad game id")
                    d["app_links"][app] = game_id
                    if app in d["ignored_apps"]:
                        d["ignored_apps"].remove(app)
                else:
                    d["app_links"].pop(app, None)
                    if app not in d["ignored_apps"]:
                        d["ignored_apps"].append(app)
            _update_deck_settings(upd)
            return {"ok": True}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    async def game_status(self, game_id: str) -> dict:
        def work():
            engine = _engine()
            engine.client.timeout = 5        # quick: this runs as a game starts, off-network shouldn't linger
            s = engine.status(engine.cfg.game(game_id))
            srv = s.get("server")
            return {"ok": True, "action": s["action"], "label": s["label"],
                    "server": {"version": srv["version"], "device": srv["device"],
                               "created_at": srv["created_at"]} if srv else None}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return _err(e)

    # ---- WireGuard ----

    async def get_vpn(self) -> dict:
        try:
            raw = core.read_raw_config(core.Path(CONFIG_PATH))
            v = raw.get("vpn") if isinstance(raw.get("vpn"), dict) else {}
            return {"ok": True, "enabled": bool(v.get("enabled", False)), "tunnel": v.get("tunnel", ""),
                    "when_needed": v.get("mode", "when_needed") == "when_needed"}
        except Exception as e:
            return _err(e)

    async def save_vpn(self, enabled: bool, tunnel: str, when_needed: bool) -> dict:
        try:
            await asyncio.to_thread(core.save_vpn_settings, core.Path(CONFIG_PATH), bool(enabled), tunnel,
                                    bool(when_needed))
            return {"ok": True}
        except Exception as e:
            return _err(e)

    async def list_vpn(self) -> dict:
        """VPN connections already set up on the Deck (Desktop Mode network settings)."""
        def work():
            import savesync_vpn
            return savesync_vpn.list_vpn_connections()
        try:
            return {"ok": True, "connections": await asyncio.to_thread(work)}
        except Exception as e:
            return _err(e)

    async def test_vpn(self, tunnel: str) -> dict:
        def work():
            import savesync_vpn
            cfg = core.load_config(core.Path(CONFIG_PATH), home=decky.DECKY_USER_HOME)
            client = core.ServerClient(cfg.server_url, cfg.api_key, 8, ca_cert=cfg.ca_cert,
                                       allow_insecure_http=cfg.allow_insecure_http)
            return savesync_vpn.test_connection(core.VpnConfig(enabled=True, tunnel=tunnel.strip()),
                                                cfg.data_dir, client)
        try:
            return {"ok": True, "message": await asyncio.to_thread(work)}
        except Exception as e:
            return _err(e)

    async def _main(self):
        os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
        if not os.path.exists(CONFIG_PATH):
            core.write_raw_config(core.Path(CONFIG_PATH), DECK_EXAMPLE)
        else:
            try:   # tighten permissions on configs written by older versions (holds the API key)
                os.chmod(CONFIG_PATH, 0o600)
            except OSError:
                pass
            decky.logger.info(f"Wrote example config to {CONFIG_PATH}")
        decky.logger.info(f"SaveSync loaded (core {core.__version__}), config: {CONFIG_PATH}")

    async def _unload(self):
        pass
