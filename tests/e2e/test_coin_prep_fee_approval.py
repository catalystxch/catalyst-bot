"""Browser acceptance for explicit Coin Prep fee approval."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect


pytestmark = pytest.mark.e2e


def _open_gui(page) -> None:
    gui = Path(__file__).resolve().parents[2] / "bot_gui.html"
    page.goto(gui.as_uri(), wait_until="domcontentloaded")


def test_skip_coin_prep_escapes_status_coin_counts(page):
    _open_gui(page)
    malicious_count = '<img src=x onerror="window.__coinCountInjected=true">'
    page.evaluate(
        """async count => {
            window.__coinCountInjected = false;
            window.apiFetch = async path => {
                if (!String(path).endsWith('/coin-prep/status')) throw new Error('Unexpected request');
                return new Response(JSON.stringify({xch_coins: count, cat_coins: count}), {status: 200});
            };
            await handleSkipCoinPrep();
        }""",
        malicious_count,
    )
    needed = page.locator("#skipCoinNeeded")
    expect(needed).to_contain_text(malicious_count)
    assert needed.locator("img").count() == 0
    assert page.evaluate("window.__coinCountInjected") is False


def _preview(*, available: bool = True) -> dict:
    if not available:
        return {
            "success": False,
            "available": False,
            "reason": "FEE_ESTIMATE_UNAVAILABLE",
            "dispatch_authorized": False,
        }
    return {
        "success": True,
        "available": True,
        "preview_id": "a" * 64,
        "scope_sha256": "c" * 64,
        "plan_sha256": "b" * 64,
        "dispatch_authorized": False,
        "wallet": {
            "network": "mainnet",
            "wallet_type": "sage",
            "wallet_fingerprint": 736588221,
            "wallet_id": 2,
            "xch_wallet_id": 1,
            "asset_id": "b" * 64,
            "ticker": "MZ",
            "campaign_id": None,
            "session_id": "c" * 64,
        },
        "target_seconds": 300,
        "preparation_transaction_count_min": 2,
        "preparation_transaction_count_max": 4,
        "estimated_preparation_fee_mojos": "12000000",
        "estimated_cancellation_fee_mojos": "4000000",
        "estimated_total_fee_mojos": "16000000",
        "estimated_minimum_fee_mojos": "8000000",
        "suggested_maximum_fee_mojos": "16000000",
        "fee_coin_principal_mojos": "2000000000",
        "fee_funding_mojos": "88000000000",
        "funded": True,
        "observed_at": 1_800_000_000,
        "expires_at": 1_800_000_060,
        "inclusion_is_guaranteed": False,
        "stages": [
            {
                "stage_id": "prep_cat",
                "cost_kind": "exact_unsigned",
                "transaction_count_min": 1,
                "transaction_count_max": 1,
                "cancellation": False,
                "quote": {
                    "source": "coinset",
                    "observed_at": 1_800_000_000,
                    "expires_at": 1_800_000_060,
                    "fee_mojos": "4000000",
                },
            },
            {
                "stage_id": "prep_xch",
                "cost_kind": "projected",
                "transaction_count_min": 1,
                "transaction_count_max": 3,
                "cancellation": False,
                "quote": {
                    "source": "full_node",
                    "observed_at": 1_800_000_000,
                    "expires_at": 1_800_000_060,
                    "fee_mojos": "4000000",
                },
            },
        ],
    }


def test_zero_headroom_is_preserved_in_saved_coin_prep_plan(page):
    _open_gui(page)
    result = page.evaluate(
        """async () => {
            document.getElementById('configCoinPrepHeadroomPct').value = '0';
            let validated = null;
            window.showStyledConfirm = async () => true;
            window.apiFetch = async (path, options = {}) => {
                if (String(path).endsWith('/settings/validate')) {
                    validated = JSON.parse(options.body);
                    return new Response(JSON.stringify({valid: false, errors: [{message: 'test stop'}], warnings: []}), {status: 200});
                }
                throw new Error(`Unexpected request: ${path}`);
            };
            await saveConfig();
            return {headroom: validated?.coin_prep_headroom_pct,
                    displayed: getCoinPrepHeadroomPct(document.getElementById('configCoinPrepHeadroomPct').value)};
        }"""
    )
    assert result == {"headroom": 0, "displayed": 0}


def test_zero_headroom_wallet_verification_uses_unpadded_coin_size(page):
    _open_gui(page)
    query = page.evaluate(
        """async () => {
            let seen = null;
            window.apiFetch = async path => {
                // Startup requests can interleave with this awaited probe.
                if (String(path).includes('/coin-prep/verify?')) seen = String(path);
                return new Response(JSON.stringify({all_sufficient: true, balance_sufficient: true}), {status: 200});
            };
            await checkIfCoinPrepNeeded({
                tier_enabled: false, liquidity_mode: 'two_sided',
                default_trade_xch: 0.1, max_active_buy: 3, max_active_sell: 3,
                coin_prep_headroom_pct: 0,
            });
            return new URLSearchParams(seen.split('?')[1]).get('prepared_xch_size');
        }"""
    )
    assert query == "0.1"


def test_fee_preview_formats_pair_ticker_without_repeating_xch(page):
    _open_gui(page)
    preview = _preview()
    preview["wallet"]["ticker"] = "MZ_XCH"
    page.evaluate("preview => renderCoinPrepFeePreview(preview)", preview)
    expect(page.locator("#cpFeeWalletPair")).to_have_text(
        "Sage 736588221 · wallet 2 · MZ/XCH · mainnet"
    )


@pytest.mark.parametrize("reported", [False, True])
def test_fee_preview_discloses_unknown_network_evidence_and_exact_observed_values(
    page, reported
):
    _open_gui(page)
    preview = _preview()
    if reported:
        preview["stages"][0]["quote"]["network_evidence"] = {
            "full_node_synced": True,
            "mempool_size": "0",
            "mempool_fees": "9007199254740993",
            "last_block_cost": "20000000",
        }
    page.evaluate("preview => renderCoinPrepFeePreview(preview)", preview)
    expect(page.locator("#cpFeeNetwork")).to_contain_text("provider sync unknown")
    expect(page.locator("#cpFeeNetwork")).to_contain_text("congestion data unavailable")
    if reported:
        expect(page.locator("#cpFeeNetwork")).to_contain_text("provider synced")
        expect(page.locator("#cpFeeNetwork")).to_contain_text("mempool transactions 0")
        expect(page.locator("#cpFeeNetwork")).to_contain_text("9007199254740993 mojos")


def test_fee_preview_age_advances_and_expired_quote_cannot_be_approved(page):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """preview => {
            const initialNow = Math.floor(Date.now() / 1000);
            preview.observed_at = initialNow;
            preview.expires_at = initialNow + 2;
            renderCoinPrepFeePreview(preview);
            const before = document.getElementById('cpFeeSource').textContent;
            const originalNow = Date.now;
            Date.now = () => (initialNow + 3) * 1000;
            try {
                updateCoinPrepFeeFreshness();
                return {
                    before,
                    after: document.getElementById('cpFeeSource').textContent,
                    disabled: document.getElementById('cpConfirmBtn').disabled,
                    maximum: validateCoinPrepFeeMaximum(),
                };
            } finally {
                Date.now = originalNow;
            }
        }""",
        preview,
    )
    assert "0s old" in result["before"]
    assert "3s old" in result["after"]
    assert "expired" in result["after"]
    assert result["disabled"] is True
    assert result["maximum"] is None


def test_wallet_check_hides_previous_runs_expired_fee_approval(page):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """preview => {
            const now = Math.floor(Date.now() / 1000);
            preview.observed_at = now - 5000;
            preview.expires_at = now - 4700;
            renderCoinPrepFeePreview(preview);
            const shownBefore = document.getElementById('cpFeePanel').style.display;
            showCoinPrepConfirmLoading({});
            return {
                shownBefore,
                shownDuringCheck: document.getElementById('cpFeePanel').style.display,
                previewCleared: _coinPrepFeePreview === null,
                timerCleared: _coinPrepFeeAgeTimer === null,
            };
        }""",
        preview,
    )
    assert result["shownBefore"] != "none"
    assert result["shownDuringCheck"] == "none"
    assert result["previewCleared"] is True
    assert result["timerCleared"] is True


@pytest.mark.parametrize(
    "viewport", [{"width": 1280, "height": 720}, {"width": 800, "height": 600}]
)
def test_fee_review_keeps_approval_visible_and_details_collapsed(page, viewport):
    _open_gui(page)
    page.add_style_tag(content="#startupOverlay { display: none !important; }")
    page.set_viewport_size(viewport)
    page.evaluate(
        """preview => {
        document.getElementById('startupOverlay').style.display = 'none';
        const now = Math.floor(Date.now() / 1000);
        preview.observed_at = now;
        preview.expires_at = now + 60;
        document.getElementById('coinPrepConfirmOverlay').classList.add('active');
        showCoinPrepView('confirm');
        renderCoinPrepFeePreview(preview);
    }""",
        _preview(),
    )
    expect(page.locator("#cpFeeMaximumSummary")).to_have_text("0.000016 XCH")
    expect(page.locator("#cpFeeNetwork")).not_to_be_visible()
    expect(page.locator("#cpConfirmXchSize")).not_to_be_visible()
    button = page.locator("#cpConfirmBtn")
    expect(button).to_be_enabled()
    expect(button).to_be_in_viewport(ratio=1)
    page.locator("#cpFeeAdvanced > summary").click()
    expect(page.locator("#cpFeeMaximumInput")).to_be_visible()
    page.locator("#cpFeeMaximumInput").fill("0.000020000001")
    expect(page.locator("#cpFeeMaximumSummary")).to_have_text("0.000020000001 XCH")
    page.locator("#cpFeeMaximumInput").fill("0.000001")
    expect(button).to_be_disabled()
    expect(page.locator("#cpFeeInputError")).to_contain_text("cap must retain")


def test_expired_review_names_refresh_instead_of_staying_estimating(page):
    _open_gui(page)
    page.evaluate(
        """preview => {
        preview.observed_at = Date.now() / 1000 - 120;
        preview.expires_at = Date.now() / 1000 - 60;
        document.getElementById('cpConfirmBtn').textContent = 'Estimating network fees…';
        renderCoinPrepFeePreview(preview);
    }""",
        _preview(),
    )
    expect(page.locator("#cpConfirmBtn")).to_be_disabled()
    expect(page.locator("#cpConfirmBtn")).to_have_text("Refresh fee estimate first")


def test_default_history_choice_keeps_everything_without_another_prompt(page):
    _open_gui(page)
    result = page.evaluate("""async () => {
        let calls = 0;
        window.apiFetch = async () => { calls += 1; throw new Error('History lookup should be opt-in'); };
        return {choice: await askPrepHistoryChoice(), calls};
    }""")
    assert result["calls"] == 0
    assert result["choice"] == {
        "action": "proceed",
        "resets": {"pnl": False, "offers": False, "counters": False},
    }


def test_advanced_history_option_still_opens_existing_choice(page):
    _open_gui(page)
    page.add_style_tag(content="#startupOverlay { display: none !important; }")
    page.evaluate("""() => {
        document.getElementById('cpReviewHistory').checked = true;
        window.apiFetch = async () => new Response(JSON.stringify({
            success: true, has_data: true, has_pnl_data: true, fills: 3,
        }), {status: 200});
        window.__choice = askPrepHistoryChoice();
    }""")
    expect(page.locator("#prepHistoryChoiceModal")).to_be_visible()
    page.locator("#prepHistoryContinueBtn").click()
    assert page.evaluate("window.__choice") == {
        "action": "proceed",
        "resets": {"pnl": False, "offers": False, "counters": False},
    }


def test_fee_preview_is_read_only_and_renders_lossless_operator_evidence(page):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """async preview => {
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                window.__feeCalls.push({path: String(path), body: options.body || null});
                if (!String(path).includes('/coin-prep/fee-preview')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(preview), {
                    status: 200,
                    headers: {'Content-Type': 'application/json'},
                });
            };
            const value = await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            return {value, calls: window.__feeCalls};
        }""",
        preview,
    )

    assert result["value"] is True
    assert [call["path"] for call in result["calls"]] == ["/api/coin-prep/fee-preview"]
    expect(page.locator("#cpFeeWalletPair")).to_have_text(
        "Sage 736588221 · wallet 2 · MZ/XCH · mainnet"
    )
    expect(page.locator("#cpFeeTxCount")).to_have_text("2–4 preparation transactions")
    expect(page.locator("#cpFeeEstimate")).to_contain_text("0.000016 XCH")
    expect(page.locator("#cpFeePrincipal")).to_contain_text(
        "0.002 XCH prepared as coin principal, not spent as fees"
    )
    expect(page.locator("#cpFeeSource")).to_contain_text("Coinset + Full node")
    expect(page.locator("#cpFeeEvidence")).to_contain_text("1 exact · 1 projected")
    expect(page.locator("#cpFeeStages")).to_contain_text(
        "prep cat: exact unsigned, 1 transaction, 0.000004 XCH each (Coinset)"
    )
    expect(page.locator("#cpFeeStages")).to_contain_text(
        "prep xch: projected, 1–3 transactions, 0.000004 XCH each (Full node)"
    )
    expect(page.locator("#cpFeeDisclaimer")).to_contain_text("not a guarantee")
    expect(page.locator("#cpConfirmBtn")).to_be_enabled()


def test_confirmation_records_budget_before_one_launch_and_preserves_exact_strings(
    page,
):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """async preview => {
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                const body = options.body ? JSON.parse(options.body) : null;
                window.__feeCalls.push({path: String(path), body});
                if (String(path).includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {status: 200});
                }
                if (String(path).includes('/coin-prep/fee-approval')) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                    return new Response(JSON.stringify({
                        success: true,
                        approval_id: 'd'.repeat(64),
                        total_fee_mojos: body.maximum_fee_mojos,
                        dispatch_authorized: false,
                    }), {status: 200});
                }
                if (String(path).includes('/coin-prep/trigger')) {
                    return new Response(JSON.stringify({success: true}), {status: 200});
                }
                throw new Error(`Unexpected request: ${path}`);
            };
            window.askPrepHistoryChoice = async () => ({
                action: 'proceed', resets: {pnl: false, offers: false, counters: false},
            });
            window.pollCoinPrepProgress = () => {};
            await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            document.getElementById('cpFeeMaximumInput').value = '0.000020000001';
            document.getElementById('configCoinPrepMultiplier').value = '9';
            await Promise.all([startCoinPrepFromModal(), startCoinPrepFromModal()]);
            return window.__feeCalls;
        }""",
        preview,
    )

    approval_calls = [call for call in result if "/fee-approval" in call["path"]]
    trigger_calls = [call for call in result if "/trigger" in call["path"]]
    assert len(approval_calls) == 1
    assert approval_calls[0]["body"] == {
        "preview_id": "a" * 64,
        "maximum_fee_mojos": "20000001",
        "cancellation_reserve_mojos": "4000000",
    }
    assert len(trigger_calls) == 1
    assert trigger_calls[0]["body"]["fee_approval_id"] == "d" * 64
    assert str(trigger_calls[0]["body"]["coin_multiplier"]) == "1"


def test_unavailable_fee_quote_blocks_approval_and_launch(page):
    _open_gui(page)
    unavailable = _preview(available=False)
    result = page.evaluate(
        """async unavailable => {
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                window.__feeCalls.push(String(path));
                return new Response(JSON.stringify(unavailable), {status: 503});
            };
            const value = await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            return {value, calls: window.__feeCalls};
        }""",
        unavailable,
    )

    assert result["value"] is False
    assert result["calls"] == ["/api/coin-prep/fee-preview"]
    expect(page.locator("#cpFeeStatus")).to_contain_text("Fee estimate unavailable")
    expect(page.locator("#cpConfirmBtn")).to_be_disabled()


def test_missing_price_explains_how_to_unblock_the_review(page):
    _open_gui(page)
    page.evaluate("showCoinPrepFeeUnavailable('FEE_PREP_PRICE_UNAVAILABLE')")
    status = page.locator("#cpFeeStatus")
    expect(status).to_contain_text("FEE_PREP_PRICE_UNAVAILABLE")
    expect(status).to_contain_text("no live two-sided price")
    expect(status).to_contain_text("Run Smart Settings again")
    expect(page.locator("#cpConfirmBtn")).to_be_disabled()


def test_saved_sizing_price_is_disclosed_with_its_save_time(page):
    _open_gui(page)
    text = page.evaluate(
        """preview => {
            const saved = new Date(Date.now() - 5 * 60 * 1000).toISOString();
            renderCoinPrepFeePreview({...preview, sizing_price: {
                source: 'saved', price_xch: '0.00006093', saved_at: saved}});
            return document.getElementById('cpFeeSizingPrice').textContent;
        }""",
        _preview(),
    )
    assert "saved price of 0.00006093 XCH" in text
    assert "saved 5 minutes ago" in text
    assert "price itself may be older" in text

    page.evaluate("showCoinPrepFeeUnavailable('FEE_ESTIMATE_UNAVAILABLE')")
    expect(page.locator("#cpFeeSizingPrice")).to_have_text("")


def test_live_sizing_price_shows_no_saved_price_notice(page):
    _open_gui(page)
    text = page.evaluate(
        """preview => {
            renderCoinPrepFeePreview({...preview, sizing_price: {
                source: 'live', price_xch: '0.01', saved_at: null}});
            return document.getElementById('cpFeeSizingPrice').textContent;
        }""",
        _preview(),
    )
    assert text == ""


def test_provider_outage_discloses_sources_and_reasons_without_enabling_approval(page):
    _open_gui(page)
    unavailable = {
        **_preview(available=False),
        "provider_failures": [
            {
                "source": "full_node_rpc",
                "reason": "fee_provider_unsynced",
                "observed_at": 1000,
            },
            {
                "source": "coinset",
                "reason": "fee_provider_rate_limited",
                "observed_at": None,
            },
        ],
    }
    result = page.evaluate(
        """async data => {
        window.apiFetch = async () => new Response(JSON.stringify(data), {status: 200});
        return await refreshCoinPrepFeePreview({coin_multiplier: '1'});
    }""",
        unavailable,
    )
    assert result is False
    expect(page.locator("#cpFeeStatus")).to_contain_text("Full node: not synced")
    expect(page.locator("#cpFeeStatus")).to_contain_text("Coinset: rate limited")
    expect(page.locator("#cpConfirmBtn")).to_be_disabled()


@pytest.mark.parametrize("confirm", [False, True])
def test_renewal_uses_displayed_cumulative_cap_and_retains_cancellation_protection(
    page, confirm
):
    _open_gui(page)
    preview = {
        **_preview(),
        "minimum_cumulative_fee_mojos": "39000000",
        "suggested_maximum_fee_mojos": "39000000",
        "minimum_cancellation_reserve_mojos": "15000000",
        "fee_accounting": {
            "held_fee_mojos": "8000000",
            "spent_fee_mojos": "12000000",
            "committed_fee_mojos": "20000000",
            "noncancellation_committed_fee_mojos": "12000000",
            "protected_cancellation_fee_mojos": "15000000",
        },
    }
    result = page.evaluate(
        """async ({preview, confirm}) => {
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                const body = options.body ? JSON.parse(options.body) : null;
                window.__feeCalls.push({path: String(path), body});
                if (String(path).endsWith('/fee-preview')) {
                    return new Response(JSON.stringify(preview), {status: 200});
                }
                if (String(path).endsWith('/fee-approval') && confirm) {
                    return new Response(JSON.stringify({success: false, reason: 'test stop'}), {status: 400});
                }
                throw new Error(`Unexpected mutation: ${path}`);
            };
            window.askPrepHistoryChoice = async () => ({
                action: 'proceed', resets: {pnl: false, offers: false, counters: false}});
            await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            const input = document.getElementById('cpFeeMaximumInput');
            if (!confirm) input.value = '0.000038';
            input.dispatchEvent(new Event('input'));
            const disabled = document.getElementById('cpConfirmBtn').disabled;
            const disclosure = document.getElementById('cpFeePanel').textContent;
            await startCoinPrepFromModal();
            return {calls: window.__feeCalls, disabled, disclosure};
        }""",
        {"preview": preview, "confirm": confirm},
    )
    assert result["disabled"] is (not confirm)
    approval_calls = [
        call for call in result["calls"] if call["path"].endswith("/fee-approval")
    ]
    assert len(approval_calls) == int(confirm)
    if confirm:
        assert approval_calls[0]["body"] == {
            "preview_id": "a" * 64,
            "maximum_fee_mojos": "39000000",
            "cancellation_reserve_mojos": "15000000",
        }
    assert "0.000012 XCH spent" in result["disclosure"]
    assert "0.000008 XCH held" in result["disclosure"]
    assert "0.000015 XCH" in result["disclosure"]


def test_stale_confirmation_refreshes_preview_without_triggering_wallet_work(page):
    _open_gui(page)
    first = _preview()
    second = {**_preview(), "preview_id": "e" * 64}
    result = page.evaluate(
        """async ({first, second}) => {
            window.__feeCalls = [];
            window.__unexpectedMutations = [];
            let previews = 0;
            window.apiFetch = async (path, options = {}) => {
                const url = String(path);
                if (url.includes('/coin-prep/fee-preview')) {
                    window.__feeCalls.push(url);
                    const value = previews++ === 0 ? first : second;
                    return new Response(JSON.stringify(value), {status: 200});
                }
                if (url.includes('/coin-prep/fee-approval')) {
                    window.__feeCalls.push(url);
                    return new Response(JSON.stringify({
                        success: false, reason: 'FEE_APPROVAL_STALE', dispatch_authorized: false,
                    }), {status: 409});
                }
                const method = String(options.method || 'GET').toUpperCase();
                if (method !== 'GET') {
                    window.__unexpectedMutations.push(`${method} ${url}`);
                    throw new Error(`Wallet mutation must not run: ${method} ${url}`);
                }
                return new Response(JSON.stringify({success: true}), {status: 200});
            };
            window.askPrepHistoryChoice = async () => ({
                action: 'proceed', resets: {pnl: false, offers: false, counters: false},
            });
            await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            await startCoinPrepFromModal();
            return {
                calls: window.__feeCalls,
                unexpectedMutations: window.__unexpectedMutations,
                activePreview: _coinPrepFeePreview && _coinPrepFeePreview.preview_id,
            };
        }""",
        {"first": first, "second": second},
    )

    assert result["calls"] == [
        "/api/coin-prep/fee-preview",
        "/api/coin-prep/fee-approval",
        "/api/coin-prep/fee-preview",
    ]
    assert result["unexpectedMutations"] == []
    assert result["activePreview"] == "e" * 64
    expect(page.locator("#cpConfirmBtn")).to_be_enabled()


def test_history_cancel_records_no_fee_approval_or_trigger(page):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """async preview => {
            window.__feeCalls = [];
            window.apiFetch = async (path) => {
                window.__feeCalls.push(String(path));
                if (String(path).includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {status: 200});
                }
                throw new Error(`No approval or wallet mutation expected: ${path}`);
            };
            window.askPrepHistoryChoice = async () => ({action: 'cancel'});
            await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            await startCoinPrepFromModal();
            return window.__feeCalls;
        }""",
        preview,
    )

    assert result == ["/api/coin-prep/fee-preview"]


def test_quote_expiring_during_history_choice_does_not_record_approval(page):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """async preview => {
            const originalDateNow = Date.now;
            const now = Math.floor(Date.now() / 1000);
            preview.observed_at = now;
            preview.expires_at = now + 2;
            window.__feeCalls = [];
            window.apiFetch = async path => {
                window.__feeCalls.push(String(path));
                if (String(path).includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {status: 200});
                }
                throw new Error(`Expired quote must not be approved: ${path}`);
            };
            window.askPrepHistoryChoice = async () => {
                Date.now = () => (now + 3) * 1000;
                return {action: 'proceed', resets: {pnl: false, offers: false, counters: false}};
            };
            try {
                await refreshCoinPrepFeePreview({coin_multiplier: '1'});
                await startCoinPrepFromModal();
                return {calls: window.__feeCalls,
                        disabled: document.getElementById('cpConfirmBtn').disabled,
                        label: document.getElementById('cpConfirmBtn').textContent};
            } finally {
                Date.now = originalDateNow;
            }
        }""",
        preview,
    )
    # The expired estimate is refreshed for review, never approved.
    assert result["calls"] == [
        "/api/coin-prep/fee-preview",
        "/api/coin-prep/fee-preview",
    ]
    assert result["disabled"] is True
    # Nothing started: the button must not keep saying "Starting..." (live
    # 2026-11-28 06:39 it stayed stuck there after the refusal).
    assert "Starting" not in result["label"]


def test_expiry_during_history_choice_refreshes_and_keeps_the_choice(page):
    """Live 2026-12-04: Coin Prep was refused three times because the estimate
    expired while the history question was open. The fresh estimate must be
    shown for review, and approving it must not ask the question again."""
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """async preview => {
            const originalDateNow = Date.now;
            const now = Math.floor(Date.now() / 1000);
            let clock = now;
            Date.now = () => clock * 1000;
            let previews = 0;
            window.__feeCalls = [];
            window.__historyAsked = 0;
            window.apiFetch = async (path, options = {}) => {
                const url = String(path);
                window.__feeCalls.push(url);
                if (url.includes('/coin-prep/fee-preview')) {
                    previews += 1;
                    return new Response(JSON.stringify({
                        ...preview,
                        preview_id: String(previews).repeat(64).slice(0, 64),
                        observed_at: clock,
                        expires_at: clock + 60,
                    }), {status: 200});
                }
                if (url.includes('/coin-prep/fee-approval')) {
                    window.__approvedPreview = JSON.parse(options.body).preview_id;
                    throw new Error('stop after approval');
                }
                throw new Error(`Unexpected call: ${url}`);
            };
            window.askPrepHistoryChoice = async () => {
                window.__historyAsked += 1;
                clock += 75;  // the question outlasts the estimate
                return {action: 'proceed', resets: {pnl: false, offers: false, counters: false}};
            };
            try {
                await refreshCoinPrepFeePreview({coin_multiplier: '1'});
                await startCoinPrepFromModal();
                const afterExpiry = {
                    calls: [...window.__feeCalls],
                    enabled: !document.getElementById('cpConfirmBtn').disabled,
                    status: document.getElementById('cpFeeStatus').textContent,
                };
                await startCoinPrepFromModal();
                return {afterExpiry, calls: window.__feeCalls,
                        historyAsked: window.__historyAsked,
                        approvedPreview: window.__approvedPreview,
                        rememberedAfterLaunch: _coinPrepHistoryChoice};
            } finally {
                Date.now = originalDateNow;
            }
        }""",
        preview,
    )
    assert result["afterExpiry"]["calls"] == [
        "/api/coin-prep/fee-preview",
        "/api/coin-prep/fee-preview",
    ]
    assert result["afterExpiry"]["enabled"] is True
    assert "history choice is kept" in result["afterExpiry"]["status"]
    assert result["calls"][-1] == "/api/coin-prep/fee-approval"
    assert result["historyAsked"] == 1
    assert result["approvedPreview"] == "2" * 64
    # The failed launch consumed the choice; a retry asks again.
    assert result["rememberedAfterLaunch"] is None


def test_fee_endpoints_have_native_desktop_bridge_equivalence(page):
    _open_gui(page)
    assert (
        page.evaluate("_apiBridgeMethod('/api/coin-prep/fee-preview', 'POST')")
        == "preview_coin_prep_fees"
    )
    assert (
        page.evaluate("_apiBridgeMethod('/api/coin-prep/fee-approval', 'POST')")
        == "approve_coin_prep_fees"
    )


def test_coin_prep_cancel_all_forwards_the_confirmed_approval_context(page):
    _open_gui(page)
    approval_id = "d" * 64

    result = page.evaluate(
        """async approvalId => {
            bot_state = {running: false, offers: {buy: [{}], sell: [{}]}};
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                window.__feeCalls.push({path: String(path), body: options.body || null});
                return new Response(JSON.stringify({success: false, error: 'test stop'}), {
                    status: 400,
                    headers: {'Content-Type': 'application/json'},
                });
            };
            await cancelAllOffers({
                source: 'coin_prep',
                openBuyCount: 1,
                openSellCount: 1,
                openOfferCount: 2,
                prepPayload: {fee_approval_id: approvalId},
            });
            await confirmCancelAll();
            return window.__feeCalls;
        }""",
        approval_id,
    )

    assert result == [
        {
            "path": "/api/offers/cancel_all",
            "body": json.dumps(
                {"source": "coin_prep", "fee_approval_id": approval_id},
                separators=(",", ":"),
            ),
        }
    ]


def test_async_cancel_budget_failure_opens_fresh_fee_review_without_retry(page):
    _open_gui(page)
    preview = _preview()
    approval_id = "d" * 64

    result = page.evaluate(
        """async ({preview, approvalId}) => {
            bot_state = {running: false, offers: {buy: [{}], sell: [{}]}};
            window.__feeCalls = [];
            window.__statusReads = 0;
            window.apiFetch = async (path, options = {}) => {
                const url = String(path);
                window.__feeCalls.push({path: url, body: options.body || null});
                if (url.includes('/offers/cancel_all/status')) {
                    window.__statusReads += 1;
                    return new Response(JSON.stringify({
                        success: true,
                        running: false,
                        complete: false,
                        phase: 'error',
                        reason_code: 'FEE_CAMPAIGN_BUDGET_EXCEEDED',
                        message: 'Cancel all failed: FEE_CAMPAIGN_BUDGET_EXCEEDED',
                    }), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                if (url.includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {
                        status: 200,
                        headers: {'Content-Type': 'application/json'},
                    });
                }
                if (url.includes('/offers/cancel_all')) {
                    return new Response(JSON.stringify({
                        success: true, async: true, total: 2, timeout_seconds: 180,
                    }), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                if (url.includes('/status')) {
                    return new Response(JSON.stringify({success: true}), {
                        status: 200,
                        headers: {'Content-Type': 'application/json'},
                    });
                }
                throw new Error(`Unexpected test request: ${url}`);
            };
            fetchStatus = async () => {};
            updateResumeOverview = () => {};
            await cancelAllOffers({
                source: 'coin_prep',
                openBuyCount: 1,
                openSellCount: 1,
                openOfferCount: 2,
                prepPayload: {fee_approval_id: approvalId},
            });
            await confirmCancelAll();
            await new Promise(resolve => setTimeout(resolve, 2200));
            clearCancelAllCompletionTimers();
            stopCancelAllProgressPolling();
            return {
                calls: window.__feeCalls,
                overlay: document.getElementById('coinPrepConfirmOverlay').classList.contains('active'),
                banner: document.getElementById('cpReasonBanner').textContent,
            };
        }""",
        {"preview": preview, "approvalId": approval_id},
    )

    cancel_calls = [
        call
        for call in result["calls"]
        if "/offers/cancel_all" in call["path"] and "/status" not in call["path"]
    ]
    preview_calls = [
        call for call in result["calls"] if "/coin-prep/fee-preview" in call["path"]
    ]
    assert len(cancel_calls) == 1
    assert len(preview_calls) == 1
    assert result["overlay"] is True
    assert "new cumulative maximum" in result["banner"]


def test_generic_cancel_budget_failure_opens_campaign_fee_review(page):
    _open_gui(page)
    preview = _preview()

    result = page.evaluate(
        """async preview => {
            bot_state = {running: false, offers: {buy: [{}], sell: [{}]}};
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                const url = String(path);
                window.__feeCalls.push({path: url, body: options.body || null});
                if (url.includes('/offers/cancel_all/status')) {
                    return new Response(JSON.stringify({
                        success: true,
                        running: false,
                        complete: false,
                        phase: 'error',
                        reason_code: 'FEE_CAMPAIGN_BUDGET_EXCEEDED',
                        message: 'Cancel all failed: FEE_CAMPAIGN_BUDGET_EXCEEDED',
                    }), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                if (url.includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {
                        status: 200,
                        headers: {'Content-Type': 'application/json'},
                    });
                }
                if (url.includes('/offers/cancel_all')) {
                    return new Response(JSON.stringify({
                        success: true, async: true, total: 2, timeout_seconds: 180,
                    }), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                throw new Error(`Unexpected test request: ${url}`);
            };
            fetchStatus = async () => {};
            updateResumeOverview = () => {};
            await cancelAllOffers();
            await confirmCancelAll();
            await new Promise(resolve => setTimeout(resolve, 2200));
            clearCancelAllCompletionTimers();
            stopCancelAllProgressPolling();
            return {
                calls: window.__feeCalls,
                overlay: document.getElementById('coinPrepConfirmOverlay').classList.contains('active'),
                banner: document.getElementById('cpReasonBanner').textContent,
            };
        }""",
        preview,
    )

    cancel_calls = [
        call
        for call in result["calls"]
        if "/offers/cancel_all" in call["path"] and "/status" not in call["path"]
    ]
    preview_calls = [
        call for call in result["calls"] if "/coin-prep/fee-preview" in call["path"]
    ]
    assert len(cancel_calls) == 1
    assert len(preview_calls) == 1
    assert result["overlay"] is True
    assert "new cumulative maximum" in result["banner"]


@pytest.mark.parametrize(
    "reason",
    [
        "FEE_APPROVAL_STALE",
        "FEE_APPROVAL_LEGACY_UNSCOPED",
        "FEE_APPROVAL_RECOVERY_ONLY",
        "FEE_APPROVAL_RECOVERY_ACTION_MISMATCH",
    ],
)
def test_stale_cancel_approval_opens_fresh_fee_review(page, reason):
    _open_gui(page)
    preview = _preview()

    result = page.evaluate(
        """async ({preview, reason}) => {
            bot_state = {running: false, offers: {buy: [{}], sell: [{}]}};
            window.__feeCalls = [];
            window.apiFetch = async (path, options = {}) => {
                const url = String(path);
                window.__feeCalls.push({path: url, body: options.body || null});
                if (url.includes('/offers/cancel_all/status')) {
                    return new Response(JSON.stringify({
                        success: true, running: false, complete: false,
                        phase: 'error', reason_code: reason,
                        message: `Cancel all failed: ${reason}`,
                    }), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                if (url.includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {
                        status: 200, headers: {'Content-Type': 'application/json'},
                    });
                }
                if (url.includes('/offers/cancel_all')) {
                    return new Response(JSON.stringify({
                        success: true, async: true, total: 2, timeout_seconds: 180,
                    }), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                throw new Error(`Unexpected test request: ${url}`);
            };
            fetchStatus = async () => {};
            updateResumeOverview = () => {};
            await cancelAllOffers();
            await confirmCancelAll();
            await new Promise(resolve => setTimeout(resolve, 2200));
            clearCancelAllCompletionTimers();
            stopCancelAllProgressPolling();
            return {
                calls: window.__feeCalls,
                overlay: document.getElementById('coinPrepConfirmOverlay').classList.contains('active'),
                banner: document.getElementById('cpReasonBanner').textContent,
            };
        }""",
        {"preview": preview, "reason": reason},
    )

    preview_calls = [
        call for call in result["calls"] if "/coin-prep/fee-preview" in call["path"]
    ]
    assert len(preview_calls) == 1
    assert result["overlay"] is True
    assert "expired" in result["banner"].lower() or "stale" in result["banner"].lower()


def test_operator_cap_below_displayed_plan_fails_closed_before_approval(page):
    _open_gui(page)
    preview = _preview()
    result = page.evaluate(
        """async preview => {
            window.__feeCalls = [];
            window.apiFetch = async path => {
                // Ignore unrelated background startup polling.
                if (String(path).includes('/coin-prep/')) window.__feeCalls.push(String(path));
                if (String(path).includes('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify(preview), {status: 200});
                }
                if (String(path).includes('/coin-prep/')) {
                    throw new Error(`Approval must remain blocked: ${path}`);
                }
                return new Response(JSON.stringify({success: true}), {status: 200});
            };
            await refreshCoinPrepFeePreview({coin_multiplier: '1'});
            const input = document.getElementById('cpFeeMaximumInput');
            input.value = '0.000005';
            input.dispatchEvent(new Event('input'));
            await startCoinPrepFromModal();
            return window.__feeCalls;
        }""",
        preview,
    )

    assert result == ["/api/coin-prep/fee-preview"]
    expect(page.locator("#cpFeeInputError")).to_contain_text("0.000016 XCH")
    expect(page.locator("#cpConfirmBtn")).to_be_disabled()


def test_restart_restores_pending_fee_accounting_without_duplicate_preview_or_launch(
    page,
):
    _open_gui(page)
    status = {
        "success": True,
        "running": False,
        "complete": False,
        "phase": "idle",
        "progress": 0.5,
        "message": "Previous worker stopped",
        "overlapping_coin_prep_blocked": True,
        "fee_resume_required": True,
        "fee_approval_id": "d" * 64,
        "fee_approval": {
            "approval_id": "d" * 64,
            "state": "submitted_awaiting_confirmation",
            "total_fee_mojos": "20000001",
            "cancellation_reserve_mojos": "4000000",
            "held_fee_mojos": "12000000",
            "spent_fee_mojos": "4000000",
            "remaining_fee_mojos": "4000001",
            "remaining_preparation_fee_mojos": "1",
            "unresolved_operation_count": 1,
            "pending_operation": {
                "fee_mojos": "12000000",
                "cancellation": False,
                "effect_state": "submitted_awaiting_confirmation",
            },
            "dispatch_authorized": False,
        },
    }
    result = page.evaluate(
        """async status => {
            window.__feeCalls = [];
            window.apiFetch = async path => {
                window.__feeCalls.push(String(path));
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`No preview, approval or launch expected: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            settingsReviewed = true;
            coinPrepStatus = 'none';
            const restored = await restoreCoinPrepReadiness();
            return {
                restored,
                calls: window.__feeCalls,
                coinPrepStatus,
                modalOpen: document.getElementById('coinPrepConfirmOverlay').classList.contains('active'),
                progressDisplay: document.getElementById('coinPrepProgressView').style.display,
            };
        }""",
        status,
    )

    assert result == {
        "restored": True,
        "calls": ["/api/coin-prep/status"],
        "coinPrepStatus": "checking",
        "modalOpen": True,
        "progressDisplay": "block",
    }
    expect(page.locator("#cpProgressTitle")).to_have_text("Coin Prep Paused Safely")
    expect(page.locator("#cpProgressFeeState")).to_contain_text(
        "submitted transaction is awaiting confirmation"
    )
    expect(page.locator("#cpProgressFeeHeld")).to_have_text("0.000012 XCH")
    expect(page.locator("#cpProgressFeeSpent")).to_have_text("0.000004 XCH")
    expect(page.locator("#cpProgressFeeRemaining")).to_have_text("0.000004000001 XCH")
    expect(page.locator("#cpProgressFeeProtected")).to_have_text("0.000004 XCH")
    expect(page.locator("#coinPrepCancelBtn")).to_be_hidden()


def test_worker_error_with_nothing_pending_shows_the_reason_not_paused(page):
    """Live 2026-11-26: prep stopped with FEE_PREP_PRINCIPAL_UNFUNDED before
    any transaction, but the view said "Paused Safely ... ready to resume" at
    a frozen 5% and never showed why."""
    _open_gui(page)
    status = _paused_recovery_status()
    status["error"] = "FEE_PREP_PRINCIPAL_UNFUNDED"
    status["message"] = "Error: FEE_PREP_PRINCIPAL_UNFUNDED"
    status["progress"] = 0.05
    status["fee_approval"].update(
        {
            "state": "approved",
            "held_fee_mojos": "0",
            "spent_fee_mojos": "0",
            "unresolved_operation_count": 0,
            "pending_operation": None,
        }
    )
    result = page.evaluate(
        """async status => {
            window.apiFetch = async path => {
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            settingsReviewed = true;
            coinPrepStatus = 'none';
            bot_state.running = false;
            await restoreCoinPrepReadiness();
            await pollCoinPrepProgress();
            if (coinPrepPollInterval) clearInterval(coinPrepPollInterval);
            coinPrepPollInterval = null;
            return true;
        }""",
        status,
    )
    assert result is True
    expect(page.locator("#cpProgressTitle")).to_have_text("Coin Prep Stopped")
    expect(page.locator("#cpProgressMessage")).to_contain_text(
        "FEE_PREP_PRINCIPAL_UNFUNDED"
    )
    expect(page.locator("#cpProgressPct")).to_have_text("Stopped")


def test_running_session_keeps_fee_recovery_modal_hidden_until_bot_stops(page):
    _open_gui(page)
    status = _paused_recovery_status()
    status["phase"] = "idle"
    status["fee_approval"]["state"] = "approved"
    status["fee_approval"]["held_fee_mojos"] = "0"
    status["fee_approval"]["unresolved_operation_count"] = 0
    status["fee_approval"]["pending_operation"] = None

    result = page.evaluate(
        """async status => {
            window.apiFetch = async path => {
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            settingsReviewed = true;
            coinPrepStatus = 'none';
            bot_state.running = true;
            const restored = await restoreCoinPrepReadiness();
            const modal = document.getElementById('coinPrepConfirmOverlay');
            const whileRunning = modal.classList.contains('active');
            bot_state.running = false;
            await pollCoinPrepProgress();
            const afterStop = modal.classList.contains('active');
            if (coinPrepPollInterval) clearInterval(coinPrepPollInterval);
            coinPrepPollInterval = null;
            return {restored, whileRunning, afterStop, coinPrepStatus};
        }""",
        status,
    )

    assert result == {
        "restored": True,
        "whileRunning": False,
        "afterStop": True,
        "coinPrepStatus": "checking",
    }
    expect(page.locator("#cpProgressTitle")).to_have_text("Coin Prep Paused Safely")


def test_stopped_campaign_with_live_offers_keeps_cancel_all_accessible(page):
    _open_gui(page)
    status = _paused_recovery_status()
    campaign_id = "e" * 64
    status["phase"] = "idle"
    status["fee_approval"].update(
        {
            "campaign_id": campaign_id,
            "state": "approved",
            "held_fee_mojos": "0",
            "unresolved_operation_count": 0,
            "pending_operation": None,
            "cancellation_reserve_mojos": "4000000",
            "stale": False,
        }
    )

    result = page.evaluate(
        """async ({status, campaignId}) => {
            window.apiFetch = async path => {
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            settingsReviewed = true;
            coinPrepStatus = 'none';
            _bootstrapActiveCampaign = {
                campaign_id: campaignId, revision: 1, status: 'active', stage: 'bootstrap',
            };
            bot_state.running = true;
            bot_state.offers = {buy: [], sell: [{offer_id: 'offer-1'}]};
            const restored = await restoreCoinPrepReadiness();
            bot_state.running = false;
            await pollCoinPrepProgress();
            if (coinPrepPollInterval) clearInterval(coinPrepPollInterval);
            coinPrepPollInterval = null;
            const overlay = document.getElementById('coinPrepConfirmOverlay');
            return {
                restored,
                modalOpen: overlay.classList.contains('active'),
                recoveryBlocking: _coinPrepFeeRecoveryBlocking,
                liveOffers: bot_state.offers.buy.length + bot_state.offers.sell.length,
            };
        }""",
        {"status": status, "campaignId": campaign_id},
    )

    assert result == {
        "restored": True,
        "modalOpen": False,
        "recoveryBlocking": True,
        "liveOffers": 1,
    }


@pytest.mark.parametrize(
    ("held_fee", "unresolved", "approval_campaign", "reserve", "offer_count"),
    [
        ("1", 0, "match", "4000000", 1),
        ("0", 1, "match", "4000000", 1),
        ("0", 0, "other", "4000000", 1),
        ("0", 0, "match", "0", 1),
        ("0", 0, "match", "4000000", 0),
    ],
)
def test_stopped_campaign_cancellation_overlay_remains_fail_closed(
    page, held_fee, unresolved, approval_campaign, reserve, offer_count
):
    _open_gui(page)
    status = _paused_recovery_status()
    campaign_id = "e" * 64
    status["phase"] = "idle"
    status["fee_approval"].update(
        {
            "campaign_id": campaign_id if approval_campaign == "match" else "f" * 64,
            "state": "approved",
            "held_fee_mojos": held_fee,
            "unresolved_operation_count": unresolved,
            "pending_operation": {"effect_state": "held_before_submission"}
            if unresolved
            else None,
            "cancellation_reserve_mojos": reserve,
            "stale": False,
        }
    )

    modal_open = page.evaluate(
        """async ({status, campaignId, offerCount}) => {
            window.apiFetch = async path => {
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            _bootstrapActiveCampaign = {
                campaign_id: campaignId, revision: 1, status: 'active', stage: 'bootstrap',
            };
            bot_state.running = false;
            bot_state.offers = {
                buy: [], sell: Array.from({length: offerCount}, (_, index) => ({offer_id: `${index}`})),
            };
            document.getElementById('coinPrepConfirmOverlay').classList.remove('active');
            await pollCoinPrepProgress();
            return document.getElementById('coinPrepConfirmOverlay').classList.contains('active');
        }""",
        {"status": status, "campaignId": campaign_id, "offerCount": offer_count},
    )

    assert modal_open is True


def test_restart_does_not_recover_fee_approval_from_another_bootstrap_campaign(page):
    _open_gui(page)
    status = {
        "success": True,
        "running": False,
        "complete": False,
        "phase": "idle",
        "bootstrap_campaign_id": "current-campaign",
        "bootstrap_campaign_revision": 0,
        "overlapping_coin_prep_blocked": True,
        "fee_resume_required": True,
        "fee_approval_id": "d" * 64,
        "fee_approval": {
            "approval_id": "d" * 64,
            "campaign_id": "expired-prior-campaign",
            "state": "approved",
            "request_options": {
                "bootstrap_campaign_id": "expired-prior-campaign",
                "coin_multiplier": "1",
            },
        },
    }
    result = page.evaluate(
        """async status => {
            apiFetch = async path => {
                if (!String(path).endsWith('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            _bootstrapActiveCampaign = {campaign_id: 'current-campaign', revision: 0};
            coinPrepStatus = 'none';
            const restored = await restoreCoinPrepReadiness();
            return {
                restored,
                coinPrepStatus,
                modalOpen: document.getElementById('coinPrepConfirmOverlay')
                    .classList.contains('active'),
            };
        }""",
        status,
    )

    assert result == {"restored": False, "coinPrepStatus": "none", "modalOpen": False}


def _paused_recovery_status():
    return {
        "success": True,
        "running": False,
        "complete": False,
        "phase": "error",
        "progress": 1,
        "message": "Worker stopped after submission",
        "overlapping_coin_prep_blocked": True,
        "fee_resume_required": True,
        "fee_approval": {
            "approval_id": "d" * 64,
            "state": "submitted_awaiting_confirmation",
            "scope_sha256": "c" * 64,
            "plan_sha256": "b" * 64,
            "total_fee_mojos": "20000000",
            "cancellation_reserve_mojos": "4000000",
            "held_fee_mojos": "12000000",
            "spent_fee_mojos": "4000000",
            "remaining_fee_mojos": "4000000",
            "remaining_preparation_fee_mojos": "0",
            "unresolved_operation_count": 1,
            "stale": False,
            "dispatch_authorized": False,
            "request_options": {"coin_multiplier": "2", "target_seconds": 300},
        },
    }


def test_stopped_worker_keeps_observing_recovery_without_marking_progress_complete(
    page,
):
    _open_gui(page)
    page.evaluate(
        """async status => {
        window.__recoveryCalls = [];
        window.apiFetch = async path => {
            window.__recoveryCalls.push(String(path));
            if (!String(path).endsWith('/coin-prep/status')) throw new Error('Unexpected mutation');
            return new Response(JSON.stringify(status), {status: 200});
        };
        coinPrepStatus = 'none';
        await restoreCoinPrepReadiness();
    }""",
        _paused_recovery_status(),
    )
    page.wait_for_function("window.__recoveryCalls.length >= 2", timeout=4500)
    expect(page.locator("#coinPrepProgressView")).to_be_visible()
    expect(page.locator("#coinPrepCompleteView")).to_be_hidden()
    expect(page.locator("#coinPrepErrorView")).to_be_hidden()
    expect(page.locator("#cpProgressDoneFallback")).to_be_hidden()
    expect(page.locator("#cpReviewFeeBudgetBtn")).to_be_disabled()
    assert page.evaluate("coinPrepStatus") == "checking"


def _completed_campaign_prep_with_protected_cancellation_status():
    return {
        "success": True,
        "running": False,
        "complete": True,
        "phase": "complete",
        "progress": 1,
        "message": "Coin preparation successful!",
        "xch_coins": 36,
        "xch_target": 36,
        "cat_coins": 30,
        "cat_target": 30,
        "overlapping_coin_prep_blocked": True,
        "fee_resume_required": True,
        "fee_approval": {
            "approval_id": "d" * 64,
            "state": "paused_budget",
            "total_fee_mojos": "19674859",
            "cancellation_reserve_mojos": "11111490",
            "held_fee_mojos": "0",
            "spent_fee_mojos": "8563369",
            "remaining_fee_mojos": "11111490",
            "remaining_preparation_fee_mojos": "0",
            "unresolved_operation_count": 0,
            "stale": False,
            "dispatch_authorized": False,
        },
        "last_prep_settings": {"cat_asset_id": "a" * 64},
    }


def test_completed_campaign_prep_is_not_reopened_as_budget_recovery(page):
    _open_gui(page)
    status = _completed_campaign_prep_with_protected_cancellation_status()
    result = page.evaluate(
        """async status => {
            window.apiFetch = async path => {
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            settingsReviewed = true;
            currentCAT = {asset_id: 'a'.repeat(64)};
            coinPrepStatus = 'none';
            const restored = await restoreCoinPrepReadiness();
            return {
                restored,
                coinPrepStatus,
                modalOpen: document.getElementById('coinPrepConfirmOverlay')
                    .classList.contains('active'),
            };
        }""",
        status,
    )

    assert result == {
        "restored": True,
        "coinPrepStatus": "done",
        "modalOpen": False,
    }


def test_reload_reverifies_completed_bootstrap_prep_before_enabling_start(page):
    """Historical completion must not make a changed live plan look ready."""
    _open_gui(page)
    campaign_id = "e" * 64
    asset_id = "a" * 64
    status = {
        **_completed_campaign_prep_with_protected_cancellation_status(),
        "coin_prep_mode": "bootstrap_exact",
        "bootstrap_campaign_id": campaign_id,
        "bootstrap_campaign_revision": 0,
    }
    result = page.evaluate(
        """async ({status, campaignId, assetId}) => {
            const selector = document.getElementById('catSelector');
            selector.replaceChildren(new Option('MZ', assetId));
            currentCAT = {asset_id: assetId, wallet_id: 2, name: 'MZ', decimals: 3};
            _pairSelectedByUser = true;
            settingsReviewed = true;
            localStorage.setItem('settingsReviewed', 'true');
            localStorage.setItem('settingsReviewedAssetId', assetId);
            _bootstrapActiveCampaign = {
                campaign_id: campaignId, revision: 0, asset_id: assetId,
            };
            bot_state = {
                running: false,
                current_cat: currentCAT,
                offers: {buy: [], sell: []},
                balances: {xch: {total: 1, spendable: 1}, cat: {total: 1, spendable: 1}},
                pricing: {mid: 0.000075},
                chia_health: {wallet_reachable: true, wallet_synced: true},
                runtime_safety: {
                    allowed: true, reason_code: '',
                    lease: {active: true, owned_by_this_run: true},
                    recovery: {freshness: {
                        valid: true, age_seconds: 0, max_age_seconds: 30,
                        observed_at_utc: new Date().toISOString(),
                        provenance: 'live_gate_and_durable_snapshot',
                    }},
                },
            };
            window.__reloadReadinessCalls = [];
            apiFetch = async path => {
                const value = String(path);
                window.__reloadReadinessCalls.push(value);
                if (value.endsWith('/coin-prep/status')) {
                    return new Response(JSON.stringify(status), {status: 200});
                }
                if (value.endsWith('/config')) {
                    return new Response(JSON.stringify({XCH_RESERVE: '0.1', CAT_RESERVE: '100'}), {status: 200});
                }
                if (value.includes('/coin-prep/verify?')) {
                    return new Response(JSON.stringify({
                        success: true,
                        all_sufficient: false,
                        balance_sufficient: true,
                        reason: 'must_resize',
                        message: 'Current campaign outputs require re-preparation.',
                        bootstrap_campaign_id: campaignId,
                        bootstrap_campaign_revision: 0,
                        tiers: {},
                    }), {status: 200});
                }
                if (value.endsWith('/coin-prep/fee-preview')) {
                    return new Response(JSON.stringify({
                        success: false, available: false,
                        reason: 'FEE_ESTIMATE_UNAVAILABLE', dispatch_authorized: false,
                    }), {status: 503});
                }
                throw new Error(`Unexpected request: ${value}`);
            };
            coinPrepStatus = 'none';
            const restored = await restoreCoinPrepReadiness();
            updateStartupChecklist(bot_state);
            return {
                restored,
                coinPrepStatus,
                canStart: canAttemptBotStart(),
                calls: window.__reloadReadinessCalls,
                modalOpen: document.getElementById('coinPrepConfirmOverlay')
                    .classList.contains('active'),
                prepText: document.getElementById('startupStepCoinPrep').textContent,
            };
        }""",
        {"status": status, "campaignId": campaign_id, "assetId": asset_id},
    )

    assert result["restored"] is False
    assert result["coinPrepStatus"] == "checking"
    assert result["canStart"] is False
    assert result["modalOpen"] is True
    assert "Prepared coin sizes look ready" not in result["prepText"]
    assert any("/coin-prep/verify?" in call for call in result["calls"])


def test_live_completion_wins_over_campaign_cancellation_reserve_recovery(page):
    _open_gui(page)
    status = _completed_campaign_prep_with_protected_cancellation_status()
    page.evaluate(
        """async status => {
            window.apiFetch = async path => {
                if (!String(path).includes('/coin-prep/status')) {
                    throw new Error(`Unexpected request: ${path}`);
                }
                return new Response(JSON.stringify(status), {status: 200});
            };
            coinPrepStatus = 'checking';
            document.getElementById('coinPrepConfirmOverlay').classList.add('active');
            showCoinPrepView('progress');
            await pollCoinPrepProgress();
        }""",
        status,
    )

    expect(page.locator("#coinPrepCompleteView")).to_be_visible()
    expect(page.locator("#coinPrepProgressView")).to_be_hidden()
    assert page.evaluate("coinPrepStatus") == "done"


@pytest.mark.parametrize("reappears", [False, True])
@pytest.mark.parametrize("changed_plan", [False, True])
def test_recovery_resolution_requires_deliberate_fresh_budget_review(
    page, reappears, changed_plan
):
    _open_gui(page)
    # Isolate the already-connected recovery screen from the unrelated
    # first-launch disclaimer. Keep real button hit-testing/handler dispatch.
    page.evaluate("document.getElementById('startupOverlay').style.display = 'none'")
    refreshed = _preview()
    if changed_plan:
        refreshed["plan_sha256"] = "e" * 64
    page.evaluate(
        """async ({status, preview}) => {
        window.__recoveryStatus = status;
        window.__recoveryCalls = [];
        window.apiFetch = async (path, options = {}) => {
            const body = options.body ? JSON.parse(options.body) : null;
            window.__recoveryCalls.push({path: String(path), body, method: options.method || 'GET'});
            if (String(path).endsWith('/coin-prep/status')) {
                return new Response(JSON.stringify(window.__recoveryStatus), {status: 200});
            }
            if (String(path).endsWith('/fee-preview')) {
                return new Response(JSON.stringify(preview), {status: 200});
            }
            throw new Error(`No approval, reset or launch expected: ${path}`);
        };
        coinPrepStatus = 'none';
        await restoreCoinPrepReadiness();
        window.__recoveryStatus = {...status, fee_approval: {...status.fee_approval,
            unresolved_operation_count: 0, held_fee_mojos: '0', spent_fee_mojos: '16000000',
            state: 'paused_budget'}};
        await pollCoinPrepProgress();
    }""",
        {"status": _paused_recovery_status(), "preview": refreshed},
    )
    expect(page.locator("#cpReviewFeeBudgetBtn")).to_be_visible()
    expect(page.locator("#cpReviewFeeBudgetBtn")).to_be_enabled()
    assert all(
        call["method"] == "GET" for call in page.evaluate("window.__recoveryCalls")
    )
    if reappears:
        page.evaluate(
            "status => { window.__recoveryStatus = status; }", _paused_recovery_status()
        )
    page.locator("#cpReviewFeeBudgetBtn").click()
    if reappears:
        expect(page.locator("#cpReviewFeeBudgetBtn")).to_be_disabled()
        expect(page.locator("#coinPrepProgressView")).to_be_visible()
    elif changed_plan:
        expect(page.locator("#cpFeeStatus")).to_contain_text("FEE_APPROVAL_STALE")
        expect(page.locator("#cpConfirmBtn")).to_be_disabled()
    else:
        expect(page.locator("#cpFeeWalletPair")).to_contain_text("736588221")
        expect(page.locator("#coinPrepConfirmView")).to_be_visible()
    calls = page.evaluate("window.__recoveryCalls")
    previews = [call for call in calls if call["path"].endswith("/fee-preview")]
    assert len(previews) == (0 if reappears else 1)
    if previews:
        assert previews[0]["body"] == {"coin_multiplier": "2", "target_seconds": 300}
    assert all(
        call["method"] == "GET" or call["path"].endswith("/fee-preview")
        for call in calls
    ), calls


def test_saving_with_live_offers_does_not_open_coin_prep(page):
    # Live 2026-11-28 07:09: bot_state.offers holds buy/sell lists, not
    # counts, so a running-bot save saw 0 offers and opened Coin Prep with a
    # false "Re-preparation Required" (the 100 prepared coins were locked).
    _open_gui(page)
    result = page.evaluate(
        """async () => {
            bot_state = {
                running: true,
                offers: {buy: Array(50).fill({}), sell: Array(50).fill({}), history: []},
            };
            const calls = {loading: 0, check: 0};
            window.showCoinPrepConfirmLoading = () => { calls.loading += 1; };
            window.checkIfCoinPrepNeeded = () => { calls.check += 1; };
            window.showStyledConfirm = async () => true;
            window.apiFetch = async (path) => {
                const p = String(path);
                if (p.endsWith('/settings/validate')) {
                    return new Response(JSON.stringify({valid: true, errors: [], warnings: []}), {status: 200});
                }
                if (p.endsWith('/config')) {
                    return new Response(JSON.stringify({success: true}), {status: 200});
                }
                return new Response(JSON.stringify({}), {status: 200});
            };
            try { await saveConfig(); } catch (e) { calls.error = String(e); }
            return calls;
        }"""
    )
    assert result["loading"] == 0
    assert result["check"] == 0


_STOPPED_SAVE_SCRIPT = """async resume => {
    bot_state = {running: false, offers: {}};
    const calls = {check: 0, resume: 0};
    window.showCoinPrepConfirmLoading = () => {};
    window.dismissCoinPrepConfirmLoading = () => {};
    window.checkIfCoinPrepNeeded = () => { calls.check += 1; };
    window.showStyledConfirm = async () => true;
    window.apiFetch = async (path) => {
        const p = String(path);
        if (p.endsWith('/settings/validate')) {
            return new Response(JSON.stringify({valid: true, errors: [], warnings: []}), {status: 200});
        }
        if (p.endsWith('/check-resume')) {
            calls.resume += 1;
            return new Response(JSON.stringify(resume), {status: 200});
        }
        if (p.endsWith('/config')) {
            return new Response(JSON.stringify({success: true}), {status: 200});
        }
        return new Response(JSON.stringify({}), {status: 200});
    };
    try { await saveConfig(); } catch (e) { calls.error = String(e); }
    calls.status = coinPrepStatus;
    return calls;
}"""


def test_stopped_save_with_open_wallet_offers_does_not_open_coin_prep(page):
    # Live 2026-12-10: a stopped bot's state carries no offer lists, so a
    # settings save with 261 open offers opened a full re-split whose fee
    # estimate failed with FEE_PREP_PRINCIPAL_UNFUNDED (coins were locked).
    _open_gui(page)
    result = page.evaluate(
        _STOPPED_SAVE_SCRIPT,
        {"can_resume": True, "buy_count": 141, "sell_count": 120},
    )
    assert "error" not in result
    assert result["resume"] == 1
    assert result["check"] == 0
    assert result["status"] == "skipped-safe"
    assert page.evaluate("hasResumedLiveBook()") is True


def test_stopped_save_without_open_offers_still_checks_coin_prep(page):
    _open_gui(page)
    result = page.evaluate(
        _STOPPED_SAVE_SCRIPT,
        {"can_resume": False, "buy_count": 0, "sell_count": 0, "reason": "no offers"},
    )
    assert "error" not in result
    assert result["check"] == 1


def test_skip_with_stopped_bot_and_open_wallet_offers_is_safe(page):
    _open_gui(page)
    result = page.evaluate(
        """async () => {
            bot_state = {running: false, offers: {}};
            window.apiFetch = async path => {
                if (!String(path).endsWith('/check-resume')) throw new Error(`Unexpected request: ${path}`);
                return new Response(JSON.stringify({can_resume: true, buy_count: 141, sell_count: 120}), {status: 200});
            };
            await handleSkipCoinPrep();
            return {
                status: coinPrepStatus,
                warning: document.getElementById('skipCoinPrepModal').classList.contains('active'),
            };
        }"""
    )
    assert result == {"status": "skipped-safe", "warning": False}


def test_unfunded_principal_explains_locked_coins(page):
    _open_gui(page)
    page.evaluate(
        """() => {
            document.getElementById('cpConfirmBtn').textContent = 'Estimating network fees…';
            showCoinPrepFeeUnavailable('FEE_PREP_PRINCIPAL_UNFUNDED', [], '');
        }"""
    )
    status = page.locator("#cpFeeStatus")
    expect(status).to_contain_text("FEE_PREP_PRINCIPAL_UNFUNDED")
    expect(status).to_contain_text("locked in open offers")
    expect(status).not_to_contain_text("fee provider are ready")
    expect(page.locator("#cpConfirmBtn")).to_be_disabled()
    expect(page.locator("#cpConfirmBtn")).not_to_contain_text("Estimating")
