import importlib
import sys
import types
import unittest
import io
import contextlib
import time
import threading
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch


def _reaction():
    """The copy the bot uses now: other test files reload the module."""
    return importlib.import_module("reaction_strategy")


class _FakeCfg:
    DRY_RUN = False
    ENABLE_BUY = True
    ENABLE_SELL = True
    AUTO_REQUOTE = True
    DEXIE_AUTO_POST = True
    LOOP_SECONDS = 45
    SPLASH_ENABLED = True
    COIN_IDS_ENABLED = True
    CAT_ASSET_ID = "test-cat"
    CAT_DECIMALS = 3
    CAT_TICKER_ID = "MZ"
    MAX_ACTIVE_BUY_OFFERS = 4
    MAX_ACTIVE_SELL_OFFERS = 4
    MIN_EDGE_BPS = Decimal("300")
    ARB_ALERT_THRESHOLD_BPS = Decimal("200")
    SNIPER_CONFIRM_SECS = 30
    SNIPER_LINGER_SECS = 600
    SNIPER_POLL_SECS = 5
    SNIPER_TOP_BOOK_BPS = Decimal("1")
    SNIPER_RETRY_BACKOFF_BPS = Decimal("50")
    SNIPER_MAIN_BOOK_GUARD_BPS = Decimal("1")
    SNIPER_MIN_GAP_BPS = Decimal("200")
    SNIPER_BUFFER_BPS = Decimal("50")
    OFFER_EXPIRY_SECS = 86400
    OFFER_REFRESH_BEFORE = 1800
    # This file isolates probe anchoring. Adaptive capacity has its own tests;
    # leaving it enabled here makes the dummy coin inventory cap every target
    # at the current live count before the probe behavior can run.
    ADAPTIVE_LADDER_TARGETS = False
    DB_ONLY_OFFER_CONFIRM_GRACE_SECS = 90
    DB_ONLY_OFFER_RETRY_BACKOFF_SECS = 300


fake_config = types.ModuleType("config")
fake_config.cfg = _FakeCfg()
_ORIGINAL_MODULES = {
    "config": sys.modules.get("config"),
    "requests": sys.modules.get("requests"),
    "database": sys.modules.get("database"),
    "price_engine": sys.modules.get("price_engine"),
    "offer_manager": sys.modules.get("offer_manager"),
    "fill_tracker": sys.modules.get("fill_tracker"),
    "dexie_manager": sys.modules.get("dexie_manager"),
    "splash_manager": sys.modules.get("splash_manager"),
    "splash_node": sys.modules.get("splash_node"),
    "coinset_client": sys.modules.get("coinset_client"),
    "coin_manager": sys.modules.get("coin_manager"),
    "risk_manager": sys.modules.get("risk_manager"),
    "sniper": sys.modules.get("sniper"),
    "boost_manager": sys.modules.get("boost_manager"),
    "market_intel": sys.modules.get("market_intel"),
    "wallet": sys.modules.get("wallet"),
    "amm_monitor": sys.modules.get("amm_monitor"),
    "runtime_monitor": sys.modules.get("runtime_monitor"),
    "splash_receive": sys.modules.get("splash_receive"),
    "bot_loop": sys.modules.get("bot_loop"),
}
sys.modules["config"] = fake_config

fake_requests = types.ModuleType("requests")
fake_requests.Session = object
sys.modules["requests"] = fake_requests

fake_database = types.ModuleType("database")
fake_database.init_database = lambda: None
fake_database.log_event = lambda *args, **kwargs: None
fake_database.get_events_since = lambda *args, **kwargs: []
fake_database.get_open_offers = lambda *args, **kwargs: []
fake_database.get_stats = lambda: {}
fake_database.get_offer = lambda tid, *args, **kwargs: {"dexie_id": f"dexie-{tid}"}
fake_database.get_active_offer_market_identities = lambda *args, **kwargs: set()
fake_database.get_runtime_mutation_lease = lambda: {"network": "testnet11"}
fake_database.update_offer_status = lambda *args, **kwargs: True
fake_database.backfill_verified_fills_from_offers = lambda *args, **kwargs: 0
sys.modules["database"] = fake_database


class _DummyPriceEngine:
    def get_price(self, *args, **kwargs):
        return {"mid_price": Decimal("1.10")}


class _DummyOfferManager:
    def __init__(self):
        self.create_calls = []
        self.requote_calls = []
        self._recently_created = {}
        self._offer_details_cache = {}
        self._pending_cancel_retries = {}

    def sync_from_wallet(self):
        return ([], [], [])

    def get_wallet_sync_meta(self):
        return {"fresh": True, "using_cache": False}

    def get_recently_created_count(self, side):
        return 0

    def get_replenishment_slots(
        self, side, total_slots, cat_asset_id=None, live_offer_ids=None
    ):
        return list(range(total_slots))

    def create_ladder(self, mid_price, side, **kwargs):
        self.create_calls.append((side, mid_price, kwargs))
        return []

    def should_requote(self, side, current_price, last_quoted_price):
        return True

    def should_requote_graduated(self, side, current_price, last_price):
        return _reaction().RequoteSeverity.FULL

    def requote_side(self, side, current_price, **kwargs):
        self.requote_calls.append((side, current_price, kwargs))
        return {"offers": [], "fully_replaced": True}

    def get_suspended_slot_count(self, side):
        return 0

    def unsuspend_slots_if_coins_available(self, side):
        pass

    def detect_expiring_offers(self, *args, **kwargs):
        return []

    def cleanup_expired_db_offers(self):
        return []

    def retry_failed_cancels(self):
        return 0

    def cancel_offers(self, trade_ids, **kwargs):
        del kwargs
        return {trade_id: {"success": True} for trade_id in trade_ids}

    def clean_visible_recently_created(self, visible_trade_ids):
        del visible_trade_ids


class _DummyFillTracker:
    def __init__(self, offer_manager=None):
        self.offer_manager = offer_manager

    def should_protect_side(self, side):
        return False

    def detect_fills(self, *args, **kwargs):
        return {"buy_fills": [], "sell_fills": []}

    def match_round_trips(self):
        return []


class _DummyDexieManager:
    def __init__(self):
        self._queue = []
        self.direct_posts = []

    def queue_post(self, *args, **kwargs):
        pass

    def flush_queue(self):
        return {"posted": 0, "failed": 0, "skipped": 0}

    def _post_single(self, *args, **kwargs):
        self.direct_posts.append((args, kwargs))
        return {"success": True}


class _DummySplashManager:
    def __init__(self):
        self._queue = []
        self.direct_posts = []

    def queue_post(self, *args, **kwargs):
        pass

    def flush_queue(self):
        return {"posted": 0, "failed": 0, "skipped": 0}

    def _post_single(self, *args, **kwargs):
        self.direct_posts.append((args, kwargs))
        return {"success": True}


class _DummySplashNode:
    pass


class _DummyCoinsetClient:
    pass


class _DummyCoinManager:
    def __init__(self):
        self._price_engine = None
        self.fee_pool = None  # Required by bot_loop.py BotLoop.__init__

    def is_busy(self):
        return False

    def snapshot_coins(self, reason):
        pass

    def get_status(self):
        return {"inventory": {}}

    def reset_backoff(self):
        pass

    def refresh_fee_pool_from_wallet(self):
        pass


class _DummyRiskManager:
    def __init__(self, price_engine=None, market_intel=None):
        self._boost_manager = None

    def should_enable_side(self, side, mid_price):
        return True

    def get_adjusted_spread(self, side):
        return Decimal("0.08")

    def update_arb_gap(self, arb_gap):
        pass

    def check_circuit_breakers(self, mid_price):
        return False

    def is_full_halt(self):
        return False

    def get_circuit_breaker_blocked_side(self):
        return ""

    def update_fill_rate(self, fills_hour):
        pass

    def update_inventory(self):
        pass

    def get_inventory_state(self):
        return {"net_position_cat": "0"}


class _DummySniper:
    def __init__(
        self,
        offer_manager=None,
        risk_manager=None,
        dexie_manager=None,
        splash_manager=None,
    ):
        self._active_snipe_ids = []
        self._active_snipe_sides = {}
        self._snipe_lock = threading.Lock()
        self._last_snipe_time = 0

    def try_snipe_single(self, side, price, arb_gap):
        return []

    def prune_active_snipes(self, all_open_ids):
        del all_open_ids


class _DummyBoostManager:
    def __init__(
        self,
        offer_manager=None,
        dexie_manager=None,
        risk_manager=None,
        splash_manager=None,
    ):
        del offer_manager, dexie_manager, risk_manager, splash_manager
        self._boost_active = False

    def prune_active_boosts(self, all_open_ids):
        del all_open_ids


class _DummyAMMMonitor:
    def __init__(self, price_engine=None):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def is_available(self):
        return False

    def get_amm_price(self):
        return None

    def get_amm_state(self):
        return None

    def get_drift_bps(self):
        return None

    def get_stats(self):
        return {}

    def notify_quoted_price(self, buy=None, sell=None):
        pass

    def get_arb_pressure(self):
        return 0.0

    def check_amm_buffer(self, price, side):
        return True


class _DummyMarketIntel:
    def __init__(self, price_engine=None):
        self.orderbook = {}

    def refresh_orderbook(self, force=False):
        del force
        return dict(self.orderbook)


def _module_with_class(name, cls_name, cls):
    module = types.ModuleType(name)
    setattr(module, cls_name, cls)
    sys.modules[name] = module


_module_with_class("price_engine", "PriceEngine", _DummyPriceEngine)
_module_with_class("offer_manager", "OfferManager", _DummyOfferManager)
_module_with_class("fill_tracker", "FillTracker", _DummyFillTracker)
_module_with_class("dexie_manager", "DexieManager", _DummyDexieManager)
sys.modules["dexie_manager"].get_offer_detail = lambda *args, **kwargs: {"status": 0}
_module_with_class("splash_manager", "SplashManager", _DummySplashManager)
_module_with_class("splash_node", "SplashNode", _DummySplashNode)
_module_with_class("coinset_client", "CoinsetClient", _DummyCoinsetClient)
_module_with_class("coin_manager", "CoinManager", _DummyCoinManager)
_module_with_class("risk_manager", "RiskManager", _DummyRiskManager)
_module_with_class("sniper", "Sniper", _DummySniper)
_module_with_class("boost_manager", "BoostManager", _DummyBoostManager)
_module_with_class("market_intel", "MarketIntel", _DummyMarketIntel)
_module_with_class("amm_monitor", "AMMMonitor", _DummyAMMMonitor)


class _DummyRuntimeMonitor:
    def __init__(self, loop):
        del loop

    def get_state(self):
        return {}


_module_with_class("runtime_monitor", "RuntimeMonitor", _DummyRuntimeMonitor)

fake_wallet = types.ModuleType("wallet")
fake_wallet.get_all_offers = lambda *args, **kwargs: []
fake_wallet.classify_offers_from_list = lambda *args, **kwargs: ([], [], [])
fake_wallet.get_chia_health = lambda *args, **kwargs: {}
fake_wallet.cancel_offer = lambda *args, **kwargs: {}
fake_wallet.get_wallet_type = lambda: "sage"
sys.modules["wallet"] = fake_wallet

fake_splash_receive = types.ModuleType("splash_receive")
fake_splash_receive.classify_offer_for_asset = lambda *args, **kwargs: {}
sys.modules["splash_receive"] = fake_splash_receive

# Pop any cached bot_loop so we re-import it with our fakes rather than getting
# the version already loaded by test_api_local_guard (which imports api_server
# and brings in the full real module stack via sys.modules).
sys.modules.pop("bot_loop", None)
import bot_loop

for _name, _module in _ORIGINAL_MODULES.items():
    if _module is None:
        sys.modules.pop(_name, None)
    else:
        sys.modules[_name] = _module


class ProbeAnchorTests(unittest.TestCase):
    def setUp(self):
        # When run alongside other test files (e.g. test_bot_loop_recovery_mode)
        # bot_loop may already be imported with a different cfg object.  Patch
        # bot_loop.cfg so this test file's _FakeCfg values are always active,
        # regardless of import order.
        self._cfg_patcher = patch.object(bot_loop, "cfg", fake_config.cfg)
        self._cfg_patcher.start()
        # This legacy suite isolates probe anchoring and offer-count mechanics.
        # Post-TibetSwap confidence gating has dedicated coverage, so admit the
        # already-authorized mutation phase here instead of leaving every
        # partial BotLoop fixture blocked before the behavior under test.
        self._effect_gate_patcher = patch.object(
            bot_loop.BotLoop, "_enter_runtime_effect_phase", return_value=True
        )
        self._effect_gate_patcher.start()
        # The real check reads a process-wide safety gate other tests may close.
        self._cancel_wait_patcher = patch.object(
            bot_loop.BotLoop,
            "_wallet_mutations_wait_on_unresolved_operation",
            return_value=False,
        )
        self._cancel_wait_patcher.start()

    def tearDown(self):
        self._cancel_wait_patcher.stop()
        self._effect_gate_patcher.stop()
        self._cfg_patcher.stop()

    def test_submitted_cancel_retry_keeps_bot_alive_for_next_proof_poll(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        loop.offer_manager.retry_failed_cancels = lambda **_kw: -1
        events = []
        stop_calls = []

        with (
            patch.object(loop, "_enter_runtime_effect_phase", return_value=True),
            patch.object(
                loop,
                "stop",
                side_effect=lambda wait=True: stop_calls.append(wait),
            ),
            patch.object(
                bot_loop,
                "log_event",
                side_effect=lambda level, event, message, data=None: events.append(
                    (level, event, message, data)
                ),
            ),
        ):
            self.assertFalse(loop._run_cancel_retry_pass())

        self.assertTrue(
            any(
                event == "cancel_retry_waiting_for_confirmation"
                for _, event, _, _ in events
            )
        )
        self.assertEqual(stop_calls, [])
        self.assertTrue(loop._running)

    def test_exhausted_cancel_retry_is_reported_and_blocks_offer_creation(self):
        loop = bot_loop.BotLoop()
        loop.offer_manager._max_cancel_retries = 5
        loop.offer_manager._pending_cancel_retries = {
            "retryable": {"attempts": 2, "first_failed": 1},
            "exhausted": {"attempts": 5, "first_failed": 2},
        }
        alerts = []

        with patch.object(
            loop,
            "_emit_alert",
            side_effect=lambda *args, **kwargs: alerts.append((args, kwargs)),
        ):
            health = loop._get_cancel_retry_health()
            blocked = loop._apply_cancel_retry_health_alert(health)

        self.assertEqual(health["total"], 2)
        self.assertEqual(health["retryable"], 1)
        self.assertEqual(health["exhausted"], 1)
        self.assertEqual(health["exhausted_trade_ids"], ["exhausted"])
        self.assertTrue(blocked)
        self.assertEqual(alerts[0][0][1], "error")
        self.assertIn("retry limit", alerts[0][0][3])

        diagnostics = loop._get_requote_diagnostics()
        self.assertEqual(diagnostics["cancel_retry_total"], 2)
        self.assertEqual(diagnostics["pending_cancel_retries"], 1)
        self.assertEqual(diagnostics["exhausted_cancel_failures"], 1)

    def test_exact_cancel_settlement_window_is_the_only_deferred_safety_stop(self):
        import database as runtime_database

        loop = bot_loop.BotLoop()
        loop._running = True
        operation_id = "cancel:" + ("a" * 64)
        loop.offer_manager.get_active_cancel_settlement_operation = lambda: operation_id

        with (
            patch.object(
                runtime_database,
                "get_runtime_safety_latch",
                return_value={
                    "state": "tripped",
                    "generation": 7,
                    "reason_code": "UNRESOLVED_OPERATIONS",
                },
                create=True,
            ),
            patch.object(
                runtime_database,
                "get_unresolved_offer_operation_blockers",
                return_value=[{"operation_id": operation_id}],
                create=True,
            ),
        ):
            self.assertTrue(
                loop.can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS")
            )
            self.assertFalse(
                loop.can_defer_mutation_safety_stop("WALLET_IDENTITY_MISMATCH")
            )

        with (
            patch.object(
                runtime_database,
                "get_runtime_safety_latch",
                return_value={
                    "state": "tripped",
                    "generation": 7,
                    "reason_code": "UNRESOLVED_OPERATIONS",
                },
                create=True,
            ),
            patch.object(
                runtime_database,
                "get_unresolved_offer_operation_blockers",
                return_value=[{"operation_id": "cancel:" + ("b" * 64)}],
                create=True,
            ),
        ):
            self.assertFalse(
                loop.can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS")
            )

        bulk_operation_ids = [
            "cancel:" + ("a" * 64),
            "cancel:" + ("b" * 64),
        ]
        loop.offer_manager.get_active_cancel_settlement_operation = lambda: (
            bulk_operation_ids[0]
        )
        loop.offer_manager._sage_bulk_cancel_manifest_for_blockers = lambda blockers: (
            {"cohort_id": "cancel-cohort:test"}
            if [row["operation_id"] for row in blockers] == bulk_operation_ids
            else None
        )
        with (
            patch.object(
                runtime_database,
                "get_runtime_safety_latch",
                return_value={
                    "state": "tripped",
                    "generation": 7,
                    "reason_code": "UNRESOLVED_OPERATIONS",
                },
                create=True,
            ),
            patch.object(
                runtime_database,
                "get_unresolved_offer_operation_blockers",
                return_value=[
                    {"operation_id": operation_id}
                    for operation_id in bulk_operation_ids
                ],
                create=True,
            ),
        ):
            self.assertTrue(
                loop.can_defer_mutation_safety_stop("UNRESOLVED_OPERATIONS")
            )

    def test_cycle_aborts_before_wallet_sync_when_stop_requested_during_price_fetch(
        self,
    ):
        loop = bot_loop.BotLoop()
        loop._running = True

        def _stop_after_market_refresh(*args, **kwargs):
            del args, kwargs
            loop._running = False
            return types.SimpleNamespace(
                confidence=types.SimpleNamespace(
                    trusted_midpoint=Decimal("1.10"), state="GREEN"
                )
            )

        class _FailingSyncOfferManager(_DummyOfferManager):
            def sync_from_wallet(self):
                raise AssertionError("wallet sync should not run after stop")

        loop.offer_manager = _FailingSyncOfferManager()

        with (
            patch.object(
                loop,
                "_refresh_offer_book_market",
                side_effect=_stop_after_market_refresh,
            ),
            patch.object(bot_loop, "log_event"),
        ):
            loop._run_one_cycle()

        self.assertEqual(loop._current_cycle_step, "idle")

    def test_watchdog_warning_noise_is_suppressed_between_milestones(self):
        loop = bot_loop.BotLoop()
        loop._watchdog_persistence_threshold = 5
        loop._watchdog_auto_heal_threshold = 10
        loop._watchdog_repeat_warning_interval = 12

        self.assertTrue(
            loop._should_log_watchdog_operator_warning(
                is_error=False,
                streak=5,
            )
        )
        self.assertFalse(
            loop._should_log_watchdog_operator_warning(
                is_error=False,
                streak=6,
            )
        )
        self.assertFalse(
            loop._should_log_watchdog_operator_warning(
                is_error=False,
                streak=9,
            )
        )
        self.assertTrue(
            loop._should_log_watchdog_operator_warning(
                is_error=False,
                streak=10,
            )
        )
        self.assertFalse(
            loop._should_log_watchdog_operator_warning(
                is_error=False,
                streak=11,
            )
        )
        self.assertTrue(
            loop._should_log_watchdog_operator_warning(
                is_error=False,
                streak=22,
            )
        )
        self.assertTrue(
            loop._should_log_watchdog_operator_warning(
                is_error=True,
                streak=6,
            )
        )

    def test_probe_offer_state_marks_dexie_pending_as_taken(self):
        loop = bot_loop.BotLoop()

        with (
            patch.object(bot_loop, "get_offer", return_value={"dexie_id": "dexie-buy"}),
            patch.object(bot_loop, "get_offer_detail", return_value={"status": 1}),
        ):
            state = loop._classify_probe_offer("buy", "probe-buy", {"probe-buy"})

        self.assertFalse(state["confirmable"])
        self.assertTrue(state["taken"])
        self.assertEqual(state["reason"], "dexie_pending")

    def test_confirmed_probe_revalidation_rearms_dexie_pending_edge(self):
        loop = bot_loop.BotLoop()
        loop._running = False
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "confirmed_at": 1000.0,
                "launched_at": 990.0,
                "buy_tid": "probe-buy",
                "sell_tid": "probe-sell",
            }
        )

        calls = []

        def _fake_process(
            current_buy_ids, current_sell_ids, arb_gap, force_refresh=False
        ):
            calls.append(
                (set(current_buy_ids), set(current_sell_ids), arb_gap, force_refresh)
            )
            return {
                "buy_ids": set(current_buy_ids),
                "sell_ids": set(current_sell_ids),
                "sniper_fired": False,
            }

        loop._process_active_probe = _fake_process

        def _fake_get_offer(tid):
            return {"dexie_id": f"dexie-{tid}"}

        def _fake_get_detail(dexie_id, **kwargs):
            del kwargs
            status = 1 if dexie_id == "dexie-probe-buy" else 0
            return {"status": status}

        with (
            patch.object(bot_loop, "get_offer", side_effect=_fake_get_offer),
            patch.object(bot_loop, "get_offer_detail", side_effect=_fake_get_detail),
            patch.object(bot_loop.time, "time", return_value=1010.0),
        ):
            buy_ids, sell_ids, rearmed = loop._revalidate_confirmed_probe_edges(
                {"probe-buy"},
                {"probe-sell"},
                Decimal("125"),
            )

        self.assertEqual(buy_ids, {"probe-buy"})
        self.assertEqual(sell_ids, {"probe-sell"})
        self.assertTrue(rearmed)
        self.assertTrue(loop._probe_state["active"])
        self.assertEqual(loop._probe_state["confirmed_at"], 0)
        self.assertEqual(len(calls), 1)

    def test_pending_probe_does_not_confirm_after_max_attempts(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        loop._probe_state.update(
            {
                "active": True,
                "buy_tid": "probe-buy",
                "sell_tid": "probe-sell",
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
                "tibet_price": Decimal("1.10"),
                "attempt": 5,
                "max_attempts": 5,
                "launched_at": 1000.0,
            }
        )

        created = []

        def _try_snipe_single(side, price, arb_gap):
            created.append((side, price, arb_gap))
            return [{"trade_id": f"new-{side}"}]

        loop.sniper.try_snipe_single = _try_snipe_single
        loop.sniper._last_snipe_time = 0

        with (
            patch.object(
                loop,
                "_watch_active_probe_window",
                return_value=({"probe-buy"}, {"probe-sell"}),
            ),
            patch.object(
                loop,
                "_probe_hold_seconds_remaining",
                return_value=0.0,
            ),
            patch.object(
                bot_loop,
                "get_offer",
                return_value={"dexie_id": "dexie-probe"},
            ),
            patch.object(
                bot_loop,
                "get_offer_detail",
                return_value={"status": 1},
            ),
            patch.object(
                loop,
                "_get_market_aware_probe_prices",
                return_value={
                    "buy_price": Decimal("1.00"),
                    "sell_price": Decimal("1.20"),
                    "overall_best_bid": Decimal("0"),
                    "overall_best_ask": Decimal("0"),
                },
            ),
        ):
            result = loop._process_active_probe(set(), set(), Decimal("125"))

        self.assertTrue(loop._probe_state["active"])
        self.assertIsNone(loop._probe_state["confirmed_price"])
        self.assertEqual(loop._probe_state["attempt"], 6)
        self.assertEqual(result["sniper_fired"], True)
        self.assertEqual([side for side, _, _ in created], ["sell", "buy"])

    def test_full_ladder_does_not_rearm_missing_lingering_probe(self):
        loop = bot_loop.BotLoop()
        loop._running = False
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "confirmed_at": 1000.0,
                "launched_at": 990.0,
                "buy_tid": "probe-buy",
                "sell_tid": "probe-sell",
            }
        )

        def _fail_revalidate(*args, **kwargs):
            raise AssertionError(
                "confirmed probe revalidation should not run for a full ladder"
            )

        loop._revalidate_confirmed_probe_edges = _fail_revalidate

        loop._create_offers_if_needed(
            Decimal("1.10"),
            current_buy_count=fake_config.cfg.MAX_ACTIVE_BUY_OFFERS,
            current_sell_count=fake_config.cfg.MAX_ACTIVE_SELL_OFFERS,
            current_buy_ids={"b1", "b2", "b3", "b4"},
            current_sell_ids={"s1", "s2", "s3", "s4"},
            arb_gap=Decimal("1"),
        )

    def test_adaptive_target_caps_short_side_to_verified_live_count_without_spares(
        self,
    ):
        loop = bot_loop.BotLoop()
        loop.coin_manager._tier_spares = {
            "xch": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
            "cat": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
        }

        with patch.object(fake_config.cfg, "ADAPTIVE_LADDER_TARGETS", True):
            targets = loop._get_adaptive_offer_targets(
                Decimal("1.10"),
                current_buy_count=4,
                current_sell_count=2,
            )

        self.assertEqual(targets["buy"], 4)
        self.assertEqual(targets["sell"], 2)

    def test_suspended_refresh_slots_do_not_drop_the_target_below_live_offers(self):
        # Live 2026-11-25 18:47: six mid sell refresh children could not find
        # a coin and their slots were suspended while the six offers they
        # replace stayed live, so the target fell to 18 under a full 24-offer
        # book and the watchdog warned about a count mismatch.
        loop = bot_loop.BotLoop()
        loop.coin_manager._tier_spares = {
            "xch": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
            "cat": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
        }
        loop.offer_manager.get_suspended_slot_count = lambda side: (
            2 if side == "sell" else 0
        )
        full = fake_config.cfg.MAX_ACTIVE_SELL_OFFERS

        for adaptive in (True, False):
            with patch.object(fake_config.cfg, "ADAPTIVE_LADDER_TARGETS", adaptive):
                targets = loop._get_adaptive_offer_targets(
                    Decimal("1.10"),
                    current_buy_count=fake_config.cfg.MAX_ACTIVE_BUY_OFFERS,
                    current_sell_count=full,
                )
            self.assertEqual(targets["sell"], full)

    def test_suspended_empty_slots_still_lower_the_target(self):
        loop = bot_loop.BotLoop()
        loop.offer_manager.get_suspended_slot_count = lambda side: (
            2 if side == "sell" else 0
        )
        full = fake_config.cfg.MAX_ACTIVE_SELL_OFFERS

        with patch.object(fake_config.cfg, "ADAPTIVE_LADDER_TARGETS", False):
            targets = loop._get_adaptive_offer_targets(
                Decimal("1.10"),
                current_buy_count=fake_config.cfg.MAX_ACTIVE_BUY_OFFERS,
                current_sell_count=full - 2,
            )

        self.assertEqual(targets["sell"], full - 2)

    def test_adaptive_target_allows_regrowth_only_for_available_spares(self):
        loop = bot_loop.BotLoop()
        loop.coin_manager._tier_spares = {
            "xch": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
            "cat": {"inner": 2, "mid": 0, "outer": 0, "extreme": 0},
        }

        with patch.object(fake_config.cfg, "ADAPTIVE_LADDER_TARGETS", True):
            targets = loop._get_adaptive_offer_targets(
                Decimal("1.10"),
                current_buy_count=4,
                current_sell_count=2,
            )

        self.assertEqual(targets["sell"], 4)

    def test_local_expiry_rebuild_guard_overrides_zero_spare_adaptive_cap(self):
        loop = bot_loop.BotLoop()
        loop.coin_manager._tier_spares = {
            "xch": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
            "cat": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
        }
        loop._adaptive_target_backoff_until["sell"] = 1300.0

        with (
            patch.object(fake_config.cfg, "ADAPTIVE_LADDER_TARGETS", True),
            patch.object(bot_loop.time, "time", return_value=1000.0),
            patch.object(
                bot_loop,
                "get_offers_by_trade_ids",
                return_value=[
                    {"trade_id": "expired-sell", "side": "sell", "tier": "mid"},
                    {"trade_id": "expired-probe", "side": "sell", "tier": "sniper"},
                ],
            ),
        ):
            marked = loop._mark_local_expiry_rebuild_needed({"expired-sell"})
            targets = loop._get_adaptive_offer_targets(
                Decimal("1.10"),
                current_buy_count=4,
                current_sell_count=1,
            )

        self.assertEqual(marked, {"sell": 1})
        self.assertEqual(loop._adaptive_target_backoff_until["sell"], 0.0)
        self.assertGreater(loop._expiry_rebuild_until["sell"], 1000.0)
        self.assertEqual(targets["sell"], 4)

    def test_confirmed_fills_clear_db_only_backoff_before_rebuild_targeting(self):
        loop = bot_loop.BotLoop()
        loop._adaptive_target_backoff_until["sell"] = 1300.0
        loop.coin_manager._tier_spares = {
            "xch": {"inner": 0, "mid": 0, "outer": 0, "extreme": 0},
            "cat": {"inner": 2, "mid": 0, "outer": 0, "extreme": 0},
        }

        with (
            patch.object(fake_config.cfg, "ADAPTIVE_LADDER_TARGETS", True),
            patch.object(bot_loop.time, "time", return_value=1000.0),
        ):
            loop._clear_adaptive_target_backoff_for_confirmed_fills(
                buy_fills=[],
                sell_fills=[{"trade_id": "filled-sell"}],
            )
            targets = loop._get_adaptive_offer_targets(
                Decimal("1.10"),
                current_buy_count=4,
                current_sell_count=2,
            )

        self.assertEqual(loop._adaptive_target_backoff_until["sell"], 0.0)
        self.assertEqual(targets["sell"], 4)

    def test_wallet_missing_db_offers_are_parked_after_confirmation_grace(self):
        loop = bot_loop.BotLoop()
        now_ts = 1000.0
        old_created = datetime.fromtimestamp(now_ts - 180, timezone.utc).isoformat()
        fresh_created = datetime.fromtimestamp(now_ts - 20, timezone.utc).isoformat()
        loop.offer_manager._recently_created = {
            "old-sell": now_ts - 180,
            "fresh-sell": now_ts - 20,
        }
        loop.offer_manager._offer_details_cache = {
            "old-sell": {"side": "sell"},
            "fresh-sell": {"side": "sell"},
        }

        with patch.object(bot_loop, "log_event") as log_event_mock:
            result = loop._retire_wallet_missing_db_offers(
                db_buy_offers=[],
                db_sell_offers=[
                    {
                        "trade_id": "old-sell",
                        "created_at": old_created,
                        "tier": "inner",
                    },
                    {
                        "trade_id": "fresh-sell",
                        "created_at": fresh_created,
                        "tier": "inner",
                    },
                    {
                        "trade_id": "visible-sell",
                        "created_at": old_created,
                        "tier": "inner",
                    },
                ],
                wallet_buy_ids=set(),
                wallet_sell_ids={"visible-sell"},
                wallet_sync_fresh=True,
                now_ts=now_ts,
            )

        self.assertEqual(result["sell"], set())
        self.assertEqual(result["buy"], set())
        self.assertIn("old-sell", loop.offer_manager._recently_created)
        self.assertIn("fresh-sell", loop.offer_manager._recently_created)
        self.assertEqual(loop._adaptive_target_backoff_until["sell"], 0.0)
        parked_events = [
            call
            for call in log_event_mock.call_args_list
            if call.args[1] == "db_only_offer_unproven"
        ]
        self.assertEqual(len(parked_events), 1)
        self.assertEqual(parked_events[0].args[0], "info")

    def test_wallet_missing_elapsed_offer_retires_only_after_authoritative_proof(self):
        loop = bot_loop.BotLoop()
        now_ts = 1000.0
        created_at = datetime.fromtimestamp(now_ts - 180, timezone.utc).isoformat()
        expires_at = datetime.fromtimestamp(now_ts - 60, timezone.utc).isoformat()
        fake_reconciliation = types.ModuleType("offer_reconciliation")
        fake_reconciliation.EXPIRED_PROVEN = "EXPIRED_PROVEN"
        fake_reconciliation.FILLED_PROVEN = "FILLED_PROVEN"
        fake_reconciliation.CANCELLED_PROVEN = "CANCELLED_PROVEN"
        fake_reconciliation.reconcile_offer = unittest.mock.Mock(
            return_value={
                "applied": True,
                "classification": "EXPIRED_PROVEN",
                "reason_code": "AUTHORITATIVE_EXPIRY_PROOF",
            }
        )

        with (
            patch.dict(
                sys.modules,
                {
                    "database": fake_database,
                    "offer_reconciliation": fake_reconciliation,
                },
            ),
            patch.object(
                fake_database,
                "get_offer_intent_by_trade_id",
                return_value={"intent_id": "intent-expired-sell"},
                create=True,
            ),
            patch.object(
                fake_database,
                "get_unresolved_offer_operation_blockers",
                return_value=[],
                create=True,
            ),
            patch.object(bot_loop, "log_event") as log_event_mock,
        ):
            result = loop._retire_wallet_missing_db_offers(
                db_buy_offers=[],
                db_sell_offers=[
                    {
                        "trade_id": "expired-sell",
                        "created_at": created_at,
                        "expires_at": expires_at,
                        "tier": "inner",
                    }
                ],
                wallet_buy_ids=set(),
                wallet_sell_ids=set(),
                wallet_sync_fresh=True,
                now_ts=now_ts,
            )

        self.assertEqual(result["sell"], {"expired-sell"})
        fake_reconciliation.reconcile_offer.assert_called_once_with(
            "intent-expired-sell"
        )
        self.assertTrue(
            any(
                call.args[1] == "db_only_offer_authoritatively_reconciled"
                for call in log_event_mock.call_args_list
            )
        )

    def test_wallet_missing_submitted_cancel_is_left_for_fence_settlement(self):
        loop = bot_loop.BotLoop()
        now_ts = 1000.0
        created_at = datetime.fromtimestamp(now_ts - 180, timezone.utc).isoformat()
        expires_at = datetime.fromtimestamp(now_ts - 60, timezone.utc).isoformat()
        fake_reconciliation = types.ModuleType("offer_reconciliation")
        fake_reconciliation.EXPIRED_PROVEN = "EXPIRED_PROVEN"
        fake_reconciliation.FILLED_PROVEN = "FILLED_PROVEN"
        fake_reconciliation.CANCELLED_PROVEN = "CANCELLED_PROVEN"
        fake_reconciliation.reconcile_offer = unittest.mock.Mock()

        with (
            patch.dict(
                sys.modules,
                {
                    "database": fake_database,
                    "offer_reconciliation": fake_reconciliation,
                },
            ),
            patch.object(
                fake_database,
                "get_unresolved_offer_operation_blockers",
                return_value=[
                    {
                        "operation_type": "CANCEL",
                        "operation_id": "cancel:expired-sell",
                    }
                ],
                create=True,
            ),
            patch.object(
                fake_database,
                "get_offer_intent_by_trade_id",
                return_value={"intent_id": "intent-expired-sell"},
                create=True,
            ),
            patch.object(bot_loop, "log_event"),
        ):
            result = loop._retire_wallet_missing_db_offers(
                db_buy_offers=[],
                db_sell_offers=[
                    {
                        "trade_id": "expired-sell",
                        "created_at": created_at,
                        "expires_at": expires_at,
                        "tier": "inner",
                    }
                ],
                wallet_buy_ids=set(),
                wallet_sell_ids=set(),
                wallet_sync_fresh=True,
                now_ts=now_ts,
            )

        self.assertEqual(result["sell"], set())
        fake_reconciliation.reconcile_offer.assert_not_called()

    def test_orphan_offer_cleanup_relocks_without_absence_terminalization(self):
        loop = bot_loop.BotLoop()
        updates = []

        def _update_offer_status(trade_id, status):
            updates.append((trade_id, status))
            return True

        with (
            patch.dict(sys.modules, {"database": fake_database, "wallet": fake_wallet}),
            patch.object(
                fake_database,
                "get_unlinked_open_offer_coins",
                return_value=[
                    {"trade_id": "dead-sell", "coin_id": "0xcoin", "side": "sell"}
                ],
                create=True,
            ),
            patch.object(
                fake_database, "lock_coin", return_value=True, create=True
            ) as lock_coin,
            patch.object(
                fake_database, "update_offer_status", side_effect=_update_offer_status
            ),
            patch.object(fake_wallet, "get_all_offers", return_value=[]),
            patch.object(bot_loop.time, "time", return_value=1000.0),
            patch.object(bot_loop, "log_event"),
        ):
            loop._repair_unlinked_offer_coins()

        self.assertEqual(updates, [])
        lock_coin.assert_called_once_with("0xcoin", "dead-sell")
        self.assertEqual(loop._adaptive_target_backoff_until["sell"], 0.0)
        self.assertEqual(loop._adaptive_target_backoff_until["buy"], 0.0)

    def test_daily_reconcile_recent_db_only_offers_are_visibility_info(self):
        loop = bot_loop.BotLoop()
        now_ts = 1000.0
        old_created = datetime.fromtimestamp(now_ts - 180, timezone.utc).isoformat()
        fresh_created = datetime.fromtimestamp(now_ts - 20, timezone.utc).isoformat()
        db_open = [
            {"trade_id": f"visible-{idx}", "created_at": old_created, "tier": "inner"}
            for idx in range(4)
        ] + [
            {"trade_id": f"fresh-{idx}", "created_at": fresh_created, "tier": "inner"}
            for idx in range(4)
        ]
        wallet_open = [
            {"trade_id": f"visible-{idx}", "status": "PENDING_ACCEPT"}
            for idx in range(4)
        ]

        with (
            patch.dict(sys.modules, {"database": fake_database}),
            patch.object(fake_database, "get_open_offers", return_value=db_open),
            patch.object(bot_loop, "get_all_offers", return_value=wallet_open),
            patch.object(bot_loop.time, "time", return_value=now_ts),
            patch.object(bot_loop, "log_event") as log_event_mock,
        ):
            loop._maybe_run_daily_reconcile()

        event_keys = [
            (call.args[0], call.args[1]) for call in log_event_mock.call_args_list
        ]
        self.assertIn(("info", "daily_reconcile_count_pending_visibility"), event_keys)
        self.assertNotIn(("warning", "daily_reconcile_count_mismatch"), event_keys)

    def test_immediate_sweep_protection_pauses_filled_side_same_cycle(self):
        loop = bot_loop.BotLoop()
        loop._sweep_protection = {}

        buy_fills = [
            {"trade_id": "buy-1"},
            {"trade_id": "buy-2"},
            {"trade_id": "buy-3"},
        ]

        with (
            patch.object(fake_config.cfg, "SWEEP_MIN_FILLS", 3, create=True),
            patch.object(fake_config.cfg, "SWEEP_PROTECTION_SECS", 90, create=True),
            patch.object(bot_loop.time, "time", return_value=1000.0),
        ):
            protected = loop._apply_immediate_sweep_protection(buy_fills, [])

        self.assertEqual(protected, {"buy"})
        self.assertEqual(loop._sweep_protection["buy"], 1090.0)
        self.assertNotIn("sell", loop._sweep_protection)

    def test_probe_hold_requires_min_age_before_confirmation(self):
        loop = bot_loop.BotLoop()

        loop._probe_state.update(
            {
                "active": True,
                "launched_at": 1000.0,
            }
        )

        self.assertFalse(loop._probe_has_matured(now_ts=1025.0))
        self.assertTrue(loop._probe_has_matured(now_ts=1030.0))
        self.assertAlmostEqual(
            loop._probe_hold_seconds_remaining(now_ts=1012.5),
            17.5,
        )

    def test_probe_cleanup_linger_uses_latest_probe_anchor(self):
        loop = bot_loop.BotLoop()
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_at": 1000.0,
                "launched_at": 980.0,
            }
        )

        self.assertAlmostEqual(
            loop._probe_cleanup_seconds_remaining(now_ts=1200.0),
            400.0,
        )

        loop._probe_state["launched_at"] = 1500.0
        self.assertAlmostEqual(
            loop._probe_cleanup_seconds_remaining(now_ts=1600.0),
            500.0,
        )

    def test_get_probe_anchored_mid_uses_side_probe_edge(self):
        loop = bot_loop.BotLoop()
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
            }
        )

        buy_mid = loop._get_probe_anchored_mid("buy", Decimal("1.10"))
        sell_mid = loop._get_probe_anchored_mid("sell", Decimal("1.10"))

        self.assertEqual(
            buy_mid,
            Decimal("1.02") / Decimal("0.97"),
        )
        self.assertEqual(
            sell_mid,
            Decimal("1.18") / Decimal("1.03"),
        )

    def test_market_aware_probe_prices_clamp_crossed_book_to_amm_safe_edge(self):
        loop = bot_loop.BotLoop()
        loop.market_intel.orderbook = {
            "overall_best_bid": Decimal("0.999"),
            "overall_best_ask": Decimal("1.001"),
        }

        prices = loop._get_market_aware_probe_prices(
            Decimal("1.0"),
            Decimal("50"),
        )

        self.assertEqual(
            prices["buy_price"],
            Decimal("1.0") / Decimal("1.005"),
        )
        self.assertEqual(
            prices["sell_price"],
            Decimal("1.0") * Decimal("1.005"),
        )

    def test_market_aware_probe_prices_clamp_wallet_edges_to_amm_safe_edge(self):
        loop = bot_loop.BotLoop()
        loop.market_intel.orderbook = {
            "overall_best_bid": Decimal("0.990"),
            "overall_best_ask": Decimal("1.010"),
        }

        prices = loop._get_market_aware_probe_prices(
            Decimal("1.0"),
            Decimal("50"),
            offer_edges={
                "our_best_bid": "1.003",
                "our_best_ask": "0.997",
            },
        )

        self.assertEqual(
            prices["buy_price"],
            Decimal("1.0") / Decimal("1.005"),
        )
        self.assertEqual(
            prices["sell_price"],
            Decimal("1.0") * Decimal("1.005"),
        )

    def test_probe_retry_backoff_steps_away_from_previous_probe(self):
        loop = bot_loop.BotLoop()

        self.assertEqual(
            loop._apply_probe_retry_backoff(
                "buy",
                Decimal("1.2000"),
                Decimal("1.2000"),
            ),
            Decimal("1.2000") / Decimal("1.005"),
        )
        self.assertEqual(
            loop._apply_probe_retry_backoff(
                "sell",
                Decimal("1.1800"),
                Decimal("1.1800"),
            ),
            Decimal("1.1800") * Decimal("1.005"),
        )

    def test_watch_active_probe_window_uses_fast_polling(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        loop._probe_state.update(
            {
                "active": True,
                "buy_tid": "probe-buy",
                "sell_tid": "probe-sell",
                "launched_at": 1000.0,
            }
        )

        with (
            patch.object(
                loop,
                "_refresh_live_offer_ids_from_wallet",
                side_effect=[
                    ({"probe-buy"}, {"probe-sell"}),
                    ({"probe-buy"}, {"probe-sell"}),
                ],
            ),
            patch.object(
                loop,
                "_probe_hold_seconds_remaining",
                side_effect=[25.0, 0.0],
            ),
            patch("bot_loop.time.sleep") as sleep_mock,
        ):
            buy_ids, sell_ids = loop._watch_active_probe_window(
                set(),
                set(),
                force_refresh=True,
            )

        self.assertEqual(buy_ids, {"probe-buy"})
        self.assertEqual(sell_ids, {"probe-sell"})
        sleep_mock.assert_called_once_with(5.0)

    def test_process_active_probe_confirms_after_fast_watch(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        loop._probe_state.update(
            {
                "active": True,
                "buy_tid": "probe-buy",
                "sell_tid": "probe-sell",
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
                "tibet_price": Decimal("1.10"),
                "launched_at": 1000.0,
            }
        )

        with (
            patch.object(
                loop,
                "_watch_active_probe_window",
                return_value=({"probe-buy"}, {"probe-sell"}),
            ),
            patch.object(
                loop,
                "_probe_hold_seconds_remaining",
                return_value=0.0,
            ),
        ):
            result = loop._process_active_probe(set(), set(), Decimal("500"))

        self.assertFalse(loop._probe_state["active"])
        self.assertEqual(loop._probe_state["confirmed_price"], Decimal("1.10"))
        self.assertEqual(result["buy_ids"], {"probe-buy"})
        self.assertEqual(result["sell_ids"], {"probe-sell"})

    def test_create_offers_if_needed_applies_probe_anchor_per_side(self):
        loop = bot_loop.BotLoop()
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
            }
        )

        loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        create_calls = loop.offer_manager.create_calls
        self.assertEqual(len(create_calls), 2)

        buy_call = next(call for call in create_calls if call[0] == "buy")
        sell_call = next(call for call in create_calls if call[0] == "sell")

        self.assertEqual(
            buy_call[1],
            Decimal("1.02") / Decimal("0.97"),
        )
        self.assertEqual(
            sell_call[1],
            Decimal("1.18") / Decimal("1.03"),
        )

    def test_no_free_ladder_slot_means_no_create_attempt(self):
        # Live 2026-12-17: an empty plan fell back to slots 0..n, which were
        # all taken, so 7,060 creates failed overnight and the bot reported a
        # stalled wallet every few hours.
        loop = bot_loop.BotLoop()
        loop.offer_manager.get_replenishment_slots = lambda *_a, **_k: []

        with patch.object(bot_loop, "log_event") as logged:
            loop._create_offers_if_needed(Decimal("1.10"), 0, 0)
            loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        self.assertEqual(loop.offer_manager.create_calls, [])
        self.assertFalse(loop._recovery_state.get("cycle_create_stalled"))
        waits = [c for c in logged.call_args_list if c.args[1] == "create_no_free_slot"]
        self.assertEqual(len(waits), 2)  # once per side, not once per cycle

    def _sell_refill(self, taken_down, mid):
        """Refill three free sell slots on a ladder priced at 1.00."""
        loop = bot_loop.BotLoop()
        om = loop.offer_manager
        om.get_replenishment_slots = lambda *_a, **_k: [3, 7, 9]
        om.reprice_slots = lambda side: set(taken_down) if side == "sell" else set()
        for name in ("_ladder_grid_mid", "_ladder_anchor_plain_mid"):
            setattr(loop, name, {"buy": Decimal("1"), "sell": Decimal("1")})
        live = {"s1"}
        loop._create_offers_if_needed(
            Decimal(mid), 1, 1, current_buy_ids=live, current_sell_ids=live
        )
        return [c for c in om.create_calls if c[0] == "sell"]

    def test_slots_taken_down_for_repricing_refill_at_the_current_price(self):
        # Also when the price has moved so far that ordinary refills are held:
        # waiting for a requote that itself waits for these slots would leave
        # them empty for good.
        calls = self._sell_refill({7, 9}, "1.50")

        self.assertEqual(len(calls), 1)
        _side, price, kwargs = calls[0]
        self.assertEqual(price, Decimal("1.50"))
        self.assertLessEqual(set(kwargs["slot_sequence"]), {7, 9})
        self.assertTrue(kwargs["slot_sequence"])
        self.assertFalse(kwargs["interpolate_refill_prices"])

    def test_a_repricing_refill_leaves_the_drift_baseline_alone(self):
        # Moving it to each refill's own price hid a slow drift: early batches
        # stayed at the first price and later refills were held for good.
        loop = bot_loop.BotLoop()
        om = loop.offer_manager
        om.get_replenishment_slots = lambda *_a, **_k: [3]
        om.reprice_slots = lambda side: {3} if side == "sell" else set()
        om.create_ladder = lambda mid, side, **_k: [
            {"offer_bech32": f"offer1{side}", "trade_id": f"new-{side}"}
        ]
        for name in (
            "_ladder_grid_mid",
            "_ladder_anchor_plain_mid",
            "_last_quoted_price",
            "_last_quoted_plain_mid",
        ):
            setattr(loop, name, {"buy": Decimal("1"), "sell": Decimal("1")})
        live = {"s1"}
        loop._create_offers_if_needed(
            Decimal("1.004"), 1, 1, current_buy_ids=live, current_sell_ids=live
        )

        self.assertEqual(loop._last_quoted_price["sell"], Decimal("1"))
        self.assertEqual(loop._last_quoted_plain_mid["sell"], Decimal("1"))

    def test_an_ordinary_refill_is_still_held_after_a_big_move(self):
        self.assertEqual(self._sell_refill(set(), "1.50"), [])

    def test_an_ordinary_refill_keeps_its_grid_price(self):
        ((_side, price, kwargs),) = self._sell_refill(set(), "1.001")

        self.assertEqual(price, Decimal("1"))
        self.assertTrue(kwargs["interpolate_refill_prices"])

    def test_create_offers_if_needed_passes_probe_boundaries(self):
        loop = bot_loop.BotLoop()
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "confirmed_at": 1000.0,
                "launched_at": 1000.0,
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
            }
        )

        with patch("bot_loop.time.time", return_value=1100.0):
            loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        buy_call = next(
            call for call in loop.offer_manager.create_calls if call[0] == "buy"
        )
        sell_call = next(
            call for call in loop.offer_manager.create_calls if call[0] == "sell"
        )

        self.assertEqual(
            buy_call[2]["price_cap"],
            Decimal("1.02") / Decimal("1.0001"),
        )
        self.assertEqual(
            sell_call[2]["price_floor"],
            Decimal("1.18") * Decimal("1.0001"),
        )

    def test_create_offers_if_needed_keeps_deployed_probe_baseline(self):
        loop = bot_loop.BotLoop()
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
            }
        )

        def _fake_create_ladder(mid_price, side, **kwargs):
            return [
                {
                    "offer_bech32": f"offer1-{side}",
                    "trade_id": f"trade-{side}",
                }
            ]

        loop.offer_manager.create_ladder = _fake_create_ladder
        loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        self.assertEqual(
            loop._last_quoted_price["buy"],
            Decimal("1.02") / Decimal("0.97"),
        )
        self.assertEqual(
            loop._last_quoted_price["sell"],
            Decimal("1.18") / Decimal("1.03"),
        )

    def test_create_offers_if_needed_returns_created_ids_for_same_cycle_counts(self):
        loop = bot_loop.BotLoop()

        def _fake_create_ladder(mid_price, side, **kwargs):
            del mid_price, kwargs
            return [
                {
                    "offer_bech32": f"offer1-{side}",
                    "trade_id": f"trade-{side}-1",
                },
                {
                    "offer_bech32": f"offer2-{side}",
                    "trade_id": f"trade-{side}-2",
                },
            ]

        loop.offer_manager.create_ladder = _fake_create_ladder

        created_ids = loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        self.assertEqual(
            created_ids,
            {
                "buy": {"trade-buy-1", "trade-buy-2"},
                "sell": {"trade-sell-1", "trade-sell-2"},
            },
        )

    def test_create_offers_if_needed_counts_live_confirmed_probes_in_hard_cap(self):
        loop = bot_loop.BotLoop()
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "buy_tid": "probe-buy",
                "sell_tid": "probe-sell",
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
            }
        )

        loop._create_offers_if_needed(
            Decimal("1.10"),
            current_buy_count=1,
            current_sell_count=1,
            current_buy_ids={"probe-buy"},
            current_sell_ids={"probe-sell"},
        )

        buy_call = next(
            call for call in loop.offer_manager.create_calls if call[0] == "buy"
        )
        sell_call = next(
            call for call in loop.offer_manager.create_calls if call[0] == "sell"
        )
        self.assertEqual(buy_call[2]["num_offers"], 3)
        self.assertEqual(sell_call[2]["num_offers"], 3)

    def test_create_offers_if_needed_waits_for_wallet_active_pending_cancels(self):
        loop = bot_loop.BotLoop()
        loop._pending_cancel_wallet_ids_by_side = {
            "buy": set(),
            "sell": {"pending-sell"},
        }

        loop._create_offers_if_needed(
            Decimal("1.10"),
            current_buy_count=fake_config.cfg.MAX_ACTIVE_BUY_OFFERS,
            current_sell_count=2,
            current_buy_ids={"b1", "b2", "b3", "b4"},
            current_sell_ids={"s1", "s2"},
        )

        self.assertFalse(
            any(call[0] == "sell" for call in loop.offer_manager.create_calls),
            "sell creation must pause until pending cancels disappear from Sage",
        )

    def test_create_offers_if_needed_stages_large_ladder_for_publication(self):
        """Creation must not outrun durable Dexie publication and discovery.

        A live 45/44 DBX ladder was created in one cycle, while the durable
        publisher could acknowledge only 13-14 offers per cycle. The remaining
        49 then hit the fixed 90-second exact-discovery deadline and were safely
        cancelled. Stage a balanced maximum of ten new offers per cycle.
        """
        loop = bot_loop.BotLoop()

        with (
            patch.object(fake_config.cfg, "MAX_ACTIVE_BUY_OFFERS", 45),
            patch.object(fake_config.cfg, "MAX_ACTIVE_SELL_OFFERS", 44),
        ):
            loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        requested = {
            side: call[2]["num_offers"]
            for call in loop.offer_manager.create_calls
            for side in [call[0]]
        }
        self.assertEqual(requested, {"buy": 5, "sell": 5})

    def test_create_offers_if_needed_waits_for_exact_publication_discovery(self):
        loop = bot_loop.BotLoop()
        loop._publication_discovery_pending = 3

        loop._create_offers_if_needed(Decimal("1.10"), 0, 0)

        self.assertEqual(loop.offer_manager.create_calls, [])

    def test_wallet_active_pending_cancel_watchdog_queues_stale_retry(self):
        loop = bot_loop.BotLoop()
        loop.offer_manager._pending_cancel_retries = {}
        loop._pending_cancel_settle_seen = {
            "stuck-sell": {
                "side": "sell",
                "first_seen": 1000.0,
                "last_retry": 0.0,
                "retries": 0,
            },
            "gone-sell": {
                "side": "sell",
                "first_seen": 1000.0,
                "last_retry": 0.0,
                "retries": 0,
            },
        }
        loop._pending_cancel_settle_retry_secs = 300.0

        with patch.object(bot_loop.time, "time", return_value=1401.0):
            loop._track_pending_cancel_settle_watchdog(
                {
                    "buy": set(),
                    "sell": {"stuck-sell"},
                }
            )

        self.assertIn("stuck-sell", loop.offer_manager._pending_cancel_retries)
        self.assertEqual(
            loop.offer_manager._pending_cancel_retries["stuck-sell"]["attempts"],
            0,
        )
        self.assertEqual(loop._pending_cancel_settle_seen["stuck-sell"]["retries"], 1)
        self.assertNotIn("gone-sell", loop._pending_cancel_settle_seen)

    def test_pending_cancel_settle_retry_window_comes_from_config(self):
        with (
            patch.object(
                fake_config.cfg, "PENDING_CANCEL_SETTLE_RETRY_SECS", 120, create=True
            ),
            patch.object(
                fake_config.cfg, "PENDING_CANCEL_SETTLE_MAX_RETRIES", 7, create=True
            ),
        ):
            loop = bot_loop.BotLoop()

        self.assertEqual(loop._pending_cancel_settle_retry_secs, 120.0)
        self.assertEqual(loop._pending_cancel_settle_max_retries, 7)

    def test_emergency_requote_pending_cancels_are_waiting_not_failure(self):
        loop = bot_loop.BotLoop()
        loop._last_quoted_price["buy"] = Decimal("1.30")
        loop._last_quoted_plain_mid["buy"] = Decimal("1.30")
        backoffs = []
        events = []

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        loop._set_requote_failure_backoff = lambda side, reason, data=None: (
            backoffs.append((side, reason, data or {}))
        )

        with patch.object(bot_loop, "log_event", side_effect=_log_event):
            result = loop._process_emergency_requote_result(
                "buy",
                {
                    "offers": [],
                    "fully_replaced": False,
                    "replaced_count": 0,
                    "original_target_count": 24,
                    "pending_cancel_count": 24,
                    "failed_cancel_count": 0,
                },
                Decimal("1.10"),
                Decimal("1.10"),
            )

        self.assertFalse(result["any_progress"])
        self.assertEqual(backoffs, [])
        self.assertEqual(loop._last_quoted_price["buy"], Decimal("1.30"))
        self.assertTrue(
            any(
                severity == "info"
                and event_type == "emergency_requote_waiting_for_cancel_settle"
                for severity, event_type, _, _ in events
            )
        )
        self.assertFalse(
            any(
                event_type == "emergency_requote_no_progress"
                for _, event_type, _, _ in events
            )
        )

    def test_wallet_active_pending_cancel_watchdog_aggregates_retry_log(self):
        loop = bot_loop.BotLoop()
        loop.offer_manager._pending_cancel_retries = {}
        loop._pending_cancel_settle_retry_secs = 300.0
        loop._pending_cancel_settle_seen = {
            "stuck-sell-1": {
                "side": "sell",
                "first_seen": 1000.0,
                "last_retry": 0.0,
                "retries": 0,
            },
            "stuck-sell-2": {
                "side": "sell",
                "first_seen": 1000.0,
                "last_retry": 0.0,
                "retries": 0,
            },
            "stuck-sell-3": {
                "side": "sell",
                "first_seen": 1000.0,
                "last_retry": 0.0,
                "retries": 0,
            },
        }
        events = []

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        with (
            patch.object(bot_loop.time, "time", return_value=1401.0),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
        ):
            loop._track_pending_cancel_settle_watchdog(
                {
                    "buy": set(),
                    "sell": {"stuck-sell-1", "stuck-sell-2", "stuck-sell-3"},
                }
            )

        retry_events = [
            event
            for event in events
            if event[1] == "pending_cancel_settle_retry_queued"
        ]
        self.assertEqual(len(retry_events), 1)
        self.assertEqual(retry_events[0][3]["side"], "sell")
        self.assertEqual(retry_events[0][3]["queued_count"], 3)
        self.assertIn("3 sell cancel", retry_events[0][2])
        self.assertEqual(len(loop.offer_manager._pending_cancel_retries), 3)

    def test_pending_cancel_deferral_notice_suppresses_unchanged_repeats(self):
        loop = bot_loop.BotLoop()
        events = []

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        with (
            patch.object(bot_loop, "log_event", side_effect=_log_event),
            patch.object(bot_loop.time, "time", return_value=1000.0),
        ):
            first = loop._log_pending_cancel_notice(
                "warning",
                "emergency_requote_deferred_pending_cancel_settle",
                "Emergency sell requote deferred - 20 pending cancels must settle",
                side="sell",
                pending_count=20,
            )
            repeat = loop._log_pending_cancel_notice(
                "warning",
                "emergency_requote_deferred_pending_cancel_settle",
                "Emergency sell requote deferred - 20 pending cancels must settle",
                side="sell",
                pending_count=20,
            )

        with (
            patch.object(bot_loop, "log_event", side_effect=_log_event),
            patch.object(bot_loop.time, "time", return_value=1010.0),
        ):
            changed = loop._log_pending_cancel_notice(
                "warning",
                "emergency_requote_deferred_pending_cancel_settle",
                "Emergency sell requote deferred - 19 pending cancels must settle",
                side="sell",
                pending_count=19,
            )

        self.assertTrue(first)
        self.assertFalse(repeat)
        self.assertTrue(changed)
        self.assertEqual(
            [
                event[3].get("pending_count")
                for event in events
                if event[1] == "emergency_requote_deferred_pending_cancel_settle"
            ],
            [20, 19],
        )

    def test_wallet_active_pending_cancel_watchdog_uses_db_cancel_age_for_new_ids(self):
        loop = bot_loop.BotLoop()
        loop.offer_manager._pending_cancel_retries = {}
        loop._pending_cancel_settle_retry_secs = 300.0

        with (
            patch.object(bot_loop.time, "time", return_value=1401.0),
            patch.object(
                bot_loop,
                "get_offer",
                return_value={
                    "cancel_last_attempt_at": "1970-01-01T00:16:40+00:00",
                },
            ),
        ):
            loop._track_pending_cancel_settle_watchdog(
                {
                    "buy": set(),
                    "sell": {"old-sell"},
                }
            )

        self.assertIn("old-sell", loop.offer_manager._pending_cancel_retries)
        self.assertEqual(
            loop._pending_cancel_settle_seen["old-sell"]["first_seen"], 1000.0
        )

    def test_dexie_terminal_pending_cancel_releases_sage_lag_after_two_hits(self):
        loop = bot_loop.BotLoop()
        loop._pending_cancel_dexie_terminal_confirmations = 2

        def _fake_get_offer(tid):
            return {"dexie_id": f"dexie-{tid}"}

        with (
            patch.object(bot_loop, "get_offer", side_effect=_fake_get_offer),
            patch.object(
                bot_loop,
                "get_offer_detail",
                return_value={"status": bot_loop.DEXIE_STATUS_CANCELLED},
            ),
            patch.object(bot_loop.time, "time", return_value=1000.0),
        ):
            first = loop._filter_pending_cancel_wallet_ids_by_dexie(
                {
                    "buy": set(),
                    "sell": {"safe-sell"},
                }
            )

        self.assertIn(
            "safe-sell",
            first["sell"],
            "one Dexie terminal sample should not release the Sage-lag guard yet",
        )

        with (
            patch.object(bot_loop, "get_offer", side_effect=_fake_get_offer),
            patch.object(
                bot_loop,
                "get_offer_detail",
                return_value={"status": bot_loop.DEXIE_STATUS_CANCELLED},
            ),
            patch.object(bot_loop.time, "time", return_value=1001.0),
        ):
            second = loop._filter_pending_cancel_wallet_ids_by_dexie(
                {
                    "buy": set(),
                    "sell": {"safe-sell"},
                }
            )

        self.assertNotIn(
            "safe-sell",
            second["sell"],
            "two Dexie terminal samples should unblock replacement creation",
        )

    def test_dexie_active_or_completed_pending_cancel_stays_blocking(self):
        for status in (
            bot_loop.DEXIE_STATUS_ACTIVE,
            bot_loop.DEXIE_STATUS_PENDING,
            bot_loop.DEXIE_STATUS_COMPLETED,
        ):
            loop = bot_loop.BotLoop()
            loop._pending_cancel_dexie_terminal_confirmations = 2

            with (
                patch.object(
                    bot_loop, "get_offer", return_value={"dexie_id": "dexie-risky"}
                ),
                patch.object(
                    bot_loop, "get_offer_detail", return_value={"status": status}
                ),
            ):
                first = loop._filter_pending_cancel_wallet_ids_by_dexie(
                    {
                        "buy": {"risky-buy"},
                        "sell": set(),
                    }
                )
                second = loop._filter_pending_cancel_wallet_ids_by_dexie(
                    {
                        "buy": {"risky-buy"},
                        "sell": set(),
                    }
                )

            self.assertIn("risky-buy", first["buy"])
            self.assertIn(
                "risky-buy",
                second["buy"],
                f"Dexie status {status} must keep the Sage-lag guard active",
            )

    def test_forced_requote_waits_for_wallet_active_pending_cancels(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6
        loop._last_quoted_price["sell"] = Decimal("1.00")
        loop._force_requote["sell"] = True
        loop._pending_cancel_wallet_ids_by_side = {
            "buy": set(),
            "sell": {"pending-sell"},
        }

        with contextlib.redirect_stdout(io.StringIO()):
            loop._handle_requoting(Decimal("1.20"), set(), set())

        self.assertEqual(loop.offer_manager.requote_calls, [])
        self.assertTrue(
            loop._force_requote["sell"],
            "forced requote should retry after pending cancels settle",
        )

    def test_requote_skips_config_disabled_side(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6
        loop._last_quoted_price["sell"] = Decimal("1.00")
        loop._force_requote["sell"] = True

        with (
            patch.object(fake_config.cfg, "ENABLE_SELL", False),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            loop._handle_requoting(
                Decimal("1.20"),
                current_buy_ids=set(),
                current_sell_ids={"sell-live"},
            )

        self.assertEqual(loop.offer_manager.requote_calls, [])
        self.assertFalse(
            loop._force_requote["sell"],
            "disabled sell side should not keep a stale forced-requote flag",
        )

    def test_opposite_side_requote_waits_during_recent_tibet_shock_guard(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6
        loop._last_quoted_price["sell"] = Decimal("1.00")
        loop._last_tibet_shock = {
            "at": time.time(),
            "direction": "down",
            "pct": 9.68,
            "sides": ("buy",),
            "tiers": ("inner", "mid"),
        }

        with contextlib.redirect_stdout(io.StringIO()):
            loop._handle_requoting(
                Decimal("0.90"),
                current_buy_ids={"buy-live"},
                current_sell_ids={"sell-live"},
            )

        self.assertEqual(
            loop.offer_manager.requote_calls,
            [],
            "non-vulnerable sell requote should wait during a recent down-shock guard",
        )
        self.assertTrue(
            loop._force_requote["sell"],
            "deferred opposite-side requote should retry after the guard expires",
        )

    def test_mempool_price_move_refreshes_tibet_cache_and_marks_reprice(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        injected = []
        invalidated = []

        class _PriceEngine:
            def inject_tibet_reserves(self, **kwargs):
                injected.append(kwargs)
                return True

            def invalidate_tibet_cache(self):
                invalidated.append(True)

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "price_move",
                        "direction": "up",
                        "magnitude_pct": 7.684,
                        "timestamp": 123.0,
                        "delta_xch": 42,
                        "old_xch_reserve": 1000,
                        "old_tok_reserve": 5000,
                        "new_xch_reserve": 1100,
                        "new_tok_reserve": 4500,
                        "old_price_xch": 0.00017369,
                        "new_price_xch": 0.00018716,
                        "pair_id": "pair-1",
                    }
                ]

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop.price_engine = _PriceEngine()

        with (
            patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool),
            patch.object(bot_loop.time, "time", return_value=1000.0),
        ):
            loop._drain_mempool_signals(in_cycle=True)

        self.assertEqual(len(injected), 1)
        self.assertEqual(injected[0]["pair_id"], "pair-1")
        self.assertEqual(injected[0]["xch_reserve"], 1100)
        self.assertEqual(injected[0]["token_reserve"], 4500)
        self.assertFalse(invalidated)
        self.assertTrue(loop._mempool_price_refresh_needed)
        self.assertEqual(loop._watcher_data["last_change_ts"], 1000.0)
        self.assertEqual(loop._watcher_data["last_xch_reserve"], 1100)
        self.assertEqual(loop._watcher_data["last_token_reserve"], 4500)
        self.assertEqual(loop._watcher_data["last_confirmed_price_xch"], "0.00018716")

    def test_mempool_price_move_stores_raw_reserves_in_watcher_units(self):
        loop = bot_loop.BotLoop()
        loop._running = True

        class _PriceEngine:
            def inject_tibet_reserves(self, **kwargs):
                del kwargs
                return True

            def invalidate_tibet_cache(self):
                raise AssertionError(
                    "cache should not invalidate on successful injection"
                )

        loop.price_engine = _PriceEngine()
        with patch.object(bot_loop.time, "time", return_value=1000.0):
            loop._record_confirmed_price_move(
                {
                    "type": "price_move",
                    "direction": "down",
                    "magnitude_pct": 7.369,
                    "new_xch_reserve": 125660489718592,
                    "new_tok_reserve": 953680549,
                    "new_price_xch": "0.00013177",
                    "pair_id": "pair-raw",
                },
                in_cycle=False,
            )

        self.assertAlmostEqual(loop._watcher_data["last_xch_reserve"], 125.660489718592)
        self.assertAlmostEqual(loop._watcher_data["last_token_reserve"], 953680.549)
        self.assertEqual(loop._watcher_data["change_pct"], 7.369)

    def test_mempool_price_move_invalidates_cache_when_injection_misses(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        invalidated = []

        class _PriceEngine:
            def inject_tibet_reserves(self, **kwargs):
                del kwargs
                return False

            def invalidate_tibet_cache(self):
                invalidated.append(True)

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "price_move",
                        "direction": "down",
                        "magnitude_pct": 5.0,
                        "timestamp": 123.0,
                        "delta_xch": -42,
                        "new_xch_reserve": 900,
                        "new_tok_reserve": 5500,
                        "new_price_xch": 0.00016000,
                        "pair_id": "pair-2",
                    }
                ]

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop.price_engine = _PriceEngine()

        with patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertTrue(invalidated)
        self.assertFalse(loop._mempool_price_refresh_needed)

    def test_projected_imminent_swap_xch_inflow_cancels_sell_side(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        cancel_calls = []
        events = []

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "imminent_swap",
                        "direction": "up",
                        "magnitude_pct": 15.0,
                        "source": "mempool_projected_reserves",
                        "timestamp": 123.0,
                        "pool_coin_id": "pool-1",
                        "current_xch_reserve": 126_610_400_180_848,
                        "current_tok_reserve": 945_042_996,
                        "new_xch_reserve": 141_610_400_133_678,
                        "new_tok_reserve": 845_566_825,
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 20

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop._defensive_cancel_tiers = _cancel_tiers

        with (
            patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
        ):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertEqual(len(cancel_calls), 1)
        self.assertEqual(cancel_calls[0][1]["sides"], ("sell",))
        self.assertEqual(cancel_calls[0][1]["tiers"], ("inner", "mid", "outer"))
        self.assertTrue(
            any(
                event_type == "mempool_preconfirm_defensive_cancel_done"
                for _, event_type, _, _ in events
            )
        )
        self.assertEqual(loop._last_tibet_shock["sides"], ("sell",))

    def test_projected_imminent_swap_xch_outflow_cancels_buy_side(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        cancel_calls = []

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "imminent_swap",
                        "direction": "down",
                        "magnitude_pct": 7.0,
                        "source": "mempool_projected_reserves",
                        "timestamp": 123.0,
                        "pool_coin_id": "pool-1",
                        "current_xch_reserve": 141_610_400_133_678,
                        "current_tok_reserve": 845_566_825,
                        "new_xch_reserve": 135_844_800_284_611,
                        "new_tok_reserve": 881_707_825,
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 12

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop._defensive_cancel_tiers = _cancel_tiers

        with patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertEqual(len(cancel_calls), 1)
        self.assertEqual(cancel_calls[0][1]["sides"], ("buy",))
        self.assertEqual(cancel_calls[0][1]["tiers"], ("inner", "mid"))

    def test_unknown_imminent_swap_does_not_cancel_preconfirmation(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        cancel_calls = []

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "imminent_swap",
                        "direction": "unknown",
                        "magnitude_pct": 0.0,
                        "source": "mempool_detected",
                        "timestamp": 123.0,
                        "pool_coin_id": "pool-1",
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 1

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop._defensive_cancel_tiers = _cancel_tiers

        with patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertEqual(cancel_calls, [])

    def test_projected_imminent_swap_defers_while_pending_cancel_settles(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        loop._pending_cancel_wallet_ids_by_side = {
            "buy": set(),
            "sell": {"pending-sell"},
        }
        cancel_calls = []
        events = []

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "imminent_swap",
                        "direction": "up",
                        "magnitude_pct": 15.0,
                        "source": "mempool_projected_reserves",
                        "timestamp": 123.0,
                        "pool_coin_id": "pool-1",
                        "current_xch_reserve": 126_610_400_180_848,
                        "current_tok_reserve": 945_042_996,
                        "new_xch_reserve": 141_610_400_133_678,
                        "new_tok_reserve": 845_566_825,
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 20

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop._defensive_cancel_tiers = _cancel_tiers

        with (
            patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
        ):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertEqual(cancel_calls, [])
        self.assertTrue(loop._force_requote["sell"])
        self.assertTrue(
            any(
                event_type == "mempool_preconfirm_cancel_deferred_pending_cancel_settle"
                for _, event_type, _, _ in events
            )
        )

    def test_mempool_price_move_respects_configured_shock_trigger(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        original_trigger = getattr(
            fake_config.cfg, "TIBET_SHOCK_CANCEL_TRIGGER_PCT", None
        )
        fake_config.cfg.TIBET_SHOCK_CANCEL_TRIGGER_PCT = Decimal("2.5")
        cancel_calls = []

        class _PriceEngine:
            def inject_tibet_reserves(self, **kwargs):
                del kwargs
                return True

            def invalidate_tibet_cache(self):
                raise AssertionError(
                    "cache should not invalidate on successful injection"
                )

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "price_move",
                        "direction": "up",
                        "magnitude_pct": 2.0,
                        "timestamp": 123.0,
                        "delta_xch": 42,
                        "new_xch_reserve": 1100,
                        "new_tok_reserve": 4500,
                        "new_price_xch": 0.00018716,
                        "pair_id": "pair-1",
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 1

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop.price_engine = _PriceEngine()
        loop._defensive_cancel_tiers = _cancel_tiers

        try:
            with patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool):
                loop._drain_mempool_signals(in_cycle=False)
        finally:
            if original_trigger is None:
                delattr(fake_config.cfg, "TIBET_SHOCK_CANCEL_TRIGGER_PCT")
            else:
                fake_config.cfg.TIBET_SHOCK_CANCEL_TRIGGER_PCT = original_trigger

        self.assertEqual(cancel_calls, [])

    def test_mempool_defensive_cancel_skips_side_recently_repriced_within_edge(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        cancel_calls = []
        events = []
        loop._last_shock_requote = {
            "buy": {
                "at": 1000.0,
                "mid_price": "0.00015782",
                "source": "emergency_requote",
                "severity": "emergency",
            },
            "sell": {},
        }

        class _PriceEngine:
            def inject_tibet_reserves(self, **kwargs):
                del kwargs
                return True

            def invalidate_tibet_cache(self):
                raise AssertionError(
                    "cache should not invalidate on successful injection"
                )

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "price_move",
                        "direction": "down",
                        "magnitude_pct": 12.376,
                        "timestamp": 123.0,
                        "delta_xch": -42,
                        "new_xch_reserve": 900,
                        "new_tok_reserve": 5500,
                        "new_price_xch": "0.0001542795119200447629053942877",
                        "pair_id": "pair-2",
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 15

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop.price_engine = _PriceEngine()
        loop._defensive_cancel_tiers = _cancel_tiers

        with (
            patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool),
            patch.object(bot_loop.time, "time", return_value=1010.0),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
        ):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertEqual(cancel_calls, [])
        self.assertTrue(
            any(
                event_type == "mempool_defensive_cancel_suppressed_recent_requote"
                for _, event_type, _, _ in events
            )
        )
        self.assertEqual(loop._last_tibet_shock["sides"], ("buy",))

    def test_mempool_defensive_cancel_defers_while_pending_cancel_settles(self):
        loop = bot_loop.BotLoop()
        loop._running = True
        loop._pending_cancel_wallet_ids_by_side = {
            "buy": {"pending-buy"},
            "sell": set(),
        }
        cancel_calls = []
        events = []

        class _PriceEngine:
            def inject_tibet_reserves(self, **kwargs):
                del kwargs
                return True

            def invalidate_tibet_cache(self):
                raise AssertionError(
                    "cache should not invalidate on successful injection"
                )

        class _Watcher:
            def get_pending_signals(self):
                return [
                    {
                        "type": "price_move",
                        "direction": "up",
                        "magnitude_pct": 9.0,
                        "timestamp": 123.0,
                        "delta_xch": 42,
                        "new_xch_reserve": 1100,
                        "new_tok_reserve": 4500,
                        "new_price_xch": "0.00018716",
                        "pair_id": "pair-1",
                    }
                ]

        def _cancel_tiers(*args, **kwargs):
            cancel_calls.append((args, kwargs))
            return 12

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        fake_mempool = types.SimpleNamespace(_watcher_instance=_Watcher())
        loop.price_engine = _PriceEngine()
        loop._defensive_cancel_tiers = _cancel_tiers

        with (
            patch.object(bot_loop, "_mempool_watcher_mod", fake_mempool),
            patch.object(bot_loop.time, "time", return_value=1010.0),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
        ):
            loop._drain_mempool_signals(in_cycle=False)

        self.assertEqual(cancel_calls, [])
        self.assertTrue(loop._force_requote["sell"])
        self.assertTrue(
            any(
                event_type == "mempool_defensive_cancel_deferred_pending_cancel_settle"
                for _, event_type, _, _ in events
            )
        )
        self.assertEqual(loop._last_tibet_shock["sides"], ("sell",))

    def test_defensive_cancel_tiers_bypasses_storm_guard_and_counts_successes(self):
        loop = bot_loop.BotLoop()
        cancel_calls = []
        open_sells = [{"trade_id": f"sell-{idx}", "tier": "inner"} for idx in range(21)]

        class _Canceller:
            def cancel_offers(
                self,
                trade_ids,
                reason="manual",
                force_storm=False,
                skip_confirmation=False,
            ):
                cancel_calls.append(
                    {
                        "trade_ids": list(trade_ids),
                        "reason": reason,
                        "force_storm": force_storm,
                        "skip_confirmation": skip_confirmation,
                    }
                )
                return {
                    trade_id: {
                        "success": trade_id != "sell-20",
                        "error": "wallet_busy" if trade_id == "sell-20" else "",
                    }
                    for trade_id in trade_ids
                }

        def _get_open_offers(side=None, cat_asset_id=None):
            del cat_asset_id
            return open_sells if side == "sell" else []

        loop.offer_manager = _Canceller()

        with (
            patch("database.get_open_offers", side_effect=_get_open_offers),
            patch("config.cfg", fake_config.cfg),
        ):
            cancelled = loop._defensive_cancel_tiers(
                tiers=("inner", "mid", "outer"),
                sides=("sell",),
                reason="mempool_price_move_11.01pct_up",
            )

        self.assertEqual(cancelled, 20)
        self.assertEqual(len(cancel_calls), 1)
        self.assertTrue(cancel_calls[0]["force_storm"])
        self.assertTrue(cancel_calls[0]["skip_confirmation"])
        self.assertEqual(
            cancel_calls[0]["trade_ids"], [f"sell-{idx}" for idx in range(21)]
        )

    def test_probe_rearm_defers_while_pending_cancel_settles(self):
        loop = bot_loop.BotLoop()
        loop._pending_cancel_wallet_ids_by_side = {
            "buy": {"pending-buy"},
            "sell": {"pending-sell"},
        }
        events = []

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        with patch.object(bot_loop, "log_event", side_effect=_log_event):
            launch_reason = loop._defer_probe_launch_for_pending_cancel(
                "price_move (9.0% >= 2.0%)"
            )

        self.assertIsNone(launch_reason)
        self.assertTrue(
            any(
                event_type == "probe_launch_deferred_pending_cancel_settle"
                for _, event_type, _, _ in events
            )
        )

    def test_create_disabled_under_target_message_is_rate_limited(self):
        loop = bot_loop.BotLoop()
        events = []
        loop._requote_failure_backoff_until["buy"] = 1060.0

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        with (
            patch.object(bot_loop.time, "time", return_value=1000.0),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for _ in range(2):
                loop._create_offers_if_needed(
                    Decimal("1.00"),
                    1,
                    fake_config.cfg.MAX_ACTIVE_SELL_OFFERS,
                    current_buy_ids={"buy-live"},
                    current_sell_ids={
                        f"sell-{idx}"
                        for idx in range(fake_config.cfg.MAX_ACTIVE_SELL_OFFERS)
                    },
                )

        disabled_events = [
            event for event in events if event[1] == "create_disabled_buy_under_target"
        ]
        self.assertEqual(len(disabled_events), 1)

    def test_pending_legacy_mempool_signal_reprices_from_offer_book(self):
        loop = bot_loop.BotLoop()
        loop._mempool_price_refresh_needed = True
        arb_updates = []

        class _RiskManager:
            def update_arb_gap(self, arb_gap):
                arb_updates.append(arb_gap)

        loop.risk_manager = _RiskManager()

        market_result = types.SimpleNamespace(
            confidence=types.SimpleNamespace(
                trusted_midpoint=Decimal("1.25"), state="GREEN"
            )
        )
        with patch.object(
            loop, "_refresh_offer_book_market", return_value=market_result
        ):
            mid, arb_gap, fresh = loop._refresh_price_if_mempool_move_pending(
                Decimal("1.00"),
                Decimal("0"),
            )

        self.assertEqual(mid, Decimal("1.25"))
        self.assertEqual(arb_gap, Decimal("0"))
        self.assertEqual(fresh["tibet_price"], "")
        self.assertEqual(fresh["dexie_price"], "1.25")
        self.assertFalse(loop._mempool_price_refresh_needed)
        self.assertEqual(loop._current_mid_price, Decimal("1.25"))
        self.assertEqual(loop._bot_state["mid_price"], "1.25")
        self.assertEqual(arb_updates, [Decimal("0")])

    def test_legacy_mempool_signal_replaces_cycle_data_with_offer_book_evidence(self):
        loop = bot_loop.BotLoop()
        loop._mempool_price_refresh_needed = True

        class _RiskManager:
            def update_arb_gap(self, arb_gap):
                del arb_gap

        loop.risk_manager = _RiskManager()
        stale_price_data = {
            "mid_price": Decimal("1.00"),
            "dexie_price": Decimal("0.95"),
            "tibet_price": Decimal("0.90"),
            "arb_gap_bps": Decimal("0"),
        }

        market_result = types.SimpleNamespace(
            confidence=types.SimpleNamespace(
                trusted_midpoint=Decimal("1.25"), state="GREEN"
            )
        )
        with patch.object(
            loop, "_refresh_offer_book_market", return_value=market_result
        ):
            price_data, mid, arb_gap = loop._refresh_cycle_price_after_mempool_move(
                stale_price_data,
                Decimal("1.00"),
                Decimal("0"),
            )

        self.assertEqual(mid, Decimal("1.25"))
        self.assertEqual(arb_gap, Decimal("0"))
        self.assertEqual(price_data["tibet_price"], "")
        self.assertEqual(price_data["dexie_price"], "1.25")

    def test_startup_never_launches_probe_from_retired_tibet_price(self):
        loop = bot_loop.BotLoop()
        tibet_price = Decimal("0.0001077595337536394661718975617")
        calls = []

        def _try_snipe_single(side, price, arb_gap):
            trade_id = f"{side}-startup-probe"
            calls.append((side, price, arb_gap))
            with loop.sniper._snipe_lock:
                loop.sniper._active_snipe_ids.append(trade_id)
                loop.sniper._active_snipe_sides[trade_id] = side
            return [{"trade_id": trade_id}]

        def _main_ladder_reached(*args, **kwargs):
            del args, kwargs
            raise AssertionError("startup main ladder was reached before probe launch")

        loop.sniper.try_snipe_single = _try_snipe_single

        with (
            patch.object(loop, "_update_market_toxicity", return_value={}),
            patch.object(
                loop,
                "_cancel_toxicity_throttled_offers",
                return_value={"buy": set(), "sell": set()},
            ),
            patch.object(loop, "_handle_requoting", return_value=None),
            patch.object(
                loop, "_create_offers_if_needed", side_effect=_main_ladder_reached
            ),
            patch.object(loop, "_refresh_offer_book_market", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            loop._run_one_cycle()

        self.assertEqual(calls, [])
        self.assertFalse(loop._probe_state["active"])
        self.assertNotEqual(loop._probe_state.get("tibet_price"), tibet_price)

    def test_handle_requoting_updates_baseline_to_anchored_mid(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6  # Must be > 5 to bypass the startup grace period
        loop._probe_state.update(
            {
                "active": False,
                "confirmed_price": Decimal("1.10"),
                "buy_price": Decimal("1.02"),
                "sell_price": Decimal("1.18"),
            }
        )
        loop._last_quoted_price["buy"] = Decimal("1.30")

        with contextlib.redirect_stdout(io.StringIO()):
            loop._handle_requoting(Decimal("1.10"), set(), set())

        self.assertEqual(
            loop.offer_manager.requote_calls[0][1],
            Decimal("1.02") / Decimal("0.97"),
        )
        self.assertEqual(
            loop.offer_manager.requote_calls[0][2]["price_cap"],
            Decimal("1.02") / Decimal("1.0001"),
        )
        self.assertEqual(
            loop._last_quoted_price["buy"],
            Decimal("1.02") / Decimal("0.97"),
        )

    def test_full_requote_allows_intentional_cancel_storm_guard_bypass(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6
        loop._last_quoted_price["buy"] = Decimal("1.30")

        with contextlib.redirect_stdout(io.StringIO()):
            loop._handle_requoting(
                Decimal("1.10"),
                current_buy_ids={f"buy-{idx}" for idx in range(24)},
                current_sell_ids={f"sell-{idx}" for idx in range(5)},
            )

        buy_call = next(
            call for call in loop.offer_manager.requote_calls if call[0] == "buy"
        )
        self.assertTrue(
            buy_call[2].get("force_cancel_storm"),
            "FULL/EMERGENCY requotes are deliberate side replacements and must not be blocked as accidental storms",
        )

    def test_recent_shock_requote_prevents_same_price_requote_loop(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6
        loop._last_quoted_price["buy"] = Decimal("1.30")
        loop._last_quoted_plain_mid["buy"] = Decimal("1.30")
        loop._last_shock_requote = {
            "buy": {
                "at": 1000.0,
                "mid_price": "1.10",
                "source": "emergency_requote",
                "severity": "emergency",
                "new_count": 16,
                "replaced_count": 16,
            },
            "sell": {},
        }
        events = []

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        with (
            patch.object(bot_loop.time, "time", return_value=1010.0),
            patch.object(bot_loop, "log_event", side_effect=_log_event),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            loop._handle_requoting(
                Decimal("1.10"),
                current_buy_ids={f"buy-{idx}" for idx in range(16)},
                current_sell_ids={f"sell-{idx}" for idx in range(24)},
            )

        self.assertEqual(
            [call for call in loop.offer_manager.requote_calls if call[0] == "buy"],
            [],
            "same-side Step 9 requote should not cancel fresh shock-requoted buys",
        )
        self.assertEqual(loop._last_quoted_price["buy"], Decimal("1.10"))
        self.assertFalse(loop._force_requote["buy"])
        self.assertTrue(
            any(
                event_type == "requote_deferred_recent_shock_requote"
                for _, event_type, _, _ in events
            )
        )

    def test_step9_requote_waits_for_opposite_side_pending_cancel_settle(self):
        loop = bot_loop.BotLoop()
        loop._loop_count = 6
        loop._last_quoted_price["sell"] = Decimal("1.30")
        loop._pending_cancel_wallet_ids_by_side = {
            "buy": {"pending-buy"},
            "sell": set(),
        }
        events = []

        def _log_event(severity, event_type, message, data=None):
            events.append((severity, event_type, message, data or {}))

        with (
            patch.object(bot_loop, "log_event", side_effect=_log_event),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            loop._handle_requoting(
                Decimal("1.10"),
                current_buy_ids={"buy-live"},
                current_sell_ids={f"sell-{idx}" for idx in range(24)},
            )

        self.assertEqual(
            [call for call in loop.offer_manager.requote_calls if call[0] == "sell"],
            [],
            "Step 9 should not start a second side replacement while any side has pending cancels",
        )
        self.assertTrue(loop._force_requote["sell"])
        self.assertTrue(
            any(
                event_type == "requote_deferred_global_pending_cancel_settle"
                for _, event_type, _, _ in events
            )
        )


if __name__ == "__main__":
    unittest.main()
