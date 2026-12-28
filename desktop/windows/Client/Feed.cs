using MatrixHub.Display;
using MatrixHub.Presenter;

namespace MatrixHub.Client;

/// The UI thread owns the selected window and the one-shot display preview.
internal sealed class Feed
{
    public readonly WindowsDisplays Displays;
    private readonly Action requireSilent;
    private readonly Func<IWin32Window, IWindowSource?> pick;

    public Feed() : this(new WindowsDisplays(), AudioGuard.RequireSilentHdmi, WindowPresenter.Pick) { }

    internal Feed(WindowsDisplays displays, Action checkAudio, Func<IWin32Window, IWindowSource?> choose)
    {
        Displays = displays;
        requireSilent = checkAudio;
        pick = choose;
    }

    public IWindowSource? Window { get; private set; }
    public string? WindowKey { get; private set; }
    public DisplayColor? Color => active?.Color;
    public string? SourceMode => selection?.Mode;
    public string Signal => active?.Summary ?? "Off";
    public bool WindowReady
    {
        get
        {
            if (selection?.WindowKey is not string key || key != WindowKey ||
                Window is not { } current || !current.MatchesSelection)
                throw new InvalidOperationException("The selected window changed. Select it again.");
            return current.IsReady;
        }
    }
    public bool Enabled => active != null;
    public bool Uncertain { get; private set; }
    public string? CaptureWarning { get; private set; }
    private const string CleanupFailed = "Capture shutdown unverified. Check the selected app and exit Matrix Hub before sharing again.";
    private DisplayTarget? active;
    private Selection? selection;
    private DisplayPlan? pending;
    private DisplayPlan? applied;
    private bool presenting;
    public bool Arming => pending != null;

    public void Pick(IWin32Window owner)
    {
        if (Enabled || Arming || Uncertain) throw new InvalidOperationException("Stop the current feed first.");
        var selected = pick(owner);
        if (selected == null) return;
        DiscardWindow();
        Window = selected;
        WindowKey = Guid.NewGuid().ToString("N");
    }

    public void DiscardWindow()
    {
        if (Window != null)
        {
            try { if (!Window.Stop()) CaptureWarning = CleanupFailed; }
            catch (Exception) { CaptureWarning = CleanupFailed; }
            try { Window.Dispose(); }
            catch (Exception) { CaptureWarning = CleanupFailed; }
        }
        Window = null;
        WindowKey = null;
        presenting = false;
    }

    public DisplayPlan Preview(Connector output, Selection source, DisplayTiming? timing, DisplayColor? color = null)
    {
        if (CaptureWarning != null) throw new InvalidOperationException(CaptureWarning);
        if (Enabled || Uncertain || Arming) throw new InvalidOperationException("Verify the output is off first.");
        if (source.Mode == "window" && (Window?.MatchesSelection != true || source.WindowKey != WindowKey || source.Audio))
            throw new InvalidOperationException("Select an application window locally. Window mode requires silent HDMI.");
        if (!source.Audio) requireSilent();
        var action = source.Mode switch
        {
            "mirror" => DisplayAction.Mirror,
            "extend" or "window" => DisplayAction.Extend,
            _ => throw new InvalidOperationException("Choose a source.")
        };
        return Displays.Preview(output, action, source.Mirror, requiredColor: color, timing: timing);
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
        applied = plan;
        Check();
        if (!permitted()) throw new InvalidOperationException("Sharing permission expired.");
        if (selection!.Mode == "window")
        {
            var bounds = new Rectangle(active.Left, active.Top, checked((int)active.DesktopWidth),
                                       checked((int)active.DesktopHeight));
            presenting = true;
            // Failure may be reported synchronously inside Start. Only Off may clear
            // uncertainty once a callback begins stopping this output.
            bool failedDuringStart = false;
            Window!.Start(bounds, permitted, () => { }, message =>
            {
                failedDuringStart = true;
                failed(message);
            });
            if (failedDuringStart || selection == null || applied != plan) return;
        }
        Uncertain = false;
    }

    public void Check()
    {
        if (active == null || selection == null || applied == null) throw new InvalidOperationException("Not sharing.");
        if (!selection.Audio) requireSilent();
        Displays.VerifyActive(applied, active);
    }

    public void Off(Connector output)
    {
        Detach(() => !presenting || Window?.Stop() == true, () =>
        {
            var target = Displays.Resolve(output);
            if (target.Active)
            {
                if (target.Primary) throw new InvalidOperationException("Check the primary screen before disconnecting.");
                target = Displays.Apply(Displays.Preview(output, DisplayAction.Detach));
            }
            if (target.Active) throw new InvalidOperationException("The output may still be active.");
        });
        if (presenting) DiscardWindow();
    }

    internal void Detach(Func<bool> stopCapture, Action detachOutput)
    {
        pending = null;
        applied = null;
        selection = null;
        Uncertain = true;
        try { if (!stopCapture()) CaptureWarning = CleanupFailed; }
        catch (Exception) { CaptureWarning = CleanupFailed; }
        detachOutput();
        active = null;
        Uncertain = false;
    }

    public bool ConfirmOff(Connector output, Func<bool> current, Func<Connector, DisplayTarget> resolve)
    {
        if (Uncertain || Enabled || Arming || !current())
        {
            Uncertain = true;
            return false;
        }
        try
        {
            var fresh = resolve(output);
            if (fresh.Connector == output && fresh.IsHdmi && fresh.Available && !fresh.Active &&
                current() && !Uncertain && !Enabled && !Arming) return true;
        }
        catch (Exception) { /* Require explicit local recovery after an ambiguous observation. */ }
        Uncertain = true;
        return false;
    }
}
