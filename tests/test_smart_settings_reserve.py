"""Smart Settings puts the balance on offer, less what is kept in reserve."""

from decimal import Decimal as D

import pytest

import api_server
from blueprints import config_bp
from coin_prep_economics import prepared_cat_sizes

# The same copy of the module the shared helper drives.
from test_smart_defaults_one_sided_budget import _recommend, smart_defaults

assert api_server  # Must be loaded before the blueprints.

TIERS = ("inner", "mid", "outer", "extreme")
XCH = 118_800_000_000_000
CAT = 1_482_000_000


@pytest.fixture(autouse=True)
def _default_limit(monkeypatch):
    monkeypatch.setattr(smart_defaults.cfg, "MAX_POSITION_XCH", D("5.0"))
    monkeypatch.setattr(smart_defaults.cfg, "MAX_POSITION_AUTO_XCH", D("5.0"))
    monkeypatch.setattr(smart_defaults.cfg, "KEEP_IN_RESERVE_PCT", D("12"))


def _plan(mode="two_sided", **extra):
    return _recommend(
        mode, xch_mojos=XCH, cat_mojos=CAT, **{"target_offers": 50, **extra}
    )


def _live_xch(plan, side):
    return sum(
        D(str(plan[f"{side}_{t}_size_xch"] or 0))
        * (plan[f"{side}_{t}_tier_count"] or 0)
        for t in TIERS
    )


def _prepared_cat(plan):
    """Tokens Coin Prep will really turn into sell coins, spares included."""
    counts = {t: plan[f"sell_{t}_tier_count"] or 0 for t in TIERS}
    used = [t for t in TIERS if counts[t]]
    sizes = prepared_cat_sizes(
        live_sizes={t: str(plan[f"sell_{t}_size_xch"]) for t in used},
        price=str(plan["smart_mid_price"]),
        headroom_multiplier=str(1 + D(str(plan["coin_prep_headroom_pct"])) / 100),
        cat_decimals=3,
        sell_counts=counts,
        max_offers=plan["max_active_sell"],
        spread_bps=str(plan["base_spread_bps"]),
        min_edge_bps=str(plan["min_edge_bps"]),
    )
    return sum(
        D(str(sizes[t])) * (counts[t] + plan[f"sell_{t}_tier_spare_count"])
        for t in used
    )


def test_fifty_fifty_puts_most_of_both_balances_on_offer():
    plan = _plan()
    share = _live_xch(plan, "buy") / D("118.8") * 100
    assert D("80") <= share <= D("88")
    assert plan["expected_share_buy_pct"] == pytest.approx(float(share), abs=0.1)
    assert 70 < plan["expected_share_sell_pct"] <= 88
    assert plan["keep_in_reserve_pct"] == 12
    assert plan["coin_prep_buy_headroom_pct"] == 2
    for side in ("buy", "sell"):
        used = [t for t in TIERS if plan[f"{side}_{t}_tier_count"]]
        assert [plan[f"{side}_{t}_tier_spare_count"] for t in used] == [1] * len(used)


@pytest.mark.parametrize("reserve", ["5", "12", "50"])
@pytest.mark.parametrize("offers", [4, 50])
def test_the_plan_never_needs_more_than_the_wallet_holds(reserve, offers):
    plan = _plan(keep_in_reserve_pct=reserve, target_offers=offers)
    buy_coins = sum(
        D(str(plan[f"buy_{t}_size_xch"] or 0))
        * (
            (plan[f"buy_{t}_tier_count"] or 0)
            + (plan[f"buy_{t}_tier_spare_count"] or 0)
        )
        for t in TIERS
    ) * D("1.02")
    fees = D(str(plan["fee_coin_size_xch"])) * plan["fee_prep_count"]
    assert buy_coins + fees + D(str(plan["topup_pool_xch"])) <= D("118.8")
    assert _prepared_cat(plan) + D(str(plan["topup_pool_cat"])) <= D("1482000")


def test_a_bigger_reserve_leaves_less_on_offer():
    small, big = _plan(keep_in_reserve_pct="12"), _plan(keep_in_reserve_pct="40")
    assert _live_xch(big, "buy") < _live_xch(small, "buy")
    assert big["expected_share_buy_pct"] <= 60
    assert big["expected_share_sell_pct"] <= 60


@pytest.mark.parametrize("asked,used", [("1", 5), ("90", 50), ("x", 12), (None, 12)])
def test_the_reserve_stays_between_5_and_50(asked, used):
    assert _plan(keep_in_reserve_pct=asked)["keep_in_reserve_pct"] == used


def test_a_chosen_position_limit_caps_both_sides_and_is_never_raised():
    plan = _plan(position_limit_xch="60")
    assert plan["max_position_xch"] == 60
    assert _live_xch(plan, "buy") <= 60 and _live_xch(plan, "sell") <= 60
    assert _live_xch(plan, "buy") > 59
    assert plan["position_limited"] is True
    assert D(str(plan["default_trade_xch"])) * 50 <= 60


def test_the_saved_position_limit_is_used_when_the_page_sends_none(monkeypatch):
    monkeypatch.setattr(smart_defaults.cfg, "MAX_POSITION_XCH", D("60"))
    assert _plan()["max_position_xch"] == 60


@pytest.mark.parametrize("limit,offers", [("0.3", 50), ("1", 50), ("2", 100)])
def test_a_limit_too_low_for_the_ladder_is_refused(limit, offers):
    reply, status = _plan(position_limit_xch=limit, target_offers=offers)
    assert status == 409
    assert reply["code"] == "POSITION_LIMIT_TOO_LOW"
    assert f"{limit} XCH" in reply["error"]


def test_a_limit_of_five_is_kept_when_it_was_chosen():
    plan = _plan(position_limit_xch="5", target_offers=10)
    assert plan["max_position_xch"] == 5
    assert _live_xch(plan, "buy") <= 5 and _live_xch(plan, "sell") <= 5


def test_a_limit_smart_settings_picked_is_worked_out_again(monkeypatch):
    monkeypatch.setattr(smart_defaults.cfg, "MAX_POSITION_XCH", D("60"))
    monkeypatch.setattr(smart_defaults.cfg, "MAX_POSITION_AUTO_XCH", D("60"))
    assert _plan()["max_position_xch"] > 80


def test_sell_coins_leave_room_for_the_price_to_slip():
    assert _prepared_cat(_plan()) <= D("1482000") * D("0.95")


def test_fewer_offers_than_asked_for_is_explained():
    plan = _recommend("two_sided", xch_mojos=XCH, cat_mojos=1_500_000, target_offers=50)
    assert plan["max_active_buy"] < 50
    notes = plan["_data_sources"]["messages"]
    assert any("fewer than the 50 you asked for" in n for n in notes)


def test_sell_only_reports_no_buy_ladder():
    assert _plan("sell_only")["_capital_plan"]["trading_xch"] == 0


def test_the_default_limit_counts_as_not_chosen():
    plan = _plan(position_limit_xch="auto")
    assert plan["position_limited"] is False
    assert plan["max_position_xch"] > _live_xch(plan, "buy") > 80


@pytest.mark.parametrize("mode,off", [("buy_only", "sell"), ("sell_only", "buy")])
def test_the_unused_side_stays_empty(mode, off):
    plan = _plan(mode, position_limit_xch="60")
    assert plan[f"max_active_{off}"] == 0
    assert not any(plan[f"{off}_{t}_size_xch"] for t in TIERS)
    assert plan[f"expected_share_{off}_pct"] is None
    assert plan["max_position_xch"] == 60


def test_thin_market_sells_are_costed_at_the_outside_ask():
    before = _plan()
    after = _plan(sell_edge=D("0.0002"))
    # The same tokens are worth more XCH when they are posted higher.
    assert _live_xch(after, "sell") > _live_xch(before, "sell") * D("1.4")
    assert 70 < after["expected_share_sell_pct"] <= 88


def test_notes_do_not_quote_sizes_that_were_replaced():
    notes = _plan()["_data_sources"]["messages"]
    assert not [n for n in notes if n.startswith(smart_defaults._REPLACED_SIZE_NOTES)]


def test_the_reserve_setting_is_saved():
    assert config_bp._KEY_MAP["max_position_auto_xch"] == "MAX_POSITION_AUTO_XCH"
    assert config_bp._KEY_MAP["keep_in_reserve_pct"] == "KEEP_IN_RESERVE_PCT"
