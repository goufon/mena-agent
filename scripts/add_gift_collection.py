"""Find and check Telegram gift collections for the registry (spec 05).

    python -I scripts/add_gift_collection.py --discover [N]   # collections seen in the last N actions of gift gateways
    python -I scripts/add_gift_collection.py ADDRESS...        # check and print registry entries

A collection is a Telegram gift collection when (owner 2026-11-17):
- it was deployed by an address our registry confirms: a gift gateway (Fragment Gift Minter,
  ADR-0070) or a marketplace contract (Getgems Sales deployed «Mirage Lamps»). Anyone can point
  metadata at Fragment and copy the code; nobody else can deploy from those addresses;
- its own metadata is on nft.fragment.com/collection/ and >= 95 % of its first 100 gifts on
  nft.fragment.com/gift/.
Completeness is checked against Fragment's own list (fragment.com/gifts): on 2026-11-17 the
gateway sample had missed 7 of 123; a name search finds look-alikes (five «Heart Lockets»). `alias` is the name of one gift ("Plush Pepe" for the
collection "Plush Pepes"): users name gifts. The entry is printed, not written: the owner
approves registry changes through a PR.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import date

from dotenv import load_dotenv

from mena_agent.chain import toncenter as tc
from mena_agent.registry import load
from mena_agent.ton.address import normalize
from mena_agent.ton.toncenter import ToncenterClient

GIFT_HOST = "https://nft.fragment.com/gift/"
SHARE = 0.95
COLLECTION_HOST = "https://nft.fragment.com/collection/"


def trusted_deployer(address: str | None) -> str | None:
    """Name of a registry-confirmed address that may deploy gift collections, else None."""
    registry = load()
    if address in registry.gift_gateways:
        return registry.gift_gateways[address]
    factory = registry.factories.get(address)
    return f"{factory.marketplace} (контракт площадки)" if factory and factory.confirmed else None


def discover(client: ToncenterClient, limit: int) -> Counter:
    seen: Counter = Counter()
    for gateway in load().gift_gateways:
        actions = client.get("/actions", [("account", gateway), ("limit", limit), ("sort", "desc")]).get("actions") or []
        for action in actions:
            if collection := tc.collection_of(action):
                seen[collection] += 1
    return seen


def check(client: ToncenterClient, address: str) -> dict | None:
    collection = normalize(address)
    page = client.get("/nft/items", [("collection_address", collection), ("limit", 100)])
    items = page.get("nft_items") or []
    uris = [tc.token_info(page.get("metadata") or {}, tc.raw(i["address"])).get("extra", {}).get("uri") or "" for i in items]
    on_host = sum(u.startswith(GIFT_HOST) for u in uris)
    if not items or on_host / len(items) < SHARE:
        print(f"{collection}: not a gift collection ({on_host}/{len(items)} on {GIFT_HOST})", file=sys.stderr)
        return None
    first = client.get("/transactions", [("account", collection), ("sort", "asc"), ("limit", 1)]).get("transactions") or []
    deployer = tc.incoming_source(first[0]) if first else None
    by = trusted_deployer(deployer)
    if by is None:
        print(f"{collection}: deployed by {deployer}, not a confirmed registry address", file=sys.stderr)
        return None
    gift_name = tc.token_info(page.get("metadata") or {}, tc.raw(items[0]["address"])).get("name") or ""
    info = client.get("/nft/collections", [("collection_address", collection), ("limit", 1)])
    content_uri = next((((c.get("collection_content") or {}).get("uri") or "") for c in info.get("nft_collections") or []), "")
    if not content_uri.startswith(COLLECTION_HOST):
        print(f"{collection}: collection metadata {content_uri!r} is not on {COLLECTION_HOST}", file=sys.stderr)
        return None
    name = next((tc.collection_name({"collection": c, "collection_address": c.get("address")}, info.get("metadata") or {})
                 for c in info.get("nft_collections") or []), None)
    return {"address": collection, "name": name, "alias": gift_name.rsplit(" #", 1)[0] or None, "gift": True,
            "primary_market": None,
            "source": f"создана {by} ({deployer}); метаданные коллекции {content_uri}; {on_host}/{len(items)} "
                      f"первых подарков на {GIFT_HOST}; имя — из метаданных коллекции (Toncenter)",
            "checked_at": date.today().isoformat(), "checked_by": "Claude (скрипт add_gift_collection), утверждает владелец через PR"}


def main() -> None:
    load_dotenv()
    args = sys.argv[1:]
    with ToncenterClient() as client:
        if args and args[0] == "--discover":
            for collection, n in discover(client, int(args[1]) if len(args) > 1 else 200).most_common():
                print(n, collection)
            return
        print(json.dumps([e for a in args if (e := check(client, a))], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
