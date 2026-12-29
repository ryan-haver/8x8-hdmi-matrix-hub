"""Run the shared dashboard against a loopback hub and three simulated matrices."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from .test_sim_computers import SENDER_REPORT, accept, call, enroll, sender, start, wait_for
from .test_sim_multi_matrix_api import hub, routes, scene
from .test_sim_multi_matrix_api import matrices as matrices

pytestmark = [
    pytest.mark.mock,
    pytest.mark.skipif(os.environ.get("CHECK_DESKTOP_UI") != "1", reason="Build the offline dashboard checks first"),
]


@asynccontextmanager
async def dashboard(api):
    invite = await call(api, "admin", action="issue", name="Control desk", control_only=True, scene_ids=["desk"])
    assert api.client.server.host == "127.0.0.1"
    check = Path(__file__).resolve().parents[2] / "desktop/AppChecks/bin/Release/net10.0/AppChecks.dll"
    client = await asyncio.create_subprocess_exec(
        "dotnet", str(check), "--loopback", str(api.client.server.port),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )

    async def advance(stage, line="CONTINUE"):
        client.stdin.write((line + "\n").encode())
        await client.stdin.drain()
        reply = await asyncio.wait_for(client.stdout.readline(), 15)
        assert reply.decode().strip() == stage, f"Missing dashboard stage {stage}"

    try:
        await advance("INVITED", invite["code"])
        yield advance
        await advance("DONE")
        assert await asyncio.wait_for(client.wait(), 5) == 0
    finally:
        if client.returncode is None:
            client.stdin.close()
            try:
                await asyncio.wait_for(client.wait(), 3)
            except TimeoutError:
                client.kill()
                await client.wait()


def shared_scene():
    together = scene("desk", ("pc/out", "monitor/in"), ("console-1/out", "room-1/in"))
    together["steps"][1]["via"] = ["cable-8"]
    return together


async def test_dashboard_requests_two_senders_and_stops_after_readback(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, shared_scene())
        first = await enroll(api)
        second = await enroll(api, "console-1")
        await sender(api, first, capabilities={**SENDER_REPORT, "modes": ["mirror"]})
        await sender(api, second, capabilities={**SENDER_REPORT, "modes": ["window"]})
        async with dashboard(api) as advance:
            group = (await sender(api, first))["session"]
            assert group["requester"] == "Control desk" and len(group["participants"]) == 2
            sid = group["session_id"]
            assert (await accept(api, first, group, "mirror"))["session"]["state"] == "invited"
            assert (await accept(api, second, group, "window"))["session"]["state"] == "preparing"
            await sender(api, first, "ready", session_id=sid, source_active=True)
            assert all(routes(unit) == [5] * 8 for unit in matrices.values())
            await sender(api, second, "ready", session_id=sid, source_active=True)
            await wait_for(api, first, "live")
            await advance("LIVE")
            assert all(routes(unit) == [1] + [5] * 7 for unit in matrices.values())
            await advance("STOPPING")
            await sender(api, second, "off", session_id=sid)
            assert api.service.computers.reserved
            await sender(api, first, "off", session_id=sid)
            assert not api.service.computers.reserved


@pytest.mark.skipif(os.name != "nt" or os.environ.get("CHECK_WINDOWS_CLIENT") != "1",
                    reason="Requires both desktop builds on Windows")
async def test_dashboard_controls_both_windows_senders(tmp_path, matrices):
    from .test_sim_windows_sender_ui import sender_ui

    async with hub(tmp_path) as api:
        await start(api, matrices, shared_scene())
        async with sender_ui(api, "mirror") as first, sender_ui(api, "mirror", "console-1") as second:
            async with dashboard(api) as advance:
                await asyncio.gather(first.write(), second.write())
                await asyncio.gather(first.expect("INVITED"), second.expect("INVITED"))
                assert all(routes(unit) == [5] * 8 for unit in matrices.values())
                await asyncio.gather(first.write(), second.write())
                await asyncio.gather(first.expect("LIVE"), second.expect("LIVE"))
                await advance("LIVE")
                assert all(routes(unit) == [1] + [5] * 7 for unit in matrices.values())
                await advance("STOPPING")
                await asyncio.gather(first.write(), second.write())
                async with asyncio.timeout(8):
                    while api.service.computers.reserved:
                        await asyncio.sleep(0.05)
