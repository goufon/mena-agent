"""Check (2026-11-12): a wallet's NFT deals from its own window + the missing halves of deals through
contracts, vs. the truth from each NFT's full history (NFT tool). Args: ROOT WALLET SIZE OUT.json
Prototype of the wallet deal collector; the product code follows this logic (spec 04, § 5)."""
import json, sys, time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
ROOT = Path(sys.argv[1]); sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")
from mena_agent.chain import toncenter as tc
from mena_agent.chain.toncenter import CHAIN_ACTION_TYPES, MARKET_TYPES
from mena_agent.detectors import accounts, nft_deals
from mena_agent.registry import load
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.chain import bundle_fetch as bf
from mena_agent.tools.nft_history import fetch as nf
from mena_agent.tools.nft_history.analyze import analyze

WALLET, SIZE, OUT = tc.raw(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4])
reg = load()
codes = frozenset(h for h, c in reg.escrow_codes.items() if c.data_layout)


class Counting:
    def __init__(self, c): self.c, self.n = c, 0
    def get(self, *a, **k): self.n += 1; return self.c.get(*a, **k)
    def post(self, *a, **k): self.n += 1; return self.c.post(*a, **k)


client = ToncenterClient(); c = Counting(client)
t0 = time.monotonic(); steps = {}
def mark(name, n0): steps[name] = c.n - n0

n0 = c.n
acts = c.get("/actions", [("account", WALLET), ("limit", SIZE), ("sort", "desc"), ("supported_action_types", CHAIN_ACTION_TYPES)]).get("actions") or []
lists = c.get("/actions", [("account", WALLET), ("limit", SIZE), ("sort", "desc")] + [("action_type", t) for t in MARKET_TYPES]).get("actions") or []
start_lt = min(int(a["start_lt"]) for a in acts)
lists = [a for a in lists if int(a["start_lt"]) >= start_lt]
mark("window", n0)
ok = lambda a: a.get("success") and a.get("finality") in (None, "finalized")
nft_acts = {a["action_id"]: a for a in acts if a.get("type") == "nft_transfer" and ok(a)}
nfts = sorted({tc.raw(a["details"]["nft_item"]) for a in nft_acts.values()})
bundle = {"nft": None, "errors": [], "complete": {}, "wallet_states": {}, "account_states": {}}


def learn(actions):
    """States of every address in these actions we do not know yet."""
    people = set()
    for a in actions:
        d = a.get("details") or {}
        for k in ("old_owner", "new_owner", "real_old_owner", "owner", "bidder", "sale_address", "auction_address"):
            r = tc.raw(d.get(k))
            if r and r != tc.BURN_ADDRESS and bf.raw_upper(r) not in bundle["wallet_states"]:
                people.add(r)
    people = sorted(people)
    if not people: return people
    ws, _ = bf.batched(c, "/walletStates", "wallets", people, bundle); bundle["wallet_states"].update(ws)
    cons = [a for a in people if not ws.get(bf.raw_upper(a), {}).get("is_wallet")]
    if cons:
        bundle["account_states"].update(bf.batched(c, "/accountStates", "accounts", cons, bundle, extra=[("include_boc", "false")])[0])
    return people


n0 = c.n; people = learn(list(nft_acts.values()) + lists); mark("states", n0)
is_contract = lambda a: bundle["wallet_states"].get(bf.raw_upper(a), {}).get("is_wallet") is False if a else False

# gaps: per (nft, contract) — an exit with no entry seen before it, an entry with no exit seen after it
n0 = c.n
by_nft = defaultdict(list)
for a in nft_acts.values(): by_nft[tc.raw(a["details"]["nft_item"])].append(a)
gap_in, gap_out = defaultdict(int), defaultdict(lambda: None)   # (nft, contract) -> first exit lt / last entry lt
for nft, group in by_nft.items():
    entered = {}
    for a in sorted(group, key=lambda a: int(a["start_lt"])):
        d = a["details"]; old, new = tc.raw(d.get("old_owner")), tc.raw(d.get("new_owner"))
        if old and is_contract(old):
            if old not in entered and (nft, old) not in gap_in: gap_in[(nft, old)] = int(a["start_lt"])
            entered.pop(old, None)
        if new and is_contract(new): entered[new] = int(a["start_lt"])
    for con, lt in entered.items(): gap_out[(nft, con)] = lt
pairs = set(gap_in) | set(gap_out)
g_nfts, g_cons = sorted({p[0] for p in pairs}), sorted({p[1] for p in pairs})
rows = []
for i in range(0, len(g_nfts), 25):
    for j in range(0, len(g_cons), 50):
        rows += c.get("/nft/transfers", [("item_address", x) for x in g_nfts[i:i + 25]] + [("owner_address", x) for x in g_cons[j:j + 50]]
                      + [("limit", 1000), ("sort", "desc")]).get("nft_transfers") or []
want_v1, want_listing = set(), set()
for (nft, con), first_exit in gap_in.items():
    ins = [r for r in rows if tc.raw(r["nft_address"]) == nft and tc.raw(r["new_owner"]) == con and int(r["transaction_lt"]) < first_exit
           and not r.get("transaction_aborted")]
    if ins:
        r = max(ins, key=lambda r: int(r["transaction_lt"])); want_v1.add(r["trace_id"]); want_listing.add(r["trace_id"])
for (nft, con), last_entry in gap_out.items():
    outs = [r for r in rows if tc.raw(r["nft_address"]) == nft and tc.raw(r["old_owner"]) == con and int(r["transaction_lt"]) > last_entry
            and not r.get("transaction_aborted")]
    if outs:
        want_v1.add(min(outs, key=lambda r: int(r["transaction_lt"]))["trace_id"])
mark("gap transfers", n0)
n0 = c.n
known_traces = {a["trace_id"] for a in nft_acts.values()}
v1_ids = sorted(want_v1)
got = {}
for i in range(0, len(v1_ids), bf.TRACE_BATCH): bf.fetch_traces(c, v1_ids[i:i + bf.TRACE_BATCH], got, bundle)
added = 0
for tr in got.values():
    for a in tr:
        if a.get("type") == "nft_transfer" and ok(a) and tc.raw(a["details"].get("nft_item")) in by_nft and a["action_id"] not in nft_acts:
            nft_acts[a["action_id"]] = a; by_nft[tc.raw(a["details"]["nft_item"])].append(a); added += 1
mark("gap traces v1", n0)
n0 = c.n
l_ids = sorted(want_listing); lid = {x["action_id"] for x in lists}; added_l = 0
for i in range(0, len(l_ids), bf.TRACE_BATCH):
    for a in c.get("/actions", [("trace_id", t) for t in l_ids[i:i + bf.TRACE_BATCH]] + [("limit", 1000)] + [("action_type", t) for t in MARKET_TYPES]).get("actions") or []:
        if a["action_id"] not in lid and tc.raw((a.get("details") or {}).get("nft_item")) in by_nft:
            lists.append(a); lid.add(a["action_id"]); added_l += 1
mark("gap listings", n0)
n0 = c.n; people += learn(list(nft_acts.values()) + lists); mark("states 2", n0)

n0 = c.n
bundle["actions"], bundle["listings"] = list(nft_acts.values()), lists
bundle["escrow_data"] = bf.escrow_data(c, bundle, codes)
hashes, contracts, trace_ids = [], set(), []
class Rec:
    def __init__(self): self.calls = []
    def get(self, path, params): self.calls.append((path, params)); return {}
for nft, group in by_nft.items():
    r = Rec(); nf._contract_txs(r, nft, dict(bundle, actions=group))
    for _, params in r.calls: hashes += [v for k, v in params if k == "hash" and v not in hashes]
    for a in group:
        d = a["details"]; old = d.get("old_owner")
        if old and is_contract(old):
            contracts.add(bf.raw_upper(old))
            if not d.get("is_purchase") and a["trace_id"] not in trace_ids: trace_ids.append(a["trace_id"])
ctx_txs = {}
for i in range(0, len(hashes), nf.HASH_BATCH):
    for t in c.get("/transactions", [("hash", h) for h in hashes[i:i + nf.HASH_BATCH]] + [("limit", 1000)]).get("transactions") or []:
        k = bf.raw_upper(t["account"])
        if k in contracts:
            ctx_txs.setdefault(k, []).append([int(t["lt"]), (t.get("account_state_before") or {}).get("code_hash"), (t.get("account_state_after") or {}).get("code_hash")])
for v in ctx_txs.values(): v.sort()
bundle["contract_txs"] = ctx_txs
mark("contract code", n0)
n0 = c.n; bf.deleted_contracts(c, people, bundle); mark("deleted", n0)
n0 = c.n; traces = {}
for i in range(0, len(trace_ids), bf.TRACE_BATCH): bf.fetch_traces(c, trace_ids[i:i + bf.TRACE_BATCH], traces, bundle)
bundle["settlement_traces"] = traces; bundle["jetton_metadata"] = bf.jetton_metadata(c, bundle); mark("money traces", n0)
collector_requests, collector_seconds = c.n, round(time.monotonic() - t0, 1)

states = tc.accounts(bundle["wallet_states"], bundle["account_states"])
ctx = nft_deals.Context(registry=reg, account_states=states, kinds={a: k.is_wallet for a, k in accounts.classify(states, reg).items()},
                        contract_txs=ctx_txs, escrow_data=bundle["escrow_data"], trace_flows={t: tc.flows(x) for t, x in traces.items()},
                        jetton_meta=bundle["jetton_metadata"])
key = lambda nft, d: (nft, d["kind"], d["seller"], d["buyer"], d["time"], tuple(p["minimal_units"] for p in d.get("payment") or []), d.get("marketplace"))
mine = set()
for nft, group in by_nft.items():
    transfers = sorted((tc.ownership_change(a) for a in group), key=lambda t: (t["lt"], t["action_id"]))
    raw_l = [a for a in lists if tc.concerns(a, nft) and a.get("success")]
    f = nft_deals.of_nft(nft, transfers, [tc.listing(a, nft) for a in raw_l if a["type"] in tc.LISTING_TYPES],
                         [s for s in map(tc.auction_start, raw_l) if s], None, ctx)
    mine |= {key(nft, d) for d in f.sales + f.owner_changes + f.swaps if WALLET in (d["seller"], d["buyer"])}
truth = set(); c2 = Counting(client); min_utime = min(int(a["start_utime"]) for a in acts)
for nft in nfts:
    r = analyze(nf.collect(c2, nft), reg)
    for d in r.get("sales", []) + r.get("owner_changes_via_contract", []) + r.get("swaps", []):
        if WALLET in (d["seller"], d["buyer"]) and datetime.fromisoformat(d["time"].replace("Z", "+00:00")).timestamp() > min_utime:
            truth.add(key(nft, d))
out = {"wallet": WALLET, "actions": len(acts), "nfts": len(nfts), "gap_pairs": len(pairs), "gap_rows": len(rows),
       "transfers_added": added, "listings_added": added_l, "collector_requests": collector_requests, "collector_seconds": collector_seconds,
       "steps": steps, "truth_requests": c2.n, "deals_collector": len(mine), "deals_truth": len(truth), "same": len(mine & truth),
       "only_collector": sorted(mine - truth), "only_truth": sorted(truth - mine)}
OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str))
print(json.dumps({k: v for k, v in out.items() if not k.startswith("only")}, ensure_ascii=False), "only_collector", len(out["only_collector"]), "only_truth", len(out["only_truth"]))
client.close()
