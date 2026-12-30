"""Close the Gap panel: static checks on bot_gui.html (no browser)."""

import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
    encoding="utf-8"
)

IDS = (
    "cgDuration",
    "cgCustomHours",
    "cgStartBtn",
    "cgStopBtn",
    "cgResumeBtn",
    "cgProgressBar",
    "cgProgressText",
    "cgSpreadText",
    "cgPricesText",
    "cgStatus",
)


def _function_body(name: str) -> str:
    start = HTML.index(f"function {name}(")
    nxt = re.search(r"\n        (?:async )?function \w+\(", HTML[start + 10 :])
    end = start + 10 + nxt.start() if nxt else len(HTML)
    return HTML[start:end]


def _panel() -> str:
    start = HTML.index('id="cgPanel"')
    start = HTML.rindex("<div", 0, start)
    return HTML[start : HTML.index("END LIVE CONTROLS", start)]


def test_panel_is_visible_and_has_all_ids():
    panel = _panel()
    assert "hidden" not in panel.split(">", 1)[0]
    for element_id in IDS:
        assert f'id="{element_id}"' in panel, element_id
    for value in ("3600", "21600", "86400", "259200", "604800", "custom"):
        assert f'value="{value}"' in panel, value


def test_old_boost_button_and_modal_are_gone():
    assert "boostBtn" not in HTML
    assert "lcGapStatus" not in HTML
    assert "toggleGapCloser" not in HTML
    assert "boostConfirmModal" not in HTML
    assert "Retired</button>" not in HTML


def test_start_stop_resume_call_the_close_gap_routes():
    assert "/close-gap/start" in _function_body("cgStart")
    assert "/close-gap/stop" in _function_body("cgStop")
    assert "/close-gap/resume" in _function_body("cgResume")
    assert "/close-gap/state" in _function_body("cgRefresh")


def test_server_values_never_reach_innerhtml():
    code = "".join(
        _function_body(n)
        for n in ("cgStart", "cgStop", "cgResume", "cgRefresh", "cgRender")
    )
    assert "innerHTML" not in code
    assert "textContent" in code
    assert "onclick=" not in _panel()


def test_refusal_reasons_have_plain_words():
    for text in (
        "Turn on Auto-Requote to use Close the Gap.",
        "Waiting for a fresh two-sided Dexie book.",
        "Start the bot first.",
        "Close the Gap needs thin-market mode.",
        "Choose a trading pair first.",
    ):
        assert text in HTML


def test_refresh_runs_every_ten_seconds():
    assert re.search(r"setInterval\(.*?10000\)", _function_body("cgInit"), re.S)


def test_panel_uses_reason_spreads_and_rail_prices():
    body = _function_body("cgRender")
    assert "data.reason" in body
    assert "start_spread_pct" in body and "target_spread_pct" in body
    assert "started " in body and "target " in body
    assert "rail_prices" in body
    assert "innerHTML" not in body
    assert "Close the Gap also needs thin-market mode" not in HTML


def test_panel_shows_live_prices_and_the_target():
    body = _function_body("cgRender")
    assert "data.inner_buy" in body and "data.target_buy" in body
    assert "data.inner_sell" in body and "data.target_sell" in body
    assert "(target " in body


def test_start_enforces_the_server_duration_bounds():
    assert "const CG_MIN_SECONDS = 900;" in HTML
    assert "const CG_MAX_SECONDS = 30 * 86400;" in HTML
    body = _function_body("cgStart")
    assert "CG_MIN_SECONDS" in body and "CG_MAX_SECONDS" in body
    assert 'max="720"' in _panel()


def test_failed_action_keeps_its_error_after_the_refresh():
    """Live 2026-11-22: Resume failed, then the refresh overwrote the error
    with the paused note, so the click looked like it did nothing."""
    body = _function_body("cgPost")
    refresh = body.index("await cgRefresh()")
    assert "cgSetNote(failure)" in body[refresh:]


def test_page_has_no_garbled_characters():
    """Start Fresh relabelled the Start button "\u00e2\u2013\u00b6 Start Bot" (live 2026-12-22)."""
    garbled = re.compile(
        "\u00e2[\u2013\u2014\u20ac\u0153\u2020]|\u00f0\u0178|\u00c3[\u0080-\u00bf]"
    )
    lines = [n for n, line in enumerate(HTML.split("\n"), 1) if garbled.search(line)]
    assert lines == []
