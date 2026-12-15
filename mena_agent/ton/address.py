"""TON addresses: validation and normalization.

Two forms exist (docs: https://docs.ton.org/foundations/addresses/formats):
- raw: "<workchain>:<64 hex chars>" — no checksum;
- user-friendly: 48 chars of base64/base64url over 36 bytes
  (flags, workchain, 32-byte hash, CRC16) — a typo breaks the CRC.

Inside the project every address is the canonical raw form in lower case:
one address has one string, so addresses can be compared as strings.
User-friendly form is only for input (CRC catches typos) and for output
shown to people.
"""

from __future__ import annotations

import base64
import binascii
import re

BASECHAIN = 0
MASTERCHAIN = -1

_RAW_RE = re.compile(r"^(-?\d+):([0-9a-fA-F]{64})$")
_FRIENDLY_RE = re.compile(r"^[A-Za-z0-9+/_-]{48}$")

_TAG_BOUNCEABLE = 0x11
_TAG_NON_BOUNCEABLE = 0x51
_TAG_TESTNET = 0x80


class AddressError(ValueError):
    """The string is not a usable TON address. The message is safe to show to the model."""


def crc16(data: bytes) -> bytes:
    """CRC16-XMODEM, as used in user-friendly TON addresses."""
    reg = 0
    for byte in data:
        reg ^= byte << 8
        for _ in range(8):
            reg = ((reg << 1) ^ 0x1021) if reg & 0x8000 else (reg << 1)
            reg &= 0xFFFF
    return reg.to_bytes(2, "big")


def normalize(address: str, *, workchains: tuple[int, ...] = (BASECHAIN,)) -> str:
    """Return the canonical raw form ("0:<hex lower>") or raise AddressError.

    Rejects garbage, wrong CRC, testnet addresses and workchains not in
    `workchains` (NFTs and wallets we analyze live in basechain).
    """
    if not isinstance(address, str):
        raise AddressError("address must be a string")
    text = address.strip()
    if not text:
        raise AddressError("address is empty")

    raw = _RAW_RE.match(text)
    if raw:
        workchain, account = int(raw.group(1)), raw.group(2).lower()
    elif _FRIENDLY_RE.match(text):
        workchain, account = _parse_friendly(text)
    else:
        raise AddressError("not a TON address: expected raw '0:<64 hex>' or 48-char user-friendly form")

    if workchain not in workchains:
        raise AddressError(f"workchain {workchain} is not supported here (expected {workchains})")
    return f"{workchain}:{account}"


def _parse_friendly(text: str) -> tuple[int, str]:
    # base64url uses "-_", standard base64 uses "+/"; one address may not mix them.
    if any(c in text for c in "-_") and any(c in text for c in "+/"):
        raise AddressError("address mixes base64 and base64url alphabets")
    try:
        data = base64.urlsafe_b64decode(text.replace("+", "-").replace("/", "_"))
    except (binascii.Error, ValueError) as exc:
        raise AddressError("address is not valid base64") from exc
    if len(data) != 36:
        raise AddressError("user-friendly address must decode to 36 bytes")
    if crc16(data[:34]) != data[34:]:
        raise AddressError("checksum (CRC16) does not match: the address is distorted")

    tag = data[0]
    if tag & _TAG_TESTNET:
        raise AddressError("testnet address: only mainnet is supported")
    if tag not in (_TAG_BOUNCEABLE, _TAG_NON_BOUNCEABLE):
        raise AddressError("unknown address flags")
    workchain = int.from_bytes(data[1:2], "big", signed=True)
    return workchain, data[2:34].hex()


def to_friendly(raw: str, *, bounceable: bool = True) -> str:
    """User-friendly base64url form of a normalized raw address (for output to people)."""
    workchain, account = raw.split(":")
    body = bytes([_TAG_BOUNCEABLE if bounceable else _TAG_NON_BOUNCEABLE])
    body += int(workchain).to_bytes(1, "big", signed=True) + bytes.fromhex(account)
    return base64.urlsafe_b64encode(body + crc16(body)).decode()


def same(a: str | None, b: str | None) -> bool:
    """Compare two addresses in any form; None never equals anything."""
    if not a or not b:
        return False
    return normalize(a, workchains=(BASECHAIN, MASTERCHAIN)) == normalize(b, workchains=(BASECHAIN, MASTERCHAIN))
