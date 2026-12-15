"""Tool "wallet portfolio" (Stage 1, Step 1.2).

Full asset inventory of a TON wallet in one read-only call:
GRAM balance, verified Tonkeeper jettons (spam airdrops separated), all owned &
on-sale NFTs/gifts with exact listing prices and local GiftStore floor guides,
plus honest partial/complete GRAM valuation.
"""

from __future__ import annotations

from mena_agent.registry import load as load_registry
from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.offer.fetch import GIFT_FLOOR_SAMPLE

from .analyze import analyze
from .card import card
from .fetch import MAX_GIFT_FLOORS, collect
from .present import concise

FORMATS = ("concise", "detailed")


def get_portfolio(
    address: str,
    *,
    response_format: str = "concise",
    include_floors: bool = True,
    max_gift_floors: int = MAX_GIFT_FLOORS,
    gift_floor_sample: int = GIFT_FLOOR_SAMPLE,
    client: ToncenterClient | None = None,
    store: GiftStore | None = None,
    now: int | None = None,
) -> dict:
    """Inspect a TON wallet's full asset portfolio. Read-only, 100% Toncenter + local GiftStore."""
    if response_format not in FORMATS:
        return {"complete": False, "errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    try:
        wallet_addr = normalize(address)
    except AddressError as exc:
        return {"complete": False, "errors": [f"неверный адрес кошелька: {exc}"]}

    own_client = client is None
    client = client or ToncenterClient()
    registry = load_registry()
    try:
        bundle = collect(
            client,
            wallet_addr,
            registry,
            include_floors=include_floors,
            max_gift_floors=max_gift_floors,
            gift_floor_sample=gift_floor_sample,
            store=store,
            now=now,
        )
    finally:
        if own_client:
            client.close()

    result = analyze(bundle, registry)
    return concise(result) if response_format == "concise" else result


__all__ = ["analyze", "card", "collect", "concise", "get_portfolio"]
