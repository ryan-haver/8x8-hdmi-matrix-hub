"""Shared scenes through every client: a real hub app with three simulated matrices behind it."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from hub.integrations.flic import FlicIntegration
from hub.integrations.hub_client import (
    HubSnapshot,
    SharedSceneAnswerLostError,
    SharedSceneRefusedError,
    follow_shared_run,
)
from hub.integrations.hub_client_http import HubClientError, HubClientHttp
from hub.integrations.hub_client_local import HubClientLocal
from hub.runtime.multi_matrix import MultiMatrix
from rest_api import security
from rest_api.app import create_rest_app

from .sim.test_sim_multi_matrix_api import FAST, four_consoles, matrices, routes, scene, setup  # noqa: F401  (matrices is a fixture)

pytestmark = pytest.mark.mock

API = "/api/multi-matrix"
FLIC = "/api/integrations/flic/shared-scenes"
PC = scene("pc", ("pc/out", "monitor/in"))
#: A picture through the PC matrix, and one through the two others.
TWO = scene("two", ("pc/out", "monitor/in"))
TWO["steps"].append(four_consoles()["steps"][0])
UC_RESULTS = {200: "confirmed", 401: "refused", 404: "refused", 409: "refused", 503: "refused", 500: "failed",
              408: "unknown"}
FLIC_RESULTS = {**UC_RESULTS, 502: "failed", 504: "unknown"}
CLIENTS = ("local", "http", "remote", "remote in the hub", "flic", "home assistant")
OVER_HTTP = ("http", "remote", "home assistant")


@pytest.fixture(scope="module")
def component() -> Any:
    """The ``api.py`` of the Home Assistant component. It needs one name of Home Assistant, for its constants."""
    folder = Path(__file__).resolve().parents[1] / "custom_components" / "hdmi_matrix"
    package = ModuleType("shared_scene_component")
    package.__path__ = [str(folder)]
    sys.modules[package.__name__] = package
    patch = pytest.MonkeyPatch()
    if importlib.util.find_spec("homeassistant") is None:
        constants = ModuleType("homeassistant.const")
        constants.Platform = SimpleNamespace(**dict.fromkeys(("BINARY_SENSOR", "BUTTON", "SELECT", "SWITCH")))
        patch.setitem(sys.modules, "homeassistant", ModuleType("homeassistant"))
        patch.setitem(sys.modules, "homeassistant.const", constants)
    spec = importlib.util.spec_from_file_location(f"{package.__name__}.api", folder / "api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    patch.undo()
    for name in [name for name in sys.modules if name.startswith(package.__name__)]:
        del sys.modules[name]


class Hub:
    """The app with its clients, and a wire on which answers can get lost."""

    def __init__(self, server: TestServer, app: web.Application, service: Any, component: Any) -> None:
        self.server, self.app, self.service, self.component = server, app, service, component
        self.requests: list[tuple[str, str]] = []
        self.keys: list[str] = []
        self.lose = 0
        self.old = False
        self.refuse_key = False
        self.old_actions: list[tuple[Any, ...]] = []
        self.api_key: str | None = None
        self.opened: list[Any] = []

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    def asked(self) -> list[tuple[str, str]]:
        return [request for request in self.requests if request[1].startswith(API)]

    async def ask(self, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        headers = {"X-API-Key": self.api_key} if self.api_key else {}
        async with (aiohttp.ClientSession() as session,
                    session.request(method, self.url + path, json=body, headers=headers) as response):
            text = response.content_type == "text/plain"
            return response.status, {"error": await response.text()} if text else await response.json()

    def local(self) -> HubClientLocal:
        async def old_action(*args: Any, **_kwargs: Any) -> dict[str, Any]:
            self.old_actions.append(args)
            return {"success": True, "data": {}, "error": None}

        async def snapshot() -> HubSnapshot:
            return HubSnapshot()

        return HubClientLocal(SimpleNamespace(runtime=SimpleNamespace(multi_matrix=self.service)),
                              snapshot_provider=snapshot, action_runner=old_action)

    def http(self) -> HubClientHttp:
        client = HubClientHttp(self.url, self.api_key)
        self.opened.append(client)
        return client

    def handler(self, client: Any) -> Any:
        from hub.integrations.unfolded_circle.handlers import UCCommandDispatcher

        return UCCommandDispatcher(client)

    async def press(self, client: str, scene_id: str) -> str:
        """Press the button of a scene in one client. Returns how the client says it ended."""
        if client in ("local", "http"):
            hub_client = self.local() if client == "local" else self.http()
            return (await hub_client.run_shared_scene(scene_id, limit=8)).result
        if client.startswith("remote"):
            handler = self.handler(self.http() if client == "remote" else self.local())
            return UC_RESULTS[int(await handler.dispatch(f"button.shared_scene_{scene_id}", "push"))]
        if client == "flic":
            return FLIC_RESULTS[(await self.ask("POST", f"{FLIC}/{scene_id}/run"))[0]]
        async with aiohttp.ClientSession() as session:
            try:
                await self.assistant(session).run_shared_scene(scene_id)
            except self.component.SharedSceneError as error:
                return error.result
            return "confirmed"

    def assistant(self, session: aiohttp.ClientSession) -> Any:
        return self.component.HubClient(session, "127.0.0.1", self.server.port, self.api_key)


@asynccontextmanager
async def running(path: Path, component: Any, service: Any) -> AsyncIterator[Hub]:
    app = create_rest_app(data_dir=path)
    app["hub_runtime"] = SimpleNamespace(multi_matrix=service)
    flic = FlicIntegration()
    for method, route, handler in flic.routes():
        if route.startswith(FLIC):
            app.router.add_route(method, route, handler)

    @web.middleware
    async def wire(request: web.Request, handler: Any) -> web.StreamResponse:
        made.requests.append((request.method, request.path))
        if made.old and request.path.startswith(API):
            raise web.HTTPNotFound
        if made.refuse_key and request.path.startswith(API):
            return web.json_response({"success": False, "data": None, "error": "?", "code": "unknown_key"}, status=401)
        if request.method == "POST" and request.path.startswith(API) and request.path.endswith("/run"):
            made.keys.append((await request.json())["idempotency_key"])
            answer = await handler(request)
            if made.lose:
                made.lose -= 1
                request.transport.close()
            return answer
        return await handler(request)

    app.middlewares.insert(0, wire)
    server = TestServer(app)
    made = Hub(server, app, service, component)
    flic.hub_client = made.local()
    await server.start_server()
    try:
        yield made
    finally:
        for client in made.opened:
            await client.close()
        await server.close()


@pytest.fixture
async def hub(matrices, tmp_path, component) -> AsyncIterator[Hub]:  # noqa: F811
    service = MultiMatrix(tmp_path / "multi_matrix", timing=FAST)
    await service.start()
    try:
        async with running(tmp_path, component, service) as made:
            await made.ask("PUT", f"{API}/setup", {"revision": service.setup()["revision"], "setup": setup(matrices)})
            for item in (PC, TWO, scene("stream", ("pc/out", "capture/in"))):
                status, answer = await made.ask("PUT", f"{API}/scenes/{item['scene_id']}", {"revision": None, "scene": item})
                assert status == 200, answer
            async with asyncio.timeout(10):
                while {item["state"] for item in await service.devices()} != {"ready"}:
                    await asyncio.sleep(0.02)
            made.requests.clear()
            yield made
    finally:
        await service.stop()


@pytest.mark.parametrize("client", CLIENTS)
async def test_every_client_makes_the_same_routes(hub, matrices, client):  # noqa: F811
    assert await hub.press(client, "two") == "confirmed"
    assert {name: routes(simulator)[:2] for name, simulator in matrices.items()} == {
        "bk-console": [1, 5], "bk-pc": [1, 5], "bk-rooms": [1, 5]}


@pytest.mark.parametrize("client", ("http", "remote", "home assistant"))
async def test_each_press_has_its_own_key(hub, matrices, client):  # noqa: F811
    assert await hub.press(client, "pc") == "confirmed"
    matrices["bk-pc"].state.outputs[0].source = 7
    async with asyncio.timeout(5):  # the hub notices what somebody did at the matrix
        while await hub.press(client, "pc") != "confirmed" or routes(matrices["bk-pc"])[0] != 1:
            await asyncio.sleep(0.1)
    assert len(set(hub.keys)) == len(hub.keys) >= 2


@pytest.mark.parametrize("client", OVER_HTTP)
async def test_a_lost_answer_repeats_the_key_and_runs_once(hub, client):
    hub.lose = 1
    assert await hub.press(client, "pc") == "confirmed"
    assert len(hub.keys) == 2 and len(set(hub.keys)) == 1


@pytest.mark.parametrize("client", OVER_HTTP)
async def test_without_any_answer_the_end_is_unknown(hub, client):
    hub.lose = 99
    assert await hub.press(client, "pc") == "unknown"
    assert len(hub.keys) == 3 and len(set(hub.keys)) == 1


@pytest.mark.parametrize("client", CLIENTS)
async def test_a_refusal_is_told_and_not_repeated(hub, matrices, client):  # noqa: F811
    assert await hub.press(client, "stream") == "refused"
    assert len(hub.keys) == (client in OVER_HTTP)
    assert routes(matrices["bk-pc"]) == [5] * 8


@pytest.mark.parametrize("client", CLIENTS)
async def test_a_scene_deleted_since_the_list_was_read_is_refused(hub, client):
    revision = hub.service.scene("pc")["revision"]
    assert (await hub.ask("DELETE", f"{API}/scenes/pc?revision={revision}"))[0] == 200
    assert await hub.press(client, "pc") == "refused"
    assert len(hub.keys) == (client in OVER_HTTP)


@pytest.mark.parametrize("client", CLIENTS)
async def test_a_partly_unknown_scene_is_never_a_success(hub, matrices, client):  # noqa: F811
    faults = matrices["bk-pc"].faults
    faults.comheads, faults.drop_http = ["video switch"], True
    assert await hub.press(client, "two") == "unknown"
    assert routes(matrices["bk-rooms"])[0] == 1  # the other part was done


@pytest.mark.parametrize("client", CLIENTS)
async def test_a_matrix_that_says_no_makes_the_scene_fail(hub, matrices, client):  # noqa: F811
    matrices["bk-pc"].faults.reject_writes = True
    assert await hub.press(client, "pc") == "failed"


@pytest.mark.parametrize("client", CLIENTS)
async def test_a_key_for_other_matrices_is_refused_once(hub, matrices, client):  # noqa: F811
    if client in ("local", "remote in the hub"):
        pytest.skip("these are part of the hub and have no key")
    manager = hub.app["security_manager"]
    manager.state["api_keys"]["tablet"] = {"name": "Tablet", "hash": security._digest("tablet-key"), "created": 0}
    hub.api_key = "tablet-key"
    assert await hub.press(client, "pc") == "refused"
    assert len(hub.keys) == (client != "flic") and routes(matrices["bk-pc"]) == [5] * 8


@pytest.mark.parametrize("client", ("http", "remote", "flic", "home assistant"))
async def test_with_a_control_pin_only_a_client_with_a_key_may_run_it(hub, matrices, client):  # noqa: F811
    manager = hub.app["security_manager"]
    manager.state["control_pin"] = security.hash_passcode("2468")
    assert await hub.press(client, "pc") == "refused"
    assert routes(matrices["bk-pc"]) == [5] * 8
    manager.state["api_keys"]["a1"] = {"name": "Client", "hash": security._digest("client-key"), "created": 0}
    hub.api_key = "client-key"
    assert await hub.press(client, "pc") == "confirmed"


async def test_flic_refuses_a_key_the_hub_does_not_know(hub, matrices):  # noqa: F811
    """Also without a PIN: such a key must not act as the operator."""
    hub.api_key = "made-up"
    for method, path in (("GET", FLIC), ("POST", f"{FLIC}/pc/run")):
        status, answer = await hub.ask(method, path)
        assert (status, answer["code"]) == (401, "unknown_key")
    assert routes(matrices["bk-pc"]) == [5] * 8


async def test_a_refused_key_is_not_taken_for_an_old_hub(tmp_path, component):
    async with running(tmp_path, component, None) as hub, aiohttp.ClientSession() as session:
        hub.refuse_key = True
        with pytest.raises(HubClientError):
            await hub.http().shared_scenes()
        with pytest.raises(component.HubResponseError):
            await hub.assistant(session).shared_scenes()


async def test_equal_ids_stay_apart(hub, matrices):  # noqa: F811
    """A profile, an old scene and a shared scene, all called ``pc``."""
    from hub.integrations.unfolded_circle.state import EntityStateProjector

    local = hub.local()
    old = {"profiles": [{"id": "pc", "name": "Old profile"}], "scenes": [{"id": "pc", "name": "Old scene"}]}
    projector = EntityStateProjector()
    projector.catalog.update(old)
    projector.set_shared(await local.shared_scenes())
    entities = {entity["entity_id"]: entity for entity in projector._build_descriptor_list()}
    assert len(entities) == len(projector._build_descriptor_list())
    assert entities["button.shared_scene_pc"]["name"] == {"en": "Scene pc"}
    commands = entities["remote.orei_matrix"]["simple_commands"]
    assert len(commands) == len(set(commands)) and "SHARED_SCENE_pc" in commands

    handler = hub.handler(local)
    for command in ("PROFILE_pc", "SCENE_pc"):
        assert int(await handler.dispatch("remote.orei_matrix", "send_cmd", {"command": command})) == 200
    assert len(hub.old_actions) == 2 and routes(matrices["bk-pc"]) == [5] * 8
    assert int(await handler.dispatch("remote.orei_matrix", "send_cmd", {"command": "SHARED_SCENE_pc"})) == 200
    assert len(hub.old_actions) == 2 and routes(matrices["bk-pc"])[0] == 1


async def test_flic_lists_actions_and_explains_each_end(hub, matrices):  # noqa: F811
    status, listed = await hub.ask("GET", FLIC)
    assert status == 200
    assert {"id": "pc", "name": "Scene pc", "method": "POST", "path": f"{FLIC}/pc/run"} in listed["data"]["scenes"]
    assert {"id": "bk-pc", "name": "BK-PC", "state": "ready", "problem": None} in listed["data"]["matrices"]

    status, done = await hub.ask("POST", f"{FLIC}/pc/run", {"idempotency_key": "press-1"})
    assert (status, done["success"], done["data"]["result"]) == (200, True, "confirmed")
    matrices["bk-pc"].state.outputs[0].source = 7
    again = (await hub.ask("POST", f"{FLIC}/pc/run", {"idempotency_key": "press-1"}))[1]
    assert again["data"]["run_id"] == done["data"]["run_id"] and routes(matrices["bk-pc"])[0] == 7

    status, refused = await hub.ask("POST", f"{FLIC}/gone/run")
    assert (status, refused["success"], refused["code"]) == (404, False, "not_found")
    assert "load the list of scenes again" in refused["error"]
    matrices["bk-pc"].faults.reject_writes = True
    status, failed = await hub.ask("POST", f"{FLIC}/pc/run")
    assert (status, failed["code"]) == (502, "failed") and "step-1 failed" in failed["error"].replace("_", "-")
    for body in ({"key": "x"}, {"idempotency_key": ""}, {"idempotency_key": 5}, []):
        assert (await hub.ask("POST", f"{FLIC}/pc/run", body))[0] == 400


async def test_the_connection_of_each_matrix(hub, matrices):  # noqa: F811
    await matrices["bk-rooms"].stop()
    async with asyncio.timeout(10), aiohttp.ClientSession() as session:
        assistant = hub.assistant(session)
        while (await assistant.shared_scenes()).states["bk-rooms"] == "ready":
            await asyncio.sleep(0.1)
        states = (await assistant.shared_scenes()).states
    assert states["bk-pc"] == states["bk-console"] == "ready"
    shared = await hub.http().shared_scenes()
    assert {matrix["id"]: matrix["state"] == "ready" for matrix in shared.matrices} == {
        "bk-console": True, "bk-pc": True, "bk-rooms": False}
    assert {matrix["name"] for matrix in shared.matrices} == {"BK-CONSOLE", "BK-PC", "BK-ROOMS"}


# ------------------------------------------------------------ off, old, and unreachable hubs


@pytest.mark.parametrize("kind", ("off", "old"))
async def test_a_hub_without_shared_scenes_is_asked_once(tmp_path, component, kind):
    async with running(tmp_path, component, None) as hub:
        hub.old = kind == "old"
        http = hub.http()
        async with aiohttp.ClientSession() as session:
            assistant = hub.assistant(session)
            for client in (http, assistant):
                hub.requests.clear()
                assert [await client.shared_scenes() for _ in range(3)] == [None] * 3
                assert hub.asked() == [("GET", API)]
                client._probe_after = 0
                assert await client.shared_scenes() is None
                assert hub.asked() == [("GET", API)] * 2
        assert await hub.local().shared_scenes() is None
        assert (await hub.ask("GET", FLIC))[1]["data"] == {"scenes": [], "matrices": []}
        for client in CLIENTS:
            assert await hub.press(client, "pc") == "refused", client


async def test_a_hub_that_was_unreachable_is_asked_again(tmp_path, component):
    async with running(tmp_path, component, None) as hub, aiohttp.ClientSession() as session:
        http, assistant = hub.http(), hub.assistant(session)
        assert await http.shared_scenes() is None and await assistant.shared_scenes() is None
        port = hub.server.port
        http.base_url, assistant.base_url = "http://127.0.0.1:1", "http://127.0.0.1:1"
        with pytest.raises(component.HubConnectionError):
            await assistant.health()
        hub.requests.clear()
        assistant.base_url = f"http://127.0.0.1:{port}"
        assert await assistant.shared_scenes() is None and hub.asked() == [("GET", API)]
        fresh = hub.http()
        fresh.base_url = "http://127.0.0.1:1"
        with pytest.raises(HubClientError):  # not "off": nobody knows
            await fresh.shared_scenes()


# ------------------------------------------------------------ the rules, without a hub

RUN = {"run_id": "r", "finished": False, "steps": [{"step_id": "s", "state": "pending", "outcome": None, "detail": None}]}
DONE = {**RUN, "finished": True, "steps": [{**RUN["steps"][0], "state": "confirmed"}]}


def answers(*items: Any) -> Callable[..., Awaitable[Any]]:
    left = list(items)

    async def give(*_args: Any) -> Any:
        item = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(item, Exception):
            raise item
        return item

    return give


LOST = SharedSceneAnswerLostError("lost")


async def test_a_refusal_after_a_lost_start_does_not_say_that_nothing_happened():
    refused = SharedSceneRefusedError("not_found", "there is no such scene")
    ended = await follow_shared_run(answers(LOST, refused), answers(LOST), limit=5, interval=0.01)
    assert ended.result == "unknown"


async def test_lost_answers_while_waiting_do_not_start_it_again():
    starts = []

    async def start() -> Any:
        starts.append(1)
        return RUN

    ended = await follow_shared_run(start, answers(LOST, LOST, RUN, LOST, DONE), limit=5, interval=0.01)
    assert ended.result == "confirmed" and len(starts) == 1


async def test_a_scene_that_goes_on_after_the_limit_is_unknown():
    before = asyncio.get_running_loop().time()
    ended = await follow_shared_run(answers(RUN), answers(RUN), limit=0.3, interval=0.05)
    assert ended.result == "unknown" and "may still be running" in ended.message
    assert asyncio.get_running_loop().time() - before < 0.5


async def test_a_hub_that_never_answers_ends_within_the_limit():
    async def never() -> Any:
        await asyncio.sleep(60)

    before = asyncio.get_running_loop().time()
    ended = await follow_shared_run(never, answers(RUN), limit=0.3, interval=0.01)
    assert ended.result == "unknown" and asyncio.get_running_loop().time() - before < 0.5


@pytest.mark.parametrize(("states", "result"), [
    (("confirmed", "failed"), "failed"), (("confirmed", "skipped"), "failed"), (("cancelled",), "failed"),
    (("failed", "unknown"), "unknown"), (("confirmed", "a state from a newer hub"), "unknown"),
])
async def test_only_confirmed_steps_are_done(component, states, result):
    steps = [{"step_id": f"s{n}", "state": state, "outcome": None, "detail": None} for n, state in enumerate(states)]
    run = {"run_id": "r", "finished": True, "steps": steps}
    ended = await follow_shared_run(answers(run), answers(run), limit=1, interval=0.01)
    assert ended.result == result and states[-1] in ended.message
    with pytest.raises(component.SharedSceneError) as error:
        component._check_run(run)
    assert error.value.result == result
