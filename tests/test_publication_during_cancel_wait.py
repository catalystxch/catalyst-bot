"""Queued offers reach Dexie while a cycle waits on cancel proof."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bot_loop
import database


def _loop(queue):
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop.dexie_manager = SimpleNamespace(_queue=list(queue))
    loop.splash_manager = SimpleNamespace(_queue=[])
    loop._flush_public_offer_queues = MagicMock()
    return loop


def _cfg(**overrides):
    values = {
        "DEXIE_AUTO_POST": True,
        "SPLASH_ENABLED": False,
        "TIER_ENABLED": True,
    }
    values.update(overrides)
    return patch.multiple(bot_loop.cfg, **values)


def test_queued_offer_is_posted_while_cancel_pending():
    loop = _loop(["claim"])
    with _cfg(), patch.object(database, "get_oversized_locked_offers", return_value=[]):
        loop._post_queued_offers_while_cancel_pending()
    loop._flush_public_offer_queues.assert_called_once_with()


def test_posting_waits_when_an_offer_needs_reclaim_first():
    loop = _loop(["claim"])
    with _cfg(), patch.object(
        database,
        "get_oversized_locked_offers",
        return_value=[{"trade_id": "abc"}],
    ):
        loop._post_queued_offers_while_cancel_pending()
    loop._flush_public_offer_queues.assert_not_called()


def test_empty_queues_do_nothing():
    loop = _loop([])
    with _cfg(), patch.object(database, "get_oversized_locked_offers") as scan:
        loop._post_queued_offers_while_cancel_pending()
    scan.assert_not_called()
    loop._flush_public_offer_queues.assert_not_called()


def test_flush_errors_stay_inside_the_cycle():
    loop = _loop(["claim"])
    loop._flush_public_offer_queues.side_effect = RuntimeError("boom")
    with _cfg(TIER_ENABLED=False), patch.object(bot_loop, "log_event") as log_event:
        loop._post_queued_offers_while_cancel_pending()
    assert log_event.call_args.args[0] == "debug"
