"""Close the Gap API contract tests (start/resume/stop/state)."""

import os
import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api_server  # noqa: E402
import close_gap  # noqa: E402
import database  # noqa: E402
from config import cfg  # noqa: E402

ASSET = "ab" * 32
D = Decimal
OPEN = []
MAX_FILL = {"id": 0}


def _confidence(valid=True, reasons=()):
    return SimpleNamespace(
        data_valid=valid,
        reason_codes=tuple(reasons),
        trusted_bid=D("0.00009"),
        trusted_ask=D("0.00011"),
    )


def _bot(running=True, confidence=None, edges=None):
    om = SimpleNamespace(_close_gap_inner_edges=edges or {})
    return SimpleNamespace(
        _running=running,
        _market_confidence_result=confidence or _confidence(),
        offer_manager=om,
    )


@pytest.fixture
def client(monkeypatch):
    store = {}
    monkeypatch.setattr(
        database, "get_setting", lambda key, default=None: store.get(key, default)
    )
    monkeypatch.setattr(
        database,
        "set_setting",
        lambda key, value: store.__setitem__(key, value) or True,
    )
    OPEN.clear()
    MAX_FILL["id"] = 0
    monkeypatch.setattr(
        database, "get_open_offers", lambda **kwargs: [dict(r) for r in OPEN]
    )
    monkeypatch.setattr(database, "get_max_fill_id", lambda asset: MAX_FILL["id"])
    monkeypatch.setattr(cfg, "CAT_ASSET_ID", ASSET, raising=False)
    monkeypatch.setattr(cfg, "THIN_MARKET_MODE", True, raising=False)
    monkeypatch.setattr(cfg, "AUTO_REQUOTE", True, raising=False)
    monkeypatch.setattr(api_server, "bot", _bot())
    api_server.app.testing = True
    api_server._rate_limit_log.clear()
    c = api_server.app.test_client()
    with (
        patch.object(api_server, "_ensure_mutation_runtime", return_value=None),
        patch.object(api_server.mutation_gate, "enter_mutation", return_value="permit"),
        patch.object(api_server.mutation_gate, "exit_mutation", return_value=True),
    ):
        yield c
    api_server._rate_limit_log.clear()


_ENV = {"REMOTE_ADDR": "127.0.0.1"}


def _hdr():
    return {"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN}


def _post(client, path, json=None, **kw):
    return client.post(path, json=json, headers=_hdr(), environ_base=_ENV, **kw)


def _get(client, path):
    return client.get(path, headers=_hdr(), environ_base=_ENV)


def _start(client, duration=3600):
    return _post(client, "/api/close-gap/start", {"duration_seconds": duration})


def test_start_refused_when_bot_missing(client, monkeypatch):
    monkeypatch.setattr(api_server, "bot", None)
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] == "BOT_NOT_RUNNING"


def test_start_refused_when_bot_not_running(client, monkeypatch):
    monkeypatch.setattr(api_server, "bot", _bot(running=False))
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] == "BOT_NOT_RUNNING"


def test_start_refused_when_thin_market_off(client, monkeypatch):
    monkeypatch.setattr(cfg, "THIN_MARKET_MODE", False, raising=False)
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] == "THIN_MARKET_MODE_OFF"


def test_start_refused_when_auto_requote_off(client, monkeypatch):
    monkeypatch.setattr(cfg, "AUTO_REQUOTE", False, raising=False)
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] == "AUTO_REQUOTE_OFF"


def test_start_refused_on_held_price(client, monkeypatch):
    conf = _confidence(reasons=("holding_last_trusted_price",))
    monkeypatch.setattr(api_server, "bot", _bot(confidence=conf))
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] == "MARKET_NOT_USABLE"


@pytest.mark.parametrize(
    "bad", [0, -5, 60, 899, 30 * 86400 + 1, 10**9, "abc", "nan", None, True]
)
def test_start_refused_on_bad_duration(client, bad):
    body = _start(client, bad).get_json()
    assert body["success"] is False and body["reason"] == "INVALID_DURATION"


@pytest.mark.parametrize("good", [900, 30 * 86400])
def test_start_accepts_the_duration_bounds(client, good):
    assert _start(client, good).get_json()["success"] is True


def test_restart_keeps_last_priced_and_sets_the_fill_watermark(client):
    _start(client)
    st = close_gap.with_priced(close_gap.load_state(ASSET), "sell", D("0.0001"), 5.0)
    close_gap.save_state(st)
    MAX_FILL["id"] = 12
    assert _post(client, "/api/close-gap/stop").get_json()["success"] is True
    stopped = close_gap.load_state(ASSET)
    assert stopped.state == "off" and stopped.last_priced["sell"] == "0.0001"

    assert _start(client, 7200).get_json()["success"] is True
    restarted = close_gap.load_state(ASSET)
    assert restarted.active_seconds == 0 and restarted.last_priced["sell"] == "0.0001"
    assert restarted.fill_watermark == 12


def test_resume_moves_the_fill_watermark(client):
    _start(client)
    st = close_gap.record_inner_fill(
        close_gap.load_state(ASSET), side="buy", price=D("1"), at=1.0
    )
    close_gap.save_state(st)
    MAX_FILL["id"] = 30
    assert _post(client, "/api/close-gap/resume").get_json()["success"] is True
    assert close_gap.load_state(ASSET).fill_watermark == 30


def test_start_accepted_runs(client):
    body = _start(client, 3600).get_json()
    assert body["success"] is True
    assert body["state"]["state"] == "running"
    assert close_gap.load_state(ASSET).state == "running"


def test_bad_json_is_not_a_500(client):
    resp = client.post(
        "/api/close-gap/start",
        data="{not json",
        content_type="application/json",
        headers=_hdr(),
        environ_base=_ENV,
    )
    assert resp.status_code < 500
    assert resp.get_json()["success"] is False


def test_resume_only_from_paused(client):
    _start(client)
    body = _post(client, "/api/close-gap/resume").get_json()
    assert body["success"] is False
    assert close_gap.load_state(ASSET).state == "running"

    st = close_gap.record_inner_fill(
        close_gap.load_state(ASSET), side="buy", price=D("1"), at=1.0
    )
    close_gap.save_state(st)
    body = _post(client, "/api/close-gap/resume").get_json()
    assert body["success"] is True and body["state"]["state"] == "running"


def test_stop_sets_off(client):
    _start(client)
    body = _post(client, "/api/close-gap/stop").get_json()
    assert body["success"] is True and body["state"]["state"] == "off"
    assert close_gap.load_state(ASSET).state == "off"


def test_state_shape_with_string_prices(client, monkeypatch):
    edges = {"buy": D("0.00009400"), "sell": D("0.00010600")}
    monkeypatch.setattr(api_server, "bot", _bot(edges=edges))
    OPEN.extend(
        [
            {"side": "buy", "tier": "inner", "price_xch": "0.000095"},
            {"side": "buy", "tier": "inner", "price_xch": "0.000093"},
            {"side": "buy", "tier": "mid", "price_xch": "0.0000999"},
            {"side": "sell", "tier": "inner", "price_xch": "0.000105"},
            {"side": "sell", "tier": "inner", "price_xch": "0.000107"},
            {"side": "sell", "tier": "mid", "price_xch": "0.0001001"},
        ]
    )
    _start(client, 1000)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["success"] is True
    for key in (
        "state",
        "progress",
        "seconds_left",
        "inner_buy",
        "inner_sell",
        "inner_spread_pct",
        "meet_point",
        "rails",
        "last_fill",
        "available",
    ):
        assert key in body
    assert body["available"] is True
    # Live best inner offers, not the targets.
    assert body["inner_buy"] == "0.000095"
    assert body["inner_sell"] == "0.000105"
    assert body["target_buy"] == "0.000094"
    assert body["target_sell"] == "0.000106"
    assert body["meet_point"] == "0.0001"
    assert D(body["inner_spread_pct"]) == D("10")
    assert body["seconds_left"] == 1000
    assert isinstance(body["progress"], str)


def test_state_without_bot_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(api_server, "bot", None)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["success"] is True
    assert body["available"] is False
    assert body["inner_buy"] is None and body["inner_spread_pct"] is None
    assert body["target_buy"] is None and body["target_sell"] is None
    assert body["state"]["state"] == "off"


def test_start_and_resume_refused_when_gate_refuses(client):
    blocked = api_server.mutation_gate.MutationBlocked(
        "LEASE_UNAVAILABLE", "api:close_gap.api_close_gap_start"
    )
    with patch.object(api_server.mutation_gate, "enter_mutation", side_effect=blocked):
        for path in ("/api/close-gap/start", "/api/close-gap/resume"):
            resp = _post(client, path, {"duration_seconds": 3600})
            assert resp.status_code in (403, 409, 423, 503), resp.status_code
            assert resp.get_json().get("success") is not True
    assert close_gap.load_state(ASSET).state == "off"


def test_stop_works_without_the_lease(client):
    _start(client)
    blocked = api_server.mutation_gate.MutationBlocked("LEASE_UNAVAILABLE", "x")
    with patch.object(api_server.mutation_gate, "enter_mutation", side_effect=blocked):
        body = _post(client, "/api/close-gap/stop").get_json()
    assert body["success"] is True


def test_start_refused_without_asset(client, monkeypatch):
    monkeypatch.setattr(cfg, "CAT_ASSET_ID", "  ", raising=False)
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] == "NO_ASSET"


def test_save_failure_is_not_invalid_duration(client, monkeypatch):
    def boom(_state):
        raise ValueError("disk")

    monkeypatch.setattr(close_gap, "save_state", boom)
    body = _start(client).get_json()
    assert body["success"] is False and body["reason"] != "INVALID_DURATION"


def test_state_reason_when_bot_not_running(client, monkeypatch):
    monkeypatch.setattr(api_server, "bot", _bot(running=False))
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["available"] is False
    assert body["reason"] == "BOT_NOT_RUNNING"
    monkeypatch.setattr(api_server, "bot", None)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["reason"] == "BOT_NOT_RUNNING"


def test_state_reason_when_thin_market_off(client, monkeypatch):
    monkeypatch.setattr(cfg, "THIN_MARKET_MODE", False, raising=False)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["available"] is False
    assert body["reason"] == "THIN_MARKET_MODE_OFF"


def test_state_reason_null_when_available(client):
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["available"] is True
    assert body["reason"] is None


def test_state_spreads(client, monkeypatch):
    monkeypatch.setattr(cfg, "THIN_MARKET_EDGE_STEP_BPS", D("10"), raising=False)
    monkeypatch.setattr(cfg, "CLOSE_GAP_MIN_SPREAD_BPS", D("100"), raising=False)
    body = _get(client, "/api/close-gap/state").get_json()
    # bid 0.00009, ask 0.00011, mid 0.0001; edges 0.00009009 / 0.00010989
    expected = (D("0.00010989") - D("0.00009009")) / D("0.0001") * 100
    assert D(body["start_spread_pct"]) == expected
    assert D(body["target_spread_pct"]) == D("1")


def test_state_start_spread_null_without_book(client, monkeypatch):
    monkeypatch.setattr(api_server, "bot", None)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["start_spread_pct"] is None


def test_state_rail_prices(client, monkeypatch):
    monkeypatch.setattr(cfg, "HARD_MAX_PRICE_XCH", D("0"), raising=False)
    monkeypatch.setattr(cfg, "HARD_MIN_PRICE_XCH", D("0.00009"), raising=False)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["rail_prices"] == {"buy": None, "sell": "0.00009"}
    monkeypatch.setattr(cfg, "HARD_MAX_PRICE_XCH", D("0.0002"), raising=False)
    monkeypatch.setattr(cfg, "HARD_MIN_PRICE_XCH", D("0"), raising=False)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["rail_prices"] == {"buy": "0.0002", "sell": None}


def test_state_live_prices_without_targets_and_read_failure(client, monkeypatch):
    OPEN.extend(
        [
            {"side": "buy", "tier": "inner", "price_xch": "0.00008"},
            {"side": "sell", "tier": "inner", "price_xch": "bad"},
        ]
    )
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["inner_buy"] == "0.00008" and body["inner_sell"] is None
    assert body["target_buy"] is None and body["inner_spread_pct"] is None

    def boom(**kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(database, "get_open_offers", boom)
    body = _get(client, "/api/close-gap/state").get_json()
    assert body["success"] is True and body["inner_buy"] is None


def test_unexpected_error_does_not_send_exception_text(client, monkeypatch):
    def boom(_asset):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(close_gap, "load_state", boom)
    resp = _post(client, "/api/close-gap/stop")
    assert resp.status_code == 500
    body = resp.get_json()
    assert body == {"success": False, "reason": "ERROR"}
    assert "secret internal detail" not in resp.get_data(as_text=True)
