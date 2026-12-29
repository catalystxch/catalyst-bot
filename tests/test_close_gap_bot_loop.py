"""Close the Gap: bot-loop integration (tick, targets, inner requotes, fills)."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import bot_loop
import close_gap
import database

ASSET = "cd" * 32
NOW = 1_000_000.0
BID = D("0.000046")
ASK = D("0.000179449")
STEP = D("10")


FILLS = []


def _store(monkeypatch):
    store = {}
    monkeypatch.setattr(
        database, "get_setting", lambda key, default=None: store.get(key, default)
    )
    monkeypatch.setattr(
        database,
        "set_setting",
        lambda key, value: store.__setitem__(key, value) or True,
    )
    FILLS.clear()
    monkeypatch.setattr(
        database,
        "get_max_fill_id",
        lambda asset: max([f["fill_id"] for f in FILLS] or [0]),
    )
    monkeypatch.setattr(
        database,
        "get_inner_fills_after",
        lambda asset, after, limit=50: [f for f in FILLS if f["fill_id"] > after],
    )
    return store


def _cfg(monkeypatch, *, thin=True):
    values = {
        "THIN_MARKET_MODE": thin,
        "CAT_ASSET_ID": ASSET,
        "THIN_MARKET_EDGE_STEP_BPS": STEP,
        "CLOSE_GAP_MIN_SPREAD_BPS": D("100"),
        "CLOSE_GAP_REQUOTE_STEP_BPS": D("50"),
        "REQUOTE_COOLDOWN_SECS": 60,
        "HARD_MIN_PRICE_XCH": D("0"),
        "HARD_MAX_PRICE_XCH": D("0"),
        "CYCLE_MAX_CANCELS": 6,
        "SPLASH_ENABLED": False,
        "AUTO_REQUOTE": True,
        "SELL_INNER_TIER_COUNT": 7,
        "BUY_INNER_TIER_COUNT": 7,
    }
    for key, value in values.items():
        monkeypatch.setattr(bot_loop.cfg, key, value, raising=False)


def _confidence():
    return SimpleNamespace(
        data_valid=True, reason_codes=(), trusted_bid=BID, trusted_ask=ASK
    )


def _targets(p):
    buy_edge = BID * (1 + STEP / 10000)
    sell_edge = ASK * (1 - STEP / 10000)
    buy, sell, _ = close_gap.inner_targets(
        bid_edge=buy_edge,
        ask_edge=sell_edge,
        trusted_bid=BID,
        trusted_ask=ASK,
        p=D(p),
        min_spread_bps=D("100"),
        hard_min=D("0"),
        hard_max=D("0"),
    )
    return buy, sell


def _save(state="running", *, active=500.0, priced=None, requoted=None, at=0.0, mark=0):
    close_gap.save_state(
        close_gap.CloseGapState(
            asset_id=ASSET,
            state=state,
            duration_seconds=1000.0,
            active_seconds=active,
            last_priced=priced,
            last_requote_at=requoted,
            updated_at=at,
            fill_watermark=mark,
        )
    )


class _Offers:
    def __init__(self):
        self.edges = []
        self.requotes = []

    def set_close_gap_inner_edges(self, buy, sell, *, refill_at_edge):
        self.edges.append((buy, sell, refill_at_edge))

    result = None

    def requote_side(self, side, current_price, **kwargs):
        self.requotes.append((side, current_price, kwargs))
        if self.result is not None:
            return self.result
        return {"offers": [{"trade_id": "t"}], "replaced_count": 1, "target_count": 1}


def _loop(monkeypatch):
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.offer_manager = _Offers()
    loop.risk_manager = SimpleNamespace(
        get_adjusted_spread=lambda side: D("0.05"),
        should_enable_side=lambda side, mid: True,
    )
    loop.fill_tracker = SimpleNamespace(should_protect_side=lambda side: False)
    loop.coin_manager = SimpleNamespace(
        snapshot_coins=lambda reason: None, is_busy=lambda: False
    )
    loop._bootstrap_campaign_blocks_follow_mutations = lambda: False
    loop._recovery_is_active = lambda: False
    loop._graceful_in_progress = False
    loop._recovery_state = {}
    loop._wallet_sync_stale_cycle = False
    loop.dexie_manager = None
    loop._emit_coin_update = lambda reason: None
    loop._running = True
    loop._loop_count = 10
    loop._requoted_this_cycle = set()
    loop._requote_failure_backoff_until = {}
    loop._force_requote = {"buy": False, "sell": False}
    loop._config_enables_side = lambda side: True
    loop._pending_cancel_settle_counts = lambda: {}
    loop._pending_cancel_wallet_ids = lambda side: set()
    loop._recent_tibet_shock_guard = lambda side: None
    loop._defensive_cancel_active_tiers = lambda side=None: set()
    loop._enter_runtime_effect_phase = lambda phase: True
    loop._get_probe_anchored_mid = lambda side, mid: mid
    loop._get_probe_price_boundary = lambda side: None
    loop._market_confidence_result = _confidence()
    return loop


def test_cycle_pushes_targets_and_requotes_inner_only_when_moved(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["state"] == "running"
    assert result["targets"] == {"buy": buy, "sell": sell}
    assert result["requote_sides"] == ["sell"]
    assert loop.offer_manager.edges[-1] == (buy, sell, False)

    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert len(loop.offer_manager.requotes) == 1
    side, _price, kwargs = loop.offer_manager.requotes[0]
    assert side == "sell"
    assert kwargs["allowed_tiers"] == {"inner"}
    assert kwargs["live_offer_ids"] == {"s1"}
    saved = close_gap.load_state(ASSET)
    assert saved.last_priced["sell"] == str(sell)
    assert saved.last_requote_at["sell"] >= NOW


def test_both_sides_due_are_both_requoted(monkeypatch):
    """Live 2026-11-19 07:10: creating the buy offers refreshed the offer book,
    which re-ticked and saved the record mid-pass, and sell was then skipped
    as "superseded" by that bot-internal save."""
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy * D("0.98")), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)
    assert sorted(result["requote_sides"]) == ["buy", "sell"]

    original = loop.offer_manager.requote_side

    def requote_with_book_refresh(side, current_price, **kwargs):
        outcome = original(side, current_price, **kwargs)
        loop._close_gap_cycle(_confidence(), now=NOW + 5)
        return outcome

    loop.offer_manager.requote_side = requote_with_book_refresh
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert sorted(side for side, _p, _k in loop.offer_manager.requotes) == [
        "buy",
        "sell",
    ]
    saved = close_gap.load_state(ASSET)
    # Both sides are now recorded at a Close the Gap target (the mid-pass
    # refresh moved progress on, so not necessarily the first decision's).
    assert saved.last_priced["buy"] != str(buy * D("0.98"))
    assert saved.last_priced["sell"] != str(sell * D("1.02"))
    assert saved.last_requote_at["buy"] >= NOW
    assert saved.last_requote_at["sell"] >= NOW


def test_inner_requote_respects_step_and_cooldown(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    loop = _loop(monkeypatch)

    # Moved 0.4% (< 50 bps): nothing to do.
    _save(priced={"buy": str(buy), "sell": str(sell * D("1.004"))})
    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == []

    # Moved 1% but requoted 10 s ago (cooldown 60 s): wait.
    _save(
        priced={"buy": str(buy), "sell": str(sell * D("1.01"))},
        requoted={"buy": 0.0, "sell": NOW - 10},
    )
    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == []

    # Cooldown over: requote.
    _save(
        priced={"buy": str(buy), "sell": str(sell * D("1.01"))},
        requoted={"buy": 0.0, "sell": NOW - 61},
    )
    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == ["sell"]


def test_never_priced_side_is_measured_from_the_normal_edge(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    loop = _loop(monkeypatch)

    # Just started: target equals the edge where the inner tier already sits.
    _save(active=0.0)
    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == []


def test_paused_pushes_frozen_targets_with_refill_at_edge(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save("paused", priced={"buy": str(buy * D("0.9")), "sell": str(sell * D("1.1"))})
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)
    loop._handle_close_gap_requotes(D("0.0001"), set(), set())

    assert result["state"] == "paused"
    assert result["requote_sides"] == []
    assert loop.offer_manager.edges[-1] == (buy, sell, True)
    assert loop.offer_manager.requotes == []
    assert close_gap.load_state(ASSET).active_seconds == 500.0


def test_off_clears_close_gap_edges(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["state"] == "off"
    assert result["requote_sides"] == []
    assert loop.offer_manager.edges[-1] == (None, None, False)


def test_thin_market_mode_off_clears_edges_and_leaves_state(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch, thin=False)
    _save(priced={"buy": "0.00001", "sell": "0.001"})
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []
    assert loop.offer_manager.edges[-1] == (None, None, False)
    assert close_gap.load_state(ASSET).updated_at == 0.0


def test_unusable_market_keeps_previous_targets_and_freezes_progress(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell)})
    loop = _loop(monkeypatch)
    loop._close_gap_cycle(_confidence(), now=NOW)
    pushes = len(loop.offer_manager.edges)

    held = SimpleNamespace(
        data_valid=True,
        reason_codes=("holding_last_trusted_price",),
        trusted_bid=BID * 2,
        trusted_ask=ASK,
    )
    result = loop._close_gap_cycle(held, now=NOW + 30)
    assert result["requote_sides"] == []
    assert result["targets"] == {"buy": buy, "sell": sell}
    assert all(edge[:2] == (buy, sell) for edge in loop.offer_manager.edges[pushes:])

    result = loop._close_gap_cycle(None, now=NOW + 60)
    assert result["requote_sides"] == []
    assert close_gap.load_state(ASSET).active_seconds == 500.0


def test_progress_advances_between_refreshes(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save(active=0.0)
    loop = _loop(monkeypatch)

    loop._close_gap_cycle(_confidence(), now=NOW)
    loop._close_gap_cycle(_confidence(), now=NOW + 30)

    assert close_gap.load_state(ASSET).active_seconds == 30.0


def test_both_rails_move_running_to_holding(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    monkeypatch.setattr(bot_loop.cfg, "HARD_MAX_PRICE_XCH", D("0.00005"))
    monkeypatch.setattr(bot_loop.cfg, "HARD_MIN_PRICE_XCH", D("0.00017"))
    _save()
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["state"] == "holding"
    assert close_gap.load_state(ASSET).rails == {"buy": True, "sell": True}


def test_api_change_during_refresh_is_not_overwritten(monkeypatch):
    store = _store(monkeypatch)
    _cfg(monkeypatch)
    _save()
    loop = _loop(monkeypatch)
    real_tick = close_gap.tick

    def tick_then_operator_stops(state, **kwargs):
        new = real_tick(state, **kwargs)
        close_gap.save_state(close_gap.stop(state, now=NOW + 1))
        return new

    monkeypatch.setattr(close_gap, "tick", tick_then_operator_stops)
    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []
    assert close_gap.load_state(ASSET).state == "off"
    assert store


def test_inner_fill_pauses_but_other_tiers_do_not(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save()
    loop = _loop(monkeypatch)

    loop._close_gap_on_fills(
        [{"side": "sell", "tier": "mid", "price": D("0.0002")}], now=1.0
    )
    assert close_gap.load_state(ASSET).state == "running"

    loop._close_gap_on_fills(
        [{"side": "buy", "tier": "inner", "price": D("0.00007")}], now=2.0
    )
    paused = close_gap.load_state(ASSET)
    assert paused.state == "paused"
    assert paused.last_fill == {"side": "buy", "price": "0.00007", "at": 2.0}


def test_inner_fill_switches_refill_to_the_edge_at_once(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy * D("0.98")), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)
    loop._close_gap_cycle(_confidence(), now=NOW)
    assert loop._close_gap_requote_sides

    loop._close_gap_on_fills(
        [{"side": "buy", "tier": "inner", "price": D("0.00007")}], now=NOW + 1
    )

    assert loop.offer_manager.edges[-1] == (buy, sell, True)
    assert loop._close_gap_requote_sides == []


def test_startup_baseline_ignores_tightened_inner_offers(monkeypatch):
    from ladder_sizing import thin_market_slot_price

    _store(monkeypatch)
    _cfg(monkeypatch)
    min_edge = D("0.3577")
    n, k, depth_bps = 20, 4, D("1000")
    for key, value in {
        "MIN_EDGE_BPS": D("3577"),
        "MAX_ACTIVE_BUY_OFFERS": n,
        "MAX_ACTIVE_SELL_OFFERS": n,
        "BUY_INNER_TIER_COUNT": k,
        "SELL_INNER_TIER_COUNT": k,
        "THIN_MARKET_LADDER_DEPTH_BPS": depth_bps,
    }.items():
        monkeypatch.setattr(bot_loop.cfg, key, value, raising=False)
    _save()
    edges = {"buy": D("0.00004605"), "sell": D("0.00017927")}
    rows = [
        {"side": "buy", "price_xch": "0.00008", "tier": "inner"},
        {"side": "sell", "price_xch": "0.00012", "tier": "inner"},
    ]
    for side, edge in edges.items():
        for slot in range(k, k + 3):
            price = thin_market_slot_price(slot, side, edge, depth_bps, n)
            rows.append({"side": side, "price_xch": str(price), "tier": "mid"})
    monkeypatch.setattr(bot_loop, "get_open_offers", lambda cat_asset_id=None: rows)
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    plain_mid = D("0.00011272")
    loop._last_quoted_price = {"buy": plain_mid, "sell": plain_mid}
    loop._ladder_grid_mid = {"buy": D("0"), "sell": D("0")}
    loop._ladder_anchor_plain_mid = {"buy": D("0"), "sell": D("0")}
    current = {
        "buy": edges["buy"] / (1 - min_edge),
        "sell": edges["sell"] / (1 + min_edge),
    }
    loop._get_thin_market_side_mid = lambda side: current[side]

    loop._apply_thin_market_startup_baseline(plain_mid)

    for side in ("buy", "sell"):
        baseline = loop._last_quoted_price[side]
        assert abs(baseline - current[side]) / current[side] < D("0.003")


def test_operator_stop_between_read_and_save_is_not_overwritten(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save(active=0.0)
    loop = _loop(monkeypatch)
    real_load = close_gap.load_state
    calls = {"n": 0}

    def load_then_stopped(asset_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_load(asset_id)
        # The operator's stop landed after the bot's first read.
        stopped = close_gap.stop(real_load(asset_id), now=NOW + 1)
        close_gap.save_state(stopped)
        return stopped

    monkeypatch.setattr(close_gap, "load_state", load_then_stopped)
    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []
    monkeypatch.setattr(close_gap, "load_state", real_load)
    assert close_gap.load_state(ASSET).state == "off"
    assert close_gap.STATE_LOCK.acquire(blocking=False)
    close_gap.STATE_LOCK.release()


def test_store_holds_the_shared_state_lock(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save(active=0.0)
    loop = _loop(monkeypatch)
    held = []
    real_save = close_gap.save_state

    def save_checking_lock(state):
        held.append(close_gap.STATE_LOCK.locked())
        return real_save(state)

    monkeypatch.setattr(close_gap, "save_state", save_checking_lock)
    loop._close_gap_cycle(_confidence(), now=NOW)
    loop._close_gap_cycle(_confidence(), now=NOW + 30)

    assert held and all(held)


def test_unchanged_state_is_not_rewritten_each_refresh(monkeypatch):
    store = _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save("paused", priced={"buy": str(buy), "sell": str(sell)})
    loop = _loop(monkeypatch)
    writes = []
    monkeypatch.setattr(
        database,
        "set_setting",
        lambda key, value: writes.append(key) or store.__setitem__(key, value) or True,
    )

    for i in range(3):
        loop._close_gap_cycle(_confidence(), now=NOW + 30 * i)

    assert writes == []
    assert loop.offer_manager.edges[-1] == (buy, sell, True)


# ---- Stop / Restart return the inner tier to the edge (C3) ----------------


def _edges():
    return BID * (1 + STEP / 10000), ASK * (1 - STEP / 10000)


def _tightened_then(monkeypatch, action):
    """Run at p=0.5 with the inner tier priced there, then stop or restart."""
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell)}, at=1.0)
    with close_gap.STATE_LOCK:
        current = close_gap.load_state(ASSET)
        if action == "stop":
            new = close_gap.stop(current, now=NOW - 5)
        else:
            new = close_gap.start(
                ASSET, 3600, now=NOW - 5, previous=current, fill_watermark=0
            )
        close_gap.save_state(new)
    return buy, sell


def test_stop_requotes_the_inner_tier_back_to_the_edge_once(monkeypatch):
    _tightened_then(monkeypatch, "stop")
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["state"] == "off"
    assert result["requote_sides"] == ["buy", "sell"]
    # Inner slots price from the normal edge (no Close the Gap prices).
    assert loop.offer_manager.edges[-1] == (None, None, False)
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})
    assert [r[0] for r in loop.offer_manager.requotes] == ["buy", "sell"]
    assert all(r[2]["allowed_tiers"] == {"inner"} for r in loop.offer_manager.requotes)
    saved = close_gap.load_state(ASSET)
    assert saved.state == "off"
    assert saved.last_priced == {"buy": None, "sell": None}

    # Returned: off behaves exactly as before, no more requotes.
    loop._requoted_this_cycle = set()
    assert loop._close_gap_cycle(_confidence(), now=NOW + 120)["requote_sides"] == []
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})
    assert len(loop.offer_manager.requotes) == 2


def test_stop_with_a_partial_return_keeps_the_side_owed(monkeypatch):
    _tightened_then(monkeypatch, "stop")
    loop = _loop(monkeypatch)
    loop.offer_manager.result = {
        "offers": [{"trade_id": "t"}] * 6,
        "replaced_count": 6,
        "target_count": 7,
        "original_target_count": 7,
    }
    loop._close_gap_cycle(_confidence(), now=NOW)
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    saved = close_gap.load_state(ASSET)
    assert saved.last_priced["buy"] is not None and saved.last_priced["sell"]
    assert close_gap.return_pending(saved)
    assert saved.last_requote_at["buy"] >= NOW


def test_off_side_already_at_the_edge_is_forgotten_without_a_requote(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy_edge, sell_edge = _edges()
    _save(
        "off",
        priced={"buy": str(buy_edge * D("1.001")), "sell": str(sell_edge)},
    )
    loop = _loop(monkeypatch)

    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == []
    assert close_gap.load_state(ASSET).last_priced == {"buy": None, "sell": None}


def _live_inner(monkeypatch, buy, sell):
    rows = [
        {"side": side, "tier": "inner", "price_xch": str(price)}
        for side, prices in (("buy", buy), ("sell", sell))
        for price in prices
    ]
    monkeypatch.setattr(bot_loop, "get_open_offers", lambda cat_asset_id=None: rows)


def test_return_is_forgotten_when_the_live_inner_tier_is_already_at_the_edge(
    monkeypatch,
):
    """Live 2026-12-22: the tightened offers had expired and the restart built
    a new ladder at the edge, but a return requote stayed due for all of it."""
    _tightened_then(monkeypatch, "stop")
    buy_edge, sell_edge = _edges()
    _live_inner(monkeypatch, [buy_edge], [sell_edge])
    loop = _loop(monkeypatch)

    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == []
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert loop.offer_manager.requotes == []
    assert not close_gap.return_pending(close_gap.load_state(ASSET))


def test_return_stays_owed_while_any_live_inner_offer_is_still_tightened(monkeypatch):
    buy, _sell = _tightened_then(monkeypatch, "stop")
    buy_edge, sell_edge = _edges()
    _live_inner(monkeypatch, [buy_edge, buy], [sell_edge])
    loop = _loop(monkeypatch)

    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == ["buy"]
    saved = close_gap.load_state(ASSET)
    assert saved.last_priced["buy"] is not None
    assert saved.last_priced["sell"] is None


def test_stop_returns_offers_tightened_a_few_at_a_time(monkeypatch):
    """Live 2026-12-28: with few spare coins no pass covered the whole tier, so
    the record still held the starting price and Stop left 23 offers tight."""
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy_edge, sell_edge = _edges()
    buy, sell = _targets("0.5")
    _save("off", priced={"buy": str(buy_edge), "sell": str(sell_edge)})
    _live_inner(monkeypatch, [buy, buy_edge], [sell, sell_edge])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)
    assert result["requote_sides"] == ["buy", "sell"]
    assert close_gap.return_pending(close_gap.load_state(ASSET))

    _live_inner(monkeypatch, [buy_edge], [sell_edge])
    assert loop._close_gap_cycle(_confidence(), now=NOW + 120)["requote_sides"] == []
    assert not close_gap.return_pending(close_gap.load_state(ASSET))


def test_a_first_part_batch_still_owes_a_return(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save("running", active=1800.0)
    loop = _loop(monkeypatch)
    loop.offer_manager.result = {
        "offers": [],
        "cancel_first_count": 5,
        "refresh_paused": True,
        "target_count": 15,
        "original_target_count": 15,
    }
    loop._close_gap_cycle(_confidence(), now=NOW)
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    saved = close_gap.load_state(ASSET)
    buy_edge, sell_edge = _edges()
    # The normal price, not the target: the rest of the tier is still due.
    assert D(saved.last_priced["buy"]) == buy_edge
    assert D(saved.last_priced["sell"]) == sell_edge
    assert close_gap.return_pending(close_gap.stop(saved, now=NOW))


def test_return_stays_owed_while_no_live_inner_offer_is_known(monkeypatch):
    _tightened_then(monkeypatch, "stop")
    _live_inner(monkeypatch, [], [])
    loop = _loop(monkeypatch)

    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == [
        "buy",
        "sell",
    ]


def test_restart_at_zero_requotes_tightened_inner_back_to_the_edge(monkeypatch):
    _tightened_then(monkeypatch, "start")
    loop = _loop(monkeypatch)
    buy_edge, sell_edge = _edges()

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["state"] == "running"
    assert result["requote_sides"] == ["buy", "sell"]
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})
    saved = close_gap.load_state(ASSET)
    # Priced at the p~0 targets, i.e. (almost exactly) the normal edges.
    for side, edge in (("buy", buy_edge), ("sell", sell_edge)):
        price = D(saved.last_priced[side])
        assert abs(price - edge) / edge < D("0.0001")


def test_startup_baseline_ignores_inner_rows_while_a_return_is_pending(monkeypatch):
    _tightened_then(monkeypatch, "stop")
    seen = {}

    def fake_rows(cat_asset_id=None):
        seen["read"] = True
        return [{"side": "buy", "price_xch": "0.00008", "tier": "inner"}]

    monkeypatch.setattr(bot_loop, "get_open_offers", fake_rows)
    monkeypatch.setattr(bot_loop.cfg, "MIN_EDGE_BPS", D("0"), raising=False)
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop._last_quoted_price = {"buy": D("1"), "sell": D("1")}
    loop._ladder_grid_mid = {"buy": D("0"), "sell": D("0")}
    loop._ladder_anchor_plain_mid = {"buy": D("0"), "sell": D("0")}
    loop._get_thin_market_side_mid = lambda side: D("0.00005")

    loop._apply_thin_market_startup_baseline(D("0.0001"))

    # The tightened inner buy was skipped: the side falls back to its mid.
    assert seen and loop._last_quoted_price["buy"] == D("0.00005")


# ---- A requote decided before an operator change does not run (I1) --------


def test_stop_after_decision_cancels_the_tightening_requote(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)
    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"] == ["sell"]

    with close_gap.STATE_LOCK:
        close_gap.save_state(close_gap.stop(close_gap.load_state(ASSET), now=NOW + 1))
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert loop.offer_manager.requotes == []


def test_restart_after_return_decision_cancels_the_return(monkeypatch):
    _tightened_then(monkeypatch, "stop")
    loop = _loop(monkeypatch)
    assert loop._close_gap_cycle(_confidence(), now=NOW)["requote_sides"]

    with close_gap.STATE_LOCK:
        current = close_gap.load_state(ASSET)
        close_gap.save_state(
            close_gap.start(ASSET, 3600, now=NOW + 1, previous=current)
        )
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert loop.offer_manager.requotes == []


def test_stop_during_a_tightening_requote_leaves_the_return_owed(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)
    loop._close_gap_cycle(_confidence(), now=NOW)
    real = loop.offer_manager.requote_side

    def requote_then_stopped(side, price, **kwargs):
        out = real(side, price, **kwargs)
        with close_gap.STATE_LOCK:
            close_gap.save_state(
                close_gap.stop(close_gap.load_state(ASSET), now=NOW + 1)
            )
        return out

    loop.offer_manager.requote_side = requote_then_stopped
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    saved = close_gap.load_state(ASSET)
    assert saved.state == "off"
    assert saved.last_priced["sell"] == str(sell)
    assert close_gap.return_pending(saved)


# ---- Fills recorded outside fill detection pause it (I2) -------------------


def test_recorded_inner_fill_after_the_watermark_pauses(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    FILLS.append({"fill_id": 3, "side": "buy", "price_xch": "0.00005"})
    _save(mark=3)
    loop = _loop(monkeypatch)
    assert loop._close_gap_cycle(_confidence(), now=NOW)["state"] == "running"

    # Startup recovery / cancel-retry reconciliation recorded a new fill.
    FILLS.append({"fill_id": 4, "side": "sell", "price_xch": "0.00015"})
    result = loop._close_gap_cycle(_confidence(), now=NOW + 30)

    assert result["state"] == "paused"
    assert result["requote_sides"] == []
    saved = close_gap.load_state(ASSET)
    assert saved.last_fill["side"] == "sell"
    assert saved.last_fill["price"] == "0.00015"
    assert saved.fill_watermark == 4
    assert loop.offer_manager.edges[-1][2] is True  # refill at the edge


def test_missing_watermark_starts_at_the_current_highest_fill(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    FILLS.append({"fill_id": 9, "side": "buy", "price_xch": "0.00005"})
    _save(mark=None)
    loop = _loop(monkeypatch)

    assert loop._close_gap_cycle(_confidence(), now=NOW)["state"] == "running"
    assert close_gap.load_state(ASSET).fill_watermark == 9


# ---- The whole inner tier per step (I5) ------------------------------------


def test_inner_requote_covers_the_whole_inner_tier(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)
    loop.offer_manager.result = {
        "offers": [{"trade_id": "t"}] * 6,
        "replaced_count": 6,
        "target_count": 7,
        "original_target_count": 7,
        "lineage_pending_count": 6,
    }
    loop._close_gap_cycle(_confidence(), now=NOW)
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    # 0 = uncapped: every inner offer, stragglers included (live 2026-11-22).
    assert loop.offer_manager.requotes[0][2]["max_offers"] == 0
    saved = close_gap.load_state(ASSET)
    # Only 6 of 7 inner offers moved: still due once the cooldown passes.
    assert saved.last_priced["sell"] == str(sell * D("1.02"))
    assert saved.last_requote_at["sell"] >= NOW

    loop.offer_manager.result = dict(
        loop.offer_manager.result, offers=[{"trade_id": "t"}] * 7, replaced_count=7
    )
    loop._requoted_this_cycle = set()
    # The attempt was stamped with wall-clock time; start the next cycle past
    # the cooldown from it, with progress unchanged (bot stopped meanwhile).
    later = saved.last_requote_at["sell"] + 61
    loop._close_gap_state = None
    assert loop._close_gap_cycle(_confidence(), now=later)["requote_sides"] == ["sell"]
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})
    assert len(loop.offer_manager.requotes) == 2
    assert close_gap.load_state(ASSET).last_priced["sell"] == str(sell)


# ---- Progress only advances when inner requotes can happen -----------------


def test_progress_freezes_while_requotes_are_blocked(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save(active=0.0)
    loop = _loop(monkeypatch)
    loop._close_gap_cycle(_confidence(), now=NOW)

    monkeypatch.setattr(bot_loop.cfg, "AUTO_REQUOTE", False)
    loop._close_gap_cycle(_confidence(), now=NOW + 30)
    assert close_gap.load_state(ASSET).active_seconds == 0.0

    monkeypatch.setattr(bot_loop.cfg, "AUTO_REQUOTE", True)
    loop.coin_manager.is_busy = lambda: True
    loop._close_gap_cycle(_confidence(), now=NOW + 60)
    assert close_gap.load_state(ASSET).active_seconds == 0.0

    loop.coin_manager.is_busy = lambda: False
    loop._recovery_is_active = lambda: True
    loop._close_gap_cycle(_confidence(), now=NOW + 90)
    assert close_gap.load_state(ASSET).active_seconds == 0.0

    loop._recovery_is_active = lambda: False
    loop._wallet_sync_stale_cycle = True
    loop._recovery_state = {"wallet_stale_streak": 5}
    loop._close_gap_cycle(_confidence(), now=NOW + 120)
    assert close_gap.load_state(ASSET).active_seconds == 0.0

    loop._wallet_sync_stale_cycle = False
    loop._close_gap_cycle(_confidence(), now=NOW + 150)
    assert close_gap.load_state(ASSET).active_seconds == 30.0


def test_crossing_step_holds_at_the_last_priced_targets(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    # Below the 10 bps clamp on purpose: the guard must still hold, not snap.
    monkeypatch.setattr(bot_loop.cfg, "CLOSE_GAP_MIN_SPREAD_BPS", D("0"))
    held_buy, held_sell = _targets("0.9")
    _save(
        "holding",
        active=1000.0,
        priced={"buy": str(held_buy), "sell": str(held_sell)},
    )
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["targets"] == {"buy": held_buy, "sell": held_sell}
    assert result["requote_sides"] == []


def test_runtime_reset_clears_close_gap_caches():
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop._close_gap_targets = {"buy": D("1"), "sell": D("2")}
    loop._close_gap_return_edges = {"buy": D("1")}
    loop._close_gap_decision = {"mode": "tighten"}
    loop._close_gap_requote_sides = ["buy"]
    try:
        loop._reset_runtime_state()
    except Exception:
        pass  # later, unrelated resets need a fully built loop
    assert loop._close_gap_targets == {"buy": None, "sell": None}
    assert loop._close_gap_return_edges == {}
    assert loop._close_gap_decision is None
    assert loop._close_gap_requote_sides == []


# ---- Fills from before the campaign was armed (live 2026-11-20) ------------

ARMED = 1795135931.0  # 2026-11-20T00:52:11Z
BEFORE = "2026-11-19T12:23:08.000000Z"  # sweep while the bot was stopped
AFTER = "2026-11-20T00:55:00.000000Z"


def _save_armed(mark=0):
    close_gap.save_state(
        close_gap.CloseGapState(
            asset_id=ASSET,
            state="running",
            duration_seconds=1000.0,
            active_seconds=0.0,
            updated_at=ARMED,
            fill_watermark=mark,
            armed_at=ARMED,
        )
    )


def _fill_times(monkeypatch, times):
    monkeypatch.setattr(
        database,
        "get_fill_times",
        lambda ids: {i: times[i] for i in ids if i in times},
    )


def test_cycle_fill_from_before_start_does_not_pause(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save_armed()
    _fill_times(monkeypatch, {1: BEFORE})
    loop = _loop(monkeypatch)

    loop._close_gap_on_fills(
        [{"fill_id": 1, "side": "sell", "tier": "inner", "price": D("0.000143")}],
        now=ARMED + 16,
    )
    assert close_gap.load_state(ASSET).state == "running"


def test_cycle_fill_after_start_still_pauses(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save_armed()
    _fill_times(monkeypatch, {1: BEFORE, 2: AFTER})
    loop = _loop(monkeypatch)

    loop._close_gap_on_fills(
        [
            {"fill_id": 1, "side": "sell", "tier": "inner", "price": D("0.000143")},
            {"fill_id": 2, "side": "buy", "tier": "inner", "price": D("0.00009")},
        ],
        now=ARMED + 200,
    )
    paused = close_gap.load_state(ASSET)
    assert paused.state == "paused"
    assert paused.last_fill["side"] == "buy"


def test_cycle_fill_with_unknown_time_still_pauses(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save_armed()
    _fill_times(monkeypatch, {})
    loop = _loop(monkeypatch)

    loop._close_gap_on_fills(
        [{"side": "sell", "tier": "inner", "price": D("0.000143")}], now=ARMED + 5
    )
    assert close_gap.load_state(ASSET).state == "paused"


def test_recorded_fill_from_before_start_advances_watermark_without_pausing(
    monkeypatch,
):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _save_armed(mark=0)
    FILLS.append(
        {"fill_id": 9, "side": "sell", "price_xch": "0.000143", "filled_at": BEFORE}
    )
    loop = _loop(monkeypatch)

    assert loop._close_gap_cycle(_confidence(), now=ARMED + 30)["state"] == "running"
    saved = close_gap.load_state(ASSET)
    assert saved.state == "running"
    assert saved.fill_watermark == 9


def test_start_and_resume_arm_the_campaign_and_it_survives_reload(monkeypatch):
    _store(monkeypatch)
    started = close_gap.start(ASSET, 3600.0, now=100.0)
    assert started.armed_at == 100.0
    paused = close_gap.record_inner_fill(started, side="buy", price=D("1"), at=150.0)
    resumed = close_gap.resume(paused, now=200.0)
    assert resumed.armed_at == 200.0
    close_gap.save_state(resumed)
    assert close_gap.load_state(ASSET).armed_at == 200.0
    assert close_gap.fill_predates_campaign(resumed, "1970-01-01T00:03:19Z")
    assert not close_gap.fill_predates_campaign(resumed, "1970-01-01T00:03:21Z")
    assert not close_gap.fill_predates_campaign(resumed, None)


# ---- Drift requotes while Close the Gap is engaged -------------------------


def test_inner_only_requote_cap_is_lifted_while_engaged():
    cap = bot_loop.BotLoop._close_gap_inner_requote_cap
    assert cap(6, {"inner"}) == 0
    assert cap(6, {"inner", "mid"}) == 6
    assert cap(6, None) == 6
    assert cap(0, {"inner", "mid"}) == 0


def test_close_gap_engaged_follows_saved_state(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    loop = _loop(monkeypatch)
    assert loop._close_gap_engaged() is False
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell)})
    loop._close_gap_state = None
    assert loop._close_gap_engaged() is True


def test_capped_requote_does_not_count_as_fully_priced():
    fully = bot_loop.BotLoop._close_gap_inner_fully_priced
    capped = {
        "offers": [{"trade_id": "t"}] * 6,
        "target_count": 6,
        "original_target_count": 7,
    }
    assert fully(capped) is False
    assert fully(dict(capped, offers=[{"trade_id": "t"}] * 7)) is True


# ---- Refill during overlapping inner swaps (operator decision 2026-11-22) ---


def test_overlapping_inner_counts_only_offers_above_the_template(monkeypatch):
    _cfg(monkeypatch)
    loop = _loop(monkeypatch)
    offers = [{"tier": "inner"}] * 11 + [{"tier": "outer"}] * 4
    monkeypatch.setattr(database, "get_open_offers", lambda **_k: offers)
    assert loop._close_gap_overlapping_inner("buy") == 11 - loop._close_gap_inner_count(
        "buy"
    )

    monkeypatch.setattr(
        database, "get_open_offers", lambda **_k: [{"tier": "inner"}] * 3
    )
    assert loop._close_gap_overlapping_inner("buy") == 0


def test_overlapping_inner_is_zero_when_the_book_cannot_be_read(monkeypatch):
    _cfg(monkeypatch)
    loop = _loop(monkeypatch)

    def _boom(**_k):
        raise RuntimeError("db")

    monkeypatch.setattr(database, "get_open_offers", _boom)
    assert loop._close_gap_overlapping_inner("sell") == 0


# ---- Refill vs. Close the Gap cancels on the mutation gate (live 2026-11-22) -


def _both_sides_due(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy * D("0.98")), "sell": str(sell * D("1.02"))})
    loop = _loop(monkeypatch)
    result = loop._close_gap_cycle(_confidence(), now=NOW)
    assert sorted(result["requote_sides"]) == ["buy", "sell"]
    return loop


def test_close_gap_yields_one_cycle_when_refill_was_refused(monkeypatch):
    loop = _both_sides_due(monkeypatch)
    loop._wallet_mutations_wait_on_unresolved_operation = lambda: False
    loop._close_gap_yield_to_refill = True

    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert loop.offer_manager.requotes == []
    assert loop._close_gap_yield_to_refill is False
    # The sides stay due: the next decision requotes them.
    result = loop._close_gap_cycle(_confidence(), now=NOW + 1)
    assert sorted(result["requote_sides"]) == ["buy", "sell"]
    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})
    assert len(loop.offer_manager.requotes) == 2


def test_close_gap_stops_once_a_cancel_closes_the_gate(monkeypatch):
    loop = _both_sides_due(monkeypatch)
    loop._wallet_mutations_wait_on_unresolved_operation = lambda: bool(
        loop.offer_manager.requotes
    )

    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert len(loop.offer_manager.requotes) == 1


def test_side_still_staging_new_inner_offers_goes_first(monkeypatch):
    loop = _both_sides_due(monkeypatch)
    loop._wallet_mutations_wait_on_unresolved_operation = lambda: False
    loop._close_gap_overlapping_inner = lambda side: 3 if side == "buy" else 0

    loop._handle_close_gap_requotes(D("0.0001"), {"b1"}, {"s1"})

    assert [side for side, _p, _k in loop.offer_manager.requotes] == ["sell", "buy"]


def test_ladder_short_for_refill_ignores_close_gap_overlap(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    monkeypatch.setattr(bot_loop.cfg, "MAX_ACTIVE_BUY_OFFERS", 4, raising=False)
    monkeypatch.setattr(bot_loop.cfg, "MAX_ACTIVE_SELL_OFFERS", 4, raising=False)
    loop = _loop(monkeypatch)
    full = {"a", "b", "c", "d"}
    loop._close_gap_engaged = lambda: False
    loop._close_gap_overlapping_inner = lambda side: 1
    assert loop._ladder_short_for_refill(full, full) is False
    assert loop._ladder_short_for_refill({"a"}, full) is True
    loop._close_gap_engaged = lambda: True
    assert loop._ladder_short_for_refill(full, full) is True


def test_a_bad_reading_moves_the_sell_target_only_one_step(monkeypatch):
    # Live 2026-11-23 23:13: one of our own cancelled sells was read as the
    # outside ask and the sell target fell 30% in one update.
    _store(monkeypatch)
    _cfg(monkeypatch)
    monkeypatch.setattr(bot_loop.cfg, "CLOSE_GAP_MAX_STEP_BPS", D("500"), raising=False)
    buy, sell = _targets("0.5")
    last_sell = sell * D("1.5")
    _save(priced={"buy": "0.00001", "sell": "0.001"})  # stale: must be ignored
    monkeypatch.setattr(
        bot_loop,
        "get_open_offers",
        lambda **_k: [
            {"side": "sell", "tier": "inner", "price_xch": str(last_sell)},
            {"side": "sell", "tier": "mid", "price_xch": str(sell)},
            {"side": "buy", "tier": "inner", "price_xch": str(buy)},
        ],
    )
    warnings = []
    monkeypatch.setattr(
        bot_loop,
        "log_event",
        lambda level, event, *_a, **_k: warnings.append((level, event)),
    )
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)
    loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["targets"]["sell"] == last_sell * D("0.95")
    assert result["targets"]["buy"] == buy
    # Logged once per held price, as info: the cap is the safety working
    # (live 2026-11-26: a warning every 8 s while requotes lagged).
    assert warnings.count(("info", "close_gap_step_limited")) == 1
    assert ("warning", "close_gap_step_limited") not in warnings


def _live_inner(monkeypatch, buys, sells):
    monkeypatch.setattr(
        bot_loop,
        "get_open_offers",
        lambda **_k: [
            *({"side": "buy", "tier": "inner", "price_xch": str(p)} for p in buys),
            *({"side": "sell", "tier": "inner", "price_xch": str(p)} for p in sells),
            {"side": "sell", "tier": "outer", "price_xch": "0.5"},
        ],
    )


def test_a_side_already_at_target_is_not_requoted_again(monkeypatch):
    # Live 2026-11-24 03:00-03:45: with too few inner coins the requote never
    # filled the whole tier, last_priced stayed stale (buy 0.0000707, sell
    # 0.0001667) and both sides were requoted every five minutes.
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": "0.0000707", "sell": "0.0001667"})
    _live_inner(monkeypatch, [buy, buy], [sell])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []
    saved = close_gap.load_state(ASSET)
    assert saved.last_priced == {"buy": str(buy), "sell": str(sell)}


def test_a_straggler_at_the_old_price_keeps_the_side_due(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _save(priced={"buy": str(buy), "sell": str(sell * D("1.02"))})
    _live_inner(monkeypatch, [buy], [sell, sell * D("1.02")])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == ["sell"]


def test_live_inner_off_target_is_due_even_when_last_priced_matches(monkeypatch):
    # Live 2026-11-27 15:53-16:38: holding, last_priced recorded the buy
    # target, but the live inner buys sat 4% below it (a requote blocked by
    # the safety gate before a restart). Measured only against last_priced,
    # the buy side was never due again and the gap never closed.
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("1")
    _save("holding", active=1000.0, priced={"buy": str(buy), "sell": str(sell)})
    _live_inner(monkeypatch, [buy * D("0.96")], [sell])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == ["buy"]
    assert result["targets"]["buy"] == buy


def test_live_inner_within_one_step_of_target_is_not_requoted(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    buy, sell = _targets("1")
    _save("holding", active=1000.0, priced={"buy": str(buy), "sell": str(sell)})
    _live_inner(monkeypatch, [buy * D("0.998")], [sell])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []


def test_paused_targets_keep_the_one_step_cap(monkeypatch):
    # Simulated 2026-11-27: Close the Gap requotes nothing while paused, but
    # an ordinary drift requote prices the unfilled inner offers at the
    # paused targets. Uncapped, one requote moved the inner buy +1062 bps.
    _store(monkeypatch)
    _cfg(monkeypatch)
    monkeypatch.setattr(bot_loop.cfg, "CLOSE_GAP_MAX_STEP_BPS", D("500"), raising=False)
    buy, sell = _targets("0.5")
    _save("paused", priced={"buy": str(buy), "sell": str(sell)})
    live_buy = buy * D("0.8")
    _live_inner(monkeypatch, [live_buy], [sell])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []
    assert result["targets"]["buy"] == live_buy * D("1.05")
    assert result["targets"]["sell"] == sell


def _ladder_cfg(monkeypatch):
    monkeypatch.setattr(bot_loop.cfg, "MAX_ACTIVE_BUY_OFFERS", 24, raising=False)
    monkeypatch.setattr(bot_loop.cfg, "MAX_ACTIVE_SELL_OFFERS", 24, raising=False)
    monkeypatch.setattr(
        bot_loop.cfg, "THIN_MARKET_LADDER_DEPTH_BPS", D("1000"), raising=False
    )


def test_a_full_inner_ladder_on_its_rungs_is_at_target(monkeypatch):
    # Live 2026-11-24 07:44: seven inner rungs sit about 43 bps apart, so a
    # check against the single target price never passed for a full tier.
    _store(monkeypatch)
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, sell = _targets("0.5")
    buys = bot_loop.BotLoop._close_gap_inner_rungs("buy", buy)
    sells = bot_loop.BotLoop._close_gap_inner_rungs("sell", sell)
    assert len(buys) == 7 and len(sells) == 7
    _save(priced={"buy": "0.0000707", "sell": "0.0001667"})
    _live_inner(monkeypatch, buys + buys[:3], sells[:5])
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == []
    saved = close_gap.load_state(ASSET)
    assert saved.last_priced == {"buy": str(buy), "sell": str(sell)}


def test_an_old_inner_straggler_below_the_rungs_keeps_the_side_due(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, sell = _targets("0.5")
    buys = bot_loop.BotLoop._close_gap_inner_rungs("buy", buy)
    sells = bot_loop.BotLoop._close_gap_inner_rungs("sell", sell)
    _save(priced={"buy": "0.0000707", "sell": str(sell)})
    _live_inner(monkeypatch, buys + [buy * D("0.74")], sells)
    loop = _loop(monkeypatch)

    result = loop._close_gap_cycle(_confidence(), now=NOW)

    assert result["requote_sides"] == ["buy"]


def test_a_price_between_rungs_is_not_at_target(monkeypatch):
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, _sell = _targets("0.5")
    rungs = bot_loop.BotLoop._close_gap_inner_rungs("buy", buy)
    between = (rungs[1] + rungs[2]) / 2
    assert bot_loop.BotLoop._close_gap_live_at_target(rungs, buy, "buy")
    assert not bot_loop.BotLoop._close_gap_live_at_target([between], buy, "buy")


def _drift_loop(monkeypatch, severity_name):
    from reaction_strategy import RequoteSeverity

    loop = _loop(monkeypatch)
    loop._last_quoted_price = {"buy": D("0.00007130"), "sell": D("0.00014000")}
    loop._last_quoted_plain_mid = {"buy": D("0"), "sell": D("0")}
    loop._ladder_grid_mid = {}
    loop._ladder_anchor_plain_mid = {}
    loop._probe_state = {}
    loop._recent_same_price_shock_requote_guard = lambda side, mid: None
    severity = getattr(RequoteSeverity, severity_name)
    loop.offer_manager.should_requote_graduated = lambda side, mid, last: (
        severity if side == "buy" else RequoteSeverity.NONE
    )
    loop._close_gap_engaged = lambda: True
    loop._handle_close_gap_requotes = lambda *a, **k: None
    loop.amm_monitor = SimpleNamespace(notify_quoted_price=lambda *a: None)
    return loop


def test_an_inner_drift_requote_leaves_an_at_target_inner_tier_alone(monkeypatch):
    # Live 2026-11-24 07:44: a 0.6% move of the outside bid edge requoted the
    # inner buys, which Close the Gap had already priced, at the same prices.
    _store(monkeypatch)
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _live_inner(
        monkeypatch,
        bot_loop.BotLoop._close_gap_inner_rungs("buy", buy),
        bot_loop.BotLoop._close_gap_inner_rungs("sell", sell),
    )
    events = []
    monkeypatch.setattr(
        bot_loop, "log_event", lambda level, event, *_a, **_k: events.append(event)
    )
    loop = _drift_loop(monkeypatch, "INNER")
    loop._close_gap_targets = {"buy": buy, "sell": sell}

    loop._handle_requoting(D("0.00007172"), {"b1"}, {"s1"})

    assert loop.offer_manager.requotes == []
    assert "requote_inner_left_to_close_gap" in events
    assert loop._last_quoted_price["buy"] == D("0.00007172")


def test_an_inner_mid_drift_requote_still_moves_the_mid_tier(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _live_inner(
        monkeypatch,
        bot_loop.BotLoop._close_gap_inner_rungs("buy", buy),
        bot_loop.BotLoop._close_gap_inner_rungs("sell", sell),
    )
    loop = _drift_loop(monkeypatch, "INNER_MID")
    loop._close_gap_targets = {"buy": buy, "sell": sell}

    loop._handle_requoting(D("0.00007172"), {"b1"}, {"s1"})

    assert len(loop.offer_manager.requotes) == 1
    side, _price, kwargs = loop.offer_manager.requotes[0]
    assert side == "buy"
    assert kwargs["allowed_tiers"] == {"mid"}


def test_an_inner_drift_requote_still_runs_when_the_inner_tier_is_off_target(
    monkeypatch,
):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _live_inner(monkeypatch, [buy * D("0.74")], [sell])
    loop = _drift_loop(monkeypatch, "INNER")
    loop._close_gap_targets = {"buy": buy, "sell": sell}

    loop._handle_requoting(D("0.00007172"), {"b1"}, {"s1"})

    assert len(loop.offer_manager.requotes) == 1
    assert loop.offer_manager.requotes[0][2]["allowed_tiers"] == {"inner"}


# ---- Watchdog: Close the Gap inner sells are not misfit coins --------------
# Live 2026-11-24 22:18: inner sells repriced ~15% below the sell edge carried
# ~2.61 XCH instead of the 3.07 XCH tier size, the watchdog called them
# misfit coins and its auto-heal began cancelling them.


def _sizing_loop(edge):
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.offer_manager = SimpleNamespace(
        _thin_market_edges={} if edge is None else {"sell": edge, "buy": D("0.00005")}
    )
    return loop


def _sell(tier, price, size_cat):
    price = D(price)
    size_cat = D(size_cat)
    return {
        "tier": tier,
        "price": price,
        "size_cat": str(size_cat),
        "size_xch": size_cat * price,
        "trade_id": f"{tier}-{price}",
    }


def test_without_a_prep_coin_size_offers_are_left_unchanged(monkeypatch):
    monkeypatch.setattr(
        bot_loop, "_cat_prep_tier_sizes_mojos", lambda: {}, raising=False
    )
    loop = _sizing_loop(None)
    offers = [_sell("inner", "0.000121", "21596"), _sell("mid", "0.0002", "12800")]

    assert (
        loop._close_gap_sell_sizes_by_prep_coin(offers, {"inner": D("3.0717")})
        == offers
    )


# Live 2026-11-25 18:05: the Dexie sell edge sat at ~0.000195 while inner CAT
# coins are split for the normal ladder price (~0.000142), so valuing them at
# the edge made every tier-correct inner sell look ~37% too big.


@pytest.mark.parametrize("tier", ["inner", "mid", "outer", "extreme"])
def test_sells_are_judged_against_their_own_prep_tier_size(monkeypatch, tier):
    from ladder_watchdog import audit_ladder_shape

    prep_cat_mojos = 21596396  # what coin prep splits for an inner sell coin
    monkeypatch.setattr(
        bot_loop,
        "_cat_prep_tier_sizes_mojos",
        lambda: {tier: prep_cat_mojos},
        raising=False,
    )
    monkeypatch.setattr(bot_loop.cfg, "CAT_DECIMALS", 3, raising=False)
    loop = _sizing_loop(D("0.0001947"))
    offers = [
        _sell(tier, "0.0001210", "21596.396"),
        _sell(tier, "0.0001242", "21596.396"),
    ]

    adjusted = loop._close_gap_sell_sizes_by_prep_coin(offers, {tier: D("3.0717")})
    result = audit_ladder_shape(
        side="sell",
        offers=adjusted,
        tier_sizes_xch={tier: D("3.0717")},
        tier_counts={tier: 2},
    )

    assert not [i for i in result.issues if i.code == "ladder_size_taper_violated"]


@pytest.mark.parametrize("tier", ["inner", "mid", "outer", "extreme"])
def test_a_sell_coin_far_from_its_prep_tier_size_is_still_flagged(monkeypatch, tier):
    from ladder_watchdog import audit_ladder_shape

    monkeypatch.setattr(
        bot_loop,
        "_cat_prep_tier_sizes_mojos",
        lambda: {tier: 21596396},
        raising=False,
    )
    monkeypatch.setattr(bot_loop.cfg, "CAT_DECIMALS", 3, raising=False)
    loop = _sizing_loop(D("0.0001947"))

    result = audit_ladder_shape(
        side="sell",
        offers=loop._close_gap_sell_sizes_by_prep_coin(
            [_sell(tier, "0.0001210", "14000")], {tier: D("3.0717")}
        ),
        tier_sizes_xch={tier: D("3.0717")},
        tier_counts={tier: 1},
    )

    assert [i for i in result.issues if i.code == "ladder_size_taper_violated"]


# ---- A requote that creates nothing must not hold off coin top-up ----------
# Live 2026-11-25 18:27-19:18: a mid sell drift requote found no spare mid CAT
# coin and created nothing every cycle, but each attempt restarted the 90s
# wallet-settle wait, so coin top-up never ran to make the coins it needed.


def _zero_progress_loop(monkeypatch):
    _store(monkeypatch)
    _cfg(monkeypatch)
    _ladder_cfg(monkeypatch)
    buy, sell = _targets("0.5")
    _live_inner(
        monkeypatch,
        bot_loop.BotLoop._close_gap_inner_rungs("buy", buy),
        bot_loop.BotLoop._close_gap_inner_rungs("sell", sell),
    )
    loop = _drift_loop(monkeypatch, "INNER_MID")
    loop._close_gap_targets = {"buy": buy, "sell": sell}
    loop._emit_coin_update = lambda *a, **k: None
    loop._last_bulk_create_time = 0
    return loop


def test_a_requote_that_creates_no_offers_leaves_the_settle_wait_alone(monkeypatch):
    loop = _zero_progress_loop(monkeypatch)
    loop.offer_manager.result = {
        "offers": [],
        "replaced_count": 0,
        "target_count": 6,
        "original_target_count": 7,
    }

    loop._handle_requoting(D("0.00007172"), {"b1"}, {"s1"})

    assert len(loop.offer_manager.requotes) == 1
    assert loop._last_bulk_create_time == 0


def test_a_requote_that_creates_offers_still_starts_the_settle_wait(monkeypatch):
    loop = _zero_progress_loop(monkeypatch)

    loop._handle_requoting(D("0.00007172"), {"b1"}, {"s1"})

    assert loop._last_bulk_create_time > 0


def test_an_inner_sell_that_spends_only_part_of_its_coin_is_not_flagged(monkeypatch):
    # An inner sell near the edge spends exactly tier/price CAT and Sage
    # returns the rest of the coin as change, so its CAT amount sits well
    # below the prep coin size while its XCH value is exactly the tier size.
    from ladder_watchdog import audit_ladder_shape

    monkeypatch.setattr(
        bot_loop,
        "_cat_prep_tier_sizes_mojos",
        lambda: {"inner": 21596396},
        raising=False,
    )
    monkeypatch.setattr(bot_loop.cfg, "CAT_DECIMALS", 3, raising=False)
    loop = _sizing_loop(None)
    edge_price = D("0.0001947")
    offers = [_sell("inner", str(edge_price), str(D("3.0717") / edge_price))]

    result = audit_ladder_shape(
        side="sell",
        offers=loop._close_gap_sell_sizes_by_prep_coin(offers, {"inner": D("3.0717")}),
        tier_sizes_xch={"inner": D("3.0717")},
        tier_counts={"inner": 1, "mid": 0, "outer": 0, "extreme": 0},
    )

    assert not [i for i in result.issues if i.code == "ladder_size_taper_violated"]


def test_a_requote_paused_on_its_staged_children_is_not_a_failure(monkeypatch):
    # A forced requote whose staged children are still waiting to be seen
    # returns refresh_paused with no offers. Treating that as a failed
    # requote set the failure backoff, which cleared the force flag and
    # blocked ladder refill on that side for 90s+.
    loop = _zero_progress_loop(monkeypatch)
    loop._force_requote = {"buy": True, "sell": False}
    loop._requote_failure_backoff_until = {}
    loop.offer_manager.result = {
        "offers": [],
        "fully_replaced": False,
        "replaced_count": 0,
        "target_count": 3,
        "original_target_count": 3,
        "pending_cancel_count": 0,
        "failed_cancel_count": 0,
        "tier_filter_drained": False,
        "refresh_paused": True,
    }

    loop._handle_requoting(D("0.00007200"), {"b1"}, {"s1"})

    assert len(loop.offer_manager.requotes) == 1
    assert not loop._requote_failure_backoff_until.get("buy")
    assert loop._force_requote["buy"] is True
