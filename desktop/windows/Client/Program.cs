using System.Runtime.InteropServices;
using Microsoft.Win32;
using MatrixHub.Display;
using Timer = System.Windows.Forms.Timer;

namespace MatrixHub.Client;

internal static class Program
{
    internal static void ConfigureTheme()
    {
#pragma warning disable WFO5001 // Optional native dark chrome on supported Windows versions.
        if (!SystemInformation.HighContrast) Application.SetColorMode(SystemColorMode.Dark);
#pragma warning restore WFO5001
    }

    [STAThread]
    private static void Main(string[] args)
    {
        using var mutex = new Mutex(true, @"Local\MatrixHub.HdmiSender", out var own);
        using var show = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\MatrixHub.ShowSender");
        bool background = args.Contains("--background");
        if (!own)
        {
            if (!background) show.Set();
            return;
        }
        ApplicationConfiguration.Initialize();
        ConfigureTheme();
        using var tray = new Tray(background, show);
        Application.Run(tray);
    }
}

internal sealed record MonitorItem(DisplayTarget Target)
{
    public override string ToString() =>
        $"{Target.Name}  ·  {Target.DeviceName}  ·  Port {Target.Connector.Instance}  ·  {Target.Summary}";
}

internal sealed partial class Tray : Form
{
    private readonly Feed feed;
    private readonly LocalServices local;
    private readonly NotifyIcon icon = new() { Text = "Matrix Hub" };
    private readonly Timer clock = new() { Interval = 1000 };
    private readonly Timer watchdog = new() { Interval = 300 };
    private readonly TextBox server = new() { PlaceholderText = "https://your-hub" };
    private readonly TextBox code = new() { PlaceholderText = "One-time code", UseSystemPasswordChar = true };
    private readonly ComboBox output = Choice(), mirror = Choice(), scenes = Choice();
    private readonly ComboBox mode = Choice();
    private readonly CheckBox sound = new() { Text = "Allow HDMI system audio", AutoSize = true };
    private readonly CheckBox startup = new() { Text = "Open at Windows sign-in", AutoSize = true };
    private readonly Label heading = Note(), state = Note(), info = Note(), window = Note(), warning = Note();
    private readonly Label invitation = Note(), captureWarning = Note();
    private readonly SavedPreview savedPreview = new();
    private string? expiredInvitation;
    private readonly Button pair = Button("Pair and disable output", Emphasis.Primary), start = Button("Request scene", Emphasis.Primary),
        accept = Button("Accept once", Emphasis.Primary), approve = Button("Allow for 24 hours"), pick = Button("Choose window…"),
        stop = Button("Stop sharing", Emphasis.Stop), forget = Button("Unpair"), scan = Button("Refresh displays"),
        arm = Button("Enable invitations"), forgetGrants = Button("Clear approvals");
    private Account? account;
    private Hub? hub;
    private Session? session;
    private Approval? pendingApproval;
    private Session? approvedSession;
    private long deadline, reviewDeadline;
    private int generation;
    private bool busy, armed, exiting, readySent, sick, unlocked = true;
    private string? stopId;
    // A lost poll invalidates the visible session. Retain only the ID for
    // an explicit Stop when this PC requested the scene.
    private string? requesterStopId;
    private const int Hotkey = 37;
    private const string AutoKey = @"Software\Microsoft\Windows\CurrentVersion\Run";

    [DllImport("user32.dll")] private static extern bool RegisterHotKey(IntPtr window, int id, uint modifiers, uint vk);
    [DllImport("user32.dll")] private static extern bool UnregisterHotKey(IntPtr window, int id);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);

    private static bool InteractiveDesktop()
    {
        if (SystemInformation.TerminalServerSession) return false;
        var input = OpenInputDesktop(0, false, 1);
        if (input == IntPtr.Zero) return false;
        CloseDesktop(input);
        return true;
    }

    internal Tray() : this(new Feed(), LocalServices.Windows(InteractiveDesktop)) { }

    internal Tray(Feed source, LocalServices services)
    {
        feed = source;
        local = services;
        Build();
        ControlsState();
    }

    internal void BindCommands()
    {
        Resize += (_, _) => { if (WindowState == FormWindowState.Minimized) Hide(); };
        mode.SelectedIndexChanged += (_, _) => ControlsState();
        recover.Click += (_, _) => Try(RecoverMissingOutput);
        stop.Click += (_, _) => StopLocal("Stopped locally");
        pair.Click += async (_, _) => await Pair();
        scan.Click += (_, _) => Try(() =>
        {
            RefreshDisplays();
            if (state.Text == "Choose your dedicated HDMI output.") state.Text = "";
            ControlsState();
        });
        pick.Click += (_, _) => Try(() =>
        {
            feed.Pick(this);
            window.Text = feed.Window?.LocalName ?? "";
        });
        forgetGrants.Click += (_, _) => Try(() =>
        {
            StopLocal("Invitations paused");
            account!.Approvals.Clear();
            local.Save(account);
            info.Text = "Cleared approvals";
        });
        arm.Click += async (_, _) =>
        {
            ResumeInvitations();
            if (armed) await Poll();
        };
        void ResumeInvitations() => Try(() =>
        {
            if (account == null || !local.Interactive() || !unlocked || stopId != null) return;
            feed.Off(account.Output);
            account.Paused = false;
            local.Save(account);
            armed = true;
            commandError.Text = "";
            State("Ready · HDMI off");
            transientStatus = true;
        });
        forget.Click += (_, _) => Try(() =>
        {
            if (!StopLocal("Unpairing")) return;
            local.Forget();
            commandError.Text = "";
            account = null;
            hub?.Dispose();
            hub = null;
            session = null;
            scenes.Items.Clear();
            stopId = requesterStopId = null;
            heading.Text = "Pair this PC";
            state.Text = "Unpaired locally. Revoke this computer in the hub before pairing again.";
            ControlsState();
        });
        start.Click += async (_, _) =>
        {
            if (scenes.SelectedItem is Scene { Available: true } scene && armed && SessionActions.CanChoose(busy, Environment.TickCount64, deadline))
                await Exchange(SessionActions.Request(scene), "Scene request");
            else State("Request unavailable. Wait for a fresh controller reply.");
        };
        accept.Click += async (_, _) => await Consent(false);
        approve.Click += async (_, _) => await Consent(true);
    }

    public Tray(bool background, EventWaitHandle show) : this()
    {
        BindCommands();
        icon.Visible = true;
        using (var key = Registry.CurrentUser.OpenSubKey(AutoKey))
            startup.Checked = key?.GetValue("MatrixHub.HDMI") != null;
        startup.Click += (_, _) => Try(() =>
        {
            using var key = Registry.CurrentUser.CreateSubKey(AutoKey);
            if (startup.Checked) key.SetValue("MatrixHub.HDMI", $"\"{Application.ExecutablePath}\" --background");
            else key.DeleteValue("MatrixHub.HDMI", false);
        });
        Shown += (_, _) =>
        {
            var area = Screen.FromControl(this).WorkingArea;
            if (Height > area.Height)
            {
                Height = area.Height;
                Top = area.Top;
            }
            if (!RegisterHotKey(Handle, Hotkey, 0x4003, (uint)Keys.F12))
                warning.Text = "Ctrl+Alt+F12 unavailable. Use Stop in the tray.";
            else stop.Text = "Stop sharing  ·  Ctrl+Alt+F12";
            SystemEvents.SessionSwitch += SessionChanged;
            SystemEvents.PowerModeChanged += PowerChanged;
            Try(() =>
            {
                if (Account.Load() is Account a) Connect(a);
                RefreshDisplays();
            });
            ControlsState();
            watchdog.Start();
            clock.Start();
            if (background && account != null && !feed.Uncertain) Hide();
        };
        clock.Tick += async (_, _) => await Poll();
        watchdog.Tick += (_, _) =>
        {
            Watch();
            UpdateInvitation();
            if (show.WaitOne(0) && !exiting && unlocked) Reveal();
        };
        FormClosing += (_, e) =>
        {
            if (!exiting && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Hide();
                return;
            }
            if (account != null && !exiting) StopLocal("Windows is closing");
            UnregisterHotKey(Handle, Hotkey);
            SystemEvents.SessionSwitch -= SessionChanged;
            SystemEvents.PowerModeChanged -= PowerChanged;
            icon.Visible = false;
        };
    }

    private void SessionChanged(object sender, SessionSwitchEventArgs e) => BeginInvoke(() =>
    {
        unlocked = e.Reason == SessionSwitchReason.SessionUnlock;
        if (!unlocked) StopLocal("Session changed");
    });

    private void PowerChanged(object sender, PowerModeChangedEventArgs e)
    {
        if (e.Mode != PowerModes.StatusChange) BeginInvoke(() => StopLocal("Power state changed"));
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == 0x312 && m.WParam == Hotkey) StopLocal("Emergency stop");
        base.WndProc(ref m);
    }

    protected override bool ShowWithoutActivation => !ShowInTaskbar;

    private void Reveal() { Show(); WindowState = FormWindowState.Normal; if (ShowInTaskbar) Activate(); }
    // Never acknowledge "off" for a connector Windows cannot verify. Recovery
    // abandons the local pairing only after separate physical isolation and revocation.
    private void RecoverMissingOutput()
    {
        if (busy || exiting || account == null || !feed.Uncertain || !unlocked || !local.Interactive()) return;
        var epoch = generation;
        var owner = account;
        busy = true;
        ControlsState();
        try
        {
            if (!local.Confirm(this,
                "Windows could not verify HDMI is off. Physically unplug this PC's HDMI cable and revoke this PC " +
                "in Computers on the controller first. This will forget the local pairing and exit without " +
                "confirming output shutdown to the controller. Keep the cable disconnected until recommissioned. " +
                "Have you disconnected the cable and revoked the pairing?",
                "Forget isolated PC and exit")) return;
            if (IsDisposed || generation != epoch || !ReferenceEquals(owner, account) ||
                !feed.Uncertain || !unlocked || !local.Interactive()) return;
            feed.DiscardWindow();
            local.Forget();
            generation++;
            armed = false;
            exiting = true;
            account = null;
            clock.Stop();
            watchdog.Stop();
            Close();
        }
        finally { busy = false; if (!IsDisposed) ControlsState(); }
    }

    private async void ExitClient()
    {
        if (exiting) return;
        if (!StopLocal("Stopped")) { Reveal(); return; }
        exiting = true;
        Enabled = false;
        clock.Stop();
        if (account is Account owner && hub != null && stopId is string id)
        {
            int epoch = generation;
            bool Current() => !IsDisposed && generation == epoch && ReferenceEquals(account, owner) && stopId == id;
            if (!await SessionActions.StopForExit(hub, owner.Pair, id,
                () => feed.ConfirmOff(owner.Output, Current, feed.Displays.Resolve)))
            {
                if (IsDisposed) return;
                exiting = false;
                Enabled = true;
                clock.Start();
                State("CHECK HDMI NOW · Exit cancelled. Verify the cable and stop again.");
                Reveal();
                return;
            }
        }
        if (IsDisposed) return;
        feed.DiscardWindow();
        if (feed.CaptureWarning is string message)
            MessageBox.Show(this, message, "Verify capture shutdown", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        Close();
    }

    private void State(string message)
    {
        if (IsDisposed) return;
        if (feed.Uncertain && !message.StartsWith("CHECK HDMI NOW", StringComparison.Ordinal))
            message = "CHECK HDMI NOW · " + message;
        state.Text = message;
        transientStatus = false;
        ControlsState();
    }

    private void Try(Action work)
    {
        try { work(); }
        catch (Exception error) { State(error.Message); }
    }

    private void ControlsState()
    {
        bool paired = account != null, active = feed.Arming || feed.Enabled || approvedSession != null;
        captureWarning.Text = feed.CaptureWarning ?? "";
        bool choice = paired && !active && !feed.Uncertain && feed.CaptureWarning == null;
        pair.Enabled = !paired && !busy;
        pair.Text = busy && !paired ? "Pairing…" : "Pair and disable output";
        server.Enabled = code.Enabled = output.Enabled = !paired && !busy;
        scan.Enabled = !active && (paired || !busy);
        forget.Enabled = paired && !busy && session == null;
        forgetGrants.Enabled = paired;
        arm.Enabled = paired && !armed && !busy && stopId == null && feed.CaptureWarning == null;
        stop.Enabled = paired;
        mode.Enabled = choice;
        pick.Enabled = choice;
        sound.Enabled = choice && mode.SelectedIndex != 2;
        if (mode.SelectedIndex == 2) sound.Checked = false;
        mirror.Enabled = choice;
        UpdateInvitation();
    }

    private void UpdateInvitation()
    {
        var now = Environment.TickCount64;
        bool available = account != null && armed && !exiting && !stale && !feed.Enabled && !feed.Arming &&
            !feed.Uncertain && feed.CaptureWarning == null && approvedSession == null;
        bool invited = available && session?.State == "invited" &&
            session.Participants.Any(p => p.ClientId == account!.Pair.ClientId && p.Status == "invited");
        bool choose = SessionActions.CanChoose(busy, now, invited ? reviewDeadline : deadline);
        start.Enabled = available && choose && session == null && scenes.SelectedItem is Scene { Available: true };
        accept.Enabled = approve.Enabled = invited && choose;
        var left = SessionActions.SecondsLeft(now, reviewDeadline);
        invitation.Text = !invited ? "" :
            (expiredInvitation == session?.SessionId ? "Previous consent expired. Review again. " : "") +
            (left == 0 ? "Review expired. Refreshing…" : $"Review within {left} s before refresh.");
        Present(invited, now);
    }
}
