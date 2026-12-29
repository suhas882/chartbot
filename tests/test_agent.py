import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import main
from app.agent.event_agent import MAX_STEPS, EventAgent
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
    return EventAgent(AgentRouter(vector_store=None, llm_client=None), model), model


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
    assert "unavailable" in result["notice"] and "₹2,499" in result["response"]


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
    assert result["action_proposed"]["tool_name"] == "create_demo_reservation"
    assert reservations.list_holds("c") == []


def test_provider_selection(monkeypatch):
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "AGENT_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    assert ToolCallingClient.from_env() is None
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert ToolCallingClient.from_env().provider == "Gemini"
    monkeypatch.setenv("GROQ_API_KEY", "x")
    assert ToolCallingClient.from_env().provider == "Groq"
    monkeypatch.setenv("AGENT_PROVIDER", "ollama")
    assert not ToolCallingClient.from_env().is_cloud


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
    ("Book two general lawn tickets for Neon Nights", "2 × General Lawn Admission"),
    ("Reserve 2 General Lawn Admission tickets for Neon Nights Music & Jazz Festival", "2 × General Lawn"),
])
def test_planner_reservation(question, expected):
    assert expected in make_agent()[0].respond(question, "c")["action_proposed"]["description"]


def test_planner_asks_when_ticket_type_is_unclear():
    result = make_agent()[0].respond("Book 2 tickets for Neon Nights", "c")
    assert result["action_proposed"] is None and "Which ticket" in result["response"]


@pytest.mark.parametrize("question, reason", [
    ("Reserve 9 VIP tickets for Neon Nights", "Only 8"),
    ("Reserve 1 backstage ticket for Neon Nights", "Only 0"),
    ("Reserve 50 general lawn tickets for Neon Nights", "between 1 and 10"),
])
def test_planner_explains_impossible_reservations(question, reason):
    result = make_agent()[0].respond(question, "c")
    assert reason in result["response"] and result["action_proposed"] is None


@pytest.mark.parametrize("question", ["Give me the booking link for World Symphony Gala", "How do I book tickets for Neon Nights?"])
def test_booking_questions_are_not_reservations(question):
    assert make_agent()[0].respond(question, "c").get("action_proposed") is None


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
    return client.post("/api/chat", json=body).json()["action_proposed"]["ticket_id"]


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
