"""Tools the event agent may call. Tools that change something only ask for approval."""

import json
import re
from itertools import combinations
from typing import Any, Callable, Dict, List, Optional

from app.agent.permissions import gatekeeper
from app.core import checkout, reservations
from app.core.db_security import DatabaseSecurityEngine
from app.core.event_db import DB_PATH, EventDatabaseEngine

CITY_ALIASES = {"bangalore": "bengaluru", "bombay": "mumbai", "madras": "chennai", "delhi": "new delhi", "panaji": "goa"}


def tool_schema(name: str, description: str, properties: Dict[str, Any], required: List[str] = ()) -> Dict[str, Any]:
    function: Dict[str, Any] = {"name": name, "description": description}
    if properties:  # some providers reject an empty parameter list
        function["parameters"] = {"type": "object", "properties": properties}
        if required:
            function["parameters"]["required"] = list(required)
    return {"type": "function", "function": function}


def _next_year_for(day: str, today: str) -> str:
    """The same month in the year it next comes round, as YYYY-MM."""
    year = int(today[:4]) + (day[5:7] < today[5:7])
    return f"{year}-{day[5:7]}"


EVENT = {"type": "string", "description": "Event name. Leave out to cover all events."}
CITY = {"type": "string", "description": "Indian city. Leave out to cover all cities."}
FILTERS = {
    "event": EVENT,
    "city": CITY,
    "category": {"type": "string", "description": "Kind of event, such as music, technology or food."},
    "date_from": {"type": "string", "description": "Earliest date, YYYY-MM-DD."},
    "date_to": {"type": "string", "description": "Latest date, YYYY-MM-DD."},
}
PEOPLE = {"type": "integer", "description": "Number of tickets needed. Default 1."}
MAX_PROPOSALS = 4

TOOL_SCHEMAS = [
    tool_schema("search_events", "List events with date, venue, city and starting price.", FILTERS),
    tool_schema("get_ticket_options",
            "List ticket types with price, availability and the total for a group. Use it for prices, budgets and comparisons.",
            {**FILTERS, "people": PEOPLE,
             "budget": {"type": "number", "description": "Total budget in rupees for the whole group."}}),
    tool_schema("plan_events",
            "Find sets of different events, on different days, that fit one total budget together. Use it for trips or several events.",
            {**{k: v for k, v in FILTERS.items() if k != "event"}, "people": PEOPLE,
             "budget": {"type": "number", "description": "Total budget in rupees for everyone and all events."},
             "max_events": {"type": "integer", "description": "Most events to include, 1 to 4. Default 3."}}, ["budget"]),
    tool_schema("get_seats", "List free seat codes for one event, and the recommended best seats in each ticket type.",
            {"event": EVENT, "city": CITY,
             "people": {"type": "integer", "description": "Seats needed together. Default 2."},
             "accessible_only": {"type": "boolean", "description": "True only if the user needs wheelchair accessible seats."}},
            ["event"]),
    tool_schema("search_documents", "Search the uploaded policy and company documents.",
            {"query": {"type": "string"}}, ["query"]),
    tool_schema("propose_reservation",
            "Ask the user to approve a demo ticket hold. Call it once per ticket type. This does not reserve anything: the user must press Approve.",
            {"tier_id": {"type": "integer", "description": "tier_id returned by get_ticket_options."},
             "quantity": {"type": "integer"}}, ["tier_id", "quantity"]),
    tool_schema("book_best_seats",
            "Pick the best free seats, hold them and take the user straight to the payment page. Use it only when the user asks "
            "to book, buy or pay for tickets, or to pick the best seats for them.",
            {"event": EVENT, "city": CITY, "quantity": {"type": "integer", "description": "Number of seats."},
             "tier_id": {"type": "integer", "description": "Only if the user chose a ticket type. Leave out to get the best type."},
             "budget": {"type": "number", "description": "Total budget in rupees, if the user gave one."},
             "accessible": {"type": "boolean", "description": "True only if the user needs wheelchair accessible seats."}},
            ["event", "quantity"]),
    tool_schema("list_my_reservations", "List the demo holds made in this conversation.", {}),
    tool_schema("propose_cancellation",
            "Ask the user to approve cancelling one of their demo holds. The user must press Approve.",
            {"reference": {"type": "string", "description": "Reference from list_my_reservations, such as DEMO-0001."}},
            ["reference"]),
]


class EventTools:
    """Runs tool calls for one conversation turn and records what was done."""

    def __init__(self, event_db: EventDatabaseEngine, vector_store, conversation_id: str):
        self._event_db = event_db
        self._vector_store = vector_store
        self._conversation_id = conversation_id
        self.steps: List[str] = []
        self.proposals: List[Dict[str, Any]] = []
        self.order: Optional[Dict[str, Any]] = None  # set once seats are held for payment
        self._tools: Dict[str, Callable[..., Dict[str, Any]]] = {
            "search_events": self.search_events,
            "get_ticket_options": self.get_ticket_options,
            "plan_events": self.plan_events,
            "get_seats": self.get_seats,
            "search_documents": self.search_documents,
            "propose_reservation": self.propose_reservation,
            "book_best_seats": self.book_best_seats,
            "list_my_reservations": self.list_my_reservations,
            "propose_cancellation": self.propose_cancellation,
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

    def _match(self, event: str = "", city: str = "", category: str = "",
               date_from: str = "", date_to: str = "") -> List[Dict[str, Any]]:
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
        if category:
            wanted = category.strip().lower()
            matched = [t for t in tiers if wanted in f"{t['category']} {t['event_name']}".lower()]
            if not matched:
                raise ValueError("No such category here. Categories: " + ", ".join(sorted({t["category"] for t in tiers})))
            tiers = matched
        for value in (date_from, date_to):
            if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("Dates must look like YYYY-MM-DD.")
        if date_from or date_to:
            tiers = [t for t in tiers if (date_from or "0") <= t["event_date"] <= (date_to or "9")]
            if not tiers:
                today = reservations.today_in_india()
                if date_to and date_to < today:  # models often assume the wrong year for "in March"
                    raise ValueError(f"Those dates are in the past: today is {today}. If the user gave no year, search again "
                                     f"with the next time that date comes round, such as {_next_year_for(date_to, today)}.")
                raise ValueError("No events in those dates.")
        return tiers

    def search_events(self, event: str = "", city: str = "", **filters: str) -> Dict[str, Any]:
        self.steps.append("Searched events" + (f" in {city}" if city else ""))
        sessions: Dict[int, Dict[str, Any]] = {}
        for t in self._match(event, city, **filters):
            session = sessions.setdefault(t["schedule_id"], {
                "event": t["event_name"], "category": t["category"], "date": t["event_date"], "time": t["start_time"],
                "venue": t["venue_name"], "city": t["city"], "ended": t["ended"], "from_price": t["price"],
                "link": f"/seats?event_id={t['event_id']}&schedule_id={t['schedule_id']}",
            })
            session["from_price"] = min(session["from_price"], t["price"])
        return {"events": list(sessions.values())}

    def get_ticket_options(self, event: str = "", city: str = "", people: int = 1, budget: float = None,
                           **filters: str) -> Dict[str, Any]:
        people = int(people)
        if people < 1:
            raise ValueError("people must be at least 1.")
        options = []
        for t in self._match(event, city, **filters):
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

    def plan_events(self, budget: float, people: int = 1, max_events: int = 3, city: str = "", **filters: str) -> Dict[str, Any]:
        people, budget, max_events = int(people), float(budget), int(max_events)
        if people < 1 or not 1 <= max_events <= 4:
            raise ValueError("people must be at least 1 and max_events between 1 and 4.")
        self.steps.append(f"Planned events within ₹{budget:,.0f}")
        cheapest: Dict[int, Dict[str, Any]] = {}
        for t in self._match("", city, **filters):
            if t["ended"] or t["tickets_available"] < people:
                continue
            if t["schedule_id"] not in cheapest or t["price"] < cheapest[t["schedule_id"]]["price"]:
                cheapest[t["schedule_id"]] = t
        # Twelve sessions keep the number of combinations small.
        sessions = sorted(cheapest.values(), key=lambda t: t["price"])[:12]
        plans = []
        for size in range(max_events, 0, -1):
            for chosen in combinations(sessions, size):
                total = sum(t["price"] for t in chosen) * people
                if total <= budget and len({t["event_name"] for t in chosen}) == len({t["event_date"] for t in chosen}) == size:
                    plans.append((total, chosen))
            if plans:
                break
        plans.sort(key=lambda plan: plan[0])
        result: Dict[str, Any] = {"plans": [
            {"total": total, "left_over": budget - total, "events": [
                {"tier_id": t["tier_id"], "event": t["event_name"], "city": t["city"], "date": t["event_date"],
                 "ticket": t["tier_name"], "price_each": t["price"], "people": people, "total": t["price"] * people,
                 "tickets_left": t["tickets_available"]}
                for t in sorted(chosen, key=lambda t: t["event_date"])]}
            for total, chosen in plans[:3]
        ]}
        if not plans and sessions:
            result["cheapest_possible"] = sessions[0]["price"] * people
        return result

    def get_seats(self, event: str, city: str = "", people: int = 2, accessible_only: bool = False) -> Dict[str, Any]:
        people = int(people)
        if not 1 <= people <= reservations.MAX_QUANTITY:
            raise ValueError(f"people must be between 1 and {reservations.MAX_QUANTITY}.")
        tiers = self._match(event, city)
        schedules = sorted({t["schedule_id"] for t in tiers})
        rows = DatabaseSecurityEngine.execute_safe_query(
            DB_PATH,
            f"""SELECT st.seat_code, st.section, st.tier_name, st.is_accessible, l.city
                FROM seats st JOIN event_locations l ON st.location_id = l.location_id
                WHERE st.schedule_id IN ({", ".join(str(int(s)) for s in schedules)})
                {"AND st.is_accessible = 1" if accessible_only else ""}
                ORDER BY st.section, st.seat_number LIMIT 100""",
        )["data"]
        self.steps.append(f"Looked up seats for {event}")
        taken = {code for s in schedules for code in checkout.taken_seats(s)}
        return {
            "recommended": checkout.recommend(tiers, people, accessible_only), "recommended_for_people": people,
            "free_seats": [r for r in rows if r["seat_code"] not in taken],
        }

    def search_documents(self, query: str) -> Dict[str, Any]:
        chunks = self._vector_store.hybrid_search(query, top_k=4)
        self.steps.append("Searched documents")
        return {"passages": [{"source": c["metadata"].get("source"), "text": c["content"][:1200]} for c in chunks]}

    def _propose(self, tool_name: str, args: Dict[str, Any], description: str) -> None:
        if len(self.proposals) >= MAX_PROPOSALS:
            raise ValueError(f"Only {MAX_PROPOSALS} requests can wait for approval in one reply.")
        if any(p["description"] == description for p in self.proposals):
            raise ValueError("That request is already waiting for approval.")
        ticket = gatekeeper.create_ticket(
            tool_name=tool_name, args=args, description=description,
            risk_level="LOW", conversation_id=self._conversation_id,
        )
        self.proposals.append({
            "ticket_id": ticket.ticket_id, "tool_name": tool_name,
            "description": description, "expires_at": ticket.expires_at,
        })

    def propose_reservation(self, tier_id: int, quantity: int) -> Dict[str, Any]:
        quote = reservations.quote(int(tier_id), int(quantity))
        self._propose("create_demo_reservation", {"tier_id": quote["tier_id"], "quantity": quote["quantity"]}, quote["summary"])
        self.steps.append("Prepared a reservation for your approval")
        return {"status": "WAITING_FOR_USER_APPROVAL", "summary": quote["summary"], "total": quote["total"]}

    def book_best_seats(self, quantity: int, event: str = "", city: str = "", tier_id: int = None,
                        budget: float = None, accessible: bool = False) -> Dict[str, Any]:
        if self.order:
            raise ValueError("Seats are already waiting for payment in this reply.")
        if not event and not city and tier_id is None:
            raise ValueError("Which event would you like seats for?")
        tiers = self._match(event, city)
        if tier_id is not None:
            tiers = [t for t in tiers if t["tier_id"] == int(tier_id)]
            if not tiers:
                raise ValueError("That ticket type does not belong to this event.")
        chosen = checkout.best_seats(tiers, int(quantity), None if budget is None else float(budget), accessible)
        schedule_id = next(t["schedule_id"] for t in tiers if t["tier_id"] == chosen["tier_id"])
        self.order = checkout.create_order(schedule_id, [chosen], owner=self._conversation_id)
        self.steps.append(f"Picked the best seats for {self.order['event']}" if chosen["seats"] else f"Picked tickets for {self.order['event']}")
        self.steps.append("Opened the payment page")
        return {"status": "WAITING_FOR_PAYMENT", "lines": self.order["lines"], "total": self.order["total"]}

    def propose_cancellation(self, reference: str) -> Dict[str, Any]:
        holds = reservations.list_holds(self._conversation_id)
        hold = next((h for h in holds if h["reference"] == str(reference).strip().upper()), None)
        if hold is None:
            raise ValueError("No active reservation has that reference in this conversation.")
        self._propose("cancel_demo_reservation", {"hold_id": hold["hold_id"]}, f"{hold['reference']}: {hold['summary']}")
        self.steps.append("Prepared a cancellation for your approval")
        return {"status": "WAITING_FOR_USER_APPROVAL", "summary": hold["summary"]}

    def list_my_reservations(self) -> Dict[str, Any]:
        self.steps.append("Checked your reservations")
        return {"reservations": reservations.list_holds(self._conversation_id)}
