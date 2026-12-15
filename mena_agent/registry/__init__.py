"""Our registries of verified contracts (collections, marketplaces).

Data lives in JSON files next to this module. Code compares addresses
against them; the model only receives the result and the trusted name
from the registry. The agent never edits these files — a human does,
through a commit.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from functools import cache, lru_cache
from importlib import resources

from mena_agent.ton.address import normalize


@dataclass(frozen=True)
class CollectionEntry:
    address: str
    name: str
    primary_market: str | None
    source: str
    gift: bool = False  # a Telegram gift collection (deployed by Fragment Gift Minter, spec 05)
    alias: str | None = None  # the name of one gift: "Plush Pepe" for "Plush Pepes"


@dataclass(frozen=True)
class EscrowCode:
    code_hash: str
    marketplace: str
    confirmed: bool
    name: str | None = None  # program name in the marketplace's own repository
    version: str | None = None
    supervised: bool = False  # the deal names a supervisor that can take everything
    data_layout: str | None = "mena"  # how to read fee wallet / supervisor from its data; None: unknown, not read


@dataclass(frozen=True)
class Supervisor:
    """Address with emergency powers in a marketplace's escrows (can take all assets)."""

    address: str
    marketplace: str
    confirmed: bool


@dataclass(frozen=True)
class FeeWallet:
    """Where a marketplace takes its fee when an NFT is listed (nft_put_on_sale)."""

    address: str
    marketplace: str
    confirmed: bool
    likely: bool = False  # not confirmed, but strong evidence: said as «вероятно …, не подтверждено» (owner 2026-11-11)


@dataclass(frozen=True)
class ContractCode:
    """What program a contract runs — not whose it is (open code is reused)."""

    code_hash: str
    type: str  # fixprice_sale | auction | offer | factory | escrow
    family: str
    name: str
    version: str
    source: str
    confirmed: bool


@dataclass(frozen=True)
class Factory:
    """A marketplace contract that deploys sale contracts (listing_address)."""

    address: str
    marketplace: str
    confirmed: bool


@dataclass(frozen=True)
class Exchange:
    """A custodial service (exchange): thousands of people deposit and withdraw through it."""

    address: str
    name: str
    source: str
    confirmed: bool


@dataclass(frozen=True)
class JettonEntry:
    """A jetton from Tonkeeper's open list (ton-assets): a third-party list, not our check."""

    address: str
    name: str
    symbol: str


@dataclass(frozen=True)
class Launchpad:
    """A bonding-curve launchpad: its jettons are made by one of its factories with one of its codes."""

    name: str
    factories: frozenset[str]
    master_codes: frozenset[str]
    get_method: str | None
    layout: str | None
    content_hosts: tuple[str, ...]
    confirmed: bool
    checked: str


# Cyrillic and Greek letters that look like Latin ones: a fake «USDТ» must still match «USDT» (review 2026-11-20)
_LOOK_ALIKES = str.maketrans("АВЕКМНОРСТУХаеорсухіјѕΑΒΕΖΗΙΚΜΝΟΡΤΥΧον₮", "ABEKMHOPCTYXaeopcyxijsABEZHIKMNOPTYXovT")


@lru_cache(maxsize=16384)
def _name_key(text: str) -> str:
    """Compare names by how they look: NFKC (full-width -> normal), no invisible characters, look-alikes folded,
    one kind of apostrophe (the gift registry writes ’, people type ')."""
    text = unicodedata.normalize("NFKC", text).replace("’", "'").replace("`", "'")
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "Cc"))
    return " ".join(text.translate(_LOOK_ALIKES).casefold().split())


@dataclass(frozen=True)
class Registry:
    collections: dict[str, CollectionEntry]
    escrow_codes: dict[str, EscrowCode]
    fee_wallets: dict[str, FeeWallet] = field(default_factory=dict)
    contract_codes: dict[str, ContractCode] = field(default_factory=dict)
    factories: dict[str, Factory] = field(default_factory=dict)
    supervisors: dict[str, Supervisor] = field(default_factory=dict)
    contract_only_codes: frozenset[str] = frozenset()  # a contract, not a wallet; nothing more is said
    gift_gateways: dict[str, str] = field(default_factory=dict)  # confirmed Telegram gift gateways -> name (ADR-0070)
    exchanges: dict[str, Exchange] = field(default_factory=dict)  # ADR-0068: Tonkeeper custodians, owner approves the list
    jettons: dict[str, JettonEntry] = field(default_factory=dict)  # spec 06: Tonkeeper's list
    launchpads: tuple[Launchpad, ...] = ()
    jetton_wallet_codes: dict[str, int] = field(default_factory=dict)  # common wallet code -> listed jettons using it

    def jettons_by_name(self, text: str | None) -> list[JettonEntry]:
        """Listed jettons whose name or symbol equals the text (case and ₮/T ignored)."""
        wanted = _name_key(text or "")
        if not wanted:
            return []
        return [j for j in self.jettons.values() if wanted in (_name_key(j.name), _name_key(j.symbol))]

    def launchpad_by_code(self, code_hash: str | None) -> Launchpad | None:
        return next((p for p in self.launchpads if code_hash in p.master_codes), None)

    def collection(self, address: str | None) -> CollectionEntry | None:
        return self.collections.get(address) if address else None

    def collection_by_name(self, name: str | None) -> CollectionEntry | None:
        """By the collection's name or the name of one of its gifts; case, spaces and the kind of
        apostrophe do not matter (the registry writes ’, people type ')."""
        if not name:
            return None
        wanted = _name_key(name)
        return next((c for c in self.collections.values()
                     if wanted in (_name_key(c.name), _name_key(c.alias or ""))), None)

    def gift_collections(self) -> list[CollectionEntry]:
        return [c for c in self.collections.values() if c.gift]



def _read(name: str) -> dict:
    return json.loads(resources.files(__package__).joinpath(name).read_text(encoding="utf-8"))


@cache
def load() -> Registry:
    collections = {}
    for item in _read("collections.json")["collections"]:
        address = normalize(item["address"])
        collections[address] = CollectionEntry(address, item["name"], item.get("primary_market"), item["source"],
                                               bool(item.get("gift")), item.get("alias"))
    escrow_codes = {}
    for market in _read("marketplaces.json")["marketplaces"]:
        for code in market.get("escrow_code_hashes", []):
            escrow_codes[code["code_hash"]] = EscrowCode(
                code["code_hash"], market["name"], bool(code["confirmed"]),
                code.get("name"), code.get("version"), bool(code.get("supervised", False)),
                code.get("data_layout", "mena"),
            )
    fee_wallets = {}
    for market in _read("marketplaces.json")["marketplaces"]:
        for wallet in market.get("fee_wallets", []):
            address = normalize(wallet["address"])
            fee_wallets[address] = FeeWallet(address, market["name"], bool(wallet["confirmed"]), bool(wallet.get("likely")))
    supervisors = {}
    for market in _read("marketplaces.json")["marketplaces"]:
        for s in market.get("supervisors", []):
            address = normalize(s["address"])
            supervisors[address] = Supervisor(address, market["name"], bool(s["confirmed"]))
    factories = {}
    for market in _read("marketplaces.json")["marketplaces"]:
        for f in market.get("factories", []):
            address = normalize(f["address"])
            factories[address] = Factory(address, market["name"], bool(f["confirmed"]))
    contract_codes = {}
    for c in _read("contract_codes.json")["codes"]:
        contract_codes[c["code_hash"]] = ContractCode(
            c["code_hash"], c["type"], c["family"], c["name"], c["version"], c["source"], bool(c["confirmed"])
        )
    contract_only = frozenset(c["code_hash"] for c in _read("contract_only_codes.json")["codes"])
    gateways = {normalize(g["address"]): g["name"] for g in _read("gift_gateways.json")["gateways"] if g["confirmed"]}
    exchanges = {}
    for e in _read("exchanges.json")["exchanges"]:
        address = normalize(e["address"])
        exchanges[address] = Exchange(address, e["name"], e["source"], bool(e["confirmed"]))
    jettons = {}
    for j in _read("jettons.json")["jettons"]:
        address = normalize(j["address"])
        jettons[address] = JettonEntry(address, j["name"], j["symbol"])
    launchpads = tuple(
        Launchpad(p["name"], frozenset(normalize(f) for f in p["factories"]), frozenset(p["master_codes"]),
                  p.get("get_method"), p.get("layout"), tuple(p.get("content_hosts") or ()), bool(p["confirmed"]),
                  p["checked"])
        for p in _read("launchpads.json")["launchpads"])
    wallet_codes = {c["code_hash"]: int(c["jettons"]) for c in _read("jetton_wallet_codes.json")["codes"]}
    return Registry(collections, escrow_codes, fee_wallets, contract_codes, factories, supervisors, contract_only, gateways,
                    exchanges, jettons, launchpads, wallet_codes)
