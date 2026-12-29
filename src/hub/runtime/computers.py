"""Paired controllers and HDMI senders. The hub handles permissions and routes, never pixels."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from _file_io import atomic_write_json

from ..domain.installation_document import MODELS, digest
from ..domain.scene_executor import execution_budget
from ..domain.scene_permissions import Principal
from ..persistence.scene_journal import SceneJournalError

if TYPE_CHECKING:
    from .multi_matrix import MultiMatrix

Doc = dict[str, Any]
Port = tuple[str, str]
PAIR_SECONDS = 300
LEASE_SECONDS = 15
INVITE_SECONDS = 90
PREPARE_SECONDS = 90
VERIFY_SECONDS = 90
MAX_CLIENTS = 64
CAPABILITIES_VERSION = 1
MODES = ("extend", "mirror", "window")


class ComputerError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def require(ok: object, message: str, status: int = 409) -> None:
    if not ok:
        raise ComputerError(message, status)


def text(body: Doc, name: str, limit: int = 80) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > limit:
        raise ComputerError(f"Invalid {name}", 400)
    return value


def port(value: Doc) -> Port:
    return value["device_id"], value["port_id"]


def verifier(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def validate_report(report: Any, control_only: bool) -> Doc:
    """Accept only protocol vocabulary. Never echo or retain arbitrary client data."""
    fields = {"version", "modes", "output_verified", "audio", "permissions", "available"}
    require(isinstance(report, dict) and set(report) == fields, "Invalid capability report", 400)
    require(type(report["version"]) is int and report["version"] == CAPABILITIES_VERSION,
            "Unsupported capability report version", 400)
    require(type(report["output_verified"]) is bool and type(report["available"]) is bool
            and report["audio"] in ("silent", "system_optional"), "Invalid capability report", 400)
    for field, allowed in (("modes", MODES), ("permissions", ("display", "capture", "audio"))):
        values = report[field]
        require(isinstance(values, list) and all(v in allowed for v in values)
                and len(set(values)) == len(values), "Invalid capability report", 400)
    if control_only:
        require(not report["modes"] and not report["output_verified"] and report["audio"] == "silent",
                "Control-only pairing cannot send", 403)
    return {**report, "modes": sorted(report["modes"]), "permissions": sorted(report["permissions"])}


def read_registry(path: Path, installation: str) -> Doc:
    """Read under the hub's installation lock. Never recover a live permit from disk."""
    require(not path.is_symlink(), "Unsafe computer registry")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        marker = path.with_suffix(".required")
        require(not marker.exists() and not marker.is_symlink(), "Missing computer registry. Restore the installation backup.")
        return {"installation_id": installation, "clients": {}, "hold": None, "requests": []}
    require(data["installation_id"] == installation and isinstance(data["clients"], dict),
            "Computer registry belongs to another installation")
    require(isinstance(data["requests"], list) and (data["hold"] is None or isinstance(data["hold"], dict)),
            "Invalid computer registry")
    return data


def validate_routes(setup: Doc, states: list[Doc], destinations: dict[Port, set[Port]],
                    changes: list[Doc], isolated: set[Port], *, switching: bool = False,
                    streaming: set[Port] | None = None) -> None:
    """Check every existing and possible new recipient, including fan-out on untouched outputs."""
    cables: dict[Port, list[Port]] = {}
    for cable in setup["connections"]:
        cables.setdefault(port(cable["from"]), []).append(port(cable["to"]))
    devices = {device["device_id"]: device for device in setup["devices"]}
    matrices = {state["device_id"] for state in states}
    routes: dict[Port, set[Port]] = {}
    for state in states:
        name = state["device_id"]
        require(state["state"] == "ready" and not state["fences"], "Every matrix must be connected and unblocked")
        model = MODELS.get(devices[name]["model_id"])
        outputs = {p["number"] for p in devices[name]["ports"] if p["direction"] == "output"}
        require(model and outputs == set(range(1, model.outputs + 1)), "Document every physical matrix output")
        for output in devices[name]["ports"]:
            if output["direction"] != "output":
                continue
            key = name, output["port_id"]
            selected = state["routes"].get(key[1])
            require(selected, "Unknown output route")
            routes[key] = {(name, selected)}
    before = {key: set(inputs) for key, inputs in routes.items()}
    after = {key: set(inputs) for key, inputs in routes.items()}
    for step in changes:
        if not (command := step["command"]):
            continue
        require(command["kind"] == "route", "Only route scenes are supported")
        name = command["device_id"]
        key = name, command["destination_port_id"]
        require(key in routes, "Unknown route")
        incoming = name, command["source_port_id"]
        routes[key].add(incoming)
        after[key] = {incoming}

    def sinks(output: Port, mapping: dict[Port, set[Port]], path: frozenset[Port]) -> set[Port]:
        require(output not in path, "Circular HDMI path")
        found = set()
        require(output in cables, "A selected output has no documented destination")
        for plug in cables[output]:
            if plug[0] in matrices:
                for out, inputs in mapping.items():
                    if plug in inputs:
                        if streaming is not None:
                            require(out in streaming, "Verify that every selected matrix output stream is enabled")
                        found.update(sinks(out, mapping, path | {output}))
            else:
                require(all(p["direction"] == "input" for p in devices[plug[0]]["ports"]),
                        "A splitter cannot guarantee recipient isolation")
                found.add(plug)
        return found

    for source, wanted in destinations.items():
        if source in isolated and not switching:
            require(not sinks(source, before, frozenset()), "Route receivers away from this PC before preparation")
        require(sinks(source, after, frozenset()) == wanted, "The signal could reach an unintended receiver")
        require(sinks(source, routes, frozenset()) <= wanted, "A transient route could reach another receiver")


class Computers:
    """One short-lived group at a time. No session is resumed by a process restart."""

    def __init__(self, hub: MultiMatrix, path: Path, data: Doc):
        self.hub = hub
        self.path = path
        self.data = data
        self.lock = asyncio.Lock()
        self.seen: dict[str, float] = {}
        self.reports: dict[str, tuple[float, Doc]] = {}
        self.group: Doc | None = None
        self.worker: asyncio.Task[None] | None = None
        self.now = time.monotonic

    @property
    def reserved(self) -> bool:
        return self.data["hold"] is not None

    def principals(self, original: Any) -> Any:
        """The scene gate calls this again before each send, including queued schedules."""
        if not self.reserved:
            return original
        g = self.group
        if not g or g["state"] not in ("preparing", "routing") or self.expired(g):
            return {}
        if g["state"] == "routing":
            # The gate invokes this synchronously at the actual send. Check every matrix,
            # including downstream devices which this particular step will not switch.
            try:
                self.check_paths(g, g["plan"]["steps"], preparing=True)
            except ComputerError:
                return {}
        return {g["principal"]: Principal(self.hub.installation_id, g["principal"], frozenset(g["matrices"]))}

    def expired(self, g: Doc) -> bool:
        return ((g["state"] != "live" and self.now() >= g["deadline"])
                or any(not self.modes(cid) for cid in g["members"])
                or (g["state"] != "invited" and any(
                    self.now() - self.seen.get(cid, float("-inf")) >= LEASE_SECONDS for cid in g["members"])))

    async def save(self, **changes: Any) -> None:
        new = {**self.data, **changes}
        marker = self.path.with_suffix(".required")
        if not marker.exists():
            await asyncio.to_thread(atomic_write_json, marker, {"installation_id": self.hub.installation_id})
        await asyncio.to_thread(atomic_write_json, self.path, new)
        self.data = new

    def authorize(self, token: str) -> str:
        actual = verifier(token)
        for cid, client in self.data["clients"].items():
            if token and client.get("token") and hmac.compare_digest(client["token"], actual):
                return cid
        raise ComputerError("This computer is not paired", 401)

    def grants(self, ids: object) -> dict[str, str]:
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ComputerError("Invalid scene list", 400)
        scenes = {item["scene"]["scene_id"]: item for item in self.hub.scenes()}
        result = {}
        for sid in ids:
            require(sid in scenes, "Unknown scene", 400)
            steps = scenes[sid]["scene"]["steps"]
            require(any(s["kind"] == "show_source" for s in steps)
                    and all(s["kind"] in ("show_source", "wait") for s in steps),
                    "Computer scenes require pictures and optional waits", 400)
            result[sid] = scenes[sid]["revision"]
        return result

    def current(self, c: Doc) -> bool:
        return self.matches(c, self.hub.setup()["revision"], self.hub.scenes())

    @staticmethod
    def matches(c: Doc, setup: str, scenes: list[Doc]) -> bool:
        revisions = {i["scene"]["scene_id"]: i["revision"] for i in scenes}
        return c["setup"] == setup and all(sid in revisions and revisions[sid] == rev for sid, rev in c["grants"].items())

    def report(self, cid: str) -> Doc | None:
        entry = self.reports.get(cid)
        return entry[1] if entry and self.now() - entry[0] < LEASE_SECONDS else None

    def modes(self, cid: str) -> list[str]:
        client = self.data["clients"][cid]
        if client["source"] is None:
            return []
        if "capabilities_version" not in client:
            return list(MODES)  # Legacy sender contract, still subject to local approval and verified readiness.
        if client["capabilities_version"] != CAPABILITIES_VERSION:
            return []
        report = self.report(cid)
        if not report or not report["available"] or not report["output_verified"] or "display" in report["permissions"]:
            return []
        return [mode for mode in report["modes"] if mode != "window" or "capture" not in report["permissions"]]

    async def update_report(self, cid: str, value: Any) -> None:
        clients = self.data["clients"]
        client = clients[cid]
        # Even a rejected first report establishes that this is not a legacy
        # client. Persist the requirement before parsing, never the evidence.
        if "capabilities_version" not in client:
            await self.save(clients={**clients, cid: {**client, "capabilities_version": CAPABILITIES_VERSION}})
        try:
            report = validate_report(value, client["source"] is None)
        except ComputerError:
            self.reports.pop(cid, None)
            if self.group and cid in self.group["members"]:
                self.halt("Sender capabilities could not be verified")
            raise
        if self.group and cid in self.group["members"] and report != self.report(cid):
            self.halt("Sender capabilities changed. Review a new invitation.")
        self.reports[cid] = self.now(), report

    def catalog(self, cid: str) -> list[Doc]:
        c = self.data["clients"][cid]
        scenes = self.hub.scenes()
        setup = self.hub.setup()["revision"]
        if not self.matches(c, setup, scenes):
            return []
        result = []
        senders = {port(client["source"]): key for key, client in self.data["clients"].items()
                   if client["source"] is not None and client.get("token") and self.matches(client, setup, scenes)}
        for item in scenes:
            scene = item["scene"]
            if scene["scene_id"] not in c["grants"]:
                continue
            sources = [s["source"] for s in scene["steps"] if s["kind"] == "show_source"]
            sending = c["source"] is not None and c["source"] in sources
            reason = ""
            for source in sources:
                sender = senders.get(port(source))
                if not sender or scene["scene_id"] not in self.data["clients"][sender]["grants"]:
                    reason = "A required sender is not paired or authorized"
                    break
                if not self.modes(sender):
                    reason = "A required sender has no current verified mode"
                    break
            if self.reserved and self.group is None:
                reason = "HDMI recovery required. Check Computers on the hub"
            result.append({"scene_id": scene["scene_id"], "name": scene["name"], "revision": item["revision"],
                           "setup_revision": c["setup"],
                           "available": not reason, "unavailable_reason": reason,
                           "modes": self.modes(cid) if sending else [], "role": "send" if sending else "control"})
        return result

    def public_client(self, cid: str, c: Doc) -> Doc:
        return {"client_id": cid, "name": c["name"], "source": c["source"], "scene_ids": sorted(c["grants"]),
                "control_only": c["source"] is None, "capabilities": self.report(cid),
                "capabilities_version": c.get("capabilities_version"), "modes": self.modes(cid),
                "paired": bool(c.get("token")), "stale": not self.current(c),
                "online": self.now() - self.seen.get(cid, float("-inf")) < LEASE_SECONDS}

    async def pair(self, code: str, control_only: bool = False) -> Doc:
        require(type(control_only) is bool, "Invalid enrollment type", 400)
        async with self.lock:
            for cid, c in self.data["clients"].items():
                if c.get("code") and hmac.compare_digest(c["code"], verifier(code)) and time.time() < c["until"]:
                    require(self.current(c), "Pairing configuration changed")
                    require(control_only == (c["source"] is None), "Pairing type mismatch. Review the invitation.")
                    token = secrets.token_urlsafe(32)
                    paired = {**c, "code": None, "token": verifier(token)}
                    await self.save(clients={**self.data["clients"], cid: paired})
                    return {"installation_id": self.hub.installation_id, "client_id": cid,
                            "control_only": control_only, "capabilities_version": CAPABILITIES_VERSION,
                            "name": c["name"], "source": c["source"], "token": token}
            raise ComputerError("Invalid or expired pairing code", 401)

    def view(self) -> Doc | None:
        g = self.group
        if not g:
            hold = self.data["hold"]
            return {"participants": [], **hold, "state": "uncertain"} if hold else None
        return {"session_id": g["session_id"], "scene_id": g["scene_id"], "state": g["state"],
                "requester": g["requester"], "scope": g["scope"], "destinations": g["labels"],
                "participants": [{"client_id": cid, "name": self.data["clients"][cid]["name"],
                                  "status": member["status"], "mode": member.get("mode"), "audio": member.get("audio")}
                                 for cid, member in g["members"].items()], "reason": g.get("reason", "")}

    def halt(self, message: str) -> None:
        if self.group:
            if self.reserved:
                self.group.update(state="stopping", reason=message)
            else:
                self.group = None

    async def clear(self) -> None:
        require(not self.worker or self.worker.done(), "Wait for the current switch to settle")
        async with self.hub._saving, self.hub._runner.paused():
            await self.save(hold=None)
            self.group = None

    async def check(self) -> None:
        g = self.group
        if g and g["state"] == "stopping" and all(m["status"] == "off" for m in g["members"].values()):
            if not g.get("recovery_required") and (not self.worker or self.worker.done()):
                await self.clear()
            return
        if g and g["state"] != "stopping":
            caller = g["caller"]
            if self.expired(g) or g["revision"] != self.hub.setup()["revision"] or any(
                    not self.current(self.data["clients"][cid]) for cid in g["members"]) or (
                    caller != "operator" and caller not in g["members"] and not self.current(self.data["clients"][caller])):
                self.halt("A participant, grant or scene changed or expired")
            elif g["state"] in ("preparing", "routing", "live"):
                try:
                    if g["state"] == "live":
                        await self.verify(g, [])
                    else:
                        await self.verify(g, g["plan"]["steps"], preparing=True)
                except ComputerError as exc:
                    self.halt(str(exc))

    async def admin(self, body: Doc) -> Doc:
        async with self.lock:
            await self.check()
            clients = self.data["clients"]
            action = text(body, "action")
            if action == "list":
                return {"installation_id": self.hub.installation_id, "capabilities_version": CAPABILITIES_VERSION,
                        "computers": [self.public_client(cid, c) for cid, c in clients.items()], "session": self.view()}
            if action == "request":
                return await self.request(body, "operator")
            if action in ("stop", "clear"):
                v = self.view()
                require(v and v["session_id"] == text(body, "session_id"), "That session is no longer current")
                if action == "clear":
                    require(v["state"] in ("uncertain", "stopping") and body.get("verified_off") is True,
                            "Verify that every computer is off first")
                    await self.clear()
                else:
                    self.halt("Operator stopped sharing")
                return {}
            if action == "revoke":
                cid = text(body, "client_id")
                require(cid in clients, "Unknown computer", 404)
                involved = self.group is not None and (cid in self.group["members"] or cid == self.group["caller"])
                if involved:
                    self.halt("Computer revoked")
                await self.save(clients={key: c for key, c in clients.items() if key != cid})
                if involved and self.reserved:
                    self.group = None  # administrator must check the revoked source
                self.seen.pop(cid, None)
                self.reports.pop(cid, None)
                return {}
            require(not self.reserved and self.group is None, "Stop sharing before changing permissions")
            require(action in ("issue", "grant"), "Unknown action", 400)
            require(self.hub.exclusive, "Start the hub with MULTI_MATRIX_ONLY=true before enrolling computers")
            setup = self.hub.setup()
            base = {"grants": self.grants(body.get("scene_ids")), "setup": setup["revision"]}
            require(body.get("setup_revision") == base["setup"] and body.get("scene_revisions") == base["grants"],
                    "Wiring or scenes changed. Refresh and review permissions again.")
            if action == "grant":
                require("source" not in body and "control_only" not in body,
                        "Revoke and pair again to change the HDMI source", 400)
                cid = text(body, "client_id")
                require(cid in clients, "Unknown computer", 404)
                require(clients[cid]["setup"] == setup["revision"], "Pair again after wiring changes")
                await self.save(clients={**clients, cid: {**clients[cid], **base}})
                return {}
            require(len(clients) < MAX_CLIENTS, "Too many paired computers")
            source = body.get("source")
            control_only = body.get("control_only", False)
            require(type(control_only) is bool, "Invalid enrollment type", 400)
            if control_only:
                require(source is None, "A control-only computer cannot reserve an output", 400)
            else:
                topology = setup["setup"]
                outputs = [{"device_id": d["device_id"], "port_id": p["port_id"]}
                           for d in topology["devices"] if d["model_id"] == "hdmi-source"
                           and all(x["direction"] == "output" for x in d["ports"]) for p in d["ports"]]
                require(source in outputs and any(c["from"] == source for c in topology["connections"]),
                        "Choose a wired HDMI source", 400)
                require(not any(c["source"] == source for c in clients.values()), "This output already has a pairing")
            code, cid = secrets.token_urlsafe(18), secrets.token_hex(16)
            record = {**base, "source": source, "name": text(body, "name"),
                      "code": verifier(code), "until": int(time.time()) + PAIR_SECONDS}
            await self.save(clients={**clients, cid: record})
            return {"client_id": cid, "code": code, "expires_in": PAIR_SECONDS}

    async def request(self, body: Doc, caller: str) -> Doc:
        require(self.hub.exclusive, "Start the hub with MULTI_MATRIX_ONLY=true before sharing")
        sid = text(body, "scene_id")
        rid = text(body, "request_id")
        key = digest([caller, rid])
        if self.group and self.group["key"] == key:
            require(self.group["scene_id"] == sid, "Request ID conflict")
            return self.view() or {}
        require(key not in self.data["requests"], "Request already ended")
        require(not self.reserved and not self.group, "Another session is active")
        clients = self.data["clients"]
        if caller != "operator":
            require(any(s["scene_id"] == sid for s in self.catalog(caller)), "Scene unavailable", 403)
        grants = self.grants([sid])
        scene = self.hub.scene(sid)["scene"]
        setup = self.hub.setup()
        require(body.get("setup_revision") == setup["revision"] and body.get("revision") == grants[sid],
                "The requested scene or wiring changed. Refresh the catalog.")
        names = {d["device_id"]: d["name"] for d in setup["setup"]["devices"]}
        recorders = {d["device_id"] for d in setup["setup"]["devices"] if d["model_id"] == "hdmi-capture"}
        labels: list[Doc] = []
        members: dict[str, Doc] = {}
        recipients: dict[Port, set[Port]] = {}
        for step in scene["steps"]:
            if step["kind"] == "wait":
                continue
            source, dest = step["source"], step["destination"]
            require(dest not in setup["setup"]["policy"]["protected_inputs"],
                    "Activating a computer could change a protected picture")
            matches = [cid for cid, c in clients.items() if c["source"] is not None and c["source"] == source and c.get("token")
                       and sid in c["grants"] and self.current(c)]
            require(len(matches) == 1, "Each sender must be paired and authorized for this scene")
            sender = matches[0]
            require(self.modes(sender), "A required sender has no current verified mode")
            recording = dest["device_id"] in recorders or dest in setup["setup"]["policy"]["capture_inputs"]
            require(not recording or source not in setup["setup"]["policy"]["private_sources"],
                    "A private source cannot be shared with a recorder")
            members[sender] = {"status": "invited"}
            recipients.setdefault(port(source), set()).add(port(dest))
            labels.append({"client_id": sender, "name": names[dest["device_id"]], "port": dest["port_id"],
                           "capture": recording})
        require(members, "No participants")
        requester = "Hub operator" if caller == "operator" else clients[caller]["name"]
        scope = digest([self.hub.installation_id, setup["revision"], grants, caller, sorted(members), labels])
        await self.save(requests=[*self.data["requests"][-999:], key])
        identity = secrets.token_hex(16)
        self.group = {"key": key, "session_id": identity, "principal": "desktop-" + identity,
                      "scene_id": sid, "state": "invited", "caller": caller, "requester": requester,
                      "deadline": self.now() + INVITE_SECONDS, "members": members, "scope": scope,
                      "labels": labels, "destinations": recipients, "matrices": scene["device_ids"],
                      "revision": setup["revision"]}
        return self.view() or {}

    async def verify(self, g: Doc, changes: list[Doc], preparing: bool = False, *, fresh: bool = False) -> None:
        if fresh:
            async def refresh(device_id: str) -> None:
                active = self.hub._sessions.session(device_id)
                if active is None:
                    raise ComputerError("A matrix is disconnected")
                previous = active.status().observation
                updated = await active.refresh()
                require(updated.observation is not None and updated.observation is not previous,
                        "Could not obtain a new matrix reading")

            await asyncio.gather(*(refresh(state["device_id"]) for state in self.hub._device_states(())))
        require(not await self.hub._runner.fenced_outputs(), "Resolve all uncertain outputs before sharing")
        self.check_paths(g, changes, preparing)

    def check_paths(self, g: Doc, changes: list[Doc], preparing: bool) -> None:
        isolated = set(g["destinations"]) if preparing else set()
        streaming: set[Port] = set()
        states = self.hub._device_states(())
        require(states, "No matrix is available")
        for state in states:
            session = self.hub._sessions.session(state["device_id"])
            status = session.status() if session else None
            observed = status.observation if status else None
            require(observed and 0 <= (self.hub._clock() - observed.observed_at).total_seconds() <= LEASE_SECONDS,
                    "A matrix reading is missing or too old")
            require(observed and observed.audio_isolated, "Verify matrix power and disable external audio extraction")
            if observed:
                streaming.update((output.device_id, output.port_id) for output in observed.streaming)
        validate_routes(self.hub.setup()["setup"], states, g["destinations"], changes, isolated,
                        switching=g["state"] == "routing", streaming=streaming)

    async def prepare(self, g: Doc) -> None:
        async with self.hub._saving, self.hub._runner.paused():
            require(g["revision"] == self.hub.setup()["revision"] and all(
                self.current(self.data["clients"][cid]) for cid in g["members"]), "Setup or permissions changed")
            require(g["principal"] not in self.hub._saved.setup.principals, "Principal conflict")
            participants = [{"client_id": cid, "name": self.data["clients"][cid]["name"],
                             "source": self.data["clients"][cid]["source"], "status": "verify physically"}
                            for cid in g["members"]]
            await self.save(hold={"session_id": g["session_id"], "scene_id": g["scene_id"],
                                  "participants": participants})
            g.update(state="preparing", deadline=self.now() + PREPARE_SECONDS)
        try:
            plan = await self.hub.preview(g["scene_id"], g["principal"])
            await self.verify(g, plan["steps"], preparing=True, fresh=True)
            require(not self.expired(g), "Preparation timed out")
            g["plan"] = plan
        except Exception:
            self.halt("Unable to verify the route. Check the matrix and source.")
            raise

    async def route(self, g: Doc) -> None:
        # The gate rechecks this group's authority at the actual send. Never retry a lost switch.
        try:
            result = await self.hub.run(g["scene_id"], g["principal"], g["session_id"], g["plan"]["digest"])
            run_id = result["run_id"]
            cancelling = False
            # The executor can exit after a failed journal write, leaving an
            # unfinished receipt until restart. Wait only while it owns the run.
            while self.hub._runner.is_running(run_id):
                if not cancelling and (self.group is not g or g["state"] != "routing" or self.expired(g)):
                    cancelling = True
                    try:
                        await self.hub._runner.cancel(run_id)
                    except SceneJournalError:
                        # Cancellation already stopped new steps. Wait for begun sends.
                        pass
                await asyncio.sleep(0.1)
            try:
                result = await self.hub.run_state(run_id, g["principal"])
            except (SceneJournalError, LookupError):
                result = None
            async with self.lock:
                if self.group is not g:
                    return
                if not result or not result["finished"]:
                    g["recovery_required"] = True
                    self.halt("Incomplete route record. Restart the hub and verify outputs before clearing.")
                    return
                if g["state"] != "routing":
                    return
                require(not result["cancel_requested"] and all(s["state"] == "confirmed" for s in result["steps"]),
                        "The route was not confirmed")
                await self.verify(g, [], fresh=True)
                require(not self.expired(g), "A participant disconnected")
                g["state"] = "live"
        except Exception:
            async with self.lock:
                if self.group is g:
                    self.halt("Route failed or could not be verified")

    async def session(self, token: str, body: Doc) -> Doc:
        async with self.lock:
            cid = self.authorize(token)
            await self.check()
            action = text(body, "action")
            if "capabilities" in body:
                require(action == "poll", "Report capabilities on poll", 400)
                await self.update_report(cid, body["capabilities"])
            self.seen[cid] = self.now()
            if action == "request":
                await self.request(body, cid)
            elif action != "poll":
                g = self.group
                require(action in ("accept", "ready", "stop", "off"), "Unknown action", 400)
                if not g or text(body, "session_id") != g["session_id"]:
                    raise ComputerError("No such session", 404)
                member = g["members"].get(cid)
                if action == "stop" and (member or g["caller"] == cid):
                    self.halt("A participant stopped or declined")
                elif not member:
                    raise ComputerError("Not a sender", 403)
                elif action == "accept":
                    require(g["state"] == "invited" and member["status"] == "invited", "Invitation closed")
                    mode = text(body, "mode")
                    require(mode in self.modes(cid) and body.get("scope") == g["scope"],
                            "Review the requested source and recipients")
                    require(type(body.get("audio", False)) is bool and not (mode == "window" and body.get("audio")),
                            "Invalid audio policy", 400)
                    report = self.report(cid)
                    if report and body.get("audio"):
                        require(report["audio"] == "system_optional" and "audio" not in report["permissions"],
                                "System audio is unavailable")
                    member.update(status="accepted", mode=mode, audio=body.get("audio", False))
                    if all(m["status"] == "accepted" for m in g["members"].values()):
                        await self.prepare(g)
                elif action == "ready":
                    require(g["state"] == "preparing" and member["status"] == "accepted", "Not preparing")
                    require(body.get("source_active") is True, "Update the sender and verify HDMI before routing")
                    member["status"] = "ready"
                    if all(m["status"] == "ready" for m in g["members"].values()):
                        try:
                            await self.verify(g, g["plan"]["steps"], preparing=True, fresh=True)
                            require(not self.expired(g), "Preparation expired")
                        except Exception:
                            self.halt("Could not recheck isolation before switching")
                            raise
                        steps = g["plan"]["steps"]
                        budget = execution_budget(sum(s["wait_ms"] for s in steps), len(steps))
                        g.update(state="routing", deadline=self.now() + budget.total_seconds() + VERIFY_SECONDS)
                        self.worker = asyncio.create_task(self.route(g))
                elif action == "off":
                    require(g["state"] == "stopping", "Stop sharing before acknowledging off")
                    member["status"] = "off"
                    await self.check()
            g = self.group
            visible = g and (cid in g["members"] or cid == g["caller"])
            view = self.view() if visible else None
            if view and g:
                view["self_requested"] = g["caller"] == cid
            remaining = None
            if view and g and g["state"] == "invited":
                remaining = max(0, int((g["deadline"] - self.now()) * 1000))
            return {"installation_id": self.hub.installation_id, "client_id": cid, "lease_seconds": LEASE_SECONDS,
                    "control_only": self.data["clients"][cid]["source"] is None,
                    "capabilities_version": CAPABILITIES_VERSION,
                    "invitation_ms": remaining,
                    "scenes": self.catalog(cid), "session": view,
                    "stale": not self.current(self.data["clients"][cid])}
