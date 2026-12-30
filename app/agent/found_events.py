"""Events the task agent has collected: reading them from pages, comparing them and adding up costs, all without a model."""

import html
import json
import re
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_EVENTS = 150
MAX_PER_PAGE = 40  # a busy homepage must not crowd out the pages that follow
DEMO_SOURCE = "Chartbot demo catalogue"


def _text(value: Any, limit: int = 140) -> str:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@value") or ""
    if isinstance(value, list):
        value = value[0] if value else ""
        return _text(value, limit)
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()[:limit]


def _number(value: Any) -> Optional[float]:
    match = re.search(r"\d+(?:\.\d+)?", str(value if value is not None else "").replace(",", ""))
    return float(match.group()) if match else None


def _nodes(data: Any, depth: int = 0) -> Iterable[Dict[str, Any]]:
    if depth > 8:
        return
    if isinstance(data, list):
        for item in data[:200]:
            yield from _nodes(item, depth + 1)
    elif isinstance(data, dict):
        yield data
        for key in ("@graph", "itemListElement", "item", "event", "events", "subEvent", "mainEntity"):
            if key in data:
                yield from _nodes(data[key], depth + 1)


def from_structured_data(blocks: List[str], page_url: str, anything: bool = False) -> List[Dict[str, Any]]:
    """Read schema.org events, the format that event sites publish for search engines. With `anything`, products and jobs too."""
    wanted = ("Event", "Product", "JobPosting") if anything else ("Event",)
    found: Dict[tuple, Dict[str, Any]] = {}
    for block in blocks:
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        for node in _nodes(data):
            kinds = node.get("@type") or ""
            if anything and "JobPosting" in kinds:
                node = {**node, "name": node.get("name") or node.get("title")}
            if not any(str(k).endswith(wanted) for k in (kinds if isinstance(kinds, list) else [kinds])) or not node.get("name"):
                continue
            place = node.get("location")
            place = (place[0] if place else {}) if isinstance(place, list) else place or {}
            address = place.get("address") if isinstance(place, dict) else ""
            city = _text(address.get("addressLocality"), 60) if isinstance(address, dict) else ""
            offers = node.get("offers") or []
            offers = [o for o in (offers if isinstance(offers, list) else [offers]) if isinstance(o, dict)]
            prices = [p for o in offers for p in [_number(o.get("lowPrice", o.get("price")))] if p is not None]
            free = node.get("isAccessibleForFree") in (True, "true", "True")
            if not free:  # sites write 0 when the organiser gave no price, so 0 alone does not mean free
                prices = [p for p in prices if p > 0]
            event = {
                "name": _text(node["name"]), "date": _text(node.get("startDate"), 10), "city": city, "venue": _text(place, 80),
                "price": min(prices) if prices else 0.0 if free else None,
                "currency": next((_text(o["priceCurrency"], 3).upper() for o in offers if o.get("priceCurrency")), "INR" if not prices else ""),
                "url": _text(node.get("url"), 300) or page_url, "source": urlsplit(page_url).hostname or "",
            }
            if "JobPosting" in kinds:
                event["details"] = ", ".join(filter(None, [_text(node.get("hiringOrganization"), 60), node.get("validThrough") and f"apply by {_text(node['validThrough'], 10)}"]))
            found.setdefault((event["name"].lower(), event["date"]), event)
    return list(found.values())


def from_mcp(result: Any) -> List[Dict[str, Any]]:
    """Events in the shape that Chartbot's own search_events tool returns."""
    rows = result.get("events") if isinstance(result, dict) else None
    return [{"name": r["event"], "date": r.get("date", ""), "city": r.get("city", ""), "venue": r.get("venue", ""), "price": r.get("from_price"),
             "currency": "INR", "url": r.get("link", ""), "source": DEMO_SOURCE}
            for r in rows or [] if isinstance(r, dict) and r.get("event") and not r.get("ended")]


def grounded(event: Dict[str, Any], page_text: str) -> Optional[Dict[str, Any]]:
    """Keep only what the page really says, since these details were read by a model."""
    text = re.sub(r"\s+", " ", page_text).lower()
    name = _text(event.get("name"))
    if len(name) < 3 or name.lower() not in text:
        return None
    numbers = {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text.replace(",", ""))}
    price, date = _number(event.get("price")), _text(event.get("date"), 10)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or float(date[8:]) not in numbers:
        date = ""
    if price == 0 and "free" not in text or price and price not in numbers:
        price = None
    return {"name": name, "date": date, "city": _text(event.get("city"), 60), "venue": _text(event.get("venue"), 80), "price": price,
            "currency": _text(event.get("currency"), 3).upper() or "INR"}


def _plain(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def grounded_item(item: Dict[str, Any], page_text: str, links: List[List[str]], names: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
    """The same check for things other than events. A price must stand between this name and the next one of `names`, and the link is taken from the page itself."""
    base = grounded(item, page_text)
    if not base:
        return None
    text = re.sub(r"\s+", " ", page_text)
    spots = [m.start() for m in re.finditer(re.escape(base["name"].lower()), text.lower())][:5]
    others = [m.start() for n in names if _text(n) and _text(n).lower() != base["name"].lower() for m in re.finditer(re.escape(_text(n).lower()), text.lower())]
    near = [text[s + len(base["name"]):min([o for o in others if o > s] + [s + 900])] for s in spots]
    if base["price"] is not None and not any(re.search(rf"(?<![\d.]){base['price']:g}(?:\.0+)?(?![\d])", part.replace(",", "")) for part in near):
        base["price"] = None
    details, numbers = _text(item.get("details"), 160), set(re.findall(r"\d+", text.replace(",", "")))
    base["details"] = details if set(re.findall(r"\d+", details.replace(",", ""))) <= numbers else ""
    name = _plain(base["name"])
    base["url"] = next((short_link(url) for label, url in links if len(name) > 5 and (name[:60] in _plain(label) or len(_plain(label)) > 14 and _plain(label) in name)), "")
    return base


# Without one of these words, a task is not about events and any suitable website may answer it.
ABOUT_EVENTS = re.compile(r"\b(?:events?|concerts?|gigs?|festivals?|meet-?ups?|conferences?|hackathons?|seats?|shows?|chartbot|demo|catalogue|allevents|eventbrite)\b", re.I)
REFERS_BACK = re.compile(r"^\s*(?:and|also|but|only|for|what about|how about)\b|\b(?:it|them|those|these|that one|the (?:first|second|third|last|same|cheapest|best) (?:one)?|again)\b", re.I)


CITY_NAMES = {"bangalore": "bengaluru", "bombay": "mumbai", "madras": "chennai", "calcutta": "kolkata", "gurgaon": "gurugram", "delhi": "new delhi"}
CITIES = re.compile(r"\b(new[ -]delhi|delhi|bengaluru|bangalore|chennai|madras|mumbai|bombay|hyderabad|pune|kolkata|calcutta|goa|ahmedabad|jaipur|kochi|gurugram|gurgaon|noida|coimbatore|visakhapatnam)\b", re.IGNORECASE)
# Pages that list the events of one city. Pages of single events are left out, since their addresses do not have to match.
CITY_LIST = re.compile(r"(?:allevents\.in/([\w-]+)(?:/[\w-]+)?|eventbrite\.[a-z.]+/d/india--([\w-]+)(?:/[^?#]*)?|meetup\.com/find/in--([\w-]+)(?:/[^?#]*)?)/?(?:[?#].*)?$", re.IGNORECASE)
TOPICS = {"artificial-intelligence": r"\bai\b|artificial intelligence|machine learning", "music": r"\bmusic|concert|\bgigs?\b", "business": r"\bbusiness|startup|founder", "art": r"\barts?\b|exhibition"}


def cities_in(text: str) -> List[str]:
    """Indian cities named in a text, under their present names."""
    names = [m.lower().replace("-", " ") for m in CITIES.findall(text)]
    return list(dict.fromkeys(CITY_NAMES.get(n, n) for n in names))


def example_lists(task: str) -> str:
    """Addresses that list events, already filled in for this task, since models tend to copy examples as they are."""
    city = (cities_in(task) or ["mumbai"])[0].replace(" ", "-")
    topic = next((t for t, words in TOPICS.items() if re.search(words, task, re.IGNORECASE)), "technology")
    short = "ai" if topic == "artificial-intelligence" else topic
    return f"https://allevents.in/{'bangalore' if city == 'bengaluru' else city}/{topic}, https://www.eventbrite.com/d/india--{city}/{short}/ and https://www.meetup.com/find/in--{city}/{short}/"


def wrong_city(url: str, asked: str) -> str:
    """The city whose events this address lists, if the user asked only for other cities."""
    listed = CITY_LIST.search(url)
    there = cities_in(next(filter(None, listed.groups()))) if listed else []
    wanted = cities_in(asked)
    return there[0] if there and wanted and there[0] not in wanted else ""


def skip_menus(text: str) -> str:
    """Shops and portals start with long menus and filters, in short lines. Begin at the first real sentence or title."""
    at = 0
    for line in text.split("\n"):
        if len(line) >= 60:
            return text[at:]
        at += len(line) + 1
    return text


def short_link(url: str) -> str:
    """Long shop links are mostly tracking. Keep the address and the parts that say which page it is."""
    if len(url) <= 160:
        return url
    parts = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() in ("id", "pid", "p", "q", "v", "jk", "vjk", "k", "productid", "itemid")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), ""))


def about_events(task: str, before: Optional[bool] = None) -> bool:
    """`before` says whether the previous task was about events, for follow-ups such as "book the first one"."""
    return bool(ABOUT_EVENTS.search(task)) or bool(before and REFERS_BACK.search(task))


def merge(known: List[Dict[str, Any]], new: List[Dict[str, Any]], page: str = "") -> List[Dict[str, Any]]:
    """Add events, or fill in what was missing when a second page tells more about the same one."""
    result = [dict(e) for e in known]
    same_page = [e for e in result if page and e.get("page") == page]  # the page may be read several times
    batch = same_page[0]["batch"] if same_page else max((e.get("batch", 0) for e in result), default=0) + 1
    added = len(same_page)
    for event in new:
        same = next((e for e in result if e["name"].lower() == event["name"].lower() and e["source"] == event["source"]
                     and (not e["date"] or not event["date"] or e["date"] == event["date"])), None)
        if same:
            if event.get("price") is not None:
                same.update(price=event["price"], currency=event["currency"])
            same.update({k: event[k] for k in ("date", "city", "venue", "url") if event.get(k) and not same.get(k)})
        elif len(result) < MAX_EVENTS and added < MAX_PER_PAGE:
            added += 1
            result.append({"id": f"E{len(result) + 1}", **event, "batch": batch, "page": page})
    return result


def spread(events: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """At most `limit` events, taken evenly from all pages they came from, newest page first."""
    pages: Dict[int, List[Dict[str, Any]]] = {}
    for e in events:
        pages.setdefault(e.get("batch", 0), []).append(e)
    newest_first = [pages[b] for b in sorted(pages, reverse=True)]
    chosen = [e for turn in range(max(map(len, newest_first), default=0)) for page in newest_first for e in page[turn:turn + 1]][:limit]
    return sorted(chosen, key=lambda e: (-e.get("batch", 0), int(e["id"][1:])))


def fill_in(known: List[Dict[str, Any]], event_id: str, found: List[Dict[str, Any]], only_one: bool = False) -> List[Dict[str, Any]]:
    """Complete one event with what its own page says."""
    result = [dict(e) for e in known]
    event = next(e for e in result if e["id"] == event_id)
    detail = next((f for f in found if f["name"].lower() == event["name"].lower()), found[0] if only_one and len(found) == 1 else None)
    if detail:
        if detail["price"] is not None:
            event.update(price=detail["price"], currency=detail["currency"])
        event.update({k: detail[k] for k in ("date", "city", "venue") if detail[k] and not event[k]})
    return result


BUDGET = re.compile(r"\b(?:under|within|below|less than|up to|upto|at most|max(?:imum)?(?: of)?|budget(?: of| is)?)\s*(?:a budget of\s*)?(?:₹|rs\.?|inr)?\s*(\d[\d,]*)(k\b)?(?!\s*(?:km|min|hour|day|week|month|people|person|event|option|seat|ticket|gb|tb|kg|g\b|mg|inch|cm|year|minute|second|mile|calorie|%))", re.I)


def budget_in(task: str) -> Optional[float]:
    """The budget named in a task, such as "within ₹5,000"."""
    found = BUDGET.search(task)
    return float(found[1].replace(",", "")) * (1000 if found[2] else 1) if found else None


WANTS_EARLIEST = re.compile(r"\b(?:earliest|soonest)\b|\b(?:start|begin|happen|come|take|is|are)\w*\s+(?:place\s+)?(?:first|sooner|earlier|next)\b"
                            r"|\b(?:first|next)\s+(?:\w+\s+)?(?:event|concert|show|conference|meetup|workshop|festival)\b", re.I)


def wants_earliest(task: str) -> bool:
    """Whether the task asks what comes first, such as "which one starts first"."""
    return bool(WANTS_EARLIEST.search(task))


def by_date(events: List[Dict[str, Any]], today: str) -> List[List[Dict[str, Any]]]:
    """Upcoming events of each page, earliest first. The newest page comes first."""
    pages: Dict[int, List[Dict[str, Any]]] = {}
    for e in events:
        if e["date"] >= today:
            pages.setdefault(e.get("batch", 0), []).append(e)
    return [sorted(pages[b], key=lambda e: e["date"]) for b in sorted(pages, reverse=True)]


def named_in(events: List[Dict[str, Any]], answer: str) -> List[Dict[str, Any]]:
    """Events whose name is in the answer, however its dashes, quotes and spaces were written."""
    text = f" {_plain(answer)} "
    names = [(e, _plain(e["name"])) for e in events]
    return [e for e, name in names if name and (f" {name[:40]}" if len(name) > 40 else f" {name} ") in text]


def earlier_than_named(events: List[Dict[str, Any]], answer: str, today: str) -> List[Dict[str, Any]]:
    """Events that start before the earliest one the answer names from the same page, and that it leaves out."""
    missed = []
    for page in by_date(events, today):
        named = named_in(page, answer)
        if named:
            missed += [e for e in page if e["date"] < named[0]["date"]]
    return missed


def over_budget(events: List[Dict[str, Any]], budget: Optional[float]) -> List[Dict[str, Any]]:
    """Events that cost more than the whole budget even for one person."""
    return [e for e in events if budget and e["price"] is not None and e["currency"] == "INR" and e["price"] > budget]


def pick(events: List[Dict[str, Any]], ids: str) -> List[Dict[str, Any]]:
    """Events by their ids, given as "E1,E4". No ids means all of them."""
    wanted = re.findall(r"E\d+", (ids or "").upper())
    if not wanted:
        return events
    by_id = {e["id"]: e for e in events}
    missing = [i for i in wanted if i not in by_id]
    if missing:
        raise ValueError(f"No collected event has the id {', '.join(missing)}. Ids: {', '.join(by_id) or 'none yet'}.")
    return [by_id[i] for i in dict.fromkeys(wanted)]


def compare(events: List[Dict[str, Any]], people: int, budget: Optional[float], today: str) -> Dict[str, Any]:
    """Rank upcoming events by total cost. Unknown and foreign prices are listed apart instead of guessed."""
    rows, unknown, past, earliest = [], [], 0, {}
    for e in events:
        if e["date"] >= today and e["date"] < earliest.get(e["source"], {"date": "9999"})["date"]:
            earliest[e["source"]] = {"id": e["id"], "name": e["name"], "date": e["date"]}
    for e in events:
        if e["date"] and e["date"] < today:
            past += 1
        elif e["price"] is None or e["currency"] != "INR":
            unknown.append({"id": e["id"], "name": e["name"], "date": e["date"],
                            "price": "not shown" if e["price"] is None else f"{e['price']:g} {e['currency']}"})
        else:
            total = e["price"] * people
            row = {"id": e["id"], "name": e["name"], "date": e["date"] or "not shown", "city": e["city"], "price_each": e["price"], "total": total, "source": e["source"]}
            if budget is not None:
                row["within_budget"] = total <= budget
                row["left_over" if total <= budget else "over_by"] = abs(budget - total)
            rows.append(row)
    rows.sort(key=lambda r: (not r.get("within_budget", True), r["total"], r["date"]))
    first = dict(sorted(earliest.items(), key=lambda item: item[1]["date"])[:4])
    return {"earliest_on_each_website": first, "people": people, "budget": budget, "currency": "INR", "ranked": rows[:12], "price_unknown": unknown[:8], "past_events_left_out": past}


def budget_for(events: List[Dict[str, Any]], people: int, budget: float) -> Dict[str, Any]:
    unusable = [e["name"] for e in events if e["price"] is None or e["currency"] != "INR"]
    if unusable:
        raise ValueError(f"No rupee price is known for: {', '.join(unusable)}. Open the event's page to find it, or leave it out.")
    lines = [{"id": e["id"], "name": e["name"], "price_each": e["price"], "people": people, "total": e["price"] * people} for e in events]
    total = sum(line["total"] for line in lines)
    return {"lines": lines, "total": total, "budget": budget, "within_budget": total <= budget, "left_over": max(0, budget - total), "over_by": max(0, total - budget)}
