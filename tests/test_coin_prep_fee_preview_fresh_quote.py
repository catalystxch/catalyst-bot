"""A Coin Prep fee review must be priced from a fresh provider quote.

A cached quote keeps its original observation time, and the review expires a
minute after that. Live 2026-12-04, Refresh returned quotes that were already
part-way through their minute, and Coin Prep was refused three times.
"""

import time

import coin_prep_fee_approval
import coin_prep_fee_runtime
import tx_fees


def test_drop_cached_fee_quotes_keeps_only_recent_entries(monkeypatch):
    now = time.time()
    suggested = {
        (300, 1): (now - 50, {"fee": 1}),
        (300, 2): (now - 1, {"fee": 2}),
    }
    coinset = {(300, 1): (now - 30, {"fee": 3}), (300, 3): (now, {"fee": 4})}
    monkeypatch.setattr(tx_fees, "_SUGGESTED_FEE_CACHE", suggested)
    monkeypatch.setattr(tx_fees, "_COINSET_FEE_CACHE", coinset)

    tx_fees.drop_cached_fee_quotes(5)

    assert list(suggested) == [(300, 2)]
    assert list(coinset) == [(300, 3)]


def test_drop_cached_fee_quotes_drops_entries_from_the_future(monkeypatch):
    cache = {(300, 1): (time.time() + 120, {"fee": 1})}
    monkeypatch.setattr(tx_fees, "_SUGGESTED_FEE_CACHE", cache)
    monkeypatch.setattr(tx_fees, "_COINSET_FEE_CACHE", {})
    tx_fees.drop_cached_fee_quotes(5)
    assert cache == {}


def test_preview_clears_old_quotes_before_pricing(monkeypatch):
    order = []
    monkeypatch.setattr(
        tx_fees,
        "drop_cached_fee_quotes",
        lambda max_age: order.append(("drop", max_age)),
    )

    def snapshot(options, *, quote_provider):
        order.append(("price", None))
        return {"available": False, "reason": "FEE_ESTIMATE_UNAVAILABLE"}

    monkeypatch.setattr(
        coin_prep_fee_runtime, "read_staged_prep_fee_snapshot", snapshot
    )

    result = coin_prep_fee_approval.preview_coin_prep_fees({})

    assert result["available"] is False
    assert order == [
        ("drop", coin_prep_fee_approval._PREVIEW_QUOTE_REUSE_SECS),
        ("price", None),
    ]
    assert coin_prep_fee_approval._PREVIEW_QUOTE_REUSE_SECS <= 5
