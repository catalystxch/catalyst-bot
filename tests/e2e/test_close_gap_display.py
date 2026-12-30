"""Close the Gap: the panel must be current when opened and readable.

Live 2026-12-22: opening the panel showed "Start the bot first." and old
prices for up to 10 seconds while the bot was running, and each price had
about 28 digits.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e


def _load(page) -> None:
    gui = Path(__file__).resolve().parents[2] / "bot_gui.html"
    page.goto(gui.as_uri(), wait_until="domcontentloaded")


def _render(page, **data) -> str:
    page.evaluate(
        """(data) => cgRender({
            success: true, available: true, state: { state: 'off' }, ...data,
        })""",
        data,
    )
    return page.evaluate("document.getElementById('cgPricesText').textContent")


def _show_only_the_panel(page, *, shown: bool) -> None:
    """Put the panel alone on the page and count its status requests."""
    page.evaluate(
        """(shown) => {
            const holder = document.createElement('div');
            holder.id = 'holder';
            holder.style.display = shown ? '' : 'none';
            holder.append(document.getElementById('cgPanel'));
            document.body.replaceChildren(holder);
            window.stateCalls = 0;
            apiFetch = async (url) => {
                if (String(url).endsWith('/close-gap/state')) window.stateCalls += 1;
                return { ok: true, status: 200, json: async () => ({
                    success: true, available: true, state: { state: 'off' },
                    inner_buy: '0.000046',
                }) };
            };
        }""",
        shown,
    )
    page.wait_for_timeout(300)
    page.evaluate("window.stateCalls = 0")


def _set_shown(page, shown: bool) -> None:
    page.evaluate(
        "(s) => { document.getElementById('holder').style.display = s ? '' : 'none'; }",
        shown,
    )


def test_opening_the_panel_refreshes_it_at_once(page):
    _load(page)
    _show_only_the_panel(page, shown=False)

    for expected in (1, 2):  # every opening, not only the first
        _set_shown(page, True)
        page.wait_for_function(
            "(n) => window.stateCalls === n", arg=expected, timeout=2000
        )
        _set_shown(page, False)
        page.wait_for_timeout(200)


def test_panel_growing_while_open_does_not_refresh_it(page):
    _load(page)
    _show_only_the_panel(page, shown=True)

    page.evaluate("cgSetNote('A long note. '.repeat(200))")
    page.wait_for_timeout(300)

    assert page.evaluate("window.stateCalls") == 0


def test_long_prices_are_shortened(page):
    _load(page)

    text = _render(
        page,
        inner_buy="0.00004600123456789012345678901234",
        target_buy="0.00005123456789012345678901234567",
        inner_sell="0.0001629999999999999999999999999",
        target_sell="0.0001629999999999999999999999998",
        meet_point="0.00008659099256824345678901234567",
    )

    assert text == (
        "Best buy 0.0000460012 (target 0.0000512346)   "
        "Best sell 0.000163   Meet point 0.000086591"
    )


@pytest.mark.parametrize(
    ("price", "shown"),
    [
        ("0.000046", "0.000046"),
        ("0.00000000123456789", "0.00000000123457"),
        ("1234567.891", "1234568"),
        ("1200", "1200"),
        ("12.5", "12.5"),
    ],
)
def test_prices_of_any_size_stay_readable(page, price, shown):
    _load(page)

    assert _render(page, inner_buy=price) == f"Best buy {shown}"


def test_fill_price_in_the_paused_note_is_shortened(page):
    _load(page)
    _render(
        page,
        state={"state": "paused"},
        last_fill={"side": "buy", "price": "0.00004600123456789012345678901234"},
    )

    note = page.evaluate("document.getElementById('cgNote').textContent")
    assert note == "Paused by a buy fill at 0.0000460012. Resume or stop."
