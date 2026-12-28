using System.Diagnostics;
using Avalonia.Controls;
using Avalonia.Threading;
using MatrixHub.Platforms;

namespace MatrixHub.Client;

internal sealed partial class Dashboard : Window
{
    private readonly DispatcherTimer clock = new() { Interval = TimeSpan.FromSeconds(1) };
    private readonly IControlStore store;
    private readonly Func<string, Hub> connect;
    private readonly string senderPath = Path.Combine(AppContext.BaseDirectory, "sender", "MatrixHub.exe");
    private ControlAccount? account;
    private Controller? controller;
    private Hub? hub;
    private Scene[] choices = [];
    private bool firstCatalog = true;
    private bool working, closed, forceClose, confirmClose, saved, unknownRequest;
    private bool polling;
    private string? pendingStop;
    internal event Action<string, bool, Indicator>? StatusChanged;

    public Dashboard(IControlStore store, Func<string, Hub> connect, bool monitor = true)
    {
        this.store = store;
        this.connect = connect;
        LayoutDashboard();
        platform.Text = OperatingSystem.IsLinux() ? LinuxDesktop.Describe() :
            OperatingSystem.IsMacOS() ? "Sending is unavailable until dedicated output control is verified." :
            "The Windows sender manages HDMI, audio and local approvals separately.";
        inspect.IsVisible = OperatingSystem.IsLinux() || OperatingSystem.IsMacOS();
        sender.IsVisible = OperatingSystem.IsWindows() && File.Exists(senderPath);
        sender.Click += (_, _) =>
        {
            if (!Equals(sender.Content, "Confirm open sender"))
            {
                Notice("Opening the Windows sender may disconnect its assigned HDMI output immediately. Verify the cable before confirming.");
                sender.Content = "Confirm open sender";
                return;
            }
            sender.Content = "Open Windows sender";
            try { Process.Start(new ProcessStartInfo(senderPath) { UseShellExecute = false })?.Dispose(); }
            catch { Notice("Windows sender unavailable. Check the installed package."); }
        };
        inspect.Click += async (_, _) =>
        {
            inspect.IsEnabled = false;
            try
            {
                platform.Text = OperatingSystem.IsMacOS() ? MacDesktop.Describe() : await LinuxDesktop.ProbeAsync();
            }
            catch { platform.Text = "Display support unknown. Control only."; }
            finally { inspect.IsEnabled = true; }
        };
        launch.Click += (_, _) =>
        {
            try
            {
                LoginLaunch.Set(!LoginLaunch.Enabled());
                ShowLogin();
            }
            catch { Notice("Sign-in change unconfirmed. Check your login items."); }
        };
        pair.Click += async (_, _) => await CheckPairing(false);
        restore.Click += async (_, _) => await CheckPairing(true);
        cancel.Click += (_, _) =>
        {
            Reset();
            Notice("Cancelled. Revoke any unused pairing in Computers.");
        };
        use.Click += async (_, _) => await Confirm();
        remember.Click += async (_, _) =>
        {
            if (!Equals(remember.Content, "Confirm save"))
            {
                Notice("Saving replaces any pairing saved on this computer. Select Confirm save to continue.");
                remember.Content = "Confirm save";
                return;
            }
            remember.Content = "Save pairing";
            await Save();
        };
        Task Save() => Run(async () =>
        {
            await store.Save(account!);
            saved = true;
        }, "Secure storage unavailable. This pairing remains in memory. Check the system keyring.");
        forget.Click += async (_, _) =>
        {
            if (!Equals(forget.Content, "Confirm removal"))
            {
                Notice("Removal clears the saved control pairing. You will need a new code to pair again.");
                forget.Content = "Confirm removal";
                return;
            }
            forget.Content = "Forget saved pairing";
            await Forget();
        };
        Task Forget() => Run(async () =>
        {
            await store.Forget();
            saved = false;
            Notice("Local pairing removed. Revoke it in Computers on the hub.");
        }, "Removal unconfirmed. Check the system keyring and revoke access on the hub.");
        leave.Click += (_, _) => Reset();
        catalog.SelectionChanged += (_, _) => UpdateChoice();
        request.Click += async (_, _) => await Invite();
        stop.Click += async (_, _) => await Stop();
        exit.Click += (_, _) => { forceClose = true; Close(); };
        Closing += (_, e) =>
        {
            if (forceClose || controller == null || !AtRisk) return;
            e.Cancel = true;
            confirmClose = true;
            Render();
            exit.BringIntoView();
        };
        Closed += (_, _) =>
        {
            closed = true;
            clock.Stop();
            hub?.Dispose();
        };
        if (monitor)
        {
            ShowLogin();
            clock.Tick += async (_, _) => await Refresh();
            Opened += (_, _) => clock.Start();
        }
        Render();
    }

    private bool AtRisk => unknownRequest || controller?.Last?.Session != null;

    private void ShowLogin()
    {
        try { launch.Content = LoginLaunch.Enabled() ? "Disable sign-in launch" : "Open at sign-in"; }
        catch { launch.IsEnabled = false; launch.Content = "Login items unavailable"; }
    }

    private void Reset()
    {
        account = null;
        controller = null;
        hub?.Dispose();
        hub = null;
        code.Text = "";
        remember.Content = "Save pairing";
        saved = confirmClose = unknownRequest = false;
        firstCatalog = true;
        Notice("");
        Render();
    }

    private void Notice(string message)
    {
        warning.Text = message;
        warning.IsVisible = message.Length > 0;
    }

    private async Task Run(Func<Task> operation, string failure, bool automatic = false)
    {
        if (working || closed) return;
        if (!automatic)
        {
            Notice("");
            sender.Content = "Open Windows sender";
            forget.Content = "Forget saved pairing";
            remember.Content = "Save pairing";
        }
        polling = automatic;
        working = true;
        try
        {
            Render();
            await operation();
        }
        catch (Exception)
        {
            if (!automatic) Notice(failure);
        }
        finally
        {
            working = polling = false;
            if (!closed) Render();
        }
    }

    internal Task CheckPairing(bool stored) => Run(async () =>
    {
        var secret = code.Text?.Trim();
        code.Text = "";
        ControlAccount selected;
        if (stored)
        {
            selected = await store.Load() ?? throw new InvalidDataException();
        }
        else
        {
            if (string.IsNullOrEmpty(secret)) throw new InvalidDataException();
            var endpoint = Hub.Validate(server.Text?.Trim() ?? "").GetLeftPart(UriPartial.Authority);
            using var temporary = connect(endpoint);
            selected = new(endpoint, await temporary.PairControl(secret));
        }
        ControlStore.Validate(selected);
        saved = stored;
        account = selected;
    }, stored ? "No usable pairing. Check your keyring or request a new code." :
        "Check the HTTPS address, controller version and control-only code. Revoke any unused pairing before retrying.");

    internal Task Confirm() => Run(async () =>
    {
        var chosen = account ?? throw new InvalidOperationException();
        hub = connect(chosen.Server);
        controller = new Controller(hub, chosen.Credential, () => Environment.TickCount64);
        await controller.Poll();
    }, "Unable to verify access. Check the installation and pairing in Computers.");

    internal async Task Refresh()
    {
        Render();
        if (controller == null || working) return;
        await Run(async () =>
        {
            await controller.Poll();
            unknownRequest = false;
        }, "", true);
        var requested = pendingStop;
        pendingStop = null;
        if (!closed && requested != null && requested == controller.Last?.Session?.SessionId)
            await Stop();
    }

    internal Task Invite()
    {
        if (controller == null || catalog.SelectedItem is not Scene chosen || !controller.CanRequest(chosen))
            return Task.CompletedTask;
        return Run(async () =>
        {
            unknownRequest = true;
            await controller.Request(chosen);
            unknownRequest = false;
        }, "Request unconfirmed. Check the latest scene status before trying again.");
    }

    internal Task Stop()
    {
        if (controller?.Last?.Session is not { } current) return Task.CompletedTask;
        if (polling)
        {
            pendingStop = current.SessionId;
            Notice("Waiting for controller contact. For immediate Stop, use each sender locally.");
            return Task.CompletedTask;
        }
        return Run(controller.Stop, "Stop unconfirmed. Check the hub and stop locally at every sender.");
    }

    private void UpdateChoice()
    {
        var selected = catalog.SelectedItem as Scene;
        request.IsEnabled = !working && selected != null && controller?.CanRequest(selected) == true;
        eligibility.Text = controller?.Connected == false ? "Waiting for a fresh catalog." :
            controller?.Last?.Stale == true ? "Access changed. Ask the administrator to review grants." :
            selected == null ? (choices.Length == 0 ? "No authorized scenes." : "Select a scene to continue.") :
            !selected.Available ? selected.UnavailableReason :
            "Each sender must approve or have a matching saved approval.";
    }

    private void Render()
    {
        var status = controller?.Last;
        var session = status?.Session;
        var online = controller?.Connected == true;
        enrollment.IsVisible = account == null;
        review.IsVisible = account != null && controller == null;
        scene.IsVisible = controller != null;
        enrollment.IsEnabled = review.IsEnabled = !working;
        leave.IsVisible = !AtRisk;
        remember.IsVisible = !saved && !AtRisk;
        stop.IsVisible = network.IsVisible = AtRisk;
        catalog.IsVisible = sceneLabel.IsVisible = request.IsVisible = eligibility.IsVisible = !AtRisk;
        remember.IsEnabled = leave.IsEnabled = !working && !AtRisk;
        forget.IsVisible = account == null;
        forget.IsEnabled = !working;
        stop.IsEnabled = (!working || polling) && session != null;
        exit.IsVisible = exitNote.IsVisible = AtRisk && confirmClose;
        if (!AtRisk) confirmClose = false;
        warning.IsVisible = !string.IsNullOrEmpty(warning.Text);
        contact.Text = controller == null ? (working ? "Checking…" : "Not connected") :
            online ? "Controller connected" : "Controller unconfirmed · Checking access";
        contact.Foreground = online ? Good : controller == null ? Cyan : Amber;
        if (account != null)
        {
            verification.Text = $"{account.Server}\n{account.Credential.Name}   ·   {account.Credential.InstallationId}";
            identity.Text = $"{account.Credential.Name}   /   Control only   ·   {(saved ? "Saved" : "In memory")}\n{account.Server}";
        }
        // Keep the last selection disabled while offline. A changed grant or
        // revision must never substitute a different scene under the pointer.
        Scene[] next = status?.Scenes ?? [];
        if (!choices.SequenceEqual(next))
        {
            var old = catalog.SelectedItem as Scene;
            choices = next;
            catalog.ItemsSource = choices;
            catalog.SelectedItem = firstCatalog && choices.Length == 1 ? choices[0] :
                choices.FirstOrDefault(x => x.SamePlan(old));
        }
        if (online) firstCatalog = false;
        catalog.IsEnabled = online && !AtRisk && choices.Length != 0;
        UpdateChoice();
        activity.Text = !online ? "Scene status unknown" : session == null ? "No active request" :
            session.State switch
            {
                "invited" => $"Awaiting approval · {controller!.SecondsLeft} s",
                "preparing" => "Preparing outputs",
                "routing" => "Checking routes",
                "live" => "Live · Routes confirmed",
                "stopping" => "Stopping · Awaiting HDMI checks",
                _ => "Check the controller"
            };
        activity.Foreground = !online || session?.State == "stopping" ? Amber : Good;
        details.IsVisible = session != null;
        details.Text = session == null ? "" : (online ? "" : "Last known request\n") + Describe(session);
        var indicator = controller == null ? Indicator.Idle :
            !online || session?.State == "stopping" || status?.Stale == true ? Indicator.Warning :
            session?.State == "live" ? Indicator.Live :
            session != null ? Indicator.Pending : Indicator.Connected;
        StatusChanged?.Invoke(controller == null ? "Not connected" : activity.Text!, stop.IsEnabled, indicator);
    }

    private string Describe(Session session)
    {
        var name = choices.FirstOrDefault(x => x.SceneId == session.SceneId)?.Name ?? session.SceneId;
        var rows = session.Destinations.Select(d =>
        {
            var pc = session.Participants.FirstOrDefault(p => p.ClientId == d.ClientId);
            var audio = pc?.Audio switch { true => ", system audio", false => ", silent", _ => "" };
            return $"{pc?.Name} ({pc?.Mode ?? pc?.Status}{audio}) → {d.Name} / {d.Port}" +
                   (d.Capture ? "  ·  RECORDING INPUT" : "");
        });
        return $"{name}   ·   Requested by {session.Requester}\n" + string.Join("\n", rows) +
               (string.IsNullOrEmpty(session.Reason) ? "" : "\n" + session.Reason);
    }
}
