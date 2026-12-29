using MatrixHub.Display;

namespace MatrixHub.Client;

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
