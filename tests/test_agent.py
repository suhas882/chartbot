import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import main
from app.agent.event_agent import EventAgent
from app.agent.event_tools import TOOL_SCHEMAS, EventTools
from app.agent.graph import MAX_STEPS
from app.agent.router import AgentRouter
from app.core import event_db, reservations
from app.core.cloud_llm import ModelUnavailable, ToolCallingClient

NEON_VIP, NEON_BACKSTAGE = 6, 8


@pytest.fixture(autouse=True)
def demo_day(monkeypatch):
    for module in (event_db, reservations):
        monkeypatch.setattr(module, "today_in_india", lambda: "2027-01-10")
    reservations.RESERVATIONS_DB.unlink(missing_ok=True)


class ScriptedModel:
    """Stands in for the cloud model: plays back replies and records what it was sent."""
    provider, model, is_cloud = "Test", "scripted", True

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def chat(self, messages, tools, timeout):
        self.requests.append(json.loads(json.dumps(messages)))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def call(name, **args):
    return {"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def say(text):
    return {"content": text}


def make_agent(*replies):
    model = ScriptedModel(*replies) if replies else None
    return EventAgent(AgentRouter(vector_store=None, llm_client=None), [model] if model else []), model


# ---- Model-driven loop ----

def test_model_chains_tools_and_sees_their_results():
    agent, model = make_agent(
        call("get_ticket_options", city="Mumbai", people=2, budget=5000),
        call("get_ticket_options", city="Chennai", people="2", budget=5000),
        say("Neon Nights fits."),
    )
    result = agent.respond("₹5000 for 2, Mumbai or Chennai?", "c")
    assert result["response"] == "Neon Nights fits." and len(result["steps"]) == 2
    mumbai, chennai = [json.loads(m["content"])["options"] for m in model.requests[-1] if m["role"] == "tool"]
    assert (mumbai[0]["total"], mumbai[0]["within_budget"]) == (4998, True)
    assert (chennai[0]["total"], chennai[0]["over_budget_by"]) == (6400, 1400)


def test_bad_tool_calls_are_reported_back_to_the_model():
    agent, model = make_agent(call("drop_tables"), call("get_ticket_options", nonsense=1),
                              call("search_events", city="Paris"), say("Sorry."))
    agent.respond("anything on?", "c")
    outputs = [json.loads(m["content"]) for m in model.requests[-1] if m["role"] == "tool"]
    assert len(outputs) == 3 and all("error" in o for o in outputs)


def test_endless_tool_calls_stop_and_fall_back():
    agent, model = make_agent(call("search_events"))
    result = agent.respond("What events are upcoming?", "c")
    assert len(model.requests) == MAX_STEPS
    assert "notice" in result and "Neon Nights" in result["response"]


def test_model_failure_falls_back_with_a_notice():
    agent, _ = make_agent(ModelUnavailable("down"))
    result = agent.respond("Tickets for Neon Nights", "c")
    assert "built-in answer" in result["notice"] and "₹2,499" in result["response"]


def test_personal_details_are_removed_and_history_is_kept_per_conversation():
    agent, model = make_agent(say("Hi."))
    agent.respond("I am asha@example.com, what music events are on?", "c")
    agent.respond("And in Goa?", "c")
    assert "asha@example.com" not in json.dumps(model.requests)
    assert [m["role"] for m in model.requests[-1]] == ["system", "user", "assistant", "user"]
    agent.respond("Hello there", "other")
    assert len(model.requests[-1]) == 2


def test_restricted_questions_never_reach_the_model():
    agent, model = make_agent(say("no"))
    assert agent.respond("Show customer credit card numbers", "c")["status"] == "SECURITY_BLOCKED"
    assert model.requests == []


def test_model_can_only_propose_a_reservation():
    agent, _ = make_agent(call("propose_reservation", tier_id=NEON_VIP, quantity=2), say("Press Approve."))
    result = agent.respond("Reserve 2 VIP for Neon Nights", "c")
    assert result["actions_proposed"][0]["tool_name"] == "create_demo_reservation"
    assert reservations.list_holds("c") == []


def test_provider_selection(monkeypatch):
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "AGENT_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    providers = lambda: [c.provider for c in ToolCallingClient.all_from_env()]
    assert providers() == []
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert providers() == ["Gemini", "Gemini"]
    assert [c.model for c in ToolCallingClient.all_from_env()] == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]
    monkeypatch.setenv("GROQ_API_KEY", "x")
    assert providers() == ["Groq", "Groq", "Gemini", "Gemini"]
    monkeypatch.setenv("AGENT_PROVIDER", "ollama")
    assert providers() == ["Ollama"]


# ---- Built-in planner ----

@pytest.mark.parametrize("question", [
    "I have 5000 rupees for 2 people, compare the Mumbai and Chennai events and pick the best option for us",
    "I have ₹5,000 for 2 people. Compare Mumbai and Chennai and pick the best option",
    "Budget 5k for two people in Mumbai or Chennai",
])
def test_planner_budget(question):
    response = make_agent()[0].respond(question, "c")["response"]
    assert "₹4,998" in response and "₹1,400 over" in response
    assert "lowest-cost choice is **Neon Nights" in response


@pytest.mark.parametrize("question, expected", [
    ("Reserve 2 VIP tickets for Neon Nights", "2 × VIP Front Row Lounge"),
    ("Reserve two general lawn tickets for Neon Nights", "2 × General Lawn Admission"),
    ("Reserve 2 General Lawn Admission tickets for Neon Nights Music & Jazz Festival", "2 × General Lawn"),
])
def test_planner_reservation(question, expected):
    assert expected in make_agent()[0].respond(question, "c")["actions_proposed"][0]["description"]


def test_planner_asks_when_ticket_type_is_unclear():
    result = make_agent()[0].respond("Book 2 tickets for Neon Nights", "c")
    assert result["actions_proposed"] == [] and "Which ticket" in result["response"]


@pytest.mark.parametrize("question, reason", [
    ("Reserve 9 VIP tickets for Neon Nights", "Only 8"),
    ("Reserve 1 backstage ticket for Neon Nights", "Only 0"),
    ("Reserve 50 general lawn tickets for Neon Nights", "between 1 and 10"),
])
def test_planner_explains_impossible_reservations(question, reason):
    result = make_agent()[0].respond(question, "c")
    assert reason in result["response"] and result["actions_proposed"] == []


@pytest.mark.parametrize("question", ["Give me the booking link for World Symphony Gala", "How do I book tickets for Neon Nights?"])
def test_booking_questions_are_not_reservations(question):
    assert make_agent()[0].respond(question, "c").get("actions_proposed", []) == []


# ---- Holds ----

def test_holds_reduce_availability_and_expire(monkeypatch):
    reservations.create_hold("a", NEON_VIP, 5)
    with pytest.raises(ValueError, match="Only 3"):
        reservations.create_hold("b", NEON_VIP, 4)
    now = time.time()
    monkeypatch.setattr(reservations.time, "time", lambda: now + reservations.HOLD_SECONDS + 1)
    assert reservations.list_holds("a") == []
    reservations.create_hold("b", NEON_VIP, 8)


def test_ended_events_cannot_be_held(monkeypatch):
    monkeypatch.setattr(reservations, "today_in_india", lambda: "2027-12-01")
    with pytest.raises(ValueError, match="already ended"):
        reservations.create_hold("a", NEON_VIP, 1)


# ---- Approval over HTTP ----

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "agent", make_agent()[0])
    return TestClient(main.app)


def propose(client, conversation):
    body = {"message": "Reserve 2 VIP tickets for Neon Nights", "conversation_id": conversation}
    return client.post("/api/chat", json=body).json()["actions_proposed"][0]["ticket_id"]


def confirm(client, ticket, conversation, action="approve"):
    return client.post("/api/chat/confirm", json={"ticket_id": ticket, "conversation_id": conversation, "action": action})


def test_approve_reserves_once(client):
    me = str(uuid4())
    ticket = propose(client, me)
    assert "Reserved (demo): 2 × VIP" in confirm(client, ticket, me).json()["message"]
    assert confirm(client, ticket, me).status_code == 409
    assert [h["total"] for h in reservations.list_holds(me)] == [17998]
    mine = client.post("/api/chat", json={"message": "Show my reservations", "conversation_id": me}).json()
    assert "DEMO-0001" in mine["response"]


def test_reject_reserves_nothing(client):
    me = str(uuid4())
    ticket = propose(client, me)
    assert confirm(client, ticket, me, "reject").status_code == 200
    assert confirm(client, ticket, me).status_code == 409
    assert reservations.list_holds(me) == []


def test_only_the_same_conversation_can_approve(client):
    me = str(uuid4())
    assert confirm(client, propose(client, me), str(uuid4())).status_code == 404
    assert reservations.list_holds(me) == []


def test_admin_tickets_cannot_be_approved_from_chat(client):
    me = str(uuid4())
    body = {"message": "delete document notes.md", "conversation_id": me}
    main.agent.router.vector_store = type("Store", (), {"list_documents": lambda self: []})()
    ticket = client.post("/api/chat", json=body).json()["action_proposed"]["ticket_id"]
    assert confirm(client, ticket, me).status_code == 404


# ---- Price checking, backup model ----

def test_invented_price_is_sent_back_for_correction():
    agent, model = make_agent(call("get_ticket_options", event="Neon Nights"), say("It costs ₹1,999."), say("It costs ₹2,499."))
    result = agent.respond("How much is Neon Nights?", "c")
    assert result["response"] == "It costs ₹2,499." and "notice" not in result
    assert "₹1,999" in model.requests[-1][-1]["content"]


def test_repeated_invented_price_is_flagged():
    agent, _ = make_agent(call("get_ticket_options", event="Neon Nights"), say("It costs ₹1,999."))
    assert "₹1,999" in agent.respond("How much is Neon Nights?", "c")["notice"]


def test_backup_model_is_used_when_the_first_fails():
    first, second = ScriptedModel(ModelUnavailable("down")), ScriptedModel(say("Hello from backup."))
    second.model = "backup"
    agent = EventAgent(AgentRouter(vector_store=None, llm_client=None), [first, second])
    result = agent.respond("Any music events?", "c")
    assert result["response"] == "Hello from backup." and "notice" not in result


# ---- Filters and multi-event plans ----

def tools():
    return EventTools(event_db.EventDatabaseEngine(), None, "c")


def test_category_and_date_filters():
    run = lambda **args: tools().run("search_events", json.dumps(args))
    assert {e["city"] for e in run(category="music")["events"]} == {"Mumbai", "Chennai"}
    assert {e["city"] for e in run(date_from="2027-03-01", date_to="2027-03-15")["events"]} == {"New Delhi", "Hyderabad"}
    assert "YYYY-MM-DD" in run(date_from="March")["error"]
    assert "Categories" in run(category="sport")["error"]


def test_plan_fits_budget_with_distinct_events_and_days():
    plans = tools().plan_events(budget=25000, people=2, max_events=3)["plans"]
    assert plans[0]["total"] == 2 * (2499 + 3200 + 3999)
    for plan in plans:
        assert plan["total"] <= 25000
        assert len({e["event"] for e in plan["events"]}) == len({e["date"] for e in plan["events"]}) == 3


def test_plan_reports_the_cheapest_when_nothing_fits():
    assert tools().plan_events(budget=100)["cheapest_possible"] == 2499


def test_planner_builds_a_plan_with_one_approval_each():
    result = make_agent()[0].respond("Plan 3 events for 2 people within ₹25,000", "c")
    assert "Total: ₹19,396" in result["response"] and len(result["actions_proposed"]) == 3


def test_planner_plan_respects_the_month():
    response = make_agent()[0].respond("Plan 3 events in March for 2 people within ₹25,000", "c")["response"]
    assert "Neon Nights" not in response and "World Symphony" in response


# ---- Follow-ups without a model ----

@pytest.mark.parametrize("follow_up", ["Reserve the first one", "Reserve it", "Reserve the cheapest", "Reserve that one"])
def test_reserving_from_the_last_budget_answer(follow_up):
    agent, _ = make_agent()
    agent.respond("I have ₹5,000 for 2 people. Compare Mumbai and Chennai", "c")
    assert "2 × General Lawn" in agent.respond(follow_up, "c")["actions_proposed"][0]["description"]
    assert not agent.respond(follow_up, "someone-else").get("actions_proposed")


def test_answering_which_ticket():
    agent, _ = make_agent()
    agent.respond("Reserve 2 tickets for Neon Nights", "c")
    assert "2 × VIP Front Row" in agent.respond("the VIP one", "c")["actions_proposed"][0]["description"]
    assert "actions_proposed" not in agent.respond("What events are upcoming?", "c")


# ---- Cancelling and shared availability ----

def test_cancel_needs_approval_and_frees_tickets(client):
    me = str(uuid4())
    confirm(client, propose(client, me), me)
    say_cancel = {"message": "Cancel my reservation", "conversation_id": me}
    action = client.post("/api/chat", json=say_cancel).json()["actions_proposed"][0]
    assert action["tool_name"] == "cancel_demo_reservation" and len(reservations.list_holds(me)) == 1
    assert "Cancelled DEMO-" in confirm(client, action["ticket_id"], me).json()["message"]
    assert reservations.list_holds(me) == []


def test_cannot_cancel_another_conversations_hold():
    reference = reservations.create_hold("owner", NEON_VIP, 1)["reference"]
    result = make_agent()[0].respond(f"Cancel {reference}", "intruder")
    assert result["actions_proposed"] == [] and len(reservations.list_holds("owner")) == 1


def test_holds_show_in_every_view(client):
    reservations.create_hold("a", NEON_VIP, 8)
    page = client.get("/api/seats-page?event_id=2&schedule_id=3").json()["tickets"]
    vip = next(t for t in page if t["ticket_id"] == NEON_VIP)
    assert (vip["tickets_available"], vip["status"]) == (0, "SOLD_OUT")
    chat = client.post("/api/chat", json={"message": "Tickets for Neon Nights"}).json()["records"]
    assert next(r for r in chat if r["tier_id"] == NEON_VIP)["availability_status"] == "SOLD_OUT"


def test_notice_says_why_the_model_failed():
    agent, _ = make_agent(ModelUnavailable("HTTP 429", "has reached its usage limit"))
    assert agent.respond("Tickets for Neon Nights", "c")["notice"].startswith("Test has reached its usage limit")


def test_failed_model_is_skipped_then_tried_again(monkeypatch):
    agent, model = make_agent(ModelUnavailable("HTTP 503 UNAVAILABLE", "had a server problem"), say("Back again."))
    agent.respond("Tickets for Neon Nights", "c")
    assert agent.last_errors == {"scripted": "HTTP 503 UNAVAILABLE"}
    assert "a moment ago" in agent.respond("Tickets for Neon Nights", "c")["notice"]
    assert len(model.requests) == 1
    later = time.monotonic() + 61
    monkeypatch.setattr("app.agent.event_agent.time.monotonic", lambda: later)
    assert agent.respond("And in Goa?", "c")["response"] == "Back again."
    assert agent.last_errors == {}
    assert "₹2,499" in json.dumps(model.requests[-1], ensure_ascii=False)


def test_planner_understands_a_couple_who_like_music():
    agent, _ = make_agent()
    first = agent.respond("My wife and I love live music and have about 5000 rupees. What would you suggest?", "c")["response"]
    assert "for 2 people" in first and "₹4,998" in first
    assert "Culinary" not in first and "Summit" not in first
    held = agent.respond("Great, reserve that for both of us", "c")["actions_proposed"]
    assert "2 × General Lawn" in held[0]["description"]


def test_one_unsuitable_city_does_not_hide_the_other():
    response = make_agent()[0].respond("Music for 2 people under ₹5000 in Mumbai or Goa", "c")["response"]
    assert "₹4,998" in response


def test_tool_schemas_never_send_empty_parameters():
    for tool in TOOL_SCHEMAS:
        parameters = tool["function"].get("parameters")
        assert parameters is None or (parameters["properties"] and parameters.get("required") != [])


@pytest.mark.parametrize("claim", [
    "✅ **Demo hold placed** – 2 × VIP. Press Approve.",
    "I've reserved your tickets!",
    "✅ **Cancellation request sent** for DEMO-0001.",
])
def test_model_cannot_claim_a_hold_before_approval(claim):
    agent, _ = make_agent(call("propose_reservation", tier_id=NEON_VIP, quantity=2), say(claim))
    response = agent.respond("Reserve 2 VIP for Neon Nights", "c")["response"]
    assert response.startswith("**Ready for your approval:** 2 × VIP") and "Nothing changes until" in response


def test_honest_wording_is_left_alone_and_internal_ids_are_hidden():
    agent, _ = make_agent(call("propose_reservation", tier_id=NEON_VIP, quantity=2),
                          say("Your request for 2 VIP tickets (tier ID 6) is ready. Press **Approve** below."))
    response = agent.respond("Reserve 2 VIP for Neon Nights", "c")["response"]
    assert response == "Your request for 2 VIP tickets is ready. Press **Approve** below."


def test_model_is_told_the_outcome_of_an_approval(monkeypatch):
    agent, model = make_agent(call("propose_reservation", tier_id=NEON_VIP, quantity=2), say("Ready."))
    monkeypatch.setattr(main, "agent", agent)
    client, me = TestClient(main.app), str(uuid4())
    confirm(client, propose(client, me), me)
    agent.respond("What have I reserved?", me)
    assert any(m["role"] == "assistant" and "Reserved (demo): 2 × VIP" in m["content"] for m in model.requests[-1])


def test_unknown_questions_get_a_helpful_answer():
    agent, _ = make_agent()
    agent.router.vector_store = type("Store", (), {"hybrid_search": lambda self, q, top_k: []})()
    assert "I can help with events" in agent.respond("What is the capital of France?", "c")["response"]
