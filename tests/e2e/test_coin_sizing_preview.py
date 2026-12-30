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


@pytest.mark.parametrize("prepared", [None, "0.0001", "0.000145", "0.0002"])
def test_a_plan_that_fits_the_wallet_is_not_called_too_low(app, prepared):
    """Cost new coins at today's price, whatever price the old ones were made at.

    The first Coin Prep after an update has no recorded price at all.
    """
    query = app.evaluate(
        """async (prepared) => {
            bot_state = {pricing: {mid: 0.0001045, sell_sizing_mid: '%s',
                prepared_sell_sizing_mid: prepared},
                balances: {xch: {total: 118.797}, cat: {total: 1482692.123}}};
            window._coinPrepBuyHeadroomPct = 2;
            getWalletBalance = side => side === 'cat' ? 1482692.123 : 118.797;
            let url = '';
            apiFetch = async u => { if (String(u).includes('coin-prep')) url = url || String(u);
                throw new Error('stop'); };
            const config = {tier_enabled: true, liquidity_mode: 'two_sided',
                default_trade_xch: 2.082, max_active_buy: 50, max_active_sell: 50,
                coin_prep_headroom_pct: 15, coin_prep_multiplier: 1,
                spread_bps: 2350, min_edge_bps: 940, topup_pool_cat: 74155.795};
            const buy = {inner: 1.0718, mid: 2.0097, outer: 2.6796, extreme: 3.2155};
            const sell = {inner: 4.9925, mid: 4.1602, outer: 3.1201, extreme: 1.6641};
            const count = {inner: 15, mid: 15, outer: 12, extreme: 8};
            for (const t of Object.keys(buy)) {
                config[`buy_${t}_size_xch`] = buy[t];
                config[`sell_${t}_size_xch`] = config[`${t}_size_xch`] = sell[t];
                for (const side of ['buy', 'sell']) {
                    config[`${side}_${t}_tier_count`] = count[t];
                    config[`${side}_${t}_tier_spare_count`] = 1;
                }
            }
            await checkIfCoinPrepNeeded(config);
            return Object.fromEntries(new URL(url, 'http://x').searchParams);
        }"""
        % SELL_MID,
        prepared,
    )
    tiers = ("inner", "mid", "outer", "extreme")
    needed = sum(
        Decimal(query[f"new_{t}_cat"]) * int(query[f"{t}_cat_count"]) for t in tiers
    )
    assert needed > Decimal("1300000")
    topup = Decimal(query.get("topup_pool_cat", "0"))
    assert needed + topup <= Decimal("1482692.123")
    # Good existing coins must not be called too low either.
    existing = sum(
        Decimal(query[f"{t}_cat"]) * int(query[f"{t}_cat_count"]) for t in tiers
    )
    if existing <= Decimal("1482692.123"):
        assert existing + topup <= Decimal("1482692.123")


@pytest.mark.parametrize(
    "stale,xch_short,cat_available,title",
    [
        (True, False, 10, "Sell Price Out Of Date"),
        (False, False, 10, "Insufficient Balance"),
        (True, True, 10, "Insufficient Balance"),
        (True, True, 11, "Insufficient Balance"),
        (True, False, 0, "Insufficient Balance"),
    ],
)
def test_an_out_of_date_sell_price_is_not_called_a_low_balance(
    app, stale, xch_short, cat_available, title
):
    """After a break the sell price is a guess, so it cannot prove a shortfall."""
    shown = app.evaluate(
        """({stale, xchShort, catAvailable}) => {
            bot_state = {pricing: {mid: 0.0001045, sell_price_stale: stale}, balances: {}};
            showCoinPrepConfirm({tier_enabled: false, liquidity_mode: 'two_sided',
                default_trade_xch: 2, max_active_buy: 5, max_active_sell: 5,
                coin_prep_headroom_pct: 15}, 'must_resize', 'Your coins need splitting.', {
                balance_sufficient: false,
                xch_available_mojos: 10, xch_needed_mojos: xchShort ? 11 : 10,
                cat_available_mojos: catAvailable, cat_needed_mojos: 11,
            });
            const at = id => document.getElementById(id);
            return {banner: at('cpReasonBanner').textContent,
                button: at('cpConfirmBtn').textContent,
                disabled: at('cpConfirmBtn').disabled,
                fee: at('coinPrepConfirmOverlay').textContent};
        }""",
        {"stale": stale, "xchShort": xch_short, "catAvailable": cat_available},
    )
    guess = title == "Sell Price Out Of Date"
    assert title in shown["banner"]
    assert ("press Smart Settings" in shown["banner"]) is guess
    assert shown["button"] == (
        "Update Sell Price First" if guess else "Balance Too Low"
    )
    assert shown["disabled"] is True
    assert ("wallet balance is insufficient" in shown["fee"]) is not guess


def test_flat_readiness_check_also_sends_the_size_of_new_coins(app):
    query = app.evaluate(
        """async () => {
            bot_state = {pricing: {mid: 0.0001045, sell_sizing_mid: '0.0002'}, balances: {}};
            let url = '';
            apiFetch = async u => { if (String(u).includes('coin-prep')) url = url || String(u);
                throw new Error('stop'); };
            await checkIfCoinPrepNeeded({tier_enabled: false, liquidity_mode: 'two_sided',
                default_trade_xch: 2, max_active_buy: 5, max_active_sell: 5,
                coin_prep_headroom_pct: 15});
            return Object.fromEntries(new URL(url, 'http://x').searchParams);
        }"""
    )
    assert Decimal(query["new_prepared_cat_size"]) == Decimal("11500")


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
