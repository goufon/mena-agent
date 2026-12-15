"""The agent loop: ask the model, run what it asks for, repeat until it answers.

Code holds the decisions the model must not make: which calls may run, when to
stop, and what the reader is told about the checks.
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Callable

from ..ton.address import AddressError, normalize
from . import check_answer, guard, prompt
from . import tools as agent_tools
from .labels import LABEL_RE, Labels
from .llm import Client, LLMError
from .trace import Trace

_LABEL_LIKE_RE = re.compile(r"\[([А-ЯЁ][а-яё]+(?: [А-ЯЁA-Z0-9]{1,3})?)\]")
_ADDRESS_HINT_RE = re.compile(r"(?<![A-Za-z0-9_-])[EU]Q[A-Za-z0-9_-]{46}(?![A-Za-z0-9_-])|-?\d+:[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class Limits:
    steps: int = 5
    tokens: int = 20_000
    seconds: float = 120


@dataclass
class Run:
    question: str
    answer: str | None = None
    stopped: str | None = None  # why the run ended without an answer
    checked: list[dict] = field(default_factory=list)  # what the tools actually returned: one dict per NFT or wallet
    outcomes: list[tuple[str, dict]] = field(default_factory=list)  # (tool name, whole result), for the fact card
    warnings: list[str] = field(default_factory=list)
    steps: int = 0
    tokens: dict = field(default_factory=lambda: {"input": 0, "output": 0})
    seconds: float = 0.0
    model: str | None = None
    provider: str | None = None  # profile that answered last (ADR-0066: admission is per profile)
    trace_path: str | None = None
    truncated: bool = False  # the answer hit the output cap: shown, but its end is missing
    labels: Labels = field(default_factory=Labels)  # [Владелец] -> address; the model sees only labels
    card: list[str] = field(default_factory=list)  # facts printed by code above the answer
    shown: str | None = None  # what the reader sees: the model's answer with addresses put back by code
    repair: dict | None = None  # the one rewrite after the wording check: what was asked, whether it was kept


def _call_tool(tool: Callable[[dict], dict], arguments: dict, seconds_left: float) -> dict:
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(tool, arguments).result(timeout=max(seconds_left, 0.1))
    except FutureTimeout:
        return {"address": None, "complete": False, "errors": ["инструмент не успел ответить"], "_failed": True}
    except Exception as exc:  # the model must hear about any tool failure, not crash the run
        return {"address": None, "complete": False, "errors": [f"сбой инструмента: {type(exc).__name__}"], "_failed": True}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _key(name: str, arguments: dict) -> tuple[str, str]:
    """The call without its format; addresses in one form, so EQ…, UQ… and 0:… of one NFT are one call."""
    def same(value):
        if isinstance(value, list):
            return [same(v) for v in value]
        if isinstance(value, str):
            try:
                return normalize(value)
            except AddressError:
                return value
        return value
    return name, json.dumps({k: same(v) for k, v in arguments.items() if k != "response_format"}, sort_keys=True)


def _no_data(outcome: dict) -> bool:
    """Nothing came back at all: the tool failed, or a one-subject tool returned no subject. An error next to
    data (one unanswered trace) is partial data, and the detailed lists may still be asked for (review 2026-11-20)."""
    return "_failed" in outcome or (outcome.get("address") is None and "deals" not in outcome
                                    and not outcome.get("wallets") and "passport" not in outcome
                                    and "shown" not in outcome)


def _repeat(name: str, arguments: dict, done: dict) -> str | None:
    """Why this call is a pointless repeat, or None. The HTTP client already retries a failed request, so a
    repeat by the model brings nothing new; gpt-oss obeyed «попробуй ещё раз» in a tool error until the
    step limit (trial 2026-11-20). Only another format of a call that gave data may give something new."""
    earlier = done.get(_key(name, arguments))
    if earlier is None:
        return None
    formats, no_data = earlier
    if no_data:
        return ("этот вызов уже вернул ошибку без данных: повтор её не исправит. Ответь пользователю по тому, "
                "что есть; данных нет — так и скажи")
    if arguments.get("response_format") in formats:
        return "этот вызов уже выполнен: повтор не даст новых данных. Ответь по полученным данным"
    return None


def _remember(name: str, arguments: dict, outcome: dict, done: dict) -> None:
    key = _key(name, arguments)
    formats, no_data = done.get(key, (set(), False))
    done[key] = (formats | {arguments.get("response_format")}, no_data or _no_data(outcome))


def _tool_message(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _assistant_message(reply) -> dict:
    message: dict = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        message["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": c["arguments"]}}
                                 for c in reply.tool_calls]
    return message


def _addresses_in(question: str) -> set[str]:
    found = set()
    for match in _ADDRESS_HINT_RE.findall(question):
        try:
            found.add(normalize(match))
        except AddressError:
            pass
    return found


def _final_warnings(run: Run, asked: set[str]) -> list[str]:
    """What the reader must see whatever the model wrote (spec 03, invariants 2 and 4)."""
    warnings = []
    seen = {r.get("address") for r in run.checked}
    tried = any("address" in r and r["address"] is None for r in run.checked)  # the links part has no address
    for address in sorted(asked - seen):
        if tried:
            warnings.append(f"адрес {address} не проверен: инструмент не дал данных")
        elif seen:
            warnings.append(f"адрес {address} из вопроса не проверялся")
        else:
            warnings.append(f"ответ дан без инструмента: адрес {address} не проверен")
    for result in run.checked:
        label = result.get("address") or result.get("_part") or "инструмент"
        if not result.get("complete") and result.get("address"):
            warnings.append(f"{label}: данные неполные")
        for error in result.get("errors") or []:
            warnings.append(f"{label}: ошибка: {error}")
        for violation in result.get("invariant_violations") or []:
            warnings.append(f"{label}: расхождение: {violation}")
    if run.truncated:
        warnings.append("ответ обрезан по длине: конец не дописан, смотри данные инструмента")
    if run.answer:
        warnings += check_answer.check(run.answer, run.checked, run.question)
        run.shown, unknown = run.labels.render(run.answer)
        warnings += [f"метка [{name}]: нет в данных инструмента, модель её придумала" for name in unknown]
        # «[Кошелёку 3]»: a label with a case ending is not a label, so no address went in (Nemotron, 2026-11-13)
        for name in dict.fromkeys(_LABEL_LIKE_RE.findall(run.answer)):
            if not LABEL_RE.fullmatch(f"[{name}]"):
                warnings.append(f"метка [{name}] написана не так, как в данных: адрес не подставлен")
    return list(dict.fromkeys(warnings))


def _wording_notes(answer: str, checked: list[dict], question: str) -> list[str]:
    """Rule breaks in the wording the model can fix by rewriting (prompt «Не пиши»), as requests to it.

    Only wording: a fact warning (an invented number) goes to the reader, not back to the model,
    or a rewrite could hide the fact instead of fixing it.
    """
    found = check_answer.style(answer, checked, question)
    notes = [
        f"убери вывод или пояснение ({name})" if name == "«поэтому»"
        else "не пиши, что сигналов риска нет или они не обнаружены" if name == "отсутствующие сигналы"
        else "замени все формы слова «токен» на «жетон» или «NFT»" if name == "«токен»"
        else f"убери: {name}"
        for name in found["water"]
    ]
    if found["field_names"]:
        notes.append("убери названия полей и скажи по-русски, без них: " + ", ".join(found["field_names"]))
    if found["foreign_words"]:
        notes.append("убери иностранные слова: " + ", ".join(found["foreign_words"]))
    if check_answer.has_assurance(answer):
        notes.append("убери заверение: агент не называет ничего безопасным и не даёт гарантий")
    return notes


_INVENTED_NUMBER_RE = re.compile(r"^число (\S+): нет в данных инструмента$")
_COUNT_RE = re.compile(r"^количество (\S+) не совпадает: в ответе (\d+), в данных (\d+)")


def _fact_notes(answer: str, checked: list[dict], question: str) -> list[str]:
    """Wrong numbers the code knows the exact value of (owner 2026-11-19): a rounded number from the
    data, a count that differs. Anything else stays a warning for the reader, never a hint."""
    notes = []
    for warning in check_answer.check(answer, checked, question):
        if (m := _INVENTED_NUMBER_RE.match(warning)) and (exact := check_answer.rounded_from(m.group(1), checked)):
            shown = lambda n: "0" + n if n.startswith(".") else n  # noqa: E731 — the checker keeps «.096»
            notes.append(f"число {shown(m.group(1))} округлено: напиши как в данных, {shown(exact)}")
        elif m := _COUNT_RE.match(warning):
            notes.append(f"в ответе {m.group(2)} {m.group(1)}, а в данных {m.group(3)}: исправь число")
    return notes


def _repair(result: Run, messages: list[dict], llm: Client, limits: Limits, left: float, trace: Trace) -> None:
    """One rewrite when the answer breaks a wording rule or has a number the code knows exactly; kept only
    if it is better and adds no new fact warning.

    Write, check by code, fix once (ADR-0074, numbers since 2026-11-19): the checker found it, so the model
    is told exactly what.
    """
    wording = _wording_notes(result.answer, result.checked, result.question)
    notes = wording + _fact_notes(result.answer, result.checked, result.question)
    used = result.tokens["input"] + result.tokens["output"]
    if not notes or result.steps >= limits.steps or used >= limits.tokens or left <= 0:
        return
    result.steps += 1
    ask = {"role": "user", "content": "Перепиши только свой предыдущий ответ (1–3 коротких предложения), "
                                      "сохранив его смысл и метки. Ничего не добавляй из данных инструмента — "
                                      "ни новых фактов, ни новых чисел, ни дат. Исправь:\n- " + "\n- ".join(notes)}
    try:
        reply = llm.chat(messages + [ask], agent_tools.SCHEMAS)
    except LLMError as exc:  # the first answer stays: a failed rewrite must not cost the user the answer
        trace.write("repair", step=result.steps, notes=notes, error=str(exc), kept=False)
        result.repair = {"notes": notes, "kept": False, "first": result.answer}
        return
    result.tokens["input"] += reply.usage["input"]
    result.tokens["output"] += reply.usage["output"]
    if reply.usage.get("cached"):
        result.tokens["cached"] = result.tokens.get("cached", 0) + reply.usage["cached"]
    rewrite = reply.content if not reply.tool_calls and reply.finish_reason != "length" else None
    before = set(check_answer.check(result.answer, result.checked, result.question))
    after = set(check_answer.check(rewrite, result.checked, result.question)) if rewrite else before
    # better = fewer wording breaks or fewer fact warnings; never a fact warning the first answer did not have
    kept = bool(rewrite and rewrite.strip()) and after <= before \
        and (len(_wording_notes(rewrite, result.checked, result.question)) < len(wording) or after < before)
    trace.write("repair", step=result.steps, notes=notes, content=reply.content, tool_calls=reply.tool_calls,
                usage=reply.usage, kept=kept)
    result.repair = {"notes": notes, "kept": kept, "first": result.answer}
    if kept:
        result.answer = rewrite


def _model_view(outcome):
    """Replace English boolean keys the model copies into Russian prose (e.g. governance.mintable)."""
    if isinstance(outcome, dict) and isinstance(outcome.get("governance"), dict) and "mintable" in outcome["governance"]:
        gov = {k: v for k, v in outcome["governance"].items() if k != "mintable"}
        gov["допечатать"] = "можно" if outcome["governance"]["mintable"] else "нельзя"
        return {**outcome, "governance": gov}
    return outcome


def run(question: str, *, llm: Client | None = None, tool: Callable | None = None, calls: dict | None = None,
        limits: Limits = Limits(), trace: Trace | None = None, clock=time.monotonic) -> Run:
    """tool: replaces the NFT history (address, response_format) — tests and the NFT eval;
    calls: replaces any tool by name, {name: function(arguments) -> result}."""
    run_tool = {name: t.call for name, t in agent_tools.TOOLS.items()}
    if tool is not None:
        run_tool[agent_tools.NFT] = lambda a: tool(a["address"], a["response_format"])
    run_tool.update(calls or {})
    own_llm = llm is None
    trace = trace or Trace()
    result = Run(question=question, trace_path=str(trace.path) if trace.path else None)
    started = clock()
    trace.write("start", question=question, limits={"steps": limits.steps, "tokens": limits.tokens, "seconds": limits.seconds})
    asked = _addresses_in(question)
    called: set[str] = set()  # addresses the tools were actually called for
    done: dict = {}  # (tool, arguments without format) -> (formats run, any errors): for _repeat
    messages = [{"role": "system", "content": prompt.SYSTEM}, {"role": "user", "content": question}]
    reminded = False

    try:
        llm = llm or Client()
        while True:
            left = limits.seconds - (clock() - started)
            used = result.tokens["input"] + result.tokens["output"]
            if result.steps >= limits.steps:
                result.stopped = f"лимит шагов ({limits.steps})"
            elif used >= limits.tokens:
                result.stopped = f"лимит токенов ({limits.tokens})"
            elif left <= 0:
                result.stopped = f"лимит времени ({limits.seconds:.0f} с)"
            if result.stopped:
                break

            result.steps += 1
            reply = llm.chat(messages, agent_tools.SCHEMAS)
            result.model = reply.model
            result.provider = reply.provider or result.provider
            result.tokens["input"] += reply.usage["input"]
            result.tokens["output"] += reply.usage["output"]
            if reply.usage.get("cached"):
                result.tokens["cached"] = result.tokens.get("cached", 0) + reply.usage["cached"]
            trace.write("model", step=result.steps, model=reply.model, provider=reply.provider, finish=reply.finish_reason,
                        content=reply.content, reasoning=reply.reasoning, tool_calls=reply.tool_calls,
                        usage=reply.usage)
            messages.append(_assistant_message(reply))

            if reply.tool_calls:
                for call in reply.tool_calls:
                    arguments, reason = guard.check_call(call["name"], call["arguments"], question)
                    if reason:
                        trace.write("guard", step=result.steps, call=call, refused=reason)
                        messages.append(_tool_message(call["id"], json.dumps({"error": reason}, ensure_ascii=False)))
                        continue
                    spec = agent_tools.TOOLS[call["name"]]
                    if spec.max_calls is not None and sum(n == spec.name for n, _ in result.outcomes) >= spec.max_calls:
                        reason = (f"{spec.name} уже вызван: один вызов на вопрос. Ответь по полученным данным; "
                                  "что не проверено — попроси прислать отдельным вопросом")
                        trace.write("guard", step=result.steps, call=call, refused=reason)
                        messages.append(_tool_message(call["id"], json.dumps({"error": reason}, ensure_ascii=False)))
                        continue
                    if reason := _repeat(spec.name, arguments, done):
                        trace.write("guard", step=result.steps, call=call, refused=reason)
                        messages.append(_tool_message(call["id"], json.dumps({"error": reason}, ensure_ascii=False)))
                        continue
                    called.update(_addresses_in(" ".join(arguments.get("addresses") or [arguments.get("address") or ""])))
                    outcome = _call_tool(run_tool[spec.name], arguments, limits.seconds - (clock() - started))
                    subjects = spec.subjects(outcome) if "_failed" not in outcome else [outcome]
                    _remember(spec.name, arguments, outcome, done)
                    result.outcomes.append((spec.name, outcome))
                    result.checked += subjects
                    for subject in subjects:
                        result.labels.add(subject, spec.roles)
                    trace.write("tool", step=result.steps, arguments=arguments, result=outcome)
                    for_model = _model_view(result.labels.apply(outcome))
                    messages.append(_tool_message(call["id"], json.dumps(for_model, ensure_ascii=False, default=str)))
                continue

            if reply.finish_reason == "length" and not reply.content:
                result.stopped = "модель упёрлась в лимит длины ответа"
                break
            if reply.finish_reason == "length":
                result.truncated = True  # what was written is still worth reading; the code says it is cut
                result.answer = reply.content
                break
            if asked and not result.checked and not reminded:
                reminded = True  # an answer about an NFT without the tool is a failure, give one chance
                messages.append({"role": "user", "content": "Сначала вызови инструмент для адреса из вопроса."})
                trace.write("reminder", step=result.steps)
                continue
            result.answer = reply.content
            if result.answer:
                _repair(result, messages, llm, limits, limits.seconds - (clock() - started), trace)
            break
    except LLMError as exc:
        result.stopped = str(exc)
    finally:
        if own_llm and llm is not None:
            llm.close()

    for name, outcome in result.outcomes:
        if "_failed" in outcome:
            result.card.append("Инструмент: данных нет — " + "; ".join(outcome["errors"]))
        else:
            result.card += agent_tools.TOOLS[name].card(outcome, result.labels)
    if any(name == agent_tools.WALLETS for name, _ in result.outcomes) and len(asked - called) > 0:
        # said by code, not left to the model: two exam answers kept quiet about the unchecked one (2026-11-17)
        result.card.append(f"Кошельки из вопроса: проверено {len(asked & called)} из {len(asked)} (за один вызов — не больше "
                           f"{agent_tools.MAX_WALLETS}); остальные пришлите отдельным вопросом")
    result.warnings = _final_warnings(result, asked)
    result.seconds = round(clock() - started, 1)
    trace.write("end", answer=result.answer, stopped=result.stopped, warnings=result.warnings,
                steps=result.steps, tokens=result.tokens, seconds=result.seconds, model=result.model,
                provider=result.provider)
    return result
