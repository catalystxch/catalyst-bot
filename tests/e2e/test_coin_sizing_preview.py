"""Coin Prep's preview must show the sizes the bot will really prepare."""

from decimal import Decimal
from pathlib import Path

import pytest

GUI = Path(__file__).resolve().parents[2] / "bot_gui.html"
SELL_MID = "0.000148845521023765996343692870201"


@pytest.fixture
def app(page):
    page.route("http://**/*", lambda route: route.abort())
    page.route("https://**/*", lambda route: route.abort())
    page.goto(GUI.as_uri(), wait_until="domcontentloaded")
    page.evaluate("currentCAT = {decimals: 3}")
    return page


def _backend_inner(price):
    from coin_prep_economics import prepared_cat_sizes

    return prepared_cat_sizes(
        live_sizes={"inner": "2.0227"},
        price=price,
        headroom_multiplier="1.15",
        cat_decimals=3,
        sell_counts={"inner": 15},
        max_offers=50,
        spread_bps="2350",
        min_edge_bps="940",
    )["inner"]


PLAN = """({sellMid, buyPadding}) => {
    bot_state = {pricing: {mid: 0.0001045, sell_sizing_mid: sellMid}, balances: {}};
    window._coinPrepBuyHeadroomPct = buyPadding;
    const plan = buildCoinPrepPlan({
        liquidityMode: 'two_sided', tradeSize: 1, maxBuy: 15, maxSell: 50,
        coinPrepMultiplier: 1, tierEnabled: true, midPrice: coinPrepSellSizingMid(0.0001045),
        headroomPct: 15, spreadBps: 2350, minEdgeBps: 940,
        innerSize: 2.0227, midSize: 1, outerSize: 1, extremeSize: 1,
        tierCountInner: 15, tierCountMid: 15, tierCountOuter: 12, tierCountExtreme: 8,
        feePoolEnabled: false
    });
    return {xch: plan.preparedTierSizesXch.inner, cat: String(plan.preparedTierSizesCat.inner)};
}"""


@pytest.mark.parametrize("sell_mid", [SELL_MID, None])
def test_preview_sizes_sells_from_the_posted_price(app, sell_mid):
    got = app.evaluate(PLAN, {"sellMid": sell_mid, "buyPadding": None})
    assert Decimal(got["cat"]) == _backend_inner(sell_mid or "0.0001045")


@pytest.mark.parametrize("padding,factor", [(None, 1.15), (2, 1.02), (0, 1.0)])
def test_preview_uses_the_buy_padding_once_it_is_set(app, padding, factor):
    got = app.evaluate(PLAN, {"sellMid": SELL_MID, "buyPadding": padding})
    assert got["xch"] == pytest.approx(2.0227 * factor)


@pytest.mark.parametrize("tiered", [True, False])
@pytest.mark.parametrize("prepared", [SELL_MID, None])
def test_readiness_check_judges_coins_by_the_price_they_were_made_for(
    app, tiered, prepared
):
    """Today's ask (0.0003) must not make good coins look wrong."""
    price = prepared or "0.0001045"
    query = app.evaluate(
        """async ({tiered, prepared}) => {
            bot_state = {pricing: {mid: 0.0001045, sell_sizing_mid: '0.0003',
                prepared_sell_sizing_mid: prepared}, balances: {}};
            window._coinPrepBuyHeadroomPct = 2;
            let url = '';
            apiFetch = async u => { if (String(u).includes('coin-prep')) url = url || String(u);
                throw new Error('stop'); };
            await checkIfCoinPrepNeeded({
                tier_enabled: tiered, liquidity_mode: 'two_sided', default_trade_xch: 2.0227,
                max_active_buy: 15, max_active_sell: 50, coin_prep_headroom_pct: 15,
                coin_prep_multiplier: 1, spread_bps: 2350, min_edge_bps: 940,
                inner_size_xch: 2.0227, mid_size_xch: 1, outer_size_xch: 1, extreme_size_xch: 1,
                inner_tier_count: 15, mid_tier_count: 15, outer_tier_count: 12, extreme_tier_count: 8,
            });
            return Object.fromEntries(new URL(url, 'http://x').searchParams);
        }""",
        {"tiered": tiered, "prepared": prepared},
    )
    xch, cat = (
        ("inner_xch", "inner_cat")
        if tiered
        else ("prepared_xch_size", "prepared_cat_size")
    )
    assert float(query[xch]) == pytest.approx(2.0227 * 1.02)
    expected = (
        _backend_inner(price)
        if tiered
        else Decimal("2.0227") / Decimal(price) * Decimal("1.15")
    )
    assert Decimal(query[cat]) == pytest.approx(expected, abs=Decimal("0.001"))


@pytest.mark.parametrize("fresh_start", [False, True])
def test_buy_padding_is_loaded_with_the_settings(app, fresh_start):
    app.evaluate(
        """(fresh) => {
            _freshStartBlankTierTemplates = fresh;
            isSettingsReviewedForCurrentPair = () => false;
            hasResumedLiveBook = () => false;
            apiFetch = async () => new Response(
                JSON.stringify({COIN_PREP_BUY_HEADROOM_PCT: '2'}),
                {headers: {'Content-Type': 'application/json'}}
            );
            window._coinPrepBuyHeadroomPct = undefined;
            v4SwitchView('settings');
        }""",
        fresh_start,
    )
    app.wait_for_function("window._coinPrepBuyHeadroomPct === 2", timeout=5000)
