"""A combine refused only because a cancel is in flight is a wait, not a fault."""

import coin_manager
import database

_REFUSED = {
    "success": False,
    "error": "Wallet mutation blocked by identity safety check",
    "reason": "MUTATION_GATE_SAFETY_STOP",
}


def _blockers(monkeypatch, rows):
    monkeypatch.setattr(
        database, "get_unresolved_offer_operation_blockers", lambda: rows
    )


def test_combine_refused_while_a_cancel_is_prepared_is_a_deferral(monkeypatch):
    # Live 2026-11-25 20:13, 20:22, 20:31: each top-up pool rebuild combine
    # landed within 0.2s of an old offer's cancel being prepared, was refused
    # by the safety gate as designed, and logged two WARNINGs.
    _blockers(
        monkeypatch, [{"operation_id": "cancel:" + "a" * 64, "outcome": "PREPARED"}]
    )

    level, event, _msg = coin_manager._combine_failure_log("XCH-extreme", _REFUSED)

    assert (level, event) == ("info", "consolidate_xch-extreme_deferred")


def test_combine_refused_while_a_cancel_confirms_is_a_deferral(monkeypatch):
    _blockers(
        monkeypatch,
        [
            {
                "operation_id": "cancel:" + "b" * 64,
                "outcome": "CANCEL_SUBMITTED_UNCONFIRMED",
            }
        ],
    )

    level, _event, _msg = coin_manager._combine_failure_log("XCH-extreme", _REFUSED)

    assert level == "info"


def test_combine_refused_with_another_operation_unresolved_still_warns(monkeypatch):
    _blockers(
        monkeypatch,
        [
            {"operation_id": "cancel:" + "a" * 64, "outcome": "PREPARED"},
            {"operation_id": "create:" + "c" * 64, "outcome": "PREPARED"},
        ],
    )

    level, event, msg = coin_manager._combine_failure_log("XCH-extreme", _REFUSED)

    assert (level, event) == ("warning", "consolidate_xch-extreme_fail")
    assert "MUTATION_GATE_SAFETY_STOP" in msg


def test_combine_refused_with_nothing_unresolved_still_warns(monkeypatch):
    _blockers(monkeypatch, [])

    level, _event, _msg = coin_manager._combine_failure_log("XCH-extreme", _REFUSED)

    assert level == "warning"


def test_an_ordinary_combine_failure_still_warns():
    level, event, _msg = coin_manager._combine_failure_log(
        "CAT-mid", {"success": False, "error": "insufficient funds"}
    )

    assert (level, event) == ("warning", "consolidate_cat-mid_fail")


def _fenced_manager(durable_left):
    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._filter_out_protected_coin_ids = lambda ids: list(ids)
    manager._filter_out_durable_reconciliation_protected_ids = lambda ids: list(
        durable_left
    )
    return manager


def test_consolidation_waiting_on_fenced_coins_is_not_a_failure():
    # Live 2026-11-25 20:31: all 21 small CAT-mid coins were still fenced by an
    # earlier wallet effect, so nothing could be combined yet. The skip was
    # reported as two WARNINGs; it retries on a later top-up.
    manager = _fenced_manager([])

    result = manager._consolidate_coins(
        "CAT-mid", 2, 1000, True, source_coin_ids=["a", "b", "c"]
    )

    assert result is False
    assert manager._last_consolidate_not_submitted is True


def test_too_few_coins_with_none_fenced_is_still_a_failure():
    manager = _fenced_manager(["a"])

    result = manager._consolidate_coins("CAT-mid", 2, 1000, True, source_coin_ids=["a"])

    assert result is False
    assert manager._last_consolidate_not_submitted is False
