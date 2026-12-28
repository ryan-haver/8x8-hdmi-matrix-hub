"""
Scene REST endpoints — Phase 7 compatibility shim.

This module is kept for backward compatibility. All scene endpoints
delegate to the Profile handlers since Scene and Profile are the same
underlying concept (Profile was introduced as the new name; Scene is
the legacy alias).

The ``/api/scene/*`` routes continue to work so existing clients and
saved automations don't break, but new code should target the
``/api/profile/*`` routes which are the canonical names.

Endpoints exposed:

- GET    /api/scenes                       — alias for /api/profiles
- GET    /api/scene/{scene_id}             — alias for /api/profile/{profile_id}
- POST   /api/scene                        — alias for /api/profile
- DELETE /api/scene/{scene_id}             — alias for /api/profile/{profile_id}
- POST   /api/scene/{scene_id}/recall      — alias for /api/profile/{profile_id}/recall
- POST   /api/scene/save-current           — capture current matrix state as a new profile
- GET/POST/PUT /api/scene/{scene_id}/cec   — alias for /api/profile/{profile_id}/cec
- POST   /api/scene/{scene_id}/cec/auto-resolve — alias for /api/profile/{profile_id}/cec/auto-resolve
"""

import json
import logging
import uuid

from aiohttp import web

from device_codes import hdr_from_device
from hub.runtime.actions import catalog_changes

from .profiles import (
    handle_create_profile,
    handle_delete_profile,
    handle_get_profile,
    handle_list_profiles,
    handle_profile_cec_config,
    handle_recall_profile,
)
from .validation import ICON_MAX_LENGTH, NAME_MAX_LENGTH, BadRequestError, optional_string, parse_json_object

_LOG = logging.getLogger("rest_api.scenes")

# =============================================================================
# Profile handler aliases with URL-key normalization
# =============================================================================
#
# The scene routes are registered as ``/api/scene/{scene_id}/...`` so
# ``request.match_info`` carries ``scene_id`` rather than the
# ``profile_id`` that the underlying profile handlers expect. Each
# wrapper below copies the key before delegating. ``handle_list_scenes``
# and ``handle_create_scene`` don't need normalization (the former
# lists all profiles, the latter reads the id from the JSON body).


def _alias_with_id_key(handler):
    """Return an async wrapper that copies scene_id into profile_id before calling ``handler``."""

    async def wrapper(request: web.Request) -> web.Response:
        if "profile_id" not in request.match_info and "scene_id" in request.match_info:
            request.match_info["profile_id"] = request.match_info["scene_id"]
        return await handler(request)

    wrapper.__name__ = getattr(handler, "__name__", "alias")
    return wrapper


def _clone_response_with_renamed_key(response: web.Response, key_map: dict[str, str]) -> web.Response:
    """Clone ``response`` with JSON body keys renamed per ``key_map``.

    aiohttp Response bodies are bytes; we re-parse, rename, and emit a new
    Response so the body shape matches what the legacy /api/scene/*
    callers expect (e.g. ``scenes`` instead of ``profiles``).
    """
    body = response.body
    if not isinstance(body, (bytes, bytearray)):
        # Streamed Payload / empty body: nothing to rename (json.loads would
        # raise TypeError here, which was handled the same way).
        return response
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return response
    if isinstance(payload, dict) and "data" in payload and isinstance(payload["data"], dict):
        for old_key, new_key in key_map.items():
            if old_key in payload["data"]:
                payload["data"][new_key] = payload["data"].pop(old_key)
    new_body = json.dumps(payload).encode("utf-8")
    # Strip Content-Type from the cloned headers — web.Response would
    # raise "passing both Content-Type header and content_type" otherwise.
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-type"}
    return web.Response(
        body=new_body,
        status=response.status,
        content_type="application/json",
        headers=headers,
    )


async def handle_list_scenes(request: web.Request) -> web.Response:
    """Alias for ``handle_list_profiles`` that renames ``profiles`` → ``scenes``."""
    response = await handle_list_profiles(request)
    return _clone_response_with_renamed_key(response, {"profiles": "scenes"})


handle_create_scene = handle_create_profile
handle_get_scene = _alias_with_id_key(handle_get_profile)
handle_delete_scene = _alias_with_id_key(handle_delete_profile)


async def handle_recall_scene(request: web.Request) -> web.Response:
    """Alias for ``handle_recall_profile`` that normalizes the URL key and
    renames the response ``profile`` field to ``scene`` for backward compat.
    """
    if "profile_id" not in request.match_info and "scene_id" in request.match_info:
        request.match_info["profile_id"] = request.match_info["scene_id"]
    response = await handle_recall_profile(request)
    return _clone_response_with_renamed_key(response, {"profile": "scene"})


async def handle_scene_cec_config(request: web.Request) -> web.Response:
    """Alias for ``handle_profile_cec_config`` that normalizes the URL key."""
    if "profile_id" not in request.match_info and "scene_id" in request.match_info:
        request.match_info["profile_id"] = request.match_info["scene_id"]
    return await handle_profile_cec_config(request)


# =============================================================================
# Handlers without a direct profile equivalent — kept as compatibility shims.
# =============================================================================


def _complete(values: object, count: int = 8) -> list | None:
    """The first ``count`` entries of a device array, or None if it has fewer."""
    if isinstance(values, list) and len(values) >= count:
        return values[:count]
    return None


async def _capture_current_outputs(matrix_device) -> tuple[dict[int, dict] | None, str | None]:
    """Read the state of all 8 outputs for save-current: ``(outputs, None)`` or ``(None, reason)``.

    Routing comes from ``get video status`` (``allsource``; the real device's
    ``get output status`` has none, MCU V1.10.01 capture), the output
    settings from ``get output status``. Both reads must succeed and carry an
    entry for every output (the device appends a ninth entry that is not an
    output, HIL-04); otherwise the capture fails (API-27).
    """
    if hasattr(matrix_device, "get_output_status"):
        # Only use a declared capability: generic mocks can invent arbitrary
        # instance attributes, while legacy OreiMatrix keeps its existing reads.
        fresh_capture = callable(getattr(type(matrix_device), "capture_current_status", None))
        if fresh_capture:
            status, video = await matrix_device.capture_current_status()
        else:
            from orei_matrix import OreiMatrix

            # A standalone real transport has its own TTL cache. Keep simple
            # legacy doubles compatible without mistaking a mock's invented
            # attributes or spoofed __class__ for a declared method contract.
            if issubclass(type(matrix_device), OreiMatrix):
                status = await matrix_device.get_output_status(force_refresh=True)
            else:
                status = await matrix_device.get_output_status()
        if not isinstance(status, dict):
            return None, "the output status read failed"
        if not fresh_capture:
            video = await matrix_device.get_video_status() if hasattr(matrix_device, "get_video_status") else None
        allsource = _complete((video or {}).get("allsource")) or _complete(status.get("allsource"))
        if allsource is None or any(type(src) is not int or not 1 <= src <= 8 for src in allsource):
            return None, "the routing (video status) read failed or was incomplete"
        allout = _complete(status.get("allout"))
        allaudiomute = _complete(status.get("allaudiomute"))
        if allout is None or allaudiomute is None:
            return None, "the output status read was incomplete"
        # API-31: each output's stream state as the matrix reports it (1 on, 0 off);
        # anything else is not a reading and is not replaced with a default.
        if any(type(v) is not int or v not in (0, 1) for v in allout):
            return None, "the output stream state (allout) was not 0 or 1 for every output"
        allhdr = status.get("allhdr") or []
        allhdcp = status.get("allhdcp") or []
        outputs: dict[int, dict] = {}
        for i in range(8):
            outputs[i + 1] = {
                "input": allsource[i],
                "enabled": allout[i] == 1,
                "audio_mute": bool(allaudiomute[i]),
                # scenes store API values: device HDR 0-2 -> 1-3 (HIL-02)
                "hdr_mode": hdr_from_device(allhdr[i]) if i < len(allhdr) else None,
                "hdcp_mode": int(allhdcp[i]) if i < len(allhdcp) else None,
            }
        return outputs, None
    if hasattr(matrix_device, "get_full_status"):
        full = await matrix_device.get_full_status()
        raw_outputs = getattr(full, "outputs", {}) or {}
        outputs = {}
        for out_num, out_data in raw_outputs.items():
            if isinstance(out_data, dict) and isinstance(out_data.get("input"), int):
                outputs[int(out_num)] = {
                    "input": out_data["input"],
                    "enabled": bool(out_data.get("enabled", True)),
                    "audio_mute": bool(out_data.get("audio_mute", False)),
                    "hdr_mode": out_data.get("hdr_mode"),
                    "hdcp_mode": out_data.get("hdcp_mode"),
                }
        if set(outputs) != set(range(1, 9)):
            return None, "the status read did not cover all 8 outputs"
        return outputs, None
    return None, "the matrix device cannot report its status"


@catalog_changes
async def handle_save_current_as_scene(request: web.Request) -> web.Response:
    """POST /api/scene/save-current — capture current matrix state as a new profile.

    Body: ``{"name": "Movie Night", "icon": "🎬"}``

    Reads the current routing from the matrix device and persists it as
    a new Profile via the same code path the regular create endpoint uses.
    """
    from .utils import _json_response, get_matrix_device, get_profile_manager, safe_error_message

    profile_manager = get_profile_manager()
    matrix_device = get_matrix_device()

    if profile_manager is None:
        return _json_response(False, error="Profile manager not initialized", status=503)
    if matrix_device is None:
        return _json_response(False, error="Matrix device not available", status=503)

    try:
        body = await parse_json_object(request)
        name = optional_string(body, "name", max_length=NAME_MAX_LENGTH) or "Captured Scene"
        icon = optional_string(body, "icon", max_length=ICON_MAX_LENGTH) or "📺"
        # Accept an explicit id from the request body for testability
        # and for clients that want stable references.
        profile_id = optional_string(body, "id", max_length=NAME_MAX_LENGTH) or f"scene_{uuid.uuid4().hex[:8]}"

        # API-27: the profile is only created from a complete read of the
        # matrix. A failed or incomplete read is reported (502) and nothing is
        # saved; no output and no routing is ever filled in with a default.
        try:
            outputs, read_error = await _capture_current_outputs(matrix_device)
        except Exception as exc:
            outputs, read_error = None, safe_error_message(exc, "reading matrix status to save a scene")
        if outputs is None:
            return _json_response(
                False,
                error=f"Failed to read matrix status: {read_error}; profile not saved",
                status=502,
            )

        profile = profile_manager.create_profile(
            profile_id=profile_id,
            name=name,
            outputs=outputs,
            icon=icon,
        )
        return _json_response(True, profile.to_dict(), status=200)
    except BadRequestError as exc:
        return exc.response()
    except Exception as exc:
        return _json_response(False, error=safe_error_message(exc, "saving current as scene"), status=500)


@catalog_changes
async def handle_auto_resolve_cec(request: web.Request) -> web.Response:
    """POST /api/scene/{scene_id}/cec/auto-resolve — resolve a profile's CEC targets from its routing.

    Uses ``cec_resolver.resolve_scene_cec_config(active_inputs, active_outputs,
    status)``: navigation/playback go to the lowest active input, volume to an
    audio-only or ARC output (read from the matrix's output status), power to
    the profile's devices. Without an output status (matrix unreachable) the
    resolver falls back to the first output. The result is saved on the
    profile. API-23: this used to call the resolver with the profile object
    and ``.to_dict()`` on the dict it returns, so it always answered 500.
    """
    from cec_resolver import resolve_scene_cec_config

    from .utils import _json_response, get_matrix_device, get_profile_manager, safe_error_message

    profile_manager = get_profile_manager()
    if profile_manager is None:
        return _json_response(False, error="Profile manager not initialized", status=503)

    try:
        scene_id = request.match_info.get("scene_id", "")
        if not scene_id:
            return _json_response(False, error="Scene id required", status=400)

        profile = profile_manager.get_profile(scene_id)
        if profile is None:
            return _json_response(False, error=f"Scene '{scene_id}' not found", status=404)

        active_outputs = sorted(n for n, out in profile.outputs.items() if out.enabled)
        active_inputs = sorted(profile.get_active_inputs())

        output_status: dict = {}
        matrix_device = get_matrix_device()
        if matrix_device is not None and matrix_device.connected:
            try:
                output_status = await matrix_device.get_output_status() or {}
            except Exception as exc:  # noqa: BLE001 - the resolver has a fallback without status
                _LOG.warning("Auto-resolve without output status: %s", exc)

        resolved = resolve_scene_cec_config(active_inputs, active_outputs, output_status)
        if request.query.get("preview") == "1":
            return _json_response(True, resolved)
        updated = profile_manager.update_profile(scene_id, cec_config=resolved)
        if updated is None or updated.cec_config is None:
            return _json_response(False, error="Failed to save the CEC config", status=500)
        return _json_response(True, updated.cec_config.to_dict())
    except Exception as exc:
        return _json_response(False, error=safe_error_message(exc, "auto-resolving CEC config"), status=500)
