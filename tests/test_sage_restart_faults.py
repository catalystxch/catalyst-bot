"""Fault injection for Restart Sage against the real mutation gate and latch.

``test_sage_restart.py`` checks the happy path and refusals with a fake gate.
This file tries to break the restart: a real ``MutationGate`` with a real
SQLite latch, guarded mutations racing the restart, the bot starting mid-way,
exceptions in every external step, and an unreadable process list.
"""

from __future__ import annotations

import hashlib
import os
import threading
from types import SimpleNamespace

import pytest

import database
import mutation_gate
import sage_node
import sage_restart
import wallet

from sage_restart_fakes import install_harness, run_restart

REAL_SNAPSHOT = database.get_mutation_authorization_snapshot
REAL_DELEGATIONS = database.count_live_worker_delegations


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


def _restart(h, **kwargs):
    return run_restart(sage_restart, h, **kwargs)


WALLET_HASH = hashlib.sha256(b"restart-wallet").hexdigest()


@pytest.fixture
def real_gate(harness, tmp_path, monkeypatch):
    """Swap the fake gate for a real runtime on an isolated database."""
    original_path = database.DB_PATH
    original_initialized = database._db_initialized_path
    mutation_gate.shutdown_runtime()
    database.close_connection()
    database.DB_PATH = str(tmp_path / "restart-gate.db")
    database._db_initialized_path = ""
    database.init_database()
    monkeypatch.setattr(database, "get_mutation_authorization_snapshot", REAL_SNAPSHOT)
    monkeypatch.setattr(database, "count_live_worker_delegations", REAL_DELEGATIONS)
    monkeypatch.setattr(sage_restart, "mutation_gate", mutation_gate)
    monkeypatch.setattr(sage_restart, "_EXCLUSIVE_WAIT_S", 0.3)
    runtime = mutation_gate.initialize(
        wallet_fingerprint_hash=WALLET_HASH,
        network="mainnet",
        owner_pid=os.getpid(),
        start_heartbeat=False,
    )
    assert runtime.status().allowed, runtime.status()
    try:
        yield runtime
    finally:
        mutation_gate.shutdown_runtime()
        database.close_connection()
        database.DB_PATH = original_path
        database._db_initialized_path = original_initialized


def _touched(h):
    return [e[0] for e in h.sage.events]


# ---------------------------------------------------------------------------
# Real gate
# ---------------------------------------------------------------------------


def test_real_gate_fences_other_mutations_while_sage_is_down(harness, real_gate):
    blocked = []
    original_launch = harness.sage.launch

    def launch_and_probe(exe):
        # Sage is closed right now. A cancel (or bot start) must not get in.
        try:
            permit = mutation_gate.enter_mutation("api:offers.api_cancel_offer")
        except mutation_gate.MutationBlocked as exc:
            blocked.append(exc.reason_code)
        else:
            mutation_gate.exit_mutation(permit)
            blocked.append("ALLOWED")
        return original_launch(exe)

    harness.sage.launch = launch_and_probe
    sage_node._launch_sage_exe = launch_and_probe

    result = _restart(harness)

    assert result["success"] is True
    assert blocked == ["MUTATION_SHUTTING_DOWN"]
    # Fence lifted afterwards: normal mutations work again and nothing leaked.
    assert real_gate.active_mutation_count() == 0
    permit = mutation_gate.enter_mutation("api:offers.api_cancel_offer")
    assert mutation_gate.exit_mutation(permit) is True


def test_real_gate_in_flight_mutation_refuses_restart(harness, real_gate):
    in_flight = mutation_gate.enter_mutation("wallet:sage_delete_offer")
    try:
        result = _restart(harness)

        assert result["success"] is False
        assert result["error"] == "wallet_action_in_flight"
        assert result["reason"] == "MUTATION_EXCLUSION_TIMEOUT"
        assert _touched(harness) == []
        # The in-flight action keeps its permit; only the restart's was dropped.
        assert real_gate.active_mutation_count() == 1
    finally:
        assert mutation_gate.exit_mutation(in_flight) is True
    # No stale exclusive fence left behind.
    permit = mutation_gate.enter_mutation("api:offers.api_cancel_offer")
    mutation_gate.exit_mutation(permit)


def test_real_tripped_latch_refuses_and_takes_no_permit(harness, real_gate):
    database.trip_runtime_safety_latch(
        reason_code="CANCEL_UNKNOWN",
        blocking_operation_ids=["op-restart-1"],
        wallet_fingerprint_hash=WALLET_HASH,
        network="mainnet",
    )

    result = _restart(harness)

    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "SAFETY_LATCH_TRIPPED"
    assert _touched(harness) == []
    assert real_gate.active_mutation_count() == 0


def test_bot_started_between_checks_is_caught_under_the_fence(harness, real_gate):
    answers = iter([False, True])
    bot = SimpleNamespace(is_running=lambda: next(answers, True))

    result = _restart(harness, bot=bot)

    assert result["error"] == "bot_running"
    assert _touched(harness) == []
    assert real_gate.active_mutation_count() == 0


# ---------------------------------------------------------------------------
# Exceptions and unreadable state
# ---------------------------------------------------------------------------


def test_launch_exception_releases_permit_and_lock(harness, real_gate, monkeypatch):
    def explode(_exe):
        raise OSError("access denied")

    monkeypatch.setattr(sage_node, "_launch_sage_exe", explode)

    result = _restart(harness)

    assert result["success"] is False
    assert result["error"] == "restart_failed"
    assert "access denied" not in result["message"]
    assert sage_node._sage_startup_phase == "ready"
    assert sage_restart._phase_before_restart is None
    assert real_gate.active_mutation_count() == 0
    status = sage_restart.get_status()
    assert status["phase"] == "failed" and status["in_progress"] is False
    assert sage_restart._restart_lock.acquire(blocking=False)
    sage_restart._restart_lock.release()


def test_identity_read_raising_every_poll_times_out_cleanly(harness, monkeypatch):
    def broken():
        raise ConnectionError("rpc reset")

    monkeypatch.setattr(wallet, "get_wallet_identity", broken)

    result = _restart(harness, ready_timeout_s=5.0)

    assert result["error"] == "sage_rpc_timeout"
    assert harness.gate.active == set()


def test_unreadable_process_list_is_never_taken_as_closed(harness, monkeypatch):
    """A failing tasklist must not let the restart launch over a hung Sage."""

    def tasklist_broken(cmd, **_k):
        if cmd[0] == "tasklist":
            raise TimeoutError("tasklist hung")
        harness.sage.events.append(("taskkill", tuple(cmd)))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sage_restart.subprocess, "run", tasklist_broken)

    result = _restart(harness, stop_timeout_s=8.0, graceful_stop_s=3.0)

    assert result["error"] == "sage_stop_timeout"
    assert "launch" not in _touched(harness)
    assert harness.gate.active == set()


def test_tasklist_nonzero_exit_is_unknown_not_closed():
    def failing(cmd, **_k):
        return SimpleNamespace(returncode=1, stdout="", stderr="ERROR")

    assert sage_restart.windows_sage_running(failing) is None


def test_tasklist_reports_running_and_closed():
    running = sage_restart.windows_sage_running(
        lambda cmd, **_k: SimpleNamespace(
            returncode=0, stdout="sage-tauri.exe  42 Console 1 9 K", stderr=""
        )
    )
    closed = sage_restart.windows_sage_running(
        lambda cmd, **_k: SimpleNamespace(
            returncode=0,
            stdout="INFO: No tasks are running which match the specified criteria.",
            stderr="",
        )
    )
    assert (running, closed) == (True, False)


@pytest.mark.parametrize("value", ["0123", "-1", "0", "１２３", "12a", "", None, 0])
def test_malformed_selected_fingerprint_is_refused(harness, monkeypatch, value):
    monkeypatch.setattr(sage_node, "_selected_fingerprint", value)

    result = _restart(harness)

    assert result["error"] == "no_wallet_selected"
    assert _touched(harness) == []


def test_identity_validation_raising_refuses(harness, monkeypatch):
    def explode(_fp):
        raise RuntimeError("binding store unavailable")

    monkeypatch.setattr(wallet, "validate_runtime_target_fingerprint", explode)

    result = _restart(harness)

    assert result["error"] == "wallet_identity_blocked"
    assert _touched(harness) == []


def test_sign_in_failure_after_restart_is_reported(harness, monkeypatch):
    harness.sage.identity_fingerprint = 999
    monkeypatch.setattr(sage_node, "_log_in_fingerprint", lambda fp, **_k: False)

    result = _restart(harness)

    assert result["error"] == "sage_login_failed"
    # Sage answers on the wrong key: ask for the wallet, never claim "ready".
    assert sage_node._sage_startup_phase == "waiting_fingerprint"


def test_sign_in_that_lands_on_wrong_key_is_reported(harness, monkeypatch):
    harness.sage.identity_fingerprint = 999
    # Login "succeeds" but Sage stays on the other key.
    monkeypatch.setattr(sage_node, "_log_in_fingerprint", lambda fp, **_k: True)

    result = _restart(harness)

    assert result["error"] == "sage_login_failed"


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


def test_concurrent_restart_requests_run_once(harness, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original_launch = harness.sage.launch
    harness.sage.rpc_ready_after_s = 0  # this restart runs on real time

    def slow_launch(exe):
        entered.set()
        assert release.wait(5)
        return original_launch(exe)

    monkeypatch.setattr(sage_node, "_launch_sage_exe", slow_launch)
    results = {}

    def first():
        results["first"] = sage_restart.restart_sage(
            bot=SimpleNamespace(is_running=lambda: False),
            ready_timeout_s=5.0,
            poll_interval_s=0.01,
        )

    worker = threading.Thread(target=first)
    worker.start()
    assert entered.wait(5)
    progress = sage_restart.get_status()
    results["second"] = _restart(harness)
    release.set()
    worker.join(10)

    assert progress["phase"] == "starting" and progress["in_progress"] is True
    assert results["second"]["error"] == "restart_in_progress"
    assert results["first"]["success"] is True
    assert [e for e in _touched(harness) if e == "launch"] == ["launch"]


def test_route_hides_unexpected_exception_details(harness, monkeypatch):
    import api_server

    def explode(**_kwargs):
        raise RuntimeError(r"C:\secret\path traceback")

    monkeypatch.setattr(sage_restart, "restart_sage", explode)
    client = api_server.app.test_client()

    resp = client.post(
        "/api/sage/restart",
        json={},
        headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )

    assert resp.status_code >= 500
    assert "secret" not in resp.get_data(as_text=True)


def test_failed_restart_then_manual_reopen_recovers_status(harness, monkeypatch):
    """After a failed restart, reopening Sage by hand must not stay "error"."""
    harness.sage.rpc_ready_after_s = 10_000

    assert _restart(harness, ready_timeout_s=5.0)["error"] == "sage_rpc_timeout"
    assert sage_node._sage_startup_phase == "ready"

    # Operator reopens Sage; the status path reports it from live reachability.
    monkeypatch.setenv("WALLET_TYPE", "sage")
    monkeypatch.setattr(
        wallet,
        "get_wallet_sync_status",
        lambda: {"reachable": True, "sync_state": "synced", "synced": True},
    )
    monkeypatch.setattr(
        wallet, "get_wallets", lambda: {"success": True, "wallets": [{"id": 1}]}
    )
    assert sage_node.get_startup_status()["phase"] == "ready"


def test_refused_restart_leaves_startup_phase_alone(harness):
    result = _restart(harness, bot=SimpleNamespace(is_running=lambda: True))

    assert result["error"] == "bot_running"
    assert sage_node._sage_startup_phase == "ready"
    assert sage_restart._phase_before_restart is None


# ---------------------------------------------------------------------------
# Out-of-process wallet work (Coin Prep worker)
# ---------------------------------------------------------------------------


def test_live_worker_delegation_refuses_restart(harness, real_gate):
    """A Coin Prep worker holds a delegation, not an in-process permit."""
    real_gate.acquire()
    real_gate.issue_worker_delegation(
        operation_id="coin-prep:restart-test",
        purpose="coin_prep",
        worker_id="worker-1",
        ttl_seconds=60,
    )
    assert real_gate.active_mutation_count() == 0  # the fence cannot see it

    result = _restart(harness)

    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "WORKER_DELEGATION_ACTIVE"
    assert _touched(harness) == []


def test_running_coin_prep_worker_refuses_restart(harness):
    result = _restart(harness, worker_active=lambda: True)

    assert result["error"] == "wallet_action_in_flight"
    assert result["reason"] == "COIN_PREP_RUNNING"
    assert "Coin Prep" in result["message"]
    assert _touched(harness) == []


def test_worker_check_raising_refuses(harness):
    def explode():
        raise RuntimeError("poll failed")

    result = _restart(harness, worker_active=explode)

    assert result["reason"] == "COIN_PREP_RUNNING"
    assert _touched(harness) == []


def test_route_refuses_while_coin_prep_process_alive(harness, monkeypatch):
    import api_server

    monkeypatch.setattr(api_server, "bot", SimpleNamespace(is_running=lambda: False))
    monkeypatch.setattr(api_server, "_ensure_mutation_runtime", lambda: None)
    monkeypatch.setattr(api_server, "startup_settlement_active", lambda: False)
    monkeypatch.setattr(
        api_server, "_coin_prep_proc", SimpleNamespace(poll=lambda: None, pid=1)
    )
    client = api_server.app.test_client()

    resp = client.post(
        "/api/sage/restart",
        json={},
        headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "COIN_PREP_RUNNING"
    assert _touched(harness) == []


def test_count_live_worker_delegations_on_fresh_database(real_gate):
    assert database.count_live_worker_delegations() == 0


def test_previous_runs_stale_delegation_does_not_block(harness, real_gate):
    """A crash mid-prep leaves a delegation of a dead run; it must not block."""
    import datetime as _dt

    now = _dt.datetime.now(_dt.timezone.utc)
    stamp = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
    later = (now + _dt.timedelta(minutes=30)).isoformat(timespec="microseconds")
    database.issue_worker_delegation(
        delegation_id="stale-1",
        delegation_token_hash="a" * 64,
        parent_run_id="dead-run",
        operation_id="coin-prep:old",
        worker_id="worker-old",
        purpose="coin_prep",
        wallet_fingerprint_hash=WALLET_HASH,
        network="mainnet",
        issued_at=stamp,
        expires_at=later.replace("+00:00", "Z"),
    )
    assert database.count_live_worker_delegations() == 1
    assert database.count_live_worker_delegations(parent_run_id=real_gate.run_id) == 0

    assert _restart(harness)["success"] is True
