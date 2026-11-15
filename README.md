# SaveSync

Self-hosted, Steam-Cloud-style save syncing for non-Steam games between a Windows PC and a Steam Deck. Syncs are manual: you run them yourself. Quit on one device, press **Sync**, then press **Sync** on the other.

```
 Windows PC                     Home lab                      Steam Deck
 savesync.exe  ── HTTP ──▶  SaveSync server  ◀── HTTP ──  Decky plugin (QAM panel)
 (CLI)                      (Docker, FastAPI)               (same Python sync core)
```

| Folder | What it is |
| --- | --- |
| `server/` | FastAPI server. Stores versioned zip archives per game in SQLite + files. |
| `shared/savesync_core.py` | Sync logic used by both clients (stdlib only). |
| `windows-client/` | Command-line client; can be built into a standalone `savesync.exe`. |
| `decky-plugin/` | Decky Loader plugin: Quick Access panel with per-game status and sync buttons. |

## How syncing decides what to do

Each device remembers which cloud version it last synced and a content hash of the save folder at that moment.

| Situation | Result |
| --- | --- |
| Only this device changed | **Upload** |
| Only the cloud changed | **Download** (the current local saves are zipped to `backups/` first) |
| Both changed, or this is the first sync on this device and they differ | **Conflict.** Nothing is touched; you choose *push* (keep this device) or *pull* (keep the cloud) |
| Identical | Up to date |

The server also refuses an upload based on a stale version (HTTP 409). Two devices can't silently overwrite each other. The server keeps the last 20 versions of each game, so you can roll back.

Each device has its own save path for a game. Only the game `id` has to match. That's how a Windows `%APPDATA%` folder maps to a Proton prefix on the Deck.

## Automatic save detection

Run `savesync detect` on Windows, or press **Scan for games** on the Deck. SaveSync finds installed games and their save folders, then lets you pick which to add.

**Where the data comes from:** the [Ludusavi community manifest](https://github.com/mtkennerly/ludusavi-manifest), which lists save locations for about 20,000 games (built from PCGamingWiki). SaveSync uses only that *data*, not Ludusavi's backup format. Your server downloads it, compacts it to about 700 KB, and refreshes it daily. Clients fetch it from the server and cache a copy locally.

**Why this works across Windows and Proton:** a game's save folder is identified by its manifest pattern, never by an absolute path. Archives store files under a device-independent location name. For example, `<winAppData>/StardewValley/Saves` becomes the location `winAppData_StardewValley_Saves`, which maps to:

| Device | Folder |
| --- | --- |
| Windows | `C:/Users/you/AppData/Roaming/StardewValley/Saves` |
| Steam Deck | `~/.local/share/Steam/steamapps/compatdata/<id>/pfx/drive_c/users/steamuser/AppData/Roaming/StardewValley/Saves` |

Both devices detect the same location name from the same manifest, so their files line up. Folder names are matched case-insensitively, because Windows doesn't care about case and Wine prefixes do.

**What gets scanned:**
- **Windows:** your user folders (AppData, Documents, including a OneDrive-redirected Documents) and common game folders (`X:/Games`, GOG, Epic, Heroic, itch).
- **Linux / Steam Deck:**
  - every Proton prefix in every Steam library, including SD cards
  - Heroic, Lutris and Bottles prefixes, and `~/.wine`
  - native Linux paths (`~/.config`, `~/.local/share`)

  Non-Steam shortcuts are labelled with their names from Steam's `shortcuts.vdf`.

**What's deliberately left out:**
- **Games installed through Steam** are hidden by default (`--all` / "Show Steam games" shows them), since they already have Steam Cloud.
- **Config-only entries** (graphics and controller settings) are skipped, because these usually *should* differ between a PC and a Deck.
- **Microsoft Store / Game Pass containers** are skipped.

**Limitations:**
- Games missing from the manifest, or that keep saves in the registry, need a manual entry (see below).
- A game that has never been launched on a device may have no save folder yet. Launch it once, then scan again.
- If a game shows up in two prefixes (for example, a stale old copy), pick the right one. Each game can only be added once.
- If one device has a save location the other doesn't, that location's files stay on the server and are carried forward on every upload. Nothing is lost.

Extra places to search can be added to the config:

```json
"detect": {
  "install_roots": ["D:/MyGames"],
  "prefixes": ["~/Games/some-custom-prefix"]
}
```

A detected game is written to the config like this. You can also write entries in this format by hand:

```json
{
  "id": "hollow-knight",
  "name": "Hollow Knight",
  "detected_in": "Windows",
  "locations": [
    {
      "name": "home_AppData_LocalLow_Team Cherry_Hollow Knight",
      "path": "C:/Users/you/AppData/LocalLow/Team Cherry/Hollow Knight",
      "include": ["*.bak", "*.dat"]
    }
  ]
}
```

The simpler `"path": "..."` form is still supported for manual entries. Use the same form (`path` or `locations`, with the same location names) on both devices for a given game. Mixing them won't line up.

---

## 1. Server (home lab)

```bash
cd server
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # paste into .env as SAVESYNC_API_KEY
docker compose up -d --build
curl http://localhost:8420/api/health
```

Data lives in `server/data/` (back this up). The server needs outbound internet access to download the game database from GitHub for detection. Without it, download `manifest.yaml` yourself, put it in `server/data/`, and set `SAVESYNC_MANIFEST_FILE=/data/manifest.yaml`. Settings (env vars): `SAVESYNC_KEEP_VERSIONS` (default 20), `SAVESYNC_MAX_UPLOAD_MB` (default 1024).

This uses plain HTTP with an API key, which is fine on a trusted LAN. If you want to sync away from home, put it behind your reverse proxy with HTTPS (Caddy, Traefik, NPM) or reach it over Tailscale/WireGuard. Don't expose port 8420 to the internet directly.

Without Docker: `pip install -r requirements.txt && SAVESYNC_API_KEY=... uvicorn app:app --host 0.0.0.0 --port 8420`

## 2. Windows client

Option A, with Python installed: run `python windows-client\savesync.py ...`.

Option B, standalone exe: run `windows-client\build.bat`. This produces `dist\savesync.exe`.

```bat
savesync init        :: writes %APPDATA%\SaveSync\config.json
notepad %APPDATA%\SaveSync\config.json   :: set server_url, api_key, device_name
savesync detect      :: find games and pick which to add
savesync status      :: dry run: shows what would happen per game
savesync sync        :: sync everything
```

Double-clicking `savesync.exe` with no arguments syncs every game and waits for Enter. You can pin a shortcut to it.

| Command | Does |
| --- | --- |
| `savesync detect [--all] [-y]` | Scan for games and add the ones you pick (`-y` adds every new game that has saves) |
| `savesync status` | Show local / cloud state and the planned action |
| `savesync sync [game ...]` | Safe sync; stops on conflicts |
| `savesync push <game>` | Force: this PC's saves become the newest cloud version |
| `savesync pull <game> [-v N]` | Force: replace local saves with the cloud's (or version N, to roll back) |
| `savesync versions <game>` | List versions on the server |

See `windows-client/config.example.json`. Use **forward slashes** in paths (or `\\`). `%VAR%` and `~` are expanded.

## 3. Steam Deck (Decky plugin)

Build it (on any machine with Node 18+ and `zip`):

```bash
cd decky-plugin
./package.sh        # -> decky-plugin/SaveSync.zip
```

Install it: in Decky, open **Settings → General → Developer mode** (turn it on). Then go to **Developer → Install Plugin from ZIP** and pick `SaveSync.zip`. You can also copy the `out/SaveSync` folder to `~/homebrew/plugins/SaveSync` and restart Decky.

Configure it: on first load the plugin writes an example config to `~/homebrew/settings/SaveSync/config.json`. Edit it once, in Desktop Mode or over SSH, to set `server_url`, `api_key` and `device_name`. Then open the panel, press **Scan for games**, tick the games you want, and press **Add selected**.

On each game's first sync, the Deck's saves will usually differ from the cloud's. The panel shows **Use cloud saves** and **Keep Deck saves** so you can choose.

### Finding save folders by hand (for games detection misses)

Non-Steam games run in a Proton prefix, so Windows paths map like this:

```
%APPDATA%        ->  <prefix>/pfx/drive_c/users/steamuser/AppData/Roaming
%LOCALAPPDATA%   ->  <prefix>/pfx/drive_c/users/steamuser/AppData/Local
...LocalLow      ->  <prefix>/pfx/drive_c/users/steamuser/AppData/LocalLow
Documents        ->  <prefix>/pfx/drive_c/users/steamuser/Documents
```

Where `<prefix>` is:
* **Non-Steam shortcut:** `~/.local/share/Steam/steamapps/compatdata/<shortcut id>`. Find the id by sorting the `compatdata` folders by date, or run `grep -rl "GameName" ~/.local/share/Steam/steamapps/compatdata/*/pfx/drive_c/users/steamuser` to locate it.
* **Heroic:** `~/Games/Heroic/Prefixes/default/<Game>` (check the game's settings in Heroic).
* **Lutris:** the wine prefix shown in the game's configuration.

PCGamingWiki's "Save game data location" section tells you the Windows-side path for almost every game.

Example Deck config:

```json
{
  "server_url": "http://192.168.1.50:8420",
  "api_key": "same-key-as-the-server",
  "device_name": "steam-deck",
  "games": [
    {
      "id": "hollow-knight",
      "name": "Hollow Knight",
      "path": "~/.local/share/Steam/steamapps/compatdata/3456789012/pfx/drive_c/users/steamuser/AppData/LocalLow/Team Cherry/Hollow Knight",
      "include": ["user*.dat"]
    }
  ]
}
```

`include` and `exclude` are glob patterns matched against the path inside the save folder, or against the bare filename. Leave `include` empty to sync everything.

## First-time setup for a game that already has saves on both devices

The first sync on a device whose saves differ from the cloud is treated as a conflict on purpose. Pick the device with the progress you want to keep and run `push` there (on the Deck, use **Keep Deck saves**). Then sync the other device: run `pull` (or press **Use cloud saves**), since its saves differ from the cloud too. After that first round, normal syncs just upload or download.

## Ideas for later

* Auto-sync on game launch/exit. Decky can listen for app lifecycle events, and on Windows a launcher wrapper (`savesync sync game && game.exe && savesync sync game`) would do it.
* Small web UI on the server for browsing and restoring versions.
* Optional HTTPS / per-device API keys.
