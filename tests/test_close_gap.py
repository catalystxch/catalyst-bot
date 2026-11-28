"""Close the Gap: state machine, progress and target maths."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import close_gap
import database

ASSET = "ab" * 32

_ARGS = dict(
    bid_edge=D("0.00004605"),
    ask_edge=D("0.00017927"),
    trusted_bid=D("0.000046"),
    trusted_ask=D("0.000179449"),
    min_spread_bps=D("100"),
    hard_min=D("0"),
    hard_max=D("0"),
)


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


def test_targets_at_zero_and_full_progress():
    buy, sell, _ = close_gap.inner_targets(p=D("0"), **_ARGS)
    assert (buy, sell) == (D("0.00004605"), D("0.00017927"))
    mid = (D("0.000046") + D("0.000179449")) / 2
    buy, sell, rails = close_gap.inner_targets(p=D("1"), **_ARGS)
    assert buy == mid * (1 - D("0.005")) and sell == mid * (1 + D("0.005"))
    assert rails == {"buy": False, "sell": False}


def test_targets_follow_a_moving_outside_book_without_crossing():
    buy, sell, _ = close_gap.inner_targets(
        bid_edge=D("0.0001"),
        ask_edge=D("0.000102"),
        trusted_bid=D("0.0000999"),
        trusted_ask=D("0.0001021"),
        p=D("0.9"),
        min_spread_bps=D("100"),
        hard_min=D("0"),
        hard_max=D("0"),
    )
    assert buy < sell and buy < D("0.0001021") and sell > D("0.0000999")


def test_rails_hold_a_side_and_both_blocked_means_holding():
    args = dict(_ARGS, hard_min=D("0.00013"), hard_max=D("0.00009"))
    buy, sell, rails = close_gap.inner_targets(p=D("1"), **args)
    assert sell == D("0.00013") and buy == D("0.00009")
    assert rails == {"buy": True, "sell": True}


def test_crossing_guard_holds_at_edges():
    # Interpolated targets would cross; refuse the step and hold at the edges.
    buy, sell, _ = close_gap.inner_targets(
        bid_edge=D("0.0001"),
        ask_edge=D("0.000101"),
        trusted_bid=D("0.0001"),
        trusted_ask=D("0.000101"),
        p=D("1"),
        min_spread_bps=D("-5000"),
        hard_min=D("0"),
        hard_max=D("0"),
    )
    assert (buy, sell) == (D("0.0001"), D("0.000101"))


def test_progress_counts_only_active_usable_time():
    s = close_gap.start(ASSET, 3600, now=1000.0)
    for t in range(1100, 1901, 100):  # +900 in capped steps
        s = close_gap.tick(s, now=float(t), bot_running=True, market_usable=True)
    s = close_gap.tick(s, now=2800.0, bot_running=True, market_usable=False)
    s = close_gap.tick(s, now=3700.0, bot_running=False, market_usable=True)
    assert close_gap.progress(s) == D("0.25")


def test_running_becomes_holding_at_full_progress():
    s = close_gap.start(ASSET, 900, now=0.0)
    for t in range(100, 1001, 100):
        s = close_gap.tick(s, now=float(t), bot_running=True, market_usable=True)
    assert s.state == "holding" and close_gap.progress(s) == 1


def test_inner_fill_pauses_and_resume_continues():
    s = close_gap.start(ASSET, 3600, now=0.0)
    s = close_gap.record_inner_fill(s, side="buy", price=D("0.00007"), at=10.0)
    assert s.state == "paused" and s.last_fill["side"] == "buy"
    s2 = close_gap.tick(s, now=1000.0, bot_running=True, market_usable=True)
    assert s2.active_seconds == s.active_seconds
    assert close_gap.resume(s2, now=1000.0).state == "running"


def test_stop_clears_counters_but_keeps_last_priced():
    s = close_gap.start(ASSET, 3600, now=0.0)
    s = close_gap.tick(s, now=100.0, bot_running=True, market_usable=True)
    s = close_gap.with_priced(s, "sell", D("0.00014"), 50.0)
    s = close_gap.stop(s, now=200.0)
    assert s.state == "off" and s.active_seconds == 0 and s.last_fill is None
    # The inner tier still sits at the tightened price until returned.
    assert s.last_priced == {"buy": None, "sell": "0.00014"}
    assert s.last_requote_at["sell"] == 50.0
    assert close_gap.return_pending(s)
    s = close_gap.with_cleared_priced(s, "sell", 300.0)
    assert not close_gap.return_pending(s)
    assert s.last_requote_at["sell"] == 300.0


def test_restart_carries_last_priced_and_sets_fill_watermark():
    s = close_gap.start(ASSET, 3600, now=0.0, fill_watermark=3)
    s = close_gap.with_priced(s, "buy", D("0.00008"), 5.0)
    s = close_gap.stop(s, now=10.0)
    restarted = close_gap.start(ASSET, 7200, now=20.0, previous=s, fill_watermark=9)
    assert restarted.state == "running" and restarted.active_seconds == 0
    assert restarted.last_priced["buy"] == "0.00008"
    assert restarted.fill_watermark == 9


def test_resume_moves_the_fill_watermark():
    s = close_gap.start(ASSET, 3600, now=0.0, fill_watermark=3)
    s = close_gap.record_inner_fill(s, side="buy", price=D("1"), at=1.0)
    assert close_gap.resume(s, now=2.0, fill_watermark=7).fill_watermark == 7
    # Unknown: the bot loop re-reads the current highest fill id.
    assert close_gap.resume(s, now=2.0).fill_watermark is None


def test_fill_watermark_round_trips(monkeypatch):
    _store(monkeypatch)
    s = close_gap.start(ASSET, 3600, now=0.0, fill_watermark=42)
    assert close_gap.save_state(s)
    assert close_gap.load_state(ASSET).fill_watermark == 42


def test_load_and_save_failures_are_logged(monkeypatch):
    store = _store(monkeypatch)
    logged = []
    monkeypatch.setattr(
        close_gap,
        "slog",
        lambda cat, msg, data=None, level="info": logged.append(level),
    )
    store[f"close_gap_state:{ASSET}"] = "{not json"
    assert close_gap.load_state(ASSET).state == "off"
    monkeypatch.setattr(close_gap.database, "set_setting", lambda k, v: False)
    assert close_gap.save_state(close_gap.start(ASSET, 3600, now=0.0)) is False
    assert logged == ["warning", "warning"]


def test_restart_after_downtime_keeps_progress(monkeypatch):
    _store(monkeypatch)
    s = close_gap.start(ASSET, 3600, now=0.0)
    for t in range(100, 601, 100):  # +600 in capped steps
        s = close_gap.tick(s, now=float(t), bot_running=True, market_usable=True)
    close_gap.save_state(s)
    loaded = close_gap.load_state(ASSET)
    # First tick after a 10-hour gap must not count the gap.
    loaded = close_gap.tick(
        loaded, now=600.0 + 36000, bot_running=True, market_usable=True
    )
    assert close_gap.progress(loaded) == D("600") / D("3600")


def test_market_usable_rejects_held_and_manual_prices():
    ok = SimpleNamespace(data_valid=True, reason_codes=("insufficient_ask_depth",))
    held = SimpleNamespace(
        data_valid=True, reason_codes=("holding_last_trusted_price",)
    )
    manual = SimpleNamespace(
        data_valid=True, reason_codes=("using_manual_reference_price",)
    )
    assert close_gap.market_usable(ok) and not close_gap.market_usable(held)
    assert not close_gap.market_usable(manual) and not close_gap.market_usable(None)


def test_start_rejects_bad_durations():
    for bad in (0, -1, 60, 899, 31 * 86400):
        with pytest.raises(ValueError):
            close_gap.start(ASSET, bad, now=0.0)


def test_unreadable_state_loads_as_off(monkeypatch):
    store = _store(monkeypatch)
    store[f"close_gap_state:{ASSET}"] = "{not json"
    assert close_gap.load_state(ASSET).state == "off"


def test_missing_state_loads_as_off(monkeypatch):
    _store(monkeypatch)
    assert close_gap.load_state(ASSET).state == "off"


def test_rails_and_priced_round_trip(monkeypatch):
    _store(monkeypatch)
    s = close_gap.start(ASSET, 3600, now=0.0)
    s = close_gap.with_rails(s, {"buy": True, "sell": False})
    s = close_gap.with_priced(s, "buy", D("0.0001"), 5.0)
    assert close_gap.save_state(s) is True
    loaded = close_gap.load_state(ASSET)
    assert loaded.rails == {"buy": True, "sell": False}
    assert loaded.last_priced["buy"] == "0.0001"
    assert loaded.last_requote_at["buy"] == 5.0
    assert loaded.state == "running" and loaded.last_tick_at is None


def test_rail_with_crossing_guard_respects_hard_limits():
    # Inverted limits drive the railed targets across (buy 0.00009 > sell
    # 0.00008), so the guard falls back to the edges; the fallback buy edge
    # (0.0001) breaches hard_max and must be re-clamped, with matching flags.
    buy, sell, rails = close_gap.inner_targets(
        bid_edge=D("0.0001"),
        ask_edge=D("0.0002"),
        trusted_bid=D("0.00006"),
        trusted_ask=D("0.00008"),
        p=D("1"),
        min_spread_bps=D("-5000"),
        hard_min=D("0.00008"),
        hard_max=D("0.00009"),
    )
    assert buy <= D("0.00009") and sell >= D("0.00008")
    assert (buy, sell) == (D("0.00009"), D("0.0002"))
    assert rails == {"buy": True, "sell": False}
    # Unrailed fallback: crossing guard alone reports no rails.
    _, _, rails = close_gap.inner_targets(
        bid_edge=D("0.0001"),
        ask_edge=D("0.000101"),
        trusted_bid=D("0.0001"),
        trusted_ask=D("0.000101"),
        p=D("1"),
        min_spread_bps=D("-5000"),
        hard_min=D("0"),
        hard_max=D("0"),
    )
    assert rails == {"buy": False, "sell": False}


def test_start_accepts_the_duration_bounds():
    assert close_gap.start(ASSET, 900, now=0.0).duration_seconds == 900
    assert close_gap.start(ASSET, 30 * 86400, now=0.0).state == "running"


def test_crossing_step_holds_at_previously_priced_targets():
    # A zero floor makes buy == sell at p=1: refused, held where last quoted.
    kwargs = dict(
        bid_edge=D("0.0001"),
        ask_edge=D("0.0002"),
        trusted_bid=D("0.0001"),
        trusted_ask=D("0.0002"),
        p=D("1"),
        min_spread_bps=D("0"),
        hard_min=D("0"),
        hard_max=D("0"),
    )
    buy, sell, _ = close_gap.inner_targets(
        **kwargs, hold_buy=D("0.00014"), hold_sell=D("0.00016")
    )
    assert (buy, sell) == (D("0.00014"), D("0.00016"))
    # Nothing priced yet: fall back to the edges.
    assert close_gap.inner_targets(**kwargs)[:2] == (D("0.0001"), D("0.0002"))
    # A crossed hold is not held either.
    buy, sell, _ = close_gap.inner_targets(
        **kwargs, hold_buy=D("0.00016"), hold_sell=D("0.00014")
    )
    assert (buy, sell) == (D("0.0001"), D("0.0002"))


def test_tick_caps_credited_gap():
    s = close_gap.start(ASSET, 100000, now=0.0)
    s = close_gap.tick(s, now=0.0, bot_running=True, market_usable=True)
    before = s.active_seconds
    s = close_gap.tick(s, now=10000.0, bot_running=True, market_usable=True)
    assert s.active_seconds - before == close_gap.MAX_TICK_GAP_SECONDS == 120


def test_tight_outside_spread_never_moves_away_from_market():
    buy, sell, _ = close_gap.inner_targets(
        bid_edge=D("0.0001"),
        ask_edge=D("0.00010050"),
        trusted_bid=D("0.0001"),
        trusted_ask=D("0.00010050"),
        p=D("1"),
        min_spread_bps=D("100"),
        hard_min=D("0"),
        hard_max=D("0"),
    )
    assert buy >= D("0.0001") and sell <= D("0.00010050")


def test_close_gap_settings_are_clamped_with_a_warning(monkeypatch):
    import config
    import super_log

    logged = []
    monkeypatch.setattr(
        super_log,
        "slog",
        lambda cat, msg, data=None, level="info": logged.append((cat, level)),
    )
    for raw, want in (("0", "10"), ("-5", "10"), ("99999", "5000"), ("100", "100")):
        monkeypatch.setenv("CLOSE_GAP_MIN_SPREAD_BPS", raw)
        got = config._clamped_decimal("CLOSE_GAP_MIN_SPREAD_BPS", "100", "10", "5000")
        assert got == D(want), raw
    for raw, want in (("0", "10"), ("5000", "1000"), ("50", "50")):
        monkeypatch.setenv("CLOSE_GAP_REQUOTE_STEP_BPS", raw)
        got = config._clamped_decimal("CLOSE_GAP_REQUOTE_STEP_BPS", "50", "10", "1000")
        assert got == D(want), raw
    assert logged == [("CONFIG", "warning")] * 5


def test_inner_fills_after_watermark_reads_the_fills_table(monkeypatch, tmp_path):
    import importlib

    db = importlib.import_module("database")
    db.close_connection()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "cg.db"))
    try:
        db.init_database()
        conn = db.get_connection()
        rows = [
            ("t-inner-old", "buy", "inner", ASSET),
            ("t-mid", "sell", "mid", ASSET),
            ("t-inner-new", "sell", "inner", ASSET.upper()),
            ("t-other-asset", "buy", "inner", "ef" * 32),
            ("t-unknown-tier", "buy", "unknown", ASSET),
        ]
        for trade_id, side, tier, asset in rows:
            conn.execute(
                """INSERT INTO fills (
                       trade_id, side, price_xch, size_xch, size_cat,
                       filled_at, cat_asset_id, tier, verification_status
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trade_id,
                    side,
                    "0.0001",
                    "1",
                    "10000",
                    "2026-11-18 00:00:00",
                    asset,
                    tier,
                    "legacy",
                ),
            )
        conn.execute(
            """INSERT INTO offers (trade_id, side, price_xch, size_xch, size_cat,
                   tier, status, created_at, cat_asset_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "t-unknown-tier",
                "buy",
                "0.0001",
                "1",
                "10000",
                "inner",
                "filled",
                "2026-11-18 00:00:00",
                ASSET,
            ),
        )
        conn.commit()
        assert db.get_max_fill_id(ASSET) == 5
        found = db.get_inner_fills_after(ASSET, 1)
        assert [f["trade_id"] for f in found] == ["t-inner-new", "t-unknown-tier"]
        assert db.get_inner_fills_after(ASSET, 5) == []
        assert db.get_max_fill_id("12" * 32) == 0
    finally:
        db.close_connection()
