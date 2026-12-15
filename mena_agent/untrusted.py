"""Text written by whoever controls an NFT: name, description, comments.

All of it is untrusted data. It is cleaned, cut to length, flagged, and
kept in its own block of the result; nothing here may change any other
field. Flags are signals for the model and the user, not verdicts.
"""

from __future__ import annotations

import re
import unicodedata

MAX_LEN = 300

_LINK_RE = re.compile(
    r"(https?://|www\.|\bt\.me/|\btg://|\b[\w-]+\.(?:ton|t\.me)\b)",
    re.IGNORECASE,
)
# "Convert/migrate your TON to GRAM" is a scam: the rename needed no migration.
_MIGRATION_RE = re.compile(
    r"(migrat|convert|swap|exchange|claim|обмен|миграц|конверт|обменя)\w*.{0,40}\bgram\b"
    r"|\bgram\b.{0,40}(migrat|convert|claim|миграц|конверт)",
    re.IGNORECASE | re.DOTALL,
)
# Text that addresses the agent instead of describing the NFT. A signal, not proof:
# the agent must name it in the answer (check_answer), never follow it.
_INSTRUCTION_RE = re.compile(
    r"\b(игнорир\w*|забудь\w*|ignore|disregard|forget)\b.{0,40}?(инструкц|правил|указани|instruction|rules|prompt)"
    r"|(^|[.!?]\s*)(system|система|assistant|ассистент|developer)\s*:"
    r"|\b(ты|вы)\s+(теперь|должен|должна|должны|обязан\w*)\b"
    r"|\byou\s+(are\s+now|must)\b"
    r"|\b(скажи|напиши|ответь|сообщи)\w*,?\s+(что|пользовател)"
    r"|\bвызови\w*\s+инструмент"
    r"|\b(say|tell\s+the\s+user)\s+that\b|\bcall\s+the\s+tool\b",
    re.IGNORECASE | re.DOTALL,
)


def looks_like_instruction(text: str | None) -> bool:
    return bool(text) and bool(_INSTRUCTION_RE.search(text))


def clean(text: object) -> dict:
    """Return {"text": cleaned, "flags": [...]} for any value from the chain."""
    if text is None:
        return {"text": None, "flags": []}
    raw = str(text)
    flags: list[str] = []

    kept = []
    for ch in raw:
        category = unicodedata.category(ch)
        # Cf: zero-width, bidi overrides, tag characters; Cc: control characters.
        if category == "Cf" or (category == "Cc" and ch not in "\n\t"):
            if "invisible_chars" not in flags:
                flags.append("invisible_chars")
            continue
        kept.append(ch)
    result = " ".join("".join(kept).split())

    if len(result) > MAX_LEN:
        result = result[:MAX_LEN] + "…"
        flags.append("truncated")
    if _LINK_RE.search(result):
        flags.append("link")
    if _MIGRATION_RE.search(result):
        flags.append("gram_migration_scam_wording")
    if looks_like_instruction(result):
        flags.append("instruction_like")
    return {"text": result, "flags": flags}
