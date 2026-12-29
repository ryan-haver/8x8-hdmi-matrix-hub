# Linux single-window preview bench

This standalone experiment is excluded from the desktop package. It shows
one locally selected window inside the bench window. It has no controller,
HDMI routing, display configuration, audio, recording or network path.
Use only a nonprivate test pattern on an isolated test desktop. A preview
can be visible on any output the OS already mirrors.

## Automated check

From the repository root on an Ubuntu CI runner with Python 3.12, run

```sh
python3 -I -B desktop/LinuxBench/window_preview.py --self-test
```

The same command works without a desktop session. It tests synthetic
consent, session, stream selection and timeout cases before importing any
native bindings. It never opens a portal, a display or a stream.

## Manual Ubuntu experiment

Use an approved Ubuntu GNOME or KDE Plasma test login with systemd-logind,
PipeWire and the matching [GNOME](https://packages.ubuntu.com/noble/xdg-desktop-portal-gnome)
or [KDE](https://packages.ubuntu.com/noble/xdg-desktop-portal-kde) portal backend.
Keep the desktop's own backend selection. The following Ubuntu packages
provide the Python, GTK and GStreamer components. Install them only on a
bench machine with permission to change packages.

```sh
sudo apt install python3-gi python3-gst-1.0 gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 \
    gstreamer1.0-gtk3 gstreamer1.0-gl gstreamer1.0-pipewire
```

From a terminal inside the local graphical login, run as the desktop user

```sh
/usr/bin/python3 -I -B desktop/LinuxBench/window_preview.py --preview
```

1. Open a test window with visible movement. Click **Choose a window**.
   Choose that window alone in the system picker. Decline any offer to
   remember access. Cancel if the picker offers only whole screens.
2. Confirm that only the test window appears. Press **Stop and exit** or
   **Esc**. Confirm that the preview closes and the desktop capture indicator
   clears. Ctrl+C in the launching terminal also requests a stop.
3. Repeat with the picker cancelled and the selected test window closed.
   Separately exercise screen lock, logout and suspend on a permitted bench.
   No automatic retry or resumption is expected. Record the desktop and
   session type, package versions, observed results and any failures without
   recording titles, stream identifiers, desktop contents or pixels.

## Limits

The [ScreenCast portal](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html)
must report version 4 or newer, window support and exactly one source
identified as a window. Persistence is disabled. A returned restore token,
ambiguous identity or missing required evidence aborts the run. Version 6
and later require the PipeWire serial. Earlier portals can use the node ID
on the session-specific remote. Only a video stream reaches the embedded
[OpenGL sink](https://gstreamer.freedesktop.org/documentation/gtk/gtkglsink.html).

The experiment stops on observed session loss, sleep, lock, portal closure,
pipeline error or missing frames. The picker times out after 90 seconds.
First video has 15 seconds to arrive, then a 10-second gap stops the preview.
Static or minimized windows may trigger that guard. A missing local login
association or unavailable backend can prevent startup. This experiment
does not prove physical isolation, frame cadence, reliable lock detection,
protected-content handling, crash recovery or sender readiness.
