namespace MatrixHub.Display;

public enum DisplayAction { Extend, Mirror, Detach }

/// Local, serializable timing of a commissioned HDMI output. Do not persist the
/// boot-specific Windows path IDs, the rest of the desktop or any source binding.
public sealed record DisplayTiming(Connector Output, ushort Manufacturer, ushort Product,
    ulong PixelRate, Rate Horizontal, Rate Refresh, uint Width, uint Height,
    uint TotalWidth, uint TotalHeight, uint Standard, uint Scan, Rate PathRefresh, uint PathScan)
{
    internal Signal SignalFor(Port port)
    {
        var signal = new Signal(PixelRate, Horizontal, Refresh, Width, Height, TotalWidth, TotalHeight, Standard, Scan);
        if (Output != port.Connector || Manufacturer != port.Manufacturer || Product != port.Product)
            throw new InvalidOperationException("Saved timing belongs to a different HDMI connection.");
        if (!signal.Known || !PathRefresh.Known || PathScan is not (1 or 2 or 3) ||
            (Standard & 0xffc00000) != 0)
            throw new InvalidOperationException("Invalid saved HDMI timing. Select the mode in Windows and pair again.");
        return signal;
    }
}

/// A write may have taken effect. Keep routes isolated and reconcile before any further start.
public sealed class DisplayUncertainException : InvalidOperationException
{
    internal DisplayUncertainException(Exception inner)
        : base("Windows display state is uncertain. Check the paired output locally.", inner) { }
}

/// Single-use local preview. A plan never carries authority to send a feed.
public sealed class DisplayPlan
{
    private int used;
    internal WindowsDisplays Owner { get; }
    internal Desktop Before { get; }
    internal Endpoint Key { get; }
    internal Route[] Routes { get; }
    public Connector Output { get; }
    public DisplayAction Action { get; }
    public Connector? MirrorSource { get; }
    public uint Width { get; }
    public uint Height { get; }
    public Rate Refresh { get; }
    public DisplayColor? RequiredColor { get; }
    public DisplayTiming? Timing { get; }
    public DisplayTiming EffectiveTiming => Action == DisplayAction.Detach
        ? throw new InvalidOperationException("No timing for a disconnected output.")
        : Before.EffectiveTiming(Routes[^1]);

    internal DisplayPlan(WindowsDisplays owner, Desktop before, Endpoint key, Route[] routes,
        Connector output, DisplayAction action, Connector? source, DisplayColor? requiredColor, DisplayTiming? timing)
    {
        Owner = owner;
        Before = before;
        Key = key;
        Routes = routes;
        Output = output;
        Action = action;
        MirrorSource = source;
        RequiredColor = requiredColor;
        Timing = timing;
        if (action != DisplayAction.Detach)
        {
            var signal = routes.Single(r => r.Target == key).Signal;
            Width = signal.Width;
            Height = signal.Height;
            Refresh = signal.Vertical;
        }
    }

    internal void Consume(WindowsDisplays owner)
    {
        if (owner != Owner || Interlocked.Exchange(ref used, 1) != 0)
            throw new InvalidOperationException("Prepare a fresh local display preview.");
    }
}

/// Synchronous adapter for an interactive Windows desktop. Caller must commission the
/// connector, authorize the exact preview, isolate downstream routes and verify audio.
/// The adapter never restores a saved desktop or retries an unconfirmed write.
public sealed class WindowsDisplays
{
    private readonly IDisplayConfig api;
    private static readonly Lock Gate = new();

    public WindowsDisplays() : this(new NativeConfig()) { }
    internal WindowsDisplays(IDisplayConfig api) => this.api = api;

    public IReadOnlyList<DisplayTarget> List()
    {
        lock (Gate) return api.Query().Targets;
    }

    public DisplayTarget Resolve(Connector output)
    {
        lock (Gate) return api.Query().Resolve(output).Target;
    }

    /// Capture after the operator chooses a fixed mode in Windows. Only a verified
    /// inactive output yields null, which selects its preferred mode at preview time.
    public DisplayTiming? CaptureTiming(Connector output)
    {
        lock (Gate) return api.Query().CaptureTiming(output);
    }

    public DisplayPlan Preview(Connector output, DisplayAction action, Connector? mirrorSource = null,
        DisplayColor? requiredColor = null, DisplayTiming? timing = null)
    {
        lock (Gate)
        {
            if (!Enum.IsDefined(action) || (action == DisplayAction.Mirror) != (mirrorSource != null) ||
                (action == DisplayAction.Detach && (requiredColor != null || timing != null)))
                throw new ArgumentException("Choose a valid display action and matching source.");

            var desktop = api.Query();
            var (key, target) = desktop.Resolve(output);
            desktop.CheckLocals(key);
            Route[] routes;
            if (action == DisplayAction.Detach)
                routes = desktop.Active.Where(r => r.Target != key).ToArray();
            else
            {
                if (target.Active) throw new InvalidOperationException("The paired output is already in use.");
                var added = desktop.Connect(key, api, mirrorSource, timing);
                routes = [.. desktop.Active, added];
            }
            if (routes.Length != desktop.Active.Length)
                api.Set(Configuration.Encode(routes), validate: true);
            return new(this, desktop, key, routes, output, action, mirrorSource, requiredColor, timing);
        }
    }

    public void VerifyActive(DisplayPlan plan, DisplayTarget active)
    {
        lock (Gate)
        {
            if (plan.Owner != this || plan.Action == DisplayAction.Detach || !active.Active)
                throw new InvalidOperationException("Missing active HDMI plan.");
            var current = api.Query();
            plan.Before.Verify(current, plan.Routes, plan.Key, after: true);
            if (current.Resolve(plan.Output).Target != active)
                throw new InvalidOperationException("HDMI connector or color mode changed.");
        }
    }

    public DisplayTarget Apply(DisplayPlan plan)
    {
        lock (Gate)
        {
            plan.Consume(this);
            var before = plan.Before;
            if (plan.Routes.Length == before.Active.Length)
            {
                var unchanged = api.Query();
                before.Verify(unchanged, before.Active, plan.Key, after: false);
                return unchanged.Resolve(plan.Output).Target; // already off
            }

            var config = Configuration.Encode(plan.Routes);
            api.Set(config, validate: true);
            var current = api.Query();
            before.Verify(current, before.Active, plan.Key, after: false);
            if (plan.Action != DisplayAction.Detach &&
                current.Connect(plan.Key, api, plan.MirrorSource, plan.Timing) != plan.Routes[^1])
                throw new InvalidOperationException("The approved HDMI path changed.");

            try
            {
                api.Set(config, validate: false);
                var after = api.Query();
                before.Verify(after, plan.Routes, plan.Key, after: true);
                var result = after.Resolve(plan.Output).Target;
                if (plan.RequiredColor != null && plan.RequiredColor != result.Color)
                    throw new InvalidOperationException("HDMI does not match the requested color mode.");
                return result;
            }
            catch (Exception error)
            {
                throw new DisplayUncertainException(error);
            }
        }
    }
}
