from __future__ import annotations

from unittest.mock import Mock
from pathlib import Path
from types import SimpleNamespace
from decimal import Decimal
from datetime import datetime, timedelta, timezone

import pytest

import api_server
from blueprints import bot as bot_routes
from blueprints import market


ASSET_ID = "b8" * 32


def test_market_confidence_endpoint_exposes_one_coherent_durable_snapshot(monkeypatch):
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    snapshot = {
        "snapshot_id": "a" * 64,
        "asset_id": ASSET_ID,
        "state": "AMBER",
        "derived_at": "2026-09-10T12:00:00.000000Z",
        "trusted_midpoint": "0.0001",
        "trusted_bid": "0.00009",
        "trusted_ask": "0.00011",
        "degraded_since": None,
        "withdrawal_stage": "NONE",
        "recovery_refreshes": 0,
        "reason_codes": ["single_provider_dependency"],
        "source_health": {"dexie": "valid", "splash": "unavailable"},
        "evidence_digests": ["d" * 64],
        "material": True,
    }
    degraded = {
        "degraded_since": None,
        "recovery_started_at": None,
        "recovery_refreshes": 0,
        "last_confidence_state": "AMBER",
        "withdrawal_stage": "NONE",
        "updated_at": "2026-09-10T12:00:00.000000Z",
    }
    migration = {
        "migration_version": 1,
        "can_start": True,
        "reason_code": "POST_TIBET_MIGRATION_READY",
        "tibet_live_features": "retired",
    }
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        Mock(return_value=snapshot),
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", Mock(return_value=degraded)
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", Mock(return_value=migration)
    )
    monkeypatch.setattr(
        market.database,
        "get_market_provider_observations",
        Mock(
            return_value=[
                {
                    "provider_id": provider,
                    "capability": "order_book",
                    "quality": "valid",
                    "observed_at": "2999-01-01T00:00:00.000000Z",
                    "fresh_until": "2999-01-01T00:01:00.000000Z",
                    "payload_sha256": "d" * 64,
                    "reason_codes": [],
                }
                for provider in ("dexie", "splash")
            ]
        ),
    )
    monkeypatch.setattr(
        api_server,
        "bot",
        SimpleNamespace(
            _market_confidence_result=SimpleNamespace(
                data_valid=True,
                provider_redundancy=2,
                follow_capacity_fraction=Decimal("1"),
                market_stage="FOLLOW",
                independent_bid_depth_mojos=2_000_000_000_000,
                independent_ask_depth_mojos=3_000_000_000_000,
                required_depth_mojos=1_000_000_000_000,
                bid_depth_ratio=Decimal("2"),
                ask_depth_ratio=Decimal("3"),
                manipulation_score=12,
                pending_movement_refreshes=1,
                excluded_own_offer_count=2,
                deduplicated_offer_count=3,
                derived_thresholds={"manipulation_red": 80},
            )
        ),
    )
    monkeypatch.setattr(
        market,
        "_utc_now",
        lambda: datetime(2026, 9, 10, 12, 0, 10, tzinfo=timezone.utc),
        raising=False,
    )

    with api_server.app.test_request_context("/api/market/confidence"):
        response = market.api_market_confidence()

    payload = response.get_json()
    assert payload["market_model"] == "offer_book"
    assert payload["confidence"] == {
        **snapshot,
        "data_valid": True,
        "provider_redundancy": 2,
        "follow_capacity_fraction": "1",
        "refreshing": False,
        "market_stage": "FOLLOW",
    }
    assert payload["degraded"] == degraded
    assert payload["migration"] == migration
    assert payload["providers"]["tibetswap"] == {
        "status": "retired",
        "capabilities": [],
    }
    assert payload["fill_authority"] == {
        "primary": "sage",
        "external_corroboration": {
            "status": "unavailable",
            "can_confirm": False,
            "required_providers": ["coinset", "spacescan"],
            "reason_codes": [
                "coinset_exact_flow_unavailable",
                "spacescan_exact_flow_unavailable",
            ],
        },
    }
    assert payload["can_increase_exposure"] is True
    assert payload["can_create"] is True
    assert payload["can_requote"] is True
    assert payload["metrics"]["data_valid"] is True
    assert payload["metrics"]["provider_redundancy"] == 2
    assert payload["metrics"]["follow_capacity_fraction"] == "1"
    assert payload["metrics"]["market_stage"] == "FOLLOW"
    assert payload["metrics"]["independent_bid_depth_xch"] == "2"
    assert payload["metrics"]["independent_ask_depth_xch"] == "3"
    assert payload["metrics"]["required_depth_xch"] == "1"
    assert payload["metrics"]["manipulation_score"] == 12


def test_market_confidence_exposes_exact_evidence_and_withdrawal_countdown(
    monkeypatch,
):
    now = datetime(2026, 9, 11, 12, 0, tzinfo=timezone.utc)
    derived_at = (now - timedelta(seconds=5)).isoformat()
    degraded_since = (now - timedelta(minutes=2)).isoformat()
    digests = ["a" * 64, "b" * 64]
    snapshot = {
        "asset_id": ASSET_ID,
        "state": "RED",
        "derived_at": derived_at,
        "trusted_midpoint": "0.1",
        "trusted_bid": "0.09",
        "trusted_ask": "0.11",
        "degraded_since": degraded_since,
        "withdrawal_stage": "INNER",
        "recovery_refreshes": 0,
        "reason_codes": ["provider_conflict"],
        "source_health": {"dexie": "valid", "splash": "invalid"},
        "evidence_digests": digests,
        "material": True,
    }
    degraded = {
        "asset_id": ASSET_ID,
        "degraded_since": degraded_since,
        "recovery_started_at": None,
        "recovery_refreshes": 0,
        "last_confidence_state": "RED",
        "withdrawal_stage": "INNER",
        "updated_at": now.isoformat(),
    }
    observations = [
        {
            "provider_id": provider,
            "capability": "order_book",
            "quality": quality,
            "observed_at": derived_at,
            "fresh_until": (now + timedelta(seconds=10)).isoformat(),
            "payload_sha256": digest,
            "reason_codes": reasons,
        }
        for provider, quality, digest, reasons in (
            ("dexie", "valid", digests[0], []),
            ("splash", "invalid", digests[1], ["crossed_book"]),
        )
    ]
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    monkeypatch.setattr(market, "_utc_now", lambda: now)
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        Mock(return_value=snapshot),
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", Mock(return_value=degraded)
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database,
        "get_market_provider_observations",
        Mock(return_value=observations),
    )

    with api_server.app.test_request_context("/api/market/confidence"):
        payload = market.api_market_confidence().get_json()

    assert payload["evidence"] == {
        "derived_at": derived_at,
        "reason_codes": ["provider_conflict"],
        "source_ids": ["dexie", "splash"],
        "snapshot_digests": digests,
    }
    assert payload["providers"]["dexie"]["observed_at"] == derived_at
    assert payload["providers"]["splash"]["reason_codes"] == ["crossed_book"]
    assert payload["degraded"]["timeline"] == {
        "policy": "0/3/10-minute",
        "current_stage": "INNER",
        "elapsed_seconds": 120,
        "next_stage": "MIDDLE",
        "seconds_until_next_stage": 60,
        "recovery_refreshes": 0,
        "recovery_refreshes_required": 3,
        "recovery_minimum_seconds": 60,
    }
    assert payload["fill_authority"]["external_corroboration"]["can_confirm"] is False


def test_market_confidence_without_asset_still_exposes_fill_authority_capability(
    monkeypatch,
):
    monkeypatch.setitem(api_server._active_cat, "asset_id", "")

    with api_server.app.test_request_context("/api/market/confidence"):
        payload = market.api_market_confidence().get_json()

    external = payload["fill_authority"]["external_corroboration"]
    assert external["status"] == "unavailable"
    assert external["can_confirm"] is False
    assert external["required_providers"] == ["coinset", "spacescan"]


def test_api_diagnostics_never_reads_retired_amm_monitor(monkeypatch):
    monitor = Mock()
    monitor.get_stats.side_effect = AssertionError("retired AMM monitor read")
    dexie_manager = SimpleNamespace(
        get_stats=lambda: {},
        _rate_limited_until=0,
    )
    monkeypatch.setattr(
        api_server,
        "bot",
        SimpleNamespace(
            amm_monitor=monitor,
            dexie_manager=dexie_manager,
            price_engine=SimpleNamespace(_dexie_price_fetches=7),
            _bot_state={"orderbook_refreshes": 9},
        ),
    )

    with api_server.app.test_request_context("/api/diagnostics/api-stats"):
        payload = bot_routes.api_diagnostics_api_stats().get_json()

    monitor.get_stats.assert_not_called()
    assert payload["tibetswap"] == {
        "available": False,
        "status": "retired",
        "capabilities": [],
    }
    assert payload["dexie"]["price_fetches"] == 7
    assert payload["dexie"]["orderbook_refreshes"] == 9


def test_market_confidence_endpoint_ages_expired_provider_evidence(monkeypatch):
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        Mock(
            return_value={
                "asset_id": ASSET_ID,
                "state": "GREEN",
                "derived_at": "2026-09-10T12:00:00.000000Z",
                "reason_codes": [],
                "source_health": {"dexie": "valid", "splash": "valid"},
                "evidence_digests": ["d" * 64],
            }
        ),
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database,
        "get_market_provider_observations",
        Mock(
            return_value=[
                {
                    "provider_id": provider,
                    "capability": "order_book",
                    "quality": "valid",
                    "observed_at": "2026-09-10T12:00:00.000000Z",
                    "fresh_until": "2026-09-10T12:00:20.000000Z",
                    "payload_sha256": "d" * 64,
                    "reason_codes": [],
                }
                for provider in ("dexie", "splash")
            ]
        ),
    )
    monkeypatch.setattr(
        market,
        "_utc_now",
        lambda: datetime(2026, 9, 10, 12, 1, tzinfo=timezone.utc),
        raising=False,
    )

    with api_server.app.test_request_context("/api/market/confidence"):
        response = market.api_market_confidence()

    payload = response.get_json()
    assert payload["confidence"]["state"] == "RED"
    assert "market_evidence_expired" in payload["confidence"]["reason_codes"]
    assert payload["providers"]["dexie"]["status"] == "unavailable"
    assert payload["providers"]["splash"]["status"] == "unavailable"
    assert payload["can_create"] is False
    assert payload["can_requote"] is False


def test_market_confidence_stays_live_for_provider_declared_freshness(monkeypatch):
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        Mock(
            return_value={
                "asset_id": ASSET_ID,
                "state": "GREEN",
                "derived_at": "2026-09-10T12:00:00.000000Z",
                "reason_codes": [],
                "source_health": {"dexie": "valid", "splash": "valid"},
                "evidence_digests": ["d" * 64],
            }
        ),
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database,
        "get_market_provider_observations",
        Mock(
            return_value=[
                {
                    "provider_id": provider,
                    "capability": "order_book",
                    "quality": "valid",
                    "observed_at": "2026-09-10T12:00:00.000000Z",
                    "fresh_until": "2026-09-10T12:00:30.000000Z",
                    "payload_sha256": "d" * 64,
                    "reason_codes": [],
                }
                for provider in ("dexie", "splash")
            ]
        ),
    )
    monkeypatch.setattr(
        market,
        "_utc_now",
        lambda: datetime(2026, 9, 10, 12, 0, 25, tzinfo=timezone.utc),
        raising=False,
    )

    with api_server.app.test_request_context("/api/market/confidence"):
        response = market.api_market_confidence()

    payload = response.get_json()
    assert payload["confidence"]["state"] == "GREEN"
    assert payload["confidence"]["data_valid"] is True
    assert "confidence_snapshot_expired" not in payload["confidence"]["reason_codes"]
    assert payload["can_create"] is True


def test_market_confidence_rejects_newer_observation_not_bound_to_snapshot(
    monkeypatch,
):
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        Mock(
            return_value={
                "asset_id": ASSET_ID,
                "state": "GREEN",
                "derived_at": "2026-09-10T12:00:00.000000Z",
                "reason_codes": [],
                "source_health": {"dexie": "valid"},
                "evidence_digests": ["d" * 64],
            }
        ),
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database,
        "get_market_provider_observations",
        Mock(
            return_value=[
                {
                    "provider_id": "dexie",
                    "capability": "order_book",
                    "quality": "valid",
                    "observed_at": "2026-09-10T12:00:05.000000Z",
                    "fresh_until": "2026-09-10T12:00:25.000000Z",
                    "payload_sha256": "e" * 64,
                    "reason_codes": [],
                }
            ]
        ),
    )
    monkeypatch.setattr(
        market,
        "_utc_now",
        lambda: datetime(2026, 9, 10, 12, 0, 10, tzinfo=timezone.utc),
    )

    with api_server.app.test_request_context("/api/market/confidence"):
        payload = market.api_market_confidence().get_json()

    assert payload["confidence"]["state"] == "RED"
    assert "market_evidence_expired" in payload["confidence"]["reason_codes"]
    assert payload["providers"]["dexie"]["status"] == "unavailable"
    assert payload["can_create"] is False


def _confidence_after(
    monkeypatch, seconds, *, state="GREEN", running=True, quality="valid", bound=True
):
    """The endpoint's answer some seconds after the last market check."""
    checked = datetime(2026, 12, 30, 14, 46, 25, tzinfo=timezone.utc)
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    monkeypatch.setattr(api_server.cfg, "THIN_MARKET_MODE", True, raising=False)
    monkeypatch.setattr(
        api_server, "bot", SimpleNamespace(is_running=lambda: running), raising=False
    )
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        lambda _asset_id: {
            "asset_id": ASSET_ID,
            "state": state,
            "derived_at": checked.isoformat(),
            "reason_codes": [],
            "source_health": {"dexie": "valid"},
            "evidence_digests": ["d" * 64],
        },
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", lambda _asset_id: None
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", lambda _asset_id: None
    )
    monkeypatch.setattr(
        market.database,
        "get_market_provider_observations",
        lambda _asset_id, limit: [
            {
                "provider_id": "dexie",
                "capability": "order_book",
                "quality": quality,
                "observed_at": checked.isoformat(),
                "fresh_until": (checked + timedelta(seconds=30)).isoformat(),
                "payload_sha256": ("d" if bound else "e") * 64,
                "reason_codes": [],
            }
        ],
    )
    monkeypatch.setattr(
        market, "_utc_now", lambda: checked + timedelta(seconds=seconds)
    )
    with api_server.app.test_request_context("/api/market/confidence"):
        return market.api_market_confidence().get_json()


@pytest.mark.parametrize("state", ["GREEN", "AMBER"])
def test_confidence_keeps_its_colour_while_a_busy_bot_is_due_a_check(
    monkeypatch, state
):
    """Live 2026-12-30: a 97 second cycle turned a healthy market red."""
    payload = _confidence_after(monkeypatch, 97, state=state)

    assert payload["confidence"]["state"] == state
    assert payload["confidence"]["refreshing"] is True
    assert "market_evidence_expired" not in payload["confidence"]["reason_codes"]
    # The colour is held for display only; the lapsed check permits nothing.
    assert payload["can_create"] is False
    assert payload["can_requote"] is False
    assert payload["can_increase_exposure"] is False


def test_confidence_is_not_marked_refreshing_while_the_check_is_current(monkeypatch):
    payload = _confidence_after(monkeypatch, 10)

    assert payload["confidence"]["state"] == "GREEN"
    assert payload["confidence"]["refreshing"] is False
    assert payload["can_create"] is True


@pytest.mark.parametrize(
    "seconds, kwargs",
    [
        (181, {}),
        (97, {"running": False}),
        (97, {"state": "RED"}),
        (97, {"quality": "degraded"}),
        (97, {"bound": False}),
    ],
    ids=["overdue", "stopped", "was-red", "bad-book", "other-check"],
)
def test_confidence_still_goes_red_when_the_market_is_not_known_good(
    monkeypatch, seconds, kwargs
):
    payload = _confidence_after(monkeypatch, seconds, **kwargs)

    assert payload["confidence"]["state"] == "RED"
    assert payload["confidence"]["refreshing"] is False
    assert payload["can_create"] is False


def test_market_confidence_endpoint_fails_closed_while_evidence_is_warming(monkeypatch):
    monkeypatch.setitem(api_server._active_cat, "asset_id", ASSET_ID)
    monkeypatch.setattr(
        market.database,
        "get_latest_market_confidence_snapshot",
        Mock(return_value=None),
    )
    monkeypatch.setattr(
        market.database, "get_degraded_market_state", Mock(return_value=None)
    )
    monkeypatch.setattr(
        market.database, "get_post_tibet_migration_report", Mock(return_value=None)
    )

    with api_server.app.test_request_context("/api/market/confidence"):
        response = market.api_market_confidence()

    payload = response.get_json()
    assert payload["confidence"]["state"] == "RED"
    assert payload["confidence"]["reason_codes"] == ["market_evidence_warming"]
    assert payload["can_create"] is False
    assert payload["can_requote"] is False
    assert payload["can_increase_exposure"] is False


def test_dashboard_and_market_intel_render_offer_book_confidence_contract():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    for element_id in (
        "marketConfidenceBar",
        "marketConfidenceState",
        "marketTrustedRange",
        "marketConfidenceReasons",
        "marketProviderHealth",
        "marketWithdrawalStage",
        "marketConfidenceDerivedAt",
        "marketConfidenceCountdown",
        "marketMigrationReport",
        "offerDiscoveryState",
        "fillEvidenceActivity",
        "intelConfidenceTimeline",
        "derivedDepthThreshold",
        "derivedManipulationThreshold",
        "derivedChurnLimit",
    ):
        assert f'id="{element_id}"' in html
    assert "apiFetch('/api/market/confidence'" in html
    assert "function renderMarketConfidence" in html
    assert "TibetSwap Live AMM" not in html
    assert "Source · TibetSwap" not in html
    assert "Dexie vs Tibet" not in html
    assert "Arb Sniper" not in html
    assert 'id="intelTibetContext"' not in html
    assert 'id="mktAskDepth"' in html
    assert 'id="mktTibetDepth"' not in html
    assert "function renderMarketSummaryVenueState" not in html


def test_retired_amm_controls_are_not_user_visible():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    assert 'data-key="SNIPER_ENABLED" hidden' in html
    assert 'id="pnlSniperStatsPanel" hidden' in html
    assert 'id="boostBtn"' not in html
    assert 'id="cgPanel"' in html
    assert 'id="ccTibetLink"' not in html
    assert "Confidence State" in html
    assert "Required Independent Depth" in html
    assert "Withdrawal Stage" in html
    market_health = html[html.index("function updateMarketHealth") :]
    market_health = market_health[
        : market_health.index("function mergeStatusRiskIntoDashboard")
    ]
    assert "tibetReferenceUnavailable" not in market_health
    assert "confidenceData.confidence" in market_health


def test_dashboard_labels_retired_sniper_coins_as_legacy_inventory():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )
    start = html.index("function formatTierGroupLabel")
    end = html.index("function renderCoinTierGroups", start)
    labels = html[start:end]

    assert "Legacy sniper (reusable)" in labels
    assert "sniper: 'Sniper'" not in labels


def test_live_settings_keeps_retired_sniper_control_out_of_accessibility_tree():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    assert ".lc-toggle-row[hidden]" in html
    assert (
        "display: none !important"
        in html[
            html.index(".lc-toggle-row[hidden]") : html.index(".lc-toggle-row[hidden]")
            + 120
        ]
    )
    assert ".lc-manual-panel[hidden]" in html
    assert (
        "display: none !important"
        in html[
            html.index(".lc-manual-panel[hidden]") : html.index(
                ".lc-manual-panel[hidden]"
            )
            + 120
        ]
    )


def test_post_tibet_help_and_about_describe_provider_authority_truthfully():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    assert "Sage is the wallet and transaction authority" in html
    assert "Dexie is the primary attributable offer book" in html
    assert "Splash provides peer discovery and publication evidence" in html
    assert "Coinset and Spacescan provide corroborating chain evidence" in html
    assert "TibetSwap · retired" not in html
    assert "historical TibetSwap data is retained as read-only history" not in html
    assert "TibetSwap" not in html
    assert "activateGapCloser" not in html
    assert 'onclick="toggleGapCloser()"' not in html

    advisor = html[html.index("function saUpdateAdvisor") :]
    advisor = advisor[: advisor.index("function runAdvisorAction")]
    assert "arb_gap_bps" not in advisor
    assert "activateGapCloser" not in advisor


def test_pnl_explains_v14_sage_only_fill_authority_truthfully():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    assert (
        "Observed and Probable activity remains non-economic until Sage confirms it."
        in html
    )
    assert "Exact external fill proof is unavailable in this release." in html
    assert "until Sage or exact dual-chain evidence confirms it" not in html


def test_live_ui_does_not_poll_retired_tibetswap_endpoints():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    assert "function pollAmmPrice" not in html
    assert "`${API_URL}/amm/price`" not in html
    assert "`${API_URL}/market/slippage`" not in html


def test_live_cycle_log_uses_offer_book_language_not_retired_arb_gap():
    source = (
        Path(__file__).resolve().parents[1] / "src" / "catalyst" / "bot_loop.py"
    ).read_text(encoding="utf-8")
    start = source.index('"cycle_start",')
    cycle_log = source[start : start + 500]

    assert "quote spread:" in cycle_log
    assert "arb gap:" not in cycle_log


def test_sage_fingerprint_start_tolerates_slow_busy_wallet_rpc():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )
    start = html.index("async function startupSelectFingerprint")
    end = html.index("function startupShowRpcDisabled", start)
    selection = html[start:end]

    assert "AbortSignal.timeout(60000)" in selection
    assert "isWalletStartupTimeout(err)" in selection
    assert "startupPollUntilReady();" in selection


def test_native_bridge_exposes_same_market_confidence_snapshot(monkeypatch):
    import app_bridge

    monkeypatch.setattr(
        api_server,
        "api_market_confidence",
        Mock(
            side_effect=lambda: api_server.jsonify(
                {"success": True, "confidence": {"state": "AMBER"}}
            )
        ),
        raising=False,
    )

    result = app_bridge.AppBridge().get_market_confidence()

    assert result["success"] is True
    assert result["confidence"]["state"] == "AMBER"
    assert "get_market_confidence" in app_bridge._APP_BRIDGE_READ_ONLY_METHODS


def test_active_offers_expose_durable_publication_and_discovery_authority(monkeypatch):
    from blueprints import offers

    wallet_offer = {"trade_id": "trade-1", "status": "PENDING_ACCEPT"}
    monkeypatch.setattr(
        api_server,
        "bot",
        SimpleNamespace(
            offer_manager=SimpleNamespace(
                sync_from_wallet_with_meta=Mock(
                    return_value=(
                        ([wallet_offer], [], []),
                        {"fresh": True, "using_cache": False},
                    )
                )
            )
        ),
    )
    authority_snapshot = Mock(
        return_value={
            "trade-1": {
                "intent": {
                    "intent_id": "intent-1",
                    "selected_coin_ids_json": '["' + "c" * 64 + '"]',
                    "lifecycle_state": "visible",
                    "generation": 2,
                    "publication_identity": "publication-identity",
                    "first_visible_at": "2026-09-10T12:00:00.000000Z",
                    "parent_intent_id": "intent-0",
                    "child_intent_id": None,
                    "updated_at": "2026-09-10T12:00:01.000000Z",
                },
                "publications": [
                    {
                        "publisher": "dexie",
                        "state": "succeeded",
                        "queued_at": "2026-09-10T11:59:59.000000Z",
                        "updated_at": "2026-09-10T12:00:00.000000Z",
                        "terminal_at": "2026-09-10T12:00:00.000000Z",
                    },
                    {
                        "publisher": "splash",
                        "state": "retryable",
                        "queued_at": "2026-09-10T11:59:59.000000Z",
                        "updated_at": "2026-09-10T12:00:01.000000Z",
                        "terminal_at": None,
                    },
                ],
                "discoveries": [
                    {
                        "provider": "dexie",
                        "state": "exact",
                        "deadline_at": "2026-09-10T12:01:30.000000Z",
                        "first_observed_at": "2026-09-10T12:00:00.000000Z",
                        "observed_identity": "d" * 64,
                    },
                    {
                        "provider": "splash",
                        "state": "pending",
                        "deadline_at": "2026-09-10T12:01:30.000000Z",
                        "first_observed_at": None,
                        "observed_identity": None,
                    },
                ],
            }
        }
    )
    monkeypatch.setattr(
        offers.database,
        "get_offer_ui_authority_by_trade_ids",
        authority_snapshot,
        raising=False,
    )

    with api_server.app.test_request_context("/api/offers"):
        payload = offers.api_offers().get_json()

    row = payload["buys"][0]
    assert row["coin_id"] == "c" * 64
    assert row["coin_id_short"] == "c" * 18 + "..."
    assert row["authority"]["intent_id"] == "intent-1"
    assert row["authority"]["generation"] == 2
    assert row["discovery"] == {
        "state": "visible",
        "provider_identity": "publication-identity",
        "first_visible_at": "2026-09-10T12:00:00.000000Z",
        "providers": {
            "dexie": {
                "state": "exact",
                "deadline_at": "2026-09-10T12:01:30.000000Z",
                "first_observed_at": "2026-09-10T12:00:00.000000Z",
                "observed_identity": "d" * 64,
            },
            "splash": {
                "state": "pending",
                "deadline_at": "2026-09-10T12:01:30.000000Z",
                "first_observed_at": None,
                "observed_identity": None,
            },
        },
    }
    assert row["publication"]["dexie"]["state"] == "succeeded"
    assert row["publication"]["splash"]["state"] == "retryable"
    assert row["discovery"]["providers"]["dexie"]["state"] == "exact"
    assert row["discovery"]["providers"]["splash"]["state"] == "pending"
    authority_snapshot.assert_called_once_with(["trade-1"])


def test_offers_ui_surfaces_publication_discovery_and_confirmed_fill_authority():
    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )

    assert "Publication:" in html
    assert "Discovery:" in html
    assert "fill_confidence" in html
    assert "Confirmed evidence" in html
    assert "Exact external fill proof" in html


def test_fills_endpoint_labels_only_authoritative_rows_as_confirmed(monkeypatch):
    from blueprints import offers

    monkeypatch.setattr(api_server, "bot", SimpleNamespace())
    monkeypatch.setattr(api_server.cfg, "CAT_ASSET_ID", ASSET_ID)
    monkeypatch.setattr(
        offers.database,
        "get_fills",
        Mock(return_value=[{"fill_id": 7, "trade_id": "trade-7"}]),
        raising=False,
    )
    monkeypatch.setattr(
        offers.database,
        "get_authoritative_fill_by_id",
        Mock(
            return_value={
                "fill_id": 7,
                "spent_block_height": 123,
                "transaction_id": "a" * 64,
                "evidence_sha256": "b" * 64,
            }
        ),
        raising=False,
    )
    monkeypatch.setattr(
        offers.database,
        "get_fill_confidence_assessments",
        Mock(
            return_value=[
                {
                    "assessment_id": "c" * 64,
                    "trade_id": "d" * 64,
                    "confidence": "PROBABLE",
                    "outcome": "LIKELY_FILL",
                    "reason_codes": ["multiple_third_party_fill_hints"],
                    "can_account": False,
                    "can_replace": False,
                }
            ]
        ),
        raising=False,
    )

    with api_server.app.test_request_context("/api/fills"):
        response = offers.api_fills()

    payload = response.get_json()
    row = payload["fills"][0]
    assert row["fill_confidence"] == "Confirmed"
    assert row["fill_authority"]["spent_block_height"] == 123
    assert row["fill_authority"]["transaction_id"] == "a" * 64
    assert payload["activity"][0]["confidence"] == "PROBABLE"
    assert payload["activity"][0]["can_account"] is False


def test_offers_history_does_not_confirm_legacy_filled_row_without_receipt(
    monkeypatch,
):
    from blueprints import offers

    legacy_row = {
        "trade_id": "legacy-trade-without-receipt",
        "side": "buy",
        "price_xch": "0.0001",
        "size_xch": "1",
        "size_cat": "10000",
        "tier": "base",
        "coin_id": "coin-1",
        "filled_at": "2026-09-10T12:00:00.000000Z",
        "created_at": "2026-09-10T11:59:00.000000Z",
        "dexie_id": "dexie-1",
    }
    cursor = SimpleNamespace(fetchall=lambda: [legacy_row])
    connection = SimpleNamespace(execute=lambda *_args, **_kwargs: cursor)

    monkeypatch.setattr(offers.database, "get_fills", Mock(return_value=[]))
    monkeypatch.setattr(
        offers.database,
        "get_authoritative_fill_by_id",
        Mock(return_value=None),
    )
    monkeypatch.setattr(offers, "get_connection", Mock(return_value=connection))
    monkeypatch.setattr(api_server, "_get_run_history_cutoff", Mock(return_value=None))

    history = offers._build_fill_history_for_gui(ASSET_ID)

    assert history == []


def test_prestart_status_does_not_warn_when_operator_has_not_selected_a_pair(
    monkeypatch,
):
    from blueprints import bot as bot_blueprint

    events = Mock()
    monkeypatch.setattr(api_server, "bot", None)
    monkeypatch.setitem(api_server._active_cat, "asset_id", None)
    monkeypatch.setattr(api_server.cfg, "CAT_ASSET_ID", "")
    monkeypatch.setattr(bot_blueprint, "log_event", events)

    with api_server.app.test_request_context("/api/status"):
        response = bot_blueprint.api_status()

    assert response.status_code == 200
    assert all(
        not (call.args and call.args[0] in {"warning", "error"})
        for call in events.call_args_list
    )


def test_live_settings_guidance_uses_offer_book_terms_only():
    from blueprints import config_bp

    with api_server.app.test_request_context(
        "/api/settings/validate",
        method="POST",
        json={
            "dynamic_spread_enabled": False,
            "inventory_enabled": True,
            "competitor_aware_enabled": True,
        },
    ):
        payload = config_bp.api_settings_validate().get_json()

    guidance = " ".join(payload["warnings"])
    assert "offer-book confidence safeguards remain active" in guidance
    assert "arb-gap" not in guidance
    assert "pool-depth" not in guidance

    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )
    assert "pool-depth scaling" not in html
    assert "arb-gap" not in html


def test_smart_settings_market_failure_precedes_rewards_prompt():
    """A blocked SBX book must not ask how to optimize an unusable plan."""

    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )
    start = html.index("async function getSmartDefaults()")
    end = html.index("function recalcCapitalBreakdown()", start)
    smart_defaults = html[start:end]

    error_guard = smart_defaults.index("if (data.error)")
    rewards_prompt = smart_defaults.index(
        "const _dbxInfo = await _fetchDbxIncentiveInfo"
    )
    assert error_guard < rewards_prompt
