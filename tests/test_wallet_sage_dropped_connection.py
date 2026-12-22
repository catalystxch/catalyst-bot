"""A cached Sage connection that Sage has closed must not be reused.

Live 2026-12-17 and 2026-12-22: Sage dropped the connection just before the
first login. Login is never replayed, so sending it on the dead connection
failed the whole sign-in even though Sage was running.
"""

from __future__ import annotations

import http.client
import socket

import pytest

import wallet_sage


@pytest.fixture
def cached():
    """Cache a connection whose socket is one end of a real socket pair."""
    ours, sages = socket.socketpair()
    conn = http.client.HTTPSConnection("127.0.0.1", 9257)
    conn.sock = ours
    previous = getattr(wallet_sage._conn_local, "conn", None)
    wallet_sage._conn_local.conn = conn
    yield conn, ours, sages
    wallet_sage._conn_local.conn = previous
    ours.close()
    sages.close()


@pytest.fixture(autouse=True)
def _no_certificates(monkeypatch):
    monkeypatch.setattr(wallet_sage, "CERT_PATH", "")
    monkeypatch.setattr(wallet_sage, "KEY_PATH", "")


def test_connection_closed_by_sage_is_replaced_before_sending(cached):
    conn, ours, sages = cached
    sages.close()

    fresh = wallet_sage._get_sage_connection(timeout=5)

    assert fresh is not conn
    assert fresh.sock is None  # connects again when the request is sent
    assert wallet_sage._conn_local.conn is fresh
    assert ours.fileno() == -1  # the dead socket is not leaked


def test_live_connection_is_still_reused(cached):
    conn, _ours, _sages = cached

    assert wallet_sage._get_sage_connection(timeout=5) is conn


def test_login_after_a_dropped_connection_is_sent_once_and_succeeds(
    cached, monkeypatch
):
    _conn, _ours, sages = cached
    sages.close()
    sent = []

    class _Response:
        status = 200

        def read(self):
            return b"{}"

    def request(self, method, path, body=None, headers=None):
        if self.sock is not None:
            raise http.client.RemoteDisconnected("closed")
        sent.append(path)

    monkeypatch.setattr(http.client.HTTPSConnection, "request", request)
    monkeypatch.setattr(
        http.client.HTTPSConnection, "getresponse", lambda self: _Response()
    )

    wallet_sage._sage_post("login", {"fingerprint": 1})

    assert sent == ["/login"]
