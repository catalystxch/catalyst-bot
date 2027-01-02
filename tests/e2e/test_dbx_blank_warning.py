"""The DBX rewards box must not raise a warning for pairs without rewards."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e
GUI = Path(__file__).resolve().parents[2] / "bot_gui.html"

_SAVE = """async ({hidden, value}) => {
    bot_state = {running: true, offers: {buy: [{}], sell: [{}], history: []}};
    const box = document.getElementById('configDbxMaxSpreadBps');
    box.closest('.form-group').style.display = hidden ? 'none' : '';
    box.value = value;
    const sent = {};
    window.showStyledConfirm = async () => true;
    window.apiFetch = async (path, options) => {
        const p = String(path);
        if (p.endsWith('/settings/validate')) {
            sent.validate = JSON.parse(options.body);
            return new Response(JSON.stringify({valid: true, errors: [], warnings: []}), {status: 200});
        }
        if (p.endsWith('/config') && options?.method === 'POST') {
            sent.config = JSON.parse(options.body);
            return new Response(JSON.stringify({success: true}), {status: 200});
        }
        return new Response(JSON.stringify({}), {status: 200});
    };
    await saveConfig();
    return sent;
}"""


def _save(page, hidden, value):
    page.route("http://**/*", lambda route: route.abort())
    page.route("https://**/*", lambda route: route.abort())
    page.goto(GUI.as_uri(), wait_until="domcontentloaded")
    return page.evaluate(_SAVE, {"hidden": hidden, "value": value})


def test_hidden_blank_dbx_box_is_left_out_of_the_save(page):
    # Smart Settings hides and blanks the box when Dexie pays no rewards on
    # the pair. Sending null made every save warn about a box nobody can see.
    sent = _save(page, hidden=True, value="")
    assert "dbx_max_spread_bps" not in sent["validate"]
    assert "dbx_max_spread_bps" not in sent["config"]


def test_visible_blank_dbx_box_still_warns(page):
    sent = _save(page, hidden=False, value="")
    assert sent["validate"]["dbx_max_spread_bps"] is None


def test_visible_dbx_value_is_saved(page):
    sent = _save(page, hidden=False, value="4.5")
    assert sent["config"]["dbx_max_spread_bps"] == 450
