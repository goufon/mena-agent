"""Event-driven auto-dispatcher from `watch_shadow.py` to focused short Hermes sessions (PR #30).

Keeps zero LLM token cost while idle, wakes a short, tightly scoped Hermes `--oneshot` run
only when actionable monitor events arrive (or on an optional periodic schedule), enforces
strict cooldown / hourly / daily quotas & timeouts, computes an automatic before/after
`PaperJournal` diff, writes a structured `.cache/hermes_runs.jsonl` audit log plus full per-run
transcripts in `.cache/hermes_logs/`, and renders compact HTML summaries for Telegram.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from mena_agent.chain.units import iso_time
from mena_agent.journal import DEFAULT_PATH as DEFAULT_JOURNAL_PATH
from mena_agent.journal import PaperJournal
from mena_agent.journal.store import CRITICAL_SIGNAL_CODES, _extract_signal_tokens
from mena_agent.redact import redact_secrets, scrub_subprocess_env

from .notify import _esc, _fmt_msk, _short_price
from .watcher import MonitorEvent

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CACHE_DIR = _REPO_ROOT / ".cache"

DEFAULT_HERMES_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
DEFAULT_HERMES_SKILLS = ("ton-paper-trader", "ton-gift-hunter", "ton-offer-safety")
DEFAULT_RUNS_LOG_PATH = _CACHE_DIR / "hermes_runs.jsonl"
DEFAULT_LOGS_DIR = _CACHE_DIR / "hermes_logs"
DEFAULT_DISPATCH_STATE_PATH = _CACHE_DIR / "hermes_dispatcher_state.json"

_URGENT_EVENT_KINDS = frozenset({
    "WATCH_AUCTION_WINDOW",
    "AUCTION_ENDING_SOON",
    "COLLECTION_BID_KILL_SWITCH",
})
_PORTFOLIO_EVENT_KINDS = frozenset({
    "BUY_LISTING_SOLD",
    "POSITION_TIME_STOP",
    "COLLECTION_BID_FILLED",
    "AUCTION_OUTBID",
    "AUCTION_WON",
    "PORTFOLIO_FLOOR_DROP",
    "P2P_OWNER_CHANGED",
    "P2P_NFT_LISTED",
})
_SNIPE_EVENT_KINDS = frozenset({
    "NEW_SNIPE_SALE",
    "NEW_SNIPE_AUCTION",
})
_MODE_RU = {
    "urgent_window": "Срочное окно",
    "portfolio_events": "События портфеля",
    "snipes": "Свежие снайпы",
    "periodic_hunt": "Плановый скан",
}
_SESSION_RE = re.compile(r"Session:\s+([A-Za-z0-9._-]+)")


@dataclass(frozen=True)
class DispatcherConfig:
    model: str = DEFAULT_HERMES_MODEL
    skills: tuple[str, ...] = DEFAULT_HERMES_SKILLS
    toolsets: tuple[str, ...] = ("mena_ton",)
    max_turns: int = 16
    timeout_s: int = 600
    cooldown_s: float = 900.0
    max_runs_per_hour: int = 3
    max_runs_per_day: int = 18
    periodic_interval_s: float = 0.0
    max_snipes_per_run: int = 4
    repo_dir: Path = _REPO_ROOT
    runs_log_path: Path = DEFAULT_RUNS_LOG_PATH
    logs_dir: Path = DEFAULT_LOGS_DIR
    state_path: Path = DEFAULT_DISPATCH_STATE_PATH
    hermes_bin: str | None = None


@dataclass(frozen=True)
class DispatchPlan:
    mode: str  # "urgent_window" | "portfolio_events" | "snipes" | "periodic_hunt"
    urgent: bool
    reason: str
    events: tuple[MonitorEvent, ...] = ()
    prompt: str = ""


@dataclass
class DispatchResult:
    ts: str
    mode: str
    reason: str
    events_count: int
    exit_code: int
    timed_out: bool
    duration_s: float
    log_file: str
    prompt_file: str
    session_id: str | None = None
    new_decisions: list[dict] = field(default_factory=list)
    closed_decisions: list[dict] = field(default_factory=list)
    available_cash_gram: str | None = None
    open_count: int = 0
    realized_pnl_gram: str | None = None
    audit_warnings: list[str] = field(default_factory=list)
    error: str | None = None

    def to_log_dict(self) -> dict:
        return {
            "ts": self.ts,
            "mode": self.mode,
            "reason": self.reason,
            "events_count": self.events_count,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_s": round(self.duration_s, 1),
            "session_id": self.session_id,
            "new_decision_ids": [d["id"] for d in self.new_decisions],
            "new_actions": [f"#{d['id']}:{d['action']}({d.get('strategy') or '-'})" for d in self.new_decisions],
            "closed_decision_ids": [d["id"] for d in self.closed_decisions],
            "available_cash_gram": self.available_cash_gram,
            "open_count": self.open_count,
            "realized_pnl_gram": self.realized_pnl_gram,
            "audit_warnings": self.audit_warnings,
            "log_file": self.log_file,
            "prompt_file": self.prompt_file,
            "error": self.error,
        }


def _load_dispatch_state(path: Path | None) -> dict:
    empty = {"run_timestamps": [], "last_run_ts": 0.0, "last_periodic_ts": 0.0}
    if path is None or not path.exists():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "run_timestamps": [float(x) for x in (raw.get("run_timestamps") or []) if isinstance(x, (int, float))],
                "last_run_ts": float(raw.get("last_run_ts") or 0.0),
                "last_periodic_ts": float(raw.get("last_periodic_ts") or 0.0),
            }
    except (OSError, ValueError):
        pass
    return empty


def _save_dispatch_state(path: Path | None, state: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _format_event_bullet(ev: MonitorEvent) -> str:
    d = ev.data or {}
    parts = [f"- [{ev.kind}] {ev.message}"]
    extra: list[str] = []
    if ev.decision_id is not None:
        extra.append(f"decision_id=#{ev.decision_id}")
    if ev.nft:
        extra.append(f"NFT={ev.nft}")
    if d.get("contract") and d.get("contract") != ev.nft:
        extra.append(f"контракт={d['contract']}")
    if d.get("strategy"):
        extra.append(f"strategy={d['strategy']}")
    if d.get("driver"):
        extra.append(f"драйвер={d['driver']}")
    if extra:
        parts.append("  (" + ", ".join(extra) + ")")
    return "\n".join(parts)


_SHARED_HYGIENE = (
    "Работаем строго в Shadow Mode (реальные средства НЕ тратятся) по скиллам `ton-paper-trader`, `ton-gift-hunter`, `ton-offer-safety`.\n"
    "Обязательные правила:\n"
    "- Вызови `paper_portfolio_report` и `paper_get_lessons` первым шагом.\n"
    "- Передавай `response_format=\"concise\"` в `ton_check_offer` и `ton_nft_history`.\n"
    "- Записывай `paper_record_decision` СРАЗУ после проверки каждых 1–2 кандидатов (НЕ копи все записи на конец сессии!). Строгий JSON (`true`/`false`/`null` с маленькой буквы), тезис 150–300 символов, полные `EQ…` адреса.\n"
    "- Свободный кэш НЕ ниже 25% капитала (125 GRAM). Комиссия выхода на перепродаже ВСЕГДА 5% + 0.25 газа (или точная комиссия Instant Sell + 0.35 газа для `auction_instant_arb`).\n"
    "- Якори цены на `медиану`/`p75` из `driver_sales_30d`; при `two_sample_spread` опирайся на `min` и обычную модель; при `median_outlier` вход возможен, только если сама цена входа ниже медианы с запасом ≥ 15%.\n"
    "- НИКОГДА не перекрывай `driver_sales_30d` `median`/`p75` тонким неподтверждённым символом (`symbol`) или `ultra_rare_combo`: если текущая мин. ставка/цена УЖЕ выше `p75` подтверждённого драйвера и нет `auction_instant_arb` → ВСЕГДА `skip`!\n"
    "- Для `watch_auction`: `entry_gram` = жёсткий потолок `max_bid` (< `target_exit_gram`), НИКОГДА не текущая мин. ставка! При `instant_sell_floor.arb_viable == true` можно использовать `strategy=\"auction_instant_arb\"` даже при низкой ликвидности витрины.\n"
    "- НЕ завершай сессию, пока КАЖДЫЙ проверенный через `ton_check_offer` кандидат не записан в SQLite (`buy`/`bid`/`watch_auction`/`skip`).\n"
)


def build_focused_prompt(mode: str, events: tuple[MonitorEvent, ...]) -> str:
    """Build a short, single-purpose Hermes prompt for the selected event batch."""
    bullets = "\n".join(_format_event_bullet(ev) for ev in events)
    if mode == "urgent_window":
        return (
            "Авто-запуск Shadow Mode — СРОЧНОЕ ОКНО (Watchlist / аукцион / kill-switch).\n\n"
            + _SHARED_HYGIENE
            + "\nРазбери ТОЛЬКО эти срочные события:\n"
            + bullets
            + "\n\nПлан:\n"
            "1. Для каждого `WATCH_AUCTION_WINDOW`: проверь аукцион живым `ton_check_offer` (для `auction_instant_arb` ОБЯЗАТЕЛЬНО перепроверь живой Instant Sell бид: активен, открытые слоты, срок `finish_at >= end + 2h`!).\n"
            "2. Если ставка в рамках актуального потолка `max_bid` → переведи план в ставку `action=\"bid\"` (или закрой Watchlist как `outbid`/`cancelled`, если пол/флор просел).\n"
            "3. Для `COLLECTION_BID_KILL_SWITCH` → закрой бид как `cancelled` (fee=0).\n"
            "В конце дай короткий отчёт по фактам с полными `EQ…` адресами."
        )
    if mode == "portfolio_events":
        return (
            "Авто-запуск Shadow Mode — РЕВИЗИЯ СОБЫТИЙ ПОРТФЕЛЯ.\n\n"
            + _SHARED_HYGIENE
            + "\nРазбери ТОЛЬКО эти события по открытым позициям:\n"
            + bullets
            + "\n\nПлан:\n"
            "1. Для `BUY_LISTING_SOLD`: проверь `ton_nft_history`. Если есть повторная ончейн-перепродажа дороже/дешевле входа → `sold` по реальной цене (`actual_fee = 5% + 0.25`); если выкуплен ровно по цене входа и ушёл в кошелёк/Telegram-шлюз без перепродажи → `cancelled` (`actual_fee = 0`, без фейкового PnL).\n"
            "2. Для `POSITION_TIME_STOP`: проверь `ton_nft_history` и живой флор коллекции — при отсутствии перепродажи закрой честно `mark_to_market` по фикс-флору или предложи уценку/`sell_offer`.\n"
            "3. Для `COLLECTION_BID_FILLED` / `AUCTION_OUTBID` → обнови статус позиции честно через `paper_close_position`.\n"
            "В конце дай короткий отчёт по фактам с полными `EQ…` адресами и новым балансом."
        )
    if mode == "snipes":
        return (
            "Авто-запуск Shadow Mode — ПРОВЕРКА СВЕЖИХ СНАЙПОВ МОНИТОРА.\n\n"
            + _SHARED_HYGIENE
            + "\nПроверь ТОЛЬКО перечисленные ниже свежие снайпы (не сканируй весь рынок заново!):\n"
            + bullets
            + "\n\nПлан:\n"
            "1. Пропускай адреса, которые уже есть в открытых позициях или `recent_skipped` (если цена не снизилась).\n"
            "2. Проверь оставшиеся через `ton_check_offer` (для прошедших отбор — дополнительно `ton_nft_history`).\n"
            "3. Запиши КАЖДЫЙ проверенный лот через `paper_record_decision` (`buy` [`fast_flip` или `rare_hold`], `watch_auction` [`auction_late` или `auction_instant_arb`], либо `skip` с точными цифрами `медиана`/`p75`/`max` и причиной).\n"
            "В конце дай компактный отчёт по фактам с `#ID`, полными `EQ…` адресами и свободным кэшем."
        )
    return (
        "Авто-запуск Shadow Mode — ПЛАНОВЫЙ КОРОТКИЙ СКАН АУКЦИОНОВ И INSTANT SELL.\n\n"
        + _SHARED_HYGIENE
        + "\nПлан (жёсткий бюджет времени, уложиться за 3–5 минут):\n"
        "1. Вызови `ton_market_search(scope=\"underpriced\", deal_kind=\"auction\", max_auction_hours=168, max_price_gram=35, driver=\"auto\", limit=12)` и проверь НЕ БОЛЕЕ 3 свежих аукционов (не дублируя открытые и `recent_skipped`), обращая внимание на `driver_sales_30d` и `instant_sell_floor` (`auction_instant_arb`).\n"
        "2. СРАЗУ запиши решения по проверенным аукционам (по 1–2 за ход, не откладывай на финал!).\n"
        "3. Вызови `ton_market_search(scope=\"instant_sell\", min_price_gram=5, max_price_gram=25)` — если есть коллекция с `outbid_viable == true`, сделай её полный 500-деплойный скан и проверь верхний бид; если ни у одной `outbid_viable` нет — НЕ трать ходы на 10 `skip` подряд (максимум 1–2 лучших по спреду) и выдай компактный отчёт."
    )


def plan_dispatch(
    events: list[MonitorEvent],
    *,
    config: DispatcherConfig,
    state: dict,
    now_ts: float,
) -> tuple[DispatchPlan | None, str | None]:
    """Select the highest-priority focused Hermes batch allowed by quotas & cooldown.

    Returns `(plan, skip_reason)`. When `plan` is None, `skip_reason` explains why
    (e.g. `no_events`, `cooldown`, `hourly_cap`, `daily_cap`).
    """
    runs = [t for t in (state.get("run_timestamps") or []) if (now_ts - t) < 86400.0]
    runs_hour = [t for t in runs if (now_ts - t) < 3600.0]
    if len(runs) >= config.max_runs_per_day:
        return None, f"daily_cap ({len(runs)}/{config.max_runs_per_day})"
    if len(runs_hour) >= config.max_runs_per_hour:
        return None, f"hourly_cap ({len(runs_hour)}/{config.max_runs_per_hour})"

    actionable = [ev for ev in events if ev.severity in ("action", "critical")]
    urgent_evs = [ev for ev in actionable if ev.kind in _URGENT_EVENT_KINDS]
    portfolio_evs = [ev for ev in actionable if ev.kind in _PORTFOLIO_EVENT_KINDS]
    snipe_evs = [ev for ev in actionable if ev.kind in _SNIPE_EVENT_KINDS]

    last_run_ts = float(state.get("last_run_ts") or 0.0)
    in_cooldown = (now_ts - last_run_ts) < config.cooldown_s

    # Priority 1: Urgent windows bypass standard cooldown (e.g. Watchlist closing in < 70m!)
    if urgent_evs:
        batch = tuple(urgent_evs[:4])
        reason = ", ".join(sorted({e.kind for e in batch}))
        return DispatchPlan(
            mode="urgent_window",
            urgent=True,
            reason=reason,
            events=batch,
            prompt=build_focused_prompt("urgent_window", batch),
        ), None

    if in_cooldown and (portfolio_evs or snipe_evs):
        rem_m = max(1, int((config.cooldown_s - (now_ts - last_run_ts)) // 60))
        return None, f"cooldown (~{rem_m}м до следующего запуска)"

    # Priority 2: Portfolio lifecycle events (sold listings, time-stops, filled bids)
    if portfolio_evs:
        batch = tuple(portfolio_evs[:5])
        reason = ", ".join(sorted({e.kind for e in batch}))
        return DispatchPlan(
            mode="portfolio_events",
            urgent=False,
            reason=reason,
            events=batch,
            prompt=build_focused_prompt("portfolio_events", batch),
        ), None

    # Priority 3: Fresh snipe anomalies (capped at `max_snipes_per_run`, highest score first)
    if snipe_evs:
        snipe_sorted = sorted(
            snipe_evs,
            key=lambda e: -float((e.data or {}).get("rank_score") or 0.0),
        )
        batch = tuple(snipe_sorted[: max(1, config.max_snipes_per_run)])
        reason = f"{len(batch)} свежих снайпов"
        return DispatchPlan(
            mode="snipes",
            urgent=False,
            reason=reason,
            events=batch,
            prompt=build_focused_prompt("snipes", batch),
        ), None

    # Priority 4: Optional periodic scan (only when explicitly enabled via periodic_interval_s > 0)
    if config.periodic_interval_s > 0:
        last_per = float(state.get("last_periodic_ts") or 0.0)
        if not in_cooldown and (now_ts - last_per) >= config.periodic_interval_s:
            return DispatchPlan(
                mode="periodic_hunt",
                urgent=False,
                reason="плановый скан по расписанию",
                events=(),
                prompt=build_focused_prompt("periodic_hunt", ()),
            ), None

    return None, "no_events"


def _default_runner(cmd: list[str], *, cwd: Path, timeout_s: int, log_path: Path) -> tuple[int, bool, str]:
    """Run Hermes subprocess with strict timeout, scrubbed env, and redacted log output."""
    clean_env = scrub_subprocess_env()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=clean_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        out = redact_secrets(proc.stdout or "")
        log_path.write_text(out, encoding="utf-8")
        return proc.returncode, False, out
    except subprocess.TimeoutExpired as exc:
        out = ""
        if exc.stdout:
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout)
        out = redact_secrets(out + f"\n[AUTO-DISPATCH TIMEOUT after {timeout_s}s]\n")
        log_path.write_text(out, encoding="utf-8")
        return 124, True, out
    except OSError as exc:
        out = redact_secrets(f"[AUTO-DISPATCH OS ERROR: {exc}]\n")
        log_path.write_text(out, encoding="utf-8")
        return 127, False, out


def _snapshot_journal(j: PaperJournal) -> tuple[int, set[int], dict[int, str]]:
    rows = j.list_decisions(limit=500)
    max_id = max((int(r["id"]) for r in rows), default=0)
    closed_ids = {int(r["id"]) for r in rows if r["status"] == "closed"}
    open_actions = {int(r["id"]): str(r["action"]) for r in rows if r["status"] == "open"}
    return max_id, closed_ids, open_actions


def _append_run_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def execute_dispatch(
    plan: DispatchPlan,
    *,
    config: DispatcherConfig,
    journal: PaperJournal | None = None,
    journal_path: Path | str = DEFAULT_JOURNAL_PATH,
    runner: Callable[..., tuple[int, bool, str]] | None = None,
    now: Callable[[], float] = time.time,
) -> DispatchResult:
    """Execute one planned Hermes session, compute journal diff, persist audit log & dispatcher state."""
    start_ts = float(now())
    ts_iso = iso_time(int(start_ts))
    stamp = datetime.fromtimestamp(int(start_ts), tz=timezone.utc).strftime("%Y%m%d_%H%M%S")

    config.logs_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = config.logs_dir / f"{stamp}_{plan.mode}.prompt.txt"
    log_path = config.logs_dir / f"{stamp}_{plan.mode}.log"
    prompt_path.write_text(plan.prompt, encoding="utf-8")

    own_j = journal is None
    j = journal or PaperJournal(journal_path)
    try:
        prev_max_id, prev_closed_ids, prev_open_actions = _snapshot_journal(j)

        hermes_bin = config.hermes_bin or shutil.which("hermes") or str(Path.home() / ".local" / "bin" / "hermes")
        # Isolate autonomous LLM runs: empty working dir (no .env / repo files) + strict MCP-only toolset allowlist!
        sandbox_cwd = config.logs_dir / "sandbox_cwd"
        sandbox_cwd.mkdir(parents=True, exist_ok=True)
        run_budget_s = max(60, int(config.timeout_s) - 30)
        cmd = [
            hermes_bin,
            "chat",
            "--oneshot",
            "-m",
            config.model,
            "--in",
            str(sandbox_cwd),
            "--query-file",
            str(prompt_path),
            "-s",
            ",".join(config.skills),
            "--max-turns",
            str(config.max_turns),
            "--run-budget",
            str(run_budget_s),
            "-v",
        ]
        if config.toolsets:
            cmd.extend(["-t", ",".join(config.toolsets)])
        run_fn = runner or _default_runner
        t0 = time.monotonic()
        exit_code, timed_out, raw_out = run_fn(cmd, cwd=sandbox_cwd, timeout_s=config.timeout_s, log_path=log_path)
        duration_s = max(0.0, time.monotonic() - t0)

        m_sess = _SESSION_RE.search(raw_out or "")
        session_id = m_sess.group(1) if m_sess else None

        # After-run journal diff + lightweight automatic audit
        all_after = j.list_decisions(limit=500)
        new_decisions = sorted(
            [
                r for r in all_after
                if int(r["id"]) > prev_max_id
                or (
                    r["status"] == "open"
                    and int(r["id"]) in prev_open_actions
                    and str(r["action"]) != prev_open_actions[int(r["id"])]
                )
            ],
            key=lambda x: int(x["id"]),
        )
        closed_decisions = sorted(
            [r for r in all_after if r["status"] == "closed" and int(r["id"]) not in prev_closed_ids],
            key=lambda x: int(x["id"]),
        )
        rep = j.portfolio_report(compact=True, now_ts=int(now()))

        audit_warnings: list[str] = []
        if exit_code == 0 and plan.events and not new_decisions and not closed_decisions:
            audit_warnings.append("Hermes завершился с кодом 0, но не записал ни одного решения/закрытия")
        _AUDIT_RISK_SIGNALS = CRITICAL_SIGNAL_CODES | {
            "paid_cycles", "round_trips", "two_sample_spread", "unproven_trait_asking_wall",
        }
        for nd in new_decisions:
            if nd["status"] == "open":
                sig_tokens = set().union(*(_extract_signal_tokens(str(s)) for s in (nd.get("signals") or []))) if nd.get("signals") else set()
                risky = sorted(sig_tokens & _AUDIT_RISK_SIGNALS)
                if risky:
                    audit_warnings.append(f"#{nd['id']} ({nd.get('collection')}) открыта с warning: {', '.join(risky)}")

        err_msg: str | None = None
        if timed_out:
            err_msg = f"таймаут {config.timeout_s}с"
        elif exit_code != 0:
            err_msg = f"exit_code={exit_code}"

        result = DispatchResult(
            ts=ts_iso,
            mode=plan.mode,
            reason=plan.reason,
            events_count=len(plan.events),
            exit_code=exit_code,
            timed_out=timed_out,
            duration_s=duration_s,
            log_file=log_path.name,
            prompt_file=prompt_path.name,
            session_id=session_id,
            new_decisions=new_decisions,
            closed_decisions=closed_decisions,
            available_cash_gram=rep.get("available_cash_gram"),
            open_count=int((rep.get("counts") or {}).get("open") or 0),
            realized_pnl_gram=rep.get("realized_pnl_gram"),
            audit_warnings=audit_warnings,
            error=err_msg,
        )

        # Persist dispatcher state & JSONL audit log
        end_ts = float(now())
        st = _load_dispatch_state(config.state_path)
        st["run_timestamps"] = [t for t in st["run_timestamps"] if (end_ts - t) < 86400.0] + [end_ts]
        st["last_run_ts"] = end_ts
        if plan.mode == "periodic_hunt":
            st["last_periodic_ts"] = end_ts
        _save_dispatch_state(config.state_path, st)
        _append_run_record(config.runs_log_path, result.to_log_dict())
        return result
    finally:
        if own_j:
            j.close()


def dispatch_if_needed(
    events: list[MonitorEvent],
    *,
    config: DispatcherConfig,
    journal: PaperJournal | None = None,
    journal_path: Path | str = DEFAULT_JOURNAL_PATH,
    runner: Callable[..., tuple[int, bool, str]] | None = None,
    now: Callable[[], float] = time.time,
) -> tuple[DispatchResult | None, str | None]:
    """One-call entrypoint for `watch_shadow.py`: plan + execute when allowed."""
    now_ts = float(now())
    st = _load_dispatch_state(config.state_path)
    plan, skip_reason = plan_dispatch(events, config=config, state=st, now_ts=now_ts)
    if plan is None:
        return None, skip_reason
    res = execute_dispatch(
        plan,
        config=config,
        journal=journal,
        journal_path=journal_path,
        runner=runner,
        now=now,
    )
    return res, None


def format_dispatch_telegram(result: DispatchResult) -> str:
    """Compact HTML Telegram report summarizing one autonomous Hermes run."""
    mode_lbl = _MODE_RU.get(result.mode, result.mode)
    mins = int(result.duration_s // 60)
    secs = int(result.duration_s % 60)
    dur_s = f"{mins}м {secs:02d}с" if mins else f"{secs}с"
    status_badge = "✅ OK" if result.exit_code == 0 and not result.timed_out else f"❌ {result.error or 'ошибка'}"
    head = f"🤖 <b>Авто-Hermes · {_esc(mode_lbl)} ({dur_s} · {_esc(status_badge)})</b>"
    body: list[str] = [f"📌 Повод: {_esc(result.reason)}"]

    if result.new_decisions:
        opens = [d for d in result.new_decisions if d["status"] == "open"]
        skips = [d for d in result.new_decisions if d["status"] == "skipped"]
        body.append(f"📝 Новых записей: <b>{len(result.new_decisions)}</b> (открыто {len(opens)}, скипов {len(skips)})")
        for d in result.new_decisions[:6]:
            tgt = f" → {_short_price(d.get('target_exit_gram'))}" if d.get("target_exit_gram") else ""
            strat = f" · <code>{_esc(d['strategy'])}</code>" if d.get("strategy") else ""
            body.append(
                f"• <b>#{d['id']}</b> {_esc(d['action'])}{strat} · {_esc(d.get('collection') or '—')} · "
                f"{_short_price(d.get('entry_gram'))}{tgt} GRAM"
            )
        if len(result.new_decisions) > 6:
            body.append(f"<i>…и ещё {len(result.new_decisions) - 6} записей (см. /portfolio)</i>")

    if result.closed_decisions:
        body.append(f"🔒 Закрыто позиций: <b>{len(result.closed_decisions)}</b>")
        for d in result.closed_decisions[:5]:
            pnl = d.get("pnl_gram") or "0"
            body.append(
                f"• <b>#{d['id']}</b> {_esc(d.get('collection') or '—')} → {_esc(d.get('outcome') or 'closed')} "
                f"(PnL {_esc(pnl)} GRAM)"
            )

    if not result.new_decisions and not result.closed_decisions:
        body.append("📝 Изменений в журнале сделок нет.")

    for w in result.audit_warnings[:3]:
        body.append(f"⚠️ {_esc(w)}")

    if result.available_cash_gram is not None:
        pnl_s = f" · PnL {_esc(result.realized_pnl_gram)} GRAM" if result.realized_pnl_gram is not None else ""
        body.append(f"💼 Свободно: <b>{_short_price(result.available_cash_gram)} GRAM</b> · открыто {result.open_count}{pnl_s}")
    body.append(f"📄 Лог: <code>{_esc(result.log_file)}</code>")
    return f"{head}\n<blockquote>" + "\n".join(body) + "</blockquote>"


def recent_runs(path: Path | str = DEFAULT_RUNS_LOG_PATH, *, limit: int = 5) -> list[dict]:
    """Read the most recent autonomous Hermes dispatch records from `hermes_runs.jsonl`."""
    p = Path(path)
    if not p.exists():
        return []
    items: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    items.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    return list(reversed(items[-max(1, limit):]))


def format_runs_telegram(runs: list[dict]) -> list[str]:
    """Render `/runs` Telegram command output showing recent autonomous Hermes sessions."""
    if not runs:
        return ["🤖 <b>АВТО-ЗАПУСКИ HERMES</b>\n\nАвтоматических запусков пока не было."]
    lines = [f"🤖 <b>ПОСЛЕДНИЕ АВТО-ЗАПУСКИ HERMES ({len(runs)})</b>"]
    for r in runs:
        when = _fmt_msk(r.get("ts"))
        mode_lbl = _MODE_RU.get(str(r.get("mode") or ""), str(r.get("mode") or "—"))
        ok = r.get("exit_code") == 0 and not r.get("timed_out")
        ico = "✅" if ok else "❌"
        dur = r.get("duration_s")
        dur_s = f"{int(float(dur))}с" if dur is not None else "—"
        new_ids = r.get("new_decision_ids") or []
        cl_ids = r.get("closed_decision_ids") or []
        parts = [
            f"{ico} <b>{_esc(when)}</b> · {_esc(mode_lbl)} ({dur_s})",
            f"📌 {_esc(r.get('reason') or '—')}",
            f"📝 Новых: {len(new_ids)}" + (f" ({', '.join(f'#{i}' for i in new_ids[:5])})" if new_ids else "")
            + f" · Закрыто: {len(cl_ids)}" + (f" ({', '.join(f'#{i}' for i in cl_ids[:3])})" if cl_ids else ""),
        ]
        if r.get("audit_warnings"):
            parts.append(f"⚠️ {_esc(str(r['audit_warnings'][0]))}")
        if r.get("log_file"):
            parts.append(f"📄 <code>{_esc(str(r['log_file']))}</code>")
        lines.append("<blockquote>" + "\n".join(parts) + "</blockquote>")
    return ["\n".join(lines)]
