"""Tools the event agent may call. All are read-only except propose_reservation, which only asks for approval."""

import json
from typing import Any, Callable, Dict, List

from app.agent.permissions import gatekeeper
from app.core import reservations
from app.core.db_security import DatabaseSecurityEngine
from app.core.event_db import DB_PATH, EventDatabaseEngine

CITY_ALIASES = {"bangalore": "bengaluru", "bombay": "mumbai", "madras": "chennai", "delhi": "new delhi", "panaji": "goa"}


def _schema(name: str, description: str, properties: Dict[str, Any], required: List[str] = ()) -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(required)},
    }}


EVENT = {"type": "string", "description": "Event name. Leave out to cover all events."}
CITY = {"type": "string", "description": "Indian city. Leave out to cover all cities."}

TOOL_SCHEMAS = [
    _schema("search_events", "List events with date, venue, city and starting price.", {"event": EVENT, "city": CITY}),
    _schema("get_ticket_options",
            "List ticket types with price, availability and the total for a group. Use it for prices, budgets and comparisons.",
            {"event": EVENT, "city": CITY,
             "people": {"type": "integer", "description": "Number of tickets needed. Default 1."},
             "budget": {"type": "number", "description": "Total budget in rupees for the whole group."}}),
    _schema("get_seats", "List seat codes and sections for one event.",
            {"event": EVENT, "city": CITY, "accessible_only": {"type": "boolean"}}, ["event"]),
    _schema("search_documents", "Search the uploaded policy and company documents.",
            {"query": {"type": "string"}}, ["query"]),
    _schema("propose_reservation",
            "Ask the user to approve a demo ticket hold. This does not reserve anything: the user must press Approve.",
            {"tier_id": {"type": "integer", "description": "tier_id returned by get_ticket_options."},
             "quantity": {"type": "integer"}}, ["tier_id", "quantity"]),
    _schema("list_my_reservations", "List the demo holds made in this conversation.", {}),
]


class EventTools:
    """Runs tool calls for one conversation turn and records what was done."""

    def __init__(self, event_db: EventDatabaseEngine, vector_store, conversation_id: str):
        self._event_db = event_db
        self._vector_store = vector_store
        self._conversation_id = conversation_id
        self.steps: List[str] = []
        self.proposal: Dict[str, Any] = None
        self._tools: Dict[str, Callable[..., Dict[str, Any]]] = {
            "search_events": self.search_events,
            "get_ticket_options": self.get_ticket_options,
            "get_seats": self.get_seats,
            "search_documents": self.search_documents,
            "propose_reservation": self.propose_reservation,
            "list_my_reservations": self.list_my_reservations,
        }

    def run(self, name: str, arguments: str) -> Dict[str, Any]:
        """Run a model-requested tool. Problems are returned as data so the model can correct itself."""
        tool = self._tools.get(name)
        if tool is None:
            return {"error": f"Unknown tool '{name}'."}
        try:
            args = json.loads(arguments or "{}") or {}
            return tool(**{key: value for key, value in args.items() if value is not None})
        except (ValueError, TypeError, AttributeError) as e:
            return {"error": str(e)}

    def _match(self, event: str = "", city: str = "") -> List[Dict[str, Any]]:
        tiers = reservations.list_tiers()
        if event:
            wanted = event.strip().lower()
            exact = self._event_db.find_event_name(event)
            matched = [t for t in tiers if t["event_name"] == exact or wanted in t["event_name"].lower()]
            if not matched:
                raise ValueError("No such event. Events: " + ", ".join(sorted({t["event_name"] for t in tiers})))
            tiers = matched
        if city:
            wanted = CITY_ALIASES.get(city.strip().lower(), city.strip().lower())
            matched = [t for t in tiers if wanted in t["city"].lower()]
            if not matched:
                raise ValueError("Nothing in that city. Cities: " + ", ".join(sorted({t["city"] for t in tiers})))
            tiers = matched
        return tiers

    def search_events(self, event: str = "", city: str = "") -> Dict[str, Any]:
        self.steps.append("Searched events" + (f" in {city}" if city else ""))
        sessions: Dict[int, Dict[str, Any]] = {}
        for t in self._match(event, city):
            session = sessions.setdefault(t["schedule_id"], {
                "event": t["event_name"], "category": t["category"], "date": t["event_date"], "time": t["start_time"],
                "venue": t["venue_name"], "city": t["city"], "ended": t["ended"], "from_price": t["price"],
                "link": f"/seats?event_id={t['event_id']}&schedule_id={t['schedule_id']}",
            })
            session["from_price"] = min(session["from_price"], t["price"])
        return {"events": list(sessions.values())}

    def get_ticket_options(self, event: str = "", city: str = "", people: int = 1, budget: float = None) -> Dict[str, Any]:
        people = int(people)
        if people < 1:
            raise ValueError("people must be at least 1.")
        options = []
        for t in self._match(event, city):
            total = t["price"] * people
            option = {
                "tier_id": t["tier_id"], "event": t["event_name"], "city": t["city"], "date": t["event_date"],
                "ticket": t["tier_name"], "price_each": t["price"], "people": people, "total": total,
                "tickets_left": t["tickets_available"], "perks": t["perks"], "ended": t["ended"],
                "can_reserve": not t["ended"] and t["tickets_available"] >= people,
            }
            if budget is not None:
                option["within_budget"] = total <= float(budget)
                option["over_budget_by"] = max(0, total - float(budget))
            options.append(option)
        step = "Checked tickets" + (f" in {city}" if city else f" for {event}" if event else "")
        self.steps.append(step + (f" against a ₹{float(budget):,.0f} budget" if budget is not None else ""))
        return {"options": sorted(options, key=lambda o: o["total"])}

    def get_seats(self, event: str, city: str = "", accessible_only: bool = False) -> Dict[str, Any]:
        schedules = sorted({t["schedule_id"] for t in self._match(event, city)})
        rows = DatabaseSecurityEngine.execute_safe_query(
            DB_PATH,
            f"""SELECT st.seat_code, st.section, st.tier_name, st.is_accessible, l.city
                FROM seats st JOIN event_locations l ON st.location_id = l.location_id
                WHERE st.schedule_id IN ({", ".join(str(int(s)) for s in schedules)})
                {"AND st.is_accessible = 1" if accessible_only else ""}
                ORDER BY st.section, st.seat_number LIMIT 100""",
        )["data"]
        self.steps.append(f"Looked up seats for {event}")
        return {"seats": rows}

    def search_documents(self, query: str) -> Dict[str, Any]:
        chunks = self._vector_store.hybrid_search(query, top_k=4)
        self.steps.append("Searched documents")
        return {"passages": [{"source": c["metadata"].get("source"), "text": c["content"][:1200]} for c in chunks]}

    def propose_reservation(self, tier_id: int, quantity: int) -> Dict[str, Any]:
        if self.proposal:
            raise ValueError("One reservation is already waiting for approval in this reply.")
        quote = reservations.quote(int(tier_id), int(quantity))
        ticket = gatekeeper.create_ticket(
            tool_name="create_demo_reservation",
            args={"tier_id": quote["tier_id"], "quantity": quote["quantity"]},
            description=quote["summary"],
            risk_level="LOW",
            conversation_id=self._conversation_id,
        )
        self.proposal = {
            "ticket_id": ticket.ticket_id, "tool_name": ticket.tool_name,
            "description": ticket.description, "expires_at": ticket.expires_at,
        }
        self.steps.append("Prepared a reservation for your approval")
        return {"status": "WAITING_FOR_USER_APPROVAL", "summary": quote["summary"], "total": quote["total"]}

    def list_my_reservations(self) -> Dict[str, Any]:
        self.steps.append("Checked your reservations")
        return {"reservations": reservations.list_holds(self._conversation_id)}
