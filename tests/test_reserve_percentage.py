"""Remembered per-side reserve percentages (XCH_RESERVE_PCT / CAT_RESERVE_PCT).

The percentage is remembered in config, and the Settings form turns it back
into the fixed XCH_RESERVE / CAT_RESERVE amount from the current wallet
balance each time Smart Settings runs. Guards keep enforcing the amounts.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from api_test_support import api_mutations_permitted

import api_server
import config

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, ""),
        ("", ""),
        ("  ", ""),
        ("5", "5"),
        ("5.0", "5"),
        (5, "5"),
        (12.5, "12.5"),
        ("'10'", "10"),
        ("0", "0"),
        ("75", "75"),
    ],
)
def test_normalize_reserve_pct_accepts_blank_and_0_to_75(raw, expected):
    assert config.normalize_reserve_pct(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "75.01", "100", "abc", "nan", "inf"])
def test_normalize_reserve_pct_rejects_out_of_range(raw):
    with pytest.raises(ValueError):
        config.normalize_reserve_pct(raw)


def test_config_loads_reserve_pct_and_ignores_bad_values(monkeypatch):
    monkeypatch.setenv("XCH_RESERVE_PCT", "5")
    monkeypatch.setenv("CAT_RESERVE_PCT", "900")
    assert config._reserve_pct("XCH_RESERVE_PCT") == "5"
    assert config._reserve_pct("CAT_RESERVE_PCT") == ""
    assert "XCH_RESERVE_PCT" in config.Config._UPDATABLE_KEYS
    assert "CAT_RESERVE_PCT" in config.Config._UPDATABLE_KEYS


@pytest.fixture
def client():
    api_server.app.testing = True
    api_server._rate_limit_log.clear()
    with api_mutations_permitted(api_server):
        yield SimpleNamespace(
            client=api_server.app.test_client(),
            auth={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
        )
    api_server._rate_limit_log.clear()


def _fake_cfg():
    fake = MagicMock()
    fake.update.return_value = True
    fake.to_dict.return_value = {}
    fake.LIQUIDITY_MODE = "two_sided"
    fake.SNIPER_ENABLED = False
    fake.MAX_ACTIVE_BUY_OFFERS = 3
    fake.MAX_ACTIVE_SELL_OFFERS = 3
    return fake


def _post(client, payload):
    return client.client.post(
        "/api/config",
        json=payload,
        headers=client.auth,
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )


def test_bulk_save_writes_normalized_reserve_pct(client):
    fake = _fake_cfg()
    with patch.object(api_server, "cfg", fake):
        resp = _post(
            client,
            {
                "xch_reserve": 9.728,
                "cat_reserve": 201590,
                "xch_reserve_pct": 5,
                "cat_reserve_pct": "",
            },
        )
    assert resp.status_code == 200, resp.get_json()
    written = {c.args[0]: c.args[1] for c in fake.update.call_args_list}
    assert written["XCH_RESERVE"] == "9.728"
    assert written["CAT_RESERVE"] == "201590"
    assert written["XCH_RESERVE_PCT"] == "5"
    assert written["CAT_RESERVE_PCT"] == ""


def test_bulk_save_rejects_out_of_range_reserve_pct(client):
    fake = _fake_cfg()
    with patch.object(api_server, "cfg", fake):
        resp = _post(client, {"xch_reserve": 1, "xch_reserve_pct": 90})
    body = resp.get_json()
    written = {c.args[0] for c in fake.update.call_args_list}
    assert "XCH_RESERVE_PCT" not in written
    assert "XCH_RESERVE" in written
    assert any("XCH_RESERVE_PCT" in str(e) for e in body.get("errors", [])), body


def test_real_config_round_trips_reserve_pct(tmp_path, monkeypatch):
    # Work on a private copy of the test .env: xdist workers share one data
    # directory, and concurrent writes to the shared file collide on Windows.
    env_path = tmp_path / ".env"
    shutil.copyfile(config._ENV_PATH, env_path)
    monkeypatch.setattr(config, "_ENV_PATH", str(env_path))
    for key in ("XCH_RESERVE_PCT", "CAT_RESERVE_PCT"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    cfg = api_server.cfg
    before = (cfg.XCH_RESERVE_PCT, cfg.CAT_RESERVE_PCT)
    try:
        assert cfg.update("XCH_RESERVE_PCT", "5", source="test")
        assert cfg.XCH_RESERVE_PCT == "5"
        assert cfg.to_dict()["XCH_RESERVE_PCT"] == "5"
        assert "XCH_RESERVE_PCT='5'" in env_path.read_text(encoding="utf-8")
        assert cfg.update("XCH_RESERVE_PCT", "", source="test")
        assert cfg.XCH_RESERVE_PCT == ""
    finally:
        cfg.update("XCH_RESERVE_PCT", before[0], source="test")
        cfg.update("CAT_RESERVE_PCT", before[1], source="test")


# ---------------------------------------------------------------------------
# Settings form (bot_gui.html) — run the real functions under Node
# ---------------------------------------------------------------------------

_GUI_FUNCTIONS = (
    "parseReservePct",
    "getRememberedReservePct",
    "setRememberedReservePct",
    "updateReservePctModeHint",
    "reserveAmountForPct",
    "applyRememberedReservePcts",
    "onReserveAmountTyped",
    "setReservePercent",
    "updateReserveFromSlider",
    "updateReserveFromInput",
    "_fieldValue",
    "snapshotSettings",
    "hasUnsavedSettingsChanges",
)


def _extract_function(html: str, name: str) -> str:
    match = re.search(r"\n(\s*)function " + re.escape(name) + r"\(", html)
    assert match, f"{name} not found in bot_gui.html"
    start = match.start() + 1
    depth = 0
    i = html.index("{", start)
    while True:
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start : i + 1]
        i += 1


_HARNESS = r"""
const els = {};
function el(id, value) { els[id] = { id, value: value, textContent: '' }; return els[id]; }
['configXchReserve', 'configCatReserve'].forEach((id) => el(id, ''));
el('configXchReserveSlider', '25'); el('configCatReserveSlider', '25');
['xchReservePercent', 'catReservePercent', 'xchReservePctMode', 'catReservePctMode',
 'configXchReservePct', 'configCatReservePct'].forEach((id) => el(id, ''));
const SETTINGS_FIELD_IDS = ['configXchReserve', 'configCatReserve', 'configXchReservePct', 'configCatReservePct'];
let _settingsSnapshot = null;
function updateUnsavedBadge() {}
const document = { getElementById: (id) => els[id] || null };
let balances = { xch: 194.5593, cat: 4031802.753 };
function getWalletBalance(type) { return balances[type]; }
function updateReserveDisplay() {}
function updateCoinPrepPreview() {}
function validateSettingsForm() {}
function checkSmartSettingsDirty() {}
__FUNCTIONS__
const out = {};
const snap = (label) => { out[label] = {
  xch: els.configXchReserve.value, cat: els.configCatReserve.value,
  xchSlider: String(els.configXchReserveSlider.value), catSlider: String(els.configCatReserveSlider.value),
  xchPct: getRememberedReservePct('xch'), catPct: getRememberedReservePct('cat'),
  xchHint: els.xchReservePctMode.textContent, catHint: els.catReservePctMode.textContent,
  xchField: els.configXchReservePct.value, catField: els.configCatReservePct.value,
}; };

// Loading a saved config: XCH remembered at 5%, CAT fixed.
setRememberedReservePct('xch', '5');
setRememberedReservePct('cat', '');
els.configXchReserve.value = '9.728';
els.configCatReserve.value = '100000';
snap('loaded');

// Balance grows; Smart Settings recalculates only the remembered side.
balances = { xch: 300, cat: 5000000 };
applyRememberedReservePcts();
snap('afterSmartSettings');

// A preset button remembers that percentage for the CAT side.
setReservePercent('cat', 10);
snap('catPreset');

// Typing an amount switches that side back to a fixed amount.
els.configXchReserve.value = '12';
onReserveAmountTyped('xch');
balances = { xch: 1000, cat: 1000000 };
applyRememberedReservePcts();
snap('afterTyping');

// Zero balance (wallet not loaded yet) never wipes the reserve.
balances = { xch: 0, cat: 0 };
applyRememberedReservePcts();
snap('zeroBalance');

// A preset that lands on the already-saved amount still counts as unsaved.
balances = { xch: 100, cat: 1000000 };
setRememberedReservePct('xch', null);
els.configXchReserve.value = '5';
snapshotSettings();
const dirtyBefore = hasUnsavedSettingsChanges();
setReservePercent('xch', 5);
out.samePresetAmount = {
  xch: els.configXchReserve.value,
  dirtyBefore,
  dirtyAfter: hasUnsavedSettingsChanges(),
};

console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_settings_form_remembers_and_reapplies_reserve_pct(tmp_path):
    html = (ROOT / "bot_gui.html").read_text(encoding="utf-8")
    state = re.search(r"const _rememberedReservePct = \{[^}]*\};", html)
    assert state, "remembered reserve state not found"
    functions = "\n".join(
        [state.group(0)] + [_extract_function(html, n) for n in _GUI_FUNCTIONS]
    )
    script = tmp_path / "reserve_pct.js"
    script.write_text(_HARNESS.replace("__FUNCTIONS__", functions), encoding="utf-8")
    result = subprocess.run(
        ["node", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ},
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])

    loaded = out["loaded"]
    assert loaded["xchPct"] == 5 and loaded["catPct"] is None
    assert "Remembered as 5%" in loaded["xchHint"]
    assert loaded["catHint"].startswith("Fixed amount")

    after = out["afterSmartSettings"]
    assert float(after["xch"]) == 15.0  # 5% of the new 300 XCH balance
    assert after["cat"] == "100000"  # fixed side untouched
    assert after["xchSlider"] == "5"

    preset = out["catPreset"]
    assert preset["catPct"] == 10
    assert float(preset["cat"]) == 500000  # 10% of 5,000,000 MZ

    typed = out["afterTyping"]
    assert typed["xchPct"] is None
    assert typed["xch"] == "12"  # fixed amount kept, not recalculated
    assert float(typed["cat"]) == 100000  # still 10%, now of 1,000,000

    assert loaded["xchField"] == "5" and loaded["catField"] == ""
    assert typed["xchField"] == "" and typed["catField"] == "10"

    same = out["samePresetAmount"]
    assert float(same["xch"]) == 5
    assert same["dirtyBefore"] is False
    assert same["dirtyAfter"] is True

    zero = out["zeroBalance"]
    assert zero["xch"] == "12"
    assert float(zero["cat"]) == 100000


def test_settings_form_saves_and_loads_reserve_pct():
    html = (ROOT / "bot_gui.html").read_text(encoding="utf-8")
    assert "xch_reserve_pct: getRememberedReservePct('xch') ?? ''," in html
    assert "cat_reserve_pct: getRememberedReservePct('cat') ?? ''," in html
    assert "g('XCH_RESERVE_PCT')" in html and "g('CAT_RESERVE_PCT')" in html
    assert """oninput="onReserveAmountTyped('xch');""" in html
    assert """oninput="onReserveAmountTyped('cat');""" in html
    field_ids = html.split("const SETTINGS_FIELD_IDS = [", 1)[1].split("];", 1)[0]
    assert "'configXchReservePct'" in field_ids
    assert "'configCatReservePct'" in field_ids
    smart = html.split("applyRememberedReservePcts();", 1)
    assert len(smart) == 2
    assert (
        "const xchReserve = parseFloat(document.getElementById('configXchReserve')"
        in (smart[1][:600])
    )
