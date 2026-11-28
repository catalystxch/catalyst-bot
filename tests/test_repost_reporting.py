"""Repost status must reflect each publisher's actual response."""

import threading
from types import SimpleNamespace

import pytest

import bot_loop
import database


@pytest.mark.parametrize(
    ("splash_result", "expected_success"),
    [
        ({"posted": 0, "failed": 1, "skipped": 0, "requeued": 1}, False),
        ({"posted": 0, "failed": 0, "skipped": 0, "requeued": 0}, False),
        (None, False),
        (RuntimeError("Splash unavailable"), False),
        ({"posted": 1, "failed": 0, "skipped": 0, "requeued": 0}, True),
    ],
)
def test_repost_reports_local_splash_result_without_claiming_peer_delivery(
    monkeypatch, splash_result, expected_success
):
    events = []
    loop = object.__new__(bot_loop.BotLoop)
    loop._running = True
    loop._enter_runtime_effect_phase = lambda _phase: True
    loop.offer_manager = SimpleNamespace(
        sync_from_wallet_with_meta=lambda: (
            ([{"trade_id": "offer-trade", "side": "buy"}], [], []),
            {"fresh": True, "using_cache": False},
        )
    )
    loop.dexie_manager = SimpleNamespace(
        queue_post=lambda *_args, **_kwargs: None,
        flush_queue=lambda **_kwargs: {
            "posted": 1,
            "failed": 0,
            "skipped": 0,
            "requeued": 0,
        },
    )

    def flush_splash(**_kwargs):
        if isinstance(splash_result, Exception):
            raise splash_result
        return splash_result

    loop.splash_manager = SimpleNamespace(
        queue_post=lambda *_args, **_kwargs: None,
        flush_queue=flush_splash,
    )
    monkeypatch.setattr(bot_loop.cfg, "DEXIE_AUTO_POST", True)
    monkeypatch.setattr(bot_loop.cfg, "SPLASH_ENABLED", True)
    monkeypatch.setattr(bot_loop.cfg, "CAT_ASSET_ID", "a" * 64)
    monkeypatch.setattr(
        database,
        "get_offers_for_repost",
        lambda **_kwargs: [
            {
                "trade_id": "offer-trade",
                "side": "buy",
                "offer_bech32": "offer1example",
                "dexie_id": None,
            }
        ],
    )
    monkeypatch.setattr(
        bot_loop,
        "log_event",
        lambda level, event, message, data=None: events.append(
            (level, event, message, data)
        ),
    )

    result = loop._repost_active_offers_to_dexie(reason="startup_resume")

    if expected_success:
        assert result is not False
        assert any(
            event == "splash_repost_done"
            and "local Splash node" in message
            and "peer delivery unverified" in message
            for _level, event, message, _data in events
        )
    else:
        assert result is False
        assert any(event == "splash_repost_failed" for _, event, _, _ in events)
        assert not any(event == "splash_repost_done" for _, event, _, _ in events)

    assert not any("Confirmed" in message for _, _, message, _ in events)


@pytest.mark.parametrize("splash_enabled", [False, True])
@pytest.mark.parametrize("dexie_failure", ["result", "raise"])
def test_failed_dexie_repost_does_not_block_independent_splash(
    monkeypatch, splash_enabled, dexie_failure
):
    events = []
    splash_flushes = []
    loop = object.__new__(bot_loop.BotLoop)
    loop._running = True
    loop._enter_runtime_effect_phase = lambda _phase: True
    loop.offer_manager = SimpleNamespace(
        sync_from_wallet_with_meta=lambda: (
            ([{"trade_id": "offer-trade", "side": "buy"}], [], []),
            {"fresh": True, "using_cache": False},
        )
    )

    def flush_dexie(**_kwargs):
        if dexie_failure == "raise":
            raise RuntimeError("Dexie unavailable")
        return {"posted": 0, "failed": 1, "skipped": 0, "requeued": 1}

    def flush_splash(**_kwargs):
        splash_flushes.append(True)
        return {"posted": 1, "failed": 0, "skipped": 0, "requeued": 0}

    loop.dexie_manager = SimpleNamespace(
        queue_post=lambda *_args, **_kwargs: None,
        flush_queue=flush_dexie,
    )
    loop.splash_manager = SimpleNamespace(
        queue_post=lambda *_args, **_kwargs: None,
        flush_queue=flush_splash,
    )
    monkeypatch.setattr(bot_loop.cfg, "DEXIE_AUTO_POST", True)
    monkeypatch.setattr(bot_loop.cfg, "SPLASH_ENABLED", splash_enabled)
    monkeypatch.setattr(bot_loop.cfg, "CAT_ASSET_ID", "a" * 64)
    monkeypatch.setattr(
        database,
        "get_offers_for_repost",
        lambda **_kwargs: [
            {
                "trade_id": "offer-trade",
                "side": "buy",
                "offer_bech32": "offer1example",
                "dexie_id": None,
            }
        ],
    )
    monkeypatch.setattr(
        bot_loop,
        "log_event",
        lambda level, event, message, data=None: events.append(
            (level, event, message, data)
        ),
    )

    assert loop._repost_active_offers_to_dexie(reason="startup_resume") is False
    assert any(event == "dexie_repost_incomplete" for _, event, _, _ in events)
    assert not any(event == "dexie_repost_done" for _, event, _, _ in events)
    assert len(splash_flushes) == int(splash_enabled)
    if splash_enabled:
        assert any(event == "splash_repost_done" for _, event, _, _ in events)


@pytest.mark.parametrize("stored_bech32", [True, False])
def test_dexie_mapped_open_offer_is_still_submitted_to_splash(
    monkeypatch, stored_bech32
):
    dexie_queued = []
    splash_queued = []
    splash_flushes = []
    loop = object.__new__(bot_loop.BotLoop)
    loop._running = True
    loop._enter_runtime_effect_phase = lambda _phase: True
    loop.offer_manager = SimpleNamespace(
        sync_from_wallet_with_meta=lambda: (
            ([{"trade_id": "offer-trade", "side": "buy"}], [], []),
            {"fresh": True, "using_cache": False},
        )
    )
    loop.dexie_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _posted_fingerprints=set(),
        _fingerprint=lambda _offer: "fingerprint",
        queue_post=lambda *_args, **_kwargs: dexie_queued.append(True),
        flush_queue=lambda **_kwargs: {"posted": 0, "failed": 0, "skipped": 0},
    )

    def flush_splash(**_kwargs):
        splash_flushes.append(True)
        return {"posted": 1, "failed": 0, "skipped": 0, "requeued": 0}

    loop.splash_manager = SimpleNamespace(
        queue_post=lambda *_args, **_kwargs: splash_queued.append(True),
        flush_queue=flush_splash,
    )
    monkeypatch.setattr(bot_loop.cfg, "DEXIE_AUTO_POST", True)
    monkeypatch.setattr(bot_loop.cfg, "SPLASH_ENABLED", True)
    monkeypatch.setattr(bot_loop.cfg, "CAT_ASSET_ID", "a" * 64)
    monkeypatch.setattr(
        database,
        "get_offers_for_repost",
        lambda **_kwargs: [
            {
                "trade_id": "offer-trade",
                "side": "buy",
                "offer_bech32": "offer1example" if stored_bech32 else None,
                "dexie_id": "dexie-123",
            }
        ],
    )
    monkeypatch.setattr("wallet.get_offer_bech32", lambda _trade_id: "offer1example")
    monkeypatch.setattr(database, "update_offer_bech32", lambda *_args: None)
    monkeypatch.setattr(bot_loop, "log_event", lambda *_args, **_kwargs: None)

    assert loop._repost_active_offers_to_dexie(reason="startup_resume") is not False
    assert not dexie_queued
    assert splash_queued == [True]
    assert splash_flushes == [True]


@pytest.mark.parametrize(
    ("splash_result", "expected_level"),
    [
        # Node took most posts; one held back after a restart -> not a user problem.
        ({"posted": 9, "failed": 1, "skipped": 0, "requeued": 0}, "info"),
        # Node took nothing -> user should check the Splash node.
        ({"posted": 0, "failed": 1, "skipped": 0, "requeued": 1}, "warning"),
    ],
)
def test_incomplete_splash_repost_warns_only_when_node_took_nothing(
    monkeypatch, splash_result, expected_level
):
    events = []
    loop = object.__new__(bot_loop.BotLoop)
    loop._running = True
    loop._enter_runtime_effect_phase = lambda _phase: True
    offers = [{"trade_id": f"t{i}", "side": "buy"} for i in range(10)]
    loop.offer_manager = SimpleNamespace(
        sync_from_wallet_with_meta=lambda: (
            (offers, [], []),
            {"fresh": True, "using_cache": False},
        )
    )
    loop.dexie_manager = SimpleNamespace(
        queue_post=lambda *_a, **_k: None,
        flush_queue=lambda **_k: {
            "posted": 10,
            "failed": 0,
            "skipped": 0,
            "requeued": 0,
        },
    )
    loop.splash_manager = SimpleNamespace(
        queue_post=lambda *_a, **_k: None,
        flush_queue=lambda **_k: dict(splash_result),
    )
    monkeypatch.setattr(bot_loop.cfg, "DEXIE_AUTO_POST", True)
    monkeypatch.setattr(bot_loop.cfg, "SPLASH_ENABLED", True)
    monkeypatch.setattr(bot_loop.cfg, "CAT_ASSET_ID", "a" * 64)
    monkeypatch.setattr(
        database,
        "get_offers_for_repost",
        lambda **_k: [
            {
                "trade_id": f"t{i}",
                "side": "buy",
                "offer_bech32": "offer1x",
                "dexie_id": None,
            }
            for i in range(10)
        ],
    )
    monkeypatch.setattr(
        bot_loop,
        "log_event",
        lambda level, event, message, data=None: events.append((level, event)),
    )

    loop._repost_active_offers_to_dexie(reason="startup_resume")

    assert (expected_level, "splash_repost_failed") in events
