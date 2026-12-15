"""Build mena_agent/registry/jettons.json and jetton_wallet_codes.json (spec 06, § 2.7).

Run: .venv/bin/python -I scripts/build_jetton_registry.py
Network: one download of Tonkeeper's ton-assets list + ~4 batched Toncenter requests.

- jettons.json: address, name, symbol of every jetton in Tonkeeper's open list
  (the same list TonAPI builds its whitelist from). Third-party list: we say
  "в списке Tonkeeper", not "проверен нами".
- jetton_wallet_codes.json: jetton wallet code hashes shared by many listed
  jettons. A hash used by many verified jettons is a common (standard) wallet;
  a rare one is where "can buy, cannot sell" traps hide (spec 06, § 2.1).
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mena_agent.ton.address import AddressError, normalize  # noqa: E402
from mena_agent.ton.toncenter import ToncenterClient  # noqa: E402

SOURCE = "https://raw.githubusercontent.com/tonkeeper/ton-assets/main/jettons.json"
OUT = Path(__file__).resolve().parents[1] / "mena_agent" / "registry"
MIN_SHARE = 5  # a wallet code used by at least this many listed jettons counts as common
BATCH = 100  # 1000 addresses overflow the URL length limit of httpx


def main() -> None:
    today = date.today().isoformat()
    listed = httpx.get(SOURCE, timeout=60).json()
    jettons = []
    for item in listed:
        try:
            address = normalize(item["address"])
        except (AddressError, KeyError):
            continue
        jettons.append({"address": address, "name": item.get("name") or "", "symbol": item.get("symbol") or ""})
    jettons.sort(key=lambda j: j["address"])
    (OUT / "jettons.json").write_text(json.dumps({
        "_about": "Жетоны из открытого списка Tonkeeper (ton-assets). Сторонний список: полнота и обновление "
                  "вне нашего контроля; в карточке — «в списке Tonkeeper». Собран scripts/build_jetton_registry.py.",
        "source": SOURCE, "downloaded": today, "jettons": jettons}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")

    counts: Counter[str] = Counter()
    with ToncenterClient() as client:
        addresses = [j["address"] for j in jettons]
        for start in range(0, len(addresses), BATCH):
            chunk = addresses[start:start + BATCH]
            answer = client.get("/jetton/masters", [("address", a) for a in chunk] + [("limit", BATCH)])
            counts.update(m["jetton_wallet_code_hash"] for m in answer.get("jetton_masters") or []
                          if m.get("jetton_wallet_code_hash"))
    codes = [{"code_hash": h, "jettons": n} for h, n in counts.most_common() if n >= MIN_SHARE]
    (OUT / "jetton_wallet_codes.json").write_text(json.dumps({
        "_about": f"Коды кошельков жетона, которые используют не меньше {MIN_SHARE} жетонов из списка Tonkeeper: "
                  "общий (стандартный) код. Редкий код — не доказательство ловушки, а повод проверить продажу.",
        "source": SOURCE + " + Toncenter /jetton/masters", "built": today, "listed_jettons": len(jettons),
        "codes": codes}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"jettons {len(jettons)}; wallet codes >= {MIN_SHARE}: {len(codes)}; top: {codes[:5]}")


if __name__ == "__main__":
    main()
