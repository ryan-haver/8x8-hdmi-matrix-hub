namespace MatrixHub.Client;

internal enum SenderPhase
{
    Unpaired, Connecting, Offline, Paused, Ready, Invited, Waiting, Preparing, Routing, Live, Stopping, Attention
}

/// A display-only snapshot. Never substitute this for local verification or permission to share.
internal sealed record MonitorStatus(SenderPhase Phase, string Controller, string Hdmi, string Sharing)
{
    public string Badge => Phase switch
    {
        SenderPhase.Unpaired => "Not paired",
        SenderPhase.Invited => "Invitation",
        SenderPhase.Attention => "Check now",
        _ => Phase.ToString()
    };

    public string Summary => $"Matrix Hub · {Badge}\nController: {Controller}  ·  HDMI: {Hdmi}\nSharing: {Sharing}";

    public static MonitorStatus Read(bool paired, bool armed, bool uncertain, bool captureFailed,
        bool enabled, bool preparing, bool invited, bool verifiedLive, bool stopping,
        bool received, bool fresh, bool stale, string? session)
    {
        string controller = !paired ? "Not paired" : fresh ? stale ? "Review access" : "Connected"
            : received ? "Offline" : "Connecting";
        string hdmi = uncertain ? "Check cable" : !paired ? "Unmanaged" : enabled ? "On" : "Off";
        if (uncertain || captureFailed)
            return new(SenderPhase.Attention, controller, hdmi, uncertain ? "Check output" : "Check capture");
        if (!paired) return new(SenderPhase.Unpaired, controller, hdmi, "Idle");
        if (enabled && (!fresh || stale || !armed))
            return new(SenderPhase.Attention, controller, hdmi, "Check output");
        if (stopping) return new(SenderPhase.Stopping, controller, hdmi, "Stopping");
        if (!fresh) return new(received ? SenderPhase.Offline : SenderPhase.Connecting, controller, hdmi, "Idle");
        if (stale) return new(SenderPhase.Attention, controller, hdmi, "Access changed");
        if (enabled)
        {
            if (session == "live" && verifiedLive) return new(SenderPhase.Live, controller, hdmi, "Live");
            if (session == "routing") return new(SenderPhase.Routing, controller, hdmi, "Routing");
            return new(SenderPhase.Preparing, controller, hdmi, "Preparing");
        }
        if (!armed) return new(SenderPhase.Paused, controller, hdmi, "Paused");
        if (invited) return new(SenderPhase.Invited, controller, hdmi, "Review request");
        if (preparing || session != null) return new(SenderPhase.Waiting, controller, hdmi, "Waiting");
        return new(SenderPhase.Ready, controller, hdmi, "Ready");
    }
}
