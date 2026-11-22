using System.Text;
using System.Text.RegularExpressions;

namespace SaveSyncPlaynite
{
    /// <summary>Name matching between Playnite and SaveSync. Kept free of Playnite/WPF types so it can be unit-tested.</summary>
    public static class GameMatching
    {
        /// <summary>Same algorithm as SaveSync's game_id_for(): "Hollow Knight: Silksong" -> "hollow-knight-silksong".</summary>
        public static string GameIdFor(string name)
        {
            name = name ?? "";
            string decomposed;
            try
            {
                decomposed = name.Normalize(NormalizationForm.FormKD);
            }
            catch (System.ArgumentException)   // invalid UTF-16 (lone surrogates)
            {
                decomposed = name;
            }
            var ascii = new StringBuilder();
            foreach (var ch in decomposed)
            {
                if (ch < 128) ascii.Append(char.ToLowerInvariant(ch));
            }
            var s = Regex.Replace(ascii.ToString(), "[^a-z0-9]+", "-").Trim('-');
            if (s.Length > 64) s = s.Substring(0, 64).Trim('-');
            if (s.Length == 0)
            {
                // e.g. a title with no Latin letters: "game-" + first 8 hex chars of SHA-1(UTF-8 name), as in Python
                using (var sha = System.Security.Cryptography.SHA1.Create())
                {
                    var hash = sha.ComputeHash(Encoding.UTF8.GetBytes(name));
                    var hex = new StringBuilder();
                    for (var i = 0; i < 4; i++) hex.Append(hash[i].ToString("x2"));
                    s = "game-" + hex;
                }
            }
            return s;
        }

        /// <summary>Lowercase letters and digits only, for loose name comparison.</summary>
        public static string Normalize(string name)
        {
            return Regex.Replace((name ?? "").ToLowerInvariant(), "[^a-z0-9]", "");
        }
    }
}
