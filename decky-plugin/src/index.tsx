import {
  ButtonItem,
  ConfirmModal,
  Field,
  PanelSection,
  PanelSectionRow,
  showModal,
  staticClasses,
  ToggleField,
  DropdownItem,
} from "@decky/ui";
import { callable, definePlugin, toaster } from "@decky/api";
import { useEffect, useState } from "react";
import { FaCloudUploadAlt } from "react-icons/fa";
import { AddGameSection, drafts, ManageGame, SettingsModal } from "./manage";
import { startLifecycleHooks } from "./hooks";

type Action = "nothing" | "in_sync" | "upload" | "download" | "conflict" | "error" | "offline";

interface ServerVersion {
  version: number;
  device: string;
  created_at: number;
}

interface GameStatus {
  id: string;
  name: string;
  path: string;
  action: Action;
  label: string;
  local_files?: number;
  path_exists?: boolean;
  server?: ServerVersion | null;
}

interface StatusResponse {
  ok: boolean;
  error?: string;
  config_path: string;
  device?: string;
  server?: string;
  games?: GameStatus[];
}

interface SyncResult {
  ok: boolean;
  id?: string;
  name?: string;
  action?: Action;
  message?: string;
  error?: string;
}

const getStatus = callable<[useVpn: boolean], StatusResponse>("get_status");
const syncGame = callable<[gameId: string, mode: string], SyncResult>("sync_game");
const syncAll = callable<[], { ok: boolean; error?: string; results?: SyncResult[] }>("sync_all");

interface Candidate {
  key: string;
  id: string;
  name: string;
  context: string;
  via_steam: boolean;
  status: "saves" | "empty" | "installed";
  status_text: string;
  files: number;
  locations: { name: string; path: string; display?: string; include: string[]; exists: boolean }[];
}

interface DetectResponse {
  ok: boolean;
  error?: string;
  candidates?: Candidate[];
  configured?: number;
  scanned?: number;
}

const detectGames = callable<[], DetectResponse>("detect_games");
const addGames = callable<[keys: string[]], { ok: boolean; error?: string; added?: string[] }>("add_games");

const fmtTime = (ts: number) => new Date(ts * 1000).toLocaleString();

interface HooksResponse {
  ok: boolean;
  error?: string;
  on_close?: "ask" | "auto" | "off";
  warn_on_launch?: boolean;
  linked?: number;
  ignored?: number;
}
const getHooks = callable<[], HooksResponse>("get_hooks");
const saveHooks = callable<[onClose: string, warn: boolean], { ok: boolean; error?: string }>("save_hooks");
const forgetLinks = callable<[], { ok: boolean }>("forget_links");

function PromptsSection() {
  const [h, setH] = useState<HooksResponse | null>(null);
  const load = async () => setH(await getHooks());
  useEffect(() => {
    load();
  }, []);
  if (!h?.ok) return null;
  const update = async (onClose: string, warn: boolean) => {
    await saveHooks(onClose, warn);
    await load();
  };
  return (
    <PanelSection title="When you play">
      <PanelSectionRow>
        <DropdownItem
          label="When a game closes"
          rgOptions={[
            { data: "ask", label: "Ask to sync" },
            { data: "auto", label: "Sync automatically" },
            { data: "off", label: "Do nothing" },
          ]}
          selectedOption={h.on_close}
          onChange={(o) => update(o.data, !!h.warn_on_launch)}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <ToggleField
          label="Warn on launch"
          description="If the cloud already has newer saves when a game starts"
          checked={!!h.warn_on_launch}
          onChange={(v: boolean) => update(h.on_close ?? "ask", v)}
        />
      </PanelSectionRow>
      {((h.linked ?? 0) > 0 || (h.ignored ?? 0) > 0) && (
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            description={`${h.linked} linked game(s), ${h.ignored} set to never ask`}
            onClick={async () => {
              await forgetLinks();
              await load();
            }}
          >
            Forget game links
          </ButtonItem>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}

function ScanSection({ onAdded, disabled }: { onAdded: () => Promise<void>; disabled: boolean }) {
  const [scan, setScan] = useState<DetectResponse | null>(null);
  const [scanning, setScanning] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [showSteam, setShowSteam] = useState(false);

  const runScan = async () => {
    setScanning(true);
    try {
      const r = await detectGames();
      setScan(r);
      // Preselect games that have saves; skip Steam games and duplicates of the same game.
      const pre = new Set<string>();
      const ids = new Set<string>();
      for (const c of r.candidates ?? []) {
        if (c.status === "saves" && !c.via_steam && !ids.has(c.id)) {
          pre.add(c.key);
          ids.add(c.id);
        }
      }
      setSelected(pre);
    } finally {
      setScanning(false);
    }
  };

  const add = async () => {
    const r = await addGames([...selected]);
    toaster.toast({
      title: "SaveSync",
      body: r.ok ? `Added ${r.added?.length ?? 0} game(s)` : `Error: ${r.error}`,
    });
    setScan(null);
    setSelected(new Set());
    await onAdded();
  };

  const toggle = (key: string, on: boolean) => {
    const next = new Set(selected);
    on ? next.add(key) : next.delete(key);
    setSelected(next);
  };

  const all = scan?.candidates ?? [];
  const shown = all.filter((c) => showSteam || !c.via_steam);
  const steamCount = all.filter((c) => c.via_steam).length;

  return (
    <PanelSection title="Find games">
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={runScan} disabled={disabled || scanning}>
          {scanning ? "Scanning…" : scan ? "Scan again" : "Scan for games"}
        </ButtonItem>
      </PanelSectionRow>
      {scan && !scan.ok && (
        <PanelSectionRow>
          <Field label="Scan failed" description={scan.error} />
        </PanelSectionRow>
      )}
      {scan?.ok && (
        <>
          <PanelSectionRow>
            <Field
              description={
                `${shown.length} new game(s) in ${scan.scanned} location(s)` +
                (scan.configured ? ` · ${scan.configured} already added` : "")
              }
            />
          </PanelSectionRow>
          {steamCount > 0 && (
            <PanelSectionRow>
              <ToggleField
                label={`Show Steam games (${steamCount})`}
                description="These already have Steam Cloud"
                checked={showSteam}
                onChange={setShowSteam}
              />
            </PanelSectionRow>
          )}
          {shown.map((c) => (
            <PanelSectionRow key={c.key}>
              <ToggleField
                label={c.name}
                description={
                  `${c.status_text}${c.files ? ` (${c.files} files)` : ""}\n${c.context}\n` +
                  c.locations.filter((l) => l.exists).map((l) => l.display ?? l.path).join("\n")
                }
                checked={selected.has(c.key)}
                onChange={(on: boolean) => toggle(c.key, on)}
              />
            </PanelSectionRow>
          ))}
          {shown.length > 0 && (
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={add} disabled={selected.size === 0}>
                {`Add ${selected.size} selected`}
              </ButtonItem>
            </PanelSectionRow>
          )}
        </>
      )}
    </PanelSection>
  );
}

function describe(g: GameStatus): string {
  const cloud = g.server ? `Cloud v${g.server.version} · ${g.server.device} · ${fmtTime(g.server.created_at)}` : "Cloud: none";
  const local = g.path_exists === false ? "Local folder missing" : `Local: ${g.local_files ?? 0} file(s)`;
  return `${g.label}\n${local}\n${cloud}`;
}

function Content() {
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [expanded, setExpandedState] = useState<string | null>(drafts.expanded);
  const setExpanded = (id: string | null) => {
    drafts.expanded = id;
    setExpandedState(id);
  };
  const openSettings = () => showModal(<SettingsModal onSaved={refresh} />);

  // useVpn: only the Refresh button connects WireGuard; automatic refreshes never do.
  const refresh = async (useVpn: boolean = false) => {
    setBusy("refresh");
    try {
      setStatus(await getStatus(useVpn));
    } finally {
      setBusy(null);
    }
  };

  useEffect(() => {
    refresh();
  }, []);

  const run = async (game: GameStatus, mode: "auto" | "push" | "pull") => {
    setBusy(game.id);
    try {
      const r = await syncGame(game.id, mode);
      toaster.toast({
        title: `SaveSync: ${game.name}`,
        body: r.ok ? r.message ?? "Done" : `Error: ${r.error}`,
      });
    } finally {
      setBusy(null);
      await refresh();
    }
  };

  const confirmForce = (game: GameStatus, mode: "push" | "pull") => {
    const push = mode === "push";
    showModal(
      <ConfirmModal
        strTitle={push ? "Keep Steam Deck saves?" : "Keep cloud saves?"}
        strDescription={
          push
            ? `This uploads the Deck's saves for ${game.name} as the newest cloud version. Older cloud versions stay on the server.`
            : `This replaces the Deck's saves for ${game.name} with the cloud copy. The current local saves are backed up first.`
        }
        strOKButtonText={push ? "Upload" : "Download"}
        onOK={() => run(game, mode)}
      />
    );
  };

  const runAll = async () => {
    setBusy("all");
    try {
      const r = await syncAll();
      if (!r.ok) {
        toaster.toast({ title: "SaveSync", body: `Error: ${r.error}` });
      } else {
        const results = r.results ?? [];
        const n = (a: Action) => results.filter((x) => x.action === a).length;
        const errors = results.filter((x) => !x.ok).length;
        toaster.toast({
          title: "SaveSync",
          body: `↑${n("upload")} ↓${n("download")} ✓${n("in_sync")}` +
            (n("conflict") ? ` · ${n("conflict")} conflict(s)` : "") +
            (errors ? ` · ${errors} error(s)` : ""),
        });
      }
    } finally {
      setBusy(null);
      await refresh();
    }
  };

  if (status && !status.ok) {
    return (
      <PanelSection title="SaveSync">
        <PanelSectionRow>
          <Field
            label="Setup needed"
            description={
              /missing 'server_url'|missing 'api_key'/.test(status.error ?? "")
                ? "Enter your SaveSync server's address and API key to get started."
                : status.error
            }
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={openSettings}>
            Server settings…
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => refresh()} disabled={busy !== null}>
            Retry
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  const games = status?.games ?? [];

  return (
    <>
      <PanelSection title={status?.device ? `SaveSync · ${status.device}` : "SaveSync"}>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={runAll} disabled={busy !== null || games.length === 0}>
            {busy === "all" ? "Syncing…" : "Sync all games"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => refresh(true)} disabled={busy !== null}>
            {busy === "refresh" ? "Checking…" : "Refresh status"}
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      {games.map((g) => (
        <PanelSection key={g.id} title={g.name}>
          <PanelSectionRow>
            <Field description={describe(g)} />
          </PanelSectionRow>
          {g.action === "conflict" ? (
            <>
              <PanelSectionRow>
                <ButtonItem layout="below" onClick={() => confirmForce(g, "pull")} disabled={busy !== null}>
                  Use cloud saves
                </ButtonItem>
              </PanelSectionRow>
              <PanelSectionRow>
                <ButtonItem layout="below" onClick={() => confirmForce(g, "push")} disabled={busy !== null}>
                  Keep Deck saves
                </ButtonItem>
              </PanelSectionRow>
            </>
          ) : (
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                onClick={() => run(g, "auto")}
                disabled={busy !== null || g.action === "in_sync" || g.action === "nothing" || g.action === "error"}
              >
                {busy === g.id ? "Syncing…" : g.action === "download" ? "Download" : g.action === "upload" ? "Upload" : "Sync"}
              </ButtonItem>
            </PanelSectionRow>
          )}
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => setExpanded(expanded === g.id ? null : g.id)} disabled={busy !== null}>
              {expanded === g.id ? "Hide options" : "Folders & versions…"}
            </ButtonItem>
          </PanelSectionRow>
          {expanded === g.id && <ManageGame gameId={g.id} onChanged={refresh} />}
        </PanelSection>
      ))}
      {games.length === 0 && (
        <PanelSection>
          <PanelSectionRow>
            <Field description="No games yet. Use Scan for games below, or add one by hand." />
          </PanelSectionRow>
        </PanelSection>
      )}
      <ScanSection onAdded={refresh} disabled={busy !== null} />
      <AddGameSection onAdded={refresh} disabled={busy !== null} />
      <PromptsSection />
      <PanelSection title="Settings">
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={openSettings} description={status?.server}>
            Server settings…
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

export default definePlugin(() => {
  // Watch for games starting/stopping for as long as the plugin is loaded.
  const stopHooks = startLifecycleHooks();
  return {
    name: "SaveSync",
    titleView: <div className={staticClasses.Title}>SaveSync</div>,
    content: <Content />,
    icon: <FaCloudUploadAlt />,
    onDismount() {
      stopHooks();
    },
  };
});
