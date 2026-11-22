using System;
using System.Collections.Generic;
using System.IO;
using Playnite.SDK;
using Playnite.SDK.Data;

namespace SaveSyncPlaynite
{
    public enum CloseAction
    {
        Ask = 0,
        SyncAutomatically = 1,
        DoNothing = 2
    }

    /// <summary>Persisted settings (Playnite stores these as JSON in the extension's data folder).</summary>
    public class SaveSyncSettings
    {
        /// <summary>Path to savesync-cli.exe; empty = look in the usual install folders.</summary>
        public string CliPath { get; set; } = "";

        public CloseAction OnGameClosed { get; set; } = CloseAction.Ask;

        /// <summary>Before a game starts, offer to download newer cloud saves.</summary>
        public bool CheckBeforeLaunch { get; set; } = true;

        /// <summary>When a game SaveSync doesn't recognise closes, offer to link it once.</summary>
        public bool OfferToLinkUnmatched { get; set; } = true;

        /// <summary>Playnite game id -> SaveSync game id.</summary>
        public Dictionary<string, string> Links { get; set; } = new Dictionary<string, string>();

        /// <summary>Playnite game ids the user said never to ask about.</summary>
        public List<string> Ignored { get; set; } = new List<string>();
    }

    public class SaveSyncSettingsViewModel : ISettings
    {
        private readonly SaveSyncPlugin plugin;
        private SaveSyncSettings beforeEdit;

        public SaveSyncSettings Settings { get; private set; }

        public SaveSyncSettingsViewModel(SaveSyncPlugin plugin)
        {
            this.plugin = plugin;
            Settings = plugin.LoadPluginSettings<SaveSyncSettings>() ?? new SaveSyncSettings();
            if (Settings.Links == null) Settings.Links = new Dictionary<string, string>();
            if (Settings.Ignored == null) Settings.Ignored = new List<string>();
        }

        public void Save()
        {
            plugin.SavePluginSettings(Settings);
        }

        public void BeginEdit()
        {
            beforeEdit = Serialization.FromJson<SaveSyncSettings>(Serialization.ToJson(Settings));
        }

        public void CancelEdit()
        {
            if (beforeEdit != null)
            {
                // copy back field by field so anything holding Settings sees the restored values
                Settings.CliPath = beforeEdit.CliPath;
                Settings.OnGameClosed = beforeEdit.OnGameClosed;
                Settings.CheckBeforeLaunch = beforeEdit.CheckBeforeLaunch;
                Settings.OfferToLinkUnmatched = beforeEdit.OfferToLinkUnmatched;
                Settings.Links = beforeEdit.Links ?? new Dictionary<string, string>();
                Settings.Ignored = beforeEdit.Ignored ?? new List<string>();
            }
        }

        public void EndEdit()
        {
            Save();
        }

        public bool VerifySettings(out List<string> errors)
        {
            errors = new List<string>();
            var path = (Settings.CliPath ?? "").Trim();
            if (path.Length > 0 && !File.Exists(Environment.ExpandEnvironmentVariables(path)))
            {
                errors.Add("savesync-cli.exe was not found at: " + path);
            }
            return errors.Count == 0;
        }
    }
}
