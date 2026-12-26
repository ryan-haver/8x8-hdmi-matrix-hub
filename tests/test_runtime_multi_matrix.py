"""Multi-matrix control as a part of the running hub: off by default, and never able to stop the rest."""

from __future__ import annotations

import socket
from pathlib import Path

import aiohttp
import pytest

import run
from hub.runtime.composition import build_runtime

from .test_runtime_composition_r1 import MatrixDouble


async def state_of(tmp_path: Path, enabled: str) -> tuple[dict, int, bool]:
    """Start the hub, and return the state it reports, the status of its scenes and whether /api/health answers."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    environ = {"API_PORT": str(free), "MATRIX_DATA_DIR": str(tmp_path), "UC_CONFIG_HOME": str(tmp_path),
               "MULTI_MATRIX_ENABLED": enabled}
    settings = run.load_settings(environ)
    runtime = build_runtime(settings, environ=environ, matrix_factory=MatrixDouble)
    await runtime.start()
    try:
        async with aiohttp.ClientSession(f"http://127.0.0.1:{free}") as client:
            state = await (await client.get("/api/multi-matrix")).json()
            scenes = await client.get("/api/multi-matrix/scenes")
            health = await client.get("/api/health")
            return state["data"], scenes.status, health.status == 200
    finally:
        await runtime.stop()


@pytest.mark.parametrize("value", ["", "false", "no"])
async def test_it_is_off_unless_asked_for_and_leaves_no_files(tmp_path: Path, value: str):
    state, scenes, healthy = await state_of(tmp_path, value)
    assert (state["enabled"], state["running"], scenes, healthy) == (False, False, 503, True)
    assert not (tmp_path / "multi_matrix").exists()


async def test_it_starts_and_stops_with_the_hub_and_keeps_its_identity(tmp_path: Path):
    first, scenes, healthy = await state_of(tmp_path, "true")
    assert (first["enabled"], first["running"], scenes, healthy) == (True, True, 200, True)
    assert (tmp_path / "multi_matrix/registry/ACTIVE.json").is_file()
    second, _, _ = await state_of(tmp_path, "true")
    assert second["installation_id"] == first["installation_id"]
    (tmp_path / "multi_matrix/registry/ACTIVE.json").unlink()
    state, scenes, healthy = await state_of(tmp_path, "true")
    assert (state["running"], scenes, healthy) == (False, 503, True)
    assert not (tmp_path / "multi_matrix/registry/ACTIVE.json").exists()


async def test_a_damaged_file_stops_only_this_part_of_the_hub(tmp_path: Path):
    (tmp_path / "multi_matrix").mkdir()
    damaged = tmp_path / "multi_matrix" / "installation.json"
    damaged.write_text("{", encoding="utf-8")
    state, scenes, healthy = await state_of(tmp_path, "true")
    assert (state["enabled"], state["running"], scenes, healthy) == (True, False, 503, True)
    assert damaged.read_text(encoding="utf-8") == "{"
