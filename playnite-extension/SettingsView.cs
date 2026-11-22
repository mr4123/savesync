using System.Windows;
using System.Windows.Controls;

namespace SaveSyncPlaynite
{
    /// <summary>Extension settings page, built in code (no XAML) so it compiles anywhere.
    /// Plain WPF controls pick up the active Playnite theme automatically.</summary>
    public class SettingsView : UserControl
    {
        public SettingsView(SaveSyncPlugin plugin, SaveSyncSettingsViewModel vm)
        {
            var panel = new StackPanel { Margin = new Thickness(20) };

            panel.Children.Add(Heading("SaveSync command-line tool", first: true));
            var pathRow = new DockPanel { LastChildFill = true };
            var browse = new Button { Content = "Browse…", Margin = new Thickness(8, 0, 0, 0), Padding = new Thickness(10, 3, 10, 3) };
            var test = new Button { Content = "Test", Margin = new Thickness(8, 0, 0, 0), Padding = new Thickness(10, 3, 10, 3) };
            DockPanel.SetDock(test, Dock.Right);
            DockPanel.SetDock(browse, Dock.Right);
            var path = new TextBox { Text = vm.Settings.CliPath ?? "", VerticalContentAlignment = VerticalAlignment.Center };
            pathRow.Children.Add(test);
            pathRow.Children.Add(browse);
            pathRow.Children.Add(path);
            panel.Children.Add(pathRow);
            panel.Children.Add(Hint("Leave empty to use the standard install location (%LOCALAPPDATA%\\Programs\\SaveSync). " +
                                    "This uses the same settings and server as the SaveSync tray app."));
            var testResult = Hint("");
            panel.Children.Add(testResult);

            path.TextChanged += (s, e) => vm.Settings.CliPath = path.Text;
            browse.Click += (s, e) =>
            {
                var file = plugin.PlayniteApi.Dialogs.SelectFile("savesync-cli.exe|savesync-cli.exe|Programs (*.exe)|*.exe");
                if (!string.IsNullOrEmpty(file)) path.Text = file;
            };
            test.Click += (s, e) =>
            {
                var r = plugin.Cli.Run(new[] { "list" }, 30, path.Text);
                testResult.Text = r.Ok
                    ? "Working. " + (r.Games == null ? 0 : r.Games.Count) + " game(s) set up in SaveSync."
                    : "Problem: " + r.Error;
            };

            panel.Children.Add(Heading("When a game closes"));
            var closeChoice = new ComboBox { Width = 320, HorizontalAlignment = HorizontalAlignment.Left };
            closeChoice.Items.Add("Ask whether to sync its saves");
            closeChoice.Items.Add("Sync automatically");
            closeChoice.Items.Add("Do nothing");
            closeChoice.SelectedIndex = (int)vm.Settings.OnGameClosed;
            closeChoice.SelectionChanged += (s, e) => vm.Settings.OnGameClosed = (CloseAction)closeChoice.SelectedIndex;
            panel.Children.Add(closeChoice);
            panel.Children.Add(Hint("Conflicts (saves changed both here and in the cloud) always ask which copy to keep."));

            panel.Children.Add(Heading("Before a game starts"));
            var checkLaunch = new CheckBox
            {
                Content = "Check for newer cloud saves and offer to download them",
                IsChecked = vm.Settings.CheckBeforeLaunch
            };
            checkLaunch.Checked += (s, e) => vm.Settings.CheckBeforeLaunch = true;
            checkLaunch.Unchecked += (s, e) => vm.Settings.CheckBeforeLaunch = false;
            panel.Children.Add(checkLaunch);
            panel.Children.Add(Hint("If the server can't be reached, the game just starts."));

            panel.Children.Add(Heading("Matching Playnite games to SaveSync games"));
            panel.Children.Add(Hint("Games are matched by name automatically. You can also right-click a game → SaveSync → " +
                                    "Link to a SaveSync game."));
            var offerLink = new CheckBox
            {
                Content = "When an unrecognised game closes, offer to link it (once per game)",
                IsChecked = vm.Settings.OfferToLinkUnmatched,
                Margin = new Thickness(0, 6, 0, 0)
            };
            offerLink.Checked += (s, e) => vm.Settings.OfferToLinkUnmatched = true;
            offerLink.Unchecked += (s, e) => vm.Settings.OfferToLinkUnmatched = false;
            panel.Children.Add(offerLink);

            var counts = Hint("");
            System.Action refreshCounts = () => counts.Text =
                vm.Settings.Links.Count + " linked game(s), " + vm.Settings.Ignored.Count + " game(s) set to never ask.";
            refreshCounts();
            panel.Children.Add(counts);
            var reset = new Button
            {
                Content = "Forget all links and \"never ask\" choices",
                HorizontalAlignment = HorizontalAlignment.Left,
                Padding = new Thickness(10, 3, 10, 3),
                Margin = new Thickness(0, 6, 0, 0)
            };
            reset.Click += (s, e) =>
            {
                vm.Settings.Links.Clear();
                vm.Settings.Ignored.Clear();
                refreshCounts();
            };
            panel.Children.Add(reset);

            Content = new ScrollViewer { Content = panel, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
        }

        private static TextBlock Heading(string text, bool first = false)
        {
            return new TextBlock
            {
                Text = text,
                FontWeight = FontWeights.SemiBold,
                FontSize = 15,
                Margin = new Thickness(0, first ? 0 : 18, 0, 6)
            };
        }

        private static TextBlock Hint(string text)
        {
            return new TextBlock
            {
                Text = text,
                Opacity = 0.7,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 4, 0, 0)
            };
        }
    }
}
