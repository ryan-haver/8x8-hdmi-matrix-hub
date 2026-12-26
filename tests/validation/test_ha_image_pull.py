"""The Home Assistant image download survives a short registry fault and explains a lasting one."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import pytest

from tools.validate.clients import ha
from tools.validate.clients.base import HubInfo
from tools.validate.runner import Runner, RunOptions

IMAGE = "example/image:1"


class FakeDocker:
    """The engine answers and the image is missing; each pull takes the next of ``pulls``."""

    def __init__(self) -> None:
        self.pulls: list[tuple[int, str, str] | None] = []  # (exit code, stdout, stderr); None: it hangs
        self.calls: list[str] = []
        self.timeouts: list[float] = []
        self.waits: list[float] = []

    def __call__(self, *args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess[str]:
        self.calls.append(args[0])
        if args[0] != "pull":
            code, out, err = (1 if args[0] == "image" else 0), "", ""
        else:
            self.timeouts.append(timeout)
            answer = self.pulls.pop(0)
            if answer is None:
                raise subprocess.TimeoutExpired(args, timeout)
            code, out, err = answer
        if check and code:
            raise subprocess.CalledProcessError(code, args)
        return subprocess.CompletedProcess(args, code, out, err)


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(ha, "_docker", fake)
    monkeypatch.setattr(ha.time, "sleep", fake.waits.append)
    monkeypatch.setattr(ha.shutil, "which", lambda name: name)
    return fake


def test_pull_tries_again_after_a_fault_and_after_a_stall(docker: FakeDocker):
    docker.pulls = [(1, "", "registry unavailable"), None, (0, IMAGE, "")]
    ha._pull(IMAGE)
    assert docker.calls == ["pull"] * 3
    assert docker.waits == [10, 30]


def test_pull_that_works_is_not_repeated(docker: FakeDocker):
    docker.pulls = [(0, IMAGE, "")]
    ha._pull(IMAGE)
    assert docker.calls == ["pull"] and not docker.waits


@pytest.mark.parametrize(("last", "reason"), [
    ((1, "", "registry unavailable\n"), "registry unavailable"),
    ((1, "only on stdout\n", ""), "only on stdout"),
    ((-9, "", ""), "exit status -9"),
    (None, "no result after 300 seconds"),
    ((1, "", 'Get "https://cdn.example/blob?sig=abc&se=1": EOF'), 'Get "https://cdn.example/blob?***": EOF'),
    ((1, "", 'Get "https://cdn.example?account=a@b.example&token=abc": EOF'), 'Get "https://cdn.example?***": EOF'),
    ((1, "", "proxyconnect http://me@corp:pw@proxy.example:3128 refused"), "proxyconnect http://***@proxy.example:3128 refused"),
    ((1, "", "proxyconnect http://user:pw@proxy.example:3128 refused"), "proxyconnect http://***@proxy.example:3128 refused"),
])
def test_pull_that_keeps_failing_gives_a_reason_without_secrets(docker: FakeDocker, last, reason: str):
    docker.pulls = [last] * 3
    with pytest.raises(ha.ImagePullError) as error:
        ha._pull(IMAGE)
    assert str(error.value) == f"docker pull {IMAGE} failed 3 times: {reason}"


def test_a_failed_download_fails_the_run_instead_of_skipping_it(
    docker: FakeDocker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    docker.pulls = [(1, "", "registry unavailable")] * 3
    runner = Runner(RunOptions(target="sim", clients=("ha",), out_dir=tmp_path))
    monkeypatch.setattr(runner, "_client_hub_info", lambda: HubInfo("http://127.0.0.1:1"))
    with pytest.raises(ha.ImagePullError, match="registry unavailable"):
        asyncio.run(runner._run_client("ha", []))
    assert docker.calls == ["version", "image", "pull", "pull", "pull"]
    assert runner.outcomes == []


def test_every_try_fits_into_the_ci_job(docker: FakeDocker):
    docker.pulls = [None] * 3
    with pytest.raises(ha.ImagePullError):
        ha._pull(IMAGE)
    workflow = (ha.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    job = re.search(r"^  validation-ha:\n(?:(?:    .*)?\n)*?    timeout-minutes: (\d+)", workflow, re.MULTILINE)
    assert job is not None
    # Home Assistant itself may take 5 minutes to start.
    assert sum(docker.timeouts) + sum(docker.waits) + 300 < int(job[1]) * 60
