using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Layout;
using Avalonia.Media;

namespace MatrixHub.Client;

internal sealed partial class Dashboard
{
    private static readonly IBrush Cyan = Brush.Parse("#50D9ED");
    private static readonly IBrush Muted = Brush.Parse("#B2C3D4");
    private static readonly IBrush Ink = Brush.Parse("#09131F");
    private static readonly IBrush Amber = Brush.Parse("#FFD493");
    private static readonly IBrush Good = Brush.Parse("#72E2B9");

    private static TextBlock Text(string value, double size = 14, IBrush? color = null, bool strong = false) =>
        new()
        {
            Text = value, Foreground = color ?? Brushes.White, FontSize = size,
            FontWeight = strong ? FontWeight.SemiBold : FontWeight.Normal,
            TextWrapping = TextWrapping.Wrap
        };

    private static Button ActionButton(string label, IBrush? accent = null) => new()
    {
        Content = label, CornerRadius = new(8), Padding = new(15, 10),
        Foreground = accent == null ? Brushes.White : Ink,
        Background = accent ?? Brush.Parse("#263D54"), FontWeight = FontWeight.SemiBold,
        Margin = new(0, 0, 8, 5)
    };

    private static Border Card(params Control[] items)
    {
        var stack = new StackPanel { Spacing = 11 };
        foreach (var item in items) stack.Children.Add(item);
        return new Border
        {
            Background = Brush.Parse("#132336"), BorderBrush = Brush.Parse("#294158"),
            BorderThickness = new(1), CornerRadius = new(14), Padding = new(20), Child = stack
        };
    }

    private static WrapPanel Row(params Control[] items)
    {
        var panel = new WrapPanel();
        foreach (var item in items) panel.Children.Add(item);
        return panel;
    }

    private readonly TextBlock contact = Text("Not paired", 14, Cyan, true);
    private readonly TextBlock identity = Text("", 14, Muted);
    private readonly TextBlock warning = Text("", 14, Amber, true);
    private readonly TextBlock activity = Text("", 20, Good, true);
    private readonly TextBlock details = Text("", 14, Muted);
    private readonly TextBlock eligibility = Text("", 14, Muted);
    private readonly TextBlock platform = Text("", 14, Muted);
    private readonly TextBlock verification = Text("", 15, Cyan);
    private readonly TextBox server = new() { PlaceholderText = "https://hub.example" };
    private readonly TextBox code = new() { PasswordChar = '●', PlaceholderText = "One-time control code" };
    private readonly ComboBox catalog = new() { HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly Button pair = ActionButton("Check pairing", Cyan);
    private readonly Button use = ActionButton("Confirm computer", Cyan);
    private readonly Button cancel = ActionButton("Cancel");
    private readonly Button restore = ActionButton("Use saved pairing");
    private readonly Button remember = ActionButton("Save pairing");
    private readonly Button forget = ActionButton("Forget saved pairing");
    private readonly Button leave = ActionButton("Disconnect");
    private readonly Button request = ActionButton("Invite senders", Cyan);
    private readonly Button stop = ActionButton("Stop scene", Amber);
    private readonly Button launch = ActionButton("Open at sign-in");
    private readonly Button inspect = ActionButton("Check display support");
    private readonly Button sender = ActionButton("Open Windows sender");
    private readonly Button exit = ActionButton("Close controller anyway");
    private readonly TextBlock exitNote = Text("Closing leaves this scene on the hub. To end it, use Stop and wait for confirmation.", 14, Amber);
    private readonly TextBlock sceneLabel = Text("Authorized scene", 14, null, true);
    private readonly TextBlock network = Text("Stop needs a connection. If it fails, stop locally at each sender.", 13, Amber);
    private Border enrollment = null!, review = null!, scene = null!;

    private void LayoutDashboard()
    {
        Title = "Matrix Hub Desktop";
        Width = 620;
        Height = 800;
        MinWidth = 370;
        MinHeight = 430;
        Background = Ink;
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        using var brand = typeof(Dashboard).Assembly.GetManifestResourceStream("MatrixHub.ico")!;
        Icon = new WindowIcon(brand);
        AutomationProperties.SetName(server, "Controller address");
        AutomationProperties.SetName(code, "One-time control code");
        AutomationProperties.SetName(catalog, "Authorized scenes");
        AutomationProperties.SetLiveSetting(warning, AutomationLiveSetting.Assertive);
        AutomationProperties.SetLiveSetting(activity, AutomationLiveSetting.Polite);
        enrollment = Card(Text("Pair this computer", 20, null, true),
            Text("In Computers on the hub, issue a control-only code for this device and choose its scenes.", 14, Muted),
            Text("Controller address"), server, Text("One-time code"), code, Row(pair, restore));
        review = Card(Text("Verify the installation", 20, null, true), verification,
            Text("Match the installation and computer with the hub before continuing. Your pairing stays in memory until you save it.", 14, Muted),
            Row(use, cancel));
        scene = Card(identity, activity, details, sceneLabel,
            catalog, eligibility, Row(request, stop), network, exitNote, exit, Row(remember, leave));
        var logo = Brand.Logo();
        Closed += (_, _) => logo.Dispose();
        var heading = new StackPanel
        {
            Orientation = Orientation.Horizontal, Spacing = 14,
            Children =
            {
                new Image { Source = logo, Width = 54, Height = 54 },
                new StackPanel
                {
                    Spacing = 1, Children = { Text("MATRIX HUB   /   DESKTOP", 13, Cyan, true),
                                              Text("Scene control", 28, null, true) }
                }
            }
        };
        Content = new ScrollViewer
        {
            Content = new StackPanel
            {
                Spacing = 14, Margin = new(22), MaxWidth = 820,
                Children =
                {
                    heading, contact, warning,
                    enrollment, review, scene,
                    Card(Text("Local HDMI   ·   Control only", 16, null, true), platform, Row(inspect, sender)),
                    Row(launch, forget),
                    Text("Sign-in opens this window. It never starts a scene. Disconnecting or forgetting here does not revoke access on the hub.", 13, Muted)
                }
            }
        };
    }
}
