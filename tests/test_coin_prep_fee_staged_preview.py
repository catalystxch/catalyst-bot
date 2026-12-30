"""Full read-only runtime preview must price future stages and cancellation."""

import json
from importlib import import_module

import pytest

import database
import fee_approval_test_utils as utils
from fee_staged_preview_utils import prepare_unsigned_wallet


@pytest.fixture
def staged(tmp_path, monkeypatch):
    yield_from = utils.live_reads(tmp_path, monkeypatch)
    state = next(yield_from)
    utils.economic_reads(state, monkeypatch)
    runtime = import_module("coin_prep_fee_runtime")
    service = import_module("coin_prep_fee_approval")
    pricing = import_module("coin_prep_fee_pricing")
    monkeypatch.setattr(runtime, "cfg", state["config"])
    state["now"] = 1000
    monkeypatch.setattr(service, "_now", lambda: state["now"])
    monkeypatch.setattr(pricing, "_now", lambda: state["now"])

    def quote(cost, target_seconds):
        if state.get("quote_hook"):
            state["quote_hook"]()
        return {
            "available": True,
            "fee_mojos": 20,
            "source": "coinset",
            "cost": cost,
            "target_seconds": target_seconds,
            "observed_at": 1000,
            "expires_at": 1060,
        }

    monkeypatch.setattr(service, "quote_fee", quote)
    monkeypatch.setattr(pricing, "quote_fee", quote)
    state["quote"] = quote
    prepare_unsigned_wallet(state, monkeypatch)
    yield state
    try:
        next(yield_from)
    except StopIteration:
        pass


def preview(options=None):
    function = getattr(
        import_module("coin_prep_fee_approval"), "preview_coin_prep_fees", None
    )
    assert callable(function), "full staged runtime fee preview is missing"
    return function({} if options is None else options)


def test_runtime_preview_prices_exact_cat_future_native_and_protected_cancels(staged):
    result = preview()
    assert result["available"] is True and result["funded"] is True
    assert result["dispatch_authorized"] is False
    assert result["target_seconds"] == 300
    assert [
        (s["stage_id"], s["cost_kind"], s["cancellation"], s["transaction_count_max"])
        for s in result["stages"]
    ] == [
        ("prep_cat", "exact_unsigned", False, 1),
        ("prep_xch", "projected", False, 1),
        ("cancel_xch", "projected", True, 1),
        ("cancel_cat", "projected", True, 1),
    ]
    assert result["estimated_preparation_fee_mojos"] == 40
    assert result["estimated_cancellation_fee_mojos"] == 40
    assert result["estimated_total_fee_mojos"] == 80
    assert result["fee_coin_principal_mojos"] == 2_000_000_000
    assert result["fee_funding_mojos"] == 88_000_000_000
    assert (
        "native_output_ephemeral_spends"
        in result["stages"][1]["profile"]["assumptions"]
    )
    saved = database.get_coin_prep_fee_preview(result["preview_id"])
    assert json.loads(saved["quote_json"])["stages"] == result["stages"]
    assert not any(utils._counts().values())
    assert "validated_unsigned" not in json.dumps(
        result
    ) and "coin_spends" not in json.dumps(result)


@pytest.mark.parametrize(
    "options", [{"stages": []}, {"scope": {}}, {"funding": 100}, {"cost": 1}]
)
def test_client_authority_is_rejected_before_wallet_reads(staged, options):
    with pytest.raises(ValueError, match="FEE_PREP_OPTIONS_INVALID"):
        preview(options)
    assert staged["reads"] == [] and not staged.get("builds")


def test_projection_quote_unavailable_cannot_produce_confirmable_preview(
    staged, monkeypatch
):
    service = import_module("coin_prep_fee_approval")
    monkeypatch.setattr(service, "quote_fee", lambda *_a, **_k: {"available": False})
    result = preview()
    assert result["available"] is False
    assert result.get("preview_id") is None
    assert not any(utils._counts().values())


def test_changed_wallet_during_projected_quote_is_rejected_before_persistence(staged):
    calls = []

    def change_after_exact_quotes():
        calls.append(1)
        if len(calls) == 3:
            staged["identity"]["fingerprint"] = 12345

    staged["quote_hook"] = change_after_exact_quotes
    with pytest.raises(ValueError, match="FEE_WALLET_CONTEXT_CHANGED"):
        preview()
    assert (
        database.get_connection()
        .execute("SELECT COUNT(*) FROM coin_prep_fee_previews")
        .fetchone()[0]
        == 0
    )


def test_sage_bare_hex_unsigned_spends_can_supply_verified_projection_templates(
    staged, monkeypatch
):
    wallet = import_module("wallet")
    build = wallet.build_transaction_rpc

    def bare_hex(ids, actions):
        result = build(ids, actions)
        for spend in result["coin_spends"]:
            for key in ("puzzle_reveal", "solution"):
                spend[key] = spend[key].removeprefix("0x")
            for key in ("parent_coin_info", "puzzle_hash"):
                spend["coin"][key] = spend["coin"][key].removeprefix("0x")
        return result

    monkeypatch.setattr(wallet, "build_transaction_rpc", bare_hex)
    result = preview()
    assert result["available"] is True
    assert result["estimated_total_fee_mojos"] == 80
    assert not any(utils._counts().values())


def test_latency_cannot_refresh_original_quote_age_or_persist_confirmable_preview(
    staged,
):
    calls = []

    def expire_last_quote():
        calls.append(1)
        if len(calls) == 5:
            staged["now"] = 1060

    staged["quote_hook"] = expire_last_quote
    result = preview()
    assert (
        result["available"] is False and result["reason"] == "FEE_ESTIMATE_UNAVAILABLE"
    )
    assert result.get("preview_id") is None
    assert not any(utils._counts().values())


@pytest.mark.parametrize(
    "mode,stages,total",
    [
        ("buy_only", ["prep_xch", "cancel_xch"], 40),
        ("sell_only", ["prep_cat", "prep_xch", "cancel_cat"], 60),
    ],
)
def test_one_sided_previews_price_only_required_preparation_and_protection(
    staged, mode, stages, total
):
    staged["config"].LIQUIDITY_MODE = mode
    result = preview()
    assert result["available"] is True
    assert [stage["stage_id"] for stage in result["stages"]] == stages
    assert result["stages"][0]["cost_kind"] == "exact_unsigned"
    assert result["estimated_total_fee_mojos"] == total
    assert not any(utils._counts().values())


@pytest.mark.parametrize(
    "root_count,amount,maximum,total",
    [
        (61, 2_000_000_000, 1, 100),
        (153, 800_000_000, 3, 140),
        (61, 3_000_000_000, 0, 80),
    ],
)
def test_future_fragmentation_prices_every_bounded_prerequisite(
    staged, root_count, amount, maximum, total
):
    from chia_rs import Coin
    from fee_projection_test_utils import standard_puzzles

    native, _cat = standard_puzzles()
    staged["xch"] = []
    # Principal is 112b; total funding alone does not prove a 50-input
    # batch can fund it. A large enough cohort must not be overcharged.
    for index in range(root_count):
        coin = Coin(index.to_bytes(32, "big"), native.get_tree_hash(), amount)
        row = utils._coin(index + 1, str(coin.amount))
        row["coin_id"] = coin.name().hex()
        staged["xch"].append(row)
        staged["unsigned_roots"][coin.name().hex()] = (coin, native, None)
    result = preview()
    assert result["available"] is True and result["funded"] is True
    if maximum == 0:
        assert [stage["stage_id"] for stage in result["stages"]] == [
            "prep_cat",
            "prep_xch",
            "cancel_xch",
            "cancel_cat",
        ]
        assert result["estimated_total_fee_mojos"] == 80
        assert not any(utils._counts().values())
        return
    assert [stage["stage_id"] for stage in result["stages"]] == [
        "prep_cat",
        "prep_xch_consolidation",
        "prep_xch",
        "cancel_xch",
        "cancel_cat",
    ]
    consolidation = result["stages"][1]
    assert consolidation["cost_kind"] == "projected"
    assert consolidation["transaction_count_min"] == 1
    assert consolidation["transaction_count_max"] == maximum
    assert consolidation["profile"]["input_count_max"] == 50
    assert consolidation["profile"]["output_count_max"] == 1
    assert result["preparation_transaction_count_max"] == maximum + 2
    assert result["estimated_total_fee_mojos"] == total
    assert not any(utils._counts().values())


@pytest.mark.parametrize("mode", ["two_sided", "buy_only"])
def test_workflow_exceeding_worker_batch_limit_is_refused_before_initial_effect(
    staged, mode
):
    from chia_rs import Coin
    from fee_projection_test_utils import standard_puzzles

    native, _cat = standard_puzzles()
    staged["config"].LIQUIDITY_MODE = mode
    staged["xch"] = []
    for index in range(1670):
        coin = Coin(index.to_bytes(32, "big"), native.get_tree_hash(), 80_000_000)
        row = utils._coin(index, str(coin.amount))
        row["coin_id"] = coin.name().hex()
        staged["xch"].append(row)
        staged["unsigned_roots"][coin.name().hex()] = (coin, native, None)
    result = preview()
    assert result["available"] is False, result
    assert result["reason"] == "FEE_PREP_BATCH_LIMIT_EXCEEDED"
    assert result.get("preview_id") is None
    assert not any(utils._counts().values())


def _fragmented_cat_ladder(staged, coin_count, amount):
    """Distinct CAT tiers (no repeated sends) over many small CAT roots."""
    for tier in ("INNER", "MID", "OUTER", "EXTREME"):
        staged["config"].__dict__[f"SELL_{tier}_TIER_COUNT"] = 1
    staged["add_cat_roots"]([amount] * coin_count)


def test_fragmented_cat_preview_prices_every_later_cat_batch(staged):
    """Live 2026-11-26: a fragmented CAT wallet needs several capped CAT batches.

    90 x 300 CAT roots fund the 11,000 inner target in the exact first batch;
    the simulated planner then needs one more 50-root CAT batch (with its own
    XCH fee root) for the remaining tiers before the native stage.
    """
    _fragmented_cat_ladder(staged, 90, 300)
    result = preview()
    assert result["available"] is True and result["funded"] is True, result
    assert [
        (s["stage_id"], s["cost_kind"], s["transaction_count_max"])
        for s in result["stages"]
    ] == [
        ("prep_cat", "exact_unsigned", 1),
        ("prep_cat_remaining", "projected", 1),
        ("prep_xch", "projected", 1),
        ("cancel_xch", "projected", 1),
        ("cancel_cat", "projected", 4),
    ]
    later = result["stages"][1]
    assert later["transaction_count_min"] == 1
    # 50 CAT roots + 1 XCH fee root -> 3 tiers + CAT change + XCH fee change.
    assert later["profile"]["input_count_max"] == 51
    assert later["profile"]["output_count_max"] == 5
    assert "explicit_cat_split_outputs" in later["profile"]["assumptions"]
    assert "simulated_greedy_cat_rounds_max_shape" in later["profile"]["assumptions"]
    assert result["preparation_transaction_count_max"] == 3
    assert result["estimated_preparation_fee_mojos"] == 60
    assert not any(utils._counts().values())


def test_fragmented_cat_rounds_that_cannot_converge_are_refused(staged):
    # 1700 x 16 roots: even the first target needs many bounded CAT merges, so
    # the greedy rounds exceed the worker batch limit. Refuse before any effect
    # instead of approving a cap that would pause prep mid-way.
    _fragmented_cat_ladder(staged, 1700, 16)
    result = preview()
    assert result["available"] is False
    assert result["reason"] == "FEE_PREP_BATCH_LIMIT_EXCEEDED"
    assert result.get("preview_id") is None
    assert not any(utils._counts().values())


def _cost_cap(monkeypatch, cap):
    monkeypatch.setattr(
        import_module("coin_prep_fee_pricing"), "MAX_PREP_TRANSACTION_COST", cap
    )


def test_over_cap_exact_first_batch_is_replanned_with_fewer_outputs(
    staged, monkeypatch
):
    """The mempool rejects bundles over half a block; a too-costly exact batch
    must be replanned smaller, never priced or dispatched as one bundle."""
    staged["config"].BUY_EXTREME_TIER_COUNT = 1
    staged["config"].LIQUIDITY_MODE = "buy_only"
    runtime = import_module("coin_prep_fee_runtime")
    full = runtime.read_next_prep_fee_snapshot({})["pricing"]
    assert full["max_outputs"] is None and len(full["plan"].outputs) == 5
    cap = full["inspection"]["cost"] - 1
    _cost_cap(monkeypatch, cap)
    trimmed = runtime.read_next_prep_fee_snapshot({})["pricing"]
    assert trimmed["available"] is True
    assert trimmed["inspection"]["cost"] <= cap
    assert trimmed["max_outputs"] == 4
    assert sorted(o.ordinal for o in trimmed["plan"].outputs if o.ordinal >= 0) == [
        0,
        2,
        3,
    ]
    # The leftover target's conservative projection cannot fit this tiny cap,
    # so the preview refuses before any effect instead of under-pricing it.
    result = preview()
    assert result["available"] is False
    assert result["reason"] == "FEE_PREP_COST_CAP_EXCEEDED"
    assert result.get("preview_id") is None


def test_over_cap_projected_native_stage_is_split_into_fitting_batches(
    staged, monkeypatch
):
    staged["config"].BUY_EXTREME_TIER_COUNT = 1
    baseline = preview()
    assert [(s["stage_id"], s["transaction_count_max"]) for s in baseline["stages"]][
        :2
    ] == [("prep_cat", 1), ("prep_xch", 1)]
    native = baseline["stages"][1]
    _cost_cap(monkeypatch, native["cost"] - 1)
    result = preview()
    assert result["available"] is True, result
    split = result["stages"][1]
    assert split["stage_id"] == "prep_xch"
    assert split["transaction_count_max"] == 2
    assert split["cost"] <= native["cost"] - 1
    # Four targets in two batches: two targets plus change each.
    assert split["profile"]["output_count_max"] == 3
    assert "split_under_per_transaction_cost_cap" in split["profile"]["assumptions"]
    assert result["estimated_preparation_fee_mojos"] == 20 + 2 * 20
    assert result["preparation_transaction_count_max"] == 3


def test_over_cap_later_cat_shape_is_replayed_as_smaller_cat_batches(
    staged, monkeypatch
):
    _fragmented_cat_ladder(staged, 90, 300)
    baseline = preview()
    later = [s for s in baseline["stages"] if s["stage_id"] == "prep_cat_remaining"][0]
    assert later["transaction_count_max"] == 1
    _cost_cap(monkeypatch, later["cost"] - 1)
    result = preview()
    assert result["available"] is True, result
    split = [s for s in result["stages"] if s["stage_id"] == "prep_cat_remaining"][0]
    assert split["cost"] <= later["cost"] - 1
    assert split["transaction_count_max"] == 2
    assert split["profile"]["output_count_max"] < later["profile"]["output_count_max"]
    assert result["estimated_preparation_fee_mojos"] == (
        baseline["estimated_preparation_fee_mojos"] + 20
    )


def test_over_block_projected_native_stage_is_split_not_refused(staged, monkeypatch):
    """Issue #289: a single-batch shape over the 11G block limit used to stop
    the preview with FEE_PROJECTION_COST_UNAVAILABLE instead of splitting."""
    staged["config"].BUY_EXTREME_TIER_COUNT = 1
    baseline = preview()
    native = baseline["stages"][1]
    assert (native["stage_id"], native["transaction_count_max"]) == ("prep_xch", 1)
    single_outputs = native["profile"]["output_count_max"]
    projection = import_module("coin_prep_fee_projection")
    real = projection.project_standard_cost

    def over_block_when_unsplit(**profile):
        if (
            profile["cat_inputs"] == 0
            and profile["xch_outputs"] == single_outputs
            and profile.get("native_ephemeral_outputs") == single_outputs
        ):
            return projection._unavailable("FEE_PROJECTION_COST_EXCEEDS_BLOCK")
        return real(**profile)

    monkeypatch.setattr(projection, "project_standard_cost", over_block_when_unsplit)
    result = preview()
    assert result["available"] is True, result
    split = result["stages"][1]
    assert split["stage_id"] == "prep_xch"
    assert split["transaction_count_max"] == 2
    assert split["profile"]["output_count_max"] < single_outputs
    assert "split_under_per_transaction_cost_cap" in split["profile"]["assumptions"]


def test_unexecutable_projection_still_refuses_the_preview(staged, monkeypatch):
    staged["config"].BUY_EXTREME_TIER_COUNT = 1
    projection = import_module("coin_prep_fee_projection")
    monkeypatch.setattr(
        projection,
        "project_standard_cost",
        lambda **profile: projection._unavailable("FEE_PROJECTION_COST_UNAVAILABLE"),
    )
    result = preview()
    assert result["available"] is False
    assert result["reason"] == "FEE_PROJECTION_COST_UNAVAILABLE"
    assert result.get("preview_id") is None
