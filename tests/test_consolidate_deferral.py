"""A combine refused only because a cancel is confirming is a wait, not a fault."""

import bot_loop
import coin_manager


def test_combine_refused_while_a_cancel_confirms_is_logged_as_a_deferral(monkeypatch):
    # Live 2026-11-25 20:13 and 20:22: a top-up pool rebuild tried to combine
    # coins while an old offer's cancel was confirming. The safety gate
    # refused it as designed, but it was logged as a WARNING each time.
    monkeypatch.setattr(
        bot_loop.BotLoop, "_only_submitted_cancels_await_proof",
        staticmethod(lambda: True),
    )
    level, event, _msg = coin_manager._combine_failure_log(
        "XCH-extreme",
        {"success": False, "error": "Wallet mutation blocked by identity safety check",
         "reason": "MUTATION_GATE_SAFETY_STOP"},
    )

    assert level == "info"
    assert event == "consolidate_xch-extreme_deferred"


def test_combine_refused_for_another_safety_reason_still_warns(monkeypatch):
    monkeypatch.setattr(
        bot_loop.BotLoop, "_only_submitted_cancels_await_proof",
        staticmethod(lambda: False),
    )
    level, event, msg = coin_manager._combine_failure_log(
        "XCH-extreme",
        {"success": False, "error": "Wallet mutation blocked by identity safety check",
         "reason": "WALLET_IDENTITY_MALFORMED"},
    )

    assert level == "warning"
    assert event == "consolidate_xch-extreme_fail"
    assert "WALLET_IDENTITY_MALFORMED" in msg


def test_an_ordinary_combine_failure_still_warns():
    level, event, _msg = coin_manager._combine_failure_log(
        "CAT-mid", {"success": False, "error": "insufficient funds"}
    )

    assert (level, event) == ("warning", "consolidate_cat-mid_fail")
