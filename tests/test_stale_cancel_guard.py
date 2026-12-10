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
