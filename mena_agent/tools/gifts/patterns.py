"""Deterministic Telegram gift pattern detectors (Stage 2, Step 2.1). Pure: no network.

Detects collector-valued structural patterns from mint number and traits:
- pretty numbers: low (#1-#100), repdigit (777, 8888), palindrome (12321),
  sequential (1234, 4321), round (1000, 5000), iconic (42, 69, 420, 666, 777, 888, 1337, 2025, 2026);
- monochrome color-family combos between model and backdrop;
- rare trait combos based on local GiftStore collection population.
"""

from __future__ import annotations

import re

PATTERNS = ("pretty_number", "low_number", "repdigit", "palindrome", "monochrome")

PATTERN_RU = {
    "pretty_number": "красивый номер",
    "low_number": "низкий номер",
    "single_digit": "номер #1–#9",
    "double_digit": "номер #10–#99",
    "triple_digit": "номер #100–#999",
    "repdigit": "повтор цифр",
    "palindrome": "палиндром",
    "sequential": "последовательный номер",
    "round_number": "круглый номер",
    "iconic_number": "знаковый номер",
    "monochrome": "монохром",
    "ultra_rare_combo": "ультраредкая связка",
    "rare_combo": "редкая связка",
}

ICONIC_NUMBERS = frozenset({42, 69, 420, 666, 777, 888, 1337, 2025, 2026, 7777, 8888})

# Proven collector-valued premium backdrops (lowercase canonical names);
# ordinary backdrops outside this set are guarded against thin-book asking walls above model floor.
RARE_PREMIUM_BACKDROPS = frozenset({"black", "onyx black", "midnight blue"})

_COLOR_FAMILIES: dict[str, tuple[str, ...]] = {
    "black": ("black", "onyx", "obsidian", "midnight", "shadow", "dark", "coal", "ebony", "noir", "stealth", "void"),
    "white": ("white", "pearl", "ivory", "snow", "frost", "silver", "platinum", "chrome", "moonlight", "diamond"),
    "gold": ("gold", "golden", "amber", "honey", "champagne", "brass", "sun", "yellow", "lemon", "citrine", "topaz"),
    "red": ("red", "crimson", "ruby", "scarlet", "blood", "cherry", "burgundy", "maroon", "garnet", "flame", "fire"),
    "pink": ("pink", "rose", "sakura", "blush", "magenta", "fuchsia", "flamingo", "coral", "peach", "berry", "raspberry"),
    "blue": ("blue", "azure", "sapphire", "cobalt", "navy", "indigo", "cyan", "aqua", "ocean", "sky", "ice", "turquoise", "teal"),
    "green": ("green", "emerald", "jade", "mint", "lime", "olive", "forest", "pistachio", "sage", "shamrock", "venom", "toxic"),
    "purple": ("purple", "violet", "lavender", "amethyst", "plum", "lilac", "grape", "orchid", "neon"),
    "orange": ("orange", "tangerine", "sunset", "copper", "bronze", "apricot", "rust", "carrot", "pumpkin"),
}

_WORD_RE = re.compile(r"[a-z]+")


def _color_families(text: str | None) -> set[str]:
    if not text:
        return set()
    words = set(_WORD_RE.findall(text.lower()))
    if not words:
        return set()
    matched = set()
    for family, keywords in _COLOR_FAMILIES.items():
        if words & set(keywords):
            matched.add(family)
    return matched


def number_tags(number: int | None) -> list[str]:
    """Return structural pretty-number tags for a gift mint number."""
    if number is None or number <= 0:
        return []
    tags: list[str] = []
    s = str(number)
    if number <= 100:
        tags.append("low_number")
    if len(s) >= 2 and len(set(s)) == 1:
        tags.append("repdigit")
    elif len(s) >= 3 and s == s[::-1]:
        tags.append("palindrome")
    if len(s) >= 3:
        digits = [int(ch) for ch in s]
        asc = all(digits[i + 1] - digits[i] == 1 for i in range(len(digits) - 1))
        desc = all(digits[i] - digits[i + 1] == 1 for i in range(len(digits) - 1))
        if asc or desc:
            tags.append("sequential")
    if (
        number in (100, 200, 500)
        or (1000 <= number < 10_000 and number % 1000 == 0)
        or (number >= 10_000 and number % 10_000 == 0)
    ):
        tags.append("round_number")
    if number in ICONIC_NUMBERS:
        tags.append("iconic_number")
    return tags


def number_tier(number: int | None) -> str | None:
    """Mint-number rarity tier used for pricing/floor comparison (None for #1000+)."""
    if number is None or number <= 0:
        return None
    if number <= 9:
        return "single_digit"
    if number <= 99:
        return "double_digit"
    if number <= 999:
        return "triple_digit"
    return None


def valuation_patterns(number: int | None, model: str | None, backdrop: str | None) -> list[str]:
    """Structural patterns that warrant their own local floor comparison inside a collection."""
    tags: list[str] = []
    tier = number_tier(number)
    if tier is not None:
        tags.append(tier)
    for t in number_tags(number):
        if t == "low_number":
            continue
        # 5-6 digit random palindromes (e.g. #27972) occur hundreds of times and trade near floor;
        # keep short palindromes (#101..#9999) and all repdigits (#11111, #77777) for pricing.
        if t == "palindrome" and number is not None and number > 9999:
            continue
        tags.append(t)
    if is_monochrome(model, backdrop):
        tags.append("monochrome")
    return tags


def is_monochrome(model: str | None, backdrop: str | None) -> bool:
    """True when model and backdrop share a deterministic color family (e.g. Onyx Black + Black Panther)."""
    if not model or not backdrop:
        return False
    m_fams = _color_families(model)
    b_fams = _color_families(backdrop)
    return bool(m_fams & b_fams)


def detect_patterns(
    number: int | None,
    model: str | None,
    backdrop: str | None,
    *,
    combo_count: int | None = None,
    collection_total: int | None = None,
) -> list[str]:
    """All deterministic pattern tags for one gift."""
    tags = number_tags(number)
    if is_monochrome(model, backdrop):
        tags.append("monochrome")
    if combo_count is not None and combo_count > 0:
        share = (combo_count / collection_total) if (collection_total and collection_total > 0) else None
        if combo_count <= 5 or (share is not None and share <= 0.001):
            tags.append("ultra_rare_combo")
        elif combo_count <= 25 or (share is not None and share <= 0.005):
            tags.append("rare_combo")
    return tags


def matches_pattern(pattern: str, number: int | None, model: str | None, backdrop: str | None) -> bool:
    """Filter predicate used BEFORE fresh Toncenter state lookups."""
    if pattern == "pretty_number":
        return bool(number_tags(number))
    if pattern == "monochrome":
        return is_monochrome(model, backdrop)
    return pattern in number_tags(number)
