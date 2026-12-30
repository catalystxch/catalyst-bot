"""Trim respects each tier's count, not only the side's total.

Live 2026-12-17 15:29: after lowering the ladder from 30/30/25/15 to
15/15/13/7 per side, trim cut buys from 60 to 50 but left 30 inner and 20
mid, so outer and extreme stayed empty and the ladder never took its shape.
"""

from decimal import Decimal

import pytest

import offer_manager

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
    m = offer_manager.OfferManager.__new__(offer_manager.OfferManager)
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


# --- Slots left over from an older, larger ladder ---------------------------
#
# Live 2026-12-17: every slot from 0 to 49 was held by an offer placed under
# the 100-offer layout.  Cancelling only the surplus kept 15 mid buys in slots
# 30-44, which now belong to outer and extreme, so those tiers stayed empty.


class _Book:
    """Open offers with ladder slots, driven by the real trim and planner."""

    def __init__(self, monkeypatch, manager, total=50):
        self.rows, self.total, self.manager = [], total, manager
        self.serial = 0
        monkeypatch.setattr(offer_manager.cfg, "MAX_ACTIVE_BUY_OFFERS", total)
        monkeypatch.setattr(offer_manager.cfg, "MAX_ACTIVE_SELL_OFFERS", total)
        monkeypatch.setattr(offer_manager, "get_open_offers", self._open)
        monkeypatch.setattr(
            offer_manager.database,
            "get_active_offer_slot_keys",
            lambda asset_id, side: [
                f"ladder:{asset_id}:{side}:{r['slot']}" for r in self._open(side)
            ],
            raising=False,
        )
        monkeypatch.setattr(
            offer_manager.database,
            "get_open_offer_slots",
            lambda asset_id, side: {r["trade_id"]: r["slot"] for r in self._open(side)},
            raising=False,
        )
        manager.is_slot_suspended = lambda *_a: False

    def _open(self, side=None, **_k):
        return [r for r in self.rows if r["side"] == side]

    def add(self, side, tier, slots):
        for slot in slots:
            self.serial += 1
            step = Decimal(slot + 1) / 1000
            self.rows.append(
                {
                    "trade_id": f"{side}-{self.serial}",
                    "side": side,
                    "tier": tier,
                    "slot": slot,
                    "price_xch": str(1 - step if side == "buy" else 1 + step),
                }
            )

    def trim(self):
        self.manager.cancelled.clear()
        wallet = {
            side: [
                {"trade_id": r["trade_id"], "price_xch": r["price_xch"]}
                for r in self._open(side)
            ]
            for side in ("buy", "sell")
        }
        count = self.manager.trim_excess_offers(
            Decimal("1"), wallet_buys=wallet["buy"], wallet_sells=wallet["sell"]
        )
        gone = set(self.manager.cancelled)
        self.rows = [r for r in self.rows if r["trade_id"] not in gone]
        return count

    def refill(self, side, limit=5):
        slots = self.manager.get_replenishment_slots(
            side, self.total, cat_asset_id="asset"
        )[:limit]
        for slot in slots:
            tier = self.manager._classify_tier(slot, self.total, side=side)
            self.add(side, tier, [slot])
        return len(slots)

    def shape(self, side):
        tiers = [r["tier"] for r in self._open(side)]
        return tuple(tiers.count(t.lower()) for t in TIERS)


def test_old_layout_reaches_the_configured_shape_then_stops_cancelling(
    monkeypatch, manager
):
    book = _Book(monkeypatch, manager)
    book.add("buy", "inner", range(0, 30))
    book.add("buy", "mid", range(30, 50))
    book.add("sell", "inner", range(0, 30))
    book.add("sell", "mid", range(30, 34))
    book.add("sell", "outer", range(34, 43))
    book.add("sell", "extreme", range(43, 50))

    first = book.trim()
    later = 0
    for _ in range(12):
        book.refill("buy")
        book.refill("sell")
        later += book.trim()

    assert book.shape("buy") == (15, 15, 13, 7)
    assert book.shape("sell") == (15, 15, 13, 7)
    assert first == 54  # 35 buys and 19 sells: only offers in the wrong slot
    assert later == 0


def test_slots_past_the_end_of_a_smaller_ladder_are_released(monkeypatch, manager):
    """One such slot makes the planner refuse the whole side."""
    book = _Book(monkeypatch, manager)
    book.add("buy", "outer", [60, 61])

    assert book.trim() == 2
    assert book.refill("buy") == 5


def test_a_misplaced_offer_that_blocks_nothing_is_kept(monkeypatch, manager):
    book = _Book(monkeypatch, manager)
    book.add("buy", "inner", range(0, 15))
    book.add("buy", "mid", [30])  # A swapped pair: neither tier is short of slots.
    book.add("buy", "outer", [16, *range(31, 43)])

    assert book.trim() == 0


def test_unreadable_slots_fall_back_to_tier_counts(monkeypatch, manager):
    book = _Book(monkeypatch, manager)
    book.add("buy", "inner", range(0, 16))

    def unreadable(**_k):
        raise RuntimeError("database busy")

    monkeypatch.setattr(offer_manager.database, "get_open_offer_slots", unreadable)

    assert book.trim() == 1


def test_a_closed_gate_defers_the_trim_without_an_error(monkeypatch, manager):
    """The first side's cancel closes the gate until it is proven."""
    logged = []
    monkeypatch.setattr(
        offer_manager, "log_event", lambda level, name, *_a, **_k: logged.append(level)
    )

    def refuse(*_a, **_k):
        raise offer_manager.mutation_gate.MutationBlocked("WAITING")

    manager.cancel_offers = refuse

    assert _trim(monkeypatch, manager, _offers("buy", "inner", 16, Decimal("0.9"))) == 0
    assert "error" not in logged


# --- More offers allowed than the tier counts add up to ----------------------
#
# Settings says "Any extra slots will fall into Extreme", and the planner does
# that.  Trim capped each side at the tier counts instead, so the bot placed
# the extra offers and cancelled them again, every cycle, paying fees.


def _cycles_after_settling(book, settle=30, watch=10):
    for _ in range(settle):
        book.trim()
        book.refill("buy")
        book.refill("sell")
    return sum(
        book.trim() + book.refill("buy") + book.refill("sell") for _ in range(watch)
    )


def test_offers_beyond_the_tier_counts_stay_in_extreme(monkeypatch, manager):
    book = _Book(monkeypatch, manager, total=60)  # Tier counts add up to 50.

    assert _cycles_after_settling(book) == 0
    assert book.shape("buy") == (15, 15, 13, 17)
    assert book.shape("sell") == (15, 15, 13, 17)


def test_tiers_off_uses_the_offer_limit_not_old_tier_counts(monkeypatch, manager):
    monkeypatch.setattr(offer_manager.cfg, "TIER_ENABLED", False, raising=False)
    book = _Book(monkeypatch, manager, total=60)

    assert _cycles_after_settling(book) == 0
    assert len(book._open("buy")) == len(book._open("sell")) == 60


def test_an_offer_limit_below_the_tier_counts_still_settles(monkeypatch, manager):
    book = _Book(monkeypatch, manager, total=40)

    assert _cycles_after_settling(book) == 0
    assert book.shape("buy") == (15, 15, 10, 0)
