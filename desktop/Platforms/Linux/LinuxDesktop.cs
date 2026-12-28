using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;

namespace MatrixHub.Platforms;

/// Local observations only. These checks never commission a cable or grant permission.
public static partial class LinuxDesktop
{
    private enum Session { Unknown, Wayland, X11 }

    private static Session Detect(string? type, string? wayland, string? display)
    {
        if (type == "wayland" || !string.IsNullOrEmpty(wayland)) return Session.Wayland;
        return type == "x11" && Regex.IsMatch(display ?? "", @"\A:[0-9]{1,5}(?:\.0)?\z")
            ? Session.X11 : Session.Unknown;
    }

    private static Session Current => OperatingSystem.IsLinux()
        ? Detect(Environment.GetEnvironmentVariable("XDG_SESSION_TYPE"),
            Environment.GetEnvironmentVariable("WAYLAND_DISPLAY"), Environment.GetEnvironmentVariable("DISPLAY"))
        : Session.Unknown;

    // Safe for startup. Do not start services, query a display or request capture here.
    public static string Describe() => Current switch
    {
        Session.Wayland => "Wayland · Control only. Compositor output control is unverified.",
        Session.X11 => "X11 · Control only. HDMI isolation and recovery are unverified.",
        _ => "Control only. No supported local Linux display session detected."
    };

    /// Optional, bounded inventory. Do not expose connector identifiers, EDID or process output.
    public static async Task<string> ProbeAsync(CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var session = Current;
        if (session == Session.Unknown) return Describe();

        var summary = Describe();
        if (session == Session.X11)
        {
            try
            {
                var screen = RandrSnapshot.Parse(await QueryAsync(cancellationToken).ConfigureAwait(false));
                var hdmi = screen.Outputs.Where(o => o.Connected && o.Hdmi).ToArray();
                summary += $" Connected HDMI outputs {hdmi.Length}, active {hdmi.Count(o => o.Active != null)}.";
            }
            catch (Exception ex) when (ProbeFailure(ex, cancellationToken))
            {
                summary += " XRandR inventory unavailable.";
            }
        }

        try
        {
            // Only ask an already running ScreenCast portal for its source-type bitmask.
            // Start, SelectSources and PipeWire access require separate local user action.
            var reply = await RunAsync("/usr/bin/busctl",
                ["--user", "--no-pager", "--auto-start=no", "--allow-interactive-authorization=no",
                 "call", "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                 "org.freedesktop.DBus.Properties", "Get", "ss",
                 "org.freedesktop.portal.ScreenCast", "AvailableSourceTypes"],
                cancellationToken).ConfigureAwait(false);
            summary += WindowPicker(reply) switch
            {
                true => " Window picker advertised. Capture permission unverified.",
                false => " Window selection unavailable.",
                null => " Window picker status unknown."
            };
        }
        catch (Exception ex) when (ProbeFailure(ex, cancellationToken))
        {
            summary += " Window picker status unknown.";
        }
        cancellationToken.ThrowIfCancellationRequested();
        return session == Current ? summary : Describe();
    }

    private static bool ProbeFailure(Exception ex, CancellationToken token) =>
        !token.IsCancellationRequested && ex is IOException or InvalidDataException or Win32Exception
            or InvalidOperationException or OperationCanceledException or UnauthorizedAccessException;

    private static bool? WindowPicker(string reply) =>
        reply.Trim().Split(' ') is ["v", "u", var bits] &&
        uint.TryParse(bits, NumberStyles.None, CultureInfo.InvariantCulture, out var flags)
            ? (flags & 2) != 0 : null;

    private static Task<string> QueryAsync(CancellationToken token) =>
        RunAsync("/usr/bin/xrandr", ["--current", "--verbose"], token);

#if LINUX_DISPLAY_BENCH
    // Deliberately absent in shipped builds. A supervised bench must still supply
    // exact local authorization, audio checks and independent downstream isolation.
    internal static RandrAdapter CreateBenchAdapter()
    {
        var display = Environment.GetEnvironmentVariable("DISPLAY");
        void RequireLocal()
        {
            if (Current != Session.X11 || display != Environment.GetEnvironmentVariable("DISPLAY"))
                throw new InvalidOperationException("Local X11 session changed.");
        }

        RequireLocal();
        return new RandrAdapter(
            token => { RequireLocal(); return QueryAsync(token); },
            async (arguments, token) =>
            {
                RequireLocal();
                await RunAsync("/usr/bin/xrandr", arguments, token).ConfigureAwait(false);
            });
    }
#endif

    private static async Task<string> RunAsync(string program, IReadOnlyList<string> arguments,
        CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeout.CancelAfter(TimeSpan.FromSeconds(3));
        using var process = new Process
        {
            StartInfo = new ProcessStartInfo(program)
            {
                UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true
            }
        };
        process.StartInfo.Environment["LC_ALL"] = "C";
        foreach (var argument in arguments) process.StartInfo.ArgumentList.Add(argument);
        if (!process.Start()) throw new IOException("Linux desktop utility unavailable.");
        using var stop = timeout.Token.Register(() =>
        {
            try { if (!process.HasExited) process.Kill(); }
            catch (Exception ex) when (ex is InvalidOperationException or Win32Exception) { }
        });

        async Task<string> ReadAsync(StreamReader reader)
        {
            var buffer = new char[4096];
            var result = new StringBuilder();
            while (true)
            {
                int n = await reader.ReadAsync(buffer.AsMemory(), timeout.Token).ConfigureAwait(false);
                if (n == 0) return result.ToString();
                if (result.Length + n > 512 * 1024)
                {
                    timeout.Cancel();
                    throw new InvalidDataException("Desktop response too large.");
                }
                result.Append(buffer, 0, n);
            }
        }

        var output = ReadAsync(process.StandardOutput);
        var errors = ReadAsync(process.StandardError);
        await Task.WhenAll(output, errors, process.WaitForExitAsync(timeout.Token)).ConfigureAwait(false);
        timeout.Token.ThrowIfCancellationRequested();
        if (process.ExitCode != 0 || errors.Result.Length != 0)
            throw new IOException("Linux desktop utility failed.");
        return output.Result;
    }
}
