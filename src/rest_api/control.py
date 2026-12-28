"""
Control endpoints for preset, switch, and power operations.
"""

import asyncio
import hashlib
import json
import logging

from aiohttp import web

from _file_io import atomic_write_json
from hub.runtime.actions import command_operation, direct_command, run_rest_action

from .utils import _json_response, get_input_names, get_matrix_device, require_connected, safe_error_message
from .validation import BadRequestError, parse_json_object, require_field, validate_port
from .websocket import broadcast_status_update

_LOG = logging.getLogger("rest_api.control")

# Default output for input cycling (can be overridden via query param)
DEFAULT_CYCLE_OUTPUT = 1

# Per-output locks for input cycling. Without these, two concurrent
# /api/input/next requests for the same output can both read the same
# ``current_input`` and both compute the same ``next_input`` — the
# second press effectively becomes a no-op.
_cycle_locks: dict[int, asyncio.Lock] = {
    i: asyncio.Lock() for i in range(1, 10)
}

# Serialises custom preset saves (API-14): each one temporarily re-routes the
# displays, and two interleaved saves would store and restore each other's
# temporary routing. Created on first use (bound to the running loop).
_preset_save_lock: asyncio.Lock | None = None


def _get_preset_save_lock() -> asyncio.Lock:
    global _preset_save_lock
    if _preset_save_lock is None:
        _preset_save_lock = asyncio.Lock()
    return _preset_save_lock


@require_connected
async def handle_preset(request: web.Request) -> web.Response:
    """Recall a preset."""

    try:
        preset_num = int(request.match_info["preset"])
        if preset_num < 1 or preset_num > 8:
            return _json_response(False, error="Preset must be 1-8", status=400)

        _LOG.info(f"REST API: Recalling preset {preset_num}")

        result = await run_rest_action("preset", str(preset_num))
        success = result.success

        if success:
            # Announced once the matrix accepted it; the routing it changed follows as
            # routing_change events from the hub's event stream (docs/api/WEBSOCKET.md).
            from .utils import get_runtime

            if get_runtime() is None:
                await broadcast_status_update("preset_recall", {"preset": preset_num})
            return _json_response(
                True,
                {
                    "preset": preset_num,
                    "name": f"Preset {preset_num}",
                    "message": f"Preset {preset_num} activated",
                },
            )
        elif result.code == "execution_error":
            return _json_response(
                False,
                error=result.error or f"Failed to recall preset {preset_num}",
                status=result.status_code or 500,
            )
        else:
            await broadcast_status_update("preset_recall_failed", {"preset": preset_num})
            return _json_response(False, error=f"Failed to recall preset {preset_num}", status=500)
    except ValueError:
        return _json_response(False, error="Invalid preset number", status=400)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "recalling preset"), status=500)


async def handle_switch(request: web.Request) -> web.Response:
    """Route an input to an output, or to all outputs if output is not specified."""
    matrix_device = get_matrix_device()

    if matrix_device is None:
        connected = False
        unavailable_error = "Matrix device not configured"
    else:
        connected = matrix_device.connected
        unavailable_error = "Matrix not connected"

    try:
        data = await parse_json_object(request)
        # Check for unknown fields
        allowed_fields = {"input", "output"}
        extra = set(data.keys()) - allowed_fields
        if extra:
            if connected:
                return _json_response(False, error=f"Unknown fields: {sorted(extra)}", status=400)
            return _json_response(False, error=unavailable_error, status=503)
        input_num = validate_port(require_field(data, "input", "'input' is required"), "Input")
        output_num = data.get("output")
        if output_num is not None:
            output_num = validate_port(output_num, "Output")
    except BadRequestError as exc:
        if connected:
            return exc.response()
        # An invalid unavailable route is still reported as unavailable (503), but
        # its ports must not be published: nothing failed to route yet.
        return _json_response(False, error=unavailable_error, status=503)
    except Exception as e:
        if connected:
            return _json_response(False, error=safe_error_message(e, "switching routing"), status=500)
        # Unavailable precedence (R1): a body-read error such as an over-limit
        # body on an unavailable matrix is still reported as unavailable, never a
        # server error.
        return _json_response(False, error=unavailable_error, status=503)

    if not connected:
        # A syntactically valid route against an unavailable matrix (unconfigured
        # or disconnected) is a refused route: emit the documented failure event
        # and 503, no mutation.
        if output_num is None:
            await broadcast_status_update("switch_all_failed", {"input": input_num})
        else:
            await broadcast_status_update("switch_failed", {"input": input_num, "output": output_num})
        return _json_response(False, error=unavailable_error, status=503)

    try:
        # If output is not specified, route to ALL outputs
        if output_num is None:
            _LOG.info(f"REST API: Switching input {input_num} to ALL outputs")

            # The routing changes are announced by the hub's event stream (routing_change per
            # output that changed), whichever client or device made them (docs/api/WEBSOCKET.md).
            success = await direct_command("switch", input_num, None)

            if success:
                return _json_response(
                    True,
                    {
                        "input": input_num,
                        "output": "all",
                        "message": f"Input {input_num} routed to all outputs",
                    },
                )
            else:
                await broadcast_status_update("switch_all_failed", {"input": input_num})
                return _json_response(False, error="Failed to switch routing", status=500)

        # Single output routing
        _LOG.info(f"REST API: Switching input {input_num} to output {output_num}")

        success = await direct_command("switch", input_num, output_num)

        if success:
            return _json_response(
                True,
                {
                    "input": input_num,
                    "output": output_num,
                    "message": f"Input {input_num} routed to output {output_num}",
                },
            )
        else:
            await broadcast_status_update("switch_failed", {"input": input_num, "output": output_num})
            return _json_response(False, error="Failed to switch routing", status=500)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "switching routing"), status=500)


async def handle_power_on(request: web.Request) -> web.Response:
    """Power on the matrix."""
    matrix_device = get_matrix_device()

    if matrix_device is None:
        return _json_response(False, error="Matrix device not configured", status=503)

    if not matrix_device.connected:
        return _json_response(False, error="Matrix not connected", status=503)

    try:
        _LOG.info("REST API: Powering on matrix")
        success = await direct_command("power", True)

        if success:
            return _json_response(True, {"message": "Matrix powered on"})
        else:
            return _json_response(False, error="Failed to power on matrix", status=500)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "powering on"), status=500)


async def handle_power_off(request: web.Request) -> web.Response:
    """Power off the matrix."""
    matrix_device = get_matrix_device()

    if matrix_device is None:
        return _json_response(False, error="Matrix device not configured", status=503)

    if not matrix_device.connected:
        return _json_response(False, error="Matrix not connected", status=503)

    try:
        _LOG.info("REST API: Powering off matrix")
        success = await direct_command("power", False)

        if success:
            return _json_response(True, {"message": "Matrix powered off"})
        else:
            return _json_response(False, error="Failed to power off matrix", status=500)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "powering off"), status=500)


def _cycle_query(request: web.Request) -> bool:
    value = request.query.get("cycle", "true")
    if value not in ("true", "false"):
        raise BadRequestError("'cycle' must be true or false")
    return value == "true"


async def _cycle_input(direction: str, output_num: int, *, cycle: bool = True) -> tuple[int, int, bool]:
    from .utils import get_runtime

    runtime = get_runtime()
    step = 1 if direction == "next" else -1
    if runtime is not None:
        from hub.runtime.actions import _cycle_observation

        _cycle_observation.set(None)
        try:
            # Await directly in this task: a spawned task's ContextVar writes
            # would not return to the REST request that needs the readback.
            success = await runtime.commands.cycle_input(direction, output_num, cycle=cycle)
            previous, target = _cycle_observation.get() or (1, 1)
            return previous, target, success
        finally:
            _cycle_observation.set(None)
    async with _cycle_locks[output_num]:
        current = await get_matrix_device().get_current_input_for_output(output_num)
        current = 1 if current is None else current
        target = current + step
        target = (target - 1) % 8 + 1 if cycle else min(8, max(1, target))
        success = await direct_command("switch", target, output_num)
        return current, target, success


async def handle_input_next(request: web.Request) -> web.Response:
    """Cycle to the next input on the specified output (default: output 1)."""
    matrix_device = get_matrix_device()
    input_names = get_input_names()

    if matrix_device is None:
        return _json_response(False, error="Matrix device not configured", status=503)

    if not matrix_device.connected:
        return _json_response(False, error="Matrix not connected", status=503)

    try:
        # Get output from query param, default to 1
        output_num = int(request.query.get("output", DEFAULT_CYCLE_OUTPUT))
        if output_num < 1 or output_num > 8:
            return _json_response(False, error="Output must be 1-8", status=400)

        current_input, next_input, success = await _cycle_input("next", output_num, cycle=_cycle_query(request))
        input_name = input_names.get(next_input, f"Input {next_input}")

        if success:
            return _json_response(
                True,
                {
                    "previous_input": current_input,
                    "current_input": next_input,
                    "input_name": input_name,
                    "output": output_num,
                    "message": f"Switched to {input_name} on output {output_num}",
                },
            )
        else:
            return _json_response(False, error="Failed to switch input", status=500)
    except BadRequestError as exc:
        return exc.response()
    except ValueError:
        return _json_response(False, error="Invalid output number", status=400)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "cycling to next input"), status=500)


async def handle_input_previous(request: web.Request) -> web.Response:
    """Cycle to the previous input on the specified output (default: output 1)."""
    matrix_device = get_matrix_device()
    input_names = get_input_names()

    if matrix_device is None:
        return _json_response(False, error="Matrix device not configured", status=503)

    if not matrix_device.connected:
        return _json_response(False, error="Matrix not connected", status=503)

    try:
        # Get output from query param, default to 1
        output_num = int(request.query.get("output", DEFAULT_CYCLE_OUTPUT))
        if output_num < 1 or output_num > 8:
            return _json_response(False, error="Output must be 1-8", status=400)

        current_input, prev_input, success = await _cycle_input("previous", output_num, cycle=_cycle_query(request))
        input_name = input_names.get(prev_input, f"Input {prev_input}")

        if success:
            return _json_response(
                True,
                {
                    "previous_input": current_input,
                    "current_input": prev_input,
                    "input_name": input_name,
                    "output": output_num,
                    "message": f"Switched to {input_name} on output {output_num}",
                },
            )
        else:
            return _json_response(False, error="Failed to switch input", status=500)
    except BadRequestError as exc:
        return exc.response()
    except ValueError:
        return _json_response(False, error="Invalid output number", status=400)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "cycling to previous input"), status=500)


async def handle_output_source(request: web.Request) -> web.Response:
    """Set the input source for a specific output."""
    matrix_device = get_matrix_device()
    input_names = get_input_names()

    if matrix_device is None:
        connected = False
        unavailable_error = "Matrix device not configured"
    else:
        connected = matrix_device.connected
        unavailable_error = "Matrix not connected"

    try:
        output_num = int(request.match_info["output"])
        if output_num < 1 or output_num > 8:
            if connected:
                return _json_response(False, error="Output must be 1-8", status=400)
            return _json_response(False, error=unavailable_error, status=503)

        data = await parse_json_object(request)
        input_num = validate_port(require_field(data, "input", "'input' is required in body"), "Input")
    except BadRequestError as exc:
        if connected:
            return exc.response()
        return _json_response(False, error=unavailable_error, status=503)
    except ValueError:
        if connected:
            return _json_response(False, error="Invalid output/input number", status=400)
        return _json_response(False, error=unavailable_error, status=503)
    except Exception as e:
        if connected:
            return _json_response(False, error=safe_error_message(e, "setting output source"), status=500)
        # Unavailable precedence (R1): a body-read error such as an over-limit
        # body on an unavailable matrix is still reported as unavailable, never a
        # server error.
        return _json_response(False, error=unavailable_error, status=503)

    if not connected:
        # A syntactically valid route against an unavailable matrix (unconfigured
        # or disconnected) is a refused route: emit the documented failure event
        # and 503, no mutation.
        await broadcast_status_update("switch_failed", {"input": input_num, "output": output_num})
        return _json_response(False, error=unavailable_error, status=503)

    try:
        input_name = input_names.get(input_num, f"Input {input_num}")
        _LOG.info(f"REST API: Setting output {output_num} source to input {input_num} ({input_name})")

        success = await direct_command("switch", input_num, output_num)

        if success:
            return _json_response(
                True,
                {
                    "output": output_num,
                    "input": input_num,
                    "input_name": input_name,
                    "message": f"Output {output_num} now showing {input_name}",
                },
            )
        else:
            # The change itself (on success) is announced by the event stream, like every
            # routing change (VAL-05); a refusal is announced here.
            await broadcast_status_update("switch_failed", {"input": input_num, "output": output_num})
            return _json_response(False, error="Failed to set output source", status=500)
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "setting output source"), status=500)


def _restore_path(matrix):
    """One recovery record per endpoint, in the same data directory as the preset catalog."""
    from .device_settings import _settings_path

    if _settings_path is None:
        raise RuntimeError("Preset storage has not been initialized")
    endpoint = f"{matrix.host}:{matrix.port}".encode()
    return _settings_path.parent / f"preset_restore_{hashlib.sha256(endpoint).hexdigest()}.json"


def restore_warning(matrix) -> dict | None:
    from .device_settings import _settings_path

    if _settings_path is None:  # Transport-only adapters have no preset store.
        return None
    try:
        return json.loads(_restore_path(matrix).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _valid_selector(value) -> bool:
    return type(value) is int and 1 <= value <= 8


async def _fresh_routing(matrix) -> dict[int, int]:
    try:
        status = await matrix.get_status(force_refresh=True)
        selectors = status.get("routing") if isinstance(status, dict) else None
        # The firmware can append an "All Output" row after the eight physical outputs.
        if isinstance(selectors, list) and len(selectors) in (8, 9) and all(map(_valid_selector, selectors[:8])):
            return dict(enumerate(selectors[:8], 1))
    except Exception:
        _LOG.warning("Could not verify the live routing", exc_info=True)
    return {}


def _save_fallback(preset: int, routing: dict[int, int]) -> bool:
    from .device_settings import set_preset_routing

    try:
        return set_preset_routing(preset, routing)
    except Exception:
        _LOG.warning("Could not persist the fallback for preset %d", preset, exc_info=True)
        return False


def _clear_previous_fallback(preset: int) -> bool:
    # Clearing an old copy must precede the command. Even a cancelled readback
    # or a failed second disk write must never resurrect the overwritten slot.
    from .device_settings import get_preset_setting

    return not get_preset_setting(preset).get("routing") or _save_fallback(preset, {})


async def _read_saved_slot(matrix, preset: int) -> dict[int, int] | None:
    """Read only the saved slot, bypassing both the routing snapshot and catalog TTL."""
    try:
        slot = await matrix.get_preset_info(preset)
        if (not isinstance(slot, dict) or type(slot.get("preset")) is not int or slot["preset"] != preset):
            return None
        if slot.get("saved") is False and slot.get("routing") == {}:
            return {}
        if slot.get("saved") is True:
            routing = slot.get("routing")
            if isinstance(routing, dict) and len(routing) == 8 and all(
                _valid_selector(k) and _valid_selector(v) for k, v in routing.items()
            ):
                return routing
    except Exception:
        _LOG.warning("Could not read saved slot %d", preset, exc_info=True)
    return None


async def _reconcile(matrix, warning: dict) -> web.Response:
    # A retry can only check the picture. Never replay a possibly completed save.
    live = await _fresh_routing(matrix)
    expected = warning["expected"]
    missing = sorted(int(port) for port, src in expected.items() if live.get(int(port)) != src)
    if expected and not missing:
        _restore_path(matrix).unlink()
        warning.update(restored=True, failed_restore=[], reconciliation_required=False)
        message = "Original routing confirmed. No new save was sent. Check the preset before saving again."
    else:
        if warning["failed_restore"] != missing:
            warning["failed_restore"] = missing
            atomic_write_json(_restore_path(matrix), warning)
        message = "No new save was sent. Restore the indicated outputs to their original inputs, then retry to verify."
    return _json_response(False, warning, error=message, status=409)


async def _restore_outputs(matrix, expected: dict[int, int]) -> list[int]:
    failed = set()
    cancelled = None
    for port, src in expected.items():
        while True:
            try:
                if not await direct_command("switch", src, port):
                    failed.add(port)
                break
            except asyncio.CancelledError as exc:
                # A repeated cancellation must not skip cleanup. Only retry the restore.
                cancelled = exc
            except Exception:
                failed.add(port)
                _LOG.exception("Failed to restore output %s", port)
                break
    live = await _fresh_routing(matrix)
    failed.update(port for port, src in expected.items() if live.get(port) != src)
    if cancelled is not None:
        raise cancelled
    return sorted(failed)


async def _save_custom(matrix, preset: int, routing: dict[int, int]) -> web.Response:
    original = await _fresh_routing(matrix)
    if not original:
        return _json_response(False, error="Could not read the current routing to restore; preset not saved", status=503)

    expected = {port: original[port] for port in routing}
    result = {
        "preset": preset,
        "saved": None,
        "restored": False,
        "expected": expected,
        "failed_restore": sorted(expected),
        "reconciliation_required": True,
    }
    # Establish the hold before changing a display. Even a crash mid-save
    # must leave the original selectors available for manual recovery.
    path = _restore_path(matrix)
    atomic_write_json(path, result)
    attempted = {}
    try:
        for port, src in routing.items():
            attempted[port] = original[port]
            if not await direct_command("switch", src, port):
                result["saved"] = False
                break
        else:
            if not _clear_previous_fallback(preset):
                result["saved"] = False
                result["storage_error"] = True
            else:
                result["saved"] = await direct_command("save_preset", preset)
    except Exception:
        _LOG.exception("Could not complete preset %d save", preset)
    finally:
        failed = await _restore_outputs(matrix, attempted)
        result.update(restored=not failed, failed_restore=failed, reconciliation_required=bool(failed))
        if failed:
            atomic_write_json(path, result)
        else:
            path.unlink()

    actual = None
    if result["saved"]:
        actual = await _read_saved_slot(matrix, preset)
        if actual == {}:
            result["saved"] = False
            if failed:
                atomic_write_json(path, result)
        result["slot_verified"] = bool(actual) and actual == {**original, **routing}
        result["fallback_persisted"] = _save_fallback(preset, actual) if actual else False
    if failed:
        _LOG.error("Preset %d restore unconfirmed on outputs %s", preset, failed)
        return _json_response(
            False, result, status=500,
            error="Routing restoration unconfirmed. Restore the indicated outputs, then retry to verify before saving.",
        )
    if result.get("storage_error"):
        return _json_response(False, result, error="Could not invalidate the previous fallback. No preset saved.", status=500)
    if not result["saved"]:
        return _json_response(False, result, error=f"Failed to save preset {preset}", status=500)
    if actual and not result["slot_verified"]:
        return _json_response(False, result, error="Saved slot differs from requested routing. Check it before use.", status=500)
    return _json_response(True, {**result, "routing": routing, "message": f"Custom routing saved to preset {preset}"})


@require_connected
async def handle_preset_save(request: web.Request) -> web.Response:
    """Save current routing or a custom routing mapping to a preset."""
    matrix = get_matrix_device()
    try:
        preset = int(request.match_info["preset"])
        if not 1 <= preset <= 8:
            return _json_response(False, error="Preset must be 1-8", status=400)
    except ValueError:
        return _json_response(False, error="Invalid preset number", status=400)

    try:
        body = await parse_json_object(request, allow_empty=True)
        routing = body.get("routing")
        if routing is not None and not isinstance(routing, dict):
            return _json_response(False, error="'routing' must be an object of output: input", status=400)
        parsed = {
            validate_port(port, message="Outputs and inputs must be 1-8"):
                validate_port(src, message="Outputs and inputs must be 1-8")
            for port, src in (routing or {}).items()
        }

        async with _get_preset_save_lock(), command_operation():
            warning = restore_warning(matrix)
            if warning is not None:
                return await _reconcile(matrix, warning)
            if parsed:
                return await _save_custom(matrix, preset, parsed)
            if not _clear_previous_fallback(preset):
                return _json_response(False, error="Could not invalidate the previous fallback. No preset saved.", status=500)
            if not await direct_command("save_preset", preset):
                return _json_response(False, error=f"Failed to save preset {preset}", status=500)

            # An unreadable slot invalidates the old fallback. A cached or
            # even freshly sampled live route cannot prove what was saved.
            routes = await _read_saved_slot(matrix, preset)
            if routes == {}:
                return _json_response(False, {"preset": preset, "saved": False, "slot_verified": False},
                                      error="Preset slot is empty after saving. Check the matrix.", status=500)
            persisted = _save_fallback(preset, routes) if routes else False
            return _json_response(True, {
                "preset": preset,
                "saved": True,
                "slot_verified": bool(routes),
                "fallback_persisted": persisted,
                "message": f"Current routing saved to preset {preset}",
            })
    except BadRequestError as exc:
        return exc.response()
    except Exception as e:
        return _json_response(False, error=safe_error_message(e, "saving preset"), status=500)
