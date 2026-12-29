"""Small client for the hub's REST API.

Every request uses Home Assistant's shared aiohttp session, a timeout, and
``async with`` so the response is always released (HA-01, HA-08). The hub
answers ``{"success": bool, "data": ..., "error": str | None}``; anything else
(connection error, timeout, non-2xx, ``success: false``, unparseable body)
raises a :class:`HubError` subclass so callers never mistake a failure for
success.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import aiohttp

from .const import REQUEST_TIMEOUT, SHARED_SCENE_ATTEMPTS, SHARED_SCENE_INTERVAL, SHARED_SCENE_LIMIT


class HubError(Exception):
    """The hub did not do what was asked."""


class HubConnectionError(HubError):
    """The hub could not be reached (network error or timeout)."""


class HubResponseError(HubError):
    """The hub answered with an error (non-2xx or ``success: false``)."""

    def __init__(self, path: str, status: int, error: str | None, code: str | None = None) -> None:
        self.path = path
        self.status = status
        self.code = code
        self.error = error or f"HTTP {status}"
        super().__init__(f"{path}: {self.error} (HTTP {status})")


class SharedSceneError(HubError):
    """A shared scene did not end well: ``result`` is ``refused``, ``failed`` or ``unknown``."""

    def __init__(self, result: str, reason: str) -> None:
        self.result = result
        self.reason = reason
        super().__init__(f"{result}: {reason}")


@dataclass(frozen=True)
class SharedScenes:
    """The hub's scenes for several matrices, and the connection of each matrix, by ID."""

    #: ``{scene_id: name}``
    scenes: dict[str, str]
    #: ``{device_id: name}``
    matrices: dict[str, str]
    #: ``{device_id: state}``, empty when it could not be read.
    states: dict[str, str]


def _validate_auth_status(auth: Any) -> dict[str, Any]:
    """Require a well-formed ``/api/auth/status`` payload so malformed answers fail closed."""
    if not isinstance(auth, dict):
        raise HubResponseError("/api/auth/status", 200, "the hub returned a malformed auth status")
    control_pin_set = auth.get("control_pin_set")
    session_level = auth.get("session_level")
    if (
        not isinstance(control_pin_set, bool)
        or not isinstance(session_level, str)
        or session_level not in ("none", "control", "admin")
        or ("admin_pin_set" in auth and not isinstance(auth["admin_pin_set"], bool))
        or ("device_remembered" in auth and not isinstance(auth["device_remembered"], bool))
    ):
        raise HubResponseError("/api/auth/status", 200, "the hub returned a malformed auth status")
    return auth


class HubClient:
    """The hub at ``http://host:port``."""

    def __init__(self, session: aiohttp.ClientSession, host: str, port: int, api_key: str | None = None) -> None:
        self._session = session
        self.host = host
        self.port = port
        self.api_key = api_key
        # An IPv6 literal needs brackets in a URL (found by the ha validation client on Docker Desktop).
        url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self.base_url = f"http://{url_host}:{port}"
        self._timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        #: Whether the hub has shared scenes; None until it was asked.
        self._has_shared_scenes: bool | None = None
        self._probe_after = 0.0

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None, *, envelope: bool = True
    ) -> Any:
        """One request; returns the ``data`` member of a successful answer.

        With ``envelope=False`` (the ``/api/auth/*`` routes, which answer a bare
        JSON object) a 2xx answer is returned whole.
        """
        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self.api_key:
            kwargs["headers"] = {"X-API-Key": self.api_key}
        if payload is not None:
            kwargs["json"] = payload
        try:
            async with self._session.request(method, f"{self.base_url}{path}", **kwargs) as resp:
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = None
                status = resp.status
        except (TimeoutError, aiohttp.ClientError) as err:
            self._has_shared_scenes = None  # the hub may come back with another setting or version
            raise HubConnectionError(f"{method} {path}: {err or type(err).__name__}") from err
        if not isinstance(body, dict):
            raise HubResponseError(path, status, "the hub sent no JSON answer")
        if not envelope:
            if not 200 <= status < 300:
                raise HubResponseError(path, status, body.get("error"))
            return body
        if not 200 <= status < 300 or body.get("success") is not True:
            raise HubResponseError(path, status, body.get("error"), body.get("code"))
        return body.get("data")

    async def get(self, path: str) -> Any:
        return await self._request("GET", path)

    async def post(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        return await self._request("POST", path, payload)

    # ------------------------------------------------------------ reads

    async def health(self) -> dict[str, Any]:
        """``/api/health``: answers while the hub runs, even if the matrix is offline."""
        data = await self.get("/api/health")
        return data if isinstance(data, dict) else {}

    async def status(self) -> dict[str, Any]:
        """``/api/status``: routing (``{"1": 2, ...}``), names, power."""
        data = await self.get("/api/status")
        if not isinstance(data, dict):
            raise HubResponseError("/api/status", 200, "the hub returned null status data")
        return data

    async def outputs(self) -> list[dict[str, Any]]:
        data = await self.get("/api/status/outputs")
        return list((data or {}).get("outputs") or [])

    async def inputs(self) -> list[dict[str, Any]]:
        data = await self.get("/api/status/inputs")
        return list((data or {}).get("inputs") or [])

    async def device(self) -> dict[str, Any]:
        """``/api/status/device``: model, firmware version, MAC (needs the matrix online)."""
        data = await self.get("/api/status/device")
        return dict((data or {}).get("device") or {})

    async def auth_status(self) -> dict[str, Any]:
        """``/api/auth/status``: which locks are set and what this client may do.

        ``control_pin_set`` says whether control commands need a key at all;
        ``session_level`` is ``"control"`` when the hub accepts this client's
        API key and ``"none"`` when it does not. Reading it changes nothing on
        the hub and counts no PIN attempt. Missing or mistyped fields raise
        :class:`HubResponseError` so callers fail closed.
        """
        return _validate_auth_status(await self._request("GET", "/api/auth/status", envelope=False))

    async def control_allowed(self) -> bool:
        """Whether the hub will accept this client's control commands (routing, power, CEC)."""
        auth = _validate_auth_status(await self.auth_status())
        return (not auth["control_pin_set"]) or auth["session_level"] in ("control", "admin")

    async def shared_scenes(self) -> SharedScenes | None:
        """The scenes for several matrices; None when the hub has none, now or in this version.

        Retry an absent capability after a minute even if a restart fell between polls.
        """
        prefix = "/api/multi-matrix"
        if self._has_shared_scenes is None or (not self._has_shared_scenes and time.monotonic() >= self._probe_after):
            try:
                self._has_shared_scenes = (await self.get(prefix)).get("running") is True
            except HubResponseError as err:
                if err.status != 404:
                    raise
                self._has_shared_scenes = False  # an older hub has no such address
            self._probe_after = time.monotonic() + 60
        if not self._has_shared_scenes:
            return None
        try:
            scenes, devices, setup = [await self.get(prefix + path) for path in ("/scenes", "/devices", "/setup")]
        except HubResponseError as err:
            if err.code == "not_available":
                self._has_shared_scenes = None
            raise
        names = {device["device_id"]: device["name"] for device in setup["setup"]["devices"]}
        return SharedScenes(
            scenes={item["scene"]["scene_id"]: item["scene"]["name"] for item in scenes},
            matrices={item["device_id"]: names.get(item["device_id"], item["device_id"]) for item in devices},
            states={item["device_id"]: item["state"] for item in devices},
        )

    # ------------------------------------------------------------ writes

    async def run_shared_scene(self, scene_id: str) -> None:
        """Run a shared scene once and wait for its end; anything but success raises :class:`SharedSceneError`.

        The component ships on its own, so this repeats the rules of ``follow_shared_run`` in the hub's
        ``hub_client.py``. ``tests/test_shared_scene_clients.py`` checks both against one hub.
        """
        loop = asyncio.get_running_loop()
        end = loop.time() + SHARED_SCENE_LIMIT
        start = f"/api/multi-matrix/scenes/{quote(scene_id, safe='')}/run"
        body = {"idempotency_key": uuid4().hex}
        run: dict[str, Any] | None = None
        lost = 0
        while True:
            try:
                async with asyncio.timeout_at(end):
                    run = await (self.post(start, body) if run is None else self.get(f"/api/multi-matrix/runs/{run['run_id']}"))
            except (TimeoutError, HubConnectionError):
                lost += run is None
            except HubResponseError as err:
                if run is None and (err.status < 400 or (err.status >= 500 and err.code is None)):
                    lost += 1  # not an answer of the scene API: the start may have worked
                elif run is None and lost:
                    raise SharedSceneError(
                        "unknown", f"the hub's first answer was lost, and then it said: {err.error}"
                    ) from err
                elif run is None:
                    missing_key = "the hub wants an API key that may send commands; enter one in the settings of this integration"
                    raise SharedSceneError("refused", missing_key if err.status in (401, 403) else err.error) from err
            if run is not None and run["finished"]:
                return _check_run(run)
            if run is None and (lost >= SHARED_SCENE_ATTEMPTS or loop.time() + SHARED_SCENE_INTERVAL >= end):
                raise SharedSceneError("unknown", "the hub did not answer, so the scene may or may not have started")
            if loop.time() + SHARED_SCENE_INTERVAL >= end:
                raise SharedSceneError(
                    "unknown", f"the scene was not over after {SHARED_SCENE_LIMIT} seconds and may still be running"
                )
            await asyncio.sleep(SHARED_SCENE_INTERVAL)

    async def route(self, output: int, input_num: int) -> None:
        await self.post(f"/api/output/{output}/source", {"input": input_num})

    async def recall_preset(self, preset: int) -> None:
        await self.post(f"/api/preset/{preset}")

    async def set_power(self, on: bool) -> None:
        await self.post("/api/power/on" if on else "/api/power/off")

    async def set_mute(self, output: int, muted: bool) -> None:
        await self.post(f"/api/output/{output}/mute", {"muted": muted})

    async def set_stream(self, output: int, enabled: bool) -> None:
        await self.post(f"/api/output/{output}/enable", {"enabled": enabled})

    async def reboot(self) -> None:
        await self.post("/api/system/reboot")

    async def send_cec(self, port_type: str, port: int, command: str) -> None:
        await self.post(f"/api/cec/{port_type}/{port}/{command}")


def _check_run(run: dict[str, Any]) -> None:
    """Only a run whose every step is confirmed is done."""
    steps = [step for step in run["steps"] if step["state"] != "confirmed"]
    if not steps:
        return
    named = [
        f"{step['step_id']} {step['state']}" + (f" ({why})" if (why := step["detail"] or step["outcome"]) else "")
        for step in steps
    ]
    more = f" and {len(named) - 5} more" if len(named) > 5 else ""
    failed = all(step["state"] in ("failed", "skipped", "cancelled") for step in steps)
    raise SharedSceneError(
        "failed" if failed else "unknown",
        f"{len(steps)} of {len(run['steps'])} steps are not confirmed: {', '.join(named[:5])}{more}",
    )
