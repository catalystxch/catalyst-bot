"""Exact contracts for one native Sage bulk-cancel transaction.

A native Sage cohort cancels every member offer in one ``cancel_offers``
bundle that carries a zero fee, plus one separate fee spend that is combined
into the same transaction.  Two durable contract shapes exist:

``sage_native_cancel_offers_zero_plus_fee_v1``
    The fee is paid from exactly one fee-pool coin, ``fee_coin_id``.

``sage_native_cancel_offers_zero_plus_fees_v2``
    The fee is paid from two or more fee-pool coins, ``fee_coin_ids`` (an
    ordered, unique list disjoint from ``source_coin_ids``).  It is emitted
    only when no single coin covers the fee, so every one-coin cohort keeps
    the v1 shape and durable v1 journal rows recover unchanged.

This module is a dependency-free leaf so the wallet, gate, journal and
reconciliation layers all validate the same shape.
"""

from __future__ import annotations

from typing import Any, Optional

SAGE_NATIVE_CANCEL_V1 = "sage_native_cancel_offers_zero_plus_fee_v1"
SAGE_NATIVE_CANCEL_V2 = "sage_native_cancel_offers_zero_plus_fees_v2"
SAGE_NATIVE_CANCEL_PROTOCOLS = frozenset({SAGE_NATIVE_CANCEL_V1, SAGE_NATIVE_CANCEL_V2})

_BASE_KEYS = frozenset({"protocol", "trade_ids", "source_coin_ids"})
BATCH_KEYS = {
    SAGE_NATIVE_CANCEL_V1: _BASE_KEYS | {"fee_coin_id"},
    SAGE_NATIVE_CANCEL_V2: _BASE_KEYS | {"fee_coin_ids"},
}

# Cost model used to price the relay-safe fee.  Each input (offer root or fee
# coin) is charged a conservative per-spend CLVM cost.
BASE_CANCEL_COST = 20_000_000
PER_INPUT_CANCEL_COST = 31_000_000
FEE_MOJOS_PER_COST = 6

# Chia's maximum block cost is 11,000,000,000.  One cancellation bundle is
# capped at half of it so it stays well inside mempool and block limits even
# when the per-input estimate is optimistic.  176 inputs fit under the cap.
MAX_BLOCK_COST = 11_000_000_000
SAFE_CANCEL_COST_CAP = MAX_BLOCK_COST // 2

# Upper bound on fee inputs a v2 contract may name.  The cost cap binds far
# earlier in practice; this only bounds hostile durable rows.
MAX_FEE_COIN_IDS = 175


def estimated_cancel_cost(input_count: int) -> int:
    """Return the estimated CLVM cost of a bundle spending ``input_count``."""

    if type(input_count) is not int or input_count < 1:
        raise ValueError("cancel input count must be a positive integer")
    return BASE_CANCEL_COST + input_count * PER_INPUT_CANCEL_COST


def within_cost_cap(input_count: int) -> bool:
    return estimated_cancel_cost(input_count) <= SAFE_CANCEL_COST_CAP


def _is_canonical_id(value: Any) -> bool:
    if type(value) is not str or len(value) != 64 or value != value.lower():
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


def batch_fee_coin_ids(batch: Any, *, strict: bool = True) -> Optional[list]:
    """Return the ordered fee coin ids of one exact v1/v2 batch, or ``None``.

    The batch must have exactly the key set of its protocol.  v1 yields its
    single ``fee_coin_id``; v2 yields ``fee_coin_ids``, which must hold at
    least two unique ids.  Fee ids must not repeat a source id.

    With ``strict`` (the default) every fee id must already be a canonical
    64-character lowercase hex coin id.  Callers that apply their own
    identity normalisation pass ``strict=False`` and must recheck uniqueness
    and source disjointness after normalising.
    """

    if type(batch) is not dict:
        return None
    protocol = batch.get("protocol")
    expected_keys = BATCH_KEYS.get(protocol) if type(protocol) is str else None
    if expected_keys is None or set(batch) != expected_keys:
        return None
    if protocol == SAGE_NATIVE_CANCEL_V1:
        fee_ids = [batch["fee_coin_id"]]
    else:
        fee_ids = batch["fee_coin_ids"]
        if type(fee_ids) is not list or not 2 <= len(fee_ids) <= MAX_FEE_COIN_IDS:
            return None
        fee_ids = list(fee_ids)
    if any(type(value) is not str or not value for value in fee_ids):
        return None
    if len(set(fee_ids)) != len(fee_ids):
        return None
    sources = batch["source_coin_ids"]
    if type(sources) is list and set(fee_ids).intersection(
        value for value in sources if type(value) is str
    ):
        return None
    if strict and not all(_is_canonical_id(value) for value in fee_ids):
        return None
    return fee_ids


def is_exact_cancel_wallet_effect(
    value: Any,
    *,
    trade_id: Optional[str] = None,
    cohort_size: Optional[int] = None,
) -> bool:
    """Validate one journaled cancellation wallet effect exactly."""

    if value == {"secure": True, "timeout": 60, "fee_mojos": None}:
        return True
    if type(value) is not dict or set(value) != {
        "secure",
        "timeout",
        "fee_mojos",
        "batch",
    }:
        return False
    fee_mojos = value["fee_mojos"]
    batch = value["batch"]
    if (
        value["secure"] is not True
        or value["timeout"] != 60
        or type(fee_mojos) is not int
        or isinstance(fee_mojos, bool)
        or fee_mojos < 0
    ):
        return False
    fee_coin_ids = batch_fee_coin_ids(batch)
    if fee_coin_ids is None:
        return False
    trade_ids = batch["trade_ids"]
    source_coin_ids = batch["source_coin_ids"]
    if (
        type(trade_ids) is not list
        or type(source_coin_ids) is not list
        or len(trade_ids) < 1
        or len(trade_ids) != len(source_coin_ids)
        or len(set(trade_ids)) != len(trade_ids)
        or len(set(source_coin_ids)) != len(source_coin_ids)
        or (cohort_size is not None and len(trade_ids) != cohort_size)
        or (trade_id is not None and trade_id not in trade_ids)
    ):
        return False
    return all(
        _is_canonical_id(identifier) for identifier in [*trade_ids, *source_coin_ids]
    )


def fee_coin_kwargs(batch: dict) -> dict:
    """Return the wallet-facade fee keyword for one validated batch."""

    fee_ids = batch_fee_coin_ids(batch)
    if fee_ids is None:
        raise ValueError("Sage bulk cancel batch contract is invalid")
    if batch["protocol"] == SAGE_NATIVE_CANCEL_V1:
        return {"fee_coin_id": fee_ids[0]}
    return {"fee_coin_ids": fee_ids}
