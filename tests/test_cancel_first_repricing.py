"""Repricing must keep going when no spare coin fits: cancel first, repost.

Before this, a side with no spare coin logged ``requote_no_spares`` and left
every offer at its old price, so most of the balance had to be kept as spares.
"""

from __future__ import annotations

import importlib
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import bot_loop
import database
import mutation_gate
import offer_manager
from cancel_outcomes import CANCEL_CONFIRMED, CANCEL_FAILED, CANCEL_UNKNOWN
from test_requote_whole_ladder import TIERS, loop, _cycle as _whole_ladder_cycle  # noqa: F401 - fixture

ASSET = "cd" * 32


def _reaction():
    """The copy the bot uses now: other test files reload the module."""
    return importlib.import_module("reaction_strategy")


def _coin(tier, *, designation="tier_spare", purpose="replacement"):
    return {
        "coin_id": f"0x{tier}",
        "designation": designation,
        "assigned_tier": tier,
        "purpose": purpose,
    }


@pytest.fixture
def side(monkeypatch):
    """A manager with eight inner sells and no spare coins."""
    for key, value in {
        "CAT_ASSET_ID": ASSET,
        "REPRICE_CANCEL_FIRST": True,
        "BUY_LADDER_REVERSED": True,
        "THIN_MARKET_MODE": False,
        "MAX_ACTIVE_BUY_OFFERS": 50,
        "MAX_ACTIVE_SELL_OFFERS": 50,
        "COIN_IDS_ENABLED": True,
    }.items():
        monkeypatch.setattr(offer_manager.cfg, key, value, raising=False)

    m = offer_manager.OfferManager()
    m.offers = [
        {"trade_id": f"t{n}", "tier": "inner", "price_xch": "1", "created_at": str(n)}
        for n in range(8)
    ]
    m.coins = []
    m.cancelled = []
    m.staged_slots = []
    m.outcome = CANCEL_CONFIRMED
    m.refused_slots = set()
    m.create_fails = False
    monkeypatch.setattr(offer_manager, "get_open_offers", lambda **_k: list(m.offers))
    monkeypatch.setattr(database, "get_free_coins", lambda _w: list(m.coins))
    monkeypatch.setattr(offer_manager, "log_event", lambda *a, **k: None)
    m._advance_pending_refresh_lineage = lambda *_a: None
    m._sort_open_offers_for_requote = lambda offers, *_a, **_k: list(offers)
    m._drop_close_gap_slots_at_target = lambda parents, *_a: (parents, 0)

    def parents(offers, _side):
        return (
            {
                f"i-{o['trade_id']}": (
                    o,
                    {
                        "intent_id": f"i-{o['trade_id']}",
                        "slot_key": f"ladder:{ASSET}:sell:{o['trade_id'][1:]}",
                        "generation": 0,
                    },
                    int(o["trade_id"][1:]),
                )
                for o in offers
            },
            None,
        )

    m._collect_staged_refresh_parents = parents

    def cancel(ids, reason="", **_k):
        m.cancelled.append((list(ids), reason))
        return {
            tid: {
                "success": m.outcome == CANCEL_CONFIRMED,
                "outcome": m.outcome,
            }
            for tid in ids
        }

    m.cancel_offers = cancel

    def create(_price, _side, *, slot_sequence, plan_only=False, **_k):
        if plan_only:
            return [{"slot": s} for s in slot_sequence if s not in m.refused_slots]
        if m.create_fails:
            return []
        m.staged_slots.extend(slot_sequence)
        return [{"trade_id": f"new{s}", "slot": s} for s in slot_sequence]

    m.create_ladder = create
    return m


def _requote(m, **kwargs):
    kwargs.setdefault("cancel_first_allowed", True)
    return m.requote_side("sell", D("1.1"), **kwargs)


# --- matching spares by size ------------------------------------------------


def test_only_usable_trading_coins_count_as_spares(side):
    side.coins = [
        _coin("inner"),
        _coin("inner", designation="tier_active"),
        _coin("mid"),
        _coin("fee"),
        _coin("sniper"),
        _coin("none"),
        _coin("inner", designation="reserve"),
        _coin("inner", purpose=None),
    ]
    assert side._spare_coins_by_tier("sell") == {"inner": 2, "mid": 1}


def test_a_buy_is_matched_to_the_coin_size_it_really_spends(side):
    parents, _ = side._collect_staged_refresh_parents(side.offers[:1], "buy")

    funded, unfunded = side._split_by_matching_spare(parents, "buy", {"extreme": 1})
    assert (len(funded), len(unfunded)) == (1, 0)
    funded, unfunded = side._split_by_matching_spare(parents, "buy", {"inner": 1})
    assert (len(funded), len(unfunded)) == (0, 1)


# --- cancelling first -------------------------------------------------------


def test_no_spare_cancels_at_most_five_most_at_risk_first(side):
    result = _requote(side)

    assert side.cancelled == [(["t0", "t1", "t2", "t3", "t4"], "reprice_cancel_first")]
    assert side.staged_slots == []
    assert result["cancel_first_count"] == 5
    assert result["refresh_paused"] is True
    assert result["leftover_trade_ids"] == [f"t{n}" for n in range(8)]
    assert side.reprice_slots("sell") == {0, 1, 2, 3, 4}


def test_a_spare_of_the_wrong_size_does_not_leave_the_offer_stale(side):
    side.coins = [_coin("extreme")]
    _requote(side)

    assert side.staged_slots == []
    assert len(side.cancelled[0][0]) == 5


def test_a_few_spares_do_not_start_a_swap_with_its_own_cancel(side):
    """Live 2026-12-28: each one-offer swap cost a further 2-3 minute wait."""
    side.coins = [_coin("inner")] * 4
    result = _requote(side)

    assert side.staged_slots == []
    assert side.cancelled[0][0] == ["t0", "t1", "t2", "t3", "t4"]
    assert result["cancel_first_count"] == 5


def test_enough_spares_for_a_whole_batch_are_still_swapped(side):
    side.coins = [_coin("inner")] * 5
    result = _requote(side)

    assert side.staged_slots == [0, 1, 2, 3, 4]
    assert side.cancelled[0][0] == ["t5", "t6", "t7"]
    assert len(result["offers"]) == 5


def test_half_the_batch_goes_to_the_longest_waiting_offers(side):
    """Live 2026-12-28: the same best offers moved again, 8 of 14 never did."""
    for n in range(3):
        side.offers[n]["created_at"] = f"9{n}"  # moved in the last round
    for n, age in ((3, "80"), (4, "81"), (5, "82"), (6, "10"), (7, "11")):
        side.offers[n]["created_at"] = age
    _requote(side)

    assert side.cancelled[0][0] == ["t0", "t1", "t2", "t6", "t7"]


def _plan_prices(m, price):
    create = m.create_ladder
    m.create_ladder = lambda *a, plan_only=False, **k: (
        [{**s, "price": D(price)} for s in create(*a, plan_only=True, **k)]
        if plan_only
        else create(*a, **k)
    )


def test_an_offer_already_at_the_new_price_is_not_replaced(side):
    for n in (0, 1, 6):
        side.offers[n]["price_xch"] = "1.1"
    _plan_prices(side, "1.1")
    result = _requote(side)

    assert side.cancelled[0][0] == ["t2", "t3", "t4", "t5", "t7"]
    assert result["leftover_trade_ids"] == ["t2", "t3", "t4", "t5", "t7"]


def test_a_side_already_at_the_new_price_is_finished(side):
    for offer in side.offers:
        offer["price_xch"] = "1.1"
    _plan_prices(side, "1.1")
    result = _requote(side)

    assert side.cancelled == []
    assert result["fully_replaced"] is True
    assert result["tier_filter_drained"] is True
    assert result["leftover_trade_ids"] == []


# --- one cancel for both sides ----------------------------------------------


def _requote_both(m):
    m.begin_cancel_batch()
    results = {}
    everything = m.offers
    for name, ids in (("buy", range(8)), ("sell", range(10, 18))):
        m.offers = [
            {"trade_id": f"t{n}", "tier": "inner", "price_xch": "1", "created_at": "1"}
            for n in ids
        ]
        results[name] = m.requote_side(name, D("1.1"), cancel_first_allowed=True)
    m.offers = everything
    return results


def test_buys_and_sells_are_cancelled_together(side):
    results = _requote_both(side)
    assert side.cancelled == []
    assert [r["cancel_first_count"] for r in results.values()] == [5, 5]

    assert side.send_cancel_batch() == {"buy", "sell"}
    assert len(side.cancelled) == 1
    assert len(side.cancelled[0][0]) == 10
    assert side.reprice_slots("buy") == {0, 1, 2, 3, 4}
    assert side.reprice_slots("sell") == {10, 11, 12, 13, 14}


def test_a_side_is_collected_only_once(side):
    side.begin_cancel_batch()
    _requote(side)
    again = _requote(side)
    assert again["cancel_first_count"] == 0
    assert again["refresh_paused"] is True

    side.send_cancel_batch()
    assert side.cancelled[0][0] == ["t0", "t1", "t2", "t3", "t4"]


@pytest.mark.parametrize("why", ["refused", "failed", "stopping", "dropped"])
def test_a_batch_that_was_not_sent_leaves_every_offer_up(side, why):
    _requote_both(side)
    if why == "refused":

        def refuse(*_a, **_k):
            raise mutation_gate.MutationBlocked("WALLET_BUSY")

        side.cancel_offers = refuse
    elif why == "failed":
        side.outcome = CANCEL_FAILED
    elif why == "stopping":
        side._stop_requested = True
    if why == "dropped":
        side.drop_cancel_batch()
    assert side.send_cancel_batch() == set()
    assert side.reprice_slots("buy") == side.reprice_slots("sell") == set()


def test_after_the_batch_is_sent_cancels_go_out_at_once_again(side):
    side.begin_cancel_batch()
    assert side.send_cancel_batch() == set()
    _requote(side)
    assert len(side.cancelled) == 1


def test_the_next_batch_waits_until_the_slots_are_filled(side):
    _requote(side)
    side.offers = side.offers[5:]
    result = _requote(side)

    assert len(side.cancelled) == 1
    assert result["refresh_paused"] is True

    for slot in range(5):
        side._forget_reprice_slot("sell", slot)
        side.offers.append({"trade_id": f"t{slot + 10}", "tier": "inner"})
    _requote(side)
    assert side.cancelled[1][0] == ["t5", "t6", "t7", "t10", "t11"]


def test_an_offer_already_being_cancelled_is_not_cancelled_again(side):
    side.offers[0]["lifecycle_state"] = "cancel_sent"
    _requote(side)

    assert side.cancelled[0][0] == ["t1", "t2", "t3", "t4", "t5"]


@pytest.mark.parametrize("why", ["setting_off", "not_allowed", "dry_run"])
def test_switched_off_it_behaves_exactly_as_before(side, monkeypatch, why):
    if why == "setting_off":
        monkeypatch.setattr(offer_manager.cfg, "REPRICE_CANCEL_FIRST", False)
    # Practice mode never reposts, so a cancel would just remove a live offer.
    monkeypatch.setattr(offer_manager.cfg, "DRY_RUN", why == "dry_run", raising=False)
    result = _requote(side, cancel_first_allowed=why != "not_allowed")

    assert side.cancelled == []
    assert result == {
        "offers": [],
        "fully_replaced": False,
        "replaced_count": 0,
        "target_count": 8,
        "original_target_count": 8,
        "pending_cancel_count": 0,
        "failed_cancel_count": 0,
        "tier_filter_drained": False,
    }


def test_nothing_is_cancelled_when_the_spares_cannot_be_read(side, monkeypatch):
    def broken(_wallet):
        raise RuntimeError("locked")

    monkeypatch.setattr(database, "get_free_coins", broken)
    _requote(side)

    assert side._spare_coins_by_tier("sell") is None
    assert side.cancelled == []


@pytest.mark.parametrize("outcome,down", [(CANCEL_FAILED, 0), (CANCEL_UNKNOWN, 5)])
def test_only_a_cancel_that_may_have_landed_counts_as_down(side, outcome, down):
    side.outcome = outcome
    result = _requote(side)

    assert len(side.reprice_slots("sell")) == down
    assert result["cancel_first_count"] == down


def test_a_refused_cancel_leaves_everything_up(side):
    def refuse(*_a, **_k):
        raise mutation_gate.MutationBlocked("UNRESOLVED_OPERATIONS")

    side.cancel_offers = refuse
    result = _requote(side)

    assert side.reprice_slots("sell") == set()
    assert result["cancel_first_count"] == 0
    assert result["refresh_paused"] is True


def test_an_offer_whose_cancel_did_not_take_is_tried_again(side):
    _requote(side)
    _requote(side)  # all eight are still plainly open

    assert [ids for ids, _reason in side.cancelled] == [
        ["t0", "t1", "t2", "t3", "t4"],
        ["t0", "t1", "t2", "t3", "t4"],
    ]


def test_an_empty_slot_keeps_holding_back_the_next_batch(side, monkeypatch):
    """However long it takes: forgetting it would drain the ladder in fives."""
    _requote(side)
    side.offers = side.offers[5:]
    later = offer_manager.time.time() + 86400
    monkeypatch.setattr(offer_manager.time, "time", lambda: later)
    _requote(side)

    assert len(side.cancelled) == 1


def test_a_slot_the_ladder_no_longer_has_is_forgotten(side, monkeypatch):
    _requote(side)
    monkeypatch.setattr(offer_manager.cfg, "MAX_ACTIVE_SELL_OFFERS", 2)

    assert side.reprice_slots("sell") == {0, 1}


def test_an_offer_whose_replacement_would_be_refused_stays_up(side):
    side.refused_slots = {0, 2}
    _requote(side)
    assert side.cancelled[0][0] == ["t1", "t3", "t4", "t5", "t6"]


def test_nothing_comes_down_when_every_replacement_would_be_refused(side):
    side.refused_slots = set(range(8))
    result = _requote(side)

    assert side.cancelled == []
    assert result["refresh_paused"] is True


def test_nothing_comes_down_when_posting_with_a_spare_just_failed(side):
    side.coins = [_coin("inner")] * 5
    side.create_fails = True
    _requote(side)

    assert side.cancelled == []


def test_returned_coins_are_kept_for_the_empty_slots(side):
    """The next price move must not spend them on offers that are still up."""
    _requote(side)
    side.offers = side.offers[5:]
    side.coins = [_coin("inner")] * 5
    result = _requote(side)

    assert side.staged_slots == []
    assert result["refresh_paused"] is True

    side.coins = [_coin("inner")] * 6  # one more than the slots need
    _requote(side)
    assert side.staged_slots == []


def test_slots_stuck_empty_do_not_stop_the_side_using_its_spares(side):
    _requote(side)
    side.offers = side.offers[5:]
    side.coins = [_coin("inner")] * 6
    side._last_requote_time["sell"] -= 901
    _requote(side)
    assert side.staged_slots == [5]


def test_cancels_queued_for_later_count_as_down(side):
    """Without a bulk cancel one goes now and the rest are retried later."""
    side.outcome = CANCEL_FAILED
    real_cancel = side.cancel_offers

    def one_by_one(ids, **kwargs):
        side._pending_cancel_retries = {tid: {} for tid in ids[1:]}
        return {
            **real_cancel(ids, **kwargs),
            ids[0]: {"success": True, "outcome": CANCEL_CONFIRMED},
        }

    side.cancel_offers = one_by_one
    _requote(side)
    side.offers = side.offers[1:]
    _requote(side)

    assert len(side.cancelled) == 1
    assert side.reprice_slots("sell") == {0, 1, 2, 3, 4}


@pytest.mark.parametrize("live,down", [(1, 1), (2, 1), (6, 3), (7, 5)])
def test_a_small_ladder_never_loses_most_of_itself(side, live, down):
    side.offers = side.offers[:live]
    _requote(side)
    assert len(side.cancelled[0][0]) == down


def _put_back(side, slots):
    for slot in slots:
        side._forget_reprice_slot("sell", slot)
        side.offers.append({"trade_id": f"t{slot}", "tier": "inner"})


def test_one_stuck_slot_does_not_hold_up_the_rest_of_the_side(side):
    """Its coin may never be usable; the others still need the new price."""
    _requote(side)
    side.offers = side.offers[5:]
    _put_back(side, [1, 2, 3, 4])
    _requote(side)

    assert len(side.cancelled[1][0]) == 4
    assert len(side.reprice_slots("sell")) == 5


def test_a_full_side_has_no_slots_left_to_fill(side, monkeypatch):
    """The operator lowered the ladder while five were down."""
    _requote(side)
    side.offers = [
        {"trade_id": f"t{n}", "tier": "inner", "price_xch": "1", "created_at": str(n)}
        for n in range(5, 13)
    ]
    monkeypatch.setattr(offer_manager.cfg, "MAX_ACTIVE_SELL_OFFERS", 8)
    _requote(side)

    assert len(side.cancelled) == 2


def test_slots_of_another_token_are_forgotten(side, monkeypatch):
    _requote(side)
    monkeypatch.setattr(offer_manager.cfg, "CAT_ASSET_ID", "b" * 64)

    assert side.reprice_slots("sell") == set()


def test_taking_an_offer_down_lifts_its_slot_suspension(side):
    """Its own coin is about to come back, which is what the slot lacked."""
    side._suspended_slots.add("sell_0")
    _requote(side)

    assert not side.is_slot_suspended("sell", 0)


# --- the bot loop: when it may cancel first, and how that counts ------------


@pytest.fixture
def ready(loop):
    loop._running = True
    loop.offer_manager.get_position_guard_pause = lambda: {}
    return loop


def test_cancel_first_is_allowed_on_a_healthy_side(ready):
    assert ready._cancel_first_allowed("buy", D("1"), 50) is True


def test_a_ladder_already_at_its_market_cap_can_still_be_repriced(ready, monkeypatch):
    monkeypatch.setattr(
        bot_loop, "market_follow_offer_target", lambda count, _c: count // 2
    )
    assert ready._cancel_first_allowed("buy", D("1"), 25) is True
    assert ready._cancel_first_allowed("buy", D("1"), 26) is False


@pytest.mark.parametrize(
    "block",
    ["stopping", "recovery", "stale_wallet", "no_price", "pending_cancel"]
    + ["side_off", "risk", "position", "unproven", "market_cap"],
)
def test_nothing_is_taken_down_that_could_not_be_put_back(ready, monkeypatch, block):
    price = D("1")
    if block == "stopping":
        ready._running = False
    elif block == "recovery":
        monkeypatch.setattr(ready, "_recovery_is_active", lambda: True)
    elif block == "stale_wallet":
        ready._wallet_sync_stale_cycle = True
    elif block == "no_price":
        price = D("0")
    elif block == "pending_cancel":
        monkeypatch.setattr(
            ready, "_pending_cancel_settle_counts", lambda *a: {"sell": 1}
        )
    elif block == "side_off":
        monkeypatch.setattr(ready, "_config_enables_side", lambda side: False)
    elif block == "risk":
        ready.risk_manager.should_enable_side = lambda side, mid: False
    elif block == "position":
        ready.offer_manager.get_position_guard_pause = lambda: {"buy": {"x": 1}}
    elif block == "market_cap":
        monkeypatch.setattr(
            bot_loop, "market_follow_offer_target", lambda count, _c: min(count, 10)
        )
    elif block == "unproven":
        monkeypatch.setattr(
            ready, "_wallet_mutations_wait_on_unresolved_operation", lambda: True
        )
    assert ready._cancel_first_allowed("buy", price, 50) is False


def _cancel_only(taken):
    return {
        "offers": [],
        "replaced_count": 0,
        "target_count": 6,
        "original_target_count": 50,
        "pending_cancel_count": taken,
        "failed_cancel_count": 0,
        "cancel_first_count": taken,
        "refresh_paused": True,
        "leftover_trade_ids": ["a", "b"],
    }


@pytest.mark.parametrize("taken", [5, 0])
def test_an_emergency_cancel_only_pass_is_not_a_failure(ready, monkeypatch, taken):
    backoffs = []
    monkeypatch.setattr(
        ready, "_set_requote_failure_backoff", lambda *a, **k: backoffs.append(a)
    )
    out = ready._process_emergency_requote_result(
        "buy", _cancel_only(taken), D("1.2"), D("1.2")
    )

    assert backoffs == []
    assert out["waiting_for_cancel_settle"] is True
    if taken:
        assert ready._requote_leftovers["buy"] == {"a", "b"}
        assert ready._staged_requote_baseline["buy"] == (D("1.2"), D("1.2"))


def test_a_whole_side_is_repriced_with_no_spares_five_at_a_time(
    side, ready, monkeypatch
):
    """Fifty offers, no spare coin: all reach the new price, none twice."""
    backoffs = []
    monkeypatch.setattr(
        ready, "_set_requote_failure_backoff", lambda *a, **k: backoffs.append(a)
    )
    side.offers = [
        {"trade_id": f"t{n}", "tier": tier, "price_xch": "1", "created_at": f"{n:03}"}
        for n, tier in enumerate(TIERS)
    ]
    side.get_position_guard_pause = lambda: {}
    side.should_requote_graduated = lambda _side, now, last: _reaction().classify_drift(
        abs(now - last) / last
    )
    ready.offer_manager = side
    monkeypatch.setattr(bot_loop, "get_open_offers", lambda **_k: list(side.offers))

    repriced, most_down = [], 0
    for _cycle in range(60):
        ready._apply_completed_requote_baselines({})
        ready._requoted_this_cycle = set()
        live = {o["trade_id"] for o in side.offers}
        ready._handle_requoting(D("1.03"), live, set())
        down = side.reprice_slots("buy")
        most_down = max(most_down, len(down))
        side.offers = [o for o in side.offers if int(o["trade_id"][1:]) not in down]
        for slot in down:
            repriced.append(slot)
            side.offers.append(
                {
                    "trade_id": f"t{slot + 100}",
                    "tier": TIERS[slot],
                    "price_xch": "1.03",
                    "created_at": f"{slot + 100}",
                }
            )
            side._forget_reprice_slot("buy", slot)

    assert sorted(repriced) == list(range(50))
    assert most_down == 5
    assert backoffs == []


def test_an_unproven_cancel_keeps_the_forced_requote_for_later(ready, monkeypatch):
    calls = []
    ready.offer_manager.requote_side = lambda *a, **k: calls.append(a)
    monkeypatch.setattr(
        ready, "_wallet_mutations_wait_on_unresolved_operation", lambda: True
    )
    ready._force_requote["buy"] = True
    _whole_ladder_cycle(ready, "1.03")

    assert calls == []
    assert ready._force_requote["buy"] is True


def test_planning_runs_the_real_checks_and_creates_nothing(monkeypatch):
    """Which replacements would be accepted, asked of the real ladder code."""
    monkeypatch.setattr(offer_manager.cfg, "TIER_ENABLED", False, raising=False)
    monkeypatch.setattr(offer_manager.cfg, "DRY_RUN", False, raising=False)
    monkeypatch.setattr(offer_manager, "get_open_offers", lambda **_k: [])

    def no_wallet(*_a, **_k):
        raise AssertionError("planning must not touch the wallet")

    monkeypatch.setattr(offer_manager, "get_exact_spendable_coins_rpc", no_wallet)
    m = offer_manager.OfferManager()
    m._select_coin_for_offer = no_wallet
    too_close = []

    def buffer_ok(price, _side):
        too_close.append(price)
        return len(too_close) != 1  # only the first slot sits too near the AMM

    m.amm_monitor = SimpleNamespace(check_amm_buffer=buffer_ok)
    m._suspended_slots.add("sell_3")  # must not keep a live offer at a stale price
    planned = m.create_ladder(
        D("0.0001"),
        "sell",
        slot_sequence=[0, 3, 7],
        total_slots=50,
        spread_fraction=D("0.05"),
        interpolate_refill_prices=False,
        plan_only=True,
    )

    assert [spec["slot"] for spec in planned] == [3, 7]
    assert all(spec["price"] > D("0.0001") for spec in planned)
    assert m.get_position_guard_pause() == {}


def test_a_mixed_emergency_pass_stages_the_new_baseline(ready):
    """Otherwise the same move fires again on offers just reposted."""
    result = {
        **_cancel_only(5),
        "offers": [{"trade_id": "new"}],
        "lineage_pending_count": 1,
    }
    ready._process_emergency_requote_result("buy", result, D("1.2"), D("1.2"))

    assert ready._staged_requote_baseline["buy"] == (D("1.2"), D("1.2"))


# --- the bot loop sends one cancel for both sides ---------------------------


@pytest.fixture
def both(side, ready, monkeypatch):
    """Both sides have a price move due and no spare coin."""
    books = {
        name: [
            {"trade_id": f"t{n}", "tier": "inner", "price_xch": "1", "created_at": "1"}
            for n in ids
        ]
        for name, ids in (("buy", range(8)), ("sell", range(10, 18)))
    }
    monkeypatch.setattr(
        offer_manager, "get_open_offers", lambda side, **_k: list(books[side])
    )
    monkeypatch.setattr(bot_loop, "get_open_offers", lambda side, **_k: books[side])
    monkeypatch.setattr(bot_loop.cfg, "MAX_ACTIVE_SELL_OFFERS", 50, raising=False)
    side.get_position_guard_pause = lambda: {}
    side.should_requote_graduated = lambda _side, now, last: _reaction().classify_drift(
        abs(now - last) / last
    )
    ready.offer_manager = side
    monkeypatch.setattr(ready, "_config_enables_side", lambda _side: True)
    for name in (
        "_last_quoted_price",
        "_last_quoted_plain_mid",
        "_ladder_grid_mid",
        "_ladder_anchor_plain_mid",
    ):
        getattr(ready, name)["sell"] = D("1")
    ready.requote = lambda: ready._handle_requoting(
        D("1.03"), {"b"} | set(range(7)), {"s"} | set(range(7))
    )
    return ready


def test_a_price_move_cancels_both_sides_in_one_go(both, side):
    both.requote()
    assert len(side.cancelled) == 1
    assert len(side.cancelled[0][0]) == 10
    assert set(both._staged_requote_baseline) == {"buy", "sell"}


def test_a_refused_batch_leaves_the_price_move_due(both, side):
    def refuse(*_a, **_k):
        raise mutation_gate.MutationBlocked("WALLET_BUSY")

    side.cancel_offers = refuse
    both.requote()
    assert both._staged_requote_baseline == {}
    assert both._requote_leftovers["buy"] == {f"t{n}" for n in range(8)}


def test_nothing_is_cancelled_once_the_bot_is_stopping(both, side, monkeypatch):
    allowed = iter([True, True])
    monkeypatch.setattr(
        both, "_enter_runtime_effect_phase", lambda _p: next(allowed, False)
    )
    both.requote()
    assert both._staged_requote_baseline == {}
    assert side.cancelled == []
    side.send_cancel_batch()
    assert side.cancelled == []


def test_an_error_part_way_through_drops_the_batch(both, side, monkeypatch):
    def fail(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(both, "_handle_close_gap_requotes", fail)
    with pytest.raises(RuntimeError):
        both.requote()
    assert both._staged_requote_baseline == {}
    side.send_cancel_batch()
    assert side.cancelled == []


def test_close_the_gap_leaves_a_side_already_in_the_batch(both, side, monkeypatch):
    calls = []
    real = side.requote_side
    side.requote_side = lambda name, *a, **k: calls.append(name) or real(name, *a, **k)
    monkeypatch.setattr(bot_loop.cfg, "THIN_MARKET_MODE", True, raising=False)
    monkeypatch.setattr(both, "_close_gap_decision_current", lambda _d: True)
    monkeypatch.setattr(both, "_close_gap_overlapping_inner", lambda _s: 0)
    monkeypatch.setattr(
        both,
        "_handle_close_gap_requotes",
        bot_loop.BotLoop._handle_close_gap_requotes.__get__(both),
    )
    both._close_gap_requote_sides = ["buy", "sell"]
    both._close_gap_decision = {"mode": "tighten"}
    both.requote()
    assert calls == ["buy", "sell"]
