"""Our own store of gift traits (ADR-0079): one SQLite file, no server.

Traits of a gift (model, backdrop, symbol) never change after it is minted, so they are
kept here and searched locally. Owners and listings change all the time: they are never
stored — the search asks Toncenter for them fresh, only for the gifts that fit.

Per gift: the address (32 bytes), the collection and trait ids, the number — and the same
in the search index. The gift's name is not stored: it is the registry's gift name and the number. WAL lets searches read while a sync writes.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

from mena_agent.sqlite_util import get_user_version, open_sqlite, set_user_version, wal_checkpoint, write_tx
from mena_agent.ton.toncenter import ToncenterClient, ToncenterError

from .fetch import (
    all_gifts, detect_unflagged_sales, fresh_states, fresh_states_by_address,
    recent_gifts, recent_listing_changes, recent_price_change_events, sale_prices,
)
from .patterns import RARE_PREMIUM_BACKDROPS, valuation_patterns

DEFAULT_PATH = Path(__file__).resolve().parents[3] / ".cache" / "gifts.sqlite"
TRAITS = ("model", "backdrop", "symbol")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS collection(id INTEGER PRIMARY KEY, address TEXT NOT NULL UNIQUE, synced_at REAL, gifts INTEGER);
CREATE TABLE IF NOT EXISTS trait(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, value TEXT NOT NULL, UNIQUE(kind, value));
CREATE TABLE IF NOT EXISTS gift(
    address BLOB PRIMARY KEY, collection INTEGER NOT NULL, number INTEGER,
    model INTEGER, backdrop INTEGER, symbol INTEGER) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gift_traits ON gift(collection, model, backdrop, symbol);
CREATE TABLE IF NOT EXISTS listing(
    address BLOB PRIMARY KEY,
    collection INTEGER NOT NULL,
    sale_contract TEXT,
    price_nano INTEGER,
    price_kind TEXT NOT NULL,
    updated_at REAL NOT NULL,
    auction_end_ts INTEGER,
    listing_kind TEXT NOT NULL DEFAULT 'fixed_sale'
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS listing_coll_price ON listing(collection, price_kind, price_nano);
CREATE TABLE IF NOT EXISTS listing_sync(
    collection INTEGER PRIMARY KEY,
    full_at REAL,
    quick_at REAL,
    max_lt INTEGER,
    on_sale_count INTEGER NOT NULL DEFAULT 0,
    priced_count INTEGER NOT NULL DEFAULT 0,
    floor_nano INTEGER
);
CREATE TABLE IF NOT EXISTS floor_snapshot(
    collection INTEGER NOT NULL,
    model INTEGER,
    ts REAL NOT NULL,
    floor_nano INTEGER,
    median_nano INTEGER,
    priced_count INTEGER NOT NULL,
    on_sale_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS floor_snap_coll_ts ON floor_snapshot(collection, model, ts);
CREATE TABLE IF NOT EXISTS collection_liquidity(
    collection INTEGER PRIMARY KEY,
    sales_per_day REAL,
    transfers_per_day REAL,
    buy_to_list_ratio REAL,
    liquidity_tier TEXT,
    confirmed_sales INTEGER,
    recent_sale_min_nano INTEGER,
    recent_sale_median_nano INTEGER,
    recent_sale_max_nano INTEGER,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS trait_sales_30d(
    collection INTEGER NOT NULL,
    trait_kind TEXT NOT NULL,
    trait_value TEXT NOT NULL,
    trait_total INTEGER NOT NULL,
    checked INTEGER NOT NULL,
    sampled INTEGER NOT NULL DEFAULT 0,
    transfers_30d INTEGER NOT NULL DEFAULT 0,
    sales_count INTEGER NOT NULL DEFAULT 0,
    min_nano INTEGER,
    median_nano INTEGER,
    p75_nano INTEGER,
    max_nano INTEGER,
    last_sale_ts INTEGER,
    recent_sales_json TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (collection, trait_kind, trait_value)
);
CREATE TABLE IF NOT EXISTS sync_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class GiftStore:
    SCHEMA_VERSION = 4

    def __init__(self, path: Path = DEFAULT_PATH) -> None:
        self._db = open_sqlite(path)
        if get_user_version(self._db) < self.SCHEMA_VERSION:
            with write_tx(self._db):
                cur_ver = get_user_version(self._db)
                if cur_ver < self.SCHEMA_VERSION:
                    for stmt in _SCHEMA.split(";"):
                        s = stmt.strip()
                        if s:
                            self._db.execute(s)
                    columns = {r[1] for r in self._db.execute("PRAGMA table_info(collection)")}
                    listing_cols = {r[1] for r in self._db.execute("PRAGMA table_info(listing)")}
                    ts30_cols = {r[1] for r in self._db.execute("PRAGMA table_info(trait_sales_30d)")}
                    if "full_at" not in columns:
                        self._db.execute("ALTER TABLE collection ADD COLUMN full_at REAL")
                        self._db.execute("UPDATE collection SET full_at = synced_at")
                    if "max_lt" not in columns:
                        self._db.execute("ALTER TABLE collection ADD COLUMN max_lt INTEGER")
                    if "auction_end_ts" not in listing_cols:
                        self._db.execute("ALTER TABLE listing ADD COLUMN auction_end_ts INTEGER")
                    if "listing_kind" not in listing_cols:
                        self._db.execute("ALTER TABLE listing ADD COLUMN listing_kind TEXT NOT NULL DEFAULT 'fixed_sale'")
                    # Fail-safe migration (v0/v1/v2 -> v3 ONLY): legacy unverified Teleitem rows
                    # (`sale_contract IS NULL`) include unstarted Fragment auctions whose low starting
                    # bids would poison fixed floors; mark them `auction` until live-verified as
                    # `is_buy_now=True` by `backfill_auction_ends` / `sync_listings` / `update_listings`.
                    if cur_ver < 3:
                        self._db.execute(
                            "UPDATE listing SET listing_kind = 'auction' "
                            "WHERE auction_end_ts IS NOT NULL OR sale_contract IS NULL"
                        )
                    if "p75_nano" not in ts30_cols:
                        self._db.execute("ALTER TABLE trait_sales_30d ADD COLUMN p75_nano INTEGER")
                    if "recent_sales_json" not in ts30_cols:
                        self._db.execute("ALTER TABLE trait_sales_30d ADD COLUMN recent_sales_json TEXT")
                    set_user_version(self._db, self.SCHEMA_VERSION)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> GiftStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _trait_id(self, kind: str, value: str | None) -> int | None:
        if value is None:
            return None
        self._db.execute("INSERT OR IGNORE INTO trait(kind, value) VALUES (?, ?)", (kind, value))
        return self._db.execute("SELECT id FROM trait WHERE kind = ? AND value = ?", (kind, value)).fetchone()[0]

    def _collection_id(self, address: str) -> int:
        self._db.execute("INSERT OR IGNORE INTO collection(address) VALUES (?)", (address,))
        return self._db.execute("SELECT id FROM collection WHERE address = ?", (address,)).fetchone()[0]

    def sync(self, client: ToncenterClient, collection: str, *, now: Callable[[], float] = time.time) -> int | None:
        """Download the whole collection and store its traits; the number of gifts, or None when the
        download failed or was cut (then the store keeps what it had)."""
        try:
            gifts, complete, top = all_gifts(client, collection)
        except ToncenterError:
            return None
        if not complete:
            return None
        with write_tx(self._db):  # one transaction: a search never sees half a collection
            cid = self._put(collection, gifts)
            self._db.execute("UPDATE collection SET synced_at = ?, full_at = ?, gifts = ?, max_lt = ? WHERE id = ?",
                             (now(), now(), len(gifts), top, cid))
        return len(gifts)

    def update(self, client: ToncenterClient, collection: str, *, now: Callable[[], float] = time.time) -> int | None:
        """Quick update: only the gifts with transactions newer than the last update (new ones are among them);
        the number of new gifts, or None when the collection was never fully loaded or the download failed."""
        row = self._db.execute("SELECT id, max_lt, full_at FROM collection WHERE address = ?", (collection,)).fetchone()
        if row is None or row[2] is None:
            return None
        cid, since = row[0], row[1]
        known = lambda address: self._db.execute(  # noqa: E731
            "SELECT 1 FROM gift WHERE address = ?", (bytes.fromhex(address.split(":")[1]),)).fetchone() is not None
        try:
            gifts, complete, top = recent_gifts(client, collection, since, known)
        except ToncenterError:
            return None
        if not complete:
            return None
        new = sum(not known(g["address"]) for g in gifts)
        with write_tx(self._db):
            self._put(collection, gifts)
            count = self._db.execute("SELECT COUNT(*) FROM gift WHERE collection = ?", (cid,)).fetchone()[0]
            self._db.execute("UPDATE collection SET synced_at = ?, gifts = ?, max_lt = MAX(COALESCE(max_lt, 0), ?) "
                             "WHERE id = ?", (now(), count, top or 0, cid))
        return new

    def _put(self, collection: str, gifts: list[dict]) -> int:
        cid = self._collection_id(collection)
        rows = [(bytes.fromhex(g["address"].split(":")[1]), cid, g["number"],
                 *(self._trait_id(t, g[t]) for t in TRAITS)) for g in gifts]
        self._db.executemany("INSERT OR REPLACE INTO gift VALUES (?, ?, ?, ?, ?, ?)", rows)
        return cid

    def full_at(self, collection: str) -> float | None:
        row = self._db.execute("SELECT full_at FROM collection WHERE address = ?", (collection,)).fetchone()
        return row[0] if row else None

    def synced_at(self, collection: str) -> float | None:
        row = self._db.execute("SELECT synced_at FROM collection WHERE address = ?", (collection,)).fetchone()
        return row[0] if row else None

    def get(self, address: str) -> dict | None:
        """One gift by raw address (`0:<hex>`), or None if absent from the store."""
        parts = address.split(":", 1)
        if len(parts) != 2 or parts[0] != "0":
            return None
        try:
            key = bytes.fromhex(parts[1])
        except ValueError:
            return None
        joins = " ".join(f"LEFT JOIN trait t_{t} ON t_{t}.id = g.{t}" for t in TRAITS)
        row = self._db.execute(
            f"SELECT c.address, g.number, t_model.value, t_backdrop.value, t_symbol.value "
            f"FROM gift g JOIN collection c ON c.id = g.collection {joins} WHERE g.address = ?", (key,)).fetchone()
        if row is None:
            return None
        return {"address": address, "collection": row[0], "number": row[1],
                "model": row[2], "backdrop": row[3], "symbol": row[4]}

    def find(self, collections: list[str], wanted: dict[str, str]) -> list[dict]:
        """Gifts of these collections whose traits are exactly the wanted values."""
        where = [f"c.address IN ({','.join('?' * len(collections))})"]
        args: list = list(collections)
        for trait, value in wanted.items():
            if trait not in TRAITS:
                raise ValueError(trait)
            where.append(f"t_{trait}.value = ?")
            args.append(value)
        joins = " ".join(f"LEFT JOIN trait t_{t} ON t_{t}.id = g.{t}" for t in TRAITS)
        rows = self._db.execute(
            f"SELECT g.address, c.address, g.number, t_model.value, t_backdrop.value, t_symbol.value "
            f"FROM gift g JOIN collection c ON c.id = g.collection {joins} WHERE {' AND '.join(where)}", args).fetchall()
        return [{"address": "0:" + r[0].hex(), "collection": r[1], "number": r[2],
                 "model": r[3], "backdrop": r[4], "symbol": r[5]} for r in rows]

    def values(self, collections: list[str], trait: str) -> set[str]:
        """Every value of a trait that the gifts of these collections have (for matching what the user typed)."""
        if trait not in TRAITS:
            raise ValueError(trait)
        rows = self._db.execute(
            f"SELECT DISTINCT t.value FROM gift g JOIN trait t ON t.id = g.{trait} JOIN collection c ON c.id = g.collection "
            f"WHERE c.address IN ({','.join('?' * len(collections))})", collections).fetchall()
        return {r[0] for r in rows}

    def combo_stats(self, collections: list[str]) -> tuple[dict[tuple[str, str | None, str | None], int], dict[str, int]]:
        """Local population counts: ((coll, model, backdrop) -> count, coll -> total_gifts)."""
        if not collections:
            return {}, {}
        placeholders = ",".join("?" * len(collections))
        totals_rows = self._db.execute(
            f"SELECT c.address, COUNT(*) FROM gift g JOIN collection c ON c.id = g.collection "
            f"WHERE c.address IN ({placeholders}) GROUP BY c.address",
            collections,
        ).fetchall()
        totals = {r[0]: r[1] for r in totals_rows}
        combo_rows = self._db.execute(
            f"SELECT c.address, t_m.value, t_b.value, COUNT(*) FROM gift g "
            f"JOIN collection c ON c.id = g.collection "
            f"LEFT JOIN trait t_m ON t_m.id = g.model "
            f"LEFT JOIN trait t_b ON t_b.id = g.backdrop "
            f"WHERE c.address IN ({placeholders}) GROUP BY c.address, t_m.value, t_b.value",
            collections,
        ).fetchall()
        combos = {(r[0], r[1], r[2]): r[3] for r in combo_rows}
        return combos, totals

    # --- Active listing & true floor index (Stage 2.3) ---

    @staticmethod
    def _addr_bytes(address: str | None) -> bytes | None:
        if not address:
            return None
        parts = address.split(":", 1)
        if len(parts) != 2 or parts[0] != "0":
            return None
        try:
            return bytes.fromhex(parts[1])
        except ValueError:
            return None

    @staticmethod
    def _median_int(sorted_vals: list[int]) -> int | None:
        n = len(sorted_vals)
        if n == 0:
            return None
        mid = n // 2
        return sorted_vals[mid] if n % 2 else (sorted_vals[mid - 1] + sorted_vals[mid]) // 2

    def _listing_row(self, g: dict, cid: int, price, ts: float) -> tuple | None:
        key = self._addr_bytes(g.get("address"))
        if key is None:
            return None
        if price is not None and price.complete:
            return None
        if price is not None and price.nano > 0:
            kind, nano = "priced", int(price.nano)
        elif price is not None and price.jettons:
            kind, nano = "jettons", None
        else:
            kind, nano = "hidden", None
        auc_end = getattr(price, "auction_end_ts", None) if price is not None else None
        lkind = getattr(price, "listing_kind", None) or ("auction" if auc_end is not None else "fixed_sale")
        return (key, cid, g.get("sale_contract"), nano, kind, ts, auc_end, lkind)

    def _record_snapshots(self, cid: int, ts: float) -> tuple[int, int, int | None, int]:
        """Compute collection fixed-sale floor stats from active `listing` rows and append 1 collection snapshot.

        Returns `(on_sale_count, fixed_priced_count, fixed_floor_nano, hidden_count)` where `hidden_count`
        counts only active rows without a decoded GRAM price (never counting active priced auctions as hidden).
        """
        now_i = int(ts)
        rows = self._db.execute(
            "SELECT price_kind, price_nano, listing_kind, auction_end_ts FROM listing "
            "WHERE collection = ? AND (auction_end_ts IS NULL OR auction_end_ts > ?)",
            (cid, now_i),
        ).fetchall()
        on_sale_count = len(rows)
        fixed_priced = sorted(
            r[1] for r in rows
            if r[0] == "priced" and r[1] is not None and r[2] == "fixed_sale" and r[3] is None
        )
        hidden_count = sum(1 for r in rows if r[0] != "priced")
        floor_nano = fixed_priced[0] if fixed_priced else None
        med_nano = self._median_int(fixed_priced)
        self._db.execute(
            "INSERT INTO floor_snapshot(collection, model, ts, floor_nano, median_nano, priced_count, on_sale_count) "
            "VALUES (?, NULL, ?, ?, ?, ?, ?)",
            (cid, ts, floor_nano, med_nano, len(fixed_priced), on_sale_count),
        )
        return on_sale_count, len(fixed_priced), floor_nano, hidden_count

    def prune_floor_snapshots(
        self,
        *,
        max_age_days: int = 14,
        now: Callable[[], float] = time.time,
    ) -> dict:
        """Delete unused per-model snapshot rows and collection snapshots older than `max_age_days`, then checkpoint WAL."""
        now_ts = float(now())
        cutoff = now_ts - max(1, int(max_age_days)) * 86_400
        with write_tx(self._db):
            c_model = self._db.execute("DELETE FROM floor_snapshot WHERE model IS NOT NULL").rowcount
            c_old = self._db.execute("DELETE FROM floor_snapshot WHERE ts < ?", (cutoff,)).rowcount
            self._db.execute(
                "INSERT INTO sync_meta(key, value) VALUES ('floor_snapshot_pruned_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(int(now_ts)),),
            )
        wal_checkpoint(self._db, "PASSIVE")
        return {"deleted_model_rows": int(c_model or 0), "deleted_old_rows": int(c_old or 0)}

    # Above this size Toncenter's /nft/items?collection_address=...&offset=... fails with 500 on deep pages;
    # use offset-free address batching against our already-synced local `gift` catalog instead.
    LARGE_COLLECTION_THRESHOLD = 45_000

    def _stored_gifts_with_recent(self, client: ToncenterClient, collection: str) -> tuple[list[dict], bool, int | None]:
        """Refresh newly minted/transferred gifts via `recent_gifts`, then fetch fresh sale states
        for every stored gift in `collection` without using deep `offset` pagination."""
        row = self._db.execute("SELECT max_lt FROM collection WHERE address = ?", (collection,)).fetchone()
        since_lt = row[0] if row else None
        known_fn = lambda address: self._db.execute(  # noqa: E731
            "SELECT 1 FROM gift WHERE address = ?", (self._addr_bytes(address) or b"",)
        ).fetchone() is not None
        recent_top: int | None = None
        try:
            touched, _, recent_top = recent_gifts(client, collection, since_lt, known_fn)
            if touched:
                with write_tx(self._db):
                    self._put(collection, touched)
        except ToncenterError:
            pass
        stored = self.find([collection], {})
        if not stored:
            return [], False, None
        gifts, complete, top = fresh_states_by_address(client, stored)
        best_top = max([t for t in (top, recent_top, since_lt) if t is not None], default=None)
        return gifts, complete, best_top

    def sync_listings(
        self,
        client: ToncenterClient,
        collection: str,
        registry,
        *,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """Full listing index for one gift collection: every active `on_sale` gift + decoded price."""
        stored_row = self._db.execute(
            "SELECT gifts, full_at FROM collection WHERE address = ?", (collection,),
        ).fetchone()
        use_addr_batches = bool(
            stored_row and stored_row[1] is not None and (stored_row[0] or 0) >= self.LARGE_COLLECTION_THRESHOLD
        )
        if use_addr_batches:
            gifts, complete, top = self._stored_gifts_with_recent(client, collection)
        else:
            try:
                gifts, complete, top = all_gifts(client, collection)
            except ToncenterError:
                gifts, complete, top = [], False, None
            if not complete and stored_row and stored_row[1] is not None and (stored_row[0] or 0) > 0:
                gifts, complete, top = self._stored_gifts_with_recent(client, collection)
        if not complete:
            return None
        gateways = registry.gift_gateways
        active_on_sale = [
            g for g in gifts
            if g.get("on_sale") and (g.get("real_owner") or g.get("owner")) not in gateways
        ]
        prices, errs = sale_prices(client, active_on_sale, registry)
        extra_prices, extra_contracts, extra_errs = detect_unflagged_sales(client, gifts, registry)
        errs = errs + extra_errs
        if extra_contracts:
            prices = {**prices, **extra_prices}
            by_addr = {g["address"]: g for g in gifts}
            for addr, (sale_addr, seller) in extra_contracts.items():
                if seller in gateways:
                    continue
                base = by_addr.get(addr)
                if base is not None:
                    active_on_sale.append({**base, "on_sale": True, "sale_contract": sale_addr, "real_owner": seller})
        ts = now()
        with write_tx(self._db):
            cid = self._put(collection, gifts)
            self._db.execute(
                "UPDATE collection SET synced_at = ?, full_at = ?, gifts = ?, max_lt = MAX(COALESCE(max_lt, 0), ?) WHERE id = ?",
                (ts, ts, len(gifts), top or 0, cid),
            )
            self._db.execute("DELETE FROM listing WHERE collection = ?", (cid,))
            lrows = [
                row for g in active_on_sale
                if (row := self._listing_row(g, cid, prices.get(g["address"]), ts)) is not None
            ]
            if lrows:
                self._db.executemany(
                    "INSERT OR REPLACE INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    lrows,
                )
            on_sale_n, priced_n, floor_nano, hidden_n = self._record_snapshots(cid, ts)
            self._db.execute(
                "INSERT OR REPLACE INTO listing_sync(collection, full_at, quick_at, max_lt, on_sale_count, priced_count, floor_nano) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, ts, ts, top, on_sale_n, priced_n, floor_nano),
            )
        return {
            "total_gifts": len(gifts),
            "on_sale": on_sale_n,
            "priced": priced_n,
            "hidden": hidden_n,
            "floor_nano": floor_nano,
            "errors": errs,
        }

    DEFAULT_LISTING_TTL_S = 60.0

    def update_listings(
        self,
        client: ToncenterClient,
        collection: str,
        registry,
        *,
        max_pages: int = 10,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """Fast incremental listing update via `sort_by_last_transaction_lt`: fetches and
        decodes ONLY gifts with `lt > since_lt` (typically 0.3–2s for hot collections)."""
        row = self._db.execute(
            "SELECT c.id, ls.max_lt, ls.full_at FROM collection c "
            "JOIN listing_sync ls ON ls.collection = c.id WHERE c.address = ?",
            (collection,),
        ).fetchone()
        if row is None or row[2] is None:
            return None
        cid, since_lt = row[0], row[1]
        try:
            touched, complete, top = recent_listing_changes(client, collection, since_lt, max_pages=max_pages)
        except ToncenterError:
            return None
        if not complete:
            return None
        ts = now()
        if not touched:
            with write_tx(self._db):
                self._db.execute(
                    "UPDATE listing_sync SET quick_at = ?, max_lt = MAX(COALESCE(max_lt, 0), ?) WHERE collection = ?",
                    (ts, top or 0, cid),
                )
            srow = self._db.execute(
                "SELECT on_sale_count, priced_count, floor_nano FROM listing_sync WHERE collection = ?",
                (cid,),
            ).fetchone()
            on_sale_n = int(srow[0] or 0) if srow else 0
            priced_n = int(srow[1] or 0) if srow else 0
            floor_nano = srow[2] if srow else None
            return {
                "touched": 0,
                "on_sale": on_sale_n,
                "priced": priced_n,
                "hidden": on_sale_n - priced_n,
                "floor_nano": floor_nano,
                "dropped_items": [],
                "errors": [],
            }
        gateways = registry.gift_gateways
        touched_on_sale = [
            g for g in touched
            if g.get("on_sale") and (g.get("real_owner") or g.get("owner")) not in gateways
        ]
        prices, errs = sale_prices(client, touched_on_sale, registry)
        extra_prices, extra_contracts, extra_errs = detect_unflagged_sales(client, touched, registry)
        errs = errs + extra_errs
        if extra_contracts:
            prices = {**prices, **extra_prices}
        dropped_items: list[dict] = []
        with write_tx(self._db):
            self._put(collection, touched)
            for g in touched:
                key = self._addr_bytes(g.get("address"))
                if key is None:
                    continue
                addr = g["address"]
                lrow = None
                if addr in extra_contracts and extra_contracts[addr][1] not in gateways:
                    sale_addr, seller = extra_contracts[addr]
                    g_eff = {**g, "on_sale": True, "sale_contract": sale_addr, "real_owner": seller}
                    lrow = self._listing_row(g_eff, cid, prices.get(addr), ts)
                elif g.get("on_sale") and (g.get("real_owner") or g.get("owner")) not in gateways:
                    lrow = self._listing_row(g, cid, prices.get(addr), ts)
                if lrow is not None:
                    if lrow[4] == "priced" and lrow[3] is not None and lrow[7] == "fixed_sale" and lrow[6] is None:
                        old_l = self._db.execute(
                            "SELECT price_nano, listing_kind, auction_end_ts FROM listing WHERE address = ?",
                            (key,),
                        ).fetchone()
                        if (
                            old_l is not None
                            and old_l[0] is not None
                            and old_l[1] == "fixed_sale"
                            and old_l[2] is None
                            and int(old_l[0]) > 0
                            and 0 < int(lrow[3]) < int(old_l[0])
                        ):
                            dropped_items.append({
                                "nft": addr,
                                "contract": lrow[2],
                                "old_nano": int(old_l[0]),
                                "new_nano": int(lrow[3]),
                                "ts": ts,
                            })
                    self._db.execute(
                        "INSERT OR REPLACE INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        lrow,
                    )
                else:
                    self._db.execute("DELETE FROM listing WHERE address = ?", (key,))
            on_sale_n, priced_n, floor_nano, hidden_n = self._record_snapshots(cid, ts)
            count = self._db.execute("SELECT COUNT(*) FROM gift WHERE collection = ?", (cid,)).fetchone()[0]
            self._db.execute(
                "UPDATE collection SET synced_at = ?, gifts = ?, max_lt = MAX(COALESCE(max_lt, 0), ?) WHERE id = ?",
                (ts, count, top or 0, cid),
            )
            self._db.execute(
                "UPDATE listing_sync SET quick_at = ?, max_lt = MAX(COALESCE(max_lt, 0), ?), "
                "on_sale_count = ?, priced_count = ?, floor_nano = ? WHERE collection = ?",
                (ts, top or 0, on_sale_n, priced_n, floor_nano, cid),
            )
        return {
            "touched": len(touched),
            "on_sale": on_sale_n,
            "priced": priced_n,
            "hidden": hidden_n,
            "floor_nano": floor_nano,
            "dropped_items": dropped_items,
            "errors": errs,
        }

    def ensure_fresh_listings(
        self,
        client: ToncenterClient | None,
        collection: str,
        registry,
        *,
        ttl_s: float = DEFAULT_LISTING_TTL_S,
        max_pages: int = 5,
        now: Callable[[], float] = time.time,
    ) -> float | None:
        """On-demand incremental refresh for a single already-indexed collection (no cron needed).

        - Not full-indexed yet -> returns None (never blocks on a slow full sync).
        - Fresh (`age <= ttl_s`) -> 0 network calls, returns `synced_at`.
        - Stale (`age > ttl_s`) and `client` provided -> runs fast `update_listings(..., max_pages=max_pages)`
          so newly listed cheap gifts from seconds ago are immediately visible. On error, falls back
          to the existing timestamp without failing the caller."""
        synced_at = self.listing_synced_at(collection)
        if synced_at is None:
            return None
        if ttl_s >= 0 and (now() - synced_at) <= ttl_s:
            return synced_at
        if client is None:
            return synced_at
        try:
            self.update_listings(client, collection, registry, max_pages=max_pages, now=now)
        except Exception:
            return synced_at
        return self.listing_synced_at(collection)

    def listing_synced_at(self, collection: str) -> float | None:
        row = self._db.execute(
            "SELECT COALESCE(ls.quick_at, ls.full_at) FROM listing_sync ls "
            "JOIN collection c ON c.id = ls.collection WHERE c.address = ? AND ls.full_at IS NOT NULL",
            (collection,),
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def collection_floor(
        self,
        collection: str,
        *,
        exclude_address: str | None = None,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """True full-collection fixed-price floor across indexed active listings (excluding `exclude_address` and auctions)."""
        row = self._db.execute(
            "SELECT c.id, c.gifts, COALESCE(ls.quick_at, ls.full_at) FROM collection c "
            "JOIN listing_sync ls ON ls.collection = c.id WHERE c.address = ? AND ls.full_at IS NOT NULL",
            (collection,),
        ).fetchone()
        if row is None:
            return None
        cid, total_gifts, synced_at = row[0], int(row[1] or 0), float(row[2])
        now_i = int(now())
        excl = self._addr_bytes(exclude_address)
        if excl is not None:
            lrows = self._db.execute(
                "SELECT price_kind, price_nano, listing_kind, auction_end_ts FROM listing "
                "WHERE collection = ? AND address != ? AND (auction_end_ts IS NULL OR auction_end_ts > ?)",
                (cid, excl, now_i),
            ).fetchall()
        else:
            lrows = self._db.execute(
                "SELECT price_kind, price_nano, listing_kind, auction_end_ts FROM listing "
                "WHERE collection = ? AND (auction_end_ts IS NULL OR auction_end_ts > ?)",
                (cid, now_i),
            ).fetchall()
        priced = sorted(
            r[1] for r in lrows
            if r[0] == "priced" and r[1] is not None and r[2] == "fixed_sale" and r[3] is None
        )
        return {
            "min_nano": priced[0] if priced else None,
            "median_nano": self._median_int(priced),
            "on_sale_priced": len(priced),
            "on_sale_total": len(lrows),
            "checked": max(0, total_gifts - (1 if excl else 0)),
            "total": max(0, total_gifts - (1 if excl else 0)),
            "sampled": False,
            "synced_at": synced_at,
            "source": "listing_index",
        }

    def fixed_collection_floors(self) -> dict[str, dict]:
        """Current fixed-price / Buy-Now floor per indexed collection (excludes all auctions, started or unstarted)."""
        rows = self._db.execute(
            "SELECT c.address, MIN(l.price_nano), COUNT(*), COALESCE(ls.quick_at, ls.full_at) "
            "FROM listing l "
            "JOIN collection c ON c.id = l.collection "
            "JOIN listing_sync ls ON ls.collection = c.id "
            "WHERE ls.full_at IS NOT NULL "
            "  AND l.price_kind = 'priced' AND l.price_nano IS NOT NULL AND l.price_nano >= 1000000000 "
            "  AND l.listing_kind = 'fixed_sale' AND l.auction_end_ts IS NULL "
            "GROUP BY c.id"
        ).fetchall()
        return {
            str(r[0]): {
                "floor_nano": int(r[1]),
                "priced_count": int(r[2]),
                "synced_at": float(r[3]) if r[3] is not None else None,
            }
            for r in rows
            if r[1] is not None
        }

    def pattern_floor(
        self,
        collection: str,
        pattern: str,
        *,
        exclude_address: str | None = None,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """True full-population fixed-sale floor for a structural number/monochrome pattern in one indexed collection."""
        row = self._db.execute(
            "SELECT c.id, COALESCE(ls.quick_at, ls.full_at) FROM collection c "
            "JOIN listing_sync ls ON ls.collection = c.id WHERE c.address = ? AND ls.full_at IS NOT NULL",
            (collection,),
        ).fetchone()
        if row is None:
            return None
        cid, synced_at = row[0], float(row[1])
        now_i = int(now())
        excl = self._addr_bytes(exclude_address)

        traits = {tid: val for tid, val in self._db.execute("SELECT id, value FROM trait").fetchall()}
        need_traits = pattern == "monochrome"
        if need_traits:
            grows = self._db.execute(
                "SELECT g.address, g.number, g.model, g.backdrop, l.price_kind, l.price_nano, l.listing_kind, l.auction_end_ts "
                "FROM gift g LEFT JOIN listing l ON l.address = g.address WHERE g.collection = ?",
                (cid,),
            ).fetchall()
        else:
            grows = self._db.execute(
                "SELECT g.address, g.number, NULL, NULL, l.price_kind, l.price_nano, l.listing_kind, l.auction_end_ts "
                "FROM gift g LEFT JOIN listing l ON l.address = g.address WHERE g.collection = ?",
                (cid,),
            ).fetchall()

        total = 0
        on_sale_total = 0
        priced: list[int] = []
        for gaddr, num, mid, bid, pkind, pnano, lkind, auc_end in grows:
            if excl is not None and gaddr == excl:
                continue
            m_val = traits.get(mid) if (need_traits and mid is not None) else None
            b_val = traits.get(bid) if (need_traits and bid is not None) else None
            if pattern not in valuation_patterns(num, m_val, b_val):
                continue
            total += 1
            if pkind is not None and (auc_end is None or auc_end > now_i):
                on_sale_total += 1
                if pkind == "priced" and pnano is not None and lkind == "fixed_sale" and auc_end is None:
                    priced.append(int(pnano))
        if total == 0:
            return None
        priced.sort()
        return {
            "pattern": pattern,
            "min_nano": priced[0] if priced else None,
            "median_nano": self._median_int(priced),
            "on_sale_priced": len(priced),
            "on_sale_total": on_sale_total,
            "checked": total,
            "total": total,
            "sampled": False,
            "synced_at": synced_at,
            "source": "listing_index",
        }

    def floor_dynamics(
        self,
        collection: str,
        *,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """Compute local floor trend (24h/7d) and 7d volatility from accumulated `floor_snapshot` history."""
        crow = self._db.execute("SELECT id FROM collection WHERE address = ?", (collection,)).fetchone()
        if crow is None:
            return None
        cid = int(crow[0])
        now_ts = float(now())
        snaps = self._db.execute(
            "SELECT ts, floor_nano, on_sale_count FROM floor_snapshot "
            "WHERE collection = ? AND model IS NULL AND floor_nano IS NOT NULL AND ts >= ? ORDER BY ts ASC",
            (cid, now_ts - 8 * 86_400),
        ).fetchall()
        if len(snaps) < 2:
            return None
        latest_ts, latest_floor, latest_on_sale = float(snaps[-1][0]), int(snaps[-1][1]), int(snaps[-1][2])
        oldest_ts = float(snaps[0][0])
        span_hours = (latest_ts - oldest_ts) / 3600.0
        if span_hours < 4.0 or latest_floor <= 0:
            return None

        def _pct_change(base: int) -> float | None:
            if base <= 0:
                return None
            return round(((latest_floor - base) / base) * 100.0, 1)

        # Pick snapshot closest to 24h ago (within 6h..48h window) and 7d ago (within 48h..8d window)
        s24 = [s for s in snaps if 6 * 3600 <= (latest_ts - float(s[0])) <= 48 * 3600]
        s7d = [s for s in snaps if 48 * 3600 <= (latest_ts - float(s[0])) <= 8 * 86_400]
        chg_24h = _pct_change(int(min(s24, key=lambda s: abs((latest_ts - float(s[0])) - 86_400))[1])) if s24 else None
        chg_7d = _pct_change(int(s7d[0][1])) if s7d else None

        floors = [int(s[1]) for s in snaps if int(s[1]) > 0]
        min_f, max_f = min(floors), max(floors)
        vol_pct = round(((max_f - min_f) / min_f) * 100.0, 1) if min_f > 0 else 0.0
        on_sale_delta = latest_on_sale - int(snaps[0][2])
        return {
            "snapshots_count": len(snaps),
            "span_hours": round(span_hours, 1),
            "floor_change_24h_pct": chg_24h,
            "floor_change_7d_pct": chg_7d,
            "floor_volatility_7d_pct": vol_pct,
            "on_sale_delta": on_sale_delta,
        }

    def trait_floor(
        self,
        collection: str,
        *,
        model: str | None = None,
        backdrop: str | None = None,
        symbol: str | None = None,
        exclude_address: str | None = None,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """True full-population fixed-sale floor for any combination of (model, backdrop, symbol) from `listing` index."""
        row = self._db.execute(
            "SELECT c.id, COALESCE(ls.quick_at, ls.full_at) FROM collection c "
            "JOIN listing_sync ls ON ls.collection = c.id WHERE c.address = ? AND ls.full_at IS NOT NULL",
            (collection,),
        ).fetchone()
        if row is None:
            return None
        cid, synced_at = row[0], float(row[1])
        now_i = int(now())
        where = ["g.collection = ?"]
        params: list = [cid]
        joins = []
        if model is not None:
            joins.append("JOIN trait t_m ON t_m.id = g.model")
            where.append("t_m.value = ?")
            params.append(model)
        if backdrop is not None:
            joins.append("JOIN trait t_b ON t_b.id = g.backdrop")
            where.append("t_b.value = ?")
            params.append(backdrop)
        if symbol is not None:
            joins.append("JOIN trait t_s ON t_s.id = g.symbol")
            where.append("t_s.value = ?")
            params.append(symbol)
        excl = self._addr_bytes(exclude_address)
        if excl is not None:
            where.append("g.address != ?")
            params.append(excl)
        join_sql = " ".join(joins)
        where_sql = " AND ".join(where)
        total = int(self._db.execute(f"SELECT COUNT(*) FROM gift g {join_sql} WHERE {where_sql}", params).fetchone()[0])
        lrows = self._db.execute(
            f"SELECT l.price_kind, l.price_nano, l.listing_kind, l.auction_end_ts FROM gift g {join_sql} "
            f"JOIN listing l ON l.address = g.address WHERE {where_sql} AND (l.auction_end_ts IS NULL OR l.auction_end_ts > ?)",
            [*params, now_i],
        ).fetchall()
        priced = sorted(
            r[1] for r in lrows
            if r[0] == "priced" and r[1] is not None and r[2] == "fixed_sale" and r[3] is None
        )
        return {
            "min_nano": priced[0] if priced else None,
            "median_nano": self._median_int(priced),
            "on_sale_priced": len(priced),
            "on_sale_total": len(lrows),
            "checked": total,
            "total": total,
            "sampled": False,
            "synced_at": synced_at,
            "source": "listing_index",
        }

    def model_price_map(
        self,
        collection: str,
        *,
        limit: int = 50,
        now: Callable[[], float] = time.time,
    ) -> list[dict]:
        """Per-model fixed-sale price map (total, on_sale, priced, floor_nano, median_nano) across an indexed collection."""
        row = self._db.execute(
            "SELECT c.id FROM collection c JOIN listing_sync ls ON ls.collection = c.id "
            "WHERE c.address = ? AND ls.full_at IS NOT NULL",
            (collection,),
        ).fetchone()
        if row is None:
            return []
        cid = row[0]
        now_i = int(now())
        totals = {
            r[0]: int(r[1])
            for r in self._db.execute(
                "SELECT t.value, COUNT(*) FROM gift g JOIN trait t ON t.id = g.model "
                "WHERE g.collection = ? GROUP BY t.value",
                (cid,),
            ).fetchall()
        }
        lrows = self._db.execute(
            "SELECT t.value, l.price_kind, l.price_nano, l.listing_kind, l.auction_end_ts FROM listing l "
            "JOIN gift g ON g.address = l.address JOIN trait t ON t.id = g.model "
            "WHERE l.collection = ? AND (l.auction_end_ts IS NULL OR l.auction_end_ts > ?)",
            (cid, now_i),
        ).fetchall()
        by_m_total: dict[str, int] = {}
        by_m_priced: dict[str, list[int]] = {}
        for mname, kind, nano, lkind, auc_end in lrows:
            by_m_total[mname] = by_m_total.get(mname, 0) + 1
            if kind == "priced" and nano is not None and lkind == "fixed_sale" and auc_end is None:
                by_m_priced.setdefault(mname, []).append(nano)
        out = []
        for mname, tot in totals.items():
            mp = sorted(by_m_priced.get(mname) or [])
            out.append({
                "model": mname,
                "total": tot,
                "on_sale": by_m_total.get(mname, 0),
                "priced": len(mp),
                "floor_nano": mp[0] if mp else None,
                "median_nano": self._median_int(mp),
            })
        out.sort(key=lambda x: (x["floor_nano"] is None, x["floor_nano"] or 0, x["model"]))
        return out[:limit]

    def sync_price_changes(
        self,
        client: ToncenterClient,
        registry,
        *,
        pages_per_opcode: int = 2,
        now: Callable[[], float] = time.time,
    ) -> dict:
        """Apply live in-place Getgems v3r3/v4r1 `change_price` updates across all indexed gifts (~1-2s).

        Guards against spoofed or stale `change_price` messages (C5):
        - Deletions (`sp.complete=True`) only remove a listing when `listing.sale_contract == caddr`.
        - Price inserts/updates for a contract that does not match `listing.sale_contract` are
          live-verified via `/nft/items?address=...` before writing so unowned decoy contracts
          cannot inject fake cheap listings or corrupt floors.
        """
        ts = float(now())
        row = self._db.execute("SELECT value FROM sync_meta WHERE key = 'change_price_utime'").fetchone()
        old_cursor: int | None = None
        since_utime: int | None = None
        if row and row[0]:
            try:
                old_cursor = int(row[0])
                since_utime = max(1, old_cursor - 60)  # 60s overlap prevents block-boundary misses
            except ValueError:
                old_cursor = None
                since_utime = None

        meta: dict = {}
        events, newest_utime, errors = recent_price_change_events(
            client, registry, since_utime=since_utime, pages_per_opcode=pages_per_opcode, out_meta=meta,
        )
        # Prevent burst livelock: if >=200 global messages filled the 60s overlap window so the
        # truncated high-water mark did not pass `old_cursor`, advance past the already-seen overlap.
        if (
            old_cursor is not None
            and not errors
            and meta.get("truncated")
            and newest_utime is not None
            and newest_utime <= old_cursor
        ):
            meta2: dict = {}
            events2, newest_utime2, errors2 = recent_price_change_events(
                client, registry, since_utime=old_cursor + 1, pages_per_opcode=pages_per_opcode, out_meta=meta2,
            )
            errors = errors + errors2
            seen_ev = {(nft, sc) for nft, sc, _ in events}
            for ev in events2:
                if (ev[0], ev[1]) not in seen_ev:
                    events.append(ev)
                    seen_ev.add((ev[0], ev[1]))
            newest_utime = newest_utime2 if newest_utime2 is not None else old_cursor

        # Pre-check which active updates reference a new/different sale_contract so we verify live
        # on-chain NFT ownership BEFORE acquiring the SQLite write transaction.
        need_verify: list[str] = []
        seen_verify: set[str] = set()
        parsed_updates: list[tuple[str, bytes, int, str, object]] = []
        for nft_raw, caddr, sp in events:
            blob = self._addr_bytes(nft_raw)
            if blob is None:
                continue
            g_row = self._db.execute("SELECT collection FROM gift WHERE address = ?", (blob,)).fetchone()
            if g_row is None:
                continue
            cid = int(g_row[0])
            parsed_updates.append((nft_raw, blob, cid, caddr, sp))
            if not sp.complete and sp.nano > 0:
                old_row = self._db.execute("SELECT sale_contract FROM listing WHERE address = ?", (blob,)).fetchone()
                if (old_row is None or old_row[0] != caddr) and nft_raw not in seen_verify:
                    seen_verify.add(nft_raw)
                    need_verify.append(nft_raw)

        live_states: dict[str, dict] = {}
        verify_errors: list[str] = []
        if need_verify:
            live_states, verify_errors = fresh_states(client, need_verify)
            errors = errors + verify_errors

        gateways = registry.gift_gateways
        matched = 0
        updated = 0
        dropped = 0
        dropped_items: list[dict] = []
        removed = 0
        rejected_unowned = 0
        touched_cids: set[int] = set()

        with write_tx(self._db):
            for nft_raw, blob, cid, caddr, sp in parsed_updates:
                matched += 1
                old_row = self._db.execute(
                    "SELECT sale_contract, price_nano, price_kind, listing_kind, auction_end_ts "
                    "FROM listing WHERE address = ?",
                    (blob,),
                ).fetchone()
                old_sc = old_row[0] if old_row else None
                old_nano = int(old_row[1]) if (old_row and old_row[1] is not None) else None
                old_pkind = old_row[2] if old_row else None
                old_is_fixed = bool(old_row and old_row[3] == "fixed_sale" and old_row[4] is None)

                if sp.complete:
                    # Only delete when the completed contract IS the currently active sale_contract.
                    if old_row is not None and old_sc == caddr:
                        self._db.execute("DELETE FROM listing WHERE address = ? AND sale_contract = ?", (blob, caddr))
                        removed += 1
                        touched_cids.add(cid)
                    continue

                if sp.nano == 0:
                    # Seller edited existing sale contract to jetton-only (or cleared TON price): drop stale GRAM price.
                    if old_row is not None and old_sc == caddr:
                        new_pkind = "jettons" if sp.jettons else "hidden"
                        if old_pkind != new_pkind or old_nano is not None:
                            self._db.execute(
                                "UPDATE listing SET price_nano = NULL, price_kind = ?, updated_at = ? "
                                "WHERE address = ? AND sale_contract = ?",
                                (new_pkind, ts, blob, caddr),
                            )
                            updated += 1
                            touched_cids.add(cid)
                    continue

                if sp.nano > 0:
                    if old_sc != caddr:
                        st = live_states.get(nft_raw)
                        owner_ok = bool(
                            st is not None
                            and (st.get("owner") == caddr or st.get("sale_contract") == caddr)
                            and (st.get("real_owner") or st.get("owner")) not in gateways
                        )
                        if not owner_ok:
                            if not verify_errors:
                                rejected_unowned += 1
                            continue
                    if old_nano != sp.nano or old_sc != caddr:
                        if old_is_fixed and old_nano is not None and sp.nano < old_nano:
                            dropped += 1
                            if old_nano > 0 and int(sp.nano) > 0:
                                dropped_items.append({
                                    "nft": nft_raw,
                                    "contract": caddr,
                                    "old_nano": old_nano,
                                    "new_nano": int(sp.nano),
                                    "ts": ts,
                                })
                        updated += 1
                        touched_cids.add(cid)
                    self._db.execute(
                        """INSERT INTO listing(address, collection, sale_contract, price_nano, price_kind, updated_at, auction_end_ts, listing_kind)
                           VALUES (?, ?, ?, ?, 'priced', ?, NULL, 'fixed_sale')
                           ON CONFLICT(address) DO UPDATE SET
                               sale_contract = excluded.sale_contract,
                               price_nano = excluded.price_nano,
                               price_kind = 'priced',
                               updated_at = excluded.updated_at,
                               auction_end_ts = NULL,
                               listing_kind = 'fixed_sale'""",
                        (blob, cid, caddr, int(sp.nano), ts),
                    )

            now_i = int(ts)
            for cid in touched_cids:
                on_sale_n, priced_n, floor_n = self._db.execute(
                    "SELECT COUNT(*), "
                    "SUM(CASE WHEN price_kind='priced' AND price_nano>0 AND listing_kind='fixed_sale' AND auction_end_ts IS NULL THEN 1 ELSE 0 END), "
                    "MIN(CASE WHEN price_kind='priced' AND price_nano>0 AND listing_kind='fixed_sale' AND auction_end_ts IS NULL THEN price_nano END) "
                    "FROM listing WHERE collection = ? AND (auction_end_ts IS NULL OR auction_end_ts > ?)",
                    (cid, now_i),
                ).fetchone()
                self._db.execute(
                    "UPDATE listing_sync SET on_sale_count = ?, priced_count = ?, floor_nano = ? WHERE collection = ?",
                    (int(on_sale_n or 0), int(priced_n or 0), floor_n, cid),
                )

            # Advance cursor ONLY when all network steps succeeded and never roll backward.
            if newest_utime is not None and not errors:
                next_cursor = max(old_cursor, int(newest_utime)) if old_cursor is not None else int(newest_utime)
                self._db.execute(
                    "INSERT INTO sync_meta(key, value) VALUES ('change_price_utime', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(next_cursor),),
                )

        return {
            "contracts_seen": len(events),
            "gifts_matched": matched,
            "updated": updated,
            "dropped": dropped,
            "dropped_items": dropped_items,
            "removed": removed,
            "rejected_unowned": rejected_unowned,
            "collections_touched": len(touched_cids),
            "errors": errors,
        }

    def refresh_stale_listings(
        self,
        client: ToncenterClient,
        registry,
        *,
        ttl_s: float = 600.0,
        budget_s: float = 45.0,
        now: Callable[[], float] = time.time,
    ) -> dict:
        """Apply live in-place `change_price` updates, prune stale floor snapshots (every 6h),
        and incrementally refresh the stalest gift collections."""
        started = float(now())
        price_changes: dict | None = None
        try:
            price_changes = self.sync_price_changes(client, registry, now=now)
        except Exception:
            price_changes = None
        try:
            prow = self._db.execute("SELECT value FROM sync_meta WHERE key = 'floor_snapshot_pruned_at'").fetchone()
            last_prune = int(prow[0]) if (prow and prow[0]) else 0
            if (int(started) - last_prune) >= 6 * 3600:
                self.prune_floor_snapshots(max_age_days=14, now=now)
        except Exception:
            pass
        rows = self._db.execute(
            "SELECT c.address, COALESCE(ls.quick_at, ls.full_at) AS synced "
            "FROM collection c JOIN listing_sync ls ON ls.collection = c.id "
            "WHERE ls.full_at IS NOT NULL ORDER BY synced ASC"
        ).fetchall()
        stale = [addr for addr, synced in rows if synced is None or (started - float(synced)) >= ttl_s]
        updated = 0
        failed = 0
        dropped_by_nft: dict[str, dict] = {}
        for item in (price_changes or {}).get("dropped_items") or []:
            nft_k = item.get("nft")
            if nft_k:
                dropped_by_nft[nft_k] = dict(item)
        for addr in stale:
            if (float(now()) - started) >= budget_s:
                break
            res = self.update_listings(client, addr, registry, now=now)
            if res is None:
                failed += 1
            else:
                updated += 1
                for item in res.get("dropped_items") or []:
                    nft_k = item.get("nft")
                    if not nft_k:
                        continue
                    prev = dropped_by_nft.get(nft_k)
                    if prev is None or int(item["new_nano"]) < int(prev["new_nano"]):
                        merged = dict(item)
                        if prev is not None and prev.get("contract") == item.get("contract"):
                            merged["old_nano"] = max(int(prev["old_nano"]), int(item["old_nano"]))
                        dropped_by_nft[nft_k] = merged
        out: dict = {
            "stale_before": len(stale),
            "updated": updated,
            "failed": failed,
            "elapsed_s": round(float(now()) - started, 1),
            "dropped_items": list(dropped_by_nft.values()),
        }
        if price_changes is not None:
            out["price_changes"] = price_changes
        return out

    def trait_sample_addresses(
        self,
        collection: str,
        *,
        kind: str,
        value: str,
        limit: int = 90,
    ) -> tuple[list[str], int]:
        """Return up to `limit` evenly stratified NFT addresses matching `(kind, value)` in `collection`, plus total count."""
        row = self._db.execute("SELECT id FROM collection WHERE address = ?", (collection,)).fetchone()
        if row is None:
            return [], 0
        cid = int(row[0])
        if kind in ("model", "backdrop", "symbol"):
            rows = self._db.execute(
                f"SELECT g.address FROM gift g JOIN trait t ON t.id = g.{kind} "
                f"WHERE g.collection = ? AND t.kind = ? AND t.value = ? ORDER BY g.number ASC, g.address ASC",
                (cid, kind, value),
            ).fetchall()
            all_addrs = ["0:" + r[0].hex() for r in rows]
        elif kind == "pattern":
            traits = {tid: val for tid, val in self._db.execute("SELECT id, value FROM trait").fetchall()}
            need_traits = value == "monochrome"
            if need_traits:
                grows = self._db.execute(
                    "SELECT address, number, model, backdrop FROM gift WHERE collection = ? ORDER BY number ASC, address ASC",
                    (cid,),
                ).fetchall()
                all_addrs = [
                    "0:" + r[0].hex()
                    for r in grows
                    if value in valuation_patterns(r[1], traits.get(r[2]), traits.get(r[3]))
                ]
            else:
                grows = self._db.execute(
                    "SELECT address, number FROM gift WHERE collection = ? ORDER BY number ASC, address ASC",
                    (cid,),
                ).fetchall()
                all_addrs = [
                    "0:" + r[0].hex()
                    for r in grows
                    if value in valuation_patterns(r[1], None, None)
                ]
        else:
            return [], 0

        total = len(all_addrs)
        if total <= limit or limit <= 0:
            return all_addrs, total
        # Deterministic stratified sample across the full number range
        chosen = [all_addrs[int(i * total / limit)] for i in range(limit)]
        return chosen, total

    def active_fixed_listing_nano(self, address: str | None) -> int | None:
        """Return active indexed fixed-sale price in nanoTON for one gift, or None if not fixed-listed."""
        key = self._addr_bytes(address)
        if key is None:
            return None
        row = self._db.execute(
            "SELECT price_nano FROM listing "
            "WHERE address = ? AND price_kind = 'priced' AND price_nano IS NOT NULL "
            "AND listing_kind = 'fixed_sale' AND auction_end_ts IS NULL",
            (key,),
        ).fetchone()
        return int(row[0]) if (row is not None and row[0] is not None) else None

    def get_trait_sales_30d(
        self,
        collection: str,
        kind: str,
        value: str,
        *,
        max_age_s: float = 6 * 3600.0,
        now: Callable[[], float] = time.time,
    ) -> dict | None:
        """Read cached 30-day confirmed on-chain sales stats for one `(collection, trait_kind, trait_value)`."""
        row = self._db.execute(
            "SELECT ts.trait_total, ts.checked, ts.sampled, ts.transfers_30d, ts.sales_count, "
            "ts.min_nano, ts.median_nano, ts.p75_nano, ts.max_nano, ts.last_sale_ts, ts.updated_at, "
            "ts.recent_sales_json "
            "FROM trait_sales_30d ts JOIN collection c ON c.id = ts.collection "
            "WHERE c.address = ? AND ts.trait_kind = ? AND ts.trait_value = ?",
            (collection, kind, value),
        ).fetchone()
        if row is None:
            return None
        if (float(now()) - float(row[10])) > max_age_s:
            return None
        sales_cnt = int(row[4])
        if sales_cnt >= 4 and row[7] is None:
            return None
        recent_sales = None
        if row[11]:
            try:
                parsed = json.loads(row[11])
                if isinstance(parsed, list):
                    recent_sales = parsed
            except (TypeError, ValueError):
                recent_sales = None
        return {
            "trait": kind,
            "value": value,
            "window_days": 30,
            "total": int(row[0]),
            "checked": int(row[1]),
            "sampled": bool(row[2]),
            "transfers_30d": int(row[3]),
            "sales_count": sales_cnt,
            "min_nano": int(row[5]) if row[5] is not None else None,
            "median_nano": int(row[6]) if row[6] is not None else None,
            "p75_nano": int(row[7]) if row[7] is not None else None,
            "max_nano": int(row[8]) if row[8] is not None else None,
            "last_sale_ts": int(row[9]) if row[9] is not None else None,
            "recent_sales": recent_sales,
            "updated_at": float(row[10]),
            "cached": True,
        }

    def save_trait_sales_30d(
        self,
        collection: str,
        kind: str,
        value: str,
        data: dict,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        """Persist 30-day confirmed on-chain sales stats for one `(collection, trait_kind, trait_value)`."""
        row = self._db.execute("SELECT id FROM collection WHERE address = ?", (collection,)).fetchone()
        if row is None:
            return
        cid = int(row[0])
        rs = data.get("recent_sales")
        rs_json = json.dumps(rs) if isinstance(rs, list) else None
        with write_tx(self._db):
            self._db.execute(
                """INSERT INTO trait_sales_30d(
                       collection, trait_kind, trait_value, trait_total, checked, sampled,
                       transfers_30d, sales_count, min_nano, median_nano, p75_nano, max_nano,
                       last_sale_ts, recent_sales_json, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(collection, trait_kind, trait_value) DO UPDATE SET
                       trait_total = excluded.trait_total,
                       checked = excluded.checked,
                       sampled = excluded.sampled,
                       transfers_30d = excluded.transfers_30d,
                       sales_count = excluded.sales_count,
                       min_nano = excluded.min_nano,
                       median_nano = excluded.median_nano,
                       p75_nano = excluded.p75_nano,
                       max_nano = excluded.max_nano,
                       last_sale_ts = excluded.last_sale_ts,
                       recent_sales_json = excluded.recent_sales_json,
                       updated_at = excluded.updated_at""",
                (
                    cid,
                    kind,
                    value,
                    int(data.get("total") or 0),
                    int(data.get("checked") or 0),
                    1 if data.get("sampled") else 0,
                    int(data.get("transfers_30d") or 0),
                    int(data.get("sales_count") or 0),
                    data.get("min_nano"),
                    data.get("median_nano"),
                    data.get("p75_nano"),
                    data.get("max_nano"),
                    data.get("last_sale_ts"),
                    rs_json,
                    float(now()),
                ),
            )

    def save_collection_liquidity(
        self,
        collection: str,
        liq: dict,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        """Persist measured collection liquidity and recent real sale prices for local scanner ranking."""
        row = self._db.execute("SELECT id FROM collection WHERE address = ?", (collection,)).fetchone()
        if row is None:
            return
        cid = int(row[0])
        spd = float(liq.get("sales_per_day") or 0.0)
        tpd = float(liq.get("transfers_per_day") or 0.0)
        tier = liq.get("liquidity_tier")
        if tier is None:
            tier = "low" if (spd < 2.0 and tpd < 25.0) else ("medium" if (spd < 8.0 or tpd < 100.0) else "high")
        with write_tx(self._db):
            self._db.execute(
                """INSERT INTO collection_liquidity(
                       collection, sales_per_day, transfers_per_day, buy_to_list_ratio, liquidity_tier,
                       confirmed_sales, recent_sale_min_nano, recent_sale_median_nano, recent_sale_max_nano, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(collection) DO UPDATE SET
                       sales_per_day = excluded.sales_per_day,
                       transfers_per_day = excluded.transfers_per_day,
                       buy_to_list_ratio = excluded.buy_to_list_ratio,
                       liquidity_tier = excluded.liquidity_tier,
                       confirmed_sales = excluded.confirmed_sales,
                       recent_sale_min_nano = excluded.recent_sale_min_nano,
                       recent_sale_median_nano = excluded.recent_sale_median_nano,
                       recent_sale_max_nano = excluded.recent_sale_max_nano,
                       updated_at = excluded.updated_at""",
                (
                    cid,
                    spd,
                    tpd,
                    liq.get("buy_to_list_ratio"),
                    tier,
                    int(liq.get("confirmed_sales") or 0),
                    liq.get("recent_sale_min_nano"),
                    liq.get("recent_sale_median_nano"),
                    liq.get("recent_sale_max_nano"),
                    float(now()),
                ),
            )

    def collection_liquidity_map(self) -> dict[int, dict]:
        """Return cached liquidity metrics keyed by internal collection id."""
        rows = self._db.execute(
            "SELECT collection, sales_per_day, transfers_per_day, buy_to_list_ratio, liquidity_tier, "
            "confirmed_sales, recent_sale_min_nano, recent_sale_median_nano, recent_sale_max_nano, updated_at "
            "FROM collection_liquidity"
        ).fetchall()
        return {
            int(r[0]): {
                "sales_per_day": float(r[1]) if r[1] is not None else None,
                "transfers_per_day": float(r[2]) if r[2] is not None else None,
                "buy_to_list_ratio": float(r[3]) if r[3] is not None else None,
                "liquidity_tier": r[4],
                "confirmed_sales": int(r[5] or 0),
                "recent_sale_min_nano": int(r[6]) if r[6] is not None else None,
                "recent_sale_median_nano": int(r[7]) if r[7] is not None else None,
                "recent_sale_max_nano": int(r[8]) if r[8] is not None else None,
                "updated_at": float(r[9]),
            }
            for r in rows
        }

    def scan_underpriced(
        self,
        *,
        collection: str | None = None,
        deal_kind: str = "all",
        min_price_nano: int | None = None,
        max_price_nano: int | None = None,
        max_auction_hours: float | None = None,
        driver: str = "auto",
        min_discount_pct: float = 15.0,
        min_peers: int = 10,
        min_distinct_prices: int = 4,
        include_auctions: bool | None = None,
        exclude_illiquid: bool = True,
        limit: int = 10,
        now: Callable[[], float] = time.time,
    ) -> dict:
        """Fast local SQLite scan for mispriced fixed-sale and/or auction gifts across 1 or all indexed collections.

        Computes peer floors across ALL priced listings (fixed sales + auctions) so Teleitem listings
        never hide cheaper competitors, then filters eligible candidates by `deal_kind` (`sale`, `auction`, `all`).
        """
        from collections import defaultdict
        from fractions import Fraction

        now_ts = float(now())
        if include_auctions is not None:
            effective_kind = "all" if include_auctions else "sale"
        else:
            effective_kind = deal_kind if deal_kind in ("sale", "auction", "all") else "all"

        driver_sets = {
            "auto": ("model", "backdrop", "pattern", "collection"),
            "all": ("model", "backdrop", "symbol", "pattern", "collection"),
            "model": ("model",),
            "backdrop": ("backdrop",),
            "symbol": ("symbol",),
            "pattern": ("pattern",),
            "collection": ("collection",),
        }
        active_drivers = driver_sets.get(driver, ("model", "backdrop", "pattern", "collection"))

        cid_filter: int | None = None
        if collection is not None:
            crow = self._db.execute(
                "SELECT c.id, ls.full_at FROM collection c "
                "LEFT JOIN listing_sync ls ON ls.collection = c.id WHERE c.address = ?",
                (collection,),
            ).fetchone()
            if crow is None or crow[1] is None:
                return {
                    "indexed_collections": 0,
                    "scanned_listings": 0,
                    "candidates_total": 0,
                    "oldest_sync_age_s": None,
                    "items": [],
                    "not_indexed": True,
                }
            cid_filter = int(crow[0])

        sync_sql = "SELECT COUNT(*), MIN(COALESCE(quick_at, full_at)) FROM listing_sync WHERE full_at IS NOT NULL"
        sync_params: list = []
        if cid_filter is not None:
            sync_sql += " AND collection = ?"
            sync_params.append(cid_filter)
        indexed_collections, oldest_sync = self._db.execute(sync_sql, sync_params).fetchone()
        indexed_collections = int(indexed_collections or 0)
        if indexed_collections == 0:
            return {
                "indexed_collections": 0,
                "scanned_listings": 0,
                "candidates_total": 0,
                "oldest_sync_age_s": None,
                "items": [],
                "not_indexed": True,
            }

        where = [
            "l.price_kind = 'priced'",
            "l.price_nano IS NOT NULL",
            "l.price_nano >= 1000000000",
            "(l.auction_end_ts IS NULL OR l.auction_end_ts > ?)",
        ]
        params: list = [int(now_ts)]
        if cid_filter is not None:
            where.append("l.collection = ?")
            params.append(cid_filter)

        rows = self._db.execute(
            "SELECT l.address, l.collection, l.sale_contract, l.price_nano, l.updated_at, "
            "g.number, g.model, g.backdrop, g.symbol, l.auction_end_ts, l.listing_kind "
            "FROM listing l JOIN gift g ON g.address = l.address "
            f"WHERE {' AND '.join(where)}",
            params,
        ).fetchall()

        coll_addr = dict(self._db.execute("SELECT id, address FROM collection").fetchall())
        traits = {tid: val for tid, val in self._db.execute("SELECT id, value FROM trait").fetchall()}
        liq_map = self.collection_liquidity_map()
        filtered_illiquid_colls: set[int] = set()
        if exclude_illiquid and cid_filter is None:
            filtered_illiquid_colls = {
                cid for cid, lq in liq_map.items() if lq.get("liquidity_tier") == "low"
            }

        def _is_auction(listing_kind: str | None, auction_end_ts: int | None) -> bool:
            return listing_kind == "auction" or auction_end_ts is not None

        by_coll: dict[int, list[tuple[int, int]]] = defaultdict(list)
        by_coll_fixed: dict[int, list[int]] = defaultdict(list)
        by_trait: dict[tuple[int, str, int], list[tuple[int, int]]] = defaultdict(list)
        by_model_all: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
        by_pattern: dict[tuple[int, str], list[tuple[int, int]]] = defaultdict(list)
        want_model = "model" in active_drivers
        want_backdrop = "backdrop" in active_drivers
        want_symbol = "symbol" in active_drivers
        want_pattern = "pattern" in active_drivers

        for idx, r in enumerate(rows):
            _, cid, _, nano, _, number, mid, bid, sid, auc_end, lkind = r
            is_fixed = not _is_auction(lkind, auc_end)
            by_coll[cid].append((nano, idx))
            if is_fixed:
                by_coll_fixed[cid].append(nano)
            if mid is not None:
                if is_fixed:
                    by_model_all[(cid, mid)].append((nano, idx))
                if want_model:
                    by_trait[(cid, "model", mid)].append((nano, idx))
            if want_backdrop and bid is not None:
                by_trait[(cid, "backdrop", bid)].append((nano, idx))
            if want_symbol and sid is not None:
                by_trait[(cid, "symbol", sid)].append((nano, idx))
            if want_pattern:
                m_val = traits.get(mid) if mid is not None else None
                b_val = traits.get(bid) if bid is not None else None
                for pat in valuation_patterns(number, m_val, b_val):
                    by_pattern[(cid, pat)].append((nano, idx))

        for items in by_model_all.values():
            items.sort()

        coll_floor: dict[int, int] = {}
        for cid, items in by_coll.items():
            items.sort()
            fixed_vals = by_coll_fixed.get(cid)
            coll_floor[cid] = min(fixed_vals) if fixed_vals else items[0][0]

        best_per_gift: dict[bytes, dict] = {}
        max_end_ts = (now_ts + float(max_auction_hours) * 3600.0) if max_auction_hours is not None else None

        def _matches_candidate(listing_kind: str | None, auction_end_ts: int | None) -> bool:
            is_auc = _is_auction(listing_kind, auction_end_ts)
            if effective_kind == "sale":
                return not is_auc
            if effective_kind == "auction":
                if not is_auc:
                    return False
                if max_end_ts is not None:
                    return auction_end_ts is not None and now_ts < auction_end_ts <= max_end_ts
                return True
            if is_auc and max_end_ts is not None:
                return auction_end_ts is not None and now_ts < auction_end_ts <= max_end_ts
            return True

        def _consider(
            items: list[tuple[int, int]],
            cid: int,
            driver_kind: str,
            driver_val: str,
            req_peers: int,
            req_disc: float,
            require_premium: bool,
        ) -> None:
            if len(items) < req_peers + 1:
                return
            if cid in filtered_illiquid_colls:
                return
            items.sort()
            # Find the cheapest listing matching effective_kind + auction window; compare against ALL active peers
            cand_pos: int | None = None
            for pos, (_, ridx) in enumerate(items):
                if _matches_candidate(rows[ridx][10], rows[ridx][9]):
                    cand_pos = pos
                    break
            if cand_pos is None:
                return
            p0, idx0 = items[cand_pos]
            cand_is_fixed = not _is_auction(rows[idx0][10], rows[idx0][9])
            other_peers = [
                x[0] for pos, x in enumerate(items)
                if pos != cand_pos
                and not (cand_is_fixed and rows[x[1]][10] == "auction" and rows[x[1]][9] is None)
            ]
            if len(other_peers) < req_peers:
                return
            p1 = other_peers[0]
            if min_price_nano is not None and p0 < min_price_nano:
                return
            if max_price_nano is not None and p0 > max_price_nano:
                return
            if p1 <= p0:
                return
            cfloor = coll_floor[cid]
            if require_premium and p1 * 10 < cfloor * 13:
                return
            disc_next = float(Fraction(p1 - p0, p1) * 100)
            if disc_next < req_disc:
                return
            distinct_top15 = len(set(other_peers[:15]))
            if distinct_top15 < min_distinct_prices:
                return
            med = self._median_int(other_peers) or p1
            p2 = other_peers[1] if len(other_peers) > 1 else p1
            r = rows[idx0]
            gift_blob, _, sale_contract, _, updated_at, number, mid, bid, sid, auction_end_ts, listing_kind = r
            disc_med = float(Fraction(med - p0, med) * 100) if med > 0 else 0.0
            age_s = max(0, int(now_ts - float(updated_at or now_ts)))
            lq = liq_map.get(cid)
            tier = lq.get("liquidity_tier") if lq else None
            tier_w = {"high": 1.0, "medium": 0.85, "low": 0.35}.get(tier, 0.75)

            asking_above_recent_sales = False
            reality_w = 1.0
            if lq:
                cs = int(lq.get("confirmed_sales") or 0)
                rmed = int(lq.get("recent_sale_median_nano") or 0)
                rmax = int(lq.get("recent_sale_max_nano") or 0)
                if cs >= 2 and rmed > 0 and rmax > 0 and p1 * 10 >= rmed * 25 and rmax * 10 <= p1 * 7:
                    asking_above_recent_sales = True
                    reality_w = 0.45
                elif cs >= 1 and rmax > 0 and p1 * 10 >= rmax * 18 and (rmed <= 0 or p0 >= rmed):
                    asking_above_recent_sales = True
                    reality_w = 0.45
                elif cs >= 3 and rmax > 0 and p1 > rmax * 2:
                    reality_w = 0.70

            driver_w = 1.0
            backdrop_above_model_floor = False
            model_floor_nano: int | None = None
            if driver_kind == "backdrop":
                if mid is not None:
                    for mp, midx in by_model_all.get((cid, mid), ()):
                        if midx != idx0:
                            model_floor_nano = mp
                            break
                if driver_val.strip().lower() not in RARE_PREMIUM_BACKDROPS:
                    if model_floor_nano is not None and (
                        p0 >= model_floor_nano
                        or (p1 > model_floor_nano and p0 * 100 >= model_floor_nano * 85)
                    ):
                        backdrop_above_model_floor = True
                        driver_w = 0.45
                    else:
                        driver_w = 0.85

            rank_score = round(disc_next * tier_w * reality_w * driver_w, 1)
            drv_info = {
                "kind": driver_kind,
                "value": driver_val,
                "peers_count": len(other_peers),
                "distinct_top15": distinct_top15,
                "next_lowest_nano": p1,
                "third_lowest_nano": p2,
                "median_nano": med,
                "discount_vs_next_pct": round(disc_next, 1),
                "discount_vs_median_pct": round(disc_med, 1),
                "next_vs_collection": round(float(Fraction(p1, cfloor)), 2) if cfloor > 0 else None,
                "asking_above_recent_sales": asking_above_recent_sales,
            }
            if backdrop_above_model_floor:
                drv_info["backdrop_above_model_floor"] = True
            if model_floor_nano is not None:
                drv_info["model_floor_nano"] = model_floor_nano
            cand = {
                "nft": "0:" + gift_blob.hex(),
                "contract": sale_contract,
                "collection_address": coll_addr[cid],
                "number": number,
                "traits": {
                    "model": traits.get(mid) if mid is not None else None,
                    "backdrop": traits.get(bid) if bid is not None else None,
                    "symbol": traits.get(sid) if sid is not None else None,
                },
                "listing_kind": "auction" if _is_auction(listing_kind, auction_end_ts) else "fixed_sale",
                "auction_end_ts": int(auction_end_ts) if auction_end_ts is not None else None,
                "price_nano": p0,
                "collection_floor_nano": cfloor,
                "driver": drv_info,
                "rank_score": rank_score,
                "index_age_s": age_s,
            }
            if lq:
                cand["collection_liquidity"] = {
                    "liquidity_tier": tier,
                    "sales_per_day": lq.get("sales_per_day"),
                    "confirmed_sales": lq.get("confirmed_sales"),
                    "recent_sale_median_nano": lq.get("recent_sale_median_nano"),
                    "recent_sale_max_nano": lq.get("recent_sale_max_nano"),
                }
            prev = best_per_gift.get(gift_blob)
            if prev is None or cand["rank_score"] > prev["rank_score"]:
                best_per_gift[gift_blob] = cand

        for (cid, kind, tid), items in by_trait.items():
            _consider(items, cid, kind, traits[tid], min_peers, min_discount_pct, require_premium=True)

        if want_pattern:
            pat_peers = max(5, min_peers // 2)
            for (cid, pat), items in by_pattern.items():
                _consider(items, cid, "pattern", pat, pat_peers, min_discount_pct, require_premium=True)

        if "collection" in active_drivers:
            coll_disc = min(min_discount_pct, 10.0) if driver in ("auto", "all") else min_discount_pct
            coll_peers = max(min_peers, 15)
            for cid, items in by_coll.items():
                _consider(items, cid, "collection", "floor", coll_peers, coll_disc, require_premium=False)

        cands = sorted(
            best_per_gift.values(),
            key=lambda x: (
                -x["rank_score"],
                -(float((x.get("collection_liquidity") or {}).get("sales_per_day") or 0.0)),
                x["price_nano"],
                x["nft"],
            ),
        )
        oldest_age_s = max(0, int(now_ts - float(oldest_sync))) if oldest_sync is not None else None
        return {
            "indexed_collections": indexed_collections,
            "scanned_listings": len(rows),
            "deal_kind": effective_kind,
            "candidates_total": len(cands),
            "filtered_illiquid_collections": len(filtered_illiquid_colls),
            "oldest_sync_age_s": oldest_age_s,
            "items": cands[:limit],
            "not_indexed": False,
        }

    def backfill_auction_ends(
        self,
        client: ToncenterClient,
        registry,
        *,
        collection: str | None = None,
        now: Callable[[], float] = time.time,
    ) -> dict:
        """Populate `auction_end_ts` & `listing_kind` for already-indexed Fragment teleitem listings
        (`sale_contract IS NULL`) and prune expired teleitem auctions in 100-item `/accountStates` batches."""
        now_ts = int(now())
        sql = (
            "SELECT address, collection FROM listing "
            "WHERE sale_contract IS NULL AND price_kind = 'priced' "
            "AND (auction_end_ts IS NULL OR auction_end_ts <= ?)"
        )
        params: list = [now_ts]
        if collection is not None:
            crow = self._db.execute("SELECT id FROM collection WHERE address = ?", (collection,)).fetchone()
            if crow is None:
                return {"checked": 0, "updated": 0, "expired_removed": 0, "errors": []}
            sql += " AND collection = ?"
            params.append(crow[0])
        rows = self._db.execute(sql, params).fetchall()
        if not rows:
            return {"checked": 0, "updated": 0, "expired_removed": 0, "errors": []}
        gifts = [{"address": "0:" + r[0].hex(), "on_sale": True, "sale_contract": None} for r in rows]
        fetched_ok: set[str] = set()
        prices, errs = sale_prices(client, gifts, registry, now_ts=now_ts, out_fetched=fetched_ok)
        updated = 0
        expired_removed = 0
        skipped_unfetched = 0
        touched_cids: set[int] = set()
        with write_tx(self._db):
            for blob, cid in rows:
                addr = "0:" + blob.hex()
                if addr not in fetched_ok:
                    # Never delete listings whose `/accountStates` batch failed or did not return an account!
                    skipped_unfetched += 1
                    continue
                sp = prices.get(addr)
                if sp is None or sp.complete:
                    self._db.execute("DELETE FROM listing WHERE address = ?", (blob,))
                    expired_removed += 1
                    touched_cids.add(int(cid))
                else:
                    end_val = int(sp.auction_end_ts) if sp.auction_end_ts is not None else None
                    lkind = getattr(sp, "listing_kind", None) or ("auction" if end_val is not None else "fixed_sale")
                    self._db.execute(
                        "UPDATE listing SET auction_end_ts = ?, price_nano = ?, listing_kind = ? WHERE address = ?",
                        (end_val, int(sp.nano), lkind, blob),
                    )
                    updated += 1
                    touched_cids.add(int(cid))
            for cid in touched_cids:
                on_sale_n, priced_n, floor_n = self._db.execute(
                    "SELECT COUNT(*), "
                    "SUM(CASE WHEN price_kind='priced' AND price_nano>0 AND listing_kind='fixed_sale' AND auction_end_ts IS NULL THEN 1 ELSE 0 END), "
                    "MIN(CASE WHEN price_kind='priced' AND price_nano>0 AND listing_kind='fixed_sale' AND auction_end_ts IS NULL THEN price_nano END) "
                    "FROM listing WHERE collection = ? AND (auction_end_ts IS NULL OR auction_end_ts > ?)",
                    (cid, now_ts),
                ).fetchone()
                self._db.execute(
                    "UPDATE listing_sync SET on_sale_count = ?, priced_count = ?, floor_nano = ? WHERE collection = ?",
                    (int(on_sale_n or 0), int(priced_n or 0), floor_n, cid),
                )
        return {
            "checked": len(rows),
            "updated": updated,
            "expired_removed": expired_removed,
            "skipped_unfetched": skipped_unfetched,
            "errors": errs,
        }


def sync_many(sync: Callable[[str], int | None], entries: list, *, retries: int = 1, pause: float = 300,
              sleep: Callable[[float], None] = time.sleep, report: Callable[[str], None] = print) -> list[str]:
    """Sync each collection; those that failed are tried again after the others, after a pause (Toncenter
    timeouts on deep pages pass with time: Lol Pops, 2026-11-20). Returns the names still not loaded."""
    todo = list(entries)
    for attempt in range(retries + 1):
        if attempt:
            sleep(pause)
        failed = []
        for entry in todo:
            started = time.time()
            n = sync(entry.address)
            again = f" (повтор {attempt})" if attempt else ""
            report(f"{entry.name}: {'НЕ ЗАГРУЖЕНА' if n is None else n} за {time.time() - started:.0f} с{again}")
            if n is None:
                failed.append(entry)
        todo = failed
        if not todo:
            break
    return [e.name for e in todo]
