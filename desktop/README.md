# Matrix Hub Desktop preview

The same .NET 10 and Avalonia app controls shared scenes on Windows, macOS
and Linux. It sends commands to the hub. Video and audio stay on each sender
and travel via the physical HDMI path. No desktop streams pixels to the hub.

## Choose a role

| Role | What to do | What can change |
| --- | --- | --- |
| Control only | In the hub's **Computers** tab issue a control-only code and select specific scenes. | This device can invite senders and stop its own requests. It cannot activate its own output. |
| Windows sender | Follow the [Windows setup and safety checks](windows/README.md) before opening the sender. Use a separate code for a commissioned HDMI source. | The sender can disconnect its assigned HDMI output on launch. Source selection, saved approvals, local Stop and recovery belong to the sender. |
| Mac or Linux sender | Keep the computer in control-only mode. | Sending is unavailable. No dedicated connector has passed the disable, readback and recovery checks on these platforms. |

**Control only does not disconnect an existing HDMI cable.** Keep private
feeds physically isolated. Check the actual connected equipment. The
desktop app cannot prove what an independently running sender is showing.

1. Use a hub with both PINs, exclusive multi-matrix control and the
   [capability protocol](windows/README.md#control-only-and-capability-version-1).
   Ask the administrator to review wiring, scene recipients and recording
   inputs before issuing a short-lived code. An older hub cannot enroll this role.
2. Enter the HTTPS origin and code on the local computer. Numeric loopback
   HTTP works for a local simulator. Verify the computer name and installation
   against the hub. Cancel and revoke the pairing if either is wrong.
3. Confirm to fetch authorized scenes. **Save pairing** is optional. Confirm
   replacement of any previous saved controller account. Use **Use saved
   pairing** on subsequent launches. Access to the system credential store
   may prompt locally. Without a working store the credential stays in memory.
4. Choose a scene and **Invite senders**. Any approved automatic starts can
   happen immediately. Otherwise each sender reviews the request locally.
   Check the mode, audio choice and recording labels. Only confirmed routes
   show **Live**. A local selection can still be rejected when conditions change.
5. **Stop scene** requests shutdown over the network. Until confirmed,
   keep watching the hub and use local Stop on each sender if needed. A
   stalled or restarted controller can leave a hold in **Computers**.
   Physically verify all outputs and receivers before clearing one.
   Closing a control window does not stop a sender.
6. Minimize for monitoring. Use the tray or menu bar where available.
   A gray dot means disconnected, cyan means connected, amber means pending,
   a green square means live and red indicates a condition to check. Use
   the window for details and keyboard control on desktops without a tray.
   Optional sign-in launch opens the control window only. Windows sender
   sign-in and Stop remain separate. To unpair, disconnect, forget the saved
   pairing and revoke the computer on the hub.

### Local storage

Windows uses current-user DPAPI in HKCU. macOS uses a generic Keychain
password. Linux uses the Secret Service through `/usr/bin/secret-tool`
with standard input. The controller never reads the commissioned sender's
account or saved approvals. Do not copy an account between computers.
Use a permanent install location before enabling sign-in launch.
AppImage mounts do not support this preference.

## Build and verify

Use the .NET 10 SDK from the repository root. The following checks use
synthetic fixtures or an in-memory account and headless window.

```sh
dotnet run -c Release --project desktop/CoreChecks
dotnet run -c Release --project desktop/PlatformChecks
dotnet restore desktop/AppChecks --locked-mode
dotnet run --no-restore -c Release --project desktop/AppChecks
python -I -B desktop/LinuxBench/window_preview.py --self-test
```

With the project's Python test environment, set `USE_MOCK_MATRIX=1`,
`CHECK_DESKTOP_UI=1` and `CHECK_PORTABLE_CLIENT=1`. Run the following command.

```sh
python -m pytest -p no:tests.route_inventory -q tests/sim/test_sim_portable_ui.py tests/sim/test_sim_computers.py
```

The dashboard test uses the compiled UI and real controller on loopback.
Two simulated senders select mirror and window modes. The test checks
consent, matrix readback on three simulated BK-808s and verified Stop.
[Windows tests](windows/README.md) also exercise the actual sender UI with
simulated local devices. Headless tests do not verify system prompts,
native keyboard focus, graphics, real HDMI signals or system tray availability.

Launch a development control station with
`dotnet run -c Release --project desktop/App`. Linux requires a graphical
session with X11 or XWayland and suitable fonts. The packaged Windows app
also offers a button to open the Windows sender. Only open it when the
dedicated hardware is safe to disconnect.

## Native experiments

- [macOS](Platforms/Mac/) reports current display modes and screen recording
  permission on request. To build the local-only Metal preview on macOS
  15.2 or later, run the following from the repository root with a recent Xcode.

  ```sh
  mkdir -p desktop/build
  xcrun swiftc -swift-version 5 -parse-as-library -target "$(uname -m)-apple-macosx15.2" desktop/Platforms/Mac/*.swift -o desktop/build/WindowBench
  desktop/build/WindowBench --self-test
  ```

  The self-test checks frame deadlines without starting a capture session.
  For a manual preview pass `--local-test-pattern`. Use an isolated,
  undocked MacBook and a nonprivate moving window. Stop with Escape.
  Five seconds without a complete frame ends the preview, even for a static source.
- [Linux](Platforms/Linux/) checks available portal source types and reads
  current X11 status on request. The native XRandR write factory is excluded
  from the app. Tests use synthetic output identifiers, modes and readback.
  See the [separate portal and PipeWire experiment](LinuxBench/README.md).
  No preview qualifies a desktop to send over HDMI.

## Package and roll back

Use PowerShell 7 on the target OS. Example for Windows x64 from a clean
checkout of the reviewed revision.

```powershell
./desktop/Packaging/Build.ps1 -Rid win-x64 -Version 1.0.0-preview.1
```

| Target | Build products | Local qualification still required |
| --- | --- | --- |
| Windows x64 and ARM64 | ZIP with controller and separate sender EXEs | Windows 10/11, DPAPI, session events, dedicated output, audio and capture |
| macOS Apple Silicon and Intel | DMG with test app | Keychain, menu bar, login, permission lifecycle and display control |
| Ubuntu x64 and ARM64 | DEB and optional AppImage | GNOME and KDE on Wayland and X11, locked keyring, portal, tray and display control |

On Windows, extract the complete ZIP to a permanent location. Start
`MatrixHub.Desktop.exe` for control only. The sender lives in its own
`sender` directory. The legacy `Install.ps1` belongs exclusively to the
standalone framework-dependent Windows build.

Use `win-x64`, `win-arm64`, `osx-arm64`, `osx-x64`, `linux-x64` or
`linux-arm64`. Add `-AppImage` on Linux with squashfs-tools installed.
It fetches the matching [type 2 runtime](https://github.com/AppImage/type2-runtime/releases/tag/20251108)
and license with pinned hashes. The workflow builds and checks unsigned
archives without distributing binaries. Verify the adjacent SHA256 file
and packaged inventory against the intended revision before an approved
bench install. Check all license records before distribution.

On a clean test login, verify first launch has no pairing, sign-in entry
or display action. Pair with simulator-only scenes. Check save, relaunch,
deny keyring access, revoke, disconnect and forget. Repeat across upgrade
and rollback. Preserve failing evidence. Before removal, stop locally,
verify outputs and disable both sign-in entries if present. Revoke obsolete
pairings, remove only the test package and return to the last verified
build. Preserve holds, configuration backups and the Windows sender account.
See the [upgrade guide](../docs/planning/MULTI_MATRIX_UPGRADE.md).

These are development targets. Signing, notarization, installation tests,
hardware qualification, visual approval, soak and release are separate
[acceptance gates](../docs/planning/CROSS_PLATFORM_DESKTOP.md).
