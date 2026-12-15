"""Labels for addresses: the model writes [Владелец], code writes the address.

A model copying a 66-character address makes mistakes that look right: «…748е9»
with a Cyrillic «е» (gpt-oss, 2026-11-08). So the model never sees an address from
the tool, only a label; code keeps the table and puts the address back into the
answer. A label that is not in the table is invented and gets a warning.

Roles where code knows them, letters for the rest. Text written by the NFT owner
(the `untrusted` block) is left as is: it is not ours to label.
"""

from __future__ import annotations

import copy
import re

from mena_agent.detectors.roles import WALLET_TEXT
from mena_agent.ton.address import to_friendly

_ADDRESS_RE = re.compile(r"(?<![\w:])-?\d:[0-9a-fA-F]{64}(?![0-9a-fA-F])")
# Role labels by place in the tool result; the first role an address gets wins.
ROLES = (
    (("address",), "NFT"),
    (("owner", "address"), "Владелец"),
    (("owner", "real_owner"), "Настоящий владелец"),
    (("collection", "address"), "Коллекция"),
    (("mint", "first_wallet"), "Первый владелец"),
)
# the wallet tool (spec 04): its own places in its own result
WALLET_ROLES = (
    (("address",), "Кошелёк"),
    (("funder", "address"), "Пополнивший"),
)
# the jetton tool (spec 06)
JETTON_ROLES = (
    (("passport", "address"), "Жетон"),
    (("governance", "admin_address"), "Админ"),
    (("passport", "creator"), "Создатель"),
)
# the offer analysis tool (spec 07)
OFFER_ROLES = (
    (("contract", "address"), "Контракт"),
    (("sides", "side1", "wallet"), "Сторона 1"),
    (("sides", "side2", "wallet"), "Сторона 2"),
)
ROLE_NAMES = tuple(name for _, name in ROLES + WALLET_ROLES + JETTON_ROLES + OFFER_ROLES) + ("Адрес сожжения",)
LETTER_PREFIX = "Адрес"
LABEL_RE = re.compile(r"\[((?:" + "|".join(ROLE_NAMES) + r")(?: \d+)?|" + LETTER_PREFIX + r" [A-Z]{1,2})\]")


def short(address: str, wallet: bool = False) -> str:
    """«UQD4vc…WUJC»: the start and end people compare by eye (the same 4 characters of the body that
    look-alike detection uses), in the form of their wallet app — not «0:f8bd…6359», which they never see."""
    full = friendly(address, wallet)
    if full == address:  # not convertible: keep the raw form
        workchain, _, hex_part = address.partition(":")
        return f"{workchain}:{hex_part[:4]}…{hex_part[-4:]}"
    return f"{full[:6]}…{full[-4:]}"


def friendly(address: str, wallet: bool) -> str:
    """The form people see in wallet apps and explorers: UQ… for a wallet, EQ… for a contract
    or an address whose kind is not known (TEP-2; users recognise wallets as UQ…, not 0:…)."""
    try:
        return to_friendly(address.lower(), bounceable=not wallet)
    except ValueError:
        return address


def _letters(n: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    out = ""
    n += 1
    while n:
        n, rest = divmod(n - 1, 26)
        out = chr(ord("A") + rest) + out
    return out


def _get(result: dict, path: tuple[str, ...]):
    value = result
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


class Labels:
    def __init__(self) -> None:
        self._by_address: dict[str, str] = {}
        self._by_label: dict[str, str] = {}
        self._roles: dict[str, str] = {}  # address -> what it is (ADR-0071), from the tool's `roles`
        self._wallets: set[str] = set()  # addresses the roles module called a wallet
        self._results = 0
        self._letters = 0

    def label(self, address: str) -> str | None:
        return self._by_address.get(address.lower())

    def _set(self, address: str, label: str) -> None:
        key = address.lower()
        if key not in self._by_address:
            self._by_address[key] = label
            self._by_label[label] = address

    def add(self, result: dict, roles: tuple = ROLES) -> None:
        """Give every address in a tool result a label; the owner's text is skipped.
        roles: places in this tool's result that have a role name (NFT history by default)."""
        self._results += 1
        suffix = "" if self._results == 1 else f" {self._results}"
        for path, name in roles:
            value = _get(result, path)
            if path == ("owner", "address") and result.get("burned"):
                name = "Адрес сожжения"  # a burned NFT has no owner; «у 0:0000…0000 (владелец)» misled
            if isinstance(value, str) and _ADDRESS_RE.fullmatch(value):
                self._set(value, name + suffix)
                self._by_label.setdefault(name + suffix, value)  # a second role of the same address is an alias
        roles = result.get("roles")
        for role, addresses in (roles.items() if isinstance(roles, dict) else ()):
            for address in addresses if isinstance(addresses, list) else ():
                if isinstance(address, str):
                    self._roles.setdefault(address.lower(), role)
                    if role == WALLET_TEXT:
                        self._wallets.add(address.lower())
        for text in _strings(result):
            for address in _ADDRESS_RE.findall(text):
                if address.endswith(":" + "0" * 64) and self.label(address) is None:
                    self._set(address, "Адрес сожжения")  # the zero address: sending there is burning
                if self.label(address) is None:
                    self._set(address, f"{LETTER_PREFIX} {_letters(self._letters)}")
                    self._letters += 1

    def apply(self, result: dict) -> dict:
        """A copy of the result for the model: every labelled address becomes [label]."""
        def swap(text: str) -> str:
            return _ADDRESS_RE.sub(lambda m: f"[{self.label(m.group())}]" if self.label(m.group()) else m.group(), text)

        def walk(value):
            if isinstance(value, dict):
                return {k: (v if k == "untrusted" else walk(v)) for k, v in value.items()}
            if isinstance(value, list):
                return [walk(v) for v in value]
            return swap(value) if isinstance(value, str) else value

        return walk(copy.deepcopy(result))

    def render(self, text: str) -> tuple[str, list[str]]:
        """[Адрес A] -> «0:1111…1111 (адрес A)». Unknown labels are left as written and returned."""
        unknown: list[str] = []

        def put(match: re.Match) -> str:
            name = match.group(1)
            address = self._by_label.get(name)
            if address is None:
                unknown.append(name)
                return match.group()
            # «у 0:e7dd…1c65 (владелец)» reads in any case; «у Владелец (…)» did not
            return f"{self.short(address)} ({name[0].lower() + name[1:] if name != 'NFT' else name})"

        return LABEL_RE.sub(put, text), list(dict.fromkeys(unknown))

    def short(self, address: str) -> str:
        return short(address, address.lower() in self._wallets)

    def legend(self, *texts: str) -> list[str]:
        """Full addresses for copying, in the form people see (UQ…/EQ…); with texts given, only the labels
        they mention. Aliases are listed only when mentioned, so one address is not printed twice for nothing."""
        used = {m.group(1) for text in texts for m in LABEL_RE.finditer(text)} if texts else None
        main = set(self._by_address.values())
        return [f"{label} = {friendly(address, address.lower() in self._wallets)}"
                + (f" — {self._roles[address.lower()]}" if address.lower() in self._roles else "")
                for label, address in self._by_label.items()
                if (used is None and label in main) or (used is not None and label in used)]

    def tag(self, address: str | None) -> str:
        """For the fact card: «[Владелец] 0:bbbb…bbbb»."""
        if not address:
            return "—"
        name = self.label(address)
        return f"[{name}] {self.short(address)}" if name else self.short(address)


def _strings(value) -> list[str]:
    """Every string in a tool result except the owner's text, in order."""
    if isinstance(value, dict):
        return [s for k, v in value.items() if k != "untrusted" for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []
