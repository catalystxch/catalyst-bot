"""Sage login retries while the wallet RPC is still coming up."""

import sage_node
import wallet

_CONN_ERR = {
    "success": False,
    "error": "SAGE_CONNECTION_ERROR",
    "error_code": "SAGE_CONNECTION_ERROR",
}


def _setup(monkeypatch, results):
    calls = []

    def fake_login(fp):
        calls.append(fp)
        return results.pop(0)

    events = []
    monkeypatch.setattr(wallet, "sage_login", fake_login)
    monkeypatch.setattr(sage_node.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        sage_node, "log_event", lambda lvl, ev, msg, *a, **k: events.append((lvl, msg))
    )
    monkeypatch.setenv("WALLET_TYPE", "sage")
    monkeypatch.setattr(sage_node, "_sage_startup_phase", "starting")
    return calls, events


def test_login_retries_connection_error_then_succeeds(monkeypatch):
    calls, events = _setup(monkeypatch, [_CONN_ERR, _CONN_ERR, {"success": True}])
    assert sage_node._log_in_fingerprint("736588221") is True
    assert len(calls) == 3
    assert not [e for e in events if e[0] in ("warning", "error")]


def test_login_does_not_retry_non_connection_failure(monkeypatch):
    calls, events = _setup(
        monkeypatch, [{"success": False, "error": "BAD_FINGERPRINT"}]
    )
    assert sage_node._log_in_fingerprint("1") is False
    assert len(calls) == 1


def test_login_gives_up_after_bounded_connection_retries(monkeypatch):
    calls, events = _setup(monkeypatch, [_CONN_ERR] * 50)
    assert sage_node._log_in_fingerprint("1") is False
    assert 2 <= len(calls) <= 12
    assert [e for e in events if e[0] == "warning"]


_GATE_BLOCK = {
    "success": False,
    "error": "Wallet mutation blocked by identity safety check",
    "reason": "LEASE_OWNED_BY_OTHER",
    "_catalyst_effect_attempted": False,
}


def test_login_waits_for_startup_safety_gate_then_succeeds(monkeypatch):
    """Live 2026-12-11: a dead predecessor's lease blocked the login once and
    startup never retried, stranding the app on 'Starting Sage'."""
    phases = []
    calls, events = _setup(monkeypatch, [_GATE_BLOCK] * 20 + [{"success": True}])
    monkeypatch.setattr(
        sage_node.time,
        "sleep",
        lambda s: phases.append(sage_node._sage_startup_phase),
    )
    assert sage_node._log_in_fingerprint("736588221") is True
    assert len(calls) == 21
    assert set(phases) == {"waiting_safety"}
    assert sage_node._sage_startup_phase == "ready"
    assert sage_node._sage_login_wait_reason == ""
    # One explanation, not one warning per retry.
    waits = [e for e in events if "safety checks" in e[1]]
    assert len(waits) == 1 and "LEASE_OWNED_BY_OTHER" in waits[0][1]


def test_startup_status_reports_safety_wait(monkeypatch):
    _setup(monkeypatch, [_GATE_BLOCK, {"success": True}])
    seen = []

    def capture(_s):
        seen.append(sage_node.get_startup_status())

    monkeypatch.setattr(sage_node.time, "sleep", capture)
    monkeypatch.setattr(
        sage_node,
        "get_sage_version_requirement",
        lambda: {
            "minimum_required_version": "0.12.0",
            "installed_version": "unknown",
        },
    )
    assert sage_node._log_in_fingerprint("736588221") is True
    assert seen[0]["phase"] == "waiting_safety"
    assert seen[0]["wait_reason"] == "LEASE_OWNED_BY_OTHER"


def test_sage_restart_login_does_not_wait_for_safety_gate(monkeypatch):
    calls, events = _setup(monkeypatch, [_GATE_BLOCK] * 5)
    assert sage_node._log_in_fingerprint("736588221", wait_for_safety=False) is False
    assert len(calls) == 1


def test_sage_login_failure_after_dispatch_is_not_retried(monkeypatch):
    """Sage rejecting the login reuses the gate's error text; it must still
    fail fast instead of looping as if a safety check were pending."""
    failed = {
        "success": False,
        "error": "Wallet mutation blocked by identity safety check",
        "reason": "WALLET_MUTATION_FAILED",
        "_catalyst_effect_attempted": True,
    }
    calls, _events = _setup(monkeypatch, [failed] * 5)
    assert sage_node._log_in_fingerprint("736588221") is False
    assert len(calls) == 1
    assert sage_node._sage_startup_phase != "waiting_safety"
