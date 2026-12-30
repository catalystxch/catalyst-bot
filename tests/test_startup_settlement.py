"""Startup opens the app and settles unconfirmed state in the background.

Operator request 2026-11-19: an unconfirmed wallet action must not stop
CATalyst opening; only a genuinely running second CATalyst may, and its
diagnostics page must say so and offer to close it and restart.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from test_mutation_gate import _import_desktop_app_without_rewrapping_pytest_streams


@pytest.fixture
def desktop_app(monkeypatch):
    return _import_desktop_app_without_rewrapping_pytest_streams(monkeypatch)


@pytest.mark.parametrize(
    "authorization",
    [
        {
            "allowed": False,
            "reason_code": "UNRESOLVED_OPERATIONS",
            "failed_check": "unresolved_operations",
        },
        {
            "allowed": False,
            "reason_code": "INVALID_LINEAGE",
            "failed_check": "unresolved_operations",
        },
        {
            "allowed": False,
            "reason_code": "PUBLICATION_CLAIM_RECOVERY_REQUIRED",
            "failed_check": "publication_claims",
        },
        {
            "allowed": False,
            "reason_code": "RESERVATION_RECONCILIATION_REQUIRED",
            "failed_check": "reservations",
        },
    ],
)
def test_unconfirmed_state_opens_the_app(desktop_app, authorization):
    assert desktop_app._startup_can_settle_in_app(authorization) is True


@pytest.mark.parametrize(
    "authorization",
    [
        {"allowed": True},
        {
            "allowed": False,
            "reason_code": "DATABASE_RECOVERY_REQUIRED",
            "failed_check": "database_integrity",
        },
        {
            "allowed": False,
            "reason_code": "DATABASE_INTEGRITY_FAILED",
            "failed_check": "database_integrity",
        },
        {
            "allowed": False,
            "reason_code": "WALLET_IDENTITY_MISMATCH",
            "failed_check": "wallet_identity_freshness",
        },
        None,
    ],
)
def test_damage_and_wallet_identity_keep_diagnostics(desktop_app, authorization):
    assert desktop_app._startup_can_settle_in_app(authorization) is False


def test_live_lease_owner_keeps_diagnostics(desktop_app, monkeypatch):
    authorization = {
        "allowed": False,
        "reason_code": "LEASE_OWNED_BY_OTHER",
        "failed_check": "lease",
    }
    monkeypatch.setattr(desktop_app, "_lease_is_inactive_or_owner_dead", lambda: False)
    assert desktop_app._startup_can_settle_in_app(authorization) is False
    monkeypatch.setattr(desktop_app, "_lease_is_inactive_or_owner_dead", lambda: True)
    assert desktop_app._startup_can_settle_in_app(authorization) is True


def test_settlement_worker_retries_until_owned(desktop_app, monkeypatch):
    import api_server

    events = []
    authorizations = iter(
        [
            {
                "allowed": False,
                "reason_code": "UNRESOLVED_OPERATIONS",
                "failed_check": "unresolved_operations",
                "blocker_counts": {"operations": 1},
            },
            {"allowed": True, "reason_code": ""},
        ]
    )
    monkeypatch.setattr(desktop_app, "_STARTUP_SETTLEMENT_RETRY_SECONDS", 0)
    monkeypatch.setattr(
        desktop_app,
        "_initialize_startup_ownership",
        lambda **kwargs: events.append(("init", kwargs)) or next(authorizations),
    )
    monkeypatch.setattr(
        api_server,
        "_start_owned_runtime_services",
        lambda auth: events.append("services"),
    )
    monkeypatch.setattr(api_server, "bot", None)
    monkeypatch.setattr(api_server, "create_bot", lambda: events.append("create_bot"))
    api_server.begin_startup_settlement(
        {"reason_code": "UNRESOLVED_OPERATIONS", "blocker_counts": {"operations": 1}}
    )
    assert api_server.startup_settlement_active() is True
    assert api_server.startup_settlement_status()["pending_actions"] == 1

    desktop_app._startup_settlement_worker()

    assert api_server.startup_settlement_active() is False
    assert events == [
        ("init", {"initialize_storage": False}),
        ("init", {"initialize_storage": False}),
        "create_bot",
        "services",
    ]


def test_mutating_requests_explain_settlement(monkeypatch):
    import api_server

    api_server.begin_startup_settlement({"reason_code": "UNRESOLVED_OPERATIONS"})
    try:
        monkeypatch.setattr(
            api_server,
            "_ensure_mutation_runtime",
            lambda: pytest.fail("must not re-run startup recovery per request"),
        )
        client = api_server.app.test_client()
        response = client.post(
            "/api/bot/start",
            headers={
                api_server._LOCAL_API_TOKEN_HEADER: api_server._LOCAL_API_TOKEN,
                "Origin": "http://127.0.0.1:5000",
            },
            base_url="http://127.0.0.1:5000",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert response.status_code == 423, response.get_data(as_text=True)
        assert response.get_json()["reason"] == "STARTUP_CONFIRMING"
    finally:
        api_server.complete_startup_settlement({"allowed": True})


def _serve(handler):
    import read_only_diagnostics

    reservation = read_only_diagnostics.reserve_loopback_port(5000)
    server = reservation.into_http_server(handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, thread, reservation.port


def test_diagnostics_restart_requires_page_token_and_local_origin(tmp_path):
    import read_only_diagnostics

    calls = threading.Event()
    handler = read_only_diagnostics._handler(
        tmp_path / "missing.db", restart_callback=calls.set
    )
    server, thread, port = _serve(handler)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as page:
            body = page.read().decode("utf-8")
        marker = "const RESTART_TOKEN = '"
        token = body[body.index(marker) + len(marker) :].split("'", 1)[0]
        assert token and "CATALYST_RESTART" not in token

        def post(headers):
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/diagnostics/restart",
                data=b"",
                method="POST",
                headers=headers,
            )
            try:
                with urllib.request.urlopen(request, timeout=2) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code

        assert post({}) == 423
        assert post({"X-Catalyst-Restart-Token": "wrong"}) == 423
        assert (
            post({"X-Catalyst-Restart-Token": token, "Origin": "https://evil.example"})
            == 423
        )
        assert not calls.is_set()
        assert (
            post(
                {
                    "X-Catalyst-Restart-Token": token,
                    "Origin": f"http://127.0.0.1:{port}",
                }
            )
            == 202
        )
        assert calls.wait(2)
        assert post({"X-Catalyst-Restart-Token": token}) == 409
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_diagnostics_without_restart_callback_stays_read_only(tmp_path):
    import read_only_diagnostics

    server, thread, port = _serve(read_only_diagnostics._handler(tmp_path / "x.db"))
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as page:
            body = page.read().decode("utf-8")
        assert (
            "__CATALYST_RESTART_TOKEN__" not in body
            or "const RESTART_TOKEN = ''" in body
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/diagnostics/restart",
            data=b"",
            method="POST",
            headers={"X-Catalyst-Restart-Token": ""},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(request, timeout=2)
        assert exc_info.value.code == 423
        assert json.loads(exc_info.value.read())["reason"] == "DIAGNOSTICS_READ_ONLY"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_restart_only_closes_a_verified_live_catalyst(desktop_app, monkeypatch):
    import read_only_diagnostics

    events = []
    monkeypatch.setattr(
        desktop_app.os, "_exit", lambda code: events.append(("exit", code))
    )
    monkeypatch.setattr(desktop_app.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        desktop_app, "_terminate_process_tree", lambda pid: events.append(("kill", pid))
    )

    class Popen:
        def __init__(self, command, **kwargs):
            events.append(
                ("spawn", kwargs["env"].get("CATALYST_RESTARTED_FROM_DIAGNOSTICS"))
            )

    import subprocess

    monkeypatch.setattr(subprocess, "Popen", Popen)

    def status(alive):
        return {"lease": {"active": True, "owner_alive": alive, "owner_pid": 4242}}

    monkeypatch.setattr(
        read_only_diagnostics, "read_safety_status", lambda: status(True)
    )
    monkeypatch.setattr(desktop_app, "_process_is_catalyst", lambda pid: False)
    desktop_app._restart_catalyst_from_diagnostics()
    assert ("kill", 4242) not in events  # unrelated process is never killed

    events.clear()
    monkeypatch.setattr(desktop_app, "_process_is_catalyst", lambda pid: True)
    desktop_app._restart_catalyst_from_diagnostics()
    assert events == [("kill", 4242), ("spawn", "1"), ("exit", 0)]

    events.clear()
    monkeypatch.setattr(
        read_only_diagnostics, "read_safety_status", lambda: status(False)
    )
    desktop_app._restart_catalyst_from_diagnostics()
    assert events == [("spawn", "1"), ("exit", 0)]


def test_wallet_connection_is_allowed_while_settling(monkeypatch):
    """Live 2026-11-20: settlement needs the wallet, but connecting Sage was
    refused with mutation_gate_blocked, so nothing could ever settle."""
    import api_server

    api_server.begin_startup_settlement({"reason_code": "UNRESOLVED_OPERATIONS"})
    try:
        monkeypatch.setattr(
            api_server,
            "_ensure_mutation_runtime",
            lambda: pytest.fail("wallet setup must not need the mutation gate"),
        )
        monkeypatch.setitem(
            api_server.app.view_functions,
            "sage.api_sage_daemon_start",
            lambda: ({"success": True}, 200),
        )
        client = api_server.app.test_client()
        response = client.post(
            "/api/sage/daemon/start",
            headers={
                api_server._LOCAL_API_TOKEN_HEADER: api_server._LOCAL_API_TOKEN,
                "Origin": "http://127.0.0.1:5000",
            },
            base_url="http://127.0.0.1:5000",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert response.status_code == 200, response.get_data(as_text=True)
    finally:
        api_server.complete_startup_settlement({"allowed": True})


@pytest.mark.parametrize("settling", [True, False])
def test_stop_succeeds_while_no_bot_exists_yet(monkeypatch, settling):
    """Live 2026-12-29: Shut down failed with "Bot not initialised" because
    settlement had not created the bot, so the app could not be closed."""
    import api_server

    monkeypatch.setattr(api_server, "bot", None)
    if settling:
        api_server.begin_startup_settlement({"reason_code": "UNRESOLVED_OPERATIONS"})
    try:
        response = api_server.app.test_client().post(
            "/api/bot/stop",
            headers={
                api_server._LOCAL_API_TOKEN_HEADER: api_server._LOCAL_API_TOKEN,
                "Origin": "http://127.0.0.1:5000",
            },
            base_url="http://127.0.0.1:5000",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        if settling:
            assert response.status_code == 200, response.get_data(as_text=True)
            assert response.get_json() == {"status": "stopped", "bot_created": False}
        else:  # a bot missing for any other reason is still an error
            assert response.status_code == 500
    finally:
        api_server.complete_startup_settlement({"allowed": True})


def test_desktop_bridge_allows_wallet_setup_while_settling():
    import app_bridge

    calls = []

    class Api:
        _WALLET_SETUP_BOOTSTRAP_OPERATIONS = frozenset({"app_bridge:begin_startup"})

        @staticmethod
        def wallet_setup_bootstrap_allows(_op):
            return False

        @staticmethod
        def startup_settlement_active():
            return True

        @staticmethod
        def _ensure_mutation_runtime():
            raise AssertionError("must not re-run startup recovery")

    class Bridge:
        @app_bridge._mutation_guard("app_bridge:begin_startup")
        def begin(self):
            calls.append("begin")
            return {"success": True}

        @app_bridge._mutation_guard("app_bridge:start_bot")
        def start(self):
            calls.append("start")
            return {"success": True}

    bridge = Bridge()
    original = app_bridge._bridge_runtime_api
    app_bridge._bridge_runtime_api = lambda _self: Api
    try:
        assert bridge.begin() == {"success": True}
        refused = bridge.start()
    finally:
        app_bridge._bridge_runtime_api = original
    assert calls == ["begin"]
    assert refused["reason"] == "STARTUP_CONFIRMING"


def test_every_unreconciled_wallet_effect_gets_coin_prep_recovery(desktop_app):
    applies = desktop_app._coin_prep_recovery_applies
    assert applies("WALLET_EFFECT_CRASH_UNRESOLVED_UNRECONCILED")
    assert applies("WALLET_EFFECT_SUBMITTED_UNRECONCILED")
    assert applies("COIN_PREP_RECOVERY_REQUIRED")
    assert not applies("UNRESOLVED_OPERATIONS")
    assert not applies(None)


def test_unsent_cancel_recovery_runs_whatever_the_latch_label_says():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "desktop_app.py").read_text(
        encoding="utf-8"
    )
    start = text.index("recover_unsent_claimed_cancels_at_startup()")
    guard = text.rindex("if authorization.get(", 0, start)
    assert 'reason_code") == "UNRESOLVED_OPERATIONS"' not in text[guard:start]
    assert (
        "_resolve_cleared_startup_latch(_startup_database)"
        in text[start : start + 3000]
    )


def test_wallet_selection_while_settling_reports_startup_confirming(monkeypatch):
    """Live 2026-11-20: choosing the wallet while startup settled showed
    "Wallet mutation blocked by identity safety check"."""
    import api_server
    import mutation_gate
    import wallet

    monkeypatch.setattr(mutation_gate, "current_runtime", lambda: None)
    api_server.begin_startup_settlement({"reason_code": "LEASE_OWNED_BY_OTHER"})
    try:
        settling = wallet.validate_runtime_target_fingerprint(736588221)
    finally:
        api_server.complete_startup_settlement({"allowed": True})
    assert settling["success"] is False
    assert settling["reason"] == "STARTUP_CONFIRMING"

    idle = wallet.validate_runtime_target_fingerprint(736588221)
    assert idle["reason"] == "MUTATION_RUNTIME_NOT_INITIALIZED"


def test_wallet_picker_waits_and_retries_while_settling():
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "bot_gui.html").read_text(
        encoding="utf-8"
    )
    start = html.index("async function startupSelectFingerprint(")
    body = html[start : start + 6000]
    assert "result.reason === 'STARTUP_CONFIRMING'" in body
    assert (
        "setTimeout(() => startupSelectFingerprint(fingerprint, cardEl), 5000)" in body
    )
    assert "Finishing startup safety checks" in body


def test_startup_closes_cancels_overtaken_by_a_fill():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "desktop_app.py").read_text(
        encoding="utf-8"
    )
    start = text.index("recover_unsent_claimed_cancels_at_startup()")
    assert "resolve_cancel_superseded_by_terminal(" in text[start : start + 1500]


def test_startup_releases_a_latch_whose_cancel_an_earlier_start_settled():
    """Live 2026-11-23: a start settled the cancel, was restarted, and the
    next start found nothing new to settle, so it never released the latch
    that still named that cancel."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "desktop_app.py").read_text(
        encoding="utf-8"
    )
    start = text.index("recover_unsent_claimed_cancels_at_startup()")
    body = text[start : start + 2500]
    assert "latched_cancel = True" in body
    assert 'if recovered.get("recovered", 0) > 0 or latched_cancel:' in body
    assert "_recover_startup_publication_claims(" in body


def test_startup_settles_a_cancel_confirmed_while_the_bot_was_stopped():
    """Live 2026-11-24 00:55: a cancel sent at 23:32 confirmed on chain, but
    only the bot loop could record that, and the loop could not start while
    the cancel held the latch."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "desktop_app.py").read_text(
        encoding="utf-8"
    )
    start = text.index("recover_unsent_claimed_cancels_at_startup()")
    body = text[start : start + 3500]
    settle = body.index("_OM._settle_submitted_cancel(")
    assert "wait=False" in body[settle : settle + 200]
    assert settle < body.index("_resolve_cleared_startup_latch(_startup_database)")
