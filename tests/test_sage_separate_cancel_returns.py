"""A batch cancel must give each offer's coin back on its own.

Sage 0.14 builds ``cancel_offers`` as one spend and returns one coin per asset,
so a ladder's ready-made coins came back glued together (live 2026-12-17).
Asking for each offer's cancel and joining them keeps one atomic transaction
and, as on 0.13, one returned coin per offer.
"""

import copy
from importlib import import_module

import pytest
from chia_rs import Coin, CoinSpend, Program
from chia_rs.sized_ints import uint64

from test_wallet_sage_cancel_executable import (  # noqa: F401  (adapter fixture)
    DESTINATION,
    FEE_ROOT,
    PUZZLE,
    ROOT,
    adapter,
    native_bundle,
)

SECOND_ROOT = Coin(b"\x77" * 32, ROOT.puzzle_hash, uint64(ROOT.amount))
TRADES = ["a" * 64, "b" * 64]
ROOTS = [ROOT, SECOND_ROOT]
ROOT_IDS = [coin.name().hex() for coin in ROOTS]


def _merged_bundle():
    """Both offers' coins, returned by the first one as a single coin."""

    total = int(ROOT.amount) + int(SECOND_ROOT.amount)
    bundle = native_bundle(ROOT, 0)
    merged = Coin(ROOT.name(), DESTINATION, uint64(total))
    output = bundle["summary"]["inputs"][0]["outputs"][0]
    output["coin_id"] = merged.name().hex()
    output["amount"] = str(total)
    second = native_bundle(SECOND_ROOT, 0)["summary"]["inputs"][0]
    second["outputs"] = []
    bundle["summary"]["inputs"].append(second)
    bundle["coin_spends"] = [
        CoinSpend(ROOT, PUZZLE, Program.to([[51, DESTINATION, total]])).to_json_dict(),
        CoinSpend(SECOND_ROOT, PUZZLE, Program.to([])).to_json_dict(),
    ]
    return bundle


def _sage_014(monkeypatch, adapter, *, single_error=None):  # noqa: F811
    requests = []

    def post(endpoint, payload, **_kwargs):
        requests.append((endpoint, payload))
        assert payload["auto_submit"] is False
        if endpoint == "create_transaction":
            return native_bundle(FEE_ROOT, 25)
        assert endpoint == "cancel_offers"
        if payload["offer_ids"] == TRADES:
            return _merged_bundle()
        if single_error is not None:
            raise single_error
        (trade_id,) = payload["offer_ids"]
        assert payload["fee"] == "0"
        return native_bundle(ROOTS[TRADES.index(trade_id)], 0)

    monkeypatch.setattr(adapter, "_sage_post", post)
    return requests


def _returned_amounts(bundle):
    return sorted(
        int(output["amount"])
        for item in bundle["summary"]["inputs"]
        for output in item["outputs"]
    )


def _submitted(adapter, monkeypatch, fee):  # noqa: F811
    submitted = []

    def submit(bundle, *_args, **_kwargs):
        submitted.append(copy.deepcopy(bundle))
        return {"success": True, "transaction_id": "f" * 64}

    monkeypatch.setattr(adapter, "_submit_coin_spends_if_needed", submit)
    adapter.cancel_offers_batch(
        TRADES,
        fee_mojos=fee,
        source_coin_ids=ROOT_IDS,
        fee_coin_id=FEE_ROOT.name().hex(),
    )
    return submitted


@pytest.mark.parametrize("fee", [0, 25])
def test_submitted_batch_returns_one_coin_per_offer(adapter, monkeypatch, fee):  # noqa: F811
    _sage_014(monkeypatch, adapter)

    (bundle,) = _submitted(adapter, monkeypatch, fee)

    amounts = [int(ROOT.amount), int(SECOND_ROOT.amount)]
    if fee:
        amounts.append(int(FEE_ROOT.amount) - fee)
    assert _returned_amounts(bundle) == sorted(amounts)
    assert len(bundle["coin_spends"]) == (3 if fee else 2)


def test_priced_batch_returns_one_coin_per_offer(adapter, monkeypatch):  # noqa: F811
    _sage_014(monkeypatch, adapter)

    bundle = adapter.build_cancel_offers_batch_unsigned(
        TRADES,
        fee_mojos=0,
        source_coin_ids=ROOT_IDS,
        fee_coin_id=FEE_ROOT.name().hex(),
    )

    assert bundle["_catalyst_validated_cancel_unsigned"] is True
    assert _returned_amounts(bundle) == [int(ROOT.amount), int(SECOND_ROOT.amount)]


def test_merged_batch_is_still_cancelled_when_it_cannot_be_split(
    adapter,  # noqa: F811
    monkeypatch,
):
    """Getting the offers off the market matters more than the coin sizes."""

    _sage_014(
        monkeypatch,
        adapter,
        single_error=adapter.SageOperationalError(error_code="SAGE_BUSY"),
    )

    (bundle,) = _submitted(adapter, monkeypatch, 0)

    assert _returned_amounts(bundle) == [int(ROOT.amount) + int(SECOND_ROOT.amount)]


def test_batch_that_already_returns_separate_coins_is_not_rebuilt(
    adapter,  # noqa: F811
    monkeypatch,
):
    requests = []
    first, second = native_bundle(ROOT, 0), native_bundle(SECOND_ROOT, 0)

    def post(endpoint, payload, **_kwargs):
        requests.append(payload["offer_ids"])
        return {
            "summary": {
                "fee": "0",
                "inputs": first["summary"]["inputs"] + second["summary"]["inputs"],
            },
            "coin_spends": first["coin_spends"] + second["coin_spends"],
        }

    monkeypatch.setattr(adapter, "_sage_post", post)

    _submitted(adapter, monkeypatch, 0)

    assert requests == [TRADES]
