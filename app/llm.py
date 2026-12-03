"""Model switch with resilience.

Primary providers: Gemini (default) or Claude. A request can also name a
*backup* provider with a free tier (Groq, OpenRouter or Cerebras, all
OpenAI-compatible). The agent then tries, in order:

  1. the chosen model, retried on transient errors (503 overload, 429, timeouts)
  2. other Gemini models (``GEMINI_FALLBACK_MODELS``) - covers a bad or retired id
  3. the backup provider's model

``list_models`` asks each provider which models the user's key can actually
call, so the UI offers a real list instead of guessed ids.

Keys come from the client (or the user's encrypted saved credentials) and are
only held in the chat-model objects for the duration of a request.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import httpx
from langchain_core.language_models import BaseChatModel

PROVIDERS = ("gemini", "claude", "offline")
BACKUP_PROVIDERS = {
    # free tiers, no card (verify limits on each provider's pricing page)
    "groq": {"base_url": "https://api.groq.com/openai/v1", "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1",
                   "model": os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free")},
    "cerebras": {"base_url": "https://api.cerebras.ai/v1", "model": os.getenv("CEREBRAS_MODEL", "gpt-oss-120b")},
}
DEFAULT_MODELS = {
    "gemini": os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
    "claude": os.getenv("CLAUDE_MODEL", "claude-opus-5-5"),
    "offline": "deterministic-templates",
    **{k: v["model"] for k, v in BACKUP_PROVIDERS.items()},
}
GEMINI_FALLBACK_MODELS = [m.strip() for m in os.getenv(
    "GEMINI_FALLBACK_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite").split(",") if m.strip()]


class MissingAPIKey(ValueError):
    pass


@dataclass(frozen=True)
class LLMChoice:
    provider: str = os.getenv("LLM_PROVIDER", "gemini")
    model: str | None = None

    @property
    def model_id(self) -> str:
        return self.model or DEFAULT_MODELS[self.provider]


def _gemini(model: str, key: str) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    # retries=0: retrying is done once, uniformly, by ResilientLLM
    return ChatGoogleGenerativeAI(model=model, api_key=key, temperature=0.2, retries=0, timeout=60)


def _openai_compat(provider: str, model: str, key: str) -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(model=model, base_url=BACKUP_PROVIDERS[provider]["base_url"], api_key=key,
                      temperature=0.2, timeout=60, max_retries=0)


def make_one(provider: str, model: str | None, key: str | None) -> BaseChatModel:
    if not key:
        raise MissingAPIKey(f"{provider} needs an API key (add it in Settings)")
    model = model or DEFAULT_MODELS[provider]
    if provider == "gemini":
        return _gemini(model, key)
    if provider == "claude":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(model=model, api_key=key, max_tokens=2048, max_retries=0, timeout=60)
    if provider in BACKUP_PROVIDERS:
        return _openai_compat(provider, model, key)
    raise ValueError(f"unknown provider {provider}")


@dataclass
class ResilientLLM:
    """A primary model plus ordered fallbacks; ``bind_tools`` returns one runnable."""

    candidates: list[tuple[str, BaseChatModel]] = field(default_factory=list)  # (label, model)

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.candidates]

    def bind_tools(self, tools):
        bound = [m.bind_tools(tools).with_retry(stop_after_attempt=2, wait_exponential_jitter=True)
                 for _, m in self.candidates]
        first, rest = bound[0], bound[1:]
        return first.with_fallbacks(rest) if rest else first


def make_llm(choice: LLMChoice, api_key: str | None, backup: LLMChoice | None = None,
             backup_key: str | None = None) -> ResilientLLM | None:
    """Return a resilient model chain, or ``None`` for offline mode."""
    if choice.provider not in PROVIDERS and choice.provider not in BACKUP_PROVIDERS:
        raise ValueError(f"provider must be one of {PROVIDERS + tuple(BACKUP_PROVIDERS)}")
    if choice.provider == "offline":
        return None
    chain: list[tuple[str, BaseChatModel]] = []
    if api_key:
        chain.append((f"{choice.provider}:{choice.model_id}", make_one(choice.provider, choice.model_id, api_key)))
        if choice.provider == "gemini":
            for m in GEMINI_FALLBACK_MODELS:
                if m != choice.model_id:
                    chain.append((f"gemini:{m}", _gemini(m, api_key)))
    if backup and backup.provider in BACKUP_PROVIDERS and backup_key:
        chain.append((f"{backup.provider}:{backup.model_id}", make_one(backup.provider, backup.model_id, backup_key)))
    if not chain:
        raise MissingAPIKey(f"{choice.provider} needs an API key (add it in Settings, or add a free backup model)")
    return ResilientLLM(chain)


async def list_models(provider: str, key: str) -> list[dict]:
    """Models this key can call, from the provider's own listing endpoint."""
    async with httpx.AsyncClient(timeout=20) as c:
        if provider == "gemini":
            out, token = [], None
            for _ in range(5):
                r = await c.get("https://generativelanguage.googleapis.com/v1beta/models",
                                params={"pageSize": 1000, **({"pageToken": token} if token else {})},
                                headers={"x-goog-api-key": key})
                r.raise_for_status()
                d = r.json()
                out += [{"id": m["name"].removeprefix("models/"), "name": m.get("displayName", "")}
                        for m in d.get("models", [])
                        if "generateContent" in m.get("supportedGenerationMethods", [])
                        and "gemini" in m["name"] and "embedding" not in m["name"]
                        and "image" not in m["name"] and "tts" not in m["name"]]
                token = d.get("nextPageToken")
                if not token:
                    break
            return sorted(out, key=lambda m: m["id"], reverse=True)
        if provider == "claude":
            r = await c.get("https://api.anthropic.com/v1/models", params={"limit": 100},
                            headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            r.raise_for_status()
            return [{"id": m["id"], "name": m.get("display_name", "")} for m in r.json().get("data", [])]
        if provider in BACKUP_PROVIDERS:
            r = await c.get(BACKUP_PROVIDERS[provider]["base_url"] + "/models",
                            headers={"Authorization": f"Bearer {key}"})
            r.raise_for_status()
            models = r.json().get("data", [])
            if provider == "openrouter":  # only the free ones that can call tools
                models = [m for m in models if m["id"].endswith(":free")
                          and "tools" in (m.get("supported_parameters") or [])]
            return sorted(({"id": m["id"], "name": m.get("name", "")} for m in models), key=lambda m: m["id"])
    raise ValueError(f"unknown provider {provider}")


def describe_error(e: Exception) -> str:
    """Short, human message for the phone instead of a raw provider dump."""
    s = str(e)
    if "503" in s or "UNAVAILABLE" in s or "overloaded" in s.lower():
        return "the model is overloaded (503)"
    if "429" in s or "RESOURCE_EXHAUSTED" in s or "rate limit" in s.lower():
        return "rate limit / free quota reached (429)"
    if "404" in s or "NOT_FOUND" in s or "not found" in s.lower():
        return "model id not found (404) - pick one from the model list in Settings"
    if "401" in s or "403" in s or "API key not valid" in s or "PERMISSION_DENIED" in s:
        return "the API key was rejected (401/403)"
    return f"{type(e).__name__}: {s[:160]}"
