"""Add escrow_data (bundle v5) to bundles recorded before it existed.

    python scripts/add_escrow_data.py FILE_OR_DIR...

Everything else in the bundle stays frozen; only the data cells of
escrows with a current registry code are fetched now. That is sound
because the fields we read (owners, fee wallet, supervisor) are fixed at
deploy and never change (menabarter/contract README, «Trust model»).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from mena_agent.registry import load
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.chain.bundle_fetch import escrow_data


def main() -> None:
    load_dotenv()
    files = [p for arg in sys.argv[1:] for p in (sorted(Path(arg).glob("*.json")) if Path(arg).is_dir() else [Path(arg)])]
    codes = frozenset(load().escrow_codes)
    with ToncenterClient() as client:
        for f in files:
            bundle = json.loads(f.read_text(encoding="utf-8"))
            if "account_states" not in bundle:
                continue
            before = len(bundle["errors"])
            data = escrow_data(client, bundle, codes)
            if not data and len(bundle["errors"]) == before:
                continue  # no current escrow in this bundle: leave the file untouched
            bundle["escrow_data"] = data
            bundle["escrow_data_fetched_at"] = int(time.time())  # the rest keeps its own fetched_at and version
            f.write_text(json.dumps(bundle, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{f.name}: escrow_data {len(bundle['escrow_data'])}, new errors {bundle['errors'][before:]}")


if __name__ == "__main__":
    main()
