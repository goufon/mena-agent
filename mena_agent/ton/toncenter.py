"""Toncenter v3 HTTP client: the only place that talks to the network.

What it guarantees to the rest of the code:
- every request has a timeout and our own User-Agent
  (Toncenter answers 403 to Python's default urllib agent);
- requests are spaced to stay under the rate limit
  (1 rps without a key, 10 rps with a free key);
- 429, 5xx and network errors are retried with growing pauses;
  if it still fails, ToncenterError is raised — never a partial answer;
- the API key never appears in errors or logs.

Docs: https://toncenter.com/api/v3/ , limits:
https://docs.ton.org/ecosystem/api/toncenter/rate-limit
"""

from __future__ import annotations

import os
import random
import time
from typing import Any

import httpx

BASE_URL = "https://toncenter.com/api/v3"
USER_AGENT = "mena-agent/0.1"


class ToncenterError(RuntimeError):
    """Toncenter did not give a usable answer. The message never contains the API key."""


class ToncenterClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = BASE_URL,
        timeout: float = 20.0,
        max_attempts: int = 4,
        transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
    ) -> None:
        if api_key is None:
            api_key = os.environ.get("TONCENTER_API_KEY") or None
        headers = {"User-Agent": USER_AGENT}
        if api_key:
            headers["X-API-Key"] = api_key
        # Slightly below the documented limits to leave room for clock jitter.
        self._min_interval = 0.11 if api_key else 1.05
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._last_request = 0.0
        self._http = httpx.Client(base_url=base_url, headers=headers, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ToncenterClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get(self, path: str, params: list[tuple[str, Any]] | dict[str, Any] | None = None) -> dict:
        """GET with retries. Use a list of tuples to repeat a parameter (address=a&address=b)."""
        return self._request("GET", path, params=params)

    def post(self, path: str, body: dict) -> dict:
        return self._request("POST", path, json=body)

    def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        last_problem = ""
        for attempt in range(1, self._max_attempts + 1):
            self._wait_for_slot()
            try:
                response = self._http.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                last_problem = f"network error: {type(exc).__name__}"
            else:
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise ToncenterError(f"{path}: response is not JSON") from exc
                if response.status_code == 429 or response.status_code >= 500:
                    last_problem = f"HTTP {response.status_code}"
                    retry_after = _retry_after_seconds(response)
                    if retry_after is not None and attempt < self._max_attempts:
                        self._sleep(retry_after + random.uniform(0.0, 0.25))
                        continue
                else:
                    # 4xx other than 429: retrying will not help.
                    raise ToncenterError(f"{path}: HTTP {response.status_code}: {_error_text(response)}")
            if attempt < self._max_attempts:
                base_wait = min(2 ** attempt, 20)
                self._sleep(base_wait * random.uniform(0.5, 1.0))
        raise ToncenterError(f"{path}: gave up after {self._max_attempts} attempts ({last_problem})")

    def _wait_for_slot(self) -> None:
        pause = self._min_interval - (time.monotonic() - self._last_request)
        if pause > 0:
            self._sleep(pause)
        self._last_request = time.monotonic()


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return min(max(float(value), 0.0), 60.0)
    except ValueError:
        return None


def _error_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        return str(body.get("error") or body.get("detail") or body)[:200]
    return str(body)[:200]
