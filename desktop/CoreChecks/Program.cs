using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using MatrixHub.Client;

static void Check(bool condition)
{
    if (!condition) throw new Exception("Desktop contract failed.");
}

static async Task Refused(Func<Task> command)
{
    try { await command(); }
    catch (InvalidOperationException) { return; }
    throw new Exception("An unsafe action was accepted.");
}

if (args is ["--loopback", var port])
{
    using var client = new Hub($"http://127.0.0.1:{ushort.Parse(port)}");
    var control = await client.PairControl(Console.ReadLine() ?? throw new InvalidDataException());
    var remote = new Controller(client, control, () => Environment.TickCount64);
    await remote.Poll();
    await remote.Request(remote.Last!.Scenes.Single());
    await remote.Poll();
    Check(remote.Last.Session is { State: "invited", SelfRequested: true });
    await remote.Stop();
    await remote.Poll();
    Check(remote.Last.Session == null);
    Console.WriteLine("Control loopback passed.");
    return;
}

var transport = new Script();
using var hub = new Hub("https://hub.example", transport);
transport.Replies.Enqueue(new { });
await Refused(() => hub.PairControl("never-send"));
Check(transport.Bodies.Count == 1 && !transport.Bodies[0].Contains("never-send"));
var id = new ControlPairing("hub", "control", "sample", "Console", true, 1, null);
transport.Replies.Enqueue(id);
await Refused(() => hub.Pair("test"));
transport.Replies.Enqueue(new { control_only = true, capabilities_version = 1 });
transport.Replies.Enqueue(id);
var identity = await hub.PairControl("test");
Check(identity == id);
long now = 100;
var app = new Controller(hub, identity, () => now);
var scene = new Scene("desk", "Desk", "control", "r1", "s1");
var status = new Status("hub", "control", 10, [scene], null, false, null, true, 1);
transport.Replies.Enqueue(status);
await app.Poll();
Check(app.CanRequest(scene) && !app.CanRequest(scene with { Revision = "r2" }));
Check(transport.Bodies.Last().Contains("\"output_verified\":false"));
now += 10000;
await Refused(() => app.Request(scene));
foreach (var invalid in new[] { status with { ControlOnly = false }, status with { CapabilitiesVersion = 2 },
    status with { ClientId = "other" }, status with { Scenes = [scene with { Role = "send" }] } })
{
    transport.Replies.Enqueue(invalid);
    await Refused(app.Poll);
    Check(!app.Connected);
}
transport.Replies.Enqueue(status);
await app.Poll();
try { await app.Request(scene); throw new Exception("Expected lost reply."); }
catch (HttpRequestException) { Check(!app.CanRequest(scene)); }
var session = new Session("group", "desk", "invited", "Console", "scope",
    [new("sender", "Screen", "in", true)], [new("sender", "PC", "invited", null)], "", true);
transport.Replies.Enqueue(status with { Session = session, InvitationMs = 1500 });
await app.Poll();
Check(!app.CanRequest(scene) && app.SecondsLeft == 2);
Check(transport.Bodies.Count(x => x.Contains("\"action\":\"request\"")) == 1);
// An expired idle reply must not erase the last known Stop target.
transport.Replies.Enqueue(status);
transport.OnSend = () => now += 10000;
await Refused(app.Poll);
transport.OnSend = null;
Check(!app.Connected && app.Last?.Session?.SessionId == session.SessionId);
transport.Replies.Enqueue(status);
await app.Stop();
Check(transport.Bodies.Last().Contains("\"session_id\":\"group\""));
Check(app.CanRequest(scene));
Check(!session.AllowsSavedSource("mirror", () => "window"));
Check(!session.Permits(session, "sender", "window", true, true, now, now));
Check(SessionActions.Ready(session, "window", () => throw new Exception(), () => true, () => false) == null);
Console.WriteLine("Portable contract passed.");

sealed class Script : HttpMessageHandler
{
    public Queue<object> Replies { get; } = new();
    public List<string> Bodies { get; } = [];
    public Action? OnSend { get; set; }
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
    {
        Bodies.Add(await request.Content!.ReadAsStringAsync(token));
        OnSend?.Invoke();
        if (!Replies.TryDequeue(out var data)) throw new HttpRequestException();
        return new(HttpStatusCode.OK)
        {
            Content = JsonContent.Create(new { success = true, data },
                options: new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower })
        };
    }
}
