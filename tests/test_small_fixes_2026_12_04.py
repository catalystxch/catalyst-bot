"""Small fixes found while testing the 2026-12-04 Coin Prep and live run."""

import json
import re
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

import coin_prep_worker
import user_paths

ROOT = Path(__file__).resolve().parents[1]


def test_last_prep_records_offers_per_side_not_half_the_coins(tmp_path, monkeypatch):
    # 24 offers + 16 spares per side = 40 coins. The file used to record
    # 40 // 2 = 20 offers per side.
    worker = object.__new__(coin_prep_worker.CoinPrepWorker)
    worker.tier_enabled = True
    worker.xch_coin_size = Decimal("2.13")
    worker.offer_xch_size = Decimal("1.90")
    worker.coin_prep_headroom_pct = Decimal("12")
    worker.xch_target_coins = 40
    worker.cat_target_coins = 40
    worker.max_buy_offers = 24
    worker.max_sell_offers = 24
    worker.tier_xch_sizes = {"inner": Decimal("2.13")}
    worker.offer_tier_xch_sizes = {"inner": Decimal("1.90")}
    worker.tier_cat_sizes = {"inner": Decimal("99221.408")}
    worker.tier_counts = {"inner": 14}
    worker.xch_tier_counts = {"inner": 14}
    worker.cat_tier_counts = {"inner": 14}
    worker._db_ready = True
    worker.log = lambda *_a, **_k: None
    monkeypatch.setattr(user_paths, "data_dir", lambda: str(tmp_path))

    worker._save_successful_prep_settings(41, 41)

    saved = json.loads((tmp_path / "coin_prep_last.json").read_text())
    assert saved["max_buy"] == 24
    assert saved["max_sell"] == 24
    assert saved["xch_target"] == 40


def test_health_anomaly_log_says_what_each_check_found():
    source = (ROOT / "src" / "catalyst" / "bot_loop.py").read_text(encoding="utf-8")
    block = source.split('"bot_health_anomalies",', 1)[1][:900]
    assert "_findings_txt" in block
    assert '"findings": _anom_findings' in block


def _note_lines_function():
    html = (ROOT / "bot_gui.html").read_text(encoding="utf-8")
    match = re.search(
        r"function smartSettingsNoteLines\(messages, limit = 6\) \{.*?\n        \}\n",
        html,
        re.S,
    )
    assert match, "smartSettingsNoteLines not found"
    return html, match.group(0)


def test_smart_settings_summary_shows_server_notes():
    html, _ = _note_lines_function()
    summary = html.split("resultBody.textContent = [", 1)[1][:1200]
    assert "...smartSettingsNoteLines(src.messages)" in summary


def test_smart_settings_note_lines_behaviour():
    _, fn = _note_lines_function()
    script = (
        fn
        + """
const out = {
  none: smartSettingsNoteLines(undefined),
  some: smartSettingsNoteLines(['Sell sizes refitted', '  ', 3, 'Raised cap']),
  many: smartSettingsNoteLines(['a','b','c','d','e','f','g','h']),
};
console.log(JSON.stringify(out));
"""
    )
    try:
        result = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, timeout=30
        )
    except FileNotFoundError:
        pytest.skip("node not available")
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["none"] == []
    assert out["some"] == ["Note: Sell sizes refitted", "Note: Raised cap"]
    assert len(out["many"]) == 7
    assert out["many"][-1] == "(+2 more notes in the log)"


# --- Spacescan API changes (docs checked 2026-12-04) ---

import spacescan  # noqa: E402


def test_spacescan_requests_send_a_user_agent():
    # Spacescan's gateways now reject requests without a User-Agent.
    headers = spacescan._get_headers()
    assert headers.get("User-Agent", "").startswith("CATalyst/")


@pytest.mark.parametrize("key", ["data", "balance"])
def test_token_balance_reads_live_and_documented_shapes(monkeypatch, key):
    monkeypatch.setattr(spacescan, "_check_daily_budget", lambda *_a: True)
    payload = {
        "status": "success",
        key: [
            {"asset_id": "aa", "balance": "12.5"},
            {"asset_id": "bb", "balance": 7},
        ],
    }
    monkeypatch.setattr(spacescan, "_spacescan_get", lambda *_a, **_k: payload)
    assert spacescan.get_token_balance("xch1x", "aa") == Decimal("12.5")
    assert spacescan.get_token_balance("xch1x", "bb") == Decimal("7")
    assert spacescan.get_token_balance("xch1x", "cc") == Decimal("0")


def test_token_balance_bad_number_returns_none(monkeypatch):
    monkeypatch.setattr(spacescan, "_check_daily_budget", lambda *_a: True)
    payload = {"data": [{"asset_id": "aa", "balance": "n/a"}]}
    monkeypatch.setattr(spacescan, "_spacescan_get", lambda *_a, **_k: payload)
    assert spacescan.get_token_balance("xch1x", "aa") is None
    assert spacescan.get_token_balance("xch1x") is None


def test_setup_page_plan_cards_match_current_spacescan_plans():
    html = (ROOT / "bot_gui.html").read_text(encoding="utf-8")
    start = html.index('id="spacescanPlanCard-anonymous"')
    end = html.index("</details>", start)
    cards = html[start:end]
    assert "Enterprise" not in cards
    assert "Free key" not in cards
    assert "$3/mo" in cards and "$9/mo" in cards and "$25/mo" in cards
    assert "5 requests/min per IP" in cards
    assert "XCH buys a full year" in cards


def test_preflight_log_names_its_warnings():
    src = (ROOT / "src" / "catalyst" / "bot_loop.py").read_text(encoding="utf-8")
    start = src.index('"preflight_run",')
    block = src[start - 600 : start + 600]
    assert 'c.status == "warn"' in block
    assert "_pf_warn_txt" in block


def test_offers_per_side_input_allows_backend_limit():
    # Smart Settings accepts up to 200 offers per side; the input must not
    # advertise a lower cap.
    html = (ROOT / "bot_gui.html").read_text(encoding="utf-8")
    for el_id in ("configMaxBuy", "configMaxSell"):
        tag = re.search(r'<input[^>]*id="%s"[^>]*>' % el_id, html).group(0)
        assert 'max="200"' in tag
