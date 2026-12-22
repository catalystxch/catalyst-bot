"""Close the Gap: Stop must work while the bot is stopped.

Live 2026-12-22: a run paused on 11 Dec could not be stopped before starting
the bot. The Live Controls panel ignores every click while the bot is stopped,
so Stop looked usable but did nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e


def _open_panel(page, *, running: bool, state: str) -> None:
    gui = Path(__file__).resolve().parents[2] / "bot_gui.html"
    page.goto(gui.as_uri(), wait_until="domcontentloaded")
    page.evaluate(
        """([running, state]) => {
            // Show the panel alone; the page around it needs a live server.
            const panel = document.getElementById('liveControls');
            document.body.replaceChildren(panel);
            window.clicked = [];
            for (const id of ['cgStartBtn', 'cgResumeBtn', 'cgStopBtn', 'lcSpreadApplyBtn']) {
                const old = document.getElementById(id);
                const btn = old.cloneNode(true);  // drops the listeners that call the server
                btn.removeAttribute('onclick');
                btn.addEventListener('click', () => window.clicked.push(id));
                old.replaceWith(btn);
            }
            lcUpdateState(running);
            cgRender({
                success: true,
                available: running,
                reason: running ? null : 'BOT_NOT_RUNNING',
                state: { state },
            });
        }""",
        [running, state],
    )


def _click(page, element_id: str) -> None:
    """A real mouse click at the button's centre, as the user would make it."""
    button = page.locator(f"#{element_id}")
    button.scroll_into_view_if_needed()
    box = button.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def test_stop_works_while_the_bot_is_stopped(page):
    _open_panel(page, running=False, state="paused")

    _click(page, "cgStopBtn")

    assert page.evaluate("window.clicked") == ["cgStopBtn"]


def test_other_controls_stay_off_while_the_bot_is_stopped(page):
    _open_panel(page, running=False, state="paused")

    for element_id in ("cgStartBtn", "cgResumeBtn", "lcSpreadApplyBtn"):
        _click(page, element_id)

    assert page.evaluate("window.clicked") == []
    # Resume looks as unusable as it is.
    assert page.locator("#cgResumeBtn").is_disabled()


def test_stop_and_resume_work_while_the_bot_runs(page):
    _open_panel(page, running=True, state="paused")

    _click(page, "cgResumeBtn")
    _click(page, "cgStopBtn")

    assert page.evaluate("window.clicked") == ["cgResumeBtn", "cgStopBtn"]


def test_stop_is_off_when_there_is_nothing_to_stop(page):
    _open_panel(page, running=False, state="off")

    _click(page, "cgStopBtn")

    assert page.evaluate("window.clicked") == []
