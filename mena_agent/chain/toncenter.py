"""Translator: Toncenter v3 records -> our records.

The only place that knows Toncenter's field names and vocabularies.
Facts this relies on (checked against ton-indexer source and live API):
- action types are versioned (supported_action_types). In "v1" every
  ownership change is one `nft_transfer` (purchase flagged, with price);
  in "latest" a marketplace sale is split into nft_put_on_sale /
  nft_purchase / ... We read the ownership chain in v1 and only listings
  and Fragment auctions in latest (2026-11-01: v1 == TonAPI on 41/41 NFTs);
- a Getgems-style listing goes through a "listing" contract that deploys
  the sale contract; a Fragment auction lives in the NFT itself;
- a self-deleted account has no state; the code it had comes from the
  state before its last transaction (fetch marks it status "deleted");
- raw addresses come in upper case; ours are normalized lower case.

Every function is pure: Toncenter dict in, our dict out.
"""

from __future__ import annotations

from dataclasses import dataclass

from pytoniq_core import Cell

from mena_agent import untrusted
from mena_agent.ton.address import AddressError, normalize

from .units import DEFAULT_JETTON_DECIMALS, iso_time

CHAIN_ACTION_TYPES = "v1"
LISTING_TYPES = ("nft_put_on_sale", "nft_put_on_auction", "teleitem_start_auction", "nft_fixed_sale_create")
AUCTION_START = "teleitem_start_auction"
AUCTION_BID = "auction_bid"
FIXED_SALE_PURCHASE = "nft_fixed_sale_purchase"
# Market actions read in "latest" words: listings + bids + fixed-sale purchases (gift_v1 8k0Y8Bj2…).
# A Fragment auction ends without any ownership action (checked 2026-11-02 on 7 NFTs: instant
# buy-out bid, or an external "finish" message after the deadline) — the new
# owner is visible only as the winning bidder.
MARKET_TYPES = LISTING_TYPES + (AUCTION_BID, FIXED_SALE_PURCHASE)
BURN_ADDRESS = "0:" + "0" * 64  # nobody holds a key for it: by convention, sent here = burned


def raw(address: str | None) -> str | None:
    """Our address form; None for empty or unparsable input."""
    if not address:
        return None
    try:
        return normalize(address, workchains=(0, -1))
    except AddressError:
        return None


def concerns(action: dict, nft: str) -> bool:
    return raw((action.get("details") or {}).get("nft_item")) == nft


# --- single fields of an action -----------------------------------------------
# What collectors and detectors read to decide what to fetch or flag next.
# Addresses come back in our form (raw lower case); None when absent.

PEOPLE_FIELDS = (
    "old_owner", "new_owner", "real_old_owner", "owner", "bidder",
    "sale_address", "auction_address", "sale", "seller", "buyer", "recipient",
)


def _details(action: dict) -> dict:
    return action.get("details") or {}


def nft_of(action: dict) -> str | None:
    return raw(_details(action).get("nft_item"))


def collection_of(action: dict) -> str | None:
    """The collection as Toncenter indexed it (not checked against the collection)."""
    return raw(_details(action).get("nft_collection"))


def transfer_ends(action: dict) -> tuple[str | None, str | None]:
    """(previous owner, new owner) of an `nft_transfer`."""
    d = _details(action)
    return raw(d.get("old_owner")), raw(d.get("new_owner"))


def is_purchase(action: dict) -> bool:
    return bool(_details(action).get("is_purchase"))


def response_destination(action: dict) -> str | None:
    """Where the excess of an `nft_transfer` goes back."""
    return raw(_details(action).get("response_destination"))


def holders(action: dict, nft: str) -> list[str]:
    """Who held `nft` according to this action: both ends of a transfer (and the real
    previous owner), the first owner of a mint, the winner of a successful auction bid."""
    if nft_of(action) != nft:
        return []
    d, kind = _details(action), action.get("type")
    keys = {"nft_transfer": ("old_owner", "new_owner", "real_old_owner"), "nft_mint": ("owner",)}.get(kind, ())
    if kind == AUCTION_BID and action.get("success"):
        keys = ("bidder",)
    return [a for a in (raw(d.get(k)) for k in keys) if a]


def people(action: dict) -> list[str]:
    """Every person or contract an NFT action names (owners, bidder, sale contracts)."""
    d = _details(action)
    return [a for a in (raw(d.get(k)) for k in PEOPLE_FIELDS) if a]


def value_transfer(action: dict) -> dict:
    """A GRAM movement (`ton_transfer`, `call_contract`): from, to, nanograms."""
    d = _details(action)
    return {"from": raw(d.get("source")), "to": raw(d.get("destination")), "nano": int(d.get("value") or 0)}


def jetton_ends(action: dict) -> tuple[str | None, str | None]:
    """(sender, receiver) of a `jetton_transfer`."""
    d = _details(action)
    return raw(d.get("sender")), raw(d.get("receiver"))


def jetton_asset_key(action: dict) -> str | None:
    """The jetton master exactly as Toncenter wrote it: /metadata answers under this key."""
    return _details(action).get("asset")


def incoming_source(transaction: dict) -> str | None:
    """Who sent the message that started this transaction (for the first one: who deployed)."""
    return raw((transaction.get("in_msg") or {}).get("source"))


def transfer_row(row: dict) -> dict:
    """One row of /nft/transfers (a different record from an action)."""
    return {"nft": raw(row.get("nft_address")), "from": raw(row.get("old_owner")), "to": raw(row.get("new_owner")),
            "lt": int(row["transaction_lt"]), "trace_id": row.get("trace_id")}


# --- ownership chain --------------------------------------------------------


def ownership_change(action: dict) -> dict:
    """One change of the NFT owner (v1 `nft_transfer`)."""
    d = action["details"]
    return {
        "action_id": action["action_id"],
        "trace_id": action["trace_id"],
        "lt": int(action["start_lt"]),
        "utime": action.get("end_utime"),
        "from": raw(d.get("old_owner")),
        "to": raw(d.get("new_owner")),
        "real_from": raw(d.get("real_old_owner")),
        "is_purchase": bool(d.get("is_purchase")),
        "price": d.get("price"),
        "payout": d.get("payout_amount"),
        "royalty": d.get("royalty_amount"),
        "marketplace": d.get("marketplace"),  # Toncenter's own label; empty in the public API so far
        "comment": d.get("comment"),
    }


def mint(action: dict) -> dict:
    return {"time": iso_time(action.get("end_utime")), "first_owner": raw(action["details"].get("owner"))}


# --- listings and auctions (latest vocabulary) -------------------------------


def listing(action: dict, nft: str) -> dict:
    """The NFT was put up for sale or auction.

    contracts: the sale / auction contracts the NFT enters. A Fragment
    auction lives in the NFT itself and is not a separate contract.
    """
    d = action.get("details") or {}
    contracts = []
    for key in ("sale_address", "auction_address", "sale"):
        address = raw(d.get(key))
        if address and address != nft:
            contracts.append(address)
    if d.get("full_price") is not None:
        full_price = int(d["full_price"])
        fee_amount = None
    elif d.get("price") is not None:
        fee_amount = int(d["fee_amount"]) if d.get("fee_amount") is not None else 0
        full_price = int(d["price"]) + fee_amount
    else:
        full_price = None
        fee_amount = None
    return {
        "type": action["type"],
        "lt": int(action["start_lt"]),
        "lister": raw(d.get("owner") or d.get("seller")),
        "contracts": contracts,
        # listing_address is the marketplace FACTORY that deployed the sale contract
        # (one per marketplace version, shared by many NFTs — checked 2026-11-02)
        "factory": raw(d.get("listing_address")),
        "full_price": full_price,
        "fee_wallet": raw(d.get("marketplace_fee_address") or d.get("fee_address")),
        "fee_amount": fee_amount,
    }


def listings_from(raw_listings: list[dict], nft: str) -> list[dict]:
    """Listings of `nft` from latest-vocabulary market actions, enriched with exact final prices
    from `nft_fixed_sale_purchase` (since fixed-sale contracts like gift_v1 update price in place)."""
    listings = [listing(a, nft) for a in raw_listings if a.get("type") in LISTING_TYPES]
    by_contract = {c: item for item in listings for c in item["contracts"]}
    for a in raw_listings:
        if a.get("type") != FIXED_SALE_PURCHASE or not a.get("success"):
            continue
        d = a.get("details") or {}
        sale = raw(d.get("sale"))
        if not sale or sale == nft:
            continue
        price = int(d["price"]) if d.get("price") is not None else None
        fee_amt = int(d["fee_amount"]) if d.get("fee_amount") is not None else 0
        total = (price + fee_amt) if price is not None else None
        fee_wallet = raw(d.get("fee_address"))
        seller = raw(d.get("seller"))
        existing = by_contract.get(sale)
        if existing is not None:
            if total is not None:
                existing["full_price"] = total
                existing["purchased_price_exact"] = True
            if fee_amt:
                existing["fee_amount"] = fee_amt
            if fee_wallet and not existing.get("fee_wallet"):
                existing["fee_wallet"] = fee_wallet
            if seller and not existing.get("lister"):
                existing["lister"] = seller
        else:
            synth = {
                "type": FIXED_SALE_PURCHASE,
                "lt": int(a["start_lt"]),
                "lister": seller,
                "contracts": [sale],
                "factory": None,
                "full_price": total,
                "fee_wallet": fee_wallet,
                "fee_amount": fee_amt,
                "purchased_price_exact": total is not None,
            }
            listings.append(synth)
            by_contract[sale] = synth
    return listings


def auction_start(action: dict) -> dict | None:
    """A Fragment auction started by `seller`; None for any other action."""
    if action["type"] != AUCTION_START:
        return None
    return {"seller": raw((action.get("details") or {}).get("owner")), "lt": int(action["start_lt"])}


def winning_bid(action: dict) -> dict | None:
    """A successful bid on a Fragment auction; None for anything else."""
    if action["type"] != AUCTION_BID or not action.get("success"):
        return None
    d = action.get("details") or {}
    return {
        "bidder": raw(d.get("bidder")),
        "amount": int(d["amount"]) if d.get("amount") else None,
        "lt": int(action["start_lt"]),
        "utime": action.get("end_utime"),
        "trace_id": action["trace_id"],
        "action_id": action["action_id"],
    }


# --- money and assets inside one trace ---------------------------------------


def flows(trace: list[dict]) -> list[dict]:
    """What moved from whom to whom in a trace (successful actions only).

    kind "nft" (item), "jetton" (asset, amount), "gram" (amount). A GRAM
    message with a body (call_contract, seen on offer contracts) is still
    money to the receiver.
    """
    out = []
    for a in trace:
        if not a.get("success"):
            continue
        d = a.get("details") or {}
        if a["type"] == "nft_transfer":
            out.append({"kind": "nft", "from": raw(d.get("old_owner")), "to": raw(d.get("new_owner")),
                        "item": raw(d.get("nft_item"))})
        elif a["type"] == "jetton_transfer":
            out.append({"kind": "jetton", "from": raw(d.get("sender")), "to": raw(d.get("receiver")),
                        "asset": raw(d.get("asset")), "amount": int(d.get("amount") or 0)})
        elif a["type"] in ("ton_transfer", "call_contract"):
            out.append({"kind": "gram", "from": raw(d.get("source")), "to": raw(d.get("destination")),
                        "amount": int(d.get("value") or 0)})
    return out


# --- accounts ----------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    """status: "wallet" | "contract" | "undeployed" (no code yet) | "deleted"."""

    status: str
    code_hash: str | None


def accounts(wallet_states: dict, account_states: dict) -> dict[str, Account]:
    """Decided by the account's code (walletStates). A fresh wallet that has only
    received something has no code yet ("uninit") — undeployed, not a contract."""
    out = {}
    for key, state in wallet_states.items():
        if state.get("is_wallet"):
            status = "wallet"
        elif state.get("status") == "deleted":
            status = "deleted"
        elif state.get("status") in ("uninit", "nonexist"):
            status = "undeployed"
        else:
            status = "contract"
        code = (account_states.get(key) or {}).get("code_hash") or state.get("code_hash")
        out[raw(key)] = Account(status, code)
    return out


def code_at(contract_txs: dict, address: str, lt: int) -> str | None:
    """Code the contract had at a deal that started at `lt`: the state before
    its first transaction at or after that lt. None if we have no history."""
    rows = contract_txs.get(address.upper()) or []
    for tx_lt, before, after in rows:
        if tx_lt >= lt:
            return before or after
    return rows[-1][2] if rows else None


# --- metadata ------------------------------------------------------------------


def jetton_decimals(jetton_metadata: dict, master: str) -> int:
    for address, info in jetton_metadata.items():
        if raw(address) == master:
            for token in info.get("token_info") or []:
                value = (token.get("extra") or {}).get("decimals")
                if value is not None:
                    return int(value)
    return DEFAULT_JETTON_DECIMALS


def token_info(item_metadata: dict, address: str) -> dict:
    for key, info in item_metadata.items():
        if raw(key) == address:
            return next(iter(info.get("token_info") or []), {}) or {}
    return {}


def is_scam_label(item_metadata: dict, nft: str) -> bool | None:
    """Toncenter's own scam flag: third-party opinion, not our verdict."""
    for address, info in item_metadata.items():
        if raw(address) == nft:
            for token in info.get("token_info") or []:
                if "is_scam" in token:
                    return bool(token["is_scam"])
    return None


def collection_name(item: dict, item_metadata: dict) -> str | None:
    """Name the collection gives itself on chain — untrusted text, cleaned."""
    content = (item.get("collection") or {}).get("collection_content") or {}
    name = content.get("name")
    if not name:
        collection = raw(item.get("collection_address"))
        for address, info in item_metadata.items():
            if raw(address) == collection:
                name = next((t.get("name") for t in info.get("token_info") or [] if t.get("name")), None)
    return untrusted.clean(name)["text"] if name else None


GIFT_TRAITS = {"Model": "model", "Backdrop": "backdrop", "Symbol": "symbol"}


def gift_item(item: dict, metadata: dict) -> dict:
    """One Telegram gift of a collection (/nft/items + its metadata).

    The number is the one in the name ("Durov's Cap #2639"); the on-chain index of a
    gift is a hash, not a number. The description names the recipient and
    original_details holds Telegram IDs: neither is taken (privacy, spec 05).
    `name` and traits are untrusted text: whoever shows them cleans them.
    """
    info = next(iter((metadata.get(item.get("address")) or {}).get("token_info") or []), {}) or {}
    traits = {field: None for field in GIFT_TRAITS.values()}
    for attribute in (info.get("extra") or {}).get("attributes") or []:
        field = GIFT_TRAITS.get(attribute.get("trait_type"))
        if field and isinstance(attribute.get("value"), str):
            traits[field] = attribute["value"]
    name = info.get("name") if isinstance(info.get("name"), str) else None
    number = name.rsplit("#", 1)[1] if name and "#" in name else ""
    return {
        "address": raw(item.get("address")),
        "name": name,
        "number": int(number) if number.isdigit() else None,
        **traits,
        "owner": raw(item.get("owner_address")),
        "real_owner": raw(item.get("real_owner")),
        "on_sale": bool(item.get("on_sale")),
        "sale_contract": raw(item.get("sale_contract_address")),
    }


def item_lt(item: dict) -> int | None:
    """Logical time of the NFT item's last transaction (/nft/items): newer activity, larger number."""
    try:
        return int(item.get("last_transaction_lt"))
    except (TypeError, ValueError):
        return None


def collection_issued(collection_check: dict, nft: str) -> bool | None:
    """Did the collection, asked by index, name this very NFT? None = unknown."""
    if collection_check.get("status") != "ok" or collection_check.get("exit_code") != 0:
        return None
    try:
        cell = Cell.one_from_boc(collection_check["stack"][0]["value"])
        return raw(cell.begin_parse().load_address().to_str(is_user_friendly=False)) == nft
    except Exception:  # malformed answer: unknown, not "false"
        return None


# --- jettons -------------------------------------------------------------------

DEX_NAMES = {"stonfi": "STON.fi", "stonfi_v2": "STON.fi v2", "dedust": "DeDust"}
# STON.fi v1 swaps GRAM through a proxy jetton ("Proxy GRAM", supply 0; seen as the
# GRAM side of v1 USDT/GRAM swaps, checked 2026-11-19). v2 and DeDust write GRAM as null.
GRAM_PROXIES = frozenset({"0:8cdc1d7640ad5ee326527fc1ad0514f468b30dc84b0173f0e155f451b4e11f7c"})


def _asset(value: str | None) -> str:
    address = raw(value)
    return "GRAM" if address is None or address in GRAM_PROXIES else address


def account_kind(address_book: dict, address: str | None) -> str | None:
    """wallet / multisig / contract from Toncenter's detected interfaces; None = nothing detected."""
    for key, entry in (address_book or {}).items():
        if raw(key) == address:
            interfaces = entry.get("interfaces") or []
            if any(i.startswith("multisig") for i in interfaces):
                return "multisig"
            if any(i.startswith("wallet") for i in interfaces):
                return "wallet"
            return "contract" if interfaces else None
    return None


def jetton_master(response: dict) -> dict | None:
    """One master from /jetton/masters. Name, symbol, description are untrusted (cleaned by the tool)."""
    masters = response.get("jetton_masters") or []
    if not masters:
        return None
    m = masters[0]
    address = raw(m.get("address"))
    admin = raw(m.get("admin_address"))
    burned = admin == BURN_ADDRESS
    info = token_info(response.get("metadata") or {}, address)
    return {
        "address": address,
        "total_supply": int(m.get("total_supply") or 0),
        "mintable": bool(m.get("mintable")),
        "admin": None if burned else admin,
        "admin_burned": burned,
        "admin_kind": None if burned else account_kind(response.get("address_book") or {}, admin),
        "wallet_code_hash": m.get("jetton_wallet_code_hash"),
        "code_hash": m.get("code_hash"),
        "content": m.get("jetton_content") or {},
        "name": info.get("name"),
        "symbol": info.get("symbol"),
        "description": info.get("description"),
        "image": info.get("image"),
        "decimals": jetton_decimals(response.get("metadata") or {}, address),
        "last_lt": int(m.get("last_transaction_lt") or 0),
    }


def jetton_holders(response: dict) -> list[dict]:
    """Jetton wallets in the order Toncenter gave them (sorted by balance when asked)."""
    book = response.get("address_book") or {}
    return [{"owner": raw(w.get("owner")), "wallet": raw(w.get("address")), "balance": int(w.get("balance") or 0),
             "kind": account_kind(book, raw(w.get("owner")))}
            for w in response.get("jetton_wallets") or []]


def jetton_swaps(action: dict) -> list[dict]:
    """A `jetton_swap` action as legs (a multi-hop swap has one leg per pool). Failed -> []."""
    if action.get("type") != "jetton_swap" or not action.get("success"):
        return []
    d = action.get("details") or {}
    base = {"dex": DEX_NAMES.get(d.get("dex"), d.get("dex")), "time": action.get("end_utime"),
            "trader": raw(d.get("sender"))}
    peers = d.get("peer_swaps") or []
    if peers:
        return [{**base, "sold": {"asset": _asset(p.get("asset_in")), "amount": int(p.get("amount_in") or 0)},
                 "bought": {"asset": _asset(p.get("asset_out")), "amount": int(p.get("amount_out") or 0)}}
                for p in peers]
    incoming = d.get("dex_incoming_transfer") or {}
    outgoing = d.get("dex_outgoing_transfer") or {}
    return [{**base, "sold": {"asset": _asset(d.get("asset_in")), "amount": int(incoming.get("amount") or 0)},
             "bought": {"asset": _asset(d.get("asset_out")), "amount": int(outgoing.get("amount") or 0)}}]


def jetton_creation(response: dict) -> dict | None:
    """The master's first transaction (sort=asc, limit=1): when, and who sent it (the deployer)."""
    tx = next(iter(response.get("transactions") or []), None)
    if not tx:
        return None
    return {"time": tx.get("now"), "deployer": raw((tx.get("in_msg") or {}).get("source"))}


def actions_of(response: dict) -> list[dict]:
    return response.get("actions") or []


def action_time(action: dict) -> int:
    return int(action.get("end_utime") or 0)


def has_rows(response: dict) -> bool:
    """A /jetton/wallets page has at least one wallet."""
    return bool(response.get("jetton_wallets"))
