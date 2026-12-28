"""REST command catalogs are static and independent of the device transport."""

import json
import sys
from types import SimpleNamespace

import pytest

from device_codes import CEC_INPUT_COMMANDS, CEC_OUTPUT_COMMANDS
from hub.runtime.adapters import MatrixFacade, NullMatrix
from rest_api import cec


@pytest.mark.parametrize("mode", ["unconfigured", "exclusive"])
async def test_cec_catalog_needs_no_transport(monkeypatch, mode):
    device = None
    if mode == "exclusive":
        device = MatrixFacade(SimpleNamespace(service=SimpleNamespace(client=NullMatrix())))
    monkeypatch.setattr(cec, "get_matrix_device", lambda: device)
    response = await cec.handle_cec_commands(None)
    assert response.status == 200
    data = json.loads(response.text)["data"]
    assert data["input_commands"] == sorted(key.lower() for key in CEC_INPUT_COMMANDS)
    assert data["output_commands"] == sorted(key.lower() for key in CEC_OUTPUT_COMMANDS)


async def test_catalogs_and_mode_writes_leave_import_path_alone(data_hub):
    paths = sys.path.copy()
    for _ in range(2):
        for path in (
            "/api/cec/commands",
            "/api/cec/commands/input",
            "/api/cec/commands/output",
            "/api/status/edid",
            "/api/edid/modes",
            "/api/status/ext-audio",
            "/api/ext-audio/modes",
            "/api/system/lcd/modes",
        ):
            response = await data_hub.get(path)
            assert response.status == 200, await response.text()
        for path in ("/api/system/lcd", "/api/input/1/edid", "/api/ext-audio/mode"):
            response = await data_hub.post(path, json={"mode": 1})
            assert response.status == 200, await response.text()
        assert sys.path == paths
