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
        UpdateOutputHint();
    }

    private void Connect(Account a)
    {
        requesterStopId = null;
        firstCatalog = true;
        received = stale = false;
        transientStatus = false;
        deadline = 0;
        account = a;
        hub = new Hub(a.Server);
        server.Text = a.Server;
        heading.Text = $"{a.Pair.Name}   ·   {a.Pair.Source.DeviceId} / {a.Pair.Source.PortId}";
        feed.Off(a.Output);
        armed = !a.Paused && local.Interactive() && unlocked;
        State(armed ? "Paired · HDMI off" : "Invitations paused · HDMI off");
        transientStatus = true;
    }

    private async Task Pair()
    {
        if (busy || account != null) return;
        bool submitted = false;
        busy = true;
        ControlsState();
        try
        {
            if (server.Text.Trim().Length == 0) throw new InvalidOperationException("Enter your controller URL.");
            if (code.Text.Trim().Length == 0) throw new InvalidOperationException("Enter the one-time code from Computers.");
            var target = (output.SelectedItem as MonitorItem)?.Target ??
                throw new InvalidOperationException("Choose your dedicated HDMI output.");
            var endpoint = server.Text.Trim();
            using var client = new Hub(endpoint);
            var timing = feed.Displays.CaptureTiming(target.Connector);
            submitted = true;
            var credential = await client.Pair(code.Text.Trim());
            code.Clear();
            if (IsDisposed || exiting) return;
            if (!local.Confirm(this, $"Installation {credential.InstallationId}\nPair {credential.Name} with {credential.Source.DeviceId} / " +
                $"{credential.Source.PortId}?\n\nWindows will disconnect {target.Name}, port {target.Connector.Instance}, " +
                "now and at sign-in. Only proceed with a dedicated connector. Keep private feeds physically isolated.",
                "Verify the connector"))
            {
                State("Code consumed. Revoke the unused pairing on the hub.");
                return;
            }
            if (feed.Displays.CaptureTiming(target.Connector) != timing)
                throw new InvalidOperationException("The selected connector or timing changed.");
            var a = new Account(endpoint, credential, target.Connector, timing, new());
            local.Save(a);
            Connect(a);
            RefreshDisplays();
        }
        catch (Exception error)
        {
            if (!IsDisposed) State("Pairing or output check failed. " + error.Message +
                (submitted && account == null
                    ? " The code may have been consumed. Check Computers, revoke any unused pairing and issue a new code."
                    : ""));
        }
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
    internal void Watch()
    {
        if (account == null || sick || feed.Uncertain) return;
        try
        {
            if ((feed.Enabled || feed.Arming || approvedSession != null) && (!unlocked || !local.Interactive()))
                throw new InvalidOperationException("Local desktop unavailable.");
            if (feed.Enabled)
            {
                if (!Permitted()) throw new InvalidOperationException("Sharing lease ended.");
                feed.Check();
            }
            else if (Environment.TickCount64 >= nextIdleCheck)
            {
                nextIdleCheck = Environment.TickCount64 + 1500;
                if (feed.Displays.Resolve(account.Output).Active)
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
        stopId ??= approvedSession?.SessionId ?? session?.SessionId ?? requesterStopId;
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
            if (feed.CaptureWarning != null)
            {
                Reveal();
                icon.ShowBalloonTip(5000, "Check local capture", feed.CaptureWarning, ToolTipIcon.Warning);
            }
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
            try { local.Save(account); }
            catch (Exception) { warning.Text = "Could not save pause. Revoke this PC on the hub before restarting."; }
        }
    }

    private async Task Consent(bool remember)
    {
        if (busy || session == null || account == null || !local.Interactive() || !unlocked)
        {
            State("Approval unavailable. Wait for a fresh invitation on the local desktop.");
            return;
        }
        var before = generation;
        var group = session;
        commandError.Text = "";
        busy = true;
        ControlsState();
        try
        {
            if (SessionActions.SecondsLeft(Environment.TickCount64, reviewDeadline) == 0)
            {
                await RefreshExpired(group);
                return;
            }
            if (group.State != "invited" || !armed || approvedSession != null ||
                !group.Participants.Any(p => p.ClientId == account.Pair.ClientId && p.Status == "invited"))
                throw new InvalidOperationException("This invitation is no longer available.");
            var source = Selected();
            var preview = feed.Preview(account.Output, source, account.Timing);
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
            var left = SessionActions.SecondsLeft(Environment.TickCount64, reviewDeadline);
            if (left == 0) { await RefreshExpired(group); return; }
            var question = $"Respond within {left} s. Late approval requires a fresh review.\n\n" +
                $"{Describe(group, scene)}\n\n{details}\n{preview.Width} × {preview.Height} at {preview.Refresh} " +
                $"({preview.Refresh.Numerator}/{preview.Refresh.Denominator} Hz)\n" +
                $"{audio}\n\n" + (keep ? "Allow automatic starts for this exact request for 24 hours?" : "Share once?");
            if (!local.Confirm(this, question, "Approve HDMI sharing") || IsDisposed) return;
            if (generation != before || !armed || session != group || !unlocked || !local.Interactive() ||
                (source.Mode == "window" && feed.Window?.MatchesSelection != true))
                throw new InvalidOperationException("Sharing conditions changed. Review a fresh invitation.");
            if (SessionActions.SecondsLeft(Environment.TickCount64, reviewDeadline) == 0)
            {
                await RefreshExpired(group);
                return;
            }
            if (keep) pendingApproval = new(group.Scope, source, preview.EffectiveTiming,
                DateTimeOffset.UtcNow.AddHours(24));
            Begin(group, preview, source);
            busy = false;
            await Exchange(Acceptance(group, source), "Approval");
        }
        catch (Exception error) { commandError.Text = error.Message; }
        finally { busy = false; if (!IsDisposed) ControlsState(); }
    }

    private async Task RefreshExpired(Session group)
    {
        expiredInvitation = group.SessionId;
        State("Consent expired. No approval sent. Refreshing the invitation…");
        busy = false;
        await Poll();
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

    internal async Task Poll()
    {
        if (busy || hub == null || account == null || exiting) return;
        bool verified = false;
        try
        {
            var target = feed.Displays.Resolve(account.Output);
            verified = target.Connector == account.Output && target.IsHdmi && target.Available &&
                       !target.Primary && !feed.Uncertain && target.Active == feed.Enabled;
            if (verified && feed.Enabled) feed.Check();
        }
        catch (Exception) { verified = false; }
        bool interactive;
        try { interactive = unlocked && local.Interactive(); }
        catch (Exception) { interactive = false; }
        if ((!interactive || !verified) && !feed.Uncertain && (feed.Enabled || feed.Arming || approvedSession != null))
        {
            StopLocal(interactive ? "HDMI status changed" : "Local desktop unavailable.");
            verified = false;
        }
        await Exchange(new
        {
            action = "poll",
            capabilities = new
            {
                version = 1, modes = new[] { "extend", "mirror", "window" },
                OutputVerified = verified, audio = "system_optional", permissions = Array.Empty<string>(),
                available = armed && interactive && feed.CaptureWarning == null
            }
        });
    }

    private bool transientStatus;
    private bool firstCatalog = true;

    private async Task Exchange(object request, string? command = null)
    {
        if (busy || account == null || hub == null) return;
        if (command != null) commandError.Text = "";
        var epoch = generation;
        busy = true;
        ControlsState();
        try
        {
            // Follow a bounded number of phase transitions. No automatic request or switch retry.
            for (int turn = 0; turn < 4; turn++)
            {
                long sent = Environment.TickCount64;
                var reply = await hub.Send(account.Pair, request);
                if (generation != epoch || IsDisposed) return;
                deadline = sent + reply.LeaseSeconds * 1000L;
                reviewDeadline = SessionActions.ReviewDeadline(sent, deadline, reply.InvitationMs);
                if (deadline <= Environment.TickCount64) throw new InvalidOperationException("Expired reply.");
                received = true;
                stale = reply.Stale;
                var next = HandleStatus(reply);
                if (next == null) return;
                request = next;
            }
        }
        catch (Exception error)
        {
            if (generation != epoch || IsDisposed) return;
            if (feed.Enabled || feed.Arming || approvedSession != null) StopLocal(error.Message);
            received = true;
            session = null;
            deadline = 0;
            scenes.Items.Clear();
            ReportExchangeError(command, error.Message);
        }
        finally { busy = false; if (!IsDisposed) ControlsState(); }
    }

    private void ReportExchangeError(string? command, string message)
    {
        // A successful poll replaces the connection note. Only a new action dismisses
        // a failed command. Never overwrite StopLocal's independent safety warning.
        if (command != null) commandError.Text = $"{command} unconfirmed. {message}";
        info.Text = command == null ? $"Unable to verify the session. Refreshing… {message}"
                                    : "Checking the session with the controller…";
        if (transientStatus) state.Text = "";
    }

    private static string Describe(Session g, Scene? scene) =>
        $"{g.Requester} requested {scene?.Name ?? g.SceneId} · {g.State}\n" +
        string.Join("\n", g.Destinations.Select(d => $"{g.Participants.Single(p => p.ClientId == d.ClientId).Name} → " +
            $"{d.Name} / {d.Port}" + (d.Capture ? " [RECORDING INPUT]" : ""))) +
        (string.IsNullOrEmpty(g.Reason) ? "" : $"\n{g.Reason}");

    private object? HandleStatus(Status reply)
    {
        var a = account!;
        var previous = scenes.SelectedItem as Scene;
        if (!reply.Scenes.SequenceEqual(scenes.Items.Cast<Scene>()))
        {
            scenes.Items.Clear();
            scenes.Items.AddRange(reply.Scenes);
            if (reply.Scenes.Length > 0)
                scenes.SelectedIndex = firstCatalog && reply.Scenes.Length == 1 ? 0 :
                    Array.FindIndex(reply.Scenes, s => s.SamePlan(previous));
        }
        firstCatalog = false;
        var g = session = reply.Session;
        requesterStopId = g?.SelfRequested == true ? g.SessionId : null;
        if (approvedSession != null && (g?.SessionId != approvedSession.SessionId || reply.Stale))
        {
            StopLocal("Approval no longer current");
            return null;
        }
        if (stopId != null && g?.SessionId != stopId) stopId = null;
        if (g == null)
        {
            if (transientStatus && !feed.Uncertain && feed.CaptureWarning == null)
            {
                state.Text = "";
                transientStatus = false;
            }
            info.Text = reply.Stale ? "Grants changed. Ask the hub operator to review access." :
                armed ? "Choose a scene. Other senders will receive an invitation." : "Invitations paused.";
            return null;
        }
        var scene = reply.Scenes.SingleOrDefault(s => s.SceneId == g.SceneId);
        var member = g.Participants.SingleOrDefault(p => p.ClientId == a.Pair.ClientId);
        info.Text = Describe(g, scene);
        if (g.State == "stopping")
        {
            if (feed.Uncertain) return null;
            if (feed.Enabled || feed.Arming || approvedSession != null) { StopLocal("Stop requested"); return null; }
            if (member == null) return null;
            int epoch = generation;
            if (!feed.ConfirmOff(a.Output, () => epoch == generation && ReferenceEquals(a, account), feed.Displays.Resolve))
            {
                State("CHECK HDMI NOW · Verify the cable and stop again.");
                Reveal();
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
            string? failed = null;
            if (expiredInvitation != g.SessionId && a.Approvals.TryGetValue(g.Scope, out var known) &&
                known.Selection.Mode is "extend" or "mirror" &&
                g.AllowsSavedSource(known.Selection, Selected) &&
                known.Until > DateTimeOffset.UtcNow && local.Interactive())
            {
                var plan = savedPreview.Try(g, known, () => feed.Preview(a.Output, known.Selection, a.Timing, known.Color));
                if (plan != null && Environment.TickCount64 < reviewDeadline)
                {
                    Begin(g, plan, known.Selection);
                    return Acceptance(g, known.Selection);
                }
                failed = savedPreview.Error;
            }
            if (!Visible) Reveal();
            if (failed != null) info.Text += $"\nSaved approval unavailable · {failed}";
            State("Invitation · choose a source or stop to decline");
            transientStatus = true;
            return null;
        }
        if (approvedSession?.SessionId != g.SessionId) throw new InvalidOperationException("Local approval missing.");
        if (g.State == "invited") return null;
        if (!Permitted() || !local.Interactive()) throw new InvalidOperationException("Session unavailable.");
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
            if (!Permitted()) return null;
            var ready = SessionActions.Ready(g, member.Mode, feed.Check, () => local.Interactive() && Permitted(),
                () => feed.WindowReady);
            if (ready == null) return null;
            readySent = true;
            return ready;
        }
        if (g.State == "live")
        {
            if (!readySent) throw new InvalidOperationException("Unexpected route confirmation.");
            if (!Permitted() || !feed.Enabled || feed.Uncertain) throw new InvalidOperationException("Output not ready.");
            feed.Check();
            if (pendingApproval is Approval approved)
            {
                a.Approvals[approved.Scope] = approved with { Color = feed.Color };
                local.Save(a);
                pendingApproval = null;
            }
            State("LIVE · " + scene.Name + " · " + feed.Signal);
        }
        return null;
    }

}
