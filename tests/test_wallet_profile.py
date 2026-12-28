"""Trader profile (spec 04, § 6 Ж) on a recorded active trader (2026-11-13, last 500 actions).

The fixture is the wallet's deals (tools.wallet.deals), checked the same day against the
NFT history of every NFT in the window: 168 of 168 deals equal. Two trades checked by hand
against TonAPI (a second source): prices and what the seller got on hand.
"""

import json
from fractions import Fraction
from pathlib import Path

from mena_agent.tools.wallet import deals as wd
from mena_agent.agent.labels import Labels
from mena_agent.tools.wallet.card import profile_card
from mena_agent.tools.wallet.profile import profile

FIX = Path(__file__).parent / "fixtures" / "wallet"
TRADER = "0:05600397a5606491fc8c46c90734639c318d0c2eaa770a60807a26291a2a9ead"


def trader():
    return json.loads((FIX / f"profile_deals_{TRADER.replace(':', '_')}.json").read_text())


def test_realized_profit_counts_what_the_seller_got_on_hand():
    r = profile(trader())["realized"]
    assert (r["closed"], r["won"], r["lost"], r["fees_unknown"]) == (56, 55, 1, 0)
    assert r["profit_gram"] == "23.910227895"  # by deal prices it would be 42.762: fees and royalty ~14 %
    assert r["sold_but_bought_before_window"] == 10 and r["not_in_gram"] == 1
    t = next(x for x in r["trades"] if x["nft"].startswith("0:f249cf6e"))
    # TonAPI: bought for 0.8; sold for 1.75, the sale contract sent the seller 1.564150366
    assert (t["bought"]["gram"], t["sold"]["gram"], t["sold"]["got_gram"]) == ("0.8", "1.75", "1.564150366")


def test_profile_counts_and_prices():
    p = profile(trader())
    assert p["deals"] == {"bought": 101, "sold": 67, "swaps": 0, "owner_changes": 0}
    assert p["collections_total"] == 7 and p["collections"][0]["bought"] == 35
    assert p["marketplaces"]["Getgems"] == 161
    assert p["buy_prices_gram"]["median"] == "2" and p["sell_prices_gram"]["count"] == 66
    assert p["window"]["from"] == "2025-05-24T17:47:58Z"


def test_seller_got_is_matched_by_trace_and_sale_contract():
    # one trace bought two NFTs from two sale contracts (seen 2026-11-13): take only ours
    me, sale, other = "0:me", "0:sale", "0:othersale"
    sales = [{"lt": 1, "seller": me, "buyer": "0:b", "trace_id": "T", "payment": [{"currency": "GRAM"}]}]
    transfers = [{"lt": 1, "from": sale}]
    gram_in = [{"trace_id": "T", "source": sale, "amount": 11043200000},
               {"trace_id": "T", "source": other, "amount": 18560000000},
               {"trace_id": "U", "source": sale, "amount": 5}]
    assert wd._seller_got(sales, transfers, gram_in, me) == {1: {"seller_got_nano": 11043200000}}
    assert wd._seller_got(sales, transfers, [], me) == {}  # not seen: unknown, the profile says so


def test_jetton_payments_are_not_mixed_into_gram_profit():
    from tests.test_wallet_deals import PRIMARY, recorded  # sample NFT-for-LIDO deals
    from mena_agent.registry import load

    p = profile(wd.deals(recorded(PRIMARY)[0], load()))
    assert p["paid_not_in_gram"] == 3 and p["buy_prices_gram"] is None and p["realized"]["closed"] == 0


def test_profile_card():
    class Labels:
        def tag(self, a):
            return f"[{a[:6]}]"

    lines = profile_card(profile(trader()), Labels())
    assert lines[0] == ("Сделки с NFT [0:0560] с 2025-05-24 (последние 500 действий): купил 101, продал 67, обменов 0")
    assert any("заработал 23.910227895 GRAM (в плюс 55, в минус 1)" in x for x in lines)
    # recorded before 2026-11-15: no «arrived» in the deals, so they count as come before the window
    assert any("Продал 10 NFT без покупки в окне, откуда: получены до окна" in x and "прибыль неизвестна" in x
               for x in lines)


ME, GATE, OTHER, SALE, COLL = "0:me", "0:gate", "0:friend", "0:sale", "0:coll"


class _Deals:
    def __init__(self, sales=(), swaps=()):
        self.sales, self.swaps = list(sales), list(swaps)


class _Ctx:
    def __init__(self, kinds, codes=None):
        from mena_agent.chain.toncenter import Account
        self.kinds = kinds
        self.account_states = {a: Account("contract", c) for a, c in (codes or {}).items()}


class _Reg:
    gift_gateways = {GATE: "Fragment Gift Minter"}

    def __init__(self):
        from mena_agent.registry import load
        self.contract_codes = load().contract_codes


def _t(lt, a, b, trace="T"):
    return {"lt": lt, "from": a, "to": b, "trace_id": f"{trace}{lt}"}


def _arrival(transfers, deals=None, kinds=None, codes=None):
    return wd.arrival(transfers, 100, ME, deals if deals is not None else _Deals(), _Ctx(kinds or {OTHER: True}, codes), _Reg(), COLL)


def test_how_a_sold_nft_came_to_the_wallet():
    assert _arrival([_t(1, GATE, ME)]) == {"how": "telegram", "from": GATE}  # withdrawn from Telegram
    assert _arrival([_t(1, None, ME)]) == {"how": "minted"}
    assert _arrival([_t(1, COLL, ME)])["how"] == "minted"  # handed out by its collection
    assert _arrival([_t(1, OTHER, ME)]) == {"how": "from_wallet", "from": OTHER}
    assert _arrival([]) == {"how": "before_window"}
    bought = _Deals(sales=[{"lt": 1, "buyer": ME, "seller": OTHER}])
    assert _arrival([_t(1, OTHER, ME)], bought) == {"how": "bought"}
    swapped = _Deals(swaps=[{"lt": 1, "buyer": ME, "seller": OTHER, "trace_id": "T1"}])
    assert _arrival([_t(1, "0:escrow", ME)], swapped)["how"] == "swap"


def test_taken_off_sale_is_not_how_the_wallet_got_it():
    getgems_sale = "JCIfpXHlQuBVx3vt/b9SfHr0YM/cfzRMRQeHtM+h600="  # NftFixPriceSale v3r3, registry
    # listed before the window, taken off inside it: look further back -> nothing -> before the window
    assert _arrival([_t(5, SALE, ME)], kinds={SALE: False}, codes={SALE: getgems_sale}) == {"how": "before_window"}
    # withdrawn from Telegram, listed, taken off, sold: still from Telegram
    path = [_t(1, GATE, ME), _t(2, ME, "0:x"), _t(3, "0:x", ME)]
    assert _arrival(path, kinds={"0:x": False}) == {"how": "telegram", "from": GATE}


def test_sold_without_purchase_shows_what_was_got_never_profit():
    from mena_agent.tools.wallet.profile import _without_purchase

    gram = lambda v: [{"currency": "GRAM", "exact": True, "minimal_units": str(v)}]  # noqa: E731
    sold = [{"arrived": {"how": "telegram"}, "payment": gram(5_000_000_000), "seller_got_nano": 4_500_000_000},
            {"arrived": {"how": "telegram"}, "payment": gram(3_000_000_000)},
            {"arrived": {"how": "minted"}, "payment": [{"currency": "0:jetton", "exact": True, "minimal_units": "1"}]}]
    g = {x["how"]: x for x in _without_purchase(sold)}
    assert g["telegram"]["sold"] == 2 and g["telegram"]["got_gram_at_most"] == "7.5" and "got_gram" not in g["telegram"]
    assert "got_gram" not in g["minted"] and "got_gram_at_most" not in g["minted"]  # paid in jettons: no GRAM sum

    class Labels:
        def tag(self, a):
            return a

    p = profile({"wallet": ME, "window": {"actions": 3, "from": "2026-11-01T00:00:00Z"},
                 "sales": [{"nft": f"0:n{i}", "seller": ME, "buyer": OTHER, "time": f"2026-11-0{i + 1}T00:00:00Z",
                            "lt": i, **d} for i, d in enumerate(sold)]})
    line = next(x for x in profile_card(p, Labels()) if "из Telegram" in x)
    assert line == ("  Продал 2 NFT без покупки в окне, откуда: вывод из Telegram через шлюз подарков; цена в Telegram "
                    "(звёзды) в блокчейне не видна — получил до 7.5 GRAM; прибыль неизвестна")


def test_concise_profile_keeps_totals_and_a_few_example_trades():
    from mena_agent.tools.wallet.present import concise_profile

    full = {**profile(trader()), "errors": []}
    short = concise_profile(full)
    r, s = full["realized"], short["realized"]
    assert len(r["trades"]) == 56 and s["trades_total"] == 56
    best = sorted(r["trades"], key=lambda t: Fraction(t["profit_gram"]))
    assert s["best_trades"] == best[-3:][::-1] and s["worst_trades"] == best[:3]
    assert "trades" not in s
    assert {k: v for k, v in s.items() if k not in ("best_trades", "worst_trades", "trades_total")} == \
        {k: v for k, v in r.items() if k != "trades"}
    assert {k: v for k, v in short.items() if k != "realized"} == {k: v for k, v in full.items() if k != "realized"}
    # ~2 thousand tokens at most; with the rules (~1.7k) and the answer cap (900) far under Groq's 8000 per request
    assert len(json.dumps(short, ensure_ascii=False)) < 5000


def test_the_card_is_the_same_from_the_concise_and_the_full_profile():
    from mena_agent.tools.wallet.present import concise_profile

    full = {**profile(trader()), "errors": []}
    assert profile_card(concise_profile(full), Labels()) == profile_card(full, Labels())
