"""Sage 0.14 cancel transactions carry ASSERT_BEFORE_SECONDS_ABSOLUTE.

Sage 0.14 adds ``now + 3600`` (user-configurable, 0 = off) to every
non-offer transaction it builds, including cancel_offer.  A cancel that has
not confirmed by then can never confirm.  CATalyst reads that bound from the
executed bundle so a vanished cancel can later be proven expired.
"""

import copy
from importlib import import_module

import pytest
from chia_rs import Coin, CoinSpend, Program
from chia_rs.sized_bytes import bytes32

from cancel_outcomes import CANCEL_SUBMITTED_UNCONFIRMED

ASSERT_BEFORE_SECONDS_ABSOLUTE = 85
CREATE_COIN = 51
PUZZLE = Program.to(1)
DESTINATION = bytes32(b"d" * 32)
TRADE = "a" * 64


def _spend(parent: bytes, conditions: list) -> dict:
    coin = Coin(bytes32(parent * 32), PUZZLE.get_tree_hash(), 1000)
    return CoinSpend(coin, PUZZLE, Program.to(conditions)).to_json_dict()


def _bundle(*expiries) -> dict:
    spends = []
    for index, expiry in enumerate(expiries):
        conditions = [[CREATE_COIN, DESTINATION, 1000]]
        if expiry is not None:
            conditions.append([ASSERT_BEFORE_SECONDS_ABSOLUTE, expiry])
        spends.append(_spend(bytes([0x10 + index]), conditions))
    return {"success": True, "coin_spends": spends}


@pytest.fixture
def sage():
    return import_module("wallet_sage")


def test_bundle_without_expiry_has_no_transaction_expiry(sage):
    assert sage.cancel_transaction_expires_at(_bundle(None)) is None
    assert sage.cancel_transaction_expires_at(_bundle(None, None)) is None


def test_bundle_expiry_is_the_earliest_assert_before_seconds(sage):
    assert sage.cancel_transaction_expires_at(_bundle(1_800_000_000)) == 1_800_000_000
    assert (
        sage.cancel_transaction_expires_at(_bundle(1_800_003_600, 1_800_000_000, None))
        == 1_800_000_000
    )


@pytest.mark.parametrize(
    "result",
    [None, {}, {"coin_spends": []}, {"coin_spends": [{"coin": "bad"}]}, "x"],
)
def test_unexecutable_bundle_has_no_transaction_expiry(sage, result):
    assert sage.cancel_transaction_expires_at(result) is None


def test_per_spend_absolute_bound_is_used_when_bundle_value_is_missing(
    sage, monkeypatch
):
    spends = [
        type("S", (), {"before_seconds_absolute": 1_900_000_100})(),
        type("S", (), {"before_seconds_absolute": None})(),
        type("S", (), {"before_seconds_absolute": 1_900_000_000})(),
    ]
    conditions = type("C", (), {"before_seconds_absolute": None, "spends": spends})()
    monkeypatch.setattr(
        sage, "_unsigned_bundle_conditions", lambda _result: ([], conditions)
    )
    assert sage.cancel_transaction_expires_at({"coin_spends": [{}]}) == 1_900_000_000


def _stub_cancel_rpc(sage, monkeypatch, built):
    monkeypatch.setattr(sage, "_require_signing_capability", lambda: True)

    def post(endpoint, payload, **_kwargs):
        if endpoint == "cancel_offer":
            assert payload["auto_submit"] is False
            return copy.deepcopy(built)
        if endpoint == "sign_coin_spends":
            return {
                "spend_bundle": {
                    "coin_spends": payload["coin_spends"],
                    "aggregated_signature": "0xc0" + "00" * 95,
                }
            }
        if endpoint == "submit_transaction":
            return {"status": "submitted"}
        pytest.fail(f"unexpected wallet endpoint: {endpoint}")

    monkeypatch.setattr(sage, "_sage_post", post)


def test_cancel_offer_reports_the_sage_014_transaction_expiry(sage, monkeypatch):
    _stub_cancel_rpc(sage, monkeypatch, _bundle(1_800_000_000))
    result = sage.cancel_offer(TRADE, fee_mojos=0)
    assert result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert result["_catalyst_transaction_expires_at"] == 1_800_000_000


def test_cancel_offer_without_expiry_is_unchanged(sage, monkeypatch):
    _stub_cancel_rpc(sage, monkeypatch, _bundle(None))
    result = sage.cancel_offer(TRADE, fee_mojos=0)
    assert result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert "_catalyst_transaction_expires_at" not in result


@pytest.mark.parametrize("expires_at", [1_800_000_000, None])
def test_bulk_cancel_reports_the_shared_transaction_expiry(
    sage, monkeypatch, expires_at
):
    built = {"success": True, "transaction_id": "1" * 64}
    monkeypatch.setattr(sage, "_require_signing_capability", lambda: True)
    monkeypatch.setattr(sage, "_sage_post", lambda *_a, **_k: dict(built))
    monkeypatch.setattr(sage, "cancel_transaction_expires_at", lambda _r: expires_at)
    trades = [TRADE, "b" * 64]
    results = sage.cancel_offers_batch(trades, fee_mojos=0)
    reported = results.pop("_catalyst_transaction_expires_at", None)
    assert reported == expires_at
    assert set(results) == set(trades)
    for result in results.values():
        assert result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
