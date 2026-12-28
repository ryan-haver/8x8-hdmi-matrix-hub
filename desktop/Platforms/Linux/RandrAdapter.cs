using System.Globalization;

namespace MatrixHub.Platforms;

internal enum RandrAction { Extend, Mirror, Disable }

internal sealed record RandrPort(string Name, string Id, string Edid)
{
    public override string ToString() => Name;
}

/// Session-local, single-use display plans. The caller must independently
/// commission the physical connector, isolate routes and recheck consent and
/// audio. Successful RandR readback alone never establishes HDMI readiness.
internal sealed class RandrAdapter(
    Func<CancellationToken, Task<string>> inspect,
    Func<IReadOnlyList<string>, CancellationToken, Task> write)
{
    private readonly Func<IReadOnlyList<string>, CancellationToken, Task> apply = write;
    private int busy;

    internal async Task<RandrSnapshot> InspectAsync(CancellationToken token) =>
        RandrSnapshot.Parse(await inspect(token).ConfigureAwait(false));

    internal sealed class Plan
    {
        private readonly RandrAdapter owner;
        private readonly RandrSnapshot before;
        private readonly int width;
        private readonly int height;
        private int used;

        internal RandrAction Action { get; }
        // Bind the local confirmation to both physical observations. An XID
        // alone can be reused after hotplug or an X server restart.
        internal RandrPort Output { get; }
        internal RandrPort Primary { get; }
        internal RandrSurface? Expected { get; }

        internal Plan(RandrAdapter owner, RandrSnapshot screen, string id, RandrAction action, string? modeId)
        {
            this.owner = owner;
            before = screen;
            Action = action;
            var output = screen.Outputs.Single(o => o.Id == id && o.Hdmi && o.Connected && !o.Primary);
            // For now accept one local primary and a dedicated HDMI port only.
            // No guessed primary, moving survivors, overlapping local screens or
            // implicit changes to the framebuffer of a larger virtual desktop.
            var local = screen.Outputs.Single(o => o.Id != id && o.Active != null);
            var primary = local.Active!;
            if (!local.Primary || primary.X != 0 || primary.Y != 0 || !Unique(local) || !Unique(output))
                throw new InvalidOperationException("A unique primary and paired HDMI output are required.");
            bool Unique(RandrOutput port) => port.Edid != null && screen.Outputs.Count(o => o.Edid == port.Edid) == 1;
            Output = new(output.Name, output.Id, output.Edid!);
            Primary = new(local.Name, local.Id, local.Edid!);

            width = primary.Mode.Width;
            height = primary.Mode.Height;
            if (action == RandrAction.Disable)
            {
                if (modeId != null || output.Active is not { } current ||
                    current.Crtc == primary.Crtc || current.Y != 0 ||
                    !(current.X == width || (current.X == 0 && current.Mode.Id == primary.Mode.Id)) ||
                    Math.Max(width, current.X + current.Mode.Width) != screen.Width ||
                    Math.Max(height, current.Mode.Height) != screen.Height)
                    throw new InvalidOperationException("Cannot safely detach this HDMI layout.");
                return;
            }

            if (action is not (RandrAction.Extend or RandrAction.Mirror) || output.Active != null ||
                width != screen.Width || height != screen.Height)
                throw new InvalidOperationException("Start from a dedicated disabled HDMI output.");

            var mode = output.Modes.Single(m => m.Id == modeId);
            var crtc = output.Crtcs.First(c => c != primary.Crtc);
            if (action == RandrAction.Mirror && (mode.Id != primary.Mode.Id ||
                mode.Width != width || mode.Height != height || mode.Hertz != primary.Mode.Hertz))
                throw new InvalidOperationException("Mirror requires the exact primary timing.");

            Expected = new(mode, action == RandrAction.Mirror ? 0 : width, 0, crtc);
            width = Expected.X + mode.Width;
            height = Math.Max(height, mode.Height);
            if (width > screen.MaxWidth || height > screen.MaxHeight)
                throw new InvalidOperationException("This layout exceeds the X11 framebuffer.");
        }

        private string[] Arguments() => Expected is { } target
            ? ["--output", Output.Id, "--mode", target.Mode.Id, "--crtc",
                target.Crtc.ToString(CultureInfo.InvariantCulture), "--pos",
                FormattableString.Invariant($"{target.X}x{target.Y}"), "--rotate", "normal", "--reflect", "normal"]
            : ["--output", Output.Id, "--off"];

        private void Verify(RandrSnapshot now, bool after)
        {
            if (now.Width != (after ? width : before.Width) || now.Height != (after ? height : before.Height) ||
                now.MaxWidth != before.MaxWidth || now.MaxHeight != before.MaxHeight ||
                now.Outputs.Length != before.Outputs.Length)
                throw new InvalidOperationException("The X11 desktop layout changed.");

            foreach (var old in before.Outputs)
            {
                var current = now.Outputs.Single(o => o.Id == old.Id);
                var changing = after && old.Id == Output.Id;
                if (current.Name != old.Name || current.Edid != old.Edid || current.Primary != old.Primary ||
                    current.Connected != old.Connected || current.Properties != old.Properties ||
                    !current.Modes.SequenceEqual(old.Modes) || !current.Crtcs.SequenceEqual(old.Crtcs) ||
                    (!changing && current.Color != old.Color) ||
                    current.Active != (changing ? Expected : old.Active))
                    throw new InvalidOperationException("Connector, timing or output state changed.");
            }
        }

        internal async Task ApplyAsync(Func<Plan, bool> authorizeExactPlan, CancellationToken token)
        {
            if (Interlocked.Exchange(ref used, 1) != 0 || Interlocked.Exchange(ref owner.busy, 1) != 0)
                throw new InvalidOperationException("Prepare a fresh display preview.");
            try
            {
                Verify(await owner.InspectAsync(token).ConfigureAwait(false), after: false);
                if (!authorizeExactPlan(this))
                    throw new InvalidOperationException("Local authorization was withheld.");
                Verify(await owner.InspectAsync(token).ConfigureAwait(false), after: false);
                token.ThrowIfCancellationRequested();
                try
                {
                    try { await owner.apply(Arguments(), token).ConfigureAwait(false); }
                    finally
                    {
                        // An interrupted write can change part of the layout. A
                        // matching readback must not erase the original failure.
                        using var check = new CancellationTokenSource(TimeSpan.FromSeconds(5));
                        Verify(await owner.InspectAsync(check.Token).WaitAsync(check.Token).ConfigureAwait(false),
                               after: true);
                    }
                }
                catch (Exception ex)
                {
                    throw new InvalidOperationException(
                        "HDMI state uncertain. Keep routes isolated and check locally before continuing.", ex);
                }
            }
            finally { Volatile.Write(ref owner.busy, 0); }
        }
    }

    internal async Task<Plan> PrepareAsync(string outputId, RandrAction action, string? modeId,
        CancellationToken token) =>
        new(this, await InspectAsync(token).ConfigureAwait(false), outputId, action, modeId);
}
