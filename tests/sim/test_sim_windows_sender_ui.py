"""Drive the Windows sender controls against the normal local REST app and three BK-808 simulators."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from .test_sim_computers import DESK, call, start
from .test_sim_multi_matrix_api import hub, port, routes, scene
from .test_sim_multi_matrix_api import matrices as matrices

pytestmark = [
    pytest.mark.mock,
    pytest.mark.skipif(os.environ.get("CHECK_WINDOWS_CLIENT") != "1" or os.name != "nt",
                       reason="Opt in after building ClientChecks on Windows"),
]

CHECKS = Path(__file__).resolve().parents[2] / "desktop/windows/ClientChecks/bin/Release/net10.0-windows/ClientChecks.exe"


class Sender:
    def __init__(self, process):
        self.process = process

    async def write(self, line="CONTINUE"):
        self.process.stdin.write((line + "\n").encode())
        await self.process.stdin.drain()

    async def expect(self, stage):
        result = await asyncio.wait_for(self.process.stdout.readline(), 20)
        if not result:
            await asyncio.wait_for(self.process.wait(), 5)
            error = (await self.process.stderr.read()).decode(errors="replace")
            pytest.fail(f"Sender exited before {stage}: {error[-1600:]}")
        assert result.decode().strip() == stage
        if stage == "DONE":
            assert await asyncio.wait_for(self.process.wait(), 5) == 0


@asynccontextmanager
async def sender_ui(api, scenario, name="pc"):
    assert api.client.server.host == "127.0.0.1"
    invite = await call(api, "admin", action="issue", name=name, source=port(f"{name}/out"), scene_ids=["desk"])
    process = await asyncio.create_subprocess_exec(
        str(CHECKS), "--sender-ui", str(api.client.server.port), scenario,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        client = Sender(process)
        await client.write(invite["code"])
        await client.expect("PAIR_FAILED" if scenario == "pair-fault" else "PAIRED")
        yield client
        await client.expect("DONE")
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                process.kill()
                await process.wait()


async def test_connector_loss_during_pairing_explains_recovery(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        async with sender_ui(api, "pair-fault"):
            status = await call(api, "admin", action="list")
            assert status["computers"][0]["paired"]
            assert status["session"] is None
            assert all(routes(unit) == [5] * 8 for unit in matrices.values())


@pytest.mark.parametrize("scenario", [
    "extend", "mirror", "window", "decline", "saved", "audio", "disconnect", "changed", "missing", "replaced",
])
async def test_sender_controls_and_matrix_readback(tmp_path, matrices, scenario):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        async with sender_ui(api, scenario) as sender:
            if scenario == "mirror":
                await call(api, "admin", action="request", scene_id="desk", request_id="operator")
            await sender.write()
            await sender.expect("INVITED")
            assert all(routes(unit) == [5] * 8 for unit in matrices.values())
            await sender.write()
            if scenario in ("window", "changed"):
                await sender.expect("FRAME_PENDING")
                assert (await call(api, "admin", action="list"))["session"]["state"] == "preparing"
                assert all(routes(unit) == [5] * 8 for unit in matrices.values())
                await sender.write()
            if scenario not in ("decline", "changed"):
                await sender.expect("LIVE")
                group = (await call(api, "admin", action="list"))["session"]
                assert group["state"] == "live"
                assert group["participants"][0]["mode"] == (scenario if scenario in ("window", "mirror") else "extend")
                assert routes(matrices["bk-pc"]) == [1] + [5] * 7
                assert routes(matrices["bk-rooms"]) == routes(matrices["bk-console"]) == [5] * 8
                if scenario == "mirror":
                    await call(api, "admin", action="stop", session_id=group["session_id"])
                if scenario == "disconnect":
                    await api.client.server.close()
                await sender.write()
                if scenario in ("missing", "replaced"):
                    await sender.expect("UNVERIFIED")
                    held = (await call(api, "admin", action="list"))["session"]
                    assert held["state"] == "stopping" and held["participants"][0]["status"] != "off"
                    await call(api, "admin", action="revoke", client_id=held["participants"][0]["client_id"])
                    await sender.write()
                if scenario == "saved":
                    await sender.expect("REARMED")
                    assert not api.service.computers.reserved
                    # As on the bench, isolate the sender again before a second activation.
                    matrices["bk-pc"].state.outputs[0].source = 5
                    await sender.write()
                    await sender.expect("REPLAY")
                    replay = (await call(api, "admin", action="list"))["session"]
                    assert replay["state"] == "live" and replay["session_id"] != group["session_id"]
                    assert routes(matrices["bk-pc"]) == [1] + [5] * 7
                    await sender.write()
        if scenario in ("decline", "changed"):
            assert all(routes(unit) == [5] * 8 for unit in matrices.values())
        if scenario in ("disconnect", "missing", "replaced"):
            assert api.service.computers.reserved  # No verified off acknowledgment.
        else:
            assert not api.service.computers.reserved


async def test_two_windows_senders_one_live_group(tmp_path, matrices):
    together = scene("desk", ("pc/out", "monitor/in"), ("console-1/out", "room-1/in"))
    together["steps"][1]["via"] = ["cable-8"]
    async with hub(tmp_path) as api:
        await start(api, matrices, together)
        async with sender_ui(api, "extend") as owner, sender_ui(api, "mirror", "console-1") as guest:
            await owner.write()
            await owner.expect("INVITED")
            await guest.write()
            await guest.expect("INVITED")
            await owner.write()
            async with asyncio.timeout(5):
                while True:
                    group = (await call(api, "admin", action="list"))["session"]
                    if any(p["status"] == "accepted" for p in group["participants"]):
                        break
                    await asyncio.sleep(0.05)
            assert group["state"] == "invited"
            assert all(routes(unit) == [5] * 8 for unit in matrices.values())
            await guest.write()
            await asyncio.gather(owner.expect("LIVE"), guest.expect("LIVE"))
            assert all(routes(unit) == [1] + [5] * 7 for unit in matrices.values())
            await owner.write()
            async with asyncio.timeout(5):
                while (await call(api, "admin", action="list"))["session"]["state"] != "stopping":
                    await asyncio.sleep(0.05)
            await guest.write()
        assert not api.service.computers.reserved
