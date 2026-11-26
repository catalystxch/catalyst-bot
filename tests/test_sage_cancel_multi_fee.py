"""Multi-coin fee funding for one native Sage bulk cancellation cohort.

The v1 contract funds a cohort from exactly one fee-pool coin.  The v2
contract (``sage_native_cancel_offers_zero_plus_fees_v2``) lets several pool
coins fund one transaction so a whole book can be cancelled at once.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import legacy_startup_recovery
import mutation_gate
import offer_manager
import sage_cancel_contract
import wallet
import wallet_sage
from coin_manager import FeeCoinPool
from offer_manager import OfferManager

V1 = "sage_native_cancel_offers_zero_plus_fee_v1"
V2 = "sage_native_cancel_offers_zero_plus_fees_v2"
XCH_0_001 = 1_000_000_000


def _ids(prefix: int, count: int) -> list[str]:
    return [f"{prefix + index:064x}" for index in range(count)]


def _pool(amounts: list[int], prefix: int = 0x9000) -> FeeCoinPool:
    pool = FeeCoinPool()
    pool.refresh(
        [
            {"coin_id": coin_id, "coin": {"amount": amount}}
            for coin_id, amount in zip(_ids(prefix, len(amounts)), amounts)
        ]
    )
    return pool


def _v2_effect(trade_count: int = 3, fee_count: int = 2) -> dict:
    return {
        "secure": True,
        "timeout": 60,
        "fee_mojos": 1_050_000_000,
        "batch": {
            "protocol": V2,
            "trade_ids": _ids(0x100, trade_count),
            "source_coin_ids": _ids(0x1000, trade_count),
            "fee_coin_ids": _ids(0x2000, fee_count),
        },
    }


def _v1_effect() -> dict:
    return {
        "secure": True,
        "timeout": 60,
        "fee_mojos": 678_000_000,
        "batch": {
            "protocol": V1,
            "trade_ids": _ids(0x100, 2),
            "source_coin_ids": _ids(0x1000, 2),
            "fee_coin_id": _ids(0x2000, 1)[0],
        },
    }


# ---------------------------------------------------------------------------
# FeeCoinPool multi-coin reservation
# ---------------------------------------------------------------------------


def test_reserve_covering_takes_the_fewest_largest_coins_atomically():
    pool = _pool([300, 900, 500, 700])

    reservation = pool.reserve_covering(1_500)

    assert reservation is not None
    coin_ids, total, ticket = reservation
    # Largest first: 900 + 700 = 1600 covers 1500 with two coins.
    # The pool keeps its registry ``0x`` form; planners strip it.
    assert coin_ids == ["0x" + _ids(0x9000, 4)[1], "0x" + _ids(0x9000, 4)[3]]
    assert total == 1_600
    assert type(ticket) is int
    assert pool.reserved_count == 2
    assert pool.available_count == 2
    assert pool.available_amounts == [500, 300]


def test_reserve_covering_accepts_a_count_dependent_requirement():
    pool = _pool([400, 400, 400, 400])
    seen = []

    def required(count):
        seen.append(count)
        return 300 * count + 300

    reservation = pool.reserve_covering(required, min_coins=2)

    # 2 coins: 800 < 900; 3 coins: 1200 >= 1200.
    assert reservation is not None
    assert len(reservation[0]) == 3
    assert reservation[1] == 1_200
    assert seen == [2, 3]


def test_failed_multi_reserve_leaves_no_coin_reserved():
    pool = _pool([XCH_0_001] * 5)

    assert pool.reserve_covering(5 * XCH_0_001 + 1) is None
    assert pool.reserved_count == 0
    assert pool.available_count == 5

    # A requirement that becomes infeasible (``None``) also stops cleanly.
    assert pool.reserve_covering(lambda count: None if count > 1 else 10**18) is None
    assert pool.reserved_count == 0

    # The count bound is honoured without partial reservation.
    assert pool.reserve_covering(3 * XCH_0_001, max_coins=2) is None
    assert pool.reserved_count == 0


def test_reserve_covering_rejects_malformed_bounds_without_reserving():
    pool = _pool([XCH_0_001] * 3)
    for kwargs in (
        {"minimum": -1},
        {"minimum": True},
        {"minimum": 1, "min_coins": 0},
        {"minimum": 1, "max_coins": 0},
        {"minimum": 1, "min_coins": 3, "max_coins": 2},
    ):
        minimum = kwargs.pop("minimum")
        with pytest.raises(ValueError):
            pool.reserve_covering(minimum, **kwargs)
    assert pool.reserved_count == 0


def test_release_tickets_is_all_or_nothing():
    pool = _pool([XCH_0_001] * 4)
    coin_ids, _total, ticket = pool.reserve_covering(2 * XCH_0_001)

    assert pool.release_tickets(coin_ids, ticket + 1) is False
    assert pool.reserved_count == 2
    unreserved = next(
        "0x" + coin_id for coin_id in _ids(0x9000, 4) if "0x" + coin_id not in coin_ids
    )
    assert pool.release_tickets([*coin_ids, unreserved], ticket) is False
    assert pool.reserved_count == 2
    assert pool.release_tickets(coin_ids, ticket) is True
    assert pool.reserved_count == 0
    assert pool.release_tickets(coin_ids, ticket) is False


def test_reserve_covering_skips_coins_already_reserved():
    pool = _pool([XCH_0_001, 2 * XCH_0_001, 3 * XCH_0_001])
    single = pool.reserve(minimum_amount_mojos=3 * XCH_0_001)

    coin_ids, total, _ticket = pool.reserve_covering(3 * XCH_0_001)

    assert single not in coin_ids
    assert total == 3 * XCH_0_001
    assert pool.available_count == 0


# ---------------------------------------------------------------------------
# Contract validation
# ---------------------------------------------------------------------------


def test_contract_helper_returns_ordered_fee_coin_ids_for_v1_and_v2():
    v1 = _v1_effect()["batch"]
    v2 = _v2_effect(fee_count=3)["batch"]

    assert sage_cancel_contract.batch_fee_coin_ids(v1) == [v1["fee_coin_id"]]
    assert sage_cancel_contract.batch_fee_coin_ids(v2) == v2["fee_coin_ids"]
    assert sage_cancel_contract.SAGE_NATIVE_CANCEL_V1 == V1
    assert sage_cancel_contract.SAGE_NATIVE_CANCEL_V2 == V2
    assert sage_cancel_contract.SAGE_NATIVE_CANCEL_PROTOCOLS == frozenset({V1, V2})


def _malformed_v2_effects():
    def mutate(fn):
        effect = _v2_effect()
        fn(effect["batch"])
        return effect

    first_source = _ids(0x1000, 3)[0]
    yield "empty", mutate(lambda b: b.__setitem__("fee_coin_ids", []))
    yield (
        "single",
        mutate(lambda b: b.__setitem__("fee_coin_ids", b["fee_coin_ids"][:1])),
    )
    yield (
        "duplicate",
        mutate(lambda b: b.__setitem__("fee_coin_ids", [b["fee_coin_ids"][0]] * 2)),
    )
    yield (
        "overlap",
        mutate(
            lambda b: b.__setitem__(
                "fee_coin_ids", [b["fee_coin_ids"][0], first_source]
            )
        ),
    )
    yield "extra_key", mutate(lambda b: b.__setitem__("fee_mojos", 1))
    yield (
        "both_keys",
        mutate(lambda b: b.__setitem__("fee_coin_id", _ids(0x3000, 1)[0])),
    )
    yield (
        "v2_with_v1_key",
        mutate(
            lambda b: (
                b.pop("fee_coin_ids"),
                b.__setitem__("fee_coin_id", _ids(0x3000, 1)[0]),
            )
        ),
    )
    yield (
        "not_list",
        mutate(lambda b: b.__setitem__("fee_coin_ids", tuple(b["fee_coin_ids"]))),
    )
    yield (
        "uppercase",
        mutate(
            lambda b: b.__setitem__("fee_coin_ids", ["A" * 64, b["fee_coin_ids"][1]])
        ),
    )
    yield (
        "prefixed",
        mutate(
            lambda b: b.__setitem__(
                "fee_coin_ids", ["0x" + b["fee_coin_ids"][0], b["fee_coin_ids"][1]]
            )
        ),
    )
    yield (
        "non_hex",
        mutate(
            lambda b: b.__setitem__("fee_coin_ids", ["z" * 64, b["fee_coin_ids"][1]])
        ),
    )
    yield (
        "non_string",
        mutate(lambda b: b.__setitem__("fee_coin_ids", [7, b["fee_coin_ids"][1]])),
    )
    v1_with_list = _v1_effect()
    v1_with_list["batch"]["fee_coin_ids"] = [v1_with_list["batch"].pop("fee_coin_id")]
    yield "v1_with_v2_key", v1_with_list
    unknown = _v2_effect()
    unknown["batch"]["protocol"] = "sage_native_cancel_offers_zero_plus_fees_v3"
    yield "unknown_protocol", unknown


VALIDATORS = {
    "offer_manager": OfferManager._is_exact_cancel_wallet_effect,
    "mutation_gate": mutation_gate._is_exact_cancel_wallet_effect,
    "contract": sage_cancel_contract.is_exact_cancel_wallet_effect,
}


@pytest.mark.parametrize("validator", sorted(VALIDATORS))
def test_v1_and_v2_effects_are_accepted_by_every_wallet_effect_validator(validator):
    check = VALIDATORS[validator]
    v1 = _v1_effect()
    v2 = _v2_effect(trade_count=48, fee_count=12)

    assert check(v1) is True
    assert check(v1, trade_id=v1["batch"]["trade_ids"][1], cohort_size=2) is True
    assert check(v2) is True
    assert check(v2, trade_id=v2["batch"]["trade_ids"][47], cohort_size=48) is True
    assert check(v2, cohort_size=47) is False
    assert check(v2, trade_id="f" * 64) is False
    assert check({"secure": True, "timeout": 60, "fee_mojos": None}) is True


@pytest.mark.parametrize("validator", sorted(VALIDATORS))
@pytest.mark.parametrize(
    "case,effect",
    list(_malformed_v2_effects()),
    ids=lambda v: v if type(v) is str else "",
)
def test_malformed_v2_effect_is_rejected_by_every_validator(validator, case, effect):
    assert VALIDATORS[validator](copy.deepcopy(effect)) is False, case
    assert sage_cancel_contract.batch_fee_coin_ids(effect["batch"]) is None, case


# ---------------------------------------------------------------------------
# Fee, capacity and the per-transaction cost cap
# ---------------------------------------------------------------------------


@pytest.fixture
def sage_fee(monkeypatch):
    monkeypatch.setattr(offer_manager, "get_wallet_type", lambda: "sage")
    monkeypatch.setattr(
        offer_manager, "get_effective_transaction_fee_mojos", lambda: 13_079_100
    )


def test_fee_counts_every_fee_coin_as_an_input(sage_fee):
    fee = OfferManager._sage_bulk_cancel_fee_mojos

    assert fee(4) == 1_050_000_000
    assert fee(4, 1) == 1_050_000_000
    # 48 members + 12 fee coins = 60 inputs.
    assert fee(48, 12) == (20_000_000 + 60 * 31_000_000) * 6
    with pytest.raises(ValueError):
        fee(4, 0)
    with pytest.raises(ValueError):
        fee(4, True)


def test_cost_cap_is_conservative_half_of_the_block_limit():
    assert sage_cancel_contract.MAX_BLOCK_COST == 11_000_000_000
    assert sage_cancel_contract.SAFE_CANCEL_COST_CAP == 5_500_000_000
    assert sage_cancel_contract.estimated_cancel_cost(176) <= 5_500_000_000
    assert sage_cancel_contract.estimated_cancel_cost(177) > 5_500_000_000


def test_capacity_uses_the_sum_of_available_fee_coins(sage_fee):
    manager = OfferManager()
    manager._fee_pool = _pool([XCH_0_001] * 73)

    # The live pool cannot fund even 4 members from one coin, but its sum can
    # fund the whole 48-offer book in one transaction.
    assert manager.get_sage_bulk_cancel_capacity(48) == 48
    # Unbounded, the cost cap (176 inputs) decides: 143 members + 33 coins.
    assert manager.get_sage_bulk_cancel_capacity() == 143
    # Capacity is a read: nothing is reserved.
    assert manager._fee_pool.reserved_count == 0


def test_capacity_with_a_small_pool_is_bounded_by_its_sum(sage_fee):
    manager = OfferManager()
    manager._fee_pool = _pool([XCH_0_001] * 10)

    # 10 coins fund 6 * (20M + (n + 10) * 31M) <= 10e9  ->  n <= 43.
    assert manager.get_sage_bulk_cancel_capacity() == 43


def test_capacity_respects_cost_cap_even_for_one_huge_coin(sage_fee):
    manager = OfferManager()
    manager._fee_pool = _pool([10**15])

    # One fee input leaves room for 175 members under the 5.5e9 cost cap.
    assert manager.get_sage_bulk_cancel_capacity() == 175


def test_capacity_falls_back_to_largest_coin_for_minimal_pools(sage_fee):
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(largest_available_amount=1_120_000_000)

    assert manager.get_sage_bulk_cancel_capacity() == 4


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _members(monkeypatch, count: int) -> list[tuple]:
    trade_ids = _ids(0x100, count)
    coins = dict(zip(trade_ids, _ids(0x1000, count)))
    monkeypatch.setattr(
        offer_manager.database,
        "get_offer",
        lambda trade_id: {"coin_id": "0x" + coins[trade_id]},
    )
    return [
        (SimpleNamespace(trade_id=trade_id), 1, f"member-{index}")
        for index, trade_id in enumerate(trade_ids)
    ]


def test_48_member_cohort_gets_one_v2_contract_from_the_live_pool(
    sage_fee, monkeypatch
):
    manager = OfferManager()
    manager._fee_pool = _pool([XCH_0_001] * 73)
    members = _members(monkeypatch, 48)

    contract = manager._plan_sage_bulk_cancel(members)

    assert contract is not None
    assert set(contract) == {
        "protocol",
        "trade_ids",
        "source_coin_ids",
        "fee_coin_ids",
        "fee_mojos",
    }
    assert contract["protocol"] == V2
    assert contract["trade_ids"] == _ids(0x100, 48)
    assert contract["source_coin_ids"] == _ids(0x1000, 48)
    # 11 coins fund 11e9 < 6 * (20M + 59 * 31M); 12 coins fund the 60-input fee.
    assert len(contract["fee_coin_ids"]) == 12
    assert contract["fee_mojos"] == (20_000_000 + 60 * 31_000_000) * 6
    assert contract["fee_mojos"] <= 12 * XCH_0_001
    assert manager._fee_pool.reserved_count == 12
    assert set(contract["fee_coin_ids"]).isdisjoint(contract["source_coin_ids"])


def test_single_coin_case_still_emits_v1_unchanged(sage_fee, monkeypatch):
    manager = OfferManager()
    manager._fee_pool = _pool([XCH_0_001, 20 * XCH_0_001, XCH_0_001])
    members = _members(monkeypatch, 48)

    contract = manager._plan_sage_bulk_cancel(members)

    assert contract == {
        "protocol": V1,
        "trade_ids": _ids(0x100, 48),
        "source_coin_ids": _ids(0x1000, 48),
        "fee_coin_id": _ids(0x9000, 3)[1],
        "fee_mojos": (20_000_000 + 49 * 31_000_000) * 6,
    }
    assert manager._fee_pool.reserved_count == 1


def test_insufficient_pool_sum_plans_nothing_and_reserves_nothing(
    sage_fee, monkeypatch
):
    manager = OfferManager()
    manager._fee_pool = _pool([XCH_0_001] * 5)
    members = _members(monkeypatch, 48)

    assert manager._plan_sage_bulk_cancel(members) is None
    assert manager._fee_pool.reserved_count == 0


def test_cohort_over_the_cost_cap_plans_nothing(sage_fee, monkeypatch):
    manager = OfferManager()
    manager._fee_pool = _pool([10**15])
    members = _members(monkeypatch, 176)

    assert manager._plan_sage_bulk_cancel(members) is None
    assert manager._fee_pool.reserved_count == 0


def test_v2_plan_releases_every_reserved_coin_when_a_fee_coin_is_a_source(
    sage_fee, monkeypatch
):
    manager = OfferManager()
    members = _members(monkeypatch, 3)
    # The pool (wrongly) contains one of the offer's own locked coins.
    pool = FeeCoinPool()
    pool.refresh(
        [
            {"coin_id": _ids(0x1000, 3)[0], "coin": {"amount": 600_000_000}},
            {"coin_id": _ids(0x9000, 1)[0], "coin": {"amount": 600_000_000}},
        ]
    )
    manager._fee_pool = pool

    assert manager._plan_sage_bulk_cancel(members) is None
    assert pool.reserved_count == 0


# ---------------------------------------------------------------------------
# Wallet adapter
# ---------------------------------------------------------------------------


def _sage_cancel_calls(fee_kwargs: dict, source_coin_ids=None):
    trade_ids = ["a" * 64, "b" * 64]
    source_coin_ids = source_coin_ids or ["c" * 64, "d" * 64]
    requests = []
    roots = []

    def sage_post(endpoint, payload, **_kwargs):
        requests.append((endpoint, payload))
        if endpoint == "cancel_offers":
            return {
                "summary": {"fee": 0, "inputs": [{"coin_id": "1"}]},
                "coin_spends": ["cancel"],
            }
        return {
            "summary": {"fee": 25, "inputs": [{"coin_id": "2"}]},
            "coin_spends": ["fee"],
        }

    def validate(result, expected_fee, expected_root_ids=None):
        roots.append((expected_fee, expected_root_ids))
        return result

    with (
        patch.object(wallet_sage, "_require_signing_capability", return_value=True),
        patch.object(wallet_sage, "_sage_post", side_effect=sage_post),
        patch.object(
            wallet_sage, "_validate_cancel_unsigned_component", side_effect=validate
        ),
        patch.object(
            wallet_sage,
            "_submit_coin_spends_if_needed",
            return_value={"success": True, "transaction_id": "f" * 64},
        ) as submit,
    ):
        results = wallet_sage.cancel_offers_batch(
            trade_ids,
            fee_mojos=25,
            source_coin_ids=source_coin_ids,
            **fee_kwargs,
        )
    return trade_ids, requests, roots, submit, results


def test_sage_adapter_funds_one_cancel_from_several_fee_coins():
    fee_ids = ["e" * 64, "f" * 64, "9" * 64]
    _trade_ids, requests, roots, submit, _results = _sage_cancel_calls(
        {"fee_coin_ids": fee_ids}
    )

    assert [endpoint for endpoint, _ in requests] == [
        "cancel_offers",
        "create_transaction",
    ]
    assert requests[0][1]["fee"] == "0"
    assert requests[1][1]["selected_coin_ids"] == fee_ids
    assert requests[1][1]["actions"] == [{"type": "fee", "amount": "25"}]
    assert roots == [
        (0, ["c" * 64, "d" * 64]),
        (25, fee_ids),
        (25, ["c" * 64, "d" * 64, *fee_ids]),
    ]
    submit.assert_called_once()


def test_sage_adapter_single_fee_coin_path_is_unchanged():
    _trade_ids, requests, roots, submit, _results = _sage_cancel_calls(
        {"fee_coin_id": "e" * 64}
    )

    assert requests[1][1]["selected_coin_ids"] == ["e" * 64]
    assert roots[-1] == (25, ["c" * 64, "d" * 64, "e" * 64])
    submit.assert_called_once()


@pytest.mark.parametrize(
    "fee_kwargs",
    [
        {"fee_coin_ids": []},
        {"fee_coin_ids": ["e" * 64, "e" * 64]},
        {"fee_coin_ids": ["e" * 64, "c" * 64]},
        {"fee_coin_ids": ("e" * 64, "f" * 64)},
        {"fee_coin_ids": ["e" * 64, "nothex"]},
        {"fee_coin_id": "e" * 64, "fee_coin_ids": ["f" * 64, "9" * 64]},
    ],
)
def test_sage_adapter_refuses_malformed_fee_coin_lists_before_any_rpc(fee_kwargs):
    trade_ids, requests, _roots, submit, results = _sage_cancel_calls(fee_kwargs)

    assert requests == []
    submit.assert_not_called()
    assert {results[trade_id]["outcome"] for trade_id in trade_ids} == {"CANCEL_FAILED"}


def test_wallet_facade_forwards_fee_coin_ids_only_when_supplied(monkeypatch):
    calls = []

    def continuation(*_args, callback_kwargs, **_kwargs):
        calls.append(callback_kwargs)
        return {}

    monkeypatch.setattr(wallet, "_run_offer_operation_continuation", continuation)
    common = {
        "source_coin_ids": ["c" * 64],
        "_cancel_continuation": object(),
        "_cancel_operation_id": "op",
        "_cancel_intent_id": "intent",
        "_cancel_trade_id": "a" * 64,
    }

    wallet.cancel_offers_batch(["a" * 64], fee_coin_id="e" * 64, **common)
    wallet.cancel_offers_batch(["a" * 64], fee_coin_ids=["e" * 64, "f" * 64], **common)

    assert calls == [
        {"source_coin_ids": ["c" * 64], "fee_coin_id": "e" * 64},
        {
            "source_coin_ids": ["c" * 64],
            "fee_coin_id": None,
            "fee_coin_ids": ["e" * 64, "f" * 64],
        },
    ]


# ---------------------------------------------------------------------------
# Startup recovery identifies v1 and v2 native cohorts alike
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "protocols,accepted",
    [
        ([V1, V1], True),
        ([V2, V2], True),
        ([V1, V2], False),
        ([V2, "sage_native_cancel_offers_zero_plus_fees_v3"], False),
    ],
)
def test_legacy_startup_native_bulk_manifest_accepts_single_v1_or_v2(
    protocols, accepted
):
    cohort_id = "cancel-cohort:" + "1" * 64
    operation_ids = [f"cancel:{trade_id}" for trade_id in _ids(0x100, 2)]
    manifest = {
        "cohort_id": cohort_id,
        "member_count": 2,
        "members": [{"operation_id": operation_id} for operation_id in operation_ids],
    }
    database_module = SimpleNamespace(
        get_offer_cancel_cohort_manifest=lambda requested: (
            manifest if requested == cohort_id else None
        ),
        validate_offer_cancel_cohort_manifest=lambda value: value,
        get_offer_cancel_cohort_prepared_events=lambda requested: [
            {
                "operation_id": operation_id,
                "evidence_json": json.dumps(
                    {
                        "cohort_id": cohort_id,
                        "wallet_effect": {"batch": {"protocol": protocol}},
                    }
                ),
            }
            for operation_id, protocol in zip(operation_ids, protocols)
        ],
    )
    blocker = {
        "operation_id": operation_ids[0],
        "evidence_json": json.dumps({"cohort_id": cohort_id}),
    }

    result = legacy_startup_recovery._native_bulk_cancel_manifest(
        blocker, database_module
    )

    assert (result is manifest) is accepted
