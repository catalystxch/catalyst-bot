"""A cancel awaiting on-chain proof must not stop the bot between cycles.

Live 2026-11-18 21:52: cycle #0 trimmed an offer, the cancel returned
CANCEL_SUBMITTED_UNCONFIRMED, and a UI write a few seconds later was refused
by the gate. With no settlement worker active, the stop handler stopped the
bot instead of letting the next cycle settle the cancel proof-only.
"""

from __future__ import annotations

import json

import bot_loop
import database

CANCEL_A = "cancel:" + "a" * 64
CANCEL_B = "cancel:" + "b" * 64


def _loop():
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop._running = True

    class _Manager:
        @staticmethod
        def get_active_cancel_settlement_operation():
            return None

    loop.offer_manager = _Manager()
    return loop


def _patch(monkeypatch, *, latched, blockers, reason="UNRESOLVED_OPERATIONS"):
    monkeypatch.setattr(
        database,
        "get_runtime_safety_latch",
        lambda: {
            "state": "tripped",
            "generation": 20,
            "reason_code": reason,
            "blocking_operation_ids_json": json.dumps(latched),
        },
    )
    monkeypatch.setattr(
        database, "get_unresolved_offer_operation_blockers", lambda: blockers
    )


def test_submitted_cancel_awaiting_proof_defers_stop(monkeypatch):
    _patch(
        monkeypatch,
        latched=[CANCEL_A],
        blockers=[{"operation_id": CANCEL_A, "outcome": "CANCEL_SUBMITTED_UNCONFIRMED"}],
    )
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is True


def test_unknown_cancel_outcome_still_stops(monkeypatch):
    _patch(
        monkeypatch,
        latched=[CANCEL_A],
        blockers=[{"operation_id": CANCEL_A, "outcome": "CANCEL_UNKNOWN"}],
    )
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is False


def test_non_cancel_blocker_still_stops(monkeypatch):
    create_op = "create:" + "c" * 64
    _patch(
        monkeypatch,
        latched=[CANCEL_A, create_op],
        blockers=[
            {"operation_id": CANCEL_A, "outcome": "CANCEL_SUBMITTED_UNCONFIRMED"},
            {"operation_id": create_op, "outcome": "SUBMITTED_UNCONFIRMED"},
        ],
    )
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is False


def test_latched_blocker_outside_awaiting_set_still_stops(monkeypatch):
    _patch(
        monkeypatch,
        latched=[CANCEL_A, CANCEL_B],
        blockers=[{"operation_id": CANCEL_A, "outcome": "CANCEL_SUBMITTED_UNCONFIRMED"}],
    )
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is False


def test_other_latch_reasons_still_stop(monkeypatch):
    _patch(
        monkeypatch,
        latched=[CANCEL_A],
        blockers=[{"operation_id": CANCEL_A, "outcome": "CANCEL_SUBMITTED_UNCONFIRMED"}],
        reason="INVALID_LINEAGE",
    )
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is False


def test_confirmed_cancel_still_latched_keeps_the_bot_running(monkeypatch):
    """Live 2026-11-19 11:44: the cancel was confirmed at 11:43:28 but the
    latch stayed tripped with no journal blocker, and the bot was stopped."""
    _patch(monkeypatch, latched=[CANCEL_A], blockers=[])
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is True


def test_non_cancel_latched_with_no_blockers_still_stops(monkeypatch):
    _patch(monkeypatch, latched=["create:" + "c" * 64], blockers=[])
    assert _loop().can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS") is False


class _Runtime:
    def __init__(self, released):
        self.released = released
        self.calls = []

    def release_resolved(self, generation, operation_ids):
        self.calls.append((generation, list(operation_ids)))
        return {"released": self.released}


def _manager_with(monkeypatch, latch, runtime):
    import mutation_gate
    from offer_manager import OfferManager

    monkeypatch.setattr(database, "get_runtime_safety_latch", lambda: latch)
    monkeypatch.setattr(database, "get_unresolved_offer_operation_blockers", lambda: [])
    monkeypatch.setattr(mutation_gate, "current_runtime", lambda: runtime)
    return OfferManager.__new__(OfferManager)


def test_resolved_cancel_latch_is_released_in_the_loop(monkeypatch):
    runtime = _Runtime(True)
    latch = {
        "state": "tripped",
        "generation": 163,
        "reason_code": "UNRESOLVED_OPERATIONS",
        "blocking_operation_ids_json": json.dumps([CANCEL_A]),
    }
    manager = _manager_with(monkeypatch, latch, runtime)
    assert manager.reconcile_submitted_cancels_only() == 0
    assert runtime.calls == [(163, [CANCEL_A])]


def test_latch_stays_closed_when_the_gate_refuses_release(monkeypatch):
    runtime = _Runtime(False)
    latch = {
        "state": "tripped",
        "generation": 163,
        "reason_code": "UNRESOLVED_OPERATIONS",
        "blocking_operation_ids_json": json.dumps([CANCEL_A]),
    }
    manager = _manager_with(monkeypatch, latch, runtime)
    assert manager.reconcile_submitted_cancels_only() == -1


def test_other_latch_reasons_are_not_released_here(monkeypatch):
    runtime = _Runtime(True)
    latch = {
        "state": "tripped",
        "generation": 9,
        "reason_code": "INVALID_LINEAGE",
        "blocking_operation_ids_json": json.dumps([CANCEL_A]),
    }
    manager = _manager_with(monkeypatch, latch, runtime)
    assert manager.reconcile_submitted_cancels_only() == 0
    assert runtime.calls == []


def test_no_latch_means_nothing_to_settle(monkeypatch):
    runtime = _Runtime(True)
    manager = _manager_with(monkeypatch, {"state": "resolved"}, runtime)
    assert manager.reconcile_submitted_cancels_only() == 0
    assert runtime.calls == []


def test_cycle_cancel_settlement_checks_once_without_sleeping(monkeypatch):
    """Live 2026-11-20: each cycle blocked up to CANCEL_MAX_WAIT_SECS (90s),
    twice, while a cancel confirmed on chain, so cycles took 100-180s."""
    import offer_manager
    import offer_reconciliation
    from offer_manager import OfferManager

    intent = offer_manager._CanonicalOfferCancelIntent(
        trade_id="a" * 64, intent_id="intent-a", operation_id=CANCEL_A
    )
    monkeypatch.setattr(
        database,
        "get_runtime_safety_latch",
        lambda: {"state": "tripped", "generation": 5},
    )
    monkeypatch.setattr(
        database,
        "get_unresolved_offer_operation_blockers",
        lambda: [{"operation_id": intent.operation_id}],
    )
    checks = []

    def unproven(_intent_id):
        checks.append(1)
        raise RuntimeError("evidence not yet confirmed")

    monkeypatch.setattr(database, "get_offer_intent", unproven)
    monkeypatch.setattr(
        offer_manager.time,
        "sleep",
        lambda _s: (_ for _ in ()).throw(AssertionError("cycle must not sleep")),
    )
    monkeypatch.setattr(offer_manager.cfg, "CANCEL_MAX_WAIT_SECS", 90)

    assert OfferManager._settle_submitted_cancel(intent, wait=False) is False
    assert checks == [1]


def test_bot_loop_uses_non_blocking_cancel_settlement():
    import inspect

    source = inspect.getsource(bot_loop.BotLoop)
    assert "retry_failed_cancels(wait=False)" in source
    assert "reconcile_submitted_cancels_only(\n                wait=False" in source


def _coin_latch(monkeypatch, latched, pending, reason="COIN_PREP_EFFECT_UNKNOWN"):
    monkeypatch.setattr(
        database,
        "get_runtime_safety_latch",
        lambda: {
            "state": "tripped",
            "reason_code": reason,
            "blocking_operation_ids_json": json.dumps(latched),
        },
    )
    monkeypatch.setattr(
        database, "get_submitted_coin_prep_awaiting_confirmation", lambda: pending
    )


def _pending(op="coin-prep:" + "1" * 64, claim="2" * 64, **overrides):
    from datetime import datetime, timezone

    row = {
        "operation_id": op,
        "claim_token": claim,
        "outcome": "SUBMITTED_UNKNOWN",
        "finalized_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "dispatch_outcome": "SUBMITTED",
        "dispatch_count": 1,
        "resolution_outcome": "SUBMITTED",
    }
    row.update(overrides)
    return row


def test_sent_coin_split_waits_instead_of_stopping(monkeypatch):
    """Live 2026-11-21 15:38: a submitted top-up split stopped the bot."""
    row = _pending()
    _coin_latch(monkeypatch, [row["operation_id"], "wallet-effect:" + row["claim_token"]], [row])
    assert _loop().can_defer_mutation_safety_stop("COIN_PREP_EFFECT_UNKNOWN") is True


def test_unsent_or_old_coin_action_still_stops(monkeypatch):
    for row in (
        _pending(dispatch_outcome="PREPARED"),
        _pending(resolution_outcome=None),
        _pending(finalized_at="2020-01-01T00:00:00Z"),
    ):
        _coin_latch(monkeypatch, [row["operation_id"]], [row])
        assert _loop().can_defer_mutation_safety_stop("COIN_PREP_EFFECT_UNKNOWN") is False


def test_coin_latch_naming_something_else_still_stops(monkeypatch):
    row = _pending()
    _coin_latch(monkeypatch, [row["operation_id"], "create:" + "3" * 64], [row])
    assert _loop().can_defer_mutation_safety_stop("COIN_PREP_EFFECT_UNKNOWN") is False
