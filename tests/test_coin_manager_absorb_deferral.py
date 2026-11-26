"""Dust absorption must not hold the wallet-effect gate during live requotes.

Live 2026-11-26: a 0.0015 XCH misfit merge held the single unresolved-effect
gate for minutes while Close the Gap was trying to requote the inner tier.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import close_gap
import coin_manager
import database

ASSET = "ab" * 32


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(coin_manager.cfg, "CAT_ASSET_ID", ASSET)
    monkeypatch.setattr(
        close_gap, "load_state", lambda _asset: SimpleNamespace(state="off")
    )
    monkeypatch.setattr(
        database, "get_pending_refresh_lineage_parent_ids", lambda **_k: []
    )
    return coin_manager.CoinManager.__new__(coin_manager.CoinManager)


def test_absorption_runs_when_nothing_is_requoting(manager):
    assert manager._absorb_deferred_for_active_requote() is None


@pytest.mark.parametrize("state", ["running"])
def test_absorption_waits_while_close_the_gap_runs(manager, monkeypatch, state):
    monkeypatch.setattr(
        close_gap, "load_state", lambda _asset: SimpleNamespace(state=state)
    )

    assert manager._absorb_deferred_for_active_requote() == "Close the Gap is running"


@pytest.mark.parametrize("state", ["off", "paused", "holding"])
def test_idle_close_the_gap_states_do_not_block_housekeeping(
    manager, monkeypatch, state
):
    monkeypatch.setattr(
        close_gap, "load_state", lambda _asset: SimpleNamespace(state=state)
    )

    assert manager._absorb_deferred_for_active_requote() is None


def test_absorption_waits_while_a_requote_is_replacing_offers(manager, monkeypatch):
    monkeypatch.setattr(
        database,
        "get_pending_refresh_lineage_parent_ids",
        lambda *, asset_id, side, limit: ["parent"] if side == "sell" else [],
    )

    assert (
        manager._absorb_deferred_for_active_requote()
        == "a sell requote is still replacing offers"
    )


def test_unreadable_state_never_blocks_housekeeping(manager, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(close_gap, "load_state", boom)
    monkeypatch.setattr(database, "get_pending_refresh_lineage_parent_ids", boom)

    assert manager._absorb_deferred_for_active_requote() is None
