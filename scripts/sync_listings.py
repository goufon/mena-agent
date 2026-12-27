"""Sync the local SQLite active-listings & true-floor index for Telegram gifts (Stage 2.3).

Usage:
    .venv/bin/python scripts/sync_listings.py --only "Money Pots"   # full index for one collection (~15-30s)
    .venv/bin/python scripts/sync_listings.py --quick               # incremental lt-update for already indexed collections
    .venv/bin/python scripts/sync_listings.py                       # full index for collections not indexed yet
    .venv/bin/python scripts/sync_listings.py --older 1             # re-index collections older than 1 day
    .venv/bin/python scripts/sync_listings.py --only "Money Pots" --models  # also print per-model floor map
"""

from __future__ import annotations

import argparse
import time
from fractions import Fraction
from pathlib import Path

from dotenv import load_dotenv

from mena_agent.chain.units import GRAM_DECIMALS, fmt
from mena_agent.registry import load
from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.gifts.store import GiftStore
from mena_agent.tools.offer.fetch import _collection_liquidity

_ROOT = Path(__file__).resolve().parents[1]


def _g(nano: int | None) -> str:
    return fmt(Fraction(nano, 10**GRAM_DECIMALS)) if nano is not None else "—"


def main() -> None:
    load_dotenv(_ROOT / ".env")
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=None, help="One gift collection by name")
    ap.add_argument("--quick", action="store_true", help="Incremental update (sort_by_last_transaction_lt) for indexed collections")
    ap.add_argument("--older", type=float, default=None, help="Re-index collections whose listing index is older than DAYS")
    ap.add_argument("--backfill-auction-ends", action="store_true", help="Populate auction_end_ts & listing_kind for indexed teleitem listings")
    ap.add_argument("--prune-snapshots", action="store_true", help="Prune unused per-model and >14d floor_snapshot rows + WAL checkpoint")
    ap.add_argument("--liquidity", action="store_true", help="Measure & cache live collection_liquidity and recent real sale prices")
    ap.add_argument("--models", action="store_true", help="Print per-model floor map after syncing")
    a = ap.parse_args()

    registry = load()
    if a.only:
        entry = registry.collection_by_name(a.only)
        if entry is None or not entry.gift:
            raise SystemExit(f"Коллекция подарков «{a.only}» не найдена в реестре")
        entries = [entry]
    else:
        entries = registry.gift_collections()

    store = GiftStore()
    failed: list[str] = []
    try:
        if a.prune_snapshots:
            started = time.time()
            res = store.prune_floor_snapshots(max_age_days=14)
            dt = time.time() - started
            print(
                f"prune floor_snapshot: удалено per-model {res['deleted_model_rows']}, "
                f"старше 14д {res['deleted_old_rows']} за {dt:.1f} с",
                flush=True,
            )
            return
        with ToncenterClient() as client:
            if a.backfill_auction_ends:
                started = time.time()
                caddr = entries[0].address if a.only else None
                res = store.backfill_auction_ends(client, registry, collection=caddr)
                dt = time.time() - started
                print(
                    f"backfill auction_end_ts: проверено {res['checked']}, обновлено {res['updated']}, "
                    f"удалено истёкших {res['expired_removed']} за {dt:.1f} с",
                    flush=True,
                )
                return
            if a.liquidity:
                ok_cnt = 0
                for entry in entries:
                    if store.synced_at(entry.address) is None:
                        continue
                    started = time.time()
                    liq = _collection_liquidity(client, registry, entry.address, store=store)
                    dt = time.time() - started
                    if liq is None:
                        failed.append(entry.name)
                        print(f"ликвидность: {entry.name} — НЕТ ДАННЫХ ({dt:.1f} с)", flush=True)
                    else:
                        ok_cnt += 1
                        med = _g(liq.get("recent_sale_median_nano"))
                        mx = _g(liq.get("recent_sale_max_nano"))
                        print(
                            f"ликвидность: {entry.name} — {liq['liquidity_tier'].upper()} "
                            f"(~{liq['sales_per_day']}/дн, продаж {liq['confirmed_sales']}, "
                            f"мед. {med} / макс. {mx} GRAM) за {dt:.1f} с",
                            flush=True,
                        )
                print(f"Готово: обновлена ликвидность по {ok_cnt} коллекциям.", flush=True)
                return
            for entry in entries:
                synced_at = store.listing_synced_at(entry.address)
                started = time.time()
                if a.quick and synced_at is not None:
                    res = store.update_listings(client, entry.address, registry)
                    mode = "быстро"
                elif a.quick:
                    continue
                elif a.older is not None and synced_at is not None and (time.time() - synced_at) < a.older * 86_400:
                    continue
                elif a.only is None and a.older is None and synced_at is not None:
                    continue
                else:
                    res = store.sync_listings(client, entry.address, registry)
                    mode = "полно"

                dt = time.time() - started
                if res is None:
                    failed.append(entry.name)
                    print(f"{mode}: {entry.name} — ОШИБКА ({dt:.0f} с)", flush=True)
                else:
                    print(
                        f"{mode}: {entry.name} — на продаже {res['on_sale']} (с ценой {res['priced']}, скрыто {res['hidden']}), "
                        f"истинный флор {_g(res['floor_nano'])} GRAM за {dt:.1f} с",
                        flush=True,
                    )
                    if a.models:
                        print(f"  Карта цен моделей ({entry.name}):", flush=True)
                        for m in store.model_price_map(entry.address, limit=30):
                            print(
                                f"    - {m['model']}: флор {_g(m['floor_nano'])} GRAM, медиана {_g(m['median_nano'])} GRAM "
                                f"(на продаже {m['on_sale']}/{m['total']}, с ценой {m['priced']})",
                                flush=True,
                            )
    finally:
        store.close()

    if failed:
        print("Не удалось обновить: " + ", ".join(failed), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
