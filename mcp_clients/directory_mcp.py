"""Nimbus company directory, reached ONLY through its MCP server (read-only).

Two entry points:
- `create_directory_toolset()`: McpToolset for an LLM agent;
- `get_team`, `list_teams`, `list_roles`, `get_employee`: direct calls for the
  workflow nodes that check the extracted request in code.

`dados/diretorio.json` is never read: every lookup goes through the server and
is logged by it in `var/diretorio-consultas.log`.
"""

import json
from typing import Any

from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from env import DIRECTORY_MCP_URL

DIRECTORY_TOOLS = ["listar_times", "consultar_time", "listar_cargos", "consultar_colaborador"]


class DirectoryError(RuntimeError):
    """The directory MCP server failed or answered something unreadable."""


def create_directory_toolset() -> McpToolset:
    """MCP toolset of the company directory (streamable-http, read-only tools)."""
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=DIRECTORY_MCP_URL),
        tool_filter=DIRECTORY_TOOLS,
    )


async def call_directory_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call one directory tool and return its JSON result."""
    if name not in DIRECTORY_TOOLS:
        raise ValueError(f"unknown directory tool '{name}'")
    async with streamable_http_client(DIRECTORY_MCP_URL) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.call_tool(name, arguments or {})
    if result.isError:
        raise DirectoryError(f"{name} failed: {result.content}")
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise DirectoryError(f"{name} returned no content")


async def list_teams() -> list[dict[str, Any]]:
    """Teams with id, name and manager ({id, nome, email})."""
    return (await call_directory_tool("listar_times"))["times"]


async def get_team(name_or_id: str) -> dict[str, Any] | None:
    """Team by id or name (case/accent-insensitive); None if it does not exist."""
    result = await call_directory_tool("consultar_time", {"nome_ou_id": name_or_id})
    return result if result.get("encontrado") else None


async def list_roles() -> dict[str, Any]:
    """{"cargos": [{id, nome}], "niveis": [...]}."""
    return await call_directory_tool("listar_cargos")


async def get_employee(name_or_email: str) -> dict[str, Any] | None:
    """Active employee by full name or e-mail; None if not found."""
    result = await call_directory_tool("consultar_colaborador", {"nome_ou_email": name_or_email})
    return result if result.get("encontrado") else None
