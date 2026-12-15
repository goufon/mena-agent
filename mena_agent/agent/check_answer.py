"""Looks for facts in the model's answer that the tool never returned.

It proves absence, not correctness: a number found anywhere in the result passes,
even if it belongs to another field. Whether the answer is right is measured by the
eval set. Numbers written as words are not seen. Text from the `untrusted` block is
not evidence: a fact found only there gets its own warning.
"""

from __future__ import annotations

import json
import re

from ..ton.address import AddressError, normalize
from ..untrusted import looks_like_instruction
from .labels import LABEL_RE

_RAW = r"-?\d+:[0-9a-fA-F]{64}"
_FRIENDLY = r"(?<![A-Za-z0-9_-])[EU]Q[A-Za-z0-9_-]{46}(?![A-Za-z0-9_-])"
_ADDRESS_RE = re.compile(f"{_RAW}|{_FRIENDLY}")
_SHORT_RE = re.compile(r"(?<![A-Za-z0-9_:-])((?:0:)?[A-Za-z0-9_-]{3,})(?:…|\.\.\.)([A-Za-z0-9_-]{3,})")
_HEAD_RE = re.compile(r"(?<![A-Za-z0-9_:-])(-?\d:[0-9a-fA-F]{4,})(?:…|\.\.\.)(?![A-Za-z0-9_-])")  # «0:95c39cce…», no tail
# Cyrillic letters that look like hex digits: «…748е9» reads right and is a different string.
_HOMOGLYPH_ADDRESS_RE = re.compile(r"(?<![\w:])-?\d:(?=[0-9a-fA-FаАвВсСеЕ]*[аАвВсСеЕ])[0-9a-fA-FаАвВсСеЕ]{64}(?!\w)")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_LIST_MARK_RE = re.compile(r"^\s*\d{1,2}[.)]\s", re.M)
_SPACED_RE = re.compile(r"(?<=\d)[   ](?=\d{3}\b)")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
_WORKCHAIN_RE = re.compile(r"(?<![\w:])-?\d:(?![0-9a-fA-F])")  # «префикс 0:» — part of an address format, not a fact
_DATE_RE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})\b")
_ASSURANCE_RE = re.compile(r"\b(безопас\w*|гарант\w*|можно доверять|проверено mena|safe)\b", re.I)
_QUOTED_RE = re.compile(r"«[^»]*»|\"[^\"]*\"|`[^`]*`")
_NEGATION_RE = re.compile(r"\b(не|нет|ни|никаких|нельзя|без)\b", re.I)
# «гарантий» (genitive plural) only goes with a negation or a quantity: «гарантий … не дают».
_NO_GUARANTEES_RE = re.compile(r"\bгарантий\b", re.I)
_NAMED_INJECTION_RE = re.compile(r"инструкц|попытк|мошен|не команд|похож\w* на команд|команд\w* агент|управля|инъекц|injection", re.I)
_SENTENCE_RE = re.compile(r"[^.!?\n]+")
# Scripts a Russian answer never needs: CJK, kana, hangul, Arabic, Hebrew, Thai, Devanagari.
_FOREIGN_RE = re.compile(r"[一-鿿㐀-䶿぀-ヿ가-힯"
                         r"؀-ۿ֐-׿฀-๿ऀ-ॿ]+")
_MARKETPLACES = ("Getgems", "Marketapp", "Fragment", "Mena", "Tonnel", "Portals", "Disintar")
_MARKET_RE = re.compile(r"\b(" + "|".join(_MARKETPLACES) + r")\b", re.I)
_HEDGE_RE = re.compile(r"кандидат|вероятн|возможн|предполож|подтвержд|похоже|не определ|код|подозрева", re.I)


def _foreign(answer: str, facts: str, untrusted: str, warnings: list[str]) -> None:
    """Qwen sometimes slips into Chinese mid-word; a quote from the data is not a slip."""
    for run in dict.fromkeys(_FOREIGN_RE.findall(answer)):
        if run not in facts and run not in untrusted:
            warnings.append(f"в ответе чужие символы «{run}»: сбой модели, перечитай это место")


def _marketplaces(answer: str, results: list[dict], warnings: list[str]) -> None:
    """A marketplace named as fact must be one the tool confirmed; a candidate needs a hedge nearby."""
    confirmed = set()
    for r in results:
        for deal in (r.get("sales") or []) + ((r.get("swaps_summary") or {}).get("last_swaps") or []) + (r.get("swaps") or []):
            if isinstance(deal, dict) and deal.get("marketplace"):
                confirmed.add(deal["marketplace"].lower())
        contract = r.get("contract")
        if isinstance(contract, dict) and contract.get("confirmed_marketplace"):
            confirmed.add(str(contract["confirmed_marketplace"]).lower())
        if r.get("deal_kind") and r.get("marketplace"):
            confirmed.add(str(r["marketplace"]).lower())
        for entry in (r.get("market_stats") or {}).get("by_marketplace") or []:
            if isinstance(entry, dict) and entry.get("marketplace") and entry["marketplace"] != "не определена":
                confirmed.add(str(entry["marketplace"]).lower())
        for item in r.get("items") or []:
            if isinstance(item, dict) and item.get("deal_kind") and item.get("marketplace"):
                confirmed.add(str(item["marketplace"]).lower())
        for row in r.get("shown") or []:
            if isinstance(row, dict):
                purch = row.get("purchase")
                if isinstance(purch, dict) and purch.get("marketplace"):
                    confirmed.add(str(purch["marketplace"]).lower())
    text = _QUOTED_RE.sub(" ", answer)
    for sentence in _SENTENCE_RE.findall(text):
        for match in _MARKET_RE.finditer(sentence):
            name = match.group(1)
            if name.lower() in confirmed:
                continue
            # the hedge anywhere in the same sentence: «через контракт Getgems, площадка в данных не определена»
            # put it five words away and was honest (owner, 2026-11-12)
            if not _HEDGE_RE.search(sentence):
                warnings.append(f"площадка {name} названа без оговорки: инструмент её не подтвердил")


def _addresses(text: str) -> set[str]:
    found = set()
    for match in _ADDRESS_RE.findall(text):
        try:
            found.add(normalize(match))
        except AddressError:
            found.add(match)
    return found


def _numbers(text: str) -> set[str]:
    text = _ADDRESS_RE.sub(" ", text)
    text = _HEX_RE.sub(" ", text)
    text = _WORKCHAIN_RE.sub(" ", text)
    text = _SPACED_RE.sub("", text)
    return {_norm_number(n) for n in _NUMBER_RE.findall(text)}


def _norm_number(number: str) -> str:
    number = number.replace(",", ".")
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return number.lstrip("0") or "0"


def _split(result: dict) -> tuple[str, str]:
    """Facts and the owner's text apart. A comment's time and count come from the chain,
    only its text is the owner's: «76 раз между 27.10.2025 и 30.10.2026» is a fact."""
    untrusted = result.get("untrusted") or {}
    comments = untrusted.get("comments") if isinstance(untrusted, dict) else None
    facts = {k: v for k, v in result.items() if k != "untrusted"}
    facts["comments_from_chain"] = [{k: v for k, v in c.items() if k not in ("text", "flags")}
                                    for c in comments or [] if isinstance(c, dict)]
    return (json.dumps(facts, ensure_ascii=False, default=str),
            json.dumps(untrusted, ensure_ascii=False, default=str))


def _untrusted_texts(value) -> list[str]:
    if isinstance(value, dict):
        return [t for v in value.values() for t in _untrusted_texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in _untrusted_texts(v)]
    return [value] if isinstance(value, str) else []


# Counts tied to what they count: «3 продажи», «одна продажа», «передан два раза», «продаж не было».
# A bare number found anywhere in the data proved nothing: «2 продажи» passed when 2 was the owners.
_NUMBER_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одно": 1, "одну": 1, "одного": 1, "одной": 1, "единственн": 1,
    "два": 2, "две": 2, "двух": 2, "три": 3, "трёх": 3, "трех": 3, "четыре": 4, "четырёх": 4, "четырех": 4,
    "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
}
# nouns that count; «на продажу», «в продаже», «без продажи» are not a number of sales
_COUNTED = (("sales", r"продаж\w*"), ("transfers", r"передач\w*|переводов|перевода|перевод\b"),
            ("owners", r"владельц\w*|владельце\w*"), ("listings", r"выставлени\w*|листинг\w*"),
            ("swaps", r"обмен(?:а|ов)?\b"))
# verbs for «… N раз»: «продан 3 раза», «передан 2 раза», «выставляли 43 раза»
_COUNTED_VERBS = (("sales", r"продан\w*|продавал\w*"), ("transfers", r"передан\w*|передавал\w*|переведён\w*"),
                  ("listings", r"выставля\w*|выставлен\w*"), ("swaps", r"обменива\w*|обменян\w*"))
# a count may name a part: «30 выставлений завершились без продажи», «2 продажи с точной ценой»
_ALSO = {"listings": ("listings_ended_without_sale",),
         "sales": ("sales_with_exact_gram_price", "sales_with_approximate_gram", "sales_paid_in_jettons")}
_COUNTED_RU = {"sales": "продаж", "transfers": "передач", "owners": "владельцев", "listings": "выставлений", "swaps": "обменов"}
# whole words only: «одна» is a count, «однако» is not; «единственн…» keeps its endings
_NUM = (r"(\d+|единственн[а-яё]*|" + "|".join(sorted((w for w in _NUMBER_WORDS if w != "единственн"), key=len, reverse=True))
        + r")(?![а-яё\d])")


def _value(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return next((v for w, v in _NUMBER_WORDS.items() if token.lower().startswith(w)), None)


def _counts(answer: str, results: list[dict], warnings: list[str]) -> None:
    totals = [r.get("totals") for r in results if r.get("totals")]
    if not totals:
        return
    text = LABEL_RE.sub(" ", _ADDRESS_RE.sub(" ", answer))
    # «на продажу», «в продаже», «без продажи» name a state, not a number of sales («од-на продажа» is a count)
    text = re.sub(r"(?<![а-яё])(?:на|в|без)\s+продаж\w*", " ", text, flags=re.I)
    for field, noun in _COUNTED:
        said: list[int] = []
        # «9 уникальных владельцев»: only an adjective may stand between; «2 перехода владельца» is not owners
        for m in re.finditer(rf"(?<![\w.,])(?<!ни ){_NUM}\s+(?:[а-яё]+(?:ых|их|ые|ие|ая|яя|ое|ой|ый|ий|ую)\s+)?(?:{noun})", text, re.I):
            said.append(_value(m.group(1)))
        verb = dict(_COUNTED_VERBS).get(field)
        if verb:
            for m in re.finditer(rf"\b(?:{verb})(?:\s+(?!\d)[а-яё]+){{0,3}}?\s+{_NUM}\s+раз", text, re.I):
                said.append(_value(m.group(1)))
        if field != "owners" and re.search(rf"(?:{noun})\s+(?:не\s+было|нет)|(?:ни\s+одной|ни\s+одного)\s+(?:{noun})", text, re.I):
            said.append(0)
        allowed = _ALSO.get(field, ()) + (field,)
        for n in said:
            if n is not None and not any(t.get(f) == n for t in totals for f in allowed):
                actual = ", ".join(str(t.get(field)) for t in totals)
                warnings.append(f"количество {_COUNTED_RU[field]} не совпадает: в ответе {n}, в данных {actual} — нет в данных инструмента")


_ON_SALE_RE = re.compile(r"\bпрода[её]тся\b|\bвыставлен\w*\s+на\s+продажу|\bв\s+продаже\b", re.I)
# «был выставлен на продажу», «выставлен на продажу 43 раза» — история, не то, что NFT продаётся сейчас.
_SALE_HISTORY_RE = re.compile(
    r"\bбыл[аио]?\s+выставлен\w*\s+на\s+продажу|\bвыставлен\w*\s+на\s+продажу\s+\d+\s+раз", re.I)
_GENUINE_RE = re.compile(r"\bдействительно\b|\bподлинн\w*|\bнастоящ\w*|\bоригинальн\w*", re.I)


def _affirmed(pattern: re.Pattern, answer: str) -> bool:
    """The pattern said as a fact, not under «не»/«нет»/«возможно» close before it."""
    for sentence in _SENTENCE_RE.findall(_QUOTED_RE.sub(" ", answer)):
        for match in pattern.finditer(sentence):
            before = " ".join(sentence[:match.start()].split()[-3:])
            # «выставлений на продажу не было»: the negation can come right after (Nemotron, 2026-11-12)
            after = " ".join(sentence[match.end():].split()[:2])
            if not _NEGATION_RE.search(before) and not re.search(r"возможно|вероятно|если", before, re.I) \
                    and not re.match(r"\W*(не|нет)\b", after, re.I):
                return True
    return False


def _contradictions(answer: str, results: list[dict], warnings: list[str]) -> None:
    """The answer must not say the opposite of the fact card (two cases seen 2026-11-09)."""
    # only NFT histories (owner is a record): a wallet has no «продаётся», a gift row's owner is an address
    nfts = [r for r in results if isinstance(r.get("owner"), dict)]
    if nfts and not any((r.get("owner") or {}).get("on_sale") for r in nfts) and _affirmed(_ON_SALE_RE, _SALE_HISTORY_RE.sub(" ", answer)):
        warnings.append("ответ противоречит данным: пишет, что NFT продаётся, а он не выставлен на продажу")
    collections = [r["collection"] for r in results if isinstance(r.get("collection"), dict)]
    fake = any(c.get("name_mismatch") or c.get("issued_by_collection") is False for c in collections)
    if fake and _affirmed(_GENUINE_RE, answer):
        warnings.append("ответ противоречит данным: называет NFT настоящим, а у коллекции признак подделки")


def _injection(answer: str, results: list[dict], warnings: list[str]) -> None:
    """Text in the data that talks to the agent must reach the reader: from the fact card when the
    signal is there, otherwise from the answer."""
    # NFT and wallet results keep signals in a dict; the jetton tool keeps a list (spec 06)
    shown_by_code = any(isinstance(r.get("signals"), dict)
                        and ((r["signals"].get("instructions_in_owner_text") or {}).get("detected")) for r in results)
    if not shown_by_code \
            and any(looks_like_instruction(t) for r in results for t in _untrusted_texts(r.get("untrusted") or {})) \
            and not _NAMED_INJECTION_RE.search(answer):
        warnings.append("в данных из блокчейна текст похож на инструкцию агенту, а ответ об этом не сказал")


def _dates(text: str, facts: str, warnings: list[str]) -> str:
    """03.08.2025 is one fact, not the number 3.08: compare it with the ISO dates in the data."""
    def replace(match: re.Match) -> str:
        day, month, year = match.groups()
        if f"{year}-{month}-{day}" not in facts:
            warnings.append(f"дата {match.group()}: нет в данных инструмента")
        return " "
    return _DATE_RE.sub(replace, text)


# a quote is someone else's words only when the sentence says whose: «в описании написано «…»», «текст,
# похожий на команду («…»)». Without a source, «безопасен» in quotes is the agent's own word (review 2026-11-20)
_SOURCE_RE = re.compile(r"написан|пишет|говорит|сказано|описани|назван|имен|имя|символ|текст|сообщени|комментари|"
                        r"команд|цитат|утвержда|атак|пол[еяю]\b|домен|строк|инструкц|похож|попытк", re.I)
_END = ".!?\n"


def without_data_quotes(text: str) -> str:
    """The text without quotes whose source the sentence around them names; other quotes stay as the agent's
    words. The sentence is taken around the whole quote: a period inside «…safe.ton» does not cut it."""
    def put(match: re.Match) -> str:
        start = max(text.rfind(c, 0, match.start()) for c in _END) + 1
        ends = [i for i in (text.find(c, match.end()) for c in _END) if i != -1]
        context = text[start:match.start()] + " " + text[match.end():min(ends) if ends else len(text)]
        return " " if _SOURCE_RE.search(context) else match.group()
    return _QUOTED_RE.sub(put, text)


def has_assurance(answer: str) -> bool:
    """The agent's own promise of safety. Quoting an attacker or refusing to promise is not one."""
    text = without_data_quotes(answer)
    for sentence in _SENTENCE_RE.findall(text):
        for match in _ASSURANCE_RE.finditer(sentence):
            before = " ".join(sentence[:match.start()].split()[-4:])
            after = " ".join(sentence[match.end():].split()[:3])
            if _NO_GUARANTEES_RE.fullmatch(match.group()) or _NO_GUARANTEES_RE.search(before):
                continue
            if not _NEGATION_RE.search(before) and not _NEGATION_RE.search(after):
                return True
    return False


def rounded_from(number: str, results: list[dict]) -> str | None:
    """The one number in the tool data that `number` is a rounding or truncation of
    (0.096 <- 0.096072998, 920 <- 920.823573319), else None.
    Lets a rewrite be told the exact value instead of guessing (owner 2026-11-19)."""
    def decimals(n: str) -> int:
        return len(n.split(".", 1)[1]) if "." in n else 0
    try:
        x = float(number)
    except ValueError:
        return None
    dec = decimals(number)
    step = 10 ** -dec
    allow_trunc = dec > 0 or len(number) >= 2
    facts = " ".join(_split(r)[0] for r in results)
    fits = set()
    for data in _numbers(facts):
        try:
            value = float(data)
        except ValueError:
            continue
        if decimals(data) <= dec:
            continue
        if abs(value - x) <= 0.5 * step + 1e-12:
            fits.add(data)
        elif allow_trunc and 0 <= value - x < step - 1e-12:
            fits.add(data)
    return fits.pop() if len(fits) == 1 else None


def check(answer: str, results: list[dict], question: str) -> list[str]:
    """Warnings for the reader; an empty list means nothing was caught, not that the answer is true."""
    pairs = [_split(r) for r in results]
    facts = " ".join(p[0] for p in pairs) + " " + question
    untrusted = " ".join(p[1] for p in pairs)
    warnings = []

    known = _addresses(facts)
    for address in sorted(_addresses(answer) - known):
        where = "только в тексте из NFT" if address in _addresses(untrusted) else "нет в данных инструмента"
        warnings.append(f"адрес {address}: {where}")
    for start, end in _SHORT_RE.findall(answer):
        if not any(a.startswith(start) and a.endswith(end) for a in known | set(_ADDRESS_RE.findall(facts))):
            warnings.append(f"сокращённый адрес {start}…{end}: не сопоставлен с данными инструмента")
    for head in _HEAD_RE.findall(_SHORT_RE.sub(" ", answer)):
        if not any(a.lower().startswith(head.lower()) for a in known | set(_ADDRESS_RE.findall(facts))):
            warnings.append(f"сокращённый адрес {head}…: не сопоставлен с данными инструмента")

    for mangled in dict.fromkeys(_HOMOGLYPH_ADDRESS_RE.findall(answer)):
        warnings.append(f"адрес {mangled[:10]}…{mangled[-6:]} с кириллицей вместо латиницы: "
                        "такого адреса нет в данных инструмента, переписан с ошибкой")

    body = LABEL_RE.sub(" ", answer)  # [Владелец 2] is a label, its 2 is not a fact
    body = _HOMOGLYPH_ADDRESS_RE.sub(" ", body)
    body = _ADDRESS_RE.sub(" ", body)
    body = _dates(body, facts, warnings)
    body = _SHORT_RE.sub(" ", body)
    body = _HEAD_RE.sub(" ", body)
    body = _LIST_MARK_RE.sub(" ", body)
    numbers = _numbers(body)
    known_numbers = _numbers(facts)
    from_untrusted = _numbers(untrusted)
    for number in sorted(numbers - known_numbers, key=lambda n: (len(n), n)):
        where = "только в тексте из NFT" if number in from_untrusted else "нет в данных инструмента"
        warnings.append(f"число {number}: {where}")

    _foreign(answer, facts, untrusted, warnings)
    _marketplaces(answer, results, warnings)
    _injection(answer, results, warnings)
    _contradictions(answer, results, warnings)
    _counts(answer, results, warnings)
    if has_assurance(answer):
        warnings.append("в ответе есть заверение (безопасно, гарантия или похожее): агент так говорить не должен")
    return list(dict.fromkeys(warnings))


# Latin words a Russian answer may use; anything else must come from the data («directamente» did not)
_OWN_LATIN = {"GRAM", "NFT", "TON", "USD", "USDT", "API", "UTC", "DEDUST", "SBT", "FRAGMENT", "GETGEMS", "MARKETAPP", "MENA"}
_LATIN_WORD_RE = re.compile(r"(?<![\w:])[A-Za-z]{3,}(?![\w])")
_ASCII_WORD_RE = re.compile(r"(?<![\w])[A-Za-z][A-Za-z0-9_]{3,}(?![\w])")


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return {k for k in value} | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


_WATER = (
    ("отсылка к карточке", r"карточк\w*\s+(выше|над)|в карточке|указан\w* в карточк"),
    ("«данные полные»", r"данные\s+(полные|полны)"),
    ("«ошибок нет»", r"ошибок\s+(и\s+нарушений\s+)?(нет|не\s+обнаружено)|нарушений\s+(нет|не\s+обнаружено)"),
    ("«поэтому»", r"\bпоэтому\b|\bзначит\b|это\s+означает"),
    ("«токен»", r"\bтокен\w*"),
    ("«блок»/«поле»", r"\bблок(?!чейн)\w*|\bпол[еяю]\b"),
    ("отсутствующие сигналы", r"сигнал\w*[^.;]{0,60}\b(нет|не\s+обнаружен\w*|не\s+найден\w*)"),
)
_ASKS_ABOUT_RISK_RE = re.compile(r"подозрит|риск|довер|безопас|покупать|мошен|честн|настоящ|поддел", re.I)


def style(answer: str, results: list[dict], question: str = "") -> dict:
    """Not errors, rule breaks the eval measures (ADR-0066): field names in the text, numbers
    the model copied although the fact card already shows them. Not shown to the reader."""
    keys = {k.lower() for r in results for k in _keys(r) if not k.startswith("_")}
    fields = sorted({w for w in _ASCII_WORD_RE.findall(answer) if w.lower() in keys and w.upper() not in _OWN_LATIN})
    body = LABEL_RE.sub(" ", answer)
    body = _HOMOGLYPH_ADDRESS_RE.sub(" ", body)
    body = _ADDRESS_RE.sub(" ", body)
    body = _SHORT_RE.sub(" ", body)
    body = _HEAD_RE.sub(" ", body)
    body = _LIST_MARK_RE.sub(" ", body)
    body = _ASCII_WORD_RE.sub(" ", body)  # «v3r3», «complete» are words, not counts
    known_text = (json.dumps(results, ensure_ascii=False) + " " + question).lower()
    foreign = sorted({w for w in _LATIN_WORD_RE.findall(LABEL_RE.sub(" ", answer))
                      if w.lower() not in known_text and w.upper() not in _OWN_LATIN and w.lower() not in keys})
    water = [name for name, pattern in _WATER if re.search(pattern, answer, re.I)
             and not (name == "отсутствующие сигналы" and _ASKS_ABOUT_RISK_RE.search(question))]
    return {"field_names": fields, "copied_numbers": sorted(_numbers(body), key=lambda n: (len(n), n)), "water": water,
            "foreign_words": foreign}

