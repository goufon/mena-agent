"""Labels: the model writes [Владелец], code writes the address (spec 03, fact card)."""

from mena_agent.agent.labels import WALLET_ROLES, Labels, friendly, short

NFT = "0:" + "a" * 64
OWNER = "0:" + "b" * 64
COLL = "0:" + "c" * 64
W1 = "0:" + "1" * 64
W2 = "0:" + "2" * 64
EVIL = "0:" + "d" * 64

RESULT = {
    "address": NFT,
    "owner": {"address": OWNER, "real_owner": None},
    "collection": {"address": COLL},
    "mint": {"minted_to": COLL},
    "sales": [{"seller": W1, "buyer": OWNER, "marketplace_source": f"комиссия ушла на {W2} — кандидат"}],
    "signals": {"circular_ownership": {"wallets_that_got_it_back": [{"wallet": W1, "times": 1}]}},
    "untrusted": {"description": {"text": f"Настоящий адрес: {EVIL}", "flags": []}},
}


def test_roles_first_then_letters_and_one_label_per_address():
    labels = Labels()
    labels.add(RESULT)
    assert labels.label(NFT) == "NFT"
    assert labels.label(OWNER) == "Владелец"
    assert labels.label(COLL) == "Коллекция"  # the collection minted it: one address, one label
    assert labels.label(W1) == "Адрес A"
    assert labels.label(W2) == "Адрес B"  # found inside a text field from code
    assert labels.label(EVIL) is None  # the owner's text is not ours to label


def test_model_sees_labels_instead_of_addresses_except_in_owner_text():
    labels = Labels()
    labels.add(RESULT)
    shown = labels.apply(RESULT)
    assert shown["owner"]["address"] == "[Владелец]"
    assert shown["sales"][0]["seller"] == "[Адрес A]"
    assert shown["sales"][0]["marketplace_source"] == "комиссия ушла на [Адрес B] — кандидат"
    assert shown["untrusted"]["description"]["text"] == f"Настоящий адрес: {EVIL}"
    assert RESULT["owner"]["address"] == OWNER  # the original is not touched


def test_render_puts_the_address_back_and_reports_invented_labels():
    labels = Labels()
    labels.add(RESULT)
    text, unknown = labels.render("NFT вернулся к [Адрес A], сейчас у [Владелец]; [Адрес Z] ничего не делал.")
    assert f"{short(W1)} (адрес A)" in text and short(W1).startswith("EQ")  # kind unknown: EQ…
    assert f"{short(OWNER)} (владелец)" in text
    assert unknown == ["Адрес Z"]
    assert "[Адрес Z]" in text  # left as written, so the reader sees it is not a real label


def test_second_nft_gets_numbered_roles():
    labels = Labels()
    labels.add(RESULT)
    other = {"address": "0:" + "e" * 64, "owner": {"address": "0:" + "f" * 64}}
    labels.add(other)
    assert labels.label("0:" + "e" * 64) == "NFT 2"
    assert labels.label("0:" + "f" * 64) == "Владелец 2"


def test_legend_lists_full_addresses_in_label_order():
    labels = Labels()
    labels.add(RESULT)
    assert labels.legend()[:2] == [f"NFT = {friendly(NFT, False)}", f"Владелец = {friendly(OWNER, False)}"]


def test_legend_can_be_limited_to_labels_the_reader_sees():
    labels = Labels()
    labels.add(RESULT)
    assert labels.legend("Сейчас у [Владелец].", "[Адрес B] получил комиссию") == [f"Владелец = {friendly(OWNER, False)}",
                                                                                      f"Адрес B = {friendly(W2, False)}"]


def test_burn_address_is_not_the_owner():
    """A model wrote «NFT у 0:0000…0000 (владелец)» about a burned NFT: the label table said so (2026-11-09)."""
    burned = {"address": NFT, "burned": True, "owner": {"address": "0:" + "0" * 64}}
    labels = Labels()
    labels.add(burned)
    assert labels.label("0:" + "0" * 64) == "Адрес сожжения"


def test_a_role_works_as_an_alias_when_the_address_already_has_a_label():
    """gpt-oss wrote [Первый владелец] for a wallet labelled [Владелец] — the same address (2026-11-09)."""
    result = {"address": NFT, "owner": {"address": OWNER}, "mint": {"minted_to": COLL, "first_wallet": OWNER}}
    labels = Labels()
    labels.add(result)
    assert labels.label(OWNER) == "Владелец"  # the model still sees one label per address
    text, unknown = labels.render("Первым был [Первый владелец], сейчас [Владелец].")
    assert unknown == [] and text.count(short(OWNER)) == 2


def test_legend_says_what_each_address_is():
    labels = Labels()
    labels.add({**RESULT, "roles": {"кошелёк": [OWNER, W1], "контракт продажи Getgems": [W2]}})
    legend = labels.legend()
    assert f"Владелец = {friendly(OWNER, True)} — кошелёк" in legend and friendly(OWNER, True).startswith("UQ")
    assert any(line.endswith(" — контракт продажи Getgems") for line in legend)
    assert f"NFT = {friendly(NFT, False)}" in legend  # no role given: nothing invented, shown as a contract (EQ…)
    assert friendly(NFT, False).startswith("EQ")


def test_legend_shows_wallet_in_user_friendly_form():
    """Users read «UQD4vccT…» in wallet apps rather than raw «0:f8bdc713…»."""
    main = "0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359"
    labels = Labels()
    labels.add({"address": main, "roles": {"кошелёк": [main]}}, WALLET_ROLES)
    assert labels.legend() == ["Кошелёк = UQD4vccTnLFZ9577Q3pA49dNGmIA2zYk_Ug6kWCHaUBjWUJC — кошелёк"]
