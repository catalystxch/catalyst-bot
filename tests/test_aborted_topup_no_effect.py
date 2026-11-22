"""A top-up whose authority recheck fails before dispatch must not stop the bot.

Live 2026-11-22 20:53: the retained claim tripped the latch and the bot
stopped until a restart proved, read-only, that the coins were never spent.
"""

import coin_manager
import coin_prep_worker


def _op(operation_id):
    return {
        "operation_id": operation_id,
        "outcome": "PREPARED",
        "source_coin_ids_json": "[]",
        "wallet_identity_json": "{}",
        "effect_claim_token": "a" * 64,
        "effect_claim_generation": 1,
    }


def test_single_operation_recovery_never_touches_other_prepared_rows(monkeypatch):
    monkeypatch.setattr(
        coin_prep_worker,
        "get_recoverable_coin_prep_operations",
        lambda: [_op("coin-prep:other"), _op("coin-prep:mine")],
    )
    written = []
    monkeypatch.setattr(
        coin_prep_worker,
        "record_coin_prep_operation_outcome",
        lambda operation_id, **kw: written.append((operation_id, kw["outcome"])),
    )
    observed = []

    def observer(operation):
        observed.append(operation["operation_id"])
        return None  # wallet view unavailable

    worker = coin_prep_worker.CoinPrepWorker.__new__(coin_prep_worker.CoinPrepWorker)
    worker.log = lambda *_a, **_k: None

    worker._recover_coin_prep_operations_read_only(
        observer, only_operation_id="coin-prep:mine"
    )

    assert observed == ["coin-prep:mine"]
    assert all(op_id == "coin-prep:mine" for op_id, _ in written)


def test_unknown_operation_is_not_recovered(monkeypatch):
    monkeypatch.setattr(
        coin_prep_worker,
        "get_recoverable_coin_prep_operations",
        lambda: [_op("coin-prep:other")],
    )
    worker = coin_prep_worker.CoinPrepWorker.__new__(coin_prep_worker.CoinPrepWorker)
    worker.log = lambda *_a, **_k: None

    assert (
        worker._recover_coin_prep_operations_read_only(
            lambda _op: None, only_operation_id="coin-prep:mine"
        )
        is False
    )


def test_proved_abort_releases_the_process_fence(monkeypatch):
    calls = []
    monkeypatch.setattr(
        coin_prep_worker,
        "recover_never_dispatched_coin_prep_operation",
        lambda operation_id: calls.append(("recover", operation_id)) or True,
    )
    monkeypatch.setattr(
        coin_manager,
        "_release_process_fence_after_coin_prep",
        lambda operation_id: calls.append(("release", operation_id)) or True,
    )

    assert coin_manager._prove_aborted_topup_no_effect({"operation_id": "coin-prep:x"})
    assert calls == [("recover", "coin-prep:x"), ("release", "coin-prep:x")]


def test_unproved_abort_keeps_the_fence(monkeypatch):
    released = []
    monkeypatch.setattr(
        coin_prep_worker,
        "recover_never_dispatched_coin_prep_operation",
        lambda _operation_id: False,
    )
    monkeypatch.setattr(
        coin_manager,
        "_release_process_fence_after_coin_prep",
        lambda operation_id: released.append(operation_id),
    )

    assert not coin_manager._prove_aborted_topup_no_effect({"operation_id": "coin-prep:x"})
    assert not coin_manager._prove_aborted_topup_no_effect(None)
    assert released == []
