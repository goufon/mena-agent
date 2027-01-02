---
name: ton-paper-trader
description: Multi-channel Shadow Mode paper-trading loop on live TON mainnet (fixed sales, auctions with max_bid, unlisted P2P swaps/offers, on-chain Instant Sell collection bids with kill-switch, and L1/L2 SQLite journal) with zero real funds at risk.
version: 1.4.0
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [TON, PaperTrading, ShadowMode, Journal, Auctions, InstantSell]
    related_skills: [ton-gift-hunter, ton-offer-safety]
---

# TON Shadow Mode Paper Trader

Run realistic, multi-channel paper trading on live TON mainnet data to test strategies, validate honest PnL, and build evidence-backed L2 lessons **before** any real execution tools exist.

## Portfolio Risk Rules & Multi-Strategy A/B Lab (ADR-0091)
- **Tag every trade with `strategy`** so `paper_portfolio_report` and `/stats` compare real `PnL`, `win-rate`, and `ROI/day`:
  - `fast_flip` — liquid fixed-sale snipes & `change_price` drops with **fast 1–3d turnover (`+15–35%` target, priced below the 2nd peer at a real discount so it sells quickly)**; markdown after **3d**, hard Time-Stop **7d**. Do NOT tag a `+60%+` hold or a rare pattern (`palindrome`/`repdigit`/`#1–#99`) with `+40%+` target as `fast_flip` — MCP validation will reject it; use `rare_hold`!
  - `rare_hold` — rare combos (`Black`/`Onyx Black`/`monochrome`), rare models (`~0.5–2%` rarity), & rare mint numbers (`#1–#99`, `palindrome`, `repdigit`; `+35–100%+` target; markdown **7d**, Time-Stop **21d**).
  - `auction_late` — two-phase auctions (`watch_auction` when `> 2h` left on Fragment / `> 15m` on Getgems with zero cash lock → `bid` in the final anti-snipe window: `~65 min` on Fragment, `~6 min` on Getgems; Time-Stop **7d** once won). Because `watch_auction` locks `0 GRAM`, scan up to `max_auction_hours=168` (full 7-day Fragment cycle) for Watchlist!
  - `auction_instant_arb` — **auction → Instant Sell instant arbitrage (`0 GRAM` lock in Watchlist, Time-Stop 1–2d once won):** when `ton_check_offer` shows `instant_sell_floor.arb_viable == true` (active collection-wide Instant Sell bid covers `auction_end + 2h`, has remaining slots, and `instant_net` after `fee + royalty + 0.35 gas` beats the current bid with `>= +0.5 GRAM / +5%`), you MAY watch and bid up to `safe_max_bid_gram` **even in low-liquidity / non-volatile collections**! Always re-verify the live Instant Sell contract inside the final anti-snipe window before bidding.
  - `instant_sell` — on-chain `collection_bid` with `kill-switch` (`bid * 1.08`; Time-Stop **7d** once filled).
  - `p2p_arb` — unlisted `make_offer` / `swap` & outbound `sell_offer` (Time-Stop **14d**).
- **Exact exit fees (NEVER confuse entry fee with resale exit fee!):** `ton_check_offer` shows the *current purchase* contract fee (which can be `0–2%`), but when estimating net profit and `est_fee_gram` for resale, ALWAYS compute `est_fee_gram = round(0.05 * target_exit_gram + 0.25, 3)` (**5% of `target_exit_gram`** on Fragment / Getgems / Marketapp + `0.25 GRAM` round-trip gas; `0.1 GRAM` flat on Mena — NEVER compute `5%` of `entry_gram`!).
- **Batch size & compact JSON hygiene for `paper_record_decision`:** record decisions in small batches (**1–2 calls per turn**) with a **short single-line factual `thesis` (`40–140` chars, no double quotes `"` or newlines)** and **omit unused `null` optional fields** (for `skip`, only `action`, `entry_gram`, `asset_address`, `collection`, `signals`, `thesis` are needed) so JSON tool payloads never break or bloat.
- **Hard code-enforced Policy Engine & CaMeL provenance (MCP server):**
  - `paper_record_decision` enforces single-trade cap `<= 30%` of equity (including `watch_auction` and `swap`), collection exposure `<= 40%` and max `2` open positions per canonical collection, and free cash reserve `>= 25%` atomically in SQLite.
  - Before recording `buy` / `bid` / `watch_auction` / `swap`, you MUST call `ton_check_offer` on that exact contract/NFT in the current session (and `ton_nft_history` for unlisted P2P `make_offer`). Before recording `collection_bid`, you MUST call the **full per-collection** `ton_market_search(scope="instant_sell", collection="<Name>")` (without `max_price_gram`) — a partial market-wide scan NEVER unlocks `collection_bid`, and MCP CaMeL rejects bids `<= top_active_bid_gram` or `> max_safe_bid_gram`. Any `critical` signal hard-blocks opening a trade (only `action="skip"` is allowed).
- **Cheap flips welcome:** gifts in the `2–10 GRAM` range are great if net profit after exit fee + `~0.25 GRAM` round-trip TON gas is `>= +0.5 GRAM` and net ROI `>= +15%`.
- **Token efficiency:** ALWAYS call `ton_check_offer` and `ton_nft_history` with `response_format="concise"` (use `"detailed"` only if a specific deep field is missing).
- **Honest Shadow Mode metrics:** `paper_portfolio_report` reports conservative **Mark-to-Market** equity (`unrealized_mtm_gram`, `mtm_equity_gram`) and marks strategy samples with `N < 15` as statistically insufficient (`мало данных`). Monitor emits `SYNTHETIC_EXIT_REACHED` from three strict evidence-backed sources: (a) `collection_floor` (liquid collection fixed floor `>= target_exit`), (b) `trait_floor_confirmed` (liquid collection where `model`, rare `backdrop`, or strict `pattern` has `>= 2` fixed-sale peers [`>= 3` for patterns] with 2nd-cheapest `>= target_exit`, our entry fixed listing is NOT still sitting unsold below `target_exit`, AND confirmed 30d sales have `>= 3` sales, `median >= target_exit`, and at least one real post-entry sale `>= target_exit` strictly after acquisition), and (c) `instant_sell_bid` (live funded collection-wide Instant Sell bid with open slots and `>= 15m` left, immediately profitable for `auction_instant_arb` or matching `target_net` for other buys — close with exact `exit_gram` and contract `actual_fee_gram`, NOT `5% + 0.25`!).

## Step 1 — Load State & Past Experience
1. Call `paper_portfolio_report` (compact summary showing ALL open positions without truncation, strategy ranking, stale Time-Stop holdings, and `recent_skipped`) and `paper_get_lessons`.
2. If you need the full un-truncated `thesis` or filtered view of specific decisions (e.g. old `make_offer`s or a single `decision_id`), call `paper_list_decisions(status=..., action=..., strategy=..., decision_id=..., include_full_thesis=true)`.
3. Obey all `validated` lessons (and respect `hypothesis` lessons unless explicitly testing a counter-hypothesis with stated reason).

## Step 2 — Re-Check Open Paper Positions First (Honest Exit Validation)
For each open position in `paper_portfolio_report`:
1. Inspect live on-chain state via `ton_check_offer(..., response_format="concise")` and/or `ton_nft_history(..., response_format="concise")`:
   - **Fixed `buy` position:**
     - Was the listing bought by someone else right after our entry, or later resold? Record real observed resale price as `outcome="sold"` if resold, or `outcome="cancelled"` if bought before our simulated entry / delisted without sale.
     - If monitor emitted `SYNTHETIC_EXIT_REACHED`: verify live market (or the live `instant_sell_contract` via `ton_check_offer` for `source="instant_sell_bid"`) and close honestly as `outcome="sold"` using `exit_gram` and exact `actual_fee_gram` (contract fee + gas for `instant_sell_bid`; `5% + 0.25` for `collection_floor` / `trait_floor_confirmed`).
     - If still sitting unsold, compare current live trait floor & `supply_pressure_pct`: note whether it stays open, needs repricing (exit target trimmed slightly below 2nd peer), or hits a time-stop (`mark_to_market`).
   - **Auction `bid` position:**
     - If `end_time` has passed: check `ton_nft_history` for the final on-chain winning price!
     - If `winning_price > our max_bid` → close as `outcome="outbid"` (`actual_fee_gram=0`, releasing reserved cash).
     - If `winning_price <= our max_bid` AND the NFT has **not** been resold yet → call `paper_close_position(decision_id=..., outcome="bid_won", actual_entry_gram=<winning_price>, exit_gram=null)` — this converts the open `bid` into an open held `buy` at actual winning price and returns unused `max_bid - actual_entry_gram` to free cash (NEVER pass `winning_price` into `exit_gram`, or it would book a fake loss!).
     - If already won AND resold on-chain → pass both `actual_entry_gram=<winning_price>` and `exit_gram=<resale_price>`.
   - **Unlisted `make_offer` / `swap` position:**
     - Check whether the holder sold/moved the NFT or whether the offer would have expired (`expired` / `offer_rejected`).
   - **Instant Sell `collection_bid` position:**
     - Check the collection's current live fixed-sale floor and Instant Sell book (`ton_market_search(scope="instant_sell", collection="<Name>")`).
     - **Kill-switch:** if the collection's fixed-sale floor dropped to `<= our bid * 1.08`, close immediately as `outcome="cancelled"` (`actual_fee_gram=0`) to avoid adverse selection!
     - If filled on-chain (a seller dumped into our bid price) and not resold yet → call `paper_close_position(decision_id=..., outcome="filled", actual_entry_gram=<bid_price>, exit_gram=null)` to convert into an open held `buy` (NEVER pass entry price into `exit_gram`!).
     - If the `6–24h` window elapsed without fill → close as `outcome="expired"` (`actual_fee_gram=0`).

## Step 3 — Multi-Channel Discovery & Root-Cause Audit (Quota: 3 Buys + 3 Auctions + 3 P2P + 1–2 Instant Sell Bids)
Follow `/ton-gift-hunter` and `/ton-offer-safety` across **all 4 channels** (as cash reserve allows).
**Target per full hunt cycle:** aim to log **3 fixed buys (`buy`) + 3 auction bids (`bid`) + 3 P2P deals (`make_offer` / `swap` / `sell_offer`) + 1–2 Instant Sell collection bids (`collection_bid`)**.
- Whenever a candidate gets `skip`, log `action="skip"` with the concrete root-cause reason and **continue to the next candidate** in that channel (do NOT stop after 1–2 skips!).
- Skip any `asset_address` already listed in `recent_skipped` from `paper_portfolio_report` (unless its price/status changed) so you don't waste tool calls on previously rejected dead listings.
- **Never lower risk standards just to hit the quota:** if after auditing up to 6–8 candidates in a channel no more clean deals pass safety/liquidity checks, stop that channel and report the honest count.

Channels to cover:
1. **Fixed-price sales (target 3 `buy`):** `ton_market_search(scope="underpriced", deal_kind="sale", max_price_gram=..., driver="auto", limit=15)` and/or `driver="pattern"` for mispriced numbers (`#1–#9`, `#10–#99`, `#100–#999`, `repdigit`, `palindrome`, `monochrome`). Check both cheap (`2–10 GRAM`) and mid-tier candidates.
2. **Auctions (target 2–3 `watch_auction` or `bid`):** `ton_market_search(scope="underpriced", deal_kind="auction", max_auction_hours=168, max_price_gram=..., driver="auto", limit=15)` for two-phase Watchlist (`0 GRAM` cash lock!), or `max_auction_hours=72` for imminent bids — verify live `end_time`, `anti_snipe_sec`, `min_next_bid`, leader wallet, `collection_liquidity`, and compute a strict `max_bid` using the **5% resale exit fee**. Remember: on Fragment auctions, the leader's current bid is ALREADY escrowed in the contract (low remaining balance = weak competitor, NOT fake bid). For fresh primary/first-holder auctions (`sales == 0`, age `<= 3d`), evaluate collection sales velocity (`liquidity_tier` high/medium) instead of requiring prior resale of that exact token.
3. **P2P deals — unlisted buy offers/swaps AND proactive outbound sales (target 3 total across `make_offer` / `swap` / `sell_offer`):**
   - **Unlisted buys (`make_offer` / `swap`):** find active holders via `ton_gift_search(order="not_on_sale", owner_active_days=14)` or `ton_market_search(scope="holders", owner_active_days=14)`, check `ton_trader_profile` + `ton_nft_history`, pick the venue the holder actually uses (`Getgems` → `make_offer`, `Marketapp` → `make_offer` or `swap`, `Mena` → `swap`, `Fragment` → direct outreach comment).
   - **Proactive outbound sale (`sell_offer`):** for at least one open held position, find active collectors holding similar gifts in the same collection with sufficient balance via `ton_market_search(scope="holders", collection="<Name>", min_nfts_in_collection=2, owner_active_days=14, min_balance_gram=<target_exit>)`, verify venue preference via `ton_trader_profile`, and record `action="sell_offer"` (with buyer wallet, preferred venue, and non-spam encrypted-comment draft in `thesis`).
4. **On-chain Instant Sell (`collection_bid`, target 1–2 bids):** run `ton_market_search(scope="instant_sell")` only as a quick market-wide screening slice, then ALWAYS call the full 500-deploy per-collection scan `ton_market_search(scope="instant_sell", collection="<High-Liquidity Collection>")` (without `max_price_gram`) before placing any bid! Place a paper `collection_bid` ONLY when the full-book scan confirms `outbid_viable == true` and your bid sits strictly in `(top_active_bid_gram, max_safe_bid_gram]` with `>= +10–15%` spread vs fixed floor & recent sales. Always note `kill_switch = bid * 1.08` and short expiry (`6–24h`) in `thesis`.

For every candidate audited:
- Check **`collection_liquidity`** (purchase velocity `sales_per_day`, `buy_to_list_ratio`, `floor_change_24h_pct`, `floor_volatility_7d_pct`), **`pattern_floor`** (for low/pretty numbers and monochrome), and on auctions **`instant_sell_floor`**! **SKIP** gifts in dead/non-volatile collections with `low_collection_liquidity` (`< 2` sales/day and `< 25` transfers/day) **UNLESS** it is an auction with a confirmed live **`instant_sell_floor.arb_viable == true`** (guaranteed instant exit into an active collection bid!).
- **Avoid the non-rare backdrop trap (`backdrop_above_model_floor`):** NEVER compute `target_exit_gram` or auction `max_bid` from an ordinary non-rare backdrop floor (like `Fandango`, `Grape`, `Sky Blue`, `Tactical Pine`, `Hunter Green`) when it sits above the model floor (`ton_check_offer` now flags this explicitly as a `backdrop_above_model_floor` warning signal). Only proven rare backdrops (`Black`, `Onyx Black`, `Midnight Blue`) or confirmed recent sales justify a backdrop premium.
- **Verify per-trait 30-day actual sales (`driver_sales_30d` & `unproven_trait_asking_wall`, ADR-0092):** ALWAYS inspect `Продажи драйвера ... за 30д` in `ton_check_offer`!
  - **`sales_count == 0`:** asking wall is completely unproven → **`skip`**.
  - **`reason="two_sample_spread"` (`sales_count == 2` with `max >= 2× min`, e.g. `17.94` vs `149.99`):** the 2-sale "median" is just an outlier-skewed average! Anchor conservative risk to **`min_gram`** (and the ordinary `model_floor` as downside safety) — NEVER tag as `fast_flip`!
  - **`reason="median_outlier"` (`sales_count >= 3`, median far below asking wall):** NEVER anchor `target_exit_gram` or `max_bid` to `max_gram` or the asking wall — anchor strictly to **`median_gram` / `p75_gram`**. However, **`median_outlier` does NOT auto-ban entry when the current price/bid is ALREADY well below `median_gram`** (giving `>= +15%` net profit to `median_gram` after `5% + 0.25 gas`, e.g. auction at `17.4` vs `median 35.0` → valid `watch_auction`!). If entry is already `>= median_gram` without a rare combo → **`skip`**.
- **Risk transparency:** ALWAYS record every warning signal observed in `ton_check_offer` (including `paid_cycles`, `round_trips`, `new_wallet`) into `signals` and mention it honestly in `thesis`.
- Diagnose **why** the price looks cheap (root-cause liquidity: `listing_age_days`, `supply_pressure_pct`, real sales history vs asking wall `asking_above_recent_sales`, cross-marketplace gap between Getgems and Fragment). Never reject blindly on age alone, and never buy solely on a thin `symbol` floor with `< 5` peers and zero real sales.
- Plan **exit strategy upfront**: realistic `target_exit_gram` slightly below the 2nd cheapest peer (not median) AND sanity-checked against `recent_sale_median_gram` / `recent_sale_max_gram`, best exit marketplace (e.g., buy on Getgems → resell on Fragment), and exit fee + gas.

## Step 4 — Record Structured L1 Decisions
Call `paper_record_decision` for EVERY audited candidate (pass or reject — NEVER reject a checked candidate only in prose without calling `paper_record_decision(action="skip")`). ALWAYS pass a valid full `asset_address` (NFT address — or **collection address** for `collection_bid`), non-empty `collection`, and a factual `thesis` (`>= 15` chars; never placeholders like `"test"` or `"skip"`):
- **Fixed purchase:** `action="buy"`, `strategy="fast_flip"` or `"rare_hold"`, `offer_checked=true`, exact `entry_gram`, `est_fee_gram` (5% for Fragment/Getgems/Marketapp), realistic `target_exit_gram`, full `asset_address` & `contract_address`, `collection`, exit plan in `thesis`.
- **Auction bid / Watchlist plan:**
  - **CRITICAL:** `entry_gram` on `watch_auction` is ALWAYS your **hard ceiling `max_bid`** (strictly `< target_exit_gram`), NEVER the current minimum bid! If you set `entry_gram` to the current min bid, `watch_shadow.py` will prematurely auto-close the watchlist entry as `outbid` on the very next bid.
  - **Targets & fees (applies to BOTH `watch_auction` AND `bid`, including `watch_auction -> bid` promotion — NEVER omit `est_fee_gram` on `bid`, as promotion overwrites it!):**
    - For `auction_late` (regular resale): `est_fee_gram = round(0.05 * target_exit_gram + 0.25, 3)`.
    - For `auction_instant_arb`: ALWAYS set `target_exit_gram` to the **GROSS** `instant_sell_floor.top_bid_gram` (NEVER `instant_net_gram`!) and `est_fee_gram = round(top_bid_gram - instant_net_gram, 3)` so fees are never double-counted.
  - If `end_time > 2h` away → `action="watch_auction"`, `strategy="auction_late"` (or `"auction_instant_arb"` when backed by `instant_sell_floor.arb_viable == true`), `entry_gram=<planned max_bid>` (locks **0 GRAM** until final window!), `offer_checked=true`, `target_exit_gram`, `est_fee_gram`, full NFT address in `asset_address` & `contract_address`, `end_time` + `anti_snipe_sec` + `max_bid` math (and Instant Sell contract if `auction_instant_arb`) in `thesis`.
  - If inside final entry window (`<= 2h` Fragment / `<= 15m` Getgems) → `action="bid"`, `strategy="auction_late"` or `"auction_instant_arb"`, `entry_gram=<hard max_bid>`, `offer_checked=true`, `target_exit_gram`, `est_fee_gram`, full NFT address in `asset_address` & `contract_address`.
- **On-chain Instant Sell bid:** `action="collection_bid"`, `asset_address` = **collection's full address** copied verbatim from `Адреса полностью:` in the `ton_market_search` card (or raw `0:…` directly — NEVER manually convert hex addresses to `EQ…` in scripts!), `collection` = exact collection name, `marketplace` = `"Getgems"` or `"Marketapp"`, `entry_gram=<bid_gram in [top_active_bid + 0.05, max_safe_bid_gram], rounded cleanly to 2 decimals e.g. 5.73>`, `est_fee_gram`, `target_exit_gram=<conservative fixed-floor exit>`, omit `contract_address` until deployed, `offer_checked=true`, and include top active competing bid, `fixed_floor_gram`, `max_safe_bid_gram`, `kill_switch` (`bid * 1.08`), and expiry (`6–24h`) in `thesis`.
- **Unlisted P2P swap / offer:** `action="swap"` (Mena/Marketapp) or `"make_offer"` (Getgems/Marketapp), `collection`, realistic `entry_gram` (`>= 85–100%` collection floor; anchored to `pattern_floor` for rare numbers, never lowballed to `0` mint cost), `target_exit_gram`, omit `contract_address` until deployed (NEVER put the owner's wallet address in `contract_address`!), cost basis, and concise non-spam encrypted-comment draft in `thesis`.
- **Proactive outbound sale/swap on a held asset:** `action="sell_offer"`, `collection`, `asset_address` copied verbatim from our `[OPEN #id] · NFT EQ…` line (NEVER a buyer's NFT!), `entry_gram=<asking_gram>`, omit `contract_address` until deployed, `marketplace` = buyer's confirmed venue (`Getgems`/`Marketapp`/`Mena`/`Fragment`, only after verifying the buyer is a real human trader in `ton_trader_profile`, NEVER `likely_service_wallet`), buyer wallet + holdings + balance + non-spam encrypted-comment draft in `thesis` (does not reserve extra GRAM cash).
- **Rejected candidate:** `action="skip"` with full `asset_address`, `collection`, `marketplace`, concrete root-cause `signals` and `thesis`.

## Step 5 — Distill L2 Lessons (No Self-Contradictions!)
Only add/update an L2 lesson (`paper_add_lesson`) when evidence across L1 records supports a crisp, non-contradictory rule (`confidence="hypothesis"`, upgrade to `"validated"` only after 2+ supporting closed L1 records).

## Final Report Format
Keep the owner update structured and factual (with full `UQ…`/`EQ…` addresses copied verbatim from tool cards):
- Virtual bankroll, available cash, reserved cash, realized PnL.
- Open positions re-checked / closed (with real on-chain status).
- New decisions across channels (`buy`, `bid` with `max_bid`, `collection_bid` with `max_safe_bid` & kill-switch, `swap`/`make_offer`/`sell_offer`, `skip`).
- Any new or updated L2 lesson.
