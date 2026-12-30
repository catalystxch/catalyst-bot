# Cancel-First Repricing Implementation Plan (small reserve, part A)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Repricing keeps working when no spare coin fits, by cancelling the old offer first and reposting it at the new price.

**Architecture:** `OfferManager.requote_side` splits its batch by matching spare coin size. Offers with a spare are staged as today; the rest go through `cancel_offers`, and their slots are remembered. The bot loop's normal refill then recreates those slots at the current price.

**Tech Stack:** Python, Decimal, pytest.

**Spec:** `docs/superpowers/specs/2026-12-28-small-reserve-design.md` (part A). Parts B and C get their own plans once A is in review.

## Global Constraints

- At most 5 offers per side are down at once for this reason; the next batch waits until those slots are filled.
- One setting, `REPRICE_CANCEL_FIRST`, on by default. Off restores today's behaviour exactly.
- Never take an offer down if its replacement would not be allowed.
- Close the Gap slots already at their target are left alone.
- `Decimal` for prices; `log_event`/`slog` only; DB only through `database.py`.

## Review Focus

- Price moves again while slots are empty: they refill at the newest price and never deadlock behind the refill drift hold. (Task 3)
- Spare exists but in the wrong size: that offer is cancelled first, not left stale. (Task 1)
- Spare query fails: nothing is cancelled. (Task 1)
- Cancel is refused or fails: the slot is not remembered as down. (Task 2)
- Cancel-only pass is not counted as "no progress", which would block refills for 90 s. (Task 3)

---

### Task 1: Match spares to offers by size

**Files:** Modify `src/catalyst/offer_manager.py`; Test `tests/test_cancel_first_repricing.py`

**Interfaces — Produces:**
- `_spare_coins_by_tier(side: str) -> Optional[Dict[str, int]]`: free trading coins per coin-size tier; `None` when the query fails.
- `_split_by_matching_spare(parents: Dict, side: str, spares: Dict[str, int]) -> tuple[Dict, Dict]`: `(staged, unfunded)`, order kept. Uses the same offer-tier to coin-tier mapping as `create_ladder`.

- [ ] Tests: two inner offers and one inner spare give 1 staged, 1 unfunded; a spare in another size gives all unfunded; reserve, fee, sniper and purpose-less coins are not counted; a failing `get_free_coins` returns `None`.
- [ ] Run them, see them fail. Implement. Run, see them pass. Commit.

### Task 2: Cancel first when nothing fits

**Files:** Modify `src/catalyst/offer_manager.py`, `src/catalyst/config.py`; Test `tests/test_cancel_first_repricing.py`

**Interfaces — Produces:**
- `cfg.REPRICE_CANCEL_FIRST: bool = True`, `offer_manager.CANCEL_FIRST_MAX_DOWN = 5`
- `requote_side(..., cancel_first_allowed: bool = False)`; result gains `cancel_first_count: int`.
- `reprice_slots(side: str) -> set[int]`. `create_ladder` forgets a slot as soon as any route fills it. An empty slot stays remembered until filled, unless its cancel did not take or the ladder no longer has it.

- [ ] Tests: 8 offers and no spare cancel exactly 5, in at-risk order, with `reason="reprice_cancel_first"`; with 5 slots still down the next pass cancels 0 and returns `refresh_paused`; 1 matching spare stages 1 and cancels the rest up to 5; setting off, or `cancel_first_allowed=False`, returns today's `requote_no_spares` result; failed spare query cancels 0; only successful or submitted cancels are remembered; `MutationBlocked` remembers none and does not raise.
- [ ] Run them, see them fail. Implement. Run, see them pass. Commit.

### Task 3: Refill those slots at the new price

**Files:** Modify `src/catalyst/bot_loop.py`; Test `tests/test_cancel_first_repricing.py`

**Interfaces — Consumes:** everything Task 2 produces. **Produces:** `_cancel_first_allowed(side: str, mid_price: Decimal) -> bool`.

- `_cancel_first_allowed` is false while stopping, in recovery, on a stale wallet or price, with any cancel unproven, when the side is disabled by config or risk manager, or when the position guard pauses it.
- All three `requote_side` callers pass it.
- `cancel_first_count > 0` counts as work in progress: no failure backoff, no "no progress" error, and the new mid is staged as the baseline.
- `_create_side`: free slots in `reprice_slots(side)` are created first, alone, at the current mid with `interpolate_refill_prices=False`, bypassing the anchor-drift hold.

- [ ] Tests: a refill after a cancel-first pass uses the current mid and no interpolation; the same holds when the price has drifted past the hold again; ordinary refills are unchanged; each blocking condition gives `False`; a cancel-only pass sets no backoff in the normal and emergency paths; a whole 50-offer side reaches the new price with zero spares and never more than 5 down.
- [ ] Run them, see them fail. Implement. Run, see them pass. Commit.

### Task 4: Prove it and open the pull request

- [ ] `cd tests && python -m pytest -q -n 12 --dist loadfile`, with the browser tests in three parallel parts. Expected: no failures.
- [ ] Fresh reviewer checks the whole branch; fix what is real.
- [ ] Open the pull request, noting that repricing without spares has not yet run live.
