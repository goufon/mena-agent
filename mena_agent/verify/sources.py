"""Facts about one NFT from each independent source, in one common shape.

Every source answers the same questions, so compare.py can put them side
by side: how many successful "transfer" commands the NFT contract executed,
who owns it now, and which transactions it had.

Why these sources (plan 01, § 2):
- our tool (Toncenter /actions, interpreted by our code) — what we check;
- TonAPI events (NftItemTransfer + NftPurchase) — another company, another
  indexer: the JUDGE for the number of ownership changes (2026-11-01: equal
  to Toncenter v1 on 41 of 41 NFTs incl. Fragment, Getgems, Mena, spam);
- raw transactions (Toncenter, TonAPI) — count of successful transfer ops
  (0x5fcc3d14). Reference only: on Fragment the owner also changes without
  this op (primary auction, auction built into the NFT);
- Toncenter /nft/transfers — reference only (misses Fragment auctions);
- public liteserver — the blockchain itself, but only the recent window
  (public nodes keep ~2 months; older -> "cannot locate transaction").

Everything is capped at our `as_of` lt so a transfer that happens while
the check runs is not a false mismatch.
"""

from __future__ import annotations

import base64
from typing import Any

from mena_agent.ton.toncenter import ToncenterClient, ToncenterError
from mena_agent.tools.nft_history import get_nft_history

TRANSFER_OP = 0x5FCC3D14  # TEP-62 transfer
PAGE = 1000
TONAPI_PAGE = 100  # anonymous tier: "limit must not exceed 100" (checked 2026-10-31)


class SourceUnavailable(RuntimeError):
    """A source could not answer; that is reported, never treated as agreement."""


def ours(nft: str, toncenter: ToncenterClient) -> dict[str, Any]:
    result = get_nft_history(nft, response_format="detailed", client=toncenter)
    if not result.get("address") or "transfers_count" not in result:
        raise SourceUnavailable(f"our tool: {result.get('errors')}")
    owner = result["owner"]
    return {
        "nft": result["address"],
        "complete": result["complete"],
        "errors": result["errors"],
        "cap_lt": int(result["as_of"]["last_action_lt"] or 0),
        "transfers": result["transfers_count"],
        "owner": owner["address"],
        "real_owner": owner["real_owner"],
    }


def toncenter_nft_transfers(nft: str, toncenter: ToncenterClient, cap_lt: int) -> int:
    count, offset = 0, 0
    while True:
        rows = _call(toncenter.get, "/nft/transfers",
                     {"item_address": nft, "limit": 256, "offset": offset, "sort": "asc"})["nft_transfers"]
        count += sum(1 for r in rows if not r.get("transaction_aborted") and int(r["transaction_lt"]) <= cap_lt)
        offset += len(rows)
        if len(rows) < 256:
            return count


def toncenter_transactions(nft: str, toncenter: ToncenterClient, cap_lt: int) -> list[dict]:
    """All NFT transactions up to cap: lt, hash (hex), is it a successful transfer."""
    txs, offset = [], 0
    while True:
        rows = _call(toncenter.get, "/transactions",
                     {"account": nft, "end_lt": cap_lt, "limit": PAGE, "offset": offset, "sort": "asc"})["transactions"]
        for t in rows:
            d = t.get("description") or {}
            ok = not d.get("aborted") and (d.get("compute_ph") or {}).get("exit_code") == 0
            txs.append({
                "lt": int(t["lt"]),
                "hash": base64.b64decode(t["hash"]).hex(),
                "transfer_ok": ok and (t.get("in_msg") or {}).get("opcode") == hex(TRANSFER_OP),
            })
        offset += len(rows)
        if len(rows) < PAGE:
            return txs


def tonapi_transactions(nft: str, tonapi: ToncenterClient, cap_lt: int) -> list[dict]:
    txs, before = [], cap_lt + 1
    while True:
        rows = _call(tonapi.get, f"/blockchain/accounts/{nft}/transactions",
                     {"before_lt": before, "limit": TONAPI_PAGE, "sort_order": "desc"})["transactions"]
        for t in rows:
            txs.append({
                "lt": int(t["lt"]),
                "hash": t["hash"].lower(),
                "transfer_ok": bool(t.get("success")) and (t.get("in_msg") or {}).get("op_code") == hex(TRANSFER_OP),
            })
        if len(rows) < TONAPI_PAGE:
            return txs
        before = int(rows[-1]["lt"])


def tonapi_ownership_changes(nft: str, tonapi: ToncenterClient, cap_lt: int) -> int:
    """Successful NftItemTransfer + NftPurchase of THIS nft in TonAPI events.

    One event may move several NFTs (escrow swaps), so filter by address:
    without it the deprecated /nfts/{id}/history gave 284 instead of 109.
    """
    count, before = 0, None
    while True:
        params: dict[str, Any] = {"limit": TONAPI_PAGE}
        if before:
            params["before_lt"] = before
        page = _call(tonapi.get, f"/accounts/{nft}/events", params)
        for event in page.get("events") or []:
            if int(event.get("lt", 0)) > cap_lt:
                continue
            for action in event.get("actions") or []:
                kind = action.get("type")
                if kind not in ("NftItemTransfer", "NftPurchase") or action.get("status") != "ok":
                    continue
                item = (action.get(kind) or {}).get("nft")
                item = item if isinstance(item, str) else (item or {}).get("address")
                if item and item.lower() == nft:
                    count += 1
        if not page.get("events") or not page.get("next_from"):
            return count
        before = page["next_from"]


def tonapi_owner(nft: str, tonapi: ToncenterClient) -> dict[str, Any]:
    item = _call(tonapi.get, f"/nfts/{nft}", None)
    sale = item.get("sale") or {}
    return {
        "owner": (item.get("owner") or {}).get("address", "").lower() or None,
        "sale_contract": (sale.get("address") or "").lower() or None,
    }


async def liteserver(nft: str, client) -> dict[str, Any]:
    """Recent window straight from a node (pytoniq LiteBalancer, already started).

    Current state (owner) is always available; history only as far back as
    the node keeps it. "cannot locate transaction" on the very first page
    means the NFT had no transactions inside the node window — an empty
    window, not a failure. Other node errors (e.g. 651 "cannot load block")
    are flaky public nodes: retried, then reported as unavailable.
    """
    from pytoniq_core import Address

    data = await _retry(lambda: client.run_get_method(nft, "get_nft_data", []))
    owner = data[3].load_address()
    txs: list = []
    stopped = None
    try:
        txs = list(await _retry(lambda: client.get_transactions(nft, count=16), window=True))
        while txs and txs[-1].prev_trans_lt:
            last = txs[-1]
            more = await _retry(
                lambda last=last: client.get_transactions(nft, count=16, from_lt=last.prev_trans_lt, from_hash=last.prev_trans_hash),
                window=True,
            )
            if not more:
                break
            txs.extend(more)
    except _WindowEdge as edge:
        stopped = str(edge)
    return {
        "owner": owner.to_str(is_user_friendly=False).lower() if isinstance(owner, Address) else None,
        "transactions": [
            {"lt": t.lt, "hash": t.cell.hash.hex(), "transfer_ok": _ls_transfer_ok(t)} for t in txs
        ],
        "full_history": stopped is None,
        "window_edge": stopped,
    }


class _WindowEdge(Exception):
    """The node does not keep history this old."""


async def _retry(make_call, *, window: bool = False, attempts: int = 3):
    problem = ""
    for _ in range(attempts):
        try:
            return await make_call()
        except Exception as exc:
            problem = str(exc)[:120]
            if window and "cannot locate transaction" in problem:
                raise _WindowEdge(problem[:80]) from exc
    raise SourceUnavailable(f"liteserver: {problem}")


def _ls_transfer_ok(tx) -> bool:
    msg = tx.in_msg
    if msg is None or msg.body is None:
        return False
    body = msg.body.begin_parse()
    if len(body.bits) < 32 or body.load_uint(32) != TRANSFER_OP:
        return False
    d = tx.description
    return not d.aborted and getattr(d.compute_ph, "exit_code", None) == 0


def _call(fn, path: str, params) -> dict:
    try:
        return fn(path, params)
    except ToncenterError as exc:
        raise SourceUnavailable(str(exc)) from exc
