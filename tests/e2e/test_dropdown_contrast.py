"""Every dropdown must be readable, both closed and opened.

Live 2026-12-27: the Close the Gap duration list opened as white text on the
browser's default white, because the options inherited the near-white text of
the closed box but had no background of their own.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

MIN_CONTRAST = 4.5  # WCAG AA

# Composites colours over what is really painted behind them: the page theme
# for a closed box, the browser's own white for an opened list.
_CONTRASTS = """() => {
    const ctx = Object.assign(document.createElement('canvas'), {
        width: 1, height: 1,
    }).getContext('2d', { willReadFrequently: true });
    const paint = (colours) => {
        ctx.clearRect(0, 0, 1, 1);
        for (const c of colours) { ctx.fillStyle = c; ctx.fillRect(0, 0, 1, 1); }
        return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3);
    };
    const luminance = (rgb) => {
        const [r, g, b] = rgb.map((v) => {
            v /= 255;
            return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
        });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const contrast = (text, layers) => {
        const a = luminance(paint(layers));
        const b = luminance(paint([...layers, text]));
        return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    };
    const page = getComputedStyle(document.documentElement)
        .getPropertyValue('--bg-app').trim();
    const result = {};
    for (const select of document.querySelectorAll('select')) {
        const option = select.options[0] || select.appendChild(new Option('x'));
        const box = getComputedStyle(select);
        const item = getComputedStyle(option);
        result[select.id] = {
            closed: contrast(box.color, [page, box.backgroundColor]),
            opened: contrast(
                item.color, ['#fff', box.backgroundColor, item.backgroundColor]
            ),
        };
    }
    return result;
}"""


def _contrasts(page, theme: str) -> dict:
    gui = Path(__file__).resolve().parents[2] / "bot_gui.html"
    page.goto(gui.as_uri(), wait_until="domcontentloaded")
    page.evaluate(
        "(t) => document.documentElement.setAttribute('data-theme', t)", theme
    )
    return page.evaluate(_CONTRASTS)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_opened_lists_are_readable(page, theme):
    ratios = _contrasts(page, theme)

    assert "cgDuration" in ratios
    unreadable = {
        k: v["opened"] for k, v in ratios.items() if v["opened"] < MIN_CONTRAST
    }
    assert unreadable == {}


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_closed_duration_box_is_readable(page, theme):
    assert _contrasts(page, theme)["cgDuration"]["closed"] >= MIN_CONTRAST
