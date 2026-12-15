"""Record a wallet deals bundle + the truth from the NFT history of every NFT in its window (tests/test_wallet_deals.py).
Args: ROOT WALLET OUTDIR. Example: python scripts/record_wallet_deals.py . 0:f8bd… tests/fixtures/wallet"""
import json, sys, time
from datetime import datetime
from pathlib import Path
ROOT = Path(sys.argv[1]); sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")
from mena_agent.chain import toncenter as tc
from mena_agent.registry import load
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.nft_history import fetch as nf
from mena_agent.tools.nft_history.analyze import analyze
from mena_agent.tools.wallet import deals as wd

reg = load(); W = tc.raw(sys.argv[2]); out = Path(sys.argv[3])
class Counting:
    def __init__(self, c): self.c, self.n = c, 0
    def get(self, *a, **k): self.n += 1; return self.c.get(*a, **k)
    def post(self, *a, **k): self.n += 1; return self.c.post(*a, **k)
client = ToncenterClient(); c = Counting(client); t0 = time.monotonic()
b = wd.collect(c, W)
req, sec = c.n, round(time.monotonic() - t0, 1)
got = wd.deals(b, reg)
key = lambda nft, d: [nft, d["kind"], d["seller"], d["buyer"], d["time"], [p["minimal_units"] for p in d.get("payment") or []], d.get("marketplace")]
mine = sorted(key(d["nft"], d) for k in ("sales", "owner_changes", "swaps") for d in got[k])
truth = []
for nft in sorted({tc.raw(a["details"]["nft_item"]) for a in b["actions"]}):
    r = analyze(nf.collect(client, nft), reg)
    for d in r.get("sales", []) + r.get("owner_changes_via_contract", []) + r.get("swaps", []):
        if W in (d["seller"], d["buyer"]) and datetime.fromisoformat(d["time"].replace("Z", "+00:00")).timestamp() > b["window_start_utime"]:
            truth.append(key(nft, d))
truth.sort()
name = W.replace(":", "_")
(out / f"deals_{name}.json").write_text(json.dumps(b, ensure_ascii=False, separators=(",", ":")))
(out / f"deals_{name}.expected.json").write_text(json.dumps({"source": "NFT history of every NFT in the window, recorded with the bundle", "deals": truth}, ensure_ascii=False, indent=1))
print(W[:10], "requests", req, "s", sec, "gaps", b.get("gaps"), "deals", len(mine), "truth", len(truth), "same", len([x for x in mine if x in truth]), "errors", b["errors"])
client.close()
