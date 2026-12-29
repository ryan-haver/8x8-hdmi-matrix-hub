namespace MatrixHub.Client;

internal static class SessionActions
{
    public static object Request(Scene scene) => new
    {
        action = "request", scene.SceneId, scene.Revision, scene.SetupRevision,
        RequestId = Guid.NewGuid().ToString("N")
    };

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
