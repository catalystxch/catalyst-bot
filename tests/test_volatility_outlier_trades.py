"""One off-price trade on a thin book must not set a 300% spread.

The MZ/XCH completed trades on Dexie for 2026-11-14 .. 2026-12-04 (date,
XCH per MZ). Dec 1's taken bids sit ~60% under the window median and Dec 3
is a single 5,000 MZ sell ~60% over it. Averaged per day they read as a
+308% daily move, which the offer-book policy turned into a 311.6% spread.
"""

from decimal import Decimal

from market_data_collector import _analyze_volatility, _calendar_day_gap
from offer_book_policy import MAX_VOLATILITY_SPREAD_BPS, derive_offer_book_policy

MZ_TRADES_DEC_2026 = [
    ("2026-11-14", 0.00012),
    ("2026-11-14", 0.000142857143),
    ("2026-11-14", 0.000137931034),
    ("2026-11-14", 0.000133333333),
    ("2026-11-19", 0.000139690611),
    ("2026-11-19", 0.00018472586),
    ("2026-11-19", 0.000142120015),
    ("2026-11-19", 0.000141512668),
    ("2026-11-19", 0.000142727365),
    ("2026-11-19", 0.000179449262),
    ("2026-11-19", 0.000143334719),
    ("2026-11-19", 0.000140297962),
    ("2026-11-19", 0.000148381778),
    ("2026-11-19", 0.000140905311),
    ("2026-11-20", 0.000116769668),
    ("2026-11-21", 0.000117812277),
    ("2026-11-21", 0.000119376186),
    ("2026-11-21", 0.000118854877),
    ("2026-11-21", 0.00011989751),
    ("2026-11-21", 0.000117290963),
    ("2026-11-21", 0.000116769749),
    ("2026-11-21", 0.000118333582),
    ("2026-11-21", 0.00011937621),
    ("2026-11-21", 0.000118333582),
    ("2026-11-21", 0.000117812277),
    ("2026-11-21", 0.00011833363),
    ("2026-11-21", 0.000118854877),
    ("2026-11-21", 0.000116769668),
    ("2026-11-21", 0.00011989751),
    ("2026-11-21", 0.000117290963),
    ("2026-11-21", 0.000117291034),
    ("2026-11-21", 0.000116769749),
    ("2026-11-21", 0.00011937621),
    ("2026-11-21", 0.000119376186),
    ("2026-11-21", 0.000117812336),
    ("2026-11-22", 0.00011989751),
    ("2026-11-22", 9.71747471e-05),
    ("2026-11-22", 9.66999411e-05),
    ("2026-11-22", 8.91416463e-05),
    ("2026-11-22", 8.9536082e-05),
    ("2026-11-22", 9.62795105e-05),
    ("2026-11-22", 9.03249431e-05),
    ("2026-11-22", 9.45977741e-05),
    ("2026-11-22", 9.41773366e-05),
    ("2026-11-22", 8.99305089e-05),
    ("2026-11-22", 9.50182049e-05),
    ("2026-11-22", 9.54386409e-05),
    ("2026-11-22", 9.58590715e-05),
    ("2026-11-29", 4.60460005e-05),
    ("2026-11-29", 0.000194698898),
    ("2026-11-30", 4.60460005e-05),
    ("2026-12-01", 4.56622786e-05),
    ("2026-12-01", 4.60460005e-05),
    ("2026-12-01", 4.58541386e-05),
    ("2026-12-01", 4.54704183e-05),
    ("2026-12-01", 5.02512563e-05),
    ("2026-12-01", 4.60459986e-05),
    ("2026-12-03", 0.00019),
    ("2026-12-04", 0.00014084507),
    ("2026-12-04", 0.000164121435),
    ("2026-12-04", 0.000142857143),
    ("2026-12-04", 0.000163957316),
    ("2026-12-04", 0.000138888889),
    ("2026-12-04", 0.000137931034),
]


def _raw(trades):
    return {
        "dexie_ticker": {},
        "dexie_trades": {
            "trades": [
                {"date": f"{day}T12:00:00Z", "price": price, "xch_amount": 1.0}
                for day, price in trades
            ]
        },
    }


def _policy(volatility_bps):
    return derive_offer_book_policy(
        risk_profile="balanced",
        configured_offer_size_xch=Decimal("5"),
        independent_depth_xch=Decimal("100"),
        volatility_bps=volatility_bps,
        churn_score=0,
        network_fee_xch=Decimal("0"),
        expected_cancel_requotes=0,
        minimum_profit_xch=Decimal("0"),
    )


def test_real_mz_outliers_do_not_read_as_a_300_percent_day():
    result = _analyze_volatility(_raw(MZ_TRADES_DEC_2026))
    assert 0 < result["max_single_move_pct"] < 25

    spread = Decimal(
        _policy(Decimal(str(result["max_single_move_pct"] * 100)))[
            "recommended_spread_bps"
        ]
    )
    assert spread < Decimal("3000")


def test_move_across_a_gap_is_spread_over_its_days():
    trades = [("2026-01-01", 1.0)] * 4 + [("2026-01-02", 1.0)] * 4
    trades += [("2026-01-12", 1.2)] * 4  # +20% over ten days
    result = _analyze_volatility(_raw(trades))
    assert result["max_single_move_pct"] == 2.0


def test_real_daily_move_still_counts():
    trades = [("2026-01-01", 1.0)] * 4 + [("2026-01-02", 1.0)] * 4
    trades += [("2026-01-03", 1.3)] * 4  # +30% in one day, within the band
    result = _analyze_volatility(_raw(trades))
    assert result["max_single_move_pct"] == 30.0


def test_calendar_day_gap():
    assert _calendar_day_gap("2026-12-01", "2026-12-03") == 2
    assert _calendar_day_gap("2026-12-01", "2026-12-01") == 1
    assert _calendar_day_gap("bad", "2026-12-01") == 1


def test_volatility_widening_is_capped():
    huge = _policy(Decimal("30812"))
    assert Decimal(huge["volatility_widening_bps"]) == MAX_VOLATILITY_SPREAD_BPS
    assert Decimal(huge["recommended_spread_bps"]) == Decimal("350") + (
        MAX_VOLATILITY_SPREAD_BPS
    )
    small = _policy(Decimal("300"))
    assert Decimal(small["recommended_spread_bps"]) == Decimal("650")
