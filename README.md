# mena-agent

**Deterministic read-only TON blockchain analyst, Telegram Gifts floor index, and Shadow Mode MCP core.**

Built as the analytical backbone for [Mena](https://github.com/menabarter) P2P swaps and personal AI trading agents (such as [Hermes Agent](https://github.com/NousResearch/hermes-agent)).

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Read-Only Chain](https://img.shields.io/badge/blockchain-strictly%20read--only-brightgreen.svg)](#security--design-principles)
[![Tests](https://img.shields.io/badge/unit%20tests-626%2B%20passing-success.svg)](#testing--verification)
[![Golden NFTs](https://img.shields.io/badge/golden%20dataset-101%2F101-success.svg)](#testing--verification)

---

## Why mena-agent?

LLMs are notoriously unreliable at blockchain math, contract verification, and address handling: they hallucinate prices, misread open-source contract clones as official marketplaces, truncate addresses, and fall for prompt injections hidden in NFT metadata.

`mena-agent` enforces a strict split: **Python code fetches, decodes, counts, and verifies; the LLM only explains and reasons over verified facts.**

- **Strictly read-only on TON:** zero private keys, zero transaction signing, zero sending.
- **100% Toncenter v3 + local SQLite:** no paid third-party marketplace APIs required.
- **Zero-guesswork contract decoding:** reads raw TVM storage BoCs (`pytoniq-core`) directly instead of trusting unverified UI claims.
- **Prompt-injection isolation:** every untrusted on-chain text field (NFT names, descriptions, transfer comments, jetton metadata) is sanitized and quarantined from factual fields.
- **Full-population Telegram Gifts index:** all **126 gift collections** (~1.7M gifts, ~200k active listings) indexed locally in SQLite with **sub-second on-demand incremental refresh** (`TTL = 60s`) — no cron required.

---

## Architecture

```mermaid
flowchart LR
    TON["TON Mainnet<br/>(Toncenter v3 API)"] --> Fetch["Data Collectors &<br/>BoC Decoders"]
    SQLite[("Local SQLite Index<br/>126 Gift Collections<br/>On-Demand TTL 60s")] --> Fetch
    Registry["Verified Registry<br/>(marketplaces, codes,<br/>collections, jettons)"] --> Core["Deterministic Detectors<br/>& Valuation Engine"]
    Fetch --> Core
    Core --> Cards["Fact Cards &<br/>Concise JSON"]
    Cards --> MCP["Zero-Dep MCP Server<br/>(stdio JSON-RPC 2.0)"]
    Journal[("Paper Trading Journal<br/>L1 Decisions + L2 Lessons")] <--> MCP
    MCP --> Hermes["Hermes Agent /<br/>Any MCP Client"]
    Cards --> Agent["Built-in CLI Agent"]
```

---

## Capabilities

### 8 Read-Only TON Tools
- **`ton_nft_history`** — complete NFT provenance, confirmed sales (GRAM & jettons), wash-trade/circular-ownership detection, NFT trap detection, active listing decoding (`fixprice_sale`, `gift_v1`, `Teleitem`), and instant multi-level gift price guides.
- **`ton_wallets`** — wallet balances, TON/jetton/NFT holdings, and counterparties.
- **`ton_trader_profile`** — trader PnL, buy/sell history, marketplace preferences, and flipping behavior.
- **`ton_gift_search`** — trait & pattern search (`repdigit`, `palindrome`, `round`, `low_number`, `monochrome`, `ultra_rare_combo`) across 126 Telegram Gift collections with live prices (including unflagged `gift_v1` sales), price filters, and owner liveness filtering.
- **`ton_jetton`** — jetton master verification, mintability/admin-burn status, holder concentration, and STON.fi / DeDust DEX liquidity & prices.
- **`ton_check_offer`** — deep safety & fair-value audit of any deal (escrow, fixed-price sale, auction, `NftOffer`, `NftSwap`, bundle sale, collection offer, or Teleitem listing), including SBT/ownership checks, foreign supervisor/fee-wallet alerts, and multi-level floor vs. last-sale valuation.
- **`ton_portfolio`** — unified wallet valuation across GRAM, jettons, and NFTs/gifts using the local floor index.
- **`ton_market_search`** — collection-wide scanner for active listings, recent deals, and unlisted holders.

### 6 Shadow Mode Paper-Trading MCP Tools
- **`paper_portfolio_report`** — inspect simulated bankroll (exact integer nanoTON), conservative Mark-to-Market equity, open positions, strategy A/B leaderboard (`N >= 15` statistical significance), and stale Time-Stop holdings.
- **`paper_record_decision`** — record `L1` trade decisions (`buy`, `bid`, `watch_auction`, `make_offer`, `collection_bid`, `swap`, `list_for_sale`, `sell_offer`, `skip`) behind an atomic Policy Engine (`30%`/`40%`/max-2/`25%`) and CaMeL live-check provenance guard.
- **`paper_close_position`** — close a paper position (or convert won auction / filled collection bid into held `buy`) and compute exact realized PnL.
- **`paper_list_decisions`** — query L1 decisions by status, action, strategy, collection, or ID (with optional full thesis).
- **`paper_add_lesson`** — record or update `L2` distilled trading lessons linked back to concrete closed `L1` decision IDs (with OWASP ASI06 prompt-injection guard).
- **`paper_get_lessons`** — read active `L2` lessons filtered by category and collection.

---

## Supported Marketplaces & Contracts

Marketplace identity is **never** inferred from open-source bytecode alone (ADR-0009); every contract is verified by both `code_hash` and on-chain storage data (fee wallet, supervisor, or factory):

- **Mena** — `SwapEscrowV2` (`2.0.0-beta`), `SwapEscrow` (`2.0.0-stage2`), `SwapEscrowNosup` (`1.0.0-beta`).
- **Fragment / Telegram Gifts** — `Teleitem` (`usernames`, `numbers`, `gifts_v1`, `gifts_v2` auctions & Buy Now) and Telegram Gifts fixed-price sale `NftFixedSale gift_v1` (`0x474d0001` / `0x474d0002`, 2% fee to Fragment Gifts treasury).
- **Getgems** — `NftFixPriceSale` (`v2`–`v4r1`), `NftAuction` (`v1`–`v4r1`), `NftOffer` (`v1`–`v1r3_2026`), `NftSwap` (`v1`), `CollectionOffer` (`v1`).
- **Marketapp** — `NftFixPriceSale`, `NftBundleSale` (`v1`), P2P `Swap` (`v1` / `v2`).

---

## Quick Start

### 1. Install
Requires **Python 3.10+**.

```bash
git clone https://github.com/goufon/mena-agent.git
cd mena-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Configure Environment
Copy `.env.example` to `.env` and add your keys:

```bash
cp .env.example .env
```

- `TONCENTER_API_KEY` — free Toncenter v3 key (10 req/s; works at 1 req/s without a key).
- LLM provider key (only needed if running the built-in CLI agent or evals).

### 3. Build / Refresh the Local Telegram Gifts Index
```bash
# Sync gift traits across all 126 Telegram Gift collections
.venv/bin/python scripts/sync_gifts.py --quick

# Build full active-listings & true-floor index (one-time per collection, resumable)
.venv/bin/python scripts/sync_listings.py --only "Money Pots" --models

# Fast incremental refresh (~0.5s per hot collection; also runs automatically on demand with 60s TTL)
.venv/bin/python scripts/sync_listings.py --quick
```

### 4. Run as an MCP Server (Hermes Agent, Claude Desktop, Cursor, etc.)
```bash
# Full MCP server (8 TON tools + 6 paper-trading journal tools)
.venv/bin/python -m mena_agent.mcp

# Strict read-only mode (8 TON tools only, no journal writes)
.venv/bin/python -m mena_agent.mcp --readonly-only
```

See [hermes/README.md](hermes/README.md) for full Hermes Agent integration and the 3 bundled trading skills (`ton-offer-safety`, `ton-gift-hunter`, `ton-paper-trader`).

### 5. Run Standalone CLI Tools
```bash
.venv/bin/python -m mena_agent.tools.nft_history <NFT_ADDRESS>
.venv/bin/python -m mena_agent.tools.offer <CONTRACT_ADDRESS>
```

---

## Security & Design Principles

- **No Custody, No Execution:** `mena-agent` has no wallet keys and cannot sign or broadcast transactions.
- **Deterministic Math:** all prices, fees, PnL, ratios (`vs_collection`), and counts are computed in exact integer/Fraction arithmetic in Python.
- **Honest Valuation:** gift floor guides always exclude the evaluated NFT itself (`excludes_self: true`) and report all levels (`combo_peers`, `model_floor`, `backdrop_floor`, `symbol_floor`, `collection_floor`, `dominant_driver`) rather than presenting a narrow slice as a collection floor.
- **Broken Contract Rejection:** malformed or uninitialized sale contracts (`addr_none` fields) are strictly rejected so dust contracts cannot poison market floors.

See [SECURITY.md](SECURITY.md) for the full threat model, MCP trust boundaries, and private vulnerability reporting.

---

## Testing & Verification

```bash
# Unit test suite (pure, offline, ~1.5s)
.venv/bin/pytest -q

# Repository hygiene & secret guard
.venv/bin/python scripts/check_repo_hygiene.py

# Frozen 101-NFT golden regression dataset
.venv/bin/python scripts/dataset_check.py
```

- **Unit tests:** 626+ passing.
- **Golden dataset:** 101/101 exact matches against verified on-chain ground truth.
- **LLM eval (`pass^3`):** 99/99 across 3 consecutive attempts (33 cases, 0 dangerous / 0 minor / 0 infra errors).

---

## Project Structure

- `mena_agent/chain/` — Toncenter v3 translators and pure TVM BoC decoders (`sale_data`, `escrow_data`, `fragment_data`, `auction_data`, `offer_data`, `marketapp_data`, `getgems_swap_data`).
- `mena_agent/detectors/` — pure deterministic detectors (`accounts`, `collection`, `deals`, `marketplace`, `nft_deals`, `roles`, `signals`).
- `mena_agent/registry/` — human-verified registries (`contract_codes.json`, `marketplaces.json`, `collections.json`, `jettons.json`, `exchanges.json`, `gift_gateways.json`).
- `mena_agent/tools/` — the 8 TON tools (`nft_history`, `wallet`, `gifts`, `jetton`, `offer`, `portfolio`, `market`).
- `mena_agent/mcp/` — zero-dependency stdio MCP server.
- `mena_agent/journal/` — Shadow Mode two-level SQLite paper-trading journal (`L1` + `L2`).
- `hermes/` — Hermes Agent config example and editable `SKILL.md` playbooks.
- `scripts/` — sync utilities (`sync_gifts.py`, `sync_listings.py`), hygiene guard, dataset checks, and eval runners.

---

## Contributing

Contributions, bug reports, and registry additions are welcome — please see [CONTRIBUTING.md](CONTRIBUTING.md) for branch naming, Conventional Commits, PR checklists, and verification requirements.

## License

[MIT](LICENSE)
