---
name: ton-gift-hunter
description: Two-channel discovery of undervalued TON Telegram gifts and NFTs across marketplaces (listings/deals) and unlisted active wallets (holders/patterns).
version: 1.0.0
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [TON, Gifts, NFT, Discovery]
    related_skills: [ton-offer-safety, ton-paper-trader]
---

# TON Gift & NFT Two-Channel Discovery

Scan both active marketplaces and unlisted wallets on the TON blockchain using read-only tools.

## Channel 1 — Active Marketplaces (Getgems, Marketapp, Fragment, Mena)
1. **Fast whole-market anomaly scan across all 122 Telegram Gift collections (start here!):**
   - Call `ton_market_search(scope="underpriced", max_price_gram=<budget>, driver="auto", limit=10)` (optionally narrow to one `collection`).
   - Runs locally in ~0.3s across ~120k fixed-price listings (auctions excluded by default, whale-walls filtered out), ranking items strictly by discount vs. the **2nd cheapest peer** (`next_lowest_gram`) in the same `model`, `backdrop`, or `collection`.
   - **Mandatory live re-check:** the index can be minutes/hours old — ALWAYS inspect top candidates live via `ton_check_offer(address="<contract>")` (which auto-refreshes that collection within 60s TTL) before treating the listing as still open or accurately priced.
2. **Fresh market feed (live newly deployed deals):**
   - Call `ton_market_search(scope="deals", deal_kind="all")` (or `"swap"` / `"sale"` / `"auction"`) to spot newly deployed sales, auctions, and P2P swaps.
3. **Specific collection listings:**
   - Call `ton_market_search(scope="listings", collection="<Collection Name>")` (optionally filter by `marketplace`, `min_price_gram`, `max_price_gram`).
4. **Gift collection by traits or collector patterns:**
   - Call `ton_gift_search(collections=["<Collection Name>"], order="on_sale", pattern="<pattern>", max_price_gram=...)` where `pattern` is one of `pretty_number`, `low_number`, `repdigit`, `palindrome`, `monochrome`.

## Channel 2 — Unlisted Assets on Active Wallets (Whole-Chain Discovery)
Many underpriced rare gifts sit on wallets and are **not** listed on marketplaces:
1. For Telegram gifts with rare numbers/combos:
   - Call `ton_gift_search(collections=["<Collection Name>"], order="not_on_sale", pattern="<pattern>", owner_active_days=14)` to find active owners and see their historical `purchase` price (`куплен за X GRAM`).
2. For any NFT collection:
   - Call `ton_market_search(scope="holders", collection="<Collection Name>", owner_active_days=30, min_nfts_in_collection=1)` to find live wallets with balance and recent activity.
3. Optional wallet context:
   - Use `ton_trader_profile` to check whether a holder actively trades (and on which marketplace they prefer to deal) before targeting them with a paper `make_offer` or `swap`.

## Strict Valuation Discipline
- **Never mistake subset/slice minimum price for the full collection floor:**
  - `ton_gift_search` returns `subset_min_price_gram` (only for the filtered subset, often with hidden prices on other items).
  - `ton_market_search` returns `slice_min_price_gram` (only for the scanned slice).
- Always check how many items actually have a visible GRAM price (`priced_on_sale` vs `on_sale_total`) and how many gifts are currently inside Telegram (`in_telegram`).
- Before treating a past sale as fair market value, verify via `ton_nft_history` that there is no wash-trading / circular ownership signal.
- Pass every interesting candidate to `/ton-offer-safety` before logging any paper trade.
