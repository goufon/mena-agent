"""Load the traits of registry gift collections into our store (ADR-0079).

    python -I scripts/sync_gifts.py                 # collections not loaded yet
    python -I scripts/sync_gifts.py --older DAYS    # also those loaded more than DAYS ago (new gifts)
    python -I scripts/sync_gifts.py --only "Snoop Dogg"
    python -I scripts/sync_gifts.py --quick           # new gifts only: newest transactions first (minutes)

One request per 1000 gifts; the first full load is ~1500 requests. Only traits are stored:
owners and listings are asked fresh at search time. Safe to stop and run again.
"""

from __future__ import annotations

import argparse
import time

from dotenv import load_dotenv

from mena_agent.registry import load
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.gifts.store import GiftStore, sync_many


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--older", type=float, default=None, help="reload collections loaded more than DAYS ago")
    ap.add_argument("--only", default=None, help="one collection by name")
    ap.add_argument("--quick", action="store_true", help="loaded collections: only gifts with new transactions")
    ap.add_argument("--retries", type=int, default=1, help="tries again for collections that failed, after a pause")
    a = ap.parse_args()
    registry = load()
    entries = [registry.collection_by_name(a.only)] if a.only else registry.gift_collections()
    store = GiftStore()
    with ToncenterClient() as client:
        if a.quick:
            loaded = [e for e in entries if store.full_at(e.address) is not None]
            first = [e for e in entries if store.full_at(e.address) is None]
            failed = sync_many(lambda address: store.update(client, address), loaded, retries=a.retries,
                               report=lambda line: print("быстро, новых: " + line, flush=True))
        else:
            first = [e for e in entries if (at := store.full_at(e.address)) is None
                     or (a.older is not None and time.time() - at >= a.older * 86400)]
            failed = []
        failed += sync_many(lambda address: store.sync(client, address), first, retries=a.retries,
                            report=lambda line: print(line, flush=True))
    if failed:
        print("не загружены, остались прежние данные: " + ", ".join(failed), flush=True)
    store.close()
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
