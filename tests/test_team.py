import json

import pytest

from app.agent.event_tools import TOOL_SCHEMAS
from app.agent.team import BOOKING, PLANNER, first_agent
from app.core import event_db, reservations
from tests.test_agent import call, demo_day, make_agent, say  # noqa: F401 (demo_day is a fixture)


def outputs(model):
    return [json.loads(m["content"]) for m in model.requests[-1] if m["role"] == "tool"]


def test_every_tool_belongs_to_an_agent_and_only_booking_can_change_things():
    names = {s["function"]["name"] for s in TOOL_SCHEMAS}
    assert PLANNER.tools | BOOKING.tools == names
    assert not PLANNER.tools & {"book_best_seats", "propose_reservation", "propose_cancellation"}


def test_planner_hands_over_to_booking():
    agent, model = make_agent(call("hand_over"), call("get_seats", event="Neon Nights"), say("Seats 4 and 5."))
    reply = agent.respond("We loved the sound of Neon Nights, where should we sit?", "c")
    assert reply["agents"] == ["Planner", "Booking"] and reply["response"] == "Seats 4 and 5."
    assert "Planner agent" in model.requests[0][0]["content"] and "Booking agent" in model.requests[1][0]["content"]
    assert "recommended" in outputs(model)[-1]


def test_booking_words_go_straight_to_booking():
    agent, _ = make_agent(call("book_best_seats", event="Neon Nights", quantity=2), say("unused"))
    reply = agent.respond("Book the best 2 seats for Neon Nights", "c")
    assert reply["agents"] == ["Booking"] and reply["redirect"]


def test_an_agent_cannot_use_the_other_agents_tools():
    agent, model = make_agent(call("book_best_seats", event="Neon Nights", quantity=2), say("Sorry."))
    reply = agent.respond("What is on in Mumbai?", "c")
    assert "redirect" not in reply and "no tool" in outputs(model)[0]["error"]


def test_agents_cannot_pass_a_request_back_and_forth_forever():
    agent, model = make_agent(call("hand_over"), call("hand_over"), call("hand_over"), say("Which event?"))
    reply = agent.respond("Hmm", "c")
    assert reply["agents"] == ["Planner", "Booking", "Planner"] and "Already handed over" in outputs(model)[-1]["error"]


def test_the_same_agent_answers_a_short_follow_up():
    agent, _ = make_agent(say("Which ticket?"), say("Done."))
    agent.respond("Reserve 2 tickets for Neon Nights", "c")
    assert agent.respond("VIP please", "c")["agents"] == ["Booking"]
    agent.clear_conversation("c")
    assert agent.respond("VIP please", "c")["agents"] == ["Planner"]


@pytest.mark.parametrize("message, expected", [
    ("Cancel it", BOOKING), ("Which seats are best?", BOOKING), ("Plan 3 events", PLANNER), ("I read a book review", BOOKING),
])
def test_first_agent(message, expected):
    assert first_agent(message, PLANNER) is expected


def test_wrong_year_is_sent_back_for_correction(monkeypatch):
    for module in (event_db, reservations):
        monkeypatch.setattr(module, "today_in_india", lambda: "2026-12-29")
    agent, model = make_agent(
        call("search_events", category="technology", date_from="2026-03-01", date_to="2026-03-31"),
        call("search_events", category="technology", date_from="2027-03-01", date_to="2027-03-31"), say("Two events."))
    agent.respond("What tech events are on in March?", "c")
    first, second = outputs(model)
    assert "in the past" in first["error"] and "2027-03" in first["error"]
    assert {e["city"] for e in second["events"]} == {"New Delhi", "Hyderabad"}


def test_empty_future_dates_are_not_called_past():
    tools = make_agent()[0]._tools("c")
    with pytest.raises(ValueError, match="No events in those dates"):
        tools.search_events(date_from="2027-07-01", date_to="2027-07-31")
