"""A price move must reprice the whole ladder, not only the first batch.

Live 2026-12-23: every capped requote replaced 6 of 50 offers and then moved
the drift baseline, so the other 44 kept their old prices.
"""

from __future__ import annotations

import importlib
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import bot_loop
import offer_manager

ASSET = "cd" * 32
TIERS = ["inner"] * 15 + ["mid"] * 15 + ["outer"] * 13 + ["extreme"] * 7


def _reaction():
    """The copy the bot uses now: other test files reload the module."""
    return importlib.import_module("reaction_strategy")


class _Book:
    """An offer manager whose capped requotes settle when ``settle`` is called."""

    def __init__(self):
        self.rows = [
            {"trade_id": f"old-{n}", "tier": tier, "mid": D("1")}
            for n, tier in enumerate(TIERS)
        ]
        self.staged = []
        self.calls = []
        self.replaced = 0
        self.no_coins = False

    def should_requote_graduated(self, side, current, last):
        return _reaction().classify_drift(abs(current - last) / last)

    def requote_side(
        self,
        side,
        price,
        *,
        max_offers=0,
        allowed_tiers=None,
        leftover_trade_ids=None,
        leftovers_only=False,
        **_kw,
    ):
        leftovers = set(leftover_trade_ids or ())
        scope = [
            r
            for r in self.rows
            if r["trade_id"] in leftovers
            or (
                not leftovers_only
                and (allowed_tiers is None or r["tier"] in allowed_tiers)
            )
        ]
        batch = scope[:max_offers] if max_offers else scope
        self.calls.append((price, len(batch), leftovers_only))
        if self.no_coins:
            batch = []
        self.staged = [(r, price) for r in batch]
        return {
            "offers": [{"trade_id": "child"} for _ in batch],
            "replaced_count": len(batch),
            "target_count": len(batch),
            "original_target_count": len(scope),
            "lineage_pending_count": len(batch),
            "leftover_trade_ids": [r["trade_id"] for r in scope],
        }

    def settle(self):
        for row, price in self.staged:
            self.replaced += 1
            self.rows.remove(row)
            self.rows.append(
                {"trade_id": f"new-{self.replaced}", "tier": row["tier"], "mid": price}
            )
        self.staged = []


@pytest.fixture
def loop(monkeypatch):
    for key, value in {
        "AUTO_REQUOTE": True,
        "CAT_ASSET_ID": ASSET,
        "CYCLE_MAX_CANCELS": 6,
        "MAX_ACTIVE_BUY_OFFERS": 50,
        "SPLASH_ENABLED": False,
        "THIN_MARKET_MODE": False,
        "REQUOTE_DRIFT_INNER": D("0.003"),
        "REQUOTE_DRIFT_MID": D("0.008"),
        "REQUOTE_DRIFT_FULL": D("0.02"),
        "REQUOTE_DRIFT_EMERGENCY": D("0.05"),
    }.items():
        monkeypatch.setattr(bot_loop.cfg, key, value, raising=False)
    book = _Book()
    monkeypatch.setattr(bot_loop, "get_open_offers", lambda **_kw: list(book.rows))
    monkeypatch.setattr(bot_loop, "log_event", lambda *a, **k: None)

    lp = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    lp.offer_manager = book
    lp.dexie_manager = lp.splash_manager = None
    lp.risk_manager = SimpleNamespace(
        get_adjusted_spread=lambda side: D("0.05"),
        should_enable_side=lambda side, mid: True,
    )
    lp.fill_tracker = SimpleNamespace(should_protect_side=lambda side: False)
    lp.coin_manager = SimpleNamespace(
        snapshot_coins=lambda reason: None, is_busy=lambda: False
    )
    lp.amm_monitor = SimpleNamespace(notify_quoted_price=lambda *a: None)
    lp._force_requote = {"buy": False, "sell": False}
    lp._probe_state = {}
    lp._recovery_state = {}
    lp._wallet_sync_stale_cycle = False
    lp._running = True
    lp._loop_count = 10
    lp._requoted_this_cycle = set()
    lp._market_confidence_result = None
    for name in (
        "_last_quoted_price",
        "_last_quoted_plain_mid",
        "_ladder_grid_mid",
        "_ladder_anchor_plain_mid",
    ):
        setattr(lp, name, {"buy": D("1")})
    for name, value in {
        "_bootstrap_campaign_blocks_follow_mutations": False,
        "_recovery_is_active": False,
        "_recent_same_price_shock_requote_guard": None,
        "_pending_cancel_settle_counts": {},
        "_recent_tibet_shock_guard": None,
        "_pending_cancel_wallet_ids": set(),
        "_close_gap_engaged": False,
        "_get_probe_price_boundary": None,
        "_defensive_cancel_active_tiers": set(),
        "_enter_runtime_effect_phase": True,
        "_emit_coin_update": None,
        "_handle_close_gap_requotes": None,
        "_close_gap_mark_requoted": None,
        "_record_shock_requote": None,
        # The real one reads a process-wide safety gate other tests may close.
        "_wallet_mutations_wait_on_unresolved_operation": False,
    }.items():
        monkeypatch.setattr(lp, name, lambda *a, _v=value, **k: _v, raising=False)
    monkeypatch.setattr(lp, "_config_enables_side", lambda side: side == "buy")
    monkeypatch.setattr(lp, "_get_probe_anchored_mid", lambda side, mid: mid)
    return lp


def _cycle(lp, mid, live=50):
    """One bot cycle: last batch's swaps settle, then the requote step runs."""
    lp.offer_manager.settle()
    lp._apply_completed_requote_baselines({})
    lp._requoted_this_cycle = set()
    lp._handle_requoting(D(mid), {f"b{n}" for n in range(live)}, set())


def test_a_full_move_reprices_every_offer_once_in_batches_of_six(loop):
    book = loop.offer_manager
    for _ in range(12):
        _cycle(loop, "1.03")

    assert {r["mid"] for r in book.rows} == {D("1.03")}
    assert book.replaced == 50  # each offer paid for once, none twice
    assert [n for _p, n, _l in book.calls] == [6] * 8 + [2]


def test_an_inner_move_reprices_only_the_whole_inner_tier(loop):
    book = loop.offer_manager
    for _ in range(8):
        _cycle(loop, "1.004")

    assert book.replaced == 15
    assert {r["mid"] for r in book.rows if r["tier"] == "inner"} == {D("1.004")}
    assert {r["mid"] for r in book.rows if r["tier"] != "inner"} == {D("1")}


def test_small_moves_that_add_up_reach_the_outer_tiers(loop):
    """Each small move reset the whole side's baseline, hiding the total."""
    book = loop.offer_manager
    price = D("1")
    for _ in range(6):
        price *= D("1.004")
        for _ in range(12):
            _cycle(loop, price)

    for row in book.rows:
        limit = {"inner": "0.003", "mid": "0.008"}.get(row["tier"], "0.02")
        assert abs(price - row["mid"]) / row["mid"] < D(limit), row


def test_a_tier_caught_up_on_its_own_remembers_the_price_it_was_given(loop):
    """After a reversal its drift must be measured from its real quote."""
    book = loop.offer_manager
    for price in ("1.0035", "1.007", "1.009"):
        for _ in range(12):
            _cycle(loop, price)
    assert {r["mid"] for r in book.rows if r["tier"] == "mid"} == {D("1.009")}

    for _ in range(12):
        _cycle(loop, "1.0005")  # 0.84% below the mid tier's own quote

    assert {r["mid"] for r in book.rows if r["tier"] == "mid"} == {D("1.0005")}


def test_leftovers_follow_the_newest_price_when_it_moves_again(loop):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    for _ in range(20):
        _cycle(loop, "1.06")

    assert {r["mid"] for r in book.rows} == {D("1.06")}


def test_finishing_does_not_hide_creeping_drift_from_the_baseline(loop):
    _cycle(loop, "1.03")
    _cycle(loop, "1.032")  # under the inner threshold: finishing batch only
    _cycle(loop, "1.032")

    assert loop._last_quoted_price["buy"] == D("1.03")


def test_finishing_lets_missing_offers_refill_between_batches(loop):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    _cycle(loop, "1.03", live=49)
    assert len(book.calls) == 1  # waited one cycle for the refill
    _cycle(loop, "1.03", live=49)
    assert len(book.calls) == 2  # but never waits twice in a row


def test_a_filled_or_cancelled_leftover_is_forgotten(loop):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    book.settle()
    book.rows = [r for r in book.rows if r["trade_id"].startswith("new-")]
    _cycle(loop, "1.03")
    _cycle(loop, "1.03")

    assert len(book.calls) == 1


def test_leftovers_wait_before_retrying_when_no_coin_was_available(loop, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(bot_loop.time, "time", lambda: now[0])
    book = loop.offer_manager
    _cycle(loop, "1.03")
    book.no_coins = True
    _cycle(loop, "1.03")
    _cycle(loop, "1.03")
    assert len(book.calls) == 2
    now[0] += 301
    book.no_coins = False
    _cycle(loop, "1.03")
    assert len(book.calls) == 3


def test_a_tier_being_defensively_cancelled_is_left_out(loop, monkeypatch):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    monkeypatch.setattr(loop, "_defensive_cancel_active_tiers", lambda side: {"inner"})
    _cycle(loop, "1.03")

    assert {r["tier"] for r, _p in book.staged} == {"mid"}


def test_the_refill_turn_is_not_used_up_while_a_swap_is_pending(loop):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    _cycle(loop, "1.03")
    assert len(book.calls) == 2
    ids = {f"b{n}" for n in range(49)}
    for _ in range(3):
        loop._apply_completed_requote_baselines({"buy": "awaiting_task8_task9"})
        loop._handle_requoting(D("1.03"), ids, set())
    assert len(book.calls) == 2  # nothing to do until the swap settles

    _cycle(loop, "1.03", live=49)
    assert len(book.calls) == 2  # the refill still gets its cycle
    _cycle(loop, "1.03", live=49)
    assert len(book.calls) == 3


def test_finishing_gives_close_the_gap_a_turn(loop):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    loop._close_gap_requote_sides = ["buy"]
    _cycle(loop, "1.03")
    assert len(book.calls) == 1
    _cycle(loop, "1.03")
    assert len(book.calls) == 2


def test_a_refused_batch_without_a_scope_also_waits(loop, monkeypatch):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    calls = []

    def _no_spares(side, price, **_kw):
        calls.append(price)
        return {"offers": [], "replaced_count": 0, "target_count": 6}

    monkeypatch.setattr(book, "requote_side", _no_spares)
    _cycle(loop, "1.03")
    _cycle(loop, "1.03")
    assert len(calls) == 1


def test_finishing_never_raises_the_forced_requote_flag(loop, monkeypatch):
    _cycle(loop, "1.03")
    monkeypatch.setattr(loop, "_pending_cancel_settle_counts", lambda: {"sell": 2})
    _cycle(loop, "1.03")
    assert loop._force_requote["buy"] is False


def test_starting_the_bot_forgets_price_state_from_another_token():
    loop = bot_loop.BotLoop()
    loop._requote_tier_lag = {"buy": {"mid": D("5")}}
    loop._staged_requote_baseline = {"buy": (D("5"), D("5"))}
    loop._requote_swaps_pending = {"buy"}
    loop._reset_runtime_state()
    before = dict(loop._last_quoted_price)
    loop._apply_completed_requote_baselines({})

    assert loop._lagging_requote_tiers("buy", D("1")) == set()
    assert loop._last_quoted_price == before


def _emergency(loop, price, rows):
    """Step 8b2 repriced ``rows``; the whole side was in its scope."""
    book = loop.offer_manager
    book.staged = [(r, D(price)) for r in rows]
    loop._process_emergency_requote_result(
        "buy",
        {
            "offers": [{"trade_id": "child"} for _ in rows],
            "replaced_count": len(rows),
            "original_target_count": len(book.rows),
            "lineage_pending_count": len(rows),
            "leftover_trade_ids": [r["trade_id"] for r in book.rows],
        },
        D(price),
        D(price),
    )
    loop._last_quoted_price["buy"] = D(price)  # as the same-price guard does


def test_an_emergency_reprice_is_not_paid_for_twice(loop):
    book = loop.offer_manager
    loop._requote_tier_lag = {"buy": {t: D("1") for t in ("mid", "outer", "extreme")}}
    _emergency(loop, "1.06", list(book.rows))
    for _ in range(4):
        _cycle(loop, "1.06")

    assert book.replaced == 50


def test_an_emergency_reprice_short_of_coins_is_finished_later(loop):
    book = loop.offer_manager
    _emergency(loop, "1.06", book.rows[:18])
    for _ in range(10):
        _cycle(loop, "1.06")

    assert {r["mid"] for r in book.rows} == {D("1.06")}
    assert book.replaced == 50


def test_a_new_move_during_the_cooldown_is_not_paid_for_twice(loop, monkeypatch):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    graduated = book.should_requote_graduated
    monkeypatch.setattr(
        book, "should_requote_graduated", lambda *_a: _reaction().RequoteSeverity.NONE
    )
    _cycle(loop, "1.06")  # moved, but still cooling down
    assert len(book.calls) == 1
    monkeypatch.setattr(book, "should_requote_graduated", graduated)
    for _ in range(12):
        _cycle(loop, "1.06")

    assert {r["mid"] for r in book.rows} == {D("1.06")}
    assert book.replaced == 6 + 50


def test_a_resolved_forced_requote_still_respects_fill_protection(loop):
    book = loop.offer_manager
    _cycle(loop, "1.03")
    book.settle()
    loop._apply_completed_requote_baselines({})
    loop._force_requote["buy"] = True
    loop.fill_tracker.should_protect_side = lambda side: True
    _cycle(loop, "1.03")

    assert len(book.calls) == 1


def test_a_due_tier_with_no_offers_is_not_retried_every_cycle(loop, monkeypatch):
    calls = []

    def _drained(side, price, **_kw):
        calls.append(price)
        return {"offers": [], "target_count": 0, "tier_filter_drained": True}

    loop._requote_tier_lag = {"buy": {"extreme": D("0.9")}}
    monkeypatch.setattr(loop.offer_manager, "requote_side", _drained)
    _cycle(loop, "1")
    _cycle(loop, "1")

    assert len(calls) == 1


def test_a_move_left_to_a_defensive_cancel_still_counts_for_other_tiers(
    loop, monkeypatch
):
    monkeypatch.setattr(loop, "_defensive_cancel_active_tiers", lambda side: {"inner"})
    _cycle(loop, "1.004")

    assert loop._last_quoted_price["buy"] == D("1.004")
    assert loop._requote_tier_lag["buy"]["mid"] == D("1")


# ---- Offer manager: choosing the batch ------------------------------------


def _requote(monkeypatch, rows, **kwargs):
    manager = offer_manager.OfferManager()
    monkeypatch.setattr(offer_manager, "get_open_offers", lambda **_kw: list(rows))
    monkeypatch.setattr(manager, "_advance_pending_refresh_lineage", lambda *_a: None)
    seen = []

    def _collect(open_offers, _side):
        seen.extend(o["trade_id"] for o in open_offers)
        return {}, "stop_here"

    monkeypatch.setattr(manager, "_collect_staged_refresh_parents", _collect)
    monkeypatch.setattr(
        manager, "create_ladder", lambda *a, **k: pytest.fail("must not rebuild")
    )
    return manager.requote_side("buy", D("1"), **kwargs), seen


def _row(name, price, tier="inner", created="2026-12-23 10:00:00"):
    return {
        "trade_id": name,
        "price_xch": price,
        "tier": tier,
        "created_at": created,
    }


def test_a_capped_batch_shares_places_with_the_oldest_offers(monkeypatch):
    """In a bidding war the just-moved best offers would win every batch."""
    fresh = [
        _row(f"new-{n}", f"0.9{9 - n}", created="2026-12-23 12:00:00") for n in range(6)
    ]
    old = [_row(f"old-{n}", f"0.8{9 - n}", "outer") for n in range(4)]

    _result, seen = _requote(monkeypatch, fresh + old, max_offers=6)

    assert seen == ["new-0", "new-1", "new-2", "old-0", "old-1", "old-2"]


def test_leftovers_only_touches_nothing_else(monkeypatch):
    rows = [_row("a", "0.99"), _row("b", "0.98"), _row("c", "0.97", "outer")]

    _result, seen = _requote(
        monkeypatch, rows, leftover_trade_ids={"c"}, leftovers_only=True
    )

    assert seen == ["c"]


def test_leftovers_join_a_tier_filtered_batch(monkeypatch):
    rows = [_row("a", "0.99"), _row("b", "0.98", "mid"), _row("c", "0.97", "outer")]

    _result, seen = _requote(
        monkeypatch, rows, allowed_tiers={"inner"}, leftover_trade_ids={"c"}
    )

    assert seen == ["a", "c"]


@pytest.mark.parametrize("rows", [[], [_row("a", "0.99")]])
def test_finished_leftovers_never_trigger_a_ladder_rebuild(monkeypatch, rows):
    result, seen = _requote(
        monkeypatch, rows, leftover_trade_ids={"gone"}, leftovers_only=True
    )

    assert seen == []
    assert result["offers"] == []
    assert result["leftover_trade_ids"] == []
