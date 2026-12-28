"""A bot that stops itself must say so.

Live 2026-12-27: a safety stop left 103 offers unmanaged while the app showed
only "Stopped" and an ordinary "Bot loop stopped" log line.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api_server

ALERT_ID = "bot_safety_stopped"


@pytest.fixture
def server(monkeypatch):
    calls = []
    logged = []
    bot = SimpleNamespace(
        running=True,
        is_running=lambda: bot.running,
        stop=lambda wait=True: calls.append("stop"),
        can_defer_mutation_safety_stop=lambda _reason: True,
    )
    store = api_server.AlertStore()
    set_alert = store.set_alert

    def record_alert(*args, **kwargs):
        calls.append("alert")
        set_alert(*args, **kwargs)

    monkeypatch.setattr(store, "set_alert", record_alert)
    monkeypatch.setattr(api_server, "bot", bot)
    monkeypatch.setattr(api_server, "alerts", store)
    monkeypatch.setattr(api_server, "slog", lambda *_a, **_k: None)
    monkeypatch.setattr(api_server, "log_event", lambda *a, **_k: logged.append(a))
    return SimpleNamespace(bot=bot, calls=calls, logged=logged, alerts=store)


def test_safety_stop_raises_an_error_alert_after_stopping(server):
    api_server._mutation_stop_handler("HEARTBEAT_FAILED")

    assert server.calls == ["stop", "alert"]
    (alert,) = server.alerts.get_active()
    assert alert["id"] == ALERT_ID
    assert alert["severity"] == "error"  # the level that reaches Windows
    assert "could not save its safety check" in alert["message"]
    assert "offers are still live" in alert["message"]
    assert "Close and reopen CATalyst" in alert["message"]
    assert alert["action"] == "view_logs"
    assert alert["action_label"]


def test_safety_stop_is_an_error_in_the_log(server):
    api_server._mutation_stop_handler("HEARTBEAT_FAILED")

    ((severity, event_type, message),) = server.logged
    assert (severity, event_type) == ("error", ALERT_ID)
    assert "stopped itself" in message


def test_other_reasons_are_described(server):
    api_server._mutation_stop_handler("WALLET_IDENTITY_MISMATCH")

    (alert,) = server.alerts.get_active()
    assert "Active wallet identity does not match" in alert["message"]


def test_a_failing_log_does_not_lose_the_alert(server, monkeypatch):
    def locked(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(api_server, "log_event", locked)
    api_server._mutation_stop_handler("HEARTBEAT_FAILED")

    assert len(server.alerts.get_active()) == 1


@pytest.mark.parametrize(
    ("running", "reason"),
    [
        (False, "HEARTBEAT_FAILED"),  # nothing was trading
        (True, "UNRESOLVED_OPERATIONS"),  # deferred: the bot keeps running
        (True, "MUTATION_SHUTTING_DOWN"),  # the user closed the app
    ],
)
def test_no_alert_when_the_bot_did_not_stop_itself(server, running, reason):
    server.bot.running = running
    api_server._mutation_stop_handler(reason)

    assert server.alerts.get_active() == []
    assert server.logged == []


def test_starting_again_clears_the_alert():
    source = (Path(api_server.__file__).parent / "blueprints" / "bot.py").read_text(
        encoding="utf-8"
    )
    started = source.index('server.events.emit("bot_control", {"action": "started"})')
    assert (
        "server.alerts.clear(server.SAFETY_STOP_ALERT_ID)"
        in source[started - 200 : started]
    )
