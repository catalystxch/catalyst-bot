"""Queued offers reach Dexie while a cycle waits on cancel proof."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bot_loop
import database


def _loop(queue):
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.dexie_manager = SimpleNamespace(_queue=list(queue))
    loop.splash_manager = SimpleNamespace(_queue=[])
    loop._flush_public_offer_queues = MagicMock()
    return loop


def _cfg(**overrides):
    values = {
        "DEXIE_AUTO_POST": True,
        "SPLASH_ENABLED": False,
        "TIER_ENABLED": True,
    }
    values.update(overrides)
    return patch.multiple(bot_loop.cfg, **values)


def test_queued_offer_is_posted_while_cancel_pending():
    loop = _loop(["claim"])
    with _cfg(), patch.object(database, "get_oversized_locked_offers", return_value=[]):
        loop._post_queued_offers_while_cancel_pending()
    loop._flush_public_offer_queues.assert_called_once_with()


def test_posting_waits_when_an_offer_needs_reclaim_first():
    loop = _loop(["claim"])
    with (
        _cfg(),
        patch.object(
            database,
            "get_oversized_locked_offers",
            return_value=[{"trade_id": "abc"}],
        ),
    ):
        loop._post_queued_offers_while_cancel_pending()
    loop._flush_public_offer_queues.assert_not_called()


def test_empty_queues_do_nothing():
    loop = _loop([])
    with _cfg(), patch.object(database, "get_oversized_locked_offers") as scan:
        loop._post_queued_offers_while_cancel_pending()
    scan.assert_not_called()
    loop._flush_public_offer_queues.assert_not_called()


def test_flush_errors_stay_inside_the_cycle():
    loop = _loop(["claim"])
    loop._flush_public_offer_queues.side_effect = RuntimeError("boom")
    with _cfg(TIER_ENABLED=False), patch.object(bot_loop, "log_event") as log_event:
        loop._post_queued_offers_while_cancel_pending()
    assert log_event.call_args.args[0] == "debug"


def _durable_loop():
    loop = _loop([])
    loop.dexie_manager._durable_outbox_owner = "publication-worker:test"
    return loop


def test_durable_outbox_offer_is_posted_while_cancel_pending():
    # Live 2026-11-23 08:16: durable publishers keep their work in the
    # database, so an empty in-memory queue hid two new buys for 2 minutes.
    loop = _durable_loop()
    with (
        _cfg(),
        patch.object(
            database, "count_ready_publication_outbox", return_value=2
        ) as count,
        patch.object(database, "get_oversized_locked_offers", return_value=[]),
    ):
        loop._post_queued_offers_while_cancel_pending()
    count.assert_called_once_with("dexie")
    loop._flush_public_offer_queues.assert_called_once_with()


def test_empty_durable_outbox_does_nothing():
    loop = _durable_loop()
    with (
        _cfg(),
        patch.object(database, "count_ready_publication_outbox", return_value=0),
        patch.object(database, "get_oversized_locked_offers") as scan,
    ):
        loop._post_queued_offers_while_cancel_pending()
    scan.assert_not_called()
    loop._flush_public_offer_queues.assert_not_called()


def test_ready_count_sees_queued_and_due_retry_rows(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / "outbox.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE publication_outbox (publisher TEXT, state TEXT, "
        "next_attempt_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO publication_outbox VALUES (?,?,?)",
        [
            ("dexie", "queued", None),
            ("dexie", "retryable", "2000-01-01T00:00:00.000000Z"),
            ("dexie", "retryable", "2999-01-01T00:00:00.000000Z"),
            ("dexie", "succeeded", None),
            ("splash", "queued", None),
        ],
    )
    conn.commit()
    monkeypatch.setattr(database, "get_connection", lambda: conn)

    assert database.count_ready_publication_outbox("dexie") == 2
    assert database.count_ready_publication_outbox("splash") == 1


def _outbox(tmp_path, monkeypatch, rows):
    import sqlite3

    conn = sqlite3.connect(tmp_path / "held.db")
    conn.execute(
        "CREATE TABLE publication_outbox (publication_id TEXT, publisher TEXT, "
        "payload_json TEXT, state TEXT, dispatch_started_at TEXT, queued_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO publication_outbox VALUES (?,?,?,?,?,?)",
        [
            (str(i), publisher, '{"offer_ref":"%s"}' % ref, state, sent, f"q{i}")
            for i, (publisher, ref, state, sent) in enumerate(rows)
        ],
    )
    conn.commit()
    monkeypatch.setattr(database, "get_connection", lambda: conn)


def test_dispatch_started_marks_held_sent_and_suppressed_offers(tmp_path, monkeypatch):
    _outbox(
        tmp_path,
        monkeypatch,
        [
            ("dexie", "held", "queued", None),
            ("dexie", "sent", "succeeded", "2026-11-23T11:15:17.880611Z"),
            ("dexie", "suppressed", "suppressed", None),
            ("splash", "held", "succeeded", "2026-11-23T11:00:00Z"),
        ],
    )

    started = database.get_publication_dispatch_started(
        "dexie", ["held", "sent", "suppressed", "absent"]
    )

    assert started == {"held": None, "sent": "2026-11-23T11:15:17.880611Z"}
    assert database.count_undispatched_publication_outbox("dexie") == 1


def test_offers_not_yet_sent_or_just_sent_are_not_due(monkeypatch):
    from datetime import datetime, timezone

    now = datetime(2026, 11, 23, 11, 16, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        database,
        "get_publication_dispatch_started",
        lambda _publisher, _refs: {
            "held": None,
            "fresh": "2026-11-23T11:15:00Z",
            "stale": "2026-11-23T11:10:00Z",
        },
    )

    held = bot_loop.BotLoop._publication_not_yet_due(
        ["held", "fresh", "stale", "legacy"], now
    )

    assert held == {"held", "fresh"}


def test_health_monitor_counts_durable_outbox_as_unsent(monkeypatch):
    import runtime_monitor

    monitor = runtime_monitor.RuntimeMonitor.__new__(runtime_monitor.RuntimeMonitor)
    manager = SimpleNamespace(
        get_stats=lambda: {"queue_size": 1},
        _durable_outbox_owner="publication-worker:test",
    )
    monitor._bot = SimpleNamespace(dexie_manager=manager)
    monkeypatch.setattr(database, "count_undispatched_publication_outbox", lambda _p: 2)

    assert monitor._dexie_unsent_count() == 3
