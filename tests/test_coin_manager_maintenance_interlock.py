"""Coin maintenance workers must not overlap on the same wallet."""

import threading
from unittest.mock import patch

import coin_manager


def test_topup_refuses_to_start_while_full_coin_prep_is_running():
    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._lock = threading.Lock()
    manager._prep_running = True
    manager._topup_running = False
    manager._topup_is_drip = True

    with (
        patch.object(coin_manager.threading, "Thread") as thread,
        patch.object(coin_manager, "log_event"),
    ):
        started = manager.start_topup()

    assert started is False
    assert manager._prep_running is True
    assert manager._topup_running is False
    thread.assert_not_called()


def _gate(allowed, reason_code):
    return type("Gate", (), {"allowed": allowed, "reason_code": reason_code})()


def _idle_manager():
    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._lock = threading.Lock()
    manager._prep_running = False
    manager._topup_running = False
    manager._topup_is_drip = True
    manager._last_topup_time = 0.0
    return manager


def test_topup_waits_quietly_while_an_offer_operation_awaits_proof():
    manager = _idle_manager()
    with (
        patch.object(
            coin_manager.mutation_gate,
            "read_only_status",
            return_value=_gate(False, "UNRESOLVED_OPERATIONS"),
        ),
        patch.object(coin_manager.threading, "Thread") as thread,
        patch.object(coin_manager, "log_event") as log_event,
    ):
        started = manager.start_topup()

    assert started is False
    assert manager._topup_running is False
    thread.assert_not_called()
    levels = {call.args[0] for call in log_event.call_args_list}
    assert levels <= {"debug"}


def test_unresolved_operation_check_ignores_other_gate_states():
    check = coin_manager._wallet_mutations_waiting_on_unresolved_operation
    cases = [
        (_gate(False, "UNRESOLVED_OPERATIONS"), True),
        (_gate(True, None), False),
        (_gate(False, "LEASE_LOST"), False),
        (_gate(False, "MUTATION_RUNTIME_NOT_INITIALIZED"), False),
    ]
    for gate, expected in cases:
        with patch.object(
            coin_manager.mutation_gate, "read_only_status", return_value=gate
        ):
            assert check() is expected
    with patch.object(
        coin_manager.mutation_gate, "read_only_status", side_effect=RuntimeError
    ):
        assert check() is False
