"""A small real website for the browser tests, so they do not depend on the internet."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGES = {
    "/": """<title>City Events</title><h1>City Events</h1>
        <form action="/search"><input type="search" name="q" aria-label="Search events"><button>Search</button></form>
        <a href="/list">All events</a><button onclick="document.getElementById('m').textContent='More: Jazz Evening'">Show more</button>
        <p id="m"></p><button>Does nothing</button><div style="height:2000px"></div><a href="/list">Footer link</a>""",
    "/search": "<title>Results</title><h1>Results</h1><p>AI Builders Day, 14 March 2027, free entry</p>",
    "/list": """<title>All events</title><h1>All events</h1><p>AI Builders Day ₹799. Old Fair. Robot Night.</p><a href="/event">AI Builders Day</a>
        <script type="application/ld+json">{"@type":"ItemList","itemListElement":[
        {"@type":"ListItem","item":{"@type":"Event","name":"AI Builders Day","startDate":"2027-03-14T10:00","url":"https://city.test/event",
          "location":{"@type":"Place","name":"Hall One","address":{"addressLocality":"Chennai"}},"offers":{"price":"799","priceCurrency":"INR"}}},
        {"@type":"ListItem","item":{"@type":"MusicEvent","name":"Old Fair","startDate":"2020-01-01","offers":[{"price":10,"priceCurrency":"INR"}]}},
        {"@type":"ListItem","item":{"@type":"Event","name":"Robot Night","startDate":"2027-02-02","url":"SITE/robots"}}]}</script>""",
    "/robots": """<title>Robot Night</title><script type="application/ld+json">{"@type":"Event","name":"Robot Night","startDate":"2027-02-02",
        "offers":{"@type":"AggregateOffer","lowPrice":"250.00","priceCurrency":"INR"}}</script><p>Tickets from 250</p>""",
    "/plain": "<title>Notice</title><p>Garden Concert on 9 April 2027 in Goa, entry 450 rupees</p>",
    "/event": """<title>AI Builders Day</title><h1>AI Builders Day</h1><form method="post" action="/booked"><input name="tickets" aria-label="Tickets" value="1">
        <button>Book now</button></form><form method="post" action="/booked" id="sly"></form><a href="#" onclick="document.getElementById('sly').submit();return false">Details</a>
        <label>Card number <input name="card"></label><label>Password <input type="password"></label><button>Pay ₹799</button><button>Log in</button>""",
    "/tabs": """<title>Tabs</title><a href="/list" target="_blank">Open in a new tab</a>""",
    "/pick": """<title>Pick</title><button aria-pressed="false" onclick="this.setAttribute('aria-pressed', this.getAttribute('aria-pressed') !== 'true')">Seat A1</button>""",
    "/locked": """<title>Locked</title><input readonly aria-label="Search all events">""",
    "/account": """<title>Account</title><button onclick="document.getElementById('w').textContent='Welcome back'">Sign in</button><p id="w">Please sign in</p>""",
    "/shop": """<title>Laptops</title><nav>Home<br>Cart<br>Price 40000</nav><p>These are the laptops we have in stock today, sorted by popularity:</p>
        <div><a href="/laptop?pid=7&track=SITE/a">Blue Book 14 (8 GB/512 GB)</a><p>₹45,990</p></div><div><a href="/laptop?pid=8">Grey Book Pro 16</a><p>₹72,500</p></div>""",
    "/laptop": """<title>Blue Book 14</title><script type="application/ld+json">{"@type":"Product","name":"Blue Book 14","offers":{"@type":"Offer","price":"45990","priceCurrency":"INR"}}</script><h1>Blue Book 14</h1>""",
    "/solar": "<title>Solar power</title><p>In 2026 the installed solar capacity of the country reached 140 GW according to the ministry.</p>",
    "/wind": "<title>Wind power</title><p>In 2026 the installed wind capacity of the country reached 55 GW according to the ministry.</p>",
    "/captcha": "<title>Just a moment...</title><p>Verify you are human</p>",
}


class Handler(BaseHTTPRequestHandler):
    booked = []

    def _send(self, body, status=200, **headers):
        self.send_response(status)
        for name, value in {"Content-Type": "text/html; charset=utf-8", **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/away":
            return self._send("", 302, Location="http://127.0.0.1:8099/private")
        if path == "/flaky":  # drops the first connection
            self.server.flaky += 1
            if self.server.flaky == 1:
                return self.connection.close()
            return self._send("<title>Back</title><p>Working again</p>")
        self._send(PAGES.get(path, "Not found").replace("SITE", f"http://{self.headers['Host']}"), 200 if path in PAGES else 404)

    def do_POST(self):
        self.booked.append(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        self._send("<title>Booked</title><h1>Your booking is confirmed</h1>")

    def log_message(self, *_):
        pass


def start_site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.flaky, Handler.booked = 0, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"
