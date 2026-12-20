"""The Home Assistant image download survives a short registry fault and explains a lasting one."""

from __future__ import annotations

import subprocess

import pytest

from tools.validate.clients import ha


@pytest.fixture
def pulls(monkeypatch: pytest.MonkeyPatch):
    """Answer docker calls from a list of exit codes; records the calls and the waits."""
    calls: list[tuple[str, ...]] = []
    waits: list[float] = []
    codes: list[int] = []

    def docker(*args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        code = codes.pop(0)
        if check and code:
            raise subprocess.CalledProcessError(code, args)
        return subprocess.CompletedProcess(args, code, "", "registry unavailable\n" if code else "")

    monkeypatch.setattr(ha, "_docker", docker)
    monkeypatch.setattr(ha.time, "sleep", waits.append)
    return codes, calls, waits


def test_pull_tries_again_after_a_fault(pulls):
    codes, calls, waits = pulls
    codes[:] = [1, 1, 0]
    ha._pull("example/image:1")
    assert calls == [("pull", "-q", "example/image:1")] * 3
    assert waits == [10, 30]


def test_pull_that_works_is_not_repeated(pulls):
    codes, calls, waits = pulls
    codes[:] = [0]
    ha._pull("example/image:1")
    assert len(calls) == 1 and not waits


def test_pull_that_keeps_failing_gives_dockers_reason(pulls):
    codes, calls, waits = pulls
    codes[:] = [1, 1, 1]
    with pytest.raises(RuntimeError, match="failed 3 times: registry unavailable"):
        ha._pull("example/image:1")
    assert len(calls) == 3 and waits == [10, 30]


def test_container_start_uses_the_repeated_pull(pulls):
    codes, calls, _ = pulls
    codes[:] = [0, 1, 1, 1, 1]  # engine answers, image is missing, every pull fails
    with pytest.raises(RuntimeError, match="registry unavailable"):
        ha.HomeAssistantClient()._start_container()
    assert [call[0] for call in calls] == ["version", "image", "pull", "pull", "pull"]
