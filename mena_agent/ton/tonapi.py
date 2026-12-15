"""TonAPI client — second, independent indexer, used ONLY for cross-checks.

Built on the same HTTP client as Toncenter (timeouts, spacing, retries),
but with an explicitly empty key: the Toncenter key must never be sent
to another company's API. Without a key TonAPI allows ~1 request/s.
"""

from __future__ import annotations

from mena_agent.ton.toncenter import ToncenterClient

TONAPI_URL = "https://tonapi.io/v2"


def tonapi_client(**kwargs) -> ToncenterClient:
    return ToncenterClient(api_key="", base_url=TONAPI_URL, max_attempts=6, **kwargs)
