"""One small HTTP helper for exchange APIs: a timeout, and errors as text, not exceptions."""

from __future__ import annotations

import httpx

TIMEOUT = 10.0


def new_client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": "mena-agent"})


def fetch(client: httpx.Client | None, method: str, url: str, **kwargs) -> bytes:
    """Body of a 2xx answer; raises httpx.HTTPError otherwise."""
    own = client is None
    client = client or new_client()
    try:
        response = client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.content
    finally:
        if own:
            client.close()


def error_text(source: str, exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{source} не ответил: HTTP {exc.response.status_code}"
    return f"{source} не ответил: {type(exc).__name__}"
