"""Wallet-effect claim fences release only on exact terminal evidence.

Live 2026-11-26: a CAT ``combine`` of 51 sources was CONFIRMED on 22 Nov from
an optimistic Sage view one second after submission.  Its output vanished and
the 51 sources are selectable again, but every claim of a CONFIRMED operation
fenced its coins forever, as did fee coins a confirmed split named but never
consumed.  Fee-approved Coin Prep was starved (FEE_PREP_PRINCIPAL_UNFUNDED).
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

import database
import mutation_gate


NOW = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
FINGERPRINT = 736588221


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _cid(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


@pytest.fixture
def db(tmp_path, monkeypatch):
    database.close_connection()
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "fence-release.db"))
    database._db_initialized_path = ""
    monkeypatch.setattr(database, "_stability_wall_clock", lambda: _iso(NOW))
    database.init_database()
    yield database.get_connection()
    database.close_connection()


def _identity() -> dict:
    return {
        "backend": "sage",
        "bound_at_utc": "2026-11-22T13:24:36.654473Z",
        "fingerprint": FINGERPRINT,
        "has_secrets": True,
        "kind": "bls",
        "maximum_age_seconds": 10,
        "name": "TEST 7",
        "network_id": "mainnet",
    }


def _coin_row(conn, coin_id, wallet_type, amount, status, trade_id=None):
    conn.execute(
        "INSERT INTO coins (coin_id, wallet_type, amount_mojos, tier, status, "
        "trade_id, first_seen, last_seen, designation, assigned_tier) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            database.norm_coin_id(coin_id),
            wallet_type,
            amount,
            "unknown",
            status,
            trade_id,
            "2026-11-20 00:00:00",
            "2026-11-22 17:12:05",
            "unknown",
            "none",
        ),
    )


def _claim(conn, operation_id, sources, fees=()):
    source, source_json, source_sha = database._canonical_wallet_effect_coin_ids(
        list(sources), "source", allow_empty=False
    )
    fee, fee_json, fee_sha = database._canonical_wallet_effect_coin_ids(
        list(fees), "fee", allow_empty=True
    )
    _cohort, cohort_json, cohort_sha = database._canonical_wallet_effect_coin_ids(
        sorted(set(source) | set(fee)), "cohort", allow_empty=False
    )
    token = hashlib.sha256(f"claim:{operation_id}".encode()).hexdigest()
    conn.execute(
        "INSERT INTO wallet_effect_claims (claim_token, operation_id, "
        "operation_contract, generation, source_coin_ids_json, "
        "source_coin_ids_sha256, fee_coin_ids_json, fee_coin_ids_sha256, "
        "cohort_coin_ids_json, cohort_coin_ids_sha256, wallet_fingerprint_hash, "
        "network, claimed_at) VALUES (?,?,'EXPLICIT_COIN_COHORT_V1',1,?,?,?,?,?,?,?,?,?)",
        (
            token,
            operation_id,
            source_json,
            source_sha,
            fee_json,
            fee_sha,
            cohort_json,
            cohort_sha,
            mutation_gate.wallet_fingerprint_hash(FINGERPRINT),
            "mainnet",
            "2026-11-22T17:11:39.000000Z",
        ),
    )
    return token


def _operation(
    conn,
    *,
    label,
    kind,
    wallet_type,
    sources,
    outputs,
    fees=(),
    outcome="CONFIRMED",
    finalized_at=NOW - timedelta(days=4),
    evidence=None,
):
    operation_id = "coin-prep:" + _cid(label)
    token = _claim(conn, operation_id, sources, fees)
    bare_sources = sorted(s.removeprefix("0x") for s in sources)
    expected = [
        {"coin_id": coin_id, "amount_mojos": amount, "purpose": "top_up"}
        for coin_id, amount in outputs
    ]
    if evidence is None and outcome == "CONFIRMED":
        evidence = {
            "reason_code": "AUTHORITATIVE_POST_VIEW_CONFIRMED",
            "effect_claim_token": token,
            "effect_claim_generation": 1,
            "source_coin_ids": bare_sources,
            "expected_outputs": expected,
            "authoritative_view": {
                "coins": expected,
                "complete": True,
                "fresh": True,
                "observed_at": "2026-11-22T17:11:40.234914Z",
                "expires_at": "2026-11-22T17:11:50.234914Z",
                "wallet_identity": _identity(),
            },
            "expected_wallet_identity": _identity(),
        }
    conn.execute(
        "INSERT INTO coin_prep_operations (operation_id, operation_kind, purpose, "
        "source_coin_ids_json, target_contract_json, constructed_outputs_json, "
        "wallet_identity_json, prepared_evidence_json, effect_claim_token, "
        "effect_claim_generation, outcome, outcome_evidence_json, prepared_at, "
        "finalized_at) VALUES (?,?,?,?,?,NULL,?,?,?,1,?,?,?,?)",
        (
            operation_id,
            kind,
            "top_up",
            json.dumps(bare_sources),
            json.dumps(
                {
                    "attempt_id": "a" * 32,
                    "outputs": [
                        {"amount_mojos": a, "output_index": i, "purpose": "top_up"}
                        for i, (_c, a) in enumerate(outputs)
                    ],
                    "wallet_type": wallet_type,
                }
            ),
            json.dumps(_identity(), sort_keys=True),
            json.dumps({"pre_view_coin_ids": bare_sources}),
            token,
            outcome,
            None if evidence is None else json.dumps(evidence, sort_keys=True),
            _iso(finalized_at - timedelta(seconds=1)),
            None
            if outcome in {"PREPARED", "SUBMITTED_UNKNOWN"}
            else _iso(finalized_at),
        ),
    )
    return operation_id, token


def _view(cat=(), xch=(), *, observed_at=NOW, **overrides):
    view = {
        "fresh": True,
        "complete": True,
        "observed_at": _iso(observed_at),
        "wallet_fingerprint": FINGERPRINT,
        "network": "mainnet",
        "selectable_coin_ids": {
            "xch": [c.removeprefix("0x") for c in xch],
            "cat": [c.removeprefix("0x") for c in cat],
        },
    }
    view.update(overrides)
    return view


def _protected(coin_ids):
    return set(database.get_coin_reconciliation_protected_ids(list(coin_ids)))


def _status(conn, coin_id):
    row = conn.execute(
        "SELECT status FROM coins WHERE coin_id=?", (database.norm_coin_id(coin_id),)
    ).fetchone()
    return None if row is None else row["status"]


def _available(conn, coin_ids):
    placeholders = ",".join("?" for _ in coin_ids)
    return {
        row["coin_id"]
        for row in conn.execute(
            f"SELECT coin_id FROM coins WHERE coin_id IN ({placeholders}) AND "
            + database._authoritative_coin_available_predicate("coins"),
            tuple(database.norm_coin_id(c) for c in coin_ids),
        ).fetchall()
    }


def _live_combine(conn, *, finalized_at=NOW - timedelta(days=4), source_count=51):
    sources = [_cid(f"live-cat-source-{i}") for i in range(source_count)]
    output = _cid("live-cat-output")
    for coin_id in sources:
        _coin_row(conn, coin_id, "cat", 12_557_371, "spent")
    _coin_row(conn, output, "cat", 640_425_958, "gone")
    operation_id, token = _operation(
        conn,
        label="live-combine",
        kind="combine",
        wallet_type="cat",
        sources=sources,
        outputs=[(output, 640_425_958)],
        finalized_at=finalized_at,
    )
    return operation_id, token, sources, output


def _norm(ids):
    return {database.norm_coin_id(c) for c in ids}


def test_large_confirmation_scans_global_coin_fences_once(db, monkeypatch):
    """A 54-output final split must not rescan all claims under its writer lock."""
    source = _cid("large-confirmation-source")
    outputs = [(_cid(f"large-confirmation-output-{i}"), 1000) for i in range(54)]
    _coin_row(db, source, "xch", 54000, "free")
    operation_id, token = _operation(
        db,
        label="large-confirmation",
        kind="split",
        wallet_type="xch",
        sources=[source],
        outputs=outputs,
        outcome="PREPARED",
        finalized_at=NOW,
    )
    db.commit()
    expected = [
        {"coin_id": cid, "amount_mojos": amount, "purpose": "top_up"}
        for cid, amount in outputs
    ]
    scans = []
    original = database._active_wallet_effect_coin_ids

    def observed_scan(conn):
        scans.append(conn.in_transaction)
        return original(conn)

    monkeypatch.setattr(database, "_active_wallet_effect_coin_ids", observed_scan)
    result = database.record_coin_prep_operation_outcome(
        operation_id,
        outcome="CONFIRMED",
        finalized_at=NOW,
        evidence_json={
            "reason_code": "AUTHORITATIVE_POST_VIEW_CONFIRMED",
            "effect_claim_token": token,
            "effect_claim_generation": 1,
            "source_coin_ids": [source],
            "expected_outputs": expected,
            "expected_wallet_identity": _identity(),
            "authoritative_view": {
                "coins": expected,
                "complete": True,
                "fresh": True,
                "observed_at": _iso(NOW),
                "expires_at": _iso(NOW + timedelta(seconds=10)),
                "wallet_identity": _identity(),
            },
        },
    )
    assert result["operation"]["outcome"] == "CONFIRMED"
    assert _status(db, source) == "spent"
    assert {_status(db, cid) for cid, _ in outputs} == {"free"}
    assert scans == [True]


# ---------------------------------------------------------------- Rule B


def test_live_combine_that_never_settled_is_journaled_and_released(db):
    operation_id, token, sources, output = _live_combine(db)
    others = [_cid("unrelated-cat"), _cid("unrelated-xch")]
    assert _protected(sources) == _norm(sources)

    reverted = database.reconcile_unsettled_coin_prep_confirmations(
        _view(cat=sources + others[:1], xch=others[1:])
    )

    assert reverted == [operation_id]
    assert _protected(sources + [output]) == set()
    assert not _norm(sources) & database._active_wallet_effect_coin_ids(db)
    assert {_status(db, c) for c in sources} == {"free"}
    assert _status(db, output) == "gone"
    assert _available(db, sources) == _norm(sources)
    row = db.execute(
        "SELECT * FROM coin_prep_operation_reversions WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    assert row["claim_token"] == token
    assert row["outcome"] == "REVERTED_NOT_SETTLED"
    evidence = json.loads(row["evidence_json"])
    assert (
        row["evidence_sha256"]
        == hashlib.sha256(row["evidence_json"].encode()).hexdigest()
    )
    assert evidence["reason_code"] == "REVERTED_NOT_SETTLED"
    assert evidence["authoritative_view"]["reappeared_source_coin_ids"] == sorted(
        _norm(sources)
    )
    assert evidence["authoritative_view"]["absent_output_coin_ids"] == [
        database.norm_coin_id(output)
    ]
    confirmed = db.execute(
        "SELECT outcome, outcome_evidence_json FROM coin_prep_operations "
        "WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    assert confirmed["outcome"] == "CONFIRMED"  # the original record is untouched
    assert (
        evidence["confirmed_evidence_sha256"]
        == hashlib.sha256(confirmed["outcome_evidence_json"].encode()).hexdigest()
    )

    # Idempotent: a later identical view journals nothing new.
    assert (
        database.reconcile_unsettled_coin_prep_confirmations(_view(cat=sources)) == []
    )
    assert (
        db.execute("SELECT COUNT(*) FROM coin_prep_operation_reversions").fetchone()[0]
        == 1
    )


def test_released_sources_can_be_claimed_again(db):
    _operation_id, _token, sources, _output = _live_combine(db)
    database.reconcile_unsettled_coin_prep_confirmations(_view(cat=sources))
    unavailable = database._nonterminal_registry_coin_ids(
        db
    ) | database._active_wallet_effect_coin_ids(db)
    assert not unavailable.intersection(_norm(sources))


@pytest.mark.parametrize(
    "case",
    [
        "recent_op",
        "incomplete_view",
        "not_fresh_view",
        "stale_view",
        "other_wallet",
        "partial_reappearance",
        "output_still_selectable",
        "output_row_free",
        "output_claimed_later",
    ],
)
def test_unsettled_confirmation_stays_fenced_without_exact_evidence(db, case):
    finalized_at = (
        NOW - timedelta(minutes=30) if case == "recent_op" else NOW - timedelta(days=4)
    )
    operation_id, _token, sources, output = _live_combine(db, finalized_at=finalized_at)
    cat = list(sources)
    view_kwargs = {}
    if case == "incomplete_view":
        view_kwargs["complete"] = False
    elif case == "not_fresh_view":
        view_kwargs["fresh"] = False
    elif case == "stale_view":
        view_kwargs["observed_at"] = NOW - timedelta(minutes=5)
    elif case == "other_wallet":
        view_kwargs["wallet_fingerprint"] = FINGERPRINT + 1
    elif case == "partial_reappearance":
        cat = cat[:-1]
    elif case == "output_still_selectable":
        cat.append(output)
    elif case == "output_row_free":
        db.execute(
            "UPDATE coins SET status='free' WHERE coin_id=?",
            (database.norm_coin_id(output),),
        )
    elif case == "output_claimed_later":
        _operation(
            db,
            label="spends-output",
            kind="split",
            wallet_type="cat",
            sources=[output],
            outputs=[(_cid("child"), 1)],
            outcome="PREPARED",
        )

    assert (
        database.reconcile_unsettled_coin_prep_confirmations(
            _view(cat=cat, **view_kwargs)
        )
        == []
    )
    assert _protected(sources) == _norm(sources)
    assert {_status(db, c) for c in sources} == {"spent"}
    assert (
        db.execute("SELECT COUNT(*) FROM coin_prep_operation_reversions").fetchone()[0]
        == 0
    )


def test_reversion_journal_is_append_only_and_bound_to_confirmed_evidence(db):
    operation_id, token, sources, _output = _live_combine(db)
    forged = json.dumps(
        {
            "reason_code": "REVERTED_NOT_SETTLED",
            "operation_id": operation_id,
            "effect_claim_token": token,
            "effect_claim_generation": 1,
            "confirmed_evidence_sha256": "0" * 64,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    with pytest.raises(Exception, match="lacks bound confirmed evidence"):
        db.execute(
            "INSERT INTO coin_prep_operation_reversions VALUES "
            "(?,?,1,'REVERTED_NOT_SETTLED',?,?,?)",
            (
                operation_id,
                token,
                forged,
                hashlib.sha256(forged.encode()).hexdigest(),
                _iso(NOW),
            ),
        )
    database.reconcile_unsettled_coin_prep_confirmations(_view(cat=sources))
    with pytest.raises(Exception, match="append-only"):
        db.execute("DELETE FROM coin_prep_operation_reversions")
    with pytest.raises(Exception, match="append-only"):
        db.execute("UPDATE coin_prep_operation_reversions SET recorded_at='x'")


# ---------------------------------------------------------------- Rule A


def _confirmed_cat_split(conn):
    source = _cid("split-cat-source")
    fee = _cid("split-xch-fee")
    outputs = [(_cid(f"split-out-{i}"), 10_883_007) for i in range(2)]
    _coin_row(conn, source, "cat", 21_766_014, "spent")
    _coin_row(conn, fee, "xch", 1_000_000_000, "free")
    for coin_id, amount in outputs:
        _coin_row(conn, coin_id, "cat", amount, "free")
    _operation(
        conn,
        label="confirmed-split",
        kind="split",
        wallet_type="cat",
        sources=[source],
        fees=[fee],
        outputs=outputs,
        finalized_at=NOW - timedelta(hours=18),
    )
    return source, fee


def test_confirmed_split_releases_its_unconsumed_fee_coin(db):
    source, fee = _confirmed_cat_split(db)
    assert _protected([fee]) == set()
    assert database.norm_coin_id(fee) not in database._active_wallet_effect_coin_ids(db)
    assert _available(db, [fee]) == _norm([fee])


def test_confirmed_split_spent_source_is_never_plannable(db):
    source, _fee = _confirmed_cat_split(db)
    assert _protected([source]) == _norm([source])
    # A stale wallet row cannot resurrect it either: spent stays spent.
    assert database.upsert_coin(source, "cat", 21_766_014) is False
    assert _status(db, source) == "spent"
    # The source never reappeared, so Rule B does nothing.
    assert database.reconcile_unsettled_coin_prep_confirmations(_view()) == []
    assert _protected([source]) == _norm([source])


def test_source_fee_coin_of_a_confirmed_xch_combine_stays_fenced(db):
    sources = [_cid("xch-combine-a"), _cid("xch-combine-b")]
    for coin_id in sources:
        _coin_row(db, coin_id, "xch", 5_000, "spent")
    _operation(
        db,
        label="xch-combine",
        kind="combine",
        wallet_type="xch",
        sources=sources,
        fees=sources[:1],  # role 'source_fee': consumed, so never released
        outputs=[(_cid("xch-combine-out"), 9_000)],
        finalized_at=NOW - timedelta(hours=3),
    )
    assert _protected(sources) == _norm(sources)


@pytest.mark.parametrize("outcome", ["PREPARED", "SUBMITTED_UNKNOWN"])
def test_in_flight_operation_claims_stay_fenced(db, outcome):
    source, fee = _cid(f"inflight-src-{outcome}"), _cid(f"inflight-fee-{outcome}")
    _coin_row(db, source, "cat", 100, "free")
    _coin_row(db, fee, "xch", 100, "free")
    _operation(
        db,
        label=f"inflight-{outcome}",
        kind="split",
        wallet_type="cat",
        sources=[source],
        fees=[fee],
        outputs=[(_cid(f"inflight-out-{outcome}"), 50)],
        outcome=outcome,
        finalized_at=NOW - timedelta(days=4),
    )
    assert _protected([source, fee]) == _norm([source, fee])
    assert (
        database.reconcile_unsettled_coin_prep_confirmations(
            _view(cat=[source], xch=[fee])
        )
        == []
    )
    assert _protected([source, fee]) == _norm([source, fee])


def test_claim_without_operation_record_stays_fenced(db):
    source, fee = _cid("bare-claim-src"), _cid("bare-claim-fee")
    _claim(db, "coin-prep:" + _cid("bare-claim"), [source], [fee])
    assert _protected([source, fee]) == _norm([source, fee])


def test_failed_operation_with_attempted_effect_keeps_fee_fenced(db):
    """FAILED records no exact consumed set unless it proves no effect."""
    source, fee = _cid("failed-src"), _cid("failed-fee")
    _operation(
        db,
        label="failed-attempted",
        kind="split",
        wallet_type="cat",
        sources=[source],
        fees=[fee],
        outputs=[(_cid("failed-out"), 50)],
        outcome="FAILED",
        evidence={"reason_code": "ADAPTER_EXCEPTION_UNKNOWN", "effect_attempted": True},
    )
    assert _protected([source, fee]) == _norm([source, fee])
