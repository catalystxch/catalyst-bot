"""Restart Sage: safety refusals, the stop/start/ready sequence, and timeouts.

Sage itself is never touched: the process, the RPC identity read and the
mutation gate are all faked at the ``sage_restart`` module boundary.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import mutation_gate
import sage_node
import sage_restart
import wallet

from sage_restart_fakes import FINGERPRINT, _FakeClock, install_harness, run_restart

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def harness(monkeypatch, tmp_path):
    return install_harness(
        monkeypatch,
        tmp_path,
        sage_restart=sage_restart,
        sage_node=sage_node,
        wallet=wallet,
        mutation_gate=mutation_gate,
    )


def _restart(harness, **kwargs):
    return run_restart(sage_restart, harness, **kwargs)


def _touched_sage(harness):
    return [e for e in harness.sage.events if e[0] in {"taskkill", "launch"}]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_refused_while_bot_running(harness):
    result = _restart(harness, bot=SimpleNamespace(is_running=lambda: True))

    assert result["success"] is False
    assert result["error"] == "bot_running"
    assert "Stop the bot first" in result["message"]
    assert _touched_sage(harness) == []
    assert harness.gate.calls == []
    assert sage_restart.get_status()["phase"] == "refused"


def test_refused_with_latched_in_flight_effect(harness):
    harness.snapshot["latch"] = {
        "state": "tripped",
        "reason_code": "CANCEL_UNKNOWN",
        "blocking_operation_ids_json": '["op-1"]',
    }

    result = _restart(harness)

    assert result["success"] is False
    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "SAFETY_LATCH_TRIPPED"
    assert _touched_sage(harness) == []
    assert harness.gate.calls == []


def test_refused_with_unresolved_journal_operation(harness):
    harness.snapshot["unresolved"] = [{"operation_id": "op-2", "blocks_mutation": 1}]

    result = _restart(harness)

    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "UNRESOLVED_OPERATIONS"
    assert _touched_sage(harness) == []


def test_refused_while_startup_settlement_confirms_effects(harness):
    result = _restart(harness, settlement_active=lambda: True)

    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "STARTUP_CONFIRMING"
    assert _touched_sage(harness) == []


def test_refused_when_safety_state_cannot_be_read(harness, monkeypatch):
    def boom(read_only=False):
        raise RuntimeError("db locked")

    monkeypatch.setattr(
        sage_restart.database, "get_mutation_authorization_snapshot", boom
    )

    result = _restart(harness)

    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "SAFETY_STATE_UNAVAILABLE"
    assert _touched_sage(harness) == []


def test_refused_when_gate_is_closed(harness):
    harness.gate.enter_reason = "LEASE_OWNED_BY_OTHER"

    result = _restart(harness)

    assert result["error"] == "mutation_gate_blocked"
    assert result["reason"] == "LEASE_OWNED_BY_OTHER"
    assert _touched_sage(harness) == []


def test_refused_when_another_mutation_does_not_drain(harness):
    harness.gate.exclusive_reason = "MUTATION_EXCLUSION_TIMEOUT"

    result = _restart(harness)

    assert result["error"] == "wallet_action_in_flight"
    assert _touched_sage(harness) == []
    # The permit taken for the check is always given back.
    assert harness.gate.calls[-1] == ("exit", "permit-1")
    assert harness.gate.active == set()


def test_refused_without_selected_wallet(harness, monkeypatch):
    monkeypatch.setattr(sage_node, "_selected_fingerprint", None)

    result = _restart(harness)

    assert result["error"] == "no_wallet_selected"
    assert _touched_sage(harness) == []


def test_never_closes_sage_it_cannot_reopen(harness, monkeypatch):
    monkeypatch.setenv("SAGE_EXE_PATH", "")
    monkeypatch.setattr(sage_node, "_detect_sage_exe_path", lambda: None)

    result = _restart(harness)

    assert result["error"] == "sage_exe_not_found"
    assert _touched_sage(harness) == []
    assert harness.sage.running is True


def test_second_restart_while_one_runs_is_refused(harness):
    assert sage_restart._restart_lock.acquire(blocking=False)
    try:
        result = _restart(harness)
    finally:
        sage_restart._restart_lock.release()

    assert result["error"] == "restart_in_progress"
    assert _touched_sage(harness) == []


# ---------------------------------------------------------------------------
# Successful sequence
# ---------------------------------------------------------------------------


def test_successful_stop_start_sequence(harness):
    on_success = []

    result = _restart(harness, on_success=lambda: on_success.append(True))

    assert result["success"] is True
    assert result["fingerprint"] == FINGERPRINT
    assert harness.sage.events == [
        ("taskkill", ("taskkill", "/IM", "sage-tauri.exe", "/T")),
        ("launch", harness.exe),
    ]
    # Gate: one permit, made exclusive before Sage is closed, released after.
    assert harness.gate.calls == [
        ("enter", "sage:restart"),
        ("exclusive", "permit-1", "sage:restart"),
        ("exit", "permit-1"),
    ]
    # Sage came back on the same key, so no sign-in was needed.
    assert harness.logins == []
    assert on_success == [True]
    assert sage_node._sage_startup_phase == "ready"
    status = sage_restart.get_status()
    assert status["phase"] == "done"
    assert status["in_progress"] is False
    assert status["success"] is True


def test_forces_close_when_sage_ignores_graceful_close(harness):
    harness.sage.exits_on_graceful = False

    result = _restart(harness)

    assert result["success"] is True
    kills = [e[1] for e in harness.sage.events if e[0] == "taskkill"]
    assert kills == [
        ("taskkill", "/IM", "sage-tauri.exe", "/T"),
        ("taskkill", "/IM", "sage-tauri.exe", "/T", "/F"),
    ]


def test_signs_back_in_when_sage_returns_on_another_key(harness):
    harness.sage.identity_fingerprint = 999

    result = _restart(harness)

    assert result["success"] is True
    assert harness.logins == [FINGERPRINT]
    # Sign-in happens after the exclusive permit is released (it takes its own).
    assert harness.gate.calls[-1] == ("exit", "permit-1")


def test_restart_never_calls_wallet_effects(harness, monkeypatch):
    def forbidden(*_a, **_k):
        raise AssertionError("restart must not submit, cancel or retry anything")

    for name in (
        "cancel_offer",
        "create_offer",
        "sage_delete_offer",
        "sage_delete_offers_batch",
        "create_transaction_rpc",
    ):
        if hasattr(wallet, name):
            monkeypatch.setattr(wallet, name, forbidden)

    assert _restart(harness)["success"] is True


# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------


def test_rpc_ready_wait_times_out_cleanly(harness):
    harness.sage.rpc_ready_after_s = 10_000

    result = _restart(harness, ready_timeout_s=12.0)

    assert result["success"] is False
    assert result["error"] == "sage_rpc_timeout"
    assert "did not answer within 12 seconds" in result["message"]
    assert "refused" not in result
    # Bounded wait: never slept past the deadline.
    assert harness.clock.now <= 6.0 + 12.0 + 1.0
    assert harness.gate.calls[-1] == ("exit", "permit-1")
    assert harness.gate.active == set()
    # No sticky "error": the pre-restart phase is back, so reopening Sage by
    # hand recovers on its own (status reports an unreachable "ready" live).
    assert sage_node._sage_startup_phase == "ready"
    assert sage_restart._phase_before_restart is None
    status = sage_restart.get_status()
    assert status["phase"] == "failed"
    assert status["in_progress"] is False
    # The lock is free again for a retry.
    assert sage_restart._restart_lock.acquire(blocking=False)
    sage_restart._restart_lock.release()


def test_stop_timeout_leaves_sage_alone_and_reports(harness, monkeypatch):
    # Sage ignores both the polite and the forced close.
    def stubborn(cmd, **_k):
        if cmd[0] == "tasklist":
            return SimpleNamespace(returncode=0, stdout="sage-tauri.exe 1", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(sage_restart.subprocess, "run", stubborn)

    result = _restart(harness, stop_timeout_s=8.0, graceful_stop_s=3.0)

    assert result["error"] == "sage_stop_timeout"
    assert not any(e[0] == "launch" for e in harness.sage.events)
    assert harness.gate.active == set()


def test_wait_for_rpc_ready_returns_identity(monkeypatch):
    clock = _FakeClock()
    answers = iter(
        [{"success": False}, {"success": False}, {"success": True, "fingerprint": 7}]
    )
    monkeypatch.setattr(wallet, "get_wallet_identity", lambda: next(answers))

    identity = sage_restart.wait_for_rpc_ready(
        timeout_s=30, poll_interval_s=2, sleep=clock.sleep, monotonic=clock.monotonic
    )

    assert identity["fingerprint"] == 7
    assert clock.sleeps == [2, 2]


# ---------------------------------------------------------------------------
# Real durable state, route and bridge wiring
# ---------------------------------------------------------------------------


def test_fresh_database_reports_no_in_flight_effect():
    import database

    database.init_database()
    assert sage_restart.wallet_effect_in_flight() is None


def test_route_refuses_while_bot_running(monkeypatch):
    import api_server

    monkeypatch.setattr(api_server, "bot", SimpleNamespace(is_running=lambda: True))
    monkeypatch.setenv("WALLET_TYPE", "sage")
    entered = []
    monkeypatch.setattr(
        api_server.mutation_gate,
        "enter_mutation",
        lambda op: entered.append(op) or "permit",
    )
    client = api_server.app.test_client()

    resp = client.post(
        "/api/sage/restart",
        json={},
        headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )

    assert resp.status_code == 409
    body = resp.get_json()
    assert body["success"] is False
    assert body["refused"] is True
    assert body["error"] == "bot_running"
    assert "Stop the bot first" in body["message"]
    # Control endpoint: before_request takes no generic permit for it.
    assert entered == []


def test_route_requires_local_token():
    import api_server

    client = api_server.app.test_client()
    resp = client.post(
        "/api/sage/restart", json={}, environ_base={"REMOTE_ADDR": "127.0.0.1"}
    )
    assert resp.status_code == 401


def test_restart_status_route_reports_plain_words():
    import api_server

    sage_restart._set_status("waiting_rpc", in_progress=True)
    try:
        client = api_server.app.test_client()
        unauthenticated = client.get(
            "/api/sage/restart-status", environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        assert unauthenticated.status_code == 401
        resp = client.get(
            "/api/sage/restart-status",
            headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        body = resp.get_json()
        assert body["phase"] == "waiting_rpc"
        assert body["message"] == "Waiting for Sage to answer..."
        assert body["in_progress"] is True
    finally:
        sage_restart._set_status("idle", in_progress=False, success=None)


def test_bridge_restart_maps_to_route(monkeypatch):
    import api_server
    import app_bridge

    monkeypatch.setattr(api_server, "bot", SimpleNamespace(is_running=lambda: True))
    monkeypatch.setenv("WALLET_TYPE", "sage")

    result = app_bridge.AppBridge.restart_sage(SimpleNamespace())

    assert result["success"] is False
    assert result["error"] == "bot_running"
    assert "restart_sage" in app_bridge._APP_BRIDGE_CONTROL_METHODS
    assert "get_sage_restart_status" in app_bridge._APP_BRIDGE_READ_ONLY_METHODS


def test_gui_restart_button_uses_data_action_and_confirm():
    source = (ROOT / "bot_gui.html").read_text(encoding="utf-8")

    assert 'id="restartSageBtn"' in source
    assert 'data-action="restart-sage"' in source
    assert "closest('[data-action=\"restart-sage\"]')" in source
    assert "title: 'Restart Sage?'" in source
    assert "apiFetch(API_URL + '/sage/restart'" in source
    assert "return 'get_sage_restart_status'" in source
    assert 'id="sageNotRespondingHint"' in source
    assert "Restart Sage Manually" not in source


def test_route_restarts_mocked_sage_end_to_end(harness, monkeypatch):
    import api_server

    monkeypatch.setattr(api_server, "bot", SimpleNamespace(is_running=lambda: False))
    monkeypatch.setattr(api_server, "_ensure_mutation_runtime", lambda: None)
    monkeypatch.setattr(api_server, "startup_settlement_active", lambda: False)
    cleared = []
    monkeypatch.setattr(
        api_server, "clear_balance_snapshot", lambda: cleared.append(True)
    )
    # Route uses real-time defaults; make the fake RPC answer at once.
    harness.sage.rpc_ready_after_s = 0
    harness.sage.launched_at = 0
    client = api_server.app.test_client()

    resp = client.post(
        "/api/sage/restart",
        json={},
        headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body == {
        "success": True,
        "message": "Sage restarted and is answering again.",
    }
    assert [e[0] for e in harness.sage.events] == ["taskkill", "launch"]
    assert cleared == [True]
    assert harness.gate.active == set()


@pytest.mark.skipif(not hasattr(__import__("os"), "WNOHANG"), reason="POSIX only")
def test_pid_alive_reaps_an_exited_child_instead_of_seeing_a_zombie():
    import subprocess
    import sys as _sys
    import time as _time

    proc = subprocess.Popen([_sys.executable, "-c", "pass"])
    pid = proc.pid
    deadline = _time.monotonic() + 10
    while sage_restart._pid_alive(pid) and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert sage_restart._pid_alive(pid) is False


def test_pid_alive_is_true_for_a_running_process():
    import os as _os

    assert sage_restart._pid_alive(_os.getpid()) is True
