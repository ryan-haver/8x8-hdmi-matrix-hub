using MatrixHub.Display;

namespace MatrixHub.Client;

internal static class SessionActions
{
    // Always resume on the tray thread for local verification. A timeout on the
    // stop request must not leave a continuation able to issue a late "off".
    public static async Task<bool> StopForExit(Hub hub, Pairing identity, string id, Func<bool> verifyOff)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        try
        {
            var reply = await hub.Send(identity, new { action = "stop", SessionId = id }).WaitAsync(timeout.Token);
            if (reply.Session is { State: "stopping" } g && g.SessionId == id &&
                g.Participants.Any(p => p.ClientId == identity.ClientId && p.Status != "off"))
            {
                if (!verifyOff()) return false;
                if (!timeout.IsCancellationRequested)
                    await hub.Send(identity, new { action = "off", SessionId = id }).WaitAsync(timeout.Token);
            }
        }
        catch (Exception) { /* A lost reply cannot substitute for a local observation. */ }
        return verifyOff();
    }

    public static object? Ready(Session group, string? mode, Action checkFeed, Func<bool> permitted, Func<bool> windowReady)
    {
        if (mode == "window" && !windowReady()) return null; // waiting for the first frame
        checkFeed();
        if (!permitted()) throw new InvalidOperationException("Preparation expired.");
        if (mode == "window" && !windowReady())
            throw new InvalidOperationException("The selected window changed or its frame expired.");
        return new { action = "ready", group.SessionId, SourceActive = true };
    }

    public static long ReviewDeadline(long sent, long lease, int? invitationMs) =>
        invitationMs is int remaining ? Math.Min(lease, sent + Math.Max(0, remaining)) : lease;

    public static int SecondsLeft(long now, long deadline) =>
        now >= deadline ? 0 : (int)((deadline - now + 999) / 1000);

    public static bool CanChoose(bool busy, long now, long deadline) => !busy && now < deadline;
}

// Never let a failed automatic preview hide the invitation or retry behind a
// manual choice on the next poll. A new invitation can try the saved grant.
internal sealed class SavedPreview
{
    private string? failedSession;
    public string? Error { get; private set; }

    public DisplayPlan? Try(Session session, Approval approval, Func<DisplayPlan> preview)
    {
        if (failedSession == session.SessionId) return null;
        Error = null;
        try
        {
            var plan = preview();
            if (approval.Covers(session.Scope, approval.Selection, plan.EffectiveTiming, DateTimeOffset.UtcNow))
                return plan;
            Error = "The saved approval no longer matches the display timing or color.";
        }
        catch (Exception error) { Error = error.Message; }
        failedSession = session.SessionId;
        return null;
    }
}
