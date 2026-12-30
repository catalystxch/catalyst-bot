"""The fee pool must be refilled before it runs dry, even mid-requote.

Live 2026-12-10: Close the Gap's cancels spent all 50 fee coins in ~4.5h.
Tier pool rebuilds kept winning the single top-up action each cycle, so the
fee step never ran and every later cancel was rejected for lack of a fee coin.
"""

import inspect
from unittest.mock import patch

import coin_manager

FEE_COIN = 3_500_000_000


def _manager(fee_have):
    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._tier_spares = {"xch": {"fees": fee_have}}
    return manager


def _refill(fee_have, *, deferral=None, urgent_only=False):
    manager = _manager(fee_have)
    with (
        patch.object(coin_manager, "get_fee_pool_count", return_value=50),
        patch.object(coin_manager, "get_fee_coin_size_mojos", return_value=FEE_COIN),
        patch.object(coin_manager, "log_event"),
        patch.object(manager, "_smart_topup_wallet", return_value=True) as smart_topup,
    ):
        result = manager._refill_fee_pool(
            {"reserve": []},
            deferral,
            threshold_pct=0.3,
            urgent_only=urgent_only,
        )
    return result, smart_topup


def test_empty_fee_pool_is_refilled_even_while_close_the_gap_requotes():
    result, smart_topup = _refill(0, deferral="Close the Gap is running")

    assert result is True
    smart_topup.assert_called_once()
    args, kwargs = smart_topup.call_args
    assert args[0] == "XCH-fees"
    assert args[3:5] == (FEE_COIN, 52)
    assert kwargs["tier_is_empty"] is True
    assert kwargs["soft_budget_bypass_reason"]


def test_urgent_pass_refills_a_pool_below_its_floor():
    result, smart_topup = _refill(4, urgent_only=True)

    assert result is True
    assert smart_topup.call_args.kwargs["tier_is_empty"] is False
    assert smart_topup.call_args.kwargs["soft_budget_bypass_reason"]


def test_urgent_pass_leaves_a_merely_low_pool_to_the_normal_step():
    result, smart_topup = _refill(13, urgent_only=True)

    assert result is None
    smart_topup.assert_not_called()


def test_merely_low_pool_still_waits_for_a_running_requote():
    result, smart_topup = _refill(13, deferral="a requote is retiring offers")

    assert result is None
    smart_topup.assert_not_called()


def test_merely_low_pool_refills_normally_without_budget_bypass():
    result, smart_topup = _refill(13)

    assert result is True
    assert smart_topup.call_args.kwargs["soft_budget_bypass_reason"] is None


def test_healthy_pool_is_left_alone():
    result, smart_topup = _refill(20)

    assert result is None
    smart_topup.assert_not_called()


def test_worker_refills_an_urgent_fee_pool_before_the_trading_tiers():
    source = inspect.getsource(coin_manager.CoinManager)
    urgent_refill = source.index("urgent_only=True")
    tier_loop = source.index("for tier_name in _tier_order:")

    assert urgent_refill < tier_loop
    assert (
        "_tier_order = (\n                    []\n                    if _fee_refilled_first"
        in (source)
    )
