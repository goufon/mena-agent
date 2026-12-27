#!/usr/bin/env python3
"""Offline repository hygiene & secret guard for CI and pre-commit checks.

Scans tracked files (`git ls-files`) for:
- forbidden sensitive file types (.env, .sqlite, .pem, .key, .code-workspace)
- leaked secret / API key patterns
- hardcoded local machine user paths (/Users/<name>/, /home/<name>/)
- personal/private workspace markers

Exits 0 when clean, 1 if any violation is found. Never prints secret values.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

FORBIDDEN_FILES = (
    re.compile(r"(^|/)\.env(\..+)?$"),
    re.compile(r"\.(sqlite|sqlite3|db|pem|key|p12|pfx|code-workspace)$", re.I),
)
ALLOWED_FILES = {".env.example"}

# Secret patterns (value is never printed in output).
SECRET_PATTERNS: list[tuple[str, re.Pattern[str], set[str]]] = [
    ("groq_key", re.compile(r"\bgsk_[A-Za-z0-9_-]{12,}\b"), {"tests/test_agent.py"}),
    ("nvidia_key", re.compile(r"\bnvapi-[A-Za-z0-9_-]{16,}\b"), set()),
    ("github_pat", re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), set()),
    ("google_key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,}\b"), set()),
    ("openrouter_key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}\b"), set()),
    ("openai_key", re.compile(r"\bsk-proj-[A-Za-z0-9_-]{20,}\b"), set()),
    ("telegram_bot_token", re.compile(r"(?<![A-Za-z0-9])(?:bot)?\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"), set()),
    ("private_key_block", re.compile(r"BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY"), set()),
    (
        "secret_assignment",
        re.compile(
            r"\b(?:TONCENTER|GROQ|OPENROUTER|NVIDIA|ANTHROPIC|OPENAI|GETGEMS)_API_KEY\s*=\s*['\"]?[A-Za-z0-9_/-]{20,}"
        ),
        {"tests/test_agent.py"},
    ),
    (
        "wallet_or_bot_secret",
        re.compile(
            r"\b(?:TELEGRAM_BOT_TOKEN|TON_MNEMONIC|WALLET_MNEMONIC|SEED_PHRASE|TON_PRIVATE_KEY)\s*=\s*['\"]?[A-Za-z0-9_:\s-]{20,}"
        ),
        set(),
    ),
]

# Local paths & private workspace markers (skip self-file).
HYGIENE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("local_macos_path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
    ("local_linux_path", re.compile(r"/home/[A-Za-z0-9._-]+/")),
    ("local_win_path", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\")),
    ("private_marker", re.compile(r"\b(main storage|partMeNA|swap-dapp-new|aviar_market|MenaDapp)\b", re.I)),
    ("private_folder", re.compile(r"Личное/")),
]

SELF_REL = "scripts/check_repo_hygiene.py"


def tracked_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True)
    return [line for line in out.splitlines() if line.strip()]


def main() -> int:
    findings: list[str] = []
    files = tracked_files()

    for rel in files:
        if rel not in ALLOWED_FILES:
            for pat in FORBIDDEN_FILES:
                if pat.search(rel):
                    findings.append(f"[forbidden-file] {rel}")

        if rel == SELF_REL:
            continue

        path = ROOT / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue

        # Skip huge JSON fixture bodies for path/marker checks, still scan for secrets.
        is_fixture = rel.startswith("tests/fixtures/") or rel.startswith("datasets/")

        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pat, allow in SECRET_PATTERNS:
                if rel in allow:
                    continue
                if pat.search(line):
                    findings.append(f"[secret:{name}] {rel}:{lineno}")

            if is_fixture:
                continue

            for name, pat in HYGIENE_PATTERNS:
                if pat.search(line):
                    findings.append(f"[hygiene:{name}] {rel}:{lineno}")

    if findings:
        print(f"FAILED: {len(findings)} hygiene/security issue(s) found:", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"OK: {len(files)} tracked files passed repository hygiene & secret checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
