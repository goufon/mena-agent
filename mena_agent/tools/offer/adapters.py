"""Platform adapters -> service-neutral Offer dict (spec 07, § 2.2).

Pure functions, no network. Each marketplace has its own small adapter so the
analysis core stays neutral and never depends on one service's JSON schema.
"""

from __future__ import annotations

from typing import Any

from .schema import OfferError, build_offer


def _mena_expected_contract(variant: str | None, version: int | None) -> str | None:
    if version == 1:
        return "mena_v1"
    if variant == "nosup":
        return "mena_v2_nosup"
    if variant == "supervised_v2":
        return "mena_v2_supervised_v2"
    if variant == "supervised":
        return "mena_v2_supervised"
    return "mena_escrow"


def _nft_addresses(items: Any) -> list[str]:
    """Mena swaps store NFT lists as strings or objects with `address`."""
    if not items:
        return []
    if not isinstance(items, list):
        raise OfferError("список NFT должен быть массивом")
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and item.get("address"):
            out.append(item["address"])
        else:
            raise OfferError(f"непонятная запись NFT в оффере: {item!r}")
    return out


def from_mena_swap(data: dict, *, viewer: str | None = None) -> dict:
    """Adapt Mena Swap JSON (Mena OpenAPI / MCP mena_get_swap format)."""
    if not isinstance(data, dict):
        raise OfferError("ожидался словарь оффера Mena")
    variant = data.get("escrowVariant")
    version = data.get("contractVersion")
    raw_contract = data.get("contractAddress")
    # Mena stores a placeholder "PENDING_OFFER_<ts>_<rnd>" before owner2 accepts and deploys
    contract_addr = None if (isinstance(raw_contract, str) and raw_contract.startswith("PENDING_OFFER_")) else raw_contract
    return build_offer(
        kind="swap",
        platform="mena",
        side1={
            "wallet": data.get("owner1Address"),
            "gram_nano": data.get("ton1Amount", 0),
            "nfts": _nft_addresses(data.get("nfts1")),
            "jettons": data.get("jettons1") or [],
        },
        side2={
            "wallet": data.get("owner2Address"),
            "gram_nano": data.get("ton2Amount", 0),
            "nfts": _nft_addresses(data.get("nfts2")),
            "jettons": data.get("jettons2") or [],
        },
        contract_address=contract_addr,
        expected_contract_kind=_mena_expected_contract(variant, version) if contract_addr else None,
        offer_id=data.get("id") or data.get("swapId"),
        status=data.get("status"),
        viewer=viewer,
        escrow_variant=variant,
        contract_version=version,
        expires_at=data.get("expiresAt"),
        offer_message=data.get("offerMessage"),
        response_message=data.get("responseMessage"),
    )


def from_mena_listing(data: dict) -> dict:
    """Adapt Mena public MarketplaceListing JSON (mena_browse_listings)."""
    if not isinstance(data, dict):
        raise OfferError("ожидался словарь листинга Mena")
    return build_offer(
        kind="sale",
        platform="mena",
        side1={
            "wallet": data.get("ownerAddress"),
            "gram_nano": 0,
            "nfts": _nft_addresses(data.get("nfts")),
            "jettons": [],
        },
        side2={
            "wallet": None,
            "gram_nano": data.get("tonAmount", 0),
            "nfts": [],
            "jettons": [],
        },
        offer_id=data.get("id"),
        status=data.get("status"),
        listing_comment=data.get("comment"),
    )


def from_sale(
    nft: str,
    price_nano: int | str,
    *,
    seller: str | None = None,
    buyer: str | None = None,
    contract: str | None = None,
    platform: str = "getgems",
    jettons: list[dict] | None = None,
    offer_id: str | None = None,
    status: str | None = None,
    viewer: str | None = None,
) -> dict:
    """Adapt a fixed-price NFT sale (Getgems, Marketapp, Fragment, or direct)."""
    return build_offer(
        kind="sale",
        platform=platform,
        side1={"wallet": seller, "gram_nano": 0, "nfts": [nft], "jettons": []},
        side2={"wallet": buyer, "gram_nano": price_nano, "nfts": [], "jettons": jettons or []},
        contract_address=contract,
        expected_contract_kind="fixprice_sale" if contract else None,
        offer_id=offer_id,
        status=status,
        viewer=viewer,
    )


def from_auction(
    nft: str,
    bid_nano: int | str,
    *,
    seller: str | None = None,
    bidder: str | None = None,
    contract: str | None = None,
    platform: str = "fragment",
    jettons: list[dict] | None = None,
    ends_at: str | None = None,
    offer_id: str | None = None,
    status: str | None = None,
    viewer: str | None = None,
) -> dict:
    """Adapt an NFT auction / bid (Fragment, Getgems, Marketapp, or direct)."""
    return build_offer(
        kind="auction",
        platform=platform,
        side1={"wallet": seller, "gram_nano": 0, "nfts": [nft], "jettons": []},
        side2={"wallet": bidder, "gram_nano": bid_nano, "nfts": [], "jettons": jettons or []},
        contract_address=contract,
        expected_contract_kind="auction" if contract else None,
        offer_id=offer_id,
        status=status,
        viewer=viewer,
        expires_at=ends_at,
    )


def from_nft_offer(
    nft: str,
    price_nano: int | str,
    *,
    buyer: str | None = None,
    seller: str | None = None,
    contract: str | None = None,
    platform: str = "getgems",
    expires_at: str | None = None,
    offer_id: str | None = None,
    status: str | None = None,
    viewer: str | None = None,
) -> dict:
    """Adapt a Getgems NftOffer ('Make Offer': buyer offers GRAM for seller's NFT)."""
    return build_offer(
        kind="offer",
        platform=platform,
        side1={"wallet": seller, "gram_nano": 0, "nfts": [nft], "jettons": []},
        side2={"wallet": buyer, "gram_nano": price_nano, "nfts": [], "jettons": []},
        contract_address=contract,
        expected_contract_kind="offer" if contract else None,
        offer_id=offer_id,
        status=status,
        viewer=viewer,
        expires_at=expires_at,
    )


def from_direct(
    *,
    side1: dict,
    side2: dict,
    kind: str = "swap",
    contract: str | None = None,
    viewer: str | None = None,
    comment: str | None = None,
) -> dict:
    """Adapt a direct service-neutral offer without a platform wrapper."""
    return build_offer(
        kind=kind,
        platform="direct",
        side1=side1,
        side2=side2,
        contract_address=contract,
        viewer=viewer,
        offer_message=comment,
    )
