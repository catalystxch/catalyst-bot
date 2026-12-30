from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from ladder_sizing import thin_market_slot_price

MID = D("0.000112")
HALF = D("0.8944")


def _manager_with_thin_edges(monkeypatch, buy, sell, thin_mode=True):
    import offer_manager

    m = offer_manager.OfferManager.__new__(offer_manager.OfferManager)
    cfg = offer_manager.cfg
    monkeypatch.setattr(cfg, "THIN_MARKET_MODE", thin_mode, raising=False)
    monkeypatch.setattr(cfg, "TIER_ENABLED", True, raising=False)
    monkeypatch.setattr(cfg, "THIN_MARKET_LADDER_DEPTH_BPS", D("1000"), raising=False)
    for side in ("BUY", "SELL"):
        for tier, n in (("INNER", 7), ("MID", 7), ("OUTER", 6), ("EXTREME", 4)):
            monkeypatch.setattr(cfg, f"{side}_{tier}_TIER_COUNT", n, raising=False)
    m.set_thin_market_edges(buy, sell)
    return m


@pytest.fixture
def mgr(monkeypatch):
    return _manager_with_thin_edges(monkeypatch, D("0.00004605"), D("0.00017927"))


def test_inner_slots_use_close_gap_edge_other_tiers_unchanged(mgr):
    mgr.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=False)
    assert mgr._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00014")
    assert mgr._get_ladder_price(0, "buy", MID, HALF, 24) == D("0.00008")
    assert mgr._get_ladder_price(6, "sell", MID, HALF, 24) == D("0.00014") * (
        1 + D("0.1") * 6 / 23
    )
    assert mgr._get_ladder_price(7, "sell", MID, HALF, 24) == D("0.00017927") * (
        1 + D("0.1") * 7 / 23
    )


def test_paused_refill_uses_edge_but_requote_uses_close_gap_price(mgr):
    mgr.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=True)
    assert mgr._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00017927")
    mgr._close_gap_requote_in_progress = True
    # Slot 1 was not refilled during the pause: a requote uses the campaign
    # price; slot 0 was refilled at the edge and stays there.
    assert mgr._get_ladder_price(1, "sell", MID, HALF, 24) == D("0.00014") * (
        1 + D("0.1") / 23
    )
    assert mgr._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00017927")


def test_clearing_returns_inner_to_edges(mgr):
    mgr.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=False)
    mgr.set_close_gap_inner_edges(None, None, refill_at_edge=False)
    assert mgr._get_ladder_price(0, "buy", MID, HALF, 24) == D("0.00004605")


def test_close_gap_edges_ignored_outside_thin_market_mode(monkeypatch):
    m = _manager_with_thin_edges(
        monkeypatch, D("0.00004605"), D("0.00017927"), thin_mode=False
    )
    plain = m._get_ladder_price(0, "sell", MID, HALF, 24)
    m.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=False)
    assert m._get_ladder_price(0, "sell", MID, HALF, 24) == plain


def test_requote_side_flag_set_during_and_restored(mgr, monkeypatch):
    import offer_manager

    seen = []

    def fake_get_open_offers(*args, **kwargs):
        seen.append(mgr._close_gap_requote_in_progress)
        raise RuntimeError("boom")

    monkeypatch.setattr(offer_manager, "get_open_offers", fake_get_open_offers)
    mgr._close_gap_requote_in_progress = False
    with pytest.raises(RuntimeError):
        mgr.requote_side("buy", D("1"))
    assert seen == [True]
    assert mgr._close_gap_requote_in_progress is False


# ---- Price planning through the real requote_side / create_ladder ----------

SELL_EDGE = D("0.00017927")
BUY_EDGE = D("0.00004605")
DEPTH = D("1000")
SLOTS = 24


def _real_manager(monkeypatch, *, thin_mode=True):
    """A real OfferManager whose wallet effects are stubbed out.

    Price planning runs for real; ``_apply_price_bounds`` records each planned
    price and drops the slot so nothing is created.
    """
    import offer_manager

    cfg = offer_manager.cfg
    m = offer_manager.OfferManager()
    for key, value in {
        "THIN_MARKET_MODE": thin_mode,
        "TIER_ENABLED": True,
        "THIN_MARKET_LADDER_DEPTH_BPS": DEPTH,
        "MAX_ACTIVE_BUY_OFFERS": SLOTS,
        "MAX_ACTIVE_SELL_OFFERS": SLOTS,
        "MAX_SPREAD_BPS": D("3000"),
        "COIN_IDS_ENABLED": False,
        "AMM_ENABLED": False,
    }.items():
        monkeypatch.setattr(cfg, key, value, raising=False)
    for side in ("BUY", "SELL"):
        for tier, n in (("INNER", 7), ("MID", 7), ("OUTER", 6), ("EXTREME", 4)):
            monkeypatch.setattr(cfg, f"{side}_{tier}_TIER_COUNT", n, raising=False)
    m.amm_monitor = None
    planned = []

    def record(price, side, price_cap=None, price_floor=None):
        planned.append(price)
        return None

    monkeypatch.setattr(m, "_apply_price_bounds", record)
    monkeypatch.setattr(m, "check_position_guard", lambda **kw: {"blocked": False})
    return m, planned


def _open_rows(side, prices_by_slot):
    tiers = ["inner"] * 7 + ["mid"] * 7 + ["outer"] * 6 + ["extreme"] * 4
    return [
        {
            "trade_id": f"{side}-{slot}",
            "side": side,
            "tier": tiers[slot],
            "price_xch": str(price),
            "size_xch": "1",
        }
        for slot, price in prices_by_slot.items()
    ]


def _requote_inner(monkeypatch, m, side, rows, slots):
    """Run the real requote_side for ``slots`` with their parents still open."""
    import database
    import offer_manager

    monkeypatch.setattr(offer_manager, "get_open_offers", lambda **kw: list(rows))
    monkeypatch.setattr(m, "_advance_pending_refresh_lineage", lambda o, s: None)
    by_parent = {
        f"intent-{slot}": (
            {"trade_id": f"{side}-{slot}"},
            {"intent_id": f"intent-{slot}", "slot_key": f"k:{slot}", "generation": 1},
            slot,
        )
        for slot in slots
    }
    monkeypatch.setattr(
        m, "_collect_staged_refresh_parents", lambda o, s: (by_parent, None)
    )
    monkeypatch.setattr(
        m,
        "plan_staged_refresh",
        lambda targets, **kw: SimpleNamespace(
            mode="stage",
            stage_parent_ids=[t["intent_id"] for t in targets],
            reason="",
        ),
    )
    monkeypatch.setattr(
        database,
        "get_free_coins",
        lambda wallet_type: (
            [{"designation": "tier_spare", "assigned_tier": "inner"}] * 10
        ),
    )
    monkeypatch.setattr(
        offer_manager, "_has_authoritative_coin_purpose", lambda c: True
    )
    return m.requote_side(
        side, SELL_EDGE / D("1.001"), allowed_tiers={"inner"}, max_offers=7
    )


def _grid(side, edge, slots):
    return [thin_market_slot_price(k, side, edge, DEPTH, SLOTS) for k in slots]


def test_close_gap_inner_requote_children_get_the_new_prices(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    parents = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=False)

    _requote_inner(monkeypatch, m, "sell", _open_rows("sell", parents), range(7))

    assert planned == _grid("sell", target, range(7))
    assert planned != [parents[k] for k in range(7)]


def test_thin_market_drift_requote_children_follow_the_moved_edge(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    parents = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    moved = SELL_EDGE * D("1.05")  # a 5% drift, well under the old ~30% band
    m.set_thin_market_edges(BUY_EDGE, moved)

    _requote_inner(monkeypatch, m, "sell", _open_rows("sell", parents), range(7))

    assert planned == _grid("sell", moved, range(7))


def test_non_thin_market_requote_children_take_the_grid_price(monkeypatch):
    """A requote child is never clamped to the parents it replaces.

    v1.4.9 and earlier interpolated non-thin requote children between their
    own surviving parents, so a requote recreated each offer at its old price.
    """
    m, planned = _real_manager(monkeypatch, thin_mode=False)
    parents = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))

    _requote_inner(monkeypatch, m, "sell", _open_rows("sell", parents), range(7))

    assert planned and len(planned) == 7
    assert planned != [parents[k] for k in range(7)]
    assert planned == sorted(planned)


def _refill(monkeypatch, m, side, rows, slots):
    import offer_manager

    monkeypatch.setattr(offer_manager, "get_open_offers", lambda **kw: list(rows))
    return m.create_ladder(
        SELL_EDGE / D("1.001"),
        side,
        num_offers=len(slots),
        slot_sequence=list(slots),
        total_slots=SLOTS,
    )


def test_paused_refill_of_an_inner_slot_uses_the_normal_edge(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=True)
    # Slot 0 filled; slots 1..6 survive at the tightened price, mid at edge.
    survivors = {k: p for k, p in enumerate(_grid("sell", target, range(7))) if k}
    survivors.update(
        {k: p for k, p in enumerate(_grid("sell", SELL_EDGE, range(SLOTS))) if k >= 7}
    )

    _refill(monkeypatch, m, "sell", _open_rows("sell", survivors), [0])

    assert planned == [SELL_EDGE]


def test_running_refill_of_an_inner_slot_uses_the_campaign_price(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=False)
    survivors = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    del survivors[2]

    _refill(monkeypatch, m, "sell", _open_rows("sell", survivors), [2])

    assert planned == _grid("sell", target, [2])


def test_paused_drift_requote_keeps_the_refilled_slot_at_the_edge(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=True)
    tight = dict(enumerate(_grid("sell", target, range(7))))
    rows = {**tight, 0: SELL_EDGE}
    _refill(monkeypatch, m, "sell", _open_rows("sell", rows), [0])  # pause refill
    planned.clear()

    # An ordinary drift requote of the inner tier while still paused: the
    # refilled slot is re-planned at the edge; slots already at their Close
    # the Gap price are left alone rather than recreated at the same price.
    _requote_inner(monkeypatch, m, "sell", _open_rows("sell", rows), range(7))

    assert planned == [SELL_EDGE]

    # Resuming clears it: the slot rejoins the campaign price.
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=False)
    planned.clear()
    _requote_inner(monkeypatch, m, "sell", _open_rows("sell", rows), [0])
    assert planned == _grid("sell", target, [0])


def _take_down_slots(monkeypatch, m, side, slots, *, statuses=None):
    """Mark ``slots`` as cancelled for a new price, not yet posted again."""
    import offer_manager

    monkeypatch.setattr(offer_manager.cfg, "CAT_ASSET_ID", "ab" * 32, raising=False)
    statuses = statuses or {}
    monkeypatch.setattr(
        offer_manager.database,
        "get_offer",
        lambda trade_id: {
            "trade_id": trade_id,
            "status": statuses.get(trade_id, "cancelled"),
        },
    )
    assert m.reprice_slots(side) == set()
    m._reprice_slots[side] = {slot: (f"{side}-{slot}", "inner") for slot in slots}


# ---- A repriced offer is not a filled one ----------------------------------
# Live 2026-12-30: with Close the Gap paused, 14 inner sells cancelled first
# and posted again got the normal edge price (0.000165) while the one replaced
# directly got the Close the Gap price (0.0001225).


def test_paused_repost_of_a_taken_down_slot_keeps_the_close_gap_price(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=True)
    rows = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    del rows[2]
    _take_down_slots(monkeypatch, m, "sell", [2])

    _refill(monkeypatch, m, "sell", _open_rows("sell", rows), [2])

    assert planned == _grid("sell", target, [2])
    # It was not filled, so it must not be remembered as an edge slot either.
    assert m._close_gap_edge_slot_set("sell") == set()


def test_paused_repost_after_a_fill_beat_the_cancel_uses_the_edge(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    m.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=True)
    rows = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    del rows[2]
    _take_down_slots(monkeypatch, m, "sell", [2], statuses={"sell-2": "filled"})

    _refill(monkeypatch, m, "sell", _open_rows("sell", rows), [2])

    assert planned == _grid("sell", SELL_EDGE, [2])


def test_paused_repost_with_an_unknown_outcome_uses_the_edge(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    m.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=True)
    rows = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    del rows[2]
    _take_down_slots(monkeypatch, m, "sell", [2])
    import offer_manager

    def broken(_trade_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(offer_manager.database, "get_offer", broken)

    _refill(monkeypatch, m, "sell", _open_rows("sell", rows), [2])

    assert planned == _grid("sell", SELL_EDGE, [2])


def test_paused_repost_of_a_slot_filled_earlier_stays_at_the_edge(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    m.set_close_gap_inner_edges(D("0.00008"), D("0.00014"), refill_at_edge=True)
    rows = dict(enumerate(_grid("sell", SELL_EDGE, range(SLOTS))))
    del rows[2]
    m._close_gap_edge_slot_set("sell").add(2)  # refilled earlier in this pause
    _take_down_slots(monkeypatch, m, "sell", [2])

    _refill(monkeypatch, m, "sell", _open_rows("sell", rows), [2])

    assert planned == _grid("sell", SELL_EDGE, [2])


# ---- A Close the Gap requote spends its coins on off-target slots ----------
# Live 2026-11-24: buy slots 0-2 sat at their Close the Gap prices while slots
# 3-5 held old offers far below. With 2-3 inner coins, every requote recreated
# slots 0-2 at identical prices (the children come in slot order) and the
# stragglers never moved, so the tier never reached target and the churn
# repeated every ~5 minutes at a fee each time.


def test_close_gap_requote_leaves_inner_slots_already_at_target(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=False)
    rows = dict(enumerate(_grid("sell", target, range(7))))
    for slot in (3, 4, 5):
        rows[slot] = target * D("1.12")  # old stragglers well above target

    result = _requote_inner(monkeypatch, m, "sell", _open_rows("sell", rows), range(7))

    assert planned == _grid("sell", target, [3, 4, 5])
    assert result["original_target_count"] == 3


def test_close_gap_requote_with_every_inner_slot_at_target_does_nothing(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    target = D("0.00014")
    m.set_close_gap_inner_edges(D("0.00008"), target, refill_at_edge=False)
    rows = dict(enumerate(_grid("sell", target, range(7))))

    result = _requote_inner(monkeypatch, m, "sell", _open_rows("sell", rows), range(7))

    assert planned == []
    assert result["offers"] == []
    assert result["tier_filter_drained"] is True
    assert result["fully_replaced"] is True


def test_requote_without_close_gap_replans_every_inner_slot(monkeypatch):
    m, planned = _real_manager(monkeypatch)
    m.set_thin_market_edges(BUY_EDGE, SELL_EDGE)
    rows = dict(enumerate(_grid("sell", SELL_EDGE, range(7))))

    _requote_inner(monkeypatch, m, "sell", _open_rows("sell", rows), range(7))

    assert planned == _grid("sell", SELL_EDGE, range(7))
