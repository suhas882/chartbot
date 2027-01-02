"""
One Chromium page, driven with Playwright. Playwright's objects belong to the thread that made them,
so all work runs on one worker thread and the public methods can be called from anywhere.
"""

import base64
import hashlib
import io
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as WorkerTimeout
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

from app.browser.next_bar import bar_script
from app.browser.proxy import SafeProxy
from app.browser.safety import HUMAN_CHECK

VIEWPORT = {"width": 1100, "height": 720}
NAVIGATION_MS, ACTION_MS, SETTLE_MS = 20_000, 5_000, 2_500
MAX_ELEMENTS = 70
# Running out of memory would take the whole site down, so the browser gives way first. It needs 220 MB or more.
MIN_FREE_MB = int(os.getenv("AGENT_MIN_FREE_MB", "0"))  # 0 means 240 for light pages and 300 for complete ones
RESTART_BELOW_MB = 130  # the browser grows with every page, so below this it is restarted before the next one
KEEP_FREE_MB = 90  # below this, a page's remaining files are not loaded
SMALL_SERVER_MB = 1000
WINDOW_NEEDS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "WINDIR")
PASSED_ON = ("PATH", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "LOCALAPPDATA", "LANG", "PLAYWRIGHT_BROWSERS_PATH")


# On a public server anyone can start tasks, so it keeps to event websites unless its owner decides otherwise.
EVENT_SITES = "allevents.in,eventbrite.*,meetup.com,luma.com,lu.ma,townscript.com,konfhub.com,bookmyshow.com,district.in"


def allowed_sites_from_env() -> List[str]:
    """An empty list means any public website."""
    public = os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL")
    chosen = os.getenv("BROWSER_ALLOWED_SITES", "").strip() or (EVENT_SITES if public else "*")
    return [] if chosen == "*" else [s.strip().lower() for s in chosen.split(",") if s.strip()]


def _matches(host: str, site: str) -> bool:
    if site.endswith(".*"):  # one website with a domain per country, such as eventbrite.co.uk
        return bool(re.fullmatch(rf"(?:[\w-]+\.)*{re.escape(site[:-2])}\.[a-z]{{2,3}}(?:\.[a-z]{{2}})?", host))
    return host == site or host.endswith(f".{site}")


class BrowserError(Exception):
    """A problem that is safe to show to the user and the model."""


# Lists what a person could see and use: role, readable name and state, as assistive technology would report it.
OBSERVE_JS = r"""([limit, turn]) => {
  const clean = (s, n) => String(s || "").replace(/\s+/g, " ").trim().slice(0, n);
  const roots = [document], found = [];
  const wanted = "a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],[role=radio],[role=tab]," +
    "[role=menuitem],[role=option],[role=combobox],[role=switch],[contenteditable=true]";
  for (let i = 0; i < roots.length && i < 200; i++) {
    found.push(...roots[i].querySelectorAll(wanted));
    for (const el of roots[i].querySelectorAll("*")) if (el.shadowRoot) roots.push(el.shadowRoot);
  }
  const nameOf = (el) => {
    const by = (el.getAttribute("aria-labelledby") || "").split(/\s+/).map(id => id && document.getElementById(id)?.innerText).filter(Boolean).join(" ");
    const field = /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName);
    const button = field && /^(submit|button|reset|image)$/.test(el.type);
    return clean(el.getAttribute("aria-label") || by || (button ? el.value || el.alt || (el.type === "submit" ? "Submit" : "") : "") ||
      (field ? [...(el.labels || [])].map(l => l.innerText).join(" ") || el.placeholder : el.innerText) ||
      el.querySelector?.("img[alt]")?.alt || el.title || (field ? el.name : ""), 110);
  };
  const roleOf = (el) => el.getAttribute("role") || ({A: "link", BUTTON: "button", SELECT: "combobox", TEXTAREA: "textbox", SUMMARY: "button"})[el.tagName] ||
    (el.tagName === "INPUT" ? ({checkbox: "checkbox", radio: "radio", submit: "button", button: "button", image: "button", reset: "button", search: "searchbox"})[el.type] || "textbox" : "textbox");
  window.__agentRef = window.__agentRef || 0; window.__agentTurn = window.__agentTurn ?? turn;
  const floats = (el) => { for (let n = el, i = 0; n && i < 5; n = n.parentElement, i++) if (/fixed|sticky/.test(getComputedStyle(n).position)) return true; return false; };
  const items = [], seen = new Set();
  for (const el of found) {
    if (el.type === "hidden" || el.closest("[aria-hidden=true],[inert]")) continue;
    const box = el.getBoundingClientRect(), style = getComputedStyle(el);
    if (box.width < 3 || box.height < 3 || style.visibility === "hidden" || style.display === "none") continue;
    const role = roleOf(el), name = nameOf(el), form = el.form || el.closest("form");
    const key = role + "|" + name + "|" + (el.href || "");
    if (role === "link" && (!name || seen.has(key))) continue;
    seen.add(key);
    const type = (el.type || "").toLowerCase();
    const formInfo = form ? [form.getAttribute("role"), form.id, form.className, form.getAttribute("action"), form.getAttribute("aria-label")].join(" ") : "";
    const inputs = form ? [...form.elements].filter(e => /^(INPUT|TEXTAREA|SELECT)$/.test(e.tagName) && !/^(hidden|submit|button|reset|image)$/.test(e.type)) : [el];
    const looksLikeSearch = e => e.type === "search" || /search|query|^q$|keyword|\bfind\b/i.test([e.name, e.id, e.placeholder, e.getAttribute("aria-label"), e.getAttribute("role")].join(" "));
    const get = !form || (form.getAttribute("method") || "get").toLowerCase() === "get";
    if (!el.dataset.agentRef) { el.dataset.agentRef = ++window.__agentRef; el.dataset.agentTurn = turn; }
    const inView = box.bottom > 0 && box.top < innerHeight && box.right > 0 && box.left < innerWidth;
    items.push({
      ref: Number(el.dataset.agentRef), role, name, type, field: clean([el.name, el.id].join(" "), 60), autocomplete: el.autocomplete || "",
      search: get && (/search/i.test(formInfo) || inputs.some(looksLikeSearch)) && !inputs.some(e => e.type === "password" || e.type === "email"),
      submits: !!form && ((el.tagName === "BUTTON" && el.type === "submit") || (el.tagName === "INPUT" && /^(submit|image)$/.test(type))),
      href: el.tagName === "A" ? el.href.slice(0, 300) : "", disabled: !!el.disabled || el.getAttribute("aria-disabled") === "true",
      state: el.checked || el.getAttribute("aria-pressed") === "true" || el.getAttribute("aria-checked") === "true" || el.getAttribute("aria-selected") === "true" ? "on" : "",
      value: type === "password" ? "" : /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName) && !/^(submit|button|checkbox|radio|image)$/.test(type) ? clean(el.selectedOptions?.[0]?.text || el.value, 60) : "",
      options: el.tagName === "SELECT" ? [...el.options].slice(0, 12).map(o => clean(o.text, 30)) : [],
      // What the last action made appear comes first, then buttons that stay on screen, such as "Continue".
      rank: Number(el.dataset.agentTurn) === turn && turn !== window.__agentTurn ? -2 : inView && role === "button" && !form && floats(el) ? -1 : (inView ? 0 : 4) + (role === "link" ? 1 : 0),
      top: box.top,
    });
  }
  items.sort((a, b) => a.rank - b.rank || a.top - b.top);
  const challenge = [...document.querySelectorAll("iframe")].some(f => {
    const box = f.getBoundingClientRect();
    return box.width > 200 && box.height > 60 && getComputedStyle(f).visibility !== "hidden" &&
      /recaptcha\/(api2|enterprise)\/(bframe|anchor)(?!.*size=invisible)|hcaptcha\.com|challenges\.cloudflare\.com|captcha/i.test(f.src);
  });
  return {
    title: clean(document.title, 150), text: (document.body?.innerText || "").replace(/[ \t\u00a0]+/g, " ").replace(/\s*\n\s*/g, "\n").trim().slice(0, 60000),
    elements: items.slice(0, limit).map(({rank, top, ...item}) => item), more_elements: Math.max(0, items.length - limit), challenge,
    scrolled: Math.round(100 * (scrollY + innerHeight) / Math.max(document.documentElement.scrollHeight, 1)),
    start: scrollY / Math.max(document.documentElement.scrollHeight, 1),
  };
}"""


# Shows where the agent is and what it is about to do. It lies above the page, cannot be clicked, and its text is not part of the page's text.
POINTER_JS = """([x, y, label, turn]) => {
  let host = document.querySelector("[data-agent-pointer]");
  if (!host) {
    host = document.createElement("div"); host.dataset.agentPointer = ""; host.setAttribute("aria-hidden", "true");
    host.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483647";
    const root = host.attachShadow({mode: "closed"}), part = (css) => { const el = document.createElement("div"); el.style.cssText = css; root.append(el); return el; };
    host.dot = part("position:absolute;width:26px;height:26px;margin:-13px;border-radius:50%;background:rgba(212,80,47,.35);border:3px solid #d4502f;box-sizing:border-box;transition:left .5s ease,top .5s ease");
    host.tag = part("position:absolute;max-width:320px;padding:6px 10px;border-radius:8px;background:#233a33;color:#fff;font:600 13px/1.35 system-ui,sans-serif;transition:left .5s ease,top .5s ease");
    host.bar = part("position:absolute;left:50%;bottom:18px;transform:translateX(-50%);max-width:80%;padding:10px 18px;border-radius:10px;color:#fff;font:600 15px/1.4 system-ui,sans-serif;box-shadow:0 4px 18px rgba(0,0,0,.3)");
    document.documentElement.append(host);
  }
  const {dot, tag, bar} = host;
  for (const el of [dot, tag]) el.style.display = turn ? "none" : "block";
  tag.style.visibility = label ? "visible" : "hidden"; tag.textContent = label;
  void dot.offsetWidth; // so that a new pointer also glides
  dot.style.left = x + "px"; dot.style.top = y + "px";
  tag.style.left = Math.max(6, Math.min(x + 20, innerWidth - 330)) + "px"; tag.style.top = (y > innerHeight - 90 ? y - 50 : y + 20) + "px";
  bar.style.background = turn ? "#b4441f" : "#233a33"; bar.textContent = turn || "Chartbot’s agent is in control";
}"""


def window_mode() -> bool:
    """Work in a visible browser window on this computer? Never on a public server, where nobody could see it."""
    public = os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL")
    return os.getenv("AGENT_WINDOW", "off").strip().lower() in ("on", "1", "true") and not public


def any_task() -> bool:
    """Take on tasks that are not about events, from anyone? Only in a window the user is watching. Elsewhere that takes the access code."""
    return window_mode() and not allowed_sites_from_env()


def light_pages() -> bool:
    """Load other websites without their scripts and images? That cuts the browser's memory from about 500 MB to 120 MB on heavy sites."""
    choice = os.getenv("BROWSER_LIGHT", "auto").strip().lower()
    if choice in ("on", "off"):
        return choice == "on"
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
    except OSError:
        return False
    return limit != "max" and int(limit) // 1_000_000 < SMALL_SERVER_MB


def free_memory_mb() -> Optional[int]:
    """Memory left in this container, or None where there is no limit to read."""
    base = Path("/sys/fs/cgroup")
    try:
        limit = (base / "memory.max").read_text().strip()
        if limit == "max":
            return None
        used = int((base / "memory.current").read_text())
        # File cache is given back when needed, so it does not count as used.
        cache = int(re.search(r"^inactive_file (\d+)", (base / "memory.stat").read_text(), re.MULTILINE).group(1))
        return (int(limit) - used + cache) // 1_000_000
    except (OSError, ValueError, AttributeError):
        return None


def _short_of(megabytes: int) -> bool:
    free = free_memory_mb()
    return free is not None and free < megabytes


class BrowserSession:
    def __init__(self, own_url: str = "", allowed_sites: Optional[List[str]] = None, window: Optional[bool] = None):
        self.window = window_mode() if window is None else window
        self.handed_over = False  # the user is using the window
        self.is_blank = False  # open, but without a page that matters for the task
        self._pointer = (VIEWPORT["width"] // 2, VIEWPORT["height"] // 2)
        self.own_url = own_url.rstrip("/")
        self._allowed_sites = allowed_sites_from_env() if allowed_sites is None else allowed_sites
        self._worker = ThreadPoolExecutor(1, thread_name_prefix="agent-browser")
        self._playwright = self._browser = self._context = self._page = self._proxy = None
        self._light = False
        self._offer, self._bars = ("", "", "", False), {}  # the answer shown with the bar, and for each page its connection and world
        self._kept: Optional[Dict[str, Any]] = None
        self._old_pages: List[Any] = []
        self._seen: Dict[int, Dict[str, Any]] = {}
        self._form_allowed = False
        self._form_blocked = False
        self._turn = 0  # counts actions, to tell what appeared because of the last one

    # ---- Public methods ----

    def navigate(self, url: str) -> Dict[str, Any]:
        return self._run(self._navigate, url)

    def observe(self) -> Dict[str, Any]:
        return self._run(self._observe)

    def click(self, ref: int, approved: bool = False) -> None:
        self._run(self._click, ref, approved)

    def point(self, ref: int) -> tuple:
        """A picture taken just before using an element, and where the element is in it, as fractions of the width and height."""
        return self._run(self._point, ref)

    def type(self, ref: int, text: str, submit: bool = False, approved: bool = False) -> None:
        self._run(self._type, ref, text, submit, approved)

    def scroll(self, down: bool = True) -> None:
        self._run(self._scroll, down)

    def wait(self, seconds: float) -> None:
        self._run(lambda: self._open_page().wait_for_timeout(seconds * 1000))

    def screenshot(self) -> bytes:
        return self._run(self._screenshot)

    def structured_data(self) -> List[str]:
        """The page's own machine-readable descriptions (schema.org), which many event sites publish."""
        return self._run(lambda: self._open_page().evaluate(
            "() => [...document.querySelectorAll('script[type=\"application/ld+json\"]')].slice(0, 30).map(s => s.textContent.slice(0, 200000))"))

    def links(self) -> List[List[str]]:
        """Text and address of the links on the page."""
        return self._run(lambda: self._open_page().evaluate(
            "() => [...document.querySelectorAll('a[href^=\"http\"], a[href^=\"/\"]')].slice(0, 1500).map(a => [(a.innerText || a.getAttribute('aria-label') || a.title || a.querySelector('img[alt]')?.alt || '').replace(/\\s+/g, ' ').trim().slice(0, 200), a.href.slice(0, 2000)]).filter(l => l[0])"))

    @property
    def is_open(self) -> bool:
        return self._page is not None

    @property
    def window_closed(self) -> bool:
        """The user closed the window while the agent was working in it."""
        context = self._context
        return self.window and not self.handed_over and self._page is not None and context is not None and not context.pages

    def idle(self, seconds: float) -> bool:
        """Keep the window alive while the user looks at it or uses it. False once it has been closed."""
        return self._run(self._idle, seconds)

    def hand_over(self, message: str) -> None:
        """Let the user use the window freely. From here on, nothing in it is read or limited."""
        self.handed_over = True
        self._run(self._show_turn, message)

    def take_back(self) -> None:
        self.handed_over = False

    def offer_next(self, title: str, answer: str, last: str, unfold: bool = False) -> None:
        """Put a search bar for the next task over the website, with the answer unfolded if no page shows it. See next_bar.py for why the website cannot use it."""
        self.handed_over = True  # the user may use the window meanwhile
        self._offer, self._bars = (title, answer, last, unfold), {}
        self._run(self._next_task)

    def next_task(self) -> Optional[Dict[str, str]]:
        """What the user typed in the bar, once: `task`, and `about`, which is "about" the last result or "new". Also puts the bar on pages that the user opened since."""
        return self._run(self._next_task)

    def say_in_bar(self, message: str) -> None:
        self._run(lambda: self._in_bar(self._page, f"chartbotBar.problem({json.dumps(message)})"))

    def carry_on(self, allowed_sites: Optional[List[str]], new: bool = False) -> None:
        """Use this window for another task, from the page in which the user typed it. A new task starts from an empty page."""
        self._allowed_sites = allowed_sites_from_env() if allowed_sites is None else allowed_sites
        self._run(self._remove_bars, new)
        self.handed_over = self._form_allowed = self._form_blocked = False

    def is_own(self, url: str) -> bool:
        return bool(self.own_url) and _origin(url) == _origin(self.own_url)

    def close(self) -> None:
        try:
            self._run(self._close, seconds=20)
        except BrowserError:
            pass
        self._worker.shutdown(wait=False, cancel_futures=True)

    # ---- On the worker thread ----

    def _run(self, work: Callable, *args: Any, seconds: int = 75) -> Any:
        from playwright.sync_api import Error as PlaywrightError
        try:
            return self._worker.submit(work, *args).result(seconds)
        except PlaywrightError as e:
            raise BrowserError(_short(e)) from None
        except WorkerTimeout:
            raise BrowserError("The browser stopped responding.") from None
        except RuntimeError as e:  # the worker was shut down
            raise BrowserError(f"The browser is closed ({e}).") from None

    def _start(self) -> None:
        self._light = light_pages() and not self.window
        needed = MIN_FREE_MB or (240 if self._light else 300)
        for _ in range(20):  # memory of a browser that was just closed takes a moment to come back
            if not _short_of(needed):
                break
            time.sleep(0.25)
        else:
            raise BrowserError(f"This server does not have enough memory to open a browser ({free_memory_mb()} MB free, {needed} MB needed).")
        from playwright.sync_api import sync_playwright
        own = urlsplit(self.own_url)
        local = own.hostname in ("127.0.0.1", "localhost")
        self._proxy = SafeProxy((own.hostname, own.port or 80) if local else None)
        self._proxy.start()
        self._playwright = sync_playwright().start()
        self._browser = self._open_window() if self.window else self._playwright.chromium.launch(
            headless=True,
            proxy={"server": f"http://127.0.0.1:{self._proxy.port}", "bypass": "<-loopback>"},
            env={k: v for k, v in os.environ.items() if k.upper() in PASSED_ON},  # API keys stay out of the browser
            args=["--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions", "--renderer-process-limit=1",
                  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        )
        size = {"no_viewport": True} if self.window else {"viewport": VIEWPORT}
        self._context = self._browser.new_context(**size, accept_downloads=False, locale="en-IN",
                                                  timezone_id="Asia/Kolkata", service_workers="block", storage_state=self._kept)
        self._context.set_default_timeout(ACTION_MS)
        self._context.set_default_navigation_timeout(NAVIGATION_MS)
        self._context.route("**/*", self._filter)
        self._context.on("page", self._use_page)
        self._context.new_page()

    def _open_window(self):
        """The Chrome or Edge of this computer, with an empty profile: the user's own tabs and accounts stay out of reach."""
        from playwright.sync_api import Error as PlaywrightError
        problem = None
        for channel in ("chrome", "msedge", None):
            try:
                return self._playwright.chromium.launch(
                    headless=False, channel=channel, proxy={"server": f"http://127.0.0.1:{self._proxy.port}", "bypass": "<-loopback>"},
                    env={k: v for k, v in os.environ.items() if k.upper() in PASSED_ON + WINDOW_NEEDS},
                    args=["--window-size=1200,860", "--disable-extensions", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
            except PlaywrightError as e:
                problem = e
        raise BrowserError(f"No browser window could be opened: {_short(problem)}")

    def _idle(self, seconds: float) -> bool:
        from playwright.sync_api import Error as PlaywrightError
        pages = self._context.pages if self._context else []
        if not pages:
            return False
        try:
            pages[-1].wait_for_timeout(seconds * 1000)
        except PlaywrightError:
            pass  # that page was closed meanwhile; the next call sees whether another one is left
        return True

    def _in_bar(self, page, script: str) -> Any:
        """Run a script in the bar's own world of a page. None if the page has changed since."""
        from playwright.sync_api import Error as PlaywrightError
        if page not in self._bars:
            return None
        cdp, world = self._bars[page]
        try:
            return cdp.send("Runtime.evaluate", {"expression": script, "contextId": world, "returnByValue": True})["result"].get("value")
        except PlaywrightError:
            return None

    def _put_bar(self, page) -> None:
        from playwright.sync_api import Error as PlaywrightError
        try:
            cdp = self._bars[page][0] if page in self._bars else self._context.new_cdp_session(page)
            frame = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
            world = cdp.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "chartbot-bar"})["executionContextId"]
            first = not self._bars
            self._bars[page] = (cdp, world)
            self._in_bar(page, bar_script(*self._offer, first))
        except PlaywrightError:
            pass  # still loading or just closed; the next look tries again

    def _next_task(self) -> Optional[Dict[str, str]]:
        for page in list(self._context.pages):
            if not self._in_bar(page, "chartbotBar.here()"):
                self._put_bar(page)
            task = self._in_bar(page, "chartbotBar.take()")
            if task:
                self._page = page
                return task
        return None

    def _remove_bars(self, new: bool) -> None:
        for page in list(self._bars):
            self._in_bar(page, "chartbotBar.remove()")
        self._bars = {}
        self._page.bring_to_front()
        if new:
            self._page.goto("about:blank")
            self.is_blank = True

    def _show(self, label: str = "", turn: str = "") -> None:
        from playwright.sync_api import Error as PlaywrightError
        try:
            self._page.evaluate(POINTER_JS, [*self._pointer, label, turn])
        except PlaywrightError:
            pass  # only decoration

    def _show_turn(self, message: str) -> None:
        self._open_page().bring_to_front()
        self._show(turn=message)

    def _lead(self, element, label: str) -> None:
        """Move the visible pointer to an element before using it."""
        if not self.window:
            return
        element.scroll_into_view_if_needed()
        box = element.bounding_box()
        if box:
            target = (round(box["x"] + box["width"] / 2), round(box["y"] + box["height"] / 2))
            self._show()  # on a new page it starts where it was
            self._pointer = target
            self._show(label)
            self._page.wait_for_timeout(900)

    def _page_closed(self, page) -> None:
        """A pop-up closed itself, so carry on in the window that is left."""
        if page is self._page and self._context and self._context.pages:
            self._page = self._context.pages[-1]

    def _use_page(self, page) -> None:
        """Links may open a new tab. Follow it. The old one may still be finishing the click, so it is closed a little later."""
        if self._page:
            self._old_pages.append(self._page)
        self._page = page
        page.on("dialog", lambda dialog: None if self.handed_over else dialog.dismiss())
        if self.window:
            page.on("close", self._page_closed)

    def _filter(self, route) -> None:
        request = route.request
        if self.handed_over:
            return route.continue_()
        if request.resource_type in ("media", "font") and not self.window or self._light and request.resource_type in ("script", "image") and not self.is_own(request.url):
            return route.abort()
        if not request.is_navigation_request() and _short_of(KEEP_FREE_MB):
            return route.abort()  # an incomplete page is better than a server that runs out of memory
        # Second line of defence: a page cannot submit a form unless the user approved that action.
        if request.is_navigation_request() and request.method != "GET" and not self._form_allowed:
            self._form_blocked = True
            return route.abort()
        route.continue_()

    def _check_url(self, url: str) -> str:
        url = url.strip()
        if url.startswith("/") and self.own_url:
            url = self.own_url + url
        if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)", url):
            url = f"https://{url}"
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            raise BrowserError("Only normal http and https addresses can be opened.")
        host = parts.hostname.lower()
        if self._allowed_sites and not self.is_own(url) and not any(_matches(host, s) for s in self._allowed_sites):
            raise BrowserError(f"{host} is not on this server's list of allowed websites: {', '.join(self._allowed_sites)}.")
        return url

    def _open_page(self):
        if self._page is None or self._page.is_closed():
            raise BrowserError("No page is open yet. Use browser_navigate first.")
        return self._page

    def _navigate(self, url: str) -> Dict[str, Any]:
        from playwright.sync_api import Error as PlaywrightError
        url = self._check_url(url)
        if self._page is not None and _short_of(RESTART_BELOW_MB):
            self._kept = self._context.storage_state()  # cookies, so that websites still know this visitor
            self._close()
        if self._page is None:
            try:
                self._start()
            except Exception:
                self._close()
                raise
        for attempt in (1, 2):  # one retry, since a first connection may fail for a passing reason
            try:
                response = self._page.goto(url, wait_until="domcontentloaded")
                break
            except PlaywrightError as e:
                if attempt == 2 or re.search(r"NAME_NOT_RESOLVED|TUNNEL_CONNECTION|ABORTED|CERT_", str(e)):
                    raise BrowserError(f"Could not open {url}: {_short(e)}") from None
                self._page.wait_for_timeout(1000)
        self.is_blank = False
        self._settle()
        self._check_landing()
        status = response.status if response else 200
        if status == 403 and "may only open public websites" in self._page.inner_text("body"):
            raise BrowserError("That address is private, so the agent may not open it.")
        return {"url": self._page.url, "title": self._page.title(), "status": status}

    def _check_landing(self) -> None:
        """A redirect or a link must not lead away from the allowed websites."""
        if self._page.url.startswith("http"):
            try:
                self._check_url(self._page.url)
            except BrowserError:
                self._page.goto("about:blank")
                raise

    def _settle(self) -> None:
        from playwright.sync_api import Error as PlaywrightError
        for state, limit in (("domcontentloaded", ACTION_MS), ("networkidle", SETTLE_MS)):
            try:
                self._page.wait_for_load_state(state, timeout=limit)
            except PlaywrightError:
                pass
        while self._old_pages:  # to save memory
            self._old_pages.pop().close()
        if self.window:
            self._show()

    def _observe(self) -> Dict[str, Any]:
        page = self._open_page()
        seen = page.evaluate(OBSERVE_JS, [MAX_ELEMENTS, self._turn])
        self._seen = {e["ref"]: e for e in seen["elements"]}
        picture = self._screenshot()
        start = int(seen.pop("start") * len(seen["text"]))
        human_check = seen.pop("challenge") or (len(seen["text"]) < 1500 and bool(HUMAN_CHECK.search(f"{seen['title']} {seen['text']}")))
        state = "|".join([page.url, seen["text"], *(f"{e['ref']}{e['value']}{e['state']}" for e in seen["elements"])])
        return {**seen, "url": page.url, "text_start": start, "human_check": human_check,
                "picture": picture,
                "content_mark": hashlib.sha1(state.encode()).hexdigest()[:12], "picture_mark": _small(picture)}

    def _screenshot(self) -> bytes:
        page = self._open_page()
        hide = "img{opacity:0!important}" if self._light and not self.is_own(page.url) else ""  # their images were not loaded
        hide += "[data-agent-pointer]{display:none!important}"
        return page.screenshot(type="jpeg", quality=55, animations="disabled", caret="hide", style=hide)

    def _point(self, ref: int) -> tuple:
        element = self._locate(ref)
        element.scroll_into_view_if_needed()
        box, picture = element.bounding_box(), self._screenshot()
        if not box:
            return picture, None
        wide, high = VIEWPORT["width"], VIEWPORT["height"]
        left, top = max(box["x"], 0), max(box["y"], 0)
        right, bottom = min(box["x"] + box["width"], wide), min(box["y"] + box["height"], high)
        inside = right > left and bottom > top
        return picture, [round(left / wide, 4), round(top / high, 4), round((right - left) / wide, 4), round((bottom - top) / high, 4)] if inside else None

    def _locate(self, ref: int):
        page, known = self._open_page(), self._seen.get(int(ref))
        if known is None:
            raise BrowserError(f"There is no element [{ref}] on the current page. Use a number from the current list.")
        found = page.locator(f'[data-agent-ref="{int(ref)}"]')
        if found.count() != 1:
            raise BrowserError(f"Element [{ref}] is no longer on the page.")
        if known["disabled"]:
            raise BrowserError(f"'{known['name']}' is disabled right now.")
        # What was approved must be what gets pressed, even if the page has changed since.
        now = page.evaluate(OBSERVE_JS, [1000, self._turn])["elements"]
        current = next((e for e in now if e["ref"] == known["ref"]), None)
        if current is None or (current["name"], current["href"]) != (known["name"], known["href"]):
            raise BrowserError(f"Element [{ref}] has changed since the page was read. Look at the page again.")
        return found

    def _acting(self, approved: bool, act: Callable[[], Any]) -> None:
        self._form_allowed, self._form_blocked = approved, False
        self._turn += 1
        try:
            act()
            self._page.wait_for_timeout(400)  # give the page a moment to react before waiting for it to finish
            self._settle()
        finally:
            self._form_allowed = False
        self._check_landing()
        if self._form_blocked:
            raise BrowserError("The page tried to submit a form without the user's approval, so it was stopped. "
                               "Use request_human_approval if this is really needed.")

    def _click(self, ref: int, approved: bool) -> None:
        element = self._locate(ref)
        self._lead(element, f"Clicking “{self._seen[int(ref)]['name'][:60]}”")
        self._acting(approved, element.click)

    def _type(self, ref: int, text: str, submit: bool, approved: bool) -> None:
        field, known = self._locate(ref), self._seen[int(ref)]
        if not known["options"] and not field.is_editable():
            raise BrowserError(f"“{known['name']}” cannot be typed in on this website. "
                               + ("Click it first, since that may open the real search field." if self.window else "Open the address of a fitting list page directly instead."))

        self._lead(field, f"Typing “{text[:60]}”")

        def act():
            if self.window and not known["options"] and len(text) <= 80:  # letter by letter, so that it can be followed
                field.fill("")
                field.press_sequentially(text, delay=60)
                if submit:
                    field.press("Enter")
            elif known["options"]:
                field.select_option(label=text)
            else:
                field.fill(text)
                if submit:
                    field.press("Enter")
        self._acting(approved, act)

    def _scroll(self, down: bool) -> None:
        self._open_page().evaluate("([d, behavior]) => window.scrollBy({top: d * innerHeight * 0.85, behavior})", [1 if down else -1, "smooth" if self.window else "auto"])
        self._page.wait_for_timeout(900 if self.window else 400)

    def _close(self) -> None:
        for close in (self._browser and self._browser.close, self._playwright and self._playwright.stop, self._proxy and self._proxy.stop):
            try:
                if close:
                    close()
            except Exception:
                pass
        self._playwright = self._browser = self._context = self._page = self._proxy = None
        self._old_pages = []


def _small(picture: bytes) -> str:
    """A tiny grey copy of a screenshot, enough to notice a visible change."""
    from PIL import Image  # already needed by pdfplumber
    return base64.b64encode(Image.open(io.BytesIO(picture)).convert("L").resize((55, 36)).tobytes()).decode()


def looks_different(before: str, after: str) -> bool:
    """Whether more than 2% of the picture changed. Less is only a highlighted button or a blinking cursor."""
    old, new = base64.b64decode(before), base64.b64decode(after)
    return len(old) != len(new) or sum(abs(a - b) > 20 for a, b in zip(old, new)) > 0.02 * len(old)


def _origin(url: str) -> tuple:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _short(error: Exception) -> str:
    """The first line of a Playwright error, in words a user can follow."""
    text = str(error)
    for sign, words in (("ERR_NAME_NOT_RESOLVED", "that website does not exist"), ("ERR_TUNNEL_CONNECTION_FAILED", "the address is private or unreachable"),
                        ("intercepts pointer events", "something else on the page is covering it"), ("ERR_CERT", "its security certificate is not valid"),
                        ("Timeout", "it took too long to respond"), ("Executable doesn't exist", "Chromium is not installed. Run: python -m playwright install chromium")):
        if sign in text:
            return words
    return re.sub(r"^\w+\.\w+: ", "", text.splitlines()[0])[:200]
