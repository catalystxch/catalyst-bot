"""Close the Gap never moves a target far toward giving value away at once.

Live 2026-11-23 23:13: a bad market reading moved the sell target from
0.000121 to 0.0000842 (-30%) in one update.
"""

from decimal import Decimal as D

import close_gap


def test_a_30_percent_sell_drop_is_limited_to_one_step():
    buy, sell, limited = close_gap.limit_risky_step(
        D("0.0000834"),
        D("0.0000842"),
        last_buy=D("0.0001198"),
        last_sell=D("0.000121"),
        max_step_bps=D("500"),
    )
    assert sell == D("0.000121") * D("0.95")
    assert buy == D("0.0000834")  # a lower buy is safer: never limited
    assert limited == ["sell"]


def test_a_large_buy_rise_is_limited_to_one_step():
    buy, sell, limited = close_gap.limit_risky_step(
        D("0.00012"),
        D("0.000125"),
        last_buy=D("0.0000834"),
        last_sell=D("0.000121"),
        max_step_bps=D("500"),
    )
    assert buy == D("0.0000834") * D("1.05")
    assert sell == D("0.000125")  # a higher sell is safer: never limited
    assert limited == ["buy"]


def test_normal_tightening_steps_pass_unchanged():
    buy, sell, limited = close_gap.limit_risky_step(
        D("0.0001199"),
        D("0.0001211"),
        last_buy=D("0.0001195"),
        last_sell=D("0.0001215"),
        max_step_bps=D("500"),
    )
    assert (buy, sell, limited) == (D("0.0001199"), D("0.0001211"), [])


def test_first_quote_with_no_history_is_not_limited():
    buy, sell, limited = close_gap.limit_risky_step(
        D("0.0001"),
        D("0.0002"),
        last_buy=None,
        last_sell=None,
        max_step_bps=D("500"),
    )
    assert limited == []


def test_limiting_never_crosses_the_book():
    buy, sell, _ = close_gap.limit_risky_step(
        D("0.00013"),
        D("0.00011"),
        last_buy=D("0.0001"),
        last_sell=D("0.00014"),
        max_step_bps=D("500"),
    )
    assert buy < sell
