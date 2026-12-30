"""/api/status must list the live ladder before the bot's first start.

Live 2026-12-22 (v1.4.31): after an app restart with 100 offers on the book,
the dashboard said "No Offers To Cancel", saving settings demanded a full coin
re-split, and skipping it warned of "1 buy and 1 sell". The page was told there
were no offers because this branch had no fallback to the saved offers.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api_server
import database

ASSET = "ab" * 32


def _offer(side: str, trade_id: str) -> dict:
    return {
        "trade_id": trade_id,
        "side": side,
        "price_xch": "0.000046",
        "size_xch": "0.2911",
        "size_cat": "6328.2",
        "status": "open",
        "tier": "inner",
        "cat_asset_id": ASSET,
        "created_at": "2026-12-22T08:19:45Z",
    }


@pytest.fixture
def status(monkeypatch):
    monkeypatch.setattr(api_server, "bot", None)
    monkeypatch.setattr(
        api_server,
        "_active_cat",
        {"asset_id": ASSET, "wallet_id": 2, "name": "Test", "decimals": 3},
    )

    monkeypatch.setattr(api_server.app, "testing", True)
    client = api_server.app.test_client()
    client.environ_base["HTTP_SEC_FETCH_SITE"] = "same-origin"
    client.environ_base["REMOTE_ADDR"] = "127.0.0.1"
    client.get(f"/?bootstrap={api_server._LOCAL_API_BOOTSTRAP_TOKEN}")
    api_server._rate_limit_log.clear()

    def _get():
        with (
            patch("blueprints.market._get_startup_price_cached", return_value={}),
            patch("wallet.get_all_offers", side_effect=AssertionError("wallet polled")),
        ):
            response = client.get("/api/status")
        assert response.status_code == 200
        return response.get_json()

    return _get


def test_saved_open_offers_are_listed(monkeypatch, status):
    asked = []

    def _open(side=None, cat_asset_id=None):
        asked.append(cat_asset_id)
        return [_offer(side, f"{side}-{i}") for i in range(2 if side == "buy" else 3)]

    monkeypatch.setattr(database, "get_open_offers", _open)

    body = status()

    assert [o["trade_id"] for o in body["offers"]["buy"]] == ["buy-0", "buy-1"]
    assert len(body["offers"]["sell"]) == 3
    assert body["running"] is False
    # Only the selected pair's offers, never another token's.
    assert set(asked) == {ASSET}


def test_no_offers_stays_empty(monkeypatch, status):
    monkeypatch.setattr(database, "get_open_offers", lambda **_: [])

    body = status()

    assert body["offers"]["buy"] == []
    assert body["offers"]["sell"] == []


def test_unreadable_offers_do_not_break_the_dashboard(monkeypatch, status):
    def _fail(**_):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(database, "get_open_offers", _fail)

    body = status()

    assert body["offers"]["buy"] == []
    assert body["offers"]["sell"] == []
