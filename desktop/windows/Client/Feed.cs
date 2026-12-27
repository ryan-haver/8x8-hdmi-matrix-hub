using MatrixHub.Display;
using MatrixHub.Presenter;

namespace MatrixHub.Client;

/// The UI thread owns the selected window and the one-shot display preview.
internal sealed class Feed
{
    public readonly WindowsDisplays Displays = new();
    public WindowPresenter? Window { get; private set; }
    public string? WindowKey { get; private set; }
    public bool PrepareBeforeRoute => selection is { Mode: "window" } or { Audio: false };
    public string? SourceMode => selection?.Mode;
    public string Signal => active?.Summary ?? "Off";
    public bool WindowReady => Window?.IsReady == true;
    public bool Enabled => active != null;
    public bool Uncertain { get; private set; }
    private DisplayTarget? active;
    private Selection? selection;
    private DisplayPlan? pending;
    private bool presenting;
    public bool Arming => pending != null;

    public void Pick(IWin32Window owner)
    {
        if (Enabled || Arming || Uncertain) throw new InvalidOperationException("Stop the current feed first.");
        var selected = WindowPresenter.Pick(owner);
        if (selected == null) return;
        DiscardWindow();
        Window = selected;
        WindowKey = Guid.NewGuid().ToString("N");
    }

    public void DiscardWindow()
    {
        Window?.Dispose();
        Window = null;
        WindowKey = null;
        presenting = false;
    }

    public DisplayPlan Preview(Connector output, Selection source, DisplayTiming? timing)
    {
        if (Enabled || Uncertain || Arming) throw new InvalidOperationException("Verify the output is off first.");
        if (source.Mode == "window" && (Window?.MatchesSelection != true || source.WindowKey != WindowKey || source.Audio))
            throw new InvalidOperationException("Select an application window locally. Window mode requires silent HDMI.");
        if (!source.Audio) AudioGuard.RequireSilentHdmi();
        var action = source.Mode switch
        {
            "mirror" => DisplayAction.Mirror,
            "extend" or "window" => DisplayAction.Extend,
            _ => throw new InvalidOperationException("Choose a source.")
        };
        return Displays.Preview(output, action, source.Mirror, timing: timing);
    }

    public void Arm(DisplayPlan plan, Selection choice)
    {
        pending = plan;
        selection = choice;
    }

    public void Enable(Func<bool> permitted, Action<string> failed)
    {
        var plan = pending ?? throw new InvalidOperationException("No local approval.");
        if (selection?.Mode == "window" && Window?.MatchesSelection != true)
            throw new InvalidOperationException("Selected window changed. Choose it again.");
        if (!permitted()) throw new InvalidOperationException("Sharing permission expired.");
        pending = null;
        Uncertain = true;
        active = Displays.Apply(plan);
        Check();
        if (!permitted()) throw new InvalidOperationException("Sharing permission expired.");
        if (selection!.Mode == "window")
        {
            var bounds = new Rectangle(active.Left, active.Top, checked((int)active.DesktopWidth),
                                       checked((int)active.DesktopHeight));
            presenting = true;
            Window!.Start(bounds, permitted, () => { }, failed);
        }
        Uncertain = false;
    }

    public void Check()
    {
        if (active == null || selection == null) throw new InvalidOperationException("Not sharing.");
        if (!selection.Audio) AudioGuard.RequireSilentHdmi();
        var paths = Displays.List();
        var current = active.Connector.Resolve(paths);
        if (current != active || !current.Active)
            throw new InvalidOperationException("Display mode or connector changed.");
        if (selection.Mirror is Connector mirror &&
            !paths.Any(p => p.Connector == mirror && p.Active && p.DeviceName == current.DeviceName))
            throw new InvalidOperationException("Mirror source changed.");
        if (selection.Mode != "mirror" &&
            paths.Any(p => p.Active && p.Connector != current.Connector && p.DeviceName == current.DeviceName))
            throw new InvalidOperationException("Unexpected clone.");
    }

    public void Off(Connector output)
    {
        pending = null;
        selection = null;
        Uncertain = true;
        try
        {
            if (presenting) Window?.Stop();
        }
        finally
        {
            var target = output.Resolve(Displays.List());
            if (target.Active)
            {
                if (target.Primary) throw new InvalidOperationException("Check the primary screen before disconnecting.");
                target = Displays.Apply(Displays.Preview(output, DisplayAction.Detach));
            }
            if (target.Active) throw new InvalidOperationException("The output may still be active.");
            active = null;
            Uncertain = false;
            if (presenting) DiscardWindow();
        }
    }
}
