import { ConfirmModal, DialogButton, Focusable, ModalRoot, DialogHeader, DialogBody, DialogBodyText, showModal } from "@decky/ui";
import { callable, toaster } from "@decky/api";

// ---------------------------------------------------------------------------
// Watches Steam for games starting and stopping:
//  * when a game closes: ask to sync its saves (or sync automatically);
//  * when a game starts: warn if the cloud already has newer saves.
// Registered once when the plugin loads, so it works without opening the panel.
// ---------------------------------------------------------------------------

interface ResolveResponse {
  ok: boolean;
  error?: string;
  app_id?: string;
  is_shortcut?: boolean;
  on_close?: "ask" | "auto" | "off";
  warn_on_launch?: boolean;
  ignored?: boolean;
  game?: { id: string; name: string } | null;
  candidates?: { id: string; name: string }[];
}

interface SyncResult {
  ok: boolean;
  id?: string;
  name?: string;
  action?: string;
  message?: string;
  error?: string;
}

interface StatusResponse {
  ok: boolean;
  action?: string;
  server?: { version: number; device: string; created_at: number } | null;
  error?: string;
}

const resolveApp = callable<[appId: number, appName: string], ResolveResponse>("resolve_app");
const linkApp = callable<[appId: number, gameId: string], { ok: boolean; error?: string }>("link_app");
const syncGame = callable<[gameId: string, mode: string], SyncResult>("sync_game");
const gameStatus = callable<[gameId: string], StatusResponse>("game_status");

const toast = (title: string, body: string) => toaster.toast({ title, body });
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function appName(appId: number): string {
  try {
    return appStore.GetAppOverviewByAppID(appId)?.display_name ?? "";
  } catch {
    return "";
  }
}

// ---- sync + conflict handling ------------------------------------------------

async function runSync(gameId: string, name: string, mode: "auto" | "push" | "pull") {
  const r = await syncGame(gameId, mode);
  if (!r.ok) {
    toast(`SaveSync: ${name}`, `Sync failed: ${r.error}`);
    return;
  }
  if (r.action === "conflict") {
    askConflict(gameId, name);
    return;
  }
  toast(`SaveSync: ${name}`, r.message ?? "Done");
}

function askConflict(gameId: string, name: string) {
  showModal(
    <ConfirmModal
      strTitle={`${name}: choose which saves to keep`}
      strDescription={
        "These saves changed on this Deck and in the cloud since the last sync. " +
        "The copy you don't pick stays recoverable (cloud version history or a local backup)."
      }
      strOKButtonText="Keep Deck saves"
      strMiddleButtonText="Use cloud saves"
      strCancelButtonText="Decide later"
      onOK={() => runSync(gameId, name, "push")}
      onMiddleButton={() => runSync(gameId, name, "pull")}
    />
  );
}

// ---- linking an unrecognised non-Steam game (asked once) -----------------------

function LinkModal({
  closeModal,
  appId,
  title,
  candidates,
  onLinked,
}: {
  closeModal?: () => void;
  appId: number;
  title: string;
  candidates: { id: string; name: string }[];
  onLinked: (game: { id: string; name: string }) => void;
}) {
  const choose = async (g: { id: string; name: string } | null) => {
    await linkApp(appId, g ? g.id : "");
    closeModal?.();
    if (g) onLinked(g);
    else toast("SaveSync", `Won't ask about ${title} again`);
  };
  return (
    <ModalRoot closeModal={closeModal}>
      <DialogHeader>Which SaveSync game is {title}?</DialogHeader>
      <DialogBody>
        <DialogBodyText>Link it once and SaveSync will offer to sync its saves whenever you stop playing.</DialogBodyText>
        <Focusable style={{ display: "flex", flexDirection: "column", gap: "6px", maxHeight: "50vh", overflowY: "auto" }}>
          {candidates.map((g) => (
            <DialogButton key={g.id} onClick={() => choose(g)}>
              {g.name}
            </DialogButton>
          ))}
          <DialogButton onClick={() => choose(null)}>Don't sync this game</DialogButton>
          <DialogButton onClick={() => closeModal?.()}>Ask me later</DialogButton>
        </Focusable>
      </DialogBody>
    </ModalRoot>
  );
}

// ---- event handlers -------------------------------------------------------------

async function onGameStopped(appId: number) {
  await sleep(3000); // let the game finish writing saves and Proton exit
  const title = appName(appId) || `App ${appId}`;
  const r = await resolveApp(appId, title);
  if (!r.ok || r.on_close === "off" || r.ignored) return;

  const prompt = (game: { id: string; name: string }) => {
    if (r.on_close === "auto") {
      runSync(game.id, game.name, "auto");
      return;
    }
    showModal(
      <ConfirmModal
        strTitle={`Sync ${game.name} saves?`}
        strDescription="Upload your progress to SaveSync so you can continue on another device."
        strOKButtonText="Sync now"
        strMiddleButtonText="Never for this game"
        strCancelButtonText="Not now"
        onOK={() => runSync(game.id, game.name, "auto")}
        onMiddleButton={async () => {
          await linkApp(appId, "");
          toast("SaveSync", `Won't ask about ${game.name} again`);
        }}
      />
    );
  };

  if (r.game) {
    prompt(r.game);
  } else if (r.is_shortcut && (r.candidates?.length ?? 0) > 0) {
    // Only non-Steam shortcuts: real Steam games have Steam Cloud.
    showModal(<LinkModal appId={appId} title={title} candidates={r.candidates!} onLinked={prompt} />);
  }
}

async function onGameStarted(appId: number) {
  const r = await resolveApp(appId, appName(appId));
  if (!r.ok || !r.game || !r.warn_on_launch || r.ignored) return;
  const st = await gameStatus(r.game.id);
  if (!st.ok) return; // offline: stay quiet
  const from = st.server ? ` from ${st.server.device}` : "";
  if (st.action === "download") {
    toast(
      `SaveSync: newer ${r.game.name} saves${from}`,
      "Quit the game and sync before playing, or you'll get a conflict later."
    );
  } else if (st.action === "conflict") {
    toast(`SaveSync: ${r.game.name} needs a decision`, "Quit and open SaveSync to choose which saves to keep.");
  }
}

// ---- registration ----------------------------------------------------------------

export function startLifecycleHooks(): () => void {
  const instances = new Map<number, number>(); // nInstanceID -> appId
  let lastLaunched = 0;
  const regs: { unregister: () => void }[] = [];

  try {
    regs.push(
      SteamClient.Apps.RegisterForGameActionStart((_actionId: number, appId: string, action: string) => {
        if (action === "LaunchApp") lastLaunched = Number(appId) || 0;
      })
    );
  } catch (e) {
    console.warn("SaveSync: couldn't watch game launches", e);
  }

  try {
    regs.push(
      SteamClient.GameSessions.RegisterForAppLifetimeNotifications((n) => {
        // Non-Steam shortcuts sometimes report unAppID 0; fall back to the launch event / running app.
        if (n.bRunning) {
          const appId = n.unAppID || lastLaunched || SteamUIStore.MainRunningAppID || 0;
          if (!appId) return;
          instances.set(n.nInstanceID, appId);
          onGameStarted(appId).catch((e) => console.error("SaveSync start hook", e));
        } else {
          const appId = instances.get(n.nInstanceID) || n.unAppID;
          instances.delete(n.nInstanceID);
          if (!appId) return;
          onGameStopped(appId).catch((e) => console.error("SaveSync stop hook", e));
        }
      })
    );
  } catch (e) {
    console.error("SaveSync: couldn't watch game sessions", e);
  }

  return () => regs.forEach((r) => r.unregister());
}
