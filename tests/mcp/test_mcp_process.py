"""The MCP server without a working hub: the protocol, its settings, and what it says when the hub fails."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp.server.mcpserver", reason='needs the extra "mcp"')

from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp import Client
from mcp.client.stdio import get_default_environment

from hub.mcp import hub as hub_module
from hub.mcp.hub import Settings, SettingsError
from hub.mcp.server import server
from rest_api.app import create_rest_app

from .support import connected, environment, free_port

pytestmark = pytest.mark.mock

KEY = "not-a-real-key-0123456789"
HANDSHAKES = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"]
READING = {"get_hub_status", "list_matrices", "get_matrix", "get_setup", "list_scenes", "get_scene", "preview_scene",
           "preview_new_scene", "get_run", "list_my_runs", "list_triggers", "get_trigger_history"}
#: name -> (destructive, safe to repeat)
CHANGING = {"create_scene": (False, True), "update_scene": (True, True), "delete_scene": (True, True),
            "run_scene": (True, False), "cancel_run": (False, True), "press_button": (True, False)}
RUN = {"scene_id": "movie", "preview_digest": "0" * 64}


async def raw(version: str, url: str) -> tuple[list[dict[str, Any]], str]:
    """Speaks the protocol by hand and returns every line of stdout, and stderr."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "hub.mcp", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=get_default_environment() | environment(url, KEY), limit=2**20,
    )
    lines: list[bytes] = []

    async def say(method: str, params: dict[str, Any], request_id: int | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params, **({"id": request_id} if request_id else {})}
        process.stdin.write(json.dumps(message).encode() + b"\n")
        await process.stdin.drain()
        if request_id:
            lines.append(await asyncio.wait_for(process.stdout.readline(), 30))

    await say("initialize", {"protocolVersion": version, "capabilities": {},
                             "clientInfo": {"name": "test", "version": "1"}}, 1)
    await say("notifications/initialized", {})
    await say("tools/list", {}, 2)
    await say("tools/call", {"name": "list_scenes", "arguments": {}}, 3)
    await say("tools/call", {"name": "run_scene", "arguments": RUN}, 4)
    await say("tools/call", {"name": "get_scene", "arguments": {"scene_id": "NOT AN ID"}}, 5)
    rest, errors = await asyncio.wait_for(process.communicate(), 30)
    return [json.loads(line) for line in [*lines, *rest.splitlines()]], errors.decode()


async def test_every_handshake_version_works_and_stdout_has_only_the_protocol() -> None:
    url = f"http://127.0.0.1:{free_port()}"
    for version, (messages, errors) in zip(HANDSHAKES, await asyncio.gather(*(raw(v, url) for v in HANDSHAKES)), strict=True):
        assert [message["id"] for message in messages] == [1, 2, 3, 4, 5]
        assert messages[0]["result"]["protocolVersion"] == version
        assert {tool["name"] for tool in messages[1]["result"]["tools"]} == READING | CHANGING.keys()
        assert all(message["result"]["isError"] for message in messages[2:])
        assert KEY not in json.dumps(messages) + errors
        assert "scene=movie" in errors and "Traceback" not in errors


@pytest.mark.parametrize(("mode", "version"), [("auto", "2026-07-28"), ("legacy", "2025-11-25")])
async def test_tools_say_whether_they_change_something(tmp_path: Path, mode: str, version: str) -> None:
    async with connected(f"http://127.0.0.1:{free_port()}", None, tmp_path / "log", mode) as mcp:
        assert mcp.client.protocol_version == version
        assert "unknown" in mcp.client.instructions and "preview" in mcp.client.instructions
        tools = {tool.name: tool for tool in (await mcp.client.list_tools()).tools}
    assert tools.keys() == READING | CHANGING.keys()
    for name, tool in tools.items():
        hints = tool.annotations
        assert tool.description and tool.output_schema and hints.open_world_hint is False
        assert hints.read_only_hint is (name in READING), name
        if name in CHANGING:
            assert (hints.destructive_hint, hints.idempotent_hint) == CHANGING[name], name
    assert "preview_digest" in tools["run_scene"].input_schema["required"]
    assert "preview_digest" in tools["press_button"].input_schema["required"]


@pytest.mark.parametrize("changed", [
    {"HUB_URL": "ftp://127.0.0.1"}, {"HUB_URL": "http://somebody:hunter2@127.0.0.1:8080"},
    {"HUB_URL": "http://127.0.0.1:8080/api"}, {"HUB_URL": "http://127.0.0.1:99999"}, {"HUB_API_KEY": "hunter2\nX-Other: 1"},
])
async def test_wrong_settings_end_the_start_with_a_message(changed: dict[str, str]) -> None:
    with pytest.raises(SettingsError) as wrong:
        Settings.read(changed)
    assert next(iter(changed)) in str(wrong.value) and "hunter2" not in str(wrong.value)


async def test_the_message_about_wrong_settings_is_not_on_stdout() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "hub.mcp", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=get_default_environment() | environment("nonsense"))
    output, errors = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 1 and output == b"" and b"HUB_URL is an address" in errors and b"Traceback" not in errors


@pytest.mark.parametrize("missing", ["anyio", "mcp", "pydantic"])
async def test_without_the_extra_the_command_says_how_to_install_it(missing: str) -> None:
    code = f"import sys; sys.modules[{missing!r}] = None; from hub.mcp import main; main()"
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=get_default_environment() | environment("http://127.0.0.1:1"))
    output, errors = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 1 and output == b"" and b"pip install" in errors and b"Traceback" not in errors


def test_the_key_is_not_in_the_text_of_the_settings() -> None:
    assert KEY not in repr(Settings.read({"HUB_API_KEY": KEY}))


# ----------------------------------------------------------- hubs that fail


async def test_a_hub_that_is_not_there(tmp_path: Path) -> None:
    async with connected(f"http://127.0.0.1:{free_port()}", KEY, tmp_path / "log") as mcp:
        for tool, arguments in (("get_hub_status", {}), ("run_scene", RUN)):
            error = await mcp.refused(tool, **arguments)
            assert "hub_unreachable" in error and "nothing was sent" in error and "HUB_URL" in error


async def test_a_hub_with_multi_matrix_control_off(tmp_path: Path) -> None:
    async with TestServer(create_rest_app(data_dir=tmp_path)) as hub, connected(
        str(hub.make_url("")).rstrip("/"), None, tmp_path / "log"
    ) as mcp:
        status = await mcp.call("get_hub_status")
        assert status["enabled"] is False and "is off" in status["message"]
        error = await mcp.refused("list_scenes")
        assert "not_available" in error and "MULTI_MATRIX_ENABLED=true" in error


async def test_a_hub_that_is_too_old(tmp_path: Path) -> None:
    async with TestServer(web.Application()) as old, connected(
        str(old.make_url("")).rstrip("/"), KEY, tmp_path / "log"
    ) as mcp:
        error = await mcp.refused("get_hub_status")
        assert "hub_too_old" in error and "update the hub" in error


Serve = Callable[[Callable[[web.Request], Any]], Any]


@pytest.fixture
async def fake(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Serve]:
    """A hub that answers what a test wants. The MCP server runs in this process, so that its limits can be shorter."""
    servers = []

    async def serve(handler: Callable[[web.Request], Any]) -> Client:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        servers.append(TestServer(app))
        await servers[-1].start_server()
        monkeypatch.setenv("HUB_URL", str(servers[-1].make_url("")).rstrip("/"))
        monkeypatch.setenv("HUB_API_KEY", KEY)
        return Client(server)

    yield serve
    for made in servers:
        await made.close()


@pytest.mark.parametrize(("states", "result", "said"), [
    (["confirmed", "confirmed"], "done", "Every step is confirmed"),
    (["confirmed", "unknown"], "not_done", "step-2 is unknown"),
    (["confirmed", "failed"], "not_done", "step-2 is failed"),
    (["confirmed", "skipped"], "not_done", "step-2 is skipped"),
    ([], "not_done", "no steps"),
])
async def test_only_confirmed_is_done(fake: Serve, states: list[str], result: str, said: str) -> None:
    async def hub(request: web.Request) -> web.Response:
        steps = [{"step_id": f"step-{n}", "state": state, "outcome": None, "detail": ""} for n, state in enumerate(states, 1)]
        return web.json_response({"success": True, "error": None, "data": {
            "run_id": "run", "scene_id": "movie", "finished": True, "cancel_requested": False, "steps": steps}})

    async with await fake(hub) as client:
        run = (await client.call_tool("get_run", {"run_id": "run"})).structured_content
    assert run["result"] == result and said in run["message"]
    assert ("may still arrive" in run["message"]) == ("unknown" in states)
    # A block is only released after the command cannot arrive any more, never because the picture looks right.
    assert ("What the screen shows is no proof" in run["message"]) == ("unknown" in states)


async def test_a_hub_that_never_answers_does_not_block_for_ever(fake: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "ANSWER_SECONDS", 0.3)

    async def hub(request: web.Request) -> web.Response:
        await asyncio.sleep(3)
        return web.Response()

    async with await fake(hub) as client, asyncio.timeout(2.5):
        read = await client.call_tool("list_scenes", {})
        run = await client.call_tool("run_scene", RUN)
    assert "no_answer" in read.content[0].text
    assert "answer_lost" in run.content[0].text and "idempotency_key" in run.content[0].text


async def test_an_answer_without_an_end_is_not_read_to_the_end(fake: Serve, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "MAX_ANSWER_BYTES", 100_000)

    async def hub(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        while True:
            await response.write(b" " * 65536)

    async with await fake(hub) as client, asyncio.timeout(10):
        answer = await client.call_tool("list_scenes", {})
    assert "answer_too_large" in answer.content[0].text


async def test_the_key_goes_to_the_hub_only_and_never_along_with_a_redirect(fake: Serve) -> None:
    seen: list[tuple[str, str | None]] = []

    async def hub(request: web.Request) -> web.Response:
        seen.append((request.path_qs, request.headers.get("X-API-Key")))
        raise web.HTTPTemporaryRedirect("/elsewhere")

    async with await fake(hub) as client:
        answer = await client.call_tool("list_scenes", {})
    assert seen == [("/api/multi-matrix/scenes", KEY)]
    assert answer.is_error and "not one of this hub" in answer.content[0].text and KEY not in answer.content[0].text


@pytest.mark.parametrize(("status", "body", "expected"), [
    (429, {"success": False, "error": "Rate limit exceeded"}, "Wait ten seconds"),
    (421, None, "ALLOWED_HOSTS"),
    (401, {"success": False, "error": "unknown key", "code": "unknown_key"}, "API key that the hub knows into HUB_API_KEY"),
    (403, {"success": False, "error": "not allowed", "code": "not_allowed"}, "limited to some matrices"),
    (500, None, "It is unknown whether the scene runs"),
    (503, {"success": False, "error": "no records", "code": "storage", "details": {}}, "Nothing was started"),
    (200, {"hello": "world"}, "not one of this hub"),
])
async def test_other_answers_say_what_to_do(fake: Serve, status: int, body: Any, expected: str) -> None:
    async def hub(request: web.Request) -> web.Response:
        return web.json_response(body, status=status) if body else web.Response(status=status, text="nothing useful")

    async with await fake(hub) as client:
        answer = await client.call_tool("run_scene", RUN)
    assert answer.is_error and expected in answer.content[0].text
