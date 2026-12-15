"""The agent with the wallet tools (spec 04): a scripted model, results built from recorded data.

What is checked: the model sees four tools; a call is refused unless every address is in the
question; each wallet is its own checked subject with its own label; the fact card is printed
by code for wallets, links and the trader profile; a failed tool reaches the reader.
"""

import json
import re
from pathlib import Path

import pytest

from mena_agent.agent import run
from mena_agent.agent.guard import check_call
from mena_agent.agent.llm import Reply
from mena_agent.agent.output import visible
from mena_agent.agent.trace import Trace
from mena_agent.agent.tools import SCHEMAS, TOOLS
from mena_agent.registry import load
from mena_agent.tools.wallet.analyze import analyze, links
from mena_agent.tools.wallet.present import concise
from mena_agent.tools.wallet.profile import profile

FIX = Path(__file__).parent / "fixtures" / "wallet"
MAIN = "0:f8bdc7139cb159f79efb437a40e3d74d1a6200db3624fd483a91608769406359"
SECOND = "0:c3024bd6e12d940d4a63f50f7e7373ce85908c74e5ac74c127861703b77a4438"
TRADER = "0:05600397a5606491fc8c46c90734639c318d0c2eaa770a60807a26291a2a9ead"
OTHER = "0:" + "c" * 64


def bundle(address):
    return json.loads((FIX / f"{address.replace(':', '_')}.json").read_text())


@pytest.fixture(scope="module")
def wallets_result():
    reg = load()
    bundles = [bundle(MAIN), bundle(SECOND)]
    return {"wallets": [concise(analyze(b, reg)) for b in bundles], "links": links(bundles), "paid_cycles": [],
            "round_trips": {}, "links_note": "только в просмотренных данных", "errors": []}


@pytest.fixture(scope="module")
def profile_result():
    deals = json.loads((FIX / f"profile_deals_{TRADER.replace(':', '_')}.json").read_text())
    return {**profile(deals), "errors": []}


def call(name, arguments, call_id="c1"):
    return Reply(None, [{"id": call_id, "name": name, "arguments": json.dumps(arguments)}], "tool_calls",
                 {"input": 100, "output": 10}, "fake", None)


def say(text):
    return Reply(text, [], "stop", {"input": 100, "output": 10}, "fake", None)


class FakeLLM:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []
        self.tools = None

    def chat(self, messages, tools):
        self.seen.append(json.loads(json.dumps(messages)))
        self.tools = tools
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def go(question, *replies, calls, tmp=None):
    llm = FakeLLM(*replies)
    return run(question, llm=llm, calls=calls, trace=Trace(tmp)), llm


def test_the_model_sees_eight_read_only_tools():
    assert [s["function"]["name"] for s in SCHEMAS] == ["ton_nft_history", "ton_wallets", "ton_trader_profile",
                                                         "ton_gift_search", "ton_jetton", "ton_check_offer",
                                                         "ton_portfolio", "ton_market_search"]
    assert all("Только чтение" in s["function"]["description"] for s in SCHEMAS)


def test_a_field_that_may_be_null_may_also_be_left_out():
    """Trial 2026-11-20: gpt-oss left out symbol (null by meaning) and Groq refused the whole call
    with 400 tool_use_failed. The guard already reads a missing field as null."""
    for s in SCHEMAS:
        params = s["function"]["parameters"]
        nullable = {k for k, v in params["properties"].items() if "null" in (v.get("type") or [])}
        assert not (nullable | {"response_format"}) & set(params["required"]), s["function"]["name"]
        if set(params["required"]) != set(params["properties"]):
            assert not s["function"].get("strict"), s["function"]["name"]  # strict mode needs every field required


def test_a_gift_call_without_the_null_traits_runs():
    from mena_agent.agent.guard import check_call

    args, reason = check_call("ton_gift_search", '{"collections": ["Durov\'s Cap"], "backdrop": "чёрный", "page": 2}',
                              "Покажи следующие пять подарков Durov's Cap с чёрным фоном")
    assert reason is None
    assert (args["model"], args["symbol"], args["order"], args["page"]) == (None, None, "cheapest", 2)


def test_every_wallet_address_must_be_in_the_question():
    q = f"Связаны ли {MAIN} и {SECOND}?"
    ok, reason = check_call("ton_wallets", json.dumps({"addresses": [MAIN, SECOND], "response_format": "concise"}), q)
    assert reason is None and ok["addresses"] == [MAIN, SECOND]
    _, reason = check_call("ton_wallets", json.dumps({"addresses": [MAIN, OTHER], "response_format": "concise"}), q)
    assert "нет в вопросе" in reason
    many = [f"0:{c * 64}" for c in "123456"]
    _, reason = check_call("ton_wallets", json.dumps({"addresses": many, "response_format": "concise"}), " ".join(many))
    assert "не больше 5" in reason
    _, reason = check_call("ton_trader_profile", json.dumps({"address": MAIN, "response_format": "brief"}), q)
    assert "response_format" in reason
    ok, reason = check_call("ton_trader_profile", json.dumps({"address": MAIN}), q)
    assert reason is None and ok["response_format"] == "concise"  # the short profile unless asked


def test_two_wallets_get_their_own_labels_and_a_card_with_links(wallets_result):
    ran = []
    q = f"Связаны ли кошельки {MAIN} и {SECOND}?"
    result, llm = go(q, call("ton_wallets", {"addresses": [MAIN, SECOND], "response_format": "concise"}),
                     say("Да: [Кошелёк] и [Кошелёк 2] связаны переводами. Это сигнал, а не доказательство."),
                     calls={"ton_wallets": lambda a: ran.append(a) or wallets_result})
    assert ran == [{"addresses": [MAIN, SECOND], "response_format": "concise"}]
    assert [r.get("address") for r in result.checked] == [MAIN, SECOND, None]  # the links part has no address
    assert result.labels.label(MAIN) == "Кошелёк" and result.labels.label(SECOND) == "Кошелёк 2"
    seen = llm.seen[1][-1]["content"]
    assert MAIN not in seen and SECOND not in seen  # the model sees labels only
    assert any(line.startswith("Связи между кошельками") for line in result.card)
    assert sum(line.startswith("Кошелёк [") for line in result.card) == 2
    assert result.warnings == [], result.warnings
    assert "UQD4vccT" in visible(result)  # the reader gets the address back, in the form of the wallet app


def test_trader_profile_is_printed_by_code(profile_result):
    q = f"Сколько заработал на NFT кошелёк {TRADER}?"
    result, _ = go(q, call("ton_trader_profile", {"address": TRADER}), say("По сделкам в окне [Кошелёк] в плюсе."),
                   calls={"ton_trader_profile": lambda a: profile_result})
    assert result.checked[0]["address"] == TRADER and result.labels.label(TRADER) == "Кошелёк"
    assert any("заработал 23.910227895 GRAM" in line for line in result.card)
    assert result.warnings == [], result.warnings


def test_a_failed_wallet_tool_reaches_the_reader():
    def broken(arguments):
        raise RuntimeError("toncenter down")

    q = f"Что за кошелёк {MAIN}?"
    result, llm = go(q, call("ton_wallets", {"addresses": [MAIN], "response_format": "concise"}), say("Не удалось."),
                     calls={"ton_wallets": broken})
    assert "сбой инструмента" in llm.seen[1][-1]["content"]
    assert any("данных нет" in line for line in result.card)
    assert any("не проверен" in w for w in result.warnings)


def test_a_wallet_answer_is_not_checked_for_on_sale(wallets_result):
    q = f"Что за кошелёк {MAIN}?"
    one = {**wallets_result, "wallets": wallets_result["wallets"][:1], "links": []}
    result, _ = go(q, call("ton_wallets", {"addresses": [MAIN], "response_format": "concise"}),
                   say("[Кошелёк] выставлен на продажу? Нет данных."), calls={"ton_wallets": lambda a: one})
    assert not any("продаётся" in w for w in result.warnings)
    assert len(result.checked) == 1 and set(TOOLS) == {"ton_nft_history", "ton_wallets", "ton_trader_profile",
                                                         "ton_gift_search", "ton_jetton", "ton_check_offer",
                                                         "ton_portfolio", "ton_market_search"}


def test_the_card_is_the_same_from_the_concise_and_the_detailed_result():
    # the agent gets concise; the card was written on detailed and broke twice on live runs (2026-11-13)
    from mena_agent.agent.labels import Labels
    from mena_agent.tools.wallet.card import card

    reg = load()
    for address in (MAIN, SECOND):
        full = analyze(bundle(address), reg)
        if full.get("funder"):
            full["funder"]["profile"] = {"meaning": "похоже на обычного человека", "counterparties": 3}
        assert card(concise(full), Labels()) == card(full, Labels())


def test_one_wallet_call_per_question(wallets_result):
    # owner 2026-11-13: live, each wallet costs ~20 requests; models covered 6 wallets with 2-6 calls
    ran = []
    q = f"Связаны ли кошельки {MAIN} и {SECOND}?"
    args = {"addresses": [MAIN, SECOND], "response_format": "concise"}
    result, llm = go(q, call("ton_wallets", args), call("ton_wallets", {**args, "addresses": [MAIN]}, "c2"),
                     say("Связь найдена: [Кошелёк] пополнил [Кошелёк 2]. Это сигнал, а не доказательство."),
                     calls={"ton_wallets": lambda a: ran.append(a) or wallets_result})
    assert len(ran) == 1 and len(result.outcomes) == 1
    assert "один вызов на вопрос" in llm.seen[2][-1]["content"]


def test_a_label_with_a_case_ending_is_reported(wallets_result):
    q = f"Связаны ли кошельки {MAIN} и {SECOND}?"
    result, _ = go(q, call("ton_wallets", {"addresses": [MAIN, SECOND], "response_format": "concise"}),
                   say("[Кошелёк] отправил GRAM [Кошелёку 2]. Это сигнал, а не доказательство."),
                   calls={"ton_wallets": lambda a: wallets_result})
    assert "метка [Кошелёку 2] написана не так, как в данных: адрес не подставлен" in result.warnings
    assert not any("[Кошелёк]" in w for w in result.warnings)


def test_the_trader_tool_gives_the_model_the_short_profile_unless_asked(monkeypatch, profile_result):
    import mena_agent.tools.wallet as wallet_tool
    from mena_agent.tools.wallet.present import concise_profile

    full = {**profile_result, "realized": {**profile_result["realized"]}}
    monkeypatch.setattr(wallet_tool, "_profile_of", lambda address, client: full, raising=False)
    assert "trades" not in wallet_tool.get_trader_profile(TRADER)["realized"]
    assert wallet_tool.get_trader_profile(TRADER, response_format="detailed")["realized"]["trades"]
    assert wallet_tool.get_trader_profile(TRADER) == concise_profile(full)
    assert "response_format" in TOOLS["ton_trader_profile"].schema["function"]["parameters"]["properties"]


def test_the_card_says_how_many_question_wallets_were_checked(wallets_result):
    six = [MAIN, SECOND] + [f"0:{c * 64}" for c in "1234"]
    q = "Проверь связи кошельков: " + " ".join(six)
    five = {**wallets_result}
    result, _ = go(q, call("ton_wallets", {"addresses": six[:5], "response_format": "concise"}),
                   say("[Кошелёк] и [Кошелёк 2] связаны переводами. Это сигнал, а не доказательство."),
                   calls={"ton_wallets": lambda a: five})
    assert any("проверено 5 из 6" in line and "отдельным вопросом" in line for line in result.card), result.card


def test_no_count_line_when_every_wallet_was_checked(wallets_result):
    q = f"Связаны ли кошельки {MAIN} и {SECOND}?"
    result, _ = go(q, call("ton_wallets", {"addresses": [MAIN, SECOND], "response_format": "concise"}),
                   say("Да: [Кошелёк] и [Кошелёк 2] связаны переводами. Это сигнал, а не доказательство."),
                   calls={"ton_wallets": lambda a: wallets_result})
    assert not any("проверено" in line.lower() and " из " in line for line in result.card)


def test_count_line_compares_the_same_address_in_any_form(wallets_result):
    from mena_agent.agent.labels import friendly

    two = [friendly(MAIN, True), friendly(SECOND, True)]  # as a user pastes them: UQ…
    q = f"Связаны ли кошельки {two[0]} и {two[1]}?"
    result, _ = go(q, call("ton_wallets", {"addresses": two, "response_format": "concise"}),
                   say("Да: [Кошелёк] и [Кошелёк 2] связаны переводами. Это сигнал, а не доказательство."),
                   calls={"ton_wallets": lambda a: wallets_result})
    assert not any("проверено" in line and " из " in line for line in result.card), result.card


def test_agent_calls_jetton_tool():
    from test_jetton import NOW, USDT, USDT_EQ, analyze, bundle, master
    result_data = analyze(bundle(master=master(address=USDT, symbol="USD₮")), load(), NOW)
    ran = []
    q = f"Что за жетон {USDT_EQ}?"
    result, llm = go(q, call("ton_jetton", {"address": USDT_EQ, "name": None, "response_format": "concise"}),
                     say("[Жетон] есть в списке Tonkeeper, сигналов риска не найдено."),
                     calls={"ton_jetton": lambda a: ran.append(a) or result_data})
    assert ran == [{"address": USDT_EQ, "name": None, "response_format": "concise"}]
    assert result.labels.label(USDT) == "Жетон"
    assert any(line.startswith("Жетон [Жетон]") for line in result.card)
    assert USDT not in llm.seen[1][-1]["content"]
    assert result.warnings == [], result.warnings


def test_jetton_with_signals_does_not_crash_the_answer_check():
    """Review 2026-11-20 (critical): jetton `signals` is a list; the injection check called .get on it."""
    frozen = json.loads((Path(__file__).parent.parent / "datasets" / "jetton_eval" / "honeypot_usdt.json").read_text())
    from mena_agent.ton.address import to_friendly
    q = f"Это настоящий USDT? {to_friendly(frozen['address'])}"
    result, _ = go(q, call("ton_jetton", {"address": to_friendly(frozen["address"]), "name": None,
                                          "response_format": "concise"}),
                   say("[Жетон] нет в списке Tonkeeper, по данным STON.fi у него метка asset:honeypot."),
                   calls={"ton_jetton": lambda a: frozen["result"]})
    assert result.answer and any(line.startswith("Жетон [Жетон]") for line in result.card)


def test_the_prompt_says_gift_search_needs_no_address_and_refuses_telegram_ids():
    """Trial 2026-11-20: on «самые дешёвые Snoop Dogg» the model asked for an NFT address, and on
    «дай Telegram ID владельцев» it listed owners without saying it cannot give IDs."""
    from mena_agent.agent.prompt import SYSTEM

    rules = SYSTEM.split("Правила:")[1].split("Не пиши:")[0]
    gift_rule = next(line for line in rules.splitlines() if line.lstrip()[:2].rstrip(".").isdigit()
                     and "ton_gift_search" in line and "адрес" in line and "не спрашивай" in line)
    assert "коллекци" in gift_rule
    assert re.search(r"Telegram ID.*не можешь", rules)
