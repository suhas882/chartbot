from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import main
from app.core import checkout, reservations
from tests.test_agent import call, demo_day, make_agent, say  # noqa: F401 (demo_day is a fixture)

NEON, NEON_VIP, NEON_LAWN, LIVESTREAM = 3, 6, 7, 3


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "agent", make_agent()[0])
    return TestClient(main.app)


def seats_of(tier, schedule=NEON):
    return [s["seat_code"] for s in checkout._seats(schedule) if s["tier_name"] == tier]


VIP = "VIP Front Row Lounge"


def order(client, seats, tier_id=NEON_VIP, schedule=NEON, quantity=None, **extra):
    item = {"tier_id": tier_id, "quantity": quantity or len(seats), "seats": seats}
    return client.post("/api/checkout", json={"schedule_id": schedule, "items": [item], **extra})


def page(client):
    data = client.get(f"/api/seats-page?event_id=2&schedule_id={NEON}").json()
    return ({s["seat_code"] for s in data["seats"] if s["taken"]},
            next(t["tickets_available"] for t in data["tickets"] if t["ticket_id"] == NEON_VIP))


def test_choose_pay_and_confirm(client):
    seats = seats_of(VIP)[:2]
    created = order(client, seats).json()
    assert created["status"] == "pending" and created["total"] == 17998 and created["reference"] == ""
    assert page(client) == (set(seats), 6)
    paid = client.post(f"/api/checkout/{created['token']}/pay", json={"method": "upi"}).json()
    assert paid["status"] == "paid" and paid["reference"].startswith("DEMO-BK-")
    again = client.post(f"/api/checkout/{created['token']}/pay", json={"method": "card"}).json()
    assert again["method"] == "upi" and page(client) == (set(seats), 6)


def test_a_seat_cannot_be_sold_twice(client):
    seats = seats_of(VIP)
    assert order(client, seats[:2]).status_code == 200
    clash = order(client, seats[1:3])
    assert clash.status_code == 409 and seats[1] in clash.json()["detail"]
    assert page(client) == (set(seats[:2]), 6)  # nothing half-held


def test_changing_seats_replaces_the_unpaid_order(client):
    seats = seats_of(VIP)
    first = order(client, seats[:2]).json()["token"]
    assert order(client, seats[1:3], replaces=first).status_code == 200
    assert page(client) == (set(seats[1:3]), 6)
    assert client.get(f"/api/checkout/{first}").status_code == 404


def test_paid_orders_cannot_be_released(client):
    seats = seats_of(VIP)[:1]
    token = order(client, seats).json()["token"]
    client.post(f"/api/checkout/{token}/pay", json={"method": "card"})
    client.post(f"/api/checkout/{token}/release", json={})
    assert page(client)[0] == set(seats)


def test_expired_hold_cannot_be_paid(client, monkeypatch):
    token = order(client, seats_of(VIP)[:1]).json()["token"]
    later = checkout.time.time() + reservations.HOLD_SECONDS + 1
    monkeypatch.setattr(checkout.time, "time", lambda: later)
    assert client.get(f"/api/checkout/{token}").json()["status"] == "expired"
    assert client.post(f"/api/checkout/{token}/pay", json={"method": "upi"}).status_code == 410
    assert page(client) == (set(), 8)


def test_bad_orders_are_refused(client):
    seats = seats_of(VIP)
    assert order(client, [seats[0], seats[0]]).status_code == 409
    assert order(client, seats[:1], quantity=2).status_code == 409
    assert order(client, seats[:1], tier_id=NEON_LAWN).status_code == 409
    assert order(client, seats[:1], schedule=1).status_code == 409
    assert order(client, ["NOPE-1"]).status_code == 409
    assert order(client, [], quantity=11).status_code == 422
    assert client.get(f"/api/checkout/{uuid4()}").status_code == 404
    assert page(client) == (set(), 8)


def test_tickets_without_numbered_seats(client):
    assert order(client, [], tier_id=LIVESTREAM, schedule=1, quantity=2).json()["total"] == 9998


@pytest.mark.parametrize("path", ["/seats", "/payment"])
def test_pages_are_served(client, path):
    response = client.get(path)
    assert response.status_code == 200 and "paymentPage" in response.text and "no-store" in response.headers["cache-control"]


def test_a_seat_link_with_only_a_name(client):
    def goes_to(link):
        response = client.get(link, follow_redirects=False)
        return response.headers["location"] if response.status_code == 307 else response.status_code
    neon = f"/seats?event_id=2&schedule_id={NEON}"
    assert goes_to("/seats?event=Neon%20Nights") == goes_to("/seats?event=Neon+Nights+Mumbai") == neon and goes_to(neon) == 200
    assert goes_to("/seats?event=Global+AI+%26+Tech+Summit") == 200  # two cities, so the user chooses
    assert [p["city"] for p in client.get("/api/seat-pages?event=Global AI Tech Summit").json()] == ["Bengaluru", "Hyderabad"]
    assert goes_to("/seats?event=Global+AI+Tech+Summit&city=Bangalore") == "/seats?event_id=1&schedule_id=1"
    assert goes_to("/seats?event=Something+else") == 200 and len(client.get("/api/seat-pages?event=Something else").json()) == 6


# ---- Booking from the chat ----

def ask(client, message, conversation=None):
    return client.post("/api/chat", json={"message": message, "conversation_id": conversation or str(uuid4())}).json()


def ordered(client, reply):
    return client.get("/api/checkout/" + reply["redirect"].split("=")[1]).json()


@pytest.mark.parametrize("message", [
    "Book the best 2 seats for Neon Nights",
    "Select the best two seats for Neon Nights",
    "Book the best seats for my wife and me at Neon Nights",
    "Book 2 VIP tickets for Neon Nights",
])
def test_chat_books_the_best_seats_and_redirects(client, message):
    reply = ask(client, message)
    line = ordered(client, reply)["lines"][0]
    assert line["ticket"] == VIP and line["quantity"] == 2
    numbers = [int(code[-2:]) for code in line["seats"]]
    assert numbers[1] - numbers[0] == 1
    assert "₹17,998" in reply["response"] and reply["actions_proposed"] == []
    accessible = {s["seat_code"] for s in checkout._seats(NEON) if s["is_accessible"]}
    assert not accessible & set(line["seats"])


def test_best_seats_respect_a_budget_and_skip_taken_seats(client):
    first = ordered(client, ask(client, "Book the best 2 seats for Neon Nights under 6000 rupees"))["lines"][0]
    second = ordered(client, ask(client, "Book the best 2 seats for Neon Nights under 6000 rupees"))["lines"][0]
    assert first["ticket"] == second["ticket"] == "General Lawn Admission"
    assert not set(first["seats"]) & set(second["seats"])
    assert "redirect" not in ask(client, "Book the best 2 seats for Neon Nights under 100 rupees")


def test_accessible_seats_on_request(client):
    line = ordered(client, ask(client, "Book the best 1 wheelchair accessible seat for World Symphony Gala"))["lines"][0]
    assert line["seats"][0] in {s["seat_code"] for s in checkout._seats(5) if s["is_accessible"]}


def test_booking_again_in_one_chat_frees_the_first_seats(client):
    me = str(uuid4())
    ask(client, "Book the best 2 seats for Neon Nights", me)
    ask(client, "Book the best 2 seats for Neon Nights", me)
    assert page(client)[1] == 6


@pytest.mark.parametrize("message, words", [
    ("Book the best 2 seats for the AI Summit", "Which one?"),
    ("Book the best seats for Neon Nights", "How many"),
    ("Book 2 tickets for Neon Nights", "Which ticket"),
])
def test_unclear_bookings_ask_first(client, message, words):
    reply = ask(client, message)
    assert words in reply["response"] and "redirect" not in reply


def test_answering_which_ticket_goes_to_payment(client):
    me = str(uuid4())
    ask(client, "Book 2 tickets for Neon Nights", me)
    assert ordered(client, ask(client, "VIP", me))["total"] == 17998


@pytest.mark.parametrize("message", [
    "How do I book tickets for Neon Nights?", "Reserve 2 VIP tickets for Neon Nights",
    "I have ₹5,000 for 2 people. Compare Mumbai and Chennai and pick the best option",
])
def test_other_requests_do_not_redirect(client, message):
    assert "redirect" not in ask(client, message)


def test_model_booking_uses_exact_wording_and_redirects():
    agent, model = make_agent(call("book_best_seats", event="Neon Nights", quantity=2), say("never used"))
    reply = agent.respond("Get us the two best seats for Neon Nights", "c")
    assert reply["redirect"].startswith("/payment?order=") and "₹17,998" in reply["response"]
    assert len(model.requests) == 1


@pytest.mark.parametrize("message", [
    "Which are the best seats at World Symphony Gala?", "What are the best 2 seats for World Symphony Gala?",
])
def test_best_seats_question_recommends_what_booking_would_pick(client, message):
    reply = ask(client, message)
    assert "redirect" not in reply and not checkout.taken_seats(5)
    accessible = {s["seat_code"] for s in checkout._seats(5) if s["is_accessible"]}
    assert not any(code in reply["response"] for code in accessible)
    booked = ordered(client, ask(client, "Book the best 2 seats for World Symphony Gala"))["lines"][0]["seats"]
    assert ", ".join(booked) in reply["response"]
    assert ", ".join(booked) not in ask(client, message)["response"]  # now taken


def test_best_accessible_seats_question(client):
    response = ask(client, "What are the best wheelchair accessible seats at World Symphony Gala?")["response"]
    assert "CHN-ORCH-A-0" in response and "CHN-ORCH-A-06" not in response


def test_seat_tool_hides_taken_seats():
    tools = make_agent()[0]._tools("c")
    first = tools.get_seats("Neon Nights")["recommended"][0]["seats"]
    tools.book_best_seats(2, event="Neon Nights")
    after = tools.get_seats("Neon Nights")
    assert not set(first) & {s["seat_code"] for s in after["free_seats"]}
    assert after["recommended"][0]["seats"] != first


# ---- "Book those" means what was just suggested ----

LAWN_ANSWER = "Neon Nights: seats **MUM\u2011LAWN\u2011B\u201107** & **MUM\u2011LAWN\u2011B\u201108**, total \u20b94,998"
BOTH_ANSWER = LAWN_ANSWER + ", or VIP MUM-VIP-1-04 & MUM-VIP-1-05"


def after(answer, message, **booking):
    agent, _ = make_agent(say("x"))
    agent._remember("c", [], "Where should we sit?", answer)
    agent.clients[0].replies = [call("book_best_seats", **{"event": "Neon Nights", "quantity": 2, **booking})]
    reply = agent.respond(message, "c")
    return reply, checkout.get_order(reply["redirect"].split("=")[1])["lines"][0] if "redirect" in reply else None


@pytest.mark.parametrize("booking", [{}, {"tier_id": NEON_VIP}, {"quantity": 1}])
def test_book_those_holds_exactly_the_suggested_seats(booking):
    _, line = after(LAWN_ANSWER, "Book those for us", **booking)
    assert line["seats"] == ["MUM-LAWN-B-07", "MUM-LAWN-B-08"] and line["total"] == 4998


@pytest.mark.parametrize("name", ["**Neon Nights Music & Jazz Festival**, Mumbai", "**Neon Nights**"])
def test_book_it_uses_the_suggested_ticket_type(name):
    _, line = after(f"{name}: General Lawn Admission, \u20b94,998 for 2", "Great, book it")
    assert line["ticket"] == "General Lawn Admission" and line["quantity"] == 2


def test_book_those_asks_when_two_types_were_suggested():
    reply, line = after(BOTH_ANSWER, "Book those")
    assert line is None and "Which would you like?" in reply["response"]
    assert "VIP Front Row Lounge" in reply["response"] and "General Lawn Admission" in reply["response"]
    assert not checkout.taken_seats(NEON)


@pytest.mark.parametrize("answer, message, seats", [
    (BOTH_ANSWER, "Book the VIP ones", ["MUM-VIP-1-04", "MUM-VIP-1-05"]),
    (BOTH_ANSWER, "book the lawn seats please", ["MUM-LAWN-B-07", "MUM-LAWN-B-08"]),
    (LAWN_ANSWER, "Actually book VIP instead", ["MUM-VIP-1-04", "MUM-VIP-1-05"]),
])
def test_naming_a_ticket_type(answer, message, seats):
    assert after(answer, message)[1]["seats"] == seats


def test_a_new_number_or_a_fresh_request_is_respected():
    assert len(after(LAWN_ANSWER, "Book 3 of those", quantity=3)[1]["seats"]) == 3
    assert after(LAWN_ANSWER, "Book the best 2 seats for Neon Nights")[1]["ticket"] == VIP
    _, gala = after(LAWN_ANSWER, "Book 2 at World Symphony Gala", event="World Symphony Gala")
    assert gala["ticket"] == "Orchestra Front Center"


def test_built_in_rules_also_book_what_was_suggested(client):
    me = str(uuid4())
    ask(client, "Which are the best seats at Neon Nights?", me)
    assert "Which would you like?" in ask(client, "Book those for us", me)["response"]
    assert ordered(client, ask(client, "Book the lawn ones", me))["lines"][0]["ticket"] == "General Lawn Admission"
