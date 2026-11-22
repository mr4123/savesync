# SaveSync

Self-hosted, Steam-Cloud-style save syncing for non-Steam games between a Windows PC and a Steam Deck. When you finish playing, SaveSync asks whether to sync your saves (from Playnite on Windows, or from Steam on the Deck). You can also sync any time from the Windows tray icon or the Deck's Quick Access panel.

> **Setting it up for the first time?** Follow the step-by-step **[setup guide](docs/SETUP.md)**. It covers the server, the Windows app, the Deck plugin, your first sync and troubleshooting. This README is the reference.

```
 Windows PC                          Home lab                       Steam Deck
 SaveSync.exe (tray) ─┐
 Playnite extension ──┴─ HTTP ──▶  SaveSync server  ◀── HTTP ──  Decky plugin
   (via savesync-cli.exe)           (Docker, FastAPI)               (QAM panel + game
                                                                     start/stop prompts)
```

| Folder | What it is |
| --- | --- |
| `server/` | FastAPI server. Stores versioned zip archives per game in SQLite + files. |
| `shared/savesync_core.py` | Sync logic used by both clients (stdlib only). |
| `windows-client/` | Tray app with a full window (`SaveSync.exe`) and command-line client (`savesync-cli.exe`). |
| `playnite-extension/` | Playnite extension: prompts to sync when a game closes, and offers newer cloud saves before a game starts. |
| `decky-plugin/` | Decky Loader plugin: Quick Access panel, plus prompts when a game closes and warnings when one starts. |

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

Press **Scan for games…** in the Windows app (or run `savesync-cli detect`), or **Scan for games** on the Deck. SaveSync finds installed games and their save folders, then lets you pick which to add.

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
- Games missing from the manifest, or that keep saves in the registry, need a manual entry: **Add game…** in the Windows app, **Add game manually…** on the Deck. If a detected folder is wrong, use **Edit folders…** or **Change folder…**.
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
id -u; id -g                                                     # put these in .env as PUID / PGID
mkdir -p data                                                    # must exist and be owned by you
docker compose up -d --build
curl http://localhost:8420/api/health
```

The server refuses to start unless the API key is at least 16 characters and isn't a placeholder.

Data lives in `server/data/` (back this up). The server needs outbound internet access to download the game database from GitHub for detection. Without it, download `manifest.yaml` yourself, put it in `server/data/`, and set `SAVESYNC_MANIFEST_FILE=/data/manifest.yaml`.

| Env var | Default | |
| --- | --- | --- |
| `SAVESYNC_KEEP_VERSIONS` | 20 | Versions kept per game |
| `SAVESYNC_MAX_UPLOAD_MB` | 512 | Largest archive accepted |
| `SAVESYNC_MAX_UNPACKED_MB` | 4096 | Largest total size an archive may expand to |
| `SAVESYNC_AUTH_MAX_FAILS` | 10 | Wrong API keys from one IP before a 5-minute lockout |
| `SAVESYNC_TLS_CERT` / `SAVESYNC_TLS_KEY` | – | Serve HTTPS directly (see below) |

**Choosing a transport:**
- **Home network or Tailscale/WireGuard only:** plain `http://` is acceptable. The clients only allow `http://` to private addresses: LAN IPs, `.lan` / `.local` names, Tailscale `100.x` addresses and `*.ts.net`. Anyone on the same network can still read traffic, though.
- **Anything else:** use HTTPS. Either put the server behind your reverse proxy (Caddy, Traefik, NPM) and change the port mapping to `127.0.0.1:8420:8420`, or let SaveSync serve TLS itself with a self-signed certificate:

  ```bash
  mkdir -p data/tls
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -days 3650 -nodes \
    -keyout data/tls/key.pem -out data/tls/cert.pem -subj "/CN=savesync" \
    -addext "subjectAltName=IP:192.168.1.50,DNS:savesync.lan"     # your server's IP / name
  ```

  Uncomment the two `SAVESYNC_TLS_*` lines in `docker-compose.yml` and restart. Copy `cert.pem` to each device, then pick it as the **CA certificate** in the Windows app's Settings or the Deck's Server settings, and use `https://` in the URL.

- **Never** forward port 8420 from your router.

Without Docker: `pip install -r requirements.txt && SAVESYNC_API_KEY=... python run.py`

## 2. Windows client

### Tray app

Build it once with `windows-client\build.bat`. You need [Python 3.10+ from python.org](https://www.python.org/downloads/windows/) on the build machine; it isn't needed on the PC that runs the app. Then run `windows-client\install.bat`. It installs both executables for your user into `%LOCALAPPDATA%\Programs\SaveSync` and adds a Start menu shortcut. No admin rights are needed.

- `SaveSync.exe`: lives in the system tray, with a full window when you want it.
- `savesync-cli.exe`: the command-line version. The Playnite extension uses it.

To run from source instead, double-click `windows-client\SaveSync.bat` (needs `pip install pystray Pillow`).

**To uninstall, run `windows-client\uninstall.bat`.** It:
1. Quits SaveSync. It asks you to quit from the tray first, and only force-closes with your OK.
2. Removes "Start with Windows", the Start menu shortcut and the installed programs.
3. Offers to remove the WireGuard tasks, which needs admin.
4. Asks before deleting your settings, sync history and local backups (it keeps them by default).

Your game saves and cloud copies are never touched.

**The tray icon:**

| Colour | Meaning |
| --- | --- |
| Green | All games are up to date |
| Blue | Something to upload or download, or a sync in progress |
| Orange with "!" | A conflict needs your decision |
| Red with "!" | The server couldn't be reached, or another error |

- **Background checks:** every 15 minutes it checks the cloud. When another device has uploaded newer saves, a Windows notification tells you, once per new version.
- **Left-click** the icon to open the window. **Right-click** for the menu: **Sync all now**, **Check for changes now**, **Notify me about newer cloud saves**, **Start with Windows**, and **Quit SaveSync**.
- **Closing the window** hides it to the tray. Quit from the tray menu.
- **Only one copy runs.** Starting SaveSync again brings the existing window forward.
- **Settings** live under `"tray"` in `config.json`: `"check_minutes"` (default 15) and `"notify"` (default true).

### The window

**First launch:** the app asks for your server URL, API key and a device name. **Test connection** checks all three.

**Main window:**
- **Game list:** each game's status (up to date, will upload, will download, or conflict), file count, latest cloud version, and last sync time. Double-click a game to sync it.
- **Sync all:** the safe sync. If any game has a conflict, the app tells you and selects it.
- **Scan for games…:** finds installed games and their save folders. Tick the ones to add.
- **Add game…:** adds a game by hand. Pick a folder with **Browse…**, then **Check files** shows what would sync.

**Detail pane for the selected game:**
- **Sync**
- **Keep this PC's saves / Use cloud saves:** these are the conflict choices.
- **Version history…:** restore any cloud version, or open the local backups.
- **Edit folders…:** change folders or file filters.
- **Open save folder**
- **Remove from list**

The **Activity** log at the bottom shows what each sync did.

Changing a game's folders resets its sync history on that device. The next sync then asks you before it overwrites anything, instead of uploading the new folder blindly.

### Command line

`--json` (placed before the command) prints a single JSON object instead of text. `status` and `sync` accept game IDs, and `list` shows configured games without contacting the server. These are what the Playnite extension uses.

```bat
savesync-cli init        :: writes %APPDATA%\SaveSync\config.json (or use the app's Settings)
savesync-cli detect      :: find games and pick which to add
savesync-cli status      :: dry run: shows what would happen per game
savesync-cli sync        :: sync everything
```

The app and the CLI share the same config file, so you can use both. From source, use `python windows-client\savesync.py ...`. Double-clicking `savesync-cli.exe` with no arguments syncs every game and waits for Enter.

| Command | Does |
| --- | --- |
| `savesync-cli detect [--all] [-y]` | Scan for games and add the ones you pick (`-y` adds every new game that has saves) |
| `savesync-cli status` | Show local / cloud state and the planned action |
| `savesync-cli sync [game ...]` | Safe sync; stops on conflicts |
| `savesync-cli push <game>` | Force: this PC's saves become the newest cloud version |
| `savesync-cli pull <game> [-v N]` | Force: replace local saves with the cloud's (or version N, to roll back) |
| `savesync-cli versions <game>` | List versions on the server |

See `windows-client/config.example.json`. Use **forward slashes** in paths (or `\\`). `%VAR%` and `~` are expanded.

## 2b. Playnite extension (optional)

If you launch games from [Playnite](https://playnite.link):
- **When a game closes**, the extension asks whether to sync its saves. Conflicts always ask which copy to keep.
- **Before a game starts**, it offers to download newer saves from the cloud first. That check is quick: it waits at most 5 seconds for the server.
  - **To skip it,** press **Cancel** in its progress dialog and the game starts right away.
  - **If the server can't be reached** (e.g. you're off your VPN), the game starts and a notification says it wasn't synced.
- **Every SaveSync progress dialog in Playnite has a Cancel button** that skips that sync.

It does all its work through `savesync-cli.exe`, so it shares the tray app's settings, server and sync lock.

**Build and install:** you need the [.NET SDK 6 or newer](https://dotnet.microsoft.com/download) (`winget install Microsoft.DotNet.SDK.8`).
1. Run `playnite-extension\build.bat`.
2. Double-click the resulting `SaveSync.pext` (or drag it onto Playnite) and restart Playnite when asked.

**How Playnite games are matched to SaveSync games:**
- **By name, automatically**, e.g. "Hollow Knight" ↔ `hollow-knight`. Matches are remembered.
- **Asked once**, when a game that doesn't match closes: link it, or choose "Don't sync this game". Games from Playnite's Steam library are never asked about.
- **By hand**: right-click any game → **SaveSync** → **Link to a SaveSync game…**, **Sync saves now**, or **Unlink**.

**Settings** (Add-ons → Extension settings → Generic → SaveSync):
- the location of `savesync-cli.exe` (by default it looks in `%LOCALAPPDATA%\Programs\SaveSync`)
- what to do when a game closes: ask, sync automatically, or do nothing
- whether to check before launching
- clearing the remembered links

Playnite's **Extensions** menu also gets **SaveSync → Sync all games now**.

## 3. Steam Deck (Decky plugin)

Build it (on any machine with Node 18+ and `zip`):

```bash
cd decky-plugin
./package.sh        # -> decky-plugin/SaveSync.zip
```

Install it: in Decky, open **Settings → General → Developer mode** (turn it on). Then go to **Developer → Install Plugin from ZIP** and pick `SaveSync.zip`. You can also copy the `out/SaveSync` folder to `~/homebrew/plugins/SaveSync` and restart Decky.

Everything is set up from the Quick Access panel. You never need Desktop Mode or a text editor.

1. **Server settings…:** enter the server URL, API key and a device name (the on-screen keyboard opens). **Test connection** checks them.
2. **Scan for games:** tick the games you want, then press **Add selected**.
3. **Add game manually…:** for games the scan misses. Type a name, then **Choose save folder…** opens the Deck's folder browser. Use the same game name, or the same game ID and location name, that you used on the PC. The defaults (ID from the name, location "Saves") match the PC app's defaults.
4. **Folders & versions…** on each game:
   - **Change folder…** fixes a wrong detection.
   - The list of cloud versions lets you restore one. Tap it twice to confirm.
   - **Remove from this Deck** takes the game off this device's list.

On each game's first sync, the Deck's saves will usually differ from the cloud's. The panel shows **Use cloud saves** and **Keep Deck saves** so you can choose.

**When you play** (works in Gaming Mode without opening the panel):
- **When a game closes**, a dialog asks **Sync now / Not now / Never for this game**. You can switch this to automatic, or off, under **When you play** in the panel.
- **When a game starts**, if the cloud already has newer saves, a notification tells you to quit and sync first. Steam doesn't let plugins pause a launch, so it can only warn you.

**How Steam apps are matched to SaveSync games:**
1. A remembered link.
2. A save folder inside that shortcut's own `compatdata/<appid>` prefix.
3. The same name.
4. Failing that, a non-Steam shortcut gets asked about once: pick its SaveSync game, or choose "Don't sync this game". Real Steam games are never asked about, since they have Steam Cloud.

**Forget game links** in the panel resets these choices.

The settings are stored in `~/homebrew/settings/SaveSync/config.json` if you ever want to edit them by hand.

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

## 4. VPN: switch your existing VPN on only while syncing (optional)

If you reach your server from outside home through a VPN, SaveSync can switch on the VPN you **already have** when a sync starts, and switch it off when the sync ends. Nothing is imported or copied: on Windows it uses the tunnel in your official WireGuard app, and on the Steam Deck the VPN connection in Desktop Mode's network settings.

**How it behaves:**
- **Only when needed (the default):** before an action, SaveSync checks whether the server answers directly. At home it does, so the VPN is left alone. Away from home it switches the VPN on first. Untick "Only when the server isn't reachable directly" to use it for every action.
- **One connection per action:** the VPN stays on for the whole action (Sync all, a Playnite or Deck prompt, version history, a scan), then goes off.
- **A VPN you switched on yourself is never switched off.**
- **Shared safely:** the tray app, Playnite and the Deck plugin coordinate, so only the last one using the VPN switches it off. A crashed process's leftover connection is cleaned up by the next sync.
- **Background checks never switch it on:** the tray's 15-minute check, the Deck panel's automatic check, and the Deck's launch warning. Away from home those show **"Offline: … connects when you sync"**. The Refresh / Check for changes now buttons do switch it on.

**Windows (official WireGuard app):**
1. Make sure your tunnel is imported in the WireGuard app. Note its name as shown there, e.g. `home`.
2. Open PowerShell **as administrator** in `windows-client` and run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File vpn-setup.ps1
   ```
   It lists the tunnels in your WireGuard app, asks which one to use, and creates two scheduled tasks for your user:
   - **"SaveSync VPN Up"** runs `wireguard.exe /installtunnelservice "<WireGuard's own stored copy of that tunnel>"`
   - **"SaveSync VPN Down"** runs `wireguard.exe /uninstalltunnelservice <name>`

   These run the same commands the WireGuard app uses for Activate and Deactivate. Switching a tunnel on or off needs admin rights, and the tasks let SaveSync do it without a UAC prompt each time. They can only switch that one tunnel.
3. In SaveSync, open **Settings → WireGuard**:
   1. Tick **Connect WireGuard for syncs**.
   2. Press **Detect**, which fills in the tunnel the script set up, or type the name yourself.
   3. Press **Test WireGuard**, then **Save**.

To undo it, run `vpn-setup.ps1 -Remove` as administrator (`uninstall.bat` offers this too). Your tunnel isn't touched.

**Steam Deck (VPN in Desktop Mode's network settings):**
1. Open the SaveSync panel → **Server settings…** → turn on **Connect VPN for syncs**.
2. Pick your connection from the list. It shows the WireGuard and VPN connections SteamOS's network manager already has.
3. Press **Test VPN**, then **Save**.

If the test says *"SteamOS isn't letting SaveSync switch your VPN yet"*, go to Desktop Mode, open Konsole, and run this once:
```bash
sudo ~/homebrew/plugins/SaveSync/vpn-setup.sh "Your VPN name"
```
It adds a polkit rule letting the `deck` user switch network connections, then tests it with your connection. The Decky plugin runs outside your desktop session, which is why it's needed; from the desktop your user can already do this. It doesn't change your VPN connection. Remove the rule with `--remove`.

**Config file** (written by the settings screens):

```json
"vpn": {"enabled": true, "tunnel": "home", "mode": "when_needed", "connect_timeout": 30}
```

`tunnel` is the WireGuard tunnel name on Windows, or the network connection name on the Deck (spaces allowed). `mode` is `"when_needed"` or `"always"`. `connect_timeout` is how long to wait for the server after switching on, in seconds.

## First-time setup for a game that already has saves on both devices

The first sync on a device whose saves differ from the cloud is treated as a conflict on purpose. Pick the device with the progress you want to keep and run `push` there (on the Deck, use **Keep Deck saves**). Then sync the other device: run `pull` (or press **Use cloud saves**), since its saves differ from the cloud too. After that first round, normal syncs just upload or download.

## Security

What protects what:

| Threat | Protection |
| --- | --- |
| Someone guessing the API key | 16+ character key enforced, constant-time comparison, per-IP lockout after repeated failures |
| Eavesdropping | HTTPS (built-in or a reverse proxy). Clients refuse plain `http://` to public addresses unless you set `"allow_insecure_http": true` |
| API key leaking to another host | Clients never follow redirects and ignore `HTTP(S)_PROXY` environment variables |
| A malicious or compromised server (or a tampered archive) writing outside your save folders | Archive names are checked on upload and again before extraction: no `..`, absolute paths, drive letters, `:` alternate data streams, reserved names like `CON`, or control characters. Every write is checked to stay inside its save folder, even through symlinks. Symlinked files and folders are never followed or written through |
| Zip bombs and huge responses | Size limits on the server (`SAVESYNC_MAX_UPLOAD_MB`, `SAVESYNC_MAX_UNPACKED_MB`) and the clients (`max_archive_mb`, `max_unpacked_mb` in the config) |
| A corrupt download clobbering saves | Archives are unpacked and CRC-checked into a private staging folder before any local file is touched, and the current saves are backed up first |
| A tampered game database pointing outside your folders | Entries containing `..`, `~` or `:` are dropped on the server and again on the client. Detection only ever *suggests* games; nothing is added without you picking it |
| SaveSync switching your VPN | **Windows:** two scheduled tasks run only WireGuard's own Activate/Deactivate commands for one already-imported tunnel. They can't load another config or run anything else. **Deck:** an optional polkit rule lets the `deck` user switch network connections, which it can already do from the desktop. Remove them with `vpn-setup.ps1 -Remove` / `vpn-setup.sh --remove`. |
| Other local users reading your key | `config.json`, `state.json`, backups and staging are created owner-only (`0600`/`0700`) on Linux and the Deck. On Windows they live in your per-user `%APPDATA%` |
| The server container being used as a foothold | It runs as your uid (not root), with a read-only filesystem, all capabilities dropped, `no-new-privileges`, and memory/process limits. Interactive API docs are disabled |

**What's still on you:**
- **Keep the API key secret.** Anyone with it can read and overwrite your cloud saves. Older versions stay in version history, so overwrites can be undone. To rotate the key, change `SAVESYNC_API_KEY`, restart the server, and enter the new key on each device.
- **The API key is stored in plain text** in `config.json`, protected by file permissions only.
- **The Decky plugin runs as the `deck` user.** Don't add the `root` flag to `plugin.json`.
- **Behind a reverse proxy, the server sees every client as the proxy's IP.** A brute-force lockout then blocks all devices for 5 minutes.

Optional client config keys: `"ca_cert": "path/to/cert.pem"`, `"allow_insecure_http": false`, `"max_archive_mb": 1024`, `"max_unpacked_mb": 4096`.

## Ideas for later

* Game-close prompts for Windows games launched outside Playnite (e.g. by watching save folders for changes).
* Small web UI on the server for browsing and restoring versions.
* Per-device API keys (so one device can be revoked without re-keying the others).
