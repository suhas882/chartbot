import pytest
from fastapi.testclient import TestClient

from app import main
from app.core import checkout, reservations
from tests.test_agent import demo_day  # noqa: F401 (a fixture)

HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}


@pytest.fixture
def rpc():
    with TestClient(main.app) as client:
        def send(method, **params):
            response = client.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            assert response.status_code == 200, response.text
            return response.json()["result"]
        yield send


def use(rpc, name, **arguments):
    return rpc("tools/call", name=name, arguments=arguments)


def test_connects_and_offers_only_look_ups(rpc):
    hello = rpc("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "test", "version": "1"})
    assert hello["serverInfo"]["name"] == "chartbot-events"
    tools = rpc("tools/list")["tools"]
    assert {t["name"] for t in tools} == {"search_events", "get_ticket_options", "plan_events", "get_best_seats"}
    assert all(t["annotations"]["readOnlyHint"] for t in tools)


def test_look_ups(rpc, monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://example.test/")
    events = use(rpc, "search_events", city="Mumbai")["structuredContent"]["events"]
    assert events[0]["link"] == "https://example.test/seats?event_id=2&schedule_id=3"
    options = use(rpc, "get_ticket_options", city="Mumbai", people=2, budget=5000)["structuredContent"]["options"]
    assert options[0]["total"] == 4998 and options[0]["within_budget"]
    assert use(rpc, "plan_events", budget=25000, people=2)["structuredContent"]["plans"][0]["total"] == 19396
    seats = use(rpc, "get_best_seats", event="Neon Nights")["structuredContent"]
    assert seats["recommended"][0]["ticket"] == "VIP Front Row Lounge"
    assert not checkout.taken_seats(3) and not reservations.list_holds("mcp")


@pytest.mark.parametrize("name, arguments, words", [
    ("search_events", {"city": "Paris"}, "Nothing in that city"),
    ("get_best_seats", {"event": "Neon Nights", "people": 99}, "people"),
    ("book_best_seats", {"event": "Neon Nights", "quantity": 2}, "book_best_seats"),
])
def test_bad_calls_are_explained(rpc, name, arguments, words):
    try:
        result = use(rpc, name, **arguments)
    except KeyError:  # an unknown tool may be a protocol error instead of a tool error
        assert name == "book_best_seats"
        return
    assert result["isError"] and words in result["content"][0]["text"]


def test_the_website_still_works_beside_it():
    with TestClient(main.app) as client:
        assert client.get("/api/health").status_code == 200 and client.get("/").status_code == 200
