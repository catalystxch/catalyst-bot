"""A cancel the chain confirmed but Sage never recorded must be reported.

Live 2026-12-10 14:42-15:13: Sage kept 8 of 13 spent offer coins as unspent,
so the bot paused for 30 minutes without saying why.
"""

import json
import types
from datetime import datetime, timezone

import stale_cancel_guard as guard

COIN_A = "aa" * 32
COIN_B = "bb" * 32
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc).timestamp()


def _blocker(intent_id, minutes_ago, outcome="CANCEL_SUBMITTED_UNCONFIRMED"):
    submitted = datetime.fromtimestamp(NOW - minutes_ago * 60, tz=timezone.utc)
    return {
        "operation_id": "cancel:" + intent_id * 64,
        "intent_id": intent_id,
        "outcome": outcome,
        "created_at": submitted.isoformat().replace("+00:00", "Z"),
    }


INTENTS = {
    "1": {"selected_coin_ids_json": json.dumps([COIN_A])},
    "2": {"selected_coin_ids_json": json.dumps(["0x" + COIN_B])},
}


def _lookup(spent):
    calls = []

    def lookup(coin_id):
        calls.append(coin_id)
        height = spent.get(coin_id.removeprefix("0x"))
        if height is None:
            return None
        return {"spent_block_index": height}

    return lookup, calls


def _check(blockers, spent):
    lookup, calls = _lookup(spent)
    finding = guard.chain_confirmed_stale_cancel(
        blockers, get_intent=INTENTS.get, coin_lookup=lookup, now=NOW
    )
    return finding, calls


def test_confirmed_on_chain_but_unproven_cancel_is_reported():
    finding, calls = _check(
        [_blocker("1", 20), _blocker("2", 20)],
        {COIN_A: 9693366, COIN_B: 9693366},
    )
    assert finding == {
        "operation_count": 2,
        "coin_count": 2,
        "spent_heights": [9693366],
        "waiting_seconds": 1200,
    }
    assert calls == ["0x" + COIN_A, "0x" + COIN_B]


def test_cancel_inside_normal_confirmation_window_is_not_checked():
    finding, calls = _check([_blocker("1", 2)], {COIN_A: 9693366})
    assert finding is None
    assert calls == []


def test_coin_still_unspent_on_chain_is_not_reported():
    finding, _ = _check(
        [_blocker("1", 20), _blocker("2", 20)], {COIN_A: 9693366, COIN_B: 0}
    )
    assert finding is None


def test_full_node_without_an_answer_is_not_reported():
    finding, _ = _check([_blocker("1", 20), _blocker("2", 20)], {COIN_A: 9693366})
    assert finding is None


def test_non_cancel_blockers_are_left_alone():
    finding, calls = _check([_blocker("1", 20, outcome="PREPARED")], {COIN_A: 9693366})
    assert finding is None
    assert calls == []


def test_no_blockers_means_nothing_to_report():
    assert _check([], {})[0] is None


class _Loop:
    _warn = __import__("bot_loop").BotLoop._warn_if_sage_missed_confirmed_cancel
    _clear = __import__("bot_loop").BotLoop._clear_sage_missed_cancel_alert
    _warn_if_cancel_is_overdue = __import__(
        "bot_loop"
    ).BotLoop._warn_if_cancel_is_overdue
    _auto_resync_sage_for_missed_cancel = __import__(
        "bot_loop"
    ).BotLoop._auto_resync_sage_for_missed_cancel
    _SAGE_AUTO_RESYNC_MIN_INTERVAL_SECS = 900

    def __init__(self, lookup):
        self.coinset_client = types.SimpleNamespace(get_coin_by_name=lookup)
        self.alerts = []
        self.cleared = []

    def _emit_alert(self, alert_id, severity, title, message, **_):
        self.alerts.append((alert_id, severity, title, message))

    def _clear_alert(self, alert_id):
        self.cleared.append(alert_id)


def test_bot_loop_raises_then_clears_the_sage_out_of_sync_alert(monkeypatch):
    import bot_loop

    lookup, _ = _lookup({COIN_A: 9693366})
    loop = _Loop(lookup)
    monkeypatch.setattr(
        bot_loop.database,
        "get_unresolved_offer_operation_blockers",
        lambda: [_blocker("1", 20)],
    )
    monkeypatch.setattr(bot_loop.database, "get_offer_intent", INTENTS.get)
    monkeypatch.setattr(bot_loop.time, "time", lambda: NOW)
    monkeypatch.setattr(bot_loop, "log_event", lambda *a, **k: None)
    import wallet

    monkeypatch.setattr(
        wallet, "resync_sage_wallet_without_deletes", lambda: {"success": True}
    )

    loop._warn()
    assert len(loop.alerts) == 1
    alert_id, severity, title, message = loop.alerts[0]
    assert (alert_id, severity, title) == (
        "sage_missed_cancel",
        "warning",
        "Sage is out of sync",
    )
    assert "Resync" in message and "9693366" in message

    loop._warn()  # rate-limited: no repeat inside the check interval
    assert len(loop.alerts) == 1

    loop._clear()
    loop._clear()  # only clears once
    assert loop.cleared == ["sage_missed_cancel"]


def test_bot_loop_says_so_when_a_cancel_pauses_trading_for_long(monkeypatch):
    """Live 2026-12-28: trading was paused all night with nothing on screen."""
    import bot_loop

    waited = {"minutes": 19}
    now = {"value": NOW}
    lookup, _ = _lookup({COIN_A: 0})  # not confirmed, so not a Sage problem
    loop = _Loop(lookup)
    monkeypatch.setattr(
        bot_loop.database,
        "get_unresolved_offer_operation_blockers",
        lambda: [_blocker("1", waited["minutes"])],
    )
    monkeypatch.setattr(bot_loop.database, "get_offer_intent", INTENTS.get)
    monkeypatch.setattr(bot_loop.time, "time", lambda: now["value"])
    events = []
    monkeypatch.setattr(bot_loop, "log_event", lambda *a, **_k: events.append(a[:2]))

    loop._warn()
    assert loop.alerts == []

    waited["minutes"], now["value"] = 21, NOW + 121
    loop._warn()
    waited["minutes"], now["value"] = 24, NOW + 242
    loop._warn()  # raised once, not every check
    assert [alert[:3] for alert in loop.alerts] == [
        ("cancel_overdue", "warning", "Trading is paused")
    ]
    assert events.count(("warning", "cancel_confirmation_overdue")) == 1

    loop._clear()
    loop._clear()
    assert loop.cleared == ["cancel_overdue"]


def _resync_setup(monkeypatch, result, *, enabled=True):
    import bot_loop
    import wallet

    calls = []
    events = []

    def fake_resync():
        calls.append(1)
        return result

    monkeypatch.setattr(wallet, "resync_sage_wallet_without_deletes", fake_resync)
    monkeypatch.setattr(
        bot_loop, "log_event", lambda lvl, ev, msg, *a, **k: events.append((lvl, ev))
    )
    monkeypatch.setattr(
        bot_loop.cfg, "SAGE_AUTO_RESYNC_ON_MISSED_CANCEL", enabled, raising=False
    )
    lookup, _ = _lookup({COIN_A: 9693366})
    return _Loop(lookup), calls, events


def test_missed_cancel_resyncs_sage_at_most_every_15_minutes(monkeypatch):
    """Live 2026-12-11: trading paused until Sage was resynced by hand."""
    loop, calls, events = _resync_setup(monkeypatch, {"success": True})
    assert loop._auto_resync_sage_for_missed_cancel(NOW) is True
    assert loop._auto_resync_sage_for_missed_cancel(NOW + 600) is False
    assert loop._auto_resync_sage_for_missed_cancel(NOW + 901) is True
    assert len(calls) == 2
    assert ("info", "sage_auto_resync") in events


def test_failed_resync_tells_user_to_resync_by_hand(monkeypatch):
    loop, calls, events = _resync_setup(
        monkeypatch, {"success": False, "reason": "WALLET_IDENTITY_MISMATCH"}
    )
    assert loop._auto_resync_sage_for_missed_cancel(NOW) is False
    assert ("warning", "sage_auto_resync_failed") in events


def test_auto_resync_can_be_turned_off(monkeypatch):
    loop, calls, _events = _resync_setup(monkeypatch, {"success": True}, enabled=False)
    assert loop._auto_resync_sage_for_missed_cancel(NOW) is False
    assert calls == []
