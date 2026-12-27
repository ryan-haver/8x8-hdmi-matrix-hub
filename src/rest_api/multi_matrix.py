"""REST API for several matrices, their shared scenes and what starts them.

``docs/api/MULTI_MATRIX_API_V1.md`` describes every request. The work is done in
``hub.runtime.multi_matrix``; this only reads requests and names errors.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from aiohttp import web

from hub.domain.installation_document import MODELS, DocumentError
from hub.domain.scene_types import PortRef, SceneRefusedError
from hub.persistence.occurrences import OccurrenceStoreError
from hub.persistence.scene_journal import SceneJournalError
from hub.runtime.multi_matrix import ConflictError, MultiMatrix, NotFoundError
from telnet_client import validate_matrix_target_syntax

from .computers import PREFIX as COMPUTERS_PREFIX
from .computers import add_computer_routes
from .security import manager

_LOG = logging.getLogger("rest_api.multi_matrix")
_PREFIX = "/api/multi-matrix"

Handler = Callable[[web.Request, MultiMatrix], Awaitable[Any]]


class _BadRequestError(Exception):
    pass


def _failure(status: int, code: str, message: str, **details: Any) -> web.Response:
    return web.json_response(
        {"success": False, "data": None, "error": message, "code": code, "details": details}, status=status
    )


def _service(request: web.Request) -> MultiMatrix | None:
    return getattr(request.app.get("hub_runtime"), "multi_matrix", None)


def _endpoint(handler: Handler, status: int = 200) -> Callable[[web.Request], Awaitable[web.Response]]:
    @functools.wraps(handler)
    async def answer(request: web.Request) -> web.Response:
        service = _service(request)
        if service is None or not service.running:
            return _failure(503, "not_available", "Multi-matrix control is off or did not start")
        if (request.headers.get("X-API-Key") or request.query.get("key")) and not manager(request).api_key_valid(request):
            return _failure(401, "unknown_key", "The hub does not know this API key")  # never the operator by mistake
        if access_level(request.method, request.path) == "admin" and _caller(request, service) != "operator":
            return _failure(403, "not_allowed", "An API key that is limited to some devices cannot change this")
        try:
            data = await handler(request, service)
        except _BadRequestError as error:
            return _failure(400, "bad_request", str(error))
        except DocumentError as error:
            return _failure(422, "invalid", str(error), path=error.path)
        except NotFoundError as error:
            return _failure(404, "not_found", str(error))
        except ConflictError as error:
            return _failure(409, "conflict", str(error), **error.details)
        except SceneRefusedError as error:
            return _failure(409, error.outcome, error.detail, subject=error.subject)
        except (SceneJournalError, OccurrenceStoreError, OSError) as error:
            _LOG.error("The multi-matrix records are not usable: %s", type(error).__name__)
            return _failure(503, "storage", "The hub could not read or write its records")
        return web.json_response({"success": True, "data": data, "error": None}, status=status)

    return answer


async def _body(request: web.Request, required: set[str], optional: frozenset[str] = frozenset()) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise _BadRequestError("The body is not valid JSON") from None
    if not isinstance(body, dict) or not required <= body.keys() <= required | optional:
        wanted = ", ".join(sorted(required)) + (f" and optionally {', '.join(sorted(optional))}" if optional else "")
        raise _BadRequestError(f"The body is an object with {wanted}")
    return body


def _text(body: Mapping[str, Any], name: str, limit: int = 200) -> str:
    value = body[name]
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable():
        raise _BadRequestError(f"{name} is a text of 1 to {limit} characters")
    return value


def _caller(request: web.Request, service: MultiMatrix) -> str:
    return service.principal_for(manager(request).api_key_id(request))


def _login(item: object, name: str) -> tuple[str, str]:
    if not isinstance(item, dict) or item.keys() != {"user", "password"}:
        raise _BadRequestError(f"{name} has a user and a password")
    return _text(item, "user"), _text(item, "password")


async def handle_state(request: web.Request) -> web.Response:
    """GET /api/multi-matrix - Whether multi-matrix control is on, and which models the hub knows."""
    service = _service(request)
    running = service is not None and service.running
    return web.json_response({"success": True, "error": None, "data": {
        "enabled": service is not None,
        "running": running,
        "installation_id": service.installation_id if service is not None and running else None,
        "models": {
            name: {"capabilities": sorted(model.capabilities), "inputs": model.inputs, "outputs": model.outputs,
                   "can_connect": model.can_connect}
            for name, model in MODELS.items()
        },
    }})


async def get_setup(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/setup - Devices, cables, protection rules and clients, with their revision."""
    return service.setup()


async def put_setup(request: web.Request, service: MultiMatrix) -> Any:
    """PUT /api/multi-matrix/setup - Replace the whole setup. Changed devices connect again at once."""
    body = await _body(request, {"revision", "setup"}, frozenset({"logins"}))
    logins = body.get("logins", {})
    if not isinstance(logins, dict):
        raise _BadRequestError("logins has one entry per device")
    named = {device_id: _login(item, "a login") for device_id, item in logins.items()}
    return await service.save_setup(body["setup"], body["revision"], named)


async def get_devices(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/devices - Connection state, routes and blocked outputs of every matrix."""
    return await service.devices()


async def identify_device(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/devices/identify - Read which matrix answers at an address. Saves nothing."""
    body = await _body(request, {"host", "port"}, frozenset({"user", "password"}))
    try:
        validate_matrix_target_syntax(body["host"], body["port"])
    except ValueError:
        raise _BadRequestError("host and port are not an address a matrix can have") from None
    user, password = _login({"user": body["user"], "password": body["password"]}, "a login") if {
        "user", "password"} <= body.keys() else (None, None)
    return await service.identify(body["host"], body["port"], user, password)


async def release_fence(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/devices/{device_id}/release - Allow an output again after its result was unknown."""
    body = await _body(request, {"port_id", "run_id", "step_id", "reason", "command_cannot_arrive"})
    if body["command_cannot_arrive"] is not True:
        raise _BadRequestError("command_cannot_arrive is true once the last command can no longer arrive")
    try:
        output = PortRef(request.match_info["device_id"], _text(body, "port_id"))
    except ValueError:
        raise NotFoundError("there is no such output") from None
    await service.release_fence(
        output, _text(body, "run_id"), _text(body, "step_id"), _caller(request, service), _text(body, "reason")
    )
    return await service.devices()


async def list_scenes(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/scenes - All shared scenes with their revisions."""
    return service.scenes()


async def get_scene(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/scenes/{scene_id} - One shared scene."""
    return service.scene(request.match_info["scene_id"])


def _same_id(document: object, name: str, expected: str) -> object:
    if isinstance(document, dict) and document.get(name) != expected:
        raise _BadRequestError(f"{name} in the body and in the address differ")
    return document


async def put_scene(request: web.Request, service: MultiMatrix) -> Any:
    """PUT /api/multi-matrix/scenes/{scene_id} - Create (revision null) or change a scene."""
    body = await _body(request, {"revision", "scene"})
    return await service.save_scene(
        _same_id(body["scene"], "scene_id", request.match_info["scene_id"]), body["revision"]
    )


async def delete_scene(request: web.Request, service: MultiMatrix) -> Any:
    """DELETE /api/multi-matrix/scenes/{scene_id}?revision= - Delete a scene that nothing uses."""
    await service.delete_scene(request.match_info["scene_id"], request.query.get("revision"))


async def preview_scene(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/scenes/{scene_id}/preview - What the scene would do now. Sends nothing."""
    return await service.preview(request.match_info["scene_id"], _caller(request, service))


async def preview_draft(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/preview - What an unsaved scene would do now. Sends nothing."""
    body = await _body(request, {"scene"})
    return await service.preview_draft(body["scene"], _caller(request, service))


async def run_scene(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/scenes/{scene_id}/run - Start a scene. The same key again returns the same run."""
    body = await _body(request, {"idempotency_key"}, frozenset({"preview_digest"}))
    digest = _text(body, "preview_digest") if body.get("preview_digest") is not None else None
    return await service.run(
        request.match_info["scene_id"], _caller(request, service), _text(body, "idempotency_key"), digest
    )


async def get_run(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/runs/{run_id} - The steps of a run and how each one ended."""
    return await service.run_state(request.match_info["run_id"], _caller(request, service))


async def cancel_run(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/runs/{run_id}/cancel - Stop before the next step. Nothing is undone."""
    return await service.cancel(request.match_info["run_id"], _caller(request, service))


async def list_triggers(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/triggers - Buttons, events and schedules, with the next run of each."""
    return await service.triggers()


async def put_trigger(request: web.Request, service: MultiMatrix) -> Any:
    """PUT /api/multi-matrix/triggers/{trigger_id} - Create (revision null) or change what starts a scene."""
    body = await _body(request, {"revision", "trigger"}, frozenset({"time_zone"}))
    document = _same_id(body["trigger"], "trigger_id", request.match_info["trigger_id"])
    return await service.save_trigger(document, body["revision"], _caller(request, service), body.get("time_zone"))


async def delete_trigger(request: web.Request, service: MultiMatrix) -> Any:
    """DELETE /api/multi-matrix/triggers/{trigger_id}?revision= - Delete a trigger. Its history stays."""
    await service.delete_trigger(request.match_info["trigger_id"], request.query.get("revision"))


async def press_trigger(request: web.Request, service: MultiMatrix) -> Any:
    """POST /api/multi-matrix/triggers/{trigger_id}/press - Deliver one button press or event and wait for its end."""
    body = await _body(request, {"event_id"}, frozenset({"preview_digest"}))
    digest = _text(body, "preview_digest") if body.get("preview_digest") is not None else None
    return await service.press(
        request.match_info["trigger_id"], _text(body, "event_id"), _caller(request, service), digest
    )


async def trigger_history(request: web.Request, service: MultiMatrix) -> Any:
    """GET /api/multi-matrix/triggers/{trigger_id}/history - What ran, was refused or was missed, newest first."""
    return await service.history(request.match_info["trigger_id"], _caller(request, service))


def access_level(method: str, path: str) -> str | None:
    """Who may do it: running needs the control level, and every other change the admin level."""
    if method not in ("POST", "PUT", "DELETE", "PATCH"):
        return None
    if method == "POST" and path in (COMPUTERS_PREFIX + "pair", COMPUTERS_PREFIX + "session"):
        return None  # These require a single-use code or a scoped PC credential in their own handler.
    last = path.rstrip("/").rsplit("/", 1)[-1]
    if method == "POST" and last == "preview":
        return None
    return "control" if method == "POST" and last in ("run", "cancel", "press") else "admin"


def add_multi_matrix_routes(app: web.Application) -> None:
    add_computer_routes(app)
    add = app.router.add_route
    add("GET", _PREFIX, handle_state)
    for method, path, handler, status in (
        ("GET", "/setup", get_setup, 200),
        ("PUT", "/setup", put_setup, 200),
        ("GET", "/devices", get_devices, 200),
        ("POST", "/devices/identify", identify_device, 200),
        ("POST", "/devices/{device_id}/release", release_fence, 200),
        ("POST", "/preview", preview_draft, 200),
        ("GET", "/scenes", list_scenes, 200),
        ("GET", "/scenes/{scene_id}", get_scene, 200),
        ("PUT", "/scenes/{scene_id}", put_scene, 200),
        ("DELETE", "/scenes/{scene_id}", delete_scene, 200),
        ("POST", "/scenes/{scene_id}/preview", preview_scene, 200),
        ("POST", "/scenes/{scene_id}/run", run_scene, 202),
        ("GET", "/runs/{run_id}", get_run, 200),
        ("POST", "/runs/{run_id}/cancel", cancel_run, 200),
        ("GET", "/triggers", list_triggers, 200),
        ("PUT", "/triggers/{trigger_id}", put_trigger, 200),
        ("DELETE", "/triggers/{trigger_id}", delete_trigger, 200),
        ("POST", "/triggers/{trigger_id}/press", press_trigger, 200),
        ("GET", "/triggers/{trigger_id}/history", trigger_history, 200),
    ):
        add(method, _PREFIX + path, _endpoint(handler, status))
