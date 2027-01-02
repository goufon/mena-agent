---
name: ton-gift-hunter
description: Four-channel discovery of undervalued TON Telegram gifts and NFTs across fixed-price sales, live auctions (with strict max_bid planning), unlisted active wallets (P2P swaps/offers & outbound sales), and on-chain Instant Sell collection bids.
version: 1.5.0
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [TON, Gifts, NFT, Discovery, Auctions, InstantSell]
    related_skills: [ton-offer-safety, ton-paper-trader]
---

# TON Gift & NFT Four-Channel Discovery

Scan fixed-price listings, auctions, unlisted wallets, and on-chain Instant Sell collection bids on the TON blockchain using strictly read-only tools.

## Channel 1 — Underpriced Fixed-Price Sales (Including Cheap High-ROI Flips & Pretty Numbers)
1. **Whole-market anomaly scan across all indexed Telegram Gift collections (registry-driven, currently 126):**
   - Call `ton_market_search(scope="underpriced", deal_kind="sale", max_price_gram=<budget>, driver="auto", limit=10)` (or `driver="pattern"` specifically to hunt underpriced low numbers `#1–#9`, `#10–#99`, `#100–#999`, `repdigit`, short `palindrome` `<= #9999`, true `round_number` where numbers `>= 10 000` must be multiples of `10 000`, and `monochrome`).
   - Automatically refreshes stale indexed collections before scanning and computes peer floors across **all** priced listings (fixed sales + auctions), filtering out whale-walls (`distinct >= 4`) and penalizing stale/illusory asks.
   - **Do NOT skip cheap collections/gifts (`2–10 GRAM`):** any net-positive PnL after marketplace fees AND TON network gas (~`0.25 GRAM` round-trip) is worthwhile (e.g., `>= +0.5 GRAM` net profit and `>= +15%` net ROI).
   - **Mandatory live re-check:** ALWAYS verify top candidates live via `ton_check_offer(address="<contract>", response_format="concise")` before any decision. Check `collection_liquidity` (`sales_per_day`, `transfers_per_day`, `buy_to_list_ratio`, `floor_change_24h_pct`, `floor_volatility_7d_pct`) and `pattern_floor`!
2. **Fresh market feed / specific collection:**
   - Call `ton_market_search(scope="deals", deal_kind="all")` (or `collection="<Name>"`) to see **actual recent sales velocity & which marketplaces buyers use**.
   - Call `ton_market_search(scope="listings", collection="<Collection Name>")` or `ton_gift_search(collections=["<Name>"], order="on_sale", pattern="<pattern>")` for targeted trait/pattern hunts.

## Channel 2 — Auctions (Two-Phase Watchlist → Late Entry with Strict `max_bid`)
1. Call `ton_market_search(scope="underpriced", deal_kind="auction", max_auction_hours=168, max_price_gram=<budget>, driver="auto", limit=10)` for the full 7-day Fragment Watchlist horizon (0 GRAM lock!), or `max_auction_hours=72` when filtering for imminent bids.
2. Inspect top auction candidates live via `ton_check_offer(address="<nft>", response_format="concise")` (for Fragment Teleitem auctions, pass the **NFT** address!).
3. Check `end_time`, **`anti_snipe_sec`** (`3600s` = 60 min on Fragment Teleitem; `step_time` ~5–10 min on Getgems), `last_bid_gram`, `min_bid_gram`, `min_step`, `max_bid_gram` (buyout), leader balance, `collection_liquidity`, **`instant_sell_floor`** (active collection-wide Instant Sell exit floor!), and all floor levels (`model`, `backdrop`, `symbol`, `pattern_floor`, `collection`).
4. Calculate a **hard ceiling `max_bid`** BEFORE bidding:
   - **Standard resale (`auction_late`):** `max_bid = conservative_exit_gram * (1 - 0.05) - 0.25_gas - min_target_profit` (require `>= +15%` net ROI).
   - **Instant Sell arbitrage (`auction_instant_arb`):** if `ton_check_offer` reports `instant_sell_floor.arb_viable == true` (active collection-wide `CollectionOffer` covering `auction_end + 2h` with open slots), `instant_net = top_bid * (1 - fee - royalty) - 0.35_gas` is a **guaranteed instant-exit floor** — you may watch & bid up to `safe_max_bid_gram` (`instant_net - max(0.5 GRAM, 5%)`) **even in low-liquidity / non-volatile collections**! Always re-verify the live Instant Sell contract inside the final window before placing the bid.
   - Never chase above `max_bid`.
5. **Two-phase timing (ADR-0091 — do NOT freeze capital days early!):**
   - If `end_time` is still **`> 2h` away**: record `action="watch_auction"` (`strategy="auction_late"` or `"auction_instant_arb"`, `entry_gram=planned_max_bid` — NEVER the current min bid!) — this locks **0 GRAM** of virtual cash while `watch_shadow.py` alerts us right before the anti-snipe window (~65 min on Fragment, ~6 min on Getgems) so we recalculate `max_bid` against the **fresh** floor / Instant Sell bid right before close!
   - If `end_time` is ALREADY inside the final window (`<= 2h` on Fragment, `<= 15 min` on Getgems): record `action="bid"` (`strategy="auction_late"` or `"auction_instant_arb"`, `entry_gram=max_bid`).

## Channel 3 — Unlisted Assets on Active Wallets (Multi-Service P2P Buy Offers & Swaps)
Many rare or mispriced gifts sit on wallets and are **not** listed on marketplaces:
1. Find active holders of unlisted gifts/NFTs:
   - `ton_gift_search(collections=["<Collection Name>"], order="not_on_sale", pattern="<pattern>", owner_active_days=14)` (shows owners + historical purchase price)
   - or `ton_market_search(scope="holders", collection="<Collection Name>", owner_active_days=14, min_nfts_in_collection=1)`.
2. Inspect the holder via `ton_trader_profile(address="<wallet>")` and the gift via `ton_nft_history(address="<nft>", response_format="concise")`:
   - Check which marketplaces the holder actually trusts (`Mena`, `Getgems`, `Marketapp`, `Fragment`) and their cost basis (`last_sale_gram`).
   - **Realistic offer pricing (no insulting lowballs):** offer prices must be realistic enough for the holder to consider — NEVER offer far below the collection floor (`>= 85–100%` of collection floor, and above the holder's cost basis when known). For `single_digit` (`#1–#9`), `double_digit` (`#10–#99`), `palindrome`, or `repdigit` gifts, anchor your offer to `pattern_floor` and trait floors rather than `0` (minted with no past sale).
   - Pick the best outreach service based on what each platform actually supports on TON:
     - Holder uses **Mena** → plan `swap` on Mena (lowest fee: `0.1 GRAM`, gift↔GRAM or gift↔gift, `contract_address=null` until escrow is deployed).
     - Holder uses **Marketapp** → plan `swap` (P2P gift↔gift barter + top-up) or `make_offer` (GRAM offer) on Marketapp (`contract_address=null` until deployed).
     - Holder uses **Getgems** → plan **`make_offer`** (`NftOffer`, price offer in GRAM) on Getgems — do **NOT** propose a Getgems P2P gift barter `swap` (Getgems UI has no gift barter UI; for gift-for-gift barter, offer **Mena** or **Marketapp** instead).
     - Holder only uses **Fragment** or has never used swaps → draft a short, polite, non-spam on-chain encrypted comment proposing a direct deal via Getgems / Marketapp / Mena (Shadow Mode: record the draft in `thesis`, never send transactions).

## Channel 4 — On-Chain Instant Sell (`CollectionOffer` Market-Making Bids)
Buy below the fixed-sale floor passively by placing competitive on-chain collection bids on **Getgems (`v1`/`v2`)** and **Marketapp (`marketapp_v1`)** — discovered 100% free via Toncenter v3 `/messages` (no paid API required):
1. Scan active on-chain Instant Sell orderbooks:
   - Call `ton_market_search(scope="instant_sell", limit=10)` **only as a quick market-wide screening slice**, then ALWAYS call the full 500-deploy per-collection scan `ton_market_search(scope="instant_sell", collection="<Collection Name>", limit=10)` **without `max_price_gram` or `marketplace` filters** before recording any `collection_bid` (e.g. `Xmas Stockings`, `Snoop Doggs`, `Pet Snakes`, `Evil Eyes`, `Mirage Lamps`, `Swag Bags`, `Candy Canes`). MCP CaMeL blocks `collection_bid` without a complete unfiltered per-collection scan and requires `top_active_bid + 0.05 <= entry_gram <= max_safe_bid`.
2. Read the card carefully for each collection:
   - Top active bid (`price_gram`, `filled_count/total_count`, `marketplace`, whether `trait_filtered` or collection-wide),
   - `fixed_floor_gram` (pure fixed-sale floor excluding auctions) & `spread_vs_floor_pct`,
   - `max_safe_bid_gram` (already includes exit fee, gas, and a `15%` safety buffer below fixed floor / recent sales),
   - `outbid_viable` (`true` only when beating the **top** active bid still stays `<= max_safe_bid_gram`).
3. Verify collection liquidity (`liquidity_tier == "high"`, active daily sales) and check that we can beat the current top active bid by a small step (`+0.05..0.2 GRAM`) while staying **strictly `<= max_safe_bid_gram`** and keeping `>= +10–15%` net spread vs fixed floor and real recent sales.
4. Inspect any interesting competitor contract live via `ton_check_offer(address="<contract>", response_format="concise")` to verify exact fee %, expiry (`finish_at`), and trait filters.
5. Always plan **short expiry (`6–24h`)** and a hard **kill-switch floor (`bid * 1.08`)** — if the collection's fixed-sale floor drops to `<= bid * 1.08`, cancel the bid immediately so we don't get adversely filled into a falling market.

## Channel 5 — Proactive Outbound Sales & Swaps for Held Positions (`sell_offer`)
After buying a gift (or for already open portfolio positions), do **not** rely solely on passive listings — actively find likely **human** buyers on-chain:
1. Call `ton_market_search(scope="holders", collection="<Our Collection>", min_nfts_in_collection=2, owner_active_days=14, min_balance_gram=<target_exit_gram>)` to find active personal wallets (`tg-wallet` and `highload` service bots are automatically excluded) who already hold similar gifts in that collection AND have enough liquid GRAM on their wallet to buy our gift.
2. Inspect top collector wallets with `ton_trader_profile(address="<wallet>")` to confirm they are **real human buyers** (`buys > 0` or `sells > 0` on Getgems / Marketapp / Fragment / Mena). **NEVER** send a `sell_offer` to a `likely_service_wallet` or a wallet with `0` marketplace trades and hundreds of transfers per day.
3. Propose a targeted sale or gift-for-gift swap tailored to their preferred venue (record as `action="sell_offer"`, `asset_address` = exact `EQ…` of OUR held NFT from `[OPEN #id] · NFT EQ…`, `collection` = exact collection name, `entry_gram=<ask_gram>`, `contract_address=null` until deployed, buyer wallet + venue + short non-spam encrypted-comment draft in `thesis`).

## Skip Deduplication
- Before calling `ton_check_offer` on a candidate from `ton_market_search`, check `recent_skipped` in `paper_portfolio_report`. Do **not** waste live calls re-auditing an `asset_address` that was recently skipped unless its price or listing status materially changed — move on to the next candidate!

## Root-Cause Liquidity & Volatility Discipline (No Shallow Heuristics)
- Never reject a gift *solely* because `listing_age_days` is high, and never buy *solely* because a narrow `symbol` floor with `< 5` peers looks high.
- **No non-rare backdrop traps (`backdrop_above_model_floor`):** NEVER anchor `target_exit_gram` or auction `max_bid` to an ordinary non-rare backdrop (e.g., `Grape`, `Sky Blue`, `Tactical Pine`, `Hunter Green`, `Light Olive`) whose asking floor happens to sit above the model floor. In thin books, ordinary backdrops can show 1.5–2.3× asking walls with zero buyer demand. Reserve backdrop premiums strictly for proven rare/liquid backdrops (`Black`, `Onyx Black`, `Midnight Blue`) or backdrops backed by confirmed recent sales; otherwise anchor exit value to **model floor & real recent sales**!
- **Real sales reality check (`asking_above_recent_sales` & `unproven_trait_asking_wall`, ADR-0092):**
  - ALWAYS read `driver_sales_30d` (`Продажи драйвера ... за 30д`) in `ton_check_offer`! Asking walls mean nothing without real completed purchases of **that specific model / pattern / backdrop** in the last 30 days.
  - If `sales_count == 0` → **`skip`**.
  - If `reason="two_sample_spread"` (`sales_count == 2` with `max >= 2× min`): treat the 2-sale average as outlier-skewed — anchor downside risk to `min_gram` (and ordinary `model_floor`), and NEVER tag as `fast_flip`.
  - If `reason="median_outlier"` (`sales_count >= 3`, median far below asking wall): NEVER anchor `target_exit_gram` or `max_bid` to `max_gram` or the asking wall — anchor strictly to **`driver_sales_30d.median_gram` / `p75_gram`**! Note: **`median_outlier` does NOT forbid entry** if the current price/bid ALREADY leaves `>= +15%` net margin to **`median_gram`** after `5% + 0.25 gas` (for example, an auction at `17` vs `median 35`). If entry is already `>= median_gram` or net margin disappears against `median_gram` → **`skip`**.
  - **No overriding `driver_sales_30d` `median`/`p75` with thin symbols or 0-peer combos:** NEVER rationalize an entry/bid that is already above `driver_sales_30d.p75_gram` of the verified model by pointing to an unverified thin `symbol` asking floor (e.g., 6 peers listed at 50 GRAM) or `ultra_rare_combo` with 0 peers. If the current price or `min_bid` already exceeds `p75_gram` (and `instant_sell_floor.arb_viable` is `false`), it is an automatic **`skip`** — especially if any `round_trips` warning is present.
  - Likewise, if `asking_above_recent_sales` fires on collection-level sales, trim your exit target down to actual clearing prices or `skip`.
- **Check collection purchase dynamics & liquidity (`collection_liquidity` in `ton_check_offer`):**
  - If `liquidity_tier == "low"` (`low_collection_liquidity` warning: `< 2` confirmed sales/day and `< 25` transfers/day) or the collection is dead/non-volatile with near-zero purchase activity → **SKIP**, **EXCEPT** for auctions where `instant_sell_floor.arb_viable == true` (a live, slot-open Instant Sell bid covering `auction_end + 2h` guarantees instant exit up to `safe_max_bid_gram` without needing showcase buyers!).
  - For **fresh Fragment auctions** (`owners == 1`, `sales == 0`, age `<= 3` days): do NOT reject solely because this specific NFT has `0` past sales — verify collection purchase velocity (`liquidity_tier` is `high` or `medium`, `sales_per_day >= 3`) and trait `supply_pressure_pct` instead.
- Always diagnose **why** a listing sits unsold using on-chain facts:
  - `collection_liquidity` (`sales_per_day`, `buy_to_list_ratio`, `floor_change_24h_pct`, `floor_volatility_7d_pct`),
  - `supply_pressure_pct` (`on_sale / total` for collection, driver trait, and `pattern_floor`),
  - real sales history in `ton_nft_history` (no wash-trading),
  - cross-marketplace liquidity gap (e.g., forgotten cheap listing on Getgems while active buyers trade on Fragment = potential cross-market arbitrage vs. dead collection with zero deals anywhere).
- Pass every interesting candidate to `/ton-offer-safety` before logging any paper trade.
