"""Offers left on the wrong side of the market are repriced first.

Live v1.4.25, 2026-12-12: Close the Gap paused on a fill and left inner
offers at its old prices. The market then moved past them:

* 08:28-08:48 three inner buys at 0.0000702 sat above the two cheapest own
  sells (0.0000694). Two empty buy slots below them were refilled "in order"
  just above the stale buys (0.0000703), which the profitability check
  rejects every time: the buy side stalled at 98/100.
* 09:11 the market rose to 0.0000753. A capped sell requote (6 of 88) took
  the sells nearest the probe-anchored price (0.0000832) and left the two
  inner sells at 0.0000694, below the market, untouched; the baseline then
  advanced, so they were never repriced.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import offer_manager

D = Decimal


def _offer(trade_id, price, tier="mid"):
    return {
        "trade_id": trade_id,
        "price_xch": str(price),
        "tier": tier,
        "created_at": f"2026-12-12 09:00:{trade_id[-2:]}",
    }


def _manager():
    manager = offer_manager.OfferManager.__new__(offer_manager.OfferManager)
    manager._thin_market_edges = {}
    manager._close_gap_inner_edges = {}
    manager._close_gap_refill_at_edge = False
    manager._close_gap_edge_slots = {"buy": set(), "sell": set()}
    return manager


# ── Requote order ────────────────────────────────────────────────────


SELLS = [
    _offer("mid-01", D("0.00009374")),
    _offer("mid-02", D("0.00009383")),
    _offer("inner-03", D("0.00007275"), "inner"),
    _offer("stale-04", D("0.00006938"), "inner"),
    _offer("stale-05", D("0.00006945"), "inner"),
    _offer("far-06", D("0.00009700"), "extreme"),
]


def test_sells_below_the_market_are_requoted_first():
    ordered = _manager()._sort_open_offers_for_requote(
        SELLS, "sell", mid_price=D("0.00008324"), market_mid=D("0.00007530")
    )

    ids = [o["trade_id"] for o in ordered]
    # Deepest below the market first, then the rest by distance as before.
    assert ids[:3] == ["stale-04", "stale-05", "inner-03"]
    assert ids[3:] == ["mid-01", "mid-02", "far-06"]


def test_buys_above_the_market_are_requoted_first():
    buys = [
        _offer("mid-01", D("0.00004465")),
        _offer("stale-02", D("0.00007021"), "inner"),
        _offer("stale-03", D("0.00007013"), "inner"),
        _offer("inner-04", D("0.00004581"), "inner"),
    ]

    ordered = _manager()._sort_open_offers_for_requote(
        buys, "buy", mid_price=D("0.00005077"), market_mid=D("0.00006721")
    )

    assert [o["trade_id"] for o in ordered] == [
        "stale-02",
        "stale-03",
        "inner-04",
        "mid-01",
    ]


def test_without_a_market_mid_the_order_is_unchanged():
    manager = _manager()

    ordered = manager._sort_open_offers_for_requote(
        SELLS, "sell", mid_price=D("0.00008324")
    )

    distance = [abs(D(o["price_xch"]) - D("0.00008324")) for o in ordered]
    assert distance == sorted(distance)


def test_capped_requote_takes_the_wrong_side_sells(monkeypatch):
    manager = offer_manager.OfferManager()
    monkeypatch.setattr(offer_manager, "get_open_offers", lambda **_kw: list(SELLS))
    monkeypatch.setattr(
        manager, "_advance_pending_refresh_lineage", lambda *_args: None
    )
    seen = {}

    def _collect(open_offers, _side):
        seen["ids"] = [o["trade_id"] for o in open_offers]
        return {}, "stop_here"

    monkeypatch.setattr(manager, "_collect_staged_refresh_parents", _collect)
    confidence = SimpleNamespace(trusted_midpoint=D("0.00007530"))

    manager.requote_side(
        "sell", D("0.00008324"), max_offers=2, market_confidence=confidence
    )

    assert seen["ids"] == ["stale-04", "stale-05"]


@pytest.mark.parametrize(
    "confidence",
    [
        None,
        SimpleNamespace(trusted_midpoint=None),
        SimpleNamespace(trusted_midpoint="not a price"),
        {"trusted_midpoint": D("0")},
    ],
)
def test_unusable_market_mid_falls_back_to_distance(confidence):
    assert offer_manager.OfferManager._market_mid_from(confidence) is None


def test_market_mid_is_read_from_a_dict_or_object():
    assert offer_manager.OfferManager._market_mid_from(
        {"trusted_midpoint": D("0.00007")}
    ) == D("0.00007")
    assert offer_manager.OfferManager._market_mid_from(
        SimpleNamespace(trusted_midpoint=D("0.00007"))
    ) == D("0.00007")


# ── Refill order ─────────────────────────────────────────────────────

EDGE = D("0.000046046")
SLOTS = 25
MID = D("0.00012")


@pytest.fixture
def thin_market():
    with (
        patch.object(offer_manager.cfg, "THIN_MARKET_MODE", True, create=True),
        patch.object(
            offer_manager.cfg, "THIN_MARKET_LADDER_DEPTH_BPS", D("1000"), create=True
        ),
    ):
        yield


def _refill(manager, slot, side, survivors):
    price = manager._get_ladder_price(slot, side, MID, D("0.1"), SLOTS)
    return price, manager._keep_refill_in_order(
        slot, side, price, survivors, MID, D("0.1"), SLOTS
    )


def test_refill_does_not_follow_a_stale_buy_above_the_market(thin_market):
    manager = _manager()
    manager._thin_market_edges = {"buy": EDGE, "sell": D("0.00019470")}
    # Slots 2-4 survive at a stale price above the market mid.
    survivors = {2: D("0.0001300"), 3: D("0.0001299"), 4: D("0.0001298")}

    grid, refill = _refill(manager, 0, "buy", survivors)

    assert refill == grid
    assert refill < MID


def test_refill_does_not_follow_a_stale_sell_below_the_market(thin_market):
    manager = _manager()
    manager._thin_market_edges = {"buy": EDGE, "sell": D("0.00019470")}
    survivors = {2: D("0.0001100"), 3: D("0.0001101")}

    grid, refill = _refill(manager, 0, "sell", survivors)

    assert refill == grid
    assert refill > MID


def test_refill_between_two_stale_buys_keeps_its_grid_price(thin_market):
    manager = _manager()
    manager._thin_market_edges = {"buy": EDGE, "sell": D("0.00019470")}
    survivors = {0: D("0.0001301"), 2: D("0.0001299")}

    grid, refill = _refill(manager, 1, "buy", survivors)

    assert refill == grid
    assert refill < MID
