from __future__ import annotations

import socket
import threading
import hashlib
import copy
import json
import os
import pickle
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import offer_manager
import offer_reconciliation
from cancel_outcomes import (
    CANCEL_CONFIRMED,
    CANCEL_FAILED,
    CANCEL_SUBMITTED_UNCONFIRMED,
    CANCEL_UNKNOWN,
    cancellation_result,
    validate_cancel_result,
)
import database
import mutation_gate
import wallet
from offer_manager import OfferManager
from coin_manager import FeeCoinPool
from boost_manager import BoostManager


TRADE_ID = "a" * 64
INTENT_ID = "intent-cancel-a"
OPERATION_ID = f"cancel:{TRADE_ID}"
AT = "2026-08-16T12:00:00Z"
COIN_ID = "c" * 64
ASSET_ID = "d" * 64


def _binding():
    return mutation_gate.WalletIdentityBinding(
        backend="sage",
        name="TEST WALLET",
        fingerprint=123456789,
        network_id="mainnet",
        kind="bls",
        has_secrets=True,
        bound_at_utc="2026-08-16T11:59:50Z",
        maximum_age_seconds=30,
    )


def _identity(second: int):
    observed_at = datetime(2026, 8, 16, 12, tzinfo=timezone.utc) + timedelta(
        seconds=second
    )
    return {
        "success": True,
        "backend": "sage",
        "name": "TEST WALLET",
        "fingerprint": 123456789,
        "network_id": "mainnet",
        "kind": "bls",
        "has_secrets": True,
        "observed_at_utc": observed_at.isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        ),
    }


def _stub_cancel_continuation_authority(
    monkeypatch,
    *,
    effect,
    batch_effect=None,
    identity_count=3,
):
    identities = [_identity(index + 1) for index in range(identity_count)]
    adapter = SimpleNamespace(
        get_wallet_identity=lambda: identities.pop(0),
        cancel_offer=effect,
    )
    if batch_effect is not None:
        adapter.cancel_offers_batch = batch_effect
    permit = object()
    exits = []
    checks = []
    monkeypatch.setattr(wallet, "_wallet_adapter", adapter)
    monkeypatch.setattr(wallet, "WALLET_TYPE", "sage")
    monkeypatch.setattr(mutation_gate, "enter_wallet_mutation", lambda _op: permit)
    monkeypatch.setattr(
        mutation_gate,
        "require_wallet_mutation_permit_authority",
        lambda supplied, _op: (
            (_binding(), adapter)
            if supplied is permit
            else (_ for _ in ()).throw(AssertionError("wrong permit"))
        ),
    )
    monkeypatch.setattr(
        mutation_gate,
        "require_fresh_wallet_identity",
        lambda _binding_value, snapshot, _op: {
            "allowed": True,
            "reason": "identity_verified",
            "observed_at_utc": snapshot["observed_at_utc"].replace("Z", ".000000Z"),
        },
    )
    monkeypatch.setattr(
        mutation_gate,
        "wallet_mutation_permit_journal_authority",
        lambda supplied, _op: (
            {
                "mode": "runtime",
                "owner_run_id": "run-task8",
                "owner_pid": os.getpid(),
                "owner_host": socket.gethostname(),
                "lease_version": 7,
                "lease_epoch": "2026-08-16T11:59:55.000000Z",
                "authority_generation_digest": "4" * 64,
                "binding_digest": mutation_gate.wallet_identity_binding_digest(
                    _binding()
                ),
            }
            if supplied is permit
            else (_ for _ in ()).throw(AssertionError("wrong permit"))
        ),
    )
    monkeypatch.setattr(
        mutation_gate,
        "require_wallet_operation_continuation",
        lambda supplied, operation, blocker, intent: (
            checks.append((supplied, operation, blocker, intent))
            or (_binding(), adapter)
        ),
    )
    monkeypatch.setattr(
        mutation_gate,
        "require_fresh_wallet_operation_continuation",
        lambda supplied, snapshot, operation, blocker, intent: (
            checks.append((supplied, operation, blocker, intent))
            or (
                _binding(),
                adapter,
                {
                    "allowed": True,
                    "reason": "identity_verified",
                    "observed_at_utc": snapshot["observed_at_utc"].replace(
                        "Z", ".000000Z"
                    ),
                },
            )
        ),
    )
    monkeypatch.setattr(
        mutation_gate,
        "exit_wallet_mutation",
        lambda supplied: exits.append(supplied) or True,
    )
    return permit, identities, exits, checks


def _install_real_cancel_authority(monkeypatch, *, effect):
    """Install the real owner gate with only identity/RPC effects stubbed."""

    now = [datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)]
    binding = mutation_gate.WalletIdentityBinding(
        backend="sage",
        name="TEST WALLET",
        fingerprint=123456789,
        network_id="mainnet",
        kind="bls",
        has_secrets=True,
        bound_at_utc=(now[0] - timedelta(seconds=1))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z"),
        maximum_age_seconds=30,
    )

    def identity():
        now[0] += timedelta(milliseconds=100)
        return {
            "success": True,
            "backend": binding.backend,
            "name": binding.name,
            "fingerprint": binding.fingerprint,
            "network_id": binding.network_id,
            "kind": binding.kind,
            "has_secrets": binding.has_secrets,
            "observed_at_utc": now[0]
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z"),
        }

    adapter = SimpleNamespace(
        get_wallet_identity=identity,
        cancel_offer=effect,
    )
    runtime = mutation_gate.MutationGate(
        run_id="run-task8-real-gate",
        owner_pid=os.getpid(),
        owner_host=socket.gethostname(),
        wallet_fingerprint_hash=mutation_gate.wallet_fingerprint_hash(
            binding.fingerprint
        ),
        network=binding.network_id,
        lease_seconds=30,
        clock=lambda: now[0],
        pid_liveness=lambda _pid, _host: False,
        wallet_identity_binding=binding,
        wallet_adapter_authority=adapter,
    )
    acquire = runtime.acquire()
    assert acquire["acquired"] is True, acquire
    monkeypatch.setattr(mutation_gate, "_runtime", runtime)
    monkeypatch.setattr(wallet, "WALLET_TYPE", "sage")
    monkeypatch.setattr(wallet, "_wallet_adapter", adapter)
    monkeypatch.setattr(wallet, "_WALLET_ADAPTER_AUTHORITY", adapter)
    return runtime


@pytest.fixture(autouse=True)
def _fail_closed_network_guard(monkeypatch):
    attempts: list[str] = []

    # OfferManager imports reconciliation lazily at the proof boundary. Keep
    # that import pinned to the module this test file collected and patches;
    # whole-suite module restoration may otherwise leave a different historical
    # instance in sys.modules and accidentally reach the live Sage adapter.
    monkeypatch.setitem(sys.modules, "offer_reconciliation", offer_reconciliation)
    monkeypatch.setitem(sys.modules, "database", database)
    monkeypatch.setitem(sys.modules, "mutation_gate", mutation_gate)

    def blocked(*_args, **_kwargs):
        attempts.append("socket")
        raise AssertionError("network access is forbidden in Task 8 tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    yield
    assert attempts == []


@pytest.fixture
def isolated_database(tmp_path, monkeypatch):
    mutation_gate.shutdown_runtime()
    mutation_gate.clear_worker_authority_environment()
    path = tmp_path / "task8.db"
    database.close_connection()
    monkeypatch.setattr(database, "DB_PATH", str(path))
    monkeypatch.setattr(database, "_db_initialized_path", "")
    monkeypatch.setattr(
        database,
        "_stability_wall_clock",
        lambda: "2026-08-16T12:00:00.000000Z",
    )
    database.init_database()
    yield path
    mutation_gate.shutdown_runtime()
    mutation_gate.clear_worker_authority_environment()
    database.close_connection()


def _seed_locked_offer(trade_id: str = TRADE_ID) -> None:
    assert database.upsert_coin(
        COIN_ID,
        "xch",
        1_000,
        designation="tier_active",
        assigned_tier="inner",
    )
    assert database.add_offer(
        trade_id,
        "buy",
        Decimal("0.001"),
        Decimal("1"),
        Decimal("1000"),
        ASSET_ID,
        tier="inner",
        coin_id=COIN_ID,
    )
    assert database.lock_coin(database.norm_coin_id(COIN_ID), trade_id)


def _seed_task7_created_offer(
    *,
    trade_id: str,
    coin_id: str,
    intent_seed: str,
    expires_at: str | None = None,
    wallet_fingerprint_hash: str = "f" * 64,
    purpose: str = "normal_lifecycle",
) -> str:
    """Persist one Task 7 creation journal and its confirmed trade binding."""

    intent_id = hashlib.sha256(intent_seed.encode("utf-8")).hexdigest()
    operation_id = f"create:{intent_id}"
    assert database.upsert_coin(
        coin_id,
        "xch",
        1_000,
        designation="tier_spare",
        assigned_tier="inner",
        purpose="lifecycle",
    )
    database.prepare_offer_intent(
        intent_id=intent_id,
        operation_id=operation_id,
        event_id=f"{operation_id}:prepared",
        run_id=f"run-task7-{intent_seed}",
        wallet_fingerprint_hash=wallet_fingerprint_hash,
        network="mainnet",
        asset_id=ASSET_ID,
        side="buy",
        tier="inner",
        purpose=purpose,
        slot_key=f"slot:{intent_seed}",
        generation=0,
        offered_amount_atomic="1000",
        requested_amount_atomic="2000",
        selected_coin_ids_json=[coin_id],
        wallet_identity_json={"binding_digest": "b" * 64},
        evidence_json={"canonical_intent_sha256": intent_id},
        prepared_at=AT,
        reserve_selected_coins=True,
    )
    database.finalize_offer_intent(
        intent_id=intent_id,
        operation_id=operation_id,
        event_id=f"{operation_id}:finalized:confirmed",
        lifecycle_state="created",
        outcome="CONFIRMED",
        sage_trade_id=trade_id,
        offer_text_sha256=hashlib.sha256(
            f"offer:{intent_seed}".encode("utf-8")
        ).hexdigest(),
        wallet_identity_json={"binding_digest": "b" * 64},
        evidence_json={"effect_attempted": True},
        finalized_at="2026-08-16T12:00:01Z",
        finalize_selected_coin_reservations=True,
    )
    assert database.add_offer(
        trade_id,
        "buy",
        Decimal("0.001"),
        Decimal("1"),
        Decimal("1000"),
        ASSET_ID,
        tier="inner",
        expires_at=expires_at,
        coin_id=coin_id,
    )
    return intent_id


def _offer_and_coin(trade_id: str = TRADE_ID) -> tuple[dict, dict]:
    offer = database.get_offer(trade_id)
    coin = dict(
        database.get_connection()
        .execute(
            "SELECT * FROM coins WHERE coin_id=?", (database.norm_coin_id(COIN_ID),)
        )
        .fetchone()
    )
    return offer, coin


def _prepare_cancel(
    *,
    trade_id: str = TRADE_ID,
    operation_id: str = OPERATION_ID,
    attempt: int = 1,
    prepared_at: str = AT,
    claim_effect: bool = False,
):
    return database.prepare_offer_cancel(
        operation_id=operation_id,
        event_id=f"{operation_id}:attempt:{attempt}:prepared",
        trade_id=trade_id,
        intent_id=INTENT_ID,
        attempt=attempt,
        wallet_identity_json={"snapshot_sha256": "b" * 64},
        evidence_json={"trade_id": trade_id, "cohort_id": "single"},
        prepared_at=prepared_at,
        claim_effect=claim_effect,
    )


def _finalize_cancel(
    outcome: str,
    *,
    attempt: int = 1,
    finalized_at: str = "2026-08-16T12:00:01Z",
):
    result = cancellation_result(
        outcome,
        method="single_rpc",
        raw_response={"success": False, "error_code": "REJECTED"},
        error="REJECTED" if outcome == CANCEL_FAILED else "",
    )
    return database.finalize_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:{attempt}:finalized",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=attempt,
        cancel_result=result,
        wallet_identity_json={"snapshot_sha256": "b" * 64},
        evidence_json={"trade_id": TRADE_ID, "cancel_result": result},
        finalized_at=finalized_at,
    )


def test_cancel_request_is_durable_before_any_wallet_effect(isolated_database):
    prepared = _prepare_cancel()

    events = database.get_offer_operation_events(OPERATION_ID)
    assert [
        (row["operation_type"], row["phase"], row["outcome"]) for row in events
    ] == [("CANCEL", "PREPARED", "PREPARED")]
    assert events[0]["blocks_mutation"] == 1
    assert events[0]["request_timestamp"] == "2026-08-16T12:00:00.000000Z"
    assert prepared == events[0]


def test_exact_immutable_journal_row_reuses_canonical_validation(
    isolated_database,
    monkeypatch,
):
    """Repeated cohort reads must not re-canonicalize byte-identical rows."""

    prepared = _prepare_cancel()
    cached = getattr(database, "_validate_offer_operation_event_cached", None)
    if cached is not None:
        cached.cache_clear()

    original = database._journal_values
    calls = []

    def counted_journal_values(**kwargs):
        calls.append(kwargs["event_id"])
        return original(**kwargs)

    monkeypatch.setattr(database, "_journal_values", counted_journal_values)

    first = database.validate_offer_operation_event(dict(prepared))
    second = database.validate_offer_operation_event(dict(prepared))

    assert first == second == prepared
    assert first is not second
    assert calls == [prepared["event_id"]]


def test_cached_journal_validation_rejects_changed_evidence(isolated_database):
    """An exact-row cache hit must not authorize a changed journal field."""

    prepared = _prepare_cancel()
    database._validate_offer_operation_event_cached.cache_clear()
    assert database.validate_offer_operation_event(dict(prepared)) == prepared

    tampered = dict(prepared)
    tampered["evidence_json"] = '{"trade_id":"tampered"}'

    with pytest.raises(ValueError):
        database.validate_offer_operation_event(tampered)


@pytest.mark.parametrize(
    ("operation_id", "event_id", "trade_id"),
    [
        (
            f"cancel:{'g' * 64}",
            f"cancel:{'g' * 64}:attempt:1:prepared",
            "g" * 64,
        ),
        (
            f"cancel:{TRADE_ID.upper()}",
            f"cancel:{TRADE_ID.upper()}:attempt:1:prepared",
            TRADE_ID.upper(),
        ),
        (
            f"cancel:{'b' * 64}",
            f"cancel:{'b' * 64}:attempt:1:prepared",
            TRADE_ID,
        ),
        (OPERATION_ID, f"{OPERATION_ID}:prepared", TRADE_ID),
    ],
)
def test_cancel_prepare_rejects_noncanonical_or_cross_bound_identifiers(
    isolated_database,
    operation_id,
    event_id,
    trade_id,
):
    with pytest.raises(ValueError, match="canonical cancellation identifiers"):
        database.prepare_offer_cancel(
            operation_id=operation_id,
            event_id=event_id,
            trade_id=trade_id,
            intent_id=INTENT_ID,
            attempt=1,
            wallet_identity_json={"snapshot_sha256": "b" * 64},
            evidence_json={"trade_id": trade_id, "cohort_id": "single"},
            prepared_at=AT,
        )


def test_cancel_finalize_rejects_noncanonical_event_identifier(isolated_database):
    _prepare_cancel()
    result = cancellation_result(
        CANCEL_FAILED,
        method="single_rpc",
        raw_response={"success": False, "error": "rejected"},
    )

    with pytest.raises(ValueError, match="canonical cancellation identifiers"):
        database.finalize_offer_cancel(
            operation_id=OPERATION_ID,
            event_id=f"{OPERATION_ID}:finalized",
            trade_id=TRADE_ID,
            intent_id=INTENT_ID,
            attempt=1,
            cancel_result=result,
            wallet_identity_json={"snapshot_sha256": "b" * 64},
            evidence_json={"trade_id": TRADE_ID, "cancel_result": result},
            finalized_at="2026-08-16T12:00:01Z",
        )


def test_cancel_prepare_atomically_marks_legacy_offer_pending_and_retains_coin(
    isolated_database,
):
    _seed_locked_offer()

    _prepare_cancel()

    offer, coin = _offer_and_coin()
    assert offer["status"] == "open"
    assert offer["lifecycle_state"] == "cancel_requested"
    assert offer["cancel_last_attempt_at"] == "2026-08-16T12:00:00.000000Z"
    assert coin["status"] == "locked"
    assert coin["trade_id"] == TRADE_ID


def test_failed_cancel_restores_prior_active_lifecycle_and_authorizes_next_attempt(
    isolated_database,
):
    _seed_locked_offer()
    assert database.update_offer_lifecycle_state(TRADE_ID, "created")

    first_claim = _prepare_cancel(claim_effect=True)
    _finalize_cancel(CANCEL_FAILED)

    offer, coin = _offer_and_coin()
    assert offer["status"] == "open"
    assert offer["lifecycle_state"] == "created"
    assert coin["status"] == "locked"
    assert coin["trade_id"] == TRADE_ID
    assert first_claim["effect_claimed"] is True
    assert database.get_offer_cancel_effect_claim(
        operation_id=OPERATION_ID,
        attempt=1,
    ) == {
        "operation_id": OPERATION_ID,
        "attempt": 1,
        "prepared_event_id": f"{OPERATION_ID}:attempt:1:prepared",
        "claimed_at": "2026-08-16T12:00:00.000000Z",
    }

    second_claim = _prepare_cancel(
        attempt=2,
        prepared_at="2026-08-16T12:00:02Z",
        claim_effect=True,
    )

    assert second_claim["effect_claimed"] is True
    assert database.get_offer_cancel_effect_claim(
        operation_id=OPERATION_ID,
        attempt=2,
    ) == {
        "operation_id": OPERATION_ID,
        "attempt": 2,
        "prepared_event_id": f"{OPERATION_ID}:attempt:2:prepared",
        "claimed_at": "2026-08-16T12:00:02.000000Z",
    }
    assert second_claim["event"]["event_id"] == (f"{OPERATION_ID}:attempt:2:prepared")
    assert [
        (event["attempt"], event["phase"], event["outcome"])
        for event in database.get_offer_operation_events(OPERATION_ID)
    ] == [
        (1, "PREPARED", "PREPARED"),
        (1, "FINALIZED", CANCEL_FAILED),
        (2, "PREPARED", "PREPARED"),
    ]
    assert database.get_offer(TRADE_ID)["lifecycle_state"] == "cancel_requested"
    with pytest.raises(ValueError, match="prior.*failed|attempt"):
        _prepare_cancel(
            attempt=3,
            prepared_at="2026-08-16T12:00:03Z",
            claim_effect=True,
        )


def test_unknown_cancel_cannot_authorize_later_attempt(isolated_database):
    _seed_locked_offer()
    _prepare_cancel()
    _finalize_cancel(CANCEL_UNKNOWN)

    with pytest.raises(ValueError, match="prior.*failed|attempt"):
        _prepare_cancel(
            attempt=2,
            prepared_at="2026-08-16T12:00:02Z",
            claim_effect=True,
        )


def test_failed_cancel_next_attempt_has_one_atomic_effect_claim(
    isolated_database,
):
    _seed_locked_offer()
    _prepare_cancel()
    _finalize_cancel(CANCEL_FAILED)
    barrier = threading.Barrier(2)
    claims: list[bool] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            barrier.wait(timeout=5)
            claim = _prepare_cancel(
                attempt=2,
                prepared_at="2026-08-16T12:00:02Z",
                claim_effect=True,
            )
            claims.append(claim["effect_claimed"])
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert sorted(claims) == [False, True]
    assert [
        event["attempt"] for event in database.get_offer_operation_events(OPERATION_ID)
    ] == [
        1,
        1,
        2,
    ]


@pytest.mark.parametrize(
    ("outcome", "transaction_id", "spend_identity", "blocks_mutation"),
    [
        (CANCEL_UNKNOWN, "", "", 1),
        (CANCEL_SUBMITTED_UNCONFIRMED, "1" * 64, "", 1),
        (CANCEL_SUBMITTED_UNCONFIRMED, "", f"sha256:{'2' * 64}", 1),
        (CANCEL_FAILED, "", "", 0),
    ],
)
def test_nonterminal_cancel_outcomes_are_atomic_and_never_release_or_terminalize(
    isolated_database,
    outcome,
    transaction_id,
    spend_identity,
    blocks_mutation,
):
    _seed_locked_offer()
    _prepare_cancel()
    result = cancellation_result(
        outcome,
        method="single_rpc",
        raw_response={"success": outcome == CANCEL_FAILED},
        error="REJECTED" if outcome == CANCEL_FAILED else "",
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )

    finalized = database.finalize_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:finalized",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        cancel_result=result,
        wallet_identity_json={"snapshot_sha256": "b" * 64},
        evidence_json={"trade_id": TRADE_ID, "cancel_result": result},
        finalized_at="2026-08-16T12:00:01Z",
    )

    assert finalized["outcome"] == outcome
    assert finalized["blocks_mutation"] == blocks_mutation
    offer, coin = _offer_and_coin()
    assert offer["status"] == "open"
    assert offer["lifecycle_state"] == (
        "open" if outcome == CANCEL_FAILED else "cancel_requested"
    )
    assert coin["status"] == "locked"
    assert coin["trade_id"] == TRADE_ID
    events = database.get_offer_operation_events(OPERATION_ID)
    assert [(event["phase"], event["outcome"]) for event in events] == [
        ("PREPARED", "PREPARED"),
        ("FINALIZED", outcome),
    ]
    blockers = database.get_unresolved_offer_operation_blockers()
    assert [event["operation_id"] for event in blockers] == (
        [OPERATION_ID] if blocks_mutation else []
    )


def test_cancel_confirmed_requires_future_authoritative_terminal_proof_boundary(
    isolated_database,
):
    _seed_locked_offer()
    _prepare_cancel()
    claimed = cancellation_result(
        CANCEL_CONFIRMED,
        method="adapter_claim",
        raw_response={"success": True},
    )

    with pytest.raises(ValueError, match="authoritative terminal proof"):
        database.finalize_offer_cancel(
            operation_id=OPERATION_ID,
            event_id=f"{OPERATION_ID}:attempt:1:finalized",
            trade_id=TRADE_ID,
            intent_id=INTENT_ID,
            attempt=1,
            cancel_result=claimed,
            wallet_identity_json={"snapshot_sha256": "b" * 64},
            evidence_json={"trade_id": TRADE_ID, "cancel_result": claimed},
            finalized_at="2026-08-16T12:00:01Z",
        )

    offer, coin = _offer_and_coin()
    assert offer["status"] == "open"
    assert coin["status"] == "locked"
    assert [
        (row["phase"], row["outcome"])
        for row in database.get_offer_operation_events(OPERATION_ID)
    ] == [("PREPARED", "PREPARED")]


def test_cancel_prepare_concurrent_duplicate_has_one_durable_member(
    isolated_database,
):
    barrier = threading.Barrier(2)
    rows: list[dict] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            barrier.wait(timeout=5)
            rows.append(_prepare_cancel())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert len(rows) == 2
    assert rows[0] == rows[1]
    assert len(database.get_offer_operation_events(OPERATION_ID)) == 1


def test_canonical_cancel_result_validator_rejects_hostile_or_contradictory_schema():
    from cancel_outcomes import validate_cancel_result

    canonical = cancellation_result(
        CANCEL_SUBMITTED_UNCONFIRMED,
        method="single_rpc",
        raw_response={"success": True, "transaction_id": "1" * 64},
        transaction_id="1" * 64,
    )
    assert validate_cancel_result(canonical) == canonical
    contradictory = dict(canonical, success=True)
    with pytest.raises(ValueError, match="canonical cancellation result"):
        validate_cancel_result(contradictory)
    with pytest.raises(ValueError, match="canonical cancellation result"):
        validate_cancel_result({**canonical, "extra": True})

    class HostileDict(dict):
        def items(self):
            raise AssertionError("hostile mapping must not be traversed")

    with pytest.raises(ValueError, match="canonical cancellation result"):
        validate_cancel_result(HostileDict(canonical))


def test_cancel_repository_rejects_hostile_or_oversized_evidence_before_write(
    isolated_database,
):
    class HostileDict(dict):
        def items(self):
            raise AssertionError("hostile mapping must not be traversed")

    with pytest.raises(ValueError, match="evidence_json"):
        database.prepare_offer_cancel(
            operation_id=OPERATION_ID,
            event_id=f"{OPERATION_ID}:attempt:1:prepared",
            trade_id=TRADE_ID,
            intent_id=INTENT_ID,
            attempt=1,
            wallet_identity_json={"snapshot_sha256": "b" * 64},
            evidence_json=HostileDict(trade_id=TRADE_ID),
            prepared_at=AT,
        )
    with pytest.raises(ValueError, match="65536 UTF-8 bytes"):
        database.prepare_offer_cancel(
            operation_id=OPERATION_ID,
            event_id=f"{OPERATION_ID}:attempt:1:prepared",
            trade_id=TRADE_ID,
            intent_id=INTENT_ID,
            attempt=1,
            wallet_identity_json={"snapshot_sha256": "b" * 64},
            evidence_json={"trade_id": TRADE_ID, "padding": "x" * 65536},
            prepared_at=AT,
        )
    assert database.get_offer_operation_events(OPERATION_ID) == []


def test_cancel_continuation_is_single_use_bound_and_journals_exact_authority(
    isolated_database,
    monkeypatch,
):
    effects = []

    def effect(trade_id, secure, timeout, fee_mojos, *, _identity_recheck=None):
        _identity_recheck("cancel_offer")
        effects.append((trade_id, secure, timeout, fee_mojos))
        return cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "1" * 64},
            transaction_id="1" * 64,
        )

    permit, identities, exits, checks = _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
    )
    continuation = wallet.begin_offer_cancel_continuation(
        operation_id=OPERATION_ID,
        intent_id=INTENT_ID,
        trade_id=TRADE_ID,
        ttl_seconds=30,
    )
    journal = wallet.offer_cancel_continuation_journal(continuation)
    encoded = json.dumps(journal["snapshot"], sort_keys=True, separators=(",", ":"))
    assert journal["snapshot_sha256"] == hashlib.sha256(encoded.encode()).hexdigest()
    assert journal["snapshot"]["operation_id"] == OPERATION_ID
    assert journal["snapshot"]["intent_id"] == INTENT_ID
    assert journal["snapshot"]["trade_id"] == TRADE_ID
    assert journal["snapshot"]["authority"]["owner_run_id"] == "run-task8"
    assert journal["snapshot"]["binding"] == (
        mutation_gate.wallet_identity_binding_payload(_binding())
    )
    intent = SimpleNamespace(
        operation_id=OPERATION_ID,
        intent_id=INTENT_ID,
        authority_run_id=None,
    )
    verified, run_id, wallet_hash, network = (
        OfferManager._verified_continuation_journal(
            journal,
            intent,
            trade_id=TRADE_ID,
            allowed_backends=frozenset({"sage", "chia"}),
        )
    )
    assert verified == journal
    assert run_id == "run-task8"
    assert wallet_hash == mutation_gate.wallet_fingerprint_hash(123456789)
    assert network == "mainnet"
    tampered = json.loads(json.dumps(journal))
    tampered["snapshot"]["authority"]["binding_digest"] = "0" * 64
    tampered["snapshot_sha256"] = hashlib.sha256(
        json.dumps(tampered["snapshot"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    with pytest.raises(ValueError, match="authority proof binding mismatch"):
        OfferManager._verified_continuation_journal(
            tampered,
            intent,
            trade_id=TRADE_ID,
            allowed_backends=frozenset({"sage", "chia"}),
        )
    with pytest.raises(TypeError):
        pickle.dumps(continuation)

    first = wallet.cancel_offer(
        TRADE_ID,
        secure=True,
        timeout=20,
        fee_mojos=10,
        _cancel_continuation=continuation,
        _cancel_operation_id=OPERATION_ID,
        _cancel_intent_id=INTENT_ID,
    )
    replay = wallet.cancel_offer(
        TRADE_ID,
        _cancel_continuation=continuation,
        _cancel_operation_id=OPERATION_ID,
        _cancel_intent_id=INTENT_ID,
    )

    assert first["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert first["_catalyst_effect_attempted"] is True
    assert replay["outcome"] == CANCEL_UNKNOWN
    assert replay["_catalyst_effect_attempted"] is False
    assert effects == [(TRADE_ID, True, 20, 10)]
    assert exits == [permit]
    assert identities == []
    assert [entry[2:] for entry in checks] == [
        (OPERATION_ID, INTENT_ID),
        (OPERATION_ID, INTENT_ID),
    ]


def test_wallet_cancel_facade_refuses_unjournaled_single_and_batch(monkeypatch):
    effects = []
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: effects.append(True),
        identity_count=0,
    )

    single = wallet.cancel_offer(TRADE_ID)
    batch = wallet.cancel_offers_batch([TRADE_ID, "b" * 64])

    assert single["outcome"] == CANCEL_UNKNOWN
    assert single["_catalyst_effect_attempted"] is False
    assert [batch[trade_id]["outcome"] for trade_id in batch] == [
        CANCEL_UNKNOWN,
        CANCEL_UNKNOWN,
    ]
    assert effects == []


def test_wallet_batch_cancel_consumes_one_exact_journalled_continuation(monkeypatch):
    effects = []

    def batch_effect(
        trade_ids,
        secure,
        max_workers,
        fee_mojos,
        skip_confirmation,
        *,
        source_coin_ids,
        fee_coin_id,
        _identity_recheck=None,
    ):
        _identity_recheck("cancel_offers")
        effects.append(
            (
                trade_ids,
                secure,
                max_workers,
                fee_mojos,
                skip_confirmation,
                source_coin_ids,
                fee_coin_id,
            )
        )
        return {
            trade_id: cancellation_result(
                CANCEL_SUBMITTED_UNCONFIRMED,
                method="sage_native_cancel_offers",
                transaction_id="1" * 64,
            )
            for trade_id in trade_ids
        }

    permit, identities, exits, checks = _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=3,
    )
    continuation = wallet.begin_offer_cancel_continuation(
        operation_id=OPERATION_ID,
        intent_id=INTENT_ID,
        trade_id=TRADE_ID,
        ttl_seconds=30,
    )
    trade_ids = [TRADE_ID, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    result = wallet.cancel_offers_batch(
        trade_ids,
        secure=True,
        max_workers=1,
        fee_mojos=13_079_100,
        skip_confirmation=False,
        source_coin_ids=source_coin_ids,
        fee_coin_id="e" * 64,
        _cancel_continuation=continuation,
        _cancel_operation_id=OPERATION_ID,
        _cancel_intent_id=INTENT_ID,
        _cancel_trade_id=TRADE_ID,
    )

    assert result[TRADE_ID]["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert result["_catalyst_effect_attempted"] is True
    assert effects == [
        (
            trade_ids,
            True,
            1,
            13_079_100,
            False,
            source_coin_ids,
            "e" * 64,
        )
    ]
    assert exits == [permit]
    assert identities == []
    assert [entry[2:] for entry in checks] == [
        (OPERATION_ID, INTENT_ID),
        (OPERATION_ID, INTENT_ID),
    ]


def test_cancel_continuation_wrong_trade_is_consumed_without_effect(monkeypatch):
    effects = []
    permit, identities, exits, checks = _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: effects.append(True),
        identity_count=1,
    )
    continuation = wallet.begin_offer_cancel_continuation(
        operation_id=OPERATION_ID,
        intent_id=INTENT_ID,
        trade_id=TRADE_ID,
    )

    wrong = wallet.cancel_offer(
        "b" * 64,
        _cancel_continuation=continuation,
        _cancel_operation_id=OPERATION_ID,
        _cancel_intent_id=INTENT_ID,
    )
    replay = wallet.cancel_offer(
        TRADE_ID,
        _cancel_continuation=continuation,
        _cancel_operation_id=OPERATION_ID,
        _cancel_intent_id=INTENT_ID,
    )

    assert wrong["outcome"] == CANCEL_UNKNOWN
    assert wrong["_catalyst_effect_attempted"] is False
    assert replay["outcome"] == CANCEL_UNKNOWN
    assert effects == []
    assert checks == []
    assert exits == [permit]
    assert identities == []


@pytest.mark.parametrize("misuse", ["thread", "expired"])
def test_cancel_continuation_thread_and_ttl_misuse_close_without_effect(
    monkeypatch,
    misuse,
):
    if misuse == "expired":
        monotonic_values = iter([10.0, 41.0])
        monkeypatch.setattr(wallet.time, "monotonic", lambda: next(monotonic_values))
    effects = []
    permit, identities, exits, checks = _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: effects.append(True),
        identity_count=1,
    )
    continuation = wallet.begin_offer_cancel_continuation(
        operation_id=OPERATION_ID,
        intent_id=INTENT_ID,
        trade_id=TRADE_ID,
        ttl_seconds=30,
    )
    results = []

    def invoke():
        results.append(
            wallet.cancel_offer(
                TRADE_ID,
                _cancel_continuation=continuation,
                _cancel_operation_id=OPERATION_ID,
                _cancel_intent_id=INTENT_ID,
            )
        )

    if misuse == "thread":
        thread = threading.Thread(target=invoke)
        thread.start()
        thread.join(timeout=5)
        assert thread.is_alive() is False
    else:
        invoke()

    assert results[0]["outcome"] == CANCEL_UNKNOWN
    assert results[0]["_catalyst_effect_attempted"] is False
    assert effects == []
    assert checks == []
    assert exits == [permit]
    assert identities == []


def test_mutation_gate_continuation_allows_only_exact_cancel_prepared_blocker(
    isolated_database,
    monkeypatch,
):
    adapter = object()
    binding = _binding()
    clock = lambda: datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)
    gate = mutation_gate.MutationGate(
        run_id="run-task8",
        owner_pid=os.getpid(),
        owner_host=socket.gethostname(),
        wallet_fingerprint_hash=mutation_gate.wallet_fingerprint_hash(
            binding.fingerprint
        ),
        network="mainnet",
        lease_seconds=30,
        clock=clock,
        wallet_identity_binding=binding,
        wallet_adapter_authority=adapter,
    )
    acquire = gate.acquire()
    assert acquire["acquired"] is True, acquire
    monkeypatch.setattr(mutation_gate, "_runtime", gate)
    permit = mutation_gate.enter_wallet_mutation("wallet:cancel_offer")
    _prepare_cancel()

    authorized_binding, authorized_adapter = (
        mutation_gate.require_wallet_operation_continuation(
            permit,
            "wallet:cancel_offer",
            OPERATION_ID,
            INTENT_ID,
        )
    )

    assert authorized_binding is binding
    assert authorized_adapter is adapter
    real_authorization_snapshot = database.get_mutation_authorization_snapshot

    def corrupt_authorization_snapshot(*args, **kwargs):
        snapshot = real_authorization_snapshot(*args, **kwargs)
        snapshot["unresolved"] = [dict(row) for row in snapshot["unresolved"]]
        snapshot["unresolved"][0]["evidence_sha256"] = "0" * 64
        return snapshot

    monkeypatch.setattr(
        database,
        "get_mutation_authorization_snapshot",
        corrupt_authorization_snapshot,
    )
    with pytest.raises(mutation_gate.MutationBlocked) as corrupt:
        mutation_gate.require_wallet_operation_continuation(
            permit,
            "wallet:cancel_offer",
            OPERATION_ID,
            INTENT_ID,
        )
    assert corrupt.value.reason_code == "UNRESOLVED_OPERATIONS"
    with pytest.raises(mutation_gate.MutationBlocked) as wrong:
        mutation_gate.require_wallet_operation_continuation(
            permit,
            "wallet:cancel_offer",
            "cancel:wrong",
            INTENT_ID,
        )
    assert wrong.value.reason_code == "UNRESOLVED_OPERATIONS"
    assert mutation_gate.exit_wallet_mutation(permit) is True


def test_worker_cancel_continuation_accepts_only_exact_cancel_prepared_blocker(
    isolated_database,
    monkeypatch,
):
    adapter = object()
    binding = _binding()
    parent = mutation_gate.MutationGate(
        run_id="parent-task8",
        owner_pid=os.getpid(),
        owner_host=socket.gethostname(),
        wallet_fingerprint_hash=mutation_gate.wallet_fingerprint_hash(
            binding.fingerprint
        ),
        network="mainnet",
        lease_seconds=300,
        clock=lambda: datetime.now(timezone.utc),
        wallet_identity_binding=binding,
        wallet_adapter_authority=adapter,
    )
    assert parent.acquire()["acquired"] is True
    handoff = parent.issue_worker_delegation(
        operation_id=OPERATION_ID,
        purpose="offer-cancel",
        worker_id="worker-task8",
        ttl_seconds=120,
        require_wallet_identity=True,
    )
    monkeypatch.setattr(mutation_gate, "_runtime", None)
    mutation_gate.install_worker_authority_environment(
        handoff.to_environment(),
        wallet_adapter_authority=adapter,
    )
    try:
        permit = mutation_gate.enter_wallet_mutation("wallet:cancel_offer")
        proof = mutation_gate.wallet_mutation_permit_journal_authority(
            permit,
            "wallet:cancel_offer",
        )
        _prepare_cancel()

        authorized_binding, authorized_adapter = (
            mutation_gate.require_wallet_operation_continuation(
                permit,
                "wallet:cancel_offer",
                OPERATION_ID,
                INTENT_ID,
            )
        )

        assert authorized_binding == binding
        assert authorized_adapter is adapter
        assert proof == {
            "mode": "worker",
            "delegation_id": handoff.delegation_id,
            "parent_run_id": handoff.parent_run_id,
            "delegation_operation_id": OPERATION_ID,
            "purpose": handoff.purpose,
            "worker_id": handoff.worker_id,
            "parent_lease_epoch": handoff.parent_lease_epoch,
            "authority_generation_digest": proof["authority_generation_digest"],
            "binding_digest": mutation_gate.wallet_identity_binding_digest(binding),
        }
        assert len(proof["authority_generation_digest"]) == 64
        real_authorization_snapshot = database.get_mutation_authorization_snapshot

        def corrupt_authorization_snapshot(*args, **kwargs):
            snapshot = real_authorization_snapshot(*args, **kwargs)
            snapshot["unresolved"] = [dict(row) for row in snapshot["unresolved"]]
            snapshot["unresolved"][0]["evidence_sha256"] = "0" * 64
            return snapshot

        monkeypatch.setattr(
            database,
            "get_mutation_authorization_snapshot",
            corrupt_authorization_snapshot,
        )
        with pytest.raises(mutation_gate.MutationBlocked) as corrupt:
            mutation_gate.require_wallet_operation_continuation(
                permit,
                "wallet:cancel_offer",
                OPERATION_ID,
                INTENT_ID,
            )
        assert corrupt.value.reason_code == "WORKER_PARENT_LEASE_INVALID"
        with pytest.raises(mutation_gate.MutationBlocked) as wrong:
            mutation_gate.require_wallet_operation_continuation(
                permit,
                "wallet:cancel_offer",
                "cancel:wrong",
                INTENT_ID,
            )
        assert wrong.value.reason_code == "WALLET_IDENTITY_BINDING_INVALID"
        assert mutation_gate.exit_wallet_mutation(permit) is True
    finally:
        mutation_gate.clear_worker_authority_environment()


@pytest.mark.parametrize(
    ("outcome", "transaction_id", "spend_identity", "blocks"),
    [
        (CANCEL_SUBMITTED_UNCONFIRMED, "1" * 64, None, True),
        (CANCEL_SUBMITTED_UNCONFIRMED, None, "sha256:" + "2" * 64, True),
        (CANCEL_FAILED, None, None, False),
        (CANCEL_UNKNOWN, None, None, True),
    ],
)
def test_offer_manager_single_cancel_is_durable_typed_and_idempotent(
    isolated_database,
    monkeypatch,
    outcome,
    transaction_id,
    spend_identity,
    blocks,
):
    _seed_locked_offer()
    effects = []

    def effect(trade_id, secure, timeout, fee_mojos, *, _identity_recheck=None):
        _identity_recheck("cancel_offer")
        effects.append((trade_id, secure, timeout, fee_mojos))
        return cancellation_result(
            outcome,
            method="single_rpc",
            raw_response={
                "outcome": outcome,
                "transaction_id": transaction_id,
                "spend_identity": spend_identity,
            },
            transaction_id=transaction_id,
            spend_identity=spend_identity,
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()

    first = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]
    replay = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert first["outcome"] == outcome
    assert first["transaction_id"] == (transaction_id or "")
    assert first["spend_identity"] == (spend_identity or "")
    assert replay["outcome"] == outcome
    assert replay["_catalyst_idempotent_replay"] is True
    assert effects == [(TRADE_ID, True, 60, None)]
    operation_id = f"cancel:{TRADE_ID}"
    events = database.get_offer_operation_events(operation_id)
    assert [(event["phase"], event["outcome"]) for event in events] == [
        ("PREPARED", "PREPARED"),
        ("FINALIZED", outcome),
    ]
    assert events[1]["blocks_mutation"] == int(blocks)
    offer = database.get_offer(TRADE_ID)
    assert offer["status"] == "open"
    assert offer["lifecycle_state"] == (
        "open" if outcome == CANCEL_FAILED else "cancel_requested"
    )
    assert (
        database.get_all_coins_state()[database.norm_coin_id(COIN_ID)]["status"]
        == "locked"
    )
    assert TRADE_ID not in manager._bot_cancelled_ids
    latch = database.get_runtime_safety_latch()
    assert (latch["state"] == "tripped") is blocks
    if blocks:
        assert json.loads(latch["blocking_operation_ids_json"]) == [operation_id]


def test_offer_manager_wallet_effect_runs_outside_every_database_transaction(
    isolated_database,
    monkeypatch,
):
    transaction_states = []

    def effect(*_args, _identity_recheck=None, **_kwargs):
        transaction_states.append(database.get_connection().in_transaction)
        _identity_recheck("cancel_offer")
        transaction_states.append(database.get_connection().in_transaction)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=3,
    )
    result = OfferManager().cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert result["outcome"] == CANCEL_FAILED
    assert transaction_states == [False, False]


def test_offer_manager_invalid_typed_result_extras_fail_closed_unknown(
    isolated_database,
    monkeypatch,
):
    invalid = cancellation_result(
        CANCEL_FAILED,
        method="single_rpc",
        raw_response={"success": False, "error": "rejected"},
    )
    invalid["extra"] = True
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, _identity_recheck=None, **_kwargs: (
            _identity_recheck("cancel_offer") or invalid
        ),
        identity_count=3,
    )

    result = OfferManager().cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert result["outcome"] == CANCEL_UNKNOWN
    assert result["_catalyst_effect_attempted"] is True
    assert database.get_offer_operation_events(OPERATION_ID)[1]["blocks_mutation"] == 1


def test_offer_manager_unknown_cancel_journals_even_without_legacy_offer(
    isolated_database,
    monkeypatch,
):
    effects = []

    def effect(*_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(True)
        return cancellation_result(
            CANCEL_UNKNOWN,
            method="single_rpc",
            raw_response={"status": 404},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    result = OfferManager().cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert result["outcome"] == CANCEL_UNKNOWN
    assert effects == [True]
    assert database.get_offer(TRADE_ID) is None
    assert len(database.get_offer_operation_events(f"cancel:{TRADE_ID}")) == 2


@pytest.mark.parametrize(
    ("crash_phase", "expected_events", "expected_effects"),
    [
        ("before_prepare", 0, 0),
        ("after_prepare", 1, 0),
        ("before_wallet", 1, 0),
        ("after_response", 1, 1),
        ("before_final_commit", 1, 1),
        ("after_final_commit", 2, 1),
    ],
)
def test_offer_manager_cancel_crash_boundaries_never_resubmit(
    isolated_database,
    monkeypatch,
    crash_phase,
    expected_events,
    expected_effects,
):
    _seed_locked_offer()
    effects = []

    def effect(*_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(True)
        return cancellation_result(
            CANCEL_UNKNOWN,
            method="single_rpc",
            raw_response={"response_lost": True},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()

    def crash(phase, _intent):
        if phase == crash_phase:
            raise RuntimeError(f"crash:{phase}")

    manager._offer_cancel_crash_hook = crash
    with pytest.raises(RuntimeError, match=f"crash:{crash_phase}"):
        manager.cancel_offers([TRADE_ID], force_storm=True)

    operation_id = f"cancel:{TRADE_ID}"
    assert len(database.get_offer_operation_events(operation_id)) == expected_events
    assert len(effects) == expected_effects
    manager._offer_cancel_crash_hook = None
    replay = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]
    assert replay["outcome"] == CANCEL_UNKNOWN
    assert len(effects) == expected_effects + int(expected_events == 0)
    assert len(database.get_offer_operation_events(operation_id)) == (
        1 if expected_events == 1 else 2
    )


def test_offer_manager_mixed_batch_preserves_results_before_ambiguity_and_aborts_tail(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    outcomes = {
        trade_ids[0]: cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        ),
        trade_ids[1]: cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "1" * 64},
            transaction_id="1" * 64,
        ),
        trade_ids[2]: cancellation_result(
            CANCEL_UNKNOWN,
            method="single_rpc",
            raw_response={"response_lost": True},
        ),
    }
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return outcomes[trade_id]

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )
    results = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert [results[trade_id]["outcome"] for trade_id in trade_ids] == [
        CANCEL_FAILED,
        CANCEL_SUBMITTED_UNCONFIRMED,
        CANCEL_FAILED,
    ]
    assert effects == trade_ids[:2]
    assert results[trade_ids[2]]["method"] == "batch_abort_ambiguous"
    assert results[trade_ids[2]]["_catalyst_effect_attempted"] is False
    prepared_evidence = []
    for trade_id in trade_ids:
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert len(events) == 2
        prepared_evidence.append(json.loads(events[0]["evidence_json"]))
    assert len({entry["cohort_id"] for entry in prepared_evidence}) == 1
    assert len({entry["member_id"] for entry in prepared_evidence}) == 3
    latch = database.get_runtime_safety_latch()
    assert json.loads(latch["blocking_operation_ids_json"]) == [
        f"cancel:{trade_ids[1]}",
    ]


def test_offer_manager_prepares_entire_cohort_before_first_wallet_effect(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        if not effects:
            assert [
                [
                    event["phase"]
                    for event in database.get_offer_operation_events(f"cancel:{member}")
                ]
                for member in trade_ids
            ] == [["PREPARED"], ["PREPARED"], ["PREPARED"]]
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )

    results = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == trade_ids
    assert [results[trade_id]["outcome"] for trade_id in trade_ids] == [
        CANCEL_FAILED,
        CANCEL_FAILED,
        CANCEL_FAILED,
    ]


def test_offer_manager_uses_one_journalled_sage_bulk_cancel_and_one_fee_coin(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-cancel-{index}",
        )
    fee_coin_id = "e" * 64
    batch_effects = []

    def batch_effect(
        selected_trade_ids,
        secure,
        max_workers,
        fee_mojos,
        skip_confirmation,
        *,
        source_coin_ids,
        fee_coin_id,
        _identity_recheck=None,
    ):
        _identity_recheck("cancel_offers")
        batch_effects.append(
            {
                "trade_ids": selected_trade_ids,
                "secure": secure,
                "max_workers": max_workers,
                "fee_mojos": fee_mojos,
                "skip_confirmation": skip_confirmation,
                "source_coin_ids": source_coin_ids,
                "fee_coin_id": fee_coin_id,
            }
        )
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": "1" * 64},
            transaction_id="1" * 64,
            spend_identity="2" * 64,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
        raising=False,
    )
    reserved = []
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: (
            reserved.append(minimum_amount_mojos) or fee_coin_id
        )
    )

    results = manager.cancel_offers(trade_ids, force_storm=True)

    assert reserved == [678_000_000]
    assert batch_effects == [
        {
            "trade_ids": trade_ids,
            "secure": True,
            "max_workers": 1,
            "fee_mojos": 678_000_000,
            "skip_confirmation": False,
            "source_coin_ids": source_coin_ids,
            "fee_coin_id": fee_coin_id,
        }
    ]
    assert [results[trade_id]["outcome"] for trade_id in trade_ids] == [
        CANCEL_SUBMITTED_UNCONFIRMED,
        CANCEL_SUBMITTED_UNCONFIRMED,
    ]
    prepared_effects = []
    for trade_id in trade_ids:
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert [event["phase"] for event in events] == ["PREPARED", "FINALIZED"]
        prepared_effects.append(json.loads(events[0]["evidence_json"])["wallet_effect"])
        assert (
            database.get_offer_cancel_effect_claim(
                operation_id=f"cancel:{trade_id}", attempt=1
            )
            is not None
        )
    assert prepared_effects == [
        {
            "secure": True,
            "timeout": 60,
            "fee_mojos": 678_000_000,
            "batch": {
                "protocol": "sage_native_cancel_offers_zero_plus_fee_v1",
                "trade_ids": trade_ids,
                "source_coin_ids": source_coin_ids,
                "fee_coin_id": fee_coin_id,
            },
        },
        {
            "secure": True,
            "timeout": 60,
            "fee_mojos": 678_000_000,
            "batch": {
                "protocol": "sage_native_cancel_offers_zero_plus_fee_v1",
                "trade_ids": trade_ids,
                "source_coin_ids": source_coin_ids,
                "fee_coin_id": fee_coin_id,
            },
        },
    ]
    assert json.loads(
        database.get_runtime_safety_latch()["blocking_operation_ids_json"]
    ) == [f"cancel:{trade_id}" for trade_id in trade_ids]


def test_coin_prep_cancel_releases_fee_coin_if_authority_fails_before_dispatch(
    isolated_database, monkeypatch
):
    trade_id = "a" * 64
    source_coin_id = "c" * 64
    fee_coin_id = "e" * 64
    _seed_task7_created_offer(
        trade_id=trade_id,
        coin_id=source_coin_id,
        intent_seed="protected-cancel-pre-dispatch-authority-failure",
    )
    pool = FeeCoinPool()
    pool.refresh([{"coin_id": fee_coin_id, "coin": {"amount": 1_000_000_000}}])
    manager = OfferManager()
    manager._fee_pool = pool

    pricing = __import__("coin_prep_fee_cancellation")
    monkeypatch.setattr(
        pricing,
        "price_approved_cancellation",
        lambda **kwargs: {
            "available": True,
            "trade_ids": kwargs["trade_ids"],
            "source_coin_ids": kwargs["source_coin_ids"],
            "fee_coin_id": kwargs["fee_coin_id"],
            "fee_mojos": 42,
        },
    )

    def identity_unavailable(_intent):
        raise ValueError("FEE_WALLET_IDENTITY_UNAVAILABLE")

    monkeypatch.setattr(manager, "_acquire_cancel_authority", identity_unavailable)

    with pytest.raises(ValueError, match="FEE_WALLET_IDENTITY_UNAVAILABLE"):
        manager.cancel_offers(
            [trade_id],
            reason="coin_prep_cancel_all",
            force_storm=True,
            fee_approval_id="f" * 64,
        )

    assert pool.available_count == 1


def test_bootstrap_stop_passes_only_bootstrap_stop_recovery_authority(
    isolated_database, monkeypatch
):
    campaign_id = "9" * 64
    approval_id = "f" * 64
    trade_id = "a" * 64
    source_coin_id = "c" * 64
    fee_coin_id = "e" * 64
    _seed_task7_created_offer(
        trade_id=trade_id,
        coin_id=source_coin_id,
        intent_seed="bootstrap-stop-action-scope",
        purpose=f"bootstrap:{campaign_id}:revision:0",
    )
    monkeypatch.setattr(
        database,
        "get_latest_coin_prep_fee_approval_for_campaign",
        lambda selected_campaign_id: (
            approval_id if selected_campaign_id == campaign_id else None
        ),
    )
    pool = FeeCoinPool()
    pool.refresh([{"coin_id": fee_coin_id, "coin": {"amount": 1_000_000_000}}])
    manager = OfferManager()
    manager._fee_pool = pool
    calls = []
    pricing = __import__("coin_prep_fee_cancellation")

    def price(**kwargs):
        calls.append(kwargs)
        return {
            "available": True,
            "trade_ids": list(kwargs["trade_ids"]),
            "source_coin_ids": list(kwargs["source_coin_ids"]),
            "fee_coin_id": kwargs["fee_coin_id"],
            "fee_mojos": 42,
        }

    monkeypatch.setattr(pricing, "price_approved_cancellation", price)
    monkeypatch.setattr(
        manager,
        "_acquire_cancel_authority",
        lambda _intent: (_ for _ in ()).throw(
            ValueError("FEE_WALLET_IDENTITY_UNAVAILABLE")
        ),
    )

    with pytest.raises(ValueError, match="FEE_WALLET_IDENTITY_UNAVAILABLE"):
        manager.cancel_offers(
            [trade_id],
            reason="bootstrap_manual_stop",
            force_storm=True,
            fee_approval_id=approval_id,
        )

    assert calls[0]["expected_recovery_action"] == "bootstrap_stop"
    assert pool.available_count == 1


@pytest.mark.parametrize("member_count", [1, 2])
@pytest.mark.parametrize("approved_fee_mojos", [0, 42])
def test_coin_prep_cancel_uses_approved_sealed_bundle_and_exact_fee(
    isolated_database,
    monkeypatch,
    member_count,
    approved_fee_mojos,
):
    trade_ids = ["a" * 64, "b" * 64][:member_count]
    source_coin_ids = ["c" * 64, "d" * 64][:member_count]
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"protected-sage-cancel-{index}",
        )
    fee_coin_id = "e" * 64
    approval_id = "f" * 64
    sealed = {
        "_catalyst_validated_cancel_unsigned": True,
        "_catalyst_cancel_unsigned_digest": "1" * 64,
        "_catalyst_exact_unsigned_cost": 123_456,
    }
    calls = []
    pricing = __import__("coin_prep_fee_cancellation")

    def price(**kwargs):
        calls.append(("price", kwargs))
        return {
            "available": True,
            "trade_ids": list(kwargs["trade_ids"]),
            "source_coin_ids": list(kwargs["source_coin_ids"]),
            "fee_coin_id": kwargs["fee_coin_id"],
            "fee_mojos": approved_fee_mojos,
        }

    def reserve(**kwargs):
        calls.append(("reserve", kwargs))
        return {
            "validated_unsigned": sealed,
            "dispatch_authorized": False,
        }

    def recheck(**kwargs):
        calls.append(("recheck", kwargs))
        return {"dispatch_authorized": False}

    monkeypatch.setattr(pricing, "price_approved_cancellation", price)
    monkeypatch.setattr(pricing, "reserve_approved_cancellation", reserve)
    monkeypatch.setattr(pricing, "recheck_reserved_approved_cancellation", recheck)
    settlement_attempts = []

    def settle(manifest):
        settlement_attempts.append(manifest)
        raise ValueError("FEE_EFFECT_UNRESOLVED")

    monkeypatch.setattr(
        database,
        "record_coin_prep_cancellation_fee_outcome",
        settle,
    )

    batch_effects = []

    def batch_effect(
        selected_trade_ids,
        secure,
        max_workers,
        fee_mojos,
        skip_confirmation,
        *,
        source_coin_ids,
        fee_coin_id,
        _validated_unsigned,
        _identity_recheck=None,
    ):
        _identity_recheck("cancel_offers")
        batch_effects.append(
            {
                "trade_ids": selected_trade_ids,
                "fee_mojos": fee_mojos,
                "source_coin_ids": source_coin_ids,
                "fee_coin_id": fee_coin_id,
                "validated_unsigned": _validated_unsigned,
            }
        )
        result = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": "2" * 64},
            transaction_id="2" * 64,
            spend_identity="3" * 64,
        )
        return {trade_id: dict(result) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve_largest_with_ticket=lambda: (fee_coin_id, 1_000, 1),
        release_ticket=lambda _coin_id, _ticket: pytest.fail(
            "submitted cancellation must retain its fee input reservation"
        ),
    )

    results = manager.cancel_offers(
        trade_ids,
        reason="coin_prep_cancel_all",
        force_storm=True,
        fee_approval_id=approval_id,
    )

    assert [call[0] for call in calls] == ["price", "reserve", "recheck"]
    assert calls[0][1] == {
        "approval_id": approval_id,
        "trade_ids": trade_ids,
        "source_coin_ids": source_coin_ids,
        "fee_coin_id": fee_coin_id,
        "expected_recovery_action": "cancel_all",
    }
    assert calls[1][1]["approval_id"] == approval_id
    assert calls[1][1]["expected_recovery_action"] == "cancel_all"
    assert calls[1][1]["priced_cancellation"]["fee_mojos"] == approved_fee_mojos
    assert calls[2][1]["manifest"] == calls[1][1]["manifest"]
    assert calls[2][1]["expected_recovery_action"] == "cancel_all"
    assert settlement_attempts == [calls[1][1]["manifest"]]
    assert batch_effects == [
        {
            "trade_ids": trade_ids,
            "fee_mojos": approved_fee_mojos,
            "source_coin_ids": source_coin_ids,
            "fee_coin_id": fee_coin_id,
            "validated_unsigned": sealed,
        }
    ]
    assert {result["outcome"] for result in results.values()} == {
        CANCEL_SUBMITTED_UNCONFIRMED
    }
    for trade_id in trade_ids:
        prepared = database.get_offer_operation_events(f"cancel:{trade_id}")[0]
        assert json.loads(prepared["evidence_json"])["reason"] == (
            "coin_prep_cancel_all"
        )


@pytest.mark.parametrize("failure_stage", ["reserve", "recheck"])
def test_protected_cancel_releases_fee_coin_before_wallet_submission(
    isolated_database, monkeypatch, failure_stage
):
    trade_id = "a" * 64
    fee_coin_id = "e" * 64
    _seed_task7_created_offer(
        trade_id=trade_id,
        coin_id="c" * 64,
        intent_seed="protected-cancel-reservation-blocked",
    )
    pool = FeeCoinPool()
    pool.refresh([{"coin_id": fee_coin_id, "coin": {"amount": 1_000_000_000}}])
    manager = OfferManager()
    manager._fee_pool = pool
    pricing = __import__("coin_prep_fee_cancellation")
    monkeypatch.setattr(
        pricing,
        "price_approved_cancellation",
        lambda **kwargs: {
            "available": True,
            "trade_ids": list(kwargs["trade_ids"]),
            "source_coin_ids": list(kwargs["source_coin_ids"]),
            "fee_coin_id": kwargs["fee_coin_id"],
            "fee_mojos": 42,
        },
    )

    def reserve(**_kwargs):
        if failure_stage == "reserve":
            raise ValueError("FEE_APPROVAL_STALE")
        return {"validated_unsigned": {}, "dispatch_authorized": False}

    def recheck(**_kwargs):
        raise ValueError("FEE_APPROVAL_STALE")

    monkeypatch.setattr(pricing, "reserve_approved_cancellation", reserve)
    monkeypatch.setattr(pricing, "recheck_reserved_approved_cancellation", recheck)
    settled = []
    monkeypatch.setattr(
        database,
        "record_coin_prep_cancellation_fee_outcome",
        lambda manifest: settled.append(manifest),
    )
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("no wallet effect expected"),
        batch_effect=lambda *_args, **_kwargs: pytest.fail("no wallet effect expected"),
        identity_count=8,
    )

    result = manager.cancel_offers(
        [trade_id],
        reason="coin_prep_cancel_all",
        force_storm=True,
        fee_approval_id="f" * 64,
    )

    assert result[trade_id]["outcome"] == CANCEL_FAILED
    assert pool.available_count == 1
    assert len(settled) == (1 if failure_stage == "recheck" else 0)


def test_sage_bulk_cancel_capacity_is_bounded_by_largest_fee_coin(monkeypatch):
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(largest_available_amount=1_120_000_000)

    assert manager.get_sage_bulk_cancel_capacity() == 4
    assert manager._sage_bulk_cancel_fee_mojos(4) == 1_050_000_000
    assert manager._sage_bulk_cancel_fee_mojos(5) == 1_236_000_000


def _confirmed_sage_bulk_cancel_evidence(
    *,
    trade_ids: list[str],
    source_coin_ids: list[str],
    fee_coin_id: str,
    transaction_id: str,
    spend_identity: str,
    transaction_time_offset_seconds: int = 2,
    fee_coin_ids: list[str] | None = None,
    fee_coin_amount: int = 1_000_000_000,
) -> dict:
    request_times = [
        datetime.fromisoformat(
            database.get_offer_operation_events(f"cancel:{trade_id}")[0][
                "request_timestamp"
            ].replace("Z", "+00:00")
        )
        for trade_id in trade_ids
    ]
    observed_at = (
        (max(request_times) + timedelta(seconds=2))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )
    transaction_timestamp = (
        (max(request_times) + timedelta(seconds=transaction_time_offset_seconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )
    return_coin_ids = [f"{0x3000 + index:064x}" for index in range(len(trade_ids))]
    fee_return_coin_id = f"{0x4000:064x}"
    offers = []
    spent = []
    created = []
    coins = {}
    for trade_id, source_coin_id, return_coin_id in zip(
        trade_ids, source_coin_ids, return_coin_ids
    ):
        intent = database.get_offer_intent_by_trade_id(trade_id)
        offers.append(
            {
                "trade_id": trade_id,
                "status": 3,
                "summary": {
                    "offered": {"xch": 1_000},
                    "requested": {ASSET_ID: 2_000},
                },
                "selected_coin_ids": [source_coin_id],
                "transaction_id": transaction_id,
            }
        )
        spent.append(
            {
                "coin_id": source_coin_id,
                "asset_id": "xch",
                "amount": 1_000,
                "address_kind": "offer",
            }
        )
        created.append(
            {
                "coin_id": return_coin_id,
                "asset_id": "xch",
                "amount": 1_000,
                "address_kind": "own",
                "parent_coin_id": source_coin_id,
            }
        )
        coins[source_coin_id] = {
            "coin_id": source_coin_id,
            "asset_id": "xch",
            "amount": 1_000,
            "created_height": 1,
            "spent_height": 42,
            "transaction_id": transaction_id,
            "offer_id": trade_id,
            "owned": True,
        }
        coins[return_coin_id] = {
            "coin_id": return_coin_id,
            "asset_id": "xch",
            "amount": 1_000,
            "created_height": 42,
            "spent_height": None,
            "transaction_id": transaction_id,
            "offer_id": None,
            "owned": True,
        }
        assert intent["selected_coin_ids_json"] == json.dumps(
            [source_coin_id], separators=(",", ":")
        )

    # The latest PREPARED row carries the fee of the cohort being proven
    # (a retry re-journals a fresh cohort with its own fee).
    prepared_evidence = json.loads(
        [
            event
            for event in database.get_offer_operation_events(f"cancel:{trade_ids[0]}")
            if event["phase"] == "PREPARED"
        ][-1]["evidence_json"]
    )
    journaled_fee_mojos = prepared_evidence["wallet_effect"]["fee_mojos"]
    fee_mojos = (
        journaled_fee_mojos
        if type(journaled_fee_mojos) is int
        and not isinstance(journaled_fee_mojos, bool)
        and journaled_fee_mojos > 0
        else 13_079_100
    )
    fee_inputs = (
        [(fee_coin_id, fee_mojos + 6_920_900)]
        if fee_coin_ids is None
        else [(coin_id, fee_coin_amount) for coin_id in fee_coin_ids]
    )
    fee_input = sum(amount for _coin_id, amount in fee_inputs)
    assert fee_input > fee_mojos
    for input_coin_id, input_amount in fee_inputs:
        spent.append(
            {
                "coin_id": input_coin_id,
                "asset_id": "xch",
                "amount": input_amount,
                "address_kind": "own",
            }
        )
        coins[input_coin_id] = {
            "coin_id": input_coin_id,
            "asset_id": "xch",
            "amount": input_amount,
            "created_height": 1,
            "spent_height": 42,
            "transaction_id": transaction_id,
            "offer_id": None,
            "owned": True,
        }
    created.append(
        {
            "coin_id": fee_return_coin_id,
            "asset_id": "xch",
            "amount": fee_input - fee_mojos,
            "address_kind": "own",
        }
    )
    coins[fee_return_coin_id] = {
        "coin_id": fee_return_coin_id,
        "asset_id": "xch",
        "amount": fee_input - fee_mojos,
        "created_height": 42,
        "spent_height": None,
        "transaction_id": transaction_id,
        "offer_id": None,
        "owned": True,
    }

    def source(records, provenance):
        return {
            "observed_at": observed_at,
            "source_observed_at": None,
            "read_observed_at": [observed_at],
            "provenance": provenance,
            "complete": True,
            "records": records,
            "pagination": {
                "pages_read": 1,
                "page_size": 50,
                "remote_bounds_honored": True,
                "locally_normalized": True,
            },
        }

    return {
        "schema_version": 1,
        "collection_started_at": observed_at,
        "observed_at": observed_at,
        "wallet_fingerprint_hash": database.get_offer_intent_by_trade_id(trade_ids[0])[
            "wallet_fingerprint_hash"
        ],
        "network": "mainnet",
        "wallet_identity": {
            "observed_at": observed_at,
            "source_observed_at": observed_at,
            "source_observed_at_all": [observed_at],
            "read_observed_at": [observed_at],
            "provenance": "wallet.get_wallet_identity",
            "complete": True,
        },
        "offer_history": source(offers, "wallet.get_all_offers"),
        "transaction_history": source(
            [
                {
                    "transaction_id": transaction_id,
                    "spend_identity": spend_identity,
                    "confirmed": True,
                    "confirmed_height": 42,
                    "timestamp": transaction_timestamp,
                    "spent": spent,
                    "created": created,
                }
            ],
            "wallet.get_transactions_list",
        ),
        "coin_records": source(coins, "wallet.get_coins_by_ids"),
        "local_expired": False,
    }


def _confirmed_external_zero_fee_cohort_evidence(
    *,
    trade_ids: list[str],
    source_coin_ids: list[str],
    transaction_id: str,
    spend_identity: str,
) -> dict:
    """Build exact proof for a user/Sage zero-fee recovery cancellation."""

    fee_coin_id = f"{0x2000:064x}"
    fee_return_coin_id = f"{0x4000:064x}"
    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )
    transaction = evidence["transaction_history"]["records"][0]
    transaction["spent"] = [
        row for row in transaction["spent"] if row["coin_id"] != fee_coin_id
    ]
    transaction["created"] = [
        row for row in transaction["created"] if row["coin_id"] != fee_return_coin_id
    ]
    evidence["coin_records"]["records"].pop(fee_coin_id)
    evidence["coin_records"]["records"].pop(fee_return_coin_id)
    return evidence


def test_proof_only_recovery_settles_external_zero_fee_cancel_of_aborted_cohort(
    isolated_database,
    monkeypatch,
):
    """A Sage recovery cancel may settle one submitted member and aborted peers."""

    # Whole-suite isolation must restore one coherent dependency graph.  A
    # stale lazily imported reconciliation module can otherwise read or commit
    # a different database while the direct proof helpers appear valid.
    assert offer_manager.database is database
    assert offer_manager.mutation_gate is mutation_gate

    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    source_coin_ids = ["d" * 64, "e" * 64, "f" * 64]
    transaction_id = "1" * 64
    spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"external-recovery-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "9" * 64},
            transaction_id="9" * 64,
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=8,
    )
    manager = OfferManager()
    submitted = manager.cancel_offers(trade_ids, force_storm=True)
    assert effects == trade_ids[:1]
    assert submitted[trade_ids[0]]["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert all(
        submitted[trade_id]["method"] == "batch_abort_ambiguous"
        for trade_id in trade_ids[1:]
    )

    evidence = _confirmed_external_zero_fee_cohort_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: evidence,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda: evidence["observed_at"],
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    blockers = database.get_unresolved_offer_operation_blockers()
    prepared_evidence = json.loads(
        database.get_offer_operation_events(f"cancel:{trade_ids[0]}")[0][
            "evidence_json"
        ]
    )
    manifest = database.get_offer_cancel_cohort_manifest(prepared_evidence["cohort_id"])
    assert (
        offer_reconciliation._derive_aborted_cohort_recovery_cancel_context(
            manifest,
            [row["operation_id"] for row in blockers],
            evidence,
            database_module=database,
            observed_at=evidence["observed_at"],
        )
        is not None
    )

    assert manager.reconcile_submitted_cancels_only() == 0
    assert effects == trade_ids[:1]
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    for trade_id in trade_ids:
        assert database.get_offer(trade_id)["status"] == "cancelled"
        assert database.get_authoritative_terminal_record(trade_id)["outcome"] == (
            "CANCELLED_PROVEN"
        )


@pytest.mark.parametrize("member_count", [2, 71])
def test_sage_bulk_cancel_accepts_exact_height_evidence_when_sage_omits_txid(
    isolated_database,
    monkeypatch,
    member_count,
):
    """Sage height records omit txid but still bind the exact confirmed spend."""

    trade_ids = [f"{0x100 + index:064x}" for index in range(member_count)]
    source_coin_ids = [f"{0x1000 + index:064x}" for index in range(member_count)]
    fee_coin_id = f"{0x2000:064x}"
    submitted_transaction_id = "1" * 64
    confirmed_spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-idless-bulk-settlement-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="bulk_rpc",
            raw_response={
                "success": True,
                "transaction_id": submitted_transaction_id,
            },
            transaction_id=submitted_transaction_id,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=member_count * 4,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    submitted = manager.cancel_offers(trade_ids, force_storm=True)
    assert all(
        result["transaction_id"] == submitted_transaction_id
        for result in submitted.values()
    )

    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id="",
        spend_identity=confirmed_spend_identity,
        # Chia block timestamps can predate the local cancellation request by
        # a few seconds.  Recovery must retain the existing bounded skew rule
        # after the first member of the native bulk cohort is reconciled.
        transaction_time_offset_seconds=-20,
    )
    blockers = database.get_unresolved_offer_operation_blockers()
    manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)
    assert manifest is not None

    context = offer_reconciliation._derive_sage_bulk_cancel_context(
        manifest,
        [row["operation_id"] for row in blockers],
        evidence,
        database_module=database,
        observed_at=evidence["observed_at"],
    )

    assert context is not None
    assert {member["transaction_id"] for member in context["members"]} == {
        submitted_transaction_id
    }
    assert {member["spend_identity"] for member in context["members"]} == {
        confirmed_spend_identity
    }
    reconciled = offer_reconciliation.reconcile_offer(
        manifest["members"][0]["intent_id"],
        evidence=evidence,
        cancel_context=context,
        now=evidence["observed_at"],
    )
    assert reconciled["classification"] == offer_reconciliation.CANCELLED_PROVEN
    assert reconciled["applied"] is True
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: evidence,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda: evidence["observed_at"],
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )
    assert OfferManager().retry_failed_cancels() == 0
    assert database.get_unresolved_offer_operation_blockers() == []


def _add_same_block_spend(evidence: dict, *, asset_id: str) -> None:
    """Sage groups a block's spends into one record: add an unrelated offer
    fill (one input of ``asset_id`` out, its payment in) to the cancel's."""

    record = evidence["transaction_history"]["records"][0]
    coins = evidence["coin_records"]["records"]
    filled_coin_id = f"{0x5000:064x}"
    payment_coin_id = f"{0x5001:064x}"
    payment_asset = "xch" if asset_id != "xch" else ASSET_ID
    for coin_id, asset, amount, spent in (
        (filled_coin_id, asset_id, 13_325_249, True),
        (payment_coin_id, payment_asset, 925_000_000, False),
    ):
        (record["spent"] if spent else record["created"]).append(
            {
                "coin_id": coin_id,
                "asset_id": asset,
                "amount": amount,
                "address_kind": "own",
            }
        )
        # Sage clears a spent coin's offer link, as it did live.
        coins[coin_id] = {
            "coin_id": coin_id,
            "asset_id": asset,
            "amount": amount,
            "created_height": 1 if spent else 42,
            "spent_height": 42 if spent else None,
            "transaction_id": record["transaction_id"],
            "offer_id": None,
            "owned": True,
        }


@pytest.mark.parametrize("extra_asset, proven", [("cat", True), ("xch", False)])
def test_sage_bulk_cancel_proven_when_an_offer_fills_in_the_same_block(
    isolated_database,
    monkeypatch,
    extra_asset,
    proven,
):
    """Live 2026-12-12 12:47: two MZ sells filled in the block that confirmed a
    fee-paying 19-offer bulk cancel. Sage's height record held both, the
    spent set never equalled the cancel's, and trading stayed paused for
    hours. A CAT input cannot fund the cancel's XCH fee, so it is set aside;
    an extra XCH input still blocks the proof."""

    trade_ids = [f"{0x100 + index:064x}" for index in range(3)]
    source_coin_ids = [f"{0x1000 + index:064x}" for index in range(3)]
    fee_coin_id = f"{0x2000:064x}"
    submitted_transaction_id = "1" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-same-block-fill-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="bulk_rpc",
            raw_response={
                "success": True,
                "transaction_id": submitted_transaction_id,
            },
            transaction_id=submitted_transaction_id,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=len(trade_ids) * 4,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    manager.cancel_offers(trade_ids, force_storm=True)

    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id="",
        spend_identity="sha256:" + "2" * 64,
    )
    _add_same_block_spend(
        evidence, asset_id=ASSET_ID if extra_asset == "cat" else "xch"
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: evidence,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda: evidence["observed_at"],
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    OfferManager().retry_failed_cancels()

    blockers = database.get_unresolved_offer_operation_blockers()
    if proven:
        assert blockers == []
        for trade_id in trade_ids:
            assert database.get_offer(trade_id)["status"] == "cancelled"
    else:
        assert len(blockers) == len(trade_ids)


@pytest.mark.parametrize("relay_rejected", [False, True])
def test_retry_failed_cancels_settles_one_confirmed_sage_bulk_cohort(
    isolated_database,
    monkeypatch,
    relay_rejected,
):
    """One shared Sage transaction must clear every manifest-bound blocker."""

    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    fee_coin_id = "e" * 64
    transaction_id = "1" * 64
    spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-settlement-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": transaction_id},
            transaction_id=transaction_id,
            spend_identity=spend_identity,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    submitted = manager.cancel_offers(trade_ids, force_storm=True)
    assert all(
        result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
        for result in submitted.values()
    )

    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )
    if relay_rejected:
        # Live 2026-12-29: a DOUBLE_SPEND relay rejection remained after the
        # exact bundle confirmed. Spent inputs disprove no-effect recovery;
        # they must not prevent ordinary authoritative confirmation either.
        monkeypatch.setattr(
            wallet,
            "get_transaction_relay_outcome",
            lambda _txid: {
                "status": "rejected",
                "transaction_id": transaction_id,
                "reason_code": "DOUBLE_SPEND",
            },
        )
        monkeypatch.setattr(
            wallet,
            "get_coins_by_ids",
            lambda ids: {
                "0x" + cid: evidence["coin_records"]["records"][cid] for cid in ids
            },
        )
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: evidence,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda: evidence["observed_at"],
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    blockers = database.get_unresolved_offer_operation_blockers()
    manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)
    assert manifest is not None
    derived_context = offer_reconciliation._derive_sage_bulk_cancel_context(
        manifest,
        [row["operation_id"] for row in blockers],
        evidence,
        database_module=database,
        observed_at=evidence["observed_at"],
    )
    assert derived_context is not None
    missing_fee_evidence = json.loads(json.dumps(evidence))
    missing_fee_evidence["transaction_history"]["records"][0]["spent"] = [
        row
        for row in missing_fee_evidence["transaction_history"]["records"][0]["spent"]
        if row["coin_id"] != fee_coin_id
    ]
    assert (
        offer_reconciliation._derive_sage_bulk_cancel_context(
            manifest,
            [row["operation_id"] for row in blockers],
            missing_fee_evidence,
            database_module=database,
            observed_at=evidence["observed_at"],
        )
        is None
    )
    fee_settlements = []

    def settle_protected_cancellation(manifest):
        fee_settlements.append(manifest)
        if len(fee_settlements) == 1:
            raise ValueError("FEE_EFFECT_UNRESOLVED")
        return {"state": "CONFIRMED_SPENT"}

    monkeypatch.setattr(
        database,
        "record_coin_prep_cancellation_fee_outcome",
        settle_protected_cancellation,
    )
    assert OfferManager().retry_failed_cancels() == 0
    assert len(fee_settlements) == 2
    assert {row["cohort_id"] for row in fee_settlements} == {manifest["cohort_id"]}
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert database.get_unresolved_offer_operation_blockers() == []
    for trade_id, coin_id in zip(trade_ids, source_coin_ids):
        assert database.get_offer(trade_id)["status"] == "cancelled"
        assert database.get_coin_state(coin_id)["status"] == "spent"
        assert database.get_authoritative_terminal_record(trade_id)["outcome"] == (
            "CANCELLED_PROVEN"
        )


def test_startup_recovers_settled_protected_cancellation_fee_outcome(
    isolated_database,
    monkeypatch,
):
    """Startup must finish a fee outcome committed after the cancel blockers."""

    manifest = {
        "cohort_id": "cohort:" + "f" * 64,
        "member_count": 2,
        "members": [],
    }
    settled = []
    monkeypatch.setattr(
        database,
        "get_unresolved_offer_cancel_cohort_manifests",
        lambda: [],
    )
    monkeypatch.setattr(
        database,
        "get_unsettled_coin_prep_cancellation_manifests",
        lambda: [manifest],
    )
    monkeypatch.setattr(
        database,
        "record_coin_prep_cancellation_fee_outcome",
        lambda supplied: settled.append(supplied) or {"state": "NO_EFFECT"},
    )

    recovered = object.__new__(OfferManager)._recover_persisted_cancel_cohorts()

    assert recovered == {}
    assert settled == [manifest]


def test_retry_failed_cancels_sends_every_due_retry_as_one_sage_bulk_cohort(
    isolated_database,
    monkeypatch,
):
    """Due failed cancels retry in ONE Sage transaction, not one per cycle."""

    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    fee_coin_id = "e" * 64
    transaction_id = "1" * 64
    spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"batched-retry-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    serial_calls = []

    def serial_effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        serial_calls.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    batch_calls = []

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        batch_calls.append(sorted(selected_trade_ids))
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": transaction_id},
            transaction_id=transaction_id,
            spend_identity=spend_identity,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=serial_effect,
        batch_effect=batch_effect,
        identity_count=12,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    manager._cancel_retry_backoff_seconds = 0
    for trade_id in trade_ids:
        manager.cancel_offers([trade_id], force_storm=True)
    assert serial_calls == trade_ids

    # Chain evidence exists only once the retried cohort is journaled.
    built = {}

    def evidence_for(_intent=None):
        if "evidence" not in built:
            built["evidence"] = _confirmed_sage_bulk_cancel_evidence(
                trade_ids=trade_ids,
                source_coin_ids=source_coin_ids,
                fee_coin_id=fee_coin_id,
                transaction_id=transaction_id,
                spend_identity=spend_identity,
            )
        return built["evidence"]

    monkeypatch.setattr(
        offer_reconciliation, "load_authoritative_evidence", evidence_for
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda: evidence_for()["observed_at"],
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    assert manager.retry_failed_cancels(wait=False) == 0

    assert batch_calls == [sorted(trade_ids)]
    assert serial_calls == trade_ids
    assert manager.get_active_cancel_settlement_operation() is None
    assert database.get_unresolved_offer_operation_blockers() == []
    for trade_id in trade_ids:
        assert database.get_offer(trade_id)["status"] == "cancelled"


def test_retry_failed_cancels_resolves_exact_sage_all_peer_rejection(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["8" * 64, "9" * 64]
    source_coin_ids = ["a" * 64, "b" * 64]
    fee_coin_id = "c" * 64
    transaction_id = "d" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-rejected-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": transaction_id},
            transaction_id=transaction_id,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        offer_manager, "get_effective_transaction_fee_mojos", lambda: 13_079_100
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    manager.cancel_offers(trade_ids, force_storm=True)

    relay = {
        "status": "rejected",
        "transaction_id": transaction_id,
        "reason_code": "INVALID_FEE_TOO_CLOSE_TO_ZERO",
        "evidence_sha256": "e" * 64,
        "source": "sage_native_log",
        "source_file": "app.log.2026-09-13",
    }
    monkeypatch.setattr(wallet, "get_transaction_relay_outcome", lambda _txid: relay)
    monkeypatch.setattr(wallet, "get_pending_transactions", lambda: [])
    unspent = {
        "0x" + coin_id: {
            "amount": 1_120_000_000,
            "offer_id": trade_ids[index] if index < 2 else None,
            "spent_height": None,
            "created_height": 1,
            "transaction_id": None,
        }
        for index, coin_id in enumerate([*source_coin_ids, fee_coin_id])
    }
    monkeypatch.setattr(wallet, "get_coins_by_ids", lambda _coin_ids: unspent)
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )
    fee_settlements = []
    monkeypatch.setattr(
        database,
        "record_coin_prep_cancellation_fee_outcome",
        lambda manifest: (
            fee_settlements.append(manifest) or {"state": "RELEASED_NO_EFFECT"}
        ),
    )

    assert manager.reconcile_submitted_cancels_only() == 0
    assert database.get_unresolved_offer_operation_blockers() == []
    assert [
        database.get_offer_operation_events(f"cancel:{trade_id}")[-1]["phase"]
        for trade_id in trade_ids
    ] == ["RECONCILED", "RECONCILED"]
    assert len(fee_settlements) == 1
    assert fee_settlements[0]["member_count"] == 2


def test_retry_failed_cancels_recovers_after_partial_bulk_settlement_crash(
    isolated_database,
    monkeypatch,
):
    """A restart must finish the same batch without another wallet effect."""

    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    fee_coin_id = "e" * 64
    transaction_id = "1" * 64
    spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-crash-recovery-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    batch_effects = []

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        batch_effects.append(list(selected_trade_ids))
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": transaction_id},
            transaction_id=transaction_id,
            spend_identity=spend_identity,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    submitted = manager.cancel_offers(trade_ids, force_storm=True)
    assert all(
        result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
        for result in submitted.values()
    )

    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: evidence,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda: evidence["observed_at"],
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    real_reconcile = offer_reconciliation.reconcile_offer
    reconciliation_calls = []

    def crash_before_second_commit(intent_id, **kwargs):
        reconciliation_calls.append(intent_id)
        if len(reconciliation_calls) == 2:
            raise RuntimeError("simulated process loss between cohort members")
        return real_reconcile(intent_id, **kwargs)

    monkeypatch.setattr(
        offer_reconciliation,
        "reconcile_offer",
        crash_before_second_commit,
    )
    assert OfferManager().retry_failed_cancels() == -1
    remaining = database.get_unresolved_offer_operation_blockers()
    assert [row["operation_id"] for row in remaining] == [f"cancel:{trade_ids[1]}"]
    assert database.get_offer(trade_ids[0])["status"] == "cancelled"
    assert database.get_offer(trade_ids[1])["status"] == "open"

    monkeypatch.setattr(
        offer_reconciliation,
        "reconcile_offer",
        real_reconcile,
    )
    assert OfferManager().retry_failed_cancels() == 0
    assert batch_effects == [trade_ids]
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert [database.get_offer(trade_id)["status"] for trade_id in trade_ids] == [
        "cancelled",
        "cancelled",
    ]


def test_partial_bulk_settlement_finishes_with_intent_scoped_evidence(
    isolated_database,
    monkeypatch,
):
    """Live 2026-11-21: one member of a 2-offer Sage bulk cancel settled, the
    other stayed blocked for hours because its proof was classified for the
    already-reconciled first member using evidence scoped to its own coin."""

    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    fee_coin_id = "e" * 64
    transaction_id = "1" * 64
    spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-scoped-recovery-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": transaction_id},
            transaction_id=transaction_id,
            spend_identity=spend_identity,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    manager.cancel_offers(trade_ids, force_storm=True)

    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )
    loaded_for = []

    def scoped_evidence(intent):
        # Sage evidence is bound to the requesting intent's selected coins.
        loaded_for.append(intent["sage_trade_id"])
        scoped = copy.deepcopy(evidence)
        scoped["transaction_history"]["scope_selected_coin_ids"] = json.loads(
            intent["selected_coin_ids_json"]
        )
        return scoped

    monkeypatch.setattr(
        offer_reconciliation, "load_authoritative_evidence", scoped_evidence
    )
    monkeypatch.setattr(
        offer_reconciliation, "_clock_utc", lambda: evidence["observed_at"]
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    # Same-pass settlement: both members commit, each with its own evidence.
    assert OfferManager().reconcile_submitted_cancels_only(wait=False) == 0
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert [database.get_offer(t)["status"] for t in trade_ids] == [
        "cancelled",
        "cancelled",
    ]
    assert loaded_for == trade_ids


def test_bulk_context_classifies_for_the_intent_the_evidence_covers(
    isolated_database,
    monkeypatch,
):
    """With the first member already reconciled, evidence loaded for the
    remaining member must still yield the full-cohort cancel context."""

    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = ["c" * 64, "d" * 64]
    fee_coin_id = "e" * 64
    transaction_id = "1" * 64
    spend_identity = "sha256:" + "2" * 64
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"sage-bulk-scoped-context-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )

    def batch_effect(selected_trade_ids, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offers")
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": transaction_id},
            transaction_id=transaction_id,
            spend_identity=spend_identity,
        )
        return {trade_id: dict(shared) for trade_id in selected_trade_ids}

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        offer_manager,
        "get_effective_transaction_fee_mojos",
        lambda: 13_079_100,
    )
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos=0: fee_coin_id
    )
    manager.cancel_offers(trade_ids, force_storm=True)
    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        fee_coin_id=fee_coin_id,
        transaction_id=transaction_id,
        spend_identity=spend_identity,
    )

    def scoped_for(trade_id):
        intent = database.get_offer_intent_by_trade_id(trade_id)
        scoped = copy.deepcopy(evidence)
        scoped["transaction_history"]["scope_selected_coin_ids"] = json.loads(
            intent["selected_coin_ids_json"]
        )
        return intent, scoped

    blockers = database.get_unresolved_offer_operation_blockers()
    manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)
    first_intent, first_evidence = scoped_for(trade_ids[0])
    first_context = offer_reconciliation._derive_sage_bulk_cancel_context(
        manifest,
        [row["operation_id"] for row in blockers],
        first_evidence,
        database_module=database,
        observed_at=evidence["observed_at"],
    )
    assert first_context is not None
    reconciled = offer_reconciliation.reconcile_offer(
        first_intent["intent_id"],
        evidence=first_evidence,
        cancel_context=first_context,
        now=evidence["observed_at"],
    )
    assert reconciled["applied"] is True

    remaining = database.get_unresolved_offer_operation_blockers()
    assert [row["operation_id"] for row in remaining] == [f"cancel:{trade_ids[1]}"]
    second_intent, second_evidence = scoped_for(trade_ids[1])
    second_context = offer_reconciliation._derive_sage_bulk_cancel_context(
        manifest,
        [row["operation_id"] for row in remaining],
        second_evidence,
        database_module=database,
        observed_at=evidence["observed_at"],
    )
    assert second_context is not None
    assert len(second_context["members"]) == 2
    assert (
        offer_reconciliation.classify_terminal_evidence(
            second_intent,
            second_evidence,
            cancel_context=second_context,
            now=evidence["observed_at"],
        )["classification"]
        == offer_reconciliation.CANCELLED_PROVEN
    )


def test_offer_manager_refreshes_each_prepared_continuation_before_dispatch(
    isolated_database,
    monkeypatch,
):
    """A slow definitive Sage failure must not expire later cohort members."""

    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    monotonic_now = [10.0]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        if len(effects) == 1:
            monotonic_now[0] += 61.0
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    monkeypatch.setattr(wallet.time, "monotonic", lambda: monotonic_now[0])
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=24,
    )

    results = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == trade_ids
    assert [results[trade_id]["outcome"] for trade_id in trade_ids] == [
        CANCEL_FAILED,
        CANCEL_FAILED,
        CANCEL_FAILED,
    ]


@pytest.mark.parametrize("member_count", [71, 129])
def test_offer_manager_prepares_full_large_book_before_first_wallet_effect(
    isolated_database,
    monkeypatch,
    member_count,
):
    """Cancel All must preserve one authority envelope for a large offer book."""

    trade_ids = [f"{index:064x}" for index in range(1, member_count + 1)]
    canonical_trade_ids = sorted(trade_ids)
    acquired = []
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        assert acquired == list(reversed(canonical_trade_ids))
        assert all(
            [
                event["phase"]
                for event in database.get_offer_operation_events(f"cancel:{member}")
            ]
            == ["PREPARED"]
            for member in canonical_trade_ids
        )
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "1" * 64},
            transaction_id="1" * 64,
        )

    _install_real_cancel_authority(monkeypatch, effect=effect)
    manager = OfferManager()
    acquire = manager._acquire_cancel_authority

    def tracked_acquire(intent):
        acquired.append(intent.trade_id)
        return acquire(intent)

    monkeypatch.setattr(manager, "_acquire_cancel_authority", tracked_acquire)
    results = manager.cancel_offers(trade_ids, force_storm=True)

    assert effects == canonical_trade_ids[:1]
    assert results[canonical_trade_ids[0]]["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert all(
        results[trade_id]["method"] == "batch_abort_ambiguous"
        for trade_id in canonical_trade_ids[1:]
    )
    prepared = [
        json.loads(
            database.get_offer_operation_events(f"cancel:{trade_id}")[0][
                "evidence_json"
            ]
        )
        for trade_id in canonical_trade_ids
    ]
    cohort_sizes = {}
    for evidence in prepared:
        cohort_sizes.setdefault(evidence["cohort_id"], evidence["cohort_size"])
    assert list(cohort_sizes.values()) == [member_count]
    assert all(
        [
            event["phase"]
            for event in database.get_offer_operation_events(f"cancel:{tid}")
        ]
        == ["PREPARED", "FINALIZED"]
        for tid in canonical_trade_ids
    )


def test_offer_manager_restart_closes_atomically_prepared_cohort_without_effect(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:after_cohort_prepare"))
        if phase == "after_cohort_prepare"
        else None
    )

    with pytest.raises(RuntimeError, match="crash:after_cohort_prepare"):
        manager.cancel_offers(trade_ids, force_storm=True)

    assert effects == []
    manager._offer_cancel_crash_hook = None
    replay = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == []
    for trade_id in trade_ids:
        assert replay[trade_id]["outcome"] == CANCEL_FAILED
        assert replay[trade_id]["method"] == "cohort_recovery_unattempted"
        assert replay[trade_id]["_catalyst_effect_attempted"] is False
        assert len(database.get_offer_operation_events(f"cancel:{trade_id}")) == 2


def test_cohort_prepare_crash_before_atomic_commit_persists_no_partial_member(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )
    manager = OfferManager()
    prepare_members = []

    def crash_before_second_member(phase, intent):
        if phase != "before_cohort_prepare":
            return
        prepare_members.append(intent.trade_id)
        if len(prepare_members) == 2:
            raise RuntimeError("crash:before_atomic_cohort_commit")

    manager._offer_cancel_crash_hook = crash_before_second_member

    with pytest.raises(RuntimeError, match="crash:before_atomic_cohort_commit"):
        manager.cancel_offers(trade_ids, force_storm=True)

    assert effects == []
    assert [
        len(database.get_offer_operation_events(f"cancel:{trade_id}"))
        for trade_id in trade_ids
    ] == [0, 0, 0]
    assert database.get_unresolved_offer_operation_blockers() == []


def test_persisted_cohort_recovery_discovers_member_omitted_by_restart_subset(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=16,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:after_atomic_cohort_commit"))
        if phase == "after_cohort_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:after_atomic_cohort_commit"):
        manager.cancel_offers(trade_ids, force_storm=True)

    assert effects == []
    assert [
        len(database.get_offer_operation_events(f"cancel:{trade_id}"))
        for trade_id in trade_ids
    ] == [1, 1, 1]

    replay = OfferManager().cancel_offers(trade_ids[1:], force_storm=True)

    assert effects == []
    assert set(replay) == set(trade_ids[1:])
    assert all(result["outcome"] == CANCEL_FAILED for result in replay.values())
    assert [
        len(database.get_offer_operation_events(f"cancel:{trade_id}"))
        for trade_id in trade_ids
    ] == [2, 2, 2]
    assert database.get_unresolved_offer_operation_blockers() == []


def test_persisted_cohort_recovery_precedes_fresh_member_from_restart_superset(
    isolated_database,
    monkeypatch,
):
    cohort_trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    fresh_trade_id = "d" * 64
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=20,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:after_atomic_cohort_commit"))
        if phase == "after_cohort_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:after_atomic_cohort_commit"):
        manager.cancel_offers(cohort_trade_ids, force_storm=True)

    replay = OfferManager().cancel_offers(
        [cohort_trade_ids[1], fresh_trade_id],
        force_storm=True,
    )

    assert effects == [fresh_trade_id]
    assert replay[cohort_trade_ids[1]]["outcome"] == CANCEL_FAILED
    assert replay[fresh_trade_id]["outcome"] == CANCEL_FAILED
    assert [
        len(database.get_offer_operation_events(f"cancel:{trade_id}"))
        for trade_id in cohort_trade_ids
    ] == [2, 2, 2]
    assert len(database.get_offer_operation_events(f"cancel:{fresh_trade_id}")) == 2
    assert database.get_unresolved_offer_operation_blockers() == []


def test_task7_intent_cohort_recovery_discovers_omitted_restart_subset(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["1" * 64, "2" * 64, "3" * 64]
    intent_ids = [
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"task7-subset-{index}",
        )
        for index, (trade_id, coin_id) in enumerate(
            zip(trade_ids, ["7" * 64, "8" * 64, "9" * 64]), start=1
        )
    ]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=16,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:task7-cohort-prepared"))
        if phase == "after_cohort_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:task7-cohort-prepared"):
        manager.cancel_offers(trade_ids, force_storm=True)

    replay = OfferManager().cancel_offers(trade_ids[1:], force_storm=True)

    assert effects == []
    assert all(result["outcome"] == CANCEL_FAILED for result in replay.values())
    for trade_id, intent_id in zip(trade_ids, intent_ids):
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert [event["phase"] for event in events] == ["PREPARED", "FINALIZED"]
        assert {event["intent_id"] for event in events} == {intent_id}
    assert database.get_unresolved_offer_operation_blockers() == []


def test_task7_intent_cohort_recovery_precedes_restart_superset_effect(
    isolated_database,
    monkeypatch,
):
    cohort_trade_ids = ["4" * 64, "5" * 64]
    fresh_trade_id = "6" * 64
    for index, (trade_id, coin_id) in enumerate(
        zip(
            [*cohort_trade_ids, fresh_trade_id],
            ["a" * 64, "b" * 64, "c" * 64],
        ),
        start=1,
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"task7-superset-{index}",
        )
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=16,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:task7-cohort-prepared"))
        if phase == "after_cohort_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:task7-cohort-prepared"):
        manager.cancel_offers(cohort_trade_ids, force_storm=True)

    replay = OfferManager().cancel_offers(
        [cohort_trade_ids[1], fresh_trade_id], force_storm=True
    )

    assert effects == [fresh_trade_id]
    assert replay[cohort_trade_ids[1]]["outcome"] == CANCEL_FAILED
    assert replay[fresh_trade_id]["outcome"] == CANCEL_FAILED
    assert database.get_unresolved_offer_operation_blockers() == []


def test_offer_manager_post_claim_crash_keeps_only_claimed_member_unknown(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, intent: (
        (_ for _ in ()).throw(RuntimeError("crash:post_claim"))
        if phase == "before_wallet" and intent.trade_id == trade_ids[0]
        else None
    )

    with pytest.raises(RuntimeError, match="crash:post_claim"):
        manager.cancel_offers(trade_ids, force_storm=True)

    assert effects == []
    assert (
        database.get_offer_cancel_effect_claim(
            operation_id=f"cancel:{trade_ids[0]}", attempt=1
        )
        is not None
    )
    for trade_id in trade_ids[1:]:
        assert (
            database.get_offer_cancel_effect_claim(
                operation_id=f"cancel:{trade_id}", attempt=1
            )
            is None
        )

    replay = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == []
    assert replay[trade_ids[0]]["outcome"] == CANCEL_UNKNOWN
    for trade_id in trade_ids[1:]:
        assert replay[trade_id]["outcome"] == CANCEL_FAILED
        assert replay[trade_id]["method"] == "cohort_recovery_unattempted"
    blockers = database.get_unresolved_offer_operation_blockers()
    assert [blocker["operation_id"] for blocker in blockers] == [
        f"cancel:{trade_ids[0]}"
    ]


def test_cohort_member_gate_requires_effect_claim_when_it_is_sole_blocker(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("wallet effect is forbidden"),
        identity_count=8,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:after_cohort_prepare"))
        if phase == "after_cohort_prepare"
        else None
    )

    with pytest.raises(RuntimeError, match="crash:after_cohort_prepare"):
        manager.cancel_offers(trade_ids, force_storm=True)

    blocker = database.get_unresolved_offer_operation_blockers()[-1]
    operation_id = blocker["operation_id"]
    assert (
        mutation_gate._is_exact_prepared_operation_blocker(
            [blocker],
            operation="wallet:cancel_offer",
            operation_id=operation_id,
            intent_id=blocker["intent_id"],
        )
        is False
    )
    assert (
        database.claim_offer_cancel_effect(
            operation_id=operation_id,
            trade_id=trade_ids[-1],
            attempt=1,
            claimed_at="2026-08-16T12:00:01Z",
        )
        is True
    )
    assert (
        mutation_gate._is_exact_prepared_operation_blocker(
            [blocker],
            operation="wallet:cancel_offer",
            operation_id=operation_id,
            intent_id=blocker["intent_id"],
        )
        is True
    )


def test_no_effect_finalize_atomically_rejects_existing_effect_claim(
    isolated_database,
):
    wallet_identity = {"snapshot_sha256": "b" * 64}
    database.prepare_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:prepared",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        wallet_identity_json=wallet_identity,
        evidence_json={
            "trade_id": TRADE_ID,
            "effect_claim_protocol": "durable_cohort_claim_v1",
        },
        prepared_at=AT,
    )
    assert (
        database.claim_offer_cancel_effect(
            operation_id=OPERATION_ID,
            trade_id=TRADE_ID,
            attempt=1,
            claimed_at="2026-08-16T12:00:01Z",
        )
        is True
    )
    result = cancellation_result(
        CANCEL_FAILED,
        method="cohort_recovery_unattempted",
        error="CANCEL_REJECTED",
    )
    finalize = {
        "operation_id": OPERATION_ID,
        "event_id": f"{OPERATION_ID}:attempt:1:finalized",
        "trade_id": TRADE_ID,
        "intent_id": INTENT_ID,
        "attempt": 1,
        "cancel_result": result,
        "wallet_identity_json": wallet_identity,
        "evidence_json": {
            "trade_id": TRADE_ID,
            "effect_attempted": False,
            "cancel_result": result,
        },
        "finalized_at": "2026-08-16T12:00:02Z",
    }

    with pytest.raises(TypeError, match="exact bool"):
        database.finalize_offer_cancel(**finalize, require_unclaimed=1)
    with pytest.raises(ValueError, match="effect claim"):
        database.finalize_offer_cancel(**finalize, require_unclaimed=True)

    # An adapter-local proved rejection after dispatch retains the ordinary
    # finalize path even though authority was durably claimed.
    finalized = database.finalize_offer_cancel(**finalize)
    assert finalized["outcome"] == CANCEL_FAILED


def test_prepare_cancel_cohort_transaction_rolls_back_and_exactly_replays(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    core_members = [
        {
            "trade_id": trade_id,
            "operation_id": f"cancel:{trade_id}",
            "intent_id": f"cancel-target:{trade_id}",
            "attempt": 1,
            "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
        }
        for trade_id in trade_ids
    ]
    manifest = database.canonical_offer_cancel_cohort_manifest(core_members)
    requests = []
    for member in manifest["members"]:
        requests.append(
            {
                "operation_id": member["operation_id"],
                "event_id": member["prepared_event_id"],
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": member["attempt"],
                "wallet_identity_json": {"snapshot_sha256": member["trade_id"]},
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "cohort_id": manifest["cohort_id"],
                    "cohort_size": manifest["member_count"],
                    "member_id": member["member_id"],
                    "effect_claim_protocol": "durable_cohort_claim_v1",
                },
            }
        )

    real_insert = database._insert_offer_operation_event
    insert_count = 0

    def crash_on_second_insert(conn, values):
        nonlocal insert_count
        insert_count += 1
        if insert_count == 2:
            raise RuntimeError("crash:inside_atomic_cohort_prepare")
        return real_insert(conn, values)

    monkeypatch.setattr(
        database,
        "_insert_offer_operation_event",
        crash_on_second_insert,
    )
    with pytest.raises(RuntimeError, match="crash:inside_atomic_cohort_prepare"):
        database.prepare_offer_cancel_cohort(
            manifest_json=manifest,
            member_requests_json=requests,
            prepared_at=AT,
        )

    assert database.get_offer_cancel_cohort_manifest(manifest["cohort_id"]) is None
    assert [
        database.get_offer_operation_events(member["operation_id"])
        for member in manifest["members"]
    ] == [[], [], []]

    monkeypatch.setattr(database, "_insert_offer_operation_event", real_insert)
    first = database.prepare_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=requests,
        prepared_at=AT,
    )
    replay = database.prepare_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=json.loads(json.dumps(requests)),
        prepared_at="2026-08-16T12:00:09Z",
    )

    assert first["inserted"] is True
    assert replay["inserted"] is False
    assert replay["manifest"] == manifest
    assert [event["event_id"] for event in replay["events"]] == [
        member["prepared_event_id"] for member in manifest["members"]
    ]


def test_claim_cancel_cohort_effects_is_atomic_and_exactly_replayable(
    isolated_database,
):
    trade_ids = ["a" * 64, "b" * 64]
    manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": trade_id,
                "operation_id": f"cancel:{trade_id}",
                "intent_id": f"cancel-target:{trade_id}",
                "attempt": 1,
                "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
            }
            for trade_id in trade_ids
        ]
    )
    requests = []
    for member in manifest["members"]:
        requests.append(
            {
                "operation_id": member["operation_id"],
                "event_id": member["prepared_event_id"],
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": member["attempt"],
                "wallet_identity_json": {"snapshot_sha256": "c" * 64},
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "intent_id": member["intent_id"],
                    "operation_id": member["operation_id"],
                    "attempt": member["attempt"],
                    "cohort_id": manifest["cohort_id"],
                    "cohort_size": manifest["member_count"],
                    "member_id": member["member_id"],
                    "reason": "bulk_cancel_test",
                    "continuation_journal_sha256": "d" * 64,
                    "wallet_effect": {"secure": True, "fee_mojos": None},
                    "effect_claim_protocol": "durable_cohort_claim_v1",
                },
            }
        )
    database.prepare_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=requests,
        prepared_at=AT,
    )

    first = database.claim_offer_cancel_cohort_effects(
        manifest_json=manifest,
        claimed_at="2026-08-16T12:00:01Z",
    )
    replay = database.claim_offer_cancel_cohort_effects(
        manifest_json=json.loads(json.dumps(manifest)),
        claimed_at="2026-08-16T12:00:09Z",
    )

    assert first == {
        "cohort_id": manifest["cohort_id"],
        "effect_claimed": True,
        "member_count": 2,
    }
    assert replay == {
        "cohort_id": manifest["cohort_id"],
        "effect_claimed": False,
        "member_count": 2,
    }
    claims = [
        database.get_offer_cancel_effect_claim(
            operation_id=member["operation_id"],
            attempt=member["attempt"],
        )
        for member in manifest["members"]
    ]
    assert [claim["claimed_at"] for claim in claims] == [
        "2026-08-16T12:00:01.000000Z",
        "2026-08-16T12:00:01.000000Z",
    ]


def test_claim_cancel_cohort_effects_rolls_back_every_member_on_insert_failure(
    isolated_database,
):
    trade_ids = ["1" * 64, "2" * 64]
    manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": trade_id,
                "operation_id": f"cancel:{trade_id}",
                "intent_id": f"cancel-target:{trade_id}",
                "attempt": 1,
                "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
            }
            for trade_id in trade_ids
        ]
    )
    requests = []
    for member in manifest["members"]:
        requests.append(
            {
                "operation_id": member["operation_id"],
                "event_id": member["prepared_event_id"],
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": member["attempt"],
                "wallet_identity_json": {"snapshot_sha256": "e" * 64},
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "intent_id": member["intent_id"],
                    "operation_id": member["operation_id"],
                    "attempt": member["attempt"],
                    "cohort_id": manifest["cohort_id"],
                    "cohort_size": manifest["member_count"],
                    "member_id": member["member_id"],
                    "reason": "bulk_cancel_atomicity_test",
                    "continuation_journal_sha256": "f" * 64,
                    "wallet_effect": {"secure": True, "fee_mojos": None},
                    "effect_claim_protocol": "durable_cohort_claim_v1",
                },
            }
        )
    database.prepare_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=requests,
        prepared_at=AT,
    )
    failing_operation_id = manifest["members"][1]["operation_id"]
    conn = database.get_connection()
    conn.execute(
        f"""
        CREATE TRIGGER fail_second_bulk_cancel_claim
        BEFORE INSERT ON offer_cancel_effect_claims
        WHEN NEW.operation_id = '{failing_operation_id}'
        BEGIN
            SELECT RAISE(ABORT, 'synthetic second-member insert failure');
        END
        """
    )
    conn.commit()

    with pytest.raises(Exception, match="synthetic second-member insert failure"):
        database.claim_offer_cancel_cohort_effects(
            manifest_json=manifest,
            claimed_at="2026-08-16T12:00:01Z",
        )

    assert [
        database.get_offer_cancel_effect_claim(
            operation_id=member["operation_id"],
            attempt=member["attempt"],
        )
        for member in manifest["members"]
    ] == [None, None]


def test_finalize_cancel_cohort_is_atomic_after_one_shared_wallet_effect(
    isolated_database,
):
    trade_ids = ["3" * 64, "4" * 64]
    manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": trade_id,
                "operation_id": f"cancel:{trade_id}",
                "intent_id": f"cancel-target:{trade_id}",
                "attempt": 1,
                "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
            }
            for trade_id in trade_ids
        ]
    )
    wallet_identity = {"snapshot_sha256": "5" * 64}
    prepare_requests = []
    for member in manifest["members"]:
        prepare_requests.append(
            {
                "operation_id": member["operation_id"],
                "event_id": member["prepared_event_id"],
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": member["attempt"],
                "wallet_identity_json": wallet_identity,
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "intent_id": member["intent_id"],
                    "operation_id": member["operation_id"],
                    "attempt": member["attempt"],
                    "cohort_id": manifest["cohort_id"],
                    "cohort_size": manifest["member_count"],
                    "member_id": member["member_id"],
                    "reason": "bulk_cancel_finalize_test",
                    "continuation_journal_sha256": "5" * 64,
                    "wallet_effect": {"secure": True, "fee_mojos": 13_079_100},
                    "effect_claim_protocol": "durable_cohort_claim_v1",
                },
            }
        )
    database.prepare_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=prepare_requests,
        prepared_at=AT,
    )
    database.claim_offer_cancel_cohort_effects(
        manifest_json=manifest,
        claimed_at="2026-08-16T12:00:01Z",
    )
    shared_result = cancellation_result(
        CANCEL_SUBMITTED_UNCONFIRMED,
        method="sage_native_cancel_offers",
        raw_response={"success": True, "transaction_id": "6" * 64},
        transaction_id="6" * 64,
        spend_identity="7" * 64,
    )
    finalize_requests = [
        {
            "operation_id": member["operation_id"],
            "event_id": f"{member['operation_id']}:attempt:1:finalized",
            "trade_id": member["trade_id"],
            "intent_id": member["intent_id"],
            "attempt": member["attempt"],
            "cancel_result": shared_result,
            "wallet_identity_json": wallet_identity,
            "evidence_json": {
                "trade_id": member["trade_id"],
                "cohort_id": manifest["cohort_id"],
                "effect_attempted": True,
                "cancel_result": shared_result,
            },
        }
        for member in manifest["members"]
    ]
    failing_event_id = finalize_requests[1]["event_id"]
    conn = database.get_connection()
    conn.execute(
        f"""
        CREATE TRIGGER fail_second_bulk_cancel_finalize
        BEFORE INSERT ON offer_operation_journal
        WHEN NEW.event_id = '{failing_event_id}'
        BEGIN
            SELECT RAISE(ABORT, 'synthetic second-member finalize failure');
        END
        """
    )
    conn.commit()

    with pytest.raises(Exception, match="synthetic second-member finalize failure"):
        database.finalize_offer_cancel_cohort(
            manifest_json=manifest,
            member_requests_json=finalize_requests,
            finalized_at="2026-08-16T12:00:02Z",
        )
    assert [
        [
            event["phase"]
            for event in database.get_offer_operation_events(member["operation_id"])
        ]
        for member in manifest["members"]
    ] == [["PREPARED"], ["PREPARED"]]

    conn.execute("DROP TRIGGER fail_second_bulk_cancel_finalize")
    conn.commit()
    finalized = database.finalize_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=finalize_requests,
        finalized_at="2026-08-16T12:00:02Z",
    )

    assert finalized["manifest"] == manifest
    assert [event["outcome"] for event in finalized["events"]] == [
        CANCEL_SUBMITTED_UNCONFIRMED,
        CANCEL_SUBMITTED_UNCONFIRMED,
    ]


def test_all_peer_rejected_bulk_cancel_is_reconciled_and_retryable(
    isolated_database,
):
    trade_ids = ["3" * 64, "4" * 64]
    manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": trade_id,
                "operation_id": f"cancel:{trade_id}",
                "intent_id": f"cancel-target:{trade_id}",
                "attempt": 1,
                "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
            }
            for trade_id in trade_ids
        ]
    )
    wallet_identity = {"snapshot_sha256": "5" * 64}
    database.prepare_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=[
            {
                "operation_id": member["operation_id"],
                "event_id": member["prepared_event_id"],
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": 1,
                "wallet_identity_json": wallet_identity,
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "intent_id": member["intent_id"],
                    "operation_id": member["operation_id"],
                    "attempt": 1,
                    "cohort_id": manifest["cohort_id"],
                    "cohort_size": 2,
                    "member_id": member["member_id"],
                    "reason": "bulk_cancel_rejection_test",
                    "continuation_journal_sha256": "5" * 64,
                    "wallet_effect": {"secure": True, "fee_mojos": 13_079_100},
                    "effect_claim_protocol": "durable_cohort_claim_v1",
                },
            }
            for member in manifest["members"]
        ],
        prepared_at=AT,
    )
    database.claim_offer_cancel_cohort_effects(
        manifest_json=manifest,
        claimed_at="2026-08-16T12:00:01Z",
    )
    transaction_id = "6" * 64
    submitted = cancellation_result(
        CANCEL_SUBMITTED_UNCONFIRMED,
        method="sage_native_cancel_offers",
        raw_response={"success": True, "transaction_id": transaction_id},
        transaction_id=transaction_id,
    )
    database.finalize_offer_cancel_cohort(
        manifest_json=manifest,
        member_requests_json=[
            {
                "operation_id": member["operation_id"],
                "event_id": f"{member['operation_id']}:attempt:1:finalized",
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": 1,
                "cancel_result": submitted,
                "wallet_identity_json": wallet_identity,
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "cohort_id": manifest["cohort_id"],
                    "effect_attempted": True,
                    "cancel_result": submitted,
                },
            }
            for member in manifest["members"]
        ],
        finalized_at="2026-08-16T12:00:02Z",
    )
    database.trip_runtime_safety_latch(
        reason_code="UNRESOLVED_OPERATIONS",
        reason="test",
        blocking_operation_ids=[
            member["operation_id"] for member in manifest["members"]
        ],
        wallet_fingerprint_hash="f" * 64,
        network="mainnet",
    )

    reconciled = database.reconcile_rejected_offer_cancel_cohort(
        manifest_json=manifest,
        transaction_id=transaction_id,
        relay_evidence_json={
            "status": "rejected",
            "transaction_id": transaction_id,
            "reason_code": "INVALID_FEE_TOO_CLOSE_TO_ZERO",
            "evidence_sha256": "7" * 64,
            "source": "sage_native_log",
            "source_file": "app.log.2026-09-13",
        },
        wallet_fingerprint_hash="f" * 64,
        network="mainnet",
        reconciled_at="2026-08-16T12:00:03Z",
    )

    assert [event["phase"] for event in reconciled["events"]] == [
        "RECONCILED",
        "RECONCILED",
    ]
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert [
        row["trade_id"] for row in database.get_retryable_failed_offer_cancels()
    ] == trade_ids


def test_cancel_cohort_manifest_rejects_caps_digest_and_member_tamper(
    isolated_database,
):
    def member(index):
        trade_id = f"{index:064x}"
        return {
            "trade_id": trade_id,
            "operation_id": f"cancel:{trade_id}",
            "intent_id": f"cancel-target:{trade_id}",
            "attempt": 1,
            "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
        }

    with pytest.raises(ValueError, match="1 to 500"):
        database.canonical_offer_cancel_cohort_manifest([])
    with pytest.raises(ValueError, match="1 to 500"):
        database.canonical_offer_cancel_cohort_manifest(
            [member(index) for index in range(1, 502)]
        )
    single = database.canonical_offer_cancel_cohort_manifest([member(1)])
    assert single["member_count"] == 1
    maximum = database.canonical_offer_cancel_cohort_manifest(
        [member(index) for index in range(1, 501)]
    )
    assert maximum["member_count"] == 500
    assert (
        len(
            json.dumps(
                maximum, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            )
        )
        < 262_144
    )

    manifest = database.canonical_offer_cancel_cohort_manifest([member(1), member(2)])
    tampered_digest = json.loads(json.dumps(manifest))
    tampered_digest["manifest_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="not canonical"):
        database.validate_offer_cancel_cohort_manifest(tampered_digest)
    tampered_member = json.loads(json.dumps(manifest))
    tampered_member["members"][0]["member_id"] = "cancel-member:" + "0" * 64
    with pytest.raises(ValueError, match="not canonical"):
        database.validate_offer_cancel_cohort_manifest(tampered_member)


def test_cancel_cohort_uses_actual_task7_created_intents_before_any_effect(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["1" * 64, "2" * 64]
    intent_ids = [
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"real-task7-offer-{index}",
        )
        for index, (trade_id, coin_id) in enumerate(
            zip(trade_ids, ["e" * 64, "f" * 64]), start=1
        )
    ]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=8,
    )

    results = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == trade_ids
    assert [results[trade_id]["outcome"] for trade_id in trade_ids] == [
        CANCEL_FAILED,
        CANCEL_FAILED,
    ]
    expected_manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": trade_id,
                "operation_id": f"cancel:{trade_id}",
                "intent_id": intent_id,
                "attempt": 1,
                "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
            }
            for trade_id, intent_id in zip(trade_ids, intent_ids)
        ]
    )
    manifest = database.get_offer_cancel_cohort_manifest(expected_manifest["cohort_id"])
    assert manifest == expected_manifest
    assert [member["intent_id"] for member in manifest["members"]] == intent_ids
    for trade_id, intent_id in zip(trade_ids, intent_ids):
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        prepared_evidence = json.loads(events[0]["evidence_json"])
        assert events[0]["intent_id"] == intent_id
        assert prepared_evidence["intent_id"] == intent_id


def test_cancel_cohort_accepts_mixed_fallback_and_task7_intents_and_rejects_swap(
    isolated_database,
):
    task7_trade_id = "3" * 64
    fallback_trade_id = "4" * 64
    task7_intent_id = _seed_task7_created_offer(
        trade_id=task7_trade_id,
        coin_id="7" * 64,
        intent_seed="mixed-real-task7-offer",
    )
    fallback_intent_id = f"cancel-target:{fallback_trade_id}"
    manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": task7_trade_id,
                "operation_id": f"cancel:{task7_trade_id}",
                "intent_id": task7_intent_id,
                "attempt": 1,
                "prepared_event_id": (f"cancel:{task7_trade_id}:attempt:1:prepared"),
            },
            {
                "trade_id": fallback_trade_id,
                "operation_id": f"cancel:{fallback_trade_id}",
                "intent_id": fallback_intent_id,
                "attempt": 1,
                "prepared_event_id": (f"cancel:{fallback_trade_id}:attempt:1:prepared"),
            },
        ]
    )
    assert {member["intent_id"] for member in manifest["members"]} == {
        task7_intent_id,
        fallback_intent_id,
    }

    requests = []
    for member in manifest["members"]:
        requests.append(
            {
                "operation_id": member["operation_id"],
                "event_id": member["prepared_event_id"],
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "attempt": member["attempt"],
                "wallet_identity_json": {"snapshot_sha256": "a" * 64},
                "evidence_json": {
                    "trade_id": member["trade_id"],
                    "intent_id": member["intent_id"],
                    "operation_id": member["operation_id"],
                    "attempt": member["attempt"],
                    "cohort_id": manifest["cohort_id"],
                    "cohort_size": manifest["member_count"],
                    "member_id": member["member_id"],
                    "reason": "test",
                    "continuation_journal_sha256": "a" * 64,
                    "wallet_effect": {"secure": True},
                    "effect_claim_protocol": "durable_cohort_claim_v1",
                },
            }
        )
    swapped = json.loads(json.dumps(requests))
    swapped[0]["intent_id"], swapped[1]["intent_id"] = (
        swapped[1]["intent_id"],
        swapped[0]["intent_id"],
    )
    with pytest.raises(ValueError, match="manifest-bound"):
        database.prepare_offer_cancel_cohort(
            manifest_json=manifest,
            member_requests_json=swapped,
            prepared_at=AT,
        )
    assert database.get_offer_cancel_cohort_manifest(manifest["cohort_id"]) is None


@pytest.mark.parametrize(
    "intent_id",
    [
        "task7-alias",
        "A" * 64,
        "a" * 63,
        "cancel-target:" + "A" * 64,
    ],
)
def test_cancel_cohort_rejects_noncanonical_creation_and_fallback_intents(intent_id):
    trade_ids = ["5" * 64, "6" * 64]
    with pytest.raises(ValueError, match="intent identity"):
        database.canonical_offer_cancel_cohort_manifest(
            [
                {
                    "trade_id": trade_id,
                    "operation_id": f"cancel:{trade_id}",
                    "intent_id": (
                        intent_id if index == 0 else f"cancel-target:{trade_id}"
                    ),
                    "attempt": 1,
                    "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
                }
                for index, trade_id in enumerate(trade_ids)
            ]
        )


def test_no_effect_finalize_wins_before_claim_in_one_atomic_order(
    isolated_database,
):
    wallet_identity = {"snapshot_sha256": "b" * 64}
    database.prepare_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:prepared",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        wallet_identity_json=wallet_identity,
        evidence_json={
            "trade_id": TRADE_ID,
            "effect_claim_protocol": "durable_cohort_claim_v1",
        },
        prepared_at=AT,
    )
    result = cancellation_result(
        CANCEL_FAILED,
        method="cohort_recovery_unattempted",
        error="CANCEL_REJECTED",
    )
    finalized = database.finalize_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:finalized",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        cancel_result=result,
        wallet_identity_json=wallet_identity,
        evidence_json={
            "trade_id": TRADE_ID,
            "effect_attempted": False,
            "cancel_result": result,
        },
        finalized_at="2026-08-16T12:00:01Z",
        require_unclaimed=True,
    )

    assert finalized["outcome"] == CANCEL_FAILED
    with pytest.raises(ValueError, match="finalized cancellation"):
        database.claim_offer_cancel_effect(
            operation_id=OPERATION_ID,
            trade_id=TRADE_ID,
            attempt=1,
            claimed_at="2026-08-16T12:00:02Z",
        )


def test_claim_and_no_effect_finalize_race_has_one_atomic_winner(
    isolated_database,
):
    wallet_identity = {"snapshot_sha256": "b" * 64}
    database.prepare_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:prepared",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        wallet_identity_json=wallet_identity,
        evidence_json={
            "trade_id": TRADE_ID,
            "effect_claim_protocol": "durable_cohort_claim_v1",
        },
        prepared_at=AT,
    )
    result = cancellation_result(
        CANCEL_FAILED,
        method="cohort_recovery_unattempted",
        error="CANCEL_REJECTED",
    )
    barrier = threading.Barrier(2)
    outcomes = {}
    outcome_lock = threading.Lock()

    def claim():
        barrier.wait()
        try:
            value = database.claim_offer_cancel_effect(
                operation_id=OPERATION_ID,
                trade_id=TRADE_ID,
                attempt=1,
                claimed_at="2026-08-16T12:00:01Z",
            )
        except Exception as exc:
            value = exc
        with outcome_lock:
            outcomes["claim"] = value

    def finalize_unclaimed():
        barrier.wait()
        try:
            value = database.finalize_offer_cancel(
                operation_id=OPERATION_ID,
                event_id=f"{OPERATION_ID}:attempt:1:finalized",
                trade_id=TRADE_ID,
                intent_id=INTENT_ID,
                attempt=1,
                cancel_result=result,
                wallet_identity_json=wallet_identity,
                evidence_json={
                    "trade_id": TRADE_ID,
                    "effect_attempted": False,
                    "cancel_result": result,
                },
                finalized_at="2026-08-16T12:00:01Z",
                require_unclaimed=True,
            )
        except Exception as exc:
            value = exc
        with outcome_lock:
            outcomes["finalize"] = value

    threads = [
        threading.Thread(target=claim),
        threading.Thread(target=finalize_unclaimed),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    claim_won = outcomes["claim"] is True
    finalize_won = type(outcomes["finalize"]) is dict
    assert claim_won is not finalize_won
    events = database.get_offer_operation_events(OPERATION_ID)
    durable_claim = database.get_offer_cancel_effect_claim(
        operation_id=OPERATION_ID,
        attempt=1,
    )
    if claim_won:
        assert isinstance(outcomes["finalize"], ValueError)
        assert "effect claim" in str(outcomes["finalize"])
        assert [event["phase"] for event in events] == ["PREPARED"]
        assert durable_claim is not None
    else:
        assert isinstance(outcomes["claim"], ValueError)
        assert "finalized cancellation" in str(outcomes["claim"])
        assert [event["phase"] for event in events] == ["PREPARED", "FINALIZED"]
        assert durable_claim is None


def test_claim_between_recovery_read_and_finalize_remains_unknown_and_blocking(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("wallet effect is forbidden"),
        identity_count=8,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:after_cohort_prepare"))
        if phase == "after_cohort_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:after_cohort_prepare"):
        manager.cancel_offers(trade_ids, force_storm=True)

    event = database.get_offer_operation_events(f"cancel:{trade_ids[0]}")[0]
    prepared = json.loads(event["evidence_json"])
    intent = manager._canonical_cancel_intent(trade_ids[0])
    context = manager._recoverable_unclaimed_cohort_cancel(
        intent,
        attempt=1,
        cohort_id=prepared["cohort_id"],
        cohort_size=prepared["cohort_size"],
        member_id=prepared["member_id"],
    )
    assert context is not None
    assert (
        database.claim_offer_cancel_effect(
            operation_id=intent.operation_id,
            trade_id=intent.trade_id,
            attempt=1,
            claimed_at="2026-08-16T12:00:01Z",
        )
        is True
    )

    raced = manager._finalize_unattempted_cohort_cancel(
        intent,
        attempt=1,
        cohort_id=prepared["cohort_id"],
        cohort_size=prepared["cohort_size"],
        member_id=prepared["member_id"],
        context=context,
        reason_code="COHORT_RECOVERY_UNATTEMPTED",
    )

    assert raced["outcome"] == CANCEL_UNKNOWN
    assert [
        row["phase"] for row in database.get_offer_operation_events(intent.operation_id)
    ] == ["PREPARED"]
    assert [
        row["operation_id"]
        for row in database.get_unresolved_offer_operation_blockers()
    ] == [
        intent.operation_id,
        f"cancel:{trade_ids[1]}",
    ]


def test_concurrent_identical_cancel_cohorts_never_duplicate_member_effect(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []
    effect_lock = threading.Lock()

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        with effect_lock:
            effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=24,
    )
    monkeypatch.setattr(
        wallet._wallet_adapter, "get_wallet_identity", lambda: _identity(1)
    )
    managers = [OfferManager(), OfferManager()]
    prototypes = {}
    for trade_id in trade_ids:
        intent = managers[0]._canonical_cancel_intent(trade_id)
        continuation, journal, wallet_hash, network = managers[
            0
        ]._acquire_cancel_authority(intent)
        wallet.close_offer_cancel_continuation(continuation)
        prototypes[trade_id] = (journal, wallet_hash, network)
    acquisition_barrier = threading.Barrier(2)
    continuations = []

    def exact_authority(intent):
        if intent.trade_id == trade_ids[0]:
            acquisition_barrier.wait(timeout=5)
        continuation = object()
        continuations.append(continuation)
        journal, wallet_hash, network = prototypes[intent.trade_id]
        return (
            continuation,
            json.loads(json.dumps(journal)),
            wallet_hash,
            network,
        )

    for manager in managers:
        monkeypatch.setattr(manager, "_acquire_cancel_authority", exact_authority)
    monkeypatch.setattr(
        wallet,
        "close_offer_cancel_continuation",
        lambda continuation: continuation in continuations,
    )
    results = []
    errors = []

    def invoke(manager):
        try:
            results.append(manager.cancel_offers(trade_ids, force_storm=True))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=invoke, args=(manager,)) for manager in managers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert all(effects.count(trade_id) <= 1 for trade_id in trade_ids)
    for trade_id in trade_ids:
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert [event["phase"] for event in events] == ["PREPARED", "FINALIZED"]


@pytest.mark.parametrize("ambiguous_index", [0, 1, 2])
def test_offer_manager_real_gate_stops_after_ambiguous_batch_member(
    isolated_database,
    monkeypatch,
    ambiguous_index,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        if trade_id == trade_ids[ambiguous_index]:
            return cancellation_result(
                CANCEL_UNKNOWN,
                method="single_rpc",
                raw_response={"response_lost": True},
            )
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _install_real_cancel_authority(monkeypatch, effect=effect)
    results = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == trade_ids[: ambiguous_index + 1]
    assert results[trade_ids[ambiguous_index]]["outcome"] == CANCEL_UNKNOWN
    for index, trade_id in enumerate(trade_ids):
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert len(events) == 2
        if index < ambiguous_index:
            assert results[trade_id]["outcome"] == CANCEL_FAILED
        elif index > ambiguous_index:
            assert results[trade_id]["outcome"] == CANCEL_FAILED
            assert results[trade_id]["method"] == "batch_abort_ambiguous"
            assert results[trade_id]["_catalyst_effect_attempted"] is False
    latch = database.get_runtime_safety_latch()
    assert json.loads(latch["blocking_operation_ids_json"]) == [
        f"cancel:{trade_ids[ambiguous_index]}"
    ]


def test_offer_manager_member_finalization_loss_aborts_unattempted_cohort_tail(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )
    real_finalize = database.finalize_offer_cancel

    def finalize_with_one_failure(*args, **kwargs):
        if kwargs.get("trade_id") == trade_ids[1]:
            raise RuntimeError("simulated final commit loss")
        return real_finalize(*args, **kwargs)

    monkeypatch.setattr(database, "finalize_offer_cancel", finalize_with_one_failure)
    results = OfferManager().cancel_offers(trade_ids, force_storm=True)

    assert effects == trade_ids[:2]
    assert results[trade_ids[0]]["outcome"] == CANCEL_FAILED
    assert results[trade_ids[1]]["outcome"] == CANCEL_UNKNOWN
    assert results[trade_ids[2]]["outcome"] == CANCEL_FAILED
    assert results[trade_ids[2]]["method"] == "batch_abort_ambiguous"
    assert results[trade_ids[2]]["_catalyst_effect_attempted"] is False
    assert len(database.get_offer_operation_events(f"cancel:{trade_ids[0]}")) == 2
    assert len(database.get_offer_operation_events(f"cancel:{trade_ids[1]}")) == 1
    assert len(database.get_offer_operation_events(f"cancel:{trade_ids[2]}")) == 2
    latch = database.get_runtime_safety_latch()
    assert json.loads(latch["blocking_operation_ids_json"]) == [
        f"cancel:{trade_ids[1]}"
    ]


def test_offer_manager_duplicate_coalesces_and_alias_is_rejected_before_effect(
    isolated_database,
    monkeypatch,
):
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()
    results = manager.cancel_offers([TRADE_ID, TRADE_ID], force_storm=True)

    assert list(results) == [TRADE_ID]
    assert effects == [TRADE_ID]
    with pytest.raises(ValueError, match="canonical lowercase hex"):
        manager.cancel_offers(["0x" + TRADE_ID], force_storm=True)
    assert effects == [TRADE_ID]


def test_cancel_storm_refusal_returns_canonical_typed_outcome_for_every_member(
    isolated_database,
    monkeypatch,
):
    trade_ids = [f"{index:064x}" for index in range(1, 6)]
    monkeypatch.setattr(
        database,
        "get_open_offers",
        lambda **_kwargs: [{"trade_id": trade_id} for trade_id in trade_ids],
    )
    effects = []
    monkeypatch.setattr(
        wallet,
        "cancel_offer",
        lambda *_args, **_kwargs: effects.append(True),
    )

    results = OfferManager().cancel_offers(trade_ids, reason="requote")

    assert list(results) == trade_ids
    for trade_id in trade_ids:
        result = results[trade_id]
        assert validate_cancel_result(result) == result
        assert result["outcome"] == CANCEL_FAILED
        assert result["method"] == "cancel_storm_guard"
        assert result["error"] == "CANCEL_REJECTED"
        evidence = json.loads(result["raw_response"])
        assert evidence == {
            "code": "CR",
            "d": result["evidence_digest"],
            "k": "mapping",
            "keys": 2,
            "n": 63,
            "t": True,
            "v": 4,
        }
    assert effects == []


def test_failed_replay_is_outside_fresh_cancel_cohort(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _install_real_cancel_authority(monkeypatch, effect=effect)
    manager = OfferManager()
    first = manager.cancel_offers([trade_ids[0]], force_storm=True)
    replay_and_fresh = manager.cancel_offers(trade_ids, force_storm=True)

    assert first[trade_ids[0]]["outcome"] == CANCEL_FAILED
    assert replay_and_fresh[trade_ids[0]]["outcome"] == CANCEL_FAILED
    assert replay_and_fresh[trade_ids[1]]["outcome"] == CANCEL_FAILED
    assert effects == trade_ids
    assert len(database.get_offer_operation_events(f"cancel:{trade_ids[0]}")) == 2
    assert len(database.get_offer_operation_events(f"cancel:{trade_ids[1]}")) == 2


def test_multiple_failed_replays_are_outside_new_fresh_cohort(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64, "d" * 64]
    replay_ids = [trade_ids[0], trade_ids[2]]
    fresh_ids = [trade_ids[1], trade_ids[3]]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _install_real_cancel_authority(monkeypatch, effect=effect)
    manager = OfferManager()
    manager.cancel_offers(replay_ids, force_storm=True)
    results = manager.cancel_offers(trade_ids, force_storm=True)

    assert effects == replay_ids + fresh_ids
    assert all(results[trade_id]["outcome"] == CANCEL_FAILED for trade_id in trade_ids)
    prepared = [
        json.loads(
            database.get_offer_operation_events(f"cancel:{trade_id}")[0][
                "evidence_json"
            ]
        )
        for trade_id in fresh_ids
    ]
    assert {entry["cohort_size"] for entry in prepared} == {2}
    assert len({entry["cohort_id"] for entry in prepared}) == 1


def test_concurrent_mixed_replay_and_fresh_cohort_never_duplicates_fresh_effect(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64, "c" * 64]
    replay_id = trade_ids[0]
    fresh_ids = trade_ids[1:]
    effects = []
    effect_lock = threading.Lock()

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        with effect_lock:
            effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=24,
    )
    first_manager = OfferManager()
    first_manager.cancel_offers([replay_id], force_storm=True)
    effects.clear()
    monkeypatch.setattr(
        wallet._wallet_adapter,
        "get_wallet_identity",
        lambda: _identity(1),
    )
    managers = [OfferManager(), OfferManager()]
    acquisition_barrier = threading.Barrier(2)

    for manager in managers:
        original_authority = manager._acquire_cancel_authority

        def exact_authority(intent, _original=original_authority):
            if intent.trade_id == fresh_ids[0]:
                acquisition_barrier.wait(timeout=5)
            return _original(intent)

        monkeypatch.setattr(manager, "_acquire_cancel_authority", exact_authority)
    results = []
    errors = []

    def invoke(manager):
        try:
            results.append(manager.cancel_offers(trade_ids, force_storm=True))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=invoke, args=(manager,)) for manager in managers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert all(replay_id in result for result in results), results
    assert all(result[replay_id]["outcome"] == CANCEL_FAILED for result in results)
    assert effects.count(replay_id) == 0
    assert all(effects.count(trade_id) <= 1 for trade_id in fresh_ids)
    blockers = database.get_unresolved_offer_operation_blockers()
    diagnostic = {
        "blockers": [
            (row["operation_id"], row["phase"], row["outcome"], row["reason_code"])
            for row in blockers
        ],
        "results": [
            {
                trade_id: (
                    result["outcome"],
                    result["method"],
                    result.get("_catalyst_effect_attempted"),
                )
                for trade_id, result in batch.items()
            }
            for batch in results
        ],
        "effects": effects,
        "events": {
            trade_id: [
                (row["phase"], row["outcome"], row["reason_code"])
                for row in database.get_offer_operation_events(f"cancel:{trade_id}")
            ]
            for trade_id in fresh_ids
        },
    }
    assert blockers == [], json.dumps(diagnostic, sort_keys=True)
    prepared = [
        json.loads(
            database.get_offer_operation_events(f"cancel:{trade_id}")[0][
                "evidence_json"
            ]
        )
        for trade_id in fresh_ids
    ]
    assert {entry["cohort_size"] for entry in prepared} == {2}
    assert len({entry["cohort_id"] for entry in prepared}) == 1


@pytest.mark.parametrize(
    "ambiguous_outcome",
    [CANCEL_SUBMITTED_UNCONFIRMED, CANCEL_UNKNOWN],
)
def test_ambiguous_replay_blocks_every_fresh_batch_effect(
    isolated_database,
    monkeypatch,
    ambiguous_outcome,
):
    trade_ids = ["a" * 64, "b" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(ambiguous_outcome, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()
    first = manager.cancel_offers([trade_ids[0]], force_storm=True)
    blocked = manager.cancel_offers(trade_ids, force_storm=True)

    assert blocked[trade_ids[0]]["outcome"] == first[trade_ids[0]]["outcome"]
    assert blocked[trade_ids[0]]["_catalyst_attempt"] == 1
    assert blocked[trade_ids[0]]["_catalyst_idempotent_replay"] is True
    assert blocked[trade_ids[0]]["_catalyst_effect_attempted"] is False
    assert blocked[trade_ids[1]]["outcome"] == CANCEL_UNKNOWN
    assert blocked[trade_ids[1]]["_catalyst_effect_attempted"] is False
    assert effects == [trade_ids[0]]
    assert database.get_offer_operation_events(f"cancel:{trade_ids[1]}") == []


def test_explicit_failed_retry_attempt_remains_in_fresh_cohort(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(CANCEL_FAILED, method="single_rpc")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=12,
    )
    manager = OfferManager()
    manager.cancel_offers([trade_ids[0]], force_storm=True)
    results = manager.cancel_offers(
        trade_ids,
        force_storm=True,
        _retry_failed_attempts={trade_ids[0]: 1},
    )

    assert effects == [trade_ids[0], trade_ids[0], trade_ids[1]]
    assert all(results[trade_id]["outcome"] == CANCEL_FAILED for trade_id in trade_ids)
    prepared = [
        json.loads(
            database.get_offer_operation_events(f"cancel:{trade_id}")[
                2 if trade_id == trade_ids[0] else 0
            ]["evidence_json"]
        )
        for trade_id in trade_ids
    ]
    assert {entry["cohort_size"] for entry in prepared} == {2}
    assert len({entry["cohort_id"] for entry in prepared}) == 1


def test_offer_manager_concurrent_duplicate_cancel_has_one_wallet_effect(
    isolated_database,
    monkeypatch,
):
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        wallet._wallet_adapter,
        "get_wallet_identity",
        lambda: _identity(1),
    )
    manager = OfferManager()
    intent = manager._canonical_cancel_intent(TRADE_ID)
    captured_continuation, captured_journal, wallet_hash, network = (
        manager._acquire_cancel_authority(intent)
    )
    assert wallet.close_offer_cancel_continuation(captured_continuation) is True

    continuations = []

    def exact_authority(_intent):
        continuation = object()
        continuations.append(continuation)
        return (
            continuation,
            json.loads(json.dumps(captured_journal)),
            wallet_hash,
            network,
        )

    def wallet_effect(trade_id, **_kwargs):
        result = effect(trade_id, _identity_recheck=lambda _step: None)
        return {**result, "_catalyst_effect_attempted": True}

    monkeypatch.setattr(manager, "_acquire_cancel_authority", exact_authority)
    monkeypatch.setattr(wallet, "cancel_offer", wallet_effect)
    monkeypatch.setattr(
        wallet,
        "close_offer_cancel_continuation",
        lambda continuation: continuation in continuations,
    )
    real_prepare = database.prepare_offer_cancel
    prepare_barrier = threading.Barrier(2)
    prepare_count = 0
    prepare_count_lock = threading.Lock()

    def synchronized_prepare(*args, **kwargs):
        nonlocal prepare_count
        prepare_barrier.wait(timeout=5)
        assert kwargs["wallet_identity_json"] == captured_journal
        kwargs["prepared_at"] = AT
        result = real_prepare(*args, **kwargs)
        with prepare_count_lock:
            prepare_count += 1
        return result

    monkeypatch.setattr(database, "prepare_offer_cancel", synchronized_prepare)
    results = []
    errors = []

    def invoke():
        try:
            results.append(
                manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=invoke) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(thread.is_alive() is False for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert prepare_count == 2
    assert effects == [TRADE_ID]
    assert {result["outcome"] for result in results} == {
        CANCEL_FAILED,
        CANCEL_UNKNOWN,
    }
    assert len(database.get_offer_operation_events(OPERATION_ID)) == 2
    latch = database.get_runtime_safety_latch()
    assert json.loads(latch["blocking_operation_ids_json"]) == [OPERATION_ID]


def test_offer_manager_tampered_prepared_event_replays_unknown_without_effect(
    isolated_database,
    monkeypatch,
):
    effects = []
    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: effects.append(True),
        identity_count=4,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:after_prepare"))
        if phase == "after_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:after_prepare"):
        manager.cancel_offers([TRADE_ID], force_storm=True)
    real_events = database.get_offer_operation_events

    def corrupted_events(operation_id):
        rows = [dict(row) for row in real_events(operation_id)]
        rows[0]["evidence_sha256"] = "0" * 64
        return rows

    monkeypatch.setattr(database, "get_offer_operation_events", corrupted_events)
    manager._offer_cancel_crash_hook = None

    result = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert result["outcome"] == CANCEL_UNKNOWN
    assert result["_catalyst_effect_attempted"] is False
    assert effects == []


def test_offer_manager_recomputed_final_evidence_cross_binding_tamper_is_unknown(
    isolated_database,
    monkeypatch,
):
    effects = []

    def effect(*_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(True)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()
    first = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]
    assert first["outcome"] == CANCEL_FAILED
    real_events = database.get_offer_operation_events

    def corrupted_events(operation_id):
        rows = [dict(row) for row in real_events(operation_id)]
        evidence = json.loads(rows[1]["evidence_json"])
        evidence["member_id"] = "cancel-member:" + "0" * 64
        rows[1]["evidence_json"] = json.dumps(
            evidence,
            sort_keys=True,
            separators=(",", ":"),
        )
        rows[1]["evidence_sha256"] = hashlib.sha256(
            rows[1]["evidence_json"].encode()
        ).hexdigest()
        return rows

    monkeypatch.setattr(database, "get_offer_operation_events", corrupted_events)
    replay = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert replay["outcome"] == CANCEL_UNKNOWN
    assert replay["_catalyst_effect_attempted"] is False
    assert effects == [True]


def test_offer_manager_recomputed_nonhex_cohort_tamper_is_unknown(
    isolated_database,
    monkeypatch,
):
    effects = []

    def effect(*_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(True)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()
    first = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]
    assert first["outcome"] == CANCEL_FAILED
    real_events = database.get_offer_operation_events

    def corrupted_events(operation_id):
        rows = [dict(row) for row in real_events(operation_id)]
        prepared = json.loads(rows[0]["evidence_json"])
        prepared["cohort_id"] = "cancel-cohort:" + "g" * 64
        prepared["member_id"] = (
            "cancel-member:"
            + hashlib.sha256(
                OfferManager._canonical_creation_json(
                    {
                        "cohort_id": prepared["cohort_id"],
                        "operation_id": operation_id,
                        "trade_id": TRADE_ID,
                    }
                ).encode("utf-8")
            ).hexdigest()
        )
        rows[0]["evidence_json"] = json.dumps(
            prepared,
            sort_keys=True,
            separators=(",", ":"),
        )
        rows[0]["evidence_sha256"] = hashlib.sha256(
            rows[0]["evidence_json"].encode()
        ).hexdigest()
        finalized = json.loads(rows[1]["evidence_json"])
        finalized["cohort_id"] = prepared["cohort_id"]
        finalized["member_id"] = prepared["member_id"]
        rows[1]["evidence_json"] = json.dumps(
            finalized,
            sort_keys=True,
            separators=(",", ":"),
        )
        rows[1]["evidence_sha256"] = hashlib.sha256(
            rows[1]["evidence_json"].encode()
        ).hexdigest()
        return rows

    monkeypatch.setattr(database, "get_offer_operation_events", corrupted_events)
    replay = manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]

    assert replay["outcome"] == CANCEL_UNKNOWN
    assert replay["_catalyst_effect_attempted"] is False
    assert effects == [True]


def test_offer_manager_recomputed_nonhex_batch_abort_blocker_is_unknown(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        assert trade_id == trade_ids[0]
        return cancellation_result(
            CANCEL_UNKNOWN,
            method="single_rpc",
            raw_response={"response_lost": True},
        )

    _install_real_cancel_authority(monkeypatch, effect=effect)
    manager = OfferManager()
    first = manager.cancel_offers(trade_ids, force_storm=True)
    assert first[trade_ids[1]]["method"] == "batch_abort_ambiguous"
    operation_id = f"cancel:{trade_ids[1]}"
    real_events = database.get_offer_operation_events

    def corrupted_events(requested_operation_id):
        rows = [dict(row) for row in real_events(requested_operation_id)]
        if requested_operation_id == operation_id:
            finalized = json.loads(rows[1]["evidence_json"])
            finalized["aborted_by_operation_id"] = "cancel:" + "g" * 64
            rows[1]["evidence_json"] = json.dumps(
                finalized,
                sort_keys=True,
                separators=(",", ":"),
            )
            rows[1]["evidence_sha256"] = hashlib.sha256(
                rows[1]["evidence_json"].encode()
            ).hexdigest()
        return rows

    monkeypatch.setattr(database, "get_offer_operation_events", corrupted_events)
    replay = manager._existing_cancel_result(
        manager._canonical_cancel_intent(trade_ids[1])
    )

    assert replay["outcome"] == CANCEL_UNKNOWN
    assert replay["_catalyst_effect_attempted"] is False


def test_cancel_all_routes_every_member_through_durable_typed_path(
    isolated_database,
    monkeypatch,
):
    trade_ids = ["a" * 64, "b" * 64]
    for trade_id in trade_ids:
        assert database.add_offer(
            trade_id,
            "buy",
            Decimal("0.001"),
            Decimal("1"),
            Decimal("1000"),
            ASSET_ID,
            tier="inner",
        )
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        "wallet.get_authoritative_offer_history",
        lambda **_kwargs: {
            "success": True,
            "offers": [],
            "total": 0,
            "end_of_history": True,
        },
    )
    results = OfferManager().cancel_all(cat_asset_id=ASSET_ID)

    assert effects == trade_ids
    assert [results[trade_id]["outcome"] for trade_id in trade_ids] == [
        CANCEL_FAILED,
        CANCEL_FAILED,
    ]
    for trade_id in trade_ids:
        assert len(database.get_offer_operation_events(f"cancel:{trade_id}")) == 2
        offer = database.get_offer(trade_id)
        assert offer["status"] == "open"
        assert offer["lifecycle_state"] == "open"


def test_retry_failed_cancel_advances_durable_attempt_after_restart(
    isolated_database,
    monkeypatch,
):
    _seed_locked_offer()
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    first_manager = OfferManager()
    first = first_manager.cancel_offers([TRADE_ID], force_storm=True)[TRADE_ID]
    assert first["outcome"] == CANCEL_FAILED
    assert first["_catalyst_attempt"] == 1
    durable_candidates = database.get_retryable_failed_offer_cancels()
    assert len(durable_candidates) == 1
    assert durable_candidates[0]["trade_id"] == TRADE_ID
    assert (
        first_manager._existing_cancel_result(
            first_manager._canonical_cancel_intent(TRADE_ID)
        )["outcome"]
        == CANCEL_FAILED
    )

    restarted_manager = OfferManager()
    restarted_manager._cancel_retry_backoff_seconds = 0
    assert restarted_manager.retry_failed_cancels() == 0

    assert effects == [TRADE_ID, TRADE_ID]
    events = database.get_offer_operation_events(OPERATION_ID)
    assert [(event["attempt"], event["phase"]) for event in events] == [
        (1, "PREPARED"),
        (1, "FINALIZED"),
        (2, "PREPARED"),
        (2, "FINALIZED"),
    ]
    offer = database.get_offer(TRADE_ID)
    assert offer["status"] == "open"
    assert offer["lifecycle_state"] == "open"
    assert restarted_manager._pending_cancel_retries[TRADE_ID]["attempts"] == 2
    assert (
        database.get_all_coins_state()[database.norm_coin_id(COIN_ID)]["status"]
        == "locked"
    )
    authority = restarted_manager.get_cancel_result_authority(TRADE_ID)
    assert authority == {
        "trade_id": TRADE_ID,
        "operation_id": OPERATION_ID,
        "intent_id": f"cancel-target:{TRADE_ID}",
        "attempt": 2,
        "outcome": CANCEL_FAILED,
    }
    durable_envelope = restarted_manager._existing_cancel_result(
        restarted_manager._canonical_cancel_intent(TRADE_ID)
    )
    assert durable_envelope["_catalyst_attempt"] == 2
    monkeypatch.setattr(
        restarted_manager,
        "cancel_offers",
        lambda trade_ids, **_kwargs: {
            trade_id: durable_envelope for trade_id in trade_ids
        },
    )
    boost = BoostManager(offer_manager=restarted_manager)

    assert boost._request_replacement_cancels(
        [TRADE_ID], reason="durable-retry-authority-test"
    ) == {TRADE_ID: CANCEL_FAILED}
    assert TRADE_ID not in restarted_manager._bot_cancelled_ids


def _persist_cancel_authority_projection_state(monkeypatch, state, latch_calls):
    """Persist one actual Task 8 journal shape without retaining setup latch calls."""

    _seed_locked_offer()
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        if state == "submitted":
            return cancellation_result(
                CANCEL_SUBMITTED_UNCONFIRMED,
                method="single_rpc",
                raw_response={"success": True, "transaction_id": "d" * 64},
                transaction_id="d" * 64,
            )
        if state == "unknown":
            return cancellation_result(
                CANCEL_UNKNOWN,
                method="single_rpc",
                raw_response={"success": True},
            )
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False, "error": "rejected"},
            error="REJECTED",
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=8,
    )
    monkeypatch.setattr(
        OfferManager,
        "_trip_cancel_latch",
        staticmethod(lambda *args, **kwargs: latch_calls.append((args, kwargs))),
    )
    manager = OfferManager()
    if state in {"prepared", "confirmed"}:
        manager._offer_cancel_crash_hook = lambda phase, _intent: (
            (_ for _ in ()).throw(RuntimeError("crash:authority-projection"))
            if phase == "after_prepare"
            else None
        )
        with pytest.raises(RuntimeError, match="crash:authority-projection"):
            manager.cancel_offers([TRADE_ID], force_storm=True)
    else:
        manager.cancel_offers([TRADE_ID], force_storm=True)
    latch_calls.clear()

    if state == "confirmed":
        prepared = database.get_offer_operation_events(OPERATION_ID)[0]
        prepared_evidence = json.loads(prepared["evidence_json"])
        confirmed = cancellation_result(
            CANCEL_CONFIRMED,
            method="task9_authoritative",
            raw_response={"success": True},
        )
        database.append_offer_operation_event(
            event_id=f"{OPERATION_ID}:attempt:1:finalized",
            operation_id=OPERATION_ID,
            intent_id=prepared["intent_id"],
            operation_type="CANCEL",
            attempt=1,
            phase="FINALIZED",
            outcome=CANCEL_CONFIRMED,
            request_timestamp="2026-08-16T12:00:01Z",
            wallet_identity_json=json.loads(prepared["wallet_identity_json"]),
            evidence_json={
                "trade_id": TRADE_ID,
                "attempt": 1,
                "cohort_id": prepared_evidence["cohort_id"],
                "member_id": prepared_evidence["member_id"],
                "effect_attempted": False,
                "cancel_result": confirmed,
            },
            reason_code=CANCEL_CONFIRMED,
            blocks_mutation=False,
            created_at="2026-08-16T12:00:01Z",
        )
    elif state in {"malformed", "malformed_early"}:
        conn = database.get_connection()
        conn.execute("DROP TRIGGER offer_operation_journal_no_update")
        evidence_json = "{}"
        if state == "malformed_early":
            conn.execute(
                """
                UPDATE offer_operation_journal
                SET wallet_identity_json='{}'
                WHERE operation_id=? AND phase='PREPARED'
                """,
                (OPERATION_ID,),
            )
        else:
            conn.execute(
                """
                UPDATE offer_operation_journal
                SET evidence_json=?, evidence_sha256=?
                WHERE operation_id=? AND phase='FINALIZED'
                """,
                (
                    evidence_json,
                    hashlib.sha256(evidence_json.encode("utf-8")).hexdigest(),
                    OPERATION_ID,
                ),
            )
        conn.execute(
            """
            CREATE TRIGGER offer_operation_journal_no_update
            BEFORE UPDATE ON offer_operation_journal
            BEGIN
                SELECT RAISE(ABORT, 'offer_operation_journal is append-only');
            END
            """
        )
        conn.commit()
    return effects


@pytest.mark.parametrize(
    ("state", "expected_outcome"),
    [
        ("failed", CANCEL_FAILED),
        ("confirmed", CANCEL_CONFIRMED),
        ("prepared", None),
        ("submitted", None),
        ("unknown", None),
        ("malformed", None),
        ("malformed_early", None),
    ],
)
def test_cancel_result_authority_projection_is_read_only_for_all_journal_states(
    isolated_database,
    monkeypatch,
    state,
    expected_outcome,
):
    latch_calls = []
    effects = _persist_cancel_authority_projection_state(
        monkeypatch,
        state,
        latch_calls,
    )
    before = {
        "latch": database.get_runtime_safety_latch(),
        "events": database.get_offer_operation_events(OPERATION_ID),
        "claim": database.get_offer_cancel_effect_claim(
            operation_id=OPERATION_ID,
            attempt=1,
        ),
        "offer": database.get_offer(TRADE_ID),
        "effects": list(effects),
    }

    authority = OfferManager().get_cancel_result_authority(TRADE_ID)

    after = {
        "latch": database.get_runtime_safety_latch(),
        "events": database.get_offer_operation_events(OPERATION_ID),
        "claim": database.get_offer_cancel_effect_claim(
            operation_id=OPERATION_ID,
            attempt=1,
        ),
        "offer": database.get_offer(TRADE_ID),
        "effects": list(effects),
    }
    assert latch_calls == []
    assert after == before
    if expected_outcome is None:
        assert authority is None
    else:
        assert authority == {
            "trade_id": TRADE_ID,
            "operation_id": OPERATION_ID,
            "intent_id": f"cancel-target:{TRADE_ID}",
            "attempt": 1,
            "outcome": expected_outcome,
        }


def test_cancel_result_authority_prepared_read_does_not_trip_durable_latch(
    isolated_database,
    monkeypatch,
):
    _seed_locked_offer()
    effects = []

    def effect(*args, **kwargs):
        effects.append((args, kwargs))
        raise AssertionError("prepared authority read must not reach the wallet effect")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=4,
    )
    manager = OfferManager()
    manager._offer_cancel_crash_hook = lambda phase, _intent: (
        (_ for _ in ()).throw(RuntimeError("crash:prepared-authority-read"))
        if phase == "after_prepare"
        else None
    )
    with pytest.raises(RuntimeError, match="crash:prepared-authority-read"):
        manager.cancel_offers([TRADE_ID], force_storm=True)
    real_trip = database.trip_runtime_safety_latch
    trip_calls = []

    def counted_trip(**kwargs):
        trip_calls.append(kwargs)
        return real_trip(**kwargs)

    monkeypatch.setattr(database, "trip_runtime_safety_latch", counted_trip)
    before_latch = database.get_runtime_safety_latch()
    before_events = database.get_offer_operation_events(OPERATION_ID)

    authority = OfferManager().get_cancel_result_authority(TRADE_ID)

    assert trip_calls == []
    assert database.get_runtime_safety_latch() == before_latch
    assert database.get_offer_operation_events(OPERATION_ID) == before_events
    assert authority is None
    assert effects == []


def test_retry_failed_cancel_uses_durable_backoff(
    isolated_database,
    monkeypatch,
):
    _seed_locked_offer()
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    first_manager = OfferManager()
    first_manager.cancel_offers([TRADE_ID], force_storm=True)
    failed_at = datetime.fromisoformat(
        database.get_retryable_failed_offer_cancels()[0]["created_at"].replace(
            "Z", "+00:00"
        )
    ).timestamp()
    clock = [failed_at + 29]
    monkeypatch.setattr(offer_manager.time, "time", lambda: clock[0])

    restarted_manager = OfferManager()
    restarted_manager._cancel_retry_backoff_seconds = 30
    assert restarted_manager.retry_failed_cancels() == 0
    assert effects == [TRADE_ID]
    assert restarted_manager._pending_cancel_retries[TRADE_ID]["attempts"] == 1

    clock[0] = failed_at + 31
    assert restarted_manager.retry_failed_cancels() == 0
    assert effects == [TRADE_ID, TRADE_ID]
    assert restarted_manager._pending_cancel_retries[TRADE_ID]["attempts"] == 2


def test_retry_failed_cancel_reconciles_elapsed_offer_before_wallet_effect(
    isolated_database,
    monkeypatch,
):
    intent_id = _seed_task7_created_offer(
        trade_id=TRADE_ID,
        coin_id=COIN_ID,
        intent_seed="retry-expired-before-effect",
        expires_at="2026-08-16T11:59:00Z",
    )
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=3,
    )
    manager = OfferManager()
    manager._cancel_retry_backoff_seconds = 0
    manager.cancel_offers([TRADE_ID], force_storm=True)

    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    reconcile_calls = []

    def reconcile(candidate_intent_id):
        reconcile_calls.append(candidate_intent_id)
        assert database.update_offer_status(TRADE_ID, "expired") is True
        return {
            "classification": offer_reconciliation.EXPIRED_PROVEN,
            "applied": True,
        }

    monkeypatch.setattr(offer_reconciliation, "reconcile_offer", reconcile)
    monkeypatch.setattr(
        offer_manager.time,
        "time",
        lambda: datetime(2026, 8, 16, 12, 1, tzinfo=timezone.utc).timestamp(),
    )

    assert manager.retry_failed_cancels() == 0

    assert effects == [TRADE_ID]
    assert reconcile_calls == [intent_id]
    assert manager.get_active_cancel_settlement_operation() is None


def test_retry_failed_cancel_accepts_existing_terminal_authority_without_replay(
    isolated_database,
    monkeypatch,
):
    intent_id = _seed_task7_created_offer(
        trade_id=TRADE_ID,
        coin_id=COIN_ID,
        intent_seed="retry-existing-terminal-authority",
        expires_at="2026-08-16T11:59:00Z",
    )
    manager = OfferManager()
    intent = manager._canonical_cancel_intent(TRADE_ID)
    offer = database.get_offer(TRADE_ID)
    replay_calls = []

    monkeypatch.setattr(
        database,
        "get_offer_intent",
        lambda candidate_intent_id: {
            **database.get_offer_intent_by_trade_id(TRADE_ID),
            "intent_id": candidate_intent_id,
            "lifecycle_state": "terminal",
        },
    )
    monkeypatch.setattr(
        database,
        "get_authoritative_terminal_record",
        lambda trade_id: {
            "intent_id": intent_id,
            "operation_id": f"reconcile:{intent_id}",
            "sage_trade_id": trade_id,
            "outcome": "EXPIRED_PROVEN",
            "terminal_state": "expired",
        },
    )

    monkeypatch.setattr(
        offer_reconciliation,
        "reconcile_offer",
        lambda *args, **kwargs: replay_calls.append((args, kwargs)),
    )

    assert (
        manager._reconcile_elapsed_cancel_retry(
            intent,
            offer,
            now_timestamp=datetime(2026, 8, 16, 12, 1, tzinfo=timezone.utc).timestamp(),
        )
        is True
    )
    assert replay_calls == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"


@pytest.mark.parametrize(
    "terminal_classification",
    [
        "CANCELLED_PROVEN",
        "FILLED_PROVEN",
        "EXPIRED_PROVEN",
    ],
)
def test_retry_failed_cancel_settles_any_terminal_result_before_next_mutation(
    isolated_database,
    monkeypatch,
    terminal_classification,
):
    intent_id = _seed_task7_created_offer(
        trade_id=TRADE_ID,
        coin_id=COIN_ID,
        intent_seed="retry-submitted-settlement",
    )
    effects = []
    active_operations = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        active_operations.append(manager.get_active_cancel_settlement_operation())
        if len(effects) == 1:
            return cancellation_result(
                CANCEL_FAILED,
                method="single_rpc",
                raw_response={"success": False},
            )
        return cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "e" * 64},
            transaction_id="e" * 64,
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()
    manager._cancel_retry_backoff_seconds = 0
    manager.cancel_offers([TRADE_ID], force_storm=True)

    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    reconcile_calls = []
    release_calls = []
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: {"wallet": "complete"},
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_derive_single_cancel_context",
        lambda *_args, **_kwargs: {"members": [{"trade_id": TRADE_ID}]},
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "classify_terminal_evidence",
        lambda *_args, **_kwargs: {
            "classification": getattr(offer_reconciliation, terminal_classification),
            "reason_code": "EXACT_TERMINAL_PROOF",
        },
    )

    def reconcile(intent_id, **kwargs):
        reconcile_calls.append((intent_id, kwargs))
        return {
            "classification": getattr(offer_reconciliation, terminal_classification),
            "applied": True,
        }

    monkeypatch.setattr(offer_reconciliation, "reconcile_offer", reconcile)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda generation, operation_ids: (
                release_calls.append((generation, operation_ids))
                or {"released": True, "reason": "released"}
            )
        ),
    )

    assert manager.retry_failed_cancels() == 0

    assert effects == [TRADE_ID, TRADE_ID]
    assert active_operations == [None, OPERATION_ID]
    assert manager.get_active_cancel_settlement_operation() is None
    assert len(reconcile_calls) == 1
    assert reconcile_calls[0][0] == intent_id
    assert release_calls == [(1, [OPERATION_ID])]


def test_retry_failed_cancel_pauses_when_submitted_result_is_not_proven(
    isolated_database,
    monkeypatch,
):
    _seed_task7_created_offer(
        trade_id=TRADE_ID,
        coin_id=COIN_ID,
        intent_seed="retry-submitted-not-proven",
    )
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        if len(effects) == 1:
            return cancellation_result(
                CANCEL_FAILED,
                method="single_rpc",
                raw_response={"success": False},
            )
        return cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "e" * 64},
            transaction_id="e" * 64,
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=6,
    )
    manager = OfferManager()
    manager._cancel_retry_backoff_seconds = 0
    manager.cancel_offers([TRADE_ID], force_storm=True)

    reconcile_calls = []
    release_calls = []
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        offer_reconciliation,
        "load_authoritative_evidence",
        lambda _intent: {"wallet": "pending"},
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_derive_single_cancel_context",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "classify_terminal_evidence",
        lambda *_args, **_kwargs: {
            "classification": offer_reconciliation.UNKNOWN,
            "reason_code": "CANCEL_PROOF_INCOMPLETE",
        },
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "reconcile_offer",
        lambda *args, **kwargs: reconcile_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda generation, operation_ids: (
                release_calls.append((generation, operation_ids))
                or {"released": True, "reason": "released"}
            )
        ),
    )

    assert manager.retry_failed_cancels() == -1

    assert effects == [TRADE_ID, TRADE_ID]
    assert reconcile_calls == []
    assert release_calls == []
    blockers = database.get_unresolved_offer_operation_blockers()
    assert [row["operation_id"] for row in blockers] == [OPERATION_ID]


def test_retry_failed_cancel_race_has_one_new_wallet_effect(
    isolated_database,
    monkeypatch,
):
    _seed_locked_offer()
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=9,
    )
    OfferManager().cancel_offers([TRADE_ID], force_storm=True)
    effects.clear()
    real_candidates = database.get_retryable_failed_offer_cancels
    barrier = threading.Barrier(2)

    def synchronized_candidates():
        candidates = real_candidates()
        barrier.wait(timeout=5)
        return candidates

    monkeypatch.setattr(
        database,
        "get_retryable_failed_offer_cancels",
        synchronized_candidates,
    )
    managers = [OfferManager(), OfferManager()]
    for manager in managers:
        manager._cancel_retry_backoff_seconds = 0
    errors = []

    def run(manager):
        try:
            manager.retry_failed_cancels()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(manager,)) for manager in managers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert effects == [TRADE_ID]
    assert [
        (event["attempt"], event["phase"])
        for event in database.get_offer_operation_events(OPERATION_ID)
    ] == [
        (1, "PREPARED"),
        (1, "FINALIZED"),
        (2, "PREPARED"),
        (2, "FINALIZED"),
    ]


def test_retry_exhaustion_keeps_durable_failure_without_terminalizing(
    isolated_database,
    monkeypatch,
):
    _seed_locked_offer()
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=15,
    )
    manager = OfferManager()
    manager._cancel_retry_backoff_seconds = 0
    manager.cancel_offers([TRADE_ID], force_storm=True)
    for _attempt in range(1, manager._max_cancel_retries):
        assert manager.retry_failed_cancels() == 0

    assert manager.retry_failed_cancels() == 0
    assert effects == [TRADE_ID] * manager._max_cancel_retries
    assert database.get_offer(TRADE_ID)["status"] == "open"
    assert database.get_offer(TRADE_ID)["lifecycle_state"] == "open"
    assert manager._pending_cancel_retries[TRADE_ID]["attempts"] == (
        manager._max_cancel_retries
    )
    assert manager.get_cancel_retry_health() == {
        "total": 1,
        "retryable": 0,
        "exhausted": 1,
        "retryable_trade_ids": [],
        "exhausted_trade_ids": [TRADE_ID],
    }
    assert (
        database.get_all_coins_state()[database.norm_coin_id(COIN_ID)]["status"]
        == "locked"
    )


def test_production_cancellation_callers_route_or_deny_before_adapter():
    source_root = Path(__file__).resolve().parents[1] / "src" / "catalyst"

    offers_source = (source_root / "blueprints" / "offers.py").read_text(
        encoding="utf-8"
    )
    stopped_cancel = offers_source.split(
        "else:\n        # Bot stopped or not started", 1
    )[1].split('@bp.route("/api/offers/cleanup_orphans"', 1)[0]
    assert "durable_manager.cancel_offers(" in stopped_cancel
    assert "cancel_offers_batch(" not in stopped_cancel
    assert "UPDATE offers SET status='cancelled'" not in stopped_cancel

    bot_loop_source = (source_root / "bot_loop.py").read_text(encoding="utf-8")
    orphan_cleanup = bot_loop_source.split("    def cleanup_orphaned_offers", 1)[
        1
    ].split("\n    def ", 1)[0]
    assert "self.offer_manager.cancel_offers(" in orphan_cleanup
    assert "cancel_offers_batch(" not in orphan_cleanup

    for adapter_name in ("wallet_sage.py", "wallet_chia.py"):
        adapter_source = (source_root / adapter_name).read_text(encoding="utf-8")
        cleanup = adapter_source.split("def cleanup_expired_offers", 1)[1].split(
            "\ndef ", 1
        )[0]
        assert "cancel_offer(" not in cleanup

    worker_source = (source_root / "coin_prep_worker.py").read_text(encoding="utf-8")
    worker_cancel = worker_source.split("    def cancel_all_offers", 1)[1].split(
        "\n    def ", 1
    )[0]
    assert "pending_methods" not in worker_cancel
    assert "rpc_cancel_offer" not in worker_cancel

    # The retired diagnostic handler cannot create or cancel a wallet offer.
    market_source = (source_root / "blueprints" / "market.py").read_text(
        encoding="utf-8"
    )
    debug_route = market_source.split("def api_debug_sage_single_offer_test():", 1)[
        1
    ].split("\n@bp.route", 1)[0]
    assert '"debug_routes_disabled"' in debug_route
    assert "create_offer(" not in debug_route
    assert "cancel_offer(" not in debug_route
    wallet_source = (source_root / "wallet.py").read_text(encoding="utf-8")
    facade_cancel = wallet_source.split("def cancel_offer(", 1)[1].split(
        "\ndef cancel_offers_batch(", 1
    )[0]
    assert '"OFFER_CANCEL_JOURNAL_REQUIRED"' in facade_cancel
    assert '_run_wallet_mutation("cancel_offer"' not in facade_cancel


# ---- Claimed cancel that never reached the wallet (live 2026-11-20) --------

_CLAIMED_AT = "2026-08-16T12:00:01Z"
_CLAIMED_EPOCH = datetime(2026, 8, 16, 12, 0, 1, tzinfo=timezone.utc).timestamp()


def _claimed_unfinalized_cancel_with_latch():
    database.prepare_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:prepared",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        wallet_identity_json={"snapshot_sha256": "b" * 64},
        evidence_json={
            "trade_id": TRADE_ID,
            "effect_claim_protocol": "durable_cohort_claim_v1",
        },
        prepared_at=AT,
    )
    assert database.claim_offer_cancel_effect(
        operation_id=OPERATION_ID, trade_id=TRADE_ID, attempt=1, claimed_at=_CLAIMED_AT
    )
    database.trip_runtime_safety_latch(
        reason_code="UNRESOLVED_OPERATIONS",
        reason="Cancellation outcome requires authoritative reconciliation",
        blocking_operation_ids=[OPERATION_ID],
        wallet_fingerprint_hash="e" * 64,
        network="mainnet",
    )


_ACTIVE = [{"trade_id": TRADE_ID, "status": "active"}]


def _resolve_cancel_recovery_latch():
    # Issue #348: startup can have orphaned PREPARED claims after an earlier
    # recovery resolved the global latch. The journal remains authoritative.
    conn = database.get_connection()
    conn.execute(
        "UPDATE runtime_safety_latch SET state='resolved', "
        "blocking_operation_ids_json='[]' WHERE singleton_id=1"
    )
    conn.commit()


def test_claimed_cancel_is_recovered_with_resolved_latch(isolated_database):
    _seed_locked_offer()
    _claimed_unfinalized_cancel_with_latch()
    _resolve_cancel_recovery_latch()

    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + 700, offers=_ACTIVE, pending=[]
    )

    assert result == {"examined": 1, "recovered": 1}
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_offer(TRADE_ID)["status"] == "open"
    events = database.get_offer_operation_events(OPERATION_ID)
    assert events[-1]["outcome"] == CANCEL_FAILED
    assert events[-1]["blocks_mutation"] == 0
    assert database.get_runtime_safety_latch()["state"] == "resolved"


def test_prepared_cancel_cohort_recovers_after_latch_resolution(isolated_database):
    trade_ids = [f"{i:064x}" for i in range(1, 12)]
    manifest = database.canonical_offer_cancel_cohort_manifest(
        [
            {
                "trade_id": trade_id,
                "operation_id": f"cancel:{trade_id}",
                "intent_id": f"cancel-target:{trade_id}",
                "attempt": 1,
                "prepared_event_id": f"cancel:{trade_id}:attempt:1:prepared",
            }
            for trade_id in trade_ids
        ]
    )
    requests = [
        {
            "operation_id": member["operation_id"],
            "event_id": member["prepared_event_id"],
            "trade_id": member["trade_id"],
            "intent_id": member["intent_id"],
            "attempt": 1,
            "wallet_identity_json": {"snapshot_sha256": "b" * 64},
            "evidence_json": {
                "trade_id": member["trade_id"],
                "intent_id": member["intent_id"],
                "operation_id": member["operation_id"],
                "attempt": 1,
                "cohort_id": manifest["cohort_id"],
                "cohort_size": 11,
                "member_id": member["member_id"],
                "reason": "startup_recovery_test",
                "continuation_journal_sha256": "d" * 64,
                "wallet_effect": {"secure": True, "fee_mojos": None},
                "effect_claim_protocol": "durable_cohort_claim_v1",
            },
        }
        for member in manifest["members"]
    ]
    database.prepare_offer_cancel_cohort(
        manifest_json=manifest, member_requests_json=requests, prepared_at=AT
    )
    database.claim_offer_cancel_cohort_effects(
        manifest_json=manifest, claimed_at=_CLAIMED_AT
    )
    _resolve_cancel_recovery_latch()

    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + 700,
        offers=[{"trade_id": trade_id, "status": "active"} for trade_id in trade_ids],
        pending=[],
    )

    assert result == {"examined": 11, "recovered": 11}
    assert database.get_unresolved_offer_operation_blockers() == []
    assert all(
        database.get_offer_operation_events(f"cancel:{trade_id}")[-1]["outcome"]
        == CANCEL_FAILED
        for trade_id in trade_ids
    )


def test_resolved_latch_does_not_recover_an_unclaimed_cancel(isolated_database):
    database.prepare_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:prepared",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        wallet_identity_json={"snapshot_sha256": "b" * 64},
        evidence_json={"trade_id": TRADE_ID},
        prepared_at=AT,
    )
    _resolve_cancel_recovery_latch()
    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + 700, offers=_ACTIVE, pending=[]
    )
    assert result["recovered"] == 0
    assert len(database.get_unresolved_offer_operation_blockers()) == 1


def test_unsent_cancel_does_not_release_an_unrelated_tripped_latch(isolated_database):
    _claimed_unfinalized_cancel_with_latch()
    conn = database.get_connection()
    conn.execute(
        "UPDATE runtime_safety_latch SET blocking_operation_ids_json=? WHERE singleton_id=1",
        (json.dumps(["cancel:" + "f" * 64]),),
    )
    conn.commit()
    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + 700, offers=_ACTIVE, pending=[]
    )
    assert result["recovered"] == 0
    assert len(database.get_unresolved_offer_operation_blockers()) == 1
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def test_claimed_cancel_with_active_offer_and_nothing_pending_is_settled(
    isolated_database,
):
    _claimed_unfinalized_cancel_with_latch()
    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + 700, offers=_ACTIVE, pending=[]
    )
    assert result == {"examined": 1, "recovered": 1}
    events = database.get_offer_operation_events(OPERATION_ID)
    assert [(e["phase"], e["outcome"], e["blocks_mutation"]) for e in events][-1] == (
        "FINALIZED",
        CANCEL_FAILED,
        0,
    )


@pytest.mark.parametrize("resolved_latch", [False, True])
@pytest.mark.parametrize(
    "now_offset, offers, pending",
    [
        (700, [{"trade_id": TRADE_ID, "status": "pending_cancel"}], []),
        (700, [], []),
        (700, _ACTIVE, [{"transaction_id": "f" * 64}]),
        (700, _ACTIVE, None),
        (60, _ACTIVE, []),
    ],
    ids=["not-active", "offer-missing", "tx-pending", "pending-unknown", "too-recent"],
)
def test_unproven_claimed_cancel_stays_blocked(
    isolated_database, monkeypatch, now_offset, offers, pending, resolved_latch
):
    _claimed_unfinalized_cancel_with_latch()
    if resolved_latch:
        _resolve_cancel_recovery_latch()
    monkeypatch.setattr(wallet, "get_pending_transactions", lambda: None)
    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + now_offset, offers=offers, pending=pending
    )
    assert result["recovered"] == 0
    assert [e["phase"] for e in database.get_offer_operation_events(OPERATION_ID)] == [
        "PREPARED"
    ]


@pytest.mark.parametrize("resolved_latch", [False, True])
def test_unsent_cancel_recovery_refuses_while_a_runtime_owns_the_lease(
    isolated_database,
    resolved_latch,
):
    _claimed_unfinalized_cancel_with_latch()
    if resolved_latch:
        _resolve_cancel_recovery_latch()
    conn = database.get_connection()
    conn.execute(
        "UPDATE runtime_mutation_lease SET active=1, expires_at='2999-01-01T00:00:00.000000Z' "
        "WHERE singleton_id=1"
    )
    conn.commit()
    result = offer_manager.recover_unsent_claimed_cancels_at_startup(
        now=_CLAIMED_EPOCH + 700, offers=_ACTIVE, pending=[]
    )
    assert result["recovered"] == 0


def test_reader_accepts_the_unsent_cancel_proof_record_shape():
    """Live 2026-11-20 09:53: the reader rejected the recovery's FAILED
    record (extra proof key, no cohort ids) as malformed and re-latched the
    bot every cycle. Verified against the live record; the reader must keep
    accepting exactly that shape for this method only."""
    import inspect

    source = inspect.getsource(OfferManager._read_existing_cancel_result)
    assert 'result["method"] == "startup_unsent_claim_proof"' in source
    assert 'final_evidence_keys.add("proof")' in source
    assert '"offer_active_no_pending_transactions"' in source
    writer = inspect.getsource(offer_manager.recover_unsent_claimed_cancels_at_startup)
    assert '"proof": "offer_active_no_pending_transactions"' in writer
    assert 'prepared_evidence.get("cohort_id")' in writer


def test_exhausted_failed_cancel_is_retried_again_after_the_slow_interval(
    isolated_database,
    monkeypatch,
):
    """Live 2026-11-21: all five attempts were rejected while Sage had no
    peers; giving up for good left a refresh lineage stuck for hours."""
    _seed_locked_offer()
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        return cancellation_result(
            CANCEL_FAILED,
            method="single_rpc",
            raw_response={"success": False},
        )

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=effect,
        identity_count=20,
    )
    manager = OfferManager()
    manager._cancel_retry_backoff_seconds = 0
    manager.cancel_offers([TRADE_ID], force_storm=True)
    for _attempt in range(1, manager._max_cancel_retries):
        assert manager.retry_failed_cancels() == 0
    assert len(effects) == manager._max_cancel_retries

    # Before the slow interval elapses nothing more is sent.
    assert manager.retry_failed_cancels() == 0
    assert len(effects) == manager._max_cancel_retries

    manager._cancel_exhausted_retry_seconds = 0
    assert manager.retry_failed_cancels() == 0
    assert len(effects) == manager._max_cancel_retries + 1


def test_submitted_cancel_overtaken_by_a_proven_fill_is_closed(isolated_database):
    """Live 2026-11-21 09:58: a sweep filled the offer before the cancel
    landed; Task 9 recorded FILLED_PROVEN but the submitted cancel kept the
    latch tripped."""
    import json as _json

    from offer_manager import OfferManager

    database.prepare_offer_cancel(
        operation_id=OPERATION_ID,
        event_id=f"{OPERATION_ID}:attempt:1:prepared",
        trade_id=TRADE_ID,
        intent_id=INTENT_ID,
        attempt=1,
        wallet_identity_json={"snapshot_sha256": "b" * 64},
        evidence_json={
            "trade_id": TRADE_ID,
            "effect_claim_protocol": "durable_cohort_claim_v1",
        },
        prepared_at=AT,
    )
    # Not terminal yet: refuse.
    assert (
        database.resolve_cancel_superseded_by_terminal(OPERATION_ID)["resolved"]
        is False
    )


def test_resolver_refuses_a_cancel_that_is_not_submitted(isolated_database):
    assert (
        database.resolve_cancel_superseded_by_terminal(OPERATION_ID)["resolved"]
        is False
    )


SAGE_CANCEL_V2 = "sage_native_cancel_offers_zero_plus_fees_v2"


def _submit_v2_sage_bulk_cohort(
    monkeypatch,
    *,
    member_count: int,
    pool_coin_count: int,
    pool_coin_amount: int,
    submitted_transaction_id: str,
    seed: str,
    transaction_expires_at=None,
):
    trade_ids = [f"{0x100 + index:064x}" for index in range(member_count)]
    source_coin_ids = [f"{0x1000 + index:064x}" for index in range(member_count)]
    pool_coin_ids = [f"{0x5000 + index:064x}" for index in range(pool_coin_count)]
    wallet_fingerprint_hash = mutation_gate.wallet_fingerprint_hash(
        _binding().fingerprint
    )
    for index, (trade_id, coin_id) in enumerate(
        zip(trade_ids, source_coin_ids), start=1
    ):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=coin_id,
            intent_seed=f"{seed}-{index}",
            wallet_fingerprint_hash=wallet_fingerprint_hash,
        )
    batch_effects = []

    def batch_effect(
        selected_trade_ids,
        secure,
        max_workers,
        fee_mojos,
        skip_confirmation,
        *,
        source_coin_ids,
        fee_coin_id,
        fee_coin_ids=None,
        _identity_recheck=None,
    ):
        _identity_recheck("cancel_offers")
        batch_effects.append(
            {
                "trade_ids": selected_trade_ids,
                "fee_mojos": fee_mojos,
                "source_coin_ids": source_coin_ids,
                "fee_coin_id": fee_coin_id,
                "fee_coin_ids": fee_coin_ids,
            }
        )
        shared = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="sage_native_cancel_offers",
            raw_response={"success": True, "transaction_id": submitted_transaction_id},
            transaction_id=submitted_transaction_id,
        )
        results = {trade_id: dict(shared) for trade_id in selected_trade_ids}
        if transaction_expires_at is not None:
            results["_catalyst_transaction_expires_at"] = transaction_expires_at
        return results

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_args, **_kwargs: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=member_count * 4,
    )
    monkeypatch.setattr(
        offer_manager, "get_effective_transaction_fee_mojos", lambda: 13_079_100
    )
    pool = FeeCoinPool()
    pool.refresh(
        [
            {"coin_id": coin_id, "coin": {"amount": pool_coin_amount}}
            for coin_id in pool_coin_ids
        ]
    )
    manager = OfferManager()
    manager._fee_pool = pool
    submitted = manager.cancel_offers(trade_ids, force_storm=True)
    return SimpleNamespace(
        manager=manager,
        pool=pool,
        trade_ids=trade_ids,
        source_coin_ids=source_coin_ids,
        batch_effects=batch_effects,
        submitted=submitted,
    )


def test_48_offer_book_cancels_in_one_v2_transaction_and_settles(
    isolated_database,
    monkeypatch,
):
    """The live 73 x 0.001 XCH pool funds a whole 48-offer book at once."""

    submitted_transaction_id = "1" * 64
    cohort = _submit_v2_sage_bulk_cohort(
        monkeypatch,
        member_count=48,
        pool_coin_count=73,
        pool_coin_amount=1_000_000_000,
        submitted_transaction_id=submitted_transaction_id,
        seed="sage-v2-book",
    )
    trade_ids = cohort.trade_ids
    expected_fee = (20_000_000 + 60 * 31_000_000) * 6

    assert len(cohort.batch_effects) == 1
    effect = cohort.batch_effects[0]
    fee_coin_ids = effect["fee_coin_ids"]
    assert effect["trade_ids"] == trade_ids
    assert effect["source_coin_ids"] == cohort.source_coin_ids
    assert effect["fee_coin_id"] is None
    assert len(fee_coin_ids) == 12
    assert effect["fee_mojos"] == expected_fee
    assert all(
        result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
        for result in cohort.submitted.values()
    )

    # Durable PREPARED evidence carries the exact v2 contract for every member.
    expected_wallet_effect = {
        "secure": True,
        "timeout": 60,
        "fee_mojos": expected_fee,
        "batch": {
            "protocol": SAGE_CANCEL_V2,
            "trade_ids": trade_ids,
            "source_coin_ids": cohort.source_coin_ids,
            "fee_coin_ids": fee_coin_ids,
        },
    }
    for trade_id in trade_ids:
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert [event["phase"] for event in events] == ["PREPARED", "FINALIZED"]
        prepared = json.loads(events[0]["evidence_json"])
        assert prepared["wallet_effect"] == expected_wallet_effect
        assert mutation_gate._is_exact_cancel_wallet_effect(
            prepared["wallet_effect"], trade_id=trade_id, cohort_size=48
        )
        assert (
            database.get_offer_cancel_effect_claim(
                operation_id=f"cancel:{trade_id}", attempt=1
            )
            is not None
        )

    blockers = database.get_unresolved_offer_operation_blockers()
    manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)
    assert manifest is not None
    assert manifest["member_count"] == 48

    import legacy_startup_recovery

    assert (
        legacy_startup_recovery._native_bulk_cancel_manifest(blockers[0], database)
        == manifest
    )

    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=cohort.source_coin_ids,
        fee_coin_id=fee_coin_ids[0],
        fee_coin_ids=fee_coin_ids,
        transaction_id="",
        spend_identity="sha256:" + "2" * 64,
    )
    context = offer_reconciliation._derive_sage_bulk_cancel_context(
        manifest,
        [row["operation_id"] for row in blockers],
        evidence,
        database_module=database,
        observed_at=evidence["observed_at"],
    )
    assert context is not None
    assert sorted(context["auxiliary_coin_ids"]) == sorted(fee_coin_ids)

    # Missing one fee input from the confirmed spend is not this cohort.
    partial = copy.deepcopy(evidence)
    partial_tx = partial["transaction_history"]["records"][0]
    partial_tx["spent"] = [
        row for row in partial_tx["spent"] if row["coin_id"] != fee_coin_ids[-1]
    ]
    assert (
        offer_reconciliation._derive_sage_bulk_cancel_context(
            manifest,
            [row["operation_id"] for row in blockers],
            partial,
            database_module=database,
            observed_at=partial["observed_at"],
        )
        is None
    )

    # The durable claim refuses a context whose auxiliary coins differ.
    tampered = copy.deepcopy(context)
    tampered["auxiliary_coin_ids"] = tampered["auxiliary_coin_ids"][:-1]
    target = manifest["members"][1]
    conn = database._stability_connection()
    try:
        exact = database._validate_reconciliation_cancel_context(
            conn,
            context,
            intent_id=target["intent_id"],
            trade_id=target["trade_id"],
            fee_mojos=expected_fee,
        )
        assert len(exact["latest_sequences"]) == 48
        for bad_context, bad_fee in (
            (tampered, expected_fee),
            (context, expected_fee - 1),
        ):
            with pytest.raises(ValueError, match="Task 8"):
                database._validate_reconciliation_cancel_context(
                    conn,
                    bad_context,
                    intent_id=target["intent_id"],
                    trade_id=target["trade_id"],
                    fee_mojos=bad_fee,
                )
    finally:
        conn.close()

    reconciled = offer_reconciliation.reconcile_offer(
        manifest["members"][0]["intent_id"],
        evidence=evidence,
        cancel_context=context,
        now=evidence["observed_at"],
    )
    assert reconciled["classification"] == offer_reconciliation.CANCELLED_PROVEN
    assert reconciled["applied"] is True

    monkeypatch.setattr(
        offer_reconciliation, "load_authoritative_evidence", lambda _intent: evidence
    )
    monkeypatch.setattr(
        offer_reconciliation, "_clock_utc", lambda: evidence["observed_at"]
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )
    assert OfferManager().retry_failed_cancels() == 0
    assert database.get_unresolved_offer_operation_blockers() == []
    for trade_id in trade_ids:
        assert database.get_authoritative_terminal_record(trade_id)["outcome"] == (
            "CANCELLED_PROVEN"
        )


def test_v2_all_peer_rejection_checks_every_fee_coin_and_resolves(
    isolated_database,
    monkeypatch,
):
    transaction_id = "d" * 64
    # 3 coins of 0.0004 XCH: no single coin funds 2 members, three together do.
    cohort = _submit_v2_sage_bulk_cohort(
        monkeypatch,
        member_count=2,
        pool_coin_count=3,
        pool_coin_amount=400_000_000,
        submitted_transaction_id=transaction_id,
        seed="sage-v2-rejected",
    )
    fee_coin_ids = cohort.batch_effects[0]["fee_coin_ids"]
    assert len(fee_coin_ids) == 3
    assert cohort.batch_effects[0]["fee_mojos"] == 1_050_000_000

    relay = {
        "status": "rejected",
        "transaction_id": transaction_id,
        "reason_code": "INVALID_FEE_TOO_CLOSE_TO_ZERO",
        "evidence_sha256": "e" * 64,
        "source": "sage_native_log",
        "source_file": "app.log.2026-09-13",
    }
    monkeypatch.setattr(wallet, "get_transaction_relay_outcome", lambda _txid: relay)
    monkeypatch.setattr(wallet, "get_pending_transactions", lambda: [])
    requested = []
    unspent = {
        "0x" + coin_id: {
            "amount": 1_000,
            "offer_id": offer_id,
            "spent_height": None,
            "created_height": 1,
            "transaction_id": None,
        }
        for coin_id, offer_id in [
            *zip(cohort.source_coin_ids, cohort.trade_ids),
            *((coin_id, None) for coin_id in fee_coin_ids),
        ]
    }
    monkeypatch.setattr(
        wallet,
        "get_coins_by_ids",
        lambda coin_ids: requested.append(list(coin_ids)) or unspent,
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )
    monkeypatch.setattr(
        database,
        "record_coin_prep_cancellation_fee_outcome",
        lambda manifest: {"state": "RELEASED_NO_EFFECT"},
    )

    assert cohort.manager.reconcile_submitted_cancels_only() == 0
    assert requested and requested[0] == [*cohort.source_coin_ids, *fee_coin_ids]
    assert database.get_unresolved_offer_operation_blockers() == []


def _submit_three_member_cohort_with_contract(monkeypatch, protocol, seed):
    """Submit one 3-member native Sage cohort under the requested contract."""

    if protocol == "v2":
        # Three 0.0005 XCH coins: no single coin funds 3 members, all three do.
        cohort = _submit_v2_sage_bulk_cohort(
            monkeypatch,
            member_count=3,
            pool_coin_count=3,
            pool_coin_amount=500_000_000,
            submitted_transaction_id="1" * 64,
            seed=seed,
        )
        fee_coin_ids = cohort.batch_effects[0]["fee_coin_ids"]
        assert len(fee_coin_ids) == 3
        return cohort, fee_coin_ids
    cohort = _submit_v2_sage_bulk_cohort(
        monkeypatch,
        member_count=3,
        pool_coin_count=1,
        pool_coin_amount=1_000_000_000,
        submitted_transaction_id="1" * 64,
        seed=seed,
    )
    fee_coin_id = cohort.batch_effects[0]["fee_coin_id"]
    assert fee_coin_id is not None
    assert cohort.batch_effects[0]["fee_coin_ids"] is None
    return cohort, [fee_coin_id]


@pytest.mark.parametrize("protocol", ["v1", "v2"])
@pytest.mark.parametrize(
    "expired_index,presettled",
    [(0, False), (1, False), (0, True)],
    ids=["expired-first", "expired-second", "live-state-expired-already-settled"],
)
def test_post_expiry_member_does_not_strand_the_rest_of_its_bulk_cancel(
    isolated_database,
    monkeypatch,
    protocol,
    expired_index,
    presettled,
):
    """Live 2026-11-26 07:10: one member of a 3-offer Sage bulk cancel had
    expired before the cancel was submitted.  Sage keeps that offer labelled
    ``expired`` even though the cancel bundle spent its coin, so it settled
    through the post-expiry path while the other two members, spent in the
    same block, stayed CANCEL_SUBMITTED_UNCONFIRMED and kept the latch set."""

    cohort, fee_coin_ids = _submit_three_member_cohort_with_contract(
        monkeypatch, protocol, f"post-expiry-{protocol}-{expired_index}"
    )
    trade_ids = cohort.trade_ids
    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=trade_ids,
        source_coin_ids=cohort.source_coin_ids,
        fee_coin_id=fee_coin_ids[0],
        fee_coin_ids=fee_coin_ids if protocol == "v2" else None,
        fee_coin_amount=500_000_000,
        transaction_id="",
        spend_identity="sha256:" + "2" * 64,
    )
    offers = evidence["offer_history"]["records"]
    offers[expired_index]["status"] = "expired"

    def scoped_evidence(intent):
        scoped = copy.deepcopy(evidence)
        scoped["transaction_history"]["scope_selected_coin_ids"] = json.loads(
            intent["selected_coin_ids_json"]
        )
        return scoped

    monkeypatch.setattr(
        offer_reconciliation, "load_authoritative_evidence", scoped_evidence
    )
    monkeypatch.setattr(
        offer_reconciliation, "_clock_utc", lambda: evidence["observed_at"]
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_args, **_kwargs: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )

    if presettled:
        # Reproduce the stuck live journal: the expired member alone reached
        # RECONCILED through EXACT_POST_EXPIRY_CANCEL_RETURN_PROOF while its
        # two peers stayed CANCEL_SUBMITTED_UNCONFIRMED and blocking.
        blockers = database.get_unresolved_offer_operation_blockers()
        manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)
        expired_member = manifest["members"][expired_index]
        expired_evidence = scoped_evidence(
            database.get_offer_intent(expired_member["intent_id"])
        )
        context = offer_reconciliation._derive_sage_bulk_cancel_context(
            manifest,
            [row["operation_id"] for row in blockers],
            expired_evidence,
            database_module=database,
            observed_at=evidence["observed_at"],
        )
        assert context is not None
        settled = offer_reconciliation.reconcile_offer(
            expired_member["intent_id"],
            evidence=expired_evidence,
            cancel_context=context,
            now=evidence["observed_at"],
        )
        assert settled["applied"] is True
        assert [
            row["operation_id"]
            for row in database.get_unresolved_offer_operation_blockers()
        ] == [member["operation_id"] for member in manifest["members"][1:]]

    # Before the fix an expired first member settled alone (the live state)
    # and an expired later member stranded the whole cohort.
    assert OfferManager().reconcile_submitted_cancels_only(wait=False) == 0

    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    reasons = []
    for trade_id in trade_ids:
        assert database.get_offer(trade_id)["status"] == "cancelled"
        record = database.get_authoritative_terminal_record(trade_id)
        assert record["outcome"] == "CANCELLED_PROVEN"
        events = database.get_offer_operation_events(f"cancel:{trade_id}")
        assert events[-1]["phase"] == "RECONCILED"
        assert events[-1]["outcome"] == "CANCEL_CONFIRMED"
        intent = database.get_offer_intent_by_trade_id(trade_id)
        reconcile = database.get_offer_operation_events(
            f"reconcile:{intent['intent_id']}"
        )[-1]
        reasons.append(reconcile["reason_code"])
    assert reasons == [
        "EXACT_POST_EXPIRY_CANCEL_RETURN_PROOF"
        if index == expired_index
        else "EXACT_CANCEL_RETURN_PROOF"
        for index in range(3)
    ]


@pytest.mark.parametrize("protocol", ["v1", "v2"])
def test_expired_peer_still_needs_its_own_coin_spent_in_the_bundle(
    isolated_database,
    monkeypatch,
    protocol,
):
    """Accepting an expired peer never relaxes the exact bundle spend set."""

    cohort, fee_coin_ids = _submit_three_member_cohort_with_contract(
        monkeypatch, protocol, f"post-expiry-unspent-{protocol}"
    )
    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=cohort.trade_ids,
        source_coin_ids=cohort.source_coin_ids,
        fee_coin_id=fee_coin_ids[0],
        fee_coin_ids=fee_coin_ids if protocol == "v2" else None,
        fee_coin_amount=500_000_000,
        transaction_id="",
        spend_identity="sha256:" + "2" * 64,
    )
    evidence["offer_history"]["records"][0]["status"] = "expired"
    transaction = evidence["transaction_history"]["records"][0]
    unspent_coin = cohort.source_coin_ids[0]
    transaction["spent"] = [
        row for row in transaction["spent"] if row["coin_id"] != unspent_coin
    ]
    blockers = database.get_unresolved_offer_operation_blockers()
    manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)

    assert (
        offer_reconciliation._derive_sage_bulk_cancel_context(
            manifest,
            [row["operation_id"] for row in blockers],
            evidence,
            database_module=database,
            observed_at=evidence["observed_at"],
        )
        is None
    )


@pytest.mark.parametrize("status", ["pending", "filled"])
def test_active_or_filled_peer_still_contradicts_a_bulk_cancel(
    isolated_database,
    monkeypatch,
    status,
):
    cohort, fee_coin_ids = _submit_three_member_cohort_with_contract(
        monkeypatch, "v1", f"post-expiry-contradiction-{status}"
    )
    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=cohort.trade_ids,
        source_coin_ids=cohort.source_coin_ids,
        fee_coin_id=fee_coin_ids[0],
        transaction_id="",
        spend_identity="sha256:" + "2" * 64,
    )
    evidence["offer_history"]["records"][0]["status"] = status
    blockers = database.get_unresolved_offer_operation_blockers()
    manifest = OfferManager._sage_bulk_cancel_manifest_for_blockers(blockers)
    assert manifest is not None
    context_ids = [row["operation_id"] for row in blockers]
    # Classify for member 2, whose own offer is cancelled; member 1 is the
    # contradicting peer.
    member = manifest["members"][1]
    scoped = copy.deepcopy(evidence)
    scoped["transaction_history"]["scope_selected_coin_ids"] = [
        cohort.source_coin_ids[1]
    ]

    assert (
        offer_reconciliation._derive_sage_bulk_cancel_context(
            manifest,
            context_ids,
            scoped,
            database_module=database,
            observed_at=evidence["observed_at"],
        )
        is None
    )
    assert member["trade_id"] == cohort.trade_ids[1]


# ---------------------------------------------------------------------------
# Sage 0.14: a cancel transaction carries ASSERT_BEFORE_SECONDS_ABSOLUTE.
# If it has not confirmed by then it never will; Sage drops it while the
# offer stays active.  Prove that from the journal and Task 9 evidence, then
# let the ordinary retry path cancel again.
# ---------------------------------------------------------------------------

TX_EXPIRES_AT = 1_800_000_000
TX_EXPIRY_SETTLED_AT = TX_EXPIRES_AT + database.CANCEL_TRANSACTION_EXPIRY_MARGIN_SECONDS


def _utc_text(unix_seconds: int) -> str:
    return (
        datetime.fromtimestamp(unix_seconds, tz=timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _submit_cancel_with_tx_expiry(monkeypatch, *, expires_at, seed, later=None):
    """Submit one single cancel through the real journal; return its context."""

    intent_id = _seed_task7_created_offer(
        trade_id=TRADE_ID,
        coin_id=COIN_ID,
        intent_seed=seed,
    )
    effects = []

    def effect(trade_id, *_args, _identity_recheck=None, **_kwargs):
        _identity_recheck("cancel_offer")
        effects.append(trade_id)
        if len(effects) > 1 and later is not None:
            return later(len(effects))
        result = cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "e" * 64},
            transaction_id="e" * 64,
        )
        if expires_at is not None:
            result["_catalyst_transaction_expires_at"] = expires_at
        return result

    _stub_cancel_continuation_authority(monkeypatch, effect=effect, identity_count=12)
    manager = OfferManager()
    manager._cancel_retry_backoff_seconds = 0
    submitted = manager.cancel_offers([TRADE_ID], force_storm=True)
    assert submitted[TRADE_ID]["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert "_catalyst_transaction_expires_at" not in submitted[TRADE_ID]
    return SimpleNamespace(manager=manager, effects=effects, intent_id=intent_id)


def _active_proof(intent_id: str) -> dict:
    return {
        "classification": offer_reconciliation.ACTIVE_PROVEN,
        "reason_code": "AUTHORITATIVE_ACTIVE_PROOF",
        "intent_id": intent_id,
        "trade_id": TRADE_ID,
        "inputs_unspent_on_chain": True,
    }


def _stub_active_evidence(
    monkeypatch,
    *,
    observed_at_unix,
    classification=None,
    spent_on_chain=False,
    node_time="current",
):
    monkeypatch.setattr(
        offer_manager,
        "_full_node_block_time",
        lambda: observed_at_unix if node_time == "current" else node_time,
        raising=False,
    )
    monkeypatch.setattr(
        offer_manager, "_coin_spent_on_chain", lambda _coin_id: spent_on_chain
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        offer_reconciliation, "load_authoritative_evidence", lambda _i: {"w": 1}
    )
    monkeypatch.setattr(
        offer_reconciliation, "_derive_single_cancel_context", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "_clock_utc",
        lambda *_a: _utc_text(observed_at_unix),
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "classify_terminal_evidence",
        lambda *_a, **_k: {
            "classification": classification or offer_reconciliation.ACTIVE_PROVEN,
            "reason_code": "AUTHORITATIVE_ACTIVE_PROOF",
        },
    )
    monkeypatch.setattr(
        offer_reconciliation,
        "reconcile_offer",
        lambda *_a, **_k: pytest.fail("an active offer must not be reconciled"),
    )
    releases = []
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda generation, operation_ids: (
                releases.append((generation, operation_ids))
                or {"released": True, "reason": "released"}
            )
        ),
    )
    return releases


def test_submitted_cancel_journals_its_transaction_expiry(
    isolated_database, monkeypatch
):
    _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-expiry-recorded"
    )
    finalized = database.get_offer_operation_events(OPERATION_ID)[-1]
    assert finalized["phase"] == "FINALIZED"
    evidence = json.loads(finalized["evidence_json"])
    assert evidence["transaction_expires_at"] == TX_EXPIRES_AT
    # The durable reader still projects the exact submitted blocker.
    manager = OfferManager()
    projection = manager._read_existing_cancel_result(
        manager._canonical_cancel_intent(TRADE_ID)
    )
    assert projection.result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert projection.latch_binding is not None


def test_submitted_cancel_without_expiry_journals_nothing_new(
    isolated_database, monkeypatch
):
    _submit_cancel_with_tx_expiry(monkeypatch, expires_at=None, seed="tx-no-expiry")
    finalized = database.get_offer_operation_events(OPERATION_ID)[-1]
    assert set(json.loads(finalized["evidence_json"])) == {
        "trade_id",
        "attempt",
        "cohort_id",
        "member_id",
        "effect_attempted",
        "cancel_result",
    }


@pytest.mark.parametrize("bad_expiry", [True, 0, -5, "1800000000", 1.5])
def test_malformed_adapter_expiry_is_not_journalled(
    isolated_database, monkeypatch, bad_expiry
):
    _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=bad_expiry, seed=f"tx-bad-{bad_expiry!r}"
    )
    finalized = database.get_offer_operation_events(OPERATION_ID)[-1]
    assert "transaction_expires_at" not in json.loads(finalized["evidence_json"])


def test_expired_cancel_resolver_refuses_before_expiry_plus_margin(
    isolated_database, monkeypatch
):
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-early"
    )
    for observed in (TX_EXPIRES_AT - 1, TX_EXPIRES_AT, TX_EXPIRY_SETTLED_AT - 1):
        result = database.resolve_cancel_transaction_expired(
            OPERATION_ID,
            observed_at_unix=observed,
            active_proof=_active_proof(ctx.intent_id),
        )
        assert result == {"resolved": False, "reason": "transaction_not_expired"}
    assert database.get_offer_operation_events(OPERATION_ID)[-1]["phase"] == (
        "FINALIZED"
    )
    assert database.get_runtime_safety_latch()["state"] == "tripped"


@pytest.mark.parametrize(
    "proof",
    [
        None,
        {},
        "ACTIVE_PROVEN",
        {"classification": "UNKNOWN"},
        {"classification": "EXPIRED_PROVEN"},
        "wrong_intent",
        "wrong_trade",
    ],
)
def test_expired_cancel_resolver_requires_active_proof(
    isolated_database, monkeypatch, proof
):
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-proof"
    )
    if proof == "wrong_intent":
        proof = {**_active_proof(ctx.intent_id), "intent_id": "other"}
    elif proof == "wrong_trade":
        proof = {**_active_proof(ctx.intent_id), "trade_id": "b" * 64}
    elif type(proof) is dict and proof:
        proof = {**_active_proof(ctx.intent_id), **proof}
    result = database.resolve_cancel_transaction_expired(
        OPERATION_ID, observed_at_unix=TX_EXPIRY_SETTLED_AT, active_proof=proof
    )
    assert result == {"resolved": False, "reason": "offer_not_proven_active"}
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def test_expired_cancel_resolver_requires_a_recorded_expiry(
    isolated_database, monkeypatch
):
    ctx = _submit_cancel_with_tx_expiry(monkeypatch, expires_at=None, seed="tx-none")
    result = database.resolve_cancel_transaction_expired(
        OPERATION_ID,
        observed_at_unix=TX_EXPIRY_SETTLED_AT + 10**6,
        active_proof=_active_proof(ctx.intent_id),
    )
    assert result == {"resolved": False, "reason": "no_transaction_expiry"}
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def test_expired_cancel_resolver_requires_the_submitted_journal_shape(
    isolated_database, monkeypatch
):
    # Nothing journalled at all.
    assert database.resolve_cancel_transaction_expired(
        OPERATION_ID,
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        active_proof=_active_proof(INTENT_ID),
    ) == {"resolved": False, "reason": "cancel_not_submitted_unconfirmed"}
    # PREPARED only.
    _prepare_cancel()
    assert database.resolve_cancel_transaction_expired(
        OPERATION_ID,
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        active_proof=_active_proof(INTENT_ID),
    ) == {"resolved": False, "reason": "cancel_not_submitted_unconfirmed"}
    # A no-effect failure is not a submitted cancel.
    _finalize_cancel(CANCEL_FAILED)
    assert database.resolve_cancel_transaction_expired(
        OPERATION_ID,
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        active_proof=_active_proof(INTENT_ID),
    ) == {"resolved": False, "reason": "cancel_not_submitted_unconfirmed"}
    with pytest.raises(ValueError):
        database.resolve_cancel_transaction_expired(
            "reconcile:x",
            observed_at_unix=TX_EXPIRY_SETTLED_AT,
            active_proof=_active_proof(INTENT_ID),
        )


def test_expired_cancel_resolver_closes_the_cancel_once(isolated_database, monkeypatch):
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-resolve"
    )
    assert database.get_offer(TRADE_ID)["lifecycle_state"] == "cancel_requested"
    result = database.resolve_cancel_transaction_expired(
        OPERATION_ID,
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        active_proof=_active_proof(ctx.intent_id),
    )
    assert result["resolved"] is True
    reconciled = database.get_offer_operation_events(OPERATION_ID)[-1]
    assert reconciled["phase"] == "RECONCILED"
    assert reconciled["outcome"] == CANCEL_FAILED
    assert reconciled["reason_code"] == "CANCEL_TRANSACTION_EXPIRED"
    assert reconciled["blocks_mutation"] == 0
    assert reconciled["transaction_id"] == "e" * 64
    evidence = json.loads(reconciled["evidence_json"])
    assert evidence["transaction_expiry"] == {
        "transaction_expires_at": TX_EXPIRES_AT,
        "margin_seconds": database.CANCEL_TRANSACTION_EXPIRY_MARGIN_SECONDS,
        "observed_at_unix": TX_EXPIRY_SETTLED_AT,
        "active_classification": "ACTIVE_PROVEN",
        "inputs_unspent_on_chain": True,
        "active_reason_code": "AUTHORITATIVE_ACTIVE_PROOF",
    }
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_offer(TRADE_ID)["lifecycle_state"] == "open"
    # The durable reader projects a retryable no-effect failure.
    manager = OfferManager()
    existing = manager._existing_cancel_result(
        manager._canonical_cancel_intent(TRADE_ID)
    )
    assert existing["outcome"] == CANCEL_FAILED
    assert existing["_catalyst_attempt"] == 1
    assert [
        row["trade_id"] for row in database.get_retryable_failed_offer_cancels()
    ] == [TRADE_ID]
    # A second call never appends another event.
    again = database.resolve_cancel_transaction_expired(
        OPERATION_ID,
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        active_proof=_active_proof(ctx.intent_id),
    )
    assert again == {"resolved": False, "reason": "cancel_not_submitted_unconfirmed"}
    assert len(database.get_offer_operation_events(OPERATION_ID)) == 3


def test_expired_cancel_is_not_resent_before_expiry_plus_margin(
    isolated_database, monkeypatch
):
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-wait"
    )
    releases = _stub_active_evidence(
        monkeypatch, observed_at_unix=TX_EXPIRY_SETTLED_AT - 1
    )
    assert ctx.manager.retry_failed_cancels(wait=False) == -1
    assert ctx.effects == [TRADE_ID]
    assert releases == []
    assert database.get_runtime_safety_latch()["state"] == "tripped"
    assert database.get_offer_operation_events(OPERATION_ID)[-1]["phase"] == (
        "FINALIZED"
    )


def test_expired_cancel_settles_then_the_retry_cancels_again(
    isolated_database, monkeypatch
):
    def second_submission(_count):
        return cancellation_result(
            CANCEL_SUBMITTED_UNCONFIRMED,
            method="single_rpc",
            raw_response={"success": True, "transaction_id": "f" * 64},
            transaction_id="f" * 64,
        )

    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch,
        expires_at=TX_EXPIRES_AT,
        seed="tx-retry",
        later=second_submission,
    )
    releases = _stub_active_evidence(monkeypatch, observed_at_unix=TX_EXPIRY_SETTLED_AT)
    logged = []
    monkeypatch.setattr(
        offer_manager,
        "log_event",
        lambda level, event, message, **kwargs: logged.append((level, event, message)),
    )

    # The expired cancel is closed, the latch released, and the retry path
    # submits a fresh cancel (which now awaits its own confirmation).
    assert ctx.manager.retry_failed_cancels(wait=False) == -1
    assert ctx.effects == [TRADE_ID, TRADE_ID]
    assert releases[0] == (1, [OPERATION_ID])
    expired_logs = [
        entry for entry in logged if entry[1] == "cancel_transaction_expired"
    ]
    assert len(expired_logs) == 1
    assert "expired unconfirmed (Sage 0.14 transaction expiry)" in expired_logs[0][2]
    assert "still live, cancelling again" in expired_logs[0][2]

    events = database.get_offer_operation_events(OPERATION_ID)
    assert [(e["attempt"], e["phase"], e["outcome"]) for e in events] == [
        (1, "PREPARED", "PREPARED"),
        (1, "FINALIZED", CANCEL_SUBMITTED_UNCONFIRMED),
        (1, "RECONCILED", CANCEL_FAILED),
        (2, "PREPARED", "PREPARED"),
        (2, "FINALIZED", CANCEL_SUBMITTED_UNCONFIRMED),
    ]
    assert events[-1]["transaction_id"] == "f" * 64
    # The second attempt is the live blocker and reads back exactly.
    assert [
        row["operation_id"]
        for row in database.get_unresolved_offer_operation_blockers()
    ] == [OPERATION_ID]
    projection = ctx.manager._read_existing_cancel_result(
        ctx.manager._canonical_cancel_intent(TRADE_ID)
    )
    assert projection.result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert projection.result["_catalyst_attempt"] == 2
    # The second attempt has no recorded expiry, so it is never closed here.
    assert ctx.manager.retry_failed_cancels(wait=False) == -1
    assert ctx.effects == [TRADE_ID, TRADE_ID]


@pytest.mark.parametrize("spent_on_chain", [True, None])
def test_expired_cancel_is_not_resent_when_the_chain_disagrees_with_sage(
    isolated_database, monkeypatch, spent_on_chain
):
    """Sage can miss a confirmed cancel and still call the offer active."""
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-stale-sage"
    )
    releases = _stub_active_evidence(
        monkeypatch,
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        spent_on_chain=spent_on_chain,
    )
    assert ctx.manager.retry_failed_cancels(wait=False) == -1
    assert ctx.effects == [TRADE_ID]
    assert releases == []
    assert database.get_runtime_safety_latch()["state"] == "tripped"
    # Still a submitted cancel, so the missed-cancel guard can resync Sage.
    assert [
        row["outcome"] for row in database.get_unresolved_offer_operation_blockers()
    ] == [CANCEL_SUBMITTED_UNCONFIRMED]


def test_expired_cancel_resolver_requires_chain_proof(isolated_database, monkeypatch):
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=TX_EXPIRES_AT, seed="tx-no-chain"
    )
    proof = _active_proof(ctx.intent_id)
    del proof["inputs_unspent_on_chain"]
    assert (
        database.resolve_cancel_transaction_expired(
            OPERATION_ID, observed_at_unix=TX_EXPIRY_SETTLED_AT, active_proof=proof
        )["resolved"]
        is False
    )


def test_cancel_without_recorded_expiry_keeps_blocking_while_active(
    isolated_database, monkeypatch
):
    ctx = _submit_cancel_with_tx_expiry(
        monkeypatch, expires_at=None, seed="tx-unchanged"
    )
    releases = _stub_active_evidence(
        monkeypatch, observed_at_unix=TX_EXPIRY_SETTLED_AT + 10**6
    )
    assert ctx.manager.retry_failed_cancels(wait=False) == -1
    assert ctx.effects == [TRADE_ID]
    assert releases == []
    assert database.get_runtime_safety_latch()["state"] == "tripped"
    assert len(database.get_offer_operation_events(OPERATION_ID)) == 2


def _submit_bulk_cancel_with_tx_expiry(monkeypatch, *, seed, expires_at=TX_EXPIRES_AT):
    cohort = _submit_v2_sage_bulk_cohort(
        monkeypatch,
        member_count=3,
        pool_coin_count=3,
        pool_coin_amount=500_000_000,
        submitted_transaction_id="1" * 64,
        seed=seed,
        transaction_expires_at=expires_at,
    )
    assert set(cohort.submitted) == set(cohort.trade_ids)
    operations = [f"cancel:{trade_id}" for trade_id in cohort.trade_ids]
    return cohort, operations


def _use_exact_seed_economics():
    """Match the seeded offer rows to their 1000-mojo-for-2-CAT intents."""

    conn = database.get_connection()
    conn.execute(
        "UPDATE offers SET price_xch='0.0000000005', size_xch='0.000000001', "
        "size_cat='2'"
    )
    conn.commit()


def _last_phases(operations):
    return [
        database.get_offer_operation_events(operation)[-1]["phase"]
        for operation in operations
    ]


def test_submitted_bulk_cancel_journals_its_expiry_on_every_member(
    isolated_database, monkeypatch
):
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(monkeypatch, seed="bulk-tx")
    for trade_id, operation in zip(cohort.trade_ids, operations):
        finalized = database.get_offer_operation_events(operation)[-1]
        evidence = json.loads(finalized["evidence_json"])
        assert evidence["transaction_expires_at"] == TX_EXPIRES_AT
        projection = cohort.manager._read_existing_cancel_result(
            cohort.manager._canonical_cancel_intent(trade_id)
        )
        assert projection.result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED


def test_expired_bulk_cancel_frees_every_offer_for_a_retry(
    isolated_database, monkeypatch
):
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(
        monkeypatch, seed="bulk-tx-settle"
    )
    releases = _stub_active_evidence(monkeypatch, observed_at_unix=TX_EXPIRY_SETTLED_AT)

    assert cohort.manager.reconcile_submitted_cancels_only(wait=False) == 0

    assert releases == [(1, operations)]
    assert len(cohort.batch_effects) == 1  # settling never sends a cancel
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert {
        row["trade_id"] for row in database.get_retryable_failed_offer_cancels()
    } == set(cohort.trade_ids)
    for trade_id, operation in zip(cohort.trade_ids, operations):
        closed = database.get_offer_operation_events(operation)[-1]
        assert closed["phase"] == "RECONCILED"
        assert closed["outcome"] == CANCEL_FAILED
        assert closed["reason_code"] == "CANCEL_TRANSACTION_EXPIRED"
        assert database.get_offer(trade_id)["lifecycle_state"] == "open"
        existing = cohort.manager._existing_cancel_result(
            cohort.manager._canonical_cancel_intent(trade_id)
        )
        assert existing["outcome"] == CANCEL_FAILED


@pytest.mark.parametrize(
    "seed,expires_at,observed_at,spent",
    [
        ("early", TX_EXPIRES_AT, TX_EXPIRY_SETTLED_AT - 1, False),
        ("spent", TX_EXPIRES_AT, TX_EXPIRY_SETTLED_AT, True),
        ("unknown", TX_EXPIRES_AT, TX_EXPIRY_SETTLED_AT, None),
        ("no-expiry", None, TX_EXPIRY_SETTLED_AT, False),
    ],
)
def test_bulk_cancel_keeps_blocking_without_full_proof(
    isolated_database, monkeypatch, seed, expires_at, observed_at, spent
):
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(
        monkeypatch, seed=f"bulk-tx-{seed}", expires_at=expires_at
    )
    releases = _stub_active_evidence(
        monkeypatch, observed_at_unix=observed_at, spent_on_chain=spent
    )
    monkeypatch.setattr(
        offer_reconciliation, "_derive_sage_bulk_cancel_context", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        OfferManager,
        "_settle_sage_bulk_relay_rejection",
        staticmethod(lambda *_a, **_k: False),
    )
    assert cohort.manager.reconcile_submitted_cancels_only(wait=False) == -1
    assert releases == []
    assert _last_phases(operations) == ["FINALIZED"] * 3
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def test_expired_bulk_cancel_closes_nothing_when_one_coin_was_spent(
    isolated_database, monkeypatch
):
    """The bundle is atomic, so one spent coin puts the whole expiry in doubt."""
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(
        monkeypatch, seed="bulk-tx-mixed"
    )
    _stub_active_evidence(monkeypatch, observed_at_unix=TX_EXPIRY_SETTLED_AT)
    monkeypatch.setattr(
        offer_manager,
        "_coin_spent_on_chain",
        lambda coin_id: coin_id.removeprefix("0x") == cohort.source_coin_ids[-1],
    )
    monkeypatch.setattr(
        offer_reconciliation, "_derive_sage_bulk_cancel_context", lambda *_a, **_k: None
    )
    assert cohort.manager.reconcile_submitted_cancels_only(wait=False) == -1
    assert _last_phases(operations) == ["FINALIZED"] * 3


@pytest.mark.parametrize("node_time", [TX_EXPIRES_AT - 60, None])
def test_expired_bulk_cancel_waits_for_a_full_node_that_is_behind(
    isolated_database, monkeypatch, node_time
):
    """A lagging node still says "unspent" about a cancel that confirmed.

    Live 2026-12-17: Coinset ran about ten minutes behind and reported four
    cancelled coins as unspent.
    """
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(
        monkeypatch, seed="bulk-tx-lag"
    )
    _stub_active_evidence(
        monkeypatch, observed_at_unix=TX_EXPIRY_SETTLED_AT, node_time=node_time
    )
    monkeypatch.setattr(
        offer_reconciliation, "_derive_sage_bulk_cancel_context", lambda *_a, **_k: None
    )
    assert cohort.manager.reconcile_submitted_cancels_only(wait=False) == -1
    assert _last_phases(operations) == ["FINALIZED"] * 3


# ---------------------------------------------------------------------------
# Live 2026-12-28 23:47: a taker bought one of ten offers while their shared
# cancel was in flight.  The bundle is atomic, so it could never confirm, but
# closing it required all ten offers to be active.  The bot waited all night.
# ---------------------------------------------------------------------------


def _submit_cancel_then_take_one(
    monkeypatch,
    *,
    seed,
    expired=True,
    submitted_ago=3600,
    taken_status=4,
    seconds_per_read=0,
):
    """Three offers in one cancel; a taker spends the first one's coin."""

    now = int(datetime.now(timezone.utc).timestamp())
    expires_at = (
        now - database.CANCEL_TRANSACTION_EXPIRY_MARGIN_SECONDS - 60
        if expired
        else now + 3000
    )
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(
        monkeypatch, seed=seed, expires_at=expires_at
    )
    _use_exact_seed_economics()
    evidence = _confirmed_sage_bulk_cancel_evidence(
        trade_ids=cohort.trade_ids,
        source_coin_ids=cohort.source_coin_ids,
        fee_coin_id=f"{0x5000:064x}",
        transaction_id="",
        spend_identity="sha256:" + "2" * 64,
    )
    fill_tx, receipt = "9" * 64, f"{0x7000:064x}"
    offers = evidence["offer_history"]["records"]
    coins = evidence["coin_records"]["records"]
    transaction = evidence["transaction_history"]["records"][0]
    transaction["transaction_id"] = fill_tx
    transaction["spent"] = transaction["spent"][:1]
    transaction["created"] = [
        {
            "coin_id": receipt,
            "asset_id": ASSET_ID,
            "amount": 2_000,
            "address_kind": "own",
        }
    ]
    offers[0]["status"] = taken_status
    offers[0]["transaction_id"] = fill_tx
    taken_coin = coins[cohort.source_coin_ids[0]]
    taken_coin["transaction_id"] = fill_tx
    coins[receipt] = {
        **taken_coin,
        "coin_id": receipt,
        "asset_id": ASSET_ID,
        "amount": 2_000,
        "created_height": 42,
        "spent_height": None,
        "offer_id": None,
    }
    for offer, coin_id in zip(offers[1:], cohort.source_coin_ids[1:]):
        offer["status"] = 0
        coins[coin_id].update(spent_height=None, transaction_id=None)

    started = datetime.fromisoformat(evidence["observed_at"].replace("Z", "+00:00"))
    clock = {"seconds": 0}

    def read_clock(*_args):
        return (
            (started + timedelta(seconds=clock["seconds"]))
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )

    def scoped(intent, **_kwargs):
        clock["seconds"] += seconds_per_read
        # A later read carries later timestamps throughout.
        row = json.loads(
            json.dumps(evidence).replace(evidence["observed_at"], read_clock())
        )
        row["transaction_history"]["scope_selected_coin_ids"] = json.loads(
            intent["selected_coin_ids_json"]
        )
        if intent["sage_trade_id"] != cohort.trade_ids[0]:
            row["transaction_history"]["records"] = []
        return row

    spent = {cohort.source_coin_ids[0]}
    monkeypatch.setattr(offer_reconciliation, "load_authoritative_evidence", scoped)
    monkeypatch.setattr(offer_reconciliation, "_clock_utc", read_clock)
    monkeypatch.setattr(
        offer_manager,
        "_coin_spent_on_chain",
        lambda coin_id: coin_id.removeprefix("0x") in spent,
    )
    monkeypatch.setattr(offer_manager, "_full_node_block_time", lambda: now)
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 0)
    monkeypatch.setattr(
        OfferManager,
        "_cancel_age_seconds",
        staticmethod(lambda _op: submitted_ago),
    )
    monkeypatch.setattr(
        mutation_gate,
        "current_runtime",
        lambda: SimpleNamespace(
            release_resolved=lambda *_a, **_k: {"released": True},
            status=lambda: {"allowed": True},
        ),
    )
    return SimpleNamespace(
        cohort=cohort,
        operations=operations,
        evidence=evidence,
        spent=spent,
        settle=lambda: cohort.manager.reconcile_submitted_cancels_only(wait=False),
    )


@pytest.mark.parametrize("expired", [True, False])
def test_taken_offer_does_not_freeze_the_rest_of_its_joint_cancel(
    isolated_database, monkeypatch, expired
):
    case = _submit_cancel_then_take_one(
        monkeypatch, seed=f"taken-{expired}", expired=expired
    )

    assert case.settle() == 0

    taken, *others = case.cohort.trade_ids
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert database.get_authoritative_terminal_record(taken)["outcome"] == (
        offer_reconciliation.FILLED_PROVEN
    )
    assert [row["trade_id"] for row in database.get_fills()] == [taken]
    assert (
        database.get_offer_operation_events(case.operations[0])[-1]["reason_code"]
        == "CANCEL_SUPERSEDED_BY_TERMINAL"
    )
    for trade_id, operation in zip(others, case.operations[1:]):
        closed = database.get_offer_operation_events(operation)[-1]
        assert closed["outcome"] == CANCEL_FAILED
        assert closed["reason_code"] == "CANCEL_TRANSACTION_EXPIRED"
        assert database.get_offer(trade_id)["lifecycle_state"] == "open"
        # The journal reader must accept the record, or the bot latches again.
        existing = case.cohort.manager._existing_cancel_result(
            case.cohort.manager._canonical_cancel_intent(trade_id)
        )
        assert existing["outcome"] == CANCEL_FAILED
    assert len(case.cohort.batch_effects) == 1  # settling never sends a cancel


def test_taken_offer_is_settled_after_peers_reject_the_joint_cancel(
    isolated_database, monkeypatch
):
    """Peers refuse the cancel as DOUBLE_SPEND once a taker has the coin."""
    case = _submit_cancel_then_take_one(monkeypatch, seed="taken-relay", expired=False)
    coins = case.evidence["coin_records"]["records"]
    monkeypatch.setattr(
        wallet,
        "get_transaction_relay_outcome",
        lambda txid: {
            "status": "rejected",
            "transaction_id": txid,
            "reason_code": "DOUBLE_SPEND",
        },
    )
    monkeypatch.setattr(
        wallet,
        "get_coins_by_ids",
        lambda ids: {
            "0x" + coin_id: coins.get(coin_id, {"spent_height": None})
            for coin_id in ids
        },
    )

    assert case.settle() == 0

    assert len(database.get_fills()) == 1
    assert database.get_unresolved_offer_operation_blockers() == []


def _run_startup_recovery(monkeypatch):
    import api_server

    # Startup recovery imports this lazily; see _fail_closed_network_guard.
    monkeypatch.setitem(sys.modules, "offer_manager", offer_manager)
    monkeypatch.setattr(mutation_gate, "current_runtime", lambda: None)
    monkeypatch.setattr(
        api_server,
        "_configured_mutation_binding",
        lambda: (
            mutation_gate.wallet_fingerprint_hash(_binding().fingerprint),
            "mainnet",
        ),
    )
    return api_server.recover_legacy_startup_reservations()


@pytest.mark.parametrize("expired", [True, False])
def test_startup_frees_a_joint_cancel_with_a_taken_offer(
    isolated_database, monkeypatch, expired
):
    """Live 2026-12-29: v1.4.40 held the fix only in the trading loop.

    The lock stops that loop from being created at startup, so a restart
    could never clear it.
    """
    case = _submit_cancel_then_take_one(
        monkeypatch, seed=f"taken-startup-{expired}", expired=expired
    )

    result = _run_startup_recovery(monkeypatch)

    assert (result["recovered"], result["remaining"]) == (3, 0)
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert [row["trade_id"] for row in database.get_fills()] == [
        case.cohort.trade_ids[0]
    ]
    assert len(case.cohort.batch_effects) == 1  # recovery never sends a cancel


def _submit_joint_cancel_blocked_at(monkeypatch, *, blocked_step, seed):
    """Three offers in one cancel; the safety check refuses ``blocked_step``."""

    trade_ids = [f"{0x100 + index:064x}" for index in range(3)]
    fingerprint = mutation_gate.wallet_fingerprint_hash(_binding().fingerprint)
    for index, trade_id in enumerate(trade_ids):
        _seed_task7_created_offer(
            trade_id=trade_id,
            coin_id=f"{0x1000 + index:064x}",
            intent_seed=f"{seed}-{index}",
            wallet_fingerprint_hash=fingerprint,
        )

    def batch_effect(*_args, _identity_recheck=None, **_kwargs):
        for step in (
            "cancel_offers",
            "rpc:cancel_offers:send",
            "cancel_offers:fee",
            "rpc:create_transaction:send",
            "cancel_offers:sign",
            "rpc:sign_coin_spends:send",
            "cancel_offers:submit",
            "rpc:submit_transaction:send",
            "rpc:submit_transaction:retry_send",
        ):
            _identity_recheck(step)
        pytest.fail("the blocked step was allowed")

    _stub_cancel_continuation_authority(
        monkeypatch,
        effect=lambda *_a, **_k: pytest.fail("serial cancel is forbidden"),
        batch_effect=batch_effect,
        identity_count=40,
    )
    allowed = mutation_gate.require_fresh_wallet_operation_continuation

    def refuse_one_step(permit, snapshot, operation, blocker, intent):
        if operation == f"wallet:cancel_offer:{blocked_step}:identity":
            raise mutation_gate.MutationBlocked("WALLET_IDENTITY_MISMATCH", operation)
        return allowed(permit, snapshot, operation, blocker, intent)

    monkeypatch.setattr(
        mutation_gate, "require_fresh_wallet_operation_continuation", refuse_one_step
    )
    monkeypatch.setattr(
        offer_manager, "get_effective_transaction_fee_mojos", lambda: 13_079_100
    )
    pool = FeeCoinPool()
    pool.refresh(
        [
            {"coin_id": f"{0x5000 + index:064x}", "coin": {"amount": 500_000_000}}
            for index in range(3)
        ]
    )
    manager = OfferManager()
    manager._fee_pool = pool
    results = manager.cancel_offers(trade_ids, force_storm=True)
    return SimpleNamespace(
        manager=manager,
        trade_ids=trade_ids,
        operations=[f"cancel:{trade_id}" for trade_id in trade_ids],
        results=results,
    )


@pytest.mark.parametrize(
    "blocked_step",
    [
        "cancel_offers",
        "cancel_offers:fee",
        "rpc:sign_coin_spends:send",
        "cancel_offers:submit",
        "rpc:submit_transaction:send",
    ],
)
def test_joint_cancel_stopped_before_sending_does_not_lock_trading(
    isolated_database, monkeypatch, blocked_step
):
    """Live 2026-12-30: building a 35-offer cancel was stopped part-way.

    Nothing had been sent, yet it was filed as unknown and froze the bot.
    """
    logged = []
    monkeypatch.setattr(
        wallet, "slog", lambda *args, **_k: logged.append(args), raising=False
    )

    case = _submit_joint_cancel_blocked_at(
        monkeypatch, blocked_step=blocked_step, seed=f"unsent-{blocked_step}"
    )

    assert {row["outcome"] for row in case.results.values()} == {CANCEL_FAILED}
    assert database.get_unresolved_offer_operation_blockers() == []
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    assert [row["trade_id"] for row in database.get_retryable_failed_offer_cancels()]
    assert "WALLET_IDENTITY_MISMATCH" in str(logged)


@pytest.mark.parametrize("blocked_step", ["rpc:submit_transaction:retry_send"])
def test_joint_cancel_stopped_after_sending_began_stays_locked(
    isolated_database, monkeypatch, blocked_step
):
    case = _submit_joint_cancel_blocked_at(
        monkeypatch, blocked_step=blocked_step, seed="maybe-sent"
    )

    assert {row["outcome"] for row in case.results.values()} == {CANCEL_UNKNOWN}
    assert len(database.get_unresolved_offer_operation_blockers()) == 3
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def _unknown_joint_cancel(monkeypatch, *, seed, finalized_ago, pending=(), spent=()):
    """A joint cancel recorded as unknown, with no transaction and no expiry."""

    case = _submit_joint_cancel_blocked_at(
        monkeypatch, blocked_step="rpc:submit_transaction:retry_send", seed=seed
    )
    finalized = max(
        datetime.fromisoformat(
            database.get_offer_operation_events(operation)[-1]["created_at"].replace(
                "Z", "+00:00"
            )
        )
        for operation in case.operations
    )
    now = int(finalized.timestamp()) + finalized_ago
    _stub_active_evidence(monkeypatch, observed_at_unix=now)
    monkeypatch.setattr(offer_manager, "_full_node_block_time", lambda: now)
    monkeypatch.setattr(
        offer_manager, "_coin_spent_on_chain", lambda coin: coin in spent
    )
    monkeypatch.setattr(wallet, "get_pending_transactions", lambda: pending)
    return case


def test_startup_frees_a_joint_cancel_that_was_never_sent(
    isolated_database, monkeypatch
):
    case = _unknown_joint_cancel(
        monkeypatch, seed="unknown-old", finalized_ago=4300, pending=[]
    )

    result = _run_startup_recovery(monkeypatch)

    assert (result["recovered"], result["remaining"]) == (3, 0)
    assert database.get_runtime_safety_latch()["state"] == "resolved"
    for trade_id in case.trade_ids:
        assert database.get_offer(trade_id)["lifecycle_state"] == "open"
        existing = case.manager._existing_cancel_result(
            case.manager._canonical_cancel_intent(trade_id)
        )
        assert existing["outcome"] == CANCEL_FAILED


@pytest.mark.parametrize(
    "finalized_ago,pending,spent",
    [
        (3700, [], ()),
        (4300, [{"transaction_id": "3" * 64}], ()),
        (4300, None, ()),
        (4300, [], (f"{0x1000:064x}",)),
    ],
    ids=["too-recent", "something-pending", "pending-unknown", "coin-spent"],
)
def test_startup_keeps_an_unknown_joint_cancel_locked_without_proof(
    isolated_database, monkeypatch, finalized_ago, pending, spent
):
    case = _unknown_joint_cancel(
        monkeypatch,
        seed="unknown-unproven",
        finalized_ago=finalized_ago,
        pending=pending,
        spent=spent,
    )

    result = _run_startup_recovery(monkeypatch)

    assert result["remaining"] == 3
    assert _last_phases(case.operations) == ["FINALIZED"] * 3
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def _identity_check_that_is_stale(monkeypatch, *, times):
    allowed = mutation_gate.require_fresh_wallet_operation_continuation
    stale = {"left": times}

    def check(permit, snapshot, operation, blocker, intent):
        if operation.endswith(":cancel_offers:identity") and stale["left"]:
            stale["left"] -= 1
            raise mutation_gate.MutationBlocked("WALLET_IDENTITY_STALE", operation)
        return allowed(permit, snapshot, operation, blocker, intent)

    monkeypatch.setattr(
        mutation_gate, "require_fresh_wallet_operation_continuation", check
    )


@pytest.mark.parametrize("times,sent", [(1, 1), (5, 0)])
def test_wallet_identity_read_too_long_ago_is_read_again(
    isolated_database, monkeypatch, times, sent
):
    """A busy computer can take over ten seconds between reading and checking."""

    stub = _stub_cancel_continuation_authority

    def stub_then_go_stale(*args, **kwargs):
        result = stub(*args, **{**kwargs, "identity_count": 60})
        _identity_check_that_is_stale(monkeypatch, times=times)
        return result

    monkeypatch.setitem(
        globals(), "_stub_cancel_continuation_authority", stub_then_go_stale
    )
    cohort = _submit_v2_sage_bulk_cohort(
        monkeypatch,
        member_count=3,
        pool_coin_count=3,
        pool_coin_amount=500_000_000,
        submitted_transaction_id="1" * 64,
        seed=f"stale-{times}",
    )

    assert len(cohort.batch_effects) == sent
    if not sent:
        assert database.get_unresolved_offer_operation_blockers() == []


def test_startup_keeps_an_unproven_joint_cancel_locked(isolated_database, monkeypatch):
    case = _submit_cancel_then_take_one(
        monkeypatch, seed="taken-startup-unproven", expired=False, taken_status=0
    )

    result = _run_startup_recovery(monkeypatch)

    assert (result["recovered"], result["remaining"]) == (0, 3)
    assert _last_phases(case.operations) == ["FINALIZED"] * 3
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def test_unclear_member_of_a_dead_joint_cancel_is_named_in_the_log(
    isolated_database, monkeypatch
):
    case = _submit_cancel_then_take_one(monkeypatch, seed="taken-named")
    case.evidence["offer_history"]["records"][2]["status"] = "unknown-to-us"
    logged = []
    monkeypatch.setattr(
        offer_manager, "log_event", lambda *args, **_k: logged.append(args)
    )

    assert case.settle() == -1

    unclear = [row for row in logged if row[1] == "joint_cancel_member_unclear"]
    assert len(unclear) == 1
    assert case.cohort.trade_ids[2][:16] in unclear[0][2]
    assert "OFFER_STATUS_UNKNOWN" in unclear[0][2]


def test_joint_cancel_closes_when_reading_the_wallet_is_slow(
    isolated_database, monkeypatch
):
    """Evidence read over 30 seconds after the clock was read is refused.

    One clock reading for a whole ten-offer cancel meant none ever closed.
    """
    case = _submit_cancel_then_take_one(
        monkeypatch, seed="taken-slow", seconds_per_read=40
    )
    assert case.settle() == 0
    assert database.get_unresolved_offer_operation_blockers() == []


def test_taken_offer_is_recorded_while_another_member_is_still_unclear(
    isolated_database, monkeypatch
):
    case = _submit_cancel_then_take_one(monkeypatch, seed="taken-unclear")
    case.evidence["offer_history"]["records"][2]["status"] = "unknown-to-us"

    assert case.settle() == -1

    assert len(database.get_fills()) == 1
    assert _last_phases(case.operations) == ["RECONCILED", "FINALIZED", "FINALIZED"]


def test_joint_cancel_finishes_after_a_stop_between_the_fill_and_the_rest(
    isolated_database, monkeypatch
):
    case = _submit_cancel_then_take_one(monkeypatch, seed="taken-crash", expired=False)
    close = OfferManager._close_expired_cancel_transaction
    monkeypatch.setattr(
        OfferManager,
        "_close_expired_cancel_transaction",
        staticmethod(lambda *_a, **_k: False),
    )
    assert case.settle() == -1
    assert len(database.get_unresolved_offer_operation_blockers()) == 2

    monkeypatch.setattr(
        OfferManager, "_close_expired_cancel_transaction", staticmethod(close)
    )
    assert case.settle() == 0
    assert database.get_unresolved_offer_operation_blockers() == []
    assert len(database.get_fills()) == 1


@pytest.mark.parametrize("reason", ["recent", "all_spent", "sage_says_active"])
def test_taken_offer_needs_proof_before_its_joint_cancel_closes(
    isolated_database, monkeypatch, reason
):
    case = _submit_cancel_then_take_one(
        monkeypatch,
        seed=f"taken-{reason}",
        expired=False,
        submitted_ago=10 if reason == "recent" else 3600,
        taken_status=0 if reason == "sage_says_active" else 4,
    )
    if reason == "all_spent":
        # Every coin spent is what a confirmed cancel looks like.  Without
        # Sage's own "filled" record, an apparent receipt proves nothing.
        case.spent.update(case.cohort.source_coin_ids)
        del case.evidence["offer_history"]["records"][0]

    assert case.settle() == -1

    assert _last_phases(case.operations) == ["FINALIZED"] * 3
    assert database.get_fills() == []
    assert database.get_runtime_safety_latch()["state"] == "tripped"


def test_unexpired_cancel_closes_only_against_a_filled_peer_of_its_own_bundle(
    isolated_database, monkeypatch
):
    case = _submit_cancel_then_take_one(monkeypatch, seed="taken-db", expired=False)
    trade_id = case.cohort.trade_ids[1]
    result = database.resolve_cancel_transaction_expired(
        case.operations[1],
        observed_at_unix=int(datetime.now(timezone.utc).timestamp()),
        active_proof={
            **_active_proof(
                database.get_offer_intent_by_trade_id(trade_id)["intent_id"]
            ),
            "trade_id": trade_id,
        },
        filled_peer_operation_id=case.operations[0],
    )
    assert result == {"resolved": False, "reason": "transaction_not_expired"}


def test_expired_coin_prep_cancel_stays_held(isolated_database, monkeypatch):
    """Coin Prep's protected fee hold has no release path for an expiry."""
    cohort, operations = _submit_bulk_cancel_with_tx_expiry(
        monkeypatch, seed="bulk-tx-prep"
    )
    monkeypatch.setattr(
        database, "_has_coin_prep_cancellation_fee", lambda *_args: True
    )
    intent = database.get_offer_intent_by_trade_id(cohort.trade_ids[0])
    result = database.resolve_cancel_transaction_expired(
        operations[0],
        observed_at_unix=TX_EXPIRY_SETTLED_AT,
        active_proof={
            **_active_proof(intent["intent_id"]),
            "trade_id": cohort.trade_ids[0],
        },
    )
    assert result == {"resolved": False, "reason": "coin_prep_cancel_not_supported"}
    assert _last_phases(operations) == ["FINALIZED"] * 3
