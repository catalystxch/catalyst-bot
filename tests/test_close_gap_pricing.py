from decimal import Decimal as D

import pytest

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
    assert mgr._get_ladder_price(0, "sell", MID, HALF, 24) == D("0.00014")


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
