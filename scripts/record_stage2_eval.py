"""Record frozen real-mainnet snapshots for scripts/eval_stage2.py into datasets/stage2_eval/.

Mirrors scripts/record_wallet_eval.py: runs the real tools against live Toncenter v3
and local gifts.sqlite once, saving exact concise outputs so every pass^3 attempt and
model comparison sees the exact same real-world mainnet data (162-NFT wallet, 61k Snoop
Doggs repdigits, live Fragment auctions, live Getgems/Marketapp deals, live Plush Pepes
unlisted holders).

    PYTHONPATH=$PWD .venv/bin/python scripts/record_stage2_eval.py
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "datasets" / "stage2_eval"

REAL_WALLET = "0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359"


def main() -> None:
    load_dotenv(ROOT / ".env")
    from mena_agent.ton.toncenter import ToncenterClient
    from mena_agent.tools.gifts import get_gift_search
    from mena_agent.tools.market import get_market_search
    from mena_agent.tools.portfolio import get_portfolio

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    client = ToncenterClient()
    try:
        tasks = [
            ("portfolio_real.json", lambda: get_portfolio(REAL_WALLET, response_format="concise", client=client)),
            ("gifts_repdigit_real.json", lambda: get_gift_search(["Snoop Doggs"], pattern="repdigit", order="cheapest", client=client)),
            ("market_listings_usernames_real.json", lambda: get_market_search(
                scope="listings", collection="Telegram Usernames", limit=5, client=client)),
            ("market_deals_real.json", lambda: get_market_search(
                scope="deals", deal_kind="all", limit=6, client=client)),
            ("market_holders_plush_pepes_real.json", lambda: get_market_search(
                scope="holders", collection="Plush Pepes", owner_active_days=30, limit=5, client=client)),
        ]
        for fname, fn in tasks:
            t0 = time.time()
            res = fn()
            dt = time.time() - t0
            path = OUT_DIR / fname
            path.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
            errs = res.get("errors") or []
            print(f"saved {fname:38s} in {dt:5.2f}s | errors={errs}", flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    main()
