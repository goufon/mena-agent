"""Central secret redaction and subprocess environment scrubbing helpers.

Used across MCP error responses, agent traces, and autonomous Hermes logs so
API keys, Telegram bot tokens, and wallet secrets never leak into logs or LLM context.
"""

from __future__ import annotations

import os
import re
from typing import Iterable, Mapping

SECRET_ENV: tuple[str, ...] = (
    "GROQ_API_KEY",
    "TONCENTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "TONAPI_KEY",
    "OPENROUTER_API_KEY",
    "NVIDIA_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "GETGEMS_API_KEY",
    "TON_MNEMONIC",
    "WALLET_MNEMONIC",
    "SEED_PHRASE",
    "TON_PRIVATE_KEY",
)

_SENSITIVE_ENV_SUFFIXES: tuple[str, ...] = (
    "_API_KEY",
    "_TOKEN",
    "_SECRET",
    "_MNEMONIC",
    "_PRIVATE_KEY",
)

# Env vars / patterns that an autonomous Hermes child session never needs and must not inherit.
_HERMES_SCRUB_EXACT: frozenset[str] = frozenset({
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TON_MNEMONIC",
    "WALLET_MNEMONIC",
    "SEED_PHRASE",
    "TON_PRIVATE_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
})
_HERMES_SCRUB_PREFIXES: tuple[str, ...] = (
    "TELEGRAM_",
    "AWS_",
    "GH_",
    "GITHUB_",
    "SEED_",
)
_HERMES_SCRUB_SUFFIXES: tuple[str, ...] = (
    "_MNEMONIC",
    "_PRIVATE_KEY",
    "_BOT_TOKEN",
)

# Catch both bare tokens and Telegram API URLs (`bot<TOKEN>`), including tokens ending in `-`.
_TELEGRAM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?:bot)?\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")

# Fallback patterns for known key formats that may appear in child logs/errors even when not in parent os.environ.
_SECRET_FORMAT_RES: tuple[re.Pattern[str], ...] = (
    _TELEGRAM_TOKEN_RE,
    re.compile(r"\bgsk_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-proj-[A-Za-z0-9_-]{20,}\b"),
    re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----.*?-----END (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
        re.DOTALL,
    ),
)


def collect_secret_values(environ: Mapping[str, str] | None = None) -> list[str]:
    """Return active non-trivial secret values from `environ`, longest first."""
    env = os.environ if environ is None else environ
    found: set[str] = set()
    for name in SECRET_ENV:
        val = env.get(name)
        if val and len(val) >= 8:
            found.add(val)
    for name, val in env.items():
        if not val or len(val) < 8:
            continue
        upper = name.upper()
        if any(upper.endswith(sfx) for sfx in _SENSITIVE_ENV_SUFFIXES):
            found.add(val)
    return sorted(found, key=len, reverse=True)


def redact_secrets(
    text: str,
    *,
    extra: Iterable[str] = (),
    environ: Mapping[str, str] | None = None,
) -> str:
    """Replace known env secrets, provider key patterns, PEM keys, and Telegram tokens with `[REDACTED]`."""
    if not text:
        return text
    out = text
    secrets = collect_secret_values(environ)
    for item in extra:
        if item and len(item) >= 8 and item not in secrets:
            secrets.append(item)
    secrets.sort(key=len, reverse=True)
    for secret in secrets:
        out = out.replace(secret, "[REDACTED]")
    for pat in _SECRET_FORMAT_RES:
        out = pat.sub("[REDACTED]", out)
    return out


def _is_scrubbed_env_name(name: str) -> bool:
    upper = name.upper()
    if upper in _HERMES_SCRUB_EXACT:
        return True
    if any(upper.startswith(pfx) for pfx in _HERMES_SCRUB_PREFIXES):
        return True
    if any(upper.endswith(sfx) for sfx in _HERMES_SCRUB_SUFFIXES):
        return True
    return False


def scrub_subprocess_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a clean env dict for autonomous Hermes child runs without bot/wallet/cloud/GH secrets."""
    env = os.environ if environ is None else environ
    return {k: v for k, v in env.items() if not _is_scrubbed_env_name(k)}
