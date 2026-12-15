---
name: ton-paper-trader
description: Multi-channel Shadow Mode paper-trading loop on live TON mainnet (fixed sales, auctions with max_bid, unlisted P2P swaps/offers, exit/repricing, and L1/L2 SQLite journal) with zero real funds at risk.
version: 1.1.0
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [TON, PaperTrading, ShadowMode, Journal, Auctions]
    related_skills: [ton-gift-hunter, ton-offer-safety]
---

# TON Shadow Mode Paper Trader

Run realistic, multi-channel paper trading on live TON mainnet data to test strategies, validate honest PnL, and build evidence-backed L2 lessons **before** any real execution tools exist.

## Portfolio Risk Rules
- **Single-trade cap:** `<= 30%` of virtual equity per position (includes `entry + fees`).
- **Single-collection cap:** `<= 40%` of virtual equity in one collection (diversify!).
- **Free cash reserve:** keep `>= 25%` virtual cash free for sudden snipes or auction opportunities.
- **Cheap flips welcome:** gifts in the `2–10 GRAM` range are great if net profit after exit fee + `~0.25 GRAM` round-trip TON gas is `>= +0.5 GRAM` and net ROI `>= +15%`.
- **Token efficiency:** ALWAYS call `ton_check_offer` and `ton_nft_history` with `response_format="concise"` (use `"detailed"` only if a specific field is missing).

## Step 1 — Load State & Past Experience
1. Call `paper_portfolio_report` to check virtual available GRAM, open positions, collection exposure, and realized PnL.
2. Call `paper_get_lessons` and obey all `validated` lessons (and respect `hypothesis` lessons unless explicitly testing a counter-hypothesis with stated reason).

## Step 2 — Re-Check Open Paper Positions First (Honest Exit Validation)
For each open position in `paper_portfolio_report`:
1. Inspect live on-chain state via `ton_check_offer(..., response_format="concise")` and/or `ton_nft_history(..., response_format="concise")`:
   - **Fixed `buy` position:**
     - Was the listing bought by someone else right after our entry, or later resold? Record real observed resale price as `outcome="sold"` if resold, or `outcome="cancelled"` if bought before our simulated entry / delisted without sale.
     - If still sitting unsold, compare current live trait floor & `supply_pressure_pct`: note whether it stays open, needs repricing (exit target trimmed slightly below 2nd peer), or hits a time-stop (`mark_to_market`).
   - **Auction `bid` position:**
     - If `end_time` has passed: check `ton_nft_history` for the final on-chain winning price! If `winning_price > our max_bid` → close as `outcome="outbid"` (`actual_fee_gram=0`, releasing reserved cash). If `winning_price <= our max_bid` → note simulated win (`bid_won` or keep open with exit target).
   - **Unlisted `make_offer` / `swap` position:**
     - Check whether the holder sold/moved the NFT or whether the offer would have expired (`expired` / `offer_rejected`).

## Step 3 — Multi-Channel Discovery & Root-Cause Audit
Follow `/ton-gift-hunter` and `/ton-offer-safety` across **all 3 channels** (as cash reserve allows):
1. **Fixed-price sales:** `ton_market_search(scope="underpriced", deal_kind="sale", max_price_gram=..., limit=10)` — check both cheap (`2–10 GRAM`) and mid-tier candidates.
2. **Auctions:** `ton_market_search(scope="underpriced", deal_kind="auction", max_price_gram=..., limit=10)` — verify live `end_time`, `min_next_bid`, and compute a strict `max_bid`.
3. **Unlisted P2P / direct offers:** find an attractive unlisted gift on an active wallet (`ton_gift_search(order="not_on_sale")` or `ton_market_search(scope="holders")`), inspect owner via `ton_trader_profile` to pick their native marketplace (`Mena`, `Getgems`, `Marketapp`) and check cost basis via `ton_nft_history`.

For every candidate audited:
- Diagnose **why** the price looks cheap (root-cause liquidity: `listing_age_days`, `supply_pressure_pct`, real sales history, cross-marketplace gap between Getgems and Fragment). Never reject blindly on age alone, and never buy solely on a thin `symbol` floor with `< 5` peers and zero real sales.
- Plan **exit strategy upfront**: realistic `target_exit_gram` slightly below the 2nd cheapest peer (not median), best exit marketplace (e.g., buy on Getgems → resell on Fragment), and exit fee + gas.

## Step 4 — Record Structured L1 Decisions
Call `paper_record_decision` for EVERY audited candidate (pass or reject):
- **Fixed purchase:** `action="buy"`, `offer_checked=true`, exact `entry_gram`, `est_fee_gram`, realistic `target_exit_gram`, full `asset_address` & `contract_address`, exit plan in `thesis`.
- **Auction bid plan:** `action="bid"`, `entry_gram=<hard max_bid>`, `offer_checked=true`, `target_exit_gram`, `end_time` + current bid + `max_bid` math in `thesis`.
- **Unlisted P2P swap / offer:** `action="swap"` or `"make_offer"`, target marketplace from `ton_trader_profile`, cost basis, and (if holder never used Mena) concise non-spam encrypted-comment draft in `thesis`.
- **Rejected candidate:** `action="skip"` with concrete root-cause `signals` and `thesis`.

## Step 5 — Distill L2 Lessons (No Self-Contradictions!)
Only add/update an L2 lesson (`paper_add_lesson`) when evidence across L1 records supports a crisp, non-contradictory rule (`confidence="hypothesis"`, upgrade to `"validated"` only after 2+ supporting closed L1 records).

## Final Report Format
Keep the owner update structured and factual (with full `UQ…`/`EQ…` addresses copied verbatim from tool cards):
- Virtual bankroll, available cash, reserved cash, realized PnL.
- Open positions re-checked / closed (with real on-chain status).
- New decisions across channels (`buy`, `bid` with `max_bid`, `swap`/`make_offer`, `skip`).
- Any new or updated L2 lesson.
