"""Close the Gap lowers the sell price, so an inner sell outgrows its coin.

Live 2026-11-22: inner sells needed ~25.4k MZ but the inner coins held
21.6k-22.6k, so every sell create was skipped and the ask never moved.
"""

from offer_manager import OfferManager

SPEND = 25_365_000  # CAT mojos needed at the Close the Gap price


def _coin(coin_id, amount, tier="inner", designation="tier_spare"):
    return {
        "coin_id": "0x" + coin_id,
        "amount_mojos": amount,
        "designation": designation,
        "assigned_tier": tier,
    }


def _manager(monkeypatch, rows):
    monkeypatch.setattr("offer_manager.database.get_free_coins", lambda _t: rows)
    manager = OfferManager.__new__(OfferManager)
    manager._cycle_used_coin_ids = set()
    return manager


def test_picks_the_largest_inner_coin_that_covers_most_of_the_sell(monkeypatch):
    manager = _manager(
        monkeypatch,
        [
            _coin("aa", 21_586_878),
            _coin("bb", 22_648_784),
            _coin("cc", 30_000_000, "mid"),
        ],
    )
    spendable = {"aa": 21_586_878, "bb": 22_648_784, "cc": 30_000_000}

    picked = manager._shrunk_sell_coin(
        coin_size_tier="inner",
        spend_amount=SPEND,
        spendable_amounts=spendable,
        used_coin_ids=set(),
    )

    assert picked == ("bb", 22_648_784)


def test_skips_used_unspendable_and_too_small_coins(monkeypatch):
    manager = _manager(
        monkeypatch,
        [_coin("aa", 22_648_784), _coin("bb", 22_000_000), _coin("dd", 10_000_000)],
    )
    manager._cycle_used_coin_ids = {"0xaa"}

    picked = manager._shrunk_sell_coin(
        coin_size_tier="inner",
        spend_amount=SPEND,
        spendable_amounts={"aa": 22_648_784, "dd": 10_000_000},
        used_coin_ids=set(),
    )

    assert picked is None  # aa used, bb not spendable, dd under half


def test_never_shrinks_when_a_coin_already_covers_the_sell(monkeypatch):
    manager = _manager(monkeypatch, [_coin("aa", 26_000_000)])

    picked = manager._shrunk_sell_coin(
        coin_size_tier="inner",
        spend_amount=SPEND,
        spendable_amounts={"aa": 26_000_000},
        used_coin_ids=set(),
    )

    assert picked is None


def test_a_big_price_drop_still_posts_a_smaller_sell(monkeypatch):
    """A 30% drop leaves coins covering about three quarters of the sell."""
    coin = int(SPEND * 0.74)
    manager = _manager(monkeypatch, [_coin("aa", coin), _coin("bb", int(SPEND * 0.49))])

    picked = manager._shrunk_sell_coin(
        coin_size_tier="inner",
        spend_amount=SPEND,
        spendable_amounts={"aa": coin, "bb": int(SPEND * 0.49)},
        used_coin_ids=set(),
    )

    assert picked == ("aa", coin)
