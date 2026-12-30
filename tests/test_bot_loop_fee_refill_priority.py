"""An empty fee pool must be refilled before new cancels go out.

Live 2026-12-11: with 0/50 fee coins every cancel went out with no fee and
held the wallet-effect gate for minutes. The next cycle's cancel started the
moment one confirmed, so the top-up that refills the pool was always deferred
and the pool stayed empty for 20+ minutes.
"""

import inspect
import types
from unittest.mock import MagicMock, patch

import bot_loop
import coin_manager

FEE_COIN = 3_500_000_000


def _manager(fee_have, *, enabled=True):
    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._tier_spares = {"xch": {"fees": fee_have}}
    manager._fee_pool_enabled = lambda: enabled
    return manager


def _urgent(fee_have, **kwargs):
    manager = _manager(fee_have, **kwargs)
    with (
        patch.object(coin_manager, "get_fee_pool_count", return_value=50),
        patch.object(coin_manager, "get_fee_coin_size_mojos", return_value=FEE_COIN),
    ):
        return manager.fee_pool_urgent()


def test_fee_pool_urgent_below_floor():
    assert _urgent(0) == {"have": 0, "floor": 12, "target": 50}
    assert _urgent(11)["have"] == 11


def test_fee_pool_not_urgent_at_floor_or_disabled():
    assert _urgent(12) is None
    assert _urgent(0, enabled=False) is None


def _loop(urgent, *, busy=False, started=True, bootstrap=False):
    cm = MagicMock()
    cm.fee_pool_urgent.return_value = urgent
    cm.is_busy.return_value = busy
    cm.start_topup.return_value = started
    loop = types.SimpleNamespace(
        coin_manager=cm,
        _FEE_REFILL_PRIORITY_RETRY_SECS=300,
        _enter_runtime_effect_phase=lambda phase: True,
        _bootstrap_campaign_blocks_follow_mutations=lambda: bootstrap,
    )
    hold = bot_loop.BotLoop._fee_pool_refill_holds_cancels.__get__(loop)
    return loop, cm, hold


URGENT = {"have": 0, "floor": 12, "target": 50}
OPEN = [{"side": "buy"}] * 3 + [{"side": "sell"}] * 2


def test_urgent_pool_starts_refill_and_holds_cancels():
    loop, cm, hold = _loop(URGENT)
    with (
        patch("database.get_open_offers", return_value=OPEN),
        patch.object(bot_loop, "log_event") as log,
    ):
        assert hold("refresh_lineage") is True
    cm.start_topup.assert_called_once_with(3, 2, is_drip=False)
    assert log.call_args.args[1] == "fee_pool_refill_priority"
    # While that refill runs, later cancel steps in the cycle keep waiting.
    cm.is_busy.return_value = True
    assert hold("cancel_retry") is True


def test_healthy_pool_never_holds_cancels():
    loop, cm, hold = _loop(None)
    assert hold("refresh_lineage") is False
    cm.start_topup.assert_not_called()


def test_other_coin_work_does_not_hold_cancels():
    loop, cm, hold = _loop(URGENT, busy=True)
    assert hold("refresh_lineage") is False
    cm.start_topup.assert_not_called()


def test_deferred_refill_lets_cancels_proceed():
    loop, cm, hold = _loop(URGENT, started=False)
    with patch("database.get_open_offers", return_value=[]):
        assert hold("refresh_lineage") is False


def test_failed_refill_is_not_retried_every_cycle():
    loop, cm, hold = _loop(URGENT)
    with (
        patch("database.get_open_offers", return_value=[]),
        patch.object(bot_loop, "log_event"),
    ):
        assert hold("refresh_lineage") is True
        cm.is_busy.return_value = False  # refill finished, pool still empty
        assert hold("refresh_lineage") is False
    assert cm.start_topup.call_count == 1


def test_cycle_checks_fee_pool_before_issuing_cancels():
    src = inspect.getsource(bot_loop.BotLoop._run_one_cycle)
    lineage_gate = src.index('_fee_pool_refill_holds_cancels("refresh_lineage")')
    assert lineage_gate < src.index("resume_pending_refresh_lineages(")
    retry_gate = src.index('_fee_pool_refill_holds_cancels("cancel_retry")')
    assert retry_gate < src.index("self._run_cancel_retry_pass()")


def test_bootstrap_campaign_never_starts_a_legacy_topup():
    loop, cm, hold = _loop(URGENT, bootstrap=True)
    assert hold("refresh_lineage") is False
    cm.start_topup.assert_not_called()
