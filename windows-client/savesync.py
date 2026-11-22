#!/usr/bin/env python3
"""SaveSync command-line client (Windows, but works on Linux/macOS too).

Usage:
  savesync                       sync every game, then wait for Enter (double-click friendly)
  savesync status                show what a sync would do for each game
  savesync sync [GAME ...]       safe sync (uploads or downloads, stops on conflicts)
  savesync push GAME             force: this device's saves win
  savesync pull GAME [-v N]      force: cloud saves win (optionally an older version N)
  savesync versions GAME         list versions stored on the server
  savesync list                  list configured games
  savesync detect [--all] [-y]   find installed games' save folders and add them

Add --json before the command for machine-readable output (used by the
Playnite extension), e.g.  savesync --json sync hollow-knight
  savesync init                  write an example config and print its path
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

# Find the shared core whether running from the repo, next to it, or frozen by PyInstaller.
_here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
for _p in (_here, _here.parent / "shared"):
    if (_p / "savesync_core.py").exists():
        sys.path.insert(0, str(_p))
        break

import savesync_core as core  # noqa: E402
import savesync_detect as detect  # noqa: E402


default_config_path = core.default_config_path


def fmt_time(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def cmd_status(engine: core.SyncEngine, args) -> int:
    for game in ([engine.cfg.game(g) for g in args.games] if getattr(args, "games", None) else engine.cfg.games):
        try:
            s = engine.status(game)
        except core.SyncError as e:
            print(f"  {game.name}: ERROR {e}")
            continue
        srv = s["server"]
        srv_txt = f"v{srv['version']} from {srv['device']} at {fmt_time(srv['created_at'])}" if srv else "none"
        print(f"{game.name} [{game.id}]")
        print(f"  local : {s['local_files']} file(s) in {s['path']}" + ("" if s["path_exists"] else "  (folder missing)"))
        print(f"  cloud : {srv_txt}")
        print(f"  => {s['label']}")
    return 0


def run_sync(engine: core.SyncEngine, games, mode: str, version=None) -> int:
    failures = 0
    for game in games:
        try:
            r = engine.sync(game, mode=mode, version=version)
        except core.ConflictError as e:
            print(f"[CONFLICT] {game.name}: {e}")
            print(f"           Resolve with:  savesync push {game.id}   or   savesync pull {game.id}")
            failures += 1
            continue
        except core.SyncError as e:
            print(f"[ERROR]    {game.name}: {e}")
            failures += 1
            continue
        tag = {"upload": "UPLOADED", "download": "DOWNLOADED", "in_sync": "OK",
               "nothing": "SKIP", "conflict": "CONFLICT"}[r["action"]]
        print(f"[{tag:<8}] {game.name}: {r['message']}")
        if r["action"] == "conflict":
            srv = r["server"]
            print(f"           Cloud v{srv['version']} is from {srv['device']} at {fmt_time(srv['created_at'])}.")
            print(f"           Resolve with:  savesync push {game.id}   or   savesync pull {game.id}")
            failures += 1
    return 1 if failures else 0


def _result_json(r: dict) -> dict:
    out = {k: r.get(k) for k in ("id", "name", "action", "message", "version") if r.get(k) is not None}
    if r.get("server"):
        srv = r["server"]
        out["server"] = {"version": srv["version"], "device": srv["device"], "created_at": srv["created_at"]}
    return out


def run_sync_json(engine: core.SyncEngine, games, mode: str, version=None) -> dict:
    results = []
    for game in games:
        try:
            results.append(_result_json(engine.sync(game, mode=mode, version=version)))
        except core.ConflictError as e:
            results.append({"id": game.id, "name": game.name, "action": "conflict", "message": str(e)})
        except core.SyncError as e:
            results.append({"id": game.id, "name": game.name, "action": "error", "message": str(e)})
    return {"ok": all(r["action"] not in ("error",) for r in results), "results": results}


def status_json(engine: core.SyncEngine, games) -> dict:
    out = []
    for g in games:
        try:
            s = engine.status(g)
            srv = s.get("server")
            out.append({"id": g.id, "name": g.name, "action": s["action"], "label": s["label"],
                        "local_files": s["local_files"],
                        "server": {"version": srv["version"], "device": srv["device"],
                                   "created_at": srv["created_at"]} if srv else None,
                        "last_sync": (s.get("last_sync") or {}).get("synced_at")})
        except core.SyncError as e:
            out.append({"id": g.id, "name": g.name, "action": "error", "label": str(e)})
    return {"ok": True, "games": out}


def list_json(engine: core.SyncEngine) -> dict:
    return {"ok": True, "device": engine.cfg.device_name, "games": [
        {"id": g.id, "name": g.name, "locations": [{"name": l.name, "path": str(l.path)} for l in g.locations]}
        for g in engine.cfg.games]}


def cmd_list(engine, args) -> int:
    for g in engine.cfg.games:
        print(f"{g.id:<32} {g.name}")
        for l in g.locations:
            print(f"{'':32}   {l.path}")
    return 0


def cmd_sync(engine, args) -> int:
    games = [engine.cfg.game(g) for g in args.games] if args.games else engine.cfg.games
    return run_sync(engine, games, "auto")


def cmd_push(engine, args) -> int:
    return run_sync(engine, [engine.cfg.game(args.game)], "push")


def cmd_pull(engine, args) -> int:
    return run_sync(engine, [engine.cfg.game(args.game)], "pull", version=args.version)


def cmd_versions(engine, args) -> int:
    game = engine.cfg.game(args.game)
    vs = engine.client.versions(game.id)
    if not vs:
        print("No versions on server.")
    for v in vs:
        print(f"  v{v['version']:<4} {fmt_time(v['created_at'])}  {v['device']:<16} {v['size'] / 1024:.0f} KiB")
    return 0


def _parse_selection(text: str, n: int) -> list[int]:
    text = text.strip().lower()
    if text == "all":
        return list(range(n))
    picked = set()
    for part in filter(None, (p.strip() for p in text.replace(" ", ",").split(","))):
        if "-" in part:
            a, b = part.split("-", 1)
            picked.update(range(int(a) - 1, int(b)))
        else:
            picked.add(int(part) - 1)
    return sorted(i for i in picked if 0 <= i < n)


def cmd_detect(engine: core.SyncEngine, args, config_path: Path) -> int:
    print("Fetching game database from server...")
    manifest = detect.fetch_manifest(engine.cfg, engine.client)
    contexts, steam_ids = detect.default_contexts(detect_cfg=engine.cfg.detect)
    print(f"Scanning {len(contexts)} location(s)...")
    found = detect.detect(manifest, contexts, steam_ids, [g.id for g in engine.cfg.games])

    shown = [c for c in found if not c["configured"] and (args.all or not c["via_steam"])]
    hidden_steam = sum(1 for c in found if c["via_steam"] and not c["configured"])
    configured = sum(1 for c in found if c["configured"])
    if not shown:
        print("No new games found.")
    for i, c in enumerate(shown, 1):
        tag = "  [Steam: already has Steam Cloud]" if c["via_steam"] else ""
        where = "" if c["context"] == "Windows" else f"  in {c['context']}"
        print(f"\n{i:>3}. {c['name']}  ({c['files']} file(s), {c['status_text']}){where}{tag}")
        for loc in c["locations"]:
            inc = f"  [{', '.join(loc['include'])}]" if loc["include"] else ""
            mark = "" if loc["exists"] else "  (not created yet)"
            print(f"       {loc['path']}{inc}{mark}")
    notes = []
    if configured:
        notes.append(f"{configured} already in your config")
    if hidden_steam and not args.all:
        notes.append(f"{hidden_steam} Steam game(s) hidden (they use Steam Cloud; --all to show)")
    if notes:
        print("\n(" + "; ".join(notes) + ")")
    if not shown:
        return 0

    if args.yes:
        chosen = [c for c in shown if c["status"] == "saves"]
    else:
        try:
            sel = input("\nAdd which games? Numbers like 1,3-5, 'all', or Enter to cancel: ")
            chosen = [shown[i] for i in _parse_selection(sel, len(shown))]
        except ValueError:
            print("Couldn't read that selection; nothing added.")
            return 1
    # one entry per game id (the same game may be found in two places)
    unique, seen = [], set()
    for c in chosen:
        if c["id"] in seen:
            print(f"Skipping duplicate {c['name']} in {c['context']}")
            continue
        seen.add(c["id"])
        unique.append(c)
    if not unique:
        print("Nothing added.")
        return 0
    added = detect.add_to_config(config_path, unique)
    print(f"Added {len(added)} game(s) to {config_path}: {', '.join(added)}")
    print("Run 'savesync status' to check them, then 'savesync sync'.")
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    interactive = not argv  # double-clicked: sync everything, then pause
    if interactive:
        argv = ["sync"]

    p = argparse.ArgumentParser(prog="savesync", description="Sync non-Steam game saves with your SaveSync server.")
    p.add_argument("--config", type=Path, default=default_config_path(), help="config.json path")
    p.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    p.add_argument("--timeout", type=int, default=None,
                   help="network timeout in seconds for this run (e.g. a quick check before launching a game)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    s = sub.add_parser("status"); s.add_argument("games", nargs="*")
    sub.add_parser("list")
    s = sub.add_parser("sync"); s.add_argument("games", nargs="*")
    s = sub.add_parser("push"); s.add_argument("game")
    s = sub.add_parser("pull"); s.add_argument("game"); s.add_argument("-v", "--version", type=int)
    s = sub.add_parser("versions"); s.add_argument("game")
    s = sub.add_parser("detect", help="find installed games' save folders and add them to the config")
    s.add_argument("--all", action="store_true", help="also show games installed through Steam")
    s.add_argument("-y", "--yes", action="store_true", help="add every new game that has saves, without asking")
    args = p.parse_args(argv)
    if args.json:
        return main_json(args)

    code = 0
    try:
        if args.cmd == "init":
            if args.config.exists():
                print(f"Config already exists: {args.config}")
            else:
                core.write_example_config(args.config)
                print(f"Wrote example config: {args.config}\nEdit it, then run: savesync status")
        else:
            engine = make_engine(args)
            if args.cmd == "list":
                code = cmd_list(engine, args)          # local only: no VPN needed
            else:
                with engine.vpn(log=print):            # connects WireGuard first if configured and needed
                    if args.cmd == "detect":
                        code = cmd_detect(engine, args, args.config)
                    else:
                        code = {"status": cmd_status, "sync": cmd_sync, "push": cmd_push,
                                "pull": cmd_pull, "versions": cmd_versions}[args.cmd](engine, args)
    except core.SyncError as e:
        print(f"Error: {e}")
        if "Config not found" in str(e):
            print("Run 'savesync init' to create one.")
        code = 2

    if interactive:
        input("\nPress Enter to close...")
    return code


def make_engine(args) -> core.SyncEngine:
    cfg = core.load_config(args.config)
    if args.timeout:
        cfg.timeout = max(1, min(args.timeout, 300))
    return core.SyncEngine(cfg)


def main_json(args) -> int:
    """Machine-readable mode: exactly one JSON object on stdout, never prompts."""
    import json
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    try:
        engine = make_engine(args)
        if args.cmd == "list":
            out = list_json(engine)
        else:
            # stdout must stay pure JSON, so VPN progress goes to stderr
            with engine.vpn(log=lambda m: print(m, file=sys.stderr)):
                out = _json_command(engine, args)
    except core.SyncError as e:
        out = {"ok": False, "error": str(e)}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


def _json_command(engine: core.SyncEngine, args) -> dict:
    if args.cmd == "status":
        out = status_json(engine, [engine.cfg.game(g) for g in args.games] if args.games else engine.cfg.games)
    elif args.cmd == "sync":
        games = [engine.cfg.game(g) for g in args.games] if args.games else engine.cfg.games
        out = run_sync_json(engine, games, "auto")
    elif args.cmd in ("push", "pull"):
        out = run_sync_json(engine, [engine.cfg.game(args.game)], args.cmd,
                            version=getattr(args, "version", None))
    elif args.cmd == "versions":
        out = {"ok": True, "versions": engine.client.versions(engine.cfg.game(args.game).id)}
    else:
        out = {"ok": False, "error": f"'{args.cmd}' has no JSON mode"}
    return out


if __name__ == "__main__":
    sys.exit(main())
