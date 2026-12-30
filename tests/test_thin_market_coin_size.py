"""Sell coins are sized at the mid price; a thin market sells far above it.

Live 2026-12-22 16:42: outer sells at 0.0001798 needed 3,196,589 mojos, the
prepared outer coins held 6,402,638 (2.003 times that), and the 2.0 limit left
two of fifty sells missing with sixteen such coins free.
"""

import os
import unittest
from decimal import Decimal
from unittest.mock import patch

import config
import offer_manager

_COIN = 6_402_638
_LIVE_NEEDS = (3_196_589, 3_190_691)


def _default_ratio():
    """The limit an install uses when its .env does not set one."""
    env = {k: v for k, v in os.environ.items() if k != "COIN_OVERSIZE_FALLBACK_RATIO"}
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(config, "load_dotenv", lambda *a, **k: False),
    ):
        return config.Config().COIN_OVERSIZE_FALLBACK_RATIO


class ThinMarketCoinSizeTests(unittest.TestCase):
    def _select(self, need, coin):
        manager = offer_manager.OfferManager()
        records = [{"coin_id": "0xouter", "coin": {"amount": coin}}]
        db_free = [
            {
                "coin_id": "0xouter",
                "designation": "tier_spare",
                "assigned_tier": "outer",
                "amount_mojos": coin,
                "purpose": "replacement",
            }
        ]
        with (
            patch.object(
                offer_manager.cfg,
                "COIN_OVERSIZE_FALLBACK_RATIO",
                _default_ratio(),
                create=True,
            ),
            patch.object(
                offer_manager,
                "get_exact_spendable_coins_rpc",
                return_value={"success": True, "confirmed_records": records},
            ),
            patch("database.get_free_coins", return_value=db_free),
            patch("database.get_reserve_coins", return_value=[]),
            patch.object(offer_manager, "log_event"),
        ):
            return manager._select_coin_for_offer(
                wallet_id=2,
                amount_mojos=need,
                preferred_tier="outer",
                strict_preferred_tier=True,
                max_amount_mojos=int(Decimal(need) * Decimal("1.5")),
            )

    def test_default_limit_accepts_the_live_outer_coins(self):
        for need in _LIVE_NEEDS:
            with self.subTest(need=need):
                self.assertEqual(self._select(need, _COIN), "0xouter")

    def test_default_limit_still_refuses_a_coin_three_times_too_big(self):
        self.assertIsNone(self._select(1_000_000, 3_000_000))


if __name__ == "__main__":
    unittest.main()
