"""The agent in a visible window: permission first, no questions on the way, and the user takes over at the payment page."""

import time
import pytest

from app.agent import task_runs
from app.browser import safety
from app.browser.session import BrowserSession, window_mode
from app.core import checkout
from tests.site import Handler
from tests.test_agent import call, demo_day  # noqa: F401 (demo_day is a fixture)
from tests.test_task_agent import done, go, live_app, no_mcp, on, plan, runner, site, wait  # noqa: F401 (fixtures)


@pytest.fixture
def window(monkeypatch):
    """A window without a screen. Everything else is as on a computer. Returns the sessions that were opened."""
    made = []

    class Session(BrowserSession):
        def __init__(self, own_url="", allowed_sites=None):
            super().__init__(own_url, allowed_sites, window=True)
            made.append(self)

        def _open_window(self):
            return self._playwright.chromium.launch(headless=True, proxy={"server": f"http://127.0.0.1:{self._proxy.port}", "bypass": "<-loopback>"})

    monkeypatch.setattr(task_runs, "BrowserSession", Session)
    return made


def reply(tasks, run, kind, yes=True):
    view = wait(tasks, run, "waiting_approval")
    assert view["approval"]["kind"] == kind, view["approval"]
    if yes is not None:
        tasks.answer(run, view["approval"]["id"], yes)
    return view


def as_user(session, act):
    return session._run(lambda: act(session._page))


def test_nothing_opens_without_permission(runner, window, site):
    tasks, model = runner(plan(), done())
    run = go(tasks, site)
    reply(tasks, run, "control", False)
    view = wait(tasks, run)
    assert view["status"] == "stopped" and "nothing was opened" in view["message"] and not window[0].is_open and not model.requests


def test_the_agent_goes_to_the_payment_page_and_the_user_pays(runner, window, live_app):
    tasks, model = runner(plan(), call("browser_navigate", url="/seats?event_id=2&schedule_id=3"), on("MUM-LAWN-B-07"), on("Continue to payment"))
    run = go(tasks, live_app, "Book a lawn seat")
    reply(tasks, run, "control")
    view = reply(tasks, run, "payment", None)
    asked, pictures = len(model.requests), view["picture"]
    assert "/payment?order=" in view["approval"]["url"] and view["window"] and checkout.taken_seats(3) == {"MUM-LAWN-B-07"}
    as_user(window[0], lambda page: (page.click("#payBtn"), page.wait_for_selector("text=You’re all set.")))
    reply(tasks, run, "payment")
    view = wait(tasks, run)
    assert view["completed"] and "Clicking “Continue to payment”" in view["answer"] and "I did not look at the payment" in view["answer"]
    assert len(model.requests) == asked and view["picture"] == pictures  # nothing was read or recorded after the handover


def test_forms_work_for_the_user_but_not_for_the_agent(runner, window, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"))
    run = go(tasks, site, "Book it")
    reply(tasks, run, "control")
    reply(tasks, run, "payment", None)
    assert not Handler.booked
    as_user(window[0], lambda page: (page.click("text=Book now"), page.wait_for_load_state()))
    assert Handler.booked
    reply(tasks, run, "payment", False)
    view = wait(tasks, run)
    assert not view["completed"] and "I did not pay anything" in view["answer"]


def test_closing_the_window(runner, window, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/event"))
    run = go(tasks, site, "Book it")
    reply(tasks, run, "control")
    reply(tasks, run, "payment", None)
    as_user(window[0], lambda page: page.close())
    assert wait(tasks, run)["completed"]  # closing it after the handover means being finished

    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/list"),
                      lambda _: (as_user(window[1], lambda page: page.close()), call("browser_navigate", url=f"{site}/plain"))[1], done())
    run = go(tasks, site)
    reply(tasks, run, "control")
    view = wait(tasks, run)
    assert view["status"] == "stopped" and "closed the window" in view["message"]


def test_the_user_signs_in(runner, window, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/account"), on("Sign in"), done())
    run = go(tasks, site)
    reply(tasks, run, "control")
    view = reply(tasks, run, "yourself", None)
    assert view["approval"]["title"] == "Sign in on the website"
    as_user(window[0], lambda page: page.click("text=Sign in"))
    reply(tasks, run, "yourself")
    assert wait(tasks, run)["completed"] and "Welcome back" in model.requests[-1][-1]["content"]


def give_next(session, text, new=False):
    if new:
        as_user(session, lambda page: [page.keyboard.press(key) for key in ("Shift+Tab", "Shift+Tab", "Enter")])  # past "Last answer" to "New task"
    as_user(session, lambda page: (page.keyboard.type(text), page.keyboard.press("Enter")))


def bar(session, script="chartbotBar.text()"):
    return session._run(lambda: session._in_bar(session._page, script)) or ""


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "did not happen in time"
        time.sleep(0.1)


def test_the_next_task_is_given_in_the_same_window(runner, window, site):
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/plain"), done("The tickets are sold at the door."), plan(), done("It is still open."))
    run = go(tasks, site, "Buy a ticket")
    reply(tasks, run, "control")
    view = wait(tasks, run)
    assert view["completed"] and view["window_open"] and window[0].is_open
    assert "sold at the door" in bar(window[0])
    give_next(window[0], "What does this event page say?")
    until(lambda: tasks.view(run)["next_run"])
    after = tasks.get(tasks.view(run)["next_run"])
    view = wait(tasks, after)  # without asking for control again
    assert view["completed"] and view["task"] == "What does this event page say?" and view["follow_up"] and len(window) == 1 and not tasks.view(run)["window_open"]
    assert f"{site}/plain" in model.requests[-1][-1]["content"] and "sold at the door" in model.requests[-2][-1]["content"]  # same page, and it remembers
    until(lambda: "still open" in bar(window[0]))
    as_user(window[0], lambda _: [p.close() for p in list(window[0]._context.pages)])
    until(lambda: not tasks.view(after)["window_open"] and not window[0].is_open)


def test_a_new_task_leaves_the_last_one_behind(runner, window, site, monkeypatch):
    monkeypatch.setenv("AGENT_WINDOW", "on")
    for name in ("PUBLIC_URL", "RENDER_EXTERNAL_URL", "BROWSER_ALLOWED_SITES"):
        monkeypatch.delenv(name, raising=False)
    tasks, model = runner(plan(), call("browser_navigate", url=f"{site}/plain"), done("The tickets are sold at the door."), done("x"), done("It is at the door."), plan(), done("Nothing."))
    run = go(tasks, site, "Find a laptop")
    reply(tasks, run, "control")
    wait(tasks, run)
    give_next(window[0], "Which event is cheaper?")
    until(lambda: tasks.view(run)["next_run"])
    about = tasks.get(tasks.view(run)["next_run"])
    view = wait(tasks, about)
    assert view["general"] and view["follow_up"] and any(e["title"] == "You asked about the last result" for e in view["events"])  # the same kind of task, though "event" is said
    assert "ASKING ABOUT THE RESULT BELOW" in model.requests[-1][-1]["content"]
    until(lambda: "Last answer" in bar(window[0]))
    asked = len(model.requests)
    give_next(window[0], "Find a phone", new=True)
    until(lambda: tasks.view(about)["next_run"])
    view = wait(tasks, tasks.get(tasks.view(about)["next_run"]))
    sent = " ".join(m["content"] or "" for r in model.requests[asked:] for m in r)
    assert not view["follow_up"] and "sold at the door" not in sent and "/plain" not in sent and "Find a laptop" not in sent


def test_the_waiting_window_makes_way_and_explains_limits(runner, window, site, monkeypatch):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/plain"), done("One."), plan(), done("Two."))
    run = go(tasks, site)
    reply(tasks, run, "control")
    wait(tasks, run)
    monkeypatch.setattr(task_runs, "TASKS_PER_HOUR", 1)
    give_next(window[0], "Find another event")
    until(lambda: "hourly task limit" in bar(window[0]))
    monkeypatch.setattr(task_runs, "TASKS_PER_HOUR", 30)
    second = go(tasks, site, "Find a third event")  # from Chartbot's page
    until(lambda: not window[0].is_open)
    reply(tasks, second, "control")
    assert wait(tasks, second)["completed"] and len(window) == 2


def test_a_website_cannot_use_the_bar_but_the_user_can_anywhere(window, site):
    session = task_runs.BrowserSession(site)
    try:
        session.navigate(f"{site}/plain")
        session.offer_next("Done", "<img src=x onerror=alert(1)> **Bold** [site](https://a.example/) [bad](javascript:alert(1))", "Find a bag")
        assert as_user(session, lambda page: page.locator("[data-agent-pointer]").count()) == 0
        assert "<img src=x onerror=alert(1)> Bold site [bad](javascript:alert(1))" in bar(session)
        forged = as_user(session, lambda page: page.evaluate("""() => {
            const host = document.querySelector("[data-chartbot-bar]"); document.execCommand("insertText", false, "Buy something");
            for (const target of [host, document.activeElement]) target.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", bubbles: true, composed: true}));
            return [host.shadowRoot, typeof chartbotBar]; }"""))
        assert forged == [None, "undefined"] and session.next_task() is None
        as_user(session, lambda page: page.goto(f"{site}/list"))  # the user moves on, and the bar follows
        session.next_task()
        assert "Done" in bar(session)
        as_user(session, lambda page: page.evaluate("document.querySelector('[data-chartbot-bar]').remove()"))
        session.next_task()
        assert bar(session, "chartbotBar.here()") is True
        session.carry_on(None)
        assert as_user(session, lambda page: page.locator("[data-chartbot-bar]").count()) == 0
    finally:
        session.close()



def test_the_pointer_does_not_change_what_the_agent_reads(window, site):
    session = task_runs.BrowserSession(site)
    try:
        session.navigate(f"{site}/plain")
        page = session.observe()
        assert "agent" not in page["text"].lower() and as_user(session, lambda p: p.locator("[data-agent-pointer]").count()) == 1
    finally:
        session.close()


def test_typing_letter_by_letter(window, site):
    session = task_runs.BrowserSession(site)
    try:
        session.navigate(site)
        box = next(e for e in session.observe()["elements"] if e["search"] and e["role"] in ("textbox", "searchbox"))
        session.type(box["ref"], "robots", submit=True)
        assert "/search" in session.observe()["url"] and "robots" in session.observe()["url"]
        session.scroll()
    finally:
        session.close()


def test_what_counts_as_payment():
    button = {"role": "button", "submits": False}
    for name, pays in {"Pay ₹4,998 (demo)": True, "Pay now": True, "Place order": True, "Complete purchase": True, "Payment options": False, "PayPal": False,
                       "Continue to payment": False, "Paytm Insider": False}.items():
        assert safety.at_payment({"elements": [{**button, "name": name}]}) == pays, name
    assert safety.at_payment({"elements": [{"role": "textbox", "name": "Card number"}]}) and not safety.at_payment({"elements": [{"role": "link", "name": "Pay it forward gala"}]})
    for name, free in {"Book now": True, "Get tickets": True, "Continue to payment": True, "Checkout": True, "Add to cart": True, "Send message": False,
                       "Confirm booking": False, "Register": False, "Pay now": False, "Subscribe": False}.items():
        assert safety.leads_to_payment({**button, "name": name}) == free, name
    assert not safety.leads_to_payment({"role": "button", "submits": True, "name": "Book now"})


def test_a_public_server_never_opens_a_window(monkeypatch):
    monkeypatch.setenv("AGENT_WINDOW", "on")
    monkeypatch.delenv("PUBLIC_URL", raising=False), monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert window_mode()
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://x.example")
    assert not window_mode()
