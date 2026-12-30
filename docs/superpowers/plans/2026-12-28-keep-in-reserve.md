# Keep in Reserve (small reserve, part C) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Smart Settings puts all of each side's balance on offer except the share the operator keeps in reserve.

**Architecture:** Smart Settings still picks the offer counts, tier shape, spread and padding. One final pass, a pure function in a new module, then sets the sizes, spares and top-up pools for both sides, replacing what the many earlier budget passes left. It runs before the reply is built for the page.

**Spec:** `docs/superpowers/specs/2026-12-28-small-reserve-design.md`, part C. Needs parts A and B.

## Global Constraints

- "Keep in reserve": default 12%, allowed 5-50%, setting `KEEP_IN_RESERVE_PCT`.
- It covers spares (1 per tier per side), padding, fees and top-up fuel.
- Buys are padded 2% (`COIN_PREP_BUY_HEADROOM_PCT`), sells by the market-based 7-15%.
- The operator's own "do not touch" reserves come off first, as now.
- The position limit caps sizes and is never raised silently.
- Nothing changes until the operator runs Smart Settings and saves.
- Money is `Decimal`.

## Review Focus

- Few offers: four spares can cost more than the reserve, so sizes shrink until everything fits.
- Sell padding of 15% alone exceeds a 12% reserve: the page shows the real share, not 88%.
- One-sided modes: the unused side stays empty.
- Position limit below the balance: sizes stop at the limit and the page says so.
- A balance too small for the minimum offer: today's result is kept.

---

### Task 1: The filling calculation

**Files:** Create `src/catalyst/balance_fill.py`; test `tests/test_balance_fill.py`.

**Produces:** `fill_side(*, balance, fees, reserve_pct, padding_pct, counts, weights, cost_per_xch, limit_xch, min_offer_xch) -> SideFill | None` with `sizes`, `spares`, `topup`, `share_on_offer`, `limited_by` (`"reserve"`, `"coins"` or `"position_limit"`). `cost_per_xch` maps each tier to `(sum over its slots, largest slot)` of asset per XCH; it is 1 for buys.

- On offer is the smallest of: `balance x (1 - reserve)`; what fits once spares, padding, fees and one largest coin of top-up fuel are paid for; and the position limit.
- [ ] Tests for each limit, for prepared total plus top-up never exceeding the balance, and for 50/50 buys reaching at least 85%.

### Task 2: Smart Settings uses it

**Files:** `src/catalyst/blueprints/smart_defaults.py`, `config.py`, `blueprints/config_bp.py`; test `tests/test_smart_settings_reserve.py`.

- Sell costs come from `coin_sizing.current_sell_sizing_mid`, the price sells are posted at.
- Reply gains `keep_in_reserve_pct`, `coin_prep_buy_headroom_pct`, `expected_share_buy_pct`, `expected_share_sell_pct` and `position_limited`.
- A saved position limit caps both sides, and the later "raise the limit to fit" step is skipped.
- [ ] Tests through the endpoint.

### Task 3: The page

**Files:** `bot_gui.html`; browser test in `tests/e2e/`.

- "Keep in reserve" number field beside the reserves, sent with the Smart Settings request and saved.
- Expected share for each side, and a line when the position limit is what stops the ladder growing.
- [ ] Browser tests: default, bounds, shown share, limit message, saved value.

### Task 4: Full suite, browser tests, fresh reviewer, pull request
