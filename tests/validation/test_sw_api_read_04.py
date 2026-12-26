"""Real HTTP observations and negative controls for API response headers."""

import asyncio
import copy
import json
from dataclasses import asdict, replace
from types import SimpleNamespace

import jsonschema
import pytest
from aiohttp import web

from rest_api import create_rest_app
from tests.validation.scenarios.sw_api_read_04 import (
    ALLOWED,
    AUTH_ENV,
    BASELINE_NAME,
    CORS_HEADERS,
    DENIED,
    SCENARIOS,
    SETTINGS_PATH,
    TEST_ADMIN_PIN,
    TEST_API_KEY,
    UPDATED_NAME,
)
from tools.validate.clients.api import ApiClient
from tools.validate.clients.base import HubInfo
from tools.validate.evidence import SCHEMA_PATH, iter_records, redact
from tools.validate.model import DeviceUnchanged, Hub, NoCommand, NoProtocolWarnings, Response, act
from tools.validate.runner import Runner, RunOptions
from tools.validate.scenarios import discover
from tools.validate.stack import HubProcess


@pytest.fixture
async def observed(aiohttp_client):
    async def handler(request):
        response = web.json_response({"success": True, "message": "public"})
        response.headers.update(CORS_HEADERS)
        response.headers["Authorization"] = "Bearer private-auth-value"
        response.headers["X-Refresh-Token"] = "private-token-value"
        response.headers["X-API-Key"] = "private-key-value"
        response.headers["X-Unknown"] = "private-unknown-value"
        response.set_cookie("session", "private-cookie-value", httponly=True, samesite="Strict")
        response.set_cookie("remembered", "private-second-cookie")
        return response

    app = web.Application()
    app.router.add_get("/exchange", handler)
    server = await aiohttp_client(app)
    api = ApiClient()
    await api.start(HubInfo(str(server.make_url("/"))))
    try:
        result = await api.perform(act("request", path="/exchange"))
        assert result.ok and result.status == 200 and result.body["success"] is True
        yield api, result
    finally:
        await api.stop()


async def check(tmp_path, api, result, expectation, *, name="api"):
    runner = Runner(RunOptions(target="sim", clients=("api",), out_dir=tmp_path))
    # Response checks never consult device/observer state.
    runner.device = object()
    return await runner._check(expectation, SCENARIOS[0], SimpleNamespace(name=name), result,
                               {}, 0, None, api, 0, [])


@pytest.mark.parametrize(("expectation", "verdict"), [
    (Response(status=200, json={"success": True}, headers={"vArY": "Origin"}), "pass"),
    (Response(headers={"Vary": "origin"}), "fail"),  # value equality is exact
    (Response(headers={"Access-Control-Max-Age": "0"}), "fail"),
    (Response(absent_headers=("vArY",)), "fail"),
    (Response(absent_headers=("Access-Control-Allow-Origin",)), "pass"),
    (Response(headers={"X-Missing": "value"}), "fail"),
    (Response(headers={"Set-Cookie": "***"}), "fail"),
    (Response(absent_headers=("SET-cookie",)), "fail"),
])
async def test_actual_exchange_header_oracles(observed, tmp_path, expectation, verdict):
    api, result = observed
    outcome = await check(tmp_path, api, result, expectation)
    assert outcome["result"] == verdict, outcome


@pytest.mark.parametrize("mutation", ("capture", "redaction", "all", "earlier_only", "status"))
async def test_missing_final_observation_never_proves_absence(observed, tmp_path, mutation):
    api, original = observed
    result = copy.deepcopy(original)
    if mutation == "capture":
        result.requests[-1].pop("response_headers")
    elif mutation == "redaction":
        result.requests[-1].pop("response_headers_redacted")
    elif mutation == "all":
        result.requests.clear()
    elif mutation == "earlier_only":
        result.requests.append({"status": 200})
    else:
        result.requests[-1]["status"] = 201
    outcome = await check(tmp_path, api, result, Response(absent_headers=("X-Absent",)))
    assert outcome["result"] == "fail", outcome
    assert "not observed" in outcome["detail"]


async def test_sensitive_capture_and_diagnostics_never_persist_values(observed, tmp_path):
    api, result = observed
    record = result.requests[-1]
    names = ("authorization", "x-refresh-token", "x-api-key", "x-unknown", "set-cookie")
    assert all(record["response_headers"][name] == "***" for name in names)
    assert set(names) <= set(record["response_headers_redacted"])
    outcomes = []
    for name in names:
        for expectation in (Response(headers={name.upper(): "private-expected-value"}),
                            Response(absent_headers=(name.upper(),))):
            outcome = await check(tmp_path, api, result, expectation)
            assert outcome["result"] == "fail", outcome
            outcomes.append(outcome)
    persisted = json.dumps(redact({"action": asdict(result), "checks": outcomes}))
    assert "private-" not in persisted
    assert "Set-Cookie".lower() in persisted


@pytest.mark.parametrize("name", ("browser", "ha", "uc", "flic"))
async def test_non_api_header_expectations_fail_even_with_capture(observed, tmp_path, name):
    api, result = observed
    for expectation in (Response(headers={"Vary": "Origin"}), Response(absent_headers=("X-Absent",))):
        assert (await check(tmp_path, api, result, expectation, name=name))["result"] == "fail"


async def test_browser_status_and_api_only_body_compatibility(observed, tmp_path):
    api, result = observed
    result.status, result.body, result.requests = 403, {"success": False}, []
    expectation = Response(status=(401, 403), min_status=400, json={"success": True})
    assert (await check(tmp_path, api, result, expectation, name="browser"))["result"] == "pass"
    assert (await check(tmp_path, api, result, expectation))["result"] == "fail"
    assert (await check(tmp_path, api, result, Response(status=200), name="browser"))["result"] == "fail"
    result.status = None
    assert (await check(tmp_path, api, result, Response(min_status=400), name="browser"))["result"] == "fail"


def test_config_recording_and_discovery_are_bounded(tmp_path):
    found = discover()
    assert {sc.id: sc for sc in SCENARIOS} == {k: v for k, v in found.items() if k.startswith("sw_api_read_04.")}
    for scenario in SCENARIOS:
        assert scenario.features == ("F-API-031",) and scenario.client_features == {}
        assert scenario.clients == ("api",) and scenario.targets == ("sim",)
        assert scenario.writes in ((), ("routing",))
        if scenario.writes == ("routing",):
            assert scenario.sim_state == {"outputs": {"0": {"source": 2}}}
            assert scenario.action.params["json"] == {"input": 6, "output": 1}
        expected_env = {"CORS_ALLOWED_ORIGINS"}
        if scenario.action.params["method"] == "POST":
            expected_env.update(AUTH_ENV)
            expected_env.add("ADMIN_PIN_RESET")
            assert scenario.hub_env["ADMIN_PIN_RESET"] == "false"
            assert scenario.action.params["headers"]["X-API-Key"] == TEST_API_KEY
            assert scenario.action.params["headers"]["X-Admin-PIN"] == TEST_ADMIN_PIN
        assert set(scenario.hub_env) == expected_env
        process = HubProcess(matrix_host="127.0.0.1", matrix_port=1, telnet_port=2, log_dir=tmp_path,
                             extra_env={**scenario.hub_env, "ADMIN_PIN": "private-pin"})
        assert process.recorded_env()["CORS_ALLOWED_ORIGINS"] == scenario.hub_env["CORS_ALLOWED_ORIGINS"]
        assert not set(AUTH_ENV) & set(process.recorded_env())
        for action in (*scenario.setup, scenario.action):
            assert all(secret not in action.describe() for secret in AUTH_ENV.values())


async def test_global_middleware_topology_and_representative_preflight(aiohttp_client, tmp_path, monkeypatch):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://allowed.example")
    app = create_rest_app(data_dir=tmp_path / "hub-data")
    routes = sorted({(route.method, route.resource.canonical) for route in app.router.routes()
                     if route.method != "HEAD"})
    middleware = [mw.__name__ for mw in app.middlewares]
    assert not app._subapps and routes
    assert middleware.index("security_middleware") < middleware.index("cors_middleware")
    # All registered routes share the application middleware chain. Exercise
    # resource classes, including write and WS paths, without calling handlers.
    client = await aiohttp_client(app)
    for path in ("/api/health", "/api/switch", "/ui", "/ws", "/not-registered"):
        response = await client.options(path, headers={
            "Origin": "https://allowed.example", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-API-Key, Content-Type",
        })
        assert response.status == 200 and await response.read() == b""
        assert response.headers["Access-Control-Allow-Origin"] == "https://allowed.example"
        assert all(response.headers[name] == value for name, value in CORS_HEADERS.items())
    audit = {"registered_routes": routes, "middleware": middleware, "subapps": 0,
             "limit": "Global chain audit plus representative OPTIONS; not every handler/error response tested"}
    (tmp_path / "middleware-audit.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")


async def test_authenticated_denial_preserves_persisted_settings(aiohttp_client, tmp_path, monkeypatch):
    for name, value in {**AUTH_ENV, "CORS_ALLOWED_ORIGINS": ALLOWED, "ADMIN_PIN_RESET": "false"}.items():
        monkeypatch.setenv(name, value)
    data_dir = tmp_path / "hub-data"
    app = create_rest_app(data_dir=data_dir)
    client = await aiohttp_client(app)
    api = ApiClient()
    await api.start(HubInfo(str(client.make_url("/"))))
    credentials = {"X-API-Key": TEST_API_KEY, "X-Admin-PIN": TEST_ADMIN_PIN}
    try:
        # Establish that both relevant authentication gates really require auth.
        for path, body in (("/api/switch", {"input": 6, "output": 1}),
                           (SETTINGS_PATH, {"name": BASELINE_NAME})):
            status, _, _ = await api.request("POST", path, body, headers={"Origin": ALLOWED})
            assert status == 401
        status, body, _ = await api.request("POST", SETTINGS_PATH, {"name": BASELINE_NAME},
                                          headers={**credentials, "Origin": ALLOWED})
        assert status == 200 and body["success"] is True and body["data"]["name"] == BASELINE_NAME
        settings_file = data_dir / "device_settings.json"
        before = settings_file.read_bytes()
        assert json.loads(before)["inputs"]["8"]["name"] == BASELINE_NAME
        # Use identical credentials, endpoint and payload for denial and success.
        status, body, denied = await api.request("POST", SETTINGS_PATH, {"name": UPDATED_NAME},
                                               headers={**credentials, "Origin": DENIED})
        assert (denied["method"], denied["path"], status) == ("POST", SETTINGS_PATH, 403)
        assert body == denied["response"] == "Cross-origin mutation denied"
        assert "access-control-allow-origin" not in denied["response_headers"]
        assert all(denied["response_headers"][name.lower()] == value for name, value in CORS_HEADERS.items())
        assert settings_file.read_bytes() == before
        status, body, _ = await api.request("GET", SETTINGS_PATH)
        assert status == 200 and body["data"]["name"] == BASELINE_NAME
        status, body, allowed = await api.request("POST", SETTINGS_PATH, {"name": UPDATED_NAME},
                                                headers={**credentials, "Origin": ALLOWED})
        assert status == 200 and body["success"] is True and body["data"]["name"] == UPDATED_NAME
        assert allowed["response_headers"]["access-control-allow-origin"] == ALLOWED
        assert settings_file.read_bytes() != before
        assert json.loads(settings_file.read_bytes())["inputs"]["8"]["name"] == UPDATED_NAME
        assert all(secret not in json.dumps([denied, allowed]) for secret in AUTH_ENV.values())
    finally:
        await api.stop()


def test_real_runner_complete_cors_matrix_and_negative_controls(tmp_path, monkeypatch):
    # Mutation scenarios supply synthetic credentials; prevent a reset bypass.
    monkeypatch.setenv("ADMIN_PIN_RESET", "false")
    positive = SCENARIOS[0]
    scenarios = {scenario.id: scenario for scenario in SCENARIOS}
    wrong = replace(positive, id="sw_api_read_04.negative_wrong_value",
                    expect=(Response(status=200, headers={"Vary": "wrong"}),))
    unexpected = replace(positive, id="sw_api_read_04.negative_unexpected_presence",
                         expect=(Response(status=200, absent_headers=("Vary",)),))
    allowed = scenarios["sw_api_read_04.configured_allowed_mutation"]
    mutation = replace(allowed, id="sw_api_read_04.negative_successful_mutation",
                       expect=(*allowed.expect, DeviceUnchanged(), NoCommand()))
    saved = scenarios["sw_api_read_04.configured_allowed_persisted_mutation"]
    persisted = replace(saved, id="sw_api_read_04.negative_successful_persistence",
                        expect=(*saved.expect, Hub(SETTINGS_PATH, "data.name", equals=BASELINE_NAME)))
    negatives = [wrong, unexpected, mutation, persisted]
    runner = Runner(RunOptions(target="sim", clients=("api",), out_dir=tmp_path))
    asyncio.run(runner.run([*SCENARIOS, *negatives]))
    assert [(o.scenario, o.status, o.gate) for o in runner.outcomes] == [
        *((scenario.id, "pass", "ok") for scenario in SCENARIOS),
        *((scenario.id, "fail", "regression") for scenario in negatives),
    ]
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
    records = list(iter_records([tmp_path / "evidence"]))
    assert len(records) == len(SCENARIOS) + len(negatives)
    by_id = {record.data["scenario"]: record.data for record in records}
    assert set(by_id) == {scenario.id for scenario in [*SCENARIOS, *negatives]}
    for record in records:
        validator.validate(record.data)
        assert record.data["level"] == "V2"
        assert all(secret not in record.path.read_text(encoding="utf-8") for secret in AUTH_ENV.values())
        assert not set(AUTH_ENV) & set(record.data["environment"]["hub"]["env"])
    denied_paths = {
        "sw_api_read_04.default_denied_mutation": "/api/switch",
        "sw_api_read_04.configured_denied_mutation": "/api/switch",
        "sw_api_read_04.configured_denied_persisted_mutation": "/api/device-settings/input/8",
    }
    assert {scenario.id for scenario in SCENARIOS if scenario.kind == "failure"} == set(denied_paths)
    for scenario in SCENARIOS:
        data = by_id[scenario.id]
        assert data["environment"]["hub"]["env"]["CORS_ALLOWED_ORIGINS"] == scenario.hub_env["CORS_ALLOWED_ORIGINS"]
        requests = data["observations"]["requests"]
        assert len(requests) == 1
        request = requests[0]
        response = next(exp for exp in scenario.expect if isinstance(exp, Response))
        assert (request["method"], request["path"], request["status"]) == (
            scenario.action.params["method"], scenario.action.params["path"], response.status,
        )
        assert data["observations"]["response_status"] == response.status
        assert all(request["response_headers"][name.lower()] == value for name, value in response.headers.items())
        assert all(name.lower() not in request["response_headers"] for name in response.absent_headers)
        for expectation in scenario.expect:
            matches = [check for check in data["checks"] if check["description"] == expectation.describe()]
            assert len(matches) == 1 and matches[0]["result"] == "pass", matches
        if scenario.writes == ("routing",):
            before, after = data["observations"]["state_before"], data["observations"]["state_after"]
            assert before["routing"][0] == before["outputs"][0]["source"] == 2
            assert after["routing"][0] == after["outputs"][0]["source"] == 6
        if response.status == 403:
            assert (request["method"], request["path"], request["status"]) == (
                "POST", denied_paths[scenario.id], 403,
            )
            assert request["response"] == "Cross-origin mutation denied"
            assert "access-control-allow-origin" not in request["response_headers"]
            assert data["observations"]["state_before"] == data["observations"]["state_after"]
            assert data["observations"]["state_diff"] == []
            assert not any(entry.get("mutated") for entry in data["observations"]["device_log"])
            assert not any(entry.get("warnings") for entry in data["observations"]["device_log"])
            for oracle in (DeviceUnchanged(), NoCommand(), NoProtocolWarnings()):
                assert any(check["description"] == oracle.describe() and check["result"] == "pass"
                           for check in data["checks"])
    changed = by_id[mutation.id]
    assert changed["observations"]["requests"][0]["status"] == 200
    assert changed["observations"]["requests"][0]["response"]["success"] is True
    before, after = changed["observations"]["state_before"], changed["observations"]["state_after"]
    assert before["routing"][0] == before["outputs"][0]["source"] == 2
    assert after["routing"][0] == after["outputs"][0]["source"] == 6
    assert changed["observations"]["state_diff"]
    assert any(entry.get("mutated") for entry in changed["observations"]["device_log"])
    for oracle in (DeviceUnchanged(), NoCommand()):
        assert any(check["description"] == oracle.describe() and check["result"] == "fail"
                   for check in changed["checks"])
    hub_changed = by_id[persisted.id]
    assert hub_changed["observations"]["requests"][0]["status"] == 200
    assert any(check["description"] == Hub(SETTINGS_PATH, "data.name", equals=BASELINE_NAME).describe()
               and check["result"] == "fail" for check in hub_changed["checks"])
