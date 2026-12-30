"""Smart Settings puts everything on offer except what is kept in reserve."""

from decimal import Decimal as D

import pytest

from balance_fill import fill_side

COUNTS = {"inner": 15, "mid": 15, "outer": 12, "extreme": 8}
WEIGHTS = {"inner": D("0.4"), "mid": D("0.75"), "outer": D("1"), "extreme": D("1.2")}


def _fill(**changes):
    args = {
        "balance": D("118.8"),
        "fees": D("0.5"),
        "reserve_pct": D("12"),
        "padding_pct": D("2"),
        "counts": COUNTS,
        "weights": WEIGHTS,
        "slot_costs": None,
        "limit_xch": None,
        "min_offer_xch": D("0.01"),
    }
    return fill_side(**{**args, **changes})


def _prepared(fill, counts, padding_pct, largest=None):
    return sum(
        (counts[t] + fill.spares[t])
        * fill.sizes[t]
        * (largest[t] if largest else 1)
        * (1 + padding_pct / 100)
        for t in counts
    )


def test_fifty_buys_put_at_least_85_percent_on_offer():
    fill = _fill()
    on_offer = sum(COUNTS[t] * fill.sizes[t] for t in COUNTS)
    assert D("85") <= fill.share_on_offer <= D("88")
    assert fill.share_on_offer == pytest.approx(on_offer / D("118.8") * 100)
    assert fill.spares == {"inner": 1, "mid": 1, "outer": 1, "extreme": 1}


@pytest.mark.parametrize("reserve", ["5", "12", "30", "50"])
@pytest.mark.parametrize("padding", ["2", "15"])
@pytest.mark.parametrize("count", [1, 5, 50])
def test_the_plan_always_fits_the_balance(reserve, padding, count):
    counts = {t: count for t in COUNTS}
    fill = _fill(reserve_pct=D(reserve), padding_pct=D(padding), counts=counts)
    prepared = _prepared(fill, counts, D(padding))
    largest_coin = max(fill.sizes.values()) * (1 + D(padding) / 100)

    assert prepared + fill.topup + D("0.5") == D("118.8")
    # Enough left to split one more coin of any tier.
    assert fill.topup >= largest_coin
    assert fill.share_on_offer <= 100 - D(reserve)


def test_a_bigger_reserve_is_what_limits_the_ladder():
    fill = _fill(reserve_pct=D("30"))
    assert fill.limited_by == "reserve"
    assert D("69.9") < fill.share_on_offer <= D("70")


def test_the_position_limit_caps_the_ladder():
    fill = _fill(limit_xch=D("77.3"))
    on_offer = sum(COUNTS[t] * fill.sizes[t] for t in COUNTS)
    assert fill.limited_by == "position_limit"
    assert D("77") < on_offer <= D("77.3")


def test_a_limit_above_the_balance_changes_nothing():
    assert _fill(limit_xch=D("500")) == _fill()


def test_sells_are_measured_in_tokens_at_each_slots_own_price():
    # (tokens per XCH summed over the tier, tokens per XCH at its first slot)
    costs = {
        "inner": (D("90000"), D("6140")),
        "mid": (D("88000"), D("5960")),
        "outer": (D("69000"), D("5790")),
        "extreme": (D("45000"), D("5650")),
    }
    fill = _fill(
        balance=D("1482000"), fees=D("0"), padding_pct=D("15"), slot_costs=costs
    )
    largest = {t: costs[t][1] for t in costs}
    assert _prepared(fill, COUNTS, D("15"), largest) + fill.topup == D("1482000")
    tokens = sum(fill.sizes[t] * costs[t][0] for t in costs)
    assert fill.share_on_offer == pytest.approx(tokens / D("1482000") * 100)
    assert fill.limited_by == "coins"
    assert fill.share_on_offer > 70


def test_an_unused_tier_gets_no_size_and_no_spare():
    fill = _fill(counts={**COUNTS, "extreme": 0})
    assert fill.sizes["extreme"] == 0
    assert fill.spares["extreme"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"balance": D("0")},
        {"balance": D("0.2")},
        {"min_offer_xch": D("5")},
        {"counts": {t: 0 for t in COUNTS}},
    ],
)
def test_nothing_is_planned_when_offers_would_be_too_small(changes):
    assert _fill(**changes) is None
