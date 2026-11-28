# Close the Gap (Dexie-only) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A user-started tool that walks the ladder's inner tier from the outside Dexie edges towards the middle of the book over a chosen duration, so the token's Dexie market-health ranking improves.

**Architecture:** A new pure module `close_gap.py` owns state, progress and target-price maths, persisting through `database.get_setting`/`set_setting`. `OfferManager` prices inner-tier slots from Close the Gap targets when they are set. `BotLoop` advances progress each cycle, pushes targets, requotes only the inner tier when a target has moved far enough, and pauses on inner fills. A small blueprint exposes start/resume/stop/state, and the hidden Live Controls panel is brought back.

**Tech Stack:** Python 3.12, Flask blueprints, SQLite via `database.py`, vanilla JS in `bot_gui.html`, pytest.

**Spec:** `docs/superpowers/specs/2026-11-18-close-the-gap-dexie-design.md`

## Global Constraints

- Prices and amounts are `Decimal`, never `float` (CLAUDE.md). Durations and elapsed time may be `float` seconds.
- DB access only through `database.py` functions; settings via `from config import cfg`; logging via `log_event`/`slog`, never `print`.
- AppBridge/API handlers return `{"success": True/False, ...}` and never raise into JS.
- New settings: `CLOSE_GAP_MIN_SPREAD_BPS` default `100`; `CLOSE_GAP_REQUOTE_STEP_BPS` default `50`. Both in `Config._UPDATABLE_KEYS`.
- Only available when `cfg.THIN_MARKET_MODE` is true.
- Never `buy_target >= sell_target`; never sell below `HARD_MIN_PRICE_XCH` or buy above `HARD_MAX_PRICE_XCH` when those are > 0.
- Only active, usable time advances progress (spec, "Decisions from the builder check").
- While paused, an inner slot refilled after a fill is priced at the normal thin-market edge.
- Mid, outer and extreme tiers are priced exactly as today.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Another maker posts inside the bot's tightened inner offers. Expected: targets are recomputed from `trusted_bid`/`trusted_ask` (own offers excluded), the inner buy stays below the inner sell, and neither crosses the new outside edge. Test: `test_targets_follow_a_moving_outside_book_without_crossing` (Task 1).
2. Short duration (1 hour) with a 0.5% step. Expected: at most one inner requote per side per `REQUOTE_COOLDOWN_SECS`. Test: `test_inner_requote_respects_step_and_cooldown` (Task 3).
3. Rails inside the closing path. Expected: the side holds at the rail, and the state becomes holding when both sides are blocked. Test: `test_rails_hold_a_side_and_both_blocked_means_holding` (Task 1).
4. Restart after a long downtime mid-run. Expected: same progress as before; downtime never counts. Test: `test_restart_after_downtime_keeps_progress` (Task 1).
5. Restart while Close the Gap is active. Expected: the startup requote baseline ignores tightened inner offers, so no false emergency requote. Test: `test_startup_baseline_ignores_tightened_inner_offers` (Task 3).

---

### Task 1: Close the Gap state, progress and target maths

**Files:**
- Create: `src/catalyst/close_gap.py`
- Modify: `src/catalyst/config.py` (after `THIN_MARKET_LADDER_DEPTH_BPS`; and `_UPDATABLE_KEYS`)
- Test: `tests/test_close_gap.py`

**Interfaces:**
- Produces:
  - `STATES = ("off", "running", "paused", "holding")`
  - `@dataclass(frozen=True) class CloseGapState: asset_id: str; state: str; duration_seconds: float; active_seconds: float; last_tick_at: float | None; last_fill: dict | None; last_priced: dict  # {"buy": str|None, "sell": str|None}; last_requote_at: dict  # {"buy": float, "sell": float}; rails: dict  # {"buy": bool, "sell": bool}; updated_at: float`
  - `load_state(asset_id: str) -> CloseGapState` (missing or unreadable → `state="off"`)
  - `save_state(state: CloseGapState) -> bool` (JSON under setting key `f"close_gap_state:{asset_id}"`)
  - `start(asset_id: str, duration_seconds: float, *, now: float) -> CloseGapState` (raises `ValueError` if duration ≤ 0 or > 30 days)
  - `resume(state, *, now: float) -> CloseGapState` (paused → running; otherwise unchanged)
  - `stop(state, *, now: float) -> CloseGapState` (→ off, counters cleared)
  - `tick(state, *, now: float, bot_running: bool, market_usable: bool) -> CloseGapState` (adds `now - last_tick_at` to `active_seconds` only when running, bot running and market usable; always sets `last_tick_at = now`; running with progress ≥ 1 → holding)
  - `progress(state) -> Decimal` (0..1)
  - `record_inner_fill(state, *, side: str, price: Decimal, at: float) -> CloseGapState` (running/holding → paused; stores `last_fill`)
  - `market_usable(confidence) -> bool` (data_valid True and reason codes contain neither `holding_last_trusted_price` nor `using_manual_reference_price`)
  - `inner_targets(*, bid_edge: Decimal, ask_edge: Decimal, trusted_bid: Decimal, trusted_ask: Decimal, p: Decimal, min_spread_bps: Decimal, hard_min: Decimal, hard_max: Decimal) -> tuple[Decimal, Decimal, dict]` returning `(buy, sell, {"buy": railed, "sell": railed})`
  - `with_rails(state, rails: dict) -> CloseGapState`; `with_priced(state, side: str, price: Decimal, at: float) -> CloseGapState`
  - `cfg.CLOSE_GAP_MIN_SPREAD_BPS: Decimal`, `cfg.CLOSE_GAP_REQUOTE_STEP_BPS: Decimal`

- [ ] **Step 1: Write the failing tests** in `tests/test_close_gap.py`, using `monkeypatch` on `database.get_setting`/`set_setting` with a dict store (as in `tests/test_topup_absorb_internal_coins.py`):

```python
from decimal import Decimal as D

def test_targets_at_zero_and_full_progress():
    buy, sell, rails = close_gap.inner_targets(
        bid_edge=D("0.00004605"), ask_edge=D("0.00017927"),
        trusted_bid=D("0.000046"), trusted_ask=D("0.000179449"),
        p=D("0"), min_spread_bps=D("100"), hard_min=D("0"), hard_max=D("0"))
    assert (buy, sell) == (D("0.00004605"), D("0.00017927"))
    mid = (D("0.000046") + D("0.000179449")) / 2
    buy, sell, rails = close_gap.inner_targets(..., p=D("1"), ...)  # same other args
    assert buy == mid * (1 - D("0.005")) and sell == mid * (1 + D("0.005"))
    assert rails == {"buy": False, "sell": False}

def test_targets_follow_a_moving_outside_book_without_crossing():
    # outside ask drops to just above our tightened buy; p=0.9
    buy, sell, _ = close_gap.inner_targets(bid_edge=D("0.0001"), ask_edge=D("0.000102"),
        trusted_bid=D("0.0000999"), trusted_ask=D("0.0001021"), p=D("0.9"),
        min_spread_bps=D("100"), hard_min=D("0"), hard_max=D("0"))
    assert buy < sell and buy < D("0.0001021") and sell > D("0.0000999")

def test_rails_hold_a_side_and_both_blocked_means_holding():
    buy, sell, rails = close_gap.inner_targets(..., p=D("1"), hard_min=D("0.00013"), hard_max=D("0.00009"))
    assert sell == D("0.00013") and buy == D("0.00009")
    assert rails == {"buy": True, "sell": True}

def test_progress_counts_only_active_usable_time():
    s = close_gap.start(ASSET, 3600, now=1000.0)
    s = close_gap.tick(s, now=1900.0, bot_running=True, market_usable=True)     # +900
    s = close_gap.tick(s, now=2800.0, bot_running=True, market_usable=False)    # +0
    s = close_gap.tick(s, now=3700.0, bot_running=False, market_usable=True)    # +0
    assert close_gap.progress(s) == D("0.25")

def test_running_becomes_holding_at_full_progress():
    s = close_gap.start(ASSET, 60, now=0.0)
    s = close_gap.tick(s, now=61.0, bot_running=True, market_usable=True)
    assert s.state == "holding" and close_gap.progress(s) == 1

def test_inner_fill_pauses_and_resume_continues():
    s = close_gap.start(ASSET, 3600, now=0.0)
    s = close_gap.record_inner_fill(s, side="buy", price=D("0.00007"), at=10.0)
    assert s.state == "paused" and s.last_fill["side"] == "buy"
    s2 = close_gap.tick(s, now=1000.0, bot_running=True, market_usable=True)
    assert s2.active_seconds == s.active_seconds
    assert close_gap.resume(s2, now=1000.0).state == "running"

def test_restart_after_downtime_keeps_progress(monkeypatch):
    store = _store(monkeypatch)
    s = close_gap.tick(close_gap.start(ASSET, 3600, now=0.0), now=600.0, bot_running=True, market_usable=True)
    close_gap.save_state(s)
    loaded = close_gap.load_state(ASSET)
    # first tick after a 10-hour gap must not count the gap
    loaded = close_gap.tick(loaded, now=600.0 + 36000, bot_running=True, market_usable=True, )
    assert close_gap.progress(loaded) == D("600") / D("3600")

def test_market_usable_rejects_held_and_manual_prices():
    ok = SimpleNamespace(data_valid=True, reason_codes=("insufficient_ask_depth",))
    held = SimpleNamespace(data_valid=True, reason_codes=("holding_last_trusted_price",))
    manual = SimpleNamespace(data_valid=True, reason_codes=("using_manual_reference_price",))
    assert close_gap.market_usable(ok) and not close_gap.market_usable(held)
    assert not close_gap.market_usable(manual) and not close_gap.market_usable(None)

def test_start_rejects_bad_durations():
    for bad in (0, -1, 31 * 86400):
        with pytest.raises(ValueError):
            close_gap.start(ASSET, bad, now=0.0)

def test_unreadable_state_loads_as_off(monkeypatch):
    store = _store(monkeypatch); store[f"close_gap_state:{ASSET}"] = "{not json"
    assert close_gap.load_state(ASSET).state == "off"
```

The restart test needs `load_state` to clear `last_tick_at` (a persisted tick time is never trusted across a process start): define `load_state` so the loaded state has `last_tick_at=None`, and `tick` with `last_tick_at=None` adds nothing.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd tests && python -m pytest test_close_gap.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'close_gap'`

- [ ] **Step 3: Implement `src/catalyst/close_gap.py` and the two config settings**

Target maths (rails applied after interpolation, then the crossing guard):

```
floor = min_spread_bps / 10000
mid = (trusted_bid + trusted_ask) / 2
buy  = bid_edge + (mid * (1 - floor/2) - bid_edge) * p
sell = ask_edge - (ask_edge - mid * (1 + floor/2)) * p
if hard_max > 0 and buy > hard_max: buy, railed_buy = hard_max, True
if hard_min > 0 and sell < hard_min: sell, railed_sell = hard_min, True
if buy >= sell: buy, sell = bid_edge, ask_edge   # refuse the step; hold at edges
```

Config: `self.CLOSE_GAP_MIN_SPREAD_BPS = _decimal("CLOSE_GAP_MIN_SPREAD_BPS", "100")`, `self.CLOSE_GAP_REQUOTE_STEP_BPS = _decimal("CLOSE_GAP_REQUOTE_STEP_BPS", "50")`; add both keys to `_UPDATABLE_KEYS` next to the `THIN_MARKET_*` keys.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd tests && python -m pytest test_close_gap.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add src/catalyst/close_gap.py src/catalyst/config.py tests/test_close_gap.py
git commit -m "Add Close the Gap state, progress and target maths"
```

---

### Task 2: Inner-tier pricing in OfferManager

**Files:**
- Modify: `src/catalyst/offer_manager.py` (`_get_ladder_price` ~5478, `set_thin_market_edges` neighbourhood, `requote_side` ~5824)
- Test: `tests/test_close_gap_pricing.py`

**Interfaces:**
- Consumes: `ladder_sizing.thin_market_slot_price(slot, side, edge_price, depth_bps, max_offers)`; `OfferManager._classify_tier(slot, total, side)`.
- Produces:
  - `OfferManager.set_close_gap_inner_edges(buy: Decimal | None, sell: Decimal | None, *, refill_at_edge: bool) -> None` (both None clears)
  - `OfferManager._close_gap_requote_in_progress: bool` (set True for the duration of `requote_side`, restored in `finally`)

- [ ] **Step 1: Write the failing tests**

```python
def test_inner_slots_use_close_gap_edge_other_tiers_unchanged(monkeypatch):
    m = _manager_with_thin_edges(
        buy=D("0.00004605"), sell=D("0.00017927")
    )  # helper sets cfg tier counts inner=7 of 24
    m.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=False)
    assert m._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00014")
    assert m._get_ladder_price(0, "buy", MID, HALF, 24) == D("0.00008")
    # slot 6 (last inner) keeps its spacing relative to the new start
    assert m._get_ladder_price(6, "sell", MID, HALF, 24) == D("0.00014") * (
        1 + D("0.1") * 6 / 23
    )
    # slot 7 (first mid) is priced from the outside edge as today
    assert m._get_ladder_price(7, "sell", MID, HALF, 24) == D("0.00017927") * (
        1 + D("0.1") * 7 / 23
    )


def test_paused_refill_uses_edge_but_requote_uses_close_gap_price():
    m = ...
    m.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=True)
    assert m._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00017927")
    m._close_gap_requote_in_progress = True
    assert m._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00014")


def test_clearing_returns_inner_to_edges():
    m.set_close_gap_inner_edges(None, None, refill_at_edge=False)
    assert m._get_ladder_price(0, "buy", MID, HALF, 24) == D("0.00004605")


def test_close_gap_edges_ignored_outside_thin_market_mode(monkeypatch): ...
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && python -m pytest test_close_gap_pricing.py -q`
Expected: FAIL with `AttributeError: ... set_close_gap_inner_edges`

- [ ] **Step 3: Implement**

In `_get_ladder_price`, before the existing thin-market branch: when thin-market mode is on, a Close the Gap edge exists for `side`, `self._classify_tier(slot, max_offers, side) == "inner"`, and (`not refill_at_edge` or `_close_gap_requote_in_progress`), return `thin_market_slot_price(slot, side, cg_edge, cfg.THIN_MARKET_LADDER_DEPTH_BPS, max_offers)`. Wrap the body of `requote_side` so `_close_gap_requote_in_progress` is True inside it and restored in `finally`.

- [ ] **Step 4: Run to verify they pass** — same command, all pass.

- [ ] **Step 5: Commit** — `git commit -m "Price the inner tier from Close the Gap targets"`

---

### Task 3: BotLoop integration (tick, targets, inner requotes, fills, startup)

**Files:**
- Modify: `src/catalyst/bot_loop.py` (`_refresh_offer_book_market_core` ~1840; fill handling after `_detect_fills_for_wallet_cycle` ~10520; requote phase; `_apply_thin_market_startup_baseline`)
- Test: `tests/test_close_gap_bot_loop.py`

**Interfaces:**
- Consumes: everything Task 1 produces; `OfferManager.set_close_gap_inner_edges` (Task 2); `ladder_sizing.thin_market_edges`; `OfferManager.requote_side(..., allowed_tiers={"inner"})`.
- Produces:
  - `BotLoop._close_gap_cycle(confidence, *, now: float) -> dict` returning `{"state": str, "targets": {"buy": Decimal|None, "sell": Decimal|None}, "requote_sides": list[str]}`
  - `BotLoop._close_gap_on_fills(fills: list[dict], *, now: float) -> None`

- [ ] **Step 1: Write the failing tests**

```python
def test_cycle_pushes_targets_and_requotes_inner_only_when_moved(monkeypatch): ...
    # state running at p=0.5, last_priced sell 2% away from target -> requote_sides == ["sell"] and requote_side called with allowed_tiers={"inner"}

def test_inner_requote_respects_step_and_cooldown(monkeypatch):
    # target moved 0.4% (< 50 bps): no requote; moved 1% but last_requote_at within REQUOTE_COOLDOWN_SECS: no requote; after cooldown: requote

def test_paused_pushes_frozen_targets_with_refill_at_edge(monkeypatch):
    # set_close_gap_inner_edges called with refill_at_edge=True and no inner requote is issued

def test_off_clears_close_gap_edges(monkeypatch):
    # set_close_gap_inner_edges(None, None, refill_at_edge=False)

def test_inner_fill_pauses_but_other_tiers_do_not(monkeypatch):
    loop._close_gap_on_fills([{"side": "sell", "tier": "mid", "price": D("0.0002")}], now=1.0)
    assert close_gap.load_state(ASSET).state == "running"
    loop._close_gap_on_fills([{"side": "buy", "tier": "inner", "price": D("0.00007")}], now=2.0)
    assert close_gap.load_state(ASSET).state == "paused"

def test_startup_baseline_ignores_tightened_inner_offers(monkeypatch):
    # Close the Gap state running; open offers: inner buy 0.00008 (tier inner), mid buy 0.0000452 (tier mid)
    # baseline for buy is derived from the mid-tier offer, matching the current side mid within 0.3%
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd tests && python -m pytest test_close_gap_bot_loop.py -q`
Expected: FAIL with `AttributeError: ... _close_gap_cycle`

- [ ] **Step 3: Implement**

- Call `_close_gap_cycle(result.confidence, now=time.time())` at the end of `_refresh_offer_book_market_core` (after `_sync_thin_market_edges`). It loads state, `tick`s it (`bot_running=self._running`, `market_usable=close_gap.market_usable(confidence)`), computes `inner_targets` from `thin_market_edges(...)` and confidence `trusted_bid/ask` at `progress(state)`, stores rails (both railed while running → holding), pushes targets with `refill_at_edge=(state == "paused")`, and saves. Off → clear edges.
- In the requote phase, for each side in `requote_sides` (running or holding, target moved ≥ `CLOSE_GAP_REQUOTE_STEP_BPS` from `last_priced[side]`, and `now - last_requote_at[side] ≥ REQUOTE_COOLDOWN_SECS`), call `self.offer_manager.requote_side(side, ..., allowed_tiers={"inner"})` with the same arguments the existing requote passes, then `with_priced(...)` and save. Respect the existing requote gates (`_enter_runtime_effect_phase("requote")`, backoff, pending cancels).
- After fill detection, call `_close_gap_on_fills(buy_fills + sell_fills, now=time.time())`. The first cycle after startup already detects offline fills, which covers "a fill while the app was closed".
- In `_apply_thin_market_startup_baseline`, when Close the Gap state is not off, ignore rows whose `tier == "inner"`.

- [ ] **Step 4: Run to verify they pass** — same command; also `cd tests && python -m pytest -q -n 8 -k "thin or requote or baseline or fill"`, all pass.

- [ ] **Step 5: Commit** — `git commit -m "Drive Close the Gap from the bot loop"`

---

### Task 4: Close the Gap API

**Files:**
- Create: `src/catalyst/blueprints/close_gap.py`
- Modify: `src/catalyst/api_server.py` (import and `app.register_blueprint` next to `_boost_bp`, ~6562 and ~6721)
- Test: `tests/test_close_gap_api.py`

**Interfaces:**
- Consumes: Task 1 functions; `api_server.bot` (`_running`, `_market_confidence_result`).
- Produces:
  - `POST /api/close-gap/start` body `{"duration_seconds": number}` → `{"success": True, "state": {...}}`; refused (`success: False`, `reason`) with `BOT_NOT_RUNNING`, `THIN_MARKET_MODE_OFF`, `MARKET_NOT_USABLE`, or `INVALID_DURATION`.
  - `POST /api/close-gap/resume`, `POST /api/close-gap/stop` → `{"success": True, "state": {...}}`.
  - `GET /api/close-gap/state` → `{"success": True, "state", "progress", "seconds_left", "inner_buy", "inner_sell", "inner_spread_pct", "meet_point", "rails", "last_fill", "available"}` (prices as strings).

- [ ] **Step 1: Write the failing tests** with the Flask test client, as in existing `tests/test_plan_04_*` endpoint tests: start refused when bot missing/not running; refused when `THIN_MARKET_MODE` False; refused on held-price confidence; accepted → state running; resume only from paused; stop → off; state endpoint shape with string prices; bad JSON → `success: False` (never 500).

- [ ] **Step 2: Run to verify they fail** — `cd tests && python -m pytest test_close_gap_api.py -q`; FAIL with 404s.

- [ ] **Step 3: Implement the blueprint and register it.**

- [ ] **Step 4: Run to verify they pass** — same command, all pass.

- [ ] **Step 5: Commit** — `git commit -m "Add Close the Gap API"`

---

### Task 5: Live Controls panel

**Files:**
- Modify: `bot_gui.html` (panel markup ~9817-9827; old boost JS ~33340-33500)
- Test: `tests/test_close_gap_panel.py`

**Interfaces:**
- Consumes: Task 4 routes.
- Produces: element ids `cgDuration` (select: `3600`, `21600`, `86400`, `259200`, `604800`, `custom`), `cgCustomHours`, `cgStartBtn`, `cgStopBtn`, `cgResumeBtn`, `cgProgressBar`, `cgProgressText`, `cgSpreadText`, `cgPricesText`, `cgStatus`; JS functions `cgStart()`, `cgStop()`, `cgResume()`, `cgRefresh()`.

- [ ] **Step 1: Write the failing test** reading `bot_gui.html` as text: the panel is no longer `hidden`; all ids above exist; `cgStart` posts to `/api/close-gap/start`; `cgRefresh` fetches `/api/close-gap/state`; server values are rendered with `textContent` or `escapeHtml` (no `innerHTML` with server data); the old `boostBtn` "Retired" button is gone.

- [ ] **Step 2: Run to verify it fails** — `cd tests && python -m pytest test_close_gap_panel.py -q`; FAIL.

- [ ] **Step 3: Implement** the panel to the spec's sketch (status chip, duration picker, Start/Stop, Resume shown only when paused, progress bar and "N% · Xh Ym left", "Inner spread A% (started B%, target C%)", best buy/sell/meet point, rail and last-fill notes). `cgRefresh()` runs every 10 s while the Live Controls panel is visible. Unavailable states show the API's `reason` in plain words.

- [ ] **Step 4: Run to verify it passes**, then load the app in the browser pane and confirm the panel renders and Start/Stop round-trip against a running bot. Expected: status changes to running, progress text updates on the next refresh.

- [ ] **Step 5: Commit** — `git commit -m "Bring back the Close the Gap panel"`

---

### Task 6: Full verification and changelog

**Files:**
- Modify: `CHANGELOG.md` (under `## Unreleased`, create it if absent)

- [ ] **Step 1:** Add a changelog entry: Close the Gap returns for the Dexie-only bot; inner tier only; duration-based; pauses on fills; holds at the end; resumes after restart; new settings `CLOSE_GAP_MIN_SPREAD_BPS` and `CLOSE_GAP_REQUOTE_STEP_BPS`.
- [ ] **Step 2:** Run `python -m ruff check src tests && python -m ruff format --check src tests`. Expected: clean.
- [ ] **Step 3:** Run `cd tests && python -m pytest -q -p no:cacheprovider -n 8`. Expected: 0 failed.
- [ ] **Step 4:** Commit — `git commit -m "Document Close the Gap"`
