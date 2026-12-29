namespace MatrixHub.Platforms;

public static partial class MacDesktop
{
    // Pure checks run on every OS, including headless CI.
    public static void SelfTest()
    {
        var external = new Display(new(12, 34, 87654321), false, false, true, false, false, new(3840, 2160, 59.94));
        var main = external with { Main = true, BuiltIn = true, Monitor = new(12, 34, 12345678) };
        var normal = Summarize([main, external], true);
        if (!normal.Contains("3840×2160 at 59.94 Hz", StringComparison.Ordinal) ||
            normal.Contains("87654321", StringComparison.Ordinal) ||
            !normal.StartsWith(Restriction, StringComparison.Ordinal) ||
            !Summarize([main, external, external], true).Contains("ambiguous", StringComparison.Ordinal) ||
            !Summarize([main, external with { Monitor = default }], false).Contains("ambiguous", StringComparison.Ordinal) ||
            !Summarize([main, external with { Timing = new(800, 600, 0) }], false).Contains("refresh unknown", StringComparison.Ordinal))
            throw new InvalidOperationException("macOS monitor diagnostics failed.");

        var excluded = Summarize([main, external with { Active = false, Mirrored = true },
            external with { Asleep = true }, external with { BuiltIn = true },
            external with { Mirrored = true }, external with { Main = true }], false);
        if (!excluded.Contains("No separate", StringComparison.Ordinal) ||
            !excluded.Contains("2 mirrored, 1 asleep", StringComparison.Ordinal) ||
            !excluded.Contains("not confirmed", StringComparison.Ordinal))
            throw new InvalidOperationException("macOS display exclusions failed.");
    }
}
