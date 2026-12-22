"""Flic button modular integration for the 8x8 HDMI Matrix Hub."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from hub.persistence import (
    MigrationError,
    SchemaVersionError,
    block_reason,
    flat_map_records,
    is_write_blocked,
    load_versioned_json,
    save_versioned_json,
)
from hub.persistence.migrations import is_button_key
from persistence import get_data_dir

_LOG = logging.getLogger("hub.integrations.flic")

from hub.integrations.base import Integration

_UNKNOWN_KEY = "The hub does not know this API key. Use a key from the hub's settings."
_SHARED_SCENES = "/api/integrations/flic/shared-scenes"
#: How long a press waits for the end of a shared scene, so that the button gets an answer while somebody
#: still looks at it (seconds).
SHARED_SCENE_LIMIT = 8.0


@dataclass(frozen=True)
class FlicIntegrationConfig:
    """Configuration for the Flic button integration."""

    enabled: bool = True
    data_dir: Path | None = None

    @classmethod
    def config_from_env(cls, environ: Mapping[str, str] | None = None) -> FlicIntegrationConfig:
        """Parse configuration from environment mapping.

        Note: FLIC_ENABLED defaults to True unless explicitly set to
        "false" / "0" / "no" / "off" so existing /api/integrations/flic/*
        routes continue working by default while supporting opt-out.
        """
        if environ is None:
            environ = os.environ

        raw_enabled = environ.get("FLIC_ENABLED", "")
        if raw_enabled:
            enabled = raw_enabled.strip().lower() not in {"0", "false", "no", "off"}
        else:
            enabled = True

        data_dir_raw = environ.get("MATRIX_DATA_DIR")
        if data_dir_raw:
            data_dir = Path(data_dir_raw)
        elif "UC_CONFIG_HOME" in environ:
            data_dir = Path(environ["UC_CONFIG_HOME"]) / "data"
        else:
            data_dir = None

        return cls(enabled=enabled, data_dir=data_dir)


class FlicButtonRegistry:
    """Manages persistent registration of Flic buttons."""

    def __init__(self, data_dir: Path | None = None, file_path: Path | None = None) -> None:
        self._data_dir = data_dir
        self._file_path = file_path
        self._buttons: dict[str, dict[str, Any]] = {}
        self._loaded: bool = False

    @property
    def file_path(self) -> Path:
        """Return the persistent file path for registered Flic buttons."""
        if self._file_path is not None:
            return self._file_path
        base = self._data_dir if self._data_dir is not None else get_data_dir()
        return base / "flic_buttons.json"

    def load_if_needed(self, force: bool = False) -> None:
        """Load registered buttons from persistent storage if not already loaded."""
        if self._loaded and not force:
            return

        target_file = self.file_path
        if target_file.exists():
            try:
                raw = load_versioned_json(target_file, default=None)
                if raw is not None:
                    if isinstance(raw, Mapping):
                        records = flat_map_records("flic_buttons.json", raw)
                        self._buttons.clear()
                        self._buttons.update(records)
                    else:
                        self._buttons.clear()
                else:
                    self._buttons.clear()
                _LOG.info("Loaded %d registered Flic buttons from storage", len(self._buttons))
            except (MigrationError, SchemaVersionError) as e:
                _LOG.warning("Failed to load registered Flic buttons: %s", e)
                self._buttons.clear()
            except Exception as e:
                _LOG.warning("Failed to load registered Flic buttons: %s", e)
                self._buttons.clear()
        else:
            self._buttons.clear()
        self._loaded = True

    def save(self, *, versioned: bool = True) -> bool:
        """Save through R2; the legacy versioned keyword never disables safety."""
        if is_write_blocked(self.file_path):
            _LOG.error("Refusing to save %s: %s", self.file_path.name, block_reason(self.file_path))
            return False
        try:
            # The legacy keyword remains accepted, but every writer uses R2's
            # validation, extension preservation and late-file refusal boundary.
            return save_versioned_json(self.file_path, self._buttons, indent=4)
        except Exception as e:
            _LOG.warning("Failed to save registered Flic buttons: %s", e)
            return False

    def register_buttons(self, buttons: list[dict[str, Any]]) -> int:
        """Register buttons reported by Flic hub or API client.

        Returns total count of registered buttons.
        """
        self.load_if_needed()
        if not isinstance(buttons, list):
            raise ValueError("Buttons payload must be a list")

        previous = {k: dict(v) for k, v in self._buttons.items()}
        updated = False
        for btn in buttons:
            if not isinstance(btn, dict) or "bdaddr" not in btn:
                continue
            bdaddr = btn["bdaddr"]
            if not isinstance(bdaddr, str) or not is_button_key(bdaddr):
                continue
            name = btn.get("name", bdaddr)
            serial = btn.get("serial", "")
            if not isinstance(name, str) or not isinstance(serial, str):
                continue

            existing = self._buttons.get(bdaddr)
            if existing is None or existing.get("name") != name or existing.get("serial") != serial:
                new_btn = dict(existing) if existing else {"bdaddr": bdaddr}
                new_btn["bdaddr"] = bdaddr
                new_btn["name"] = name
                new_btn["serial"] = serial
                self._buttons[bdaddr] = new_btn
                updated = True

        if updated:
            if not self.save():
                self._buttons.clear()
                self._buttons.update(previous)
                raise RuntimeError("Failed to save registered Flic buttons")
            _LOG.info("Registered/updated Flic buttons. Total active: %d", len(self._buttons))

        return len(self._buttons)

    def list_buttons(self) -> list[dict[str, Any]]:
        """Return list of all registered buttons with only established public fields."""
        self.load_if_needed()
        return [
            {
                "bdaddr": k,
                "name": b["name"] if isinstance(b.get("name"), str) else k,
                "serial": b["serial"] if isinstance(b.get("serial"), str) else "",
            }
            for k, b in self._buttons.items()
        ]

    def __len__(self) -> int:
        self.load_if_needed()
        return len(self._buttons)


class FlicIntegration(Integration):
    """Modular integration for Flic smart buttons."""

    name: str = "flic"
    env_flag: str = "FLIC_ENABLED"

    def __init__(
        self,
        config: FlicIntegrationConfig | None = None,
        registry: FlicButtonRegistry | None = None,
    ) -> None:
        self.config = config if config is not None else self.config_from_env({})
        self.registry = (
            registry
            if registry is not None
            else FlicButtonRegistry(data_dir=self.config.data_dir)
        )
        self.hub_client: Any = None
        self._started: bool = False

    @classmethod
    def config_from_env(cls, environ: Mapping[str, str]) -> FlicIntegrationConfig:
        """Construct FlicIntegrationConfig from environment mapping."""
        return FlicIntegrationConfig.config_from_env(environ)

    async def start(self, hub_client: Any) -> None:
        """Start the Flic integration and load persisted buttons."""
        self.hub_client = hub_client
        if self.config.enabled:
            self.registry.load_if_needed()
        self._started = True

    async def stop(self) -> None:
        """Stop the Flic integration."""
        self._started = False
        self.hub_client = None

    def health(self) -> dict[str, Any]:
        """Report integration health and registered button count."""
        return {
            "status": "ok" if self.config.enabled else "disabled",
            "enabled": self.config.enabled,
            "registered_buttons_count": len(self.registry) if self.config.enabled else 0,
        }

    async def handle_register(self, request: web.Request) -> web.Response:
        """Handle POST /api/integrations/flic/register."""
        from rest_api.utils import _json_response, safe_error_message
        from rest_api.validation import BadRequestError, parse_json_object

        try:
            body = await parse_json_object(request)
            buttons = body.get("buttons", [])
            if not isinstance(buttons, list):
                return _json_response(False, error="Invalid buttons payload", status=400)
            count = self.registry.register_buttons(buttons)
            return _json_response(True, {"count": count})
        except BadRequestError as e:
            return _json_response(False, error=str(e), status=400)
        except RuntimeError as e:
            return _json_response(False, error=str(e), status=500)
        except Exception as e:
            return _json_response(
                False, error=safe_error_message(e, "registering Flic buttons"), status=500
            )

    async def handle_get_buttons(self, request: web.Request) -> web.Response:
        """Handle GET /api/integrations/flic/buttons."""
        from rest_api.utils import _json_response, safe_error_message

        try:
            buttons = self.registry.list_buttons()
            return _json_response(True, {"buttons": buttons})
        except Exception as e:
            return _json_response(
                False, error=safe_error_message(e, "retrieving Flic buttons"), status=500
            )

    async def handle_list_shared_scenes(self, request: web.Request) -> web.Response:
        """GET /api/integrations/flic/shared-scenes - The action for each shared scene, and the state of the matrices."""
        if _unknown_key(request):
            return _answer(401, None, _UNKNOWN_KEY, "unknown_key")
        read = getattr(self.hub_client, "shared_scenes", None)
        try:
            shared = await read() if read else None
        except Exception as error:
            _LOG.warning("The shared scenes could not be read: %s", type(error).__name__)
            return _answer(503, None, "The hub could not read its shared scenes. Look into the hub's log.", "storage")
        scenes = [
            {**scene, "method": "POST", "path": f"{_SHARED_SCENES}/{scene['id']}/run"}
            for scene in (shared.scenes if shared else [])
        ]
        return _answer(200, {"scenes": scenes, "matrices": shared.matrices if shared else []})

    async def handle_run_shared_scene(self, request: web.Request) -> web.Response:
        """POST /api/integrations/flic/shared-scenes/{scene_id}/run - One press: run the scene and wait for its end.

        The Flic app sends the same request for every press, so the hub makes the key of the run.
        A script that repeats a request after a lost answer sends its own ``idempotency_key``.
        """
        from rest_api.security import manager
        from rest_api.validation import BadRequestError, parse_json_object

        access = manager(request)
        if access.pin_set("control") and access.access_level(request) == "none":
            raise web.HTTPUnauthorized(text="Control unlock or API key required")
        if _unknown_key(request):
            return _answer(401, None, _UNKNOWN_KEY, "unknown_key")
        try:
            body = await parse_json_object(request, allow_empty=True)
        except BadRequestError as error:
            return _answer(400, None, str(error), "bad_request")
        key = body.get("idempotency_key")
        if body.keys() - {"idempotency_key"} or not (
            key is None or (isinstance(key, str) and 1 <= len(key) <= 200 and key.isprintable())
        ):
            return _answer(400, None, "The body is empty or has an idempotency_key of 1 to 200 characters", "bad_request")
        run = getattr(self.hub_client, "run_shared_scene", None)
        if run is None:
            return _answer(503, None, "Multi-matrix control is off or did not start", "not_available")
        ended = await run(
            request.match_info["scene_id"], limit=SHARED_SCENE_LIMIT, key=key, client_id=access.api_key_id(request)
        )
        data = {"result": ended.result, "run_id": ended.run_id, "steps": ended.steps}
        if ended.result == "confirmed":
            return _answer(200, data)
        refusals = {"not_found": 404, "not_available": 503, "storage": 503}
        status = {"failed": 502, "unknown": 504}.get(ended.result) or refusals.get(ended.code, 409)
        return _answer(status, data, ended.message, ended.code or ended.result)

    def routes(self) -> list[tuple[str, str, Callable]]:
        """Return integration routes."""
        return [
            ("POST", "/api/integrations/flic/register", self.handle_register),
            ("GET", "/api/integrations/flic/buttons", self.handle_get_buttons),
            ("GET", _SHARED_SCENES, self.handle_list_shared_scenes),
            ("POST", _SHARED_SCENES + "/{scene_id}/run", self.handle_run_shared_scene),
        ]


def _unknown_key(request: web.Request) -> bool:
    """A key that the hub does not know must not act as the operator, also when no PIN is set."""
    from rest_api.security import manager

    sent = request.headers.get("X-API-Key") or request.query.get("key")
    return bool(sent) and not manager(request).api_key_valid(request)


def _answer(status: int, data: Any, error: str | None = None, code: str | None = None) -> web.Response:
    body = {"success": error is None, "data": data, "error": error}
    return web.json_response(body if error is None else {**body, "code": code}, status=status)
