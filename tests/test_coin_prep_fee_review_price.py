"""Issue 319: the fee review must price a thin or one-sided market."""

from datetime import datetime, timedelta, timezone
from importlib import import_module
from unittest.mock import Mock

import pytest

import api_server
import database
import fee_approval_test_utils as fee_test_utils
from blueprints import market

ASSET = "36" * 32
READONLY_PRICE = api_server._get_readonly_mid_price_str


@pytest.fixture
def review(tmp_path, monkeypatch):
    """The review with its real price lookup and a one-sided Dexie ticker."""
    reads = fee_test_utils.live_reads(tmp_path, monkeypatch)
    state = fee_test_utils.economic_reads(next(reads), monkeypatch)
    monkeypatch.setattr(api_server, "_get_readonly_mid_price_str", READONLY_PRICE)
    monkeypatch.setattr(
        api_server,
        "_get_live_mid_price_str",
        lambda: pytest.fail("review fetched a stateful trading price"),
    )
    monkeypatch.setattr(
        api_server,
        "_active_cat",
        {"asset_id": ASSET, "ticker_id": "MZ_XCH", "decimals": 3},
    )
    monkeypatch.setattr(
        market, "_STARTUP_PRICE_CACHE", {"key": None, "expires_at": 0, "price": {}}
    )
    monkeypatch.setattr(market, "_record_api_call", Mock())
    ticker = {"ticker_id": "MZ_XCH", "base_id": ASSET, "bid": None, "ask": "0.02"}
    response = Mock(status_code=200)
    response.json.return_value = {"success": True, "tickers": [ticker]}
    monkeypatch.setattr("requests.get", Mock(return_value=response))
    state["ticker"] = ticker
    yield state
    next(reads, None)


def _snapshot(**changes):
    """What Smart Settings saves after Cancel All leaves a one-sided book."""
    record = {
        "snapshot_id": "a" * 64,
        "asset_id": ASSET,
        "state": "AMBER",
        "derived_at": datetime.now(timezone.utc).isoformat(),
        "trusted_midpoint": "0.01",
        "trusted_bid": "0.009",
        "trusted_ask": "0.011",
        "withdrawal_stage": "NONE",
        "recovery_refreshes": 0,
        "reason_codes": ["one_sided_book", "holding_last_trusted_price"],
        "source_health": {},
        "evidence_digests": [],
    }
    database.record_market_confidence_snapshot({**record, **changes})


def _cat_amounts(result):
    return [t.amount_mojos for t in result["recipe"]["targets"] if t.asset == "cat"]


def _saved(minutes_ago):
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat()


def _collect(review):
    return fee_test_utils._economic_collect(review)


def _assert_blocked(review):
    with pytest.raises(ValueError, match="FEE_PREP_PRICE_UNAVAILABLE"):
        _collect(review)


def test_one_sided_book_uses_the_price_smart_settings_trusted(review):
    saved_at = _saved(14)
    _snapshot(derived_at=saved_at)
    result = _collect(review)
    # Sells are posted just under the outside ask of 0.011, not at the midpoint.
    assert _cat_amounts(result) == [10_011]
    assert result["sizing_price"] == {
        "source": "saved",
        "price_xch": "0.010989",
        "saved_at": saved_at,
    }


def test_live_two_sided_quote_is_preferred_over_a_saved_price(review):
    _snapshot(trusted_midpoint="0.05", trusted_bid="0.05", trusted_ask="0.05")
    review["ticker"].update(bid="0.01", ask="0.01")
    result = _collect(review)
    assert _cat_amounts(result) == [11_000]
    assert result["sizing_price"] == {
        "source": "live",
        "price_xch": "0.01",
        "saved_at": None,
    }


def test_no_saved_price_stays_blocked(review):
    _assert_blocked(review)


@pytest.mark.parametrize("minutes_ago", [16, -5])
def test_saved_price_outside_fifteen_minutes_stays_blocked(review, minutes_ago):
    _snapshot(derived_at=_saved(minutes_ago))
    _assert_blocked(review)


def test_saved_price_for_another_token_stays_blocked(review):
    _snapshot(asset_id="37" * 32)
    _assert_blocked(review)


def test_red_confidence_stays_blocked_even_after_an_earlier_good_price(review):
    _snapshot(derived_at=_saved(2))
    _snapshot(snapshot_id="b" * 64, state="RED", derived_at=_saved(1))
    _assert_blocked(review)


@pytest.mark.parametrize("midpoint", [None, "0", "-1", "NaN", "Infinity", "junk"])
def test_unusable_saved_midpoint_stays_blocked(review, midpoint):
    _snapshot(trusted_midpoint=midpoint)
    _assert_blocked(review)


@pytest.mark.parametrize("derived_at", ["junk", "2026-12-22T10:00:00"])
def test_unreadable_save_time_stays_blocked(review, derived_at):
    _snapshot(derived_at=derived_at)
    _assert_blocked(review)


def test_buy_only_plan_needs_and_reports_no_price(review):
    review["config"].LIQUIDITY_MODE = "buy_only"
    _snapshot()
    result = _collect(review)
    assert _cat_amounts(result) == []
    assert result["sizing_price"] is None


def test_preview_discloses_the_saved_price_and_approval_accepts_it(review, monkeypatch):
    from fee_staged_preview_utils import prepare_unsigned_wallet

    service = import_module("coin_prep_fee_approval")
    pricing = import_module("coin_prep_fee_pricing")
    monkeypatch.setattr(import_module("coin_prep_fee_runtime"), "cfg", review["config"])

    def quote(cost, target_seconds):
        return {
            "available": True,
            "fee_mojos": 20,
            "source": "coinset",
            "cost": cost,
            "target_seconds": target_seconds,
            "observed_at": 1000,
            "expires_at": 1060,
        }

    for module in (service, pricing):
        monkeypatch.setattr(module, "_now", lambda: 1000)
        monkeypatch.setattr(module, "quote_fee", quote)
    monkeypatch.setattr(database, "time", Mock(time=lambda: 1000))
    prepare_unsigned_wallet(review, monkeypatch)
    saved_at = _saved(5)
    _snapshot(derived_at=saved_at)

    preview = service.preview_coin_prep_fees({})
    assert preview["available"] is True
    assert preview["sizing_price"] == {
        "source": "saved",
        "price_xch": "0.010989",
        "saved_at": saved_at,
    }
    consent = {
        "preview_id": preview["preview_id"],
        "maximum_fee_mojos": 80,
        "cancellation_reserve_mojos": 40,
    }
    # A different saved price resizes the coins, so the old preview is refused.
    _snapshot(
        snapshot_id="b" * 64,
        derived_at=_saved(1),
        trusted_midpoint="0.02",
        trusted_ask="0.02",
    )
    with pytest.raises(ValueError, match="FEE_APPROVAL_STALE"):
        service.approve_coin_prep_fees(**consent)
    _snapshot(snapshot_id="c" * 64, derived_at=_saved(0))
    assert service.approve_coin_prep_fees(**consent)["dispatch_authorized"] is False
