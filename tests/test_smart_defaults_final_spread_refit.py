"""Sell sizes must deploy the planned CAT at the final, policy-widened spread.

Issue #299: the offer-book policy raised the spread after the sell sizes were
fitted to the CAT budget, so the prepared ladder needed far less CAT than
planned and most of the balance was stranded in the topup coin.
"""

import copy
from decimal import Decimal
from unittest.mock import patch

import api_server
from blueprints import smart_defaults

import test_smart_defaults_one_sided_budget as base


def _recommend(analysis, *, xch_mojos, cat_mojos, xch_reserve, cat_reserve):
    def balance(wallet_id):
        amount = xch_mojos if wallet_id == 1 else cat_mojos
        return {
            "success": True,
            "wallet_balance": {
                "unconfirmed_wallet_balance": amount,
                "confirmed_wallet_balance": amount,
                "spendable_balance": amount,
                "pending_coin_removal_count": 0,
            },
        }

    with (
        patch("wallet.get_wallet_balance", side_effect=balance),
        patch(
            "market_data_collector.collect_all_market_data", return_value=base._MARKET
        ),
        patch("market_data_collector.analyze_market_data", return_value=analysis),
        patch.object(smart_defaults.coin_sizing, "_sell_edge", return_value=None),
        patch.object(
            smart_defaults, "_fetch_dexie_orderbook_standalone", return_value=base._BOOK
        ),
        patch.object(
            smart_defaults,
            "_smart_market_own_offer_identities",
            return_value=frozenset(),
        ),
        patch.object(
            smart_defaults,
            "_derive_smart_market_confidence",
            return_value=base._CONFIDENCE,
        ),
        patch.object(
            smart_defaults,
            "_smart_dbx_defaults",
            return_value={
                "dbx_max_spread_bps": 500,
                "pair_incentivized": False,
                "dbx_buy_incentive": None,
                "dbx_sell_incentive": None,
            },
        ),
        patch(
            "tx_fees.get_suggested_transaction_fee", return_value={"available": False}
        ),
    ):
        with api_server.app.test_request_context("/api/smart-defaults"):
            response = smart_defaults._calculate_smart_defaults(
                xch_reserve=xch_reserve,
                cat_reserve=cat_reserve,
                risk_profile="balanced",
                liquidity_mode="two_sided",
                asset_id="e" * 64,
                cat_wallet_id=2,
                cat_decimals=3,
                cat_ticker_id="TST_XCH",
                cat_name="TestCAT",
            )
    assert response.status_code == 200
    return response.get_json()


def _sell_prep_cat(plan):
    return smart_defaults._sell_ladder_cat_prep_total(
        mid_price=Decimal(str(plan["smart_mid_price"])),
        spread_bps=plan["base_spread_bps"],
        min_edge_bps=plan["min_edge_bps"],
        max_sell=plan["max_active_sell"],
        tier_counts={
            t: plan.get(f"sell_{t}_tier_count") or 0 for t in smart_defaults._SELL_TIERS
        },
        tier_spares={
            t: plan.get(f"sell_{t}_tier_spare_count") or 0
            for t in smart_defaults._SELL_TIERS
        },
        tier_sizes_xch={
            t: float(plan.get(f"sell_{t}_size_xch") or 0)
            for t in smart_defaults._SELL_TIERS
        },
        headroom_mult=1.0 + plan["coin_prep_headroom_pct"] / 100.0,
    )


def test_wide_final_spread_does_not_strand_cat_in_topup():
    analysis = copy.deepcopy(base._ANALYSIS)
    # A large recent move drives the offer-book policy far above the
    # spread the sell sizes were first fitted at.
    analysis["volatility"]["max_single_move_pct"] = 25
    cat_total = Decimal("4031802.753")
    plan = _recommend(
        analysis,
        xch_mojos=194_559_000_000_000,
        cat_mojos=int(cat_total * 1000),
        xch_reserve=9.728,
        cat_reserve=201590,
    )

    assert plan["base_spread_bps"] >= 2000

    prepared = Decimal(str(_sell_prep_cat(plan)))
    topup = Decimal(str(plan["topup_pool_cat"]))
    spendable = cat_total - Decimal("201590")
    # Ladder plus topup never exceed the spendable CAT (the helper rounds each
    # coin up to a whole token; real coins round to 0.001) ...
    coins = sum(
        (plan[f"sell_{t}_tier_count"] or 0) + (plan[f"sell_{t}_tier_spare_count"] or 0)
        for t in ("inner", "mid", "outer", "extreme")
    )
    assert prepared + topup <= spendable + coins
    # ... and the ladder, not the topup coin, holds most of it.
    assert prepared > topup
    assert prepared >= spendable * Decimal("0.6")
    # Before the fix ~12% of the spendable CAT was in neither (stranded by
    # the spread bump); the refit puts it back into the ladder.
    assert prepared + topup >= spendable * Decimal("0.93")


def test_refit_helper_never_exceeds_budget_and_is_noop_when_spread_unchanged():
    kwargs = dict(
        mid_price=Decimal("0.0001"),
        old_spread_bps=300,
        old_edge_bps=120,
        max_sell=24,
        tier_counts={"inner": 6, "mid": 6, "outer": 6, "extreme": 6},
        tier_spares={"inner": 1, "mid": 1, "outer": 1, "extreme": 1},
        tier_sizes_xch={"inner": 1.0, "mid": 1.5, "outer": 2.0, "extreme": 2.5},
        headroom_mult=1.05,
        min_offer_xch=0.005,
    )
    same, old, new = smart_defaults._refit_sell_sizes_for_spread(
        new_spread_bps=300, new_edge_bps=120, cat_budget=10**12, **kwargs
    )
    assert same == kwargs["tier_sizes_xch"] and old == new

    wide, old, new = smart_defaults._refit_sell_sizes_for_spread(
        new_spread_bps=3000, new_edge_bps=1200, cat_budget=10**12, **kwargs
    )
    assert wide["inner"] > 1.0
    assert new <= old and new >= old * 0.98

    # The refit only grows sizes back toward the planned CAT; a budget below
    # the unscaled need leaves them alone (F65 already did any shrinking).
    _, _, unscaled = smart_defaults._refit_sell_sizes_for_spread(
        new_spread_bps=3000, new_edge_bps=1200, cat_budget=0, **kwargs
    )
    assert unscaled < old
    budget = (unscaled + old) / 2
    capped, _, new = smart_defaults._refit_sell_sizes_for_spread(
        new_spread_bps=3000, new_edge_bps=1200, cat_budget=budget, **kwargs
    )
    assert unscaled < new <= budget
