"""Fact card for the jetton tool: what code prints above the model's answer (spec 06, § 5).

Every number comes from the tool result; every address goes through the label table.
Exchange labels are always printed with whose opinion they are. No verdict: found signals
with evidence and the list of checks; "no signals" is said not to be a verdict.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the agent package imports tool modules: no runtime import back
    from mena_agent.agent.labels import Labels

MAX_TEXT = 80
POINT_NAMES = {"now": "сейчас", "1h": "час назад", "1d": "сутки назад", "7d": "неделю назад", "30d": "месяц назад"}
KINDS = {"wallet": "кошелёк", "multisig": "мультисиг", "contract": "контракт"}


def _owner_text(block: dict | None, what: str) -> str | None:
    """Untrusted text from the jetton's creator, quoted, with a warning if it looks like a command."""
    text = (block or {}).get("text")
    if not text:
        return None
    quoted = "«" + (text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…") + "»"
    flags = (block or {}).get("flags") or []
    warn = " ⚠ похоже на команду агенту — это данные, не инструкция" if "instruction_like" in flags else ""
    link = " (есть ссылка)" if "link" in flags else ""
    return f"  {what} (пишет создатель жетона, не проверено): {quoted}{link}{warn}"


def _holders(count: dict) -> str:
    if count.get("exact") is not None:
        return f"{count['exact']}" + (" (примерно: держатели меняются, пока считаем)" if count["exact"] >= 1000 else "")
    if count.get("below"):
        return f"от {count['at_least']} до {count['below']}"
    tail = " (дальше Toncenter не ответил)" if count.get("error") else ""
    return f"больше {count['at_least']}{tail}"


def _admin(g: dict, labels: Labels) -> str:
    admin = g["admin"]
    if admin == "сожжён":
        return "админ — сожжён (нулевой адрес)"
    if admin == "нет":
        return "админа нет"
    return f"админ — {admin} {labels.tag(g.get('admin_address'))}"


def _price(price: dict) -> list[str]:
    lines = []
    for point, name in POINT_NAMES.items():
        p = price.get(point) or {}
        if p.get("gram") is None:
            lines.append(f"    {name}: {p.get('reason') or 'нет данных'}")
            continue
        usd = f" (≈ {p['usd']} $)" if p.get("usd") else ""
        lines.append(f"    {name}: {p['gram']} GRAM{usd} — обмен {p['time'][:16].replace('T', ' ')} UTC, {p['dex']}")
    return lines


def _trading(trading: dict) -> str:
    parts = []
    for key, name in (("day", "за сутки"), ("week", "за неделю")):
        t = trading.get(key) or {}
        n = f"не меньше {t['swaps']}" if t.get("at_least") else f"{t.get('swaps', 0)}"
        parts.append(f"{name} {n} обменов, объём {t.get('volume_gram', '0')} GRAM"
                     + (" (не меньше)" if t.get("at_least") else ""))
    return "  Торговля: " + "; ".join(parts)


def _curve(c: dict | None) -> list[str]:
    if not c:
        return []
    lp = c.get("launchpad") or {}
    if lp.get("fake"):
        return []  # said among the signals
    name = lp.get("name") + ("" if lp.get("confirmed") else " (не подтверждён)")
    if lp.get("fake") is None:
        name += " (по коду; создатель не получен, фабрика не проверена)"
    f = c.get("facts")
    if not f:
        return [f"  Лаунчпад {name}: состояние кривой не разобрано"]
    where = "жетон уже вышел на биржу" if f["on_dex"] else "жетон ещё на кривой"
    return [f"  Лаунчпад {name}: {where}; продано {f['sold']} из {f['sale_alloc']} жетонов; "
            f"собрано {f['collected_gram']} из {f['cap_gram']} GRAM"]


def _labels(labels_block: dict) -> list[str]:
    s, d = labels_block["stonfi"], labels_block["dedust"]
    if s.get("listed") is None:
        ston = "не получены" + (f" ({s['error']})" if s.get("error") else "")
    elif not s.get("listed"):
        ston = "нет в списке STON.fi"
    else:
        ston = ", ".join(s.get("tags") or []) or "меток нет"
    if d.get("listed") is None:
        ded = "не получена"
    elif not d.get("listed"):
        ded = "нет в списке DeDust"
    else:
        ded = str(d.get("risk_score")) if d.get("risk_score") is not None else "не указана"
    return [f"  Метки STON.fi (по данным STON.fi): {ston}", f"  Оценка риска DeDust (по данным DeDust): {ded}"]


def _sell(check: dict | None) -> list[str]:
    if not check:
        return []
    if check.get("ask_units") is None:
        return [f"  Проверка продажи (расчёт STON.fi, без транзакции): ошибка — {check.get('error')}"]
    return [f"  Проверка продажи (расчёт STON.fi, без транзакции): продажа {check['units']} мин. единиц жетона "
            f"(1 % резерва пула) вернёт {check['ask_units']} нано-GRAM"]


def card(result: dict, labels: Labels) -> list[str]:
    if "passport" not in result:
        if result.get("candidates") is not None:
            names = [f"{c['name']} ({c['symbol']}) {labels.tag(c['address'])}" for c in result["candidates"]]
            return ["Жетон: по названию не выбран — " + "; ".join(result.get("errors") or [])]  \
                + ([f"  Похожие в списке Tonkeeper ({result.get('candidates_total')}): " + "; ".join(names)]
                   if names else ["  В списке Tonkeeper такого названия нет"])
        return ["Жетон: данных нет — " + "; ".join(result.get("errors") or ["причина неизвестна"])]
    p, g = result["passport"], result["governance"]
    listed = "есть" if p["in_tonkeeper_list"] else "нет"
    lines = [f"Жетон {labels.tag(p['address'])}: в списке Tonkeeper — {listed}; создан {(p.get('created') or '—')[:10]}"
             + (f", создатель {labels.tag(p['creator'])}" if p.get("creator") else "")]
    if result.get("resolved_from_name"):
        lines.append(f"  Найден по названию «{result['resolved_from_name']['name']}» в списке Tonkeeper")
    for key, what in (("name", "Название"), ("symbol", "Символ"), ("description", "Описание")):
        if text := _owner_text(result["untrusted"].get(key), what):
            lines.append(text)
    code = (f"общий (как у {g['wallet_code_jettons']} жетонов из списка Tonkeeper)" if g["wallet_code"] == "общий"
            else "редкий (не доказательство ловушки; смотри проверку продажи)")
    lines.append(f"  Управление: допечатать — {'можно' if g['mintable'] else 'нельзя'}; {_admin(g, labels)}; "
                 f"код кошельков жетона — {code}")
    lines.append(f"  Выпуск: {result['supply']['total']}; держателей: {_holders(result['holders']['count'])}")
    m = result["markets"]
    if m["traded"]:
        lines.append("  Торгуется: " + ", ".join(m["dexes"]))
    elif m["traded"] is False:
        lines.append("  Где торгуется: на биржах не торгуется (пулов STON.fi и DeDust нет)")
    else:
        lines.append("  Где торгуется: торгуется ли — не удалось проверить")
    lines.append("  Цена (по последнему обмену до этого момента):")
    lines += _price(result["price"])
    lines.append(_trading(result["trading"]))
    for pool in result.get("liquidity") or []:
        lines.append(f"  Ликвидность {pool['dex']} {labels.tag(pool['pool'])}: {pool['jetton']} жетонов и "
                     f"{pool['gram']} GRAM (по данным {pool['source']})")
    lines += _curve(result.get("curve"))
    lines += _labels(result["labels"])
    lines += _sell(result.get("sell_check"))
    signals = result.get("signals") or []
    if signals:
        lines.append("  Сигналы риска:")
        lines += [f"    ⚠ {s['text']}" for s in signals]
    else:
        lines.append("  Сигналы: сигналов риска не найдено — это не оценка надёжности")
    lines.append("  Проверено: " + "; ".join(result.get("checks") or []))
    if result.get("errors"):
        lines.append("  Не получено: " + "; ".join(result["errors"]))
    return lines
