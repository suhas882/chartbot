"""
Decides which browser actions run, which wait for the user, and which are never done.
These are fixed rules on what is really on the page, so neither the model nor a website can talk its way past them.
"""

import re
from typing import Any, Dict, NamedTuple

ALLOW, ASK, REFUSE = "allow", "ask", "refuse"


class Decision(NamedTuple):
    verdict: str
    reason: str = ""


# Words on a button or short link that mean something happens beyond reading.
CONSEQUENTIAL = re.compile(
    r"\b(?:book|buy|purchase|reserve|reservation|order|check\s?out|pay|payment|confirm|submit|send|post|publish|register|rsvp|"
    r"sign\s?up|join|subscribe|unsubscribe|apply|donate|transfer|delete|remove|cancel|accept|agree|allow|add to (?:cart|basket|bag)|"
    r"get tickets?|continue to payment|follow|message|contact|share|download|install)\b", re.IGNORECASE)
PAYING = re.compile(r"\b(?:pay|payment|place (?:your )?order|donate|transfer|complete purchase)\b", re.IGNORECASE)
SIGN_IN = re.compile(r"\b(?:log\s?in|sign\s?in|continue with (?:google|facebook|apple|email|phone))\b", re.IGNORECASE)
SENSITIVE_FIELD = re.compile(
    r"passw|passcode|\bpin\b|\botp\b|one.?time|verification code|card.?(?:number|no)|\bcvv\b|\bcvc\b|expiry|expiration|"
    r"\biban\b|account.?number|routing|\bupi\b|aadhaa?r|\bpan\b|passport|\bssn\b|social security|cc-|captcha", re.IGNORECASE)


def _described(element: Dict[str, Any]) -> str:
    return " ".join(str(element.get(key) or "") for key in ("name", "field", "autocomplete", "type"))


def check_typing(element: Dict[str, Any], submit: bool) -> Decision:
    if element.get("type") == "password" or SENSITIVE_FIELD.search(_described(element)):
        return Decision(REFUSE, "Passwords, codes, card, bank and identity details are never typed by the agent.")
    if submit and not element.get("search"):
        return Decision(ASK, "This submits a form.")
    return Decision(ALLOW)


def check_click(element: Dict[str, Any], own_site: bool) -> Decision:
    name, link = (element.get("name") or "").strip(), element.get("role") == "link"
    if SIGN_IN.search(name) and len(name) < 60:
        return Decision(REFUSE, "The agent does not sign in to accounts.")
    if element.get("search") and element.get("submits"):
        return Decision(ALLOW)
    # A long link is usually an event title, which may contain any of these words.
    if CONSEQUENTIAL.search(name) and not (link and len(name) > 40):
        if PAYING.search(name) and not own_site:
            return Decision(REFUSE, "The agent does not pay on other websites. The user can do that themselves.")
        return Decision(ASK, "This may book, pay, send or change something.")
    if element.get("submits"):
        return Decision(ASK, "This submits a form.")
    if not name:
        return Decision(ASK, "This control has no readable name, so its effect is unknown.")
    return Decision(ALLOW)


# In a window the user gave the agent control of, these steps need no further question, because the user takes over at the payment.
TOWARDS_PAYMENT = re.compile(
    r"(?:book|buy|get|select|choose|find|reserve)(?: (?:now|tickets?|seats?|your|my|a|the)){0,3}|add to (?:cart|basket|bag)|"
    r"(?:(?:proceed|continue|go) )?(?:to )?(?:check\s?out|payment)", re.IGNORECASE)
PAY_BUTTON = re.compile(r"\s*(?:pay\b(?!\s?(?:ment|pal))|place (?:your |my )?order|complete (?:your |my )?(?:purchase|payment|order|booking)|make payment|confirm (?:and|&) pay)", re.IGNORECASE)
CARD_FIELD = re.compile(r"card.?(?:number|no\b)|\bcvv\b|\bcvc\b|cc-(?:number|csc)|\bupi id\b", re.IGNORECASE)


def leads_to_payment(element: Dict[str, Any]) -> bool:
    """A step before the payment that sends no form."""
    return not element.get("submits") and bool(TOWARDS_PAYMENT.fullmatch((element.get("name") or "").strip()))


def at_payment(page: Dict[str, Any]) -> bool:
    """Whether the next thing to do on this page is paying."""
    return any(e.get("role") != "link" and (PAY_BUTTON.match(e.get("name") or "") or e.get("role") == "textbox" and CARD_FIELD.search(_described(e)))
               for e in page["elements"])


HUMAN_CHECK = re.compile(
    r"verify (?:that )?you(?:'|’)?(?: a)?re (?:a )?human|are you a robot|not a robot|solve the challenge below|unusual traffic|checking your browser|"
    r"security check|just a moment|press (?:and|&) hold|enable javascript and cookies to continue|access denied|attention required",
    re.IGNORECASE)
