"""Close the Gap: bot-loop integration (tick, targets, inner requotes, fills)."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

import bot_loop
import close_gap
import database

ASSET = "cd" * 32
NOW = 1_000_000.0
BID = D("0.000046")
ASK = D("0.000179449")
STEP = D("10")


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


def _save(state="running", *, active=500.0, priced=None, requoted=None, at=0.0):
    close_gap.save_state(
        close_gap.CloseGapState(
            asset_id=ASSET,
            state=state,
            duration_seconds=1000.0,
            active_seconds=active,
            last_priced=priced,
            last_requote_at=requoted,
            updated_at=at,
        )
    )


class _Offers:
    def __init__(self):
        self.edges = []
        self.requotes = []

    def set_close_gap_inner_edges(self, buy, sell, *, refill_at_edge):
        self.edges.append((buy, sell, refill_at_edge))

    def requote_side(self, side, current_price, **kwargs):
        self.requotes.append((side, current_price, kwargs))
        return {"offers": [{"trade_id": "t"}], "replaced_count": 1, "target_count": 1}


def _loop(monkeypatch):
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.offer_manager = _Offers()
    loop.risk_manager = SimpleNamespace(
        get_adjusted_spread=lambda side: D("0.05"),
        should_enable_side=lambda side, mid: True,
    )
    loop.fill_tracker = SimpleNamespace(should_protect_side=lambda side: False)
    loop.coin_manager = SimpleNamespace(snapshot_coins=lambda reason: None)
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
    _save(priced={"buy": "0.00001", "sell": "0.001"})
    loop = _loop(monkeypatch)
    buy, sell = _targets("0.5")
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
