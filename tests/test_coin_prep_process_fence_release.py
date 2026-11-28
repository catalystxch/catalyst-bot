"""A confirmed top-up must release this process's copy of its safety stop."""

from __future__ import annotations

import coin_manager
import mutation_gate


def _status(**kw):
    base = dict(
        allowed=False,
        reason_code="COIN_PREP_EFFECT_UNKNOWN",
        source="process",
        latch_generation=927,
    )
    base.update(kw)
    return mutation_gate.GateStatus(**base)


def test_releases_stale_process_fence_once_coin_prep_confirms(monkeypatch):
    calls = []
    monkeypatch.setattr(mutation_gate, "read_only_status", lambda: _status())
    monkeypatch.setattr(
        mutation_gate,
        "release_resolved",
        lambda gen, ids: calls.append((gen, ids)) or {"released": True},
    )

    assert coin_manager._release_process_fence_after_coin_prep("coin-prep:abc") is True
    assert calls == [(927, ["coin-prep:abc"])]


def test_keeps_fence_while_durable_latch_is_still_tripped(monkeypatch):
    calls = []
    monkeypatch.setattr(
        mutation_gate, "read_only_status", lambda: _status(source="durable_latch")
    )
    monkeypatch.setattr(
        mutation_gate, "release_resolved", lambda *a: calls.append(a) or {}
    )

    assert coin_manager._release_process_fence_after_coin_prep("coin-prep:abc") is False
    assert calls == []


def test_ignores_other_process_fences(monkeypatch):
    calls = []
    monkeypatch.setattr(
        mutation_gate, "read_only_status", lambda: _status(reason_code="LEASE_LOST")
    )
    monkeypatch.setattr(
        mutation_gate, "release_resolved", lambda *a: calls.append(a) or {}
    )

    assert coin_manager._release_process_fence_after_coin_prep("coin-prep:abc") is False
    assert calls == []
