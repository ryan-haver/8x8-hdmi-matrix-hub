using System.Net;
using System.Text.Json;
using MatrixHub.Client;
using MatrixHub.Display;

static void Check(bool truth)
{
    if (!truth) throw new Exception("Client contract mismatch");
}

if (args is ["--render", var sample, var width])
{
    WindowChecks.Render(sample, int.Parse(width));
    return;
}

WindowChecks.VerifyStatus();

if (args is ["--sender-ui", var portNumber, var scenario])
{
    try { SenderExercise.Run(ushort.Parse(portNumber), scenario); }
    catch (Exception e)
    {
        Console.Error.WriteLine(e.GetBaseException().Message);
        Environment.ExitCode = 1;
    }
    return;
}

// Only the simulator fixture may supply a one-time code on stdin. No tray,
// display calls, local account or startup registration are involved.
if (args is ["--simulator", var rawPort])
{
    using var smoke = new Hub($"http://127.0.0.1:{ushort.Parse(rawPort)}");
    var pc = await smoke.Pair(Console.ReadLine() ?? throw new InvalidDataException());
    var poll = await smoke.Send(pc, new { action = "poll" });
    var desk = poll.Scenes.Single();
    Check(desk.SceneId == "desk" && desk.Role == "send");
    var requested = await smoke.Send(pc, new { action = "request", desk.SceneId, desk.Revision, desk.SetupRevision,
        RequestId = Guid.NewGuid().ToString("N") });
    var group = requested.Session!;
    var recovered = (await smoke.Send(pc, new { action = "poll" })).Session!;
    Check(recovered.SelfRequested == true && recovered.SessionId == group.SessionId);
    Check(!recovered.AllowsSavedSource(new Selection("mirror", null, true, null), () => new("window", null, false, "window")));
    Check(group.State == "invited" && group.Destinations.Single().ClientId == pc.ClientId);
    var accepted = await smoke.Send(pc, new { action = "accept", group.SessionId, group.Scope, mode = "extend", audio = false });
    Check(accepted.Session!.Permits(group, pc.ClientId, "extend", true, true, 1, 2));
    var next = await smoke.Send(pc, new { action = "ready", group.SessionId, SourceActive = true });
    for (int i = 0; i < 80 && next.Session?.State == "routing"; i++)
    {
        await Task.Delay(50);
        next = await smoke.Send(pc, new { action = "poll" });
    }
    Check(next.Session?.State == "live" && next.Session.Permits(group, pc.ClientId, "extend", true, true, 1, 2));
    Check(await SessionActions.StopForExit(smoke, pc, group.SessionId, () => true));
    Check((await smoke.Send(pc, new { action = "poll" })).Session == null);
    Console.WriteLine("Loopback client contract passed.");
    return;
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
Check(!grant.Covers("approved", selection, timing, now));
grant = grant with { Color = new(false, 0, 8, 0) };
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
Check(!invited.AllowsSavedSource(selection, () => selection));
Check((invited with { SelfRequested = true }).AllowsSavedSource(selection, () => selection));
Check((invited with { SelfRequested = false }).AllowsSavedSource(selection, () => throw new InvalidOperationException()));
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
Check(await SessionActions.StopForExit(client, identity, "123", () => true));
Check(handler.Off == 1);
Check(await SessionActions.StopForExit(client, identity, "stale", () => true));
Check(handler.Off == 1);

// Hold the actual stop response until the initial local observation becomes stale.
var off = new DisplayTarget(target, "dedicated", true, true, false, 0, 0, default, false);
foreach (var change in new[] { "active", "replaced", "missing", "generation", "failed detach" })
{
    var feed = new Feed();
    var current = true;
    var observed = off;
    bool Verify() => feed.ConfirmOff(target, () => current, _ => target.Resolve([observed]));
    Check(Verify());
    var delayed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
    handler.StopReply = delayed.Task;
    var exit = SessionActions.StopForExit(client, identity, "123", Verify);
    Check(!exit.IsCompleted);
    switch (change)
    {
        case "active": observed = off with { Active = true }; break;
        case "replaced": observed = off with { Connector = target with { Monitor = "other" } }; break;
        case "missing": observed = off with { Available = false }; break;
        case "generation": current = false; break;
        case "failed detach":
            try { feed.Detach(() => true, () => throw new InvalidOperationException("Failed detach")); }
            catch (InvalidOperationException) { }
            break;
    }
    delayed.SetResult();
    Check(!await exit && feed.Uncertain && handler.Off == 1);
}

foreach (var change in new[] { "stale", "closed", "different selection" })
{
    int frameAge = 0;
    bool closed = false, selected = true;
    void CheckAudioAndDisplay()
    {
        frameAge = change == "stale" ? 2001 : 10;
        closed = change == "closed";
        selected = change != "different selection";
    }
    try
    {
        SessionActions.Ready(preparing, "window", CheckAudioAndDisplay, () => true,
            () => frameAge < 2000 && !closed && selected);
        throw new Exception("Ready permitted after capture changed.");
    }
    catch (InvalidOperationException) { }
}
Check(SessionActions.Ready(preparing, "window", () => { }, () => true, () => true) != null);
Check(SessionActions.Ready(preparing, "window", () => { }, () => true, () => false) == null);

var mirror = new Connector("adapter", 2, "unplugged");
var saved = grant with { Selection = new("mirror", mirror, false, null) };
var savedPreview = new SavedPreview();
int previews = 0;
DisplayPlan MissingMirror()
{
    previews++;
    Check(!target.Resolve([off]).Active);
    mirror.Resolve([off]);
    throw new Exception("Expected a missing mirror");
}
Check(savedPreview.Try(invited, saved, MissingMirror) == null);
Check(savedPreview.Error?.Contains("missing") == true);
Check(savedPreview.Try(invited, saved, MissingMirror) == null && previews == 1);
Check(savedPreview.Try(invited with { SessionId = "next" }, saved,
    () => throw new InvalidOperationException("HDMI audio active")) == null);
Check(savedPreview.Error == "HDMI audio active");

foreach (bool throws in new[] { true, false })
{
    var feed = new Feed();
    bool detached = false;
    feed.Detach(() => throws ? throw new InvalidOperationException("Failed cleanup") : false, () => detached = true);
    Check(detached && !feed.Uncertain && feed.CaptureWarning != null);
    feed.Detach(() => true, () => { });
    Check(feed.CaptureWarning != null);
}

Check(!SessionActions.CanChoose(true, 1000, 15000)); // poll still pending
Check(SessionActions.CanChoose(false, 1000, 15000));
Check(SessionActions.ReviewDeadline(1000, 16000, 750) == 1750);
Check(SessionActions.ReviewDeadline(1000, 16000, 90000) == 16000);
Check(SessionActions.ReviewDeadline(1000, 16000, null) == 16000);
Check(SessionActions.ReviewDeadline(1000, 16000, -1) == 1000);
Check(SessionActions.SecondsLeft(1000, 15000) == 14);
Check(SessionActions.SecondsLeft(14999, 15000) == 1);
Check(!SessionActions.CanChoose(false, 15000, 15000));
Check(!SessionActions.CanChoose(false, 16000, 15000) && SessionActions.SecondsLeft(16000, 15000) == 0);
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
    public Task StopReply { get; set; } = Task.CompletedTask;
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
        if (action == "stop") await StopReply.WaitAsync(token);
        if (action == "off") Off++;
        if (json.GetProperty("action").GetString() == "request" &&
            (json.GetProperty("request_id").GetString() != "event" ||
             json.GetProperty("scene_id").GetString() != "games")) throw new Exception();
        return Reply("""
            {"installation_id":"home","client_id":"pc","lease_seconds":15,"stale":false,
             "scenes":[{"scene_id":"games","name":"Games","role":"send","revision":"scene","setup_revision":"setup"}],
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
