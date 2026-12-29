"""Tool-calling chat client for Groq, Gemini or Ollama, all through their OpenAI-compatible APIs."""

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List

from app.config import DEFAULT_LLM_MODEL, OLLAMA_HOST


class ModelUnavailable(Exception):
    """The model could not answer. The message never contains the API key."""


class ToolCallingClient:
    def __init__(self, provider: str, url: str, model: str, api_key: str = ""):
        self.provider = provider
        self.model = model
        self._url = url
        self._api_key = api_key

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
            clients.append(cls("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                               os.getenv("GEMINI_MODEL", "gemini-helium"), gemini))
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
        request = urllib.request.Request(self._url, data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            raise ModelUnavailable(f"{self.provider} returned HTTP {e.code}") from None
        except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
            raise ModelUnavailable(f"{self.provider} request failed ({type(e).__name__})") from None
