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


def _split_with_spent_budget(name, **kwargs):
    """Run a real refill with the trading budget used up (live 30 Dec)."""
    manager = coin_manager.CoinManager()
    reserve = {
        "coin": {
            "amount": 10**12,
            "puzzle_hash": "0x" + "11" * 32,
            "parent_coin_info": "0x" + "22" * 32,
        },
        "coin_id": "0x" + "33" * 32,
    }
    balance = {"wallet_balance": {"confirmed_wallet_balance": 10**14}}
    keep = lambda records, **_kwargs: records  # noqa: E731
    with (
        patch.object(coin_manager.cfg, "TOPUP_POOL_XCH", "3.2821"),
        patch.object(coin_manager.cfg, "XCH_RESERVE", "0"),
        patch("database.get_setting", return_value=str(14_031_600_000_000)),
        patch("wallet.get_wallet_balance", return_value=balance),
        patch.object(
            coin_manager,
            "_get_free_coins_rpc",
            return_value={"confirmed_records": [reserve]},
        ),
        patch.object(
            coin_manager,
            "_classify_coins",
            return_value={"reserve": [reserve], "small": []},
        ),
        patch.object(
            coin_manager,
            "_filter_unallocated_deposit_sources",
            side_effect=lambda records, **_kwargs: (records, 0),
        ),
        patch("database.get_all_coins_state", return_value={}),
        patch.object(manager, "_filter_backed_off_topup_sources", side_effect=keep),
        patch.object(manager, "_unlocked_excess_spare_mojos", return_value=0),
        patch.object(manager, "_two_step_split", return_value=True) as split,
        patch.object(manager, "_record_topup_pool_spend") as record,
        patch.object(coin_manager, "log_event"),
    ):
        manager._smart_topup_wallet(
            name,
            wallet_id=1,
            inventory={"reserve": [reserve], "small": []},
            trading_size_mojos=FEE_COIN,
            needed=10,
            is_cat=False,
            **kwargs,
        )
    return manager, split, record


def test_low_fee_pool_is_not_held_back_by_the_trading_budget():
    _result, smart_topup = _refill(13)

    assert smart_topup.call_args.kwargs["budget_exempt"] is True


def test_budget_exempt_refill_splits_and_leaves_the_budget_alone():
    manager, split, record = _split_with_spent_budget("XCH-fees", budget_exempt=True)

    split.assert_called_once()
    assert split.call_args.kwargs["num_to_create"] == 10
    record.assert_not_called()
    assert manager._topup_budget_backoff_until == 0


def test_trading_refill_still_stops_at_the_budget():
    manager, split, _record = _split_with_spent_budget("XCH-inner")

    split.assert_not_called()
    assert manager._topup_budget_backoff_until > 0
