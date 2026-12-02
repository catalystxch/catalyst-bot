"""A Sage wallet switch is reported unhealthy, not "recovered".

Live 2026-12-01 11:27:53: the operator switched Sage to fingerprint
1628395015. The bot detected it and paused, but the health monitor logged
"Sage wallet recovered" because Sage was answering and synced.
"""

from pathlib import Path

from bot_loop import BotLoop

SYNCED = {
    "status": "ok",
    "healthy": False,
    "wallet": {"reachable": True, "sync_state": "synced"},
}


def _loop(mismatch):
    loop = BotLoop.__new__(BotLoop)
    loop._sage_fp_mismatch_active = mismatch
    return loop


def test_synced_sage_on_the_bot_wallet_is_healthy():
    status, healthy, wrong = _loop(False)._effective_wallet_health(SYNCED, "sage")
    assert healthy is True and wrong is False and status == "ok"


def test_synced_sage_on_another_wallet_is_unhealthy():
    status, healthy, wrong = _loop(True)._effective_wallet_health(SYNCED, "sage")
    assert healthy is False and wrong is True and status == "wrong_wallet"


def test_unreachable_sage_is_unhealthy():
    health = {"status": "down", "wallet": {"reachable": False, "sync_state": ""}}
    _, healthy, _ = _loop(False)._effective_wallet_health(health, "sage")
    assert healthy is False


def test_chia_wallet_ignores_the_sage_switch_flag():
    health = {"status": "ok", "healthy": True, "wallet": {}}
    _, healthy, wrong = _loop(True)._effective_wallet_health(health, "chia")
    assert healthy is True and wrong is False


def test_unhealthy_reason_names_the_wallet_switch():
    source = (
        Path(__file__).resolve().parents[1] / "src" / "catalyst" / "bot_loop.py"
    ).read_text(encoding="utf-8")
    start = source.index("reasons = []", source.index("def _health_monitor_thread"))
    assert "different wallet" in source[start : start + 600]


def test_sync_badge_shows_wrong_wallet():
    gui = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )
    start = gui.index("function updateSyncIndicator")
    body = gui[start : start + 4000]
    assert "status === 'wrong_wallet'" in body
    assert "'Wrong wallet'" in body
