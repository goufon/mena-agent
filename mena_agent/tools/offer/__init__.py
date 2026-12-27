"""Tool "offer analysis" (spec: docs/specs/07-offer-analysis.md).

Service-neutral full-offer analyzer: validates and adapts an offer (Mena swap,
Mena listing, Getgems sale, Fragment auction, or direct), gathers on-chain data
via shared tools, runs deterministic checks, and returns a fact card + signals.
Strictly read-only: no signing, no sending.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from mena_agent.chain import auction_data, escrow_data, fragment_data, getgems_swap_data, marketapp_data, offer_data, sale_data
from mena_agent.chain import toncenter as tc
from mena_agent.chain.bundle_fetch import raw_upper
from mena_agent.chain.units import iso_time
from mena_agent.registry import load as load_registry
from mena_agent.ton.address import AddressError, normalize
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.gifts.store import GiftStore

from . import adapters
from .analyze import analyze
from .card import card
from .fetch import GIFT_FLOOR_SAMPLE, MAX_DEEP_JETTONS, MAX_DEEP_NFTS, collect
from .present import concise
from .schema import OfferError, build_offer

FORMATS = ("concise", "detailed")


def _detect_platform(registry, fee_wallet: str | None, marketplace: str | None) -> str:
    fw = registry.fee_wallets.get(fee_wallet) if fee_wallet else None
    if fw and fw.confirmed and fw.marketplace.lower() in ("mena", "getgems", "marketapp", "fragment"):
        return fw.marketplace.lower()
    fac = registry.factories.get(marketplace) if marketplace else None
    if fac and fac.confirmed and fac.marketplace.lower() in ("mena", "getgems", "marketapp", "fragment"):
        return fac.marketplace.lower()
    return "direct"


def _resolve_jetton_wallets(client: ToncenterClient | None, wallet_prices: dict[str, int]) -> list[dict]:
    """Map sale contract's jetton wallet addresses (from v4r1 jetton_price_dict) -> jetton minters."""
    if not client or not wallet_prices:
        return []
    params = [("address", raw_upper(a)) for a in list(wallet_prices)[:15]] + [("limit", min(len(wallet_prices), 15))]
    try:
        ans = client.get("/jetton/wallets", params)
    except ToncenterError:
        return []
    out: list[dict] = []
    for row in ans.get("jetton_wallets") or []:
        jw = tc.raw(row.get("address"))
        minter = tc.raw(row.get("jetton"))
        if jw and minter and jw in wallet_prices:
            out.append({"minter": minter, "amount": wallet_prices[jw]})
    return out


def _offer_from_contract_state(
    contract_addr: str,
    acc: dict,
    registry,
    *,
    client: ToncenterClient | None = None,
) -> dict | None:
    """Build a normalized Offer directly from a deployed deal contract's /accountStates entry."""
    if not acc or acc.get("status") != "active":
        return None
    code_hash = acc.get("code_hash")
    data_boc = acc.get("data_boc")

    # 1. Escrow contracts (Mena SwapEscrow* and Marketapp P2P Swap v1/v2)
    escrow = registry.escrow_codes.get(code_hash) if code_hash else None
    if escrow and escrow.data_layout == "mena":
        parsed = escrow_data.terms(data_boc, supervised=escrow.supervised)
        variant = "nosup" if not escrow.supervised else ("supervised_v2" if escrow.name == "SwapEscrowV2" else "supervised")
        expected_kind = f"mena_v2_{variant}"
        if parsed:
            return build_offer(
                kind="swap",
                platform="mena",
                side1={
                    "wallet": parsed.owner1,
                    "gram_nano": parsed.gram1_nano,
                    "nfts": list(parsed.nfts1),
                    "jettons": [{"minter": m, "amount": a} for m, a in parsed.jettons1],
                },
                side2={
                    "wallet": parsed.owner2,
                    "gram_nano": parsed.gram2_nano,
                    "nfts": list(parsed.nfts2),
                    "jettons": [{"minter": m, "amount": a} for m, a in parsed.jettons2],
                },
                contract_address=contract_addr,
                expected_contract_kind=expected_kind,
                escrow_variant=variant,
                status=escrow_data.PHASES.get(parsed.phase) if parsed.phase is not None else None,
                allow_empty=True,
            )
        return build_offer(
            kind="swap",
            platform="mena",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind=expected_kind,
            escrow_variant=variant,
            allow_empty=True,
        )

    if escrow and escrow.data_layout in marketapp_data.SWAP_LAYOUTS:
        ms = marketapp_data.swap_details(data_boc, escrow.data_layout)
        if ms:
            platform = _detect_platform(registry, ms.fee_wallet, ms.marketplace)

            def _ms_side(s: marketapp_data.MarketappSwapSide) -> dict:
                gram_nano = 0 if ms.is_jetton_mode else s.amount_required
                jettons = (
                    [{"minter": ms.jetton_master, "amount": s.amount_required}]
                    if (ms.is_jetton_mode and ms.jetton_master and s.amount_required > 0)
                    else []
                )
                return {
                    "wallet": s.owner,
                    "gram_nano": gram_nano,
                    "nfts": [a for a, _ in s.nfts],
                    "jettons": jettons,
                }

            return build_offer(
                kind="swap",
                platform=platform,
                side1=_ms_side(ms.side1),
                side2=_ms_side(ms.side2),
                contract_address=contract_addr,
                expected_contract_kind=escrow.data_layout,
                expires_at=iso_time(ms.expires_at) if ms.expires_at else None,
                status=ms.status_name,
                allow_empty=True,
            )
        return build_offer(
            kind="swap",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind=escrow.data_layout,
            allow_empty=True,
        )

    # 2. Known fixed-price sale, auction, or NftOffer (Getgems / Marketapp open code)
    cc = registry.contract_codes.get(code_hash) if code_hash else None
    if cc and cc.type == "fixprice_sale":
        sd = sale_data.details(data_boc, cc.version) if (cc.version in sale_data.VERSIONS and data_boc) else None
        if sd and sd.nft:
            platform = (
                "direct"
                if sale_data.is_untrusted_marketplace(sd, cc.version, registry)
                else _detect_platform(registry, sd.fee_wallet, sd.marketplace)
            )
            jettons = _resolve_jetton_wallets(client, sd.jettons) if sd.jettons else []
            return adapters.from_sale(
                sd.nft,
                sd.nano,
                seller=sd.owner,
                contract=contract_addr,
                platform=platform,
                jettons=jettons,
                status="COMPLETE" if sd.complete else "ACTIVE",
            )
        return build_offer(
            kind="sale",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="fixprice_sale",
            allow_empty=True,
        )

    if cc and cc.type == "auction":
        ad = auction_data.details(data_boc, cc.version) if (cc.version in auction_data.VERSIONS and data_boc) else None
        if ad and ad.nft:
            platform = _detect_platform(registry, ad.fee_wallet, ad.marketplace)
            bid_amt = ad.last_bid_nano or ad.min_bid_nano
            gram_bid = 0 if ad.is_jetton_mode else bid_amt
            jettons = [{"minter": ad.jetton_master, "amount": bid_amt}] if (ad.is_jetton_mode and ad.jetton_master) else []
            status = "CANCELLED" if ad.canceled else ("ENDED" if ad.ended else ("NOT_ACTIVATED" if not ad.activated else "ACTIVE"))
            return adapters.from_auction(
                ad.nft,
                gram_bid,
                seller=ad.owner,
                bidder=ad.last_bidder,
                contract=contract_addr,
                platform=platform,
                jettons=jettons,
                ends_at=iso_time(ad.end_time) if ad.end_time else None,
                status=status,
            )
        return build_offer(
            kind="auction",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="auction",
            allow_empty=True,
        )

    if cc and cc.type == "offer":
        od = offer_data.details(data_boc, cc.version) if (cc.version in offer_data.VERSIONS and data_boc) else None
        if od and od.nft:
            platform = _detect_platform(registry, od.fee_wallet, od.marketplace)
            return adapters.from_nft_offer(
                od.nft,
                od.price_nano,
                buyer=od.buyer,
                contract=contract_addr,
                platform=platform,
                expires_at=iso_time(od.finish_at) if od.finish_at else None,
                status="COMPLETE" if od.complete else "ACTIVE",
            )
        return build_offer(
            kind="offer",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="offer",
            allow_empty=True,
        )

    if cc and cc.type == "telemint":
        td = fragment_data.details(data_boc) if data_boc else None
        if td:
            platform = "fragment" if fragment_data.is_confirmed_fragment(td, registry) else "direct"
            if not td.initialized or not td.has_auction:
                # A Teleitem gift without a built-in auction may be held by an external sale/auction
                # contract (e.g. Telegram Gifts gift_v1 8k0Y8Bj2…, Getgems fixprice_sale, Marketapp).
                if td.owner and td.owner != contract_addr and client is not None:
                    try:
                        ans = client.get("/accountStates", [("address", raw_upper(td.owner)), ("include_boc", "true")])
                        owner_accs = ans.get("accounts") or []
                    except ToncenterError:
                        owner_accs = []
                    if owner_accs:
                        owner_cc = registry.contract_codes.get(owner_accs[0].get("code_hash"))
                        if owner_cc and owner_cc.type in ("fixprice_sale", "auction"):
                            delegated = _offer_from_contract_state(td.owner, owner_accs[0], registry, client=client)
                            if delegated is not None:
                                return delegated
                return adapters.from_auction(
                    contract_addr,
                    0,
                    seller=td.owner,
                    contract=contract_addr,
                    platform=platform,
                    status="NOT_ON_SALE",
                )
            if td.is_buy_now:
                return adapters.from_sale(
                    contract_addr,
                    td.max_bid_nano,
                    seller=td.owner,
                    contract=contract_addr,
                    platform=platform,
                    status="ACTIVE",
                )
            bid_amt = td.last_bid_nano or td.min_bid_nano
            return adapters.from_auction(
                contract_addr,
                bid_amt,
                seller=td.owner,
                bidder=td.last_bidder,
                contract=contract_addr,
                platform=platform,
                ends_at=iso_time(td.end_time) if td.end_time else None,
                status="ACTIVE",
            )
        return build_offer(
            kind="auction",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [contract_addr], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="telemint",
        )

    if cc and cc.type == "bundle_sale":
        bd = marketapp_data.bundle_details(data_boc) if data_boc else None
        if bd:
            platform = _detect_platform(registry, bd.fee_wallet, bd.marketplace)
            return build_offer(
                kind="sale",
                platform=platform,
                side1={"wallet": bd.owner, "gram_nano": 0, "nfts": [a for a, _ in bd.nfts], "jettons": []},
                side2={"wallet": None, "gram_nano": bd.price_nano, "nfts": [], "jettons": []},
                contract_address=contract_addr,
                expected_contract_kind="bundle_sale",
                expires_at=iso_time(bd.expires_at) if bd.expires_at else None,
                status=bd.state_name,
                allow_empty=True,
            )
        return build_offer(
            kind="sale",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="bundle_sale",
            allow_empty=True,
        )

    if cc and cc.type == "nft_swap":
        gs = getgems_swap_data.swap_details(data_boc) if data_boc else None
        if gs:
            platform = _detect_platform(registry, gs.commission_gainer, gs.supervisor)
            return build_offer(
                kind="swap",
                platform=platform,
                side1={
                    "wallet": gs.left.trader,
                    "gram_nano": gs.left.surcharge_nano,
                    "nfts": [a for a, _ in gs.left.nfts],
                    "jettons": [],
                },
                side2={
                    "wallet": gs.right.trader,
                    "gram_nano": gs.right.surcharge_nano,
                    "nfts": [a for a, _ in gs.right.nfts],
                    "jettons": [],
                },
                contract_address=contract_addr,
                expected_contract_kind="nft_swap",
                status=gs.state_name,
                allow_empty=True,
            )
        return build_offer(
            kind="swap",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="nft_swap",
            allow_empty=True,
        )

    if cc and cc.type == "collection_offer":
        if cc.version == "marketapp_v1":
            co = marketapp_data.collection_offer_details(data_boc) if data_boc else None
        else:
            co = getgems_swap_data.collection_offer_details(data_boc, cc.version or "v1") if data_boc else None
        if co:
            platform = _detect_platform(registry, co.fee_wallet, co.marketplace)
            return build_offer(
                kind="offer",
                platform=platform,
                side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
                side2={"wallet": co.buyer, "gram_nano": co.price_per_item_nano, "nfts": [], "jettons": []},
                contract_address=contract_addr,
                expected_contract_kind="collection_offer",
                expires_at=iso_time(co.finish_at) if co.finish_at else None,
                status="COMPLETE" if co.complete else "ACTIVE",
                allow_empty=True,
            )
        return build_offer(
            kind="offer",
            platform="direct",
            side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
            contract_address=contract_addr,
            expected_contract_kind="collection_offer",
            allow_empty=True,
        )

    # 3. Unknown active contract: still return an Offer so analyze() flags unknown_contract_code honestly
    return build_offer(
        kind="swap",
        platform="direct",
        side1={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
        side2={"wallet": None, "gram_nano": 0, "nfts": [], "jettons": []},
        contract_address=contract_addr,
        allow_empty=True,
    )


def check_offer_contract(
    address: str,
    *,
    response_format: str = "concise",
    max_deep_nfts: int = MAX_DEEP_NFTS,
    max_deep_jettons: int = MAX_DEEP_JETTONS,
    gift_floor_sample: int = GIFT_FLOOR_SAMPLE,
    include_gift_floors: bool = True,
    client: ToncenterClient | None = None,
    store: GiftStore | None = None,
    exchange: httpx.Client | None = None,
    cache_root: Path | None = None,
    now: int | None = None,
) -> dict:
    """Analyze a deployed deal contract (Mena escrow, Getgems sale, auction) by its address alone."""
    if response_format not in FORMATS:
        return {"complete": False, "errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    try:
        contract_addr = normalize(address)
    except AddressError as exc:
        return {"complete": False, "errors": [f"неверный адрес контракта сделки: {exc}"]}

    own_client = client is None
    client = client or ToncenterClient()
    registry = load_registry()
    try:
        try:
            ans = client.get("/accountStates", [("address", raw_upper(contract_addr)), ("include_boc", "true")])
        except ToncenterError as exc:
            return {"complete": False, "errors": [f"Toncenter не ответил: {exc}"]}
        accounts = ans.get("accounts") or []
        acc = accounts[0] if accounts else {}
        offer = _offer_from_contract_state(contract_addr, acc, registry, client=client)
        if offer is None:
            status = acc.get("status") or "не найден"
            return {"complete": False, "errors": [f"контракт сделки не развёрнут или неактивен (статус: {status})"]}
        return check_offer(
            offer,
            response_format=response_format,
            max_deep_nfts=max_deep_nfts,
            max_deep_jettons=max_deep_jettons,
            gift_floor_sample=gift_floor_sample,
            include_gift_floors=include_gift_floors,
            client=client,
            store=store,
            exchange=exchange,
            cache_root=cache_root,
            now=now,
        )
    finally:
        if own_client:
            client.close()


def check_offer(
    offer: dict,
    *,
    response_format: str = "concise",
    max_deep_nfts: int = MAX_DEEP_NFTS,
    max_deep_jettons: int = MAX_DEEP_JETTONS,
    gift_floor_sample: int = GIFT_FLOOR_SAMPLE,
    include_gift_floors: bool = True,
    client: ToncenterClient | None = None,
    store: GiftStore | None = None,
    exchange: httpx.Client | None = None,
    cache_root: Path | None = None,
    now: int | None = None,
) -> dict:
    """Analyze a normalized Offer (from adapters.* or build_offer). Invalid input -> errors, no network."""
    if response_format not in FORMATS:
        return {"complete": False, "errors": [f"response_format must be one of {FORMATS}, got {response_format!r}"]}
    if not isinstance(offer, dict) or "sides" not in offer:
        return {"complete": False, "errors": ["ожидался нормализованный оффер (используйте adapters.* или build_offer)"]}

    own_client = client is None
    client = client or ToncenterClient()
    registry = load_registry()
    try:
        bundle = collect(
            client,
            offer,
            registry,
            max_deep_nfts=max_deep_nfts,
            max_deep_jettons=max_deep_jettons,
            gift_floor_sample=gift_floor_sample,
            include_gift_floors=include_gift_floors,
            store=store,
            exchange=exchange,
            cache_root=cache_root,
            now=now,
        )
    finally:
        if own_client:
            client.close()
    result = analyze(bundle, registry)
    return concise(result) if response_format == "concise" else result


__all__ = [
    "OfferError",
    "adapters",
    "analyze",
    "build_offer",
    "card",
    "check_offer",
    "check_offer_contract",
    "collect",
    "concise",
]
