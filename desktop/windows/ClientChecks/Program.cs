using System.Net;
using System.Text.Json;
using MatrixHub.Client;
using MatrixHub.Display;

static void Check(bool truth)
{
    if (!truth) throw new Exception("Client contract mismatch");
}

foreach (var url in new[] { "http://example.org", "https://x/key", "https://name:password@example.org",
                            "https://x/?key", "file:///a", "http://localhost:8000" })
{
    try { Hub.Validate(url); throw new Exception("Expected invalid hub URL"); }
    catch (ArgumentException) { }
}
Check(Hub.Validate("https://example.org").AbsolutePath == "/api/multi-matrix/computers/");
Check(Hub.Validate("http://127.0.0.1:18100").Port == 18100);
var target = new Connector("adapter", 1, "monitor");
var timing = new DisplayTiming(target, 1, 1, 148500000, new(67500, 1), new(60, 1), 1920, 1080,
    2200, 1125, 1, 1, new(60, 1), 1);
var now = DateTimeOffset.UtcNow;
var selection = new Selection("extend", null, false, null);
var grant = new Approval("approved", selection, timing, now.AddDays(1));
Check(grant.Covers("approved", selection, timing, now));
Check(!grant.Covers("another", selection, timing, now));
Check(!grant.Covers("approved", selection with { Audio = true }, timing, now));
Check(!grant.Covers("approved", selection, timing, now.AddDays(1)));
Check(!grant.Covers("approved", selection, timing with { TotalWidth = 2222 }, now));
Check(!grant.Covers("approved", selection, timing with { Output = target with { Instance = 2 } }, now));
var profile = new Account("https://example.org", new("i", "c", "sample", "unit", new("pc", "out")),
    target, timing, new()) { Paused = true };
Check(JsonSerializer.Deserialize<Account>(JsonSerializer.Serialize(profile))!.Paused);

using var handler = new SimulatedHub();
using var client = new Hub("https://example.org", handler);
var identity = await client.Pair("sample-code");
Check(identity.Name == "Desk" && identity.Source.PortId == "out");
var status = await client.Send(identity, new { action = "poll" });
Check(status.Scenes.Single().SceneId == "games" && status.Session?.State == "invited");
Check(status.Session!.Participants.Single().Mode == null && status.Session.Destinations.Single().Capture);
var invited = status.Session;
var preparing = invited with { State = "preparing", Participants = [new("pc", "PC", "accepted", "extend")] };
bool MayEnable(Session s) => s.Permits(invited, "pc", "extend", true, true, 10, 20);
Check(!MayEnable(invited) && MayEnable(preparing));
Check(!MayEnable(preparing with { State = "live" }));
var live = preparing with { State = "live", Participants = [new("pc", "PC", "ready", "extend")] };
Check(MayEnable(live));
Check(!invited.RequiresStop(null, "pc") && !live.RequiresStop(invited, "pc"));
Check(preparing.RequiresStop(null, "pc") && live.RequiresStop(null, "pc"));
Check((live with { State = "routing" }).RequiresStop(null, "pc"));
Check(!(live with { State = "stopping" }).RequiresStop(null, "pc"));
Check(!live.RequiresStop(null, "requester"));
Check(!MayEnable(live with { Destinations = [new("pc", "other", "in", false)] }));
Check(!MayEnable(live with { Scope = "different" }));
Check(!MayEnable(live with { State = "stopping" }));
Check(!live.Permits(invited, "pc", "mirror", true, true, 10, 20));
Check(!live.Permits(invited, "pc", "extend", false, true, 10, 20));
Check(!live.Permits(invited, "pc", "extend", true, false, 10, 20));
Check(!live.Permits(invited, "pc", "extend", true, true, 20, 20));
Check(!live.Permits(null, "pc", "extend", true, true, 10, 20));
await client.Send(identity, new { action = "request", SceneId = "games", RequestId = "event" });
await client.StopAndConfirm(identity, "123");
Check(handler.Off == 1);
await client.StopAndConfirm(identity, "stale");
Check(handler.Off == 1);
foreach (var wrong in new[] { identity with { ClientId = "elsewhere" }, identity with { InstallationId = "other" } })
{
    try { await client.Send(wrong, new { action = "poll" }); throw new Exception("Accepted stale identity"); }
    catch (InvalidOperationException) { }
}
handler.Lease = 16;
try { await client.Send(identity, new { action = "poll" }); throw new Exception("Accepted long lease"); }
catch (InvalidOperationException) { }
Console.WriteLine("Client URL, scoped credentials, snake-case payload, participants, identity and lease checks passed.");

internal sealed class SimulatedHub : HttpMessageHandler
{
    public int Lease { get; set; } = 15;
    public int Off { get; private set; }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
    {
        using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(token));
        var uri = request.RequestUri!;
        if (uri.Query != "" || request.Method != HttpMethod.Post ||
            request.Content.Headers.ContentLength is not > 0) throw new Exception();
        if (uri.AbsolutePath.EndsWith("/pair"))
        {
            if (request.Headers.Contains("X-Computer-Token") ||
                body.RootElement.GetProperty("code").GetString() != "sample-code") throw new Exception();
            return Reply("""{"installation_id":"home","client_id":"pc","name":"Desk","token":"fake","source":{"device_id":"desk","port_id":"out"}}""");
        }
        if (!uri.AbsolutePath.EndsWith("/session") ||
            request.Headers.GetValues("X-Computer-Token").Single() != "fake") throw new Exception();
        var json = body.RootElement;
        var action = json.GetProperty("action").GetString();
        if (action == "off") Off++;
        if (json.GetProperty("action").GetString() == "request" &&
            (json.GetProperty("request_id").GetString() != "event" ||
             json.GetProperty("scene_id").GetString() != "games")) throw new Exception();
        return Reply("""
            {"installation_id":"home","client_id":"pc","lease_seconds":15,"stale":false,
             "scenes":[{"scene_id":"games","name":"Games","role":"send"}],
             "session":{"session_id":"123","scene_id":"games","state":"invited","scope":"approved",
             "requester":"User","destinations":[{"client_id":"pc","name":"Sink","port":"in","capture":true}],
             "participants":[{"client_id":"pc","name":"PC","status":"invited"}],"reason":""}}
            """.Replace(":15,", $":{Lease},").Replace("invited", action == "stop" ? "stopping" : "invited"));
    }

    private static HttpResponseMessage Reply(string data) => new(HttpStatusCode.OK)
    {
        Content = new StringContent("{\"success\":true,\"data\":" + data + ",\"error\":null}",
            System.Text.Encoding.UTF8, "application/json")
    };
}
