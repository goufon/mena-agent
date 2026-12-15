"""Fact card: printed by code from the tool result, every number from totals."""

from mena_agent.agent.labels import Labels
from mena_agent.tools.nft_history.card import card
from mena_agent.tools.nft_history.present import concise

from test_nft_history import fragment, mena  # noqa: F401  (pytest fixtures)
from test_nft_history import analyze, bundle, load


def lines_for(result):
    labels = Labels()
    labels.add(result)
    return card(result, labels), labels


def test_numbers_come_from_totals(mena):
    result = concise(mena)
    text = "\n".join(lines_for(result)[0])
    t = result["totals"]
    assert f"Передач: {t['transfers']} · владельцев: {t['owners']}" in text
    assert f"Продажи: {t['sales']}" in text
    assert f"Выставлений: {t['listings']}, снято без продажи: {t['listings_ended_without_sale']}" in text
    assert f"обменов: {t['swaps']}" in text


def test_prices_line_is_from_exact_gram_sales_only():
    result = concise(analyze(bundle("fragment_mixed"), load()))
    text = "\n".join(lines_for(result)[0])
    assert "мин 5.2 · макс 10 · медиана 5.99 · последняя 7" in text
    assert "по 5 продажам с точной ценой" in text


def test_addresses_are_labelled_and_short(mena):
    result = concise(mena)
    lines, labels = lines_for(result)
    text = "\n".join(lines)
    owner = result["owner"]["address"]
    assert f"[Владелец] {labels.short(owner)}" in text and labels.short(owner).startswith("UQ")  # a wallet, as in wallet apps
    assert result["owner"]["address"] not in text  # full addresses go to the legend, not the card


def test_owner_name_is_marked_as_the_owners_words(mena):
    text = "\n".join(lines_for(concise(mena))[0])
    assert "Имя (пишет владелец NFT): «" in text


def test_detected_signals_are_listed_with_their_wallets():
    result = {"address": "0:" + "a" * 64, "complete": True, "as_of": {"fetched_at": "2026-11-08T20:00:00Z"},
              "owner": {"address": "0:" + "b" * 64, "is_wallet": True, "on_sale": False},
              "signals": {"circular_ownership": {"detected": True,
                                                 "wallets_that_got_it_back": [{"wallet": "0:" + "1" * 64, "times": 2}]},
                          "no_royalty_purchases": 1, "escrow_foreign_supervisor": 0,
                          "instructions_in_owner_text": {"detected": True, "where": ["name"]}}}
    text = "\n".join(lines_for(result)[0])
    assert "вернулся к [Адрес A] EQARER…EeYT 2 раза" in text
    assert "покупок без роялти: 1" in text
    assert "текст владельца похож на команду агенту: name" in text
    assert "супервизор" not in text


def test_counted_signals_reach_the_card_from_the_new_shape():
    # since 2026-11-12 a counted signal carries its meaning: {"detected", "count", "meaning"}
    result = {"address": "0:" + "a" * 64, "complete": True, "as_of": {"fetched_at": "2026-11-08T20:00:00Z"},
              "owner": {"address": "0:" + "b" * 64, "is_wallet": True, "on_sale": False},
              "signals": {"no_royalty_purchases": {"detected": True, "count": 2, "meaning": "…"},
                          "escrow_foreign_supervisor": {"detected": False, "count": 0, "meaning": "…"}}}
    text = "\n".join(lines_for(result)[0])
    assert "покупок без роялти: 2" in text and "супервизор" not in text


def test_failed_tool_gives_a_short_card():
    lines = card({"address": None, "complete": False, "errors": ["NFT не найден"]}, Labels())
    assert lines == ["Инструмент не дал данных: NFT не найден"]


def test_holding_line_in_human_units(mena):
    result = concise(mena)
    text = "\n".join(lines_for(result)[0])
    h = result["holding_summary"]
    assert f"Владение: периодов {h['periods']}, медиана {h['median']}" in text
    assert f"— {h['longest']['duration']}" in text


def test_upper_bound_line_is_apart_from_exact_prices():
    result = concise(analyze(bundle("fragment_mixed"), load()))
    text = "\n".join(lines_for(result)[0])
    assert "через посредника, по 1 продаже: 5.66 GRAM — верхняя граница цены" in text


def test_recent_sales_name_marketplace_and_jetton_by_label(mena):
    result = concise(mena)
    text = "\n".join(lines_for(result)[0])
    assert "площадка: Mena" in text
    jetton = result["sales"][-1]["payment"][0]["currency"]
    assert jetton not in text and "1 жетон [Адрес" in text


def test_fake_collection_is_flagged_in_the_card():
    evil = bundle("mena_test_nft")
    evil["item"]["collection"]["collection_content"]["name"] = "Telegram Usernames"
    text = "\n".join(lines_for(concise(analyze(evil, load())))[0])
    assert "признак подделки" in text


def test_no_card_shows_a_full_address():
    """Invariant: full addresses only in the legend, where code prints them for copying."""
    import re
    from test_nft_history import FIXTURES
    full = re.compile(r"-?\d:[0-9a-fA-F]{64}")
    for path in FIXTURES.glob("*.json"):
        try:
            result = concise(analyze(bundle(path.stem), load()))
        except Exception:
            continue  # fixtures that are not whole bundles
        text = "\n".join(lines_for(result)[0])
        assert not full.search(text), path.stem


def test_trap_and_mismatch_are_said_in_words_with_labels():
    result = concise(analyze(bundle("nft_trap"), load()))
    lines, labels = lines_for(result)
    text = "\n".join(lines)
    assert "⚠ NFT-ловушка" in text and "0.096072998 GRAM" in text and "[Коллекция]" in text
    assert "⚠ данные расходятся: по истории NFT ушёл к [Адрес сожжения]" in text
    assert labels.label("0:" + "0" * 64) == "Адрес сожжения"
