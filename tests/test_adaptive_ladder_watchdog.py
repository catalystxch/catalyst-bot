"""Regression coverage for the runtime ladder watchdog's live target."""

from __future__ import annotations

import threading
from decimal import Decimal
from types import SimpleNamespace

import pytest

import bot_loop
import config
import database
import ladder_watchdog


def test_watchdog_values_non_inner_prep_coins_even_when_close_gap_is_off(monkeypatch):
    """Normal repricing also changes the XCH value of a correct CAT coin."""
    row = {
        "trade_id": "mid-sell",
        "price_xch": "0.1",
        "size_xch": "2",
        "size_cat": "20",
        "tier": "mid",
    }
    monkeypatch.setattr(
        database, "get_open_offers", lambda **kw: [row] if kw["side"] == "sell" else []
    )
    monkeypatch.setattr(database, "get_locked_coins", lambda *_a, **_k: [])
    monkeypatch.setattr(bot_loop, "_get_wallet_confirmed_locked_coin_ids", set)
    monkeypatch.setattr(bot_loop, "_cat_prep_tier_sizes_mojos", lambda: {"mid": 20000})
    monkeypatch.setattr(bot_loop.cfg, "CAT_DECIMALS", 3)
    monkeypatch.setattr(config, "get_buy_tier_size_xch", lambda _t: "0")
    monkeypatch.setattr(
        config, "get_sell_tier_size_xch", lambda t: "4" if t == "mid" else "0"
    )
    for side in ("BUY", "SELL"):
        for tier in ("INNER", "MID", "OUTER", "EXTREME"):
            monkeypatch.setattr(
                bot_loop.cfg,
                f"{side}_{tier}_TIER_COUNT",
                int(side == "SELL" and tier == "MID"),
            )
    issues = []
    real_audit = ladder_watchdog.run_periodic_audit

    def audit(**kwargs):
        found = real_audit(**kwargs)
        issues.extend(found)
        return found

    monkeypatch.setattr(ladder_watchdog, "run_periodic_audit", audit)
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.coin_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _xch_total_coins=0,
        _cat_total_coins=1,
        _xch_coins=0,
        _cat_coins=0,
        _xch_locked_coins=0,
        _cat_locked_coins=1,
        _get_live_offer_targets=lambda: {"buy": 0, "sell": 1},
    )
    loop.fill_tracker = SimpleNamespace(_last_fill_time={})
    loop._watchdog_post_fill_cooldown_secs = 60
    loop._watchdog_violation_streaks = {}
    loop._watchdog_persistence_threshold = 5
    loop._event_bus = None
    loop._loop_count = 10
    loop._close_gap_engaged = lambda: False

    loop._run_ladder_watchdog()
    assert not [i for i in issues if i.code == "ladder_size_taper_violated"]
    assert Decimal(row["size_xch"]) == Decimal(
        "2"
    )  # audit must not change live economics


def test_watchdog_audits_the_effective_adaptive_target(monkeypatch):
    """A healthy capacity-capped book must not be compared with its ceiling."""

    rows = [
        {
            "trade_id": f"trade-{side}-{index}",
            "price_xch": str(100 - index if side == "buy" else 100 + index),
            "size_xch": "1",
            "tier": "inner",
        }
        for side in ("buy", "sell")
        for index in range(11)
    ]

    def get_open_offers(*, side, cat_asset_id):
        assert cat_asset_id == "adaptive-watchdog-cat"
        return [row for row in rows if f"-{side}-" in row["trade_id"]]

    captured = {}

    def run_periodic_audit(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(database, "get_open_offers", get_open_offers)
    monkeypatch.setattr(database, "get_locked_coins", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(bot_loop, "_get_wallet_confirmed_locked_coin_ids", set)
    monkeypatch.setattr(ladder_watchdog, "run_periodic_audit", run_periodic_audit)
    monkeypatch.setattr(config, "get_buy_tier_size_xch", lambda _tier: "1")
    monkeypatch.setattr(config, "get_sell_tier_size_xch", lambda _tier: "1")

    cfg = bot_loop.cfg
    monkeypatch.setattr(cfg, "CAT_ASSET_ID", "adaptive-watchdog-cat")
    for side in ("BUY", "SELL"):
        monkeypatch.setattr(cfg, f"{side}_INNER_TIER_COUNT", 14)
        monkeypatch.setattr(cfg, f"{side}_MID_TIER_COUNT", 13)
        monkeypatch.setattr(cfg, f"{side}_OUTER_TIER_COUNT", 11)
        monkeypatch.setattr(cfg, f"{side}_EXTREME_TIER_COUNT", 7)

    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.coin_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _xch_total_coins=100,
        _cat_total_coins=100,
        _xch_coins=89,
        _cat_coins=89,
        _xch_locked_coins=11,
        _cat_locked_coins=11,
        _get_live_offer_targets=lambda: {"buy": 11, "sell": 11},
    )
    loop.fill_tracker = SimpleNamespace(_last_fill_time={})
    loop._watchdog_post_fill_cooldown_secs = 60
    loop._watchdog_violation_streaks = {}
    loop._watchdog_persistence_threshold = 5
    loop._event_bus = None
    loop._loop_count = 10

    loop._run_ladder_watchdog()

    assert captured["buy_tier_counts"] == {
        "inner": 11,
        "mid": 0,
        "outer": 0,
        "extreme": 0,
    }
    assert captured["sell_tier_counts"] == {
        "inner": 11,
        "mid": 0,
        "outer": 0,
        "extreme": 0,
    }


def test_watchdog_expects_close_gap_inner_overlap(monkeypatch):
    """Close the Gap may stage inner children beside their parents.

    The overlapping parents awaiting cancel are allowed, so the watchdog must
    widen the inner tier by that overlap instead of warning about the count.
    """

    def get_open_offers(*, side, cat_asset_id):
        return []

    captured = {}

    def run_periodic_audit(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(database, "get_open_offers", get_open_offers)
    monkeypatch.setattr(database, "get_locked_coins", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(bot_loop, "_get_wallet_confirmed_locked_coin_ids", set)
    monkeypatch.setattr(ladder_watchdog, "run_periodic_audit", run_periodic_audit)
    monkeypatch.setattr(config, "get_buy_tier_size_xch", lambda _tier: "1")
    monkeypatch.setattr(config, "get_sell_tier_size_xch", lambda _tier: "1")

    cfg = bot_loop.cfg
    for side in ("BUY", "SELL"):
        monkeypatch.setattr(cfg, f"{side}_INNER_TIER_COUNT", 7)
        monkeypatch.setattr(cfg, f"{side}_MID_TIER_COUNT", 7)
        monkeypatch.setattr(cfg, f"{side}_OUTER_TIER_COUNT", 6)
        monkeypatch.setattr(cfg, f"{side}_EXTREME_TIER_COUNT", 4)

    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.coin_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _xch_total_coins=0,
        _cat_total_coins=0,
        _xch_coins=0,
        _cat_coins=0,
        _xch_locked_coins=0,
        _cat_locked_coins=0,
        _get_live_offer_targets=lambda: {"buy": 24, "sell": 24},
    )
    loop.fill_tracker = SimpleNamespace(_last_fill_time={})
    loop._watchdog_post_fill_cooldown_secs = 60
    loop._watchdog_violation_streaks = {}
    loop._watchdog_persistence_threshold = 5
    loop._event_bus = None
    loop._loop_count = 10
    loop._close_gap_engaged = lambda: True
    loop._close_gap_overlapping_inner = lambda side: 3 if side == "sell" else 0

    loop._run_ladder_watchdog()

    assert captured["sell_tier_counts"] == {
        "inner": 10,
        "mid": 7,
        "outer": 6,
        "extreme": 4,
    }
    assert captured["buy_tier_counts"]["inner"] == 7


def test_auto_heal_cancels_only_offers_flagged_on_every_pass(monkeypatch):
    """The streak counts passes per side and code, so a run of short-lived
    states flagging different offers each pass reached the auto-heal threshold
    and ShapeFix cancelled whatever that last pass named, healthy or not."""

    passes = iter([["stuck", "a"], ["stuck", "b"], ["stuck", "c"]])

    def run_periodic_audit(**_kwargs):
        tids = next(passes)
        return [
            ladder_watchdog.Issue(
                severity=ladder_watchdog.Severity.WARN,
                code="ladder_size_taper_violated",
                message="sell ladder has offers whose size does not match",
                suggested_action="cancel",
                details={"side": "sell", "violations": [], "trade_ids": tids},
            )
        ]

    monkeypatch.setattr(database, "get_open_offers", lambda **_k: [])
    monkeypatch.setattr(database, "get_locked_coins", lambda *_a, **_k: [])
    monkeypatch.setattr(bot_loop, "_get_wallet_confirmed_locked_coin_ids", set)
    monkeypatch.setattr(ladder_watchdog, "run_periodic_audit", run_periodic_audit)
    monkeypatch.setattr(config, "get_buy_tier_size_xch", lambda _tier: "1")
    monkeypatch.setattr(config, "get_sell_tier_size_xch", lambda _tier: "1")

    flows = []
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.coin_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _xch_total_coins=0,
        _cat_total_coins=0,
        _xch_coins=0,
        _cat_coins=0,
        _xch_locked_coins=0,
        _cat_locked_coins=0,
        _get_live_offer_targets=lambda: {"buy": 24, "sell": 24},
    )
    loop.fill_tracker = SimpleNamespace(_last_fill_time={})
    loop._watchdog_post_fill_cooldown_secs = 60
    loop._watchdog_violation_streaks = {}
    loop._watchdog_persistence_threshold = 1
    loop._watchdog_auto_heal_threshold = 3
    loop._watchdog_auto_healed = set()
    loop._watchdog_repeat_warning_interval = 12
    loop.shape_fix_orchestrator = SimpleNamespace(
        start_flow=lambda **kw: flows.append(kw) or {"accepted": True}
    )
    loop._event_bus = SimpleNamespace(
        alert=lambda *a, **k: None, clear_alert=lambda *a, **k: None
    )
    loop._watchdog_active_alert_ids = set()
    loop._loop_count = 10
    loop._close_gap_engaged = lambda: False

    for _ in range(3):
        loop._run_ladder_watchdog()

    assert [sorted(f["trade_ids"]) for f in flows] == [["stuck"]]


@pytest.mark.parametrize(
    "coin_tier,size_cat,size_xch,flagged",
    [
        ("mid", "28911", "2.93", False),  # its own tier's whole coin
        ("outer", "28911", "2.93", True),  # another tier's coin
        ("mid", "20000", "2.93", True),  # only part of its coin
        ("mid", "28911", "1.90", True),  # under half the tier size
        ("mid", "28911", "4.90", True),  # bigger than the tier size
    ],
)
def test_sell_posted_smaller_to_fit_its_coin_is_not_a_misfit(
    monkeypatch, coin_tier, size_cat, size_xch, flagged
):
    """Live 2026-12-30: 35 of 50 sells were cancelled for being ~30% small.

    The price had moved, so each sold the whole coin made for its tier, as
    intended. Cancelling them could only post the same sizes again.
    """
    row = {
        "trade_id": "sell-1",
        "price_xch": "0.0001",
        "size_xch": size_xch,
        "size_cat": size_cat,
        "tier": "mid",
    }
    coin = {
        "trade_id": "sell-1",
        "assigned_tier": coin_tier,
        "amount_mojos": 28911000,
    }
    monkeypatch.setattr(
        database,
        "get_open_offers",
        lambda *, side, cat_asset_id: [row] if side == "sell" else [],
    )
    monkeypatch.setattr(
        database, "get_locked_coins", lambda kind: [coin] if kind == "cat" else []
    )
    monkeypatch.setattr(bot_loop, "_get_wallet_confirmed_locked_coin_ids", set)
    monkeypatch.setattr(config, "get_buy_tier_size_xch", lambda _tier: "4.1604")
    monkeypatch.setattr(config, "get_sell_tier_size_xch", lambda _tier: "4.1604")
    monkeypatch.setattr(bot_loop.cfg, "CAT_DECIMALS", 3, raising=False)
    issues = []
    audit = ladder_watchdog.run_periodic_audit
    monkeypatch.setattr(
        ladder_watchdog,
        "run_periodic_audit",
        lambda **kwargs: issues.extend(audit(**kwargs)) or [],
    )
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.coin_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _xch_total_coins=0,
        _cat_total_coins=1,
        _xch_coins=0,
        _cat_coins=0,
        _xch_locked_coins=0,
        _cat_locked_coins=1,
        _get_live_offer_targets=lambda: {"buy": 0, "sell": 1},
    )
    loop.fill_tracker = SimpleNamespace(_last_fill_time={})
    loop._watchdog_post_fill_cooldown_secs = 60
    loop._watchdog_violation_streaks = {}
    loop._watchdog_persistence_threshold = 5
    loop._event_bus = None
    loop._loop_count = 10
    loop._close_gap_engaged = lambda: False

    loop._run_ladder_watchdog()

    codes = [issue.code for issue in issues]
    assert ("ladder_size_taper_violated" in codes) is flagged
