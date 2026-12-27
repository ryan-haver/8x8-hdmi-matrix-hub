using MatrixHub.Display;

namespace MatrixHub.Client;

internal sealed partial class Tray
{
    private void RefreshDisplays()
    {
        var devices = feed.Displays.List();
        output.Items.Clear();
        mirror.Items.Clear();
        foreach (var d in devices.Where(d => d.Available && d.Connector.Complete))
        {
            var item = new MonitorItem(d);
            if (d.IsHdmi && !d.Primary) output.Items.Add(item);
            if (account?.Output == d.Connector) output.SelectedItem = item;
            else if (d.Active) mirror.Items.Add(item);
        }
        if (mirror.Items.Count > 0) mirror.SelectedIndex = 0;
        if (account != null) account.Output.Resolve(devices);
    }

    private void Connect(Account a)
    {
        account = a;
        hub = new Hub(a.Server);
        server.Text = a.Server;
        heading.Text = $"{a.Pair.Name}   ·   {a.Pair.Source.DeviceId} / {a.Pair.Source.PortId}";
        feed.Off(a.Output);
        armed = !a.Paused && Interactive() && unlocked;
        State(armed ? "Paired · HDMI off" : "Invitations paused · HDMI off");
    }

    private async Task Pair()
    {
        if (busy || account != null) return;
        busy = true;
        ControlsState();
        try
        {
            var target = (output.SelectedItem as MonitorItem)?.Target ??
                throw new InvalidOperationException("Choose your dedicated HDMI output.");
            var endpoint = server.Text.Trim();
            using var client = new Hub(endpoint);
            var credential = await client.Pair(code.Text.Trim());
            code.Clear();
            if (IsDisposed || exiting) return;
            if (MessageBox.Show(this, $"Installation {credential.InstallationId}\nPair {credential.Name} with {credential.Source.DeviceId} / " +
                $"{credential.Source.PortId}?\n\nWindows will disconnect {target.Name}, port {target.Connector.Instance}, " +
                "now and at sign-in. Only proceed with a dedicated connector. Keep private feeds physically isolated.",
                "Verify the connector", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                MessageBoxDefaultButton.Button2) != DialogResult.Yes)
            {
                State("Code consumed. Revoke the unused pairing on the hub.");
                return;
            }
            var a = new Account(endpoint, credential, target.Connector, feed.Displays.CaptureTiming(target.Connector), new());
            a.Save();
            Connect(a);
            RefreshDisplays();
        }
        catch (Exception error) { if (!IsDisposed) State("Pairing or output check failed. " + error.Message); }
        finally { busy = false; if (!IsDisposed) ControlsState(); }
    }

    private Selection Selected() => mode.SelectedIndex switch
    {
        0 => new("extend", null, sound.Checked, null),
        1 when mirror.SelectedItem is MonitorItem selected => new("mirror", selected.Target.Connector, sound.Checked, null),
        2 when feed.WindowKey != null => new("window", null, false, feed.WindowKey),
        _ => throw new InvalidOperationException("Choose a local source first.")
    };

    private bool Permitted() => account != null && session?.Permits(approvedSession, account.Pair.ClientId,
        feed.SourceMode, armed, unlocked, Environment.TickCount64, deadline) == true;

    private long nextIdleCheck;
    private void Watch()
    {
        if (account == null || sick || feed.Uncertain) return;
        try
        {
            if (feed.Enabled)
            {
                if (!Permitted()) throw new InvalidOperationException("Sharing lease ended.");
                feed.Check();
            }
            else if (Environment.TickCount64 >= nextIdleCheck)
            {
                nextIdleCheck = Environment.TickCount64 + 1500;
                if (account.Output.Resolve(feed.Displays.List()).Active)
                    throw new InvalidOperationException("Unexpected activation while idle");
            }
            if (approvedSession != null && Environment.TickCount64 >= deadline)
                throw new InvalidOperationException("Sharing lease ended.");
        }
        catch (Exception error) { StopLocal(error.Message); }
    }

    private bool StopLocal(string reason)
    {
        if (sick) return false;
        generation++;
        armed = false;
        pendingApproval = null;
        stopId ??= approvedSession?.SessionId ?? session?.SessionId;
        approvedSession = null;
        readySent = false;
        if (account == null) return true;
        sick = true;
        try
        {
            feed.Off(account.Output);
            feed.DiscardWindow();
            window.Text = "";
            State($"HDMI off · {reason}");
            return true;
        }
        catch (Exception error)
        {
            State("CHECK HDMI NOW · " + error.Message);
            icon.ShowBalloonTip(5000, "Verify the cable", "Output could still be active.", ToolTipIcon.Error);
            return false;
        }
        finally
        {
            sick = false;
            account.Paused = true;
            try { account.Save(); }
            catch (Exception) { warning.Text = "Could not save pause. Revoke this PC on the hub before restarting."; }
        }
    }

    private async Task Consent(bool remember)
    {
        if (busy || session == null || !accept.Enabled || account == null || !Interactive() || !unlocked ||
            Environment.TickCount64 >= deadline) return;
        try
        {
            var source = Selected();
            var preview = feed.Preview(account.Output, source, account.Timing);
            var before = generation;
            var group = session;
            var audio = source.Audio ? "All HDMI system audio permitted" : "Requires silent HDMI";
            var details = source.Mode switch
            {
                "window" => $"Window: {feed.Window!.LocalName}\nA presenter crash could expose the HDMI desktop. " +
                            "Only use a dedicated nonprivate desktop with external isolation.",
                "mirror" => $"Mirror: {mirror.Text}. Everything on the display can be seen.",
                _ => "Everything on the extended display can be seen."
            };
            var keep = remember && source.Mode != "window";
            var scene = scenes.Items.Cast<Scene>().Single(s => s.SceneId == group.SceneId && s.Role == "send");
            var question = $"{Describe(group, scene)}\n\n{details}\n{preview.Width} × {preview.Height} at {preview.Refresh} " +
                $"({preview.Refresh.Numerator}/{preview.Refresh.Denominator} Hz)\n" +
                $"{audio}\n\n" + (keep ? "Allow automatic starts for this exact request for 24 hours?" : "Share once?");
            busy = true;
            bool yes;
            try
            {
                yes = MessageBox.Show(this, question, "Approve HDMI sharing", MessageBoxButtons.YesNo,
                    MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes;
            }
            finally { busy = false; }
            if (!yes || generation != before || !armed || session != group || !Interactive() ||
                Environment.TickCount64 >= deadline || (source.Mode == "window" && feed.Window?.MatchesSelection != true)) return;
            if (keep) pendingApproval = new(group.Scope, source, preview.EffectiveTiming,
                DateTimeOffset.UtcNow.AddHours(24));
            Begin(group, preview, source);
            await Exchange(Acceptance(group, source));
        }
        catch (Exception error) { State(error.Message); }
    }

    private void Begin(Session group, DisplayPlan plan, Selection source)
    {
        approvedSession = group;
        readySent = false;
        feed.Arm(plan, source);
        State("Waiting for participants · HDMI off");
    }

    private static object Acceptance(Session group, Selection source) => new
    {
        action = "accept", group.SessionId, group.Scope, source.Mode, source.Audio
    };

    private async Task Poll()
    {
        if (busy || hub == null || exiting) return;
        await Exchange(new { action = "poll" });
    }

    private async Task Exchange(object request)
    {
        if (busy || account == null || hub == null) return;
        var epoch = generation;
        busy = true;
        try
        {
            // Follow a bounded number of phase transitions. No automatic request or switch retry.
            for (int turn = 0; turn < 4; turn++)
            {
                long sent = Environment.TickCount64;
                var reply = await hub.Send(account.Pair, request);
                if (generation != epoch || IsDisposed) return;
                deadline = sent + reply.LeaseSeconds * 1000L;
                if (deadline <= Environment.TickCount64) throw new InvalidOperationException("Expired reply.");
                var next = HandleStatus(reply);
                if (next == null) return;
                request = next;
            }
        }
        catch (Exception error)
        {
            if (generation != epoch || IsDisposed) return;
            if (feed.Enabled || feed.Arming || approvedSession != null) StopLocal(error.Message);
            session = null;
            deadline = 0;
            scenes.Items.Clear();
            info.Text = "Unable to verify the session. Refreshing…";
            State(feed.Uncertain ? "CHECK HDMI NOW" : error.Message);
        }
        finally { busy = false; if (!IsDisposed) ControlsState(); }
    }

    private static string Describe(Session g, Scene? scene) =>
        $"{g.Requester} requested {scene?.Name ?? g.SceneId} · {g.State}\n" +
        string.Join("\n", g.Destinations.Select(d => $"{g.Participants.Single(p => p.ClientId == d.ClientId).Name} → " +
            $"{d.Name} / {d.Port}" + (d.Capture ? " [RECORDING INPUT]" : ""))) +
        (string.IsNullOrEmpty(g.Reason) ? "" : $"\n{g.Reason}");

    private object? HandleStatus(Status reply)
    {
        var a = account!;
        var previous = (scenes.SelectedItem as Scene)?.SceneId;
        if (!reply.Scenes.SequenceEqual(scenes.Items.Cast<Scene>()))
        {
            scenes.Items.Clear();
            scenes.Items.AddRange(reply.Scenes);
            if (reply.Scenes.Length > 0)
                scenes.SelectedIndex = Math.Max(0, Array.FindIndex(reply.Scenes, s => s.SceneId == previous));
        }
        var g = session = reply.Session;
        if (approvedSession != null && (g?.SessionId != approvedSession.SessionId || reply.Stale))
        {
            StopLocal("Approval no longer current");
            return null;
        }
        if (stopId != null && g?.SessionId != stopId) stopId = null;
        if (g == null)
        {
            info.Text = reply.Stale ? "Grants changed. Ask the hub operator to review access." :
                armed ? "Choose a scene. Other senders will receive an invitation." : "Invitations paused.";
            return null;
        }
        var scene = reply.Scenes.SingleOrDefault(s => s.SceneId == g.SceneId);
        var member = g.Participants.SingleOrDefault(p => p.ClientId == a.Pair.ClientId);
        info.Text = Describe(g, scene);
        if (g.State == "stopping")
        {
            if (feed.Enabled || feed.Arming || approvedSession != null) { StopLocal("Stop requested"); return null; }
            if (member == null || feed.Uncertain) return null;
            if (a.Output.Resolve(feed.Displays.List()).Active)
            {
                StopLocal("Verifying output");
                return null;
            }
            return member.Status == "off" ? null : new { action = "off", g.SessionId };
        }
        if (g.RequiresStop(approvedSession, a.Pair.ClientId) && stopId != g.SessionId)
            StopLocal("Session lost its local approval");
        if (!armed || !unlocked || stopId == g.SessionId || reply.Stale)
            return new { action = "stop", g.SessionId };
        if (member == null) return null;
        if (scene?.Role != "send") throw new InvalidOperationException("Unrecognized sender role.");
        if (g.State == "invited" && member.Status == "invited" && approvedSession == null)
        {
            if (a.Approvals.TryGetValue(g.Scope, out var known) && known.Selection.Mode is "extend" or "mirror" &&
                g.AllowsSavedSource(known.Selection, Selected) &&
                known.Until > DateTimeOffset.UtcNow && Interactive())
            {
                var plan = feed.Preview(a.Output, known.Selection, a.Timing, known.Color);
                if (known.Covers(g.Scope, known.Selection, plan.EffectiveTiming, DateTimeOffset.UtcNow))
                {
                    Begin(g, plan, known.Selection);
                    return Acceptance(g, known.Selection);
                }
            }
            if (!Visible) Reveal();
            State("Invitation · choose a source or stop to decline");
            return null;
        }
        if (approvedSession?.SessionId != g.SessionId) throw new InvalidOperationException("Local approval missing.");
        if (g.State == "invited") return null;
        if (!Permitted() || !Interactive()) throw new InvalidOperationException("Session unavailable.");
        if (g.State == "preparing" && member.Status == "accepted" && !readySent)
        {
            if (member.Mode != feed.SourceMode) throw new InvalidOperationException("Source mode changed.");
            if (feed.Arming)
            {
                State("Preparing · activating HDMI behind isolated routes");
                feed.Enable(Permitted, message => StopLocal(message));
                if (feed.Uncertain || !Permitted()) return null;
                if (feed.Enabled) State("Preparing · HDMI on · waiting for routing");
            }
            if (!Permitted() || (member.Mode == "window" && !feed.WindowReady)) return null;
            feed.Check();
            if (!Permitted() || !Interactive()) throw new InvalidOperationException("Preparation expired.");
            readySent = true;
            return new { action = "ready", g.SessionId, SourceActive = true };
        }
        if (g.State == "live")
        {
            if (!readySent) throw new InvalidOperationException("Unexpected route confirmation.");
            if (!Permitted() || !feed.Enabled || feed.Uncertain) throw new InvalidOperationException("Output not ready.");
            feed.Check();
            if (pendingApproval is Approval approved)
            {
                a.Approvals[approved.Scope] = approved with { Color = feed.Color };
                a.Save();
                pendingApproval = null;
            }
            State("LIVE · " + scene.Name + " · " + feed.Signal);
        }
        return null;
    }

}
