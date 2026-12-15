---
name: ton-paper-trader
description: Shadow Mode paper-trading loop on live TON mainnet using read-only TON tools and the local L1/L2 SQLite journal with zero real funds at risk.
version: 1.0.0
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [TON, PaperTrading, ShadowMode, Journal]
    related_skills: [ton-gift-hunter, ton-offer-safety]
---

# TON Shadow Mode Paper Trader

Run realistic paper trading on live TON mainnet data to test strategies, measure honest PnL, and build validated L2 trading lessons **before** any real execution tools exist.

## Step 1 — Load State & Past Experience
1. Call `paper_portfolio_report` to check virtual available GRAM, open positions, and current realized PnL.
2. Call `paper_get_lessons` (optionally filtered by target collection) and obey all `validated` lessons.

## Step 2 — Re-Check Open Paper Positions First
For each open position in `paper_portfolio_report`:
1. Inspect its current live state via `ton_check_offer` (if a contract was tracked) and/or `ton_nft_history` (to see if the item sold to someone else or changed owner).
2. Decide whether to keep it open or close it with `paper_close_position`:
   - If the listing was bought by another buyer before our simulated entry, close as `cancelled` (`actual_fee_gram=0`).
   - If a simulated `buy` target is now verifiable against comparable live sales / floor after fees, close as `sold` or `mark_to_market` with exact observed GRAM exit price and realistic marketplace fee + royalty.
   - If a simulated `make_offer` would reasonably have expired without acceptance, close as `expired`.

## Step 3 — Discover & Audit New Candidates
1. Follow `/ton-gift-hunter` to find 2–3 concrete candidates: start with `ton_market_search(scope="underpriced", max_price_gram=<up to 30% of available GRAM>, driver="auto", limit=10)` to scan all 122 Telegram Gift collections instantly, or scan unlisted active holders when targeting offers.
2. Follow `/ton-offer-safety` on every candidate: call `ton_check_offer` on the candidate's `contract` address (live on-chain check + auto-refresh of that collection's floor) and `ton_nft_history` on the `nft` address to check real sales liquidity and wash-trading signals.
3. Never open a position if `ton_check_offer` shows the listing is already sold/cancelled, if fees+royalties erase the edge, if the trait has zero real sales history to support the asking premium, or if virtual cash in `paper_portfolio_report` is insufficient.

## Step 4 — Record Structured L1 Decision
Call `paper_record_decision` for every audited candidate:
- **Pass candidate:** `action="buy"` / `"make_offer"` / `"swap"`, `offer_checked=true`, exact `entry_gram`, realistic `est_fee_gram`, `target_exit_gram`, full `asset_address` / `contract_address`, and concise data-backed `thesis`.
- **Rejected candidate (red flag or bad risk/reward):** `action="skip"`, `entry_gram`, `signals=[...]`, and concise `thesis` explaining why it was rejected. Recording skips builds valuable negative examples.

## Step 5 — Distill L2 Lessons
Whenever a closed position reveals a repeatable insight (overestimating liquidity on hidden-price gifts, underestimating royalty, spotting wash-trade traps, identifying fast-moving patterns):
1. Call `paper_add_lesson` with `category`, clear actionable `rule`, `evidence_ids=[<L1 IDs>]`, and `confidence="hypothesis"` (upgrade to `"validated"` only after 2+ supporting closed L1 records).

## Final Report Format
Keep the owner update concise (max 6 bullets):
- Virtual bankroll, available cash, realized PnL, open count.
- Open positions checked / closed (with exact GRAM PnL).
- New paper decisions or skips logged (with full `UQ…`/`EQ…` addresses).
- Any new or updated L2 lesson.
