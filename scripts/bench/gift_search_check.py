"""Live check of gift search (spec 05, § 5): requests, time, and an independent comparison.

    python -I scripts/bench/gift_search_check.py "Durov's Cap" [--backdrop чёрный] [--model …] [--order …]

Counts Toncenter requests and seconds (first call and again from the cache), then checks
every shown gift: traits and owner against TonAPI /v2/nfts/{address}; the sale price
against the contract's own get-method; prints mismatches.
"""

from __future__ import annotations

import argparse
import json
import time

import httpx
from dotenv import load_dotenv

from mena_agent.ton.toncenter import ToncenterClient
from mena_agent.tools.gifts import get_gift_search


class Counting(ToncenterClient):
    def __init__(self):
        super().__init__()
        self.n = 0

    def _request(self, method, path, **kw):
        self.n += 1
        return super()._request(method, path, **kw)


def tonapi(address: str) -> dict:
    time.sleep(1.1)  # TonAPI without a key: ~1 request per second
    r = httpx.get(f"https://tonapi.io/v2/nfts/{address}", timeout=30)
    return r.json() if r.status_code == 200 else {}


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("collection")
    ap.add_argument("--model"), ap.add_argument("--backdrop"), ap.add_argument("--symbol")
    ap.add_argument("--order", default="cheapest")
    a = ap.parse_args()
    client = Counting()
    for attempt in ("первый вызов", "повтор (кэш)"):
        client.n, t = 0, time.time()
        r = get_gift_search([a.collection], model=a.model, backdrop=a.backdrop, symbol=a.symbol, order=a.order,
                            client=client)
        print(f"{attempt}: {client.n} запросов, {time.time() - t:.1f} с; подходит {r.get('total')}, "
              f"показано {len(r.get('shown') or [])}; ошибки {r.get('errors')}; no_match {r.get('no_match')}")
    bad = 0
    for row in r.get("shown") or []:
        other = tonapi(row["address"])
        attrs = {x.get("trait_type"): x.get("value") for x in (other.get("metadata") or {}).get("attributes") or []}
        ours = {k: (row["untrusted"][k] or {}).get("text") for k in ("model", "backdrop", "symbol")}
        theirs = {"model": attrs.get("Model"), "backdrop": attrs.get("Backdrop"), "symbol": attrs.get("Symbol")}
        sale = other.get("sale") or {}
        seller = ((sale.get("owner") or {}).get("address") or "").lower()
        holder = ((other.get("owner") or {}).get("address") or "").lower()
        owner_ok = row["owner"] in (seller, holder)
        price = (sale.get("price") or {})
        their_price = int(price.get("value") or 0) / 1e9 if (price.get("token_name") or price.get("currency_type")) else None
        our_price = float(row["sale"]["gram"]) if (row.get("sale") or {}).get("gram") else None
        ok = ours == theirs and owner_ok and (our_price is None or their_price is None or abs(our_price - their_price) < 1e-9)
        bad += not ok
        print(("OK  " if ok else "BAD ") + json.dumps({"nft": row["address"][:12], "ours": ours, "tonapi": theirs,
                                                       "owner_ok": owner_ok, "sale": our_price, "tonapi_sale": their_price,
                                                       "paid": (row.get("purchase") or {}).get("gram")}, ensure_ascii=False))
    print(f"расхождений: {bad} из {len(r.get('shown') or [])}; признаки на {r.get('traits_as_of')}")


if __name__ == "__main__":
    main()
