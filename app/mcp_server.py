"""
MCP server at /mcp: lets other AI apps look up the demo events with the chatbot's own tools.
Look-ups only. Holding seats, booking, cancelling and uploaded documents are deliberately left out.
"""

import os
from contextlib import asynccontextmanager
from typing import Annotated, Any, Callable, Dict, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from app.agent.event_tools import EventTools
from app.core.event_db import EventDatabaseEngine

MCP_PATH = "/mcp"
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

Event = Annotated[str, Field(description="Event name. Leave empty for all events.")]
City = Annotated[str, Field(description="Indian city. Leave empty for all cities.")]
Category = Annotated[str, Field(description="Kind of event, such as music, technology or food.")]
DateFrom = Annotated[str, Field(description="Earliest date, YYYY-MM-DD.")]
DateTo = Annotated[str, Field(description="Latest date, YYYY-MM-DD.")]
People = Annotated[int, Field(ge=1, le=10, description="Number of people.")]


def _full_link(path: str) -> str:
    """Render sets RENDER_EXTERNAL_URL, so other apps get a link that opens the real site."""
    return (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/") + path


def build_server(event_db: EventDatabaseEngine) -> MCPServer:
    server = MCPServer("chartbot-events", instructions=(
        "Demo catalogue of events in India: dates, prices, budgets and free seats. Look-ups only. "
        "To book, give the user the event's link: they choose seats and confirm on the website themselves."))

    def look_up(run: Callable[[EventTools], Dict[str, Any]]) -> Dict[str, Any]:
        try:
            return run(EventTools(event_db, None, "mcp"))
        except ValueError as e:  # a problem the calling model can correct, such as an unknown city
            raise ToolError(str(e)) from None

    @server.tool(annotations=READ_ONLY)
    def search_events(event: Event = "", city: City = "", category: Category = "",
                      date_from: DateFrom = "", date_to: DateTo = "") -> Dict[str, Any]:
        """List events with date, venue, city, starting price and a booking link."""
        found = look_up(lambda t: t.search_events(event, city, category=category, date_from=date_from, date_to=date_to))
        for item in found["events"]:
            item["link"] = _full_link(item["link"])
        return found

    @server.tool(annotations=READ_ONLY)
    def get_ticket_options(event: Event = "", city: City = "", category: Category = "",
                           date_from: DateFrom = "", date_to: DateTo = "", people: People = 1,
                           budget: Annotated[Optional[float], Field(description="Total budget in rupees for everyone.")] = None,
                           ) -> Dict[str, Any]:
        """List ticket types with price, availability and the total for a group."""
        return look_up(lambda t: t.get_ticket_options(
            event, city, people, budget, category=category, date_from=date_from, date_to=date_to))

    @server.tool(annotations=READ_ONLY)
    def plan_events(budget: Annotated[float, Field(gt=0, description="Total budget in rupees for everyone and all events.")],
                    people: People = 1,
                    max_events: Annotated[int, Field(ge=1, le=4, description="Most events to include.")] = 3,
                    city: City = "", category: Category = "", date_from: DateFrom = "", date_to: DateTo = "") -> Dict[str, Any]:
        """Find sets of different events, on different days, that fit one total budget."""
        return look_up(lambda t: t.plan_events(
            budget, people, max_events, city, category=category, date_from=date_from, date_to=date_to))

    @server.tool(annotations=READ_ONLY)
    def get_best_seats(event: Annotated[str, Field(min_length=1, description="Event name.")], city: City = "", people: People = 2,
                       accessible_only: Annotated[bool, Field(description="Only wheelchair accessible seats.")] = False,
                       ) -> Dict[str, Any]:
        """List free seats for one event, with the best seats together in each ticket type. Nothing is held."""
        return look_up(lambda t: t.get_seats(event, city, people, accessible_only))

    return server


class McpEndpoint:
    """Serves the MCP app. It is rebuilt at each start because the library allows one run per instance."""

    def __init__(self, event_db: EventDatabaseEngine):
        self._event_db = event_db
        self._app = None

    @asynccontextmanager
    async def lifespan(self, _app=None):
        server = build_server(self._event_db)
        self._app = server.streamable_http_app(
            streamable_http_path=MCP_PATH, stateless_http=True, json_response=True, max_request_body_size=64 * 1024,
            # The host check protects private local servers. This one is public, read-only demo data.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        async with server.session_manager.run():
            yield
        self._app = None

    async def __call__(self, scope, receive, send) -> None:
        await self._app(scope, receive, send)
