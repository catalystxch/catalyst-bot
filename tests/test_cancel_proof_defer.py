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
