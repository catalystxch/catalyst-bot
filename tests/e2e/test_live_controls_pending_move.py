"""Live Controls: an un-applied slider move survives the periodic refresh.

Live 2026-11-28 07:02: the Dynamic Base Spread slider was moved to 20%, a
status refresh reset it to the saved 25.8% before Apply was pressed, and
Apply then did nothing because the move was no longer marked as pending.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e


def _open_gui(page) -> None:
    gui = Path(__file__).resolve().parents[2] / "bot_gui.html"
    page.goto(gui.as_uri(), wait_until="domcontentloaded")


def _dashboard(base_bps: int, skew: float) -> dict:
    return {
        "settings": {
            "features": {},
            "spreads": {
                "base_spread_bps": base_bps,
                "min_spread_bps": 100,
                "max_spread_bps": 3000,
            },
            "inventory": {"skew_intensity": skew},
        },
        "performance": {"net_position": 0},
    }


def _sync_after_move(page, spread_bps: int, skew_raw: int, refresh: dict) -> dict:
    return page.evaluate(
        """([first, spread, skew, refresh]) => {
            lcSyncFromDashboard(first);
            const spreadSlider = document.getElementById('lcSpreadSlider');
            spreadSlider.value = spread;
            lcSpreadInput(spreadSlider);
            const skewSlider = document.getElementById('lcSkewSlider');
            skewSlider.value = skew;
            lcSkewInput(skewSlider);
            lcSyncFromDashboard(refresh);
            return {
                spread: parseInt(spreadSlider.value, 10),
                spreadDirty: _lcSpreadDirty,
                spreadApplied: _lcSpreadAppliedBps,
                skew: parseInt(skewSlider.value, 10),
                skewDirty: _lcSkewDirty,
            };
        }""",
        [_dashboard(2580, 0.5), spread_bps, skew_raw, refresh],
    )


def test_refresh_keeps_an_unapplied_slider_move(page):
    _open_gui(page)

    result = _sync_after_move(page, 2000, 80, _dashboard(2580, 0.5))

    assert result["spread"] == 2000
    assert result["spreadDirty"] is True
    assert result["spreadApplied"] == 2580
    assert result["skew"] == 80
    assert result["skewDirty"] is True


def test_refresh_matching_the_move_clears_pending(page):
    _open_gui(page)

    result = _sync_after_move(page, 2000, 80, _dashboard(2000, 0.8))

    assert result["spread"] == 2000
    assert result["spreadDirty"] is False
    assert result["skewDirty"] is False


def test_refresh_without_a_move_follows_the_saved_value(page):
    _open_gui(page)

    result = page.evaluate(
        """([first, refresh]) => {
            lcSyncFromDashboard(first);
            lcSyncFromDashboard(refresh);
            return parseInt(document.getElementById('lcSpreadSlider').value, 10);
        }""",
        [_dashboard(2580, 0.5), _dashboard(1500, 0.5)],
    )

    assert result == 1500
