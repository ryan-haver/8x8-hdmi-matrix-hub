using System.Runtime.Versioning;
using System.Text;
using System.Xml.Linq;
using Microsoft.Win32;

namespace MatrixHub.Client;

// User-level registration only. No shell, saved session, background sharing,
// auto-restart or immediate launch. Enabled reports the registration we own.
internal static class LoginLaunch
{
    private const string App = "MatrixHub.Desktop";
    private const string Label = "io.matrixhub.desktop";
    private const string Run = @"Software\Microsoft\Windows\CurrentVersion\Run";

    private static string? Executable()
    {
        var path = Environment.ProcessPath;
        var expected = OperatingSystem.IsWindows() ? App + ".exe" : App;
        if (path == null || !Path.IsPathFullyQualified(path) || path.Any(char.IsControl) ||
            !string.Equals(Path.GetFileName(path), expected, OperatingSystem.IsWindows()
                ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal))
            return null;
        // AppImage mounts disappear on exit. Never register a transient path.
        if (OperatingSystem.IsLinux() && !string.IsNullOrEmpty(Environment.GetEnvironmentVariable("APPIMAGE")))
            return null;
        return path;
    }

    public static bool Enabled()
    {
        if (Executable() is not { } executable) return false;
        if (OperatingSystem.IsWindows())
            return ReadRunValue() is string command && command == Quote(executable);
        var (path, entry) = Registration(executable);
        return ReadEntry(path) == entry;
    }

    public static void Set(bool enabled)
    {
        if (Executable() is not { } executable)
            throw new InvalidOperationException("Install Matrix Hub Desktop at a permanent location first.");
        if (OperatingSystem.IsWindows())
            SetWindows(executable, enabled);
        else
        {
            var (path, entry) = Registration(executable);
            var current = ReadEntry(path);
            if (current != null && current != entry) throw Conflict();
            if (enabled && current == null)
                Install(path, entry);
            else if (!enabled && current != null)
                File.Delete(path);
        }
        if (Enabled() != enabled)
            throw new IOException("Could not verify the sign-in registration.");
    }

    private static InvalidOperationException Conflict() =>
        new("Another sign-in entry already uses this name. Check your login settings.");

    private static string Quote(string executable) => "\"" + executable + "\"";

    [SupportedOSPlatform("windows")]
    private static object? ReadRunValue()
    {
        using var key = Registry.CurrentUser.OpenSubKey(Run);
        return key?.GetValue(App, null, RegistryValueOptions.DoNotExpandEnvironmentNames);
    }

    [SupportedOSPlatform("windows")]
    private static void SetWindows(string executable, bool enabled)
    {
        string command = Quote(executable);
        object? current = ReadRunValue();
        if (current != null && !command.Equals(current)) throw Conflict();
        if (enabled && current == null)
        {
            if (command.Length > 260) throw new InvalidOperationException("Install at a shorter path.");
            using var key = Registry.CurrentUser.CreateSubKey(Run);
            key.SetValue(App, command, RegistryValueKind.String);
        }
        else if (!enabled && current != null)
        {
            using var key = Registry.CurrentUser.OpenSubKey(Run, writable: true);
            key?.DeleteValue(App);
        }
    }

    private static (string Path, string Entry) Registration(string executable)
    {
        string home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        if (!Path.IsPathFullyQualified(home)) throw new IOException("No user home directory.");
        if (OperatingSystem.IsMacOS())
            return (Path.Combine(home, "Library", "LaunchAgents", Label + ".plist"), Plist(executable));
        if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException();
        var config = Environment.GetEnvironmentVariable("XDG_CONFIG_HOME");
        if (string.IsNullOrEmpty(config) || !Path.IsPathFullyQualified(config))
            config = Path.Combine(home, ".config");
        return (Path.Combine(config, "autostart", Label + ".desktop"), DesktopEntry(executable));
    }

    internal static string Plist(string executable) =>
        new XElement("plist", new XAttribute("version", "1.0"),
            new XElement("dict",
                new XElement("key", "Label"), new XElement("string", Label),
                new XElement("key", "ProgramArguments"), new XElement("array", new XElement("string", executable)),
                new XElement("key", "LimitLoadToSessionType"), new XElement("string", "Aqua"),
                new XElement("key", "RunAtLoad"), new XElement("true"))).ToString(SaveOptions.DisableFormatting) + "\n";

    internal static string DesktopEntry(string executable)
    {
        // Desktop Entry Exec has two layers of escaping. Reject field codes,
        // newlines and '=' instead of relying on implementation-specific expansion.
        if (!executable.StartsWith('/') || executable.Any(char.IsControl) ||
            executable.Contains('=') || executable.Contains('%'))
            throw new InvalidOperationException("Choose a simpler installation path for sign-in launch.");
        var escaped = executable.Replace("\\", "\\\\").Replace("\"", "\\\"")
            .Replace("$", "\\$").Replace("\u0060", "\\\u0060").Replace("\\", "\\\\");
        return "[Desktop Entry]\nType=Application\nName=Matrix Hub Desktop\nExec=" +
            Quote(escaped) + "\nTerminal=false\n";
    }

    private static string? ReadEntry(string path)
    {
        var file = new FileInfo(path);
        if (file.LinkTarget != null) throw Conflict();
        if (!file.Exists) return null;
        if (file.Length > 32768) throw Conflict();
        return File.ReadAllText(path);
    }

    private static void Install(string path, string entry)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        var staging = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        using var stream = new FileStream(staging, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        try
        {
            stream.Write(Encoding.UTF8.GetBytes(entry));
            stream.Close();
            File.Move(staging, path);
        }
        catch
        {
            stream.Close();
            File.Delete(staging);
            throw;
        }
    }
}
