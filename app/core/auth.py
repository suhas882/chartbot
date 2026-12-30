"""Admin access check for endpoints that change data."""

import os
import secrets
import time
from typing import Optional

from fastapi import Header, HTTPException


MIN_AGENT_CODE = 8  # shorter codes can be guessed, so they do not count


def agent_code() -> str:
    """The code that lets people give the agent any website task on a public server. Empty when that is switched off."""
    code = os.getenv("AGENT_ACCESS_CODE", "").strip()
    return code if len(code) >= MIN_AGENT_CODE else ""


def knows_agent_code(given: Optional[str]) -> bool:
    """Whether the right code was sent. A wrong one is an error, and slow, so that guessing takes too long."""
    if not given or not agent_code():
        return False
    if not secrets.compare_digest(given.strip().encode(), agent_code().encode()):
        time.sleep(1)
        raise HTTPException(status_code=401, detail="That access code is not right.")
    return True


def require_admin(x_admin_key: Optional[str] = Header(default=None)) -> None:
    """Require the X-Admin-Key header to match ADMIN_API_KEY. Locked when no key is configured."""
    expected = os.getenv("ADMIN_API_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=403, detail="Admin actions are disabled. Set ADMIN_API_KEY on the server to enable them.")
    if not x_admin_key or not secrets.compare_digest(x_admin_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="A valid X-Admin-Key header is required.")
