from dataclasses import replace

import pytest

from coin_prep_batch_plan import (
    BatchConstraints,
    BatchPlan,
    BatchRefusal,
    CoinSnapshot,
    SelectableCoin,
    TargetOutput,
    plan_batch,
)


def coin(asset, name, amount, *, purpose="", selectable=True, protected=False):
    return SelectableCoin(asset, name, amount, purpose, selectable, protected)


def target(asset, purpose, amount, ordinal, rank=0):
    return TargetOutput(asset, purpose, rank, amount, ordinal)


def constraints(**changes):
    base = BatchConstraints({"xch": 100, "cat": 50}, fee_mojos=10)
    return replace(base, **changes)


def test_plan_is_deterministic_and_conserves_cat_with_external_xch_fee():
    snapshot = CoinSnapshot(
        (coin("cat", "c2", 800), coin("cat", "c1", 700), coin("xch", "f1", 30))
    )
    targets = (target("cat", "inner", 500, 1), target("cat", "inner", 500, 0))
    limits = constraints(reserve_floors={"xch": 0, "cat": 0})
    first = plan_batch(snapshot, targets, limits)
    second = plan_batch(snapshot, tuple(reversed(targets)), limits)
    assert first == second
    assert isinstance(first, BatchPlan)
    assert first.asset == "cat"
    assert first.source_coin_ids == ("c1", "c2")
    assert first.fee_source_id == "f1"
    assert sum(o.amount_mojos for o in first.outputs if o.asset == "cat") == 1500
    assert (
        sum(o.amount_mojos for o in first.outputs if o.asset == "xch") + first.fee_mojos
        == 30
    )


def test_ready_targets_reuse_distinct_coins_without_a_transaction():
    targets = (target("xch", "fee", 10, 0), target("xch", "fee", 10, 1))
    result = plan_batch(
        CoinSnapshot(
            (coin("xch", "b", 10, purpose="fee"), coin("xch", "a", 10, purpose="fee"))
        ),
        targets,
        constraints(fee_mojos=0, reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchPlan)
    assert result.transaction_required is False
    assert result.reused_coin_ids == ("a", "b")
    assert result.reused_target_ids == (("xch", 0), ("xch", 1))


def test_reused_target_identity_cannot_collide_between_assets():
    result = plan_batch(
        CoinSnapshot(
            (
                coin("xch", "x-ready", 10, purpose="tier"),
                coin("cat", "c-ready", 10, purpose="tier"),
            )
        ),
        (
            target("xch", "tier", 10, 0),
            target("cat", "tier", 10, 0),
        ),
        constraints(fee_mojos=0, reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchPlan)
    assert result.reused_target_ids == (("cat", 0), ("xch", 0))


def test_partial_reuse_never_selects_reused_or_protected_coins_as_sources():
    result = plan_batch(
        CoinSnapshot(
            (
                coin("xch", "ready", 20, purpose="mid"),
                coin("xch", "locked", 1000, protected=True),
                coin("xch", "source", 50),
            )
        ),
        (target("xch", "mid", 20, 0), target("xch", "mid", 20, 1)),
        constraints(fee_mojos=5, reserve_floors={"xch": 20, "cat": 0}),
    )
    assert isinstance(result, BatchPlan)
    assert result.reused_coin_ids == ("ready",)
    assert result.source_coin_ids == ("source",)
    assert "locked" not in result.source_coin_ids


@pytest.mark.parametrize(
    "bad_coins",
    [
        (coin("xch", "same", 10), coin("xch", "same", 20)),
        (coin("xch", "a", 0),),
        (coin("xch", "a", -1),),
    ],
)
def test_malformed_snapshots_are_refused(bad_coins):
    result = plan_batch(
        CoinSnapshot(bad_coins),
        (target("xch", "mid", 5, 0),),
        constraints(reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "INVALID_SNAPSHOT"


def test_fragmentation_over_input_cap_requests_bounded_prerequisite():
    result = plan_batch(
        CoinSnapshot(tuple(coin("xch", f"c{i:02}", 10) for i in range(6))),
        (target("xch", "mid", 45, 0),),
        constraints(max_asset_inputs=4, reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "INPUT_CAP_REQUIRES_PREREQUISITE"
    assert result.prerequisite_allowed is True


def test_fragmented_cat_funds_the_targets_its_capped_inputs_can_cover():
    """Live 2026-11-26: 102 CAT coins could not fund a whole 73-coin ladder in
    50 inputs, and CAT has no consolidation prerequisite, so prep was blocked.
    The batch now prepares the leading targets those inputs fund; the rest stay
    missing for the next round."""
    cat = tuple(coin("cat", f"c{i:02}", 10) for i in range(10))
    targets = tuple(target("cat", "mid", 15, i) for i in range(5))
    result = plan_batch(
        CoinSnapshot(cat + (coin("xch", "fee", 100),)),
        targets,
        constraints(max_asset_inputs=4, reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchPlan)
    assert result.asset == "cat"
    assert len(result.source_coin_ids) <= 4
    planned = [o for o in result.outputs if o.purpose == "mid"]
    assert [o.ordinal for o in planned] == [0, 1]
    cat_out = sum(o.amount_mojos for o in result.outputs if o.asset == "cat")
    assert cat_out == 10 * len(result.source_coin_ids)
    assert result.fee_source_id == "fee"


def test_fragmented_cat_keeps_refusing_when_one_target_exceeds_the_cap():
    result = plan_batch(
        CoinSnapshot(
            tuple(coin("cat", f"c{i:02}", 10) for i in range(10))
            + (coin("xch", "fee", 100),)
        ),
        (target("cat", "mid", 45, 0),),
        constraints(max_asset_inputs=4, reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "INPUT_CAP_REQUIRES_PREREQUISITE"


def test_fragmented_cat_rounds_converge_on_the_whole_ladder():
    coins = [coin("cat", f"c{i:02}", 10) for i in range(10)]
    coins.append(coin("xch", "fee", 10_000))
    targets = tuple(target("cat", "mid", 15, i) for i in range(5))
    limits = constraints(max_asset_inputs=4, reserve_floors={"xch": 0, "cat": 0})
    for _round in range(6):
        result = plan_batch(CoinSnapshot(tuple(coins)), targets, limits)
        assert isinstance(result, BatchPlan)
        if result.transaction_required is False:
            break
        spent = set(result.source_coin_ids) | {result.fee_source_id}
        coins = [c for c in coins if c.coin_id not in spent]
        for n, out in enumerate(result.outputs):
            purpose = "" if out.purpose in {"change", "fee_change"} else out.purpose
            coins.append(
                coin(out.asset, f"r{_round}-{n}", out.amount_mojos, purpose=purpose)
            )
    else:
        pytest.fail("prep rounds did not converge")
    assert len(result.reused_target_ids) == 5


def _replay_rounds(coins, targets, limits, rounds=8):
    plans = []
    for number in range(rounds):
        result = plan_batch(CoinSnapshot(tuple(coins)), targets, limits)
        assert isinstance(result, BatchPlan), result
        if result.transaction_required is False:
            return plans, result
        plans.append(result)
        spent = set(result.source_coin_ids) | {result.fee_source_id}
        coins = [c for c in coins if c.coin_id not in spent]
        for n, out in enumerate(result.outputs):
            purpose = "" if out.purpose in {"change", "fee_change"} else out.purpose
            coins.append(
                coin(out.asset, f"r{number}-{n}", out.amount_mojos, purpose=purpose)
            )
    pytest.fail("prep rounds did not converge")


def test_fragmented_cat_consolidates_when_no_target_fits_the_cap():
    """Live shape: the ladder fits in round one, but the exact-sum top-up then
    needs more remaining fragments than one capped batch can spend. A bounded
    CAT consolidation (smallest capped cohort -> one change coin) unblocks it."""
    coins = [coin("cat", f"c{i:02}", 10) for i in range(10)]
    coins.append(coin("xch", "fee", 10_000))
    targets = (
        target("cat", "mid", 15, 0),
        target("cat", "mid", 15, 1),
        target("cat", "top", 70, 2, rank=1),
    )
    limits = constraints(
        max_asset_inputs=4,
        reserve_floors={"xch": 0, "cat": 0},
        allow_bounded_prerequisite=True,
    )
    plans, final = _replay_rounds(coins, targets, limits)
    assert len(final.reused_target_ids) == 3
    consolidations = [p for p in plans if all(o.ordinal < 0 for o in p.outputs)]
    assert len(consolidations) == 1
    merge = consolidations[0]
    assert merge.asset == "cat" and len(merge.source_coin_ids) == 4
    assert merge.fee_source_id is not None
    assert [o.amount_mojos for o in merge.outputs if o.asset == "cat"] == [40]
    assert all(len(p.source_coin_ids) <= 4 for p in plans)


def test_cat_consolidation_is_not_planned_for_an_unfundable_target():
    coins = tuple(coin("cat", f"c{i:02}", 10) for i in range(10)) + (
        coin("xch", "fee", 100),
    )
    too_large = plan_batch(
        CoinSnapshot(coins),
        (target("cat", "top", 101, 0),),
        constraints(
            max_asset_inputs=4,
            reserve_floors={"xch": 0, "cat": 0},
            allow_bounded_prerequisite=True,
        ),
    )
    assert isinstance(too_large, BatchRefusal)
    assert too_large.code == "INSUFFICIENT_SOURCES"


def test_output_cap_refuses_before_selecting_inputs():
    result = plan_batch(
        CoinSnapshot((coin("cat", "cat-source", 1000), coin("xch", "fee", 100))),
        tuple(target("cat", "mid", 10, i) for i in range(5)),
        constraints(max_outputs=4, reserve_floors={"xch": 0, "cat": 0}),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "OUTPUT_CAP_EXCEEDED"


def test_reserve_floor_counts_fee_and_refuses_erosion():
    result = plan_batch(
        CoinSnapshot((coin("xch", "source", 100),)),
        (target("xch", "mid", 80, 0),),
        constraints(reserve_floors={"xch": 95, "cat": 0}, fee_mojos=10),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "RESERVE_FLOOR"


def test_cat_without_separate_fee_source_requests_compatibility_prerequisite():
    result = plan_batch(
        CoinSnapshot(
            (
                coin("cat", "cat-source", 1_000),
                coin("xch", "only-xch", 10, purpose="fee"),
            )
        ),
        (target("cat", "mid", 100, 0), target("xch", "fee", 10, 0)),
        constraints(reserve_floors={"xch": 0, "cat": 0}, fee_mojos=10),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "FEE_SOURCE_REQUIRED"
    assert result.prerequisite_allowed is True


def test_protected_balance_cannot_satisfy_reserve_floor():
    result = plan_batch(
        CoinSnapshot(
            (
                coin("xch", "source", 100),
                coin("xch", "offer-locked", 1_000, protected=True),
            )
        ),
        (target("xch", "mid", 80, 0),),
        constraints(reserve_floors={"xch": 95, "cat": 0}, fee_mojos=10),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "RESERVE_FLOOR"


def test_protected_coin_neither_satisfies_the_floor_nor_is_spent():
    """The floor is enforced by spendable value; a reconciliation-protected
    coin cannot stand in for it."""
    snapshot = CoinSnapshot(
        (
            coin("xch", "source", 20),
            coin("xch", "claimed", 30, purpose="protected", protected=True),
        )
    )
    refused = plan_batch(
        snapshot,
        (target("xch", "mid", 10, 0),),
        constraints(reserve_floors={"xch": 30, "cat": 0}, fee_mojos=10),
    )
    assert isinstance(refused, BatchRefusal)
    assert refused.code == "RESERVE_FLOOR"
    planned = plan_batch(
        snapshot,
        (target("xch", "mid", 10, 0),),
        constraints(reserve_floors={"xch": 5, "cat": 0}, fee_mojos=5),
    )
    assert isinstance(planned, BatchPlan)
    assert planned.source_coin_ids == ("source",)


def test_equal_outputs_remain_separate_planned_outputs():
    result = plan_batch(
        CoinSnapshot((coin("xch", "source", 100),)),
        tuple(target("xch", "mid", 20, i) for i in range(3)),
        constraints(reserve_floors={"xch": 0, "cat": 0}, fee_mojos=0),
    )
    trading = [o for o in result.outputs if o.purpose == "mid"]
    assert [o.amount_mojos for o in trading] == [20, 20, 20]
    assert [o.ordinal for o in trading] == [0, 1, 2]


def test_observed_size_fixture_needs_one_cat_then_one_xch_batch():
    xch_targets = tuple(target("xch", "tier", 10, i) for i in range(126))
    cat_targets = tuple(target("cat", "tier", 10, i) for i in range(76))
    limits = constraints(max_outputs=128, reserve_floors={"xch": 0, "cat": 0})
    first = plan_batch(
        CoinSnapshot(
            (
                coin("cat", "cat-source", 1000),
                coin("xch", "fee", 20),
                coin("xch", "x-source", 2000),
            )
        ),
        xch_targets + cat_targets,
        limits,
    )
    assert isinstance(first, BatchPlan) and first.asset == "cat"
    prepared_cat = tuple(
        coin("cat", f"prepared-{i}", 10, purpose="tier") for i in range(76)
    )
    second = plan_batch(
        CoinSnapshot(prepared_cat + (coin("xch", "x-source", 2000),)),
        xch_targets + cat_targets,
        limits,
    )
    assert isinstance(second, BatchPlan) and second.asset == "xch"
    assert len(first.outputs) <= 128 and len(second.outputs) <= 128


def test_output_trim_prepares_leading_targets_that_fit_the_output_limit():
    targets = tuple(target("xch", "inner", 10, i) for i in range(5))
    snapshot = CoinSnapshot((coin("xch", "big", 1000),))
    limits = constraints(reserve_floors={"xch": 0, "cat": 0})
    full = plan_batch(snapshot, targets, limits)
    trimmed = plan_batch(
        snapshot, targets, replace(limits, max_outputs=3, trim_to_max_outputs=True)
    )
    assert isinstance(full, BatchPlan) and isinstance(trimmed, BatchPlan)
    assert len(full.outputs) == 6
    assert len(trimmed.outputs) == 3
    assert [o.ordinal for o in trimmed.outputs if o.ordinal >= 0] == [0, 1]
    change = [o for o in trimmed.outputs if o.purpose == "change"]
    assert change[0].amount_mojos == 1000 - 20 - 10


def test_output_trim_keeps_room_for_cat_and_fee_change():
    targets = tuple(target("cat", "inner", 10, i) for i in range(5))
    snapshot = CoinSnapshot((coin("cat", "c", 100), coin("xch", "fee", 100)))
    limits = constraints(
        reserve_floors={"xch": 0, "cat": 0}, max_outputs=4, trim_to_max_outputs=True
    )
    trimmed = plan_batch(snapshot, targets, limits)
    assert isinstance(trimmed, BatchPlan)
    assert len(trimmed.outputs) == 4
    assert sum(o.ordinal >= 0 for o in trimmed.outputs) == 2
    too_small = plan_batch(snapshot, targets, replace(limits, max_outputs=2))
    assert isinstance(too_small, BatchRefusal)
    assert too_small.code == "OUTPUT_CAP_EXCEEDED"


def test_output_limit_without_trim_still_refuses():
    targets = tuple(target("xch", "inner", 10, i) for i in range(5))
    result = plan_batch(
        CoinSnapshot((coin("xch", "big", 1000),)),
        targets,
        constraints(reserve_floors={"xch": 0, "cat": 0}, max_outputs=3),
    )
    assert isinstance(result, BatchRefusal)
    assert result.code == "OUTPUT_CAP_EXCEEDED"


def test_shared_prep_constraints_trim_a_hundred_offer_cat_ladder():
    """Live 2026-12-10: 151 CAT tier targets (100 sell offers plus spares)
    must start with the leading 126 that fit beside CAT and fee change,
    not refuse the whole ladder with OUTPUT_CAP_EXCEEDED."""
    from coin_prep_fee_pricing import prep_batch_constraints

    targets = tuple(target("cat", "inner", 10, i) for i in range(151))
    snapshot = CoinSnapshot((coin("cat", "c", 5000), coin("xch", "fee", 100)))
    plan = plan_batch(
        snapshot, targets, prep_batch_constraints({"xch": 0, "cat": 0}, 10)
    )
    assert isinstance(plan, BatchPlan)
    assert len(plan.outputs) == 128
    assert sum(o.ordinal >= 0 for o in plan.outputs) == 126
