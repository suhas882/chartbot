import json
import json
import sqlite3
import threading
import time
from uuid import uuid4

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import main
from app.agent import found_events, task_graph, task_runs
from app.agent.task_runs import RunProblem, TaskRunner
from app.core import checkout, event_db
from app.core.cloud_llm import ModelUnavailable
from tests.site import Handler, start_site
from tests.test_agent import ScriptedModel, call, demo_day, say  # noqa: F401 (demo_day is a fixture)

# The model's choices are scripted so that these tests repeat exactly. The graph, browser, pages, tools and MCP calls are real.


@pytest.fixture(scope="module")
def site():
    server, url = start_site()
    yield url
    server.shutdown()


@pytest.fixture(scope="module")
def live_app():
    """The real app on a real port, for tasks on Chartbot's own pages and its MCP server."""
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join(10)


@pytest.fixture(autouse=True)
def no_mcp(monkeypatch, request):
    if "live_app" not in request.fixturenames:
        monkeypatch.setattr(task_runs, "discover", lambda url: [])
    monkeypatch.setattr("app.agent.task_tools.today_in_india", lambda: "2027-01-10")
    Handler.booked.clear()


class Model(ScriptedModel):
    """Replies may be functions of the briefing, so they can name elements by what is on the page."""

    def chat(self, messages, tools, timeout):
        self.offered = [t["function"]["name"] for t in tools]
        reply = super().chat(messages, tools, timeout)
        return reply(messages[-1]["content"]) if callable(reply) else reply


def on(label, name="browser_click", **args):
    """Act on the element with this name, as the model would after reading the page."""
    def reply(briefing):
        line = next(l for l in briefing.splitlines() if l.startswith("[") and f"“{label}" in l)
        return call(name, ref=int(line[1:line.index("]")]), **args)
    return reply


def plan(*steps):
    return call("make_plan", steps=list(steps or ["Look", "Answer"]))


def done(text="All done.", **more):
    return call("finish_task", answer=text, **more)


@pytest.fixture
def runner(tmp_path):
    made = []

    def make(*replies):
        model = Model(*replies)
        made.append(TaskRunner([model], tmp_path / f"runs{len(made)}.db"))
        return made[-1], model
    yield make
    for r in made:
        for run in r._runs.values():
            r.stop(run)
            wait(r, run)


def wait(runner, run, *statuses, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if run.status in statuses or not statuses and run.status not in task_runs.ACTIVE:
            return runner.view(run)
        if statuses and run.status not in task_runs.ACTIVE:
            break
        time.sleep(0.05)
    raise AssertionError(f"still {run.status}: {run.events[-3:]}")


def go(runner, url, task="Find AI events", conversation="c"):
    return runner.start(task, conversation, url)


def test_a_zero_price_only_counts_when_the_site_says_free():
    event = {"@type": "Event", "name": "AI Meet", "startDate": "2027-02-01", "url": "https://x.example/1", "offers": {"price": "0.00", "priceCurrency": "INR"}}
    assert found_events.from_structured_data([json.dumps(event)], "https://x.example")[0]["price"] is None
    assert found_events.from_structured_data([json.dumps({**event, "isAccessibleForFree": True})], "https://x.example")[0]["price"] == 0


def test_a_busy_first_page_does_not_crowd_out_later_ones():
    def page(source, count, day):
        return [{"name": f"{source} {i}", "date": f"2027-02-{day + i % 5:02}", "city": "", "venue": "", "price": None, "currency": "INR", "url": "", "source": source} for i in range(count)]
    events = found_events.merge(found_events.merge([], page("home", 60, 10)), page("tech", 6, 3))
    shown = found_events.spread(events, 16)
    assert len(events) == 46 and sum(e["source"] == "tech" for e in shown) == 6 and len(shown) == 16 and shown[0]["source"] == "tech"
    assert len({e["id"] for e in events}) == 46
    again = found_events.merge(found_events.merge([], page("home", 60, 10), "https://x.example"), page("home", 60, 10), "https://x.example")
    assert len(again) == 40  # reading the same page twice adds nothing
    first = found_events.compare(events, 1, None, "2027-02-04")["earliest_on_each_website"]
    assert list(first) == ["tech", "home"] and first["tech"]["date"] == "2027-02-04"


def test_the_budget_in_a_task():
    for text, amount in {"options within ₹5,000, and plan": 5000, "under Rs. 2000 please": 2000, "a budget of 3k": 3000, "within 5 km": None,
                         "find AI events": None, "in under 3 days": None}.items():
        assert found_events.budget_in(text) == amount, text


def test_which_tasks_ask_for_the_earliest_event():
    for text, asked in {"tell me which one starts first": True, "the next concert in Goa": True, "soonest AI event": True, "which is earliest?": True,
                        "first open AllEvents and list events": False, "find AI events within ₹500": False}.items():
        assert found_events.wants_earliest(text) == asked, text


def test_a_later_event_is_not_called_the_first(runner, site):
    task = "Which event starts first?"
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), done("AI Builders Day starts first."), done("Robot Night starts first."))
    view = wait(tasks, go(tasks, site, task))
    assert view["answer"] == f"Robot Night starts first.\n\n- [Robot Night]({site}/robots)" and view["completed"] and not view["warnings"]
    asked = model.requests[2][-1]["content"].split("EARLIEST UPCOMING")[1]
    assert asked.index("Robot Night") < asked.index("AI Builders Day") and "Old Fair" not in asked.split("LAST RESULT")[0]


def test_an_answer_kept_after_a_second_look_says_what_was_earlier(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"), *[done("AI Builders Day starts first.")] * 3)
    view = wait(tasks, go(tasks, site, "Which AI event starts first?"))
    assert view["completed"] and "Robot Night (2027-02-02)" in view["warnings"][0]


def test_a_link_mistake_does_not_use_up_the_look_for_earlier_events(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), done("Robot Night is first: https://made.up/robots"),
                          done("AI Builders Day starts first."), done("Robot Night starts first."))
    view = wait(tasks, go(tasks, site, "Which event starts first?"))
    assert view["answer"] == f"Robot Night starts first.\n\n- [Robot Night]({site}/robots)" and view["completed"] and not view["warnings"]
    assert "Your answer was:\nRobot Night is first" in model.requests[3][-1]["content"]


def test_chartbot_means_this_site_and_not_another_company(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url="https://chartbot.com/seats?event=Neon%20Nights"), call("browser_navigate", url=f"{site}/plain"), done("Opened."))
    view = wait(tasks, go(tasks, site, "On Chartbot's own site, open the seat page for Neon Nights"))
    assert f"Chartbot's own website is {site}" in model.requests[1][0]["content"]
    assert "belongs to another company" in json.dumps(view["events"]) and view["page_url"] == f"{site}/plain"


def test_tool_names_stay_out_of_the_answer():
    for text, tidy in (("All information was retrieved from Chartbot’s demo catalogue via the `mcp_get_ticket_options` tool.", "All information was retrieved from Chartbot’s demo catalogue."),
                       ("Using mcp_search_events: 8 seats.", "8 seats."), ("mcp_get_best_seats says 8 seats are free.", "Chartbot’s demo catalogue says 8 seats are free.")):
        assert task_graph._tidy(text, []) == tidy


def test_the_answer_is_tidy():
    base = {"date": "2026-12-30", "price": None, "source": "allevents.in"}
    events = [{**base, "id": "E5", "name": "Crack with Us- MIND YOUR BUSINESS", "url": "https://allevents.in/b/crack/37000310"},
              {**base, "id": "E52", "name": "Robot Night", "url": "https://allevents.in/b/robot/47000310"}]
    text = task_graph._tidy("First is **E5: Crack with Us – MIND YOUR BUSINESS** on 2026‑12‑30, then *Robot Night* (E52): https://allevents.in/b/robot/47000310.", events)
    assert text == ("First is **Crack with Us – MIND YOUR BUSINESS** on 2026-12-30, then Robot Night: [Open on allevents.in](https://allevents.in/b/robot/47000310)."
                    "\n\n- [Crack with Us- MIND YOUR BUSINESS](https://allevents.in/b/crack/37000310)")
    assert task_graph._tidy("Seat E5 is free.", events) == "Seat E5 is free." and found_events.named_in(events, "Robot Nights") == []
    for words, aloud in {"It is on 6 January - wait, there is an earlier one.": True, "Wait, no.": True, "Hmm, maybe": True, "Join the wait list.": False,
                         "You may have to wait, as it is busy.": False, "Tickets: let me know": False}.items():
        assert bool(task_graph.RAMBLING.search(words)) == aloud, words


def test_an_answer_that_thinks_aloud_is_written_again(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"), done("AI Builders Day - wait, Robot Night."), done("Robot Night fits."))
    view = wait(tasks, go(tasks, site))
    assert view["answer"].startswith("Robot Night fits.") and f"[Robot Night]({site}/robots)" in view["answer"] and view["completed"]
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"), *[done("Old - wait, new.")] * 4)
    view = wait(tasks, go(tasks, site))
    assert view["completed"] and not view["warnings"]


def test_a_miscopied_event_link_is_put_right():
    real = "https://allevents.in/bengaluru/crack-with-us/3700031075930019"
    assert task_graph._mend_links("See [it](https://allevents.in/bangalore/crack/3700031075930019).", [real]) == f"See [it]({real})."
    assert task_graph._mend_links("https://made.up/crack", [real]) == "https://made.up/crack"


def test_an_event_over_the_budget_is_not_recommended(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), done("Best within your budget: AI Builders Day."), done("Nothing fits."))
    view = wait(tasks, go(tasks, site, "Find AI events within ₹500"))
    assert view["answer"] == "Nothing fits." and "OVER BUDGET" in model.requests[2][-1]["content"]


def test_unknown_prices_are_pointed_out_when_there_is_a_budget(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"), done("Within your budget: Robot Night."))
    view = wait(tasks, go(tasks, site, "Find AI events within ₹900"))
    assert "No price is published for Robot Night" in view["warnings"][0]


# ---- Planning, tools and routes ----

def test_a_whole_task_from_plan_to_checked_answer(runner, site):
    tasks, model = runner(
        plan("Open the list", "Collect events", "Compare", "Answer"),
        call("browser_navigate", url=f"{site}/list", step=1), call("extract_event_details", step=2),
        call("compare_events", budget=5000, people=2, step=3), call("calculate_budget", event_ids=["E1"], people=2, budget=5000, step=3),
        done(f"**AI Builders Day**, 2027-03-14: ₹799 each, ₹1,598 for two. [Open]({site}/list)", step=4))
    run = go(tasks, site)
    view = wait(tasks, run)
    assert view["status"] == "completed" and view["completed"] and not view["warnings"] and "₹1,598" in view["answer"]
    assert view["current"] == 5 and view["summary"]["worked"] == view["summary"]["actions"] == 4 and view["summary"]["events_found"] == 3
    titles = [e["title"] for e in view["events"]]
    for expected in ("Understanding task", "Creating execution plan", "Plan ready", "Extracting event information", "Comparing prices and dates",
                     "Verified", "Verifying the final answer", "Task completed"):
        assert expected in titles
    assert run.picture()[:2] == b"\xff\xd8" and view["page_url"] == f"{site}/list"
    ranked = json.loads(tasks.graph.get_state(task_runs._config(run.id)).values["outcome"]["result"])
    assert ranked["total"] == 1598 and ranked["left_over"] == 3402


def test_the_graph_visits_every_stage_and_loops(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=site), done())
    run = go(tasks, site)
    wait(tasks, run)
    history = list(tasks.graph.get_state_history(task_runs._config(run.id)))[::-1]
    visited = [node for state in history for node in state.next if node != "__start__"]
    assert visited == ["planner", "observe", "handover", "reason", "approve", "act", "verify", "planner", "observe", "handover", "reason", "review"]


def test_tools_are_offered_only_when_they_can_work(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), call("extract_event_details"), done())
    seen = []
    original = model.chat
    model.chat = lambda *a, **k: (original(*a, **k), seen.append(model.offered))[0]
    wait(tasks, go(tasks, site))
    assert seen[0] == ["make_plan"] and "browser_click" not in seen[1] and "browser_navigate" in seen[1]
    assert "compare_events" not in seen[1] and "browser_click" in seen[2] and "compare_events" in seen[2]  # the page listed events


def test_an_action_without_effect_is_noticed(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=site), on("Does nothing"), on("Show more"), done())
    view = wait(tasks, go(tasks, site))
    results = [e for e in view["events"] if e["kind"] == "result"]
    assert [e["ok"] for e in results] == [True, False, True] and "Nothing changed" in results[1]["detail"]
    assert "FAILED: Clicking “Does nothing”" in model.requests[-1][-1]["content"]


def test_repeated_failures_lead_to_a_new_plan(runner, site):
    missing = [call("browser_navigate", url=f"{site}/missing{n}") for n in range(3)]
    tasks, model = runner(plan("First idea"), *missing, plan("Second idea"), call("browser_navigate", url=site), done())
    run = go(tasks, site)
    view = wait(tasks, run)
    assert view["plan"] == ["Second idea"] and view["status"] == "completed"
    assert "not working" in model.requests[4][-1]["content"] and "error 404" in model.requests[4][-1]["content"]


def test_a_task_that_never_works_ends_honestly(runner, site):
    tasks, model = runner(plan(), lambda briefing: plan() if "not working" in briefing else
                          done("Nothing was found.", completed=False) if "No more steps" in briefing else call("browser_scroll"))
    view = wait(tasks, go(tasks, site))
    assert view["status"] == "completed" and not view["completed"] and len(model.requests) <= task_graph.MAX_STEPS + 4


def test_the_step_limit_ends_an_endless_task(runner, site, monkeypatch):
    monkeypatch.setattr(task_graph, "MAX_STEPS", 4)
    tasks, model = runner(plan(), call("browser_navigate", url=site), on("Show more"), lambda b: done("Partly.", completed=False) if "No more steps" in b else call("browser_scroll"))
    view = wait(tasks, go(tasks, site))
    assert view["answer"] == "Partly." and not view["completed"] and view["summary"]["actions"] == 4


def test_bad_tool_calls_come_back_as_results(runner, site):
    tasks, model = runner(plan(), call("browser_fly"), call("browser_navigate"), call("compare_events", people=0), done())
    view = wait(tasks, go(tasks, site))
    assert view["status"] == "completed" and [e["ok"] for e in view["events"] if e["kind"] == "result"] == [False] * 3


def test_reopening_the_same_page_is_pointed_out(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"), call("browser_navigate", url=f"{site}/list"), done())
    view = wait(tasks, go(tasks, site))
    assert "already open" in [e for e in view["events"] if e["kind"] == "result"][1]["detail"]


def test_a_tool_that_keeps_failing_is_withheld(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=site), call("verify_action", expected="Nope"), call("verify_action", expected="Nada"), done())
    wait(tasks, go(tasks, site))
    assert "verify_action" not in model.offered and "browser_navigate" in model.offered


def test_an_empty_reply_and_giving_up_early_are_not_accepted(runner, site):
    tasks, model = runner(plan(), say(""), done("I could not do it.", completed=False), call("browser_navigate", url=site), done("Found it."))
    assert wait(tasks, go(tasks, site))["answer"] == "Found it."
    assert "not a valid tool call" in model.requests[2][-1]["content"] and "steps left" in model.requests[3][-1]["content"]


def test_a_tool_call_written_as_text_is_run_and_never_shown_as_the_answer(runner, site):
    tasks, _ = runner(plan(), say('<tool_call>\n{"name": browser_navigate, "arguments": {"url": "%s"}}\n</tool_call>' % site), done("Found it."))
    view = wait(tasks, go(tasks, site))
    assert view["answer"] == "Found it." and any(e["title"] == "Verified" for e in view["events"])
    broken = say('{"name": "browser_navigate", "arguments": {"url": ')
    tasks, _ = runner(plan(), call("browser_navigate", url=site), *[broken] * 6)
    view = wait(tasks, go(tasks, site))
    assert not view["completed"] and "arguments" not in view["answer"] and "couldn’t finish" in view["answer"]


def test_going_in_circles_after_comparing_ends_in_an_answer(runner, site):
    read = call("browser_read_page")
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), call("compare_events"), read, read, read, say(""), say("AI Builders Day fits."))
    view = wait(tasks, go(tasks, site))
    assert view["answer"] == "AI Builders Day fits.\n\n- [AI Builders Day](https://city.test/event)" and model.offered == []  # a plain text answer is enough at the end


def test_the_model_is_told_what_a_click_selected_or_undid(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/pick"), on("Seat A1"), on("Seat A1"), done())
    wait(tasks, go(tasks, site))
    first, second = model.requests[3][-1]["content"], model.requests[4][-1]["content"]
    assert "Selected now: Seat A1" in first and "is now selected" in first
    assert "NO LONGER selected" in second and "Selected now" not in second


def test_links_from_the_task_and_own_pages_are_known(runner, live_app):
    answer = "I opened `/seats?event_id=2&schedule_id=3` and **/seats?event_id=2&schedule_id=4**."
    tasks, _ = runner(plan(), call("browser_navigate", url="/seats?event_id=2&schedule_id=3"), done(answer))
    view = wait(tasks, go(tasks, live_app, "Open /seats?event_id=2&schedule_id=4 too"))
    assert view["answer"] == answer and not view["warnings"]


def test_the_user_can_see_what_the_agent_does(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/pick", why="It lists the seats."), on("Seat A1"), call("browser_navigate", url=f"{site}/list"), done())
    run = go(tasks, site)
    view = wait(tasks, run)
    captions = [f["caption"] for f in view["frames"]]
    marked = next(f for f in view["frames"] if f["box"])
    assert marked["caption"] == "Clicking “Seat A1”" and all(0 <= n <= 1 for n in marked["box"]) and marked["box"][2] > 0
    assert captions.index(marked["caption"]) < captions.index("After clicking “Seat A1”") < captions.index("Found 3 events on this page")
    assert run.picture(marked["n"]) != run.picture() and run.picture(999) is None and len(view["found"]) == 3
    assert next(e for e in view["events"] if e["kind"] == "tool")["detail"] == "It lists the seats."
    assert [e["summary"] for e in view["events"] if e["kind"] == "result"][:2] == ["Opened “Pick”.", "“Seat A1” is now selected."]


def test_websites_with_a_human_check_are_left(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/captcha"), done("Blocked there."))
    view = wait(tasks, go(tasks, site))
    assert "does not bypass" in next(e for e in view["events"] if e["kind"] == "result")["detail"]


def test_missing_prices_are_found_on_the_events_own_pages(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"), call("extract_event_details"), call("extract_event_details", event_ids=["E1", "E3"]),
                      done("Robot Night: ₹250."))
    run = go(tasks, site)
    view = wait(tasks, run)
    assert view["completed"] and view["page_url"] == f"{site}/robots"
    assert tasks.graph.get_state(task_runs._config(run.id)).values["events"][2]["price"] == 250


def test_events_read_by_the_model_must_be_on_the_page(runner, site):
    rows = [{"name": "Garden Concert", "date": "2027-04-09", "price": 450}, {"name": "Invented Gala", "price": 99}, {"name": "Garden Concert", "price": 1}]
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/plain"), call("extract_event_details"), call("save_events", events=rows), done())
    run = go(tasks, site)
    wait(tasks, run)
    events = tasks.graph.get_state(task_runs._config(run.id)).values["events"]
    assert [(e["name"], e["date"], e["price"]) for e in events] == [("Garden Concert", "2027-04-09", 450.0)]


# ---- The final answer ----

def test_invented_prices_links_and_bookings_are_sent_back(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"),
                          done("I've booked it for ₹4,321: https://made-up.example/x"), done("AI Builders Day costs ₹799."))
    view = wait(tasks, go(tasks, site))
    assert view["answer"] == "AI Builders Day costs ₹799.\n\n- [AI Builders Day](https://city.test/event)" and view["completed"]
    sent_back = model.requests[-1][-1]["content"]
    assert "₹4,321" in sent_back and "made-up.example" in sent_back and "no approved action did that" in sent_back


def test_an_answer_that_stays_wrong_is_marked(runner, site):
    tasks, _ = runner(plan(), done("Only Rs. 4,321 at [this site](https://made-up.example/x)"))
    view = wait(tasks, go(tasks, site))
    assert not view["completed"] and "₹4,321" in view["warnings"][0] and "made-up" not in view["answer"]


# ---- Approval ----

def test_booking_waits_for_the_user_and_runs_once_approved(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"), on("Book now"), done("Your booking is confirmed."))
    run = go(tasks, site, "Book AI Builders Day")
    view = wait(tasks, run, "waiting_approval")
    assert "Book now" in view["approval"]["title"] and view["approval"]["url"] == f"{site}/event" and Handler.booked == []
    with pytest.raises(RunProblem):
        tasks.answer(run, "wrong-id", True)
    tasks.answer(run, view["approval"]["id"], True)
    view = wait(tasks, run)
    assert Handler.booked == ["tickets=1"] and view["completed"] and len(view["summary"]["approved"]) == 1


def test_a_rejected_action_is_not_done_or_asked_again(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/event"), on("Book now"), on("Book now"), done("Not taken further."))
    run = go(tasks, site)
    tasks.answer(run, wait(tasks, run, "waiting_approval")["approval"]["id"], False)
    view = wait(tasks, run)
    assert view["status"] == "completed" and Handler.booked == [] and len(view["summary"]["rejected"]) == 1
    assert "rejected this" in model.requests[-1][-1]["content"]


def test_sensitive_fields_and_sign_in_are_refused(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"), on("Card number", "browser_type", text="4111111111111111"), on("Log in"), done())
    view = wait(tasks, go(tasks, site))
    results = [e for e in view["events"] if e["kind"] == "result"]
    assert "never typed" in results[1]["detail"] and "does not sign in" in results[2]["detail"]


def test_the_model_can_ask_for_approval_itself(runner, site):
    tasks, _ = runner(plan(), call("request_human_approval", action="Use the cheaper event", details="₹799"), done())
    run = go(tasks, site)
    view = wait(tasks, run, "waiting_approval")
    assert view["approval"]["title"] == "Use the cheaper event"
    tasks.answer(run, view["approval"]["id"], True)
    assert wait(tasks, run)["status"] == "completed"


# ---- Stopping, limits, memory and recovery ----

def test_stop_while_waiting_for_approval(runner, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"), on("Book now"), done())
    run = go(tasks, site)
    wait(tasks, run, "waiting_approval")
    with pytest.raises(RunProblem, match="already working"):
        go(tasks, site)
    tasks.stop(run)
    assert wait(tasks, run)["status"] == "stopped" and Handler.booked == []


def test_a_model_at_its_limit_is_waited_for(runner, site):
    tasks, model = runner(plan(), ModelUnavailable("HTTP 429", "is at its usage limit", retry_after=3), done())
    view = wait(tasks, go(tasks, site))
    assert view["completed"] and any(e["title"].startswith("Waiting") and "usage limit" in e["detail"] for e in view["events"])


def test_a_long_limit_ends_the_task_with_an_explanation(runner, site):
    tasks, model = runner(plan(), ModelUnavailable("HTTP 429", "has used up its allowance for today", retry_after=1300), done())
    run = go(tasks, site)
    view = wait(tasks, run)
    assert view["status"] == "interrupted" and "allowance for today" in view["message"] and "22 minutes" in view["message"]
    assert not any(e["title"].startswith("Waiting") for e in view["events"])
    tasks.resume(run, site)
    assert wait(tasks, run)["completed"]


def test_a_task_carries_on_after_a_restart(runner, site, tmp_path, monkeypatch):
    monkeypatch.setattr(task_runs, "APPROVAL_SECONDS", 0.2)
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"), on("Book now"), done())
    run = go(tasks, site, "Book it")
    assert wait(tasks, run)["status"] == "interrupted"
    monkeypatch.setattr(task_runs, "APPROVAL_SECONDS", 60)
    after = TaskRunner([Model(done("Your booking is confirmed."))], tmp_path / "runs0.db")  # nothing left in memory
    again = after.get(run.id)
    assert again.status == "interrupted" and again.task == "Book it" and after.view(again)["plan"] == ["Look", "Answer"]
    after.resume(again, site)
    view = wait(after, again, "waiting_approval")
    after.answer(again, view["approval"]["id"], True)
    assert wait(after, again)["completed"] and Handler.booked == ["tickets=1"]


def test_the_next_task_remembers_the_last_one(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/list"), call("extract_event_details"), done("AI Builders Day fits."), plan(),
                          call("calculate_budget", event_ids=["E1"], budget=1000), done("₹799"))
    wait(tasks, go(tasks, site))
    assert wait(tasks, go(tasks, site, "And for one person?"))["completed"]
    assert "AI Builders Day fits." in model.requests[4][-1]["content"]
    wait(tasks, go(tasks, site, "Someone else", conversation="other"))
    assert "AI Builders Day fits." not in model.requests[-1][-1]["content"]


def test_saved_tasks_hold_no_personal_details_and_old_ones_go(runner, site, monkeypatch, tmp_path):
    monkeypatch.setattr(task_runs, "KEEP_RUNS", 1)
    tasks, _ = runner(plan(), done())
    first = go(tasks, site, "Write to asha@example.com about events")
    wait(tasks, first)
    assert "asha@example.com" not in tasks.view(first)["task"]
    second = go(tasks, site)
    wait(tasks, second)
    go(tasks, site)
    assert tasks.get(first.id) is None


def test_agent_mode_needs_a_model_and_can_be_switched_off(tmp_path, monkeypatch):
    assert "needs an AI model" in TaskRunner([], tmp_path / "a.db").available
    monkeypatch.setenv("AGENT_MODE", "off")
    assert "switched off" in TaskRunner([Model()], tmp_path / "b.db").available


# ---- Chartbot's own pages and MCP server ----

def test_mcp_tools_are_discovered_and_called(runner, live_app):
    tasks, model = runner(plan(), call("mcp_search_events", city="Mumbai"), call("mcp_search_events", city="Paris"), call("compare_events", people=2, budget=5000),
                          done("Neon Nights (demo catalogue): ₹4,998 for two."))
    run = go(tasks, live_app)
    view = wait(tasks, run)
    assert "Found 4 MCP tools" in [e["title"] for e in view["events"]] and view["completed"]
    results = [e for e in view["events"] if e["kind"] == "result"]
    assert [e["ok"] for e in results] == [True, False, True] and "Nothing in that city" in results[1]["detail"]
    assert tasks.graph.get_state(task_runs._config(run.id)).values["events"][0]["source"] == found_events.DEMO_SOURCE


def test_seats_and_demo_payment_on_the_real_pages(runner, live_app):
    tasks, _ = runner(plan(), call("browser_navigate", url="/seats?event_id=2&schedule_id=3"), on("MUM-LAWN-B-07"), on("MUM-LAWN-B-08"),
                      on("Continue to payment"), on("Pay ₹4,998"), done("Payment of ₹4,998 is confirmed."))
    run = go(tasks, live_app, "Book two lawn seats")
    for words in ("Continue to payment", "Pay ₹4,998"):
        view = wait(tasks, run, "waiting_approval")
        assert words in view["approval"]["title"]
        assert checkout.taken_seats(3) == (set() if "Continue" in words else {"MUM-LAWN-B-07", "MUM-LAWN-B-08"})
        tasks.answer(run, view["approval"]["id"], True)
    assert wait(tasks, run)["completed"] and checkout.taken_seats(3) == {"MUM-LAWN-B-07", "MUM-LAWN-B-08"}


# ---- API ----

def test_the_api(runner, site, monkeypatch):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"), on("Book now"), done())
    monkeypatch.setattr(main, "task_runner", tasks)
    monkeypatch.setattr(main, "_own_url", lambda request: site)
    client = TestClient(main.app)
    assert client.get("/agent").status_code == 200 and client.get("/api/health").json()["agent_mode"]["available"]
    assert client.get(f"/api/agent/runs/{uuid4()}").status_code == 404
    assert client.post("/api/agent/runs", json={"task": "x", "conversation_id": str(uuid4())}).status_code == 422
    path = "/api/agent/runs/" + client.post("/api/agent/runs", json={"task": "Book it", "conversation_id": str(uuid4())}).json()["run_id"]
    assert client.post("/api/agent/runs", json={"task": "Another", "conversation_id": str(uuid4())}).status_code == 409
    wait(tasks, next(iter(tasks._runs.values())), "waiting_approval")
    view = client.get(path).json()
    assert len(client.get(path, params={"after": 2}).json()["events"]) == len(view["events"]) - 2
    assert client.get(f"{path}/screenshot").headers["content-type"] == "image/jpeg"
    assert client.post(f"{path}/approval", json={"approval_id": "nope", "approve": True}).status_code == 409
    assert client.post(f"{path}/resume").status_code == 409
    assert client.post(f"{path}/approval", json={"approval_id": view["approval"]["id"], "approve": False}).json()["status"] == "REJECTED"
    wait(tasks, next(iter(tasks._runs.values())))
    assert client.post(f"{path}/stop").status_code == 200 and client.get(path).json()["status"] == "completed"


def test_own_address_never_comes_from_the_host_header(monkeypatch):
    class Fake:
        scope, headers = {"server": ("10.0.0.5", 9000)}, {"host": "evil.example"}
    monkeypatch.delenv("PUBLIC_URL", raising=False), monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert main._own_url(Fake()) == "http://127.0.0.1:9000"
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://site.example/")
    assert main._own_url(Fake()) == "https://site.example"


# ---- Comparing events ----

def test_comparison_keeps_unknown_foreign_and_past_apart():
    base = {"city": "", "venue": "", "url": "", "source": "s", "currency": "INR"}
    events = found_events.merge([], [{**base, "name": n, "date": d, "price": p, "currency": c} for n, d, p, c in [
        ("Cheap", "2027-02-01", 100, "INR"), ("Dear", "2027-02-01", 900, "INR"), ("Past", "2020-01-01", 5, "INR"),
        ("Dollar", "2027-02-01", 5, "USD"), ("Unknown", "2027-02-01", None, "INR"), ("Free", "2027-03-01", 0, "INR")]])
    result = found_events.compare(events, 2, 1000, "2027-01-10")
    assert [(r["name"], r["within_budget"]) for r in result["ranked"]] == [("Free", True), ("Cheap", True), ("Dear", False)]
    assert result["ranked"][2]["over_by"] == 800 and result["past_events_left_out"] == 1
    assert [u["price"] for u in result["price_unknown"]] == ["5 USD", "not shown"]
    with pytest.raises(ValueError, match="No rupee price"):
        found_events.budget_for(found_events.pick(events, "E5"), 1, 100)
    with pytest.raises(ValueError, match="No collected event"):
        found_events.pick(events, "E9")


def test_a_second_page_fills_in_the_missing_price():
    first = {"name": "Robot Night", "date": "2027-02-02", "city": "", "venue": "", "price": None, "currency": "INR", "url": "u", "source": "s"}
    merged = found_events.merge(found_events.merge([], [first]), [{**first, "price": 300, "city": "Chennai"}])
    assert len(merged) == 1 and (merged[0]["price"], merged[0]["city"], merged[0]["id"]) == (300, "Chennai", "E1")


def test_the_agent_stays_in_the_city_the_user_named(runner, site):
    tasks, model = runner(plan(), call("browser_navigate", url="https://www.eventbrite.com/d/india--chennai/ai/"), done("Nothing found."))
    view = wait(tasks, go(tasks, site, "Find technology events in Bangalore"))
    rules = model.requests[1][0]["content"]
    assert "india--bengaluru/technology/" in rules and "allevents.in/bangalore/technology" in rules and "chennai" not in rules.lower()
    assert "lists events in Chennai" in json.dumps(view["events"])
    from app.agent.found_events import wrong_city
    for url, asked, other in (("https://allevents.in/chennai/technology", "events in Bengaluru", "chennai"), ("https://allevents.in/bangalore/all", "events in Bengaluru", ""),
                              ("https://allevents.in/chennai", "Chennai or Bengaluru?", ""), ("https://allevents.in/chennai", "Find AI events", ""),
                              ("https://allevents.in/chennai/some-event/80003710336824", "events in Bengaluru", ""), ("https://www.meetup.com/find/in--new-delhi/ai/", "AI in Delhi", ""),
                              ("https://www.meetup.com/find/in--pune/ai/", "AI in Delhi", "pune")):
        assert wrong_city(url, asked) == other, url
