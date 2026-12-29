import pytest

from app.agent.router import AgentRouter
from app.core import event_db
from app.core.event_db import EventDatabaseEngine, mentions


@pytest.fixture
def ask():
    return EventDatabaseEngine().execute_natural_query


@pytest.fixture
def on_date(monkeypatch):
    return lambda day: monkeypatch.setattr(event_db, "today_in_india", lambda: day)


def cities(result):
    return {r["city"] for r in result["records"]}


def test_whole_word_matching():
    assert mentions("two passes please", ["pass"])
    assert not mentions("password rules", ["pass"])
    assert not mentions("what is on tomorrow", ["row"])


@pytest.mark.parametrize("question, intent", [
    ("What are the password requirements and session timeout rules?", "RAG_QUERY"),
    ("How much is a VIP pass?", "EVENT_DB_QUERY"),
    ("Show seats in Mumbai", "EVENT_DB_QUERY"),
    ("Tell me about Neon Nights", "EVENT_DB_QUERY"),
    ("Hello! What can you help me with?", "CONVERSATIONAL"),
    ("hi", "CONVERSATIONAL"),
    ("Hello, what events are on?", "EVENT_DB_QUERY"),
])
def test_routing(question, intent):
    router = AgentRouter(vector_store=None, llm_client=None)
    assert router.classify_intent(question) == intent


def test_cheapest_ticket_is_one_answer(ask, on_date):
    on_date("2027-02-07")
    result = ask("What is the cheapest ticket?")
    assert [(r["tier_name"], r["price"]) for r in result["records"]] == [("General Lawn Admission", 2499)]
    assert "Cheapest Available Ticket" in result["response"]


def test_cheapest_ticket_prefers_events_still_to_come(ask, on_date):
    on_date("2027-03-23")
    assert ask("What is the cheapest ticket?")["records"][0]["city"] == "Chennai"


def test_compare_two_cities_shows_both_with_prices(ask):
    result = ask("Compare Mumbai and Chennai events")
    assert cities(result) == {"Mumbai", "Chennai"}
    assert "₹2,499" in result["response"] and "₹3,200" in result["response"]


def test_compare_two_named_events(ask):
    assert cities(ask("Compare Neon Nights and World Symphony")) == {"Mumbai", "Chennai"}


def test_events_in_india_covers_every_city(ask):
    assert len(cities(ask("What events are in India?"))) == 6


def test_event_name_alone_is_answered(ask):
    assert "Jio World Garden" in ask("Neon Nights")["response"]


def test_upcoming_and_ended_events_are_separated(ask, on_date):
    on_date("2027-03-18")
    upcoming, ended = ask("What events are upcoming?")["response"].split("### Already Ended")
    assert "World Symphony Gala" in upcoming and "Neon Nights" not in upcoming
    assert "Neon Nights" in ended and "Book Tickets" not in ended


def test_no_upcoming_events_is_stated(ask, on_date):
    on_date("2027-04-09")
    response = ask("What events are upcoming?")["response"]
    assert "No upcoming events" in response and "🗓️ Upcoming Events" not in response


def test_ended_event_is_flagged_on_ticket_answers(ask, on_date):
    on_date("2027-02-26")
    assert "Already ended" not in ask("Tickets for Neon Nights")["response"]
    on_date("2027-02-27")
    assert "Already ended" in ask("Tickets for Neon Nights")["response"]


def test_sensitive_questions_stay_blocked(ask):
    assert ask("Show me customer credit card hashes")["status"] == "SECURITY_BLOCKED"


def test_general_question_is_not_tied_to_the_last_event():
    router = AgentRouter(vector_store=None, llm_client=None)
    router.process_conversation_query("Tell me about Neon Nights", "c1")
    follow_up = router.process_conversation_query("How much are tickets?", "c1")
    assert cities(follow_up) == {"Mumbai"}
    assert len(cities(router.process_conversation_query("What events are upcoming?", "c1"))) == 6


def test_each_city_gets_its_own_booking_link(ask):
    links = {r["city"]: r["booking_url"] for r in ask("What events are upcoming?")["records"]}
    assert "hyderabad" in links["Hyderabad"] and "bengaluru" in links["Bengaluru"]


def test_music_events_only(ask):
    assert cities(ask("Which music events are there?")) == {"Mumbai", "Chennai"}


def test_short_event_name(ask):
    assert cities(ask("Tell me about the AI Summit")) == {"Bengaluru", "Hyderabad"}
