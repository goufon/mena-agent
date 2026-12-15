"""One call to the model over an OpenAI-compatible chat API.

Groq, DeepSeek and local servers speak this format, so changing provider means
changing LLM_BASE_URL, LLM_API_KEY_ENV and AGENT_MODEL, not the loop. The key is
read from the environment and goes only into a request header.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import NamedTuple

import httpx

BASE_URL = "https://api.groq.com/openai/v1"
KEY_ENV = "GROQ_API_KEY"
# ADR-0065 (2026-11-08): on the same 25 questions gpt-oss-120b made 1 real mistake, Qwen 2,
# and Qwen's Russian is broken. The fallback is in preview at Groq: it may disappear too.
MODEL = "openai/gpt-oss-120b"
FALLBACK_MODEL = "qwen/qwen3.8-27b"


@dataclass(frozen=True)
class Profile:
    """One provider + one model. A profile serves users only after it passed the eval set (ADR-0066)."""
    name: str
    base_url: str
    key_env: str
    model: str
    extra: dict = field(default_factory=dict)  # provider-only request fields
    max_tokens_field: str = "max_completion_tokens"
    max_tokens: int = 900  # Groq free plan reserves the cap per minute; reasoning models elsewhere need more


_GROQ = "https://api.groq.com/openai/v1"
_OPENROUTER = "https://openrouter.ai/api/v1"
_NVIDIA = "https://integrate.api.nvidia.com/v1"
PROFILES = {p.name: p for p in (
    Profile("groq-gpt-oss", _GROQ, "GROQ_API_KEY", MODEL, {"reasoning_format": "parsed"}),
    Profile("groq-qwen", _GROQ, "GROQ_API_KEY", FALLBACK_MODEL, {"reasoning_format": "parsed"}),
    # candidates (2026-11-09): call the tool correctly on one probe; not admitted until the eval set says so
    Profile("openrouter-nemotron-ultra", _OPENROUTER, "OPENROUTER_API_KEY", "nvidia/nemotron-3-ultra-550b-a55b:free", max_tokens=2000),
    Profile("openrouter-nemotron-super", _OPENROUTER, "OPENROUTER_API_KEY", "nvidia/nemotron-3.5-super-vl:free", max_tokens=2000),
    Profile("nvidia-mistral-large", _NVIDIA, "NVIDIA_API_KEY", "mistralai/mistral-large-4-1t-a52b", max_tokens_field="max_tokens", max_tokens=2000),
    Profile("nvidia-nemotron-lightning", _NVIDIA, "NVIDIA_API_KEY", "nvidia/nemotron-3.5-lightning-30b-a3b",
            max_tokens_field="max_tokens", max_tokens=2000),
    Profile("nvidia-nemotron-ultra", _NVIDIA, "NVIDIA_API_KEY", "nvidia/nemotron-3-ultra-550b-a55b", max_tokens_field="max_tokens", max_tokens=2000),
)}
DEFAULT_CHAIN = ("groq-gpt-oss", "groq-qwen")  # admitted profiles, in order; AGENT_PROFILES overrides
MAX_OUTPUT_TOKENS = 900  # free plan: 1000 output tokens per minute and the cap is reserved; ~100 left for the tool-call step
MAX_RATE_WAIT = 65  # seconds; the free plan counts tokens per minute
RETRIES = 4


class LLMError(RuntimeError):
    """The model could not answer. The message holds no secrets and is safe to show."""


class Reply(NamedTuple):
    content: str | None
    tool_calls: list[dict]  # [{"id", "name", "arguments": raw JSON string}]
    finish_reason: str
    usage: dict  # {"input", "output", "cached"}: cached is part of input that the provider served from its cache
    model: str
    reasoning: str | None  # kept in the trace, never sent back to the model
    provider: str = ""  # profile name: which provider answered, for traces and eval rows


class Client:
    """Talks to the first profile of a chain; on a long rate limit or a missing model, moves on."""

    def __init__(self, *, profile: str | None = None, chain: list[str] | None = None,
                 model: str | None = None, fallback: str | None = FALLBACK_MODEL,
                 base_url: str | None = None, key_env: str | None = None,
                 http: httpx.Client | None = None, sleep=time.sleep):
        if model or base_url or key_env or os.environ.get("AGENT_MODEL"):  # one provider, given by hand
            base = Profile("custom", (base_url or os.environ.get("LLM_BASE_URL") or BASE_URL).rstrip("/"),
                           key_env or os.environ.get("LLM_API_KEY_ENV") or KEY_ENV,
                           model or os.environ.get("AGENT_MODEL") or MODEL, {"reasoning_format": "parsed"})
            profiles = [base] + ([Profile("custom-fallback", base.base_url, base.key_env, fallback, base.extra)] if fallback else [])
        else:
            names = [profile] if profile else (chain or (os.environ.get("AGENT_PROFILES") or ",".join(DEFAULT_CHAIN)).split(","))
            unknown = [n for n in names if n not in PROFILES]
            if unknown:
                raise LLMError(f"нет такого профиля модели: {', '.join(unknown)}")
            profiles = [PROFILES[n] for n in names]
        if not os.environ.get(profiles[0].key_env):
            raise LLMError(f"в окружении нет ключа {profiles[0].key_env}")
        self._chain = [p for p in profiles if os.environ.get(p.key_env)]  # a profile without a key is skipped
        self._http = http or httpx.Client(timeout=90)
        self._sleep = sleep

    @property
    def profile(self) -> Profile:
        return self._chain[0]

    @property
    def model(self) -> str:
        return self.profile.model

    def close(self) -> None:
        self._http.close()

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        while True:
            try:
                return self._chat_one(messages, tools)
            except _MoveOn as exc:
                if len(self._chain) == 1:
                    raise LLMError(str(exc)) from None
                self._chain.pop(0)

    def _chat_one(self, messages: list[dict], tools: list[dict]) -> Reply:
        response = self._post(messages, tools)
        for _ in range(RETRIES):
            if _error(response).get("code") == "tool_use_failed":  # the model wrote a broken call; it is random
                pass
            elif response.status_code in (429, 503):  # 429: our limit, 503: the provider is overloaded
                wait = _retry_after(response)
                if wait > MAX_RATE_WAIT:
                    raise _MoveOn(f"лимит провайдера: ждать {wait:.0f} с")
                self._sleep(wait)
            else:
                break
            response = self._post(messages, tools)
        if _model_gone(response):
            raise _MoveOn(_describe(response))
        if response.status_code != 200:
            raise LLMError(_describe(response))
        return _parse(response.json(), self.model)._replace(provider=self.profile.name)

    def _post(self, messages: list[dict], tools: list[dict]) -> httpx.Response:
        p = self.profile
        body = {"model": p.model, "messages": messages, "tools": tools, "tool_choice": "auto",
                p.max_tokens_field: p.max_tokens, **p.extra}
        try:
            return self._http.post(f"{p.base_url}/chat/completions", json=body,
                                   headers={"Authorization": f"Bearer {os.environ[p.key_env]}"})
        except httpx.HTTPError as exc:
            raise LLMError(f"нет связи с моделью: {type(exc).__name__}") from exc


class _MoveOn(Exception):
    """This profile cannot answer now (long rate limit, model gone): try the next one."""


# no-break, narrow, thin and other fixed-width spaces: gpt-oss puts them inside labels («[Владелец\u202f2]»),
# and then code neither finds the label nor tells its number from a fact (trial 2026-11-20)
_ODD_SPACES = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]")


def _plain(text: str | None) -> str | None:
    return _ODD_SPACES.sub(" ", text) if text else text


def _parse(data: dict, model: str) -> Reply:
    try:
        choice = data["choices"][0]
        message = choice["message"]
        calls = [{"id": c["id"], "name": c["function"]["name"], "arguments": c["function"]["arguments"]}
                 for c in message.get("tool_calls") or []]
        usage = data.get("usage") or {}
        return Reply(_plain(message.get("content")), calls, choice.get("finish_reason") or "",
                     {"input": usage.get("prompt_tokens", 0), "output": usage.get("completion_tokens", 0),
                      # Groq: cached input does not count toward the rate limit — measured, not assumed (2026-11-10)
                      "cached": (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0},
                     model, message.get("reasoning"))
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"непонятный ответ модели: {exc!r}") from exc


def _retry_after(response: httpx.Response) -> float:
    try:
        return max(float(response.headers.get("retry-after", "10")), 1.0)
    except ValueError:
        return 10.0


def _error(response: httpx.Response) -> dict:
    try:
        return json.loads(response.text).get("error") or {}
    except (ValueError, AttributeError):
        return {}


def _model_gone(response: httpx.Response) -> bool:
    error = _error(response)
    return response.status_code == 404 or error.get("code") in ("model_not_found", "model_decommissioned")


def _describe(response: httpx.Response) -> str:
    error = _error(response)
    detail = error.get("failed_generation") or error.get("message") or ""
    return f"модель ответила {response.status_code}: {error.get('code') or ''} {str(detail)[:200]}".strip()
