"""Tool-calling chat client for Groq, Gemini or Ollama, all through their OpenAI-compatible APIs."""

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from app.config import DEFAULT_LLM_MODEL, OLLAMA_HOST


class ModelUnavailable(Exception):
    """The model could not answer. The message never contains the API key."""

    def __init__(self, message: str, reason: str = "did not give a usable answer",
                 retry_after: float = 60):
        super().__init__(message)
        self.reason = reason  # short explanation that is safe to show in the chat
        self.retry_after = retry_after  # seconds to leave this model alone


HTTP_REASONS = {
    400: "rejected the request or API key",
    401: "rejected the API key",
    403: "refused access for this API key",
    404: "does not offer this model",
    429: "is at its usage limit",
}


def _retry_after(header: Optional[str]) -> float:
    """How long the provider asked us to wait. A daily limit can take much longer than a minute, up to an hour is believed."""
    try:
        return min(3600.0, max(1.0, float(header)))
    except (TypeError, ValueError):
        return 60.0


class ToolCallingClient:
    def __init__(self, provider: str, url: str, model: str, api_key: str = "", reasoning_effort: str = ""):
        self.provider = provider
        self.model = model
        self._url = url
        self._api_key = api_key
        self._reasoning_effort = reasoning_effort

    @classmethod
    def all_from_env(cls) -> List["ToolCallingClient"]:
        """Models to try in order, from AGENT_PROVIDER and the keys that are set. Empty means no agent model."""
        groq = os.getenv("GROQ_API_KEY", "").strip()
        gemini = os.getenv("GEMINI_API_KEY", "").strip()
        clients = []
        choice = os.getenv("AGENT_PROVIDER", "auto").strip().lower()
        if choice in ("auto", "groq") and groq:
            # The second model takes over when the first reaches its per-minute limit.
            models = [os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), os.getenv("GROQ_BACKUP_MODEL", "openai/gpt-oss-20b")]
            for model in dict.fromkeys(m for m in models if m):
                clients.append(cls("Groq", "https://api.groq.com/openai/v1/chat/completions", model, groq))
        if choice in ("auto", "gemini") and gemini:
            # Low-latency models with low thinking: larger ones took 25 seconds or more per step on the live site.
            models = [os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"), os.getenv("GEMINI_BACKUP_MODEL", "gemini-3.6-flash")]
            for model in dict.fromkeys(m for m in models if m):
                clients.append(cls("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                                   model, gemini, os.getenv("GEMINI_THINKING", "low")))
        if choice == "ollama":
            clients.append(cls("Ollama", f"{OLLAMA_HOST}/v1/chat/completions", DEFAULT_LLM_MODEL))
        return clients

    @property
    def is_cloud(self) -> bool:
        return self.provider != "Ollama"

    def chat(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], timeout: float = 10) -> Dict[str, Any]:
        """Return the assistant message, which holds either content or tool_calls."""
        headers = {"Content-Type": "application/json", "User-Agent": "event-assistant/1.0"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = {"model": self.model, "messages": messages, **({"tools": tools, "tool_choice": "auto"} if tools else {"max_tokens": 700})}
        if self.provider != "Gemini":  # newer Gemini models do not take sampling settings
            body["temperature"] = 0.2
        if self._reasoning_effort:
            body["reasoning_effort"] = self._reasoning_effort
        request = urllib.request.Request(self._url, data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            # Google names the cause, such as UNAVAILABLE or INTERNAL. Only that word is kept from the body.
            body = e.read(5000)
            status = re.search(rb'"status":\s*"([A-Z_]+)"', body)
            detail = f" {status.group(1).decode()}" if status else ""
            reason = HTTP_REASONS.get(e.code, "had a server problem")
            if e.code == 429 and re.search(rb"per[ _-]?day|\b[RT]PD\b", body, re.IGNORECASE):
                reason = "has used up its allowance for today"
            raise ModelUnavailable(f"{self.provider} returned HTTP {e.code}{detail}", reason,
                                   _retry_after(e.headers.get("Retry-After"))) from None
        except OSError as e:
            # urllib raises a bare timeout while reading, and wraps one that happens while connecting.
            timed_out = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
            raise ModelUnavailable(
                f"{self.provider} request failed ({type(e).__name__})",
                "took too long to answer" if timed_out else "could not be reached") from None
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ModelUnavailable(f"{self.provider} request failed ({type(e).__name__})") from None
