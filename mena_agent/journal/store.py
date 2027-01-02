"""SQLite store for L1 paper-trading decisions and L2 distilled lessons (Stage 3).

Pure local state: never touches the TON network. All GRAM amounts are stored as exact
integer nanoTONs (10**9) and formatted via `mena_agent.chain.units.fmt` so there is
never floating-point drift or LLM arithmetic in PnL calculations.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from datetime import datetime
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

from mena_agent.chain.units import GRAM_DECIMALS, fmt, iso_time
from mena_agent.registry import load as load_registry
from mena_agent.sqlite_util import get_user_version, open_sqlite, read_tx, set_user_version, write_tx
from mena_agent.ton.address import AddressError, normalize
from mena_agent.untrusted import clean as clean_untrusted, looks_like_instruction

DEFAULT_PATH = Path(__file__).resolve().parents[2] / ".cache" / "paper_journal.sqlite"
DEFAULT_BANKROLL_GRAM = 500
_UNIT = 10**GRAM_DECIMALS

ACTIONS = (
    "buy",
    "bid",
    "watch_auction",
    "make_offer",
    "collection_bid",
    "swap",
    "list_for_sale",
    "sell_offer",
    "skip",
)
CAPITAL_RESERVE_ACTIONS = frozenset({"buy", "bid", "make_offer", "collection_bid"})
STRATEGIES = ("fast_flip", "rare_hold", "auction_late", "auction_instant_arb", "instant_sell", "p2p_arb")
# (markdown_days, hard_time_stop_days) per strategy
STRATEGY_TIME_STOP_DAYS: dict[str, tuple[int, int]] = {
    "fast_flip": (3, 7),
    "rare_hold": (7, 21),
    "auction_late": (3, 7),
    "auction_instant_arb": (1, 2),
    "instant_sell": (3, 7),
    "p2p_arb": (5, 14),
}
_RARE_THESIS_HINTS = (
    "monochrome",
    "монохром",
    "palindrome",
    "палиндром",
    "repdigit",
    "репдиджит",
    "single_digit",
    "double_digit",
    "triple_digit",
    "sequential",
    "round_number",
    "круглый номер",
    "ultra_rare",
    "onyx black",
    "фон black",
    "backdrop=black",
)
OUTCOMES = ("sold", "bid_won", "filled", "outbid", "offer_accepted", "offer_rejected", "expired", "cancelled", "mark_to_market")
LESSON_CATEGORIES = ("pricing", "liquidity", "pattern", "risk", "execution", "marketplace")
CONFIDENCES = ("hypothesis", "validated", "retired")
MIN_STAT_SAMPLE = 15
DEFAULT_MAX_POSITION_PCT = 30
DEFAULT_MAX_COLLECTION_PCT = 40
DEFAULT_MAX_COLLECTION_OPEN = 2
DEFAULT_MIN_FREE_CASH_PCT = 25

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    asset_address TEXT,
    collection TEXT,
    marketplace TEXT,
    contract_address TEXT,
    entry_nano INTEGER NOT NULL,
    target_exit_nano INTEGER,
    est_fee_nano INTEGER NOT NULL DEFAULT 0,
    offer_checked INTEGER NOT NULL DEFAULT 0,
    thesis TEXT NOT NULL,
    signals_json TEXT NOT NULL DEFAULT '[]',
    strategy TEXT,
    acquired_at TEXT,
    closed_at TEXT,
    outcome TEXT,
    exit_nano INTEGER,
    actual_fee_nano INTEGER,
    pnl_nano INTEGER,
    close_notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions(status);
CREATE INDEX IF NOT EXISTS idx_decisions_collection ON decisions(collection);
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    category TEXT NOT NULL,
    collection TEXT,
    rule TEXT NOT NULL,
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    confidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lessons_cat_conf ON lessons(category, confidence);
"""


def _to_nano(val: float | int | str | None, *, allow_none: bool = False) -> int | None:
    if val is None:
        if allow_none:
            return None
        raise ValueError("сумма в GRAM не указана")
    if isinstance(val, bool):
        raise ValueError("сумма в GRAM должна быть числом")
    try:
        frac = Fraction(str(val).strip())
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"некорректная сумма в GRAM: {val!r}") from exc
    if frac < 0:
        raise ValueError("сумма в GRAM не может быть отрицательной")
    return int(round(frac * _UNIT))


def _gram(nano: int | None) -> str | None:
    if nano is None:
        return None
    return fmt(Fraction(nano, _UNIT))


CRITICAL_SIGNAL_CODES = frozenset({
    "nft_auction_locked",
    "nft_not_in_sale_contract",
    "seller_controls_sale_marketplace",
    "untrusted_sale_marketplace",
    "contract_invalid_workchain",
    "contract_data_unreadable",
    "contract_terms_mismatch",
    "contract_price_mismatch",
    "contract_limit_exceeded",
    "foreign_supervisor",
    "escrow_variant_mismatch",
    "escrow_already_finalized",
    "escrow_required_zero",
    "sale_already_complete",
    "offer_already_complete",
    "offer_expired",
    "offer_underfunded",
    "bundle_expired",
    "bundle_not_activated",
    "swap_expired",
    "auction_canceled",
    "auction_already_ended",
    "auction_not_activated",
    "auction_broken_state",
    "fragment_not_on_sale",
    "nft_not_found",
    "nft_is_sbt",
    "nft_burned",
    "nft_in_telegram",
    "nft_not_owned_by_side",
    "nft_trap",
    "fake_collection",
    "fake_collection_name_mismatch",
    "scam_collection",
    "escrow_foreign_supervisor",
    "duplicate_nft_both_sides",
    "gram_below_dust",
    "jetton_decimals_mismatch",
    "fake_jetton_symbol",
    "stonfi_fake",
    "stonfi_honeypot",
    "fake_launchpad",
    "sell_check_zero",
    "name_like_verified",
})
_CRITICAL_SIGNAL_CODES = CRITICAL_SIGNAL_CODES
_INTRINSIC_CRITICAL_CODES = frozenset({
    "nft_not_found",
    "nft_is_sbt",
    "nft_burned",
    "nft_in_telegram",
    "nft_trap",
    "fake_collection",
    "fake_collection_name_mismatch",
    "scam_collection",
    "escrow_foreign_supervisor",
})
_UNIQUE_OPEN_ACTIONS = frozenset({"buy", "bid", "watch_auction"})
_REAL_MARKET_OUTCOMES = frozenset({
    "sold",
    "bid_won",
    "filled",
    "outbid",
    "offer_accepted",
    "offer_rejected",
    "mark_to_market",
})
_SIGNAL_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _extract_signal_tokens(sig: str) -> set[str]:
    return set(_SIGNAL_TOKEN_RE.findall(sig.lower()))


def _check_safe_lesson_text(text: str, field_name: str) -> None:
    """Reject hidden invisible chars (Cf/Cc) and prompt-injection patterns in L2 lessons (OWASP ASI06)."""
    cleaned = clean_untrusted(text)
    flags = set(cleaned.get("flags") or ())
    if "invisible_chars" in flags:
        raise ValueError(
            f"{field_name} содержит невидимые/управляющие символы (prompt injection) и отклонён"
        )
    # Check full NFKC-normalized text (not truncated to 300 chars) so late-offset injections cannot slip past.
    stripped = "".join(
        ch for ch in unicodedata.normalize("NFKC", text)
        if unicodedata.category(ch) != "Cf" and (unicodedata.category(ch) != "Cc" or ch in "\n\t")
    )
    if "instruction_like" in flags or looks_like_instruction(stripped):
        raise ValueError(
            f"{field_name} похож на мета-инструкцию для агента (prompt injection) и отклонён — "
            "записывай только лаконичное торговое наблюдение"
        )


def _opt_address(addr: str | None, label: str) -> str | None:
    if addr is None or not str(addr).strip():
        return None
    try:
        return normalize(str(addr).strip())
    except AddressError as exc:
        raise ValueError(f"неверный адрес TON ({label}): {addr}") from exc


@lru_cache(maxsize=1)
def _cached_registry():
    try:
        return load_registry()
    except Exception:
        return None


def _canonical_collection(collection: str | None) -> str | None:
    """Normalize collection name/alias/address to canonical registry name (prevents cap & MTM bypass)."""
    if collection is None:
        return None
    clean = " ".join(str(collection).strip().split())
    if not clean:
        return None
    reg = _cached_registry()
    if reg is None:
        return clean
    try:
        norm_addr = normalize(clean)
    except AddressError:
        norm_addr = None
    if norm_addr:
        ce = reg.collection(norm_addr)
        if ce and ce.name:
            return ce.name
    ce_by_name = reg.collection_by_name(clean)
    if ce_by_name and ce_by_name.name:
        return ce_by_name.name
    return clean


def infer_strategy(
    action: str,
    *,
    thesis: str | None = None,
    entry_nano: int | None = None,
    target_exit_nano: int | None = None,
) -> str:
    """Deterministically infer a strategy tag for decisions recorded without an explicit `strategy`."""
    if action == "collection_bid":
        return "instant_sell"
    if action in ("bid", "watch_auction"):
        return "auction_late"
    if action in ("make_offer", "swap", "sell_offer"):
        return "p2p_arb"
    t_low = (thesis or "").lower()
    if any(h in t_low for h in _RARE_THESIS_HINTS):
        return "rare_hold"
    if entry_nano and target_exit_nano and entry_nano > 0 and target_exit_nano * 100 >= entry_nano * 145:
        return "rare_hold"
    return "fast_flip"


def _parse_iso_unix(val: str | None) -> int | None:
    if not val:
        return None
    try:
        return int(datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _row_to_decision(r: sqlite3.Row) -> dict:
    strat = r["strategy"] if "strategy" in r.keys() and r["strategy"] else infer_strategy(
        r["action"],
        thesis=r["thesis"],
        entry_nano=r["entry_nano"],
        target_exit_nano=r["target_exit_nano"],
    )
    out = {
        "id": r["id"],
        "created_at": r["created_at"],
        "action": r["action"],
        "status": r["status"],
        "strategy": strat,
        "asset_address": r["asset_address"],
        "collection": r["collection"],
        "marketplace": r["marketplace"],
        "contract_address": r["contract_address"],
        "entry_gram": _gram(r["entry_nano"]),
        "target_exit_gram": _gram(r["target_exit_nano"]),
        "est_fee_gram": _gram(r["est_fee_nano"]),
        "offer_checked": bool(r["offer_checked"]),
        "thesis": r["thesis"],
        "signals": json.loads(r["signals_json"] or "[]"),
    }
    if "acquired_at" in r.keys() and r["acquired_at"] is not None:
        out["acquired_at"] = r["acquired_at"]
    if r["closed_at"] is not None:
        out["closed_at"] = r["closed_at"]
        out["outcome"] = r["outcome"]
        out["exit_gram"] = _gram(r["exit_nano"])
        out["actual_fee_gram"] = _gram(r["actual_fee_nano"])
        out["pnl_gram"] = _gram(r["pnl_nano"])
        out["close_notes"] = r["close_notes"]
    return out


def _compact_decision(d: dict, *, thesis_max: int = 120) -> dict:
    """Compact decision dict for LLM/MCP responses (prevents 75KB spillover while showing ALL open positions)."""
    thesis = (d.get("thesis") or "").strip()
    short = thesis if len(thesis) <= thesis_max else thesis[: thesis_max - 1].rstrip() + "…"
    out = {
        "id": d["id"],
        "created_at": d["created_at"],
        "action": d["action"],
        "status": d["status"],
        "strategy": d["strategy"],
        "asset_address": d.get("asset_address"),
        "collection": d.get("collection"),
        "marketplace": d.get("marketplace"),
        "contract_address": d.get("contract_address"),
        "entry_gram": d["entry_gram"],
        "target_exit_gram": d.get("target_exit_gram"),
        "est_fee_gram": d.get("est_fee_gram"),
        "thesis_short": short,
    }
    if d.get("closed_at") is not None:
        out["closed_at"] = d["closed_at"]
        out["outcome"] = d.get("outcome")
        out["exit_gram"] = d.get("exit_gram")
        out["pnl_gram"] = d.get("pnl_gram")
    return out


def _row_to_lesson(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "category": r["category"],
        "collection": r["collection"],
        "rule": r["rule"],
        "evidence_ids": json.loads(r["evidence_ids"] or "[]"),
        "confidence": r["confidence"],
    }


class PaperJournal:
    """Two-level local Shadow Mode journal (L1 decisions + L2 lessons)."""

    SCHEMA_VERSION = 3

    def __init__(self, path: Path | str = DEFAULT_PATH, *, starting_bankroll_gram: int | float = DEFAULT_BANKROLL_GRAM) -> None:
        self.path = Path(path)
        self._db = open_sqlite(self.path, row_factory=sqlite3.Row)
        if get_user_version(self._db) < self.SCHEMA_VERSION:
            bankroll_nano = _to_nano(starting_bankroll_gram)
            with write_tx(self._db):
                if get_user_version(self._db) < self.SCHEMA_VERSION:
                    for stmt in _SCHEMA.split(";"):
                        s = stmt.strip()
                        if s:
                            self._db.execute(s)
                    cols = {r["name"] for r in self._db.execute("PRAGMA table_info(decisions)")}
                    if "strategy" not in cols:
                        self._db.execute("ALTER TABLE decisions ADD COLUMN strategy TEXT")
                    if "acquired_at" not in cols:
                        self._db.execute("ALTER TABLE decisions ADD COLUMN acquired_at TEXT")
                        self._db.execute(
                            "UPDATE decisions SET acquired_at = created_at WHERE action = 'buy' AND acquired_at IS NULL"
                        )
                    self._db.execute(
                        "INSERT OR IGNORE INTO meta(key, value) VALUES('starting_bankroll_nano', ?)",
                        (str(bankroll_nano),),
                    )
                    set_user_version(self._db, self.SCHEMA_VERSION)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> PaperJournal:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def starting_bankroll_nano(self) -> int:
        row = self._db.execute("SELECT value FROM meta WHERE key = 'starting_bankroll_nano'").fetchone()
        return int(row["value"]) if row else DEFAULT_BANKROLL_GRAM * _UNIT

    def _cash_state(self) -> tuple[int, int, int]:
        """Return (starting_nano, reserved_open_nano, realized_pnl_nano)."""
        starting = self.starting_bankroll_nano()
        res_actions = tuple(sorted(CAPITAL_RESERVE_ACTIONS))
        placeholders = ", ".join("?" for _ in res_actions)
        reserved_row = self._db.execute(
            "SELECT COALESCE(SUM(entry_nano + est_fee_nano), 0) AS s FROM decisions "
            f"WHERE status = 'open' AND action IN ({placeholders})",
            res_actions,
        ).fetchone()
        pnl_row = self._db.execute(
            "SELECT COALESCE(SUM(pnl_nano), 0) AS s FROM decisions WHERE status = 'closed' AND pnl_nano IS NOT NULL"
        ).fetchone()
        return starting, int(reserved_row["s"]), int(pnl_row["s"])

    def available_cash_nano(self) -> int:
        starting, reserved, realized = self._cash_state()
        return starting + realized - reserved

    # --- Exact SQL snapshot / delta helpers (M3: no 500-row truncation) ---

    def max_decision_id(self) -> int:
        row = self._db.execute("SELECT COALESCE(MAX(id), 0) AS m FROM decisions").fetchone()
        return int(row["m"]) if row else 0

    def closed_decision_ids(self) -> set[int]:
        rows = self._db.execute("SELECT id FROM decisions WHERE status = 'closed'").fetchall()
        return {int(r["id"]) for r in rows}

    def open_actions_map(self) -> dict[int, str]:
        rows = self._db.execute("SELECT id, action FROM decisions WHERE status = 'open'").fetchall()
        return {int(r["id"]): str(r["action"]) for r in rows}

    def decisions_since(self, min_id: int) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM decisions WHERE id > ? ORDER BY id ASC",
            (int(min_id),),
        ).fetchall()
        return [_row_to_decision(r) for r in rows]

    def decisions_by_ids(self, ids: list[int] | set[int]) -> list[dict]:
        uniq = sorted({int(i) for i in ids})
        if not uniq:
            return []
        rows: list[sqlite3.Row] = []
        for start in range(0, len(uniq), 400):
            chunk = uniq[start : start + 400]
            ph = ", ".join("?" for _ in chunk)
            rows.extend(
                self._db.execute(f"SELECT * FROM decisions WHERE id IN ({ph}) ORDER BY id ASC", chunk).fetchall()
            )
        return [_row_to_decision(r) for r in rows]

    # --- L1: raw trade / offer / skip decisions ---

    def record_decision(
        self,
        *,
        action: str,
        entry_gram: float | int | str,
        thesis: str,
        asset_address: str | None = None,
        collection: str | None = None,
        marketplace: str | None = None,
        contract_address: str | None = None,
        target_exit_gram: float | int | str | None = None,
        est_fee_gram: float | int | str = 0,
        offer_checked: bool = False,
        signals: list[str] | None = None,
        strategy: str | None = None,
        now_ts: int | None = None,
        enforce_risk_caps: bool = False,
        max_position_pct: int = DEFAULT_MAX_POSITION_PCT,
        max_collection_pct: int = DEFAULT_MAX_COLLECTION_PCT,
        max_collection_open: int = DEFAULT_MAX_COLLECTION_OPEN,
        min_free_cash_pct: int = DEFAULT_MIN_FREE_CASH_PCT,
    ) -> dict:
        if action not in ACTIONS:
            raise ValueError(f"action должен быть одним из {ACTIONS}")
        if strategy is not None and strategy not in STRATEGIES:
            raise ValueError(f"strategy должен быть одним из {STRATEGIES}")
        thesis_clean = (thesis or "").strip()
        if not thesis_clean:
            raise ValueError("thesis не может быть пустым: укажи причину решения")

        entry_nano = _to_nano(entry_gram)
        if action != "skip" and entry_nano <= 0:
            raise ValueError(f"entry_gram должен быть > 0 для action={action!r}")
        target_nano = _to_nano(target_exit_gram, allow_none=True)
        fee_nano = _to_nano(est_fee_gram)
        asset_norm = _opt_address(asset_address, "asset_address")
        contract_norm = _opt_address(contract_address, "contract_address")
        coll_canon = _canonical_collection(collection)
        strat_clean = strategy or infer_strategy(
            action, thesis=thesis_clean, entry_nano=entry_nano, target_exit_nano=target_nano,
        )

        sigs = [str(s).strip() for s in (signals or []) if str(s).strip()]
        if action != "skip":
            sig_tokens = set().union(*(_extract_signal_tokens(s) for s in sigs)) if sigs else set()
            crit_hit = sorted(sig_tokens & CRITICAL_SIGNAL_CODES)
            if crit_hit:
                raise ValueError(
                    f"нельзя открывать сделку с CRITICAL-сигналом ({', '.join(crit_hit)}) — используй action='skip'"
                )
        warnings: list[str] = []
        if action in ("buy", "bid", "make_offer", "swap") and not offer_checked:
            w = "сделка записана без предварительной проверки ton_check_offer"
            sigs.append(w)
            warnings.append(w)
        if action == "watch_auction":
            if fee_nano == 0:
                warnings.append("watch_auction записан с est_fee_gram=0 — не забудь комиссию выхода (5% + 0.25 газа или комиссию Instant Sell)")
            if target_nano is not None and entry_nano > 0 and strat_clean != "auction_instant_arb":
                net_nano = target_nano - entry_nano - fee_nano
                if net_nano * 100 < entry_nano * 15:
                    warnings.append(
                        f"узкая маржа watch_auction: нетто {_gram(net_nano)} GRAM к max_bid {_gram(entry_nano)} GRAM (< 15% ROI)"
                    )

        status = "skipped" if action == "skip" else "open"
        ts = iso_time(now_ts if now_ts is not None else int(time.time()))
        promoted_row = None
        with write_tx(self._db):
            if action in _UNIQUE_OPEN_ACTIONS and asset_norm:
                dup = self._db.execute(
                    "SELECT * FROM decisions WHERE status = 'open' AND asset_address = ? "
                    "AND action IN ('buy', 'bid', 'watch_auction') LIMIT 1",
                    (asset_norm,),
                ).fetchone()
                if dup is not None:
                    if action == "bid" and dup["action"] == "watch_auction":
                        promoted_row = dup
                    else:
                        raise ValueError(
                            f"по этому NFT уже открыта позиция #{dup['id']} ({dup['action']}) — сначала закрой её или не дублируй вход"
                        )
            starting_cur, reserved_cur, realized_cur = self._cash_state()
            equity_cur = starting_cur + realized_cur
            avail_cur = equity_cur - reserved_cur
            pos_cost = entry_nano + fee_nano

            if action in CAPITAL_RESERVE_ACTIONS and pos_cost > avail_cur:
                raise ValueError(
                    f"недостаточно виртуального баланса: нужно {_gram(pos_cost)} GRAM, доступно {_gram(avail_cur)} GRAM"
                )

            # Deterministic Policy Engine caps (§1.2): enforced atomically inside write_tx
            if enforce_risk_caps and action in (CAPITAL_RESERVE_ACTIONS | {"watch_auction", "swap"}):
                if equity_cur <= 0 or pos_cost * 100 > equity_cur * max_position_pct:
                    raise ValueError(
                        f"Policy Engine: размер позиции {_gram(pos_cost)} GRAM превышает лимит "
                        f"{max_position_pct}% капитала ({_gram(equity_cur)} GRAM)"
                    )
                if action in CAPITAL_RESERVE_ACTIONS:
                    avail_next = avail_cur - pos_cost
                    if equity_cur <= 0 or avail_next * 100 < equity_cur * min_free_cash_pct:
                        raise ValueError(
                            f"Policy Engine: свободный кэш упадёт до {_gram(avail_next)} GRAM "
                            f"(< {min_free_cash_pct}% от капитала {_gram(equity_cur)} GRAM)"
                        )
                if action in (CAPITAL_RESERVE_ACTIONS | {"swap"}):
                    eff_coll = coll_canon or (
                        _canonical_collection(promoted_row["collection"])
                        if (promoted_row is not None and promoted_row["collection"])
                        else None
                    )
                    if eff_coll:
                        eff_key = eff_coll.lower()
                        cap_acts = tuple(sorted(CAPITAL_RESERVE_ACTIONS | {"swap"}))
                        ph = ", ".join("?" for _ in cap_acts)
                        open_cap_rows = self._db.execute(
                            f"SELECT id, collection, entry_nano, est_fee_nano FROM decisions "
                            f"WHERE status = 'open' AND action IN ({ph})",
                            cap_acts,
                        ).fetchall()
                        coll_cnt = 0
                        coll_exp = 0
                        for r_open in open_cap_rows:
                            if promoted_row is not None and int(r_open["id"]) == int(promoted_row["id"]):
                                continue
                            rc = _canonical_collection(r_open["collection"])
                            if rc and rc.lower() == eff_key:
                                coll_cnt += 1
                                coll_exp += int(r_open["entry_nano"] or 0) + int(r_open["est_fee_nano"] or 0)
                        if coll_cnt + 1 > max_collection_open:
                            raise ValueError(
                                f"Policy Engine: уже открыто {coll_cnt} позиций в коллекции {eff_coll} "
                                f"(лимит {max_collection_open})"
                            )
                        if (coll_exp + pos_cost) * 100 > equity_cur * max_collection_pct:
                            raise ValueError(
                                f"Policy Engine: экспозиция в коллекции {eff_coll} ({_gram(coll_exp + pos_cost)} GRAM) "
                                f"превысит лимит {max_collection_pct}% капитала ({_gram(equity_cur)} GRAM)"
                            )
            if promoted_row is not None:
                prev_thesis = promoted_row["thesis"]
                merged_thesis = (
                    f"{prev_thesis} | Ставка bid ({ts[:10]}, max_bid {_gram(entry_nano)} GRAM): {thesis_clean}"
                    if thesis_clean != prev_thesis else prev_thesis
                )
                prev_strat = promoted_row["strategy"] if ("strategy" in promoted_row.keys() and promoted_row["strategy"]) else strat_clean
                final_strat = strategy or prev_strat
                prev_sigs = json.loads(promoted_row["signals_json"] or "[]")
                merged_sigs = list(dict.fromkeys([*prev_sigs, *sigs]))
                self._db.execute(
                    """UPDATE decisions
                       SET action = 'bid',
                           collection = COALESCE(?, collection),
                           marketplace = COALESCE(?, marketplace),
                           contract_address = COALESCE(?, contract_address),
                           entry_nano = ?,
                           target_exit_nano = COALESCE(?, target_exit_nano),
                           est_fee_nano = ?,
                           offer_checked = CASE WHEN ? = 1 THEN 1 ELSE offer_checked END,
                           thesis = ?,
                           signals_json = ?,
                           strategy = ?
                       WHERE id = ?""",
                    (
                        coll_canon,
                        (marketplace or "").strip() or None,
                        contract_norm,
                        entry_nano,
                        target_nano,
                        fee_nano,
                        1 if offer_checked else 0,
                        merged_thesis,
                        json.dumps(merged_sigs, ensure_ascii=False),
                        final_strat,
                        promoted_row["id"],
                    ),
                )
                row = self._db.execute("SELECT * FROM decisions WHERE id = ?", (promoted_row["id"],)).fetchone()
            else:
                cur = self._db.execute(
                    """INSERT INTO decisions(
                        created_at, action, status, asset_address, collection, marketplace,
                        contract_address, entry_nano, target_exit_nano, est_fee_nano,
                        offer_checked, thesis, signals_json, strategy, acquired_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ts, action, status, asset_norm,
                        coll_canon,
                        (marketplace or "").strip() or None,
                        contract_norm, entry_nano, target_nano, fee_nano,
                        1 if offer_checked else 0, thesis_clean, json.dumps(sigs, ensure_ascii=False), strat_clean,
                        ts if action == "buy" else None,
                    ),
                )
                row = self._db.execute("SELECT * FROM decisions WHERE id = ?", (cur.lastrowid,)).fetchone()
            starting, reserved, realized = self._cash_state()
        out = _row_to_decision(row)
        if promoted_row is not None:
            out["promoted_from_watch"] = True
        avail_after = starting + realized - reserved
        equity = starting + realized
        out["available_cash_gram"] = _gram(avail_after)
        if action in CAPITAL_RESERVE_ACTIONS and equity > 0 and avail_after * 100 < equity * 25:
            warnings.append(
                f"свободный кэш упал ниже 25% капитала ({_gram(avail_after)} из {_gram(equity)} GRAM) "
                "— притормози новые входы до закрытия позиций"
            )
        if warnings:
            out["warnings"] = warnings
        return out

    def close_position(
        self,
        decision_id: int,
        *,
        outcome: str,
        exit_gram: float | int | str | None = None,
        actual_entry_gram: float | int | str | None = None,
        actual_fee_gram: float | int | str | None = None,
        asset_address: str | None = None,
        notes: str | None = None,
        now_ts: int | None = None,
    ) -> dict:
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome должен быть одним из {OUTCOMES}")
        ts = iso_time(now_ts if now_ts is not None else int(time.time()))
        actual_entry_nano = _to_nano(actual_entry_gram, allow_none=True)
        asset_norm_opt = _opt_address(asset_address, "asset_address")

        with write_tx(self._db):
            row = self._db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            if row is None:
                raise ValueError(f"запись #{decision_id} не найдена в журнале")
            if row["status"] != "open":
                raise ValueError(f"запись #{decision_id} уже имеет статус '{row['status']}'")

            # Winning an auction without a resale yet converts open `bid` (max_bid ceiling) into
            # an open held `buy` at actual clearing price, releasing (max_bid - actual_entry) back to cash.
            if outcome == "bid_won" and exit_gram is None:
                if row["action"] != "bid":
                    raise ValueError("перевод bid_won без exit_gram допустим только для открытой ставки action='bid'")
                if actual_entry_nano is None:
                    raise ValueError(
                        "для исхода 'bid_won' без перепродажи укажи actual_entry_gram (фактическая цена выигрыша) "
                        "или передай exit_gram, если актив уже перепродан"
                    )
                if actual_entry_nano > int(row["entry_nano"]):
                    raise ValueError(
                        f"actual_entry_gram ({_gram(actual_entry_nano)}) выше потолка max_bid ({_gram(row['entry_nano'])}) — "
                        "в таком случае используй outcome='outbid'"
                    )
                new_fee_nano = _to_nano(actual_fee_gram) if actual_fee_gram is not None else int(row["est_fee_nano"])
                old_total = int(row["entry_nano"]) + int(row["est_fee_nano"])
                new_total = actual_entry_nano + new_fee_nano
                extra_needed = new_total - old_total
                if extra_needed > 0 and extra_needed > self.available_cash_nano():
                    raise ValueError(
                        f"недостаточно виртуального баланса для увеличения комиссии (+{_gram(extra_needed)} GRAM)"
                    )
                note_clean = (notes or "").strip()
                updated_thesis = row["thesis"]
                if note_clean:
                    updated_thesis = f"{updated_thesis} | Аукцион выигран за {_gram(actual_entry_nano)} GRAM ({ts[:10]}): {note_clean}"
                else:
                    updated_thesis = f"{updated_thesis} | Аукцион выигран за {_gram(actual_entry_nano)} GRAM ({ts[:10]}, потолок был {_gram(row['entry_nano'])} GRAM)"
                self._db.execute(
                    """UPDATE decisions
                       SET action = 'buy', entry_nano = ?, est_fee_nano = ?, thesis = ?, acquired_at = ?
                       WHERE id = ?""",
                    (actual_entry_nano, new_fee_nano, updated_thesis, ts, decision_id),
                )
                updated = self._db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
                avail_after = self.available_cash_nano()
                out = _row_to_decision(updated)
                out["settled_auction"] = True
                out["released_gram"] = _gram(max(0, old_total - new_total))
                out["available_cash_gram"] = _gram(avail_after)
                return out

            # Filling a collection_bid (Instant Sell pool) without a resale yet converts it into an
            # open held `buy` at actual fill price (defaults to bid price) and releases any surplus cash.
            if outcome == "filled" and exit_gram is None:
                if row["action"] != "collection_bid":
                    raise ValueError("исход 'filled' без exit_gram допустим только для открытого action='collection_bid'")
                fill_nano = actual_entry_nano if actual_entry_nano is not None else int(row["entry_nano"])
                if fill_nano > int(row["entry_nano"]):
                    raise ValueError(
                        f"actual_entry_gram ({_gram(fill_nano)}) выше цены collection_bid ({_gram(row['entry_nano'])})"
                    )
                new_fee_nano = _to_nano(actual_fee_gram) if actual_fee_gram is not None else int(row["est_fee_nano"])
                old_total = int(row["entry_nano"]) + int(row["est_fee_nano"])
                new_total = fill_nano + new_fee_nano
                extra_needed = new_total - old_total
                if extra_needed > 0 and extra_needed > self.available_cash_nano():
                    raise ValueError(
                        f"недостаточно виртуального баланса для увеличения комиссии (+{_gram(extra_needed)} GRAM)"
                    )
                filled_asset = asset_norm_opt or row["asset_address"]
                if filled_asset and filled_asset != row["asset_address"]:
                    dup = self._db.execute(
                        "SELECT id, action FROM decisions WHERE status = 'open' AND asset_address = ? "
                        "AND action IN ('buy', 'bid', 'watch_auction') AND id != ? LIMIT 1",
                        (filled_asset, decision_id),
                    ).fetchone()
                    if dup is not None:
                        raise ValueError(
                            f"по этому NFT уже открыта позиция #{dup['id']} ({dup['action']}) — нельзя перевести collection_bid в дубль"
                        )
                note_clean = (notes or "").strip()
                updated_thesis = row["thesis"]
                if note_clean:
                    updated_thesis = f"{updated_thesis} | Instant Sell исполнен по {_gram(fill_nano)} GRAM ({ts[:10]}): {note_clean}"
                else:
                    updated_thesis = f"{updated_thesis} | Instant Sell исполнен по {_gram(fill_nano)} GRAM ({ts[:10]})"
                self._db.execute(
                    """UPDATE decisions
                       SET action = 'buy', asset_address = ?, entry_nano = ?, est_fee_nano = ?, thesis = ?, acquired_at = ?
                       WHERE id = ?""",
                    (filled_asset, fill_nano, new_fee_nano, updated_thesis, ts, decision_id),
                )
                updated = self._db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
                avail_after = self.available_cash_nano()
                out = _row_to_decision(updated)
                out["settled_collection_bid"] = True
                out["released_gram"] = _gram(max(0, old_total - new_total))
                out["available_cash_gram"] = _gram(avail_after)
                return out

            fee_nano = _to_nano(actual_fee_gram) if actual_fee_gram is not None else int(row["est_fee_nano"])
            if outcome in ("outbid", "offer_rejected", "expired", "cancelled"):
                exit_nano = _to_nano(exit_gram, allow_none=True)
                # Cancelled/expired offer or listing: only gas/fees paid (default 0 if not spent)
                pnl_nano = -fee_nano if actual_fee_gram is not None else 0
                if actual_fee_gram is None:
                    fee_nano = 0
            else:
                if exit_gram is None:
                    raise ValueError(f"для исхода '{outcome}' нужно указать exit_gram")
                exit_nano = _to_nano(exit_gram)
                entry_nano = actual_entry_nano if actual_entry_nano is not None else int(row["entry_nano"])
                if outcome == "bid_won" and actual_entry_nano is None and row["action"] == "bid" and exit_nano <= entry_nano:
                    raise ValueError(
                        "похоже, ты передал цену выигрыша аукциона в exit_gram (<= max_bid) — это создаст ложный убыток! "
                        "Если актив выигран и ещё не перепродан, передай actual_entry_gram=<цена выигрыша> и exit_gram=null "
                        "(позиция станет открытой покупкой buy с возвратом остатка max_bid в кэш). "
                        "Если актив уже перепродан дешевле max_bid, явно передай оба поля: actual_entry_gram и exit_gram."
                    )
                pnl_nano = exit_nano - entry_nano - fee_nano

            if actual_entry_nano is not None:
                self._db.execute("UPDATE decisions SET entry_nano = ? WHERE id = ?", (actual_entry_nano, decision_id))
            self._db.execute(
                """UPDATE decisions
                   SET status = 'closed', closed_at = ?, outcome = ?,
                       exit_nano = ?, actual_fee_nano = ?, pnl_nano = ?, close_notes = ?
                   WHERE id = ?""",
                (ts, outcome, exit_nano, fee_nano, pnl_nano, (notes or "").strip() or None, decision_id),
            )
            updated = self._db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            avail_after = self.available_cash_nano()
        out = _row_to_decision(updated)
        out["available_cash_gram"] = _gram(avail_after)
        return out

    def list_decisions(
        self,
        *,
        status: str | None = None,
        action: str | None = None,
        strategy: str | None = None,
        collection: str | None = None,
        decision_id: int | None = None,
        limit: int | None = 20,
    ) -> list[dict]:
        clauses, params = [], []
        if decision_id is not None:
            clauses.append("id = ?")
            params.append(int(decision_id))
        if status:
            clauses.append("status = ?")
            params.append(status)
        if action:
            if action not in ACTIONS:
                raise ValueError(f"action должен быть одним из {ACTIONS}")
            clauses.append("action = ?")
            params.append(action)
        if strategy and strategy not in STRATEGIES:
            raise ValueError(f"strategy должен быть одним из {STRATEGIES}")
        if collection:
            raw_c = collection.strip()
            canon_c = _canonical_collection(raw_c) or raw_c
            if canon_c.lower() != raw_c.lower():
                clauses.append("(LOWER(collection) = LOWER(?) OR LOWER(collection) = LOWER(?))")
                params.extend([canon_c, raw_c])
            else:
                clauses.append("LOWER(collection) = LOWER(?)")
                params.append(canon_c)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        cap = None if limit is None else max(1, min(int(limit), 500))
        if strategy:
            rows = self._db.execute(f"SELECT * FROM decisions {where} ORDER BY id DESC", params).fetchall()
            out = []
            for r in rows:
                d = _row_to_decision(r)
                if d["strategy"] == strategy:
                    out.append(d)
                    if cap is not None and len(out) >= cap:
                        break
            return out
        if cap is None:
            rows = self._db.execute(f"SELECT * FROM decisions {where} ORDER BY id DESC", params).fetchall()
        else:
            rows = self._db.execute(
                f"SELECT * FROM decisions {where} ORDER BY id DESC LIMIT ?",
                (*params, cap),
            ).fetchall()
        return [_row_to_decision(r) for r in rows]

    def strategy_analytics(self, *, now_ts: int | None = None) -> tuple[list[dict], list[dict]]:
        """Compare all strategies side by side (PnL, win-rate, avg hold, ROI/day, Time-Stop stale positions)."""
        cur_ts = now_ts if now_ts is not None else int(time.time())
        rows = self._db.execute("SELECT * FROM decisions WHERE status IN ('open', 'closed') ORDER BY id DESC").fetchall()

        buckets: dict[str, dict] = {
            s: {
                "strategy": s,
                "open_count": 0,
                "watch_count": 0,
                "closed_count": 0,
                "wins": 0,
                "losses": 0,
                "breakeven": 0,
                "pnl_nano": 0,
                "reserved_nano": 0,
                "roi_sum_pct": 0.0,
                "roi_n": 0,
                "hold_days_sum": 0.0,
                "hold_n": 0,
                "stale_open": 0,
                "timestop_open": 0,
            }
            for s in STRATEGIES
        }
        stale_positions: list[dict] = []

        for r in rows:
            strat = (r["strategy"] if "strategy" in r.keys() and r["strategy"] in buckets else None) or infer_strategy(
                r["action"], thesis=r["thesis"], entry_nano=r["entry_nano"], target_exit_nano=r["target_exit_nano"],
            )
            b = buckets[strat]
            if r["status"] == "open":
                if r["action"] == "watch_auction":
                    b["watch_count"] += 1
                else:
                    b["open_count"] += 1
                if r["action"] in CAPITAL_RESERVE_ACTIONS:
                    b["reserved_nano"] += int(r["entry_nano"] or 0) + int(r["est_fee_nano"] or 0)
                if r["action"] == "buy":
                    created_u = _parse_iso_unix(r["created_at"])
                    if created_u is not None and cur_ts >= created_u:
                        age_days = round((cur_ts - created_u) / 86400.0, 1)
                        md_days, stop_days = STRATEGY_TIME_STOP_DAYS.get(strat, (3, 7))
                        if age_days >= md_days:
                            stage = "time_stop" if age_days >= stop_days else "markdown"
                            b["stale_open"] += 1
                            if stage == "time_stop":
                                b["timestop_open"] += 1
                            stale_positions.append({
                                "id": r["id"],
                                "strategy": strat,
                                "stage": stage,
                                "age_days": age_days,
                                "markdown_days": md_days,
                                "time_stop_days": stop_days,
                                "collection": r["collection"],
                                "marketplace": r["marketplace"],
                                "asset_address": r["asset_address"],
                                "entry_gram": _gram(r["entry_nano"]),
                                "target_exit_gram": _gram(r["target_exit_nano"]),
                            })
            else:
                b["closed_count"] += 1
                pnl = int(r["pnl_nano"] or 0)
                b["pnl_nano"] += pnl
                if pnl > 0:
                    b["wins"] += 1
                elif pnl < 0:
                    b["losses"] += 1
                else:
                    b["breakeven"] += 1
                entry = int(r["entry_nano"] or 0)
                if entry > 0 and r["outcome"] in ("sold", "bid_won", "filled", "offer_accepted", "mark_to_market"):
                    b["roi_sum_pct"] += (pnl / entry) * 100.0
                    b["roi_n"] += 1
                c_u = _parse_iso_unix(r["created_at"])
                x_u = _parse_iso_unix(r["closed_at"])
                if c_u is not None and x_u is not None and x_u >= c_u and r["outcome"] in ("sold", "bid_won", "filled", "offer_accepted", "mark_to_market"):
                    b["hold_days_sum"] += max(0.05, (x_u - c_u) / 86400.0)
                    b["hold_n"] += 1

        by_strategy: list[dict] = []
        for s in STRATEGIES:
            b = buckets[s]
            if b["open_count"] == 0 and b["watch_count"] == 0 and b["closed_count"] == 0:
                continue
            settled = b["wins"] + b["losses"]
            sample_ok = settled >= MIN_STAT_SAMPLE
            stat_note = None if sample_ok else f"мало данных (N={settled}<{MIN_STAT_SAMPLE})"
            wr = fmt(Fraction(round((b["wins"] / settled) * 1000), 10)) + "%" if settled else None
            avg_roi = round(b["roi_sum_pct"] / b["roi_n"], 1) if b["roi_n"] else None
            avg_hold = round(b["hold_days_sum"] / b["hold_n"], 2) if b["hold_n"] else None
            roi_per_day = round(avg_roi / max(avg_hold, 0.25), 2) if (avg_roi is not None and avg_hold is not None) else None
            by_strategy.append({
                "strategy": s,
                "open_count": b["open_count"],
                "watch_count": b["watch_count"],
                "closed_count": b["closed_count"],
                "settled_count": settled,
                "sample_sufficient": sample_ok,
                "stat_note": stat_note,
                "wins": b["wins"],
                "losses": b["losses"],
                "breakeven": b["breakeven"],
                "win_rate_pct": wr,
                "realized_pnl_gram": _gram(b["pnl_nano"]),
                "reserved_gram": _gram(b["reserved_nano"]),
                "avg_roi_pct": avg_roi,
                "avg_hold_days": avg_hold,
                "roi_per_day_pct": roi_per_day,
                "stale_open": b["stale_open"],
                "timestop_open": b["timestop_open"],
            })
        by_strategy.sort(
            key=lambda x: (
                not x["sample_sufficient"],
                -(x["roi_per_day_pct"] if x["roi_per_day_pct"] is not None else -9999.0),
                -x["open_count"],
                x["strategy"],
            )
        )
        stale_positions.sort(key=lambda x: (x["stage"] != "time_stop", -x["age_days"]))
        return by_strategy, stale_positions

    def portfolio_report(
        self,
        *,
        now_ts: int | None = None,
        compact: bool = False,
        floor_by_collection: dict[str, int] | None = None,
    ) -> dict:
        with read_tx(self._db):
            starting, reserved, realized = self._cash_state()
            available = starting + realized - reserved
            equity = starting + realized

            open_rows = self._db.execute("SELECT * FROM decisions WHERE status = 'open' ORDER BY id DESC").fetchall()
            closed_rows = self._db.execute("SELECT * FROM decisions WHERE status = 'closed' ORDER BY id DESC").fetchall()
            skipped_count = int(self._db.execute("SELECT COUNT(*) FROM decisions WHERE status = 'skipped'").fetchone()[0])
            skipped_rows = self._db.execute(
                "SELECT id, created_at, asset_address, collection, marketplace, contract_address, entry_nano, signals_json "
                "FROM decisions WHERE status = 'skipped' AND asset_address IS NOT NULL "
                "ORDER BY id DESC LIMIT 60"
            ).fetchall()
            lessons_count = int(
                self._db.execute("SELECT COUNT(*) FROM lessons WHERE confidence != 'retired'").fetchone()[0]
            )
            by_strategy, stale_positions = self.strategy_analytics(now_ts=now_ts)

        recent_skipped: list[dict] = []
        by_skip_asset: dict[str, dict] = {}
        for r in skipped_rows:
            a = r["asset_address"]
            raw_sigs = json.loads(r["signals_json"] or "[]")
            sig_tokens = set().union(*(_extract_signal_tokens(str(s)) for s in raw_sigs)) if raw_sigs else set()
            is_intr = bool(sig_tokens & _INTRINSIC_CRITICAL_CODES)
            is_crit = is_intr or bool(sig_tokens & CRITICAL_SIGNAL_CODES)
            if a in by_skip_asset:
                # Aggregate prior critical / intrinsic-critical skips on the same NFT so a newer
                # price-only skip can never shadow an earlier SBT/burned/fake/honeypot verdict!
                existing = by_skip_asset[a]
                if is_intr:
                    existing["has_intrinsic_critical"] = True
                    existing["has_critical"] = True
                elif is_crit:
                    rc = r["contract_address"]
                    if rc is None or rc == existing.get("contract_address"):
                        existing["has_critical"] = True
                    if rc:
                        cc_list = existing.setdefault("critical_contracts", [])
                        if rc not in cc_list:
                            cc_list.append(rc)
                continue
            if len(recent_skipped) >= 15:
                continue
            entry: dict = {
                "id": r["id"],
                "created_at": r["created_at"],
                "asset_address": a,
                "collection": r["collection"],
                "marketplace": r["marketplace"],
                "entry_gram": _gram(r["entry_nano"]),
            }
            if r["contract_address"]:
                entry["contract_address"] = r["contract_address"]
            if is_crit:
                entry["has_critical"] = True
                if r["contract_address"]:
                    entry["critical_contracts"] = [r["contract_address"]]
            if is_intr:
                entry["has_intrinsic_critical"] = True
            recent_skipped.append(entry)
            by_skip_asset[a] = entry

        wins = losses = breakeven = 0
        by_coll: dict[str, dict[str, int]] = {}
        by_mp: dict[str, dict[str, int]] = {}
        for r in closed_rows:
            pnl = int(r["pnl_nano"] or 0)
            if pnl > 0:
                wins += 1
            elif pnl < 0:
                losses += 1
            else:
                breakeven += 1
            c = r["collection"] or "без коллекции"
            by_coll.setdefault(c, {"closed": 0, "pnl_nano": 0})
            by_coll[c]["closed"] += 1
            by_coll[c]["pnl_nano"] += pnl
            m = r["marketplace"] or "не указана"
            by_mp.setdefault(m, {"closed": 0, "pnl_nano": 0})
            by_mp[m]["closed"] += 1
            by_mp[m]["pnl_nano"] += pnl

        settled = wins + losses
        win_rate = fmt(Fraction(round((wins / settled) * 1000), 10)) + "%" if settled else None
        roi_pct = fmt(Fraction(round((realized / starting) * 1000), 10)) + "%" if starting > 0 else None

        mtm_fields: dict = {}
        if floor_by_collection is not None:
            fl_norm: dict[str, int] = {}
            for k, v in floor_by_collection.items():
                if not k or v is None or int(v) <= 0:
                    continue
                iv = int(v)
                fl_norm[str(k).strip().lower()] = iv
                ck = _canonical_collection(str(k))
                if ck:
                    fl_norm[ck.lower()] = iv
            mtm_priced = 0
            mtm_unpriced = 0
            unrealized_mtm_nano = 0
            for r in open_rows:
                if r["action"] != "buy":
                    continue
                raw_coll = (r["collection"] or "").strip()
                canon_coll = _canonical_collection(raw_coll) or raw_coll
                fl_nano = fl_norm.get(canon_coll.lower()) or fl_norm.get(raw_coll.lower())
                if fl_nano is not None:
                    # Conservative net liquidation at live fixed floor (5% marketplace fee + 0.25 GRAM gas)
                    net_liq_nano = max(0, fl_nano - (fl_nano * 5) // 100 - 250_000_000)
                    unrealized_mtm_nano += net_liq_nano - int(r["entry_nano"])
                    mtm_priced += 1
                else:
                    mtm_unpriced += 1
            mtm_fields = {
                "unrealized_mtm_gram": _gram(unrealized_mtm_nano) if mtm_priced else None,
                "mtm_equity_gram": _gram(equity + unrealized_mtm_nano) if mtm_priced else None,
                "mtm_priced_count": mtm_priced,
                "mtm_unpriced_count": mtm_unpriced,
            }

        return {
            "mode": "shadow_paper_trading",
            "real_funds_at_risk": False,
            "starting_bankroll_gram": _gram(starting),
            "available_cash_gram": _gram(available),
            "reserved_in_open_gram": _gram(reserved),
            "realized_pnl_gram": _gram(realized),
            "realized_roi_pct": roi_pct,
            "virtual_equity_gram": _gram(equity),
            **mtm_fields,
            "counts": {
                "open": len(open_rows),
                "closed": len(closed_rows),
                "skipped": skipped_count,
                "wins": wins,
                "losses": losses,
                "breakeven": breakeven,
                "active_lessons": lessons_count,
            },
            "win_rate_pct": win_rate,
            "open_positions": [
                _compact_decision(_row_to_decision(r), thesis_max=80) if compact else _row_to_decision(r)
                for r in open_rows
            ],
            "recent_closed": [
                _compact_decision(_row_to_decision(r), thesis_max=60) if compact else _row_to_decision(r)
                for r in closed_rows[: (3 if compact else 10)]
            ],
            "recent_skipped": recent_skipped,
            "by_strategy": by_strategy,
            "stale_positions": stale_positions,
            "by_collection": (
                []
                if compact
                else [
                    {"collection": k, "closed": v["closed"], "pnl_gram": _gram(v["pnl_nano"])}
                    for k, v in sorted(by_coll.items(), key=lambda kv: -kv[1]["pnl_nano"])
                ]
            ),
            "by_marketplace": [
                {"marketplace": k, "closed": v["closed"], "pnl_gram": _gram(v["pnl_nano"])}
                for k, v in sorted(by_mp.items(), key=lambda kv: -kv[1]["pnl_nano"])
            ],
        }

    # --- L2: distilled reflection lessons ---

    def add_lesson(
        self,
        *,
        category: str,
        rule: str,
        evidence_ids: list[int] | None = None,
        collection: str | None = None,
        confidence: str = "hypothesis",
        lesson_id: int | None = None,
        now_ts: int | None = None,
    ) -> dict:
        if category not in LESSON_CATEGORIES:
            raise ValueError(f"category должен быть одним из {LESSON_CATEGORIES}")
        if confidence not in CONFIDENCES:
            raise ValueError(f"confidence должен быть одним из {CONFIDENCES}")
        rule_clean = (rule or "").strip()
        if not rule_clean:
            raise ValueError("rule не может быть пустым")
        _check_safe_lesson_text(rule_clean, "rule")
        coll_clean = (collection or "").strip() or None
        if coll_clean:
            _check_safe_lesson_text(coll_clean, "collection")

        ts = iso_time(now_ts if now_ts is not None else int(time.time()))
        with write_tx(self._db):
            ev_clean: list[int] = []
            closed_evidence = 0
            for eid in evidence_ids or []:
                if not isinstance(eid, int) or isinstance(eid, bool) or eid <= 0:
                    raise ValueError(f"evidence_ids должны быть положительными ID записей L1, получено: {eid!r}")
                row_ev = self._db.execute("SELECT status, outcome FROM decisions WHERE id = ?", (eid,)).fetchone()
                if row_ev is None:
                    raise ValueError(f"запись L1 #{eid} не найдена в журнале")
                if eid not in ev_clean:
                    ev_clean.append(eid)
                    if row_ev["status"] == "closed" and row_ev["outcome"] in _REAL_MARKET_OUTCOMES:
                        closed_evidence += 1
            if confidence == "validated" and closed_evidence < 2:
                raise ValueError(
                    f"для confidence='validated' нужно минимум 2 закрытые сделки L1 с рыночным исходом в evidence_ids "
                    f"(сейчас подходящих: {closed_evidence}) — используй confidence='hypothesis'"
                )
            if lesson_id is not None:
                existing = self._db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
                if existing is None:
                    raise ValueError(f"урок L2 #{lesson_id} не найден")
                self._db.execute(
                    """UPDATE lessons
                       SET updated_at = ?, category = ?, collection = ?, rule = ?, evidence_ids = ?, confidence = ?
                       WHERE id = ?""",
                    (ts, category, coll_clean, rule_clean, json.dumps(ev_clean), confidence, lesson_id),
                )
                row = self._db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
            else:
                cur = self._db.execute(
                    """INSERT INTO lessons(created_at, updated_at, category, collection, rule, evidence_ids, confidence)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (ts, ts, category, coll_clean, rule_clean, json.dumps(ev_clean), confidence),
                )
                row = self._db.execute("SELECT * FROM lessons WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_lesson(row)

    def get_lessons(
        self,
        *,
        category: str | None = None,
        collection: str | None = None,
        include_retired: bool = False,
        limit: int = 20,
    ) -> list[dict]:
        clauses, params = [], []
        if not include_retired:
            clauses.append("confidence != 'retired'")
        if category:
            if category not in LESSON_CATEGORIES:
                raise ValueError(f"category должен быть одним из {LESSON_CATEGORIES}")
            clauses.append("category = ?")
            params.append(category)
        if collection:
            clauses.append("(collection IS NULL OR LOWER(collection) = LOWER(?))")
            params.append(collection.strip())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._db.execute(
            f"SELECT * FROM lessons {where} ORDER BY CASE confidence WHEN 'validated' THEN 0 WHEN 'hypothesis' THEN 1 ELSE 2 END, id DESC LIMIT ?",
            (*params, max(1, min(limit, 100))),
        ).fetchall()
        return [_row_to_lesson(r) for r in rows]
