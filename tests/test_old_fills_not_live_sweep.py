"""Trades taken while CATalyst was stopped must not count as a live sweep.

Live 2027-01-02: 10 buys taken on 31 Dec were recorded by Coin Prep two days
later. The sweep built from them was dated by its processing time, so after
Start the buy side was paused, scored 100/100 toxic and throttled.
"""

from datetime import datetime, timedelta, timezone

import pytest

import bot_loop
import database

EVENT_ID = "c" * 64


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _effect(now, trade_ids=("t1", "t2", "t3")):
    return {
        "event_id": EVENT_ID,
        "effect_at": _iso(now),
        "protected_sides": [
            {
                "side": "buy",
                "fill_count": 3,
                "expires_at": _iso(now + timedelta(seconds=90)),
            }
        ],
        "recent_events": [
            {
                "event_id": EVENT_ID,
                "side": "buy",
                "side_fill_count": 3,
                "timestamp": _iso(now),
            }
        ],
        "buffer_fill_count": 3,
        "trade_ids": list(trade_ids),
    }


@pytest.fixture
def applied(monkeypatch):
    """Apply one effect whose trades have the given on-chain times."""
    import dynamic_amm_buffer

    now = datetime.now(timezone.utc)
    recorded = []
    monkeypatch.setattr(
        dynamic_amm_buffer, "record_sweep", lambda **kwargs: recorded.append(kwargs)
    )

    def run(times):
        monkeypatch.setattr(
            database, "get_trade_fill_times", lambda ids: times, raising=False
        )
        loop = object.__new__(bot_loop.BotLoop)
        loop._sweep_protection = {}
        loop._recent_sweep_events = []
        loop._apply_authoritative_sweep_downstream_effect(_effect(now))
        return loop, recorded

    run.now = now
    return run


def _live(loop, now):
    horizon = now.timestamp() - 600
    return (
        loop._sweep_protection.get("buy", 0) > now.timestamp(),
        any(e["timestamp"] >= horizon for e in loop._recent_sweep_events),
    )


def test_trades_from_days_ago_do_not_pause_or_score_as_live(applied):
    old = _iso(applied.now - timedelta(days=2))
    loop, recorded = applied({"t1": old, "t2": old, "t3": old})

    assert _live(loop, applied.now) == (False, False)
    assert recorded == []


def test_a_sweep_half_an_hour_old_keeps_only_its_real_age_in_the_buffer(applied):
    old = _iso(applied.now - timedelta(minutes=30))
    loop, recorded = applied({"t1": old, "t2": old, "t3": old})

    assert _live(loop, applied.now) == (False, False)
    assert recorded[0]["age_seconds"] == pytest.approx(1800, abs=10)


@pytest.mark.parametrize("age_secs", [0, 120, 590])
def test_a_sweep_seen_within_ten_minutes_keeps_full_protection(applied, age_secs):
    when = _iso(applied.now - timedelta(seconds=age_secs))
    loop, recorded = applied({"t1": when, "t2": when, "t3": when})

    assert _live(loop, applied.now) == (True, True)
    assert recorded[0]["age_seconds"] < 10


def test_one_recent_trade_keeps_the_sweep_live(applied):
    old = _iso(applied.now - timedelta(days=2))
    loop, _ = applied({"t1": old, "t2": old, "t3": _iso(applied.now)})

    assert _live(loop, applied.now) == (True, True)


@pytest.mark.parametrize("bad", [{}, {"t1": "2026-12-31T00:00:00Z"}, None])
def test_unknown_times_stay_protected(applied, bad):
    loop, _ = applied(bad)

    assert _live(loop, applied.now) == (True, True)


def test_unreadable_time_stays_protected(applied):
    old = _iso(applied.now - timedelta(days=2))
    loop, _ = applied({"t1": old, "t2": old, "t3": "not a time"})

    assert _live(loop, applied.now) == (True, True)


def test_trade_fill_times_come_from_the_recorded_fills(tmp_path, monkeypatch):
    import sqlite3

    conn = sqlite3.connect(tmp_path / "fills.db")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE fills (fill_id INTEGER PRIMARY KEY, trade_id TEXT, filled_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO fills (trade_id, filled_at) VALUES (?, ?)",
        [("t1", "2026-12-31T14:53:05Z"), ("other", "2027-01-01T00:00:00Z")],
    )
    monkeypatch.setattr(database, "get_connection", lambda: conn)

    assert database.get_trade_fill_times(["t1", "missing", None]) == {
        "t1": "2026-12-31T14:53:05Z"
    }
    assert database.get_trade_fill_times([]) == {}
    conn.close()
