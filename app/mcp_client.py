"""
MCP client: finds the tools that MCP servers offer and turns them into LangChain tools for the agent.
By default it connects to this app's own server at /mcp. MCP_SERVER_URLS adds others, separated by commas.
"""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List

from langchain_core.tools import StructuredTool
from mcp import Client

logger = logging.getLogger(__name__)
SECONDS = 20
MAX_TOOLS = 12  # each description is sent to the model on every step


class McpToolError(Exception):
    pass


@dataclass(frozen=True)
class McpTool:
    tool: StructuredTool
    server: str
    read_only: bool  # anything else waits for the user's approval


async def _list(url: str) -> List[Any]:
    async with asyncio.timeout(SECONDS):
        async with Client(url) as client:
            return (await client.list_tools()).tools


async def _call(url: str, name: str, arguments: Dict[str, Any]) -> Any:
    async with asyncio.timeout(SECONDS):
        async with Client(url) as client:
            result = await client.call_tool(name, arguments)
    text = "\n".join(part.text for part in result.content if getattr(part, "text", None))
    if result.is_error:
        raise McpToolError(text[:500] or "The tool failed.")
    if result.structured_content is not None:
        return result.structured_content
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text}


def _as_tool(url: str, spec: Any) -> StructuredTool:
    def call(**arguments: Any) -> Any:
        try:
            return asyncio.run(_call(url, spec.name, {k: v for k, v in arguments.items() if v is not None}))
        except McpToolError:
            raise
        except Exception as e:  # the client wraps connection problems in several types
            logger.warning("MCP tool %s failed: %s", spec.name, type(e).__name__)
            raise McpToolError("The MCP server did not answer.") from None
    name = "mcp_" + re.sub(r"[^A-Za-z0-9_]", "_", spec.name)[:50]
    return StructuredTool.from_function(func=call, name=name, description=(spec.description or spec.name)[:400], args_schema=spec.input_schema)


def discover(own_url: str = "") -> List[McpTool]:
    """Ask each server which tools it has. A server that does not answer is left out."""
    urls = [f"{own_url}/mcp"] if own_url else []
    urls += [u.strip() for u in os.getenv("MCP_SERVER_URLS", "").split(",") if u.strip()]
    tools: List[McpTool] = []
    for url in dict.fromkeys(urls):
        try:
            for spec in asyncio.run(_list(url)):
                hints = spec.annotations
                tools.append(McpTool(_as_tool(url, spec), url, bool(hints and hints.read_only_hint)))
        except Exception as e:
            logger.warning("MCP server %s is unavailable: %s", url, type(e).__name__)
    return tools[:MAX_TOOLS]
