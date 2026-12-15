"""Is the NFT really from the collection it claims to be?

Two independent checks:
- the collection contract, asked by the NFT's index, names this very NFT
  (TEP-62 get_nft_address_by_index) — catches a fake "item" of a real collection;
- the on-chain collection name vs our registry — catches a fake collection
  that borrowed a famous name.
"""

from __future__ import annotations

from mena_agent.registry import CollectionEntry, Registry


def check(
    address: str | None, entry: CollectionEntry | None, chain_name: str | None,
    issued: bool | None, toncenter_scam: bool | None, registry: Registry,
) -> dict:
    claims_known = registry.collection_by_name(chain_name)
    if entry is not None:
        mismatch = bool(chain_name) and chain_name.casefold() != entry.name.casefold()
    else:
        mismatch = claims_known is not None  # unknown address uses a registered name
    return {
        "address": address,
        "issued_by_collection": issued,
        "in_our_registry": entry is not None,
        "registry_name": entry.name if entry else None,
        "name_mismatch": mismatch,
        "third_party_flags": {"toncenter_is_scam": toncenter_scam},
    }
