#!/usr/bin/env python3
"""One-window portal experiment. No sender, network, audio or display control."""

import argparse
import os
import secrets
import signal
import sys
import time

PORTAL = "org.freedesktop.portal.Desktop"
ROOT = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"
LOGIN = "org.freedesktop.login1"
WINDOW = 2


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Missing or inconsistent session evidence.")


def check_session(state: dict) -> None:
    require(state.get("Active") is True and state.get("Remote") is False and state.get("LockedHint") is False)
    require(state.get("Type") in ("wayland", "x11") and state.get("Class") == "user")


def check_portal(version: int, available: int) -> None:
    require(type(version) is int and version >= 4)
    require(type(available) is int and available >= 0 and bool(available & WINDOW))


def selection(variant) -> dict:
    return {"types": variant("u", WINDOW), "multiple": variant("b", False), "persist_mode": variant("u", 0)}


def window_target(version: int, response: dict) -> tuple[str, str]:
    """Accept only a fresh, unambiguous window. Never guess from a title or size."""
    require(type(version) is int and version >= 4)
    require(type(response) is dict and "restore_token" not in response)
    streams = response.get("streams")
    require(type(streams) is list and len(streams) == 1)
    require(type(streams[0]) is tuple and len(streams[0]) == 2)
    node, properties = streams[0]
    require(type(node) is int and 0 < node < 0xFFFFFFFF and type(properties) is dict)
    source = properties.get("source_type")
    require(type(source) is int and source == WINDOW)
    if "pipewire-serial" in properties:
        serial = properties["pipewire-serial"]
        require(type(serial) is int and 0 < serial < 2**64)
        return "target-object", str(serial)
    # v4/v5 provide the node ID on the single-session portal remote.
    # Never use a recycled node ID in place of the serial on v6 or later.
    require(version < 6)
    return "path", str(node)


def expired(now: float, deadline: float, last_buffer: float | None) -> bool:
    return now >= (last_buffer + 10 if last_buffer is not None else deadline)


def self_test() -> None:
    def rejects(callback, *args):
        try:
            callback(*args)
        except ValueError:
            return
        raise AssertionError("An invalid portal fixture was accepted.")

    check_portal(4, 3)
    rejects(check_portal, 3, 3)
    rejects(check_portal, 5, 1)
    require(
        selection(lambda kind, value: (kind, value))
        == {"types": ("u", 2), "multiple": ("b", False), "persist_mode": ("u", 0)}
    )
    state = {"Active": True, "LockedHint": False, "Remote": False, "Type": "wayland", "Class": "user"}
    check_session(state)
    for key, value in (("Active", False), ("LockedHint", True), ("Remote", True), ("Type", "tty"), ("Class", None)):
        rejects(check_session, {**state, key: value})
    window = (8, {"source_type": 2})
    serial = (8, {"source_type": 2, "pipewire-serial": 12345})
    require(window_target(4, {"streams": [window]}) == ("path", "8"))
    require(window_target(6, {"streams": [serial]}) == ("target-object", "12345"))
    rejects(window_target, 6, {"streams": [window]})
    rejects(window_target, 3, {"streams": [serial]})
    require(expired(90, 90, None) and not expired(89, 90, None))
    require(expired(33, 15, 23) and not expired(32, 15, 23))
    rejects(window_target, 4, {"streams": [window], "restore_token": "unexpected"})
    for streams in (
        None,
        [],
        [window, window],
        [(8, {})],
        [("8", {})],
        [(8, {"source_type": 2.0})],
        [(True, {"source_type": 2})],
        [(0xFFFFFFFF, {"source_type": 2})],
        [(8, {"source_type": 2, "pipewire-serial": 0})],
    ):
        rejects(window_target, 4, {"streams": streams})
    for kind in (1, 3, 4, 6, None, False):
        rejects(window_target, 5, {"streams": [(8, {"source_type": kind})]})
    print("Window preview consent and stream checks passed.")


def preview() -> int:
    # Keep GI, GStreamer, the session bus and any GUI initialization off the CI path.
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gdk, Gio, GLib, Gst, Gtk

    class Bench:
        def __init__(self):
            self.closed = False
            self.failed = False
            self.pending = None
            self.session = None
            self.pipeline = None
            self.fd = None
            self.last_buffer = None
            self.deadline = None
            self.window = Gtk.Window(title="Matrix Hub · Local window preview")
            self.window.set_default_size(720, 480)
            self.window.connect("delete-event", self.stop)
            self.window.connect("key-press-event", self.key)
            self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
            self.window.add(self.box)
            self.status = Gtk.Label(label="Choose one nonprivate test window. Preview stays local.")
            self.start = Gtk.Button(label="Choose a window")
            self.start.connect("clicked", lambda *_: self.guard(self.begin))
            stop = Gtk.Button(label="Stop and exit  (Esc)")
            stop.connect("clicked", self.stop)
            for widget in (self.status, self.start, stop):
                self.box.pack_start(widget, False, False, 0)
            for signum in (signal.SIGINT, signal.SIGTERM):
                GLib.unix_signal_add(GLib.PRIORITY_HIGH, signum, self.stop)
            self.window.show_all()

        def guard(self, callback, *args):
            if not self.closed:
                try:
                    callback(*args)
                except Exception:
                    self.fail()

        def key(self, _window, event):
            if event.keyval == Gdk.KEY_Escape:
                self.stop()
                return True
            return False

        def fail(self, *_):
            self.failed = True
            return self.stop()

        def stop(self, *_):
            if self.closed:
                return False
            self.closed = True
            self.window.hide()
            if self.pipeline is not None:
                try:
                    if self.pipeline.set_state(Gst.State.NULL) == Gst.StateChangeReturn.FAILURE:
                        self.failed = True
                except Exception:
                    self.failed = True
            for path, interface in ((self.pending, REQUEST), (self.session, SESSION)):
                if path:
                    try:
                        self.bus.call_sync(
                            self.owner,
                            path,
                            interface,
                            "Close",
                            None,
                            None,
                            Gio.DBusCallFlags.NO_AUTO_START,
                            1000,
                            None,
                        )
                    except Exception:
                        self.failed = True
            try:
                if self.fd is not None:
                    os.close(self.fd)
            finally:
                Gtk.main_quit()
            return False

        def begin(self):
            self.start.set_sensitive(False)
            self.status.set_text("Waiting for a fresh portal selection…")
            self.deadline = time.monotonic() + 90
            GLib.timeout_add(500, self.watchdog)
            self.system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            self.system.connect("closed", self.fail)
            self.system.signal_subscribe(
                LOGIN,
                LOGIN + ".Manager",
                "PrepareForSleep",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                lambda *args: self.fail(),
            )
            reply = self.system.call_sync(
                LOGIN,
                "/org/freedesktop/login1",
                LOGIN + ".Manager",
                "GetSessionByPID",
                GLib.Variant("(u)", (os.getpid(),)),
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NO_AUTO_START,
                3000,
                None,
            )
            self.login = Gio.DBusProxy.new_sync(
                self.system,
                Gio.DBusProxyFlags.DO_NOT_AUTO_START,
                None,
                LOGIN,
                reply.unpack()[0],
                LOGIN + ".Session",
                None,
            )
            self.system.signal_subscribe(
                LOGIN,
                LOGIN + ".Manager",
                "SessionRemoved",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                self.session_removed,
            )
            self.login.connect("g-properties-changed", lambda *_: self.guard(self.verify_login))
            self.login.connect("notify::g-name-owner", self.fail)
            self.login.connect("g-signal", self.login_event)
            self.verify_login()
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.bus.connect("closed", self.fail)
            self.portal = Gio.DBusProxy.new_sync(
                self.bus, Gio.DBusProxyFlags.NONE, None, PORTAL, ROOT, SCREENCAST, None
            )
            self.owner = self.portal.get_name_owner()
            require(bool(self.owner))
            self.portal.connect("notify::g-name-owner", self.fail)
            self.version = self.portal.get_cached_property("version").unpack()
            check_portal(self.version, self.portal.get_cached_property("AvailableSourceTypes").unpack())
            self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
            token = "session_" + secrets.token_hex(16)
            self.expected_session = f"{ROOT}/session/{self.sender}/{token}"
            self.bus.signal_subscribe(
                self.owner, SESSION, "Closed", self.expected_session, None, Gio.DBusSignalFlags.NONE, self.fail
            )
            options = {"session_handle_token": GLib.Variant("s", token)}
            self.request("CreateSession", "(a{sv})", (), options, self.choose)

        def verify_login(self):
            props = ("Active", "LockedHint", "Remote", "Type", "Class")
            check_session({name: self.login.get_cached_property(name).unpack() for name in props})

        def login_event(self, _proxy, _sender, name, _params):
            if name == "Lock":
                self.fail()

        def session_removed(self, _bus, _sender, _path, _interface, _signal, params, *_):
            if params.unpack()[1] == self.login.get_object_path():
                self.fail()

        def request(self, method, signature, args, options, next_step):
            token = "request_" + secrets.token_hex(16)
            options["handle_token"] = GLib.Variant("s", token)
            path = f"{ROOT}/request/{self.sender}/{token}"
            self.pending = path

            def response(_bus, sender, actual, _iface, _signal, params, *_):
                self.bus.signal_unsubscribe(subscription)
                if self.closed:
                    return
                if sender != self.owner or actual != self.pending or params.get_type_string() != "(ua{sv})":
                    self.fail()
                    return
                self.pending = None
                code, payload = params.unpack()
                if code != 0:
                    self.stop() if code == 1 else self.fail()
                    return
                self.guard(next_step, payload)

            # Subscribe before making the request so a fast response cannot race us.
            subscription = self.bus.signal_subscribe(
                self.owner, REQUEST, "Response", path, None, Gio.DBusSignalFlags.NONE, response
            )
            result = self.bus.call_sync(
                self.owner,
                ROOT,
                SCREENCAST,
                method,
                GLib.Variant(signature, (*args, options)),
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NO_AUTO_START,
                3000,
                None,
            )
            require(result.unpack() == (path,))

        def choose(self, payload):
            require(payload.get("session_handle") == self.expected_session)
            self.session = self.expected_session
            self.request("SelectSources", "(oa{sv})", (self.session,), selection(GLib.Variant), self.start_portal)

        def start_portal(self, _payload):
            self.request("Start", "(osa{sv})", (self.session, ""), {}, self.play)

        def play(self, payload):
            key, value = window_target(self.version, payload)
            self.verify_login()
            result, descriptors = self.bus.call_with_unix_fd_list_sync(
                self.owner,
                ROOT,
                SCREENCAST,
                "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (self.session, {})),
                GLib.VariantType.new("(h)"),
                Gio.DBusCallFlags.NO_AUTO_START,
                3000,
                None,
                None,
            )
            require(descriptors.get_length() == 1 and result.unpack() == (0,))
            self.fd = descriptors.get(0)
            require(self.fd >= 0)
            Gst.init(None)
            self.pipeline = Gst.Pipeline.new("window-preview")
            source, queue, renderer, sink = [
                Gst.ElementFactory.make(name, None) for name in ("pipewiresrc", "queue", "glsinkbin", "gtkglsink")
            ]
            require(all((source, queue, renderer, sink)))
            source.set_property("fd", self.fd)
            source.set_property(key, value)
            require(source.find_property("dont-reconnect") is not None)
            source.set_property("dont-reconnect", True)
            require(source.get_property("dont-reconnect") is True)
            queue.set_property("max-size-buffers", 2)
            queue.set_property("leaky", 2)
            renderer.set_property("sink", sink)
            self.box.pack_start(sink.get_property("widget"), True, True, 0)
            for element in (source, queue, renderer):
                self.pipeline.add(element)
            require(source.link_filtered(queue, Gst.Caps.from_string("video/x-raw(ANY)")))
            require(queue.link(renderer))
            sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self.frame)
            bus = self.pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message::error", self.fail)
            bus.connect("message::eos", self.fail)
            self.status.set_text("Local preview only · One window · No audio")
            self.window.show_all()
            self.verify_login()
            self.deadline = time.monotonic() + 15
            require(self.pipeline.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE)

        def frame(self, _pad, _info):
            now = time.monotonic()
            if self.closed or expired(now, self.deadline, self.last_buffer):
                GLib.idle_add(self.fail)
                return Gst.PadProbeReturn.DROP
            self.last_buffer = now
            return Gst.PadProbeReturn.OK

        def watchdog(self):
            if self.closed:
                return False
            if expired(time.monotonic(), self.deadline, self.last_buffer):
                return self.fail()
            return True

    bench = Bench()
    Gtk.main()
    if bench.failed:
        print("Preview stopped. Check the local login, portal selection and video stack.", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--self-test", action="store_true", help="Run synthetic fixtures with no native access.")
    group.add_argument("--preview", action="store_true", help="Open local controls. Select a test window manually.")
    if parser.parse_args().self_test:
        self_test()
        return 0
    if not sys.platform.startswith("linux"):
        parser.error("The manual bench requires Linux.")
    try:
        return preview()
    except Exception:
        print("Preview unavailable. Check the graphical login and required Ubuntu packages.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
