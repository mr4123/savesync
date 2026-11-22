using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using Playnite.SDK;
using Playnite.SDK.Events;
using Playnite.SDK.Models;
using Playnite.SDK.Plugins;

namespace SaveSyncPlaynite
{
    /// <summary>
    /// SaveSync for Playnite:
    ///  * when a game closes, asks whether to sync its saves (or syncs automatically);
    ///  * before a game starts, offers to download newer saves from the cloud;
    ///  * right-click menu: sync now / link / unlink; main menu: sync all.
    /// All syncing is done by savesync-cli.exe, which shares config and a sync lock
    /// with the SaveSync tray app.
    /// </summary>
    public class SaveSyncPlugin : GenericPlugin
    {
        private static readonly ILogger logger = LogManager.GetLogger();

        // Playnite's Steam library plugin: those games have Steam Cloud, never offer to link them.
        private static readonly Guid SteamLibraryId = Guid.Parse("CB91DFC9-B977-43BF-8E70-55F46E410FAB");

        public override Guid Id { get; } = Guid.Parse("8f0c2b1e-6a4d-4c3e-9b57-2d1f7e9a5c41");

        internal SaveSyncSettingsViewModel SettingsVm { get; private set; }
        internal SaveSyncCli Cli { get; private set; }

        private List<CliGame> gameListCache;
        private DateTime gameListTime = DateTime.MinValue;

        public SaveSyncPlugin(IPlayniteAPI api) : base(api)
        {
            SettingsVm = new SaveSyncSettingsViewModel(this);
            Cli = new SaveSyncCli(() => SettingsVm.Settings);
            Properties = new GenericPluginProperties { HasSettings = true };
        }

        private SaveSyncSettings S { get { return SettingsVm.Settings; } }

        public override ISettings GetSettings(bool firstRunSettings)
        {
            return SettingsVm;
        }

        public override UserControl GetSettingsView(bool firstRunView)
        {
            return new SettingsView(this, SettingsVm);
        }

        // ------------------------------------------------------------------
        // Game lifecycle
        // ------------------------------------------------------------------

        public override void OnGameStopped(OnGameStoppedEventArgs args)
        {
            if (S.OnGameClosed == CloseAction.DoNothing || args.Game == null)
            {
                return;
            }
            var game = args.Game;
            // Give the game (and any launcher) a moment to finish writing saves and exit fully.
            Task.Run(async () =>
            {
                await Task.Delay(3000);
                OnUi(() => HandleGameClosed(game));
            });
        }

        private void HandleGameClosed(Game game)
        {
            try
            {
                var id = ResolveSaveSyncId(game, allowPrompt: true);
                if (id == null)
                {
                    return;
                }
                if (S.OnGameClosed == CloseAction.Ask)
                {
                    var syncNow = new MessageBoxOption("Sync now", true, false);
                    var notNow = new MessageBoxOption("Not now", false, true);
                    var never = new MessageBoxOption("Never ask for this game");
                    var choice = PlayniteApi.Dialogs.ShowMessage(
                        "Upload your " + game.Name + " saves to SaveSync now?\n\n" +
                        "If the cloud has newer saves from another device, SaveSync will ask before replacing anything.",
                        "SaveSync", MessageBoxImage.Question, new List<MessageBoxOption> { syncNow, notNow, never });
                    if (choice == never)
                    {
                        AddIgnored(game);
                        return;
                    }
                    if (choice != syncNow)
                    {
                        return;
                    }
                }
                SyncAndReport(game.Name, id, "sync");
            }
            catch (Exception e)
            {
                logger.Error(e, "SaveSync: handling game close failed");
            }
        }

        public override void OnGameStarting(OnGameStartingEventArgs args)
        {
            if (!S.CheckBeforeLaunch || args.Game == null)
            {
                return;
            }
            try
            {
                var game = args.Game;
                var id = ResolveSaveSyncId(game, allowPrompt: false);
                if (id == null)
                {
                    return;
                }
                CliResult status = null;
                OnUi(() => status = RunWithProgress(
                    "Checking cloud saves for " + game.Name + "…  (Cancel to play now)", 20, true,
                    "--timeout", "5", "status", id));
                if (status == null || status.Skipped)
                {
                    return;   // the user chose to play without checking
                }
                if (!status.Ok || status.Games == null || status.Games.Count == 0)
                {
                    Notify(id, game.Name + ": couldn't check cloud saves, so the game started without syncing. " +
                                (status.Error ?? ""), false);
                    return;   // offline or not set up: never block playing
                }
                var st = status.Games[0];
                if (st.Action == "error")
                {
                    Notify(id, game.Name + ": couldn't check cloud saves, so the game started without syncing. " +
                                st.Label, false);
                    return;
                }
                if (st.Action == "download")
                {
                    var download = new MessageBoxOption("Download, then play", true, false);
                    var play = new MessageBoxOption("Play without downloading");
                    var cancel = new MessageBoxOption("Cancel", false, true);
                    MessageBoxOption choice = null;
                    OnUi(() => choice = PlayniteApi.Dialogs.ShowMessage(
                        "Newer " + game.Name + " saves are in the cloud" + FromWhere(st.Server) + ".\n\n" +
                        "Download them before playing? Your current saves on this PC are backed up first.",
                        "SaveSync", MessageBoxImage.Question, new List<MessageBoxOption> { download, play, cancel }));
                    if (choice == download)
                    {
                        if (SyncAndReport(game.Name, id, "pull") == false)   // null = skipped: just play
                        {
                            args.CancelStartup = !AskPlayAnyway(game.Name);
                        }
                    }
                    else if (choice != play)
                    {
                        args.CancelStartup = true;
                    }
                }
                else if (st.Action == "conflict")
                {
                    var useCloud = new MessageBoxOption("Use cloud saves, then play", true, false);
                    var keepPc = new MessageBoxOption("Keep this PC's saves, then play");
                    var play = new MessageBoxOption("Play without syncing");
                    var cancel = new MessageBoxOption("Cancel", false, true);
                    MessageBoxOption choice = null;
                    OnUi(() => choice = PlayniteApi.Dialogs.ShowMessage(
                        game.Name + " saves changed both on this PC and in the cloud" + FromWhere(st.Server) +
                        " since the last sync.\n\nWhich saves do you want to play with? The other copy stays " +
                        "recoverable (cloud version history or a local backup).",
                        "SaveSync", MessageBoxImage.Warning, new List<MessageBoxOption> { useCloud, keepPc, play, cancel }));
                    if (choice == useCloud || choice == keepPc)
                    {
                        if (SyncAndReport(game.Name, id, choice == useCloud ? "pull" : "push") == false)
                        {
                            args.CancelStartup = !AskPlayAnyway(game.Name);
                        }
                    }
                    else if (choice != play)
                    {
                        args.CancelStartup = true;
                    }
                }
            }
            catch (Exception e)
            {
                logger.Error(e, "SaveSync: pre-launch check failed");   // never stop a game over our bug
            }
        }

        private bool AskPlayAnyway(string name)
        {
            var result = MessageBoxResult.No;
            OnUi(() => result = PlayniteApi.Dialogs.ShowMessage(
                "Syncing " + name + " didn't finish (see the notification). Play anyway?",
                "SaveSync", MessageBoxButton.YesNo, MessageBoxImage.Warning));
            return result == MessageBoxResult.Yes;
        }

        // ------------------------------------------------------------------
        // Syncing
        // ------------------------------------------------------------------

        /// <summary>Runs sync/push/pull for one game and tells the user what happened.
        /// Returns true when the saves on this PC are in a known-good state, false on failure,
        /// and null when the user skipped it with Cancel.</summary>
        private bool? SyncAndReport(string name, string id, string mode)
        {
            CliResult r = null;
            var verb = mode == "pull" ? "Downloading" : mode == "push" ? "Uploading" : "Syncing";
            OnUi(() => r = RunWithProgress(verb + " " + name + " saves…  (Cancel to skip)", 300, true, mode, id));
            if (r != null && r.Skipped)
            {
                Notify(id, name + ": sync skipped. Sync later from the game's right-click menu → SaveSync, " +
                           "or from the SaveSync tray icon.", false);
                return null;
            }
            if (r == null || r.Results == null || r.Results.Count == 0)
            {
                Notify(id, name + ": " + (r == null ? "sync failed" : r.Error), true);
                return false;
            }
            var res = r.Results[0];
            switch (res.Action)
            {
                case "upload":
                case "download":
                case "in_sync":
                case "nothing":
                    Notify(id, name + ": " + res.Message, false);
                    return true;
                case "conflict":
                    return ResolveConflict(name, id, res);
                default:
                    Notify(id, name + ": " + res.Message, true);
                    return false;
            }
        }

        private bool? ResolveConflict(string name, string id, CliSyncResult res)
        {
            var keepPc = new MessageBoxOption("Keep this PC's saves (upload)", true, false);
            var useCloud = new MessageBoxOption("Use cloud saves (download)");
            var later = new MessageBoxOption("Decide later", false, true);
            MessageBoxOption choice = null;
            OnUi(() => choice = PlayniteApi.Dialogs.ShowMessage(
                name + ": your saves changed on this PC and in the cloud" + FromWhere(res.Server) +
                " since the last sync.\n\nWhich saves do you want to keep? The other copy stays recoverable " +
                "(cloud version history, or a local backup made before any download).",
                "SaveSync: choose saves", MessageBoxImage.Warning, new List<MessageBoxOption> { keepPc, useCloud, later }));
            if (choice == keepPc)
            {
                return SyncAndReport(name, id, "push");
            }
            if (choice == useCloud)
            {
                return SyncAndReport(name, id, "pull");
            }
            Notify(id, name + ": conflict not resolved yet. Sync again when you've decided.", true);
            return false;
        }

        private void SyncAll()
        {
            CliResult r = null;
            OnUi(() => r = RunWithProgress("Syncing all SaveSync games…  (Cancel to skip)", 900, true, "sync"));
            if (r != null && r.Skipped)
            {
                Notify("all", "Sync all skipped.", false);
                return;
            }
            if (r == null || r.Results == null)
            {
                Notify("all", "Sync failed: " + (r == null ? "unknown error" : r.Error), true);
                return;
            }
            var up = r.Results.Count(x => x.Action == "upload");
            var down = r.Results.Count(x => x.Action == "download");
            var errors = r.Results.Where(x => x.Action == "error").ToList();
            foreach (var conflict in r.Results.Where(x => x.Action == "conflict"))
            {
                ResolveConflict(conflict.Name, conflict.Id, conflict);
            }
            foreach (var e in errors)
            {
                Notify(e.Id, e.Name + ": " + e.Message, true);
            }
            Notify("all", "Sync complete: " + up + " uploaded, " + down + " downloaded.", false);
        }

        /// <summary>Runs the CLI behind Playnite's progress dialog. With cancelable=true the dialog
        /// has a Cancel button that stops the CLI and returns a result with Skipped=true.</summary>
        private CliResult RunWithProgress(string text, int timeoutSeconds, bool cancelable, params string[] args)
        {
            CliResult result = null;
            PlayniteApi.Dialogs.ActivateGlobalProgress(a =>
            {
                result = Cli.Run(args, timeoutSeconds, null, a.CancelToken);
            }, new GlobalProgressOptions(text, cancelable) { IsIndeterminate = true });
            if (result != null && !result.Ok && result.Results == null && result.Games == null)
            {
                logger.Warn("SaveSync: " + result.Error);
            }
            return result;
        }

        // ------------------------------------------------------------------
        // Matching Playnite games to SaveSync games
        // ------------------------------------------------------------------

        private List<CliGame> GetSaveSyncGames()
        {
            if (gameListCache != null && (DateTime.UtcNow - gameListTime).TotalSeconds < 60)
            {
                return gameListCache;
            }
            var r = Cli.Run(new[] { "list" }, 30);   // local only, no network
            if (!r.Ok || r.Games == null)
            {
                logger.Warn("SaveSync: couldn't list games: " + r.Error);
                return null;
            }
            gameListCache = r.Games;
            gameListTime = DateTime.UtcNow;
            return gameListCache;
        }

        private string ResolveSaveSyncId(Game game, bool allowPrompt)
        {
            var key = game.Id.ToString();
            if (S.Ignored.Contains(key))
            {
                return null;
            }
            var games = GetSaveSyncGames();
            if (games == null)
            {
                if (allowPrompt)
                {
                    Notify("cli", "SaveSync isn't set up for Playnite yet: couldn't run savesync-cli.exe. " +
                                  "Check the SaveSync extension settings.", true);
                }
                return null;
            }

            string linked;
            if (S.Links.TryGetValue(key, out linked))
            {
                if (games.Any(g => g.Id == linked))
                {
                    return linked;
                }
                S.Links.Remove(key);   // the SaveSync game was removed; forget the stale link
                SettingsVm.Save();
            }

            var wantName = GameMatching.Normalize(game.Name);
            var wantId = GameMatching.GameIdFor(game.Name);
            var match = games.FirstOrDefault(g => GameMatching.Normalize(g.Name) == wantName || g.Id == wantId);
            if (match != null)
            {
                S.Links[key] = match.Id;
                SettingsVm.Save();
                return match.Id;
            }

            if (!allowPrompt || !S.OfferToLinkUnmatched || game.PluginId == SteamLibraryId || games.Count == 0)
            {
                return null;
            }
            return AskToLink(game, games);
        }

        private string AskToLink(Game game, List<CliGame> games)
        {
            var choose = new MessageBoxOption("Choose its SaveSync game…", true, false);
            var notSynced = new MessageBoxOption("Don't sync this game");
            var later = new MessageBoxOption("Ask me later", false, true);
            var choice = PlayniteApi.Dialogs.ShowMessage(
                "SaveSync doesn't know which of its games \"" + game.Name + "\" is.\n\n" +
                "Link it to a SaveSync game so its saves can be synced when you finish playing?",
                "SaveSync", MessageBoxImage.Question, new List<MessageBoxOption> { choose, notSynced, later });
            if (choice == notSynced)
            {
                AddIgnored(game);
                return null;
            }
            if (choice != choose)
            {
                return null;
            }
            return PickAndLink(game, games);
        }

        private string PickAndLink(Game game, List<CliGame> games)
        {
            var items = games.OrderBy(g => g.Name)
                             .Select(g => new GenericItemOption(g.Name, g.Id)).ToList();
            var picked = PlayniteApi.Dialogs.ChooseItemWithSearch(
                items,
                q => string.IsNullOrWhiteSpace(q)
                    ? items
                    : items.Where(i => i.Name.IndexOf(q, StringComparison.OrdinalIgnoreCase) >= 0 ||
                                       i.Description.IndexOf(q, StringComparison.OrdinalIgnoreCase) >= 0).ToList(),
                game.Name,
                "Which SaveSync game is " + game.Name + "?");
            if (picked == null)
            {
                return null;
            }
            var key = game.Id.ToString();
            S.Links[key] = picked.Description;
            S.Ignored.Remove(key);
            SettingsVm.Save();
            return picked.Description;
        }

        private void AddIgnored(Game game)
        {
            var key = game.Id.ToString();
            if (!S.Ignored.Contains(key))
            {
                S.Ignored.Add(key);
            }
            SettingsVm.Save();
        }

        // ------------------------------------------------------------------
        // Menus
        // ------------------------------------------------------------------

        public override IEnumerable<GameMenuItem> GetGameMenuItems(GetGameMenuItemsArgs args)
        {
            if (args.Games == null || args.Games.Count != 1)
            {
                yield break;
            }
            var game = args.Games[0];
            var key = game.Id.ToString();
            yield return new GameMenuItem
            {
                MenuSection = "SaveSync",
                Description = "Sync saves now",
                Action = a =>
                {
                    var id = ResolveSaveSyncId(game, allowPrompt: true);
                    if (id != null) SyncAndReport(game.Name, id, "sync");
                }
            };
            yield return new GameMenuItem
            {
                MenuSection = "SaveSync",
                Description = S.Links.ContainsKey(key) ? "Change linked SaveSync game…" : "Link to a SaveSync game…",
                Action = a =>
                {
                    var games = GetSaveSyncGames();
                    if (games == null || games.Count == 0)
                    {
                        PlayniteApi.Dialogs.ShowErrorMessage(
                            "No SaveSync games found. Add the game in the SaveSync app first, then link it here.", "SaveSync");
                        return;
                    }
                    PickAndLink(game, games);
                }
            };
            if (S.Links.ContainsKey(key))
            {
                yield return new GameMenuItem
                {
                    MenuSection = "SaveSync",
                    Description = "Unlink from SaveSync",
                    Action = a =>
                    {
                        S.Links.Remove(key);
                        AddIgnored(game);   // otherwise name matching would immediately relink it
                    }
                };
            }
            if (S.Ignored.Contains(key))
            {
                yield return new GameMenuItem
                {
                    MenuSection = "SaveSync",
                    Description = "Start asking about this game again",
                    Action = a =>
                    {
                        S.Ignored.Remove(key);
                        SettingsVm.Save();
                    }
                };
            }
        }

        public override IEnumerable<MainMenuItem> GetMainMenuItems(GetMainMenuItemsArgs args)
        {
            yield return new MainMenuItem
            {
                MenuSection = "@SaveSync",
                Description = "Sync all games now",
                Action = a => SyncAll()
            };
        }

        // ------------------------------------------------------------------
        // Helpers
        // ------------------------------------------------------------------

        private void OnUi(Action action)
        {
            var dispatcher = PlayniteApi.MainView.UIDispatcher;
            if (dispatcher == null || dispatcher.CheckAccess())
            {
                action();
            }
            else
            {
                dispatcher.Invoke(action);
            }
        }

        private void Notify(string id, string text, bool error)
        {
            PlayniteApi.Notifications.Add(new NotificationMessage(
                "savesync-" + id + "-" + DateTime.UtcNow.Ticks, "SaveSync · " + text,
                error ? NotificationType.Error : NotificationType.Info));
        }

        private static string FromWhere(CliServer server)
        {
            if (server == null) return "";
            var when = DateTimeOffset.FromUnixTimeSeconds((long)server.CreatedAt).LocalDateTime;
            return " (v" + server.Version + " from " + server.Device + ", " + when.ToString("g") + ")";
        }
    }
}
