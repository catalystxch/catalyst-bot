"""Sage 0.14 returns a bulk cancel's coins merged: one coin per asset.

Live 2026-12-17 10:50 (block 9725211): four cancelled MZ sells came back as a
single coin holding their exact sum, the cancel was never recognised, and the
safety latch stayed closed.
"""

import sys

import pytest
from offer_reconciliation import CANCELLED_PROVEN

import test_offer_reconciliation as base

from test_offer_reconciliation import (  # noqa: F401  (isolated_database fixture)
    AFTER,
    ASSET,
    AT,
    COIN,
    FEE_COIN,
    FEE_RETURN,
    OTHER_COIN,
    OTHER_RETURN,
    OTHER_TRADE,
    RETURN,
    SPEND,
    TRADE,
    TX,
    _cancel_context,
    _classify,
    _coin,
    _evidence,
    _intent,
    _offer,
    _persist_grouped_cancel_case,
    _transaction,
    isolated_database,
)

FILLED_TRADE = "ab" * 32


@pytest.fixture(autouse=True)
def _one_database_module(monkeypatch):
    """Make the code under test use the database the base helpers patch.

    Some earlier tests in a full run replace ``sys.modules["database"]``;
    reconcile_offer imports it at call time, and the base helpers hold the
    module they imported first.
    """

    monkeypatch.setitem(sys.modules, "database", base.database)


FILLED_COIN = "cd" * 32


def _flow(coin_id, asset_id, amount, kind="own"):
    return {
        "coin_id": coin_id,
        "asset_id": asset_id,
        "amount": amount,
        "address_kind": kind,
    }


def _case(side, *, created, fee_coin=(FEE_COIN, 100), amounts=(1000, 2000)):
    """Two same-side offers cancelled by one bundle that created ``created``."""

    asset = "xch" if side == "buy" else ASSET
    owners = ((TRADE, COIN), (OTHER_TRADE, OTHER_COIN))
    members, offers, spent, coins = [], [], [], {}
    for (trade_id, coin_id), amount in zip(owners, amounts):
        members.append(
            {
                "intent_id": f"intent:{trade_id[:4]}",
                "trade_id": trade_id,
                "selected_coin_ids": [coin_id],
                "request_timestamp": AT,
                "transaction_id": TX,
                "spend_identity": SPEND,
                "side": side,
                "offered_amount_atomic": str(amount),
                "requested_amount_atomic": "500",
            }
        )
        offers.append(
            _offer(
                status=3,
                trade_id=trade_id,
                selected_coin_ids=[coin_id],
                side=side,
                offered=amount,
                requested=500,
            )
        )
        spent.append(_flow(coin_id, asset, amount, "offer"))
        coins[coin_id] = _coin(
            coin_id,
            asset_id=asset,
            amount=amount,
            spent_height=42,
            transaction_id=TX,
            offer_id=trade_id,
        )
    if fee_coin:
        spent.append(_flow(fee_coin[0], "xch", fee_coin[1]))
        coins[fee_coin[0]] = _coin(
            fee_coin[0],
            asset_id="xch",
            amount=fee_coin[1],
            spent_height=42,
            transaction_id=TX,
        )
    for flow in created:
        coins[flow["coin_id"]] = _coin(
            flow["coin_id"],
            asset_id=flow["asset_id"],
            amount=flow["amount"],
            created_height=42,
            transaction_id=TX,
        )
    evidence = _evidence(
        offers=offers,
        transactions=[_transaction(spent=spent, created=created)],
        coins=coins,
    )
    context = _cancel_context(
        members=members, auxiliary_coin_ids=[fee_coin[0]] if fee_coin else []
    )
    return evidence, context


def _classify_member(evidence, context, index=0):
    member = context["members"][index]
    intent = _intent(
        trade_id=member["trade_id"],
        intent_id=member["intent_id"],
        coin_ids=tuple(member["selected_coin_ids"]),
        offered=member["offered_amount_atomic"],
        requested=member["requested_amount_atomic"],
        side=member["side"],
    )
    intent["offer_text_sha256"] = member["offer_text_sha256"]
    return _classify(evidence, intent=intent, cancel_context=context)


@pytest.mark.parametrize("index,coin_id", [(0, COIN), (1, OTHER_COIN)])
def test_sells_returned_as_one_merged_coin_are_proven_cancelled(index, coin_id):
    evidence, context = _case(
        "sell",
        created=[_flow(RETURN, ASSET, 3000), _flow(FEE_RETURN, "xch", 90)],
    )

    result = _classify_member(evidence, context, index)

    assert result["classification"] == CANCELLED_PROVEN
    assert result["fee_mojos"] == 10
    assert result["coin_rebindings"] == [
        {
            "input_coin_id": coin_id,
            "return_coin_id": RETURN,
            "asset_id": ASSET,
            "amount": 3000,
            "merged": True,
        }
    ]


def test_identically_sized_sells_returned_as_one_merged_coin_are_proven():
    evidence, context = _case(
        "sell",
        amounts=(1000, 1000),
        created=[_flow(RETURN, ASSET, 2000), _flow(FEE_RETURN, "xch", 90)],
    )

    result = _classify_member(evidence, context)

    assert result["classification"] == CANCELLED_PROVEN


def test_buys_merged_together_beside_separate_fee_change_are_proven():
    evidence, context = _case(
        "buy",
        created=[_flow(RETURN, "xch", 3000), _flow(FEE_RETURN, "xch", 90)],
    )

    result = _classify_member(evidence, context)

    assert result["classification"] == CANCELLED_PROVEN
    assert result["fee_mojos"] == 10
    assert result["coin_rebindings"][0]["return_coin_id"] == RETURN
    assert result["coin_rebindings"][0]["amount"] == 3000


def test_merged_return_without_a_fee_is_proven():
    evidence, context = _case(
        "sell", fee_coin=None, created=[_flow(RETURN, ASSET, 3000)]
    )

    result = _classify_member(evidence, context)

    assert result["classification"] == CANCELLED_PROVEN
    assert result["fee_mojos"] == 0


@pytest.mark.parametrize(
    "returned",
    [
        _flow(RETURN, ASSET, 2999),
        _flow(RETURN, ASSET, 3001),
        _flow(RETURN, ASSET, 3000, "external"),
    ],
    ids=["short", "over", "not-ours"],
)
def test_merged_return_must_be_our_coin_holding_the_exact_sum(returned):
    evidence, context = _case("sell", created=[returned, _flow(FEE_RETURN, "xch", 90)])

    result = _classify_member(evidence, context)

    assert result["classification"] != CANCELLED_PROVEN


def test_merged_return_with_an_unrelated_fill_in_the_same_block_is_proven():
    evidence, context = _case(
        "sell",
        created=[
            _flow(RETURN, ASSET, 3000),
            _flow(FEE_RETURN, "xch", 90),
            _flow(OTHER_RETURN, "xch", 700),
        ],
    )
    evidence["offer_history"]["records"].append(
        _offer(
            status=4,
            trade_id=FILLED_TRADE,
            selected_coin_ids=[FILLED_COIN],
            side="sell",
            offered=4000,
            requested=700,
        )
    )
    evidence["transaction_history"]["records"][0]["spent"].append(
        _flow(FILLED_COIN, ASSET, 4000, "offer")
    )
    evidence["coin_records"]["records"][FILLED_COIN] = _coin(
        FILLED_COIN,
        asset_id=ASSET,
        amount=4000,
        spent_height=42,
        transaction_id=TX,
        offer_id=FILLED_TRADE,
    )

    result = _classify_member(evidence, context)

    assert result["classification"] == CANCELLED_PROVEN
    assert result["fee_mojos"] == 10


def test_two_equal_merged_candidates_are_not_proof():
    evidence, context = _case(
        "sell",
        created=[
            _flow(RETURN, ASSET, 3000),
            _flow(OTHER_RETURN, ASSET, 3000),
            _flow(FEE_RETURN, "xch", 90),
        ],
    )

    result = _classify_member(evidence, context)

    assert result["classification"] != CANCELLED_PROVEN


def _persisted_buy_merged_with_its_fee_coin():
    """A buy whose XCH came back in one coin with the fee coin's change."""

    context, evidence = _persist_grouped_cancel_case(durable_auxiliary=[FEE_COIN])
    transaction = evidence["transaction_history"]["records"][0]
    transaction["created"] = [
        flow for flow in transaction["created"] if flow["asset_id"] != "xch"
    ] + [_flow(RETURN, "xch", 1090)]
    coins = evidence["coin_records"]["records"]
    del coins[FEE_RETURN]
    coins[RETURN]["amount"] = 1090
    return context, evidence


def _reconcile(context, evidence):
    # The base module's own references: some of its tests reload modules, and
    # its isolated_database fixture patches the database it imported.
    return base.reconcile_offer(
        "intent-task9", evidence=evidence, cancel_context=context, now=AFTER
    )


def test_merged_coin_is_stored_without_one_members_tier(isolated_database):  # noqa: F811
    result = _reconcile(*_persisted_buy_merged_with_its_fee_coin())

    assert result["classification"] == CANCELLED_PROVEN
    assert result["fee_mojos"] == 10
    assert base.database.get_offer(TRADE)["status"] == "cancelled"
    assert base.database.get_coin_state(COIN)["status"] == "spent"
    merged = base.database.get_coin_state(RETURN)
    assert (merged["status"], merged["amount_mojos"]) == ("free", 1090)
    assert (merged["designation"], merged["assigned_tier"]) == ("unknown", "none")


def test_merged_coin_already_in_use_does_not_block_the_next_member(
    isolated_database,  # noqa: F811
):
    """Every member names the same coin, so a later one can find it in use."""

    context, evidence = _persisted_buy_merged_with_its_fee_coin()
    assert base.database.upsert_coin(
        RETURN, "xch", 1090, designation="reserve", assigned_tier="none"
    )
    assert base.database.lock_coin(RETURN, "another-offer")

    result = _reconcile(context, evidence)

    assert result["classification"] == CANCELLED_PROVEN
    merged = base.database.get_coin_state(RETURN)
    assert (merged["status"], merged["trade_id"]) == ("locked", "another-offer")
    assert merged["designation"] == "reserve"
