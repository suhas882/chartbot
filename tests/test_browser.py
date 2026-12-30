import json
import socket

import pytest

from app.browser import proxy, session
from app.browser.safety import ALLOW, ASK, REFUSE, check_click, check_typing
from app.browser.session import BrowserError, BrowserSession
from tests.site import Handler, start_site


@pytest.fixture(scope="module")
def site():
    server, url = start_site()
    yield url
    server.shutdown()


@pytest.fixture(scope="module")
def shared(site):
    browser = BrowserSession(site)
    yield browser
    browser.close()


@pytest.fixture
def browser(shared, site):
    shared.navigate(site)
    return shared


def ref(page, name, role=None):
    return next(e["ref"] for e in page["elements"] if e["name"] == name and role in (None, e["role"]))


def test_reads_text_elements_and_takes_a_picture(browser):
    page = browser.observe()
    assert page["title"] == "City Events" and "Show more" in page["text"] and page["picture"][:2] == b"\xff\xd8"
    search = next(e for e in page["elements"] if e["name"] == "Search events")
    assert search["role"] == "searchbox" and search["search"] and not page["human_check"]


def test_clicks_types_searches_and_scrolls(browser, site):
    page = browser.observe()
    browser.click(ref(page, "Show more"))
    assert "Jazz Evening" in browser.observe()["text"]
    before = browser.observe()["scrolled"]
    browser.scroll()
    assert browser.observe()["scrolled"] > before
    browser.scroll(down=False)
    browser.type(ref(browser.observe(), "Search events"), "AI & data", submit=True)
    after = browser.observe()
    assert after["url"] == f"{site}/search?q=AI+%26+data" and "AI Builders Day" in after["text"]


def test_follows_links_between_pages(browser, site):
    browser.click(ref(browser.observe(), "All events"))
    assert browser.observe()["url"] == f"{site}/list"


def test_a_link_in_a_new_tab_is_followed_and_the_old_tab_closed(browser, site):
    for _ in range(3):
        browser.navigate(f"{site}/tabs")
        browser.click(ref(browser.observe(), "Open in a new tab"))
        assert browser.observe()["url"] == f"{site}/list"
        assert browser._run(lambda: len(browser._context.pages)) == 1


def test_a_box_that_cannot_be_typed_in_is_reported_at_once(browser, site):
    browser.navigate(f"{site}/locked")
    with pytest.raises(BrowserError, match="cannot be typed in"):
        browser.type(ref(browser.observe(), "Search all events"), "music")


def test_a_dropped_connection_is_tried_again(browser, site):
    assert browser.navigate(f"{site}/flaky")["title"] == "Back"


def test_a_stale_or_unknown_element_is_not_clicked(browser, site):
    page = browser.observe()
    with pytest.raises(BrowserError, match="no element"):
        browser.click(9999)
    browser._run(lambda: browser._page.evaluate("() => { [...document.querySelectorAll('button')].find(b => b.textContent === 'Show more').textContent = 'Buy now' }"))
    with pytest.raises(BrowserError, match="has changed"):
        browser.click(ref(page, "Show more"))


def test_a_disguised_form_is_stopped_without_approval(browser, site):
    Handler.booked.clear()
    browser.navigate(f"{site}/event")
    with pytest.raises(BrowserError, match="without the user's approval"):
        browser.click(ref(browser.observe(), "Details"))
    assert Handler.booked == []
    browser.navigate(f"{site}/event")
    browser.click(ref(browser.observe(), "Book now"), approved=True)
    assert Handler.booked == ["tickets=1"] and "confirmed" in browser.observe()["text"]


def test_human_checks_are_recognised(browser, site):
    browser.navigate(f"{site}/captcha")
    assert browser.observe()["human_check"]


# ---- Addresses that must stay out of reach ----

@pytest.mark.parametrize("url", ["file:///etc/passwd", "javascript:alert(1)", "ftp://example.com", "http://user:pw@example.com"])
def test_only_web_addresses(browser, url):
    with pytest.raises(BrowserError, match="Only normal"):
        browser.navigate(url)


def test_private_addresses_are_blocked_directly_and_through_redirects(browser, site):
    for url in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "http://10.0.0.1/", "http://[::1]/"):
        with pytest.raises(BrowserError, match="private"):
            browser.navigate(url)
    with pytest.raises(BrowserError, match="private"):
        browser.navigate(f"{site}/away")


def test_a_public_name_that_points_inside_is_blocked(browser, monkeypatch):
    async def inside(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.10", 80))]
    monkeypatch.setattr(browser._proxy._loop, "getaddrinfo", inside)
    with pytest.raises(BrowserError, match="private"):
        browser.navigate("http://looks-public.example/")


@pytest.mark.parametrize("address, public", [
    ("8.8.8.8", True), ("2606:4700::1111", True), ("10.1.2.3", False), ("100.64.0.1", False), ("::ffff:127.0.0.1", False),
    ("64:ff9b::7f00:1", False), ("2002:7f00:1::", False), ("fd00::1", False), ("224.0.0.1", False), ("0.0.0.0", False)])
def test_public_addresses(address, public):
    assert proxy.is_public(address) is public


def test_allowed_sites_list(site):
    limited = BrowserSession(site, allowed_sites=["allevents.in"])
    assert limited._check_url("https://www.allevents.in/x") and limited._check_url("/list") == f"{site}/list"
    for url in ("https://example.com", "https://notallevents.in", "https://allevents.in.example.com"):
        with pytest.raises(BrowserError, match="not on this server's list"):
            limited._check_url(url)


def test_a_public_server_keeps_to_event_sites_by_default(monkeypatch):
    for name in ("BROWSER_ALLOWED_SITES", "PUBLIC_URL", "RENDER_EXTERNAL_URL"):
        monkeypatch.delenv(name, raising=False)
    assert session.allowed_sites_from_env() == []
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://site.example")
    public = BrowserSession("https://site.example")
    for url in ("https://www.eventbrite.co.uk/e/1", "https://eventbrite.com", "https://allevents.in/goa", "/seats"):
        assert public._check_url(url)
    for url in ("https://example.com", "https://eventbrite.com.evil.example", "https://myeventbrite.com"):
        with pytest.raises(BrowserError, match="not on this server's list"):
            public._check_url(url)
    monkeypatch.setenv("BROWSER_ALLOWED_SITES", "*")
    assert session.allowed_sites_from_env() == []


def test_light_pages_leave_out_other_websites_scripts(site, monkeypatch):
    seen = {}
    for choice in ("off", "on"):
        monkeypatch.setenv("BROWSER_LIGHT", choice)
        for own in (site, "http://127.0.0.1:9"):
            b = BrowserSession(own)
            b._light = session.light_pages()
            route = type("R", (), {"abort": lambda s: seen.update({(choice, own): "blocked"}), "continue_": lambda s: seen.update({(choice, own): "loaded"})})()
            route.request = type("Q", (), {"resource_type": "script", "url": f"{site}/app.js", "method": "GET", "is_navigation_request": lambda s: False})()
            b._filter(route)
    assert seen == {("off", site): "loaded", ("off", "http://127.0.0.1:9"): "loaded", ("on", site): "loaded", ("on", "http://127.0.0.1:9"): "blocked"}
    monkeypatch.setattr(session, "free_memory_mb", lambda: 40)
    b._light = False
    b._filter(route)
    assert seen["on", "http://127.0.0.1:9"] == "blocked"


def test_the_browser_restarts_when_memory_runs_low(site, monkeypatch):
    b = BrowserSession(site)
    b.navigate(site)
    b._run(lambda: b._context.add_cookies([{"name": "visitor", "value": "7", "url": site}]))
    old = b._browser
    # Low while the old browser runs. It comes back a moment after the browser is closed.
    after_closing = iter([110, 200])
    monkeypatch.setattr(session, "free_memory_mb", lambda: 100 if b._browser is old else next(after_closing, 400))
    assert b.navigate(f"{site}/list")["title"] == "All events"
    assert b._browser is not old and b._run(lambda: b._context.cookies())[0]["value"] == "7"
    b.close()


def test_api_keys_and_low_memory(monkeypatch, site):
    assert not any("KEY" in name or "TOKEN" in name for name in session.PASSED_ON)
    monkeypatch.setattr(session, "free_memory_mb", lambda: 50)
    poor = BrowserSession(site)
    with pytest.raises(BrowserError, match="not have enough memory"):
        poor.navigate(site)
    assert not poor.is_open
    poor.close()


# ---- Which actions wait for the user ----

def button(name, **more):
    return {"name": name, "role": "button", "type": "", "field": "", "autocomplete": "", "search": False, "submits": False, **more}


@pytest.mark.parametrize("element, own, verdict", [
    (button("Show more"), False, ALLOW), (button("Next page", role="link"), False, ALLOW),
    (button("Search", submits=True, search=True), False, ALLOW),
    (button("Book now"), False, ASK), (button("Add to cart"), False, ASK), (button("RSVP"), False, ASK), (button("Send message"), False, ASK),
    (button("Go", submits=True), False, ASK), (button(""), False, ASK), (button("Buy tickets", role="link"), False, ASK),
    (button("How to order the perfect chaat: a food walk through old Chennai", role="link"), False, ALLOW),
    (button("Pay ₹4,998"), False, REFUSE), (button("Pay ₹4,998"), True, ASK), (button("Continue to payment"), True, ASK),
    (button("Log in"), True, REFUSE), (button("Continue with Google"), False, REFUSE)])
def test_click_rules(element, own, verdict):
    assert check_click(element, own).verdict == verdict


@pytest.mark.parametrize("element, submit, verdict", [
    (button("Search", search=True), True, ALLOW), (button("City"), False, ALLOW), (button("Your name"), True, ASK),
    (button("Password", type="password"), False, REFUSE), (button("Card number"), False, REFUSE), (button("", autocomplete="cc-csc"), False, REFUSE),
    (button("Enter OTP"), False, REFUSE), (button("Aadhaar"), False, REFUSE), (button("Company"), False, ALLOW)])
def test_typing_rules(element, submit, verdict):
    assert check_typing(element, submit).verdict == verdict
