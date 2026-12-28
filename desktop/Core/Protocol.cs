using System.Net;
using System.Net.Http.Json;
using System.Text.Json;

namespace MatrixHub.Client;

internal sealed record Port(string DeviceId, string PortId);
internal sealed record Pairing(string InstallationId, string ClientId, string Token, string Name, Port Source,
                               bool ControlOnly = false);
internal sealed record ControlPairing(string InstallationId, string ClientId, string Token, string Name,
                                      bool ControlOnly, int CapabilitiesVersion, Port? Source)
{
    public void Validate()
    {
        if (!ControlOnly || CapabilitiesVersion != 1 || Source != null ||
            new[] { InstallationId, ClientId, Token, Name }.Any(string.IsNullOrWhiteSpace))
            throw new InvalidOperationException("A control-only pairing is required.");
    }
    public override string ToString() => Name;
}
internal sealed record Scene(string SceneId, string Name, string Role, string Revision, string SetupRevision,
                             bool Available = true, string? UnavailableReason = null)
{
    public bool SamePlan(Scene? previous) => previous != null && SceneId == previous.SceneId &&
        Revision == previous.Revision && SetupRevision == previous.SetupRevision && Role == previous.Role;

    public override string ToString() => !Available ? $"{Name} - {UnavailableReason}" : $"{Name}   ·   {(Role == "send" ? "Send from this PC" : "Invite senders")}";
}
internal sealed record Participant(string ClientId, string Name, string Status, string? Mode, bool? Audio = null);
internal sealed record Receiver(string ClientId, string Name, string Port, bool Capture);
internal sealed record Session(string SessionId, string SceneId, string State, string Requester, string Scope,
                               Receiver[] Destinations, Participant[] Participants, string Reason, bool? SelfRequested)
{
    // A poll can be the first reply after a lost request. Unknown origin is never
    // permission to override the source selected on this computer.
    public bool AllowsSavedSource<T>(T saved, Func<T> local) where T : class
    {
        if (SelfRequested == false) return true;
        try { return SelfRequested == true && EqualityComparer<T>.Default.Equals(local(), saved); }
        catch (InvalidOperationException) { return false; }
    }

    // A restarted process must cancel its previous participation. Polls alone renew a lease.
    public bool RequiresStop(Session? approved, string clientId) =>
        State != "stopping" && approved?.SessionId != SessionId &&
        Participants.Any(p => p.ClientId == clientId && p.Status is "accepted" or "ready");

    public bool Permits(Session? approved, string clientId, string? source, bool armed, bool unlocked, long now, long deadline) =>
        approved != null && armed && unlocked && now < deadline && State is "preparing" or "routing" or "live" &&
        SessionId == approved.SessionId && SceneId == approved.SceneId && Scope == approved.Scope &&
        Requester == approved.Requester && Destinations.Length > 0 && Destinations.SequenceEqual(approved.Destinations) &&
        Participants.Select(p => p.ClientId).SequenceEqual(approved.Participants.Select(p => p.ClientId)) &&
        Participants.All(p => p.Status == "ready" || (State == "preparing" && p.Status == "accepted")) &&
        source is not null && Participants.SingleOrDefault(p => p.ClientId == clientId)?.Mode == source;
}
internal sealed record Status(string InstallationId, string ClientId, int LeaseSeconds, Scene[] Scenes,
                              Session? Session, bool Stale, int? InvitationMs = null,
                              bool ControlOnly = false, int CapabilitiesVersion = 0);
internal sealed record Envelope<T>(bool Success, T? Data, string? Error);

internal sealed class Hub : IDisposable
{
    private readonly HttpClient http;
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web)
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower
    };

    public static Uri Validate(string raw)
    {
        if (!Uri.TryCreate(raw, UriKind.Absolute, out var uri) || uri.UserInfo.Length != 0 ||
            uri.AbsolutePath != "/" || uri.Query.Length != 0 || uri.Fragment.Length != 0 ||
            !(uri.Scheme == "https" || (uri.Scheme == "http" &&
                IPAddress.TryParse(uri.Host.Trim('[', ']'), out var ip) && IPAddress.IsLoopback(ip))))
            throw new ArgumentException("Use the HTTPS address of the hub, or a numeric local loopback address.");
        return new Uri(uri, "/api/multi-matrix/computers/");
    }

    public Hub(string server, HttpMessageHandler? handler = null)
    {
        http = new HttpClient(handler ?? new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
        {
            BaseAddress = Validate(server),
            Timeout = TimeSpan.FromSeconds(6),
            MaxResponseContentBufferSize = 512 * 1024
        };
    }

    private async Task<T> Post<T>(string endpoint, object data, string? token = null) where T : class
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, endpoint);
        request.Content = new ByteArrayContent(JsonSerializer.SerializeToUtf8Bytes(data, Json));
        request.Content.Headers.ContentType = new("application/json");
        if (token != null) request.Headers.Add("X-Computer-Token", token);
        using var response = await http.SendAsync(request);
        if (response.StatusCode == HttpStatusCode.Unauthorized)
            throw new InvalidOperationException("Pairing refused or revoked. Check Computers on the hub.");
        var result = await response.Content.ReadFromJsonAsync<Envelope<T>>(Json);
        if (!response.IsSuccessStatusCode || result is not { Success: true, Data: not null })
            throw new InvalidOperationException(result?.Error ?? "Hub refused this request.");
        return result.Data;
    }

    public async Task<Pairing> Pair(string code)
    {
        var pair = await Post<Pairing>("pair", new { code });
        if (pair.ControlOnly || pair.Source == null ||
            new[] { pair.InstallationId, pair.ClientId, pair.Token, pair.Name, pair.Source.DeviceId,
                    pair.Source.PortId }.Any(string.IsNullOrWhiteSpace))
            throw new InvalidOperationException("A commissioned sender pairing is required.");
        return pair;
    }

    private sealed record Features(bool ControlOnly, int CapabilitiesVersion);

    public async Task<ControlPairing> PairControl(string code)
    {
        // Some older controllers ignore unknown fields. Never give them the code.
        var support = await Post<Features>("pair", new { action = "features" });
        if (support is not { ControlOnly: true, CapabilitiesVersion: 1 })
            throw new InvalidOperationException("Upgrade the controller for control-only access.");
        var credential = await Post<ControlPairing>("pair", new { code, ControlOnly = true });
        credential.Validate();
        return credential;
    }

    internal async Task<Status> SendControl(ControlPairing identity, object action)
    {
        identity.Validate();
        var reply = await Post<Status>("session", action, identity.Token);
        if (reply.InstallationId != identity.InstallationId || reply.ClientId != identity.ClientId ||
            !reply.ControlOnly || reply.CapabilitiesVersion != 1 || reply.LeaseSeconds is < 2 or > 15 ||
            reply.Scenes == null || reply.Scenes.Any(s => s is not { Role: "control" } ||
                string.IsNullOrWhiteSpace(s.SceneId) || string.IsNullOrWhiteSpace(s.Name)) ||
            reply.Session is { } group && (group.SelfRequested != true ||
                string.IsNullOrWhiteSpace(group.SessionId) ||
                group.Participants is not { Length: > 0 } || group.Destinations is not { Length: > 0 } ||
                group.Participants.Any(p => p == null || p.ClientId == identity.ClientId ||
                    group.State == "live" && (p.Status != "ready" || p.Mode == null)) ||
                group.Destinations.Any(d => d == null || !group.Participants.Any(p => p.ClientId == d.ClientId))))
            throw new InvalidOperationException("Control identity or permissions changed.");
        return reply;
    }

    public async Task<Status> Send(Pairing identity, object action)
    {
        var reply = await Post<Status>("session", action, identity.Token);
        if (reply.InstallationId != identity.InstallationId || reply.ClientId != identity.ClientId ||
            reply.ControlOnly || reply.LeaseSeconds is < 2 or > 15 || reply.Scenes is null)
            throw new InvalidOperationException("Controller identity or lease changed.");
        return reply;
    }

    public void Dispose() => http.Dispose();
}
