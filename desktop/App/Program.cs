using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Styling;
using Avalonia.Themes.Fluent;

namespace MatrixHub.Client;

internal sealed class Program : Application
{
    [STAThread]
    public static int Main(string[] args)
    {
        using var instance = new Mutex(true, "MatrixHub.Desktop.Control.v1", out var first);
        if (!first) return 0;
        return AppBuilder.Configure<Program>().UsePlatformDetect().StartWithClassicDesktopLifetime(args);
    }

    public override void Initialize()
    {
        RequestedThemeVariant = ThemeVariant.Dark;
        Styles.Add(new FluentTheme());
    }

    public override void OnFrameworkInitializationCompleted()
    {
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
        {
            Name = "Matrix Hub";
            var window = new Dashboard(new ControlStore(), endpoint => new Hub(endpoint));
            desktop.MainWindow = window;
            var show = new NativeMenuItem("Show Matrix Hub");
            var stop = new NativeMenuItem("Stop requested scene") { IsEnabled = false };
            var menu = new NativeMenu();
            menu.Items.Add(show);
            menu.Items.Add(stop);
            var icons = Enum.GetValues<Indicator>().ToDictionary(state => state, Brand.Icon);
            var tray = new TrayIcon { Icon = window.Icon, Menu = menu, ToolTipText = "Matrix Hub", IsVisible = true };
            void Reveal()
            {
                window.Show();
                window.WindowState = WindowState.Normal;
                window.Activate();
            }
            tray.Clicked += (_, _) => Reveal();
            show.Click += (_, _) => Reveal();
            stop.Click += async (_, _) => { Reveal(); await window.Stop(); };
            window.StatusChanged += (text, canStop, state) =>
            {
                if (tray.Icon != icons[state]) tray.Icon = icons[state];
                tray.ToolTipText = "Matrix Hub · " + text;
                stop.IsEnabled = canStop;
            };
            TrayIcon.SetIcons(this, new TrayIcons { tray });
            desktop.Exit += (_, _) => tray.Dispose();
        }
        base.OnFrameworkInitializationCompleted();
    }
}
