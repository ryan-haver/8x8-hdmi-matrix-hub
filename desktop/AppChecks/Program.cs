using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.LogicalTree;
using Avalonia.Threading;
using MatrixHub.Client;

static void Check(bool valid)
{
    if (!valid) throw new Exception("Desktop UI check failed.");
}

static void Complete(Task action)
{
    var end = Environment.TickCount64 + 5000;
    while (!action.IsCompleted && Environment.TickCount64 < end)
    {
        Dispatcher.UIThread.RunJobs();
        Thread.Sleep(2);
    }
    Check(action.IsCompletedSuccessfully);
}

AppBuilder.Configure<MatrixHub.Client.Program>().UseSkia().UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
    .SetupWithoutStarting();

if (args is ["--loopback", var port])
{
    var endpoint = $"http://127.0.0.1:{ushort.Parse(port)}";
    var app = new Dashboard(new EmptyStore(), url => new Hub(url), monitor: false);
    app.Show();
    var inputs = app.GetLogicalDescendants().OfType<TextBox>().ToArray();
    inputs.Single(x => x.PasswordChar == default).Text = endpoint;
    inputs.Single(x => x.PasswordChar != default).Text = Console.ReadLine();
    Complete(app.CheckPairing(false));
    Check(string.IsNullOrEmpty(inputs.Single(x => x.PasswordChar != default).Text));
    Complete(app.Confirm());
    Complete(app.Invite());
    void Stage(string text, string phase)
    {
        Check(app.GetLogicalDescendants().OfType<TextBlock>().Any(
            x => x.IsEffectivelyVisible && x.Text?.Contains(text, StringComparison.Ordinal) == true));
        Console.WriteLine(phase);
        Check(Console.ReadLine() == "CONTINUE");
    }
    Stage("Awaiting approval", "INVITED");
    Complete(app.Refresh());
    Stage("Routes confirmed", "LIVE");
    Complete(app.Stop());
    Stage("Awaiting HDMI checks", "STOPPING");
    Complete(app.Refresh());
    Check(app.GetLogicalDescendants().OfType<TextBlock>().Any(
        x => x.IsEffectivelyVisible && x.Text == "No active request"));
    app.Close();
    Console.WriteLine("DONE");
    return;
}

foreach (var phase in Enum.GetValues<Indicator>()) Check(Brand.Icon(phase) != null);
var pairing = new ControlPairing("test", "console", "sample", "Control desk", true, 1, null);
var saved = new ControlAccount("https://example.org", pairing);
ControlStore.Validate(saved);
Check(!saved.ToString().Contains(pairing.Token));
Check(LoginLaunch.DesktopEntry("/opt/test folder/MatrixHub.Desktop").Contains("test folder"));
Check(LoginLaunch.Plist("/Applications/Hub & Screen").Contains("&amp;"));

var store = new MemoryStore(saved);
var wire = new TestHub();
var dashboard = new Dashboard(store, url => new Hub(url, wire), monitor: false);
dashboard.Show();
Dashboard window = dashboard;
void Preview(string file)
{
    if (args is not ["--preview", var folder]) return;
    using var image = window.CaptureRenderedFrame() ?? throw new Exception("Headless render failed.");
    image.Save(Path.Combine(folder, file + ".png"), new Avalonia.Media.Imaging.PngBitmapEncoderOptions());
}
Preview("pair");
var controls = window.GetLogicalDescendants().OfType<Control>().ToArray();
Button Button(string action) => controls.OfType<Button>().Single(b => Equals(b.Content, action));
bool Visible(string text) => controls.OfType<TextBlock>().Any(t => t.IsEffectivelyVisible &&
    t.Text?.Contains(text, StringComparison.Ordinal) == true);
Check(store.Reads == 0 && wire.Actions.Count == 0 && Button("Check pairing").IsEffectivelyVisible);
Complete(window.CheckPairing(true));
Check(Visible("Control desk") && store.Reads == 1 && wire.Actions.Count == 0);
var scene = new Scene("desk", "Meeting", "control", "r", "s");
var status = new Status("test", "console", 15, [scene], null, false, null, true, 1);
wire.Replies.Enqueue(status);
Complete(window.Confirm());
Check(Button("Invite senders").IsEnabled && !Button("Stop scene").IsEnabled);
wire.Replies.Enqueue(status with { Scenes = [scene with { Available = false, UnavailableReason = "No sender" }] });
Complete(window.Refresh());
Check(!Button("Invite senders").IsEnabled && Visible("No sender"));
var alternate = scene with { SceneId = "second", Name = "Private office" };
var both = status with { Scenes = [scene, alternate] };
var picker = controls.OfType<ComboBox>().Single();
wire.Replies.Enqueue(both);
Complete(window.Refresh());
picker.SelectedIndex = 1;
Complete(window.Refresh()); // lost poll
Check(!picker.IsEnabled && !Button("Invite senders").IsEnabled);
wire.Replies.Enqueue(both);
Complete(window.Refresh());
Check(Equals(picker.SelectedItem, alternate));
wire.Replies.Enqueue(both with { Scenes = [scene, alternate with { Revision = "edited" }] });
Complete(window.Refresh());
Check(picker.SelectedIndex == -1 && !Button("Invite senders").IsEnabled);
picker.SelectedIndex = 1;
wire.Replies.Enqueue(status);
Complete(window.Refresh());
Check(picker.SelectedIndex == -1 && !Button("Invite senders").IsEnabled);
picker.SelectedIndex = 0;
var group = new Session("one", "desk", "invited", "Control desk", "scope",
    [new("pc", "Recorder", "in", true)], [new("pc", "Office", "invited", null)], "", true);
wire.Replies.Enqueue(status with { Session = group, InvitationMs = 90000 });
Complete(window.Invite());
Check(Visible("90 s"));
Preview("invited");
Check(Visible("RECORDING INPUT") && Visible("Awaiting approval") && Button("Stop scene").IsEnabled);
wire.Replies.Enqueue(status with { Session = group with { State = "live",
    Participants = [new("pc", "Office", "ready", "window", false)] } });
Complete(window.Refresh());
Check(Visible("Routes confirmed") && Visible("window, silent"));
Preview("live");
window.Close();
Check(window.IsVisible && Button("Close controller anyway").IsEffectivelyVisible);
// A slow poll must not discard a Stop or retarget one to a replacement session.
wire.Pending = new(TaskCreationOptions.RunContinuationsAsynchronously);
var pending = window.Refresh();
Complete(window.Stop());
wire.Pending.SetResult(status with { Session = group with { SessionId = "two" } });
Complete(pending);
wire.Pending = null;
Check(!wire.Actions.Contains("stop"));
Complete(window.Stop()); // lost reply
Check(Visible("Stop unconfirmed") && Visible("Scene status unknown") && Button("Stop scene").IsEnabled);
wire.Replies.Enqueue(status);
Complete(window.Refresh());
Check(Visible("No active request") && wire.Actions.Count(a => a == "request") == 1);
window.Close();
Check(!window.IsVisible);
Console.WriteLine("Headless UI, explicit pairing, consent, offline and Stop checks passed.");

sealed class EmptyStore : IControlStore
{
    public Task<ControlAccount?> Load() => throw new Exception("Unexpected load.");
    public Task Save(ControlAccount value) => throw new Exception("Unexpected save.");
    public Task Forget() => throw new Exception("Unexpected deletion.");
}

sealed class MemoryStore(ControlAccount account) : IControlStore
{
    public int Reads { get; private set; }
    public Task<ControlAccount?> Load() { Reads++; return Task.FromResult<ControlAccount?>(account); }
    public Task Save(ControlAccount value) => throw new Exception("Unexpected save.");
    public Task Forget() => throw new Exception("Unexpected deletion.");
}

sealed class TestHub : HttpMessageHandler
{
    public TaskCompletionSource<Status>? Pending { get; set; }
    public Queue<Status> Replies { get; } = new();
    public List<string> Actions { get; } = [];
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
    {
        using var json = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(token));
        Actions.Add(json.RootElement.GetProperty("action").GetString()!);
        Status data;
        if (Pending != null) data = await Pending.Task;
        else data = Replies.Count > 0 ? Replies.Dequeue() : throw new HttpRequestException();
        return new(HttpStatusCode.OK)
        {
            Content = JsonContent.Create(new { success = true, data },
                options: new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower })
        };
    }
}
