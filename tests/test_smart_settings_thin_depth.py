"""Thin-market mode must not let Smart Settings refuse a shallow outside book."""

import api_server  # noqa: F401  (loads blueprints in the supported order)


def _decide(*args, **kwargs):
    from blueprints.smart_defaults import _independent_depth_decision

    return _independent_depth_decision(*args, **kwargs)


SHALLOW = {"independent_depth_sufficient": False, "recommended_spread_bps": "800"}
DEEP = {"independent_depth_sufficient": True, "recommended_spread_bps": "400"}


def test_shallow_book_is_a_warning_in_thin_market_mode():
    refusal, warning = _decide(
        SHALLOW, thin_market_mode=True, market_confidence_state="RED"
    )
    assert refusal is None
    assert warning and "Thin market" in warning


def test_shallow_book_still_refuses_without_thin_market_mode():
    refusal, warning = _decide(
        SHALLOW, thin_market_mode=False, market_confidence_state="RED"
    )
    assert warning is None
    assert refusal["code"] == "INSUFFICIENT_INDEPENDENT_DEPTH"
    assert refusal["market_confidence"] == "RED"
    assert refusal["offer_book_policy"] is SHALLOW


def test_deep_book_neither_refuses_nor_warns():
    for thin in (True, False):
        assert _decide(
            DEEP, thin_market_mode=thin, market_confidence_state="GREEN"
        ) == (None, None)
