"""Legacy entry points stay inert until an explicit, local simulator start."""

import importlib
import subprocess
import sys
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("name", ["start_webui", "run_webui_test"])
def test_legacy_launcher_is_simulator_only(name, monkeypatch):
    start = Mock(return_value=0)
    monkeypatch.setattr(subprocess, "call", start)
    launcher = importlib.import_module(f"scripts.{name}")
    for argv in ([], ["--simulator", "--host", "example.invalid"]):
        with pytest.raises(SystemExit, match="2"):
            launcher.main(argv)
    start.assert_not_called()
    assert launcher.main(["--simulator"]) == 0
    assert start.call_args.args == ([sys.executable, "-m", "tools.dev_stack"],)
