# Coin Sizing (small reserve, part B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [x]`) syntax.

**Goal:** Prepared coins hold what an offer needs plus a small cushion, instead of 15% (buys) and about 65% (sells) too much.

**Architecture:** Every CAT size already derives from one market price. In thin markets sells are posted from the outside ask, not that midpoint, so sizing uses the equivalent sell-side mid (`thin_market_side_mid`). The value is recorded per token when Coin Prep starts and read by every size user, so a rival offer appearing or leaving never re-labels or rebuilds coins.

**Spec:** `docs/superpowers/specs/2026-12-28-small-reserve-design.md`, part B and its 28 December amendment.

## Global Constraints

- Prices and amounts are `Decimal`; coin amounts are integer mojos.
- DB access only through `database.py`; logging only through `slog`/`log_event`.
- Updating must not change targets for coins already prepared: with no recorded price and no buy padding setting, sizes are exactly as today.
- Bidding against other bots, spreads and the position limit do not change.

## Review Focus

- Bot stopped, so no live edge: use the recent saved ask, else the midpoint.
- Ask rises after prep: coins stay valid, no rebuild.
- Ask falls past the cushion: the sell is posted smaller, not skipped.
- Token switched: another token's recorded price is never used.
- Quote approved, then price moves: the worker and the record use one price.

---

### Task 1: One sell sizing price

**Files:** Create `src/catalyst/coin_sizing.py`; test `tests/test_coin_sizing.py`.

**Produces:**
- `current_sell_sizing_mid(asset_id: str, mid: Decimal | None) -> Decimal | None`: the sell-side mid from the latest saved GREEN/AMBER bid and ask no older than the saved-price limit, when `THIN_MARKET_MODE` is on; otherwise `mid`.
- `record_sell_sizing_mid(asset_id: str, price) -> bool` and `recorded_sell_sizing_mid(asset_id: str) -> Decimal | None` (`bot_settings` key `sell_sizing_mid:<asset>`; `None` when thin-market mode is off).
- `prep_headroom_pct(side: str) -> Decimal`: `COIN_PREP_BUY_HEADROOM_PCT` for buys when set, otherwise `COIN_PREP_HEADROOM_PCT`.

- [x] Failing tests, then code, then commit.

### Task 2: Every size user reads it

**Files:** `coin_manager.py`, `coin_prep_fee_runtime.py`, `blueprints/coin_prep.py`, `database.py`.

- Coin Prep launch (page and bot) and the fee quote use `current_sell_sizing_mid`; launch records the price it passes as `--live-price`.
- `get_tier_sizes_mojos_from_cfg(is_cat=True)` and `get_target_cat_coin_size` prefer the recorded price after `_CLI_LIVE_PRICE`.
- [x] Test: worker, fee quote, classifier, top-up and drift check give the same target for every sell tier; moving the ask changes none of them.

### Task 3: Buys get their own padding

**Files:** `config.py`, `coin_manager.py`, `coin_prep_economics.py`, `coin_prep_fee_runtime.py`, `coin_prep_worker.py`, `blueprints/coin_prep.py`, `database.py`.

- `COIN_PREP_BUY_HEADROOM_PCT`: unset by default, 0-100. Part C saves 2.
- [x] Test: unset gives today's sizes; 2 changes only XCH targets, in all users alike.

### Task 4: Post a smaller sell when the price falls past the cushion

**Files:** `offer_manager.py`; test `tests/test_sell_shrink_to_coin.py`.

- `_SELL_SHRINK_MIN_FRACTION` 0.80 -> 0.50 (approved 28 December).
- [x] Test: a coin covering 74% of the sell is used; one covering 49% is not.

### Task 5: The page shows the same sizes

**Files:** `bot_gui.html`, the status route that supplies its price; test in `tests/e2e/`.

- [x] Browser test: the preview equals the backend for a thin market and for a separate buy padding.

### Task 6: Full suite and browser tests at low priority, fresh reviewer, pull request
