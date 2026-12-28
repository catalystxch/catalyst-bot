"""Prepared coins are sized from the price sells are really posted at.

Live 2026-12-28: thin-market sells were posted from the outside ask
(0.000163) while their coins were sized from the midpoint (0.0001045), so
every sell coin held about 65% more tokens than its offer used.
"""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

import coin_manager
import coin_sizing
import database
from ladder_sizing import thin_market_slot_price

ASSET = "a" * 64
OTHER = "b" * 64
SELLS = {"inner": "2.0227", "mid": "1.6856", "outer": "1.2643", "extreme": "0.6741"}
COUNTS = {"inner": 15, "mid": 15, "outer": 12, "extreme": 8}


@pytest.fixture
def market(monkeypatch):
    settings = {
        "CAT_ASSET_ID": ASSET,
        "CAT_DECIMALS": 3,
        "TIER_ENABLED": True,
        "THIN_MARKET_MODE": True,
        "THIN_MARKET_EDGE_STEP_BPS": D("10"),
        "THIN_MARKET_LADDER_DEPTH_BPS": D("1000"),
        "SPREAD_BPS": D("2350"),
        "MIN_EDGE_BPS": D("940"),
        "MAX_ACTIVE_SELL_OFFERS": 50,
        "COIN_PREP_HEADROOM_PCT": D("15"),
        "COIN_PREP_BUY_HEADROOM_PCT": None,
        "LAST_QUOTED_MID": D("0.0001045"),
        "SNIPER_ENABLED": False,
    }
    for tier, size in SELLS.items():
        settings[f"SELL_{tier.upper()}_SIZE_XCH"] = D(size)
        settings[f"SELL_{tier.upper()}_TIER_COUNT"] = COUNTS[tier]
    for key, value in settings.items():
        monkeypatch.setattr(coin_sizing.cfg, key, value, raising=False)
    monkeypatch.delenv("_CLI_LIVE_PRICE", raising=False)
    saved = {
        "state": "GREEN",
        "derived_at": datetime.now(timezone.utc).isoformat(),
        "trusted_bid": "0.000046",
        "trusted_ask": "0.000163",
        "trusted_midpoint": "0.0001045",
    }
    monkeypatch.setattr(
        database, "get_latest_market_confidence_snapshot", lambda _a: dict(saved)
    )
    store = {}
    monkeypatch.setattr(database, "get_setting", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(
        database, "set_setting", lambda k, v: store.__setitem__(k, v) or True
    )
    return saved


def test_sells_are_sized_from_the_outside_ask(market):
    price = coin_sizing.current_sell_sizing_mid(ASSET, D("0.0001045"))
    # The first sell sits 0.1% under the ask; the ladder starts 9.4% over mid.
    assert price == D("0.000163") * D("0.999") / D("1.094")


@pytest.mark.parametrize("change", ["normal_market", "stale", "red", "no_ask", "none"])
def test_without_a_fresh_trusted_ask_the_midpoint_is_used(market, monkeypatch, change):
    if change == "normal_market":
        monkeypatch.setattr(coin_sizing.cfg, "THIN_MARKET_MODE", False)
    elif change == "stale":
        old = datetime.now(timezone.utc) - timedelta(minutes=16)
        market["derived_at"] = old.isoformat()
    elif change == "red":
        market["state"] = "RED"
    elif change == "no_ask":
        market["trusted_ask"] = None
    else:
        monkeypatch.setattr(
            database, "get_latest_market_confidence_snapshot", lambda _a: None
        )
    assert coin_sizing.current_sell_sizing_mid(ASSET, D("0.0001045")) == D("0.0001045")


def test_the_recorded_price_belongs_to_one_token(market):
    assert coin_sizing.record_sell_sizing_mid(ASSET, "0.00015")
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) == D("0.00015")
    assert coin_sizing.recorded_sell_sizing_mid(OTHER) is None


@pytest.mark.parametrize("bad", ["", "0", "-1", "nan", "abc"])
def test_an_unusable_record_is_ignored(market, bad):
    assert coin_sizing.record_sell_sizing_mid(ASSET, bad) is False
    database.set_setting(f"sell_sizing_mid:{ASSET}", bad)
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) is None


def test_nothing_changes_until_coin_prep_records_a_price(market):
    before = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
    market["trusted_ask"] = "0.0002"
    assert coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True) == before
    # Live inner sell coins that day, sized the old way.
    assert abs(before["inner"] - 20346781) < 10


def test_prepared_sell_coins_fit_the_offers_they_back(market):
    price = coin_sizing.current_sell_sizing_mid(ASSET, D("0.0001045"))
    coin_sizing.record_sell_sizing_mid(ASSET, price)
    sizes = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)

    edge, slot = D("0.000163") * D("0.999"), 0
    for tier, count in COUNTS.items():
        posted = thin_market_slot_price(slot, "sell", edge, D("1000"), 50)
        needed = D(SELLS[tier]) / posted * 1000
        assert D("1.10") < sizes[tier] / needed < D("1.16"), tier
        slot += count


def test_a_rival_offer_does_not_change_the_target(market):
    coin_sizing.record_sell_sizing_mid(ASSET, "0.00014884")
    before = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
    market["trusted_ask"] = "0.000105"
    assert coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True) == before
    assert database._get_reconcile_tier_sizes_mojos("cat")["inner"] == before["inner"]


def test_the_price_is_recovered_from_the_approved_coin_sizes(market):
    """The market can move between approving the fee and starting Coin Prep."""
    coin_sizing.record_sell_sizing_mid(ASSET, "0.00014884")
    sizes = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
    approved = ",".join(f"{t}={D(sizes[t]) / 1000}" for t in SELLS)
    price = coin_sizing.sell_sizing_mid_from_sizes(approved)
    assert abs(price / D("0.00014884") - 1) < D("0.000001")
    assert coin_sizing.sell_sizing_mid_from_sizes("") is None


def test_buy_padding_is_separate_only_once_it_is_set(market, monkeypatch):
    assert coin_sizing.prep_headroom_pct("buy") == D("15")
    monkeypatch.setattr(coin_sizing.cfg, "COIN_PREP_BUY_HEADROOM_PCT", D("2"))
    assert coin_sizing.prep_headroom_pct("buy") == D("2")
    assert coin_sizing.prep_headroom_pct("sell") == D("15")


def test_launch_uses_the_approved_sizes_over_a_market_that_moved(market, monkeypatch):
    coin_sizing.record_sell_sizing_mid(ASSET, "0.00014884")
    sizes = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
    approved = ",".join(f"{t}={D(sizes[t]) / 1000}" for t in SELLS)
    context = {"execution_context": {"worker_args": {"cat_tier_sizes": approved}}}
    monkeypatch.setattr(
        database,
        "get_coin_prep_fee_approval_context",
        lambda _id: {"quote_json": json.dumps(context)},
    )
    market["trusted_ask"] = "0.000105"

    price = coin_sizing.begin_sell_sizing(ASSET, "0.0001045", approval_id="x" * 64)

    assert abs(price / D("0.00014884") - 1) < D("0.000001")
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) == price


def test_launch_without_an_approval_uses_the_current_price(market):
    price = coin_sizing.begin_sell_sizing(ASSET, "0.0001045")
    assert price == coin_sizing.current_sell_sizing_mid(ASSET, "0.0001045")
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) == price
