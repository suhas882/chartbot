"""Tasks that are not about events. They run only in a window on the user's own computer."""

import json

import pytest

from app import main
from app.agent import found_events
from app.browser.session import any_task
from fastapi.testclient import TestClient
from tests.test_agent import call, demo_day  # noqa: F401 (demo_day is a fixture)
from tests.test_agent_window import reply, window  # noqa: F401 (fixtures)
from tests.test_task_agent import done, go, no_mcp, on, plan, runner, site, wait  # noqa: F401 (fixtures)


@pytest.fixture(autouse=True)
def on_my_computer(monkeypatch):
    monkeypatch.setenv("AGENT_WINDOW", "on")
    for name in ("PUBLIC_URL", "RENDER_EXTERNAL_URL", "BROWSER_ALLOWED_SITES"):
        monkeypatch.delenv(name, raising=False)


def items(*rows):
    return call("save_items", items=[dict(zip(("name", "price", "details"), r)) for r in rows])


def test_shopping_from_the_list_to_the_checked_answer(runner, window, site):
    tasks, model = runner(plan("Open a shop", "Compare"), call("browser_navigate", url=f"{site}/shop"), call("extract_event_details"),
                          items(("Blue Book 14 (8 GB/512 GB)", 45990, "8 GB memory"), ("Grey Book Pro 16", 72500, "32 GB memory"), ("Invented Book", 100, "")),
                          call("compare_events", budget=60000), done("Take the Grey Book Pro 16 for ₹72,500."), done("Take the Blue Book 14 (8 GB/512 GB) for ₹45,990."))
    run = go(tasks, site, "Find a laptop under ₹60,000")
    reply(tasks, run, "control")
    view = wait(tasks, run)
    assert view["general"] and view["completed"] and f"({site}/laptop?pid=7" in view["answer"]
    found = {e["name"]: e for e in view["found"]}
    assert set(found) == {"Blue Book 14 (8 GB/512 GB)", "Grey Book Pro 16"}  # nothing that is not on the page
    assert found["Blue Book 14 (8 GB/512 GB)"]["price"] == 45990 and found["Grey Book Pro 16"]["details"] == ""  # 32 is not on the page
    assert "agent that does tasks in a web browser" in model.requests[1][0]["content"] and "ITEMS COLLECTED" in model.requests[-1][-1]["content"]
    assert "event" not in " ".join(e["title"] + e["summary"] for e in view["events"]).lower()


def test_notes_carry_facts_from_one_page_to_the_next(runner, window, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/solar"), call("take_note", text="Wind has 99 GW."), call("take_note", text="Solar: 140 GW in 2026."),
                          call("browser_navigate", url=f"{site}/wind"), call("take_note", text="Wind: 55 GW in 2026."), done("Solar has more: 140 GW against 55 GW."))
    run = go(tasks, site, "Compare solar and wind power")
    reply(tasks, run, "control")
    view = wait(tasks, run)
    assert view["completed"] and "numbers are not on the page: 99" in model.requests[3][-1]["content"]
    last = model.requests[-1][-1]["content"].split("YOUR NOTES:")[1]
    assert f"Solar: 140 GW in 2026. ({site}/solar)" in last and "Wind: 55 GW" in last and "Wind has 99" not in last.split("LAST RESULT")[0]


def test_event_tasks_and_their_follow_ups_stay_as_they_were(runner, window, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), done("Robot Night."), plan(), done("It costs ₹250."), plan(), done("Nothing."))
    for task, general in (("Find AI events", False), ("And what does it cost?", False), ("Find a laptop", True)):
        run = go(tasks, site, task)
        reply(tasks, run, "control")
        view = wait(tasks, run)
        assert view["general"] == general, task
    assert "events in India" in model.requests[0][0]["content"] and "Robot Night" not in model.requests[-1][-1]["content"].split("ITEMS COLLECTED")[-1].split("PREVIOUS")[0]


def test_what_is_about_events():
    for text, events in {"Find AI events in Chennai": True, "Book two seats": True, "Which concert is first?": True, "Find three laptops under ₹60,000": False,
                         "Trains from Chennai to Bengaluru on Friday": False, "Find data science internships": False}.items():
        assert found_events.about_events(text) == events, text
    assert found_events.about_events("book the first one", before=True) and not found_events.about_events("Find a laptop", before=True)


def test_a_price_must_stand_next_to_its_name_and_links_stay_short():
    page = "Blue Book costs 500 rupees. " + "x " * 600 + "Grey Book costs 900 rupees."
    links = [["Add to Compare Blue Book 4.4 stars", "https://shop.example/blue/p/itm1?pid=C1&" + "&".join(f"t{i}=abcdefgh" for i in range(40))]]
    blue = found_events.grounded_item({"name": "Blue Book", "price": 500}, page, links)
    assert blue["price"] == 500 and blue["url"] == "https://shop.example/blue/p/itm1?pid=C1"
    assert found_events.grounded_item({"name": "Blue Book", "price": 900}, page, links)["price"] is None
    shop = "Blue Book ₹45,990 Grey Book ₹72,500"  # the neighbour's price must not be taken
    grey = {"name": "Grey Book"}, shop, [], ["Blue Book", "Grey Book"]
    assert found_events.grounded_item({**grey[0], "price": 72500}, *grey[1:])["price"] == 72500 and found_events.grounded_item({**grey[0], "price": 45990}, *grey[1:])["price"] is None
    assert found_events.grounded_item({"name": "Blue Book", "price": 72500}, *grey[1:])["price"] is None
    assert found_events.skip_menus("Home\nCart\n" + "A long first sentence that says what this page is really about.") .startswith("A long")
    job = json.dumps({"@type": "JobPosting", "title": "Data Intern", "hiringOrganization": {"name": "Acme"}, "validThrough": "2027-01-31T00:00"})
    assert found_events.from_structured_data([job], "https://jobs.example", True)[0]["details"] == "Acme, apply by 2027-01-31"
    assert found_events.from_structured_data([job], "https://jobs.example") == []


def test_only_in_a_window_and_never_on_a_public_server(monkeypatch):
    assert any_task() and TestClient(main.app).get("/api/health").json()["agent_mode"]["any_task"]
    monkeypatch.setenv("BROWSER_ALLOWED_SITES", "allevents.in")
    assert not any_task()
    monkeypatch.delenv("BROWSER_ALLOWED_SITES"), monkeypatch.setenv("PUBLIC_URL", "https://x.example")
    assert not any_task()
