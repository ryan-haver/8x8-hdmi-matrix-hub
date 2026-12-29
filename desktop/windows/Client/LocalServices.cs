namespace MatrixHub.Client;

// Keep access to the interactive session, native dialogs and the account store at the
// Windows boundary. Only the checks assembly supplies substitutes. No runtime selector.
internal sealed record LocalServices(Func<bool> Interactive, Action<Account> Save, Action Forget,
    Func<IWin32Window, string, string, bool> Confirm)
{
    internal static LocalServices Windows(Func<bool> interactive) => new(interactive,
        account => account.Save(), Account.Forget,
        (owner, question, title) => MessageBox.Show(owner, question, title,
            MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes);
}
