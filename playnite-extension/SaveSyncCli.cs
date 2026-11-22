using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Text;
using System.Threading;
using Playnite.SDK;

namespace SaveSyncPlaynite
{
    // Shapes of `savesync-cli --json ...` output. Parsed with the framework's own
    // DataContractJsonSerializer (keys mapped explicitly; unknown keys ignored), so the
    // bridge doesn't depend on Playnite's serializer being initialised.
    [DataContract]
    public class CliServer
    {
        [DataMember(Name = "version")] public int Version { get; set; }
        [DataMember(Name = "device")] public string Device { get; set; }
        [DataMember(Name = "created_at")] public double CreatedAt { get; set; }
    }

    [DataContract]
    public class CliGame
    {
        [DataMember(Name = "id")] public string Id { get; set; }
        [DataMember(Name = "name")] public string Name { get; set; }
        [DataMember(Name = "action")] public string Action { get; set; }
        [DataMember(Name = "label")] public string Label { get; set; }
        [DataMember(Name = "server")] public CliServer Server { get; set; }
    }

    [DataContract]
    public class CliSyncResult
    {
        [DataMember(Name = "id")] public string Id { get; set; }
        [DataMember(Name = "name")] public string Name { get; set; }
        [DataMember(Name = "action")] public string Action { get; set; }
        [DataMember(Name = "message")] public string Message { get; set; }
        [DataMember(Name = "version")] public int? Version { get; set; }
        [DataMember(Name = "server")] public CliServer Server { get; set; }
    }

    [DataContract]
    public class CliResult
    {
        [DataMember(Name = "ok")] public bool Ok { get; set; }
        [DataMember(Name = "error")] public string Error { get; set; }
        [DataMember(Name = "results")] public List<CliSyncResult> Results { get; set; }
        [DataMember(Name = "games")] public List<CliGame> Games { get; set; }

        /// <summary>True when the user pressed Cancel ("skip") in the progress dialog.</summary>
        public bool Skipped { get; set; }

        public static CliResult Fail(string error)
        {
            return new CliResult { Ok = false, Error = error };
        }

        public static CliResult Skip()
        {
            return new CliResult { Ok = false, Skipped = true, Error = "Skipped" };
        }

        public static CliResult Parse(string json)
        {
            try
            {
                var serializer = new DataContractJsonSerializer(typeof(CliResult));
                using (var ms = new MemoryStream(Encoding.UTF8.GetBytes(json)))
                {
                    return serializer.ReadObject(ms) as CliResult;
                }
            }
            catch (Exception)
            {
                return null;   // not JSON, or not our shape
            }
        }
    }

    /// <summary>Runs savesync-cli.exe. The CLI does all the real work (and holds the
    /// same sync lock as the tray app), so the extension stays a thin UI layer.</summary>
    public class SaveSyncCli
    {
        private static readonly ILogger logger = LogManager.GetLogger();
        private readonly Func<SaveSyncSettings> settings;

        public SaveSyncCli(Func<SaveSyncSettings> settings)
        {
            this.settings = settings;
        }

        public static IEnumerable<string> DefaultLocations()
        {
            var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            var pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
            var pf86 = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
            yield return Path.Combine(local, "Programs", "SaveSync", "savesync-cli.exe");
            yield return Path.Combine(local, "SaveSync", "savesync-cli.exe");
            if (!string.IsNullOrEmpty(pf)) yield return Path.Combine(pf, "SaveSync", "savesync-cli.exe");
            if (!string.IsNullOrEmpty(pf86)) yield return Path.Combine(pf86, "SaveSync", "savesync-cli.exe");
        }

        public string Resolve(string overridePath = null)
        {
            var configured = (overridePath ?? settings().CliPath ?? "").Trim().Trim('"');
            if (configured.Length > 0)
            {
                var expanded = Environment.ExpandEnvironmentVariables(configured);
                return File.Exists(expanded) ? expanded : null;
            }
            return DefaultLocations().FirstOrDefault(File.Exists);
        }

        public CliResult Run(IEnumerable<string> args, int timeoutSeconds, string overridePath = null,
                             CancellationToken cancel = default(CancellationToken))
        {
            var exe = Resolve(overridePath);
            if (exe == null)
            {
                return CliResult.Fail(
                    "Couldn't find savesync-cli.exe. Install SaveSync for Windows, or set its location in " +
                    "Playnite: Add-ons → Extension settings → Generic → SaveSync.");
            }

            var argLine = "--json " + string.Join(" ", args.Select(Quote));
            var psi = new ProcessStartInfo(exe, argLine)
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
                WorkingDirectory = Path.GetDirectoryName(exe)
            };

            try
            {
                using (var p = Process.Start(psi))
                {
                    var stdout = p.StandardOutput.ReadToEndAsync();
                    var stderr = p.StandardError.ReadToEndAsync();
                    var deadline = DateTime.UtcNow.AddSeconds(timeoutSeconds);
                    while (!p.WaitForExit(200))
                    {
                        if (cancel.IsCancellationRequested)
                        {
                            KillTree(p);
                            return CliResult.Skip();
                        }
                        if (DateTime.UtcNow > deadline)
                        {
                            KillTree(p);
                            return CliResult.Fail("SaveSync took too long to respond (not on your home network or VPN?)");
                        }
                    }
                    var output = (stdout.Result ?? "").Trim();
                    var result = output.Length > 0 ? CliResult.Parse(output) : null;
                    if (result != null)
                    {
                        return result;
                    }
                    logger.Error("SaveSync CLI returned unexpected output: " + output + " / " + stderr.Result);
                    var detail = (output.Length > 0 ? output : stderr.Result ?? "").Trim();
                    if (detail.Length > 300) detail = detail.Substring(0, 300) + "…";
                    return CliResult.Fail("SaveSync returned an unexpected response: " + detail);
                }
            }
            catch (Exception e)
            {
                logger.Error(e, "Failed to run SaveSync CLI");
                return CliResult.Fail("Couldn't run savesync-cli.exe: " + e.Message);
            }
        }

        /// <summary>savesync-cli.exe is a PyInstaller one-file program: a small launcher that
        /// starts the real process as a child. Killing only the launcher would leave the child
        /// running, so end the whole tree.</summary>
        private static void KillTree(Process p)
        {
            try
            {
                if (Environment.OSVersion.Platform == PlatformID.Win32NT)
                {
                    using (var tk = Process.Start(new ProcessStartInfo("taskkill", "/PID " + p.Id + " /T /F")
                    {
                        UseShellExecute = false,
                        CreateNoWindow = true
                    }))
                    {
                        tk.WaitForExit(5000);
                    }
                }
                if (!p.HasExited) p.Kill();
            }
            catch (Exception) { }
        }

        private static string Quote(string a)
        {
            // Arguments are only fixed words and game ids ([a-z0-9._-]); quotes can't occur, drop any anyway.
            return "\"" + (a ?? "").Replace("\"", "") + "\"";
        }
    }
}
