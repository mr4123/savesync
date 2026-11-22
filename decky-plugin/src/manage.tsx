import {
  ButtonItem,
  DialogBody,
  DialogBodyText,
  DialogButton,
  DialogFooter,
  DialogHeader,
  Field,
  Focusable,
  ModalRoot,
  PanelSection,
  PanelSectionRow,
  TextField,
  ToggleField,
  DropdownItem,
} from "@decky/ui";
import { callable, openFilePicker, toaster } from "@decky/api";
import type { FileSelectionType } from "@decky/api/dist/types";
import { useEffect, useState } from "react";

// ---------------------------------------------------------------------------
// Backend calls
// ---------------------------------------------------------------------------

export interface ConfigLocation {
  name: string;
  path: string;
  abs: string;
  start: string;
  include: string[];
}

export interface ConfigGame {
  id: string;
  name: string;
  locations: ConfigLocation[];
}

export interface ConfigResponse {
  ok: boolean;
  error?: string;
  config_path: string;
  home?: string;
  picker_start?: string;
  server_url?: string;
  device_name?: string;
  ca_cert?: string;
  has_api_key?: boolean;
  games?: ConfigGame[];
}

interface Version {
  version: number;
  device: string;
  created_at: number;
  size: number;
}

type Ok = { ok: boolean; error?: string; message?: string };

export const getConfig = callable<[], ConfigResponse>("get_config");
const testConnection = callable<[url: string, key: string, ca: string], Ok & { version?: string; games?: number }>(
  "test_connection"
);
const saveSettings = callable<[url: string, key: string, device: string, ca: string], Ok>("save_settings");
const getVpn = callable<[], Ok & { enabled?: boolean; tunnel?: string; when_needed?: boolean }>("get_vpn");
const saveVpn = callable<[enabled: boolean, tunnel: string, whenNeeded: boolean], Ok>("save_vpn");
const testVpn = callable<[tunnel: string], Ok>("test_vpn");
const listVpn = callable<[], Ok & { connections?: { name: string; type: string; active: boolean }[] }>("list_vpn");
const setLocationPath = callable<[gameId: string, index: number, path: string], Ok>("set_location_path");
const addManualGame = callable<[name: string, gameId: string, locName: string, path: string], Ok & { id?: string }>(
  "add_manual_game"
);
const removeGame = callable<[gameId: string], Ok>("remove_game");
const listVersions = callable<[gameId: string], Ok & { versions?: Version[] }>("list_versions");
const restoreVersion = callable<[gameId: string, version: number], Ok>("restore_version");

const FOLDER = 1 as unknown as FileSelectionType;
const fmtTime = (ts: number) => new Date(ts * 1000).toLocaleString();
const toast = (body: string) => toaster.toast({ title: "SaveSync", body });

async function pickFolder(start: string): Promise<string | null> {
  try {
    const r = await openFilePicker(FOLDER, start, false, true, undefined, undefined, true);
    return r?.path || null;
  } catch {
    return null; // cancelled
  }
}

// The folder picker opens full-screen, which can unmount the Quick Access
// panel. Keep in-progress edits here so they survive that round-trip.
export const drafts = {
  expanded: null as string | null,
  add: { open: false, name: "", id: "", loc: "Saves", path: "" },
};

const row = { display: "flex", gap: "8px", flexWrap: "wrap" as const };

// ---------------------------------------------------------------------------
// Server settings (modal: text fields only)
// ---------------------------------------------------------------------------

export function SettingsModal({ closeModal, onSaved }: { closeModal?: () => void; onSaved: () => void }) {
  const [cfg, setCfg] = useState<ConfigResponse | null>(null);
  const [url, setUrl] = useState("");
  const [key, setKey] = useState("");
  const [device, setDevice] = useState("steam-deck");
  const [ca, setCa] = useState("");
  const [vpnOn, setVpnOn] = useState(false);
  const [tunnel, setTunnel] = useState("");
  const [whenNeeded, setWhenNeeded] = useState(true);
  const [vpnList, setVpnList] = useState<{ name: string; type: string; active: boolean }[] | null>(null);
  const [vpnListError, setVpnListError] = useState("");
  const [msg, setMsg] = useState("");

  useEffect(() => {
    getConfig().then((c) => {
      setCfg(c);
      if (c.ok) {
        setUrl(c.server_url || "http://");
        setDevice(c.device_name || "steam-deck");
        setCa(c.ca_cert || "");
      }
    });
    listVpn().then((l) => {
      setVpnList(l.ok ? l.connections ?? [] : []);
      if (!l.ok) setVpnListError(l.error ?? "");
    });
    getVpn().then((v) => {
      if (v.ok) {
        setVpnOn(!!v.enabled);
        setTunnel(v.tunnel || "");
        setWhenNeeded(v.when_needed !== false);
      }
    });
  }, []);

  const test = async () => {
    setMsg("Testing…");
    const r = await testConnection(url, key, ca);
    setMsg(r.ok ? `Connected (server ${r.version}, ${r.games} game(s) in the cloud)` : `Failed: ${r.error}`);
  };

  const save = async () => {
    const r = await saveSettings(url, key, device, ca);
    if (!r.ok) {
      setMsg(r.error ?? "Could not save");
      return;
    }
    if (vpnOn || tunnel.trim()) {
      const v = await saveVpn(vpnOn, tunnel, whenNeeded);
      if (!v.ok) {
        setMsg(`WireGuard: ${v.error}`);
        return;
      }
    }
    toast("Settings saved");
    closeModal?.();
    onSaved();
  };

  return (
    <ModalRoot closeModal={closeModal}>
      <DialogHeader>SaveSync settings</DialogHeader>
      <DialogBody>
        <TextField
          label="Server URL"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          description="e.g. http://192.168.1.50:8420"
        />
        <TextField
          label="API key"
          bIsPassword
          value={key}
          onChange={(e) => setKey(e.target.value)}
          description={cfg?.has_api_key ? "Leave empty to keep the current key" : "SAVESYNC_API_KEY from the server's .env"}
        />
        <TextField
          label="Device name"
          value={device}
          onChange={(e) => setDevice(e.target.value)}
          description="Shown in version history"
        />
        <TextField
          label="CA certificate (optional)"
          value={ca}
          onChange={(e) => setCa(e.target.value)}
          description="Path to the server's certificate, only for https:// with a self-signed certificate"
        />
        <ToggleField
          label="Connect VPN for syncs"
          description="Switches on your existing VPN before syncing and off after"
          checked={vpnOn}
          onChange={setVpnOn}
        />
        {vpnOn && (
          <>
            {vpnList && vpnList.length > 0 ? (
              <DropdownItem
                label="VPN connection"
                rgOptions={vpnList.map((c) => ({
                  data: c.name,
                  label: `${c.name}${c.type === "wireguard" ? " (WireGuard)" : ""}${c.active ? " · connected" : ""}`,
                }))}
                selectedOption={tunnel}
                strDefaultLabel="Choose…"
                onChange={(o) => setTunnel(o.data)}
              />
            ) : (
              <>
                <DialogBodyText>
                  {vpnList === null
                    ? "Looking for VPN connections…"
                    : `No VPN connections found${vpnListError ? ` (${vpnListError})` : ""}. Add yours in Desktop ` +
                      "Mode's network settings, or type its name:"}
                </DialogBodyText>
                <TextField label="VPN connection name" value={tunnel} onChange={(e) => setTunnel(e.target.value)} />
              </>
            )}
            <ToggleField
              label="Only when the server isn't reachable directly"
              description="At home it syncs without the VPN"
              checked={whenNeeded}
              onChange={setWhenNeeded}
            />
            <DialogButton
              style={{ marginTop: "8px" }}
              onClick={async () => {
                setMsg("Connecting VPN…");
                const t = await testVpn(tunnel);
                setMsg(t.ok ? t.message ?? "Works" : `VPN test failed: ${t.error}`);
              }}
            >
              Test VPN
            </DialogButton>
          </>
        )}
        {url.trim().toLowerCase().startsWith("http://") && (
          <DialogBodyText style={{ opacity: 0.7, fontSize: "12px" }}>
            Plain http:// is fine on your home network or a VPN; use https:// anywhere else.
          </DialogBodyText>
        )}
        {msg && <DialogBodyText>{msg}</DialogBodyText>}
        {cfg && <DialogBodyText style={{ opacity: 0.6, fontSize: "12px" }}>{cfg.config_path}</DialogBodyText>}
      </DialogBody>
      <DialogFooter>
        <Focusable style={row}>
          <DialogButton style={{ flex: 1 }} onClick={test}>
            Test connection
          </DialogButton>
          <DialogButton style={{ flex: 1 }} onClick={save}>
            Save
          </DialogButton>
        </Focusable>
      </DialogFooter>
    </ModalRoot>
  );
}

// ---------------------------------------------------------------------------
// Per-game management, shown inline under a game in the panel
// ---------------------------------------------------------------------------

export function ManageGame({ gameId, onChanged }: { gameId: string; onChanged: () => Promise<void> }) {
  const [game, setGame] = useState<ConfigGame | null>(null);
  const [versions, setVersions] = useState<Version[] | null>(null);
  const [armed, setArmed] = useState<string | null>(null); // two-tap confirmation key
  const [busy, setBusy] = useState(false);

  const load = async () => {
    const c = await getConfig();
    setGame(c.games?.find((g) => g.id === gameId) ?? null);
    const v = await listVersions(gameId);
    setVersions(v.ok ? v.versions ?? [] : []);
  };

  useEffect(() => {
    load();
  }, [gameId]);

  if (!game) return null;

  const changeFolder = async (i: number) => {
    const path = await pickFolder(game.locations[i].start);
    if (!path) return;
    const r = await setLocationPath(gameId, i, path);
    toast(r.ok ? `Folder updated for ${game.name}. The next sync will ask before overwriting anything.` : `Error: ${r.error}`);
    await load();
    await onChanged();
  };

  const restore = async (v: number) => {
    if (armed !== `v${v}`) {
      setArmed(`v${v}`);
      return;
    }
    setArmed(null);
    setBusy(true);
    try {
      const r = await restoreVersion(gameId, v);
      toast(r.ok ? `${game.name}: restored v${v}. Sync to make it the newest cloud version.` : `Error: ${r.error}`);
    } finally {
      setBusy(false);
      await onChanged();
    }
  };

  const remove = async () => {
    if (armed !== "remove") {
      setArmed("remove");
      return;
    }
    const r = await removeGame(gameId);
    toast(r.ok ? `Removed ${game.name} from this Deck (cloud copies are kept)` : `Error: ${r.error}`);
    drafts.expanded = null;
    await onChanged();
  };

  return (
    <>
      {game.locations.map((l, i) => (
        <PanelSectionRow key={`loc${i}`}>
          <Field
            label={l.name || "Save folder"}
            description={l.path + (l.include.length ? `\nonly: ${l.include.join(", ")}` : "")}
            bottomSeparator="none"
          />
          <ButtonItem layout="below" onClick={() => changeFolder(i)} disabled={busy}>
            Change folder…
          </ButtonItem>
        </PanelSectionRow>
      ))}
      <PanelSectionRow>
        <Field
          label="Cloud versions"
          description={versions === null ? "Loading…" : versions.length ? "Tap a version twice to restore it" : "None yet"}
          bottomSeparator="none"
        />
      </PanelSectionRow>
      {(versions ?? []).slice(0, 8).map((v) => (
        <PanelSectionRow key={`v${v.version}`}>
          <ButtonItem
            layout="below"
            onClick={() => restore(v.version)}
            disabled={busy}
            description={`${fmtTime(v.created_at)} · ${Math.max(1, Math.round(v.size / 1024))} KiB`}
          >
            {armed === `v${v.version}` ? `Tap again: restore v${v.version}` : `v${v.version} from ${v.device}`}
          </ButtonItem>
        </PanelSectionRow>
      ))}
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={remove} disabled={busy}>
          {armed === "remove" ? "Tap again to remove" : "Remove from this Deck"}
        </ButtonItem>
      </PanelSectionRow>
    </>
  );
}

// ---------------------------------------------------------------------------
// Add a game by hand (for games the scanner misses)
// ---------------------------------------------------------------------------

export function AddGameSection({ onAdded, disabled }: { onAdded: () => Promise<void>; disabled: boolean }) {
  const d = drafts.add;
  const [open, setOpen] = useState(d.open);
  const [name, setName] = useState(d.name);
  const [gid, setGid] = useState(d.id);
  const [loc, setLoc] = useState(d.loc);
  const [path, setPath] = useState(d.path);
  const [start, setStart] = useState("/home/deck");

  useEffect(() => {
    getConfig().then((c) => c.picker_start && setStart(c.picker_start));
  }, []);

  // write-through so the draft survives the file picker closing the panel
  const upd = (k: keyof typeof d, v: string | boolean, set: (x: any) => void) => {
    (d as any)[k] = v;
    set(v);
  };

  const choose = async () => {
    const p = await pickFolder(d.path || start);
    if (p) upd("path", p, setPath);
  };

  const add = async () => {
    const r = await addManualGame(d.name, d.id, d.loc, d.path);
    if (!r.ok) {
      toast(`Error: ${r.error}`);
      return;
    }
    toast(`Added ${d.name || r.id}`);
    drafts.add = { open: false, name: "", id: "", loc: "Saves", path: "" };
    setOpen(false);
    setName("");
    setGid("");
    setLoc("Saves");
    setPath("");
    await onAdded();
  };

  return (
    <PanelSection title="Add a game by hand">
      {!open ? (
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => upd("open", true, setOpen)} disabled={disabled}>
            Add game manually…
          </ButtonItem>
        </PanelSectionRow>
      ) : (
        <>
          <PanelSectionRow>
            <TextField label="Game name" value={name} onChange={(e) => upd("name", e.target.value, setName)} />
          </PanelSectionRow>
          <PanelSectionRow>
            <TextField
              label="Game ID (optional)"
              value={gid}
              onChange={(e) => upd("id", e.target.value, setGid)}
              description="Must match the ID on your PC. Empty = made from the name."
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <TextField
              label="Location name"
              value={loc}
              onChange={(e) => upd("loc", e.target.value, setLoc)}
              description="Must match the location name on your PC (default: Saves)."
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={choose} description={path || "No folder chosen"}>
              Choose save folder…
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={add} disabled={!name.trim() || !path}>
              Add game
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => upd("open", false, setOpen)}>
              Cancel
            </ButtonItem>
          </PanelSectionRow>
        </>
      )}
    </PanelSection>
  );
}
