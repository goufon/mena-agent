"""What the reader sees. Everything except the model's answer is printed by code, so the
model cannot change which address was checked, the facts, or hide a warning."""

from __future__ import annotations


def visible(result) -> str:
    """Fact card, the answer with addresses put back, and the full addresses: what the user reads."""
    lines = []
    if result.card:
        lines += ["Факты (печатает код из данных инструмента):", *result.card, ""]
    lines.append(result.shown or result.answer or "Ответа нет.")
    legend = result.labels.legend("\n".join(result.card), result.answer or "")  # only what the reader sees
    if legend:
        lines += ["", "Адреса полностью:", *[f"  {item}" for item in legend]]
    return "\n".join(lines)


def render(result) -> str:
    lines = [visible(result)]
    if result.stopped:
        lines += ["", f"Остановлено: {result.stopped}"]
    if result.warnings:
        lines += ["", "Предупреждения (пишет код, не модель):"]
        lines += [f"  - {w}" for w in result.warnings]
    lines += ["", f"[{result.model}, шагов {result.steps}, токенов {result.tokens['input']}+{result.tokens['output']}, "
                  f"{result.seconds} с, трейс {result.trace_path}]"]
    return "\n".join(lines)
