import importlib
import datetime as dt
import sys
import types
import unittest
import unittest.mock


class _FakeCfg:
    SPACESCAN_ENABLED = True
    WALLET_ADDRESS = "xch1ourwalletaddress"
    CAT_ASSET_ID = "34" * 32
    SAGE_SET_CHANGE_ADDRESS = False
    WALLET_TYPE = "sage"


class _FakeOfferManager:
    def __init__(self, cancelled=(), recently_created=None):
        self.cancelled = set(cancelled)
        self.recently_created = recently_created or {"buy": set(), "sell": set()}
        self.forgot_recently_created = []

    def is_bot_cancelled(self, trade_id):
        return trade_id in self.cancelled

    def get_recently_created_ids_by_side(self):
        return {side: set(ids) for side, ids in self.recently_created.items()}

    def forget_recently_created(self, trade_id):
        self.forgot_recently_created.append(trade_id)


_MODS_TO_RESTORE = (
    "fill_tracker",
    "spacescan",
    "wallet_sage",
    "wallet",
    "database",
    "config",
    "dexie_manager",
)


class FillTrackerVerificationTests(unittest.TestCase):
    def setUp(self):
        self._saved_modules = {name: sys.modules.get(name) for name in _MODS_TO_RESTORE}
        self.logged = []
        self.recorded = []
        self.status_updates = []
        self.lifecycle_updates = []
        self.fill_confidence_assessments = []
        self.fills = []
        self.db_offer = {"trade_id": "", "coin_id": "0xcoin123"}

        fake_config = types.ModuleType("config")
        fake_config.cfg = _FakeCfg()
        sys.modules["config"] = fake_config

        fake_database = types.ModuleType("database")
        fake_database.record_fill = self._record_fill
        fake_database.record_fill_confidence_assessment = (
            self.fill_confidence_assessments.append
        )
        fake_database.get_unmatched_fills = lambda *args, **kwargs: []
        fake_database.match_round_trip = lambda *args, **kwargs: None
        fake_database.get_open_offers = lambda *args, **kwargs: []
        fake_database.get_offer = lambda trade_id: {
            **self.db_offer,
            "trade_id": trade_id,
        }
        fake_database.get_fills = lambda *args, **kwargs: list(self.fills)
        fake_database.get_offer_coin_usage_summary = lambda coin_id, cat_asset_id=None: {
            "coin_id": coin_id,
            "offer_count": 1,
            "verified_fill_count": 0,
            "verified_trade_ids": [],
        }
        fake_database.update_offer_status = self._update_offer_status
        fake_database.update_offer_lifecycle_state = self._update_lifecycle_state
        fake_database.transition_offer = lambda *args, **kwargs: None
        fake_database.mark_cancel_attempted = lambda *args, **kwargs: None
        fake_database.log_event = self._log_event
        sys.modules["database"] = fake_database

        fake_wallet = types.ModuleType("wallet")
        fake_wallet.get_wallet_type = lambda: "sage"
        fake_wallet.get_all_offers = lambda **kwargs: []
        sys.modules["wallet"] = fake_wallet

        self.fake_wallet_sage = types.ModuleType("wallet_sage")
        self.fake_wallet_sage.rpc = lambda *args, **kwargs: None
        sys.modules["wallet_sage"] = self.fake_wallet_sage

        self.fake_dexie_manager = types.ModuleType("dexie_manager")
        self.fake_dexie_manager.get_offer_detail = lambda dexie_id: None
        sys.modules["dexie_manager"] = self.fake_dexie_manager

        self.fake_spacescan = types.ModuleType("spacescan")
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: None
        self.fake_spacescan.get_verify_backoff_remaining = lambda: 0
        sys.modules["spacescan"] = self.fake_spacescan

        sys.modules.pop("fill_tracker", None)
        self.fill_tracker = importlib.import_module("fill_tracker")

    def tearDown(self):
        for name, saved in self._saved_modules.items():
            sys.modules.pop(name, None)
            if saved is not None:
                sys.modules[name] = saved

    def _log_event(self, severity, event_type, message, data=None):
        self.logged.append((severity, event_type, message, data))

    def _record_fill(self, *args, **kwargs):
        self.recorded.append((args, kwargs))
        return 123

    def _update_offer_status(self, trade_id, status):
        self.status_updates.append((trade_id, status))
        return True

    def _update_lifecycle_state(self, trade_id, lifecycle_state):
        self.lifecycle_updates.append((trade_id, lifecycle_state))
        return True

    def test_unverified_spacescan_result_parks_for_retry(self):
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-unverified"
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        details_cache = {
            trade_id: {
                "price": 0,
                "size_xch": 0,
                "size_cat": 0,
                "tier": "extreme",
            }
        }

        result = tracker.detect_fills(set(), set(), details_cache)

        # New behaviour: an inconclusive Spacescan result does NOT immediately
        # retire the offer as cancelled (that path silently erased real fills
        # during Spacescan outages). Instead the trade is parked in
        # _pending_reverify and retried on subsequent cycles; only after the
        # retry budget is exhausted does it get a terminal status — and even
        # then with an operator-visible error log.
        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertNotIn((trade_id, "cancelled"), self.status_updates)
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(evt == "fill_verify_pending" for _, evt, _, _ in self.logged)
        )

    def test_disappearance_persists_observed_fill_confidence_without_authority(self):
        tracker = self.fill_tracker.FillTracker()
        trade_id = "ab" * 32
        tracker._previous_ids["buy"] = {trade_id}

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["buy_fills"], [])
        self.assertTrue(self.fill_confidence_assessments)
        assessment = self.fill_confidence_assessments[0]
        self.assertEqual(assessment["trade_id"], trade_id)
        self.assertEqual(assessment["confidence"], "OBSERVED")
        self.assertFalse(assessment["can_account"])
        self.assertFalse(assessment["can_replace"])

    def test_dexie_and_spacescan_hints_persist_probable_without_accounting(self):
        trade_id = "ab" * 32
        self.db_offer = {
            "trade_id": trade_id,
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-completed",
        }
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 4,
            "trade_id": f"0x{trade_id}",
            "involved_coins": ["0xcoin123"],
        }
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        tracker = self.fill_tracker.FillTracker()
        tracker._previous_ids["sell"] = {trade_id}

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        probable = [
            item
            for item in self.fill_confidence_assessments
            if item["confidence"] == "PROBABLE"
        ]
        self.assertEqual(len(probable), 1)
        self.assertEqual(
            probable[0]["reason_codes"], ["multiple_third_party_fill_hints"]
        )
        self.assertFalse(probable[0]["can_account"])
        self.assertIn(trade_id, tracker._pending_reverify)

    def test_spacescan_backoff_does_not_consume_reverify_attempt_budget(self):
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: None
        self.fake_spacescan.get_verify_backoff_remaining = lambda: 45
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-backoff-pending"
        live_trade_id = "trade-still-live"
        tracker._previous_ids["buy"] = {live_trade_id}
        tracker._previous_ids["sell"] = set()
        tracker._pending_reverify[trade_id] = {
            "side": "sell",
            "attempts": 5,
            "first_seen": 0,
            "local_clock_expired": False,
        }

        result = tracker.detect_fills({live_trade_id}, set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertEqual(tracker._pending_reverify[trade_id]["attempts"], 5)
        self.assertNotIn((trade_id, "cancelled"), self.status_updates)
        self.assertFalse(
            any(evt == "fill_verify_exhausted" for _, evt, _, _ in self.logged)
        )
        self.assertTrue(
            any(
                evt == "fill_verify_deferred_spacescan_backoff"
                for _, evt, _, _ in self.logged
            )
        )

    def test_pending_reverify_below_attempt_budget_stays_parked(self):
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: None
        self.fake_spacescan.get_verify_backoff_remaining = lambda: 0
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-retry-under-budget"
        live_trade_id = "trade-still-live"
        tracker._previous_ids["buy"] = {live_trade_id}
        tracker._previous_ids["sell"] = set()
        tracker._pending_reverify[trade_id] = {
            "side": "sell",
            "attempts": 2,
            "first_seen": 0,
            "local_clock_expired": False,
        }

        result = tracker.detect_fills({live_trade_id}, set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertEqual(tracker._pending_reverify[trade_id]["attempts"], 3)
        self.assertNotIn((trade_id, "cancelled"), self.status_updates)
        self.assertFalse(
            any(evt == "fill_verify_exhausted" for _, evt, _, _ in self.logged)
        )

    def test_pending_reverify_drops_offer_already_terminalized_as_cancelled(self):
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-authoritatively-cancelled"
        tracker._pending_reverify[trade_id] = {
            "side": "sell",
            "attempts": 1,
            "first_seen": 0,
            "local_clock_expired": False,
        }
        self.db_offer = {
            "trade_id": trade_id,
            "coin_id": "0xcoin123",
            "status": "cancelled",
            "lifecycle_state": "cancelled",
        }
        verification_calls = []
        tracker._verify_fill_on_chain = lambda *args: (
            verification_calls.append(args) or "filled"
        )

        result = tracker._retry_pending_reverify({})

        self.assertEqual(result, {"buy_fills": [], "sell_fills": []})
        self.assertNotIn(trade_id, tracker._pending_reverify)
        self.assertEqual(verification_calls, [])

    def test_pending_reverify_emits_offer_already_terminalized_as_filled(self):
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-authoritatively-filled"
        tracker._pending_reverify[trade_id] = {
            "side": "buy",
            "attempts": 1,
            "first_seen": 0,
            "local_clock_expired": False,
        }
        self.db_offer = {
            "trade_id": trade_id,
            "coin_id": "0xcoin-filled",
            "cat_asset_id": "asset-test",
            "price_xch": "0.0001",
            "size_xch": "1.25",
            "size_cat": "12500",
            "tier": "inner",
            "status": "filled",
            "lifecycle_state": "filled",
        }
        self.fills = [{"fill_id": 987, "trade_id": trade_id}]
        verification_calls = []
        tracker._verify_fill_on_chain = lambda *args: (
            verification_calls.append(args) or "filled"
        )

        result = tracker._retry_pending_reverify(
            {trade_id: {"dexie_link": "https://dexie.space/offers/test"}}
        )

        self.assertNotIn(trade_id, tracker._pending_reverify)
        self.assertEqual(verification_calls, [])
        self.assertEqual(len(result["buy_fills"]), 1)
        self.assertEqual(result["buy_fills"][0]["fill_id"], 987)
        self.assertEqual(result["buy_fills"][0]["trade_id"], trade_id)

    def _detect_after_wallet_drop(self, trade_id, live_trade_id):
        """One cycle where ``trade_id`` has left the wallet and verifies as filled.

        Reconciling again raises, as the live database does when the same offer
        is offered a second, different proof.
        """
        fake_reconciliation = types.ModuleType("offer_reconciliation")
        fake_reconciliation.FILLED_PROVEN = "FILLED_PROVEN"
        reconcile_calls = []

        def reconcile_offer(intent_id):
            reconcile_calls.append(intent_id)
            raise ValueError(
                "terminal offer was reconciled with different authoritative proof"
            )

        fake_reconciliation.reconcile_offer = reconcile_offer
        sys.modules["database"].get_offer_intent_by_trade_id = lambda _trade_id: {
            "intent_id": "intent-1"
        }
        tracker = self.fill_tracker.FillTracker()
        tracker._verify_fill_on_chain = lambda *args: "filled"
        tracker._previous_ids["buy"] = {trade_id, live_trade_id}
        tracker._previous_ids["sell"] = set()
        with unittest.mock.patch.dict(
            sys.modules, {"offer_reconciliation": fake_reconciliation}
        ):
            result = tracker.detect_fills({live_trade_id}, set(), {})
        return tracker, result, reconcile_calls

    def test_trade_already_recorded_by_wallet_sync_is_reported_the_same_cycle(self):
        trade_id = "trade-recorded-first"
        self.db_offer = {
            "coin_id": "0xcoin-filled",
            "cat_asset_id": "asset-test",
            "price_xch": "0.0001",
            "size_xch": "1.25",
            "size_cat": "12500",
            "tier": "inner",
            "status": "filled",
            "lifecycle_state": "filled",
        }
        self.fills = [{"fill_id": 988, "trade_id": trade_id}]

        tracker, result, reconcile_calls = self._detect_after_wallet_drop(
            trade_id, "trade-still-live"
        )

        self.assertEqual([f["fill_id"] for f in result["buy_fills"]], [988])
        self.assertEqual(reconcile_calls, [])
        self.assertNotIn(trade_id, tracker._pending_reverify)
        self.assertNotIn(
            "fill_authoritative_reconcile_failed", [evt for _, evt, _, _ in self.logged]
        )

    def test_clash_on_an_offer_not_recorded_as_filled_is_still_held_back(self):
        trade_id = "trade-real-clash"
        self.db_offer = {
            "coin_id": "0xcoin-open",
            "cat_asset_id": "asset-test",
            "status": "open",
            "lifecycle_state": "open",
        }

        tracker, result, reconcile_calls = self._detect_after_wallet_drop(
            trade_id, "trade-still-live"
        )

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(reconcile_calls, ["intent-1"])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertIn(
            "fill_authoritative_reconcile_failed", [evt for _, evt, _, _ in self.logged]
        )

    def test_exhausted_pending_reverify_stops_retrying_and_logging_errors(self):
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-retry-exhausted"
        live_trade_id = "trade-still-live"
        verification_calls = []
        tracker._verify_fill_on_chain = lambda *args: (
            verification_calls.append(args) or "unverified"
        )
        tracker._previous_ids["buy"] = {live_trade_id}
        tracker._previous_ids["sell"] = set()
        tracker._pending_reverify[trade_id] = {
            "side": "buy",
            "attempts": tracker._pending_reverify_max_attempts - 1,
            "first_seen": 0,
            "local_clock_expired": False,
        }

        tracker.detect_fills({live_trade_id}, set(), {})
        tracker.detect_fills({live_trade_id}, set(), {})

        pending = tracker._pending_reverify[trade_id]
        self.assertEqual(pending["attempts"], tracker._pending_reverify_max_attempts)
        self.assertEqual(len(verification_calls), 1)
        exhausted_events = [
            evt
            for _, evt, _, _ in self.logged
            if evt == "fill_verify_exhausted_blocked"
        ]
        self.assertEqual(exhausted_events, ["fill_verify_exhausted_blocked"])

    def test_rejected_pending_reverify_reports_exhaustion_once_at_budget(self):
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-rejected-exhausted"
        live_trade_id = "trade-still-live"
        tracker._verify_fill_on_chain = lambda *_args: "rejected"
        tracker._previous_ids["buy"] = {live_trade_id}
        tracker._previous_ids["sell"] = set()
        tracker._pending_reverify[trade_id] = {
            "side": "sell",
            "attempts": tracker._pending_reverify_max_attempts - 1,
            "first_seen": 0,
            "local_clock_expired": False,
        }

        tracker.detect_fills({live_trade_id}, set(), {})
        tracker.detect_fills({live_trade_id}, set(), {})

        pending = tracker._pending_reverify[trade_id]
        self.assertEqual(pending["attempts"], tracker._pending_reverify_max_attempts)
        self.assertNotIn((trade_id, "cancelled"), self.status_updates)
        exhausted_events = [
            evt
            for _, evt, _, _ in self.logged
            if evt == "fill_verify_exhausted_blocked"
        ]
        self.assertEqual(exhausted_events, ["fill_verify_exhausted_blocked"])

    def test_new_unverified_fill_during_spacescan_backoff_starts_at_zero_attempts(
        self,
    ):
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: None
        self.fake_spacescan.get_verify_backoff_remaining = lambda: 45
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-backoff-new"
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["buy_fills"], [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertEqual(tracker._pending_reverify[trade_id]["attempts"], 0)
        self.assertNotIn((trade_id, "cancelled"), self.status_updates)

    def test_verified_spacescan_result_waits_for_authoritative_reconciliation(self):
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-verified"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(
            set(),
            set(),
            {
                trade_id: {
                    "price": "0.000111",
                    "size_xch": "1",
                    "size_cat": "9000",
                    "tier": "mid",
                    "coin_id": "0xcoin123",
                }
            },
        )

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(self.fills, [])
        self.assertEqual(self.lifecycle_updates, [])
        self.assertNotIn((trade_id, "filled"), self.status_updates)
        self.assertIn(trade_id, tracker._pending_reverify)

    def test_spacescan_disabled_does_not_record_fill(self):
        sys.modules["config"].cfg.SPACESCAN_ENABLED = False
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-disabled"
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(
            set(),
            set(),
            {
                trade_id: {
                    "price": "0.000111",
                    "size_xch": "1",
                    "size_cat": "9000",
                    "tier": "mid",
                    "coin_id": "0xcoin123",
                }
            },
        )

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertTrue(
            any(evt == "spacescan_disabled" for _, evt, _, _ in self.logged)
        )

    def test_wallet_cancelled_status_blocks_fill_recording(self):
        sys.modules["wallet"].get_all_offers = lambda **kwargs: [
            {"trade_id": "trade-cancelled", "status": "CANCELLED"}
        ]
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-cancelled"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(self.status_updates, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(evt == "fill_wallet_closed_nonfill" for _, evt, _, _ in self.logged)
        )
        self.assertTrue(
            any(evt == "offer_closed_nonfill" for _, evt, _, _ in self.logged)
        )

    def test_wallet_pending_cancel_stays_open_for_reconcile(self):
        sys.modules["wallet"].get_all_offers = lambda **kwargs: [
            {"trade_id": "trade-pending-cancel", "status": "PENDING_CANCEL"}
        ]
        spacescan_calls = []

        def _spacescan_should_not_run(*args, **kwargs):
            spacescan_calls.append((args, kwargs))
            self.fail(
                "Pending-cancel offers are still fillable; leave them for cancel reconcile"
            )

        self.fake_spacescan.verify_fill = _spacescan_should_not_run
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-pending-cancel"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(self.status_updates, [])
        self.assertEqual(self.lifecycle_updates, [])
        self.assertEqual(spacescan_calls, [])
        self.assertTrue(
            any(evt == "fill_wallet_still_open" for _, evt, _, _ in self.logged)
        )

    def test_dexie_still_open_blocks_fill_recording(self):
        self.db_offer = {"coin_id": "0xcoin123", "dexie_id": "dexie-open"}
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda dexie_id: {
            "status": 0,
            "trade_id": "0xtrade-open",
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-open"
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(self.status_updates, [])
        self.assertEqual(self.lifecycle_updates, [])
        self.assertTrue(
            any(evt == "fill_dexie_still_open" for _, evt, _, _ in self.logged)
        )

    def test_expired_dexie_open_offer_stays_nonterminal_without_exact_proof(self):
        past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=2)
        self.db_offer = {
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-expired-open",
            "expires_at": past.isoformat(),
        }
        spacescan_calls = []

        def _spacescan_rejects(coin_id, our_address):
            spacescan_calls.append((coin_id, our_address))
            return False

        self.fake_spacescan.verify_fill = _spacescan_rejects
        self.fake_dexie_manager.get_offer_detail = lambda dexie_id, *args, **kwargs: {
            "status": 0,
            "trade_id": "0xtrade-expired-open",
            "involved_coins": ["0xcoin123"],
            "date_expiry": past.isoformat(),
        }
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-expired-open"
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(spacescan_calls, [("0xcoin123", "xch1ourwalletaddress")])
        self.assertEqual(self.status_updates, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(evt == "fill_dexie_open_expired_defer" for _, evt, _, _ in self.logged)
        )
        self.assertTrue(
            any(evt == "offer_closed_nonfill" for _, evt, _, _ in self.logged)
        )

    def test_dexie_trade_mismatch_cannot_authorize_spacescan_fill(self):
        self.db_offer = {"coin_id": "0xcoin123", "dexie_id": "dexie-mismatch"}
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda dexie_id: {
            "status": 3,
            "trade_id": "0xsomeoneelse",
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-mismatch"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(
                evt == "fill_dexie_trade_mismatch_defer" for _, evt, _, _ in self.logged
            )
        )

    def test_reused_coin_spacescan_fill_without_trade_confirmation_is_parked(self):
        self.db_offer = {"coin_id": "0xcoin123", "dexie_id": "dexie-reused"}
        sys.modules["database"].get_offer_coin_usage_summary = (
            lambda coin_id, cat_asset_id=None: {
                "coin_id": coin_id,
                "offer_count": 4,
                "verified_fill_count": 0,
                "verified_trade_ids": [],
            }
        )
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 1,
            "trade_id": "trade-reused",
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-reused"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(
                evt == "fill_reused_coin_needs_trade_confirmation"
                for _, evt, _, _ in self.logged
            )
        )

    def test_reused_coin_third_party_fill_waits_for_authoritative_proof(self):
        self.db_offer = {"coin_id": "0xcoin123", "dexie_id": "dexie-reused-filled"}
        sys.modules["database"].get_offer_coin_usage_summary = (
            lambda coin_id, cat_asset_id=None: {
                "coin_id": coin_id,
                "offer_count": 4,
                "verified_fill_count": 0,
                "verified_trade_ids": [],
            }
        )
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 4,
            "trade_id": "trade-reused-filled",
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-reused-filled"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(evt == "fill_reused_coin_confirmed" for _, evt, _, _ in self.logged)
        )

    def test_reused_coin_prior_fill_still_requires_authoritative_proof(self):
        self.db_offer = {"coin_id": "0xcoin123", "dexie_id": "dexie-reused-filled"}
        sys.modules["database"].get_offer_coin_usage_summary = (
            lambda coin_id, cat_asset_id=None: {
                "coin_id": coin_id,
                "offer_count": 4,
                "verified_fill_count": 2,
                "verified_trade_ids": ["older-trade-a", "older-trade-b"],
            }
        )
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 4,
            "trade_id": "trade-reused-filled",
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-reused-filled"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(evt == "fill_reused_coin_confirmed" for _, evt, _, _ in self.logged)
        )

    def test_reused_coin_exact_third_party_confirmation_cannot_record(self):
        trade_id = "trade-reused-filled"
        self.db_offer = {
            "trade_id": trade_id,
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-reused-filled",
            "price_xch": "0.1",
            "size_xch": "1.0",
            "size_cat": "10",
            "tier": "inner",
            "fee_mojos_xch": 0,
        }
        sys.modules["database"].get_offer_coin_usage_summary = (
            lambda coin_id, cat_asset_id=None: {
                "coin_id": coin_id,
                "offer_count": 4,
                "verified_fill_count": 2,
                "verified_trade_ids": ["older-trade-a", "older-trade-b"],
            }
        )
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 4,
            "trade_id": trade_id,
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker()
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)

    def test_reused_coin_with_prior_fill_waits_without_exact_confirmation(self):
        self.db_offer = {"coin_id": "0xcoin123", "dexie_id": "dexie-reused-open"}
        sys.modules["database"].get_offer_coin_usage_summary = (
            lambda coin_id, cat_asset_id=None: {
                "coin_id": coin_id,
                "offer_count": 4,
                "verified_fill_count": 2,
                "verified_trade_ids": ["older-trade-a", "older-trade-b"],
            }
        )
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: None
        tracker = self.fill_tracker.FillTracker()
        trade_id = "trade-reused-open"
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertFalse(
            any(status == "cancelled" for _, status in self.status_updates)
        )
        self.assertTrue(
            any(
                evt == "fill_reused_coin_duplicate_needs_trade_confirmation"
                for _, evt, _, _ in self.logged
            )
        )

    def test_bot_cancelled_dexie_cancel_skips_spacescan(self):
        self.db_offer = {
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-cancelled",
        }
        trade_id = "trade-dexie-cancelled"
        spacescan_calls = []

        def _spacescan_should_not_run(*args, **kwargs):
            spacescan_calls.append((args, kwargs))
            self.fail("Spacescan should not run after Dexie confirms cancel")

        self.fake_spacescan.verify_fill = _spacescan_should_not_run
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 3,
            "trade_id": trade_id,
            "involved_coins": ["0xcoin123"],
        }

        tracker = self.fill_tracker.FillTracker(
            offer_manager=_FakeOfferManager({trade_id})
        )
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(
            set(),
            set(),
            {
                trade_id: {
                    "price": "0.000111",
                    "size_xch": "1",
                    "size_cat": "9000",
                    "tier": "mid",
                    "coin_id": "0xcoin123",
                }
            },
        )

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(spacescan_calls, [])
        self.assertEqual(self.status_updates, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(
            any(evt == "offer_closed_nonfill" for _, evt, _, _ in self.logged)
        )

    def test_bot_cancelled_dexie_fill_waits_for_authoritative_proof(self):
        self.db_offer = {
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-filled",
        }
        trade_id = "trade-dexie-filled"
        spacescan_calls = []

        def _spacescan_should_not_run(*args, **kwargs):
            spacescan_calls.append((args, kwargs))
            self.fail("Spacescan should not run after Dexie confirms fill")

        self.fake_spacescan.verify_fill = _spacescan_should_not_run
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 4,
            "trade_id": trade_id,
            "involved_coins": ["0xcoin123"],
        }
        tracker = self.fill_tracker.FillTracker(
            offer_manager=_FakeOfferManager({trade_id})
        )
        tracker._previous_ids["buy"] = set()
        tracker._previous_ids["sell"] = {trade_id}

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertEqual(spacescan_calls, [])
        self.assertTrue(
            any(evt == "fill_beat_cancel_dexie" for _, evt, _, _ in self.logged)
        )
        self.assertTrue(
            any(
                level == "info" and evt == "fill_beat_cancel_dexie"
                for level, evt, _, _ in self.logged
            )
        )

    def test_bot_cancelled_dexie_status3_requested_output_defers_to_spacescan(self):
        trade_id = "trade-cancel-status3-requested-output"
        self.db_offer = {
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-status3-requested-output",
        }
        spacescan_calls = []

        def _spacescan_rejects(coin_id, our_address):
            spacescan_calls.append((coin_id, our_address))
            return False

        self.fake_spacescan.verify_fill = _spacescan_rejects
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 3,
            "trade_id": trade_id,
            "involved_coins": ["0xcoin123", "0xcat-output"],
            "offered": [{"id": "xch", "amount": 1.0}],
            "requested": [{"id": "asset-test", "amount": 9000}],
            "output_coins": {"asset-test": [{"id": "0xcat-output", "amount": 9000000}]},
        }

        tracker = self.fill_tracker.FillTracker(
            offer_manager=_FakeOfferManager({trade_id})
        )
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(
            set(),
            set(),
            {
                trade_id: {
                    "price": "0.000111",
                    "size_xch": "1",
                    "size_cat": "9000",
                    "tier": "mid",
                    "coin_id": "0xcoin123",
                }
            },
        )

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertEqual(len(spacescan_calls), 1)
        self.assertTrue(any(evt == "fill_rejected" for _, evt, _, _ in self.logged))

    def test_dexie_status3_with_requested_output_does_not_record_without_spacescan(
        self,
    ):
        trade_id = "581431f32377422cdeb78cdbccb9d391554305bcda179b641829e6a8ad80bb9c"
        self.db_offer = {
            "coin_id": "0xf7322fb1c109351bf2bee6b74117e617e6b687838daf250f148d6011078aec73",
            "dexie_id": "dexie-buy-status3",
        }
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: None
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 3,
            "trade_id": f"0x{trade_id}",
            "involved_coins": [
                "0xf7322fb1c109351bf2bee6b74117e617e6b687838daf250f148d6011078aec73",
                "0x6380e3142090a3383df9cfb2bc2cf7403d240243ed547789d255a499db0c047f",
            ],
            "offered": [{"id": "xch", "amount": 3.3663}],
            "requested": [
                {
                    "id": "b8edcc6a7cf3738a3806fdbadb1bbcfc2540ec37f6732ab3a6a4bbcd2dbec105",
                    "amount": 30382.512,
                }
            ],
            "output_coins": {
                "0xb8edcc6a7cf3738a3806fdbadb1bbcfc2540ec37f6732ab3a6a4bbcd2dbec105": [
                    {
                        "id": "0x6380e3142090a3383df9cfb2bc2cf7403d240243ed547789d255a499db0c047f",
                        "amount": 30382512,
                    }
                ]
            },
        }
        tracker = self.fill_tracker.FillTracker()
        tracker._previous_ids["buy"] = {trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(set(), set(), {})

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertTrue(any(evt == "fill_unverified" for _, evt, _, _ in self.logged))

    def test_spacescan_rejection_beats_dexie_status3_requested_output(self):
        sys.modules["config"].cfg.SAGE_SET_CHANGE_ADDRESS = True
        trade_id = "trade-spacescan-cancel-dexie-status3"
        self.db_offer = {
            "coin_id": "0xcatcoin123",
            "dexie_id": "dexie-status3-requested-output",
        }
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: False
        self.fake_wallet_sage.rpc = lambda *args, **kwargs: None
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 3,
            "trade_id": trade_id,
            "offered": [{"id": "asset-test", "amount": 1000}],
            "requested": [{"id": "xch", "amount": 1}],
            "output_coins": {
                "xch": [
                    {
                        "id": "0xchange",
                        "amount": 1000000000000,
                        "puzzle_hash": "0xourwalletpuzzlehash",
                    }
                ]
            },
        }

        tracker = self.fill_tracker.FillTracker()
        tracker._previous_ids["sell"] = {trade_id}
        tracker._previous_ids["buy"] = set()

        result = tracker.detect_fills(
            set(),
            set(),
            {
                trade_id: {
                    "price": "0.0001168",
                    "size_xch": "2.5",
                    "size_cat": "21000",
                    "tier": "mid",
                    "coin_id": "0xcatcoin123",
                }
            },
        )

        self.assertEqual(result["sell_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertTrue(
            any(evt == "fill_rejected_sage_checked" for _, evt, _, _ in self.logged)
        )

    def test_recently_created_offer_absence_cannot_record_fill(self):
        self.db_offer = {
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-newborn-filled",
        }
        trade_id = "trade-newborn-filled"
        older_trade_id = "trade-already-baselined"
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: None
        self.fake_dexie_manager.get_offer_detail = lambda *args, **kwargs: {
            "status": 4,
            "trade_id": trade_id,
            "involved_coins": ["0xcoin123"],
        }
        manager = _FakeOfferManager(recently_created={"buy": {trade_id}, "sell": set()})

        tracker = self.fill_tracker.FillTracker(offer_manager=manager)
        tracker._previous_ids["buy"] = {older_trade_id}
        tracker._previous_ids["sell"] = set()

        result = tracker.detect_fills(
            {older_trade_id},
            set(),
            {
                trade_id: {
                    "price": "0.1",
                    "size_xch": "1",
                    "size_cat": "1000",
                    "tier": "inner",
                    "coin_id": "0xcoin123",
                }
            },
        )

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertNotIn(trade_id, manager.forgot_recently_created)

    def test_retry_third_party_fill_remains_parked_without_authoritative_proof(self):
        self.db_offer = {
            "coin_id": "0xcoin123",
            "dexie_id": "dexie-newborn-retry-filled",
        }
        trade_id = "trade-newborn-retry-filled"
        older_trade_id = "trade-already-baselined"
        self.fake_spacescan.verify_fill = lambda coin_id, our_address: True
        manager = _FakeOfferManager(recently_created={"buy": {trade_id}, "sell": set()})

        tracker = self.fill_tracker.FillTracker(offer_manager=manager)
        tracker._previous_ids["buy"] = {older_trade_id}
        tracker._previous_ids["sell"] = set()
        tracker._pending_reverify[trade_id] = {
            "side": "buy",
            "attempts": 1,
            "first_seen": 0,
        }

        result = tracker.detect_fills({older_trade_id}, set(), {})

        self.assertEqual(result["buy_fills"], [])
        self.assertEqual(self.recorded, [])
        self.assertIn(trade_id, tracker._pending_reverify)
        self.assertNotIn(trade_id, manager.forgot_recently_created)


if __name__ == "__main__":
    unittest.main()
