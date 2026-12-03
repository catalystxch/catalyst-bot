"""Shared exact-input Sage batch descriptions and read-only cost inspection."""

from coin_prep_batch_plan import BatchPlan
from coin_prep_targets import MAX_ATOMIC_AMOUNT
from replacement_capacity import canonical_coin_prep_contract
from super_log import slog
import wallet


def _type_name(value) -> str:
    if value is None:
        return "null"
    return {
        bool: "bool",
        int: "int",
        str: "str",
        list: "list",
        dict: "dict",
    }.get(type(value), "other")


def unsigned_response_shape(unsigned) -> dict:
    """Describe a Sage unsigned response by structure only.

    Field names, JSON types and counts — never coin IDs, addresses, amounts,
    puzzles or wallet metadata — so a refused preview can be diagnosed from a
    log without exposing the wallet's contents.
    """
    if type(unsigned) is not dict:
        return {"type": _type_name(unsigned)}
    shape = {"keys": sorted(str(key)[:40] for key in list(unsigned)[:20])}
    summary = unsigned.get("summary")
    shape["summary"] = _type_name(summary)
    spends = unsigned.get("coin_spends")
    shape["coin_spends"] = len(spends) if type(spends) is list else _type_name(spends)
    if type(summary) is not dict:
        return shape
    shape["summary_keys"] = sorted(str(key)[:40] for key in list(summary)[:20])
    shape["fee"] = _type_name(summary.get("fee"))
    inputs = summary.get("inputs")
    if type(inputs) is not list:
        shape["inputs"] = _type_name(inputs)
        return shape
    shape["inputs"] = len(inputs)
    input_keys, output_keys, assets, amounts = set(), set(), {}, set()
    outputs = 0
    for item in inputs[:200]:
        if type(item) is not dict:
            assets["input_" + _type_name(item)] = (
                assets.get("input_" + _type_name(item), 0) + 1
            )
            continue
        input_keys.update(str(key)[:40] for key in list(item)[:20])
        asset = item.get("asset")
        kind = (
            "null"
            if asset is None
            else "asset_id_" + _type_name(asset.get("asset_id"))
            if type(asset) is dict and "asset_id" in asset
            else "dict_without_asset_id"
            if type(asset) is dict
            else _type_name(asset)
        )
        assets[kind] = assets.get(kind, 0) + 1
        amounts.add(_type_name(item.get("amount")))
        for output in item.get("outputs") if type(item.get("outputs")) is list else []:
            outputs += 1
            if type(output) is dict:
                output_keys.update(str(key)[:40] for key in list(output)[:20])
                amounts.add(_type_name(output.get("amount")))
    shape.update(
        {
            "input_keys": sorted(input_keys),
            "output_keys": sorted(output_keys),
            "outputs": outputs,
            "input_assets": dict(sorted(assets.items())),
            "amount_types": sorted(amounts),
        }
    )
    return shape


def batch_target_contract(
    plan: BatchPlan, address: str, cat_asset_id: str | None
) -> dict:
    """Describe the same economic effects used by preview and the journal."""
    if type(plan) is not BatchPlan or plan.transaction_required is not True:
        raise ValueError("an exact transaction batch is required")
    if type(plan.fee_mojos) is not int or not 0 <= plan.fee_mojos <= MAX_ATOMIC_AMOUNT:
        raise ValueError("batch fee must be an exact bounded integer")
    outputs = []
    for index, output in enumerate(plan.outputs):
        if (
            type(output.amount_mojos) is not int
            or not 1 <= output.amount_mojos <= MAX_ATOMIC_AMOUNT
        ):
            raise ValueError("batch output must be an exact bounded integer")
        outputs.append(
            {
                "output_index": index,
                "asset": output.asset,
                "address": address,
                "amount_mojos": output.amount_mojos,
                "purpose": {"change": "top_up", "fee_change": "fee_reserve"}.get(
                    output.purpose, output.purpose
                ),
                "ordinal": output.ordinal,
            }
        )
    target = {
        "contract_version": 2,
        "wallet_type": plan.asset,
        "cat_asset_id": cat_asset_id if plan.asset == "cat" else None,
        "fee_mojos": plan.fee_mojos,
        "outputs": outputs,
    }
    if plan.fee_source_id:
        target["external_fee"] = {
            "fee_mojos": plan.fee_mojos,
            "coin_ids": [plan.fee_source_id],
        }
    # The journal's pure canonical validator also guards unsigned preview input.
    # Validation here creates no journal, claim, reservation or wallet effect.
    canonical_coin_prep_contract(
        operation_kind="split",
        purpose="replacement",
        source_coin_ids=list(plan.source_coin_ids),
        target_contract=target,
    )
    return target


def batch_actions(target: dict) -> list[dict]:
    actions = []
    for output in target["outputs"]:
        action_id = (
            {"type": "xch"}
            if output["asset"] == "xch"
            else {
                "type": "existing",
                "asset_id": target["cat_asset_id"],
            }
        )
        actions.append(
            {
                "type": "send",
                "id": action_id,
                "address": output["address"],
                "amount": str(output["amount_mojos"]),
                "memos": [],
            }
        )
    if target["fee_mojos"]:
        actions.append({"type": "fee", "amount": str(target["fee_mojos"])})
    return actions


def batch_validation_contract(plan: BatchPlan, target: dict) -> dict:
    return {
        "source_asset": plan.asset,
        "source_coin_ids": list(plan.source_coin_ids),
        "fee_coin_ids": [plan.fee_source_id] if plan.fee_source_id else [],
        "cat_asset_id": target["cat_asset_id"],
        "fee_mojos": plan.fee_mojos,
        "outputs": [
            {key: value for key, value in output.items() if key != "output_index"}
            for output in target["outputs"]
        ],
    }


def inspect_batch_unsigned(
    plan: BatchPlan, address: str, cat_asset_id: str | None
) -> dict:
    """Construct/validate current inputs and calculate actual unsigned CLVM cost.

    This is an internal trusted-runtime result, not a client payload or permission
    to submit. It never writes claims/effect evidence or reserves/signs/spends.
    Uninspectable effects/costs cannot fall back to an allegedly exact heuristic.
    """
    target = batch_target_contract(plan, address, cat_asset_id)
    selected = [*plan.source_coin_ids]
    if plan.fee_source_id:
        selected.append(plan.fee_source_id)
    unsigned = wallet.build_transaction_rpc(selected, batch_actions(target))
    validated = wallet.inspect_unsigned_transaction_effect(
        unsigned, batch_validation_contract(plan, target)
    )
    if (
        type(validated) is not dict
        or validated.get("_catalyst_validated_unsigned") is not True
    ):
        refusal = {
            "available": False,
            "cost": None,
            "reason": validated.get("reason", "UNSIGNED_EFFECT_NOT_INSPECTABLE")
            if type(validated) is dict
            else "UNSIGNED_EFFECT_NOT_INSPECTABLE",
        }
        if type(validated) is dict:
            for key in ("detail", "upstream_reason"):
                if type(validated.get(key)) is str:
                    refusal[key] = validated[key]
        slog(
            "COIN_PREP",
            "Unsigned Coin Prep transaction refused: "
            + refusal["reason"]
            + (f" ({refusal['detail']})" if "detail" in refusal else ""),
            data={
                **{k: v for k, v in refusal.items() if k != "available"},
                "asset": plan.asset,
                "selected_coins": len(selected),
                "actions": len(target["outputs"]) + (1 if target["fee_mojos"] else 0),
                "response_shape": unsigned_response_shape(unsigned),
            },
            # Pricing retries a duplicate output ID with a seed fee; not a fault.
            level="debug" if refusal["reason"] == "DUPLICATE_OUTPUT_ID" else "warn",
        )
        return refusal
    cost = validated.get("_catalyst_exact_unsigned_cost")
    if type(cost) is not int or cost <= 0:
        return {
            "available": False,
            "cost": None,
            "reason": "FEE_UNSIGNED_COST_UNAVAILABLE",
        }
    return {
        "available": True,
        "reason": "validated_unsigned_cost",
        "cost": cost,
        "cost_kind": "exact_unsigned",
        "target_contract": target,
        "validated_unsigned": validated,
    }
