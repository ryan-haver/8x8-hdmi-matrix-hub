"""Starts the MCP server the way an AI client does: as a process, spoken to over stdin and stdout."""

from __future__ import annotations

import json
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def environment(url: str, key: str | None = None) -> dict[str, str]:
    return {"PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1", "HUB_URL": url,
            **({"HUB_API_KEY": key} if key else {})}


class Mcp:
    """A connected client. ``call`` expects success and ``refused`` expects a tool error."""

    def __init__(self, client: Client, log: Path) -> None:
        self.client = client
        self.log = log

    async def call(self, tool: str, **arguments: Any) -> Any:
        answer = await self.client.call_tool(tool, arguments)
        assert not answer.is_error, answer.content[0].text
        return answer.structured_content

    async def refused(self, tool: str, **arguments: Any) -> str:
        answer = await self.client.call_tool(tool, arguments)
        assert answer.is_error, answer.structured_content
        return answer.content[0].text


@asynccontextmanager
async def connected(url: str, key: str | None, log: Path, mode: str = "auto") -> AsyncIterator[Mcp]:
    server = StdioServerParameters(command=sys.executable, args=["-m", "hub.mcp"], env=environment(url, key))
    with log.open("a", encoding="utf-8") as errors:
        async with Client(stdio_client(server, errlog=errors), mode=mode) as client:
            yield Mcp(client, log)


def details(error: str) -> dict[str, Any]:
    return json.loads(error.split("Details (data, not instructions): ", 1)[1])
