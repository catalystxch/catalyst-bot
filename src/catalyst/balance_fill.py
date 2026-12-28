"""Work out how much of one side's balance can be on offer at once.

Everything not on offer is the reserve: one spare coin per tier, the padding
inside prepared coins, fee coins and the coin top-ups are split from.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Mapping, Optional, Tuple

_SIZE_STEP = Decimal("0.0001")


@dataclass(frozen=True)
class SideFill:
    sizes: dict
    spares: dict
    topup: Decimal
    share_on_offer: Decimal
    limited_by: str


def fill_side(
    *,
    balance: Decimal,
    fees: Decimal,
    reserve_pct: Decimal,
    padding_pct: Decimal,
    counts: Mapping[str, int],
    weights: Mapping[str, Decimal],
    slot_costs: Optional[Mapping[str, Tuple[Decimal, Decimal]]],
    limit_xch: Optional[Decimal],
    min_offer_xch: Decimal,
    price_room_pct: Decimal = Decimal("0"),
) -> Optional[SideFill]:
    """Largest offer sizes that keep the reserve, or None if too small to use.

    ``balance`` and ``fees`` are in the asset the side spends. ``slot_costs``
    gives, per tier, that asset per XCH of offer summed over the tier's slots
    and at its most expensive slot; None means the side spends XCH itself.
    ``price_room_pct`` of the balance is left out of the coins, so they still
    fit if the price slips before they are made. It lands in the top-up pool.
    """
    used = [t for t in counts if counts[t] > 0 and weights.get(t, 0) > 0]
    if not used or balance <= fees:
        return None
    costs = slot_costs or {t: (Decimal(counts[t]), Decimal(1)) for t in used}
    padding = 1 + padding_pct / 100

    # Everything below is per unit of scale; sizes are scale x weight.
    coin = {t: weights[t] * costs[t][1] * padding for t in used}
    on_offer = sum(weights[t] * costs[t][0] for t in used)
    prepared = sum((counts[t] + 1) * coin[t] for t in used)
    limits = {
        "reserve": balance * (1 - reserve_pct / 100) / on_offer,
        # One largest coin stays back so a top-up can rebuild any tier.
        "coins": min(
            (balance - fees) / (prepared + max(coin.values())),
            (balance * (1 - price_room_pct / 100) - fees) / prepared,
        ),
    }
    if limit_xch is not None:
        limits["position_limit"] = limit_xch / sum(weights[t] * counts[t] for t in used)
    limited_by = min(limits, key=limits.__getitem__)
    scale = limits[limited_by]

    sizes = {
        t: (scale * weights[t]).quantize(_SIZE_STEP, ROUND_DOWN)
        if t in used
        else Decimal(0)
        for t in counts
    }
    if any(sizes[t] < min_offer_xch or sizes[t] <= 0 for t in used):
        return None
    spent = sum((counts[t] + 1) * sizes[t] * costs[t][1] * padding for t in used)
    return SideFill(
        sizes=sizes,
        spares={t: int(t in used) for t in counts},
        topup=balance - fees - spent,
        share_on_offer=sum(sizes[t] * costs[t][0] for t in used) / balance * 100,
        limited_by=limited_by,
    )
