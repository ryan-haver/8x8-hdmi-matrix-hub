"""F-API-031: actual CORS exchanges, API V2 only; no WebSocket qualification."""

from tools.validate.model import (
    Action,
    CommandSent,
    Device,
    DeviceUnchanged,
    Hub,
    NoCommand,
    NoProtocolWarnings,
    Response,
    Scenario,
    act,
)

from ._paths import HUB_CORE

COVERS = (
    *HUB_CORE, "src/rest_api/security.py", "src/rest_api/core.py",
    "src/rest_api/control.py", "src/rest_api/device_settings.py",
    "tools/validate/clients/api.py", "tools/validate/model.py", "tools/validate/runner.py",
    "tools/validate/stack.py", "tests/validation/scenarios/sw_api_read_04.py",
    "tests/validation/test_sw_api_read_04.py", "tests/e2e/fixtures/data",
)
ALLOWED = "https://allowed.example"
DENIED = "https://denied.example"
# Synthetic credentials only; HubProcess.recorded_env excludes all of these.
TEST_API_KEY = "synthetic-cors-control-key"
TEST_ADMIN_PIN = "684209"
AUTH_ENV = {"API_KEY": TEST_API_KEY, "CONTROL_PIN": "397158", "ADMIN_PIN": TEST_ADMIN_PIN}
SETTINGS_PATH = "/api/device-settings/input/8"
BASELINE_NAME = "CORS baseline source"
UPDATED_NAME = "CORS updated source"
CORS_HEADERS = {
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-API-Key, X-Admin-PIN",
    "Access-Control-Max-Age": "86400",
    "Vary": "Origin",
}


class _CorsRequest(Action):
    def describe(self) -> str:
        # Action descriptions enter evidence procedures. The shared redactor
        # handles X-API-Key but does not mask X-Admin-PIN, so mask it here too.
        headers = {key: "***" if key.lower() in ("x-api-key", "x-admin-pin") else value
                   for key, value in self.params["headers"].items()}
        return act(self.intent, **{**self.params, "headers": headers}).describe()


def exchange(name, *, config="", origin=None, method="GET", allow=None, host=None, status=200,
             path=None, body=None, setup=(), checks=()):
    headers = {"Origin": origin} if origin else {}
    if host:
        headers["Host"] = host
    if method == "POST":
        headers.update({"X-API-Key": TEST_API_KEY, "X-Admin-PIN": TEST_ADMIN_PIN})
    if method == "OPTIONS":
        headers.update({
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type, X-API-Key, X-Admin-PIN",
        })
    expected = {**CORS_HEADERS, **({"Access-Control-Allow-Origin": allow} if allow else {})}
    absent = ("Access-Control-Allow-Credentials",)
    if not allow:
        absent += ("Access-Control-Allow-Origin",)
    routing = method == "POST" and path is None and status == 200
    device_checks = (
        Device("routing[0]", equals=6),
        CommandSent("video switch", {"source": [1, 6]}, count=1),
        DeviceUnchanged(allow=("routing[0]", "outputs[0].source")),
    ) if routing else (DeviceUnchanged(), NoCommand())
    return Scenario(
        id=f"sw_api_read_04.{name}", title=f"CORS: {name.replace('_', ' ')}",
        features=("F-API-031",), clients=("api",), targets=("sim",), covers=COVERS,
        kind="failure" if status == 403 else "happy",
        hub_env={"CORS_ALLOWED_ORIGINS": config,
                 **({**AUTH_ENV, "ADMIN_PIN_RESET": "false"} if method == "POST" else {})},
        writes=("routing",) if routing else (), setup=setup,
        sim_state={"outputs": {"0": {"source": 2}}} if routing else None,
        action=_CorsRequest("request", {
            "method": method, "path": path or ("/api/health" if method == "GET" else "/api/switch"),
            "headers": headers,
            **({"json": body if body is not None else {"input": 6, "output": 1}} if method == "POST" else {}),
        }),
        expect=(Response(status=status, headers=expected, absent_headers=absent,
                         json={"success": True} if method == "POST" and status == 200 else None),
                *device_checks, *checks, NoProtocolWarnings()),
        notes="Explicit CORS config with authenticated mutation controls. API V2 only; no browser, image or F-API-032 proof.",
    )


def persisted_exchange(name, *, denied):
    # A successful allowed-origin setup fixes a known hub value before the
    # measured action; a device-only oracle cannot detect this hub-side write.
    seed = _CorsRequest("request", {
        "method": "POST", "path": SETTINGS_PATH, "json": {"name": BASELINE_NAME},
        "headers": {"Origin": ALLOWED, "X-API-Key": TEST_API_KEY, "X-Admin-PIN": TEST_ADMIN_PIN},
    })
    return exchange(
        name, config=ALLOWED, origin=DENIED if denied else ALLOWED, method="POST",
        allow=None if denied else ALLOWED, status=403 if denied else 200,
        path=SETTINGS_PATH, body={"name": UPDATED_NAME}, setup=(seed,),
        checks=(Hub(SETTINGS_PATH, "data.name", equals=BASELINE_NAME if denied else UPDATED_NAME),),
    )


SCENARIOS = [
    exchange("default_no_origin"),
    exchange("default_same_origin", origin="http://hub.local", host="hub.local", allow="http://hub.local"),
    exchange("default_denied_origin", origin=DENIED),
    exchange("default_preflight", origin=DENIED, method="OPTIONS"),
    exchange("default_no_origin_preflight", method="OPTIONS"),
    exchange("default_denied_mutation", origin=DENIED, method="POST", status=403),
    exchange("default_same_origin_mutation", origin="http://hub.local", host="hub.local",
             method="POST", allow="http://hub.local"),
    exchange("configured_allowed", config=ALLOWED, origin=ALLOWED, allow=ALLOWED),
    exchange("configured_denied", config=ALLOWED, origin=DENIED),
    exchange("configured_allowed_preflight", config=ALLOWED, origin=ALLOWED, method="OPTIONS", allow=ALLOWED),
    exchange("configured_denied_preflight", config=ALLOWED, origin=DENIED, method="OPTIONS"),
    exchange("configured_allowed_mutation", config=ALLOWED, origin=ALLOWED, method="POST", allow=ALLOWED),
    exchange("configured_denied_mutation", config=ALLOWED, origin=DENIED, method="POST", status=403),
    persisted_exchange("configured_allowed_persisted_mutation", denied=False),
    persisted_exchange("configured_denied_persisted_mutation", denied=True),
    exchange("wildcard_origin", config="*", origin=DENIED, allow="*"),
    exchange("wildcard_no_origin", config="*", allow="*"),
    exchange("wildcard_preflight", config="*", origin=DENIED, method="OPTIONS", allow="*"),
]
