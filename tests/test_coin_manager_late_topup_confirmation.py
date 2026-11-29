"""A submitted top-up whose block lands after the in-line wait still resolves.

Live 2026-11-26 13:57: a 14-input XCH misfit absorb confirmed on chain about
three minutes after submit.  The in-line wait had already given up, nothing
re-checked it, and the safety latch refused every later wallet effect until a
restart.
"""

from __future__ import annotations

import json

import pytest

import coin_manager
import database

PRE_A = "aa" * 32
PRE_B = "bb" * 32
SOURCE = "cc" * 32
OUTPUT = "dd" * 32
UNRELATED = "ee" * 32
OP_ID = "coin-prep:" + "f" * 64


def _operation(purpose: str = "top_up") -> dict:
    return {
        "operation_id": OP_ID,
        "operation_kind": "combine",
        "purpose": purpose,
        "source_coin_ids_json": json.dumps([SOURCE]),
        "target_contract_json": json.dumps(
            {
                "wallet_type": "xch",
                "outputs": [
                    {"output_index": 0, "amount_mojos": 1759, "purpose": "top_up"}
                ],
            }
        ),
        "prepared_evidence_json": json.dumps(
            {"pre_view_coin_ids": [PRE_A, PRE_B, SOURCE]}
        ),
    }


@pytest.fixture
def manager(monkeypatch):
    events = []
    monkeypatch.setattr(
        coin_manager,
        "log_event",
        lambda level, event, message, data=None: events.append(event),
    )
    m = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    m.events = events
    m.confirm_calls = []
    m.confirm_result = True
    m.owned = {
        "0x" + PRE_A: 10,
        "0x" + PRE_B: 20,
        "0x" + OUTPUT: 1759,
        # Fill change that arrived after the merge: must not block the proof.
        "0x" + UNRELATED: 555,
    }
    monkeypatch.setattr(m, "_get_owned_coin_amount_map", lambda *a, **k: dict(m.owned))

    def confirm(receipt, *, owned_map):
        m.confirm_calls.append((receipt.operation["operation_id"], owned_map))
        return m.confirm_result

    monkeypatch.setattr(m, "_confirm_runtime_topup_prep", confirm)
    monkeypatch.setattr(m, "_remember_absorbed_output_coins", lambda *a: None)
    return m


def _pending(monkeypatch, operation):
    monkeypatch.setattr(
        database,
        "get_submitted_coin_prep_awaiting_confirmation",
        lambda: [{"operation_id": operation["operation_id"]}],
    )
    monkeypatch.setattr(
        database, "get_coin_prep_operation_for_observation", lambda _op: operation
    )


def test_late_confirmation_resolves_and_ignores_unrelated_new_coins(
    manager, monkeypatch
):
    _pending(monkeypatch, _operation())

    assert manager._resolve_late_runtime_topups() is True

    [(op_id, owned_map)] = manager.confirm_calls
    assert op_id == OP_ID
    assert owned_map == {
        "0x" + PRE_A: 10,
        "0x" + PRE_B: 20,
        "0x" + OUTPUT: 1759,
    }
    assert "topup_late_confirmation_resolved" in manager.events


def test_unproven_top_up_defers_and_logs_once(manager, monkeypatch):
    _pending(monkeypatch, _operation())
    manager.confirm_result = False

    assert manager._resolve_late_runtime_topups() is False
    assert manager._resolve_late_runtime_topups() is False

    assert manager.events.count("topup_late_confirmation_pending") == 1


def test_other_pending_coin_prep_defers_without_runtime_proof(manager, monkeypatch):
    _pending(monkeypatch, _operation(purpose="replacement"))

    assert manager._resolve_late_runtime_topups() is False
    assert manager.confirm_calls == []


def test_nothing_pending_lets_the_cycle_run(manager, monkeypatch):
    monkeypatch.setattr(
        database, "get_submitted_coin_prep_awaiting_confirmation", lambda: []
    )

    assert manager._resolve_late_runtime_topups() is True
    assert manager.confirm_calls == []


def test_replacement_split_this_process_submitted_is_resolved(manager, monkeypatch):
    # Live 2026-11-27 13:23: runtime top-up splits are journaled with purpose
    # "replacement"; the late pass skipped them and the bot stayed read-only.
    operation = _operation(purpose="replacement")
    operation["operation_kind"] = "split"
    _pending(monkeypatch, operation)
    monkeypatch.setattr(coin_manager, "_RUNTIME_TOPUP_OPERATION_IDS", {OP_ID})

    assert manager._resolve_late_runtime_topups() is True
    [(op_id, _owned)] = manager.confirm_calls
    assert op_id == OP_ID
    assert "topup_late_confirmation_resolved" in manager.events


def test_prepared_runtime_topup_is_remembered(monkeypatch):
    monkeypatch.setattr(coin_manager, "_RUNTIME_TOPUP_OPERATION_IDS", set())
    coin_manager._remember_runtime_topup_operation(OP_ID)
    coin_manager._remember_runtime_topup_operation(None)

    assert coin_manager._is_runtime_topup_operation(OP_ID) is True
    assert coin_manager._RUNTIME_TOPUP_OPERATION_IDS == {OP_ID}


def test_narrowing_drops_unrelated_new_coins(manager):
    narrowed = manager._narrow_runtime_topup_owned_map(_operation(), manager.owned)

    assert "0x" + UNRELATED not in narrowed
    assert narrowed["0x" + OUTPUT] == 1759


def _idle(manager, monkeypatch, *, busy=False):
    monkeypatch.setenv("WALLET_TYPE", "sage")
    monkeypatch.setattr(manager, "is_busy", lambda: busy)


def test_fee_coin_split_is_settled_by_the_bot_loop_without_a_new_top_up(
    manager, monkeypatch
):
    """Live v1.4.10, 2026-11-29: a fee-coin split submitted at 16:34 confirmed
    at 16:36, no later top-up ran, and the record stayed SUBMITTED_UNKNOWN until
    the first refill at 19:55 switched the bot to read-only."""
    operation = _operation(purpose="fee_reserve")
    operation["operation_kind"] = "split"
    _pending(monkeypatch, operation)
    monkeypatch.setattr(coin_manager, "_RUNTIME_TOPUP_OPERATION_IDS", {OP_ID})
    _idle(manager, monkeypatch)

    assert manager.resolve_submitted_topups_when_idle() is True
    [(op_id, _owned)] = manager.confirm_calls
    assert op_id == OP_ID
    assert "topup_late_confirmation_resolved" in manager.events


def test_bot_loop_settlement_waits_while_the_worker_is_busy(manager, monkeypatch):
    _pending(monkeypatch, _operation())
    _idle(manager, monkeypatch, busy=True)

    assert manager.resolve_submitted_topups_when_idle() is True
    assert manager.confirm_calls == []


def test_bot_loop_settlement_is_a_no_op_with_nothing_submitted(manager, monkeypatch):
    monkeypatch.setattr(
        database, "get_submitted_coin_prep_awaiting_confirmation", lambda: []
    )
    _idle(manager, monkeypatch)
    monkeypatch.setattr(
        manager,
        "_resolve_late_runtime_topups",
        lambda: pytest.fail("must not reach the wallet with nothing submitted"),
    )

    assert manager.resolve_submitted_topups_when_idle() is True


def test_coin_health_step_settles_before_the_effect_gate():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "src" / "catalyst" / "bot_loop.py"
    ).read_text(encoding="utf-8")
    start = source.index("    def _handle_coins(")
    body = source[start : source.index("\n    def ", start + 10)]
    assert body.index("resolve_submitted_topups_when_idle()") < body.index(
        '_enter_runtime_effect_phase("coin_prep")'
    )
