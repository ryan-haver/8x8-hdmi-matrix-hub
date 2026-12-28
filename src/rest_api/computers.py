"""Restricted pairing and participant endpoints for desktop clients."""

from __future__ import annotations

import ipaddress
import time
from collections import deque
from typing import Any

from aiohttp import web

from hub.domain.scene_types import SceneRefusedError
from hub.persistence.scene_journal import SceneJournalError
from hub.runtime.computers import CAPABILITIES_VERSION, ComputerError, require, text
from hub.runtime.multi_matrix import ConflictError, NotFoundError

from .security import manager

PREFIX = "/api/multi-matrix/computers/"


def _answer(data: Any = None, status: int = 200, error: str | None = None) -> web.Response:
    return web.json_response({"success": error is None, "data": data, "error": error}, status=status,
                             headers={"Cache-Control": "no-store"})


def add_computer_routes(app: web.Application) -> None:
    # Pairing codes are high entropy and short lived. Limit attempts as well.
    attempts: deque[float] = deque()

    async def endpoint(request: web.Request) -> web.Response:
        hub = getattr(request.app.get("hub_runtime"), "multi_matrix", None)
        if not hub or not hub.running:
            return _answer(None, 503, "Multi-matrix control is unavailable")
        try:
            peer = request.transport.get_extra_info("peername") if request.transport else None
            local = bool(peer and ipaddress.ip_address(peer[0]).is_loopback)
            require(request.secure or local, "Use HTTPS or the local loopback interface for computers", 403)
            security = manager(request)
            require(security.pin_set("admin") and security.pin_set("control"), "Set both admin and control PINs first", 403)
            require(not request.query and not request.headers.get("X-API-Key"), "Use computer credentials", 403)
            require(request.content_length is not None and request.content_length <= 16384, "Invalid body size", 400)
            body = await request.json()
            require(isinstance(body, dict), "Expected an object", 400)
            computers = hub.computers
            if request.path == PREFIX + "admin":
                # The standard middleware has already verified the admin PIN/session.
                data = await hub._whole(computers.admin(body))
            elif request.path == PREFIX + "pair":
                now = time.monotonic()
                while attempts and now - attempts[0] >= 60:
                    attempts.popleft()
                require(len(attempts) < 20, "Wait before pairing again", 429)
                attempts.append(now)
                if body == {"action": "features"}:
                    # Probe without presenting a one-time code to a legacy hub.
                    data = {"capabilities_version": CAPABILITIES_VERSION, "control_only": True}
                else:
                    require(set(body) <= {"code", "control_only"}, "Unexpected pairing field", 400)
                    data = await hub._whole(computers.pair(text(body, "code"), body.get("control_only", False)))
            else:
                token = request.headers.get("X-Computer-Token", "")
                data = await hub._whole(computers.session(token, body))
            return _answer(data)
        except ComputerError as error:
            return _answer(None, error.status, str(error))
        except (SceneRefusedError, ConflictError, NotFoundError):
            return _answer(None, 409, "The scene or its permissions changed. Check its preview.")
        except (OSError, SceneJournalError):
            return _answer(None, 503, "The hub could not verify its records")
        except (ValueError, UnicodeError):
            return _answer(None, 400, "Invalid computer request")

    for action in ("admin", "pair", "session"):
        app.router.add_post(PREFIX + action, endpoint)
