"""The "Keep in reserve" field drives Smart Settings and is saved with it."""

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

GUI = Path(__file__).resolve().parents[2] / "bot_gui.html"


@pytest.fixture
def app(page):
    page.route("http://**/*", lambda route: route.abort())
    page.route("https://**/*", lambda route: route.abort())
    page.goto(GUI.as_uri(), wait_until="domcontentloaded")
    return page


RUN = """async (reply) => {
    currentCAT = {asset_id: 'a'.repeat(64), wallet_id: 2, decimals: 3, name: 'TestCAT'};
    const picker = document.getElementById('configCatSelector');
    picker.innerHTML = '<option value="1" selected>TestCAT</option>';
    getSettingsSelectedCAT = () => ({...currentCAT});
    let url = '';
    refreshBalances = async () => {};
    _fetchDbxIncentiveInfo = async () => null;
    apiFetch = async u => {
        if (String(u).includes('smart-defaults?')) {
            url = String(u);
            return {ok: true, json: async () => reply};
        }
        throw new Error('offline');
    };
    await getSmartDefaults();
    return url;
}"""


def _params(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


@pytest.mark.parametrize(
    "typed,sent", [("12", "12"), ("30", "30"), ("1", "5"), ("99", "50"), ("", "12")]
)
def test_the_reserve_is_sent_with_smart_settings(app, typed, sent):
    assert app.input_value("#configKeepInReservePct") == "12"
    app.evaluate(
        "v => document.getElementById('configKeepInReservePct').value = v", typed
    )
    params = _params(app.evaluate(RUN, {"error": "stop"}))
    assert params["keep_in_reserve_pct"] == sent


def test_the_position_limit_is_sent_unless_smart_settings_picked_it(app):
    app.evaluate("document.getElementById('configMaxPositionXch').value = '60'")
    assert _params(app.evaluate(RUN, {"error": "stop"}))["position_limit_xch"] == "60"

    app.evaluate("window._autoPositionLimitXch = 60")
    assert _params(app.evaluate(RUN, {"error": "stop"}))["position_limit_xch"] == "auto"

    app.evaluate("document.getElementById('configMaxPositionXch').value = '80'")
    assert _params(app.evaluate(RUN, {"error": "stop"}))["position_limit_xch"] == "80"


def test_typing_the_limit_makes_it_the_operators_choice(app):
    app.evaluate("window._autoPositionLimitXch = 5")
    assert app.evaluate("getChosenPositionLimitParam()") == "auto"
    app.evaluate(
        """() => {
            const field = document.getElementById('configMaxPositionXch');
            field.value = '5';
            field.dispatchEvent(new Event('input', {bubbles: true}));
        }"""
    )
    assert app.evaluate("getChosenPositionLimitParam()") == 5
    assert app.evaluate("keepInReserveSettings().max_position_auto_xch") == 0


def test_the_saved_automatic_limit_is_loaded_again():
    source = GUI.read_text(encoding="utf-8")
    load = source.index("const mp = g('MAX_POSITION_XCH')")
    assert "g('MAX_POSITION_AUTO_XCH')" in source[load : load + 500]


def _row(app, data):
    app.evaluate(RUN, data)
    return app.text_content("#smartDefaultsResultBody")


def test_the_result_shows_the_real_share_of_each_side(app):
    text = _row(
        app,
        {
            "expected_share_buy_pct": 86.4,
            "expected_share_sell_pct": 78.1,
            "max_position_xch": 141.8,
        },
    )
    assert "86.4%" in text and "78.1%" in text
    assert "position limit" not in text.lower()


def test_the_result_says_when_the_position_limit_is_in_the_way(app):
    text = _row(
        app,
        {
            "expected_share_buy_pct": 65,
            "expected_share_sell_pct": None,
            "position_limited": True,
            "max_position_xch": 77.3,
        },
    )
    assert "77.3 XCH" in text and "position limit" in text.lower()
    assert "Sells" not in text


def test_the_plan_is_applied_and_ready_to_save(app):
    app.evaluate(
        RUN,
        {
            "keep_in_reserve_pct": 20,
            "coin_prep_buy_headroom_pct": 2,
            "coin_prep_headroom_pct": 15,
            "max_position_xch": 141.8,
            "position_limit_chosen": False,
        },
    )
    assert app.input_value("#configKeepInReservePct") == "20"
    assert app.evaluate("window._coinPrepBuyHeadroomPct") == 2
    assert app.evaluate("window._autoPositionLimitXch") == 141.8


@pytest.mark.parametrize("reply_asset", ["a", "b"])
def test_smart_settings_refreshes_its_tokens_stale_sell_pricing(app, reply_asset):
    result = app.evaluate(
        """async replyAsset => {
        currentCAT = {asset_id: 'a'.repeat(64), wallet_id: 2, decimals: 3, name: 'TestCAT'};
        document.getElementById('configCatSelector').innerHTML = '<option value="1" selected>TestCAT</option>';
        getSettingsSelectedCAT = () => ({...currentCAT});
        refreshBalances = async () => {};
        _fetchDbxIncentiveInfo = async () => null;
        isPairDataReadyFor = () => true;
        getWalletBalance = () => 100;
        bot_state = {pricing: {mid: 0.0001, sell_sizing_mid: '0.00009',
            sell_price_stale: true, prepared_sell_sizing_mid: '0.00008'}, balances: {}};
        let refreshed = 0;
        apiFetch = async (url, options = {}) => {
            if (String(url).includes('smart-defaults?')) return new Response(JSON.stringify({
                smart_mid_price: 0.0001, _data_sources: {mid_price: 0.0001},
                max_active_buy: 50, max_active_sell: 50,
            }), {status: 200});
            if (String(url).endsWith('/status') && options.cache === 'no-store') {
                refreshed += 1;
                return new Response(JSON.stringify({current_cat: {asset_id: replyAsset.repeat(64)},
                    pricing: {sell_sizing_mid: '0.00015', sell_price_stale: false,
                        prepared_sell_sizing_mid: '0.00007'}}), {status: 200});
            }
            throw new Error('offline');
        };
        await getSmartDefaults();
        return {refreshed, stale: sellPriceIsStale(), price: coinPrepSellSizingMid(0.0001),
            prepared: coinPrepPreparedSellMid(0.0001)};
    }""",
        reply_asset,
    )
    assert result["refreshed"] == 1
    assert result["stale"] is (reply_asset != "a")
    assert result["price"] == ("0.00015" if reply_asset == "a" else "0.00009")
    assert result["prepared"] == "0.00008"


def test_save_sends_the_reserve_and_the_buy_padding(app):
    saved = app.evaluate(
        """async () => {
            selectedCAT = currentCAT = {asset_id: 'a'.repeat(64), wallet_id: 2, decimals: 3, name: 'TestCAT'};
            document.getElementById('configKeepInReservePct').value = '20';
            window._coinPrepBuyHeadroomPct = 2;
            window._autoPositionLimitXch = 141.8;
            return keepInReserveSettings();
        }"""
    )
    assert saved == {
        "keep_in_reserve_pct": 20,
        "coin_prep_buy_headroom_pct": 2,
        "max_position_auto_xch": 141.8,
    }
    app.evaluate("window._coinPrepBuyHeadroomPct = null")
    assert app.evaluate("keepInReserveSettings()") == {
        "keep_in_reserve_pct": 20,
        "max_position_auto_xch": 141.8,
    }
    source = GUI.read_text(encoding="utf-8")
    assert (
        "...keepInReserveSettings(),"
        in source[source.index("async function saveConfig") :]
    )
