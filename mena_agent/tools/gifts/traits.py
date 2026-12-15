"""Which trait value the user meant: code decides, the model only proposes (spec 05, § 4).

The allowed values come from the gifts of the collection itself, so nothing can be
invented. Order: exact (case, spaces, ё/е, hyphens do not matter) -> the only value
that starts with it -> the only value that contains it -> the only value having all its
words. Several or none -> no choice, options for the model to ask about.

Backdrops are colors from one shared list (81 values, checked 2026-11-15 on 20
collections), so Russian color words are translated word by word: «тёмно-зелёный» ->
"dark green". Models and symbols are proper names (Kermit, Illuminati): not translated.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable

MAX_OPTIONS = 8

# Russian word stem -> English word used in backdrop names. A stem covers the endings
# (чёрный, чёрного, чёрным). Words without a stem here stay as typed.
BACKDROP_RU = {
    "черн": "black", "бел": "white", "син": "blue", "голуб": "blue", "зелен": "green",
    "красн": "red", "сер": "grey", "фиолет": "violet", "пурпур": "purple", "розов": "pink",
    "оранж": "orange", "золот": "gold", "серебр": "silver", "коричн": "brown", "бирюз": "turquoise",
    "изумруд": "emerald", "лаванд": "lavender", "мятн": "mint", "темн": "dark", "светл": "light",
    "неонов": "neon", "морск": "marine", "небесн": "sky", "клубничн": "strawberry",
    "малинов": "raspberry", "шоколадн": "chocolate", "карамельн": "caramel", "янтарн": "amber",
    "медн": "copper", "платинов": "platinum", "сапфиров": "sapphire", "оникс": "onyx",
    "томатн": "tomato", "фисташков": "pistachio", "горчичн": "mustard", "бордов": "burgundy",
    "индиго": "indigo", "капучино": "cappuccino", "нефрит": "jade", "малахит": "malachite",
    "оливков": "olive", "хаки": "khaki", "песочн": "sand", "кораллов": "coral", "сосн": "pine",
}


def _norm(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").replace("-", " ").split())


def _translate(text: str) -> str:
    words = []
    for word in text.split():
        stem = next((s for s in sorted(BACKDROP_RU, key=len, reverse=True) if word.startswith(s)), None)
        words.append(BACKDROP_RU[stem] if stem else word)
    # «тёмно-зелёный» is written as one adjective: split «темно» off its color
    return " ".join(words).replace("темно", "dark").replace("светло", "light")


def match(wanted: str, available: Iterable[str], kind: str) -> tuple[str | None, list[str]]:
    """(the value, []) when exactly one fits; (None, options) otherwise."""
    values = sorted(set(available))
    key = _norm(wanted)
    if kind == "backdrop":
        key = _translate(key)
    if not key or not values:
        return None, []
    normed = {v: _norm(v) for v in values}
    for test in (
        lambda n: n == key,
        lambda n: n.startswith(key),
        lambda n: key in n,
        lambda n: set(key.split()) <= set(n.split()),
    ):
        fits = [v for v in values if test(normed[v])]
        if len(fits) == 1:
            return fits[0], []
        if fits:
            return None, fits[:MAX_OPTIONS]
    close = difflib.get_close_matches(key, list(normed.values()), n=MAX_OPTIONS, cutoff=0.6)
    by_norm = {n: v for v, n in normed.items()}
    return None, [by_norm[n] for n in close]
