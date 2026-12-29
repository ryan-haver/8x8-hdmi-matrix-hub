#!/usr/bin/env python3
"""Three simulated BK-808 matrices and the hub with multi-matrix control, in one process.

For development and browser tests of the "All matrices" page, no hardware needed::

    python tools/multi_matrix_stack.py            # http://127.0.0.1:18100/ui/multi-matrix

``--port`` is the hub's port. The next three are the web interfaces of the matrices, and the three
after those their ``/_sim`` control ports. The hub starts with the example installation below, unless
``--empty`` is given. Its data goes to a temporary folder that is removed at the end. Ctrl+C stops all.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from tools.simulator import Simulator  # noqa: E402
from tools.simulator.state import DeviceState  # noqa: E402

MATRICES = (("bk-console", "Console matrix"), ("bk-pc", "PC matrix"), ("bk-rooms", "Room matrix"))
SOURCES = (("pc", "Desk PC"), *((f"console-{n}", f"Console {n}") for n in range(1, 5)))
SINKS = (("monitor", "Desk monitor"), ("capture", "Capture card"), *((f"room-{n}", f"Room {n} TV") for n in range(1, 5)))
CABLES = (
    ("pc/out", "bk-pc/in1"), ("bk-console/out8", "bk-pc/in8"), ("bk-pc/out1", "monitor/in"), ("bk-pc/out2", "capture/in"),
    *((f"console-{n}/out", f"bk-console/in{n}") for n in range(1, 5)),
    *((f"bk-console/out{n}", f"bk-rooms/in{n}") for n in range(1, 5)),
    *((f"bk-rooms/out{n}", f"room-{n}/in") for n in range(1, 5)),
)


def hardware_address(index: int) -> str:
    return f"02:00:00:00:00:{index + 10:02X}"


def _port(name: str) -> dict[str, str]:
    device_id, port_id = name.split("/")
    return {"device_id": device_id, "port_id": port_id}


def example_setup(ports: list[int]) -> dict[str, Any]:
    def device(device_id: str, name: str, model: str, ends: list[tuple[str, str, str, int]], link: Any = None) -> dict:
        return {"device_id": device_id, "name": name, "model_id": model, "connection": link, "ports": [
            {"port_id": port_id, "name": label, "direction": direction, "number": number}
            for port_id, label, direction, number in ends]}

    matrix = [(f"{short}{n}", f"{label} {n}", label.lower(), n)
              for short, label in (("in", "Input"), ("out", "Output")) for n in range(1, 9)]
    return {
        "time_zone": "America/New_York",
        "devices": [
            *(device(key, name, "hdmi-source", [("out", "HDMI", "output", 1)]) for key, name in SOURCES),
            *(device(key, name, "hdmi-display", [("in", "HDMI", "input", 1)]) for key, name in SINKS),
            *(device(key, name, "bk-808", matrix, {"host": "127.0.0.1", "port": port,
                                                  "hardware_address": hardware_address(index)})
              for index, ((key, name), port) in enumerate(zip(MATRICES, ports, strict=True))),
        ],
        "connections": [{"connection_id": f"cable-{n}", "from": _port(start), "to": _port(end)}
                        for n, (start, end) in enumerate(CABLES)],
        "policy": {"private_sources": [_port("pc/out")], "capture_inputs": [_port("capture/in")], "protected_inputs": []},
        "clients": [],
    }


def example_scenes() -> list[dict[str, Any]]:
    def scene(scene_id: str, name: str, *shows: tuple[str, str, list[str]]) -> dict[str, Any]:
        return {"scene_id": scene_id, "name": name, "scope": "global", "device_ids": [key for key, _ in MATRICES],
                "steps": [{"kind": "show_source", "source": _port(start), "destination": _port(end), "via": via}
                          for start, end, via in shows]}

    return [
        scene("desk", "PC on the desk monitor", ("pc/out", "monitor/in", [])),
        scene("consoles", "Four consoles in the rooms", *(
            (f"console-{n}/out", f"room-{n}/in", [f"cable-{CABLES.index((f'bk-console/out{n}', f'bk-rooms/in{n}'))}"])
            for n in range(1, 5))),
    ]


def forget_real_matrix() -> None:
    """The driver reads a default login from the environment. A simulator must never get a real one."""
    excluded = {
        "DATA_DIR", "USE_MOCK_MATRIX", "TRUSTED_PROXY_IPS", "TRUST_PROXY_HEADERS",
        "ADMIN_PIN", "ADMIN_PIN_RESET", "CONTROL_PIN", "API_KEY", "CONTROL_API_KEY",
        "ALLOWED_HOSTS", "CORS_ALLOWED_ORIGINS", "REST_API_PORT", "HA_DISCOVERY_ENABLED",
    }
    for key in list(os.environ):
        if key.startswith(("OREI_", "MATRIX_", "UC_", "FLIC_")) or key in excluded:
            del os.environ[key]


async def serve(port: int, empty: bool, folder: Path, *, until_eof: bool = False) -> None:
    forget_real_matrix()
    async with contextlib.AsyncExitStack() as stack:
        simulators = []
        for index, (_, name) in enumerate(MATRICES):
            simulator = Simulator(DeviceState.default(), https_port=port + 1 + index, telnet_port=0, control_port=port + 4 + index)
            simulator.state.device.update(mac_address=hardware_address(index), hostname=name)
            for number, output in enumerate(simulator.state.outputs, start=1):
                output.source = number
            await stack.enter_async_context(simulator)
            simulators.append(simulator)
        import run
        from hub.runtime.composition import build_runtime

        environ = {
            **os.environ,
            "API_PORT": str(port), "MATRIX_DATA_DIR": str(folder), "UC_CONFIG_HOME": str(folder),
            "MATRIX_HOST": "127.0.0.1", "MATRIX_PORT": str(simulators[0].https_port),
            "OREI_TELNET_PORT": str(simulators[0].telnet_port), "MULTI_MATRIX_ENABLED": "true",
            "UC_ENABLED": "false", "FLIC_ENABLED": "false", "HA_DISCOVERY_ENABLED": "false",
        }
        os.environ.update(environ)
        runtime = build_runtime(run.load_settings(environ), environ=environ)
        runtime.api_host = "127.0.0.1"
        stack.push_async_callback(runtime.stop)
        await runtime.start()
        service = runtime.multi_matrix
        if service is None or not service.running:
            raise RuntimeError("multi-matrix control did not start")
        if not empty:
            setup = example_setup([simulator.https_port for simulator in simulators])
            await service.save_setup(setup, service.setup()["revision"], {})
            for scene in example_scenes():
                await service.save_scene(scene, None)
        print(f"[multi-matrix] ready: http://127.0.0.1:{port}/ui/multi-matrix", flush=True)
        if until_eof:
            await asyncio.to_thread(sys.stdin.read)
        else:
            await asyncio.Event().wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=18100, help="the hub's port; the six after it are used too")
    parser.add_argument("--empty", action="store_true", help="start without the example installation")
    parser.add_argument("--until-eof", action="store_true", help="stop when the test closes standard input")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hub-multi-matrix-") as folder, contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(args.port, args.empty, Path(folder), until_eof=args.until_eof))


if __name__ == "__main__":
    main()
