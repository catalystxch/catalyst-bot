"""A top-up whose authority recheck fails before dispatch must not stop the bot.

Live 2026-11-22 20:53: the retained claim tripped the latch and the bot
stopped until a restart proved, read-only, that the coins were never spent.
"""

import json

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

    assert not coin_manager._prove_aborted_topup_no_effect(
        {"operation_id": "coin-prep:x"}
    )
    assert not coin_manager._prove_aborted_topup_no_effect(None)
    assert released == []


def _never_dispatched_case(monkeypatch, *, pending):
    import hashlib
    import json
    from datetime import datetime, timedelta, timezone

    source = hashlib.sha256(b"aborted-source").hexdigest()
    now = datetime.now(timezone.utc)
    identity = {
        "backend": "sage",
        "name": "Abort Wallet",
        "fingerprint": 123,
        "network_id": "mainnet",
        "kind": "bls",
        "has_secrets": True,
        "bound_at_utc": (now - timedelta(seconds=1))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z"),
        "maximum_age_seconds": 300,
    }
    operation = {
        "operation_id": "coin-prep:" + "d" * 64,
        "outcome": "PREPARED",
        "source_coin_ids_json": json.dumps([source]),
        "target_contract_json": json.dumps(
            {
                "wallet_type": "xch",
                "outputs": [
                    {"output_index": 0, "amount_mojos": 50, "purpose": "top_up"}
                ],
            }
        ),
        "prepared_evidence_json": json.dumps({"pre_view_coin_ids": [source]}),
        "wallet_identity_json": json.dumps(identity),
    }
    monkeypatch.setattr(
        coin_prep_worker,
        "get_wallet_identity",
        lambda: {
            "success": True,
            "backend": "sage",
            "name": "Abort Wallet",
            "fingerprint": 123,
            "network_id": "mainnet",
            "kind": "bls",
            "has_secrets": True,
            "observed_at_utc": now.isoformat(timespec="microseconds").replace(
                "+00:00", "Z"
            ),
        },
    )
    monkeypatch.setattr(coin_prep_worker, "get_pending_transactions", lambda: pending)
    worker = coin_prep_worker.CoinPrepWorker.__new__(coin_prep_worker.CoinPrepWorker)
    worker.log = lambda *_a, **_k: None
    worker.xch_wallet_id = 1
    worker.cat_wallet_id = 2
    worker._get_confirmed_owned_coins_via_rpc = lambda *_a: [
        {"coin_id": source, "amount_mojos": 50}
    ]
    worker._get_sage_selectable_coin_ids_for_recovery = lambda _wid: {source}
    return worker, operation


def test_never_dispatched_abort_proves_no_effect_despite_unrelated_pending(
    monkeypatch,
):
    # Live 2026-11-23 07:15: a cancel was pending when the pool rebuild was
    # refused, so the generic proof declined and the bot stopped.
    worker, operation = _never_dispatched_case(
        monkeypatch, pending=[{"transaction_id": "unrelated-cancel"}]
    )

    observation = worker._observe_recoverable_coin_prep_operation(
        operation, never_dispatched=True
    )

    assert type(observation) is dict
    from replacement_capacity import verify_coin_prep_no_effect_view

    view = observation["no_effect_view"]
    decision = verify_coin_prep_no_effect_view(
        source_coin_ids=json.loads(operation["source_coin_ids_json"]),
        fee_coin_ids=[],
        authoritative_view=view,
        expected_wallet_identity=json.loads(operation["wallet_identity_json"]),
    )
    assert decision.confirmed is True, decision.reason


def test_generic_recovery_still_needs_an_empty_pending_set(monkeypatch):
    worker, operation = _never_dispatched_case(
        monkeypatch, pending=[{"transaction_id": "unrelated-cancel"}]
    )
    operation["outcome"] = "SUBMITTED_UNKNOWN"

    observation = worker._observe_recoverable_coin_prep_operation(operation)

    assert observation is None or "no_effect_view" not in observation


def test_never_dispatched_abort_needs_its_inputs_selectable(monkeypatch):
    worker, operation = _never_dispatched_case(monkeypatch, pending=[])
    worker._get_sage_selectable_coin_ids_for_recovery = lambda _wid: set()

    observation = worker._observe_recoverable_coin_prep_operation(
        operation, never_dispatched=True
    )

    assert observation is None or "no_effect_view" not in observation
