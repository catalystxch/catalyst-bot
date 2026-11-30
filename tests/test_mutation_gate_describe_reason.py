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
