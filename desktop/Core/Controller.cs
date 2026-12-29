namespace MatrixHub.Client;

internal sealed record ControlAccount(string Server, ControlPairing Credential);

internal interface IControlStore
{
    Task Save(ControlAccount account);
    Task<ControlAccount?> Load();
    Task Forget();
}

// Called on the desktop dispatcher. A failed command is reconciled by polling,
// never by replaying a request. Keep the last known id for explicit Stop.
internal sealed class Controller(Hub hub, ControlPairing credential, Func<long> now)
{
    private long deadline;
    private long review;
    public Status? Last { get; private set; }
    public bool Busy { get; private set; }
    public bool Connected => Last != null && now() < deadline;
    public int SecondsLeft => Connected ? SessionActions.SecondsLeft(now(), review) : 0;

    public Task Poll() => Exchange(new
    {
        action = "poll",
        capabilities = new
        {
            version = 1, modes = Array.Empty<string>(), OutputVerified = false,
            audio = "silent", permissions = Array.Empty<string>(), available = true
        }
    });

    public bool CanRequest(Scene scene) =>
        !Busy && Connected && Last is { Stale: false, Session: null } &&
        scene is { Available: true, Role: "control" } && Last.Scenes.Contains(scene);

    public Task Request(Scene scene)
    {
        if (!CanRequest(scene)) throw new InvalidOperationException("Refresh your authorized scenes.");
        return Exchange(SessionActions.Request(scene));
    }

    public Task Stop()
    {
        if (Last?.Session is not { } group) throw new InvalidOperationException("No known session.");
        return Exchange(new { action = "stop", group.SessionId });
    }

    private async Task Exchange(object action)
    {
        if (Busy) throw new InvalidOperationException("A controller action is pending.");
        Busy = true;
        var sent = now();
        try
        {
            var reply = await hub.SendControl(credential, action);
            var expires = sent + reply.LeaseSeconds * 1000L;
            if (now() >= expires) throw new InvalidOperationException("Expired controller reply.");
            deadline = expires;
            // Display the full invitation timer only while connected. Sender
            // approval still uses the shorter of the lease and invitation.
            review = sent + Math.Max(0, reply.InvitationMs ?? 0);
            Last = reply;
        }
        catch
        {
            deadline = long.MinValue;
            throw;
        }
        finally { Busy = false; }
    }
}
