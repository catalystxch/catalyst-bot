"""Refill offers restore the filled price and stay in ladder order.

Live v1.4.8/v1.4.9, 2026-11-29: a taken best buy (slot 0, 0.000046046) was
refilled at 0.000045854, exactly the price of the surviving slot-1 offer, and
a ladder built over two cycles came out with slot 5 priced above slots 3-4.
The old refill interpolation ignored which slot each survivor held.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest

import offer_manager

EDGE = Decimal("0.000046046")
DEPTH_BPS = Decimal("1000")
SLOTS = 25


def _manager(buy_edge=EDGE, sell_edge=Decimal("0.00019470")):
    manager = offer_manager.OfferManager.__new__(offer_manager.OfferManager)
    manager._thin_market_edges = {"buy": buy_edge, "sell": sell_edge}
    manager._close_gap_inner_edges = {}
    manager._close_gap_refill_at_edge = False
    manager._close_gap_edge_slots = {"buy": set(), "sell": set()}
    return manager


@pytest.fixture(autouse=True)
def _thin_market():
    with (
        patch.object(offer_manager.cfg, "THIN_MARKET_MODE", True, create=True),
        patch.object(
            offer_manager.cfg, "THIN_MARKET_LADDER_DEPTH_BPS", DEPTH_BPS, create=True
        ),
    ):
        yield


def _grid(manager, slot, side="buy"):
    return manager._grid_slot_price(
        slot, side, Decimal("0.00012"), Decimal("0.1"), SLOTS
    )


def _ordered(manager, slot, side, survivors):
    price = manager._get_ladder_price(
        slot, side, Decimal("0.00012"), Decimal("0.1"), SLOTS
    )
    return manager._keep_refill_in_order(
        slot, side, price, survivors, Decimal("0.00012"), Decimal("0.1"), SLOTS
    )


def test_filled_best_buy_is_restored_to_its_own_price():
    manager = _manager()
    survivors = {s: _grid(manager, s) for s in range(1, SLOTS)}

    refill = _ordered(manager, 0, "buy", survivors)

    assert refill == _grid(manager, 0)
    assert refill > survivors[1]


def test_filled_best_sell_is_restored_to_its_own_price():
    manager = _manager()
    survivors = {s: _grid(manager, s, "sell") for s in range(1, SLOTS)}

    refill = _ordered(manager, 0, "sell", survivors)

    assert refill == _grid(manager, 0, "sell")
    assert refill < survivors[1]


def test_middle_and_last_slots_are_restored_to_their_own_price():
    manager = _manager()
    for slot in (7, SLOTS - 1):
        survivors = {s: _grid(manager, s) for s in range(SLOTS) if s != slot}
        assert _ordered(manager, slot, "buy", survivors) == _grid(manager, slot)


def test_ladder_built_over_two_cycles_stays_in_order():
    manager = _manager()
    survivors = {s: _grid(manager, s) for s in range(5)}

    prices = [_ordered(manager, s, "buy", survivors) for s in range(5, 10)]

    ladder = [survivors[s] for s in range(5)] + prices
    assert ladder == sorted(ladder, reverse=True)
    assert len(set(ladder)) == len(ladder)


def test_edge_moved_away_keeps_refill_one_grid_step_inside_the_survivor():
    """A setting change or market move pushes slot 0's grid below slot 1."""
    old = _manager()
    survivors = {s: _grid(old, s) for s in range(1, SLOTS)}
    moved = _manager(buy_edge=EDGE * Decimal("0.97"))

    refill = _ordered(moved, 0, "buy", survivors)

    step = _grid(moved, 0) - _grid(moved, 1)
    assert refill == survivors[1] + step
    assert refill > survivors[1]


def test_edge_moved_with_neighbours_on_both_sides_lands_between_them():
    old = _manager()
    survivors = {s: _grid(old, s) for s in range(SLOTS) if s != 4}
    moved = _manager(buy_edge=EDGE * Decimal("1.05"))

    refill = _ordered(moved, 4, "buy", survivors)

    assert survivors[3] > refill > survivors[5]


def test_new_settings_apply_when_they_keep_the_order():
    """Small changes reach new offers, as the live-settings notice promises."""
    old = _manager()
    survivors = {s: _grid(old, s) for s in range(SLOTS) if s != 4}
    moved = _manager(buy_edge=EDGE * Decimal("1.0001"))

    assert _ordered(moved, 4, "buy", survivors) == _grid(moved, 4)


_TIERS = {"INNER": 8, "MID": 7, "OUTER": 6, "EXTREME": 4}


def _tier_patches():
    patches = [patch.object(offer_manager.cfg, "TIER_ENABLED", True, create=True)]
    for side in ("BUY", "SELL"):
        for tier, count in _TIERS.items():
            patches.append(
                patch.object(
                    offer_manager.cfg, f"{side}_{tier}_TIER_COUNT", count, create=True
                )
            )
    return patches


def _tier_of(slot):
    edge = 0
    for tier, count in _TIERS.items():
        edge += count
        if slot < edge:
            return tier.lower()
    return "extreme"


class _FakeRiskManager:
    @staticmethod
    def get_tier_size(tier, side=None):
        del tier, side
        return Decimal("1.0")


def _create_refill(manager, slots, survivors):
    """Run create_ladder for one refill slot and return the priced offer."""
    import contextlib
    import itertools

    created_prices = []
    coins = itertools.count(1)

    def fake_create(self, offer_dict, *args, **kwargs):
        del self, offer_dict, args
        coin = kwargs.get("selected_coin_id") or f"0xcoin{next(coins)}"
        return {
            "success": True,
            "trade_id": f"trade-{coin}",
            "trade_record": {"trade_id": f"trade-{coin}"},
            "locked_coin_id": coin,
            "offer": f"offer-{coin}",
        }

    with contextlib.ExitStack() as stack:
        for p in _tier_patches():
            stack.enter_context(p)
        stack.enter_context(
            patch.object(
                offer_manager.cfg, "COIN_PREP_HEADROOM_PCT", Decimal("10"), create=True
            )
        )
        open_offers = [
            {"tier": _tier_of(s), "price_xch": str(p), "size_xch": "1.0"}
            for s, p in survivors.items()
        ]
        stack.enter_context(
            patch.object(offer_manager, "get_open_offers", return_value=open_offers)
        )
        stack.enter_context(
            patch.object(
                offer_manager.database,
                "get_open_offer_slot_prices",
                return_value=survivors,
                create=True,
            )
        )
        stack.enter_context(
            patch.object(
                offer_manager.OfferManager,
                "_select_coin_for_offer",
                side_effect=lambda *a, **k: f"0xcoin{next(coins)}",
            )
        )
        stack.enter_context(
            patch.object(
                offer_manager.OfferManager, "create_offer_with_retry", new=fake_create
            )
        )
        stack.enter_context(
            patch.object(
                offer_manager,
                "get_exact_spendable_coins_rpc",
                return_value={"success": True, "confirmed_records": []},
            )
        )
        add_offer = stack.enter_context(patch.object(offer_manager, "add_offer"))
        stack.enter_context(patch.object(offer_manager, "log_event"))
        stack.enter_context(
            patch.object(offer_manager, "get_offer_bech32", return_value="")
        )
        stack.enter_context(patch("builtins.print"))
        stack.enter_context(patch("database.lock_coin"))
        stack.enter_context(
            patch.object(
                offer_manager.cfg, "MAX_SPREAD_BPS", Decimal("3100"), create=True
            )
        )
        manager.create_ladder(
            # Live 2026-11-29: the probe-anchored mid the refill was priced on.
            mid_price=Decimal("0.00005133"),
            side="buy",
            num_offers=len(slots) if isinstance(slots, list) else 1,
            spread_fraction=Decimal("0.1"),
            total_slots=SLOTS,
            coin_ids_enabled=True,
            risk_manager=_FakeRiskManager(),
            slot_sequence=slots if isinstance(slots, list) else [slots],
        )
    for call in add_offer.call_args_list:
        price = call.kwargs.get(
            "price_xch", call.args[2] if len(call.args) > 2 else None
        )
        created_prices.append(Decimal(str(price)))
    return created_prices


def _close(a, b, tolerance=Decimal("0.001")):
    return abs(Decimal(a) - Decimal(b)) <= abs(Decimal(b)) * tolerance


def test_create_ladder_refills_the_taken_best_buy_at_its_own_price():
    """The live 2026-11-29 refill: slot 0 taken, slots 1-24 still open."""
    manager = offer_manager.OfferManager()
    manager.set_thin_market_edges(EDGE, Decimal("0.00019470"))
    survivors = {s: _grid(manager, s) for s in range(1, SLOTS)}

    prices = _create_refill(manager, 0, survivors)

    assert len(prices) == 1
    assert _close(prices[0], _grid(manager, 0))
    assert prices[0] > survivors[1]


def test_close_the_gap_inner_slot_keeps_its_campaign_price():
    manager = offer_manager.OfferManager()
    manager.set_thin_market_edges(EDGE, Decimal("0.00019470"))
    campaign_edge = EDGE * Decimal("1.04")
    manager.set_close_gap_inner_edges(campaign_edge, None, refill_at_edge=False)
    # Survivors placed so the ordering check would move a non-campaign price.
    survivors = {s: _grid(manager, s) * Decimal("1.10") for s in range(1, SLOTS)}

    prices = _create_refill(manager, 0, survivors)

    assert len(prices) == 1
    assert _close(prices[0], campaign_edge)


def test_adjacent_refills_in_one_batch_stay_in_order():
    """Codex review on #284: slots 1 and 2 refilled together after a 0.7%
    edge rise used to come out with slot 2 above slot 1."""
    manager = offer_manager.OfferManager()
    manager.set_thin_market_edges(EDGE, Decimal("0.00019470"))
    survivors = {s: _grid(manager, s) for s in range(SLOTS) if s not in (1, 2)}
    manager.set_thin_market_edges(EDGE * Decimal("1.007"), Decimal("0.00019470"))

    prices = _create_refill(manager, [1, 2], survivors)

    assert len(prices) == 2
    ladder = [survivors[0], *prices, survivors[3]]
    assert ladder == sorted(ladder, reverse=True)
    assert len(set(ladder)) == len(ladder)
