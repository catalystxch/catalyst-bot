"""Sage 0.14 split keys from wallets.

0.13: ``get_key {}`` returns the active wallet as
``{name, fingerprint, kind, public_key, has_secrets, network_id, emoji}`` and
``get_keys`` lists the same records.

0.14: ``get_key`` needs a fingerprint and returns only
``{fingerprint, kind, public_key, has_secrets}``.  The active wallet comes from
``get_wallet {}`` as ``{wallet: {name, fingerprint, kind, network_id, emoji}}``
and ``get_wallets`` lists them.  ``kind`` is ``"bls"`` or
``{"watch": {"addresses": [...]}}``.
"""

import pytest

import wallet_sage

FP = 736588221
PUBKEY = "a" * 96


def _fail(endpoint):
    return {"success": False, "error": "SAGE_HTTP_ERROR", "endpoint": endpoint}


class FakeSage013:
    def __init__(self):
        self.calls = []

    def __call__(self, endpoint, payload, timeout=10, **_kw):
        self.calls.append((endpoint, dict(payload)))
        key = {
            "name": "TEST 7",
            "fingerprint": FP,
            "public_key": PUBKEY,
            "kind": "bls",
            "has_secrets": True,
            "network_id": "mainnet",
            "emoji": None,
        }
        if endpoint == "get_key" and payload == {}:
            return {"key": key}
        if endpoint == "get_keys":
            return {"keys": [key]}
        return _fail(endpoint)


class FakeSage014:
    def __init__(self, kind="bls", has_secrets=True, active=True, key_ok=True):
        self.calls = []
        self.kind = kind
        self.has_secrets = has_secrets
        self.active = active
        self.key_ok = key_ok

    def _wallet(self):
        return {
            "name": "TEST 7",
            "fingerprint": FP,
            "kind": self.kind,
            "network_id": "mainnet",
            "emoji": None,
        }

    def __call__(self, endpoint, payload, timeout=10, **_kw):
        self.calls.append((endpoint, dict(payload)))
        if endpoint == "get_wallet":
            return {"wallet": self._wallet() if self.active else None}
        if endpoint == "get_wallets":
            return {"wallets": [self._wallet()]}
        if endpoint == "get_key":
            if payload.get("fingerprint") != FP or not self.key_ok:
                return _fail(endpoint)
            return {
                "key": {
                    "fingerprint": FP,
                    "kind": "bls",
                    "public_key": PUBKEY,
                    "has_secrets": self.has_secrets,
                }
            }
        if endpoint == "get_keys":
            return {
                "keys": [
                    {
                        "fingerprint": FP,
                        "kind": "bls",
                        "public_key": PUBKEY,
                        "has_secrets": self.has_secrets,
                    }
                ]
            }
        return _fail(endpoint)


@pytest.fixture(autouse=True)
def _reset_wallet_api_cache():
    wallet_sage._reset_sage_wallet_api_cache()
    yield
    wallet_sage._reset_sage_wallet_api_cache()


def _assert_identity(identity):
    assert identity["success"] is True, identity
    assert identity["fingerprint"] == FP
    assert identity["name"] == "TEST 7"
    assert identity["network_id"] == "mainnet"
    assert identity["kind"] == "bls"
    assert identity["has_secrets"] is True


def test_identity_on_sage_013(monkeypatch):
    fake = FakeSage013()
    monkeypatch.setattr(wallet_sage, "rpc", fake)
    _assert_identity(wallet_sage.get_wallet_identity())


def test_identity_on_sage_014(monkeypatch):
    fake = FakeSage014()
    monkeypatch.setattr(wallet_sage, "rpc", fake)
    _assert_identity(wallet_sage.get_wallet_identity())
    assert ("get_key", {"fingerprint": FP}) in fake.calls


def test_sage_014_shape_is_remembered(monkeypatch):
    fake = FakeSage014()
    monkeypatch.setattr(wallet_sage, "rpc", fake)
    wallet_sage.get_wallet_identity()
    fake.calls.clear()
    _assert_identity(wallet_sage.get_wallet_identity())
    assert ("get_key", {}) not in fake.calls


def test_sage_014_first_read_skips_the_013_request(monkeypatch):
    """0.14 is the minimum, so startup must not log a 422 from ``get_key {}``."""
    fake = FakeSage014()
    monkeypatch.setattr(wallet_sage, "rpc", fake)
    _assert_identity(wallet_sage.get_wallet_identity())
    assert ("get_key", {}) not in fake.calls


def test_switches_back_when_sage_is_downgraded(monkeypatch):
    monkeypatch.setattr(wallet_sage, "rpc", FakeSage014())
    wallet_sage.get_wallet_identity()
    monkeypatch.setattr(wallet_sage, "rpc", FakeSage013())
    _assert_identity(wallet_sage.get_wallet_identity())


def test_sage_014_without_active_wallet(monkeypatch):
    monkeypatch.setattr(wallet_sage, "rpc", FakeSage014(active=False))
    identity = wallet_sage.get_wallet_identity()
    assert identity["success"] is False
    assert identity["error"] == "active_key_unavailable"


def test_sage_014_key_lookup_failure_fails_closed(monkeypatch):
    monkeypatch.setattr(wallet_sage, "rpc", FakeSage014(key_ok=False))
    identity = wallet_sage.get_wallet_identity()
    assert identity["success"] is False
    assert wallet_sage._require_signing_capability() is False


def test_sage_014_watch_wallet_cannot_sign(monkeypatch):
    fake = FakeSage014(kind={"watch": {"addresses": ["xch1abc"]}}, has_secrets=False)
    monkeypatch.setattr(wallet_sage, "rpc", fake)
    identity = wallet_sage.get_wallet_identity()
    assert identity["kind"] == "watch"
    assert identity["has_secrets"] is False
    assert wallet_sage._require_signing_capability() is False


def test_sage_014_bls_wallet_can_sign(monkeypatch):
    monkeypatch.setattr(wallet_sage, "rpc", FakeSage014())
    assert wallet_sage._require_signing_capability() is True


def test_sage_014_watch_wallet_never_signs_even_if_key_says_secrets(monkeypatch):
    # A watch wallet has no key in the keychain; never let a stray key record
    # with the same fingerprint grant signing.
    fake = FakeSage014(kind={"watch": {"addresses": ["xch1abc"]}}, has_secrets=True)
    monkeypatch.setattr(wallet_sage, "rpc", fake)
    assert wallet_sage._require_signing_capability() is False


@pytest.mark.parametrize("fake_cls", [FakeSage013, FakeSage014])
def test_key_list_has_names_and_networks(monkeypatch, fake_cls):
    monkeypatch.setattr(wallet_sage, "rpc", fake_cls())
    keys = wallet_sage.get_sage_keys()
    assert keys == [
        {
            "name": "TEST 7",
            "fingerprint": FP,
            "public_key": PUBKEY,
            "kind": "bls",
            "has_secrets": True,
            "network_id": "mainnet",
            "emoji": None,
        }
    ]


def test_key_list_on_014_keeps_watch_wallets_without_secrets(monkeypatch):
    fake = FakeSage014(kind={"watch": {"addresses": ["xch1abc"]}})

    def rpc(endpoint, payload, timeout=10, **kw):
        if endpoint == "get_keys":
            return {"keys": []}
        return fake(endpoint, payload, timeout, **kw)

    monkeypatch.setattr(wallet_sage, "rpc", rpc)
    keys = wallet_sage.get_sage_keys()
    assert len(keys) == 1
    assert keys[0]["kind"] == "watch"
    assert keys[0]["has_secrets"] is False


def test_new_read_endpoints_are_retryable():
    assert "get_wallet" in wallet_sage._RETRYABLE_SAGE_READ_ENDPOINTS
    assert "get_wallets" in wallet_sage._RETRYABLE_SAGE_READ_ENDPOINTS
