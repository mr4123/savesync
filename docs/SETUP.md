# SaveSync setup guide

This walks you through a complete setup from scratch: the server on your home lab, the app on your Windows PC, and the plugin on your Steam Deck. It ends with your first sync. Plan on about 45 minutes the first time.

If you only need to look something up, the [README](../README.md) is the reference. This guide is the "do these steps in order" version.

**Contents**

1. [Before you start](#1-before-you-start)
2. [Get the code onto your machines](#2-get-the-code-onto-your-machines)
3. [Set up the server](#3-set-up-the-server)
4. [Set up the Windows PC](#4-set-up-the-windows-pc)
5. [Set up the Steam Deck](#5-set-up-the-steam-deck)
6. [Your first sync](#6-your-first-sync)
7. [Everyday use](#7-everyday-use) (including the Playnite and Deck prompts)
8. [Optional: HTTPS](#8-optional-https), and [WireGuard while syncing](#8b-optional-wireguard-only-while-syncing)
9. [Troubleshooting](#9-troubleshooting)
10. [Updating, backups and uninstalling](#10-updating-backups-and-uninstalling)

---

## 1. Before you start

### What you need

| Machine | Needs |
| --- | --- |
| **Home lab server** | Linux with [Docker Engine](https://docs.docker.com/engine/install/) and the Compose plugin (`docker compose version` should work), or Python 3.10+ if you'd rather not use Docker. It must be reachable from your PC and Deck, and needs internet access to download the game database. |
| **Windows PC** | Windows 10 or 11. [Python 3.10+ from python.org](https://www.python.org/downloads/windows/) is needed *once*, to build the app. For the optional Playnite extension, also the [.NET SDK 6+](https://dotnet.microsoft.com/download). |
| **Steam Deck** | [Decky Loader](https://decky.xyz) installed (covered in step 5). |
| **A machine to build the Deck plugin** | Anything with Node.js 18+, `npm` and `zip`: your home lab server, a Mac, or Linux. On Windows, use WSL. You only need this once per update. |

### Write these down as you go

You'll need these values on both the PC and the Deck:

| Value | Example | Where it comes from |
| --- | --- | --- |
| Server address | `192.168.1.50` | Step 3.1 |
| Port | `8420` | Default; change it only if 8420 is taken |
| API key | `Xq3v...` (43 characters) | Step 3.3 |

### How it works in one paragraph

The server stores versioned copies of each game's save folder. When you press **Sync** on a device, SaveSync compares what changed since that device last synced:
- If only this device changed, it uploads.
- If only the cloud changed, it downloads, after backing up the local saves first.
- If both changed, it stops and asks you which saves to keep.

It never overwrites anything silently.

---

## 2. Get the code onto your machines

The repository isn't on GitHub (or anywhere else) yet, so pick one of these:

- **Recommended: host it in your own Git.** Push it to a private repo on GitHub, Gitea or Forgejo, then `git clone` it on each machine. This makes updates a simple `git pull`.
  ```bash
  cd savesync
  git remote add origin <your-repo-url>
  git push -u origin main
  ```
- **Or copy the folder** over a network share, USB stick or `scp`. You need:
  - **Server:** the `server/` folder.
  - **Windows PC:** the `shared/` and `windows-client/` folders, side by side.
  - **Plugin build machine:** the `shared/` and `decky-plugin/` folders, side by side.

The clients find `shared/` by looking next to their own folder, so keep that layout.

---

## 3. Set up the server

### 3.1 Give the server a fixed address

Your PC and Deck connect to the server by address, so that address must not change.
1. In your router's admin page, find the server in the DHCP client list.
2. Create a **DHCP reservation** (sometimes called "static lease") for it.
3. Note the IP, e.g. `192.168.1.50`.

If your router supports local DNS names (e.g. `savesync.lan`), you can use a name instead.

### 3.2 Copy the server files

```bash
# on the server
mkdir -p ~/savesync && cd ~/savesync
git clone <your-repo-url> .        # or copy the server/ folder here
cd server
```

### 3.3 Create the settings file

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy the long random string that prints. Then find your user and group IDs:

```bash
id -u
id -g
```

Edit `.env` (e.g. `nano .env`) so it looks like this, with your values:

```ini
SAVESYNC_API_KEY=Xq3v...the long random string...
PUID=1000
PGID=1000
```

Save the API key somewhere safe, such as a password manager. It's the only thing protecting your saves.

### 3.4 Create the data folder

The container runs as your user, not root, so the folder must already exist and belong to you:

```bash
mkdir -p data
ls -ld data        # should show your username as owner
```

### 3.5 Start it

```bash
docker compose up -d --build
docker compose logs -f
```

Within a minute or two the log should show a line like:

```
INFO:savesync.manifest:manifest built: 20796 games, 706 KiB, 41.2s
```

That means the game database for automatic detection is ready. Press `Ctrl+C` to stop following the log; the server keeps running.

### 3.6 Open the firewall (if you have one)

Allow port 8420 from your home network only. For example, with `ufw` and a `192.168.1.x` network:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 8420 proto tcp
```

**Never** forward port 8420 on your router. To sync away from home, use Tailscale/WireGuard or HTTPS (step 8).

### 3.7 Check it from another machine

On your PC, open a browser and go to `http://192.168.1.50:8420/api/health` (with your server's address). You should see:

```json
{"ok":true,"version":"0.3.0"}
```

If you don't, see [Troubleshooting → Can't reach the server](#cant-reach-the-server).

<details>
<summary><b>Alternative: run without Docker (systemd)</b></summary>

```bash
sudo useradd --system --home /var/lib/savesync --shell /usr/sbin/nologin savesync
sudo mkdir -p /opt/savesync /var/lib/savesync
sudo cp -r server /opt/savesync/
sudo python3 -m venv /opt/savesync/venv
sudo /opt/savesync/venv/bin/pip install -r /opt/savesync/server/requirements.txt
sudo cp /opt/savesync/server/.env.example /opt/savesync/server/.env   # then edit it: set SAVESYNC_API_KEY
sudo chown -R savesync: /var/lib/savesync
sudo chmod 600 /opt/savesync/server/.env
```

Create `/etc/systemd/system/savesync.service`:

```ini
[Unit]
Description=SaveSync server
After=network-online.target
Wants=network-online.target

[Service]
User=savesync
WorkingDirectory=/opt/savesync/server
EnvironmentFile=/opt/savesync/server/.env
Environment=SAVESYNC_DATA=/var/lib/savesync
ExecStart=/opt/savesync/venv/bin/python run.py
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/savesync

[Install]
WantedBy=multi-user.target
```

Then enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now savesync
journalctl -u savesync -f
```

The `.env` file must be readable by systemd (it is, since systemd reads it as root before switching user). `PUID`/`PGID` are ignored outside Docker.
</details>

---

## 4. Set up the Windows PC

### 4.1 Install Python (build machine only)

1. Download Python 3.10 or newer from [python.org](https://www.python.org/downloads/windows/). Use the python.org installer, not the Microsoft Store one, so the build includes Tk.
2. In the installer, tick **"Add python.exe to PATH"**, then click **Install Now**.

### 4.2 Build and install the app

1. Open the `windows-client` folder in File Explorer.
2. Double-click **`build.bat`**. A console window opens, installs the build tools, and builds for a minute or two. It finishes with `Built dist\SaveSync.exe (tray app) and dist\savesync-cli.exe`.
3. Double-click **`install.bat`**. It copies both files to `%LOCALAPPDATA%\Programs\SaveSync`, adds **SaveSync** to the Start menu, and starts it. No admin rights are needed.

The `.exe` files are self-contained, so you can uninstall Python afterwards if you like. You'll need Python again only to rebuild after an update.

**Windows SmartScreen** may say "Windows protected your PC" the first time, because the app you built isn't code-signed. Click **More info → Run anyway**. That's expected for an app you built yourself.

### 4.3 Connect it to the server

1. SaveSync starts with its window open and a **sync icon in the system tray** (bottom-right, near the clock; you may need the **^** arrow to see it). On first run, the settings window opens automatically.
2. Fill in:
   - **Server URL:** `http://192.168.1.50:8420` (your address and port)
   - **API key:** paste the key from step 3.3
   - **Device name:** something like `gaming-pc`. This name appears in version history.
3. Click **Test connection**. It should say *Connected to SaveSync 0.3.0*.
4. Click **Save**.
5. Right-click the tray icon and tick **Start with Windows**, so SaveSync starts quietly in the tray every time you log in.

From now on, closing the window just hides it to the tray. Left-click the tray icon to open it again, or use **Quit SaveSync** in the tray menu to exit.

### 4.4 Add your games

1. Click **Scan for games…**. It takes a few seconds.
2. Each game with saves on this PC is listed and ticked. Untick anything you don't want synced. Games installed through Steam are hidden by default, since they already have Steam Cloud.
3. Click **Add selected**.

**Is a game missing?**
- Launch it once and save, so its save folder exists, then scan again.
- Or click **Add game…** and fill it in:
  - **Game name:** use the same name you'll use on the Deck. The ID is generated from it.
  - Under **Save folders**, click **Add…**, then **Browse…** to the folder. Use [PCGamingWiki](https://www.pcgamingwiki.com) ("Save game data location") if you don't know where it is.
  - **Check files** shows exactly what would sync.

**Is a game detected with the wrong folder?** Select it, click **Edit folders…**, then **Edit…** on the location, and **Browse…** to the right one.

Don't sync yet; step 6 does the first sync in the right order.

### 4.5 Optional: the Playnite extension

Skip this if you don't use [Playnite](https://playnite.link). With it, Playnite asks *"Upload your saves to SaveSync now?"* whenever you close a game. Before you start a game, it also offers to download newer saves from the Deck first.

1. Install the **.NET SDK** (8 is fine). In a terminal:
   ```bat
   winget install Microsoft.DotNet.SDK.8
   ```
   Or download it from [dotnet.microsoft.com](https://dotnet.microsoft.com/download).
2. Open the `playnite-extension` folder and double-click **`build.bat`**. It builds **`SaveSync.pext`** in the same folder.
3. Double-click **`SaveSync.pext`** (or drag it onto Playnite's window). Confirm the install, then restart Playnite.
4. In Playnite: **Add-ons → Extension settings → Generic → SaveSync**. Click **Test**. It should say *Working. N game(s) set up in SaveSync.*
   - If it can't find `savesync-cli.exe`, click **Browse…** and pick it in `%LOCALAPPDATA%\Programs\SaveSync`.

**Games are matched by name automatically**, so "Hollow Knight" in Playnite finds the `hollow-knight` SaveSync game. If a game you close isn't recognised, Playnite asks once which SaveSync game it is. You can also right-click any game → **SaveSync** → **Link to a SaveSync game…**.

---

## 5. Set up the Steam Deck

### 5.1 Install Decky Loader (skip if you have it)

1. On the Deck, set a password if you haven't: **Desktop Mode → Konsole → `passwd`**.
2. In Desktop Mode, open a browser, go to [decky.xyz](https://decky.xyz) and download the installer.
3. Run it, choose the **recommended / release** version, and enter your password when asked.
4. Return to Gaming Mode. Press the **`…`** (Quick Access) button. You should see a new **plug icon**, which is Decky.

### 5.2 Build the plugin (on your build machine, not the Deck)

```bash
cd savesync/decky-plugin
./package.sh
```

This installs the build tools, compiles the plugin and produces **`decky-plugin/SaveSync.zip`**.

### 5.3 Copy the zip to the Deck

Use any of these:
- **SSH/SCP:** enable SSH on the Deck (`sudo systemctl enable --now sshd` in Konsole), then from the build machine run `scp SaveSync.zip deck@steamdeck:~/Downloads/`.
- **USB stick or SD card:** copy the file into the Deck's `~/Downloads` in Desktop Mode.
- **KDE Connect, Warpinator, or a browser download** in Desktop Mode.

### 5.4 Install the plugin

1. In Gaming Mode, open Quick Access (**`…`**) and choose the **plug icon** (Decky).
2. Open Decky's settings (the **gear** at the top), then **General**, and turn on **Developer mode**.
3. A **Developer** section appears. Choose **Install Plugin from ZIP File**, browse to `~/Downloads/SaveSync.zip`, and confirm.
4. Back in the Decky plugin list, open **SaveSync**.

### 5.5 Connect it to the server

1. The panel says **Setup needed**. Press **Server settings…**.
2. Fill in the same **Server URL** and **API key** as on the PC (press **Steam + X** if the on-screen keyboard doesn't appear). Give it a **Device name** like `steam-deck`.
3. Press **Test connection**, then **Save**.

### 5.6 Add your games

1. Scroll down to **Find games** and press **Scan for games**.
2. Tick the games you want and press **Add selected**. Each game shows which Proton prefix it was found in. Non-Steam shortcuts show their shortcut names.

**Is a game missing?** Launch it once from Gaming Mode and save, so its Proton prefix and save folder exist, then scan again. Or use **Add a game by hand → Add game manually…**:
- **Game name:** type **exactly the same name you used on the PC**. The ID and location name ("Saves") then match the PC automatically.
- Press **Choose save folder…** to open the Deck's folder browser. Proton saves are usually under
  `~/.local/share/Steam/steamapps/compatdata/<number>/pfx/drive_c/users/steamuser/AppData/...`
  The README has [a table mapping Windows folders to Proton folders](../README.md#finding-save-folders-by-hand-for-games-detection-misses).

**Is a game in the wrong folder?** Press **Folders & versions…** under it, then **Change folder…**.

### 5.7 Prompts when you finish playing

These are on by default and work in Gaming Mode without opening the panel:
- **When you close a game**, a dialog asks **Sync now / Not now / Never for this game**.
- **When you start a game** whose cloud saves are newer, you get a notification telling you to quit and sync first. Steam doesn't let plugins pause a launch, so this is a warning only.

To change them, open the panel and find **When you play**: *When a game closes* can be **Ask to sync**, **Sync automatically** or **Do nothing**, and **Warn on launch** can be turned off.

**Matching games:** SaveSync recognises a game by its Proton prefix (`compatdata/<id>`) or by name. If you close a non-Steam game it doesn't recognise, it asks once which SaveSync game it is. Real Steam games are never asked about.

---

## 6. Your first sync

The first sync of each game decides which device's saves are the starting point. Do it in this order.

### 6.1 Pick a "source" device per game

For each game, decide which device has the progress you want to keep. Usually that's the PC.

### 6.2 Sync the source device first

On the **PC**, click **Sync all**.
- Games that only exist on the PC upload: **Will upload → Up to date**.
- A game that's *already in the cloud* (for example, you synced the Deck first) shows **Conflict**. Select it and choose **Keep this PC's saves (upload)** if the PC's progress is the one you want.

### 6.3 Then sync the other device

On the **Deck**, press **Sync all games**.
- A game with **no** saves on the Deck yet downloads automatically.
- A game with **its own** saves on the Deck shows **Conflict** the first time. That's deliberate: SaveSync won't guess which progress you want. Press **Use cloud saves** to take the PC's progress, or **Keep Deck saves** if the Deck's is newer.

The Deck's previous saves are backed up before any download, so a wrong choice can be undone. See [Undoing a sync](#undoing-a-sync).

### 6.4 Check it worked

1. Launch the game on the Deck and confirm your PC progress is there.
2. Play a little, save, and quit the game.
3. On the Deck, **Sync all games**. It should say **Uploaded**.
4. On the PC, **Sync all**. It should say **Downloaded**.
5. Launch the game on the PC and confirm the Deck progress is there.

After that first round, syncing is automatic: each device just uploads or downloads.

---

## 7. Everyday use

**Switching from PC to Deck:**
1. Quit the game on the PC. Many games only write their save when you quit.
2. Sync on the PC:
   - **With Playnite:** answer **Sync now** when it asks.
   - **Without Playnite:** right-click the tray icon → **Sync all now**.
3. Start the game on the Deck. If the cloud has newer saves you'll get a notification. In that case quit, then **`…` → Decky → SaveSync → Sync all games**, and start it again.

   To skip that round trip: sync the Deck first whenever the PC's tray icon has notified you about new saves.
4. Play. When you quit on the Deck, answer **Sync now**.

**Switching back to the PC:**
1. Quit on the Deck and answer **Sync now**.
2. On the PC, the tray icon turns blue and notifies you within 15 minutes. Right-click → **Check for changes now** to see it straight away.
3. **With Playnite:** just start the game. It offers to download the Deck's saves first. **Without Playnite:** tray → **Sync all now**, then play.

**Habits that avoid conflicts:**
- Always sync **after** playing and **before** playing on the other device.
- If you forget and play on both, you'll get a **Conflict**. Choose the device with the progress you want; nothing is lost either way. The other side's saves are kept in version history (cloud) or backups (local).

### Undoing a sync

- **Restore an older cloud version:**
  - **PC:** select the game, then **Version history…**, choose a version, and **Restore selected**.
  - **Deck:** **Folders & versions…**, then tap a version twice.

  After restoring, sync once. The restored saves become the newest cloud version.
- **Restore the saves you had before a download:** local backups are zip files. Unzip one into the save folder.
  - **PC:** **Version history… → Open local backups**.
  - **Deck:** `~/homebrew/settings/SaveSync/backups/<game>/`.

The server keeps the last 20 versions of each game by default; set `SAVESYNC_KEEP_VERSIONS` in `.env` to change that. Each device keeps its last 10 local backups.

---

## 8. Optional: HTTPS

You can skip this if you only sync at home or over Tailscale/WireGuard. Do it if you want to sync over any network you don't control.

### 8.1 Create a certificate on the server

Replace the IP and name with your server's:

```bash
cd ~/savesync/server
mkdir -p data/tls
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -days 3650 -nodes \
  -keyout data/tls/key.pem -out data/tls/cert.pem -subj "/CN=savesync" \
  -addext "subjectAltName=IP:192.168.1.50,DNS:savesync.lan"
```

The address in `subjectAltName` must match what you type in the clients' Server URL.

### 8.2 Turn it on

In `docker-compose.yml`, uncomment these two lines:

```yaml
      SAVESYNC_TLS_CERT: /data/tls/cert.pem
      SAVESYNC_TLS_KEY: /data/tls/key.pem
```

Then restart:

```bash
docker compose up -d
curl --cacert data/tls/cert.pem https://192.168.1.50:8420/api/health
```

### 8.3 Point the clients at it

1. Copy **`data/tls/cert.pem`**, the public certificate, to each device. **Never copy `key.pem`.**
2. **PC:** Settings, then change the URL to `https://192.168.1.50:8420`. Use **Browse…** next to **CA certificate** to pick `cert.pem`, then **Test connection** and **Save**.
3. **Deck:** put `cert.pem` somewhere like `~/savesync-cert.pem`. In **Server settings…**, change the URL to `https://…` and enter that path in **CA certificate**, then **Test connection** and **Save**.

If you already run a reverse proxy with a real certificate (Caddy, Traefik, Nginx Proxy Manager), you can use that instead:
1. Proxy to `http://127.0.0.1:8420`.
2. Change the compose port mapping to `"127.0.0.1:8420:8420"`.
3. Leave **CA certificate** empty on the clients.

---

## 8b. Optional: your VPN only while syncing

Use this if you reach your server from outside home through a VPN you already have. SaveSync switches that VPN on just before a sync and off right after. At home, where the server answers directly, it leaves the VPN alone. Nothing is imported or copied: SaveSync drives the tunnel or connection you already set up.

### On Windows (official WireGuard app)

1. Check your tunnel is in the WireGuard app and connects when you click **Activate**. Then click **Deactivate**; SaveSync will switch it on when needed.
2. Click **Start**, type `PowerShell`, right-click it → **Run as administrator**, then:
   ```powershell
   cd "C:\path\to\savesync\windows-client"
   powershell -ExecutionPolicy Bypass -File vpn-setup.ps1
   ```
   It lists your WireGuard tunnels, asks which one SaveSync should use, and finishes with *"Done. SaveSync will activate/deactivate your WireGuard tunnel: home"*.
3. In SaveSync: **Settings…** → under **WireGuard**:
   1. Tick **Connect WireGuard for syncs, then disconnect**.
   2. Press **Detect**. It fills in the tunnel name.
   3. Press **Test WireGuard**. It should say *"…reached the server, and disconnected again. It works."*
   4. Press **Save**.

### On the Steam Deck

1. Make sure your VPN is set up in Desktop Mode's network settings and connects from the network icon.
2. In Gaming Mode: **SaveSync → Server settings…** → turn on **Connect VPN for syncs**, and pick your VPN from **VPN connection**.
3. Press **Test VPN**.
   - If it says *"…It works."*, press **Save** and you're done.
   - If it says *"SteamOS isn't letting SaveSync switch your VPN yet"*, go to Desktop Mode, open **Konsole**, and run this once, with your connection's name:
     ```bash
     sudo ~/homebrew/plugins/SaveSync/vpn-setup.sh "Your VPN name"
     ```
     It should end with *"Test: deck connected and disconnected '…' successfully."* Then go back and press **Test VPN** again, then **Save**.

### What to expect

- **Sync all, the Playnite or Deck "Sync now" prompts, version history and scans** switch the VPN on if needed, do their work, then switch it off. The activity log shows *Connecting VPN… / VPN connected / Disconnecting VPN*.
- **Away from home,** the tray icon and Deck panel show **"Offline: … connects when you sync"** between syncs. That's normal: background checks never switch the VPN on. **Refresh** / **Check for changes now** do.
- **Playnite's before-launch check** switches the VPN on too, so starting a linked game away from home takes a few seconds longer. Press **Cancel** in its progress dialog to skip the check and play straight away.

---

## 9. Troubleshooting

### Can't reach the server

The message reads *"Cannot reach server at …"*. Check these in order:

1. On the server, run `docker compose ps`. Is the container `running`? If not, check `docker compose logs`.
2. On the server, run `curl http://localhost:8420/api/health`. If that works but other devices can't connect, it's the network.
3. Is the IP right, and did it change? (Step 3.1.)
4. Is a firewall blocking port 8420? (Step 3.6.)
5. Is the Deck on the same network, and not a guest Wi-Fi that isolates devices?

### Other errors

| Message | What it means / what to do |
| --- | --- |
| *Server rejected the API key (401)* | The key doesn't match the server's `.env`. Re-paste it with no spaces. |
| *Too many failed logins from this address* | 10 wrong keys from that device's IP. Wait 5 minutes, then fix the key. |
| *Refusing plain http:// to …: it looks like a public address* | You entered a public IP or domain with `http://`. Use the server's LAN address, or set up HTTPS (step 8). |
| *Server's HTTPS certificate isn't trusted* | Set **CA certificate** to the server's `cert.pem`. Also check that the URL's address appears in the certificate's `subjectAltName`. |
| *Server redirected to …; refusing to follow* | Your URL points at something that redirects (often a reverse proxy sending `http`→`https`). Enter the final `https://` URL directly. |
| *Server is still downloading the game database* | Wait a minute after the server's first start, then scan again. |
| *Server could not build the game database* | The server can't reach GitHub. Give it internet access, or see the README for `SAVESYNC_MANIFEST_FILE`. |
| *Conflict* every time on a game | The two devices aren't tracking the same thing. Check that the game has the **same ID** and **same location names** on both: on the PC, **Edit folders…**; on the Deck, compare it with the scan results. Detected entries match automatically; hand-made ones must use the same game name / ID / location name. |
| *kept on server only (no folder here): …* | The other device syncs an extra folder for this game that this device doesn't have, such as a config folder. Its files stay safely in the cloud. You can ignore this. |
| *SaveSync isn't allowed to switch WireGuard on this PC yet* | Run `vpn-setup.ps1` as administrator (step 8b). |
| *The WireGuard tunnel '…' didn't start* | The name in Settings must match the tunnel you picked in `vpn-setup.ps1`. Press **Detect** to fill it in, or rerun the script if you renamed the tunnel. |
| *SteamOS isn't letting SaveSync switch your VPN yet* (Deck) | Run `sudo ~/homebrew/plugins/SaveSync/vpn-setup.sh` once (step 8b). If a SteamOS update removed its rule, run it again. |
| *There's no VPN connection named '…' any more* (Deck) | You renamed or removed the connection. Pick it again in **Server settings…**. |
| A launch in Playnite waits on *"Checking cloud saves…"* | Press **Cancel** to play now. Without a VPN set up, the check gives up within about 5 seconds when the server is unreachable. |
| *Connected VPN '…', but the server still isn't reachable* | The tunnel works, but the server isn't reachable through it. Check the tunnel's `AllowedIPs` includes the server's address, and that the Server URL uses that address. |
| *Can't sync '…': its name isn't valid on every system* | A file name would break on Windows (e.g. it ends with a dot). Add it to that location's **Skip files** list. |

### Server won't start

| Log says | Fix |
| --- | --- |
| *SAVESYNC_API_KEY must be set to a random value of at least 16 characters* | Generate a key (step 3.3) and put it in `.env`. |
| *Data directory /data is not writable* / *Permission denied* | `PUID`/`PGID` in `.env` don't own `data/`. Run `sudo chown -R $(id -u):$(id -g) data`, or fix the values in `.env`. |

### Game problems

| Problem | Fix |
| --- | --- |
| A game isn't found by **Scan** | Launch the game once and save, then scan again. If it's still missing, add it by hand. Some games keep saves in the Windows registry, which SaveSync can't sync. |
| The same game is found twice on the Deck | It has two Proton prefixes (often an old one left behind). Pick the one with the most recent saves; each game can only be added once. |

### Plugin problems

| Problem | Fix |
| --- | --- |
| The SaveSync plugin doesn't appear on the Deck | Reinstall the zip (step 5.4), then reboot the Deck. |
| Typed text vanished after choosing a folder on the Deck | The folder browser can briefly close the panel. Reopen **Add game manually…**; the fields are remembered. |

### Where the logs are

| Component | Location |
| --- | --- |
| Server | `docker compose logs` (or `journalctl -u savesync`) |
| Windows app | The **Activity** panel at the bottom of the window. The command-line version prints to the console. |
| Deck plugin | Usually `~/homebrew/logs/SaveSync/` (view in Desktop Mode or over SSH) |

---

## 10. Updating, backups and uninstalling

### Updating

1. Get the new code: `git pull`, or copy the folders again.
2. **Server:** `cd server && docker compose up -d --build`.
3. **Windows:** quit SaveSync from the tray, run `build.bat` and then `install.bat` again. Settings live in `%APPDATA%\SaveSync` and are kept.
   - **Playnite:** run `playnite-extension\build.bat` and open the new `SaveSync.pext`. Links and settings are kept.
4. **Deck:** rebuild `SaveSync.zip` and install it again from ZIP. Settings live in `~/homebrew/settings/SaveSync` and are kept.

### What to back up

| What | Where | Why |
| --- | --- | --- |
| Server data | `server/data/` (`archives/`, `savesync.db`, `tls/`) | This *is* your cloud. Back it up with the rest of your home lab. |
| Server settings | `server/.env` | Contains your API key. |
| PC settings | `%APPDATA%\SaveSync\config.json` | Your game list. |
| Deck settings | `~/homebrew/settings/SaveSync/config.json` | Your game list. |

### Rotating the API key

Do this if a device is lost or you think the key leaked.
1. Generate a new key (step 3.3) and put it in `.env`.
2. Run `docker compose up -d`.
3. Enter the new key in **Settings** on each device.

### Uninstalling

- **Server:** `docker compose down`, then delete the folder. Keep `data/` if you want your saves.
- **Windows:** double-click `windows-client\uninstall.bat`. It:
  1. Quits SaveSync. It asks you to quit from the tray first, and only force-closes with your OK.
  2. Removes "Start with Windows", the Start menu shortcut and the programs.
  3. Offers to remove the WireGuard tasks. Windows asks for administrator permission for this.
  4. Asks whether to delete your settings and local backups in `%APPDATA%\SaveSync`. The default is to keep them.

  Then, in Playnite, uninstall the extension under **Add-ons → Installed → Generic**.
- **Deck:**
  1. If you ran `vpn-setup.sh`, remove its rule first: `sudo ~/homebrew/plugins/SaveSync/vpn-setup.sh --remove`. Your VPN connection itself stays.
  2. Decky → settings → **Plugins** → SaveSync → **Uninstall**.
  3. Delete `~/homebrew/settings/SaveSync` if you don't want to keep its settings and backups.

Your game saves themselves are never deleted by uninstalling.
