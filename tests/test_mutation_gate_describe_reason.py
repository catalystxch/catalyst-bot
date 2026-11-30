"""Refresh-deferral logs name the real gate reason (live 2026-11-30).

Every refresh at 05:31-05:48 was refused with WALLET_IDENTITY_UNAVAILABLE
but logged "while a submitted cancel awaits confirmation".
"""

from pathlib import Path

import mutation_gate


def test_describe_reason_uses_the_plain_description():
    assert (
        mutation_gate.describe_reason(
            "WALLET_IDENTITY_UNAVAILABLE:wallet:cancel_offer:continuation"
        )
        == "Fresh wallet identity is unavailable"
    )


def test_describe_reason_falls_back_to_the_code():
    assert mutation_gate.describe_reason("SOMETHING_NEW") == "SOMETHING_NEW"
    assert mutation_gate.describe_reason(None) == "unknown reason"


def test_refresh_deferral_log_does_not_claim_a_pending_cancel():
    source = (
        Path(__file__).resolve().parents[1] / "src" / "catalyst" / "bot_loop.py"
    ).read_text(encoding="utf-8")
    start = source.index('"step7_refresh_deferred"')
    block = source[start : start + 400]
    assert "awaits confirmation" not in block
    assert "describe_reason(exc.reason_code)" in block


def test_expiry_refresh_sees_offers_the_wallet_holds_open_past_expiry():
    """Codex review on #286: classification closes a past-expiry offer by
    local time, so the refresh must read the wallet's own status."""
    import time

    from bot_loop import BotLoop

    past = int(time.time()) - 60
    open_buys = [{"trade_id": "live"}]
    closed = [
        # Sage still reports it open; only local time closed it.
        {"trade_id": "stranded", "status": "PENDING_ACCEPT", "max_time": past},
        {"trade_id": "cancelled", "status": "CANCELLED", "max_time": past},
        {"trade_id": "done", "status": 4},
    ]

    ids = BotLoop._wallet_open_ids_ignoring_expiry(open_buys, [], closed)

    assert ids == {"live", "stranded"}
