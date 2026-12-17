"""Trim respects each tier's count, not only the side's total.

Live 2026-12-17 15:29: after lowering the ladder from 30/30/25/15 to
15/15/13/7 per side, trim cut buys from 60 to 50 but left 30 inner and 20
mid, so outer and extreme stayed empty and the ladder never took its shape.
"""

from decimal import Decimal

import pytest

import offer_manager
from offer_manager import OfferManager

TIERS = ("INNER", "MID", "OUTER", "EXTREME")


def _offers(side, tier, count, start_price):
    return [
        {
            "trade_id": f"{side}-{tier}-{i}",
            "tier": tier,
            "price_xch": str(start_price + Decimal(i) / 1000),
        }
        for i in range(count)
    ]


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(offer_manager.cfg, "CAT_ASSET_ID", "asset", raising=False)
    monkeypatch.setattr(offer_manager.cfg, "TIER_ENABLED", True, raising=False)
    for side in ("BUY", "SELL"):
        for tier, count in zip(TIERS, (15, 15, 13, 7)):
            monkeypatch.setattr(
                offer_manager.cfg, f"{side}_{tier}_TIER_COUNT", count, raising=False
            )
    m = OfferManager.__new__(OfferManager)
    m._bot_cancelled_ids = set()
    m._advance_pending_refresh_lineage = lambda *_a, **_k: None
    m.cancelled = []
    m.cancel_offers = lambda ids, **_k: m.cancelled.extend(ids) or {}
    return m


def _trim(monkeypatch, manager, buys, sells=()):
    rows = list(buys) + list(sells)
    monkeypatch.setattr(
        offer_manager,
        "get_open_offers",
        lambda side=None, **_k: [r for r in rows if r["trade_id"].startswith(side)],
    )
    # Wallet rows carry no tier; trim must look it up from the DB rows.
    strip = lambda offers: [{k: v for k, v in o.items() if k != "tier"} for o in offers]
    return manager.trim_excess_offers(
        Decimal("1"), wallet_buys=strip(buys), wallet_sells=strip(sells)
    )


def test_over_full_tiers_are_trimmed_to_their_own_count(monkeypatch, manager):
    buys = _offers("buy", "inner", 30, Decimal("0.9")) + _offers(
        "buy", "mid", 20, Decimal("0.8")
    )

    trimmed = _trim(monkeypatch, manager, buys)

    assert trimmed == 20
    cancelled = set(manager.cancelled)
    assert sum(c.startswith("buy-inner") for c in cancelled) == 15
    assert sum(c.startswith("buy-mid") for c in cancelled) == 5


def test_tier_trim_drops_that_tiers_offers_furthest_from_mid(monkeypatch, manager):
    buys = _offers("buy", "inner", 16, Decimal("0.9"))

    _trim(monkeypatch, manager, buys)

    # Prices rise toward mid (1.0) with the index, so index 0 is furthest.
    assert manager.cancelled == ["buy-inner-0"]


def test_a_ladder_within_every_tier_is_left_alone(monkeypatch, manager):
    buys = (
        _offers("buy", "inner", 15, Decimal("0.9"))
        + _offers("buy", "mid", 15, Decimal("0.8"))
        + _offers("buy", "outer", 13, Decimal("0.7"))
        + _offers("buy", "extreme", 7, Decimal("0.6"))
    )

    assert _trim(monkeypatch, manager, buys) == 0
    assert manager.cancelled == []


def test_side_total_still_caps_offers_without_a_known_tier(monkeypatch, manager):
    untiered = [
        {"trade_id": f"buy-x-{i}", "price_xch": str(Decimal("0.5") + Decimal(i) / 1000)}
        for i in range(52)
    ]

    trimmed = _trim(monkeypatch, manager, untiered)

    assert trimmed == 2
    assert manager.cancelled == ["buy-x-0", "buy-x-1"]


def test_tiers_off_keeps_the_side_total_only(monkeypatch, manager):
    monkeypatch.setattr(offer_manager.cfg, "TIER_ENABLED", False, raising=False)
    buys = _offers("buy", "inner", 30, Decimal("0.9"))

    assert _trim(monkeypatch, manager, buys) == 0


def test_sells_are_trimmed_per_tier_too(monkeypatch, manager):
    sells = _offers("sell", "inner", 30, Decimal("1.1")) + _offers(
        "sell", "outer", 9, Decimal("1.3")
    )

    trimmed = _trim(monkeypatch, manager, [], sells)

    assert trimmed == 15
    assert all(c.startswith("sell-inner") for c in manager.cancelled)
    # Sells above mid: the highest prices are furthest.
    assert "sell-inner-29" in manager.cancelled
    assert "sell-inner-0" not in manager.cancelled
