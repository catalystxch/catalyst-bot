"""Automatic Sage resync for a cancel the chain confirmed but Sage missed."""


import pytest

import mutation_gate
import wallet

FP = 736588221


class _Adapter:
    def __init__(self, fingerprints, rpc_result=None):
        self.fingerprints = list(fingerprints)
        self.calls = []
        self.rpc_result = {} if rpc_result is None else rpc_result

    def get_wallet_identity(self):
        fp = (
            self.fingerprints.pop(0)
            if len(self.fingerprints) > 1
            else self.fingerprints[0]
        )
        return {"success": True, "fingerprint": fp}

    def rpc(self, endpoint, payload, timeout):
        self.calls.append((endpoint, payload, timeout))
        return self.rpc_result


@pytest.fixture
def setup(monkeypatch):
    def make(adapter):
        monkeypatch.setattr(wallet, "WALLET_TYPE", "sage")
        monkeypatch.setattr(wallet, "_wallet_adapter", adapter)
        monkeypatch.setattr(
            wallet,
            "_expected_identity_authority",
            lambda: ({"fingerprint": FP}, adapter),
        )
        monkeypatch.setattr(wallet, "_revalidate_adapter_authority", lambda a, op: None)
        monkeypatch.setattr(
            mutation_gate,
            "validate_wallet_identity",
            lambda binding, snap: {
                "allowed": snap.get("fingerprint") == binding["fingerprint"],
                "reason": "WALLET_IDENTITY_MISMATCH",
            },
        )
        return adapter

    return make


def test_resyncs_bound_wallet_with_every_delete_off(setup):
    adapter = setup(_Adapter([FP]))
    result = wallet.resync_sage_wallet_without_deletes()
    assert result == {"success": True, "fingerprint": FP}
    [(endpoint, payload, _timeout)] = adapter.calls
    assert endpoint == "resync"
    assert payload["fingerprint"] == FP
    deletes = {k: v for k, v in payload.items() if k.startswith("delete_")}
    assert deletes and not any(deletes.values())


def test_refuses_a_different_wallet(setup):
    adapter = setup(_Adapter([111]))
    result = wallet.resync_sage_wallet_without_deletes()
    assert result["success"] is False
    assert adapter.calls == []


def test_reports_identity_change_after_resync(setup):
    setup(_Adapter([FP, 222]))
    result = wallet.resync_sage_wallet_without_deletes()
    assert result == {
        "success": False,
        "reason": "WALLET_IDENTITY_CHANGED_AFTER_RESYNC",
    }


def test_reports_sage_rpc_failure(setup):
    adapter = setup(_Adapter([FP]))
    adapter.rpc_result = None
    result = wallet.resync_sage_wallet_without_deletes()
    assert result == {"success": False, "reason": "SAGE_RESYNC_FAILED"}


def test_does_nothing_for_chia_wallet(monkeypatch):
    monkeypatch.setattr(wallet, "WALLET_TYPE", "chia")
    result = wallet.resync_sage_wallet_without_deletes()
    assert result["success"] is False
    assert result["reason"] == "WALLET_BACKEND_UNSUPPORTED"


def test_not_reachable_through_generic_rpc_as_read_only():
    # The generic facade rpc still treats resync as a gated mutation.
    assert "resync" not in wallet._READ_ONLY_RPC_ENDPOINTS
