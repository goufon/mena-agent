"""Write docs/registry/gift-collections.md: every gift collection of the registry with its
address in the form people see (EQ…) and its size.

    python -I scripts/gift_collections_doc.py COUNTS.json   # {raw address: number of gifts}
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

from mena_agent.registry import load
from mena_agent.ton.address import to_friendly

OUT = Path(__file__).resolve().parent.parent / "docs" / "registry" / "gift-collections.md"


def _n(number: int) -> str:
    return f"{number:,}".replace(",", " ")


def main() -> None:
    counts = json.loads(Path(sys.argv[1]).read_text())
    gifts = sorted(load().gift_collections(), key=lambda c: c.name.casefold())
    total = sum(counts.get(c.address, 0) for c in gifts)
    lines = [
        "# Коллекции подарков Telegram в реестре",
        "",
        f"**Коллекций: {len(gifts)}, подарков: {_n(total)}** (подсчёт {date.today().isoformat()}).",
        "Ждёт утверждения владельцем через PR (как остальной реестр).",
        "",
        "Как найдены: по действиям шлюзов подарков (ADR-0070) и по официальному списку",
        "[fragment.com/gifts](https://fragment.com/gifts) — скрипт `scripts/add_gift_collection.py`.",
        "Как проверена подлинность (владелец 2026-11-17):",
        "",
        f"- коллекцию создал подтверждённый адрес нашего реестра: шлюз подарков Fragment Gift Minter "
        f"`{to_friendly('0:158136239adb15dd59df90c641f9efd312cfeb8664f218f4c3e5fce9d95e6c07')}` или контракт площадки "
        f"Getgems Sales `{to_friendly('0:584ee61b2dff0837116d0fcb5078d93964bcbe9c05fd6a141b1bfca5d6a43e18')}` "
        "(через него создана «Mirage Lamps»);",
        "- метаданные коллекции на `nft.fragment.com/collection/`, не меньше 95 % первых 100 подарков — на `nft.fragment.com/gift/`.",
        "",
        "Имя и код подделать можно: поиск TonAPI по «Heart Lockets» нашёл, кроме настоящей, ещё пять коллекций",
        "с тем же именем. Создателя подделать нельзя.",
        "",
        "**Сверка с Fragment (2026-11-17):** там 123 коллекции и 1 513 064 подарка. Нет у нас одной —",
        "«Intelligence Cups»: в блокчейне не найдена (поиск TonAPI пуст), проверить позже. Шесть коллекций",
        "(Heart Lockets, Ion Gems, Magic Potions, Mighty Arms, Voodoo Dolls, Mirage Lamps) выборка по шлюзам",
        "пропустила — их подарки почти все ещё у минтера, не выведены из Telegram; добавлены по списку Fragment.",
        "В скобках — имя одного подарка: так коллекцию называют пользователи.",
        "",
        "**Коллекции** — имя (подарок): адрес — подарков",
        "",
    ]
    for c in gifts:
        n = counts.get(c.address)
        lines.append(f"- {c.name} ({c.alias}): `{to_friendly(c.address)}` — "
                     + (_n(n) if n is not None else "не посчитано"))
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUT, len(gifts), total)


if __name__ == "__main__":
    main()
