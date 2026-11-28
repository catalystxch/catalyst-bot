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
