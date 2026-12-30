"""Read-only exact next-batch fee/cost convergence shared by preview and dispatch.

No fee hold, effect claim, signing or submission occurs here. An available result
is cost/effect inspection evidence, never permission to dispatch. Live callers
must revalidate identity/inventory and enforce durable consent and journal fencing.
"""

import os
import re
import time

from coin_prep_batch_plan import BatchConstraints, BatchRefusal, plan_batch
from coin_prep_targets import MAX_ATOMIC_AMOUNT
from sage_cancel_contract import SAFE_CANCEL_COST_CAP
from coin_prep_unsigned import inspect_batch_unsigned
from fee_estimation import (
    QUOTE_MAX_AGE_SECONDS,
    fee_failure_diagnostics,
    fee_quote_network_evidence,
    quote_fee,
)

# Workflow bound, not a per-transaction consensus limit. A wallet with ~300
# native roots can need six 50-to-1 prerequisites before its tier splits;
# CAT prerequisites and cost/output-capped splits need additional batches.
# Eight rejected funded 50/50 and 100/100 plans (#332). Allow a bounded 32
# across preview simulation and execution; the preview still prices every
# projected batch and refuses workflows exceeding this bound. Per-bundle
# input/output/cost caps and durable approved-fee accounting are unchanged.
MAX_PREP_BATCHES = 32
_STABLE_CODE = re.compile(r"[A-Z][A-Z0-9_]{2,63}")
# Chia's mempool refuses any spend bundle costing more than half a block
# (MAX_BLOCK_COST_CLVM // 2). Share the cancel cap so no prep batch is
# dispatched that the relay must reject.
MAX_PREP_TRANSACTION_COST = SAFE_CANCEL_COST_CAP


def prep_batch_constraints(reserve_floors, fee_mojos, max_outputs=None):
    """Planner limits shared by pricing and dispatch reconstruction.

    Output trimming is always on: a large ladder (100+ offers per side) asks
    for more tier coins than one transaction may create, so each batch
    prepares the leading targets that fit and later batches replan the rest.
    """
    if max_outputs is None:
        return BatchConstraints(
            reserve_floors,
            fee_mojos,
            allow_bounded_prerequisite=True,
            trim_to_max_outputs=True,
        )
    return BatchConstraints(
        reserve_floors,
        fee_mojos,
        max_outputs=max_outputs,
        allow_bounded_prerequisite=True,
        trim_to_max_outputs=True,
    )


# A single failed or stale provider answer used to stop a whole multi-batch
# Coin Prep run (live 2026-12-10, quotes worked again seconds later). Keep
# asking with a growing delay (about four minutes in all) before giving up;
# each answer is still checked as a fresh, cost-specific quote.
QUOTE_RETRY_DELAYS_SECONDS = (2, 5, 10, 20, 30, 60, 60, 60)
QUOTE_ATTEMPTS = len(QUOTE_RETRY_DELAYS_SECONDS) + 1
QUOTE_RETRY_DELAY_SECONDS = QUOTE_RETRY_DELAYS_SECONDS[0]


def _retry_sleep(seconds):
    # The test suite sets this to 0 so provider-failure tests stay fast.
    scale = os.environ.get("CATALYST_FEE_QUOTE_RETRY_SCALE", "1")
    try:
        factor = max(0.0, float(scale))
    except ValueError:
        factor = 1.0  # unreadable override: keep the production backoff
    seconds = seconds * factor
    if seconds:
        time.sleep(seconds)


def _current_quote_with_retry(cost, target_seconds):
    """Return the first current quote, else the last answer (or None)."""
    quote = None
    for attempt in range(QUOTE_ATTEMPTS):
        if attempt:
            _retry_sleep(QUOTE_RETRY_DELAYS_SECONDS[attempt - 1])
        try:
            quote = quote_fee(cost, target_seconds=target_seconds)
        except Exception:
            quote = None
            continue
        if is_current_fee_quote(quote, cost, target_seconds):
            return quote
    return quote


def _now():
    return int(time.time())


def _integer(value, minimum=0, maximum=MAX_ATOMIC_AMOUNT):
    return type(value) is int and minimum <= value <= maximum


def is_current_fee_quote(quote, cost, target_seconds, *, now=None):
    """Recheck original provenance/age without renewing a cached quote."""
    if type(quote) is not dict or quote.get("available") is not True:
        return False
    try:
        fee_quote_network_evidence(quote)
    except ValueError:
        return False
    now = _now() if now is None else now
    observed = quote.get("observed_at")
    expires = quote.get("expires_at")
    return (
        _integer(quote.get("cost"), 1)
        and quote["cost"] == cost
        and _integer(quote.get("target_seconds"), 1)
        and quote["target_seconds"] == target_seconds
        and _integer(quote.get("fee_mojos"))
        and quote.get("source") in ("coinset", "full_node_rpc")
        and _integer(observed)
        and _integer(expires)
        and expires == observed + QUOTE_MAX_AGE_SECONDS
        and _integer(now)
        and observed <= now < expires
    )


def _unavailable(reason, quote=None, inspection=None):
    result = {
        "available": False,
        "reason": reason,
        "dispatch_authorized": False,
        "provider_failures": fee_failure_diagnostics(quote),
    }
    detail = _inspection_detail(inspection)
    if detail:
        result["reason_detail"] = detail
    return result


def _inspection_detail(inspection):
    """Stable sub-code of a refused unsigned inspection, e.g. for the UI.

    ``SUMMARY_INPUTS_MISSING`` or ``UNSIGNED_BUILD_REFUSED/WALLET_IDENTITY_STALE``.
    Only upper-case codes pass; it never carries wallet data or free text.
    """
    if type(inspection) is not dict:
        return None
    parts = [
        inspection.get(key)
        for key in ("detail", "upstream_reason")
        if type(inspection.get(key)) is str
        and _STABLE_CODE.fullmatch(inspection.get(key))
    ]
    return "/".join(parts) or None


def price_next_prep_batch(
    *,
    snapshot,
    targets,
    reserve_floors,
    receive_address,
    cat_asset_id,
    target_seconds=300,
):
    """Rebuild until the exact effect's fee matches its fresh cost-specific quote.

    Four bounded rounds permit fee-induced changes to inputs/change/cost; an
    oscillating or unavailable estimate stops without exposing a usable bundle.
    Economic targets and reserve floors remain unchanged throughout repricing.
    """
    if (
        not _integer(target_seconds, 1, 86_400)
        or type(reserve_floors) is not dict
        or set(reserve_floors) != {"xch", "cat"}
        or not all(_integer(value) for value in reserve_floors.values())
    ):
        raise ValueError("FEE_PRICING_CONSTRAINTS_INVALID")
    fee = 0
    max_outputs = None
    for _round in range(4):
        plan = plan_batch(
            snapshot, targets, prep_batch_constraints(reserve_floors, fee, max_outputs)
        )
        if type(plan) is BatchRefusal:
            return _unavailable(plan.code)
        if plan.transaction_required is False:
            return {
                "available": True,
                "reason": "targets_already_prepared",
                "plan": plan,
                "transaction_required": False,
                "max_outputs": max_outputs,
                "dispatch_authorized": False,
            }
        try:
            inspection = inspect_batch_unsigned(plan, receive_address, cat_asset_id)
        except Exception:
            return _unavailable("FEE_UNSIGNED_COST_UNAVAILABLE")
        if (
            type(inspection) is not dict
            or inspection.get("available") is not True
            or not _integer(inspection.get("cost"), 1)
        ):
            reason = inspection.get("reason") if type(inspection) is dict else None
            if _round == 0 and fee == 0 and reason == "DUPLICATE_OUTPUT_ID":
                # Change equal to a target produces the same destination coin ID.
                # A one-mojo unsigned-only seed lets us request actual guidance;
                # it is never an approved/dispatched fee floor. A final zero
                # quote that remains unbuildable still refuses below.
                fee = 1
                continue
            return _unavailable(
                reason if type(reason) is str else "FEE_UNSIGNED_COST_UNAVAILABLE",
                inspection=inspection,
            )
        if inspection["cost"] > MAX_PREP_TRANSACTION_COST:
            fitted = _fit_cost_cap(
                snapshot,
                targets,
                reserve_floors,
                fee,
                len(plan.outputs),
                receive_address,
                cat_asset_id,
            )
            if fitted["available"] is not True:
                return fitted
            plan, inspection = fitted["plan"], fitted["inspection"]
            max_outputs = fitted["max_outputs"]
        quote = _current_quote_with_retry(inspection["cost"], target_seconds)
        if not is_current_fee_quote(quote, inspection["cost"], target_seconds):
            return _unavailable("FEE_ESTIMATE_UNAVAILABLE", quote)
        if quote["fee_mojos"] == fee:
            return {
                "available": True,
                "reason": "cost_fee_consistent",
                "plan": plan,
                "inspection": inspection,
                "quote": quote,
                "transaction_required": True,
                "max_outputs": max_outputs,
                "dispatch_authorized": False,
            }
        fee = quote["fee_mojos"]
    return _unavailable("FEE_PRICING_NOT_CONVERGED")


def _fit_cost_cap(
    snapshot, targets, reserve_floors, fee, outputs, receive_address, cat_asset_id
):
    """Largest output limit whose exact batch stays under the cost cap.

    Deterministic binary search below the over-cap batch's own output count:
    at most seven unsigned builds for 128 outputs. A limit too small to plan
    counts as too small; one whose exact cost exceeds the cap as too large.
    Only the leading targets are prepared; the rest wait for later batches.
    """
    low, high, best = 1, outputs - 1, None
    while low <= high:
        middle = (low + high) // 2
        plan = plan_batch(
            snapshot, targets, prep_batch_constraints(reserve_floors, fee, middle)
        )
        if type(plan) is BatchRefusal or plan.transaction_required is False:
            low = middle + 1
            continue
        try:
            inspection = inspect_batch_unsigned(plan, receive_address, cat_asset_id)
        except Exception:
            return _unavailable("FEE_UNSIGNED_COST_UNAVAILABLE")
        if (
            type(inspection) is not dict
            or inspection.get("available") is not True
            or not _integer(inspection.get("cost"), 1)
        ):
            reason = inspection.get("reason") if type(inspection) is dict else None
            return _unavailable(
                reason if type(reason) is str else "FEE_UNSIGNED_COST_UNAVAILABLE",
                inspection=inspection,
            )
        if inspection["cost"] > MAX_PREP_TRANSACTION_COST:
            high = middle - 1
        else:
            best = {"plan": plan, "inspection": inspection, "max_outputs": middle}
            low = middle + 1
    if best is None:
        return _unavailable("FEE_PREP_COST_CAP_EXCEEDED")
    return {"available": True, **best}
