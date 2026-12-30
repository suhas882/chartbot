"""The agent in a visible window: permission first, no questions on the way, and the user takes over at the payment page."""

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


def test_the_window_stays_open_when_a_booking_cannot_go_further(runner, window, site):
    tasks, _ = runner(plan(), call("browser_navigate", url=f"{site}/plain"), done("The tickets are sold at the door."))
    run = go(tasks, site, "Buy a ticket")
    reply(tasks, run, "control")
    assert "sold at the door" in reply(tasks, run, "finish")["approval"]["details"]
    assert wait(tasks, run)["answer"].startswith("The tickets are sold at the door.")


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
