using System.Reflection;
using MatrixHub.Client;
using MatrixHub.Display;
using MatrixHub.Presenter;

internal static class SenderExercise
{
    // Only the checks executable has synthetic devices. The real window runs on its own
    // STA and message loop, with no tray registration, startup setting or account file.
    public static void Run(ushort port, string scenario)
    {
        Exception? failure = null;
        var thread = new Thread(() =>
        {
            try
            {
                Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
                Application.EnableVisualStyles();
                Application.SetUnhandledExceptionMode(UnhandledExceptionMode.ThrowException);
                MatrixHub.Client.Program.ConfigureTheme();
                var driver = new DisplayChecks.Driver();
                var display = new WindowsDisplays(driver);
                var source = new SampleWindow();
                bool audioOk = true;
                int audioChecks = 0;
                var feed = new Feed(display, () =>
                {
                    audioChecks++;
                    if (!audioOk) throw new InvalidOperationException("Simulated audio change");
                }, _ => source);
                var store = new MemoryDesktop();
                using var form = new Tray(feed, store.Services)
                {
                    StartPosition = FormStartPosition.Manual,
                    Location = new(-24000, -24000),
                    ShowInTaskbar = false
                };
                form.BindCommands();
                form.Shown += async (_, _) =>
                {
                    try
                    {
                        await Exercise(form, store, driver, feed, source, port, scenario, () => audioOk = false);
                        Require(scenario is "decline" or "pair-fault" || audioChecks > 0, "audio verification");
                    }
                    catch (Exception error) { failure = error; }
                    finally { if (!form.IsDisposed) form.Close(); }
                };
                Application.Run(form);
            }
            catch (Exception error) { failure = error; }
        });
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        thread.Join();
        if (failure != null) throw new InvalidOperationException("Sender UI simulation failed", failure);
        Send("DONE");
    }

    private static void Send(string stage)
    {
        Console.WriteLine(stage);
        Console.Out.Flush();
    }

    private static void Require(bool condition, string check)
    {
        if (!condition) throw new InvalidOperationException($"Failed sender check: {check}.");
    }

    private static async Task Exercise(Tray form, MemoryDesktop store, DisplayChecks.Driver driver, Feed feed,
        SampleWindow source, ushort port, string scenario, Action loseAudio)
    {
        T Read<T>(string name) => (T)typeof(Tray).GetField(name, BindingFlags.Instance | BindingFlags.NonPublic)!
            .GetValue(form)!;
        Button Button(string name) => Read<Button>(name);
        SenderPhase Phase() => Read<MonitorStatus>("lastStatus").Phase;
        async Task Click(string name)
        {
            var button = Button(name);
            Require(button.Visible && button.Enabled, name + " available");
            button.PerformClick();
            for (int n = 0; n < 400 && Read<bool>("busy"); n++) await Task.Delay(20);
            Require(!Read<bool>("busy"), name + " timed out");
        }
        async Task Reach(SenderPhase expected)
        {
            for (int n = 0; n < 100 && Phase() != expected; n++)
            {
                await form.Poll();
                if (Phase() != expected) await Task.Delay(50);
            }
            Require(Phase() == expected, $"expected {expected}, observed {Phase()}");
        }
        async Task Barrier(string stage)
        {
            Send(stage);
            Require(await Task.Run(Console.ReadLine) == "CONTINUE", stage);
        }

        Require(Phase() == SenderPhase.Unpaired && !Button("stop").Visible, "unpaired");
        await Click("scan");
        var output = Read<ComboBox>("output");
        Require(output.Items.Count == 1, "dedicated output filtering");
        output.SelectedIndex = 0;
        Read<TextBox>("server").Text = $"http://127.0.0.1:{port}";
        var code = Read<TextBox>("code");
        code.Text = await Task.Run(Console.ReadLine) ?? throw new InvalidDataException();
        if (scenario == "extend")
        {
            driver.Unplugged = true;
            await Click("pair");
            Require(store.Prompts == 0 && store.Saved == null && code.Text.Length > 0, "pair preflight");
            driver.Unplugged = false;
        }
        if (scenario == "pair-fault") store.OnVerify = () => driver.Unplugged = true;
        await Click("pair");
        if (scenario == "pair-fault")
        {
            Require(store.Prompts == 1 && store.Saved == null && code.Text == "" && !feed.Enabled &&
                Read<Label>("state").Text.Contains("revoke") && !driver.Calls.Contains(false),
                "explain consumed code and avoid display writes");
            Send("PAIR_FAILED");
            return;
        }
        Require(store.Saved != null && code.Text == "" && !feed.Enabled, "pair");
        await Reach(SenderPhase.Ready);
        var scenes = Read<ComboBox>("scenes");
        Require(scenes.Items.Count == 1 && scenes.SelectedItem is Scene { SceneId: "desk", Role: "send" }, "grant");
        await Click("manage");
        Require(Button("forget").Visible && !Button("start").Visible, "connection");
        await Click("manage");
        await Click("hide");
        Require(!form.Visible, "hide");
        Read<ContextMenuStrip>("trayMenu").Items.Cast<ToolStripItem>().Single(x => x.Text == "Show HDMI sharing").PerformClick();
        Require(form.Visible && Button("start").Visible, "reopen from tray");

        bool window = scenario is "window" or "changed";
        bool mirror = scenario == "mirror";
        Read<ComboBox>("mode").SelectedIndex = window ? 2 : mirror ? 1 : 0;
        if (window)
        {
            await Click("pick");
            Require(!Read<CheckBox>("sound").Visible && !Read<CheckBox>("sound").Checked, "silent window");
        }
        if (mirror) Require(Read<ComboBox>("mirror").SelectedIndex == 0, "mirror source");
        await Barrier("PAIRED");
        if (mirror) await form.Poll(); // Initiated by the operator on the other side.
        else await Click("start");
        Require(Phase() == SenderPhase.Invited && Button("accept").Visible, "invitation");
        Require(Button("approve").Visible == !window, "saved approval controls");
        Require(!feed.Enabled && driver.Active.Length == 1, "no early activation");
        await Barrier("INVITED");
        if (scenario == "decline")
        {
            await Click("stop");
            await Reach(SenderPhase.Paused);
            Require(store.Prompts == 1 && !driver.Calls.Contains(false), "decline without activation");
            return;
        }

        store.Consent = true;
        await Click(scenario == "saved" ? "approve" : "accept");
        Require(store.Prompts == 2, "local approval");
        if (window)
        {
            Require(feed.Enabled && Phase() == SenderPhase.Preparing && !source.IsReady, "wait for a fresh frame");
            await Barrier("FRAME_PENDING");
            source.IsReady = true;
            if (scenario == "changed")
            {
                source.Changed = true;
                await form.Poll();
                Require(!feed.Enabled && source.Disposed && driver.Active.Length == 1, "changed window detaches");
                await Reach(SenderPhase.Paused);
                return;
            }
        }
        await Reach(SenderPhase.Live);
        Require(feed.Enabled && feed.SourceMode == (window ? "window" : mirror ? "mirror" : "extend"), "live mode");
        Require(driver.Active.Length == 2 && driver.Calls.Count(verify => !verify) == 1, "single activation");
        Require(store.Saved!.Approvals.Count == (scenario == "saved" ? 1 : 0), "approval storage");
        var tray = Read<NotifyIcon>("icon");
        Require(tray.Text.Contains("Live") && tray.Text.Contains("HDMI: On") &&
            !tray.Text.Contains("desk", StringComparison.OrdinalIgnoreCase), "private live tooltip");
        await Barrier("LIVE");
        if (scenario is "missing" or "replaced")
        {
            if (scenario == "missing") driver.Unplugged = true;
            else driver.OutputConnector = new("replacement", 4, "replacement");
            await Click("stop");
            Require(feed.Uncertain && Phase() == SenderPhase.Attention, "unverified HDMI shutdown");
            await form.Poll();
            await Barrier("UNVERIFIED");
            store.Consent = false;
            await Click("recover");
            Require(store.Saved != null && !form.IsDisposed && feed.Uncertain, "recovery cancelled");
            store.Consent = true;
            await Click("recover");
            Require(store.Saved == null && form.IsDisposed && feed.Uncertain, "forget without claiming off");
            Require(driver.Calls.Count(verify => !verify) == 1, "never modify replacement display");
            return;
        }
        switch (scenario)
        {
            case "extend": await Click("stop"); break;
            case "mirror": await form.Poll(); break; // Remote Stop.
            case "window": source.Interrupt(); break;
            case "audio": loseAudio(); form.Watch(); break;
            case "disconnect": await form.Poll(); break;
            default: Read<ToolStripMenuItem>("trayStop").PerformClick(); break;
        }
        Require(!feed.Enabled && !feed.Uncertain && driver.Active.Length == 1 && store.Saved.Paused,
            "local stop and pause");
        Require(driver.Calls.Count(verify => !verify) == 2, "one activation and one detach");
        Require(!window || source.Disposed, "capture cleanup");
        if (scenario == "disconnect")
        {
            Require(tray.Text.Contains("Controller: Offline") && tray.Text.Contains("HDMI: Off"), "offline stop");
            return;
        }
        await Reach(SenderPhase.Paused);
        Require(tray.Text.Contains("HDMI: Off") && Button("arm").Enabled, "confirmed stop");
        await Click("arm");
        await Reach(SenderPhase.Ready);
        Require(!store.Saved.Paused && !feed.Enabled, "resume invitations only");
        if (scenario == "saved")
        {
            await Barrier("REARMED");
            store.Consent = false;
            await Click("start");
            await Reach(SenderPhase.Live);
            Require(store.Prompts == 2 && feed.SourceMode == "extend" && feed.Enabled, "exact approval replay");
            await Barrier("REPLAY");
            await Click("stop");
            await Reach(SenderPhase.Paused);
            Require(!feed.Enabled && driver.Active.Length == 1 && driver.Calls.Count(verify => !verify) == 4,
                "detach replayed source");
            await Click("manage");
            await Click("forgetGrants");
            await Click("manage");
            Require(store.Saved.Approvals.Count == 0, "clear saved approvals");
        }
        await Click("manage");
        await Click("forget");
        Require(store.Saved == null && Phase() == SenderPhase.Unpaired, "unpair");
    }

    private sealed class MemoryDesktop
    {
        public Account? Saved;
        public int Prompts;
        public bool Consent;
        public Action? OnVerify;
        // Capture persistence at the point of Save, independent of later in-memory mutations.
        public LocalServices Services => new(() => true,
            value => Saved = value with { Approvals = new(value.Approvals) }, () => Saved = null,
            (_, text, title) =>
            {
                Prompts++;
                if (title == "Forget isolated PC and exit") return Consent && text.Contains("revoke");
                if (title == "Verify the connector")
                {
                    OnVerify?.Invoke();
                    return text.Contains("dedicated connector");
                }
                return Consent && title == "Approve HDMI sharing" && text.Contains("silent HDMI");
            });
    }

    private sealed class SampleWindow : IWindowSource
    {
        private Action<string>? interrupted;
        public string LocalName => "Synthetic sample";
        public bool IsReady { get; set; }
        public bool Disposed { get; private set; }
        public bool Changed;
        public bool MatchesSelection => !Disposed && !Changed;
        public void Start(Rectangle target, Func<bool> guard, Action ready, Action<string> failed)
        {
            Require(guard() && target.Width > 0 && target.Height > 0, "window activation");
            interrupted = failed;
        }
        public void Interrupt() => (interrupted ?? throw new InvalidOperationException())("Window closed");
        public bool Stop() { IsReady = false; return true; }
        public void Dispose() => Disposed = true;
    }
}
