"""The bot loop re-proves a latched offer reconciliation (live 2026-11-30).

A fill checked at 22:16:11 while Sage was unsynced latched
FILL_PROOF_INCOMPLETE. The received MZ arrived at 22:17:17, but every cycle
ended in cancel settlement before fill detection, so nothing re-checked it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import database
from bot_loop import BotLoop

RECONCILE = "reconcile:" + "c" * 64


def _latch(monkeypatch, ops, code="FILL_PROOF_INCOMPLETE"):
    monkeypatch.setattr(
        database,
        "get_runtime_safety_latch",
        lambda: {
            "state": "tripped",
            "reason_code": code,
            "blocking_operation_ids_json": __import__("json").dumps(ops),
        },
    )


def _loop():
    return BotLoop.__new__(BotLoop)


def test_latched_fill_is_re_proven_by_the_bot_loop(monkeypatch):
    _latch(monkeypatch, [RECONCILE])
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "api_server",
        SimpleNamespace(
            recover_legacy_startup_reservations=lambda: (
                calls.append("recover") or {"recovered": 1, "remaining": 0}
            )
        ),
    )
    loop = _loop()

    loop._retry_latched_offer_reconciliations()
    loop._retry_latched_offer_reconciliations()  # rate-limited within 30s

    assert calls == ["recover"]


def test_no_retry_when_the_latch_names_no_reconciliation(monkeypatch):
    _latch(monkeypatch, ["cancel:" + "d" * 64], code="CANCEL_UNKNOWN")
    monkeypatch.setitem(
        sys.modules,
        "api_server",
        SimpleNamespace(
            recover_legacy_startup_reservations=lambda: (_ for _ in ()).throw(
                AssertionError("must not run")
            )
        ),
    )

    _loop()._retry_latched_offer_reconciliations()


def test_retry_runs_before_cancel_settlement_ends_the_cycle():
    source = (
        Path(__file__).resolve().parents[1] / "src" / "catalyst" / "bot_loop.py"
    ).read_text(encoding="utf-8")
    retry = source.index("self._retry_latched_offer_reconciliations()")
    settle = source.index("reconcile_submitted_cancels_only(", retry - 2000)
    assert retry < settle


def test_deferral_log_names_the_real_latch_reason(monkeypatch):
    _latch(monkeypatch, [RECONCILE])

    summary = BotLoop._safety_latch_summary()

    assert "FILL_PROOF_INCOMPLETE" in summary
    assert "cancel" not in summary.lower()


def test_retry_time_counts_toward_the_proof_duration_allowance():
    """Codex review on #287: the continuity check after proof-only work must
    include the reconciliation retry's own duration."""
    source = (
        Path(__file__).resolve().parents[1] / "src" / "catalyst" / "bot_loop.py"
    ).read_text(encoding="utf-8")
    retry = source.index("self._retry_latched_offer_reconciliations()")
    started = source.rindex(
        "proof_started = self._runtime_recovery_monotonic()", 0, retry
    )
    assert retry - started < 200
