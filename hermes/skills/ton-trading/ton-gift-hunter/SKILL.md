---
name: ton-gift-hunter
description: Three-channel discovery of undervalued TON Telegram gifts and NFTs across fixed-price sales, live auctions (with strict max_bid planning), and unlisted active wallets (P2P swaps/offers).
version: 1.1.0
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [TON, Gifts, NFT, Discovery, Auctions]
    related_skills: [ton-offer-safety, ton-paper-trader]
---

# TON Gift & NFT Three-Channel Discovery

Scan fixed-price listings, auctions, and unlisted wallets on the TON blockchain using strictly read-only tools.

## Channel 1 — Underpriced Fixed-Price Sales (Including Cheap High-ROI Flips)
1. **Whole-market anomaly scan across all 122 Telegram Gift collections:**
   - Call `ton_market_search(scope="underpriced", deal_kind="sale", max_price_gram=<budget>, driver="auto", limit=10)` (or pass a specific `collection`).
   - Automatically refreshes stale indexed collections before scanning and computes peer floors across **all** priced listings (fixed sales + auctions), filtering out whale-walls (`distinct >= 4`).
   - **Do NOT skip cheap collections/gifts (`2–10 GRAM`):** any net-positive PnL after marketplace fees AND TON network gas (~`0.25 GRAM` round-trip) is worthwhile (e.g., `>= +0.5 GRAM` net profit and `>= +15%` net ROI).
   - **Mandatory live re-check:** ALWAYS verify top candidates live via `ton_check_offer(address="<contract>", response_format="concise")` before any decision.
2. **Fresh market feed / specific collection:**
   - Call `ton_market_search(scope="deals", deal_kind="all")` (or `collection="<Name>"`) to see **actual recent sales velocity & which marketplaces buyers use**.
   - Call `ton_market_search(scope="listings", collection="<Collection Name>")` or `ton_gift_search(collections=["<Name>"], order="on_sale", pattern="<pattern>")` for targeted trait/pattern hunts.

## Channel 2 — Auctions (Deep Discounts with Strict `max_bid`)
1. Call `ton_market_search(scope="underpriced", deal_kind="auction", max_auction_hours=72, max_price_gram=<budget>, driver="auto", limit=10)` to focus on auctions ending within 72h (avoid locking capital in 4–12 month Fragment auctions; widen `max_auction_hours` only if nothing ends soon).
2. Inspect top auction candidates live via `ton_check_offer(address="<nft>", response_format="concise")` (for Fragment Teleitem auctions, pass the **NFT** address!).
3. Check `end_time`, `last_bid_gram`, `min_bid_gram`, `min_step`, `max_bid_gram` (buyout), and all 4 floor levels.
4. Calculate a **hard ceiling `max_bid`** BEFORE bidding:
   - `max_bid = conservative_exit_gram * (1 - exit_fee_pct) - 0.25_gas - min_target_profit`
   - Never chase above `max_bid`.

## Channel 3 — Unlisted Assets on Active Wallets (P2P Swaps & Direct Offers)
Many rare or mispriced gifts sit on wallets and are **not** listed on marketplaces:
1. Find active holders of unlisted gifts/NFTs:
   - `ton_gift_search(collections=["<Collection Name>"], order="not_on_sale", pattern="<pattern>", owner_active_days=14)` (shows owners + historical purchase price)
   - or `ton_market_search(scope="holders", collection="<Collection Name>", owner_active_days=30, min_nfts_in_collection=1)`.
2. Inspect the holder via `ton_trader_profile(address="<wallet>")` and the gift via `ton_nft_history(address="<nft>", response_format="concise")`:
   - Check which marketplaces the holder actually trusts (`Mena`, `Getgems`, `Marketapp`, `Fragment`) and their cost basis (`last_sale_gram`).
   - Pick the best outreach channel:
     - Holder uses **Mena** → plan `swap` on Mena (lowest fee: `0.1 GRAM`).
     - Holder uses **Getgems / Marketapp** → plan `make_offer` or `swap` on their preferred marketplace.
     - Holder has never used Mena/Getgems offers → draft a short, polite, non-spam on-chain encrypted comment with a ready swap/offer link (Shadow Mode: record the draft in `thesis`, never send transactions).

## Root-Cause Liquidity Discipline (No Shallow Heuristics)
- Never reject a gift *solely* because `listing_age_days` is high, and never buy *solely* because a narrow `symbol` floor with `< 5` peers looks high.
- Always diagnose **why** a listing sits unsold using on-chain facts:
  - `supply_pressure_pct` (`on_sale / total` for collection and driver trait),
  - real sales history in `ton_nft_history` (no wash-trading),
  - cross-marketplace liquidity gap (e.g., forgotten cheap listing on Getgems while active buyers trade on Fragment = potential cross-market arbitrage vs. dead collection with zero deals anywhere).
- Pass every interesting candidate to `/ton-offer-safety` before logging any paper trade.
