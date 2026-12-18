"""Fact card for the wallet tool: what code prints above the model's answer (as in spec 03).

Every number and every role comes from the tool result; every address goes through
the label table. A known service that funded the wallet is a fact, not a risk signal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the agent package imports tool modules: no runtime import back
    from mena_agent.agent.labels import Labels

KINDS = {"ton_transfer": "GRAM", "nft_transfer": "NFT", "jetton_transfer": "жетоны", "jetton_swap": "обмен жетонов",
         "contract_deploy": "развёртывание контрактов", "call_contract": "вызов контрактов",
         "renew_dns": "продление домена", "change_dns": "смена записи домена", "nft_mint": "выпуск NFT",
         "jetton_burn": "сжигание жетонов", "jetton_mint": "выпуск жетонов", "stake_deposit": "стейкинг",
         "stake_withdrawal": "вывод из стейкинга", "auction_bid": "ставка на аукционе"}


def _date(iso: str | None) -> str:
    return (iso or "—")[:10]


def _times(n: int) -> str:
    return "раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "раз"


def card(result: dict, labels: Labels) -> list[str]:
    if not result.get("state"):
        return ["Кошелёк: данных нет — " + "; ".join(result.get("errors") or ["причина неизвестна"])]
    state = "данные полные" if result.get("complete") else "ДАННЫЕ НЕПОЛНЫЕ"
    lines = [f"Кошелёк {labels.tag(result['address'])} — {state}, на {result.get('as_of') or '—'}"]
    s = result["state"]
    lines.append(f"  Тип: {s.get('type') or 'не определён'}, {s.get('status')} · баланс {s.get('balance_gram')} GRAM"
                 f" · исходящих операций: {s.get('seqno') if s.get('seqno') is not None else 'нет данных'}")
    a = result.get("age") or {}
    days = f" ({a['days']} дн)" if a.get("days") is not None else ""
    lines.append(f"  Первая активность: {_date(a.get('first_activity'))}{days} · последняя: {_date(a.get('last_activity'))}")

    f = result.get("funder")
    if f:
        lines.append(f"  Пополнил первым: {labels.tag(f['address'])} — {f['role']}, {f['gram']} GRAM, {_date(f['time'])}")
        if f.get("intermediary"):
            lines.append("    это сервис: с него пополняют многих, связью между людьми это не считается")
        profile = f.get("profile")
        if profile:  # detailed: {meaning, …}; concise (what the agent gets): the meaning itself
            lines.append(f"    {profile['meaning'] if isinstance(profile, dict) else profile}")
    else:
        lines.append("  Пополнил первым: не найден среди первых транзакций")
    skipped = result.get("funder_skipped") or []
    if skipped:
        def short_why(why: str) -> str:
            return ("спам" if "спам" in why else "запрос владельца через сервис" if "подписанный запрос" in why
                    else "не кошелёк и не известный сервис")
        counts: dict[str, int] = {}
        # detailed: a list of {why, …}; concise (what the agent gets): already {why: count}
        pairs = skipped.items() if isinstance(skipped, dict) else ((x["why"], 1) for x in skipped)
        for why, n in pairs:
            counts[short_why(why)] = counts.get(short_why(why), 0) + n
        lines.append("    пропущено раньше: " + ", ".join(f"{k} {n}" for k, n in counts.items()))

    h = result.get("holdings") or {}
    lines.append(f"  Держит: жетонов с балансом {h.get('jettons_with_balance', 'нет данных')}, NFT {h.get('nfts', 'нет данных')}")
    act = result.get("activity") or {}
    if act.get("actions_seen"):
        kinds = ", ".join(f"{KINDS.get(k, k)} {n}" for k, n in (act.get("by_type") or {}).items())
        lines.append(f"  Последние {act['actions_seen']} действий ({_date(act.get('from'))} — {_date(act.get('to'))}): {kinds}")
    domain = ((result.get("untrusted") or {}).get("domain") or {}).get("text")
    if domain:
        lines.append(f"  Домен (пишет владелец адреса): «{domain}»")

    found = []
    sig = result.get("signals") or {}
    if sig.get("new_wallet"):
        found.append("новый кошелёк: первая активность меньше 30 дней назад")
    for group in result.get("lookalikes") or []:
        who = ", ".join(labels.tag(x) for x in group["addresses"])
        found.append(f"адреса-двойники: {who} — {group['same']}; сверяй адрес целиком")
    instr = sig.get("instructions_in_owner_text") or {}
    if instr.get("detected"):
        found.append("текст владельца похож на команду агенту: " + ", ".join(instr.get("where") or []))
    lines.append("  Сигналы риска:" if found else "  Сигналы риска: не найдены")
    lines += [f"    - {x}" for x in found]
    return lines


def links_card(links: list[dict], labels: Labels) -> list[str]:
    if not links:
        return ["Связи между кошельками: в просмотренных данных не найдены (это не значит, что их нет)"]
    lines = ["Связи между кошельками (в просмотренных данных):"]
    for x in links:
        arrow = "↔" if x["kind"] == "обмен" else "→"  # a swap has no direction
        where = f", площадка: {', '.join(x['marketplaces'])}" if x.get("marketplaces") else ""
        nfts = f", NFT: {x['nfts']}" if "nfts" in x else ""
        kind = x["kind"]
        if x.get("paid_with"):  # a jetton by its master address through the labels: its symbol is the issuer's text
            kind = "NFT за " + " и ".join("GRAM" if c == "GRAM" else f"жетон {labels.tag(c)}" for c in x["paid_with"])
        lines.append(f"  {labels.tag(x['from'])} {arrow} {labels.tag(x['to'])}: {kind} {x['times']} {_times(x['times'])}"
                     f"{where}{nfts}, последний {_date(x.get('last'))}")
    return lines


def _paid(payment: list[dict], labels: Labels) -> str:
    """A jetton by its master address through the labels: its symbol is the issuer's text."""
    parts = [("до " if not p.get("exact") else "") + f"{p.get('value')} "
             + ("GRAM" if p.get("currency") == "GRAM" else f"жетон {labels.tag(p.get('currency'))}")
             for p in payment if p.get("exact")] or ["цена не видна"]
    return " + ".join(parts)


def round_trips_card(result: dict, labels: Labels) -> list[str]:
    """Paid deals that came back (spec 04, § 6 Б): circles between the offer's wallets, buy-backs, both ways."""
    lines = []
    for cycle in result.get("paid_cycles") or []:
        lines.append("Сделки с оплатой по кругу между кошельками оффера: "
                     + " → ".join(labels.tag(a) for a in cycle + cycle[:1]))
    for wallet, r in (result.get("round_trips") or {}).items():
        for b in r["bought_back"]:
            how = "у того же кошелька" if b["from_the_same_wallet"] else f"у {labels.tag(b['bought']['from'])}"
            lines.append(f"{labels.tag(wallet)} продал NFT {labels.tag(b['nft'])} {_date(b['sold']['time'])} за "
                         f"{_paid(b['sold']['payment'], labels)} и выкупил {how} {_date(b['bought']['time'])} за "
                         f"{_paid(b['bought']['payment'], labels)}")
        for x in r["both_ways"]:
            lines.append(f"{labels.tag(wallet)} и {labels.tag(x['counterparty'])}: продавал {x['sold_to']}, "
                         f"покупал {x['bought_from']} (сделки с оплатой)")
    if lines:
        lines.append("Сигнал, не вердикт: так бывает у своих кошельков и при перепродаже — и при накрутке цены.")
    return lines


def profile_card(p: dict, labels: Labels) -> list[str]:
    """Trader profile (spec 04, § 6 Ж): numbers from tools.wallet.profile, collections through the labels."""
    w = p.get("window") or {}
    n = p["deals"]
    lines = [f"Сделки с NFT {labels.tag(p['wallet'])} с {_date(w.get('from'))} (последние {w.get('actions')} действий):"
             f" купил {n['bought']}, продал {n['sold']}, обменов {n['swaps']}"]
    if p.get("likely_service_wallet"):
        lines.append(
            "  ⚠ Похоже на сервисный/кастодиальный кошелёк или бота "
            "(высокая частота действий и 0 сделок на маркетплейсах) — не подходит для P2P-предложений"
        )
    if p["collections"]:
        parts = [f"{labels.tag(c['collection'])}" + "".join(
            f" {word} {c[k]}" for k, word in (("bought", "куп."), ("sold", "прод."), ("swapped", "обм.")) if c.get(k))
            for c in p["collections"][:3]]
        more = p["collections_total"] - min(3, len(p["collections"]))
        lines.append("  Коллекции: " + "; ".join(parts) + (f"; ещё {more}" if more > 0 else ""))
    if p["marketplaces"]:
        lines.append("  Площадки: " + ", ".join(f"{m} {k}" for m, k in p["marketplaces"].items()))
    for key, word in (("buy_prices_gram", "Покупал"), ("sell_prices_gram", "Продавал")):
        x = p.get(key)
        if x:
            lines.append(f"  {word} за GRAM: {x['count']} раз, обычно {x['median']} (от {x['min']} до {x['max']}),"
                         f" всего {x['total']}")
    r = p["realized"]
    if r["closed"]:
        sign = "заработал" if not r["profit_gram"].startswith("-") else "потерял"
        lines.append(f"  Купил и продал в окне: {r['closed']} NFT, {sign} {r['profit_gram'].lstrip('-')} GRAM"
                     f" (в плюс {r['won']}, в минус {r['lost']}), обычно держал {round(r['median_hours_held'] / 24)} дн.")
        if r["fees_unknown"]:
            lines.append(f"  У {r['fees_unknown']} из них не видно, сколько получил на руки: посчитано по цене,"
                         " настоящая прибыль меньше")
    else:
        lines.append("  Купил и продал в окне: таких NFT нет — прибыль не посчитать")
    groups = r.get("sold_without_purchase")
    if groups is None and r["sold_but_bought_before_window"]:  # a profile made before 2026-11-15
        groups = [{"meaning": "получены до окна", "sold": r["sold_but_bought_before_window"], "got_gram": None}]
    for x in groups or []:
        got = ""
        amount = x.get("got_gram") or x.get("got_gram_at_most")
        if amount is not None:
            part = f" (за GRAM — {x['for_gram']})" if x.get("for_gram", x["sold"]) < x["sold"] else ""
            got = f" — получил{part} {'' if 'got_gram' in x else 'до '}{amount} GRAM"
        lines.append(f"  Продал {x['sold']} NFT без покупки в окне, откуда: {x['meaning']}{got}; прибыль неизвестна")
    return lines
