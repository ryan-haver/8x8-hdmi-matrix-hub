using System.Net;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text.Json;
using MatrixHub.Display;

namespace MatrixHub.Client;

internal sealed record Port(string DeviceId, string PortId);
internal sealed record Pairing(string InstallationId, string ClientId, string Token, string Name, Port Source);
internal sealed record Scene(string SceneId, string Name, string Role, string Revision, string SetupRevision)
{
    public override string ToString() => $"{Name}   ·   {(Role == "send" ? "Send from this PC" : "Invite senders")}";
}
internal sealed record Participant(string ClientId, string Name, string Status, string? Mode);
internal sealed record Receiver(string ClientId, string Name, string Port, bool Capture);
internal sealed record Session(string SessionId, string SceneId, string State, string Requester, string Scope,
                               Receiver[] Destinations, Participant[] Participants, string Reason, bool? SelfRequested)
{
    // A poll can be the first reply after a lost request. Unknown origin is never
    // permission to override the source selected on this computer.
    public bool AllowsSavedSource(Selection saved, Func<Selection> local)
    {
        if (SelfRequested == false) return true;
        try { return SelfRequested == true && local() == saved; }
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
                              Session? Session, bool Stale);
internal sealed record Envelope<T>(bool Success, T? Data, string? Error);
internal sealed record Selection(string Mode, Connector? Mirror, bool Audio, string? WindowKey);
internal sealed record Approval(string Scope, Selection Selection, DisplayTiming Timing,
                                DateTimeOffset Until, DisplayColor? Color = null)
{
    public bool Covers(string scope, Selection source, DisplayTiming timing, DateTimeOffset now) =>
        Color != null && Scope == scope && Selection == source && Until > now && Timing == timing &&
        source.Mode is "extend" or "mirror";
}

internal sealed record Account(string Server, Pairing Pair, Connector Output, DisplayTiming? Timing, Dictionary<string, Approval> Approvals)
{
    public bool Paused { get; set; }
    private static readonly string Folder = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MatrixHub", "Desktop");
    private static readonly string FilePath = Path.Combine(Folder, "account.bin");

    public static Account? Load()
    {
        if (!File.Exists(FilePath)) return null;
        var bytes = ProtectedData.Unprotect(File.ReadAllBytes(FilePath), null, DataProtectionScope.CurrentUser);
        try { return JsonSerializer.Deserialize<Account>(bytes) ?? throw new InvalidDataException(); }
        finally { CryptographicOperations.ZeroMemory(bytes); }
    }

    public void Save()
    {
        Directory.CreateDirectory(Folder);
        var data = JsonSerializer.SerializeToUtf8Bytes(this);
        var staging = FilePath + ".new";
        try
        {
            File.WriteAllBytes(staging, ProtectedData.Protect(data, null, DataProtectionScope.CurrentUser));
            File.Move(staging, FilePath, true);
        }
        finally
        {
            CryptographicOperations.ZeroMemory(data);
            File.Delete(staging);
        }
    }

    public static void Forget()
    {
        File.Delete(FilePath);
        File.Delete(FilePath + ".new");
    }
}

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

    public Task<Pairing> Pair(string code) => Post<Pairing>("pair", new { code });

    public async Task<Status> Send(Pairing identity, object action)
    {
        var reply = await Post<Status>("session", action, identity.Token);
        if (reply.InstallationId != identity.InstallationId || reply.ClientId != identity.ClientId ||
            reply.LeaseSeconds is < 2 or > 15 || reply.Scenes is null)
            throw new InvalidOperationException("Controller identity or lease changed.");
        return reply;
    }

    public async Task StopAndConfirm(Pairing identity, string id)
    {
        var reply = await Send(identity, new { action = "stop", SessionId = id });
        if (reply.Session is { State: "stopping" } g && g.SessionId == id &&
            g.Participants.Any(p => p.ClientId == identity.ClientId && p.Status != "off"))
            await Send(identity, new { action = "off", SessionId = id });
    }

    public void Dispose() => http.Dispose();
}
