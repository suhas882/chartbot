"""Tool-calling chat client for Groq, Gemini or Ollama, all through their OpenAI-compatible APIs."""

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List

from app.config import DEFAULT_LLM_MODEL, OLLAMA_HOST


class ModelUnavailable(Exception):
    """The model could not answer. The message never contains the API key."""

    def __init__(self, message: str, reason: str = "did not give a usable answer"):
        super().__init__(message)
        self.reason = reason  # short explanation that is safe to show in the chat


HTTP_REASONS = {
    400: "rejected the request or API key",
    401: "rejected the API key",
    403: "refused access for this API key",
    404: "does not offer this model",
    429: "has reached its usage limit",
}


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
            clients.append(cls("Groq", "https://api.groq.com/openai/v1/chat/completions",
                               os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), groq))
        if choice in ("auto", "gemini") and gemini:
            # Low thinking keeps chat responsive: Gemini's default level took over 25 seconds per step.
            models = [os.getenv("GEMINI_MODEL", "gemini-helium"), os.getenv("GEMINI_BACKUP_MODEL", "gemini-3.8-flash")]
            for model in dict.fromkeys(m for m in models if m):
                clients.append(cls("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                                   model, gemini, os.getenv("GEMINI_THINKING", "low")))
        if choice == "ollama":
            clients.append(cls("Ollama", f"{OLLAMA_HOST}/v1/chat/completions", DEFAULT_LLM_MODEL))
        return clients

    @property
    def is_cloud(self) -> bool:
        return self.provider != "Ollama"

    def chat(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], timeout: float = 25) -> Dict[str, Any]:
        """Return the assistant message, which holds either content or tool_calls."""
        headers = {"Content-Type": "application/json", "User-Agent": "event-assistant/1.0"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = {"model": self.model, "messages": messages, "tools": tools, "tool_choice": "auto", "temperature": 0.2}
        if self._reasoning_effort:
            body["reasoning_effort"] = self._reasoning_effort
        request = urllib.request.Request(self._url, data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            raise ModelUnavailable(f"{self.provider} returned HTTP {e.code}", HTTP_REASONS.get(e.code, "had a server problem")) from None
        except OSError as e:
            # urllib raises a bare timeout while reading, and wraps one that happens while connecting.
            timed_out = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
            raise ModelUnavailable(
                f"{self.provider} request failed ({type(e).__name__})",
                "took too long to answer" if timed_out else "could not be reached") from None
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ModelUnavailable(f"{self.provider} request failed ({type(e).__name__})") from None
