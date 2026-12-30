"""Real approved pricing/holds/worker must complete disclosed XCH prerequisites."""

import json
from importlib import import_module

import pytest
from chia_rs import Coin

import fee_approval_test_utils as utils
import fee_staged_preview_utils as unsigned_utils
from fee_projection_test_utils import standard_puzzles
from sage_offer_wire import decode_wallet_puzzle_hash, encode_wallet_puzzle_hash
from test_coin_prep_fee_worker_dispatch import active_worker  # noqa: F401
from test_coin_prep_fee_frozen_execution import approved  # noqa: F401


@pytest.mark.parametrize(
    "mode,root_count,amount,expected_batches,estimate,maximum_fee,reserve",
    [
        ("two_sided", 61, 2_000_000_000, 3, 100, 100, 40),
        ("two_sided", 153, 800_000_000, 4, 140, 140, 40),
        # The fixture has prior two-sided consent: its 40-mojo protection remains.
        ("buy_only", 61, 2_000_000_000, 2, 60, 80, 40),
        ("buy_only", 153, 800_000_000, 3, 100, 120, 40),
    ],
)
def test_disclosed_fragmented_stages_execute_with_exact_holds_and_confirmation(
    active_worker,
    monkeypatch,
    mode,
    root_count,
    amount,
    expected_batches,
    estimate,
    maximum_fee,
    reserve,
):
    # This would fail if pricing or hold reconstruction refused the very
    # prerequisite the public preview already charged/obtained consent for.
    state = active_worker
    database = import_module("database")
    service = import_module("coin_prep_fee_approval")
    from unsigned_effect_binding import _cat_puzzle_hash

    native, cat = standard_puzzles()
    address = encode_wallet_puzzle_hash(native.get_tree_hash(), "xch")
    monkeypatch.setattr(utils, "ADDRESS", address)
    monkeypatch.setattr(unsigned_utils, "ADDRESS", address)
    state["config"].LIQUIDITY_MODE = mode
    state["xch"] = []
    for index in range(root_count):
        coin = Coin(index.to_bytes(32, "big"), native.get_tree_hash(), amount)
        row = utils._coin(index, str(amount))
        row["coin_id"] = coin.name().hex()
        state["xch"].append(row)
        state["unsigned_roots"][coin.name().hex()] = (coin, native, None)
        database.upsert_coin(coin.name().hex(), "xch", amount, purpose="replacement")
    preview = service.preview_coin_prep_fees({})
    assert preview["available"] is True, preview
    assert preview["estimated_total_fee_mojos"] == estimate
    if mode == "buy_only" and root_count == 61:
        assert [(s["stage_id"], s["cost_kind"]) for s in preview["stages"]] == [
            ("prep_xch_consolidation", "exact_unsigned"),
            ("prep_xch", "projected"),
            ("cancel_xch", "projected"),
        ]
    approval = service.approve_coin_prep_fees(
        preview_id=preview["preview_id"],
        maximum_fee_mojos=maximum_fee,
        cancellation_reserve_mojos=reserve,
    )
    state["worker"].fee_approval_id = approval["approval_id"]
    sent, observations = [], []

    def submit(unsigned):
        # Only the external wallet is synthetic. Executable inspection, exact
        # fee reservations, fencing, journals and authoritative settlement run.
        account = database.get_fee_approval(approval["approval_id"])
        assert account["held_fee_mojos"] == 20
        assert account["spent_fee_mojos"] == 20 * len(sent)
        assert account["remaining_preparation_fee_mojos"] >= 0
        assert unsigned["_catalyst_executable_effect_bound"] is True
        sent.append(unsigned)
        return {"success": True, "transaction_id": len(sent).to_bytes(32, "big").hex()}

    def observe(operation, **_kwargs):
        unsigned = sent[-1]
        outputs = json.loads(operation["constructed_outputs_json"])
        for output in outputs:
            output["coin_id"] = output["coin_id"].removeprefix("0x")
        inputs = unsigned["summary"]["inputs"]
        parents = {
            o["coin_id"]: row["coin_id"] for row in inputs for o in row["outputs"]
        }
        spent = {row["coin_id"] for row in inputs}
        for asset in ("xch", "cat"):
            state[asset] = [row for row in state[asset] if row["coin_id"] not in spent]
        for output in outputs:
            asset = output["asset"]
            ph = decode_wallet_puzzle_hash(output["address"])
            if asset == "cat":
                ph = _cat_puzzle_hash(bytes.fromhex(utils.ASSET), ph)
            coin = Coin(
                bytes.fromhex(parents[output["coin_id"]]), ph, output["amount_mojos"]
            )
            assert coin.name().hex() == output["coin_id"]
            row = utils._coin(0, str(coin.amount))
            row["coin_id"] = coin.name().hex()
            state[asset].append(row)
            state["unsigned_roots"][coin.name().hex()] = (
                coin,
                native if asset == "xch" else cat,
                None if asset == "xch" else utils.ASSET,
            )
        observations.append(operation)
        return {
            "expected_outputs": outputs,
            "authoritative_view": {
                "fresh": True,
                "complete": True,
                "wallet_identity": json.loads(operation["wallet_identity_json"]),
                "observed_at": "2026-08-21T12:00:01.000000Z",
                "expires_at": "2026-08-21T12:00:16.000000Z",
                "coins": outputs,
            },
        }

    monkeypatch.setattr(state["module"], "submit_built_transaction_rpc", submit)
    worker = state["worker"]
    worker._wait_for_coin_prep_post_effect = observe
    worker._submitted_split_verify_timeout_seconds = lambda: 1
    worker.log = lambda message: state.setdefault("logs", []).append(message)
    assert worker._run_direct_batch_prep() is True, state.get("logs")
    assert len(sent) == expected_batches
    assert len(observations) == expected_batches
    assert worker.status.batch_confirmed == expected_batches
    account = database.get_fee_approval(approval["approval_id"])
    assert account["spent_fee_mojos"] == 20 * expected_batches
    assert account["held_fee_mojos"] == 0
    assert account["cancellation_reserve_mojos"] == reserve
    assert database.settle_terminal_coin_prep_fee_reservations() == 0
    complete = worker._complete_approved_fee_session()
    assert complete["dispatch_authorized"] is False


def _simulated_wallet_run(state, monkeypatch, approval, native, cat):
    """Run the real worker; only Sage submission and confirmation are synthetic.

    Every bundle reaching the relay is checked against the shared prep cost
    cap, exactly where the mempool would reject an oversized one.
    """
    database = import_module("database")
    pricing = import_module("coin_prep_fee_pricing")
    from unsigned_effect_binding import _cat_puzzle_hash

    sent = []

    def submit(unsigned):
        assert unsigned["_catalyst_executable_effect_bound"] is True
        assert (
            unsigned["_catalyst_exact_unsigned_cost"]
            <= pricing.MAX_PREP_TRANSACTION_COST
        )
        account = database.get_fee_approval(approval["approval_id"])
        assert account["held_fee_mojos"] == 20
        assert account["spent_fee_mojos"] == 20 * len(sent)
        assert account["remaining_preparation_fee_mojos"] >= 0
        sent.append(unsigned)
        return {"success": True, "transaction_id": len(sent).to_bytes(32, "big").hex()}

    def observe(operation, **_kwargs):
        outputs = json.loads(operation["constructed_outputs_json"])
        for output in outputs:
            output["coin_id"] = output["coin_id"].removeprefix("0x")
        inputs = sent[-1]["summary"]["inputs"]
        parents = {
            o["coin_id"]: row["coin_id"] for row in inputs for o in row["outputs"]
        }
        spent = {row["coin_id"] for row in inputs}
        for asset in ("xch", "cat"):
            state[asset] = [row for row in state[asset] if row["coin_id"] not in spent]
        for output in outputs:
            asset = output["asset"]
            ph = decode_wallet_puzzle_hash(output["address"])
            if asset == "cat":
                ph = _cat_puzzle_hash(bytes.fromhex(utils.ASSET), ph)
            parent_id = parents[output["coin_id"]]
            coin = Coin(bytes.fromhex(parent_id), ph, output["amount_mojos"])
            assert coin.name().hex() == output["coin_id"]
            row = utils._coin(0, str(coin.amount))
            row["coin_id"] = coin.name().hex()
            state[asset].append(row)
            state["unsigned_roots"][coin.name().hex()] = (
                coin,
                native if asset == "xch" else cat,
                None if asset == "xch" else utils.ASSET,
            )
            if asset == "cat":
                # Later CAT rings prove lineage from the confirmed parent.
                state.setdefault("cat_parents", {})[coin.name().hex()] = state[
                    "unsigned_roots"
                ][parent_id][0]
        return {
            "expected_outputs": outputs,
            "authoritative_view": {
                "fresh": True,
                "complete": True,
                "wallet_identity": json.loads(operation["wallet_identity_json"]),
                "observed_at": "2026-08-21T12:00:01.000000Z",
                "expires_at": "2026-08-21T12:00:16.000000Z",
                "coins": outputs,
            },
        }

    monkeypatch.setattr(state["module"], "submit_built_transaction_rpc", submit)
    worker = state["worker"]
    worker.fee_approval_id = approval["approval_id"]
    worker._wait_for_coin_prep_post_effect = observe
    worker._submitted_split_verify_timeout_seconds = lambda: 1
    worker.log = lambda message: state.setdefault("logs", []).append(message)
    assert worker._run_direct_batch_prep() is True, state.get("logs")
    account = database.get_fee_approval(approval["approval_id"])
    assert account["held_fee_mojos"] == 0
    assert account["remaining_preparation_fee_mojos"] >= 0
    assert database.settle_terminal_coin_prep_fee_reservations() == 0
    return sent, account


def _approve_minimum(preview):
    service = import_module("coin_prep_fee_approval")
    assert preview["available"] is True and preview["funded"] is True, preview
    return service.approve_coin_prep_fees(
        preview_id=preview["preview_id"],
        maximum_fee_mojos=preview["minimum_cumulative_fee_mojos"],
        cancellation_reserve_mojos=preview["minimum_cancellation_reserve_mojos"],
    )


def _wallet_puzzles(monkeypatch):
    native, cat = standard_puzzles()
    address = encode_wallet_puzzle_hash(native.get_tree_hash(), "xch")
    monkeypatch.setattr(utils, "ADDRESS", address)
    monkeypatch.setattr(unsigned_utils, "ADDRESS", address)
    return native, cat


def _sent_assets(sent):
    return [
        "cat"
        if any(row.get("asset") for row in unsigned["summary"]["inputs"])
        else "xch"
        for unsigned in sent
    ]


def _prep_stages(preview):
    return [
        (s["stage_id"], s["cost_kind"], s["transaction_count_max"])
        for s in preview["stages"]
        if not s["cancellation"]
    ]


def test_fragmented_cat_batches_complete_within_the_minimum_approved_cap(
    active_worker, monkeypatch
):
    """Live 2026-11-26: several capped CAT batches must fit the consented cap.

    The preview prices the exact first CAT batch plus the simulated later CAT
    batch; approving exactly its minimum cumulative cap must carry the real
    worker, pricing, holds and settlement through every batch without pausing.
    """
    state = active_worker
    service = import_module("coin_prep_fee_approval")
    native, cat = _wallet_puzzles(monkeypatch)
    for tier in ("INNER", "MID", "OUTER", "EXTREME"):
        setattr(state["config"], f"SELL_{tier}_TIER_COUNT", 1)
    state["add_cat_roots"]([300] * 90)
    preview = service.preview_coin_prep_fees({})
    assert [stage for stage, _kind, _count in _prep_stages(preview)] == [
        "prep_cat",
        "prep_cat_remaining",
        "prep_xch",
    ]
    sent, account = _simulated_wallet_run(
        state, monkeypatch, _approve_minimum(preview), native, cat
    )
    assert _sent_assets(sent) == ["cat", "cat", "xch"]
    assert state["worker"].status.batch_confirmed == 3
    assert state["worker"].status.missing == 0
    assert (
        account["spent_fee_mojos"] == 60 == preview["estimated_preparation_fee_mojos"]
    )


def test_over_cap_exact_batches_are_trimmed_and_never_relayed_over_the_cap(
    active_worker, monkeypatch
):
    """Each dispatched batch is repriced: an exact bundle over the cost cap is
    replanned with fewer outputs before any claim, hold or signature."""
    state = active_worker
    service = import_module("coin_prep_fee_approval")
    wallet = import_module("wallet")
    native, cat = _wallet_puzzles(monkeypatch)
    state["config"].LIQUIDITY_MODE = "buy_only"
    state["config"].BUY_EXTREME_TIER_COUNT = 1
    # Give real native outputs a cost like the live projection so one
    # five-output batch exceeds the cap while three outputs fit.
    inspect = wallet.inspect_unsigned_transaction_effect

    def costly(unsigned, contract):
        validated = inspect(unsigned, contract)
        if type(validated.get("_catalyst_exact_unsigned_cost")) is int:
            validated["_catalyst_exact_unsigned_cost"] += 12_000_000 * len(
                contract["outputs"]
            )
        return validated

    cap = 60_000_000
    monkeypatch.setattr(wallet, "inspect_unsigned_transaction_effect", costly)
    for name in ("coin_prep_fee_pricing", "coin_prep_fee_dispatch"):
        monkeypatch.setattr(import_module(name), "MAX_PREP_TRANSACTION_COST", cap)
    preview = service.preview_coin_prep_fees({})
    assert _prep_stages(preview) == [
        ("prep_xch", "exact_unsigned", 1),
        ("prep_xch_remaining", "projected", 1),
    ]
    assert all(s["cost"] <= cap for s in preview["stages"])
    sent, account = _simulated_wallet_run(
        state, monkeypatch, _approve_minimum(preview), native, cat
    )
    assert _sent_assets(sent) == ["xch", "xch"]
    assert all(unsigned["_catalyst_exact_unsigned_cost"] <= cap for unsigned in sent)
    assert state["worker"].status.missing == 0
    assert (
        account["spent_fee_mojos"] == 40 == preview["estimated_preparation_fee_mojos"]
    )


def test_live_shape_native_stage_is_split_and_completes_under_the_cost_cap(
    active_worker, monkeypatch
):
    """Live 2026-11-26: after the CAT batches, one ~73-output native batch over
    50 fragmented roots projected at ~9.8e9 cost, beyond the mempool's
    per-bundle limit. The preview must split it and execution must stay under
    the cap and within the minimum approved fee cap."""
    state = active_worker
    service = import_module("coin_prep_fee_approval")
    pricing = import_module("coin_prep_fee_pricing")
    database = import_module("database")
    native, cat = _wallet_puzzles(monkeypatch)
    for tier, count in (("INNER", 20), ("MID", 20), ("OUTER", 20), ("EXTREME", 10)):
        setattr(state["config"], f"BUY_{tier}_TIER_COUNT", count)
    for tier in ("INNER", "MID", "OUTER", "EXTREME"):
        setattr(state["config"], f"SELL_{tier}_TIER_COUNT", 1)
    state["add_cat_roots"]([300] * 90)
    state["xch"] = []
    for index in range(61):
        amount = 100_000_000_000_000
        coin = Coin(index.to_bytes(32, "big"), native.get_tree_hash(), amount)
        row = utils._coin(index, str(amount))
        row["coin_id"] = coin.name().hex()
        state["xch"].append(row)
        state["unsigned_roots"][coin.name().hex()] = (coin, native, None)
        database.upsert_coin(coin.name().hex(), "xch", amount, purpose="replacement")
    preview = service.preview_coin_prep_fees({})
    assert preview["available"] is True, preview
    stages = {s["stage_id"]: s for s in preview["stages"]}
    native_stage = stages["prep_xch"]
    assert native_stage["transaction_count_max"] >= 2
    assert (
        "split_under_per_transaction_cost_cap"
        in (native_stage["profile"]["assumptions"])
    )
    assert all(s["cost"] <= pricing.MAX_PREP_TRANSACTION_COST for s in stages.values())
    assert preview["preparation_transaction_count_max"] <= pricing.MAX_PREP_BATCHES
    sent, account = _simulated_wallet_run(
        state, monkeypatch, _approve_minimum(preview), native, cat
    )
    assert _sent_assets(sent)[:2] == ["cat", "cat"]
    assert "xch" in _sent_assets(sent)
    assert len(sent) <= preview["preparation_transaction_count_max"]
    assert account["spent_fee_mojos"] <= preview["estimated_preparation_fee_mojos"]
    assert state["worker"].status.missing == 0


def test_hundred_per_side_ladder_is_split_under_the_output_cap(
    active_worker, monkeypatch
):
    """Live 2026-12-10: a 100/100 Smart Settings ladder asked Coin Prep for 151
    tier coins per side. One batch of 151 targets plus change exceeded the
    128-output cap and the fee preview refused with OUTPUT_CAP_EXCEEDED
    instead of preparing the leading targets and replanning the rest."""
    state = active_worker
    service = import_module("coin_prep_fee_approval")
    pricing = import_module("coin_prep_fee_pricing")
    database = import_module("database")
    native, cat = _wallet_puzzles(monkeypatch)
    for tier, count in (("INNER", 45), ("MID", 45), ("OUTER", 38), ("EXTREME", 23)):
        setattr(state["config"], f"BUY_{tier}_TIER_COUNT", count)
    for tier in ("INNER", "MID", "OUTER", "EXTREME"):
        setattr(state["config"], f"SELL_{tier}_TIER_COUNT", 1)
    state["add_cat_roots"]([300] * 90)
    state["xch"] = []
    for index in range(4):
        amount = 100_000_000_000_000
        coin = Coin(index.to_bytes(32, "big"), native.get_tree_hash(), amount)
        row = utils._coin(index, str(amount))
        row["coin_id"] = coin.name().hex()
        state["xch"].append(row)
        state["unsigned_roots"][coin.name().hex()] = (coin, native, None)
        database.upsert_coin(coin.name().hex(), "xch", amount, purpose="replacement")
    preview = service.preview_coin_prep_fees({})
    assert preview["available"] is True, preview
    assert all(
        s["cost"] <= pricing.MAX_PREP_TRANSACTION_COST for s in preview["stages"]
    )
    sent, account = _simulated_wallet_run(
        state, monkeypatch, _approve_minimum(preview), native, cat
    )
    assert _sent_assets(sent).count("xch") >= 2
    assert len(sent) <= preview["preparation_transaction_count_max"]
    assert account["spent_fee_mojos"] <= preview["estimated_preparation_fee_mojos"]
    assert state["worker"].status.missing == 0


def test_fragmented_wallet_can_prepare_more_than_eight_batches(
    active_worker, monkeypatch
):
    """#332: 305 native / 165 CAT roots need consolidation as well as splits.

    Use real planner, unsigned inspection, approval, holds and worker with a
    synthetic wallet. The old eight-batch workflow cap refused this funded
    plan before approval, even though every individual bundle fits its cap.
    """
    state = active_worker
    service = import_module("coin_prep_fee_approval")
    database = import_module("database")
    native, cat = _wallet_puzzles(monkeypatch)
    for tier in ("INNER", "MID", "OUTER", "EXTREME"):
        setattr(state["config"], f"SELL_{tier}_TIER_COUNT", 1)
    state["add_cat_roots"]([160] * 165)
    state["xch"] = []
    for index in range(305):
        amount = 400_000_000
        coin = Coin(index.to_bytes(32, "big"), native.get_tree_hash(), amount)
        row = utils._coin(index, str(amount))
        row["coin_id"] = coin.name().hex()
        state["xch"].append(row)
        state["unsigned_roots"][coin.name().hex()] = (coin, native, None)
        database.upsert_coin(coin.name().hex(), "xch", amount, purpose="replacement")
    preview = service.preview_coin_prep_fees({})
    assert preview["available"] is True, preview
    assert preview["preparation_transaction_count_max"] > 8
    sent, account = _simulated_wallet_run(
        state, monkeypatch, _approve_minimum(preview), native, cat
    )
    assert len(sent) > 8
    assert len(sent) <= preview["preparation_transaction_count_max"]
    assert account["spent_fee_mojos"] <= preview["estimated_preparation_fee_mojos"]
    assert state["worker"].status.missing == 0
