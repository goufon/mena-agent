"""Cross-check the jetton tool against TonAPI (second source only; spec 06, plan task 8).

Per jetton: total supply, admin, holder count (ours: exact or a range), top-5 holders, price in GRAM now.
TonAPI's holder count and rate are its own numbers; a mismatch is investigated to its cause, not fitted.

    PYTHONPATH=$PWD python -I scripts/bench/jetton_check.py
"""

from __future__ import annotations

import json
import sys
from fractions import Fraction
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main() -> None:
    load_dotenv(ROOT / ".env")
    from mena_agent.chain.toncenter import raw
    from mena_agent.chain.units import fmt
    from mena_agent.ton.address import to_friendly
    from mena_agent.ton.tonapi import tonapi_client
    from mena_agent.tools.jetton import get_jetton

    names = ("usdt", "stonks", "fake_stonks", "topblast_traded", "honeypot_usdt")
    targets = [(n, json.loads((ROOT / "datasets" / "jetton_eval" / f"{n}.json").read_text())["address"]) for n in names]
    # a traded jetton for the price check: SCALE, address from DeDust's asset list (tests/fixtures/jetton)
    dedust = json.loads((ROOT / "tests" / "fixtures" / "jetton" / "dedust_assets.json").read_text())["response"]
    targets.append(("scale", raw(next(a["address"] for a in dedust if a.get("symbol") == "SCALE"))))
    api = tonapi_client()
    bad = 0
    for name, address in targets:
        ours = get_jetton(address, response_format="detailed")
        theirs = api.get(f"/jettons/{to_friendly(address)}")
        holders = api.get(f"/jettons/{to_friendly(address)}/holders", {"limit": 5})
        rates = api.get("/rates", {"tokens": to_friendly(address), "currencies": "ton"})
        decimals = int(theirs["metadata"].get("decimals", 9))
        supply = fmt(Fraction(int(theirs["total_supply"]), 10**decimals))
        their_admin = raw((theirs.get("admin") or {}).get("address"))
        our_admin = ours["governance"]["admin_address"]
        count = ours["holders"]["count"]
        their_top = [raw(h["owner"]["address"]) for h in holders.get("addresses", [])]
        our_top = [h["owner"] for h in ours["holders"]["top"][:5]]
        rate = next(iter(rates.get("rates", {}).values()), {}).get("prices", {}).get("TON")
        our_price = ours["price"]["now"]["gram"]
        checks = {
            "supply": ours["supply"]["total"] == supply,
            "admin": our_admin == their_admin or (our_admin is None and their_admin in (None, "0:" + "0" * 64)),
            # exact counts: Toncenter and TonAPI index separately; SCALE 2026-11-20: 25063 vs 25064, and
            # Toncenter has no holder #25064 (checked by offset) -> a difference of sources, allowed up to 0.1 %
            "holders": abs(count["exact"] - theirs.get("holders_count", 0)) <= max(1, count["exact"] // 1000)
            if count["exact"] is not None
            else (count["at_least"] <= theirs.get("holders_count", 0)),
            "top5": our_top == their_top,
            "price±5%": None if not (rate and our_price) else abs(float(our_price) / rate - 1) <= 0.05,
        }
        bad += sum(v is False for v in checks.values())
        print(name, checks, "| holders ours", count, "TonAPI", theirs.get("holders_count"),
              "| price ours", our_price, "TonAPI", rate)
    print("расхождений:", bad)


if __name__ == "__main__":
    main()
