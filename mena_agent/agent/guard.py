"""Checks a tool call before it runs. The arguments were written by the model,
so they are treated like input from a web form.

Every address must appear word for word in the user's question: a checksum catches
typos, but not a valid address the model made up or took from NFT or wallet text.
"""

from __future__ import annotations

import json
import re

from ..ton.address import AddressError, normalize
from .tools import DEAL_KINDS, DRIVERS, FORMATS, MARKETPLACES, MAX_COLLECTIONS, MAX_NAME, MAX_WALLETS, ORDERS, PATTERNS, SCOPES, TOOLS


_ADDRESS_RE = re.compile(r"(?<![A-Za-z0-9_-])[EU]Q[A-Za-z0-9_-]{46}(?![A-Za-z0-9_-])|-?\d+:[0-9a-fA-F]{64}")


def _address(value, question: str, *, require_in_question: bool = True) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, "нет адреса"
    val = value.strip()
    if require_in_question and val not in question:
        return None, "этого адреса нет в вопросе пользователя; используй адрес из вопроса дословно"
    if not require_in_question:
        try:
            normalize(val)
        except AddressError:
            return None, "неверный адрес TON"
    return val, None


def check_call(
    name: str, raw_arguments: str, question: str, *, require_in_question: bool = True
) -> tuple[dict | None, str | None]:
    """Return (arguments, None) if the call may run, else (None, reason for the model)."""
    tool = TOOLS.get(name)
    if tool is None:
        return None, f"нет такого инструмента: {name[:50]}"
    try:
        arguments = json.loads(raw_arguments)
    except (TypeError, ValueError):
        return None, "аргументы не являются JSON"
    if not isinstance(arguments, dict) or set(arguments) - set(tool.fields):
        return None, "лишние или неверные аргументы"
    checked = {}
    for field, kind in tool.fields.items():
        value = arguments.get(field)
        if kind == "address":
            checked[field], reason = _address(value, question, require_in_question=require_in_question)
            if reason:
                return None, reason
        elif kind == "addresses":
            if isinstance(value, str):  # one address given as a string: same meaning, accept it
                value = [value]
            if not isinstance(value, list) or not value:
                return None, "нет адресов"
            if len(value) > MAX_WALLETS:
                return None, (f"не больше {MAX_WALLETS} адресов за вызов: проверь первые {MAX_WALLETS}, "
                              "остальные попроси прислать отдельным вопросом")
            found = []
            for item in value:
                address, reason = _address(item, question, require_in_question=require_in_question)
                if reason:
                    return None, reason
                found.append(address)
            checked[field] = list(dict.fromkeys(found))
        elif kind == "names":
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or not value:
                return None, "не названа коллекция: попроси пользователя назвать коллекцию подарка"
            if len(value) > MAX_COLLECTIONS or not all(isinstance(v, str) and 0 < len(v.strip()) <= 60 for v in value):
                return None, f"от 1 до {MAX_COLLECTIONS} названий коллекций, каждое до 60 символов"
            checked[field] = [v.strip() for v in value]
        elif kind == "text":
            if value is not None and (not isinstance(value, str) or len(value) > 40):
                return None, f"{field}: строка до 40 символов или null"
            checked[field] = (value.strip() or None) if isinstance(value, str) else None
        elif kind == "order":
            checked[field] = value or "cheapest"
            if checked[field] not in ORDERS:
                return None, f"order должен быть одним из {ORDERS}"
        elif kind == "page":
            checked[field] = 1 if value is None else value
            if not isinstance(checked[field], int) or isinstance(checked[field], bool) or not 1 <= checked[field] <= 50:
                return None, "page — целое от 1 до 50"
        elif kind == "price":
            if value is None:
                checked[field] = None
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                checked[field] = value
            else:
                return None, f"{field} — неотрицательное число в GRAM или null"
        elif kind == "pattern":
            if value is None:
                checked[field] = None
            elif isinstance(value, str) and value in PATTERNS:
                checked[field] = value
            else:
                return None, f"pattern должен быть одним из {PATTERNS} или null"
        elif kind == "days":
            if value is None:
                checked[field] = None
            elif isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 365:
                checked[field] = value
            else:
                return None, f"{field} — целое число дней от 1 до 365 или null"
        elif kind == "market_scope":
            checked[field] = value or "listings"
            if checked[field] not in SCOPES:
                return None, f"scope должен быть одним из {SCOPES}"
        elif kind == "market_collection":
            if value is None:
                checked[field] = None
            elif isinstance(value, str) and 0 < len(value.strip()) <= 70:
                val = value.strip()
                if require_in_question and _ADDRESS_RE.fullmatch(val) and val not in question:
                    return None, "этого адреса коллекции нет в вопросе пользователя; используй адрес дословно"
                checked[field] = val
            else:
                return None, "collection — название или адрес коллекции до 70 символов, или null"
        elif kind == "marketplace":
            if value is None:
                checked[field] = None
            elif isinstance(value, str) and value.lower() in MARKETPLACES:
                checked[field] = value.lower()
            else:
                return None, f"marketplace должен быть одним из {MARKETPLACES} или null"
        elif kind == "deal_kind":
            checked[field] = value or "all"
            if checked[field] not in DEAL_KINDS:
                return None, f"deal_kind должен быть одним из {DEAL_KINDS}"
        elif kind == "market_driver":
            checked[field] = value or "auto"
            if checked[field] not in DRIVERS:
                return None, f"driver должен быть одним из {DRIVERS}"
        elif kind == "auction_hours":
            if value is None:
                checked[field] = None
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and 1 <= float(value) <= 8760:
                checked[field] = float(value)
            else:
                return None, "max_auction_hours — число часов от 1 до 8760 или null"
        elif kind == "min_count":
            checked[field] = 1 if value is None else value
            if not isinstance(checked[field], int) or isinstance(checked[field], bool) or not 1 <= checked[field] <= 100:
                return None, "min_nfts_in_collection — целое от 1 до 100"
        elif kind == "market_limit":
            checked[field] = 10 if value is None else value
            if not isinstance(checked[field], int) or isinstance(checked[field], bool) or not 1 <= checked[field] <= 20:
                return None, "limit — целое от 1 до 20"
        elif kind == "jetton_address":
            checked[field] = None
            if value is not None:
                checked[field], reason = _address(value, question, require_in_question=require_in_question)
                if reason:
                    return None, reason
                try:
                    normalize(checked[field])
                except AddressError:
                    return None, "address — это адрес мастера жетона; название передай в name, а address — null"
        elif kind == "jetton_name":
            checked[field] = None
            if value is not None:
                if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_NAME:
                    return None, f"название жетона — строка до {MAX_NAME} символов"
                if require_in_question and value.strip().casefold() not in question.casefold():
                    return None, "этого названия нет в вопросе пользователя; используй название из вопроса дословно"
                if require_in_question and _ADDRESS_RE.search(question):  # the user's address decides, not a name (review 2026-11-20)
                    return None, "в вопросе есть адрес: передай его в address, name — null"
                checked[field] = value.strip()
        elif kind == "format":
            checked[field] = value or "concise"
            if checked[field] not in FORMATS:
                return None, f"response_format должен быть одним из {FORMATS}"
    kinds = set(tool.fields.values())
    if "jetton_address" in kinds and (checked.get("address") is None) == (checked.get("name") is None):
        return None, "укажи одно из двух: address (адрес мастера) или name (название), второе — null"
    if name == "ton_market_search":
        scope = checked["scope"]
        if scope in ("listings", "holders") and not checked.get("collection"):
            return None, f"для scope={scope!r} обязательно укажи collection (название коллекции из реестра или адрес)"
        if scope != "holders" and (
            checked.get("owner_active_days") is not None
            or checked.get("min_balance_gram") is not None
            or checked.get("min_nfts_in_collection") not in (None, 1)
        ):
            return None, (
                "параметры owner_active_days, min_balance_gram и min_nfts_in_collection применимы "
                f"только для scope='holders', не для scope={scope!r}"
            )
        if scope == "holders" and (
            checked.get("min_price_gram") is not None
            or checked.get("max_price_gram") is not None
            or checked.get("marketplace") is not None
            or checked.get("deal_kind") not in (None, "all")
        ):
            return None, "параметры min_price_gram, max_price_gram, marketplace и deal_kind не применимы для scope='holders'"
        if scope != "underpriced" and checked.get("max_auction_hours") is not None:
            return None, f"параметр max_auction_hours применим только для scope='underpriced', не для scope={scope!r}"
        if scope != "underpriced" and checked.get("driver") != "auto":
            return None, f"параметр driver применим только для scope='underpriced', не для scope={scope!r}"
        if scope == "underpriced" and checked.get("deal_kind") == "swap":
            return None, "параметр deal_kind='swap' не применим для scope='underpriced' (используй 'sale', 'auction' или 'all')"
        if scope == "underpriced" and checked.get("marketplace") is not None:
            return None, "параметр marketplace не применим для scope='underpriced' (используй scope='listings' или 'deals')"
        if scope == "instant_sell" and checked.get("marketplace") not in (None, "getgems", "marketapp"):
            return None, "для scope='instant_sell' параметр marketplace может быть только 'getgems' или 'marketapp' (или опущен для полного стакана)"
    return checked, None
