"""Prepared coins are sized from the price sells are really posted at.

Live 2026-12-28: thin-market sells were posted from the outside ask
(0.000163) while their coins were sized from the midpoint (0.0001045), so
every sell coin held about 65% more tokens than its offer used.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import coin_manager
import coin_sizing
import database
from ladder_sizing import thin_market_slot_price

ASSET = "a" * 64
OTHER = "b" * 64
SELLS = {"inner": "2.0227", "mid": "1.6856", "outer": "1.2643", "extreme": "0.6741"}
LIVE_SELLS = {
    "inner": "4.9922",
    "mid": "4.1604",
    "outer": "3.1203",
    "extreme": "1.6641",
}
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
    inner = D("0.000163") * D("0.999") / D("1.094")
    assert inner * D("0.95") < price <= inner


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
        assert D("1.1499") < sizes[tier] / needed < D("1.20"), tier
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


def test_the_recovered_price_gives_back_every_approved_size_exactly(
    market, monkeypatch
):
    """One size rounded differently leaves that whole tier unrecognised."""
    for tier, size in LIVE_SELLS.items():
        monkeypatch.setattr(coin_sizing.cfg, f"SELL_{tier.upper()}_SIZE_XCH", D(size))
    for step in range(200):
        made_at = D("0.0001455269") + D(step) * D("0.0000000137")
        coin_sizing.record_sell_sizing_mid(ASSET, made_at)
        made = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
        approved = ",".join(f"{t}={D(made[t]) / 1000}" for t in LIVE_SELLS)

        price = coin_sizing.sell_sizing_mid_from_sizes(approved)
        coin_sizing.record_sell_sizing_mid(ASSET, price)

        assert coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True) == made, made_at


def test_the_approved_price_is_found_with_only_the_older_shared_sizes(
    market, monkeypatch
):
    for tier, size in SELLS.items():
        monkeypatch.setattr(coin_sizing.cfg, f"SELL_{tier.upper()}_SIZE_XCH", D("0"))
        monkeypatch.setattr(
            coin_sizing.cfg, f"{tier.upper()}_SIZE_XCH", D(size), raising=False
        )
    coin_sizing.record_sell_sizing_mid(ASSET, "0.00014884")
    sizes = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
    approved = ",".join(f"{t}={D(sizes[t]) / 1000}" for t in SELLS)
    price = coin_sizing.sell_sizing_mid_from_sizes(approved)
    assert price is not None
    assert abs(price / D("0.00014884") - 1) < D("0.000001")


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

    price = coin_sizing.starting_sell_sizing_mid(
        ASSET, "0.0001045", approval_id="x" * 64
    )

    assert abs(price / D("0.00014884") - 1) < D("0.000001")


def test_launch_without_an_approval_uses_the_current_price(market):
    price = coin_sizing.starting_sell_sizing_mid(ASSET, "0.0001045")
    assert price == coin_sizing.current_sell_sizing_mid(ASSET, "0.0001045")
    # Only finished coins change the record; this run could still fail.
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) is None


BUYS = {"inner": "2.3579", "mid": "1.9651", "outer": "1.4737", "extreme": "0.786"}


def _buy_targets(monkeypatch):
    """Each XCH coin-size target, as every part of the app works it out."""
    import coin_prep_economics as economics
    import coin_prep_fee_runtime as runtime
    from coin_prep_worker import CoinPrepWorker

    monkeypatch.setattr(coin_sizing.cfg, "BUY_LADDER_REVERSED", False, raising=False)
    monkeypatch.setattr(coin_sizing.cfg, "LIQUIDITY_MODE", "two_sided", raising=False)
    for tier, size in BUYS.items():
        for key, value in {
            f"BUY_{tier.upper()}_SIZE_XCH": D(size),
            f"BUY_{tier.upper()}_TIER_COUNT": 5,
        }.items():
            monkeypatch.setattr(coin_sizing.cfg, key, value, raising=False)
    configuration = {
        **runtime._configuration(),
        "CAT_RESERVE": D("0"),
        "XCH_RESERVE": D("0"),
    }
    recipe = economics.build_standard_prep_economics(
        configuration=configuration,
        fee_pool={"enabled": False, "count": 0, "coin_size_xch": "0"},
        live_price="0.0001045",
    )
    quote = dict(
        pair.split("=") for pair in recipe["worker_args"]["buy_tier_sizes"].split(",")
    )
    worker = CoinPrepWorker.__new__(CoinPrepWorker)
    worker._read_prep_headroom()
    scale = D(10) ** 12
    users = {
        "classifier": coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=False),
        "new coins": database._get_reconcile_tier_sizes_mojos("xch"),
        "fee quote": {t: int(D(quote[t]) * scale) for t in BUYS},
        "worker": {
            t: int(worker._apply_prep_headroom_xch(D(s)) * scale)
            for t, s in BUYS.items()
        },
    }
    return {name: {t: sizes[t] for t in BUYS} for name, sizes in users.items()}


@pytest.mark.parametrize("buy_padding,factor", [(None, "1.15"), (D("2"), "1.02")])
def test_every_part_agrees_on_buy_coin_sizes(market, monkeypatch, buy_padding, factor):
    monkeypatch.setattr(coin_sizing.cfg, "COIN_PREP_BUY_HEADROOM_PCT", buy_padding)
    monkeypatch.delenv("_CLI_PREP_HEADROOM_PCT", raising=False)
    monkeypatch.delenv("_CLI_PREP_BUY_HEADROOM_PCT", raising=False)
    monkeypatch.setenv("COIN_PREP_HEADROOM_PCT", "15")
    monkeypatch.setenv("COIN_PREP_BUY_HEADROOM_PCT", str(buy_padding or ""))
    sells = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)

    expected = {t: int(D(s) * D(factor) * D(10) ** 12) for t, s in BUYS.items()}
    for name, sizes in _buy_targets(monkeypatch).items():
        assert sizes == expected, name
    assert coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True) == sells


def test_exact_campaign_sizes_are_never_padded(monkeypatch):
    from coin_prep_worker import CoinPrepWorker

    monkeypatch.setenv("_CLI_PREP_HEADROOM_PCT", "0")
    monkeypatch.delenv("_CLI_PREP_BUY_HEADROOM_PCT", raising=False)
    monkeypatch.setenv("COIN_PREP_BUY_HEADROOM_PCT", "2")
    worker = CoinPrepWorker.__new__(CoinPrepWorker)
    worker._read_prep_headroom()
    assert worker._apply_prep_headroom_xch(D("1")) == D("1")


def test_an_approval_frozen_before_the_update_still_decodes():
    """Cancelling a stopped campaign's offers relies on its old approval."""
    import coin_prep_fee_execution as execution

    keys = execution._configuration_keys() - {"COIN_PREP_BUY_HEADROOM_PCT"}
    old = {key: {"kind": "none", "value": None} for key in keys}
    assert execution._decode_configuration(old)["COIN_PREP_BUY_HEADROOM_PCT"] is None


def test_a_coin_just_big_enough_for_its_buy_is_not_drift(monkeypatch):
    monkeypatch.setattr(coin_sizing.cfg, "COIN_PREP_HEADROOM_PCT", D("15"))
    monkeypatch.setattr(
        coin_sizing.cfg, "COIN_PREP_BUY_HEADROOM_PCT", D("2"), raising=False
    )
    buy_low, _ = coin_manager._effective_tier_size_drift_bounds(None, None, "buy")
    sell_low, _ = coin_manager._effective_tier_size_drift_bounds(None, None, "sell")
    assert buy_low == pytest.approx(0.98)
    assert sell_low == pytest.approx(1 / 1.15)


def test_status_says_when_the_sell_price_is_out_of_date(market, monkeypatch):
    """The page must not call the balance too low on a price it cannot know."""
    assert coin_sizing.sell_sizing_for_page(ASSET)["sell_price_stale"] is False
    market["derived_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert coin_sizing.sell_sizing_for_page(ASSET)["sell_price_stale"] is True
    monkeypatch.setattr(coin_sizing.cfg, "THIN_MARKET_MODE", False)
    assert coin_sizing.sell_sizing_for_page(ASSET)["sell_price_stale"] is False


def test_status_sends_the_sell_price_only_when_it_is_not_the_midpoint(
    market, monkeypatch
):
    assert coin_sizing.sell_sizing_for_page(ASSET)["sell_sizing_mid"] == format(
        coin_sizing.current_sell_sizing_mid(ASSET, None), "f"
    )
    monkeypatch.setattr(coin_sizing.cfg, "THIN_MARKET_MODE", False)
    assert coin_sizing.sell_sizing_for_page(ASSET)["sell_sizing_mid"] is None


@pytest.mark.parametrize(
    "spread,edge,padding", [("3000", "300", "10"), ("4000", "300", "7")]
)
def test_outer_sells_fit_their_coins_at_wide_spreads(
    market, monkeypatch, spread, edge, padding
):
    """Posted sells climb less steeply than the ladder coins were sized on."""
    monkeypatch.setattr(coin_sizing.cfg, "SPREAD_BPS", D(spread))
    monkeypatch.setattr(coin_sizing.cfg, "MIN_EDGE_BPS", D(edge))
    monkeypatch.setattr(coin_sizing.cfg, "COIN_PREP_HEADROOM_PCT", D(padding))
    coin_sizing.record_sell_sizing_mid(
        ASSET, coin_sizing.current_sell_sizing_mid(ASSET, None)
    )
    sizes = coin_manager.get_tier_sizes_mojos_from_cfg(is_cat=True)
    slot = 0
    for tier, count in COUNTS.items():
        posted = thin_market_slot_price(
            slot, "sell", D("0.000163") * D("0.999"), D("1000"), 50
        )
        needed = D(SELLS[tier]) / posted * 1000
        assert sizes[tier] / needed > 1 + D(padding) / 100 - D("0.0001"), tier
        slot += count


def test_one_size_for_all_offers_uses_the_posted_price_itself(market, monkeypatch):
    monkeypatch.setattr(coin_sizing.cfg, "TIER_ENABLED", False)
    monkeypatch.setattr(coin_sizing.cfg, "DEFAULT_TRADE_XCH", D("0.5"))
    price = coin_sizing.current_sell_sizing_mid(ASSET, "0.0001045")
    assert price == D("0.000163") * D("0.999")
    approved = f"inner={D('0.5') / price * D('1.15')}"
    assert coin_sizing.sell_sizing_mid_from_sizes(approved) == pytest.approx(price)


@pytest.mark.parametrize(
    "sell_coins,live_price,expected",
    [
        (50, "0.00015", D("0.00015")),
        # Buy-only: no sell coins were made, so theirs keep their price.
        (0, "0.00015", D("0.0002")),
        # Sized from some other price: go back to following the market.
        (50, "", None),
    ],
)
def test_finished_coin_prep_records_the_price_it_used(
    market, monkeypatch, sell_coins, live_price, expected
):
    from coin_prep_worker import CoinPrepWorker

    coin_sizing.record_sell_sizing_mid(ASSET, "0.0002")
    monkeypatch.setenv("CAT_ASSET_ID", ASSET)
    monkeypatch.setenv("_CLI_LIVE_PRICE", live_price)
    worker = CoinPrepWorker.__new__(CoinPrepWorker)
    worker.cat_target_coins = sell_coins
    worker.log = lambda *_: None
    worker._record_sell_sizing_price()
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) == expected


def test_the_page_gets_the_price_existing_coins_were_made_for(market):
    assert coin_sizing.sell_sizing_for_page(ASSET)["prepared_sell_sizing_mid"] is None
    coin_sizing.record_sell_sizing_mid(ASSET, "0.0002")
    assert (
        coin_sizing.sell_sizing_for_page(ASSET)["prepared_sell_sizing_mid"] == "0.0002"
    )


def test_an_approval_from_before_the_update_still_matches():
    import coin_prep_fee_execution as execution

    current = execution.encode_execution_configuration(
        {key: None for key in execution._configuration_keys()}
    )
    old = {k: v for k, v in current.items() if k != "COIN_PREP_BUY_HEADROOM_PCT"}
    assert execution.configurations_match(current, old)
    changed = {**current, "COIN_PREP_BUY_HEADROOM_PCT": {"kind": "int", "value": 2}}
    assert not execution.configurations_match(changed, old)


def test_an_unreadable_approval_uses_the_current_price(market, monkeypatch):
    def broken(_approval_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(database, "get_coin_prep_fee_approval_context", broken)
    price = coin_sizing.starting_sell_sizing_mid(ASSET, "0.0001", approval_id="x")
    assert price == coin_sizing.current_sell_sizing_mid(ASSET, "0.0001")


def test_a_failed_price_lookup_uses_the_midpoint(market, monkeypatch):
    def broken(_asset_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        coin_sizing.database, "get_latest_market_confidence_snapshot", broken
    )
    assert coin_sizing.current_sell_sizing_mid(ASSET, D("0.0001045")) == D("0.0001045")
    assert coin_sizing.sell_sizing_for_page(ASSET)["sell_sizing_mid"] is None


@pytest.mark.parametrize("assets, recorded", [(["xch"], "0.0002"), (["cat"], "0.0003")])
def test_a_run_that_made_no_sell_coins_keeps_the_recorded_price(
    market, monkeypatch, assets, recorded
):
    from coin_prep_worker import CoinPrepWorker

    coin_sizing.record_sell_sizing_mid(ASSET, "0.0002")
    monkeypatch.setenv("CAT_ASSET_ID", ASSET)
    monkeypatch.setenv("_CLI_LIVE_PRICE", "0.0003")
    worker = CoinPrepWorker.__new__(CoinPrepWorker)
    worker.cat_target_coins = 50  # both launchers pass this for buy-only runs
    worker._approved_targets = [SimpleNamespace(asset=a) for a in assets]
    worker.log = lambda *_: None
    worker._record_sell_sizing_price()
    assert coin_sizing.recorded_sell_sizing_mid(ASSET) == D(recorded)
