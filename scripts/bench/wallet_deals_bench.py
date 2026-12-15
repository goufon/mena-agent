"""Measurement only (no project code changes): requests and time to collect a wallet's NFT deals
over its last N actions, done the way the NFT tool collects one NFT's deals (fetch.py), step by step.

Run: python scripts/bench/wallet_deals_bench.py "$PWD" 0:addr1,0:addr2   (results: spec 04, § 3)
Not counted: deleted contracts and former codes (rare), jetton metadata, the per-NFT collection check."""

import json
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1])
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from mena_agent.chain.toncenter import CHAIN_ACTION_TYPES, MARKET_TYPES  # noqa: E402
from mena_agent.registry import load  # noqa: E402
from mena_agent.ton.toncenter import ToncenterClient  # noqa: E402

WALLETS = sys.argv[2].split(",")
SIZES = (100, 500)
ESCROW_CODES = {h for h, c in load().escrow_codes.items() if c.data_layout}


class Counting:
    def __init__(self, client):
        self.client, self.n = client, 0

    def get(self, path, params):
        self.n += 1
        return self.client.get(path, params)


def raw(a):
    return a.upper() if a else a


def measure(client, wallet, size):
    c = Counting(client)
    steps = {}
    t0 = time.monotonic()

    def step(name, fn):
        before, s = c.n, time.monotonic()
        out = fn()
        steps[name] = {"requests": c.n - before, "seconds": round(time.monotonic() - s, 2)}
        return out

    actions = step("действия кошелька", lambda: c.get("/actions", [
        ("account", wallet), ("limit", size), ("sort", "desc"), ("supported_action_types", CHAIN_ACTION_TYPES)]).get("actions") or [])
    nft = [a for a in actions if a.get("type") == "nft_transfer" and a.get("success")]
    listings = step("выставления", lambda: c.get("/actions", [
        ("account", wallet), ("limit", size), ("sort", "desc")] + [("action_type", t) for t in MARKET_TYPES]).get("actions") or [])

    people = sorted({raw((a.get("details") or {}).get(k)) for a in nft for k in ("old_owner", "new_owner")} - {None})

    def batched(path, key, addrs, extra=()):
        out = {}
        for i in range(0, len(addrs), 100):
            for r in c.get(path, [("address", x) for x in addrs[i:i + 100]] + list(extra)).get(key) or []:
                out[raw(r["address"])] = r
        return out

    states = step("кто участник: кошельки", lambda: batched("/walletStates", "wallets", people))
    contracts = [a for a in people if not states.get(a, {}).get("is_wallet")]
    accounts = step("кто участник: контракты", lambda: batched("/accountStates", "accounts", contracts, [("include_boc", "false")]))
    escrows = [a for a, s in accounts.items() if s.get("code_hash") in ESCROW_CODES and s.get("status") != "deleted"]
    step("данные эскроу", lambda: batched("/accountStates", "accounts", escrows, [("include_boc", "true")]) if escrows else {})

    def is_wallet(a):
        return states.get(raw(a), {}).get("is_wallet", False)

    deal_hashes = []
    for a in nft:
        d = a.get("details") or {}
        if d.get("is_purchase") or (d.get("new_owner") and not is_wallet(d["new_owner"]) and is_wallet(d.get("old_owner"))):
            deal_hashes += [h for h in a.get("transactions") or [] if h not in deal_hashes]

    def txs():
        for i in range(0, len(deal_hashes), 50):
            c.get("/transactions", [("hash", h) for h in deal_hashes[i:i + 50]] + [("limit", 1000)])

    step("код контракта на момент сделки", txs)
    trace_ids = sorted({a.get("trace_id") for a in nft
                        if not (a.get("details") or {}).get("is_purchase") and (a.get("details") or {}).get("old_owner")
                        and not is_wallet(a["details"]["old_owner"]) and a.get("trace_id")})

    def traces():
        for i in range(0, len(trace_ids), 20):
            c.get("/actions", [("trace_id", t) for t in trace_ids[i:i + 20]] + [("limit", 1000)])

    step("куда ушли деньги (трассы)", traces)
    return {"wallet": wallet, "size": size, "actions": len(actions), "nft_transfers": len(nft), "listings": len(listings),
            "participants": len(people), "contracts": len(contracts), "escrows": len(escrows),
            "deal_txs": len(deal_hashes), "traces": len(trace_ids),
            "requests": c.n, "seconds": round(time.monotonic() - t0, 2), "steps": steps}


client = ToncenterClient()
rows = []
for w in WALLETS:
    for size in SIZES:
        try:
            r = measure(client, w, size)
        except Exception as exc:  # report and go on: a measurement, not a product
            r = {"wallet": w, "size": size, "error": f"{type(exc).__name__}: {exc}"[:200]}
        rows.append(r)
        print(json.dumps(r, ensure_ascii=False), flush=True)
client.close()
