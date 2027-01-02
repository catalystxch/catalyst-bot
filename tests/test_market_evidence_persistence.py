from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import database
import pytest
from market_evidence import (
    MarketConfidenceSnapshot,
    persist_confidence_snapshot,
    persist_provider_observation,
)
from providers.models import (
    Capability,
    ObservationQuality,
    ProviderObservation,
    canonical_evidence_json,
    evidence_digest,
)


ASSET_ID = "b8" * 32
NOW = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    database.close_connection()
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "market.db"))
    monkeypatch.setattr(database, "_db_initialized_path", "")
    database.init_database()
    yield
    database.close_connection()


def _provider_observation(observed_at=NOW):
    raw = canonical_evidence_json({"asset_id": ASSET_ID, "bids": [], "asks": []})
    return ProviderObservation(
        provider_id="dexie",
        capability=Capability.ORDER_BOOK,
        observed_at=observed_at,
        source_time=None,
        source_height=None,
        fresh_until=observed_at + timedelta(seconds=20),
        identity_keys=(ASSET_ID,),
        payload_sha256=evidence_digest(raw),
        quality=ObservationQuality.DEGRADED,
        reason_codes=("empty_book",),
        raw_evidence_json=raw,
    )


def test_provider_observation_round_trip_is_idempotent(isolated_db):
    observation = _provider_observation()

    first_id = persist_provider_observation(observation)
    second_id = persist_provider_observation(observation)

    assert first_id == second_id
    rows = database.get_market_provider_observations(asset_id=ASSET_ID, limit=10)
    assert len(rows) == 1
    assert rows[0]["provider_id"] == "dexie"
    assert rows[0]["payload_sha256"] == observation.payload_sha256
    assert rows[0]["reason_codes"] == ["empty_book"]


def _book(observed_at, *, bids=(), asset_id=ASSET_ID):
    raw = canonical_evidence_json(
        {"asset_id": asset_id, "bids": list(bids), "asks": ["x" * 2000]}
    )
    return ProviderObservation(
        provider_id="dexie",
        capability=Capability.ORDER_BOOK,
        observed_at=observed_at,
        source_time=None,
        source_height=None,
        fresh_until=observed_at + timedelta(seconds=20),
        identity_keys=(asset_id, "offer-1"),
        payload_sha256=evidence_digest(raw),
        quality=ObservationQuality.VALID,
        reason_codes=(),
        raw_evidence_json=raw,
    )


def _stored_sizes():
    return [
        row[0]
        for row in database.get_connection().execute(
            "SELECT length(raw_evidence_json) + length(identity_keys_json) "
            "FROM market_provider_observations ORDER BY observed_at"
        )
    ]


def test_an_unchanged_book_is_stored_once(isolated_db):
    """Live 2027-01-02: 2001 saved books held 45 different ones, 31 KB each."""
    for second in range(0, 90, 30):
        persist_provider_observation(_book(NOW + timedelta(seconds=second)))

    full, *repeats = _stored_sizes()
    assert full > 2000
    assert len(repeats) == 2 and max(repeats) < 200


def test_readers_see_repeats_exactly_as_before(isolated_db):
    books = [_book(NOW + timedelta(seconds=s)) for s in (0, 30, 60)]
    for book in books:
        persist_provider_observation(book)

    rows = database.get_market_provider_observations(ASSET_ID, limit=10)

    assert [row["observed_at"][17:19] for row in rows] == ["00", "30", "00"]
    assert len({row["fresh_until"] for row in rows}) == 3
    for row in rows:
        assert row["identity_keys"] == [ASSET_ID, "offer-1"]
        assert row["raw_evidence"]["asks"] == ["x" * 2000]
        assert row["payload_sha256"] == books[0].payload_sha256


def test_a_changed_book_is_stored_in_full(isolated_db):
    persist_provider_observation(_book(NOW))
    persist_provider_observation(_book(NOW + timedelta(seconds=30), bids=["b"]))
    persist_provider_observation(_book(NOW + timedelta(seconds=60)))

    assert min(_stored_sizes()) > 2000


def test_an_unchanged_book_is_stored_in_full_again_after_a_day(isolated_db):
    for hours in (0, 12, 25, 26):
        persist_provider_observation(_book(NOW + timedelta(hours=hours)))

    assert [size > 2000 for size in _stored_sizes()] == [True, False, True, False]


def test_repeats_of_another_asset_are_not_shared(isolated_db):
    persist_provider_observation(_book(NOW))
    persist_provider_observation(_book(NOW + timedelta(seconds=30), asset_id="c9" * 32))

    assert min(_stored_sizes()) > 2000


def test_a_repeat_still_reads_after_its_full_copy_is_cleaned_up(isolated_db):
    persist_provider_observation(_book(NOW))
    persist_provider_observation(_book(NOW + timedelta(hours=1)))
    database.compact_market_provider_evidence(
        before=NOW + timedelta(minutes=30), summarized_at=NOW + timedelta(days=30)
    )

    (row,) = database.get_market_provider_observations(ASSET_ID, limit=10)
    assert row["quality"] == "valid"
    assert row["identity_keys"] == []


def test_confidence_snapshot_survives_connection_restart(isolated_db):
    snapshot = MarketConfidenceSnapshot(
        asset_id=ASSET_ID,
        state="RED",
        derived_at=NOW,
        trusted_midpoint=Decimal("0.125"),
        trusted_bid=Decimal("0.12"),
        trusted_ask=Decimal("0.13"),
        degraded_since=NOW - timedelta(minutes=4),
        withdrawal_stage="MIDDLE",
        recovery_refreshes=0,
        reason_codes=("one_sided_book",),
        source_health={"dexie": "degraded", "splash": "valid"},
        evidence_digests=("ab" * 32,),
    )

    snapshot_id = persist_confidence_snapshot(snapshot)
    database.close_connection()
    restored = database.get_latest_market_confidence_snapshot(ASSET_ID)

    assert restored["snapshot_id"] == snapshot_id
    assert restored["state"] == "RED"
    assert restored["trusted_midpoint"] == "0.125"
    assert restored["degraded_since"] == "2026-09-10T11:56:00.000000Z"
    assert restored["source_health"] == {"dexie": "degraded", "splash": "valid"}


def test_confidence_snapshot_preserves_whole_number_prices(isolated_db):
    snapshot = MarketConfidenceSnapshot(
        asset_id=ASSET_ID,
        state="GREEN",
        derived_at=NOW,
        trusted_midpoint=Decimal("10"),
        trusted_bid=Decimal("9"),
        trusted_ask=Decimal("11"),
        degraded_since=None,
        withdrawal_stage="NONE",
        recovery_refreshes=0,
        reason_codes=(),
        source_health={"dexie": "valid", "splash": "valid"},
        evidence_digests=("ab" * 32,),
    )

    persist_confidence_snapshot(snapshot)
    restored = database.get_latest_market_confidence_snapshot(ASSET_ID)

    assert restored["trusted_midpoint"] == "10"
    assert restored["trusted_bid"] == "9"
    assert restored["trusted_ask"] == "11"


def test_evidence_compaction_keeps_daily_non_sensitive_summary(isolated_db):
    old = NOW - timedelta(days=31)
    persist_provider_observation(_provider_observation(old))

    result = database.compact_market_provider_evidence(
        before=NOW - timedelta(days=30), summarized_at=NOW
    )

    assert result == {"deleted": 1, "summaries_written": 1}
    assert database.get_market_provider_observations(asset_id=ASSET_ID, limit=10) == []
    summaries = database.get_market_evidence_summaries(asset_id=ASSET_ID, limit=10)
    assert summaries[0]["observation_count"] == 1
    assert summaries[0]["provider_id"] == "dexie"
    assert "raw_evidence" not in summaries[0]


def _store_old_observations(count: int) -> None:
    for index in range(count):
        persist_provider_observation(
            _provider_observation(NOW - timedelta(days=31, minutes=index))
        )


def _compact(**kwargs) -> dict:
    return database.compact_market_provider_evidence(
        before=NOW - timedelta(days=30), summarized_at=NOW, **kwargs
    )


def test_compaction_with_nothing_old_never_takes_the_write_lock(isolated_db):
    """Live 2026-12-27: a cleanup that deleted nothing locked the database for
    31 s, the safety heartbeat could not write, and the bot stopped itself."""
    persist_provider_observation(_provider_observation(NOW))
    database.get_connection().execute("PRAGMA busy_timeout=0")
    other = sqlite3.connect(database.DB_PATH, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        result = _compact()
    finally:
        other.close()

    assert result == {"deleted": 0, "summaries_written": 0}


def test_compaction_never_reads_the_whole_table(isolated_db):
    _store_old_observations(3)
    persist_provider_observation(_provider_observation(NOW))
    conn = database.get_connection()
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert _compact()["deleted"] == 3
    finally:
        conn.set_trace_callback(None)

    touching = [
        sql
        for sql in statements
        if "market_provider_observations" in sql
        and sql.lstrip().upper().startswith(("SELECT", "DELETE"))
    ]
    assert touching
    scans = [
        (sql, row[3])
        for sql in touching
        for row in conn.execute("EXPLAIN QUERY PLAN " + sql)
        if row[3].startswith("SCAN market_provider_observations")
    ]
    assert scans == []


def test_compaction_releases_the_lock_between_small_batches(isolated_db):
    _store_old_observations(5)
    conn = database.get_connection()
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        result = _compact(batch_size=2)
    finally:
        conn.set_trace_callback(None)

    assert result == {"deleted": 5, "summaries_written": 1}
    assert statements.count("COMMIT") == 3
    summaries = database.get_market_evidence_summaries(asset_id=ASSET_ID, limit=10)
    assert [row["observation_count"] for row in summaries] == [5]


def test_compaction_leaves_the_rest_for_next_time_when_out_of_time(isolated_db):
    _store_old_observations(5)

    assert _compact(batch_size=2, max_seconds=0)["deleted"] == 2
    assert _compact(batch_size=2)["deleted"] == 3
    summaries = database.get_market_evidence_summaries(asset_id=ASSET_ID, limit=10)
    assert [row["observation_count"] for row in summaries] == [5]


def test_bot_housekeeping_compacts_provider_evidence_after_thirty_days(monkeypatch):
    from bot_loop import BotLoop

    calls = []
    monkeypatch.setattr(
        database,
        "compact_market_provider_evidence",
        lambda **kwargs: (
            calls.append(kwargs)
            or {
                "deleted": 0,
                "summaries_written": 0,
            }
        ),
    )

    result = BotLoop._compact_market_evidence(now=NOW)

    assert result == {"deleted": 0, "summaries_written": 0}
    assert calls == [{"before": NOW - timedelta(days=30), "summarized_at": NOW}]


def test_guarded_price_reset_clears_derived_market_evidence_but_preserves_migration(
    isolated_db,
):
    persist_provider_observation(_provider_observation())
    persist_confidence_snapshot(
        MarketConfidenceSnapshot(
            asset_id=ASSET_ID,
            state="AMBER",
            derived_at=NOW,
            trusted_midpoint=Decimal("0.125"),
            trusted_bid=Decimal("0.12"),
            trusted_ask=Decimal("0.13"),
            degraded_since=None,
            withdrawal_stage="NONE",
            recovery_refreshes=0,
            reason_codes=("single_provider_dependency",),
            source_health={"dexie": "valid", "splash": "unavailable"},
            evidence_digests=("ab" * 32,),
        )
    )
    database.store_post_tibet_migration_report(
        ASSET_ID,
        {"migration_version": 1, "can_start": True},
        NOW,
    )

    result = database.guarded_reset_authoritative_state(clear_price_history=True)

    assert result["success"] is True
    assert result["market_evidence_cleared"] == {
        "provider_observations": 1,
        "confidence_snapshots": 1,
        "summaries": 0,
    }
    assert database.get_market_provider_observations(ASSET_ID, limit=10) == []
    assert database.get_latest_market_confidence_snapshot(ASSET_ID) is None
    assert database.get_post_tibet_migration_report(ASSET_ID)["can_start"] is True
