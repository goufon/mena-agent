"""Tool "NFT history" (spec: docs/specs/01-nft-history.md).

Input: one NFT address from the dialog. Output: facts computed by code —
owners, deals with marketplace, signals, collection checks — plus a
separate block of untrusted text. The model explains; code counts.

Layers:
- fetch.collect: talks to Toncenter, returns a raw bundle;
- analyze.analyze: pure function bundle -> facts (tested on fixtures); a thin
  assembly of the shared layers: translator mena_agent.chain.toncenter and
  detectors mena_agent.detectors (system-map § 3.4);
- present.concise: short shape for the model (detailed = analyze output);
- this module: validates the address and ties the parts together.
"""

from __future__ import annotations

import json
import sys

from mena_agent.registry import load as load_registry
from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient

from .analyze import analyze
from .fetch import collect
from .present import concise

FORMATS = ("concise", "detailed")


def get_nft_history(
    address: str, *, response_format: str = "concise", client: ToncenterClient | None = None
) -> dict:
    """Facts about one NFT. Invalid address -> {"errors": [...]} without any network call.

    response_format: "concise" (default, for the model) or "detailed" (everything).
    """
    if response_format not in FORMATS:
        return {"address": None, "complete": False,
                "errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    try:
        nft = normalize(address)
    except AddressError as exc:
        return {"address": None, "complete": False, "errors": [f"invalid address: {exc}"]}

    own_client = client is None
    client = client or ToncenterClient()
    registry = load_registry()
    try:
        bundle = collect(client, nft)
        result = analyze(bundle, registry)
        _attach_local_gift_guide(result, nft, registry, client=client)
    finally:
        if own_client:
            client.close()
    return result if response_format == "detailed" else concise(result)


def _attach_local_gift_guide(result: dict, nft: str, registry, *, client: ToncenterClient | None = None) -> None:
    """Attach local listing-index price guide for Telegram gifts with automatic 60s TTL
    on-demand incremental refresh (0ms when fresh, ~0.5–2s when stale; no cron needed)."""
    coll_addr = (result.get("collection") or {}).get("address")
    if not coll_addr:
        return
    coll = registry.collection(coll_addr)
    if coll is None or not coll.gift:
        return
    try:
        from mena_agent.tools.gifts.store import DEFAULT_PATH, GiftStore
        from mena_agent.tools.offer.analyze import format_gift_price_guide
        from mena_agent.tools.offer.fetch import _gift_floor_from_index

        if not DEFAULT_PATH.exists():
            return
        store = GiftStore(DEFAULT_PATH)
        try:
            gift = store.get(nft)
            if not gift:
                return
            if client is not None:
                store.ensure_fresh_listings(client, coll_addr.lower(), registry)
            raw_guide = _gift_floor_from_index(
                store, registry, nft, coll_addr,
                gift.get("model"), gift.get("backdrop"),
                symbol=gift.get("symbol"), number=gift.get("number"),
            )
        finally:
            store.close()
        if raw_guide is not None:
            result["gift_price_guide"] = format_gift_price_guide(raw_guide)
    except Exception:
        return


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    args = sys.argv[1:]
    fmt = "detailed" if "--detailed" in args else "concise"
    args = [a for a in args if a != "--detailed"]
    if len(args) != 1:
        sys.exit("usage: python -m mena_agent.tools.nft_history <nft address> [--detailed]")
    print(json.dumps(get_nft_history(args[0], response_format=fmt), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
