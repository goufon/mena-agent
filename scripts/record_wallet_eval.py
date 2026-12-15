"""Freeze the wallet tools' outputs for the agent eval (scripts/eval_wallet.py).

The model is then graded on the same data every run, and Toncenter is not touched during
the eval. The trader is not fetched again: his deals are the recorded fixture already checked
against the NFT histories (168/168) and TonAPI, so his truth does not drift with new trades.

    PYTHONPATH=$PWD python scripts/record_wallet_eval.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "datasets" / "wallet_eval"
FIX = ROOT / "tests" / "fixtures" / "wallet"

SAMPLE_CLUSTER = ["0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359",
                  "0:c3024bd6e12d940d4a63f50f7e7373ce85908c74e5ac74c127861703b77a4438",
                  "0:86f82f6a00d595bad3d479a03a40f58bfacae6ec36c1430cbf6feff54488310e"]
RING_NFT = "0:4fd3e88baafc814f6dc0d66c0fab9b2b5d5e7bee2107309825fe87e9d4a875b1"
TRADER = "0:05600397a5606491fc8c46c90734639c318d0c2eaa770a60807a26291a2a9ead"


def ring_wallets() -> list[str]:
    """The five wallets of the 17.09.2024 ring: sellers of the 60-GRAM sales that day."""
    rows = json.loads((FIX / "round_trips_nft_sales.json").read_text())["sales"][RING_NFT]
    return list(dict.fromkeys(r["seller"] for r in rows if r["time"].startswith("2024-09-17")))


def main() -> None:
    load_dotenv(ROOT / ".env")
    from mena_agent.tools.wallet import get_wallets
    from mena_agent.tools.wallet.profile import profile

    OUT.mkdir(parents=True, exist_ok=True)
    jobs = {"sample_cluster": SAMPLE_CLUSTER, "sample_main": SAMPLE_CLUSTER[:1], "ring": ring_wallets(),
            "never_used": ["0:" + "d" * 64]}  # an address nobody has used: what the tool really says
    only = set(sys.argv[1:])
    for name, addresses in jobs.items():
        if only and name not in only:
            continue
        result = get_wallets(addresses)
        (OUT / f"{name}.json").write_text(json.dumps({"addresses": addresses, "result": result}, ensure_ascii=False, indent=1))
        print(name, len(addresses), "wallets; errors:", result["errors"], flush=True)
    if not only or "trader" in only:
        deals = json.loads((FIX / f"profile_deals_{TRADER.replace(':', '_')}.json").read_text())
        (OUT / "trader.json").write_text(json.dumps({"addresses": [TRADER], "result": {**profile(deals), "errors": []}},
                                                    ensure_ascii=False, indent=1))
        print("trader from the checked fixture")


if __name__ == "__main__":
    main()
