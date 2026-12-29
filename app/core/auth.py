"""Admin access check for endpoints that change data."""

import os
import secrets
from typing import Optional

from fastapi import Header, HTTPException


def require_admin(x_admin_key: Optional[str] = Header(default=None)) -> None:
    """Require the X-Admin-Key header to match ADMIN_API_KEY. Locked when no key is configured."""
    expected = os.getenv("ADMIN_API_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=403, detail="Admin actions are disabled. Set ADMIN_API_KEY on the server to enable them.")
    if not x_admin_key or not secrets.compare_digest(x_admin_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="A valid X-Admin-Key header is required.")
