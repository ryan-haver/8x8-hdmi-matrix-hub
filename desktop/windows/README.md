# Matrix Hub for Windows

This is a development build for interactive Windows 10 (build 19041 or
later) and Windows 11 desktops. Use a dedicated secondary HDMI output.
No production PC or physical matrix is qualified by the offline tests.
Keep private paths physically disconnected during commissioning.

## Build and install

From this directory in PowerShell with the .NET 10 SDK and Windows Desktop
runtime installed, run `.\Build.ps1`. It compiles the app and runs the
display, presenter, audio and protocol checks without touching your displays.
The portable folder is `build\package`. Keep the files together. An installed
.NET 10 Windows Desktop runtime of the matching architecture is required.
The package is unsigned.

Use `.\Install.ps1` **inside the package** for a per-user Start menu entry.
The installer does not start the app. For an upgrade, choose **Stop and exit**
before running the newer installer. Only enable sign-in launch after pairing
and proving Stop works. Boot firmware and the pre-login screen are outside
the client's control.

## Exercise the sender with emulated matrices

Build the Windows checks, then from the repository root run the following
with the project's Python environment. The tests start and stop their own
controller and three simulated BK-808s on loopback. They use generated
pairing codes and require no changes to an existing controller or account.

```powershell
$env:CHECK_WINDOWS_CLIENT = '1'
try {
    .\.venv\Scripts\python.exe -B -m pytest -q tests/sim/test_sim_computers.py tests/sim/test_sim_windows_sender_ui.py
    if ($LASTEXITCODE) { throw 'Sender simulation failed' }
} finally {
    Remove-Item Env:CHECK_WINDOWS_CLIENT -ErrorAction SilentlyContinue
}
```

The Windows CI job requires one protocol and twelve sender UI cases with
zero skips. The UI cases run the actual form, controls, sharing logic,
display planner, REST handlers and route executor. They use in-memory
display configuration, synthetic audio and window readiness, scripted
confirmation answers and a temporary in-memory account. Only the checks
executable implements those substitutes. It does not register a tray icon
or hotkey, modify startup settings or capture a real desktop.

Check the session before accepting, the complete simulated routing tables
after sharing, and the pause and release behavior after Stop. Missing frames,
declines and an unacknowledged disconnect must never count as success.
Leave physical HDMI quality, capture latency, audio isolation, real consent
dialogs, notifications and keyboard registration for the bench checklist.

## Monitor the sender

Click the Matrix Hub icon in the Windows notification area to reopen the
window. Right-click for controller and HDMI status, **Stop sharing** and
**Stop and exit**. Minimize, close and **Hide to tray** keep monitoring
running. None of those three actions stops a share.

The status strip separates controller contact, the local HDMI output and
the sharing session. **Unmanaged** means this app has no paired output.
**Off** refers to the paired Windows output. It does not prove that every
physical path is silent. The tray tooltip omits device names, scene names
and window titles.

| Tray mark | Meaning |
| --- | --- |
| Plain monitor | Pair this PC first |
| Green check | Ready for requests |
| Amber pause or dash | Invitations paused or controller unreachable |
| Amber exclamation | Review an invitation in the window |
| Ring | A transition is in progress. Check the HDMI indicator before disconnecting |
| Green play | Locally verified sharing with a live controller session |
| Red exclamation | Open the window and review the warning immediately |

After pairing, **Connection** opens connector details, refresh, approval
management and unpairing while idle. A share request brings the sharing
controls back into view. Use **Stop sharing** to decline.

## Commission a computer

1. Back up the entire installation using the [upgrade procedure](../../docs/planning/MULTI_MATRIX_UPGRADE.md).
   Use a dedicated host-native hub with `MULTI_MATRIX_ENABLED=true` and
   `MULTI_MATRIX_ONLY=true`. Upgrade all PCs and the hub together. Set both
   admin and control PINs and configure authenticated HTTPS on the LAN.
   A local test may use numeric loopback over HTTP. For TLS termination,
   restrict the backend to a trusted local reverse proxy on loopback,
   allow only the intended Host and Origin, disable request-body and token
   logging and reject plaintext requests at the proxy. The hub does not
   trust forwarded protocol headers from remote peers. See the proxy settings below.
2. Under **Setup**, create one HDMI source per sending PC and represent
   any capture device separately. Define every physical matrix output and
   document every cable including splitters,
   configure private sources and recording inputs and save. Ensure no other
   controller, legacy API or front panel can switch the same paths.
   Verify the matrix is on, the required output streams are enabled and all
   eight external audio outputs are disabled on every configured matrix.
   A private or protected path cannot be overridden by a PC approval.
3. Make a shared scene using **Add a picture** for each sender. Wait steps
   are supported. Every source in a computer scene must be a paired sender.
   Use explicit destinations and choose a path through multiple matrices.
   Ordinary matrix scenes still work independently when no PC session is held.
4. Open **Computers** with admin access. Issue a code for one name, one
   wired source port and only the intended scenes. The code works once
   for five minutes. Revoke abandoned invitations before issuing replacements.
5. On the PC open **Matrix Hub HDMI**. Choose the actual HDMI connector
   and verify the matrix input by cable, separately from any monitor label.
   Set your preferred timing in Windows first. Pairing an active connector
   saves its exact signal timing. Pairing an inactive connector uses its
   preferred timing. Unsupported timing fails without a lower fallback. Enter the controller URL and
   code, verify the identity, then confirm. The client will disable that
   output immediately and on subsequent launches. A missing or ambiguous
   connector needs local attention. The primary screen and last local
   display must stay connected.
6. Test with nonprivate patterns. Confirm timing, color, audio and visible
   recipients, then try emergency Stop and a lost network. Verify the physical
   receivers. Only commission a computer for unattended use after these checks.

## Share or invite

Choose a scene and **Request scene**. Any authorized paired computer can
request a scene shared with it, including one where it only invites other
computers. The hub operator can start the same process from **Computers**.
Each required sender receives an invitation listing the other participants
and destinations. Reject it with **Stop sharing**.
Request and approval buttons pause while the controller replies. Check the
invitation countdown before approving. A late approval sends nothing. Review
the refreshed invitation and approve again if you still want to share.
If a saved source fails its preview, the invitation stays open for a new
selection or a decline. The client skips automatic retries for that invitation.

- **Extended desktop** sends that entire HDMI desktop. Applications can
  render directly on it, including fullscreen projector outputs.
- **Mirror** clones the selected local screen when Windows supports the exact
  same desktop size on the paired adapter. It refuses scaling or unexpected
  local layout changes.
- **One application window** selects one local window and uses Windows
  Graphics Capture and a Direct3D flip swap chain. It requires the HDMI
  desktop to be isolated from all recipients while preparing. It cannot
  inherit automatic approval from an earlier window. See the
  [presenter limits](Presenter/README.md) before using it. Never use a
  sensitive desktop as the underlying surface. A presenter crash can expose
  it. This mode requires a separate, verified external guard for privacy.

HDMI audio is a separate choice. To share video without system audio,
disable the HDMI audio endpoints before use. The check is conservative and
can also reject active digital outputs on another connector. It does not
mute speakers or reroute playback. Never assume silence from a software
volume slider. System audio requires explicit consent and is unavailable
in window mode. No automatic codec, EDID change, scaling or frame cap is
applied. Test HDR and variable refresh on each physical path separately.
A window can have a lower frame rate than the signal.

For a dedicated desktop or mirror, **Allow for 24 hours** remembers just
that requester, installation, scene, source, recipients, audio choice and
timing after a successful run. A repeat matching request can start without
a prompt. **Clear approvals** removes stored approvals. After an emergency
stop, re-enable invitations locally before starting again. Stop and exit
also saves a pause. Press **Enable invitations** after reopening the app.

Use **Stop sharing** or **Ctrl+Alt+F12** even if the hub is unreachable.
Check the tray if Windows could not register the shortcut. Stop detaches the
dedicated HDMI output. Matrix switches already made remain in place. Route
ownership is released after every sender confirms off. If the hub restarts
or a PC cannot confirm off, physically disconnect all affected sources and
only then clear the hold under **Computers**. An unknown switch result still
requires the hub's separate [blocked-output procedure](../../docs/FIRST_SHARED_SCENE.md).
Never clear either hold based only on the image displayed.
If Stop and exit cannot reconfirm the same connector after waiting for the
hub, the client stays open. Check the cable and stop again. A separate
capture warning means Windows could not confirm local capture shutdown,
even when HDMI is off. Check the selected app and exit the client before
sharing again.

### Before any repeat share

Windows can add a new audio endpoint when it enables a display. The client
therefore checks silent audio **after** enabling HDMI and before routing
to any receiver. A previous route to the same PC still counts as a receiver.
After confirming every sender is off and the session is closed, use the
ordinary shared scene editor to save a separate reset scene. For each
affected output choose a verified nonprivate standby source. Preview all
hops, run that scene and check the matrix readback before inviting the PC
again. Do not reset unrelated outputs. If no safe standby source exists,
keep the feed stopped. All modes, including desktop and mirror with audio,
must prove activation behind isolation before the hub can switch. A saved
approval cannot replace a route reset. Live means the senders reported
ready and the matrix selectors and streams verified. Check the actual
receiver separately.

### Controller and proxy

Use a separate data directory and one hub process for the entire installation.
Exclusive mode binds the REST server to IPv4 loopback and disables the legacy
single-matrix connection. The presence of either computer registry file keeps
both restrictions on restart, even if shared control fails. Keep that data
together. To return to single-matrix operation, first stop and physically
disconnect every sender, resolve holds, revoke all computers, stop the hub
and restore a verified pre-enrollment installation backup. Keep the newer
data for recovery. Never remove a marker to bypass a hold.

For a remote client use a TLS reverse proxy on the same host and in the
same network namespace as the hub. For a controller named `hub.example.test`,
set `ALLOWED_HOSTS=hub.example.test` and
`CORS_ALLOWED_ORIGINS=https://hub.example.test` on the hub. Substitute the
actual name and include the port on the origin for nonstandard HTTPS.
Forward the original Host, Origin, cookies and computer header to the IPv4
loopback REST port. Support WebSocket upgrades. Reject unexpected hostnames
and plaintext at the proxy, strip untrusted forwarding headers, use a
certificate trusted by every PC and keep both PINs configured. Restrict
access to authorized devices. The default Docker bridge does not provide
the required loopback peer. Do not publish a plaintext backend port.
Check HTTPS from a second PC first. Pair on the isolated bench with the
intended connector attached and production receivers and capture paths
physically disconnected. Pairing requires an available display.

## Participant protocol

All requests are JSON POSTs below `/api/multi-matrix/computers/`. Both
PINs must be configured. Use a protected connection. Never put a code or
credential in a URL. Replies have the normal `success`, `data`, `error`
envelope with caching disabled.

| Endpoint | Authority | Operations |
| --- | --- | --- |
| `admin` | Hub admin session | `list`, `issue` with name, source and scene_ids, `grant` with client_id and scene_ids, `revoke`, `request`, `stop`, `clear` after physical verification |
| `pair` | Single-use code in body | Exchange for client_id, installation_id, source, name and token |
| `session` | `X-Computer-Token` | `poll`, `request` with scene_id and request_id, `accept` with session_id, scope, mode and audio, `ready`, `stop`, `off` |

### Control only and capability version 1

Use `{"action":"features"}` on `pair` **without a code** before enrolling
a controller. Require `control_only: true` and `capabilities_version: 1`.
Older hubs cannot enroll one. The admin issues a code with
`control_only: true` and no source. Redeem it with `code` and
`control_only: true`. Verify the same flags, installation and null source.
The computer may poll, request granted scenes and stop its own sessions.
It cannot send, approve, reserve a source or acknowledge HDMI off. To become
a sender, revoke it and commission a wired output with a fresh code.
Existing wired enrollment continues to use a code alone.

An optional `capabilities` object on a session poll reports current local
conditions. This example is the sending policy for a control station.

```json
{"action":"poll","capabilities":{"version":1,"modes":[],"output_verified":false,"audio":"silent","permissions":[],"available":true}}
```

For senders, `modes` is a subset of `extend`, `mirror` and `window`.
`permissions` lists outstanding requirements. `display` blocks all modes,
`capture` blocks window sharing and `audio` blocks optional system audio.
Only `system_optional` permits a request for system audio, always subject
to local consent. Window sharing requires silence. Report verified output
and current availability separately. Never include window metadata or
pixels. The controller returns `available`, `unavailable_reason` and
`modes` per scene. A recovery hold after restart makes scenes unavailable until an administrator
verifies the outputs. A participant's optional `audio` field is null before
consent, true for system audio and false for silence. The admin list
includes the latest report and version.
The report expires after 15 seconds. A change during participation ends
the invitation or requires a verified Stop. The hub remembers adoption
across restarts and requires a fresh report before the sender is eligible
again. Legacy senders still require local consent and verified readiness.
Revoke and pair again before downgrading to a legacy sender.

### Session commands

Send an `action` field except for code redemption. Both issue and grant require
`setup_revision` and a `scene_revisions` map keyed by the selected scene
IDs from the reviewed form. A request also requires the saved scene
`revision` and `setup_revision` from the current catalog. A ready event must
include `source_active: true` after local verification. Session actions other than
poll and request identify the exact session. The initiating client uses
a fresh request ID for a new user action. Each visible session includes
`self_requested` for this client, including on polls after a lost reply.
Require the current local selection to match before applying a saved
approval to a self-request. A missing flag requires fresh consent.
When present, `invitation_ms` limits consent to the remaining invitation
time, measured conservatively from the start of the poll, even if the local
lease lasts longer. Poll once per second and stop
on loss of the grant or lease. The normal sequence is invited, preparing,
routing, live, stopping and finally no session. The hub permits one group
at a time. Permissions do not transfer across a setup edit. Re-pair after
wiring changes and review grants after scene edits.

The hub stores enrollment verifiers, access rules, recent request IDs and a
recovery hold in `computers.json` in the shared installation. Include it
and the companion `computers.required` marker in
the backup. Never restore stale credentials. A PC stores its own protected
settings under the user's local application data in `MatrixHub\Desktop`.
No video frames, desktop names or application titles are posted to the hub.

## Remove

Stop and verify physical disconnection. Revoke the pairing in **Computers**.
If the commissioned port is missing or has been replaced and Windows cannot
verify shutdown, physically unplug the cable, verify revocation, then choose
**Forget isolated PC and exit**. This emergency action sends no off
acknowledgment. Keep the cable disconnected until recommissioned. Verify
every sender is physically off before releasing a hold on the controller.

For a normal removal, leave the original connector available through Stop.
Unpair locally, uncheck sign-in launch and choose **Stop and exit**. Run
`.\Install.ps1 -Uninstall` from the package to remove the per-user executable,
shortcut, its startup entry and local pairing. This leaves the hub's own
installation, journals and scene history intact.
